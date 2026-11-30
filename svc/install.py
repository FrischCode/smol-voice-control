"""svc.install — the SVC installer wizard.

  install.bat  (Windows)   /   ./install.sh (Linux)
  → python svc/install.py [--yes] [--no-pi]

Steps (each idempotent; re-running skips what's already done):
  1. preflight (os/arch/python)                     7. voice ref (optional)
  2. venv + deps (runtime/venv)                     8. smoke test (speak + hear back)
  3. audio.cpp prebuild (MANIFEST pin, sha256)      9. SAH + pi extension (agent wiring)
  4. models via audio.cpp's model_manager           10. config.json + start the service
  5. input / output device
  6. keys (clicker or custom)

Everything lands under the clone: runtime/audiocpp, runtime/venv, runtime/voice,
config.json at the root. Move the clone, keep the setup.
"""
from __future__ import annotations
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
import urllib.request
import venv
import zipfile
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / "runtime"
AUDIOCPP = RUNTIME / "audiocpp"
VENV = RUNTIME / "venv"
MANIFEST = ROOT / "MANIFEST.json"

DEPS = ["sounddevice", "soundfile", "numpy", "scipy", "huggingface_hub"]
WIN_DEPS = ["pywin32"]  # Raw Input window machinery for clicker isolation
SMOKE_TEXT = "Hello! If you can hear this voice, the loop is alive."


def say(msg: str = "") -> None:
    print(f"[svc-install] {msg}", flush=True)


def ask(prompt: str, default: str = "") -> str:
    d = f" ({default})" if default else ""
    while True:
        try:
            v = input(f"  {prompt}{d}: ").strip()
        except EOFError:
            v = default
        # A stray clicker press (e.g. its TAB) can land in a text prompt:
        # non-printable characters carry no answer, so drop them.
        v = "".join(ch for ch in v if ch.isprintable()).strip()
        if v or default:
            return v or default
        say("  (give me a value)")


def ask_yn(prompt: str, default: bool = True) -> bool:
    d = "Y/n" if default else "y/N"
    while True:
        try:
            v = input(f"  {prompt} [{d}]: ").strip().lower()
        except EOFError:
            v = ""
        if not v:
            return default
        if v in ("y", "yes"):
            return True
        if v in ("n", "no"):
            return False


