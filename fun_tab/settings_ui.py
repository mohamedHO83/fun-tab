"""A settings window, for people who should not have to meet JSON.

Runs as its own process (``python -m fun_tab.settings_ui``) rather than a
thread of the switcher: Tk wants to own a thread's message loop, and the
switcher's loop is already spoken for by the keyboard hook. Saving writes
``config.json``, which the running app notices and reloads on its own.

The list of controls is data, and the two functions that move values between
it and a `Config` are pure, so the mapping can be tested without a display.
"""

from __future__ import annotations

import copy
import ctypes
import queue
import sys
import threading
from dataclasses import dataclass, replace
from typing import Any

from . import __version__, widgets, workspaces
from .config import Config, Theme, config_path

PANEL_W = 420  # preview width at 100% scaling, until the window is laid out
SIDE_W = 204
WINDOW_W, WINDOW_H = 1180, 740
# The app finds an already-open window by title rather than starting a second.
WINDOW_TITLE = "Fun Tab settings"
APP_ID = "FunTab.Settings"  # what the taskbar groups the window by


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    kind: str  # check | choice | slider | accent | hotkey
    group: str
    choices: tuple[tuple[Any, str], ...] = ()
    low: float = 0.0
    high: float = 1.0
    step: float = 0.05
    percent_of: float | None = None  # value that reads as 100%
    hint: str = ""
    invert: bool = False  # if True, slider is displayed inverted (high=good)
    section: str = ""  # heading inside a tab; empty means no extra heading


# Each page: its icon (a code both Windows icon fonts share) and what it is for.
PAGES: dict[str, tuple[str, str]] = {
    "Look": ("\ue790", "Colours and size of the wheel."),
    "Background": ("\ue91b", "What sits behind the wheel while it is open."),
    "Windows": ("\ue7c4", "How your open windows are shown and closed."),
    "Apps": ("\ue71d", "Which apps get a slice, and where."),
    "Workspaces": ("\ue8a9", "Sets of windows you can bring back with one flick."),
    "Aiming": ("\ue8b0", "Ways to pick a window."),
    "Shortcuts": ("\ue765", "How the wheel opens, and when it stays out of the way."),
    "Screens": ("\ue7f4", "Size and picture spot for each monitor."),
    "Privacy": ("\ue72e", "What the wheel shows, and what leaves this PC."),
}
GROUPS = tuple(PAGES)

SETTINGS: tuple[Setting, ...] = (
    Setting(
        "theme",
        "Theme",
        "choice",
        "Look",
        choices=(("auto", "Match Windows"), ("dark", "Dark"), ("light", "Light")),
        section="Colour",
    ),
    Setting("accent", "Highlight colour", "accent", "Look", section="Colour"),
    Setting("scale", "Wheel size", "slider", "Look", low=0.6, high=1.8, percent_of=1.0, section="Size"),
    Setting(
        "icon_scale", "Icon size", "slider", "Look", low=0.6, high=1.6, percent_of=1.0,
        section="Size",
    ),
    Setting("show_counter", "Show the position counter in the middle", "check", "Look", section="Details"),
    Setting("show_subtitle", "Show the app name under the title", "check", "Look", section="Details"),
    Setting("show_hints", "Show the keyboard hints at the bottom", "check", "Look", section="Details"),
    Setting(
        "sound_enabled",
        "Play sounds for opening, tabbing and switching",
        "check",
        "Look",
        hint="A soft click to open, a tick per Tab, a thunk when you switch. Off by default.",
        section="Details",
    ),
    Setting(
        "backdrop",
        "Behind the wheel",
        "choice",
        "Background",
        choices=(
            ("blur", "Blur"),
            ("dim", "Darken"),
            ("none", "Leave alone"),
        ),
    ),
    Setting(
        "dim_blur",
        "How blurry",
        "slider",
        "Background",
        low=0.0,
        high=1.0,
        percent_of=1.0,
    ),
    Setting(
        "dim_veil",
        "How dark",
        "slider",
        "Background",
        low=0.0,
        high=200.0,
        step=5.0,
        percent_of=200.0,
    ),
    Setting(
        "dim_scale",
        "Backdrop quality",
        "slider",
        "Background",
        low=1.0,
        high=8.0,
        step=1.0,
        hint="Higher quality is sharper but slightly slower to open.",
        invert=True,  # internally 1=max quality, 8=fastest; invert so right=better
    ),
    Setting(
        "preview_enabled",
        "Show pictures of your windows",
        "check",
        "Windows",
        section="Pictures",
    ),
    Setting(
        "orbit",
        "Fly every window around the wheel, live",
        "check",
        "Windows",
        hint="Your wallpaper shows behind them, animated ones too. Needs a blurred or dimmed background.",
        section="Pictures",
    ),
    Setting(
        "orbit_minimized",
        "Minimised windows fly out too",
        "check",
        "Windows",
        hint="As they looked when you minimised them, and a little fainter.",
        section="Pictures",
    ),
    Setting(
        "preview_position",
        "Where the picture goes",
        "choice",
        "Windows",
        choices=(
            ("top-left", "Top left"),
            ("top-right", "Top right"),
            ("bottom-left", "Bottom left"),
            ("bottom-right", "Bottom right"),
            ("bottom-center", "Bottom middle"),
        ),
        section="Pictures",
    ),
    Setting(
        "prefetch_previews",
        "Capture other windows in the background too",
        "check",
        "Windows",
        hint="Off by default. When on, Fun Tab photographs nearby windows before you select them.",
        section="Pictures",
    ),
    Setting(
        "capture_minimized",
        "Photograph minimised windows",
        "check",
        "Windows",
        hint="Off by default. When on, Fun Tab briefly restores the window off-screen to photograph it.",
        section="Pictures",
    ),
    Setting(
        "close_key_enabled",
        "Let Delete close a window",
        "check",
        "Windows",
        section="Closing",
    ),
    Setting(
        "close_confirm",
        "Ask before closing a window the first time each session",
        "check",
        "Windows",
        section="Closing",
    ),
    Setting(
        "mru_order",
        "List the most recently used window first",
        "check",
        "Apps",
        section="Slices",
    ),
    Setting(
        "group_by_app",
        "One slice per application",
        "check",
        "Apps",
        hint="Many windows of the same app become one slice. Cycle them with the current-app shortcut.",
        section="Slices",
    ),
    Setting(
        "group_pips",
        "Show a dot per window on each slice",
        "check",
        "Apps",
        hint="Tells you which slices hold several windows before you pick one.",
        section="Slices",
    ),
    Setting(
        "minimized_last",
        "Push minimised windows to the end",
        "check",
        "Apps",
        section="Slices",
    ),
    Setting(
        "pin_lane",
        "Give pinned apps fixed places on the wheel",
        "check",
        "Apps",
        hint="Pinned apps sit at the bottom at the same angle every time, open or not."
        " Selecting a closed one starts it.",
        section="Slices",
    ),
    Setting(
        "workspaces",
        "Show workspaces on the wheel",
        "check",
        "Workspaces",
        hint="A slice at the bottom. Push past it to pick a layout or save this one.",
        section="Bringing one back",
    ),
    Setting(
        "workspace_minimize_others",
        "Minimise the other windows",
        "check",
        "Workspaces",
        hint="Go back, on the same slice, undoes it.",
        section="Bringing one back",
    ),
    Setting(
        "workspace_launch",
        "Start apps that are closed",
        "check",
        "Workspaces",
        section="Bringing one back",
    ),
    Setting(
        "aim_needle",
        "Show the needle that points where you are aiming",
        "check",
        "Aiming",
        section="With the mouse",
    ),
    Setting(
        "aim_origin",
        "Mark the spot your aim is measured from",
        "check",
        "Aiming",
        hint="A small ring appears where the mouse was when the wheel opened.",
        section="With the mouse",
    ),
    Setting(
        "subring",
        "Reach past the ring to pick a single window",
        "check",
        "Aiming",
        hint="Overshoot a slice and its windows fan out further out. Pull back for apps again.",
        section="With the mouse",
    ),
    Setting(
        "action_ring",
        "Show what an app can do",
        "check",
        "Aiming",
        hint="Right-click, or push past an app and hold still: "
        "half the screen, mute, new tab, recent files and more.",
        section="Actions",
    ),
    Setting(
        "action_recent",
        "Offer files opened lately",
        "check",
        "Aiming",
        section="Actions",
    ),
    Setting(
        "living_sound",
        "Show which apps are playing",
        "check",
        "Aiming",
        hint="Bars move with the sound around the slice. Point at one and scroll to turn"
        " just that app up or down.",
        section="Actions",
    ),
    Setting(
        "fuse",
        "Drag one slice onto another",
        "check",
        "Aiming",
        hint="Puts the two windows side by side. Go back, on the workspaces slice, undoes it.",
        section="Dragging",
    ),
    Setting("search_enabled", "Type letters to filter the list", "check", "Aiming", section="With the keyboard"),
    Setting(
        "launcher_enabled",
        "Offer to start apps that are not open",
        "check",
        "Aiming",
        hint="When no open window matches what you type, the wheel shows installed apps.",
        section="With the keyboard",
    ),
    Setting("digit_jump", "Press 1-9 to jump straight to a window", "check", "Aiming", section="With the keyboard"),
    Setting("wrap_navigation", "Wrap around past the last window", "check", "Aiming", section="With the keyboard"),
    Setting(
        "open_hotkey",
        "Open shortcut",
        "hotkey",
        "Shortcuts",
        hint="Click the keys to change them. Side mouse buttons work too.",
        section="Opening",
    ),
    Setting(
        "same_app_hotkey",
        "Current-app shortcut",
        "hotkey",
        "Shortcuts",
        hint="Opens the wheel already fanned out on the app you are in (default Alt + `). "
        "While the wheel is open, the same key steps through that app's windows.",
        section="Opening",
    ),
    Setting(
        "open_sticky",
        "Keep the wheel open after releasing the shortcut",
        "check",
        "Shortcuts",
        hint="Off = classic hold-to-switch: keep holding Alt / your modifiers / the mouse button, then release to switch.",
        section="Opening",
    ),
    Setting(
        "autostart",
        "Start Fun Tab when Windows starts",
        "check",
        "Shortcuts",
        section="Opening",
    ),
    Setting(
        "game_compat",
        "Game compatibility",
        "choice",
        "Shortcuts",
        choices=(
            ("auto", "When a game is in front"),
            ("always", "Always on"),
            ("off", "Off"),
        ),
        hint="When on, Windows keeps Alt+Tab. Use your open shortcut (or Ctrl+Alt+Tab) instead.",
        section="Games",
    ),
    Setting(
        "pause_in_games",
        "Pause Fun Tab completely while a game is in front",
        "check",
        "Shortcuts",
        hint="Safest for anti-cheat: removes the keyboard/mouse hooks until you leave the game.",
        section="Games",
    ),
    Setting(
        "privacy_mode",
        "Privacy mode",
        "check",
        "Privacy",
        hint="Turns off previews, prefetch, minimised capture, and close keys; shows app names only; darkens the desktop heavily.",
    ),
    Setting(
        "title_privacy",
        "Window labels",
        "choice",
        "Privacy",
        choices=(
            ("full", "Window titles"),
            ("app", "App names only"),
        ),
        hint="App-only hides document names, URLs and email subjects on the wheel.",
    ),
    Setting(
        "check_for_updates",
        "Check for updates",
        "check",
        "Privacy",
        hint="Once per run, asks GitHub for the latest release tag. No other data is sent.",
    ),
)

