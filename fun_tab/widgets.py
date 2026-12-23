"""The settings window's own controls, drawn to match the wheel.

Tk's stock widgets cannot be recoloured on Windows, so a dark window built from
them is impossible. These are small canvases painted by Pillow at four times
the size and shrunk, which is where the smooth edges come from. Every one of
them works from the keyboard and shows where the focus is.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
from typing import Callable, Optional

from PIL import Image, ImageDraw

from .config import Theme, mix

RGB = tuple[int, int, int]
_SS = 4  # supersampling


def hex_of(rgb) -> str:
    return "#%02x%02x%02x" % tuple(rgb[:3])


def rgb_of(text: str, fallback: RGB = (74, 158, 255)) -> RGB:
    try:
        value = text.lstrip("#")
        return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))
    except (ValueError, IndexError):
        return fallback


def luminance(rgb: RGB) -> float:
    def linear(c: float) -> float:
        c /= 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * linear(rgb[0]) + 0.7152 * linear(rgb[1]) + 0.0722 * linear(rgb[2])


def contrast(a: RGB, b: RGB) -> float:
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@dataclass(frozen=True)
class Palette:
    """The wheel's own colours, put to work on a window."""

    page: RGB
    side: RGB
    raised: RGB
    line: RGB
    edge: RGB  # outlines of controls, which have to be findable
    text: RGB
    dim: RGB
    faint: RGB
    track: RGB  # the empty part of a slider
    accent: RGB
    on_accent: RGB
    good: RGB
    bad: RGB
    is_dark: bool

    @classmethod
    def build(cls, theme: Theme) -> "Palette":
        page = theme.hub_fill[:3] if theme.is_dark else theme.ring_fill[:3]
        raised = theme.slice_idle[:3] if theme.is_dark else (255, 255, 255)
        text, dim = theme.text[:3], theme.text_dim[:3]
        edge = mix(page + (255,), text + (255,), 0.42 if theme.is_dark else 0.5)[:3]
        # Any colour can be picked, including the page's own; a switch still
        # has to look switched on.
        accent = theme.accent[:3]
        while contrast(accent, page) < 1.8:
            accent = mix(accent + (255,), text + (255,), 0.1)[:3]
        ink, paper = (12, 14, 18), (255, 255, 255)
        on_accent = max((ink, paper), key=lambda c: contrast(c, accent))
        side = theme.slice_idle[:3]
        if theme.is_dark:
            side = mix(page + (255,), raised + (255,), 0.45)[:3]
        if min(contrast(dim, page), contrast(dim, side)) < 4.5:
            dim = mix(dim + (255,), text + (255,), 0.35)[:3]
        return cls(
            page=page,
            side=side,
            raised=raised,
            line=mix(page + (255,), text + (255,), 0.10)[:3],
            edge=edge,
            text=text,
            dim=dim,
            faint=mix(page + (255,), text + (255,), 0.38)[:3],
            track=mix(page + (255,), text + (255,), 0.24)[:3],
            accent=accent,
            on_accent=on_accent,
            good=(98, 201, 130) if theme.is_dark else (22, 118, 58),
            bad=(255, 138, 128) if theme.is_dark else (179, 38, 30),
            is_dark=theme.is_dark,
        )


class Kit:
    """What every control needs: the colours, the scale and the fonts."""

    def __init__(self, root, scale: float, palette: Palette) -> None:
        import tkinter as tk
        import tkinter.font as tkfont

        self.tk = tk
        self.root = root
        self.scale = scale
        self.palette = palette
        self._images: dict = {}
        families = set(tkfont.families(root))

        def first(*names: str) -> str:
            return next((n for n in names if n in families), "Segoe UI")

        self.body = first("Segoe UI Variable Text", "Segoe UI")
        self.strong = first("Segoe UI Variable Text Semibold", "Segoe UI Semibold")
        self.display = first("Segoe UI Variable Display Semib", "Segoe UI Semibold")
        self.icons = first("Segoe Fluent Icons", "Segoe MDL2 Assets")

    def px(self, value: float) -> int:
        return max(1, int(round(value * self.scale)))

    def font(self, size: float, family: str = "") -> tuple[str, int]:
        return (family or self.body, -self.px(size))  # negative: in pixels

    def shape(self, width: int, height: int, back: RGB, draw: Callable, key: tuple):
        """A Tk image drawn oversized by ``draw(ImageDraw, unit)`` and shrunk."""
        from PIL import ImageTk

        full = (width, height, back, key)
        image = self._images.get(full)
        if image is None:
            canvas = Image.new("RGB", (width * _SS, height * _SS), back)
            draw(ImageDraw.Draw(canvas), _SS)
            image = ImageTk.PhotoImage(
                canvas.resize((width, height), Image.Resampling.LANCZOS), master=self.root
            )
            if len(self._images) > 600:
                self._images.clear()
            self._images[full] = image
        return image

    def pill(self, width, height, back, fill, outline=None, radius=None, line=1.0):
        """A rounded rectangle."""

        def draw(d: ImageDraw.ImageDraw, unit: int) -> None:
            d.rounded_rectangle(
                (0, 0, width * unit - 1, height * unit - 1),
                (height / 2 if radius is None else radius) * unit,
                fill=fill,
                outline=outline,
                width=max(1, round(line * self.scale * unit)) if outline else 0,
            )

        return self.shape(width, height, back, draw, ("pill", fill, outline, radius, line))


