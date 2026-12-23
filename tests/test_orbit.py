"""Orbit: where the live windows go, and that every thumbnail is given back."""

from __future__ import annotations

import math

import pytest

from fun_tab import orbit
from fun_tab.orbit import Item, Orbit, layout

SCREENS = [(1920, 1080), (2560, 1440), (3440, 1440), (1366, 768), (1080, 1920)]


def _clear(size):
    r = min(size) * 0.23
    cx, cy = size[0] / 2, size[1] / 2
    return (cx - r, cy - r, cx + r, cy + r * 1.35)


def _ring(count):
    return [math.pi / 2 - 2 * math.pi * (i + 0.5) / count for i in range(count)]


@pytest.mark.parametrize("size", SCREENS)
@pytest.mark.parametrize("count", [1, 2, 3, 5, 8, 12, 16])
def test_windows_stay_on_screen_and_off_each_other_and_the_wheel(size, count):
    aspects = [(1.78, 1.3, 0.6, 2.4)[i % 4] for i in range(count)]
    clear = _clear(size)
    spots = layout(_ring(count), aspects, size, clear)
    assert len(spots) == count
    for i, a in enumerate(spots):
        assert a[0] >= 0 and a[1] >= 0 and a[2] <= size[0] and a[3] <= size[1]
        assert a[2] - a[0] > 40 and a[3] - a[1] > 20
        assert not orbit._overlaps(a, clear, 0)
        for b in spots[i + 1 :]:
            assert not orbit._overlaps(a, b, 0)


def test_a_window_sits_the_way_its_slice_points():
    size = (1920, 1080)
    right, top, left, bottom = layout(
        [0, math.pi / 2, math.pi, -math.pi / 2], [1.6] * 4, size, _clear(size)
    )
    assert right[0] > 960 > left[2]
    assert top[3] < 540 < bottom[1]


@pytest.fixture
def dwm(monkeypatch):
    """A compositor that only keeps count."""

    class Fake:
        live: set = set()
        homes = {1: (0, 0, 800, 600), 2: (100, 100, 900, 700), 3: None}
        excluded: set = set()
        next = 100

    fake = Fake()
    fake.live = set()

    def register(_host, _hwnd, out):
        fake.next += 1
        out._obj.value = fake.next
        fake.live.add(fake.next)
        return 0

    def size(_handle, out):
        out._obj.cx, out._obj.cy = 800, 600
        return 0

    monkeypatch.setattr(orbit.w.dwmapi, "DwmRegisterThumbnail", register)
    monkeypatch.setattr(orbit.w.dwmapi, "DwmQueryThumbnailSourceSize", size)
    monkeypatch.setattr(orbit.w.dwmapi, "DwmUpdateThumbnailProperties", lambda *_: 0)
    monkeypatch.setattr(
        orbit.w.dwmapi, "DwmUnregisterThumbnail", lambda h: fake.live.remove(h.value)
    )
    monkeypatch.setattr(orbit.w, "window_excludes_capture", lambda h: h in fake.excluded)
    monkeypatch.setattr(orbit, "animations_enabled", lambda: True)
    monkeypatch.setattr(Orbit, "_home", lambda _self, hwnd: fake.homes.get(hwnd))
    return fake


ITEMS = [Item(0, 1, 1.0, 0), Item(1, 2, 3.0, 1), Item(2, 3, 5.0, 2)]


def _open(items=ITEMS):
    o = Orbit()
    size = (1920, 1080)
    return o, o.open(999999, (0, 0, *size), _clear(size), items, 0)


def test_a_window_starts_over_itself_and_reaches_its_place(dwm):
    o, ok = _open()
    assert ok
    first = o._flyers[1]
    assert first.rect == pytest.approx((100, 100, 900, 700), abs=2)
    now = o._last
    for _ in range(120):
        now += 1 / 60
        o.tick(now, 0)
    assert first.rect == pytest.approx(first.spot, abs=1)
    o.close()
    assert not dwm.live


def test_the_chosen_window_lands_exactly_on_the_real_one(dwm):
    o, _ = _open()
    assert o.land(2)
    assert o.tick_landing(o._land_at + orbit.LAND_SECONDS * 0.9999)
    assert next(f for f in o._flyers.values() if f.item.hwnd == 2).rect == pytest.approx(
        (100, 100, 900, 700), abs=1
    )
    assert not o.tick_landing(o._land_at + orbit.LAND_SECONDS * 1.01)
    o.close()
    assert not dwm.live and not o.landing


def test_filtering_keeps_windows_that_stay_and_frees_the_rest(dwm):
    o, _ = _open()
    kept = o._flyers[1].handle.value
    o.sync([Item(0, 2, 1.5, 1)])
    assert dwm.live == {kept}
    o.sync(ITEMS)
    assert len(dwm.live) == 3
    o.close()
    assert not dwm.live


def test_windows_that_refuse_capture_are_left_out(dwm):
    dwm.excluded = {1, 2, 3}
    o, ok = _open()
    assert not ok and not o.active and not dwm.live


def test_no_flight_when_windows_animations_are_off(dwm, monkeypatch):
    monkeypatch.setattr(orbit, "animations_enabled", lambda: False)
    o, _ = _open()
    assert o._flyers[1].rect == pytest.approx(o._flyers[1].spot)
    assert not o.land(2)
    o.close()


def test_a_stall_while_opening_does_not_leave_the_wheel_faded():
    """The fade is only over once a frame has been drawn at the end of it."""
    from fun_tab.config import Config
    from fun_tab.overlay import Overlay

    overlay = Overlay(Config())
    overlay._sel_from = -1
    overlay._preview_t0 = 0.0
    overlay._shown_at = 100.0
    overlay._last_frame = 100.02  # then nothing until long after the fade
    assert overlay._animating()
    overlay._last_frame = 101.0
    assert not overlay._animating()


def test_a_minimised_window_flies_out_fainter_unless_it_is_chosen(monkeypatch):
    from fun_tab import orbit as orbit_module

    flown = orbit_module.Orbit()
    flown._host, flown.animate, flown._size = 1, False, (1920, 1080)
    monkeypatch.setattr(flown, "_present", lambda flyer: None)
    for slot, away in enumerate((False, True)):
        flown._flyers[slot] = orbit_module._Flyer(
            orbit_module.Item(slot, slot + 1, 0.0, 0, away), None, 1.6, (0, 0, 9, 9), 0.0
        )
    flown.tick(1.0, selected=-1)
    assert flown._flyers[1].opacity < flown._flyers[0].opacity
    flown.tick(2.0, selected=1)
    assert flown._flyers[1].opacity == 255
