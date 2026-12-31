"""UIA element digest + deterministic local UIA click command.

* ``capture()`` builds a bounded, numbered digest of the foreground window's
  actionable UIA controls (Name / ControlType / AutomationId / patterns; no values,
  password fields only flagged ``isPassword``).
* ``prompt_text(snapshot)`` renders the digest for the vision model so it can
  answer ``{"action":"press","target":<#N>}`` / ``{"action":"settext","target":N,"text":...}``.
* ``try_local_click(instruction)`` handles simple Chinese commands like
  "点击 保存并记录" without any screenshot/model when the name matches exactly one
  enabled UIA control in the foreground window (otherwise returns None → vision).
"""
from __future__ import annotations

import json
import re
from typing import Any

import host_window

# interactive control types / patterns considered "actionable"
_INTERACTIVE_CT = {
    "Button", "Edit", "Document", "CheckBox", "RadioButton", "ComboBox", "ListItem",
    "MenuItem", "TabItem", "Hyperlink", "SplitButton", "TreeItem", "Spinner", "Slider", "DataItem",
}
_INTERACTIVE_PAT = {
    "InvokePattern", "ValuePattern", "TogglePattern", "SelectionItemPattern",
    "ExpandCollapsePattern", "SelectionPattern",
}


def _short_patterns(patterns: Any) -> list[str]:
    out = []
    for p in patterns or []:
        s = str(p or "")
        if s.endswith("Pattern"):
            s = s[: -len("Pattern")]
        if s:
            out.append(s)
    return out


def capture(max_elements: int = 48, max_depth: int = 6, max_nodes: int = 700,
            exclude_pid: int | None = None, exclude_hwnd: int | None = None) -> dict[str, Any] | None:
    """Capture numbered actionable elements of the current foreground window. None on failure.

    Always skip windows owned by the engine and the pinned Rust host. The
    bar is often the foreground window when the user presses Enter/clicks the
    microphone, so when the foreground window is excluded we fall back to the
    first other normal top-level window in Z order (the window the user was
    actually working in).  ``exclude_pid``/``exclude_hwnd`` add further
    exclusions (e.g. a known self-window handle).
    """
    try:
        from rpa_backend import uia, windows
        aw = windows.active_window()
        blocked_pids = set()
        if exclude_pid is not None:
            try:
                blocked_pids.add(int(exclude_pid))
            except Exception:
                pass
        blocked_hwnds = set()
        if exclude_hwnd is not None:
            try:
                blocked_hwnds.add(int(exclude_hwnd))
            except Exception:
                pass

        def _excluded(w: dict[str, Any]) -> bool:
            try:
                if not host_window.external(w) or int(w.get("pid") or 0) in blocked_pids:
                    return True
                if int(w.get("hwnd") or 0) in blocked_hwnds:
                    return True
            except Exception:
                return True
            return False

        target = aw if (aw and aw.get("hwnd") and not _excluded(aw)) else None
        if target is None:
            if host_window.bound() and (not aw or not host_window.is_bar(aw.get('hwnd'), aw.get('pid'))):
                return None  # a host dialog, stale HWND or failed lookup cannot delegate
            for w in windows.list_windows(visible_only=True) or []:
                try:
                    if not w or not w.get("hwnd") or _excluded(w):
                        continue
                    if w.get("minimized") or not w.get("visible", True):
                        continue
                    if not str(w.get("title") or "").strip():
                        continue
                    bounds = w.get("bounds") or {}
                    if int(bounds.get("width") or 0) <= 0 or int(bounds.get("height") or 0) <= 0:
                        continue
                    target = w
                    break
                except Exception:
                    continue
        if target is None or not target.get("hwnd"):
            return None
        hwnd = int(target["hwnd"])
        if host_window.bound() and not host_window.external(target, windows._window_pid):
            return None
        tree = uia.tree(hwnd, max_depth=max_depth, max_children=60, max_nodes=max_nodes, with_patterns=True)
        window = dict(tree.get("window") or {})
        if (_excluded(window) or window['hwnd'] != hwnd or window['pid'] != target['pid']
                or (host_window.bound() and not host_window.external(window, windows._window_pid))):
            return None
    except Exception:
        return None
    root = tree.get("root") or {}
    try:
        window["className"] = uia.normalize_class_name(window.get("className"))
    except Exception:
        pass
    elements: list[dict[str, Any]] = []
    truncated = bool(tree.get("truncated"))

    def walk(node: dict[str, Any]) -> None:
        nonlocal truncated
        if host_window.is_self(node.get('processId'), node.get('hwnd')):
            return
        if len(elements) >= max_elements:
            truncated = True
            return
        ct = str(node.get("controlType") or "")
        name = str(node.get("name") or "")
        aid = str(node.get("automationId") or "")
        patterns = node.get("patterns") or []
        actionable = bool(set(patterns) & _INTERACTIVE_PAT) or ct in _INTERACTIVE_CT
        visible = bool(node.get("enabled", True)) and not bool(node.get("offscreen", False))
        has_ident = bool(name.strip() or aid.strip())
        # macOS 的 AX 树节点没有 depth 字段（Windows UIA 树才有）；用 path 长度判断是否子节点。
        _depth = node.get("depth")
        if _depth is None:
            _depth = len(node.get("path") or [])
        if _depth > 0 and actionable and visible and has_ident:
            b = node.get("bounds") or {}
            if (b.get("width") or 0) > 0 and (b.get("height") or 0) > 0:
                path = []
                for lv in node.get("path") or []:
                    path.append({
                        "controlType": str(lv.get("controlType") or ""),
                        "name": str(lv.get("name") or ""),
                        "automationId": str(lv.get("automationId") or ""),
                        "className": str(lv.get("className") or ""),
                        "index": int(lv.get("index", -1)),
                    })
                elements.append({
                    "num": len(elements) + 1,
                    "controlType": ct,
                    "name": name[:80],
                    # use the cleaned id from the descriptor path (HWND-derived ids stripped)
                    "automationId": str(path[-1].get("automationId") or "")[:80] if path else aid[:80],
                    "patterns": _short_patterns(patterns),
                    "isPassword": bool(node.get("isPassword")),
                    "descriptor": {"window": window, "path": path, "strict": True},
                })
        for ch in node.get("children") or []:
            if len(elements) >= max_elements:
                truncated = True
                break
            walk(ch)

    walk(root)
    return {"window": {"hwnd": window.get("hwnd"), "title": window.get("title"),
                       "processName": window.get("processName"), "pid": window.get("pid")},
            "elements": elements, "truncated": truncated, "node_count": int(tree.get("nodeCount") or 0)}


