"""svc.companion — the voice-input companion. Single process, owns the loop.

Threads:
  main     → key driver (PTT/stop buttons, global listener)
  bridge   → file-drop dir to the agent (pi extension or SAH bridge)
  worker   → resample / ASR / TTS / playback (off the pump)

Button flow (state machine):
  IDLE --ptt--> CAPTURING --ptt--> TRANSCRIBING --ASR--> SENT ----> IDLE
  CAPTURING --any other SVC key--> cancel --> IDLE   (unmapped keys are ignored)
  (any state) stop_audio=kill playback, stop_agent=abort the agent
  agent reply (out.json) → TTS → playback (only for voice-initiated turns)
"""
from __future__ import annotations
import threading
import time
import traceback

import numpy as np

import audio_client
from bridge import Bridge
from capture import Recorder
from config import Config, load
import os as _os
from playback import Player
from supervise import make_servers


def log(msg: str) -> None:
    try:
        print(f"[svc] {msg}", flush=True)
    except (UnicodeEncodeError, UnicodeDecodeError):
        safe = str(msg).encode("cp1252", "replace").decode("cp1252")
        print(f"[svc] {safe}", flush=True)


class Companion:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.state = "IDLE"
        self.rec = Recorder()
        self.player = Player(self._device_index(cfg.output_device))
        self.srv = make_servers(cfg)
        # TTS runs through the CLI (same prebuild dir as the ASR server exe).
        cli_name = "audiocpp_cli.exe" if _os.name == "nt" else "audiocpp_cli"
        self._tts_cli = cfg.audiocpp / cli_name
        self.pi = Bridge(cfg.voice_drop)
        self._worker = threading.Thread(target=self._worker_loop, daemon=True)
        self._worker.start()
        self._jobs: list = []
        self._job_lock = threading.Lock()
        # Voice-turn flag: True after we successfully send a voice transcript,
        # consumed by the next settled reply. This is what stops us from TTS-ing
        # replies to TYPED prompts — only voice-initiated turns get spoken.
        self._voice_turn = False
        self._voice_lock = threading.Lock()
        self.pi.on_agent_settled = self._on_agent_settled
        self.pi.on_agent_start = lambda: log("agent started")
        self.pi.on_error = lambda m: log(f"bridge error: {m}")

    @staticmethod
    def _device_index(name: str):
        if not name:
            return None
        try:
            import sounddevice as sd
            for d in sd.query_devices():
                if name.lower() in d["name"].lower():
                    return d["index"]
        except Exception:
            pass
        log(f"output device '{name}' not found; using default")
        return None

    # ------------------------------------------------------------------ workers
    def _worker_loop(self) -> None:
        log("[worker] loop started")
        while True:
            job = None
            with self._job_lock:
                if self._jobs:
                    job = self._jobs.pop(0)
            if job is None:
                time.sleep(0.05)
                continue
            try:
                job()
            except Exception:
                log("[worker] job raised:")
                traceback.print_exc()

    def _post(self, fn) -> None:
        with self._job_lock:
            self._jobs.append(fn)

    # ------------------------------------------------------------------ agent events
    def _on_agent_settled(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        with self._voice_lock:
            speak = self._voice_turn
            self._voice_turn = False
        if not speak:
            log(f"agent settled ({len(text)} chars) - typed turn, no TTS")
            return
        log(f"agent settled ({len(text)} chars) -> TTS (voice turn)")
        self._post(lambda: self._speak(text))

    def _speak(self, text: str) -> None:
        wav = self._synthesize(text)
        if not wav:
            log("TTS failed; skipping playback")
            return
        log(f"TTS ok ({len(wav)} bytes) -> playback")
        self.player.play(wav)

    def _synthesize(self, text: str) -> bytes | None:
        """TTS route: the audiocpp_cli subprocess (the released Kokoro path —
        one process per utterance), falling back to an HTTP TTS server for
        setups that still run one."""
        cli = self._tts_cli
        if cli is not None and _os.path.exists(str(cli)) and self.cfg.tts_path:
            model = self.cfg.p(self.cfg.tts_path)
            if model.exists():
                return audio_client.synthesize_cli(
                    text, str(cli), str(model), self.cfg.tts_family,
                    self.cfg.tts_voice, self.cfg.tts_text_cap)
        return audio_client.synthesize(
            text, f"http://127.0.0.1:{self.cfg.tts_port}/v1/audio/speech",
            self.cfg.tts_model, self.cfg.tts_text_cap)

    # ------------------------------------------------------------------ buttons
    def _on_action(self, action: str, is_down: bool) -> None:
        if not is_down:
            return  # only act on key-down
        state = self.state
        log(f"key={action} state={state}")
        if action == "stop_audio":
            self._stop_audio()
        elif action == "stop_agent":
            self._stop_agent()
        if action == "ptt":
            self._handle_ptt()
        elif state == "CAPTURING":
            # cancel-catch-all: any non-ptt key while capturing discards.
            self._cancel_capture()

    def _handle_ptt(self) -> None:
        if self.state == "IDLE":
            try:
                self.rec.start()
            except Exception as e:
                self.state = "IDLE"
                log(f"CAPTURE FAILED, staying IDLE: {e}")
                return
            self.state = "CAPTURING"
            log("CAPTURING (armed; any other SVC key cancels)")
        elif self.state == "CAPTURING":
            audio = self.rec.stop()
            # Snapshot rate/channels now: a later capture may open a different
            # endpoint, and this job must resample with the format it was told.
            rate, chans = self.rec.rate, self.rec.channels
            self.state = "TRANSCRIBING"
            dur = len(audio) / float(max(1, rate * chans))
            log(f"stop capture: {dur:.2f}s -> ASR")
            self._post(lambda: self._transcribe_and_send(audio, rate, chans))
        # else: ptt in TRANSCRIBING → ignore (a new capture can't start until the
        # current ASR settles back to IDLE; keeps the state machine total).

    def _cancel_capture(self) -> None:
        if self.state != "CAPTURING":
            return
        self.rec.start_clean()
        self.rec.stop()  # stop the stream, discard
        self.state = "IDLE"
        log("CANCELLED capture (discarded)")

    def _stop_audio(self) -> None:
        if self.player.playing:
            self.player.stop()
            log("STOP AUDIO (playback stopped)")
        else:
            log("stop-audio: nothing playing")

    def _stop_agent(self) -> None:
        ok = self.pi.abort()
        log(f"STOP AGENT (abort sent={ok})")

    def _transcribe_and_send(self, audio: np.ndarray, rate: int, channels: int) -> None:
        """Worker thread. Only touches state if we still own TRANSCRIBING."""
        dur = len(audio) / float(max(1, rate * channels))
        log(f"[asr-job] entering; audio={dur:.2f}s @ {rate}Hz/{channels}ch")
        t0 = time.time()
        wav16 = audio_client.resample_to_16k_wav(audio, rate, channels)
        log(f"[asr-job] resample done in {time.time()-t0:.2f}s")
        if not wav16:
            log("ASR: no audio after resample; dropping")
            self._settle_if_transcribing()
            return
        t0 = time.time()
        transcript = audio_client.transcribe(
            wav16, f"http://127.0.0.1:{self.cfg.asr_port}/v1/audio/transcriptions",
            self.cfg.asr_model, self.cfg.asr_language)
        log(f"ASR: {len(transcript)} chars in {time.time()-t0:.2f}s: {transcript!r}")
        if not transcript:
            self._settle_if_transcribing()
            return
        ok = self.pi.steer(transcript)
        log(f"sent to agent (ok={ok})")
        if ok:
            with self._voice_lock:
                self._voice_turn = True
        self._settle_if_transcribing()

    def _settle_if_transcribing(self) -> None:
        if self.state == "TRANSCRIBING":
            self.state = "IDLE"

    # ------------------------------------------------------------------ lifecycle
    def run(self) -> None:
        log("starting servers...")
        # ASR first: the one-time reference-transcript fill needs it up.
        asr = self.srv["asr"]
        asr.start()
        log("waiting for ASR to load...")
        if not asr.wait_ready():
            raise SystemExit(f"server 'asr' failed to become ready - see {asr.logpath}")
        # TTS needs no server: the CLI loads per utterance (~2 s fixed cost).
        self.pi.start()
        log(f"ready. Press {self.cfg.keys.get('ptt', '?')} to talk. [bridge: {self.cfg.voice_drop}]")
        try:
            # Key source: a configured clicker (Windows) pumps Raw Input and
            # fires ONLY for that device — typing on any other keyboard is
            # ignored. Otherwise: the global key listener (keyboard PTT, or the
            # Linux fallback) on the configured key names.
            if self.cfg.input_clicker and _os.name == "nt":
                from rawinput import RawInputListener
                log(f"key source: clicker (Raw Input, device ~ {self.cfg.input_clicker[:48]}...)")
                RawInputListener(self._on_action, [self.cfg.input_clicker],
                                 self.cfg.key_scans, self.cfg.key_modes).run()
            else:
                log(f"key source: global keys {self.cfg.keys}")
                try:
                    from input_keys import KeyDriver
                except Exception as e:
                    raise SystemExit(
                        f"key driver unavailable ({e!r}).\n"
                        "  WSL:     the WSLg display is required (DISPLAY set, WSLg running)\n"
                        "  Linux:   sudo apt-get install linux-headers-$(uname -r), then re-run the installer"
                    ) from e
                KeyDriver(self.cfg.keys, self._on_action, log).run()
        except KeyboardInterrupt:
            pass
        finally:
            log("shutting down...")
            self.player.stop()
            self.pi.stop()
            for s in self.srv.values():
                s.stop()


def main() -> None:
    import os as _os
    from config import ROOT
    # pid file (stop.bat / stop.sh kill by it, never by image name)
    try:
        (ROOT / "runtime").mkdir(parents=True, exist_ok=True)
        (ROOT / "runtime" / "companion.pid").write_text(str(_os.getpid()), encoding="utf-8")
    except OSError:
        pass
    if _os.name == "posix":
        try:
            _os.setpgid(0, 0)  # group leader → `kill -- -PID` reaches the servers too
        except OSError:
            pass
    Companion(load()).run()
    try:
        (ROOT / "runtime" / "companion.pid").unlink()
    except OSError:
        pass


if __name__ == "__main__":
    main()
