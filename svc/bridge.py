"""svc.bridge — file-drop bridge client (companion → agent).

Transport: a tiny file-drop dir, polled at ~300 ms. No ports, no sessions,
trivially debuggable with `cat`. Atomic writes (temp + rename + fsync).

  in.json     companion -> agent   {seq, text, ts}     (steer: the transcript)
  in.ack      agent   -> companion {seq, pid}          (claim; first session wins)
  out.json    agent   -> companion {seq, text, ts}     (last assistant reply, TTS)
  abort.json  companion -> agent   {seq, ts}           (agent deletes after consuming)

Multi-session safety: the agent-side (pi extension OR the SAH bridge) claims a
seq by writing in.ack with its pid BEFORE acting; a seq already claimed by any
pid is ignored. If no agent is watching, in.json just sits there — visible,
trivial to debug, no silent loss.
"""
from __future__ import annotations
import json
import os
import threading
import time
from pathlib import Path

POLL_MS = 300


def _atomic_write(path: str, obj: dict) -> None:
    tmp = f"{path}.tmp.{os.getpid()}.{int(time.time() * 1000)}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            s = f.read().strip()
            return json.loads(s) if s else None
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def pointer_path() -> str:
    """The per-user pointer file both sides share: {drop_dir} that tells the pi
    extension where the drop dir is. Windows: %APPDATA%\\svc\\bridge.json,
    Linux: ~/.config/svc/bridge.json. (A per-user location, not the clone: the
    extension runs inside pi and cannot be expected to find the clone.)"""
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
    else:
        base = str(Path.home() / ".config")
    return str(Path(base) / "svc" / "bridge.json")


def write_pointer(drop_dir) -> None:
    """(Re)write the pointer with the current drop dir. The companion does this
    on every start, so the pointer self-heals if the clone moves; the installer
    writes it once at install time."""
    p = pointer_path()
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"drop_dir": str(Path(drop_dir).resolve())}, f)
        os.replace(tmp, p)
    except OSError:
        pass  # pointer is best-effort; the env var still works


class Bridge:
    """Companion-side client of the drop dir (dir given by config.voice_drop)."""

    def __init__(self, drop_dir) -> None:
        self.dir = str(drop_dir)
        self.in_path = os.path.join(self.dir, "in.json")
        self.ack_path = os.path.join(self.dir, "in.ack")
        self.out_path = os.path.join(self.dir, "out.json")
        self.abort_path = os.path.join(self.dir, "abort.json")
        self._running = False
        self._poll = None
        # Timestamp (ms) of THIS instance's construction. out.json files with
        # seq <= _start_ms are from a PREVIOUS session and must be ignored —
        # otherwise a restart re-TTS's the old reply.
        self._start_ms = int(time.time() * 1000)
        self._last_out_seq = 0
        self.on_agent_settled = None   # (text: str) -> None
        self.on_agent_start = None     # () -> None
        self.on_error = None           # (msg: str) -> None

    # ---------------------------------------------------------------- outbound
    def steer(self, text: str) -> bool:
        """Write the transcript for the agent to inject. Returns True if written."""
        try:
            _atomic_write(self.in_path, {
                "seq": int(time.time() * 1000),
                "text": text,
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            return True
        except Exception as e:
            print(f"[bridge] steer write failed: {e}", flush=True)
            return False

    def abort(self) -> bool:
        try:
            _atomic_write(self.abort_path, {
                "seq": int(time.time() * 1000),
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            return True
        except Exception as e:
            print(f"[bridge] abort write failed: {e}", flush=True)
            return False

    # ---------------------------------------------------------------- inbound
    def _poll_loop(self) -> None:
        while self._running:
            try:
                out = _read_json(self.out_path)
                if out and isinstance(out.get("seq"), (int, float)):
                    seq = int(out["seq"])
                    if seq > self._start_ms and seq > self._last_out_seq:
                        self._last_out_seq = seq
                        text = str(out.get("text", "")).strip()
                        try:
                            os.remove(self.out_path)  # consume: TTS exactly once
                        except OSError:
                            pass
                        if text and self.on_agent_settled:
                            self.on_agent_settled(text)
            except Exception as e:
                if self.on_error:
                    self.on_error(str(e))
            time.sleep(POLL_MS / 1000.0)

    # ---------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self._running = True
        try:
            os.makedirs(self.dir, exist_ok=True)
        except Exception:
            pass
        # Tell the pi extension where this instance's drop dir is (long-lived
        # pi processes never receive an env var from us).
        write_pointer(self.dir)
        # Clear stale bridge files so we start from a clean slate (no re-TTS of
        # an old reply, no re-steer of an old prompt, no re-abort).
        for stale in (self.in_path, self.ack_path, self.out_path, self.abort_path):
            try:
                os.remove(stale)
            except FileNotFoundError:
                pass
            except OSError:
                pass
        self._poll = threading.Thread(target=self._poll_loop, daemon=True)
        self._poll.start()
        print(f"[bridge] watching {self.dir} (cleared stale files)", flush=True)

    def stop(self) -> None:
        self._running = False