def prompt_text(snapshot: dict[str, Any] | None, max_chars: int = 5000) -> str:
    if not snapshot or not snapshot.get("elements"):
        return "（本轮没有可用的 UIA 控件摘要；只能用 0..1000 归一化坐标动作，或先说明无法操作）"
    lines = []
    for e in snapshot.get("elements") or []:
        nm = (e.get("name") or "").replace("\n", " ")[:50]
        bits = f"#{e.get('num')} {e.get('controlType')}"
        if nm:
            bits += f"「{nm}」"
        if e.get("automationId"):
            bits += f" id={str(e.get('automationId'))[:40]}"
        pats = ",".join(e.get("patterns") or [])
        if pats:
            bits += f" [{pats}]"
        if e.get("isPassword"):
            bits += "（密码框，禁止读取/猜测其值）"
        lines.append(bits)
    text = "\n".join(lines)
    if snapshot.get("truncated"):
        text += "\n…（控件摘要已截断；优先用编号控件，找不到再用坐标）"
    return text[:max_chars]


def find_by_name_matches(snapshot: dict[str, Any] | None, name: str) -> list[dict[str, Any]]:
    """All exact-name candidates (used to distinguish ambiguous from not-found)."""
    if not snapshot:
        return []
    want = str(name or "").strip().strip("「」“”\"'‘’ ").strip()
    if not want:
        return []
    cands = []
    for e in snapshot.get("elements") or []:
        en = str(e.get("name") or "").strip()
        if en and (en == want or en.casefold() == want.casefold()):
            cands.append(e)
    return cands


def find_by_name(snapshot: dict[str, Any] | None, name: str) -> dict[str, Any] | None:
    """Exact name match; returns the element only when there is exactly one candidate."""
    cands = find_by_name_matches(snapshot, name)
    return cands[0] if len(cands) == 1 else None


_LOCAL_CLICK_RE = re.compile(
    r"^(?:现在|请你|请|麻烦你|麻烦|帮我|请帮我|你|能不能|可以)?\s*(?:点击|点一下|点击一下|点开|点按|按一下|按下?|click|press)\s*(?:一下)?\s*[「“\"'‘]?(.+?)[」”\"'’]?\s*(?:按钮|按键)?\s*[。.!！?？]?$",
    re.I,
)