def run(cmd, **kw) -> subprocess.CompletedProcess:
    say("$ " + " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], cwd=str(ROOT), **kw)


# ------------------------------------------------------------------ 1 preflight
def preflight() -> str:
    system = platform.system().lower()
    if system not in ("windows", "linux") or platform.machine().lower() not in ("amd64", "x86_64"):
        raise SystemExit(f"unsupported platform: {system}/{platform.machine()} (v1: win/linux x64)")
    if sys.version_info < (3, 10):
        raise SystemExit(f"Python 3.10+ required (found {sys.version})")
    return "win" if system == "windows" else "linux"


# ------------------------------------------------------------------ 2 venv
def venv_python() -> Path:
    py = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if VENV.exists() and py.exists():
        # Verify a previous run actually finished - a failed install leaves a
        # half-filled venv that would otherwise be reused silently.
        probe = ["sounddevice", "soundfile", "numpy", "scipy"]
        r = subprocess.run([str(py), "-c",
                            "import " + ", ".join(probe)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            return py
        say("(existing venv is incomplete - recreating)")
        shutil.rmtree(VENV)
    say("creating venv (runtime/venv) ...")
    venv.create(VENV, with_pip=True)
    py = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    deps = DEPS + (WIN_DEPS if os.name == "nt" else [])
    say("installing deps: " + " ".join(deps))
    r = run([py, "-m", "pip", "install", "--quiet", "--upgrade", "pip"] + deps)
    if r.returncode != 0:
        raise SystemExit(f"pip failed (exit {r.returncode}) - see the error above; "
                         "fix it and re-run the installer")
    install_key_driver(py)
    return py


def is_wsl() -> bool:
    """WSL2: the kernel is on the Windows side, /dev/input is empty, and the
    distro cannot ship its headers - the X11 backend is the only usable key
    path there, so pynput's evdev dep must not be built."""
    try:
        with open("/proc/version", encoding="utf-8") as f:
            return "microsoft" in f.read().lower()
    except OSError:
        return False


# System shared libraries the prebuild / audio layer may need, mapped to the
# distro's package name per package manager. Extending this table is how new
# minimal-distro failures get fixed.
SYS_LIB_PKGS = {
    "apt-get": {"libgomp.so.1": "libgomp1",
                "libportaudio.so": "libportaudio2", "libportaudio.so.2": "libportaudio2",
                "libpulse.so.0": "libpulse0",
                "libasound.so.2": "libasound2",
                "libstdc++.so.6": "libstdc++6"},
    "dnf": {"libgomp.so.1": "libgomp", "libportaudio.so": "portaudio",
            "libportaudio.so.2": "portaudio", "libpulse.so.0": "libpulse",
            "libasound.so.2": "alsa-lib", "libstdc++.so.6": "libstdc++"},
    "pacman": {"libgomp.so.1": "libgomp", "libportaudio.so": "portaudio",
               "libportaudio.so.2": "portaudio", "libpulse.so.0": "pulseaudio",
               "libasound.so.2": "alsa-lib", "libstdc++.so.6": "libstdc++"},
    "zypper": {"libgomp.so.1": "libgomp", "libportaudio.so": "portaudio",
               "libportaudio.so.2": "portaudio", "libpulse.so.0": "pulseaudio-libs",
               "libasound.so.2": "alsa-libs", "libstdc++.so.6": "libstdc++"},
}
_MGR_INSTALL = {"apt-get": ["install", "-y"], "dnf": ["install", "-y"],
                "pacman": ["-S", "--noconfirm"],
                "zypper": ["install", "--non-interactive"]}


def _install_packages(mgr: str, pkgs: list[str], assume_yes: bool) -> bool:
    """Install distro packages with the given manager. apt updates its
    (possibly empty on a fresh distro) package lists first."""
    prefix = [] if os.geteuid() == 0 else ["sudo"]
    cmd = prefix + [mgr] + _MGR_INSTALL[mgr] + pkgs
    if not (assume_yes or ask_yn(f"install {', '.join(pkgs)} with: {' '.join(cmd)} ?", True)):
        return False
    if mgr == "apt-get":
        subprocess.run(prefix + [mgr, "update"], stdout=subprocess.DEVNULL)
    return subprocess.run(cmd).returncode == 0


def ensure_portaudio(assume_yes: bool) -> None:
    """Linux: the audio I/O layer needs the system PortAudio library
    (sounddevice links against it; the audio.cpp prebuild ships its own math
    libraries but not the audio stack). Probe with ctypes; when missing,
    install it with the distro's package manager."""
    import ctypes
    def found() -> bool:
        for name in ("libportaudio.so", "libportaudio.so.2"):
            try:
                ctypes.CDLL(name)
                return True
            except OSError:
                pass
        return False
    if found():
        return
    say("\n-- portaudio -----------------------------------------------------")
    say("system PortAudio library not found (needed for mic capture + playback).")
    for mgr, pkgs_map in SYS_LIB_PKGS.items():
        pkg = pkgs_map.get("libportaudio.so")
        if not (shutil.which(mgr) and pkg):
            continue
        if _install_packages(mgr, [pkg], assume_yes) and found():
            say(f"portaudio installed via {mgr}")
            return
        raise SystemExit(f"{mgr} ran but PortAudio is still missing - install {pkg} manually")
    raise SystemExit("PortAudio not found and no known package manager "
                     "(apt-get/dnf/pacman/zypper) - install portaudio manually")


def ensure_system_libs(assume_yes: bool) -> None:
    """Linux: verify the prebuild's dynamic dependencies. The cpu-portable
    archive carries its own math libraries (flat, next to the exe), so ldd
    runs with those made resolvable; whatever remains unresolved is a SYSTEM
    library (e.g. libgomp on a minimal distro). Known ones are installed via
    the distro's package manager; unknown ones fail with the list."""
    if os.name == "nt":
        return
    exe = next(iter(AUDIOCPP.rglob("audiocpp_server*")), None)
    if exe is None:
        return
    env = {**os.environ, "LD_LIBRARY_PATH": str(AUDIOCPP)}

    def missing_libs() -> set:
        out = subprocess.run(["ldd", str(exe)], capture_output=True, text=True,
                             env=env).stdout
        return {line.split("=>", 1)[0].strip() for line in out.splitlines()
                if "not found" in line}
    missing = missing_libs()
    if not missing:
        return
    for mgr, pkgs_map in SYS_LIB_PKGS.items():
        if not shutil.which(mgr):
            continue
        pkgs, unknown = [], []
        for lib in sorted(missing):
            pkg = pkgs_map.get(lib)
            (pkgs if pkg else unknown).append(pkg or lib)
        if unknown:
            continue  # this manager's mapping is incomplete - try the next
        if not pkgs:
            return
        say("\n-- system libraries ------------------------------------------------")
        say(f"prebuild needs system libraries: {', '.join(sorted(missing))}")
        if _install_packages(mgr, sorted(set(pkgs)), assume_yes):
            still = missing_libs()
            if not still:
                say(f"installed via {mgr} - prebuild deps resolved")
                return
            raise SystemExit(f"{mgr} ran but still missing:\n  " +
                             "\n  ".join(sorted(still)))
        raise SystemExit(f"install aborted - do it manually (packages: "
                         f"{', '.join(sorted(set(pkgs)))}), then re-run")
    raise SystemExit("prebuild needs system libraries this installer cannot map:\n  " +
                     "\n  ".join(sorted(missing)) +
                     "\nfind the distro packages providing them, install, and re-run")


def install_key_driver(py: Path) -> None:
    """Install the PTT key driver (pynput) for this platform and check it.

    windows: stock pynput (LL keyboard hook; Raw Input clicker isolation is
             separate and needs no pip deps).
    linux:   stock pynput (X11 + evdev backends). Building `evdev` needs
             kernel headers; a failure exits with the fix spelled out.
    wsl:     pynput WITHOUT its evdev dep (unbuildable in WSL, and WSL2
             exposes no /dev/input anyway) + the pure-Python X11 backend
             deps; an empty ~/.Xauthority is created so Xlib can connect -
             WSLg's X server accepts null auth.
    """
    if os.name != "nt" and is_wsl():
        say("key driver: pynput X11 backend (WSLg; /dev/input is empty in WSL2)")
        r = run([py, "-m", "pip", "install", "--quiet", "pynput", "--no-deps",
                 "python3-xlib", "six", "typing-extensions"])
        if r.returncode == 0:
            auth = Path.home() / ".Xauthority"
            if not auth.exists():
                auth.touch()
                say(f"created empty {auth} (Xlib needs the file; WSLg X uses null auth)")
    else:
        say("key driver: pynput")
        r = run([py, "-m", "pip", "install", "--quiet", "pynput"])
    if r.returncode != 0:
        if os.name != "nt":
            raise SystemExit("key driver install failed - building `evdev` needs kernel headers:\n"
                             "  sudo apt-get install linux-headers-$(uname -r)   then re-run the installer")
        raise SystemExit(f"key driver install failed (pip exit {r.returncode})")


# ------------------------------------------------------------------ 3 prebuild
def load_manifest() -> dict:
    with open(MANIFEST, encoding="utf-8") as f:
        return json.load(f)


def download_prebuild(plat: str) -> Path:
    """→ path of the extracted audiocpp dir. Skips when already present.

    The cpu-portable prebuild, always: the product is CPU-only by design, and
    the 33 MB archive carries its own CPU math libraries — no driver, no vendor
    runtime, runs anywhere."""
    exe = AUDIOCPP.rglob("audiocpp_server" + (".exe" if plat == "win" else ""))
    if any(exe):
        say(f"audio.cpp already at {AUDIOCPP} (skipping download)")
        return AUDIOCPP
    ac = load_manifest()["audiocpp"]
    key = f"{plat}-cpu"
    a = ac["assets"][key]
    url, fname = a["url"], Path(a["file"]).name
    dest = RUNTIME / fname
    if not dest.exists():
        say(f"downloading {a['file']} ...")
        t0 = time.time()
        with urllib.request.urlopen(url, timeout=600) as r, open(dest, "wb") as f:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
        say(f"  {dest.stat().st_size/1048576:.0f} MB in {time.time()-t0:.0f}s")
    sha = hashlib.sha256(dest.read_bytes()).hexdigest()
    if a.get("sha256") and a["sha256"] != "PENDING":
        if sha != a["sha256"]:
            raise SystemExit(f"sha256 MISMATCH for {fname}:\n  expected {a['sha256']}\n  got      {sha}\n"
                             "Aborting - the download (or the manifest) does not match the pinned value.")
    elif a.get("sha256") == "PENDING":
        say(f"NOTE: manifest sha256 not pinned yet - recording {sha}")
        manifest_ = load_manifest()
        manifest_["audiocpp"]["assets"][key]["sha256"] = sha
        with open(MANIFEST, "w", encoding="utf-8") as f:
            json.dump(manifest_, f, indent=2)
            f.write("\n")
    say(f"extracting -> {AUDIOCPP} (flat layout: exe + DLLs at the archive root)")
    AUDIOCPP.mkdir(parents=True, exist_ok=True)
    if dest.suffix == ".zip":
        with zipfile.ZipFile(dest) as z:
            z.extractall(AUDIOCPP)
    else:
        with tarfile.open(dest) as t:
            t.extractall(AUDIOCPP)
    exe_found = list(AUDIOCPP.rglob("audiocpp_server" + (".exe" if plat == "win" else "")))
    if not exe_found:
        raise SystemExit(f"audiocpp_server not found after extraction under {AUDIOCPP}")
    say(f"audio.cpp ready: {exe_found[0]}")
    return AUDIOCPP


def _so_present(so: str) -> bool:
    r = subprocess.run(["ldconfig", "-p"], capture_output=True, text=True)
    return so in (r.stdout or "")


# ------------------------------------------------------------------ 4 models
def install_models(py: Path, manifest: dict, asr_pkg: str) -> dict:
    """Pull ASR + TTS models through audio.cpp's own model_manager.

    The v0.9.6 release zips BUNDLE tools/model_manager_v2.py + model_specs/,
    so no repo clone is needed — the prebuild is self-sufficient. Model files
    land in runtime/audiocpp/models/. → {asr_path, tts_path} (glob-verified).
    """
    ac = manifest["audiocpp"]
    manager = AUDIOCPP / "tools" / "model_manager_v2.py"
    if not manager.exists():
        raise SystemExit(f"bundled model manager missing: {manager} - prebuild corrupted? re-run install")
    models_dir = AUDIOCPP / "models"
    models_dir.mkdir(parents=True, exist_ok=True)

    # Per-package markers: a re-run installs only what is missing, so a changed
    # model choice picks up the new package without re-downloading the other.
    missing = [pkg for pkg in [asr_pkg, ac["models"]["tts"]]
               if not (models_dir / f".svc-installed-{pkg}").exists()]
    if not missing:
        say("models already installed")
    for pkg in missing:
        say(f"installing model package: {pkg}")
        r = subprocess.run(
            [str(py), str(manager), "install", pkg,
             "--models-root", str(models_dir)],
            cwd=str(AUDIOCPP))
        if r.returncode != 0:
            raise SystemExit(f"model_manager failed for {pkg} (see output above)")
        (models_dir / f".svc-installed-{pkg}").write_text(
            time.strftime("%Y-%m-%dT%H:%M:%S"), encoding="utf-8")

    asr_dir = ("Parakeet-TDT-0.6B-v3-GGUF" if "parakeet" in asr_pkg
               else "Qwen3-ASR-1.7B-GGUF")
    asr = sorted((models_dir / asr_dir).glob("*.gguf"))
    tts_dir_name = {"tiny_voca": "tiny-voca-GGUF",
                    "kokoro": "Kokoro-82M-GGUF",
                    "moss": "MOSS-TTS-Nano-100M-GGUF"}
    tts_key = next((k for k in tts_dir_name
                    if ac["models"]["tts"].startswith(k)), "")
    if not tts_key:
        raise SystemExit(f"no known TTS package dir for {ac['models']['tts']!r} - "
                         "extend tts_dir_name in install.py")
    tts_dir = models_dir / tts_dir_name[tts_key]
    tts = sorted(tts_dir.glob("*.gguf")) if tts_dir.exists() else []
    if not asr:
        raise SystemExit(f"ASR GGUF not found under {models_dir} after install - "
                         "check the model manager output above")
    if not tts:
        raise SystemExit(f"TTS GGUF not found under {tts_dir} after install - "
                         "check the model manager output above")
    return {"asr_path": str(asr[0]), "tts_path": str(tts[0])}


# ------------------------------------------------------------------ 5 devices
def pick_devices(py: Path) -> tuple[str, str]:
    say("\nInput devices:")
    code = (
        "import sounddevice as sd, json, sys\n"
        "out=[]\n"
        "for i,d in enumerate(sd.query_devices()):\n"
        "    if d.get('max_input_channels',0)>=1: out.append((i,d['name']))\n"
        "print(json.dumps(out))\n"
        "out=[]\n"
        "for i,d in enumerate(sd.query_devices()):\n"
        "    if d.get('max_output_channels',0)>=1: out.append((i,d['name']))\n"
        "print(json.dumps(out))\n"
    )
    r = subprocess.run([str(py), "-c", code], capture_output=True, text=True, cwd=str(ROOT))
    lines = [l for l in r.stdout.splitlines() if l.strip().startswith("[")]
    if len(lines) < 2:
        raise SystemExit("audio enumeration failed:\n" + r.stderr[-500:])
    ins, outs = json.loads(lines[0]), json.loads(lines[1])
    for i, (idx, name) in enumerate(ins):
        print(f"    [{i}] {name}")
    c = int(ask("input device #", "0"))
    input_device = ins[c][1]
    say("\nOutput devices:")
    for i, (idx, name) in enumerate(outs):
        print(f"    [{i}] {name}")
    c = int(ask("output device #", "0"))
    output_device = outs[c][1]
    return input_device, output_device


# ------------------------------------------------------------------ 6 keys
def pick_keys() -> dict:
    """Keyboard PTT path (no clicker, or Linux): a global key listener reacts
    to the configured keys from ANY keyboard. Windows clicker users go through
    pick_clicker() instead (device-isolated)."""
    if ask_yn("Use Tab (talk) / Up (stop audio) / Down (stop agent)?", True):
        return {"ptt": "tab", "stop_audio": "up", "stop_agent": "down"}
    from input_keys import capture_key
    keys = {}
    for action, label in (("ptt", "Talk (push-to-talk)"),
                          ("stop_audio", "Stop audio"),
                          ("stop_agent", "Stop agent")):
        keys[action] = capture_key(f"{label} - press the key now")
        say(f"  {label} = {keys[action]!r}")
    return keys


def pick_clicker() -> tuple[str, dict, dict]:
    """Windows clicker calibration, via Raw Input (svc.rawinput).

    → (device marker, key_scans, key_modes).

    A global key listener (pynput) would fire from EVERY keyboard on the
    machine - typing anywhere would toggle PTT. Raw Input sees all keyboards
    too, but lets us filter by device, so the companion reacts to the
    clicker ONLY. This step identifies that device interactively, with no
    timer and no "press any key to start": for each button, the prompt names
    the button on the remote, and the FIRST key event that arrives (from any
    device) is the answer. The installer shows exactly what it caught -
    device name, scan code, edge mode - and the user accepts (ENTER) or
    presses again (r) if the wrong device was grabbed (e.g. the physical
    keyboard).

    Edge mode per key (2.4 GHz clicker buttons often do NOT set the release
    flag on either edge, so the flag alone is untrustworthy):
      "edge"   - first event of a press has the release flag CLEAR -> act on
                 the press edge (normal keyboards).
      "toggle" - first event has the flag SET (both edges look like 'up') ->
                 the device emits two events per press; the first of each
                 pair is the press, so state is toggled.
    """
    from collections import Counter
    from rawinput import ProbeSession
    say("\n-- clicker -------------------------------------------------------")
    say("Clicker calibration: for each button below, press THAT")
    say("button on the remote when asked. What gets caught is shown -")
    say("the wrong device, press r and try again.")
    say("")
    say("  1. TALK        the button you'll hold to talk")
    say("  2. STOP AUDIO  stops the voice mid-sentence")
    say("  3. STOP AGENT  stops the agent mid-thought")
    scans: dict[str, int] = {}
    modes: dict[str, str] = {}
    devices: list[str] = []
    session = ProbeSession()
    session.open()
    try:
        for i, (action, label) in enumerate(
                (("ptt", "TALK"), ("stop_audio", "STOP AUDIO"),
                 ("stop_agent", "STOP AGENT")), 1):
            say("")
            say(f"  [{i}/3] now press [{label}]")
            while True:
                events = session.capture(timeout_s=60.0)
                if not events:
                    say("  (no clean press caught - is the remote on? asking again)")
                    continue
                scan = Counter(e["scan"] for e in events).most_common(1)[0][0]
                first = next(e for e in events if e["scan"] == scan)
                mode = "edge" if (first["flags"] & 1) == 0 else "toggle"
                dev = first["device"]
                print(f"        caught scan={scan:#04x} mode={mode} "
                      f"from {dev[:56]}", flush=True)
                r = input("        ENTER = ok, r = press again: ").strip().lower()
                if r != "r":
                    scans[action] = scan
                    modes[action] = mode
                    devices.append(dev)
                    break
    finally:
        session.close()
    if not devices:
        raise SystemExit("clicker calibration cancelled")

    if len(set(devices)) == 1:
        marker = devices[0]
    else:
        # Different names for the three buttons (some clickers enumerate per-
        # interface): use the shortest common prefix as the marker.
        common = os.path.commonprefix(devices)
        marker = common if len(common) >= 8 else devices[0]
        say(f"  note: three different device names seen - marker={marker[:48]}...")
    return marker, scans, modes


def _find_sah_on_path() -> str:
    """→ the SAH tree dir when SAH's own launcher is on PATH (it lives at the
    tree root), else "". The PATH probe is machine-agnostic: whoever set up
    SAH put its launcher somewhere findable, so we ask PATH, not guesses."""
    for name in ("sah-call", "sah"):
        hit = shutil.which(name)
        if hit:
            return str(Path(os.path.realpath(hit)).parent)
    return ""


def pick_sah(assume_yes: bool, prev) -> str:
    """SAH step — the pi step's shape, exactly: one question, one path prompt
    (the machine's candidate as the parenthesized default, like pi's
    extensions dir), one 'saved -> …' line. Candidate, best first: the
    previous config's sah_root (the operator's own prior answer, and where
    their face actually runs), then the PATH probe (the sah-call launcher
    lives at the tree root; another tree can hold PATH, so it stays a
    default the operator can replace, never an answer)."""
    say("\n-- SAH -----------------------------------------------------------")
    if assume_yes:
        say(f"(--yes: keeping config sah_root: {prev.sah_root or 'none'})")
        return prev.sah_root
    guess = ""
    if prev.sah_root and Path(prev.sah_root).exists():
        guess = prev.sah_root
    else:
        guess = _find_sah_on_path()
    if not ask_yn("Do you run SAH (Smol Agentic Harness) on this machine?", bool(guess)):
        say("nothing to install - the SAH side is the on-demand bridge")
        say("(python -m svc.sah_voice, see the README's SAH section)")
        return ""
    p = ask("path to your SAH tree", guess).strip()
    p = str(Path(p).expanduser())
    if p and not Path(p).exists():
        say(f"  note: {p} does not exist - saving it anyway")
    say(f"saved sah_root -> {p}")
    say(f"to voice a run: python -m svc.sah_voice --face http://127.0.0.1:8321 "
        f"--runs-root {os.path.join(p, 'runs')}")
    return p


def start_service(plat: str) -> None:
    """Launch the companion detached (it is the service; stop.bat/stop.sh
    stop it via runtime/companion.pid)."""
    bat = str(ROOT / "svc.bat")
    sh = str(ROOT / "svc.sh")
    if plat == "win":
        # Launch the .bat DIRECTLY: CreateProcess wraps batch files in cmd
        # itself, and CREATE_NEW_CONSOLE gives it its own visible console
        # (you see the ready line) that survives the installer exiting. No
        # 'start'/'cmd /c' nesting - that quote layer mangles the path and
        # dies with a 'Windows cannot find' modal (measured).
        subprocess.Popen([bat], close_fds=True,
                         creationflags=0x00000010)  # CREATE_NEW_CONSOLE
    else:
        out = open(ROOT / "runtime" / "svc.out", "ab")
        subprocess.Popen([sh], start_newsession=True, cwd=str(ROOT),
                         stdout=out, stderr=subprocess.STDOUT)
    say("the voice service is starting (its own console window)")
    say("stop it later with " + ("stop.bat" if plat == "win" else "./stop.sh"))


# ------------------------------------------------------------------ 7 voice
def pick_tts_voice(assume_yes: bool) -> str:
    """The agent's speaking voice: one of tiny-voca's two built-in voices.
    F2 (female) is the default; M2 (male) on request. Voice cloning is not
    part of the product (the built-in set is the surface)."""
    say("\n-- voice ---------------------------------------------------------")
    if assume_yes:
        say("(--yes: default voice F2)")
        return "F2"
    say("The agent speaks with one of two built-in voices (no voice cloning -")
    say("the built-in set is the product).")
    say("  F2 - female   M2 - male")
    v = ask("voice (Enter = F2)", "F2").strip().upper() or "F2"
    if v not in ("F2", "M2"):
        v = "F2"
        say(f"(unrecognized {v!r} - using F2)")
    return v


# ------------------------------------------------------------------ 8+9+10
def find_exe(plat: str) -> str:
    name = "audiocpp_server.exe" if plat == "win" else "audiocpp_server"
    found = list(AUDIOCPP.rglob(name))
    return str(found[0]) if found else ""


def main() -> None:
    # The banner carries S ╲╱ C box-drawing, which is outside cp1252 (the
    # default Windows console code page): print would UnicodeEncode-crash the
    # installer before the first question. UTF-8 with a replace fallback
    # (legacy consoles render ? instead of dying).
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    import argparse
    ap = argparse.ArgumentParser(description="SVC installer")
    ap.add_argument("--yes", action="store_true", help="accept defaults everywhere")
    ap.add_argument("--no-pi", action="store_true", help="skip the pi-extension step")
    args = ap.parse_args()

    # The banner prints once: the pass-through re-exec below skips it.
    if os.environ.get("SVC_INSTALL_PASSTHRU") != "1":
        say("=" * 60)
        say(" S ╲╱ C •  Smol Voice Control  (installer)")
        say("=" * 60)
    plat = preflight()
    # CPU-only by design: the 33 MB cpu-portable prebuild runs on a laptop with
    # no graphics driver and no vendor runtime — that is the product.
    backend = "cpu"
    say(f"platform={plat} backend={backend}")

    if plat == "linux":
        ensure_portaudio(args.yes)

    from config import load
    prev = load()  # the user's existing choices, preserved across re-runs

    say("\n-- venv ----------------------------------------------------------")
    py = venv_python()

    # The wizard must run inside the venv it just built: the smoke test and
    # the interactive key capture import venv packages in-process, and the
    # launcher starts us with the system python. Re-exec once under the venv
    # python - the same interpreter the product runs in (svc.sh / svc.bat).
    # Unresolved paths on purpose: a venv's python is a SYMLINK to the base
    # interpreter, so resolving both sides would make them look identical
    # and the re-exec would never happen.
    if os.path.abspath(sys.executable) != os.path.abspath(str(py)):
        os.environ["SVC_INSTALL_PASSTHRU"] = "1"
        r = subprocess.run([str(py), str(Path(__file__).resolve()), *sys.argv[1:]])
        raise SystemExit(r.returncode)

    say("\n-- audio.cpp prebuild --------------------------------------------")
    manifest = load_manifest()
    download_prebuild(plat)

    if plat == "linux":
        ensure_system_libs(args.yes)

    say("\n-- models (via audio.cpp model manager) --------------------------")
    asr_pkg = manifest["audiocpp"]["models"]["asr_cpu"]
    say(f"ASR package: {asr_pkg}")
    paths = install_models(py, manifest, asr_pkg)

    say("\n-- devices -------------------------------------------------------")
    if args.yes:
        input_device, output_device = prev.input_device, prev.output_device
        say(f"(--yes: keeping config devices: in={input_device or 'default'} out={output_device or 'default'})")
    else:
        input_device, output_device = pick_devices(py)

    # ------------------------------------------------ clicker vs keyboard
    # Windows + clicker: Raw Input device isolation (the companion reacts to
    # the clicker ONLY - typing on any other keyboard never triggers it).
    # Otherwise: a global key listener on the configured keys.
    input_clicker = key_scans = key_modes = ""
    say("\n-- keys ----------------------------------------------------------")
    if plat == "win" and args.yes and prev.input_clicker:
        input_clicker, key_scans, key_modes = prev.input_clicker, prev.key_scans, prev.key_modes
        keys = prev.keys
        say(f"(--yes: keeping clicker device {input_clicker[:48]}...)")
    elif plat == "win" and not args.yes and ask_yn("Do you have a 2.4 GHz presentation clicker?", True):
        input_clicker, key_scans, key_modes = pick_clicker()
        keys = {"ptt": "tab", "stop_audio": "up", "stop_agent": "down"}
    else:
        if plat != "win":
            say("(device isolation is a Windows feature - using global keys)")
        keys = {"ptt": "tab", "stop_audio": "up", "stop_agent": "down"} if args.yes else pick_keys()

    if args.yes and prev.tts_voice:
        tts_voice = prev.tts_voice
        say(f"(--yes: keeping voice: {tts_voice})")
    else:
        tts_voice = pick_tts_voice(args.yes)

    # ---------------------------------------------------------- config
    from config import Config, save
    exe = find_exe(plat)
    # A pre-existing config.json belongs to the user: re-runs keep their port
    # choices (where 7071/7072 are already taken by something else, they are set
    # once and the installer never fights over them again).
    prev = load()
    cfg = Config(
        backend=backend,
        asr_port=prev.asr_port,
        tts_port=prev.tts_port,
        asr_path=paths["asr_path"],
        tts_path=paths["tts_path"],
        input_device=input_device,
        output_device=output_device,
        keys=keys,
        input_clicker=input_clicker,
        key_scans=key_scans if isinstance(key_scans, dict) else {},
        key_modes=key_modes if isinstance(key_modes, dict) else {},
        tts_voice=tts_voice,
        audiocpp_server=exe,
    )

    say("\n-- smoke test ----------------------------------------------------")
    if not smoke(py, cfg):
        raise SystemExit(1)

    # ------------------------------------------------- agent wiring (post-gate)
    # The smoke proved the loop is alive; only now do we wire the agents.
    sah_root = pick_sah(args.yes, prev)
    cfg.sah_root = sah_root

    say("\n-- pi ------------------------------------------------------------")
    if args.no_pi:
        say("(--no-pi: skipping)")
    elif ask_yn("Do you run pi (the coding agent) on this machine?", True):
        pi_dir = Path(ask("pi extensions dir", "~/.pi/agent/extensions")).expanduser()
        pi_dir.mkdir(parents=True, exist_ok=True)
        target = pi_dir / "svc-voice.ts"
        shutil.copy(ROOT / "pi" / "voice-companion.ts", target)
        # Tell pi where the drop dir is: the extension reads the per-user
        # pointer file (pi never receives an env var from us), so write it
        # now - the companion rewrites it on every start.
        from bridge import write_pointer, pointer_path
        write_pointer(cfg.voice_drop)
        say(f"copied -> {target}")
        say(f"bridge pointer -> {pointer_path()}  (drop dir {cfg.voice_drop})")
        say("in pi: /reload (or restart pi) - then walk around and talk")

    save(cfg)
    say("\n-- setup finished ------------------------------------------------")
    say(f"wrote {ROOT/'config.json'}")
    say(f"  asr: {paths['asr_path']}")
    say(f"  tts: {paths['tts_path']}")
    say(f"  exe: {exe or '(searched at runtime)'}")
    if cfg.sah_root:
        say(f"  sah: {cfg.sah_root}")

    say("\n-- start ---------------------------------------------------------")
    if ask_yn("Start the voice service now?", True):
        start_service(plat)
    else:
        run_line = "svc.bat" if plat == "win" else "./svc.sh"
        say(f"start it with: {run_line}   (stop: {'stop.bat' if plat == 'win' else './stop.sh'})")
    say("Done. Walk around, hold the talk button, talk - the reply lands in your headset.")


def smoke(py: Path, cfg) -> bool:
    """Start the ASR server, synthesize via the TTS CLI, transcribe the clip
    back, speak it. Returns True only if the whole loop worked (a failed
    smoke must fail the install — 'if you hear the voice, the loop is alive'
    is the contract)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import audio_client
    from supervise import make_servers

    servers = make_servers(cfg)
    try:
        for s in servers.values():
            s.start()
        ok = all(s.wait_ready(timeout=240) for s in servers.values())
        if not ok:
            say("SMOKE: servers did not become ready (see the logs under runtime/)")
            return False
        say("synthesizing test sentence ...")
        cli = cfg.audiocpp / ("audiocpp_cli.exe" if os.name == "nt" else "audiocpp_cli")
        model = cfg.p(cfg.tts_path)
        wav = audio_client.synthesize_cli(
            SMOKE_TEXT, str(cli), str(model), cfg.tts_family, cfg.tts_voice,
            cfg.tts_text_cap)
        if not wav:
            say("SMOKE: TTS failed")
            return False
        say(f"TTS ok ({len(wav)} bytes). transcribing it back through ASR ...")
        back = audio_client.transcribe(
            wav, f"http://127.0.0.1:{cfg.asr_port}/v1/audio/transcriptions",
            cfg.asr_model, cfg.asr_language)
        say(f"ASR heard: {back!r}")
        if not back.strip():
            say("SMOKE: ASR heard nothing - the loop is NOT alive")
            return False
        say("playing it - listen for the voice:")
        import sounddevice as sd, soundfile as sf, io, numpy as np
        data, sr = sf.read(io.BytesIO(wav), dtype="float32")
        sd.play(data, sr)
        # Bounded wait: sd.wait() blocks on the stream-end event, which some
        # PortAudio/PulseAudio paths never deliver (measured on WSLg - the
        # installer hung here indefinitely with the audio fully played).
        time.sleep(len(data) / sr + 1.0)
        say("SMOKE OK - if you heard the voice, the loop is alive.")
        return True
    finally:
        for s in servers.values():
            s.stop()


if __name__ == "__main__":
    # make `svc` importable (config / audio_client / supervise / input_keys)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    main()
