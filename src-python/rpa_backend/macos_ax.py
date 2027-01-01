"""macOS 原生 Accessibility (AXUIElement) 与 Quartz CGEvent 桌面自动化后端。

仅在 macOS (sys.platform == "darwin") 下使用，为 rpa_backend.uia / windows / common 提供
与 Windows UIA / SendInput 对齐的原生实现，不改动任何 win32 路径。
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from typing import Any

from .platform_utils import IS_MACOS, run_osascript

ACCESSIBILITY_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
)

if IS_MACOS:
    try:
        import ApplicationServices as _AS  # type: ignore
        import Quartz as _Quartz  # type: ignore
    except Exception:  # noqa: BLE001
        _AS = None
        _Quartz = None
else:
    _AS = None
    _Quartz = None


class MacAXError(Exception):
    def __init__(self, code: str, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


# ---------- 辅助功能权限检测与引导 ----------
def is_accessibility_trusted() -> bool:
    """检查当前进程是否已获得 macOS 辅助功能（Accessibility）权限。"""
    if not IS_MACOS or _AS is None:
        return False
    try:
        return bool(_AS.AXIsProcessTrusted())
    except Exception:
        return False


def accessibility_permission_status() -> dict[str, Any]:
    """返回结构化的辅助功能权限状态与授权指引。"""
    trusted = is_accessibility_trusted()
    return {
        "platform": "darwin" if IS_MACOS else "other",
        "available": _AS is not None and _Quartz is not None,
        "trusted": trusted,
        "settingsUrl": ACCESSIBILITY_SETTINGS_URL,
        "instructions": (
            "已获得 macOS 辅助功能权限，可使用原生 AXUIElement 桌面自动化。"
            if trusted
            else (
                "需要 macOS 辅助功能权限：请打开「系统设置 → 隐私与安全性 → 辅助功能」，"
                "勾选 DictaScript（或运行它的终端 / Python）后重试。"
            )
        ),
    }


def open_accessibility_settings() -> dict[str, Any]:
    """打开 macOS「系统设置 → 隐私与安全性 → 辅助功能」页面。"""
    if not IS_MACOS:
        return {"ok": False, "error": "仅支持 macOS"}
    try:
        proc = subprocess.run(
            ["/usr/bin/open", ACCESSIBILITY_SETTINGS_URL],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return {"ok": proc.returncode == 0, "settingsUrl": ACCESSIBILITY_SETTINGS_URL}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "settingsUrl": ACCESSIBILITY_SETTINGS_URL}


def require_accessibility_trusted(feature: str = "macOS 桌面元素自动化") -> None:
    if not IS_MACOS:
        raise MacAXError("unsupported_platform", f"当前系统不支持 {feature}")
    if _AS is None or _Quartz is None:
        raise MacAXError(
            "driver_missing",
            "缺少 PyObjC 依赖，请安装 pyobjc-framework-ApplicationServices 与 pyobjc-framework-Quartz",
        )
    if not is_accessibility_trusted():
        raise MacAXError(
            "accessibility_permission_required",
            (
                f"{feature} 需要 macOS 辅助功能权限：请打开「系统设置 → 隐私与安全性 → 辅助功能」"
                f"（{ACCESSIBILITY_SETTINGS_URL}）勾选当前应用后重试。"
            ),
            data=accessibility_permission_status(),
        )


# ---------- Quartz CGEvent 键鼠注入 ----------
# 将 desktop_ops.py 使用的常见 Win32 VK 码映射为 macOS 虚拟键码
_WIN_VK_TO_MAC_KEYCODE: dict[int, int] = {
    0x08: 0x33,  # Backspace
    0x09: 0x30,  # Tab
    0x0D: 0x24,  # Return / Enter
    0x1B: 0x35,  # Escape
    0x20: 0x31,  # Space
    0x21: 0x74,  # PageUp
    0x22: 0x79,  # PageDown
    0x23: 0x77,  # End
    0x24: 0x73,  # Home
    0x25: 0x7B,  # Left
    0x26: 0x7E,  # Up
    0x27: 0x7C,  # Right
    0x28: 0x7D,  # Down
    0x2E: 0x75,  # Forward Delete
    # Digits 0-9
    0x30: 0x1D, 0x31: 0x12, 0x32: 0x13, 0x33: 0x14, 0x34: 0x15,
    0x35: 0x17, 0x36: 0x16, 0x37: 0x1A, 0x38: 0x1C, 0x39: 0x19,
    # Letters A-Z
    0x41: 0x00, 0x42: 0x0B, 0x43: 0x08, 0x44: 0x02, 0x45: 0x0E,
    0x46: 0x03, 0x47: 0x05, 0x48: 0x04, 0x49: 0x22, 0x4A: 0x26,
    0x4B: 0x28, 0x4C: 0x25, 0x4D: 0x2E, 0x4E: 0x2D, 0x4F: 0x1F,
    0x50: 0x23, 0x51: 0x0C, 0x52: 0x0F, 0x53: 0x01, 0x54: 0x11,
    0x55: 0x20, 0x56: 0x09, 0x57: 0x0D, 0x58: 0x07, 0x59: 0x10,
    0x5A: 0x06,
    # Function keys F1-F12
    0x70: 0x7A, 0x71: 0x78, 0x72: 0x63, 0x73: 0x76, 0x74: 0x60, 0x75: 0x61,
    0x76: 0x62, 0x77: 0x64, 0x78: 0x65, 0x79: 0x6D, 0x7A: 0x67, 0x7B: 0x6F,
}

_WIN_VK_TO_MAC_MODIFIER_FLAG: dict[int, int] = {}
if _Quartz is not None:
    _WIN_VK_TO_MAC_MODIFIER_FLAG = {
        0x10: _Quartz.kCGEventFlagMaskShift,      # Shift
        0x11: _Quartz.kCGEventFlagMaskControl,    # Control
        0x12: _Quartz.kCGEventFlagMaskAlternate,  # Alt / Option
        0x5B: _Quartz.kCGEventFlagMaskCommand,    # Win / Command
        0x5C: _Quartz.kCGEventFlagMaskCommand,
    }


def _cg_cursor_pos() -> tuple[float, float]:
    if _Quartz is None:
        return 0.0, 0.0
    evt = _Quartz.CGEventCreate(None)
    loc = _Quartz.CGEventGetLocation(evt)
    return float(loc.x), float(loc.y)


def cg_mouse_move(x: int, y: int) -> None:
    require_accessibility_trusted("macOS 鼠标移动")
    pt = (float(x), float(y))
    evt = _Quartz.CGEventCreateMouseEvent(
        None, _Quartz.kCGEventMouseMoved, pt, _Quartz.kCGMouseButtonLeft
    )
    _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, evt)
    time.sleep(0.01)


def _button_spec(button: str):
    b = str(button or "left").lower()
    if b == "right":
        return (_Quartz.kCGEventRightMouseDown, _Quartz.kCGEventRightMouseUp, _Quartz.kCGMouseButtonRight)
    if b == "middle":
        return (_Quartz.kCGEventOtherMouseDown, _Quartz.kCGEventOtherMouseUp, _Quartz.kCGMouseButtonCenter)
    return (_Quartz.kCGEventLeftMouseDown, _Quartz.kCGEventLeftMouseUp, _Quartz.kCGMouseButtonLeft)


def cg_mouse_down(button: str = "left", x: int | None = None, y: int | None = None) -> None:
    require_accessibility_trusted("macOS 鼠标按下")
    pt = (float(x), float(y)) if (x is not None and y is not None) else _cg_cursor_pos()
    down_t, _, btn = _button_spec(button)
    evt = _Quartz.CGEventCreateMouseEvent(None, down_t, pt, btn)
    _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, evt)


def cg_mouse_up(button: str = "left", x: int | None = None, y: int | None = None) -> None:
    require_accessibility_trusted("macOS 鼠标抬起")
    pt = (float(x), float(y)) if (x is not None and y is not None) else _cg_cursor_pos()
    _, up_t, btn = _button_spec(button)
    evt = _Quartz.CGEventCreateMouseEvent(None, up_t, pt, btn)
    _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, evt)


def cg_mouse_click(x: int, y: int, button: str = "left", click_count: int = 1, interval_ms: int = 60) -> None:
    require_accessibility_trusted("macOS 鼠标点击")
    pt = (float(x), float(y))
    down_t, up_t, btn = _button_spec(button)
    cg_mouse_move(int(x), int(y))
    time.sleep(0.02)
    count = max(1, int(click_count))
    for i in range(1, count + 1):
        d = _Quartz.CGEventCreateMouseEvent(None, down_t, pt, btn)
        _Quartz.CGEventSetIntegerValueField(d, _Quartz.kCGMouseEventClickState, i)
        u = _Quartz.CGEventCreateMouseEvent(None, up_t, pt, btn)
        _Quartz.CGEventSetIntegerValueField(u, _Quartz.kCGMouseEventClickState, i)
        _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, d)
        _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, u)
        if i < count:
            time.sleep(max(10, int(interval_ms)) / 1000.0)


def cg_mouse_wheel(delta: int, horizontal: bool = False) -> None:
    require_accessibility_trusted("macOS 鼠标滚轮")
    # Win32 delta 常用 120 为一格；转成 macOS 行数
    lines = int(round(delta / 40.0)) if abs(delta) >= 40 else (1 if delta > 0 else -1 if delta < 0 else 0)
    if lines == 0:
        return
    if horizontal:
        evt = _Quartz.CGEventCreateScrollWheelEvent(None, _Quartz.kCGScrollEventUnitLine, 2, 0, lines)
    else:
        evt = _Quartz.CGEventCreateScrollWheelEvent(None, _Quartz.kCGScrollEventUnitLine, 1, lines)
    _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, evt)


def cg_type_text(text: str, interval_ms: int = 0) -> None:
    require_accessibility_trusted("macOS 文本输入")
    for ch in str(text or ""):
        if ch == "\n":
            cg_press_vk(0x0D)
        elif ch == "\t":
            cg_press_vk(0x09)
        else:
            # 长度单位是 UTF-16 码元：emoji 与扩展区汉字占 2 个。
            units = len(ch.encode("utf-16-le", "surrogatepass")) // 2
            d = _Quartz.CGEventCreateKeyboardEvent(None, 0, True)
            _Quartz.CGEventKeyboardSetUnicodeString(d, units, ch)
            u = _Quartz.CGEventCreateKeyboardEvent(None, 0, False)
            _Quartz.CGEventKeyboardSetUnicodeString(u, units, ch)
            _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, d)
            _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, u)
        if interval_ms > 0:
            time.sleep(interval_ms / 1000.0)


def cg_press_vk(vk: int, hold_ms: int = 20) -> None:
    require_accessibility_trusted("macOS 按键")
    kc = _WIN_VK_TO_MAC_KEYCODE.get(int(vk))
    if kc is None:
        return
    d = _Quartz.CGEventCreateKeyboardEvent(None, kc, True)
    u = _Quartz.CGEventCreateKeyboardEvent(None, kc, False)
    _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, d)
    if hold_ms > 0:
        time.sleep(hold_ms / 1000.0)
    _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, u)


def cg_hotkey(vks: list[int], hold_ms: int = 30) -> None:
    require_accessibility_trusted("macOS 快捷键")
    flags = 0
    key_vks: list[int] = []
    for vk in vks:
        iv = int(vk)
        if iv in _WIN_VK_TO_MAC_MODIFIER_FLAG:
            flags |= _WIN_VK_TO_MAC_MODIFIER_FLAG[iv]
        else:
            key_vks.append(iv)
    for vk in key_vks:
        kc = _WIN_VK_TO_MAC_KEYCODE.get(vk)
        if kc is None:
            continue
        d = _Quartz.CGEventCreateKeyboardEvent(None, kc, True)
        u = _Quartz.CGEventCreateKeyboardEvent(None, kc, False)
        if flags:
            _Quartz.CGEventSetFlags(d, flags)
            _Quartz.CGEventSetFlags(u, flags)
        _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, d)
        if hold_ms > 0:
            time.sleep(hold_ms / 1000.0)
        _Quartz.CGEventPost(_Quartz.kCGHIDEventTap, u)


# ---------- AXUIElement 核心工具 ----------
_AX_ROLE_MAP = {
    "AXApplication": "Window",
    "AXWindow": "Window",
    "AXSheet": "Window",
    "AXDialog": "Window",
    "AXButton": "Button",
    "AXCheckBox": "CheckBox",
    "AXRadioButton": "RadioButton",
    "AXTextField": "Edit",
    "AXTextArea": "Edit",
    "AXComboBox": "ComboBox",
    "AXPopUpButton": "ComboBox",
    "AXMenuButton": "Button",
    "AXStaticText": "Text",
    "AXLink": "Hyperlink",
    "AXImage": "Image",
    "AXGroup": "Group",
    "AXScrollArea": "Pane",
    "AXSplitGroup": "Pane",
    "AXWebArea": "Document",
    "AXToolbar": "ToolBar",
    "AXTabGroup": "Tab",
    "AXList": "List",
    "AXOutline": "Tree",
    "AXTable": "Table",
    "AXRow": "DataItem",
    "AXCell": "DataItem",
    "AXMenuBar": "MenuBar",
    "AXMenuBarItem": "MenuItem",
    "AXMenu": "Menu",
    "AXMenuItem": "MenuItem",
    "AXSlider": "Slider",
    "AXProgressIndicator": "ProgressBar",
    "AXScrollBar": "ScrollBar",
}


def _ax_attr(el: Any, attr: str, default: Any = None) -> Any:
    if el is None or _AS is None:
        return default
    try:
        err, val = _AS.AXUIElementCopyAttributeValue(el, attr, None)
        if err == 0 and val is not None:
            return val
    except Exception:
        pass
    return default


def _ax_actions(el: Any) -> list[str]:
    if el is None or _AS is None:
        return []
    try:
        err, acts = _AS.AXUIElementCopyActionNames(el, None)
        if err == 0 and acts is not None:
            return [str(a) for a in acts]
    except Exception:
        pass
    return []


def _ax_is_settable(el: Any, attr: str) -> bool:
    if el is None or _AS is None:
        return False
    try:
        err, settable = _AS.AXUIElementIsAttributeSettable(el, attr, None)
        return err == 0 and bool(settable)
    except Exception:
        return False


def _ax_pid(el: Any) -> int:
    if el is None or _AS is None:
        return 0
    try:
        err, pid = _AS.AXUIElementGetPid(el, None)
        return int(pid) if err == 0 else 0
    except Exception:
        return 0


def _ax_bounds(el: Any) -> dict[str, int]:
    pos_val = _ax_attr(el, "AXPosition")
    sz_val = _ax_attr(el, "AXSize")
    x = y = w = h = 0
    try:
        if pos_val is not None:
            ok, pt = _AS.AXValueGetValue(pos_val, _AS.kAXValueCGPointType, None)
            if ok and pt is not None:
                x, y = int(round(pt.x)), int(round(pt.y))
        if sz_val is not None:
            ok, sz = _AS.AXValueGetValue(sz_val, _AS.kAXValueCGSizeType, None)
            if ok and sz is not None:
                w, h = int(round(sz.width)), int(round(sz.height))
    except Exception:
        pass
    return {"x": x, "y": y, "width": max(0, w), "height": max(0, h)}


def _ax_role(el: Any) -> str:
    return str(_ax_attr(el, "AXRole", "") or "")


def _ax_subrole(el: Any) -> str:
    return str(_ax_attr(el, "AXSubrole", "") or "")


def _ax_control_type(el: Any) -> str:
    role = _ax_role(el)
    if role in _AX_ROLE_MAP:
        return _AX_ROLE_MAP[role]
    return role[2:] if role.startswith("AX") else (role or "Custom")


def _ax_name(el: Any) -> str:
    for attr in ("AXTitle", "AXDescription", "AXHelp"):
        v = _ax_attr(el, attr)
        if v is not None and str(v).strip():
            return str(v)
    role = _ax_role(el)
    if role in ("AXStaticText", "AXMenuItem", "AXButton"):
        v = _ax_attr(el, "AXValue")
        if isinstance(v, str) and v.strip():
            return v
    return ""


def _ax_identifier(el: Any) -> str:
    v = _ax_attr(el, "AXIdentifier")
    return str(v) if v is not None else ""


_AX_PASSWORD_NAME_HINTS = re.compile(
    r"(?:(?<![a-z])(?:password|passwd|passcode|passphrase|secret|pwd|otp)(?![a-z])"
    r"|\bpin(?:\s*(?:code|number))?\b"
    r"|\b(?:auth|access|api|bearer|refresh|session|security|secret|personal|oauth|login|verify|verification|private|csrf)[ _-]*token\b"
    r"|\btoken\b(?!\s*(?:count|limit|usage|budget|length|size|rate|cost|price|per|s\b))"
    r"|密码|口令|密钥|验证码)",
    re.IGNORECASE,
)


def _ax_is_password(el: Any) -> bool:
    """Central password-field detection (metadata only, never reads AXValue).

    Same rules as desktop-agent/macos_ax.py: subrole/role containing
    Secure/Password, or placeholder/help/description/title hints.
    """
    try:
        subrole = _ax_subrole(el)
        role = _ax_role(el)
        if "Secure" in subrole or "Password" in subrole:
            return True
        if "Secure" in role or "Password" in role:
            return True
        for attr in ("AXPlaceholderValue", "AXHelp", "AXDescription", "AXTitle"):
            text = _ax_attr(el, attr)
            if isinstance(text, str) and _AX_PASSWORD_NAME_HINTS.search(text):
                return True
    except Exception:
        # Detection failure must not turn a secret field into a readable one.
        return True
    return False


def _ax_children(el: Any) -> list[Any]:
    ch = _ax_attr(el, "AXChildren")
    if ch is None:
        return []
    try:
        return list(ch)
    except Exception:
        return []


def _ax_patterns(el: Any) -> list[str]:
    pats: list[str] = []
    acts = set(_ax_actions(el))
    role = _ax_role(el)
    if "AXPress" in acts:
        pats.append("Invoke")
    if _ax_is_settable(el, "AXValue") or role in ("AXTextField", "AXTextArea", "AXComboBox"):
        pats.append("Value")
    if role in ("AXCheckBox", "AXRadioButton"):
        pats.append("Toggle")
    if _ax_attr(el, "AXSelected") is not None:
        pats.append("SelectionItem")
    if _ax_attr(el, "AXExpanded") is not None or "AXShowMenu" in acts:
        pats.append("ExpandCollapse")
    return pats


def _ax_info(el: Any, with_patterns: bool = True, hwnd: int = 0) -> dict[str, Any]:
    role = _ax_role(el)
    subrole = _ax_subrole(el)
    cls = f"{role}:{subrole}" if subrole else role
    bounds = _ax_bounds(el)
    enabled = _ax_attr(el, "AXEnabled")
    data: dict[str, Any] = {
        "controlType": _ax_control_type(el),
        "name": _ax_name(el),
        "automationId": _ax_identifier(el),
        "className": cls,
        "bounds": bounds,
        "enabled": True if enabled is None else bool(enabled),
        "offscreen": bounds["width"] <= 0 or bounds["height"] <= 0,
        "hwnd": int(hwnd),
        "processId": _ax_pid(el),
        "isPassword": _ax_is_password(el),
    }
    if with_patterns:
        data["patterns"] = _ax_patterns(el)
    return data


def _path_level(el: Any, index: int) -> dict[str, Any]:
    role = _ax_role(el)
    subrole = _ax_subrole(el)
    return {
        "controlType": _ax_control_type(el),
        "name": _ax_name(el),
        "automationId": _ax_identifier(el),
        "className": f"{role}:{subrole}" if subrole else role,
        "index": int(index),
    }


def _pid_from_hwnd(hwnd: int) -> int:
    """Resolve the owning pid of a CGWindowNumber from the live window list.

    No synthetic hwnd math: returns 0 when the window is not in the live list.
    """
    h = int(hwnd or 0)
    if h <= 0 or not IS_MACOS or _Quartz is None:
        return 0
    try:
        from . import windows as win_mod
        info = win_mod.get_window_info(h)
        return int(info.get("pid") or 0) if info else 0
    except Exception:
        return 0


def _list_windows_macos(include_minimized: bool = True) -> list[dict[str, Any]]:
    """Enumerate macOS windows via Quartz CGWindowListCopyWindowInfo."""
    if not IS_MACOS or _Quartz is None:
        return []
    try:
        opts = (
            _Quartz.kCGWindowListExcludeDesktopElements
            if include_minimized
            else (_Quartz.kCGWindowListOptionOnScreenOnly | _Quartz.kCGWindowListExcludeDesktopElements)
        )
        raw = _Quartz.CGWindowListCopyWindowInfo(opts, _Quartz.kCGNullWindowID) or []
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        try:
            if int(item.get("kCGWindowLayer", 0) or 0) != 0:
                continue
            hwnd = int(item.get("kCGWindowNumber", 0) or 0)
            if not hwnd:
                continue
            bounds = item.get("kCGWindowBounds") or {}
            x = int(round(float(bounds.get("X", 0) or 0)))
            y = int(round(float(bounds.get("Y", 0) or 0)))
            w = int(round(float(bounds.get("Width", 0) or 0)))
            h = int(round(float(bounds.get("Height", 0) or 0)))
            if w <= 0 or h <= 0:
                continue
            onscreen = bool(item.get("kCGWindowIsOnscreen", False))
            alpha = float(item.get("kCGWindowAlpha", 1.0) or 0.0)
            if alpha <= 0 and not include_minimized:
                continue
            if not include_minimized and not onscreen:
                continue
            out.append({
                "hwnd": hwnd,
                "pid": int(item.get("kCGWindowOwnerPID", 0) or 0),
                "process": str(item.get("kCGWindowOwnerName", "") or ""),
                "title": str(item.get("kCGWindowName", "") or ""),
                "rect": [x, y, x + w, y + h],
                "visible": onscreen,
                "minimized": not onscreen,
            })
        except Exception:
            continue
    return out


def _ax_focused_window_number(pid: int) -> int:
    """CGWindowNumber of the app's focused (or main) AX window, or 0."""
    if pid <= 0 or _AS is None:
        return 0
    try:
        app_el = _AS.AXUIElementCreateApplication(int(pid))
        for attr in ("AXFocusedWindow", "AXMainWindow"):
            win = _ax_attr(app_el, attr)
            if win is None:
                continue
            num = _ax_attr(win, "AXWindowNumber")
            try:
                if num is not None and int(num) > 0:
                    return int(num)
            except Exception:
                continue
    except Exception:
        return 0
    return 0