def parse_local_click_text(instruction: str) -> str | None:
    """Return the element name for a simple '点击 X' command, or None."""
    t = str(instruction or "").strip()
    if not t or len(t) > 120:
        return None
    # 1) quoted name: the quotes are the explicit intent boundary
    #    e.g. 点击小窗口中的“保存并记录”按钮。 / 点一下「发送」按钮
    for op, cl in (("「", "」"), ("“", "”"), ("『", "』"), ("‘", "’"), ('"', '"'), ("'", "'")):
        if op == cl:
            if t.count(op) != 2:
                continue
            i, j = t.find(op), t.rfind(op)
        else:
            if t.count(op) != 1 or t.count(cl) != 1:
                continue
            i, j = t.find(op), t.find(cl)
        if j <= i:
            continue
        inner = t[i + 1:j].strip()
        if not inner or len(inner) > 40:
            continue
        outside = (t[:i] + " " + t[j + 1:]).strip()
        if any(w in outside for w in ("然后", "接着", "并且", "之后", "同时", "，", ",", ";", "；")):
            return None
        if not re.search(r"(点击|点一下|点按|按一下|按下|click|press)", outside, re.I):
            return None
        rest = outside.lower()
        for w in ("点击一下", "点一下", "点按", "点击", "按一下", "按下", "click", "press"):
            rest = rest.replace(w, " ")
        rest = re.sub(r"(?:小窗口|窗口|界面|屏幕)(?:中|里|上)?(?:的)?", " ", rest)
        for w in ("按钮", "按键", "控件", "那个", "这个", "请帮我", "帮我", "请", "麻烦", "一下", "吧", "的", " "):
            rest = rest.replace(w, " ")
        rest = re.sub(r"[\s，。,.!！?？:：;；~]", "", rest)
        if rest:
            return None
        return inner if inner not in ("这个", "那个", "它", "这里", "那里") else None
    # any quote present but not parsed as a simple command → don't guess
    if any(q in t for q in ("「", "」", "“", "”", "『", "』", "‘", "’", '"', "'")):
        return None
    m = _LOCAL_CLICK_RE.match(t)
    if not m:
        return None
    name = (m.group(1) or "").strip().strip("「」“”\"'‘’ ")
    if not name or len(name) > 40:
        return None
    if name in ("这个", "那个", "它", "这里", "那里", "这儿", "那儿", "这边", "那边", "此处", "这个按钮", "那个按钮", "它按钮"):
        return None
    if name.startswith(("这个", "那个", "这里的", "那里的")):
        return None
    # only a plain name (no sentence connectors / trailing instructions)
    if any(w in name for w in ("，", ",", "然后", "接着", "并且", "把", "之后")):
        return None
    return name


def try_local_click(instruction: str, cfg: dict[str, Any] | None = None,
                    snapshot: dict[str, Any] | None = None,
                    diag: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Deterministic UIA click by exact element name; None → caller should use vision.

    ``snapshot`` lets the caller supply a snapshot captured after the floating
    bar was hidden (and reused for the vision prompt when no local match).
    """
    def _note(reason: str, **extra: Any) -> None:
        if diag is not None:
            diag.clear()
            diag.update({"reason": reason, **extra})

    name = parse_local_click_text(instruction)
    if not name:
        _note("not_click_command")
        return None
    snap = snapshot if snapshot is not None else capture()
    if not snap:
        _note("snapshot_unavailable")
        return None
    matches = find_by_name_matches(snap, name)
    if not matches:
        _note("not_found")
        return None
    if len(matches) > 1:
        # Never guess between same-name controls: caller surfaces a clear
        # clarification instead of passing the screenshot to a vision model.
        _note("ambiguous", count=len(matches))
        return None
    el = matches[0]
    try:
        from actions import validate_action
        action = validate_action({"action": "press", "target": int(el["num"])}, cfg or {}, snap)
    except Exception as exc:  # noqa: BLE001
        _note("invalid_action", error=f"{type(exc).__name__}: {str(exc)[:160]}")
        return None
    _note("ok", count=1)
    return {"route": "uia", "say": f"本地 UIA 点击：{el.get('controlType')}「{el.get('name')}」（无模型/无截图）",
            "actions": [action], "snapshot": snap}


def make_uia_click_action(snapshot: dict[str, Any], num: int, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    from actions import validate_action
    return validate_action({"action": "press", "target": num}, cfg or {}, snapshot)