def dark_title_bar(root, palette: Palette) -> None:
    """Colour the window's own title bar to match the page (Windows 11)."""
    try:
        root.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        page, text = palette.page, palette.text
        for attribute, value in (
            (20, int(palette.is_dark)),
            (35, page[0] | page[1] << 8 | page[2] << 16),
            (36, text[0] | text[1] << 8 | text[2] << 16),
        ):
            data = ctypes.c_int(value)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd), attribute, ctypes.byref(data), 4
            )
    except Exception:
        pass


# -- controls --------------------------------------------------------------


class Control:
    """A focusable canvas that repaints itself when anything about it changes."""

    def __init__(self, kit: Kit, parent, width: int, height: int, back: Optional[RGB] = None):
        self.kit = kit
        self.back = back or kit.palette.page
        self.enabled = True
        self.hover = False
        self._keep: list = []
        self._trace: Optional[tuple] = None
        self.widget = kit.tk.Canvas(
            parent,
            width=width,
            height=height,
            background=hex_of(self.back),
            highlightthickness=0,
            borderwidth=0,
            takefocus=1,
            cursor="hand2",
        )
        self.width, self.height = width, height
        bind = self.widget.bind
        bind("<Enter>", lambda _e: self._set_hover(True))
        bind("<Leave>", lambda _e: self._set_hover(False))
        bind("<FocusIn>", lambda _e: self.paint())
        bind("<FocusOut>", lambda _e: self.paint())
        bind("<Destroy>", lambda _e: self._forget())

    def grid(self, **options) -> "Control":
        self.widget.grid(**options)
        return self

    def follow(self, var) -> None:
        self._trace = (var, var.trace_add("write", lambda *_a: self.changed()))

    def _forget(self) -> None:
        if self._trace is not None:
            var, name = self._trace
            self._trace = None
            try:
                var.trace_remove("write", name)
            except Exception:
                pass

    def _set_hover(self, on: bool) -> None:
        self.hover = on
        self.paint()

    def set_enabled(self, enabled: bool) -> None:
        if enabled != self.enabled:
            self.enabled = enabled
            self.widget.configure(cursor="hand2" if enabled else "arrow", takefocus=int(enabled))
            self.paint()

    @property
    def focused(self) -> bool:
        try:
            return self.enabled and self.widget.focus_get() is self.widget
        except Exception:
            return False

    def changed(self) -> None:
        self.paint()

    def paint(self) -> None:
        if not self.widget.winfo_exists():
            return
        self.widget.delete("all")
        self._keep.clear()
        self.draw()

    def draw(self) -> None:
        raise NotImplementedError

    def image(self, x: float, y: float, picture, anchor: str = "center") -> None:
        self._keep.append(picture)
        self.widget.create_image(x, y, image=picture, anchor=anchor)

    def text(self, x, y, text, colour, font, anchor="center", **more) -> int:
        return self.widget.create_text(
            x, y, text=text, fill=hex_of(colour), font=font, anchor=anchor, **more
        )


