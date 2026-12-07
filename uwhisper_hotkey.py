"""Global shortcut using Windows' own hotkey system (RegisterHotKey).

Unlike a keyboard hook, Windows can't silently drop it when the app is busy,
and it works no matter which window is in front (even admin windows).

RegisterHotKey only knows keyboard keys, so a shortcut on a mouse button
(middle, back or forward, optionally with Ctrl/Alt/Shift/Win) is caught with a
low-level mouse hook on the same thread instead.
"""
import ctypes
import ctypes.wintypes as wt
import threading

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

MODS = {"alt": 0x1, "ctrl": 0x2, "shift": 0x4, "windows": 0x8}
MOD_NOREPEAT = 0x4000   # holding the keys down doesn't fire again and again
WM_HOTKEY = 0x0312
WM_REBIND = 0x8001      # our own message: "apply the new shortcut"
WM_QUIT = 0x0012
HOTKEY_ID = 1

NAMED_KEYS = {
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "backspace": 0x08, "insert": 0x2D,
    "delete": 0x2E, "home": 0x24, "end": 0x23, "page up": 0x21, "page down": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27, "pause": 0x13,
    "print screen": 0x2C, "scroll lock": 0x91,
}

# Mouse buttons a shortcut can use (left/right are for clicking, never shortcuts).
MOUSE_KEYS = {"mouse middle": 0x04, "mouse back": 0x05, "mouse forward": 0x06}
MOUSE_VKS = {v: k for k, v in MOUSE_KEYS.items()}

