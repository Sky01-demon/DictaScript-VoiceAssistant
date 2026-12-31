#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Standalone DictaScript WebView2 assistant.

Shared by the native Tauri sidecar and the compatibility pywebview host.
The HTML/CSS/JS never calls the network directly; all model calls go through the
Python API in this module and the existing DesktopAgent / model_client.

Model profiles, scripts and per-user settings belong to this application.
No model endpoint is contacted during setup or ordinary state polling.
"""
from __future__ import annotations

import copy
import ctypes
import json
import math
import os
import re
import shutil
import sys
import threading
import time
import uuid
from ctypes import wintypes
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
if '__compiled__' not in globals() and not getattr(sys, 'frozen', False):
    for directory in (HERE, HERE.parent / 'src-python'):
        if str(directory) not in sys.path:
            sys.path.insert(0, str(directory))

import config as config_mod  # noqa: E402
import host_window  # noqa: E402
from assistant_bridge import AssistantBridge  # noqa: E402
from agent_bridge import AgentBridgeMixin  # noqa: E402
from flow_bridge import FlowBridgeMixin, _FLOW_METHOD_NAMES  # noqa: E402
from app_icon import VOICE_NAME, set_app_identity  # noqa: E402
import voice_reader  # noqa: E402
from agent import DesktopAgent, RunHooks  # noqa: E402
from config import ensure_data_dirs, save_config  # noqa: E402


class _LazyMicRecorder:
    """Defer NumPy/audio initialisation until the microphone is actually used."""

    def __call__(self, *args, **kwargs):
        from voice_input import MicRecorder as _Recorder
        return _Recorder(*args, **kwargs)


# Kept as a module attribute so existing callers and tests can replace it.
MicRecorder = _LazyMicRecorder()

from lazy_imports import LazyModule

# Phase 5: the WebView bridge itself imports in milliseconds; command-specific
# modules below resolve on first real use (see lazy_imports.load_module for the
# explicit static import statements Nuitka compiles into the engine).
model_settings = LazyModule("model_settings")
app_launch = LazyModule("app_launch")
assistant_motion = LazyModule("assistant_motion")
browser_tab = LazyModule("browser_tab")
browser_scroll = LazyModule("browser_scroll")
browser_reviews = LazyModule("browser_reviews")
model_client = LazyModule("model_client")
quick_intents = LazyModule("quick_intents")
page_export = LazyModule("page_export")
product_batch = LazyModule("product_batch")
router = LazyModule("router")
script_recorder = LazyModule("script_recorder")
safety_gate = LazyModule("safety_gate")
voice_guard = LazyModule("voice_guard")
wechat_command = LazyModule("wechat_command")
wechat_entry = LazyModule("wechat_entry")
wechat_window = LazyModule("wechat_window")

WEB_TITLE = VOICE_NAME
WEB_DIR = HERE / "web"
CSS_WIDTH_DEFAULT = 632
CSS_WIDTH_COMPACT = 460
SCREEN_MARGIN_BOTTOM = 64
SCREEN_MARGIN_SIDE = 24
_POINTER_MODE_STATUS = {
    'independent': '已使用独立指针，不会移动你的鼠标。',
    'physical': '已选择系统鼠标，使用前会逐次询问。',
    'physical_direct': '已选择直接使用系统鼠标。目标明确的普通点击不再询问，敏感操作仍需确认。',
}
_LOW_VALUE_TRANSCRIPT_RE = re.compile(
    r"^(?:嗯+|嗯哼|呃+|额+|啊+|哦+|噢+|唔+|哎+|唉+|呀+|哈+|嘿+|那个|这个|就是|然后|那么|好吧)+$"
)

# Win32 constants / prototypes
if sys.platform == "win32":
    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    gdi32.CreateEllipticRgn.argtypes = [ctypes.c_int] * 4
    gdi32.CreateEllipticRgn.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteObject.restype = wintypes.BOOL
    user32.SetWindowRgn.argtypes = [wintypes.HWND, wintypes.HANDLE, wintypes.BOOL]
    user32.SetWindowRgn.restype = ctypes.c_int
else:
    user32 = None
    gdi32 = None
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_MINIMIZE = 6
HWND_TOPMOST = -1
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_NOSENDCHANGING = 0x0400
WM_CLOSE = 0x0010
WM_NCLBUTTONDOWN = 0x00A1
HTCAPTION = 2


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", wintypes.DWORD)]


try:
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.ReleaseCapture.argtypes = []
    user32.ReleaseCapture.restype = wintypes.BOOL
    user32.SendMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.PostMessageW.argtypes = [wintypes.HWND, ctypes.c_uint, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.GetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetClassLongPtrW.restype = ctypes.c_ssize_t
    user32.SetClassLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    user32.SetClassLongPtrW.restype = ctypes.c_ssize_t
except Exception:
    pass

try:
    dwmapi = ctypes.windll.dwmapi
    dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
except Exception:
    dwmapi = None


def _screen_size() -> tuple[int, int]:
    if sys.platform == "darwin":
        import macos_platform
        return macos_platform.screen_size()
    try:
        return int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
    except Exception:
        return 1920, 1080


def _cocoa_points() -> bool:
    """True on macOS where pywebview/Cocoa window geometry is in points.

    Window dimensions on macOS are in points (1 point = 1 CSS px); they must NOT
    be multiplied by devicePixelRatio (a Retina 2x display would otherwise
    create a window twice the intended CSS size).
    """
    return sys.platform == "darwin"


def _virtual_screen_rect() -> tuple[int, int, int, int]:
    """(left, top, width, height) across all monitors (negative coords allowed)."""
    if sys.platform == "darwin":
        import macos_platform
        return macos_platform.virtual_screen_rect()
    try:
        # SM_XVIRTUALSCREEN=76, SM_YVIRTUALSCREEN=77, SM_CXVIRTUALSCREEN=78, SM_CYVIRTUALSCREEN=79
        return (int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77)),
                int(user32.GetSystemMetrics(78)), int(user32.GetSystemMetrics(79)))
    except Exception:
        w, h = _screen_size()
        return 0, 0, w, h


def _left_button_down() -> bool:
    if sys.platform == "darwin":
        try:
            import Quartz  # type: ignore
            return bool(Quartz.CGEventSourceButtonState(Quartz.kCGEventSourceStateCombinedSessionState,
                                                        Quartz.kCGMouseButtonLeft))
        except Exception:
            return True
    try:
        return bool(user32.GetAsyncKeyState(0x01) & 0x8000)
    except Exception:
        return True


def _cursor_pos() -> tuple[int, int] | None:
    if sys.platform == "darwin":
        try:
            import macos_platform
            return macos_platform.cursor_pos()
        except Exception:
            return None
    try:
        pt = wintypes.POINT()
        if user32.GetCursorPos(ctypes.byref(pt)):
            return int(pt.x), int(pt.y)
    except Exception:
        pass
    return None


_MAC_WORK_AREA_RECT: dict[str, Any] = {"rect": None}


def _work_area_for_hwnd(hwnd: int) -> tuple[int, int, int, int] | None:
    """Physical-pixel work area (rcWork) of the monitor containing/nearest hwnd.

    Uses MonitorFromWindow(MONITOR_DEFAULTTONEAREST) + GetMonitorInfoW.rcWork
    so taskbar areas are excluded, negative-coordinate monitors work, and the
    numbers stay in the same DPI context as GetWindowRect in this process.
    """
    try:
        if sys.platform == "darwin":
            # macOS：取包含该窗口（Cocoa 坐标，点）的那块显示器的可见区域
            # （扣除菜单栏与 Dock），支持多显示器与负坐标。
            import macos_platform
            rect = _MAC_WORK_AREA_RECT.get("rect")
            if rect is None:
                # 不知道窗口位置时，用鼠标所在显示器（用户正在操作的那块屏）。
                cur = _cursor_pos()
                if cur is not None:
                    rect = (int(cur[0]), int(cur[1]), 1, 1)
            return tuple(int(v) for v in macos_platform.work_area_for_rect(rect))
        if not hwnd:
            return None
        hmon = user32.MonitorFromWindow(wintypes.HWND(int(hwnd)), 2)  # DEFAULTTONEAREST
        if not hmon:
            return None
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return None
        return (int(mi.rcWork.left), int(mi.rcWork.top),
                int(mi.rcWork.right), int(mi.rcWork.bottom))
    except Exception:
        return None


# r25 edge snapping threshold in physical pixels.
SNAP_THRESHOLD_PX = 32


def _apply_window_frame(hwnd: int) -> None:
    """Windows 11: round the frameless window itself without a dark DWM border.

    WebView2 is not really transparent on Windows (the WinForms host paints a
    light background behind the page), which showed up as an ugly white box
    around the dark glass panel.  We round the native corners and leave border
    painting to CSS (.panel has its own theme-aware border).  Painting a hard
    COLORREF border here produced a 1px RGB(18,28,38) black-blue rim around the
    whole window on bright desktops and dark corner wedges beside CSS corners.
    """
    if not hwnd or dwmapi is None:
        return
    try:
        pref = ctypes.c_int(2)  # DWMWCP_ROUND
        dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        dark = ctypes.c_int(1)
        dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
        border = ctypes.c_uint(0xFFFFFFFE)  # DWMWA_COLOR_NONE: CSS draws the border
        dwmapi.DwmSetWindowAttribute(hwnd, 34, ctypes.byref(border), ctypes.sizeof(border))
    except Exception:
        pass


# r27: a bare Win32 region clips the webview, but Windows still draws DWM's
# rectangular drop shadow around the original 70x70 top-level HWND.  For the
# pure-circle mini form, temporarily disable non-client rendering and extended
# frame margins (and the legacy CS_DROPSHADOW class bit if the host set it).
# Restore the r26 normal bar frame when leaving mini.
DWMWA_NCRENDERING_POLICY = 2
DWMNCRP_DISABLED = 1
DWMNCRP_ENABLED = 2
GCL_STYLE = -26
CS_DROPSHADOW = 0x00020000
_MINI_CLASS_STYLE: dict[int, int] = {}


class _MARGINS(ctypes.Structure):
    _fields_ = [("cxLeftWidth", ctypes.c_int), ("cxRightWidth", ctypes.c_int),
                ("cyTopHeight", ctypes.c_int), ("cyBottomHeight", ctypes.c_int)]


def _dwm_set_int(hwnd: int, attr: int, value: int) -> bool:
    if dwmapi is None:
        return False
    try:
        val = ctypes.c_int(value)
        return dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0
    except Exception:
        return False


def _dwm_extend_frame(hwnd: int, margins: tuple[int, int, int, int]) -> bool:
    if dwmapi is None:
        return False
    try:
        m = _MARGINS(*margins)
        return dwmapi.DwmExtendFrameIntoClientArea(hwnd, ctypes.byref(m)) == 0
    except Exception:
        return False


def _set_mini_window_shadow(hwnd: int, mini: bool) -> None:
    """Remove only the OS rectangular projection while the window is circular."""
    if not hwnd:
        return
    if mini:
        try:
            if hwnd not in _MINI_CLASS_STYLE:
                old_style = int(user32.GetClassLongPtrW(hwnd, GCL_STYLE) or 0)
                _MINI_CLASS_STYLE[hwnd] = old_style
                if old_style & CS_DROPSHADOW:
                    user32.SetClassLongPtrW(hwnd, GCL_STYLE, old_style & ~CS_DROPSHADOW)
        except Exception:
            pass
        # Both are needed on Windows 11: disabling the policy does not clear
        # an already-extended 1px frame shadow, and zero margins alone can
        # leave the DWM non-client shadow behind.
        _dwm_extend_frame(hwnd, (0, 0, 0, 0))
        _dwm_set_int(hwnd, DWMWA_NCRENDERING_POLICY, DWMNCRP_DISABLED)
    else:
        old_style = _MINI_CLASS_STYLE.pop(hwnd, None)
        if old_style is not None and old_style & CS_DROPSHADOW:
            try:
                current = int(user32.GetClassLongPtrW(hwnd, GCL_STYLE) or 0)
                user32.SetClassLongPtrW(hwnd, GCL_STYLE, current | CS_DROPSHADOW)
            except Exception:
                pass
        # Restore the exact frame setup pywebview requested for the normal
        # panel (shadow=True + transparent=False).
        _dwm_set_int(hwnd, DWMWA_NCRENDERING_POLICY, DWMNCRP_ENABLED)
        _dwm_extend_frame(hwnd, (1, 1, 1, 1))


def _mini_region_overwritten(hwnd: int, size: tuple[int, int]) -> bool:
    """True only when a live HWND's region is a small-rect (rounded-square) region.

    Returns False when GetWindowRgn cannot read a region (NULL region or synthetic
    mock HWNDs such as 42), so unit-test ownership and failure contracts are
    unaffected. Uses private Win32 prototypes to avoid mutating shared ctypes state.
    """
    if not hwnd:
        return False
    try:
        u = ctypes.WinDLL('user32', use_last_error=True)
        g = ctypes.WinDLL('gdi32', use_last_error=True)
        u.GetWindowRgn.argtypes = [wintypes.HWND, wintypes.HANDLE]
        u.GetWindowRgn.restype = ctypes.c_int
        g.CreateRectRgn.argtypes = [ctypes.c_int] * 4
        g.CreateRectRgn.restype = wintypes.HANDLE
        g.GetRegionData.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p]
        g.GetRegionData.restype = wintypes.DWORD
        g.DeleteObject.argtypes = [wintypes.HANDLE]
        hrgn = g.CreateRectRgn(0, 0, 0, 0)
        if not hrgn:
            return False
        try:
            code = u.GetWindowRgn(int(hwnd), hrgn)
            if code <= 0:
                return False
            need = int(g.GetRegionData(hrgn, 0, None) or 0)
            if need < 32 or need > 65536:
                return False
            buf = (ctypes.c_byte * need)()
            if g.GetRegionData(hrgn, need, buf) != need:
                return False
            count = ctypes.c_uint32.from_address(ctypes.addressof(buf) + 8).value
            # Our GDI ellipse on a 56/70px window has >= 28 horizontal bands,
            # whereas DWM's async rounded-square overwrite always has ~4 bands.
            return count < max(8, int(size[0]) // 5)
        finally:
            g.DeleteObject(hrgn)
    except Exception:
        return False


def _window_region(hwnd: int, size: tuple[int, int] | None, *, inset: bool = False) -> bool:
    """Clip the native WebView host, including hit testing, not just the HTML.

    Windows 11 DWM behaviour (verified on real Tauri HWNDs): DWM attribute changes
    (NCRENDERING_POLICY, frame margins, corner preference) are applied
    asynchronously by the compositor. When DWM finishes that non-client recompute
    AFTER SetWindowRgn, it overwrites the window region with a 4px rounded
    rectangle (4 rects, area ~4884 for 70x70). This is especially visible on the
    second and later entries into mini mode after leaving mini re-enabled
    NCRENDERING.

    Therefore: (1) apply all DWM attributes first, (2) call DwmFlush() to drain
    the submitted DWM batch, (3) install the elliptic SetWindowRgn, and
    (4) run a bounded SetWindowRgn-only verification at 30/120/300ms from the
    caller's worker thread (never touches DWM again during verification, never
    polls in the steady state or during window moves). Only when GetWindowRgn
    confirms an overwrite do we re-issue SetWindowRgn with a fresh elliptic region.
    """
    if not size:
        _set_mini_window_shadow(hwnd, False)
        _apply_window_frame(hwnd)
    elif dwmapi is not None:
        _set_mini_window_shadow(hwnd, True)
        corner = ctypes.c_int(1)  # DWMWCP_DONOTROUND
        border = ctypes.c_uint(0xFFFFFFFE)  # DWMWA_COLOR_NONE
        for attr, val in ((33, corner), (34, border)):
            dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
        try:
            dwmapi.DwmFlush()
        except Exception:
            pass
    else:
        _set_mini_window_shadow(hwnd, True)
    region = None
    start = 1 if inset else 0
    if size:
        # GDI excludes the last row/column. (1,1,w,h) is symmetric about
        # (w/2,h/2) and leaves room for the layered edge's partial coverage.
        region = gdi32.CreateEllipticRgn(start, start, *size)
        if not region:
            return False
    try:
        if not user32.SetWindowRgn(hwnd, region, True):
            return False
        region = None  # Windows owns the region after a successful transfer.
    finally:
        if region:
            gdi32.DeleteObject(region)
    if size and size[0] == size[1] and size[0] >= 36:
        # Bounded guard for asynchronous DWM non-client recomputes. Runs only
        # once per mini entry / size change (never on move_only translations).
        for delay in (0.03, 0.09, 0.18):
            time.sleep(delay)
            if not _mini_region_overwritten(hwnd, size):
                continue
            again = gdi32.CreateEllipticRgn(start, start, *size)
            if not again:
                return False
            try:
                if not user32.SetWindowRgn(hwnd, again, True):
                    return False
                again = None
            finally:
                if again:
                    gdi32.DeleteObject(again)
    return True


def _error_log(text: str) -> None:
    try:
        p = Path(os.environ.get("DICTASCRIPT_DATA") or config_mod.DEFAULT_DATA_DIR) / "webui-error.log"
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except Exception:
        pass


def _looks_like_low_value_transcript(text: str) -> bool:
    """True for pure filler such as 嗯/呃/那个; never treat real commands as filler."""
    s = re.sub(r"[\s,，.。!！?？、;；:：…~～\-—]+", "", str(text or "")).lower()
    return (not s) or bool(_LOW_VALUE_TRANSCRIPT_RE.fullmatch(s))


def _panel_command(text: str, *, reading: bool) -> tuple[str, bool | None] | None:
    """Only a complete request about the assistant, never a generic 窗口 or a substring."""
    if not isinstance(text, str) or not text or len(text) > 80 or not text.isprintable():
        return None
    # Keep questions, quotes, negation and other targets intact. These ASR
    # aliases must never be applied to the actual transcript or dictated text.
    s = re.sub(r'[ ,，、]+', '', text).rstrip('。.!！~～')
    s = re.sub(r'^(?:嗯|呃|哦|那个|请你?|麻烦你?|你(?!的)|帮我|帮忙|给我|现在|直接|先|'
               r'我(?:现在)?(?:想要?|要)?让你|我(?:现在)?(?:想要?|要)){0,6}', '', s)
    s = re.sub(r'(?:一下|下)?[吧呀啊啦]?(?:谢谢你?)?$', '', s)
    # SenseVoice sometimes hears 浮窗 as 全文. A visible expanded answer
    # owns this phrase; ordinary 收起全文 always stays with the reader.
    if re.fullmatch(r'[把将]?(?:这个)?全文收起来', s):
        return ('collapse', None) if reading else ('set_mini', True)

    panel = r'(?:(?:这个?|你的?|你这个)?(?:(?:语音|桌面)?助手(?:的?(?:面板|悬?浮窗|窗口))?|面板|悬?浮窗|浮文))'
    subject = rf'[把将让]?(?:{panel}|你?自己)(?:给我|给|先)?'
    orb = r'(?:(?:迷你)?小窗|悬浮球|小球)'
    mode = rf'{orb}(?:模式|状态)?'
    switch = r'(?:(?:切换?|转|换|变|改|调|设定?|缩小?|收起|隐藏)(?:成|到|为|至)|进入|切换|开启|启用)'
    if (s in ('小窗模式', '小窗状态')
            or re.fullmatch(rf'(?:{subject})?{switch}{mode}', s)
            or re.fullmatch(rf'{subject}(?:收起来?|折叠|缩起来|缩小(?:一点|点|一些)?)', s)
            or re.fullmatch(rf'(?:收起|折叠|缩小)(?:一下|下)?{panel}', s)):
        return 'set_mini', True
    surface = rf'(?:{panel}|(?:这个)?{orb})'
    if (re.fullmatch(rf'退出{mode}|(?:关闭|取消|结束)小窗(?:模式|状态)', s)
            or re.fullmatch(rf'(?:切换?回|切换到|回到|返回|恢复到){panel}(?:模式|状态)?', s)
            or re.fullmatch(rf'(?:展开|还原|恢复)(?:一下|下)?{surface}', s)
            or re.fullmatch(rf'[把将]?{surface}(?:给我|给)?(?:展开|还原|恢复)', s)):
        return 'set_mini', False
    return None


class DesktopWebApi(FlowBridgeMixin, AssistantBridge, AgentBridgeMixin):
    """Methods exposed to JS as window.pywebview.api.* (all local; no direct network)."""

    # pywebview builds window.pywebview.api by recursively walking dir(js_api) and
    # dereferencing every public attribute that has a __module__.  Our public
    # attributes include the pywebview Window (and its .NET native object) plus the
    # whole DesktopAgent, which made that walk recurse forever and killed the app
    # right after "ready".  Whitelist exactly the bridge methods that JS may call.
    _JS_API_METHODS = (
        "js_log", "ready", "get_state", "submit", "confirm", "stop", "reader_control",
        "list_profile_models", "save_model_profile", "test_model_profile", "set_execution_style",
        "script_list", "script_preview", "script_replay", "script_save_result",
        "set_route", "set_network_mode", "set_voice_route", "pick_wav", "resize_height", "start_drag",
        "drag_start", "drag_move", "drag_end", "set_compact", "set_permanent_grant",
        "set_voice_smart_correction", "set_voice_hotwords", "set_pointer_blocked", "set_pointer_mode",
        "set_voice_cloud_config", "set_voice_corrections", "set_voice_input_device",
        "list_voice_input_devices", "list_voice_models", "voice_test_start", "voice_test_stop",
        "voice_test_cancel", "voice_test_retry", "set_voice_tts", "set_bubble_position",
        "set_ui_theme", "set_subtitle_size", "preview_file",
        "retry_last_voice", "set_voice_preferences", "discard_voice", "send_review", "set_edge_snap",
        "set_continuous", "set_mode",
        "hotkey_toggle_voice", "voice_queue_cancel",
        "minimize", "close_window", "voice_start", "voice_stop", "voice_cancel",
        "script_record_start", "script_record_stop", "script_record_status", "script_record_discard",
        "set_mini", "set_edge_auto_hide",
        "agent_pause", "agent_resume", "agent_steer", "agent_state",
        "agent_save_last", "agent_plan_list", "agent_plan_preview", "agent_plan_replay",
    ) + tuple(_FLOW_METHOD_NAMES)
    # Phase 4 preview safety: explicit extensions and size caps. Preview is
    # strictly read-only and never launches an external application.
    _PREVIEW_TEXT_EXT = frozenset({".txt", ".md", ".markdown", ".json", ".jsonl", ".csv", ".tsv",
                                   ".log", ".yaml", ".yml", ".xml", ".html", ".htm", ".ini", ".cfg",
                                   ".conf", ".py", ".js", ".css", ".sql", ".text", ".srt", ".vtt"})
    _PREVIEW_IMAGE_EXT = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
    _PREVIEW_TEXT_LIMIT = 96 * 1024

    def __dir__(self):
        return list(self._JS_API_METHODS)

    def __init__(self, cfg: dict[str, Any], config_path: str | None = None):
        self.cfg = cfg
        self.config_path = config_path or cfg.get("config_path") or None
        self.lock = threading.RLock()
        self.window = None
        self.hwnd: int | None = None
        self.dpr = 1.25
        self.css_width = CSS_WIDTH_DEFAULT
        self.css_height = 280
        self._last_h = 0
        self._last_w = 0
        self._run_started = 0.0
        self._user_dragged = False
        self._drag_state: tuple[int, int, int, int, int, int, float, int] | None = None
        # Auto-hide, mini, resize and drag must not race to write the HWND.
        self._drag_lock = self.lock
        self._drag_gen = 0
        self._capture = threading.local()
        self._capturing = False
        self._picking_wav = False
        self._mini_restore: dict[str, Any] | None = None
        self._resume_mini_epoch: int | None = None
        self._attention_disc: tuple[int, int] | None = None
        self._executing_batch = False
        self._native_layers = None
        self._assistant_cursor = None
        self._reader = voice_reader.AnswerReader(cfg)
        self._idle_snapshot = None
        self._idle_deadline = 0.
        self._idle_ticket = ''
        self._caption = None
        self._caption_persistent = False
        self._mini_clip: tuple[int, int, int] | None = None
        self._mini_edge = None
        self._expanded_width: int | None = None
        self._edge_hide_saved: tuple[int, int, int, int] | None = None
        self._edge_hide_last_activity = time.time()
        self._edge_auto_hide_thread_started = False
        self.confirm_event = threading.Event()
        self.confirm_decision: bool | None = None
        self._confirm_deadline = 0.0
        self.worker: threading.Thread | None = None
        self._recorder: MicRecorder | None = None
        self._voice_path: Path | None = None
        self._test_recorder: MicRecorder | None = None
        self._test_path: Path | None = None
        self._test_stopping = False
        self._test_started = 0.0
        self._test_last_wav = ""
        self._test_retry_target = None
        self._test_last_duration = 0.0
        self._voice_started = 0.0
        self._voice_stopping = False
        self._voice_generation = 0
        self._test_generation = 0
        self._closing = False
        self._retry_target = None
        self._submission_source = threading.local()
        self._warmup_started = False
        self._script_compile_seq = 0
        self._script_review = None
        self._flow_review = None
        self._flow_active_token = ""
        self._last_reusable = None
        self._last_reusable_id = None
        self._checking_model = False
        self._current_plan: dict[str, Any] | None = None
        self._frame_hwnd = 0
        self._last_window_shift: dict[str, Any] | None = None
        self._front_watch_started = False
        self._tts_speaking = False
        self._tts_done_evt = threading.Event()
        self._tts_done_evt.set()
        self._barge_in_pending = False
        # Experimental half-duplex follow-up: while a long task runs, a
        # hotkey/mic recording may either steer an Agent Core turn or queue
        # one next instruction to execute after the task completes cleanly.
        self._voice_followup_mode = False
        self._voice_followup_task: threading.Thread | None = None
        self._voice_followup_task_id = 0
        self._voice_followup_cancel_at = 0.0
        self._voice_queue: dict[str, Any] | None = None
        self._voice_queue_epoch = 0
        self._voice_queue_drain_pending = False
        self._main_task_seq = 0
        self._active_task_id = 0
        self._last_task_outcome: dict[str, Any] | None = None
        self._history: list[dict[str, Any]] = []
        self._history_seq = 0
        self._history_source = threading.local()
        # Last Agent Core runtime journal turn already snapshotted into a result
        # (prevents a later text-only turn from re-exposing older turn files).
        self._last_result_turn = ""
        self._continuous_epoch = 0
        self._continuous_rearm_pending = False
        self._continuous_idle_since = time.time()
        self.state: dict[str, Any] = {
            "busy": False,
            "phase": "idle",
            "status": "就绪 · 说一句话，或直接打字",
            "status_kind": "info",
            "plan": None,
            "result": None,
            "notice": None,
            "voice_recording": False,
            "voice_busy": False,
            "voice_followup_recording": False,
            "voice_followup_busy": False,
            "voice_test_active": False,
            "voice_test_busy": False,
            "voice_test_result": None,
            "voice_transcript": "",
            "voice_review": False,
            "voice_review_truncated_seconds": None,
            "last_voice_wav": "",
            "voice_can_retry": False,
            "script_last": None,
            "compact": False,
            "script_generating": False,
            "continuous": False,
            "listening_paused": False,
            "mode": "single",
            "task": None,
            "mini": False,
            "edge_hidden": False,
        }
        self.agent = DesktopAgent(cfg, hooks=RunHooks(
            status=self._hook_status,
            # This host masks the bar in the image, it never hides it. Only
            # legacy hosts which actually hide need a pre-capture settle wait.
            capture_mask_rect=self._hook_capture_mask_rect,
            clear_caption=self._clear_caption,
            before_execute=self._hook_before_execute,
            avoid_entry=self._avoid_entry,
            after_execute=self._hook_after_execute,
            confirm=self._hook_confirm,
            plan=self._hook_plan,
            show_pointer=self._show_pointer,
        ))
        try:
            self.agent.stop.add_listener(self._on_stop_request)
        except Exception:
            pass

    # ------------------------------------------------------------------ window helpers
    def _px_scale(self) -> float:
        """CSS px -> native window units.

        Windows geometry is physical pixels, so multiply by DPR. On macOS the
        Cocoa/pywebview window APIs are in points (1 point == 1 CSS px), so the
        DPR must not be applied (Retina would otherwise double the size).

        The point-based behaviour only applies when a real Cocoa pywebview
        window is attached (``self.window`` exposes ``resize``/``move`` and
        ``user32 is None``): unit tests on macOS that drive the Windows
        geometry code path keep the physical-pixel DPR scaling.
        """
        if _cocoa_points() and user32 is None:
            win = getattr(self, "window", None)
            if win is not None and callable(getattr(win, "resize", None)) and callable(getattr(win, "move", None)):
                return 1.0
        try:
            return max(1.0, float(self.dpr or 1.0))
        except Exception:
            return 1.0

    def _resolve_hwnd(self) -> int | None:
        if user32 is None:
            return 0
        if host_window.bound():
            # Never use a cached HWND, title or JS-provided metadata for Tauri.
            return host_window.resolve()
        def ours(hwnd):
            pid = wintypes.DWORD()
            return (hwnd and user32.IsWindow(hwnd) and user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
                    and host_window.is_bar(hwnd, pid.value))

        if self.hwnd:
            try:
                if user32.IsWindow(self.hwnd) and (self.window is None or ours(self.hwnd)):
                    return self.hwnd
            except Exception:
                pass
        if self.window is not None:
            try:
                native = getattr(self.window, "native", None)
                h = getattr(native, "Handle", None) or getattr(native, "handle", None)
                if h and ours(int(h)):
                    self.hwnd = int(h)
                    return self.hwnd
            except Exception:
                pass
            try:
                h = user32.FindWindowW(None, WEB_TITLE)
                if ours(h):
                    self.hwnd = int(h)
                    return self.hwnd
            except Exception as exc:  # noqa: BLE001
                _error_log(f"FindWindowW failed: {exc}")
        return None

    def _rect(self) -> tuple[int, int, int, int] | None:
        if sys.platform == "darwin" and user32 is None:
            try:
                if self.window is None:
                    return None
                x, y = int(self.window.x), int(self.window.y)
                w, h = int(self.window.width), int(self.window.height)
                if w <= 0 or h <= 0:
                    return None
                return x, y, w, h
            except Exception:
                return None
        h = self._resolve_hwnd()
        if not h:
            return None
        r = RECT()
        if (not user32.GetWindowRect(h, ctypes.byref(r)) or r.right <= r.left or r.bottom <= r.top
                or (host_window.bound() and self._resolve_hwnd() != h)):
            return None
        return int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top)

    def _release_mini_edge(self) -> None:
        if self._mini_edge is not None:
            try:
                self._mini_edge.close()
            except Exception as exc:
                _error_log(f'Miniature edge cleanup failed: {exc}')
            self._mini_edge = None

    def _layer_host(self):
        if not host_window.bound():
            return getattr(self.window, 'native', None)
        if self._closing or not self._resolve_hwnd():
            return None
        if self._native_layers is None:
            from mini_edge import NativeLayers
            self._native_layers = NativeLayers()
        return self._native_layers

    def _clip_mini(self, hwnd: int, size: tuple[int, int]) -> bool:
        # Do not stack a cross-thread MiniEdge popup above the WebView: on real
        # hardware mouse input that owned popup steals foreground/keyboard
        # focus mid-gesture (firing DOM window blur between pointerdown and
        # pointerup) and its extra ring reads as a dark halo on bright
        # backgrounds.  Elliptic SetWindowRgn on the main HWND alone yields a
        # true circle with fully transparent corners (_window_region already
        # sequences DWM attributes -> DwmFlush -> SetWindowRgn + bounded guard).
        self._release_mini_edge()
        return _window_region(hwnd, size)

    def _set_geometry(self, x: int, y: int, w: int, h: int, *, topmost: bool = True,
                      show: bool = False, refresh_frame: bool = False, move_only: bool = False) -> bool:
        if sys.platform == "darwin" and user32 is None:
            # macOS：pywebview 的 resize/move（Cocoa NSWindow）。
            # 单测会 mock user32 来验证 Windows 几何逻辑，此时仍走原路径。
            if self.window is None:
                return False
            try:
                target_w, target_h = max(36, int(w)), max(36, int(h))
                if move_only:
                    self.window.move(int(x), int(y))
                    return True
                self.window.resize(target_w, target_h)
                self.window.move(int(x), int(y))
                return True
            except Exception as exc:  # noqa: BLE001
                _error_log(f"macOS _set_geometry failed: {exc}")
                return False
        hwnd = self._resolve_hwnd()
        if not hwnd:
            return False
        flags = SWP_NOACTIVATE | (SWP_SHOWWINDOW if show else 0)
        try:
            # r25: mini capsule can be much smaller than the old 200px bar
            # minimum; keep only a small safety floor.
            target = (int(x), int(y), max(36, int(w)), max(36, int(h)))
            if not self.state.get("mini") and self._mini_clip:
                if not _window_region(hwnd, None):
                    return False
                self._release_mini_edge()
                self._mini_clip = None
            current = None if show else self._rect()
            if move_only:
                # pywebview dispatches drag frames from worker threads. Keep a
                # synchronous receipt, but don't reassert size/Z order or send
                # WM_WINDOWPOSCHANGING back into WinForms for each movement.
                if current and current[:2] == target[:2]:
                    return True
                flags |= SWP_NOSIZE | SWP_NOZORDER | SWP_NOSENDCHANGING
                topmost = False
            if host_window.bound() and self._resolve_hwnd() != hwnd:
                return False
            if current == target:
                self.ensure_topmost()
            elif not user32.SetWindowPos(hwnd, HWND_TOPMOST if topmost else 0, *target, flags):
                return False
            if refresh_frame and self._frame_hwnd != hwnd:
                _apply_window_frame(hwnd)
                self._frame_hwnd = hwnd
            if self.state.get("mini"):
                size = (self._rect() or target)[2:]
                if self._mini_clip != (hwnd, *size):
                    if not self._clip_mini(hwnd, size):
                        return False
                    self._mini_clip = (hwnd, *size)
                elif self._mini_edge is not None and host_window.bound():
                    self._mini_edge.sync()
            self._sync_overlay_anchor()
            return True
        except Exception as exc:  # noqa: BLE001
            _error_log(f"SetWindowPos failed: {exc}")
            return False

    def _ui_settings(self) -> dict[str, Any]:
        """Return the live ui settings block, creating defaults in memory."""
        ui = self.cfg.get("ui")
        if not isinstance(ui, dict):
            ui = {}
            self.cfg["ui"] = ui
        ui.setdefault("edge_snap", True)
        ui.setdefault("edge_auto_hide", False)
        return ui

    def _snap_window_to_edges(self) -> dict[str, Any]:
        """Snap the current window to nearby rcWork edges (32 physical px)."""
        if not bool(self._ui_settings().get("edge_snap", True)):
            return {"ok": True, "snapped": False, "disabled": True}
        h = self._resolve_hwnd()
        r = self._rect()
        if not h or not r:
            return {"ok": False}
        wa = _work_area_for_hwnd(h)
        if not wa:
            return {"ok": False}
        x, y, w, hgt = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
        left, top, right, bottom = wa
        nx, ny = x, y
        dl = x - left
        if -80 <= dl <= SNAP_THRESHOLD_PX:
            nx = left
        dr = right - (x + w)
        if -80 <= dr <= SNAP_THRESHOLD_PX:
            nx = right - w
        dt = y - top
        if -80 <= dt <= SNAP_THRESHOLD_PX:
            ny = top
        db = bottom - (y + hgt)
        if -80 <= db <= SNAP_THRESHOLD_PX:
            ny = bottom - hgt
        if nx == x and ny == y:
            return {"ok": True, "snapped": False, "rect": [x, y, w, hgt]}
        self._set_geometry(nx, ny, w, hgt, topmost=True, show=False)
        self._user_dragged = True
        return {"ok": True, "snapped": True, "rect": [nx, ny, w, hgt],
                "work_area": [left, top, right, bottom]}

    def _win_hide(self) -> None:
        h = self._resolve_hwnd()
        if h:
            try:
                user32.ShowWindow(h, SW_HIDE)
            except Exception:
                pass

    def _win_show(self, *, activate: bool = False) -> None:
        h = self._resolve_hwnd()
        if not h:
            return
        try:
            visible = bool(user32.IsWindowVisible(h))
            if activate:
                if not visible:
                    user32.ShowWindow(h, SW_SHOW)
                self.ensure_topmost()
                try:
                    from rpa_backend import windows as _w  # type: ignore
                    _w.activate(int(h))
                except Exception:
                    pass
            else:
                if not visible:
                    user32.ShowWindow(h, SW_SHOWNOACTIVATE)
                self.ensure_topmost()
        except Exception:
            pass

    def ensure_topmost(self) -> bool:
        """Reassert topmost only when the WS_EX_TOPMOST bit is actually missing."""
        h = self._resolve_hwnd()
        if not h:
            return False
        try:
            ex = int(user32.GetWindowLongW(h, GWL_EXSTYLE))
            if ex & WS_EX_TOPMOST:
                return False
            user32.SetWindowPos(h, HWND_TOPMOST, 0, 0, 0, 0,
                                SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
            return True
        except Exception:
            return False

    def _start_frontmost_watch(self) -> None:
        if self._front_watch_started:
            return
        self._front_watch_started = True
        threading.Thread(target=self._frontmost_watch_worker,
                         name="desktop-web-frontmost", daemon=True).start()

    def _frontmost_watch_worker(self) -> None:
        """Keep the voice bar topmost without activation, moving or hide/show."""
        while not self._closing:
            time.sleep(2.5)
            try:
                h = self._resolve_hwnd()
                if not h or not user32.IsWindowVisible(h):
                    continue
                # Low-frequency self-check only; no SetWindowPos when the
                # WS_EX_TOPMOST bit is already present (avoid needless redraw).
                self.ensure_topmost()
            except Exception:
                pass

    def _apply_initial_geometry(self, meta: dict[str, Any]) -> None:
        try:
            self.dpr = max(1.0, float(meta.get("dpr") or 1.0))
        except Exception:
            self.dpr = 1.0
        try:
            self.css_height = max(36, min(900, int(meta.get("height") or 280)))
        except Exception:
            self.css_height = 280
        sw, sh = _screen_size()
        left, top, right, bottom = _work_area_for_hwnd(self.hwnd) or (0, 0, sw, sh)
        scale = self._px_scale()
        w = max(36, min(right - left - 16, int(round(self.css_width * scale))))
        h = max(40, min(bottom - top - 16, int(round(self.css_height * scale))))
        x = left + (right - left - w) // 2
        y = max(top + 8, bottom - h - 12)
        self._last_w, self._last_h = w, h
        self._set_geometry(x, y, w, h, topmost=True, show=True, refresh_frame=True)
        # User launched the app: initial foreground activation is allowed.
        self._win_show(activate=True)
        # Set both ICON_BIG and ICON_SMALL explicitly on this window handle.
        # Tauri/wry only set the small class icon here, leaving ICON_BIG == 0
        # (taskbar / Alt+Tab showed a generic placeholder icon).
        try:
            from app_icon import apply_window_icon
            apply_window_icon(int(self.hwnd or 0))
        except Exception:
            pass

    # ------------------------------------------------------------------ hooks
    def _hook_status(self, text: str, kind: str = "info") -> None:
        with self.lock:
            self.state["status"] = str(text)
            self.state["status_kind"] = kind
            if self.state.get("phase") not in ("confirm",):
                if kind == "thinking":
                    self.state["phase"] = "thinking"
                elif kind == "executing":
                    self.state["phase"] = "executing"

    def _hook_before_capture(self) -> bool:
        # Capture never hides the bar. Check both sides of a native capture:
        # a stale or moving HWND must not result in an unmasked settings image.
        if host_window.bound():
            with self.lock:
                rect = self._rect()
                if not rect or self._drag_state or self._picking_wav or self._closing:
                    self._capturing = False
                    raise RuntimeError('无法核实助手位置，请结束拖动或文件选择后重试。')
                self._capture.rect = rect
                # UI autosize (status/result/task card changes) must not move or
                # resize the panel between this snapshot and the screenshot mask
                # below.  resize_height() honours this flag while a capture runs.
                self._capturing = True
        return False  # the native overlay remains visible; no settle delay

    def _hook_after_capture(self) -> None:
        rect = getattr(self._capture, 'rect', None)
        self._capture.rect = None
        try:
            with self.lock:
                changed = bool(rect and (self._closing or self._picking_wav or self._drag_state
                                         or self._rect() != rect))
        finally:
            self._capturing = False
        if changed:
            raise RuntimeError('截图期间助手位置或身份已变化，已停止。')

    def _hook_capture_mask_rect(self) -> tuple[int, int, int, int] | None:
        """Window rectangle for screenshot masking (physical screen pixels)."""
        if host_window.bound():
            try:
                rect = self._rect()
                if rect and rect == getattr(self._capture, 'rect', rect):
                    x, y, w, h = rect
                    return x-8, y-8, w+16, h+16  # also cover resampling bleed
            except Exception:
                pass
            # The caller treats a missing mask or exception as unmasked.
            return 0, 0, 1 << 30, 1 << 30
        try:
            return self._rect()
        except Exception:
            return None

    def _hook_plan(self, payload: dict[str, Any]) -> None:
        self._current_plan = {
            "route": str(payload.get("route") or ""),
            'independent': bool(payload.get('independent')),
            "actions": list(payload.get("actions") or []),
        }

    def _pointer_targets(self) -> list[tuple[int, int]]:
        """Pixel points that a vision plan's physical mouse action will touch."""
        try:
            from actions import norm_to_px, screen_size
            w, h = screen_size()
            pts: list[tuple[int, int]] = []
            for a in (self._current_plan or {}).get("actions") or []:
                n = str((a or {}).get("action") or "")
                if (self._current_plan or {}).get('independent') and (n == 'move' or (n=='scroll' and a.get('x') is None)):
                    # Never move the panel out of the way of a visual-only
                    # marker or sample the user's pointer for scrolling.
                    continue
                if n == 'scroll' and (a.get('x') is None or a.get('y') is None):
                    cursor = _cursor_pos()
                    if cursor is not None:
                        pts.append(cursor)
                    continue
                if n in ("click", "move", "drag") or (n == "scroll" and a.get("x") is not None and a.get("y") is not None):
                    if a.get("x") is not None and a.get("y") is not None:
                        pts.append(norm_to_px(a["x"], a["y"], (w, h)))
                        if n == "drag":
                            for tx, ty in a.get("points") or [(a["x2"], a["y2"])]:
                                # Include the interior, not just the two endpoints:
                                # a long stroke can cross the floating bar midway.
                                ax, ay = pts[-1]
                                bx, by = norm_to_px(tx, ty, (w, h))
                                count = 1 + max(abs(bx - ax), abs(by - ay)) // 12
                                pts.extend((round(ax + (bx - ax) * i / count),
                                            round(ay + (by - ay) * i / count))
                                           for i in range(1, count + 1))
            return pts
        except Exception:
            return []

    def _shift_window_away_from_pointer_targets(self) -> dict[str, Any] | None:
        """If a planned coordinate click lands on the bar, shift the bar aside.

        The window stays visible, topmost and interactive; we never toggle
        WS_EX_TRANSPARENT and never call SWP_FRAMECHANGED. This is the r23
        replacement for the old hide-before-execute / click-through approach.
        """
        h = self._resolve_hwnd()
        r = self._rect()
        pts = self._pointer_targets()
        if not h or not r or not pts:
            return None
        x, y, w, hh = r

        def contains(rr: tuple[int, int, int, int], p: tuple[int, int]) -> bool:
            return rr[0] <= p[0] < rr[0] + rr[2] and rr[1] <= p[1] < rr[1] + rr[3]

        margin = round(12 * self._px_scale())
        if not any(contains((x-margin, y-margin, w+2*margin, hh+2*margin), p) for p in pts):
            return None
        sw, sh = _screen_size()
        left, top, right, bottom = _work_area_for_hwnd(h) or (0, 0, sw, sh)
        # Bound the search independently of the number of stroke samples.
        xs, ys = zip(*pts)
        gap = margin + 8
        candidates = [(min(xs) - w - gap, y), (max(xs) + gap, y),
                      (x, min(ys) - hh - gap), (x, max(ys) + gap)]
        candidates.extend((nx, ny) for nx in (x, left, (left+right-w)//2, right-w)
                          for ny in (y, top, (top+bottom-hh)//2, bottom-hh))
        candidates.sort(key=lambda pos: abs(pos[0] - x) + abs(pos[1] - y))
        chosen: tuple[int, int] | None = None
        for nx, ny in candidates:
            nx, ny = int(nx), int(ny)
            if nx < left or ny < top or nx + w > right or ny + hh > bottom:
                continue
            if not any(contains((nx-margin, ny-margin, w+2*margin, hh+2*margin), p) for p in pts):
                chosen = (nx, ny)
                break
        if chosen is None:
            return None
        try:
            if self._resolve_hwnd() != h or self._rect() != r:
                return None
            if not user32.SetWindowPos(h, HWND_TOPMOST, chosen[0], chosen[1], 0, 0,
                                       SWP_NOSIZE | SWP_NOACTIVATE):
                return None
            info = {"from": [x, y], "to": [chosen[0], chosen[1]], "target_count": len(pts)}
            self._last_window_shift = info
            _error_log(f"window shifted to avoid pointer target: {info}")
            self._sync_overlay_anchor()
            return info
        except Exception:
            return None

    def _hook_before_execute(self) -> bool:
        with self.lock:
            if host_window.bound() and (not self._resolve_hwnd() or self._picking_wav or self._closing):
                raise RuntimeError('无法核实助手状态，已停止。')
            self._executing_batch = True
            self._last_window_shift = None
            self._clear_caption()
            moved = self._shift_window_away_from_pointer_targets() is not None
            # A screen-filling stroke may have no safe destination. Never
            # deliver a click to our own Stop/Close/confirmation buttons.
            if self.window is not None:
                points = self._pointer_targets()
                r = self._rect()
                if points and (not r or any(r[0]-6 <= x < r[0]+r[2]+6 and r[1]-6 <= y < r[1]+r[3]+6
                                            for x, y in points)):
                    raise RuntimeError('浮窗无法安全避开操作位置，已停止。请移动浮窗后重试。')
            return moved

    def _avoid_entry(self, client):
        """Temporarily park only this bar out of the bound client's lower half."""
        with self.lock:
            if self.window is None or not self._executing_batch:
                return False
            if self._drag_state is not None or self._closing:
                raise RuntimeError('助手窗口正在移动，已停止本次操作。')
            rect = self._rect()
            if not rect:
                raise RuntimeError('无法核实助手的位置，未继续操作。')
            x,y,w,h = rect
            left,top,cw,ch = client
            margin = max(6, round(self._px_scale() * 10))
            right,bottom = left+cw+margin,top+ch+margin
            left,top = left-margin,top+ch//2-margin
            def clear(a,b):
                return a+w<=left or a>=right or b+h<=top or b>=bottom
            if clear(x,y):
                return False
            hwnd=self._resolve_hwnd()
            pid=wintypes.DWORD()
            if (not hwnd or not user32.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
                    or not host_window.is_bar(hwnd, pid.value)):
                raise RuntimeError('无法确认助手窗口身份，未移动窗口。')
            area=_work_area_for_hwnd(hwnd)
            if area:
                l,t,r,b=area
                choices=((x,top-h),(x,bottom),(left-w,y),(right,y))
                for a,c in sorted(choices,key=lambda p:abs(p[0]-x)+abs(p[1]-y)):
                    if l<=a<=r-w and t<=c<=b-h and clear(a,c):
                        if self._resolve_hwnd()!=hwnd or self._rect()!=rect:
                            break
                        self._last_window_shift={'from':[x,y],'to':[a,c]}
                        if self._set_geometry(a,c,w,h,move_only=True) and self._rect()==(a,c,w,h):
                            return True
                        break
            raise RuntimeError('助手浮窗无法避开微信按钮区域，请把浮窗移到屏幕角落。')

    def _hook_after_execute(self) -> None:
        # Never undo a user's own repositioning during a stroke.
        with self.lock:
            self._executing_batch = False
            shift, self._last_window_shift = self._last_window_shift, None
            if not shift or self._closing or self._drag_state is not None:
                return
            rect = self._rect()
            if rect and list(rect[:2]) == shift["to"]:
                self._set_geometry(*shift["from"], *rect[2:])

    def _show_pointer(self, x, y, *, kind='move') -> bool:
        with self.lock:
            if self._closing or self.agent.stop.event.is_set() or not safety_gate.independent(self.cfg):
                return False
            if self._assistant_cursor is None:
                try:
                    form = self._layer_host()
                    if form is None:
                        return False
                    from assistant_cursor import AssistantCursor
                    self._assistant_cursor = AssistantCursor(form, _error_log)
                except Exception as exc:
                    _error_log(f'Assistant cursor unavailable ({type(exc).__name__})')
                    return False
            layer = self._assistant_cursor
        # Invoke needs the form thread; never hold the WebView lock here.
        return layer.show(x,y,kind=kind)

    # ------------------------------------------------------ conversation caption
    def _clear_caption(self) -> None:
        with self.lock:
            if self._assistant_cursor is not None:
                self._assistant_cursor.hide()
            if self._caption is not None:
                self._caption.hide()
            self._caption_persistent = False

    def _bubble(self, kind: str, text: str, *, persistent: bool = False) -> None:
        """Only collapsed forms need a separate caption; a panel already has text."""
        with self.lock:
            if (self._closing or self._executing_batch or self.state.get('voice_review')
                    or self.state.get('phase') == 'confirm'
                    or not (self.state.get('mini') or self.state.get('compact'))):
                return
            v = self.cfg.get('voice') or {}
            if v.get('bubble_position') == 'off':
                return
            try:
                if self._caption is None:
                    form = self._layer_host()
                    if form is None:
                        return
                    from voice_caption import VoiceCaption
                    self._caption = VoiceCaption(form, _error_log)
                preview = kind == 'assistant' and bool(self._reader.text) and len(text)>48
                ttl = int(v.get('bubble_ttl_ms') or 5200)
                self._caption.show(kind, text, persistent=persistent, font_size=self._reader.font_size,
                                   ttl_ms=max(ttl,9000) if preview else ttl,
                                   position=v.get('bubble_position') or 'above')
                self._caption_persistent = persistent
            except Exception as exc:
                _error_log(f'Voice caption unavailable: {type(exc).__name__}')

    def _sync_overlay_anchor(self) -> None:
        try:
            import screen_overlay
            screen_overlay.set_anchor(self._rect())
        except Exception:
            pass

    def _dismiss_persistent_bubble(self) -> None:
        if self._caption_persistent:
            self._clear_caption()

    def _maybe_tts(self, text: str, epoch: int) -> None:
        """Optional local SAPI reply; mic re-listen is paused until speech ends."""
        try:
            if not bool((self.cfg.get("voice") or {}).get("tts_enabled")):
                return
            text = " ".join(str(text or "").split()).strip()
            if not text:
                return
            import sapi_tts
            with self.lock:
                if self._closing or epoch != self._continuous_epoch or self.agent.stop.event.is_set() \
                        or self._tts_speaking or self.state.get("voice_recording") or self.state.get("voice_busy") \
                        or self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                    return
                self._tts_done_evt.clear()
                self._tts_speaking = True
                sapi_tts.speak(text[:240], on_done=lambda: self._tts_finished(epoch))
        except Exception:
            self._tts_finished(epoch)

    def _tts_finished(self, epoch: int) -> None:
        with self.lock:
            self._tts_speaking = False
            self._tts_done_evt.set()
        try:
            self._schedule_voice_queue_drain()
            self._schedule_continuous_relisten(epoch)
        except Exception:
            pass

    def _interrupt_speech(self) -> None:
        # SAPI owns its COM object on another thread. Only the on_done callback
        # may release the mic interlock, never a request to stop speaking.
        if self._tts_speaking:
            import sapi_tts
            sapi_tts.stop()

    def _voice_tts_barge_in(self, *, test: bool = False) -> dict[str, Any]:
        """Phase 4 barge-in: stop local playback, then really open the microphone.

        SAPI COM lives on its own thread, so we wait for the real on_done
        callback (_tts_done_evt) before capturing. This prevents the mic from
        hearing the tail of our own speech and never fakes a stopped state.
        """
        with self.lock:
            if self._barge_in_pending:
                return {"ok": True, "barge_in": True, "pending": True, "state": self.get_state()}
            self._barge_in_pending = True
            self._tts_done_evt.clear()
            self.state.update(
                status=("正在打断播报，准备测试麦克风…" if test else "正在打断播报，准备聆听…"),
                status_kind="thinking")
        self._interrupt_speech()
        threading.Thread(target=self._barge_in_worker, args=(bool(test),),
                         name="desktop-web-barge-in", daemon=True).start()
        return {"ok": True, "barge_in": True, "state": self.get_state()}

    def _barge_in_worker(self, test: bool) -> None:
        try:
            self._tts_done_evt.wait(2.0)
            with self.lock:
                speaking = bool(self._tts_speaking)
                closing = bool(self._closing)
                self._barge_in_pending = False
                if closing:
                    return
                if speaking:
                    self.state.update(status="未能及时停止语音播报，请稍后再试。", status_kind="error")
                    return
            result = self.voice_test_start() if test else self.voice_start()
            if not result.get("ok"):
                with self.lock:
                    self.state.update(status_kind="error",
                                      status=str(result.get("error") or "打断播报后未能打开麦克风")[:200])
        except Exception as exc:  # noqa: BLE001
            _error_log(f"barge-in failed: {type(exc).__name__}")
            with self.lock:
                self._barge_in_pending = False
                self.state.update(status="打断播报后未能打开麦克风，请重试。", status_kind="error")

    def _hook_confirm(self, payload: dict[str, Any]) -> bool:
        model_route = str(payload.get("model_route") or (self.cfg.get("model") or {}).get("route") or "cloud")
        model = payload.get("model") or {}
        gate = dict(payload.get('gate') or {})
        direct = gate.get('pointer') and gate.get('direct') is True
        ask_pointer = gate.get('pointer') and not direct
        plan = {
            # A direct-mode confirmation concerns the actual steps, not the
            # model's commentary (which can even claim success prematurely).
            "say": "" if direct else str(payload.get("say") or ""),
            "descriptions": list(payload.get("descriptions") or []),
            "actions": list(payload.get("actions") or []),
            "model_route": model_route,
            "model_name": str(model.get("model") or self._model_info().get("model") or ""),
            "route": payload.get("route") or "vision",
            "gate": gate,
            "review_id": uuid.uuid4().hex,
        }
        if 'credential' in (gate.get('categories') or ()):
            # The engine keeps the original plan. Never copy a password, a
            # captured UIA descriptor, or model commentary into the review UI.
            plan['say'] = ''
            plan['actions'] = [{'action': a.get('action'), 'sensitive': True} for a in plan['actions']]
            plan['descriptions'] = [self._private_action_label(a) for a in plan['actions']]
        if any(a.get('action')=='product_batch' for a in plan['actions']):
            urls = payload.get('product_preview')
            if (not gate.get('once') or len(plan['actions'])!=1 or not isinstance(urls,list)
                    or not 1 <= len(urls) <= plan['actions'][0].get('limit',0) <= product_batch.MAX_ITEMS):
                return False
            plan['product_preview'] = list(urls)
        with self.lock:
            self.confirm_event.clear()
            self.confirm_decision = None
            if self._closing or self.agent.stop.event.is_set():
                return False
            self._clear_caption()
            self._restore_edge_hidden()
            if not self._expand_for_attention():
                return False
            self.state["compact"] = False
            rect = self._rect()
            area = _work_area_for_hwnd(self.hwnd)
            if rect and area:
                x, y, w, h = rect
                l, t, r, b = area
                w, h = min(w, r - l), min(h, b - t)
                self._set_geometry(max(l, min(x, r - w)), max(t, min(y, b - h)), w, h)
            deadline = time.monotonic() + (300.0 if 'product_preview' in plan else 900.0)
            self._confirm_deadline = deadline
            self.state["plan"] = plan
            self.state["phase"] = "confirm"
            self.state["status"] = ('本次操作需要使用鼠标，尚未执行' if ask_pointer
                                    else '等待你确认 · 尚未执行')
            self.state["status_kind"] = "waiting"
        descs = [str(x) for x in plan['descriptions'] if str(x).strip()]
        prompt = '需要使用鼠标，请核对：' if ask_pointer else '请核对目标和操作：' if direct else '需要你确认：'
        confirm_msg = prompt + ('；'.join(descs[:3]) if descs else '是否执行这一步？')
        # Confirmation lives in one place: the interactive panel, never a
        # second topmost copy covering the app the user needs to inspect.
        # Optional local TTS: tell a continuous-dialogue user that a high-risk
        # confirmation is waiting without requiring them to look at the bar.
        self._maybe_tts(confirm_msg + "。请在窗口里选择执行或取消。", self._continuous_epoch)
        # r23: present confirmation without stealing keyboard focus from the
        # target app (user can click the card or use the hotkey).
        self._win_show(activate=False)
        while time.monotonic() < deadline:
            if self.confirm_event.wait(0.15):
                break
            try:
                # 确认框等待期间也要响应 Ctrl+Alt+Q / 双击 Esc：否则急停要等确认之后才生效。
                if self.agent.stop.check():
                    with self.lock:
                        self.confirm_decision = False
                    self.confirm_event.set()
                    break
            except Exception:
                pass
            try:
                if self.window is not None and not user32.IsWindow(self._resolve_hwnd() or 0):
                    break
            except Exception:
                pass
        with self.lock:
            approved = (self.confirm_event.is_set() and self.confirm_decision is True and not self._closing
                        and not self.agent.stop.event.is_set())
            self._confirm_deadline = 0.0
            self.state["plan"] = None
            if approved:
                self.state["phase"] = "executing"
                self.state["status"] = "已确认 · 正在执行…"
                self.state["status_kind"] = "executing"
            else:
                self.state["phase"] = "cancelled"
                self.state["status"] = "已取消 · 没有执行任何动作"
                self.state["status_kind"] = "cancelled"
        self._dismiss_persistent_bubble()
        return approved

    # ------------------------------------------------------------------ model/state
    def _model_info(self) -> dict[str, Any]:
        cfg = self.cfg
        mc = cfg.get("model") or {}
        route = str(mc.get("route") or "cloud")
        if route == "cloud":
            try:
                url, model, _key, timeout, path = model_client._cloud_target(cfg)
                host = urlparse(url).netloc
                return {"route": "cloud", "label": "云端", "model": model, "host": host,
                        "endpoint": url, "ok": True, "note": "使用本机保存的 DictaScript 模型设置"}
            except Exception as exc:  # noqa: BLE001
                return {"route": "cloud", "label": "云端", "model": "未配置", "host": "", "ok": False,
                        "note": str(exc)[:240]}
        return {"route": "local", "label": "仅本地", "model": str(mc.get("model") or ""),
                "host": str(mc.get("base_url") or ""), "endpoint": str(mc.get("base_url") or ""),
                "ok": True, "note": "只连接本机 loopback 视觉模型"}

    def _routes_info(self) -> dict[str, Any]:
        """Both route options for the settings panel (selected = model.route)."""
        mc = self.cfg.get("model") or {}
        try:
            url, model, _key, _timeout, path = model_client._cloud_target(self.cfg)
            cloud: dict[str, Any] = {"route": "cloud", "label": "云端", "model": model,
                                     "host": urlparse(url).netloc, "endpoint": url,
                                     "ok": True, "note": "使用本机保存的 DictaScript 模型设置"}
        except Exception as exc:  # noqa: BLE001
            cloud = {"route": "cloud", "label": "云端", "model": "未配置", "host": "", "ok": False,
                     "note": str(exc)[:240]}
        local = {"route": "local", "label": "仅本地", "model": str(mc.get("model") or ""),
                 "host": str(mc.get("base_url") or ""), "endpoint": str(mc.get("base_url") or ""),
                 "ok": True, "note": "只连接本机 loopback 视觉模型"}
        return {"cloud": cloud, "local": local}

    @staticmethod
    def _private_action_label(action):
        return {'type': '输入敏感文字', 'settext': '向控件写入敏感文字', 'click': '点击敏感控件',
                'press': '操作敏感控件', 'key': '按键', 'hotkey': '组合键', 'drag': '拖动',
                'wait': '等待'}.get(action.get('action'), '涉及凭据的操作') + '（内容已隐藏）'

    def _result_summary(self, res: dict[str, Any]) -> dict[str, Any]:
        ex = res.get("execution") or {}
        rows = []
        for r in ex.get("results") or []:
            rows.append({
                "ok": bool(r.get("ok")),
                "detail": str(r.get("detail") or ""),
                "attempts": r.get("attempts"),
                "verified": r.get("verified"),
                "has_window": bool(r.get("window")),
            })
        actions = [d for d in (res.get("descriptions") or [])]
        model = res.get("model") or {}
        return {
            "ok": bool(res.get("ok")),
            "route": res.get("route") or "",
            "model_route": model.get("route") or (self.cfg.get('model') or {}).get('route') or 'cloud',
            "say": str(res.get("say") or ""),
            "executed": int(res.get("executed") or 0),
            "unverified": bool(ex.get('unverified') or res.get('unverified')),
            "total": len(actions),
            "actions": actions,
            "checks": rows,
            "run_id": res.get("run_id") or "",
            "audit_file": res.get("audit_file") or str(self.agent.paths.get("audit") or ""),
            "error": res.get("error") or "",
            "error_code": res.get("error_code") or "",
            "cancelled": bool(res.get("cancelled")),
            "stop_reason": res.get("stop_reason") or "",
            "files": self._result_files(res, journal=True),
            "elapsed_ms": int((time.time() - self._run_started) * 1000) if self._run_started else 0,
        }

    def _voice_review_truncated_seconds(self) -> float | None:
        """Expose the recording cap only while a max-duration review is open."""
        if not self.state.get("voice_review"):
            return None
        try:
            seconds = float(self.state.get("voice_review_truncated_seconds") or 0)
        except (TypeError, ValueError):
            return None
        if not (0 < seconds < 1e6):
            return None
        return round(seconds, 2)

    def _public_state(self) -> dict[str, Any]:
        routes = self._routes_info()
        mi = routes.get(str((self.cfg.get('model') or {}).get('route') or 'cloud'), routes['local'])
        with self.lock:
            st = {
                "busy": bool(self.state.get("busy")),
                "phase": self.state.get("phase"),
                "status": self.state.get("status"),
                "status_kind": self.state.get("status_kind"),
                "plan": json.loads(json.dumps(self.state.get("plan"), ensure_ascii=False)) if self.state.get("plan") else None,
                "result": json.loads(json.dumps(self.state.get("result"), ensure_ascii=False)) if self.state.get("result") else None,
                'reader': self._reader.state(self.state.get('result'), hidden=bool(
                    self.state.get('busy') or self.state.get('voice_review') or self.state.get('phase')=='confirm')),
                "notice": self.state.get("notice"),
                "voice_recording": bool(self.state.get("voice_recording")),
                "voice_busy": bool(self.state.get("voice_busy")),
                "voice_tts_speaking": bool(self._tts_speaking),
                "voice_transcript": self.state.get("voice_transcript") or "",
                "voice_review": bool(self.state.get("voice_review")),
                "voice_review_truncated_seconds": self._voice_review_truncated_seconds(),
                "voice_followup_recording": bool(self.state.get("voice_followup_recording")),
                "voice_followup_busy": bool(self.state.get("voice_followup_busy")),
                "voice_queue_pending": self._voice_queue is not None,
                "voice_queue_text": self._history_sanitize((self._voice_queue or {}).get("text") or "", 60) if self._voice_queue else "",
                "voice_queue_draining": bool(self._voice_queue_drain_pending),
                "voice_followup_allowed": self._voice_followup_allowed_locked(),
                "voice_generation": self._voice_generation,
                "last_voice_wav": str(self.state.get("last_voice_wav") or ""),
                "voice_can_retry": bool(self.state.get("voice_can_retry")),
                "script_recording": script_recorder.cached_status(self.agent.paths),
                "script_last": self.state.get("script_last"),
                "compact": bool(self.state.get("compact")),
                "script_generating": bool(self.state.get("script_generating")),
                "continuous": bool(self.state.get("continuous")),
                "listening_paused": bool(self.state.get("listening_paused")),
                "mode": str(self.state.get("mode") or "single"),
                "task": json.loads(json.dumps(self.state.get("task"), ensure_ascii=False)) if self.state.get("task") else None,
                "mini": bool(self.state.get("mini")),
                "mini_pending": self._executing_batch and self._resume_mini_epoch == self._continuous_epoch,
                "smooth_mini_edge": self._mini_edge is not None,
                "edge_hidden": bool(self.state.get("edge_hidden")),
                "voice_test_active": bool(self.state.get("voice_test_active")),
                "voice_test_busy": bool(self.state.get("voice_test_busy")),
                "voice_test_can_retry": bool(self._test_last_wav),
                "voice_test_result": json.loads(json.dumps(self.state.get("voice_test_result"), ensure_ascii=False)) if self.state.get("voice_test_result") else None,
                "agent": self._agent_public_state(),
                "history": [dict(x) for x in reversed(self._history)],
                "flow_center_open_seq": int(self.state.get("flow_center_open_seq") or 0),
            }
        if isinstance(st.get("result"), dict):
            try:
                if st["result"].get("outputs"):
                    st["result"]["files"] = self._result_files(st["result"], journal=False)
                elif not isinstance(st["result"].get("files"), list):
                    st["result"]["files"] = []
            except Exception:
                st["result"]["files"] = []
        tol = self.cfg.get("tolerance") or {}
        voice = self.cfg.get("voice") or {}
        theme = str((self.cfg.get("ui") or {}).get("theme") or "dark").strip().lower()
        if theme not in ("dark", "light"):
            theme = "dark"
        vroute = config_mod.normalize_voice_route(voice.get("route"), "sensevoice")
        if vroute == "cloud":
            vmodel = str((voice.get("cloud") or {}).get("model") or "qwen-audio-3.0-asr-flash")
        elif vroute == "local":
            vmodel = str(voice.get("model") or "whisper-1")
        elif vroute == "sensevoice":
            vmodel = "SenseVoiceSmall int8 · 本机 AI 高精度"
        else:
            vmodel = "Windows SAPI 离线中文识别"
        rec = self._recorder
        try:
            mic_level = float(getattr(rec, "level", 0.0)) if rec is not None else 0.0
            vad_phase = str(getattr(rec, "vad_phase", "idle")) if rec is not None else (
                "recognizing" if self.state.get("voice_busy") else "idle")
        except Exception:
            mic_level, vad_phase = 0.0, "idle"
        return {
            **st,
            "model": mi,
            "routes": routes,
            "model_profiles": {r:model_settings.profile(self.cfg,r) for r in ('cloud','local')},
            "execution_style": (self.cfg.get('safety') or {}).get('execution_style','fluid'),
            "local_model": str((self.cfg.get("model") or {}).get("model") or ""),
            "local_base_url": str((self.cfg.get("model") or {}).get("base_url") or ""),
            "voice_enabled": bool(voice.get("enabled")),
            "voice_route": vroute,
            "voice_model": vmodel,
            "voice_auto_stop": bool(voice.get("auto_stop", True)),
            "voice_review_before_send": bool(voice.get("review_before_send")),
            "voice_toggle_hotkey": str((self.cfg.get("hotkeys") or {}).get("voice_toggle") or "ctrl+alt+d"),
            "voice_silence_ms": int(voice.get("silence_ms") or 500),
            "voice_smart_correction": bool(voice.get("llm_correction", True)),
            "voice_hotwords": model_client._clean_hotwords(voice.get("hotwords")),
            "voice_cloud_model": str((voice.get("cloud") or {}).get("model") or "qwen-audio-3.0-asr-flash"),
            "voice_cloud_base_url": str((voice.get("cloud") or {}).get("base_url") or ""),
            "voice_cloud_key_set": bool((voice.get("cloud") or {}).get("api_key")),
            "voice_cloud_timeout_s": float((voice.get("cloud") or {}).get("timeout_sec") or 12),
            "voice_cloud_language": str((voice.get("cloud") or {}).get("language", "zh") if (voice.get("cloud") or {}).get("language") is not None else "zh"),
            "voice_cloud_prompt": str((voice.get("cloud") or {}).get("prompt") or ""),
            "voice_input_device": str(voice.get("input_device") or ""),
            "voice_corrections": voice_guard._correction_pairs(voice.get("asr_corrections")),
            "voice_tts_enabled": bool(voice.get("tts_enabled")),
            "voice_bubble_position": str(voice.get("bubble_position") or "above"),
            "voice_tts_speaking": bool(self._tts_speaking),
            "voice_endpoint_adaptive": bool(voice.get("endpoint_adaptive", True)),
            "voice_queue_enabled": self._voice_followup_feature_enabled(),
            "ui_theme": theme,
            "subtitle_size": int(self._reader.font_size),
            "mic_level": round(max(0.0, min(1.0, mic_level)), 3),
            "vad_phase": vad_phase,
            "network_mode": config_mod.network_mode(self.cfg),
            "ui_edge_snap": bool((self.cfg.get("ui") or {}).get("edge_snap", True)),
            "ui_edge_auto_hide": bool((self.cfg.get("ui") or {}).get("edge_auto_hide", False)),
            "permanent_grant": safety_gate.permanent_grant_state(self.cfg),
            "pointer_blocked": bool((self.cfg.get('safety') or {}).get('block_pointer')),
            'pointer_mode': safety_gate.pointer_mode(self.cfg),
            "category_labels": dict(safety_gate.CATEGORY_LABELS),
            "tolerance": {k: tol.get(k) for k in ("verify_clicks", "click_max_attempts", "click_verify_timeout_ms", "open_window_timeout_ms")},
            "config_path": self.config_path or self.cfg.get("config_path") or "",
            "data_dir": str(self.cfg.get("data_dir") or ""),
            "ready": True,
            # macOS 没有全局热键（Windows RegisterHotKey 专属）：UI 据此隐藏
            # Ctrl+Alt+Q / Ctrl+Alt+D 的宣传文案，改提示用面板按钮。
            "native_hotkeys": (
                # stop=True：Ctrl+Alt+Q / 双 Esc 在 macOS 上由 CGEventSource
                # 轮询驱动（见 actions.StopController），可用；voice=False：
                # Ctrl+Alt+D 的全局注册是 Windows RegisterHotKey 专属。
                {"disabled": False, "voice": False, "stop": True}
                if sys.platform != "win32" else None
            ),
        }

    # ------------------------------------------------------------------ JS API
    def js_log(self, msg: Any) -> dict[str, Any]:
        """Diagnostics from the page (errors only; no user data)."""
        try:
            _error_log("JS: " + str(msg)[:800])
        except Exception:
            pass
        return {"ok": True}

    def ready(self, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        meta = meta or {}
        _error_log(f"ready() called meta={ {k: meta.get(k) for k in ('dpr', 'width', 'height')} }")
        self.hwnd = self._resolve_hwnd()
        if host_window.bound() and not self.hwnd:
            raise RuntimeError('无法确认原生助手窗口。')
        # Only a verified WinForms or bound native host can delegate an entry check
        # while its WebView is between keyboard focus owners.
        import window_pointer
        window_pointer.remember_entry_bar(self.hwnd)
        self._apply_initial_geometry(meta)
        # Only drawing needs the legacy Tk overlay; draw() starts it lazily.
        self._start_frontmost_watch()
        try:
            if self._ui_settings().get("edge_auto_hide"):
                self._ensure_edge_auto_hide_watch()
        except Exception:
            pass
        _error_log(f"ready() geometry applied hwnd={self.hwnd} rect={self._rect()}")
        state = self.get_state()
        # Do not compete with initial paint/IPC before the first state is
        # produced. The background model load starts just after this reply.
        self._schedule_voice_warmup()
        return state

    def _schedule_voice_warmup(self, delay: float = 0.12) -> bool:
        if self._warmup_started:
            return False
        self._warmup_started = True
        if not self._voice_warmup_enabled():
            return False

        def _warm():
            try:
                if delay > 0:
                    time.sleep(delay)
                from sensevoice_asr import warmup
                warmup(self.cfg)
            except Exception:
                pass

        threading.Thread(target=_warm, name="voice-model-warmup", daemon=True).start()
        return True

    def get_state(self, pulse: int | str | None = None) -> dict[str, Any]:
        """The orb and a live level meter do not need the settings/plan payload.

        Only a caller already displaying this recording may take the short
        path. Entering/reviewing/exiting a turn always refreshes all controls.
        """
        # An idle WebView need not re-read the model configuration, serialize
        # a long answer and rebuild the same DOM five times a second. Return a
        # ticket only for passive polls. Commands and recording always win;
        # independent settings changes are revalidated at least once a second.
        if isinstance(pulse,str) and pulse.startswith('idle:'):
            with self.lock:
                s=self.state
                if (not self._interacting() and not s.get('mini') and not s.get('voice_review')
                        and not s.get('script_generating') and not s.get('task') and not self._closing):
                    stamp=(self._voice_generation,self._continuous_epoch,self._reader.key,self._reader.seq,
                           self._run_started,*(s.get(k) for k in ('phase','status','status_kind','compact','edge_hidden',
                           'continuous','mode','listening_paused','voice_transcript','voice_can_retry')),
                           id(s.get('notice')),id(s.get('result')),id(s.get('script_last')),
                           len(self._history), bool(self._tts_speaking), int(self._reader.font_size),
                           bool(self._voice_queue), bool(self._voice_queue_drain_pending),
                           bool(s.get('voice_followup_recording')), bool(s.get('voice_followup_busy')))
                    if pulse==self._idle_ticket and stamp==self._idle_snapshot and time.monotonic()<self._idle_deadline:
                        return {'unchanged':True,'idle_ticket':pulse}
                    self._idle_snapshot=stamp
                    self._idle_deadline=time.monotonic()+1.
                    self._idle_ticket='idle:'+uuid.uuid4().hex
                    ticket=self._idle_ticket
                else:
                    ticket=''
            full=self._public_state()
            if ticket:
                full['idle_ticket']=ticket
            return full
        if pulse is not None:
            with self.lock:
                s = self.state
                orb = pulse == 'mini' and s.get('mini')
                live = (not s.get('mini') and s.get('voice_recording') and
                        self._voice_generation == pulse)
                if (orb or live) and s.get('phase') != 'confirm' and not s.get('voice_review'):
                    rec = self._recorder
                    sample = {'signal_only': True, 'mini': bool(s.get('mini')),
                              'voice_generation': self._voice_generation,
                              'mic_level': round(max(0., min(1., float(getattr(rec, 'level', 0.)))), 3),
                              'vad_phase': str(getattr(rec, 'vad_phase', 'idle'))}
                    if orb:
                        sample['voice_tts_speaking'] = bool(self._tts_speaking)
                        for k in ('busy', 'voice_recording', 'voice_busy', 'phase', 'status_kind',
                                  'continuous', 'listening_paused'):
                            sample[k] = s.get(k)
                        result = s.get('result') or {}
                        sample['result'] = {k: result.get(k) for k in ('run_id', 'ok', 'executed','unverified')}
                    return sample
        return self._public_state()

    def _move_panel(self, direction):
        """Called under the UI lock. No simulated input or app activation."""
        if direction == 'clarify':
            return self._reader_feedback('要移动助手吗？请说“悬浮球往下移”或“把悬浮球移到右下角”。')
        if self._drag_state is not None or self._executing_batch or self._closing:
            return {'ok':False,'error':'当前正在拖动或执行操作，未移动助手。'}
        hwnd = self._resolve_hwnd()
        try:
            pid = wintypes.DWORD()
            if (not hwnd or not user32.GetWindowThreadProcessId(hwnd,ctypes.byref(pid))
                    or not host_window.is_bar(hwnd, pid.value)):
                raise ValueError('not our window')
            # A review may temporarily have expanded the ball. Restore it
            # before computing the move, rather than restoring its old position later.
            self._return_to_mini(self._continuous_epoch)
            self._restore_edge_hidden()
            rect = self._rect()
            area = _work_area_for_hwnd(hwnd) if rect else None
            if not area or self._resolve_hwnd() != hwnd:
                return {'ok':False,'error':'未能核对助手所在的屏幕，未移动。'}
            x, y = assistant_motion.position(direction,rect,area,self.dpr)
        except Exception:
            return {'ok':False,'error':'未能确认助手窗口位置，未移动。'}
        self._clear_caption()
        if (x,y) == rect[:2]:
            say = '助手已经在这个位置了。'
        else:
            if (self._resolve_hwnd() != hwnd or not self._set_geometry(x,y,*rect[2:],move_only=True)
                    or self._rect() != (x,y,*rect[2:])):
                return {'ok':False,'error':'未能核实助手移动结果，没有拖动其他窗口。'}
            self._user_dragged = True
            self._edge_hide_last_activity = time.time()
            if self.state.get('mini') and self._mini_restore:
                # Follow the ball when expanded, including when near an edge.
                _, _, rw, rh = self._mini_restore['rect']
                l,t,r,b=area
                self._mini_restore['rect'] = [max(l,min(r-rw,x+(rect[2]-rw)//2)),max(t,min(b-rh,y)),rw,rh]
            say = '已移动助手。'
        self.state.update(status=say,status_kind='info',phase='idle')
        return {'ok':True,'ui_command':'move_panel','route':'fast','say':say}

    def _display_command(self, text):
        if router.dictation_text(text) is not None:
            return None
        small = self.state.get('mini') or self.state.get('compact')
        reading = self._reader.expanded and not small
        motion = assistant_motion.parse(text)
        if motion:
            return 'move_panel', motion
        # Explicit panel requests precede the reader's broad zoom guard.
        panel = _panel_command(text, reading=reading)
        if panel:
            return panel
        command = voice_reader.parse(text, reading=reading,
                                     preview=small and bool(self._reader.caption_text(self.state.get('result'))))
        if not command and voice_reader.is_display_request(text):
            # Also a reader turn for ASR: don't echo it over the answer, replace
            # the user's original transcript or forward ambiguity to vision.
            return 'clarify', None
        return command

    def _reader_feedback(self, message, *, redraw=False):
        s = self.state
        if not (s.get('voice_recording') or s.get('voice_busy')):
            s.update(phase='idle', status_kind='info', status=message)
        # A confirmed voice draft may be returning from its temporary review
        # panel. Publish on the chosen surface, not a panel about to disappear.
        self._return_to_mini(self._continuous_epoch)
        if s.get('mini') or s.get('compact'):
            answer = self._reader.caption_text(s.get('result')) if redraw else ''
            self._bubble('assistant', (answer or message)[:1024])
        return {'ok': True, 'state': self.get_state(), 'say': message, 'ui_command': 'reader', 'route': 'fast'}

    def reader_control(self, action: str, key: str, value: int | None = None) -> dict[str, Any]:
        """A reader gesture is not a desktop command and never stops a live microphone."""
        with self.lock:
            s=self.state
            if (self._closing or s.get('busy') or s.get('phase')=='confirm' or s.get('voice_review')
                    or s.get('voice_test_active') or s.get('voice_test_busy') or key!=self._reader.key):
                return {'ok':False,'error':'当前回答已变化或有操作待确认，请稍后再试。'}
            if not isinstance(action,str) or action not in voice_reader.COMMANDS:
                return {'ok':False,'error':'未知阅读指令'}

            def save_font(size):
                trial=copy.deepcopy(self.cfg)
                trial.setdefault('ui',{})['answer_font_size']=size
                save_config(trial,self.config_path)
                self.cfg.setdefault('ui',{})['answer_font_size']=size

            if self._reader.text and action in voice_reader.NAVIGATION | {'show', 'expand'}:
                if s.get('mini') and not self.set_mini(False).get('ok'):
                    return {'ok':False,'error':'未能展开助手，回答已保留。'}
                self._resume_mini_epoch=self._attention_disc=None
                self._restore_edge_hidden()
                s['compact']=False
                self._clear_caption()
            try:
                message=self._reader.apply(action,value,save_font)
            except ValueError as exc:
                return {'ok':False,'error':str(exc)}
            except Exception:
                return {'ok':False,'error':'未能保存字号，已保留原设置。'}
            if action in voice_reader.FONT_ACTIONS:
                return self._reader_feedback(message, redraw=True)
            if not (s.get('voice_recording') or s.get('voice_busy')):
                s.update(phase='idle',status_kind='info',status=message)
            return {'ok':True,'state':self.get_state(),'say':message,'ui_command':'reader','route':'fast'}

    def _handle_local_ui_command(self, text: str) -> dict[str, Any] | None:
        """0-model local UI commands for mini mode / edge snapping."""
        command = self._display_command(text)
        if command:
            if command[0] == 'move_panel':
                return self._move_panel(command[1])
            if command[0] == 'set_mini':
                result = self.set_mini(command[1])
                if not result.get('ok'):
                    return result
                if result.get('pending'):
                    say = '这次操作结束后，将自动收起为小窗'
                elif command[1]:
                    say = '已缩成小窗，持续对话继续' if self.state.get('continuous') else '已缩成小窗，点击小窗可恢复'
                else:
                    say = '已展开小窗'
                self.state.update(status=say, status_kind='ok', phase='idle')
                return dict(result, route='fast', say=say, ui_command='set_mini')
            if command[0] == 'clarify':
                if voice_reader.is_external_font_request(text):
                    message = '只能调整助手的回答字号，未更改系统或其他应用的显示。'
                else:
                    message = '没有调整显示。要改助手字号，请说“字幕大点”或“字号调到 20 号”。'
                return self._reader_feedback(message)
            return self.reader_control(command[0], self._reader.key, command[1])
        if self._edge_hide_saved is not None:
            self._restore_edge_hidden()
        compact = re.sub(r"[\s，,。.!！?？、；;~～]+", "", str(text or "")).strip()
        if not compact:
            return None
        if compact in ('开启独立指针','切换到独立指针','使用独立指针','独立鼠标模式','开启独立鼠标','用你自己的鼠标'):
            r = self.set_pointer_mode('independent')
            return dict(r, route='fast', ui_command='pointer_mode', say=self.state['status'])
        if compact in ('隐藏指针','隐藏助手指针','收起助手指针','清除指针','隐藏独立鼠标'):
            if self._assistant_cursor is not None:
                self._assistant_cursor.hide()
            self.agent.pointer.clear()
            self.state.update(phase='idle',status_kind='info',status='已收起独立指针并清除位置。')
            return {'ok':True,'route':'fast','ui_command':'pointer_hide','say':self.state['status']}
        if re.fullmatch(r'(?:请|你|先|现在|以后|然后|再也|都)*(?:别|不要|不许|不用|禁止)(?:再|去|使用|用|抢|动|移动|控制|接管|碰|操作|挪动|我的|系统)*鼠标(?:了|吧)?|(?:切换到|打开|开启)免鼠标模式',compact):
            r = self.set_pointer_blocked(True)
            if not r.get('ok'):
                return r
            return {'ok': True, 'route':'fast', 'say':self.state['status'], 'ui_command':'block_pointer',
                    'state':self.get_state()}
        if compact in ("开启边缘吸附", "打开边缘吸附", "启用边缘吸附", "开启边缘贴靠", "关闭边缘吸附", "关闭边缘贴靠"):
            result = self.set_edge_snap(not compact.startswith("关闭"))
            if result.get("ok"):
                self.state.update(phase="idle", status_kind="ok")
                result.update(route="fast", say=self.state["status"], ui_command="edge_snap")
            return result
        return None

    def _interacting(self) -> bool:
        return (self._closing or self._picking_wav or self.state.get("phase") == "confirm" or
                any(self.state.get(k) for k in ("busy", "voice_recording", "voice_busy",
                                                 "voice_test_active", "voice_test_busy")))

    # ---------------------------------------------------- Phase 4 history / preview
    def _history_sanitize(self, text: Any, limit: int = 200) -> str:
        s = " ".join(str(text or "").split())
        s = re.sub(r"(?i)\b(sk|ak|pk)-[A-Za-z0-9_\-]{8,}", r"\1-***", s)
        s = re.sub(r"(?i)(api[_-]?key|password|passwd|secret|token)\s*[:=：]\s*\S+", r"\1=***", s)
        return s[:limit]

    def _history_record(self, instruction: Any, *, reply: Any = "", ok: bool | None = None,
                        pending: bool = False) -> str:
        """Record one in-memory command history item; never written to disk."""
        text = self._history_sanitize(instruction)
        if not text:
            return ""
        with self.lock:
            self._history_seq += 1
            hid = f"h{self._history_seq}"
            self._history.append({
                "id": hid, "ts": time.time(), "instruction": text,
                "reply": self._history_sanitize(reply, 160), "ok": ok, "pending": bool(pending),
            })
            self._history = self._history[-24:]
            return hid

    def _history_finish(self, hid: str, *, reply: Any = "", ok: bool | None = None) -> None:
        if not hid:
            return
        with self.lock:
            for item in reversed(self._history):
                if item.get("id") == hid:
                    item["reply"] = self._history_sanitize(reply, 160)
                    item["ok"] = ok
                    item["pending"] = False
                    break

    def _history_expire(self, hid: str) -> None:
        if not hid:
            return
        with self.lock:
            for item in reversed(self._history):
                if item.get("id") == hid and item.get("pending"):
                    item.update(pending=False, ok=False, reply="执行已结束，请查看最新状态")
                    break

    def _result_files(self, result: Any, *, journal: bool = False) -> list[dict[str, Any]]:
        """List existing output files from the latest real result only (max 8).

        `journal=True` is used only while summarizing a real Agent Core turn with
        executed steps; the snapshot is stored in result["files"] so later result
        changes cannot keep exposing stale files from an older turn.
        """
        out: list[dict[str, Any]] = []
        if not isinstance(result, dict):
            return out
        seen: set[str] = set()
        candidates: list[str] = []
        data_dir = str(self.cfg.get("data_dir") or "")

        def walk(v: Any, depth: int = 0, path_keys: bool = False) -> None:
            if depth > 4 or len(candidates) > 80 or v is None:
                return
            if isinstance(v, str):
                if path_keys and 2 <= len(v) <= 480 and "\x00" not in v:
                    candidates.append(v)
            elif isinstance(v, dict):
                for k, val in v.items():
                    kl = str(k).lower()
                    is_path_key = any(tok in kl for tok in ("path", "file", "dst", "dest")) and not kl.endswith(("count", "_id"))
                    walk(val, depth + 1, is_path_key or path_keys)
            elif isinstance(v, (list, tuple)):
                for item in list(v)[:24]:
                    walk(item, depth + 1, path_keys)

        outputs = result.get("outputs")
        if outputs:
            walk(outputs, 0, True)
        if journal and result.get("route") == "agent_core" and str(result.get("run_id") or ""):
            rt = getattr(self.agent, "_agent_runtime", None)
            journal: list[dict[str, Any]] = []
            if rt is not None:
                try:
                    journal = rt.context.flow_journal_snapshot(limit=40)
                except Exception:
                    journal = []
            if journal:
                last_turn = str(journal[-1].get("turn_id") or "")
                ok_items = [x for x in journal
                            if str(x.get("turn_id") or "") == last_turn and x.get("ok")]
                # A tool step may really run and write an output while its own
                # verifier reports false (result.executed can be 0 even though an
                # independent goal check verified the outcome, e.g. COM-produced
                # .xlsx files). Bind the journal turn to THIS submission by time,
                # and snapshot each runtime turn at most once so a later
                # text-only/executed=0 turn can never inherit older files.
                try:
                    turn_ts = min(float(x.get("turn_started_at") or x.get("ts") or 0) for x in ok_items) \
                        if ok_items else 0.0
                except Exception:
                    turn_ts = 0.0
                started = float(getattr(self, "_run_started", 0.0) or 0.0)
                fresh = started <= 0.0 or turn_ts >= started - 0.001
                if last_turn and ok_items and fresh and last_turn != self._last_result_turn:
                    self._last_result_turn = last_turn
                    for item in ok_items:
                        if isinstance(item.get("output"), dict):
                            walk(item.get("output"), 0, False)
        for cand in candidates:
            p = Path(cand)
            if not p.is_absolute():
                if not data_dir:
                    continue
                p = Path(data_dir) / cand
            try:
                rp = Path(os.path.realpath(str(p)))
                if not rp.is_file():
                    continue
                key = os.path.normcase(str(rp))
                if key in seen:
                    continue
                seen.add(key)
                out.append({"name": rp.name[:80], "path": str(rp), "size": int(rp.stat().st_size)})
                if len(out) >= 8:
                    break
            except Exception:
                continue
        return out

    def _preview_xlsx(self, rp: Path, base: dict[str, Any]) -> dict[str, Any]:
        """Read-only first-sheet preview using only the standard library (zip + XML).

        No Office/COM process and no third-party workbook library is required in
        the hardened engine; unsupported files fall back to metadata only.
        """
        if int(base.get("size") or 0) > 12 * 1024 * 1024:
            return {**base, "kind": "binary", "text": "", "truncated": True,
                    "hint": "工作簿大于 12 MB，未加载内嵌预览。"}
        try:
            import zipfile
            import xml.etree.ElementTree as ET

            def local(tag: Any) -> str:
                return str(tag).rsplit("}", 1)[-1]

            sheets: list[str] = []
            rows_out: list[list[str]] = []
            max_col = 0
            truncated = False
            max_rows, max_cols = 40, 12

            def member_bytes(name: str, cap: int) -> bytes:
                # Reject highly compressed bombs by declared uncompressed size
                # before materializing any bytes into memory.
                info = zf.getinfo(name)
                if int(info.file_size) > cap:
                    raise ValueError("xlsx member exceeds preview size budget")
                return zf.read(name)

            class _CappedStream:
                """Bounded read wrapper for streaming worksheet XML (prevents XML bombs)."""

                def __init__(self, raw_stream: Any, budget: int):
                    self._s = raw_stream
                    self._left = budget

                def read(self, size: int = -1) -> bytes:
                    if self._left <= 0:
                        raise ValueError("xlsx sheet stream exceeds preview size budget")
                    if size is None or size < 0 or size > self._left:
                        size = min(size if (size and size > 0) else 65536, self._left)
                    chunk = self._s.read(size)
                    self._left -= len(chunk)
                    if not chunk and self._left > 0:
                        return b""
                    return chunk

            with zipfile.ZipFile(rp) as zf:
                names = set(zf.namelist())
                first_path = ""
                if "xl/workbook.xml" in names:
                    wb_root = ET.fromstring(member_bytes("xl/workbook.xml", 4 * 1024 * 1024))
                    rels: dict[str, str] = {}
                    if "xl/_rels/workbook.xml.rels" in names:
                        rroot = ET.fromstring(member_bytes("xl/_rels/workbook.xml.rels", 4 * 1024 * 1024))
                        for rel in rroot:
                            if local(rel.tag) == "Relationship":
                                rels[str(rel.attrib.get("Id") or "")] = str(rel.attrib.get("Target") or "")
                    for el in wb_root.iter():
                        if local(el.tag) != "sheet":
                            continue
                        title = str(el.attrib.get("name") or "")
                        if title:
                            sheets.append(title)
                        rid = ""
                        for k, val in el.attrib.items():
                            if k == "id" or k.endswith("}id"):
                                rid = str(val)
                        target = rels.get(rid, "").lstrip("/")
                        if target and not first_path:
                            first_path = target if target.startswith("xl/") else "xl/" + target
                if not first_path or first_path not in names:
                    for nm in sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml")):
                        first_path = nm
                        break
                if not first_path or first_path not in names:
                    raise ValueError("no worksheet")
                shared: list[str] = []
                if "xl/sharedStrings.xml" in names:
                    # 16 MiB uncompressed cap; parsed in full so every shared string
                    # index stays accurate (never show a wrong cell value).
                    ss_root = ET.fromstring(member_bytes("xl/sharedStrings.xml", 16 * 1024 * 1024))
                    for si in ss_root:
                        if local(si.tag) == "si":
                            shared.append("".join(t.text or "" for t in si.iter() if local(t.tag) == "t"))

                def col_index(ref: str) -> int:
                    idx = 0
                    for ch in "".join(c for c in ref if c.isalpha()).upper():
                        idx = idx * 26 + (ord(ch) - 64)
                    return max(0, idx - 1)

                # Stream rows and stop right after the preview page: a 1,000,000-row
                # worksheet is never materialized, and total decompressed bytes read
                # are capped at 8 MiB.
                raw_sheet = zf.open(first_path)
                try:
                    stream = _CappedStream(raw_sheet, 8 * 1024 * 1024)
                    for _, elem in ET.iterparse(stream, events=("end",)):
                        if local(elem.tag) != "row":
                            continue
                        if len(rows_out) >= max_rows:
                            truncated = True
                            elem.clear()
                            break
                        cells: dict[int, str] = {}
                        for c in elem:
                            if local(c.tag) != "c":
                                continue
                            ref = str(c.attrib.get("r") or "")
                            ci = col_index(ref) if ref else (max(cells) + 1 if cells else 0)
                            if ci >= max_cols:
                                truncated = True
                                continue
                            ctype = str(c.attrib.get("t") or "")
                            if ctype == "inlineStr":
                                val = "".join(t.text or "" for t in c.iter() if local(t.tag) == "t")
                            else:
                                raw = ""
                                for child in c:
                                    if local(child.tag) == "v":
                                        raw = child.text or ""
                                        break
                                if ctype == "s":
                                    try:
                                        val = shared[int(raw)]
                                    except Exception:
                                        val = ""
                                elif ctype == "b":
                                    val = "是" if raw == "1" else "否"
                                else:
                                    val = raw
                            cells[ci] = " ".join(str(val).split())[:80]
                        elem.clear()
                        if not cells:
                            continue
                        width = min(max(cells) + 1, max_cols)
                        max_col = max(max_col, width)
                        rows_out.append([cells.get(i, "") for i in range(width)])
                finally:
                    raw_sheet.close()
            if not sheets:
                sheets = ["Sheet1"]
            return {**base, "kind": "table", "sheet": sheets[0], "sheets": sheets[:8],
                    "text": "\n".join("\t".join(r) for r in rows_out), "truncated": bool(truncated),
                    "rows": rows_out, "rows_shown": len(rows_out), "columns_shown": min(max_col, max_cols)}
        except Exception:
            return {**base, "kind": "binary", "text": "", "truncated": False,
                    "hint": "无法读取该工作簿，可用 Excel / WPS 打开。"}

    def preview_file(self, path: Any = "") -> dict[str, Any]:
        """Read-only preview of a real result file or a file inside data_dir.

        Arbitrary paths are rejected; no process is launched and nothing is written.
        """
        if not isinstance(path, str) or not (1 <= len(path) <= 500) or "\x00" in path:
            return {"ok": False, "error": "文件路径无效"}
        with self.lock:
            rs = copy.deepcopy(self.state.get("result") or {})
            data_dir = str(self.cfg.get("data_dir") or "")
        allowed: set[str] = set()
        allowed_items = list(rs.get("files") if isinstance(rs.get("files"), list) else [])
        allowed_items += self._result_files(rs, journal=False)
        for item in allowed_items:
            if not isinstance(item, dict):
                continue
            try:
                allowed.add(os.path.normcase(os.path.realpath(str(item.get("path") or ""))))
            except Exception:
                pass
        candidate = Path(path.strip().strip('"'))
        if not candidate.is_absolute():
            if not data_dir:
                return {"ok": False, "error": "无法定位该文件"}
            candidate = Path(data_dir) / candidate
        try:
            rp = Path(os.path.realpath(str(candidate)))
        except Exception:
            return {"ok": False, "error": "文件路径无效"}
        inside_data = False
        if data_dir:
            try:
                inside_data = rp.is_relative_to(Path(os.path.realpath(data_dir)))
            except Exception:
                inside_data = False
        if not inside_data and os.path.normcase(str(rp)) not in allowed:
            return {"ok": False, "error": "只能预览本次结果生成的文件或本机数据目录内的文件"}
        if not rp.is_file():
            return {"ok": False, "error": "文件不存在或已被移动"}
        try:
            st = rp.stat()
            size = int(st.st_size)
        except Exception:
            return {"ok": False, "error": "无法读取文件信息"}
        ext = rp.suffix.lower()
        base: dict[str, Any] = {"ok": True, "name": rp.name, "path": str(rp), "size": size,
                                "mtime": int(st.st_mtime)}
        try:
            if ext in self._PREVIEW_IMAGE_EXT:
                if size > 2_000_000:
                    return {**base, "kind": "image", "text": "", "truncated": True,
                            "hint": "图片大于 2 MB，未加载内嵌预览。"}
                import base64
                mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                        ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}.get(ext, "image/png")
                with open(rp, "rb") as fh:
                    raw = fh.read(2_000_001)
                if len(raw) > 2_000_000:
                    return {**base, "kind": "image", "text": "", "truncated": True,
                            "hint": "图片大于 2 MB，未加载内嵌预览。"}
                return {**base, "kind": "image", "mime": mime, "text": "", "truncated": False,
                        "data_url": "data:" + mime + ";base64," + base64.b64encode(raw).decode("ascii")}
            if ext == ".xlsx":
                return self._preview_xlsx(rp, base)
            if ext in self._PREVIEW_TEXT_EXT:
                with open(rp, "rb") as fh:
                    raw = fh.read(self._PREVIEW_TEXT_LIMIT + 1)
                truncated = len(raw) > self._PREVIEW_TEXT_LIMIT
                raw = raw[:self._PREVIEW_TEXT_LIMIT]
                text = ""
                for enc in ("utf-8-sig", "utf-8", "gbk"):
                    try:
                        text = raw.decode(enc)
                        break
                    except Exception:
                        text = ""
                if not text and raw:
                    text = raw.decode("utf-8", "replace")
                text = text.replace("\x00", "")
                if truncated and text:
                    text += "\n\n…（文件较大，仅显示前部内容）"
                return {**base, "kind": "text", "text": text, "truncated": bool(truncated)}
            return {**base, "kind": "binary", "text": "", "truncated": False,
                    "hint": "此类型暂不支持内嵌预览，可在文件所在位置用对应应用打开。"}
        except Exception as exc:
            return {"ok": False, "error": f"读取文件预览失败：{type(exc).__name__}"[:120]}

    def submit(self, text: str) -> dict[str, Any]:
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "error": "先输入一句指令"}
        with self.lock:
            _from_queue_pre = bool(getattr(self._submission_source, "from_voice_queue", False))
            if self._voice_queue_drain_pending and not _from_queue_pre:
                return {"ok": False, "error": "正在开始执行排队语音，请稍候"}
            if self._voice_queue is not None and not _from_queue_pre:
                return {"ok": False, "error": "有一条语音正在排队，请先取消排队或等它执行"}
        flow_reply = self._flow_precheck_submit(text)
        if flow_reply is not None:
            if isinstance(flow_reply, dict) and flow_reply.get("ok") is not False:
                _st = flow_reply.get("state") if isinstance(flow_reply.get("state"), dict) else {}
                self._history_record(text, reply=(flow_reply.get("say") or flow_reply.get("message")
                                                   or _st.get("status") or ""), ok=True)
            return flow_reply
        with self.lock:
            _from_queue = bool(getattr(self._submission_source, "from_voice_queue", False))
            if _from_queue and not self._voice_queue_drain_pending:
                return {"ok": False, "cancelled": True, "error": "排队语音已取消"}
            if self._voice_queue_drain_pending and not _from_queue:
                return {"ok": False, "error": "正在开始执行排队语音，请稍候"}
            if self._voice_queue is not None and not _from_queue:
                return {"ok": False, "error": "有一条语音正在排队，请先取消排队或等它执行"}
            if self._closing or self._picking_wav or self.state.get("phase") == "confirm" or self.state.get("voice_review"):
                return {"ok": False, "error": "请先处理待确认的操作或取消"}
            if self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                return {"ok": False, "error": "正在测试麦克风（只识别不执行），请先结束测试"}
            if self.state.get("busy"):
                ag_reply = self._handle_busy_agent_submit(text)
                if ag_reply is not None:
                    return ag_reply
                return {"ok": False, "error": "上一条指令还在执行，请稍候或先停止"}
            if self.state.get("voice_recording") or self.state.get("voice_busy"):
                return {"ok": False, "error": "正在录音/识别语音，请先等语音输入结束"}
            self._script_review = None
            if re.fullmatch(r'(?:请|帮我|请帮我)?(?:把|将)?(?:刚才|上次|上一步|上一条|这次|这一步)的?(?:操作|指令|步骤|结果)?(?:保?存为|保?存成|转为|转成|生成)(?:一个)?脚本[。！!]?', text):
                saved = self._save_completed_turn(self._last_reusable_id, from_command=True)
                self._history_record(text, reply=(saved.get('say') or saved.get('error') or ''),
                                     ok=bool(saved.get('ok')))
                if saved.get('ok') and self.state.get('continuous'):
                    self._schedule_continuous_relisten(self._continuous_epoch)
                return saved
            local_ui = self._handle_local_ui_command(text)
            if local_ui is not None:
                if local_ui.get("ok"):
                    if local_ui.get('ui_command') not in ('reader','move_panel'):
                        self.state["result"] = None
                    self.state["voice_review"] = False
                    if self.state.get("continuous"):
                        if not self.state.get("listening_paused"):
                            self.state["status"] += " · 即将继续聆听"
                        self._schedule_continuous_relisten(self._continuous_epoch)
                    local_ui["state"] = self.get_state()
                    self._history_record(text, reply=(local_ui.get("say") or local_ui["state"].get("status") or ""),
                                         ok=True)
                return local_ui
            self.state["voice_review"] = False
            self._last_reusable = None
            self._reader.expanded=False
            self.agent.stop.reset()
            self._main_task_seq += 1
            self._active_task_id = self._main_task_seq
            self._last_task_outcome = None
            self.state.update({"busy": True, "phase": "thinking", "status": "正在理解指令…",
                               "status_kind": "thinking", "plan": None, "result": None, "notice": None})
            if self.state.get("mode") == "task":
                self.state["status"] = "正在拆解长任务（生成可见子步骤）…"
                self.state["task"] = None
            self._run_started = time.time()
            hid = self._history_record(text, pending=True)
        self._dismiss_persistent_bubble()
        self.agent.last_run_id = ""
        is_voice = getattr(self._submission_source, 'voice', False)
        worker = threading.Thread(target=self._run_submission, args=(text, is_voice, hid),
                                  name="desktop-web-worker", daemon=True)
        with self.lock:
            self.worker = worker
            # Only the main command worker accepts the experimental voice
            # follow-up path; flow/replay workers stay isolated.
            self._voice_followup_task = worker
        worker.start()
        return {"ok": True}

    def _run_submission(self, text: str, is_voice: bool = False, history_id: str = "") -> None:
        self.agent._submission.armed = True
        self.agent._submission.is_voice = is_voice
        self._history_source.hid = history_id
        try:
            self._run_worker(text)
        finally:
            self._history_source.hid = ""
            self.agent._submission.armed = False
            self.agent._submission.is_voice = False
            with self.lock:
                if self._voice_followup_task is threading.current_thread():
                    self._voice_followup_task = None
            self._history_expire(history_id)

    def _run_worker(self, text: str, history_id: str = "") -> None:
        if not history_id:
            history_id = str(getattr(self._history_source, "hid", "") or "")
        res: dict[str, Any] = {}
        with self.lock:
            _epoch = self._continuous_epoch
            _mode = str(self.state.get("mode") or "single")
            _task_id = int(self._active_task_id or 0)
        try:
            if self._closing or (getattr(self.agent._submission, 'armed', False) is True and self.agent.stop.event.is_set()):
                res = dict(ok=False, route='stop', cancelled=True, actions=[], executed=0,
                           stop_reason=self.agent.stop.reason or 'stopped', say='已停止，没有继续执行。')
            elif _mode != "task" and router.is_pure_wait(text, self.cfg):
                # Phase 5: canonical pure-wait phrases are fully handled by the
                # local wait rule (all WeChat detectors are provably false for
                # them). Skip unrelated feature modules on the first wait
                # submission. Task mode keeps the original predicate chain.
                res = self.agent.run(text, auto_confirm=False, dry_run=False)
            elif wechat_entry.recovery_requested(text):
                res = self.agent.probe_wechat_local(entry_button=True,bring=True)
            elif wechat_entry.probe_requested(text):
                res = self.agent.probe_wechat_local(entry_button=True)
            elif str(text).strip() in ("检测微信", "检查微信"):
                # Always local, even in long-task mode; never start a cloud
                # task breakdown or feed this into later vision context.
                res = self.agent.probe_wechat_local()
            elif (_mode == "task" and not wechat_entry.mentions_entry(text)
                  and router.dictation_text(text) is None
                  and not product_batch.mentions(text) and not product_batch.parse_command(text)
                  and not browser_tab.mentions(text) and not browser_scroll.mentions(text) and not browser_reviews.mentions(text)
                  and not wechat_window.close_request(text)
                  and not wechat_window.mentions_resize(text) and not wechat_window.parse_command(text, wechat_active=True)
                  and not app_launch.parse_command(text)
                  and not quick_intents.reply(text) and not page_export.parse_command(text) and not page_export.heading_request(text)
                  and not page_export.collection_clarification(text)
                  and not wechat_command.parse_active_session(text)):
                res = self.agent.run_task(text, on_update=self._task_update)
            elif self._use_agent_core(text, _mode):
                res = self.agent.run_agent(text, auto_confirm=False)
            else:
                res = self.agent.run(text, auto_confirm=False, dry_run=False)
        except Exception as exc:
            _error_log(f"submission failed: {type(exc).__name__}: {str(exc)[:300]}")
            res = {"ok": False, "error_code": "E_INTERNAL", "error": "本机助手处理失败，未自动重试。",
                   "route": "vision", "say": ""}
        private = 'credential' in ((res.get('gate') or {}).get('categories') or ())
        if private:
            # The receipt, follow-up context, caption and optional speech all
            # consume this view; neither arguments nor echoed input belongs here.
            label = ('已停止敏感操作。' if res.get('cancelled') else '敏感操作未完成。'
                     if not res.get('ok') else '敏感操作已派发，请核对结果。')
            execution = res.get('execution') or {}
            rows = [{k: r.get(k) for k in ('ok', 'verified', 'attempts')}
                    for r in execution.get('results') or []]
            res = dict(res, say=label, error=label if res.get('error') else '',
                       descriptions=[self._private_action_label(a) for a in res.get('actions') or []],
                       actions=[], execution=dict(execution, results=rows))
        if (res.get('ok') and not res.get('cancelled') and (res.get('execution') or {}).get('unverified')
                and not str(res.get('say') or '').strip()):
            # The same fallback goes to the panel, mini caption, and speech.
            res = dict(res, say='已派发操作，目标结果未核实。请核对当前界面，不会自动重试。')
        try:
            # Short in-memory follow-up context for the vision model (never
            # written to audit): lets "确认/继续/发给他" refer to the last turn.
            pure_wait = router.is_pure_wait(text, self.cfg)
            if (private or res.get('cancelled') or not res.get('ok') or 'credential' in safety_gate.classify(text, [])[0]
                    or (not pure_wait and (router.dictation_text(text) is not None
                        or quick_intents.feedback(text) or quick_intents.manual_prompt(text)
                        or product_batch.mentions(text) or page_export.collection_clarification(text)))):
                self.agent._recent_context = ''
            elif not res.get("local_diagnostic") and (pure_wait or not wechat_entry.mentions_entry(text)):
                say = str(res.get("say") or res.get("error") or "").replace("\n", " ")[:240]
                # Binding failures have no action list. Do not later include
                # a private session name in the vision model's context.
                if pure_wait:
                    session = False
                else:
                    session = (any(a.get('action')=='wechat_session' for a in res.get('actions') or [])
                               or wechat_command.parse_active_session(text) is not None)
                line = f"用户：{'[微信会话选择]' if session else str(text)[:160]}\n助手：{say}"
                prev = str(getattr(self.agent, "_recent_context", "") or "")
                self.agent._recent_context = (prev + "\n" + line).strip()[-1800:]
        except Exception:
            self.agent._recent_context = ''
        queue_dropped = False
        with self.lock:
            self._current_plan = None
            if private:
                self.state['voice_transcript'] = ''
            self.state["busy"] = False
            if res.get("error_code") or res.get("error"):
                self.state["phase"] = "error"
                self.state["status"] = str(res.get("error") or "执行失败")
                self.state["status_kind"] = "error"
            elif res.get("cancelled") or res.get("route") == "stop":
                self.state["phase"] = "cancelled"
                self.state["status"] = str(res.get("say") or "已取消")
                self.state["status_kind"] = "cancelled"
            elif res.get('ok') and (res.get('execution') or {}).get('unverified'):
                rows = res['execution'].get('results') or []
                saved = any(r.get('file_verified') and r.get('display_verified') is False for r in rows)
                self.state.update(phase='done', status='已保存标题文件 · 记事本显示未核实' if saved else '已派发 · 目标结果未核实', status_kind='info')
            elif res.get("ok"):
                self.state["phase"] = "done"
                if res.get("route") == "agent_core":
                    if res.get("mode") == "context" or not (res.get("executed") or 0):
                        self.state["status"] = str(res.get("say") or "智能体已完成处理")[:120]
                    else:
                        mc = int(((res.get("agent") or {}).get("model_calls")) or 0)
                        suffix = " · 本地工具链（0 次模型调用）" if mc == 0 else f" · 模型调用 {mc} 次"
                        self.state["status"] = f"已完成并核实 {int(res.get('executed') or 0)} 个工具步骤{suffix}"
                elif res.get("ignored") or not (res.get("executed") or 0):
                    self.state["status"] = (str(res.get('say') or '已完成检测') if res.get('local_diagnostic') else
                                            "没有执行操作" if res.get("ignored") else "已回复 · 未操作电脑")
                elif res.get("route") == "fast":
                    self.state["status"] = f"已完成 {int(res.get('executed') or 0)} 个动作 · 本地快捷指令（未调用模型）"
                else:
                    self.state["status"] = f"已完成 {int(res.get('executed') or 0)} 个动作"
                self.state["status_kind"] = "ok"
            else:
                self.state["phase"] = "error"
                self.state["status"] = "部分动作未完成，详见结果与本地审计"
                self.state["status_kind"] = "error"
            self.state["plan"] = None
            self.state["result"] = self._result_summary(res)
            self._last_reusable = None if private else script_recorder.reusable_result(res, text)
            self._last_reusable_id = res.get('run_id') if self._last_reusable else None
            self.state['result']['can_save_script'] = self._last_reusable is not None
            asks = [str(a.get('text') or '') for a in (res.get('actions') or [])
                    if isinstance(a, dict) and a.get('action') == 'ask']
            if asks and not self.state['result']['say']:
                self.state['result']['say'] = asks[-1]
            self._reader.remember(self.state['result'], preview=not (asks or res.get('ignored')))
            if res.get("route") == "task":
                if isinstance(res.get("task"), dict):
                    self.state["task"] = res["task"]
                if res.get("ok"):
                    self.state["phase"] = "done"
                    self.state["status"] = "长任务完成 · 各步已按计划验证文字或动作回执，最终业务结果请核对"
                    self.state["status_kind"] = "ok"
                elif res.get("cancelled"):
                    self.state["phase"] = "cancelled"
                    self.state["status"] = str(res.get("say") or "长任务已停止")[:300]
                    self.state["status_kind"] = "cancelled"
                else:
                    self.state["phase"] = "error"
                    self.state["status"] = str(res.get("error") or res.get("say") or "长任务失败")[:300]
                    self.state["status_kind"] = "error"
            # A queued next sentence belongs to this turn only when the turn
            # finished cleanly. Failure/cancellation must not release a
            # stored command into an unexpected desktop state.
            if self._voice_queue is not None and self.state.get("phase") != "done":
                queue_dropped = self._clear_voice_queue_locked()
                if queue_dropped:
                    self.state["status"] = (str(self.state.get("status") or "任务未完成")
                                            + " · 排队语音未执行")[:300]
            self._return_to_mini(_epoch)
            self._last_task_outcome = {
                "id": _task_id,
                "ok": self.state.get("phase") == "done",
                "phase": str(self.state.get("phase") or ""),
                "status": str(self.state.get("status") or ""),
                "status_kind": str(self.state.get("status_kind") or ""),
                "result": self.state.get("result"),
            }
            # Finish this entry before releasing the lock: an immediately
            # following submit may replace self.state['result'] with its own.
            if history_id:
                _hist_res = self.state.get("result") or {}
                _hist_reply = str(_hist_res.get("say") or _hist_res.get("error") or self.state.get("status") or "")
                _hist_ok = bool(_hist_res.get("ok")) and not any(_hist_res.get(k) for k in ('cancelled', 'error_code', 'error'))
                if _hist_ok and _hist_res.get('unverified'):
                    _hist_ok = None
                self._history_finish(history_id, reply=_hist_reply, ok=_hist_ok)
        tts_text = ""
        try:
            bubble_text = ""
            persistent = False
            if asks:
                bubble_text = asks[-1]
                persistent = True
            elif res.get("error_code") or res.get("error"):
                bubble_text = str(res.get("error") or "执行失败")
            elif res.get("cancelled") or res.get("route") == "stop":
                bubble_text = str(res.get("say") or "已取消")
            elif res.get("ok"):
                bubble_text = str(res.get("say") or "").strip()
                if not bubble_text:
                    bubble_text = ("已完成 %d 个动作" % int(res.get("executed") or 0)) if not res.get("ignored") else "已忽略这条无意义片段"
            if bubble_text:
                if queue_dropped:
                    bubble_text = (bubble_text + (" " if bubble_text else "")
                                   + "排队的语音未执行。").strip()
                self._bubble("assistant", bubble_text[:1024], persistent=persistent)
                # Ask questions (persistent assistant bubbles) MUST also be read
                # aloud when optional TTS is enabled.
                tts_text = bubble_text[:240]
        except Exception:
            pass
        if tts_text:
            self._maybe_tts(tts_text, _epoch)
        self._win_show(activate=False)
        if self._voice_queue is not None:
            try:
                self._schedule_voice_queue_drain()
            except Exception:
                pass
        # Only after busy=False/phase is settled (confirm included) may a new
        # listening cycle start; epoch invalidates any late earlier turn.
        try:
            self._schedule_continuous_relisten(_epoch)
        except Exception:
            pass

    def _task_update(self, task: dict[str, Any]) -> None:
        with self.lock:
            self.state["task"] = task

    def confirm(self, approved: bool, permanent: bool = False, review_id: str | None = None) -> dict[str, Any]:
        with self.lock:
            if not self.state.get("busy") or self.state.get("phase") != "confirm" or self.confirm_event.is_set():
                return {"ok": False, "error": "当前没有待确认的动作"}
            if type(approved) is not bool or type(permanent) is not bool:
                return {'ok':False, 'error':'无法识别确认选项。'}
            expected = (self.state.get('plan') or {}).get('review_id')
            if ((approved or review_id is not None) and (not expected or review_id != expected)):
                return {'ok':False,'error':'待确认的操作已变化，请重新核对目标和步骤。'}
            if approved and (self._closing or self.agent.stop.event.is_set() or time.monotonic() >= self._confirm_deadline):
                return {'ok':False,'error':'本次操作已停止或确认已超时。'}
            if approved and permanent:
                gate = ((self.state.get("plan") or {}).get("gate") or {})
                if (gate.get('once') or gate.get('pointer') or
                        set(gate.get('categories') or ()).intersection(safety_gate.GRANT_EXCLUDED_BY_DEFAULT)):
                    return {'ok':False,'error':'这次操作只能单次授权，不能设置永久允许。'}
                cats = [str(c) for c in (gate.get("categories") or []) if c and c != "input"]
                safe = [c for c in cats if c not in safety_gate.GRANT_EXCLUDED_BY_DEFAULT
                        and c in safety_gate.GRANTABLE_CATEGORIES]
                grant = safety_gate.permanent_grant_state(self.cfg)
                cur = grant['categories'] if grant['enabled'] else []
                if safe:
                    r = self.set_permanent_grant(True, sorted(set(cur) | set(safe)))
                    if not r.get("ok"):
                        return r
            self.confirm_decision = bool(approved)
            self.state["plan"] = None
            if approved:
                self.state["phase"] = "executing"
                self.state["status"] = "已确认 · 正在执行…"
                self.state["status_kind"] = "executing"
            else:
                self.state["phase"] = "cancelled"
                self.state["status"] = "已取消 · 没有执行任何动作"
                self.state["status_kind"] = "cancelled"
            self.confirm_event.set()
        return {"ok": True}

    # ------------------------------------------------------- Agent Core integration helpers (private)
    def _agent_public_state(self) -> dict[str, Any]:
        rt = getattr(self.agent, "_agent_runtime", None)
        if rt is not None:
            try:
                return rt.public_state()
            except Exception:
                pass
        return {
            "running": False, "state": "idle", "phase": "idle", "current_tool": "",
            "current_detail": "", "recent_steps": [], "elapsed_ms": 0,
            "last_verified": None, "steps_done": 0, "model_calls": 0, "cache_hits": 0, "can_save_trace": False,
        }

    def _use_agent_core(self, text: str, mode: str) -> bool:
        try:
            acfg = (self.cfg.get("agent_core") or {})
            if acfg.get("enabled") is False:
                return False
            raw = str(text or "").strip()
            if not raw:
                return False
            explicit = bool(re.match(r"^\s*(?:智能体|智能任务|智能模式|agent)\s*[：:]\s*", raw, re.I))
            if mode == "task" and not explicit and not acfg.get("task_mode_uses_agent_core"):
                return False
            # Phase 5: importing agent_runtime loads the complete Agent Core tool
            # stack (rpa_backend/comtypes/UIA/PIL/Office helpers) on first use.
            # Only texts that can possibly route to Agent Core import it; the
            # actual decision is still made by agent_runtime.should_use_agent_core.
            rt = getattr(self.agent, "_agent_runtime", None)
            candidate = explicit
            if not candidate and rt is not None:
                try:
                    candidate = bool(rt.has_active_context())
                except Exception:
                    candidate = True
            if not candidate:
                low = raw.lower()
                candidate = bool(
                    re.search(r"把(?:刚刚|刚才)(?:完成|做完|执行)的(?:过程|操作|步骤)?保存下来|"
                              r"把刚刚完成的过程保存下来|保存刚才的过程", raw)
                    or ("http" in low and any(w in raw for w in ("打开", "提取", "标签")))
                    or (any(ext in low for ext in (".pdf", ".xlsx", ".csv"))
                        and any(w in raw for w in ("提取", "读取", "统计", "筛选", "排序", "整理",
                                                   "汇总", "导出", "生成表格", "表格")))
                )
            if not candidate:
                return False
            import agent_runtime
            body, explicit = agent_runtime.strip_agent_prefix(text)
            if explicit and not body:
                return False
            return bool(agent_runtime.should_use_agent_core(text, self.state, self.cfg, rt))
        except Exception:
            return False

    def _handle_busy_agent_submit(self, text: str) -> dict[str, Any] | None:
        """While an Agent Core turn is running/paused, allow append/steer/pause/resume/cancel via submit."""
        rt = getattr(self.agent, "_agent_runtime", None)
        if rt is None:
            return None
        st = rt.context.state
        if st not in ("running", "paused"):
            return None
        try:
            ag_state = rt.public_state()
        except Exception:
            return None
        if not ag_state.get("running"):
            return None
        state_brief = {"busy": True, "phase": self.state.get("phase"), "status": self.state.get("status"), "agent": ag_state}
        s = str(text or "").strip()
        try:
            if re.fullmatch(r"(?:先)?暂停(?:一下)?[。！!]?", s):
                r = rt.pause()
                state_brief["agent"] = rt.public_state()
                return {"ok": True, "agent_control": "paused", "message": r.get("say"), "state": state_brief}
            if re.fullmatch(r"(?:继续|接着做|继续执行|继续任务)[。！!]?", s) and st == "paused":
                r = rt.resume()
                state_brief["agent"] = rt.public_state()
                return {"ok": True, "agent_control": "resumed", "message": r.get("say"), "state": state_brief}
            if re.fullmatch(r"(?:取消任务|取消智能任务|不做了|算了)[。！!]?", s):
                rt.cancel()
                return {"ok": True, "agent_control": "cancel_requested", "message": "已取消当前智能任务。",
                        "state": state_brief}
            r = rt.steer(s)
            return {"ok": True, "agent_control": "steered", "steered": bool(r.get("ok")),
                    "message": r.get("say"), "state": state_brief}
        except Exception:
            return None

    def _stop_flow_for_bridge(self) -> None:
        self._flow_review = None
        fm = getattr(self.agent, "_flow_manager", None)
        if fm is not None:
            try:
                fm.stop_active()
            except Exception:
                pass

    def stop(self) -> dict[str, Any]:
        with self.lock:
            # A normal stop while recording only a queued follow-up cancels
            # that recording; the running task continues. Global emergency
            # stop still reaches request_stop() before this method.
            followup_only = bool(self._voice_followup_mode and self.state.get("busy")
                                 and (self.state.get("voice_recording") or self.state.get("voice_busy")))
            if (not followup_only and self.state.get("busy")
                    and not (self.state.get("voice_recording") or self.state.get("voice_busy"))
                    and self._voice_followup_cancel_at
                    and time.monotonic() - self._voice_followup_cancel_at < 0.7):
                # Swallow the second click of a double-click after cancelling
                # the follow-up recording; it must not stop the running task.
                followup_only = True
        if not followup_only:
            self._stop_flow_for_bridge()
            rt = getattr(self.agent, "_agent_runtime", None)
            if rt is not None:
                try:
                    rt.cancel()
                except Exception:
                    pass
        with self.lock:
            self._script_review = None
            self._flow_review = None
            had_queue = self._clear_voice_queue_locked()
            self._interrupt_speech()
            self._clear_caption()
            if self.state.get('voice_test_active') or self.state.get('voice_test_busy'):
                self.voice_test_cancel()
                return {'ok': True, 'cancelled': True, 'busy': False}
            if self._picking_wav:
                self._voice_generation += 1  # discard a later dialog result, even if the caller resets stop
            busy = bool(self.state.get("busy"))
            phase = self.state.get("phase")
            recording = bool(self.state.get("voice_recording") or self.state.get("voice_busy"))
            _cont = bool(self.state.get("continuous"))
            _epoch = self._continuous_epoch
            _paused = bool(self.state.get("listening_paused"))
            if recording:
                self.voice_cancel()
            if had_queue and not (busy or recording):
                self.state["status"] = "已停止并取消排队语音"
                self.state["status_kind"] = "info"
        if recording:
            # r23: stopping the current recording must not end the user's
            # chosen continuous mode. Resume listening unless already standby.
            if _cont and not _paused:
                self._schedule_continuous_relisten(_epoch)
            if followup_only:
                return {"ok": True, "cancelled": True, "busy": True,
                        "phase": self.state.get("phase")}
            return {"ok": True, "cancelled": True, "busy": False, "phase": "cancelled"}
        if followup_only:
            return {"ok": True, "cancelled": True, "busy": True,
                    "phase": self.state.get("phase")}
        if busy:
            try:
                self.agent.stop.request_stop("user_stop")
            except Exception:
                pass
            if phase == "confirm":
                self.confirm_decision = False
                self.confirm_event.set()
            with self.lock:
                if self.state.get("phase") in ("thinking", "executing"):
                    self.state["status"] = "正在停止…"
                    self.state["status_kind"] = "cancelled"
        return {"ok": True, "busy": busy}

    # ------------------------------------------------------ continuous dialogue
    def _on_stop_request(self, reason: str) -> None:
        """Only global emergency stop (hotkey/double-Esc) exits continuous mode.

        A normal stop button / stop-word / cancellation is a per-turn action and
        must leave the user's selected mode and continuous flag untouched.
        """
        self._stop_flow_for_bridge()
        rt = getattr(self.agent, "_agent_runtime", None)
        if rt is not None:
            try:
                rt.cancel()
            except Exception:
                pass
        with self.lock:
            self._script_review = None
            self._flow_review = None
            self._clear_voice_queue_locked()
            self._interrupt_speech()
            if self.state.get('voice_test_active') or self.state.get('voice_test_busy'):
                self.voice_test_cancel()
            if self.state.get("voice_recording") or self.state.get("voice_busy"):
                self.voice_cancel()
            if str(reason) not in ("hotkey", "esc_double"):
                return
            self._resume_mini_epoch = None
            self._clear_caption()
        try:
            import screen_overlay
            screen_overlay.clear_draw()
            screen_overlay.dismiss_persistent()
        except Exception:
            pass
        try:
            with self.lock:
                if self.state.get("continuous"):
                    self._continuous_epoch += 1
                    self.state["continuous"] = False
                    self.state["listening_paused"] = False
                    if self.state.get("mode") == "continuous":
                        self.state["mode"] = "single"
                    self.state["status"] = "已停止并退出持续对话，本次语音不会执行"
                    self.state["status_kind"] = "cancelled"
        except Exception:
            pass

    def _continuous_idle_limit(self) -> float:
        try:
            raw = (self.cfg.get("voice") or {}).get("continuous_idle_timeout_s")
            return max(0.0, float(raw if raw is not None else 0.0))
        except Exception:
            return 0.0

    def _return_to_mini(self, epoch: int) -> None:
        """Called under lock, before publishing a reply on the chosen surface."""
        if (self._resume_mini_epoch == epoch == self._continuous_epoch and self.state.get('continuous')
                and not self._interacting() and not self.state.get('voice_review') and not self._drag_state):
            anchor = self._attention_disc
            self._resume_mini_epoch = self._attention_disc = None
            result = self.set_mini(True)
            if result.get('ok') and anchor:
                self._set_geometry(*anchor, self._last_w, self._last_h)
            if not result.get('ok'):
                self.state.update(status=result.get('error') or '未能恢复小窗', status_kind='error')

    # ------------------------------------------ experimental task-time voice follow-up
    def _voice_followup_feature_enabled(self) -> bool:
        return bool((self.cfg.get("voice") or {}).get("queue_while_busy"))

    def _clear_voice_followup_locked(self) -> None:
        self._voice_followup_mode = False
        self._voice_followup_task_id = 0
        self.state["voice_followup_recording"] = False
        self.state["voice_followup_busy"] = False

    def _voice_followup_owner_locked(self) -> tuple[str, dict[str, Any] | None]:
        """Classify which main task owns the active follow-up recording.

        ``current`` means the main worker that accepted the follow-up is still
        running; ``late`` means that worker finished and its outcome (and UI
        state) is still the current one; ``ambiguous`` means the task can no
        longer be identified safely and the transcript must not be executed.
        """
        ftid = int(self._voice_followup_task_id or 0)
        if self.state.get("busy"):
            task = self._voice_followup_task
            active = int(self._active_task_id or 0)
            if task is not None and task.is_alive():
                if ftid == 0:
                    # Internal callers/tests may set follow-up mode directly;
                    # bind it to the live main worker when no task id was recorded.
                    self._voice_followup_task_id = ftid = active
                if ftid == active:
                    return "current", None
            elif active == 0 and ftid == 0:
                # Same compatibility for direct state fixtures without a worker.
                return "current", None
            return "ambiguous", None
        outcome = self._last_task_outcome
        if (outcome is not None and int(outcome.get("id") or 0) == ftid
                and self.state.get("phase") == outcome.get("phase")
                and self.state.get("status") == outcome.get("status")
                and self.state.get("status_kind") == outcome.get("status_kind")
                and self.state.get("result") is outcome.get("result")):
            return "late", outcome
        return "ambiguous", None

    def _append_voice_followup_note_locked(self, note: str) -> None:
        """Append a follow-up outcome without replacing the task's error/result."""
        base = str(self.state.get("status") or "").strip()
        if note in base:
            return
        self.state["status"] = ((base + " · ") if base else "") + note

    def _finish_late_followup_locked(self, text: str, generation: int, *, review: bool,
                                     owner: str, outcome: dict[str, Any] | None) -> str:
        """Handle a follow-up recording that outlived the task it was bound to.

        Called under ``self.lock`` while ``_voice_followup_mode`` is still set.
        Returns ``queue`` when a late sentence from a successful task was queued
        for one execution, ``relisten`` when continuous listening may resume, or
        ``handled`` when the assistant is closing.
        """
        ftid = int(self._voice_followup_task_id or 0)
        self._clear_voice_followup_locked()
        if self._closing:
            return "handled"
        if review:
            self._append_voice_followup_note_locked("下一句未加入排队，未执行；请重新说一次")
            return "relisten"
        if owner == "late" and outcome is not None and bool(outcome.get("ok")):
            if (self.state.get("busy") or self._voice_queue is not None
                    or self._voice_queue_drain_pending
                    or self.state.get("voice_recording") or self.state.get("voice_busy")
                    or self.state.get("voice_test_active") or self.state.get("voice_test_busy")
                    or self.state.get("voice_review") or self.state.get("phase") != "done"):
                self._append_voice_followup_note_locked(
                    "下一句未执行（当前状态已变化），请重新说一次")
                return "relisten"
            self._voice_queue = {"text": text, "ts": time.time(),
                                 "generation": generation, "task_id": ftid}
            self._voice_queue_epoch += 1
            short = self._history_sanitize(text, 60)
            self.state["status"] = ("下一句已排队：" + short
                                    + "（上一任务已完成，随即执行）")[:300]
            self.state["status_kind"] = "thinking"
            return "queue"
        if owner == "late":
            self._append_voice_followup_note_locked("下一句未执行")
        else:
            self._append_voice_followup_note_locked(
                "追加语音未执行（无法确认所属任务，请重新说一次）")
        return "relisten"

    def _clear_voice_queue_locked(self) -> bool:
        if self._voice_queue is None:
            return False
        self._voice_queue = None
        self._voice_queue_epoch += 1
        return True

    def _voice_followup_block_reason_locked(self) -> str | None:
        voice = self.cfg.get("voice") or {}
        if not self._voice_followup_feature_enabled():
            return "上一条指令还在执行，请稍候或先停止"
        if not bool(voice.get("enabled")):
            return "语音输入已关闭（voice.enabled=false）"
        if bool(voice.get("review_before_send")):
            return "已开启“先看文字”，任务执行中暂不支持语音排队"
        if self._voice_queue is not None or self._voice_queue_drain_pending:
            return "已有一句语音在排队；请先取消排队或等它执行"
        if self._voice_followup_task is None or not self._voice_followup_task.is_alive():
            return "当前任务类型暂不支持语音排队，请等它结束或先停止"
        if self.state.get("phase") == "confirm":
            return "当前任务正在等待确认，请先确认或取消"
        if self._tts_speaking:
            return "当前正在播报，请稍候再录下一句"
        if self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
            return "正在测试麦克风，请先结束测试"
        if self.state.get("voice_review"):
            return "上次识别的文字还没发送，请先处理"
        return None

    def _voice_followup_allowed_locked(self) -> bool:
        return (bool(self.state.get("busy"))
                and not self.state.get("voice_recording")
                and not self.state.get("voice_busy")
                and self._voice_followup_block_reason_locked() is None)

    def _voice_queue_drain_ready_locked(self) -> bool:
        return (not self._closing and self._voice_queue is not None
                and not self._voice_queue_drain_pending
                and not self.state.get("busy")
                and not self.state.get("voice_recording") and not self.state.get("voice_busy")
                and not self.state.get("voice_test_active") and not self.state.get("voice_test_busy")
                and not self.state.get("voice_review")
                and self.state.get("phase") == "done"
                and not self._tts_speaking)

    def _handle_busy_followup_transcript_locked(self, text: str, generation: int) -> None:
        """Handle a transcript captured while a task is still running.

        Called under ``self.lock`` after voice_busy was cleared. Agent Core
        turns reuse their existing steering inbox; ordinary tasks receive at
        most one in-memory next sentence. This helper never calls submit().
        """
        followup_task_id = int(self._voice_followup_task_id or 0)
        followup = bool(self._voice_followup_mode and self.state.get("busy"))
        self._clear_voice_followup_locked()
        if not followup or generation != self._voice_generation or self._closing:
            return

        def audit(kind: str) -> None:
            try:
                self.agent._audit({"phase": "voice_followup", "kind": kind, "ok": True})
            except Exception:
                pass

        if self.state.get("phase") == "confirm":
            # A pending confirmation is an explicit safety pause. Never steer,
            # stop or queue from a follow-up recording that overlapped it.
            self.state["status"] = "当前任务正在等待确认，本次下一句语音未加入"
            self.state["status_kind"] = "info"
            audit("blocked_confirm")
            return
        # Agent Core already accepts pause/resume/cancel phrases through its
        # steering inbox. "暂停" is also a legacy local stop word, so hand
        # Agent Core control phrases to that path first; ordinary "停/停止/
        # 取消" still stop the running task.
        s = str(text or "").strip()
        agent_core_control = False
        try:
            rt = getattr(self.agent, "_agent_runtime", None)
            if rt is not None and rt.context.state in ("running", "paused"):
                agent_core_control = bool(
                    re.fullmatch(r"(?:先)?暂停(?:一下)?[。！!]?", s)
                    or re.fullmatch(r"(?:继续|接着做|继续执行|继续任务)[。！!]?", s)
                    or re.fullmatch(r"(?:取消任务|取消智能任务|不做了|算了)[。！!]?", s))
        except Exception:
            agent_core_control = False
        if router.is_stop_command(text) and not agent_core_control:
            self._clear_voice_queue_locked()
            audit("stop")
            self.stop()
            with self.lock:
                self.state["status"] = "收到停止口令，正在停止当前任务…"
                self.state["status_kind"] = "cancelled"
            return
        if bool(self.state.get("continuous")) and router.is_continuous_exit_command(text):
            self._continuous_epoch += 1
            self.state["continuous"] = False
            self.state["listening_paused"] = False
            if self.state.get("mode") == "continuous":
                self.state["mode"] = "single"
            self.state["status"] = "已退出持续对话 · 当前任务继续"
            self.state["status_kind"] = "info"
            audit("exit_continuous")
            return
        agent_reply = None
        try:
            agent_reply = self._handle_busy_agent_submit(text)
        except Exception:
            agent_reply = None
        if agent_reply is not None:
            control = str(agent_reply.get("agent_control") or "")
            ok = bool(agent_reply.get("ok")) and not (
                control == "steered" and agent_reply.get("steered") is False)
            msg = str(agent_reply.get("message") or agent_reply.get("error") or "")
            if control == "cancel_requested":
                msg = msg or "收到取消口令，正在停止当前智能任务…"
                self.state["status_kind"] = "cancelled"
            elif control == "paused":
                msg = msg or "已暂停，当前步骤停在安全检查点。"
                self.state["status_kind"] = "info"
            elif control == "resumed":
                msg = msg or "已继续执行。"
                self.state["status_kind"] = "thinking"
            elif ok:
                msg = msg or "已收到追加/纠正要求，会在下一个安全检查点纳入执行。"
                self.state["status_kind"] = "thinking"
            else:
                msg = msg or "未能提交语音追加/纠正。"
                self.state["status_kind"] = "error"
            self.state["status"] = msg[:240]
            audit("steer_" + (control or "unknown"))
            return
        if bool((self.cfg.get("voice") or {}).get("review_before_send")):
            self.state["status"] = "已开启“先看文字”，任务中语音排队未启用"
            self.state["status_kind"] = "info"
            audit("blocked_review")
            return
        if (not self._voice_followup_feature_enabled()
                or self._voice_queue is not None or self._voice_queue_drain_pending):
            self.state["status"] = "任务中语音排队当前不可用，本次未加入队列"
            self.state["status_kind"] = "info"
            audit("blocked")
            return
        self._voice_queue = {"text": text, "ts": time.time(), "generation": generation,
                             "task_id": followup_task_id}
        self._voice_queue_epoch += 1
        short = self._history_sanitize(text, 60)
        self.state["status"] = ("下一句已排队：" + short
                                + "（当前任务结束后自动执行，可点排队条取消）")[:300]
        self.state["status_kind"] = "thinking"
        audit("queued")

    def _schedule_voice_queue_drain(self) -> bool:
        with self.lock:
            if self._voice_queue is not None and not self._voice_followup_feature_enabled():
                self._clear_voice_queue_locked()
                return False
            if not self._voice_queue_drain_ready_locked():
                return False
            self._voice_queue_drain_pending = True
            item = dict(self._voice_queue or {})
            epoch = self._voice_queue_epoch
        threading.Thread(target=self._voice_queue_drain_worker, args=(item, epoch),
                         name="desktop-web-voice-queue", daemon=True).start()
        return True

    def _voice_queue_drain_worker(self, item: dict[str, Any], epoch: int) -> None:
        try:
            time.sleep(0.25)
            with self.lock:
                if (self._closing or self._voice_queue is None or self._voice_queue != item
                        or self._voice_queue_epoch != epoch or not self._voice_queue_drain_pending):
                    return
                if not self._voice_followup_feature_enabled() or self.state.get("phase") != "done":
                    self._clear_voice_queue_locked()
                    return
                if (self.state.get("busy") or self.state.get("voice_recording") or self.state.get("voice_busy")
                        or self.state.get("voice_test_active") or self.state.get("voice_test_busy")
                        or self.state.get("voice_review") or self._tts_speaking):
                    return
                text = str(item.get("text") or "").strip()
                self._voice_queue = None
                self._voice_queue_epoch += 1
                if not text:
                    self.state["status"] = "排队语音为空，未执行"
                    self.state["status_kind"] = "info"
                    return
                self.state["status"] = "正在执行排队语音…"
                self.state["status_kind"] = "thinking"
            self._submission_source.voice = True
            self._submission_source.from_voice_queue = True
            try:
                res = self.submit(text)
            finally:
                self._submission_source.voice = False
                self._submission_source.from_voice_queue = False
            if not res.get("ok") and not res.get("cancelled"):
                with self.lock:
                    if not self._closing:
                        self.state["status"] = ("排队语音未能开始："
                                                + str(res.get("error") or "未知原因")[:160])
                        self.state["status_kind"] = "error"
        except Exception as exc:  # noqa: BLE001
            _error_log(f"voice queue drain failed: {type(exc).__name__}")
            with self.lock:
                if not self._closing:
                    self.state["status"] = "排队语音执行失败，请重新说一次"
                    self.state["status_kind"] = "error"
        finally:
            retry = False
            with self.lock:
                self._voice_queue_drain_pending = False
                retry = self._voice_queue is not None and not self._closing
            if retry:
                try:
                    self._schedule_voice_queue_drain()
                except Exception:
                    pass
            try:
                self._schedule_continuous_relisten(self._continuous_epoch)
            except Exception:
                pass

    def voice_queue_cancel(self) -> dict[str, Any]:
        """Drop the single pending follow-up sentence; never stop the task."""
        with self.lock:
            cancelled = self._clear_voice_queue_locked()
            if cancelled:
                self.state["status"] = ("已取消排队语音 · 当前任务继续"
                                        if self.state.get("busy") else "已取消排队语音")
                self.state["status_kind"] = "info"
            return {"ok": True, "cancelled": cancelled, "state": self.get_state()}

    def _schedule_continuous_relisten(self, epoch: int) -> None:
        with self.lock:
            if self._closing or epoch != self._continuous_epoch or not self.state.get("continuous"):
                return
            self._return_to_mini(epoch)
            if self._voice_queue is not None or self._voice_queue_drain_pending:
                return
            if self._continuous_rearm_pending:
                return
            if self.state.get("busy") or self.state.get("voice_recording") or self.state.get("voice_busy"):
                return
            if self.state.get("phase") == "confirm":
                return
            if self.state.get("listening_paused") or self.state.get("voice_review"):
                return
            if self._tts_speaking:
                return
            self._continuous_rearm_pending = True
        threading.Thread(target=self._continuous_rearm_worker, args=(epoch,),
                         name="desktop-web-continuous-rearm", daemon=True).start()

    def _continuous_rearm_worker(self, epoch: int) -> None:
        try:
            time.sleep(0.3)  # let the previous turn's tail audio / system sounds settle
            with self.lock:
                if epoch != self._continuous_epoch or not self.state.get("continuous"):
                    return
                if self._voice_queue is not None or self._voice_queue_drain_pending:
                    return
                if self.state.get("busy") or self.state.get("voice_recording") or self.state.get("voice_busy"):
                    return
                if self.state.get("phase") == "confirm":
                    return
                if self.state.get("listening_paused"):
                    return
                if self._tts_speaking:
                    return
                _idle_limit = self._continuous_idle_limit()
                if _idle_limit > 0 and time.time() - self._continuous_idle_since >= _idle_limit:
                    # r23: idle timeout only pauses listening; mode stays continuous.
                    self.state["listening_paused"] = True
                    self.state["phase"] = "idle"
                    self.state["status"] = "持续对话 · 待机中（长时间没有新指令）· 点麦克风继续（模式仍为持续对话）"
                    self.state["status_kind"] = "info"
                    return
            last_err = ""
            for attempt in range(3):
                if self._tts_speaking:
                    return
                if attempt > 0:
                    with self.lock:
                        if epoch != self._continuous_epoch or not self.state.get("continuous"):
                            return
                        self.state["status"] = "麦克风暂不可用，正在重试…（" + last_err[:80] + "）"
                        self.state["status_kind"] = "thinking"
                    time.sleep(0.35)
                # Recheck after backoff so exiting while the device is being
                # retried cannot unexpectedly reopen the microphone.
                with self.lock:
                    if (epoch != self._continuous_epoch or not self.state.get("continuous")
                            or self._voice_queue is not None or self._voice_queue_drain_pending
                            or self._interacting() or self.state.get("listening_paused")
                            or self.state.get("voice_review") or self._tts_speaking):
                        return
                    r = self.voice_start()
                if r.get("ok"):
                    return
                last_err = str(r.get("error") or "打开麦克风失败")
                with self.lock:
                    if epoch != self._continuous_epoch or not self.state.get("continuous"):
                        return
                    if self.state.get("voice_recording"):
                        return
                    self.state["status"] = "麦克风暂不可用，正在重试…（" + last_err[:80] + "）"
                    self.state["status_kind"] = "thinking"
            with self.lock:
                if epoch == self._continuous_epoch and self.state.get("continuous"):
                    # r23: microphone failure pauses listening but does not
                    # close the user-selected continuous mode.
                    self.state["listening_paused"] = True
                    self.state["phase"] = "idle"
                    self.state["status"] = "麦克风暂不可用，已暂停聆听（持续对话未关闭）· 点麦克风重试：" + last_err[:160]
                    self.state["status_kind"] = "info"
        finally:
            with self.lock:
                self._continuous_rearm_pending = False

    def set_continuous(self, enabled: bool = True) -> dict[str, Any]:
        """Explicit continuous-dialogue toggle; all late workers are epoch guarded."""
        if type(enabled) is not bool:
            return {'ok': False, 'error': '请明确选择是否开启持续对话。'}
        with self.lock:
            if enabled:
                if self.state.get("continuous"):
                    return {"ok": True, "state": self.get_state()}
                if self._interacting() or self.state.get("voice_review"):
                    return {"ok": False, "error": "请先等当前指令/录音结束再开启持续对话"}
                if not bool((self.cfg.get("voice") or {}).get("enabled")):
                    return {"ok": False, "error": "语音输入已关闭（voice.enabled=false）"}
                self._continuous_epoch += 1
                epoch = self._continuous_epoch
                self._continuous_idle_since = time.time()
                self.state["continuous"] = True
                self.state["listening_paused"] = False
                self.state["mode"] = "continuous"
                self.state["status"] = "持续对话已开启 · 正在聆听…（再点一次或说「退出对话」退出）"
                self.state["status_kind"] = "thinking"
            else:
                self._continuous_epoch += 1
                self._resume_mini_epoch = None
                self.state["continuous"] = False
                self.state["listening_paused"] = False
                if self.state.get("mode") == "continuous":
                    self.state["mode"] = "single"
                self.state["status"] = "已退出持续对话"
                self.state["status_kind"] = "info"
        if enabled:
            with self.lock:
                if self._closing or self._continuous_epoch != epoch or not self.state.get('continuous'):
                    return {'ok': False, 'error': '已退出持续对话。'}
                r = self.voice_start()
            if not r.get("ok"):
                with self.lock:
                    if epoch == self._continuous_epoch:
                        # Keep the user's chosen continuous mode; only pause
                        # listening so the mic can be retried by the user.
                        self.state["listening_paused"] = True
                        self.state["phase"] = "idle"
                        self.state["status"] = "持续对话已开启，但麦克风暂不可用 · 点麦克风重试（" + str(r.get("error") or "开启失败")[:140] + "）"
                        self.state["status_kind"] = "info"
                return r
        else:
            # Stop a current recording/plan/action; epoch already prevents relisten.
            try:
                self.stop()
            except Exception:
                pass
            with self.lock:
                self.state["status"] = "已退出持续对话"
                self.state["status_kind"] = "info"
        return {"ok": True, "state": self.get_state()}

    def set_mode(self, mode: str = "single") -> dict[str, Any]:
        """Three explicit modes: single command (default) / continuous / long task."""
        mode = str(mode or "single").strip().lower()
        if mode in ("command", "manual", "normal"):
            mode = "single"
        if mode not in ("single", "continuous", "task"):
            return {"ok": False, "error": "未知模式（可用 single / continuous / task）"}
        with self.lock:
            cur = str(self.state.get("mode") or "single")
            if self.state.get("phase") == "confirm" or self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                return {"ok": False, "error": "请先处理确认或结束麦克风测试"}
            busy = bool(self.state.get("busy") or self.state.get("voice_recording")
                        or self.state.get("voice_busy"))
            if busy and cur != "continuous":
                return {"ok": False, "error": "请先停止当前操作，再切换模式"}
            if mode == "task" and (self.state.get("busy") or self.state.get("voice_busy")):
                return {"ok": False, "error": "请先等当前指令/录音结束再切换到长任务"}
        if mode == "continuous":
            if cur == "continuous":
                return self.set_continuous(False)
            if busy:
                return {"ok": False, "error": "请先等当前指令/录音结束再切换到持续对话"}
            if cur == "task":
                with self.lock:
                    self.state["mode"] = "single"
            return self.set_continuous(True)
        if cur == "continuous":
            self.set_continuous(False)
        with self.lock:
            self.state["mode"] = mode
            self.state["status"] = ("单次指令模式 · 说一次做一次" if mode == "single" else
                                    "长任务模式 · 输入一个目标，先拆解成子步骤再逐步执行")
            self.state["status_kind"] = "info"
        return {"ok": True, "state": self.get_state()}

    def set_route(self, route: str) -> dict[str, Any]:
        route = str(route or "").strip().lower()
        if route not in ("cloud", "local"):
            return {"ok": False, "error": "未知的模型路线"}
        with self.lock:
            if self._settings_locked():
                return {"ok": False, "error": "请先等当前指令结束再切换模型"}
            if route == "cloud" and config_mod.network_mode(self.cfg) == "intranet":
                return {"ok": False, "error": "已开启内网模式：禁止云端模型；请切换到「仅本地」并配置本机/内网模型地址"}
            trial = copy.deepcopy(self.cfg)
            trial.setdefault("model", {})["route"] = route
            trial["local_only"] = (route == "local")
            if route == "cloud":
                try:
                    model_client._cloud_target(trial)
                except Exception as exc:  # noqa: BLE001
                    return {"ok": False, "error": str(exc)[:300]}
            try:
                self._commit_trial(trial)
            except Exception:
                return {"ok": False, "error": "未能保存模型路线，设置保持不变。"}
            self.agent._recent_context = ''
            self.state["status"] = "已切换为云端模型（视觉指令会发送当前截图）" if route == "cloud" else "已切换为本地模型路线"
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "state": self.get_state()}

    def set_network_mode(self, mode: str) -> dict[str, Any]:
        """Switch internet/intranet operating mode. Intranet: no cloud calls, only local/private endpoints."""
        mode = str(mode or "").strip().lower()
        if mode in ("lan", "offline", "内网"):
            mode = "intranet"
        if mode not in ("internet", "intranet"):
            return {"ok": False, "error": "未知的网络模式，原设置保持不变。"}
        with self.lock:
            if self._settings_locked():
                return {"ok": False, "error": "请先等当前指令/录音结束再切换网络模式"}
            trial = copy.deepcopy(self.cfg)
            trial.setdefault("network", {})["mode"] = mode
            if mode == "intranet":
                # In intranet mode only local/private endpoints are allowed; do not leave cloud routes active.
                trial.setdefault("model", {})["route"] = "local"
                trial.setdefault("voice", {})["route"] = "sensevoice"
                trial["local_only"] = True
            try:
                self._commit_trial(trial)
            except Exception:
                return {"ok": False, "error": "未能保存网络模式，设置保持不变。"}
            self.agent._recent_context = ''
            self.state["status"] = (
                "已切换为内网模式：只允许本机/内网地址，云端视觉/语音已停用（语音保持本机高精度 AI 路线）"
                if mode == "intranet" else
                "已切换为互联网模式：可在设置里选择云端或仅本地模型路线与语音识别路线（内网地址需切回内网模式）"
            )
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "state": self.get_state()}

    def _pointer_settings_saved(self) -> dict[str, Any]:
        self._script_review = None
        blocked = (self.cfg.get('safety') or {}).get('block_pointer')
        status = ('已禁止坐标点击、拖动和系统鼠标移动。' if blocked
                  else _POINTER_MODE_STATUS[safety_gate.pointer_mode(self.cfg)])
        self.state.update(phase='idle', status_kind='info', status=status)
        return {'ok':True, 'state':self.get_state()}

    def set_pointer_mode(self, mode: str) -> dict[str, Any]:
        """Only the settings panel can opt in. A command may revert to independent."""
        with self.lock:
            if type(mode) is not str or mode not in _POINTER_MODE_STATUS:
                return {'ok':False, 'error':'未知指针模式，原设置不变。'}
            if self._interacting() or self.state.get('voice_review'):
                return {'ok':False,'error':'请先结束当前录音或操作再切换指针。'}
            trial = copy.deepcopy(self.cfg)
            trial.setdefault('safety',{})['pointer_mode'] = mode
            try:
                save_config(trial,self.config_path)
            except Exception:
                return {'ok':False,'error':'未能保存，原指针模式保持不变。'}
            self.cfg.setdefault('safety',{})['pointer_mode'] = mode
            self.agent.pointer.clear()
            if self._assistant_cursor is not None:
                self._assistant_cursor.hide()
            return self._pointer_settings_saved()

    def set_pointer_blocked(self, blocked: bool) -> dict[str, Any]:
        """Allow users to disable pointer gestures completely, never auto-approve."""
        with self.lock:
            if type(blocked) is not bool or self._closing or self._interacting() or self.state.get('voice_review'):
                return {'ok':False, 'error':'请先停止当前操作，再更改鼠标保护。'}
            trial = copy.deepcopy(self.cfg)
            trial.setdefault('safety', {})['block_pointer'] = blocked
            try:
                save_config(trial, self.config_path)
            except Exception:
                return {'ok':False, 'error':'鼠标保护未能保存，原有设置不变。'}
            self.cfg.setdefault('safety', {})['block_pointer'] = blocked
            return self._pointer_settings_saved()

    def set_permanent_grant(self, enabled: bool = False, categories: list[str] | None = None) -> dict[str, Any]:
        """Persist explicit permanent grants. Disk write succeeds before memory changes."""
        if type(enabled) is not bool:
            return {'ok': False, 'error': '请明确选择是否开启永久授权。'}
        with self.lock:
            if ((self.state.get("busy") or self.state.get("voice_recording")
                 or self.state.get("voice_busy")) and self.state.get("phase") != "confirm"):
                return {"ok": False, "error": "请先等当前指令/录音结束再修改永久授权"}
            old = safety_gate.permanent_grant_state(self.cfg)
            if categories is None:
                cats = list(old["categories"])
            else:
                if not isinstance(categories, (list, tuple, set)):
                    return {"ok": False, "error": "categories 必须是列表"}
                cats = []
                for c in categories:
                    cc = str(c or "")
                    if cc and cc not in cats:
                        if cc in safety_gate.GRANT_EXCLUDED_BY_DEFAULT:
                            if enabled:
                                return {'ok': False, 'error': '支付和凭据操作需要逐次核对。'}
                            continue  # allow revoking old profiles even with legacy checkboxes
                        if cc not in safety_gate.GRANTABLE_CATEGORIES:
                            return {"ok": False, "error": f"未知的授权类别：{cc!r}"}
                        cats.append(cc)
                cats.sort()
            new_on = bool(enabled)
            trial = copy.deepcopy(self.cfg)
            ts = trial.setdefault("safety", {})
            ts["permanent_grant_enabled"] = new_on
            ts["permanent_grant_categories"] = list(cats)
            try:
                save_config(trial, self.config_path)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"永久授权保存失败：{exc}"}
            # Only after a successful write mutate the live config.
            safety = self.cfg.setdefault("safety", {})
            safety["permanent_grant_enabled"] = new_on
            safety["permanent_grant_categories"] = list(cats)
            self._script_review = None
            self.state["status"] = ("永久授权已开启：命中的高风险类别不再弹确认（可随时撤销）"
                                    if new_on and cats else
                                    ("永久授权已关闭" if not new_on else "永久授权总开关已开，但未勾选任何类别"))
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "state": self.get_state()}

    def set_voice_preferences(self, review_before_send: bool, silence_ms: int,
                              adaptive: bool | None = None,
                              queue_while_busy: bool | None = None) -> dict[str, Any]:
        """Opt-in transcript review, pause, natural endpoint and experimental follow-up."""
        if (not isinstance(review_before_send, bool) or type(silence_ms) is not int
                or not 450 <= silence_ms <= 3000):
            return {"ok": False, "error": "说完后的等待时间应在 0.45 到 3 秒之间"}
        if adaptive is not None and type(adaptive) is not bool:
            return {"ok": False, "error": "自然端点开关无效"}
        if queue_while_busy is not None and type(queue_while_busy) is not bool:
            return {"ok": False, "error": "任务中语音排队开关无效"}
        with self.lock:
            if self._interacting():
                return {"ok": False, "error": "请先结束录音、麦克风测试或当前操作"}
            trial = copy.deepcopy(self.cfg)
            trial.setdefault("voice", {}).update(review_before_send=review_before_send, silence_ms=silence_ms)
            if adaptive is not None:
                trial["voice"]["endpoint_adaptive"] = adaptive
            if queue_while_busy is not None:
                trial["voice"]["queue_while_busy"] = queue_while_busy
            try:
                save_config(trial, self.config_path)
            except Exception as exc:
                return {"ok": False, "error": f"未保存语音偏好：{exc}"[:200]}
            self.cfg.setdefault("voice", {}).update(review_before_send=review_before_send, silence_ms=silence_ms)
            if adaptive is not None:
                self.cfg["voice"]["endpoint_adaptive"] = adaptive
            if queue_while_busy is not None:
                self.cfg["voice"]["queue_while_busy"] = queue_while_busy
            if self._voice_queue is not None and (review_before_send or queue_while_busy is False):
                self._clear_voice_queue_locked()
                self.state["status"] = "已取消排队语音 · 语音偏好已更新"
                self.state["status_kind"] = "info"
            return {"ok": True, "state": self.get_state()}

    def set_ui_theme(self, theme: Any = "dark") -> dict[str, Any]:
        """Persist the UI theme (dark|light) in the local config, never browser storage."""
        value = str(theme or "").strip().lower()
        if value not in ("dark", "light"):
            return {"ok": False, "error": "主题只支持深色或浅色"}
        with self.lock:
            trial = copy.deepcopy(self.cfg)
            trial.setdefault("ui", {})["theme"] = value
            try:
                save_config(trial, self.config_path)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"主题未保存：{exc}"[:200]}
            self.cfg.setdefault("ui", {})["theme"] = value
            return {"ok": True, "state": self.get_state()}

    def set_subtitle_size(self, size: Any = 14) -> dict[str, Any]:
        """Set the answer/subtitle font size (12–24 px) from settings or voice."""
        if type(size) is not int or not 12 <= size <= 24:
            return {"ok": False, "error": "字幕字号应在 12 到 24 之间"}
        with self.lock:
            if self._interacting() or self.state.get("voice_review"):
                return {"ok": False, "error": "请先结束当前操作再调整字幕字号"}
            old = self._reader.font_size

            def save_font(new):
                trial = copy.deepcopy(self.cfg)
                trial.setdefault("ui", {})["answer_font_size"] = new
                save_config(trial, self.config_path)
                self.cfg.setdefault("ui", {})["answer_font_size"] = new

            try:
                message = self._reader.apply("size", size, save_font)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            except Exception:
                self._reader.font_size = old
                return {"ok": False, "error": "未能保存字幕字号，已保留原设置。"}
            if self._reader.text:
                self._reader_feedback(message, redraw=True)
            else:
                self.state.update(status=message, status_kind="info")
            return {"ok": True, "state": self.get_state(), "message": message}

    def set_voice_route(self, route: str) -> dict[str, Any]:
        """Switch microphone speech recognition: offline SAPI / cloud / loopback local."""
        route = config_mod.VOICE_ROUTE_ALIASES.get(str(route or "").strip().lower(), "")
        if route not in ("sensevoice", "sapi", "cloud", "local"):
            return {"ok": False, "error": "未知的语音识别路线（可用：sensevoice / sapi / cloud / local）"}
        with self.lock:
            if self._settings_locked():
                return {"ok": False, "error": "请先等当前指令/录音/识别结束再切换语音识别路线"}
            if route == "cloud" and config_mod.network_mode(self.cfg) == "intranet":
                return {"ok": False, "error": "已开启内网模式：禁止云端语音识别，请选择本机高精度 AI（SenseVoice）、本机离线 SAPI 或本地兼容 ASR"}
            trial = copy.deepcopy(self.cfg)
            trial.setdefault("voice", {})["route"] = route
            trial["voice_route_version"] = 3
            try:
                self._commit_trial(trial)
            except Exception:
                return {"ok": False, "error": "未能保存语音路线，设置保持不变。"}
            label = {
                "sensevoice": "本机高精度 AI（SenseVoiceSmall · 离线 · 免 Key/免配额）",
                "sapi": "Windows SAPI 离线兜底识别（兼容模式）",
                "cloud": "云端 DashScope / 兼容网关（录音会上传本次 WAV）",
                "local": "本地 OpenAI 兼容 ASR（仅 loopback/内网，需要本机服务）",
            }[route]
            self.state["status"] = "语音识别已切换为：" + label
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "route": route, "state": self.get_state()}

    def set_voice_smart_correction(self, enabled: bool = True) -> dict[str, Any]:
        """Toggle cloud text-model correction of transcripts (never uploads audio)."""
        if type(enabled) is not bool:
            return {'ok': False, 'error': '请明确选择是否开启智能纠错。'}
        with self.lock:
            if self._settings_locked():
                return {"ok": False, "error": "请先等当前指令/录音/识别结束再切换智能纠错"}
            voice = self.cfg.setdefault("voice", {})
            old = bool(voice.get("llm_correction", True))
            old_alias = voice.get("smart_correction")
            voice["llm_correction"] = enabled
            voice["smart_correction"] = enabled
            try:
                save_config(self.cfg, self.config_path)
                self.config_path = self.cfg.get("config_path") or self.config_path
            except Exception as exc:  # noqa: BLE001
                voice["llm_correction"] = old
                if old_alias is None:
                    voice.pop("smart_correction", None)
                else:
                    voice["smart_correction"] = old_alias
                return {"ok": False, "error": f"智能纠错设置保存失败：{exc}"[:300]}
            self.state["status"] = (
                "云端智能纠错已开启：只把识别文字与常用词发送给已配置的云端文本模型（不传录音）；失败时保留原文"
                if enabled else
                "云端智能纠错已关闭：只使用原始语音转写文字"
            )
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "state": self.get_state()}

    def set_voice_hotwords(self, hotwords: Any = "") -> dict[str, Any]:
        """Save user vocabulary used to bias cloud transcript correction."""
        with self.lock:
            if self.state.get("busy") or self.state.get("voice_recording") or self.state.get("voice_busy"):
                return {"ok": False, "error": "请先等当前指令/录音/识别结束再修改常用词"}
            if isinstance(hotwords, str) and len(hotwords) > 2000:
                return {"ok": False, "error": "常用词太长了（最多 2000 个字符）"}
            terms = model_client._clean_hotwords(hotwords)
            voice = self.cfg.setdefault("voice", {})
            old = list(voice.get("hotwords") or [])
            voice["hotwords"] = terms
            try:
                save_config(self.cfg, self.config_path)
                self.config_path = self.cfg.get("config_path") or self.config_path
            except Exception as exc:  # noqa: BLE001
                voice["hotwords"] = old
                return {"ok": False, "error": f"常用词保存失败：{exc}"[:300]}
            self.state["status"] = f"已保存 {len(terms)} 个常用词；云端智能纠错会优先采用这些写法"
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "hotwords": terms, "state": self.get_state()}

    def set_voice_cloud_config(self, config: Any = None, **kwargs: Any) -> dict[str, Any]:
        """Save independent cloud-ASR settings (key never echoed or logged)."""
        with self.lock:
            if self._settings_locked():
                return {"ok": False, "error": "请先等当前指令/录音/识别结束再修改云端语音识别设置"}
            data: dict[str, Any] = {}
            if isinstance(config, dict):
                data.update(config)
            data.update(kwargs)
            vcfg = self.cfg.setdefault("voice", {})
            # Validate a copy: a rejected timeout must not silently redirect
            # later audio or credentials to a partially updated endpoint.
            cloud = dict(vcfg.get("cloud") or {})
            try:
                if "base_url" in data:
                    base = str(data.get("base_url") or "").strip().rstrip("/")
                    if base:
                        base = config_mod.secure_cloud_url(base)
                        if len(base) > 500:
                            return {"ok": False, "error": "云端 ASR base_url 过长"}
                    if base!=cloud.get('base_url','') or cloud.get('endpoint'):
                        cloud['api_key']=''
                    cloud["base_url"] = base
                    cloud["endpoint"] = ""
                if data.get('clear_key') is True:
                    cloud['api_key']=''
                elif data.get('api_key'):
                    cloud['api_key']=config_mod.validate_key(str(data['api_key']).strip())
                if "model" in data:
                    cloud["model"] = str(data.get("model") or "").strip()[:120] or "qwen-audio-3.0-asr-flash"
                if "timeout_sec" in data:
                    try:
                        t = float(data.get("timeout_sec"))
                    except Exception:
                        return {"ok": False, "error": "超时时间必须是数字（秒）"}
                    if not 3 <= t <= 120:
                        return {"ok": False, "error": "超时时间需在 3–120 秒之间"}
                    cloud["timeout_sec"] = t
                if "language" in data:
                    cloud["language"] = str(data.get("language") or "").strip()[:20]
                if "prompt" in data:
                    cloud["prompt"] = str(data.get("prompt") or "").strip()[:500]
                trial = copy.deepcopy(self.cfg)
                trial["voice"]["cloud"] = cloud
                save_config(trial, self.config_path)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"云端 ASR 设置保存失败：{exc}"[:300]}
            vcfg["cloud"] = cloud
            self.state["status"] = "已保存语音识别设置，密钥由当前 Windows 账户保护。"
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "state": self.get_state()}

    def set_voice_corrections(self, corrections: Any = "") -> dict[str, Any]:
        """Save the explicit user 'heard=correct' ASR table (default stays empty)."""
        with self.lock:
            if self.state.get("busy") or self.state.get("voice_recording") or self.state.get("voice_busy"):
                return {"ok": False, "error": "请先等当前指令/录音/识别结束再修改纠错对照表"}
            if isinstance(corrections, str):
                raw: Any = [ln for ln in corrections.splitlines() if ln.strip()]
            else:
                raw = corrections
            pairs = voice_guard._correction_pairs(raw)
            if len(pairs) > 200:
                return {"ok": False, "error": "纠错对照最多 200 条"}
            table = {k: v for k, v in pairs}
            vcfg = self.cfg.setdefault("voice", {})
            old = vcfg.get("asr_corrections")
            vcfg["asr_corrections"] = table
            try:
                save_config(self.cfg, self.config_path)
                self.config_path = self.cfg.get("config_path") or self.config_path
            except Exception as exc:  # noqa: BLE001
                vcfg["asr_corrections"] = old
                return {"ok": False, "error": f"纠错对照表保存失败：{exc}"[:300]}
            self.state["status"] = f"已保存 {len(table)} 条纠错对照；留空表示不修改任何词"
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "asr_corrections": table, "state": self.get_state()}

    def set_voice_input_device(self, device: Any = "") -> dict[str, Any]:
        with self.lock:
            if self.state.get("busy") or self.state.get("voice_recording") or self.state.get("voice_busy") \
                    or self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                return {"ok": False, "error": "请先等当前录音/识别结束再切换麦克风"}
            dev = str(device if device is not None else "").strip()[:200]
            vcfg = self.cfg.setdefault("voice", {})
            old = vcfg.get("input_device")
            vcfg["input_device"] = dev
            try:
                save_config(self.cfg, self.config_path)
                self.config_path = self.cfg.get("config_path") or self.config_path
            except Exception as exc:  # noqa: BLE001
                vcfg["input_device"] = old
                return {"ok": False, "error": f"麦克风设置保存失败：{exc}"[:300]}
            self.state["status"] = "已保存麦克风选择（下次录音使用）" if dev else "已设为自动选择麦克风（优先 WASAPI 原生采样率）"
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
        return {"ok": True, "state": self.get_state()}

    def list_voice_input_devices(self) -> dict[str, Any]:
        try:
            import sounddevice as sd
            devs = list(sd.query_devices())
            hosts = list(sd.query_hostapis())
            out = []
            for i, d in enumerate(devs):
                try:
                    if int(d.get("max_input_channels") or 0) <= 0:
                        continue
                    h = ""
                    try:
                        h = str((hosts[int(d.get("hostapi", 0))] or {}).get("name") or "")
                    except Exception:
                        pass
                    out.append({"index": i, "name": str(d.get("name") or ""),
                                "rate": int(round(float(d.get("default_samplerate") or 0))),
                                "hostapi": h, "is_wasapi": "wasapi" in h.lower()})
                except Exception:
                    continue
            current = str((self.cfg.get("voice") or {}).get("input_device") or "")
            return {"ok": True, "devices": out, "selected": current}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"无法读取麦克风列表：{type(exc).__name__}: {str(exc)[:160]}", "devices": []}

    def list_voice_models(self) -> dict[str, Any]:
        """Fetch only the user's explicitly selected voice profile."""
        with self.lock:
            if self._settings_locked():
                return {"ok": False, "error": "请先等当前指令/录音结束再读取模型列表"}
            cfg=copy.deepcopy(self.cfg)
            self._checking_model=True
        try:
            _,_,_,_,_,protocol = model_client._voice_cloud_target(cfg)
            catalogue=model_settings.voice_model_catalogue(cfg)
            models=catalogue["models"]
            if not models:
                return {"ok":False,"models":[],"count":0,"current":"","protocol":protocol,
                        "source":catalogue.get("source","service"),
                        "error":catalogue.get("notice") or "没有可用语音识别模型，请手动填写 ASR 模型 ID。"}
            return {"ok":True,"models":models,"count":len(models),
                    "current":catalogue.get("current") or "","protocol":protocol,
                    "source":catalogue.get("source","service"),"notice":catalogue.get("notice") or ""}
        except Exception:
            return {"ok":False,"error":"无法读取语音模型列表，请核对语音服务地址和密钥，或手动填写模型 ID。"}
        finally:
            with self.lock:
                self._checking_model=False

    def set_voice_tts(self, enabled: Any = False) -> dict[str, Any]:
        if type(enabled) is not bool:
            return {'ok': False, 'error': '请明确选择是否开启语音播报。'}
        with self.lock:
            v = self.cfg.setdefault("voice", {})
            old = v.get("tts_enabled")
            v["tts_enabled"] = bool(enabled)
            try:
                save_config(self.cfg, self.config_path)
            except Exception as exc:  # noqa: BLE001
                v["tts_enabled"] = old
                return {"ok": False, "error": f"保存 TTS 开关失败：{exc}"[:200]}
            if not enabled:
                self._interrupt_speech()
            return {"ok": True, "state": self.get_state()}

    def set_bubble_position(self, position: str = "above") -> dict[str, Any]:
        pos = str(position or '').strip().lower()
        if pos not in ('above', 'bottom', 'off'):
            return {'ok': False, 'error': '不支持的字幕位置'}
        with self.lock:
            v = self.cfg.setdefault("voice", {})
            old = v.get('bubble_position', 'above')
            v["bubble_position"] = pos
            try:
                save_config(self.cfg, self.config_path)
            except Exception as exc:  # noqa: BLE001
                v['bubble_position'] = old
                return {"ok": False, "error": f"字幕位置保存失败：{exc}"[:200]}
            self._clear_caption()
            return {"ok": True, "state": self.get_state()}

    # ---- "test microphone & recognition" (recognise only, never execute) -----
    def voice_test_start(self) -> dict[str, Any]:
        with self.lock:
            if self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                return {"ok": False, "error": "麦克风测试正在进行中"}
            if self._interacting() or self.state.get("voice_review"):
                return {"ok": False, "error": "正在执行指令/识别语音，请稍后再测试麦克风"}
            if self._tts_speaking:
                return self._voice_tts_barge_in(test=True)
            voice = self.cfg.get("voice") or {}
            if not voice.get('enabled'):
                return {'ok': False, 'error': '语音输入已关闭。'}
            root = Path(self.cfg.get("data_dir") or self.agent.paths.get("root") or ".")
            wav_path = root / "voice" / ("mic-test-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".wav")
            try:
                from sensevoice_asr import resolve_vad_model_path
                vad_path = str(resolve_vad_model_path(self.cfg))
            except Exception:
                vad_path = ""
            try:
                rec = MicRecorder(16000, float(voice.get("max_record_seconds") or 20),
                                  auto_stop=True, silence_ms=int(voice.get("silence_ms") or 500),
                                  min_speech_ms=int(voice.get("min_speech_ms") or 250),
                                  no_speech_timeout_s=float(voice.get("no_speech_timeout_s") or 10.0),
                                  vad_model_path=vad_path, input_device=voice.get("input_device") or "",
                                  endpoint_adaptive=bool(voice.get("endpoint_adaptive", True)))
                rec.start(wav_path)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"无法开始麦克风测试：{str(exc)[:260]}"}
            self._remove_voice_file(self._test_last_wav)
            self._test_last_wav = ""
            self._test_generation += 1
            self._test_recorder = rec
            self._test_path = wav_path
            self._test_stopping = False
            self._test_started = time.time()
            self.state.update({"voice_test_active": True, "voice_test_busy": False,
                               "voice_test_result": None, "phase": "recording",
                               "status": "正在测试麦克风…说完停顿自动识别（只识别，不执行指令）",
                               "status_kind": "thinking"})
        threading.Thread(target=self._voice_test_auto_watch, args=(rec,),
                         name="desktop-web-voice-test-auto", daemon=True).start()
        return {"ok": True, "state": self.get_state()}

    def _voice_test_auto_watch(self, rec) -> None:
        while not rec.auto_evt.wait(0.2):
            with self.lock:
                if self._test_recorder is not rec:
                    return
            d = getattr(rec, "_done_evt", None)
            if d is not None and d.is_set():
                break
        with self.lock:
            current = self._test_recorder is rec and bool(self.state.get("voice_test_active"))
        if current:
            self._finish_mic_test(rec)

    def voice_test_stop(self) -> dict[str, Any]:
        return self._finish_mic_test()

    def _finish_mic_test(self, expected=None) -> dict[str, Any]:
        with self.lock:
            rec = self._test_recorder
            generation = self._test_generation
            if expected is not None and rec is not expected:
                return {"ok": True, "ignored": True}
            active = bool(self.state.get("voice_test_active"))
            if self._test_stopping:
                return {"ok": True, "ignored": True}
            if not active or rec is None:
                return {"ok": False, "error": "当前没有进行麦克风测试录音"}
            self._test_stopping = True
        try:
            info = rec.stop()
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                if generation != self._test_generation:
                    return {"ok": True, "cancelled": True}
                self._test_stopping = False
                self._test_recorder = None
                self.state.update({"voice_test_active": False, "voice_test_busy": False,
                                   "voice_test_result": {"ok": False, "error": str(exc)[:300], "duration_sec": 0},
                                   "phase": "error", "status": "麦克风测试未识别：" + str(exc)[:160],
                                   "status_kind": "error"})
            return {"ok": False, "error": str(exc)[:300], "state": self.get_state()}
        with self.lock:
            if generation != self._test_generation:
                self._remove_voice_file(info.get("path"))
                return {"ok": True, "cancelled": True}
            self._test_recorder = None
            self._test_stopping = False
            self.state.update({"voice_test_active": False, "voice_test_busy": True,
                               "phase": "thinking", "status": "正在识别测试录音（只识别，不执行）…",
                               "status_kind": "thinking"})
        threading.Thread(target=self._voice_test_worker,
                          args=(str(info.get("path") or ""), float(info.get("duration_sec") or 0), info, generation),
                         name="desktop-web-voice-test", daemon=True).start()
        return {"ok": True, "state": self.get_state()}

    def voice_test_cancel(self) -> dict[str, Any]:
        with self.lock:
            if not (self.state.get("voice_test_active") or self.state.get("voice_test_busy")):
                return {"ok": True, "ignored": True}
            self._test_generation += 1
            self._test_stopping = False
            rec = self._test_recorder
            self._test_recorder = None
            self._remove_voice_file(self._test_last_wav)
            self._test_last_wav = ""
            self.state.update({"voice_test_active": False, "voice_test_busy": False,
                               "voice_test_result": None, "phase": "idle",
                               "status": "已取消麦克风测试（未执行任何指令）", "status_kind": "info"})
        try:
            if rec is not None:
                rec.cancel()
        except Exception:
            pass
        return {"ok": True, "state": self.get_state()}

    def voice_test_retry(self) -> dict[str, Any]:
        with self.lock:
            wav = str(getattr(self, "_test_last_wav", "") or "")
            if self._interacting() or self.state.get("voice_review"):
                return {"ok": False, "error": "正在测试/识别中，请稍候"}
            if not wav or not Path(wav).is_file():
                return {"ok": False, "error": "没有可重试的测试录音，请重新测试一次"}
            if self._test_retry_target != self._voice_target():
                return {'ok': False, 'error': '识别服务已更换，不能转发之前的测试录音。请重新测试。'}
            self._test_generation += 1
            generation = self._test_generation
            self.state.update({"voice_test_busy": True, "voice_test_result": None,
                               "phase": "thinking", "status": "正在用同一录音重新识别（只识别，不执行）…",
                               "status_kind": "thinking"})
        threading.Thread(target=self._voice_test_worker, args=(wav, self._test_last_duration, {}, generation),
                         name="desktop-web-test-retry", daemon=True).start()
        return {"ok": True, "state": self.get_state()}

    def _voice_test_worker(self, wav_path: str, duration_sec: float, info: Any = None,
                           generation: int | None = None) -> None:
        with self.lock:
            if generation is None:
                generation = self._test_generation
            if generation != self._test_generation or self._closing:
                self._remove_voice_file(wav_path)
                return
            self._test_last_wav = wav_path
            self._test_retry_target = self._voice_target()
            self._test_last_duration = duration_sec
            cfg = copy.deepcopy(self.cfg)
            cfg['_asr_cancelled'] = lambda: generation != self._test_generation or self._closing
        try:
            if not wav_path or not Path(wav_path).is_file():
                raise model_client.VoiceUnavailable("测试录音文件不存在，请重新测试")
            tr = model_client.transcribe_wav(cfg, wav_path)
            text = str(tr.get("text") or "").strip()
            try:
                pp = voice_guard.apply_asr_postprocess(text, cfg.get("voice") or {})
                text = str(pp.get("text") or text).strip()
            except Exception:
                pass
            result = {"ok": True, "text": text, "engine": str(tr.get("route") or tr.get("engine") or ""),
                      "model": str(tr.get("model") or ""), "elapsed_ms": int(tr.get("elapsed_ms") or 0),
                      "duration_sec": round(float(duration_sec or 0.0), 2),
                      "audio": {k: v for k, v in (info or {}).items() if k in
                                ("duration_sec", "input_device", "input_hostapi", "input_rate", "resample_method")},
                       "note": "只识别，没有执行任何指令"}
            try:
                decode_ms = int(round(float(tr.get("decode_ms"))))
            except (TypeError, ValueError):
                decode_ms = None
            if decode_ms is not None and 0 <= decode_ms <= 86_400_000:
                result["decode_ms"] = decode_ms
            ep = info.get("endpoint") if isinstance(info, dict) else None
            if isinstance(ep, dict):
                diag = {}
                if ep.get("stop_reason") in ("endpoint", "max", "manual"):
                    diag["stop_reason"] = ep["stop_reason"]
                if ep.get("detection_path") in ("silero", "fallback"):
                    diag["detection_path"] = ep["detection_path"]
                threshold_ok = False
                for key, minimum in (("threshold_ms", 1), ("tail_silence_ms", 0)):
                    value = ep.get(key)
                    if (isinstance(value, (int, float)) and not isinstance(value, bool)
                            and math.isfinite(value)):
                        ivalue = int(round(value))
                        if minimum <= ivalue <= 86_400_000:
                            diag[key] = ivalue
                            if key == "threshold_ms":
                                threshold_ok = True
                if threshold_ok and isinstance(ep.get("adaptive"), bool):
                    diag["adaptive"] = ep["adaptive"]
                if diag:
                    result["endpoint"] = diag
            with self.lock:
                if generation != self._test_generation or self._closing:
                    self._remove_voice_file(wav_path)
                    return
                self.state.update({"voice_test_busy": False, "voice_test_active": False,
                                   "voice_test_result": result, "phase": "done",
                                   "status": "麦克风测试完成：只识别，没有执行任何指令", "status_kind": "ok"})
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                if generation != self._test_generation or self._closing:
                    self._remove_voice_file(wav_path)
                    return
                self.state.update({"voice_test_busy": False, "voice_test_active": False,
                                   "voice_test_result": {"ok": False, "error": str(exc)[:300],
                                                         "duration_sec": round(float(duration_sec or 0.0), 2),
                                                         "note": "只识别，没有执行任何指令"},
                                   "phase": "error", "status": "麦克风测试识别失败：" + str(exc)[:160],
                                   "status_kind": "error"})

    # ------------------------------------------------------------------ voice input
    def voice_start(self) -> dict[str, Any]:
        """Start microphone recording (16 kHz mono WAV with automatic silence endpoint)."""
        with self.lock:
            if self._closing or self._picking_wav or self.state.get("phase") == "confirm":
                return {"ok": False, "error": "请先处理待确认的操作"}
            if self.state.get("voice_review"):
                return {"ok": False, "error": "上次识别的文字还没发送，请先修改、发送或丢弃"}
            if self.state.get("voice_recording"):
                return {"ok": True}
            if self._voice_queue is not None or self._voice_queue_drain_pending:
                return {"ok": False, "error": "已有一句语音在排队；请先取消排队或等它执行"}
            voice = self.cfg.get("voice") or {}
            followup = False
            if self.state.get("busy"):
                if not self._voice_followup_feature_enabled():
                    return {"ok": False, "error": "上一条指令还在执行，请稍候或先停止"}
                if self.state.get("voice_busy"):
                    return {"ok": False, "error": "正在识别上一段语音…"}
                reason = self._voice_followup_block_reason_locked()
                if reason:
                    return {"ok": False, "error": reason}
                followup = True
            else:
                if self.state.get("voice_busy"):
                    return {"ok": False, "error": "正在识别上一段语音…"}
                if self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                    return {"ok": False, "error": "正在测试麦克风，请先结束测试"}
                if not bool(voice.get("enabled")):
                    return {"ok": False, "error": "语音输入已关闭（voice.enabled=false）"}
                if self._tts_speaking:
                    return self._voice_tts_barge_in(test=False)
            self._restore_edge_hidden()
            if not followup:
                try:
                    self.agent.stop.reset()  # clear a stale stop flag from the previous turn
                except Exception:
                    pass
            root = Path(self.cfg.get("data_dir") or self.agent.paths.get("root") or ".")
            wav_path = root / "voice" / ("voice-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8] + ".wav")
            auto_stop = bool(voice.get("auto_stop", True))
            silence_ms = int(voice.get("silence_ms") or 500)
            try:
                from sensevoice_asr import resolve_vad_model_path
                vad_path = str(resolve_vad_model_path(self.cfg))
            except Exception:
                vad_path = ""
            recorder = MicRecorder(
                16000, float(voice.get("max_record_seconds") or 20),
                auto_stop=auto_stop, silence_ms=silence_ms,
                   min_speech_ms=int(voice.get("min_speech_ms") or 250),
                   no_speech_timeout_s=float(voice.get("no_speech_timeout_s") or 10.0),
                   vad_model_path=vad_path,
                   input_device=voice.get("input_device") or "",
                   endpoint_adaptive=bool(voice.get("endpoint_adaptive", True)),
               )
            try:
                recorder.start(wav_path)
            except Exception as exc:  # noqa: BLE001
                _error_log(f"voice_start failed: {exc}")
                if followup:
                    self.state.update(status_kind="info",
                                      status=f"未能打开麦克风录制下一句（当前任务继续）：{str(exc)[:140]}")
                else:
                    self.state.update(phase="error", status_kind="error", result=None,
                                      status=f"麦克风未启动：{str(exc)[:160]}。请在设置里选择或测试麦克风。")
                return {"ok": False, "error": str(exc)[:300]}
            self._voice_generation += 1
            self._recorder = recorder
            self._voice_stopping = False
            self._voice_path = wav_path
            self._voice_started = time.time()
            self._voice_followup_mode = followup
            self._voice_followup_task_id = int(self._active_task_id or 0) if followup else 0
            if followup:
                self.state.update({
                    "voice_recording": True, "voice_busy": False,
                    "voice_followup_recording": True, "voice_followup_busy": False,
                    "listening_paused": False,
                    "status": ("任务执行中 · 正在听下一句（说完加入队列，不打断当前任务；也可点麦克风立即结束）"
                               if auto_stop else
                               ("任务执行中 · 正在录下一句（再次点击麦克风结束，不打断当前任务；最长 %d 秒）"
                                % int(float(voice.get("max_record_seconds") or 20)))),
                    "status_kind": "thinking", "notice": None,
                })
            else:
                self.state.update({
                    "voice_recording": True, "voice_busy": False,
                    "voice_followup_recording": False, "voice_followup_busy": False,
                    "listening_paused": False,
                    "phase": "recording",
                    "status": ("正在听…说完停顿约 %.1f 秒会自动识别（也可点击麦克风立即结束）" % (silence_ms / 1000.0))
                    if auto_stop else
                    ("正在录音…再次点击麦克风结束（最长 %d 秒）" % int(float(voice.get("max_record_seconds") or 20))),
                    "status_kind": "thinking", "notice": None,
                })
            threading.Thread(target=self._voice_auto_watch, args=(recorder,),
                             name="desktop-web-voice-auto", daemon=True).start()
            _error_log(f"voice_start ok auto_stop={auto_stop} silence_ms={silence_ms} vad={'set' if vad_path else 'fallback'}")
        return {"ok": True, "state": self.get_state()}

    def _voice_auto_watch(self, recorder: MicRecorder) -> None:
        """Wait for the recorder's silence endpoint, then run the normal stop/transcribe path."""
        while not recorder.auto_evt.wait(0.04):
            with self.lock:
                if self._recorder is not recorder or not self.state.get("voice_recording"):
                    return
                if self.agent.stop.check():
                    if self._recorder is recorder:
                        self.voice_cancel()
                    return
            # Double insurance: if the recorder worker already ended (timeout /
            # error / early manual stop), never spin forever without an event.
            done_evt = getattr(recorder, "_done_evt", None)
            if done_evt is not None and done_evt.is_set():
                break
        with self.lock:
            current = self._recorder is recorder and bool(self.state.get("voice_recording"))
        if not current:
            return
        try:
            self._finish_recording(expected=recorder)
        except Exception as exc:  # noqa: BLE001
            _error_log(f"voice auto-stop failed: {type(exc).__name__}: {exc}")

    def voice_stop(self) -> dict[str, Any]:
        """Stop recording, transcribe asynchronously, then submit the transcript as an instruction."""
        return self._finish_recording()

    def _finish_recording(self, expected=None) -> dict[str, Any]:
        with self.lock:
            recorder = self._recorder
            generation = self._voice_generation
            if expected is not None and recorder is not expected:
                return {"ok": True, "ignored": True}
            recording = bool(self.state.get("voice_recording"))
            if self._voice_stopping:
                return {"ok": True, "ignored": True}
            if not recording or recorder is None:
                return {"ok": False, "error": "当前没有在录音"}
            # Atomically claim the stop BEFORE releasing the lock / waiting for
            # recorder.stop().  Otherwise a double-click or auto-watch + click
            # race both enter with recording=True and transcribe/submit twice.
            followup = bool(self._voice_followup_mode)
            self._voice_stopping = True
            self.state["voice_recording"] = False
            self.state["voice_busy"] = True
            if followup:
                self.state["voice_followup_recording"] = False
                self.state["voice_followup_busy"] = True
                if self.state.get("busy"):
                    self.state["status"] = "正在结束下一句录音…"
                    self.state["status_kind"] = "thinking"
            else:
                self.state["phase"] = "thinking"
                self.state["status"] = "正在结束录音…"
                self.state["status_kind"] = "thinking"
        try:
            info = recorder.stop()
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:300]
            quiet_cancel = any(k in msg for k in ("没有听到说话声", "说话太短", "录音太短"))
            _error_log(f"voice_stop error quiet={quiet_cancel}: {msg[:180]}")
            with self.lock:
                if generation != self._voice_generation or recorder is not self._recorder:
                    return {"ok": True, "cancelled": True}
                self._voice_stopping = False
                self._recorder = None
                self.state["voice_recording"] = False
                self.state["voice_busy"] = False
                owner, _outcome = (self._voice_followup_owner_locked()
                                   if followup else ("", None))
                followup_busy = bool(followup and owner == "current" and self.state.get("busy"))
                followup_late = bool(followup and not followup_busy)
                self._clear_voice_followup_locked()
                _cont = bool(self.state.get("continuous"))
                _epoch = self._continuous_epoch
                _handled_followup = bool(followup_busy or followup_late)
                if followup_busy:
                    # The running task keeps its phase, result and progress.
                    self.state["status"] = (
                        "没听到声音，未加入排队；当前任务继续" if quiet_cancel else
                        "录下一句时遇到问题，未加入排队（当前任务继续）：" + msg[:140])
                    self.state["status_kind"] = "info"
                elif followup_late:
                    self._append_voice_followup_note_locked(
                        "没听到声音，下一句未执行；请重新说一次" if quiet_cancel else
                        "录下一句时遇到问题，下一句未执行；请重新说一次：" + msg[:120])
                    if _cont:
                        self._continuous_idle_since = time.time()
                elif quiet_cancel:
                    self.state["phase"] = "idle"
                    self.state["status"] = "没听到声音，已自动取消本次录音（没有发送指令）"
                    self.state["status_kind"] = "info"
                    self.state["result"] = None
                elif _cont:
                    # r23: a transient recorder error must not silently drop
                    # out of continuous dialogue. Stay in mode and re-listen.
                    self.state["phase"] = "idle"
                    self.state["status"] = "录音遇到问题，已继续聆听并重试…（" + msg[:140] + "）"
                    self.state["status_kind"] = "info"
                    self.state["result"] = None
                    self._continuous_idle_since = time.time()
                else:
                    self.state["phase"] = "error"
                    self.state["status"] = msg
                    self.state["status_kind"] = "error"
            if _handled_followup:
                if followup_late and _cont:
                    self._schedule_continuous_relisten(_epoch)
                return ({"ok": True, "cancelled": True, "info": msg, "state": self.get_state()}
                        if quiet_cancel else
                        {"ok": False, "error": msg, "recoverable": False, "state": self.get_state()})
            if quiet_cancel:
                with self.lock:
                    if _cont:
                        self.state["status"] = "没听到声音，继续聆听中…（说「退出对话」或切回单次可退出）"
                        self.state["status_kind"] = "info"
            if _cont:
                self._schedule_continuous_relisten(_epoch)
            if quiet_cancel:
                return {"ok": True, "cancelled": True, "info": msg, "state": self.get_state()}
            return {"ok": False, "error": msg, "recoverable": _cont, "state": self.get_state()}
        with self.lock:
            if generation != self._voice_generation or recorder is not self._recorder:
                self._remove_voice_file(info.get("path"))
                return {"ok": True, "cancelled": True}
            followup = bool(self._voice_followup_mode)
            self._voice_stopping = False
            self._recorder = None
            self._voice_path = Path(info["path"])
            self.state["voice_recording"] = False
            self.state["voice_busy"] = True
            if followup:
                self.state["voice_followup_recording"] = False
                self.state["voice_followup_busy"] = True
                if self.state.get("busy"):
                    self.state["status"] = "正在识别下一句语音…（当前任务继续）"
                    self.state["status_kind"] = "thinking"
            else:
                self.state["phase"] = "thinking"
                self.state["status"] = "正在识别语音（%s）…" % {
                    "cloud": "云端", "local": "本地", "sapi": "本机离线 SAPI",
                    "sensevoice": "本机 AI 高精度",
                }.get(self._voice_route(), "本机 AI 高精度")
                self.state["status_kind"] = "thinking"
        options = {'expected_generation': generation}
        if info.get('truncated'):
            options['review_only'] = True
            # The recorder knows the limit it actually applied. Fall back to the
            # configured value for older recorder payloads and test fixtures.
            limit = info.get('max_seconds')
            if limit is None:
                limit = (self.cfg.get('voice') or {}).get('max_record_seconds', 20)
            try:
                options['truncated_seconds'] = max(0.0, float(limit))
            except (TypeError, ValueError):
                options['truncated_seconds'] = 20.0
        threading.Thread(target=self._voice_worker, args=(info["path"], info["duration_sec"]),
                         kwargs=options,
                         name="desktop-web-voice", daemon=True).start()
        _error_log(f"voice_stop ok -> transcribe duration_s={info.get('duration_sec')} auto={info.get('auto_stop')}")
        return {"ok": True}

    def voice_cancel(self) -> dict[str, Any]:
        with self.lock:
            if not (self.state.get("voice_recording") or self.state.get("voice_busy")):
                return {"ok": True, "ignored": True}
            self._voice_generation += 1
            recorder = self._recorder
            followup = bool(self._voice_followup_mode)
            busy_task = bool(self.state.get("busy"))
            owner, _outcome = (self._voice_followup_owner_locked()
                               if followup else ("", None))
            self._recorder = None
            self._voice_path = None
            self._voice_stopping = False
            self._clear_voice_followup_locked()
            followup_late = False
            if followup and busy_task:
                # A queued follow-up recording is independent of the task that
                # is already running; cancelling it must not mark that task cancelled.
                self._voice_followup_cancel_at = time.monotonic()
                self.state.update(voice_recording=False, voice_busy=False,
                                  status=("已取消下一句语音，当前任务继续"
                                          if owner == "current" else
                                          "已取消追加录音，当前任务继续"),
                                  status_kind="info")
            elif followup:
                followup_late = True
                self._append_voice_followup_note_locked(
                    "已取消下一句语音，下一句未执行；请重新说一次"
                    if owner == "late" else
                    "已取消追加语音（无法确认所属任务），未执行")
                self.state.update(voice_recording=False, voice_busy=False)
                if self.state.get("continuous"):
                    self._continuous_idle_since = time.time()
            else:
                self.state.update(voice_recording=False, voice_busy=False, phase="cancelled", status_kind="cancelled",
                                  result=None, status="已取消本次语音 · 不会执行指令")
        if recorder is not None:
            try:
                recorder.cancel()
            except Exception:
                pass
        if followup_late and self.state.get("continuous") and not self.state.get("busy"):
            self._schedule_continuous_relisten(self._continuous_epoch)
        return {"ok": True, "cancelled": True}

    # ------------------------------------------------------------------ reusable scripts
    def script_save_result(self, run_id: str) -> dict[str, Any]:
        """Save only the displayed completed turn; JS cannot supply or edit any action."""
        return self._save_completed_turn(run_id, from_command=False)

    def _save_completed_turn(self, run_id, *, from_command):
        with self.lock:
            current = self.state.get('result') or {}
            if (self._settings_locked() or self.state.get('script_generating') or self._closing
                    or script_recorder.has_session(self.agent.paths)):
                return {'ok': False, 'error': '请先结束当前任务、录音或脚本录制。'}
            # Voice transcription temporarily sets phase=thinking. A reviewed
            # transcript may also hide the previous result while it is edited.
            displayed = (current.get('run_id') == run_id and current.get('can_save_script')
                         and self.state.get('phase') == 'done')
            if (not run_id or self._last_reusable_id != run_id or not self._last_reusable
                    or not (from_command or displayed)):
                return {'ok': False, 'error': '当前没有可直接保存的已完成操作。多条指令请先点“录制脚本”。'}
            session, self._last_reusable = self._last_reusable, None
            self._last_reusable_id = None
            self.state['phase'] = 'done'
            current['can_save_script'] = False
            return self._compile_session(session)

    def script_record_start(self, name: str = "") -> dict[str, Any]:
        """开始录制：后续每条真正执行成功的指令都会追加为脚本步骤。"""
        with self.lock:
            if self._settings_locked() or self.state.get('script_generating'):
                return {"ok": False, "error": "请先等当前指令、录音或脚本生成结束再开始录制脚本"}
            r = self.agent.record_start(str(name or ""))
            if r.get("ok"):
                self._last_reusable = self._script_review = None
                if self.state.get('result'):
                    self.state['result']['can_save_script'] = False
                sess = r.get("session") or {}
                self.state["status"] = "● 正在录制脚本：" + str(sess.get("name") or "")
                self.state["status_kind"] = "info"
                self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
            return {"ok": bool(r.get("ok")), "error": r.get("error", ""), "state": self.get_state()}

    def script_record_stop(self) -> dict[str, Any]:
        """Detach the recording immediately, compile workflow/replay in background.

        Action execution / next voice command never waits for script generation.
        A generation token prevents an older compile from overwriting newer state.
        """
        with self.lock:
            if self._settings_locked() or self.state.get('script_generating'):
                return {'ok': False, 'error': '请先等当前指令或录音结束。'}
            sess = script_recorder.take_session(self.agent.paths)
            if not sess:
                return {"ok": False, "error": "没有进行中的录制会话", "state": self.get_state()}
            return self._compile_session(sess)

    def _compile_session(self, sess) -> dict[str, Any]:
        with self.lock:
            self._script_review = None
            self._script_compile_seq += 1
            gen = self._script_compile_seq
            self.state["script_generating"] = True
            self.state["status"] = "正在生成本机脚本，可继续下达指令。"
            self.state["status_kind"] = "thinking"
        paths = self.agent.paths

        def _compile() -> None:
            r: dict[str, Any]
            try:
                r = script_recorder.finish_taken(paths, sess)
            except Exception:
                r = {"ok": False, "error": "无法生成脚本，请检查本机目录。"}
            with self.lock:
                if gen != self._script_compile_seq:
                    return
                self.state["script_generating"] = False
                if r.get("ok"):
                    counts = r.get("counts") or {}
                    self.state["script_last"] = {
                        "id": r.get("id"), "name": sess.get('name') or r.get("id"),
                        "steps": int(counts.get("py_steps") or 0), "dir": r.get("dir"),
                        "artifacts": r.get("artifacts"),
                        "parameters": [p.get("name") for p in (r.get("parameters") or [])],
                        "fragile": len(r.get("fragile") or []), "warnings": r.get("warnings") or [],
                    }
                    self.state["script_error"] = ""
                    if not self._interacting() and not self.state.get('voice_review'):
                        self.state["status"] = ("已保存到脚本库，可预览并回放（参数 %d 个）" % len(r.get("parameters") or [])
                                                if r.get('runnable') else '已保存到脚本库，含不能自动回放的步骤，请查看预览。')
                        self.state["status_kind"] = "ok" if r.get('runnable') else 'info'
                else:
                    err = str(r.get("error") or "未知原因")
                    self.state["script_error"] = err
                    # Script compile is independent from executed actions: never mask
                    # an already-successful action as a failed action.
                    message = "脚本生成失败（之前已执行的动作不受影响）：" + err[:240]
                    if self._interacting() or self.state.get('voice_review'):
                        self.state['notice'] = {'text': message, 'ts': time.time()}
                    else:
                        self.state.update(status=message, status_kind='error')

        self._compiling = threading.Thread(target=_compile, name='desktop-web-script-compile', daemon=False)
        self._compiling.start()
        return {"ok": True, "pending": True, "state": self.get_state()}

    def script_record_status(self) -> dict[str, Any]:
        return {"ok": True, "script": script_recorder.status(self.agent.paths), "state": self.get_state()}

    def script_record_discard(self) -> dict[str, Any]:
        with self.lock:
            if self._settings_locked() or self.state.get('script_generating'):
                return {'ok': False, 'error': '正在处理操作或生成脚本，不能丢弃录制。'}
            r = self.agent.record_discard()
            if r.get('ok') and r.get('discarded'):
                self.state.update(status='已丢弃本次脚本录制（没有生成脚本）', status_kind='info')
            return {"ok": bool(r.get("ok")), "error": r.get('error', ''), "state": self.get_state()}

    def hotkey_toggle_voice(self) -> dict[str, Any]:
        """Global-hotkey callback: Ctrl+Alt+D starts / stops microphone recording."""
        with self.lock:
            rec = bool(self.state.get("voice_recording"))
            busy = bool(self.state.get("busy"))
            voice_busy = bool(self.state.get("voice_busy"))
            feature = self._voice_followup_feature_enabled()
        if rec:
            return self.voice_stop()
        if voice_busy or (busy and not feature):
            return {"ok": False, "error": "正在处理上一条指令/语音，请稍候或按 Ctrl+Alt+Q 急停"}
        r = self.voice_start()
        if r.get("ok"):
            with self.lock:
                self.state["notice"] = {
                    "text": ("开始聆听下一句：说完停顿自动加入队列，不打断当前任务；也可再按热键立即结束"
                             if self.state.get("voice_followup_recording") else
                             "开始聆听：说完停顿自动识别执行，也可再按热键立即结束"),
                    "ts": time.time()}
        return r

    def _voice_route(self) -> str:
        return config_mod.normalize_voice_route((self.cfg.get("voice") or {}).get("route"), "sensevoice")

    def _voice_warmup_enabled(self) -> bool:
        """Phase 5: warm the local ASR model only when voice is actually usable."""
        return (bool((self.cfg.get("voice") or {}).get("enabled", True))
                and self._voice_route() == "sensevoice")

    def _voice_target(self) -> tuple:
        """Bind retained audio to its original destination without copying a key."""
        route = self._voice_route()
        voice = self.cfg.get('voice') or {}
        if route not in ('cloud', 'local'):
            return (route,)
        profile = (voice.get('cloud') or {}) if route == 'cloud' else voice
        return (route, config_mod.network_mode(self.cfg), profile.get('base_url'),
                profile.get('endpoint'), profile.get('model'))

    @staticmethod
    def _remove_voice_file(path) -> None:
        if path:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    def _preserve_last_voice_wav(self, wav_path: str) -> str:
        """One retry file per turn. An old worker must not unlink the next turn's audio."""
        root = Path(self.cfg.get("data_dir") or self.agent.paths.get("root") or ".") / "voice"
        root.mkdir(parents=True, exist_ok=True)
        dst = root / ("retry-" + uuid.uuid4().hex + ".wav")
        src = Path(wav_path)
        if src.is_file():
            shutil.copyfile(src, dst)
            return str(dst)
        return ""

    def _clear_last_voice_retry_state(self) -> None:
        with self.lock:
            path = str(self.state.get("last_voice_wav") or "")
            self._remove_voice_file(path)
            self._retry_target = None
            self.state["last_voice_wav"] = ""
            self.state["voice_can_retry"] = False

    def discard_voice(self) -> dict[str, Any]:
        """Discard a retained recording or an unsent review, never a running turn."""
        with self.lock:
            if self._interacting():
                return {"ok": False, "error": "请先停止当前操作"}
            self._clear_last_voice_retry_state()
            self.state.update(voice_review=False, voice_transcript="", result=None,
                              voice_review_truncated_seconds=None,
                              phase="idle", status="已丢弃本次语音", status_kind="info")
            if self.state.get("continuous"):
                self._schedule_continuous_relisten(self._continuous_epoch)
            return {"ok": True, "state": self.get_state()}

    def send_review(self, text: str, generation: int) -> dict[str, Any]:
        """Only a deliberate send of the displayed draft can leave review mode."""
        with self.lock:
            if (not self.state.get("voice_review") or type(generation) is not int or generation != self._voice_generation
                    or self._interacting()):
                return {"ok": False, "error": "待发送的语音已变化，请核对文字再发送"}
            self.state["voice_review"] = False
            result = self.submit(text)
            if not result.get("ok"):
                self.state["voice_review"] = True
            else:
                self.state["voice_review_truncated_seconds"] = None
            return result

    def retry_last_voice(self) -> dict[str, Any]:
        """Recognition only. Never replay a command or fall through to a different route."""
        with self.lock:
            if self.state.get("voice_recording") or self.state.get("voice_busy") \
                    or self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                return {"ok": False, "error": "正在录音/识别语音，请稍候再重试"}
            if self._interacting() or self.state.get('voice_review'):
                return {"ok": False, "error": "上一条指令还在执行，请稍候再重试识别"}
            if self._retry_target != self._voice_target() and (
                    self._retry_target is not None or self._voice_route() in ('local', 'cloud')):
                return {"ok": False, "error": "识别服务已更换。请切回原服务重试，或重新录音。"}
            wav = str(self.state.get("last_voice_wav") or "")
            if not wav or not Path(wav).is_file():
                self.state["voice_can_retry"] = False
                self.state["last_voice_wav"] = ""
                return {"ok": False, "error": "没有可重试的上次录音，请重新说一次"}
            self._voice_generation += 1
            self._voice_path = Path(wav)
            generation = self._voice_generation
            self.agent.stop.reset()
            self.state.update({"voice_busy": True, "voice_can_retry": False, "phase": "thinking",
                               "last_voice_wav": "", "status": "正在重新识别 · 不会自动执行", "status_kind": "thinking"})
        threading.Thread(target=self._voice_worker, args=(wav, 0.0),
                         kwargs={"review_only": True, "expected_generation": generation},
                          name="desktop-web-voice-retry", daemon=True).start()
        return {"ok": True, "state": self.get_state()}

    def _voice_current(self, generation: int) -> bool:
        """Check and cancel under lock, never consume the next turn's stop event."""
        with self.lock:
            if self._closing or generation != self._voice_generation:
                return False
            if self.agent.stop.check():
                if generation == self._voice_generation:
                    self.voice_cancel()
                return False
            return generation == self._voice_generation

    def _watch_transcription(self, generation: int, finished: threading.Event) -> None:
        # ASR can block in an external library or HTTP call. Keep polling the
        # global emergency keys even if the WebView has no keyboard focus.
        while not finished.wait(0.04):
            with self.lock:
                if finished.is_set() or not self._voice_current(generation):
                    return

    def _voice_worker(self, wav_path: str, duration_sec: float, *, review_only: bool = False,
                      owned: bool = True, expected_generation: int | None = None,
                      truncated_seconds: float | None = None) -> None:
        # A cancelled cloud call can finish after the next command has started.
        # The unique file guards pre-start cancellation; the generation guards
        # in-flight results, errors and the final handoff to submit().
        finished = threading.Event()
        try:
            with self.lock:
                if (self._closing or (expected_generation is not None and expected_generation != self._voice_generation)
                        or (self._voice_path is not None and self._voice_path != Path(wav_path))
                        or (self.state.get("phase") == "cancelled" and not self.state.get("voice_busy"))):
                    return
                generation = self._voice_generation
                cfg = copy.deepcopy(self.cfg)
                cfg['_asr_cancelled'] = lambda: generation != self._voice_generation or self._closing
            if not self._voice_current(generation):
                return
            threading.Thread(target=self._watch_transcription, args=(generation, finished),
                             name="voice-stop-watch", daemon=True).start()
            try:
                tr = model_client.transcribe_wav(cfg, wav_path)
                if not self._voice_current(generation):
                    return
                raw_text = str(tr.get("text") or "").strip()
                if not raw_text:
                    raise model_client.VoiceUnavailable("语音识别结果为空")
                try:
                    pp = voice_guard.apply_asr_postprocess(raw_text, cfg.get("voice") or {})
                except Exception:
                    pp = {}
                text = str(pp.get("text") or raw_text).strip()
            except Exception as exc:
                with self.lock:
                    if self._voice_current(generation):
                        self._voice_error(wav_path, exc, owned)
                return
            with self.lock:
                if not self._voice_current(generation):
                    return
                self._voice_path = None
                finished.set()
                self._accept_transcript(tr, duration_sec, review_only or bool(cfg['voice'].get('review_before_send')),
                                        text, pp, generation, truncated_seconds=truncated_seconds)
        finally:
            finished.set()
            with self.lock:
                if (self._voice_followup_mode and not self.state.get("voice_recording")
                        and not self.state.get("voice_busy")):
                    self._clear_voice_followup_locked()
            if owned:
                self._remove_voice_file(wav_path)

    def _accept_transcript(self, tr: dict, duration_sec: float, review: bool,
                           text: str, pp: dict, generation: int,
                           truncated_seconds: float | None = None) -> None:
        """Commit this voice turn while holding the same lock as stop/submit."""
        _followup_origin = False
        try:
            with self.lock:
                _followup_origin = bool(self._voice_followup_mode)
            # r23: pure filler (嗯/呃/那个) or a content-free fragment is not a
            # command. Don't submit it, don't exit continuous mode; re-listen.
            if voice_guard.is_ignorable_fragment(text) and not quick_intents.reply(text):
                _followup_handled = False
                with self.lock:
                    followup_origin = bool(self._voice_followup_mode)
                    owner, _outcome = (self._voice_followup_owner_locked()
                                       if followup_origin else ("", None))
                    self._clear_voice_followup_locked()
                    self.state["voice_busy"] = False
                    self.state["voice_transcript"] = text
                    _cont = bool(self.state.get("continuous"))
                    _epoch = self._continuous_epoch
                    if followup_origin and owner == "current":
                        # A filler recorded while a task runs never overwrites
                        # that task's phase, result or progress.
                        self.state["status"] = "只听到语气词，未加入排队；当前任务继续"
                        self.state["status_kind"] = "info"
                        _followup_handled = True
                    elif followup_origin:
                        self._append_voice_followup_note_locked(
                            "只听到语气词，下一句未执行；请重新说一次")
                        self.state["voice_transcript"] = ""
                        if _cont:
                            self._continuous_idle_since = time.time()
                        _followup_handled = True
                    else:
                        self.state["phase"] = "idle"
                        self.state["status_kind"] = "info"
                        self.state["result"] = None
                        if _cont:
                            self._continuous_idle_since = time.time()
                            self.state["status"] = "只听到语气词，已继续聆听…说「退出对话」或切回单次可退出"
                        else:
                            self.state["status"] = "只听到语气词，没有发送指令 · 请再说一次，或直接打字"
                if _followup_handled:
                    if _cont and owner != "current":
                        self._schedule_continuous_relisten(_epoch)
                    return
                if _cont:
                    self._schedule_continuous_relisten(_epoch)
                self._bubble("assistant", "只听到语气词，已继续聆听…" if _cont else "只听到语气词，请再说一次或直接打字")
                return
            display_command = self._display_command(text)
            reading_command = display_command and display_command[0] != 'set_mini'
            if not review and not reading_command and not _followup_origin:
                self._bubble("user", text)
            # Recognition succeeded (even if the text is an exit/stop command):
            # the old failed utterance no longer needs to be retained.
            self._clear_last_voice_retry_state()
            try:
                self.agent._audit({
                    "phase": "voice", "route": "voice", "voice_route": tr.get("route"),
                    "model": tr.get("model") or "", "elapsed_ms": tr.get("elapsed_ms"),
                    "duration_sec": duration_sec, "text_len": len(text), "ok": True,
                    "hotword_hits": int(pp.get("hotword_hits") or 0),
                    "asr_correction_hits": int(pp.get("correction_hits") or 0),
                    "postprocess_changed": bool(pp.get("changed")),
                })
            except Exception:
                pass
            with self.lock:
                if not self._voice_current(generation):
                    return
                self.state["voice_busy"] = False
                if review or not reading_command:
                    self.state["voice_transcript"] = text
                if self._voice_followup_mode:
                    owner, outcome = self._voice_followup_owner_locked()
                    if owner == "current":
                        if review:
                            self._clear_voice_followup_locked()
                            self.state["status"] = "下一句录音过长，未加入排队；请缩短后再说（当前任务继续）"
                            self.state["status_kind"] = "info"
                            return
                        self._handle_busy_followup_transcript_locked(text, generation)
                        return
                    action = self._finish_late_followup_locked(
                        text, generation, review=review, owner=owner, outcome=outcome)
                    if action == "queue":
                        self._schedule_voice_queue_drain()
                    elif action == "relisten" and self.state.get("continuous"):
                        self._schedule_continuous_relisten(self._continuous_epoch)
                    return
                _cont = bool(self.state.get("continuous"))
                _epoch = self._continuous_epoch
                if _cont:
                    self._continuous_idle_since = time.time()
            if _cont and router.is_continuous_exit_command(text):
                with self.lock:
                    if _epoch == self._continuous_epoch:
                        self._continuous_epoch += 1
                        self.state["continuous"] = False
                        if self.state.get("mode") == "continuous":
                            self.state["mode"] = "single"
                        self.state["phase"] = "idle"
                        self.state["status"] = "已退出持续对话 · 未发送任何指令"
                        self.state["status_kind"] = "info"
                self._bubble("assistant", "已退出持续对话")
                return
            if _cont and router.is_stop_command(text):
                with self.lock:
                    if _epoch == self._continuous_epoch:
                        self.state["phase"] = "idle"
                        self.state["status"] = "收到停止口令 · 未执行任何动作，继续聆听中…"
                        self.state["status_kind"] = "info"
                self._bubble("assistant", "收到停止口令，继续聆听中…")
                self._schedule_continuous_relisten(_epoch)
                return
            if review:
                self._clear_caption()
                self._expand_for_attention()
                self._restore_edge_hidden()
                review_truncated = None
                if truncated_seconds is not None:
                    try:
                        limit = float(truncated_seconds)
                    except (TypeError, ValueError):
                        limit = 0.0
                    if 0 < limit < 1e6:
                        review_truncated = round(limit, 2)
                self.state.update(voice_review=True, compact=False, phase="review", status_kind="waiting",
                                  status="文字已识别，尚未执行。可修改后发送，或丢弃。", result=None,
                                  voice_review_truncated_seconds=review_truncated)
                return
            if generation != self._voice_generation or self._closing:
                return
            # Only direct microphone transcripts are candidates for ASR
            # correction. User edits, file review and typed text are final.
            self._submission_source.voice = True
            try:
                res = self.submit(text)
            finally:
                self._submission_source.voice = False
            if not res.get("ok"):
                err = str(res.get("error") or "语音指令提交失败")
                with self.lock:
                    _cont = bool(self.state.get("continuous"))
                    _epoch = self._continuous_epoch
                    if _cont:
                        self.state["phase"] = "idle"
                        self.state["status"] = "这条没有提交成功，已继续聆听…（" + err[:160] + "）"
                        self.state["status_kind"] = "info"
                        if not reading_command:
                            self.state["result"] = None
                        self._continuous_idle_since = time.time()
                    else:
                        self.state["phase"] = "error"
                        self.state["status"] = err
                        self.state["status_kind"] = "error"
                if _cont:
                    self._bubble("assistant", "这条没有提交成功：" + err[:160])
                    self._schedule_continuous_relisten(_epoch)
                else:
                    self._bubble("assistant", err[:260])
        except Exception as exc:
            with self.lock:
                followup = bool(_followup_origin or self._voice_followup_mode)
                self._clear_voice_followup_locked()
                self.state["voice_busy"] = False
                if followup:
                    if self.state.get("busy"):
                        self.state.update(status_kind="info",
                                          status="处理下一句语音失败，未加入排队（当前任务继续）：" + str(exc)[:140])
                    else:
                        self._append_voice_followup_note_locked(
                            "处理下一句语音失败，下一句未执行；请重新说一次")
                else:
                    self.state.update(phase="error", status_kind="error",
                                      status="处理识别文字失败：" + str(exc)[:160])
                _cont = bool(self.state.get("continuous"))
                _epoch = self._continuous_epoch
            if followup and _cont:
                self._schedule_continuous_relisten(_epoch)

    def _voice_error(self, wav_path: str, exc: Exception, owned: bool) -> None:
        msg = str(exc)[:300]
        self._voice_path = None
        self._clear_last_voice_retry_state()
        if owned:
            try:
                preserved = self._preserve_last_voice_wav(wav_path)
                if preserved:
                    self._retry_target = self._voice_target()
                    self.state.update(last_voice_wav=preserved, voice_can_retry=True)
            except OSError:
                pass
        followup_origin = False
        with self.lock:
            followup_origin = bool(self._voice_followup_mode)
            owner, _outcome = (self._voice_followup_owner_locked()
                               if followup_origin else ("", None))
            self._clear_voice_followup_locked()
            self.state.update(voice_busy=False, voice_transcript="", voice_review=False,
                              voice_review_truncated_seconds=None)
            if followup_origin:
                if owner == "current" and self.state.get("busy"):
                    self.state.update(status_kind="info",
                                      status="没听清下一句，未加入排队（当前任务继续）：" + msg[:160])
                else:
                    self._append_voice_followup_note_locked(
                        "没听清下一句，下一句未执行；请重新说一次" if owner == "late"
                        else "追加语音未执行（无法确认所属任务，请重新说一次）；" + msg[:120])
                    if self.state.get("continuous"):
                        self._continuous_idle_since = time.time()
        if not followup_origin:
            if self.state.get("continuous"):
                self.state.update(phase="idle", status_kind="info", result=None,
                                  status="没听清，已继续聆听…（" + msg[:160] + "）")
                self._schedule_continuous_relisten(self._continuous_epoch)
            else:
                self.state.update(phase="error", status=msg, status_kind="error",
                                  result={"ok": False, "error": msg, "error_code": "E_VOICE",
                                          "route": "voice", "actions": [], "checks": []})
        elif owner != "current" and self.state.get("continuous") and not self.state.get("busy"):
            self._schedule_continuous_relisten(self._continuous_epoch)
        self._bubble("assistant", self.state["status"][:260])
        self._win_show(activate=False)

    def pick_wav(self) -> dict[str, Any]:
        return self._pick_wav(lambda: False)

    def _pick_wav(self, cancelled) -> dict[str, Any]:
        if not self.window:
            return {"ok": False, "error": "窗口尚未就绪"}
        if not bool((self.cfg.get("voice") or {}).get("enabled")):
            return {"ok": False, "error": "语音输入已关闭（voice.enabled=false）；请启用后再选择 WAV 或使用麦克风。"}
        with self.lock:
            if cancelled():
                return {'ok': True, 'cancelled': True}
            if self._interacting() or self.state.get("voice_review"):
                return {"ok": False, "error": "当前正在执行，稍后再试"}
            self._picking_wav = True
            generation = self._voice_generation
            target = self._voice_target()
        try:
            if host_window.bound():
                wav = host_window.pick_wav()
            else:
                import webview
                paths = self.window.create_file_dialog(webview.OPEN_DIALOG, allow_multiple=False, file_types=("WAV 音频 (*.wav)",))
                wav = str(paths[0]) if paths else None
            if not wav:
                return {"ok": True, "cancelled": True}
            if Path(wav).suffix.casefold() != '.wav' or not Path(wav).is_absolute() or not Path(wav).is_file():
                return {"ok": False, "error": "请选择有效的 WAV 音频文件。"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"无法打开文件选择框：{type(exc).__name__}"}
        finally:
            with self.lock:
                self._picking_wav = False
        with self.lock:
            if (cancelled() or generation != self._voice_generation or target != self._voice_target()
                    or not (self.cfg.get('voice') or {}).get('enabled')
                    or (host_window.bound() and not self._resolve_hwnd())):
                return {"ok": True, "cancelled": True}
            if self._interacting() or self.state.get("voice_review"):
                return {"ok": False, "error": "请先结束当前操作"}
            self._voice_generation += 1
            generation = self._voice_generation
            self._voice_path = Path(wav)
            self.agent.stop.reset()
            self.state.update(voice_busy=True, phase="thinking", status="正在识别音频文件…", status_kind="thinking")
        self.worker = threading.Thread(target=self._voice_worker, args=(wav, 0.0),
                                       kwargs={"owned": False, "expected_generation": generation, "review_only": True},
                                       name="desktop-web-wav", daemon=True)
        self.worker.start()
        return {"ok": True}

    def resize_height(self, height: float, dpr: float | None = None,
                      anchor: str = "bottom") -> dict[str, Any]:
        """JS calls this after layout changes (CSS pixels).

        Default keeps the bottom edge (normal autosize); passing anchor="top"
        makes collapse/expand keep the top edge and the user-dragged x.
        """
        try:
            h_css = max(32, min(900, float(height)))
        except Exception:
            return {"ok": False}
        try:
            if dpr:
                self.dpr = max(1.0, float(dpr))
        except Exception:
            pass
        h = max(36, int(round(h_css * self._px_scale())))
        with self.lock:
            if self.state.get("mini"):
                # mini geometry is explicit; a late ResizeObserver/ready
                # height report must never undo the 56px capsule size.
                return {"ok": True, "mini": True, "skipped": True}
            if (self._drag_state is not None or self._edge_hide_saved is not None
                    or self._executing_batch or self._capturing):
                return {"ok": True, "skipped": True}
            if not self.hwnd:
                self.hwnd = self._resolve_hwnd()
            r = self._rect()
            if not r:
                return {"ok": False}
            x, y, w, _old_h = r
            area = _work_area_for_hwnd(self.hwnd)
            if not area:
                vx, vy, vw, vh = _virtual_screen_rect()
                area = vx, vy, vx + vw, vy + vh
            left, top, right, bottom = area
            h = min(h, bottom - top)
            # Use the measured DPI for both forms. Resize and reposition in a
            # single SetWindowPos; keep pinned edges or the current midpoint.
            new_w = w
            if self.state.get('compact'):
                if self._expanded_width is None:
                    self._expanded_width = w
                new_w = min(self._expanded_width, round(CSS_WIDTH_COMPACT * self._px_scale()))
            elif self._expanded_width is not None:
                new_w = self._expanded_width
            new_w = min(new_w, right - left)
            if new_w != w:
                if abs(x + w - right) <= 2:
                    x = right - new_w
                elif abs(x - left) > 2:
                    x += w // 2 - new_w // 2
                w = new_w
            x = max(left, min(x, right - w))
            if abs(y - top) <= 2:
                new_y = top
            elif abs(y + _old_h - bottom) <= 2:
                new_y = bottom - h
            else:
                new_y = y if str(anchor).lower() == "top" else y + _old_h - h
            new_y = max(top, min(new_y, bottom - h))
            if (x, new_y, w, h) == (r[0], r[1], r[2], r[3]):
                self._last_h, self._last_w = h, w
                if not self.state.get('compact'):
                    self._expanded_width = None
                return {"ok": True, "unchanged": True}
            if self._set_geometry(x, new_y, w, h, topmost=True, show=False) is False:
                return {"ok": False}
            if not self.state.get('compact'):
                self._expanded_width = None
            self._last_h, self._last_w = h, w
            return {"ok": True, "h": h}
        return {"ok": False}

    def start_drag(self) -> dict[str, Any]:
        """Legacy api: kept for compatibility; JS now drags with pointer events."""
        return self.drag_start()

    def drag_start(self, gen: int | None = None, local_x: float | None = None,
                   local_y: float | None = None) -> dict[str, Any]:
        """Preserve the grab point even when pywebview receives the press late."""
        with self._drag_lock:
            g = self._drag_gen + 1 if gen is None else int(gen)
            if g <= self._drag_gen:
                return {"ok": False, "stale": True, "gen": self._drag_gen}
            self._restore_edge_hidden()
            if sys.platform == "darwin" and user32 is None:
                r = self._rect()
            else:
                r = self._rect() if self._resolve_hwnd() else None
            if not r:
                return {"ok": False}
            if local_x is not None and local_y is not None:
                # Mini only: the client fills the entire HWND. The initial
                # local offset is in CSS px, not virtual-screen coordinates.
                if not self.state.get('mini'):
                    return {"ok": False, "stale": True}
                _sc = self._px_scale()
                dx, dy = float(local_x) * _sc, float(local_y) * _sc
                if not (0 <= dx <= r[2] and 0 <= dy <= r[3]):
                    return {"ok": False}
                pt = (r[0] + round(dx), r[1] + round(dy))
            else:
                pt = _cursor_pos()
                if pt is None:
                    return {"ok": False}
            self._drag_gen = g
            self._resume_mini_epoch = self._attention_disc = None
            self._edge_hide_last_activity = time.time()
            self._drag_state = (int(pt[0]), int(pt[1]), int(r[0]), int(r[1]),
                                int(r[2]), int(r[3]), time.time(), self._drag_gen)
        return {"ok": True, "gen": self._drag_gen}

    def drag_move(self, final: bool = False, gen: int | None = None) -> dict[str, Any]:
        """Move the window using the actual OS cursor (JS pointermove -> here).

        final=True is the one-shot pointerup flush: the physical button is
        already up by then, so only the normal button check is skipped.
        """
        now = time.time()
        with self._drag_lock:
            st = self._drag_state
            if st is None:
                return {"ok": False, "error": "not dragging"}
            if gen is not None and int(gen) != self._drag_gen:
                return {"ok": False, "stale": True}
            # Ghost-drag guards: real left button still down + max 4s since last move.
            if now - float(st[6]) > 4.0:
                self._drag_state = None
                return {"ok": False, "ended": True}
            # If the physical button was released before our queued regular
            # move arrives, apply that final cursor once and clear the state.
            # (Without this the queued move would clear state before the JS
            # pointerup flush, dropping the last flick segment.)
            released = (not final) and not _left_button_down()
        try:
            pt = _cursor_pos()
            if pt is None:
                return {"ok": False}
            x = st[2] + (int(pt[0]) - st[0])
            y = st[3] + (int(pt[1]) - st[1])
            vx, vy, vw, vh = _virtual_screen_rect()
            # Virtual-screen bounds allow negative coords on a left/top monitor,
            # while keeping at least an 80x32 drag handle visible.
            handle_w = min(80, st[4])
            handle_h = st[5] if self.state.get('mini') else 32
            x = max(vx - st[4] + handle_w, min(x, vx + vw - handle_w))
            y = max(vy - st[5] + handle_h, min(y, vy + vh - handle_h))
            with self._drag_lock:
                if gen is not None and int(gen) != self._drag_gen:
                    return {"ok": False, "stale": True}
                if self._drag_state is None or self._drag_state[7] != st[7]:
                    return {"ok": False, "stale": True}
                self._drag_state = st[:6] + (time.time(), st[7])
                # Move while holding the drag lock so no newer drag_start can
                # interleave a stale SetWindowPos after its anchor was set.
                ended = bool(released or final)
                if self._set_geometry(x, y, st[4], st[5], move_only=True) is False:
                    if ended:
                        self._drag_state = None
                    return {"ok": False, "ended": ended}
                self._user_dragged = True
                if ended:
                    self._drag_state = None
                    snap = self._snap_window_to_edges()
                    self._sync_overlay_anchor()
                    self._edge_hide_last_activity = time.time()
                    return {"ok": bool(final), "ended": True, "x": x, "y": y, "snap": snap}
            return {"ok": True, "x": x, "y": y}
        except Exception as exc:  # noqa: BLE001
            _error_log(f"drag_move failed: {exc}")
            return {"ok": False}

    def drag_end(self, gen: int | None = None, snap: bool = True) -> dict[str, Any]:
        with self._drag_lock:
            if gen is not None and int(gen) != self._drag_gen:
                return {"ok": True, "stale": True}
            had_state = self._drag_state is not None
            self._drag_state = None
            result = self._snap_window_to_edges() if had_state and snap else {"ok": True, "snapped": False}
            if had_state:
                self._sync_overlay_anchor()
                self._edge_hide_last_activity = time.time()
        return {"ok": True, "snap": result}

    # ------------------------------------------------------------------ r25 mini / auto-hide
    def _restore_edge_hidden(self) -> bool:
        """Put the window back at its full in-work-area position after auto-hide."""
        saved = self._edge_hide_saved
        if not saved:
            return False
        self._edge_hide_saved = None
        self._edge_hide_last_activity = time.time()
        self.state["edge_hidden"] = False
        try:
            x, y, w, h = saved
            self._set_geometry(int(x), int(y), int(w), int(h), topmost=True, show=False)
            return True
        except Exception:
            return False

    def _expand_for_attention(self) -> bool:
        """Remember an explicitly chosen disc only for this continuous session."""
        if not self.state.get('mini'):
            return True
        rect = self._rect()
        if not self.set_mini(False).get('ok'):
            return False
        if self.state.get('continuous'):
            self._resume_mini_epoch = self._continuous_epoch
            self._attention_disc = rect[:2] if rect else None
        return True

    def set_mini(self, mini: bool = True) -> dict[str, Any]:
        """Switch between the normal/compact bar and a tiny 56-CSS-px capsule."""
        want = bool(mini)
        with self.lock:
            s = self.state
            if want and (self._closing or s.get('phase') == 'confirm' or s.get('voice_review')
                         or s.get('voice_test_active') or s.get('voice_test_busy')):
                return {'ok': False, 'error': '请先处理确认、核对文字或结束麦克风测试'}
            if want and self._interacting() and not s.get('continuous'):
                return {'ok': False, 'error': '请先结束本次操作或切换到持续对话'}
            # Do not change a target's geometry mid-gesture. The worker
            # restores the requested size before it re-arms the microphone.
            if want and self._executing_batch and not s.get('mini'):
                self._resume_mini_epoch = self._continuous_epoch
                self._attention_disc = None
                return {'ok': True, 'pending': True, 'state': self.get_state()}
            self._resume_mini_epoch = self._attention_disc = None
            cur = bool(self.state.get("mini"))
            if want == cur:
                return {"ok": True, "mini": cur, "state": self.get_state()}
            # A confirmation or transcript review may restore the panel while
            # a drag is pending. Never let its final flush reapply the disc size.
            self._drag_state = None
            self._clear_caption()
            if want:
                if self._edge_hide_saved is not None:
                    self._restore_edge_hidden()
                h = self._resolve_hwnd()
                r = self._rect()
                cocoa = sys.platform == "darwin" and user32 is None
                if (not h and not cocoa) or not r:
                    return {"ok": False, "error": "窗口尚未就绪，无法缩成小窗"}
                if cocoa:
                    _MAC_WORK_AREA_RECT["rect"] = tuple(int(v) for v in r)
                x, y, w, hgt = int(r[0]), int(r[1]), int(r[2]), int(r[3])
                self._mini_restore = {"rect": [x, y, w, hgt],
                                      "compact": bool(self.state.get("compact"))}
                # 56 CSS px; in physical px multiply by the page's dpr. Keep
                # it safely inside the 30..110 px acceptance envelope.
                side = max(48, min(110, int(round(56 * self._px_scale()))))
                nx, ny = x, y
                wa = _work_area_for_hwnd(h)
                if wa:
                    left, top, right, bottom = wa
                    if abs(x - left) <= 2:
                        nx = left
                    elif abs((x + w) - right) <= 2:
                        nx = right - side
                    else:
                        nx = x + (w - side) // 2
                    if abs(y - top) <= 2:
                        ny = top
                    elif abs((y + hgt) - bottom) <= 2:
                        ny = bottom - side
                    else:
                        ny = y
                    nx = max(left, min(right - side, nx))
                    ny = max(top, min(bottom - side, ny))
                self.state["mini"] = True
                self.state["edge_hidden"] = False
                if self._set_geometry(nx, ny, side, side, topmost=True, show=False) is False:
                    self.state["mini"] = False
                    self._set_geometry(x, y, w, hgt)
                    self._mini_restore = None
                    return {"ok": False, "error": "无法创建圆形小窗，已请求恢复面板"}
                self._last_w, self._last_h = side, side
                self._edge_hide_last_activity = time.time()
                self._sync_overlay_anchor()
            else:
                saved = self._mini_restore
                self.state["mini"] = False
                self.state["edge_hidden"] = False
                self._edge_hide_saved = None
                if saved and isinstance(saved.get("rect"), list):
                    rx, ry, rw, rh = [int(v) for v in saved["rect"]]
                    if "compact" in saved:
                        self.state["compact"] = bool(saved["compact"])
                    if self._set_geometry(rx, ry, rw, rh, topmost=True, show=False) is False:
                        self.state["mini"] = True
                        return {"ok": False, "error": "窗口未能恢复，请再试一次"}
                    self._last_w, self._last_h = rw, rh
                self._mini_restore = None
                self._edge_hide_last_activity = time.time()
                self._sync_overlay_anchor()
            return {"ok": True, "mini": want, "state": self.get_state()}

    def _edge_auto_hide_worker(self) -> None:
        while not self._closing:
            try:
                time.sleep(0.1)
                self._edge_auto_hide_tick()
            except Exception:
                pass

    def _ensure_edge_auto_hide_watch(self) -> None:
        if getattr(self, "_edge_auto_hide_thread_started", False):
            return
        self._edge_auto_hide_thread_started = True
        threading.Thread(target=self._edge_auto_hide_worker,
                         name="desktop-web-edge-autohide", daemon=True).start()

    def _edge_auto_hide_tick(self) -> None:
        now = time.time()
        with self.lock:
            if self._drag_state is not None:
                self._edge_hide_last_activity = now
                return
            enabled = bool(self._ui_settings().get("edge_auto_hide", False))
            if not enabled:
                if self._edge_hide_saved is not None:
                    self._restore_edge_hidden()
                self._edge_hide_last_activity = now
                return
            if self.state.get("mini"):
                if self._edge_hide_saved is not None:
                    self._restore_edge_hidden()
                return
            # Safety red lines: never auto-hide while the user needs the status
            # or stop/confirm controls.
            if self._interacting() or self.state.get("continuous") or self.state.get("voice_review"):
                self._edge_hide_last_activity = now
                if self._edge_hide_saved is not None:
                    self._restore_edge_hidden()
                return
            h = self._resolve_hwnd()
            if not h:
                return
            try:
                if not bool(user32.IsWindowVisible(h)):
                    return
            except Exception:
                return
            r = self._rect()
            wa = _work_area_for_hwnd(h)
            if not r or not wa:
                return
            x, y, w, hgt = (int(r[0]), int(r[1]), int(r[2]), int(r[3]))
            left, top, right, bottom = wa
            pt = _cursor_pos()
            if self._edge_hide_saved is None:
                at_left = abs(x - left) <= 2
                at_right = abs((x + w) - right) <= 2
                if not (at_left or at_right):
                    self._edge_hide_last_activity = now
                    return
                inside = bool(pt and x <= pt[0] < x + w and y <= pt[1] < y + hgt)
                if inside:
                    self._edge_hide_last_activity = now
                    return
                if now - float(self._edge_hide_last_activity or 0) >= 1.5:
                    self._edge_hide_saved = (x, y, w, hgt)
                    hx = (left - w + 16) if at_left else (right - 16)
                    self.state["edge_hidden"] = True
                    self._set_geometry(hx, y, w, hgt, topmost=True, show=False)
                return
            visible_rect = self._rect() or (x, y, w, hgt)
            if pt and visible_rect[0] <= pt[0] < visible_rect[0] + visible_rect[2] \
                    and visible_rect[1] <= pt[1] < visible_rect[1] + visible_rect[3]:
                self._restore_edge_hidden()
                self._edge_hide_last_activity = time.time()

    def _save_edge_setting(self, name: str, enabled: bool) -> dict[str, Any] | None:
        if self._interacting():
            return {"ok": False, "error": "请先结束当前操作再更改浮窗设置"}
        trial = copy.deepcopy(self.cfg)
        trial.setdefault("ui", {})[name] = bool(enabled)
        if self.config_path:
            try:
                save_config(trial, self.config_path)
            except Exception as exc:
                return {"ok": False, "error": f"浮窗设置未保存：{exc}"[:200]}
        self._ui_settings()[name] = bool(enabled)
        return None

    def set_edge_snap(self, enabled: bool = True) -> dict[str, Any]:
        with self.lock:
            error = self._save_edge_setting("edge_snap", enabled)
            if error:
                return error
            self.state.update(status="已开启边缘吸附" if enabled else "已关闭边缘吸附", status_kind="info")
            return {"ok": True, "enabled": bool(enabled), "state": self.get_state()}

    def set_edge_auto_hide(self, enabled: bool = False) -> dict[str, Any]:
        on = bool(enabled)
        with self.lock:
            error = self._save_edge_setting("edge_auto_hide", on)
            if error:
                return error
            self.state["status"] = ("已开启边缘自动隐藏：贴边空闲后留出小把手，鼠标靠近展开"
                                    if on else "已关闭边缘自动隐藏")
            self.state["status_kind"] = "info"
            self.state["notice"] = {"text": self.state["status"], "ts": time.time()}
            self._edge_hide_last_activity = time.time()
            if not on and self._edge_hide_saved is not None:
                self._restore_edge_hidden()
        if on:
            self._ensure_edge_auto_hide_watch()
        return {"ok": True, "enabled": on, "state": self.get_state()}

    def set_compact(self, compact: bool = True) -> dict[str, Any]:
        with self.lock:
            if compact and (self.state.get("phase") == "confirm" or self.state.get("voice_review")):
                return {"ok": False, "error": "请先处理待确认内容"}
            if self.state.get("mini"):
                restored = self.set_mini(False)
                if not restored.get("ok"):
                    return restored
            self._resume_mini_epoch = self._attention_disc = None
            self.state["compact"] = bool(compact)
            self._clear_caption()
            if self._edge_hide_saved is not None:
                self._restore_edge_hidden()
        self._sync_overlay_anchor()
        return {"ok": True, "compact": bool(compact), "state": self.get_state()}

    def minimize(self) -> dict[str, Any]:
        if sys.platform == "darwin" and user32 is None:
            # macOS 没有 user32：用 pywebview 的原生窗口做最小化/隐藏。
            ok = False
            try:
                native = getattr(self.window, "native", None)
                if native is not None and hasattr(native, "miniaturize_"):
                    native.miniaturize_(None)
                    ok = True
                elif self.window is not None and hasattr(self.window, "minimize"):
                    self.window.minimize()
                    ok = True
            except Exception as exc:  # noqa: BLE001
                _error_log(f"macOS minimize failed: {exc}")
            return {"ok": ok}
        h = self._resolve_hwnd()
        if h:
            try:
                user32.ShowWindow(h, SW_MINIMIZE)
            except Exception:
                pass
        return {"ok": True}

    def _shutdown(self) -> None:
        with self.lock:
            if self._closing:
                return
            self._closing = True
            self._continuous_epoch += 1
            self.state["continuous"] = False
            self._script_review = None
            self._clear_voice_queue_locked()
            self._voice_followup_task = None
            if self.state.get("busy"):
                self.agent.stop.request_stop("window_closed")
                self.confirm_decision = False
                self.confirm_event.set()
            self._interrupt_speech()
            self.voice_cancel()
            self._clear_voice_followup_locked()
            if self.state.get("voice_test_active") or self.state.get("voice_test_busy"):
                self.voice_test_cancel()
            self._clear_last_voice_retry_state()
            self._remove_voice_file(self._test_last_wav)
            if self._assistant_cursor is not None:
                self._assistant_cursor.close()
                self._assistant_cursor = None
            if self._caption is not None:
                try:
                    self._caption.close()
                except Exception as exc:
                    _error_log(f'Caption cleanup: {type(exc).__name__}')
                finally:
                    self._caption = None
            self._release_mini_edge()
            if self._native_layers is not None:
                self._native_layers.close()
                self._native_layers = None
            if self._mini_clip and self._resolve_hwnd() == self._mini_clip[0] and user32.IsWindow(self._mini_clip[0]):
                _window_region(self._mini_clip[0], None)
            self._mini_clip = None
            host_window.release()
        fm = getattr(self.agent, "_flow_manager", None)
        if fm is not None:
            try:
                fm.close()
            except Exception:
                pass

    def close_window(self) -> dict[str, Any]:
        self._shutdown()
        if sys.platform == "darwin" and user32 is None:
            # macOS：pywebview 的 window.destroy() 真正销毁 Cocoa 窗口。
            try:
                if self.window is not None and hasattr(self.window, "destroy"):
                    self.window.destroy()
                else:
                    native = getattr(self.window, "native", None)
                    if native is not None and hasattr(native, "close"):
                        native.close()
            except Exception as exc:  # noqa: BLE001
                _error_log(f"macOS close_window failed: {exc}")
        h = self._resolve_hwnd()
        if h:
            try:
                user32.PostMessageW(h, WM_CLOSE, 0, 0)
            except Exception:
                pass
        try:
            import screen_overlay
            screen_overlay.clear_draw()
            screen_overlay.shutdown()
        except Exception:
            pass
        return {"ok": True}