class Toggle(Control):
    """An on/off switch for a ``BooleanVar``."""

    STEPS = 6

    def __init__(self, kit: Kit, parent, var, command: Callable[[], None]) -> None:
        self.margin = kit.px(3)
        super().__init__(kit, parent, kit.px(42) + self.margin * 2, kit.px(22) + self.margin * 2)
        self.var, self.command = var, command
        self._at = float(bool(var.get()))
        self.follow(var)
        self.widget.bind("<Button-1>", self.flip)
        self.widget.bind("<space>", self.flip)
        self.widget.bind("<Return>", self.flip)
        self.paint()

    def flip(self, _event=None) -> str:
        if self.enabled:
            self.widget.focus_set()
            self.var.set(not self.var.get())
            self.command()
        return "break"

    def changed(self) -> None:
        self._slide()

    def _slide(self) -> None:
        if not self.widget.winfo_exists():
            return
        goal = float(bool(self.var.get()))
        gap = goal - self._at
        if not self.widget.winfo_ismapped() or abs(gap) <= 1 / self.STEPS:
            self._at = goal
        else:
            self._at += (1 if gap > 0 else -1) / self.STEPS
            self.widget.after(14, self._slide)
        self.paint()

    def draw(self) -> None:
        kit, p, at = self.kit, self.kit.palette, round(self._at, 3)
        on = mix(self.back + (255,), p.accent + (255,), at)[:3]
        rim = mix(p.edge + (255,), p.accent + (255,), at)[:3]
        knob = mix(p.edge + (255,), p.on_accent + (255,), at)[:3]
        if not self.enabled:
            on = mix(on + (255,), self.back + (255,), 0.7)[:3]
            rim = knob = p.faint
        inset, focused, width, height = self.margin, self.focused, self.width, self.height
        s = kit.scale

        def paint(d: ImageDraw.ImageDraw, u: int) -> None:
            if focused:
                d.rounded_rectangle(
                    (0, 0, width * u - 1, height * u - 1), height * u / 2,
                    outline=p.text, width=round(1.5 * s * u),
                )
            box = (inset * u, inset * u, (width - inset) * u - 1, (height - inset) * u - 1)
            tall = box[3] - box[1]
            d.rounded_rectangle(box, tall / 2, fill=on, outline=rim, width=round(1.4 * s * u))
            r = tall * (0.27 + 0.05 * at + (0.03 if self.hover and self.enabled else 0))
            x = box[0] + tall / 2 + (box[2] - box[0] - tall) * at
            y = (box[1] + box[3]) / 2
            d.ellipse((x - r, y - r, x + r, y + r), fill=knob)

        key = ("toggle", at, focused, self.enabled, self.hover, p)
        self.image(0, 0, kit.shape(width, height, self.back, paint, key), "nw")


class Slider(Control):
    """A slider for a ``DoubleVar``; the filled side is always "more"."""

    def __init__(self, kit: Kit, parent, var, low, high, step, command, *, invert=False, width=190):
        super().__init__(kit, parent, kit.px(width), kit.px(28))
        self.var, self.command = var, command
        self.low, self.high, self.step, self.invert = low, high, step, invert
        self.pad = kit.px(11)
        self._dragging = False
        self.follow(var)
        bind = self.widget.bind
        bind("<Button-1>", self._press)
        bind("<B1-Motion>", self._drag)
        bind("<ButtonRelease-1>", self._release)
        for key, amount in (("Left", -1), ("Down", -1), ("Right", 1), ("Up", 1)):
            bind(f"<{key}>", lambda _e, n=amount: self._nudge(n))
        self.paint()

    @property
    def share(self) -> float:
        span = (self.high - self.low) or 1
        at = min(1.0, max(0.0, (float(self.var.get()) - self.low) / span))
        return 1 - at if self.invert else at

    def _put(self, share: float) -> None:
        share = min(1.0, max(0.0, share))
        value = self.low + (self.high - self.low) * (1 - share if self.invert else share)
        if self.step:
            value = min(max(round(value / self.step) * self.step, self.low), self.high)
        if abs(value - float(self.var.get())) > 1e-9:
            self.var.set(value)
            self.command()

    def _press(self, event) -> None:
        if self.enabled:
            self._dragging = True
            self.widget.focus_set()
            self._drag(event)

    def _drag(self, event) -> None:
        if self._dragging:
            self._put((event.x - self.pad) / max(1, self.width - self.pad * 2))

    def _release(self, _event) -> None:
        self._dragging = False
        self.paint()

    def _nudge(self, direction: int) -> str:
        if self.enabled:
            self._put(self.share + direction * (self.step or 0.05) / ((self.high - self.low) or 1))
        return "break"

    def draw(self) -> None:
        kit, p, share = self.kit, self.kit.palette, round(self.share, 4)
        width, height, pad, s = self.width, self.height, self.pad, kit.scale
        fill = p.accent if self.enabled else p.faint
        lively = self.enabled and (self.hover or self._dragging)
        focused = self.focused

        def paint(d: ImageDraw.ImageDraw, u: int) -> None:
            y, x0, x1 = height * u / 2, pad * u, (width - pad) * u
            x, t = x0 + (x1 - x0) * share, 2 * s * u
            d.rounded_rectangle((x0, y - t, x1, y + t), t, fill=p.track if self.enabled else p.line)
            d.rounded_rectangle((x0, y - t, max(x, x0 + 2 * t), y + t), t, fill=fill)
            r = 9 * s * u
            ring = p.text if focused else p.edge if self.enabled else p.line
            d.ellipse((x - r, y - r, x + r, y + r), fill=p.raised, outline=ring, width=round(1.4 * s * u))
            r = (6 if lively else 4.8) * s * u
            d.ellipse((x - r, y - r, x + r, y + r), fill=fill)

        key = ("slider", share, focused, lively, self.enabled, pad, p)
        self.image(0, 0, kit.shape(width, height, self.back, paint, key), "nw")