# `autostart` is a registry entry, not a config field.
CONFIG_KEYS = frozenset(s.key for s in SETTINGS) - {"autostart"}


def values_from(cfg: Config) -> dict[str, Any]:
    """Current value of every config-backed control."""
    return {key: getattr(cfg, key) for key in CONFIG_KEYS}


def config_with(base: Config, values: dict[str, Any]) -> Config:
    """`base` with the edited values applied, clamped the same way a load is.

    Untouched fields come through unchanged, so settings this window does not
    show survive being saved from it.
    """
    cfg = replace(base)
    for key, value in values.items():
        if key not in CONFIG_KEYS:
            continue
        current = getattr(cfg, key)
        try:
            if isinstance(current, bool):
                value = bool(value)
            elif isinstance(current, int):
                value = int(round(float(value)))
            elif isinstance(current, float):
                value = float(value)
            elif isinstance(current, str):
                value = str(value)
            elif isinstance(current, list):
                value = [str(item) for item in value]
        except (TypeError, ValueError):
            continue
        setattr(cfg, key, value)
    cfg.clamp()
    return cfg


_QUALITY_LABELS = {1: "Max", 2: "High", 3: "Good", 4: "Medium", 5: "Low", 6: "Low", 7: "Fast", 8: "Fast"}


def format_percent(setting: Setting, value: float) -> str:
    if setting.key == "dim_scale":
        # dim_scale is a divisor: 1 = max quality, 8 = fastest.
        # Invert so the readout reads as quality, not internal divisor.
        label = _QUALITY_LABELS.get(int(round(value)), "Low")
        return label
    if setting.percent_of:
        return f"{round(float(value) / setting.percent_of * 100)}%"
    return f"{float(value):g}"


# ---------------------------------------------------------------------------
# The window
# ---------------------------------------------------------------------------


class PreviewPump:
    """Renders scene previews off the UI thread, newest request wins.

    A render is ~40ms, which is too long to do between slider steps on the UI
    thread, and queueing them all up would leave the picture lagging seconds
    behind the slider.
    """

    def __init__(self, scene, fit: tuple[int, int]) -> None:
        self._scene = scene
        self.fit = fit
        self.out: queue.Queue = queue.Queue()
        self._want: Config | None = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def request(self, cfg: Config) -> None:
        with self._lock:
            self._want = cfg
        self._wake.set()

    def stop(self) -> None:
        self._stop = True
        self._wake.set()

    def _run(self) -> None:
        photographed = False
        while not self._stop:
            self._wake.wait()
            self._wake.clear()
            with self._lock:
                cfg, self._want = self._want, None
            if cfg is None:
                continue
            try:
                self.out.put(self._scene.render(cfg, fit=self.fit))
            except Exception:
                pass  # a preview is never worth taking the window down for
            if not photographed:
                # Slow, so it comes after there is something to look at.
                photographed = True
                try:
                    self._scene.load_orbit()
                except Exception:
                    continue
                with self._lock:
                    self._want = self._want or cfg
                self._wake.set()


def blocked(key: str, values: dict[str, Any]) -> str:
    """Why a control has no effect right now, or "" when it does.

    Shown in place of the control's hint, so a greyed-out setting always says
    what to change to get it back.
    """
    backdrop = values.get("backdrop")
    previews = bool(values.get("preview_enabled"))
    if values.get("privacy_mode") and key in {
        "preview_enabled",
        "orbit",
        "orbit_minimized",
        "preview_position",
        "prefetch_previews",
        "capture_minimized",
        "close_key_enabled",
        "close_confirm",
        "title_privacy",
        "action_recent",
        "check_for_updates",
        "dim_veil",
    }:
        return "Privacy mode decides this."
    if key in {"dim_blur", "dim_veil", "dim_scale"} and backdrop == "none":
        return "The desktop is left alone, so there is nothing to adjust."
    if key == "dim_blur" and backdrop == "dim":
        return "Only for a blurred desktop."
    if key in {
        "orbit",
        "orbit_minimized",
        "preview_position",
        "prefetch_previews",
        "capture_minimized",
    }:
        if not previews:
            return "Turn on pictures of your windows first."
    if key == "orbit" and backdrop == "none":
        return "Needs a blurred or darkened background."
    if key == "orbit_minimized" and (backdrop == "none" or not values.get("orbit")):
        return "Only when every window flies around the wheel."
    if key in {"preview_position", "prefetch_previews", "capture_minimized"}:
        if values.get("orbit") and backdrop != "none":
            return "Not used while every window flies around the wheel."
    if key == "close_confirm" and not values.get("close_key_enabled"):
        return "Closing from the wheel is off."
    if key == "launcher_enabled" and not values.get("search_enabled"):
        return "Needs typing to filter the list."
    if key == "action_recent":
        if values.get("title_privacy") == "app" or values.get("privacy_mode"):
            return "File names are hidden along with window titles."
        if not values.get("action_ring"):
            return "The action ring is off."
    if key in {"workspace_launch", "workspace_minimize_others"} and not values.get("workspaces"):
        return "Workspaces are off."
    if key == "group_pips" and not values.get("group_by_app"):
        return "Every window already has its own slice."
    return ""


