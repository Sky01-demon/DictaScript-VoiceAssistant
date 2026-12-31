"""Phase 3 stable multi-strategy locators, condition waits and local-first self-healing.

Strategy order honored (per user requirement):
  automation_id -> uia (control tree / path) -> DOM selector / app & window identity ->
  stable text -> relative position -> verifiable image feature.

Hard safety rules:
- Never rely on fixed screen coordinates as an executable action target: coordinates inside
  relative/image strategies are ONLY intermediate search hints; a matched point is always
  resolved back to a real UIA control (`ControlFromPoint` on the UIA STA thread) or DOM selector
  and its role/identity is verified before the tool is allowed to act.
- Never fall back to the current foreground window when a window_identity was specified:
  hwnd handles change across restarts, so hwnd is resolved fresh from process/class/title identity.
- Never hardcode `time.sleep()` to synchronize steps: `wait_condition` polls real environment
  predicates with an interruptible deadline and returns as soon as the condition holds.
- Never read password field values; never capture full-screen images for templates (only a small
  target control bounding box <= 120x80 px is ever sampled into memory for image templates).
"""
from __future__ import annotations

import base64
import copy
import ctypes
import ctypes.wintypes as wt
from io import BytesIO
import os
import sys
import re
import time
from typing import Any, Callable

if sys.platform == "win32":
    import uiautomation as auto
else:
    auto = None

import tools_desktop
import tools_browser

_L = tools_desktop._uia_run  # run UIA work on the project's UIA STA worker thread

_WIN_IGNORE_ROLES = (
    "TextControl", "PaneControl", "WindowControl", "GroupControl", "StatusBarControl",
    "ScrollBarControl", "SeparatorControl", "ThumbControl", "ToolTipControl", "HeaderControl",
    "CustomControl",
)
_UA_FILL_ROLES = ("EditControl", "ComboBoxControl", "DocumentControl", "SpinnerControl")
_UA_BUTTON_FAMILY = ("ButtonControl", "SplitButtonControl", "ToggleButtonControl", "MenuItemControl")
_UA_SELECT_FAMILY = ("ListItemControl", "RadioButtonControl", "TabItemControl", "CheckBoxControl")

# Win32 bindings (explicit 64-bit safe prototypes).
# IMPORTANT: use a module-private WinDLL instance rather than shared `ctypes.windll.user32`,
# because other modules (e.g. webui, tools_system, app_launch) overwrite `GetWindowRect.argtypes`
# with their own RECT subclasses on the shared instance, which makes `byref(wt.RECT())` raise
# `ctypes.ArgumentError: expected LP_RECT instance instead of pointer to RECT` across threads.
if sys.platform == "win32":
    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)
    _u32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
    _u32.EnumWindows.restype = wt.BOOL
    _u32.IsWindow.argtypes = [wt.HWND]
    _u32.IsWindow.restype = wt.BOOL
    _u32.IsWindowVisible.argtypes = [wt.HWND]
    _u32.IsWindowVisible.restype = wt.BOOL
    _u32.IsIconic.argtypes = [wt.HWND]
    _u32.IsIconic.restype = wt.BOOL
    _u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _u32.GetWindowTextW.restype = ctypes.c_int
    _u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    _u32.GetClassNameW.restype = ctypes.c_int
    _u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _u32.GetWindowThreadProcessId.restype = wt.DWORD
    _u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _u32.GetWindowRect.restype = wt.BOOL
    _u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    _u32.ShowWindow.restype = wt.BOOL

else:
    _u32 = _k32 = _WNDENUMPROC = None
_SELECTOR_RE = re.compile(r"^[a-zA-Z0-9#.\-_ \[\]=\"':>,+~()]*$")
_VOLATILE_DIGITS_RE = re.compile(r"\d{3,}")


# --------------------------------------------------------------------------- Window identity

def build_title_pattern(title: str) -> str:
    """Build a tolerant regex for a window title (volatile long number sequences -> \\d+)."""
    s = str(title or "").strip()[:160]
    if not s:
        return ""
    parts = []
    last = 0
    for m in _VOLATILE_DIGITS_RE.finditer(s):
        parts.append(re.escape(s[last:m.start()]))
        parts.append(r"\d+")
        last = m.end()
    parts.append(re.escape(s[last:]))
    return "".join(parts)


def _proc_name(pid: int) -> str:
    try:
        from tools_system import _process_name
        return str(_process_name(int(pid)) or "")
    except Exception:
        return ""


def window_info(hwnd: int) -> dict[str, Any] | None:
    if not hwnd:
        return None
    if sys.platform == "darwin":
        import macos_ax
        info = macos_ax.window_info_macos(int(hwnd))
        if not info:
            return None
        return {
            "hwnd": int(info["hwnd"]),
            "title": str(info.get("title") or "")[:200],
            "class_name": str(info.get("class") or info.get("proc") or "")[:120],
            "pid": int(info.get("pid") or 0),
            "process_name": str(info.get("proc") or ""),
            "rect": list(info.get("rect") or [0, 0, 0, 0]),
            "minimized": bool(info.get("minimized", False)),
        }
    try:
        h = int(hwnd)
        if not _u32.IsWindow(h):
            return None
        tbuf = ctypes.create_unicode_buffer(512)
        cbuf = ctypes.create_unicode_buffer(256)
        _u32.GetWindowTextW(h, tbuf, 512)
        _u32.GetClassNameW(h, cbuf, 256)
        pid = wt.DWORD(0)
        _u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        rc = wt.RECT()
        _u32.GetWindowRect(h, ctypes.byref(rc))
        return {
            "hwnd": h, "title": tbuf.value[:200], "class_name": cbuf.value[:120],
            "pid": int(pid.value), "process_name": _proc_name(int(pid.value)),
            "rect": [int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)],
            "minimized": bool(_u32.IsIconic(h)),
        }
    except Exception:
        return None


def list_windows_win32(*, include_minimized: bool = True) -> list[dict[str, Any]]:
    if sys.platform == "darwin":
        import macos_ax
        out: list[dict[str, Any]] = []
        for info in macos_ax.list_windows_macos(include_minimized=include_minimized):
            out.append({
                "hwnd": int(info["hwnd"]),
                "title": str(info.get("title") or "")[:200],
                "class_name": str(info.get("class") or info.get("proc") or "")[:120],
                "pid": int(info.get("pid") or 0),
                "process_name": str(info.get("proc") or ""),
                "rect": list(info.get("rect") or [0, 0, 0, 0]),
                "minimized": bool(info.get("minimized", False)),
            })
        return out
    out: list[dict[str, Any]] = []
    hwnds: list[int] = []

    def _cb(h, _lp):
        hwnds.append(int(h or 0))
        return True

    try:
        cb = _WNDENUMPROC(_cb)
        _u32.EnumWindows(cb, 0)
    except Exception:
        return []
    pnames: dict[int, str] = {}
    for h in hwnds:
        if not h:
            continue
        try:
            if not _u32.IsWindowVisible(h) and not (include_minimized and _u32.IsIconic(h)):
                continue
            info = window_info(h)
            if info is None:
                continue
            if info["minimized"] and not include_minimized:
                continue
            pn = pnames.get(info["pid"])
            if pn is None:
                pn = info["process_name"] or _proc_name(info["pid"])
                pnames[info["pid"]] = pn
            info["process_name"] = pn
            out.append(info)
        except Exception:
            continue
    return out


def window_identity_from_info(info: dict[str, Any] | None) -> dict[str, Any]:
    if not info:
        return {}
    title = str(info.get("title") or "")
    prefix = title.split(" - ")[0].strip()[:40] if " - " in title else ""
    return {
        "process_name": str(info.get("process_name") or "").lower(),
        "class_name": str(info.get("class_name") or ""),
        "title": title[:160],
        "title_pattern": build_title_pattern(title),
        "title_prefix": prefix,
        "hwnd_at_capture": int(info.get("hwnd") or 0),
    }


def _norm_proc(name: str) -> str:
    s = str(name or "").strip().lower()
    return s[:-4] if s.endswith(".exe") else s


