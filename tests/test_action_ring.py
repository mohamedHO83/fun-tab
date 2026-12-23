"""The action ring: what it offers, and that it never gets in a flick's way."""

from __future__ import annotations

import math
import time
from dataclasses import replace

import pytest

from fun_tab import actions
from fun_tab import hook as hook_actions
from fun_tab import win32_types as w
from fun_tab.app import FunTabApp
from fun_tab.config import Config
from fun_tab.overlay import Overlay
from fun_tab.windows_enum import AppWindow


def window(hwnd=1, exe="chrome.exe", **more):
    return AppWindow(
        hwnd=hwnd, title=f"Window {hwnd}", class_name="", pid=hwnd,
        exe_path=rf"C:\Apps\{exe}", app_name=exe[:-4], **more,
    )  # fmt: skip


def ids(app, **more):
    return [a.id for a in actions.build(app, **more)]


def test_only_what_makes_sense_is_offered():
    plain = ids(window(exe="tool.exe"))
    assert "mute" not in plain and "screen" not in plain and "file" not in plain
    full = ids(window(), muted=False, screens=2, recent=["C:/a.txt"])
    assert {"mute", "screen", "file", "keys", "close"} <= set(full)
    assert "unmute" in ids(window(), muted=True)
    assert "untop" in ids(window(), topmost=True)
    assert "close" not in ids(window(), can_close=False), "closing can be turned off"
    assert "launch" not in ids(window(exe="python.exe"))


def test_a_closed_pin_is_only_offered_what_needs_no_window():
    closed = window(0, "spotify.exe", running=False, slot=0)
    assert not {"top", "minimise", "close", "screen"} & set(ids(closed, screens=2))


def test_every_ring_fits_and_can_be_reached_by_eye():
    for exe in actions.APP_ACTIONS:
        ring = actions.build(window(exe=exe), muted=False, screens=2, recent=["a", "b", "c"])
        assert len(ring) <= 14
        assert all(a.title and len(a.glyph) == 1 for a in ring)


def test_only_known_shortcuts_are_sent():
    from fun_tab.hotkey import parse_hotkey

    for ring in actions.APP_ACTIONS.values():
        for action in ring:
            if action.id == "keys":
                hotkey = parse_hotkey(str(action.value))
                assert hotkey.kind == "key" and hotkey.ctrl and not hotkey.alt


# -- on the wheel ------------------------------------------------------------


@pytest.fixture
def wheel(monkeypatch):
    o = Overlay(Config(workspaces=False, orbit=False, preview_enabled=False))
    o.actions_for = lambda app: [
        replace(app, title=a.title, action=a.id, glyph=a.glyph, value=a.value)
        for a in actions.build(app)
    ]
    o._visible = True
    o._all_apps = [window(i, f"app{i}.exe") for i in range(1, 7)]
    o._apps = o._present_apps()
    o._rebuild_layers()
    o._wheel_origin = (0, 0)
    o._mouse_anchor = (o.wheel_cx, o.wheel_cy)
    return o


def point(o, index, reach, turn=0.0):
    geom = o._layout_1x().slice_for(index)
    angle = geom.mid - math.radians(turn)
    return (
        round(o.wheel_cx + math.cos(angle) * o.outer_r * reach),
        round(o.wheel_cy - math.sin(angle) * o.outer_r * reach),
    )


def test_a_fast_far_flick_just_switches(wheel):
    wheel._cursor_at(point(wheel, 2, 1.38))
    wheel._maybe_dwell(time.perf_counter())
    assert wheel.fan_kind == "" and wheel.selected_app().hwnd == 3
    assert not wheel.selected_app().action


def test_holding_still_past_an_app_opens_its_ring_with_nothing_picked(wheel):
    wheel._cursor_at(point(wheel, 2, 1.38))
    wheel._maybe_dwell(time.perf_counter() + 1)
    assert wheel.fan_kind == "actions"
    assert wheel.selected_app().hwnd == 3 and not wheel.selected_app().action


def test_resting_on_the_ring_itself_never_opens_actions(wheel):
    wheel._cursor_at(point(wheel, 2, 0.8))
    wheel._maybe_dwell(time.perf_counter() + 5)
    assert wheel.fan_kind == ""


def test_the_dwell_can_be_turned_off(wheel):
    wheel.cfg.action_dwell = 0
    wheel._cursor_at(point(wheel, 2, 1.38))
    wheel._maybe_dwell(time.perf_counter() + 5)
    assert wheel.fan_kind == ""


