"""Finding installed apps in the Start menu."""

from __future__ import annotations

import pytest

from fun_tab import launcher


@pytest.fixture
def menu(monkeypatch, tmp_path):
    targets = {
        "Word": r"C:\Office\WINWORD.EXE",
        "WordPad": r"C:\Windows\wordpad.exe",
        "Visual Studio Code": r"C:\Code\Code.exe",
        "KeePass": r"C:\k\KeePass.exe",
        "Uninstall Word": r"C:\Office\unins.exe",
        "Word Notes": r"C:\Office\notes.txt",
        "Advertised": "",
    }
    folder = tmp_path / "Office"
    folder.mkdir()
    for name in targets:
        (folder / f"{name}.lnk").write_bytes(b"")
    (folder / "desktop.ini").write_bytes(b"")
    monkeypatch.setattr(
        launcher.w, "resolve_shortcut", lambda p: targets[launcher.Path(p).stem]
    )
    monkeypatch.setattr(launcher, "_slot_icon", lambda path, key="": None)
    index = launcher.AppIndex([tmp_path])
    index._scan()
    return index


def names(found):
    return [a.title for a in found]


def test_only_apps_are_indexed(menu):
    assert [e.name for e in menu._entries] == [
        "Advertised", "KeePass", "Visual Studio Code", "Word", "WordPad",
    ]


def test_the_closest_name_comes_first(menu):
    assert names(menu.search("word")) == ["Word", "WordPad"]
    assert names(menu.search("vsc")) == ["Visual Studio Code"]


def test_a_result_starts_its_shortcut(menu):
    found = menu.search("vsc")[0]
    assert found.is_dead and not found.is_pinned
    assert found.launch.endswith("Visual Studio Code.lnk")
    assert found.exe_name == "Code.exe"


def test_hidden_apps_stay_hidden(menu):
    assert names(menu.search("word", ["winword.exe"])) == ["WordPad"]


def test_a_missing_start_menu_is_just_empty(tmp_path):
    index = launcher.AppIndex([tmp_path / "nope"])
    index._scan()
    assert index.search("word") == []


def test_a_recent_scan_is_not_repeated(menu):
    menu.refresh()
    assert menu._thread is None


def test_searching_never_loads_an_icon(menu, monkeypatch):
    """It happens on the keyboard hook's thread, where that is far too slow."""
    monkeypatch.setattr(launcher, "_slot_icon", lambda *a, **k: pytest.fail("loaded"))
    assert menu.search("word")[0].icon is not None, "a placeholder is fine"
