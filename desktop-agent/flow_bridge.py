"""Phase 3 Flow Automation bridge methods for DesktopWebApi (智能流程中心).

Public method names contain ONLY lowercase letters and underscores (`[a-z_] +`) and are
mirrored identically in:
  - webui.DesktopWebApi._JS_API_METHODS
  - src-tauri/src/bridge.rs `METHODS`
  - web/index.html `bridgeMethods`
  - native_bridge._START_METHODS (ONLY `flow_preview`, `flow_run`)

Threading & ticket invariants (mirror Phase 2 `agent_plan_preview`/`agent_plan_replay`):
- `flow_preview` opens a fresh consent window (`stop.reset()` under lock) and issues a single
  32-hex review ticket bound to (flow_id, version, revision, params_hash, 5-minute deadline).
- `flow_run` with `review_id` NEVER resets `stop`: it rejects if stop was pressed after preview,
  atomically consumes the ticket BEFORE starting the worker thread, and never runs twice.
- Direct `flow_run` without a ticket is a fresh explicit user run: resets `stop` under lock and
  refuses when the assistant is already busy.
- Background run completion checks an ownership token so a stale worker can never overwrite
  a newer task's state.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import json
import os
import re
import secrets
import threading
import time
import uuid
from typing import Any

import config as config_mod
from lazy_imports import LazyAttr, LazyModule

# Phase 5: Flow Bridge is inherited by DesktopWebApi on every startup, but its
# heavy dependencies (numpy/PIL/uiautomation via flow_locators, stores, engines)
# are resolved on first actual use. lazy_imports.load_module keeps explicit
# import statements so Nuitka still compiles every Phase 3 module.
flow_protocol = LazyModule("flow_protocol")
flow_store_mod = LazyModule("flow_store")
flow_locators = LazyModule("flow_locators")
flow_engine = LazyModule("flow_engine")
flow_capture = LazyModule("flow_capture")
flow_runtime = LazyModule("flow_runtime")
get_flow_manager = LazyAttr("flow_runtime", "get_flow_manager")

_FLOW_METHOD_NAMES = (
    "flow_list", "flow_get", "flow_journal_brief", "flow_create_from_session", "flow_update",
    "flow_convert_batch", "flow_make_tool", "flow_delete", "flow_preview", "flow_run",
    "flow_debug_control", "flow_debug_state", "flow_versions", "flow_version_detail",
    "flow_rollback", "flow_runs", "flow_run_detail", "flow_export", "flow_import",
    "flow_set_schedule", "flow_schedule_enable", "flow_delete_schedule", "flow_schedules",
    "flow_healing_config", "flow_set_healing_config", "flow_healing_suggestions", "flow_apply_healing",
)

_OPEN_CENTER_COMPACT = frozenset({
    "打开流程中心", "打开智能流程中心", "打开自动化流程中心", "打开脚本流程中心",
    "流程中心", "智能流程中心", "打开流程管理",
})

# Pure-string pre-screen matching ONLY handle_nl_command's explicit patterns — never runs
# FlowManager for ordinary user tasks, and never creates directories for non-flow commands.
_FLOW_NL_PRESCREEN_RE = re.compile(
    r"^(?:请|帮我)?(?:以后|下次|以后每次)?(?:我说|喊|叫).{2,34}?(?:就|的时候).{0,12}$"
    r"|^(?:把)?(?:这个|刚才的|刚才那个)?(?:脚本|流程)?的?(?:运行)?(?:触发词|触发口令|触发短语|口令)(?:设为|设置为|改成|设置成|是)"
    r"|^(?:把)?(?:刚才|刚刚)?的?(?:整个)?(?:流程|任务|脚本)?(?:改成|变为|做成|转为)(?:批量执行|批量处理|批量运行)$"
    r"|^(?:把)?(?:刚才|刚刚)?的?(?:整个)?(?:任务|流程|操作)(?:做成|变成|生成)(?:一个|个)?(?:自动化工具|可复用自动化工具|智能自动化工具)$"
    r"|^(?:把|将)(?:刚才|刚刚|这次)的?(?:整个|完整|全部)?(?:操作|流程|过程|任务|步骤|工作)?(?:给)?(?:保存下来|保存为脚本|保存成脚本|存为脚本|保存为流程|做成流程|做成脚本)(?:吧)?$"
    r"|^(?:请)?保存(?:一下)?(?:刚才|刚刚)的?(?:操作|流程|过程|脚本)$"
    r"|^(?:把|将)(?:刚才|刚刚)的?(?:操作|流程)保存一下$"
    r"|^(?:把)?最近\s*\d+\s*(?:次|轮)(?:操作|步骤)?(?:合并)?保存(?:为脚本|下来)?$"
)

_LEGACY_SAVE_RE = re.compile(
    r"(?:请|帮我|请帮我)?(?:把|将)?(?:刚才|上次|上一步|上一条|这次|这一步)的?(?:操作|指令|步骤|结果)?"
    r"(?:保?存为|保?存成|转为|转成|生成)(?:一个)?脚本"
)

_NODE_PATCHABLE_KEYS = frozenset({
    "name", "args", "timeout_sec", "enabled", "expect", "success_conditions", "on_error",
    "description", "critical", "when", "condition", "expr", "source", "count", "mode", "body",
    "children", "then", "else", "op", "input", "save_as", "var", "value", "max_iterations",
    "item_var", "index_var", "flow_id", "params", "scope",
})


def _fail(msg: str, code: str = "", **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error": str(msg or "操作失败")[:300]}
    if code:
        out["error_code"] = code
    out.update(extra)
    return out


def _api_guard(fn):
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except flow_store_mod.FlowStoreError as exc:
            return _fail(str(exc)[:240], str(getattr(exc, "error_code", "") or "E_FLOW_STORE"))
        except ValueError as exc:
            return _fail(str(exc)[:240] or "参数格式不正确", "E_INVALID_ARGS")
        except Exception as exc:  # never leak tracebacks or non-JSON objects to bridge
            return _fail(f"流程中心操作未完成（{type(exc).__name__}）。", "E_FLOW_BRIDGE")
    return wrapper


def _parse_json_obj(value: Any, *, max_bytes: int = 1_800_000, label: str = "参数") -> tuple[dict[str, Any] | None, str]:
    if value is None:
        return {}, ""
    if isinstance(value, dict):
        return value, ""
    if isinstance(value, str):
        if len(value.encode("utf-8", errors="ignore")) > max_bytes:
            return None, f"{label}内容过大，请分批提交修改。"
        try:
            obj = json.loads(value)
        except Exception:
            return None, f"{label}不是有效的 JSON。"
        if isinstance(obj, dict):
            return obj, ""
        return None, f"{label}必须是 JSON 对象。"
    return None, f"{label}必须是对象或 JSON 字符串。"


def _hash_json(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _strip_heavy_b64(value: Any, _depth: int = 0) -> Any:
    """Strip inline image template bytes from data sent to WebView (never mutates stored flow)."""
    if _depth > 18:
        return None
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            if k == "template_b64" and isinstance(v, str) and v:
                out["template_attached"] = True
                continue
            out[k] = _strip_heavy_b64(v, _depth + 1)
        return out
    if isinstance(value, list):
        return [_strip_heavy_b64(v, _depth + 1) for v in value[:2000]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value if not isinstance(value, str) or len(value) <= 50000 else value[:50000]
    return str(value)[:200]


def _child_containers(node_or_doc: dict[str, Any]) -> list[list]:
    """Return child node lists owned directly by a flow doc or container node."""
    out: list[list] = []
    if isinstance(node_or_doc.get("steps"), list):
        out.append(node_or_doc["steps"])
    for key in ("children", "then", "else", "body"):
        v = node_or_doc.get(key)
        if isinstance(v, list):
            out.append(v)
    return out


def _container_list_for_key(node: dict[str, Any], key: str) -> list | None:
    v = node.get(key)
    if isinstance(v, list):
        return v
    return None


def _compact_tree(nodes: list[Any], depth: int = 0) -> list[dict[str, Any]]:
    if depth > 16 or not isinstance(nodes, list):
        return []
    out: list[dict[str, Any]] = []
    for n in nodes[:600]:
        if not isinstance(n, dict):
            continue
        ntype = str(n.get("type") or "step")
        label = str(n.get("name") or n.get("title") or (n.get("tool") if ntype == "step" else "") or ntype)[:120]
        item: dict[str, Any] = {
            "id": str(n.get("id") or ""),
            "type": ntype,
            "label": label,
            "tool": str(n.get("tool") or ""),
            "enabled": n.get("enabled") is not False,
            "critical": bool(n.get("critical")) if "critical" in n else None,
            "depth": depth,
        }
        if ntype == "step":
            args = n.get("args") if isinstance(n.get("args"), dict) else {}
            arg_preview: dict[str, Any] = {}
            for k, v in list(args.items())[:10]:
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
                arg_preview[str(k)[:40]] = s[:160]
            item["args_preview"] = arg_preview
            loc = n.get("locator") or {}
            item["locator_kind"] = str(loc.get("kind") or "")[:30]
            item["expect"] = n.get("expect")
            item["has_conditions"] = bool(n.get("success_conditions"))
        elif ntype == "condition":
            cond_val = n.get("when") if n.get("when") is not None else (n.get("condition") if n.get("condition") is not None else n.get("expr"))
            item["expr_preview"] = json.dumps(cond_val, ensure_ascii=False, default=str)[:200]
            item["then"] = _compact_tree(n.get("then") or [], depth + 1)
            item["else"] = _compact_tree(n.get("else") or [], depth + 1)
        elif ntype == "loop":
            item["loop_kind"] = str(n.get("mode") or n.get("kind") or "for_each")[:20]
            item["max_iterations"] = n.get("max_iterations")
            item["body"] = _compact_tree(n.get("body") or n.get("children") or [], depth + 1)
        elif ntype == "sequence":
            item["children"] = _compact_tree(n.get("children") or [], depth + 1)
        elif ntype == "transform":
            item["op"] = str(n.get("op") or "")[:40]
        elif ntype == "subflow":
            item["subflow_id"] = str(n.get("flow_id") or "")[:80]
        out.append(item)
    return out


class FlowBridgeMixin:
    """Mixin on DesktopWebApi. All non-public helpers start with `_` (pywebview __dir__ safety)."""

    # ---------------------------------------------------------- internal helpers
    def _flows_root_dir(self) -> str:
        paths = getattr(self.agent, "paths", None) or {}
        paths_root = paths.get("root") if isinstance(paths, dict) else None
        base = self.cfg.get("data_dir") or paths_root or ""
        return os.path.join(str(base), "flows") if base else ""

    def _flow_mgr_existing(self):
        fm = getattr(self.agent, "_flow_manager", None)
        if fm is not None and isinstance(fm, flow_runtime.FlowManager) and not getattr(fm, "_closed", False):
            return fm
        return None

    def _flow_mgr(self) -> flow_runtime.FlowManager:
        fm = self._flow_mgr_existing()
        if fm is None:
            fm = get_flow_manager(self.agent, cfg=self.cfg)
        fm.confirm_cb = self._hook_confirm
        # Sync live config reference in case user changed model/healing config in another tab.
        fm.cfg = self.cfg
        fm.engine.cfg = self.cfg
        try:
            fm.ensure_scheduler()
        except Exception:
            pass
        return fm

    def _maybe_resume_schedules(self) -> None:
        root = self._flows_root_dir()
        if not root:
            return
        sp = os.path.join(root, "_schedules.json")
        try:
            if os.path.isfile(sp) and os.path.getsize(sp) > 4:
                self._flow_mgr()
        except Exception:
            pass

    def _journal_snapshot_safe(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Read session flow_journal & turn summaries from memory only (zero FlowManager/disk creation)."""
        rt = getattr(self.agent, "_agent_runtime", None)
        ctx = getattr(rt, "context", None) if rt is not None else None
        if ctx is None or not hasattr(ctx, "flow_journal_snapshot"):
            return [], []
        try:
            raw_j = ctx.flow_journal_snapshot(limit=400)
            # Guard against mocked/unusual contexts returning MagicMock or non-list/non-dict items.
            j = [x for x in raw_j if isinstance(x, dict)] if isinstance(raw_j, list) else []
        except Exception:
            j = []
        turns: list[dict[str, Any]] = []
        try:
            with ctx.lock:
                raw_turns = ctx.turns
                raw_turns = raw_turns[-20:] if isinstance(raw_turns, list) else []
                for t in raw_turns:
                    if not isinstance(t, dict):
                        continue
                    turns.append({
                        "turn_id": str(t.get("turn_id") or ""),
                        "instruction": str(t.get("instruction") or "")[:200],
                        "started_at": float(t.get("started_at") or 0),
                        "finished_at": t.get("finished_at") if isinstance(t.get("finished_at"), (int, float)) else None,
                        "ok": bool(t.get("ok")), "verified": bool(t.get("verified")),
                        "cancelled": bool(t.get("cancelled")), "rolled_back": bool(t.get("rolled_back")),
                    })
        except Exception:
            turns = []
        safe_j = _strip_heavy_b64(j)
        if not isinstance(safe_j, list):
            safe_j = []
        return [x for x in safe_j if isinstance(x, dict)], turns

    def _set_flow_reply_state(self, res: dict[str, Any], *, default_say: str = "") -> dict[str, Any]:
        """Present a handled local flow NL reply in status bar + answer reader (0 model)."""
        say = str(res.get("say") or res.get("error") or default_say or "流程命令已处理。")[:600]
        ok = bool(res.get("ok"))
        informational_fail = bool(res.get("error_code") in ("E_NO_SESSION_STEPS", "E_NO_RECENT_FLOW", "E_TRIGGER_CONFLICT", "E_TRIGGER_RESERVED"))
        with self.lock:
            if self._closing:
                return _fail("窗口正在关闭。", "E_CLOSED")
            self.state.update(
                phase="done" if ok else "idle",
                status=say[:140],
                status_kind="ok" if ok else ("info" if informational_fail else "error"),
                plan=None,
            )
            summary = self._result_summary({
                "ok": ok, "route": "flow", "executed": int(res.get("executed") or 0),
                "say": say, "error": "" if ok else say, "error_code": "" if ok else str(res.get("error_code") or ""),
                "cancelled": False, "unverified": False, "descriptions": [], "execution": {"results": [], "unverified": False},
            })
            summary["flow_id"] = res.get("flow_id") or ""
            summary["flow_action"] = res.get("flow_action") or ""
            self.state["result"] = summary
            self.state["notice"] = {"text": say[:200], "ts": time.time()}
            self._last_reusable = None
            self._last_reusable_id = None
            try:
                self._reader.remember(summary)
            except Exception:
                pass
            out = dict(res, route="flow", model_called=False, say=say, state=self.get_state())
            out["ok"] = True
            out["flow_result_ok"] = ok
            return out

    def _start_flow_async_locked(self, flow_id: str, params: dict[str, Any] | None, *,
                                 options: dict[str, Any] | None = None, trigger: str = "manual",
                                 version: int | None = None, review_ticket: dict[str, Any] | None = None) -> dict[str, Any]:
        """Start background flow run under self.lock. Caller handles stop.reset()/review checks."""
        if self._closing:
            return _fail("助手正在关闭，无法启动流程。", "E_CLOSED")
        if (getattr(self, "_voice_queue", None) is not None
                or getattr(self, "_voice_queue_drain_pending", False)):
            return _fail("有一条语音正在排队，请先取消排队或等它执行。", "E_BUSY")
        opts = options if isinstance(options, dict) else {}
        dry_run = opts.get("dry_run") is True
        step_mode = opts.get("step_mode") is True
        debug = bool(opts.get("debug") is True or step_mode)
        bps_raw = opts.get("breakpoints") or []
        breakpoints = [str(b)[:64] for b in bps_raw if isinstance(b, str) and b][:200] if isinstance(bps_raw, list) else []
        vnum: int | None = version if (type(version) is int and version >= 1) else None
        if vnum is None and type(opts.get("version")) is int and int(opts["version"]) >= 1:
            vnum = int(opts["version"])

        fm = self._flow_mgr()
        flow_doc = fm.store.get(flow_id, version=vnum)
        if flow_doc is None:
            return _fail("未找到该流程（或指定历史版本不存在）。", "E_FLOW_NOT_FOUND")
        if not dry_run and (not flow_doc.get("runnable", False) or flow_doc.get("blocking_issues")):
            reasons = "；".join(str(x) for x in (flow_doc.get("blocking_issues") or ["流程当前标记为不可直接回放"]))[:220]
            return _fail(f"该流程当前不可直接回放：{reasons}。可在流程中心「预演检查」查看详情，绝不会跳过关键步骤执行。", "E_FLOW_NOT_RUNNABLE")

        tok = uuid.uuid4().hex
        self._flow_active_token = tok
        self._run_started = time.time()
        status_msg = (f"正在预演检查「{flow_doc['title']}」（不执行任何工具）…" if dry_run else
                      f"正在调试运行「{flow_doc['title']}」…" if debug else
                      f"正在运行流程「{flow_doc['title']}」（v{flow_doc.get('version')}）…")
        self.state.update(busy=True, phase="executing", status=status_msg, status_kind="executing",
                          plan=None, result=None, notice=None, voice_review=False)
        self._last_reusable = None
        self._last_reusable_id = None
        fid = str(flow_id)
        title_snap = str(flow_doc.get("title") or "")

        def on_finish(res: dict[str, Any], _gen: int) -> None:
            ok = bool(res.get("ok")) and bool(res.get("verified"))
            cancelled = bool(res.get("cancelled"))
            executed = int(res.get("executed") or 0)
            verified_count = int(res.get("verified_count") or 0)
            err_code = str(res.get("error_code") or "")
            if dry_run:
                say = str(res.get("say") or "") or (
                    f"预演检查通过：共检查 {executed} 个节点，参数与结构有效。本次为预演，未执行任何工具、未改变环境（不计入正式成功率）。"
                    if res.get("ok") else f"预演发现流程问题：{res.get('error') or '存在未满足的条件'}（预演未执行任何工具）。"
                )
                done_ok = bool(res.get("ok"))
            elif cancelled:
                say = str(res.get("say") or "") or "流程已停止：未执行尚未开始的后续步骤。"
                done_ok = False
            elif ok:
                mc = int(res.get("model_calls") or 0)
                mc_txt = " · 0 次模型调用" if mc == 0 else f" · 模型调用 {mc} 次"
                say = str(res.get("say") or "") or f"流程已完成并核实 {verified_count or executed} 个步骤{mc_txt}。"
                done_ok = True
            else:
                say = str(res.get("say") or res.get("error") or "") or f"流程未能完成（{err_code or 'E_FLOW_FAILED'}），已停止后续关键步骤且未盲目重试。"
                done_ok = False

            with self.lock:
                if self._closing or getattr(self, "_flow_active_token", "") != tok:
                    return
                self._flow_active_token = ""
                if cancelled:
                    phase, skind = "cancelled", "cancelled"
                elif done_ok:
                    phase, skind = "done", "ok"
                else:
                    phase, skind = "error", "error"
                summary_res = {
                    "ok": done_ok, "route": "flow", "executed": executed, "say": say,
                    "cancelled": cancelled, "error": "" if done_ok or cancelled else say,
                    "error_code": "" if done_ok else err_code, "run_id": str(res.get("run_id") or ""),
                    "unverified": bool(not done_ok and not cancelled and not dry_run),
                    "descriptions": [], "execution": {"results": [], "unverified": False},
                }
                rs = self._result_summary(summary_res)
                rs.update({
                    "flow_id": fid, "flow_version": res.get("version") or flow_doc.get("version"),
                    "verified_count": verified_count, "dry_run": dry_run,
                    "model_calls": int(res.get("model_calls") or 0), "outputs": _strip_heavy_b64(res.get("outputs") or {}),
                })
                self.state.update(busy=False, phase=phase, status=say[:160], status_kind=skind, plan=None, result=rs)
                try:
                    self._reader.remember(rs)
                except Exception:
                    pass
            try:
                self._bubble("assistant", say[:1024])
            except Exception:
                pass
            try:
                self.agent._audit({
                    "phase": "flow_run", "route": "flow", "flow_id": fid, "flow_version": res.get("version"),
                    "run_id": str(res.get("run_id") or ""), "trigger": trigger, "dry_run": dry_run,
                    "ok": done_ok, "verified": bool(res.get("verified")), "cancelled": cancelled,
                    "executed": executed, "verified_count": verified_count,
                    "model_called": bool(res.get("model_called")) or int(res.get("model_calls") or 0) > 0,
                    "model_calls": int(res.get("model_calls") or 0), "error_code": err_code,
                })
            except Exception:
                pass

        started = fm.start_run_async(
            flow_id, params=params or {}, confirm_cb=self._hook_confirm, trigger=trigger,
            debug=debug, step_mode=step_mode, breakpoints=breakpoints, dry_run=dry_run, version=vnum,
            on_finish=on_finish,
        )
        if not started.get("ok"):
            if getattr(self, "_flow_active_token", "") == tok:
                self._flow_active_token = ""
            code = str(started.get("error_code") or "E_FLOW_START")
            self.state.update(busy=False, phase="idle" if code == "E_FLOW_BUSY" else "error",
                              status=str(started.get("error") or started.get("say") or "流程未能启动")[:160],
                              status_kind="info" if code == "E_FLOW_BUSY" else "error")
            return _fail(str(started.get("error") or started.get("say") or "流程未能启动"), code, run_id=started.get("run_id") or "")
        return {
            "ok": True, "started": True, "run_id": started.get("run_id"), "flow_id": fid,
            "version": started.get("version"), "dry_run": dry_run, "debug": debug,
            "say": self.state.get("status"),
        }

    # ---------------------------------------------------------- natural-language precheck for submit
    def _flow_precheck_submit(self, text: str) -> dict[str, Any] | None:
        """Called at the very start of `submit` (outside self.lock).

        Returns a response dict when the sentence is handled as a Phase 3 flow command or
        trigger phrase; returns None to let legacy `submit` proceed untouched.
        """
        s = str(text or "").strip()
        if not s or len(s) > 400:
            self._maybe_resume_schedules()
            return None
        st = s.rstrip("。！!")
        compact = re.sub(r"\s+", "", st)

        # 1. Open Flow Center — pure UI signal via _public_state seq, zero disk access.
        if compact in _OPEN_CENTER_COMPACT:
            with self.lock:
                if self._closing:
                    return _fail("窗口正在关闭。", "E_CLOSED")
                self.state["flow_center_open_seq"] = int(self.state.get("flow_center_open_seq") or 0) + 1
                say = "已打开智能流程中心：在这里可以查看、修改参数、单步调试、回放你沉淀下来的自动化脚本。"
                if not self.state.get("busy"):
                    self.state.update(phase="idle", status="已打开智能流程中心", status_kind="ok")
                    rs = self._result_summary({"ok": True, "route": "flow", "say": say, "executed": 0, "descriptions": [], "execution": {"results": []}})
                    self.state["result"] = rs
                    try:
                        self._reader.remember(rs)
                    except Exception:
                        pass
                state_snap = self.get_state()
            return {"ok": True, "route": "flow", "flow_action": "open_flow_center", "ui_command": "open_flow_center",
                    "open_flow_center": True, "say": say, "model_called": False, "state": state_snap}

        # Resume persisted enabled schedules only when the schedules file really exists.
        self._maybe_resume_schedules()

        j_items, _turns = self._journal_snapshot_safe()
        has_j_verified = any(isinstance(x, dict) and bool(x.get("verified")) and bool(x.get("ok")) for x in j_items)
        has_j_any = bool(j_items)
        flows_dir = self._flows_root_dir()
        has_flows_dir = bool(flows_dir and os.path.isdir(flows_dir))

        # Legacy exact save-script phrase compatibility: when no verified Phase 3 agent steps exist,
        # always defer to legacy `_save_completed_turn` (preserves legacy messages & solo tests).
        is_legacy_save = bool(_LEGACY_SAVE_RE.fullmatch(compact))
        if is_legacy_save and not has_j_verified:
            return None
        allow_save_script = bool(has_j_verified or not self._last_reusable_id)

        nl_candidate = bool(_FLOW_NL_PRESCREEN_RE.match(compact))
        if nl_candidate:
            # Busy guard for state-changing NL flow commands (never interrupt an active task).
            with self.lock:
                busy_now = bool(self.state.get("busy") or self._closing or self.state.get("phase") == "confirm")
            if busy_now:
                return None
            try:
                fm = self._flow_mgr()
                r = fm.handle_nl_command(s, allow_save_script_phrase=allow_save_script)
            except Exception:
                r = None
            if r is not None:
                if r.get("flow_action") == "save_from_session" and r.get("ok"):
                    self._last_saved_flow_for_ui = str(r.get("flow_id") or "")
                return self._set_flow_reply_state(r)

        # 2. Trigger phrase match — only if flow store directory already exists on disk.
        if has_flows_dir and not is_legacy_save:
            fm = self._flow_mgr_existing() or self._flow_mgr()
            m = fm.match_trigger(s)
            if m:
                flow_id = str(m.get("flow_id") or "")
                flow_doc = fm.store.get(flow_id)
                if flow_doc is None:
                    return _fail("触发口令绑定的脚本已被删除，请在流程中心重新设置口令。", "E_FLOW_NOT_FOUND")
                norm = flow_runtime.normalize_array_param_inputs(flow_doc.get("inputs_schema") or {}, m.get("overrides") or {})
                pv = flow_protocol.validate_params(flow_doc.get("inputs_schema") or {}, norm, partial=False)
                if not pv.get("ok"):
                    params_info = flow_protocol.list_input_params(flow_doc)
                    missing_labels = [p["label"] for p in params_info if p["name"] in (pv.get("missing") or [])]
                    detail = ("还缺少必填参数：" + "、".join(missing_labels[:6])) if missing_labels else "；".join((pv.get("errors") or [])[:2])
                    say = (f"口令「{m['trigger']}」匹配到脚本「{flow_doc['title']}」，但{detail}。"
                           f"请说「{m['trigger']} 参数名=值」补充参数，或到「流程中心」填好参数后运行。本次未执行任何步骤。")
                    with self.lock:
                        if not self.state.get("busy"):
                            self.state.update(phase="idle", status=say[:140], status_kind="info")
                            rs = self._result_summary({"ok": True, "route": "flow", "say": say, "executed": 0, "descriptions": [], "execution": {"results": []}})
                            self.state["result"] = rs
                            self.state["notice"] = {"text": say[:200], "ts": time.time()}
                            try:
                                self._reader.remember(rs)
                            except Exception:
                                pass
                        state_snap = self.get_state()
                    return {"ok": True, "route": "flow", "flow_trigger_blocked": True, "flow_id": flow_id,
                            "error_code": "E_PARAMS_REQUIRED", "say": say, "state": state_snap}
                with self.lock:
                    if (self._closing or self.state.get("busy") or self.state.get("phase") == "confirm"
                            or self.state.get("voice_recording") or self.state.get("voice_busy")
                            or self.state.get("voice_review")):
                        return _fail("上一条指令或录音还在进行，请先停止或等待完成后再运行流程口令。", "E_BUSY")
                    self._script_review = None
                    self._flow_review = None
                    self.agent.stop.reset()
                    st = self._start_flow_async_locked(flow_id, m.get("overrides") or {}, options={}, trigger="trigger")
                    if st.get("ok"):
                        say = f"已按触发口令「{m['trigger']}」启动脚本「{flow_doc['title']}」，正在执行（敏感或写入步骤仍按安全规则确认）…"
                        self.state["status"] = say
                        st["say"] = say
                        st["flow_started"] = True
                        st["trigger"] = m["trigger"]
                        st["route"] = "flow"
                        st["model_called"] = False
                    return st
        return None

    # ---------------------------------------------------------- read-only library / journal
    @_api_guard
    def flow_list(self, query="", category=None, favorites_only=False, include_archived=False):
        if type(query) is not str or len(query) > 200:
            return _fail("搜索词过长或格式不对。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        r = fm.store.list_flows(
            query=query,
            category=(str(category)[:40] if category is not None else None),
            favorites_only=(favorites_only is True),
            include_archived=(include_archived is True),
        )
        if r.get("ok"):
            r["healing_config"] = fm.get_healing_config()
        return _strip_heavy_b64(r)

    @_api_guard
    def flow_get(self, flow_id, version=None):
        if type(flow_id) is not str:
            return _fail("流程 ID 格式不正确。", "E_INVALID_ARGS")
        vnum = version if (type(version) is int and version >= 1) else None
        fm = self._flow_mgr()
        flow = fm.store.get(flow_id, version=vnum)
        if flow is None:
            return _fail("流程不存在。", "E_FLOW_NOT_FOUND")
        return {
            "ok": True,
            "flow": _strip_heavy_b64(flow),
            "parameters": flow_protocol.list_input_params(flow),
            "stats": fm.store.stats(flow_id),
            "tree": _compact_tree(flow.get("steps") or []),
        }

    @_api_guard
    def flow_journal_brief(self, limit=200):
        lim = max(1, min(int(limit) if type(limit) is int else 200, 400))
        j, turns = self._journal_snapshot_safe()
        items = []
        for it in j[-lim:]:
            args = it.get("args") if isinstance(it.get("args"), dict) else {}
            brief_args = {}
            for k, v in list(args.items())[:8]:
                s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
                if k in ("input", "rows") and len(s) > 120:
                    s = s[:120] + "…"
                brief_args[str(k)[:32]] = s[:140]
            items.append({
                "seq": int(it.get("seq") or 0), "turn_id": str(it.get("turn_id") or ""),
                "instruction": str(it.get("instruction") or "")[:160], "tool": str(it.get("tool") or ""),
                "ok": bool(it.get("ok")), "verified": bool(it.get("verified")),
                "side_effect_committed": bool(it.get("side_effect_committed")),
                "error_code": str(it.get("error_code") or "")[:40], "ts": float(it.get("ts") or 0),
                "risk_level": str(it.get("risk_level") or ""), "args_brief": brief_args,
            })
        items.reverse()  # newest first for selection UI
        last_saved = ""
        fm = self._flow_mgr_existing()
        if fm is not None:
            last_saved = str(fm.last_saved_flow_id or "")
        return {
            "ok": True, "journal": items, "count": len(items), "turns": turns[-20:],
            "has_verified": any(x["verified"] and x["ok"] for x in items), "last_saved_flow_id": last_saved,
        }

    # ---------------------------------------------------------- create / update / lifecycle
    @_api_guard
    def flow_create_from_session(self, options=None):
        opts, err = _parse_json_obj(options, label="保存选项")
        if opts is None:
            return _fail(err, "E_INVALID_ARGS")
        for bad_k in list(opts.keys()):
            if bad_k not in ("title", "category", "description", "selection", "param_defaults", "seq_list",
                             "turn_ids", "last_n_turns", "step_indices", "is_tool"):
                opts.pop(bad_k, None)
        sel = opts.get("selection") if isinstance(opts.get("selection"), dict) else {}
        for k in ("seq_list", "turn_ids", "last_n_turns", "step_indices"):
            if k in opts and opts[k] is not None:
                sel[k] = opts[k]
        opts["selection"] = sel
        fm = self._flow_mgr()
        r = fm.save_from_session(opts)
        if r.get("ok"):
            r["say"] = r.get("say") or self._build_save_say(r)
        return _strip_heavy_b64(r)

    @staticmethod
    def _build_save_say(r: dict[str, Any]) -> str:
        params_info = r.get("parameters") or []
        p_labels = [str(p.get("label") or p.get("name")) for p in params_info]
        report = r.get("extraction_report") or {}
        removed = len(report.get("removed_attempts") or [])
        s = f"已保存流程「{r.get('title') or ''}」（v{r.get('version', 1)}），提取 {len(r.get('parameters') or [])} 个参数"
        if p_labels:
            s += f"（{'、'.join(p_labels[:6])}{'等' if len(p_labels) > 6 else ''}）"
        if removed:
            s += f"；已自动剔除 {removed} 个失败或被取代的尝试（明细见提取报告）"
        if not r.get("runnable", True) and r.get("blocking_issues"):
            s += f"。注意：当前不可直接回放（{'；'.join(str(x) for x in r['blocking_issues'][:2])}），绝不会跳过关键步骤运行"
        return s + "。"

    @_api_guard
    def flow_update(self, flow_id, changes_json):
        if type(flow_id) is not str or not flow_id:
            return _fail("缺少流程 ID。", "E_INVALID_ARGS")
        chg, err = _parse_json_obj(changes_json, label="流程修改内容")
        if chg is None:
            return _fail(err, "E_INVALID_ARGS")
        fm = self._flow_mgr()
        cur = fm.store.get(flow_id)
        if cur is None:
            return _fail("流程不存在。", "E_FLOW_NOT_FOUND")

        cand = copy.deepcopy(cur)
        change_note = str(chg.get("change_note") or "在流程中心编辑流程")[:200]
        ops = chg.get("operations") if isinstance(chg.get("operations"), list) else []
        if len(ops) > 100:
            return _fail("单次修改的操作数不能超过 100 条，请分批保存。", "E_INVALID_ARGS")
        meta_patch = chg.get("meta") if isinstance(chg.get("meta"), dict) else None
        triggers_patch = chg.get("triggers") if isinstance(chg.get("triggers"), list) else None

        existing_ids = {str(n.get("id")) for n, *_ in flow_protocol.iter_nodes(cand)}
        confirm_critical = chg.get("confirm_critical") is True

        for idx, op in enumerate(ops):
            if not isinstance(op, dict):
                return _fail(f"第 {idx + 1} 个修改操作不是对象。", "E_INVALID_ARGS")
            kind = str(op.get("op") or "")
            if kind == "update_node":
                nid = str(op.get("node_id") or "")
                node, _pl, _pi, _path = flow_protocol.find_node(cand, nid)
                if node is None:
                    return _fail(f"未找到节点 {nid}。", "E_NODE_NOT_FOUND")
                patch = op.get("patch") if isinstance(op.get("patch"), dict) else {}
                for pk, pv in patch.items():
                    if pk not in _NODE_PATCHABLE_KEYS:
                        continue
                    if pk == "timeout_sec":
                        if isinstance(pv, bool) or not isinstance(pv, (int, float)):
                            return _fail("节点超时必须是数字（秒）。", "E_INVALID_ARGS")
                        node[pk] = max(0.1, min(float(pv), 900.0))
                    elif pk == "enabled" or pk == "critical":
                        if type(pv) is not bool:
                            return _fail("启用/关键标记必须是布尔值。", "E_INVALID_ARGS")
                        node[pk] = pv
                    elif pk == "args":
                        if not isinstance(pv, dict):
                            return _fail("步骤参数 args 必须是 JSON 对象。", "E_INVALID_ARGS")
                        node["args"] = copy.deepcopy(pv)
                    elif pk == "on_error":
                        if not isinstance(pv, dict):
                            return _fail("失败策略 on_error 必须是 JSON 对象。", "E_INVALID_ARGS")
                        node["on_error"] = copy.deepcopy(pv)
                    else:
                        node[pk] = copy.deepcopy(pv)
                if "expect_text" in patch and isinstance(patch.get("expect_text"), str):
                    if node.get("type") == "step" and isinstance(node.get("args"), dict):
                        et = str(patch.get("expect_text") or "").strip()
                        if et:
                            node["args"]["expect_text"] = et
                        else:
                            node["args"].pop("expect_text", None)
            elif kind == "remove_node":
                nid = str(op.get("node_id") or "")
                node, parent_list, pidx, _path = flow_protocol.find_node(cand, nid)
                if node is None or not isinstance(parent_list, list) or not (0 <= pidx < len(parent_list)):
                    return _fail(f"未找到可删除节点 {nid}。", "E_NODE_NOT_FOUND")
                spec = fm.registry.get(str(node.get("tool") or "")) if node.get("type") == "step" else None
                is_crit = bool(node.get("critical", (spec.risk_level != "read") if spec is not None else True)) if node.get("type") == "step" else bool(node.get("critical"))
                if is_crit and not (op.get("confirm_critical") is True or confirm_critical):
                    return _fail(f"节点「{node.get('name') or node.get('tool') or nid}」是关键步骤，删除前请明确勾选确认（confirm_critical=true）。", "E_CONFIRM_REQUIRED")
                parent_list.pop(pidx)
            elif kind == "move_node":
                nid = str(op.get("node_id") or "")
                node, parent_list, pidx, _path = flow_protocol.find_node(cand, nid)
                if node is None or not isinstance(parent_list, list) or not (0 <= pidx < len(parent_list)):
                    return _fail(f"未找到要移动的节点 {nid}。", "E_NODE_NOT_FOUND")
                direction = str(op.get("direction") or "")
                if "index" in op and type(op.get("index")) is int:
                    target_idx = int(op["index"])
                elif direction == "up":
                    target_idx = pidx - 1
                elif direction == "down":
                    target_idx = pidx + 1
                else:
                    return _fail("移动节点需要 direction（up/down）或整数 index。", "E_INVALID_ARGS")
                target_idx = max(0, min(target_idx, len(parent_list) - 1))
                item = parent_list.pop(pidx)
                parent_list.insert(target_idx, item)
            elif kind == "add_node":
                new_node = op.get("node") if isinstance(op.get("node"), dict) else None
                if new_node is None:
                    return _fail("新增节点需要提供 node 对象。", "E_INVALID_ARGS")
                nn = copy.deepcopy(new_node)
                ntype = str(nn.get("type") or "")
                if ntype not in flow_protocol.NODE_TYPES:
                    return _fail(f"不支持的节点类型：{ntype[:30]}", "E_INVALID_NODE_TYPE")
                for dk in list(nn.keys()):
                    if str(dk).startswith("_"):
                        nn.pop(dk, None)
                nid = str(nn.get("id") or "")[:64]
                if not nid or nid in existing_ids:
                    nid = "n_" + uuid.uuid4().hex[:8]
                    while nid in existing_ids:
                        nid = "n_" + uuid.uuid4().hex[:8]
                    nn["id"] = nid
                existing_ids.add(nid)
                nn.setdefault("enabled", True)
                nn.setdefault("name", {"condition": "条件判断", "loop": "循环执行", "set_var": "设置变量", "transform": "数据转换", "subflow": "调用子流程", "sequence": "步骤序列", "step": "步骤"}.get(ntype, "节点"))
                if ntype == "condition":
                    if "when" not in nn:
                        nn["when"] = nn.get("condition") if nn.get("condition") is not None else {"kind": "expr", "expr": "True"}
                    nn.setdefault("then", [])
                    nn.setdefault("else", [])
                elif ntype == "loop":
                    nn.setdefault("body", nn.pop("children", []))
                    nn.setdefault("mode", "for_each")
                    if nn.get("mode") == "for_each":
                        nn.setdefault("source", "${params.batch_items}")
                    elif nn.get("mode") == "repeat":
                        nn.setdefault("count", 3)
                    elif nn.get("mode") == "while":
                        nn.setdefault("condition", {"kind": "expr", "expr": "False"})
                    nn.setdefault("max_iterations", 100)
                    nn.setdefault("item_var", "item")
                elif ntype == "sequence":
                    nn.setdefault("children", [])
                elif ntype == "set_var":
                    nn.setdefault("var", "my_var")
                    nn.setdefault("value", "")
                elif ntype == "transform":
                    nn.setdefault("op", "to_text")
                    nn.setdefault("input", "${item}")
                    nn.setdefault("args", {})
                elif ntype == "subflow":
                    nn.setdefault("flow_id", str(nn.get("flow_id") or flow_id))
                    nn.setdefault("params", {})

                parent_id = str(op.get("parent_id") or "")
                child_key = str(op.get("child_key") or "")
                insert_index = op.get("index") if type(op.get("index")) is int else -1
                target_list: list | None = None
                if not parent_id:
                    target_list = cand.setdefault("steps", [])
                else:
                    pnode, _ppl, _ppi, _p = flow_protocol.find_node(cand, parent_id)
                    if pnode is None:
                        return _fail(f"父节点 {parent_id} 不存在。", "E_NODE_NOT_FOUND")
                    allowed_keys = []
                    if pnode.get("type") == "condition":
                        allowed_keys = ["then", "else"]
                    elif pnode.get("type") == "sequence":
                        allowed_keys = ["children"]
                    elif pnode.get("type") == "loop":
                        allowed_keys = ["body", "children"]
                    ck = child_key if child_key in allowed_keys else (allowed_keys[0] if allowed_keys else None)
                    if ck:
                        if ck == "body" and not isinstance(pnode.get("body"), list) and isinstance(pnode.get("children"), list):
                            target_list = pnode["children"]
                        else:
                            target_list = pnode.setdefault(ck, [])
                if target_list is None:
                    return _fail("目标位置不是可容纳子节点的容器。", "E_INVALID_ARGS")
                if 0 <= insert_index <= len(target_list):
                    target_list.insert(insert_index, nn)
                else:
                    target_list.append(nn)
            elif kind == "set_param_defs":
                if not isinstance(op.get("parameters"), dict):
                    return _fail("参数定义 parameters 必须是 JSON 对象。", "E_INVALID_ARGS")
                pdefs = op.get("parameters")
                if len(pdefs) > 64:
                    return _fail("流程参数数量不能超过 64 个。", "E_INVALID_ARGS")
                new_props: dict[str, Any] = {}
                new_ui: dict[str, Any] = {}
                req_list: list[str] = []
                old_props = (cand.get("inputs_schema") or {}).get("properties") or {}
                for pname, raw in pdefs.items():
                    pname_s = str(pname).strip()
                    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,40}", pname_s) or not isinstance(raw, dict):
                        return _fail(f"参数名不合法：{pname_s[:30]}（请用英文字母/数字/下划线且字母或下划线开头）", "E_INVALID_ARGS")
                    sensitive = bool(raw.get("sensitive"))
                    ptype = str(raw.get("type") or (old_props.get(pname_s) or {}).get("type") or "string")
                    if ptype not in ("string", "integer", "number", "boolean", "array", "object"):
                        return _fail(f"参数 {pname_s} 的类型 {ptype} 不受支持。", "E_INVALID_ARGS")
                    prop: dict[str, Any] = {"type": ptype, "description": str(raw.get("label") or pname_s)[:120]}
                    if sensitive:
                        prop["sensitive"] = True
                    if isinstance(raw.get("enum"), list) and raw.get("enum"):
                        prop["enum"] = copy.deepcopy(raw["enum"])[:100]
                    if "items" in raw and isinstance(raw["items"], dict):
                        prop["items"] = copy.deepcopy(raw["items"])
                    if not sensitive and "default" in raw and raw["default"] is not None:
                        prop["default"] = copy.deepcopy(raw["default"])
                    new_props[pname_s] = prop
                    new_ui[pname_s] = {"label": str(raw.get("label") or pname_s)[:60], "ui": str(raw.get("ui") or "")[:30] or "text"}
                    if raw.get("required") is True:
                        req_list.append(pname_s)
                cand["inputs_schema"] = {"type": "object", "properties": new_props, "required": req_list, "additionalProperties": False}
                cand["param_ui"] = new_ui
            elif kind == "set_healing_policy":
                hp = cand.get("healing_policy") if isinstance(cand.get("healing_policy"), dict) else {}
                hp = dict(hp)
                if "ai_enabled" in op:
                    if type(op["ai_enabled"]) is not bool:
                        return _fail("ai_enabled 必须是布尔值。", "E_INVALID_ARGS")
                    hp["ai_enabled"] = op["ai_enabled"]
                if "local_enabled" in op:
                    if type(op["local_enabled"]) is not bool:
                        return _fail("local_enabled 必须是布尔值。", "E_INVALID_ARGS")
                    hp["local_enabled"] = op["local_enabled"]
                hp["local_enabled"] = hp.get("local_enabled", True) is not False
                hp["ai_enabled"] = bool(hp.get("ai_enabled"))
                cand["healing_policy"] = hp
            else:
                return _fail(f"不支持的编辑操作类型：{kind[:30]}", "E_INVALID_ARGS")

        saved_res: dict[str, Any] | None = None
        program_changed = bool(ops)
        if program_changed:
            for k in ("flow_id", "version", "revision", "parent_revision", "created_at", "updated_at", "runnable", "blocking_issues"):
                cand.pop(k, None)
            cand["flow_id"] = flow_id
            saved_res = fm.store.save_version(
                flow_id, cand, change_note=change_note, source="flow_center_edit", registry=fm.registry,
            )
            if not saved_res.get("ok"):
                return {**saved_res, "errors": saved_res.get("errors") or [], "say": f"未保存：{'; '.join(saved_res.get('errors') or [saved_res.get('error', '')])[:220]}"}

        if meta_patch or triggers_patch is not None:
            kw: dict[str, Any] = {}
            if meta_patch:
                for mk in ("title", "description", "favorite", "category", "tags", "archived"):
                    if mk in meta_patch:
                        kw[mk] = meta_patch[mk]
                if "is_tool" in meta_patch and type(meta_patch["is_tool"]) is bool:
                    kw["is_tool"] = meta_patch["is_tool"]
            if triggers_patch is not None:
                kw["triggers"] = [str(t)[:60] for t in triggers_patch[:20] if isinstance(t, str)]
            mr = fm.store.update_meta(flow_id, **kw)
            if not mr.get("ok"):
                return {**mr, "program_saved_version": (saved_res or {}).get("version"),
                        "error": f"流程属性未更新：{mr.get('error')}", "say": str(mr.get("error") or "属性更新失败")}

        after = fm.store.get(flow_id)
        if fm.last_saved_flow_id == flow_id or fm.last_saved_flow_id == "":
            fm.last_saved_flow_id = flow_id
        return {
            "ok": True, "flow_id": flow_id, "version": after.get("version"),
            "revision": after.get("revision"), "runnable": after.get("runnable"),
            "blocking_issues": list(after.get("blocking_issues") or []),
            "version_bumped": program_changed, "parameters": flow_protocol.list_input_params(after),
            "warnings": (saved_res or {}).get("warnings") or [],
            "say": (f"已保存为新版本 v{after.get('version')}（历史版本完整保留）。" if program_changed else "已更新流程属性与口令设置（未改动程序步骤，版本号不变）。"),
            "flow": _strip_heavy_b64(after),
        }

    @_api_guard
    def flow_convert_batch(self, flow_id="", options=None):
        if type(flow_id) is not str:
            return _fail("流程 ID 格式不正确。", "E_INVALID_ARGS")
        opts, err = _parse_json_obj(options, label="批量转换选项")
        if opts is None:
            return _fail(err, "E_INVALID_ARGS")
        fm = self._flow_mgr()
        if flow_id:
            opts["flow_id"] = flow_id
        r = fm.convert_last_to_batch(opts)
        return _strip_heavy_b64(r)

    @_api_guard
    def flow_make_tool(self, flow_id="", options=None):
        if type(flow_id) is not str:
            return _fail("流程 ID 格式不正确。", "E_INVALID_ARGS")
        opts, err = _parse_json_obj(options, label="工具选项")
        if opts is None:
            return _fail(err, "E_INVALID_ARGS")
        fm = self._flow_mgr()
        if flow_id:
            opts["flow_id"] = flow_id
        r = fm.make_automation_tool(opts)
        return _strip_heavy_b64(r)

    @_api_guard
    def flow_delete(self, flow_id):
        if type(flow_id) is not str or not flow_id:
            return _fail("缺少流程 ID。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        if fm.is_running() and getattr(fm, "_active_flow_id", "") == flow_id:
            return _fail("该流程正在运行中，请先停止运行后再删除。", "E_FLOW_BUSY")
        r = fm.store.delete(flow_id)
        if r.get("ok"):
            # Remove dynamic flow_tool_* registration for this flow if present.
            try:
                reg = fm.registry
                dead = [k for k, v in getattr(reg, "_tools", {}).items() if v is not None and str(getattr(v, "name", "")).startswith("flow_tool_") and flow_id.replace("flow_", "") in str(k)]
                for k in dead:
                    reg._tools.pop(k, None)
            except Exception:
                pass
            r["say"] = f"已删除流程 {flow_id}（历史版本与运行记录已一并清理，其它流程不受影响）。"
        return r

    # ---------------------------------------------------------- preview & run (tickets)
    @_api_guard
    def flow_preview(self, flow_id, params=None, version=None):
        # Executed inside native_bridge._START_METHODS while holding self.lock (RLock).
        with self.lock:
            if self._closing:
                return _fail("助手正在关闭。", "E_CLOSED")
            self._script_review = None
            if self._settings_locked() or self.state.get("script_generating"):
                return _fail("请先结束当前任务、录音或确认后再预览流程。")
            parsed_params, err = _parse_json_obj(params, label="运行参数")
            if parsed_params is None:
                return _fail(err, "E_INVALID_ARGS")
            if type(flow_id) is not str or not flow_id:
                return _fail("缺少流程 ID。", "E_INVALID_ARGS")
            fm = self._flow_mgr()
            vnum = version if (type(version) is int and version >= 1) else None
            flow_doc = fm.store.get(flow_id, version=vnum)
            if flow_doc is None:
                return _fail("未找到该流程（或指定历史版本不存在）。", "E_FLOW_NOT_FOUND")

            # Fresh preview = fresh consent window (same as agent_plan_preview).
            self.agent.stop.reset()
            self._flow_review = None

            vrep = flow_protocol.validate_flow(flow_doc, registry=fm.registry)
            norm_params = flow_runtime.normalize_array_param_inputs(flow_doc.get("inputs_schema") or {}, parsed_params)
            pv_params = flow_protocol.validate_params(flow_doc.get("inputs_schema") or {}, norm_params, partial=False)

            runnable_flag = bool(vrep.get("runnable")) and bool(flow_doc.get("runnable", True)) and not (flow_doc.get("blocking_issues") or vrep.get("blocking_issues"))
            blocking = list(dict.fromkeys(list(flow_doc.get("blocking_issues") or []) + list(vrep.get("blocking_issues") or [])))
            can_run = bool(runnable_flag and vrep.get("ok") and pv_params.get("ok"))

            preview_info = {
                "flow_id": flow_id, "title": str(flow_doc.get("title") or "")[:120],
                "version": flow_doc.get("version"), "revision": flow_doc.get("revision"),
                "runnable": runnable_flag, "blocking_issues": blocking,
                "errors": list(vrep.get("errors") or []), "warnings": list(vrep.get("warnings") or []),
                "param_errors": list(pv_params.get("errors") or []), "missing_params": list(pv_params.get("missing") or []),
                "node_count": int(vrep.get("node_count") or 0),
                "tree": _compact_tree(flow_doc.get("steps") or []),
                "parameters": flow_protocol.list_input_params(flow_doc),
            }
            if not can_run:
                return {
                    "ok": True, "runnable": False, "review_id": None, "preview": preview_info,
                    "reasons": blocking + list(vrep.get("errors") or []) + list(pv_params.get("errors") or []),
                }

            effective = pv_params.get("values") or {}
            review_id = secrets.token_hex(16)
            self._flow_review = {
                "review_id": review_id, "flow_id": flow_id, "version": flow_doc.get("version"),
                "revision": flow_doc.get("revision"), "values_hash": _hash_json(effective),
                "deadline": time.monotonic() + 300.0,
            }
            return {"ok": True, "runnable": True, "review_id": review_id, "expires_in_sec": 300, "preview": preview_info}

    @_api_guard
    def flow_run(self, flow_id, params=None, review_id=None, options=None):
        # Executed inside native_bridge._START_METHODS while holding self.lock (RLock).
        with self.lock:
            if type(flow_id) is not str or not flow_id:
                return _fail("缺少流程 ID。", "E_INVALID_ARGS")
            opts, err = _parse_json_obj(options, label="运行选项")
            if opts is None:
                return _fail(err, "E_INVALID_ARGS")

            if review_id is not None:
                # Ticket-authorized run: NEVER reset stop. A stop after preview must outlive Play.
                if type(review_id) is not str or len(review_id) != 32:
                    return _fail("预览凭证格式不正确，请重新点击「预览确认」。", "E_INVALID_REVIEW")
                if self._closing or self.agent.stop.event.is_set():
                    self._flow_review = None
                    return _fail("预览之后已触发停止，本次流程不会执行任何步骤。请重新点击「预览确认」。", "E_CANCELLED")
                ticket = self._flow_review
                if not isinstance(ticket, dict) or ticket.get("review_id") != review_id:
                    return _fail("预览凭证无效或已被更新/消费，请重新点击「预览确认」。", "E_INVALID_REVIEW")
                # Atomically consume ticket first so a failed attempt can never replay twice.
                self._flow_review = None
                if time.monotonic() > float(ticket.get("deadline") or 0):
                    return _fail("预览凭证已超过 5 分钟有效期，请重新点击「预览确认」。", "E_REVIEW_EXPIRED")
                if ticket.get("flow_id") != flow_id:
                    return _fail("预览凭证与要运行的流程不匹配，请重新预览。", "E_INVALID_REVIEW")
                fm = self._flow_mgr()
                cur_doc = fm.store.get(flow_id)
                if cur_doc is None:
                    return _fail("流程不存在或已被删除。", "E_FLOW_NOT_FOUND")
                if cur_doc.get("version") != ticket.get("version") or cur_doc.get("revision") != ticket.get("revision"):
                    return _fail("预览后流程内容或版本发生了变化，为安全起见请重新预览确认后再运行。", "E_REVIEW_STALE")
                parsed_params, perr = _parse_json_obj(params, label="运行参数")
                if parsed_params is None:
                    return _fail(perr, "E_INVALID_ARGS")
                norm = flow_runtime.normalize_array_param_inputs(cur_doc.get("inputs_schema") or {}, parsed_params)
                pv = flow_protocol.validate_params(cur_doc.get("inputs_schema") or {}, norm, partial=False)
                if not pv.get("ok") or _hash_json(pv.get("values") or {}) != ticket.get("values_hash"):
                    return _fail("提交运行的参数与预览时不一致（或参数不合法），请重新点击「预览确认」。", "E_INVALID_REVIEW")
                if self._closing or self.agent.stop.event.is_set():
                    return _fail("预览已停止，未执行任何步骤。", "E_CANCELLED")
                if self.state.get("busy"):
                    return _fail("当前有其它任务正在执行，本次流程未启动。请稍后重新预览运行。", "E_BUSY")
                if opts.get("dry_run") is True:
                    return _fail("预览票据用于正式运行；如需预演检查请直接点击「预演检查」。", "E_INVALID_REVIEW")
                self._script_review = None
                return self._start_flow_async_locked(flow_id, pv.get("values") or {}, options=opts, trigger="preview_ticket")

            # Direct run (explicit user click on Direct Run / Dry-run / Debug buttons).
            if self._closing or self.state.get("busy") or self.state.get("phase") == "confirm":
                return _fail("上一条任务或确认还在进行中，请先完成或停止后再运行流程。", "E_BUSY")
            if self.state.get("voice_recording") or self.state.get("voice_busy") or self.state.get("voice_test_active"):
                return _fail("正在录音或识别语音，请先结束后再运行流程。", "E_BUSY")
            parsed_params, perr = _parse_json_obj(params, label="运行参数")
            if parsed_params is None:
                return _fail(perr, "E_INVALID_ARGS")
            self._script_review = None
            self._flow_review = None
            self.agent.stop.reset()
            trig = "dry_run" if opts.get("dry_run") is True else ("debug" if (opts.get("debug") or opts.get("step_mode")) else "manual")
            return self._start_flow_async_locked(flow_id, parsed_params, options=opts, trigger=trig)

    # ---------------------------------------------------------- debug & status
    @_api_guard
    def flow_debug_control(self, action, value=None):
        if type(action) is not str:
            return _fail("调试动作必须是字符串。", "E_INVALID_ARGS")
        act = action.strip().lower()
        if act not in ("step", "continue", "run_to_breakpoint", "pause", "resume", "stop", "add_breakpoint", "remove_breakpoint"):
            return _fail(f"不支持的调试动作：{act[:20]}", "E_INVALID_ARGS")
        fm = self._flow_mgr_existing()
        if fm is None:
            return _fail("当前没有正在运行的流程。", "E_DEBUG_NOT_RUNNING")
        if act == "run_to_breakpoint":
            act = "continue"
        return fm.debug_control(act, value)

    @_api_guard
    def flow_debug_state(self, flow_id="", run_id=""):
        if type(flow_id) is not str or type(run_id) is not str:
            return _fail("流程或运行 ID 格式不正确。", "E_INVALID_ARGS")
        fm = self._flow_mgr_existing()
        if fm is None:
            with self.lock:
                return {"ok": True, "active": False, "ui_busy": bool(self.state.get("busy")), "ui_phase": self.state.get("phase"), "controller": {"status": "idle"}}
        out = fm.debug_state(flow_id, run_id)
        with self.lock:
            out["ui_busy"] = bool(self.state.get("busy"))
            out["ui_phase"] = self.state.get("phase")
            out["ui_status"] = self.state.get("status")
        return _strip_heavy_b64(out)

    # ---------------------------------------------------------- versions & runs
    @_api_guard
    def flow_versions(self, flow_id):
        if type(flow_id) is not str or not flow_id:
            return _fail("缺少流程 ID。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        return fm.store.list_versions(flow_id)

    @_api_guard
    def flow_version_detail(self, flow_id, version, compare_from=None):
        if type(flow_id) is not str or type(version) is not int or version < 1:
            return _fail("版本参数必须是正整数。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        flow = fm.store.get(flow_id, version=version)
        if flow is None:
            return _fail(f"版本 v{version} 不存在。", "E_VERSION_NOT_FOUND")
        diff = None
        if type(compare_from) is int and compare_from >= 1 and compare_from != version:
            diff = fm.store.diff_versions(flow_id, compare_from, version)
        return {
            "ok": True, "version": version, "flow": _strip_heavy_b64(flow),
            "parameters": flow_protocol.list_input_params(flow),
            "tree": _compact_tree(flow.get("steps") or []), "diff": _strip_heavy_b64(diff),
        }

    @_api_guard
    def flow_rollback(self, flow_id, version):
        if type(flow_id) is not str or type(version) is not int or version < 1:
            return _fail("回滚目标版本必须是正整数。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        r = fm.store.rollback_to_version(flow_id, version, registry=fm.registry)
        if r.get("ok"):
            r["say"] = f"已回滚到 v{version} 的内容（保存为新版本 v{r.get('version')}，全部历史版本继续保留）。"
        return _strip_heavy_b64(r)

    @_api_guard
    def flow_runs(self, flow_id=None, limit=50, offset=0, status=None):
        if flow_id is not None and type(flow_id) is not str:
            return _fail("流程 ID 格式不正确。", "E_INVALID_ARGS")
        lim = max(1, min(int(limit) if type(limit) in (int, float) and not isinstance(limit, bool) else 50, 200))
        off = max(0, int(offset) if type(offset) in (int, float) and not isinstance(offset, bool) else 0)
        st = str(status)[:20] if isinstance(status, str) and status else None
        fm = self._flow_mgr()
        r = fm.store.list_runs(flow_id or None, limit=lim, offset=off, status=st)
        if r.get("ok") and flow_id:
            r["stats"] = fm.store.stats(flow_id)
        return _strip_heavy_b64(r)

    @_api_guard
    def flow_run_detail(self, flow_id, run_id):
        if type(flow_id) is not str or type(run_id) is not str or not run_id:
            return _fail("缺少流程或运行 ID。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        rec = fm.store.get_run(flow_id, run_id)
        if rec is None:
            return _fail("未找到该次运行记录。", "E_RUN_NOT_FOUND")
        return {"ok": True, "run": _strip_heavy_b64(rec)}

    # ---------------------------------------------------------- import / export
    @_api_guard
    def flow_export(self, flow_id, options=None):
        if type(flow_id) is not str or not flow_id:
            return _fail("缺少流程 ID。", "E_INVALID_ARGS")
        opts, err = _parse_json_obj(options, label="导出选项")
        if opts is None:
            return _fail(err, "E_INVALID_ARGS")
        target_dir = opts.get("target_dir")
        if target_dir is not None and type(target_dir) is not str:
            return _fail("导出目录必须是字符串路径。", "E_INVALID_ARGS")
        if isinstance(target_dir, str) and len(target_dir) > 500:
            return _fail("导出目录路径过长。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        return fm.store.export_flow(
            flow_id,
            target_dir=(target_dir.strip() or None) if isinstance(target_dir, str) else None,
            include_versions=(opts.get("include_versions") is True),
            include_runs=(opts.get("include_runs") is True),
        )

    @_api_guard
    def flow_import(self, source, options=None):
        if isinstance(source, str) and len(source.encode("utf-8", errors="ignore")) > 3_000_000:
            return _fail("导入文件超过 3 MiB 上限，请精简后重试。", "E_IMPORT_TOO_LARGE")
        opts, err = _parse_json_obj(options, label="导入选项")
        if opts is None:
            return _fail(err, "E_INVALID_ARGS")
        if source is None:
            return _fail("未收到要导入的文件内容。", "E_INVALID_ARGS")
        if not isinstance(source, (str, dict)):
            return _fail("导入内容必须是 JSON 文本、文件路径或对象。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        r = fm.store.import_flow(source, registry=fm.registry, include_history=(opts.get("include_history") is not False))
        if r.get("ok"):
            r["say"] = (f"已成功导入为新流程「{r.get('title') or ''}」（新 ID {r.get('flow_id')}，不会覆盖任何已有流程）。"
                        + (" 出于安全考虑，导出文件中的触发口令未自动启用，请在确认后手动添加。" if r.get("triggers_cleared") else ""))
        return _strip_heavy_b64(r)

    # ---------------------------------------------------------- schedules (explicit opt-in only)
    @_api_guard
    def flow_set_schedule(self, flow_id, payload):
        if type(flow_id) is not str or not flow_id:
            return _fail("缺少流程 ID。", "E_INVALID_ARGS")
        p, err = _parse_json_obj(payload, label="定时配置")
        if p is None:
            return _fail(err, "E_INVALID_ARGS")
        if "enabled" in p and type(p["enabled"]) is not bool:
            return _fail("定时计划的 enabled 必须是布尔值 true/false。", "E_INVALID_ARGS")
        if "interval_min" in p and p["interval_min"] is not None and type(p["interval_min"]) is not int:
            return _fail("间隔分钟数 interval_min 必须是整数（5–1440）。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        body = dict(p)
        body["flow_id"] = flow_id
        return fm.set_schedule(body)

    @_api_guard
    def flow_schedule_enable(self, schedule_id, enabled):
        if type(schedule_id) is not str or not schedule_id or type(enabled) is not bool:
            return _fail("计划 ID 或启用状态格式不正确（enabled 必须为布尔值）。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        r = fm.store.set_schedule_enabled(schedule_id, enabled)
        if r.get("ok") and enabled:
            fm.ensure_scheduler()
        return r

    @_api_guard
    def flow_delete_schedule(self, schedule_id):
        if type(schedule_id) is not str or not schedule_id:
            return _fail("缺少计划 ID。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        return fm.store.delete_schedule(schedule_id)

    @_api_guard
    def flow_schedules(self, flow_id=None):
        if flow_id is not None and type(flow_id) is not str:
            return _fail("流程 ID 格式不正确。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        return fm.store.list_schedules(flow_id or None)

    # ---------------------------------------------------------- self-healing config & suggestions
    @_api_guard
    def flow_healing_config(self):
        # Pure config read — no FlowStore directory creation.
        fm = self._flow_mgr_existing()
        if fm is not None:
            return fm.get_healing_config()
        hc = self.cfg.get("flow_healing") if isinstance(self.cfg.get("flow_healing"), dict) else {}
        m = self.cfg.get("model") or {}
        route = str(m.get("route") or "local")
        has_endpoint = bool(str(m.get("model") or "").strip()) and (route != "cloud" or bool(m.get("api_key")))
        return {
            "ok": True, "local_enabled": hc.get("local_enabled") is not False,
            "ai_enabled": bool(hc.get("ai_enabled")), "default_ai_enabled": False,
            "model_route": route, "model_name": str(m.get("model") or "")[:80], "model_ready": has_endpoint,
            "notice": "AI 修复建议默认关闭，开启后也只发送脱敏候选列表（不发截图、不发密码值），修复建议必须本地实跑验证通过，且由你确认后才会另存为新版本。",
        }

    @_api_guard
    def flow_set_healing_config(self, options):
        if not isinstance(options, dict) or not options:
            return _fail("请提供要修改的自愈开关（local_enabled / ai_enabled）。", "E_INVALID_ARGS")
        fm = self._flow_mgr()

        def _persist(hc: dict[str, Any]) -> bool:
            trial = copy.deepcopy(self.cfg)
            trial["flow_healing"] = dict(hc)
            config_mod.save_config(trial, self.config_path)
            return True

        r = fm.set_healing_config(options, persist_fn=_persist)
        if r.get("ok") and r.get("ai_enabled") is False and r.get("local_enabled") is not None:
            pass
        return r

    @_api_guard
    def flow_healing_suggestions(self, flow_id=None, status=None):
        if flow_id is not None and type(flow_id) is not str:
            return _fail("流程 ID 格式不正确。", "E_INVALID_ARGS")
        if status is not None and type(status) is not str:
            return _fail("状态过滤格式不正确。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        st = status.strip()[:30] if isinstance(status, str) and status.strip() else None
        return _strip_heavy_b64(fm.store.list_heal_suggestions(flow_id or None, status=st))

    @_api_guard
    def flow_apply_healing(self, flow_id, suggestion_or_payload):
        if type(flow_id) is not str or not flow_id:
            return _fail("缺少流程 ID。", "E_INVALID_ARGS")
        fm = self._flow_mgr()
        if isinstance(suggestion_or_payload, str):
            sid = suggestion_or_payload.strip()
            if not sid:
                return _fail("缺少自愈建议 ID。", "E_INVALID_ARGS")
            sug_list = fm.store.list_heal_suggestions(flow_id).get("suggestions") or []
            sug = next((s for s in sug_list if str(s.get("suggestion_id") or "") == sid), None)
            if sug is None:
                return _fail("未找到该自愈建议。", "E_SUGGESTION_NOT_FOUND")
            if sug.get("status") == "applied":
                return _fail("该自愈建议已保存到新版本，无需重复应用。", "E_ALREADY_APPLIED")
            payload = {
                "suggestion_id": sid,
                "node_id": str(sug.get("node_id") or ""),
            "verified_in_run": sug.get("verified_in_run"),
                "new_locator_patch": sug.get("new_locator_patch") or sug.get("locator_patch"),
                "args_patch": sug.get("args_patch") if isinstance(sug.get("args_patch"), dict) else {},
                "change_note": f"应用{'AI' if sug.get('ai') or sug.get('source') in ('ai_heal', 'ai') else '本地'}修复建议 {sid}",
                "source": "ai_heal" if (sug.get("ai") or sug.get("source") in ("ai_heal", "ai")) else "self_heal_local",
            }
            # Some engine healing events store patch nested; support both flat & nested shapes.
            if not payload["new_locator_patch"] and isinstance(sug.get("patch"), dict):
                payload["new_locator_patch"] = sug["patch"].get("locator") or sug["patch"].get("new_locator_patch")
                payload["args_patch"] = sug["patch"].get("args_patch") or payload["args_patch"]
            return fm.apply_healing(flow_id, payload)
        p, err = _parse_json_obj(suggestion_or_payload, label="修复应用参数")
        if p is None:
            return _fail(err, "E_INVALID_ARGS")
        return fm.apply_healing(flow_id, p)
