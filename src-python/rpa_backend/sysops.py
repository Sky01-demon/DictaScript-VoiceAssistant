"""DictaScript's cursor query. No platform shell or background capture helpers."""
from __future__ import annotations

import ctypes
from ctypes import wintypes


def cursor_pos() -> tuple[int, int]:
    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        raise OSError('无法确认当前鼠标位置。')
    return int(pt.x), int(pt.y)
