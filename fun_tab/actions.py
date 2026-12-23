"""The action ring: what each app can do without being switched to first.

`build` decides what to offer and is pure. Anything slow to find out — which
apps are making sound, which files were opened lately — is gathered by `Extras`
on its own thread when the wheel opens, so the ring never waits for it.
"""

from __future__ import annotations

import ctypes
import os
import queue
import threading
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import audio
from . import win32_types as w
from .windows_enum import AppWindow, launch_target
from .workspaces import HOSTS

MAX_RECENT = 2


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    glyph: str  # in the Windows icon font
    value: object = ""


def _key(title: str, glyph: str, chord: str) -> Action:
    return Action("keys", title, glyph, chord)


def _media(title: str, glyph: str, command: int) -> Action:
    return Action("media", title, glyph, command)


_PLUS, _MASK, _MIC, _SEARCH = "\ue710", "\ue727", "\ue720", "\ue721"
_BROWSER = (
    _key("New tab", _PLUS, "ctrl+t"),
    _key("Private window", _MASK, "ctrl+shift+n"),
)
_FIREFOX = (_BROWSER[0], _key("Private window", _MASK, "ctrl+shift+p"))
_EDITOR = (
    _key("New file", _PLUS, "ctrl+n"),
    _key("Command palette", _SEARCH, "ctrl+shift+p"),
)
_PLAYER = (
    _media("Previous track", "\ue892", 12),
    _media("Play or pause", "\ue768", 14),
    _media("Next track", "\ue893", 11),
)
_CALLS = (_key("Mute microphone", _MIC, "ctrl+shift+m"),)

# Only shortcuts the apps ship with. The ones that press keys switch to the
# window first, because that is the only place a shortcut can be sent.
APP_ACTIONS: dict[str, tuple[Action, ...]] = {
    **dict.fromkeys(("chrome.exe", "msedge.exe", "brave.exe", "vivaldi.exe"), _BROWSER),
    **dict.fromkeys(("firefox.exe", "zen.exe", "librewolf.exe"), _FIREFOX),
    **dict.fromkeys(("code.exe", "cursor.exe", "vscodium.exe"), _EDITOR),
    **dict.fromkeys(("spotify.exe", "vlc.exe", "foobar2000.exe"), _PLAYER),
    **dict.fromkeys(("discord.exe", "ms-teams.exe"), _CALLS),
    "explorer.exe": (_key("New tab", _PLUS, "ctrl+t"),),
    "windowsterminal.exe": (_key("New tab", _PLUS, "ctrl+shift+t"),),
    "notepad.exe": (_key("New tab", _PLUS, "ctrl+t"),),
}


def build(
    app: AppWindow,
    *,
    muted: Optional[bool] = None,
    recent: Iterable[str] = (),
    topmost: bool = False,
    screens: int = 1,
    can_close: bool = True,
) -> list[Action]:
    """The ring for one window, clockwise. ``muted`` is None if it makes no sound."""
    ring: list[Action] = []
    if app.hwnd:
        ring.append(Action("left", "Left half of the screen", "\ue90c"))
        ring.append(Action("right", "Right half of the screen", "\ue90d"))
        ring.append(
            Action("untop" if topmost else "top", "Stop keeping on top" if topmost else "Keep on top",
                   "\ue74b" if topmost else "\ue74a")
        )  # fmt: skip
        if screens > 1:
            ring.append(Action("screen", "Move to the next screen", "\ue7f4"))
    if muted is not None:
        ring.append(
            Action("unmute", "Unmute", "\ue74f") if muted else Action("mute", "Mute", "\ue767")
        )
    for path in list(recent)[:MAX_RECENT]:
        ring.append(Action("file", os.path.basename(path.rstrip("\\/")) or path, "\ue8a5", path))
    # A shortcut or media key needs a window to go to.
    own = APP_ACTIONS.get(app.exe_name.lower(), ()) if app.hwnd else ()
    ring += own
    startable = app.exe_name.lower() not in HOSTS or app.aumid
    if own != _PLAYER and (app.launch or (startable and launch_target(app))):
        ring.append(Action("launch", "New window" if app.hwnd else "Start", "\ue8a7"))
    if app.hwnd:
        ring.append(Action("minimise", "Minimise", "\ue921"))
    ring.append(
        Action("pin", "Unpin from the wheel", "\ue77a")
        if app.is_pinned
        else Action("pin", "Pin to the wheel", "\ue718")
    )
    ring.append(Action("hide", "Hide from the wheel", "\ued1a"))
    if app.hwnd and can_close:
        ring.append(Action("close", "Close window", "\ue8bb"))
    return ring


# -- finding things out ---------------------------------------------------------

