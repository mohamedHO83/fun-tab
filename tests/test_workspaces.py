"""Workspaces: what is written down, and which window goes where."""

from __future__ import annotations

import json

from fun_tab import workspaces as ws
from fun_tab.windows_enum import AppWindow

MAIN = ws.Screen("A", (0, 0, 1920, 1080), (0, 0, 1920, 1040))
SIDE = ws.Screen("B", (1920, 0, 3520, 900), (1920, 0, 3520, 860))


def window(hwnd, exe, z=0, **more):
    return AppWindow(
        hwnd=hwnd, title=f"secret {hwnd}", class_name="", pid=1,
        exe_path=rf"C:\Apps\{exe}", app_name=exe[:-4].title(), z_index=z, **more,
    )  # fmt: skip


def spot(exe, box=(0.0, 0.0, 0.5, 1.0), **more):
    return ws.Spot(exe=exe, box=box, screen=more.pop("screen", "A"), **more)


def test_a_layout_survives_being_saved_and_read(tmp_path):
    rects = {1: (0, 0, 960, 1040), 2: (1920, 0, 2720, 860)}
    spots = ws.capture([window(1, "a.exe", 1), window(2, "b.exe", 0)], [MAIN, SIDE], rects.get)
    assert [s.exe for s in spots] == ["b.exe", "a.exe"], "front window first"
    path = tmp_path / "workspaces.json"
    assert ws.save([ws.Workspace("x", "Work", spots)], path)
    (back,) = ws.load(path)
    assert [ws.target_rect(s, [MAIN, SIDE]) for s in back.spots] == [rects[2], rects[1]]


def test_titles_and_handles_are_never_written_down(tmp_path):
    spots = ws.capture([window(77123, "a.exe")], [MAIN], lambda _h: (0, 0, 500, 500))
    path = tmp_path / "workspaces.json"
    ws.save([ws.Workspace("x", "Work", spots)], path)
    text = path.read_text(encoding="utf-8")
    assert "secret" not in text and "77123" not in text


def test_minimised_windows_are_left_out():
    apps = [window(1, "a.exe", minimized=True), window(2, "b.exe")]
    assert [s.exe for s in ws.capture(apps, [MAIN], lambda _h: (0, 0, 9, 9))] == ["b.exe"]


def test_a_script_host_is_placed_but_never_started():
    (one,) = ws.capture([window(1, "python.exe")], [MAIN], lambda _h: (0, 0, 9, 9))
    assert one.launch == ""


def test_two_windows_of_an_app_move_as_little_as_possible():
    left, right = (0.0, 0.0, 0.5, 1.0), (0.5, 0.0, 1.0, 1.0)
    rects = {1: (950, 0, 1900, 1040), 2: (10, 0, 970, 1040)}
    pairs = ws.match(
        [spot("a.exe", left), spot("a.exe", right)],
        [window(1, "a.exe"), window(2, "a.exe")],
        [MAIN],
        rects.get,
    )
    assert [app.hwnd for _s, app in pairs] == [2, 1]


def test_an_open_window_is_used_before_a_minimised_one():
    apps = [window(1, "a.exe", minimized=True), window(2, "a.exe", z=1)]
    ((_spot, app),) = ws.match([spot("a.exe")], apps, [MAIN], lambda _h: (0, 0, 9, 9))
    assert app.hwnd == 2


def test_going_back_finds_the_very_same_window():
    spots = [spot("a.exe", hwnd=1), spot("a.exe", hwnd=2)]
    rects = {1: (960, 0, 1920, 1040), 2: (0, 0, 960, 1040)}
    pairs = ws.match(spots, [window(2, "a.exe"), window(1, "a.exe")], [MAIN], rects.get)
    assert [app.hwnd for _s, app in pairs] == [1, 2]


def test_a_closed_app_has_no_window():
    assert ws.match([spot("gone.exe")], [window(1, "a.exe")], [MAIN], lambda _h: None) == [
        (spot("gone.exe"), None)
    ]


def test_a_missing_screen_falls_back_to_the_main_one():
    assert ws.target_rect(spot("a.exe", screen="unplugged"), [MAIN, SIDE]) == (0, 0, 960, 1040)


def test_saving_the_same_apps_again_updates_instead_of_piling_up():
    first, one, updated = ws.save_layout([], (spot("a.exe", label="A"), spot("b.exe", label="B")))
    assert not updated and one.name == "A + B"
    renamed = [ws.Workspace(one.id, "Work", one.spots)]
    moved = (spot("b.exe"), spot("a.exe", (0.5, 0.0, 1.0, 1.0)))
    second, two, updated = ws.save_layout(renamed, moved)
    assert updated and len(second) == 1 and two.name == "Work" and two.spots == moved
    third, _three, updated = ws.save_layout(second, (spot("c.exe"),))
    assert not updated and len(third) == 2


def test_a_broken_file_is_not_fatal(tmp_path):
    path = tmp_path / "workspaces.json"
    assert ws.load(path) == []
    path.write_text("{", encoding="utf-8")
    assert ws.load(path) == []
    good = {"id": "ok", "name": "Fine", "windows": [{"exe": "a.exe", "box": [0, 0, 1, 1]}]}
    bad = [None, 3, {}, {"id": "x", "windows": []}, {"id": "y", "windows": [{"exe": "a", "box": [1]}]}]
    path.write_text(json.dumps({"workspaces": [*bad, good]}), encoding="utf-8")
    assert [w.name for w in ws.load(path)] == ["Fine"]


def test_the_map_draws_at_any_size():
    from fun_tab.config import Config, Theme

    theme = Theme.build(Config(theme="dark"))
    for size in ((12, 8), (60, 36), (300, 180)):
        assert ws.draw_map(theme, [spot("a.exe"), spot("b.exe", (0.5, 0, 1, 1))], *size).size == size
