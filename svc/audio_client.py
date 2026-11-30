"""svc.audio_client — audio.cpp: ASR via the HTTP server, TTS via the CLI,
plus resample.

ASR (audiocpp_server, default :7071, OpenAI-style):
    POST /v1/audio/transcriptions  multipart {model, file=@rec.wav, language}
    → JSON {"text": "..."}

TTS (audiocpp_cli subprocess, one process per utterance):
    audiocpp_cli --task tts --family kokoro_tts --model <gguf> --backend cpu
        --threads 8 --text <text> --text-chunk-size 100
        --request-option voice_id=<voice> --out <tmp.wav>
    → WAV bytes read back from the output file.
    Why the CLI and not the server: the v0.9.6 CPU prebuild's *server* path
    is slow/hangs on kokoro (measured RTF 2.5+ and 10-minute hangs); the CLI
    path is the same engine's supported offline route (RTF ~0.4 short, ~1.0
    long, 8 threads, bf16 vs q8 identical). Voice = a built-in voice id
    (Kokoro ships 54; no voice cloning — dropped, see README).

Resample: the capture rate (per device) → 16 kHz mono s16le WAV, pure
numpy/scipy — no ffmpeg binary in the release.
"""
from __future__ import annotations
import io
import json
import math
import os
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid

import numpy as np
from scipy.signal import resample_poly

# ------------------------------------------------------------------ resample
def resample_to_16k_wav(pcm_f32: np.ndarray, src_sr: int,
                        channels: int = 1) -> bytes | None:
    """f32 @ src_sr (interleaved if channels>1) → 16 kHz mono s16le WAV bytes.

    `channels` describes the INPUT layout: capture opens the endpoint's mix
    format (often 48 kHz stereo), so the raw pipe is interleaved. Claiming
    mono would desync the interleaving and produce garbage that still sounds
    like audio.
    """
    if pcm_f32 is None or len(pcm_f32) == 0:
        return None
    x = np.asarray(pcm_f32, dtype=np.float32)
    if channels > 1:
        x = x.reshape(-1, channels)[:, :channels]
        x = x.mean(axis=1)  # downmix
    g = math.gcd(int(src_sr), 16000)
    y = resample_poly(x, 16000 // g, int(src_sr) // g)
    s16 = np.clip(y * 32767.0, -32768, 32767).astype("<i2")
    return _wav_bytes(s16.tobytes(), 16000)


def _wav_bytes(data: bytes, sr: int, channels: int = 1, sampwidth: int = 2) -> bytes:
    """Build a clean 44-byte-header WAV (correct sizes — no patching needed)."""
    hdr = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    hdr += b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, sr,
                                 sr * channels * sampwidth, channels * sampwidth, sampwidth * 8)
    hdr += b"data" + struct.pack("<I", len(data))
    return hdr + data


# ------------------------------------------------------------------ ASR
def transcribe(wav_bytes: bytes, url: str, model: str,
               language: str | None = None, timeout: float = 120.0) -> str:
    """POST wav_bytes to the ASR server; return the transcript text (may be '')."""
    fields = {"model": model}
    if language:
        fields["language"] = language
    body, ctype = _multipart(fields, "file", "rec.wav", wav_bytes)
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": ctype}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
    except urllib.error.HTTPError as e:
        msg = e.read().decode("utf-8", "replace")[:400]
        print(f"[asr] HTTP {e.code}: {msg}", flush=True)
        return ""
    except Exception as e:
        print(f"[asr] request failed: {_safe(e)}", flush=True)
        return ""
    try:
        obj = json.loads(raw.decode("utf-8", "replace"))
        if isinstance(obj, dict):
            return str(obj.get("text", "") or "").strip()
        return str(obj).strip()
    except Exception:
        return raw.decode("utf-8", "replace").strip()