WH_MOUSE_LL = 14
WM_MBUTTONDOWN, WM_MBUTTONUP = 0x0207, 0x0208
WM_XBUTTONDOWN, WM_XBUTTONUP = 0x020B, 0x020C
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
# Our own copies of user32/kernel32: ctypes.windll shares one function object per
# name across the whole process, and the `keyboard` package sets its own argtypes on
# SetWindowsHookExW/CallNextHookEx/GetModuleHandleW. Sharing them breaks one hook or
# the other depending on import order.
_u32 = ctypes.WinDLL("user32")
_k32 = ctypes.WinDLL("kernel32")
_u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
_u32.SetWindowsHookExW.restype = wt.HHOOK
_u32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
_u32.CallNextHookEx.restype = LRESULT
_u32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
_u32.UnhookWindowsHookEx.restype = wt.BOOL
_u32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_u32.GetAsyncKeyState.restype = ctypes.c_short
_u32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
_u32.PeekMessageW.restype = wt.BOOL
_u32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
_u32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
_u32.DispatchMessageW.restype = LRESULT
_u32.MsgWaitForMultipleObjects.argtypes = [wt.DWORD, ctypes.c_void_p, wt.BOOL, wt.DWORD, wt.DWORD]
_u32.MsgWaitForMultipleObjects.restype = wt.DWORD
_k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
_k32.GetModuleHandleW.restype = wt.HMODULE


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("pt", wt.POINT), ("mouseData", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


def held_modifiers():
    """MODS flags for the Ctrl/Alt/Shift/Win keys held right now."""
    down = lambda *vks: any(_u32.GetAsyncKeyState(v) & 0x8000 for v in vks)
    return ((MODS["ctrl"] if down(0x11) else 0) | (MODS["alt"] if down(0x12) else 0)
            | (MODS["shift"] if down(0x10) else 0) | (MODS["windows"] if down(0x5B, 0x5C) else 0))


def mouse_button(wparam, lparam):
    """(virtual-key, is_down) for a middle/back/forward button message, else None."""
    if wparam in (WM_MBUTTONDOWN, WM_MBUTTONUP):
        return 0x04, wparam == WM_MBUTTONDOWN
    if wparam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
        info = ctypes.cast(lparam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
        which = (info.mouseData >> 16) & 0xFFFF  # 1 = back (XBUTTON1), 2 = forward
        if which in (1, 2):
            return 0x04 + which, wparam == WM_XBUTTONDOWN
    return None


def combo_name(mods, vk):
    """(MODS flags, mouse virtual-key) -> 'ctrl+mouse back'."""
    names = [n for n in ("ctrl", "alt", "shift", "windows") if mods & MODS[n]]
    return "+".join(names + [MOUSE_VKS[vk]])


class MouseHook:
    """Low-level mouse hook. `on_button(vk, is_down, mods)` returns True to swallow
    the click. Must be installed and removed on a thread that pumps messages."""

    def __init__(self, on_button):
        self.on_button = on_button
        self._proc = HOOKPROC(self._hook)  # keep a reference or ctypes frees it
        self.handle = _u32.SetWindowsHookExW(WH_MOUSE_LL, self._proc,
                                               _k32.GetModuleHandleW(None), 0)

    def _hook(self, code, wparam, lparam):
        if code == 0:
            try:
                btn = mouse_button(wparam, lparam)
                if btn and self.on_button(btn[0], btn[1], held_modifiers()):
                    return 1
            except Exception:
                pass
        return _u32.CallNextHookEx(None, code, wparam, lparam)

    def remove(self):
        if self.handle:
            _u32.UnhookWindowsHookEx(self.handle)
            self.handle = None


def read_mouse_button(stop, timeout=None):
    """Wait (pumping messages) for the next middle/back/forward click; the click is
    swallowed. Returns 'ctrl+mouse back' etc., or None if `stop` gets set first."""
    import time
    got = []

    def on_button(vk, is_down, mods):
        if is_down and not got:
            got.append(combo_name(mods, vk))
        return True  # don't let Back navigate while picking a shortcut

    hook = MouseHook(on_button)
    msg = wt.MSG()
    end = time.time() + timeout if timeout else None
    try:
        while not got and not stop.is_set() and (end is None or time.time() < end):
            while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
                _u32.TranslateMessage(ctypes.byref(msg))
                _u32.DispatchMessageW(ctypes.byref(msg))
            _u32.MsgWaitForMultipleObjects(0, None, False, 50, 0x04FF)  # QS_ALLINPUT
    finally:
        hook.remove()
    return got[0] if got else None


def parse(combo):
    """'ctrl+shift+r' -> (modifier flags, virtual-key code), or None if unknown."""
    mods, vk = 0, None
    for part in combo.lower().split("+"):
        part = part.strip()
        if part in MODS:
            mods |= MODS[part]
        elif len(part) == 1:
            code = user32.VkKeyScanW(ord(part))
            if code == -1:
                return None
            vk = code & 0xFF
        elif part.startswith("f") and part[1:].isdigit() and 1 <= int(part[1:]) <= 24:
            vk = 0x6F + int(part[1:])
        elif part in NAMED_KEYS:
            vk = NAMED_KEYS[part]
        elif part in MOUSE_KEYS:
            vk = MOUSE_KEYS[part]
        else:
            return None
    return (mods, vk) if vk else None


class SystemHotkey:
    """Runs a tiny message loop on its own thread that owns the hotkey."""

    def __init__(self, on_press):
        self.on_press = on_press
        self._want = None
        self._result = (False, "not started")
        self._done = threading.Event()
        self._ready = threading.Event()
        self._registered = False
        self._mouse = None          # (hook, mods, vk) when the shortcut is a mouse button
        self._swallow_up = set()    # mouse buttons whose release we also hide
        self._thread = threading.Thread(target=self._run, daemon=True, name="hotkey")
        self._thread.start()
        self._ready.wait(5)

    def set(self, combo):
        """Register `combo` (or None to clear). Returns (ok, error_message)."""
        self._want = combo
        self._done.clear()
        user32.PostThreadMessageW(self._tid, WM_REBIND, 0, 0)
        self._done.wait(5)
        return self._result

    def stop(self):
        user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)

    def _apply(self):
        if self._registered:
            user32.UnregisterHotKey(None, HOTKEY_ID)
            self._registered = False
        if self._mouse:
            self._mouse[0].remove()
            self._mouse = None
        if not self._want:
            self._result = (True, "")
        else:
            parsed = parse(self._want)
            if not parsed:
                self._result = (False, f"don't know the key in {self._want!r}")
            elif parsed[1] in MOUSE_VKS:
                hook = MouseHook(self._mouse_button)
                if hook.handle:
                    self._mouse = (hook, parsed[0], parsed[1])
                    self._result = (True, "")
                else:
                    self._result = (False, "blocked by Windows (mouse hook refused)")
            elif user32.RegisterHotKey(None, HOTKEY_ID, parsed[0] | MOD_NOREPEAT, parsed[1]):
                self._registered = True
                self._result = (True, "")
            else:
                self._result = (False, "already used by another app")
        self._done.set()

    def _mouse_button(self, vk, is_down, mods):
        """Runs inside the hook: keep it quick. Swallows the shortcut's click."""
        _, want_mods, want_vk = self._mouse
        if vk != want_vk:
            return False
        if not is_down:
            if vk in self._swallow_up:
                self._swallow_up.discard(vk)
                return True
            return False
        if mods != want_mods:
            return False
        self._swallow_up.add(vk)
        try:
            self.on_press()
        except Exception:
            pass
        return True

    def _run(self):
        self._tid = kernel32.GetCurrentThreadId()
        msg = wt.MSG()
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create this thread's queue
        self._ready.set()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                try:
                    self.on_press()
                except Exception:
                    pass
            elif msg.message == WM_REBIND:
                self._apply()
        if self._registered:
            user32.UnregisterHotKey(None, HOTKEY_ID)
        if self._mouse:
            self._mouse[0].remove()