def foreground_window_macos() -> dict[str, Any] | None:
    """Return the frontmost application's focused/front window on macOS.

    1. Ask the frontmost app for AXFocusedWindow / AXMainWindow and map it to
       its CGWindowNumber (exact window identity).
    2. Otherwise take the first on-screen layer-0 CGWindow owned by the
       frontmost pid; CGWindowListCopyWindowInfo is ordered front-to-back.
    Never picks "the largest window". Returns None when no window can be
    reliably identified.
    """
    if not IS_MACOS or _Quartz is None:
        return None
    front_pid = 0
    try:
        from AppKit import NSWorkspace  # type: ignore
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        front_pid = int(front.processIdentifier()) if front is not None else 0
    except Exception:
        front_pid = 0
    wins = _list_windows_macos(include_minimized=False)
    if front_pid:
        cands = [w for w in wins if int(w.get("pid") or 0) == front_pid]
        if not cands:
            return None
        focused = _ax_focused_window_number(front_pid)
        if focused:
            for w in cands:
                if int(w.get("hwnd") or 0) == focused:
                    return w
        return cands[0]
    return wins[0] if wins else None


def _window_desc_from_ax(ax_win: Any, hwnd: int = 0) -> dict[str, Any]:
    pid = _ax_pid(ax_win)
    title = _ax_name(ax_win)
    pname = ""
    if pid > 0:
        try:
            app_el = _AS.AXUIElementCreateApplication(pid)
            pname = str(_ax_attr(app_el, "AXTitle", "") or "")
        except Exception:
            pass
    eff_hwnd = int(hwnd) if hwnd else 0
    return {
        "hwnd": eff_hwnd,
        "title": title,
        "className": pname or _ax_role(ax_win),
        "processName": pname,
        "pid": pid,
        "bounds": _ax_bounds(ax_win),
        "topControlType": _ax_control_type(ax_win),
        "topName": title,
        "topClassName": _ax_role(ax_win),
    }


