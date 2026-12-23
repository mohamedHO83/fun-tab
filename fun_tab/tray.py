"""System tray icon on the same thread as the overlay message loop.

pystray adds the icon from a helper thread. ``Shell_NotifyIcon(NIM_ADD)`` then
often fails silently, which is how Fun Tab can own Alt+Tab with no way to
quit. This module talks to the shell from the UI thread and keeps a stable
GUID so Windows 11 can remember the icon. The overflow is left alone: Fun Tab
does not pin itself next to the clock.
"""

from __future__ import annotations

import ctypes
import os
import sys
import time
import uuid
from pathlib import Path

from . import __version__, autostart
from . import win32_types as w
from .config import config_path
from .paths import asset_path
from .updates import parse_version

HOST_CLASS = "FunTabHostClass"
HOST_TITLE = "Fun Tab Host"
WHEEL_CLASS = "FunTabWheelClass"
WHEEL_TITLE = "Fun Tab"
WM_TRAYICON = w.WM_APP + 1
WM_HOST_QUIT = w.WM_APP + 2
VERSION_PROP = "FunTabVersion"
FIND_TIMEOUT = 2.0  # seconds
QUIT_TIMEOUT_MS = 5000
# Stable across runs so Explorer can keep "show on taskbar" for this app.
ICON_GUID = uuid.UUID("6e0f2c4a-8b17-4d9e-9a3c-1b2d3e4f5a60")

_ID_SETTINGS = 1
_ID_AUTOSTART = 2
_ID_PAUSE = 3
_ID_EDIT = 4
_ID_RELOAD = 5
_ID_ABOUT = 6
_ID_QUIT = 7
_ID_UPDATE = 8
_ID_WHATS_NEW = 9
_ID_UPDATE_NOW = 10


def _guid() -> w.GUID:
    guid = w.GUID()
    guid.Data1 = ICON_GUID.time_low
    guid.Data2 = ICON_GUID.time_mid
    guid.Data3 = ICON_GUID.time_hi_version
    guid.Data4 = (ctypes.c_ubyte * 8).from_buffer_copy(ICON_GUID.bytes[8:])
    return guid


def find_running_instance() -> int:
    hwnd = w.user32.FindWindowW(HOST_CLASS, HOST_TITLE)
    if hwnd:
        return int(hwnd)
    hwnd = w.user32.FindWindowW(WHEEL_CLASS, WHEEL_TITLE)
    return int(hwnd or 0)


def ask_running_instance_to_quit() -> bool:
    """Tell the already-running copy to shut down. True if the message went out."""
    host = w.user32.FindWindowW(HOST_CLASS, HOST_TITLE)
    if host:
        return bool(w.user32.PostMessageW(host, WM_HOST_QUIT, 0, 0))
    wheel = w.user32.FindWindowW(WHEEL_CLASS, WHEEL_TITLE)
    if wheel:
        return bool(w.user32.PostMessageW(wheel, w.WM_CLOSE, 0, 0))
    return False


def _pack_version(version: str) -> int:
    """'0.6.1' as one integer, because a window property holds only that."""
    major, minor, patch = (*parse_version(version), 0, 0, 0)[:3]
    return (major << 20) | (minor << 10) | patch


def _running_version(hwnd: int) -> str:
    """Version the running copy published, or "" (copies before 0.6.1 do not)."""
    packed = int(w.user32.GetPropW(hwnd, VERSION_PROP) or 0)
    if not packed:
        return ""
    return f"{packed >> 20}.{(packed >> 10) & 1023}.{packed & 1023}"


def _window_pid(hwnd: int) -> int:
    pid = w.wintypes.DWORD(0)
    w.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _wait_for_running_instance() -> int:
    """The mutex is taken before the windows exist, so a fresh copy needs a moment."""
    deadline = time.monotonic() + FIND_TIMEOUT
    while True:
        hwnd = find_running_instance()
        if hwnd or time.monotonic() >= deadline:
            return hwnd
        time.sleep(0.05)


def stop_running_instance() -> bool:
    """Close the running copy, whatever its version. True once it has exited.

    It is asked first. A copy that does not answer in time is ended, because
    two copies cannot both own Alt+Tab.
    """
    hwnd = _wait_for_running_instance()
    pid = _window_pid(hwnd) if hwnd else 0
    if not pid:
        return False
    # Opened before asking, so the pid cannot be reused under us.
    handle = w.kernel32.OpenProcess(w.SYNCHRONIZE | w.PROCESS_TERMINATE, False, pid)
    if not handle:
        return False  # already gone, or running as administrator
    try:
        ask_running_instance_to_quit()
        if w.kernel32.WaitForSingleObject(handle, QUIT_TIMEOUT_MS) == w.WAIT_OBJECT_0:
            return True
        w.kernel32.TerminateProcess(handle, 1)
        return w.kernel32.WaitForSingleObject(handle, 2000) == w.WAIT_OBJECT_0
    finally:
        w.kernel32.CloseHandle(handle)