class Segments(Control):
    """A few choices side by side; ``var`` holds the chosen label."""

    def __init__(self, kit: Kit, parent, var, labels: list[str], command) -> None:
        import tkinter.font as tkfont

        self.font = kit.font(12.5)
        ruler = tkfont.Font(root=kit.root, font=self.font)
        self.widths = [ruler.measure(text) + kit.px(24) for text in labels]
        super().__init__(kit, parent, sum(self.widths) + kit.px(6), kit.px(34))
        self.var, self.labels, self.command = var, labels, command
        self.follow(var)
        self.widget.bind("<Button-1>", self._press)
        for key, amount in (("Left", -1), ("Up", -1), ("Right", 1), ("Down", 1)):
            self.widget.bind(f"<{key}>", lambda _e, n=amount: self._step(n))
        self.paint()

    def _choose(self, index: int) -> None:
        if self.enabled and self.labels[index] != self.var.get():
            self.var.set(self.labels[index])
            self.command()

    def _press(self, event) -> None:
        if not self.enabled:
            return
        self.widget.focus_set()
        x = event.x - self.kit.px(3)
        for index, width in enumerate(self.widths):
            if x < width or index == len(self.widths) - 1:
                self._choose(index)
                return
            x -= width

    def _step(self, direction: int) -> str:
        current = self.labels.index(self.var.get()) if self.var.get() in self.labels else 0
        self._choose(min(max(current + direction, 0), len(self.labels) - 1))
        return "break"

    def draw(self) -> None:
        kit, p, pad = self.kit, self.kit.palette, self.kit.px(3)
        rim = p.text if self.focused else p.line
        self.image(
            0, 0,
            kit.pill(self.width, self.height, self.back, p.raised if p.is_dark else p.side, rim, kit.px(8), 1.2),
            "nw",
        )
        x = pad
        for label, width in zip(self.labels, self.widths):
            chosen = label == self.var.get()
            colour = p.dim if self.enabled else p.faint
            if chosen:
                fill = p.accent if self.enabled else p.line
                under = p.raised if p.is_dark else p.side
                self.image(x, pad, kit.pill(width, self.height - pad * 2, under, fill, None, kit.px(6)), "nw")
                colour = p.on_accent if self.enabled else p.dim
            self.text(x + width / 2, self.height / 2, label, colour, self.font)
            x += width


class Button(Control):
    """A push button: ``solid`` for the one that matters, plain otherwise."""

    def __init__(self, kit: Kit, parent, label: str, command, *, solid=False, back=None, icon=""):
        import tkinter.font as tkfont

        self.font = kit.font(13, kit.strong if solid else "")
        self.label, self.command, self.solid, self.icon = label, command, solid, icon
        width = tkfont.Font(root=kit.root, font=self.font).measure(label) + kit.px(28)
        super().__init__(kit, parent, width, kit.px(32), back)
        for event in ("<ButtonRelease-1>", "<space>", "<Return>"):
            self.widget.bind(event, self._go)
        self.paint()

    def _go(self, _event=None) -> str:
        if self.enabled:
            self.command()
        return "break"

    def draw(self) -> None:
        kit, p = self.kit, self.kit.palette
        lift = p.text + (255,)
        if self.solid and self.enabled:
            fill, ink, rim = p.accent, p.on_accent, p.text if self.focused else None
            if self.hover:
                fill = mix(fill + (255,), lift, 0.14)[:3]
        else:
            fill = mix(self.back + (255,), lift, 0.12 if self.hover and self.enabled else 0.05)[:3]
            ink = p.text if self.enabled else p.faint
            rim = p.text if self.focused else p.line
        self.image(0, 0, kit.pill(self.width, self.height, self.back, fill, rim, kit.px(7), 1.3), "nw")
        self.text(self.width / 2, self.height / 2, self.label, ink, self.font)


