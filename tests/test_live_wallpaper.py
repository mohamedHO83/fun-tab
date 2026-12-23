"""Animated wallpapers behind Orbit: when they are mirrored, and how."""

from __future__ import annotations

import pytest

from fun_tab import live_wallpaper as lw
from fun_tab.config import Config
from fun_tab.overlay import Overlay
from fun_tab.windows_enum import AppWindow

LEFT, RIGHT = (-1920, 0, 0, 1080), (0, 0, 1920, 1080)
SHELL, APP = 1, 2


@pytest.fixture
def desktop(monkeypatch):
    """A made-up window tree: ``{hwnd: (class, parent, pid, rect)}``."""
    tree: dict = {}

    def windows(parent, class_name=None):
        for hwnd, (name, above, _pid, _rect) in tree.items():
            if above == parent and class_name in (None, name):
                yield hwnd

    monkeypatch.setattr(lw, "_windows", windows)
    monkeypatch.setattr(lw, "_pid", lambda h: tree[h][2])
    monkeypatch.setattr(lw, "_rect", lambda h: tree[h][3])
    monkeypatch.setattr(lw.w.user32, "IsWindowVisible", lambda _h: 1)
    return tree


WHOLE = (-1920, 0, 1920, 1080)


def test_recent_windows_keeps_the_wallpaper_inside_progman(desktop):
    desktop[10] = ("Progman", None, SHELL, WHOLE)
    desktop[11] = ("SHELLDLL_DefView", 10, SHELL, WHOLE)
    desktop[12] = ("WorkerW", 10, SHELL, WHOLE)
    desktop[13] = ("WPEDesktopDX11Window", 12, APP, RIGHT)
    assert lw.find(RIGHT) == lw.Desktop(10, (1920, 0, 3840, 1080))
    assert lw.find(LEFT) is None, "nothing animated on that monitor"


def test_older_windows_gives_it_a_window_of_its_own(desktop):
    desktop[10] = ("Progman", None, SHELL, WHOLE)
    desktop[20] = ("WorkerW", None, SHELL, WHOLE)
    desktop[21] = ("Player", 20, APP, LEFT)
    assert lw.find(LEFT) == lw.Desktop(20, (0, 0, 1920, 1080))


def test_a_plain_desktop_or_a_small_widget_is_not_a_live_wallpaper(desktop):
    desktop[10] = ("Progman", None, SHELL, WHOLE)
    desktop[12] = ("WorkerW", 10, SHELL, WHOLE)
    assert lw.find(RIGHT) is None
    desktop[13] = ("Clock", 12, APP, (100, 100, 300, 200))
    assert lw.find(RIGHT) is None


def test_the_tint_gets_lighter_as_how_dark_goes_down():
    dark, middle, light = (lw.tint((16, 18, 24), d) for d in (1.0, 0.8, 0.0))
    assert dark[:3] == (16, 18, 24)
    assert dark[0] < middle[0] < light[0]


@pytest.fixture
def live(monkeypatch):
    """An overlay with one window to fly and an animated wallpaper running."""
    log: list = []
    monkeypatch.setattr(lw, "find", lambda _rect: lw.Desktop(99, RIGHT))
    monkeypatch.setattr(lw, "blur_available", lambda: True)
    monkeypatch.setattr(lw, "set_blur", lambda _h, tint: log.append(tint) or True)
    monkeypatch.setattr(lw.Mirror, "open", lambda _s, host, _d, light=1.0: log.append((host, light)) or True)
    monkeypatch.setattr(Overlay, "_orbit_items", lambda _s: ["window"])
    monkeypatch.setattr(Overlay, "_set_layered", staticmethod(lambda *_a: None))

    def make(**overrides):
        o = Overlay(Config(**overrides))
        o._dim_hwnd, o._sky_hwnd = 5, 6
        o._apps = [AppWindow(hwnd=1, title="x", class_name="", pid=0)]
        return o, log

    return make


def test_blurred_it_plays_under_an_acrylic_sheet(live):
    o, log = live(dim_blur=0.5)
    assert o._open_live_wallpaper(RIGHT)
    assert log[0] == (6, 1.0) and o._acrylic


@pytest.mark.parametrize("overrides", [{"dim_blur": 0.0}, {"backdrop": "dim"}])
def test_unblurred_it_plays_in_the_sheet_itself_darkened(live, overrides):
    o, log = live(dim_veil=100, **overrides)
    assert o._open_live_wallpaper(RIGHT)
    host, light = log[-1]
    assert host == 5 and 0.0 < light < 1.0 and o._acrylic is None


def test_it_steps_aside_when_it_cannot_be_shown(live, monkeypatch):
    o, _ = live(orbit=False)
    assert not o._open_live_wallpaper(RIGHT)
    o, _ = live(dim_blur=0.5)
    monkeypatch.setattr(lw, "blur_available", lambda: False)
    assert not o._open_live_wallpaper(RIGHT)
    monkeypatch.setattr(lw, "find", lambda _rect: None)
    assert not o._open_live_wallpaper(RIGHT)


def test_settings_are_applied_when_the_blur_is_already_on(live):
    o, log = live(dim_blur=0.5, dim_veil=40)
    o._open_live_wallpaper(RIGHT)
    before = o._acrylic
    o.cfg.dim_veil = 200
    o._open_live_wallpaper(RIGHT)
    assert o._acrylic != before
