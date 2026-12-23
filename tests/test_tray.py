"""How a second launch finds and quits the copy that already owns Alt+Tab."""

from __future__ import annotations

from fun_tab import tray
from fun_tab import win32_types as w


def test_find_running_instance_prefers_the_host(monkeypatch):
    monkeypatch.setattr(w.user32, "FindWindowW", lambda cls, title: 11 if cls == tray.HOST_CLASS else 0)
    assert tray.find_running_instance() == 11


def test_find_running_instance_falls_back_to_the_wheel(monkeypatch):
    def find(cls, title):
        if cls == tray.WHEEL_CLASS and title == tray.WHEEL_TITLE:
            return 22
        return 0

    monkeypatch.setattr(w.user32, "FindWindowW", find)
    assert tray.find_running_instance() == 22


def test_find_running_instance_is_zero_when_nothing_is_up(monkeypatch):
    monkeypatch.setattr(w.user32, "FindWindowW", lambda cls, title: 0)
    assert tray.find_running_instance() == 0


def test_ask_quit_posts_to_the_host(monkeypatch):
    posted = []

    def find(cls, title):
        return 33 if cls == tray.HOST_CLASS else 0

    monkeypatch.setattr(w.user32, "FindWindowW", find)
    monkeypatch.setattr(
        w.user32,
        "PostMessageW",
        lambda hwnd, msg, wp, lp: posted.append((int(hwnd), int(msg))) or 1,
    )
    assert tray.ask_running_instance_to_quit() is True
    assert posted == [(33, tray.WM_HOST_QUIT)]


def test_ask_quit_closes_the_wheel_if_the_host_is_missing(monkeypatch):
    posted = []

    def find(cls, title):
        return 44 if cls == tray.WHEEL_CLASS else 0

    monkeypatch.setattr(w.user32, "FindWindowW", find)
    monkeypatch.setattr(
        w.user32,
        "PostMessageW",
        lambda hwnd, msg, wp, lp: posted.append((int(hwnd), int(msg))) or 1,
    )
    assert tray.ask_running_instance_to_quit() is True
    assert posted == [(44, w.WM_CLOSE)]


def test_ask_quit_is_false_when_nothing_is_running(monkeypatch):
    monkeypatch.setattr(w.user32, "FindWindowW", lambda cls, title: 0)
    assert tray.ask_running_instance_to_quit() is False


def test_demote_matches_only_our_executable(tmp_path, monkeypatch):
    import winreg

    calls = []

    class FakeKey:
        def __init__(self, names, values):
            self.names = names
            self.values = values

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    root_names = ["aaa", "bbb"]
    ours = tmp_path / "pythonw.exe"
    other = tmp_path / "other.exe"

    def open_key(hive, path, *rest):
        if path == r"Control Panel\NotifyIconSettings":
            return FakeKey(root_names, {})
        if path == "aaa":
            return FakeKey([], {"ExecutablePath": str(ours)})
        return FakeKey([], {"ExecutablePath": str(other)})

    def enum_key(key, index):
        if index >= len(key.names):
            raise OSError("end")
        return key.names[index]

    def query(key, name):
        if name not in key.values:
            raise OSError("missing")
        return key.values[name], 0

    def set_value(key, name, reserved, typ, value):
        calls.append((name, value))

    monkeypatch.setattr(winreg, "OpenKey", open_key)
    monkeypatch.setattr(winreg, "EnumKey", enum_key)
    monkeypatch.setattr(winreg, "QueryValueEx", query)
    monkeypatch.setattr(winreg, "SetValueEx", set_value)
    monkeypatch.setattr(winreg, "KEY_READ", 1, raising=False)
    monkeypatch.setattr(winreg, "KEY_SET_VALUE", 2, raising=False)
    monkeypatch.setattr(winreg, "HKEY_CURRENT_USER", 0, raising=False)
    monkeypatch.setattr(winreg, "REG_DWORD", 4, raising=False)

    assert tray.demote_notify_icon(str(ours)) is True
    assert calls == [("IsPromoted", 0)]


class _DummyApp:
    _paused_manually = False

    def __init__(self):
        self.update_now_calls = 0

    def update_now(self):
        self.update_now_calls += 1


