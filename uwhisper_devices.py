"""Cheap check for "did the microphones change?" (Windows Core Audio, plain ctypes).

sounddevice (PortAudio) reads the device list once and never again, so a microphone plugged
in later, or a new Windows default, is invisible until PortAudio is restarted. Restarting it
takes a moment, so the app asks Windows here first (a couple of milliseconds) and restarts
PortAudio only when the answer changes.
"""
import ctypes
import ctypes.wintypes as wt
import uuid

E_CAPTURE = 1
E_CONSOLE, E_MULTIMEDIA = 0, 1
DEVICE_STATE_ACTIVE = 1
CLSCTX_ALL = 23
COINIT_APARTMENTTHREADED = 2


class GUID(ctypes.Structure):
    _fields_ = [("d", ctypes.c_byte * 16)]

    def __init__(self, text):
        super().__init__()
        ctypes.memmove(ctypes.byref(self), uuid.UUID(text).bytes_le, 16)


CLSID_ENUMERATOR = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
IID_ENUMERATOR = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"


def _call(obj, index, *args, argtypes=()):
    """Call method number `index` of a COM object; raises OSError on failure."""
    vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *argtypes)(vtable[index])
    return fn(obj, *args)


def _release(obj):
    if obj:
        vtable = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(obj)


def _device_id(device, ole32):
    text = wt.LPWSTR()
    _call(device, 5, ctypes.byref(text), argtypes=(ctypes.POINTER(wt.LPWSTR),))  # IMMDevice::GetId
    try:
        return text.value
    finally:
        ole32.CoTaskMemFree(text)


def signature():
    """What Windows has for microphones right now: (default mic id, default for media, ids of
    every working mic). Compare two results to see whether anything changed. None if Windows
    can't be asked (never raises)."""
    try:
        ole32 = ctypes.OleDLL("ole32")
        ole32.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
        ole32.CoTaskMemFree.restype = None
        try:
            ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED)
        except OSError:
            pass  # already set up another way on this thread: fine
        enum = ctypes.c_void_p()
        ole32.CoCreateInstance(ctypes.byref(GUID(CLSID_ENUMERATOR)), None, CLSCTX_ALL,
                               ctypes.byref(GUID(IID_ENUMERATOR)), ctypes.byref(enum))
        try:
            defaults = []
            for role in (E_CONSOLE, E_MULTIMEDIA):
                dev = ctypes.c_void_p()
                try:  # IMMDeviceEnumerator::GetDefaultAudioEndpoint
                    _call(enum, 4, E_CAPTURE, role, ctypes.byref(dev),
                          argtypes=(ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)))
                    defaults.append(_device_id(dev, ole32))
                except OSError:
                    defaults.append(None)  # no microphone at all
                finally:
                    _release(dev)
            ids = []
            coll = ctypes.c_void_p()  # IMMDeviceEnumerator::EnumAudioEndpoints
            _call(enum, 3, E_CAPTURE, DEVICE_STATE_ACTIVE, ctypes.byref(coll),
                  argtypes=(ctypes.c_int, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)))
            try:
                count = ctypes.c_uint()
                _call(coll, 3, ctypes.byref(count), argtypes=(ctypes.POINTER(ctypes.c_uint),))
                for i in range(count.value):
                    dev = ctypes.c_void_p()
                    _call(coll, 4, i, ctypes.byref(dev),
                          argtypes=(ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)))
                    try:
                        ids.append(_device_id(dev, ole32))
                    finally:
                        _release(dev)
            finally:
                _release(coll)
            return defaults[0], defaults[1], tuple(sorted(ids))
        finally:
            _release(enum)
    except Exception:
        return None