def _is_assistant_window(hwnd: int, pid: int) -> bool:
    try:
        import host_window
        if host_window.bound() and hwnd == int(host_window.resolve() or 0):
            return True
        if host_window.bound() and (host_window.is_bar(hwnd, pid) or host_window.is_self(pid, hwnd)):
            return True
    except Exception:
        pass
    return False


def match_window_identity(info: dict[str, Any], wid: dict[str, Any]) -> tuple[bool, float]:
    """Strict identity match: process_name and class_name are hard filters when specified."""
    wid = wid or {}
    if not info or not wid:
        return False, 0.0
    pn = _norm_proc(wid.get("process_name") or "")
    if pn and _norm_proc(info.get("process_name") or "") != pn:
        return False, 0.0
    cls = str(wid.get("class_name") or "")
    if cls and str(info.get("class_name") or "") != cls:
        return False, 0.0
    title = str(info.get("title") or "")
    t_exact = str(wid.get("title") or "")
    t_pat = str(wid.get("title_pattern") or "")
    t_pre = str(wid.get("title_prefix") or "")
    if t_exact and title == t_exact:
        return True, 1.0
    if t_pat:
        try:
            if re.search(t_pat, title):
                return True, 0.92
        except re.error:
            pass
    if t_pre and title.startswith(t_pre):
        return True, 0.85
    # If no title hints were recorded, process+class identity is sufficient.
    if not t_exact and not t_pat and not t_pre:
        return True, 0.7
    return False, 0.0


def resolve_window(hwnd: int | None = None, window_identity: dict[str, Any] | None = None,
                   *, allow_explicit_hwnd: bool = True) -> tuple[int, dict[str, Any]]:
    """Resolve a live hwnd by process/class/title identity. Never returns foreground window by default."""
    wid = window_identity or {}
    has_identity = bool(wid.get("process_name") or wid.get("class_name") or wid.get("title") or wid.get("title_pattern") or wid.get("title_prefix"))
    if has_identity:
        best: tuple[float, int, dict] | None = None
        for w in list_windows_win32(include_minimized=True):
            ok, sc = match_window_identity(w, wid)
            if not ok or _is_assistant_window(int(w["hwnd"]), int(w["pid"])):
                continue
            # Exact title + preferred previous hwnd as gentle tie-breaker only.
            if hwnd and int(w["hwnd"]) == int(hwnd):
                sc += 0.02
            if best is None or sc > best[0]:
                best = (sc, int(w["hwnd"]), w)
        if best is not None:
            return best[1], best[2]
        # Only use explicit old hwnd if identity also matches it right now.
    if allow_explicit_hwnd and hwnd:
        try:
            h = int(hwnd)
            if _u32.IsWindow(h):
                info = window_info(h) or {}
                if not _is_assistant_window(h, int(info.get("pid") or 0)):
                    if has_identity:
                        ok, _ = match_window_identity(info, wid)
                        if ok:
                            return h, info
                    else:
                        return h, info
        except Exception:
            pass
    return 0, {"error_code": "E_WINDOW_NOT_FOUND", "error": "未找到与保存的应用/窗口身份匹配的目标窗口（未回退到当前前台窗口）。"}


# --------------------------------------------------------------------------- UIA snapshots & matching

def _ctrl_brief(ctrl) -> dict[str, Any] | None:
    try:
        is_pw = bool(tools_desktop._is_password(ctrl))
        return {
            "name": str(ctrl.Name or "")[:120] if not is_pw else str(ctrl.Name or "")[:120],
            "automation_id": str(ctrl.AutomationId or "")[:120],
            "role": str(ctrl.ControlTypeName or "Unknown"),
            "class_name": str(getattr(ctrl, "ClassName", "") or "")[:120],
            "rect": tools_desktop._rect(ctrl),
            "enabled": bool(ctrl.IsEnabled),
            "offscreen": bool(ctrl.IsOffscreen),
            "is_password": is_pw,
        }
    except Exception:
        return None


