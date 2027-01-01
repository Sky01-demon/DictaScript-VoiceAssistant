# -*- coding: utf-8 -*-
"""A fixed fake desktop, so default macOS tests do not depend on what is open.

Set DICTASCRIPT_LIVE_GUI_TESTS=1 (as CI does) to run the same tests against the
real desktop instead.
"""
from __future__ import annotations

import os
from types import SimpleNamespace as NS
from unittest.mock import patch

LIVE_GUI = os.environ.get("DICTASCRIPT_LIVE_GUI_TESTS") == "1"

APP_PID = 999_999  # macOS never hands out a pid this high
FRONT_HWND = 501


def _box(x, y, w, h):
    return NS(x=x, y=y, width=w, height=h)


def _element(role, box, **attrs):
    return {"AXRole": role, "AXPosition": box, "AXSize": box, **attrs}


def _window_row(hwnd, title, box):
    return {
        "kCGWindowNumber": hwnd, "kCGWindowName": title, "kCGWindowOwnerName": "Notes",
        "kCGWindowOwnerPID": APP_PID, "kCGWindowLayer": 0, "kCGWindowAlpha": 1.0, "kCGWindowIsOnscreen": True,
        "kCGWindowBounds": {"X": box.x, "Y": box.y, "Width": box.width, "Height": box.height},
    }


def _ax_window(hwnd, title, box, children=()):
    return _element("AXWindow", box, AXTitle=title, AXWindowNumber=hwnd, AXChildren=list(children))


_FRONT, _BACK = _box(100, 80, 700, 500), _box(300, 200, 600, 400)
_ROWS = [_window_row(FRONT_HWND, "Shopping list", _FRONT), _window_row(502, "Ideas", _BACK)]
_APP = {"AXRole": "AXApplication", "AXWindows": [
    _ax_window(FRONT_HWND, "Shopping list", _FRONT, [
        _element("AXButton", _box(120, 100, 60, 24), AXTitle="Save"),
        _element("AXTextField", _box(120, 140, 300, 24), AXTitle="Title", AXValue="Milk"),
    ]),
    _ax_window(502, "Ideas", _BACK),
]}
_APP["AXFocusedWindow"] = _APP["AXWindows"][0]


def use_fake_desktop(case) -> None:
    """Replace windows, AX tree, displays and frontmost app until ``case`` ends."""
    if LIVE_GUI:
        return
    try:
        import AppKit
        import ApplicationServices
        import Quartz
    except ImportError:
        return  # without PyObjC the code under test cannot reach the desktop either

    workspace = NS(
        frontmostApplication=lambda: NS(processIdentifier=lambda: APP_PID),
        URLForApplicationToOpenURL_=lambda _url: None,
    )
    for module, fakes in {
        Quartz: {
            "CGWindowListCopyWindowInfo": lambda _options, _window: _ROWS,
            "CGMainDisplayID": lambda: 1,
            "CGDisplayBounds": lambda _display: NS(origin=NS(x=0, y=0), size=NS(width=1440, height=900)),
        },
        ApplicationServices: {
            "AXIsProcessTrusted": lambda: True,
            "AXUIElementCreateApplication": lambda pid: _APP if pid == APP_PID else {},
            "AXUIElementCreateSystemWide": dict,
            "AXUIElementSetMessagingTimeout": lambda _elem, _seconds: 0,
            "AXUIElementCopyAttributeValue":
                lambda elem, attr, _out: (0, elem[attr]) if attr in elem else (-25212, None),
            "AXValueGetValue": lambda value, _type, _out: (True, value),
        },
        AppKit: {"NSWorkspace": NS(sharedWorkspace=lambda: workspace)},
    }.items():
        for name, fake in fakes.items():
            patcher = patch.object(module, name, fake)
            patcher.start()
            case.addCleanup(patcher.stop)
