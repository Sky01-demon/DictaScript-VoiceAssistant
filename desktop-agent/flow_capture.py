"""Phase 3 intelligent flow capture, parameterization and batch conversion.

Turns the session's in-memory `TaskContext.flow_journal` (records of steps the assistant
actually executed and verified — never global keyboard/mouse monitoring, never passwords)
into a structured `ds-flow/1.0` document.

Contracts honored:
- Non-replayable side-effect steps are NEVER silently removed: they stay in `steps` and set
  `runnable=False` with explicit `blocking_issues` so the engine refuses to skip-and-run.
- Failed / unverified attempts omitted from the verified chain are all listed explicitly in
  `extraction_report.removed_attempts` and surfaced in the user-facing summary.
- Every generated input parameter is actually referenced by at least one step/branch arg.
  Sensitive parameters (`sensitive=True`) never carry `default` values (and their param names
  deliberately avoid suffixes such as `password`/`token`/`secret`/`credential` that native
  bridge reply sanitization strips from dict keys).
"""
from __future__ import annotations

import copy
import os
import re
import time
from typing import Any

import flow_protocol
import flow_locators

_EXT_RE = re.compile(r"\.(?:xlsx|xls|csv|txt|json|pdf|docx|md|tsv|png|jpg)$", re.I)
_NO_SUBSTR_KEYS = frozenset({
    "selector", "role", "kind", "layout", "action", "op", "type", "mode", "method",
    "language", "rule", "conflict", "delimiter", "app", "sheet_name", "expected_hwnd", "hwnd",
})
_COUNT_KEYS = ("max_rows", "max_items", "limit", "count")
_WRITE_PATH_TOOLS = frozenset({"files_write", "data_to_csv", "office_sheet_write"})
_FILE_READ_TOOLS = frozenset({
    "files_read", "pdf_extract", "pdf_info", "office_sheet_read", "office_doc_read",
    "data_from_csv", "image_info", "image_find_text", "image_diff",
})


# --------------------------------------------------------------------------- Journal selection

