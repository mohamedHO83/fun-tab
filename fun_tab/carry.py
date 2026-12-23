"""Something being dragged over the open wheel.

While a program drags a file, Windows asks whatever is under the pointer whether
it would take it. The wheel answers, which is how it knows a drag is going on
and why the cursor does not show "forbidden" over it. It never takes what is
carried: the app behind a slice comes forward, and the drop is made there.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from typing import Callable, Iterable

from . import win32_types as w

_NONE, _COPY, _LINK = 0, 1, 4
_ole32 = ctypes.WinDLL("ole32")
_ole32.OleInitialize.argtypes = [ctypes.c_void_p]
_ole32.OleInitialize.restype = ctypes.c_long
_ole32.RegisterDragDrop.argtypes = [wintypes.HWND, ctypes.c_void_p]
_ole32.RegisterDragDrop.restype = ctypes.c_long
_ole32.RevokeDragDrop.argtypes = [wintypes.HWND]
_ole32.RevokeDragDrop.restype = ctypes.c_long

_THIS, _DWORD, _LONG = ctypes.c_void_p, wintypes.DWORD, ctypes.c_long
_EFFECT = ctypes.POINTER(wintypes.DWORD)
_POINT = ctypes.c_longlong  # two 32-bit numbers, passed as one 64-bit value
_METHODS = (
    ctypes.WINFUNCTYPE(_LONG, _THIS, ctypes.POINTER(w.GUID), ctypes.POINTER(ctypes.c_void_p)),
    ctypes.WINFUNCTYPE(ctypes.c_ulong, _THIS),
    ctypes.WINFUNCTYPE(ctypes.c_ulong, _THIS),
    ctypes.WINFUNCTYPE(_LONG, _THIS, _THIS, _DWORD, _POINT, _EFFECT),
    ctypes.WINFUNCTYPE(_LONG, _THIS, _DWORD, _POINT, _EFFECT),
    ctypes.WINFUNCTYPE(_LONG, _THIS),
    ctypes.WINFUNCTYPE(_LONG, _THIS, _THIS, _DWORD, _POINT, _EFFECT),
)
_IUNKNOWN = "00000000-0000-0000-C000-000000000046"
_IDROPTARGET = "00000122-0000-0000-C000-000000000046"


def _text(guid: w.GUID) -> str:
    raw = bytes(guid)
    return (
        f"{int.from_bytes(raw[:4], 'little'):08X}-{int.from_bytes(raw[4:6], 'little'):04X}-"
        f"{int.from_bytes(raw[6:8], 'little'):04X}-{raw[8:10].hex()}-{raw[10:].hex()}"
    ).upper()


class DropTarget:
    """An IDropTarget for our own windows. Lives as long as the program does."""

    def __init__(self, on_over: Callable[[], bool], on_drop: Callable[[], None]) -> None:
        self._on_over, self._on_drop = on_over, on_drop
        self._hwnds: list[int] = []
        self._calls = [
            kind(call)
            for kind, call in zip(
                _METHODS,
                (self._query, self._keep, self._keep, self._enter, self._over,
                 self._leave, self._drop),
            )
        ]  # fmt: skip
        self._table = (ctypes.c_void_p * 7)(
            *(ctypes.cast(call, ctypes.c_void_p).value for call in self._calls)
        )
        self._object = ctypes.c_void_p(ctypes.addressof(self._table))
        self._this = ctypes.addressof(self._object)

    def register(self, hwnds: Iterable[int]) -> bool:
        """From the thread that owns the windows. False leaves the wheel as it was."""
        if _ole32.OleInitialize(None) < 0:
            return False
        for hwnd in hwnds:
            if hwnd and _ole32.RegisterDragDrop(hwnd, self._this) == 0:
                self._hwnds.append(hwnd)
        return bool(self._hwnds)

    def revoke(self) -> None:
        for hwnd in self._hwnds:
            _ole32.RevokeDragDrop(hwnd)
        self._hwnds = []

    # -- what Windows calls ------------------------------------------------

    def _query(self, _this, wanted, out) -> int:
        if _text(wanted.contents) in (_IUNKNOWN, _IDROPTARGET):
            out[0] = self._this
            return 0
        out[0] = None
        return -2147467262  # E_NOINTERFACE

    @staticmethod
    def _keep(_this) -> int:
        return 1  # freed with the program, not by counting

    def _offer(self, effect) -> int:
        # Never "move": the program dragging would delete the original.
        allowed = effect[0]
        wanted = self._on_over()
        effect[0] = _NONE if not wanted else _COPY if allowed & _COPY else allowed & _LINK
        return 0

    def _enter(self, _this, _data, _keys, _point, effect) -> int:
        return self._offer(effect)

    def _over(self, _this, _keys, _point, effect) -> int:
        return self._offer(effect)

    @staticmethod
    def _leave(_this) -> int:
        return 0

    def _drop(self, _this, _data, _keys, _point, effect) -> int:
        effect[0] = _NONE  # let go over the wheel: nothing was taken
        self._on_drop()
        return 0
