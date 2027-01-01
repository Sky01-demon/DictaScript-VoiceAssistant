"""Phase 3 unified automation-flow runtime manager.

Bridges FlowStore + FlowEngine + ToolRegistry + session TaskContext journal, providing:
- Save from session (no pre-recording needed, multi-turn / cherry-picked steps, param overrides)
- Natural-language flow commands (save, bind trigger phrase, batch convert, make automation tool)
- Trigger phrase matching (exact normalized phrase + optional inline key=value parameter overrides)
- Registering saved flows as callable tools in the shared Agent `ToolRegistry` (`flow_tool_*`)
- Explicit double-opt-in AI healing suggestions via `model_tool_client` (default OFF: zero model calls)
- Explicitly configured background scheduler (`daily`/`weekly`/`interval`), disabled when not configured.

Security red lines:
- Never calls any model when `flow_healing.ai_enabled` is False (checked in engine, manager, suggester).
- Never bypasses ToolSafetyGate or confirmation callbacks: every step still goes through the engine's
  safety gate and `_hook_confirm` on real UI; sensitive parameters never stored or logged.
"""
from __future__ import annotations

import copy
import json
import os
import queue
import re
import threading
import time
import uuid
from typing import Any, Callable

from task_context import TaskContext
from tool_registry import ToolSpec
import agent_runtime
import model_tool_client
import flow_protocol
import flow_locators
import flow_capture
from flow_store import FlowStore
from flow_engine import FlowEngine, RunController

FLOW_TOOL_PREFIX = "flow_tool_"

_AI_HEAL_TOOL_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "select_heal_candidate",
            "description": "从用户软件当前界面的真实候选控件/元素列表中，选出最符合原目标的一个候选编号（都不像则填 none）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "candidate_cid": {"type": "string", "description": "候选编号（形如 c0, c1），无合适候选填 none"},
                    "reason": {"type": "string", "description": "简短中文原因（不超过60字）"},
                },
                "required": ["candidate_cid"],
                "additionalProperties": False,
            },
        },
    }
]


def _norm_phrase(s: str) -> str:
    t = re.sub(r"\s+", "", str(s or "").strip())
    return t.strip("。！!！?？，,、~～")


def _flow_id_to_tool_name(flow_id: str) -> str:
    suffix = str(flow_id).replace("flow_", "", 1)
    suffix = re.sub(r"[^a-z0-9_]", "_", suffix.lower())[:40] or uuid.uuid4().hex[:10]
    name = f"{FLOW_TOOL_PREFIX}{suffix}"
    return name[:63]


def _guess_category(goal: str) -> str:
    g = str(goal or "")
    if any(w in g for w in ("日报", "周报", "报表", "月报", "汇总", "日报表")):
        return "办公报表"
    if any(w in g for w in ("商品", "网页", "标签", "网址", "链接", "采集", "搜索")):
        return "网页采集"
    if any(w in g for w in ("整理文件", "扩展名", "文件夹", "批量命名")):
        return "文件整理"
    if any(w in g for w in ("PDF", "pdf", "Word", "Excel", "表格")):
        return "文档与表格"
    return "未分类"


# --------------------------------------------------------------------------- Trigger inline params

