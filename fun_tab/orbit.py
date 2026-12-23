"""Orbit: the open windows, live, flying out to a ring around the wheel.

Each one is a DWM thumbnail hosted by the backdrop window. The compositor draws
them on the GPU straight from the windows' own surfaces, so they keep playing
video, no pixels pass through this process, and moving one is a single cheap
call. They start exactly over the real windows and land exactly back on them,
which is what makes it look as if the windows themselves moved.
"""

from __future__ import annotations

import ctypes
import math
import time
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Iterable, Optional

from . import win32_types as w

Rect = tuple[float, float, float, float]  # left, top, right, bottom

MAX_WINDOWS = 16
GAP = 18
FOLLOW_RATE = 13.0  # 1/s; how eagerly a window closes in on where it belongs
LAND_SECONDS = 0.22
SELECTED_SCALE = 1.16
IDLE_OPACITY = 210
AWAY_OPACITY = 135  # minimised: a still of how it last looked
PLANNED_OPACITY = 235  # a window shown where a workspace would put it
UNPLANNED_OPACITY = 70

_CLICK_THROUGH = 0x20  # WS_EX_TRANSPARENT: the real window is already in charge
_FLAGS = 0x1 | 0x4 | 0x8  # destination rect, opacity, visible


class _ThumbProps(ctypes.Structure):
    _fields_ = [
        ("dwFlags", wintypes.DWORD),
        ("rcDestination", w.RECT),
        ("rcSource", w.RECT),
        ("opacity", ctypes.c_ubyte),
        ("fVisible", wintypes.BOOL),
        ("fSourceClientAreaOnly", wintypes.BOOL),
    ]


w.dwmapi.DwmRegisterThumbnail.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    ctypes.POINTER(ctypes.c_void_p),
]
w.dwmapi.DwmRegisterThumbnail.restype = ctypes.c_long
w.dwmapi.DwmUnregisterThumbnail.argtypes = [ctypes.c_void_p]
w.dwmapi.DwmUpdateThumbnailProperties.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(_ThumbProps),
]
w.dwmapi.DwmUpdateThumbnailProperties.restype = ctypes.c_long
w.dwmapi.DwmQueryThumbnailSourceSize.argtypes = [
    ctypes.c_void_p,
    ctypes.POINTER(wintypes.SIZE),
]
w.dwmapi.DwmQueryThumbnailSourceSize.restype = ctypes.c_long


def animations_enabled() -> bool:
    """The Windows accessibility switch for animation effects."""
    value = wintypes.BOOL(True)
    try:
        ctypes.windll.user32.SystemParametersInfoW(0x1042, 0, ctypes.byref(value), 0)
    except OSError:
        return True
    return bool(value.value)


# -- layout ----------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One slice: which window it shows, its direction, its place in the stack."""

    slot: int
    hwnd: int
    angle: float  # radians, 0 = east, counter-clockwise
    z: int = 0
    away: bool = False  # minimised


def _overlaps(a: Rect, b: Rect, gap: float) -> bool:
    return (
        a[0] < b[2] + gap and b[0] < a[2] + gap and a[1] < b[3] + gap and b[1] < a[3] + gap
    )


class _Track:
    """A rectangle walked clockwise from its top centre."""

    def __init__(self, cx: float, cy: float, hx: float, hy: float) -> None:
        self.cx, self.cy, self.hx, self.hy = cx, cy, max(1.0, hx), max(1.0, hy)
        self.length = 4 * (self.hx + self.hy)

    def locate(self, angle: float) -> float:
        dx, dy = math.cos(angle), -math.sin(angle)
        reach = min(
            self.hx / abs(dx) if abs(dx) > 1e-9 else math.inf,
            self.hy / abs(dy) if abs(dy) > 1e-9 else math.inf,
        )
        x, y = dx * reach, dy * reach
        hx, hy = self.hx, self.hy
        if abs(y + hy) < 1e-6:  # top
            return x % self.length
        if abs(x - hx) < 1e-6:  # right
            return hx + (y + hy)
        if abs(y - hy) < 1e-6:  # bottom
            return hx + 2 * hy + (hx - x)
        return 3 * hx + 2 * hy + (hy - y)  # left

    def point(self, p: float) -> tuple[float, float, bool]:
        """Position at ``p``, and whether it is on a left or right edge."""
        hx, hy = self.hx, self.hy
        p %= self.length
        if p <= hx:
            return self.cx + p, self.cy - hy, False
        p -= hx
        if p <= 2 * hy:
            return self.cx + hx, self.cy - hy + p, True
        p -= 2 * hy
        if p <= 2 * hx:
            return self.cx + hx - p, self.cy + hy, False
        p -= 2 * hx
        if p <= 2 * hy:
            return self.cx - hx, self.cy + hy - p, True
        return self.cx - hx + (p - 2 * hy), self.cy - hy, False