# ------------------------------------------------------------------ TTS
def synthesize_cli(text: str, cli_exe: str, model_path: str, family: str,
                   voice: str, text_cap: int = 600, threads: int = 8,
                   timeout: float = 300.0) -> bytes | None:
    """Synthesize text → WAV bytes by running the audiocpp_cli offline.

    One process per utterance: ~0.3 s startup + model load is the fixed cost
    (tiny-voca's GGUF is 4.5M params / ~20 MB). Generation runs ~17x realtime
    (measured: 25 s of audio in 1.5 s, 16c Threadripper, 8 threads). Long
    text is fine as-is: the tiny_voca family has native long_form support
    (its own dizione phonemizer, sentence-by-sentence internally). Text is
    read deterministically — phonemes come from a lexicon G2P, no language
    model in the loop, so paths/IDs/IPs cannot be hallucinated (they are
    read letter/word-by-letter; separators (backslash, dot, colon) are
    spoken as words).
    """
    text = _strip_markdown((text or "").strip())
    if not text:
        return None
    if len(text) > text_cap:  # never synthesize an unbounded reply
        text = text[:text_cap]
    fd, out_wav = tempfile.mkstemp(suffix=".wav", prefix="svc_tts_")
    os.close(fd)
    argv = [cli_exe, "--task", "tts", "--family", family,
            "--model", model_path, "--backend", "cpu", "--threads", str(threads),
            "--text", _argv_escape(text),
            "--request-option", f"voice_id={voice}",
            "--out", out_wav]
    t0 = time.time()
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout)
        err = p.stderr.decode("utf-8", "replace").strip().splitlines()
        if p.returncode != 0:
            print(f"[tts-cli] exit {p.returncode}: "
                  f"{(err[-1] if err else 'no stderr')[:300]}", flush=True)
            return None
        if not os.path.exists(out_wav) or os.path.getsize(out_wav) < 100:
            print(f"[tts-cli] no output wav ({err[-1] if err else '?'}"
                  f"[:300])", flush=True)
            return None
        with open(out_wav, "rb") as f:
            wav = f.read()
        print(f"[tts-cli] {len(text)} chars -> {len(wav)} bytes in "
              f"{time.time() - t0:.1f}s ({family}/{voice})", flush=True)
        return wav
    except subprocess.TimeoutExpired:
        print(f"[tts-cli] timed out after {timeout:.0f}s", flush=True)
        return None
    except Exception as e:
        print(f"[tts-cli] failed: {_safe(e)}", flush=True)
        return None
    finally:
        try:
            os.unlink(out_wav)
        except OSError:
            pass


def _argv_escape(text: str) -> str:
    """Escape for the Windows C-runtime argv parser (subprocess list form):
    backslash and double-quote are the only meta characters."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def synthesize(text: str, url: str, model: str, text_cap: int = 1200,
               timeout: float = 180.0) -> bytes | None:
    """Synthesize text → WAV bytes via the TTS server (HTTP path; None on
    failure). The voice is server-side (voice preset in the server config).
    Kept for ASR-family servers and backward compatibility; the default TTS
    route is `synthesize_cli`."""
    """Synthesize text → WAV bytes via the TTS server (None on failure).

    The voice is server-side (voice preset in the server config): no voice
    fields in the request. `model` is the model id from the server config.
    """
    text = _strip_markdown((text or "").strip())
    if not text:
        return None
    if len(text) > text_cap:  # never synthesize an unbounded reply
        text = text[:text_cap]
    payload = {"model": model, "input": text, "response_format": "wav"}
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            wav = r.read()
        return wav if wav else None
    except urllib.error.HTTPError as e:
        print(f"[tts] HTTP {e.code}: {e.read().decode('utf-8','replace')[:400]}", flush=True)
        return None
    except Exception as e:
        print(f"[tts] request failed: {_safe(e)}", flush=True)
        return None


def _safe(e: Exception) -> str:
    return str(e).encode("cp1252", "replace").decode("cp1252")


# ------------------------------------------------------------------ markdown
def _strip_markdown(text: str) -> str:
    """Reduce markdown to plain speech text so TTS doesn't read markers."""
    import re
    if not text:
        return text
    t = text
    t = re.sub(r"```.*?```", "", t, flags=re.DOTALL)   # fenced code blocks
    t = re.sub(r"`([^`]*)`", r"\1", t)                 # inline code -> content
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)     # links -> text
    t = re.sub(r"<https?://[^>]+>", "", t)             # bare urls
    t = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", t)    # images -> alt
    t = re.sub(r"\*\*([^*]+)\*\*", r"\1", t)
    t = re.sub(r"__([^_]+)__", r"\1", t)
    t = re.sub(r"\*([^*]+)\*", r"\1", t)
    t = re.sub(r"(?<![\w])_([^_]+)_(?![\w])", r"\1", t)
    t = re.sub(r"~~([^~]+)~~", r"\1", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s*", "", t)        # headings
    t = re.sub(r"(?m)^\s{0,3}>\s?", "", t)             # quotes
    t = re.sub(r"(?m)^\s*[-*+]\s+", "", t)             # bullets
    t = re.sub(r"(?m)^\s*\d+\.\s+", "", t)             # numbered
    t = re.sub(r"(?m)^\s*([-*_]){3,}\s*$", "", t)      # hr
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


# ------------------------------------------------------------------ multipart
def _multipart(fields: dict, file_field: str, filename: str, file_bytes: bytes,
               file_ct: str = "audio/wav") -> tuple[bytes, str]:
    boundary = "----svc" + uuid.uuid4().hex
    crlf = b"\r\n"
    body = bytearray()
    for k, v in fields.items():
        body += f"--{boundary}\r\n".encode()
        body += f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode()
        body += str(v).encode() + crlf
    body += f"--{boundary}\r\n".encode()
    body += f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'.encode()
    body += f"Content-Type: {file_ct}\r\n\r\n".encode()
    body += file_bytes + crlf
    body += f"--{boundary}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={boundary}"