def _ax_window_matches_hwnd(ax_win: Any, hwnd: int, win_info: dict[str, Any] | None) -> bool:
    """Check whether an AXWindow corresponds to the CGWindowNumber."""
    if ax_win is None:
        return False
    # AXWindows carry AXWindowNumber on recent macOS.
    num = _ax_attr(ax_win, "AXWindowNumber")
    if num is not None:
        try:
            if int(num) == int(hwnd):
                return True
        except Exception:
            pass
        return False
    # Fallback: title + bounds (only when title is non-empty and matches, or
    # bounds match when the CGWindow has no title).
    if not win_info:
        return False
    target_title = str(win_info.get("title") or "")
    rect = win_info.get("rect") or [0, 0, 0, 0]
    try:
        rl, rt, rr, rb = [int(v) for v in rect]
    except Exception:
        return False
    if target_title and _ax_name(ax_win) != target_title:
        return False
    b = _ax_bounds(ax_win)
    if b["width"] <= 0 or b["height"] <= 0:
        return False
    return abs(b["x"] - rl) <= 8 and abs(b["y"] - rt) <= 8 and abs((b["x"] + b["width"]) - rr) <= 8 and abs((b["y"] + b["height"]) - rb) <= 8


def _ax_window_for_hwnd(hwnd: int) -> tuple[Any, dict[str, Any]]:
    """Resolve an AXWindow for a CGWindowNumber. Fail-closed (never guesses)."""
    require_accessibility_trusted("macOS 窗口元素树访问")
    from . import windows as win_mod

    win_info: dict[str, Any] | None = None
    try:
        win_info = win_mod.get_window_info(int(hwnd))
    except Exception:
        win_info = None
    if win_info is None:
        # Stale/unknown hwnd: never fall back to the foreground app or another window.
        raise MacAXError("window_not_found", f"窗口已不存在（hwnd={hwnd}）")

    pid = int(win_info.get("pid") or 0)
    if pid <= 0:
        raise MacAXError("window_not_found", f"无效的窗口句柄（hwnd={hwnd}）")
    app_el = _AS.AXUIElementCreateApplication(pid)
    wins = _ax_attr(app_el, "AXWindows") or []
    wins = list(wins)
    chosen = None
    for w in wins:
        if _ax_window_matches_hwnd(w, int(hwnd), win_info):
            chosen = w
            break
    if chosen is None:
        raise MacAXError("window_not_found", f"无法唯一确定 hwnd={hwnd} 对应的 AXWindow")
    desc = dict(win_info)
    desc.setdefault("topControlType", _ax_control_type(chosen))
    desc.setdefault("topName", _ax_name(chosen))
    desc.setdefault("topClassName", _ax_role(chosen))
    return chosen, desc