def test_moving_along_the_ring_picks_and_pulling_back_unpicks(wheel):
    wheel._cursor_at(point(wheel, 2, 1.38))
    wheel._maybe_dwell(time.perf_counter() + 1)
    wheel._cursor_at(point(wheel, 2, 1.38, turn=20))
    assert wheel.selected_app().action
    wheel._cursor_at(point(wheel, 2, 0.9))
    assert wheel.fan_kind == "" and not wheel.selected_app().action


def test_swinging_on_to_a_far_app_leaves_the_ring_behind(wheel):
    wheel._cursor_at(point(wheel, 2, 1.38))
    wheel._maybe_dwell(time.perf_counter() + 1)
    wheel._cursor_at(point(wheel, 5, 1.38))
    assert wheel.selected_app().hwnd == 6 and not wheel.selected_app().action


def test_a_clicked_ring_stays_while_the_pointer_travels_to_it(wheel):
    wheel._cursor_at(point(wheel, 2, 0.6))
    assert wheel.toggle_actions()
    wheel._cursor_at(point(wheel, 2, 0.85))
    assert wheel.fan_kind == "actions" and not wheel.selected_app().action
    wheel._cursor_at(point(wheel, 2, 1.2))
    assert wheel.selected_app().action
    assert wheel.toggle_actions() and wheel.fan_kind == ""


def test_the_keyboard_steps_in_from_either_end(wheel):
    wheel.toggle_actions()
    count = len(wheel.fan_apps)
    wheel.fan_step(-1)
    assert wheel.fan_selected == count - 1
    wheel.close_ring()
    wheel.toggle_actions()
    wheel.fan_step(1)
    assert wheel.fan_selected == 0


def test_escape_leaves_the_ring_before_the_wheel():
    app = FunTabApp()
    calls = []
    app.overlay._visible = True
    app.overlay.close_ring = lambda: calls.append("ring") or len(calls) == 1
    app.cancel = lambda: calls.append("wheel")
    app._dispatch(hook_actions.Action(hook_actions.CANCEL))
    assert calls == ["ring"]
    app._dispatch(hook_actions.Action(hook_actions.CANCEL))
    assert calls == ["ring", "ring", "wheel"]


def test_a_shortcut_waits_for_its_window_and_for_the_keys_to_come_up(monkeypatch):
    app = FunTabApp()
    sent, state = [], {"front": 9, "held": True}
    monkeypatch.setattr("fun_tab.app.foreground_hwnd", lambda: state["front"])
    monkeypatch.setattr(actions, "modifiers_down", lambda: state["held"])
    monkeypatch.setattr(actions, "press", sent.append)
    app._keys_due = (5, "ctrl+t", time.perf_counter() + 60)
    app._pump_keys()
    state["held"] = False
    app._pump_keys()
    assert sent == [], "another window has the keyboard"
    state["front"] = 5
    app._pump_keys()
    app._pump_keys()
    assert sent == ["ctrl+t"]
    app._keys_due = (5, "ctrl+t", time.perf_counter() - 1)
    app._pump_keys()
    assert len(sent) == 1, "too late to be what was asked for"


def test_ctrl_space_and_the_menu_key_open_the_ring(monkeypatch):
    hook = hook_actions.AltTabHook()
    monkeypatch.setattr(hook, "_ctrl_held", lambda: True)
    hook._handle_open(w.VK_SPACE)
    hook._handle_open(w.VK_APPS)
    assert [a.kind for a in hook.drain()] == [hook_actions.ACTIONS] * 2


def test_recent_files_never_offer_a_program(tmp_path, monkeypatch):
    for name in ("a.txt", "b.bat", "c.exe", "d.txt"):
        (tmp_path / name).write_text("x")
        (tmp_path / f"{name}.lnk").write_text("x")
    monkeypatch.setattr(w, "resolve_shortcut", lambda link: link[:-4])
    monkeypatch.setattr(actions, "_opens_with", lambda _ext: "notepad.exe")
    found = actions.recent_files(tmp_path)
    assert list(found) == ["notepad.exe"]
    assert {p[-5:] for p in found["notepad.exe"]} == {"a.txt", "d.txt"}


def test_file_names_stay_hidden_with_window_titles():
    cfg = Config(privacy_mode=True)
    cfg.clamp()
    assert not cfg.action_recent


# -- pinned apps and apps with several windows ----------------------------------