def _replace_question(hwnd: int) -> str:
    running = _running_version(hwnd) if hwnd else ""
    if running == __version__:
        headline = f"Fun Tab {running} is already running."
        action = "Restart it using the copy you just opened?"
    else:
        name = f"Fun Tab {running}" if running else "Another version of Fun Tab"
        headline = f"{name} is already running."
        action = f"Replace it with the version you just opened ({__version__})?"
    path = w.process_image_path(_window_pid(hwnd)) if hwnd else ""
    # From source the image is only the Python interpreter, which says nothing.
    if path and not Path(path).name.lower().startswith("python"):
        headline += f"\n{path}"
    return (
        f"{headline}\n\n{action}\n\n"
        f"Yes: close it and start {__version__}\n"
        "No: close it and start nothing\n"
        "Cancel: leave it running"
    )


def offer_to_replace_running() -> bool:
    """Second launch: True if the first copy is gone and this one should start.

    "No" still only quits, which is the way out when the tray icon is missing.
    """
    answer = w.message_box(
        _replace_question(_wait_for_running_instance()),
        flags=w.MB_YESNOCANCEL | w.MB_ICONQUESTION,
    )
    if answer not in (w.IDYES, w.IDNO):
        return False
    # It may have been quit from the tray while the question was up.
    if not stop_running_instance() and find_running_instance():
        w.message_box(
            "Could not close the running copy.\n\n"
            "It may be running as administrator. End Fun Tab in Task Manager "
            "(pythonw.exe when it runs from source), then start it again.",
            flags=w.MB_OK | w.MB_ICONWARNING,
        )
        return False
    return answer == w.IDYES


def demote_notify_icon(executable: str) -> bool:
    """Clear a leftover pin so the icon can sit under ^ like anything else."""
    import winreg

    exe = os.path.normcase(os.path.abspath(executable))
    try:
        root = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Control Panel\NotifyIconSettings",
            0,
            winreg.KEY_READ,
        )
    except OSError:
        return False

    demoted = False
    index = 0
    while True:
        try:
            name = winreg.EnumKey(root, index)
        except OSError:
            break
        index += 1
        try:
            sub = winreg.OpenKey(root, name, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE)
        except OSError:
            continue
        with sub:
            try:
                path, _ = winreg.QueryValueEx(sub, "ExecutablePath")
            except OSError:
                continue
            if os.path.normcase(os.path.abspath(str(path))) != exe:
                continue
            try:
                winreg.SetValueEx(sub, "IsPromoted", 0, winreg.REG_DWORD, 0)
                demoted = True
            except OSError:
                continue
    return demoted


