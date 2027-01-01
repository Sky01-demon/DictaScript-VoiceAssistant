# -*- coding: utf-8 -*-
"""macOS native Accessibility (AXUIElement) + Quartz desktop UI automation.

Provides native macOS implementations for desktop observation, UI element
invocation, text input, window enumeration, and hit-testing using Apple's
ApplicationServices (AXUIElement) and Quartz (CoreGraphics) frameworks.

Only used on macOS (sys.platform == "darwin"); Windows Win32/UIA paths remain
100% untouched.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
from typing import Any

try:
    import Quartz  # type: ignore
    import ApplicationServices as AS  # type: ignore
    _AX_AVAILABLE = True
except Exception:  # noqa: BLE001 - Windows/CI without PyObjC must import cleanly
    Quartz = None
    AS = None
    _AX_AVAILABLE = False

ACCESSIBILITY_SETTINGS_URL = (
    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"
)

# Map macOS AXRole -> UIA-compatible control type name so cross-platform
# locator scoring and role matching work seamlessly.
_AX_ROLE_MAP: dict[str, str] = {
    "AXButton": "ButtonControl",
    "AXMenuButton": "ButtonControl",
    "AXPopUpButton": "ComboBoxControl",
    "AXComboBox": "ComboBoxControl",
    "AXTextField": "EditControl",
    "AXTextArea": "EditControl",
    "AXSearchField": "EditControl",
    "AXStaticText": "TextControl",
    "AXCheckBox": "CheckBoxControl",
    "AXRadioButton": "RadioButtonControl",
    "AXMenuItem": "MenuItemControl",
    "AXMenuBarItem": "MenuItemControl",
    "AXMenu": "MenuControl",
    "AXMenuBar": "MenuBarControl",
    "AXLink": "HyperlinkControl",
    "AXList": "ListControl",
    "AXTable": "TableControl",
    "AXOutline": "TreeControl",
    "AXRow": "ListItemControl",
    "AXCell": "DataItemControl",
    "AXTabGroup": "TabControl",
    "AXTab": "TabItemControl",
    "AXWindow": "WindowControl",
    "AXSheet": "WindowControl",
    "AXDrawer": "PaneControl",
    "AXGroup": "GroupControl",
    "AXScrollArea": "PaneControl",
    "AXScrollBar": "ScrollBarControl",
    "AXSlider": "SliderControl",
    "AXImage": "ImageControl",
    "AXToolbar": "ToolBarControl",
    "AXWebArea": "DocumentControl",
    "AXSplitGroup": "PaneControl",
    "AXApplication": "WindowControl",
}

_EDITABLE_AX_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"}

# macOS virtual keycodes for common keys (ANSI US layout)
_MAC_KEYCODES: dict[str, int] = {
    "enter": 36, "return": 36,
    "tab": 48,
    "space": 49,
    "backspace": 51, "back": 51,
    "escape": 53, "esc": 53,
    "delete": 117, "del": 117,
    "home": 115, "end": 119,
    "pageup": 116, "pgup": 116,
    "pagedown": 121, "pgdn": 121,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7,
    "c": 8, "v": 9, "b": 11, "q": 12, "w": 13, "e": 14, "r": 15,
    "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21, "6": 22,
    "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29,
    "]": 30, "o": 31, "u": 32, "[": 33, "i": 34, "p": 35, "l": 37,
    "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44,
    "n": 45, "m": 46, ".": 47, "`": 50,
}


def is_accessibility_trusted(*, prompt: bool = False) -> bool:
    """Return True if the current process has macOS Accessibility permission."""
    if not _AX_AVAILABLE or AS is None:
        return False
    try:
        if prompt and hasattr(AS, "AXIsProcessTrustedWithOptions"):
            opts = {AS.kAXTrustedCheckOptionPrompt: True}
            return bool(AS.AXIsProcessTrustedWithOptions(opts))
        return bool(AS.AXIsProcessTrusted())
    except Exception:
        return False


def accessibility_guidance() -> dict[str, Any]:
    """Return structured macOS Accessibility permission status and user guidance."""
    trusted = is_accessibility_trusted(prompt=False)
    return {
        "trusted": trusted,
        "settings_url": ACCESSIBILITY_SETTINGS_URL,
        "message": (
            "macOS 辅助功能权限已开启。"
            if trusted
            else "需要 macOS 辅助功能权限：请前往「系统设置 → 隐私与安全性 → 辅助功能」勾选 DictaScript（或当前终端/Python）。"
        ),
    }


def open_accessibility_settings() -> bool:
    """Open macOS System Settings -> Privacy & Security -> Accessibility."""
    try:
        res = subprocess.run(
            ["/usr/bin/open", ACCESSIBILITY_SETTINGS_URL],
            capture_output=True, timeout=5, check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


# 目标应用卡死时，单次 AX 调用默认要等约 6 秒才返回；遍历一个节点要读近十个属性，
# 而遍历的截止时间只在节点之间检查，所以必须把单次调用的等待压短。
_AX_MESSAGING_TIMEOUT_S = 2.0
_ax_timeout_set = False


def _ax_app_element(pid: int) -> Any:
    """AXUIElement for ``pid``, after bounding how long any AX call may block."""
    global _ax_timeout_set
    if not _ax_timeout_set:
        try:
            # 设在 system-wide 元素上即对本进程的全部 AX 调用生效。
            AS.AXUIElementSetMessagingTimeout(AS.AXUIElementCreateSystemWide(), _AX_MESSAGING_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - keep the system default
            pass
        _ax_timeout_set = True
    return AS.AXUIElementCreateApplication(int(pid))


def _ax_attr(elem: Any, attr: str) -> Any:
    try:
        err, val = AS.AXUIElementCopyAttributeValue(elem, attr, None)
        if err == 0:
            return val
    except Exception:
        pass
    return None


def _ax_rect(elem: Any) -> list[int]:
    pos_val = _ax_attr(elem, "AXPosition")
    size_val = _ax_attr(elem, "AXSize")
    if pos_val is None or size_val is None:
        return [0, 0, 0, 0]
    try:
        ok_p, pt = AS.AXValueGetValue(pos_val, AS.kAXValueCGPointType, None)
        ok_s, sz = AS.AXValueGetValue(size_val, AS.kAXValueCGSizeType, None)
        if ok_p and ok_s:
            l = int(round(pt.x))
            t = int(round(pt.y))
            w = int(round(sz.width))
            h = int(round(sz.height))
            return [l, t, l + w, t + h]
    except Exception:
        pass
    return [0, 0, 0, 0]


_AX_PASSWORD_NAME_HINTS = re.compile(
    r"(?:(?<![a-z])(?:password|passwd|passcode|passphrase|secret|pwd|otp)(?![a-z])"
    r"|\bpin(?:\s*(?:code|number))?\b"
    r"|\b(?:auth|access|api|bearer|refresh|session|security|secret|personal|oauth|login|verify|verification|private|csrf)[ _-]*token\b"
    r"|\btoken\b(?!\s*(?:count|limit|usage|budget|length|size|rate|cost|price|per|s\b))"
    r"|密码|口令|密钥|验证码)",
    re.IGNORECASE,
)


def _ax_is_password(elem: Any, role: str = "") -> bool:
    """Detect password fields from subrole/role and descriptive attributes.

    Note we deliberately only look at metadata (subrole/role/placeholder/help/
    description/title) — never at AXValue — so the value itself is never read.
    """
    try:
        subrole = str(_ax_attr(elem, "AXSubrole") or "")
        if "Secure" in subrole or "Password" in subrole:
            return True
        if "Secure" in role or "Password" in role:
            return True
        if subrole == "AXSecureTextField":
            return True
        for attr in ("AXPlaceholderValue", "AXHelp", "AXDescription", "AXTitle"):
            text = _ax_attr(elem, attr)
            if isinstance(text, str) and _AX_PASSWORD_NAME_HINTS.search(text):
                return True
    except Exception:
        pass
    return False


def _map_role(ax_role: str) -> str:
    return _AX_ROLE_MAP.get(ax_role, ax_role or "Unknown")


def _ax_elem_name(elem: Any, is_password: bool) -> str:
    for attr in ("AXTitle", "AXDescription", "AXHelp", "AXPlaceholderValue"):
        v = _ax_attr(elem, attr)
        if isinstance(v, str) and v.strip():
            return v.strip()[:120]
    if not is_password:
        v = _ax_attr(elem, "AXValue")
        if isinstance(v, str) and v.strip():
            return v.strip()[:120]
    return ""


def _ax_elem_brief(elem: Any, *, include_ref: bool = False) -> dict[str, Any] | None:
    try:
        ax_role = str(_ax_attr(elem, "AXRole") or "")
        if not ax_role:
            return None
        pw = _ax_is_password(elem, ax_role)
        role = _map_role(ax_role)
        name = _ax_elem_name(elem, pw)
        aid = str(_ax_attr(elem, "AXIdentifier") or "")[:120]
        rect = _ax_rect(elem)
        enabled_v = _ax_attr(elem, "AXEnabled")
        enabled = True if enabled_v is None else bool(enabled_v)
        l, t, r, b = rect
        offscreen = (r - l) <= 0 or (b - t) <= 0
        item: dict[str, Any] = {
            "name": name,
            "role": role,
            "ax_role": ax_role,
            "automation_id": aid,
            "class_name": ax_role,
            "rect": rect,
            "center": [(l + r) // 2, (t + b) // 2],
            "enabled": enabled,
            "offscreen": offscreen,
            "is_password": pw,
        }
        if not pw:
            val = _ax_attr(elem, "AXValue")
            if isinstance(val, str):
                item["value"] = val[:80]
        if include_ref:
            item["_ax_elem"] = elem
        return item
    except Exception:
        return None


def list_windows_macos(*, include_minimized: bool = True) -> list[dict[str, Any]]:
    """Enumerate macOS windows via Quartz CGWindowListCopyWindowInfo."""
    if not _AX_AVAILABLE or Quartz is None:
        return []
    opts = (
        Quartz.kCGWindowListExcludeDesktopElements
        if include_minimized
        else (Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements)
    )
    raw = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or []
    out: list[dict[str, Any]] = []
    for z, w in enumerate(raw):
        try:
            layer = int(w.get("kCGWindowLayer", 0) or 0)
            if layer != 0:
                continue
            hwnd = int(w.get("kCGWindowNumber", 0) or 0)
            if not hwnd:
                continue
            pid = int(w.get("kCGWindowOwnerPID", 0) or 0)
            owner = str(w.get("kCGWindowOwnerName", "") or "")
            title = str(w.get("kCGWindowName", "") or "") or owner
            bounds = w.get("kCGWindowBounds") or {}
            x = int(round(float(bounds.get("X", 0) or 0)))
            y = int(round(float(bounds.get("Y", 0) or 0)))
            bw = int(round(float(bounds.get("Width", 0) or 0)))
            bh = int(round(float(bounds.get("Height", 0) or 0)))
            onscreen = bool(w.get("kCGWindowIsOnscreen", False))
            alpha = float(w.get("kCGWindowAlpha", 1.0) or 0.0)
            if alpha <= 0:
                # Hidden/minimized windows report alpha 0; keep them when asked.
                if not include_minimized:
                    continue
            if bw <= 0 or bh <= 0:
                continue
            if not include_minimized and not onscreen:
                continue
            out.append({
                "hwnd": hwnd,
                "title": title,
                "pid": pid,
                "proc": owner,
                "class": owner,
                "rect": [x, y, x + bw, y + bh],
                "minimized": not onscreen,
                "visible": onscreen,
                "z": z,
            })
        except Exception:
            continue
    return out


def window_info_macos(hwnd: int) -> dict[str, Any] | None:
    """Return window metadata for a CGWindowNumber, or None if not found."""
    target = int(hwnd or 0)
    if target <= 0:
        return None
    for w in list_windows_macos(include_minimized=True):
        if int(w["hwnd"]) == target:
            return w
    return None


def _ax_focused_window_number(pid: int) -> int:
    """CGWindowNumber of the app's focused (or main) AX window, or 0."""
    if pid <= 0 or not _AX_AVAILABLE or AS is None:
        return 0
    try:
        app_el = _ax_app_element(pid)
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

    Prefers AXFocusedWindow / AXMainWindow (mapped via AXWindowNumber); falls
    back to the first on-screen window of the frontmost pid in the
    front-to-back CGWindowList. Never picks the largest window.
    """
    if not _AX_AVAILABLE or Quartz is None:
        return None
    try:
        from AppKit import NSWorkspace
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        front_pid = int(front.processIdentifier()) if front is not None else 0
    except Exception:
        front_pid = 0
    wins = list_windows_macos(include_minimized=False)
    if front_pid:
        cands = [w for w in wins if w["pid"] == front_pid]
        if not cands:
            return None
        focused = _ax_focused_window_number(front_pid)
        if focused:
            for w in cands:
                if int(w["hwnd"]) == focused:
                    return w
        return cands[0]
    return wins[0] if wins else None


def pid_for_hwnd(hwnd: int) -> int:
    info = window_info_macos(hwnd)
    if info:
        return int(info["pid"])
    return 0


def _ax_windows_for_pid(pid: int) -> list[Any]:
    if not _AX_AVAILABLE or AS is None or pid <= 0:
        return []
    app_el = _ax_app_element(pid)
    wins = _ax_attr(app_el, "AXWindows")
    try:
        return list(wins) if wins else []
    except Exception:
        return []


def _match_ax_window_by_hwnd(hwnd: int, info: dict[str, Any] | None) -> Any:
    """Return the unique AXWindow for a live hwnd, or None if not unique.

    Fail-closed: when an alive hwnd's window cannot be uniquely identified among
    the process' AXWindows (no title match, or duplicate titles), return None so
    callers never silently operate on a different window.
    """
    if not info or not _AX_AVAILABLE or AS is None:
        return None
    target_title = str(info.get("title") or "")
    proc_title = str(info.get("proc") or "")
    # Without Screen Recording permission CGWindowList omits kCGWindowName and
    # list_windows_macos substitutes the owner name. That placeholder is not a
    # real title: never let it match an AXTitle, even when some window happens
    # to share the application name. Use unique bounds only.
    placeholder_title = bool(proc_title) and target_title == proc_title
    rect = info.get("rect") or [0, 0, 0, 0]
    try:
        rl, rt, rr, rb = [int(v) for v in rect]
    except Exception:
        rl = rt = rr = rb = 0
    pid = int(info.get("pid") or 0)
    wins = _ax_windows_for_pid(pid)
    if not wins:
        return None
    if target_title and not placeholder_title:
        exact = [w for w in wins if str(_ax_attr(w, "AXTitle") or "") == target_title]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            # Duplicate titles: disambiguate by bounds if exactly one matches.
            by_rect = []
            for w in exact:
                wl, wt, wr, wb = _ax_rect(w)
                if (abs(wl - rl) <= 8 and abs(wt - rt) <= 8
                        and abs(wr - rr) <= 8 and abs(wb - rb) <= 8):
                    by_rect.append(w)
            if len(by_rect) == 1:
                return by_rect[0]
            return None
        return None
    # No usable title on the CGWindow row (missing or owner-name placeholder):
    # only match when the bounds are unique.
    # Never fall back to the focused window or the first window.
    if rr > rl and rb > rt:
        by_rect = []
        for w in wins:
            wl, wt, wr, wb = _ax_rect(w)
            if (abs(wl - rl) <= 8 and abs(wt - rt) <= 8
                    and abs(wr - rr) <= 8 and abs(wb - rb) <= 8):
                by_rect.append(w)
        if len(by_rect) == 1:
            return by_rect[0]
    return None


def _ax_root_for_window(hwnd: int, pid: int | None = None) -> tuple[Any, int]:
    """Resolve (AXWindow, pid) for a CGWindowNumber.

    Fail-closed for stale hwnds and for alive hwnds that cannot be matched
    uniquely to an AXWindow. When ``hwnd`` is falsy (0) the caller only asked
    for the app-level pid and the app element is returned.
    """
    if hwnd:
        info = window_info_macos(hwnd)
        if info is None:
            # hwnd 已过期/不存在：绝不回退到前台应用或同 pid 的其它窗口 —— 那样会
            # 静默操作到用户没指定的窗口。fail-closed 返回空根。
            return None, 0
        resolved_pid = int(info.get("pid") or 0)
        if resolved_pid <= 0:
            return None, 0
        matched = _match_ax_window_by_hwnd(hwnd, info)
        if matched is None:
            return None, 0
        return matched, resolved_pid
    if not _AX_AVAILABLE or AS is None:
        return None, 0
    resolved_pid = int(pid or 0)
    if resolved_pid <= 0:
        return None, 0
    return _ax_app_element(resolved_pid), resolved_pid


def snapshot_ax_elements(
    hwnd: int = 0,
    *,
    pid: int | None = None,
    max_nodes: int = 300,
    max_depth: int = 12,
    timeout: float = 10.0,
    include_refs: bool = False,
) -> list[dict[str, Any]]:
    """Walk the macOS AXUIElement hierarchy of a window/application."""
    if not is_accessibility_trusted(prompt=False):
        return []
    root, _resolved_pid = _ax_root_for_window(hwnd, pid=pid)
    if root is None:
        return []

    deadline = time.monotonic() + max(1.0, float(timeout))
    out: list[dict[str, Any]] = []
    # BFS/DFS stack with (elem, depth, path)
    stack: list[tuple[Any, int, list[dict[str, Any]]]] = [(root, 0, [])]
    visited_budget = max(400, max_nodes * 6)
    visited = 0

    while stack and len(out) < max_nodes and visited < visited_budget:
        if time.monotonic() > deadline:
            break
        elem, depth, path = stack.pop()
        visited += 1
        brief = _ax_elem_brief(elem, include_ref=include_refs)
        cur_path = path
        if brief is not None:
            step = {"role": brief["role"], "name": brief["name"][:40], "aid": brief["automation_id"][:40]}
            cur_path = (path + [step])[-6:]
            brief["path"] = cur_path
            brief["depth"] = depth
            # Skip completely empty container nodes unless near top
            if brief["name"] or brief["automation_id"] or brief["role"] not in ("GroupControl", "PaneControl", "Unknown") or depth <= 1:
                out.append(brief)
        if depth < max_depth:
            children = _ax_attr(elem, "AXChildren")
            if children:
                # Push in reverse so first child is visited first
                for ch in reversed(list(children)[:80]):
                    stack.append((ch, depth + 1, cur_path))
    return out


def element_at_position(x: int, y: int, *, pid: int | None = None) -> dict[str, Any] | None:
    """Return AXUIElement brief at screen coordinates (x, y)."""
    if not _AX_AVAILABLE or AS is None or not is_accessibility_trusted(prompt=False):
        return None
    target = _ax_app_element(pid) if pid else AS.AXUIElementCreateSystemWide()
    try:
        err, elem = AS.AXUIElementCopyElementAtPosition(target, float(x), float(y), None)
        if err == 0 and elem is not None:
            return _ax_elem_brief(elem, include_ref=False)
    except Exception:
        pass
    return None


def _role_matches_ax(actual: str, ax_role: str, wanted: str | None) -> bool:
    if not wanted:
        return True
    w = wanted.strip().lower()
    a = actual.strip().lower()
    ax = ax_role.strip().lower()
    return w in (a, ax) or w in a or w in ax


def _find_matching_ax(
    hwnd: int,
    *,
    target_name: str | None = None,
    automation_id: str | None = None,
    role: str | None = None,
    editable_only: bool = False,
    timeout: float = 10.0,
) -> list[dict[str, Any]]:
    els = snapshot_ax_elements(hwnd, max_nodes=350, timeout=timeout, include_refs=True)
    candidates = []
    for el in els:
        if not el.get("enabled", True):
            continue
        if editable_only and el.get("ax_role") not in _EDITABLE_AX_ROLES and el.get("role") != "EditControl":
            continue
        if not _role_matches_ax(el["role"], el.get("ax_role", ""), role):
            continue
        if automation_id and el.get("automation_id") != automation_id:
            continue
        candidates.append(el)
    if not target_name:
        return candidates
    tn = target_name.strip().lower()
    exact = [c for c in candidates if (c.get("name") or "").strip().lower() == tn]
    if exact:
        return exact
    return [c for c in candidates if tn in (c.get("name") or "").strip().lower()]


def _cg_click(x: int, y: int) -> None:
    pt = Quartz.CGPointMake(float(x), float(y))
    ev_move = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventMouseMoved, pt, Quartz.kCGMouseButtonLeft)
    ev_down = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseDown, pt, Quartz.kCGMouseButtonLeft)
    ev_up = Quartz.CGEventCreateMouseEvent(None, Quartz.kCGEventLeftMouseUp, pt, Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_move)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)


def _parse_key_combo(keys_spec: str) -> tuple[int, int] | None:
    """Return (keycode, modifier flags), or None when any part is not supported."""
    parts = [p.strip().lower() for p in str(keys_spec or "").split("+") if p.strip()]
    if not parts:
        return None
    flags = 0
    key_name = parts[-1]
    for mod in parts[:-1]:
        if mod in ("cmd", "command", "meta", "super", "win", "windows"):
            flags |= Quartz.kCGEventFlagMaskCommand
        elif mod in ("ctrl", "control"):
            flags |= Quartz.kCGEventFlagMaskControl
        elif mod in ("alt", "option"):
            flags |= Quartz.kCGEventFlagMaskAlternate
        elif mod in ("shift",):
            flags |= Quartz.kCGEventFlagMaskShift
        else:
            # 丢掉不认识的修饰键会把快捷键变成另一个键（例如 "fn+q" 变成直接输入 q）。
            return None
    code = _MAC_KEYCODES.get(key_name)
    return None if code is None else (code, flags)


def _cg_key_combo(keys_spec: str) -> bool:
    """Send a key or modifier combo like 'cmd+a', 'ctrl+c', 'enter' via Quartz CGEvent."""
    parsed = _parse_key_combo(keys_spec)
    if parsed is None:
        return False
    code, flags = parsed
    ev_down = Quartz.CGEventCreateKeyboardEvent(None, code, True)
    ev_up = Quartz.CGEventCreateKeyboardEvent(None, code, False)
    if flags:
        Quartz.CGEventSetFlags(ev_down, flags)
        Quartz.CGEventSetFlags(ev_up, flags)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
    return True


def _cg_type_text(text: str) -> bool:
    """Type Unicode text via Quartz CGEventKeyboardSetUnicodeString."""
    if not text:
        return True
    for ch in text:
        # 长度单位是 UTF-16 码元：emoji 与扩展区汉字占 2 个，传 1 会截成半个代理对。
        units = len(ch.encode("utf-16-le", "surrogatepass")) // 2
        ev_down = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
        ev_up = Quartz.CGEventCreateKeyboardEvent(None, 0, False)
        Quartz.CGEventKeyboardSetUnicodeString(ev_down, units, ch)
        Quartz.CGEventKeyboardSetUnicodeString(ev_up, units, ch)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
    return True


def _pick_match(matches: list[dict[str, Any]], index: int | None) -> dict[str, Any] | None:
    """The 1-based ``index``-th match, or None when it does not exist.

    Never clamps: asking for the 5th of 2 controls must not act on the 2nd.
    """
    pos = 1 if index is None else int(index)
    return matches[pos - 1] if 1 <= pos <= len(matches) else None


def _write_confirmed(before: Any, readback: Any, wanted: str, text: str) -> bool:
    """Whether reading AXValue back proves the write took effect.

    Controls may normalise what they store (add a scheme, a trailing newline), so
    containing ``text`` is enough, but only if the value changed: otherwise a
    silently ignored write of "1" into a field holding "10" would look confirmed.
    """
    if not isinstance(readback, str):
        return False
    return readback == wanted or (bool(text) and text in readback and readback != before)


def ax_invoke(
    hwnd: int,
    *,
    target_name: str | None = None,
    automation_id: str | None = None,
    role: str | None = None,
    index: int | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Invoke a macOS AXUIElement via AXPress / AXConfirm / AXRaise (or center click).

    Ambiguity: when multiple controls match and ``index`` is not explicitly
    given, return status ``ambiguous`` instead of silently picking the first.
    Passing an explicit 1-based ``index`` selects that control.
    """
    if not is_accessibility_trusted(prompt=False):
        return {"status": "no_permission", "guidance": accessibility_guidance()}
    matches = _find_matching_ax(
        hwnd, target_name=target_name, automation_id=automation_id, role=role, timeout=timeout,
    )
    if not matches:
        return {"status": "notfound"}
    if len(matches) > 1 and index is None:
        return {"status": "ambiguous", "count": len(matches)}
    chosen = _pick_match(matches, index)
    if chosen is None:
        return {"status": "notfound"}
    elem = chosen.get("_ax_elem")
    if _AX_AVAILABLE and AS is not None and elem is not None:
        for action in ("AXPress", "AXConfirm", "AXRaise"):
            try:
                err = AS.AXUIElementPerformAction(elem, action)
                if err == 0:
                    return {
                        "status": "done",
                        "method": f"ax_{action.lower()}",
                        "state_ok": True,
                        "target_name": chosen["name"],
                        "role": chosen["role"],
                        "rect": chosen["rect"],
                    }
            except Exception:
                continue
    # Fallback to CGEvent click at element center — only when the target window is
    # already frontmost (a blind click would otherwise land on whatever is on top).
    l, t, r, b = chosen["rect"]
    if r > l and b > t:
        fg = foreground_window_macos()
        if not fg or int(fg.get("hwnd") or 0) != int(hwnd):
            return {"status": "not_frontmost", "target_name": chosen["name"], "role": chosen["role"]}
        _cg_click((l + r) // 2, (t + b) // 2)
        return {
            "status": "done",
            "method": "quartz_click",
            # 盲点击没有回读核实：如实报告未核实状态。
            "state_ok": False,
            "target_name": chosen["name"],
            "role": chosen["role"],
            "rect": chosen["rect"],
        }
    return {"status": "no_pattern"}


def ax_set_text(
    hwnd: int,
    text: str,
    *,
    target_name: str | None = None,
    automation_id: str | None = None,
    role: str | None = None,
    index: int | None = None,
    clear_first: bool = True,
    press_enter: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Set text on a macOS AXUIElement edit control with password protection and readback."""
    if not is_accessibility_trusted(prompt=False):
        return {"status": "no_permission", "guidance": accessibility_guidance()}
    matches = _find_matching_ax(
        hwnd, target_name=target_name, automation_id=automation_id, role=role,
        editable_only=True, timeout=timeout,
    )
    if not matches:
        # Retry without editable_only in case the control has a custom AXRole
        matches = _find_matching_ax(
            hwnd, target_name=target_name, automation_id=automation_id, role=role,
            editable_only=False, timeout=timeout,
        )
    if not matches:
        return {"status": "notfound"}
    if len(matches) > 1 and index is None:
        return {"status": "ambiguous", "count": len(matches)}
    chosen = _pick_match(matches, index)
    if chosen is None:
        return {"status": "notfound"}
    if chosen.get("is_password"):
        return {"status": "password"}
    elem = chosen.get("_ax_elem")
    if not _AX_AVAILABLE or AS is None or elem is None:
        return {"status": "no_permission", "guidance": accessibility_guidance()}
    try:
        AS.AXUIElementSetAttributeValue(elem, "AXFocused", True)
        new_val = str(text)
        before = _ax_attr(elem, "AXValue")
        if not clear_first and isinstance(before, str):
            new_val = before + new_val
        err = AS.AXUIElementSetAttributeValue(elem, "AXValue", new_val)
        if err != 0:
            return {"status": "write_error", "exc": f"AXError({err})"}
        readback = _ax_attr(elem, "AXValue")
        matched = _write_confirmed(before, readback, new_val, str(text))
        enter_sent = False
        if press_enter and matched:
            # 回车发给当前前台窗口：目标不在最前面时会误提交别的应用。
            fg = foreground_window_macos()
            if fg and int(fg.get("hwnd") or 0) == int(hwnd):
                enter_sent = _cg_key_combo("enter")
        return {
            "status": "done",
            "method": "ax_value",
            "value_matched": matched,
            "enter_sent": enter_sent,
            "target_name": chosen["name"],
            "readback": readback[:120] if isinstance(readback, str) else "",
        }
    except Exception as exc:
        return {"status": "write_error", "exc": type(exc).__name__}


def ax_window_rect(hwnd: int) -> list[int] | None:
    """Return the window frame [l, t, r, b] from AX (or None when unavailable)."""
    root, _pid = _ax_root_for_window(int(hwnd or 0))
    if root is None or not _AX_AVAILABLE or AS is None:
        return None
    rect = _ax_rect(root)
    if rect[2] <= rect[0] or rect[3] <= rect[1]:
        return None
    return rect


def ax_move_resize_window(hwnd: int, x: int, y: int, width: int, height: int) -> dict[str, Any]:
    """Move/resize the AX window for ``hwnd`` via AXPosition/AXSize, then read back."""
    root, _pid = _ax_root_for_window(int(hwnd or 0))
    if root is None or not _AX_AVAILABLE or AS is None:
        return {"success": False, "error": "window_not_found"}
    try:
        pos = AS.AXValueCreate(AS.kAXValueCGPointType, Quartz.CGPoint(float(x), float(y)))
        size = AS.AXValueCreate(AS.kAXValueCGSizeType,
                                Quartz.CGSize(float(max(1, width)), float(max(1, height))))
        e1 = AS.AXUIElementSetAttributeValue(root, "AXPosition", pos)
        e2 = AS.AXUIElementSetAttributeValue(root, "AXSize", size)
        rect = _ax_rect(root)
        ok = (e1 == 0 and e2 == 0
              and abs(rect[0] - int(x)) <= 4 and abs(rect[1] - int(y)) <= 4
              and abs(rect[2] - (int(x) + max(1, int(width)))) <= 4
              and abs(rect[3] - (int(y) + max(1, int(height)))) <= 4)
        return {"success": bool(ok), "rect": rect, "e1": int(e1), "e2": int(e2)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": type(exc).__name__}


def ax_window_has_text(hwnd: int, needle: str, timeout: float = 6.0) -> bool:
    target = str(needle or "")
    if not target or not is_accessibility_trusted(prompt=False):
        return False
    for el in snapshot_ax_elements(hwnd, max_nodes=300, timeout=timeout):
        if el.get("is_password"):
            continue
        if target in (el.get("name") or "") or target in (el.get("value") or ""):
            return True
    return False


def ax_desktop_input(
    *,
    keys: str | None = None,
    text: str | None = None,
    click: list[int] | None = None,
) -> dict[str, Any]:
    """Send native macOS Quartz mouse/keyboard input."""
    if not is_accessibility_trusted(prompt=False):
        return {"ok": False, "code": "E_ACCESSIBILITY_PERMISSION", "guidance": accessibility_guidance()}
    if keys and _parse_key_combo(str(keys)) is None:
        # 先校验再动手，避免点击和文字已经发出去之后才报告失败。
        return {"ok": False, "code": "E_INVALID_KEYS", "message": f"Unsupported macOS key spec: {keys}"}
    actions: list[str] = []
    if click and len(click) >= 2:
        _cg_click(int(click[0]), int(click[1]))
        actions.append(f"click({int(click[0])},{int(click[1])})")
    if text:
        _cg_type_text(str(text))
        actions.append(f"text(len={len(str(text))})")
    if keys:
        _cg_key_combo(str(keys))
        actions.append(f"keys({keys})")
    return {"ok": True, "actions": actions}
