"""svc.capture — push-to-talk mic capture (sounddevice/PortAudio), rolling ring buffer.

The capture device is a NAME chosen at install time (config.input_device),
resolved live on every start(): a raw index is fragile — it shifts whenever a
headset pairs/unpairs, and PortAudio then reports a garbage host error at open
time; a name re-resolves.
- Rate/channels are per-device (host APIs disagree about the same physical mic —
  WASAPI shared mode wants the endpoint's mix format and does not resample).
  Whatever opens is reported via Recorder.rate / Recorder.channels.
"""
from __future__ import annotations
import collections
import threading

import numpy as np
import sounddevice as sd

from config import load

SR = 44100           # preferred rate; a device may use its own
CHANNELS = 1
RING_SECONDS = 30    # keep last 30 s while capturing (utterances are short; plenty)

# PortAudio's WDM-KS backend has no callback path ("Blocking API not supported
# yet"), so every KS attempt fails at open for every device. Skip them.
_SKIP_APIS = {"Windows WDM-KS"}
# MME/DS first: they expose the mic's native mono stream at 44100. WASAPI last
# (works, but 48k stereo → the caller downmixes).
_API_RANK = {"MME": 0, "Windows DirectSound": 1, "Windows WASAPI": 2}


def _apis() -> dict:
    """hostapi index -> name."""
    return {i: a["name"] for i, a in enumerate(sd.query_hostapis())}


def _brief(exc: Exception) -> str:
    return str(exc).replace("Error opening RawInputStream: ", "").strip()[:80]


def _device_by_name(name: str, devs, apis) -> dict | None:
    for d in devs:
        if d.get("max_input_channels", 0) < 1:
            continue
        if name.lower() in d["name"].lower():
            return d
    return None


def candidates() -> list[tuple[int, int, int, str]]:
    """(dev_idx, rate, channels, label) open-attempts, best-first, LIVE."""
    cfg = load()
    try:
        apis = sd.query_hostapis()
        devs = sd.query_devices()
    except Exception:
        return [(0, SR, CHANNELS, "[0] (fallback, enumeration failed)")]

    api_name = {i: a["name"] for i, a in enumerate(apis)}

    def score(d) -> list[tuple[tuple, tuple[int, int, int, str]]]:
        api = api_name[d["hostapi"]]
        mono = d["max_input_channels"] == 1
        native = int(d["default_samplerate"]) or SR
        ch = 1 if mono else min(2, d["max_input_channels"])
        tries = [(native, ch, 0)]
        if not mono:
            tries.append((SR, 1, 1))  # ask for 44100 mono; WASAPI may refuse, that's fine
        out = []
        for rate, c, pref in tries:
            label = f"[{d['index']}] {d['name']} ({api} {rate}Hz/{c}ch)"
            key = (0 if mono else 1, _API_RANK.get(api, 3), d["index"], pref)
            out.append((key, (d["index"], rate, c, label)))
        return out

    scored: list[tuple[tuple, tuple[int, int, int, str]]] = []
    if cfg.input_device:
        d = _device_by_name(cfg.input_device, devs, apis)
        if d is not None:
            scored += score(d)
        else:
            raise RuntimeError(
                f"config input_device '{cfg.input_device}' not found in the live enumeration. "
                f"Re-run the installer (or edit config.json). Available inputs: "
                + " | ".join(f"[{d['index']}] {d['name']}" for d in devs
                             if d.get("max_input_channels", 0) >= 1)[:400])

    if not scored:
        # System default input first, then everything else.
        try:
            default_in = sd.default.device[0]
        except Exception:
            default_in = None
        for i, d in enumerate(devs):
            if d.get("max_input_channels", 0) < 1:
                continue
            api = api_name[d["hostapi"]]
            if api in _SKIP_APIS:
                continue
            key = score(d)
            if i == default_in:
                scored += [((0,) + k[1:], k[1]) for k in key]
            else:
                scored += [((2,) + k[1:], k[1]) for k in key]

    if not scored:
        raise RuntimeError("no input device found at all")
    return [v for _, v in sorted(scored, key=lambda kv: kv[0])]


class Recorder:
    """Ring-buffered push-to-talk capture. rate/channels are set by start()."""

    def __init__(self) -> None:
        self.dev: int | None = None
        self.rate: int = SR
        self.channels: int = CHANNELS
        self._buf: collections.deque = collections.deque()
        self._q = None
        self._recording = False

    def _callback(self, indata, frames, t, status) -> None:
        if self._recording:
            self._buf.append(np.frombuffer(indata, dtype=np.float32).copy())
            max_slices = RING_SECONDS * 50  # blocksize is rate//50 → 50 slices == 1 s
            while len(self._buf) > max_slices:
                self._buf.popleft()

    def start(self) -> None:
        """Open the first device that actually opens. Raises RuntimeError only
        if every candidate fails."""
        if self._recording:
            return
        self._buf.clear()
        errs: list[str] = []
        for dev, rate, ch, label in candidates():
            q = None
            try:
                q = sd.RawInputStream(samplerate=rate, channels=ch, device=dev,
                                      dtype="float32", blocksize=max(1, rate // 50),
                                      callback=self._callback)
                self._recording = True  # must be true before start() fires the cb
                q.start()
            except Exception as e:
                if q is not None:
                    try:
                        q.close()
                    except Exception:
                        pass
                self._recording = False
                errs.append(f"{label}: {_brief(e)}")
                continue
            self.dev, self.rate, self.channels, self._q = dev, rate, ch, q
            print(f"[capture] open {label}", flush=True)
            return
        raise RuntimeError(
            f"no input device could be opened ({len(errs)} attempt(s) failed). "
            "On Windows, if EVERY input fails while playback still works, check "
            "Settings > Privacy & security > Microphone > 'Let desktop apps access "
            "your microphone' (a denied launch surfaces as a bogus PortAudio error). "
            "Attempts: " + " | ".join(errs[:4]))

    def stop(self) -> np.ndarray:
        """Stop and return the captured audio (float32, interleaved if stereo)."""
        self._recording = False
        try:
            if self._q is not None:
                self._q.stop()
                self._q.close()
        except Exception:
            pass
        self._q = None
        slices = list(self._buf)
        self._buf.clear()
        if not slices:
            return np.zeros(0, dtype=np.float32)
        return np.concatenate(slices, axis=0).flatten()

    def start_clean(self) -> None:
        self._buf.clear()
