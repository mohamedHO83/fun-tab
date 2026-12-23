"""Keeps the suite away from the real keyboard and mouse."""

from __future__ import annotations

import pytest

from fun_tab import win32_types as w


@pytest.fixture(autouse=True)
def no_real_input(monkeypatch):
    """No test may install a system-wide hook or press a key.

    A hook outliving the app object that owns its callback is a call into freed
    memory on the next keystroke, which takes the whole test run down.
    """
    monkeypatch.setattr(w.user32, "SetWindowsHookExW", lambda *_a: 1)
    monkeypatch.setattr(w.user32, "UnhookWindowsHookEx", lambda *_a: 1)
    monkeypatch.setattr(w.user32, "keybd_event", lambda *_a: None)
