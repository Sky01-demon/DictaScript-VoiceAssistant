# -*- coding: utf-8 -*-
"""Voice-assistant window/taskbar icon helper (Windows, pure ctypes; no LGPL tray lib)."""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

VOICE_NAME = 'DictaScript'
CLI_STEM = 'DictaScript-CLI'
VOICE_APP_ID = 'DictaScript.Standalone.Desktop'
_HICONS: list[int] = []


def set_app_identity() -> bool:
    """Set this GUI's taskbar identity before the first native window exists."""
    if sys.platform != 'win32':
        return False
    try:
        assign = ctypes.WinDLL('shell32').SetCurrentProcessExplicitAppUserModelID
        assign.argtypes = [wintypes.LPCWSTR]
        assign.restype = ctypes.c_long
        return assign(VOICE_APP_ID) == 0
    except (AttributeError, OSError):
        return False


def _base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def icon_png_path() -> Path:
    return _base_dir() / "assets" / "voice-assistant.png"


def icon_ico_path() -> Path:
    return _base_dir() / "assets" / "voice-assistant.ico"


def apply_window_icon(hwnd: int) -> bool:
    """Set WM_SETICON big/small on a top-level window (taskbar/Alt+Tab icon)."""
    if sys.platform != "win32" or not hwnd:
        return False
    ico = icon_ico_path()
    if not ico.is_file():
        return False
    try:
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        WM_SETICON = 0x0080
        ICON_SMALL, ICON_BIG = 0, 1
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.GetSystemMetrics.argtypes = [ctypes.c_int]
        u32.GetSystemMetrics.restype = ctypes.c_int
        u32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT]
        u32.LoadImageW.restype = wintypes.HANDLE
        u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u32.SendMessageW.restype = ctypes.c_ssize_t
        # Match the shell's expected big/small metric sizes so taskbar and
        # Alt+Tab pick the sharpest matching entry inside voice-assistant.ico.
        bw, bh = u32.GetSystemMetrics(11), u32.GetSystemMetrics(12)      # SM_CXICON / SM_CYICON
        sw, sh = u32.GetSystemMetrics(49), u32.GetSystemMetrics(50)      # SM_CXSMICON / SM_CYSMICON
        big = (u32.LoadImageW(None, str(ico), IMAGE_ICON, bw, bh, LR_LOADFROMFILE) if bw and bh else 0) \
            or u32.LoadImageW(None, str(ico), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        small = (u32.LoadImageW(None, str(ico), IMAGE_ICON, sw, sh, LR_LOADFROMFILE) if sw and sh else 0) \
            or u32.LoadImageW(None, str(ico), IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE)
        if big:
            _HICONS.append(int(big))
            u32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON, ICON_BIG, big)
        if small:
            _HICONS.append(int(small))
            u32.SendMessageW(wintypes.HWND(hwnd), WM_SETICON, ICON_SMALL, small)
        return bool(big or small)
    except Exception:
        return False
