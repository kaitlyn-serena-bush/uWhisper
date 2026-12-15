"""The microphone watcher: Windows is asked cheaply, PortAudio restarts only on a change."""
import ast
import logging
import os
import types

import uwhisper_devices as devices

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_signature_is_stable_and_hashable():
    a, b = devices.signature(), devices.signature()
    assert a == b
    if a is not None:  # a PC with no audio service gives None
        default, media, ids = a
        assert isinstance(ids, tuple)
        assert default is None or default in ids
        hash(a)


def _tick_app(sig_now, state="idle", panel_open=False):
    """Build a stand-in App holding only the real _device_tick method."""
    src = open(os.path.join(HERE, "uWhisper.pyw"), encoding="utf-8").read()
    cls = next(n for n in ast.parse(src).body if isinstance(n, ast.ClassDef) and n.name == "App")
    fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_device_tick")
    calls = []
    ns = {"devices": types.SimpleNamespace(signature=lambda: sig_now),
          "resolve_mic": lambda name: (0, {"name": "New mic"}),
          "log": logging.getLogger("test")}
    exec(compile(ast.Module([fn], []), "uWhisper.pyw(extract)", "exec"), ns)
    app = types.SimpleNamespace(
        _device_sig=("old", "old", ("old",)), state=state, DEVICE_CHECK_MS=2000,
        _device_tick=None,
        root=types.SimpleNamespace(after=lambda ms, f: calls.append("again")),
        panel=types.SimpleNamespace(win=object() if panel_open else None,
                                    devices_changed=lambda: calls.append("panel")),
        refresh_mics=lambda: calls.append("refresh"))
    ns["_device_tick"](app)
    return app, calls


def test_no_change_does_nothing():
    app, calls = _tick_app(("old", "old", ("old",)))
    assert calls == ["again"]


def test_new_mic_refreshes_the_list():
    new = ("new", "new", ("new", "old"))
    app, calls = _tick_app(new)
    assert calls == ["refresh", "again"] and app._device_sig == new


def test_open_settings_window_is_redrawn():
    app, calls = _tick_app(("new", "new", ("new",)), panel_open=True)
    assert calls == ["panel", "again"]


def test_recording_is_left_alone_and_checked_again_later():
    app, calls = _tick_app(("new", "new", ("new",)), state="recording")
    assert calls == ["again"] and app._device_sig == ("old", "old", ("old",))


def test_windows_not_answering_is_ignored():
    app, calls = _tick_app(None)
    assert calls == ["again"]