def search_settings(text: str) -> list[Setting]:
    """Settings mentioning every word typed, wherever they live."""
    words = text.lower().split()
    if not words:
        return []

    def about(setting: Setting) -> str:
        options = " ".join(label for _value, label in setting.choices)
        return " ".join(
            (setting.label, setting.hint, setting.group, setting.section, options)
        ).lower()

    return [s for s in SETTINGS if all(word in about(s) for word in words)]


def cheatsheet(cfg: Config) -> list[tuple[str, str]]:
    """What the keys do with these settings, for the panel by the preview."""
    from .hotkey import parse_hotkey

    rows = [(parse_hotkey(cfg.open_hotkey).label(), "Open the wheel")]
    rows.append((parse_hotkey(cfg.same_app_hotkey).label(), "Windows of the app you are in"))
    if cfg.search_enabled:
        found = "Filter, or start an app" if cfg.launcher_enabled else "Filter the list"
        rows.append(("A–Z", found))
    if cfg.digit_jump:
        rows.append(("1–9", "Jump to a slice"))
    if cfg.action_ring:
        rows.append(("Right-click", "Actions for a window"))
    if cfg.fuse:
        rows.append(("Drag", "Two windows side by side"))
    if cfg.close_key_enabled:
        rows.append(("Del", "Close a window"))
    return rows


