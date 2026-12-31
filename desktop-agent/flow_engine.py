"""Phase 3 structured automation flow runtime engine (`ds-flow/1.0` interpreter).

Supported node types (see flow_protocol.py):
  step | sequence | condition | loop (for_each/repeat/while, hard max_iterations cap)
  set_var | transform | subflow (cycle + depth guarded)

Execution guarantees:
- Never skips non-replayable critical steps: a flow with `blocking_issues` / `runnable=False`
  is REFUSED before touching the environment (`E_FLOW_NOT_RUNNABLE`). Remaining steps after a
  failed critical step are NOT executed (`E_CRITICAL_STEP_FAILED` / abort).
- Parameters come from `inputs_schema` (defaults merged, unknown keys rejected, types checked).
  All `${...}` bindings are resolved from LIVE runtime params/vars/upstream step outputs on each
  run — never frozen to the demonstration run's paths or handles.
- Reuses `ToolSafetyGate` (payment/credential once-only, permission dialog hard block, no blind
  side-effect retries when `side_effect_committed` is True or unverified).
- No fixed `time.sleep` synchronization: `flow_locators.wait_condition` polls real predicates.
  Backoff between explicitly allowed retries is interruptible and bounded.
- AI-assisted locator suggestions are NEVER requested unless BOTH global config
  (`flow_healing.ai_enabled`) AND flow policy (`healing_policy.ai_enabled`) are True. Default is
  completely local and 0 model calls.
- `dry_run=True` never executes any tool: it performs static schema/param validation and
  read-only locator resolution only (`verified=False`, never counted in formal success rate).
"""
from __future__ import annotations

import copy
import json
import threading
import time
from typing import Any, Callable

from agent_loop import AgentLoop, ToolSafetyGate
from task_context import TaskContext
from tool_registry import ToolContext, validate_json, SchemaError
import flow_protocol
import flow_locators

MODEL_FREE = True
_NON_RETRYABLE_CODES = frozenset({
    "E_CONFIRM_DENIED", "E_CONFIRM_UNAVAILABLE", "E_CONFIRM_ERROR", "E_MANUAL_PERMISSION",
    "E_INVALID_ARGS", "E_UNKNOWN_TOOL", "E_SAFETY_BLOCK", "E_CANCELLED", "E_SUBFLOW_CYCLE",
    "E_SUBFLOW_DEPTH", "E_LOOP_LIMIT", "E_PRECONDITION_SCHEMA", "E_FLOW_NOT_RUNNABLE",
})
_DEBUG_POINT_TYPES = frozenset({"step", "subflow", "transform", "set_var"})
_RESERVED_NAMES = frozenset({"params", "vars", "steps", "env", "result", "output"})


def _env_info() -> dict[str, Any]:
    t = time.localtime()
    return {
        "date": time.strftime("%Y-%m-%d", t),
        "datetime": time.strftime("%Y-%m-%d %H:%M:%S", t),
        "timestamp": round(time.time(), 3),
    }