def parse_inline_param_overrides(tail: str, flow: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Parse trailing `标签=值` / `参数名是值` clauses into typed param overrides."""
    overrides: dict[str, Any] = {}
    unmatched: list[str] = []
    if not tail or not str(tail).strip(" ，,：:;；"):
        return overrides, unmatched
    params_info = {p["name"]: p for p in flow_protocol.list_input_params(flow)}
    label_map: dict[str, str] = {}
    for pname, p in params_info.items():
        lbl = str(p.get("label") or pname)
        label_map[pname] = pname
        label_map[lbl] = pname
        short_lbl = re.split(r"[（(]", lbl)[0].strip()
        if short_lbl:
            label_map.setdefault(short_lbl, pname)

    pairs = re.findall(r"([^\s，,;；=：:]{1,24})\s*(?:=|是|：|:)\s*([^，,;；]+)", str(tail))
    if not pairs and str(tail).strip():
        # Bare tail: if flow has search_keyword or single required param, bind positional tail.
        bare = str(tail).strip(" ，,：:;；。")
        candidates = [k for k, p in params_info.items() if p.get("required")] or list(params_info.keys())
        if "search_keyword" in params_info:
            candidates.insert(0, "search_keyword")
        chosen = candidates[0] if candidates else None
        if chosen and bare:
            overrides[chosen] = _coerce_param_value(bare, params_info[chosen].get("type", "string"))
            return overrides, unmatched
        return overrides, [bare]

    for k_raw, v_raw in pairs[:12]:
        k_clean = str(k_raw).strip()
        val_str = str(v_raw).strip()
        pname = label_map.get(k_clean)
        if not pname:
            # Fuzzy prefix on label prefix
            for lbl, pn in label_map.items():
                if k_clean and (k_clean in lbl or lbl.startswith(k_clean)):
                    pname = pn
                    break
        if not pname:
            unmatched.append(k_clean)
            continue
        overrides[pname] = _coerce_param_value(val_str, params_info[pname].get("type", "string"))
    return overrides, unmatched


def _coerce_param_value(s: str, ptype: Any) -> Any:
    t = ptype if isinstance(ptype, str) else (ptype[0] if isinstance(ptype, list) and ptype else "string")
    s = str(s).strip()
    try:
        if t == "integer":
            return int(float(s)) if re.fullmatch(r"-?\d+(\.0+)?", s) else int(s)
        if t == "number":
            return float(s)
        if t == "boolean":
            return s.lower() not in ("false", "0", "否", "不", "关闭", "no")
        if t == "array":
            return [x.strip() for x in re.split(r"[,，、;；\n]+", s) if x.strip()]
    except (ValueError, TypeError):
        return s
    return s


def normalize_array_param_inputs(inputs_schema: dict[str, Any], params: dict[str, Any] | None) -> dict[str, Any]:
    """Allow array parameters passed as newline/comma-separated text from forms or voice."""
    out = dict(params or {})
    props = (inputs_schema or {}).get("properties") or {}
    for k, sch in props.items():
        if isinstance(sch, dict) and sch.get("type") == "array" and isinstance(out.get(k), str):
            s_txt = out[k].strip()
            if s_txt.startswith("[") and s_txt.endswith("]"):
                try:
                    parsed_arr = json.loads(s_txt)
                    if isinstance(parsed_arr, list):
                        out[k] = parsed_arr
                        continue
                except Exception:
                    pass
            out[k] = [x.strip() for x in re.split(r"[\n\r,，、;；]+", s_txt) if x.strip()]
    return out


# --------------------------------------------------------------------------- Flow Manager

class FlowManager:
    """One per assistant session (or standalone with its own journal TaskContext)."""

    def __init__(self, agent: Any = None, *, registry=None, store=None, cfg: dict[str, Any] | None = None,
                 data_dir: str | None = None, runtime: Any = None,
                 confirm_cb: Callable[[dict[str, Any]], bool] | None = None,
                 external_stop: Callable[[], bool] | None = None):
        self.agent = agent
        self.cfg = cfg if cfg is not None else (getattr(agent, "cfg", None) or {})
        paths_root = None
        if agent is not None and isinstance(getattr(agent, "paths", None), dict):
            paths_root = agent.paths.get("root")
        self.data_dir = str(data_dir or self.cfg.get("data_dir") or paths_root or os.path.join(os.path.expanduser("~"), ".dictascript"))

        if runtime is None and agent is not None:
            try:
                runtime = agent_runtime.get_runtime(agent)
            except Exception:
                runtime = None
        self.runtime = runtime
        self._standalone_ctx = runtime.context if runtime is not None else TaskContext(session_id="flow_mgr")

        if registry is not None:
            self.registry = registry
            self._owns_registry = False
        elif runtime is not None and getattr(runtime, "registry", None) is not None:
            self.registry = runtime.registry
            self._owns_registry = False
        else:
            from agent_tools import build_tool_registry
            self.registry = build_tool_registry()
            self._owns_registry = True

        self.store = store if store is not None else FlowStore(root_dir=os.path.join(self.data_dir, "flows"), data_dir=self.data_dir)
        self.confirm_cb = confirm_cb
        self.external_stop = external_stop or (lambda: bool(agent.stop.event.is_set()) if (agent is not None and hasattr(agent, "stop")) else False)
        self.engine = FlowEngine(
            self.registry, store=self.store, cfg=self.cfg,
            confirm=self._manager_confirm, external_stop=self._combined_stop,
            ai_suggester=self._ai_heal_suggester,
        )

        self._lock = threading.RLock()
        self._local_cancel = threading.Event()
        self._active_ctrl: RunController | None = None
        self._active_worker: threading.Thread | None = None
        self._active_run_id = ""
        self._active_flow_id = ""
        self._run_gen = 0
        self._last_run_summary: dict[str, Any] = {}
        self.last_saved_flow_id = ""
        self._registered_flow_tools: dict[str, str] = {}
        self._scheduler: FlowScheduler | None = None
        self._closed = False

        # Re-expose already-saved automation tools into this session's shared registry.
        try:
            self.sync_flow_tools()
        except Exception:
            pass

    # ------------------------------------------------------------------ journal & basics
    def _combined_stop(self) -> bool:
        if self._closed or self._local_cancel.is_set():
            return True
        try:
            return bool(self.external_stop())
        except Exception:
            return False

    def _manager_confirm(self, payload: dict[str, Any]) -> bool:
        cb = self.confirm_cb
        if cb is None:
            return False
        return cb(payload) is True

    def journal_context(self) -> TaskContext:
        return self.runtime.context if self.runtime is not None else self._standalone_ctx

    def journal_and_turns(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ctx = self.journal_context()
        with ctx.lock:
            raw_j = ctx.flow_journal_snapshot(limit=300)
            j = [x for x in raw_j if isinstance(x, dict)] if isinstance(raw_j, list) else []
            raw_t = getattr(ctx, "turns", None)
            turns = [copy.deepcopy(t) for t in raw_t if isinstance(t, dict)] if isinstance(raw_t, list) else []
            return j, turns

    def is_running(self) -> bool:
        with self._lock:
            w = self._active_worker
            return bool(w is not None and w.is_alive())

    # ------------------------------------------------------------------ save from session
    def save_from_session(self, options: dict[str, Any] | None = None, *, selection: dict[str, Any] | None = None) -> dict[str, Any]:
        options = dict(options or {})
        sel = dict(selection or {})
        for k in ("seq_list", "turn_ids", "last_n_turns", "step_indices", "source_instruction"):
            if options.get(k) is not None:
                sel[k] = options[k]
        # Parse optional natural step selection in command text ("第2到第5步" / "最近两次").
        cmd_text = str(options.get("command_text") or "")
        if cmd_text and not sel:
            m_rng = re.search(r"第\s*(\d+)\s*(?:到|至|-|~)\s*(\d+)\s*步", cmd_text)
            if m_rng:
                a, b = int(m_rng.group(1)), int(m_rng.group(2))
                if 1 <= a <= b <= 200 and b - a < 100:
                    sel["step_indices"] = list(range(a, b + 1))
            else:
                m_turns = re.search(r"最近\s*(\d+)\s*(?:次|轮|次操作)", cmd_text)
                if m_turns and 2 <= int(m_turns.group(1)) <= 10:
                    sel["last_n_turns"] = int(m_turns.group(1))

        j, t = self.journal_and_turns()
        category = str(options.get("category") or "")
        if not category:
            goal = str((sel.get("source_instruction")) or (t[-1].get("instruction") if t else "") or "")
            category = _guess_category(goal)

        res = flow_capture.extract_flow_from_journal(
            j, t, self.registry,
            title=options.get("title"), category=category,
            description=str(options.get("description") or ""),
            is_tool=bool(options.get("is_tool")), selection=sel,
        )
        if not res.get("ok"):
            return {**res, "route": "flow", "flow_action": "save_from_session"}

        flow_doc = res["flow"]
        # Optional user-supplied parameter default overrides at save time.
        pd_over = options.get("param_defaults") if isinstance(options.get("param_defaults"), dict) else None
        if pd_over:
            props = flow_doc["inputs_schema"]["properties"]
            bad = [k for k in pd_over if k not in props]
            if bad:
                return {"ok": False, "error": f"参数覆盖包含未知参数：{', '.join(bad[:5])}", "route": "flow"}
            for k, v in pd_over.items():
                if not props[k].get("sensitive"):
                    props[k]["default"] = copy.deepcopy(v)
            # Validate each property default individually via schema validator.
            try:
                from tool_registry import validate_json, SchemaError
                for k, v in props.items():
                    if not v.get("sensitive") and "default" in v:
                        validate_json(v["default"], {kk: vv for kk, vv in v.items() if kk not in ("sensitive",)})
            except Exception as exc:
                return {"ok": False, "error": f"参数默认值不合法：{exc}", "route": "flow"}

        vrep = flow_protocol.validate_flow(flow_doc, registry=self.registry)
        flow_doc["blocking_issues"] = list(vrep.get("blocking_issues") or [])
        flow_doc["runnable"] = bool(vrep.get("runnable"))
        flow_protocol.finalize_revision(flow_doc)

        saved = self.store.save_new(flow_doc, registry=self.registry)
        if not saved.get("ok"):
            return {**saved, "route": "flow", "flow_action": "save_from_session", "extraction_report": res["extraction_report"]}

        fid = saved["flow_id"]
        self.last_saved_flow_id = fid
        meta_patch: dict[str, Any] = {}
        for mk in ("favorite", "tags", "triggers"):
            if options.get(mk) is not None and options.get(mk) != [] and options.get(mk) != "":
                meta_patch[mk] = options[mk]
        if meta_patch:
            self.store.update_meta(fid, **meta_patch)
        if flow_doc.get("is_tool"):
            self.register_flow_as_tool(fid)

        params_info = flow_protocol.list_input_params(self.store.get(fid) or flow_doc)
        labels = [p["label"] for p in params_info]
        ex = res["extraction_report"]
        removed_n = len(ex.get("removed_attempts") or [])
        dup_n = len(ex.get("removed_duplicates") or [])
        non_rep_n = len(ex.get("non_reusable_critical_steps") or [])

        say_parts = [
            f"已把刚才的操作自动保存为智能脚本「{saved.get('title') or flow_doc['title']}」（{saved['flow_id']}，第 {saved['version']} 版）："
            f"共 {ex.get('kept_verified_count', 0)} 个已验证执行步骤，自动提取 {len(params_info)} 个参数"
            + (f"（{'、'.join(labels[:6])}{'等' if len(labels) > 6 else ''}）。" if labels else "。")
        ]
        if removed_n or dup_n:
            say_parts.append(f"已明确排除 {removed_n} 个失败/未核实尝试" + (f"并合并 {dup_n} 个重复只读观察" if dup_n else "") + "（详情保留在提取报告，未偷偷混入脚本）。")
        if not saved.get("runnable") or non_rep_n:
            say_parts.append("⚠ 注意：流程中存在不可复用关键步骤或阻塞原因（已在流程中保留并标明，绝不偷偷跳过执行剩余步骤），当前暂不可自动回放，请到「流程中心」查看处理。")
        else:
            say_parts.append("可到「脚本库 → 智能流程中心」修改参数、预览运行、设置触发口令或定时执行。")

        return {
            **saved, "title": flow_doc["title"], "parameters": params_info,
            "inputs_schema": flow_doc["inputs_schema"], "extraction_report": ex,
            "say": "".join(say_parts), "flow_action": "save_from_session", "route": "flow",
            "executed": 0, "model_called": False,
        }

    # ------------------------------------------------------------------ trigger binding & matching
    def bind_trigger(self, trigger_phrase: str, flow_id: str | None = None) -> dict[str, Any]:
        target_id = flow_id or self.last_saved_flow_id
        if not target_id or self.store.get(target_id) is None:
            return {
                "ok": False, "route": "flow", "flow_action": "bind_trigger",
                "say": "还没有刚保存的智能脚本可绑定口令。请先说「把刚才的操作保存下来」，再设置触发口令。",
                "error": "尚未找到刚保存的流程", "error_code": "E_NO_RECENT_FLOW",
            }
        phrase = str(trigger_phrase or "").strip(" \t\r\n“”\"「」『』，,。！!")
        cur_triggers = list((self.store.get(target_id) or {}).get("triggers") or [])
        if phrase in cur_triggers:
            flow = self.store.get(target_id)
            return {
                "ok": True, "flow_id": target_id, "trigger": phrase, "route": "flow", "flow_action": "bind_trigger",
                "say": f"触发口令「{phrase}」已经绑定在脚本「{flow['title']}」上了。以后你说「{phrase}」就能运行它。",
            }
        new_list = cur_triggers + ([phrase] if phrase else [])
        r = self.store.update_meta(target_id, triggers=new_list)
        if not r.get("ok"):
            return {**r, "route": "flow", "flow_action": "bind_trigger", "say": f"未能绑定触发口令：{r.get('error')}"}
        flow = self.store.get(target_id)
        params_need = [p["label"] for p in flow_protocol.list_input_params(flow) if p.get("required")]
        extra_tip = (f"该脚本有需运行时提供的参数（{'、'.join(params_need[:4])}），直接说口令时我会先请你补充参数。" if params_need else
                     "你也可以接着用「" + phrase + " 参数名=值」的形式临时改参数。")
        return {
            "ok": True, "flow_id": target_id, "trigger": phrase, "route": "flow", "flow_action": "bind_trigger",
            "say": f"好的！以后你直接说「{phrase}」，我就会运行脚本「{flow['title']}」。涉及写入或敏感步骤时仍会按安全规则向你确认。{extra_tip}",
            "executed": 0, "model_called": False,
        }

    def match_trigger(self, text: str) -> dict[str, Any] | None:
        raw = str(text or "").strip()
        if not raw or len(raw) > 200:
            return None
        norm_in = _norm_phrase(raw)
        try:
            lst = self.store.list_flows(include_archived=False).get("flows") or []
        except Exception:
            return None
        for item in lst:
            for trig in item.get("triggers") or []:
                nt = _norm_phrase(trig)
                if not nt:
                    continue
                if norm_in == nt:
                    return {"flow_id": item["flow_id"], "trigger": trig, "overrides": {}, "unmatched_params": []}
                m = re.fullmatch(r"(?:请|帮我|麻烦)?(?:运行|执行)" + re.escape(nt) + r"[。！!]?", raw)
                if m:
                    return {"flow_id": item["flow_id"], "trigger": trig, "overrides": {}, "unmatched_params": []}
                # Trigger phrase followed by inline parameter clauses, e.g. "生成日报 筛选值=80"
                m_tail = re.match(r"^\s*" + re.escape(str(trig).strip()) + r"[\s，,：:]+(.+)$", raw)
                if m_tail:
                    flow = self.store.get(item["flow_id"])
                    if flow is not None:
                        ov, unmatched = parse_inline_param_overrides(m_tail.group(1), flow)
                        if ov:
                            return {"flow_id": item["flow_id"], "trigger": trig, "overrides": ov, "unmatched_params": unmatched}
        return None

    # ------------------------------------------------------------------ batch & automation tool
    def convert_last_to_batch(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = dict(options or {})
        flow_id = str(options.get("flow_id") or self.last_saved_flow_id or "")
        created_new = False
        if not flow_id or self.store.get(flow_id) is None:
            # Save current session first so batch conversion has a concrete script target.
            sv = self.save_from_session({"title": options.get("title")})
            if not sv.get("ok"):
                return {**sv, "flow_action": "convert_batch"}
            flow_id = sv["flow_id"]
            created_new = True

        flow = self.store.get(flow_id)
        max_iter = int(options.get("max_iterations") or 200)
        cand = flow_capture.to_batch_flow(
            flow, self.registry, target_node_id=options.get("target_node_id"),
            max_iterations=max(1, min(max_iter, 1000)),
        )
        if not cand.get("ok") or "flow" not in cand:
            return {"ok": False, "error": cand.get("error") or "无法转换为批量流程", "route": "flow", "flow_action": "convert_batch", "say": cand.get("error") or "无法转换为批量流程"}

        new_title = str(options.get("title") or flow["title"] + "（批量版）")[:80]
        cand["flow"]["title"] = new_title
        saved = self.store.save_version(
            flow_id, cand["flow"], change_note="改为批量循环执行", source="batch_convert", registry=self.registry,
        )
        if not saved.get("ok"):
            return {**saved, "route": "flow", "flow_action": "convert_batch", "say": f"批量转换保存失败：{saved.get('error')}"}
        self.last_saved_flow_id = flow_id
        params_info = flow_protocol.list_input_params(self.store.get(flow_id))
        say = (
            f"已把脚本「{new_title}」改成批量执行（生成第 {saved['version']} 版，原版本保留可随时回滚）："
            f"新增「批量处理项目列表」（batch_items）参数，每个项目逐个循环处理并自动追加后缀避免覆盖输出文件。"
            + (f" 注意：{saved['blocking_issues'][0]}" if saved.get("blocking_issues") else " 在「流程中心」填入一批文件路径或网址即可批量运行。")
        )
        return {
            **saved, "flow_id": flow_id, "title": new_title, "parameters": params_info,
            "say": say, "route": "flow", "flow_action": "convert_batch", "executed": 0, "model_called": False,
        }

    def make_automation_tool(self, options: dict[str, Any] | None = None) -> dict[str, Any]:
        options = dict(options or {})
        flow_id = str(options.get("flow_id") or "")
        if flow_id and self.store.get(flow_id) is not None:
            flow = self.store.get(flow_id)
            if not flow.get("is_tool"):
                r = self.store.update_meta(flow_id, is_tool=True)
                if not r.get("ok"):
                    return {**r, "route": "flow", "flow_action": "make_tool"}
        else:
            sv = self.save_from_session({
                "title": options.get("title"), "category": options.get("category") or "自动化工具",
                "is_tool": True, "command_text": options.get("command_text") or "",
            })
            if not sv.get("ok"):
                return {**sv, "flow_action": "make_tool"}
            flow_id = sv["flow_id"]
            # Ensure is_tool persisted on program doc if save_new didn't set (save_new persists flow['is_tool']).
            flow = self.store.get(flow_id)
            if flow and not flow.get("is_tool"):
                self.store.update_meta(flow_id, is_tool=True)

        flow = self.store.get(flow_id)
        self.last_saved_flow_id = flow_id
        reg = self.register_flow_as_tool(flow_id)
        params_info = flow_protocol.list_input_params(flow)
        p_labels = [p["label"] for p in params_info]
        say = (
            f"已把任务做成自动化工具「{flow['title']}」（ID {flow_id}，含 {len(params_info)} 个输入参数"
            + (f"：{'、'.join(p_labels[:6])}）。" if p_labels else "）。")
            + f"工具已注册进当前助手的工具库（工具名 `{reg.get('tool_name')}`），以后 AI 处理相关任务时可以把它作为子工具调用；你也可以直接按口令或在「流程中心」填参数运行。"
        )
        return {
            **reg, "flow_id": flow_id, "title": flow["title"], "version": flow["version"],
            "runnable": flow["runnable"], "parameters": params_info,
            "say": say, "route": "flow", "flow_action": "make_tool", "executed": 0, "model_called": False,
        }

    # ------------------------------------------------------------------ natural language commands
    def handle_nl_command(self, text: str, *, allow_save_script_phrase: bool = True) -> dict[str, Any] | None:
        """Recognize Phase 3 flow-management sentences. Returns None for ordinary task commands."""
        s = str(text or "").strip()
        if not s:
            return None
        st = s.rstrip("。！!！")
        compact = re.sub(r"\s+", "", st)

        # 1. Open Flow Center UI
        if compact in ("打开流程中心", "打开智能流程中心", "打开自动化流程中心", "打开脚本流程中心", "流程中心", "智能流程中心", "打开流程管理"):
            return {"ok": True, "route": "flow", "flow_action": "open_flow_center", "open_flow_center": True,
                    "say": "已打开智能流程中心：在这里可以查看、修改参数、单步调试、回放你沉淀下来的自动化脚本。",
                    "executed": 0, "model_called": False}

        # 2. Trigger phrase binding ("以后我说生成日报，就运行这个脚本")
        m_bind = re.match(
            r"^(?:请|帮我)?(?:以后|下次|以后每次)?(?:我说|喊|叫)\s*[“\"「『]?(.{2,30}?)[”\"」』]?\s*[，,]?\s*(?:就|的时候)\s*(?:帮我)?(?:运行|执行|启动|跑)(?:一下)?(?:这个|该|刚才的|刚才那个)?(?:脚本|流程|自动化工具|工具)?$",
            st,
        )
        if not m_bind:
            m_bind = re.match(
                r"^(?:把)?(?:这个|刚才的|刚才那个)?(?:脚本|流程)?的?(?:运行)?(?:触发词|触发口令|触发短语|口令)(?:设为|设置为|改成|设置成|是)(.+)$",
                st,
            )
        if m_bind:
            phrase = str(m_bind.group(1)).strip(" \t\r\n“”\"「」『』，,。！")
            return self.bind_trigger(phrase)

        # 3. Convert to batch ("把刚才的流程改成批量执行")
        if re.fullmatch(r"(?:把)?(?:刚才|刚刚)?的?(?:整个)?(?:流程|任务|脚本)?(?:改成|变为|做成|转为)(?:批量执行|批量处理|批量运行)|把刚才的流程改成批量执行", compact):
            return self.convert_last_to_batch({"flow_id": self.last_saved_flow_id})

        # 4. Make automation tool ("把刚才的任务做成一个自动化工具")
        if re.fullmatch(r"(?:把)?(?:刚才|刚刚)?的?(?:整个)?(?:任务|流程|操作)(?:做成|变成|生成)(?:一个|个)?(?:自动化工具|可复用自动化工具|智能自动化工具)|(?:把)?(?:刚才|刚刚)?的?(?:流程|任务)保存为(?:一个)?自动化工具", compact):
            return self.make_automation_tool({"command_text": s})

        # 5. Save from session phrases (Prompt 3 section 一 & 八)
        # "把刚才的操作保存下来" / "把刚才的整个流程保存下来" / "把刚才的操作保存为脚本" / "把刚才的流程保存为脚本" / "保存刚才的流程"
        is_save_flow_phrase = bool(re.fullmatch(
            r"(?:把|将)(?:刚才|刚刚|这次)的?(?:整个|完整|全部)?(?:操作|流程|过程|任务|步骤|工作)?(?:给)?(?:保存下来|保存为脚本|保存成脚本|存为脚本|保存为流程|做成流程|做成脚本)(?:吧)?"
            r"|(?:请)?保存(?:一下)?(?:刚才|刚刚)的?(?:操作|流程|过程|脚本)"
            r"|(?:把|将)(?:刚才|刚刚)的?(?:操作|流程)保存一下",
            compact,
        ))
        if is_save_flow_phrase:
            j, _t = self.journal_and_turns()
            has_verified = any(x.get("verified") for x in j)
            # Only claim save-script phrase from legacy if agent journal has verified steps;
            # caller decides via `allow_save_script_phrase` when legacy reusable turn exists.
            if "脚本" in compact and not has_verified and not allow_save_script_phrase:
                return None
            if not has_verified:
                # Let legacy handler answer with its standard message if it has a legacy turn; otherwise honest empty message.
                if not allow_save_script_phrase:
                    return None
                return {
                    "ok": False, "route": "flow", "flow_action": "save_from_session",
                    "say": "当前会话里还没有智能体完成并验证的操作步骤可保存。先用「智能体：…」完成一次操作，再说「把刚才的操作保存下来」即可。",
                    "error": "当前会话暂无可保存的智能体步骤", "error_code": "E_NO_SESSION_STEPS", "executed": 0, "model_called": False,
                }
            return self.save_from_session({"command_text": s, "source_instruction": self._latest_goal_from_turns()})

        # 6. Explicit "保存最近多轮/选步保存" natural selection phrase
        if re.fullmatch(r"(?:把)?最近\s*\d+\s*(?:次|轮)(?:操作|步骤)?(?:合并)?保存(?:为脚本|下来)?", compact):
            return self.save_from_session({"command_text": s})

        return None

    def _latest_goal_from_turns(self) -> str:
        _j, t = self.journal_and_turns()
        for turn in reversed(t):
            if not turn.get("cancelled") and not turn.get("rolled_back") and turn.get("instruction"):
                return str(turn.get("instruction"))
        return ""

    # ------------------------------------------------------------------ dynamic flow tool registration
    def register_flow_as_tool(self, flow_id: str, *, version: int | None = None) -> dict[str, Any]:
        flow = self.store.get(flow_id, version=version)
        if flow is None:
            return {"ok": False, "error": "流程不存在，无法注册为工具", "error_code": "E_FLOW_NOT_FOUND"}
        if not flow.get("runnable"):
            return {"ok": False, "error": "流程存在未解除的阻塞问题（runnable=False），不能作为 AI 工具注册。请先解决阻塞步骤。", "error_code": "E_FLOW_NOT_RUNNABLE"}
        tname = _flow_id_to_tool_name(flow["flow_id"])
        inputs_schema = copy.deepcopy(flow.get("inputs_schema") or {"type": "object", "properties": {}})
        # Strip sensitive literal defaults defensively before publishing schema to model/tool catalog.
        for _k, sch in (inputs_schema.get("properties") or {}).items():
            if isinstance(sch, dict) and sch.get("sensitive"):
                sch.pop("default", None)
        risk_rank = {"read": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
        max_risk = "low"
        cats: set[str] = set()
        max_timeout = 120.0
        for node, _p, _pl, _i in flow_protocol.iter_nodes(flow):
            if node.get("type") == "step":
                sp = self.registry.get(str(node.get("tool") or ""))
                if sp is not None:
                    if risk_rank.get(sp.risk_level, 2) > risk_rank.get(max_risk, 1):
                        max_risk = sp.risk_level
                    cats.update(sp.risk_categories or ())
                rt = str(node.get("risk_level") or (sp.risk_level if sp else "low"))
                if risk_rank.get(rt, 1) > risk_rank.get(max_risk, 1):
                    max_risk = rt
                max_timeout += float(node.get("timeout_sec") or 20.0)
        # Include flow's declared risk categories if present on step nodes
        for node, _p, _pl, _i in flow_protocol.iter_nodes(flow):
            if node.get("type") == "step":
                cats.update(node.get("risk_categories") or [])
        cats.discard("permission_control")

        mgr = self

        def _fn(args: dict[str, Any], ctx) -> dict[str, Any]:
            ctrl = RunController(external_stop=lambda: bool(ctx.cancelled()) or mgr._combined_stop(),
                                 pause_hook=getattr(ctx, "_pause_check", None))
            res = mgr.engine.run(
                flow["flow_id"], params=args, controller=ctrl,
                confirm_cb=(ctx.confirm or mgr.confirm_cb), trigger="tool",
                record_history=True, ai_heal_enabled=False,
            )
            outputs_safe = _safe_outputs(res.get("outputs") or {})
            data = {
                "flow_ok": bool(res.get("ok")), "flow_verified": bool(res.get("verified")),
                "executed": int(res.get("executed") or 0), "verified_count": int(res.get("verified_count") or 0),
                "run_id": str(res.get("run_id") or ""), "outputs": outputs_safe,
                "error_code": str(res.get("error_code") or ""),
            }
            ok_flag = bool(res.get("ok") and res.get("verified") and not res.get("cancelled"))
            return {
                "ok": ok_flag, "verified": bool(res.get("verified")) if ok_flag else False,
                "side_effect_committed": bool(data["executed"] or data["verified_count"]) and max_risk != "read",
                "layer": "app_api", "data": data,
                "error_code": "" if ok_flag else (data["error_code"] or "E_FLOW_TOOL_FAILED"),
                "error": "" if ok_flag else str(res.get("say") or res.get("error") or "流程工具未完成")[:240],
            }

        def _verify(args: dict[str, Any], env: dict[str, Any], vctx) -> dict[str, Any]:
            d = env.get("data") if isinstance(env, dict) else {}
            d = d if isinstance(d, dict) else {}
            checks = []
            ok_env = bool(d.get("flow_ok") and d.get("flow_verified"))
            checks.append({"flow_receipt_verified": ok_env})
            out_files_ok = True
            outs = d.get("outputs") if isinstance(d.get("outputs"), dict) else {}
            for k, v in list(outs.items())[:20]:
                if isinstance(v, str) and _looks_like_file_path(v) and os.path.splitext(v)[1].lower() in (".xlsx", ".csv", ".txt", ".pdf", ".json", ".docx", ".md"):
                    exists = os.path.isfile(v)
                    checks.append({"file_exists": exists, "key": k})
                    if not exists:
                        out_files_ok = False
            verified = bool(ok_env and out_files_ok)
            return {"verified": verified, "detail": "流程工具执行回执已核实且声明的输出文件真实存在" if verified else "流程工具输出未通过回执或文件存在性复核", "checks": checks}

        spec = ToolSpec(
            name=tname,
            description=f"已保存的自动化工具「{flow['title']}」（来自用户实际操作沉淀，参数化执行）：{str(flow.get('description') or '')[:140]}",
            parameters=inputs_schema,
            output_schema={
                "type": "object", "required": ["flow_ok", "flow_verified", "executed", "verified_count", "run_id"],
                "properties": {
                    "flow_ok": {"type": "boolean"}, "flow_verified": {"type": "boolean"},
                    "executed": {"type": "integer"}, "verified_count": {"type": "integer"}, "run_id": {"type": "string"},
                },
            },
            when_to_use=(f"当用户目标匹配「{flow['title']}」或其已绑定口令，希望复用已沉淀的确定性自动化流程时",),
            risk_level=max_risk, risk_categories=tuple(sorted(cats)),
            timeout_sec=min(900.0, max(60.0, max_timeout)), verify=_verify,
            recordable=True, replayable=True, parameterizable=True, cacheable=False, idempotent=False,
            fn=_fn, layers=("app_api",), param_hints={p["name"]: p["label"] for p in flow_protocol.list_input_params(flow)},
        )
        self.registry.register(spec, replace=True)
        self._registered_flow_tools[flow["flow_id"]] = tname
        return {"ok": True, "tool_name": tname, "flow_id": flow["flow_id"], "version": flow["version"]}

    def unregister_flow_tool(self, flow_id: str) -> None:
        tname = self._registered_flow_tools.pop(flow_id, None) or _flow_id_to_tool_name(flow_id)
        try:
            with self.registry._lock:
                self.registry._tools.pop(tname, None)
        except Exception:
            pass

    def sync_flow_tools(self) -> dict[str, Any]:
        count = 0
        try:
            items = self.store.list_flows().get("flows") or []
            for it in items[:100]:
                if it.get("is_tool") and it.get("runnable"):
                    r = self.register_flow_as_tool(it["flow_id"])
                    if r.get("ok"):
                        count += 1
        except Exception:
            pass
        return {"ok": True, "registered_count": count}

    def delete_flow(self, flow_id: str) -> dict[str, Any]:
        r = self.store.delete(flow_id)
        if r.get("ok"):
            self.unregister_flow_tool(flow_id)
            if self.last_saved_flow_id == flow_id:
                self.last_saved_flow_id = ""
        return r

    # ------------------------------------------------------------------ synchronous & async runs
    def run_flow(self, flow_id: str, *, params: dict[str, Any] | None = None,
                 confirm_cb=None, trigger: str = "manual", debug: bool = False,
                 step_mode: bool = False, breakpoints: list | None = None,
                 dry_run: bool = False, version: int | None = None,
                 scheduled_occurrence: dict | None = None) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"ok": False, "verified": False, "error_code": "E_CLOSED", "error": "助手正在退出，无法运行流程。", "say": "助手正在退出。"}
            w = self._active_worker
            if w is not None and w.is_alive():
                return {"ok": False, "verified": False, "error_code": "E_FLOW_BUSY", "error": "上一个流程还在运行，请先等待完成或点击停止。", "say": "上一个流程还在运行，请先停止或等待完成。"}
            self._local_cancel.clear()
            ctrl = RunController(step_mode=bool(step_mode), breakpoints=breakpoints or [],
                                 external_stop=self._combined_stop)
            self._run_gen += 1
            gen = self._run_gen
            run_id = "run_" + uuid.uuid4().hex[:12]
            cur_thread = threading.current_thread()
            self._active_worker = cur_thread
            self._active_ctrl = ctrl
            self._active_run_id = run_id
            self._active_flow_id = str(flow_id)
        try:
            flow_doc = self.store.get(flow_id, version=version)
            if flow_doc is None:
                return {"ok": False, "verified": False, "error_code": "E_FLOW_NOT_FOUND", "say": "未找到该流程。", "error": "未找到该流程。"}
            params_clean = normalize_array_param_inputs(flow_doc.get("inputs_schema") or {}, params or {})
            ai_on = bool((self.cfg.get("flow_healing") or {}).get("ai_enabled"))
            # Loading the flow can take time. Revalidate at the handoff to the engine.
            if scheduled_occurrence is not None and not self.store.schedule_is_current(scheduled_occurrence):
                return {"ok": False, "verified": False, "error_code": "E_SCHEDULE_CHANGED"}
            return self.engine.run(
                flow_doc, params=params_clean, controller=ctrl, confirm_cb=confirm_cb or self.confirm_cb,
                trigger=trigger, run_id=run_id, debug=debug or step_mode, step_mode=step_mode,
                breakpoints=breakpoints, dry_run=dry_run, record_history=True,
                ai_heal_enabled=ai_on,
            )
        finally:
            with self._lock:
                if self._run_gen == gen:
                    self._active_ctrl = None
                    self._active_run_id = ""
                    if self._active_worker is cur_thread:
                        self._active_worker = None

    def start_run_async(self, flow_id: str, *, params: dict[str, Any] | None = None,
                        confirm_cb=None, trigger: str = "manual", debug: bool = False,
                        step_mode: bool = False, breakpoints: list | None = None,
                        dry_run: bool = False, version: int | None = None,
                        on_finish: Callable[[dict[str, Any], int], None] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return {"ok": False, "error_code": "E_CLOSED", "error": "助手正在退出，无法启动流程。", "say": "助手正在退出。"}
            w = self._active_worker
            if w is not None and w.is_alive():
                return {"ok": False, "error_code": "E_FLOW_BUSY", "error": "上一个流程还在运行，请先等待完成或点击停止。", "say": "上一个流程还在运行，请先停止或等待完成。"}
            self._local_cancel.clear()
            ctrl = RunController(
                step_mode=bool(step_mode), breakpoints=breakpoints or [],
                external_stop=self._combined_stop,
            )
            self._run_gen += 1
            gen = self._run_gen
            run_id = "run_" + uuid.uuid4().hex[:12]
            self._active_ctrl = ctrl
            self._active_run_id = run_id
            self._active_flow_id = str(flow_id)
            ai_on = bool((self.cfg.get("flow_healing") or {}).get("ai_enabled"))
            flow_doc = self.store.get(flow_id, version=version)
            if flow_doc is None:
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "未找到该流程。", "say": "未找到该流程。"}
            params_clean = normalize_array_param_inputs(flow_doc.get("inputs_schema") or {}, params or {})

            def _work():
                res: dict[str, Any]
                try:
                    res = self.engine.run(
                        flow_doc, params=params_clean, controller=ctrl,
                        confirm_cb=confirm_cb or self.confirm_cb, trigger=trigger,
                        run_id=run_id, debug=debug or step_mode, step_mode=step_mode,
                        breakpoints=breakpoints, dry_run=dry_run, record_history=True,
                        ai_heal_enabled=ai_on,
                    )
                except Exception as exc:
                    res = {"ok": False, "verified": False, "cancelled": bool(ctrl.cancelled()),
                           "error_code": "E_FLOW_INTERNAL", "error": f"流程执行异常：{type(exc).__name__}",
                           "say": f"流程执行异常中止（{type(exc).__name__}），未自动重试。",
                           "run_id": run_id, "flow_id": flow_id, "executed": 0, "verified_count": 0, "outputs": {}}
                summary = {
                    "run_id": res.get("run_id") or run_id, "flow_id": flow_id,
                    "ok": bool(res.get("ok")), "verified": bool(res.get("verified")),
                    "cancelled": bool(res.get("cancelled")), "status": "cancelled" if res.get("cancelled") else "done" if (res.get("ok") and res.get("verified")) else "error",
                    "say": str(res.get("say") or ""), "error": str(res.get("error") or ""),
                    "error_code": str(res.get("error_code") or ""), "executed": int(res.get("executed") or 0),
                    "verified_count": int(res.get("verified_count") or 0), "outputs": _safe_outputs(res.get("outputs") or {}),
                    "model_calls": int(res.get("model_calls") or 0), "debug": bool(debug or step_mode),
                    "dry_run": bool(dry_run), "version": res.get("version") or flow_doc.get("version"),
                    "finished_at": time.time(), "controller": ctrl.snapshot(),
                }
                with self._lock:
                    if self._run_gen == gen:
                        self._active_ctrl = None
                        self._last_run_summary = summary
                if on_finish is not None:
                    try:
                        on_finish(res, gen)
                    except Exception:
                        pass

            t = threading.Thread(target=_work, name="dictascript-flow-run", daemon=True)
            self._active_worker = t
            t.start()
        return {"ok": True, "started": True, "run_id": run_id, "flow_id": flow_id, "version": flow_doc.get("version")}

    def pause_active(self) -> dict[str, Any]:
        with self._lock:
            ctrl = self._active_ctrl
        if ctrl is None:
            return {"ok": False, "error_code": "E_NOT_RUNNING", "error": "当前没有正在运行的流程。"}
        return ctrl.pause() and {"ok": True, "status": "paused"} or {"ok": True, "status": "already_stopped"}

    def resume_active(self) -> dict[str, Any]:
        with self._lock:
            ctrl = self._active_ctrl
        if ctrl is None:
            return {"ok": False, "error_code": "E_NOT_RUNNING", "error": "当前没有已暂停的流程。"}
        return ctrl.resume()

    def stop_active(self) -> dict[str, Any]:
        self._local_cancel.set()
        with self._lock:
            ctrl = self._active_ctrl
        if ctrl is not None:
            ctrl.stop()
            return {"ok": True, "cancelled": True}
        return {"ok": True, "cancelled": False, "detail": "当前无运行中的流程"}

    def debug_control(self, action: str, value: Any = None) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        with self._lock:
            ctrl = self._active_ctrl
        if act in ("step", "continue", "resume"):
            if self.external_stop and self.external_stop():
                return {"ok": False, "error_code": "E_CANCELLED", "error": "全局急停已触发，不能继续运行流程，请重新启动。"}
        if act == "stop":
            return self.stop_active()
        if ctrl is None:
            return {"ok": False, "error_code": "E_DEBUG_NOT_RUNNING", "error": "当前没有正在调试或运行的流程。"}
        if act == "step":
            return {**ctrl.step_once(), "controller": ctrl.snapshot()}
        if act in ("continue", "run_to_breakpoint"):
            return {**ctrl.run_to_breakpoint(), "controller": ctrl.snapshot()}
        if act == "pause":
            return {**ctrl.pause(), "controller": ctrl.snapshot()}
        if act == "resume":
            return {**ctrl.resume(), "controller": ctrl.snapshot()}
        if act == "add_breakpoint":
            return {**ctrl.set_breakpoint(str(value or ""), True), "controller": ctrl.snapshot()}
        if act == "remove_breakpoint":
            return {**ctrl.set_breakpoint(str(value or ""), False), "controller": ctrl.snapshot()}
        return {"ok": False, "error_code": "E_DEBUG_ACTION", "error": f"未知调试控制动作：{act[:20]}"}

    def debug_state(self, flow_id: str = "", run_id: str = "") -> dict[str, Any]:
        with self._lock:
            ctrl = self._active_ctrl
            w = self._active_worker
            running = bool(w is not None and w.is_alive())
            active_id = self._active_run_id
            fid = self._active_flow_id
            last = copy.deepcopy(self._last_run_summary)
        snap = ctrl.snapshot() if ctrl is not None else {"status": "idle" if not running else "running"}
        out = {
            "ok": True, "active": running, "run_id": run_id or active_id or (last.get("run_id") if last else ""),
            "flow_id": flow_id or fid, "controller": snap,
        }
        # Also attach the latest persisted run record so UI sees step-by-step log updates live.
        target_rid = out["run_id"]
        target_fid = out["flow_id"]
        if self.store is not None and target_rid and target_fid:
            try:
                rec = self.store.get_run(target_fid, target_rid)
                if rec:
                    out["run_record"] = {
                        "status": rec.get("status"), "steps_log": (rec.get("steps_log") or [])[-40:],
                        "ok": rec.get("ok"), "verified": rec.get("verified"), "outputs": rec.get("outputs"),
                        "healing_events": rec.get("healing_events") or [],
                    }
            except Exception:
                pass
        if not running and last and (not run_id or last.get("run_id") == run_id):
            out["last_run"] = last
        return out

    # ------------------------------------------------------------------ AI healing config & suggestions
    def get_healing_config(self) -> dict[str, Any]:
        hc = self.cfg.get("flow_healing") or {}
        m = (self.cfg.get("model") or {})
        route = str(m.get("route") or "local")
        has_endpoint = bool(str(m.get("model") or "").strip()) and (route != "cloud" or bool(m.get("api_key")))
        return {
            "ok": True, "local_enabled": hc.get("local_enabled") is not False,
            "ai_enabled": bool(hc.get("ai_enabled")),
            "default_ai_enabled": False,
            "model_route": route, "model_name": str(m.get("model") or "")[:80],
            "model_ready": has_endpoint,
            "notice": "AI 修复建议默认关闭，开启后也只发送脱敏候选列表（不发截图、不发密码值），修复建议必须本地实跑验证通过，且由你确认后才会另存为新版本。",
        }

    def set_healing_config(self, options: dict[str, Any], persist_fn: Callable[[dict[str, Any]], bool] | None = None) -> dict[str, Any]:
        if not isinstance(options, dict):
            return {"ok": False, "error": "参数格式不正确。"}
        cur = dict(self.cfg.get("flow_healing") or {})
        if "local_enabled" in options:
            if type(options["local_enabled"]) is not bool:
                return {"ok": False, "error": "local_enabled 必须是布尔值。"}
            cur["local_enabled"] = options["local_enabled"]
        if "ai_enabled" in options:
            if type(options["ai_enabled"]) is not bool:
                return {"ok": False, "error": "ai_enabled 必须是布尔值。"}
            if options["ai_enabled"] is True:
                hc = self.get_healing_config()
                if not hc.get("model_ready"):
                    return {
                        "ok": False, "error_code": "E_MODEL_NOT_CONFIGURED",
                        "error": "尚未配置可用的模型（缺少模型 ID 或 API Key），无法开启 AI 自愈建议。本地自愈仍然免费且可用。",
                    }
            cur["ai_enabled"] = options["ai_enabled"]
        prev_hc = copy.deepcopy(self.cfg.get("flow_healing") or {})
        self.cfg["flow_healing"] = cur
        if persist_fn is not None:
            try:
                ok_persist = persist_fn(cur)
                if ok_persist is False:
                    raise RuntimeError("persist returned False")
            except Exception as exc:
                self.cfg["flow_healing"] = prev_hc
                return {"ok": False, "error_code": "E_CONFIG_SAVE_FAILED",
                        "error": f"配置写入磁盘失败，已恢复原开关状态（{type(exc).__name__}），未开启。"}
        out = self.get_healing_config()
        out["say"] = ("已开启 AI 修复建议（仍需逐流程开启策略开关才生效，且只给候选编号让模型选）。" if cur.get("ai_enabled")
                      else "AI 修复建议已关闭；后续运行将完全使用本地定位与本地自愈，不调用任何模型。")
        return out

    def _ai_heal_suggester(self, req_payload: dict[str, Any]) -> dict[str, Any]:
        # Triple opt-in guard #3: NEVER call model if user hasn't explicitly enabled AI healing.
        if not bool((self.cfg.get("flow_healing") or {}).get("ai_enabled")):
            return {"model_calls": 0, "model_called": False, "error": "AI 自愈建议未在用户设置中启用，已拒绝调用模型。"}
        candidates = (req_payload.get("candidates") or [])[:30]
        safe_candidates = []
        for c in candidates:
            if not isinstance(c, dict):
                continue
            safe_candidates.append({k: str(v)[:100] if v is not None else "" for k, v in c.items()
                                    if k in ("cid", "kind", "label", "tag", "type", "role", "name", "selector") and v is not None})
        body = {
            "task": "用户保存的自动化流程中有一步找不到原来的界面元素。下面列出了当前软件界面真实存在的候选控件。请只根据候选编号选一个最可能对应的，不确定就填 none。不要编造坐标或代码。",
            "tool": req_payload.get("tool"),
            "original_target": {k: str(v)[:80] for k, v in (req_payload.get("expected_target") or {}).items() if k in ("name", "label", "role", "tag", "type")},
            "candidates": safe_candidates,
        }
        try:
            turn = model_tool_client.request_tool_turn(
                self.cfg,
                system_prompt="你是严谨的界面定位辅助器。只从用户给出的候选编号列表中选择一个编号（candidate_cid），没有把握就填 none。",
                user_prompt=json.dumps(body, ensure_ascii=False),
                tools=_AI_HEAL_TOOL_SCHEMA, tool_choice="auto", role="planner",
                max_tokens=300, timeout_sec=30.0,
            )
            chosen = "none"
            reason = ""
            for tc in turn.calls or []:
                args = tc.arguments if isinstance(tc.arguments, dict) else {}
                if "candidate_cid" in args:
                    chosen = str(args.get("candidate_cid") or "none")[:10]
                    reason = str(args.get("reason") or "")[:120]
                    break
            if chosen == "none":
                txt = str(turn.text or "").strip()
                m = re.search(r"c\d+", txt)
                if m:
                    chosen = m.group(0)
            return {
                "chosen_cid": chosen if chosen.startswith("c") else None,
                "reason": reason or "模型从候选列表中给出选择建议",
                "model_calls": 1, "model_called": True,
                "tokens_reported": bool(turn.tokens_reported),
                "prompt_tokens": turn.prompt_tokens, "completion_tokens": turn.completion_tokens,
            }
        except model_tool_client.ModelUnavailable as exc:
            return {"chosen_cid": None, "reason": f"模型不可用：{str(exc)[:80]}", "model_calls": 0, "model_called": False}
        except Exception as exc:
            return {"chosen_cid": None, "reason": f"模型调用失败（{type(exc).__name__}），未采纳修复建议", "model_calls": 1, "model_called": True}

    # ------------------------------------------------------------------ apply healing to new version
    def apply_healing(self, flow_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply a chosen locator fix to a step and save as a NEW flow version (history preserved)."""
        if not isinstance(payload, dict):
            return {"ok": False, "error": "参数必须是 JSON 对象。"}
        flow = self.store.get(flow_id)
        if flow is None:
            return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在。"}
        node_id = str(payload.get("node_id") or "")
        new_locator = payload.get("new_locator_patch") or payload.get("locator")
        args_patch = payload.get("args_patch") if isinstance(payload.get("args_patch"), dict) else {}
        suggestion_id = str(payload.get("suggestion_id") or "")
        if not isinstance(new_locator, dict) or not new_locator:
            return {"ok": False, "error_code": "E_INVALID_LOCATOR_PATCH", "error": "缺少有效的定位器修改内容（new_locator_patch）。"}

        def _mutate(cur: dict[str, Any]) -> dict[str, Any]:
            found = False
            for n, _p, _pl, _i in flow_protocol.iter_nodes(cur):
                if str(n.get("id")) == node_id and n.get("type") == "step":
                    found = True
                    args = n.get("args") if isinstance(n.get("args"), dict) else {}
                    n["args"] = args
                    n["locator"] = copy.deepcopy(new_locator)
                    if args_patch:
                        allowed_args = args
                        for k, v in args_patch.items():
                            if k in ("path", "selector", "target_name", "automation_id", "text", "url") or k in allowed_args:
                                allowed_args[k] = copy.deepcopy(v)
                    if "args_patch" in payload and isinstance(payload["args_patch"], dict) and new_locator.get("kind") == "dom":
                        # Ensure selector mode consistent with new DOM locator
                        st_dom = next((s for s in (new_locator.get("strategies") or []) if s.get("kind") == "dom" and s.get("selector")), None)
                        if st_dom and n.get("tool") in ("browser_click", "browser_fill", "browser_extract"):
                            n["args"].pop("ref", None)
                            if n["tool"] == "browser_click":
                                n["args"].pop("text", None)
                            n["args"]["selector"] = st_dom["selector"]
                    break
            if not found:
                raise KeyError(f"节点 {node_id} 不存在或不是可执行步骤节点")
            return cur

        try:
            candidate = _mutate(copy.deepcopy(flow))
        except KeyError as exc:
            return {"ok": False, "error_code": "E_NODE_NOT_FOUND", "error": str(exc)}

        # Also update step's locator-dependent `selector` arg if new DOM locator provides one.
        if isinstance(new_locator.get("strategies"), list):
            sel_st = next((s for s in new_locator["strategies"] if isinstance(s, dict) and s.get("kind") == "dom" and s.get("selector")), None)
            for n, _p, _pl, _i in flow_protocol.iter_nodes(candidate):
                if str(n.get("id")) == node_id and n.get("type") == "step" and sel_st and str(n.get("tool") or "").startswith("browser_"):
                    n["args"]["selector"] = sel_st["selector"]
                    n["args"].pop("ref", None)
                    if n.get("tool") == "browser_click":
                        n["args"].pop("text", None)
                    # Update wait conditions referencing old selector
                    for w in n.get("waits") or []:
                        if isinstance(w, dict) and w.get("kind") == "dom_selector":
                            w["selector"] = sel_st["selector"]

        src = str(payload.get("source") or ("ai_heal" if payload.get("ai") else "self_heal_local"))
        note = str(payload.get("change_note") or f"自愈修复节点 {node_id} 的定位器（{'AI建议已验证' if src == 'ai_heal' else '本地自愈已验证'}）")[:200]
        saved = self.store.save_version(flow_id, candidate, change_note=note, source=src, registry=self.registry)
        if not saved.get("ok"):
            return {**saved, "error": saved.get("error") or "修复后保存新版本未通过结构校验"}

        if suggestion_id and hasattr(self.store, "update_heal_suggestion"):
            try:
                self.store.update_heal_suggestion(flow_id, suggestion_id, status="applied", fields={"applied_version": saved["version"]})
            except Exception:
                pass
        flow_after = self.store.get(flow_id)
        params_info = flow_protocol.list_input_params(flow_after)
        say = (
            f"已把节点「{node_id}」的新定位器保存为「{flow_after['title']}」的第 {saved['version']} 版（旧版本完整保留，可随时回滚）。"
            + (f" 注意：当前流程仍有阻塞原因：{saved['blocking_issues'][0]}" if saved.get("blocking_issues") else " 新版本的定位器修改已经通过静态校验；运行时会对每一步重新做环境后验验证。")
        )
        return {**saved, "title": flow_after["title"], "parameters": params_info, "say": say}

    # ------------------------------------------------------------------ scheduler lifecycle
    def ensure_scheduler(self) -> None:
        with self._lock:
            if self._scheduler is not None or self._closed:
                return
            try:
                scheds = self.store.list_schedules().get("schedules") or []
            except Exception:
                scheds = []
            if not any(s.get("enabled") for s in scheds):
                return
            self._scheduler = FlowScheduler(self)

        self._scheduler.start()

    def set_schedule(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "参数格式不正确。"}
        flow_id = str(payload.get("flow_id") or "")
        if not flow_id:
            return {"ok": False, "error": "缺少流程 ID。"}
        r = self.store.set_schedule(
            flow_id, kind=str(payload.get("kind") or "daily"),
            time_of_day=payload.get("time_of_day"), weekdays=payload.get("weekdays"),
            interval_min=payload.get("interval_min"), params=payload.get("params") or {},
            enabled=bool(payload.get("enabled", True)) if type(payload.get("enabled", True)) is bool else True,
            schedule_id=payload.get("schedule_id"),
        )
        # Strict bool check on enabled in bridge: handled by store's type check too.
        if r.get("ok") and r["schedule"].get("enabled"):
            self.ensure_scheduler()
        return r

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            sch = self._scheduler
            self._scheduler = None
        self.stop_active()
        if sch is not None:
            sch.stop()


def _looks_like_file_path(s: str) -> bool:
    return bool(s and (os.sep in s or "/" in s or re.match(r"^[A-Za-z]:", s)))


def _safe_outputs(outputs: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in list((outputs or {}).items())[:50]:
        if isinstance(v, str):
            out[str(k)] = v[:500]
        elif isinstance(v, (int, float, bool)) or v is None:
            out[str(k)] = v
        elif isinstance(v, (list, dict)):
            try:
                raw = json.dumps(v, ensure_ascii=False, default=str)
                out[str(k)] = v if len(raw) <= 6000 else (f"[{len(v)}项]" if isinstance(v, list) else "{…}")
            except Exception:
                out[str(k)] = str(type(v).__name__)
        else:
            out[str(k)] = str(type(v).__name__)
    return out


# --------------------------------------------------------------------------- Explicit Flow Scheduler

class FlowScheduler:
    """Background scheduler for explicitly configured schedules only.

    - Never created automatically when store has zero enabled schedules.
    - Advances `next_run_at` atomically BEFORE dispatch so an occurrence can never fire twice.
    - Runs queued sequentially on one worker thread; skips overlapping run when another flow is active
      and records an honest skipped/error run entry in FlowStore.
    """

    def __init__(self, manager: FlowManager, *, tick_sec: float = 0.5):
        self.manager = manager
        self.tick_sec = max(0.1, min(float(tick_sec or 0.5), 5.0))
        self._stop_event = threading.Event()
        self._q: queue.Queue = queue.Queue(maxsize=32)
        self._thread: threading.Thread | None = None
        self._worker: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="dictascript-flow-scheduler", daemon=True)
        self._worker = threading.Thread(target=self._work_loop, name="dictascript-flow-sched-worker", daemon=True)
        self._thread.start()
        self._worker.start()

    def _loop(self) -> None:
        while not self._stop_event.is_set() and not self.manager._closed:
            try:
                now = time.time()
                busy = self.manager.is_running()
                due = self.manager.store.due_schedules(now, claim=True)
                for item in due:
                    # Capture contention at trigger time. The worker may be occupied by that very flow.
                    if not busy:
                        try:
                            self._q.put_nowait(item)
                            continue
                        except queue.Full:
                            pass
                    try:
                        self._record_busy_skip(item)
                    except Exception:
                        # A broken run log must not drop the other claimed occurrences.
                        continue
            except Exception:
                pass
            self._stop_event.wait(self.tick_sec)

    def _record_busy_skip(self, item: dict) -> None:
        store = self.manager.store
        if not store.schedule_is_current(item):
            return
        fid = item["flow_id"]
        rec = store.start_run(fid, trigger="schedule", params=item.get("params") or {})
        rid = (rec.get("run") or {}).get("run_id") if rec.get("ok") else None
        if rid:
            store.finish_run(fid, rid, ok=False, verified=False, error_code="E_FLOW_BUSY",
                             error="另一个流程正在运行或调度队列已满，本次定时任务已跳过")
        store.finish_scheduled_occurrence(item, False)

    def _work_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                item = self._q.get(timeout=0.3)
            except queue.Empty:
                continue
            if item is None or self._stop_event.is_set() or self.manager._closed:
                break
            store = self.manager.store
            try:
                if self.manager.is_running():
                    self._record_busy_skip(item)
                    continue
                if not store.schedule_is_current(item):
                    continue
                try:
                    res = self.manager.run_flow(item["flow_id"], params=item.get("params") or {},
                                                trigger="schedule", scheduled_occurrence=item)
                except Exception:
                    res = {"ok": False}
                if res.get("error_code") == "E_FLOW_BUSY":
                    self._record_busy_skip(item)
                else:
                    store.finish_scheduled_occurrence(item, bool(res.get("ok") and res.get("verified")))
            except Exception:
                # A failed read must not authorize a stale run or stop the worker.
                continue

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        for t in (self._thread, self._worker):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(timeout=2.0)


# --------------------------------------------------------------------------- Per-agent singleton

def get_flow_manager(agent: Any, *, cfg: dict[str, Any] | None = None) -> FlowManager:
    mgr = getattr(agent, "_flow_manager", None)
    if isinstance(mgr, FlowManager):
        return mgr
    mgr = FlowManager(agent, cfg=cfg if cfg is not None else getattr(agent, "cfg", None))
    setattr(agent, "_flow_manager", mgr)
    return mgr
