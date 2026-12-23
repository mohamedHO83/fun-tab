"""Application orchestration: keyboard hook + overlay + tray."""

from __future__ import annotations

import ctypes
import hashlib
import sys
import threading
import time
from dataclasses import replace

from . import actions, workspaces
from . import hook as hook_actions
from . import win32_types as w
from .config import Config, config_path
from .privacy import CONSENT_TEXT, CONSENT_VERSION
from .hook import AltTabHook
from .launcher import AppIndex
from .mru import ForegroundTracker
from .overlay import Overlay
from .windows_enum import (
    AppWindow,
    activate_window,
    close_window,
    enumerate_windows,
    foreground_hwnd,
    frame_rect,
    launch_app,
    launch_target,
    minimize_window,
    place_window,
    present_windows,
    snap_window,
    stock_icon,
    window_is_elevated,
)

HWND_NOTOPMOST = -2

# How long the launching card waits for the new window before giving up. Long
# enough for a cold start off a slow disk, short enough not to look stuck.
LAUNCH_TIMEOUT = 8.0


def _config_stamp(path=None) -> tuple:
    """A fingerprint of the settings file, or `()` if it isn't there.

    Hashes the contents rather than trusting the timestamp: Windows only moves
    file times on about a 16ms tick, so two quick saves of a same-sized file
    can share one and the second edit would never be noticed. It also means
    re-saving without changing anything costs nothing.
    """
    try:
        data = (path or config_path()).read_bytes()
    except OSError:
        return ()
    return (len(data), hashlib.blake2b(data, digest_size=16).digest())


def _hide_console() -> None:
    try:
        hwnd = w.kernel32.GetConsoleWindow()
        if hwnd:
            w.user32.ShowWindow(hwnd, w.SW_HIDE)
    except Exception:
        pass


