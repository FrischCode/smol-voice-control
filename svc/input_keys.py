"""svc.input_keys — the PTT key driver (pynput, global, config-driven).

Any keyboard or 2.4 GHz presentation clicker works: the driver listens globally
and only reacts to the three configured keys (ptt / stop_audio / stop_agent).

Key strings (config.json `keys.*`):
  "tab" | "up" | "down"          → pynput Key.*
  "a" | "f5" | ...               → character or named key
  "ctrl+shift+x"                 → combo (modifiers + one non-modifier key)

Backends: Windows LL keyboard hook, macOS CGEventTap (needs Accessibility
permission), Linux X11 / evdev — all provided by pynput. In WSL2 the X11
backend runs against WSLg's X server (WSL exposes no /dev/input devices; an
empty ~/.Xauthority suffices - WSLg X accepts null auth). Only key-DOWN
events fire the callback (the companion's state machine acts on presses).
"""
from __future__ import annotations
import time
from typing import Callable

from pynput import keyboard as kb

_MODS = {"ctrl": kb.Key.ctrl, "shift": kb.Key.shift, "alt": kb.Key.alt,
         "cmd": kb.Key.cmd, "win": kb.Key.cmd}
_NAMED = {"tab": kb.Key.tab, "up": kb.Key.up, "down": kb.Key.down,
          "enter": kb.Key.enter, "space": kb.Key.space, "esc": kb.Key.esc,
          "esc": kb.Key.esc, "pause": kb.Key.pause, "caps": kb.Key.caps_lock,
          "f1": kb.Key.f1, "f2": kb.Key.f2, "f3": kb.Key.f3, "f4": kb.Key.f4,
          "f5": kb.Key.f5, "f6": kb.Key.f6, "f7": kb.Key.f7, "f8": kb.Key.f8,
          "f9": kb.Key.f9, "f10": kb.Key.f10, "f11": kb.Key.f11, "f12": kb.Key.f12}


def parse_key(spec: str) -> tuple[set, object]:
    """'ctrl+shift+x' → ({ctrl,shift}, 'x'). Returns (modifiers, trigger)."""
    parts = [p.strip().lower() for p in spec.split("+") if p.strip()]
    if len(parts) < 1 or len(parts) > 4:
        raise ValueError(f"bad key spec: {spec!r}")
    mods, trig = set(), None
    for i, p in enumerate(parts):
        if i < len(parts) - 1:
            if p not in _MODS:
                raise ValueError(f"unknown modifier: {p!r} in {spec!r}")
            mods.add(_MODS[p])
        else:
            trig = _NAMED.get(p, p if len(p) == 1 else None)
            if trig is None:
                raise ValueError(
                    f"unknown key: {p!r} in {spec!r} (named keys: {', '.join(_NAMED)}, "
                    "or a single character)")
    return mods, trig


def key_name(key: object) -> str:
    """pynput key → config string (for capture_key())."""
    for name, k in {**{n: k for n, k in _NAMED.items()}, **{n: k for n, k in _MODS.items()}}.items():
        if key == k:
            return name
    if isinstance(key, kb.KeyCode) and key.char:
        return key.char
    return str(key)


class KeyDriver:
    """Global listener filtered to configured keys. run() blocks (main thread)."""

    def __init__(self, keys: dict, on_key: Callable[[str, bool], None],
                 log: Callable[[str], None] = print) -> None:
        self.on_key = on_key
        self.log = log
        self.parsed = {}
        for action, spec in keys.items():
            self.parsed[action] = parse_key(spec)
        self._mods: set = set()
        self._log(f"keys: " + ", ".join(f"{a}={s}" for a, s in keys.items()))

    def _log(self, msg: str) -> None:
        try:
            self.log(f"[keys] {msg}")
        except Exception:
            pass

    def _match(self, key: object) -> str | None:
        for action, (mods, trig) in self.parsed.items():
            if key == trig and self._mods == mods:
                return action
        return None

    def _on_press(self, key: object) -> None:
        if key in _MODS.values():
            self._mods.add(key)
            return
        action = self._match(key)
        if action:
            try:
                self.on_key(action, True)
            except Exception as e:
                self.log(f"on_key({action}) raised: {e}")

    def _on_release(self, key: object) -> None:
        if key in _MODS.values():
            self._mods.discard(key)

    def run(self) -> None:
        with kb.Listener(on_press=self._on_press, on_release=self._on_release) as l:
            self._log("listening (Ctrl+C to quit)")
            l.join()


def capture_key(prompt: str = "Press the key now (or a combo like ctrl+shift+x)") -> str:
    """One-shot: capture a single key press (with any held modifiers) → config string."""
    state: dict = {"spec": None}
    mods: set = set()

    def press(key):
        if state["spec"] is not None:
            return
        if key in _MODS.values():
            mods.add(key)
        else:
            parts = [key_name(k) for k in sorted(mods, key=str)] + [key_name(key)]
            state["spec"] = "+".join(parts)

    def release(key):
        mods.discard(key)

    print(prompt, flush=True)
    with kb.Listener(on_press=press, on_release=release):
        while state["spec"] is None:
            time.sleep(0.05)
    return state["spec"]