class NavItem(Control):
    """One page in the sidebar."""

    def __init__(self, kit: Kit, parent, icon: str, label: str, width: int, command) -> None:
        super().__init__(kit, parent, width, kit.px(38), kit.palette.side)
        self.icon, self.label, self.command = icon, label, command
        self.chosen = False
        for event in ("<Button-1>", "<space>", "<Return>"):
            self.widget.bind(event, lambda _e: self.command())
        self.paint()

    def choose(self, chosen: bool) -> None:
        if chosen != self.chosen:
            self.chosen = chosen
            self.paint()

    def draw(self) -> None:
        kit, p, y = self.kit, self.kit.palette, self.height / 2
        if self.chosen or self.hover or self.focused:
            fill = mix(self.back + (255,), p.accent + (255,), 0.26 if self.chosen else 0.0)[:3]
            if not self.chosen:
                fill = mix(self.back + (255,), p.text + (255,), 0.06)[:3]
            rim = p.text if self.focused and not self.chosen else None
            self.image(0, 0, kit.pill(self.width, self.height, self.back, fill, rim, kit.px(8)), "nw")
        ink = p.text if self.chosen or self.hover else p.dim
        self.text(kit.px(23), y, self.icon, ink, kit.font(16, kit.icons))
        self.text(
            kit.px(44), y, self.label, ink, kit.font(13.5, kit.strong if self.chosen else ""), "w"
        )