class FunTabApp:
    def __init__(self) -> None:
        self.cfg = Config.load()
        self.overlay = Overlay(self.cfg)
        self.hook = AltTabHook()
        self.tracker = ForegroundTracker()
        self._lock = threading.RLock()
        self._tray = None
        self._running = True
        self._reload_requested = False
        self._settings_proc = None
        self._config_stamp = _config_stamp()
        # After leaving a game, stay out of the way until Alt is fully released
        # (and a short beat after). Otherwise Windows Alt+Tab is still in
        # progress when we re-arm and the next Tab opens Fun Tab by mistake.
        self._compat_latched = False
        self._paused_for_game = False
        self._resume_hooks_at = 0.0
        # After the user confirms one close this session, skip further prompts.
        self._close_confirmed_session = False
        self._paused_manually = False
        self._menu_open = False
        # Launch feedback: which window was in front when we started something,
        # so the first unrelated foreground change can dismiss the card.
        self._launch_at = 0.0
        self._launch_from = 0
        self._app_index = AppIndex()
        self._extras = actions.Extras()
        self._workspaces: list[workspaces.Workspace] = []
        self._workspaces_stamp: tuple | None = None
        # The layout from before the last restore, for "Go back".
        self._before: workspaces.Workspace | None = None
        self._screens: list[workspaces.Screen] = []
        self._restorer = workspaces.Restorer(self._enumerate)
        # A shortcut waiting for its window to have the keyboard and for the
        # keys that held the wheel open to come up: (hwnd, chord, give up at).
        self._keys_due: tuple[int, str, float] | None = None
        self._warm_at = 0.0  # when to refresh the render caches; 0 = not due
        # Set by a worker thread once a GitHub lookup confirms a newer release;
        # the message loop is what's allowed to touch the tray icon with it.
        self._ui_thread_id = 0
        self._update: tuple[str, str, str] | None = None  # version, url, notes
        self._update_notified = False
        self._updating_now = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        self.overlay.create()
        self.overlay.set_callbacks(
            on_commit=self.commit,
            on_cancel=self.cancel,
            on_context=self._slice_menu,
            on_close=self._close_selected,
        )

        self.overlay.workspace_entries = self._workspace_entries
        self.overlay.plan_for = self._workspace_plan
        self.overlay.actions_for = self._actions_for
        self.overlay.fuse_for = self._fuse_for

        self.tracker.install(on_foreground=self._note_foreground)

        self.hook.is_open = lambda: self.overlay.visible
        self.hook.is_sticky = lambda: self.overlay.sticky
        self.hook.has_query = lambda: bool(self.overlay.query)
        self._apply_hook_settings()
        self._ui_thread_id = int(w.kernel32.GetCurrentThreadId())
        self.hook.set_ui_thread(self._ui_thread_id)
        self.hook.install()

        self._prewarm()
        if self.cfg.action_ring:
            self._extras.refresh(
                recent=self.cfg.action_recent and self.cfg.title_privacy != "app"
            )
        self._start_tray()
        if self.cfg.search_enabled and self.cfg.launcher_enabled:
            self._app_index.refresh()
        if self.cfg.check_for_updates:
            threading.Thread(target=self._check_for_update, daemon=True).start()
        self._message_loop()

    def shutdown(self) -> None:
        self._running = False
        self.cancel()
        self.hook.uninstall()
        self.tracker.uninstall()
        w.user32.PostQuitMessage(0)

    def _prewarm(self) -> None:
        """Fill the icon, executable and render caches before the user needs them."""
        try:
            self.overlay.prewarm_render(self._enumerate())
        except Exception:
            pass

    def _enumerate(self) -> list:
        cfg = self.cfg
        return enumerate_windows(
            exclude_hwnds=self.overlay.own_hwnds(),
            exclude_exes=cfg.exclude_exes,
            exclude_titles=cfg.exclude_titles,
            rank=self.tracker.rank if cfg.mru_order else None,
            minimized_last=cfg.minimized_last,
        )

    def _keep_warm(self) -> None:
        """Redraw the caches after a switch, while nobody is waiting for them.

        Only once a change has settled, and never while Alt is down or a game
        is in front: this shares a thread with the keyboard hook.
        """
        if not self._warm_at or time.perf_counter() < self._warm_at:
            return
        if self._alt_held() or not self.hook.installed or self.hook.compat_active:
            return
        self._warm_at = 0.0
        self._prewarm()
        if self.cfg.search_enabled and self.cfg.launcher_enabled:
            self._app_index.refresh()  # here, so a scan never competes with an open

    def _check_for_update(self) -> None:
        """Off the UI thread: a GitHub lookup must never delay startup or the
        message loop, and must never surface as an error if it fails."""
        from . import __version__
        from .updates import check_for_update

        time.sleep(5.0)  # let prewarm and the tray settle first
        try:
            release = check_for_update(__version__)
        except Exception:
            release = None
        if release is None:
            return
        with self._lock:
            self._update = (release.version, release.url, release.notes)
        if self._ui_thread_id:
            w.user32.PostThreadMessageW(self._ui_thread_id, w.WM_NULL, 0, 0)

    def _maybe_announce_update(self) -> None:
        if self._update_notified:
            return
        with self._lock:
            update = self._update
        if update is None:
            return
        self._update_notified = True
        if self._tray is not None:
            self._tray.notify_update(*update)

    def update_now(self) -> None:
        """One click from the tray: download the installer, run it silently,
        and exit so it can replace this process's own files.

        The network call and the installer launch happen off the UI thread,
        same as the check itself — only the final "please quit" has to come
        back here, because `PostQuitMessage` only means anything on the
        thread that calls it.
        """
        with self._lock:
            update = self._update
        if update is None or self._updating_now:
            return
        self._updating_now = True
        threading.Thread(
            target=self._apply_update_now, args=(update[1],), daemon=True
        ).start()

    def _apply_update_now(self, release_page_url: str) -> None:
        from . import paths

        def fall_back(message: str | None = None) -> None:
            if message:
                w.message_box(message, flags=w.MB_OK | w.MB_ICONWARNING)
            try:
                import os

                os.startfile(release_page_url)  # noqa: S606 - user-initiated
            except OSError:
                pass
            self._updating_now = False

        if not paths.frozen():
            # Running from source: there is no installer to silently re-run —
            # a `pip install` / `git pull` is the update, not a download.
            fall_back()
            return

        from .updates import REPO, download_asset, fetch_latest_release

        release = fetch_latest_release(REPO)
        if release is None or not release.installer_url:
            fall_back("Could not find an installer for the new version.")
            return

        import subprocess
        import tempfile
        from pathlib import Path

        tmp_dir = Path(tempfile.mkdtemp(prefix="funtab-update-"))
        installer_path = tmp_dir / "FunTabSetup.exe"
        if not download_asset(
            release.installer_url, installer_path, expected_size=release.installer_size
        ):
            fall_back("Could not download the update. Opening the release page instead.")
            return

        try:
            proc = subprocess.Popen(
                [
                    str(installer_path),
                    "/VERYSILENT",
                    "/SUPPRESSMSGBOXES",
                    "/NORESTART",
                    "/CLOSEAPPLICATIONS",
                ]
            )
        except OSError:
            fall_back("Could not start the installer. Opening the release page instead.")
            return

        time.sleep(0.5)  # long enough for an immediate failure (bad args, blocked by AV) to show
        if proc.poll() is not None and proc.returncode != 0:
            fall_back("The installer could not start. Opening the release page instead.")
            return

        # From here the installer owns the machine: it closes this process to
        # replace its files and launches the new one when it's done. Setting
        # `_running` is enough — the loop's own teardown runs once it notices.
        self._running = False
        if self._ui_thread_id:
            w.user32.PostThreadMessageW(self._ui_thread_id, w.WM_NULL, 0, 0)

    def _apply_hook_settings(self) -> None:
        self.hook.search_enabled = self.cfg.search_enabled
        self.hook.digit_jump = self.cfg.digit_jump
        self.hook.close_key_enabled = self.cfg.close_key_enabled
        self.hook.set_open_hotkey(self.cfg.open_hotkey)
        self.hook.set_same_app_hotkey(self.cfg.same_app_hotkey)
        self.hook.open_sticky = bool(self.cfg.open_sticky)
        self.overlay.find_apps = self._find_apps if self.cfg.launcher_enabled else None
        self._refresh_compat()

    def _alt_held(self) -> bool:
        return bool(w.user32.GetAsyncKeyState(w.VK_MENU) & 0x8000)

    def _refresh_compat(self) -> None:
        """Turn game-compat on or off, and optionally pause hooks in games.

        Leaving a game mid Alt+Tab must not re-arm Fun Tab on the next Tab:
        Windows still owns that gesture until Alt comes up.
        """
        in_game = False
        in_switcher = False
        if not self.overlay.visible:
            from .game_detect import foreground_is_task_switcher, foreground_looks_like_a_game

            try:
                in_game = foreground_looks_like_a_game(self.cfg.game_exes)
            except Exception:
                in_game = False
            try:
                in_switcher = foreground_is_task_switcher()
            except Exception:
                in_switcher = False

        leaving_game = self._paused_for_game or self._compat_latched
        transitional = in_switcher or (leaving_game and self._alt_held())

        mode = self.cfg.game_compat
        if mode == "always":
            active = True
            self._compat_latched = False
        elif mode == "off":
            active = False
            self._compat_latched = False
        elif self.overlay.visible:
            active = self.hook.compat_active
        elif in_game:
            active = True
            self._compat_latched = True
        elif transitional:
            # Windows Alt+Tab (or Alt still down after leaving the game).
            active = True
        else:
            active = False
            self._compat_latched = False

        self.hook.compat_active = active
        self.overlay.compat_active = active

        if self._paused_manually:
            if self.hook.installed:
                self.cancel()
                self.hook.uninstall()
            return

        want_pause = bool(self.cfg.pause_in_games) and not self.overlay.visible
        if want_pause and (in_game or transitional):
            if self.hook.installed:
                self.cancel()
                self.hook.uninstall()
            if in_game:
                self._paused_for_game = True
            # Stay paused through the Windows switcher / Alt-hold; resume later.
            self._resume_hooks_at = 0.0
            return

        if self._paused_for_game and not in_game and not transitional:
            # Just cleared the game + Alt-up + switcher gone: brief grace so a
            # quick second Alt+Tab does not race the reinstall.
            if self._resume_hooks_at <= 0.0:
                self._resume_hooks_at = time.perf_counter() + 0.8
            if time.perf_counter() < self._resume_hooks_at:
                return
            self._paused_for_game = False
            self._resume_hooks_at = 0.0

        if want_pause and self._paused_for_game:
            return  # still waiting on grace / Alt

        if not self.hook.installed and not (want_pause and in_game):
            try:
                self.hook.install()
            except OSError:
                pass
            self._paused_for_game = False
            self._resume_hooks_at = 0.0

    def reload_config(self) -> None:
        self.cfg = Config.load()
        self._apply_hook_settings()
        self.overlay.apply_config(self.cfg)
        # Loading rewrites the file if it was unreadable, so re-stamp after
        # rather than before, or that write would look like another edit.
        self._config_stamp = _config_stamp()

    def _config_file_edited(self) -> bool:
        """Whether config.json has changed since we last looked.

        Saving from the settings window is just a file write, so watching the
        file is all the coupling the two processes need — and it means a
        hand-edit applies on its own too.
        """
        stamp = _config_stamp()
        if stamp == self._config_stamp:
            return False
        self._config_stamp = stamp
        return True

    def open_settings_ui(self) -> None:
        """Launch the settings window as its own process.

        Out of process because Tk wants to own a thread's message loop and
        ours belongs to the keyboard hook.
        """
        import subprocess

        from .paths import install_dir, settings_command
        from .settings_ui import WINDOW_TITLE

        existing = w.user32.FindWindowW(None, WINDOW_TITLE)
        if existing:
            w.user32.SetForegroundWindow(existing)
            return
        if self._settings_proc is not None and self._settings_proc.poll() is None:
            return  # starting up, window not there yet

        try:
            self._settings_proc = subprocess.Popen(
                settings_command(),
                cwd=str(install_dir()),
                creationflags=0x08000000,  # CREATE_NO_WINDOW
            )
        except OSError:
            self._settings_proc = None

    # -- wheel -------------------------------------------------------------

    def open_wheel(
        self, *, sticky: bool = False, reverse: bool = False, same_app: bool = False
    ) -> None:
        with self._lock:
            if self.overlay.visible:
                return
            cfg = self.cfg
            self._screens = []
            if cfg.workspaces:
                self._load_workspaces()
            apps = self._enumerate()
            lane, mru = present_windows(
                apps, group_by_app=cfg.group_by_app, slots=cfg.lane_slots()
            )
            shown = mru + lane
            if not shown:
                return

            selected = self._initial_index(
                shown, len(mru), reverse=reverse, same_app=same_app
            )
            self.overlay.show(
                apps, selected=selected, sticky=sticky, expand_fan=same_app
            )
        w.mask_modifier_release()
        if cfg.action_ring:  # after the wheel is up, so it cannot slow it down
            self._extras.refresh(recent=cfg.action_recent and cfg.title_privacy != "app")
        self._play_sound("open")

    @staticmethod
    def _initial_index(
        shown: list, mru_count: int, *, reverse: bool, same_app: bool
    ) -> int:
        """Which slice the wheel opens on.

        A single tap has to land on the window you came from, and that is a
        statement about an hwnd rather than about a position: if the app you came
        from is pinned it sits in the lane, and then MRU slice 0 is *already* the
        window before it, so advancing again would skip one.
        """
        if len(shown) <= 1:
            return 0
        if reverse:
            return (mru_count - 1) if mru_count else len(shown) - 1

        current = foreground_hwnd()
        here = next(
            (
                i
                for i, a in enumerate(shown)
                if a.hwnd == current or (current and current in a.peer_hwnds)
            ),
            -1,
        )
        if same_app:
            return max(0, here)  # its own slice; the fan opens on the next window
        if here < 0:
            return 0
        if here >= mru_count:
            return 0 if mru_count else (here + 1) % len(shown)
        return (here + 1) % mru_count if mru_count > 1 else here

    def _find_apps(self, query: str) -> list:
        return self._app_index.search(query, self.cfg.exclude_exes)

    def commit(self) -> None:
        with self._lock:
            if not self.overlay.visible:
                return
            app = self.overlay.fused or self.overlay.selected_app()
            if app and not app.hwnd and not app.action and not self.overlay.query_matched:
                app = None  # left over from an earlier search: do not start it
            if app is not None and app.action:
                if app.action == "workspaces":
                    # Chosen without saying which: keep the wheel up and ask.
                    if self.overlay.open_workspaces():
                        return
                    app = None
                else:
                    everything = list(self.overlay._all_apps)
                    if app.action == "workspace":
                        homes = self._begin_restore(app.value, everything)
                        self.overlay.hide(homes=homes)
                        self._play_sound("commit")
                    else:
                        target = self.overlay.selected_slice()
                        self.overlay.hide(
                            land_on=app.hwnd if app.action in ("keys", "left", "right") else 0
                        )
                        self._play_sound("commit")
                        self._act(app, target, everything)
                    return
            self.overlay.hide(land_on=app.hwnd if app is not None else 0)
        if app is None:
            return
        self._play_sound("commit")
        if app.hwnd:
            activate_window(app.hwnd)
            self.tracker.note(app.hwnd)
            return
        # No hwnd means a pinned slot whose app is closed, or the "new window"
        # entry at the end of a fan. Launching a closed app is just the case
        # where that fan has one entry, so there is no separate launch path.
        self._launch(app)

    # -- workspaces --------------------------------------------------------

    def _load_workspaces(self) -> None:
        """Reread the file if the settings window (or a person) changed it."""
        path = workspaces.store_path()
        try:
            stat = path.stat()
            stamp = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            stamp = ()
        if stamp != self._workspaces_stamp:
            self._workspaces_stamp = stamp
            self._workspaces = workspaces.load(path)

    def _where(self) -> list:
        if not self._screens:
            self._screens = workspaces.screens()
        return self._screens

    def _workspace_entries(self, _apps: list) -> list:
        """What the workspaces slice fans out into."""

        def entry(action, title, note, glyph="", value=None):
            return AppWindow(
                hwnd=0,
                title=title,
                class_name="",
                pid=0,
                app_name=title,
                icon=self.overlay.workspace_icon,
                action=action,
                note=note,
                glyph=glyph,
                value=value,
            )

        entries = []
        if self._before is not None:
            entries.append(
                entry("workspace", "Go back", "the layout you had before", "\ue7a7", self._before)
            )
        for saved in self._workspaces:
            count = len(saved.spots)
            note = "1 window" if count == 1 else f"{count} windows"
            entries.append(entry("workspace", saved.name, note, value=saved))
        entries.append(
            entry("workspace_save", "Save this layout", "every window as it is now", "\ue710")
        )
        return entries

    def _workspace_plan(self, entry, apps: list) -> dict:
        """Where each open window would go, as screen rectangles."""
        where = self._where()
        return {
            app.hwnd: workspaces.target_rect(spot, where)
            for spot, app in workspaces.match(entry.value.spots, apps, where)
            if app is not None
        }

    @staticmethod
    def _movable(apps: list) -> list:
        """Everything but our own settings window."""
        from .settings_ui import WINDOW_TITLE

        return [a for a in apps if a.title != WINDOW_TITLE]

    def _begin_restore(self, workspace, apps: list) -> dict:
        """Start moving windows. Returns where each will be, for the landing."""
        where = self._where()
        apps = self._movable(apps)
        going_back = workspace is self._before
        now = workspaces.capture(apps, where)
        pairs = workspaces.match(workspace.spots, apps, where)
        homes = {
            app.hwnd: workspaces.target_rect(spot, where)
            for spot, app in pairs
            if app is not None
        }
        others = []
        if self.cfg.workspace_minimize_others and workspace.id != "fuse":
            others = [a.hwnd for a in apps if a.hwnd not in homes and not a.minimized]
        self._before = workspaces.Workspace("before", "Go back", now) if now else None
        self._restorer.start(
            pairs,
            where,
            minimize=others,
            launch=self.cfg.workspace_launch and not going_back,
        )
        workspaces.bring_forward(pairs)
        return {**homes, **dict.fromkeys(others)}

    def _fuse_for(self, left, right):
        """Two windows sharing the wheel's screen, as a workspace of its own."""
        if not self.cfg.fuse:
            return None
        where = self._where()
        x, y, right_edge, bottom = self.overlay.monitor
        screen = workspaces._screen_of((x, y, right_edge, bottom), where)

        def spot(app, box):
            return workspaces.Spot(
                exe=app.exe_name.lower(), box=box, screen=screen.name, hwnd=app.hwnd
            )

        names = [a.app_name or a.exe_name or a.display_name for a in (left, right)]
        pair = (spot(left, (0.0, 0.0, 0.5, 1.0)), spot(right, (0.5, 0.0, 1.0, 1.0)))
        return replace(
            left,
            hwnd=0,
            title=" + ".join(names) if names[0] != names[1] else f"Two {names[0]} windows",
            action="workspace",
            note="side by side",
            value=workspaces.Workspace("fuse", "Side by side", pair),
        )

    def _save_workspace(self, entry, apps: list) -> None:
        spots = workspaces.capture(self._movable(apps), self._where())
        if not spots:
            self.overlay.show_notice(entry, "Nothing to save", "open some windows first")
            return
        saved, workspace, updated = workspaces.save_layout(self._workspaces, spots)
        if len(saved) > workspaces.MAX_WORKSPACES:
            self.overlay.show_notice(
                entry, "The wheel is full", "delete a workspace in Settings first"
            )
            return
        for app in apps:
            if app.icon is not None and app.exe_name:
                stock_icon(app.exe_name.lower(), app.icon)
        if not workspaces.save(saved):
            self.overlay.show_notice(entry, "Could not save", "the file could not be written")
            return
        self._load_workspaces()
        self.overlay.show_notice(
            entry, "Updated" if updated else "Saved", workspace.name
        )

    # -- action ring -------------------------------------------------------

    def _actions_for(self, app) -> list:
        """The ring for a window, as fan entries."""
        exe = app.exe_name.lower()
        ring = actions.build(
            app,
            muted=self._extras.muted.get(exe),
            recent=self._extras.recent.get(exe, ()),
            topmost=actions.is_topmost(app.hwnd),
            screens=len(self._where()),
            can_close=self.cfg.close_key_enabled,
        )
        return [
            replace(app, title=a.title, action=a.id, glyph=a.glyph, note="", value=a.value)
            for a in ring
        ]

    def _act(self, entry, target, apps: list) -> None:
        """Carry out the action that was let go on."""
        kind, hwnd = entry.action, entry.hwnd
        if kind == "workspace_save":
            self._save_workspace(entry, apps)
        elif kind in ("mute", "unmute"):
            self._extras.set_muted(entry.exe_name.lower(), kind == "mute")
            name = entry.app_name or entry.exe_name
            self.overlay.show_notice(entry, "Muted" if kind == "mute" else "Unmuted", name)
        elif kind == "media":
            actions.media_command(hwnd, int(entry.value))
        elif kind == "keys":
            if activate_window(hwnd):
                self.tracker.note(hwnd)
                self._keys_due = (hwnd, str(entry.value), time.perf_counter() + 1.5)
        elif kind == "file":
            if not w.shell_execute(str(entry.value)):
                self.overlay.show_notice(entry, "Could not open it", entry.title)
        elif kind == "launch":
            self._launch(replace(entry, action="", running=False))
        elif kind in ("left", "right"):
            left, top, _right, _bottom = self.overlay.monitor
            snap_window(hwnd, kind, w.work_area_at(left, top))
            activate_window(hwnd)
            self.tracker.note(hwnd)
        elif kind in ("top", "untop"):
            self._keep_on_top(hwnd, kind == "top")
        elif kind == "screen":
            self._to_next_screen(hwnd, bool(entry.maximized))
        elif kind == "minimise":
            minimize_window(hwnd)
        elif kind == "close":
            self._close(entry)
        elif kind == "pin" and target is not None:
            self._toggle_pin(target)
        elif kind == "hide":
            self._hide_app(entry)

    def _keep_on_top(self, hwnd: int, on: bool) -> None:
        if window_is_elevated(hwnd) or w.user32.IsHungAppWindow(hwnd):
            return
        flags = w.SWP_NOMOVE | w.SWP_NOSIZE | w.SWP_NOACTIVATE
        w.user32.SetWindowPos(hwnd, w.HWND_TOPMOST if on else HWND_NOTOPMOST, 0, 0, 0, 0, flags)

    def _to_next_screen(self, hwnd: int, maximized: bool) -> None:
        """The same part of the next screen along, on the worker that may wait."""
        where = self._where()
        rect = frame_rect(hwnd)
        if rect is None or len(where) < 2:
            return
        here = workspaces._screen_of(rect, where)
        there = where[(where.index(here) + 1) % len(where)]
        spot = workspaces.Spot(
            exe="",
            box=(0.0, 0.0, 1.0, 1.0) if maximized else workspaces.to_box(rect, here.work),
            screen=there.name,
            maximized=maximized,
        )
        threading.Thread(
            target=place_window,
            args=(hwnd, workspaces.target_rect(spot, where)),
            kwargs={"maximize": maximized},
            daemon=True,
        ).start()

    def _pump_keys(self) -> None:
        """Send a waiting shortcut once it can only reach the right window."""
        if self._keys_due is None:
            return
        hwnd, chord, give_up = self._keys_due
        if time.perf_counter() > give_up or self.overlay.visible:
            self._keys_due = None
        elif foreground_hwnd() == hwnd and not actions.modifiers_down():
            self._keys_due = None
            actions.press(chord)

    def _play_sound(self, name: str) -> None:
        if not self.cfg.sound_enabled:
            return
        from . import sound

        sound.play(name)

    def _launch(self, app) -> None:
        target = app.launch or launch_target(app)
        self._launch_from = foreground_hwnd()
        if not launch_app(target, app.exe_path):
            name = app.app_name or app.exe_name or "that app"
            w.message_box(
                f"Fun Tab could not start {name}.\n\n"
                "Set a \"launch\" path for its slot in config.json if the app "
                "moved or is installed somewhere unusual.",
                flags=w.MB_OK | w.MB_ICONWARNING,
            )
            return
        self._launch_at = time.perf_counter()
        self.overlay.show_launching(app)

    def _note_foreground(self, hwnd: int) -> None:
        """Dismiss the launching card once something else takes the foreground.

        Driven by the real ``EVENT_SYSTEM_FOREGROUND`` rather than a timer, so
        the card is up for exactly as long as the start-up actually takes.
        """
        self._warm_at = time.perf_counter() + 0.4
        if self.overlay.launching is None or self.overlay.has_notice:
            return
        if time.perf_counter() - self._launch_at < 0.15:
            return  # the launch's own shell activity, not the app arriving
        if hwnd == self._launch_from or hwnd in self.overlay.own_hwnds():
            return
        self.overlay.hide_launching()

    def cancel(self) -> None:
        with self._lock:
            if self.overlay.visible:
                self.overlay.hide()

    # -- hook actions ------------------------------------------------------

    def _apply_hook_actions(self) -> None:
        for action in self.hook.drain():
            self._dispatch(action)

    def _dispatch(self, action) -> None:
        kind = action.kind
        value = action.value
        overlay = self.overlay

        if kind == hook_actions.PREPARE:
            overlay.prepare_backdrop()
            return

        if kind == hook_actions.OPEN:
            options = value if isinstance(value, dict) else {}
            self.open_wheel(
                sticky=bool(options.get("sticky")),
                reverse=bool(options.get("reverse")),
                same_app=bool(options.get("same_app")),
            )
            return

        if not overlay.visible:
            return

        if kind == hook_actions.CYCLE:
            if overlay.fan_kind == "actions" or (overlay.fan_kind and overlay._fan_pinned):
                overlay.fan_step(int(value))
            else:
                overlay.cycle(int(value))
            self._play_sound("cycle")
        elif kind == hook_actions.COMMIT:
            self.commit()
        elif kind == hook_actions.CANCEL:
            if not overlay.cancel_drag() and not overlay.close_ring():
                self.cancel()
        elif kind == hook_actions.ACTIONS:
            overlay.toggle_actions()
        elif kind == hook_actions.CLEAR:
            overlay.clear_query()
        elif kind == hook_actions.TYPE:
            overlay.type_query(str(value))
        elif kind == hook_actions.BACKSPACE:
            overlay.backspace_query()
        elif kind == hook_actions.FIRST:
            overlay.first()
        elif kind == hook_actions.LAST:
            overlay.last()
        elif kind == hook_actions.SAME_APP:
            overlay.cycle_same_app(int(value))
            self._play_sound("cycle")
        elif kind == hook_actions.JUMP:
            if overlay.fan_kind in ("actions", "workspaces"):
                if overlay.fan_jump(int(value)):
                    self.commit()
            elif overlay.jump(int(value)):
                self.commit()
        elif kind == hook_actions.CLOSE:
            self._close_selected()

    def _dialog(self, text: str, flags: int) -> int:
        """A message box over the open wheel, which otherwise swallows its keys."""
        self.hook.modal = True
        try:
            return w.message_box(text, flags=flags)
        finally:
            self.hook.modal = False

    def _close_selected(self) -> None:
        app = self.overlay.selected_app()
        if app is None or not app.hwnd:
            return  # a closed pin, or "new window": nothing open to close
        if not self._may_close(app):
            return
        hwnd = self.overlay.request_close_selected()
        if hwnd:
            self._finish_close(hwnd)

    def _close(self, app) -> None:
        """Close from the action ring, where the wheel is already gone."""
        if self._may_close(app):
            self._finish_close(app.hwnd)

    def _may_close(self, app) -> bool:
        """Ask the first time each session."""
        if self.cfg.close_confirm and not self._close_confirmed_session:
            title = (
                (app.app_name or app.exe_name)
                if app.action
                else app.label(title_privacy=self.cfg.title_privacy)
            )
            question = (
                f"Close “{title}”?\n\n"
                "Further closes this session will not ask again."
            )
            flags = w.MB_YESNO | w.MB_ICONQUESTION
            if self._dialog(question, flags) != w.IDYES:
                return False
            self._close_confirmed_session = True
        return True

    def _finish_close(self, hwnd: int) -> None:
        if close_window(hwnd):
            self.tracker.forget(hwnd)
        else:
            self._dialog(
                "That window belongs to an elevated app, so Fun Tab "
                "cannot close it.",
                w.MB_OK | w.MB_ICONWARNING,
            )

    def _persist_config(self) -> None:
        self.cfg.save()
        self._config_stamp = _config_stamp()

    def _hide_selected_app(self) -> None:
        app = self.overlay.selected_slice()
        if app is None or not app.exe_name:
            return
        self._hide_app(app)
        self.overlay.drop_exe(app.exe_name.lower())

    def _hide_app(self, app) -> None:
        name = app.exe_name.lower()
        if name and name not in self.cfg.exclude_exes:
            self.cfg.exclude_exes = list(self.cfg.exclude_exes) + [name]
            self.cfg.clamp()
            self._persist_config()

    def _toggle_pin_selected(self) -> None:
        """Give the aimed app a lane slot, or take its slot away.

        The launch identity is recorded now, while the app is running and can be
        asked what it is. Resolving it later would mean resolving it from a
        closed app, which is the one situation where there is nothing to ask.
        """
        app = self.overlay.selected_slice()
        if app is None or not (app.exe_name or app.aumid):
            return
        self._toggle_pin(app)
        if not self.overlay._query:
            self.overlay._refresh_visible(keep_hwnd=app.hwnd)

    def _toggle_pin(self, app) -> None:
        name = app.exe_name.lower()
        slots = [dict(slot) for slot in self.cfg.slots]
        matched = [
            slot
            for slot in slots
            if (slot.get("exe") or "").lower() == name
            or (app.aumid and (slot.get("aumid") or "") == app.aumid)
        ]
        if matched:
            slots = [slot for slot in slots if slot not in matched]
        else:
            slot = {"index": len(slots)}
            if name:
                slot["exe"] = name
            if app.aumid:
                slot["aumid"] = app.aumid
            launch = app.launch or launch_target(app)
            if launch:
                slot["launch"] = launch
            if app.app_name:
                slot["label"] = app.app_name
            if name and app.icon is not None:
                stock_icon(name, app.icon)
            slots.append(slot)
        self.cfg.slots = slots
        self.cfg.clamp()
        self._persist_config()

    def _slice_menu(self) -> None:
        """Right-click on a slice: hide, pin, close, minimise."""
        app = self.overlay.selected_slice()
        if app is None or app.action or not self.overlay.hwnd:
            return
        menu = w.user32.CreatePopupMenu()
        if not menu:
            return
        hide_id, pin_id, close_id, min_id, dismiss_id = 1, 2, 3, 4, 5
        pin_label = "Unpin this app" if app.is_pinned else "Pin this app"
        self._menu_open = True
        self.hook.modal = True
        try:
            w.user32.AppendMenuW(menu, w.MF_STRING, hide_id, "Hide this app")
            w.user32.AppendMenuW(menu, w.MF_STRING, pin_id, pin_label)
            w.user32.AppendMenuW(menu, w.MF_SEPARATOR, 0, None)
            w.user32.AppendMenuW(menu, w.MF_STRING, close_id, "Close window")
            w.user32.AppendMenuW(menu, w.MF_STRING, min_id, "Minimise window")
            w.user32.AppendMenuW(menu, w.MF_SEPARATOR, 0, None)
            w.user32.AppendMenuW(menu, w.MF_STRING, dismiss_id, "Cancel")
            point = w.POINT()
            w.user32.GetCursorPos(ctypes.byref(point))
            w.user32.SetForegroundWindow(self.overlay.hwnd)
            choice = int(
                w.user32.TrackPopupMenu(
                    menu,
                    w.TPM_RIGHTBUTTON | w.TPM_RETURNCMD,
                    point.x,
                    point.y,
                    0,
                    self.overlay.hwnd,
                    None,
                )
            )
            w.user32.PostMessageW(self.overlay.hwnd, w.WM_NULL, 0, 0)
        finally:
            w.user32.DestroyMenu(menu)
            self._menu_open = False
            self.hook.modal = False
        if choice == hide_id:
            self._hide_selected_app()
        elif choice == pin_id:
            self._toggle_pin_selected()
        elif choice == close_id:
            self._close_selected()
        elif choice == min_id:
            hwnd = self.overlay.request_close_selected()
            if hwnd:
                minimize_window(hwnd)
        elif choice == dismiss_id:
            self.cancel()

    def toggle_pause(self) -> None:
        self.set_paused(not self._paused_manually)

    def set_paused(self, paused: bool) -> None:
        self._paused_manually = bool(paused)
        if self._paused_manually:
            self.cancel()
            if self.hook.installed:
                self.hook.uninstall()
        else:
            self._refresh_compat()
        if self._tray is not None:
            self._tray.set_paused(self._paused_manually)

    def show_about(self) -> None:
        from . import __version__

        w.message_box(
            f"Fun Tab {__version__}\n\n"
            "A GTA-style radial Alt+Tab for Windows.\n\n"
            "Hold your open shortcut, flick the mouse, let go.",
            flags=w.MB_OK | w.MB_ICONINFORMATION,
        )

    # -- tray --------------------------------------------------------------

    def _start_tray(self) -> None:
        from .tray import TrayIcon

        tray = TrayIcon(self)
        if not tray.install():
            tray.uninstall()
            w.message_box(
                "Fun Tab is running, but the tray icon could not be shown.\n\n"
                "Run Fun Tab again and choose No if you want to quit it."
            )
            return
        self._tray = tray

    # -- message loop ------------------------------------------------------

    def _message_loop(self) -> None:
        msg = w.MSG()
        QS_ALLINPUT = 0x04FF
        frame_ms = max(2, int(1000 / max(30, self.cfg.max_fps)))

        while self._running:
            # The hook wakes us with PostThreadMessage, so idling long is free.
            busy = self.overlay.visible or self.overlay.landing or self._keys_due is not None
            timeout = frame_ms if busy else 100 if self.overlay.has_notice else 1000
            w.user32.MsgWaitForMultipleObjects(0, None, False, timeout, QS_ALLINPUT)

            # Saving in the settings window shows up here, without the user
            # having to know that "reload" is a thing.
            if self._reload_requested or (
                not self.overlay.visible and self._config_file_edited()
            ):
                self._reload_requested = False
                self.reload_config()
                frame_ms = max(2, int(1000 / max(30, self.cfg.max_fps)))

            self._apply_hook_actions()
            self._maybe_announce_update()
            self._pump_keys()
            self.overlay.pump_notice()

            while w.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                if msg.message == w.WM_QUIT:
                    self._running = False
                    break
                w.user32.TranslateMessage(ctypes.byref(msg))
                w.user32.DispatchMessageW(ctypes.byref(msg))

            if self.overlay.visible:
                # Commit when the open hold is gone (Alt, modifiers, mouse, …).
                # Checking Alt alone used to kill custom chords like Ctrl+Shift+U
                # the moment they opened, because Alt was never held.
                if (
                    not self.overlay.sticky
                    and not self._menu_open
                    and time.perf_counter() - self.overlay._shown_at >= 0.25
                    and self.hook.hold_released()
                ):
                    self.commit()
                else:
                    self.overlay.pump_idle()
            elif self.overlay.landing:
                self.overlay.pump_landing()
            else:
                if (
                    self.overlay.launching is not None
                    and not self.overlay.has_notice
                    and time.perf_counter() - self._launch_at > LAUNCH_TIMEOUT
                ):
                    # The foreground event is the normal way out; this only
                    # catches an app that started without ever taking focus.
                    self.overlay.hide_launching()
                self._refresh_compat()
                self._keep_warm()

        self.hook.uninstall()
        self.tracker.uninstall()
        self.overlay.destroy()
        if self._tray is not None:
            try:
                self._tray.uninstall()
            except Exception:
                pass


