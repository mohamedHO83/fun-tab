"""Per-app mute, through the same mixer sessions the Windows volume mixer uses.

Call only from a thread that may wait: the audio service answers over COM.
"""

from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from typing import Callable, Iterator

from . import win32_types as w


def _guid(text: str) -> w.GUID:
    a, b, c, d, e = text.split("-")
    tail = bytes.fromhex(d + e)
    return w.GUID(int(a, 16), int(b, 16), int(c, 16), (ctypes.c_ubyte * 8)(*tail))


_ENUMERATOR = _guid("BCDE0395-E52F-467C-8E3D-C4579291692E")
_IID_ENUMERATOR = _guid("A95664D2-9614-4F35-A746-DE8DB63617E6")
_IID_MANAGER = _guid("77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F")
_IID_CONTROL = _guid("BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D")
_IID_VOLUME = _guid("87CE5498-68D6-44E5-9215-6DA47EF883D8")
_PTR = ctypes.POINTER(ctypes.c_void_p)


def _call(obj: ctypes.c_void_p, slot: int, types: tuple, *args) -> int:
    table = ctypes.cast(obj, ctypes.POINTER(_PTR)).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *types)(table[slot])(obj, *args)


def _release(obj: ctypes.c_void_p) -> None:
    if obj.value:
        _call(obj, 2, ())


def _get(obj: ctypes.c_void_p, slot: int, types: tuple = (), *args) -> ctypes.c_void_p:
    """Call a method whose last argument hands back an interface."""
    out = ctypes.c_void_p()
    hr = _call(obj, slot, (*types, _PTR), *args, ctypes.byref(out))
    if hr != 0 or not out.value:
        raise OSError(hr)
    return out


def _count(obj: ctypes.c_void_p) -> int:
    number = ctypes.c_uint()
    return int(number.value) if not _call(
        obj, 3, (ctypes.POINTER(ctypes.c_uint),), ctypes.byref(number)
    ) else 0


def _volumes() -> Iterator[tuple[int, ctypes.c_void_p]]:
    """(process id, volume control) for every sound session on every output."""
    if not w.ensure_com():
        return
    devices = ctypes.c_void_p()
    if w.ole32.CoCreateInstance(
        ctypes.byref(_ENUMERATOR), None, w.CLSCTX_INPROC_SERVER,
        ctypes.byref(_IID_ENUMERATOR), ctypes.byref(devices),
    ):  # fmt: skip
        return
    held = [devices]
    guid = ctypes.POINTER(w.GUID)
    try:
        # Outputs that are playing now; an app need not be on the default one.
        listing = _get(devices, 3, (ctypes.c_int, wintypes.DWORD), 0, 1)
        held.append(listing)
        for index in range(_count(listing)):
            try:
                device = _get(listing, 4, (ctypes.c_uint,), index)
                held.append(device)
                manager = _get(
                    device, 3, (guid, wintypes.DWORD, ctypes.c_void_p),
                    ctypes.byref(_IID_MANAGER), w.CLSCTX_INPROC_SERVER, None,
                )  # fmt: skip
                held.append(manager)
                sessions = _get(manager, 5)
                held.append(sessions)
            except OSError:
                continue
            for number in range(_count(sessions)):
                try:
                    session = _get(sessions, 4, (ctypes.c_int,), number)
                    held.append(session)
                    control = _get(session, 0, (guid,), ctypes.byref(_IID_CONTROL))
                    held.append(control)
                    volume = _get(session, 0, (guid,), ctypes.byref(_IID_VOLUME))
                    held.append(volume)
                except OSError:
                    continue
                pid = wintypes.DWORD()
                _call(control, 14, (ctypes.POINTER(wintypes.DWORD),), ctypes.byref(pid))
                if pid.value:
                    yield int(pid.value), volume
    except OSError:
        return
    finally:
        for obj in reversed(held):
            _release(obj)


def muted_apps(exe_for_pid: Callable[[int], str]) -> dict[str, bool]:
    """Apps that have a sound session, by executable, and whether each is muted."""
    found: dict[str, bool] = {}
    for pid, volume in _volumes():
        name = os.path.basename(exe_for_pid(pid)).lower()
        if not name:
            continue
        muted = wintypes.BOOL()
        if _call(volume, 6, (ctypes.POINTER(wintypes.BOOL),), ctypes.byref(muted)) == 0:
            found[name] = found.get(name, True) and bool(muted.value)
    return found


def set_muted(exe: str, muted: bool, exe_for_pid: Callable[[int], str]) -> int:
    """Mute or unmute every session of an app. Returns how many there were."""
    done = 0
    for pid, volume in _volumes():
        if os.path.basename(exe_for_pid(pid)).lower() == exe.lower():
            done += _call(volume, 5, (wintypes.BOOL, ctypes.c_void_p), muted, None) == 0
    return done