class Swatches(Control):
    """The highlight colour: follow Windows, a preset, or anything else."""

    PRESETS = ("#4a9eff", "#7c6cff", "#c86bfa", "#ff5d8f", "#ff7a45", "#f2b01e", "#3ecf8e", "#2bc4c9")

    def __init__(self, kit: Kit, parent, var, system: RGB, command, pick) -> None:
        self.cell = kit.px(29)
        self.values = ["system", *self.PRESETS, "custom"]
        super().__init__(kit, parent, self.cell * len(self.values), kit.px(30))
        self.var, self.system, self.command, self.pick = var, system, command, pick
        self.follow(var)
        self.widget.bind("<Button-1>", self._press)
        self.widget.bind("<Left>", lambda _e: self._step(-1))
        self.widget.bind("<Right>", lambda _e: self._step(1))
        self.widget.bind("<Return>", lambda _e: self.pick())
        self.paint()

    @property
    def index(self) -> int:
        value = str(self.var.get()).lower()
        return self.values.index(value) if value in self.values else len(self.values) - 1

    def _press(self, event) -> None:
        self.widget.focus_set()
        self._choose(min(len(self.values) - 1, max(0, event.x // self.cell)))

    def _step(self, direction: int) -> str:
        self._choose(min(max(self.index + direction, 0), len(self.values) - 2))
        return "break"

    def _choose(self, index: int) -> None:
        if self.values[index] == "custom":
            self.pick()
        elif index != self.index:
            self.var.set(self.values[index])
            self.command()

    def draw(self) -> None:
        kit, p, chosen, s = self.kit, self.kit.palette, self.index, self.kit.scale
        cell, height, focused = self.cell, self.height, self.focused
        value = str(self.var.get())
        colours = [self.system, *(rgb_of(v) for v in self.PRESETS), None]
        if chosen == len(self.values) - 1:
            colours[-1] = rgb_of(value)

        def paint(d: ImageDraw.ImageDraw, u: int) -> None:
            for index, colour in enumerate(colours):
                x, y, r = (index + 0.5) * cell * u, height * u / 2, 9.5 * s * u
                if index == chosen:
                    R = 13.4 * s * u
                    d.ellipse(
                        (x - R, y - R, x + R, y + R),
                        outline=p.text if focused else p.dim, width=round(1.8 * s * u),
                    )
                if colour is None:
                    d.ellipse((x - r, y - r, x + r, y + r), outline=p.edge, width=round(1.4 * s * u))
                else:
                    d.ellipse((x - r, y - r, x + r, y + r), fill=colour)
                if index == 0:  # four panes: "whatever Windows uses"
                    ink = max(((12, 14, 18), (255, 255, 255)), key=lambda c: contrast(c, colour))
                    pane, gap = 3.6 * s * u, 0.5 * s * u
                    for dx in (-1, 1):
                        for dy in (-1, 1):
                            a, b = sorted((x + dx * gap, x + dx * (gap + pane)))
                            c, e = sorted((y + dy * gap, y + dy * (gap + pane)))
                            d.rectangle((a, c, b, e), fill=ink)

        key = ("swatches", tuple(colours), chosen, focused, p)
        self.image(0, 0, kit.shape(self.width, height, self.back, paint, key), "nw")
        if chosen != len(self.values) - 1:
            self.text(
                self.width - cell / 2, height / 2, "\ue710", p.text, kit.font(9.5, kit.icons)
            )


class Keycaps(Control):
    """A shortcut drawn as the keys it is made of. Click to record a new one."""

    def __init__(self, kit: Kit, parent, label: Callable[[], str], command) -> None:
        super().__init__(kit, parent, kit.px(60), kit.px(36))
        self.label, self.command = label, command
        self.waiting = False
        for event in ("<ButtonRelease-1>", "<space>", "<Return>"):
            self.widget.bind(event, lambda _e: self.command())
        self.paint()

    def draw(self) -> None:
        import tkinter.font as tkfont

        kit, p = self.kit, self.kit.palette
        font = kit.font(12.5, kit.strong)
        ruler = tkfont.Font(root=kit.root, font=font)
        parts = ["Press the keys now…"] if self.waiting else self.label().split(" + ")
        widths = [max(kit.px(30), ruler.measure(part) + kit.px(20)) for part in parts]
        gap = kit.px(5)
        self.width = sum(widths) + gap * (len(parts) - 1)
        self.widget.configure(width=self.width)
        x, tall, drop = 0, kit.px(30), kit.px(3)
        rim = p.accent if self.waiting or self.hover else p.text if self.focused else p.edge
        under = mix(rim + (255,), self.back + (255,), 0.45)[:3]
        for part, width in zip(parts, widths):
            self.image(x, drop, kit.pill(width, tall, self.back, under, None, kit.px(6)), "nw")
            self.image(x, 0, kit.pill(width, tall, under, p.raised, rim, kit.px(6), 1.2), "nw")
            self.text(x + width / 2, tall / 2, part, p.text, font)
            x += width + gap


class ScreenSpot(Control):
    """A little screen with the places a picture can go; ``var`` holds the label."""

    def __init__(self, kit: Kit, parent, var, choices, command) -> None:
        super().__init__(kit, parent, kit.px(116), kit.px(70))
        self.var, self.choices, self.command = var, choices, command
        self.follow(var)
        self.widget.bind("<Button-1>", self._press)
        for key, amount in (("Left", -1), ("Up", -1), ("Right", 1), ("Down", 1)):
            self.widget.bind(f"<{key}>", lambda _e, n=amount: self._step(n))
        self.paint()

    def _box(self, value: str) -> tuple[float, float, float, float]:
        """Where a spot is drawn, in the little screen's own 0..1."""
        side = 0.06 if "left" in value else 0.66 if "right" in value else 0.36
        top = 0.1 if "top" in value else 0.6
        return (side, top, side + 0.28, top + 0.3)

    def _press(self, event) -> None:
        if not self.enabled:
            return
        self.widget.focus_set()
        x, y = event.x / self.width, event.y / self.height

        def distance(choice) -> float:
            box = self._box(choice[0])
            return ((box[0] + box[2]) / 2 - x) ** 2 + ((box[1] + box[3]) / 2 - y) ** 2

        self._choose(min(self.choices, key=distance)[1])

    def _step(self, direction: int) -> str:
        labels = [label for _value, label in self.choices]
        at = labels.index(self.var.get()) if self.var.get() in labels else 0
        self._choose(labels[(at + direction) % len(labels)])
        return "break"

    def _choose(self, label: str) -> None:
        if self.enabled and label != self.var.get():
            self.var.set(label)
            self.command()

    def draw(self) -> None:
        kit, p, s, chosen = self.kit, self.kit.palette, self.kit.scale, self.var.get()
        width, height, focused, enabled = self.width, self.height, self.focused, self.enabled

        def paint(d: ImageDraw.ImageDraw, u: int) -> None:
            W, H = width * u, height * u
            d.rounded_rectangle(
                (0, 0, W - 1, H - 1), 7 * s * u, fill=p.raised,
                outline=p.text if focused else p.edge if enabled else p.line,
                width=round(1.4 * s * u),
            )
            r = H * 0.13
            d.ellipse((W / 2 - r, H * 0.4 - r, W / 2 + r, H * 0.4 + r), outline=p.faint, width=round(2 * s * u))
            for value, label in self.choices:
                x0, y0, x1, y1 = self._box(value)
                on = label == chosen
                d.rounded_rectangle(
                    (x0 * W, y0 * H, x1 * W, y1 * H), 3 * s * u,
                    fill=(p.accent if enabled else p.faint) if on else None,
                    outline=None if on else p.faint, width=round(1.2 * s * u),
                )

        key = ("spot", chosen, focused, enabled, tuple(self.choices), p)
        self.image(0, 0, kit.shape(width, height, self.back, paint, key), "nw")


class Page:
    """A scrolling column. The scrollbar is only there when it is needed."""

    def __init__(self, kit: Kit, parent) -> None:
        tk, p = kit.tk, kit.palette
        self.kit = kit
        self.outer = tk.Frame(parent, background=hex_of(p.page))
        self.outer.columnconfigure(0, weight=1)
        self.outer.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(
            self.outer, background=hex_of(p.page), highlightthickness=0, borderwidth=0
        )
        self.canvas.grid(row=0, column=0, sticky="nsew")
        self.bar = tk.Canvas(
            self.outer, width=kit.px(8), background=hex_of(p.page), highlightthickness=0
        )
        self.bar.grid(row=0, column=1, sticky="ns", padx=(kit.px(4), 0))
        self.body = tk.Frame(self.canvas, background=hex_of(p.page))
        self.body.columnconfigure(0, weight=1)
        self._window = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.canvas.configure(yscrollcommand=self._moved)
        self.canvas.bind("<Configure>", self._resized)
        self.body.bind("<Configure>", lambda _e: self._sync())
        self.bar.bind("<Button-1>", self._jump)
        self.bar.bind("<B1-Motion>", self._jump)

    def _resized(self, event) -> None:
        self.canvas.itemconfigure(self._window, width=event.width)
        self._sync()

    def _sync(self) -> None:
        self.canvas.configure(scrollregion=(0, 0, 1, max(1, self.body.winfo_reqheight())))

    @property
    def overflows(self) -> bool:
        return self.body.winfo_reqheight() > self.canvas.winfo_height() + 1

    def _moved(self, first: str, last: str) -> None:
        self.bar.delete("all")
        if not self.overflows:
            return
        kit, p = self.kit, self.kit.palette
        tall = self.bar.winfo_height()
        top, bottom = float(first) * tall, float(last) * tall
        self._thumb = kit.pill(kit.px(6), max(kit.px(24), int(bottom - top)), p.page, p.faint)
        self.bar.create_image(kit.px(1), top, image=self._thumb, anchor="nw")

    def _jump(self, event) -> None:
        if self.overflows:
            first, last = self.canvas.yview()
            self.canvas.yview_moveto(event.y / max(1, self.bar.winfo_height()) - (last - first) / 2)

    def wheel(self, delta: int) -> None:
        if self.overflows:
            self.canvas.yview_moveto(
                self.canvas.yview()[0]
                - delta / 120 * self.kit.px(64) / max(1, self.body.winfo_reqheight())
            )

    def reveal(self, widget) -> None:
        """Scroll just enough to show a control that took the focus."""
        if not self.overflows:
            return
        top = widget.winfo_rooty() - self.body.winfo_rooty()
        bottom, total = top + widget.winfo_height(), max(1, self.body.winfo_reqheight())
        seen, view = self.canvas.canvasy(0), self.canvas.winfo_height()
        margin = self.kit.px(48)
        if top < seen + margin:
            self.canvas.yview_moveto(max(0, top - margin) / total)
        elif bottom > seen + view - margin:
            self.canvas.yview_moveto((bottom + margin - view) / total)
