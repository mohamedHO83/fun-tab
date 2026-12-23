"""Workspaces: a set of windows and where they sit, saved and brought back.

A workspace records which apps were open and what part of which screen each one
filled, as fractions of the usable area so a change of resolution or taskbar
does not matter. Window titles are never written down: a title can be a
document name or an email subject, and matching by app and position works
without it.
"""

from __future__ import annotations

import ctypes
import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Optional

from PIL import Image, ImageDraw

from . import win32_types as w
from .config import _is_unsafe_config_path, config_path
from .windows_enum import (
    AppWindow,
    activate_window,
    frame_rect,
    launch_app,
    launch_target,
    load_stocked_icon,
    minimize_window,
    place_window,
)

Rect = tuple[int, int, int, int]
Box = tuple[float, float, float, float]  # left, top, right, bottom as 0..1

MAX_WORKSPACES = 8
MAX_SPOTS = 24
START_TIMEOUT = 25.0  # how long to wait for the windows of apps being started
# Starting one of these again would open a console, not the program it ran.
HOSTS = {
    "python.exe", "pythonw.exe", "java.exe", "javaw.exe", "node.exe",
    "applicationframehost.exe", "wscript.exe", "mshta.exe",
}  # fmt: skip


@dataclass(frozen=True)
class Screen:
    name: str
    rect: Rect
    work: Rect


@dataclass(frozen=True)
class Spot:
    """One window's place."""

    exe: str
    box: Box
    screen: str = ""
    maximized: bool = False
    aumid: str = ""
    launch: str = ""
    label: str = ""
    hwnd: int = 0  # only while Fun Tab runs, for "Go back"; never saved


@dataclass(frozen=True)
class Workspace:
    id: str
    name: str
    spots: tuple[Spot, ...]  # front window first