def run_web_ui(cfg: dict[str, Any], config_path: str | None = None, *, on_start=None) -> int:
    """Launch the WebView2 floating bar. Returns process exit code.

    ``on_start(api, window)`` is an optional in-process test hook (not exposed to
    the page) called after the window is created and before ``webview.start``.
    """
    # WinForms calls SetProcessDPIAware (system DPI) on startup. It is too
    # late to request per-monitor physical coordinates after that call.
    from actions import _ensure_physical_pixels
    _ensure_physical_pixels()
    if on_start is None:
        # r23: only the long-running GUI takes the named mutex; CLI paths never
        # call run_web_ui and therefore never touch it. A second launch wakes
        # the existing window without stealing focus, then exits quietly.
        try:
            import single_instance
            first, detail = single_instance.acquire_gui_instance()
            if not first:
                found = single_instance.notify_existing_instance(WEB_TITLE)
                _error_log(f"single-instance: already running (woken={found})")
                return 0
            if detail and "unavailable" in detail:
                _error_log("single-instance: " + detail)
        except Exception as exc:  # noqa: BLE001
            _error_log(f"single-instance guard failed: {type(exc).__name__}: {exc}")
        if sys.platform == 'win32' and not set_app_identity():
            _error_log('Windows taskbar identity unavailable; using executable identity')
    try:
        import webview
    except Exception as exc:  # noqa: BLE001
        _error_log(f"pywebview import failed: {exc}")
        raise RuntimeError('无法加载 WebView2，请检查兼容版运行组件或使用原生版。') from exc
    index = WEB_DIR / "index.html"
    html = index.read_text(encoding="utf-8")
    ensure_data_dirs(cfg)
    api = DesktopWebApi(cfg, config_path=config_path or cfg.get("config_path"))
    sw, sh = _screen_size()
    init_w = max(520, min(sw - 40, int(round(CSS_WIDTH_DEFAULT * 1.25))))   # approx at 125% DPI; JS ready() refines
    init_h = 300
    init_x = max(8, (sw - init_w) // 2)
    init_y = max(8, sh - init_h - SCREEN_MARGIN_BOTTOM)
    try:
        window = webview.create_window(
            WEB_TITLE, html=html, js_api=api,
            width=CSS_WIDTH_DEFAULT, height=300,
            x=init_x, y=init_y,                      # visible immediately; JS ready() refines exact size/position
            frameless=True, transparent=False, on_top=True,
            resizable=False, easy_drag=False, text_select=True,
            min_size=(40, 32),              # r25: allow mini capsule; compact remains ~52 CSS
            focus=True, zoomable=False, confirm_close=False,
            background_color="#070912",
        )
    except Exception as exc:  # noqa: BLE001
        _error_log(f"create_window failed: {exc}")
        api._shutdown()
        raise RuntimeError('无法创建 WebView2 窗口。') from exc
    api.window = window
    if on_start is not None:
        try:
            on_start(api, window)
        except Exception as exc:  # noqa: BLE001
            _error_log(f"on_start failed: {type(exc).__name__}: {exc}")

    # 独立助手使用独立热键，避免与已有应用的默认热键冲突。
    # 测试钩子 on_start 存在时不注册，避免测试进程抢占用户真实全局热键。
    hotkey_thread = None
    if on_start is None and os.environ.get('DICTASCRIPT_NO_HOTKEY')!='1':
        try:
            import hotkeys as _hotkeys
            hk_combo = str(((cfg.get("hotkeys") or {}).get("voice_toggle")) or "ctrl+alt+d")
            hotkey_thread = _hotkeys.start_global_hotkey(hk_combo, api.hotkey_toggle_voice)
            if hotkey_thread is not None and getattr(hotkey_thread, "error", ""):
                _error_log("global hotkey: " + hotkey_thread.error)
        except Exception as exc:  # noqa: BLE001
            _error_log(f"global hotkey setup failed: {type(exc).__name__}: {exc}")
    def _on_closed() -> None:
        try:
            _error_log(f"window closed event busy={bool(api.state.get('busy'))} recording={bool(api.state.get('voice_recording'))}")
            api._shutdown()
        except Exception:
            pass

    try:
        try:
            window.events.closed += _on_closed
        except Exception:
            pass
        _error_log("run_web_ui: webview.start entering")
        webview.start(gui="cocoa" if sys.platform == "darwin" else "edgechromium", debug=False)
        _error_log("run_web_ui: webview.start returned normally")
    except Exception as exc:  # noqa: BLE001
        _error_log(f"webview.start failed: {type(exc).__name__}: {exc}")
        api._shutdown()
        return 1
    finally:
        try:
            if hotkey_thread is not None:
                hotkey_thread.stop()
        except Exception:
            pass
        try:
            import screen_overlay
            screen_overlay.shutdown()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="DictaScript 语音助手（现代 WebView2 浮窗）")
    ap.add_argument("--config", default="")
    args = ap.parse_args()
    _cfg = config_mod.load_config(args.config or None)
    raise SystemExit(run_web_ui(_cfg, config_path=args.config or _cfg.get("config_path")))
