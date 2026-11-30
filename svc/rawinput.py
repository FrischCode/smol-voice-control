"""svc.rawinput — Windows Raw Input listener that isolates ONE HID device.

Why Raw Input: a global keyboard hook (pynput) sees EVERY keyboard on the
machine — typing in any window would toggle PTT. The voice flow must react to
the presentation clicker ONLY. Raw Input (RIDEV_INPUTSINK) delivers keyboard
events from all devices to a message window; we filter by the device handle
(RAWINPUTHEADER.hDevice -> RIDI_DEVICENAME) down to the configured device, so
the physical keyboard is invisible to the companion.

Proven pattern (the N29 deployment runs on this exact structure):
  - RegisterRawInputDevices for keyboard (usage page 1, usage 6), RIDEV_INPUTSINK
  - On WM_INPUT: GetRawInputData (cbSizeHeader = 24 on x64)
  - Filter by device NAME (config `input_clicker`), map scan code -> action
  - Must run on the MAIN thread with a message pump (PeekMessage/Translate/
    Dispatch); Raw Input delivery to the window depends on the pump.

Two edge modes per key (auto-calibrated at install time by svc.install):
  - "edge":   the device reports a reliable RI_KEYUP flag -> act on the
              press edge (flags bit0 clear, not a repeat).
  - "toggle": the device's flags are unreliable (e.g. a 2.4 GHz clicker whose
              talk button sets flags=0x000f on BOTH edges). The device emits
              exactly two events per physical press (down-edge, up-edge), so
              the FIRST event of a pair is the press. State is toggled per
              scan code; repeats are suppressed by the press-pair structure.
"""
from __future__ import annotations
import ctypes
import ctypes.wintypes as wt
import time

WNDPROC = ctypes.WINFUNCTYPE(wt.LPARAM, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
        ("hCursor", wt.HCURSOR), ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR),
    ]

user32 = ctypes.WinDLL("user32", use_last_error=True)

WM_INPUT = 0x00FF
RIM_INPUT = 0x10000003
RIDEV_INPUTSINK = 0x00000100
RIDI_DEVICENAME = 0x20000007
RI_KEYUP = 0x0001
RI_KEYREPEAT = 0x0002

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = wt.LPARAM
user32.PeekMessageW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.UINT, wt.UINT]
user32.PeekMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.c_void_p]
user32.TranslateMessage.restype = wt.BOOL
user32.DispatchMessageW.argtypes = [ctypes.c_void_p]
user32.DispatchMessageW.restype = wt.LPARAM
user32.GetRawInputData.argtypes = [
    wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT), wt.UINT]
user32.GetRawInputData.restype = wt.UINT
user32.GetRawInputDeviceInfoW.argtypes = [
    wt.HANDLE, wt.UINT, ctypes.c_void_p, ctypes.POINTER(wt.UINT)]
user32.GetRawInputDeviceInfoW.restype = ctypes.c_int
user32.RegisterRawInputDevices.argtypes = [
    ctypes.c_void_p, wt.UINT, ctypes.c_size_t]
user32.RegisterRawInputDevices.restype = wt.BOOL
user32.GetMessageW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int


class _RAWINPUTHEADER(ctypes.Structure):
    # x64: dwType(4) + dwSize(4) + hDevice(8) + wParam(8) = 24 bytes
    _fields_ = [("dwType", wt.DWORD), ("dwSize", wt.DWORD),
                ("hDevice", wt.HANDLE), ("wParam", wt.WPARAM)]


class _RAWKBD(ctypes.Structure):
    _fields_ = [("MakeCode", wt.WORD), ("Flags", wt.WORD), ("Reserved", wt.WORD),
                ("VKey", wt.WORD), ("scanCode", wt.WORD),
                ("extended", wt.DWORD), ("event", wt.DWORD)]


class _RAWMOUSE(ctypes.Structure):
    _fields_ = [("lLastX", ctypes.c_long), ("lLastY", ctypes.c_long)]


class _DATA(ctypes.Union):
    _fields_ = [("mouse", _RAWMOUSE), ("kbd", _RAWKBD),
                ("pad", ctypes.c_ubyte * 52)]


class _RAWINPUT(ctypes.Structure):
    _fields_ = [("header", _RAWINPUTHEADER), ("data", _DATA)]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [("usUsagePage", wt.USHORT), ("usUsage", wt.USHORT),
                ("dwFlags", wt.DWORD), ("hwndTarget", wt.HWND)]


