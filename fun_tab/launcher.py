"""Installed apps, so the wheel can start something that is not open yet.

The Start menu's shortcuts are the index: they are already named the way people
think of their apps, and opening the shortcut keeps its arguments and working
directory. Nothing is recorded about what is searched for or started.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

from PIL import Image

from . import win32_types as w
from .privacy import excluded_exes
from .windows_enum import (
    AppWindow,
    _icon_from_exe,
    _placeholder_icon,
    _slot_icon,
    match_tier,
)

MAX_RESULTS = 6
REFRESH_AFTER = 600.0  # seconds; a scan is cheap but not free

# Start menu folders are full of shortcuts that are not apps.
_NOISE = re.compile(
    r"uninstall|d[ée]sinstall|readme|lisez|release notes|documentation|"
    r"\bmanuals?\b|\bhelp\b|website|site web|license|changelog",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Entry:
    name: str
    path: str
    exe_path: str = ""


def start_menu_dirs() -> list[Path]:
    tail = Path("Microsoft") / "Windows" / "Start Menu" / "Programs"
    roots = (os.environ.get("APPDATA"), os.environ.get("PROGRAMDATA"))
    return [Path(root) / tail for root in roots if root]


def scan(dirs: Iterable[Path]) -> list[Entry]:
    found: dict[str, Entry] = {}
    for base in dirs:
        for folder, _subdirs, files in os.walk(base):
            for file in files:
                stem, ext = os.path.splitext(file)
                if ext.lower() != ".lnk" or _NOISE.search(stem):
                    continue
                path = os.path.join(folder, file)
                target = w.resolve_shortcut(path)
                # Advertised and packaged shortcuts resolve to nothing, and
                # still start fine. One that names a document is not an app.
                target_ext = os.path.splitext(target)[1].lower()
                if target_ext not in ("", ".exe"):
                    continue
                exe = target if target_ext == ".exe" else ""
                found.setdefault(stem.casefold(), Entry(stem, path, exe))
    return sorted(found.values(), key=lambda e: e.name.casefold())


class AppIndex:
    """Scanned on a worker thread; a search only ever reads a finished list."""

    def __init__(self, dirs: Optional[Iterable[Path]] = None) -> None:
        self._dirs = list(dirs) if dirs is not None else None
        self._entries: list[Entry] = []
        self._icons: dict[str, Optional[Image.Image]] = {}
        self._scanned_at = 0.0
        self._thread: Optional[threading.Thread] = None

    def refresh(self) -> None:
        """Rescan in the background if the list is missing or old."""
        if self._thread is not None and self._thread.is_alive():
            return
        if self._scanned_at and time.monotonic() - self._scanned_at < REFRESH_AFTER:
            return
        self._thread = threading.Thread(
            target=self._scan, name="fun-tab-apps", daemon=True
        )
        self._thread.start()

    def _scan(self) -> None:
        try:
            dirs = self._dirs if self._dirs is not None else start_menu_dirs()
            self._entries = scan(dirs)
        except Exception:
            pass  # searching open windows still works without this
        self._scanned_at = time.monotonic()
        # Tens of milliseconds each, and a search runs on the keyboard hook's
        # thread, so they are all loaded here rather than when first shown.
        for entry in self._entries:
            if entry.path not in self._icons:
                try:
                    # The program's own icon first: a shortcut's has an arrow on it.
                    self._icons[entry.path] = _icon_from_exe(
                        entry.exe_path
                    ) or _slot_icon(entry.path, key=os.path.basename(entry.exe_path))
                except Exception:
                    self._icons[entry.path] = None
                time.sleep(0.01)  # stay out of the way of the UI thread

    def search(self, query: str, exclude_exes: Iterable[str] = ()) -> list[AppWindow]:
        """The best matches, as slices that start an app when chosen."""
        blocked = excluded_exes(list(exclude_exes))
        ranked: list[tuple[int, int, Entry]] = []
        for entry in self._entries:
            if os.path.basename(entry.exe_path).lower() in blocked:
                continue
            tier = match_tier(query, [entry.name], entry.name)
            if tier is not None:
                # A shorter name is the closer match: "Word" before "WordPad".
                ranked.append((tier, len(entry.name), entry))
        ranked.sort(key=lambda item: item[:2])
        return [self._slice(entry) for _tier, _length, entry in ranked[:MAX_RESULTS]]

    def _slice(self, entry: Entry) -> AppWindow:
        return AppWindow(
            hwnd=0,
            title=entry.name,
            class_name="",
            pid=0,
            icon=self._icons.get(entry.path) or _placeholder_icon(),
            exe_path=entry.exe_path,
            app_name=entry.name,
            launch=entry.path,
            running=False,
        )
