"""Real seven-phase Agent Loop: Observe -> Think -> Plan -> Act -> Verify -> Recover -> Complete.

Ground rules:
- Completion is decided from verified tool results + independent goal checks + world diff,
  never from a planner/model merely claiming "done".
- ``ok=True`` with ``verified=False`` on a side-effecting tool NEVER triggers blind retries
  or blind cross-layer clicks; the loop re-observes read-only probes, then stops honestly.
- Side-effecting steps pass the existing safety_gate policy (categories, once-only, permanent
  grant restrictions, manual_permission hard block) and optional UI confirmation callback.
- Replay mode executes a stored ToolPlan strictly in order with zero planner/model calls,
  stopping on the first failed or unverified step.
"""
from __future__ import annotations

from collections import deque
import ctypes
import ctypes.wintypes as wt
from dataclasses import dataclass, field
import json
import os
import time
from typing import Any, Callable

import safety_gate
from task_context import TaskContext, safe_label
from token_optimizer import ScreenChangeTracker
from tool_registry import ToolContext, ToolRegistry, ToolSpec

PHASES = ("observe", "think", "plan", "act", "verify", "recover", "complete")

_STEP_ARG_KEYS = ("arguments", "args")
# These local operations are synchronous and their verifiers already read
# the actual result. There is no external UI to settle or inspect.
_TABLE_TOOLS = frozenset({'data_from_csv', 'data_filter', 'data_sort', 'data_aggregate', 'data_to_csv'})


@dataclass
class LoopConfig:
    max_steps: int = 24
    max_model_calls: int = 12
    max_replans: int = 5
    max_arg_repairs: int = 2
    timeout_sec: float = 600.0
    settle_ms: int = 120
    verify_recheck_ms: int = 350
    max_verify_rechecks: int = 2
    max_tool_results_in_ctx: int = 8

    @classmethod
    def from_cfg(cls, cfg: dict[str, Any] | None) -> "LoopConfig":
        raw = ((cfg or {}).get("agent_core") or {}) if isinstance(cfg, dict) else {}
        base = cls()
        for name in ("max_steps", "max_model_calls", "max_replans", "max_arg_repairs"):
            try:
                v = int(raw.get(name, getattr(base, name)))
                setattr(base, name, max(1, min(200, v)))
            except Exception:
                pass
        try:
            base.timeout_sec = max(5.0, min(3600.0, float(raw.get("task_timeout_sec", base.timeout_sec))))
        except Exception:
            pass
        return base


# --------------------------------------------------------------------------- Environment observation

_user32 = ctypes.windll.user32 if os.name == "nt" else None


def _window_title(hwnd: int) -> str:
    if not _user32 or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(512)
    try:
        _user32.GetWindowTextW(wt.HWND(hwnd), buf, 512)
    except Exception:
        return ""
    return buf.value.strip()


def _window_class(hwnd: int) -> str:
    if not _user32 or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    try:
        _user32.GetClassNameW(wt.HWND(hwnd), buf, 256)
    except Exception:
        return ""
    return buf.value


def _window_pid(hwnd: int) -> int:
    if not _user32 or not hwnd:
        return 0
    pid = wt.DWORD(0)
    try:
        _user32.GetWindowThreadProcessId(wt.HWND(hwnd), ctypes.byref(pid))
    except Exception:
        return 0
    return int(pid.value)


def _is_own_window(hwnd: int, pid: int) -> bool:
    cls = _window_class(hwnd)
    if cls in ("DictaScript.Main",):
        return True
    if pid and pid == os.getpid():
        # Same Python process (Tk test windows in tests are intentionally visible to tests via title filter? No:
        # our own overlays share the engine PID; skip overlay/caption classes only, not arbitrary test Tk windows).
        if cls in ("TkTopLevel",) or cls.startswith("DictaScript"):
            return cls.startswith("DictaScript")
    return False