class RawInputListener:
    """Pumps Raw Input on the calling (main) thread; on_key(action, is_down)
    fires ONLY for the configured device(s) and configured scan codes.

    device_markers: list of substrings; a device passes if ANY marker is a
      substring of its RIDI_DEVICENAME (e.g. the clicker's "VID_1234&..." name).
    keymap: action name -> scan code (int). Unmapped scans are dropped.
    modes:   action name -> "edge" | "toggle" (see module docstring).
    """

    def __init__(self, on_key, device_markers: list[str],
                 keymap: dict[str, int], modes: dict[str, str],
                 verbose: bool = False) -> None:
        if not device_markers:
            raise ValueError("device_markers must be non-empty")
        self.on_key = on_key
        self.markers = device_markers
        self.scan_to_action = {int(s): a for a, s in keymap.items()}
        self.modes = {a: (m or "edge") for a, m in modes.items()}
        self.verbose = verbose
        self._hwnd = None
        self._devname_cache: dict[int, str] = {}
        # toggle mode: per-scan press-pair state (first event of a pair = press)
        self._toggle_state: dict[int, bool] = {}
        self._stop = False

    # ------------------------------------------------------------- device name
    def _devname(self, hDevice: int) -> str:
        if hDevice in self._devname_cache:
            return self._devname_cache[hDevice]
        buf = (ctypes.c_wchar * 512)()
        size = wt.UINT(512)
        n = user32.GetRawInputDeviceInfoW(wt.HANDLE(hDevice), RIDI_DEVICENAME,
                                          ctypes.byref(buf), ctypes.byref(size))
        name = buf.value if n > 0 else ""
        self._devname_cache[hDevice] = name
        return name

    def _device_ok(self, hDevice: int) -> bool:
        name = self._devname(hDevice)
        return any(m and m in name for m in self.markers)

    # ------------------------------------------------------------- window proc
    def _wndproc(self, hwnd, msg, wp, lp):
        if msg == WM_INPUT:
            self._handle_input(lp)
        return user32.DefWindowProcW(hwnd, msg, wp, lp)

    def _read_raw(self, hraw: int) -> bytes | None:
        # Size query, then buffer read (cbSize = sizeof(RAWINPUTHEADER) = 24).
        hraw_h = wt.HANDLE(hraw)
        sz = wt.UINT(0)
        r1 = user32.GetRawInputData(hraw_h, RIM_INPUT, None, ctypes.byref(sz), 24)
        if r1 == 0xFFFFFFFF or sz.value == 0:
            return None
        buf = ctypes.create_string_buffer(sz.value)
        r2 = user32.GetRawInputData(hraw_h, RIM_INPUT, buf, ctypes.byref(sz), 24)
        if r2 == 0xFFFFFFFF:
            return None
        return buf.raw[:sz.value]

    def _handle_input(self, hraw: int) -> None:
        raw = self._read_raw(hraw)
        if raw is None or len(raw) < 32:
            return
        # Offsets with a 24-byte header (x64): hDevice @8, dwType @0,
        # kbd data @24 (MakeCode/Flags), usVK @28, usScanCode @30.
        dwType = int.from_bytes(raw[0:4], "little")
        if dwType != 1:  # 1 = keyboard
            return
        hDevice = int.from_bytes(raw[8:16], "little", signed=True)
        if hDevice < 0:
            hDevice += (1 << 64)
        if not self._device_ok(hDevice):
            return
        flags = int.from_bytes(raw[26:28], "little")
        usVK = int.from_bytes(raw[28:30], "little")
        usScan = int.from_bytes(raw[30:32], "little")
        scan = usScan if usScan != 0 else usVK
        action = self.scan_to_action.get(scan)
        if action is None:
            return
        if self.verbose:
            name = self._devname(hDevice)
            print(f"[rawinput] {name[:40]} scan={scan:#04x} vk={usVK:#04x} "
                  f"flags={flags:#05x} -> {action}", flush=True)
        # Edge decision per the calibrated mode.
        mode = self.modes.get(action, "edge")
        if mode == "toggle":
            was_down = self._toggle_state.get(scan, False)
            is_down = not was_down
            self._toggle_state[scan] = is_down
        else:  # edge: reliable flags — act on press, skip repeats
            is_down = (flags & RI_KEYUP) == 0 and (flags & RI_KEYREPEAT) == 0
        self.on_key(action, is_down)

    # ------------------------------------------------------------- lifecycle
    def _register(self) -> None:
        rid = RAWINPUTDEVICE(1, 6, RIDEV_INPUTSINK, self._hwnd)
        ok = user32.RegisterRawInputDevices(ctypes.byref(rid), 1, ctypes.sizeof(rid))
        if not ok:
            raise OSError(f"RegisterRawInputDevices failed: {ctypes.get_last_error()}")

    def run(self) -> None:
        """Create the message window + pump forever. MUST be the main thread.
        Returns when stop() is called."""
        import win32gui
        import win32api

        proc = WNDPROC(self._wndproc)
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = proc
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "svcraw"
        win32gui.RegisterClass(wc)
        # Normal (invisible) window; RIDEV_INPUTSINK delivers regardless.
        self._hwnd = win32gui.CreateWindow("svcraw", "svcraw", 0, 0, 0, 0, 0, 0, 0,
                                           wc.hInstance, None)
        if not self._hwnd:
            raise OSError("CreateWindow failed")
        self._wndclass = wc
        self._wndproc_ref = proc
        self._register()
        print("[rawinput] listening (Raw Input sink on main thread)", flush=True)
        # PeekMessage loop (proven): DispatchMessageW is what invokes the
        # WndProc for WM_INPUT — without it, messages are dequeued but dropped.
        msg = ctypes.create_string_buffer(48)
        while not self._stop:
            if user32.PeekMessageW(msg, None, 0, 0, 1):
                user32.TranslateMessage(msg)
                user32.DispatchMessageW(msg)
            else:
                time.sleep(0.001)

    def stop(self) -> None:
        self._stop = True