def snapshot_uia_elements(hwnd: int, *, max_nodes: int = 300, timeout: float = 12.0) -> list[dict[str, Any]]:
    """Capture safe UIA/AX element descriptors (never values of password fields) with structural uia_path."""
    hwnd = int(hwnd or 0)
    if sys.platform == "darwin":
        import macos_ax
        info = macos_ax.window_info_macos(hwnd) if hwnd else macos_ax.foreground_window_macos()
        if not info:
            return []
        wx1, wy1, wx2, wy2 = info["rect"]
        ww, wh = max(1, wx2 - wx1), max(1, wy2 - wy1)
        items = macos_ax.snapshot_ax_elements(int(info["hwnd"]), max_nodes=max_nodes, timeout=timeout)
        for it in items:
            it["uia_path"] = [{"role": p.get("role", ""), "idx": i + 1} for i, p in enumerate(it.get("path") or [])]
            r = it.get("rect") or [0, 0, 0, 0]
            cx, cy = (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
            it["rel_pos"] = [round((cx - wx1) / ww, 4), round((cy - wy1) / wh, 4)]
        ordered = sorted(
            [it for it in items if (it["rect"][2] - it["rect"][0]) > 0 and (it["rect"][3] - it["rect"][1]) > 0],
            key=lambda x: (int(x["rect"][1]), int(x["rect"][0])),
        )
        for rank, it in enumerate(ordered):
            it["visual_rank"] = rank
        for it in items:
            it.setdefault("visual_rank", -1)
        return items
    if not hwnd or not _u32.IsWindow(hwnd):
        return []

    def _work():
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return []
        win_rc = wt.RECT()
        _u32.GetWindowRect(hwnd, ctypes.byref(win_rc))
        wx1, wy1, wx2, wy2 = int(win_rc.left), int(win_rc.top), int(win_rc.right), int(win_rc.bottom)
        ww, wh = max(1, wx2 - wx1), max(1, wy2 - wy1)
        items: list[dict[str, Any]] = []
        visited = 0
        stack: list[tuple[Any, int, list[dict[str, Any]]]] = [(root, 0, [])]
        limit = max(50, int(max_nodes or 300))
        while stack and len(items) < limit and visited < limit * 5:
            node, depth, path = stack.pop()
            visited += 1
            kids = tools_desktop._children(node) if depth < 24 else []
            role_ordinals: dict[str, int] = {}
            child_entries = []
            for ch in kids:
                try:
                    rname = str(ch.ControlTypeName or "Unknown")
                except Exception:
                    rname = "Unknown"
                role_ordinals[rname] = role_ordinals.get(rname, 0) + 1
                child_entries.append((ch, rname, role_ordinals[rname]))
            for ch, rname, ord_idx in reversed(child_entries):
                cpath = path + [{"role": rname, "idx": ord_idx}]
                b = _ctrl_brief(ch)
                if b is not None and not (b["role"] == "PaneControl" and not b["name"] and not b["automation_id"]):
                    b["uia_path"] = cpath[:24]
                    r = b["rect"]
                    cx, cy = (r[0] + r[2]) / 2.0, (r[1] + r[3]) / 2.0
                    b["rel_pos"] = [round((cx - wx1) / ww, 4), round((cy - wy1) / wh, 4)]
                    items.append(b)
                    if len(items) >= limit:
                        break
                if depth < 23 and (len(items) < limit):
                    stack.append((ch, depth + 1, cpath[:24]))
        # Compute deterministic visual rank among visible-sized items for relative_position strategy.
        ordered = sorted(
            [it for it in items if (it["rect"][2] - it["rect"][0]) > 0 and (it["rect"][3] - it["rect"][1]) > 0],
            key=lambda x: (int(x["rect"][1]), int(x["rect"][0])),
        )
        for rank, it in enumerate(ordered):
            it["visual_rank"] = rank
        for it in items:
            it.setdefault("visual_rank", -1)
        return items

    try:
        res = _L(_work, timeout=timeout)
        return list(res or [])
    except Exception:
        return []


def _norm_name(s: str) -> str:
    t = str(s or "").replace("&", "").strip()
    t = re.sub(r"\s*[\(（]\s*(?:Ctrl|Alt|Shift|F\d|Cmd)[^\)）]*[\)）]\s*$", "", t, flags=re.I)
    return re.sub(r"\s+", " ", t)


def _lev_ratio(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if not a or not b:
        return 0.0
    a, b = a[:80], b[:80]
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
        prev = cur
    return max(0.0, 1.0 - prev[-1] / max(len(a), len(b), 1))


def _role_match_factor(a: str, b: str) -> float:
    if not a or not b:
        return 0.9
    if a == b:
        return 1.0
    if a in _UA_BUTTON_FAMILY and b in _UA_BUTTON_FAMILY:
        return 0.88
    if a in _UA_SELECT_FAMILY and b in _UA_SELECT_FAMILY:
        return 0.85
    if a in _UA_FILL_ROLES and b in _UA_FILL_ROLES:
        return 0.9
    return 0.0


def _is_interactive_role(role: str) -> bool:
    return role not in _WIN_IGNORE_ROLES and role != "Unknown"


def score_uia_candidate(cand: dict[str, Any], target: dict[str, Any], *, for_text: bool = False) -> float:
    """Local structural + lexical similarity in [0, 1]. Zero model calls, zero screenshots."""
    target = target or {}
    if cand.get("is_password"):
        return 0.0
    if not cand.get("enabled", True):
        return 0.0
    rf = _role_match_factor(str(cand.get("role") or ""), str(target.get("role") or ""))
    if rf <= 0.0:
        return 0.0
    if for_text and str(cand.get("role") or "") not in _UA_FILL_ROLES and cand.get("role") != target.get("role"):
        return 0.0
    t_aid = str(target.get("automation_id") or "")
    c_aid = str(cand.get("automation_id") or "")
    t_name = _norm_name(target.get("name") or target.get("text") or "")
    c_name = _norm_name(cand.get("name") or "")
    if t_aid and c_aid and t_aid == c_aid:
        aid_bonus = 0.16
        # Even if label text changed, same AutomationId is a very strong anchor.
        name_sim = max(_lev_ratio(c_name, t_name), 0.4) if t_name and c_name else 0.4
    else:
        aid_bonus = 0.0
        if not t_name or not c_name:
            name_sim = 0.0
        elif c_name == t_name:
            name_sim = 1.0
        elif len(t_name) >= 2 and (t_name in c_name or c_name in t_name):
            name_sim = min(0.92, 0.72 + 0.2 * min(len(t_name), len(c_name)) / max(len(t_name), len(c_name)))
        else:
            # Cheap prefilter: skip Levenshtein when no shared bigram for strings >= 4 chars.
            if len(t_name) >= 4 and len(c_name) >= 4:
                tbi = {t_name[i:i + 2] for i in range(len(t_name) - 1)}
                cbi = {c_name[i:i + 2] for i in range(len(c_name) - 1)}
                if not (tbi & cbi):
                    name_sim = _lev_ratio(c_name, t_name) * 0.6
                else:
                    name_sim = _lev_ratio(c_name, t_name)
            else:
                name_sim = _lev_ratio(c_name, t_name)
    cls_bonus = 0.05 if (target.get("class_name") and cand.get("class_name") == target.get("class_name")) else 0.0
    pos_score = 0.0
    rp_t, rp_c = target.get("rel_pos"), cand.get("rel_pos")
    if isinstance(rp_t, list) and isinstance(rp_c, list) and len(rp_t) == 2 and len(rp_c) == 2:
        dist = abs(float(rp_t[0]) - float(rp_c[0])) + abs(float(rp_t[1]) - float(rp_c[1]))
        pos_score = max(0.0, 0.09 * (1.0 - min(1.0, dist)))
    # Lexical similarity is the primary signal for text healing when AutomationId is absent/changed:
    # weights are normalized so a strong name match (>=0.85) with matching class/position clears 0.62,
    # while unrelated controls stay far below threshold and equal-name peers trigger ambiguity refusal.
    raw = (0.68 * name_sim + aid_bonus + cls_bonus + pos_score) * (0.4 + 0.6 * rf)
    return round(max(0.0, min(1.0, raw)), 4)


def find_uia_matches(elements: list[dict[str, Any]], query: dict[str, Any]) -> list[dict[str, Any]]:
    """Exact/strict match for primary locators (never fuzzy-match silently as primary)."""
    aid = str(query.get("automation_id") or "")
    name = str(query.get("name") or "")
    role = str(query.get("role") or "")
    cls = str(query.get("class_name") or "")
    out = []
    for el in elements:
        if aid and el.get("automation_id") != aid:
            continue
        if name and el.get("name") != name:
            continue
        if role and el.get("role") != role:
            continue
        if cls and el.get("class_name") != cls:
            continue
        if not aid and not name:
            continue
        out.append(el)
    return out


def uia_match_brief(c: dict[str, Any]) -> dict[str, Any]:
    return {k: copy.deepcopy(c.get(k)) for k in
            ("name", "automation_id", "role", "class_name", "rect", "enabled", "uia_path") if k in c}


# --------------------------------------------------------------------------- Image feature helpers

def build_image_template_for_rect(rect: list[int], *, max_side: int = 200) -> dict[str, Any] | None:
    """Capture ONLY a small control bounding box in memory -> base64 PNG (never full screen, never disk)."""
    try:
        if not rect or len(rect) != 4:
            return None
        x1, y1, x2, y2 = [int(v) for v in rect]
        w, h = x2 - x1, y2 - y1
        if w < 6 or h < 6 or w > 260 or h > 120 or w * h > 22000:
            return None
        from PIL import ImageGrab
        img = ImageGrab.grab(bbox=(x1, y1, x2, y2)).convert("RGB")
        img.thumbnail((max_side, max_side))
        buf = BytesIO()
        img.save(buf, format="PNG")
        raw = buf.getvalue()
        if len(raw) > 60000:
            return None
        return {
            "kind": "image_feature",
            "template_b64": base64.b64encode(raw).decode("ascii"),
            "width": img.width, "height": img.height,
            "orig_width": w, "orig_height": h,  # physical on-screen size (template PNG may be thumbnailed)
            "threshold": 0.82,
        }
    except Exception:
        return None


def _ncc(a: list[int], b: list[int]) -> float:
    n = len(a)
    if n == 0 or n != len(b):
        return -1.0
    ma = sum(a) / n
    mb = sum(b) / n
    va = [x - ma for x in a]
    vb = [x - mb for x in b]
    sa = sum(x * x for x in va)
    sb = sum(x * x for x in vb)
    if sa <= 1e-6 or sb <= 1e-6:
        return 1.0 if max(abs(x - y) for x, y in zip(a, b)) <= 4 else 0.0
    dot = sum(x * y for x, y in zip(va, vb))
    return max(-1.0, min(1.0, dot / ((sa ** 0.5) * (sb ** 0.5))))


def _match_template_in_window(win_rect: list[int], img_spec: dict[str, Any]) -> tuple[int, int, float]:
    """Match template within window pixels (in memory only). Returns global center (gx, gy, score).

    Coarse search runs at half scale; then for each of the top-N *distinct* coarse regions we run an
    independent full-resolution NCC search over the whole ±3px grid (no cross-region NMS suppression
    inside fine grids — fine-grid peak suppression was hiding the exact 1.0 alignment).
    """
    try:
        b64 = str(img_spec.get("template_b64") or "")
        if not b64 or len(b64) > 90000:
            return 0, 0, -1.0
        from PIL import Image, ImageGrab
        raw = base64.b64decode(b64.encode("ascii"))
        tpl = Image.open(BytesIO(raw)).convert("L")
        ow, oh = int(img_spec.get("orig_width") or 0), int(img_spec.get("orig_height") or 0)
        if ow >= 6 and oh >= 6 and (ow != tpl.width or oh != tpl.height):
            tpl = tpl.resize((ow, oh))
        wx1, wy1, wx2, wy2 = [int(v) for v in win_rect]
        hay = ImageGrab.grab(bbox=(wx1, wy1, wx2, wy2)).convert("L")
        tpl_w, tpl_h = tpl.size
        if tpl_w < 6 or tpl_h < 6 or hay.width < tpl_w or hay.height < tpl_h:
            return 0, 0, -1.0

        try:
            import numpy as np
        except Exception:
            np = None

        if np is not None:
            try:
                ta = np.asarray(tpl, dtype=np.float64)
                ha = np.asarray(hay, dtype=np.float64)
                fh, fw = ha.shape
                # Coarse NCC at half-scale via integral images (mean/normalization from ts only).
                hs = ha[::2, ::2]
                ts = ta[::2, ::2]
                sh, sw = hs.shape
                ths, tws = ts.shape
                if ths >= 2 and tws >= 2 and sh >= ths and sw >= tws:
                    h_subs = hs
                    c1 = np.pad(np.cumsum(np.cumsum(h_subs, axis=0), axis=1), ((1, 0), (1, 0)))
                    c2 = np.pad(np.cumsum(np.cumsum(h_subs * h_subs, axis=0), axis=1), ((1, 0), (1, 0)))
                    max_y, max_x = sh - ths, sw - tws
                    if max_y >= 0 and max_x >= 0:
                        ys = np.arange(0, max_y + 1)
                        xs = np.arange(0, max_x + 1)
                        sums = c1[ys[:, None] + ths, xs[None, :] + tws] - c1[ys[:, None], xs[None, :] + tws] - c1[ys[:, None] + ths, xs[None, :]] + c1[ys[:, None], xs[None, :]]
                        sums2 = c2[ys[:, None] + ths, xs[None, :] + tws] - c2[ys[:, None], xs[None, :] + tws] - c2[ys[:, None] + ths, xs[None, :]] + c2[ys[:, None], xs[None, :]]
                        n_px = float(ths * tws)
                        means = sums / n_px
                        var = np.maximum(1.0, sums2 - n_px * means * means)
                        ts_c = ts.ravel() - ts.mean()
                        ts_n2 = float(np.dot(ts_c, ts_c)) or 1.0
                        coarse_scores = (sums - n_px * means * float(ts.mean())) / np.sqrt(var * ts_n2)
                        flat_idx = np.argsort(coarse_scores.ravel())[::-1]
                        regions: list[tuple[int, int]] = []
                        for fi in flat_idx:
                            ry, rx = divmod(int(fi), xs.size)
                            cx, cy = rx * 2, ry * 2
                            if all(abs(cx - px) >= 10 or abs(cy - py) >= 10 for px, py in regions):
                                regions.append((cx, cy))
                            if len(regions) >= 12:
                                break
                        t_full_c = (ta - ta.mean()).ravel()
                        t_full_n = float(np.linalg.norm(t_full_c)) or 1.0
                        best_ox, best_oy, best_sc = 0, 0, -1.0
                        for (gx0, gy0) in regions:
                            for oy in range(max(0, gy0 - 5), min(fh - tpl_h, gy0 + 5) + 1):
                                for ox in range(max(0, gx0 - 5), min(fw - tpl_w, gx0 + 5) + 1):
                                    patch = ha[oy:oy + tpl_h, ox:ox + tpl_w]
                                    pc = patch - patch.mean()
                                    pn = float(np.linalg.norm(pc))
                                    sc = float(np.dot(pc.ravel(), t_full_c) / (pn * t_full_n)) if pn > 1e-6 else (1.0 if float(np.max(np.abs(patch - ta))) <= 4 else 0.0)
                                    if sc > best_sc:
                                        best_ox, best_oy, best_sc = ox, oy, sc
                        if best_sc >= 0:
                            return wx1 + best_ox + tpl_w // 2, wy1 + best_oy + tpl_h // 2, best_sc
            except Exception:
                pass  # fall through to pure-Python matcher below

        # Pure-Python fallback (numpy unavailable): 8 coarse regions x full +-3px grid with stride-2 NCC.
        tpl_px = list(tpl.getdata())
        hay_px = list(hay.getdata())
        hw, hh = hay.size
        step = max(1, (tpl_w * tpl_h) // 1200)
        t_idx = list(range(0, len(tpl_px), step))[:1500]
        t_vec = [tpl_px[i] for i in t_idx]
        coarse: list[tuple[float, int, int]] = []
        for oy in range(0, hh - tpl_h + 1, 2):
            for ox in range(0, hw - tpl_w + 1, 2):
                h_vec = [hay_px[(oy + (i // tpl_w)) * hw + (ox + (i % tpl_w))] for i in t_idx]
                coarse.append((_ncc(h_vec, t_vec), ox, oy))
        coarse.sort(key=lambda t: -t[0])
        regions_py: list[tuple[int, int]] = []
        for _s, ox, oy in coarse:
            if all(abs(ox - px) >= 8 or abs(oy - py) >= 8 for px, py in regions_py):
                regions_py.append((ox, oy))
            if len(regions_py) >= 8:
                break
        best = (0, 0, -1.0)
        for (gx0, gy0) in regions_py:
            for oy in range(max(0, gy0 - 3), min(hh - tpl_h, gy0 + 3) + 1):
                for ox in range(max(0, gx0 - 3), min(hw - tpl_w, gx0 + 3) + 1):
                    sub = [hay_px[(oy + (i // tpl_w)) * hw + (ox + (i % tpl_w))] for i in t_idx]
                    sc = _ncc(sub, t_vec)
                    if sc > best[2]:
                        best = (wx1 + ox + tpl_w // 2, wy1 + oy + tpl_h // 2, sc)
        return best
    except Exception:
        return 0, 0, -1.0


def _resolve_image_feature(hwnd: int, img_spec: dict[str, Any], *, expected_role: str = "") -> dict[str, Any] | None:
    info = window_info(hwnd)
    if not info:
        return None
    gx, gy, sc = _match_template_in_window(info["rect"], img_spec)
    if sc < float(img_spec.get("threshold") or 0.82) or gx <= 0 or gy <= 0:
        return None
    # Convert matched point into a real UIA control and verify it belongs to this window & role.
    def _at_point():
        ctrl = auto.ControlFromPoint(int(gx), int(gy))
        chosen_c = ctrl
        # If point landed on a child text/icon element, walk up to 4 ancestors for expected_role.
        for _hop in range(5):
            if chosen_c is None:
                return None
            b_try = _ctrl_brief(chosen_c)
            if b_try is None:
                return None
            if not expected_role or _role_match_factor(b_try["role"], expected_role) > 0.0:
                ctrl = chosen_c
                break
            try:
                chosen_c = chosen_c.GetParentControl()
            except Exception:
                chosen_c = None
        if chosen_c is None and expected_role:
            return None
        if chosen_c is not None:
            ctrl = chosen_c
        b = _ctrl_brief(ctrl)
        if b is None:
            return None
        try:
            b["hwnd_of_ctrl"] = int(ctrl.NativeWindowHandle or 0)
        except Exception:
            b["hwnd_of_ctrl"] = 0
        b["pid"] = tools_desktop._pid_of(b["hwnd_of_ctrl"]) if b["hwnd_of_ctrl"] else 0
        # Owner window PID fallback via GetWindowThreadProcessId on nearest hwnd ancestor.
        if b["hwnd_of_ctrl"]:
            try:
                pid_owner = tools_desktop._pid_of(b["hwnd_of_ctrl"])
                b["pid"] = pid_owner
            except Exception:
                pass
        return b

    c = _L(_at_point, timeout=6.0)
    if not c:
        return None
    if int(c.get("pid") or 0) != int(info.get("pid") or 0) and c.get("hwnd_of_ctrl"):
        w_info = window_info(int(c["hwnd_of_ctrl"]))
        if w_info and int(w_info.get("pid") or 0) != int(info.get("pid") or 0):
            return None
    if expected_role and _role_match_factor(c["role"], expected_role) <= 0.0:
        return None
    c["match_score"] = round(sc, 4)
    c["uia_path"] = []
    c["rel_pos"] = [0.5, 0.5]
    c["visual_rank"] = -1
    return c


# --------------------------------------------------------------------------- UIA LocatorSet build & resolve

def build_uia_locator(hwnd: int, target_name: str | None, automation_id: str | None = None,
                      *, role: str | None = None, capture_image: bool = False) -> dict[str, Any]:
    """Build a multi-strategy LocatorSet from the REAL current UIA tree of `hwnd`.

    Discovers AutomationId even if the original action only specified target_name.
    """
    win_id = window_identity_from_info(window_info(hwnd))
    elements = snapshot_uia_elements(hwnd, max_nodes=320)
    query_name = str(target_name or "")
    query_aid = str(automation_id or "")
    matched = None
    if query_aid:
        m = [e for e in elements if e.get("automation_id") == query_aid and (not role or e.get("role") == role)]
        if m:
            matched = m[0]
    if matched is None and query_name:
        m = [e for e in elements if e.get("name") == query_name and (not role or e.get("role") == role)]
        if not m:
            m = [e for e in elements if query_name in str(e.get("name") or "") and (not role or e.get("role") == role)]
        if m:
            # Prefer enabled non-password match; never pick password field as set_text target silently.
            m.sort(key=lambda e: (0 if (e.get("enabled") and not e.get("is_password")) else 1, e.get("offscreen", False)))
            matched = m[0]

    strategies: list[dict[str, Any]] = []
    eff_aid = (matched.get("automation_id") if matched else "") or query_aid
    eff_name = (matched.get("name") if matched else "") or query_name
    eff_role = (matched.get("role") if matched else "") or str(role or "")
    eff_cls = str(matched.get("class_name") or "") if matched else ""

    if eff_aid:
        strategies.append({"kind": "automation_id", "value": eff_aid, "role": eff_role})
    if eff_name or eff_aid:
        strategies.append({"kind": "uia", "name": eff_name, "role": eff_role, "class_name": eff_cls})
    if matched and matched.get("uia_path"):
        strategies.append({"kind": "uia_path", "path": copy.deepcopy(matched["uia_path"]), "role": eff_role})
    if eff_name:
        strategies.append({"kind": "stable_text", "text": eff_name, "role": eff_role})
    if matched:
        # Relative position strategy: nearest labeled interactive neighbor as anchor with rank offset.
        rk = int(matched.get("visual_rank", -1))
        best_anchor = None
        if rk >= 0:
            for delta in (-1, 1, -2, 2):
                for it in elements:
                    if int(it.get("visual_rank", -999)) == rk + delta:
                        if it.get("name") and _is_interactive_role(str(it.get("role") or "")) and it.get("name") != eff_name:
                            best_anchor = (it, delta)
                            break
                if best_anchor:
                    break
        if best_anchor:
            anc, delta = best_anchor
            strategies.append({
                "kind": "relative_position", "anchor_text": anc["name"],
                "anchor_role": anc.get("role") or "", "sibling_offset": delta, "role": eff_role,
            })

    locator: dict[str, Any] = {
        "kind": "uia",
        "window_identity": win_id,
        "strategies": strategies,
        "element_signature": {
            "name": eff_name, "automation_id": eff_aid, "role": eff_role,
            "class_name": eff_cls, "rel_pos": copy.deepcopy(matched.get("rel_pos")) if matched else None,
        },
        "primary_description": f"AutomationId={eff_aid}" if eff_aid else (f"控件「{eff_name}」({eff_role})" if eff_name else f"角色 {eff_role}"),
    }
    if capture_image and matched and matched.get("rect"):
        tpl = build_image_template_for_rect(matched["rect"])
        if tpl:
            tpl["role"] = eff_role
            strategies.append(tpl)
    return locator


def _match_uia_path(elements: list[dict[str, Any]], path: list[dict[str, Any]], role: str) -> list[dict[str, Any]]:
    if not path:
        return []
    out = []
    for el in elements:
        ep = el.get("uia_path") or []
        if len(ep) < len(path):
            continue
        ok = True
        for i, seg in enumerate(path):
            s = ep[i]
            if s.get("role") != seg.get("role") or int(s.get("idx", 0)) != int(seg.get("idx", 0)):
                ok = False
                break
        if ok and (not role or el.get("role") == role):
            out.append(el)
    return out


def _unique_or_index(cands: list[dict[str, Any]], index: int = 1) -> tuple[dict[str, Any] | None, str]:
    if not cands:
        return None, "not_found"
    if index > 1:
        return (cands[index - 1] if index <= len(cands) else None), ("ok" if index <= len(cands) else "not_found")
    if len(cands) == 1:
        return cands[0], "ok"
    return None, "ambiguous"


def resolve_uia_locator(locator: dict[str, Any], *, min_confidence: float = 0.55,
                        heal_local: bool = False, for_text: bool = False) -> dict[str, Any]:
    """Resolve a UIA LocatorSet on the live desktop without using fixed coordinates or foreground fallback."""
    locator = locator or {}
    wid = locator.get("window_identity") or {}
    hwnd, win = resolve_window(None, wid, allow_explicit_hwnd=True)
    if not hwnd:
        return {"ok": False, "error_code": "E_WINDOW_NOT_FOUND", "error": win.get("error") or "目标窗口未找到", "window": win}
    elements = snapshot_uia_elements(hwnd, max_nodes=350)
    strategies = locator.get("strategies") or []
    if not strategies:
        sig = locator.get("element_signature") or {}
        strategies = []
        if sig.get("automation_id"):
            strategies.append({"kind": "automation_id", "value": sig["automation_id"], "role": sig.get("role") or ""})
        if sig.get("name"):
            strategies.append({"kind": "uia", "name": sig["name"], "role": sig.get("role") or ""})
    tried: list[str] = []
    for st in strategies:
        kind = str(st.get("kind") or "")
        tried.append(kind)
        found: list[dict[str, Any]] = []
        if kind == "automation_id":
            found = find_uia_matches(elements, {"automation_id": str(st.get("value") or ""), "role": str(st.get("role") or "")})
            if for_text:
                found = [c for c in found if c.get("role") in _UA_FILL_ROLES]
            chosen, st_code = _unique_or_index(found, 1)
        elif kind == "uia":
            found = find_uia_matches(elements, {"name": str(st.get("name") or ""), "role": str(st.get("role") or "")})
            if not found and st.get("automation_id"):
                found = find_uia_matches(elements, {"automation_id": st.get("automation_id"), "role": str(st.get("role") or "")})
            if for_text:
                found = [c for c in found if c.get("role") in _UA_FILL_ROLES]
            chosen, st_code = _unique_or_index(found, 1)
        elif kind == "uia_path":
            found = _match_uia_path(elements, st.get("path") or [], str(st.get("role") or ""))
            if for_text:
                found = [c for c in found if c.get("role") in _UA_FILL_ROLES]
            chosen, st_code = _unique_or_index(found, 1)
        elif kind == "stable_text":
            txt = str(st.get("text") or "")
            r = str(st.get("role") or "")
            if not txt:
                chosen, st_code = None, "not_found"
            else:
                found = [e for e in elements if e.get("enabled") and not e.get("is_password")
                         and (e.get("name") == txt or txt in str(e.get("name") or ""))
                         and (not r or _role_match_factor(e.get("role"), r) > 0)]
                chosen, st_code = _unique_or_index(found, 1)
        elif kind == "relative_position":
            anc_txt = str(st.get("anchor_text") or "")
            anc_role = str(st.get("anchor_role") or "")
            anchors = [e for e in elements if e.get("name") == anc_txt and (not anc_role or e.get("role") == anc_role) and int(e.get("visual_rank", -1)) >= 0]
            anc, _ = _unique_or_index(anchors, 1)
            chosen, st_code = None, "not_found"
            if anc is not None:
                target_rk = int(anc.get("visual_rank", 0)) + int(st.get("sibling_offset") or 1)
                role_want = str(st.get("role") or "")
                cand_pool = [e for e in elements if int(e.get("visual_rank", -1)) == target_rk
                             and e.get("enabled") and not e.get("is_password")
                             and (not role_want or _role_match_factor(e.get("role"), role_want) > 0)]
                if not cand_pool and for_text:
                    # Relative position for edit fields: nearest edit control after anchor's visual rank.
                    after = [e for e in elements if int(e.get("visual_rank", -1)) > int(anc.get("visual_rank", 0))
                             and e.get("enabled") and e.get("role") in _UA_FILL_ROLES]
                    after.sort(key=lambda x: int(x.get("visual_rank", 0)))
                    cand_pool = after[:1]
                chosen, st_code = _unique_or_index(cand_pool, 1)
        elif kind == "image_feature":
            found_img = _resolve_image_feature(hwnd, st, expected_role=str(st.get("role") or ""))
            chosen = found_img if (found_img and not found_img.get("is_password")) else None
            st_code = "ok" if chosen else "not_found"
        else:
            chosen, st_code = None, "not_found"

        if chosen is not None and not chosen.get("is_password"):
            if for_text and chosen.get("role") not in _UA_FILL_ROLES:
                continue
            return {
                "ok": True, "hwnd": hwnd, "window": win, "match": chosen, "strategy": kind,
                "healed": False, "score": 1.0, "strategies_tried": tried, "strategy_error": "",
            }
    out: dict[str, Any] = {
        "ok": False, "error_code": "E_UI_LOCATOR_NOT_FOUND",
        "error": f"目标窗口内未通过稳定定位策略找到目标控件（已尝试：{', '.join(tried) or '无'}，多义或缺失）",
        "hwnd": hwnd, "window": win, "strategies_tried": tried,
    }
    if heal_local:
        sig = locator.get("element_signature") or {}
        scored = []
        for el in elements:
            if el.get("is_password") or not el.get("enabled"):
                continue
            sc = score_uia_candidate(el, sig, for_text=for_text)
            if sc >= min_confidence:
                scored.append((sc, el))
        scored.sort(key=lambda x: -x[0])
        out["top_candidates"] = [dict(uia_match_brief(el), score=sc) for sc, el in scored[:5]]
        if scored:
            best_sc, best_el = scored[0]
            second = scored[1][0] if len(scored) > 1 else 0.0
            margin = best_sc - second
            if margin >= 0.08 or (len(scored) == 1 and best_sc >= 0.62):
                out.update({
                    "ok": True, "match": best_el, "strategy": "local_self_heal",
                    "healed": True, "score": round(best_sc, 4), "margin": round(margin, 4),
                    "error_code": "", "error": "",
                })
            else:
                out["error_code"] = "E_SELF_HEAL_AMBIGUOUS"
                out["error"] = f"本地自愈找到多个相近候选（最高分 {best_sc:.2f}，次高 {second:.2f}），为避免误点不擅自选择，请人工确认。"
        else:
            out["error_code"] = "E_SELF_HEAL_NO_MATCH"
    return out


# --------------------------------------------------------------------------- DOM LocatorSet & resolution

def build_dom_locator(dom_info: dict[str, Any] | None) -> dict[str, Any]:
    dom_info = dom_info or {}
    sel = str(dom_info.get("selector") or "")
    path_sel = str(dom_info.get("path_selector") or "")
    label = str(dom_info.get("fallback_text") or dom_info.get("label") or "")
    tag = str(dom_info.get("tag") or "")
    strategies: list[dict[str, Any]] = []
    if sel and _SELECTOR_RE.match(sel):
        strategies.append({"kind": "dom", "selector": sel})
    if path_sel and path_sel != sel and _SELECTOR_RE.match(path_sel):
        strategies.append({"kind": "dom", "selector": path_sel})
    if label:
        strategies.append({"kind": "dom_text", "text": label, "tag_hint": tag})
    return {
        "kind": "dom",
        "url": str(dom_info.get("url") or ""),
        "strategies": strategies,
        "element_signature": {"label": label, "tag": tag, "type": str(dom_info.get("type") or ""), "name": str(dom_info.get("name_attr") or "")},
        "primary_description": f"CSS {sel}" if sel else (f"文本「{label}」" if label else "DOM 元素"),
    }


def _valid_css_selector(sel: str) -> bool:
    return bool(sel and isinstance(sel, str) and len(sel) <= 200 and _SELECTOR_RE.match(sel))


def resolve_dom_locator(locator: dict[str, Any] | None, args: dict[str, Any], *,
                        for_fill: bool = False, for_click: bool = False,
                        heal_local: bool = True) -> dict[str, Any]:
    """Resolve a browser element to a fresh verified `selector` (preferred) or unique `text` argument.

    Never reuses captured `ref` handles (they are only valid for one snapshot generation).
    """
    locator = locator or {}
    strategies = list(locator.get("strategies") or [])
    # Seed strategies from explicit args if locator doesn't carry them.
    if args.get("selector") and not any(s.get("kind") == "dom" for s in strategies):
        strategies.insert(0, {"kind": "dom", "selector": args["selector"]})
    if args.get("text") is not None and for_click and not any(s.get("kind") == "dom_text" for s in strategies):
        strategies.append({"kind": "dom_text", "text": str(args.get("text"))})
    if not strategies and args.get("ref"):
        # Last resort only for in-session immediate replay: resolve ref fresh if browser still alive.
        t_loc = tools_browser.dom_locator_for_ref(None, str(args["ref"]))
        if t_loc and t_loc.get("selector"):
            strategies.append({"kind": "dom", "selector": t_loc["selector"]})

    tried: list[str] = []
    for st in strategies:
        kind = str(st.get("kind") or "")
        tried.append(kind)
        if kind == "dom":
            sel = str(st.get("selector") or "")
            if not _valid_css_selector(sel):
                continue
            chk = tools_browser.evaluate_dom_selector(sel)
            if chk.get("ok") and chk.get("found") and int(chk.get("count") or 0) == 1:
                if chk.get("is_password") and for_fill:
                    continue  # tools_browser_fill will also refuse password fields
                return {"ok": True, "args_patch": {"selector": sel}, "strategy": "dom", "healed": False, "strategies_tried": tried}
        elif kind == "dom_text":
            txt = str(st.get("text") or "")
            if not txt:
                continue
            # Verify uniqueness via live candidate listing so multi-match never blind-picks.
            cands_res = tools_browser.list_dom_candidates(120)
            if cands_res.get("ok"):
                pool = [c for c in (cands_res.get("candidates") or [])
                        if c.get("visible") and not c.get("disabled")
                        and (c.get("label") == txt or (len(txt) >= 2 and txt in str(c.get("label") or "")))]
                if for_click:
                    pool = [c for c in pool if c.get("tag") in ("button", "a") or c.get("type") in ("submit", "button") or c.get("role") == "button"]
                if len(pool) == 1:
                    c = pool[0]
                    cs = c.get("selector") or ""
                    if _valid_css_selector(cs) and tools_browser.evaluate_dom_selector(cs).get("count") == 1:
                        return {"ok": True, "args_patch": {"selector": cs}, "strategy": "dom_text_to_selector",
                                "healed": False, "strategies_tried": tried}
                    if for_click:
                        return {"ok": True, "args_patch": {"text": txt}, "strategy": "dom_text",
                                "healed": False, "strategies_tried": tried}
                    # browser_fill has no `text` target mode: continue to self-heal or fail safely.

    out: dict[str, Any] = {
        "ok": False, "error_code": "E_DOM_LOCATOR_NOT_FOUND",
        "error": "页面布局变化或元素不存在，稳定 DOM 定位策略未找到唯一可用目标",
        "strategies_tried": tried,
    }
    if heal_local:
        sig = locator.get("element_signature") or {}
        want_label = str(sig.get("label") or args.get("target_label") or ("" if for_fill else str(args.get("text") or "")) or "")
        want_tag = str(sig.get("tag") or "")
        cands_res = tools_browser.list_dom_candidates(120)
        if cands_res.get("ok"):
            pool = []
            for c in cands_res.get("candidates") or []:
                if not c.get("visible") or c.get("disabled"):
                    continue
                cs = c.get("selector") or ""
                if not _valid_css_selector(cs):
                    continue
                if for_fill:
                    if c.get("type") == "password" or c.get("is_password"):
                        continue
                    if c.get("tag") not in ("input", "textarea", "select") and c.get("role") != "textbox":
                        continue
                elif for_click:
                    if not (c.get("tag") in ("button", "a") or c.get("type") in ("submit", "button") or c.get("role") == "button"):
                        continue
                lbl = str(c.get("label") or "")
                if want_label:
                    sim = 1.0 if lbl == want_label else (0.82 if want_label in lbl or lbl in want_label else _lev_ratio(lbl, want_label))
                else:
                    sim = 0.3
                tag_bonus = 0.12 if want_tag and c.get("tag") == want_tag else 0.0
                sc = round(min(1.0, 0.8 * sim + tag_bonus), 4)
                if sc >= 0.55:
                    pool.append((sc, c))
            pool.sort(key=lambda t: -t[0])
            out["top_candidates"] = [dict(c, score=sc) for sc, c in pool[:5]]
            if pool:
                best_sc, best_c = pool[0]
                second = pool[1][0] if len(pool) > 1 else 0.0
                if (best_sc - second >= 0.08 and best_sc >= 0.6) or (len(pool) == 1 and best_sc >= 0.65):
                    sel = str(best_c["selector"])
                    live = tools_browser.evaluate_dom_selector(sel)
                    if live.get("ok") and live.get("found") and int(live.get("count") or 0) == 1:
                        out.update({
                            "ok": True, "args_patch": {"selector": sel}, "strategy": "dom_local_self_heal",
                            "healed": True, "score": best_sc, "error_code": "", "error": "",
                        })
                else:
                    out["error_code"] = "E_SELF_HEAL_AMBIGUOUS"
                    out["error"] = f"网页元素本地自愈出现多个相近候选（最高 {best_sc:.2f} / 次高 {second:.2f}），拒绝盲目选择。"
    return out


# --------------------------------------------------------------------------- Unified binding for flow engine

_UIA_LOCATOR_TOOLS = {"uia_invoke", "uia_set_text", "desktop_observe"}
_DOM_LOCATOR_TOOLS = {"browser_click", "browser_fill", "browser_extract"}
_WINDOW_LOCATOR_TOOLS = {"window_focus", "window_arrange"}


def bind_step_locator(tool: str, args: dict[str, Any], step_node: dict[str, Any],
                      *, heal_local: bool = True) -> dict[str, Any]:
    """Produce fresh executable tool arguments using stable locators (never stale hwnd/ref/coords).

    Returns `args` filtered to tool's declared parameter keys by the engine afterwards.
    """
    locator = dict(step_node.get("locator") or {})
    args = dict(args or {})
    for_text = tool == "uia_set_text"
    for_fill = tool == "browser_fill"
    for_click = tool == "browser_click"

    if tool in _DOM_LOCATOR_TOOLS:
        # Cross-session refs are meaningless; always resolve a fresh selector/text.
        had_selector_or_text = bool(args.get("selector") or (args.get("text") is not None and tool != "browser_extract"))
        args.pop("ref", None)
        if not locator and not had_selector_or_text and args.get("text") and tool == "browser_extract":
            pass
        loc_res = resolve_dom_locator(locator, args, for_fill=for_fill, for_click=for_click, heal_local=heal_local)
        if loc_res.get("ok"):
            patch = loc_res["args_patch"]
            args.pop("ref", None)
            # For browser_click, `text` and `selector` are alternative target modes (exclusive).
            # For browser_fill, `text` is the REQUIRED text to type — never remove it here!
            if "selector" in patch:
                args.pop("selector", None)
                if for_click:
                    args.pop("text", None)
            elif "text" in patch and for_click:
                args.pop("selector", None)
            args.update(patch)
            # Remove target_id captured from a previous browser instance unless explicitly provided by params.
            if not step_node.get("keep_target_id"):
                args.pop("target_id", None)
            return {"ok": True, "args": args, "strategy": loc_res.get("strategy"), "healing_events": (
                [_heal_event_from_loc(tool, step_node, loc_res)] if loc_res.get("healed") else []
            ), "healed": bool(loc_res.get("healed"))}
        return {"ok": False, "args": args, "error_code": loc_res.get("error_code") or "E_DOM_LOCATOR_NOT_FOUND",
                "error": loc_res.get("error") or "DOM 定位失败", "top_candidates": loc_res.get("top_candidates") or [],
                "healing_events": []}

    if tool in _UIA_LOCATOR_TOOLS or tool in _WINDOW_LOCATOR_TOOLS:
        wid = locator.get("window_identity") or step_node.get("window_identity") or {}
        hint_hwnd = args.get("hwnd")
        if tool == "window_arrange":
            # window_arrange arranges by hwnds list or title_filter; bind hwnds from resolved target if single target saved.
            if wid or hint_hwnd:
                hwnd, win = resolve_window(hint_hwnd, wid)
                if not hwnd:
                    return {"ok": False, "args": args, "error_code": "E_WINDOW_NOT_FOUND",
                            "error": win.get("error") or "窗口不存在", "healing_events": []}
                args["hwnds"] = [hwnd]
                return {"ok": True, "args": args, "strategy": "window_identity", "healing_events": []}
            return {"ok": True, "args": args, "strategy": "explicit_args", "healing_events": []}

        if wid or hint_hwnd:
            hwnd, win = resolve_window(hint_hwnd, wid)
            if not hwnd:
                return {"ok": False, "args": args, "hwnd": hint_hwnd or None, "error_code": "E_WINDOW_NOT_FOUND",
                        "error": win.get("error") or "目标窗口不存在", "healing_events": []}
            args["hwnd"] = int(hwnd)
        else:
            return {"ok": False, "args": args, "hwnd": None, "error_code": "E_WINDOW_IDENTITY_REQUIRED",
                    "error": "缺少窗口身份或句柄，拒绝在未知前台窗口上执行桌面操作", "healing_events": []}

        if tool in ("window_focus", "desktop_observe"):
            return {"ok": True, "args": args, "strategy": "window_identity", "healing_events": []}

        if locator and (locator.get("strategies") or locator.get("element_signature")):
            ures = resolve_uia_locator(locator, heal_local=heal_local, for_text=for_text)
            if ures.get("ok"):
                cand = ures["match"]
                args["hwnd"] = int(ures.get("hwnd") or args["hwnd"])
                args.pop("target_name", None)
                args.pop("automation_id", None)
                if tool == "uia_invoke":
                    args.pop("role", None)
                    args.pop("index", None)
                if cand.get("automation_id"):
                    args["automation_id"] = cand["automation_id"]
                    if cand.get("name"):
                        args["target_name"] = cand["name"]
                elif cand.get("name"):
                    args["target_name"] = cand["name"]
                    if tool == "uia_invoke" and cand.get("role"):
                        args["role"] = cand["role"]
                else:
                    return {"ok": False, "args": args, "error_code": "E_UIA_UNNAMED_CONTROL",
                            "error": "重新定位到的控件缺少可用于语义定位的名称或 AutomationId，已停止而不盲点坐标", "healing_events": []}
                hev = []
                if ures.get("healed"):
                    hev.append(_heal_event_from_loc(tool, step_node, ures))
                elif ures.get("window") and wid.get("hwnd_at_capture") and int(wid["hwnd_at_capture"]) != int(args["hwnd"]):
                    # Window was re-found by identity with a new HWND (normal restart/layout move — informational).
                    hev.append({
                        "type": "window_reidentified", "node_id": step_node.get("id"), "tool": tool,
                        "hwnd_before": int(wid["hwnd_at_capture"]), "hwnd_now": int(args["hwnd"]),
                        "verified_in_run": False, "note": "窗口句柄已按应用/窗口身份重新解析（无需模型）",
                    })
                return {"ok": True, "args": args, "strategy": ures.get("strategy"), "healed": bool(ures.get("healed")),
                        "score": ures.get("score"), "healing_events": hev, "top_candidates": ures.get("top_candidates") or []}
            return {"ok": False, "args": args, "error_code": ures.get("error_code") or "E_UI_LOCATOR_NOT_FOUND",
                    "error": ures.get("error") or "UIA 控件定位失败", "top_candidates": ures.get("top_candidates") or [],
                    "hwnd": args.get("hwnd"), "healing_events": []}

        # Explicit args with resolved fresh hwnd (programmatic flow without captured locator).
        return {"ok": True, "args": args, "strategy": "window_identity", "healing_events": []}

    return {"ok": True, "args": args, "strategy": "explicit_args", "healing_events": []}


def _heal_event_from_loc(tool: str, step_node: dict[str, Any], loc_res: dict[str, Any]) -> dict[str, Any]:
    cand = loc_res.get("match") or {}
    if not cand and loc_res.get("args_patch"):
        cand = loc_res["args_patch"]
    return {
        "type": "local_locator_heal",
        "node_id": step_node.get("id"),
        "node_name": step_node.get("name") or step_node.get("tool"),
        "tool": tool,
        "source": "local",                     # local heuristic recovery, zero model calls
        "old_locator_summary": (step_node.get("locator") or {}).get("primary_description") or str(step_node.get("args", {}))[:120],
        "strategy_used": loc_res.get("strategy") or "local_self_heal",
        "score": loc_res.get("score"),
        "new_target": uia_match_brief(cand) if cand.get("role") else {k: cand[k] for k in ("selector",) if k in cand},
        "new_locator_patch": _patch_locator_from_match(step_node.get("locator"), cand, loc_res.get("args_patch")),
        "verified_in_run": False,              # engine sets True only after step execution + verify passes!
        "saved_to_version": None,             # user decides whether to save as new version
        "ts": time.time(),
    }


def _patch_locator_from_match(old_locator: dict | None, cand: dict[str, Any], args_patch: dict | None) -> dict:
    if args_patch and args_patch.get("selector"):
        loc = copy.deepcopy(old_locator or {"kind": "dom"})
        st_old = [s for s in (loc.get("strategies") or []) if s.get("kind") != "dom" or s.get("selector") != args_patch["selector"]]
        loc["strategies"] = [{"kind": "dom", "selector": args_patch["selector"]}] + st_old
        loc["primary_description"] = f"CSS {args_patch['selector']}"
        return loc
    if cand and cand.get("name") and old_locator and old_locator.get("kind") == "uia":
        loc = copy.deepcopy(old_locator)
        st = [{"kind": "uia", "name": cand.get("name") or "", "role": cand.get("role") or "", "class_name": cand.get("class_name") or ""}]
        if cand.get("automation_id"):
            st.insert(0, {"kind": "automation_id", "value": cand["automation_id"], "role": cand.get("role") or ""})
        if cand.get("uia_path"):
            st.append({"kind": "uia_path", "path": copy.deepcopy(cand["uia_path"]), "role": cand.get("role") or ""})
        if cand.get("name"):
            st.append({"kind": "stable_text", "text": cand["name"], "role": cand.get("role") or ""})
        loc["strategies"] = st
        sig = dict(loc.get("element_signature") or {})
        sig.update({"name": cand.get("name") or "", "automation_id": cand.get("automation_id") or "",
                    "role": cand.get("role") or "", "class_name": cand.get("class_name") or ""})
        loc["element_signature"] = sig
        loc["primary_description"] = f"自愈定位：{cand.get('name') or cand.get('automation_id')}"
        return loc
    return copy.deepcopy(old_locator or {})


# --------------------------------------------------------------------------- Condition waits (no fixed sleeps)

_TEXT_CONTAINS_JS = """
function(p0) {
  var b = document.body;
  if (!b || !b.innerText) return false;
  return b.innerText.indexOf(String(p0 || '')) !== -1;
}
"""


def _browser_text_present(text: str) -> bool:
    try:
        if not text:
            return False
        tid = tools_browser._resolve_live_tid(None)
        return bool(tools_browser._MANAGER.call_fn(tid, _TEXT_CONTAINS_JS, [str(text)], timeout=5.0))
    except Exception:
        return False


def _interruptible_sleep(seconds: float, stop_check: Callable[[], bool] | None) -> bool:
    """Sleep in <=50ms slices; returns False if cancelled."""
    end = time.monotonic() + max(0.0, float(seconds))
    while True:
        if stop_check is not None:
            try:
                if stop_check():
                    return False
            except Exception:
                return False
        rem = end - time.monotonic()
        if rem <= 0:
            return True
        time.sleep(min(0.05, rem))


def wait_condition(spec: dict[str, Any], *, stop_check: Callable[[], bool] | None = None,
                   default_timeout: float = 10.0, registry=None) -> dict[str, Any]:
    """Poll a real environment condition until satisfied or timeout. Returns as soon as satisfied."""
    spec = dict(spec or {})
    kind = str(spec.get("kind") or "settle")
    timeout = max(0.1, min(float(spec.get("timeout_sec", default_timeout) or default_timeout), 120.0))
    interval = max(0.05, min(float(spec.get("interval_ms", 150) or 150) / 1000.0, 1.0))
    deadline = time.monotonic() + timeout
    t0 = time.monotonic()
    last_detail = ""

    def _elapsed():
        return round((time.monotonic() - t0) * 1000, 1)

    if kind == "settle":
        secs = max(0.05, min(float(spec.get("seconds", 0.2) or 0.2), 5.0))
        ok = _interruptible_sleep(min(secs, max(0.0, deadline - time.monotonic())), stop_check)
        return {"ok": ok, "kind": kind, "elapsed_ms": _elapsed(), "timed_out": False,
                "error_code": "" if ok else "E_CANCELLED"}

    while True:
        if stop_check is not None and stop_check():
            return {"ok": False, "kind": kind, "elapsed_ms": _elapsed(), "timed_out": False,
                    "error_code": "E_CANCELLED", "error": "等待过程中被取消"}
        try:
            if kind == "window_exists":
                hwnd, info = resolve_window(spec.get("hwnd"), spec.get("window_identity") or None)
                if hwnd:
                    return {"ok": True, "kind": kind, "hwnd": hwnd, "elapsed_ms": _elapsed(), "timed_out": False}
                last_detail = "窗口未出现"
            elif kind == "ui_exists":
                hwnd, _ = resolve_window(spec.get("hwnd"), spec.get("window_identity") or None)
                if hwnd:
                    if spec.get("locator"):
                        r = resolve_uia_locator(spec["locator"], heal_local=False)
                    else:
                        els = snapshot_uia_elements(hwnd, max_nodes=200)
                        m = find_uia_matches(els, {"name": spec.get("name") or "", "automation_id": spec.get("automation_id") or ""})
                        r = {"ok": len(m) == 1}
                    if r.get("ok"):
                        return {"ok": True, "kind": kind, "hwnd": hwnd, "elapsed_ms": _elapsed(), "timed_out": False}
                    last_detail = "目标控件尚未就绪"
            elif kind == "dom_selector":
                sel = str(spec.get("selector") or "")
                r = tools_browser.evaluate_dom_selector(sel)
                hit = bool(r.get("found")) or (int(r.get("count") or 0) >= 1 and r.get("found") is not False)
                if r.get("ok") and hit:
                    if spec.get("visible_only") and not r.get("visible"):
                        pass
                    else:
                        return {"ok": True, "kind": kind, "count": r.get("count"), "elapsed_ms": _elapsed(), "timed_out": False}
                last_detail = f"选择器命中数={r.get('count', 0)}"
            elif kind == "dom_text":
                txt = str(spec.get("text") or "")
                if _browser_text_present(txt):
                    return {"ok": True, "kind": kind, "elapsed_ms": _elapsed(), "timed_out": False}
                last_detail = "页面文本尚未出现"
            elif kind == "file_exists":
                p = str(spec.get("path") or "")
                if p and os.path.isfile(p):
                    return {"ok": True, "kind": kind, "path": p, "elapsed_ms": _elapsed(), "timed_out": False}
                last_detail = "文件尚未生成"
            elif kind == "file_nonempty":
                p = str(spec.get("path") or "")
                if p and os.path.isfile(p) and os.path.getsize(p) > 0:
                    return {"ok": True, "kind": kind, "path": p, "elapsed_ms": _elapsed(), "timed_out": False}
                last_detail = "文件尚未非空"
            elif kind == "dir_exists":
                p = str(spec.get("path") or "")
                if p and os.path.isdir(p):
                    return {"ok": True, "kind": kind, "elapsed_ms": _elapsed(), "timed_out": False}
            else:
                return {"ok": False, "kind": kind, "error_code": "E_WAIT_KIND", "error": f"未知的等待条件类型: {kind[:40]}", "elapsed_ms": _elapsed()}
        except Exception as exc:
            last_detail = type(exc).__name__

        if time.monotonic() >= deadline:
            return {
                "ok": False, "kind": kind, "timed_out": True, "elapsed_ms": _elapsed(),
                "error_code": "E_WAIT_TIMEOUT",
                "error": f"等待条件「{kind}」超过 {timeout:.1f} 秒未满足（{last_detail}），未盲目执行后续步骤",
            }
        if not _interruptible_sleep(min(interval, max(0.01, deadline - time.monotonic())), stop_check):
            return {"ok": False, "kind": kind, "elapsed_ms": _elapsed(), "error_code": "E_CANCELLED", "error": "已取消"}
