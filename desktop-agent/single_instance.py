# -*- coding: utf-8 -*-
"""Windows single-instance guard for the DictaScript voice GUI.

CLI modes (--wav / --dry-run / --help) must never call this module: only the
long-running WebView2 GUI owns the named mutex.  A second GUI launch wakes the
existing topmost window (without taking keyboard focus) and exits.
"""
from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes
from app_icon import VOICE_APP_ID, VOICE_NAME

MUTEX_NAME = rf"Local\{VOICE_APP_ID}.GUI.Singleton.v1"
ERROR_ALREADY_EXISTS = 183
_HANDLE: int = 0


def acquire_gui_instance(name: str = MUTEX_NAME) -> tuple[bool, str]:
    """Return (is_first_instance, detail). Keeps the mutex handle alive in-process."""
    if sys.platform != "win32":
        import macos_platform
        return macos_platform.acquire_gui_lock(name)
    global _HANDLE
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k32.CreateMutexW.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.CreateMutexW(None, False, str(name))
        err = ctypes.get_last_error()
        if not h:
            return True, f"CreateMutexW failed ({err}); continuing without lock"
        if err == ERROR_ALREADY_EXISTS:
            try:
                k32.CloseHandle(h)
            except Exception:
                pass
            return False, "already running"
        _HANDLE = int(h)
        return True, "first instance"
    except Exception as exc:  # noqa: BLE001
        return True, f"single-instance guard unavailable: {type(exc).__name__}: {exc}"


def notify_existing_instance(title: str = VOICE_NAME, wait_s: float = 2.5) -> bool:
    """Show the existing topmost window without activating it. Returns found."""
    if sys.platform != "win32":
        import macos_platform
        return macos_platform.notify_existing_app(MUTEX_NAME)
    try:
        u32 = ctypes.windll.user32
        u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u32.FindWindowW.restype = wintypes.HWND
        u32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                     ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        u32.SetWindowPos.restype = wintypes.BOOL
        u32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u32.ShowWindow.restype = wintypes.BOOL
        deadline = time.time() + max(0.2, float(wait_s))
        hwnd = 0
        while time.time() < deadline:
            hwnd = int(u32.FindWindowW(None, str(title)) or 0)
            if hwnd:
                break
            time.sleep(0.1)
        if not hwnd:
            return False
        # Bring back a minimized/hidden existing window without stealing focus.
        u32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
        u32.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010 | 0x0040)
        return True
    except Exception:
        return False