def select_journal_entries(journal: list[dict[str, Any]], turns: list[dict[str, Any]] | None = None, *,
                           seq_list: list[int] | None = None, turn_ids: list[str] | None = None,
                           last_n_turns: int | None = None, step_indices: list[int] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Select steps from the session journal without ever including cancelled/rolled-back turns.

    - Default: latest non-cancelled, non-rolled-back turn that produced verified steps.
    - `seq_list`: explicit journal seq numbers (allows cherry-picking across multiple turns).
    - `turn_ids`: explicit turn IDs (non-cancelled/non-rolled-back only).
    - `last_n_turns`: most recent N consecutive successful non-rolled-back turns (multi-turn merge).
    - `step_indices`: 1-based positions within the selected pool (for "第2到第5步" UI/phrase selection).
    """
    turns = list(turns or [])
    tmap = {str(t.get("turn_id")): t for t in turns}
    bad_turns = {tid for tid, t in tmap.items() if t.get("cancelled") or t.get("rolled_back")}
    meta: dict[str, Any] = {"selection_mode": "default", "excluded_turns": sorted(bad_turns)}

    j_clean = [copy.deepcopy(x) for x in (journal or []) if isinstance(x, dict) and not x.get("dry_run")]
    j_clean.sort(key=lambda x: int(x.get("seq") or 0))

    if seq_list:
        wanted = {int(s) for s in seq_list if type(s) is int}
        pool = [j for j in j_clean if int(j.get("seq") or 0) in wanted]
        meta["selection_mode"] = "seq_list"
    elif turn_ids:
        wanted_t = set(turn_ids) - bad_turns
        pool = [j for j in j_clean if str(j.get("turn_id")) in wanted_t]
        meta["selection_mode"] = "turn_ids"
        meta["turn_ids"] = sorted(wanted_t)
    elif last_n_turns and int(last_n_turns) > 1:
        seen_turns: list[str] = []
        for j in reversed(j_clean):
            tid = str(j.get("turn_id") or "")
            if not tid or tid in bad_turns or tid in seen_turns:
                continue
            seen_turns.append(tid)
            if len(seen_turns) >= int(last_n_turns):
                break
        wanted_t = set(seen_turns)
        pool = [j for j in j_clean if str(j.get("turn_id")) in wanted_t]
        meta["selection_mode"] = "last_n_turns"
        meta["turn_ids"] = sorted(wanted_t)
    else:
        # Latest turn with at least one verified step (non-cancelled, non-rolled-back).
        t_order = [str(t.get("turn_id")) for t in turns if t.get("turn_id")]
        for j in reversed(j_clean):
            tid = str(j.get("turn_id") or "")
            if tid and tid not in t_order and tid not in bad_turns:
                t_order.append(tid)
        chosen_tid = None
        for tid in reversed(t_order):
            if tid in bad_turns:
                continue
            if any(str(j.get("turn_id")) == tid and j.get("verified") for j in j_clean):
                chosen_tid = tid
                break
        pool = [j for j in j_clean if str(j.get("turn_id")) == (chosen_tid or "")]
        meta["turn_ids"] = [chosen_tid] if chosen_tid else []
        # Note: in tests/headless direct step seeding where `turns` is empty, fall back to all recent steps
        # belonging to the latest instruction context.
        if not pool and j_clean and not turns:
            latest_ts_turn = str(j_clean[-1].get("turn_id") or "")
            pool = [j for j in j_clean if str(j.get("turn_id") or "") == latest_ts_turn] if latest_ts_turn else list(j_clean)

    if step_indices:
        idxs = [int(i) - 1 for i in step_indices if type(i) is int and int(i) >= 1]
        pool = [p for k, p in enumerate(pool) if k in set(idxs)]
        meta["step_indices"] = sorted(i + 1 for i in idxs)

    return pool, meta


# --------------------------------------------------------------------------- Helper extraction wrappers

def _extract_paths_safe(text: str) -> list[str]:
    try:
        from agent_planner import extract_paths
        return [str(p) for p in (extract_paths(text) or []) if isinstance(p, str)]
    except Exception:
        return []


def _path_arg_role(tool: str, key: str, value: Any) -> str:
    if not isinstance(value, str) or not value:
        return ""
    if key in ("url",) or value.startswith(("http://", "https://")):
        return "url"
    if tool == "window_arrange" or key == "title_filter":
        return ""
    if key in ("output", "output_path", "destination", "dest"):
        return "output"
    if key == "path":
        if tool == "files_mkdir":
            return "dir"
        return "output" if tool in _WRITE_PATH_TOOLS else ("input" if _EXT_RE.search(value) or os.sep in value else "dir")
    if key in ("source",) and tool in ("files_copy", "files_move"):
        return "input"
    if key in ("directory", "target_dir"):
        return "dir"
    if _EXT_RE.search(value) and ("/" in value or "\\" in value or os.path.splitdrive(value)[0]):
        return "input" if tool in _FILE_READ_TOOLS or key not in ("text",) else "output"
    return ""


def _clean_step_args(tool: str, j: dict[str, Any], spec) -> dict[str, Any]:
    raw = dict(j.get("args") or {})
    args: dict[str, Any] = {}
    for k, v in raw.items():
        if str(k).startswith("_"):
            continue
        args[str(k)] = copy.deepcopy(v)

    # Never carry session-scoped browser element refs or cross-session tab IDs.
    if str(tool).startswith("browser_"):
        args.pop("ref", None)
        if not j.get("keep_target_id"):
            args.pop("target_id", None)
        if tool in ("browser_click", "browser_fill", "browser_extract") and not args.get("selector"):
            dl = j.get("dom_locator") or {}
            sel = str(dl.get("selector") or "")
            if sel and flow_locators._valid_css_selector(sel):
                args["selector"] = sel
                if tool == "browser_click":
                    args.pop("text", None)
            elif tool == "browser_click" and dl.get("fallback_text"):
                args["text"] = dl["fallback_text"]
    # UIA hwnds are resolved at runtime by window identity via bind_step_locator.
    wid = j.get("window_identity") or {}
    if tool in ("uia_invoke", "uia_set_text", "desktop_observe") and (wid.get("process_name") or wid.get("title")):
        args.pop("hwnd", None)
    # Sensitive literal text was already redacted in journal; keep placeholder & mark sensitive keys.
    for sk in j.get("sensitive_arg_keys") or []:
        if sk in args:
            args[sk] = "${params.private_input}"
    return args


def _friendly_step_name(tool: str, args: dict[str, Any], j: dict[str, Any]) -> str:
    obj = step_object_summary(tool, args, j)
    names = {
        "browser_open": "打开网页", "browser_navigate": "访问网址", "browser_fill": "网页输入",
        "browser_click": "点击网页元素", "browser_extract": "提取网页数据", "browser_snapshot": "读取网页结构",
        "browser_tabs": "浏览器标签操作", "browser_close": "关闭专用浏览器",
        "uia_invoke": "点击控件", "uia_set_text": "填写输入框", "desktop_observe": "读取窗口控件",
        "files_organize": "批量整理文件", "files_write": "写入文本文件", "files_read": "读取文件",
        "files_mkdir": "新建目录", "files_list": "列出文件", "files_copy": "复制文件", "files_move": "移动文件",
        "data_from_csv": "读取 CSV 表格", "data_filter": "筛选表格数据", "data_sort": "排序表格数据",
        "data_aggregate": "统计汇总数据", "data_to_csv": "导出 CSV 文件",
        "office_sheet_read": "读取 Excel 表格", "office_sheet_write": "写入 Excel 表格",
        "office_doc_read": "读取 Word 文档", "pdf_extract": "提取 PDF 文字", "pdf_info": "读取 PDF 信息",
        "window_focus": "切换目标窗口", "window_arrange": "排列窗口", "window_list": "查找窗口",
        "ocr_read_text": "识别屏幕文字", "ocr_find_text": "定位屏幕文字",
    }
    base = names.get(tool, tool)
    return f"{base}：{obj}"[:48] if obj else base


def step_object_summary(tool: str, args: dict[str, Any], j: dict[str, Any] | None = None) -> str:
    args = args or {}
    for k in ("path", "directory", "url", "selector"):
        if isinstance(args.get(k), str) and args[k]:
            v = args[k]
            if "${" in v:
                return v
            return os.path.basename(v.replace("\\", "/")) or v[:60]
    for k in ("target_name", "text"):
        if isinstance(args.get(k), str) and args[k] and not args[k].startswith("${"):
            return args[k][:40]
    dl = (j or {}).get("dom_locator") or {}
    if dl.get("selector"):
        return str(dl["selector"])[:60]
    return str(tool)


# --------------------------------------------------------------------------- Parameter collection

class _ParamBuilder:
    def __init__(self, registry, source_goal: str):
        self.registry = registry
        self.goal = source_goal or ""
        self.props: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.param_ui: dict[str, dict[str, Any]] = {}
        self.param_defaults: dict[str, Any] = {}
        self.sensitive_names: set[str] = set()
        self._seq = 0

    def add(self, pname: str, label: str, default: Any, *, ptype: str | None = None,
            ui: str | None = None, sensitive: bool = False, extra_schema: dict | None = None) -> str:
        if pname in self.props:
            # Reuse existing semantic param name if same meaning, else caller picked unique name.
            return pname
        if ptype is None:
            if isinstance(default, bool):
                ptype = "boolean"
            elif isinstance(default, int):
                ptype = "integer"
            elif isinstance(default, float):
                ptype = "number"
            elif isinstance(default, list):
                ptype = "array"
            else:
                ptype = "string"
        sch: dict[str, Any] = {"type": ptype, "title": str(label)[:60], "description": f"由第一次执行自动提取：{label}"}
        if sensitive:
            # NEVER store a default value for sensitive parameters.
            sch["sensitive"] = True
            self.sensitive_names.add(pname)
        elif default is not None:
            sch["default"] = copy.deepcopy(default)
            self.param_defaults[pname] = copy.deepcopy(default)
        if ptype == "array":
            sch["items"] = {"type": "string"}
        if isinstance(sch.get("type"), str) and sch["type"] == "string" and "enum" not in sch:
            pass
        for k, v in (extra_schema or {}).items():
            sch[k] = v
        self.props[pname] = sch
        self.order.append(pname)
        self.param_ui[pname] = {
            "label": str(label)[:60], "ui": ui or _default_ui(ptype),
            "help": ("敏感信息不保存默认值，每次运行时需要填写。" if sensitive else f"默认值：{str(default)[:80]}"),
        }
        return pname

    def unique_name(self, base: str) -> str:
        if base not in self.props:
            return base
        i = 2
        while f"{base}_{i}" in self.props:
            i += 1
        return f"{base}_{i}"

    def private_param(self) -> str:
        for n in range(1, 50):
            nm = f"private_input_{n}"
            if nm not in self.props:
                return self.add(nm, f"敏感输入 {n}（需运行时填写）", None, ptype="string", ui="password_text",
                                sensitive=True, extra_schema={"minLength": 0, "maxLength": 2000})
        raise RuntimeError("too many sensitive params")

    def inputs_schema(self) -> dict[str, Any]:
        props = {k: self.props[k] for k in self.order}
        required = [k for k in self.order if k in self.sensitive_names or "default" not in self.props[k] or self.props[k].get("default") is None]
        return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


def _default_ui(ptype: str) -> str:
    return {"boolean": "checkbox", "integer": "number", "number": "number", "array": "tags"}.get(ptype, "text")


# --------------------------------------------------------------------------- Main extraction

def extract_flow_from_journal(journal: list[dict[str, Any]], turns: list[dict[str, Any]] | None,
                              registry, *, title: str | None = None, category: str = "未分类",
                              description: str = "", is_tool: bool = False,
                              selection: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a candidate `ds-flow/1.0` document from session journal entries.

    Caller passes `flow_store.save_new(candidate, registry=registry)` (or validates itself) to persist.
    """
    selection = dict(selection or {})
    pool, sel_meta = select_journal_entries(journal, turns, **{k: selection.get(k) for k in
        ("seq_list", "turn_ids", "last_n_turns", "step_indices") if selection.get(k) is not None})

    verified_items = [j for j in pool if j.get("verified") and j.get("ok")]
    failed_items = [j for j in pool if not (j.get("verified") and j.get("ok"))]

    # Map superseded failed attempts to later successful attempts on the same target/tool.
    removed_attempts: list[dict[str, Any]] = []
    success_keys = {(j.get("tool"), _target_key(j)): int(j.get("seq") or 0) for j in verified_items}
    for j in failed_items:
        tk = (j.get("tool"), _target_key(j))
        later = success_keys.get(tk)
        superseded = bool(later and later > int(j.get("seq") or 0))
        removed_attempts.append({
            "seq": int(j.get("seq") or 0), "tool": j.get("tool"), "object": step_object_summary(j.get("tool"), j.get("args"), j),
            "error_code": j.get("error_code") or "E_STEP_UNVERIFIED", "error": str(j.get("error") or "")[:140],
            "reason": ("此前未通过验证的失败尝试，后续已被同一目标的成功执行取代，不重复录入" if superseded
                       else "该步骤执行失败或未通过环境后验验证，不作为已验证步骤自动录入（保留在此供您核对）"),
            "superseded_by_seq": later if superseded else None,
        })

    # De-duplicate consecutive identical PURE READ observations only (never side effects).
    main_items: list[dict[str, Any]] = []
    removed_duplicates: list[dict[str, Any]] = []
    for j in verified_items:
        spec = registry.get(str(j.get("tool") or ""))
        if (main_items and spec is not None and spec.risk_level == "read" and not j.get("side_effect_committed")):
            prev_j = main_items[-1]
            prev_spec = registry.get(str(prev_j.get("tool") or ""))
            if (prev_spec is not None and prev_spec.risk_level == "read" and prev_j.get("tool") == j.get("tool")
                    and _safe_json(prev_j.get("args")) == _safe_json(j.get("args"))):
                removed_duplicates.append({
                    "seq": prev_j.get("seq"), "tool": j.get("tool"),
                    "reason": f"连续重复的同参数只读观察已去重，保留较新的第 {j.get('seq')} 次观察",
                    "kept_seq": j.get("seq"),
                })
                main_items[-1] = j
                continue
        main_items.append(j)

    non_reusable_notes: list[dict[str, Any]] = []
    if not main_items:
        return {
            "ok": False, "runnable": False,
            "error": "选中的记录里没有已通过环境验证的成功步骤，未生成脚本（不会把失败或空操作保存成流程）。",
            "extraction_report": {
                "removed_attempts": removed_attempts, "removed_duplicates": removed_duplicates,
                "selection": sel_meta, "source_pool_count": len(pool),
            },
        }

    instructions = []
    source_turn_ids: list[str] = []
    for j in main_items:
        ins = str(j.get("instruction") or "")
        if ins and ins not in instructions:
            instructions.append(ins)
        tid = str(j.get("turn_id") or "")
        if tid and tid not in source_turn_ids:
            source_turn_ids.append(tid)
    source_goal = selection.get("source_instruction") or instructions[-1] if instructions else ""
    if selection.get("source_instruction") and selection["source_instruction"] not in instructions:
        source_goal = str(selection["source_instruction"])

    # ---- Pass 1: initial clean args & nodes per main item
    steps: list[dict[str, Any]] = []
    orig_journal_for_node: dict[str, dict[str, Any]] = {}
    for idx, j in enumerate(main_items, 1):
        tool = str(j.get("tool") or "")
        spec = registry.get(tool)
        if spec is None:
            continue
        args = _clean_step_args(tool, j, spec)
        side_effect = spec.risk_level != "read"
        replayable_flag = bool(spec.replayable) if side_effect else True
        node_id = f"s{len(steps) + 1}"
        locator = _build_locator_for_step(tool, args, j, spec)
        node: dict[str, Any] = {
            "id": node_id, "type": "step", "name": _friendly_step_name(tool, args, j),
            "tool": tool, "args": args, "locator": locator,
            "object": step_object_summary(tool, args, j),
            "target_app": _target_app_for_step(tool, j, wid=locator.get("window_identity")),
            "preconditions": _preconditions_for_step(tool, args),
            "waits": _waits_for_step(tool, args, locator),
            "success_conditions": [{"kind": "verified"}],
            "expect": {"ok": True, "verified": True},
            "timeout_sec": min(max(float(spec.timeout_sec), 5.0), 300.0),
            "on_error": {"action": "abort", "max_attempts": 1, "backoff_sec": 0.3},
            "side_effect": side_effect, "replayable": replayable_flag,
            "recordable": replayable_flag if side_effect else True,
            "risk_level": spec.risk_level, "risk_categories": list(spec.risk_categories or ()),
            "critical": bool(side_effect), "enabled": True,
            "note": f"由第 {j.get('seq')} 次已验证执行自动沉淀",
            "source_metadata": {
                "journal_seq": j.get("seq"), "turn_id": j.get("turn_id"),
                "baseline_elapsed_ms": j.get("elapsed_ms"),
                "spec_recordable": spec.recordable, "spec_replayable": spec.replayable,
                "baseline_args": _safe_snapshot_for_baseline(args),
            },
        }
        if not replayable_flag and side_effect:
            pos_human = len(steps) + 1
            note = f"第 {pos_human} 步「{node['name']}」({tool}) 被标记为不可安全自动回放（replayable=False）"
            non_reusable_notes.append({"node_id": node_id, "tool": tool, "position": pos_human, "object": node["object"], "reason": note})
        steps.append(node)
        orig_journal_for_node[node_id] = j

    # ---- Pass 2: explicit data dependencies (upstream outputs -> downstream args)
    dependencies: list[dict[str, Any]] = []
    produced_paths: dict[str, tuple[str, str]] = {}  # concrete path -> (node_id, output_key)
    table_producers: list[tuple[str, list]] = []     # (node_id, columns) for upstream table outputs

    for node in steps:
        nid = node["id"]
        j = orig_journal_for_node[nid]
        out = j.get("output") if isinstance(j.get("output"), dict) else {}
        tool = node["tool"]

        # Bind args that reference a file generated by an earlier selected step.
        for k, v in list(node["args"].items()):
            if isinstance(v, str) and v in produced_paths and not v.startswith("${"):
                src_id, src_key = produced_paths[v]
                node["args"][k] = "${steps." + src_id + "." + src_key + "}"
                if k == "path":
                    for list_key in ("preconditions", "waits"):
                        for cond in node.get(list_key) or []:
                            if isinstance(cond, dict) and cond.get("path") == v:
                                cond["path"] = node["args"][k]
                dependencies.append({"from_step": src_id, "to_step": nid, "param": None,
                                    "arg_path": f"args.{k}", "expr": node["args"][k], "kind": "file_lineage"})

        # Replace implicit last_table materialized `input` dict with explicit upstream table binding.
        if tool in ("data_filter", "data_sort", "data_aggregate", "data_to_csv"):
            arg_in = node["args"].get("input")
            is_materialized_table = isinstance(arg_in, dict) and "columns" in arg_in and "rows" in arg_in
            if is_materialized_table or tool in ("data_filter", "data_sort"):
                want_cols = (arg_in or {}).get("columns") if isinstance(arg_in, dict) else None
                up = _find_upstream_table(table_producers, want_cols)
                if up:
                    node["args"]["input"] = {"columns": "${steps." + up + ".columns}", "rows": "${steps." + up + ".rows}"}
                    dependencies.append({"from_step": up, "to_step": nid, "param": None,
                                        "arg_path": "args.input", "expr": "${steps." + up + ".data}", "kind": "table_input"})
                elif is_materialized_table:
                    # Upstream table step wasn't selected -> bind explicit snapshot but warn clearly!
                    node.setdefault("note", "")
                    node["note"] = (node["note"] + "；注意：输入表格的上游步骤未选入，暂保留原表格快照作为输入").strip("；")[:200]

        # Bind writer rows/columns to upstream table producer when writer got implicit/materialized rows.
        if tool in ("office_sheet_write", "data_to_csv") and isinstance(node["args"].get("rows"), list):
            rows_base = node["args"]["rows"]
            cols_base = node["args"].get("columns") or []
            up = _find_upstream_table(table_producers, cols_base)
            if up:
                node["args"]["rows"] = "${steps." + up + ".rows}"
                # Keep `columns` literal for now; fields parameterization handles projection below.
                dependencies.append({"from_step": up, "to_step": nid, "param": None,
                                    "arg_path": "args.rows", "expr": "${steps." + up + ".rows}", "kind": "table_rows"})

        # Record outputs produced by this step for downstream consumers.
        for pk in ("path", "file_path", "output_path"):
            pv = out.get(pk)
            if isinstance(pv, str) and pv and not pv.startswith("${"):
                produced_paths[pv] = (nid, pk)
        if isinstance(out.get("columns"), list) and isinstance(out.get("rows"), list):
            table_producers.append((nid, list(out["columns"])))

    # ---- Pass 3: automatic parameterization
    pb = _ParamBuilder(registry, source_goal)
    sensitive_bindings: list[tuple[dict, str, str]] = []  # (arg_container_dict, key, journal_sensitive_key)

    # 3a. Sensitive parameters first (never defaults).
    for node in steps:
        j = orig_journal_for_node[node["id"]]
        for sk in j.get("sensitive_arg_keys") or []:
            if sk in node["args"] and node["tool"] in ("browser_fill", "uia_set_text", "desktop_input"):
                pname = pb.private_param()
                node["args"][sk] = "${params." + pname + "}"
                dependencies.append({"from_step": None, "param": pname, "to_step": node["id"],
                                    "arg_path": f"args.{sk}", "expr": "${params." + pname + "}", "kind": "param"})
        if "credential" in (node.get("risk_categories") or ()) and node["tool"] not in ("browser_fill", "uia_set_text"):
            # Never put credential literals into scripts.
            node.setdefault("note", "")
            node["note"] = (node["note"] + "；含凭据风险类别步骤").strip("；")

    # 3b. Search keyword from real fill arguments on search-like inputs.
    search_fills: list[dict] = []
    for node in steps:
        if node["tool"] in ("browser_fill", "uia_set_text") and isinstance(node["args"].get("text"), str) and node["args"]["text"] and "${" not in node["args"]["text"]:
            j = orig_journal_for_node[node["id"]]
            hint = json_dump_lower([node["args"].get("selector"), node["args"].get("target_name"),
                                    (j.get("dom_locator") or {}).get("selector"), (j.get("dom_locator") or {}).get("fallback_text"),
                                    (j.get("dom_locator") or {}).get("url")])
            is_search_hint = any(tok in hint for tok in ("search", "kw", "keyword", "query", "搜索", "关键词"))
            search_fills.append((node, is_search_hint))
    chosen_search = None
    for n, hint_ok in search_fills:
        if hint_ok:
            chosen_search = n
            break
    if chosen_search is None and ("搜索" in source_goal or "商品" in source_goal or "产品" in source_goal) and search_fills:
        chosen_search = search_fills[0][0]
    if chosen_search is not None:
        val = str(chosen_search["args"]["text"])
        pb.add("search_keyword", "搜索关键词", val, ptype="string", ui="text", extra_schema={"minLength": 1, "maxLength": 200})
        chosen_search["args"]["text"] = "${params.search_keyword}"
        dependencies.append({"from_step": None, "param": "search_keyword", "to_step": chosen_search["id"],
                            "arg_path": "args.text", "expr": "${params.search_keyword}", "kind": "param"})

    # 3c. Filter condition value(s) on `data_filter` conditions list.
    filter_param_count = 0
    for node in steps:
        if node["tool"] == "data_filter" and isinstance(node["args"].get("conditions"), list):
            for cond in node["args"]["conditions"]:
                if isinstance(cond, dict) and "value" in cond and cond.get("op") != "not_empty" and cond["value"] is not None:
                    v = cond["value"]
                    if isinstance(v, bool) or not isinstance(v, (str, int, float)):
                        continue
                    pname = pb.unique_name("filter_value" if filter_param_count == 0 else "filter_value")
                    label = "筛选条件（比较值）" if filter_param_count == 0 else f"筛选条件 {filter_param_count + 1}"
                    pb.add(pname, label, v, ui="number" if isinstance(v, (int, float)) and not isinstance(v, bool) else "text")
                    cond["value"] = "${params." + pname + "}"
                    filter_param_count += 1
                    dependencies.append({"from_step": None, "param": pname, "to_step": node["id"],
                                        "arg_path": "args.conditions", "expr": "${params." + pname + "}", "kind": "param_filter"})

    # 3d. Item count (`item_count`) from count-like tool args (max_rows/max_items/limit/count).
    count_key_owner = None
    for node in steps:
        for ck in _COUNT_KEYS:
            v = node["args"].get(ck)
            if type(v) is int and 1 <= v <= 100000 and not node["args"].get("dry_run"):
                # Only choose primary extraction/limit arg, not unrelated tiny limit=1 unless goal mentions count.
                if ck in ("max_rows", "max_items") or "条" in source_goal or "数量" in source_goal or count_key_owner is None:
                    if count_key_owner is None or ck in ("max_rows", "max_items"):
                        count_key_owner = (node, ck, v)
            if count_key_owner and count_key_owner[1] in ("max_rows", "max_items"):
                break
        if count_key_owner and count_key_owner[1] in ("max_rows", "max_items"):
            break
    if count_key_owner is not None:
        owner_node, ck, default_cnt = count_key_owner
        extra = {"minimum": 1, "maximum": 50000}
        pb.add("item_count", "产品/条目提取数量", default_cnt, ptype="integer", ui="number", extra_schema=extra)
        # Bind all count-like numeric args with matching semantics (`max_rows`/`max_items` and equal `limit`/`count`).
        for node in steps:
            for key in _COUNT_KEYS:
                vv = node["args"].get(key)
                if type(vv) is int and 1 <= vv <= 100000:
                    if key in ("max_rows", "max_items") or vv == default_cnt:
                        node["args"][key] = "${params.item_count}"
                        dependencies.append({"from_step": None, "param": "item_count", "to_step": node["id"],
                                            "arg_path": f"args.{key}", "expr": "${params.item_count}", "kind": "param_count"})

    # 3e. Table fields (`fields`) + automatic `select_columns` projection transform before writer!
    projected_nodes_by_writer: dict[str, str] = {}
    new_steps_with_proj: list[dict[str, Any]] = []
    fields_param_added = False
    for node in steps:
        tool = node["tool"]
        cols = node["args"].get("columns")
        if not fields_param_added and tool in ("office_sheet_write", "data_to_csv") and isinstance(cols, list) and cols and all(isinstance(c, str) for c in cols):
            fields_param_added = True
            pb.add("fields", "表格字段", list(cols), ptype="array", ui="tags",
                   extra_schema={"items": {"type": "string", "maxLength": 100}, "minItems": 1, "maxItems": 64})
            t_id = "t_fields_" + node["id"]
            var_name = "table_for_" + node["id"]
            # Build input table for projection: live upstream columns+rows or writer's current args.
            t_in_cols = node["args"]["columns"]
            t_in_rows = node["args"].get("rows")
            # If `args.input` exists (data_to_csv), derive columns/rows from input template
            t_node = {
                "id": t_id, "type": "transform", "name": "按参数选择表格字段",
                "op": "select_columns",
                "input": {"columns": t_in_cols, "rows": t_in_rows},
                "args": {"fields": "${params.fields}"}, "save_as": var_name,
                "enabled": True, "timeout_sec": 30.0, "on_error": {"action": "abort", "max_attempts": 1},
            }
            new_steps_with_proj.append(t_node)
            projected_nodes_by_writer[node["id"]] = var_name
            if tool == "data_to_csv" and "input" in node["args"]:
                # For data_to_csv use explicit projected columns/rows instead of input
                node["args"].pop("input", None)
            node["args"]["columns"] = "${vars." + var_name + ".columns}"
            node["args"]["rows"] = "${vars." + var_name + ".rows}"
            dependencies.append({"from_step": t_id, "param": "fields", "to_step": node["id"],
                                "arg_path": "args.columns", "expr": "${params.fields}", "kind": "field_projection"})
        new_steps_with_proj.append(node)
    steps = new_steps_with_proj

    # 3f. Output directory & output filename (`output_dir` / `output_filename`), input files & folders & URLs.
    out_idx = 0
    input_idx = 0
    dir_idx = 0
    url_idx = 0
    text_idx = 0
    known_input_paths: dict[str, str] = {}

    for node in steps:
        if node.get("type") != "step":
            continue
        tool = str(node.get("tool") or "")
        for k, v in list((node.get("args") or {}).items()):
            if not isinstance(v, str) or not v or "${" in v:
                continue
            role = _path_arg_role(tool, k, v)
            if role == "output" and k in ("path", "output", "output_path"):
                out_idx += 1
                d_part = os.path.dirname(v) or os.getcwd()
                b_part = os.path.basename(v) or "output.xlsx"
                d_name = "output_dir" if out_idx == 1 else f"output_dir_{out_idx}"
                f_name = "output_filename" if out_idx == 1 else f"output_filename_{out_idx}"
                pb.add(d_name, "输出目录" if out_idx == 1 else f"输出目录 {out_idx}", d_part, ptype="string", ui="path_dir", extra_schema={"minLength": 1})
                pb.add(f_name, "输出文件名" if out_idx == 1 else f"输出文件名 {out_idx}", b_part, ptype="string", ui="text", extra_schema={"minLength": 1})
                node["args"][k] = "${path_join(params." + d_name + ", params." + f_name + ")}"
                dependencies.append({"from_step": None, "param": f_name, "to_step": node["id"],
                                    "arg_path": f"args.{k}", "expr": node["args"][k], "kind": "output_path"})
            elif role == "input" and k == "path":
                # Only parameterize input file path if it's not already bound to an upstream output step.
                if v not in produced_paths:
                    input_idx += 1
                    pname = "input_file" if input_idx == 1 else f"input_file_{input_idx}"
                    label = "输入文件路径" if input_idx == 1 else f"输入文件路径 {input_idx}"
                    if input_idx == 1:
                        # Reuse same input param for all later identical input file paths via propagation.
                        pb.add(pname, label, v, ptype="string", ui="path_file", extra_schema={"minLength": 1})
                    node["args"][k] = "${params." + pname + "}"
                    dependencies.append({"from_step": None, "param": pname, "to_step": node["id"],
                                        "arg_path": f"args.{k}", "expr": "${params." + pname + "}", "kind": "input_path"})
            elif role == "dir" and k == "directory":
                dir_idx += 1
                pname = "target_dir" if dir_idx == 1 else f"target_dir_{dir_idx}"
                pb.add(pname, "目标文件夹" if dir_idx == 1 else f"目标文件夹 {dir_idx}", v, ptype="string", ui="path_dir", extra_schema={"minLength": 1})
                node["args"][k] = "${params." + pname + "}"
            elif role == "url" and k == "url":
                url_idx += 1
                pname = "url" if url_idx == 1 else f"url_{url_idx}"
                pb.add(pname, "目标网址" if url_idx == 1 else f"目标网址 {url_idx}", v, ptype="string", ui="text", extra_schema={"minLength": 5})
                node["args"][k] = "${params." + pname + "}"

    # 3g. Remaining free-text args on fill/write (`text` not yet bound) -> friendly text param.
    for node in steps:
        if node.get("type") != "step":
            continue
        tool = str(node.get("tool") or "")
        if tool in ("browser_fill", "uia_set_text", "files_write") and isinstance(node["args"].get("text"), str) and node["args"]["text"] and "${" not in node["args"]["text"]:
            val = node["args"]["text"]
            if len(val) <= 20000:
                text_idx += 1
                if node.get("tool") == "files_write":
                    pname = "content" if text_idx == 1 else f"content_{text_idx}"
                    label = "写入文本内容" if text_idx == 1 else f"写入文本内容 {text_idx}"
                    ui = "textarea"
                else:
                    pname = "input_text" if text_idx == 1 else f"input_text_{text_idx}"
                    label = (node.get("object") or "输入框")[:24] + "输入内容"
                    ui = "text"
                pb.add(pname, label, val, ptype="string", ui=ui)
                node["args"]["text"] = "${params." + pname + "}"

    # ---- Pass 4: cross-step literal propagation so a param updates EVERY step using that value!
    _propagate_params_into_steps(steps, pb)

    # ---- Titles, descriptions, output declarations & metadata
    default_title = title or _auto_title(source_goal, main_items, pb)
    default_title = str(default_title).strip()[:80] or "未命名自动化流程"

    # Declared flow outputs: expose produced file paths and tables from verified steps.
    outputs: list[dict[str, Any]] = []
    seen_out_names: set[str] = set()
    for node in steps:
        if node["type"] == "step" and node["tool"] in ("office_sheet_write", "data_to_csv", "files_write"):
            nm = "output_file" if not outputs else f"output_file_{len(outputs) + 1}"
            outputs.append({"name": nm, "from": "${steps." + node["id"] + ".path}"})
            seen_out_names.add(nm)
    if not outputs:
        for node in reversed(steps):
            if node["type"] == "step" and ((orig_journal_for_node.get(node["id"], {}).get("output") or {}).get("rows") is not None):
                outputs.append({"name": "table_rows", "from": "${steps." + node["id"] + ".rows}"})
                outputs.append({"name": "table_columns", "from": "${steps." + node["id"] + ".columns}"})
                break
        if not outputs:
            last_step = next((n for n in reversed(steps) if n["type"] == "step"), None)
            if last_step:
                outputs.append({"name": "last_step_ok", "from": "${steps." + last_step["id"] + ".ok}"})

    removed_summary = []
    if removed_attempts:
        removed_summary.append(f"剔除了 {len(removed_attempts)} 个失败/未核实尝试（已在提取报告中列出，不混入成功流程）")
    if removed_duplicates:
        removed_summary.append(f"合并了 {len(removed_duplicates)} 个连续重复只读观察")
    non_reusable_tips = [n["reason"] for n in non_reusable_notes]

    flow_doc = flow_protocol.new_flow_doc(default_title, description=description or f"由 AI 实际执行自动沉淀：{source_goal[:120]}", category=category or "未分类")
    flow_doc.update({
        "description": (description or f"来源任务：{source_goal}\n" + ("；".join(removed_summary) if removed_summary else "全部步骤均来自已验证执行。") +
                        (("；⚠ 不可回放关键步骤：" + "；".join(non_reusable_tips)) if non_reusable_tips else ""))[:500],
        "is_tool": bool(is_tool),
        "param_ui": pb.param_ui,
        "inputs_schema": pb.inputs_schema(),
        "outputs": outputs,
        "output_checks": [],
        "variables": {},
        "data_dependencies": dependencies,
        "steps": steps,
        "source": {
            "kind": "agent_session_capture", "goal": source_goal[:300],
            "turn_ids": source_turn_ids, "journal_seqs": [int(j.get("seq") or 0) for j in main_items],
        },
        "extraction_report": {
            "selection": sel_meta,
            "source_pool_count": len(pool),
            "kept_verified_count": len(verified_items),
            "node_count_including_transforms": sum(1 for n in steps),
            "removed_attempts": removed_attempts,
            "removed_duplicates": removed_duplicates,
            "non_reusable_critical_steps": non_reusable_notes,
            "removed_notes": removed_summary,
            "never_silently_dropped_replayable_steps": True,
        },
        "healing_policy": {"local_enabled": True, "ai_enabled": False},
        "baseline_metrics": {
            "source_goal": source_goal[:300],
            "baseline_step_count": len(main_items),
            "baseline_elapsed_ms_total": sum(int(j.get("elapsed_ms") or 0) for j in main_items),
            "model_free_replay": True,
        },
    })
    flow_doc["created_from"] = "session_journal"
    flow_doc["change_note"] = "AI 完成一次后自动提取为参数化流程"

    vrep = flow_protocol.validate_flow(flow_doc, registry=registry)
    flow_doc["blocking_issues"] = list(vrep.get("blocking_issues") or []) + (
        [n["reason"] + "，已保留在流程中；流程整体不可自动回放，不会跳过它继续执行。" for n in non_reusable_notes
         if n["reason"] not in " ".join(vrep.get("blocking_issues") or [])]
    )
    # De-duplicate blocking issues deterministically and set runnable purely from errors + blocking.
    flow_doc["blocking_issues"] = list(dict.fromkeys(flow_doc["blocking_issues"]))
    flow_doc["runnable"] = bool(vrep.get("runnable")) and not flow_doc["blocking_issues"]
    flow_protocol.finalize_revision(flow_doc)

    summary_msg = (
        f"已从最近 {len(source_turn_ids) or 1} 轮执行中提取 {len(verified_items)} 个已验证步骤"
        f"（流程共 {flow_doc['node_count_including_transforms'] if 'node_count_including_transforms' in flow_doc else sum(1 for _ in flow_protocol.iter_nodes(flow_doc))} 个节点），"
        f"自动提取了 {len(pb.order)} 个可调参数（{', '.join(pb.param_ui[p]['label'] for p in pb.order[:8])}）。"
        + (f" 已明确报告并排除 {len(removed_attempts)} 个失败/重复尝试。" if removed_attempts else "")
        + (f" ⚠ 含 {len(non_reusable_notes)} 个不可复用关键步骤，已保留并标记不可自动回放（不会偷偷跳过）。" if non_reusable_notes else "")
    )
    return {
        "ok": True, "flow": flow_doc, "runnable": flow_doc["runnable"],
        "blocking_issues": list(flow_doc["blocking_issues"]),
        "parameters": flow_protocol.list_input_params(flow_doc),
        "inputs_schema": flow_doc["inputs_schema"], "param_ui": pb.param_ui,
        "extraction_report": flow_doc["extraction_report"],
        "summary": summary_msg,
    }


# --------------------------------------------------------------------------- Internal helpers

def _safe_json(v: Any) -> str:
    import json
    return json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)