def layout(
    angles: list[float],
    aspects: list[float],
    size: tuple[int, int],
    clear: Rect,
) -> list[Rect]:
    """A place around the edge of the screen for each window.

    Every window sits in the direction of its slice as far as there is room;
    crowded ones are pushed along the edge, and only if that is not enough does
    everything shrink. ``clear`` is the part the wheel and its label need.
    """
    if not angles:
        return []
    width, height = size
    room = max(90.0, min(clear[1], height - clear[3]) - 2 * GAP)
    side_room = max(120.0, min(clear[0], width - clear[2]) - 2 * GAP)
    order = sorted(range(len(angles)), key=lambda i: (math.pi / 2 - angles[i]) % (2 * math.pi))

    result: list[Rect] = []
    for step in range(12):
        shrink = 0.92**step
        flat_h = min(room, height * 0.22) * shrink
        side_h = min(height * 0.25, side_room / 1.6) * shrink

        def card(aspect: float, side: bool) -> tuple[float, float]:
            tall = side_h if side else flat_h
            widest = min(tall * 1.78, side_room) if side else tall * 1.78
            wide = min(tall * aspect, widest)
            return wide, wide / aspect

        biggest = max(side_h, flat_h) * 1.78
        track = _Track(
            width / 2,
            height / 2,
            width / 2 - GAP - biggest / 2,
            height / 2 - GAP - flat_h / 2,
        )
        spots = [track.locate(angles[i]) for i in order]
        count = len(spots)

        def need(a: int, b: int) -> float:
            _x, _y, a_side = track.point(spots[a])
            _x, _y, b_side = track.point(spots[b])
            aw, ah = card(aspects[order[a]], a_side)
            bw, bh = card(aspects[order[b]], b_side)
            return ((ah + bh) if a_side and b_side else (aw + bw)) / 2 + GAP

        for _ in range(80 if count > 1 else 0):
            moved = False
            for a in range(count):
                b = (a + 1) % count
                space = (spots[b] - spots[a]) % track.length
                if count == 2 and space > track.length / 2:
                    continue
                short = need(a, b) - space
                if short > 0.5:
                    spots[a] -= short / 2
                    spots[b] += short / 2
                    moved = True
            if not moved:
                break

        result = [(0.0, 0.0, 0.0, 0.0)] * count
        for spot, index in zip(spots, order):
            x, y, side = track.point(spot)
            wide, tall = card(aspects[index], side)
            x = min(max(x, GAP + wide / 2), width - GAP - wide / 2)
            y = min(max(y, GAP + tall / 2), height - GAP - tall / 2)
            result[index] = (x - wide / 2, y - tall / 2, x + wide / 2, y + tall / 2)
        clash = any(
            _overlaps(result[a], result[b], 2)
            for a in range(count)
            for b in range(a + 1, count)
        ) or any(_overlaps(r, clear, 0) for r in result)
        if not clash:
            break
    return result


# -- the flying windows ----------------------------------------------------


def _mix(a: Rect, b: Rect, t: float) -> Rect:
    return tuple(p + (q - p) * t for p, q in zip(a, b))  # type: ignore[return-value]