def _climb_to_window(el: Any) -> list[Any]:
    chain = [el]
    cur = el
    for _ in range(40):
        role = _ax_role(cur)
        if role in ("AXWindow", "AXSheet", "AXDialog"):
            break
        parent = _ax_attr(cur, "AXParent")
        if parent is None:
            break
        if _ax_role(parent) == "AXApplication":
            break
        chain.append(parent)
        cur = parent
    chain.reverse()
    return chain


def _index_of_child(parent: Any, child: Any) -> int:
    c_role = _ax_role(child)
    c_name = _ax_name(child)
    c_id = _ax_identifier(child)
    c_bounds = _ax_bounds(child)
    for i, item in enumerate(_ax_children(parent)):
        if item == child:
            return i
        if _ax_role(item) == c_role and _ax_name(item) == c_name and _ax_identifier(item) == c_id:
            if _ax_bounds(item) == c_bounds:
                return i
    return -1


def descriptor_of(el: Any) -> dict[str, Any]:
    chain = _climb_to_window(el)
    top = chain[0]
    win_desc = _window_desc_from_ax(top)
    path: list[dict[str, Any]] = []
    parent = top
    for node in chain[1:]:
        idx = _index_of_child(parent, node)
        path.append(_path_level(node, idx))
        parent = node
    return {"window": win_desc, "path": path}