def test_notify_update_does_nothing_without_a_real_window():
    """No hwnd yet (not installed) — must not touch the shell at all."""
    icon = tray.TrayIcon(_DummyApp())
    icon.notify_update("0.5.0", "https://example.test/release")
    assert icon._update_url == "https://example.test/release"


def test_notify_update_shows_a_balloon(monkeypatch):
    import ctypes

    icon = tray.TrayIcon(_DummyApp())
    icon.hwnd = 123
    calls = []

    def fake_notify(action, nid_ref):
        nid = ctypes.cast(nid_ref, ctypes.POINTER(w.NOTIFYICONDATAW)).contents
        calls.append((action, nid.szInfoTitle, nid.szInfo))
        return 1

    monkeypatch.setattr(w.shell32, "Shell_NotifyIconW", fake_notify)
    icon.notify_update("0.5.0", "https://example.test/release")
    assert len(calls) == 1
    action, title, body = calls[0]
    assert action == w.NIM_MODIFY
    assert "0.5.0" in body
    assert title == "Fun Tab update available"


def test_download_update_opens_the_release_page(monkeypatch):
    icon = tray.TrayIcon(_DummyApp())
    icon._update_url = "https://example.test/release"
    opened = []
    monkeypatch.setattr(tray.os, "startfile", lambda url: opened.append(url))
    icon._on_command(tray._ID_UPDATE)
    assert opened == ["https://example.test/release"]


def test_download_update_is_a_no_op_with_nothing_to_download(monkeypatch):
    icon = tray.TrayIcon(_DummyApp())
    opened = []
    monkeypatch.setattr(tray.os, "startfile", lambda url: opened.append(url))
    icon._on_command(tray._ID_UPDATE)
    assert opened == []


def test_notify_update_remembers_the_notes():
    icon = tray.TrayIcon(_DummyApp())
    icon.notify_update("0.6.0", "https://example.test/release", "## Highlights\n- a thing")
    assert icon._update_notes == "## Highlights\n- a thing"
    assert icon._update_version == "0.6.0"


def test_whats_new_shows_the_notes(monkeypatch):
    icon = tray.TrayIcon(_DummyApp())
    icon.notify_update("0.6.0", "https://example.test/release", "a bug fix and a feature")
    shown = []
    monkeypatch.setattr(
        tray.w,
        "message_box",
        lambda text, title="Fun Tab", flags=0: shown.append((text, title)) or 1,
    )
    icon._on_command(tray._ID_WHATS_NEW)
    assert shown == [("a bug fix and a feature", "Fun Tab 0.6.0")]


def test_whats_new_is_a_no_op_without_notes(monkeypatch):
    icon = tray.TrayIcon(_DummyApp())
    shown = []
    monkeypatch.setattr(
        tray.w, "message_box", lambda text, title="Fun Tab", flags=0: shown.append(text) or 1
    )
    icon._on_command(tray._ID_WHATS_NEW)
    assert shown == []


def test_whats_new_menu_item_only_appears_with_notes():
    with_notes = tray.TrayIcon(_DummyApp())
    with_notes.notify_update("0.6.0", "https://example.test", "something changed")
    without_notes = tray.TrayIcon(_DummyApp())
    without_notes.notify_update("0.6.0", "https://example.test")
    assert with_notes._update_notes
    assert not without_notes._update_notes


def test_long_notes_are_trimmed_for_a_message_box():
    long_notes = "x" * 5000
    trimmed = tray._trimmed_notes(long_notes)
    assert len(trimmed) < len(long_notes)
    assert "see the release page" in trimmed


def test_short_notes_pass_through_untouched():
    assert tray._trimmed_notes("short") == "short"


def test_update_now_menu_item_delegates_to_the_app():
    app = _DummyApp()
    icon = tray.TrayIcon(app)
    icon._on_command(tray._ID_UPDATE_NOW)
    assert app.update_now_calls == 1


def _second_launch(monkeypatch, answer, *, stops=True, running=55, version=""):
    """Drive the prompt with a fake running copy; returns the texts shown."""
    shown = []
    state = {"hwnd": running}

    def stop():
        if stops:
            state["hwnd"] = 0
        return stops

    monkeypatch.setattr(tray, "FIND_TIMEOUT", 0)
    monkeypatch.setattr(tray, "find_running_instance", lambda: state["hwnd"])
    monkeypatch.setattr(tray, "_running_version", lambda _hwnd: version)
    monkeypatch.setattr(tray, "_window_pid", lambda _hwnd: 0)
    monkeypatch.setattr(tray, "stop_running_instance", stop)
    monkeypatch.setattr(
        w, "message_box", lambda text, title="Fun Tab", flags=0: shown.append(text) or answer
    )
    return shown, state


