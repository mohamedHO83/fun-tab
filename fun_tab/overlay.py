"""Layered overlay: dimmed backdrop, radial wheel, and a live preview card.

Rendering strategy
------------------
The wheel is split into cached layers instead of being repainted from scratch:

* ``base``  — shadow, ring, dividers, icons, drawn once per window set
* ``hl``    — the highlighted slice, one small bitmap per index
* ``hub``   — the centre disc with the ``n/total`` counter, per index
* ``label`` — the title / subtitle / hint band, per index

Changing selection therefore costs one copy plus three small composites, and
re-opening the wheel on an unchanged window set costs nothing at all. Every
layer is authored at 2x and downscaled, so edges stay clean.
"""

from __future__ import annotations

import ctypes
import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from typing import Callable, Optional

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from . import live_wallpaper, wallpaper
from . import win32_types as w
from .config import Config, Theme, alpha
from .config import mix as _mix
from .gdi import LayeredSurface, ScreenGrabber
from .orbit import Item, Orbit
from .wheel import RingLayout, WheelLayout, build_fan, build_wheel, pie_points
from .windows_enum import (
    AppWindow,
    capture_thumbnail,
    group_key,
    present_windows,
)
from .carry import DropTarget
from .sounding import Listener, clear_boxes, draw_bars
from .workspaces import draw_map

RENDER_SCALE = 2
PREVIEW_FADE = 0.13
# Aim angles are snapped to this, so a jittering pointer cannot cost a repaint
# per frame while still tracking smoothly by eye.
AIM_STEP = math.radians(1.5)

# Where the fan sits, in multiples of the ring's outer radius. It has to clear
# the ring's edge by enough that the two never read as one band, and it sets how
# much extra canvas the overlay needs.
FAN_INNER = 1.07
FAN_OUTER = 1.34

# The action ring and the workspace fan hold things to be told apart by a small
# drawing, so their entries are wider than a window's numeral and may spread
# further round.
ACTION_DEGREES = 15.0
CARRY_DWELL = 0.55  # seconds resting on a slice before what is carried goes there
WM_MOUSEACTIVATE, MA_NOACTIVATE = 0x0021, 3
WORKSPACE_DEGREES = 26.0
WIDE_FAN_DEGREES = 190.0

ICON_FONTS = (
    r"C:\Windows\Fonts\SegoeIcons.ttf",
    r"C:\Windows\Fonts\segmdl2.ttf",
)
TITLE_FONTS = (
    r"C:\Windows\Fonts\seguisb.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
)
BODY_FONTS = (
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
)

_FONT_CACHE: dict[tuple[str, int], ImageFont.ImageFont] = {}


def _font(paths: tuple[str, ...], size: float) -> ImageFont.ImageFont:
    px = max(8, int(round(size)))
    key = (paths[0], px)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    for path in paths:
        try:
            loaded = ImageFont.truetype(path, px)
            break
        except OSError:
            continue
    else:
        loaded = ImageFont.load_default()
    _FONT_CACHE[key] = loaded
    return loaded


def _ease_out_cubic(t: float) -> float:
    return 1 - (1 - t) ** 3


def _soften(plate: Image.Image, sigma: float) -> Image.Image:
    """Gaussian blur, done on a reduced copy when the blur is wide enough.

    Strength is the width of the blur and nothing else. Mixing the original
    back in to weaken it leaves readable text with a haze around it.
    """
    size = plate.size
    factor = max(1, int(sigma / 3))  # detail this fine would not survive anyway
    if factor > 1:
        plate = plate.reduce(factor)
    plate = plate.filter(ImageFilter.GaussianBlur(sigma / factor))
    return plate if factor == 1 else plate.resize(size, Image.Resampling.BILINEAR)


def _veil(cfg: Config) -> float:
    """How much of the background "How dark" takes away, 0..1."""
    if cfg.backdrop == "dim":
        return max(0.0, min(1.0, cfg.dim_veil / 255.0))
    # dim_veil is 0..220-ish; map it to a softer 0..~0.52 tint.
    return max(0.0, min(1.0, cfg.dim_veil / 220.0)) * 0.52


def treat_plate(plate: Image.Image, cfg: Config) -> Image.Image:
    """Blur and darken a captured desktop plate as the backdrop settings ask.

    Shared with the settings window so its preview is the same pixels the
    overlay will show, rather than an approximation that drifts.
    """
    # "dim" is the same frozen plate with the blur skipped: cheaper and
    # predictable. "blur" aims for a frosted/acrylic-ish look by combining
    # a modest blur radius with a translucent tint blend.
    amount = 0.0 if cfg.backdrop == "dim" else cfg.dim_blur

    if amount > 0.01:
        plate = _soften(plate, min(plate.size) / 35.0 * amount)

    if cfg.dim_veil > 0:
        if cfg.backdrop == "dim":
            # Plain darken for the "dim" mode.
            if plate.mode != "RGB":
                plate = plate.convert("RGB")
            factor = 1.0 - _veil(cfg)
            plate = plate.point([int(v * factor) for v in range(256)] * 3)
        else:
            # Acrylic-ish tint blend: translucent uniform veil rather than a
            # multiplicative darken, so the backdrop still reads as colour.
            theme = Theme.build(cfg)
            if plate.mode != "RGBA":
                plate = plate.convert("RGBA")
            tint_rgb = theme.card_fill[:3]
            tint = Image.new("RGBA", plate.size, tint_rgb + (255,))
            plate = Image.blend(plate, tint, _veil(cfg))

    return plate.convert("RGBA")


def _text_width(draw: ImageDraw.ImageDraw, text: str, font) -> float:
    if not text:
        return 0.0
    box = draw.textbbox((0, 0), text, font=font)
    return box[2] - box[0]


def _ellipsize(draw: ImageDraw.ImageDraw, text: str, font, max_width: float) -> str:
    if not text or _text_width(draw, text, font) <= max_width:
        return text
    low, high = 0, len(text)
    while low < high:
        mid = (low + high + 1) // 2
        if _text_width(draw, text[:mid] + "…", font) <= max_width:
            low = mid
        else:
            high = mid - 1
    return (text[:low] + "…") if low else "…"


def _centered(draw: ImageDraw.ImageDraw, text: str, cx: float, cy: float, font, fill) -> None:
    if not text:
        return
    try:
        draw.text((cx, cy), text, font=font, fill=fill, anchor="mm")
    except (ValueError, AttributeError):
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(
            (cx - (box[2] - box[0]) / 2, cy - (box[3] - box[1]) / 2),
            text,
            font=font,
            fill=fill,
        )


def _scale_alpha(img: Image.Image, factor: float) -> Image.Image:
    """Uniformly fade an image.

    Pillow applies `point` through a 256-entry lookup table in C. Going via
    NumPy instead means `np.array` packing the image to bytes, a float
    round-trip and a repack -- four passes and three allocations for what is
    one pass over a single channel.
    """
    if factor >= 0.999:
        return img
    if factor <= 0.001:
        return Image.new("RGBA", img.size, (0, 0, 0, 0))
    faded = img.copy()
    faded.putalpha(img.getchannel("A").point(lambda value: int(value * factor)))
    return faded


@dataclass
class Layer:
    """A pre-rendered bitmap and where it sits on the 1x canvas."""

    img: Image.Image
    pos: tuple[int, int]


@dataclass
class WheelLayers:
    base: Image.Image
    layout: RingLayout
    # Rim marks for every slice at once: they say nothing about the selection,
    # so one layer serves every frame.
    marks: Optional[Image.Image] = None
    hl: dict[int, Layer] = field(default_factory=dict)
    hub: dict[int, Layer] = field(default_factory=dict)
    label: dict[int, Layer] = field(default_factory=dict)
    frames: dict[int, Image.Image] = field(default_factory=dict)
    # Keyed by the expanded slice, not by the selection inside it: the fan's
    # pixels only change when a different app is expanded, which is far rarer.
    fan: dict[int, Layer] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Background preview capture
# ---------------------------------------------------------------------------


class PreviewWorker:
    """Serialised off-thread window captures, newest selection first.

    PrintWindow can take tens of milliseconds and minimised windows need an
    off-screen restore, so none of it may touch the UI thread. One worker keeps
    the ordering predictable and avoids stampeding a dozen apps at once.
    """

    def __init__(self, on_ready: Callable[[int, int, Image.Image], None]) -> None:
        self._on_ready = on_ready
        self._cv = threading.Condition()
        self._queue: deque[tuple[int, int, bool]] = deque()
        self._urgent: Optional[tuple[int, int, bool]] = None
        self._gen = 0
        self._stop = False
        self._thread: Optional[threading.Thread] = None
        self.size = (400, 225)

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="fun-tab-preview", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()

    def new_generation(self) -> int:
        with self._cv:
            self._gen += 1
            self._queue.clear()
            self._urgent = None
            return self._gen

    @property
    def generation(self) -> int:
        return self._gen

    def request(self, hwnd: int, *, urgent: bool, allow_minimized: bool) -> None:
        with self._cv:
            item = (self._gen, int(hwnd), allow_minimized)
            if urgent:
                self._urgent = item
            else:
                self._queue.append(item)
            self._cv.notify()

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._stop and self._urgent is None and not self._queue:
                    self._cv.wait()
                if self._stop:
                    return
                if self._urgent is not None:
                    item = self._urgent
                    self._urgent = None
                else:
                    item = self._queue.popleft()
                current = self._gen
                width, height = self.size

            gen, hwnd, allow_minimized = item
            if gen != current:
                continue
            try:
                img = capture_thumbnail(
                    hwnd, width, height, allow_minimized=allow_minimized
                )
            except Exception:
                img = None
            if img is not None:
                self._on_ready(gen, hwnd, img)


# ---------------------------------------------------------------------------
# Overlay
# ---------------------------------------------------------------------------


@dataclass
class Press:
    """The left button, from going down on a slice until it comes up."""

    app: AppWindow
    index: int
    at: tuple[int, int]
    when: float
    in_fan: bool
    dragging: bool = False
    onto: int = 0  # the window it is over


