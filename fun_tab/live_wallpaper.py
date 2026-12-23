"""Animated wallpapers (Wallpaper Engine, Lively, …), still moving, behind Orbit.

Such an app parents its window into the shell's desktop window. Its frames
cannot be read back, they come out black, but the compositor can mirror the
desktop window like any other. Blurring that mirror is the compositor's job
too: an acrylic window laid over it, whose strength Windows does not let us set.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import NamedTuple, Optional

from . import win32_types as w
from .orbit import _ThumbProps

Rect = tuple[int, int, int, int]

# Our own handle on user32: the argument types below must not leak into the
# shared one.
_user32 = ctypes.WinDLL("user32")
_user32.FindWindowExW.argtypes = [
    wintypes.HWND,
    wintypes.HWND,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
]
_user32.FindWindowExW.restype = wintypes.HWND

_FLAGS = 0x1 | 0x2 | 0x4 | 0x8  # destination, source, opacity, visible


class Desktop(NamedTuple):
    """The shell window to mirror, and the part of it one monitor shows."""

    hwnd: int
    source: Rect


def _windows(parent: Optional[int], class_name: Optional[str] = None):
    child = _user32.FindWindowExW(parent, None, class_name, None)
    while child:
        yield int(child)
        child = _user32.FindWindowExW(parent, child, class_name, None)


def _rect(hwnd: int) -> Rect:
    rect = w.RECT()
    w.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return (rect.left, rect.top, rect.right, rect.bottom)


def _pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    w.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def covers(window: Rect, monitor: Rect) -> bool:
    """Whether a wallpaper window fills a monitor, give or take a rounding."""
    return (
        window[0] <= monitor[0] + 2
        and window[1] <= monitor[1] + 2
        and window[2] >= monitor[2] - 2
        and window[3] >= monitor[3] - 2
    )


def find(monitor: Rect) -> Optional[Desktop]:
    """The desktop to mirror, if another program is drawing on it there.

    Recent Windows 11 keeps the wallpaper's ``WorkerW`` inside ``Progman``;
    everything before had it as a top-level window of its own.
    """
    for shell in (*_windows(None, "Progman"), *_windows(None, "WorkerW")):
        if not w.user32.IsWindowVisible(shell):
            continue
        owner = _pid(shell)
        for layer in (shell, *_windows(shell, "WorkerW")):
            for child in _windows(layer):
                if (
                    w.user32.IsWindowVisible(child)
                    and _pid(child) != owner
                    and covers(_rect(child), monitor)
                ):
                    x, y = _rect(shell)[:2]
                    return Desktop(
                        shell,
                        (monitor[0] - x, monitor[1] - y, monitor[2] - x, monitor[3] - y),
                    )
    return None


def blur_available() -> bool:
    """Whether Windows will blur right now: it stops on battery saver, or if
    transparency effects are switched off, and shows a flat colour instead."""
    if w.SetWindowCompositionAttribute is None:
        return False
    try:
        import winreg

        path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
            if not winreg.QueryValueEx(key, "EnableTransparency")[0]:
                return False
    except OSError:
        pass
    status = (ctypes.c_ubyte * 12)()
    if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
        return status[3] != 1  # SystemStatusFlag: battery saver
    return True


def tint(base: tuple[int, int, int], darkness: float) -> tuple[int, int, int, float]:
    """The acrylic tint for a "How dark" setting of 0..1.

    Acrylic pulls the picture's brightness towards the tint's own, almost
    whatever the tint's strength. So it is the colour that has to get lighter
    for the wallpaper to, and a near-black one would hide it completely.
    """
    lift = (1.0 - max(0.0, min(1.0, darkness))) * 0.38
    red, green, blue = (round(c + (255 - c) * lift) for c in base)
    return (red, green, blue, 0.2)


def set_blur(hwnd: int, tint: Optional[tuple[int, int, int, float]]) -> bool:
    """Make a window acrylic with an RGB tint of the given strength, or plain."""
    if w.SetWindowCompositionAttribute is None:
        return False
    policy = w.ACCENTPOLICY()
    if tint is not None:
        red, green, blue, strength = tint
        # A tint of exactly nothing turns the effect off altogether.
        amount = max(1, min(255, round(strength * 255)))
        policy.AccentState = w.ACCENT_ENABLE_ACRYLICBLURBEHIND
        policy.AccentFlags = 2
        policy.GradientColor = amount << 24 | blue << 16 | green << 8 | red
    data = w.WINDOWCOMPOSITIONATTRIBDATA()
    data.Attribute = w.WCA_ACCENT_POLICY
    data.Data = ctypes.cast(ctypes.pointer(policy), ctypes.c_void_p)
    data.SizeOfData = ctypes.sizeof(policy)
    return bool(w.SetWindowCompositionAttribute(hwnd, ctypes.byref(data)))


class Mirror:
    """The live copy of the desktop inside one of our windows."""

    def __init__(self) -> None:
        self._handle: Optional[ctypes.c_void_p] = None

    @property
    def active(self) -> bool:
        return self._handle is not None

    def open(self, host: int, desktop: Desktop, brightness: float = 1.0) -> bool:
        self.close()
        handle = ctypes.c_void_p()
        if w.dwmapi.DwmRegisterThumbnail(host, desktop.hwnd, ctypes.byref(handle)) != 0:
            return False
        left, top, right, bottom = desktop.source
        props = _ThumbProps(
            dwFlags=_FLAGS,
            rcDestination=w.RECT(0, 0, right - left, bottom - top),
            rcSource=w.RECT(left, top, right, bottom),
            # Over a black window, so being see-through is being darker.
            opacity=max(0, min(255, round(brightness * 255))),
            fVisible=True,
        )
        if w.dwmapi.DwmUpdateThumbnailProperties(handle, ctypes.byref(props)) != 0:
            w.dwmapi.DwmUnregisterThumbnail(handle)
            return False
        self._handle = handle
        return True

    def close(self) -> None:
        if self._handle is not None:
            w.dwmapi.DwmUnregisterThumbnail(self._handle)
            self._handle = None