def _scaled(rect: Rect, factor: float, bounds: tuple[int, int]) -> Rect:
    """Grown about its centre, then nudged back inside the screen."""
    cx, cy = (rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2
    hw, hh = (rect[2] - rect[0]) * factor / 2, (rect[3] - rect[1]) * factor / 2
    cx = min(max(cx, hw + 4), bounds[0] - hw - 4)
    cy = min(max(cy, hh + 4), bounds[1] - hh - 4)
    return (cx - hw, cy - hh, cx + hw, cy + hh)


@dataclass
class _Flyer:
    item: Item
    handle: ctypes.c_void_p
    aspect: float
    rect: Rect
    opacity: float
    spot: Rect = (0.0, 0.0, 0.0, 0.0)
    start: Rect = field(default=(0.0, 0.0, 0.0, 0.0))
    start_opacity: float = 255.0
    shown: tuple = ()


class Orbit:
    """Owns the thumbnails from the moment the wheel opens until they land."""

    def __init__(self) -> None:
        self._host = 0
        self._sheet = 0  # what fades away on landing
        self._origin = (0, 0)
        self._size = (0, 0)
        self._clear: Rect = (0.0, 0.0, 0.0, 0.0)
        self._flyers: dict[int, _Flyer] = {}  # by slot
        self._items: tuple[Item, ...] = ()
        self._last = 0.0
        self._land_at: Optional[float] = None
        self._landing_on = 0
        self._homes: dict[int, Optional[Rect]] = {}
        # Where windows would go if the workspace pointed at were chosen, by
        # window. While it is set, they fly there instead of round the wheel.
        self.plan: dict[int, Rect] = {}
        self._fast_timer = False
        self.animate = True

    @property
    def active(self) -> bool:
        return bool(self._host)

    @property
    def landing(self) -> bool:
        return self._land_at is not None

    def open(
        self,
        host: int,
        monitor: tuple[int, int, int, int],
        clear: Rect,
        items: Iterable[Item],
        selected: int,
        under: int = 0,
    ) -> bool:
        """Put every window over itself, ready to fly. False if none could be."""
        self.close()
        self._host = int(host)
        # Fading a window costs it its blur, so where there is a sheet below a
        # blurred one, that is what fades: the real windows come through soft.
        self._sheet = int(under or host)
        self._origin = (monitor[0], monitor[1])
        self._size = (monitor[2] - monitor[0], monitor[3] - monitor[1])
        self._clear = clear
        self.animate = animations_enabled()
        self._items = tuple(items)[:MAX_WINDOWS]
        # Later thumbnails are drawn on top, so register from the back.
        for item in sorted(self._items, key=lambda i: -i.z):
            self._add(item, from_window=True)
        if not self._flyers:
            self.close()
            return False
        self._fast_timer = ctypes.windll.winmm.timeBeginPeriod(1) == 0
        self._arrange()
        self._last = time.perf_counter()
        self.tick(self._last, selected)
        return True

    def close(self) -> None:
        if self.landing:
            style = int(w.user32.GetWindowLongW(self._sheet, -20))
            w.user32.SetWindowLongW(self._sheet, -20, style & ~_CLICK_THROUGH)
        for flyer in self._flyers.values():
            w.dwmapi.DwmUnregisterThumbnail(flyer.handle)
        self._flyers.clear()
        self._items = ()
        self._host = 0
        self._land_at = None
        self._landing_on = 0
        self._homes = {}
        self.plan = {}
        if self._fast_timer:
            ctypes.windll.winmm.timeEndPeriod(1)
            self._fast_timer = False

    # -- windows -----------------------------------------------------------

    def _add(self, item: Item, *, from_window: bool) -> Optional[_Flyer]:
        if not item.hwnd or w.window_excludes_capture(item.hwnd):
            return None
        handle = ctypes.c_void_p()
        if w.dwmapi.DwmRegisterThumbnail(self._host, item.hwnd, ctypes.byref(handle)) != 0:
            return None
        size = wintypes.SIZE()
        w.dwmapi.DwmQueryThumbnailSourceSize(handle, ctypes.byref(size))
        if size.cx < 8 or size.cy < 8:
            w.dwmapi.DwmUnregisterThumbnail(handle)
            return None
        home = self._home(item.hwnd) if from_window else None
        flyer = _Flyer(
            item=item,
            handle=handle,
            aspect=min(3.0, max(0.4, size.cx / size.cy)),
            rect=home or (0.0, 0.0, 0.0, 0.0),
            opacity=255.0 if home else 0.0,
        )
        self._flyers[item.slot] = flyer
        return flyer

    def _home(self, hwnd: int) -> Optional[Rect]:
        """Where the real window is right now, or None if it is minimised."""
        if not w.user32.IsWindow(hwnd) or w.user32.IsIconic(hwnd):
            return None
        rect = w.RECT()
        if w.dwmapi.DwmGetWindowAttribute(hwnd, 9, ctypes.byref(rect), ctypes.sizeof(rect)):
            return None
        x, y = self._origin
        if rect.right - rect.left < 8 or rect.bottom - rect.top < 8:
            return None
        return (rect.left - x, rect.top - y, rect.right - x, rect.bottom - y)

    def _arrange(self) -> None:
        flyers = list(self._flyers.values())
        spots = layout(
            [f.item.angle for f in flyers],
            [f.aspect for f in flyers],
            self._size,
            self._clear,
        )
        for flyer, spot in zip(flyers, spots):
            flyer.spot = spot
            if flyer.rect == (0.0, 0.0, 0.0, 0.0):
                flyer.rect = _scaled(spot, 0.7, self._size)  # nowhere to fly from

    def sync(self, items: Iterable[Item]) -> None:
        """Follow the wheel: a search, a closed window, or a step in the fan."""
        items = tuple(items)[:MAX_WINDOWS]
        if items == self._items or self.landing or not self.active:
            return
        self._items = items
        by_hwnd = {f.item.hwnd: f for f in self._flyers.values()}
        self._flyers = {}
        for item in items:
            flyer = by_hwnd.pop(item.hwnd, None)
            if flyer is not None:
                flyer.item = item
                self._flyers[item.slot] = flyer
            else:
                self._add(item, from_window=False)
        for gone in by_hwnd.values():
            w.dwmapi.DwmUnregisterThumbnail(gone.handle)
        self._arrange()

    # -- motion ------------------------------------------------------------

    def tick(self, now: float, selected: int) -> None:
        if not self.active or self.landing:
            return
        elapsed = min(0.05, max(0.0, now - self._last))
        self._last = now
        ease = 1.0 - math.exp(-FOLLOW_RATE * elapsed) if self.animate else 1.0
        for slot, flyer in self._flyers.items():
            chosen = slot == selected
            goal = _scaled(flyer.spot, SELECTED_SCALE, self._size) if chosen else flyer.spot
            shade = 255 if chosen else AWAY_OPACITY if flyer.item.away else IDLE_OPACITY
            if self.plan:
                goal = self.plan.get(flyer.item.hwnd, flyer.spot)
                shade = PLANNED_OPACITY if flyer.item.hwnd in self.plan else UNPLANNED_OPACITY
            flyer.rect = _mix(flyer.rect, goal, ease)
            flyer.opacity += (shade - flyer.opacity) * ease
            self._present(flyer)

    def land(self, hwnd: int = 0, homes: Optional[dict[int, Optional[Rect]]] = None) -> bool:
        """Send windows home: just ``hwnd``, or all of them on a cancel.

        ``homes`` says where the real windows are about to be, for the ones
        being moved at this moment; None there means it is going away.

        False when there is nothing to animate and the caller should simply
        hide everything.
        """
        if not self.active or not self.animate:
            return False
        if hwnd:
            slot = next((s for s, f in self._flyers.items() if f.item.hwnd == hwnd), None)
            if slot is None:
                return False
            # Registered again so it is drawn above the ones it passes over.
            old = self._flyers.pop(slot)
            fresh = self._add(old.item, from_window=False)
            if fresh is not None:
                fresh.rect, fresh.opacity = old.rect, old.opacity
                self._present(fresh)
            w.dwmapi.DwmUnregisterThumbnail(old.handle)
            if fresh is None:
                return False
        for flyer in self._flyers.values():
            flyer.start, flyer.start_opacity = flyer.rect, flyer.opacity
        self._landing_on = hwnd
        self._homes = dict(homes or {})
        self._land_at = time.perf_counter()
        # Layered only now: the last frames fade the whole sheet away, so the
        # real window is revealed under its double instead of popping in.
        style = int(w.user32.GetWindowLongW(self._sheet, -20))
        w.user32.SetWindowLongW(self._sheet, -20, style | w.WS_EX_LAYERED | _CLICK_THROUGH)
        w.user32.SetLayeredWindowAttributes(self._sheet, 0, 255, w.LWA_ALPHA)
        return True

    def tick_landing(self, now: float) -> bool:
        """One frame of the way home. False once it is over."""
        if self._land_at is None:
            return False
        t = (now - self._land_at) / LAND_SECONDS
        if t >= 1.0:
            return False
        eased = 1.0 - (1.0 - t) ** 3
        for flyer in self._flyers.values():
            hwnd = flyer.item.hwnd
            home = self._homes[hwnd] if hwnd in self._homes else self._home(hwnd)
            if self._landing_on and flyer.item.hwnd != self._landing_on:
                flyer.opacity = flyer.start_opacity * (1.0 - min(1.0, t * 1.8))
            elif home is None:
                flyer.opacity = flyer.start_opacity * (1.0 - eased)
            else:
                # Read live: a restored or snapped window is still moving.
                flyer.rect = _mix(flyer.start, home, eased)
                flyer.opacity = flyer.start_opacity + (255 - flyer.start_opacity) * eased
            self._present(flyer)
        fade = max(0.0, (t - 0.55) / 0.45)
        w.user32.SetLayeredWindowAttributes(
            self._sheet, 0, int(255 * (1.0 - fade)), w.LWA_ALPHA
        )
        return True

    def _present(self, flyer: _Flyer) -> None:
        rect = tuple(int(round(v)) for v in flyer.rect)
        state = (rect, int(round(flyer.opacity)))
        if state == flyer.shown:
            return  # settled: holding the wheel open costs nothing
        flyer.shown = state
        props = _ThumbProps(
            dwFlags=_FLAGS,
            rcDestination=w.RECT(*rect),
            opacity=max(0, min(255, state[1])),
            fVisible=True,
        )
        w.dwmapi.DwmUpdateThumbnailProperties(flyer.handle, ctypes.byref(props))
