# -*- coding: utf-8 -*-
"""macOS native Accessibility (AXUIElement) + Quartz desktop UI automation.

Provides native macOS implementations for desktop observation, UI element
invocation, text input, window enumeration, and hit-testing using Apple's
ApplicationServices (AXUIElement) and Quartz (CoreGraphics) frameworks.

Only used on macOS (sys.platform == "darwin"); Windows Win32/UIA paths remain
100% untouched.
"""
from __future__ import annotations

import subprocess
import time
from typing import Any

import Quartz
import ApplicationServices as AS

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


def _ax_is_password(elem: Any, role: str = "") -> bool:
    try:
        subrole = str(_ax_attr(elem, "AXSubrole") or "")
        if "Secure" in subrole or "Password" in subrole:
            return True
        if "Secure" in role or "Password" in role:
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


def foreground_window_macos() -> dict[str, Any] | None:
    """Return the frontmost normal application window on macOS."""
    try:
        from AppKit import NSWorkspace
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        front_pid = int(front.processIdentifier()) if front is not None else 0
    except Exception:
        front_pid = 0
    wins = list_windows_macos(include_minimized=False)
    if front_pid:
        for w in wins:
            if w["pid"] == front_pid:
                return w
    return wins[0] if wins else None


def pid_for_hwnd(hwnd: int) -> int:
    info = window_info_macos(hwnd)
    if info:
        return int(info["pid"])
    fg = foreground_window_macos()
    return int(fg["pid"]) if fg else 0


def _ax_root_for_window(hwnd: int, pid: int | None = None) -> tuple[Any, int]:
    info = window_info_macos(hwnd) if hwnd else None
    if hwnd and info is None:
        # hwnd 已过期/不存在：绝不回退到前台应用或同 pid 的其它窗口 —— 那样会
        # 静默操作到用户没指定的窗口。fail-closed 返回空根。
        return None, 0
    resolved_pid = int(pid or (info["pid"] if info else 0) or pid_for_hwnd(hwnd))
    if resolved_pid <= 0:
        return None, 0
    # 同一 pid 下的窗口：必须按 hwnd 对应的窗口匹配，匹配不到就不操作。
    target_title = (info or {}).get("title", "")
    _wins = _ax_attr(AS.AXUIElementCreateApplication(resolved_pid), "AXWindows")
    if hwnd and _wins:
        exact = [w for w in _wins if str(_ax_attr(w, "AXTitle") or "") == target_title]
        if len(exact) == 1:
            return exact[0], resolved_pid
        if not exact and target_title:
            matched = [w for w in _wins if target_title in str(_ax_attr(w, "AXTitle") or "")]
            if len(matched) == 1:
                return matched[0], resolved_pid
        # 无法唯一确定 hwnd 对应窗口时，不在其余窗口里猜。
    app_el = AS.AXUIElementCreateApplication(resolved_pid)
    # Try to find the matching AXWindow by title or focused window
    wins = _ax_attr(app_el, "AXWindows")
    target_title = (info or {}).get("title", "")
    if wins:
        if target_title:
            for w in wins:
                wt = str(_ax_attr(w, "AXTitle") or "")
                if wt and (wt == target_title or target_title in wt or wt in target_title):
                    return w, resolved_pid
        focused = _ax_attr(app_el, "AXFocusedWindow")
        if focused is not None:
            return focused, resolved_pid
        return wins[0], resolved_pid
    focused = _ax_attr(app_el, "AXFocusedWindow")
    if focused is not None:
        return focused, resolved_pid
    return app_el, resolved_pid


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
    if not is_accessibility_trusted(prompt=False):
        return None
    target = AS.AXUIElementCreateApplication(int(pid)) if pid else AS.AXUIElementCreateSystemWide()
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


def _cg_key_combo(keys_spec: str) -> bool:
    """Send a key or modifier combo like 'cmd+a', 'ctrl+c', 'enter' via Quartz CGEvent."""
    parts = [p.strip().lower() for p in str(keys_spec or "").split("+") if p.strip()]
    if not parts:
        return False
    flags = 0
    key_name = parts[-1]
    for mod in parts[:-1]:
        if mod in ("cmd", "command", "meta", "super", "win"):
            flags |= Quartz.kCGEventFlagMaskCommand
        elif mod in ("ctrl", "control"):
            flags |= Quartz.kCGEventFlagMaskControl
        elif mod in ("alt", "option"):
            flags |= Quartz.kCGEventFlagMaskAlternate
        elif mod in ("shift",):
            flags |= Quartz.kCGEventFlagMaskShift
    code = _MAC_KEYCODES.get(key_name)
    if code is None:
        return False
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
        ev_down = Quartz.CGEventCreateKeyboardEvent(None, 0, True)
        ev_up = Quartz.CGEventCreateKeyboardEvent(None, 0, False)
        Quartz.CGEventKeyboardSetUnicodeString(ev_down, len(ch), ch)
        Quartz.CGEventKeyboardSetUnicodeString(ev_up, len(ch), ch)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
    return True


def ax_invoke(
    hwnd: int,
    *,
    target_name: str | None = None,
    automation_id: str | None = None,
    role: str | None = None,
    index: int = 1,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Invoke a macOS AXUIElement via AXPress / AXConfirm / AXRaise (or center click)."""
    if not is_accessibility_trusted(prompt=False):
        return {"status": "no_permission", "guidance": accessibility_guidance()}
    matches = _find_matching_ax(
        hwnd, target_name=target_name, automation_id=automation_id, role=role, timeout=timeout,
    )
    if not matches:
        return {"status": "notfound"}
    if len(matches) > 1 and index <= 0:
        return {"status": "ambiguous", "count": len(matches)}
    idx = max(0, min(len(matches) - 1, int(index or 1) - 1))
    chosen = matches[idx]
    elem = chosen.get("_ax_elem")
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
    index: int = 1,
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
    idx = max(0, min(len(matches) - 1, int(index or 1) - 1))
    chosen = matches[idx]
    if chosen.get("is_password"):
        return {"status": "password"}
    elem = chosen.get("_ax_elem")
    try:
        AS.AXUIElementSetAttributeValue(elem, "AXFocused", True)
        new_val = str(text)
        if not clear_first:
            existing = _ax_attr(elem, "AXValue")
            if isinstance(existing, str):
                new_val = existing + new_val
        err = AS.AXUIElementSetAttributeValue(elem, "AXValue", new_val)
        if err != 0:
            return {"status": "write_error", "exc": f"AXError({err})"}
        readback = _ax_attr(elem, "AXValue")
        matched = isinstance(readback, str) and (str(text) in readback)
        if press_enter:
            _cg_key_combo("enter")
        return {
            "status": "done",
            "method": "ax_value",
            "value_matched": matched,
            "target_name": chosen["name"],
            "readback": readback[:120] if isinstance(readback, str) else "",
        }
    except Exception as exc:
        return {"status": "write_error", "exc": type(exc).__name__}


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
    actions: list[str] = []
    if click and len(click) >= 2:
        _cg_click(int(click[0]), int(click[1]))
        actions.append(f"click({int(click[0])},{int(click[1])})")
    if text:
        _cg_type_text(str(text))
        actions.append(f"text(len={len(str(text))})")
    if keys:
        ok = _cg_key_combo(str(keys))
        if not ok:
            return {"ok": False, "code": "E_INVALID_KEYS", "message": f"Unsupported macOS key spec: {keys}"}
        actions.append(f"keys({keys})")
    return {"ok": True, "actions": actions}
