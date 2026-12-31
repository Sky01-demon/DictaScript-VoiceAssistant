"""Action schema validation, normalized-coordinate mapping and safe execution.

The local vision model is NOT trusted: every proposed batch is validated here
(action allowlist, normalized coordinates 0..1000, max actions per batch,
blocked hotkeys, app allowlist) before anything touches the desktop.
Execution goes through DictaScript's bundled Windows primitives
(`rpa_backend.desktop_ops`, `procops`) — no new privileged helper is introduced.
"""
from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import math
import re
import sys
import time
import urllib.parse
from typing import Any, Callable

import host_window
from config import ensure_data_dirs  # noqa: F401  (used by callers; kept for convenience)

ALLOWED_ACTIONS = {"click", "move", "scroll", "type", "key", "hotkey", "open", "open_url", "wait", "ask", "done",
                   # UIA 元素动作（Freefall 的 press #N / type #N 思路）：target 只能引用
                   # 服务端本轮生成的 UIA 快照编号，模型不能自带任意描述符。
                   "press", "settext",
                   # r23: local screen annotation + screenshot and safe window close.
                   "draw", "screenshot", "window_close",
                   # r25: drag / canvas stroke and native window move/resize.
                   "drag", "window_transform"}
ALLOWED_BUTTONS = {"left", "right", "middle"}
ALLOWED_DIRECTIONS = {"up", "down", "left", "right"}
SINGLE_KEYS = {
    "enter", "return", "esc", "escape", "tab", "backspace", "delete", "del", "space",
    "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
    "volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack",
} | {f"f{i}" for i in range(1, 13)} | set("abcdefghijklmnopqrstuvwxyz0123456789")
MODIFIERS = {"ctrl", "control", "shift", "alt", "option", "win", "windows", "cmd", "super"}
OPEN_APPS = {
    "calc": "calc.exe",
    "notepad": "notepad.exe",
    "charmap": "charmap.exe",
    "explorer": "explorer.exe",
    "mspaint": "mspaint.exe",
}
# 打开后轮询窗口出现所用的进程名（每个应用可多个候选；参考影刀「等待元素」的有界等待）
OPEN_APP_PROCESS = {
    "calc": ["CalculatorApp.exe", "calc.exe"],
    "notepad": ["notepad.exe"],
    "charmap": ["charmap.exe"],
    "explorer": ["explorer.exe"],
    "mspaint": ["mspaint.exe"],
}
# macOS：同一个白名单键名映射到系统自带应用包（指令与校验逻辑保持一致）。
MAC_OPEN_APPS = {
    "calc": "/System/Applications/Calculator.app",
    "notepad": "/System/Applications/TextEdit.app",
    # 字符映射：用无害的字形查看器替代 Windows charmap，绝不映射到终端
    "charmap": "/System/Applications/Font Book.app",
    "explorer": "/System/Library/CoreServices/Finder.app",
    "mspaint": "/System/Applications/Preview.app",
}
MAC_OPEN_APP_PROCESS = {
    "calc": ["Calculator"],
    "notepad": ["TextEdit"],
    "charmap": ["Font Book"],
    "explorer": ["Finder"],
    "mspaint": ["Preview"],
}


def _open_target(app_key: str) -> str:
    """实际启动的可执行目标：Windows 用 .exe，macOS 用系统 .app 包。"""
    if sys.platform == "darwin":
        return MAC_OPEN_APPS.get(app_key, app_key)
    return OPEN_APPS.get(app_key, app_key)


def _open_process_names(app_key: str) -> list[str]:
    if sys.platform == "darwin":
        return MAC_OPEN_APP_PROCESS.get(app_key, [])
    return OPEN_APP_PROCESS.get(app_key, [])


DEFAULT_BLOCKED_HOTKEYS = {"win+r", "win+l", "win+x", "ctrl+alt+delete", "alt+f4", "ctrl+shift+esc", "win+s", "win+q"}
_MOD_ORDER = ("ctrl", "alt", "shift", "win")
_KEY_ALIASES = {"control": "ctrl", "option": "alt", "windows": "win", "cmd": "win", "super": "win",
                "return": "enter", "escape": "esc", "del": "delete"}
MEDIA_KEYS = {"volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack"}


class ActionPlanError(ValueError):
    def __init__(self, message: str, errors: list[str] | None = None):
        super().__init__(message)
        self.errors = errors or [message]


def _is_num(v: Any) -> bool:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except (OverflowError, TypeError, ValueError):
        return False


def _num(v: Any, name: str, lo: float, hi: float, *, integer: bool = False, errors: list[str] | None = None) -> float:
    if not _is_num(v):
        msg = f"{name} 必须是数字（当前 {v!r}）"
        if errors is not None:
            errors.append(msg)
            return lo
        raise ActionPlanError(msg)
    if integer and float(v) != int(v):
        msg = f"{name} 必须是整数（当前 {v!r}）"
        if errors is not None:
            errors.append(msg)
            return lo
        raise ActionPlanError(msg)
    if v < lo or v > hi:
        msg = f"{name} 超出范围 {lo}..{hi}（当前 {v!r}）"
        if errors is not None:
            errors.append(msg)
            return lo
        raise ActionPlanError(msg)
    return int(v) if integer else float(v)


def _clamp_int(v: Any, name: str, lo: int, hi: int, default: int) -> int:
    """Integer-clamp timing fields (drag duration/hold) instead of rejecting."""
    if v is None:
        return int(default)
    if not _is_num(v) or (isinstance(v, float) and float(v) != int(v)):
        raise ActionPlanError(f"{name} 必须是整数（当前 {v!r}）")
    return max(lo, min(hi, int(v)))


def _norm_keys(raw: Any) -> str:
    return re.sub(r"\s+", "", str(raw or "").strip().lower())


def _parse_key_combo(raw: Any) -> tuple[tuple[str, ...], str]:
    if not isinstance(raw, str):
        raise ActionPlanError("快捷键必须是字符串")
    raw_parts = raw.split("+")
    if len(raw_parts) > 4:
        raise ActionPlanError("hotkey 最多 4 个键")
    parts: list[str] = []
    for part in raw_parts:
        token = re.sub(r"\s+", "", part.lower())
        if not token:
            raise ActionPlanError("快捷键包含空按键段")
        parts.append(_KEY_ALIASES.get(token, token))
    mods: list[str] = []
    key = ""
    for i, p in enumerate(parts):
        if p in ("ctrl", "shift", "alt", "win"):
            if p not in mods:
                mods.append(p)
        else:
            if i != len(parts) - 1:
                raise ActionPlanError("hotkey 的普通按键只能放在最后")
            if p not in SINGLE_KEYS:
                raise ActionPlanError(f"按键不受支持：{p!r}")
            key = p
    if not key:
        raise ActionPlanError("hotkey 缺少普通按键")
    ordered = tuple(m for m in _MOD_ORDER if m in mods)
    return ordered, key


def _combo_blocked(mods: tuple[str, ...], key: str, blocked_items) -> bool:
    have = set(mods)
    for item in blocked_items or ():
        try:
            bmods, bkey = _parse_key_combo(item)
        except ActionPlanError:
            continue
        if bkey == key and set(bmods) <= have:
            return True
    return False


def normalize_hotkey(raw: Any) -> str:
    """Normalize and validate a hotkey string; raises ActionPlanError."""
    mods, key = _parse_key_combo(raw)
    if _combo_blocked(mods, key, DEFAULT_BLOCKED_HOTKEYS):
        canon = "+".join([*mods, key])
        raise ActionPlanError(f"hotkey 被安全策略禁止：{canon}")
    return "+".join([*mods, key])


