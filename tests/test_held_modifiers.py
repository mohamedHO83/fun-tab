"""Shift and Ctrl pressed with the wheel open, one key event at a time.

Windows is never asked to pretend here: a swallowed key does not count as held
to it, which is exactly what these shortcuts used to trip over.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from fun_tab import hook as h
from fun_tab import win32_types as w


@pytest.fixture
def hook(monkeypatch):
    monkeypatch.setattr(w.user32, "GetAsyncKeyState", lambda _vk: 0)
    hook = h.AltTabHook()
    hook.opened = True
    hook.is_open = lambda: hook.opened
    hook.is_sticky = lambda: False
    return hook


def key(hook, vk, down=True):
    info = SimpleNamespace(vkCode=vk, flags=w.LLKHF_ALTDOWN, scanCode=0)
    return hook._handle_keyboard(w.WM_KEYDOWN if down else w.WM_KEYUP, info)


def test_ctrl_is_never_typed_and_has_no_shortcuts(hook):
    """One hand is on Alt and Tab and the other on the mouse: it is all there."""
    key(hook, w.VK_LCONTROL)
    for vk in (0x57, 0x51, 0x4D, 0x5A, 0x48, 0x50):
        assert key(hook, vk) is True
    assert hook.drain() == []


def test_shift_tab_goes_backwards(hook):
    key(hook, w.VK_LSHIFT)
    key(hook, w.VK_TAB)
    assert hook.drain() == [h.Action(h.CYCLE, -1)]


def test_a_release_missed_while_closed_does_not_stick(hook):
    key(hook, w.VK_LSHIFT)
    hook.opened = False
    key(hook, 0x41)
    hook.opened = True
    hook.drain()
    key(hook, w.VK_TAB)
    assert hook.drain() == [h.Action(h.CYCLE, 1)]