class EnvironmentObserver:
    """Fast native observation without screenshots by default; screen diff on demand only."""

    def __init__(self, probes: dict[str, Callable[[], Any]] | None = None, *, screen_enabled: bool = False):
        self._probes: dict[str, Callable[[], Any]] = dict(probes or {})
        self.screen_enabled = bool(screen_enabled)
        self._tracker = ScreenChangeTracker(grid=16)
        self._last_snap = None
        self._probe_prev: dict[str, str] = {}

    def register_probe(self, name: str, fn: Callable[[], Any]) -> None:
        self._probes[str(name)] = fn

    def unregister_probe(self, name: str) -> None:
        self._probes.pop(str(name), None)

    def observe(self, reason: str = "", *, include_screen: bool | None = None) -> dict[str, Any]:
        ts = time.time()
        fg = 0
        try:
            fg = int(_user32.GetForegroundWindow()) if _user32 else 0
        except Exception:
            fg = 0
        foreground = {"hwnd": fg, "title": safe_label(_window_title(fg), 100), "pid": _window_pid(fg)}

        wins: list[dict[str, Any]] = []
        if _user32 and os.name == "nt":
            WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)

            def _cb(hwnd, lparam):
                try:
                    if not _user32.IsWindowVisible(hwnd):
                        return True
                    title = _window_title(int(hwnd))
                    if not title:
                        return True
                    cls = _window_class(int(hwnd))
                    if cls == "DictaScript.Main" or title.startswith("DictaScript"):
                        return True
                    pid = _window_pid(int(hwnd))
                    owner = int(_user32.GetWindow(wt.HWND(int(hwnd)), 4) or 0)  # GW_OWNER
                    wins.append({
                        "hwnd": int(hwnd), "pid": pid, "title": safe_label(title, 100),
                        "cls": cls[:60], "owned": bool(owner),
                        "dialog_like": cls == "#32770" or bool(owner and len(wins) < 90),
                    })
                except Exception:
                    return True
                return len(wins) < 150

            try:
                _user32.EnumWindows(WNDENUMPROC(_cb), 0)
            except Exception:
                pass

        probe_data: dict[str, Any] = {}
        for name, fn in list(self._probes.items()):
            try:
                val = fn()
                probe_data[name] = val
            except Exception as exc:
                probe_data[name] = {"error": type(exc).__name__}

        want_screen = self.screen_enabled if include_screen is None else bool(include_screen)
        screen_meta: dict[str, Any] = {"enabled": False}
        snap = None
        if want_screen:
            try:
                from PIL import ImageGrab
                img = ImageGrab.grab()
                snap = self._tracker.capture(image=img)
                screen_meta = {"enabled": True, "width": snap.width, "height": snap.height}
            except Exception as exc:
                screen_meta = {"enabled": True, "error": type(exc).__name__}

        return {"ts": ts, "reason": reason, "foreground": foreground, "windows": wins,
                "window_count": len(wins), "probes": probe_data, "screen": screen_meta,
                "_snap": snap}

    def diff(self, before: dict[str, Any] | None, after: dict[str, Any] | None) -> dict[str, Any]:
        if not before or not after:
            return {}
        bmap = {w["hwnd"]: w for w in before.get("windows", [])}
        amap = {w["hwnd"]: w for w in after.get("windows", [])}
        new_wins = [w for hwnd, w in amap.items() if hwnd not in bmap]
        closed = [w for hwnd, w in bmap.items() if hwnd not in amap]
        new_dialogs = [w["title"] for w in new_wins if w.get("dialog_like")]
        fb, fa = before.get("foreground", {}), after.get("foreground", {})
        out = {
            "foreground_changed": fb.get("hwnd") != fa.get("hwnd"),
            "foreground_from": fb.get("title", ""),
            "foreground_to": fa.get("title", ""),
            "new_windows": [{"hwnd": w["hwnd"], "title": w["title"]} for w in new_wins[:8]],
            "new_dialogs": [safe_label(t, 80) for t in new_dialogs[:6]],
            "closed_windows_count": len(closed),
        }
        s0, s1 = before.get("_snap"), after.get("_snap")
        if s0 is not None and s1 is not None and s0.tiles and len(s0.tiles) == len(s1.tiles):
            try:
                diffs = [abs(a - b) for a, b in zip(s0.tiles, s1.tiles)]
                idx = [i for i, d in enumerate(diffs) if d >= 14.0]
                ratio = round(len(idx) / max(1, len(diffs)), 4)
                out["screen_changed"] = bool(idx)
                out["screen_change_ratio"] = ratio
                if idx:
                    xs = [i % s1.grid_w for i in idx]
                    ys = [i // s1.grid_w for i in idx]
                    rx, ry, rw, rh = s1.region[0], s1.region[1], s1.width, s1.height
                    out["screen_roi"] = [
                        rx + min(xs) * rw // s1.grid_w,
                        ry + min(ys) * rh // s1.grid_h,
                        rx + (max(xs) + 1) * rw // s1.grid_w,
                        ry + (max(ys) + 1) * rh // s1.grid_h,
                    ]
            except Exception:
                pass

        probe_diffs = {}
        for k, v in (after.get("probes") or {}).items():
            b = (before.get("probes") or {}).get(k)
            try:
                if json.dumps(v, sort_keys=True, ensure_ascii=False, default=str) != json.dumps(b, sort_keys=True, ensure_ascii=False, default=str):
                    # Summarize change type (URL changed, etc.) without dumping huge payloads
                    if isinstance(v, dict) and isinstance(b, dict):
                        keys = [kk for kk in set(v) | set(b) if v.get(kk) != b.get(kk)][:6]
                        probe_diffs[k] = {"changed_keys": keys, "after_brief": {kk: safe_label(str(v.get(kk)), 60) for kk in keys[:3]}}
                    else:
                        probe_diffs[k] = {"changed": True}
            except Exception:
                pass
        out["probe_changes"] = probe_diffs
        return out


# --------------------------------------------------------------------------- Safety gate adapter

def _step_args(step: dict[str, Any]) -> dict[str, Any]:
    for k in _STEP_ARG_KEYS:
        v = step.get(k)
        if isinstance(v, dict):
            return v
    return {}


def _redact_text_args(tool: str, args: dict[str, Any], label: str) -> str:
    lab = str(label or "")
    if safety_gate.permission_control(lab) or safety_gate._control_risks(lab).count("credential") or any(w in lab.lower() for w in ("password", "密码", "口令")):
        return "•••（敏感内容已隐藏）"
    return safe_label(str(args.get("text") or args.get("value") or "")[:40], 40)


def human_step_description(tool: str, args: dict[str, Any], spec: ToolSpec | None) -> str:
    label = str(args.get("target_name") or args.get("name") or args.get("label") or args.get("text_label") or "")
    if tool == "uia_invoke":
        return f"点击界面控件「{safe_label(label, 40)}」" if label else "点击界面控件"
    if tool == "uia_set_text":
        return f"向控件「{safe_label(label, 30)}」输入 {_redact_text_args(tool, args, label)}"
    if tool == "browser_click":
        return f"在网页中点击「{safe_label(str(args.get('text') or args.get('selector') or label or args.get('ref') or '元素'), 40)}」"
    if tool == "browser_fill":
        target = label or args.get("selector") or args.get("ref") or "输入框"
        return f"在网页输入框「{safe_label(str(target), 30)}」填写 {_redact_text_args(tool, args, str(target))}"
    if tool == "browser_navigate" or tool == "browser_open":
        return f"打开网址 {safe_label(str(args.get('url') or ''), 80)}"
    if tool == "browser_tabs":
        return f"浏览器标签页操作（{args.get('action', '')}）"
    if tool.startswith("files_"):
        path = args.get("directory") or args.get("path") or args.get("dir") or ""
        extra = "（仅预览不改动）" if args.get("dry_run") else ""
        return f"{(spec.description[:18] if spec else tool)}：{safe_label(str(path), 60)}{extra}"
    if tool.startswith("office_"):
        path = args.get("path") or args.get("output_path") or ""
        return f"{(spec.description[:18] if spec else tool)}：{safe_label(str(path), 60)}"
    if tool == 'data_to_csv':
        return '导出 CSV 到：' + safe_label(str(args.get('path') or ''), 260)
    if tool in ("desktop_input",):
        kind = args.get("kind") or args.get("type") or "input"
        if kind == "type":
            return f"键盘输入文字 {_redact_text_args(tool, args, str(args.get('window') or ''))}"
        return f"键盘操作（{safe_label(str(args.get('keys') or args.get('key') or args.get('hotkey') or kind), 30)}）"
    desc = spec.description[:32] if spec else tool
    return safe_label(desc, 40)


class ToolSafetyGate:
    """Adapts tool specs + target labels to the existing safety_gate policy engine."""

    def __init__(self, cfg: dict[str, Any] | None = None):
        self.cfg = cfg or {}

    def _legacy_actions(self, tool: str, args: dict[str, Any]) -> list[dict[str, Any]]:
        label = str(args.get("target_name") or args.get("target_label") or args.get("label") or "")
        out: list[dict[str, Any]] = []
        if tool in ("uia_invoke", "browser_click"):
            target = label or str(args.get("target_label") or "")
            if target:
                out.append({"action": "press", "target": True, "target_label": f"Button「{target[:60]}」"})
        elif tool in ("uia_set_text", "browser_fill"):
            target = str(args.get("target_name") or args.get("selector") or "")
            if target:
                out.append({"action": "press", "target": True, "target_label": f"Edit「{target[:60]}」"})
            txt = args.get("text") if args.get("text") is not None else args.get("value")
            out.append({"action": "settext", "target": True, "text": str(txt or "")})
        elif tool == "desktop_input":
            kind = str(args.get("kind") or args.get("type") or "").lower()
            keys = args.get("keys") or args.get("key") or args.get("hotkey") or ""
            if isinstance(keys, list):
                keys = "+".join(str(k) for k in keys)
            if kind == "type" or (not keys and args.get("text")):
                out.append({"action": "type", "text": str(args.get("text") or "")})
            else:
                out.append({"action": "hotkey" if "+" in str(keys) else "key", "keys": str(keys), "key": str(keys)})
        return out

    def evaluate(self, tool: str, args: dict[str, Any], spec: ToolSpec, goal_text: str) -> dict[str, Any]:
        cats = set(spec.risk_categories or ())
        if tool == "files_organize" and args.get("dry_run") is True:
            # Pure move-plan preview touches no disk: do not nag for save_write confirmation.
            cats.discard("save_write")
        legacy = self._legacy_actions(tool, args)
        label = str(args.get("target_name") or args.get("target_label") or args.get("label") or "")
        if label and (safety_gate.permission_control(label) or "manual_permission" in safety_gate._control_risks(label)):
            return {"allow": False, "blocked": True, "block_code": "E_MANUAL_PERMISSION",
                    "reason": f"目标控件「{safe_label(label, 40)}」属于权限/管理员授权提示，必须由人工亲自处理，已拒绝自动点击。"}
        # Classify from the step's own tool categories + explicit target/control/hotkey actions, NOT the whole
        # multi-step goal text (a later "保存到 out.xlsx" in the goal must not make earlier browser clicks 'save_write').
        dec = safety_gate.assess("", legacy, self.cfg)
        cats.update(getattr(dec, "categories", []) or [])
        style = str(((self.cfg.get("safety") or {}).get("execution_style")) or "fluid")
        if style == "review" and spec.risk_level != "read" and "save_write" not in cats and spec.risk_level in ("medium", "high"):
            cats.add("save_write")

        once = bool(getattr(dec, "once", False)) or bool(cats.intersection(safety_gate.GRANT_EXCLUDED_BY_DEFAULT)) or spec.risk_level in ("high", "critical")
        effective = sorted(c for c in cats if c)
        confirmable = bool(set(effective) - {"input"}) or (style == "review" and spec.risk_level != "read")
        requires_confirm = confirmable and not safety_gate.permanent_grant_allows(self.cfg, effective)
        if label and safety_gate.permission_control(label) and tool in ("uia_invoke", "browser_click"):
            requires_confirm = True
            once = True
        once_only = once
        return {
            "allow": True, "blocked": False, "categories": effective, "once": once_only,
            "requires_confirmation": requires_confirm,
            "description": human_step_description(tool, args, spec),
        }


# --------------------------------------------------------------------------- Agent Loop

class AgentLoop:
    def __init__(self, registry: ToolRegistry, cfg: dict[str, Any] | None = None, *,
                 observer: EnvironmentObserver | None = None,
                 confirm: Callable[[dict[str, Any]], bool] | None = None,
                 external_stop: Callable[[], bool] | None = None,
                 phase_cb: Callable[[str, str], None] | None = None,
                 on_steer: Callable[[str, TaskContext], Any] | None = None,
                 data_dir: str | None = None):
        self.registry = registry
        self.cfg = cfg or {}
        self.lcfg = LoopConfig.from_cfg(self.cfg)
        self.observer = observer or EnvironmentObserver()
        self.gate = ToolSafetyGate(self.cfg)
        self.confirm = confirm
        self.external_stop = external_stop
        self.phase_cb = phase_cb
        self.on_steer = on_steer
        self.data_dir = data_dir
        # Optional observer hook: called with the real tool name just before an
        # act phase starts. Used only for UI progress; never alters execution.
        self.tool_hook: Callable[[str], None] | None = None

    # ------------------------------------------------------------------ helpers

    def _cancelled(self, context: TaskContext) -> bool:
        if context.is_cancelled():
            return True
        if self.external_stop is not None:
            try:
                return bool(self.external_stop())
            except Exception:
                return False
        return False

    def _phase(self, context: TaskContext, name: str, detail: str = "") -> None:
        context.set_phase(name, detail)
        if self.phase_cb is not None:
            try:
                self.phase_cb(name, detail)
            except Exception:
                pass

    def _sleep_interruptible(self, context: TaskContext, seconds: float) -> None:
        end = time.monotonic() + max(0.0, float(seconds))
        while time.monotonic() < end:
            context.checkpoint()
            if self._cancelled(context):
                raise InterruptedError("cancelled")
            time.sleep(min(0.05, max(0.005, end - time.monotonic())))

    def _make_tool_ctx(self, context: TaskContext, spec: ToolSpec, confirm_fn) -> ToolContext:
        return ToolContext(
            stop_check=lambda: context.is_cancelled() or (bool(self.external_stop()) if self.external_stop else False),
            pause_check=context.pause_check,
            deadline=time.monotonic() + max(1.0, float(spec.timeout_sec)) + 0.5,
            task_ctx=context,
            confirm=confirm_fn,
            cfg=self.cfg,
            data_dir=self.data_dir,
        )

    def _confirm_step(self, context: TaskContext, gate_dec: dict[str, Any], tool: str, args: dict[str, Any],
                      spec: ToolSpec, confirm_cb) -> tuple[bool, str]:
        if not gate_dec.get("requires_confirmation"):
            return True, ""
        cb = confirm_cb or self.confirm or context_confirm_fallback(context)
        if cb is None:
            return False, "E_CONFIRM_UNAVAILABLE"
        if context.is_cancelled() or (self.external_stop and self.external_stop()):
            return False, "E_CANCELLED"
        payload = {
            "say": gate_dec.get("description") or spec.description,
            "descriptions": [gate_dec.get("description") or spec.description],
            "actions": [{"action": "tool_step", "tool": tool}],
            "gate": {
                "categories": list(gate_dec.get("categories") or []),
                "once": bool(gate_dec.get("once")),
                "requires_confirmation": True,
            },
            "route": "agent_core",
            "model_route": (self.cfg.get("model") or {}).get("route") or "local",
        }
        try:
            ok = cb(payload) is True
        except Exception:
            return False, "E_CONFIRM_ERROR"
        if context.is_cancelled() or (self.external_stop and self.external_stop()):
            return False, "E_CANCELLED"
        return (True, "") if ok else (False, "E_CONFIRM_DENIED")

    @staticmethod
    def _expect_ok(env: dict[str, Any], expect: dict[str, Any] | None, spec: ToolSpec) -> tuple[bool, str]:
        """Replay/expect contract check on top of registry's independent environment verify."""
        if not expect:
            return True, ""
        if expect.get("ok") is True and not env.get("ok"):
            return False, str(env.get("error") or f"步骤未成功（{env.get('error_code', '')}）")
        if expect.get("verified", True) is True and not env.get("verified"):
            return False, str(env.get("error") or (env.get("verification") or {}).get("detail") or "环境验证未通过")
        data = env.get("data") if isinstance(env.get("data"), dict) else {}
        fields = expect.get("fields") if isinstance(expect.get("fields"), dict) else {}
        for k, want in fields.items():
            got = data.get(k)
            if got != want:
                return False, f"结果字段 {k}={safe_label(str(got), 30)} 与期望 {safe_label(str(want), 30)} 不符"
        sub = expect.get("data_contains")
        if isinstance(sub, str) and sub and sub not in json.dumps(data, ensure_ascii=False, default=str):
            return False, f"结果未包含期望内容「{safe_label(sub, 30)}」"
        return True, ""

    def _run_goal_checks(self, checks: list | None, context: TaskContext, steps_out: list[dict]) -> tuple[bool, list[dict]]:
        report: list[dict] = []
        if not checks:
            return True, report
        all_ok = True
        for i, chk in enumerate(checks):
            name = ""
            try:
                if callable(chk):
                    res = chk(context, self.observer, steps_out)
                    ok, detail = (res[0] is True, str(res[1])[:160]) if isinstance(res, (tuple, list)) else (bool(res), "")
                    name = getattr(chk, "__name__", f"check_{i + 1}")
                elif isinstance(chk, dict):
                    name = str(chk.get("name") or f"check_{i + 1}")
                    fn = chk.get("fn")
                    if callable(fn):
                        res = fn(context, self.observer, steps_out)
                        ok, detail = (res[0] is True, str(res[1])[:160]) if isinstance(res, (tuple, list)) else (bool(res), "")
                    else:
                        ok, detail = self._default_goal_check(chk, steps_out)
                        detail = detail or str(chk.get("detail") or "")[:160]
                else:
                    ok, detail = False, "非法的 goal_check 类型"
            except Exception as exc:
                ok, detail = False, f"目标检查异常：{type(exc).__name__}"
            report.append({"name": safe_label(name, 60), "ok": bool(ok), "detail": safe_label(detail, 160)})
            if not ok:
                all_ok = False
        return all_ok, report

    @staticmethod
    def _default_goal_check(chk: dict[str, Any], steps_out: list[dict]) -> tuple[bool, str]:
        kind = str(chk.get("kind") or "")
        if kind == "last_tool_verified":
            tools = chk.get("tools") or []
            for s in reversed(steps_out):
                if s.get("tool") in tools:
                    return (s.get("verified") is True, f"最近一步 {s.get('tool')} verified={s.get('verified')}")
            return False, f"未执行目标工具 {tools}"
        if kind == "file_exists":
            import os as _os
            p = str(chk.get("path") or "")
            ok = bool(p) and _os.path.isfile(p) and _os.path.getsize(p) > int(chk.get("min_bytes", 1)) - 1
            return ok, f"{p} 存在={_os.path.isfile(p) if p else False}"
        if kind == "file_absent":
            import os as _os
            p = str(chk.get("path") or "")
            return (bool(p) and not _os.path.exists(p), f"{p} 不存在")
        if kind == "min_verified_steps":
            n = sum(1 for s in steps_out if s.get("verified"))
            need = int(chk.get("count", 1))
            return n >= need, f"已核实步骤 {n}/{need}"
        return False, f"未知目标检查类型 {kind}"

    # ------------------------------------------------------------------ replay (zero model)

    def run_replay(self, steps: list[dict[str, Any]], parameters: dict[str, Any] | None = None, *,
                   context: TaskContext | None = None, confirm_cb=None, title: str = "脚本回放") -> dict[str, Any]:
        own_ctx = context or TaskContext()
        base_model_calls = own_ctx.counters["model_calls"]
        own_ctx.begin_turn(f"[回放]{title}")
        results: list[dict[str, Any]] = []
        executed = 0
        cancelled = False
        t0 = time.monotonic()
        self._phase(own_ctx, "observe", "回放开始前观察环境")

        def cancelled_finish() -> dict[str, Any]:
            return self._replay_finish(own_ctx, results, False, False, True, t0,
                                       "回放已停止。", "E_CANCELLED", base_model_calls)

        for idx, st in enumerate(steps):
            try:
                own_ctx.checkpoint()
                if self._cancelled(own_ctx):
                    raise InterruptedError("cancelled")
                tool = str(st.get("tool") or "")
                spec = self.registry.get(tool)
                if spec is None:
                    return self._replay_finish(own_ctx, results, False, False, False, t0,
                                               f"第 {idx + 1} 步工具 {tool} 不存在。", "E_UNKNOWN_TOOL", base_model_calls)
                args = resolve_params(_step_args(st), parameters or {})
                self._phase(own_ctx, "plan", f"回放第 {idx + 1}/{len(steps)} 步：{spec.description[:24]}")
                gdec = self.gate.evaluate(tool, args, spec, "")
                allowed, reason = self._confirm_step(own_ctx, gdec, tool, args, spec, confirm_cb)
                if not allowed:
                    cancelled = reason == "E_CANCELLED"
                    msg = "回放已取消。" if cancelled else ("权限/授权提示需人工处理。" if reason == "E_MANUAL_PERMISSION" else "回放步骤未获确认或无法确认，已停止。")
                    return self._replay_finish(own_ctx, results, False, False, cancelled, t0, msg, reason, base_model_calls)
                if self._cancelled(own_ctx):
                    return cancelled_finish()
                if self.tool_hook is not None:
                    try:
                        self.tool_hook(tool)
                    except Exception:
                        pass
                self._phase(own_ctx, "act", human_step_description(tool, args, spec))
                tctx = self._make_tool_ctx(own_ctx, spec, confirm_cb or self.confirm)
                args = _materialize_args(tool, args, own_ctx)
                if self._cancelled(own_ctx):
                    return cancelled_finish()
                env = self.registry.execute(tool, args, tctx)
                _update_table_slots(tool, args, env, own_ctx)
                if env.get("cache_hit"):
                    own_ctx.counters["cache_hits"] += 1
                ok_exp, exp_msg = self._expect_ok(env, st.get("expect"), spec)
                verified = bool(env.get("verified")) and ok_exp
                self._phase(own_ctx, "verify", f"{spec.name}: verified={verified}")
                srec = self._summarize_step(tool, args, env, verified, 0, "replay")
                own_ctx.record_step(srec)
                results.append({**srec, "index": idx, "error": safe_label(str(env.get("error") or exp_msg), 160)})
                if self._cancelled(own_ctx) or str(env.get("error_code") or "") == "E_CANCELLED":
                    return cancelled_finish()
                if verified:
                    executed += 1
                    if tool not in _TABLE_TOOLS and spec.risk_level != "read" and self.lcfg.settle_ms:
                        self._sleep_interruptible(own_ctx, self.lcfg.settle_ms / 1000.0)
                    if self._cancelled(own_ctx):
                        return cancelled_finish()
                    continue
                msg = exp_msg or str(env.get("error") or (env.get("verification") or {}).get("detail") or "结果未核实")[:200]
                return self._replay_finish(own_ctx, results, False, False, False, t0,
                                           f"回放第 {idx + 1} 步「{spec.description[:20]}」未通过验证，已停止后续步骤：{msg}",
                                           str(env.get("error_code") or "E_STEP_UNVERIFIED"), base_model_calls)
            except InterruptedError:
                return cancelled_finish()
            except Exception as exc:
                return self._replay_finish(own_ctx, results, False, False, False, t0,
                                           f"回放第 {idx + 1} 步异常（{type(exc).__name__}），已停止。", "E_REPLAY_STEP", base_model_calls)
        if self._cancelled(own_ctx):
            return cancelled_finish()
        # Final goal check: all steps verified
        all_verified = bool(results) and all(r["verified"] for r in results) and len(results) == len(steps)
        say = f"已按保存步骤执行 {executed}/{len(steps)} 步，全部经环境核实。" if all_verified else f"仅完成 {executed}/{len(steps)} 步并核实。"
        return self._replay_finish(own_ctx, results, all_verified, all_verified, False, t0, say, "", base_model_calls)

    def _replay_finish(self, context: TaskContext, results, ok, verified, cancelled, t0, say, code, base_mc) -> dict[str, Any]:
        # Final receipt guard: a stop that arrives before the receipt is written
        # wins over a would-be success/error; executed step records stay intact.
        if not cancelled and self._cancelled(context):
            ok = False
            verified = False
            cancelled = True
            say = "回放已停止。"
            code = "E_CANCELLED"
        model_delta = context.counters["model_calls"] - base_mc
        context.finish_turn(ok=ok, verified=verified, cancelled=cancelled, say=say)
        self._phase(context, "complete", say)
        executed = sum(1 for r in results if r.get("verified"))
        return {
            "ok": bool(ok and not cancelled), "verified": bool(verified), "goal_verified": bool(verified and not cancelled),
            "cancelled": bool(cancelled), "route": "agent_core", "mode": "replay",
            "say": say, "error": "" if (ok and not cancelled) else say, "error_code": code if not (ok and not cancelled) else "",
            "executed": executed, "attempted": len(results),
            "actions": [{"action": "tool", "tool": r["tool"]} for r in results],
            "execution": {"results": [{"ok": r["ok"], "verified": r["verified"], "tool": r["tool"]} for r in results],
                          "unverified": not verified},
            "agent": {"steps": results[-30:], "model_calls": model_delta, "model_calls_zero_confirmed": model_delta == 0,
                      "phase_log": context.phase_log[-40:]},
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # ------------------------------------------------------------------ full agent loop

    def run(self, goal: str, *, context: TaskContext, planner=None,
            initial_steps: list[dict[str, Any]] | None = None,
            goal_checks: list | None = None, dry_run: bool = False,
            confirm_cb=None, run_id: str = "", replay_mode: bool = False,
            max_steps: int | None = None, title: str = "", fixed_queue: bool = False,
            table_only: bool = False) -> dict[str, Any]:
        if replay_mode:
            return self.run_replay(initial_steps or [], context=context, confirm_cb=confirm_cb, title=title or goal)
        t0 = time.monotonic()
        deadline = t0 + self.lcfg.timeout_sec
        own_ctx = context
        own_ctx.begin_turn(goal)
        turn_model_base = own_ctx.counters["model_calls"]
        turn_cache_base = own_ctx.counters["cache_hits"]
        turn_tool_base = own_ctx.counters["tool_calls"]

        max_steps = max(1, min(200, int(max_steps or self.lcfg.max_steps)))
        queue: deque[dict[str, Any]] = deque(initial_steps or [])
        context.pending_plan = list(initial_steps or [])
        context.plan_cursor = 0

        steps_out: list[dict[str, Any]] = []
        last_results: list[dict[str, Any]] = []
        own_ctx.data_slots.pop("last_tables_series", None)
        feedback: dict[str, Any] = {}
        steer_notes: list[str] = []
        layers_seen: list[str] = []
        arg_repairs: dict[str, int] = {}
        replans = 0
        unverified_side_streak = 0
        forbidden_mut_sigs: set[str] = set()
        last_obs: dict[str, Any] | None = None
        planner_done_say = ""
        asked_question = ""
        outcome = "fail"
        error_code = ""
        say = ""
        cancel_flag = False

        # File-only work stays file-only: no unrelated window titles, desktop
        # capture, or model fallback on a malformed table. Tool and goal
        # verifiers still run, as do confirmation and cancellation checks.
        self._phase(own_ctx, "observe", "检查本地表格" if table_only else "初始环境观察")
        if not table_only:
            last_obs = self.observer.observe("initial", include_screen=False)

        def finish(ok_: bool, verified_: bool, cancelled_: bool, say_: str, code_: str = "") -> dict[str, Any]:
            own_ctx.finish_turn(ok=ok_, verified=verified_, cancelled=cancelled_, say=say_)
            self._phase(own_ctx, "complete", say_)
            model_delta = own_ctx.counters["model_calls"] - turn_model_base
            executed = sum(1 for s in steps_out if s.get("verified"))
            any_unverified = any((not s.get("verified")) for s in steps_out)
            unverified_side = [s for s in steps_out if s.get("side_effect_committed") and not s.get("verified")]
            return {
                "ok": bool(ok_ and not cancelled_),
                "verified": bool(verified_ and not cancelled_),
                "goal_verified": bool(verified_ and ok_ and not cancelled_),
                "cancelled": bool(cancelled_),
                "route": "agent_core",
                "say": say_,
                "error": "" if (ok_ and not cancelled_) else say_,
                "error_code": code_ if not (ok_ and not cancelled_) else "",
                "executed": executed,
                "attempted": own_ctx.counters["tool_calls"] - turn_tool_base,
                "actions": [{"action": "tool", "tool": s["tool"], "layer": s.get("layer")} for s in steps_out],
                "execution": {
                    "results": [{"ok": s["ok"], "verified": s["verified"], "tool": s["tool"], "layer": s.get("layer")} for s in steps_out],
                    "unverified": bool(any_unverified and not (ok_ and verified_)),
                    "unverified_side_effects": len(unverified_side),
                },
                "agent": {
                    "run_id": run_id, "steps": steps_out[-40:],
                    "layers_used": layers_seen,
                    "replans": replans,
                    "model_calls": model_delta,
                    "cache_hits": own_ctx.counters["cache_hits"] - turn_cache_base,
                    "usage": {
                        "model_calls": model_delta,
                        "prompt_tokens": own_ctx.counters["model_prompt_tokens"],
                        "completion_tokens": own_ctx.counters["model_completion_tokens"],
                        "tokens_reported": own_ctx.counters["model_tokens_reported"],
                    },
                    "phase_log": own_ctx.phase_log[-60:],
                    "pending_remaining": len(queue),
                    "steer_applied": steer_notes[-8:],
                    "question": asked_question,
                },
                "can_save_agent_plan": bool(steps_out and not cancelled_ and ok_ and verified_),
                "run_id": run_id,
                "elapsed_ms": int((time.monotonic() - t0) * 1000),
            }

        try:
            while True:
                # ---- Hard bounds: cancellation, deadline, step budget ----
                own_ctx.checkpoint()
                if self._cancelled(own_ctx):
                    cancel_flag = True
                    return finish(False, False, True, "任务已取消，未继续执行剩余步骤。", "E_CANCELLED")
                if time.monotonic() >= deadline:
                    return finish(False, False, False, f"任务超过 {int(self.lcfg.timeout_sec)} 秒预算，已安全停止（已完成并核实 {sum(1 for s in steps_out if s['verified'])} 步）。", "E_TASK_TIMEOUT")
                if sum(1 for _ in steps_out) >= max_steps:
                    # Allow one final completion check if all verified and checks pass
                    g_ok, g_rep = self._run_goal_checks(goal_checks, own_ctx, steps_out)
                    if g_ok and steps_out and not any(s.get("side_effect_committed") and not s.get("verified") for s in steps_out):
                        say = planner_done_say or f"已达到步数上限（{max_steps}），已核实完成目标（共核实 {sum(1 for s in steps_out if s['verified'])} 步）。"
                        return finish(True, True, False, say)
                    return finish(False, False, False, f"达到最大步骤上限 {max_steps} 仍未确认目标完成，已停止而不是继续盲目尝试。", "E_MAX_STEPS")

                # ---- Handle queued user steering / appends / corrections ----
                drained = own_ctx.drain_user_inputs()
                if table_only and drained:
                    # A new request may need other tools; restore observation
                    # before planning any such step, never run it unobserved.
                    table_only = False
                    last_obs = self.observer.observe('steer', include_screen=False)
                for item in drained:
                    txt = item.get("text", "")
                    steer_notes.append(safe_label(txt, 200))
                    replacement = None
                    if self.on_steer is not None:
                        try:
                            res = self.on_steer(txt, own_ctx)
                            if isinstance(res, dict) and isinstance(res.get("steps"), list):
                                replacement = res["steps"]
                            elif isinstance(res, list):
                                replacement = res
                        except Exception:
                            replacement = None
                    if replacement is not None:
                        queue = deque(replacement)
                        feedback = {"kind": "user_steer", "instruction": txt, "queue_replaced": True}
                    else:
                        if item.get("kind") == "steer":
                            # Explicit correction replaces the remaining local queue; never finish stale steps blindly.
                            queue.clear()
                        feedback = {"kind": "user_steer", "instruction": txt, "queue_replaced": False}
                    own_ctx.set_phase("think", f"收到用户追加/纠正：{safe_label(txt, 60)}")

                # ---- Observe before planning/acting ----
                include_screen = bool(steps_out and steps_out[-1].get("layer") in ("uia", "ocr", "vision", "physical_input"))
                cur_obs = {} if table_only else self.observer.observe(f"step_{len(steps_out) + 1}", include_screen=include_screen)
                prev_diff = self.observer.diff(last_obs, cur_obs) if last_obs is not None else {}
                self._phase(own_ctx, "observe", "核对表格处理状态" if table_only else "检查窗口、弹窗与目标状态")

                # ---- Think: interpret world diff + steering ----
                self._phase(own_ctx, "think", "评估上一步结果与当前环境变化")
                think_context = {
                    "world_diff": prev_diff,
                    "unexpected_dialogs": prev_diff.get("new_dialogs") or [],
                    "steer_notes": steer_notes[-4:],
                    "feedback": feedback,
                    "last_results": last_results[-4:],
                    "elapsed_ms": int((time.monotonic() - t0) * 1000),
                }
                if think_context["unexpected_dialogs"] and feedback.get("kind") != "unexpected_dialog_ack":
                    # Record for planner visibility; never auto-click an unknown popup.
                    think_context["hint"] = "检测到新出现的窗口/弹窗，优先用只读工具确认其内容，不要盲目点击。"

                # ---- Plan: local verified queue first, then planner (model allowed only within budget) ----
                self._phase(own_ctx, "plan", "决定下一步")
                decision: dict[str, Any] | None = None
                if fixed_queue and not queue:
                    self._phase(own_ctx, "verify", "固定队列（含追加/纠正替换后）已全部执行，核验结果")
                    g_ok, g_rep = self._run_goal_checks(goal_checks, own_ctx, steps_out)
                    unver_side = [s for s in steps_out if s.get("side_effect_committed") and not s.get("verified")]
                    if g_ok and not unver_side and steps_out and all(s.get("verified") for s in steps_out):
                        return finish(True, True, False, f"已完成并核实 {sum(1 for s in steps_out if s['verified'])} 个步骤（含追加/纠正要求）。")
                    return finish(False, False, False, "固定队列执行后未通过全部环境核验，已如实停止。", "E_GOAL_NOT_MET")
                if queue:
                    nxt = queue.popleft()
                    context.plan_cursor += 1
                    tool_name = str(nxt.get("tool") or "")
                    spec_q = self.registry.get(tool_name)
                    if spec_q is not None and spec_q.risk_level != "read" and self.lcfg.max_model_calls >= 0:
                        pass
                    decision = {
                        "action": "tool",
                        "tool": tool_name,
                        "arguments": dict(_step_args(nxt)),
                        "expect": nxt.get("expect"),
                        "layer_hint": nxt.get("layer_hint"),
                        "source": nxt.get("source") or "local",
                        "rationale": nxt.get("rationale") or "本地计划队列",
                    }
                else:
                    model_calls_so_far = own_ctx.counters["model_calls"] - turn_model_base
                    allow_model = not table_only and model_calls_so_far < self.lcfg.max_model_calls
                    if planner is None:
                        self._phase(own_ctx, "verify", "固定步骤队列已耗尽，核验目标")
                        g_ok, g_rep = self._run_goal_checks(goal_checks, own_ctx, steps_out)
                        unver_side = [s for s in steps_out if s.get("side_effect_committed") and not s.get("verified")]
                        last_ver = bool(steps_out and steps_out[-1].get("verified"))
                        if g_ok and not unver_side and steps_out and last_ver and (goal_checks or all(s.get("verified") for s in steps_out)):
                            return finish(True, True, False, f"已按计划完成并核实 {sum(1 for s in steps_out if s['verified'])} 个步骤。")
                        return finish(False, False, False,
                                      f"固定步骤执行完毕，但环境目标核验未通过（{len(g_rep)} 项检查，{len(unver_side)} 项副作用未核实），未按完成上报。",
                                      "E_GOAL_NOT_MET")
                    try:
                        decision = planner.plan_next(
                            goal=goal, context=own_ctx, observation=_public_obs(cur_obs),
                            last_result=(last_results[-1] if last_results else None),
                            feedback={**feedback, **think_context}, step_index=len(steps_out),
                            allow_model=allow_model,
                        )
                    except Exception as exc:
                        return finish(False, False, False, f"规划器异常（{type(exc).__name__}），已停止。", "E_PLANNER_ERROR")
                    if not isinstance(decision, dict):
                        return finish(False, False, False, "规划器未返回有效决策，已停止。", "E_PLANNER_ERROR")

                    usage = decision.get("usage") or {}
                    if decision.get("model_used"):
                        own_ctx.counters["model_calls"] += int(decision.get("model_calls") or 1)
                    if usage.get("tokens_reported"):
                        own_ctx.counters["model_tokens_reported"] = True
                        own_ctx.counters["model_prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                        own_ctx.counters["model_completion_tokens"] += int(usage.get("completion_tokens") or 0)

                    # Model claimed completion -> still must pass environment + goal checks below.
                    if decision.get("action") == "error":
                        code = str(decision.get("error_code") or "E_PLAN_FAILED")
                        if code == "E_MODEL_UNAVAILABLE" and steps_out:
                            g_ok, g_rep = self._run_goal_checks(goal_checks, own_ctx, steps_out)
                            if g_ok and not any(s.get("side_effect_committed") and not s.get("verified") for s in steps_out):
                                say = decision.get("error") or f"本地步骤已完成并核实（{sum(1 for s in steps_out if s['verified'])} 步）。"
                                return finish(True, True, False, say)
                        return finish(False, False, False, str(decision.get("error") or "当前步骤需要模型自主选择工具，但未配置可用模型；未假装执行。")[:300], code)

                action_kind = str(decision.get("action") or "tool")

                # ---- Complete branch: never trust words alone ----
                if action_kind == "complete":
                    self._phase(own_ctx, "verify", "核验用户最终目标是否真正达成")
                    g_ok, g_rep = self._run_goal_checks(goal_checks, own_ctx, steps_out)
                    unver_side = [s for s in steps_out if s.get("side_effect_committed") and not s.get("verified")]
                    if goal_checks is not None and not goal_checks:
                        g_ok = False
                    if (not steps_out and decision.get("final_text") and decision.get("allow_text_only_complete")):
                        return finish(True, True, False, str(decision.get("say") or decision.get("final_text"))[:600])
                    if unver_side and not goal_checks:
                        # Side effects happened with NO explicit goal assertions that could prove final state -> refuse.
                        return finish(False, False, False,
                                      f"有 {len(unver_side)} 个已执行的操作未能在环境中核实结果，拒绝宣称任务完成（请人工核对屏幕）。",
                                      "E_UNVERIFIED_SIDE_EFFECT")
                    if g_ok and (steps_out or decision.get("allow_empty_complete")):
                        say = str(decision.get("say") or decision.get("final_text") or "")[:500]
                        if not say:
                            say = f"目标已完成：共 {sum(1 for s in steps_out if s['verified'])} 个工具步骤通过环境验证。"
                        return finish(True, True, False, say)
                    # Planner said done, but goal checks failed -> Recover -> Replan
                    replans += 1
                    own_ctx.counters["replans"] += 1
                    if replans > self.lcfg.max_replans or (own_ctx.counters["model_calls"] - turn_model_base) >= self.lcfg.max_model_calls:
                        failed_names = [g["name"] for g in g_rep if not g["ok"]]
                        return finish(False, False, False,
                                      f"模型声称已完成，但环境目标核验未通过（{', '.join(failed_names[:4]) or '无有效工具结果'}），未按完成上报。",
                                      "E_GOAL_NOT_MET")
                    feedback = {"kind": "goal_not_met", "goal_checks": g_rep, "detail": "不要只回复完成，请继续调用工具达成未满足的目标条件。"}
                    queue.clear()
                    continue

                if action_kind == "ask_user":
                    asked_question = safe_label(str(decision.get("question") or "请补充更多信息。"), 300)
                    # Ask user honestly: do not claim goal completed, keep context open for "继续".
                    say = asked_question
                    res = finish(False, False, False, say, "E_NEED_USER_INPUT")
                    own_ctx.state = "waiting_user"
                    res["ok"] = True
                    res["needs_user"] = True
                    res["error"] = ""
                    res["error_code"] = ""
                    res["execution"]["unverified"] = False
                    return res

                if action_kind == "wait":
                    secs = max(0.05, min(10.0, float(decision.get("seconds") or 0.5)))
                    self._phase(own_ctx, "observe", f"等待环境变化 {secs:.1f}s 后重新观察")
                    self._sleep_interruptible(own_ctx, secs)
                    feedback = {"kind": "waited", "seconds": secs}
                    continue

                if action_kind != "tool":
                    return finish(False, False, False, f"规划器给出未知动作类型：{action_kind[:30]}", "E_PLAN_DECISION")

                tool = str(decision.get("tool") or "")
                if table_only and tool not in _TABLE_TOOLS:
                    return finish(False, False, False, '本地 CSV 任务不能执行其他工具。', 'E_TABLE_SCOPE')
                args = decision.get("arguments") if isinstance(decision.get("arguments"), dict) else dict(_step_args(decision))
                spec = self.registry.get(tool)
                if spec is not None and spec.risk_level != "read":
                    args = _materialize_args(tool, args, own_ctx)
                    if forbidden_mut_sigs and tool + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str) in forbidden_mut_sigs:
                        return finish(False, False, False,
                                      f"上一次「{human_step_description(tool, args, spec)}」结果未核实，循环已拦截对同一参数的重复副作用执行。请核对当前环境。",
                                      "E_UNVERIFIED_NO_RETRY")
                if spec is None:
                    if planner is None:
                        return finish(False, False, False, f"固定计划引用了未注册工具（{safe_label(tool, 40)}），已停止，未执行任何冒充步骤。", "E_UNKNOWN_TOOL")
                    feedback = {"kind": "unknown_tool", "tool": tool, "detail": f"工具 {tool} 未注册"}
                    replans += 1
                    own_ctx.counters["replans"] += 1
                    if replans > self.lcfg.max_replans:
                        return finish(False, False, False, f"连续引用了未注册工具（{safe_label(tool, 40)}），已停止。", "E_UNKNOWN_TOOL")
                    continue

                if self.tool_hook is not None:
                    try:
                        self.tool_hook(tool)
                    except Exception:
                        pass
                self._phase(own_ctx, "act", f"准备执行：{human_step_description(tool, args, spec)}")

                # ---- Dry run: never execute side effects, only schema + preconditions ----
                if dry_run and spec.risk_level != "read":
                    dry_args = dict(args)
                    if not spec.parameters.get("properties", {}).get("dry_run"):
                        return finish(False, False, False, '该工具不支持安全预演，未执行该步骤。', 'E_DRY_RUN_UNSUPPORTED')
                    dry_args["dry_run"] = True
                    tctx = self._make_tool_ctx(own_ctx, spec, None)
                    env = self.registry.execute(tool, dry_args, tctx)
                    srec = self._summarize_step(tool, args, env, env.get("ok") is True, len(steps_out), decision.get("source") or "local")
                    srec["dry_run"] = True
                    steps_out.append(srec)
                    last_results.append({"tool": tool, "ok": env.get("ok"), "dry_run": True, "error": env.get("error")})
                    if not env.get("ok"):
                        return finish(False, False, False, f"第 {len(steps_out)} 步预演检查失败：{env.get('error')}", str(env.get("error_code") or "E_DRY_RUN"))
                    continue

                # ---- Safety confirmation gate ----
                gdec = self.gate.evaluate(tool, args, spec, goal)
                if not gdec.get("allow", True):
                    return finish(False, False, False, gdec.get("reason") or "该操作被安全策略拒绝。", gdec.get("block_code") or "E_SAFETY_BLOCK")
                confirmed, reason = self._confirm_step(own_ctx, gdec, tool, args, spec, confirm_cb)
                if not confirmed:
                    if reason == "E_CANCELLED":
                        return finish(False, False, True, "操作已取消，未执行需要确认的步骤。", "E_CANCELLED")
                    if reason == "E_MANUAL_PERMISSION":
                        return finish(False, False, False, "涉及系统权限授权提示，请人工操作，助手已停止。", reason)
                    if reason == "E_CONFIRM_DENIED":
                        return finish(False, False, False, "有操作未获你确认，已停止且不会换种方式绕过确认。", "E_CONFIRM_DENIED")
                    return finish(False, False, False, "当前环境无法弹出确认框，为保护安全未执行敏感操作。", reason or "E_CONFIRM_UNAVAILABLE")

                # Final pre-act checkpoint right before touching the environment.
                own_ctx.checkpoint()
                args = _materialize_args(tool, args, own_ctx)
                before_obs = cur_obs
                pre_cfg_cats = gdec.get("categories") or []

                # ---- Act (via registry: schema -> precondition -> timeout -> verify) ----
                tctx = self._make_tool_ctx(own_ctx, spec, confirm_cb or self.confirm)
                env = self.registry.execute(tool, args, tctx, layer_hint=decision.get("layer_hint"))
                _update_table_slots(tool, args, env, own_ctx)
                if self._cancelled(own_ctx) or str(env.get("error_code") or "") == "E_CANCELLED":
                    srec = self._summarize_step(tool, args, env, False, len(steps_out), decision.get("source") or "local")
                    steps_out.append(srec)
                    return finish(False, False, True, "任务已取消，未继续执行后续步骤。", "E_CANCELLED")
                layer_used = str(env.get("layer") or spec.layers[0])
                if layer_used not in layers_seen:
                    if layers_seen:
                        own_ctx.counters["layer_switches"] += 1
                    layers_seen.append(layer_used)
                if env.get("cache_hit"):
                    own_ctx.counters["cache_hits"] += 1

                # ---- Verify: tool's environment verifier + WorldDiff + expect ----
                self._phase(own_ctx, "verify", f"核实 {tool} 的真实结果")
                if tool not in _TABLE_TOOLS and spec.risk_level != "read" and self.lcfg.settle_ms and not dry_run:
                    self._sleep_interruptible(own_ctx, self.lcfg.settle_ms / 1000.0)
                after_obs = {} if table_only else self.observer.observe(f"post_{tool}_{len(steps_out)}", include_screen=include_screen)
                wdiff = self.observer.diff(before_obs, after_obs)
                last_obs = after_obs

                exp_ok, exp_msg = self._expect_ok(env, decision.get("expect"), spec)
                verified = bool(env.get("verified")) and exp_ok
                side_committed = bool(env.get("side_effect_committed", spec.risk_level != "read" and env.get("ok")))
                if spec.risk_level == "read":
                    side_committed = False

                # Async settle recheck for ok-but-unverified or transient verify lag (read-only probes)
                rechecks = 0
                while not verified and env.get("ok") and rechecks < self.lcfg.max_verify_rechecks and not self._cancelled(own_ctx):
                    # Only re-run read-only verifier via direct probe — never re-invoke a side-effecting fn!
                    rechecks += 1
                    self._sleep_interruptible(own_ctx, self.lcfg.verify_recheck_ms / 1000.0)
                    try:
                        vctx = ToolContext(stop_check=own_ctx.is_cancelled, task_ctx=own_ctx, cfg=self.cfg, data_dir=self.data_dir)
                        vrep = spec.verify(args, env, vctx)
                        re_ver = isinstance(vrep, dict) and vrep.get("verified") is True
                    except Exception:
                        re_ver = False
                    if re_ver and exp_ok:
                        verified = True
                        env = dict(env, verified=True, recheck_verified=True)
                        break

                srec = self._summarize_step(tool, args, env, verified, len(steps_out), decision.get("source") or "local")
                srec["world_diff"] = _compact_diff(wdiff)
                srec["risk_categories"] = pre_cfg_cats
                steps_out.append(srec)
                own_ctx.record_step(srec)
                own_ctx.record_flow_journal(tool=tool, args=args, env=env, srec=srec, spec=spec)
                last_results.append({
                    "tool": tool, "ok": bool(env.get("ok")), "verified": verified,
                    "data": _safe_data_brief(env.get("data")), "layer": layer_used,
                    "error": safe_label(str(env.get("error") or exp_msg or ""), 180),
                    "error_code": str(env.get("error_code") or ("" if verified else "E_STEP_UNVERIFIED")),
                    "world_diff": _compact_diff(wdiff),
                })
                last_results = last_results[-self.lcfg.max_tool_results_in_ctx:]

                if verified:
                    unverified_side_streak = 0
                    feedback = {}
                    if decision.get("source") == "local" and queue:
                        # Keep executing ordered local queue deterministically after each verified step.
                        pass
                    continue

                # ---- Recover branch ----
                self._phase(own_ctx, "recover", f"步骤 {tool} 未成功/未核实，分析恢复路径")
                code = str(last_results[-1]["error_code"] or "E_STEP_FAILED")
                if code == "E_CANCELLED" or self._cancelled(own_ctx):
                    return finish(False, False, True, "任务已取消，未继续执行后续步骤。", "E_CANCELLED")
                if table_only:
                    return finish(False, False, False, last_results[-1]['error'] or '表格处理未核实，已停止。', code)
                if spec.risk_level != "read":
                    forbidden_mut_sigs.add(tool + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str))
                if side_committed and spec.risk_level != "read":
                    # If caller supplied concrete environment assertions (goal_checks), run them now:
                    # independent post-conditions can prove the target state was achieved without retrying the action.
                    if goal_checks:
                        g_ok_now, _g_rep_now = self._run_goal_checks(goal_checks, own_ctx, steps_out)
                        if g_ok_now:
                            return finish(True, True, False, f"目标状态已由独立环境断言核实通过（动作本身仅派发回执，未重发）。")
                    unverified_side_streak += 1
                    # Side effects may have been committed or partially applied: NEVER blind retry.
                    # Allow planner ONE replan only if goal_checks can still prove final target without re-issuing it;
                    # otherwise stop honestly.
                    if unverified_side_streak >= 2 or not replans_allowed(replans, self.lcfg.max_replans):
                        return finish(False, False, False,
                                      f"「{human_step_description(tool, args, spec)}」的结果未能在环境中核实，已停止而不会盲目重复执行。请核对当前环境。",
                                      "E_STEP_UNVERIFIED")
                    # Only safe continuation is pure read-only verification — planner must not repeat same mutation.
                    feedback = {
                        "kind": "side_effect_unverified_no_retry",
                        "tool": tool, "error": last_results[-1]["error"],
                        "rule": "该步骤可能已部分产生效果但未被证实；禁止原样重发该副作用工具，只能用只读工具进一步核实或如实结束。",
                    }
                    replans += 1
                    own_ctx.counters["replans"] += 1
                    feedback["forbid_repeat_tool"] = tool
                    continue

                # Non-committed failure recovery:
                if code in ("E_INVALID_ARGS", "E_SCHEMA_ARGS"):
                    cnt = arg_repairs.get(tool, 0) + 1
                    arg_repairs[tool] = cnt
                    if cnt > self.lcfg.max_arg_repairs and not decision.get("model_used"):
                        # Local queue bad args -> stop honestly instead of endless loop
                        return finish(False, False, False, f"工具 {tool} 参数检查未通过（已尝试修正 {cnt - 1} 次）：{last_results[-1]['error'][:120]}", "E_INVALID_ARGS")
                elif code == "E_STALE_REF":
                    # Automatic safe recovery for browser: refresh snapshot read-only to mint fresh refs.
                    if self.registry.get("browser_snapshot") is not None:
                        tctx_snap = self._make_tool_ctx(own_ctx, self.registry.get("browser_snapshot"), None)
                        snap_env = self.registry.execute("browser_snapshot", {}, tctx_snap)
                        last_results.append({"tool": "browser_snapshot", "ok": snap_env.get("ok"),
                                             "verified": snap_env.get("verified"), "data": _safe_data_brief(snap_env.get("data")),
                                             "layer": "browser_dom"})
                # Check global replan budget
                if code in ("E_STALE_REF", "E_NOT_FOUND", "E_ELEMENT_NOT_FOUND", "E_NOT_VISIBLE", "E_AMBIGUOUS",
                            "E_TIMEOUT", "E_NAV_FAILED", "E_PAGE_LOAD_ERROR", "E_VERIFY_FAILED") or env.get("safe_to_fallback"):
                    replans += 1
                    own_ctx.counters["replans"] += 1
                    if replans > self.lcfg.max_replans:
                        return finish(False, False, False,
                                      f"多次恢复尝试后仍未达成目标（最近错误：{last_results[-1]['error'][:120]}），已停止而不是盲目重试。",
                                      "E_MAX_RECOVERIES")

                # For local queue: after a failure, remaining unverified mutating local steps must NOT blindly run.
                queue = deque([s for s in queue if s.get("independent") is True])
                # Anti-loop guard on identical non-committed attempt signature.
                sig = (tool, str(env.get("args_digest") or ""))
                prev_fail_sigs = [s for s in own_ctx.current_turn.get("fail_sigs", [])]
                same_count = prev_fail_sigs.count(sig)
                own_ctx.current_turn.setdefault("fail_sigs", []).append(sig)
                if same_count >= 2 and code != "E_STALE_REF":
                    return finish(False, False, False,
                                  f"同一操作（{human_step_description(tool, args, spec)}）在相同参数下已失败 {same_count + 1} 次，已停止避免死循环。",
                                  "E_REPEAT_FAILURE")
                model_calls_so_far = own_ctx.counters["model_calls"] - turn_model_base
                allow_model_next = model_calls_so_far < self.lcfg.max_model_calls
                if planner is None and not allow_model_next:
                    return finish(False, False, False,
                                  f"步骤「{human_step_description(tool, args, spec)}」未完成（{last_results[-1]['error'][:120] or code}），已停止。",
                                  code or "E_STEP_FAILED")
                feedback = {
                    "kind": "recover",
                    "failed_tool": tool,
                    "error_code": code,
                    "error": last_results[-1]["error"],
                    "world_diff": _compact_diff(wdiff),
                    "safe_to_switch_layer": (not side_committed),
                    "allow_model": allow_model_next,
                    "rule": ("该步骤无副作用提交，可换更可靠层级（原生API/COM > DOM > UIA > OCR > 视觉 > 物理输入）重试。"
                             if not side_committed else "可能有副作用，禁止盲目重试同一动作。"),
                }

        except InterruptedError:
            return finish(False, False, True, "任务已被停止/取消，未继续执行剩余步骤。", "E_CANCELLED")
        except Exception as exc:
            return finish(False, False, False, f"Agent 循环发生受控中止（{type(exc).__name__}），未自动重试副作用操作。", "E_LOOP_INTERNAL")

    @staticmethod
    def _summarize_step(tool: str, args: dict[str, Any], env: dict[str, Any], verified: bool, idx: int, source: str) -> dict[str, Any]:
        return {
            "index": idx, "tool": tool, "args": _redacted_args_dict(args),
            "ok": bool(env.get("ok")), "verified": bool(verified),
            "layer": str(env.get("layer") or ""), "error_code": str(env.get("error_code") or ""),
            "elapsed_ms": env.get("elapsed_ms"), "cache_hit": bool(env.get("cache_hit")),
            "side_effect_committed": bool(env.get("side_effect_committed", False)),
            "source": source, "ts": round(time.time(), 3),
        }


def _materialize_args(tool: str, args: dict[str, Any], context: TaskContext) -> dict[str, Any]:
    """Make implicit last_table inputs explicit so trace export/replay is self-contained."""
    args = dict(args or {})
    if tool in ("data_filter", "data_sort", "data_aggregate", "data_to_csv"):
        has_explicit = ("input" in args) or (tool == "data_to_csv" and args.get("columns") is not None and args.get("rows") is not None)
        if not has_explicit:
            tbl = context.get_slot("last_table")
            if isinstance(tbl, dict) and isinstance(tbl.get("columns"), list) and isinstance(tbl.get("rows"), list):
                args["input"] = {"columns": tbl["columns"], "rows": tbl["rows"]}
    return args


def _update_table_slots(tool: str, args: dict[str, Any], env: dict[str, Any], context: TaskContext) -> None:
    if not (env.get("ok") and env.get("verified")):
        return
    if tool in ("uia_invoke", "uia_set_text"):
        hwnd = int(args.get("hwnd") or (env.get("data") or {}).get("hwnd") or 0)
        tname = str(args.get("target_name") or args.get("text_name") or "")
        if hwnd and tname:
            skey = f"uia:elements:{hwnd}"
            sibs = context.sibling_sets.get(skey) or []
            rect = None
            sidx = None
            meta_match = {}
            for i, it in enumerate(sibs):
                ent = it.get("entity") or {}
                if ent.get("label") == tname:
                    sidx, rect = i, ent.get("rect")
                    meta_match = dict(ent.get("meta") or {})
                    break
            context.remember_entity("element", tname, ref={"hwnd": hwnd, "name": tname},
                                    rect=rect, meta=meta_match, siblings_key=skey if sibs else None, sibling_index=sidx)
    if not isinstance(env.get("data"), dict):
        return
    data = env["data"]
    if tool == "desktop_observe" and isinstance(data.get("window"), dict) and data["window"].get("hwnd"):
        context.set_slot("last_observed_hwnd", int(data["window"]["hwnd"]))
    if tool == "browser_tabs":
        context.set_slot("last_tabs_action", data)
        if args.get("action") == "list":
            context.set_slot("browser_tabs_list", data)
    elif tool == "browser_snapshot":
        context.set_slot("last_browser_snapshot", data)
    elif tool in ("browser_open", "browser_navigate"):
        context.set_slot("last_browser_info", data)
    if tool == "files_list":
        entries = data.get("entries") or []
        cols = ["name", "ext", "size", "mtime", "is_dir", "path"]
        rows = [[e.get(c) for c in cols] for e in entries if isinstance(e, dict)]
        context.set_slot("last_table", {"columns": cols, "rows": rows, "source": data.get("directory") or args.get("directory")})
    elif tool == "browser_extract" and args.get("kind") in ("tables", "links"):
        series = context.get_slot("last_tables_series")
        if not isinstance(series, list):
            series = []
            context.set_slot("last_tables_series", series)
        if data.get("columns") and data.get("rows") is not None:
            series.append({"columns": list(data["columns"]), "rows": [list(r) for r in data["rows"]],
                           "source": data.get("url") or "", "title": data.get("title") or "",
                           "target_id": args.get("target_id") or ""})


def context_confirm_fallback(context: TaskContext):
    return context.get_slot("_confirm_cb") if hasattr(context, "get_slot") else None


def _redacted_args_dict(args: dict[str, Any]) -> dict[str, Any]:
    import copy as _copy
    out: dict[str, Any] = {}
    for k, v in list((args or {}).items())[:40]:
        if k.startswith("__"):
            continue
        kl = str(k).lower()
        if any(tok in kl for tok in ("password", "api_key", "secret", "token", "credential")):
            out[k] = "[redacted]"
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = _copy.deepcopy(v[:200] if isinstance(v, str) else v)
        elif isinstance(v, (list, dict)):
            # Avoid serializing a large table just to replace it with a
            # placeholder. Large args are summarized, never used for replay.
            if isinstance(v, dict) and isinstance(v.get("rows"), list) and len(v["rows"]) > 32:
                out[k] = f"[{len(v)}项]"
                continue
            if isinstance(v, list) and len(v) > 64:
                out[k] = f"[{len(v)}项]"
                continue
            try:
                raw = json.dumps(v, ensure_ascii=False)
                out[k] = _copy.deepcopy(v) if len(raw) <= 3000 else f"[{len(v)}项]"
            except Exception:
                out[k] = str(type(v).__name__)
    return out


def replans_allowed(current: int, maximum: int) -> bool:
    return current < maximum


def resolve_params(value: Any, params: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if set(value.keys()) == {"$param"}:
            name = str(value["$param"])
            if name not in params:
                raise ValueError(f"缺少回放参数 {name}")
            return params[name]
        return {k: resolve_params(v, params) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_params(v, params) for v in value]
    return value


def _public_obs(obs: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in obs.items() if not k.startswith("_")}
    # Trim windows list for planner prompt context
    out["windows"] = out.get("windows", [])[:30]
    return out


def _compact_diff(wdiff: dict[str, Any]) -> dict[str, Any]:
    if not wdiff:
        return {}
    return {k: v for k, v in wdiff.items() if v not in (False, None, [], {}, "")}


def _safe_data_brief(data: Any, max_items: int = 8) -> Any:
    if data is None:
        return None
    if isinstance(data, dict):
        out = {}
        for k, v in list(data.items())[:18]:
            if k in ("password", "api_key", "token", "secret"):
                out[k] = "[redacted]"
            elif isinstance(v, list):
                out[k] = [_safe_data_brief(x, 4) for x in v[:max_items]] + ([f"...共{len(v)}项"] if len(v) > max_items else [])
            elif isinstance(v, dict):
                out[k] = _safe_data_brief(v, 4)
            elif isinstance(v, str):
                out[k] = v[:240]
            else:
                out[k] = v
        return out
    if isinstance(data, list):
        return [_safe_data_brief(x, 3) for x in data[:max_items]]
    if isinstance(data, str):
        return data[:400]
    return data