class SettingsWindow:
    """Sidebar, one page of settings, and the wheel they describe."""

    def __init__(
        self, cfg: Config, scene, dpi: int = 96, *, workspaces_on_disk: bool = True
    ) -> None:
        import tkinter as tk

        self.tk = tk
        self.cfg = cfg
        self.saved = False
        self._image_ref = None
        self._scene = scene
        self._exclude_exes = list(cfg.exclude_exes)
        self._pinned_slots = [dict(slot) for slot in cfg.slots]
        self._overrides = copy.deepcopy(cfg.monitor_overrides)
        self._saved_workspaces = workspaces.load() if workspaces_on_disk else []

        self.root = tk.Tk()
        self.root.withdraw()  # shown once it is painted, not while it is built
        self.root.title(WINDOW_TITLE)
        # DPI awareness is on for the screenshot to be at real pixels, which
        # means Tk will not scale itself and everything must be told to.
        self.ui = dpi / 96.0
        self.root.tk.call("tk", "scaling", dpi / 72.0)
        self._set_icon()

        self.vars: dict[str, Any] = {}
        for setting in SETTINGS:
            kind = {"check": tk.BooleanVar, "slider": tk.DoubleVar}.get(setting.kind, tk.StringVar)
            self.vars[setting.key] = kind(self.root)
        self._autostart = self.vars["autostart"]
        self._autostart.set(_autostart_enabled())
        self._autostart_was = bool(self._autostart.get())
        self._query = tk.StringVar(self.root)
        self._load(cfg)
        self._reset_workspace_rows()

        self.page_name = GROUPS[0]
        self._frame = None
        self._look: tuple = ()
        self.pump = PreviewPump(scene, (self.px(PANEL_W), self.px(int(PANEL_W * 9 / 16))))
        self._build()
        self._place_window()

        self.root.protocol("WM_DELETE_WINDOW", self.on_cancel)
        self.root.bind("<Escape>", self._on_escape)
        self.root.bind("<Control-s>", lambda _e: self.on_save())
        self.root.bind("<Control-f>", lambda _e: self._search.focus_set())
        self.root.bind("<MouseWheel>", self._on_wheel)
        self.root.bind("<FocusIn>", self._on_focus, add="+")
        self._query.trace_add("write", lambda *_a: self._on_search())
        self.pump.request(self.collect())
        self._poll_id = self.root.after(40, self._poll_preview)

    # -- layout ------------------------------------------------------------

    def px(self, value: float) -> int:
        return max(1, int(round(value * self.ui)))

    def _set_icon(self) -> None:
        from .paths import asset_path

        icon = asset_path("fun-tab.ico")
        if icon.exists():
            try:
                self.root.iconbitmap(default=str(icon))  # dialogs too
            except Exception:
                pass

    def _place_window(self) -> None:
        """Centred, and never bigger than the screen has room for."""
        room_w = self.root.winfo_screenwidth() - self.px(40)
        room_h = self.root.winfo_screenheight() - self.px(110)
        width, height = min(self.px(WINDOW_W), room_w), min(self.px(WINDOW_H), room_h)
        x = (self.root.winfo_screenwidth() - width) // 2
        y = max(0, (room_h - height) // 2 + self.px(16))
        self.root.geometry(f"{width}x{height}+{x}+{y}")
        self.root.minsize(min(self.px(980), room_w), min(self.px(560), room_h))
        self.root.deiconify()
        widgets.dark_title_bar(self.root, self.kit.palette)

    def _label(self, parent, text, size=13, colour=None, family="", **more):
        kit = self.kit
        return self.tk.Label(
            parent,
            text=text,
            font=kit.font(size, family),
            foreground=widgets.hex_of(colour or kit.palette.text),
            background=parent["background"],
            borderwidth=0,
            padx=0,
            pady=0,
            anchor="w",
            justify="left",
            **more,
        )

    def _build(self) -> None:
        """Everything on screen, from the variables. Run again when the colours
        change, which is simpler and safer than recolouring what is there."""
        tk, px = self.tk, self.px
        cfg = self.collect()
        self._look = (cfg.theme, cfg.accent)
        kit = self.kit = widgets.Kit(
            self.root, self.ui, widgets.Palette.build(Theme.build(cfg))
        )
        p = kit.palette
        page_hex, side_hex = widgets.hex_of(p.page), widgets.hex_of(p.side)
        old, self._frame = self._frame, tk.Frame(self.root, background=page_hex)
        self.root.configure(background=page_hex)
        frame = self._frame
        frame.place(relwidth=1, relheight=1)
        frame.columnconfigure(1, weight=5, uniform="main")
        frame.columnconfigure(2, weight=4, uniform="main")
        frame.rowconfigure(0, weight=1)

        # -- sidebar
        side = tk.Frame(frame, background=side_hex, width=px(SIDE_W))
        side.grid(row=0, column=0, rowspan=2, sticky="nsew")
        side.grid_propagate(False)
        side.columnconfigure(0, weight=1)
        brand = tk.Frame(side, background=side_hex)
        brand.grid(row=0, column=0, sticky="ew", padx=px(18), pady=(px(18), px(14)))
        logo = self._logo(px(30))
        if logo is not None:
            tk.Label(brand, image=logo, background=side_hex, borderwidth=0).grid(
                row=0, column=0, rowspan=2, padx=(0, px(10))
            )
        self._label(brand, "Fun Tab", 16, family=kit.display).grid(row=0, column=1, sticky="w")
        self._label(brand, f"Version {__version__}", 11, p.dim).grid(row=1, column=1, sticky="w")

        well = tk.Frame(side, background=widgets.hex_of(p.page), highlightthickness=1)
        well.configure(
            highlightbackground=widgets.hex_of(p.line), highlightcolor=widgets.hex_of(p.accent)
        )
        well.grid(row=1, column=0, sticky="ew", padx=px(12), pady=(0, px(12)))
        well.columnconfigure(1, weight=1)
        self._label(well, "\ue721", 12, p.dim, kit.icons).grid(row=0, column=0, padx=(px(9), px(6)))
        self._search = tk.Entry(
            well,
            textvariable=self._query,
            font=kit.font(13),
            relief="flat",
            borderwidth=0,
            width=8,
            background=page_hex,
            foreground=widgets.hex_of(p.text),
            insertbackground=widgets.hex_of(p.text),
            selectbackground=widgets.hex_of(p.accent),
            selectforeground=widgets.hex_of(p.on_accent),
        )
        self._search.grid(row=0, column=1, sticky="ew", pady=px(7), padx=(0, px(6)))
        prompt = self._label(well, "Find a setting", 13, p.dim)
        prompt.configure(cursor="xterm")
        prompt.bind("<Button-1>", lambda _e: self._search.focus_set())

        def show_prompt(_event=None) -> None:
            if self._query.get() or self.root.focus_get() is self._search:
                prompt.place_forget()
            else:
                prompt.place(in_=self._search, x=0, rely=0.5, anchor="w")

        self._search.bind("<FocusIn>", show_prompt)
        self._search.bind("<FocusOut>", show_prompt)
        show_prompt()

        self._nav = {}
        for row, name in enumerate(GROUPS, start=2):
            item = widgets.NavItem(
                kit, side, PAGES[name][0], name, px(SIDE_W - 20), lambda n=name: self.show_page(n)
            )
            item.grid(row=row, column=0, padx=px(10), pady=px(1))
            self._nav[name] = item

        # -- the page of settings
        middle = tk.Frame(frame, background=page_hex)
        middle.grid(row=0, column=1, sticky="nsew", padx=(px(30), px(8)), pady=(px(24), 0))
        middle.columnconfigure(0, weight=1)
        middle.rowconfigure(2, weight=1)
        self._title = self._label(middle, "", 25, family=kit.display)
        self._title.grid(row=0, column=0, sticky="w")
        self._about = self._label(middle, "", 13, p.dim)
        self._about.grid(row=1, column=0, sticky="w", pady=(px(3), px(14)))
        self._middle = middle
        self._page = None
        self._pages: dict[str, tuple] = {}  # built once each, then only shown

        # -- the wheel, and what the keys do
        right = tk.Frame(frame, background=page_hex)
        right.grid(row=0, column=2, sticky="nsew", padx=(px(16), px(26)), pady=(px(28), 0))
        right.columnconfigure(0, weight=1)
        self.preview = tk.Label(right, background=page_hex, borderwidth=0)
        self.preview.grid(row=0, column=0, sticky="new")
        if self._image_ref is not None:
            self.preview.configure(image=self._image_ref)
        right.bind("<Configure>", self._fit_preview)
        self._label(right, "Your desktop with these settings", 12, p.dim).grid(
            row=1, column=0, sticky="w", pady=(px(8), px(22))
        )
        self._keys = tk.Frame(right, background=page_hex)
        self._keys.grid(row=2, column=0, sticky="ew")
        self._keys.columnconfigure(1, weight=1)
        self._keys_shown: list = []

        # -- footer
        foot = tk.Frame(frame, background=page_hex)
        foot.grid(row=1, column=1, columnspan=2, sticky="ew", padx=(px(30), px(26)), pady=px(16))
        foot.columnconfigure(1, weight=1)
        widgets.Button(kit, foot, "Reset to defaults", self.on_reset).grid(row=0, column=0)
        self.status = self._label(foot, "", 13, p.dim)
        self.status.grid(row=0, column=1, sticky="e", padx=px(16))
        self._discard = widgets.Button(kit, foot, "Discard", self.on_discard)
        self._discard.grid(row=0, column=2, padx=(0, px(8)))
        self._save = widgets.Button(kit, foot, "Save changes", self.on_save, solid=True)
        self._save.grid(row=0, column=3)

        self._show_current_page()
        self._refresh()
        if old is not None:
            # Under the new one until it has been drawn, so nothing flashes.
            frame.lift()
            self.root.update_idletasks()
            old.destroy()
            widgets.dark_title_bar(self.root, p)

    def _logo(self, size: int):
        from PIL import Image, ImageTk

        from .paths import asset_path

        try:
            with Image.open(asset_path("fun-tab.ico")) as icon:
                art = icon.convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        except (OSError, ValueError):
            return None
        self._logo_ref = ImageTk.PhotoImage(art, master=self.root)
        return self._logo_ref

    # -- pages -------------------------------------------------------------

    def show_page(self, name: str) -> None:
        self.page_name = name
        if self._query.get():
            self._query.set("")  # draws the page itself
        else:
            self._show_current_page()

    def _show_current_page(self) -> None:
        query = self._query.get().strip()
        if self._page is not None:
            self._page.outer.grid_forget()
            if all(self._page is not page for page, _rows in self._pages.values()):
                self._page.outer.destroy()  # search results, or a page now stale
        for name, item in self._nav.items():
            item.choose(name == self.page_name and not query)
        kept = None if query else self._pages.get(self.page_name)
        if kept is not None:
            self._page, self._rows = kept
            self._title.configure(text=self.page_name)
            self._about.configure(text=PAGES[self.page_name][1])
            self._page.outer.grid(row=2, column=0, sticky="nsew")
            self._refresh_blocked()
            return
        self._page = widgets.Page(self.kit, self._middle)
        self._rows: dict[str, dict] = {}
        body = self._page.body
        if query:
            found = search_settings(query)
            count = "1 setting" if len(found) == 1 else f"{len(found)} settings"
            self._title.configure(text="Search")
            self._about.configure(
                text=f"{count} for “{query}”" if found else f"Nothing matches “{query}”."
            )
            self._build_rows(body, found, headings=lambda s: s.group)
        else:
            self._title.configure(text=self.page_name)
            self._about.configure(text=PAGES[self.page_name][1])
            self._build_rows(
                body,
                [s for s in SETTINGS if s.group == self.page_name],
                headings=lambda s: s.section,
            )
            if self.page_name == "Apps":
                self._build_pins(body)
                self._build_hidden(body)
            if self.page_name == "Workspaces":
                self._build_workspaces(body)
            if self.page_name == "Screens":
                self._build_screens(body)
            self._pages[self.page_name] = (self._page, self._rows)
        self._page.outer.grid(row=2, column=0, sticky="nsew")
        self._refresh_blocked()

    def _forget_pages(self) -> None:
        """Lists and screens are drawn from plain data, so new data needs new pages."""
        for page, _rows in self._pages.values():
            if page is not self._page:
                page.outer.destroy()
        self._pages.clear()

    def _heading(self, parent, text: str):
        label = self._label(parent, text, 14, family=self.kit.strong)
        first = not parent.grid_slaves()
        label.grid(sticky="w", pady=(0 if first else self.px(24), self.px(2)))
        return label

    def _hint(self, parent, text: str):
        label = self._label(parent, text, 12, self.kit.palette.dim)
        label.grid(sticky="ew", pady=(self.px(2), self.px(8)))
        label.bind("<Configure>", lambda e: label.configure(wraplength=max(80, e.width - 4)))
        return label

    def _build_rows(self, parent, settings, headings) -> None:
        current = None
        for setting in settings:
            heading = headings(setting)
            if heading and heading != current:
                self._heading(parent, heading)
            current = heading
            self._build_row(parent, setting)

    def _build_row(self, parent, setting: Setting) -> None:
        tk, px, p = self.tk, self.px, self.kit.palette
        page = widgets.hex_of(p.page)
        row = tk.Frame(parent, background=page)
        row.grid(sticky="ew")
        row.columnconfigure(0, weight=1)
        # Long choices get a line of their own; everything else sits opposite
        # its label, where the eye can run down a column of controls.
        wide = setting.kind == "choice" and setting.key != "preview_position"
        name = self._label(row, setting.label, 13.5)
        name.grid(row=0, column=0, sticky="ew", pady=(px(11), 0))
        hint = self._label(row, "", 12, p.dim)

        def wrap(event, label) -> None:
            label.configure(wraplength=max(80, event.width - 4))

        for label in (name, hint):
            label.bind("<Configure>", lambda e, target=label: wrap(e, target))
        control, readout = self._build_control(row, setting)
        if wide:
            control.grid(row=2, column=0, columnspan=2, sticky="w", pady=(px(8), 0))
        else:
            control.grid(row=0, column=1, rowspan=2, sticky="e", padx=(px(18), 0), pady=(px(6), 0))
        rule = tk.Frame(row, height=1, background=widgets.hex_of(p.line))
        rule.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(px(11), 0))
        if setting.kind == "check":
            for label in (name, hint):
                label.configure(cursor="hand2")
                label.bind("<Button-1>", control.flip)
        self._rows[setting.key] = {
            "setting": setting, "name": name, "hint": hint, "control": control, "readout": readout,
        }

    def _build_control(self, row, setting: Setting):
        """The control for a setting, and the thing that spells out its value."""
        kit, var = self.kit, self.vars[setting.key]
        if setting.kind == "check":
            return widgets.Toggle(kit, row, var, self.on_change), None
        if setting.kind == "choice":
            if setting.key == "preview_position":
                return widgets.ScreenSpot(kit, row, var, setting.choices, self.on_change), None
            labels = [label for _value, label in setting.choices]
            return widgets.Segments(kit, row, var, labels, self.on_change), None
        if setting.kind == "accent":
            auto = Theme.build(replace(self.collect(), accent="system")).accent[:3]
            return widgets.Swatches(kit, row, var, auto, self.on_change, self.on_pick_colour), None
        if setting.kind == "hotkey":
            caps = widgets.Keycaps(
                kit, row, lambda: self._hotkey_label(setting), lambda: self.on_capture_hotkey(setting)
            )
            caps.follow(var)
            return caps, None
        holder = _Group(self.tk.Frame(row, background=row["background"]))
        readout = self._label(holder.widget, "", 13, kit.palette.dim)
        readout.configure(width=7, anchor="e")
        slider = widgets.Slider(
            kit, holder.widget, var, setting.low, setting.high, setting.step,
            self.on_change, invert=setting.invert, width=170,
        )
        slider.grid(row=0, column=0)
        readout.grid(row=0, column=1)
        holder.controls.append(slider)
        return holder, readout

    def _hotkey_label(self, setting: Setting) -> str:
        from .hotkey import parse_hotkey

        text = str(self.vars[setting.key].get()) or getattr(Config(), setting.key)
        return parse_hotkey(text).label()

    # -- lists of apps -----------------------------------------------------

    def _build_list(self, parent, names: list[str], remove, empty: str) -> None:
        tk, px, p = self.tk, self.px, self.kit.palette
        for index, name in enumerate(names):
            row = tk.Frame(parent, background=parent["background"])
            row.grid(sticky="ew")
            row.columnconfigure(0, weight=1)
            self._label(row, name, 13.5).grid(row=0, column=0, sticky="ew", pady=px(7))
            widgets.Button(self.kit, row, "Remove", lambda i=index: remove(i)).grid(row=0, column=1)
            tk.Frame(row, height=1, background=widgets.hex_of(p.line)).grid(
                row=1, column=0, columnspan=2, sticky="ew", pady=(px(3), 0)
            )
        if not names:
            self._label(parent, empty, 13, p.dim).grid(sticky="w", pady=px(8))

    def _build_pins(self, parent) -> None:
        self._heading(parent, "Pinned apps")
        self._hint(
            parent,
            "Pick an .exe or a shortcut, so the wheel can start the app when it is closed.",
        )
        names = [self._pin_label(slot) for slot in self._pinned_slots]
        self._build_list(parent, names, self._remove_pin, "Nothing pinned yet.")
        widgets.Button(self.kit, parent, "Pin an app…", self._add_pin).grid(
            sticky="w", pady=(self.px(10), 0)
        )

    def _build_hidden(self, parent) -> None:
        self._heading(parent, "Hidden apps")
        self._hint(parent, "These never appear on the wheel. Password managers are always hidden.")
        self._build_list(parent, self._exclude_exes, self._remove_hidden, "Nothing hidden.")
        widgets.Button(self.kit, parent, "Hide an app…", self._add_hidden).grid(
            sticky="w", pady=(self.px(10), self.px(16))
        )

    def _pin_label(self, slot: dict) -> str:
        label = str(slot.get("label") or "").strip()
        exe = str(slot.get("exe") or "").strip()
        if label and exe:
            return f"{label}  ({exe})"
        return label or exe or "(pin)"

    def _changed_list(self) -> None:
        at = self._page.canvas.yview()[0]
        self._forget_pages()
        self._show_current_page()
        self.root.update_idletasks()
        self._page.canvas.yview_moveto(at)
        self.on_change()

    def _add_hidden(self) -> None:
        from .config import _normalize_exe_names

        picked = _pick_exe(self.root, self.kit)
        if picked:
            self._exclude_exes = _normalize_exe_names([*self._exclude_exes, picked])
            self._changed_list()

    def _remove_hidden(self, index: int) -> None:
        del self._exclude_exes[index]
        self._changed_list()

    def _add_pin(self) -> None:
        from tkinter import filedialog

        from .config import MAX_SLOTS
        from .windows_enum import slot_from_path

        picked = filedialog.askopenfilename(
            parent=self.root,
            title="Pin an app",
            filetypes=(
                ("Programs and shortcuts", "*.exe *.lnk"),
                ("Programs", "*.exe"),
                ("Shortcuts", "*.lnk"),
                ("All files", "*.*"),
            ),
        )
        if not picked:
            return
        slot = slot_from_path(picked)
        if not slot:
            self._say("Pick an .exe or a shortcut (.lnk).", bad=True)
            return
        exe = str(slot.get("exe") or "").lower()
        same = [s for s in self._pinned_slots if exe and str(s.get("exe") or "").lower() == exe]
        if same:
            same[0].update(slot)
        elif len(self._pinned_slots) >= MAX_SLOTS:
            self._say(f"The wheel keeps at most {MAX_SLOTS} pinned apps.", bad=True)
            return
        else:
            self._pinned_slots.append(slot)
        self._number_pins()
        self._changed_list()

    def _remove_pin(self, index: int) -> None:
        del self._pinned_slots[index]
        self._number_pins()
        self._changed_list()

    def _number_pins(self) -> None:
        for index, slot in enumerate(self._pinned_slots):
            slot["index"] = index

    # -- workspaces --------------------------------------------------------
    #
    # Edited as (workspace, name) pairs and written on Save. The wheel may save
    # another one while this window is open, so saving applies the renames and
    # removals to whatever the file holds then, rather than replacing it.

    def _build_workspaces(self, parent) -> None:
        from PIL import ImageTk

        tk, px, kit = self.tk, self.px, self.kit
        p = kit.palette
        page = parent["background"]
        self._heading(parent, "Saved")
        self._hint(
            parent,
            "To save one, arrange your windows, open the wheel, push past the "
            "workspaces slice at the bottom and choose Save this layout.",
        )
        theme = Theme.build(self.collect())
        self._maps: list = []
        for workspace, name in self._workspace_rows:
            row = tk.Frame(parent, background=page)
            row.grid(sticky="ew")
            row.columnconfigure(1, weight=1)
            art = workspaces.draw_map(theme, workspace.spots, px(208), px(128)).resize(
                (px(104), px(64))
            )
            picture = ImageTk.PhotoImage(art, master=self.root)
            self._maps.append(picture)
            tk.Label(row, image=picture, background=page, borderwidth=0).grid(
                row=0, column=0, rowspan=2, padx=(0, px(14)), pady=px(8)
            )
            tk.Entry(
                row,
                textvariable=name,
                font=kit.font(13.5),
                relief="flat",
                borderwidth=0,
                highlightthickness=1,
                highlightbackground=widgets.hex_of(p.line),
                highlightcolor=widgets.hex_of(p.accent),
                background=widgets.hex_of(p.raised),
                foreground=widgets.hex_of(p.text),
                insertbackground=widgets.hex_of(p.text),
                selectbackground=widgets.hex_of(p.accent),
                selectforeground=widgets.hex_of(p.on_accent),
            ).grid(row=0, column=1, sticky="sew", ipady=px(4))
            apps = ", ".join(dict.fromkeys(s.label or s.exe for s in workspace.spots))
            label = self._label(row, apps, 12, p.dim)
            label.grid(row=1, column=1, sticky="new", pady=(px(4), 0))
            label.bind(
                "<Configure>", lambda e, t=label: t.configure(wraplength=max(80, e.width - 4))
            )
            widgets.Button(
                kit, row, "Delete", lambda gone=workspace.id: self._delete_workspace(gone)
            ).grid(row=0, column=2, rowspan=2, padx=(px(14), 0))
            tk.Frame(row, height=1, background=widgets.hex_of(p.line)).grid(
                row=2, column=0, columnspan=3, sticky="ew"
            )
        if not self._workspace_rows:
            self._label(parent, "Nothing saved yet.", 13, p.dim).grid(sticky="w", pady=px(8))

    def _delete_workspace(self, gone: str) -> None:
        self._workspace_rows = [r for r in self._workspace_rows if r[0].id != gone]
        self._changed_list()

    def _reset_workspace_rows(self) -> None:
        self._workspace_rows = []
        for workspace in self._saved_workspaces:
            name = self.tk.StringVar(self.root, workspace.name)
            name.trace_add("write", lambda *_a: self._refresh())
            self._workspace_rows.append((workspace, name))

    def _workspaces_changed(self) -> bool:
        before = [(ws.id, ws.name) for ws in self._saved_workspaces]
        return before != [(ws.id, var.get().strip() or ws.name) for ws, var in self._workspace_rows]

    def _save_workspaces(self) -> bool:
        if not self._workspaces_changed():
            return True
        names = {ws.id: var.get().strip()[:48] for ws, var in self._workspace_rows}
        gone = {ws.id for ws in self._saved_workspaces} - set(names)
        now = [
            replace(ws, name=names.get(ws.id) or ws.name)
            for ws in workspaces.load()
            if ws.id not in gone
        ]
        if not workspaces.save(now):
            return False
        self._saved_workspaces = now
        self._reset_workspace_rows()
        self._forget_pages()
        return True

    # -- one page per screen -----------------------------------------------

    def _build_screens(self, parent) -> None:
        from . import win32_types as w

        tk, px, kit = self.tk, self.px, self.kit
        try:
            monitors = w.enumerate_monitors()
        except Exception:
            monitors = []
        if not monitors:
            self._label(parent, "No screens were found.", 13, kit.palette.dim).grid(sticky="w")
            return
        size = next(s for s in SETTINGS if s.key == "scale")
        spot = next(s for s in SETTINGS if s.key == "preview_position")
        current = self.collect()
        for number, (device, (left, top, right, bottom)) in enumerate(monitors, start=1):
            existing = self._overrides.get(device, {})
            main = " · main" if (left, top) == (0, 0) else ""
            enabled = tk.BooleanVar(self.root, bool(existing))
            scale = tk.DoubleVar(self.root, float(existing.get("scale", current.scale)))
            place = tk.StringVar(
                self.root,
                _label_for(spot, existing.get("preview_position", current.preview_position)),
            )
            self._heading(parent, f"Screen {number}")
            self._hint(parent, f"{right - left} × {bottom - top}{main}")
            box = tk.Frame(parent, background=parent["background"])
            box.grid(sticky="ew")
            box.columnconfigure(0, weight=1)
            readout = self._label(box, "", 13, kit.palette.dim)
            readout.configure(width=7, anchor="e")
            rest: list = []

            def apply(d=device, on=enabled, s=scale, at=place, out=readout, controls=rest) -> None:
                out.configure(text=format_percent(size, float(s.get())))
                for control in controls:
                    control.set_enabled(bool(on.get()))
                shadow = replace(self.cfg, monitor_overrides=copy.deepcopy(self._overrides))
                entry = (d, bool(on.get()), float(s.get()), _value_for(spot, at.get()))
                apply_monitor_overrides(shadow, [entry])
                self._overrides = shadow.monitor_overrides
                self.on_change()

            def line(row: int, text: str, control, after=None) -> None:
                self._label(box, text, 13.5).grid(row=row, column=0, sticky="w", pady=px(8))
                control.grid(row=row, column=1, columnspan=1 if after else 2, sticky="e")
                if after is not None:
                    after.grid(row=row, column=2, sticky="e")

            line(0, "Give this screen its own settings", widgets.Toggle(kit, box, enabled, apply))
            slider = widgets.Slider(
                kit, box, scale, size.low, size.high, size.step, apply, width=170
            )
            line(1, "Wheel size", slider, readout)
            where = widgets.ScreenSpot(kit, box, place, spot.choices, apply)
            line(2, "Where the picture goes", where)
            rest += [slider, where]
            for control in rest:
                control.set_enabled(bool(existing))
            readout.configure(text=format_percent(size, float(scale.get())))

    # -- values ------------------------------------------------------------

    def _load(self, cfg: Config) -> None:
        current = values_from(cfg)
        for setting in SETTINGS:
            if setting.key in current:
                value = current[setting.key]
                self.vars[setting.key].set(
                    _label_for(setting, value) if setting.choices else value
                )
        self._exclude_exes = list(cfg.exclude_exes)
        self._pinned_slots = [dict(slot) for slot in cfg.slots]
        self._overrides = copy.deepcopy(cfg.monitor_overrides)

    def collect(self) -> Config:
        values: dict[str, Any] = {}
        for setting in SETTINGS:
            if setting.key in CONFIG_KEYS:
                value = self.vars[setting.key].get()
                values[setting.key] = _value_for(setting, value) if setting.choices else value
        cfg = config_with(self.cfg, values)
        cfg.exclude_exes = list(self._exclude_exes)
        cfg.slots = [dict(slot) for slot in self._pinned_slots]
        cfg.monitor_overrides = copy.deepcopy(self._overrides)
        cfg.clamp()
        return cfg

    @property
    def dirty(self) -> bool:
        """Whether saving now would change anything."""
        if bool(self._autostart.get()) != self._autostart_was or self._workspaces_changed():
            return True
        before = replace(self.cfg)
        before.clamp()
        return self.collect() != before

    # -- keeping the screen true -------------------------------------------

    def _refresh(self) -> None:
        cfg = self.collect()
        dirty = self.dirty
        self._save.set_enabled(dirty)
        self._discard.set_enabled(dirty)
        self._say("Unsaved changes" if dirty else "")
        self._refresh_blocked()
        rows = cheatsheet(cfg)
        if rows != self._keys_shown:
            self._keys_shown = rows
            for child in self._keys.winfo_children():
                child.destroy()
            for row, (keys, meaning) in enumerate(rows):
                self._label(self._keys, keys, 12.5, family=self.kit.strong).grid(
                    row=row, column=0, sticky="w", pady=self.px(4), padx=(0, self.px(18))
                )
                self._label(self._keys, meaning, 12.5, self.kit.palette.dim).grid(
                    row=row, column=1, sticky="w"
                )

    def _refresh_blocked(self) -> None:
        values = values_from(self.collect())
        p = self.kit.palette
        for key, row in self._rows.items():
            setting, reason = row["setting"], blocked(key, values)
            row["control"].set_enabled(not reason)
            row["name"].configure(foreground=widgets.hex_of(p.faint if reason else p.text))
            text = reason or setting.hint
            if key == "accent" and not text:
                chosen = str(self.vars[key].get())
                text = "Follows Windows" if chosen == "system" else chosen.upper()
            if text:
                row["hint"].configure(text=text)
                row["hint"].grid(row=1, column=0, sticky="ew", pady=(self.px(2), 0))
            else:
                row["hint"].grid_forget()
            if row["readout"] is not None:
                row["readout"].configure(
                    text=format_percent(setting, float(self.vars[key].get()))
                )

    def _say(self, text: str, *, bad: bool = False, good: bool = False) -> None:
        p = self.kit.palette
        colour = p.bad if bad else p.good if good else p.dim
        self.status.configure(text=text, foreground=widgets.hex_of(colour))

    # -- events ------------------------------------------------------------

    def on_change(self) -> None:
        cfg = self.collect()
        if (cfg.theme, cfg.accent) != self._look:
            at = self._page.canvas.yview()[0]
            self._build()
            self.root.update_idletasks()
            self._page.canvas.yview_moveto(at)
        else:
            self._refresh()
        self.pump.request(cfg)

    def _on_search(self) -> None:
        self._show_current_page()

    def _on_escape(self, _event=None) -> None:
        if self._query.get():
            self._query.set("")
        else:
            self.on_cancel()

    def _on_wheel(self, event) -> None:
        # Dialogs of ours bubble up to here too, and have their own lists.
        if event.widget.winfo_toplevel() is self.root:
            self._page.wheel(event.delta)

    def _on_focus(self, event) -> None:
        page = self._page
        if page is not None and str(event.widget).startswith(str(page.body)):
            page.reveal(event.widget)

    def on_pick_colour(self) -> None:
        from tkinter import colorchooser

        current = str(self.vars["accent"].get())
        chosen = colorchooser.askcolor(
            color=current if current != "system" else "#4a9eff",
            parent=self.root,
            title="Highlight colour",
        )
        if chosen and chosen[1]:
            self.vars["accent"].set(str(chosen[1]))
            self.on_change()

    def on_capture_hotkey(self, setting: Setting) -> None:
        """Listen for the next key chord or mouse side-button."""
        from . import win32_types as w
        from .hotkey import parse_hotkey

        caps = self._rows[setting.key]["control"]
        if caps.waiting:
            return
        caps.waiting = True
        caps.paint()
        self._say("Hold Ctrl, Alt or Shift and press a key, or use a side mouse button. Esc cancels.")
        self.root.update()
        try:
            captured = _capture_hotkey(timeout_s=6.0)
        finally:
            caps.waiting = False
            caps.paint()
        if captured is None:
            self._refresh()
            self._say("No shortcut was pressed.")
            return
        if captured.kind == "key" and captured.code == w.VK_ESCAPE:
            self._refresh()
            return
        self.vars[setting.key].set(captured.text())
        self.on_change()
        self._say(f"{setting.label}: {parse_hotkey(captured.text()).label()}. Save to use it.")

    def on_reset(self) -> None:
        self._load(Config())
        self._forget_pages()
        self._show_current_page()
        self.on_change()
        if self.dirty:
            self._say("Defaults are back. Save to keep them.")

    def on_discard(self) -> None:
        self._load(self.cfg)
        self._reset_workspace_rows()
        self._autostart.set(self._autostart_was)
        self._forget_pages()
        self._show_current_page()
        self.on_change()

    def on_save(self) -> None:
        cfg = self.collect()
        if not cfg.save() or not self._save_workspaces():
            self._say(f"Could not write to {config_path().parent}", bad=True)
            return
        if self.page_name == "Workspaces":
            self._show_current_page()
        _set_autostart(bool(self._autostart.get()))
        self._autostart_was = bool(self._autostart.get())
        self.cfg = cfg
        self.saved = True
        self._refresh()
        self._say("Saved. Fun Tab picks it up by itself.", good=True)

    def on_cancel(self) -> None:
        self._stop_window()

    def _stop_window(self) -> None:
        self.pump.stop()
        poll_id = getattr(self, "_poll_id", None)
        if poll_id is not None:
            try:
                self.root.after_cancel(poll_id)
            except Exception:
                pass
        self.root.destroy()

    # -- preview -----------------------------------------------------------

    def _fit_preview(self, event) -> None:
        width = max(self.px(240), event.width)
        fit = (width, max(1, width * 9 // 16))
        if fit != self.pump.fit:
            self.pump.fit = fit
            self.pump.request(self.collect())

    def _poll_preview(self) -> None:
        image = None
        try:
            while True:
                image = self.pump.out.get_nowait()
        except queue.Empty:
            pass
        if image is not None:
            self._show(image)
        if self.root.winfo_exists():
            self._poll_id = self.root.after(40, self._poll_preview)

    def _show(self, image) -> None:
        from PIL import Image, ImageDraw, ImageTk

        # Rounded like everything else in the window.
        mask = Image.new("L", (image.width * 2, image.height * 2), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, mask.width - 1, mask.height - 1), self.px(10) * 2, fill=255
        )
        sheet = Image.new("RGB", image.size, self.kit.palette.page)
        sheet.paste(image.convert("RGB"), (0, 0), mask.resize(image.size, Image.Resampling.LANCZOS))
        self._image_ref = ImageTk.PhotoImage(sheet, master=self.root)
        self.preview.configure(image=self._image_ref)

    def run(self) -> bool:
        self.root.mainloop()
        return self.saved


class _Group:
    """Several controls that are placed and switched off as one."""

    def __init__(self, frame) -> None:
        self.widget = frame
        self.controls: list = []

    def grid(self, **options) -> None:
        self.widget.grid(**options)

    def set_enabled(self, enabled: bool) -> None:
        for control in self.controls:
            control.set_enabled(enabled)


def _capture_hotkey(timeout_s: float = 6.0):
    """Block briefly waiting for a key or mouse-4/5 press. Returns a Hotkey."""
    import time

    from . import win32_types as w
    from .hotkey import Hotkey, MOUSE4, MOUSE5

    result: list = []
    kb_hook = None
    mouse_hook = None
    kb_proc = None
    mouse_proc = None

    def mods() -> tuple[bool, bool, bool, bool]:
        return (
            bool(w.user32.GetAsyncKeyState(w.VK_CONTROL) & 0x8000),
            bool(w.user32.GetAsyncKeyState(w.VK_MENU) & 0x8000),
            bool(w.user32.GetAsyncKeyState(w.VK_SHIFT) & 0x8000),
            bool(
                (w.user32.GetAsyncKeyState(w.VK_LWIN) & 0x8000)
                or (w.user32.GetAsyncKeyState(w.VK_RWIN) & 0x8000)
            ),
        )

    @w.HOOKPROC
    def on_key(n_code, wparam, lparam):
        if n_code == 0 and wparam in (w.WM_KEYDOWN, w.WM_SYSKEYDOWN) and not result:
            info = ctypes.cast(lparam, ctypes.POINTER(w.KBDLLHOOKSTRUCT)).contents
            vk = int(info.vkCode)
            if vk in (
                w.VK_CONTROL,
                w.VK_LCONTROL,
                w.VK_RCONTROL,
                w.VK_SHIFT,
                w.VK_LSHIFT,
                w.VK_RSHIFT,
                w.VK_MENU,
                w.VK_LMENU,
                w.VK_RMENU,
                w.VK_LWIN,
                w.VK_RWIN,
            ):
                return w.user32.CallNextHookEx(kb_hook, n_code, wparam, lparam)
            ctrl, alt, shift, win_key = mods()
            # A bare key with no modifier would be swallowed everywhere once
            # saved — Escape is exempt since it cancels the capture instead of
            # becoming the shortcut. Anything else needs a modifier held, so
            # a key pressed without one just falls through to whatever the
            # user is actually doing and capture keeps listening.
            if not (ctrl or alt or shift or win_key) and vk != w.VK_ESCAPE:
                return w.user32.CallNextHookEx(kb_hook, n_code, wparam, lparam)
            # The trigger key itself may still report as held — ignore that.
            result.append(
                Hotkey(ctrl=ctrl, alt=alt, shift=shift, win=win_key, kind="key", code=vk)
            )
            return 1
        return w.user32.CallNextHookEx(kb_hook, n_code, wparam, lparam)

    @w.HOOKPROC
    def on_mouse(n_code, wparam, lparam):
        if n_code == 0 and wparam in (w.WM_XBUTTONDOWN, w.WM_XBUTTONDBLCLK) and not result:
            info = ctypes.cast(lparam, ctypes.POINTER(w.MSLLHOOKSTRUCT)).contents
            button = int((info.mouseData >> 16) & 0xFFFF)
            if button in (MOUSE4, MOUSE5):
                ctrl, alt, shift, win_key = mods()
                result.append(
                    Hotkey(
                        ctrl=ctrl,
                        alt=alt,
                        shift=shift,
                        win=win_key,
                        kind="mouse",
                        code=button,
                    )
                )
                return 1
        return w.user32.CallNextHookEx(mouse_hook, n_code, wparam, lparam)

    kb_proc = on_key
    mouse_proc = on_mouse
    try:
        kb_hook = w.user32.SetWindowsHookExW(w.WH_KEYBOARD_LL, kb_proc, None, 0)
        mouse_hook = w.user32.SetWindowsHookExW(w.WH_MOUSE_LL, mouse_proc, None, 0)
        deadline = time.perf_counter() + timeout_s
        msg = w.MSG()
        while not result and time.perf_counter() < deadline:
            # Peek so the hooks run without freezing the machine for 6s.
            while w.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                w.user32.TranslateMessage(ctypes.byref(msg))
                w.user32.DispatchMessageW(ctypes.byref(msg))
            time.sleep(0.01)
    finally:
        if mouse_hook:
            w.user32.UnhookWindowsHookEx(mouse_hook)
        if kb_hook:
            w.user32.UnhookWindowsHookEx(kb_hook)

    return result[0] if result else None


def apply_monitor_overrides(
    cfg: Config, entries: list[tuple[str, bool, float, str]]
) -> None:
    """Pure: write (or clear) each monitor's override on ``cfg``.

    Pulled out of the dialog itself so the actual decision — override vs. use
    the main setting — is testable without a display, the same way the rest
    of this window's Tk-to-Config mapping is.
    """
    for device, enabled, scale, preview_position in entries:
        if enabled:
            cfg.set_monitor_override(device, scale=scale, preview_position=preview_position)
        else:
            cfg.set_monitor_override(device, scale=None, preview_position=None)


def _pick_exe(parent, kit) -> str:
    """Ask for an executable, offering the apps that are open right now."""
    from .config import _normalize_exe_names
    from .windows_enum import enumerate_windows

    choices: dict[str, str] = {}
    try:
        for app in enumerate_windows():
            name = app.exe_name.lower()
            if name:
                choices.setdefault(name, f"{app.app_name or name}  ({name})")
    except Exception:
        choices = {}
    names = sorted(choices, key=lambda name: choices[name].lower())

    tk, px, p = kit.tk, kit.px, kit.palette
    page, raised, ink = (widgets.hex_of(c) for c in (p.page, p.raised, p.text))
    accent, on_accent = widgets.hex_of(p.accent), widgets.hex_of(p.on_accent)
    result: list[str] = []
    dialog = tk.Toplevel(parent, background=page, padx=px(20), pady=px(18))
    dialog.withdraw()
    dialog.title("Hide an app")
    dialog.transient(parent)
    dialog.resizable(False, False)

    def label(text: str) -> None:
        tk.Label(
            dialog, text=text, font=kit.font(13), foreground=ink, background=page, anchor="w"
        ).pack(fill="x", pady=(0, px(6)))

    look = dict(
        font=kit.font(13),
        background=raised,
        foreground=ink,
        selectbackground=accent,
        selectforeground=on_accent,
        relief="flat",
        borderwidth=0,
        highlightthickness=1,
        highlightbackground=widgets.hex_of(p.line),
        highlightcolor=accent,
    )
    box = None
    if names:
        label("Apps that are open now")
        box = tk.Listbox(
            dialog, height=min(10, len(names)), width=46, activestyle="none",
            exportselection=False, **look,
        )
        for name in names:
            box.insert("end", "  " + choices[name])
        box.pack(fill="x", pady=(0, px(14)))
    label("Or type its file name, such as chrome.exe")
    typed = tk.Entry(dialog, width=40, insertbackground=ink, **look)
    typed.pack(fill="x", ipady=px(6), pady=(0, px(16)))

    def accept(_event=None) -> None:
        written = _normalize_exe_names([typed.get()])
        chosen = box.curselection() if box is not None else ()
        if written:
            result.append(written[0])
        elif chosen:
            result.append(names[int(chosen[0])])
        dialog.destroy()

    row = tk.Frame(dialog, background=page)
    row.pack(fill="x")
    widgets.Button(kit, row, "Hide it", accept, solid=True).widget.pack(side="right")
    widgets.Button(kit, row, "Cancel", dialog.destroy).widget.pack(side="right", padx=(0, px(8)))
    if box is not None:
        box.bind("<Double-Button-1>", accept)
    typed.bind("<Return>", accept)
    dialog.bind("<Escape>", lambda _e: dialog.destroy())
    dialog.update_idletasks()
    x = parent.winfo_rootx() + (parent.winfo_width() - dialog.winfo_reqwidth()) // 2
    y = parent.winfo_rooty() + (parent.winfo_height() - dialog.winfo_reqheight()) // 3
    dialog.geometry(f"+{max(0, x)}+{max(0, y)}")
    dialog.deiconify()
    widgets.dark_title_bar(dialog, p)
    typed.focus_set()
    dialog.grab_set()
    parent.wait_window(dialog)
    return result[0] if result else ""


def _label_for(setting: Setting, value: Any) -> str:
    for candidate, label in setting.choices:
        if candidate == value:
            return label
    return setting.choices[0][1] if setting.choices else str(value)


def _value_for(setting: Setting, label: str) -> Any:
    for value, candidate in setting.choices:
        if candidate == label:
            return value
    return setting.choices[0][0] if setting.choices else label


def _autostart_enabled() -> bool:
    try:
        from . import autostart

        return bool(autostart.is_enabled())
    except Exception:
        return False


def _set_autostart(enabled: bool) -> None:
    try:
        from . import autostart

        if bool(autostart.is_enabled()) != enabled:
            autostart.toggle()
    except Exception:
        pass


def _gather_scene():
    """Screenshot and window list for the preview, before any of our UI exists."""
    from PIL import ImageGrab

    from . import win32_types as w
    from .preview import ScenePreview, _demo_apps
    from .windows_enum import enumerate_windows

    w.enable_dpi_awareness()

    point = w.POINT()
    w.user32.GetCursorPos(ctypes.byref(point))
    monitor = w.user32.MonitorFromPoint(point, w.MONITOR_DEFAULTTONEAREST)
    dpi = w.monitor_dpi(monitor)

    try:
        apps = enumerate_windows()
    except Exception:
        apps = []
    if len(apps) < 3:
        apps = (apps + _demo_apps(6))[:6]

    desktop = ImageGrab.grab()
    origin = (int(point.x), int(point.y))
    if not (0 <= origin[0] < desktop.width and 0 <= origin[1] < desktop.height):
        origin = (desktop.width * 3 // 4, desktop.height * 3 // 4)

    scene = ScenePreview(desktop, apps[:12], dpi=dpi, origin=origin)
    return scene, dpi


def _demo_scene():
    """Same window, but a fake desktop — nothing personal ends up in a screenshot."""
    from . import win32_types as w
    from .preview import demo_scene

    w.enable_dpi_awareness()
    return demo_scene(dpi=96), 96


def _save_screenshot(window: SettingsWindow, dest) -> int:
    """Print the settings window itself, not the desktop underneath it."""
    import time
    from pathlib import Path

    from . import win32_types as w
    from .windows_enum import _print_window_to_image

    dest = Path(dest)
    window.root.lift()
    try:
        window.root.attributes("-topmost", True)
    except Exception:
        pass

    deadline = time.perf_counter() + 4.0
    while time.perf_counter() < deadline:
        window.root.update()
        if window._image_ref is not None:
            break
        time.sleep(0.02)
    window.root.update_idletasks()
    time.sleep(0.2)
    window.root.update()

    hwnd = w.user32.FindWindowW(None, WINDOW_TITLE) or int(window.root.winfo_id())
    rect = w.RECT()
    if not w.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        print("Could not locate the settings window", file=sys.stderr)
        window.on_cancel()
        return 1
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    image = _print_window_to_image(hwnd, width, height)
    if image is None:
        from PIL import ImageGrab

        image = ImageGrab.grab(bbox=(rect.left, rect.top, rect.right, rect.bottom))
    window.on_cancel()
    if image is None:
        print("Could not capture the settings window", file=sys.stderr)
        return 1
    dest.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(dest)
    print(f"Wrote {dest}")
    return 0


def _own_taskbar_button() -> None:
    """Show Fun Tab's logo on the taskbar rather than Python's.

    Without an identity of its own the window is grouped under whatever
    program is running it, icon included. Has to happen before any window.
    """
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            ctypes.c_wchar_p(APP_ID)
        )
    except Exception:
        pass


def main() -> int:
    _own_taskbar_button()
    args = sys.argv[1:]
    flags = set(args)
    screenshot = None
    for i, arg in enumerate(args):
        if arg.startswith("--screenshot="):
            screenshot = arg.split("=", 1)[1]
        elif arg == "--screenshot":
            nxt = args[i + 1] if i + 1 < len(args) and not args[i + 1].startswith("-") else None
            screenshot = nxt or "assets/settings-window.png"

    try:
        if screenshot or "--demo" in flags:
            scene, dpi = _demo_scene()
        else:
            scene, dpi = _gather_scene()
    except Exception as exc:  # pragma: no cover - depends on the display
        print(f"Could not prepare the preview: {exc}", file=sys.stderr)
        return 1

    cfg = Config() if screenshot else Config.load()
    window = SettingsWindow(cfg, scene, dpi=dpi, workspaces_on_disk=not screenshot)
    if screenshot:
        return _save_screenshot(window, screenshot)
    window.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