class TrayIcon:
    def __init__(self, app) -> None:
        self.app = app
        self.hwnd = 0
        self._hicon = 0
        self._own_icon = False
        self._wndproc = None
        self._taskbar_created = 0
        self._update_url: str | None = None
        self._update_version: str = ""
        self._update_notes: str = ""

    def install(self) -> bool:
        hinstance = w.kernel32.GetModuleHandleW(None)
        self._wndproc = self._make_proc()
        wc = w.WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(w.WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = HOST_CLASS
        w.user32.RegisterClassExW(ctypes.byref(wc))

        hwnd = w.user32.CreateWindowExW(
            w.WS_EX_TOOLWINDOW,
            HOST_CLASS,
            HOST_TITLE,
            w.WS_POPUP,
            0,
            0,
            0,
            0,
            None,
            None,
            hinstance,
            None,
        )
        if not hwnd:
            return False
        self.hwnd = int(hwnd)
        w.user32.SetPropW(self.hwnd, VERSION_PROP, _pack_version(__version__))
        self._hicon = self._load_icon()
        self._taskbar_created = int(w.user32.RegisterWindowMessageW("TaskbarCreated"))
        if not self._add_icon(announce=True):
            return False
        demote_notify_icon(sys.executable)
        return True

    def set_paused(self, paused: bool) -> None:
        """Update the tray tooltip so a paused copy is obvious."""
        if not self.hwnd:
            return
        nid = self._nid(w.NIF_TIP | w.NIF_GUID | w.NIF_SHOWTIP)
        nid.szTip = "Fun Tab (paused)" if paused else "Fun Tab"
        if w.shell32.Shell_NotifyIconW(w.NIM_MODIFY, ctypes.byref(nid)):
            return
        nid.uFlags &= ~w.NIF_GUID
        nid.uID = 1
        w.shell32.Shell_NotifyIconW(w.NIM_MODIFY, ctypes.byref(nid))

    def notify_update(self, version: str, url: str, notes: str = "") -> None:
        """A balloon plus standing menu items, the one time a newer release
        is confirmed. Called from the UI thread, same as everything else that
        talks to the shell — the lookup itself runs on a worker thread."""
        self._update_url = url
        self._update_version = version
        self._update_notes = notes.strip()
        if not self.hwnd:
            return
        nid = self._nid(w.NIF_INFO)
        nid.szInfoTitle = "Fun Tab update available"
        nid.szInfo = f"Version {version} is ready. Right-click the tray icon for details."
        nid.dwInfoFlags = w.NIIF_INFO | w.NIIF_NOSOUND
        if w.shell32.Shell_NotifyIconW(w.NIM_MODIFY, ctypes.byref(nid)):
            return
        nid.uFlags &= ~w.NIF_GUID
        nid.uID = 1
        w.shell32.Shell_NotifyIconW(w.NIM_MODIFY, ctypes.byref(nid))

    def uninstall(self) -> None:
        if self.hwnd:
            nid = self._nid(0)
            w.shell32.Shell_NotifyIconW(w.NIM_DELETE, ctypes.byref(nid))
            if w.user32.IsWindow(self.hwnd):
                w.user32.DestroyWindow(self.hwnd)
        if self._own_icon and self._hicon:
            w.user32.DestroyIcon(self._hicon)
        self.hwnd = 0
        self._hicon = 0

    def _add_icon(self, *, announce: bool) -> bool:
        flags = w.NIF_MESSAGE | w.NIF_ICON | w.NIF_TIP | w.NIF_GUID | w.NIF_SHOWTIP
        if announce:
            flags |= w.NIF_INFO
        nid = self._nid(flags)
        if announce:
            nid.szInfoTitle = "Fun Tab"
            nid.szInfo = (
                "Click this icon for settings or to quit. "
                "If you do not see it, click the ^ arrow on the taskbar."
            )
            nid.dwInfoFlags = w.NIIF_INFO | w.NIIF_NOSOUND
        if w.shell32.Shell_NotifyIconW(w.NIM_ADD, ctypes.byref(nid)):
            return True
        # Older shells reject NIF_GUID; try again as a plain uID icon.
        nid.uFlags &= ~w.NIF_GUID
        nid.uID = 1
        return bool(w.shell32.Shell_NotifyIconW(w.NIM_ADD, ctypes.byref(nid)))

    def _nid(self, flags: int) -> w.NOTIFYICONDATAW:
        nid = w.NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(w.NOTIFYICONDATAW)
        nid.hWnd = self.hwnd
        nid.uFlags = flags
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._hicon
        nid.szTip = "Fun Tab (paused)" if getattr(self.app, "_paused_manually", False) else "Fun Tab"
        nid.guidItem = _guid()
        return nid

    def _load_icon(self) -> int:
        ico = asset_path("fun-tab.ico")
        handle = 0
        if ico.exists():
            handle = int(
                w.user32.LoadImageW(
                    None,
                    str(ico),
                    w.IMAGE_ICON,
                    0,
                    0,
                    w.LR_LOADFROMFILE | w.LR_DEFAULTSIZE,
                )
                or 0
            )
            self._own_icon = bool(handle)
        if not handle:
            handle = int(w.user32.LoadIconW(None, w.IDI_APPLICATION) or 0)
            self._own_icon = False
        return handle

    def _make_proc(self):
        @w.WNDPROC
        def wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_HOST_QUIT or msg == w.WM_CLOSE:
                self.app.shutdown()
                return 0
            if msg == WM_TRAYICON:
                event = int(lparam) & 0xFFFF
                if event in (w.WM_LBUTTONUP, w.WM_LBUTTONDOWN):
                    if event == w.WM_LBUTTONUP:
                        self.app.open_settings_ui()
                    return 0
                if event == w.WM_RBUTTONUP:
                    self._popup_menu()
                    return 0
                return 0
            if self._taskbar_created and msg == self._taskbar_created:
                self._add_icon(announce=False)
                return 0
            return w.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        return wndproc

    def _popup_menu(self) -> None:
        menu = w.user32.CreatePopupMenu()
        if not menu:
            return
        try:
            w.user32.AppendMenuW(menu, w.MF_STRING, _ID_SETTINGS, "Settings…")
            w.user32.SetMenuDefaultItem(menu, _ID_SETTINGS, 0)
            w.user32.AppendMenuW(menu, w.MF_SEPARATOR, 0, None)
            if self._update_url:
                label = f"Update to {self._update_version}…" if self._update_version else "Update now…"
                w.user32.AppendMenuW(menu, w.MF_STRING, _ID_UPDATE_NOW, label)
                if self._update_notes:
                    w.user32.AppendMenuW(menu, w.MF_STRING, _ID_WHATS_NEW, "What's new…")
                w.user32.AppendMenuW(menu, w.MF_STRING, _ID_UPDATE, "Open the release page")
                w.user32.AppendMenuW(menu, w.MF_SEPARATOR, 0, None)
            auto_flags = w.MF_STRING | (
                w.MF_CHECKED if autostart.is_enabled() else w.MF_UNCHECKED
            )
            w.user32.AppendMenuW(menu, auto_flags, _ID_AUTOSTART, "Start with Windows")
            paused = bool(getattr(self.app, "_paused_manually", False))
            pause_flags = w.MF_STRING | (w.MF_CHECKED if paused else w.MF_UNCHECKED)
            pause_label = "Resume Fun Tab" if paused else "Pause Fun Tab"
            w.user32.AppendMenuW(menu, pause_flags, _ID_PAUSE, pause_label)
            w.user32.AppendMenuW(menu, w.MF_STRING, _ID_EDIT, "Edit the settings file")
            w.user32.AppendMenuW(menu, w.MF_STRING, _ID_RELOAD, "Reload settings")
            w.user32.AppendMenuW(menu, w.MF_SEPARATOR, 0, None)
            w.user32.AppendMenuW(menu, w.MF_STRING, _ID_ABOUT, "About Fun Tab")
            w.user32.AppendMenuW(menu, w.MF_STRING, _ID_QUIT, "Quit Fun Tab")

            point = w.POINT()
            w.user32.GetCursorPos(ctypes.byref(point))
            w.user32.SetForegroundWindow(self.hwnd)
            choice = int(
                w.user32.TrackPopupMenu(
                    menu,
                    w.TPM_RIGHTBUTTON | w.TPM_RETURNCMD,
                    point.x,
                    point.y,
                    0,
                    self.hwnd,
                    None,
                )
            )
            w.user32.PostMessageW(self.hwnd, w.WM_NULL, 0, 0)
        finally:
            w.user32.DestroyMenu(menu)
        self._on_command(choice)

    def _on_command(self, choice: int) -> None:
        if choice == _ID_SETTINGS:
            self.app.open_settings_ui()
        elif choice == _ID_AUTOSTART:
            autostart.toggle()
        elif choice == _ID_PAUSE:
            self.app.toggle_pause()
        elif choice == _ID_EDIT:
            path = config_path()
            if not path.exists():
                self.app.cfg.save(path)
            try:
                os.startfile(str(path))  # noqa: S606 - user-initiated
            except OSError:
                pass
        elif choice == _ID_RELOAD:
            self.app._reload_requested = True
            w.user32.PostThreadMessageW(
                int(w.kernel32.GetCurrentThreadId()), w.WM_NULL, 0, 0
            )
        elif choice == _ID_ABOUT:
            self.app.show_about()
        elif choice == _ID_UPDATE_NOW:
            self.app.update_now()
        elif choice == _ID_UPDATE:
            if self._update_url:
                try:
                    os.startfile(self._update_url)  # noqa: S606 - user-initiated
                except OSError:
                    pass
        elif choice == _ID_WHATS_NEW:
            if self._update_notes:
                w.message_box(
                    _trimmed_notes(self._update_notes),
                    title=f"Fun Tab {self._update_version}".strip(),
                    flags=w.MB_OK | w.MB_ICONINFORMATION,
                )
        elif choice == _ID_QUIT:
            self.app.shutdown()


_MAX_NOTES_CHARS = 2000


def _trimmed_notes(notes: str) -> str:
    """A `MessageBoxW` is a status dialog, not a document viewer."""
    if len(notes) <= _MAX_NOTES_CHARS:
        return notes
    return notes[:_MAX_NOTES_CHARS].rstrip() + "\n\n… (see the release page for the rest)"
