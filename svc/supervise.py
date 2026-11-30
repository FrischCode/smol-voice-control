"""svc.supervise — spawn + keep-alive the two audio.cpp servers (ASR, TTS).

The companion owns two warm audiocpp_server processes (ASR on :7071, TTS on
:7072). Spawned at startup, polled /health until ready, restarted on death.

CPU-only by design: the servers run `backend: cpu` on the cpu-portable
prebuild (33 MB, which carries its own CPU math libraries — no driver, no
vendor runtime). A laptop with nothing but a CPU is the reference platform, so
nothing here probes for, selects or pins an accelerator.
"""
from __future__ import annotations
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

# Warm forever: --idle-unload-ms 0 is the default (never unload), but we pass it
# explicitly so a future default change can't cold-start us mid-conversation.
SERVER_EXTRA = ["--no-ui", "--idle-unload-ms", "0"]


def find_server_exe(audiocpp_dir: str) -> str | None:
    """Locate audiocpp_server(.exe) under the runtime/audiocpp dir."""
    exe = "audiocpp_server.exe" if os.name == "nt" else "audiocpp_server"
    base = audiocpp_dir
    for root, dirs, files in os.walk(base):
        depth = root[len(base):].count(os.sep)
        if depth > 3:
            dirs[:] = []
            continue
        if exe in files:
            return os.path.join(root, exe)
    return None


class Server:
    def __init__(self, name: str, config: str, port: int, logpath: str,
                 exe: str, backend: str) -> None:
        self.name = name
        self.config = config
        self.port = port
        self.logpath = logpath
        self.exe = exe
        self.backend = backend
        self.proc: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self._logf = None
        self._logf_offset = 0

    def _base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def health(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self._base_url()}/health", timeout=2) as r:
                return r.status == 200
        except Exception:
            return False

    def start(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                return
            self._logf_offset = os.path.getsize(self.logpath) if os.path.exists(self.logpath) else 0
            logf = open(self.logpath, "ab")
            env = None
            if os.name != "nt":
                # The cpu-portable layout keeps the prebuild's shared
                # libraries next to the exe (flat); the Linux loader does not
                # search there by default (Windows does, for DLLs).
                libdir = os.path.dirname(os.path.abspath(self.exe))
                env = {**os.environ,
                       "LD_LIBRARY_PATH": libdir + os.pathsep + os.environ.get("LD_LIBRARY_PATH", "")}
            self.proc = subprocess.Popen(
                [self.exe, "--config", self.config, *SERVER_EXTRA],
                stdout=logf, stderr=subprocess.STDOUT, env=env)
            self._logf = logf
            print(f"[supervise] {self.name}: started pid={self.proc.pid} "
                  f"port={self.port} backend={self.backend}", flush=True)

    def stop(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=5)
                except Exception:
                    try:
                        self.proc.kill()
                    except Exception:
                        pass
            self.proc = None
            try:
                self._logf.close()
            except Exception:
                pass
            self._logf = None

    def wait_ready(self, timeout: float = 180.0) -> bool:
        """Block until /health is OK (model loaded). Returns False on crash."""
        t0 = time.time()
        while time.time() - t0 < timeout:
            if self.health():
                print(f"[supervise] {self.name}: ready in {time.time()-t0:.1f}s ({self.backend})",
                      flush=True)
                return True
            if self.proc and self.proc.poll() is not None:
                print(f"[supervise] {self.name}: exited during load "
                      f"(code={self.proc.returncode}); see {self.logpath}", flush=True)
                return False
            time.sleep(1.0)
        print(f"[supervise] {self.name}: not ready after {timeout:.0f}s", flush=True)
        return False

    def ensure_alive(self) -> bool:
        if self.proc is None or self.proc.poll() is not None:
            print(f"[supervise] {self.name}: not running, restarting", flush=True)
            self.start()
            return False
        return True


def make_servers(cfg) -> dict[str, Server]:
    """cfg: svc.config.Config. Server configs are written to runtime/ at install
    time; if missing, write them here (idempotent)."""
    exe = None
    if cfg.audiocpp_server:
        exe = str(cfg.p(cfg.audiocpp_server))
        if not os.path.exists(exe):
            print(f"[supervise] config audiocpp_server missing ({exe}); searching")
            exe = None
    if exe is None:
        exe = find_server_exe(str(cfg.audiocpp))
    if exe is None:
        raise RuntimeError(f"audiocpp_server not found under {cfg.audiocpp} - "
                           "run the installer first")

    servers = {}
    asr_family = ("parakeet_tdt" if "parakeet" in cfg.asr_model.lower()
                  else "qwen3_asr")
    # One server: ASR. TTS deliberately has no server — the v0.9.6 CPU
    # prebuild's server path is slow/hangs on kokoro_tts (measured RTF 2.5+
    # and 10-minute hangs), so TTS runs through the audiocpp_cli subprocess
    # (one process per utterance; see audio_client.synthesize_cli).
    specs = {
        "asr": (cfg.asr_port, "asr_server.json", "asr_server.log", cfg.asr_model,
                asr_family, cfg.asr_path, "asr"),
    }
    for name, (port, cfgfile, logfile, model_id, family, model_path, task) in specs.items():
        cfg_path = str(cfg.runtime / cfgfile)
        if not os.path.exists(cfg_path):
            # ASR (parakeet) measured fastest at the full logical-core count.
            write_server_config(cfg_path, model_id, family, model_path, port,
                                cfg.backend, task,
                                threads=min(32, os.cpu_count() or 8))
        log_path = str(cfg.runtime / logfile)
        servers[name] = Server(name, cfg_path, port, log_path, exe, cfg.backend)
    return servers


def write_server_config(path: str, model_id: str, family: str, model_path: str,
                        port: int, backend: str, task: str,
                        threads: int | None = None) -> None:
    """One-model audio.cpp server config (host/port/backend).

    The family is stated explicitly — the config is the single source of
    truth for what the server loads, no inference from model metadata."""
    entry = {"id": model_id, "family": family, "path": model_path,
             "task": task, "mode": "offline"}
    cfg = {
        "host": "127.0.0.1",
        "port": port,
        "backend": backend,  # "cpu": the value the cpu-portable prebuild expects
        "device": 0,
        "threads": threads or min(32, os.cpu_count() or 8),
        "lazy_load": False,
        "models": [entry],
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print(f"[supervise] wrote {path}", flush=True)