def screens() -> list[Screen]:
    """Every monitor, the main one first."""
    found = []
    for name, rect in w.enumerate_monitors():
        middle = ((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
        found.append(Screen(name, rect, w.work_area_at(*middle)))
    return sorted(found, key=lambda s: (s.rect[:2] != (0, 0), s.rect[:2]))


# -- reading a layout --------------------------------------------------------


def _screen_of(rect: Rect, where: list[Screen]) -> Screen:
    def shared(screen: Screen) -> int:
        a, b = rect, screen.rect
        return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(
            0, min(a[3], b[3]) - max(a[1], b[1])
        )

    return max(where, key=shared)


def to_box(rect: Rect, work: Rect) -> Box:
    wide, tall = max(1, work[2] - work[0]), max(1, work[3] - work[1])
    return (
        round((rect[0] - work[0]) / wide, 4),
        round((rect[1] - work[1]) / tall, 4),
        round((rect[2] - work[0]) / wide, 4),
        round((rect[3] - work[1]) / tall, 4),
    )


def from_box(box: Box, work: Rect) -> Rect:
    wide, tall = work[2] - work[0], work[3] - work[1]
    return (
        work[0] + round(box[0] * wide),
        work[1] + round(box[1] * tall),
        work[0] + round(box[2] * wide),
        work[1] + round(box[3] * tall),
    )


def capture(
    apps: Iterable[AppWindow],
    where: list[Screen],
    rect_of: Callable[[int], Optional[Rect]] = frame_rect,
) -> tuple[Spot, ...]:
    """The layout on screen now. Minimised windows are not part of it."""
    if not where:
        return ()
    spots = []
    for app in sorted(apps, key=lambda a: a.z_index):
        rect = rect_of(app.hwnd) if app.hwnd and not app.minimized else None
        if rect is None or not app.exe_name:
            continue
        screen = _screen_of(rect, where)
        startable = app.exe_name.lower() not in HOSTS or bool(app.aumid)
        spots.append(
            Spot(
                exe=app.exe_name.lower(),
                box=(0.0, 0.0, 1.0, 1.0) if app.maximized else to_box(rect, screen.work),
                screen=screen.name,
                maximized=app.maximized,
                aumid=app.aumid,
                launch=launch_target(app) if startable else "",
                label=(app.app_name or app.exe_name).strip()[:64],
                hwnd=app.hwnd,
            )
        )
    return tuple(spots[:MAX_SPOTS])


def name_for(spots: Iterable[Spot]) -> str:
    """A name from the biggest windows, such as "Google Chrome + Code"."""
    def area(spot: Spot) -> float:
        return (spot.box[2] - spot.box[0]) * (spot.box[3] - spot.box[1])

    labels: list[str] = []
    for spot in sorted(spots, key=lambda s: -area(s)):
        if spot.label and spot.label not in labels:
            labels.append(spot.label)
    if not labels:
        return "Workspace"
    if len(labels) <= 2:
        return " + ".join(labels)[:48]
    return f"{labels[0]}, {labels[1]} + {len(labels) - 2} more"[:48]


def save_layout(
    saved: list[Workspace], spots: tuple[Spot, ...]
) -> tuple[list[Workspace], Workspace, bool]:
    """Add a layout, or update the workspace that has exactly the same apps.

    Returns the new list, the workspace, and whether one was updated: saving
    again after nudging a window should not leave two near-identical copies.
    """
    apps = sorted(s.exe for s in spots)
    for index, old in enumerate(saved):
        if sorted(s.exe for s in old.spots) == apps:
            updated = replace(old, spots=spots)
            return [*saved[:index], updated, *saved[index + 1 :]], updated, True
    name, taken, number = name_for(spots), {s.name for s in saved}, 2
    base = name
    while name in taken:
        name, number = f"{base} ({number})", number + 1
    fresh = Workspace(uuid.uuid4().hex[:12], name, spots)
    return [*saved, fresh], fresh, False


# -- finding the windows again -----------------------------------------------


def _belongs(app: AppWindow, spot: Spot) -> bool:
    if spot.aumid and app.aumid:
        return spot.aumid.lower() == app.aumid.lower()
    return app.exe_name.lower() == spot.exe


def match(
    spots: Iterable[Spot],
    apps: Iterable[AppWindow],
    where: list[Screen],
    rect_of: Callable[[int], Optional[Rect]] = frame_rect,
) -> list[tuple[Spot, Optional[AppWindow]]]:
    """Pair each place with an open window of that app, moving as little as possible."""
    spots, free = list(spots), list(apps)
    pairs: dict[int, AppWindow] = {}
    for index, spot in enumerate(spots):  # a remembered window is itself
        same = next((a for a in free if spot.hwnd and a.hwnd == spot.hwnd), None)
        if same is not None and _belongs(same, spot):
            pairs[index] = same
            free.remove(same)

    def distance(spot: Spot, app: AppWindow) -> tuple:
        rect = None if app.minimized else rect_of(app.hwnd)
        if rect is None:
            return (1, 0, app.z_index)
        goal = target_rect(spot, where)
        return (0, sum(abs(a - b) for a, b in zip(rect, goal)), app.z_index)

    options = sorted(
        (distance(spots[i], app), i, app.hwnd)
        for i in range(len(spots))
        if i not in pairs
        for app in free
        if _belongs(app, spots[i])
    )
    by_hwnd = {a.hwnd: a for a in free}
    for _far, index, hwnd in options:
        if index not in pairs and hwnd in by_hwnd:
            pairs[index] = by_hwnd.pop(hwnd)
    return [(spot, pairs.get(index)) for index, spot in enumerate(spots)]


def target_rect(spot: Spot, where: list[Screen]) -> Rect:
    """Where a window should end up. A missing screen falls back to the main one."""
    screen = next((s for s in where if s.name == spot.screen), where[0] if where else None)
    if screen is None:
        return (0, 0, 800, 600)
    return screen.work if spot.maximized else from_box(spot.box, screen.work)


# -- the file ----------------------------------------------------------------


def store_path() -> Path:
    return config_path().with_name("workspaces.json")


def load(path: Optional[Path] = None) -> list[Workspace]:
    path = path or store_path()
    if _is_unsafe_config_path(path):
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        items = raw["workspaces"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    found = []
    for item in items if isinstance(items, list) else []:
        workspace = _read(item)
        if workspace is not None and all(workspace.id != f.id for f in found):
            found.append(workspace)
    return found[:MAX_WORKSPACES]


def _read(item) -> Optional[Workspace]:
    """One workspace from the file, or None if someone's edit broke it."""
    try:
        spots = []
        for raw in item["windows"][:MAX_SPOTS]:
            box = tuple(min(3.0, max(-2.0, float(v))) for v in raw["box"])
            exe = os.path.basename(str(raw["exe"])).lower()
            if len(box) != 4 or box[2] - box[0] < 0.01 or box[3] - box[1] < 0.01 or not exe:
                continue
            spots.append(
                Spot(
                    exe=exe,
                    box=box,
                    screen=str(raw.get("screen", "")),
                    maximized=bool(raw.get("maximized", False)),
                    aumid=str(raw.get("aumid", "")),
                    launch=str(raw.get("launch", "")),
                    label=str(raw.get("label", ""))[:64],
                )
            )
        name = str(item.get("name", "")).strip()[:48]
        if not spots:
            return None
        return Workspace(str(item["id"])[:32], name or name_for(spots), tuple(spots))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def save(workspaces: Iterable[Workspace], path: Optional[Path] = None) -> bool:
    path = path or store_path()
    if _is_unsafe_config_path(path):
        return False
    payload = {
        "version": 1,
        "workspaces": [
            {
                "id": ws.id,
                "name": ws.name,
                "windows": [
                    {
                        "exe": s.exe,
                        "label": s.label,
                        "aumid": s.aumid,
                        "launch": s.launch,
                        "screen": s.screen,
                        "maximized": s.maximized,
                        "box": list(s.box),
                    }
                    for s in ws.spots
                ],
            }
            for ws in workspaces
        ],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="workspaces.", suffix=".tmp", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
            os.replace(temporary, path)
        except Exception:
            os.unlink(temporary)
            raise
        return True
    except OSError:
        return False


# -- bringing one back ---------------------------------------------------------


class Restorer:
    """Moves the windows on a worker thread: each move waits on another program."""

    def __init__(self, list_windows: Callable[[], list[AppWindow]]) -> None:
        self._list = list_windows
        self._turn = 0
        self.thread: Optional[threading.Thread] = None

    def start(
        self,
        pairs: list[tuple[Spot, Optional[AppWindow]]],
        where: list[Screen],
        *,
        minimize: Iterable[int] = (),
        launch: bool = True,
    ) -> None:
        """A second restore takes over from one still waiting for apps to start."""
        self._turn += 1
        self.thread = threading.Thread(
            target=self._run,
            args=(self._turn, list(pairs), list(where), list(minimize), launch),
            name="fun-tab-workspace",
            daemon=True,
        )
        self.thread.start()

    def _run(self, turn, pairs, where, minimize, launch) -> None:
        w.ensure_com()
        for hwnd in minimize:
            minimize_window(hwnd)
        # Back to front, so the window that was in front ends up there again.
        for spot, app in reversed(pairs):
            if self._turn != turn:
                return
            if app is not None:
                place_window(app.hwnd, target_rect(spot, where), maximize=spot.maximized)
        if launch:
            self._start_missing(turn, [s for s, app in pairs if app is None and s.launch], where)

    def _start_missing(self, turn: int, missing: list[Spot], where: list[Screen]) -> None:
        """Start what is closed, and catch each window as it appears.

        One at a time per app: the second window of a browser can only be asked
        for once the first exists, and many apps only ever have one.
        """
        if not missing:
            return
        seen = {a.hwnd for a in self._list()}
        waiting: dict[str, Spot] = {}
        again: list[tuple[float, int, Spot]] = []
        failed: set[str] = set()
        deadline = time.monotonic() + START_TIMEOUT
        while (missing or waiting or again) and time.monotonic() < deadline:
            for spot in list(missing):
                if spot.exe in failed:
                    missing.remove(spot)
                elif spot.exe not in waiting:
                    missing.remove(spot)
                    if launch_app(spot.launch):
                        waiting[spot.exe] = spot
                    else:
                        failed.add(spot.exe)
            time.sleep(0.25)
            if self._turn != turn:
                return
            for app in self._list():
                if app.hwnd in seen or app.minimized:
                    continue
                spot = next((s for s in waiting.values() if _belongs(app, s)), None)
                if spot is None:
                    continue
                seen.add(app.hwnd)
                del waiting[spot.exe]
                place_window(
                    app.hwnd, target_rect(spot, where), maximize=spot.maximized, raise_it=False
                )
                # Many apps put themselves back where they last were a moment
                # after their window shows, so it is placed once more.
                again.append((time.monotonic() + 0.9, app.hwnd, spot))
            for due in [a for a in again if a[0] <= time.monotonic()]:
                again.remove(due)
                _when, hwnd, spot = due
                goal = target_rect(spot, where)
                now = frame_rect(hwnd)
                if now is not None and max(abs(a - b) for a, b in zip(now, goal)) > 8:
                    place_window(hwnd, goal, maximize=spot.maximized, raise_it=False)


def bring_forward(pairs: list[tuple[Spot, Optional[AppWindow]]]) -> int:
    """Give the frontmost window that is already open the keyboard."""
    front = next((app.hwnd for _spot, app in pairs if app is not None), 0)
    if front:
        activate_window(front)
    return front


# -- drawing one ----------------------------------------------------------------


def draw_map(
    theme, spots: Iterable[Spot], width: int, height: int, *, strong: bool = True
) -> Image.Image:
    """A workspace's busiest screen, to scale, with its apps' icons."""
    spots = list(spots)
    art = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(art)
    unit = max(1.0, height / 60)
    draw.rounded_rectangle(
        (0, 0, width - 1, height - 1),
        5 * unit,
        fill=theme.hub_fill,
        outline=theme.text if strong else theme.text_dim,
        width=max(1, round(1.6 * unit)),
    )
    names = [s.screen for s in spots]
    shown = max(dict.fromkeys(names), key=names.count) if names else ""
    inset, gap = 4 * unit, unit * 0.7
    across, down = width - 2 * inset, height - 2 * inset
    for spot in reversed([s for s in spots if s.screen == shown]):
        left, top, right, bottom = (min(1.0, max(0.0, v)) for v in spot.box)
        box = (
            inset + left * across + gap,
            inset + top * down + gap,
            inset + right * across - gap,
            inset + bottom * down - gap,
        )
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            continue
        draw.rounded_rectangle(
            box, 2.5 * unit, fill=theme.slice_hover, outline=theme.text_dim, width=max(1, round(unit))
        )
        size = int(min(box[2] - box[0], box[3] - box[1]) * 0.62)
        icon = load_stocked_icon(spot.exe) if size >= 6 else None
        if icon is not None:
            icon = icon.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
            art.alpha_composite(
                icon, (int((box[0] + box[2] - size) / 2), int((box[1] + box[3] - size) / 2))
            )
    return art
