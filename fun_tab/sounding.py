"""Living sound: which apps are playing, how loud, and turning one of them down.

A thread follows the volume mixer while the wheel is up and does nothing at all
the rest of the time. Only loudness is read, never the sound itself.
"""

from __future__ import annotations

import math
import queue
import threading
from typing import Callable, Iterable

import numpy as np
from PIL import Image, ImageDraw

from . import win32_types as w
from .audio import Mixer

RATE = 1 / 30  # seconds between readings
REOPEN_EVERY = 60  # readings; an app that starts playing meanwhile shows up then
HISTORY = 12
AUDIBLE = 0.01
STEP = 0.05


class Listener:
    """Published values are replaced whole, so the UI thread never needs a lock."""

    def __init__(self, exe_for_pid: Callable[[int], str] = w.process_image_path) -> None:
        self._exe_for_pid = exe_for_pid
        self._on = threading.Event()
        self._changes: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self.levels: dict[str, tuple[float, ...]] = {}  # newest first
        self.volumes: dict[str, float] = {}
        # Stays noisy until the wheel closes: a pause between songs, or having
        # just been turned right down, must not take the volume control away.
        self.heard: frozenset[str] = frozenset()

    def start(self) -> None:
        self.levels, self.heard = {}, frozenset()
        self._on.set()
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="fun-tab-sound", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._on.clear()

    def nudge(self, exe: str, steps: int) -> float:
        """Turn an app up or down. Returns the volume it is going to have."""
        now = self.volumes.get(exe, 1.0)
        wanted = min(1.0, max(0.0, round(now / STEP + steps) * STEP))
        self.volumes = {**self.volumes, exe: wanted}
        self._changes.put((exe, wanted))
        return wanted

    def _run(self) -> None:
        while True:
            self._on.wait()
            mixer = Mixer(self._exe_for_pid)
            try:
                self._follow(mixer)
            except Exception:
                self._on.clear()  # the wheel is simply silent this time
            finally:
                mixer.close()

    def _follow(self, mixer: Mixer) -> None:
        readings = 0
        while self._on.is_set():
            if readings % REOPEN_EVERY == 0:
                mixer.open()
                self.volumes = mixer.volumes()
            readings += 1
            while not self._changes.empty():
                mixer.set_volume(*self._changes.get_nowait())
            peaks = mixer.peaks()
            self.levels = {
                exe: (peak, *self.levels.get(exe, ()))[:HISTORY] for exe, peak in peaks.items()
            }
            loud = {exe for exe, peak in peaks.items() if peak > AUDIBLE}
            if not loud <= self.heard:
                self.heard = self.heard | loud
            threading.Event().wait(RATE)


# -- drawing --------------------------------------------------------------------


def bar_lengths(history: tuple[float, ...], count: int) -> list[float]:
    """0-1 for each bar: now in the middle, a moment ago further out."""
    middle = count // 2
    lengths = []
    for index in range(count):
        ago = abs(index - middle)
        peak = history[ago] if ago < len(history) else 0.0
        fall = 1.0 - 0.55 * ago / max(1, middle)
        lengths.append(max(0.0, min(1.0, peak)) ** 0.6 * fall)
    return lengths


def draw_bars(
    surface: np.ndarray,
    geom,
    centre: tuple[float, float],
    radius: float,
    scale: float,
    history: tuple[float, ...],
    colour: tuple[int, int, int, int],
) -> tuple[int, int, int, int] | None:
    """Draw one slice's bars into premultiplied BGRA pixels. Returns the box used."""
    base = radius + 5 * scale
    gap = 8 * scale / base  # radians between bars
    span = (geom.start_cw - geom.end_cw) % (2 * math.pi) or 2 * math.pi
    count = max(3, min(2 * HISTORY - 1, int(span * 0.86 / gap)) | 1)
    lengths = bar_lengths(history, count)
    if max(lengths) < 0.02:
        return None
    lines = []
    for index, length in enumerate(lengths):
        angle = geom.mid + (index - count // 2) * gap
        far = base + (2 + 0.2 * radius * length)
        dx, dy = math.cos(angle), -math.sin(angle)
        lines.append(
            (centre[0] + dx * base, centre[1] + dy * base, centre[0] + dx * far, centre[1] + dy * far)
        )
    pad = 4 * scale
    xs = [v for line in lines for v in line[::2]]
    ys = [v for line in lines for v in line[1::2]]
    height, width = surface.shape[:2]
    left, top = max(0, int(min(xs) - pad)), max(0, int(min(ys) - pad))
    right, bottom = min(width, int(max(xs) + pad) + 1), min(height, int(max(ys) + pad) + 1)
    if right <= left or bottom <= top:
        return None
    ss = 2
    art = Image.new("RGBA", ((right - left) * ss, (bottom - top) * ss), (*colour[:3], 0))
    draw = ImageDraw.Draw(art)
    thick = max(2, round(3.4 * scale * ss))
    for x0, y0, x1, y1 in lines:
        points = [((x - left) * ss, (y - top) * ss) for x, y in ((x0, y0), (x1, y1))]
        draw.line(points, fill=colour, width=thick)
        for x, y in points:
            r = thick / 2
            draw.ellipse((x - r, y - r, x + r, y + r), fill=colour)
    data = art.reduce(ss).tobytes("raw", "BGRa")
    patch = np.frombuffer(data, dtype=np.uint8).reshape(bottom - top, right - left, 4)
    area = surface[top:bottom, left:right]
    np.maximum(area, patch, out=area)  # neighbours' boxes may overlap
    return (left, top, right, bottom)


def clear_boxes(surface: np.ndarray, boxes: Iterable[tuple[int, int, int, int]]) -> None:
    for left, top, right, bottom in boxes:
        surface[top:bottom, left:right] = 0