def _log_sanitize(value: Any, max_str: int = 800, max_items: int = 30, _d: int = 0) -> Any:
    if _d > 5:
        return "…"
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + "…"
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:40]:
            kl = str(k).lower()
            if any(tok in kl for tok in ("password", "passwd", "secret", "token", "api_key", "credential")):
                out[str(k)] = "[敏感·已省略]"
            else:
                out[str(k)] = _log_sanitize(v, max_str, max_items, _d + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_log_sanitize(v, max_str, max_items, _d + 1) for v in list(value)[:max_items]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(type(value).__name__)


def _args_summary(args: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in list((args or {}).items())[:40]:
        kl = str(k).lower()
        if any(tok in kl for tok in ("password", "passwd", "secret", "token", "api_key", "credential")):
            out[k] = "[敏感·已省略]"
        else:
            out[k] = _log_sanitize(v, max_str=300, max_items=12)
    return out


def _eval_ref(value: Any, ctx: dict[str, Any]) -> Any:
    """Resolve `${...}` template or bare expression string (`steps.s1.path`) to a value."""
    if isinstance(value, str):
        s = value.strip()
        if s.startswith("${") and s.endswith("}"):
            return flow_protocol.resolve_value(s, ctx)
        return flow_protocol.eval_expr(s, ctx)
    return flow_protocol.resolve_value(value, ctx)


# --------------------------------------------------------------------------- Run Controller

class RunController:
    """Thread-safe run control: pause/resume, cancel/stop, breakpoints and single-step debugging."""

    def __init__(self, *, step_mode: bool = False, breakpoints: list[str] | None = None,
                 external_stop: Callable[[], bool] | None = None,
                 pause_hook: Callable[[], None] | None = None):
        self._cond = threading.Condition(threading.RLock())
        self._paused = False
        self._stop = False
        self._mode = "step" if step_mode else "run"
        self._cmd_seq = 0
        self._breakpoints: set[str] = {str(b) for b in (breakpoints or []) if b}
        self._waiting_node_id = ""
        self._waiting_node_name = ""
        self._waiting_path = ""
        self._status = "running"
        self._current_node_id = ""
        self._debug_snapshot: dict[str, Any] = {}
        self._external_stop = external_stop or (lambda: False)
        self._pause_hook = pause_hook

    # ---- user-facing controls (all non-blocking, <5ms)
    def pause(self) -> bool:
        with self._cond:
            if self._stop:
                return False
            self._paused = True
            if self._status == "running":
                self._status = "paused"
            self._cond.notify_all()
            return True

    def resume(self) -> dict[str, Any]:
        with self._cond:
            if self._stop:
                return {"ok": False, "error": "运行已停止，不能继续。"}
            self._paused = False
            self._mode = "run"
            self._cmd_seq += 1
            self._cond.notify_all()
            return {"ok": True, "mode": self._mode}

    def step_once(self) -> dict[str, Any]:
        with self._cond:
            if self._stop:
                return {"ok": False, "error": "调试运行已结束。"}
            self._paused = False
            self._mode = "step"
            self._cmd_seq += 1
            self._cond.notify_all()
            return {"ok": True, "mode": "step"}

    def run_to_breakpoint(self) -> dict[str, Any]:
        with self._cond:
            if self._stop:
                return {"ok": False, "error": "调试运行已结束。"}
            self._paused = False
            self._mode = "run"
            self._cmd_seq += 1
            self._cond.notify_all()
            return {"ok": True, "mode": "run"}

    def set_breakpoint(self, node_id: str, enabled: bool = True) -> dict[str, Any]:
        nid = str(node_id or "").strip()
        if not nid:
            return {"ok": False, "error": "缺少节点 ID。"}
        with self._cond:
            if enabled:
                self._breakpoints.add(nid)
            else:
                self._breakpoints.discard(nid)
            self._cond.notify_all()
            return {"ok": True, "breakpoints": sorted(self._breakpoints)}

    def stop(self) -> dict[str, Any]:
        with self._cond:
            self._stop = True
            self._paused = False
            self._status = "stopped"
            self._cmd_seq += 1
            self._cond.notify_all()
            return {"ok": True, "cancelled": True}

    # ---- engine-facing hooks
    def cancelled(self) -> bool:
        if self._stop:
            return True
        try:
            return bool(self._external_stop())
        except Exception:
            return False

    def wait_if_paused_for_tool(self) -> None:
        with self._cond:
            while self._paused and not self.cancelled():
                self._cond.wait(0.15)
        if self._pause_hook is not None and not self.cancelled():
            self._pause_hook()
        if self.cancelled():
            raise RuntimeError("E_CANCELLED")

    def interruptible_sleep(self, seconds: float) -> bool:
        end = time.monotonic() + max(0.0, float(seconds))
        while True:
            if self.cancelled():
                return False
            with self._cond:
                while self._paused and not self.cancelled():
                    self._cond.wait(0.15)
            if self.cancelled():
                return False
            rem = end - time.monotonic()
            if rem <= 0:
                return True
            time.sleep(min(0.05, rem))

    def debug_gate(self, node: dict[str, Any], path: str, snapshot_fn: Callable[[], dict[str, Any]]) -> bool:
        """Called before each node. Blocks while paused/debug-waiting; returns False if stopped."""
        nid = str(node.get("id") or "")
        with self._cond:
            while self._paused and not self.cancelled():
                self._status = "paused"
                self._cond.wait(0.2)
            if self.cancelled():
                self._status = "stopped"
                return False
            is_point = str(node.get("type")) in _DEBUG_POINT_TYPES
            should_wait = (self._mode == "step" and is_point) or (nid in self._breakpoints)
            if not should_wait:
                self._current_node_id = nid
                self._status = "running"
                return True

            self._waiting_node_id = nid
            self._waiting_node_name = str(node.get("name") or node.get("tool") or node.get("type") or "")
            self._waiting_path = path
            self._current_node_id = nid
            self._status = "waiting_debug"
            snap = snapshot_fn() if snapshot_fn else {}
            self._debug_snapshot = _log_sanitize(snap, max_str=600, max_items=30)
            entry_seq = self._cmd_seq
            while self._cmd_seq == entry_seq and not self.cancelled():
                self._cond.wait(0.2)
            self._waiting_node_id = ""
            self._waiting_node_name = ""
            self._waiting_path = ""
            self._debug_snapshot = {}
            self._status = "stopped" if self.cancelled() else "running"
            return not self.cancelled()

    def snapshot(self) -> dict[str, Any]:
        with self._cond:
            return {
                "status": "stopped" if self._stop else self._status,
                "mode": self._mode, "paused": bool(self._paused),
                "waiting_node_id": self._waiting_node_id,
                "waiting_node_name": self._waiting_node_name,
                "waiting_path": self._waiting_path,
                "current_node_id": self._current_node_id,
                "breakpoints": sorted(self._breakpoints),
                "debug_snapshot": copy.deepcopy(self._debug_snapshot),
            }


# --------------------------------------------------------------------------- Internal run state

class _RunState:
    def __init__(self, flow: dict[str, Any], params: dict[str, Any], task_ctx: TaskContext, flow_deadline: float):
        self.flow = flow
        self.params = params
        self.task_ctx = task_ctx
        self.flow_deadline = flow_deadline
        self.scopes: list[dict[str, Any]] = [copy.deepcopy(flow.get("variables") or {})]
        self.steps: dict[str, Any] = {}
        self.logs: list[dict[str, Any]] = []
        self.healing_events: list[dict[str, Any]] = []
        self.errors_failed_nodes: list[dict[str, Any]] = []
        self.branch_counts: dict[str, int] = {}
        self.stats = {
            "executed": 0, "verified_count": 0, "attempts": 0, "nodes_executed": 0,
            "skipped_disabled": 0, "skipped_condition": 0, "retries": 0, "loops": 0,
            "branches": 0, "heals": 0, "ai_calls": 0, "model_calls": 0,
        }
        self.flow_id = str(flow.get("flow_id") or "")

    def merged_vars(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for frame in self.scopes:
            out.update(frame)
        return out

    def ctx(self) -> dict[str, Any]:
        mv = self.merged_vars()
        return {
            "params": self.params,
            "vars": mv,
            "steps": self.steps,
            "item": mv.get("item"),
            "index": mv.get("index"),
            "env": _env_info(),
        }


# --------------------------------------------------------------------------- Flow Engine

class FlowEngine:
    """Interpreter for `ds-flow/1.0` flows over a ToolRegistry."""

    def __init__(self, registry, *, store=None, cfg: dict[str, Any] | None = None,
                 confirm: Callable[[dict[str, Any]], bool] | None = None,
                 external_stop: Callable[[], bool] | None = None,
                 ai_suggester: Callable[[dict[str, Any]], dict[str, Any]] | None = None):
        self.registry = registry
        self.store = store
        self.cfg = cfg or {}
        self.confirm = confirm
        self.external_stop = external_stop
        self.ai_suggester = ai_suggester
        self.gate = ToolSafetyGate(self.cfg)

    # ------------------------------------------------------------------ public run entry
    def run(self, flow: dict[str, Any] | str, *, params: dict[str, Any] | None = None,
            controller: RunController | None = None,
            confirm_cb: Callable[[dict[str, Any]], bool] | None = None,
            trigger: str = "manual", run_id: str | None = None,
            debug: bool = False, step_mode: bool = False, breakpoints: list[str] | None = None,
            dry_run: bool = False, record_history: bool = True,
            ai_heal_enabled: bool | None = None, flow_stack: tuple[str, ...] = (),
            deadline: float | None = None) -> dict[str, Any]:
        t0 = time.monotonic()
        if isinstance(flow, str):
            if self.store is None:
                return self._result(False, False, False, "流程存储不可用，无法按 ID 加载流程。", "E_STORE_MISSING")
            try:
                flow_doc = self.store.get(flow)
            except Exception as exc:
                return self._result(False, False, False, f"读取流程失败：{exc}", "E_FLOW_LOAD")
            if flow_doc is None:
                return self._result(False, False, False, "未找到指定的流程。", "E_FLOW_NOT_FOUND")
        else:
            flow_doc = copy.deepcopy(flow or {})

        fid = str(flow_doc.get("flow_id") or "")
        self_check_stop = (lambda: True) if (self.external_stop and self.external_stop()) else (lambda: False)
        if self.external_stop is not None and self.external_stop():
            return self._result(False, False, True, "已停止，未执行流程。", "E_CANCELLED", flow=flow_doc)

        vrep = flow_protocol.validate_flow(flow_doc, registry=self.registry)
        errors = list(vrep.get("errors") or [])
        blocking = list(vrep.get("blocking_issues") or []) or list(flow_doc.get("blocking_issues") or [])
        runnable_flag = vrep.get("runnable", False) and not errors and not blocking
        if errors and not dry_run:
            return self._record_and_wrap(flow_doc, params, run_id, trigger, debug, dry_run, record_history,
                                         False, False, False, f"流程结构校验未通过：{errors[0]}", "E_FLOW_INVALID",
                                         extra={"errors": errors}, t0=t0)

        if not dry_run and (blocking or not runnable_flag or not flow_doc.get("runnable", True)):
            issues = blocking or ["流程当前标记为不可自动回放（runnable=False）"]
            msg = "流程包含不可复用或待处理的关键步骤，已拒绝跳过它们运行剩余步骤：" + "；".join(issues[:3])
            return self._record_and_wrap(flow_doc, params, run_id, trigger, debug, dry_run, record_history,
                                         False, False, False, msg, "E_FLOW_NOT_RUNNABLE",
                                         extra={"blocking_issues": issues}, t0=t0)

        prep = flow_protocol.validate_params(flow_doc.get("inputs_schema") or {}, params or {})
        if not prep.get("ok"):
            msg = "运行参数未通过校验：" + "；".join(prep.get("errors") or [])[:240]
            return self._record_and_wrap(flow_doc, params, run_id, trigger, debug, dry_run, record_history,
                                         False, False, False, msg, "E_INVALID_PARAMS",
                                         extra={"param_errors": prep.get("errors"), "missing": prep.get("missing")}, t0=t0)
        values = prep.get("values") or {}

        if self.external_stop is not None and self.external_stop():
            return self._result(False, False, True, "已停止，未执行流程。", "E_CANCELLED", flow=flow_doc)

        if ai_heal_enabled is None:
            ai_global = bool(((self.cfg.get("flow_healing") or {}).get("ai_enabled")) is True)
        else:
            ai_global = bool(ai_heal_enabled)
        # Double opt-in: global setting AND flow's own healing policy must BOTH allow AI.
        ai_flow = bool((flow_doc.get("healing_policy") or {}).get("ai_enabled")) is True
        ai_allowed = bool(ai_global and ai_flow and callable(self.ai_suggester))
        heal_local = bool(((self.cfg.get("flow_healing") or {}).get("local_enabled")) is not False) and \
            bool((flow_doc.get("healing_policy") or {}).get("local_enabled", True))

        ctrl = controller or RunController(
            step_mode=bool(step_mode or debug and step_mode),
            breakpoints=breakpoints or [],
            external_stop=self.external_stop,
        )
        task_ctx = TaskContext(session_id="flow_" + (run_id or "")[:12])
        flow_timeout = float(flow_doc.get("timeout_sec") or 900.0)
        flow_deadline = min(float(deadline) if deadline else (time.monotonic() + min(max(flow_timeout, 1.0), 3600.0)),
                            time.monotonic() + 3600.0)

        state = _RunState(flow_doc, values, task_ctx, flow_deadline)
        state.flow_stack = tuple(flow_stack) + ((fid,) if fid else tuple())

        # Persistent run record
        actual_run_id = run_id or ("run_" + __import__("uuid").uuid4().hex[:12])
        if record_history and self.store is not None and fid:
            st_res = self.store.start_run(
                fid, run_id=actual_run_id, version=flow_doc.get("version"),
                params=values, trigger=trigger, debug=debug, dry_run=dry_run,
            )
            if st_res.get("ok"):
                actual_run_id = st_res["run"]["run_id"]
            else:
                actual_run_id = ""
        state.run_id = actual_run_id

        # Dry run: pure inspection, never executes tools.
        if dry_run:
            return self._run_dry_inspection(state, ctrl, record_history, actual_run_id, t0)

        log_sink = self._make_log_sink(state, record_history)
        outcome = self._exec_list(flow_doc.get("steps") or [], state, ctrl, confirm_cb, heal_local, ai_allowed, "steps", 0, log_sink)

        cancelled = bool(ctrl.cancelled() or outcome.get("action") == "cancel")
        ok = bool(outcome.get("action") == "continue" and not cancelled)
        outputs: dict[str, Any] = {}
        out_err = ""
        if ok:
            ctx = state.ctx()
            try:
                for item in flow_doc.get("outputs") or []:
                    if not isinstance(item, dict) or not item.get("name"):
                        continue
                    raw_from = item.get("from")
                    if isinstance(raw_from, str):
                        s_from = raw_from.strip()
                        if "${" in s_from:
                            outputs[str(item["name"])] = flow_protocol.resolve_value(s_from, ctx)
                        else:
                            try:
                                outputs[str(item["name"])] = flow_protocol.eval_expr(s_from, ctx)
                            except Exception:
                                outputs[str(item["name"])] = _eval_ref(raw_from, ctx)
                    else:
                        outputs[str(item["name"])] = copy.deepcopy(raw_from)
            except Exception as exc:
                ok = False
                out_err = f"计算流程输出参数失败：{type(exc).__name__}: {str(exc)[:120]}"
                error_code_out = "E_OUTPUT_RESOLVE"
            else:
                error_code_out = ""
                # Evaluate flow-level output_checks with `output` bound to computed outputs dict.
                for chk in flow_doc.get("output_checks") or []:
                    cctx = dict(ctx, output=outputs)
                    try:
                        passed = flow_protocol.evaluate_condition(chk, cctx)
                    except Exception as exc:
                        passed = False
                        out_err = f"结果校验表达式异常：{type(exc).__name__}"
                    if not passed:
                        ok = False
                        error_code_out = "E_OUTPUT_CHECK_FAILED"
                        out_err = out_err or f"流程输出结果校验未通过：{str(chk)[:100]}"
                        break

        error_code = "" if ok else str(outcome.get("error_code") or ("" if cancelled else out_err and error_code_out or "E_FLOW_FAILED") or "E_FLOW_FAILED")
        err_msg = "" if ok else str(out_err or outcome.get("error") or ("流程已取消。" if cancelled else "流程未通过全部核验。"))
        failed_step = outcome.get("failed_node_id") or ""
        verified = bool(ok and not cancelled and not state.errors_failed_nodes and int(state.stats["verified_count"]) >= 0)
        # Partial completion via explicit non-critical `continue` never counts as fully verified.
        partial = bool(ok and state.errors_failed_nodes)
        if partial:
            verified = False

        executed_count = int(state.stats["executed"])
        v_count = int(state.stats["verified_count"])
        say = ""
        if cancelled:
            say = f"流程「{flow_doc.get('title') or fid}」已取消，已执行 {v_count} 个经核实步骤，未继续后续步骤。"
        elif ok and verified:
            say = f"流程「{flow_doc.get('title') or fid}」完成并核实（{v_count} 个步骤通过环境验证，{len(outputs)} 个输出）。"
        elif partial:
            say = f"流程「{flow_doc.get('title') or fid}」主流程结束，但有 {len(state.errors_failed_nodes)} 个非关键节点未通过验证（结果未标记为全部核实）。"
        else:
            where = f"（失败步骤：{failed_step}）" if failed_step else ""
            say = f"流程未完成{where}：{err_msg[:180]}"

        if record_history and self.store is not None and fid and actual_run_id:
            try:
                self.store.finish_run(
                    fid, actual_run_id, ok=ok, verified=verified, cancelled=cancelled,
                    outputs=outputs, error_code=error_code if not (ok or cancelled) else "",
                    error=err_msg if not (ok or cancelled) else "",
                    executed=executed_count, verified_count=v_count,
                )
            except Exception:
                pass

        return {
            "ok": bool(ok), "verified": bool(verified), "cancelled": bool(cancelled),
            "say": say, "error": "" if ok else err_msg, "error_code": "" if ok else error_code,
            "flow_id": fid, "version": flow_doc.get("version"), "revision": flow_doc.get("revision"),
            "run_id": actual_run_id, "trigger": trigger, "dry_run": False,
            "executed": executed_count, "verified_count": v_count,
            "outputs": outputs, "partial": partial, "partial_failures": copy.deepcopy(state.errors_failed_nodes[:10]),
            "stats": copy.deepcopy(state.stats), "model_calls": int(state.stats["model_calls"]),
            "model_called": bool(state.stats["model_calls"] > 0),
            "logs": copy.deepcopy(state.logs[-2000:]), "healing_events": copy.deepcopy(state.healing_events[-200:]),
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    def _result(self, ok, verified, cancelled, say, code, *, flow=None, extra=None, t0=None) -> dict[str, Any]:
        return {
            "ok": bool(ok), "verified": bool(verified), "cancelled": bool(cancelled),
            "say": str(say), "error": "" if ok or cancelled else str(say), "error_code": "" if ok else str(code),
            "flow_id": (flow or {}).get("flow_id", ""), "version": (flow or {}).get("version"),
            "run_id": "", "executed": 0, "verified_count": 0, "outputs": {},
            "logs": [], "healing_events": [], "model_calls": 0, "model_called": False,
            "elapsed_ms": int((time.monotonic() - t0) * 1000) if t0 else 0, **(extra or {}),
        }

    def _record_and_wrap(self, flow_doc, params, run_id, trigger, debug, dry_run, record_history,
                         ok, verified, cancelled, say, code, *, extra=None, t0=None) -> dict[str, Any]:
        fid = str(flow_doc.get("flow_id") or "")
        actual_run_id = str(run_id or "")
        if record_history and self.store is not None and fid and str(fid).startswith("flow_"):
            try:
                st = self.store.start_run(fid, run_id=run_id or None, version=flow_doc.get("version"),
                                          params=params or {}, trigger=trigger, debug=debug, dry_run=dry_run)
                if st.get("ok"):
                    actual_run_id = st["run"]["run_id"]
                fin = self.store.finish_run(fid, actual_run_id, ok=False, verified=False, cancelled=cancelled,
                                            error_code=code, error=say)
            except Exception:
                pass
        out = self._result(ok, verified, cancelled, say, code, flow=flow_doc, extra=extra, t0=t0)
        out["run_id"] = actual_run_id
        out["blocking_issues"] = list(flow_doc.get("blocking_issues") or []) if code != "E_FLOW_NOT_RUNNABLE" else list((extra or {}).get("blocking_issues") or [])
        return out

    def _make_log_sink(self, state: _RunState, record_history: bool) -> Callable[[dict[str, Any]], None]:
        seq_box = [len(state.logs)]

        def _push(entry: dict[str, Any]) -> None:
            seq_box[0] += 1
            rec = {"seq": seq_box[0], "run_id": getattr(state, "run_id", ""), "ts": round(time.time(), 3), **entry}
            state.logs.append(rec)
            if len(state.logs) > 6000:
                state.logs = state.logs[-5000:]
            if record_history and self.store is not None and state.flow_id and getattr(state, "run_id", ""):
                try:
                    self.store.append_run_log(state.flow_id, state.run_id, rec)
                except Exception:
                    pass
        return _push

    # ------------------------------------------------------------------ Dry-run inspection (never executes tools)
    def _run_dry_inspection(self, state: _RunState, ctrl: RunController, record_history: bool,
                            run_id: str, t0: float) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        for node, path, _pl, _idx in flow_protocol.iter_nodes(state.flow):
            if node.get("enabled") is False:
                continue
            ntype = node.get("type")
            item = {"node_id": node.get("id"), "path": path, "type": ntype, "ok": True, "detail": ""}
            if ntype == "step":
                tool = str(node.get("tool") or "")
                spec = self.registry.get(tool)
                if spec is None:
                    item["ok"] = False
                    item["detail"] = f"工具未注册：{tool}"
                else:
                    item["tool"] = tool
                    item["risk_level"] = spec.risk_level
                    item["side_effect"] = spec.risk_level != "read"
                    # Static arg key check on literal keys.
                    allowed = set((spec.parameters.get("properties") or {}).keys())
                    unknown = sorted(k for k in (node.get("args") or {}) if k not in allowed and not str(k).startswith("_"))
                    if unknown:
                        item["ok"] = False
                        item["detail"] = f"存在未声明参数：{', '.join(unknown[:5])}"
                    elif spec.risk_level == "read" and tool.startswith("browser_"):
                        item["detail"] = "只读浏览器步骤：运行时将真实执行并验证"
                    else:
                        item["detail"] = "预演仅做 Schema 与定位静态检查，未执行该步骤（不触碰环境）"
            checks.append(item)
        bad = [c for c in checks if not c.get("ok")]
        ok = not bad
        say = f"预演检查完成：{len(checks)} 个节点中 {len(checks) - len(bad)} 个通过静态检查，未执行任何工具或副作用。"
        if bad:
            say = f"预演发现 {len(bad)} 个静态问题（未执行任何副作用）：" + bad[0]["detail"]
        if record_history and self.store is not None and state.flow_id and run_id:
            try:
                self.store.finish_run(state.flow_id, run_id, ok=ok, verified=False, status="done" if ok else "error",
                                      outputs={"dry_run_checks": checks},
                                      error_code="" if ok else "E_DRY_RUN_ISSUES", error="" if ok else say)
            except Exception:
                pass
        return {
            "ok": bool(ok), "verified": False, "cancelled": False, "dry_run": True,
            "say": say, "error": "" if ok else say, "error_code": "" if ok else "E_DRY_RUN_ISSUES",
            "flow_id": state.flow_id, "version": state.flow.get("version"), "run_id": run_id,
            "executed": 0, "verified_count": 0, "outputs": {"dry_run_checks": checks},
            "logs": [], "healing_events": [], "model_calls": 0, "model_called": False,
            "elapsed_ms": int((time.monotonic() - t0) * 1000),
        }

    # ------------------------------------------------------------------ AST list & node dispatch
    def _exec_list(self, nodes: list[dict[str, Any]], state: _RunState, ctrl: RunController,
                   confirm_cb, heal_local: bool, ai_allowed: bool, path_prefix: str, depth: int,
                   log_sink) -> dict[str, Any]:
        if depth > flow_protocol.MAX_DEPTH:
            return {"action": "abort", "ok": False, "error_code": "E_FLOW_DEPTH", "error": "流程嵌套深度超出上限"}
        i = 0
        while i < len(nodes):
            if ctrl.cancelled() or (self.external_stop is not None and self.external_stop()):
                return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED", "error": "已取消"}
            if time.monotonic() > state.flow_deadline:
                return {"action": "abort", "ok": False, "error_code": "E_FLOW_TIMEOUT", "error": "流程超出总时间预算，已停止后续步骤"}
            node = nodes[i]
            if not isinstance(node, dict):
                i += 1
                continue
            path = f"{path_prefix}[{i}]"
            res = self._exec_node(node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink)
            action = res.get("action") or ("continue" if res.get("ok") else "abort")
            if action == "continue":
                i += 1
                continue
            if action == "branch":
                bid = str(res.get("branch_node_id") or "")
                state.stats["branches"] += 1
                # Search target in this list first, else propagate upward.
                target_idx = None
                for j, cand in enumerate(nodes):
                    if isinstance(cand, dict) and cand.get("id") == bid:
                        target_idx = j
                        break
                key = f"{path_prefix}::{bid}"
                state.branch_counts[key] = state.branch_counts.get(key, 0) + 1
                if state.branch_counts[key] > 50:
                    return {"action": "abort", "ok": False, "error_code": "E_BRANCH_LOOP",
                            "error": f"异常处理分支跳转次数超过安全上限（{bid}），已停止防死循环"}
                if target_idx is not None:
                    i = target_idx
                    continue
                return res  # propagate branch to enclosing sequence
            return res
        return {"action": "continue", "ok": True}

    def _exec_node(self, node: dict[str, Any], state: _RunState, ctrl: RunController,
                   confirm_cb, heal_local: bool, ai_allowed: bool, path: str, depth: int,
                   log_sink) -> dict[str, Any]:
        ntype = str(node.get("type") or "")
        nid = str(node.get("id") or "")
        nname = str(node.get("name") or node.get("tool") or ntype)

        if node.get("enabled") is False:
            state.stats["skipped_disabled"] += 1
            log_sink({
                "node_id": nid, "node_type": ntype, "node_name": nname, "path": path, "status": "skipped_disabled",
                "verified": False, "error_code": "", "detail": "用户显式禁用的节点（已在流程编辑器中标记）", "attempt": 0,
            })
            return {"action": "continue", "ok": True}

        def _snap():
            return {
                "node_id": nid, "node_name": nname, "node_type": ntype, "path": path,
                "tool": node.get("tool"), "vars": state.merged_vars(), "params": state.params,
                "steps_done": state.stats["verified_count"],
            }

        if not ctrl.debug_gate(node, path, _snap):
            return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED", "error": "已停止调试运行"}
        state.stats["nodes_executed"] += 1

        if ntype == "step":
            return self._exec_step(node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, log_sink)
        if ntype == "sequence":
            t_start = time.monotonic()
            res = self._exec_list(list(node.get("children") or []), state, ctrl, confirm_cb, heal_local, ai_allowed, f"{path}.children", depth + 1, log_sink)
            if res.get("action") == "continue":
                self._record_simple_step(state, nid, True, True, {"children_count": len(node.get("children") or [])})
            log_sink(self._ctrl_log(node, path, res, t_start))
            return self._apply_node_error(res, node, state, ctrl, heal_local, log_sink, path) if res.get("action") not in ("cancel", "continue") else res
        if ntype == "condition":
            return self._exec_condition(node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink)
        if ntype == "loop":
            return self._exec_loop(node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink)
        if ntype == "set_var":
            return self._exec_set_var(node, state, log_sink, path)
        if ntype == "transform":
            return self._exec_transform(node, state, log_sink, path)
        if ntype == "subflow":
            return self._exec_subflow(node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink)
        return {"action": "abort", "ok": False, "error_code": "E_NODE_TYPE", "error": f"未知节点类型：{ntype[:30]}", "failed_node_id": nid}

    def _ctrl_log(self, node: dict[str, Any], path: str, res: dict[str, Any], t_start: float, extra=None) -> dict[str, Any]:
        ok = res.get("action") == "continue" and res.get("ok", True)
        st = "ok" if ok else ("cancelled" if res.get("action") == "cancel" else "skipped" if res.get("action") == "branch" else "failed")
        return {
            "node_id": node.get("id"), "node_type": node.get("type"), "node_name": node.get("name") or node.get("type"),
            "path": path, "status": st, "verified": bool(ok), "attempt": 1,
            "duration_ms": round((time.monotonic() - t_start) * 1000, 1),
            "error_code": "" if ok else str(res.get("error_code") or ""), "error": "" if ok else str(res.get("error") or "")[:200],
            **(extra or {}),
        }

    def _record_simple_step(self, state: _RunState, nid: str, ok: bool, verified: bool, data: dict[str, Any]) -> None:
        rec = {"ok": bool(ok), "verified": bool(verified), "data": data, "error_code": "" if ok else "E_STEP_FAILED"}
        if isinstance(data, dict):
            for k, v in data.items():
                if k not in rec:
                    rec[k] = v
        state.steps[nid] = rec

    # ------------------------------------------------------------------ condition
    def _exec_condition(self, node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink):
        t0 = time.monotonic()
        cond = node.get("when", node.get("condition"))
        try:
            passed = flow_protocol.evaluate_condition(cond, state.ctx())
        except Exception as exc:
            err = f"条件表达式求值失败：{type(exc).__name__} {str(exc)[:120]}"
            log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_CONDITION_EXPR", "error": err}, t0))
            return {"action": "abort", "ok": False, "error_code": "E_CONDITION_EXPR", "error": err, "failed_node_id": node.get("id")}
        branch_list = list(node.get("then") or []) if passed else list(node.get("else") or [])
        self._record_simple_step(state, str(node.get("id")), True, True, {"condition_result": bool(passed)})
        log_sink({
            "node_id": node.get("id"), "node_type": "condition", "node_name": node.get("name") or "条件判断", "path": path,
            "status": "ok", "verified": True, "attempt": 1, "condition_result": bool(passed), "branch_taken": "then" if passed else "else",
            "duration_ms": round((time.monotonic() - t0) * 1000, 1),
        })
        if not branch_list:
            return {"action": "continue", "ok": True}
        return self._exec_list(branch_list, state, ctrl, confirm_cb, heal_local, ai_allowed,
                               f"{path}.{'then' if passed else 'else'}", depth + 1, log_sink)

    # ------------------------------------------------------------------ loop
    def _exec_loop(self, node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink):
        t0 = time.monotonic()
        mode = str(node.get("mode") or "for_each")
        max_iter = int(node.get("max_iterations") or 100)
        max_iter = max(1, min(max_iter, 1000))
        item_var = str(node.get("item_var") or "item")
        index_var = str(node.get("index_var") or "index")
        body = list(node.get("body") or [])

        items: list[Any] = []
        repeat_count = 0
        if mode == "for_each":
            try:
                src = flow_protocol.resolve_value(node.get("source"), state.ctx())
            except Exception as exc:
                err = f"循环数据源解析失败：{str(exc)[:140]}"
                log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_LOOP_SOURCE", "error": err}, t0))
                return {"action": "abort", "ok": False, "error_code": "E_LOOP_SOURCE", "error": err, "failed_node_id": node.get("id")}
            if src is None or not isinstance(src, (list, tuple)):
                err = f"循环数据源不是列表（实际类型 {type(src).__name__}），拒绝盲目猜测"
                log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_LOOP_SOURCE", "error": err}, t0))
                return {"action": "abort", "ok": False, "error_code": "E_LOOP_SOURCE", "error": err, "failed_node_id": node.get("id")}
            items = list(src)
            if len(items) > max_iter:
                err = f"循环列表共 {len(items)} 项，超过流程设置的最大迭代上限 max_iterations={max_iter}；已停止而不静默丢弃剩余项"
                log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_LOOP_LIMIT", "error": err}, t0))
                return {"action": "abort", "ok": False, "error_code": "E_LOOP_LIMIT", "error": err, "failed_node_id": node.get("id")}
        elif mode == "repeat":
            try:
                cnt = int(flow_protocol.resolve_value(node.get("count", 1), state.ctx()))
            except Exception:
                cnt = -1
            if cnt < 0 or cnt > max_iter:
                err = f"repeat 循环次数 {cnt} 非法或超过上限 max_iterations={max_iter}"
                log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_LOOP_LIMIT", "error": err}, t0))
                return {"action": "abort", "ok": False, "error_code": "E_LOOP_LIMIT", "error": err, "failed_node_id": node.get("id")}
            repeat_count = cnt
            items = list(range(cnt))

        state.stats["loops"] += 1
        iterations_done = 0
        signal = {"action": "continue", "ok": True}

        if mode in ("for_each", "repeat"):
            for idx, val in enumerate(items):
                if ctrl.cancelled() or (self.external_stop is not None and self.external_stop()):
                    signal = {"action": "cancel", "ok": False, "error_code": "E_CANCELLED"}
                    break
                if time.monotonic() > state.flow_deadline:
                    signal = {"action": "abort", "ok": False, "error_code": "E_FLOW_TIMEOUT", "error": "循环过程中超出流程总超时预算"}
                    break
                frame = {item_var: val, index_var: idx}
                if item_var != "item":
                    frame.setdefault("item", val)
                if index_var != "index":
                    frame.setdefault("index", idx)
                state.scopes.append(frame)
                try:
                    sub = self._exec_list(body, state, ctrl, confirm_cb, heal_local, ai_allowed, f"{path}.body", depth + 1, log_sink)
                finally:
                    state.scopes.pop()
                if sub.get("action") != "continue":
                    signal = sub
                    break
                iterations_done += 1
        else:  # while
            for idx in range(max_iter):
                if ctrl.cancelled() or (self.external_stop is not None and self.external_stop()):
                    signal = {"action": "cancel", "ok": False, "error_code": "E_CANCELLED"}
                    break
                try:
                    keep = flow_protocol.evaluate_condition(node.get("condition"), state.ctx())
                except Exception as exc:
                    signal = {"action": "abort", "ok": False, "error_code": "E_CONDITION_EXPR", "error": f"while 条件异常：{type(exc).__name__}"}
                    break
                if not keep:
                    break
                if idx >= max_iter:
                    break
                frame = {item_var: idx, index_var: idx}
                state.scopes.append(frame)
                try:
                    sub = self._exec_list(body, state, ctrl, confirm_cb, heal_local, ai_allowed, f"{path}.body", depth + 1, log_sink)
                finally:
                    state.scopes.pop()
                iterations_done += 1
                if sub.get("action") != "continue":
                    signal = sub
                    break
            else:
                # Exhausted max_iterations without breaking out -> check if condition still true!
                pass
            if signal.get("action") == "continue" and iterations_done >= max_iter and mode == "while":
                try:
                    if flow_protocol.evaluate_condition(node.get("condition"), state.ctx()):
                        signal = {"action": "abort", "ok": False, "error_code": "E_LOOP_LIMIT",
                                  "error": f"while 循环达到最大迭代上限 {max_iter} 次但条件仍为真，已停止而不无限循环"}
                except Exception:
                    pass

        self._record_simple_step(state, str(node.get("id")), signal.get("action") == "continue",
                                 signal.get("action") == "continue", {"iterations": iterations_done, "mode": mode})
        ok_sig = signal.get("action") == "continue"
        log_sink({
            "node_id": node.get("id"), "node_type": "loop", "node_name": node.get("name") or "循环", "path": path,
            "status": "ok" if ok_sig else "failed", "verified": bool(ok_sig), "iterations": iterations_done,
            "mode": mode, "attempt": 1, "duration_ms": round((time.monotonic() - t0) * 1000, 1),
            "error_code": "" if ok_sig else str(signal.get("error_code") or ""), "error": "" if ok_sig else str(signal.get("error") or "")[:200],
        })
        return signal

    # ------------------------------------------------------------------ set_var & transform
    def _exec_set_var(self, node, state, log_sink, path):
        t0 = time.monotonic()
        vname = str(node.get("var") or "")
        try:
            val = flow_protocol.resolve_value(node.get("value"), state.ctx())
        except Exception as exc:
            err = f"变量赋值表达式失败：{type(exc).__name__}"
            log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_VAR_EXPR", "error": err}, t0))
            return {"action": "abort", "ok": False, "error_code": "E_VAR_EXPR", "error": err, "failed_node_id": node.get("id")}
        if node.get("scope") == "flow":
            state.scopes[0][vname] = val
        else:
            state.scopes[-1][vname] = val
        self._record_simple_step(state, str(node.get("id")), True, True, {"var": vname, "value": val, "assigned": val})
        log_sink({
            "node_id": node.get("id"), "node_type": "set_var", "node_name": node.get("name") or f"变量 {vname}", "path": path,
            "status": "ok", "verified": True, "attempt": 1, "var": vname, "value_preview": _log_sanitize(val, 200, 10),
            "duration_ms": round((time.monotonic() - t0) * 1000, 1),
        })
        return {"action": "continue", "ok": True}

    def _exec_transform(self, node, state, log_sink, path):
        t0 = time.monotonic()
        op = str(node.get("op") or "")
        try:
            inp = flow_protocol.resolve_value(node.get("input"), state.ctx())
            targs = flow_protocol.resolve_value(node.get("args") or {}, state.ctx())
            out = flow_protocol.transform_data(op, inp, targs, state.ctx())
        except Exception as exc:
            err = f"数据转换 {op} 失败：{type(exc).__name__} {str(exc)[:140]}"
            self._record_simple_step(state, str(node.get("id")), False, False, {})
            log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_TRANSFORM", "error": err}, t0))
            res = {"action": "abort", "ok": False, "error_code": "E_TRANSFORM", "error": err, "failed_node_id": node.get("id"), "side_effect_committed": False}
            return self._handle_transform_error(node, state, log_sink, path, res, t0)
        save_as = str(node.get("save_as") or "")
        if save_as:
            state.scopes[-1][save_as] = out
        rec = {"value": out, "result": out}
        if isinstance(out, dict):
            rec.update(out)
        self._record_simple_step(state, str(node.get("id")), True, True, rec)
        state.steps[str(node.get("id"))]["value"] = out
        log_sink({
            "node_id": node.get("id"), "node_type": "transform", "node_name": node.get("name") or f"数据转换({op})", "path": path,
            "status": "ok", "verified": True, "attempt": 1, "op": op, "save_as": save_as,
            "output_preview": _log_sanitize(out, 240, 8), "duration_ms": round((time.monotonic() - t0) * 1000, 1),
        })
        return {"action": "continue", "ok": True}

    def _handle_transform_error(self, node, state, log_sink, path, res, t0):
        oa = node.get("on_error") or {}
        if oa.get("action") == "branch" and oa.get("branch_node_id"):
            return {"action": "branch", "branch_node_id": oa["branch_node_id"], "ok": False}
        state.errors_failed_nodes.append({"node_id": node.get("id"), "error_code": res.get("error_code"), "error": res.get("error")})
        if oa.get("action") == "continue" and not node.get("critical", False):
            return {"action": "continue", "ok": False}
        return res

    # ------------------------------------------------------------------ subflow
    def _exec_subflow(self, node, state, ctrl, confirm_cb, heal_local, ai_allowed, path, depth, log_sink):
        t0 = time.monotonic()
        fid = str(node.get("flow_id") or "")
        if self.store is None:
            return {"action": "abort", "ok": False, "error_code": "E_STORE_MISSING", "error": "子流程调用需要流程存储", "failed_node_id": node.get("id")}
        flow_stack = getattr(state, "flow_stack", ())
        if fid in flow_stack:
            err = f"检测到子流程循环调用（{fid} 已在调用链 {list(flow_stack)} 中），已拒绝执行"
            log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_SUBFLOW_CYCLE", "error": err}, t0))
            return {"action": "abort", "ok": False, "error_code": "E_SUBFLOW_CYCLE", "error": err, "failed_node_id": node.get("id"), "non_retryable": True}
        if len(flow_stack) >= flow_protocol.MAX_SUBFLOW_DEPTH:
            err = f"子流程嵌套层数超过上限 {flow_protocol.MAX_SUBFLOW_DEPTH}，已停止"
            return {"action": "abort", "ok": False, "error_code": "E_SUBFLOW_DEPTH", "error": err, "failed_node_id": node.get("id"), "non_retryable": True}
        try:
            sub_flow = self.store.get(fid, version=node.get("version"))
        except Exception as exc:
            sub_flow = None
        if sub_flow is None:
            err = f"子流程不存在或已删除：{fid}"
            log_sink(self._ctrl_log(node, path, {"action": "abort", "error_code": "E_SUBFLOW_NOT_FOUND", "error": err}, t0))
            return {"action": "abort", "ok": False, "error_code": "E_SUBFLOW_NOT_FOUND", "error": err, "failed_node_id": node.get("id"), "non_retryable": True}
        try:
            sub_params = {str(k): flow_protocol.resolve_value(v, state.ctx()) for k, v in (node.get("params") or {}).items()}
        except Exception as exc:
            err = f"子流程参数解析失败：{type(exc).__name__}"
            return {"action": "abort", "ok": False, "error_code": "E_INVALID_PARAMS", "error": err, "failed_node_id": node.get("id")}

        sub_node_timeout = float(node.get("timeout_sec") or 900.0)
        sub_deadline = min(state.flow_deadline, time.monotonic() + max(0.5, min(sub_node_timeout, 900.0)))
        # Run subflow via public entry (validates runnable/params & records its own run history).
        sub_res = self.run(
            sub_flow, params=sub_params, controller=ctrl, confirm_cb=confirm_cb,
            trigger="subflow", debug=False, dry_run=False, record_history=True,
            ai_heal_enabled=ai_allowed and heal_local, flow_stack=flow_stack, deadline=sub_deadline,
        )
        outs = sub_res.get("outputs") if isinstance(sub_res.get("outputs"), dict) else {}
        rec = {"ok": sub_res.get("ok"), "verified": sub_res.get("verified"), "data": outs, "outputs": outs, "run_id": sub_res.get("run_id")}
        for k, v in outs.items():
            if k not in rec:
                rec[k] = v
        state.steps[str(node.get("id"))] = rec
        save_to = str(node.get("save_outputs_to") or "")
        if save_to:
            state.scopes[-1][save_to] = outs

        ok_sub = bool(sub_res.get("ok") and sub_res.get("verified"))
        log_sink({
            "node_id": node.get("id"), "node_type": "subflow", "node_name": node.get("name") or sub_flow.get("title") or fid, "path": path,
            "status": "ok" if ok_sub else "failed", "verified": ok_sub, "attempt": 1,
            "subflow_id": fid, "subflow_version": sub_flow.get("version"), "subflow_run_id": sub_res.get("run_id"),
            "output_keys": sorted(outs.keys())[:20], "duration_ms": round((time.monotonic() - t0) * 1000, 1),
            "error_code": "" if ok_sub else str(sub_res.get("error_code") or "E_SUBFLOW_FAILED"),
            "error": "" if ok_sub else str(sub_res.get("error") or sub_res.get("say") or "")[:200],
        })
        if ok_sub:
            return {"action": "continue", "ok": True}
        if sub_res.get("cancelled") or ctrl.cancelled():
            return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED"}
        # A subflow may have committed side effects before failing -> NEVER auto-retry whole subflow blindly.
        oa = node.get("on_error") or {}
        if oa.get("action") == "branch" and oa.get("branch_node_id"):
            return {"action": "branch", "branch_node_id": oa["branch_node_id"], "ok": False}
        if oa.get("action") == "continue" and not node.get("critical", True) and node.get("critical") is False:
            state.errors_failed_nodes.append({"node_id": node.get("id"), "error_code": sub_res.get("error_code") or "E_SUBFLOW_FAILED"})
            return {"action": "continue", "ok": False}
        return {
            "action": "abort", "ok": False, "error_code": str(sub_res.get("error_code") or "E_SUBFLOW_FAILED"),
            "error": str(sub_res.get("say") or sub_res.get("error") or "子流程执行失败")[:200],
            "failed_node_id": node.get("id"),
        }

    # ------------------------------------------------------------------ generic error policy for non-step nodes
    def _apply_node_error(self, res: dict[str, Any], node: dict[str, Any], state: _RunState, ctrl: RunController,
                          heal_local: bool, log_sink, path: str) -> dict[str, Any]:
        if res.get("action") in ("cancel", "continue", "branch"):
            return res
        if res.get("error_code") in ("E_SUBFLOW_CYCLE", "E_SUBFLOW_DEPTH", "E_FLOW_TIMEOUT"):
            return res
        oa = node.get("on_error") or {}
        if oa.get("action") == "branch" and oa.get("branch_node_id"):
            return {"action": "branch", "branch_node_id": oa["branch_node_id"], "ok": False}
        if oa.get("action") == "continue" and not node.get("critical", False):
            state.errors_failed_nodes.append({"node_id": node.get("id"), "error_code": res.get("error_code"), "error": str(res.get("error") or "")[:200]})
            return {"action": "continue", "ok": False}
        if not res.get("failed_node_id"):
            res["failed_node_id"] = node.get("id")
        return res

    # ------------------------------------------------------------------ STEP node (tool execution)
    def _exec_step(self, node: dict[str, Any], state: _RunState, ctrl: RunController,
                   confirm_cb, heal_local: bool, ai_allowed: bool, path: str, log_sink) -> dict[str, Any]:
        t_node0 = time.monotonic()
        tool = str(node.get("tool") or "")
        nid = str(node.get("id") or "")
        spec = self.registry.get(tool)
        critical = bool(node.get("critical", (spec.risk_level != "read" if spec else True)))
        if spec is None:
            res = {"action": "abort", "ok": False, "error_code": "E_UNKNOWN_TOOL", "error": f"未注册工具：{tool[:40]}", "failed_node_id": nid}
            log_sink(self._step_log_entry(node, path, "failed", False, 1, 0.0, {}, {}, "E_UNKNOWN_TOOL", res["error"]))
            return res

        oa = node.get("on_error") or {}
        max_attempts = int(oa.get("max_attempts") or 1) if oa.get("action") == "retry" else 1
        max_attempts = max(1, min(max_attempts, 5))
        node_timeout = max(0.1, min(float(node.get("timeout_sec") or spec.timeout_sec or 60.0), 900.0))

        last_env: dict[str, Any] = {"ok": False, "verified": False}
        last_exec_args: dict[str, Any] = {}
        verified_final = False

        for attempt in range(1, max_attempts + 1):
            if ctrl.cancelled() or (self.external_stop is not None and self.external_stop()):
                return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED", "error": "流程已取消"}
            state.stats["attempts"] += 1
            t_att = time.monotonic()
            attempt_deadline = min(state.flow_deadline, t_att + node_timeout)

            def _stop_check():
                return bool(ctrl.cancelled() or (self.external_stop is not None and self.external_stop())
                            or time.monotonic() > attempt_deadline)

            # 1) Preconditions (poll real environment up to a short budget if transiently false)
            ctx = state.ctx()
            pre_ok, pre_msg = self._run_preconditions(node.get("preconditions") or [], ctx, state, attempt_deadline, _stop_check, ctrl)
            if not pre_ok:
                env = {"ok": False, "verified": False, "error_code": "E_PRECONDITION_UNMET", "error": pre_msg, "side_effect_committed": False}
                last_env = env
                if self._should_retry(env, oa, attempt, max_attempts, spec, state, ctrl, node, tool):
                    continue
                break

            # 2) Conditional waits (no fixed sleeps)
            wait_ok, wait_err, wait_code = self._run_waits(node.get("waits") or [], state.ctx(), attempt_deadline, _stop_check)
            if not wait_ok:
                if wait_code == "E_CANCELLED" or ctrl.cancelled():
                    return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED", "error": "已取消"}
                env = {"ok": False, "verified": False, "error_code": wait_code, "error": wait_err, "side_effect_committed": False}
                last_env = env
                if self._should_retry(env, oa, attempt, max_attempts, spec, state, ctrl, node, tool):
                    continue
                break

            # 3) Resolve parameter/data-dependency templates against LIVE runtime context
            try:
                resolved_args = flow_protocol.resolve_value(node.get("args") or {}, state.ctx())
                if not isinstance(resolved_args, dict):
                    raise ValueError("args 解析结果必须是 JSON 对象")
            except Exception as exc:
                env = {"ok": False, "verified": False, "error_code": "E_PARAM_TEMPLATE", "error": f"参数模板求值失败：{type(exc).__name__} {str(exc)[:120]}", "side_effect_committed": False}
                last_env = env
                break

            # 4) Stable locator binding + local-first self-heal (read-only before action!)
            bind = flow_locators.bind_step_locator(tool, resolved_args, node, heal_local=heal_local)
            pending_heals = list(bind.get("healing_events") or [])
            already_executed = False
            if not bind.get("ok"):
                # Optional AI suggestion — ONLY when user enabled BOTH switches.
                ai_res = self._try_ai_heal(tool, node, bind, spec, resolved_args, ai_allowed, state, ctrl, confirm_cb, attempt_deadline) if ai_allowed else None
                ai_mcalls = int((ai_res or {}).get("model_calls") or 0)
                if ai_mcalls:
                    state.stats["ai_calls"] += ai_mcalls
                    state.stats["model_calls"] += ai_mcalls
                if ai_res and ai_res.get("executed"):
                    env = ai_res["env"]
                    exec_args = ai_res["args"]
                    pending_heals = ai_res.get("healing_events") or []
                    already_executed = True
                    state.stats["executed"] += 1
                else:
                    env = {"ok": False, "verified": False, "error_code": bind.get("error_code") or "E_LOCATOR_FAILED", "error": bind.get("error") or "目标定位失败", "side_effect_committed": False}
                    last_env = env
                    last_exec_args = resolved_args
                    if self._should_retry(env, oa, attempt, max_attempts, spec, state, ctrl, node, tool):
                        continue
                    break
            if not already_executed:
                exec_args = bind["args"]
                exec_args = self._filter_args_for_spec(exec_args, spec)
                # 5) Tool safety gate (risk categories of THIS tool + resolved target label)
                gdec = self.gate.evaluate(tool, exec_args, spec, str(state.flow.get("title") or nname_of(node)))
                if not gdec.get("allow", True):
                    env = {"ok": False, "verified": False, "error_code": gdec.get("block_code") or "E_SAFETY_BLOCK", "error": gdec.get("reason") or "安全策略拒绝", "side_effect_committed": False}
                    last_env = env
                    last_exec_args = exec_args
                    log_sink(self._step_log_entry(node, path, "failed", False, attempt, round((time.monotonic() - t_att) * 1000, 1), exec_args, {}, env["error_code"], env["error"]))
                    return self._finalize_step_failure(node, state, env, oa, path, log_sink, t_node0, critical=critical)
                cb = confirm_cb or self.confirm
                confirmed, creason = self._confirm_tool(state, gdec, tool, exec_args, spec, cb, ctrl)
                if not confirmed:
                    code_c = creason or "E_CONFIRM_DENIED"
                    cancelled_c = code_c == "E_CANCELLED"
                    if cancelled_c:
                        return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED", "error": "已取消"}
                    env = {"ok": False, "verified": False, "error_code": code_c, "error": "操作未获确认（未执行该步骤）", "side_effect_committed": False}
                    last_env = env
                    last_exec_args = exec_args
                    log_sink(self._step_log_entry(node, path, "failed", False, attempt, round((time.monotonic() - t_att) * 1000, 1), exec_args, {}, code_c, env["error"]))
                    return self._finalize_step_failure(node, state, env, oa, path, log_sink, t_node0, critical=critical)

                if ctrl.cancelled() or time.monotonic() > attempt_deadline:
                    return {"action": "cancel" if ctrl.cancelled() else "abort", "ok": False,
                            "error_code": "E_CANCELLED" if ctrl.cancelled() else "E_NODE_TIMEOUT", "error": "已取消或超出步骤超时"}

                tctx = ToolContext(
                    stop_check=lambda: ctrl.cancelled() or (self.external_stop is not None and self.external_stop()) or time.monotonic() > attempt_deadline,
                    pause_check=ctrl.wait_if_paused_for_tool,
                    deadline=attempt_deadline, task_ctx=state.task_ctx, confirm=cb,
                    cfg=self.cfg, data_dir=str(self.cfg.get("data_dir") or "") or None,
                )
                try:
                    state.task_ctx.checkpoint()
                except Exception:
                    return {"action": "cancel", "ok": False, "error_code": "E_CANCELLED", "error": "已取消"}

                # 6) Execute via registry (Schema -> precondition -> timeout -> independent verify)
                env = self.registry.execute(tool, exec_args, tctx)
                state.stats["executed"] += 1
            last_env = env
            last_exec_args = exec_args

            # 7) Independent post-checks beyond tool verify: expect + success_conditions
            v_ok = bool(env.get("ok") and env.get("verified"))
            v_detail = str(env.get("error") or "")
            if v_ok and node.get("expect"):
                exp_ok, exp_msg = AgentLoop._expect_ok(env, node.get("expect"), spec)
                if not exp_ok:
                    v_ok = False
                    v_detail = exp_msg
            if v_ok and node.get("success_conditions"):
                vctx = state.ctx()
                vctx["result"] = env
                vctx["output"] = env.get("data")
                for cond in node.get("success_conditions") or []:
                    try:
                        passed = flow_protocol.evaluate_condition(cond, vctx)
                    except Exception as exc:
                        passed = False
                        v_detail = f"成功条件表达式异常：{type(exc).__name__}"
                    if not passed:
                        v_ok = False
                        v_detail = v_detail or f"步骤成功条件未满足：{str(cond)[:100]}"
                        break
            if not v_ok:
                env = dict(env)
                env["verified"] = False
                env["error_code"] = str(env.get("error_code") or "E_STEP_UNVERIFIED")
                if not v_detail:
                    v_detail = str(env.get("error") or (env.get("verification") or {}).get("detail") or "环境后验未确认结果")
                env["error"] = v_detail

            duration_ms = round((time.monotonic() - t_att) * 1000, 1)
            if v_ok:
                verified_final = True
                state.stats["verified_count"] += 1
                self._record_step_output(state, nid, exec_args, env, True)
                log_sink(self._step_log_entry(node, path, "ok", True, attempt, duration_ms, exec_args, env, "", "", healed=bool(bind.get("healed") or pending_heals)))
                # Only mark healing events verified AFTER environment verification passed!
                for ev in pending_heals:
                    ev = dict(ev)
                    ev["verified_in_run"] = True
                    ev["run_id"] = getattr(state, "run_id", "")
                    state.healing_events.append(ev)
                    state.stats["heals"] += 1
                    self._persist_verified_heal(state, ev, node)
                return {"action": "continue", "ok": True}

            # Failed / unverified outcome of this attempt
            log_sink(self._step_log_entry(node, path, "timeout" if env.get("error_code") in ("E_TIMEOUT", "E_NODE_TIMEOUT") else "failed",
                                          False, attempt, duration_ms, exec_args, env, str(env.get("error_code") or "E_STEP_UNVERIFIED"), v_detail))
            # Heal candidates that failed environment verification are logged honestly and never offered as fixes.
            for ev in pending_heals:
                ev = dict(ev)
                ev["verified_in_run"] = False
                ev["run_id"] = getattr(state, "run_id", "")
                state.healing_events.append(ev)
                self._persist_heal_event(state, ev, node, force_suggestion=False)
            if not self._should_retry(env, oa, attempt, max_attempts, spec, state, ctrl, node, tool):
                break

        # All attempts failed (or step exited loop unverified)
        self._record_step_output(state, nid, last_exec_args, last_env, False)
        return self._finalize_step_failure(node, state, last_env, oa, path, log_sink, t_node0, critical=critical)

    def _filter_args_for_spec(self, args: dict[str, Any], spec) -> dict[str, Any]:
        props = spec.parameters.get("properties") or {}
        if not props:
            return {k: v for k, v in args.items() if not str(k).startswith("_")}
        return {k: v for k, v in args.items() if k in props}

    def _record_step_output(self, state: _RunState, nid: str, args: dict[str, Any], env: dict[str, Any], verified: bool) -> None:
        data = env.get("data")
        rec = {
            "ok": bool(env.get("ok")), "verified": bool(verified), "data": data if data is not None else {},
            "elapsed_ms": env.get("elapsed_ms"), "error_code": str(env.get("error_code") or ("" if verified else "E_STEP_UNVERIFIED")),
            "error": str(env.get("error") or "")[:200] if not verified else "",
        }
        if isinstance(data, dict):
            for k, v in data.items():
                if k not in rec:
                    rec[k] = v
        state.steps[nid] = rec

    def _step_log_entry(self, node, path, status, verified, attempt, duration_ms, exec_args, env, code, err, *, healed=False) -> dict[str, Any]:
        data = env.get("data") if isinstance(env, dict) else None
        return {
            "node_id": node.get("id"), "node_type": "step", "node_name": node.get("name") or node.get("tool"),
            "tool": node.get("tool"), "path": path, "status": status, "verified": bool(verified), "attempt": int(attempt),
            "duration_ms": duration_ms, "args": _args_summary(exec_args or {}),
            "output": _log_sanitize(data, max_str=300, max_items=12) if data is not None else {},
            "error_code": str(code or ""), "error": str(err or "")[:240], "healed": bool(healed),
            "side_effect_committed": bool(env.get("side_effect_committed")) if isinstance(env, dict) else False,
        }

    def _run_preconditions(self, preconds, ctx, state, deadline, stop_check, ctrl) -> tuple[bool, str]:
        if not preconds:
            return True, ""
        # Poll real condition predicates (short budget, max ~8s) instead of fixed sleep.
        budget = min(8.0, max(0.2, min(deadline - time.monotonic(), 8.0)))
        pre_deadline = time.monotonic() + budget
        last_msg = ""
        while True:
            all_ok = True
            for c in preconds:
                try:
                    if not self._eval_pre_one(c, ctx):
                        all_ok = False
                        last_msg = self._cond_desc(c)
                        break
                except Exception as exc:
                    all_ok = False
                    last_msg = f"前置条件求值异常（{type(exc).__name__}）"
                    break
            if all_ok:
                return True, ""
            if time.monotonic() >= pre_deadline or stop_check():
                if stop_check() and ctrl.cancelled():
                    return False, "已取消"
                return False, f"前置条件未满足（已条件等待 {budget:.1f}s）：{last_msg or '条件不成立'}"
            if not ctrl.interruptible_sleep(0.15):
                return False, "已取消"

    def _eval_pre_one(self, c, ctx) -> bool:
        if isinstance(c, dict) and c.get("kind") in ("window_exists", "ui_exists", "dom_selector", "dom_text"):
            spec = flow_protocol.resolve_value(c, ctx)
            kind = spec.get("kind")
            if kind == "window_exists":
                hwnd, _ = flow_locators.resolve_window(spec.get("hwnd"), spec.get("window_identity") or None)
                return bool(hwnd)
            r = flow_locators.wait_condition(spec, default_timeout=0.1)
            return bool(r.get("ok"))
        try:
            return flow_protocol.evaluate_condition(flow_protocol.resolve_value(c, ctx), ctx)
        except Exception:
            return flow_protocol.evaluate_condition(c, ctx)

    def _cond_desc(self, c) -> str:
        if isinstance(c, dict):
            return str(c.get("desc") or c.get("kind") or c.get("expr") or c.get("field") or str(c))[:100]
        return str(c)[:100]

    def _run_waits(self, waits, ctx, deadline, stop_check) -> tuple[bool, str, str]:
        for w in waits or []:
            try:
                ws = flow_protocol.resolve_value(w, ctx)
            except Exception as exc:
                return False, f"等待条件参数解析失败：{type(exc).__name__}", "E_WAIT_ARGS"
            rem = max(0.1, min(float(ws.get("timeout_sec") or 10.0), deadline - time.monotonic()))
            ws["timeout_sec"] = rem
            r = flow_locators.wait_condition(ws, stop_check=stop_check, default_timeout=rem)
            if not r.get("ok"):
                return False, str(r.get("error") or "等待条件超时"), str(r.get("error_code") or "E_WAIT_TIMEOUT")
        return True, "", ""

    def _confirm_tool(self, state: _RunState, gdec: dict[str, Any], tool: str, exec_args: dict[str, Any], spec, cb, ctrl) -> tuple[bool, str]:
        if not gdec.get("requires_confirmation"):
            return True, ""
        if cb is None:
            return False, "E_CONFIRM_UNAVAILABLE"
        if ctrl.cancelled():
            return False, "E_CANCELLED"
        payload = {
            "say": gdec.get("description") or spec.description,
            "descriptions": [f"流程「{state.flow.get('title')}」- {gdec.get('description') or spec.description}"],
            "actions": [{"action": "tool_step", "tool": tool}],
            "gate": {"categories": list(gdec.get("categories") or []), "once": bool(gdec.get("once")), "requires_confirmation": True},
            "route": "flow", "model_route": (self.cfg.get("model") or {}).get("route") or "local",
        }
        try:
            ok = cb(payload) is True
        except Exception:
            return False, "E_CONFIRM_ERROR"
        return (True, "") if ok else (False, "E_CONFIRM_DENIED")

    def _should_retry(self, env, oa, attempt, max_attempts, spec, state, ctrl, node, tool) -> bool:
        if attempt >= max_attempts or oa.get("action") != "retry":
            return False
        code = str(env.get("error_code") or "")
        if code in _NON_RETRYABLE_CODES or env.get("error_code") == "E_CANCELLED":
            return False
        # Never retry a step that committed side effects but wasn't verified (prevents double write/send).
        if env.get("side_effect_committed") and not spec.idempotent:
            return False
        if env.get("side_effect_committed") and not env.get("ok"):
            return False
        state.stats["retries"] += 1
        backoff = max(0.05, min(float(oa.get("backoff_sec", 0.3) or 0.3), 10.0))
        if not ctrl.interruptible_sleep(backoff):
            return False
        # Re-check cancellation after backoff
        return not ctrl.cancelled()

    def _finalize_step_failure(self, node, state, env, oa, path, log_sink, t0, *, critical: bool | None = None) -> dict[str, Any]:
        nid = str(node.get("id") or "")
        code = str(env.get("error_code") or "E_STEP_FAILED")
        err = str(env.get("error") or "步骤未通过环境验证")
        self._record_step_output(state, nid, {}, env, False)

        if code in ("E_CONFIRM_DENIED", "E_MANUAL_PERMISSION", "E_SAFETY_BLOCK", "E_INVALID_ARGS", "E_UNKNOWN_TOOL"):
            return {"action": "abort", "ok": False, "error_code": code, "error": err, "failed_node_id": nid}

        # Explicit branch recovery allowed when configured.
        if oa.get("action") == "branch" and oa.get("branch_node_id"):
            return {"action": "branch", "branch_node_id": oa["branch_node_id"], "ok": False, "error_code": code, "error": err}
        # Explicit continue allowed ONLY on non-critical nodes (and reported as partial unverified).
        if critical is None:
            critical = bool(node.get("critical", True))
        if oa.get("action") == "continue" and not critical and not env.get("side_effect_committed"):
            state.errors_failed_nodes.append({"node_id": nid, "name": node.get("name"), "error_code": code, "error": err[:160]})
            log_sink(self._ctrl_log(node, path, {"action": "branch", "error_code": code, "error": err}, t0, {"status": "continued_noncritical"}))
            return {"action": "continue", "ok": False}

        # Never skip a failed critical / committed step.
        if env.get("side_effect_committed") and not env.get("verified"):
            err = f"该步骤已执行且可能产生副作用但结果未核实（禁止自动重试）：{err}"
        return {"action": "abort", "ok": False, "error_code": code or "E_CRITICAL_STEP_FAILED", "error": err, "failed_node_id": nid}

    # ------------------------------------------------------------------ optional AI heal suggestion (double opt-in)
    def _try_ai_heal(self, tool, node, bind, spec, resolved_args, ai_allowed, state, ctrl, confirm_cb, deadline) -> dict[str, Any] | None:
        if not ai_allowed or self.ai_suggester is None:
            return None
        # Gather bounded, redacted candidate descriptors from live environment (no secrets).
        cands: list[dict[str, Any]] = []
        hwnd_ai = int(bind.get("hwnd") or (bind.get("args") or {}).get("hwnd") or resolved_args.get("hwnd") or 0)
        if tool in flow_locators._DOM_LOCATOR_TOOLS:
            res = flow_locators.tools_browser.list_dom_candidates(40)
            for i, c in enumerate(res.get("candidates") or []):
                cands.append({"cid": f"c{i}", "kind": "dom", "selector": c.get("selector"), "label": c.get("label"),
                              "tag": c.get("tag"), "role": c.get("role"), "type": c.get("type")})
        elif tool in flow_locators._UIA_LOCATOR_TOOLS and hwnd_ai:
            for i, el in enumerate(flow_locators.snapshot_uia_elements(hwnd_ai, max_nodes=80)[:40]):
                cands.append({"cid": f"c{i}", "kind": "uia", "name": el.get("name"), "automation_id": el.get("automation_id"),
                              "role": el.get("role"), "class_name": el.get("class_name")})
        # Filter out candidates that already failed/are unusable & non-matching kind
        cands = [c for c in cands if (c.get("selector") or c.get("automation_id") or c.get("name") or c.get("label"))]
        cands = [c for c in cands if not c.get("is_password")][:30]
        if not cands:
            return None

        req_payload = {
            "purpose": "locator_heal_suggestion",
            "tool": tool, "step_name": node.get("name") or tool,
            "expected_target": (node.get("locator") or {}).get("element_signature") or node.get("object") or {},
            "locator_failed_error": bind.get("error") or "",
            "candidates": cands, "max_candidates": 30,
        }
        t0 = time.monotonic()
        try:
            ans = self.ai_suggester(req_payload) or {}
        except Exception as exc:
            return {"model_calls": 0, "error": f"AI 建议调用异常：{type(exc).__name__}"}
        mcalls = int(ans.get("model_calls") or (1 if ans.get("model_called") else 0))
        # Note: state.stats['ai_calls'/'model_calls'] are accumulated once by the caller loop.
        chosen_id = str(ans.get("chosen_cid") or ans.get("candidate_id") or "")
        picked = next((c for c in cands if c["cid"] == chosen_id), None)
        if picked is None and ans.get("selector"):
            picked = next((c for c in cands if c.get("selector") == ans.get("selector")), None)
        if picked is None or ctrl.cancelled() or time.monotonic() > deadline:
            return {"model_calls": mcalls, "error": "AI 返回的候选不在本地枚举列表内或已超时，已拒绝采纳"}

        # Build executable patch using ONLY real enumerated candidate identity.
        args = dict(resolved_args)
        if tool in flow_locators._DOM_LOCATOR_TOOLS and picked.get("selector"):
            args.pop("ref", None)
            args.pop("text", None) if tool == "browser_click" else None
            args["selector"] = picked["selector"]
        elif tool in flow_locators._UIA_LOCATOR_TOOLS:
            args["hwnd"] = hwnd_ai
            args.pop("target_name", None)
            args.pop("automation_id", None)
            if picked.get("automation_id"):
                args["automation_id"] = picked["automation_id"]
            if picked.get("name"):
                args["target_name"] = picked["name"]
        args = self._filter_args_for_spec(args, spec)

        gdec = self.gate.evaluate(tool, args, spec, str(state.flow.get("title") or ""))
        if not gdec.get("allow", True):
            return {"model_calls": mcalls, "env": {"ok": False, "verified": False, "error_code": gdec.get("block_code") or "E_SAFETY_BLOCK", "side_effect_committed": False}}
        cb = confirm_cb or self.confirm
        confirmed, creason = self._confirm_tool(state, gdec, tool, args, spec, cb, ctrl)
        if not confirmed:
            return {"model_calls": mcalls, "env": {"ok": False, "verified": False, "error_code": creason, "side_effect_committed": False}}

        rem = max(1.0, min(deadline - time.monotonic(), float(spec.timeout_sec)))
        tctx = ToolContext(stop_check=lambda: ctrl.cancelled() or time.monotonic() > deadline,
                           pause_check=ctrl.wait_if_paused_for_tool, deadline=time.monotonic() + rem,
                           task_ctx=state.task_ctx, confirm=cb, cfg=self.cfg,
                           data_dir=str(self.cfg.get("data_dir") or "") or None)
        env = self.registry.execute(tool, args, tctx)
        verified = bool(env.get("ok") and env.get("verified"))
        heal_ev = {
            "type": "ai_locator_suggestion", "source": "ai", "node_id": node.get("id"), "tool": tool,
            "suggestion_reason": str(ans.get("reason") or "")[:200], "chosen_cid": picked["cid"],
            "new_target": {k: v for k, v in picked.items() if k != "cid"},
            "new_locator_patch": self._locator_from_ai_pick(tool, node, picked),
            "verified_in_run": verified, "run_id": getattr(state, "run_id", ""), "ts": time.time(),
            "model_calls": mcalls,
        }
        return {"executed": True, "env": env, "args": args, "healing_events": [heal_ev], "model_calls": mcalls}

    def _locator_from_ai_pick(self, tool, node, picked: dict[str, Any]) -> dict:
        if tool in flow_locators._DOM_LOCATOR_TOOLS and picked.get("selector"):
            return flow_locators.build_dom_locator({"selector": picked["selector"], "fallback_text": picked.get("label") or ""})
        loc = flow_locators.build_uia_locator(int(node.get("_hwnd_hint") or 0), picked.get("name"), picked.get("automation_id")) if node.get("_hwnd_hint") else None
        if loc and loc.get("strategies"):
            return loc
        return {
            "kind": "uia", "window_identity": (node.get("locator") or {}).get("window_identity") or {},
            "strategies": (
                ([{"kind": "automation_id", "value": picked["automation_id"], "role": picked.get("role") or ""}] if picked.get("automation_id") else []) +
                ([{"kind": "uia", "name": picked.get("name") or "", "role": picked.get("role") or ""}] if picked.get("name") else [])
            ),
            "element_signature": {"name": picked.get("name") or "", "automation_id": picked.get("automation_id") or "", "role": picked.get("role") or ""},
            "primary_description": f"AI建议并经实跑验证：{picked.get('name') or picked.get('automation_id')}",
        }

    def _persist_verified_heal(self, state: _RunState, ev: dict[str, Any], node: dict[str, Any]) -> None:
        self._persist_heal_event(state, ev, node, force_suggestion=True)

    def _persist_heal_event(self, state: _RunState, ev: dict[str, Any], node: dict[str, Any], *, force_suggestion: bool) -> None:
        fid = state.flow_id
        if not self.store or not fid:
            return
        try:
            if getattr(state, "run_id", ""):
                self.store.add_healing_event(fid, state.run_id, ev)
            if force_suggestion and ev.get("verified_in_run"):
                sug = {
                    "suggestion_id": "sug_" + __import__("uuid").uuid4().hex[:10],
                    "flow_id": fid, "run_id": getattr(state, "run_id", ""),
                    "node_id": ev.get("node_id"), "tool": ev.get("tool"),
                    "source": ev.get("source") or "local", "kind": ev.get("type"),
                    "old_locator_summary": ev.get("old_locator_summary") or "",
                    "strategy_used": ev.get("strategy_used") or "ai_suggestion",
                    "new_target": ev.get("new_target") or {},
                    "new_locator_patch": ev.get("new_locator_patch") or {},
                    "verified_in_run": True, "status": "pending_review",
                    "created_at": time.time(), "applied_version": None,
                }
                if hasattr(self.store, "add_heal_suggestion"):
                    self.store.add_heal_suggestion(fid, sug)
        except Exception:
            pass


def nname_of(node: dict[str, Any]) -> str:
    return str(node.get("name") or node.get("tool") or node.get("id") or "step")
