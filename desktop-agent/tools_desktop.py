"""Phase-2 layered desktop tools: UIA observation/actions first, physical input last."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
SRC_PYTHON = ROOT / "src-python"
if SRC_PYTHON.is_dir() and str(SRC_PYTHON) not in sys.path:
    sys.path.insert(0, str(SRC_PYTHON))

if sys.platform == "win32":
    import uiautomation as auto
else:
    auto = None

import host_window
from tool_registry import ToolError, ToolSpec

if sys.platform == "win32":
    _u32 = ct.WinDLL("user32", use_last_error=True)
    _u32.IsWindow.argtypes = [wt.HWND]
    _u32.IsWindow.restype = wt.BOOL
    _u32.GetForegroundWindow.argtypes = []
    _u32.GetForegroundWindow.restype = wt.HWND
    _u32.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    _u32.GetAncestor.restype = wt.HWND
    _u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    _u32.GetWindowThreadProcessId.restype = wt.DWORD
    _u32.GetSystemMetrics.argtypes = [ct.c_int]
    _u32.GetSystemMetrics.restype = ct.c_int

else:
    _u32 = None
_REFS_LOCK = threading.RLock()
_REFS: dict[str, dict[str, Any]] = {}


def _backend():
    from rpa_backend import uia as rpa_uia
    return rpa_uia


def _uia_run(fn: Callable[[], Any], timeout: float = 12.0) -> Any:
    if sys.platform == 'darwin':
        # No Win32 STA/COM on macOS: run inline (AX calls are synchronous and the
        # backend already has internal timeouts). Preserve return values exactly.
        return fn()
    if sys.platform != 'win32':
        raise ToolError('E_PLATFORM_UNSUPPORTED', 'Win32 UIA 桌面控件接口仅支持 Windows，当前平台不可用。', safe_to_fallback=False)
    return _backend()._run_in_uia_thread(fn, timeout=timeout)


def _desktop_ops():
    import actions
    desktop_ops, _proc, _win = actions._backend()
    from rpa_backend import common
    return desktop_ops, common


def _obj(props: dict[str, Any], required: list[str] | None = None, *, extra: bool = False) -> dict[str, Any]:
    sch: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": extra}
    if required is not None:
        sch["required"] = required
    return sch


def _vr(ok: bool, detail: str, checks: list[Any] | None = None) -> dict[str, Any]:
    return {"verified": bool(ok), "detail": detail, "checks": list(checks or [])}


def _pid_of(hwnd: int) -> int:
    if sys.platform == "darwin":
        import macos_ax
        return macos_ax.pid_for_hwnd(int(hwnd))
    pid = wt.DWORD(0)
    _u32.GetWindowThreadProcessId(int(hwnd), ct.byref(pid))
    return int(pid.value)


def _is_password(ctrl) -> bool:
    try:
        return bool(ctrl.IsPassword)
    except Exception:
        return False


def _children(ctrl) -> list[Any]:
    try:
        return list(ctrl.GetChildren() or [])
    except Exception:
        return []


def _walk(root, budget: int = 1400, max_depth: int = 22):
    stack = [(ch, 1) for ch in reversed(_children(root))]
    visited = 0
    while stack and visited < budget:
        node, depth = stack.pop()
        visited += 1
        yield node, depth
        if depth < max_depth:
            kids = _children(node)
            for ch in reversed(kids):
                stack.append((ch, depth + 1))


def _rect(ctrl) -> list[int]:
    try:
        r = ctrl.BoundingRectangle
        return [int(r.left), int(r.top), int(r.right), int(r.bottom)]
    except Exception:
        return [0, 0, 0, 0]


def _value_pattern(ctrl):
    try:
        return ctrl.GetPattern(auto.PatternId.ValuePattern)
    except Exception:
        return None


def _pattern(ctrl, name: str):
    try:
        return ctrl.GetPattern(getattr(auto.PatternId, name))
    except Exception:
        return None


def _role_matches(actual: str, wanted: str | None) -> bool:
    if not wanted:
        return True
    a = str(actual or "").lower()
    b = str(wanted).strip().lower()
    if a == b:
        return True
    a_short = a[:-7] if a.endswith("control") else a
    b_short = b[:-7] if b.endswith("control") else b
    return a_short == b_short


def _resolve_target_hwnd(args: dict[str, Any], *, check_default_self: bool = True) -> tuple[int, bool, dict[str, Any] | None]:
    explicit = args.get("hwnd") is not None
    if sys.platform == "darwin":
        import macos_ax
        if explicit:
            hwnd = int(args["hwnd"])
            info = macos_ax.window_info_macos(hwnd)
        else:
            info = macos_ax.foreground_window_macos()
            hwnd = int(info["hwnd"]) if info else 0
        if not hwnd or not info:
            return hwnd, explicit, _fail("E_WINDOW_NOT_FOUND", "目标窗口不存在。", "ax", committed=False, fallback=True)
        pid = int(info.get("pid") or 0)
        bar = host_window.resolve()
        if (bar and hwnd == int(bar)) or (host_window.bound() and host_window.is_bar(hwnd, pid)):
            return hwnd, explicit, _fail("E_SELF_WINDOW", "目标是助手自身主窗口，拒绝操作。", "ax",
                                         committed=False, fallback=False)
        if not explicit and check_default_self and host_window.is_self(pid, hwnd):
            return hwnd, explicit, _fail("E_SELF_WINDOW", "默认前台窗口属于助手进程，拒绝盲目操作。", "ax",
                                         committed=False, fallback=False)
        return hwnd, explicit, None
    hwnd = int(args["hwnd"]) if explicit else int(_u32.GetForegroundWindow() or 0)
    if not hwnd or not _u32.IsWindow(hwnd):
        return hwnd, explicit, _fail("E_WINDOW_NOT_FOUND", "目标窗口不存在。", "uia", committed=False, fallback=True)
    pid = _pid_of(hwnd)
    bar = host_window.resolve()
    if (bar and hwnd == int(bar)) or (host_window.bound() and host_window.is_bar(hwnd, pid)):
        return hwnd, explicit, _fail("E_SELF_WINDOW", "目标是助手自身主窗口，拒绝操作。", "uia",
                                     committed=False, fallback=False)
    if not explicit and check_default_self and host_window.is_self(pid, hwnd):
        return hwnd, explicit, _fail("E_SELF_WINDOW", "默认前台窗口属于助手进程，拒绝盲目操作。", "uia",
                                     committed=False, fallback=False)
    return hwnd, explicit, None


def _fail(code: str, message: str, layer: str, *, committed: bool, fallback: bool,
          data: dict[str, Any] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": False, "verified": False, "error_code": code, "error": message,
        "side_effect_committed": bool(committed), "safe_to_fallback": bool(fallback),
        "layer": layer, "layer_attempts": [{"layer": layer, "ok": False, "committed": bool(committed),
                                            "error_code": code}],
    }
    if data is not None:
        out["data"] = data
    return out


def _filter_nodes(root, *, target_name: str | None, automation_id: str | None,
                  role: str | None, for_text: bool) -> tuple[list[Any], bool, bool]:
    """Run ONLY on the UIA STA thread. Returns (nodes, password_matched, readonly_matched)."""
    base: list[Any] = []
    password_matched = False
    readonly_matched = False
    tname = str(target_name or "")
    aid = automation_id if automation_id is not None else None

    def meta_match(node) -> bool:
        if not _role_matches(str(node.ControlTypeName or ""), role):
            return False
        if aid is not None and str(node.AutomationId or "") != str(aid):
            return False
        return True

    def name_pass(nodes: list[Any], substring: bool) -> list[Any]:
        if not tname:
            return nodes
        low = tname.lower()
        out = []
        for n in nodes:
            nm = str(n.Name or "")
            if (low in nm.lower()) if substring else (nm == tname):
                out.append(n)
        return out

    for node, _depth in _walk(root):
        try:
            if not meta_match(node):
                continue
            if _is_password(node):
                nm = str(node.Name or "")
                if not tname or nm == tname or (tname.lower() in nm.lower()):
                    password_matched = True
                continue
            if for_text:
                ct_name = str(node.ControlTypeName or "")
                vp = _value_pattern(node)
                if ct_name != "EditControl" and vp is None:
                    continue
                if not bool(node.IsEnabled):
                    continue
            else:
                if not bool(node.IsEnabled):
                    continue
            base.append(node)
        except Exception:
            continue

    exact = name_pass(base, substring=False)
    chosen = exact if exact else name_pass(base, substring=True)
    if for_text:
        writable: list[Any] = []
        for node in chosen:
            vp = _value_pattern(node)
            try:
                if vp is not None and bool(vp.IsReadOnly):
                    readonly_matched = True
                    continue
            except Exception:
                pass
            writable.append(node)
        return writable, password_matched, readonly_matched
    return list(chosen), password_matched, readonly_matched


# --------------------------------------------------------------------------- desktop_observe

def _desktop_observe(args: dict[str, Any], ctx) -> dict[str, Any]:
    ctx.check()
    hwnd, _explicit, err = _resolve_target_hwnd(args, check_default_self=False)
    if err:
        return err
    max_nodes = int(args.get("max_nodes") or 100)

    if sys.platform == "darwin":
        import macos_ax, macos_platform
        guidance = macos_ax.accessibility_guidance()
        if not guidance.get("trusted"):
            return {"ok": False, "error": guidance.get("message") or "需要辅助功能权限",
                    "error_code": "E_ACCESSIBILITY_REQUIRED"}
        raw_els = macos_ax.snapshot_ax_elements(hwnd, max_nodes=max_nodes, timeout=10.0)
        els: list[dict[str, Any]] = []
        for idx, el in enumerate(raw_els, start=1):
            # 输出字段必须严格落在 desktop_observe 的 output_schema 内
            # （elem_props 只允许 ref/name/role/automation_id/rect/enabled/
            # offscreen/is_password/value），多余字段会被 validate_json 拒绝。
            item: dict[str, Any] = {
                "ref": f"e{idx}",
                "name": str(el.get("name", "")),
                "role": str(el.get("role") or "Unknown"),
                "automation_id": str(el.get("automation_id", "") or ""),
                "rect": list(el.get("rect") or [0, 0, 0, 0]),
                "enabled": bool(el.get("enabled", True)),
                "offscreen": bool(el.get("offscreen", False)),
                "is_password": bool(el.get("is_password", False)),
            }
            if not item["is_password"] and el.get("value") is not None:
                item["value"] = str(el["value"])
            els.append(item)
        with _REFS_LOCK:
            for el in els:
                _REFS[el["ref"]] = {
                    "hwnd": hwnd, "runtime_id": [], "automation_id": el["automation_id"],
                    "name": el["name"], "role": el["role"], "rect": list(el["rect"]),
                }
            while len(_REFS) > 5000:
                _REFS.pop(next(iter(_REFS)))
        fg_info = macos_ax.foreground_window_macos()
        fg = int(fg_info["hwnd"]) if fg_info else 0
        sw, sh = macos_platform.screen_size()
        data = {
            "foreground_hwnd": fg,
            "window": {"hwnd": hwnd, "title": _window_title(hwnd), "pid": _pid_of(hwnd)},
            "elements": els,
            "element_count": len(els),
            "screen_size": [int(sw), int(sh)],
        }
        return {"ok": True, "data": data, "verified": True, "side_effect_committed": False,
                "layer": "ax", "layer_attempts": [{"layer": "ax", "ok": True, "committed": False}]}

    def _snapshot():
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None
        els: list[dict[str, Any]] = []
        for node, _depth in _walk(root, budget=max(200, max_nodes * 6)):
            if len(els) >= max_nodes:
                break
            try:
                pw = _is_password(node)  # Always check password BEFORE any Value access.
                ct_name = str(node.ControlTypeName or "Unknown")
                name = str(node.Name or "")[:120]
                aid = str(node.AutomationId or "")[:120]
                enabled = bool(node.IsEnabled)
                offscreen = bool(node.IsOffscreen)
                rect = _rect(node)
                item: dict[str, Any] = {
                    "ref": f"e{len(els) + 1}", "name": name, "role": ct_name,
                    "automation_id": aid, "rect": rect, "enabled": enabled,
                    "offscreen": offscreen, "is_password": pw,
                }
                if not pw:
                    vp = _value_pattern(node)
                    if vp is not None:
                        try:
                            val = vp.Value
                            if isinstance(val, str):
                                item["value"] = val[:80]
                        except Exception:
                            pass
                try:
                    rid = [int(x) for x in (node.GetRuntimeId() or ())]
                except Exception:
                    rid = []
                item["_runtime_id"] = rid
                els.append(item)
            except Exception:
                continue
        return els

    els = _uia_run(_snapshot, timeout=12.0)
    if els is None:
        return _fail("E_UIA_UNAVAILABLE", "无法读取目标窗口 UIA 根节点。", "uia", committed=False, fallback=True)

    with _REFS_LOCK:
        for el in els:
            rid = el.pop("_runtime_id", [])
            _REFS[el["ref"]] = {
                "hwnd": hwnd, "runtime_id": rid, "automation_id": el["automation_id"],
                "name": el["name"], "role": el["role"], "rect": list(el["rect"]),
            }
        while len(_REFS) > 5000:
            _REFS.pop(next(iter(_REFS)))

    skey = f"uia:elements:{hwnd}"
    if ctx.task_ctx is not None:
        siblings = []
        for i, el in enumerate(els):
            label = el["name"] or el["role"]
            e = ctx.task_ctx.remember_entity(
                "element", label, ref={"hwnd": hwnd, "ref": el["ref"],
                                        "name": el["name"], "automation_id": el["automation_id"]},
                rect=list(el["rect"]), meta={"role": el["role"], "is_password": el["is_password"]},
                siblings_key=skey, sibling_index=i,
            )
            siblings.append({"entity": e, "rect": list(el["rect"])})
        ctx.task_ctx.set_siblings(skey, siblings)

    fg = int(_u32.GetForegroundWindow() or 0)
    data = {
        "foreground_hwnd": fg,
        "window": {"hwnd": hwnd, "title": _window_title(hwnd), "pid": _pid_of(hwnd)},
        "elements": els, "element_count": len(els),
        "screen_size": [int(_u32.GetSystemMetrics(0)), int(_u32.GetSystemMetrics(1))],
    }
    return {"ok": True, "data": data, "verified": True, "side_effect_committed": False,
            "layer": "uia", "layer_attempts": [{"layer": "uia", "ok": True, "committed": False}]}


def _window_title(hwnd: int) -> str:
    if sys.platform == "darwin":
        import macos_ax
        info = macos_ax.window_info_macos(int(hwnd))
        return str((info or {}).get("title") or "")
    # Win32 window text only — never create COM objects on a non-STA caller thread.
    buf = ct.create_unicode_buffer(512)
    try:
        ct.windll.user32.GetWindowTextW(int(hwnd), buf, 512)
        return buf.value
    except Exception:
        return ""


def _verify_desktop_observe(args, env, vctx):
    d = env.get("data") or {}
    w = d.get("window") or {}
    hwnd = int(w.get("hwnd") or 0)
    els = d.get("elements") or []
    refs = [el.get("ref") for el in els]
    seq_ok = refs == [f"e{i + 1}" for i in range(len(els))]
    if sys.platform == "darwin":
        import macos_ax
        live = bool(hwnd and macos_ax.window_info_macos(hwnd) is not None)
    else:
        live = bool(hwnd and _u32.IsWindow(hwnd))
    ok = live and d.get("element_count") == len(els) and seq_ok and len(refs) == len(set(refs))
    return _vr(ok, "已检查窗口存活与元素编号完整性", [{"live": live, "elements": len(els)}])


# --------------------------------------------------------------------------- uia_invoke

def _window_has_text(hwnd: int, needle: str) -> bool:
    target = str(needle or "")
    if not target:
        return False
    if sys.platform == "darwin":
        import macos_ax
        return macos_ax.ax_window_has_text(int(hwnd), target, timeout=6.0)

    def _scan():
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return False
        for node in [root] + [n for n, _d in _walk(root, budget=1200)]:
            try:
                if _is_password(node):
                    continue
                if target in str(node.Name or ""):
                    return True
                vp = _value_pattern(node)
                if vp is not None:
                    val = vp.Value
                    if isinstance(val, str) and target in val:
                        return True
            except Exception:
                continue
        return False

    try:
        return bool(_uia_run(_scan, timeout=6.0))
    except Exception:
        return False


def _invoke_pre(args, ctx):
    if not args.get("target_name") and not args.get("automation_id"):
        return "uia_invoke 至少需要 target_name 或 automation_id 之一"
    return None


def _uia_invoke(args: dict[str, Any], ctx) -> dict[str, Any]:
    ctx.check()
    hwnd, _explicit, err = _resolve_target_hwnd(args)
    if err:
        return err
    if sys.platform == "darwin":
        import macos_ax
        raw_index = args.get("index")
        res = macos_ax.ax_invoke(
            hwnd,
            target_name=args.get("target_name"),
            automation_id=args.get("automation_id"),
            role=args.get("role"),
            index=int(raw_index) if raw_index is not None else None,
            timeout=10.0,
        )
        st = res.get("status")
        if st == "no_permission":
            g = res.get("guidance") or macos_ax.accessibility_guidance()
            return _fail("E_ACCESSIBILITY_PERMISSION", g["message"], "ax", committed=False, fallback=False, data={"guidance": g})
        if st == "notfound":
            return _fail("E_NOT_FOUND", "目标窗口中未找到匹配且可用的 macOS AX 控件（未执行任何点击）。", "ax", committed=False, fallback=True)
        if st == "ambiguous":
            return _fail("E_AMBIGUOUS", f"匹配到 {res.get('count')} 个同名控件，拒绝盲点第一个。", "ax", committed=False, fallback=False)
        if st == "not_frontmost":
            return _fail("E_NOT_FRONT", "目标窗口不在前台，未执行盲点击（会点到别的窗口）。", "ax",
                         committed=False, fallback=False)
        if st != "done":
            return _fail("E_NO_PATTERN", "目标控件不支持 AXPress/点击操作，未执行动作。", "ax", committed=False, fallback=True)
        # output_schema 只允许 hwnd/method/target_name/effect_verified
        effect_verified = bool(res.get("state_ok", True))
        data = {
            "hwnd": hwnd,
            "target_name": str(res.get("target_name", "") or ""),
            "method": str(res.get("method", "ax_axpress") or "ax_axpress"),
            "effect_verified": effect_verified,
        }
        return {"ok": True, "data": data, "verified": effect_verified,
                "side_effect_committed": True, "layer": "ax",
                "layer_attempts": [{"layer": "ax", "ok": True, "committed": True}]}
    target_name = str(args.get("target_name") or "") or None
    automation_id = args.get("automation_id")
    role = args.get("role")
    index = int(args.get("index") or 1)
    expect_text = args.get("expect_text")

    def _act():
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return {"status": "notfound"}
        matches = _filter_nodes(root, target_name=target_name, automation_id=automation_id,
                                role=role, for_text=False)[0]
        if not matches:
            return {"status": "notfound"}
        if len(matches) > 1 and ((not automation_id) or index > 1):
            return {"status": "ambiguous", "count": len(matches)}
        pos = max(0, min(index - 1, len(matches) - 1)) if index > 1 else 0
        ctrl = matches[pos]
        ct_name = str(ctrl.ControlTypeName or "")
        name = str(ctrl.Name or "")
        try:
            tp = _pattern(ctrl, "TogglePattern") if ct_name == "CheckBoxControl" else None
            sp = _pattern(ctrl, "SelectionItemPattern") if tp is None else None
            ip = _pattern(ctrl, "InvokePattern")
            if tp is not None:
                before = int(tp.ToggleState)
                tp.Toggle()
                time.sleep(0.1)
                after = int(tp.ToggleState)
                return {"status": "done", "method": "toggle", "state_ok": after != before,
                        "target_name": name or (target_name or automation_id or "")}
            if sp is not None and (ct_name in ("ListItemControl", "TabItemControl", "RadioButtonControl") or ip is None):
                was = bool(sp.IsSelected)
                sp.Select()
                time.sleep(0.1)
                now = bool(sp.IsSelected)
                return {"status": "done", "method": "select", "state_ok": bool(now and not was),
                        "target_name": name or (target_name or automation_id or "")}
            if ip is not None:
                ip.Invoke()
                return {"status": "done", "method": "invoke", "state_ok": False,
                        "target_name": name or (target_name or automation_id or "")}
            return {"status": "no_pattern"}
        except Exception as exc:
            # COM failure during pattern invocation may or may not have reached the provider.
            return {"status": "invoke_error", "exc": type(exc).__name__}

    result = _uia_run(_act, timeout=15.0)
    status = result.get("status")
    if status == "notfound":
        return _fail("E_NOT_FOUND", "目标窗口中未找到匹配且可用的 UIA 控件（未执行任何点击）。",
                     "uia", committed=False, fallback=True)
    if status == "ambiguous":
        return _fail("E_AMBIGUOUS", f"匹配到 {result.get('count')} 个同名控件，拒绝盲点第一个。",
                     "uia", committed=False, fallback=False)
    if status == "no_pattern":
        return _fail("E_NO_PATTERN", "目标控件不支持 Invoke/Toggle/Select 模式，未执行动作。",
                     "uia", committed=False, fallback=True)
    if status == "invoke_error":
        return _fail("E_UIA_INVOKE_FAILED", f"UIA 调用异常（{result.get('exc')}），无法排除已触发可能。",
                     "uia", committed=True, fallback=False)

    method = result["method"]
    if expect_text:
        budget = min(3.0, max(0.0, ctx.remaining(3.5)))
        deadline = time.monotonic() + budget
        verified = _window_has_text(hwnd, str(expect_text))
        while not verified and time.monotonic() < deadline:
            ctx.check()
            time.sleep(0.1)
            verified = _window_has_text(hwnd, str(expect_text))
        verified = bool(verified)
    elif method in ("toggle", "select"):
        verified = bool(result.get("state_ok"))
    else:
        verified = False

    ok_note = "" if verified else ("已调用 Invoke，但未提供 expect_text 或尚无法独立证明业务效果，需要重新观察，不换层盲点。"
                                  if not expect_text else "已执行动作但在限定时间内未观察到期望文本，不换层重复执行。")
    env: dict[str, Any] = {
        "ok": True,
        "data": {"hwnd": hwnd, "method": method, "target_name": str(result.get("target_name") or ""),
                 "effect_verified": verified},
        "verified": verified, "side_effect_committed": True, "layer": "uia",
        "layer_attempts": [{"layer": "uia", "ok": True, "verified": verified, "committed": True}],
    }
    if ok_note:
        env["error"] = ok_note
    return env


def _verify_uia_invoke(args, env, vctx):
    d = env.get("data") or {}
    hwnd = int(d.get("hwnd") or args.get("hwnd") or 0)
    if sys.platform == "darwin":
        import macos_ax
        live = bool(hwnd and macos_ax.window_info_macos(hwnd))
        if not live:
            return _vr(False, "目标窗口已不存在", [])
        if args.get("expect_text"):
            found = macos_ax.ax_window_has_text(hwnd, str(args["expect_text"]))
            return _vr(found, "已重新扫描 AX 文本核对 expect_text", [{"expect_found": found}])
        ok = bool(env.get("verified"))
        return _vr(ok, "窗口存活；AX 动作结果以 state_ok 为准", [{"window_alive": live, "method": d.get("method")}])
    live = bool(hwnd and _u32.IsWindow(hwnd))
    if not live:
        return _vr(False, "目标窗口已不存在", [])
    if args.get("expect_text"):
        found = _window_has_text(hwnd, str(args["expect_text"]))
        return _vr(found, "已重新扫描窗口 UIA 文本核对 expect_text", [{"expect_found": found}])
    ok = bool(env.get("verified"))
    return _vr(ok, "窗口存活；非状态模式未伪造独立效果证明", [{"window_alive": live, "method": d.get("method")}])


# --------------------------------------------------------------------------- uia_set_text

def _mac_readback(hwnd: int, target_name: str | None, automation_id: str | None,
                 index: int | None = None, role: str | None = None):
    """macOS：重读写入时选中的那个控件的文本（供 _verify_uia_set_text 使用）。

    使用与 macos_ax.ax_set_text 相同的匹配函数与 index 规则，因此显式
    index>1 时核对的是第 index 个匹配控件，而不是第一个。
    """
    try:
        import macos_ax
        matches = macos_ax._find_matching_ax(
            hwnd, target_name=target_name, automation_id=automation_id, role=role,
            editable_only=True, timeout=6.0,
        )
        if not matches:
            matches = macos_ax._find_matching_ax(
                hwnd, target_name=target_name, automation_id=automation_id, role=role,
                editable_only=False, timeout=6.0,
            )
    except Exception:
        return False, None
    if not matches:
        return False, None
    if len(matches) > 1 and index is None:
        # 写入阶段此时会返回 E_AMBIGUOUS；核对阶段同样不能猜第一个。
        return False, None
    hit = macos_ax._pick_match(matches, index)
    if hit is None:
        return False, None
    if hit.get("is_password"):
        return False, None
    elem = hit.get("_ax_elem")
    val = None
    if elem is not None and getattr(macos_ax, "AS", None) is not None:
        try:
            val = macos_ax._ax_attr(elem, "AXValue")
        except Exception:
            val = None
    if val is None:
        val = hit.get("value")
    return (True, "" if val is None else str(val))


def _find_edit_readback(hwnd: int, target_name: str | None, automation_id: str | None,
                        text_name_hint: str | None = None) -> tuple[bool, str | None]:
    def _read():
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return None
        found = _filter_nodes(root, target_name=target_name, automation_id=automation_id,
                              role=None, for_text=True)[0]
        if len(found) != 1 or _is_password(found[0]):
            return None
        ctrl = found[0]
        vp = _value_pattern(ctrl)
        if vp is not None:
            try:
                return True, str(vp.Value if vp.Value is not None else "")
            except Exception:
                return False, None
        try:
            return True, str(ctrl.Name or "")
        except Exception:
            return False, None

    try:
        return _uia_run(_read, timeout=8.0) or (False, None)
    except Exception:
        return False, None


def _uia_set_text(args: dict[str, Any], ctx) -> dict[str, Any]:
    ctx.check()
    text = str(args.get("text") or "")
    target_name = str(args.get("target_name") or "") or None
    automation_id = args.get("automation_id")
    hwnd, _explicit, err = _resolve_target_hwnd(args)
    if err:
        return err
    if sys.platform == "darwin":
        import macos_ax
        raw_index = args.get("index")
        res = macos_ax.ax_set_text(
            hwnd,
            text,
            target_name=target_name,
            automation_id=automation_id,
            role=args.get("role"),
            index=int(raw_index) if raw_index is not None else None,
            clear_first=bool(args.get("clear_first", True)),
            press_enter=bool(args.get("press_enter", False)),
            timeout=10.0,
        )
        st = res.get("status")
        if st == "no_permission":
            g = res.get("guidance") or macos_ax.accessibility_guidance()
            return _fail("E_ACCESSIBILITY_PERMISSION", g["message"], "ax", committed=False, fallback=False, data={"guidance": g})
        if st == "password":
            return _fail("E_PASSWORD_PROTECTED", "目标是密码框，拒绝写入且不读取其值。", "ax", committed=False, fallback=False)
        if st == "notfound":
            return _fail("E_NOT_FOUND", "未找到唯一可用的非密码可写控件，未写入任何文字。", "ax", committed=False, fallback=True)
        if st == "ambiguous":
            return _fail("E_AMBIGUOUS", f"匹配到 {res.get('count')} 个可写控件，拒绝随机写入。",
                         "ax", committed=False, fallback=False)
        if st != "done":
            return _fail("E_UIA_SET_VALUE_FAILED", f"AXValue 写入失败（{res.get('exc')}）。", "ax", committed=False, fallback=False)
        # output_schema 的 method 只允许 uia_value / keyboard
        raw_method = str(res.get("method") or "")
        method = "keyboard" if raw_method.startswith("key") or raw_method == "keyboard" else "uia_value"
        data = {
            "hwnd": hwnd,
            "target_name": str(res.get("target_name") or "")[:120],
            "text_len": len(text),
            "method": method,
            "value_matched": bool(res.get("value_matched")),
        }
        return {"ok": True, "data": data, "verified": bool(res.get("value_matched")),
                "side_effect_committed": True, "layer": "ax",
                "layer_attempts": [{"layer": "ax", "ok": True, "committed": True}]}
    method = "uia_value"
    target_label = target_name or str(automation_id or "")

    def _step():
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return {"status": "notfound"}
        matches, pw_hit, ro_hit = _filter_nodes(root, target_name=target_name,
                                                automation_id=automation_id, role=None, for_text=True)
        if not matches:
            if pw_hit:
                return {"status": "password"}
            if ro_hit:
                return {"status": "readonly"}
            return {"status": "notfound"}
        if len(matches) > 1:
            return {"status": "ambiguous", "count": len(matches)}
        ctrl = matches[0]
        nm = str(ctrl.Name or "") or target_label
        vp = _value_pattern(ctrl)
        if vp is not None:
            try:
                if bool(vp.IsReadOnly):
                    return {"status": "readonly"}
            except Exception:
                pass
            try:
                vp.SetValue(text)
            except Exception as exc:
                return {"status": "write_error", "exc": type(exc).__name__}
            time.sleep(0.08)
            try:
                val = vp.Value  # Non-password guaranteed by _filter_nodes.
                matched = isinstance(val, str) and val == text
            except Exception:
                matched = False
            return {"status": "done", "method": "uia_value", "value_matched": matched, "target_name": nm}
        # ValuePattern unavailable: focus via UIA, keyboard is sent outside the UIA call below.
        try:
            ctrl.SetFocus()
            time.sleep(0.08)
        except Exception:
            pass
        return {"status": "keyboard_ready", "target_name": nm}

    res = _uia_run(_step, timeout=15.0)
    st = res.get("status")
    if st == "notfound":
        return _fail("E_NOT_FOUND", "未找到唯一可用的非密码可写控件，未写入任何文字。",
                     "uia", committed=False, fallback=True)
    if st == "password":
        return _fail("E_PASSWORD_PROTECTED", "目标是密码框，拒绝写入且不读取其值，也不会回退物理键盘。",
                     "uia", committed=False, fallback=False)
    if st == "readonly":
        return _fail("E_READ_ONLY", "目标控件为只读，未执行写入。", "uia", committed=False, fallback=False)
    if st == "ambiguous":
        return _fail("E_AMBIGUOUS", f"匹配到 {res.get('count')} 个可写控件，拒绝随机写入。",
                     "uia", committed=False, fallback=False)
    if st == "write_error":
        return _fail("E_UIA_SET_VALUE_FAILED", f"ValuePattern.SetValue 抛出 {res.get('exc')}，可能已部分写入，已停止且不重试。",
                     "uia", committed=True, fallback=False)

    if st == "done":
        method = "uia_value"
        value_matched = bool(res.get("value_matched"))
        target_label = str(res.get("target_name") or target_label)
    else:
        method = "keyboard"
        target_label = str(res.get("target_name") or target_label)
        ctx.check()
        fg = int(_u32.GetForegroundWindow() or 0)
        top_fg = int(_u32.GetAncestor(fg, 2) or 0) if fg else 0
        if fg != hwnd and top_fg != hwnd:
            return _fail("E_FOCUS_MISMATCH", "键盘回退前校验前台窗口不是目标窗口，未发送任何按键。",
                         "uia", committed=False, fallback=False)
        try:
            import actions
            actions.validate_action({"action": "type", "text": text}, ctx.cfg)
        except Exception as exc:
            return _fail("E_KEYBOARD_TEXT_INVALID", f"文本不适合键盘回退输入（{type(exc).__name__}），未发送按键。",
                         "uia", committed=False, fallback=False)
        desktop_ops, common = _desktop_ops()
        try:
            # Clear existing content once, then send Unicode keys with hwnd re-check inside desktop_ops.
            clear_r = desktop_ops.hotkey("ctrl+a", expected_hwnd=hwnd)
            if not (isinstance(clear_r, dict) and clear_r.get("success") is True):
                return _fail("E_KEYBOARD_CLEAR_FAILED", "清空输入框快捷键未成功派发，未继续输入。",
                             "uia", committed=False, fallback=False)
            ctx.check()
            kr = desktop_ops.keys(text, expected_hwnd=hwnd)
            if not (isinstance(kr, dict) and kr.get("success") is True):
                return _fail("E_KEYBOARD_DISPATCH_FAILED", "键盘输入回执未明确 success=True，停止且不重发。",
                             "uia", committed=True, fallback=False)
        except common.InputRejected:
            return _fail("E_INPUT_REJECTED", "键盘输入被系统拒绝；输入中途拒绝可能已有部分字符写入，不重发。",
                         "uia", committed=True, fallback=False)
        except Exception as exc:
            return _fail("E_KEYBOARD_EXCEPTION", f"键盘输入异常（{type(exc).__name__}），不重发。",
                         "uia", committed=True, fallback=False)
        time.sleep(0.12)
        _ok_read, val = _find_edit_readback(hwnd, target_name, automation_id)
        value_matched = val is not None and val == text

    data = {"hwnd": hwnd, "target_name": target_label[:120], "text_len": len(text),
            "value_matched": value_matched, "method": method}
    layer = "uia" if method == "uia_value" else "physical_input"
    env: dict[str, Any] = {
        "ok": True, "data": data, "verified": value_matched,
        "side_effect_committed": True, "layer": layer,
        "layer_attempts": [{"layer": layer, "ok": True, "verified": value_matched, "committed": True}],
    }
    if not value_matched:
        env["error"] = "目标控件回读文本与请求不一致；可能已写入部分或全部内容，已停止且绝不盲目重写。"
    return env


def _verify_uia_set_text(args, env, vctx):
    d = env.get("data") or {}
    hwnd = int(d.get("hwnd") or args.get("hwnd") or 0)
    if sys.platform == "darwin":
        import macos_ax
        if not hwnd or not macos_ax.window_info_macos(hwnd):
            return _vr(False, "目标窗口已不存在，无法回读核对", [])
        raw_index = args.get("index")
        ok_read, val = _mac_readback(hwnd, str(args.get("target_name") or "") or None, args.get("automation_id"),
                                     index=int(raw_index) if raw_index is not None else None,
                                     role=args.get("role"))
        expected = str(args.get("text") or "")
        matched = bool(ok_read and val is not None and val == expected)
        return _vr(matched, "已从 macOS AX 控件独立重读文本并做精确比较（不回显原文）",
                   [{"read_ok": ok_read, "text_len": len(val) if val is not None else None, "match": matched}])
    if not hwnd or not _u32.IsWindow(hwnd):
        return _vr(False, "目标窗口已不存在，无法回读核对", [])
    ok_read, val = _find_edit_readback(hwnd, str(args.get("target_name") or "") or None, args.get("automation_id"))
    expected = str(args.get("text") or "")
    matched = bool(ok_read and val is not None and val == expected)
    return _vr(matched, "已从目标控件独立重读 ValuePattern/UIA 文本并做精确比较（不回显原文）",
               [{"read_ok": ok_read, "text_len": len(val) if val is not None else None, "match": matched}])


# --------------------------------------------------------------------------- desktop_input

def _desktop_input_pre(args, ctx):
    kind = args.get("kind")
    if kind == "type" and not args.get("text"):
        return "kind=type 需要提供非空 text"
    if kind in ("key", "hotkey") and not args.get("keys"):
        return f"kind={kind} 需要提供 keys"
    return None


def _desktop_input(args: dict[str, Any], ctx) -> dict[str, Any]:
    ctx.check()
    import actions
    kind = str(args.get("kind") or "")
    raw_keys = str(args.get("keys") or "")
    try:
        if kind == "type":
            norm = actions.validate_action({"action": "type", "text": str(args.get("text") or "")}, ctx.cfg)
            payload = str(norm["text"])
        elif kind == "key":
            norm = actions.validate_action({"action": "key", "keys": raw_keys}, ctx.cfg)
            payload = str(norm["keys"])
        else:
            norm = actions.validate_action({"action": "hotkey", "keys": raw_keys}, ctx.cfg)
            payload = str(norm["keys"])
    except actions.ActionPlanError as exc:
        # Includes safety policy / blocked hotkeys from DEFAULT_BLOCKED_HOTKEYS and cfg.safety.blocked_hotkeys.
        msg = str(exc)
        if payload_has_enter(raw_keys) and kind != "type":
            msg += "（注意：Enter 可能提交当前界面）"
        return _fail("E_INPUT_POLICY", msg, "physical_input", committed=False, fallback=False)

    ctx.check()
    expected = args.get("expected_hwnd")
    if sys.platform == "darwin":
        import macos_ax
        fg_info = macos_ax.foreground_window_macos()
        fg = int(fg_info["hwnd"]) if fg_info else 0
        if expected is not None and fg != int(expected):
            return _fail("E_INPUT_TARGET_CHANGED", f"前台窗口已变化（当前 {fg} != 期望 {int(expected)}），未发送输入。",
                         "physical_input", committed=False, fallback=False)
        r = macos_ax.ax_desktop_input(
            text=payload if kind == "type" else None,
            keys=payload if kind != "type" else None,
        )
        if not r.get("ok"):
            return _fail(str(r.get("code") or "E_INPUT_DISPATCH_FAILED"),
                         str((r.get("guidance") or {}).get("message") or r.get("message") or "macOS 物理输入失败"),
                         "physical_input", committed=False, fallback=False)
        data = {"dispatched": True, "kind": kind, "text_len": len(payload) if kind == "type" else len(raw_keys)}
        return {"ok": True, "data": data, "verified": False, "side_effect_committed": True,
                "layer": "physical_input",
                "layer_attempts": [{"layer": "physical_input", "ok": True, "verified": False, "committed": True}]}
    fg = int(_u32.GetForegroundWindow() or 0)
    if expected is not None and fg != int(expected):
        note = "；Enter 可能提交表单，已在发送前拦截" if (payload.lower() == "enter" or "enter" in payload.lower()) else ""
        return _fail("E_INPUT_TARGET_CHANGED", f"前台窗口已变化（当前 {fg} != 期望 {int(expected)}），未发送输入{note}。",
                     "physical_input", committed=False, fallback=False)

    desktop_ops, common = _desktop_ops()
    try:
        if kind == "type":
            r = desktop_ops.keys(payload, expected_hwnd=expected)
        else:
            r = desktop_ops.hotkey(payload, expected_hwnd=expected)
    except common.InputRejected as exc:
        cur_fg = int(_u32.GetForegroundWindow() or 0)
        code = "E_INPUT_TARGET_CHANGED" if (expected is not None and cur_fg != int(expected)) else "E_INPUT_REJECTED"
        return _fail(code, "输入被安全层拒绝，未继续重试。", "physical_input",
                     committed=False if (code == "E_INPUT_TARGET_CHANGED" or kind != "type") else True,
                     fallback=False)
    except Exception as exc:
        return _fail("E_INPUT_DISPATCH_FAILED", f"物理输入调用异常（{type(exc).__name__}），不重发。",
                     "physical_input", committed=True, fallback=False)

    dispatched = isinstance(r, dict) and r.get("success") is True
    if not dispatched:
        return _fail("E_INPUT_DISPATCH_FAILED", "desktop_ops 返回结果未明确 success is True，按未确认失败处理且不重试。",
                     "physical_input", committed=True, fallback=False)

    data = {"dispatched": True, "kind": kind,
            "text_len": len(payload) if kind == "type" else len(raw_keys)}
    return {
        "ok": True, "data": data, "verified": False, "side_effect_committed": True,
        "layer": "physical_input",
        "layer_attempts": [{"layer": "physical_input", "ok": True, "verified": False, "committed": True}],
        "error": "SendInput 已派发但业务效果未独立核实（含 Enter 时可能触发提交），需重新观察。",
    }


def payload_has_enter(keys: str) -> bool:
    return "enter" in str(keys or "").lower() or "return" in str(keys or "").lower()


def _verify_desktop_input(args, env, vctx):
    d = env.get("data") or {}
    # Verify never turns an unconfirmed SendInput dispatch into a verified business effect.
    ok = False
    if sys.platform == "darwin":
        import macos_ax
        fg_info = macos_ax.foreground_window_macos()
        fg_now = int(fg_info["hwnd"]) if fg_info else 0
    else:
        fg_now = int(_u32.GetForegroundWindow() or 0)
    return _vr(ok, "键盘事件已派发（或未核实业务结果），无独立环境证据可证明业务生效；如实保持未核实。",
               [{"dispatched": d.get("dispatched") is True, "foreground": fg_now}])


# --------------------------------------------------------------------------- specs

def get_tool_specs() -> list[ToolSpec]:
    rect_s = {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer"}}
    specs: list[ToolSpec] = []

    elem_props = {
        "ref": {"type": "string"}, "name": {"type": "string"}, "role": {"type": "string"},
        "automation_id": {"type": "string"}, "rect": rect_s, "enabled": {"type": "boolean"},
        "offscreen": {"type": "boolean"}, "is_password": {"type": "boolean"},
        "value": {"type": "string"},
    }
    elem_sch = _obj(elem_props, required=["ref", "name", "role", "automation_id", "rect", "enabled", "offscreen", "is_password"])
    specs.append(ToolSpec(
        name="desktop_observe",
        description="只读读取指定 hwnd 或当前前台窗口的 UIA 子树摘要（含角色、AutomationId、坐标与兄弟序号），绝不激活、不聚焦、不读取密码值。",
        parameters=_obj({"hwnd": {"type": "integer", "minimum": 1},
                         "max_nodes": {"type": "integer", "minimum": 1, "maximum": 250},
                         "include_ocr": {"type": "boolean"}}, required=[]),
        output_schema=_obj({
            "foreground_hwnd": {"type": "integer"},
            "window": _obj({"hwnd": {"type": "integer"}, "title": {"type": "string"}, "pid": {"type": "integer"}}),
            "elements": {"type": "array", "items": elem_sch},
            "element_count": {"type": "integer"},
            "screen_size": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}},
        }),
        when_to_use=("在操作桌面控件前需要了解目标窗口有哪些可交互 UIA 元素、名称与坐标时",),
        risk_level="read", risk_categories=(), timeout_sec=18.0,
        verify=_verify_desktop_observe, recordable=False, replayable=False, parameterizable=False,
        fn=_desktop_observe, layers=("uia",), idempotent=True,
    ))

    specs.append(ToolSpec(
        name="uia_invoke",
        description="按名称/AutomationId/角色在目标窗口 UIA 树中唯一定位并优先用 Invoke/Toggle/Select 模式触发控件，不移动系统鼠标；expect_text 可轮询真实文本验证。",
        parameters=_obj({
            "target_name": {"type": "string", "maxLength": 200},
            "role": {"type": "string", "maxLength": 40},
            "automation_id": {"type": "string", "maxLength": 200},
            "hwnd": {"type": "integer", "minimum": 1},
            "index": {"type": "integer", "minimum": 1, "maximum": 50},
            "expect_text": {"type": "string", "maxLength": 200},
        }, required=[]),
        output_schema=_obj({
            "hwnd": {"type": "integer"}, "method": {"type": "string"},
            "target_name": {"type": "string"}, "effect_verified": {"type": "boolean"},
        }),
        when_to_use=("已确认目标按钮/菜单/复选框名称或 AutomationId，想避免物理鼠标点击时",),
        risk_level="medium", risk_categories=("input",), timeout_sec=20.0,
        verify=_verify_uia_invoke, recordable=True, replayable=True, parameterizable=False,
        fn=_uia_invoke, precondition=_invoke_pre, layers=("uia", "physical_input"),
    ))

    specs.append(ToolSpec(
        name="uia_set_text",
        description="向唯一非密码可写编辑控件写入文本：优先 UIA ValuePattern.SetValue 并精确回读，ValuePattern 不可用时才在锁外回退键盘输入；data 不回显原文。",
        parameters=_obj({
            "text": {"type": "string", "maxLength": 20000},
            "target_name": {"type": "string", "maxLength": 200},
            "automation_id": {"type": "string", "maxLength": 200},
            "hwnd": {"type": "integer", "minimum": 1},
            "index": {"type": "integer", "minimum": 1, "maximum": 50},
        }, required=["text"]),
        output_schema=_obj({
            "hwnd": {"type": "integer"}, "target_name": {"type": "string"},
            "text_len": {"type": "integer"}, "value_matched": {"type": "boolean"},
            "method": {"type": "string", "enum": ["uia_value", "keyboard"]},
        }),
        when_to_use=("需要向明确的编辑框填入文字且希望回读精确核对结果时",),
        risk_level="low", risk_categories=("input",), timeout_sec=22.0,
        verify=_verify_uia_set_text, recordable=True, replayable=True, parameterizable=True,
        fn=_uia_set_text, layers=("uia", "physical_input"), param_hints={"text": "要输入的文字"},
    ))

    specs.append(ToolSpec(
        name="desktop_input",
        description="物理键盘兜底工具（type/key/hotkey），经过 actions 与 blocked hotkeys 策略及 expected_hwnd 前台校验后调用 desktop_ops；只证明已派发，不伪造业务已生效。",
        parameters=_obj({
            "kind": {"type": "string", "enum": ["type", "key", "hotkey"]},
            "text": {"type": "string", "maxLength": 2000},
            "keys": {"type": "string", "maxLength": 64},
            "expected_hwnd": {"type": "integer", "minimum": 1},
        }, required=["kind"]),
        output_schema=_obj({
            "dispatched": {"type": "boolean"}, "kind": {"type": "string"}, "text_len": {"type": "integer"},
        }),
        when_to_use=("UIA 与 OCR 均不可用时，且前台窗口已核对无误后的键盘兜底输入",),
        risk_level="medium", risk_categories=("input",), timeout_sec=12.0,
        verify=_verify_desktop_input, recordable=True, replayable=True, parameterizable=True,
        fn=_desktop_input, precondition=_desktop_input_pre, layers=("physical_input",),
        param_hints={"text": "要输入的文字", "keys": "按键或快捷键"},
    ))
    return specs
