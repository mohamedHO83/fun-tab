"""What is on screen has to follow what is typed, without the mouse's help."""

from __future__ import annotations

import time

import pytest

from fun_tab.config import Config
from fun_tab.overlay import Overlay
from fun_tab.windows_enum import AppWindow


def window(hwnd, name, **more):
    return AppWindow(
        hwnd=hwnd, title=name, class_name="", pid=hwnd,
        exe_path=rf"C:\Apps\{name}.exe", app_name=name, **more,
    )  # fmt: skip


@pytest.fixture
def wheel(monkeypatch):
    o = Overlay(Config(orbit=False, preview_enabled=False, workspaces=False))
    o._apply_metrics(96)
    o.painted = []
    monkeypatch.setattr(
        o._wheel, "paint", lambda img, *_a, **_k: o.painted.append(img.tobytes()) or True
    )
    monkeypatch.setattr(o._wheel, "present", lambda *_a, **_k: True)
    o._visible = True
    o._all_apps = [window(1, "Alpha"), window(2, "Beta"), window(3, "Gamma")]
    o._apps = o._present_apps()
    o._rebuild_layers()
    o._render(time.perf_counter())
    return o


def shows_the_latest(o):
    before = len(o.painted)
    o._render(time.perf_counter())
    return len(o.painted) == before + 1 and o.painted[-1] == o._compose(0).tobytes()


def test_apps_to_start_appear_as_soon_as_they_are_typed(wheel):
    wheel.find_apps = lambda text: [window(0, "Excel", launch="excel.lnk", running=False)]
    for letter in "excel":
        wheel.type_query(letter)
        assert shows_the_latest(wheel), f"after typing {wheel.query!r}"


def test_deleting_the_search_shows_everything_again(wheel):
    wheel.type_query("a")
    wheel._render(time.perf_counter())
    wheel.backspace_query()
    assert shows_the_latest(wheel)


def test_a_wheel_that_did_not_change_is_not_painted_again(wheel):
    before = len(wheel.painted)
    for _ in range(3):
        wheel._render(time.perf_counter())
    assert len(wheel.painted) == before