def json_dump_lower(v: Any) -> str:
    import json
    return json.dumps(v, ensure_ascii=False, default=str).lower()


def _target_key(j: dict[str, Any]) -> str:
    args = j.get("args") or {}
    return str(args.get("selector") or args.get("target_name") or args.get("path") or args.get("url") or args.get("text") or "")[:80]


def _find_upstream_table(producers: list[tuple[str, list]], want_cols) -> str | None:
    if not producers:
        return None
    # Exact or superset column match preferred, scanning from most recent upstream table.
    for nid, cols in reversed(producers):
        if not want_cols:
            return nid
        if list(cols) == list(want_cols):
            return nid
    for nid, cols in reversed(producers):
        if not want_cols or all(w in cols for w in want_cols):
            return nid
    return producers[-1][0]


def _build_locator_for_step(tool: str, args: dict[str, Any], j: dict[str, Any], spec) -> dict[str, Any]:
    if str(tool).startswith("browser_"):
        if tool in ("browser_click", "browser_fill", "browser_extract"):
            return flow_locators.build_dom_locator(j.get("dom_locator") or {
                "selector": args.get("selector") or "", "fallback_text": args.get("text") or "" if tool == "browser_click" else "",
            })
        return {"kind": "page", "url": args.get("url") or "", "primary_description": str(args.get("url") or "当前浏览器页面")[:120]}

    if tool in ("uia_invoke", "uia_set_text", "desktop_observe"):
        wid = dict(j.get("window_identity") or {})
        hwnd = int(wid.get("hwnd_at_capture") or args.get("hwnd") or 0)
        # Enrich via live UIA if window still exists, else build from journal metadata (still multi-strategy).
        if hwnd and flow_locators.window_info(hwnd):
            loc = flow_locators.build_uia_locator(hwnd, args.get("target_name"), args.get("automation_id"), role=args.get("role"))
            # If window identity from execution time is richer, keep it.
            if wid.get("process_name"):
                loc["window_identity"] = flow_locators.window_identity_from_info({**wid, "hwnd": hwnd})
            return loc
        # Offline fallback from captured args & window identity (window may reopen before replay).
        wid_full = flow_locators.window_identity_from_info({**wid, "hwnd": hwnd}) if wid else {}
        st = []
        if args.get("automation_id"):
            st.append({"kind": "automation_id", "value": str(args["automation_id"]), "role": str(args.get("role") or "")})
        if args.get("target_name"):
            st.append({"kind": "uia", "name": str(args["target_name"]), "role": str(args.get("role") or "")})
            st.append({"kind": "stable_text", "text": str(args["target_name"]), "role": str(args.get("role") or "")})
        return {
            "kind": "uia", "window_identity": wid_full, "strategies": st,
            "element_signature": {"name": args.get("target_name") or "", "automation_id": args.get("automation_id") or "",
                                  "role": args.get("role") or "", "class_name": wid.get("class_name") or ""},
            "primary_description": (f"AutomationId={args.get('automation_id')}" if args.get("automation_id") else f"控件「{args.get('target_name')}」"),
        }
    if "path" in args or "directory" in args:
        p = args.get("path") or args.get("directory")
        return {"kind": "file", "primary_description": str(p)[:120]}
    return {}