class Overlay:
    def __init__(self, cfg: Optional[Config] = None) -> None:
        self.cfg = cfg or Config()
        self.theme = Theme.build(self.cfg)
        self._theme_rev = 0

        self.hwnd = 0
        self._dim_hwnd = 0
        # Under the backdrop, and only for a live wallpaper that is blurred:
        # the blur is a window effect and needs something below it to work on.
        self._sky_hwnd = 0
        self._mirror = live_wallpaper.Mirror()
        self._acrylic: Optional[tuple] = None  # the tint the backdrop has now
        self._preview_hwnd = 0
        self._origin_hwnd = 0
        self._held_hwnd = 0  # the icon that follows a drag
        self._sound_hwnd = 0  # the bars round apps that are playing
        self._wndprocs: list = []

        self._dim = LayeredSurface()
        self._wheel = LayeredSurface()
        self._preview = LayeredSurface()
        self._origin = LayeredSurface()
        self._sound = LayeredSurface()
        self._held = LayeredSurface()
        self._grabber = ScreenGrabber()  # UI thread: stretching the plate out

        # Backdrop capture. The worker gets its own grabber so a capture in
        # flight never shares a DC with the paint that is presenting one.
        self._capture_grabber = ScreenGrabber()
        self._capture_lock = threading.Lock()
        self._capture_thread: Optional[threading.Thread] = None
        self._plate_lock = threading.Lock()
        # The wallpaper, treated and ready, per monitor. What Orbit's windows
        # lift off from: a blur of the windows themselves would leave their
        # ghosts behind, and goes black under a dark app.
        self._walls: dict[tuple[int, int, int, int], tuple] = {}
        self._wall_thread: Optional[threading.Thread] = None
        self._plate: Optional[Image.Image] = None
        self._plate_rect: tuple[int, int, int, int] = (0, 0, 0, 0)
        self._plate_at = 0.0
        self._backdrop_plate: Optional[Image.Image] = None

        self._visible = False
        self._sticky = False
        # `_apps` is a flat list: MRU slices first, then the pinned lane. Digit
        # jumps, labels and hub caches can treat that as one index space. Tab
        # and the mouse wheel walk clockwise around the painted wheel instead,
        # so a pin at six o'clock is on the way around rather than a jump at
        # the end of the list.
        self._apps: list[AppWindow] = []
        self._all_apps: list[AppWindow] = []
        self._lane_count = 0
        self._selected = 0
        self._query = ""
        self._query_matched = True

        # Sub-ring. `_expanded` is latched on entry rather than recomputed per
        # frame: inside the fan the angle is choosing a window, so letting it
        # keep choosing the app as well would change both at once.
        self._expanded: Optional[int] = None
        self._fan_apps: list[AppWindow] = []
        self._fan_layout: Optional[WheelLayout] = None
        self._fan_selected = 0
        self._launching: Optional[AppWindow] = None
        # Live windows around the wheel. They replace the preview card: every
        # window is already on screen, moving.
        self._orbit = Orbit()
        self._card_on = True

        self._monitor = (0, 0, 1920, 1080)
        self._dpi = 96
        # Which monitor's `scale`/`preview_position` override is in effect.
        # Tracked separately from `_dpi` because two monitors can share a DPI
        # while still wanting different per-monitor overrides.
        self._monitor_id = ""
        self._metrics_monitor_id = ""
        self._wheel_origin = (0, 0)
        self._preview_origin = (0, 0)

        self._on_commit: Optional[Callable[[], None]] = None
        self._on_cancel: Optional[Callable[[], None]] = None
        self._on_context: Optional[Callable[[], None]] = None
        self._on_close: Optional[Callable[[], None]] = None
        # Turns a search no window answers into apps that could be started.
        self.find_apps: Optional[Callable[[str], list[AppWindow]]] = None
        self.compat_active = False

        self._layers: Optional[WheelLayers] = None
        self._layer_cache: OrderedDict[tuple, WheelLayers] = OrderedDict()
        self._plate_cache: dict[tuple, Image.Image] = {}
        # Keyed by id(icon), so each entry keeps that icon alive: Python reuses
        # the id of a freed image, and the next app would get the wrong logo.
        self._icon_cache: dict[tuple, tuple[Image.Image, Image.Image]] = {}
        self._icon_variants: dict[tuple, tuple[Image.Image, Image.Image]] = {}
        self._wedge_cache: dict[tuple, Layer] = {}
        self._hub_cache: dict[tuple, Layer] = {}
        self._label_cache: dict[tuple, Layer] = {}
        self._pip_cache: dict[tuple, Image.Image] = {}
        self._fan_cache: dict[tuple, Layer] = {}
        self._fan_frames: dict[tuple, tuple[Image.Image, Image.Image]] = {}

        self._shown_at = 0.0
        self._last_frame = 0.0
        self._sel_from = -1
        self._sel_t0 = 0.0
        self._dirty = True
        self._written_frame = None

        self._thumbs: dict[int, Image.Image] = {}
        self._thumb_stamp: dict[int, int] = {}
        self._thumb_at: dict[int, float] = {}
        self._thumb_seq = 0
        self._pending: list[tuple[int, int, Image.Image]] = []
        self._pending_lock = threading.Lock()
        self._worker = PreviewWorker(self._on_capture)
        self._preview_t0 = 0.0
        self._card_key: tuple = ()
        self._card_cache: dict[tuple, Image.Image] = {}
        self._chrome_cache: dict[tuple, tuple[Image.Image, Image.Image]] = {}
        self._placeholder_cache: dict[tuple, Image.Image] = {}

        # Aim origin, and the last cursor position seen by the frame loop.
        self._mouse_anchor: Optional[tuple[int, int]] = None
        self._last_cursor: Optional[tuple[int, int]] = None
        self._mouse_slop = 8
        # Direction the cursor is aiming, drawn as a tick on the rim. None
        # whenever the pointer is not the authority, so it disappears the
        # moment a key is pressed.
        self._aim_angle: Optional[float] = None
        self._written_aim: Optional[float] = None
        # The pivot marker. Kept separately from `_mouse_anchor` because it
        # stays put, greyed out, while the keyboard is driving — the anchor
        # itself is cleared then, and a marker that vanished on every keypress
        # would defeat the point of showing where aiming starts from.
        self._origin_at: Optional[tuple[int, int]] = None
        self._origin_live = False
        self._origin_shown: tuple = ()
        self._origin_cache: dict[tuple, Image.Image] = {}

        # Supplied by the app; a bare overlay has neither workspaces nor actions.
        self.workspace_entries: Optional[Callable[[list[AppWindow]], list[AppWindow]]] = None
        self.actions_for: Optional[Callable[[AppWindow], list[AppWindow]]] = None
        self.plan_for: Optional[Callable[[AppWindow, list[AppWindow]], dict]] = None
        self._fan_kind = "windows"  # or "actions" / "workspaces"
        self._fan_target: Optional[AppWindow] = None  # what the actions are about
        self._aim_literal = False
        self._fan_pinned = False  # opened by a click or key: pulling back keeps it
        self._fan_back: Optional[int] = None  # the window entry the ring opened from
        self._fan_from: Optional[tuple[int, int]] = None  # pointer when it opened
        self._aim_reach = 0.0
        self._aim_live = False  # the pointer, not the keyboard, is choosing
        self._aim_still_since = 0.0
        self._notice_until = 0.0
        self._plan_key: object = None
        self.listener = Listener()
        # A slice being dragged onto another, to put the two side by side.
        self.fuse_for: Optional[Callable[[AppWindow, AppWindow], Optional[AppWindow]]] = None
        self._press: Optional[Press] = None
        self._fused: Optional[AppWindow] = None  # what letting go would do
        # Something is being dragged from another program over the wheel.
        self._carrying = False
        self._drops = DropTarget(self._carried_over, self._carry_dropped)
        self._sound_at = 0.0
        self._sound_boxes: list[tuple[int, int, int, int]] = []
        self._sound_heard: frozenset[str] = frozenset()
        self._volume_shown: Optional[tuple[str, float]] = None
        self._workspace_icon: Optional[Image.Image] = None

        self._apply_metrics(96)

    # -- properties --------------------------------------------------------

    @property
    def visible(self) -> bool:
        return self._visible

    @property
    def sticky(self) -> bool:
        return self._sticky

    @property
    def selected_index(self) -> int:
        return self._selected

    @property
    def apps(self) -> list[AppWindow]:
        return self._apps

    @property
    def query(self) -> str:
        return self._query

    @property
    def query_matched(self) -> bool:
        return self._query_matched

    @property
    def monitor(self) -> tuple[int, int, int, int]:
        """The screen the wheel is on, as (left, top, right, bottom)."""
        return self._monitor

    def selected_app(self) -> Optional[AppWindow]:
        """What committing right now would act on.

        Inside the fan that is a specific window (or "new window"), which is the
        whole point of the extra radial step.
        """
        if self._expanded is not None and self._fan_apps:
            index = min(self._fan_selected, len(self._fan_apps) - 1)
            if index >= 0:
                return self._fan_apps[index]
            if self._fan_target is not None:
                return self._fan_target  # the ring is open but nothing is picked
        if self._apps and 0 <= self._selected < len(self._apps):
            return self._apps[self._selected]
        return None

    def selected_slice(self) -> Optional[AppWindow]:
        """The slice being aimed at, ignoring any fan open on top of it."""
        if self._apps and 0 <= self._selected < len(self._apps):
            return self._apps[self._selected]
        return None

    def set_callbacks(
        self,
        on_commit: Callable[[], None],
        on_cancel: Callable[[], None],
        on_context: Optional[Callable[[], None]] = None,
        on_close: Optional[Callable[[], None]] = None,
    ) -> None:
        self._on_commit = on_commit
        self._on_cancel = on_cancel
        self._on_context = on_context
        self._on_close = on_close

    # -- lifecycle ---------------------------------------------------------

    def create(self) -> int:
        hinstance = w.kernel32.GetModuleHandleW(None)
        self._register(hinstance, "FunTabDimClass", self._make_passive_proc())
        self._register(hinstance, "FunTabSkyClass", self._make_passive_proc())
        self._register(hinstance, "FunTabWheelClass", self._make_wheel_proc())
        self._register(hinstance, "FunTabPreviewClass", self._make_passive_proc())
        self._register(hinstance, "FunTabOriginClass", self._make_passive_proc())

        common_ex = (
            w.WS_EX_LAYERED | w.WS_EX_TOPMOST | w.WS_EX_TOOLWINDOW | w.WS_EX_NOACTIVATE
        )

        def make(class_name: str, title: str, extra: int = 0) -> int:
            hwnd = w.user32.CreateWindowExW(
                common_ex | extra,
                class_name,
                title,
                w.WS_POPUP,
                0,
                0,
                16,
                16,
                None,
                None,
                hinstance,
                None,
            )
            return int(hwnd or 0)

        self._sky_hwnd = make("FunTabSkyClass", "Fun Tab Wallpaper")
        self._dim_hwnd = make("FunTabDimClass", "Fun Tab Backdrop")
        self.hwnd = make("FunTabWheelClass", "Fun Tab")
        self._preview_hwnd = make("FunTabPreviewClass", "Fun Tab Preview")
        self._origin_hwnd = make("FunTabOriginClass", "Fun Tab Origin")
        self._held_hwnd = make("FunTabOriginClass", "Fun Tab Held", w.WS_EX_TRANSPARENT)
        self._held.hwnd = self._held_hwnd
        self._sound_hwnd = make("FunTabOriginClass", "Fun Tab Sound", w.WS_EX_TRANSPARENT)
        self._sound.hwnd = self._sound_hwnd
        if not (self._dim_hwnd and self.hwnd and self._preview_hwnd and self._origin_hwnd):
            raise OSError("Failed to create overlay windows")

        self._dim.hwnd = self._dim_hwnd
        self._wheel.hwnd = self.hwnd
        self._preview.hwnd = self._preview_hwnd
        self._origin.hwnd = self._origin_hwnd
        self._worker.start()
        self._drops.register((self._dim_hwnd, self._sky_hwnd, self.hwnd))
        return self.hwnd

    def destroy(self) -> None:
        self._orbit.close()
        self._mirror.close()
        self._worker.stop()
        self.listener.stop()
        self._drops.revoke()
        for surface in (self._dim, self._wheel, self._preview, self._origin, self._sound, self._held):
            surface.destroy()
        thread = self._capture_thread
        if thread is not None:
            thread.join(0.5)
        if self._wall_thread is not None:
            self._wall_thread.join(0.5)
        self._grabber.destroy()
        self._capture_grabber.destroy()

    def own_hwnds(self) -> tuple[int, ...]:
        ours = (self._dim_hwnd, self.hwnd, self._preview_hwnd, self._origin_hwnd)
        return tuple(h for h in (*ours, self._sky_hwnd, self._sound_hwnd, self._held_hwnd) if h)

    def apply_config(self, cfg: Config) -> None:
        self.cfg = cfg
        self.theme = Theme.build(cfg)
        self._theme_rev += 1
        self._layer_cache.clear()
        self._layers = None
        self._plate_cache.clear()
        self._icon_cache.clear()
        self._icon_variants.clear()
        self._wedge_cache.clear()
        self._hub_cache.clear()
        self._label_cache.clear()
        self._pip_cache.clear()
        self._fan_cache.clear()
        self._fan_frames.clear()
        self._card_cache.clear()
        self._chrome_cache.clear()
        self._placeholder_cache.clear()
        self._origin_cache.clear()
        self._origin_shown = ()
        self._thumbs.clear()
        self._thumb_at.clear()
        self._thumb_stamp.clear()
        with self._plate_lock:
            self._plate = None  # blur/veil/scale may all have moved
        self._backdrop_plate = None
        if self.hwnd:
            self._refresh_walls()
        self._apply_metrics(self._dpi)

    def prewarm_render(self, apps: list[AppWindow]) -> None:
        """Build the caches the first Alt+Tab would otherwise pay for.

        Resizing an RGBA icon costs a premultiply round-trip inside Pillow, and
        that is most of a cold open. Doing it at startup — on the UI thread, so
        nothing can race a live frame — makes the first wheel as fast as the
        hundredth.
        """
        if self._visible or not apps:
            return
        self._refresh_walls()
        self._update_monitor()
        saved = (
            self._apps, self._selected, self._lane_count, self._all_apps, self._layers
        )
        self._all_apps = list(apps)
        self._selected = 0
        try:
            # Presented rather than raw, so the warmed caches are keyed the way
            # the first open will actually ask for them — grouped, with the lane
            # already split out.
            self._apps = self._present_apps()
            self._ring_plate(*self._counts())
            idle_px = self._icon_size(1)
            active_px = self._highlight_icon_px(1)
            for app in self._apps:
                self._icon_variant(app, idle_px, idle=True)
                self._icon_variant(app, active_px, idle=False)
            for index in range(len(self._apps)):
                self._wedge(index)
                self._build_hub(index)
                self._build_label(index)
            self._rebuild_layers()
            for index in range(min(2, len(self._apps))):
                self._frame_for(index)  # a single tap lands on one of these
        except Exception:
            pass
        finally:
            (
                self._apps, self._selected, self._lane_count, self._all_apps, self._layers
            ) = saved

    def _register(self, hinstance, class_name: str, wndproc) -> None:
        wc = w.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(w.WNDCLASSEXW)
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        wc.hCursor = w.user32.LoadCursorW(None, 32512)
        w.user32.RegisterClassExW(ctypes.byref(wc))
        self._wndprocs.append(wndproc)

    # -- window procedures -------------------------------------------------

    _MOUSE_MSGS = (
        w.WM_LBUTTONDOWN,
        w.WM_LBUTTONUP,
        w.WM_RBUTTONDOWN,
        w.WM_RBUTTONUP,
        w.WM_MBUTTONDOWN,
        w.WM_MBUTTONUP,
        w.WM_XBUTTONDOWN,
        w.WM_XBUTTONUP,
        w.WM_MOUSEWHEEL,
        w.WM_MOUSEMOVE,
    )

    def _make_passive_proc(self):
        @w.WNDPROC
        def wndproc(hwnd, msg, wparam, lparam):
            if msg == w.WM_DESTROY:
                return 0
            if msg == w.WM_PAINT and hwnd in (self._dim_hwnd, self._sky_hwnd):
                self._paint_backdrop(hwnd)
                return 0
            if msg == w.WM_ERASEBKGND:
                return 1
            if msg == w.WM_NCHITTEST:
                return w.HTCLIENT
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE  # or a click lifts the backdrop over the wheel
            if msg == w.WM_RBUTTONUP and self._visible and self._on_cancel:
                # As with a left click, anywhere means the slice being aimed at.
                if not self.toggle_actions():
                    self._on_cancel()
                return 0
            if msg == w.WM_LBUTTONDOWN and self._visible:
                self._pressed(hwnd)
                return 0
            if msg == w.WM_LBUTTONUP and self._visible and self._lifted():
                return 0
            if msg == w.WM_LBUTTONUP and self._visible and self._on_commit:
                # The cursor is usually nowhere near the ring it is aiming at,
                # so a click anywhere has to mean "take this one".
                self._on_commit()
                return 0
            if msg == w.WM_MOUSEWHEEL and self._visible:
                self._scrolled(ctypes.c_short((wparam >> 16) & 0xFFFF).value)
                return 0
            if msg in self._MOUSE_MSGS:
                return 0  # absorb: clicks must never reach the apps underneath
            return w.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        return wndproc

    def _make_wheel_proc(self):
        @w.WNDPROC
        def wndproc(hwnd, msg, wparam, lparam):
            if msg == w.WM_DESTROY:
                w.user32.PostQuitMessage(0)
                return 0
            if msg == w.WM_ERASEBKGND:
                return 1
            if msg == WM_MOUSEACTIVATE:
                return MA_NOACTIVATE
            if msg == w.WM_LBUTTONDOWN:
                self._pressed(hwnd)
                return 0
            if msg == w.WM_LBUTTONUP:
                if self._lifted():
                    return 0
                x, y = _lparam_point(lparam)
                if self._point_on_wheel(x, y) and self._on_commit:
                    self._on_commit()
                return 0
            if msg == w.WM_RBUTTONUP:
                x, y = _lparam_point(lparam)
                if self._expanded is not None and self.toggle_actions():
                    return 0  # about the window the fan is pointing at
                if self._layers and self._point_on_wheel(x, y):
                    hit = self._layers.layout.aim(x, y)
                    if hit is not None and self.cfg.action_ring and self.actions_for:
                        self.select(hit, from_mouse=True)
                        if self.toggle_actions():
                            return 0
                    if hit is not None:
                        self.select(hit)
                        if self._on_context:
                            self._on_context()
                            return 0
                if self._on_cancel:
                    self._on_cancel()
                return 0
            if msg == w.WM_MBUTTONUP:
                if self._on_close:
                    self._on_close()
                return 0
            if msg == w.WM_MOUSEWHEEL:
                self._scrolled(ctypes.c_short((wparam >> 16) & 0xFFFF).value)
                return 0
            if msg in self._MOUSE_MSGS:
                # Movement is read by the frame loop instead: only the canvas
                # window gets WM_MOUSEMOVE, and aiming has to work off it.
                return 0
            if msg == w.WM_NCHITTEST:
                point = w.POINT(*_lparam_point(lparam))
                w.user32.ScreenToClient(hwnd, ctypes.byref(point))
                if self._point_on_wheel(point.x, point.y):
                    return w.HTCLIENT
                return w.HTTRANSPARENT  # empty canvas: let the backdrop take it
            return w.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        return wndproc

    def _point_on_wheel(self, x: float, y: float) -> bool:
        """Whether the pointer is close enough to be taken literally.

        With the sub-ring on this has to cover the fan's band too. Otherwise the
        literal region stops short of the radius that opens the fan, and the only
        way to reach depth is a flick long enough to measure from the anchor —
        which is to say, not by pointing at the thing.
        """
        if not self._layers:
            return False
        layout = self._layers.layout
        reach = max(1.06, self.cfg.subring_enter + 0.12) if self.cfg.subring else 1.06
        return math.hypot(x - layout.cx, y - layout.cy) <= layout.outer_r * reach

    # -- metrics -----------------------------------------------------------

    def _apply_metrics(self, dpi: int) -> None:
        cfg = self.cfg
        scale = (dpi / 96.0) * cfg.scale_for(self._monitor_id)
        self._dpi = dpi
        self._metrics_monitor_id = self._monitor_id
        self.s = scale

        self.outer_r = max(60, int(round(cfg.outer_radius * scale)))
        self.inner_r = max(20, int(round(min(cfg.inner_radius, cfg.outer_radius - 24) * scale)))
        # The fan is drawn outside the ring, so the canvas has to leave room for
        # it on all four sides — the lane sits at the bottom, so its fan lands
        # exactly where the label used to start.
        fans = cfg.subring or cfg.action_ring or cfg.workspaces
        self.fan_r = int(round(self.outer_r * (FAN_OUTER if fans else 1.0)))
        fan_pad = max(0, self.fan_r - self.outer_r)
        self.margin = int(round(30 * scale)) + fan_pad
        self.label_h = int(round((96 if cfg.show_hints else 92) * scale))
        self._mouse_slop = max(3, int(round(7 * scale)))
        self._origin_size = max(12, int(round(26 * scale)) // 2 * 2)  # even, so it centres

        self.canvas_w = self.outer_r * 2 + self.margin * 2
        self.canvas_h = self.margin + self.outer_r * 2 + fan_pad + self.label_h
        self.wheel_cx = self.canvas_w // 2
        self.wheel_cy = self.margin + self.outer_r
        self.label_top = self.wheel_cy + self.fan_r + int(round(16 * scale))

        self.f_title = _font(TITLE_FONTS, 21 * scale)
        self.f_sub = _font(BODY_FONTS, 12.5 * scale)
        self.f_hub = _font(TITLE_FONTS, 17 * scale)
        self.f_hint = _font(BODY_FONTS, 11.5 * scale)
        self.f_badge = _font(BODY_FONTS, 11 * scale)

        self.preview_w = int(round(cfg.preview_width * scale))
        self.preview_h = int(round(cfg.preview_height * scale))
        self.preview_pad = int(round(10 * scale))
        self.preview_margin = int(round(cfg.preview_margin * scale))
        self._worker.size = (self.preview_w, self.preview_h)

        self._min_dt = 1.0 / max(30, cfg.max_fps)

    def _metrics_signature(self) -> tuple:
        return (
            self.canvas_w,
            self.canvas_h,
            self.outer_r,
            self.inner_r,
            self._theme_rev,
            self.cfg.show_hints,
            self.cfg.show_subtitle,
            self.cfg.show_counter,
            self.cfg.group_pips,
            self.cfg.pin_slot_degrees,
            self.cfg.pin_gap_degrees,
        )

    def _counts(self) -> tuple[int, int]:
        """(MRU slices, lane slots) — everything geometric derives from this."""
        lane = min(self._lane_count, len(self._apps))
        return (len(self._apps) - lane, lane)

    def _update_monitor(self) -> None:
        point = w.POINT()
        w.user32.GetCursorPos(ctypes.byref(point))
        monitor = w.user32.MonitorFromPoint(point, w.MONITOR_DEFAULTTONEAREST)
        info = w.MONITORINFO()
        info.cbSize = ctypes.sizeof(w.MONITORINFO)
        if monitor and w.user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            rect = info.rcMonitor
            self._monitor = (rect.left, rect.top, rect.right, rect.bottom)
            dpi = w.monitor_dpi(int(monitor))
            monitor_id = w.monitor_device_name(int(monitor))
        else:
            self._monitor = (
                0,
                0,
                w.user32.GetSystemMetrics(0),
                w.user32.GetSystemMetrics(1),
            )
            dpi = 96
            monitor_id = ""
        self._monitor_id = monitor_id
        # Re-measure on a DPI change as before, and also on a same-DPI move to
        # a monitor with its own `scale` override — two screens can share a
        # DPI while still wanting different sizes.
        if dpi != self._dpi or monitor_id != self._metrics_monitor_id:
            self._apply_metrics(dpi)

    # -- show / hide -------------------------------------------------------

    def show(
        self,
        apps: list[AppWindow],
        selected: int = 0,
        sticky: bool = False,
        *,
        expand_fan: bool = False,
    ) -> None:
        if not apps:
            return
        if self.landing:
            self._end_landing()
            w.dwmapi.DwmFlush()  # off the screen before it is captured again
        self._update_monitor()

        self._all_apps = list(apps)
        self._apps = self._present_apps()
        if not self._apps:
            return
        self._selected = max(0, min(selected, len(self._apps) - 1))
        self._sticky = sticky
        self._query = ""
        self._query_matched = True
        self._plan_key = None
        self._aim_reach = 0.0
        self._collapse_fan()
        # Opening again answers the launching card's question, and with previews
        # off nothing else would ever take that surface back.
        self.hide_launching()
        self._sel_from = -1
        self._shown_at = time.perf_counter()
        self._sel_t0 = self._shown_at
        self._dirty = True
        self._written_frame = None
        self._written_aim = None
        self._aim_angle = None

        left, top, right, bottom = self._monitor
        width, height = right - left, bottom - top
        self._wheel_origin = (
            left + (width - self.canvas_w) // 2,
            top + (height - self.canvas_h) // 2,
        )
        self._preview_origin = self._preview_position(left, top, width, height)

        # Decided before anything of ours is on screen, so a capture that has
        # to happen here cannot catch the overlay in it.
        show_backdrop = self._present_backdrop(left, top, width, height)
        orbit = self._orbit_wanted() and (
            self._backdrop_plate is not None or self._mirror.active
        )
        self._card_on = self.cfg.preview_enabled and not orbit

        self._rebuild_layers()
        if expand_fan:
            # Alt+` used to flatten every window onto the ring, which meant a
            # second mental model for the same question. Now it just opens one
            # step further out, already in the fan.
            self._enter_fan(self._selected, select=1)
        self._render(self._shown_at, force=True)

        self._visible = True
        # Wherever the cursor happens to be is the origin to aim from, so the
        # wheel is equally usable with the pointer parked in a corner.
        point = w.POINT()
        w.user32.GetCursorPos(ctypes.byref(point))
        self._mouse_anchor = (int(point.x), int(point.y))
        self._last_cursor = self._mouse_anchor
        self._origin_at = self._mouse_anchor
        self._origin_live = True
        self._origin_shown = ()  # the window was hidden, so re-present regardless

        # The backdrop is sized explicitly because blur mode has no
        # UpdateLayeredWindow call to place it; the wheel and card were already
        # positioned by their own presents.
        if self._mirror.active and self._acrylic:
            w.user32.SetWindowPos(
                self._sky_hwnd,
                w.HWND_TOPMOST,
                left,
                top,
                width,
                height,
                w.SWP_SHOWWINDOW | w.SWP_NOACTIVATE,
            )
            w.user32.UpdateWindow(self._sky_hwnd)
        if show_backdrop:
            w.user32.SetWindowPos(
                self._dim_hwnd,
                w.HWND_TOPMOST,
                left,
                top,
                width,
                height,
                w.SWP_SHOWWINDOW | w.SWP_NOACTIVATE,
            )
            if self._backdrop_plate is not None:
                # Paint it in this frame rather than whenever the loop next
                # idles, so the wheel never appears over a bare desktop.
                w.user32.UpdateWindow(self._dim_hwnd)

        if orbit and not self._orbit.open(
            self._dim_hwnd,
            self._monitor,
            self._orbit_clear(),
            self._orbit_items(),
            self._selected,
            under=self._sky_hwnd if self._acrylic else 0,
        ):
            self._card_on = self.cfg.preview_enabled
            self._render_preview(self._shown_at, force=True)

        # Ordered deliberately: each SetWindowPos raises that window to the top
        # of the topmost band, so the marker ends up over the backdrop but
        # under the wheel, where it cannot cover a slice.
        self._present_origin()
        self._volume_shown = None
        self._press = self._fused = None
        self._carrying = False
        self._sound_heard = frozenset()
        if self.cfg.living_sound:
            self.listener.start()

        flags = w.SWP_SHOWWINDOW | w.SWP_NOACTIVATE | w.SWP_NOMOVE | w.SWP_NOSIZE
        if self._card_on:
            w.user32.SetWindowPos(self._preview_hwnd, w.HWND_TOPMOST, 0, 0, 0, 0, flags)
        w.user32.SetWindowPos(self.hwnd, w.HWND_TOPMOST, 0, 0, 0, 0, flags)

        self._start_previews()

    # -- orbit -------------------------------------------------------------

    def _orbit_wanted(self) -> bool:
        return bool(self.cfg.orbit and self.cfg.preview_enabled)

    def _orbit_items(self) -> list[Item]:
        """One window per slice; the open fan shows the one being pointed at."""
        layout = self._layout_1x()
        items = []
        planned = dict(self._orbit.plan)
        for index, app in enumerate(self._apps):
            geom = layout.slice_for(index)
            peers = app.peer_hwnds if planned else ()
            if index == self._expanded:
                app = self.selected_app() or app
                if not app.hwnd:
                    app = self._apps[index]
            for peer in peers:
                # A workspace places every window, not just the one on show.
                if peer != app.hwnd and peer in planned and geom is not None:
                    items.append(Item(1000 + len(items), peer, geom.mid, peer))
            if not app.hwnd or geom is None:
                continue
            if self.cfg.capture_minimized or not w.user32.IsIconic(app.hwnd):
                items.append(Item(index, app.hwnd, geom.mid, app.z_index))
        return items

    def _orbit_clear(self) -> tuple[float, float, float, float]:
        """The part of the screen the ring and its label need, monitor-relative."""
        x = self._wheel_origin[0] - self._monitor[0]
        y = self._wheel_origin[1] - self._monitor[1]
        return (
            x + self.wheel_cx - self.outer_r,
            y + self.wheel_cy - self.outer_r,
            x + self.wheel_cx + self.outer_r,
            y + self.canvas_h - int(24 * self.s),
        )

    @property
    def landing(self) -> bool:
        """The wheel is gone but its windows are still flying home."""
        return self._orbit.landing

    def pump_landing(self) -> None:
        if self.landing and not self._orbit.tick_landing(time.perf_counter()):
            self._end_landing()

    def _end_landing(self) -> None:
        self._orbit.close()
        flags = w.SWP_HIDEWINDOW | w.SWP_NOMOVE | w.SWP_NOSIZE | w.SWP_NOACTIVATE
        for hwnd in (self._dim_hwnd, self._sky_hwnd):
            w.user32.SetWindowPos(hwnd, w.HWND_TOPMOST, 0, 0, 0, 0, flags)
            self._set_layered(hwnd, False)  # drops the landing's fade too
        self._mirror.close()
        self._backdrop_plate = None

    def hide(self, land_on: int = 0, homes: Optional[dict] = None) -> None:
        """Take the wheel down. ``land_on`` is the window being switched to.

        ``homes`` maps windows that are being moved to where they are going,
        as screen rectangles, or to None when they are being minimised.
        """
        if not self._visible:
            return
        self._visible = False
        self._sticky = False
        self._worker.new_generation()
        flags = w.SWP_HIDEWINDOW | w.SWP_NOMOVE | w.SWP_NOSIZE | w.SWP_NOACTIVATE
        self.listener.stop()
        self.cancel_drag()
        self._sound_boxes = []
        for hwnd in (self.hwnd, self._preview_hwnd, self._origin_hwnd, self._sound_hwnd):
            w.user32.SetWindowPos(hwnd, w.HWND_TOPMOST, 0, 0, 0, 0, flags)
        left, top = self._monitor[:2]
        local = {
            hwnd: rect and (rect[0] - left, rect[1] - top, rect[2] - left, rect[3] - top)
            for hwnd, rect in (homes or {}).items()
        }
        if not self._orbit.land(land_on, local):
            self._end_landing()
        self._apps = []
        self._all_apps = []
        self._lane_count = 0
        self._collapse_fan()
        self._launching = None
        self._layers = None
        self._mouse_anchor = None
        self._last_cursor = None
        self._aim_angle = None
        self._origin_at = None
        self._origin_live = False
        self._origin_shown = ()
        self._card_key = ()
        self._query = ""
        self._query_matched = True
        self._thumbs.clear()
        self._thumb_at.clear()
        self._thumb_stamp.clear()
        with self._pending_lock:
            self._pending.clear()
        with self._plate_lock:
            self._plate = None
            self._plate_rect = None
            self._plate_at = 0.0

    # -- launch feedback ---------------------------------------------------
    #
    # Everything else Fun Tab does finishes inside a frame. Launching does not,
    # and a wheel that vanishes with nothing visibly happening for two seconds
    # reads as a failure rather than as a cold start. So the preview window —
    # already its own layered surface, already positioned — stays behind to say
    # so, and is dismissed by the real foreground event rather than a timer.

    def show_launching(self, app: AppWindow, card: Optional[Image.Image] = None) -> None:
        if not self._preview_hwnd or (card is None and not self.cfg.preview_enabled):
            return
        self._launching = app
        self._notice_until = 0.0
        card = card or self._launch_card(app)
        if not self._preview.ensure(*card.size):
            return
        self._preview.write(card)
        x, y = self._preview_origin
        self._preview.present(x, y, 1.0)
        w.user32.SetWindowPos(
            self._preview_hwnd,
            w.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            w.SWP_SHOWWINDOW | w.SWP_NOACTIVATE | w.SWP_NOMOVE | w.SWP_NOSIZE,
        )

    def show_notice(self, app: AppWindow, headline: str, note: str, seconds: float = 2.2) -> None:
        """A card that says something was done, for actions with nothing to see."""
        if not self._preview_hwnd:
            return
        self.show_launching(app, self._status_card(app, headline, note))
        self._notice_until = time.perf_counter() + seconds

    @property
    def has_notice(self) -> bool:
        return bool(self._notice_until)

    def pump_notice(self) -> None:
        if self._notice_until and time.perf_counter() >= self._notice_until:
            self.hide_launching()

    def hide_launching(self) -> None:
        if self._launching is None:
            return
        self._launching = None
        self._notice_until = 0.0
        self._card_key = ()
        w.user32.SetWindowPos(
            self._preview_hwnd,
            w.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            w.SWP_HIDEWINDOW | w.SWP_NOACTIVATE | w.SWP_NOMOVE | w.SWP_NOSIZE,
        )

    @property
    def launching(self) -> Optional[AppWindow]:
        return self._launching

    def _launch_card(self, app: AppWindow) -> Image.Image:
        name = (app.app_name or app.exe_name or "the app").strip()
        return self._status_card(app, f"Starting {name}…", "this one was not running")

    def _status_card(self, app: AppWindow, headline: str, note: str) -> Image.Image:
        """A preview card for an app with no window to photograph.

        The normal card would sit on "loading preview…" forever, which reads as
        a broken capture rather than as an app that simply is not running.
        """
        key = ("status", headline, note, app.app_name, self.preview_w, self.preview_h, self._theme_rev)
        cached = self._card_cache.get(key)
        if cached is not None:
            return cached

        theme = self.theme
        pw, ph, pad = self.preview_w, self.preview_h, self.preview_pad
        frame, mask = self._card_chrome()
        img = frame.copy()

        inner = Image.new("RGBA", (pw, ph), alpha(theme.card_fill, 255))
        draw = ImageDraw.Draw(inner, "RGBA")
        icon_px = int(76 * self.s)
        icon = self._icon_at(app, icon_px)
        if icon is not None:
            inner.alpha_composite(
                icon, ((pw - icon_px) // 2, (ph - icon_px) // 2 - int(14 * self.s))
            )
        _centered(draw, headline, pw / 2, ph - int(38 * self.s), self.f_sub, theme.text)
        _centered(draw, note, pw / 2, ph - int(20 * self.s), self.f_hint, theme.text_dim)
        img.paste(inner, (pad, pad), mask)

        self._card_cache[key] = img
        _trim(self._card_cache, 12)
        return img

    def _preview_position(
        self, left: int, top: int, width: int, height: int
    ) -> tuple[int, int]:
        card_w = self.preview_w + self.preview_pad * 2
        card_h = self.preview_h + self.preview_pad * 2
        gap = self.preview_margin
        position = self.cfg.preview_position_for(self._monitor_id)
        x = left + gap
        y = top + gap
        if "right" in position:
            x = left + width - card_w - gap
        if "center" in position:
            x = left + (width - card_w) // 2
        if "bottom" in position:
            y = top + height - card_h - gap
        return (x, y)

    # -- navigation --------------------------------------------------------

    def select(self, index: int, *, animate: bool = True, from_mouse: bool = False) -> None:
        if not self._apps:
            return
        index = max(0, min(index, len(self._apps) - 1))
        if index == self._selected:
            return
        if not from_mouse:
            # Every discrete pick — Tab, digits, search, the scroll wheel —
            # takes the wheel back off the pointer.
            self._release_mouse()
        # Aiming somewhere else is a statement about which app, so any fan open
        # on the old slice is answering a question that is no longer being asked.
        self._collapse_fan()
        self._sel_from = self._selected if animate else -1
        self._sel_t0 = time.perf_counter()
        self._selected = index
        self._dirty = True
        self._request_preview(self._apps[index].hwnd, urgent=True)

    def cycle(self, delta: int) -> None:
        if not self._apps:
            return
        order = self._ring_for(*self._counts()).clockwise_indices()
        if not order:
            return
        try:
            pos = order.index(self._selected)
        except ValueError:
            pos = min(self._selected, len(order) - 1)
        count = len(order)
        if self.cfg.wrap_navigation:
            pos = (pos + delta) % count
        else:
            pos = max(0, min(pos + delta, count - 1))
        self.select(order[pos])

    def jump(self, number: int) -> bool:
        """1-9 pick a slice directly; 0 means the tenth."""
        index = (number - 1) if number > 0 else 9
        if 0 <= index < len(self._apps):
            self.select(index)
            return True
        return False

    def first(self) -> None:
        self.select(0)

    def last(self) -> None:
        self.select(len(self._apps) - 1)

    # -- sub-ring ----------------------------------------------------------
    #
    # Aim a short way from the hub and you are picking an application, exactly
    # as before. Overshoot the ring and that application's windows fan out
    # further out, so the same flick keeps meaning "that app" and the distance
    # says which of its windows. Apps with nothing to fan never expand, so
    # overshooting one is never punished.

    @property
    def expanded(self) -> Optional[int]:
        return self._expanded

    @property
    def fan_apps(self) -> list[AppWindow]:
        return list(self._fan_apps)

    @property
    def fan_selected(self) -> int:
        return self._fan_selected

    def _fan_entries(self, index: int) -> list[AppWindow]:
        """What a slice's fan would contain, or [] if it has no depth.

        A closed pinned slot is the degenerate case: one entry, "new window".
        Launching is then not a separate code path, just a fan of length one.
        """
        if not (0 <= index < len(self._apps)):
            return []
        app = self._apps[index]
        if app.action == "workspaces":
            return self.workspace_entries(self._all_apps) if self.workspace_entries else []
        if app.is_dead:
            return [replace(app, title="New window")]

        peers = [a for a in self._all_apps if a.hwnd in app.peer_hwnds]
        peers.sort(key=lambda a: a.z_index)
        if len(peers) < 2 and not (app.is_pinned and self.cfg.subring_new_window):
            return []
        entries = peers or [app]
        if app.is_pinned and self.cfg.subring_new_window:
            # Only offered for pinned slots: those are the ones with a recorded
            # launch target, and spawning a window is what their slot is for.
            entries = entries + [replace(app, hwnd=0, title="New window", running=False)]
        return entries

    def _enter_fan(self, index: int, *, select: Optional[int] = None) -> bool:
        entries = self._fan_entries(index)
        if not entries:
            return False
        if self._expanded == index:
            return True
        self._expanded = index
        self._fan_apps = entries
        self._fan_kind = "workspaces" if self._apps[index].action else "windows"
        self._fan_pinned = False
        self._fan_target = None
        self._fan_from = None
        self._fan_layout = None
        self._fan_dirty(index)
        # Opens on the window that is already the slice's face, so the fan
        # appears showing where you are rather than having moved you somewhere.
        if select is None:
            select = next(
                (i for i, a in enumerate(entries) if a.hwnd == self._apps[index].hwnd), 0
            )
        self._fan_selected = min(max(select, 0), len(entries) - 1)
        return True

    def _collapse_fan(self) -> None:
        if self._expanded is None and not self._fan_apps:
            return
        was = self._expanded
        self._expanded = None
        self._fan_apps = []
        self._fan_kind = "windows"
        self._fan_pinned = False
        self._fan_target = None
        self._fan_back = None
        self._fan_from = None
        self._fan_layout = None
        self._fan_selected = 0
        self._fan_dirty(was)

    # -- action ring and workspaces ------------------------------------------
    #
    # Both are fans like any other, with entries that do something instead of
    # naming a window. The difference that matters is that nothing is chosen
    # when the action ring opens: letting go then still just switches, so an
    # app opened by accident costs nothing.

    @property
    def fan_kind(self) -> str:
        """"windows", "actions" or "workspaces" — or "" when no fan is open."""
        return self._fan_kind if self._expanded is not None else ""

    def open_actions(self, *, pinned: bool = True) -> bool:
        """Fan out what can be done with the window being pointed at."""
        target = self.selected_app()
        if not self.cfg.action_ring or self.actions_for is None or target is None:
            return False
        if target.action or not self._layers:
            return False
        entries = self.actions_for(self._acted_on(target))
        if not entries:
            return False
        self._fan_back = self._fan_selected if self.fan_kind == "windows" else None
        self._expanded = self._selected
        self._fan_apps = entries
        self._fan_kind = "actions"
        self._fan_pinned = pinned
        self._fan_target = target
        self._fan_from = self._last_cursor
        self._fan_layout = None
        self._fan_selected = -1
        self._fan_dirty(self._selected)
        return True

    def _acted_on(self, target: AppWindow) -> AppWindow:
        """The window a ring is about, knowing what its slice knows.

        A window in a fan is a plain one: that its app is pinned, and how to
        start it, is only recorded on the slice. "New window" has nothing to act
        on yet, so there the ring is about the app's window that is open.
        """
        face = self.selected_slice()
        if face is None:
            return target
        if not target.hwnd and face.hwnd:
            return face
        return replace(target, slot=face.slot, launch=target.launch or face.launch)

    def _leave_actions(self) -> None:
        """Close the ring, back to the window that was being pointed at."""
        index, back = self._expanded, self._fan_back
        self._collapse_fan()
        self._aim_still_since = math.inf  # still resting there is not asking again
        if index is not None and back is not None:
            self._enter_fan(index, select=back)

    def toggle_actions(self) -> bool:
        """Right-click or the menu key. False if there is no ring to show."""
        if self.fan_kind == "actions":
            self._leave_actions()
            return True
        return self.open_actions()

    def open_workspaces(self) -> bool:
        """Keep the wheel up with the saved workspaces fanned out."""
        if self._expanded is None and not self._enter_fan(self._selected):
            return False
        self._sticky = True
        self._fan_pinned = True
        self._fan_from = self._last_cursor
        return True

    def close_ring(self) -> bool:
        """Esc: back out of an action ring first, and only then of the wheel."""
        if self.fan_kind != "actions":
            return False
        self._leave_actions()
        return True

    def fan_jump(self, number: int) -> bool:
        """1-9 while a ring of actions or workspaces is open."""
        index = (number - 1) if number > 0 else 9
        if self.fan_kind not in ("actions", "workspaces") or index >= len(self._fan_apps):
            return False
        self._fan_selected = index
        self._fan_dirty(self._expanded)
        return True

    def _aim_wide_fan(self, layout: RingLayout, x: float, y: float, reach: float) -> None:
        """Point at an action or a workspace; pulling back points at none."""
        if self._fan_from is not None and self._last_cursor is not None:
            moved = math.dist(self._fan_from, self._last_cursor)
            if moved < self._mouse_slop * 2:
                return  # it opened under a resting pointer, which is not a pick
            self._fan_from = None
        near = layout.outer_r if self._aim_literal else layout.inner_r
        fan = self._fan_geometry()
        picked = fan.aim(x, y, min_r=0.0) if fan is not None and reach >= near else None
        self._pick_in_fan(-1 if picked is None else picked)

    def _pick_in_fan(self, index: int) -> None:
        if index == self._fan_selected:
            return
        self._fan_selected = index
        self._fan_dirty(self._expanded)
        target = self.selected_app()
        if target is not None and target.hwnd:
            self._request_preview(target.hwnd, urgent=True)

    def _maybe_dwell(self, now: float) -> None:
        """Pushed past an app and holding still: offer what it can do.

        Over a fan of several windows a pause may just be someone reading them,
        so there it takes twice as long.
        """
        if self._carrying:
            self._maybe_deliver(now)
            return
        wait = self.cfg.action_dwell
        if not wait or not self._aim_live or not self._layers or self._press is not None:
            return
        if self.fan_kind not in ("", "windows"):
            return
        if self._expanded is not None and sum(1 for a in self._fan_apps if a.hwnd) > 1:
            wait *= 2
        if self._aim_reach < self._layers.layout.outer_r * self.cfg.subring_enter:
            return
        if now - self._aim_still_since >= wait:
            self._aim_still_since = math.inf  # once per rest, or Esc would reopen it
            self.open_actions(pinned=False)

    def _update_plan(self) -> None:
        """Send the flying windows where the workspace pointed at would put them."""
        app = self._fused or self.selected_app()
        key = app.value if app is not None and app.action == "workspace" else None
        if key == self._plan_key:
            return
        self._plan_key = key
        plan = self.plan_for(app, self._all_apps) if key is not None and self.plan_for else {}
        left, top, right, bottom = self._monitor
        self._orbit.plan = {
            hwnd: (rect[0] - left, rect[1] - top, rect[2] - left, rect[3] - top)
            for hwnd, rect in plan.items()
            if rect[0] < right and rect[2] > left and rect[1] < bottom and rect[3] > top
        }

    @property
    def workspace_icon(self) -> Image.Image:
        if self._workspace_icon is None:
            size, ss = 96, 4
            art = Image.new("RGBA", (size * ss, size * ss), (0, 0, 0, 0))
            draw = ImageDraw.Draw(art)
            for box, colour in (
                ((8, 14, 50, 82), (74, 158, 255, 255)),
                ((56, 14, 88, 44), (62, 207, 142, 255)),
                ((56, 50, 88, 82), (255, 122, 69, 255)),
            ):
                draw.rounded_rectangle([v * ss for v in box], 7 * ss, fill=colour)
            self._workspace_icon = art.resize((size, size), Image.Resampling.LANCZOS)
        return self._workspace_icon

    def _workspaces_slice(self) -> AppWindow:
        """The slice everything saved lives behind."""
        return AppWindow(
            hwnd=0,
            title="Workspaces",
            class_name="",
            pid=0,
            icon=self.workspace_icon,
            app_name="Workspaces",
            action="workspaces",
            slot=len(self.cfg.lane_slots()),
        )

    def _fan_dirty(self, index: Optional[int]) -> None:
        """Invalidate what the fan feeds into.

        The label band names the window the fan is pointing at, and that band is
        baked into the per-slice frame, so a fan step has to drop both rather
        than only the composited copy.
        """
        self._fan_frames.clear()
        layers = self._layers
        if layers is not None and index is not None:
            layers.label.pop(index, None)
            layers.frames.pop(index, None)
        self._dirty = True

    def _fan_geometry(self, ss: int = 1) -> Optional[WheelLayout]:
        if self._expanded is None or not self._fan_apps:
            return None
        ring = self._ring_for(*self._counts(), ss)
        slice_geom = ring.slice_for(self._expanded)
        if slice_geom is None:
            return None
        span = (slice_geom.start_cw - slice_geom.end_cw) % (2 * math.pi)
        if self._fan_kind != "windows":
            wide = WORKSPACE_DEGREES if self._fan_kind == "workspaces" else ACTION_DEGREES
            return build_fan(
                len(self._fan_apps),
                ring.cx,
                ring.cy,
                self.outer_r * ss * FAN_OUTER,
                self.outer_r * ss * FAN_INNER,
                slice_geom.mid,
                0.0,  # the entries' own size, however wide the slice is
                min_deg=wide,
                max_deg=WIDE_FAN_DEGREES,
            )
        return build_fan(
            len(self._fan_apps),
            ring.cx,
            ring.cy,
            self.outer_r * ss * FAN_OUTER,
            self.outer_r * ss * FAN_INNER,
            slice_geom.mid,
            span,
            min_deg=self.cfg.subring_min_degrees,
        )

    def fan_step(self, delta: int) -> None:
        """Move within the fan, opening it on the selection if it is closed.

        Opening still consumes the step, so one `` ` `` lands on the next window
        rather than merely revealing the one already in front.
        """
        if self._expanded is None and not self._enter_fan(self._selected):
            return
        count = len(self._fan_apps)
        if count < 1:
            return
        if self._fan_selected < 0:
            self._fan_selected = 0 if delta > 0 else count - 1
        else:
            self._fan_selected = (self._fan_selected + delta) % count
        self._release_mouse()
        self._fan_dirty(self._expanded)
        target = self._fan_apps[self._fan_selected]
        if target.hwnd:
            self._request_preview(target.hwnd, urgent=True)

    def _should_group(self) -> bool:
        return bool(self.cfg.group_by_app) and not self._query

    def _present_apps(self, source: list[AppWindow] | None = None) -> list[AppWindow]:
        """The flat slice list, MRU first then the lane, recording the split.

        Searching drops the lane: a query is asking for a specific window, and a
        reserved arc for something that did not match would only be in the way.
        """
        apps = list(self._all_apps if source is None else source)
        if self._query:
            self._lane_count = 0
            return apps
        lane, mru = present_windows(
            apps,
            group_by_app=self._should_group(),
            slots=self.cfg.lane_slots(),
        )
        if self.cfg.workspaces and self.workspace_entries is not None:
            lane = [*lane, self._workspaces_slice()]
        self._lane_count = len(lane)
        return mru + lane

    def _refresh_visible(self, *, keep_hwnd: int = 0) -> bool:
        """Rebuild the shown list. False if nothing is left (caller should cancel)."""
        presented = self._present_apps()
        if not presented:
            self._apps = []
            return False
        self._apps = presented
        index = 0
        if keep_hwnd:
            index = next((i for i, app in enumerate(presented) if app.hwnd == keep_hwnd), 0)
            if index == 0 and presented[0].hwnd != keep_hwnd:
                index = next(
                    (i for i, app in enumerate(presented) if keep_hwnd in app.peer_hwnds),
                    min(self._selected, len(presented) - 1),
                )
        else:
            index = min(self._selected, len(presented) - 1)
        self._selected = index
        self._release_mouse()
        self._sel_from = -1
        self._dirty = True
        self._rebuild_layers()
        if self.selected_app():
            self._request_preview(self.selected_app().hwnd, urgent=True)
        return True

    def drop_exe(self, exe_name: str) -> bool:
        """Remove every window of an executable from the wheel. False = close it."""
        name = exe_name.lower()
        keep = [app for app in self._all_apps if app.exe_name.lower() != name]
        self._all_apps = keep
        if not keep:
            if self._on_cancel:
                self._on_cancel()
            return False
        hwnd = self.selected_app().hwnd if self.selected_app() else 0
        if not self._refresh_visible(keep_hwnd=hwnd):
            if self._on_cancel:
                self._on_cancel()
            return False
        return True

    def cycle_same_app(self, delta: int) -> None:
        """Step through the windows of the aimed application.

        This used to be two behaviours wearing one name: move the selection when
        an app's windows happened to be on the ring, otherwise rotate which peer
        was the group's face and rebuild. The fan is where an app's windows live
        now, so both collapse into stepping outward into it — the same thing the
        pointer does by overshooting.
        """
        if not self._apps:
            return
        if self._expanded is None and not self._fan_entries(self._selected):
            # Nothing to fan. Fall back to the next slice of the same app, which
            # is only reachable at all when grouping is off.
            current = self.selected_slice()
            if current is None:
                return
            key = group_key(current)
            visible = [i for i, app in enumerate(self._apps) if group_key(app) == key]
            if len(visible) >= 2:
                position = visible.index(self._selected) if self._selected in visible else 0
                self.select(visible[(position + delta) % len(visible)])
            return
        self.fan_step(delta)

    # -- search ------------------------------------------------------------

    def type_query(self, char: str) -> None:
        self._set_query(self._query + char)

    def backspace_query(self) -> None:
        if self._query:
            self._set_query(self._query[:-1])

    def clear_query(self) -> None:
        if self._query:
            self._set_query("")

    def _set_query(self, text: str) -> None:
        self._query = text
        keep_hwnd = self.selected_app().hwnd if self.selected_app() else 0
        self._collapse_fan()  # typing is a different question from "which window"
        source = list(self._all_apps)

        matches: list[AppWindow] = []
        best: list[AppWindow] = []
        if text:
            ranked = [
                (tier, a)
                for a in source
                if (tier := a.query_tier(text, title_privacy=self.cfg.title_privacy))
                is not None
            ]
            ranked.sort(key=lambda item: item[0])  # stable: recent first within a tier
            matches = [a for _tier, a in ranked]
            best = [a for tier, a in ranked if tier == ranked[0][0]]
            if self.cfg.workspaces and self.workspace_entries is not None:
                matches += [
                    a
                    for a in self.workspace_entries(self._all_apps)
                    if a.action == "workspace" and a.matches_query(text)
                ]
            if not matches and self.find_apps is not None and len(text.strip()) >= 2:
                matches = self.find_apps(text)

        self._query_matched = bool(matches) or not text
        self._release_mouse()
        if matches:
            self._apps = matches
            self._lane_count = 0  # or the last matches would be drawn as pins
            # Stay on the current window while it is as good a match as any.
            self._selected = next(
                (i for i, a in enumerate(best) if a.hwnd == keep_hwnd), 0
            )
        elif not text:
            self._apps = self._present_apps()
            if self._apps:
                index = next(
                    (i for i, a in enumerate(self._apps) if a.hwnd == keep_hwnd), 0
                )
                if index == 0 and self._apps[0].hwnd != keep_hwnd:
                    index = next(
                        (i for i, a in enumerate(self._apps) if keep_hwnd in a.peer_hwnds),
                        0,
                    )
                self._selected = min(index, len(self._apps) - 1)
        # No match: keep showing the previous set and flag the query instead of
        # blanking the wheel under the user's fingers.

        self._sel_from = -1
        self._dirty = True
        self._rebuild_layers()
        if self.selected_app():
            self._request_preview(self.selected_app().hwnd, urgent=True)

    # -- window actions ----------------------------------------------------

    def request_close_selected(self) -> int:
        """Drop the selected window from the wheel and return its hwnd."""
        app = self.selected_app()
        if app is None or not app.hwnd:
            return 0  # a dead slot or "new window" has no window to act on
        hwnd = app.hwnd
        self._collapse_fan()
        key = group_key(app)
        self._all_apps = [a for a in self._all_apps if a.hwnd != hwnd]
        self._drop_thumb(hwnd)
        if not self._all_apps:
            if self._on_cancel:
                self._on_cancel()
            return hwnd
        if self._query:
            remaining = [a for a in self._apps if a.hwnd != hwnd]
            if not remaining:
                if self._on_cancel:
                    self._on_cancel()
                return hwnd
            self._apps = remaining
            self._selected = min(self._selected, len(remaining) - 1)
            self._release_mouse()
            self._sel_from = -1
            self._dirty = True
            self._rebuild_layers()
            return hwnd
        keep = 0
        peer = next((a for a in self._all_apps if group_key(a) == key), None)
        if peer is not None:
            keep = peer.hwnd
        if not self._refresh_visible(keep_hwnd=keep):
            if self._on_cancel:
                self._on_cancel()
        return hwnd

    # -- previews ----------------------------------------------------------

    def _start_previews(self) -> None:
        if not self._card_on:
            return
        self._prune_thumbs()
        self._worker.new_generation()
        app = self.selected_app()
        if app is not None:
            self._request_preview(app.hwnd, urgent=True)
        if not self.cfg.prefetch_previews:
            return
        for other in self._apps:
            if app is not None and other.hwnd == app.hwnd:
                continue
            if other.minimized or self._thumb_fresh(other.hwnd):
                continue  # restoring a minimised window off-screen is too invasive
            self._worker.request(other.hwnd, urgent=False, allow_minimized=False)

    def _thumb_fresh(self, hwnd: int) -> bool:
        seen = self._thumb_at.get(hwnd)
        return seen is not None and (time.perf_counter() - seen) < self.cfg.thumb_ttl

    def _request_preview(self, hwnd: int, *, urgent: bool) -> None:
        """Ask for a capture; a stale thumb still shows instantly meanwhile."""
        if not self.cfg.preview_enabled or not self._card_on or not hwnd:
            return
        if self._thumb_fresh(hwnd):
            return
        self._worker.request(hwnd, urgent=urgent, allow_minimized=self.cfg.capture_minimized)

    def _prune_thumbs(self) -> None:
        live = {app.hwnd for app in self._all_apps}
        for hwnd in [h for h in self._thumbs if h not in live]:
            self._drop_thumb(hwnd)

    def _drop_thumb(self, hwnd: int) -> None:
        self._thumbs.pop(hwnd, None)
        self._thumb_at.pop(hwnd, None)
        self._thumb_stamp.pop(hwnd, None)

    def _on_capture(self, gen: int, hwnd: int, img: Image.Image) -> None:
        with self._pending_lock:
            self._pending.append((gen, hwnd, img))

    def _drain_captures(self) -> None:
        with self._pending_lock:
            if not self._pending:
                return
            items = self._pending
            self._pending = []
        current = self._worker.generation
        now = time.perf_counter()
        app = self.selected_app()
        for gen, hwnd, img in items:
            if gen != current:
                continue
            self._thumb_seq += 1
            self._thumbs[hwnd] = img
            self._thumb_stamp[hwnd] = self._thumb_seq
            self._thumb_at[hwnd] = now
            if app is not None and app.hwnd == hwnd:
                self._dirty = True

    # -- mouse -------------------------------------------------------------
    #
    # Aiming is relative to where the cursor was when it last became the
    # authority, not to the middle of the screen. The wheel is a direction
    # picker, so what matters is which way you flicked — and measuring from
    # the cursor's own position means a flick works identically with the
    # pointer parked in a corner, where measuring from the wheel's centre
    # would have pre-selected whichever slice the corner happened to lie in.

    def _release_mouse(self) -> None:
        """Hand control back to the keyboard until the cursor moves again.

        Re-anchoring on the cursor is what stops the two fighting: a discrete
        pick stands until a deliberate flick, rather than being undone by the
        next frame re-reading a pointer that never moved.
        """
        self._mouse_anchor = None
        self._last_cursor = None
        self._set_aim_angle(None)
        self._set_origin(self._origin_at, live=False)
        self._aim_live = False

    def _poll_cursor(self) -> None:
        """Read the cursor once a frame.

        Polling rather than WM_MOUSEMOVE because the canvas window is only a
        few hundred pixels wide and aiming has to work off it.
        """
        point = w.POINT()
        w.user32.GetCursorPos(ctypes.byref(point))
        self._cursor_at((int(point.x), int(point.y)))

    def _cursor_at(self, pos: tuple[int, int]) -> None:
        if pos == self._last_cursor:
            return  # standing still is not an input
        self._last_cursor = pos
        self._aim_still_since = time.perf_counter()
        self._aim_from(pos)

    def _aim_from(self, pos: tuple[int, int]) -> None:
        if not self._visible or not self._layers:
            return
        if self._mouse_anchor is None:
            self._mouse_anchor = pos  # first sighting since the keyboard spoke
            self._set_origin(pos, live=True)
            return

        dx = pos[0] - self._mouse_anchor[0]
        dy = pos[1] - self._mouse_anchor[1]
        if abs(dx) < self._mouse_slop and abs(dy) < self._mouse_slop:
            return  # hand tremor, or a desk knock

        layout = self._layers.layout
        ox, oy = self._wheel_origin
        canvas = (pos[0] - ox, pos[1] - oy)
        self._aim_literal = self._point_on_wheel(*canvas)
        if self._aim_literal:
            # Actually on the ring: point at a slice and get that slice.
            vx, vy = canvas[0] - layout.cx, canvas[1] - layout.cy
        else:
            # Anywhere else, only the direction of the flick matters.
            vx, vy = dx, dy
        aim_x, aim_y = layout.cx + vx, layout.cy + vy
        reach = self._aim_reach = math.hypot(vx, vy)

        hit = self._aim_radial(layout, aim_x, aim_y, reach)

        self._aim_live = hit is not None
        # `aim` returns None inside the hub dead zone, which is exactly when
        # there is no direction worth drawing.
        self._set_aim_angle(None if hit is None else math.atan2(-vy, vx))

        if hit is not None and hit != self._selected:
            self.select(hit, from_mouse=True)

    def _aim_radial(
        self, layout: RingLayout, x: float, y: float, reach: float
    ) -> Optional[int]:
        """Resolve a pointer direction against the ring, then against the fan.

        Radial distance was previously measured and thrown away — `aim` used it
        only to reject the hub dead zone. Spending it on depth is what the
        sub-ring is; the cost is that the boundary needs memory, because a single
        threshold chatters as soon as the cursor rests near it.
        """
        enter = layout.outer_r * self.cfg.subring_enter
        exit_at = layout.outer_r * self.cfg.subring_exit

        if self._fan_pinned:
            self._aim_wide_fan(layout, x, y, reach)
            return self._expanded

        press = self._press
        if press is not None and press.dragging:
            # A fan holds on to the pointer, and a drag has to reach the others.
            fan = self._fan_geometry() if press.in_fan and reach >= exit_at else None
            if self._expanded != press.index or fan is None or fan.aim(x, y, min_r=0.0) is None:
                hit = layout.aim(x, y)
                if hit != press.index or not press.in_fan:
                    self._collapse_fan()
                    return hit

        if self.fan_kind in ("actions", "workspaces"):
            self._aim_wide_fan(layout, x, y, reach)
            hit = layout.aim(x, y)
            inside = reach < exit_at
            # Reached by pushing, so swinging on to another app has to work.
            if not inside and (self._fan_selected >= 0 or self._fan_from is not None):
                return self._expanded
            if inside or hit != self._expanded:
                self._collapse_fan()
            else:
                return self._expanded

        if not self.cfg.subring and not self.cfg.workspaces:
            return layout.aim(x, y)

        if self._expanded is not None:
            if reach < exit_at:
                self._collapse_fan()
            else:
                # Latched: out here the angle is choosing a window, so it must
                # not also be re-choosing which app is expanded.
                fan = self._fan_geometry()
                picked = fan.aim(x, y, min_r=0.0) if fan is not None else None
                if picked is not None and picked != self._fan_selected:
                    self._fan_selected = picked
                    self._fan_dirty(self._expanded)
                    target = self._fan_apps[picked]
                    if target.hwnd:
                        self._request_preview(target.hwnd, urgent=True)
                return self._expanded

        hit = layout.aim(x, y)
        if hit is not None and reach >= enter:
            # Move the selection first: `select` collapses any open fan, so
            # expanding before selecting would immediately undo itself.
            if hit != self._selected:
                self.select(hit, from_mouse=True)
            if (self.cfg.subring or self._apps[hit].action) and self._enter_fan(hit):
                if self._fan_kind == "workspaces":
                    self._aim_wide_fan(layout, x, y, reach)
        return hit

    # -- origin marker -----------------------------------------------------

    def _origin_plate(self, live: bool) -> Image.Image:
        """A ring marking the pivot, hollow so it never hides what's under it."""
        key = (self._metrics_signature(), self._theme_rev, live)
        cached = self._origin_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        size = self._origin_size
        img = Image.new("RGBA", (size * ss, size * ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        mid = size * ss / 2
        radius = mid - 3 * self.s * ss
        ring = max(1.5, 2.0 * self.s) * ss
        theme = self.theme
        strength = 1.0 if live else 0.45

        # Dark ring just outside the bright one: the marker lands on unknown
        # wallpaper, and one colour alone disappears against half of it.
        draw.ellipse(
            (mid - radius, mid - radius, mid + radius, mid + radius),
            outline=alpha(theme.shadow, int(150 * strength)),
            width=int(ring + 2 * self.s * ss),
        )
        draw.ellipse(
            (mid - radius, mid - radius, mid + radius, mid + radius),
            outline=alpha(theme.accent, int(240 * strength)),
            width=int(ring),
        )
        dot = max(1.0, 1.6 * self.s) * ss
        draw.ellipse(
            (mid - dot, mid - dot, mid + dot, mid + dot),
            fill=alpha(theme.accent, int(230 * strength)),
        )

        plate = img.resize((size, size), Image.Resampling.LANCZOS)
        _trim(self._origin_cache, 8)
        self._origin_cache[key] = plate
        return plate

    def _set_origin(self, at: Optional[tuple[int, int]], live: bool) -> None:
        self._origin_at = at
        self._origin_live = live
        if self._visible:
            self._present_origin()

    def _present_origin(self) -> None:
        """Move the marker window to the pivot, or hide it if there is nothing to mark."""
        if not self._origin_hwnd:
            return
        at = self._origin_at if self.cfg.aim_origin else None
        wanted = (at, self._origin_live, self._metrics_signature(), self._theme_rev)
        if wanted == self._origin_shown:
            return
        self._origin_shown = wanted

        if at is None:
            w.user32.SetWindowPos(
                self._origin_hwnd,
                w.HWND_TOPMOST,
                0,
                0,
                0,
                0,
                w.SWP_HIDEWINDOW | w.SWP_NOMOVE | w.SWP_NOSIZE | w.SWP_NOACTIVATE,
            )
            return

        size = self._origin_size
        if not self._origin.ensure(size, size):
            return
        self._origin.paint(
            self._origin_plate(self._origin_live), at[0] - size // 2, at[1] - size // 2
        )
        w.user32.SetWindowPos(
            self._origin_hwnd,
            w.HWND_TOPMOST,
            0,
            0,
            0,
            0,
            w.SWP_SHOWWINDOW | w.SWP_NOMOVE | w.SWP_NOSIZE | w.SWP_NOACTIVATE,
        )

    def _set_aim_angle(self, angle: Optional[float]) -> None:
        """Quantised so a pixel of jitter does not repaint the wheel."""
        if angle is not None and not self.cfg.aim_needle:
            angle = None  # switched off: aiming still works, it just isn't drawn
        if angle is not None:
            angle = round(angle / AIM_STEP) * AIM_STEP
        if angle != self._aim_angle:
            self._aim_angle = angle
            self._dirty = True

    # -- frame loop --------------------------------------------------------

    def pump_idle(self) -> None:
        if not self._visible:
            return
        self._drain_captures()
        now = time.perf_counter()
        self._poll_cursor()
        self._follow_drag()
        self._maybe_dwell(now)
        if self._orbit.active:
            self._update_plan()
            self._orbit.sync(self._orbit_items())
            self._orbit.tick(now, self._selected)
        self._pump_sound(now)
        if now - self._last_frame < self._min_dt:
            return
        if self._dirty or self._animating():
            self._render(now)

    # -- carry -------------------------------------------------------------

    def _carried_over(self) -> bool:
        if not self._visible or not self.cfg.carry:
            return False
        if not self._carrying:
            self._carrying = True
            self._label_changed()
        return True

    def _carry_dropped(self) -> None:
        """Let go over the wheel itself: at least go to where it was aimed."""
        if self._visible and self.cfg.carry and self._on_commit:
            self._on_commit()

    def _maybe_deliver(self, now: float) -> None:
        """Resting on a window brings it forward, still carrying."""
        app = self.selected_app()
        if not self._aim_live or app is None or not app.hwnd or app.action:
            return
        if now - self._aim_still_since >= CARRY_DWELL and self._on_commit:
            self._on_commit()

    def _label_changed(self) -> None:
        if self._layers is not None:
            self._layers.label.clear()
            self._layers.frames.clear()
            self._fan_frames.clear()
            self._dirty = True

    # -- fuse --------------------------------------------------------------

    @property
    def fused(self) -> Optional[AppWindow]:
        """The pair letting go would put side by side."""
        return self._fused

    def _pressed(self, hwnd: int) -> None:
        app = self.selected_app()
        if app is None or not app.hwnd or app.action or self.fuse_for is None:
            return
        if self.fan_kind not in ("", "windows"):
            return
        point = w.POINT()
        w.user32.GetCursorPos(ctypes.byref(point))
        self._press = Press(
            app, self._selected, (int(point.x), int(point.y)), time.perf_counter(),
            in_fan=self._expanded is not None,
        )  # fmt: skip
        w.user32.SetCapture(hwnd)  # or letting go over another screen is missed

    def _follow_drag(self) -> None:
        press, at = self._press, self._last_cursor
        if press is None or at is None:
            return
        if not press.dragging:
            # Clicks are often made while still moving, and are not drags.
            moved = math.dist(press.at, at)
            if moved < 26 * self.s or time.perf_counter() - press.when < 0.12:
                return
            press.dragging = True
            self._show_held(press.app)
        half = self._held.size[0] // 2
        self._held.present(at[0] - half, at[1] - half)
        over = self.selected_app()
        target = over.hwnd if over is not None and not over.action else 0
        if target == press.onto:
            return
        press.onto = target
        self._fused = None
        if target and target != press.app.hwnd:
            # Each keeps the side it is on: dragged to the right, it came from the left.
            pair = (press.app, over) if at[0] >= press.at[0] else (over, press.app)
            self._fused = self.fuse_for(*pair)
        self._fan_dirty(self._selected)

    def _show_held(self, app: AppWindow) -> None:
        size = max(24, int(46 * self.s))
        icon = self._icon_at(app, size)
        if icon is None or not self._held_hwnd or not self._held.ensure(size, size):
            return
        self._held.write(icon)
        flags = w.SWP_SHOWWINDOW | w.SWP_NOACTIVATE | w.SWP_NOMOVE | w.SWP_NOSIZE
        w.user32.SetWindowPos(self._held_hwnd, w.HWND_TOPMOST, 0, 0, 0, 0, flags)

    def _lifted(self) -> bool:
        """The button came up. True if that ended a drag rather than a click."""
        press = self._press
        fused = self._fused
        if press is not None and press.dragging and fused is None:
            self.cancel_drag()
            return True  # let go over nothing it could join: stay open
        if fused is None:
            self.cancel_drag()
            return False
        if self._on_commit:
            self._on_commit()
        return True

    def cancel_drag(self) -> bool:
        press, self._press, self._fused = self._press, None, None
        if press is None:
            return False
        w.user32.ReleaseCapture()
        if press.dragging:
            flags = w.SWP_HIDEWINDOW | w.SWP_NOMOVE | w.SWP_NOSIZE | w.SWP_NOACTIVATE
            w.user32.SetWindowPos(self._held_hwnd, w.HWND_TOPMOST, 0, 0, 0, 0, flags)
            self._fan_dirty(self._selected)
        return press.dragging

    # -- living sound ------------------------------------------------------

    def _pump_sound(self, now: float) -> None:
        """Bars round the rim of whatever is playing, a few dozen times a second."""
        if not self.cfg.living_sound or not self._sound_hwnd or not self._layers:
            return
        if now - self._sound_at < 1 / 32 or now - self._shown_at < self.cfg.appear_duration:
            return
        self._sound_at = now
        heard = self.listener.heard
        if heard != self._sound_heard:
            self._sound_heard = heard
            self._label_changed()  # the hint offers the volume now
        levels = self.listener.levels if self._expanded is None else {}
        playing = {e for e, history in levels.items() if max(history, default=0.0) > 0.004}
        if not playing and not self._sound_boxes:
            return
        first = not self._sound_boxes
        if not self._sound.ensure(self.canvas_w, self.canvas_h):
            return
        if first:
            self._sound.view[...] = 0  # whatever the last wheel left behind
        clear_boxes(self._sound.view, self._sound_boxes)
        changed, self._sound_boxes = self._sound_boxes, []
        layout = self._layers.layout
        for index, app in enumerate(self._apps):
            geom = layout.slice_for(index)
            exe = app.exe_name.lower()
            if exe in playing and geom is not None and not app.is_dead:
                box = draw_bars(
                    self._sound.view, geom, (layout.cx, layout.cy), self.outer_r, self.s,
                    levels[exe], alpha(self.theme.accent, 235),
                )  # fmt: skip
                if box is not None:
                    self._sound_boxes.append(box)
        changed = changed + self._sound_boxes
        if first or not changed:
            self._sound.present(*self._wheel_origin)
        else:
            self._sound.present_box(
                *self._wheel_origin,
                (
                    min(b[0] for b in changed), min(b[1] for b in changed),
                    max(b[2] for b in changed), max(b[3] for b in changed),
                ),
            )  # fmt: skip
        if first and self._sound_boxes:  # just under the wheel
            flags = w.SWP_SHOWWINDOW | w.SWP_NOACTIVATE | w.SWP_NOMOVE | w.SWP_NOSIZE
            w.user32.SetWindowPos(self._sound_hwnd, self.hwnd, 0, 0, 0, 0, flags)

    def _scroll_sets_volume(self) -> bool:
        """Only for an app the pointer chose, or scrolling round would stop there."""
        app = self.selected_slice()
        return (
            self.cfg.living_sound
            and self._aim_live
            and app is not None
            and bool(app.hwnd)
            and self.fan_kind in ("", "windows")
            and app.exe_name.lower() in self.listener.heard
        )

    def _scrolled(self, delta: int) -> None:
        if not self._scroll_sets_volume():
            self.cycle(-1 if delta > 0 else 1)
            return
        exe = self._apps[self._selected].exe_name.lower()
        self._volume_shown = (exe, self.listener.nudge(exe, 1 if delta > 0 else -1))
        self._fan_dirty(self._selected)

    def alt_released_while_open(self) -> bool:
        """Deprecated safety valve — the app now uses hook.hold_released()."""
        if not self._visible or self._sticky:
            return False
        if time.perf_counter() - self._shown_at < 0.25:
            return False
        return False

    def _animating(self) -> bool:
        """Whether the last frame drawn was still part-way through something.

        Asked of that frame, not of the clock: after a stall the clock says the
        fade is over while the screen still shows the wheel nearly transparent.
        """
        now = self._last_frame
        if now - self._shown_at < self.cfg.appear_duration:
            return True
        if self._sel_from >= 0 and now - self._sel_t0 < self.cfg.transition_duration:
            return True
        if now - self._preview_t0 < PREVIEW_FADE:
            return True
        return False

    def _render(self, now: float, force: bool = False) -> None:
        if not self._layers:
            return
        self._last_frame = now
        self._dirty = False

        # The open animation is a rise plus a fade, and both are arguments to
        # UpdateLayeredWindow — no pixels are touched, so it stays smooth even
        # while the preview thread is busy.
        opacity = 1.0
        rise = 0
        appear = self.cfg.appear_duration
        if appear > 0:
            t = (now - self._shown_at) / appear
            if t < 1.0:
                eased = _ease_out_cubic(max(0.0, t))
                opacity = 0.15 + 0.85 * eased
                rise = int(round((1.0 - eased) * 14 * self.s))

        frame = self._compose(now)
        aim = self._aim_angle
        ox, oy = self._wheel_origin
        # Finished frames are cached, so the same picture is the same object.
        # Comparing which slice is selected instead missed the wheel's contents
        # changing under it, as they do on every letter typed.
        finished = frame
        settled = not force and self._sel_from < 0 and self._written_frame is finished

        if settled and self._written_aim == aim:
            # Nothing in the bitmap changed, so the DIB already holds this frame.
            self._wheel.present(ox, oy + rise, opacity)
        elif settled and self._patch_needle(frame, aim):
            # Only the needle moved: re-pack the band it lives in rather than
            # the whole canvas, which is most of the cost of a frame.
            self._wheel.present(ox, oy + rise, opacity)
            self._written_aim = aim
        else:
            if aim is not None:
                frame = frame.copy()
                self._draw_needle(frame, aim)
            self._wheel.paint(frame, ox, oy + rise, opacity=opacity)
            self._written_frame = finished if self._sel_from < 0 else None
            self._written_aim = aim

        if self._card_on and self.cfg.preview_enabled:
            self._render_preview(now, force=force)

    def _needle_span(self) -> tuple[float, float]:
        """Radii the aim needle occupies: hub edge out to just short of the icons."""
        icon_r = (self.inner_r + self.outer_r) * 0.52
        start = self.inner_r + 2 * self.s
        end = icon_r - self._icon_size(1) / 2 - 4 * self.s
        return start, max(start + 8 * self.s, end)

    def _needle_box(self) -> tuple[int, int, int, int]:
        """The square every needle position fits inside, whatever the angle.

        Angle-independent on purpose: writing the same box each time erases the
        old needle along with drawing the new one, so no history is needed.
        """
        reach = self._needle_span()[1] + 8 * self.s
        return (
            max(0, int(self.wheel_cx - reach)),
            max(0, int(self.wheel_cy - reach)),
            min(self.canvas_w, int(math.ceil(self.wheel_cx + reach))),
            min(self.canvas_h, int(math.ceil(self.wheel_cy + reach))),
        )

    def _patch_needle(self, frame: Image.Image, angle: Optional[float]) -> bool:
        """Update just the needle's band in the DIB, from a needle-free frame.

        Only valid when the DIB already holds this exact frame, which is what
        the caller checks: the patch is cut fresh from ``frame``, so whatever
        needle was there before is overwritten rather than blended with.

        False if the band would not fit, so the caller can fall back to a whole
        frame instead of leaving a stale needle behind.
        """
        box = self._needle_box()
        patch = frame.crop(box)
        if angle is not None:
            self._draw_needle(patch, angle, origin=(box[0], box[1]))
        return self._wheel.write_box(patch, box[0], box[1])

    def _draw_needle(
        self,
        img: Image.Image,
        angle: float,
        origin: tuple[int, int] = (0, 0),
    ) -> None:
        """Draw a needle from the hub showing where the cursor is aiming.

        Sits in the empty band between the hub and the icons, which is always
        there: icon size is capped by that same radial band, so it never
        collapses however many windows are listed.
        """
        draw = ImageDraw.Draw(img)
        cx, cy = self.wheel_cx - origin[0], self.wheel_cy - origin[1]
        # Screen coordinates, so the y component of the direction is negated.
        dx, dy = math.cos(angle), -math.sin(angle)
        px, py = -dy, dx  # perpendicular, for the taper

        start, end = self._needle_span()
        thin, wide = 1.7 * self.s, 4.6 * self.s

        def wedge(grow: float) -> list[tuple[float, float]]:
            near, far = thin + grow, wide + grow
            ax, ay = cx + dx * (start - grow), cy + dy * (start - grow)
            bx, by = cx + dx * (end + grow), cy + dy * (end + grow)
            return [
                (ax + px * near, ay + py * near),
                (bx + px * far, by + py * far),
                (bx - px * far, by - py * far),
                (ax - px * near, ay - py * near),
            ]

        theme = self.theme
        # A wider dark pass underneath keeps it legible whether it is over the
        # ring fill or the highlighted slice. Light themes need far less of it,
        # and too much just muddies the accent into a grey smear.
        draw.polygon(wedge(1.3 * self.s), fill=alpha(theme.shadow, 130 if theme.is_dark else 55))
        draw.polygon(wedge(0.0), fill=alpha(theme.accent, 242))

    def _compose(self, now: float) -> Image.Image:
        """The finished 1x wheel bitmap for this instant.

        Settled frames are cached whole, so holding a selection costs nothing
        at all: the same bitmap is handed back and never even re-uploaded.
        """
        duration = self.cfg.transition_duration
        if 0 <= self._sel_from < len(self._apps) and duration > 0:
            t = (now - self._sel_t0) / duration
            if t < 1.0:
                # A single pass over two finished frames. Compositing just the
                # layers that moved sounds cheaper, but it needs a copy of the
                # base plus five composites, which measures slightly slower
                # than letting Pillow blend the whole canvas in C.
                blended = Image.blend(
                    self._frame_for(self._sel_from),
                    self._frame_for(self._selected),
                    _ease_out_cubic(max(0.0, t)),
                )
                fan = self._fan_layer()
                if fan is not None:
                    blended.alpha_composite(fan.img, fan.pos)  # already a fresh image
                return blended

        self._sel_from = -1
        return self._with_fan(self._frame_for(self._selected))

    def _frame_key(self) -> tuple:
        """Everything the finished bitmap depends on besides animation time."""
        return (
            self._selected,
            self._expanded,
            self._fan_selected,
            len(self._fan_apps),
            self._fan_kind,
        )

    def _with_fan(self, frame: Image.Image) -> Image.Image:
        fan = self._fan_layer()
        if fan is None:
            return frame
        key = self._frame_key()
        under, cached = self._fan_frames.get(key, (None, None))
        if cached is not None and under is frame:
            return cached
        out = frame.copy()
        out.alpha_composite(fan.img, fan.pos)
        self._fan_frames[key] = (frame, out)
        _trim(self._fan_frames, 8)
        return out

    def _frame_for(self, index: int) -> Image.Image:
        layers = self._layers
        assert layers is not None
        cached = layers.frames.get(index)
        if cached is not None:
            return cached
        frame = layers.base.copy()
        highlight = layers.hl.get(index)
        if highlight is None:
            highlight = self._build_highlight(index)
            if highlight is not None:
                layers.hl[index] = highlight
        if highlight is not None:
            frame.alpha_composite(highlight.img, highlight.pos)
        if layers.marks is not None:
            frame.alpha_composite(layers.marks, (0, 0))
        for cache, build in ((layers.hub, self._build_hub), (layers.label, self._build_label)):
            layer = cache.get(index)
            if layer is None:
                layer = build(index)
                if layer is None:
                    continue
                cache[index] = layer
            frame.alpha_composite(layer.img, layer.pos)
        layers.frames[index] = frame
        _trim(layers.frames, 16)
        return frame

    def _fan_layer(self) -> Optional[Layer]:
        """The open fan, cached on what it contains rather than on the selection.

        The band itself changes only when a different app is expanded. Which
        entry is highlighted changes on every flick, so that part is drawn on
        top of the cached band instead of being baked into it.
        """
        if self._expanded is None or not self._fan_apps:
            return None
        app = self._apps[self._expanded] if self._expanded < len(self._apps) else None
        if app is None:
            return None

        key = (
            self._metrics_signature(),
            self._counts(),
            self._expanded,
            group_key(app),
            tuple((a.hwnd, a.action, a.title, str(a.value)) for a in self._fan_apps),
            min(self._fan_selected, len(self._fan_apps) - 1),
        )
        cached = self._fan_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        theme = self.theme
        fan = self._fan_geometry(ss)
        if fan is None or not fan.slices:
            return None

        inner, outer = fan.inner_r, fan.outer_r
        pad = 6 * ss
        x0 = max(0, int(fan.cx - outer - pad))
        y0 = max(0, int(fan.cy - outer - pad))
        x1 = min(self.canvas_w * ss, int(fan.cx + outer + pad) + 1)
        y1 = min(self.canvas_h * ss, int(fan.cy + outer + pad) + 1)
        x0, y0 = _floor_to(x0, ss), _floor_to(y0, ss)
        x1, y1 = _ceil_to(x1, ss), _ceil_to(y1, ss)
        if x1 <= x0 or y1 <= y0:
            return None

        sub = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
        draw = ImageDraw.Draw(sub, "RGBA")
        stroke = max(2, 2 * ss)
        chosen = min(self._fan_selected, len(fan.slices) - 1)

        for geom in fan.slices:
            entry = self._fan_apps[geom.index]
            current = geom.index == chosen
            points = pie_points(
                fan.cx - x0,
                fan.cy - y0,
                inner,
                outer,
                geom.start_cw,
                geom.end_cw,
                steps=64,
            )
            fill = theme.slice_hover if current else alpha(theme.ring_fill, 238)
            draw.polygon(points, fill=fill)
            draw.line(
                points + [points[0]],
                fill=alpha(theme.accent, 255) if current else theme.ring_edge,
                width=stroke if current else max(1, stroke // 2),
            )
            if entry.action == "workspace":
                self._draw_layout_map(sub, geom, x0, y0, inner, outer, ss, current, entry)
            elif entry.glyph:
                self._draw_glyph(draw, geom, x0, y0, inner, outer, ss, current, entry)
            elif entry.hwnd == 0:
                self._draw_plus(draw, geom, x0, y0, inner, outer, ss, current)
            else:
                self._draw_fan_number(draw, geom, x0, y0, inner, outer, ss, current, entry)

        layer = Layer(sub.reduce(ss), (x0 // ss, y0 // ss))
        self._fan_cache[key] = layer
        _trim(self._fan_cache, 24)
        return layer

    def _draw_fan_number(
        self,
        draw: ImageDraw.ImageDraw,
        geom,
        x0: int,
        y0: int,
        inner: float,
        outer: float,
        ss: int,
        current: bool,
        entry: AppWindow,
    ) -> None:
        """A numeral per fan entry.

        Every window of an app shares its icon, so an icon here would say nothing
        the slice has not already said. The position does distinguish them, and it
        is the same number the label counts off and the pips show, so the fan can
        be counted rather than read.
        """
        radius = (inner + outer) / 2
        px = self.wheel_cx * ss - x0 + math.cos(geom.mid) * radius
        py = self.wheel_cy * ss - y0 - math.sin(geom.mid) * radius
        colour = self.theme.text if current else self.theme.text_dim
        if entry.minimized:
            colour = alpha(colour, 150)
        font = _font(TITLE_FONTS, 15 * self.s * ss)
        _centered(draw, str(geom.index + 1), px, py - 9 * self.s * ss, font, colour)

    def _entry_centre(self, geom, x0, y0, inner, outer, ss) -> tuple[float, float]:
        radius = (inner + outer) / 2
        return (
            self.wheel_cx * ss - x0 + math.cos(geom.mid) * radius,
            self.wheel_cy * ss - y0 - math.sin(geom.mid) * radius,
        )

    def _draw_glyph(self, draw, geom, x0, y0, inner, outer, ss, current, entry) -> None:
        px, py = self._entry_centre(geom, x0, y0, inner, outer, ss)
        colour = self.theme.text if current else self.theme.text_dim
        if entry.action == "close" and current:
            colour = (255, 138, 128, 255) if self.theme.is_dark else (179, 38, 30, 255)
        font = _font(ICON_FONTS, 17 * self.s * ss)
        draw.text((px, py), entry.glyph, font=font, fill=colour, anchor="mm")

    def _draw_layout_map(self, sub, geom, x0, y0, inner, outer, ss, current, entry) -> None:
        """A tiny screen showing where this workspace puts its windows."""
        px, py = self._entry_centre(geom, x0, y0, inner, outer, ss)
        tall = int((outer - inner) * 0.72)
        wide = int(tall * 1.6)
        art = draw_map(self.theme, entry.value.spots, wide, tall, strong=current)
        sub.alpha_composite(art, (max(0, int(px - wide / 2)), max(0, int(py - tall / 2))))

    def _draw_plus(
        self,
        draw: ImageDraw.ImageDraw,
        geom,
        x0: int,
        y0: int,
        inner: float,
        outer: float,
        ss: int,
        current: bool,
    ) -> None:
        """A plus in the "new window" entry, so it is not read as a window."""
        radius = (inner + outer) / 2
        px = self.wheel_cx * ss - x0 + math.cos(geom.mid) * radius
        py = self.wheel_cy * ss - y0 - math.sin(geom.mid) * radius
        arm = 5 * self.s * ss
        width = max(2, int(round(1.8 * self.s)) * ss)
        colour = self.theme.text if current else self.theme.text_dim
        draw.line((px - arm, py, px + arm, py), fill=colour, width=width)
        draw.line((px, py - arm, px, py + arm), fill=colour, width=width)

    # -- layer construction ------------------------------------------------

    def _rebuild_layers(self) -> None:
        if not self._apps:
            self._layers = None
            return
        signature = (
            self._metrics_signature(),
            tuple(a.hwnd for a in self._apps),
            tuple(a.title for a in self._apps),
            tuple(a.slot for a in self._apps),
            tuple(a.group_count for a in self._apps),
            tuple(id(a.icon) if a.icon is not None else 0 for a in self._apps),
            self._lane_count,
            bool(self._query),
            self._query,
        )
        cached = self._layer_cache.get(signature)
        if cached is not None:
            self._layer_cache.move_to_end(signature)
            self._layers = cached
            return

        self._fan_frames.clear()  # they hold copies of the old base
        layers = WheelLayers(
            base=self._build_base(), layout=self._layout_1x(), marks=self._build_marks()
        )
        self._layers = layers
        self._layer_cache[signature] = layers
        while len(self._layer_cache) > 4:
            self._layer_cache.popitem(last=False)

    def _ring_for(self, mru_count: int, lane_count: int, ss: int = 1) -> RingLayout:
        return build_wheel(
            mru_count,
            lane_count,
            float(self.wheel_cx * ss),
            float(self.wheel_cy * ss),
            float(self.outer_r * ss),
            float(self.inner_r * ss),
            slot_deg=self.cfg.pin_slot_degrees,
            gap_deg=self.cfg.pin_gap_degrees,
        )

    def _icon_at(self, app: AppWindow, size: int) -> Optional[Image.Image]:
        if app.icon is None or size < 4:
            return None
        key = (id(app.icon), size)
        cached = self._icon_cache.get(key)
        if cached is None:
            cached = (app.icon, app.icon.resize((size, size), Image.Resampling.LANCZOS))
            self._icon_cache[key] = cached
            _trim(self._icon_cache, 256)
        return cached[1]

    def _icon_size(self, ss: int) -> int:
        """The largest icon that still leaves margin inside its slice.

        Two things bound it: the radial band between the hub and the rim, and
        the arc each slice gets at the icon ring. Deriving it beats the hand
        tuned table this replaced, which was fitted for crowded wheels and so
        left the common three-to-eight window case with needlessly tiny icons.
        Both radii are already DPI-scaled, so this is too.
        """
        count = max(1, len(self._apps))
        band = self.outer_r - self.inner_r
        arc = (2 * math.pi * (self.inner_r + self.outer_r) * 0.52) / count
        size = int(round(min(band, arc) * 0.55 * self.cfg.icon_scale)) // 2 * 2
        return max(8, size) * ss

    def _build_base(self) -> Image.Image:
        """Cached ring plate plus this window set's icons, all at 1x.

        Only the icons depend on *which* windows are listed, so the expensive
        supersampled geometry is rendered once per (metrics, count) and simply
        copied afterwards. Re-ordering the wheel then costs a memcpy.
        """
        mru_count, lane_count = self._counts()
        base = self._ring_plate(mru_count, lane_count).copy()
        layout = self._ring_for(mru_count, lane_count)
        icon_px = self._icon_size(1)
        for slice_geom in layout.slices:
            app = self._apps[slice_geom.index]
            icon = self._icon_variant(app, icon_px, idle=True)
            if icon is not None:
                base.alpha_composite(
                    icon,
                    (
                        int(slice_geom.icon_x - icon_px / 2),
                        int(slice_geom.icon_y - icon_px / 2),
                    ),
                )
        return base

    def _build_marks(self) -> Optional[Image.Image]:
        """Rim decoration for every slice: window pips, and dashed dead slots.

        Both say something the label can only say once the slice is already
        selected, which is too late to be useful — the point of a weapon wheel is
        that the whole thing is readable at a glance, before committing.

        Composited above the highlight rather than into the base, because the
        highlight wedge covers the rim, and the selected slice is exactly the one
        whose depth the user is deciding about.
        """
        marks: Optional[Image.Image] = None
        for slice_geom in self._ring_for(*self._counts()).slices:
            app = self._apps[slice_geom.index]
            if app.is_dead:
                plate = self._dead_rim(slice_geom.start_cw, slice_geom.end_cw)
            elif self.cfg.group_pips and app.group_count > 1:
                face = app.peer_hwnds.index(app.hwnd) if app.hwnd in app.peer_hwnds else 0
                plate = self._pips(
                    app.group_count, face, slice_geom.start_cw, slice_geom.end_cw
                )
            else:
                continue
            if plate is None:
                continue
            if marks is None:
                marks = Image.new("RGBA", (self.canvas_w, self.canvas_h), (0, 0, 0, 0))
            marks.alpha_composite(plate, (0, 0))
        return marks

    def _ring_plate(self, mru_count: int, lane_count: int = 0) -> Image.Image:
        """Shadow + ring + dividers: everything that only depends on the counts."""
        key = (self._metrics_signature(), mru_count, lane_count)
        cached = self._plate_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        theme = self.theme
        width, height = self.canvas_w * ss, self.canvas_h * ss
        cx, cy = self.wheel_cx * ss, self.wheel_cy * ss
        outer, inner = self.outer_r * ss, self.inner_r * ss
        stroke = max(2, 2 * ss)

        img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")

        ring = self._ring_for(mru_count, lane_count, ss)
        shade = theme.shadow
        steps = (26, 38, 54) if theme.is_dark else (12, 18, 26)
        for index, opacity in enumerate(steps):
            pad = (20 - index * 6) * ss
            colour = (shade[0], shade[1], shade[2], opacity)
            if not ring.bands:
                draw.ellipse(
                    (cx - outer - pad, cy - outer - pad, cx + outer + pad, cy + outer + pad),
                    fill=colour,
                )
                continue
            # Follow the bands rather than the whole circle. A disc of shadow
            # would show through the gaps as pale wedges, which reads as a
            # region of the wheel rather than as the absence of one.
            for start_cw, end_cw in ring.bands:
                draw.polygon(
                    pie_points(cx, cy, inner, outer + pad, start_cw, end_cw, steps=96),
                    fill=colour,
                )

        if not ring.bands:
            draw.ellipse(
                (cx - outer, cy - outer, cx + outer, cy + outer),
                fill=theme.ring_fill,
                outline=theme.ring_edge,
                width=stroke,
            )
        else:
            # The lane is separated from the MRU slices by empty arc rather than
            # by a drawn line: a line reads as decoration, a gap reads as two
            # regions. So the ring becomes one filled band per region.
            #
            # Bands run a little under `inner` so the hub disc, drawn over them
            # later at exactly `inner`, covers the antialiased inner edge
            # instead of leaving a hairline where the two meet.
            for start_cw, end_cw in ring.bands:
                points = pie_points(cx, cy, inner - stroke, outer, start_cw, end_cw, steps=96)
                draw.polygon(points, fill=theme.ring_fill)
                draw.line(points + [points[0]], fill=theme.ring_edge, width=stroke)

        if mru_count + lane_count > 1:
            for slice_geom in ring.slices:
                angle = slice_geom.start_cw
                draw.line(
                    (
                        cx + math.cos(angle) * inner,
                        cy - math.sin(angle) * inner,
                        cx + math.cos(angle) * outer,
                        cy - math.sin(angle) * outer,
                    ),
                    fill=theme.divider,
                    width=stroke,
                )

        # An exact 2x box reduce is the correct resolve for a supersampled
        # render, and skips the premultiply round-trip resize() does on RGBA.
        plate = img.reduce(ss)
        self._plate_cache[key] = plate
        while len(self._plate_cache) > 6:
            self._plate_cache.pop(next(iter(self._plate_cache)))
        return plate

    def _pips(
        self, count: int, face: int, start_cw: float, end_cw: float
    ) -> Optional[Image.Image]:
        """One dot per window just inside the rim, the current face filled.

        Count and position in one glance, which is what a weapon wheel does with
        ammo. It also stops the sub-ring being a surprise: you can see which
        slices have depth before overshooting one.

        Capped because past about seven the dots stop being countable and start
        being texture, and a crowded slice has no room for them anyway.
        """
        shown = min(count, 7)
        key = (self._metrics_signature(), shown, min(face, shown - 1), round(start_cw, 4), round(end_cw, 4))
        cached = self._pip_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        theme = self.theme
        cx, cy = self.wheel_cx * ss, self.wheel_cy * ss
        radius = self.outer_r * ss - 8 * self.s * ss
        dot = max(1.6, 2.2 * self.s) * ss
        span = (start_cw - end_cw) % (2 * math.pi)
        # Keep the row clear of the slice's own edges, so neighbouring slices'
        # pips never look like one run of dots.
        usable = span * 0.62
        step = usable / max(1, shown - 1) if shown > 1 else 0.0
        first = (start_cw - span / 2) + (usable / 2 if shown > 1 else 0.0)

        img = Image.new("RGBA", (self.canvas_w * ss, self.canvas_h * ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")
        for i in range(shown):
            angle = first - i * step
            px = cx + math.cos(angle) * radius
            py = cy - math.sin(angle) * radius
            current = i == min(face, shown - 1)
            fill = alpha(theme.accent, 255) if current else alpha(theme.text, 165)
            grow = dot * (1.3 if current else 1.0)
            draw.ellipse((px - grow, py - grow, px + grow, py + grow), fill=fill)

        plate = img.reduce(ss)
        self._pip_cache[key] = plate
        _trim(self._pip_cache, 64)
        return plate

    def _dead_rim(self, start_cw: float, end_cw: float) -> Optional[Image.Image]:
        """A dashed outer edge marking a slot whose app is not running.

        Worth more than it looks: mistaking "launch" for "switch" trades a 14ms
        switch for an unexpected multi-second cold start, so the two states have
        to be tellable apart without reading anything.
        """
        key = (self._metrics_signature(), "dead", round(start_cw, 4), round(end_cw, 4))
        cached = self._pip_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        theme = self.theme
        cx, cy = self.wheel_cx * ss, self.wheel_cy * ss
        radius = self.outer_r * ss - 3 * self.s * ss
        span = (start_cw - end_cw) % (2 * math.pi)
        width = max(2, int(round(2.0 * self.s)) * ss)

        img = Image.new("RGBA", (self.canvas_w * ss, self.canvas_h * ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img, "RGBA")
        dashes = max(3, int(span / math.radians(3.2)) | 1)
        for i in range(0, dashes, 2):
            a0 = start_cw - span * (i / dashes)
            a1 = start_cw - span * ((i + 1) / dashes)
            draw.line(
                (
                    cx + math.cos(a0) * radius,
                    cy - math.sin(a0) * radius,
                    cx + math.cos(a1) * radius,
                    cy - math.sin(a1) * radius,
                ),
                fill=alpha(theme.text_dim, 170),
                width=width,
            )

        plate = img.reduce(ss)
        self._pip_cache[key] = plate
        _trim(self._pip_cache, 64)
        return plate

    def _icon_variant(
        self, app: AppWindow, size: int, *, idle: bool
    ) -> Optional[Image.Image]:
        """Icon as drawn on the wheel: unselected icons sit back a little."""
        if app.icon is None or size < 4:
            return None
        key = (id(app.icon), size, idle, app.minimized, app.is_dead)
        cached = self._icon_variants.get(key)
        if cached is not None:
            return cached[1]
        icon = self._icon_at(app, size)
        if icon is None:
            return None
        if app.is_dead:
            # Desaturated rather than merely dimmed: a dim icon reads as
            # "minimised", which is a window that exists.
            icon = _desaturate(icon, 0.88 if idle else 0.6)
        if app.minimized:
            icon = _dim_image(icon, 0.55 if idle else 0.72)
        if idle:
            icon = _scale_alpha(icon, 0.82)
        self._icon_variants[key] = (app.icon, icon)
        _trim(self._icon_variants, 256)
        return icon

    def _layout_1x(self) -> RingLayout:
        return self._ring_for(*self._counts())

    def _highlight_icon_px(self, ss: int) -> int:
        return max(8, int(self._icon_size(ss) * 1.12) // 2 * 2)

    def _build_highlight(self, index: int) -> Optional[Layer]:
        """The cached wedge for this position, with this window's icon on top."""
        if not (0 <= index < len(self._apps)):
            return None
        wedge = self._wedge(index)
        if wedge is None:
            return None

        icon_px = self._highlight_icon_px(1)
        icon = self._icon_variant(self._apps[index], icon_px, idle=False)
        if icon is None:
            return wedge

        slice_geom = self._layout_1x().slice_for(index)
        if slice_geom is None:
            return wedge
        img = wedge.img.copy()
        img.alpha_composite(
            icon,
            (
                int(slice_geom.icon_x - wedge.pos[0] - icon_px / 2),
                int(slice_geom.icon_y - wedge.pos[1] - icon_px / 2),
            ),
        )
        return Layer(img, wedge.pos)

    def _wedge(self, index: int) -> Optional[Layer]:
        """Highlight geometry only — depends on the slice counts, not the apps."""
        mru_count, lane_count = self._counts()
        key = (self._metrics_signature(), mru_count, lane_count, index)
        cached = self._wedge_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        theme = self.theme
        layout = self._ring_for(mru_count, lane_count, ss)
        slice_geom = layout.slice_for(index)
        if slice_geom is None:
            return None
        outer, inner = self.outer_r * ss, self.inner_r * ss

        points = pie_points(
            layout.cx, layout.cy, inner, outer, slice_geom.start_cw, slice_geom.end_cw, steps=72
        )  # cx/cy come from the layout so the supersampled scale is already applied
        icon_px = self._icon_size(ss)
        icon_px = int(icon_px * 1.12) // 2 * 2

        xs = [p[0] for p in points] + [slice_geom.icon_x - icon_px, slice_geom.icon_x + icon_px]
        ys = [p[1] for p in points] + [slice_geom.icon_y - icon_px, slice_geom.icon_y + icon_px]
        pad = 5 * ss
        x0 = _floor_to(max(0, int(min(xs) - pad)), ss)
        y0 = _floor_to(max(0, int(min(ys) - pad)), ss)
        x1 = _ceil_to(min(self.canvas_w * ss, int(max(xs) + pad) + 1), ss)
        y1 = _ceil_to(min(self.canvas_h * ss, int(max(ys) + pad) + 1), ss)
        if x1 <= x0 or y1 <= y0:
            return None

        sub = Image.new("RGBA", (x1 - x0, y1 - y0), (0, 0, 0, 0))
        draw = ImageDraw.Draw(sub, "RGBA")
        shifted = [(px - x0, py - y0) for px, py in points]
        draw.polygon(shifted, fill=theme.slice_hover)

        edge = pie_points(
            layout.cx - x0,
            layout.cy - y0,
            inner + ss,
            outer - ss,
            slice_geom.start_cw,
            slice_geom.end_cw,
            steps=80,
        )
        # Widest-and-faintest first: three passes fake a glow far more cheaply
        # than blurring the layer would.
        closed = edge + [edge[0]]
        for stroke, opacity in ((7, 50), (5, 105), (3, 255)):
            draw.line(
                closed, fill=alpha(theme.accent, opacity), width=max(2, int(stroke * ss / 2))
            )

        layer = Layer(sub.reduce(ss), (x0 // ss, y0 // ss))
        self._wedge_cache[key] = layer
        _trim(self._wedge_cache, 96)
        return layer

    def _build_hub(self, index: int) -> Optional[Layer]:
        key = (self._metrics_signature(), len(self._apps), index)
        cached = self._hub_cache.get(key)
        if cached is not None:
            return cached

        ss = RENDER_SCALE
        theme = self.theme
        inner = self.inner_r * ss
        pad = 3 * ss
        size = int(inner * 2 + pad * 2)
        size = _ceil_to(size, ss)

        sub = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(sub, "RGBA")
        centre = size / 2
        draw.ellipse(
            (centre - inner, centre - inner, centre + inner, centre + inner),
            fill=theme.hub_fill,
            outline=theme.hub_edge,
            width=max(2, 2 * ss),
        )

        if self.cfg.show_counter and self._apps:
            font = _font(TITLE_FONTS, 17 * self.s * ss)
            small_font = _font(BODY_FONTS, 11 * self.s * ss)
            _centered(
                draw,
                str(index + 1),
                centre,
                centre - 7 * self.s * ss,
                font,
                theme.text,
            )
            _centered(
                draw,
                f"of {len(self._apps)}",
                centre,
                centre + 11 * self.s * ss,
                small_font,
                theme.text_dim,
            )

        x0 = int(self.wheel_cx - size / (2 * ss))
        y0 = int(self.wheel_cy - size / (2 * ss))
        layer = Layer(sub.reduce(ss), (x0, y0))
        self._hub_cache[key] = layer
        _trim(self._hub_cache, 96)
        return layer

    def _hint_for(self, app: AppWindow, fan_entry: Optional[AppWindow]) -> str:
        """The bottom line: whichever affordance this slice actually has."""
        from .hotkey import alt_backtick, parse_hotkey, trigger_label

        if self._carrying:
            return "rest on a window to bring it forward, then drop"
        if self._press is not None and self._press.dragging:
            if self._fused is not None:
                return "let go to put them side by side"
            return "drop it on another window to put them side by side"
        hotkey = parse_hotkey(self.cfg.open_hotkey).label()
        step = trigger_label(
            parse_hotkey(self.cfg.same_app_hotkey, fallback=alt_backtick())
        )
        if self.fan_kind == "actions" and self._selected == self._expanded:
            if fan_entry is not None and fan_entry.action:
                return "let go to do it · pull back for none · Esc back"
            return "point at an action · 1-9 · Esc back"
        if app.action or (fan_entry is not None and fan_entry.action):
            if fan_entry is None and app.action == "workspaces":
                return f"{hotkey} · reach further out to choose · Esc cancel"
            return f"{hotkey} · let go to bring it back · Esc cancel"
        if app.hwnd and app.exe_name.lower() in self._sound_heard:
            return "scroll for its volume · right-click for actions"
        if fan_entry is not None:
            if fan_entry.hwnd == 0:
                return f"{hotkey} · launches a new window · Esc cancel"
            if self.cfg.action_ring and self.actions_for is not None:
                return "right-click for actions · pull back for apps"
            return f"{hotkey} · {step} next window · pull back for apps"
        if app.is_dead:
            return f"{hotkey} · not running, will launch · Esc cancel"
        if app.group_count > 1 and self.cfg.subring:
            return f"{hotkey} · reach further out for windows · Esc cancel"
        if app.group_count > 1:
            return f"{hotkey} · {step} next window · Esc cancel"
        if self.cfg.action_ring and self.actions_for is not None:
            return f"{hotkey} · type to search · right-click for actions"
        return f"{hotkey} · type to search · Esc cancel"

    def _slice_title(self, app: AppWindow) -> str:
        """What the label calls this slice.

        A grouped slice is named after the *application*, not after whichever of
        its windows happens to be most recent. The old behaviour gave a grouped
        app a different label on every open, which fought the muscle memory the
        wheel is built on: stable identity beats freshness, and the fan owns
        window titles now.
        """
        if app.group_count > 1:
            return (app.app_name or app.exe_name or app.display_name).strip()
        return app.label(title_privacy=self.cfg.title_privacy)

    def _build_label(self, index: int) -> Optional[Layer]:
        if not (0 <= index < len(self._apps)):
            return None
        app = self._apps[index]
        # Deliberately not keyed by position: the label says nothing about where
        # the slice sits, so re-ordering the wheel reuses every label.
        title = self._slice_title(app)
        fan_entry = None
        if self._expanded == index and self._fan_apps and self._fan_selected >= 0:
            fan_entry = self._fan_apps[min(self._fan_selected, len(self._fan_apps) - 1)]
        exe = app.exe_name.lower()
        volume = self._volume_shown
        key = (
            self._metrics_signature(),
            title,
            volume if volume is not None and volume[0] == exe else None,
            self._fused.title if self._fused is not None else "",
            self._carrying,
            self._press is not None and self._press.dragging,
            exe in self._sound_heard,
            app.subtitle if self.cfg.title_privacy == "full" else "",
            app.minimized,
            app.maximized,
            app.group_count,
            app.is_dead,
            app.is_pinned,
            fan_entry.hwnd if fan_entry is not None else -1,
            fan_entry.title if fan_entry is not None else "",
            self._fan_selected if fan_entry is not None else -1,
            self.fan_kind,
            app.action,
            app.note,
            fan_entry.action if fan_entry is not None else "",
            fan_entry.note if fan_entry is not None else "",
            self._fan_target.title if self._fan_target is not None else "",
            self.cfg.action_ring,
            len(self._fan_apps),
            self._query,
            self._query_matched,
            self.compat_active,
            self.cfg.open_hotkey,
            self.cfg.same_app_hotkey,
            self.cfg.title_privacy,
            self.cfg.group_by_app,
        )
        cached = self._label_cache.get(key)
        if cached is not None:
            return cached

        # Text is the one element drawn at 1x: FreeType hinting at the final
        # size beats supersampling it and box-reducing, and costs a quarter.
        ss = 1
        theme = self.theme
        width = self.canvas_w
        top = self.label_top
        height = self.canvas_h - top
        if height <= 0:
            return None

        sub = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(sub, "RGBA")
        centre = width / 2
        max_width = width - 24

        title_font = _font(TITLE_FONTS, 21 * self.s)
        sub_font = _font(BODY_FONTS, 12.5 * self.s)
        hint_font = _font(BODY_FONTS, 11.5 * self.s)

        y = 14 * self.s * ss
        # In the fan the title band belongs to the window being pointed at; the
        # app name moves down to the subtitle, so both stay visible.
        if (
            app.action
            or self._fused is not None
            or (fan_entry is not None and fan_entry.action == "workspace")
        ):
            # Windows may be spread out behind this one, in any colour.
            half = min(width / 2 - 2, 190 * self.s)
            draw.rounded_rectangle(
                (centre - half, 0, centre + half, min(height - 1, 68 * self.s)),
                10 * self.s,
                fill=alpha(theme.hub_fill, 225),
            )
        if self._fused is not None:
            headline = self._fused.title
        elif fan_entry is not None and fan_entry.action:
            headline = fan_entry.title
        elif fan_entry is None and self._expanded == index and self._fan_target is not None:
            headline = (
                f"New {title} window"
                if app.hwnd and not self._fan_target.hwnd
                else self._fan_target.label(title_privacy=self.cfg.title_privacy)
            )
        elif fan_entry is not None and fan_entry.hwnd:
            headline = fan_entry.label(title_privacy=self.cfg.title_privacy)
        elif fan_entry is not None:
            headline = f"New {title} window"
        else:
            headline = title
        headline = _ellipsize(draw, headline, title_font, max_width)
        _centered(draw, headline, centre + ss, y + ss, title_font, (0, 0, 0, 120))
        _centered(draw, headline, centre, y, title_font, theme.text)

        y += 22 * self.s * ss
        if self.cfg.show_subtitle:
            parts = []
            if self._fused is not None:
                parts.append(self._fused.note)
            elif fan_entry is not None and fan_entry.action:
                parts.append(fan_entry.note or title)
            elif app.action:
                parts.append(app.note or "saved window layouts")
            elif fan_entry is not None:
                parts.append(title)
                parts.append(f"{self._fan_selected + 1} of {len(self._fan_apps)}")
            else:
                if self.cfg.title_privacy == "full":
                    subtitle = app.subtitle
                    if subtitle:
                        parts.append(subtitle)
                if app.is_dead:
                    parts.append("not running")
                if app.minimized:
                    parts.append("minimised")
                elif app.maximized:
                    parts.append("maximised")
                if app.group_count > 1:
                    parts.append(f"{app.group_count} windows")
            if volume is not None and volume[0] == exe and self.fan_kind != "actions":
                parts = [f"volume {round(volume[1] * 100)}%"]
            line = _ellipsize(draw, "  ·  ".join(parts), sub_font, max_width)
            if line:
                _centered(draw, line, centre, y, sub_font, theme.text_dim)
            y += 19 * self.s * ss

        if self._query:
            colour = theme.accent if self._query_matched else (226, 106, 106, 255)
            text = f"search: {self._query}" + ("" if self._query_matched else "  (no match)")
            _centered(
                draw, _ellipsize(draw, text, hint_font, max_width), centre, y, hint_font, colour
            )
        elif self.cfg.show_hints:
            _centered(
                draw,
                _ellipsize(draw, self._hint_for(app, fan_entry), hint_font, max_width),
                centre,
                y,
                hint_font,
                alpha(theme.text_dim, 190),
            )

        layer = Layer(sub, (0, self.label_top))
        self._label_cache[key] = layer
        _trim(self._label_cache, 64)
        return layer

    # -- backdrop ----------------------------------------------------------

    def prepare_backdrop(self) -> None:
        """Start blurring the desktop while Alt is held, before Tab arrives.

        Reading the framebuffer back costs ~32ms at 1080p no matter how small
        a destination it is scaled into — it is the screen DC access, not the
        pixel count — which is more than everything else an open does put
        together. Alt always lands before Tab, so the capture runs on a worker
        during that gap and `show` finds a finished plate waiting.

        Only runs while the wheel is down, so the overlay can never end up
        inside its own backdrop.
        """
        if self.cfg.backdrop not in ("blur", "dim") or self._visible or self.landing:
            return
        self._update_monitor()
        rect = self._monitor
        self._refresh_walls()  # it may have changed; shows from the next open
        if self._wall(rect) is not None:
            return  # no need to read the screen at all
        with self._plate_lock:
            if self._plate_is_fresh(rect):
                return
            running = self._capture_thread
            if running is not None and running.is_alive():
                return
            thread = threading.Thread(
                target=self._capture_plate,
                args=(rect,),
                name="fun-tab-backdrop",
                daemon=True,
            )
            self._capture_thread = thread
        thread.start()

    def _refresh_walls(self) -> None:
        """Bring the prepared wallpapers up to date, off the UI thread."""
        if not self._orbit_wanted() or self.cfg.backdrop not in ("blur", "dim"):
            return
        if self._wall_thread is not None and self._wall_thread.is_alive():
            return
        self._wall_thread = threading.Thread(
            target=self._load_walls,
            args=(self.cfg, self._theme_rev),
            name="fun-tab-wallpaper",
            daemon=True,
        )
        self._wall_thread.start()

    def _load_walls(self, cfg: Config, revision: int) -> None:
        scale = max(1, cfg.dim_scale)
        for _name, rect in w.enumerate_monitors():
            try:
                source = wallpaper.current(rect)
                known = self._walls.get(rect)
                if known is not None and known[:2] == (source, revision):
                    continue
                size = (
                    max(8, (rect[2] - rect[0]) // scale),
                    max(8, (rect[3] - rect[1]) // scale),
                )
                picture = wallpaper.render(source, rect, size) if source else None
                plate = treat_plate(picture, cfg) if picture is not None else None
            except Exception:
                continue  # a picture we cannot read: the screen capture serves
            self._walls[rect] = (source, revision, plate)

    def _wall(self, rect: tuple[int, int, int, int]) -> Optional[Image.Image]:
        """The prepared wallpaper, when Orbit is on and it matches the settings."""
        known = self._walls.get(rect) if self._orbit_wanted() else None
        return known[2] if known is not None and known[1] == self._theme_rev else None

    def _plate_is_fresh(self, rect: tuple[int, int, int, int]) -> bool:
        """Whether the cached plate still describes `rect`. Holds _plate_lock."""
        return (
            self._plate is not None
            and self._plate_rect == rect
            and time.perf_counter() - self._plate_at <= self.cfg.backdrop_ttl
        )

    def _capture_plate(self, rect: tuple[int, int, int, int]) -> Optional[Image.Image]:
        """Grab the desktop, shrink it, blur it, darken it.

        Runs on the capture worker, and on the UI thread only when an open
        beat the worker to it.
        """
        left, top, right, bottom = rect
        width, height = right - left, bottom - top
        cfg = self.cfg
        scale = max(1, cfg.dim_scale)
        small_w = max(8, width // scale)
        small_h = max(8, height // scale)

        with self._capture_lock:
            plate = self._capture_grabber.grab(
                left, top, width, height, small_w, small_h
            )
            if plate is None:
                return None

            plate = treat_plate(plate, cfg)

        with self._plate_lock:
            self._plate = plate
            self._plate_rect = rect
            self._plate_at = time.perf_counter()
        return plate

    def _resolve_plate(self, rect: tuple[int, int, int, int]) -> Optional[Image.Image]:
        """The plate to show now: cached, nearly-finished, or grabbed on the spot."""
        with self._plate_lock:
            if self._plate_is_fresh(rect):
                return self._plate
            running = self._capture_thread

        if running is not None and running.is_alive():
            # A capture from Alt-down is mid-flight; finishing it is cheaper
            # than throwing it away and reading the screen again.
            running.join(0.06)
            with self._plate_lock:
                if self._plate is not None and self._plate_rect == rect:
                    # Past its TTL is still far better than stalling the open.
                    return self._plate
            if running.is_alive():
                return None  # wedged display driver: let the veil handle it

        return self._capture_plate(rect)

    def _present_backdrop(
        self, left: int, top: int, width: int, height: int
    ) -> bool:
        """Set up the sheet behind the wheel; returns whether to show it.

        Nothing is drawn here. The backdrop is an ordinary opaque window, so it
        paints from `_backdrop_plate` on WM_PAINT the moment SetWindowPos
        reveals it; making it layered instead would mean pushing a screen-sized
        bitmap up on every open, which measured slower than the whole wheel.
        """
        mode = self.cfg.backdrop
        if mode == "none":
            return False

        rect = (left, top, left + width, top + height)
        if self._open_live_wallpaper(rect):
            self._backdrop_plate = None
            self._set_layered(self._dim_hwnd, False)
            return True
        self._set_acrylic(None)

        # With nothing to fly, the wallpaper would only hide what is there.
        plate = self._wall(rect) if self._orbit_items() else None
        if plate is None:
            plate = self._resolve_plate(rect)
        if plate is not None:
            self._backdrop_plate = plate
            self._set_layered(self._dim_hwnd, False)
            return True

        # Capture is unavailable on some remote sessions. Fall back to a plain
        # translucent veil, which needs per-pixel alpha and so needs layering.
        self._backdrop_plate = None
        self._set_layered(self._dim_hwnd, True)
        if not self._dim.ensure(width, height):
            return False
        view = self._dim.view
        if view is None:
            return False
        view[...] = 0  # premultiplied black: only the alpha carries the veil
        view[..., 3] = max(24, self.cfg.dim_veil + 60)
        self._dim.present(left, top)
        return True

    def _open_live_wallpaper(self, rect: tuple[int, int, int, int]) -> bool:
        """Mirror an animated wallpaper behind Orbit, if one is running there."""
        cfg = self.cfg
        if not self._orbit_wanted() or not self._orbit_items():
            return False
        desktop = live_wallpaper.find(rect)
        if desktop is None:
            return False
        if cfg.backdrop == "dim" or cfg.dim_blur <= 0.01:
            # The windows fly in the same sheet, over the mirror.
            self._set_acrylic(None)
            return self._mirror.open(self._dim_hwnd, desktop, 1.0 - _veil(cfg))
        if not live_wallpaper.blur_available():
            return False
        self._set_layered(self._sky_hwnd, False)
        if not self._mirror.open(self._sky_hwnd, desktop):
            return False
        if self._set_acrylic(
            live_wallpaper.tint(self.theme.card_fill[:3], cfg.dim_veil / 220.0)
        ):
            return True
        self._mirror.close()
        return False

    def _set_acrylic(self, tint: Optional[tuple]) -> bool:
        if tint == self._acrylic:
            return True
        if not live_wallpaper.set_blur(self._dim_hwnd, tint):
            return False
        self._acrylic = tint
        return True

    def _paint_backdrop(self, hwnd: int) -> None:
        """Blow the small blurred plate up over the whole backdrop window."""
        ps = w.PAINTSTRUCT()
        hdc = w.user32.BeginPaint(hwnd, ctypes.byref(ps))
        try:
            plate = self._backdrop_plate
            rect = w.RECT()
            if not hdc or not w.user32.GetClientRect(hwnd, ctypes.byref(rect)):
                return
            if self._mirror.active:
                # Black, which to the compositor is also fully see-through.
                w.user32.FillRect(hdc, ctypes.byref(rect), w.gdi32.GetStockObject(4))
                return
            if plate is None:
                return
            self._grabber.stretch_to(hdc, rect.right, rect.bottom, plate)
        finally:
            w.user32.EndPaint(hwnd, ctypes.byref(ps))

    @staticmethod
    def _set_layered(hwnd: int, enabled: bool) -> None:
        """The blurred plate is opaque and blitted; the veil needs per-pixel alpha."""
        gwl_exstyle = -20
        style = int(w.user32.GetWindowLongW(hwnd, gwl_exstyle))
        wanted = (style | w.WS_EX_LAYERED) if enabled else (style & ~w.WS_EX_LAYERED)
        if wanted != style:
            w.user32.SetWindowLongW(hwnd, gwl_exstyle, wanted)

    # -- preview card ------------------------------------------------------

    def _render_preview(self, now: float, force: bool = False) -> None:
        """Update the card only when its contents change; fade it in the compositor."""
        app = self.selected_app()
        if app is None:
            return

        key = (
            app.hwnd,
            app.action if not app.hwnd else "",
            str(app.value) if not app.hwnd else "",
            self._thumb_stamp.get(app.hwnd, 0),
            "" if app.hwnd and app.action else app.label(title_privacy=self.cfg.title_privacy),
            self.preview_w,
            self.preview_h,
            self.cfg.title_privacy,
        )
        if force or key != self._card_key:
            self._card_key = key
            self._preview_t0 = now
            if app.action == "workspace":
                card = self._workspace_card(app)
            elif app.action and not app.hwnd:
                card = self._status_card(app, app.title, app.note)
            elif not app.hwnd:
                name = (app.app_name or app.exe_name or "This app").strip()
                card = self._status_card(app, name, "not running · Enter to start it")
            else:
                card = self._card_cache.get(key)
                if card is None:
                    card = self._build_card(app)
                    self._card_cache[key] = card
                    _trim(self._card_cache, 12)
            if not self._preview.ensure(*card.size):
                return
            self._preview.write(card)

        fade = 1.0
        if PREVIEW_FADE > 0:
            fade = min(1.0, (now - self._preview_t0) / PREVIEW_FADE)
        x, y = self._preview_origin
        self._preview.present(x, y, 0.3 + 0.7 * _ease_out_cubic(fade))

    def _card_chrome(self) -> tuple[Image.Image, Image.Image]:
        """Frame and inner rounded mask — identical for every card at a size."""
        theme = self.theme
        pw, ph, pad = self.preview_w, self.preview_h, self.preview_pad
        key = (pw, ph, pad, self._theme_rev)
        cached = self._chrome_cache.get(key)
        if cached is not None:
            return cached

        width, height = pw + pad * 2, ph + pad * 2
        radius = int(14 * self.s)
        frame = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        ImageDraw.Draw(frame, "RGBA").rounded_rectangle(
            (0, 0, width - 1, height - 1),
            radius,
            fill=theme.card_fill,
            outline=alpha(_mix(theme.card_edge, theme.accent, 0.5), 200),
            width=max(1, int(round(1.5 * self.s))),
        )
        mask = Image.new("L", (pw, ph), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, pw - 1, ph - 1), max(2, radius - 6), fill=255
        )
        self._chrome_cache.clear()
        self._chrome_cache[key] = (frame, mask)
        return (frame, mask)

    def _workspace_card(self, app: AppWindow) -> Image.Image:
        frame, mask = self._card_chrome()
        pw, ph, pad = self.preview_w, self.preview_h, self.preview_pad
        inner = Image.new("RGBA", (pw, ph), alpha(self.theme.card_fill, 255))
        tall = int(ph * 0.78)
        wide = min(int(tall * 1.7), int(pw * 0.9))
        inner.alpha_composite(draw_map(self.theme, app.value.spots, wide, tall), ((pw - wide) // 2, int(ph * 0.05)))
        draw = ImageDraw.Draw(inner, "RGBA")
        _centered(draw, app.note, pw / 2, ph - int(20 * self.s), self.f_hint, self.theme.text_dim)
        img = frame.copy()
        img.paste(inner, (pad, pad), mask)
        return img

    def _build_card(self, app: AppWindow, fade: float = 1.0) -> Image.Image:
        """Chrome copy plus two blits.

        ``Image.alpha_composite`` at an offset copies and crops the whole
        destination first, so three of them cost more than the rest of the card
        put together. Everything here is opaque over opaque, so ``paste`` — a
        straight blit, with the rounded mask applied once — is equivalent.
        """
        pw, ph, pad = self.preview_w, self.preview_h, self.preview_pad
        frame, mask = self._card_chrome()
        img = frame.copy()

        thumb = self._thumbs.get(app.hwnd)
        if thumb is None:
            thumb = self._placeholder_card(app)

        fit = min(pw / thumb.width, ph / thumb.height)
        size = (max(1, int(thumb.width * fit)), max(1, int(thumb.height * fit)))
        if size != thumb.size:
            thumb = thumb.resize(size, Image.Resampling.BILINEAR)

        if size == (pw, ph):
            inner = thumb
        else:
            inner = Image.new("RGBA", (pw, ph), alpha(self.theme.hub_fill, 255))
            inner.paste(thumb, ((pw - size[0]) // 2, (ph - size[1]) // 2))
        img.paste(inner, (pad, pad), mask)

        if fade < 0.999:
            img = _scale_alpha(img, fade)
        return img

    def _placeholder_card(self, app: AppWindow) -> Image.Image:
        """Icon + status text, shown until the real capture lands."""
        key = (app.hwnd, app.minimized, self.preview_w, self.preview_h, self._theme_rev)
        cached = self._placeholder_cache.get(key)
        if cached is not None:
            return cached

        theme = self.theme
        pw, ph = self.preview_w, self.preview_h
        card = Image.new("RGBA", (pw, ph), alpha(theme.card_fill, 255))
        draw = ImageDraw.Draw(card, "RGBA")
        icon_px = int(76 * self.s)
        icon = self._icon_at(app, icon_px)
        if icon is not None:
            card.alpha_composite(icon, ((pw - icon_px) // 2, (ph - icon_px) // 2 - int(10 * self.s)))
        label = "minimised" if app.minimized else "loading preview…"
        _centered(draw, label, pw / 2, ph - int(30 * self.s), self.f_sub, theme.text_dim)

        self._placeholder_cache[key] = card
        _trim(self._placeholder_cache, 16)
        return card


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _lparam_point(lparam: int) -> tuple[int, int]:
    return (
        ctypes.c_short(lparam & 0xFFFF).value,
        ctypes.c_short((lparam >> 16) & 0xFFFF).value,
    )


def _trim(cache: dict, limit: int) -> None:
    while len(cache) > limit:
        cache.pop(next(iter(cache)))


def _floor_to(value: int, step: int) -> int:
    return (value // step) * step


def _ceil_to(value: int, step: int) -> int:
    return ((value + step - 1) // step) * step


def _dim_image(img: Image.Image, factor: float) -> Image.Image:
    arr = np.array(img, dtype=np.uint8)
    arr[..., :3] = (arr[..., :3].astype(np.float32) * factor).astype(np.uint8)
    return Image.fromarray(arr, "RGBA")


def _desaturate(img: Image.Image, amount: float) -> Image.Image:
    """Pull an icon towards grey, keeping its alpha untouched."""
    arr = np.array(img, dtype=np.uint8)
    rgb = arr[..., :3].astype(np.float32)
    grey = rgb @ np.array([0.2126, 0.7152, 0.0722], dtype=np.float32)
    blended = rgb + (grey[..., None] - rgb) * max(0.0, min(1.0, amount))
    arr[..., :3] = np.clip(blended, 0, 255).astype(np.uint8)
    return Image.fromarray(arr, "RGBA")
