"""svc.sah_voice — the SAH bridge: voice ⇄ SAH, two modes.

Runs alongside `svc` (the companion). No SAH core changes in either mode.

FACE MODE (default target — talk to where the operator is sitting in SAHW):
    python -m svc.sah_voice --face http://127.0.0.1:8321 \
                            --runs-root <sah-repo>/runs
  inbound  — a claimed transcript is routed by the face's `focus` (where the
             operator's page sits, `GET /api/focus`):
               focus is a run    → `POST /api/runs/<id>/message` — the face's
                                   channel decides: steer (live) or follow
                                   (ended: a new objective on the run's own log).
               focus is a fresh composer → `POST /api/runs` — the transcript
                                   spawns the session, standing in the
                                   composer's own workspace.
             abort.json → `POST /api/runs/<id>/stop` on the focused run.
  outbound — tails the followed run's log.jsonl (the run the last word went
             to). The last assistant prose once that run goes quiet (~3 s) or
             ends is written to out.json for the companion to TTS (same
             _voice_turn rule as pi: only voice-initiated turns are spoken).

LEGACY MODE (steer one named run directly, no face):
    python -m svc.sah_voice --run-dir <sah-run-dir> --sah-repo <path-to-sah>
  inbound — voice transcripts are appended to the run's control queue through
            SAH's OWN writer (sah.control.append — append-only control.md, OS
            lock, correct block format by construction; the same path
            `sah send` uses). stop_agent → the `interrupt` action (takes
            effect at the turn boundary — SAH's documented semantics).

Claim protocol (both modes): like the pi extension, the bridge claims a seq
by writing in.ack {seq, pid} BEFORE acting, so pi and SAH can share one drop
dir without double-delivery (first poller wins). A word that cannot be routed
hands its claim back (in.ack removed) so it is not lost.
"""
from __future__ import annotations
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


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


# How long a word the face refused stands unclaimed: the refusal is an answer, not a transient
# error, and re-claiming the same word every poll is a log-flooding ping-pong, not a retry. The
# word keeps its in.json — a later condition (the operator opens a workspace) still reaches it.
REFUSE_BACKOFF = 5.0


