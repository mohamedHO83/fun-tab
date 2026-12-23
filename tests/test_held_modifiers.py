"""Ctrl and Shift pressed with the wheel open, one key event at a time.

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


@pytest.mark.parametrize("ctrl", [w.VK_LCONTROL, w.VK_RCONTROL])
@pytest.mark.parametrize(
    ("vk", "side"),
    [(w.VK_LEFT, "left"), (w.VK_RIGHT, "right"), (w.VK_UP, "max"), (w.VK_DOWN, "centre")],
)
def test_ctrl_and_an_arrow_snap(hook, ctrl, vk, side):
    key(hook, ctrl)
    key(hook, vk)
    assert hook.drain() == [h.Action(h.SNAP, side)]


def test_an_arrow_is_plain_again_once_ctrl_is_up(hook):
    key(hook, w.VK_LCONTROL)
    key(hook, w.VK_LCONTROL, down=False)
    key(hook, w.VK_RIGHT)
    assert hook.drain() == [h.Action(h.CYCLE, 1)]


@pytest.mark.parametrize(
    ("vk", "kind"),
    [
        (w.VK_SPACE, h.ACTIONS), (0x57, h.CLOSE), (0x4D, h.MINIMIZE),
        (0x5A, h.REOPEN_CLOSED), (0x48, h.HIDE), (0x50, h.PIN),
    ],
)  # fmt: skip
def test_every_other_ctrl_shortcut(hook, vk, kind):
    key(hook, w.VK_LCONTROL)
    key(hook, vk)
    assert [a.kind for a in hook.drain()] == [kind]


def test_shift_tab_goes_backwards(hook):
    key(hook, w.VK_LSHIFT)
    key(hook, w.VK_TAB)
    assert hook.drain() == [h.Action(h.CYCLE, -1)]


def test_a_release_missed_while_closed_does_not_stick(hook):
    key(hook, w.VK_LCONTROL)
    hook.opened = False
    key(hook, 0x41)
    hook.opened = True
    hook.drain()
    key(hook, w.VK_LEFT)
    assert hook.drain() == [h.Action(h.CYCLE, -1)]
