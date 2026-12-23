"""Frozen vs source launch paths — settings, autostart, assets."""

from __future__ import annotations

import sys
from pathlib import Path

from fun_tab import autostart, paths


def test_settings_reinvokes_the_exe_when_frozen(monkeypatch, tmp_path):
    exe = tmp_path / "FunTab.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert paths.settings_command() == [str(exe), "--settings"]


def test_settings_uses_the_module_when_running_from_source(monkeypatch, tmp_path):
    exe = tmp_path / "python.exe"
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert paths.settings_command() == [str(exe), "-m", "fun_tab.settings_ui"]


def test_settings_prefers_pythonw_next_to_python(monkeypatch, tmp_path):
    exe = tmp_path / "python.exe"
    windowed = tmp_path / "pythonw.exe"
    windowed.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert paths.settings_command()[0] == str(windowed)


def test_autostart_from_a_frozen_build_is_just_the_exe(monkeypatch, tmp_path):
    exe = tmp_path / "FunTab.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert autostart.command() == f'"{exe}"'


def test_autostart_from_source_writes_a_shim(monkeypatch, tmp_path):
    exe = tmp_path / "python.exe"
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    monkeypatch.setattr(autostart, "config_dir", lambda: tmp_path)
    monkeypatch.setattr(autostart, "install_dir", lambda: tmp_path / "src")
    cmd = autostart.command()
    shim = tmp_path / autostart.LAUNCHER
    assert shim.is_file()
    text = shim.read_text(encoding="utf-8")
    assert repr(str(tmp_path / "src")) in text
    assert "from fun_tab.app import main" in text
    assert cmd == f'"{exe}" "{shim}"'


def _fake_run_key(monkeypatch, value):
    """Stand-in for the Run key, so tests never touch the real one."""
    store = {} if value is None else {autostart.VALUE_NAME: value}

    class Key:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def query(_key, name):
        if name not in store:
            raise FileNotFoundError(name)
        return store[name], 1

    monkeypatch.setattr(autostart.winreg, "OpenKey", lambda *_a: Key())
    monkeypatch.setattr(autostart.winreg, "CreateKey", lambda *_a: Key())
    monkeypatch.setattr(autostart.winreg, "QueryValueEx", query)
    monkeypatch.setattr(
        autostart.winreg,
        "SetValueEx",
        lambda _key, name, _reserved, _kind, data: store.__setitem__(name, data),
    )
    return store


def test_autostart_follows_the_copy_that_was_launched(monkeypatch, tmp_path):
    exe = tmp_path / "new" / "FunTab.exe"
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    store = _fake_run_key(monkeypatch, '"old/FunTab.exe"')
    assert autostart.follow_this_copy() is True
    assert store[autostart.VALUE_NAME] == f'"{exe}"'


def test_launching_a_copy_does_not_turn_autostart_on(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "FunTab.exe"))
    store = _fake_run_key(monkeypatch, None)
    assert autostart.follow_this_copy() is False
    assert store == {}


def test_an_unwritable_shim_does_not_stop_the_launch(monkeypatch):
    def refuse():
        raise PermissionError("read-only")

    _fake_run_key(monkeypatch, '"old"')
    monkeypatch.setattr(autostart, "command", refuse)
    assert autostart.follow_this_copy() is False


def test_asset_path_follows_meipass_when_frozen(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert paths.asset_path("fun-tab.ico") == tmp_path / "assets" / "fun-tab.ico"


def test_asset_path_from_source_is_the_repo_assets_folder():
    expected = Path(paths.__file__).resolve().parent.parent / "assets" / "fun-tab.ico"
    assert paths.asset_path("fun-tab.ico") == expected
