"""Session-level Agent Core runtime shared across turns of one DesktopAgent / DesktopWebApi.

Responsibilities:
- Own persistent TaskContext, static ToolRegistry (cached across turns for observation cache hits),
  EnvironmentObserver (with a zero-launch browser probe), ToolPlanStore and ToolPlanner.
- Resolve contextual follow-ups ("打开刚才那个", "不是这个，是旁边那个", "把这些整理成表格",
  "刚才的内容不要了，重新来", "把刚刚完成的过程保存下来", "继续上一步") from real session state.
- Execute normal goals through AgentLoop + ToolPlanner with safety confirmation and environment checks.
- Provide thread-safe pause / resume / cancel / steer and compact public_state for GUI polling.
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
import re
import threading
import time
import uuid
from typing import Any, Callable

from agent_loop import AgentLoop, EnvironmentObserver, _redacted_args_dict
from agent_planner import ToolPlanner, extract_paths, extract_phrases, extract_urls
from agent_tools import build_tool_registry
from task_context import TaskContext, safe_label
from token_optimizer import CacheStore
from tool_registry import ToolContext, validate_json, SchemaError
from tool_plan_store import ToolPlanStore

_EXPLICIT_PREFIX_RE = re.compile(r"^\s*(?:智能体|智能任务|智能模式|agent)\s*[：:]\s*", re.I)

_CTX_OPEN_LAST_RE = re.compile(r"(?:打开|再看一下|再看看|重新打开|重新访问).{0,6}(?:刚才|刚刚|上次).{0,3}那个|(?:刚才|刚刚|上次)那个.{0,4}(?:再打开|打开)")
_CTX_NEIGHBOR_RE = re.compile(r"(?:旁边|右边|右侧|左边|左侧|上边|上面|下边|下面)那个|不是(?:这个|它|那个)[，,]?\s*是.{0,4}(?:旁边|右边|左边)")
_CTX_TABLE_RE = re.compile(r"(?:把这些|把这些数据|把这些内容|把刚才这些)?(?:都)?(?:整理|汇总|做成|导出|转成|生成)(?:成|为)?(?:一个)?(?:Excel|excel|表格)(?:文件)?[。！!]?$")
_CTX_ROLLBACK_RE = re.compile(r"刚才.{0,10}不要了.{0,6}重新来|不要了[，,]\s*重新来|刚才的内容不要了|撤销刚才|回滚刚才")
_CTX_SAVE_TRACE_RE = re.compile(r"把(?:刚刚|刚才)(?:完成|做完|执行)的(?:过程|操作|步骤)?保存下来|把刚刚完成的过程保存下来|保存刚才的过程")
_CTX_CONTINUE_RE = re.compile(r"^\s*(?:继续上一步|接着上一步|继续刚才|接着刚才)[。！!]?\s*$")

# Phase 4: concise, verifiable progress phrases for the UI activity timeline.
# Only whitelisted output fields are read; raw arguments, file text and model
# reasoning never enter this summary.
_BRIEF_PATH_KEYS = ("path", "output_path", "file_path", "written_path", "saved_path",
                    "output_file", "target_path", "saved_file", "dst_path")
_BRIEF_COUNT_KEYS = (("rows_written", "行"), ("rows_added", "行"), ("added_rows", "行"),
                     ("appended_rows", "行"), ("row_count", "行"), ("matched", "项"),
                     ("count", "项"), ("total", "项"), ("pages", "页"),
                     ("paragraphs", "段"), ("files", "个文件"), ("entries", "项"))


def _activity_brief(output: Any) -> str:
    if not isinstance(output, dict):
        return ""
    for key in _BRIEF_PATH_KEYS:
        val = output.get(key)
        if isinstance(val, str) and val.strip() and ("\\" in val or "/" in val):
            name = os.path.basename(val.replace("\\", "/").rstrip("/"))
            if name:
                return name[:48]
    rows = output.get("rows")
    if isinstance(rows, (list, tuple)) and rows:
        return f"{len(rows)} 条数据"
    for key, unit in _BRIEF_COUNT_KEYS:
        val = output.get(key)
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val < 0 or int(val) != val:
            continue
        n = int(val)
        if n == 0 and key in ("pages", "paragraphs"):
            continue
        if key in ("matched", "count", "total", "entries"):
            return f"{n} 项"
        return f"{n} {unit}"
    for key in ("items", "entries", "files", "records", "links", "tables"):
        val = output.get(key)
        if isinstance(val, (list, tuple)) and val:
            return f"{len(val)} 项结果"
    title = output.get("title") or output.get("page_title")
    if isinstance(title, str) and title.strip():
        return " ".join(title.split())[:36]
    url = output.get("url")
    if isinstance(url, str) and url.strip():
        m = re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://([^/]+)", url.strip())
        if m:
            return m.group(1)[:36]
    return ""


def strip_agent_prefix(text: str) -> tuple[str, bool]:
    s = str(text or "").strip()
    m = _EXPLICIT_PREFIX_RE.match(s)
    if m:
        return s[m.end():].strip(), True
    return s, False


def should_use_agent_core(text: str, api_state: dict[str, Any] | None, cfg: dict[str, Any] | None,
                          runtime: "AgentSessionRuntime | None" = None) -> bool:
    """Conservative router so all phase-1 routes & 1,079 legacy tests remain untouched."""
    acfg = ((cfg or {}).get("agent_core") or {}) if isinstance(cfg, dict) else {}
    if acfg.get("enabled") is False:
        return False
    raw = str(text or "").strip()
    if not raw:
        return False
    body, explicit = strip_agent_prefix(raw)
    if explicit:
        return bool(body)

    # Contextual follow-ups only fire when THIS session has accumulated real agent context.
    if runtime is not None and runtime.has_active_context():
        if _CTX_OPEN_LAST_RE.search(body) and runtime.context.last_entity(("url", "file", "dir", "window", "tab")):
            return True
        if _CTX_NEIGHBOR_RE.search(body) and runtime.has_siblings():
            return True
        if _CTX_TABLE_RE.search(body) and len(body) <= 40 and (runtime.context.get_slot("last_table") or runtime.context.get_slot("last_tables_series") or runtime.context.get_slot("last_text")):
            return True
        if _CTX_ROLLBACK_RE.search(body) and runtime.context.turns:
            return True
        if _CTX_SAVE_TRACE_RE.search(body):
            return True
        if _CTX_CONTINUE_RE.search(body):
            return True

    # Explicit save-trace command is unambiguous even if no trace exists yet (returns honest "nothing to save").
    if _CTX_SAVE_TRACE_RE.search(body) and len(body) <= 30:
        return True

    # Unambiguous domain tasks NOT handled by legacy keyword router and NOT matching any legacy fast predicates.
    try:
        import app_launch
        import quick_intents
        import page_export
        import browser_tab
        import browser_scroll
        import browser_reviews
        import product_batch
        import wechat_command
        import router as legacy_router
        if (app_launch.parse_command(body) or quick_intents.reply(body) or page_export.parse_command(body)
                or page_export.heading_request(body) or page_export.collection_clarification(body)
                or browser_tab.mentions(body) or browser_scroll.mentions(body) or browser_reviews.mentions(body)
                or product_batch.mentions(body) or product_batch.parse_command(body)
                or wechat_command.parse_active_session(body) or legacy_router.dictation_text(body) is not None):
            return False
    except Exception:
        return False

    # Non-overlapping document/data-file domains (.pdf/.xlsx/.csv explicit paths)
    paths = extract_paths(body)
    has_doc_data_file = any(os.path.splitext(p)[1].lower() in (".pdf", ".xlsx", ".csv") for p in paths)
    if has_doc_data_file and any(w in body for w in ("提取", "读取", "统计", "筛选", "排序", "整理", "汇总", "导出", "生成表格", "表格")):
        # Only when we didn't come from a long-task mock expectation for legacy inputs (file domains are new)
        return True
    # Multiple explicit http(s) URLs in one command (cross-tab task) when not a single site alias
    urls = extract_urls(body)
    if len(urls) >= 2 and any(w in body for w in ("打开", "提取", "标签")):
        return True
    return False


# --------------------------------------------------------------------------- Session Runtime

class AgentSessionRuntime:
    def __init__(self, agent: Any = None, *, cfg: dict[str, Any] | None = None, data_dir: str | None = None,
                 confirm_cb: Callable[[dict[str, Any]], bool] | None = None,
                 external_stop: Callable[[], bool] | None = None,
                 phase_cb: Callable[[str, str], None] | None = None,
                 status_cb: Callable[[str], None] | None = None):
        self.agent = agent
        self.cfg = cfg if cfg is not None else getattr(agent, "cfg", {}) or {}
        if data_dir:
            self.data_dir = str(data_dir)
        elif agent is not None and hasattr(agent, "paths") and agent.paths.get("root"):
            self.data_dir = str(agent.paths["root"])
        else:
            self.data_dir = str(self.cfg.get("data_dir") or os.path.join(os.path.expanduser("~"), ".dictascript"))
        Path(self.data_dir).mkdir(parents=True, exist_ok=True)

        self.context = TaskContext(session_id="sess_" + uuid.uuid4().hex[:8])
        self.context.set_slot("_data_dir", self.data_dir)
        self.context.set_slot("_runtime_ref", self)
        self.cache = CacheStore(max_entries=512, default_ttl=2.0)
        self.registry = build_tool_registry(self.cfg, self.data_dir, cache=self.cache)
        self.planner = ToolPlanner(self.registry, self.cfg)
        self.plans = ToolPlanStore(self.data_dir)
        self.observer = EnvironmentObserver(probes={"browser": _safe_browser_probe}, screen_enabled=False)

        self.default_confirm = confirm_cb
        self.external_stop = external_stop or self._default_external_stop
        self.phase_cb = phase_cb
        self.status_cb = status_cb

        self._run_guard = threading.Lock()  # non-blocking mutual exclusion for active turns
        self._meta_lock = threading.RLock()
        self._running = False
        self._current_tool = ""
        self._current_phase = "idle"
        self._current_detail = ""
        self._turn_started = 0.0
        self._last_verified: bool | None = None
        self._last_summary: dict[str, Any] = {}
        self._external_plan_results: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ state helpers

    def _default_external_stop(self) -> bool:
        ag = self.agent
        if ag is not None and hasattr(ag, "stop"):
            ev = getattr(ag.stop, "event", None)
            if ev is not None:
                return bool(ev.is_set())
        return False

    def has_active_context(self) -> bool:
        c = self.context
        return bool(c.entity_stack or c.turns or c.get_slot("last_table") or c.get_slot("last_text") or c.pending_plan)

    def has_siblings(self) -> bool:
        with self.context.lock:
            keys = list(self.context.sibling_sets.keys())
        return bool(keys)

    def public_state(self) -> dict[str, Any]:
        with self._meta_lock:
            phase = self._current_phase
            tool = self._current_tool
            running = self._running
            detail = self._current_detail
            started = self._turn_started
        cstate = self.context.state
        can_save = any(t.get("ok") and t.get("verified") and t.get("steps") and not t.get("rolled_back") for t in self.context.turns[-3:])
        elapsed = int((time.monotonic() - started) * 1000) if running and started else 0
        return {
            "running": bool(running),
            "state": cstate,
            "phase": phase if running else (cstate if cstate in ("paused",) else "complete" if running is False and cstate == "completed" else phase),
            "current_tool": safe_label(tool, 40),
            "current_detail": safe_label(detail, 80),
            "recent_steps": self._recent_steps(),
            "elapsed_ms": max(0, min(elapsed, 3600000)),
            "last_verified": self._last_verified,
            "steps_done": int(self.context.counters.get("verified_steps") or 0),
            "model_calls": int(self.context.counters.get("model_calls") or 0),
            "cache_hits": int(self.context.counters.get("cache_hits") or 0),
            "can_save_trace": bool(can_save),
        }

    def _recent_steps(self, limit: int = 8) -> list[dict[str, Any]]:
        """Sanitized summary of the last turn's real, already-executed tool steps."""
        try:
            journal = self.context.flow_journal_snapshot(limit=80)
        except Exception:
            return []
        if not journal:
            return []
        last_turn = str(journal[-1].get("turn_id") or "")
        items = [x for x in journal if str(x.get("turn_id") or "") == last_turn] if last_turn else journal
        out: list[dict[str, Any]] = []
        for item in items[-max(1, min(int(limit or 8), 12)):]:
            tool = re.sub(r"[^a-z_]", "", str(item.get("tool") or ""))[:40]
            if not tool:
                continue
            try:
                elapsed = int(float(item.get("elapsed_ms") or 0))
            except Exception:
                elapsed = 0
            out.append({
                "seq": int(item.get("seq") or 0),
                "tool": tool,
                "ok": bool(item.get("ok")),
                "verified": bool(item.get("verified")),
                "elapsed_ms": max(0, min(elapsed, 3600000)),
                "brief": _activity_brief(item.get("output")),
            })
        return out

    def _note_tool(self, tool: str) -> None:
        with self._meta_lock:
            self._current_tool = re.sub(r"[^a-z_]", "", str(tool or ""))[:40]

    # ------------------------------------------------------------------ in-flight controls

    def pause(self) -> dict[str, Any]:
        ok = self.context.pause()
        with self._meta_lock:
            self._current_phase = "paused"
        return {"ok": bool(ok), "state": self.context.state, "say": "已暂停，当前步骤安全检查点停住，不再继续后续动作。" if ok else "当前没有正在运行的智能任务可暂停。"}

    def resume(self) -> dict[str, Any]:
        ok = self.context.resume()
        with self._meta_lock:
            self._current_phase = "think"
        return {"ok": bool(ok), "state": self.context.state, "say": "已继续执行。" if ok else "当前没有处于暂停状态的智能任务。"}

    def cancel(self) -> dict[str, Any]:
        changed = self.context.cancel()
        try:
            self.plans.revoke_all()
        except Exception:
            pass
        return {"ok": True, "changed": bool(changed), "state": self.context.state, "say": "已发送取消指令，正在停止并退出剩余步骤。"}

    def steer(self, text: str, *, resume_if_paused: bool = False) -> dict[str, Any]:
        r = self.context.enqueue_user_input(str(text or ""), kind="steer")
        if resume_if_paused and self.context.state == "paused":
            self.context.resume()
        return {**r, "say": "已收到追加/纠正要求，会在下一个安全检查点纳入执行。" if r.get("ok") else r.get("error")}

    # ------------------------------------------------------------------ main entry

    def run_turn(self, instruction: str, *, confirm_cb=None, dry_run: bool = False,
                 initial_steps: list[dict[str, Any]] | None = None, goal_checks: list | None = None,
                 max_steps: int | None = None) -> dict[str, Any]:
        goal_raw = str(instruction or "").strip()
        goal, _explicit = strip_agent_prefix(goal_raw)
        if not goal:
            return {"ok": False, "verified": False, "goal_verified": False, "route": "agent_core",
                    "error_code": "E_EMPTY_GOAL", "say": "智能体目标为空。", "executed": 0, "execution": {"unverified": False}}
        if not self._run_guard.acquire(blocking=False):
            return {"ok": False, "verified": False, "goal_verified": False, "route": "agent_core",
                    "error_code": "E_ALREADY_RUNNING", "say": "已有智能体任务正在执行。", "executed": 0, "execution": {"unverified": False}}
        t0 = time.monotonic()
        explicit_fixed = initial_steps is not None
        try:
            with self._meta_lock:
                self._running = True
                self._current_phase = "observe"
                self._current_tool = ""
                self._current_detail = "正在观察环境"
                self._turn_started = time.monotonic()
            eff_confirm = confirm_cb or self.default_confirm
            run_goal = goal
            for _attempt in range(3):
                ctx_res = self._try_contextual(run_goal, confirm_cb=eff_confirm, dry_run=dry_run)
                if ctx_res is not None:
                    rerun_goal = ctx_res.pop("_rerun_goal", None)
                    if rerun_goal and _attempt < 2:
                        run_goal = str(rerun_goal)
                        continue
                    ctx_res.setdefault("route", "agent_core")
                    ctx_res.setdefault("executed", 0)
                    ctx_res.setdefault("execution", {"unverified": not ctx_res.get("goal_verified")})
                    self._last_verified = bool(ctx_res.get("verified"))
                    return ctx_res

                plan: dict[str, Any] = {}
                cur_initial = initial_steps
                cur_checks = goal_checks
                if cur_initial is None or _attempt > 0:
                    plan = self.planner.build_initial_plan(run_goal, self.context)
                    cur_initial = plan.get("steps") or []
                    cur_checks = (plan.get("goal_checks") if cur_checks is None else cur_checks)

                loop = self._make_loop(eff_confirm)
                with self._meta_lock:
                    self._current_phase = "think"
                res = loop.run(
                    run_goal, context=self.context, planner=self.planner,
                    initial_steps=cur_initial, goal_checks=cur_checks, dry_run=dry_run,
                    run_id="AC" + uuid.uuid4().hex[:8], max_steps=max_steps,
                    fixed_queue=(explicit_fixed and _attempt == 0),
                    table_only=plan.get('table_only') is True,
                )
                self._annotate_step_args_visibility(res)
                self._last_verified = bool(res.get("verified"))
                return res
        except Exception as exc:
            return {
                "ok": False, "verified": False, "goal_verified": False, "cancelled": False,
                "route": "agent_core", "error_code": "E_RUNTIME_ERROR",
                "say": f"智能体执行遇到异常（{type(exc).__name__}），已安全中止，未自动重试副作用。",
                "error": f"智能体执行遇到异常（{type(exc).__name__}）", "executed": 0,
                "execution": {"results": [], "unverified": False},
            }
        finally:
            with self._meta_lock:
                self._running = False
                self._current_phase = "complete"
                self._current_tool = ""
                self._current_detail = ""
            self._run_guard.release()

    def _annotate_step_args_visibility(self, res: dict[str, Any]) -> None:
        try:
            turn = self.context.current_turn or {}
            step_args = {s.get("tool") + ":" + str(s.get("ts")): s.get("args") for s in turn.get("steps") or []}
            for r in (res.get("agent") or {}).get("steps") or []:
                k = r.get("tool") + ":" + str(r.get("ts"))
                if k in step_args:
                    r["args"] = step_args[k]
        except Exception:
            pass

    def _make_loop(self, confirm_cb=None, *, replay_phase_cb=None) -> AgentLoop:
        def _phase(name: str, detail: str):
            with self._meta_lock:
                self._current_phase = name
                self._current_detail = safe_label(detail, 80)
                if name == "complete":
                    self._current_tool = ""
            if self.phase_cb is not None:
                try:
                    self.phase_cb(name, detail)
                except Exception:
                    pass
            if self.status_cb is not None and name in ("act", "verify", "recover"):
                try:
                    self.status_cb(detail or name)
                except Exception:
                    pass

        def _on_steer(txt: str, _ctx: TaskContext):
            # Also drain handled inside AgentLoop; pass None here so AgentLoop's built-in user_steer feedback handles it.
            return None

        # Track current_tool on act phase via wrapper: phase_cb receives detail; extract tool from loop via observer?
        loop = AgentLoop(
            self.registry, self.cfg, observer=self.observer,
            confirm=confirm_cb or self.default_confirm,
            external_stop=self.external_stop, phase_cb=_phase,
            on_steer=self._handle_steer_for_loop, data_dir=self.data_dir,
        )
        loop.tool_hook = self._note_tool
        return loop

    def _handle_steer_for_loop(self, txt: str, ctx: TaskContext):
        """Convert a concrete mid-run append/correction into verified local steps for the next queue slot."""
        try:
            sub = self.planner.build_initial_plan(str(txt or "").strip(), ctx)
            if sub.get("recognized") and sub.get("steps"):
                return {"steps": list(sub["steps"])}
        except Exception:
            return None
        return None

    # ------------------------------------------------------------------ contextual reference resolution

    def _try_contextual(self, goal: str, *, confirm_cb, dry_run: bool) -> dict[str, Any] | None:
        s = goal.strip()
        # A. Save last completed process as parameterized ToolPlan
        if _CTX_SAVE_TRACE_RE.search(s):
            return self.save_last_process()

        # B. Rollback ("刚才的内容不要了，重新来")
        if _CTX_ROLLBACK_RE.search(s):
            tctx = ToolContext(stop_check=lambda: self.context.is_cancelled(), task_ctx=self.context, cfg=self.cfg, data_dir=self.data_dir)
            rb = self.context.rollback_last_turn(ctx=tctx)
            if not rb.get("ok") and rb.get("error_code") == "E_NOTHING_TO_UNDO":
                return self._simple_ctx_result(False, False, rb.get("detail") or "没有找到可撤销的上一次改动。", code="E_NOTHING_TO_UNDO")
            ok_clean = bool(rb.get("ok")) and not bool(rb.get("partial"))
            detail = str(rb.get("detail") or "")
            irr = rb.get("irreversible_not_undone") or []
            say = f"回滚已执行并核实磁盘状态（撤销 {rb.get('rolled_back', 0)} 项）。" if ok_clean else (
                f"{detail}" + (f" 不可自动撤销项：{'、'.join(str(x)[:40] for x in irr[:3])}" if irr else "")
            )
            new_goal = ""
            m = re.search(r"(?:重新来[，,]?\s*|重新执行[，,]?\s*)(.+)$", s)
            if m:
                cand = m.group(1).strip()
                if len(cand) >= 4 and cand not in ("重新来",):
                    new_goal = cand
            self.context.begin_turn("刚才的内容不要了，重新来")
            self.context.set_phase("verify", "回滚核验")
            self.context.finish_turn(ok=ok_clean, verified=ok_clean, cancelled=False, say=say)
            self.context.current_turn["rolled_back"] = True
            out = self._simple_ctx_result(ok_clean, ok_clean, say, code="" if ok_clean else "E_ROLLBACK_PARTIAL",
                                          extra={"rollback": rb, "executed": int(rb.get("rolled_back") or 0)})
            if new_goal:
                out["_rerun_goal"] = new_goal
            return out

        # C. "把这些整理成表格"
        if _CTX_TABLE_RE.search(s) and len(s) <= 42 and not extract_urls(s):
            tbl = self._gather_table_context(s)
            if tbl is None:
                return self._simple_ctx_result(False, False, "当前会话里还没有可整理成表格的数据，请先让我提取网页表格、列出文件或读取数据。", code="E_NO_TABLE_DATA")
            paths = extract_paths(s)
            out_path = next((p for p in paths if p.lower().endswith(".xlsx")), None)
            if not out_path:
                export_dir = Path(self.data_dir) / "exports"
                export_dir.mkdir(parents=True, exist_ok=True)
                out_path = str(export_dir / f"整理表格_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:4]}.xlsx")
            steps = [{"tool": "office_sheet_write", "arguments": {"path": out_path, "columns": tbl["columns"], "rows": tbl["rows"]}}]
            checks = [{"name": "table_written_and_verified", "fn": self._make_table_goal_check(out_path, len(tbl["rows"]), tbl["columns"])}]
            return self._run_small_plan(
                s, steps, checks, confirm_cb=confirm_cb, dry_run=dry_run,
                summary_ok=f"已把内容整理成表格并写入 {out_path}（{len(tbl['rows'])} 行），独立重开核对一致。")

        # D. "不是这个，是旁边那个" (neighbor correction)
        if _CTX_NEIGHBOR_RE.search(s) and not extract_urls(s):
            direction = "next"
            if re.search(r"右边|右侧", s) or ("右" in s and "旁边" not in s):
                direction = "right"
            elif re.search(r"左边|左侧", s) or ("左" in s and "旁边" not in s):
                direction = "left"
            elif re.search(r"上面|上边|上方", s):
                direction = "up"
            elif re.search(r"下面|下边|下方", s):
                direction = "down"
            cur = self.context.last_entity(("url", "file", "dir", "window", "tab", "element"))
            kinds = (cur["kind"],) if cur else None
            target = self.context.neighbor_entity(direction, kinds=kinds)
            if target is None:
                return self._simple_ctx_result(False, False, "没有找到相邻的下一个目标（可能已经在边缘或还没有同级列表），没有乱点。", code="E_NO_NEIGHBOR")
            return self._execute_entity_action(target, s, confirm_cb=confirm_cb, dry_run=dry_run, verb=self._preferred_verb())

        # E. "打开刚才那个"
        if _CTX_OPEN_LAST_RE.search(s) and not extract_urls(s):
            ent = self.context.last_entity(("url", "file", "dir", "window", "tab"))
            if ent is None:
                return self._simple_ctx_result(False, False, "还没有记住“刚才那个”指的是什么，请直接告诉我名称、路径或网址。", code="E_NO_CONTEXT_ENTITY")
            return self._execute_entity_action(ent, s, confirm_cb=confirm_cb, dry_run=dry_run, verb="open")

        # F. "继续上一步"
        if _CTX_CONTINUE_RE.search(s):
            if self.context.state == "paused":
                r = self.resume()
                return self._simple_ctx_result(True, True, r["say"])
            steps, checks = self._continuation_steps()
            if not steps:
                return self._simple_ctx_result(True, True, "上一步计划已全部完成并核实，没有剩余步骤需要继续执行。")
            return self._run_small_plan(s, steps, checks, confirm_cb=confirm_cb, dry_run=dry_run, summary_ok="已从中断点继续完成剩余步骤并核实。")

        return None

    def save_last_process(self, title: str | None = None) -> dict[str, Any]:
        trace = self.context.export_trace_plan(self.registry, title=title or f"刚才的过程 {time.strftime('%H:%M:%S')}")
        if not trace.get("ok"):
            return self._simple_ctx_result(False, False, trace.get("error") or "没有可保存的步骤。", code="E_NO_TRACE")
        saved = self.plans.save(trace, self.registry, title=title)
        if not saved.get("ok"):
            return self._simple_ctx_result(False, False, saved.get("error") or "保存失败。", code="E_SAVE_PLAN")
        if not saved.get("runnable"):
            reasons = "；".join(saved.get("reasons") or [])[:160]
            return self._simple_ctx_result(True, True,
                f"已保存刚才的过程（ID：{saved['id']}），但其中部分步骤按安全规则不可自动回放：{reasons}。该脚本只可查看、不可自动回放。",
                extra={"tool_script": saved, "can_replay": False, "plan_id": saved["id"]})
        return self._simple_ctx_result(True, True,
            f"已把刚刚完成的过程保存为工具脚本（ID：{saved['id']}，{saved['step_count']} 步，{saved['parameter_count']} 个可调参数）。回放需先预览确认，全程不再调用模型。",
            extra={"tool_script": saved, "can_replay": True, "plan_id": saved["id"]})

    def _preferred_verb(self) -> str:
        last_turns = self.context.turns[-3:]
        for t in reversed(last_turns):
            inst = str(t.get("instruction") or "")
            if "点击" in inst or "按下" in inst:
                return "click"
            if any(w in inst for w in ("提取", "读取", "读")) and not ("打开" in inst and not any(w in inst for w in ("提取", "读"))):
                return "read"
            if "打开" in inst:
                return "open"
        return "open"

    def _execute_entity_action(self, ent: dict[str, Any], goal: str, *, confirm_cb, dry_run: bool, verb: str) -> dict[str, Any]:
        kind = ent.get("kind")
        ref = ent.get("ref")
        label = str(ent.get("label") or "")
        steps: list[dict[str, Any]] = []
        checks: list[dict[str, Any]] = []

        if kind == "tab" and isinstance(ref, dict) and ref.get("target_id"):
            tid = ref["target_id"]
            steps = [{"tool": "browser_tabs", "arguments": {"action": "switch", "target_id": tid}}]
            checks = [{"name": "tab_active_verified", "fn": lambda c, o, st: (
                bool((c.get_slot("last_tabs_action") or {}).get("current_target_id") == tid), f"当前活动标签={str((c.get_slot('last_tabs_action') or {}).get('current_target_id'))[:12]}")}]
            context_touch = ent
        elif kind == "url":
            url = str(ref or label)
            if verb == "click" and ref and isinstance(ref, dict):
                steps = [{"tool": "browser_click", "arguments": {"ref": ref.get("browser_ref") or ref.get("ref") or label}}]
            else:
                steps = [{"tool": "browser_open", "arguments": {"url": url}}]
            checks = [{"name": "url_entity_opened", "kind": "last_tool_verified", "tools": ["browser_open", "browser_navigate", "browser_click"]}]
        elif kind == "element":
            if isinstance(ref, dict) and ref.get("browser_ref"):
                steps = [{"tool": "browser_click", "arguments": {"ref": ref["browser_ref"]}}]
                checks = [{"name": "el_clicked", "kind": "last_tool_verified", "tools": ["browser_click"]}]
            else:
                hwnd = int(ref.get("hwnd") or 0) if isinstance(ref, dict) else 0
                tname = (str(ref.get("name") or "") or label) if isinstance(ref, dict) else label
                args: dict[str, Any] = {"target_name": tname}
                if hwnd:
                    args["hwnd"] = hwnd
                aid = ref.get("automation_id") if isinstance(ref, dict) else None
                if aid:
                    args["automation_id"] = str(aid)
                steps = [{"tool": "uia_invoke", "arguments": args}]
                baseline = self._window_uia_signature(hwnd) if hwnd else None

                def _uia_effect_check(_c, _o, _st, h=hwnd, b=baseline, ref_hwnd=hwnd):
                    if not h:
                        return False, "缺少窗口句柄"
                    after = self._window_uia_signature(h)
                    changed = (b is not None and after != b and after != "")
                    return changed, "点击后窗口 UIA 文本状态发生真实变化" if changed else f"点击后窗口文本未变化({str(after)[:40]})"
                checks = [{"name": "uia_click_effect_verified", "fn": _uia_effect_check}]
        elif kind == "window" and isinstance(ref, dict) and ref.get("hwnd"):
            hwnd = int(ref["hwnd"])
            steps = [{"tool": "window_focus", "arguments": {"hwnd": hwnd}}]
            checks = [{"name": "fg_hwnd_match", "fn": lambda c, o, st: (
                int((o.observe("check_fg", include_screen=False).get("foreground") or {}).get("hwnd") or 0) == hwnd,
                f"前台窗口 hwnd 核对={hwnd}")}]
        else:
            # file or dir entity
            path = str(ref or label)
            if verb == "read" and os.path.isfile(path) and os.path.splitext(path)[1].lower() in (".txt", ".md", ".json"):
                steps = [{"tool": "files_read", "arguments": {"path": path}}]
                checks = [{"name": "file_read_verified", "kind": "last_tool_verified", "tools": ["files_read"]}]
            elif os.path.isfile(path) and os.path.splitext(path)[1].lower() in (".xlsx", ".csv") and verb == "read":
                tool = "office_sheet_read" if path.lower().endswith(".xlsx") else "data_from_csv"
                steps = [{"tool": tool, "arguments": {"path": path}}]
                checks = [{"name": "table_read_verified", "kind": "last_tool_verified", "tools": [tool]}]
            else:
                steps = [{"tool": "app_open", "arguments": {"target": path}}]
                checks = [{"name": "open_verified", "kind": "last_tool_verified", "tools": ["app_open"]}]

        if dry_run:
            return self._simple_ctx_result(True, True, f"预演：将对 {kind}「{label}」执行 {steps[0]['tool']}。", extra={"planned_steps": steps})
        res = self._run_small_plan(goal, steps, checks, confirm_cb=confirm_cb, dry_run=False,
                                   summary_ok=f"已对「{label}」完成操作并通过环境核实。")
        if res.get("ok") and res.get("goal_verified"):
            # Make the neighbor the new current anchor for subsequent '旁边那个'
            self.context.remember_entity(kind, label, ref=ref, rect=ent.get("rect"),
                                         meta=ent.get("meta"), siblings_key=ent.get("siblings_key"),
                                         sibling_index=ent.get("sibling_index"))
        return res

    def _window_uia_signature(self, hwnd: int) -> str:
        if not hwnd:
            return ""
        try:
            from tool_registry import ToolContext as _TC
            env = self.registry.execute("desktop_observe", {"hwnd": int(hwnd), "include_ocr": False, "max_nodes": 150}, _TC(cfg=self.cfg))
            if not env.get("ok"):
                return ""
            names = [str(e.get("name") or "") for e in ((env.get("data") or {}).get("elements") or []) if e.get("name")]
            return "|".join(sorted(names))[:4000]
        except Exception:
            return ""

    def _gather_table_context(self, goal: str) -> dict[str, Any] | None:
        series = self.context.get_slot("last_tables_series")
        if isinstance(series, list) and series:
            union_cols: list[str] = []
            for item in series:
                for c in item.get("columns") or []:
                    if c not in union_cols:
                        union_cols.append(c)
            rows = []
            for item in series:
                sc = item.get("columns") or []
                label = (item.get("title") or item.get("source") or "")[:40]
                for r in item.get("rows") or []:
                    rmap = dict(zip(sc, r))
                    rows.append([label] + [rmap.get(c) for c in union_cols])
            return {"columns": ["来源页面"] + union_cols, "rows": rows}
        tbl = self.context.get_slot("last_table")
        if isinstance(tbl, dict) and tbl.get("columns") and isinstance(tbl.get("rows"), list):
            return {"columns": list(tbl["columns"]), "rows": copy.deepcopy(tbl["rows"])}
        ent = self.context.last_entity(("table",))
        if ent and isinstance(ent.get("ref"), dict) and ent["ref"].get("columns"):
            return {"columns": list(ent["ref"]["columns"]), "rows": copy.deepcopy(ent["ref"].get("rows") or [])}
        txt = self.context.get_slot("last_text")
        if txt and str(txt).strip():
            lines = [ln.strip() for ln in str(txt).splitlines() if ln.strip()][:2000]
            return {"columns": ["内容"], "rows": [[ln] for ln in lines]} if lines else None
        return None

    def _make_table_goal_check(self, out_path: str, expected_rows: int, expected_cols: list[str]):
        def check(context, observer, steps):
            if not os.path.isfile(out_path):
                return False, "表格文件未生成"
            env = self.registry.execute("office_sheet_read", {"path": out_path}, ToolContext(cfg=self.cfg))
            if not (env.get("ok") and env.get("verified")):
                return False, "表格独立只读回读失败"
            d = env.get("data") or {}
            rc = int(d.get("row_count") or len(d.get("rows") or []))
            cc = list(d.get("columns") or [])
            ok = rc == expected_rows and cc == list(expected_cols)
            return ok, f"回读 {rc} 行 / 列头一致={cc == list(expected_cols)}（期望 {expected_rows} 行）"
        return check

    def _continuation_steps(self) -> tuple[list[dict[str, Any]], list]:
        t = self.context.current_turn
        # Choose latest unfinished turn (with steps or pending plan)
        candidates = [x for x in reversed(self.context.turns) if x.get("steps") or x.get("turn_id")]
        last = candidates[0] if candidates else None
        if last is None:
            return [], []
        done_keys = set()
        for step in last.get("steps") or []:
            if step.get("verified"):
                done_keys.add((step["tool"], self._args_key(step.get("args") or {})))
        # Also avoid re-doing verified steps from immediately preceding turns of same goal
        for t2 in self.context.turns[-3:]:
            for step in t2.get("steps") or []:
                if step.get("verified"):
                    done_keys.add((step["tool"], self._args_key(step.get("args") or {})))

        pending = self.context.pending_plan or []
        steps: list[dict[str, Any]] = []
        for st in pending:
            tool = st.get("tool")
            args = st.get("arguments") if isinstance(st.get("arguments"), dict) else st.get("args") or {}
            if (tool, self._args_key(args)) in done_keys:
                continue
            steps.append({"tool": tool, "arguments": copy.deepcopy(args)})
        if not steps:
            return [], []
        checks = [{"name": "continued_steps_verified", "kind": "min_verified_steps", "count": 1}]
        return steps, checks

    @staticmethod
    def _args_key(args: dict[str, Any]) -> str:
        import json
        return json.dumps(_redacted_args_dict(args), sort_keys=True, ensure_ascii=False, default=str)[:400]

    def _run_small_plan(self, goal: str, steps: list[dict[str, Any]], checks: list | None, *,
                        confirm_cb, dry_run: bool, summary_ok: str) -> dict[str, Any]:
        loop = self._make_loop(confirm_cb)
        res = loop.run(goal, context=self.context, planner=None, initial_steps=steps,
                       goal_checks=checks, dry_run=dry_run, run_id="AC" + uuid.uuid4().hex[:8])
        if res.get("ok") and res.get("goal_verified") and summary_ok:
            res["say"] = summary_ok
        elif not res.get("ok") and res.get("goal_verified") is False and not res.get("say"):
            res["say"] = "计划未全部通过环境验证，已停止。"
        res.setdefault("route", "agent_core")
        return res

    @staticmethod
    def _simple_ctx_result(ok: bool, verified: bool, say: str, *, code: str = "", extra: dict | None = None) -> dict[str, Any]:
        out = {
            "ok": bool(ok), "verified": bool(verified), "goal_verified": bool(verified and ok),
            "cancelled": False, "route": "agent_core", "mode": "context",
            "say": say, "error": "" if ok else say, "error_code": "" if ok else (code or "E_CONTEXT"),
            "executed": 0, "attempted": 0, "actions": [],
            "execution": {"results": [], "unverified": False if ok else False},
            "model_called": False,
        }
        if extra:
            out.update(extra)
        return out

    # ------------------------------------------------------------------ ToolPlan preview / replay API

    def list_plans(self) -> dict[str, Any]:
        return {"ok": True, "plans": self.plans.list()}

    def match_reusable_scripts(self, goal: str, limit: int = 5) -> list[dict[str, Any]]:
        """Rank previously saved ToolPlans and legacy scripts by goal relevance (read-only, never auto-runs)."""
        from token_optimizer import score_items_for_goal
        candidates: list[dict[str, Any]] = []
        try:
            for p in self.plans.list(50):
                candidates.append({"kind": "tool_plan", "id": p["id"], "name": p["title"],
                                   "description": f"{p['title']}（{p['step_count']} 步工具脚本）",
                                   "when_to_use": [p["title"]], "runnable": bool(p.get("runnable")),
                                   "replay_calls_model": False})
        except Exception:
            pass
        ag = self.agent
        paths = getattr(ag, "paths", None) if ag is not None else None
        if isinstance(paths, dict) and paths:
            try:
                import script_library
                for s in script_library.list_scripts(paths)[:50]:
                    nm = str(s.get("name") or s.get("title") or "")
                    candidates.append({"kind": "legacy_script", "id": str(s.get("id") or ""), "name": nm,
                                       "description": nm, "when_to_use": [nm], "runnable": True})
            except Exception:
                pass
        ranked = score_items_for_goal(str(goal or ""), candidates, ("name", "description"), top_k=limit, min_score=0.12)
        return [{k: v for k, v in r.items() if k != "match_score"} | {"score": r["match_score"]} for r in ranked]

    def preview_plan(self, plan_id: str, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.plans.preview(str(plan_id or ""), registry=self.registry, parameters=parameters)

    def replay_plan(self, plan_id: str, review_id: str, *, confirm_cb=None, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._run_guard.acquire(blocking=False):
            return {"ok": False, "error_code": "E_ALREADY_RUNNING", "error": "已有任务正在执行，请稍候。"}
        try:
            with self._meta_lock:
                self._running = True
                self._current_phase = "act"
            loop = self._make_loop(confirm_cb or self.default_confirm)
            res = self.plans.replay(str(plan_id or ""), str(review_id or ""), loop=loop,
                                    context=self.context, confirm_cb=confirm_cb or self.default_confirm,
                                    parameters=parameters, registry=self.registry)
            self._last_verified = bool(res.get("verified"))
            return res
        finally:
            with self._meta_lock:
                self._running = False
                self._current_phase = "complete"
            self._run_guard.release()

    def run_consumed_plan_steps(self, steps: list[dict[str, Any]], title: str, *, confirm_cb=None) -> dict[str, Any]:
        """Execute steps from an already-consumed ticket (bridge worker thread path)."""
        if not self._run_guard.acquire(blocking=False):
            return {"ok": False, "error_code": "E_ALREADY_RUNNING", "error": "已有任务正在执行，请稍候。"}
        try:
            with self._meta_lock:
                self._running = True
                self._current_phase = "act"
            loop = self._make_loop(confirm_cb or self.default_confirm)
            return loop.run_replay(steps, {}, context=self.context, confirm_cb=confirm_cb or self.default_confirm, title=title)
        finally:
            with self._meta_lock:
                self._running = False
                self._current_phase = "complete"
            self._run_guard.release()


# --------------------------------------------------------------------------- Module helpers

def _safe_browser_probe() -> dict[str, Any]:
    """Zero-launch read-only browser probe: NEVER starts a browser for observation."""
    try:
        import tools_browser
        m = tools_browser._MANAGER
        if not m.running():
            return {"running": False}
        tid = m.target_id
        st = m.page_state(tid) if tid else {}
        return {"running": True, "url": st.get("url"), "title": safe_label(st.get("title") or "", 80), "target_id": tid}
    except Exception:
        return {"running": False}


def get_runtime(agent: Any) -> AgentSessionRuntime:
    rt = getattr(agent, "_agent_runtime", None)
    if rt is None or not isinstance(rt, AgentSessionRuntime):
        rt = AgentSessionRuntime(agent)
        setattr(agent, "_agent_runtime", rt)
    return rt