def test_yes_replaces_the_running_copy(monkeypatch):
    shown, state = _second_launch(monkeypatch, w.IDYES, version="0.7.0")
    assert tray.offer_to_replace_running() is True
    assert state["hwnd"] == 0
    assert "Fun Tab 0.7.0 is already running" in shown[0]
    assert tray.__version__ in shown[0]


def test_no_quits_the_running_copy_without_starting(monkeypatch):
    _shown, state = _second_launch(monkeypatch, w.IDNO)
    assert tray.offer_to_replace_running() is False
    assert state["hwnd"] == 0


def test_cancel_leaves_the_running_copy_alone(monkeypatch):
    _shown, state = _second_launch(monkeypatch, w.IDCANCEL)
    assert tray.offer_to_replace_running() is False
    assert state["hwnd"] == 55


def test_a_copy_that_cannot_be_closed_is_not_doubled_up(monkeypatch):
    shown, _state = _second_launch(monkeypatch, w.IDYES, stops=False)
    assert tray.offer_to_replace_running() is False
    assert "Could not close" in shown[-1]


def test_a_copy_that_quit_during_the_question_is_not_an_error(monkeypatch):
    shown, _state = _second_launch(monkeypatch, w.IDYES, stops=False, running=0)
    assert tray.offer_to_replace_running() is True
    assert len(shown) == 1


def test_the_same_version_is_offered_a_restart(monkeypatch):
    shown, _state = _second_launch(monkeypatch, w.IDCANCEL, version=tray.__version__)
    tray.offer_to_replace_running()
    assert "Restart it" in shown[0]


def test_the_question_names_the_running_exe_but_not_python(monkeypatch):
    monkeypatch.setattr(tray, "_running_version", lambda _hwnd: "")
    monkeypatch.setattr(tray, "_window_pid", lambda _hwnd: 7)
    monkeypatch.setattr(w, "process_image_path", lambda _pid: r"C:\old\FunTab.exe")
    assert r"C:\old\FunTab.exe" in tray._replace_question(1)
    monkeypatch.setattr(w, "process_image_path", lambda _pid: r"C:\py\pythonw.exe")
    assert "pythonw" not in tray._replace_question(1)


def test_the_version_survives_the_window_property(monkeypatch):
    for version in ("0.6.1", "1.0.0", "2.13.400"):
        packed = tray._pack_version(version)
        monkeypatch.setattr(w.user32, "GetPropW", lambda *_a, p=packed: p)
        assert tray._running_version(1) == version
    monkeypatch.setattr(w.user32, "GetPropW", lambda *_a: None)
    assert tray._running_version(1) == ""


def _fake_process(monkeypatch, waits):
    calls = []
    results = iter(waits)
    monkeypatch.setattr(tray, "find_running_instance", lambda: 55)
    monkeypatch.setattr(tray, "_window_pid", lambda _hwnd: 7)
    monkeypatch.setattr(tray, "ask_running_instance_to_quit", lambda: calls.append("ask"))
    monkeypatch.setattr(w.kernel32, "OpenProcess", lambda *_a: 99)
    monkeypatch.setattr(w.kernel32, "CloseHandle", lambda _h: calls.append("close"))
    monkeypatch.setattr(w.kernel32, "WaitForSingleObject", lambda *_a: next(results))
    monkeypatch.setattr(w.kernel32, "TerminateProcess", lambda *_a: calls.append("end"))
    return calls


def test_a_copy_that_answers_is_not_forced(monkeypatch):
    calls = _fake_process(monkeypatch, [w.WAIT_OBJECT_0])
    assert tray.stop_running_instance() is True
    assert calls == ["ask", "close"]


def test_a_stuck_copy_is_ended(monkeypatch):
    calls = _fake_process(monkeypatch, [258, w.WAIT_OBJECT_0])
    assert tray.stop_running_instance() is True
    assert calls == ["ask", "end", "close"]
