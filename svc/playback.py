"""svc.playback — WAV playback via sounddevice (killable = instant stop).

Plays through a sounddevice OutputStream — no external binary, and stop() is
instant (the Stop-audio button kills the stream).
"""
from __future__ import annotations
import io
import threading

import numpy as np
import sounddevice as sd
import soundfile as sf


class Player:
    def __init__(self, device=None) -> None:
        self.device = device
        self._stream = None
        self._buf: np.ndarray | None = None
        self._pos = 0
        self._lock = threading.Lock()

    @property
    def playing(self) -> bool:
        with self._lock:
            return self._stream is not None and self._pos < len(self._buf or b"")

    def _callback(self, outdata, frames, t, status) -> None:
        if self._pos >= len(self._buf):
            outdata[:] = np.zeros((frames, 1))
            return
        n = min(frames, len(self._buf) - self._pos)
        outdata[:n, 0] = self._buf[self._pos:self._pos + n]
        if n < frames:
            outdata[n:, 0] = 0.0
        self._pos += n

    def play(self, wav_bytes: bytes) -> bool:
        """Non-blocking. Returns True if playback started."""
        self.stop()
        try:
            data, sr = sf.read(io.BytesIO(wav_bytes), dtype="float32", always_2d=True)
            data = data[:, 0] if data.shape[1] == 1 else data.mean(axis=1)
        except Exception as e:
            print(f"[playback] bad WAV: {e}", flush=True)
            return False
        try:
            self._buf = data
            self._pos = 0
            self._stream = sd.OutputStream(samplerate=sr, channels=1,
                                           device=self.device,
                                           callback=self._callback)
            self._stream.start()
            return True
        except Exception as e:
            print(f"[playback] start failed: {e}", flush=True)
            self._stream = None
            return False

    def stop(self) -> None:
        with self._lock:
            if self._stream is not None:
                try:
                    self._stream.stop()
                    self._stream.close()
                except Exception:
                    pass
                self._stream = None
            self._buf = None
            self._pos = 0
