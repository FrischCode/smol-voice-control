"""svc.config — config.json load/save, paths. Everything lives under the clone."""
from __future__ import annotations
import json
import os
from dataclasses import dataclass, field, asdict
from pathlib import Path

ROOT = Path(os.environ.get("SVC_ROOT") or Path(__file__).resolve().parent.parent)


@dataclass
class Config:
    backend: str = "cpu"           # audio.cpp server field; the cpu prebuild's only value
    asr_port: int = 7071
    tts_port: int = 7072
    audiocpp_server: str = ""      # path to the server exe (installer writes it; "" = search)
    asr_model: str = "parakeet-tdt"   # id inside the server config
    asr_path: str = "runtime/audiocpp/models/Parakeet-TDT-0.6B-v3-GGUF/parakeet-tdt-0.6b-v3-q8_0.gguf"
    # TTS engine. Released pick: tiny-voca (4.5M params, English, two built-in
    # voices F2/M2, ~17x realtime on CPU, measured; native long form; its own
    # dizione phonemizer — no external deps). Voice cloning was dropped
    # (not the differentiator vs the 4090 route; the built-in voice set is
    # the product). TTS runs through the audiocpp_cli subprocess, not a
    # server — the v0.9.6 CPU prebuild's server path is slow/hangs on
    # kokoro_tts (measured RTF 2.5+, 10-minute hangs); the CLI offline path
    # is the supported route and the tiny_voca GGUF is 20 MB, so the
    # per-utterance process cost is ~0.3 s.
    # Knowledgeable users can swap tts_family/tts_path/tts_voice to any other
    # family the same prebuild serves — the installer's model manager pulls
    # them.
    tts_model: str = "tiny-voca"         # model id (record; CLI path doesn't use it)
    tts_family: str = "tiny_voca"        # audio.cpp model family
    tts_path: str = "runtime/audiocpp/models/tiny-voca-GGUF/tiny-voca-orig.gguf"
    tts_voice: str = "F2"                # built-in voice: F2 (female) or M2 (male)
    asr_language: str = "en"
    input_device: str = ""         # mic name; "" = system default
    output_device: str = ""        # speaker name; "" = system default
    # Clicker isolation (Windows): the device NAME marker (a substring of the
    # Raw Input RIDI_DEVICENAME, e.g. the clicker's VID/PID string). When set,
    # the companion listens with svc.rawinput and ONLY this device's keys fire
    # the flow — typing on any other keyboard is ignored. "" = global key
    # listener (keyboard PTT, or the Linux fallback) via the `keys` mapping.
    input_clicker: str = ""
    # Clicker scan codes + edge modes (auto-calibrated at install; only used
    # when input_clicker is set). Scans are the HID scan codes the device
    # reports (0x09=TAB, 0x26=Up, 0x28=Down on typical 2.4 GHz clickers).
    key_scans: dict = field(default_factory=lambda: {"ptt": 9, "stop_audio": 38, "stop_agent": 40})
    key_modes: dict = field(default_factory=lambda: {"ptt": "toggle", "stop_audio": "edge", "stop_agent": "edge"})
    keys: dict = field(default_factory=lambda: {"ptt": "tab", "stop_audio": "up", "stop_agent": "down"})
    # SAH (Smol Agentic Harness) tree on this machine, if the user runs it
    # (the installer asks). svc/sah_voice.py bridges the same drop dir into a
    # running SAH run. "" = not used.
    sah_root: str = ""
    # Cap on synthesized reply length (politeness, not speed: generation is
    # ~17x realtime). 1200 chars ≈ 50 s of audio ≈ 3 s of TTS. Longer replies
    # are truncated for speech (full text stays in the bridge/terminal).
    tts_text_cap: int = 1200
    voice_dir: str = "runtime/voice"

    # ------------------------------------------------------------- paths
    @property
    def runtime(self) -> Path:
        return ROOT / "runtime"

    @property
    def audiocpp(self) -> Path:
        return self.runtime / "audiocpp"

    @property
    def voice_drop(self) -> Path:
        p = Path(self.voice_dir)
        return p if p.is_absolute() else ROOT / p

    def p(self, rel: str) -> Path:
        """Resolve a config-relative path against the clone root."""
        p = Path(rel)
        return p if p.is_absolute() else ROOT / p

def load(root: Path | None = None) -> Config:
    """config.json at the clone root; missing file = defaults (installer writes it)."""
    path = (root or ROOT) / "config.json"
    if not path.exists():
        return Config()
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    known = {k: v for k, v in data.items() if k in Config.__dataclass_fields__}
    return Config(**known)


def save(cfg: Config, root: Path | None = None) -> None:
    path = (root or ROOT) / "config.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(asdict(cfg), f, indent=2)
        f.write("\n")