def validate_action(raw: Any, cfg: dict[str, Any] | None = None,
                    snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
    cfg = cfg or {}
    safety = cfg.get("safety") or {}
    allowed_actions = (set(safety["allowed_actions"])
                       if "allowed_actions" in safety and safety["allowed_actions"] is not None
                       else set(ALLOWED_ACTIONS))
    allowed_apps = (set(safety["allowed_open_apps"])
                    if "allowed_open_apps" in safety and safety["allowed_open_apps"] is not None
                    else set(OPEN_APPS.keys()))
    blocked_items = list(DEFAULT_BLOCKED_HOTKEYS) + [
        x for x in (safety.get("blocked_hotkeys") or []) if isinstance(x, str)
    ]
    if not isinstance(raw, dict):
        raise ActionPlanError("每个动作必须是 JSON 对象")
    name = str(raw.get("action") or "").strip().lower()
    if name not in allowed_actions or name not in ALLOWED_ACTIONS:
        raise ActionPlanError(f"不支持的动作：{name!r}（允许：{', '.join(sorted(allowed_actions))}）")
    a: dict[str, Any] = {"action": name}
    if name == "drag":
        for k in ("x", "y"):
            if k not in raw:
                raise ActionPlanError(f"drag 缺少起点坐标 {k}")
        a["x"] = _num(raw.get("x"), "x", 0, 1000)
        a["y"] = _num(raw.get("y"), "y", 0, 1000)
        button = str(raw.get("button") or "left").strip().lower()
        if button not in ALLOWED_BUTTONS:
            raise ActionPlanError(f"不支持的鼠标按钮：{button!r}")
        a["button"] = button
        duration_raw = raw.get("duration")
        if duration_raw is None:
            duration_raw = raw.get("duration_ms")
        a["duration"] = _clamp_int(duration_raw, "duration", 50, 15000, 500)
        a["hold_ms"] = _clamp_int(raw.get("hold_ms"), "hold_ms", 0, 1000, 80)
        pts = raw.get("points")
        if pts is not None:
            if not isinstance(pts, (list, tuple)):
                raise ActionPlanError("drag points 必须是 [x,y] 坐标数组")
            if len(pts) > 400:
                raise ActionPlanError("drag points 过多：最多 400 个点")
            if len(pts) < 1:
                raise ActionPlanError("drag points 至少需要 1 个点")
            clean_pts: list[list[float]] = []
            for pi, p in enumerate(pts):
                if not isinstance(p, (list, tuple)) or len(p) != 2:
                    raise ActionPlanError(f"drag points[{pi}] 必须是 [x,y] 两个数字")
                clean_pts.append([_num(p[0], f"points[{pi}].x", 0, 1000),
                                  _num(p[1], f"points[{pi}].y", 0, 1000)])
            a["points"] = clean_pts
            a["x2"] = clean_pts[-1][0]
            a["y2"] = clean_pts[-1][1]
        else:
            x2 = raw.get("x2", raw.get("to_x"))
            y2 = raw.get("y2", raw.get("to_y"))
            if x2 is None or y2 is None:
                raise ActionPlanError("drag 需要终点 x2,y2（兼容 to_x,to_y）或 points 折线路径")
            a["x2"] = _num(x2, "x2", 0, 1000)
            a["y2"] = _num(y2, "y2", 0, 1000)
    elif name == "window_transform":
        title = raw.get("title")
        if title is not None:
            if not isinstance(title, str):
                raise ActionPlanError("window_transform title 必须是字符串")
            title = title.strip()
            if len(title) > 160:
                raise ActionPlanError("window_transform title 过长（最多 160 字符）")
            if title:
                a["title"] = title
        got = False
        for k, lo, hi in (("dx", -2000, 2000), ("dy", -2000, 2000),
                          ("dw", -1200, 1600), ("dh", -1200, 1600),
                          ("width", 160, 6000), ("height", 160, 6000)):
            v = raw.get(k)
            if v is not None:
                a[k] = int(_num(v, k, lo, hi, integer=True))
                got = True
        if not got:
            raise ActionPlanError("window_transform 至少需要 dx/dy/dw/dh/width/height 之一")
    elif name in ("click", "move"):
        for k in ("x", "y"):
            if k not in raw:
                raise ActionPlanError(f"{name} 缺少坐标 {k}")
        a["x"] = _num(raw.get("x"), "x", 0, 1000)
        a["y"] = _num(raw.get("y"), "y", 0, 1000)
        if name == "click":
            button = str(raw.get("button") or "left").strip().lower()
            if button not in ALLOWED_BUTTONS:
                raise ActionPlanError(f"不支持的鼠标按钮：{button!r}")
            clicks = _num(raw.get("clicks", 1), "clicks", 1, 3, integer=True)
            a["button"] = button
            a["clicks"] = int(clicks)
            if "duration" in raw and raw.get("duration") is not None:
                a["duration"] = _num(raw["duration"], "duration", 0, 1000, integer=True)
            if "verify" in raw:
                if not isinstance(raw["verify"], bool):
                    raise ActionPlanError("verify 必须是 true 或 false")
                a["verify"] = raw["verify"]
        else:
            if "duration" in raw and raw.get("duration") is not None:
                a["duration"] = _num(raw["duration"], "duration", 0, 1000, integer=True)
    elif name == "scroll":
        direction = str(raw.get("direction") or "down").strip().lower()
        if direction not in ALLOWED_DIRECTIONS:
            raise ActionPlanError(f"不支持的滚动方向：{direction!r}")
        a["direction"] = direction
        a["amount"] = int(_num(raw.get("amount", 3), "amount", 1, 10, integer=True))
        has_x = raw.get("x") is not None
        has_y = raw.get("y") is not None
        if has_x != has_y:
            raise ActionPlanError("scroll 的 x/y 必须同时提供或同时省略")
        if has_x:
            a["x"] = _num(raw["x"], "x", 0, 1000)
            a["y"] = _num(raw["y"], "y", 0, 1000)
    elif name == "type":
        text = raw.get("text")
        if not isinstance(text, str) or not text:
            raise ActionPlanError("type 需要非空 text")
        if len(text) > 2000:
            raise ActionPlanError("type 文本过长（最多 2000 字符）")
        a["text"] = text
    elif name in ("press", "settext"):
        # target 必须引用本轮服务端抓取的 UIA 快照编号；描述符由服务端填回，
        # 模型/文本指令无法伪造任意 selector。
        snap = snapshot if isinstance(snapshot, dict) else {}
        elements = snap.get("elements") if isinstance(snap.get("elements"), list) else []
        tgt = raw.get("target", raw.get("ref"))
        if isinstance(tgt, str):
            s = tgt.strip()
            if not re.fullmatch(r"#?[1-9]\d*", s):
                raise ActionPlanError(f"{name} 需要快照编号 target（正整数）")
            n = int(s.lstrip("#"))
        elif type(tgt) is int:
            n = tgt
        else:
            raise ActionPlanError(f"{name} 需要快照编号 target（整数）")
        if n < 1 or n > len(elements):
            raise ActionPlanError(f"{name} 的 target={tgt!r} 不在本轮 UIA 快照范围 1..{len(elements)} 内")
        el = elements[n - 1] or {}
        desc = el.get("descriptor")
        if not isinstance(desc, dict) or not desc.get("window") or not isinstance(desc.get("path"), list):
            raise ActionPlanError(f"{name} 的 target={n} 没有可用的元素描述符")
        a["target"] = n
        if name == 'press':
            patterns = {str(p).removesuffix('Pattern') for p in (el.get('patterns') or [])}
            kind = el.get('controlType')
            if 'SelectionItem' in patterns and kind in ('TabItem', 'ListItem', 'TreeItem', 'RadioButton'):
                a['method'] = 'select'
            elif 'Toggle' in patterns and kind == 'CheckBox':
                a['method'] = 'toggle'
            elif kind == 'Edit':
                a['method'] = 'focus'
            else:
                a['method'] = 'invoke'
        a["element"] = copy.deepcopy(desc)
        # #N 动作永远走严格逐层唯一匹配；不信任调用方传的 snapshot 是否带 strict。
        a["element"]["strict"] = True
        leaf_desc = desc["path"][-1] if desc.get("path") and isinstance(desc["path"][-1], dict) else {}
        full_name = str(leaf_desc.get("name") or el.get("name") or "")
        a_id = str(leaf_desc.get("automationId") or el.get("automationId") or "")
        a["target_label"] = f"{el.get('controlType') or '元素'}「{full_name[:60]}」"
        from safety_gate import _control_risks, permission_control
        risks = list(_control_risks(f"{full_name} {a_id}"))
        if permission_control(full_name) or permission_control(a_id):
            risks.append("manual_permission")
        if risks:
            a["target_label_risks"] = list(dict.fromkeys(risks))
        if el.get("isPassword"):
            a["sensitive"] = True
        if name == "settext":
            text = raw.get("text")
            if not isinstance(text, str) or not text:
                raise ActionPlanError("settext 需要非空 text")
            if len(text) > 2000:
                raise ActionPlanError("settext 文本过长（最多 2000 字符）")
            a["text"] = text
    elif name == "key":
        k = _norm_keys(raw.get("keys"))
        k = {"return": "enter", "escape": "esc", "del": "delete"}.get(k, k)
        if k not in SINGLE_KEYS:
            raise ActionPlanError(f"不支持的按键：{k!r}")
        if _combo_blocked((), k, blocked_items):
            raise ActionPlanError(f"按键被安全策略禁止：{k}")
        a["keys"] = k
    elif name == "hotkey":
        canon = normalize_hotkey(raw.get("keys"))
        mods, key = _parse_key_combo(canon)
        if not mods:
            raise ActionPlanError("hotkey 需要至少一个修饰键；单键请用 key 动作")
        if _combo_blocked(mods, key, blocked_items):
            raise ActionPlanError(f"hotkey 被安全策略禁止：{canon}")
        a["keys"] = canon
    elif name == "open":
        app = str(raw.get("app") or "").strip().lower()
        if app in OPEN_APPS:
            canon_app = app
        else:
            canon_app = next((k for k, v in OPEN_APPS.items() if v == app), "")
        if not canon_app or canon_app not in allowed_apps:
            raise ActionPlanError(f"open 只允许白名单程序：{', '.join(sorted(allowed_apps))}（当前 {raw.get('app')!r}）")
        a["app"] = canon_app
    elif name == "open_url":
        url = str(raw.get("url") or "").strip()
        if not url or len(url) > 2048 or any(ch.isspace() for ch in url):
            raise ActionPlanError("open_url 需要合法的 http(s) 网址")
        try:
            pu = urllib.parse.urlparse(url)
        except Exception:
            raise ActionPlanError("open_url 网址格式不合法")
        if pu.scheme.lower() not in ("http", "https") or not pu.hostname:
            raise ActionPlanError("open_url 只允许 http/https 网址")
        if pu.username or pu.password:
            raise ActionPlanError("open_url 拒绝携带用户名/密码的网址")
        a["url"] = url
    elif name == "wait":
        a["ms"] = int(_num(raw.get("ms", 500), "ms", 100, 5000, integer=True))
    elif name == "draw":
        kind = str(raw.get("kind") or "").strip().lower()
        kinds = {"flower", "duck", "heart", "star", "smile", "circle", "rect", "arrow", "text", "stroke", "clear"}
        if kind not in kinds:
            raise ActionPlanError(f"draw kind 不受支持：{kind!r}")
        a["kind"] = kind
        if kind != "clear":
            a["x"] = _num(raw.get("x", 500), "x", 0, 1000)
            a["y"] = _num(raw.get("y", 430), "y", 0, 1000)
            a["size"] = _num(raw.get("size", 240), "size", 24, 1000)
            try:
                a["duration_ms"] = int(_num(raw.get("duration_ms", 6000), "duration_ms", 500, 60000, integer=True))
            except ActionPlanError:
                a["duration_ms"] = 6000
            color = str(raw.get("color") or "").strip()
            if color:
                if not re.fullmatch(r"#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?", color):
                    raise ActionPlanError("draw color 只接受 #RGB 或 #RRGGBB")
                a["color"] = color
            try:
                a["width"] = int(_num(raw.get("width", 4), "width", 1, 20, integer=True))
            except ActionPlanError:
                a["width"] = 4
            if kind == "text":
                txt = str(raw.get("text") or "").strip()
                if not txt or len(txt) > 80:
                    raise ActionPlanError("draw text 需要 1..80 个字符")
                a["text"] = txt
            if kind == "stroke":
                pts = raw.get("points")
                if not isinstance(pts, list) or len(pts) < 2 or len(pts) > 500:
                    raise ActionPlanError("draw stroke 需要 2..500 个点")
                clean_pts: list[list[float]] = []
                for p in pts:
                    if not isinstance(p, (list, tuple)) or len(p) != 2 or not _is_num(p[0]) or not _is_num(p[1]):
                        raise ActionPlanError("draw stroke points 每项必须是 [x,y] 数字")
                    clean_pts.append([max(0.0, min(1000.0, float(p[0]))), max(0.0, min(1000.0, float(p[1])))])
                a["points"] = clean_pts
    elif name == "screenshot":
        a["mode"] = "full"
    elif name == "window_close":
        title = str(raw.get("title") or "").strip()
        if len(title) > 120:
            raise ActionPlanError("window_close title 过长")
        if title:
            a["title"] = title
    elif name == "ask":
        text = raw.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ActionPlanError("ask 需要非空 text")
        if len(text) > 500:
            raise ActionPlanError("ask 文本过长（最多 500 字符）")
        a["text"] = text.strip()
    elif name == "done":
        pass
    return a


def validate_plan(data: Any, cfg: dict[str, Any] | None = None,
                  snapshot: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Validate/normalize a parsed model plan. Returns (say, actions). Raises ActionPlanError."""
    cfg = cfg or {}
    max_actions = int(cfg.get("max_actions_per_batch") or 8)
    if isinstance(data, list):
        say, raw_actions = "", data
    elif isinstance(data, dict):
        if "actions" in data:
            raw_actions = data.get("actions")
            say = data.get("say") or ""
            if not isinstance(raw_actions, list):
                raise ActionPlanError("actions 必须是数组")
            if not isinstance(say, str):
                say = str(say)
        elif "action" in data:
            raw_actions, say = [data], ""
        else:
            raise ActionPlanError("计划 JSON 缺少 actions 数组")
    else:
        raise ActionPlanError("计划必须是 JSON 对象或动作数组")
    if len(raw_actions) > max_actions:
        raise ActionPlanError(f"动作数超过上限：{len(raw_actions)} > {max_actions}")
    actions: list[dict[str, Any]] = []
    errors: list[str] = []
    for i, ra in enumerate(raw_actions):
        try:
            actions.append(validate_action(ra, cfg, snapshot))
        except ActionPlanError as exc:
            errors.append(f"第 {i + 1} 个动作：{exc}")
    if errors:
        raise ActionPlanError("；".join(errors), errors)
    names = [a["action"] for a in actions]
    if "ask" in names and (len(actions) != 1 or len(names) > 1):
        raise ActionPlanError("ask 只能单独出现，不能和其他动作同批")
    if "done" in names and (names[-1] != "done" or names.count("done") != 1):
        raise ActionPlanError("done 只能作为最后一个动作出现一次")
    # A display preview is not the answer. Reject pathological responses
    # explicitly rather than silently dropping the end of valid text.
    if len(say) > 65536:
        raise ActionPlanError('回复超出 65536 字上限，请分段提问；没有执行附带动作。')
    return say.strip(), actions


def parse_plan_text(raw_text: str, cfg: dict[str, Any] | None = None,
                    snapshot: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]]]:
    """Extract JSON from a local-model reply (tolerates code fences/prose) and validate it."""
    text = str(raw_text or "").strip()
    if not text:
        raise ActionPlanError("模型返回为空")
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    candidates = [text]
    # take the outermost {...} or [...]
    for op, cl in (("{", "}"), ("[", "]")):
        i, j = text.find(op), text.rfind(cl)
        if i != -1 and j > i:
            candidates.append(text[i:j + 1])
    last_err: Exception | None = None
    data: Any = None
    for cand in candidates:
        try:
            data = json.loads(cand)
            break
        except Exception as exc:  # noqa: PERF203
            last_err = exc
    if data is None:
        raise ActionPlanError(f"模型返回的不是合法 JSON（{type(last_err).__name__}）；已拒绝执行")
    # Some models return {"say": "...", "actions": "[]"} or nested plan
    if isinstance(data, dict) and isinstance(data.get("actions"), str):
        try:
            data["actions"] = json.loads(data["actions"])
        except Exception:
            pass
    return validate_plan(data, cfg, snapshot)


def describe_action(a: dict[str, Any]) -> str:
    """Human-readable one-line description for the confirmation bar / CLI."""
    name = a.get("action")
    if name == "click":
        btn = {"left": "左键", "right": "右键", "middle": "中键"}.get(a.get("button", "left"), a.get("button"))
        n = "双击" if int(a.get("clicks", 1)) >= 2 else "单击"
        return f"鼠标{n}（{btn}）屏幕约 ({a.get('x')}, {a.get('y')}) / 1000"
    if name == "move":
        return f"移动鼠标到屏幕约 ({a.get('x')}, {a.get('y')}) / 1000"
    if name == "drag":
        btn = {"left": "左键", "right": "右键", "middle": "中键"}.get(str(a.get("button") or "left"), "左键")
        pts = a.get("points") if isinstance(a.get("points"), list) else []
        if pts:
            return (f"从 ({a.get('x')}, {a.get('y')}) 按住{btn}拖动画一条 "
                    f"{len(pts)} 点路径（时长 {a.get('duration', 500)} ms）")
        return (f"从 ({a.get('x')}, {a.get('y')}) 按住{btn}拖到 "
                f"({a.get('x2')}, {a.get('y2')})（时长 {a.get('duration', 500)} ms）")
    if name == "window_transform":
        parts = []
        if a.get("dx") or a.get("dy"):
            parts.append(f"移动 ({a.get('dx', 0)}, {a.get('dy', 0)})")
        if a.get("dw") or a.get("dh"):
            parts.append(f"缩放 ({a.get('dw', 0)}, {a.get('dh', 0)})")
        if a.get("width") is not None or a.get("height") is not None:
            parts.append(f"设为 {a.get('width', '保持')}×{a.get('height', '保持')}")
        who = f"窗口「{str(a.get('title'))[:40]}」" if a.get("title") else "最近的非自身窗口"
        return f"调整{who}：" + "，".join(parts)
    if name == "scroll":
        d = {"up": "向上", "down": "向下", "left": "向左", "right": "向右"}.get(a.get("direction"), a.get("direction"))
        at = f"，位置约 ({a.get('x')}, {a.get('y')}) / 1000" if a.get("x") is not None else "（当前鼠标位置）"
        return f"鼠标{d}滚动 {a.get('amount')} 格{at}"
    if name == "type":
        t = str(a.get("text") or "")
        return "输入文字「" + (t if len(t) <= 60 else t[:57] + "…") + f"」（{len(t)} 字）"
    if name == "press":
        return f"点击界面控件 #{a.get('target')} {a.get('target_label') or ''}".strip()
    if name == "settext":
        t = str(a.get("text") or "")
        return f"向界面控件 #{a.get('target')} {a.get('target_label') or ''} 写入文字「" + (t if len(t) <= 60 else t[:57] + "…") + f"」（{len(t)} 字）"
    if name == "key":
        return f"按下按键 {a.get('keys')}"
    if name == "hotkey":
        return f"快捷键 {a.get('keys')}"
    if name == "open":
        return f"打开白名单程序 {a.get('app')}（{_open_target(str(a.get('app') or ''))}）"
    if name == 'app_launch':
        import app_launch
        label = app_launch._LABELS[a['app']]
        return ('切换到' if a['activate_only'] else '打开') + label + '并核对窗口（不移动鼠标）'
    if name == 'browser_tab_close':
        return '只关闭当前选中的' + ('百度' if a['site']=='baidu' else '浏览器') + '标签页（保留最后一个标签页）'
    if name == 'browser_review':
        import browser_reviews
        return '在当前网页选择“' + browser_reviews.LABELS[a['filter']] + '”，不发送评价'
    if name == 'browser_scroll_end':
        return ('滚动当前网页的评论区' if a['scope']=='comments' else '滚动当前网页') + ('到顶部' if a['edge']=='top' else '到底部')
    if name == 'wechat_session':
        return '选择微信左侧会话「' + a['name'] + '」，只打开，不发送'
    if name == 'wechat_entry':
        return '核对当前微信登录小窗并单击一次“进入微信”。不切换账号，不自动处理手机确认。'
    if name == 'wechat_window':
        verb={'maximize':'最大化','restore':'还原','minimize':'最小化'}[a['operation']]
        return verb + '微信主窗口并核对结果（不触发桌面快捷键）'
    if name == 'product_batch':
        return f'仅访问本次预览中的公开详情链接（最多 {a["limit"]} 件），按商品字段和采集状态建立桌面 Excel 表格。'
    if name == 'page_export':
        if a['format'] == 'products':
            return '提取当前网页可见且明确标注的商品名称、价格、规格、型号、品牌、货号，写入桌面新 Excel 表格。缺失字段留空。'
        if a['format'] == 'notepad_headings':
            return '提取当前网页可访问的标题，保存到桌面新 TXT 文件并用系统记事本打开，不覆盖原文件'
        fmt = 'Excel 表格' if a['format']=='xlsx' else 'TXT 文本'
        return f'将当前网页可访问的可见正文写入桌面新 {fmt}，跳过表单、隐藏内容与其他标签'
    if name == "open_url":
        return f"用默认浏览器打开网站 {a.get('url')}"
    if name == "wait":
        return f"等待 {a.get('ms')} ms"
    if name == "draw":
        k = a.get("kind")
        if k == "clear":
            return "清除屏幕画笔标注"
        if k == 'duck':
            return '在屏幕上临时展示一只小鸭子，不修改页面或画布'
        if k == "text":
            return f"在屏幕上写文字「{str(a.get('text') or '')[:40]}」"
        return f"在屏幕上绘制 {k}（屏幕标注，纯展示）"
    if name == "screenshot":
        return "截取当前屏幕并保存在本地截图目录"
    if name == "window_close":
        return f"关闭窗口{('「' + str(a.get('title')) + '」') if a.get('title') else '（非 DictaScript 自身）'}"
    if name == "ask":
        return f"向你提问：{a.get('text')}（不执行操作）"
    if name == "done":
        return "完成"
    return str(name)


def redact_actions_for_audit(actions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Audit log never contains typed text (not even a short preview / hash prefix).

    审计只记长度；短密码的预览与可枚举的哈希前缀同样属于泄露。
    """
    out: list[dict[str, Any]] = []
    for a in actions or []:
        b = copy.deepcopy(a)
        if b.get('action') == 'wechat_session':
            b.pop('name',None)
        if b.get("action") in ("type", "settext"):
            t = str(b.get("text") or "")
            b["text_len"] = len(t)
            b.pop("text", None)
        out.append(b)
    return out


# ---------------------------------------------------------------------------
# Screen coordinate mapping + stop/takeover controller
# ---------------------------------------------------------------------------
def _ensure_physical_pixels() -> None:
    """Fix the process DPI mode before the first screen measurement.

    The canvas planner receives a pixel size, publishes normalized coordinates,
    then execute_actions converts them back. If the first GetSystemMetrics runs
    before rpa_backend initializes DPI awareness, those two steps use different
    scales (e.g. 1536 vs 1920 wide), moving an otherwise safe stroke onto the
    bar. Keep the setup in this converter rather than in a later optional hook.
    """
    try:
        import sys
        from pathlib import Path
        if "__compiled__" not in globals() and not getattr(sys, "frozen", False):
            root = Path(__file__).resolve().parent.parent / "src-python"
            if root.is_dir() and str(root) not in sys.path:
                sys.path.insert(0, str(root))
        from rpa_backend.common import ensure_dpi_aware
        ensure_dpi_aware()
    except Exception:
        pass


def screen_size() -> tuple[int, int]:
    """Primary screen size in physical pixels (same coordinate space as SendInput / ImageGrab primary)."""
    _ensure_physical_pixels()
    try:
        user32 = ctypes.windll.user32
        w, h = int(user32.GetSystemMetrics(0)), int(user32.GetSystemMetrics(1))
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    try:
        from PIL import ImageGrab
        img = ImageGrab.grab()
        return img.width, img.height
    except Exception:
        return 1536, 864


def norm_to_px(x: float, y: float, size: tuple[int, int] | None = None) -> tuple[int, int]:
    w, h = size or screen_size()
    px = int(round(float(x) / 1000.0 * max(0, w - 1)))
    py = int(round(float(y) / 1000.0 * max(0, h - 1)))
    return max(0, min(w - 1, px)), max(0, min(h - 1, py))


def px_to_norm(px: int, py: int, size: tuple[int, int] | None = None) -> tuple[int, int]:
    w, h = size or screen_size()
    nx = int(round(px / max(1, w - 1) * 1000))
    ny = int(round(py / max(1, h - 1) * 1000))
    return max(0, min(1000, nx)), max(0, min(1000, ny))


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


def cursor_pos() -> tuple[int, int]:
    pt = _POINT()
    try:
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        return int(pt.x), int(pt.y)
    except Exception:
        return 0, 0


def _vk_for(tok: str) -> int | None:
    tok = tok.lower()
    tbl = {"ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "enter": 0x0D, "esc": 0x1B, "tab": 0x09,
           "space": 0x20, "backspace": 0x08, "delete": 0x2E, "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
           "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
           "volumeup": 0xAF, "volumedown": 0xAE, "volumemute": 0xAD,
           "playpause": 0xB3, "nexttrack": 0xB0, "prevtrack": 0xB1}
    if tok in tbl:
        return tbl[tok]
    if len(tok) == 1 and (tok.isalnum()):
        return ord(tok.upper())
    if re.fullmatch(r"f([1-9]|1[0-2])", tok):
        return 0x6F + int(tok[1:])
    return None


# macOS 虚拟键码（Carbon/HIToolbox kVK_* 常量）
_MAC_VK = {
    "cmd": 55, "win": 55, "ctrl": 59, "alt": 58, "shift": 56,
    "a": 0, "q": 12, "d": 2, "s": 1, "w": 13, "e": 14, "r": 15, "t": 17,
    "space": 49, "enter": 36, "esc": 53, "tab": 48, "backspace": 51,
}
_MAC_MOD_FLAGS = {
    "cmd": 1 << 20, "win": 1 << 20, "ctrl": 1 << 18, "alt": 1 << 19, "shift": 1 << 17,
}


def _mac_key_down(key: str) -> bool:
    """macOS：用 CGEventSourceKeyState / FlagsState 查询按键是否按下。"""
    try:
        import Quartz  # type: ignore
        st = Quartz.kCGEventSourceStateCombinedSessionState
        flags = int(Quartz.CGEventSourceFlagsState(st) or 0)
        if key in _MAC_MOD_FLAGS:
            return bool(flags & _MAC_MOD_FLAGS[key])
        vk = _MAC_VK.get(key)
        if vk is None:
            return False
        return bool(Quartz.CGEventSourceKeyState(st, vk))
    except Exception:
        return False


def _hotkey_down(combo: str) -> bool:
    if sys.platform == "darwin":
        parts = [p for p in _norm_keys(combo).split("+") if p]
        if not parts:
            return False
        return all(_mac_key_down(p) for p in parts)
    try:
        user32 = ctypes.windll.user32
        parts = [p for p in _norm_keys(combo).split("+") if p]
        if not parts:
            return False
        for p in parts:
            vk = _vk_for(p)
            if vk is None:
                return False
            if not (user32.GetAsyncKeyState(vk) & 0x8000):
                return False
        return True
    except Exception:
        return False


class StopController:
    """User stop (Esc / Stop button / global hotkey) + mouse-takeover cancellation."""

    def __init__(self, cfg: dict[str, Any] | None = None):
        cfg = cfg or {}
        self.stop_hotkey = str(cfg.get("stop_hotkey") or "ctrl+alt+q")
        self.takeover_pixels = int(cfg.get("takeover_pixels") or 12)
        self.event = __import__("threading").Event()
        self.reason = ""
        self._origin: tuple[int, int] | None = None
        self._listeners: list[Callable[[str], None]] = []
        # 双击 Esc 急停（1.2 秒内两次按下边沿）——只有轮询到的地方生效（模型等待/执行循环）。
        self.double_esc = bool(cfg.get("double_esc", True))
        self._esc_prev = False
        self._last_esc = 0.0

    def add_listener(self, fn: Callable[[str], None]) -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    def remove_listener(self, fn: Callable[[str], None]) -> None:
        try:
            self._listeners.remove(fn)
        except ValueError:
            pass

    def reset(self) -> None:
        self.event.clear()
        self.reason = ""
        self._origin = None
        self._esc_prev = False
        self._last_esc = 0.0

    def arm_takeover(self) -> None:
        self._origin = cursor_pos()

    def disarm_takeover(self) -> None:
        self._origin = None

    def request_stop(self, reason: str = "user_stop") -> None:
        if not self.event.is_set():
            self.reason = reason
        self.event.set()
        # 每个在途 run 有独立取消令牌；停止请求必须立刻传播到它们（不能被下一次
        # run 的 reset 抹掉，OpenSky 的 epoch/counter 思路）。
        for fn in list(self._listeners):
            try:
                fn(reason)
            except Exception:
                pass

    def check(self, *, watch_takeover: bool = False) -> bool:
        if self.event.is_set():
            return True
        if _hotkey_down(self.stop_hotkey):
            self.request_stop("hotkey")
            return True
        if self.double_esc:
            try:
                if sys.platform == "darwin":
                    down = bool(_mac_key_down("esc"))
                else:
                    down = bool(ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000)
            except Exception:
                down = False
            if down and not self._esc_prev:
                now = time.time()
                if now - self._last_esc <= 1.2:
                    self.request_stop("esc_double")
                    return True
                self._last_esc = now
            self._esc_prev = down
        if watch_takeover and self._origin is not None:
            cx, cy = cursor_pos()
            if abs(cx - self._origin[0]) > self.takeover_pixels or abs(cy - self._origin[1]) > self.takeover_pixels:
                self.request_stop("takeover")
                return True
        return False

    def should_stop(self) -> bool:
        return self.check(watch_takeover=False)


# ---------------------------------------------------------------------------
# Execution via the bundled Windows runtime
# ---------------------------------------------------------------------------
def _sleep_stop(ms: int, controller: StopController | None) -> bool:
    """Wake on cancellation; still poll hotkeys, takeover and deadlines."""
    # Python 3.12 on Windows uses GetTickCount64 (~16 ms) for monotonic.
    deadline = time.perf_counter() + max(0, ms) / 1000.0
    event = getattr(controller, 'event', None)
    while True:
        if controller and controller.should_stop():
            return False
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return True
        # Windows Event.wait may overshoot by one ~16 ms timer tick. Keep
        # the last tick on the high-resolution sleep timer, in short slices.
        if event is not None and remaining > .017:
            event.wait(min(.033, remaining - .016))
        else:
            time.sleep(min(.004 if event is not None else .05, remaining))


def _ensure_input_foreground(expected_hwnd: int) -> bool:
    """Hand the foreground back from our own bar to the verified work window.

    Typing/submitting in the assistant bar leaves the bar as foreground; the
    verified work window below it is still the pinned input target. Without
    this handoff every type/key action was rejected with "前台窗口已变化".
    Never steals focus from an unrelated application.
    """
    try:
        import host_window
        import window_pointer
        if not host_window.bound():
            return True
        u = ctypes.WinDLL("user32", use_last_error=True)
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.GetWindowThreadProcessId.restype = ctypes.c_uint32
        u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.BringWindowToTop.argtypes = [ctypes.c_void_p]
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        u.SetFocus.argtypes = [ctypes.c_void_p]
        u.AttachThreadInput.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int]
        k.GetCurrentThreadId.restype = ctypes.c_uint32
        fg = int(u.GetForegroundWindow() or 0)
        if fg == int(expected_hwnd):
            return True
        bar = host_window.resolve()
        if not bar or fg != int(bar):
            return False
        if window_pointer.work_hwnd() != int(expected_hwnd):
            return False
        target_tid = int(u.GetWindowThreadProcessId(int(expected_hwnd), None) or 0)
        self_tid = int(k.GetCurrentThreadId() or 0)
        fg_tid = int(u.GetWindowThreadProcessId(fg, None) or 0)
        if not target_tid:
            return False
        a_fg = bool(u.AttachThreadInput(self_tid, fg_tid, True)) if fg_tid and fg_tid != self_tid else False
        a_tgt = bool(u.AttachThreadInput(self_tid, target_tid, True)) if target_tid != self_tid else False
        try:
            u.BringWindowToTop(int(expected_hwnd))
            u.SetForegroundWindow(int(expected_hwnd))
            u.SetFocus(int(expected_hwnd))
        finally:
            if a_tgt:
                u.AttachThreadInput(self_tid, target_tid, False)
            if a_fg:
                u.AttachThreadInput(self_tid, fg_tid, False)
        deadline = time.monotonic() + 0.6
        while time.monotonic() < deadline:
            if int(u.GetForegroundWindow() or 0) == int(expected_hwnd):
                return True
            time.sleep(0.03)
        return int(u.GetForegroundWindow() or 0) == int(expected_hwnd)
    except Exception:
        return False


def _window_image_basename(hwnd) -> str:
    try:
        h = int(hwnd or 0)
        if h <= 0:
            return ''
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        k.OpenProcess.restype = ctypes.c_void_p
        k.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                 ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_uint32)]
        k.CloseHandle.argtypes = [ctypes.c_void_p]
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        u.GetWindowThreadProcessId.restype = ctypes.c_uint32
        pid = ctypes.c_uint32(0)
        u.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if not pid.value:
            return ''
        handle = k.OpenProcess(0x1000, 0, int(pid.value))
        if not handle:
            return ''
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_uint32(len(buf))
            if not k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ''
            return str(buf.value or '').replace('/', '\\').rsplit('\\', 1)[-1].lower()
        finally:
            k.CloseHandle(handle)
    except Exception:
        return ''