def many(monkeypatch=None, *, running=True):
    """Chrome pinned with three windows, two Explorers, a pinned Notepad, a closed pin."""
    cfg = Config(workspaces=False, orbit=False, preview_enabled=False, group_by_app=True)
    cfg.set_slot_order(["chrome.exe", "notepad.exe", "spotify.exe"])
    cfg.clamp()
    o = Overlay(cfg)
    o.asked = []

    def ring(app):
        o.asked.append(app)
        return [
            replace(app, title=a.title, action=a.id, glyph=a.glyph, value=a.value)
            for a in actions.build(app)
        ]

    o.actions_for = ring
    o._visible = True
    exes = ["tool.exe", "chrome.exe", "chrome.exe", "chrome.exe", "explorer.exe", "explorer.exe"]
    o._all_apps = [window(i + 1, exe, z_index=i) for i, exe in enumerate([*exes, "notepad.exe"])]
    o._apps = o._present_apps()
    o._rebuild_layers()
    o._wheel_origin = (0, 0)
    o._mouse_anchor = (o.wheel_cx, o.wheel_cy)
    return o


def at(o, exe):
    return next(i for i, a in enumerate(o.apps) if a.exe_name.lower() == exe)


def offered(o):
    return [a.action for a in o.fan_apps]


@pytest.mark.parametrize("exe", ["chrome.exe", "explorer.exe", "notepad.exe", "spotify.exe"])
def test_holding_still_works_on_pinned_and_grouped_apps(exe):
    o = many()
    o._cursor_at(point(o, at(o, exe), 1.38))
    before = o.selected_app()
    o._maybe_dwell(time.perf_counter() + 5)
    assert o.fan_kind == "actions"
    after = o.selected_app()
    assert (after.hwnd, after.title, after.action) == (before.hwnd, before.title, "")


def test_choosing_between_windows_gets_longer_before_the_ring_takes_over():
    o = many()
    wait = o.cfg.action_dwell
    o._cursor_at(point(o, at(o, "explorer.exe"), 1.38))
    o._maybe_dwell(o._aim_still_since + wait * 1.2)
    assert o.fan_kind == "windows"
    o._maybe_dwell(o._aim_still_since + wait * 2.2)
    assert o.fan_kind == "actions"


@pytest.mark.parametrize("exe", ["chrome.exe", "notepad.exe"])
def test_the_new_window_entry_still_leads_to_the_open_apps_actions(exe):
    o = many()
    o.select(at(o, exe))
    o._enter_fan(at(o, exe))
    o._fan_selected = len(o.fan_apps) - 1
    assert o.selected_app().hwnd == 0
    assert o.toggle_actions()
    assert {"close", "minimise", "top"} <= set(offered(o))
    assert all(a.hwnd for a in o.fan_apps)


def test_a_window_of_a_pinned_app_offers_to_unpin():
    o = many()
    o.select(at(o, "chrome.exe"))
    o._enter_fan(at(o, "chrome.exe"))
    o._fan_selected = 1
    chosen = o.selected_app().hwnd
    assert o.toggle_actions()
    pin = next(a for a in o.fan_apps if a.action == "pin")
    assert pin.title.startswith("Unpin") and pin.hwnd == chosen


def test_backing_out_returns_to_the_window_that_was_pointed_at():
    o = many()
    o.select(at(o, "chrome.exe"))
    o._enter_fan(at(o, "chrome.exe"))
    o._fan_selected = 2
    chosen = o.selected_app().hwnd
    for leave in (o.close_ring, o.toggle_actions):
        assert o.toggle_actions() and o.fan_kind == "actions"
        assert leave()
        assert o.fan_kind == "windows" and o.selected_app().hwnd == chosen


def test_a_closed_app_is_not_offered_what_needs_it_open():
    closed = window(0, "spotify.exe", running=False, slot=0)
    assert not {"media", "keys"} & set(ids(closed))


def test_holding_still_works_with_the_needle_hidden():
    o = many()
    o.cfg.aim_needle = False
    o._cursor_at(point(o, at(o, "tool.exe"), 1.38))
    o._maybe_dwell(time.perf_counter() + 5)
    assert o.fan_kind == "actions"


def test_closing_the_ring_with_a_click_does_not_let_it_reopen_by_itself():
    o = many()
    o._cursor_at(point(o, at(o, "tool.exe"), 1.38))
    assert o.toggle_actions() and o.toggle_actions()
    o._maybe_dwell(time.perf_counter() + 60)
    assert o.fan_kind == ""


def test_a_click_never_lifts_the_backdrop_over_the_wheel():
    """Windows raises whatever is clicked unless it is told not to."""
    o = many()
    for make in (o._make_passive_proc, o._make_wheel_proc):
        assert make()(0, 0x0021, 0, 0) == 3  # WM_MOUSEACTIVATE, MA_NOACTIVATE
