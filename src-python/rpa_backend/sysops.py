"""DictaScript's cursor query. No platform shell or background capture helpers."""
from __future__ import annotations

import ctypes
import sys


def cursor_pos() -> tuple[int, int]:
    if sys.platform == "darwin":
        try:
            class _CGPoint(ctypes.Structure):
                _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

            cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
            cg.CGEventCreate.argtypes = [ctypes.c_void_p]
            cg.CGEventCreate.restype = ctypes.c_void_p
            cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
            cg.CGEventGetLocation.restype = _CGPoint
            cg.CFRelease.argtypes = [ctypes.c_void_p]
            cg.CFRelease.restype = None
            evt = cg.CGEventCreate(None)
            if evt:
                try:
                    pt = cg.CGEventGetLocation(evt)
                    return int(round(pt.x)), int(round(pt.y))
                finally:
                    cg.CFRelease(evt)
        except Exception:
            pass
        return 0, 0

    from ctypes import wintypes

    pt = wintypes.POINT()
    if not ctypes.windll.user32.GetCursorPos(ctypes.byref(pt)):
        raise OSError('无法确认当前鼠标位置。')
    return int(pt.x), int(pt.y)