class SahVoice:
    def __init__(self, drop_dir: str, quiet_seconds: float = 3.0,
                 run_dir: str = "", sah_repo: str = "",
                 face: str = "", runs_root: str = "") -> None:
        self.drop = drop_dir
        self.quiet = quiet_seconds
        self.pid = os.getpid()
        self.face = face.rstrip("/")
        self.runs_root = runs_root
        self.run_dir = run_dir
        self.current_run = ""          # face mode: the run the last word went to
        self.control = None
        if run_dir:
            sys.path.insert(0, sah_repo)
            from sah import control  # SAH's own queue writer
            self.control = control
            self.log_path = os.path.join(run_dir, "log.jsonl")
        self._offset = 0
        self._last_assistant = ""
        self._last_text_ts = 0.0
        self._voice_turn = False
        self._acked_seqs: set[int] = set()
        self._refused: dict[int, float] = {}   # seq -> ts of its refusal (backoff window)

    # ------------------------------------------------------------------- http
    def _http(self, method: str, path: str, payload: dict | None = None):
        """One call to the face: (status, parsed-json-body-or-{}). Raises on refusal."""
        req = urllib.request.Request(
            self.face + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"}, method=method)
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(body) if body else {})

    # ---------------------------------------------------------------- inbound
    def poll_inbound(self) -> None:
        inc = _read_json(os.path.join(self.drop, "in.json"))
        if inc and isinstance(inc.get("seq"), (int, float)) and inc.get("text", "").strip():
            seq = int(inc["seq"])
            refused_ts = self._refused.get(seq)
            if refused_ts is not None and time.time() - refused_ts < REFUSE_BACKOFF:
                return  # the face refused this word moments ago: it stands, it is not a ping-pong
            ack = _read_json(os.path.join(self.drop, "in.ack"))
            if ack and ack.get("seq") == seq:
                if seq in self._acked_seqs:
                    return  # ours, already routed
                return      # claimed by another agent (e.g. pi) — not ours
            try:
                _atomic_write(os.path.join(self.drop, "in.ack"),
                              {"seq": seq, "pid": self.pid,
                               "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
            except OSError as e:
                print(f"[sah-voice] ack write failed: {e}", flush=True)
                return
            text = inc["text"].strip()
            if self.face:
                ok = self._route_face(seq, text)
            else:
                ok = self._route_legacy(seq, text)
            if not ok:
                try:
                    os.remove(os.path.join(self.drop, "in.ack"))  # word not routed: claim back
                except OSError:
                    pass
                self._acked_seqs.discard(seq)
                if seq not in self._refused:
                    print(f"[sah-voice] word stands refused ({REFUSE_BACKOFF:.0f}s backoff): {text[:60]}",
                          flush=True)
                self._refused[seq] = time.time()

        ab = _read_json(os.path.join(self.drop, "abort.json"))
        if ab and isinstance(ab.get("seq"), (int, float)):
            try:
                self._abort()
                print("[sah-voice] interrupt sent", flush=True)
            except Exception as e:
                print(f"[sah-voice] interrupt failed: {e}", flush=True)
            finally:
                try:
                    os.remove(os.path.join(self.drop, "abort.json"))
                except OSError:
                    pass

    def _route_legacy(self, seq: int, text: str) -> bool:
        try:
            self.control.append(self.run_dir, "steer", text=text, sender="svc")
        except Exception as e:
            print(f"[sah-voice] steer failed: {e}", flush=True)
            return False
        self._acked_seqs.add(seq)
        self._voice_turn = True
        print(f"[sah-voice] steer queued ({len(text)} chars)", flush=True)
        return True

    def _route_face(self, seq: int, text: str) -> bool:
        """Route the word at where the operator sits: the face's focus decides
        spawn (fresh composer) vs message (a run; the face picks steer/follow)."""
        try:
            _, focus = self._http("GET", "/api/focus")
            run = str(focus.get("run") or "")
            cwd = str(focus.get("cwd") or "")
            if run:
                _, ans = self._http("POST", f"/api/runs/{run}/message", {"text": text})
                self.current_run = str(ans.get("run") or run)
                print(f"[sah-voice] word posted to {run} ({len(text)} chars, "
                      f"{ans.get('channel', '?')})", flush=True)
            else:
                if not cwd:
                    if seq not in self._refused:  # the reason once; the backoff line carries the rest
                        print("[sah-voice] REFUSED: a fresh composer names no workspace — "
                              "the face's own tree is the stand it answers with", flush=True)
                    return False
                _, ans = self._http("POST", "/api/runs", {"task": text, "cwd": cwd})
                self.current_run = str(ans.get("run_id") or "")
                print(f"[sah-voice] session started as {self.current_run} "
                      f"({len(text)} chars)", flush=True)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")[:200]
            except Exception:
                pass
            print(f"[sah-voice] face refused the word: {e} {detail}", flush=True)
            return False
        except urllib.error.URLError as e:
            print(f"[sah-voice] face unreachable: {e}", flush=True)
            return False
        except Exception as e:
            print(f"[sah-voice] route failed: {e}", flush=True)
            return False
        self._acked_seqs.add(seq)
        # Tail from where the log stood when the word was posted: on a fresh spawn
        # that is zero, on a steer/follow it is the run's existing conversation —
        # reading from zero would re-emit the old last reply as the answer to the
        # new word before the new word's answer is even written.
        try:
            log_path = self._log_path()
            self._offset = os.path.getsize(log_path) if log_path else 0
        except OSError:
            self._offset = 0
        self._last_assistant = ""
        self._voice_turn = True
        return True

    def _abort(self) -> None:
        if self.face:
            _, focus = self._http("GET", "/api/focus")
            run = str(focus.get("run") or "")
            if not run:
                print("[sah-voice] nothing to stop: the page sits in a fresh composer",
                      flush=True)
                return
            self._http("POST", f"/api/runs/{run}/stop")
        else:
            self.control.append(self.run_dir, "interrupt", sender="svc")

    # ---------------------------------------------------------------- outbound
    def _log_path(self) -> str:
        if self.face:
            if not self.current_run:
                return ""
            return os.path.join(self.runs_root, self.current_run, "log.jsonl")
        return self.log_path

    def poll_outbound(self) -> None:
        """Tail the followed run's log; speak the last assistant prose when quiet."""
        log_path = self._log_path()
        if not log_path:
            return
        try:
            size = os.path.getsize(log_path)
        except OSError:
            return
        if size < self._offset:
            self._offset = 0  # log truncated/rotated
        if size == self._offset:
            # quiet window check on the text we already have
            if (self._voice_turn and self._last_assistant
                    and time.time() - self._last_text_ts > self.quiet):
                self._emit()
            return
        try:
            with open(log_path, "rb") as f:
                f.seek(self._offset)
                chunk = f.read().decode("utf-8", "replace")
                self._offset = f.tell()
        except OSError:
            return
        ended = False
        for line in chunk.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            if o.get("kind") == "message" and o.get("role") == "assistant" \
                    and (o.get("text") or "").strip():
                self._last_assistant = o["text"].strip()
                self._last_text_ts = time.time()
            elif o.get("kind") == "ended":
                ended = True
        if ended and self._voice_turn and self._last_assistant:
            self._emit()

    def _emit(self) -> None:
        text, self._last_assistant = self._last_assistant, ""
        self._voice_turn = False
        if not text:
            return
        _atomic_write(os.path.join(self.drop, "out.json"),
                      {"seq": int(time.time() * 1000), "text": text,
                       "ts": time.strftime("%Y-%m-%dT%H:%M:%S")})
        print(f"[sah-voice] reply for TTS ({len(text)} chars)", flush=True)

    # ------------------------------------------------------------------ loop
    def run(self) -> None:
        where = (f"face={self.face} runs_root={self.runs_root}" if self.face
                 else f"run_dir={self.run_dir}")
        print(f"[sah-voice] {where} drop={self.drop} (Ctrl+C to stop)", flush=True)
        try:
            while True:
                self.poll_inbound()
                self.poll_outbound()
                time.sleep(0.3)
        except KeyboardInterrupt:
            print("\n[sah-voice] bye", flush=True)


def main() -> None:
    # Make the svc dir importable whether we run as `python -m svc.sah_voice`
    # or `python svc/sah_voice.py`.
    svc_dir = os.path.dirname(os.path.abspath(__file__))
    if svc_dir not in sys.path:
        sys.path.insert(0, svc_dir)
    from config import load

    ap = argparse.ArgumentParser(description="SVC <-> SAH bridge (face mode: talk to where the operator sits)")
    ap.add_argument("--face", default="",
                    help="SAHW face URL, e.g. http://127.0.0.1:8321 (face mode)")
    ap.add_argument("--runs-root", default="",
                    help="the runs root the face launches into (face mode; for tailing replies)")
    ap.add_argument("--run-dir", default="",
                    help="legacy mode: the SAH run directory to steer directly")
    ap.add_argument("--sah-repo", default="",
                    help="legacy mode: path to the SAH repo (for importing sah.control)")
    ap.add_argument("--config", default="", help="SVC config.json (for the drop dir)")
    ap.add_argument("--quiet-seconds", type=float, default=3.0,
                    help="log-quiet time before a mid-run reply is spoken (default 3)")
    a = ap.parse_args()
    if bool(a.face) == bool(a.run_dir):
        ap.error("exactly one of --face (with --runs-root) or --run-dir (with --sah-repo)")
    if a.face and not a.runs_root:
        ap.error("--face needs --runs-root (the runs root the face launches into)")
    if a.run_dir and not a.sah_repo:
        ap.error("--run-dir needs --sah-repo (legacy mode imports sah.control)")
    if a.config and os.path.exists(a.config):
        drop = str(load(Path(os.path.dirname(os.path.abspath(a.config)))).voice_drop)
    else:
        drop = str(load().voice_drop)
    SahVoice(drop, a.quiet_seconds, run_dir=a.run_dir, sah_repo=a.sah_repo,
             face=a.face, runs_root=a.runs_root).run()


if __name__ == "__main__":
    main()
