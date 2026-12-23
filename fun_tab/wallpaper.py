"""The desktop wallpaper as Windows shows it on one monitor.

Read from the image file rather than the screen: the wallpaper is usually
hidden behind windows, and the file can be prepared long before it is needed.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from pathlib import Path
from typing import NamedTuple, Optional

from PIL import Image

from . import win32_types as w

CENTER, TILE, STRETCH, FIT, FILL, SPAN = range(6)

_CLSID = "{C2CF3110-460E-4FC1-B9D0-8A1C0C9CC4BD}"
_IID = "{B92B56A9-8B55-4E14-9A89-0199BBB6F93B}"

Rect = tuple[int, int, int, int]


class Source(NamedTuple):
    """Which picture, and how it is laid out. Equal sources look the same."""

    path: str
    stamp: float
    position: int
    colour: tuple[int, int, int]
    # The whole desktop, for a picture spanned across every monitor.
    desktop: Rect


def current(rect: Rect) -> Optional[Source]:
    """What is behind the windows on the monitor at ``rect``, if a picture is."""
    try:
        path, position, colour = _ask_shell(rect)
    except OSError:
        path, position, colour = "", FILL, (0, 0, 0)
    # The shell's own copy covers wallpapers whose original has since gone.
    copy = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Themes/TranscodedWallpaper"
    for candidate in (Path(path) if path else None, copy):
        try:
            if candidate is not None and candidate.is_file():
                stamp = candidate.stat().st_mtime
                return Source(str(candidate), stamp, position, colour, _desktop())
        except OSError:
            continue
    return None


def _desktop() -> Rect:
    x, y, width, height = (w.user32.GetSystemMetrics(i) for i in (76, 77, 78, 79))
    return (x, y, x + width, y + height)


def _ask_shell(rect: Rect) -> tuple[str, int, tuple[int, int, int]]:
    """Path, position and background colour from ``IDesktopWallpaper``."""
    ole32 = ctypes.OleDLL("ole32")
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    clsid, iid = ctypes.create_string_buffer(16), ctypes.create_string_buffer(16)
    ole32.CLSIDFromString(ctypes.c_wchar_p(_CLSID), clsid)
    ole32.CLSIDFromString(ctypes.c_wchar_p(_IID), iid)
    try:
        ole32.CoInitializeEx(None, 0)
        started = True
    except OSError:
        started = False  # this thread already has COM in another mode: fine
    shell = ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(clsid, None, 0x17, iid, ctypes.byref(shell))
        table = ctypes.cast(shell, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]

        def call(slot: int, *args, types):
            return ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[slot])(
                shell, *args
            )

        def text(slot: int, *args, types) -> str:
            out = ctypes.c_void_p()
            call(slot, *args, ctypes.byref(out), types=(*types, ctypes.c_void_p))
            try:
                return ctypes.wstring_at(out.value) if out.value else ""
            finally:
                ole32.CoTaskMemFree(out)

        try:
            count = wintypes.UINT()
            call(6, ctypes.byref(count), types=(ctypes.c_void_p,))
            monitor = None
            for index in range(count.value):
                name = text(5, index, types=(wintypes.UINT,))
                found = w.RECT()
                try:
                    call(7, name, ctypes.byref(found), types=(wintypes.LPCWSTR, ctypes.c_void_p))
                except OSError:
                    continue  # remembered, but not plugged in
                if (found.left, found.top) == tuple(rect[:2]):
                    monitor = name
                    break
            path = text(4, monitor, types=(wintypes.LPCWSTR,))
            position, colour = ctypes.c_int(FILL), wintypes.COLORREF()
            call(11, ctypes.byref(position), types=(ctypes.c_void_p,))
            call(9, ctypes.byref(colour), types=(ctypes.c_void_p,))
            c = colour.value
            return path, position.value, (c & 255, c >> 8 & 255, c >> 16 & 255)
        finally:
            ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(table[2])(shell)
    finally:
        if started:
            ole32.CoUninitialize()


def render(source: Source, rect: Rect, size: tuple[int, int]) -> Optional[Image.Image]:
    """The wallpaper on the monitor at ``rect``, drawn at ``size``."""
    try:
        with Image.open(source.path) as opened:
            opened.draft("RGB", size)  # lets JPEG skip detail nobody will see
            picture = opened.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    if source.position == SPAN:
        x, y, right, bottom = source.desktop
        zoom = size[0] / max(1, rect[2] - rect[0])
        whole = (max(1, round((right - x) * zoom)), max(1, round((bottom - y) * zoom)))
        left, top = round((rect[0] - x) * zoom), round((rect[1] - y) * zoom)
        spread = _place(picture, whole, FILL, source.colour)
        return spread.crop((left, top, left + size[0], top + size[1]))
    return _place(picture, size, source.position, source.colour)


def _place(picture: Image.Image, size, position: int, colour) -> Image.Image:
    if position == STRETCH:
        return picture.resize(size, Image.Resampling.BILINEAR)
    # Centred and tiled pictures are filled as well: once blurred, the exact
    # crop is not something anyone can see, and bars or seams would be.
    scales = (size[0] / picture.width, size[1] / picture.height)
    scale = min(scales) if position == FIT else max(scales)
    fitted = picture.resize(
        (max(1, round(picture.width * scale)), max(1, round(picture.height * scale))),
        Image.Resampling.BILINEAR,
    )
    sheet = Image.new("RGB", size, colour)
    sheet.paste(fitted, ((size[0] - fitted.width) // 2, (size[1] - fitted.height) // 2))
    return sheet