def main() -> int:
    if sys.argv[1:2] == ["--settings"]:
        sys.argv = [sys.argv[0], *sys.argv[2:]]
        from .settings_ui import main as settings_main

        return settings_main()

    w.enable_dpi_awareness()
    _hide_console()

    mutex = w.kernel32.CreateMutexW(None, False, "Local\\FunTabAltTabMutex")
    if w.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        from .tray import offer_to_replace_running

        if not offer_to_replace_running():
            if mutex:
                w.kernel32.CloseHandle(mutex)
            return 0
        # Our handle kept the mutex alive, so from here this copy owns it.

    if not _ensure_consent():
        if mutex:
            w.kernel32.CloseHandle(mutex)
        return 0

    from . import autostart

    autostart.follow_this_copy()

    app = FunTabApp()
    try:
        app.start()
    except KeyboardInterrupt:
        app.shutdown()
    finally:
        if mutex:
            w.kernel32.CloseHandle(mutex)
    return 0


def _ensure_consent() -> bool:
    """First-run disclosure. False means the user cancelled."""
    cfg = Config.load()
    if cfg.consent_version >= CONSENT_VERSION:
        return True
    flags = w.MB_OKCANCEL | w.MB_ICONINFORMATION
    if w.message_box(CONSENT_TEXT, flags=flags) != w.IDOK:
        return False
    cfg.consent_version = CONSENT_VERSION
    cfg.save()
    return True


if __name__ == "__main__":
    raise SystemExit(main())