_shlwapi = ctypes.WinDLL("shlwapi")
_shlwapi.AssocQueryStringW.argtypes = [
    wintypes.DWORD, ctypes.c_int, wintypes.LPCWSTR, wintypes.LPCWSTR,
    wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
]  # fmt: skip
_shlwapi.AssocQueryStringW.restype = ctypes.c_long
# Opening one of these runs it, which "recent file" does not suggest.
_PROGRAMS = {
    ".exe", ".bat", ".cmd", ".com", ".msi", ".ps1", ".vbs", ".js", ".jse", ".wsf",
    ".scr", ".reg", ".lnk", ".url", ".hta", ".cpl", ".pif",
}  # fmt: skip


def _opens_with(extension: str) -> str:
    """The program Windows opens a kind of file with, as an executable name."""
    size = wintypes.DWORD(1024)
    text = ctypes.create_unicode_buffer(size.value)
    if _shlwapi.AssocQueryStringW(0, 2, extension, "open", text, ctypes.byref(size)) != 0:
        return ""
    return os.path.basename(text.value).lower()


_targets: dict[tuple[str, float], str] = {}  # what each shortcut points at


def recent_files(folder: Optional[Path] = None, limit: int = 60) -> dict[str, list[str]]:
    """Lately opened files, grouped by the app that opens them, newest first."""
    if folder is None:
        folder = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Recent"
    try:
        links = sorted(
            ((e.stat().st_mtime, e.path) for e in os.scandir(folder) if e.name.endswith(".lnk")),
            reverse=True,
        )[:limit]
    except OSError:
        return {}
    found: dict[str, list[str]] = {}
    programs: dict[str, str] = {}
    for gone in set(_targets) - {(link, when) for when, link in links}:
        del _targets[gone]
    for when, link in links:
        path = _targets.get((link, when))
        if path is None:  # tens of milliseconds each, so only ever once
            path = _targets[(link, when)] = w.resolve_shortcut(link)
        # A network path can take seconds to say that it is not there.
        if not path or path.startswith("\\\\") or not os.path.exists(path):
            continue
        if os.path.isdir(path):
            app = "explorer.exe"
        else:
            extension = os.path.splitext(path)[1].lower()
            if not extension or extension in _PROGRAMS:
                continue
            if extension not in programs:
                programs[extension] = _opens_with(extension)
            app = programs[extension]
        listed = found.setdefault(app, [])
        if app and path not in listed and len(listed) < MAX_RECENT:
            listed.append(path)
    found.pop("", None)
    return found


@dataclass
class Extras:
    """What the ring knows about apps beyond their windows, kept fresh off-thread."""

    muted: dict[str, bool] = field(default_factory=dict)
    recent: dict[str, list[str]] = field(default_factory=dict)
    _jobs: queue.Queue = field(default_factory=queue.Queue)
    _thread: Optional[threading.Thread] = None

    def _ask(self, job) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._work, name="fun-tab-extras", daemon=True)
            self._thread.start()
        self._jobs.put(job)

    def refresh(self, *, recent: bool) -> None:
        if not recent:
            self.recent = {}
        if self._jobs.empty():
            self._ask(("look", recent))

    def set_muted(self, exe: str, muted: bool) -> None:
        self._ask(("mute", (exe, muted)))

    def _work(self) -> None:
        while True:
            kind, value = self._jobs.get()
            try:
                if kind == "mute":
                    audio.set_muted(value[0], value[1], w.process_image_path)
                else:
                    self.muted = audio.muted_apps(w.process_image_path)
                    if value:
                        self.recent = recent_files()
            except Exception:
                pass  # the ring simply offers less


# -- doing things -----------------------------------------------------------------

_WM_APPCOMMAND = 0x0319


def media_command(hwnd: int, command: int) -> None:
    """A media key for one window, which works without switching to it."""
    w.user32.PostMessageW(hwnd, _WM_APPCOMMAND, hwnd, command << 16)


def is_topmost(hwnd: int) -> bool:
    return bool(hwnd) and bool(int(w.user32.GetWindowLongW(hwnd, -20)) & 0x8)


def modifiers_down() -> bool:
    return any(
        w.user32.GetAsyncKeyState(vk) & 0x8000
        for vk in (w.VK_MENU, w.VK_CONTROL, w.VK_SHIFT, w.VK_LWIN, w.VK_RWIN)
    )


def press(chord: str) -> None:
    """Type a shortcut into whatever has the keyboard."""
    from .hotkey import parse_hotkey

    hotkey = parse_hotkey(chord)
    held = [
        vk
        for on, vk in (
            (hotkey.ctrl, w.VK_CONTROL),
            (hotkey.shift, w.VK_SHIFT),
            (hotkey.alt, w.VK_MENU),
        )
        if on
    ]
    for vk in (*held, hotkey.code):
        w.user32.keybd_event(vk, 0, 0, None)
    for vk in (hotkey.code, *reversed(held)):
        w.user32.keybd_event(vk, 0, w.KEYEVENTF_KEYUP, None)
