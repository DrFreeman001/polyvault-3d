"""Pure-Python Win32 System Tray icon manager (zero external dependencies)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any


class SystemTrayManager:
    """Native Windows System Tray icon with bilingual popup menu and clean server shutdown."""

    def __init__(
        self,
        *,
        title: str = "PolyVault 3D — Studio & Bibliothèque 3D",
        icon_path: Path | None = None,
        on_open: Callable[[], None] | None = None,
        on_scan: Callable[[], None] | None = None,
        on_open_data: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        lang: str = "fr",
        enabled: bool = True,
    ) -> None:
        self.title = str(title)[:120]
        self.icon_path = Path(icon_path) if icon_path else None
        self.on_open = on_open
        self.on_scan = on_scan
        self.on_open_data = on_open_data
        self.on_quit = on_quit
        self.lang = str(lang or "fr").lower()
        self.enabled = bool(enabled and os.name == "nt")
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._wndproc_ref: Any = None

    def start(self) -> bool:
        if not self.enabled:
            return False
        if self._thread is not None and self._thread.is_alive():
            return True
        self._stopped.clear()
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_loop, name="PolyVaultTray", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=3.0)
        return self._hwnd != 0

    def stop(self) -> None:
        self._stopped.set()
        if not self.enabled or not self._hwnd:
            return
        try:
            import ctypes

            WM_CLOSE = 0x0010
            ctypes.windll.user32.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        except Exception:
            pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32

        WM_DESTROY = 0x0002
        WM_CLOSE = 0x0010
        WM_COMMAND = 0x0111
        WM_USER = 0x0400
        WM_TRAYICON = WM_USER + 20
        WM_LBUTTONDBLCLK = 0x0203
        WM_RBUTTONUP = 0x0205
        WM_CONTEXTMENU = 0x007B

        NIM_ADD = 0x00000000
        NIM_DELETE = 0x00000002
        NIF_MESSAGE = 0x00000001
        NIF_ICON = 0x00000002
        NIF_TIP = 0x00000004

        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x00000010
        LR_DEFAULTSIZE = 0x00000040
        IDI_APPLICATION = 32512
        MF_STRING = 0x00000000
        MF_SEPARATOR = 0x00000800
        TPM_LEFTALIGN = 0x0000
        TPM_BOTTOMALIGN = 0x0020
        TPM_RIGHTBUTTON = 0x0002

        CMD_OPEN = 1001
        CMD_SCAN = 1002
        CMD_DATA = 1003
        CMD_QUIT = 1004

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSEXW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
                ("hIconSm", wintypes.HICON),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
            ]

        class POINT(ctypes.Structure):
            _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.LoadIconW.restype = wintypes.HICON
        user32.CreatePopupMenu.restype = wintypes.HMENU
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        hinstance = kernel32.GetModuleHandleW(None)
        hicon = None
        if self.icon_path and self.icon_path.is_file():
            hicon = user32.LoadImageW(
                None,
                str(self.icon_path),
                IMAGE_ICON,
                0,
                0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE,
            )
        if not hicon:
            hicon = user32.LoadIconW(None, IDI_APPLICATION)

        is_en = self.lang.startswith("en")
        lbl_open = "Open PolyVault 3D" if is_en else "Ouvrir PolyVault 3D"
        lbl_scan = "Scan Drives / Models" if is_en else "Scanner les disques"
        lbl_data = "Open Data Folder" if is_en else "Ouvrir le dossier de données"
        lbl_quit = "Quit PolyVault 3D" if is_en else "Quitter PolyVault 3D"

        def _spawn(cb: Callable[[], None] | None) -> None:
            if cb is not None:
                threading.Thread(target=cb, daemon=True).start()

        def _show_menu(hwnd: int) -> None:
            hmenu = user32.CreatePopupMenu()
            if not hmenu:
                return
            try:
                user32.AppendMenuW(hmenu, MF_STRING, CMD_OPEN, lbl_open)
                user32.AppendMenuW(hmenu, MF_STRING, CMD_SCAN, lbl_scan)
                user32.AppendMenuW(hmenu, MF_STRING, CMD_DATA, lbl_data)
                user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
                user32.AppendMenuW(hmenu, MF_STRING, CMD_QUIT, lbl_quit)
                pt = POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                user32.SetForegroundWindow(hwnd)
                user32.TrackPopupMenu(
                    hmenu,
                    TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON,
                    pt.x,
                    pt.y,
                    0,
                    hwnd,
                    None,
                )
            finally:
                user32.DestroyMenu(hmenu)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            if msg == WM_TRAYICON:
                ev = lparam & 0xFFFF
                if ev == WM_LBUTTONDBLCLK:
                    _spawn(self.on_open)
                    return 0
                if ev in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    _show_menu(hwnd)
                    return 0
            elif msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == CMD_OPEN:
                    _spawn(self.on_open)
                    return 0
                if cmd == CMD_SCAN:
                    _spawn(self.on_scan)
                    return 0
                if cmd == CMD_DATA:
                    _spawn(self.on_open_data)
                    return 0
                if cmd == CMD_QUIT:
                    _spawn(self.on_quit)
                    user32.DestroyWindow(hwnd)
                    return 0
            elif msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = WNDPROC(_wndproc)
        class_name = f"PolyVault3DTrayClass_{os.getpid()}_{id(self)}"
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._wndproc_ref
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        wc.hIcon = hicon

        if not user32.RegisterClassExW(ctypes.byref(wc)):
            self._ready.set()
            return

        hwnd = user32.CreateWindowExW(
            0,
            class_name,
            "PolyVault 3D Tray",
            0,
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
            self._ready.set()
            return

        self._hwnd = int(hwnd)
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = hicon
        nid.szTip = self.title

        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while not self._stopped.is_set():
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
            self._hwnd = 0