def _level_matches(el: Any, level: dict[str, Any], ignore_name: bool = False) -> bool:
    want_ct = str(level.get("controlType") or "")
    if want_ct and _ax_control_type(el) != want_ct:
        return False
    want_aid = str(level.get("automationId") or "")
    if want_aid and _ax_identifier(el) != want_aid:
        return False
    want_name = str(level.get("name") or "")
    if want_name and not ignore_name and _ax_name(el) != want_name:
        return False
    want_cls = str(level.get("className") or "")
    if want_cls:
        role = _ax_role(el)
        sub = _ax_subrole(el)
        cls = f"{role}:{sub}" if sub else role
        if want_cls not in (cls, role):
            return False
    return bool(want_ct or want_aid or want_name or want_cls)


def _resolve_element(description: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
    require_accessibility_trusted("macOS 桌面元素定位")
    desc = description or {}
    win_meta = desc.get("window") or {}
    hwnd = int(win_meta.get("hwnd") or 0)
    if not hwnd:
        # No hwnd in the descriptor: resolve the window through the live window
        # list by title/process (never via synthetic pid arithmetic).
        from . import windows as win_mod
        matches = win_mod.find_windows(
            title_contains=str(win_meta.get("title") or ""),
            process_name_filter=str(win_meta.get("processName") or ""),
        )
        if matches:
            hwnd = int(matches[0]["hwnd"])
    if not hwnd:
        raise MacAXError("window_not_found", "无法确定目标窗口（缺少有效 hwnd）")
    ax_win, win_info = _ax_window_for_hwnd(hwnd)
    path = list(desc.get("path") or [])
    if not path:
        return ax_win, ax_win, win_info

    cur = ax_win
    strict = bool(desc.get("strict"))
    for level in path:
        children = _ax_children(cur)
        idx = int(level.get("index", -1))
        nxt = None
        if 0 <= idx < len(children) and _level_matches(children[idx], level):
            nxt = children[idx]
        if nxt is None:
            for ch in children:
                if _level_matches(ch, level):
                    nxt = ch
                    break
        if nxt is None and not strict:
            for ch in children:
                if _level_matches(ch, level, ignore_name=True):
                    nxt = ch
                    break
        if nxt is None:
            raise MacAXError(
                "element_not_found",
                f"未找到目标控件：{level.get('controlType') or ''} {level.get('name') or ''}".strip(),
            )
        cur = nxt
    return cur, ax_win, win_info


def _locator_matches(el: Any, locator: dict[str, Any]) -> bool:
    ct = locator.get("controlType")
    if ct and _ax_control_type(el).lower() != str(ct).lower():
        return False
    aid = locator.get("automationId")
    if aid is not None and str(aid) != "" and _ax_identifier(el) != str(aid):
        return False
    cls = locator.get("className")
    if cls:
        role = _ax_role(el)
        sub = _ax_subrole(el)
        full = f"{role}:{sub}" if sub else role
        if str(cls).lower() not in (role.lower(), full.lower()):
            return False
    name = locator.get("name")
    if name is not None and str(name) != "" and _ax_name(el) != str(name):
        return False
    contains = locator.get("nameContains")
    if contains is not None and str(contains) != "":
        if str(contains).lower() not in _ax_name(el).lower():
            return False
    return True


def _activate_app(pid: int) -> None:
    if pid <= 0:
        return
    run_osascript(
        f'tell application "System Events" to set frontmost of (first application process whose unix id is {int(pid)}) to true',
        timeout=4,
    )


def _activate_target_window(win_info: dict[str, Any], pid: int) -> None:
    """Activate the element's own window and verify it is really in front.

    Uses windows.activate (app activation + AXRaise of the exact window) and
    honours ``activated: False`` by raising, so callers never continue acting
    on a window that is not in front. Falls back to app-level activation only
    when the window number is unknown.
    """
    hwnd = int((win_info or {}).get("hwnd") or 0)
    if hwnd <= 0:
        _activate_app(int(pid))
        return
    from . import windows as win_mod
    try:
        res = win_mod.activate(hwnd)
    except Exception as exc:  # noqa: BLE001
        raise MacAXError("activate_failed", f"激活目标窗口失败（{type(exc).__name__}）") from exc
    if isinstance(res, dict) and res.get("activated") is False:
        raise MacAXError("not_frontmost", "未能确认目标窗口已到前台，已停止控件操作")


# ---------- 与 rpa_backend.uia 对齐的公开接口 ----------
def focused() -> dict[str, Any]:
    require_accessibility_trusted("获取当前焦点控件")
    sys_wide = _AS.AXUIElementCreateSystemWide()
    el = _ax_attr(sys_wide, "AXFocusedUIElement")
    if el is None:
        raise MacAXError("element_not_found", "当前没有可读取的焦点控件")
    desc = descriptor_of(el)
    return {"descriptor": desc, "info": _ax_info(el, with_patterns=True, hwnd=desc["window"]["hwnd"])}


def tree(
    hwnd: int,
    max_depth: int = 4,
    max_children: int = 40,
    max_nodes: int = 600,
    with_patterns: bool = False,
) -> dict[str, Any]:
    ax_win, win_info = _ax_window_for_hwnd(int(hwnd))
    max_depth = max(0, min(10, int(max_depth)))
    max_children = max(1, min(200, int(max_children)))
    budget = {"count": 0, "max": max(10, min(3000, int(max_nodes)))}

    def walk(el: Any, depth: int, path: list[dict[str, Any]]) -> dict[str, Any]:
        budget["count"] += 1
        node = _ax_info(el, with_patterns=with_patterns, hwnd=int(hwnd))
        node["path"] = path
        node["children"] = []
        if depth >= max_depth or budget["count"] >= budget["max"]:
            return node
        for idx, ch in enumerate(_ax_children(el)[:max_children]):
            if budget["count"] >= budget["max"]:
                break
            node["children"].append(walk(ch, depth + 1, path + [_path_level(ch, idx)]))
        return node

    root = walk(ax_win, 0, [])
    return {
        "window": win_info,
        "root": root,
        "truncated": budget["count"] >= budget["max"],
        "nodeCount": budget["count"],
    }


def find(
    hwnd: int,
    locator: dict[str, Any],
    max_depth: int = 8,
    limit: int = 10,
    max_nodes: int = 3000,
) -> dict[str, Any]:
    if not isinstance(locator, dict):
        raise MacAXError("invalid_args", "locator 必须是对象")
    ax_win, win_info = _ax_window_for_hwnd(int(hwnd))
    max_depth = max(0, min(14, int(max_depth)))
    limit = max(1, min(200, int(limit)))
    budget = max(50, int(max_nodes))
    scanned = {"n": 0}
    matches: list[dict[str, Any]] = []

    def walk(el: Any, path: list[dict[str, Any]], depth: int) -> None:
        if len(matches) >= limit or scanned["n"] >= budget:
            return
        scanned["n"] += 1
        if path and _locator_matches(el, locator):
            matches.append(
                {
                    "descriptor": {"window": win_info, "path": path},
                    "info": _ax_info(el, with_patterns=True, hwnd=int(hwnd)),
                }
            )
            if len(matches) >= limit:
                return
        if depth >= max_depth:
            return
        for idx, ch in enumerate(_ax_children(el)):
            if len(matches) >= limit or scanned["n"] >= budget:
                break
            walk(ch, path + [_path_level(ch, idx)], depth + 1)

    walk(ax_win, [], 0)
    index = locator.get("index")
    if index is not None:
        try:
            n = int(index)
        except Exception:
            n = 1
        chosen = matches[n - 1] if 1 <= n <= len(matches) else None
        return {"found": chosen is not None, "matches": [chosen] if chosen else [], "scanned": scanned["n"], "total": len(matches)}
    return {"found": bool(matches), "matches": matches, "scanned": scanned["n"], "total": len(matches)}


def at_point(x: int, y: int) -> dict[str, Any]:
    require_accessibility_trusted("macOS 坐标拾取元素")
    sys_wide = _AS.AXUIElementCreateSystemWide()
    err, el = _AS.AXUIElementCopyElementAtPosition(sys_wide, float(x), float(y), None)
    if err != 0 or el is None:
        raise MacAXError("element_not_found", f"坐标 ({x}, {y}) 处未找到可访问的 macOS 控件（err={err}）")
    desc = descriptor_of(el)
    return {
        "descriptor": desc,
        "info": _ax_info(el, with_patterns=True, hwnd=desc["window"]["hwnd"]),
        "window": desc["window"],
    }


def pick_at_cursor(delay_ms: int = 3000, prompt: str = "") -> dict[str, Any]:
    require_accessibility_trusted("macOS 光标拾取")
    wait_s = max(0.0, min(15.0, float(delay_ms or 0) / 1000.0))
    if wait_s > 0:
        time.sleep(wait_s)
    cx, cy = _cg_cursor_pos()
    hit = at_point(int(round(cx)), int(round(cy)))
    hit["cursor"] = {"x": int(round(cx)), "y": int(round(cy))}
    return hit


def click(
    description: dict[str, Any] | None = None,
    x: int | None = None,
    y: int | None = None,
    button: str = "left",
    click_count: int = 1,
    mode: str = "auto",
    activate: bool = True,
) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件点击")
    if description is None and x is not None and y is not None:
        cg_mouse_click(int(x), int(y), button=button, click_count=click_count)
        return {"ok": True, "method": "mouse", "x": int(x), "y": int(y), "controlType": ""}
    el, _, win_info = _resolve_element(description or {})
    if activate:
        _activate_target_window(win_info, int(win_info.get("pid") or _ax_pid(el)))
    ctype = _ax_control_type(el)
    bounds = _ax_bounds(el)
    cx = bounds["x"] + bounds["width"] // 2
    cy = bounds["y"] + bounds["height"] // 2

    if mode in ("auto", "invoke") and str(button).lower() == "left" and int(click_count) == 1:
        if "AXPress" in _ax_actions(el):
            err = _AS.AXUIElementPerformAction(el, "AXPress")
            if err == 0:
                return {"ok": True, "method": "invoke", "x": cx, "y": cy, "controlType": ctype}
            if mode == "invoke":
                raise MacAXError("action_failed", f"AXPress 执行失败（err={err}）")

    if bounds["width"] <= 0 or bounds["height"] <= 0:
        raise MacAXError("element_offscreen", "目标控件尺寸为 0，无法用鼠标点击")
    cg_mouse_click(cx, cy, button=button, click_count=click_count)
    return {"ok": True, "method": "mouse", "x": cx, "y": cy, "controlType": ctype}


def set_value(
    description: dict[str, Any],
    text: str,
    mode: str = "auto",
    clear: bool = True,
    activate: bool = True,
) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件文本写入")
    el, _, win_info = _resolve_element(description or {})
    if activate:
        _activate_target_window(win_info, int(win_info.get("pid") or _ax_pid(el)))
    val_str = str(text or "")
    is_pwd = _ax_is_password(el)

    if mode in ("auto", "value") and _ax_is_settable(el, "AXValue"):
        err = _AS.AXUIElementSetAttributeValue(el, "AXValue", val_str)
        if err == 0:
            rb = "" if is_pwd else str(_ax_attr(el, "AXValue", "") or "")
            # 密码框无法回读：不能声称 value_matched。
            matched = (not is_pwd) and bool((not clear and rb == val_str) or rb.rstrip("\r") == val_str.rstrip("\r\n"))
            return {"ok": True, "method": "value", "readback": rb,
                    "value_matched": bool(matched), "is_password": bool(is_pwd)}
        if mode == "value":
            raise MacAXError("action_failed", f"设置 AXValue 失败（err={err}）")

    # 回退：键盘输入前必须先激活并核实目标窗口在前台，否则绝不盲发按键
    # （盲按键会落到其它窗口上）。
    target_hwnd = int(win_info.get("hwnd") or 0)
    target_pid = int(win_info.get("pid") or _ax_pid(el))
    if target_pid > 0 and target_hwnd <= 0:
        # Resolve the CGWindowNumber for this pid from the live window list.
        try:
            from . import windows as win_mod
            for w in win_mod.list_windows(include_untitled=True):
                if int(w.get("pid") or 0) == target_pid:
                    target_hwnd = int(w.get("hwnd") or 0)
                    break
        except Exception:
            target_hwnd = 0
    if activate:
        _activate_target_window({"hwnd": target_hwnd}, target_pid)
    if target_hwnd <= 0:
        raise MacAXError("element_offscreen", "无法确认目标窗口，拒绝盲发键盘输入")
    front_ok = False
    deadline = time.time() + 0.6
    while time.time() < deadline:
        fg = foreground_window_macos()
        if fg and int(fg.get("hwnd") or 0) == target_hwnd:
            front_ok = True
            break
        time.sleep(0.05)
    if not front_ok:
        raise MacAXError("not_frontmost", "目标窗口不在前台，拒绝盲发键盘输入")

    _AS.AXUIElementSetAttributeValue(el, "AXFocused", True)
    bounds = _ax_bounds(el)
    if bounds["width"] > 0 and bounds["height"] > 0:
        cg_mouse_click(bounds["x"] + bounds["width"] // 2, bounds["y"] + bounds["height"] // 2)
    if clear:
        cg_hotkey([0x5B, 0x41])  # Cmd+A
        cg_press_vk(0x08)        # Backspace
    cg_type_text(val_str)
    rb = "" if is_pwd else str(_ax_attr(el, "AXValue", "") or "")
    matched = (not is_pwd) and rb.rstrip("\r") == val_str.rstrip("\r\n")
    return {"ok": True, "method": "keys", "readback": rb, "value_matched": bool(matched),
            "is_password": bool(is_pwd)}


def get_text(description: dict[str, Any], mode: str = "auto", max_length: int = 20000) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件文本读取")
    el, _, _ = _resolve_element(description or {})
    if _ax_is_password(el):
        return {"text": "", "source": "password_redacted"}
    limit = max(1, int(max_length or 20000))
    if mode == "name":
        return {"text": _ax_name(el)[:limit], "source": "name"}
    val = _ax_attr(el, "AXValue")
    if mode == "value":
        return {"text": (str(val) if val is not None else "")[:limit], "source": "value"}
    if isinstance(val, str) and val != "":
        return {"text": val[:limit], "source": "value"}
    return {"text": _ax_name(el)[:limit], "source": "name"}


def get_attribute(description: dict[str, Any]) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件属性读取")
    el, _, win_info = _resolve_element(description or {})
    data = _ax_info(el, with_patterns=True, hwnd=int(win_info.get("hwnd") or 0))
    if not data["isPassword"]:
        val = _ax_attr(el, "AXValue")
        if isinstance(val, (str, int, float, bool)):
            data["value"] = val
    data["actions"] = _ax_actions(el)
    return data


def focus(description: dict[str, Any], activate: bool = True) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件聚焦")
    el, _, win_info = _resolve_element(description or {})
    if activate:
        _activate_target_window(win_info, int(win_info.get("pid") or _ax_pid(el)))
    err = _AS.AXUIElementSetAttributeValue(el, "AXFocused", True)
    return {"ok": err == 0}


def inspect_existing(description: dict[str, Any], state: str = "exists") -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件存在性检测")
    want = str(state or "exists").lower()
    try:
        el, _, win_info = _resolve_element(description or {})
        inf = _ax_info(el, with_patterns=True, hwnd=int(win_info.get("hwnd") or 0))
        visible = not inf["offscreen"]
        if want == "visible":
            matched = visible
        elif want == "absent":
            matched = False
        elif want == "enabled":
            matched = bool(inf["enabled"])
        else:
            matched = True
        return {"matched": matched, "exists": True, "visible": visible, "info": inf}
    except MacAXError as exc:
        if want == "absent":
            return {"matched": True, "exists": False, "visible": False}
        return {"matched": False, "exists": False, "visible": False, "error": exc.message}


def wait_element(
    description: dict[str, Any],
    timeout_sec: float = 5.0,
    interval_ms: int = 250,
    state: str = "exists",
) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件等待")
    started = time.time()
    deadline = started + max(0.05, float(timeout_sec or 5.0))
    step = max(0.05, float(interval_ms or 250) / 1000.0)
    last_info = None
    last_error = ""
    exists = False
    visible = False
    while True:
        res = inspect_existing(description, state=state)
        exists = bool(res.get("exists"))
        visible = bool(res.get("visible"))
        last_info = res.get("info")
        last_error = str(res.get("error") or "")
        if res.get("matched"):
            return {
                "found": True,
                "elapsedMs": int((time.time() - started) * 1000),
                "exists": exists,
                "visible": visible,
                "info": last_info,
            }
        if time.time() >= deadline:
            return {
                "found": False,
                "elapsedMs": int((time.time() - started) * 1000),
                "exists": exists,
                "visible": visible,
                "info": last_info,
                "error": last_error or f"等待超时：{state}",
            }
        time.sleep(step)


def pattern_action(description: dict[str, Any], action: str, activate: bool = True) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件模式动作")
    el, _, win_info = _resolve_element(description or {})
    if activate:
        _activate_target_window(win_info, int(win_info.get("pid") or _ax_pid(el)))
    act = str(action or "").lower()
    if act in ("invoke", "press", "select"):
        err = _AS.AXUIElementPerformAction(el, "AXPress")
        if err != 0:
            raise MacAXError("action_failed", f"AXPress 失败（err={err}）")
        return {"ok": True, "action": act}
    if act == "toggle":
        err = _AS.AXUIElementPerformAction(el, "AXPress")
        if err != 0:
            raise MacAXError("action_failed", f"toggle/AXPress 失败（err={err}）")
        v = _ax_attr(el, "AXValue")
        st = {0: "off", 1: "on", 2: "indeterminate"}.get(int(v), str(v)) if isinstance(v, (int, bool)) else str(v or "")
        return {"ok": True, "action": act, "state": st}
    if act in ("expand", "collapse"):
        want = act == "expand"
        if _ax_is_settable(el, "AXExpanded"):
            err = _AS.AXUIElementSetAttributeValue(el, "AXExpanded", want)
            if err == 0:
                return {"ok": True, "action": act, "state": "expanded" if want else "collapsed"}
        err = _AS.AXUIElementPerformAction(el, "AXPress")
        if err != 0:
            raise MacAXError("action_failed", f"{act} 失败（err={err}）")
        return {"ok": True, "action": act}
    raise MacAXError("invalid_args", f"不支持的模式动作：{action}")


def screenshot(
    description: dict[str, Any] | None = None,
    hwnd: int | None = None,
    save_path: str = "",
) -> dict[str, Any]:
    require_accessibility_trusted("macOS 控件截图")
    if description:
        el, _, _ = _resolve_element(description)
        bounds = _ax_bounds(el)
    elif hwnd:
        ax_win, _ = _ax_window_for_hwnd(int(hwnd))
        bounds = _ax_bounds(ax_win)
    else:
        raise MacAXError("invalid_args", "screenshot 需要提供 element 或 hwnd")
    if bounds["width"] <= 0 or bounds["height"] <= 0:
        raise MacAXError("element_offscreen", "目标区域尺寸无效，无法截图")
    out = str(save_path or "").strip()
    if not out:
        fd, out = tempfile.mkstemp(prefix="dictascript_ax_", suffix=".png")
        os.close(fd)
    else:
        parent = os.path.dirname(os.path.abspath(out))
        if parent:
            os.makedirs(parent, exist_ok=True)
    rect = f"{bounds['x']},{bounds['y']},{bounds['width']},{bounds['height']}"
    proc = subprocess.run(["/usr/sbin/screencapture", "-x", "-R", rect, out], capture_output=True, timeout=10)
    if proc.returncode != 0 or not os.path.isfile(out):
        raise MacAXError("screenshot_failed", f"screencapture 失败：{proc.stderr.decode('utf-8', 'replace')}")
    return {"path": out, "width": bounds["width"], "height": bounds["height"], "bounds": bounds}


# ---------- 窗口操控（供 windows.py 在 macOS 调用） ----------
def ax_minimize_window(hwnd: int) -> dict[str, Any]:
    ax_win, info = _ax_window_for_hwnd(int(hwnd))
    err = _AS.AXUIElementSetAttributeValue(ax_win, "AXMinimized", True)
    return {"hwnd": int(hwnd), "minimized": err == 0, "title": info.get("title", "")}


def ax_maximize_window(hwnd: int) -> dict[str, Any]:
    ax_win, info = _ax_window_for_hwnd(int(hwnd))
    zoom_btn = _ax_attr(ax_win, "AXZoomButton")
    if zoom_btn is not None:
        err = _AS.AXUIElementPerformAction(zoom_btn, "AXPress")
        if err == 0:
            return {"hwnd": int(hwnd), "maximized": True, "title": info.get("title", "")}
    # 回退：调整到主屏幕尺寸
    main_id = _Quartz.CGMainDisplayID()
    rect = _Quartz.CGDisplayBounds(main_id)
    return ax_move_resize_window(int(hwnd), int(rect.origin.x), int(rect.origin.y), int(rect.size.width), int(rect.size.height))


def ax_close_window(hwnd: int) -> dict[str, Any]:
    ax_win, info = _ax_window_for_hwnd(int(hwnd))
    close_btn = _ax_attr(ax_win, "AXCloseButton")
    if close_btn is None:
        raise MacAXError("action_failed", f"窗口 {hwnd} 没有可点击的 AXCloseButton")
    err = _AS.AXUIElementPerformAction(close_btn, "AXPress")
    return {"hwnd": int(hwnd), "closed": err == 0, "title": info.get("title", "")}


def ax_move_resize_window(hwnd: int, x: int, y: int, width: int, height: int) -> dict[str, Any]:
    ax_win, info = _ax_window_for_hwnd(int(hwnd))
    pos_val = _AS.AXValueCreate(_AS.kAXValueCGPointType, _Quartz.CGPoint(float(x), float(y)))
    sz_val = _AS.AXValueCreate(_AS.kAXValueCGSizeType, _Quartz.CGSize(float(max(1, width)), float(max(1, height))))
    e1 = _AS.AXUIElementSetAttributeValue(ax_win, "AXPosition", pos_val)
    e2 = _AS.AXUIElementSetAttributeValue(ax_win, "AXSize", sz_val)
    info["bounds"] = _ax_bounds(ax_win)
    info["success"] = (e1 == 0 and e2 == 0)
    return info