def _foreground_hwnd() -> int:
    try:
        u = ctypes.WinDLL("user32", use_last_error=True)
        u.GetForegroundWindow.restype = ctypes.c_void_p
        return int(u.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _paste_text_to_window(text: str, expected_hwnd) -> bool:
    """Paste exact Unicode through the clipboard for WeChat's Qt editor.

    KEYEVENTF_UNICODE per-character injection is mangled by WeChat 4.x's Qt
    text input (drops/substitutes characters around CJK punctuation); a
    normal Ctrl+V delivers the exact string. Previous clipboard text is
    restored after the paste. Returns False so callers can fall back.
    """
    try:
        desktop_ops, _, _ = _backend()
        from rpa_backend.common import get_clipboard_text, set_clipboard_text
        old = get_clipboard_text()
        if not set_clipboard_text(text):
            return False
        try:
            time.sleep(0.03)
            kw = {'expected_hwnd': expected_hwnd} if expected_hwnd else {}
            r = desktop_ops.hotkey("ctrl+v", **kw)
            time.sleep(0.22)
            return isinstance(r, dict) and r.get("success") is True
        finally:
            try:
                set_clipboard_text(old or "")
            except Exception:
                pass
    except Exception:
        return False


def _backend():
    import sys
    from pathlib import Path
    # 源码使用项目自己的 src-python；独立包只读内置模块，不探测相邻目录。
    if "__compiled__" not in globals() and not getattr(sys, "frozen", False):
        root = Path(__file__).resolve().parent.parent / "src-python"
        if root.is_dir() and str(root) not in sys.path:
            sys.path.insert(0, str(root))
    from rpa_backend import desktop_ops, procops, windows  # type: ignore
    return desktop_ops, procops, windows


# ---------------------------------------------------------------------------
# 容错：操作前稳定等待、点击后验证（最多 5 次重试）、打开应用后等待窗口
# 参考影刀「稳健点击出现版 / 智能等待元素消失 / 等待元素」的有界重试与早退出；
# 桌面通用场景没有 DOM 元素，用「目标附近画面变化 或 前台窗口变化」作为验收信号。
# ---------------------------------------------------------------------------
def _verify_bbox(px: int, py: int, w: int, h: int, radius: int) -> tuple[int, int, int, int]:
    r = max(40, int(radius or 260))
    return max(0, px - r), max(0, py - r), min(w - 1, px + r), min(h - 1, py + r)


def _grab_gray_region(bbox: tuple[int, int, int, int]):
    from PIL import ImageGrab
    img = ImageGrab.grab().convert("L")
    return img.crop(bbox)


def _diff_ratio(a, b) -> float:
    """Fraction of pixels whose grayscale difference is > 24 (ignore tiny/cursor noise)."""
    try:
        from PIL import ImageChops
        if a is None or b is None or a.size != b.size:
            return 1.0
        hist = ImageChops.difference(a, b).histogram()
        changed = sum(hist[25:])
        total = max(1, a.width * a.height)
        return changed / float(total)
    except Exception:
        return 0.0


def _foreground_sig() -> tuple[str, str] | None:
    try:
        from rpa_backend import windows as _w  # type: ignore
        aw = _w.active_window()
        if aw and host_window.external(aw):
            return str(aw.get("hwnd") or ""), str(aw.get("title") or "")
    except Exception:
        pass
    return None


def _wait_region_stable(bbox: tuple[int, int, int, int], tol: dict[str, Any], controller: StopController | None) -> bool:
    """Wait until the target neighbourhood stops changing (bounded). Returns False only when stopped."""
    timeout_ms = int(tol.get("pre_ready_timeout_ms", 0) or 0)
    stable_ms = int(tol.get("ready_stable_ms", 180) or 0)
    if timeout_ms <= 0:
        return True
    thresh = float(tol.get("min_screen_change_ratio", 0.0008))
    start = time.time()
    try:
        prev = _grab_gray_region(bbox)
    except Exception:
        return True
    stable_since = None
    while (time.time() - start) * 1000 < timeout_ms:
        if controller and controller.should_stop():
            return False
        time.sleep(0.06)
        try:
            cur = _grab_gray_region(bbox)
        except Exception:
            return True
        if _diff_ratio(prev, cur) <= thresh:
            if stable_since is None:
                stable_since = time.time()
            elif (time.time() - stable_since) * 1000 >= stable_ms:
                return True
        else:
            stable_since = None
        prev = cur
    return True  # bounded: proceed even if animation never fully settles


def _wait_click_effect(bbox: tuple[int, int, int, int], base, fg0, tol: dict[str, Any], controller: StopController | None) -> dict[str, Any]:
    """Poll for target-region pixel change OR foreground-window change after a click."""
    timeout_ms = int(tol.get("click_verify_timeout_ms", 1500) or 0)
    interval_ms = max(30, int(tol.get("click_verify_interval_ms", 140) or 140))
    thresh = float(tol.get("min_screen_change_ratio", 0.0008))
    start = time.time()
    last_ratio = 0.0
    while (time.time() - start) * 1000 < timeout_ms:
        if controller and controller.should_stop():
            return {"changed": False, "stopped": True}
        time.sleep(interval_ms / 1000.0)
        try:
            ratio = _diff_ratio(base, _grab_gray_region(bbox))
            last_ratio = max(last_ratio, ratio)
        except Exception:
            ratio = 0.0
        if ratio > thresh:
            return {"changed": True, "by": "region", "ratio": round(ratio, 5), "stopped": False}
        fg = _foreground_sig()
        if fg0 is not None and fg is not None and fg != fg0:
            return {"changed": True, "by": "foreground", "ratio": round(ratio, 5), "foreground_title": fg[1], "stopped": False}
    return {"changed": False, "by": "none", "ratio": round(last_ratio, 5), "stopped": False}


def _exec_click(desktop_ops, res: dict[str, Any], a: dict[str, Any], px: int, py: int,
                size: tuple[int, int], tol: dict[str, Any], controller: StopController | None,
                expected_hwnd: int | None = None) -> None:
    """One approved gesture. Never send another click to test the first one."""
    clicks = int(a.get('clicks', 1))
    verify = bool(a.get('verify', tol.get('verify_clicks', False)))
    res.update(screen_x=px, screen_y=py, attempts=0, ok=False)
    bbox = _verify_bbox(px, py, *size, int(tol.get('verify_radius_px') or 150))
    if verify:
        if not _wait_region_stable(bbox, tol, controller):
            res.update(_cancelled=True, detail='已停止，未点击')
            return
        fg0 = _foreground_sig()
        try:
            base = _grab_gray_region(bbox)
        except Exception:
            res.update(_verify_failed=True, verified=False, detail='无法取得操作前画面，未点击。')
            return
        if base is None:
            res.update(_verify_failed=True, verified=False, detail='缺少操作前画面，未点击。')
            return
    if controller and controller.should_stop():
        res.update(_cancelled=True, detail='已停止，未点击')
        return
    res['attempts'] = 1
    # One DOWN/UP pair at a time. In particular, never use an uninterruptible
    # multi-second animated cursor move or replay a failed double click.
    for index in range(clicks):
        if controller and controller.should_stop():
            res.update(_cancelled=True, detail='已停止剩余点击')
            return
        pinned = getattr(controller,'physical_points',{}).get(res.get('index')) if getattr(controller,'direct_mode',False) is True else None
        if pinned is not None:
            import physical_target
            if (px,py)!=pinned.point or not physical_target.click_once(desktop_ops,controller,px,py,pinned.check,a.get('button','left')):
                res.update(detail='点击前目标已变化、被遮挡或鼠标已被接管，不会重试。',error_code='E_POINTER_TARGET')
                if controller.should_stop():
                    res['_cancelled']=True
                return
            r={'success':True}
        else:
            kw = {'expected_hwnd': expected_hwnd} if expected_hwnd else {}
            r = desktop_ops.click(px, py, button=a.get('button','left'), click_type='click', click_count=1, duration=0, **kw)
        if not (r or {}).get('success'):
            code = r.get('error_code') if isinstance(r, dict) else None
            res.update(detail='系统未确认点击，不会重试。', error_code=code or 'E_INPUT_REJECTED')
            return
        if index+1 < clicks and not _sleep_stop(45, controller):
            res.update(_cancelled=True, detail='已停止剩余点击')
            return
    if not verify:
        res.update(ok=True, detail='已发出点击，结果未核实。')
        return
    effect = _wait_click_effect(bbox, base, fg0, tol, controller)
    res.update(verify_effect=effect, verified=False)
    if effect.get('stopped'):
        res.update(_cancelled=True, detail='已停止等待点击结果')
    elif effect.get('changed'):
        res.update(ok=True, detail='点击后画面有变化，目标结果未核实。')
    else:
        res.update(_verify_failed=True, detail='点击后画面未变化。已停止后续动作，不会重复点击。')


_FRAME_TITLES = {
    "calc": ("计算器", "calculator"),
    "mspaint": ("画图", "paint", "mspaint"),
}


def _app_window_matches(app: str, w: dict[str, Any]) -> bool:
    proc = str(w.get("processName") or "").lower()
    allowed = {p.lower() for p in _open_process_names(app)}
    if proc in allowed:
        return True
    # Windows 11 Calculator (and some packaged apps) expose the top-level frame
    # through ApplicationFrameHost.exe while the real app runs in its own
    # process. Only accept that generic host when the window title is the
    # specific app's own title, never by process name alone.
    if proc == "applicationframehost.exe":
        title = str(w.get("title") or "").strip().lower()
        names = _FRAME_TITLES.get(app, ())
        return bool(title and any(n in title for n in names))
    return False


def _window_for_app(windows_mod, app: str, before_hwnd: int = 0) -> dict[str, Any] | None:
    try:
        w = windows_mod.active_window()
    except Exception:
        return None
    if not isinstance(w, dict) or not host_window.external(w) or w.get('active') is False:
        return None
    try:
        hwnd = int(w.get('hwnd') or 0)
        fg = int(windows_mod.user32.GetForegroundWindow() or 0)
    except Exception:
        return None
    if not hwnd or hwnd == before_hwnd or fg != hwnd or not _app_window_matches(app, w):
        return None
    return w


def _new_app_window(windows_mod, app: str, before_hwnd: int = 0,
                    before_set: set[int] | None = None) -> dict[str, Any] | None:
    """Find a newly appeared window for the launched app even if it opened
    behind the foreground window (Windows foreground lock)."""
    try:
        rows = windows_mod.list_windows(visible_only=True, title_only=False, include_tool_windows=False)
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    for w in rows:
        if not isinstance(w, dict) or not host_window.external(w):
            continue
        try:
            hwnd = int(w.get("hwnd") or 0)
        except Exception:
            continue
        if not hwnd or hwnd == before_hwnd or (before_set and hwnd in before_set):
            continue
        if w.get("visible") is False or w.get("minimized"):
            continue
        if _app_window_matches(app, w):
            return w
    return None


def _wait_window_for_app(windows_mod, app: str, tol: dict[str, Any], controller: StopController | None,
                         before_hwnd: int = 0, before_set: set[int] | None = None) -> tuple[dict[str, Any] | None, bool]:
    """Poll for a NEW window of the allowlisted app and bring it to the front."""
    timeout_ms = int(tol.get("open_window_timeout_ms", 6000) or 0)
    poll_ms = max(50, int(tol.get("open_window_poll_ms", 180) or 180))
    start = time.monotonic()
    while True:
        if controller and controller.should_stop():
            return None, True
        w = _window_for_app(windows_mod, app, before_hwnd)
        if w:
            return w, False
        cand = _new_app_window(windows_mod, app, before_hwnd, before_set)
        if cand:
            try:
                windows_mod.activate(int(cand["hwnd"]), timeout_ms=min(1200, max(200, timeout_ms)))
            except TypeError:
                try:
                    windows_mod.activate(int(cand["hwnd"]))
                except Exception:
                    pass
            except Exception:
                pass
            for _ in range(5):
                if controller and controller.should_stop():
                    return None, True
                w = _window_for_app(windows_mod, app, before_hwnd)
                if w:
                    return w, False
                time.sleep(0.08)
        if (time.monotonic() - start) * 1000 >= timeout_ms:
            return None, False
        time.sleep(poll_ms / 1000.0)


def _drag_stop_reason(r: dict[str, Any], res: dict[str, Any], controller: StopController | None) -> str:
    """A missing release receipt is unsafe even on emergency stop or claimed success."""
    res["released"] = r.get("released") is True
    down_sent = r.get("down_sent")
    if isinstance(down_sent, bool):
        res["down_sent"] = down_sent
    if r.get("error"):
        res["backend_error"] = str(r["error"])[:160]
    if not res["released"] and down_sent is not False:
        res["detail"] = "无法确认鼠标按键已释放，已停止后续动作。请先不要移动鼠标，手动检查并松开按键后再继续。"
        return "mouse_release_failed"
    if r.get("stopped") and res["released"] and not r.get("error"):
        res["detail"] = "拖拽已急停（未按下鼠标键）" if down_sent is False else "拖拽已急停，鼠标按键已释放。"
        return (controller.reason if controller else "stopped") or "stopped"
    if down_sent is False:
        res["detail"] = ("拖拽未开始：" + res["backend_error"] if "Obstructed" in res.get("backend_error", "")
                         else "鼠标按下失败，拖拽未开始，已停止后续动作。请检查目标窗口和输入权限。")
        return "mouse_down_failed"
    if r.get("success") is not True or r.get("error") or r.get("stopped"):
        res["detail"] = "拖拽过程中发生异常，鼠标按键已释放。已停止后续动作，请先核对拖拽结果。"
        return "drag_failed"
    res["ok"] = True
    res["detail"] = describe_action(res["action"])
    return ""


def _mac_control_state(desc, method):
    """读取 macOS 控件的选中/开关状态；读不到返回 None。"""
    try:
        from rpa_backend import macos_ax as _max
        el, _r, _w = _max._resolve_element(desc)
        if method == 'select':
            v = _max._ax_attr(el, 'AXSelected')
            if v is None:
                v = _max._ax_attr(el, 'AXValue')
            if v is None:
                return None
            return bool(v) if isinstance(v, (bool, int)) else str(v)
        v = _max._ax_attr(el, 'AXValue')
        if v is None:
            return None
        return int(v) if isinstance(v, (bool, int)) else str(v)
    except Exception:
        return None


def _semantic_action(uia, action, controller):
    """Strict UIA only. The shared backend's auto click/value methods may
    move the physical pointer on failure, including on a read-only field.
    Resolve again on its STA worker and never invoke a late queued action.
    """
    deadline = time.monotonic() + 5

    def ready():
        if time.monotonic() >= deadline or (controller and controller.should_stop()):
            raise RuntimeError('控件操作已取消或超时')

    _gate = getattr(uia, '_use_mac_ax', None)
    if sys.platform == 'darwin' and callable(_gate) and _gate() is True:
        # macOS：走 uia 的公开 API（内部已桥接到 AXUIElement），不用 Windows
        # 的 COM/私有 helper（_resolve_control / _pattern 在 macOS 上没有实现）。
        # 单测用 fake uia（无 _use_mac_ax）验证 Windows 逻辑时仍走原路径。
        ready()
        element = action['element']
        window = element.get('window') if isinstance(element, dict) else None
        # 与 Windows 路径一致的过期/自身窗口守卫：结果必须为真，异常不吞。
        if not isinstance(window, dict):
            return {'ok': False, 'verified': False,
                    'detail': '原工作窗口已变化或属于助手，已停止。',
                    'error_code': 'E_SELF_WINDOW'}
        _uia_win = getattr(uia, 'win', None)
        _live_pid = getattr(_uia_win, '_window_pid', None) if _uia_win is not None else None
        try:
            _external_ok = bool(host_window.external(window, _live_pid if callable(_live_pid) else None))
        except Exception:
            _external_ok = False
        if not _external_ok:
            return {'ok': False, 'verified': False,
                    'detail': '原工作窗口已变化或属于助手，已停止。',
                    'error_code': 'E_SELF_WINDOW'}
        desc = {"window": window, "path": element.get("path") or [], "strict": True}
        method = str(action.get('method') or 'invoke')
        try:
            if action['action'] == 'settext':
                # 与 Windows 一致：密码框只有在动作显式标记 sensitive 时才允许写入，
                # 且写入后不回读，verified 必须为 False。
                is_pwd = False
                try:
                    info = uia.inspect(desc) if hasattr(uia, 'inspect') else None
                    if isinstance(info, dict):
                        is_pwd = bool(info.get('isPassword') or info.get('is_password'))
                except Exception:
                    is_pwd = False
                if not is_pwd:
                    try:
                        from rpa_backend import macos_ax as _max
                        el, _r, _w = _max._resolve_element(desc)
                        is_pwd = bool(_max._ax_is_password(el))
                    except Exception:
                        is_pwd = False
                if is_pwd and not action.get('sensitive'):
                    return {'ok': False, 'verified': False, 'method': 'value',
                            'detail': '控件已变成密码输入框', 'error_code': 'E_UIA_UNCONFIRMED'}
                res = uia.set_value(desc, str(action.get('text') or ''), activate=False)
                ok = bool(res.get("ok"))
                if is_pwd or res.get('is_password'):
                    return {'ok': ok, 'method': 'value', 'verified': False,
                            'detail': '已写入密码框，不回读密码。' if ok else '控件拒绝写入，已停止。'}
                matched = bool(res.get("value_matched"))
                out = {'ok': ok, 'method': 'value', 'verified': matched,
                       'detail': '已核对输入内容。' if (ok and matched) else '无法核实输入内容，已停止后续操作。'}
                if not (ok and matched):
                    out['error_code'] = 'E_UIA_UNCONFIRMED'
                return out
            if method == 'focus':
                res = uia.focus(desc, activate=False)
                return {'ok': bool(res.get('ok')), 'method': 'focus', 'verified': bool(res.get('ok')),
                        'detail': '输入框已获得焦点。'}
            before = _mac_control_state(desc, method) if method in ('select', 'toggle') else None
            res = uia.pattern_action(desc, method, activate=False)
            ok = bool(res.get('ok'))
            if method in ('select', 'toggle'):
                # R5-4：AXPress 成功不等于状态已改变；重新读取状态核对。
                after = _mac_control_state(desc, method)
                if method == 'select':
                    state_ok = after is True or str(after).lower() in ('1', 'true', 'selected')
                else:
                    state_ok = before is not None and after is not None and before != after
                verified = bool(ok and state_ok)
                return {'ok': ok, 'method': method, 'verified': verified,
                        'detail': ('已核对选中状态。' if method == 'select' else '已核对开关状态。') if verified
                        else '未能确认控件状态变化，已停止。',
                        **({} if verified else {'error_code': 'E_UIA_UNCONFIRMED'})}
            return {'ok': ok, 'method': method, 'verified': False if method == 'invoke' else ok,
                    'detail': '已调用控件，未移动鼠标。' if ok else '控件操作未能确认，已停止。'}
        except Exception:  # noqa: BLE001
            return {'ok': False, 'verified': False, 'detail': '控件操作未能确认，已停止；不会改用鼠标或重复提交。',
                    'error_code': 'E_UIA_UNCONFIRMED'}

    def apply():
        ready()
        element = action['element']
        window = element['window']
        if not host_window.external(window, uia.win._window_pid):
            raise RuntimeError('原工作窗口已变化或属于助手')
        ctrl = uia._resolve_control(element)
        if host_window.is_self(ctrl.ProcessId, ctrl.NativeWindowHandle):
            raise RuntimeError('不能操作助手自身控件')
        if not ctrl.IsEnabled or ctrl.IsOffscreen:
            raise RuntimeError('控件当前不可操作')
        if action['action'] == 'settext':
            pattern = uia._pattern(ctrl, 'ValuePattern')
            if pattern is None or pattern.IsReadOnly:
                raise RuntimeError('控件不支持直接写入')
            password = ctrl.IsPassword
            if password and not action.get('sensitive'):
                raise RuntimeError('控件已变成密码输入框')
            ready()
            if pattern.SetValue(action['text']) is False:
                raise RuntimeError('控件拒绝写入')
            if password:
                return {'ok':True, 'method':'value', 'verified':False, 'detail':'已写入密码框，不回读密码。'}
            value = uia._read_value(ctrl)
            ok = value is not None and value.rstrip('\r') == action['text'].rstrip('\r\n')
            out = {'ok':ok, 'verified':ok, 'method':'value', 'readback_len':len(value) if value is not None else None,
                    'detail':'已核对输入内容。' if ok else '无法核实输入内容，已停止后续操作。'}
            if not ok:
                out['error_code'] = 'E_UIA_UNCONFIRMED'
            return out
        method = action.get('method','invoke')
        if method == 'focus':
            ready()
            if ctrl.SetFocus() is False:
                raise RuntimeError('控件拒绝设置焦点')
            if not ctrl.HasKeyboardFocus:
                raise RuntimeError('未能确认输入焦点')
            return {'ok':True, 'method':'focus', 'verified':True, 'detail':'输入框已获得焦点。'}
        pattern_name, operation = {'invoke':('InvokePattern','Invoke'), 'select':('SelectionItemPattern','Select'),
                                   'toggle':('TogglePattern','Toggle')}[method]
        pattern = uia._pattern(ctrl, pattern_name)
        if pattern is None:
            raise RuntimeError('控件不支持直接操作')
        before = pattern.ToggleState if method == 'toggle' else None
        ready()
        if getattr(pattern, operation)() is False:
            raise RuntimeError('控件拒绝了操作请求')
        if method == 'select' and not pattern.IsSelected:
            raise RuntimeError('未能确认选择结果')
        if method == 'toggle' and pattern.ToggleState == before:
            raise RuntimeError('未能确认开关状态改变')
        return {'ok':True, 'method':method, 'verified':method != 'invoke',
                'detail':{'invoke':'已调用控件，未移动鼠标。','select':'已核对选中状态。','toggle':'已核对开关状态。'}[method]}

    try:
        return uia._run_in_uia_thread(apply, timeout=5.)
    except Exception:
        return {'ok':False, 'verified':False, 'detail':'控件操作未能确认，已停止；不会改用鼠标或重复提交。',
                'error_code':'E_UIA_UNCONFIRMED'}


_BROWSER_PROCESSES = {
    "msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe",
    "arc.exe", "chromium.exe", "waterfox.exe", "librewolf.exe", "floorp.exe",
    "360se.exe", "360chrome.exe", "qqbrowser.exe", "sogouexplorer.exe", "iexplore.exe",
}


def _is_browser_row(row: Any) -> bool:
    name = str((row or {}).get("processName") or "").replace("/", "\\").split("\\")[-1].casefold()
    return name in _BROWSER_PROCESSES


def _browser_open_snapshot(windows: Any) -> tuple[set[int], int] | None:
    if windows is None or not callable(getattr(windows, "list_windows", None)) \
            or not callable(getattr(windows, "active_window", None)):
        return None
    try:
        active = windows.active_window() or {}
        rows = windows.list_windows(visible_only=True, title_only=True,
                                    include_tool_windows=False, min_width=160, min_height=90)
        return {int(r.get("hwnd") or 0) for r in rows}, int(active.get("hwnd") or 0)
    except Exception:
        return None


def _verify_browser_open(windows: Any, snapshot: tuple[set[int], int] | None,
                         timeout: float = 1.2) -> tuple[bool, str]:
    """Observe a new browser window or a real foreground handoff, never API return alone."""
    if snapshot is None:
        return False, ""
    before_hwnds, before_active = snapshot
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        try:
            active = windows.active_window() or {}
            active_hwnd = int(active.get("hwnd") or 0)
            if _is_browser_row(active) and (not before_active or active_hwnd != before_active):
                return True, str(active.get("processName") or "")
            rows = windows.list_windows(visible_only=True, title_only=True,
                                        include_tool_windows=False, min_width=160, min_height=90)
            for row in rows:
                if _is_browser_row(row) and int(row.get("hwnd") or 0) not in before_hwnds:
                    return True, str(row.get("processName") or "")
        except Exception:
            return False, ""
        if time.monotonic() >= deadline:
            return False, ""
        time.sleep(0.08)


def execute_actions(actions: list[dict[str, Any]], controller: StopController | None = None,
                    on_action: Callable[[int, dict[str, Any], dict[str, Any]], None] | None = None,
                    tolerance: dict[str, Any] | None = None,
                    on_before_action: Callable[[int, dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Execute validated actions sequentially; stops between/within actions. Returns execution summary.

    Wait for stability, issue at most one requested gesture and observe the
    effect. A UI change is not proof of the requested business outcome.
    """
    # Verified window adapters use their own Win32 calls and never need the
    # desktop input module. Avoid loading it on a cold launch or greeting.
    local_window = len(actions)==1 and actions[0].get('action') in ('wechat_session','wechat_window','wechat_entry','app_launch',
                                                                   'browser_tab_close','browser_scroll_end','browser_review','product_batch')
    only_wait = all(a.get('action') == 'wait' for a in actions)
    desktop_ops, procops, windows = (None,None,None) if local_window or only_wait else _backend()
    tol = tolerance or {}
    w, h = screen_size()
    results: list[dict[str, Any]] = []
    cancelled = False
    stop_reason = ""
    verify_failed = False
    failure = {}
    _init_hwnd = getattr(controller, 'input_hwnd', None)
    pinned_input_hwnd = _init_hwnd if (type(_init_hwnd) is int and _init_hwnd > 0) else None
    for i, a in enumerate(actions):
        if controller and controller.should_stop():
            cancelled = True
            stop_reason = controller.reason or "stopped"
            break
        _k = str(a.get('keys') or '')
        if (a.get('action') in ('key', 'hotkey') and _k.split('+')[-1] == 'enter'
                and any(r.get('ok') and not r.get('verified') and r.get('action', {}).get('action')
                        in ('click', 'drag', 'move', 'type', 'key', 'hotkey', 'press', 'settext', 'scroll')
                        for r in results)):
            verify_failed = True
            failure = {'error_code': 'E_UNVERIFIED_BEFORE_SUBMIT',
                       'error': '前一步操作结果未核实，已停止，不会继续按回车提交。'}
            break
        if on_before_action:
            try:
                on_before_action(i, a)   # 录制用：动作执行前抓焦点/取点元素锚点
            except Exception:
                pass
        t0 = time.time()
        res: dict[str, Any] = {"index": i, "action": a, "ok": False, "detail": ""}
        try:
            name = a["action"]
            if getattr(controller,'independent',False) is True and name in ('move','click','drag','scroll'):
                res['independent'] = True
                pointer = controller.pointer
                if pointer is None:
                    raise RuntimeError('独立指针没有就绪，不会调用真实鼠标。')
                receipt = pointer.perform(a,controller.pointer_size,controller.bindings.get(i),controller.should_stop)
                res.update(receipt)
                if receipt.get('cancelled'):
                    cancelled,stop_reason = True,receipt.get('stop_reason') or controller.reason or 'stopped'
                    if receipt.get('error_code'):
                        failure = {'error_code':receipt['error_code'],'error':receipt['detail']}
                elif res.get('ok') and not res.get('verified') and any(
                        later['action'] not in ('wait','done') for later in actions[i+1:]):
                    failure = {'error_code':'E_POINTER_UNVERIFIED',
                               'error':'后台操作已派发，但未确认效果。已停止后续动作，不会重复发送。'}
                    verify_failed = True
            elif name in ('browser_tab_close','browser_scroll_end','browser_review'):
                import browser_tab
                import browser_scroll
                import browser_reviews
                if not local_window or controller is None:
                    raise RuntimeError('只接受一次明确的浏览器指令。')
                if name == 'browser_tab_close':
                    token = getattr(controller,'tab_target',None)
                    controller.tab_target = None
                    stop = lambda: controller.should_stop() or not browser_tab.enabled(controller.agent.cfg)
                    if not token or stop():
                        raise RuntimeError('未核对当前标签页或安全设置已变化，未关闭。')
                    receipt = browser_tab.run(a,stop,target=token)
                else:
                    if a != getattr(controller,'browser_request',None):
                        raise RuntimeError('未核对当前网页请求。')
                    controller.browser_request = None
                    adapter, parent = (browser_reviews, 'press') if name == 'browser_review' else (browser_scroll, 'scroll')
                    def stop():
                        safety = controller.agent.cfg.get('safety') or {}
                        return (controller.should_stop() or parent not in safety.get('allowed_actions',[parent])
                                or safety.get('allow_' + name, True) is not True)
                    if stop():
                        raise RuntimeError('网页操作已停止或被禁用。')
                    receipt = adapter.run(a,stop)
                res.update(receipt)
                if res.get('ok') and res.get('verified') is not True:
                    res.update(ok=False, error_code='E_BROWSER_UNVERIFIED',detail='浏览器没有可核实的回执，未重复操作。')
                if res.get('cancelled'):
                    cancelled,stop_reason=True,controller.reason or 'stopped'
            elif name == 'wechat_entry':
                import physical_target
                import wechat_entry
                if (a != {'action':'wechat_entry'} or not local_window or not getattr(controller,'wechat_target',None)
                        or getattr(controller, 'direct_mode', False) is not True or controller.pointer_guard is None
                        or getattr(controller, 'entry_from_user', False) is not True
                        or not wechat_entry.enabled(controller.agent.cfg)):
                    res.update(verified=False,error_code='E_WECHAT_ENTRY_DISABLED',detail='未能核对本次指令、窗口或鼠标设置，未点击。')
                else:
                    controller.entry_from_user = False
                    stop = lambda: controller.should_stop() or not wechat_entry.enabled(controller.agent.cfg)
                    res.update(wechat_entry.run(controller.wechat_target, stop, physical_target.wechat_click(controller)))
                    if res.get('ok') and res.get('verified') is not True:
                        res.update(ok=False, error_code='E_WECHAT_ENTRY_UNVERIFIED', detail='没有取得微信主界面回执，未重试。')
            elif name in ('wechat_session','wechat_window'):
                import wechat_session
                import wechat_window
                target = getattr(controller,'wechat_target',None)
                if target is None or len(actions)!=1:
                    res.update(ok=False,verified=False,error_code='E_WECHAT_FOREGROUND',
                               detail=getattr(controller,'wechat_reason','') or '请将微信主窗口置于前台再试。')
                else:
                    if name=='wechat_window':
                        receipt=wechat_window.run(a,target,controller.should_stop)
                    else:
                        opts={'allow_visual':controller.wechat_visual}
                        if getattr(controller,'direct_mode',False) is True:
                            import physical_target
                            if controller.pointer_guard is None or controller.should_stop():
                                raise RuntimeError('鼠标接管保护未就绪或已停止，未点击。')
                            def click_factory():
                                return physical_target.wechat_click(controller)
                            opts['physical_click']=click_factory()
                            opts['physical_click_factory']=click_factory
                            opts['scroll_list']=True
                        receipt=wechat_session.run(a['name'],target,controller.should_stop,**opts)
                    res.update(receipt)
                    if receipt.get('cancelled'):
                        cancelled,stop_reason=True,controller.reason or 'stopped'
                    if res.get('ok') and res.get('verified') is not True:
                        res.update(ok=False,error_code='E_WECHAT_UNVERIFIED',detail='未能核对微信操作结果，未重复执行。')
            elif name == 'product_batch':
                import product_batch
                ticket = getattr(controller,'product_ticket',None)
                if not ticket or not local_window:
                    raise RuntimeError('没有本次核对过的商品列表。')
                controller.product_ticket = None
                def stopped():
                    return controller.should_stop() or not product_batch.enabled(controller.agent.cfg)
                receipt = product_batch.run(a,ticket,stopped,lambda text: controller.agent._status(text,'executing'))
                res.update(receipt)
                if receipt.get('cancelled'):
                    cancelled,stop_reason=True,controller.reason or 'stopped'
                if res.get('ok') and not (res.get('verified') and res.get('file_verified')):
                    res.update(ok=False, detail='未能核实商品表格，已停止。')
            elif name in ('app_launch','page_export'):
                stop = controller.should_stop if controller else lambda: False
                if name == 'app_launch':
                    import app_launch
                    receipt = app_launch.run(a, stop)
                else:
                    import page_export
                    token = getattr(controller, 'page_target', None)
                    if token is None:
                        raise RuntimeError('未锁定网页，取消导出。')
                    controller.page_target = None
                    if a.get('format') == 'notepad_headings':
                        stop = lambda: controller.should_stop() or not page_export.headings_enabled(controller.agent.cfg)
                    else:
                        def stop():
                            safety = controller.agent.cfg.get('safety') or {}
                            return (controller.should_stop() or safety.get('allow_page_export',True) is not True
                                    or 'screenshot' not in safety.get('allowed_actions',['screenshot']))
                    if stop():
                        raise RuntimeError('网页导出或记事本权限已撤销，未写文件。')
                    receipt = page_export.run(a, stop, target=token)
                res.update(receipt)
                if res.get('ok') and not res.get('verified'):
                    res.update(ok=False, detail='缺少有效的目标回执，请核对。')
            elif name == "click":
                px, py = norm_to_px(a["x"], a["y"], (w, h))
                _exec_click(desktop_ops, res, a, px, py, (w, h), tol, controller,
                            expected_hwnd=pinned_input_hwnd)
                if res.pop("_cancelled", False):
                    cancelled = True
                    stop_reason = (controller.reason if controller else "stopped") or "stopped"
                if res.pop("_verify_failed", False):
                    verify_failed = True
            elif name == "move":
                px, py = norm_to_px(a["x"], a["y"], (w, h))
                kw = {'expected_hwnd': pinned_input_hwnd} if pinned_input_hwnd else {}
                r = desktop_ops.click(px, py, button="none", click_type="move", duration=0, **kw)
                res["ok"] = isinstance(r, dict) and r.get("success") is True
                res["screen_x"], res["screen_y"] = px, py
                res["detail"] = f"moved ({px},{py})" if res["ok"] else str((r or {}).get('error') or '鼠标移动未被系统确认。')
                if not res["ok"]:
                    res["error_code"] = 'E_INPUT_REJECTED'
            elif name == "drag":
                sx, sy = norm_to_px(a["x"], a["y"], (w, h))
                points_arg = None
                if isinstance(a.get("points"), list) and a["points"]:
                    points_arg = [list(norm_to_px(p[0], p[1], (w, h))) for p in a["points"]]
                    ex, ey = points_arg[-1]
                else:
                    ex, ey = norm_to_px(a["x2"], a["y2"], (w, h))
                guard = {}
                if a.get("_canvas_hwnd") or a.get("_check_voice_bar"):
                    import canvas_target
                    guard["before_press"] = lambda x, y: canvas_target.check_before_press(a, x, y, points_arg or [(ex, ey)])
                restored, restore_error = True, ""
                try:
                    try:
                        r = desktop_ops.drag(
                            sx, sy, ex, ey, button=a.get("button", "left"),
                            duration_ms=int(a.get("duration", 500)), hold_ms=int(a.get("hold_ms", 80)),
                            points=points_arg,
                            should_stop=(lambda: controller.should_stop()) if controller else None,
                            **guard,
                        )
                    except Exception as exc:  # No receipt: the button may still be held.
                        r = {"error": f"{type(exc).__name__}: {exc}"}
                finally:
                    # Covers success, exception and emergency stop after DOWN. The
                    # native drag releases the mouse first; then park/restoration ends.
                    if a.get("_bar_shift"):
                        try:
                            import canvas_target
                            restored, restore_error = canvas_target.restore_bar(a)
                        except Exception as exc:  # noqa: BLE001
                            restored = False
                            restore_error = f"语音浮窗恢复检查异常：{type(exc).__name__}: {str(exc)[:140]}"
                r = r if isinstance(r, dict) else {}
                stop_reason = _drag_stop_reason(r, res, controller)
                cancelled = bool(stop_reason)
                if stop_reason in ("mouse_release_failed", "mouse_down_failed", "drag_failed"):
                    failure = {"error_code": "E_" + stop_reason.upper(), "error": res["detail"]}
                if not restored:
                    msg = restore_error or "语音浮窗未确认恢复原位，请手动检查浮窗位置。"
                    res["detail"] = ((res.get("detail") + "；") if res.get("detail") else "") + msg
                    res["ok"] = False
                    if failure:
                        failure["error"] = msg if not failure.get("error") else failure["error"] + "；" + msg
                    else:
                        failure = {"error_code": "E_BAR_RESTORE_FAILED", "error": msg}
                    stop_reason = "bar_restore_failed"
                    cancelled = True
                res["screen_x"], res["screen_y"] = sx, sy
                to = r.get("to") if isinstance(r.get("to"), list) and len(r.get("to")) == 2 else [ex, ey]
                res["to_screen_x"], res["to_screen_y"] = int(to[0]), int(to[1])
                res["moved_steps"] = int(r.get("moved_steps") or 0)
            elif name == "window_transform":
                r = desktop_ops.window_transform(
                    title=a.get("title", ""), dx=int(a.get("dx", 0)), dy=int(a.get("dy", 0)),
                    dw=int(a.get("dw", 0)), dh=int(a.get("dh", 0)),
                    width=a.get("width"), height=a.get("height"),
                )
                r = r if isinstance(r, dict) else {}
                res["ok"] = bool(r.get("success", r.get("ok")))
                res["detail"] = str((r.get('detail') if res['ok'] else r.get('error')) or '未能确认窗口位置或大小，请检查窗口状态。')[:300]
                if not res['ok']:
                    res['error_code'] = 'E_WINDOW_TRANSFORM'
                for k in ("hwnd", "title", "before", "after", "target_title"):
                    if k in r:
                        res[k] = r[k]
            elif name == "scroll":
                if a.get("x") is not None:
                    px, py = norm_to_px(a["x"], a["y"], (w, h))
                else:
                    px, py = 0, 0
                if a.get('x') is not None:
                    desktop_ops.mouse_move_to(px, py)
                    if controller and controller.should_stop():
                        cancelled, stop_reason = True, controller.reason or 'stopped'
                        break
                r = desktop_ops.scroll(0, 0, direction=a.get("direction", "down"), amount=int(a.get("amount", 3)))
                res["ok"] = isinstance(r, dict) and r.get("success") is True
                res["detail"] = f"scroll {a.get('direction')} x{a.get('amount')}" if res["ok"] else '滚动未被系统确认。'
                if not res["ok"]:
                    res["error_code"] = 'E_INPUT_REJECTED'
            elif name == "type":
                kw = {'expected_hwnd': pinned_input_hwnd} if pinned_input_hwnd else {}
                if pinned_input_hwnd and not _ensure_input_foreground(pinned_input_hwnd):
                    res.update(ok=False, detail='未能将输入目标窗口切回前台，未输入。',
                               error_code='E_INPUT_FOREGROUND')
                else:
                    target_hwnd = pinned_input_hwnd or _foreground_hwnd()
                    wechat_target = _window_image_basename(target_hwnd) in ('weixin.exe', 'wechat.exe')
                    if wechat_target and _paste_text_to_window(a["text"], pinned_input_hwnd):
                        res["ok"] = True
                        res["detail"] = f"typed {len(a['text'])} chars"
                    else:
                        r = desktop_ops.keys(a["text"], **kw)
                        res["ok"] = isinstance(r, dict) and r.get("success") is True
                        res["detail"] = f"typed {len(a['text'])} chars" if res["ok"] else str((r or {}).get('error') or '键盘输入未被系统确认。')
                        if not res["ok"]:
                            res["error_code"] = str((r or {}).get('error_code') or 'E_INPUT_REJECTED')
            elif name in ('press','settext'):
                from rpa_backend import uia as _uia
                res.update(_semantic_action(_uia, a, controller))
            elif name in ("key", "hotkey"):
                needs_target = bool(pinned_input_hwnd and a["keys"] not in MEDIA_KEYS)
                kw = {'expected_hwnd': pinned_input_hwnd} if needs_target else {}
                if needs_target and not _ensure_input_foreground(pinned_input_hwnd):
                    res.update(ok=False, detail='未能将输入目标窗口切回前台，未按键。',
                               error_code='E_INPUT_FOREGROUND')
                else:
                    r = desktop_ops.hotkey(a["keys"], **kw)
                    res["ok"] = isinstance(r, dict) and r.get("success") is True
                    res["detail"] = f"key {a['keys']}" if res["ok"] else str((r or {}).get("error", "hotkey failed"))
                    if not res["ok"]:
                        res["error_code"] = str((r or {}).get('error_code') or 'E_INPUT_REJECTED')
            elif name == "open":
                exe = _open_target(a["app"])
                try:
                    active0 = windows.active_window()
                    before_hwnd = int((active0 or {}).get('hwnd') or 0) if isinstance(active0, dict) else 0
                except Exception:
                    before_hwnd = 0
                try:
                    before_set = {int(w.get('hwnd') or 0) for w in (windows.list_windows(visible_only=True) or [])
                                  if isinstance(w, dict)}
                except Exception:
                    before_set = set()
                r = procops.start(exe)
                res["ok"] = isinstance(r, dict) and r.get("success") is True
                res["detail"] = f"start {exe}: " + str({k: v for k, v in (r or {}).items() if k in ("pid", "error")})[:100]
                if not res["ok"]:
                    res["error_code"] = 'E_OPEN_FAILED'
                if res["ok"]:
                    winfo, stopped = _wait_window_for_app(windows, a["app"], tol, controller,
                                                          before_hwnd, before_set)
                    if stopped:
                        res["ok"] = False
                        cancelled = True
                        stop_reason = (controller.reason if controller else "stopped") or "stopped"
                        res["detail"] = f"start {exe}；等待窗口出现时被用户停止"
                    elif winfo:
                        res["ok"] = True
                        res["verified"] = True
                        res["window"] = {"hwnd": winfo.get("hwnd"), "title": winfo.get("title"), "process": winfo.get("processName")}
                        res["detail"] = f"start {exe}; window appeared: {winfo.get('title') or winfo.get('processName') or ''}"
                        try:
                            opened_hwnd = int(winfo.get('hwnd') or 0)
                        except Exception:
                            opened_hwnd = 0
                        if opened_hwnd > 0:
                            pinned_input_hwnd = opened_hwnd
                            if controller is not None:
                                try:
                                    controller.input_hwnd = opened_hwnd
                                except Exception:
                                    pass
                    else:
                        res["ok"] = False
                        res["verified"] = False
                        res["error_code"] = 'E_OPEN_UNVERIFIED'
                        timeout_s = int(tol.get("open_window_timeout_ms", 6000) or 0) / 1000.0
                        res["detail"] = f"start {exe}，但 {timeout_s:.1f}s 内未发现窗口（进程可能仍在启动，请人工确认）"
            elif name == "open_url":
                import webbrowser
                snapshot = _browser_open_snapshot(windows)
                try:
                    opened = bool(webbrowser.open(a["url"], new=2, autoraise=True))
                except Exception as exc:  # noqa: BLE001
                    opened = False
                    res["detail"] = f"open website failed: {type(exc).__name__}: {str(exc)[:120]}"
                if opened:
                    res["detail"] = f"open website {a['url']} in default browser"
                    verified, _browser = _verify_browser_open(windows, snapshot)
                    if verified:
                        res["verified"] = True
                        res["detail"] = f"已在默认浏览器打开网站 {a['url']}"
                res["ok"] = bool(opened)
            elif name == "wait":
                ok = _sleep_stop(int(a.get("ms", 500)), controller)
                res["ok"] = ok
                if not ok:
                    cancelled = True
                    stop_reason = (controller.reason if controller else "stopped") or "stopped"
            elif name == "draw":
                kind = str(a.get("kind") or "")
                if kind == "clear":
                    try:
                        import screen_overlay
                        ok = bool(screen_overlay.clear_draw(wait=True))
                        res.update(ok=ok, detail='已清除屏幕标注。' if ok else '未能确认屏幕标注已清除。')
                        if not ok:
                            res['error_code'] = 'E_DRAW_CLEAR'
                    except Exception:
                        res.update(ok=False,detail='屏幕标注暂不可用，未能清除。',error_code='E_DRAW_CLEAR')
                else:
                    try:
                        import screen_overlay
                        spec = {k: v for k, v in a.items() if k not in ("action",)}
                        ok = bool(screen_overlay.draw(spec))
                        res["ok"] = ok
                        res["detail"] = f"draw {kind} on screen overlay" if ok else "screen overlay unavailable"
                    except Exception as exc:  # noqa: BLE001
                        res["ok"] = False
                        res["detail"] = f"draw error: {type(exc).__name__}: {str(exc)[:120]}"
            elif name == "screenshot":
                try:
                    from PIL import ImageGrab
                    from pathlib import Path
                    import datetime as _dt
                    from config import DEFAULT_DATA_DIR
                    cfg = getattr(getattr(controller,'agent',None),'cfg',{}) or {}
                    root = Path(cfg.get('data_dir') or DEFAULT_DATA_DIR)
                    out_dir = root / "screenshots"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    out_path = out_dir / ("screenshot_" + _dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".png")
                    img = ImageGrab.grab()
                    img.save(str(out_path))
                    res["ok"] = True
                    res["saved_path"] = str(out_path)
                    res["detail"] = f"screenshot saved ({out_path.name})"
                except Exception as exc:  # noqa: BLE001
                    res["ok"] = False
                    res["detail"] = f"截图失败：{type(exc).__name__}: {str(exc)[:120]}"
            elif name == 'window_close' and a.get('title') == '微信':
                import wechat_session
                pinned = getattr(controller, 'wechat_target', None)
                if not pinned or len(actions) != 1:
                    raise RuntimeError('没有核验原微信窗口，未操作。')
                controller.wechat_target = None
                safety = controller.agent.cfg.get('safety') or {}
                if ('window_close' not in safety.get('allowed_actions',['window_close'])
                        or not wechat_session._valid(pinned) or controller.should_stop()):
                    raise RuntimeError('微信窗口、焦点或权限已改变，没有关闭。')
                receipt = windows.close_window(pinned.hwnd, wait_ms=350)
                closed = bool((receipt or {}).get('closed'))
                res.update(ok=closed, closed=closed, verified=closed,
                           detail='微信主窗口已关闭。' if closed else '已请求关闭微信窗口，未核实是否已收起，不会重试。')
            elif name == "window_close":
                try:
                    want = str(a.get("title") or "").strip().lower()
                    wins = [w for w in windows.list_windows(title_only=True) if host_window.external(w)]
                    if want:
                        hits = [w for w in wins if want in str(w.get("title") or "").lower()
                                or want in str(w.get("processName") or "").lower()]
                    else:
                        try:
                            cur_fg = int(windows.user32.GetForegroundWindow() or 0)
                        except Exception:
                            cur_fg = 0
                        if not cur_fg or (pinned_input_hwnd and cur_fg != pinned_input_hwnd):
                            raise RuntimeError("前台窗口已切换或与绑定目标不一致，未关闭任何窗口")
                        hits = [w for w in wins if int(w.get("hwnd") or 0) == cur_fg]
                    if want and len(hits) > 1:
                        act = [w for w in hits if w.get("active")]
                        if len(act) == 1:
                            hits = act
                    if not hits:
                        raise RuntimeError("没有找到匹配的非自身窗口")
                    if len(hits) > 1 and want:
                        raise RuntimeError(f"找到 {len(hits)} 个匹配窗口，请说完整标题")
                    target = hits[0]
                    hwnd = int(target.get("hwnd") or 0)
                    if (not host_window.external(target, windows._window_pid)
                            or str(target.get('processName') or '').casefold() in ('weixin.exe', 'wechat.exe')):
                        raise RuntimeError("窗口已变化、属于助手或需专门核验，拒绝关闭")
                    out = windows.close_window(hwnd, wait_ms=350)
                    res["ok"] = True
                    res["detail"] = f"sent WM_CLOSE to 「{str(target.get('title') or '')[:50]}」"
                    res["closed"] = bool((out or {}).get("closed", False))
                    if not res['closed']:
                        res.update(ok=False, detail='已请求关闭，但窗口仍在，请检查是否等待保存。')
                    res["target_title"] = str(target.get("title") or "")[:80]
                except Exception as exc:  # noqa: BLE001
                    res["ok"] = False
                    res["detail"] = f"window_close failed: {type(exc).__name__}: {str(exc)[:120]}"
            elif name == "ask":
                res["ok"] = True
                res["detail"] = f"asked: {a.get('text', '')[:120]}"
            elif name == "done":
                res["ok"] = True
                res["detail"] = "done"
            else:
                res["detail"] = f"unsupported action: {name}"
            res["ok"] = bool(res.get("ok"))
        except Exception as exc:  # noqa: BLE001
            res["ok"] = False
            res["detail"] = f"执行异常：{type(exc).__name__}: {str(exc)[:160]}"
            if "error_code" not in res:
                res["error_code"] = "E_INPUT_REJECTED" if a.get("action") in ("click", "move", "scroll", "type", "key", "hotkey") else "E_EXEC_ERROR"
        res["elapsed_ms"] = int((time.time() - t0) * 1000)
        results.append(res)
        if on_action:
            try:
                on_action(i, a, res)
            except Exception:
                pass
        if cancelled:
            break
        if controller and controller.should_stop():
            cancelled, stop_reason = True, controller.reason or 'stopped'
            break
        if verify_failed or not res['ok']:
            failure = failure or {'error_code': res.get('error_code') or 'E_ACTION_UNCONFIRMED',
                       'error': res.get('detail') or '操作未能确认，已停止后续步骤。'}
            break
    unverified = verify_failed or any(r.get('ok') and (r.get('display_verified') is False or (not r.get('verified') and
                     r['action']['action'] in ('click','drag','move','press','settext','type','key','hotkey','open_url','scroll')))
                     for r in results)
    return {"results": results, "cancelled": cancelled, "stop_reason": stop_reason,
            "verify_failed": verify_failed, 'unverified': unverified, **failure,
            "executed": sum(1 for r in results if r.get("ok")), "attempted": len(results),
            "screen": [w, h]}
