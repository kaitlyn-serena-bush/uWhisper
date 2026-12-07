"""Where the recording pill can sit on the Windows taskbar: the empty stretch between the
left edge of the screen and the Start button (Windows 11 with centered taskbar icons).

The Start button is not a window of its own on Windows 11, so its position is read through
UI Automation (the accessibility API), called directly with ctypes: no extra packages.
Everything here returns None rather than raising; the caller then keeps the pill floating
above the taskbar as before."""
import ctypes
import ctypes.wintypes as wt
import logging

log = logging.getLogger("uwhisper")

user32 = ctypes.WinDLL("user32", use_last_error=True)
ole32 = ctypes.WinDLL("ole32")
oleaut32 = ctypes.WinDLL("oleaut32")

user32.FindWindowW.restype = wt.HWND
user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
user32.IsWindowVisible.argtypes = [wt.HWND]
ole32.CLSIDFromString.argtypes = [wt.LPCWSTR, ctypes.c_void_p]
ole32.CoCreateInstance.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.DWORD,
                                   ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
ole32.CoCreateInstance.restype = ctypes.c_long
oleaut32.SysAllocString.restype = ctypes.c_void_p
oleaut32.SysAllocString.argtypes = [wt.LPCWSTR]
oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]

CLSID_CUIAutomation = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
IID_IUIAutomation = "{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}"
UIA_AutomationIdPropertyId = 30011
TreeScope_Descendants = 4
VT_BSTR = 8
# Positions of the methods we call in the COM interfaces (fixed by Windows).
AUTOMATION_ElementFromHandle = 6
AUTOMATION_CreatePropertyCondition = 23
ELEMENT_FindFirst = 5
ELEMENT_get_CurrentBoundingRectangle = 43


class VARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort),
                ("r3", ctypes.c_ushort), ("value", ctypes.c_void_p), ("pad", ctypes.c_void_p)]


def _guid(text):
    buf = (ctypes.c_byte * 16)()
    ole32.CLSIDFromString(text, buf)
    return buf


def _method(obj, index, *argtypes):
    """Method number `index` of the COM object at address `obj`, ready to call."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)
    return lambda *args: proto(vtable[index])(obj, *args)


def _release(obj):
    if obj:
        _method(obj, 2)()


_automation = None       # the IUIAutomation object, made once
_start_condition = None  # "AutomationId is StartButton"


def _setup():
    global _automation, _start_condition
    if _automation:
        return True
    ole32.CoInitialize(None)  # fine if this thread already did it
    auto = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(_guid(CLSID_CUIAutomation), None, 1 | 4,  # in-process or local server
                                _guid(IID_IUIAutomation), ctypes.byref(auto))
    if hr < 0 or not auto:
        log.warning("UI Automation is unavailable (0x%08x)", hr & 0xFFFFFFFF)
        return False
    name = oleaut32.SysAllocString("StartButton")
    cond = ctypes.c_void_p()
    hr = _method(auto.value, AUTOMATION_CreatePropertyCondition, ctypes.c_int, VARIANT,
                 ctypes.POINTER(ctypes.c_void_p))(
        UIA_AutomationIdPropertyId, VARIANT(vt=VT_BSTR, value=name), ctypes.byref(cond))
    oleaut32.SysFreeString(name)
    if hr < 0 or not cond:
        _release(auto.value)
        return False
    _automation, _start_condition = auto.value, cond.value
    return True


def taskbar_rect():
    """(hwnd, (left, top, right, bottom)) of the main taskbar, or None."""
    hwnd = user32.FindWindowW("Shell_TrayWnd", None)
    if not hwnd or not user32.IsWindowVisible(hwnd):
        return None
    r = wt.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return hwnd, (r.left, r.top, r.right, r.bottom)


def start_button_rect(taskbar_hwnd):
    """(left, top, right, bottom) of the Start button in real pixels, or None."""
    try:
        if not _setup():
            return None
        bar = ctypes.c_void_p()
        hr = _method(_automation, AUTOMATION_ElementFromHandle, wt.HWND,
                     ctypes.POINTER(ctypes.c_void_p))(taskbar_hwnd, ctypes.byref(bar))
        if hr < 0 or not bar:
            return None
        try:
            start = ctypes.c_void_p()
            hr = _method(bar.value, ELEMENT_FindFirst, ctypes.c_int, ctypes.c_void_p,
                         ctypes.POINTER(ctypes.c_void_p))(
                TreeScope_Descendants, _start_condition, ctypes.byref(start))
            if hr < 0 or not start:
                return None
            try:
                r = wt.RECT()
                hr = _method(start.value, ELEMENT_get_CurrentBoundingRectangle,
                             ctypes.POINTER(wt.RECT))(ctypes.byref(r))
                if hr < 0 or r.right <= r.left:
                    return None
                return r.left, r.top, r.right, r.bottom
            finally:
                _release(start.value)
        finally:
            _release(bar.value)
    except Exception:
        log.exception("could not find the Start button")
        return None


def pill_slot(scale, work_bottom, want_w=250, min_w=180, gap=4, side=8):
    """(x, y, width, height) in real pixels for a pill on the taskbar, centered between the
    left edge of the screen and the Start button, a little shorter than the taskbar.

    None when there is no such place: no taskbar at the bottom of the main screen, an
    auto-hiding one, a left-aligned Start button, or too little room before it.
    `scale` is the screen scale (1.0 = 100%); `work_bottom` is the bottom of the main
    screen's work area, which is the taskbar's top edge when the taskbar is always shown.
    The sizes are in 100%-scale pixels: the widest and narrowest the pill may be, the
    space above and below it, and the space to keep on each side."""
    bar = taskbar_rect()
    if not bar:
        return None
    hwnd, (l, t, r, b) = bar
    if r - l <= b - t or abs(t - work_bottom) > 2:  # on a side, or auto-hidden
        return None
    start = start_button_rect(hwnd)
    if not start:
        return None
    room = start[0] - l - 2 * round(side * scale)
    if room < round(min_w * scale):
        return None
    w = min(round(want_w * scale), room)
    h = (b - t) - 2 * round(gap * scale)
    # Center against the Start logo you can see (24 px at 100%), not the wider button around
    # it, so the space on both sides of the pill looks the same.
    logo_left = start[0] + max(0, (start[2] - start[0]) - round(24 * scale)) // 2
    x = l + (logo_left - l - w) // 2
    x = min(x, start[0] - round(side * scale) - w)  # but never onto the button itself
    y = t + (b - t - h) // 2
    return x, y, w, h


if __name__ == "__main__":
    import time
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    bar = taskbar_rect()
    print("taskbar:", bar)
    t0 = time.perf_counter()
    print("start button:", bar and start_button_rect(bar[0]), f"{(time.perf_counter() - t0) * 1000:.0f} ms")
    t0 = time.perf_counter()
    print("pill slot at 300%:", bar and pill_slot(3.0, bar[1][1]), f"{(time.perf_counter() - t0) * 1000:.0f} ms")
