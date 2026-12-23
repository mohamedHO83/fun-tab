"""Living sound, dragging slices together, and files carried over the wheel."""

from __future__ import annotations

import ctypes
import math
import time
from ctypes import wintypes

import numpy as np
import pytest

from fun_tab import carry, sounding
from fun_tab.app import FunTabApp
from fun_tab.overlay import CARRY_DWELL, Press
from fun_tab.windows_enum import AppWindow


def window(hwnd, exe="chrome.exe", **more):
    return AppWindow(
        hwnd=hwnd, title=f"Window {hwnd}", class_name="", pid=hwnd,
        exe_path=rf"C:\Apps\{exe}", app_name=exe[:-4], **more,
    )  # fmt: skip


@pytest.fixture
def app(monkeypatch):
    app = FunTabApp()
    app.cfg.living_sound = app.cfg.fuse = app.cfg.carry = True
    overlay = app.overlay
    overlay.fuse_for = app._fuse_for
    windows = [window(1), window(2, "word.exe"), window(3, "spotify.exe")]
    overlay._apps = overlay._all_apps = windows
    overlay._visible = True
    overlay._selected = 2
    overlay._aim_live = True
    committed = []
    overlay._on_commit = lambda: committed.append(1)
    app.committed = committed
    return app


# -- sound ----------------------------------------------------------------------


def test_scroll_changes_volume_only_over_an_app_that_has_made_sound(app, monkeypatch):
    overlay = app.overlay
    moved = []
    monkeypatch.setattr(overlay, "cycle", moved.append)
    overlay._scrolled(120)
    assert moved == [-1]
    overlay.listener.heard = frozenset({"spotify.exe"})
    overlay.listener.volumes = {"spotify.exe": 0.5}
    overlay._scrolled(-120)
    assert moved == [-1] and overlay._volume_shown == ("spotify.exe", pytest.approx(0.45))
    overlay._aim_live = False  # reached by scrolling round: keep going round
    overlay._scrolled(120)
    assert moved == [-1, -1]
    overlay._aim_live, app.cfg.living_sound = True, False
    overlay._scrolled(120)
    assert moved == [-1, -1, -1]


def test_volume_stays_between_silent_and_full():
    listener = sounding.Listener()
    listener.volumes = {"a.exe": 0.05}
    assert [listener.nudge("a.exe", -1), listener.nudge("a.exe", -1)] == [0.0, 0.0]
    listener.volumes = {"a.exe": 1.0}
    assert listener.nudge("a.exe", 1) == 1.0


def test_an_app_turned_right_down_can_still_be_turned_up():
    listener = sounding.Listener()
    peaks = iter([{"a.exe": 0.5}, {"a.exe": 0.0}])

    class Fake:
        opened = 0

        def open(self):
            self.opened += 1

        def volumes(self):
            return {"a.exe": 1.0}

        def set_volume(self, *change):
            pass

        def peaks(self):
            try:
                return next(peaks)
            except StopIteration:
                listener.stop()
                return {}

    listener._on.set()
    listener._follow(Fake())
    assert "a.exe" in listener.heard


def test_bars_only_touch_their_own_box_and_clear_away():
    class Geom:
        start_cw, end_cw, mid = math.pi * 0.75, math.pi * 0.25, math.pi / 2

    surface = np.zeros((400, 400, 4), np.uint8)
    box = sounding.draw_bars(surface, Geom, (200, 200), 120, 1.0, (0.8,) * 12, (74, 158, 255, 235))
    left, top, right, bottom = box
    assert bottom <= 200 and surface[top:bottom, left:right].any()
    outside = surface.copy()
    outside[top:bottom, left:right] = 0
    assert not outside.any()
    sounding.clear_boxes(surface, [box])
    assert not surface.any()
    assert sounding.draw_bars(surface, Geom, (200, 200), 120, 1.0, (0.0,), (0, 0, 0, 255)) is None


# -- fuse -----------------------------------------------------------------------


def drag(app, start, to, onto):
    overlay = app.overlay
    overlay._press = Press(overlay._apps[start], start, (500, 500), time.perf_counter() - 1, False)
    overlay._last_cursor = to
    overlay._selected = onto
    overlay._follow_drag()
    return overlay.fused


def test_each_window_keeps_the_side_it_was_dragged_from(app):
    pair = drag(app, 0, (800, 500), 1)
    assert [s.hwnd for s in pair.value.spots] == [1, 2] and pair.title == "chrome + word"
    pair = drag(app, 0, (200, 500), 1)
    assert [s.hwnd for s in pair.value.spots] == [2, 1]


def test_a_click_made_while_moving_is_not_a_drag(app):
    assert drag(app, 0, (506, 503), 1) is None
    assert not app.overlay._lifted(), "the click goes on to switch"


def test_letting_go_on_itself_or_on_nothing_keeps_the_wheel_open(app):
    assert drag(app, 0, (800, 500), 0) is None
    assert app.overlay._lifted() and not app.committed
    app.overlay._apps[2] = window(0, "spotify.exe", running=False, slot=0)
    assert drag(app, 0, (800, 500), 2) is None, "a closed app has no window to place"
    assert app.overlay._lifted() and not app.committed


def test_letting_go_on_another_window_commits(app):
    assert drag(app, 0, (800, 500), 1)
    assert app.overlay._lifted() and app.committed


def test_fuse_can_be_turned_off(app):
    app.cfg.fuse = False
    assert drag(app, 0, (800, 500), 1) is None


# -- carry ----------------------------------------------------------------------


def call(target, slot, *args):
    table = ctypes.cast(ctypes.c_void_p(target._object.value), ctypes.POINTER(ctypes.c_void_p))
    return carry._METHODS[slot](table[slot])(target._this, *args)


def test_the_wheel_never_offers_to_move_or_take_the_file():
    seen = []
    target = carry.DropTarget(lambda: True, lambda: seen.append("drop"))
    effect = wintypes.DWORD(1 | 2 | 4)
    assert call(target, 3, None, 1, 0, ctypes.byref(effect)) == 0
    assert effect.value == 1, "copy, so the cursor is not the forbidden sign"
    effect = wintypes.DWORD(2)
    call(target, 4, 1, 0, ctypes.byref(effect))
    assert effect.value == 0, "a move would make the other program delete the file"
    effect = wintypes.DWORD(1)
    call(target, 6, None, 0, 0, ctypes.byref(effect))
    assert effect.value == 0 and seen == ["drop"]


def test_resting_brings_a_window_forward_but_starts_nothing(app):
    overlay = app.overlay
    assert overlay._carried_over() and overlay._carrying
    now = time.perf_counter()
    overlay._aim_still_since = now - CARRY_DWELL / 2
    overlay._maybe_dwell(now)
    assert not app.committed
    overlay._aim_still_since = now - CARRY_DWELL * 2
    overlay._apps[2] = window(0, "spotify.exe", running=False, slot=0)
    overlay._maybe_dwell(now)
    assert not app.committed
    overlay._selected = 0
    overlay._maybe_dwell(now)
    assert app.committed


def test_carry_can_be_turned_off(app):
    app.cfg.carry = False
    assert not app.overlay._carried_over() and not app.overlay._carrying