def _target_app_for_step(tool: str, j: dict[str, Any], wid: dict | None = None) -> dict[str, Any]:
    if str(tool).startswith("browser_"):
        url = str(j.get("args", {}).get("url") or (j.get("dom_locator") or {}).get("url") or "")
        return {"kind": "browser", "channel": "isolated_edge_cdp", "url_at_capture": url[:300]}
    if tool.startswith("office_"):
        return {"kind": "office_com", "dispatch": "DispatchEx_isolated", "app_pref": str(j.get("args", {}).get("app") or "auto")}
    if wid and (wid.get("process_name") or wid.get("title")):
        return {"kind": "desktop_window", "process_name": wid.get("process_name") or "",
                "class_name": wid.get("class_name") or "", "title": wid.get("title") or ""}
    if tool.startswith(("files_", "data_")):
        return {"kind": "local_data_or_files"}
    return {"kind": "local_tool"}


def _preconditions_for_step(tool: str, args: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    # Input file existence precondition (never for the file that THIS step is supposed to create!).
    role = _path_arg_role(tool, "path", args.get("path"))
    if role == "input" and args.get("path"):
        out.append({"kind": "file_exists", "path": args["path"], "desc": "输入文件已存在"})
    return out


def _waits_for_step(tool: str, args: dict[str, Any], locator: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if tool in ("uia_invoke", "uia_set_text", "desktop_observe"):
        wid = (locator or {}).get("window_identity") or {}
        if wid:
            out.append({"kind": "window_exists", "window_identity": wid, "timeout_sec": 15.0})
    elif tool in ("browser_click", "browser_fill") and isinstance(args.get("selector"), str) and args["selector"] and "${" not in args["selector"]:
        out.append({"kind": "dom_selector", "selector": args["selector"], "timeout_sec": 10.0, "interval_ms": 150})
    # Conditional file wait for input files (returns immediately if already present).
    if _path_arg_role(tool, "path", args.get("path")) == "input" and args.get("path"):
        out.append({"kind": "file_exists", "path": args["path"], "timeout_sec": 8.0, "interval_ms": 200})
    return out


def _propagate_params_into_steps(steps: list[dict[str, Any]], pb: _ParamBuilder) -> None:
    """Propagate scalar param literals to every non-structural arg occurrence across steps."""
    # Build list of (value, param_name) sorted by descending string length to replace specific strings first.
    string_params = sorted(
        [(v, k) for k, v in pb.param_defaults.items() if isinstance(v, str) and 2 <= len(v) <= 200 and k not in ("output_filename",)],
        key=lambda kv: -len(kv[0]),
    )
    # For output_filename basename -> also bind embedded `${...}` if not already path_join bound?
    # Keep output_filename out of substring replacement to avoid rewriting unrelated paths; exact output path already bound.

    def _walk(val: Any, key_hint: str) -> Any:
        if isinstance(val, dict):
            return {kk: _walk(vv, str(kk)) for kk, vv in val.items()}
        if isinstance(val, list):
            return [_walk(x, key_hint) for x in val]
        if isinstance(val, str):
            if not val or key_hint in _NO_SUBSTR_KEYS or val.startswith("${"):
                return val
            # Exact match first
            for sv, pname in string_params:
                if val == sv:
                    return "${params." + pname + "}"
            # Substring replacement only for semantic tokens (keyword / filter string), never inside URLs or Windows paths.
            if "${" not in val and not val.startswith(("http://", "https://")) and not re.match(r"^[A-Za-z]:[\\/]", val):
                out_s = val
                for sv, pname in string_params:
                    if pname in ("search_keyword",) and len(sv) >= 2 and sv in out_s:
                        out_s = out_s.replace(sv, "${params." + pname + "}")
                return out_s
            return val
        return val

    for node in steps:
        if node.get("type") == "step" and isinstance(node.get("args"), dict):
            node["args"] = _walk(node["args"], "args")


def _safe_snapshot_for_baseline(args: dict[str, Any]) -> dict[str, Any]:
    """Keep only compact baseline arg summary in metadata (never large table rows copied per step)."""
    out = {}
    for k, v in list((args or {}).items())[:20]:
        if isinstance(v, str):
            out[k] = v[:200]
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, list):
            out[k] = f"[{len(v)}项]"
        elif isinstance(v, dict):
            out[k] = "{…}"
    return out


def _auto_title(goal: str, main_items: list[dict[str, Any]], pb: _ParamBuilder) -> str:
    g = re.sub(r"^(?:智能体|智能任务|agent)\s*[：:]\s*", "", str(goal or "").strip(), flags=re.I)
    g = re.split(r"[。！？\n]", g)[0].strip()
    if 4 <= len(g) <= 30:
        return g
    if pb.order:
        first_label = pb.param_ui.get(pb.order[0], {}).get("label") or ""
        if first_label and len(first_label) <= 20:
            return f"{first_label}自动化流程"[:30]
    return "AI 沉淀自动化流程"


# --------------------------------------------------------------------------- Batch conversion ("改成批量执行")

def to_batch_flow(source_flow: dict[str, Any], registry, *, target_node_id: str | None = None,
                  item_param: str = "batch_items", max_iterations: int = 200) -> dict[str, Any]:
    """Wrap a flow's steps into a real `for_each` loop over `params.batch_items`.

    - Input item path/URL parameter of target step becomes `${item}`.
    - Output file paths inside the loop are made item-specific (`<item_stem>_结果<ext>` inside
      `params.output_dir`) so batch items never overwrite each other's outputs!
    - Preserves parameter schema of non-target parameters.
    Returns candidate flow dict (not persisted; caller passes to `store.save_version` or `save_new`).
    """
    import copy
    doc = copy.deepcopy(source_flow)
    props = doc.setdefault("inputs_schema", {"type": "object", "properties": {}, "required": []}).setdefault("properties", {})
    max_iterations = max(1, min(int(max_iterations or 200), 1000))

    # Choose which step's input argument receives `${item}`.
    candidates: list[tuple[dict[str, Any], str]] = []
    for node, _p, _pl, _i in flow_protocol.iter_nodes(doc):
        if node.get("type") == "step":
            if target_node_id and node.get("id") != target_node_id:
                continue
            for k, v in (node.get("args") or {}).items():
                if k in ("path", "url", "directory") and isinstance(v, str) and not v.startswith("${item}"):
                    candidates.append((node, k))
                    break
    if not candidates:
        return {"ok": False, "error": "该流程没有找到可按单项批量替换的文件路径/网址/文件夹参数，未生成批量流程。"}

    target_step, target_key = candidates[0]
    orig_arg_val = target_step["args"].get(target_key)

    # Find baseline default item for batch_items parameter: extract from default of bound param or literal.
    default_item = ""
    if isinstance(orig_arg_val, str) and orig_arg_val.startswith("${params.") and orig_arg_val.endswith("}"):
        inner_p = orig_arg_val[len("${params."):-1]
        default_item = str((props.get(inner_p) or {}).get("default") or "")
    elif isinstance(orig_arg_val, str):
        default_item = orig_arg_val
    default_items = [default_item] if default_item else []

    # Remove single-item-only parameter from required/defaults? Keep it (may be used outside target),
    # and add `batch_items` array param + `output_suffix` for collision-free per-item filenames.
    props[item_param] = {
        "type": "array", "title": "批量项目列表（路径/网址）",
        "description": "要批量处理的文件路径或网址列表，每项一个（也可输入多行/逗号分隔文本由界面转换）",
        "items": {"type": "string", "maxLength": 1000}, "minItems": 1, "maxItems": max_iterations,
        "default": default_items,
    }
    doc.setdefault("param_ui", {})[item_param] = {
        "label": "批量处理项目列表", "ui": "textarea",
        "help": f"每行一个路径或网址（至少 1 个，最多 {max_iterations} 个）；运行时会逐个循环处理。",
    }

    # Find output file paths in body to make them unique per item (`file_stem(item) + output_suffix`).
    # Determine suffix from any existing output_filename parameter or literal output arg.
    suffix_default = "_结果"
    for pname, sch in props.items():
        if pname.startswith("output_filename") and isinstance(sch.get("default"), str) and sch["default"]:
            ext = os.path.splitext(sch["default"])[1]
            if ext:
                suffix_default = "_结果" + ext
            break
    if suffix_default == "_结果":
        for n in (target_step,):
            for k, v in (n.get("args") or {}).items():
                if k in ("path",) and isinstance(v, str) and "${" not in v:
                    ext = os.path.splitext(v)[1]
                    if ext:
                        suffix_default = "_结果" + ext

    props["output_suffix"] = {
        "type": "string", "title": "批量输出文件名后缀",
        "description": "每个批量项目的输出文件名为「原文件名去扩展名 + 此后缀」，防止互相覆盖",
        "default": suffix_default, "maxLength": 80,
    }
    doc["param_ui"]["output_suffix"] = {
        "label": "批量输出后缀", "ui": "text", "help": f"默认「{suffix_default}」，例如输入 A.pdf 产出 A_结果.xlsx。",
    }

    # Rewrite target arg to `${item}` and output file paths inside steps body.
    body_nodes = []
    for n in doc.get("steps") or []:
        nn = copy.deepcopy(n)
        if nn.get("type") == "step":
            tool = nn.get("tool") or ""
            is_t = (nn.get("id") == target_step.get("id"))
            new_args = {}
            for k, v in (nn.get("args") or {}).items():
                if is_t and k == target_key:
                    new_args[k] = "${item}"
                elif tool in _WRITE_PATH_TOOLS and k == "path":
                    # Per-item output path: `<output_dir>/<file_stem(item)><output_suffix>` (or keep explicit output_dir if parameterized).
                    dir_expr = "${params.output_dir}" if "output_dir" in props else None
                    if dir_expr is None:
                        # Derive dir from current literal/template if possible; fallback to basename path dirname.
                        if isinstance(v, str) and "${" not in v and os.path.dirname(v):
                            dir_expr = None
                    if dir_expr:
                        new_args[k] = "${path_join(params.output_dir, concat(file_stem(item), params.output_suffix))}"
                    else:
                        # Put per-item outputs next to item itself (`dirname(item)`) when no single output_dir exists!
                        new_args[k] = "${path_join(dirname(item), concat(file_stem(item), params.output_suffix))}"
                else:
                    new_args[k] = v
            nn["args"] = new_args
            # Keep preconditions / wait conditions on the per-item input rather than the demo literal path.
            if isinstance(orig_arg_val, str) and orig_arg_val and not orig_arg_val.startswith("${"):
                for list_key in ("preconditions", "waits"):
                    if isinstance(nn.get(list_key), list):
                        for cond in nn[list_key]:
                            if isinstance(cond, dict):
                                for pk in ("path", "dir", "directory"):
                                    if cond.get(pk) == orig_arg_val:
                                        cond[pk] = "${item}"
        body_nodes.append(nn)

    loop_id = "batch_loop"
    # Ensure loop_id unique in flow
    existing_ids = {str(nd.get("id")) for nd in doc.get("steps") or []}
    while loop_id in existing_ids:
        loop_id += "_1"

    loop_node = {
        "id": loop_id, "type": "loop", "name": "批量循环（逐个处理 batch_items）",
        "mode": "for_each", "source": "${params.batch_items}",
        "item_var": "item", "index_var": "index", "max_iterations": max_iterations,
        "body": body_nodes, "enabled": True, "timeout_sec": round(min(900.0, max(60.0, max_iterations * 15.0)), 1),
        "on_error": {"action": "abort", "max_attempts": 1, "backoff_sec": 0.3},
        "note": f"批量执行：每次迭代变量 item 绑定到第 {target_key} 参数（{target_step.get('name') or target_step.get('tool')}）",
    }
    doc["steps"] = [loop_node]
    doc["data_dependencies"] = list(doc.get("data_dependencies") or []) + [
        {"from_step": None, "param": item_param, "to_step": target_step.get("id"),
         "arg_path": f"body.args.{target_key}", "expr": "${item}", "kind": "batch_loop_item"}
    ]
    # Remove `blocking_issues` if source was runnable; `validate_flow` will recompute authoritative blockers.
    doc["blocking_issues"] = []
    vrep = flow_protocol.validate_flow(doc, registry=registry)
    doc["blocking_issues"] = list(vrep.get("blocking_issues") or [])
    doc["runnable"] = bool(vrep.get("runnable"))
    doc["baseline_metrics"] = dict(doc.get("baseline_metrics") or {}, batch_enabled=True, batch_item_param=item_param)
    flow_protocol.finalize_revision(doc)
    return {"ok": bool(vrep.get("ok") or vrep.get("runnable")), "flow": doc, "errors": vrep.get("errors") or [],
            "runnable": doc["runnable"], "summary": f"已把流程改为批量循环执行：新增数组参数「批量处理项目列表」，每次迭代处理 ${{item}}（上限 {max_iterations} 项），输出文件名自动追加后缀防止覆盖。"}