class ProbeSession(RawInputListener):
    """Install-time calibration session: ONE Raw Input window for the whole
    wizard; capture() blocks until the NEXT key press (from any device) and
    returns its event pair(s).

    No timer, no 'press any key to start': the installer prompt names the
    button to press on the remote, and the first event that arrives is the
    answer. The caller shows exactly what was caught (device, scan, edge
    mode) and lets the user accept (ENTER) or press again (r) - a wrong
    device (e.g. the physical keyboard) is visible and re-capturable.
    """

    def __init__(self) -> None:
        super().__init__(
            on_key=lambda a, d: None,
            device_markers=[""],      # every device; the prompt + review narrow it
            keymap={"_probe": 0},     # dummy; _handle_input is overridden
            modes={})
        self._events: list[dict] = []
        self._last_event_t = 0.0
        self._armed = False           # capture(): quiet gate passed, press counts

    def _device_ok(self, hDevice: int) -> bool:
        return True

    def _handle_input(self, hraw: int) -> None:
        raw = self._read_raw(hraw)
        if raw is None or len(raw) < 32:
            return
        if int.from_bytes(raw[0:4], "little") != 1:  # keyboard only
            return
        hDevice = int.from_bytes(raw[8:16], "little", signed=True)
        if hDevice < 0:
            hDevice += (1 << 64)
        flags = int.from_bytes(raw[26:28], "little")
        vk = int.from_bytes(raw[28:30], "little")
        scan = int.from_bytes(raw[30:32], "little")
        if scan == 0 and vk == 0:
            return
        ev = {"device": self._devname(hDevice), "scan": scan or vk,
              "vk": vk, "flags": flags, "t": time.time()}
        self._events.append(ev)
        self._last_event_t = ev["t"]
        if self._armed:
            # Pre-arm events (the tail of the previous console interaction)
            # are tracked for the quiet gate but never shown.
            print(f"        event: {ev['device'][:52]} scan={ev['scan']:#04x} "
                  f"flags={flags:#05x}", flush=True)

    # ------------------------------------------------------------ lifecycle
    def open(self) -> None:
        """Create the window + Raw Input registration (once per session)."""
        import win32gui
        import win32api
        proc = WNDPROC(self._wndproc)
        wc = win32gui.WNDCLASS()
        wc.lpfnWndProc = proc
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "svcrawprobe"
        win32gui.RegisterClass(wc)
        hwnd = win32gui.CreateWindow("svcrawprobe", "svcrawprobe", 0, 0, 0, 0,
                                     0, 0, 0, wc.hInstance, None)
        if not hwnd:
            raise OSError("CreateWindow failed")
        self._hwnd = hwnd
        self._wndclass = wc
        self._wndproc_ref = proc
        self._register()

    def close(self) -> None:
        import win32gui
        import win32api
        try:
            if self._hwnd:
                win32gui.DestroyWindow(self._hwnd)
            win32gui.UnregisterClass("svcrawprobe",
                                     win32api.GetModuleHandle(None))
        except Exception:
            pass
        self._hwnd = None

    def capture(self, timeout_s: float = 60.0, settle_s: float = 1.0,
                quiet_s: float = 0.5, pair_s: float = 0.6) -> list[dict]:
        """Block until the NEXT key press from a QUIET keyboard; return its
        event(s). Two phases:
          1. settle: for settle_s after the window opens, every event is
             consumed and discarded. This is mandatory, not cosmetic: the
             ENTER that answered the console prompt above delivers its Raw
             Input events right AFTER this window opens, and would otherwise
             be caught as the first press (measured: VK_RETURN from the
             physical keyboard as the 'TALK' answer).
          2. press wait: after settle, a press is accepted only once the
             keyboard has been quiet for quiet_s (any event restarts the
             clock); the press is complete after pair_s of quiet (catches
             the release edge, which the edge/toggle decision reads).
             [] on timeout - the caller re-prompts."""
        self._events = []
        self._armed = False
        t0 = time.time()
        armed = False
        quiet_since = t0
        last_event_t = 0.0
        msg = ctypes.create_string_buffer(48)
        while True:
            now = time.time()
            if user32.PeekMessageW(msg, None, 0, 0, 1):
                user32.TranslateMessage(msg)
                user32.DispatchMessageW(msg)
            new_event = bool(self._events) and self._last_event_t > last_event_t
            if new_event:
                last_event_t = self._last_event_t
                quiet_since = now
            if not armed:
                # Settle + quiet gate: no press counts until at least
                # settle_s has elapsed (tail events are consumed) AND the
                # keyboard has been quiet for quiet_s.
                if (now - t0) >= settle_s and (now - quiet_since) >= quiet_s:
                    self._events = []      # discard the pre-settle tail
                    self._armed = True     # next press is the answer
                    armed = True
            elif self._events and (now - self._last_event_t) > pair_s:
                return self._events
            if now - t0 > timeout_s:
                return self._events
            time.sleep(0.001)
