"""Phase 2 general tabular data tools (columns + rows model).

Shared table shape: {'columns': [str, ...], 'rows': [[val, ...], ...]}.
Transforms read optional 'input' or fall back to TaskContext slot 'last_table' (so chained
filter/sort/aggregate calls compose naturally), and update 'last_table' on success.
Pure in-memory transforms have no external side effects (risk_categories=()).
"""
from __future__ import annotations

import csv
import io
import math
import os
import re

from tool_registry import ToolError, ToolSpec
from tools_files import _atomic_write_bytes, _sha256_bytes, _err, _ok, safe_path, sha256_file

_MAX_ROWS = 50000
_MAX_COLS = 64
_INT_RE = re.compile(r"^-?\d+$")
_FLOAT_RE = re.compile(r"^-?\d+\.\d+$")


def _to_num(v):
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            f = float(s)
            return f if math.isfinite(f) else None
        except ValueError:
            return None
    return None


def _cell_value(raw: str):
    if _INT_RE.match(raw):
        try:
            return int(raw)
        except ValueError:
            return raw
    if _FLOAT_RE.match(raw):
        try:
            f = float(raw)
            return f if math.isfinite(f) else raw
        except ValueError:
            return raw
    return raw


def _normalize_input_table(raw) -> dict:
    if isinstance(raw, list):
        # Tolerate list of dicts defensively.
        cols: list[str] = []
        for item in raw:
            if isinstance(item, dict):
                for k in item.keys():
                    if k not in cols:
                        cols.append(str(k))
        rows = [[item.get(c) for c in cols] if isinstance(item, dict) else [] for item in raw]
        return {"columns": cols, "rows": rows}
    if not isinstance(raw, dict) or not isinstance(raw.get("columns"), list) or not isinstance(raw.get("rows"), list):
        raise ToolError("E_INVALID_TABLE", "input 必须包含 columns 数组与 rows 二维数组。", safe_to_fallback=True)
    cols = [str(c) for c in raw["columns"]]
    rows = []
    for r in raw["rows"]:
        if not isinstance(r, list):
            raise ToolError("E_INVALID_TABLE", "rows 中每一行必须是数组。", safe_to_fallback=True)
        if len(r) == len(cols):
            rows.append(r)  # values are immutable; transforms never edit cells
        else:
            row = list(r[:len(cols)])
            row.extend([""] * (len(cols) - len(row)))
            rows.append(row)
    return {"columns": cols, "rows": rows}


def _resolve_table(args, ctx) -> tuple[dict, str]:
    if isinstance(args.get("input"), dict):
        return _normalize_input_table(args["input"]), "input"
    if ctx.task_ctx is not None:
        slot = ctx.task_ctx.get_slot("last_table")
        if (isinstance(slot, dict) and isinstance(slot.get("columns"), list)
                and isinstance(slot.get("rows"), list)):
            cols = [str(c) for c in slot["columns"]]
            rows = slot["rows"]
            if all(isinstance(r, list) and len(r) == len(cols) for r in rows):
                # Shallow outer copy: sort/aggregate may replace the list but
                # never mutate cells, and the slot must stay atomic until commit.
                return {"columns": cols, "rows": list(rows)}, "last_table"
            return _normalize_input_table(slot), "last_table"
    raise ToolError("E_NO_TABLE_INPUT", "没有可用的输入表格（未传 input 且上下文中无 last_table）。", safe_to_fallback=True)


def _remember_table(ctx, columns: list[str], rows: list[list], source: str) -> None:
    if ctx.task_ctx is not None:
        ctx.task_ctx.set_slot("last_table", {"columns": columns, "rows": rows, "source": source})
        # The table already lives in last_table. Keeping another full deep
        # copy in the entity stack multiplied memory by the step count.
        ctx.task_ctx.remember_entity("table", f"{len(rows)}行数据", ref={"columns": list(columns)})


def _col_index(columns: list[str], name: str) -> int:
    try:
        return columns.index(name)
    except ValueError:
        raise ToolError("E_COLUMN_NOT_FOUND", f"列名不存在于当前表格中：{str(name)[:40]}", safe_to_fallback=True)


def _match_condition(val, cond: dict) -> bool:
    op = cond["op"]
    target = cond.get("value")
    if op == "eq":
        if isinstance(val, (int, float)) and not isinstance(val, bool) and isinstance(target, (int, float)) and not isinstance(target, bool):
            return val == target
        return val == target or (isinstance(val, str) and isinstance(target, str) and val == target)
    if op == "ne":
        return not _match_condition(val, {"op": "eq", "value": target})
    if op in ("gt", "gte", "lt", "lte"):
        a, b = _to_num(val), _to_num(target)
        if a is None or b is None:
            return False
        return {"gt": a > b, "gte": a >= b, "lt": a < b, "lte": a <= b}[op]
    if op == "contains":
        if val is None:
            return False
        return str(target) in str(val)
    if op == "in":
        if not isinstance(target, list):
            raise ToolError("E_INVALID_ARGS", "in 条件的 value 必须是数组。", safe_to_fallback=True)
        return val in target
    if op == "not_empty":
        return val is not None and str(val).strip() != ""
    return False


def _apply_filter(columns: list[str], rows: list[list], conditions: list[dict]) -> list[list]:
    for cond in conditions:
        idx = _col_index(columns, cond["column"])
        if cond["op"] == "in" and not isinstance(cond.get("value"), list):
            raise ToolError("E_INVALID_ARGS", "in 条件的 value 必须是数组。", safe_to_fallback=True)
        rows = [r for r in rows if _match_condition(r[idx], cond)]
    return rows


# --------------------------------------------------------------------- handlers

def _fn_from_csv(args, ctx):
    ctx.check()
    try:
        p = safe_path(args["path"], must_exist=True)
        if not os.path.isfile(p):
            return _err("E_NOT_FILE", "path 不是文件。")
        delim = args.get("delimiter") or ","
        # Stream, including the encoding fallback. Never commit a partial
        # table on a late decode error, cancellation or over-limit input.
        for enc in ("utf-8-sig", "gbk"):
            rows = []
            ragged_fixed = 0
            try:
                with open(p, encoding=enc, newline="") as f:
                    reader = csv.reader(f, delimiter=delim)
                    header = next(reader, None)
                    if not header:
                        return _err("E_EMPTY_CSV", "CSV 文件为空或没有表头。")
                    ncols = len(header)
                    if ncols > _MAX_COLS:
                        return _err("E_CSV_LIMIT", "CSV 超过 64 列，请先拆分文件。", fallback=False)
                    columns = [h if h.strip() else f"列{i + 1}" for i, h in enumerate(header)]
                    for raw_row in reader:
                        ctx.check()
                        if len(rows) >= _MAX_ROWS or len(raw_row) > _MAX_COLS:
                            return _err("E_CSV_LIMIT", "CSV 超过 5 万行或 64 列，请先拆分文件。", fallback=False)
                        row = [_cell_value(c) for c in raw_row[:ncols]]
                        if len(raw_row) != ncols:
                            ragged_fixed += 1
                        if len(row) < ncols:
                            row.extend([""] * (ncols - len(row)))
                        rows.append(row)
                break
            except UnicodeDecodeError:
                continue
        else:
            return _err("E_NOT_TEXT_FILE", "CSV 文件无法用 utf-8-sig 或 gbk 解码。")
        _remember_table(ctx, columns, rows, f"csv:{p}")
        return _ok({"columns": columns, "rows": rows, "row_count": len(rows),
                    "column_count": ncols, "ragged_fixed": ragged_fixed}, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_CSV_READ_FAILED", f"读取 CSV 失败（{type(exc).__name__}）")


def _verify_from_csv(args, env, vctx):
    data = env["data"]
    ok = (len(data["columns"]) == data["column_count"] and len(data["rows"]) == data["row_count"]
          and all(len(r) == data["column_count"] for r in data["rows"]))
    return {"verified": ok, "detail": "CSV 表结构行列数核对", "checks": [{"name": "shape_ok", "ok": ok}]}


def _fn_filter(args, ctx):
    ctx.check()
    try:
        table, src = _resolve_table(args, ctx)
        conditions = args.get("conditions") or []
        rows = _apply_filter(table["columns"], table["rows"], conditions)
        input_count = len(table["rows"])
        limit = int(args.get("limit", 50000))
        rows = rows[:limit]
        _remember_table(ctx, table["columns"], rows, f"filter({src})")
        return _ok({"columns": table["columns"], "rows": rows, "row_count": len(rows),
                    "input_row_count": input_count}, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_FILTER_FAILED", f"筛选失败（{type(exc).__name__}）")


def _verify_filter(args, env, vctx):
    data = env["data"]
    conditions = args.get("conditions") or []
    try:
        cols = data["columns"]
        for cond in conditions:
            idx = _col_index(cols, cond["column"])
            for r in data["rows"]:
                if not _match_condition(r[idx], cond):
                    return {"verified": False, "detail": "存在不满足筛选条件的行", "checks": []}
    except Exception as exc:
        return {"verified": False, "detail": f"筛选复核异常：{type(exc).__name__}", "checks": []}
    ok = data["row_count"] == len(data["rows"]) and data["row_count"] <= data["input_row_count"]
    return {"verified": ok, "detail": "逐行条件复核通过" if ok else "行数核对失败", "checks": [{"name": "rows_satisfy", "ok": ok}]}


def _cmp_rows(keys: list[dict]):
    def cmp(a, b):
        for k in keys:
            col = k["_idx"]
            desc = bool(k.get("descending", False))
            va, vb = a[col], b[col]
            if va is None and vb is None:
                continue
            if va is None:
                return 1  # None always last
            if vb is None:
                return -1
            na, nb = _to_num(va) if isinstance(va, (int, float)) and not isinstance(va, bool) else None, (
                _to_num(vb) if isinstance(vb, (int, float)) and not isinstance(vb, bool) else None)
            if na is not None and nb is not None:
                c = -1 if na < nb else (1 if na > nb else 0)
            elif isinstance(va, str) and isinstance(vb, str):
                c = -1 if va < vb else (1 if va > vb else 0)
            else:
                # Mixed types: numbers first, strings next, others last (deterministic by type name).
                ra = 0 if na is not None else (1 if isinstance(va, str) else 2)
                rb = 0 if nb is not None else (1 if isinstance(vb, str) else 2)
                if ra != rb:
                    c = -1 if ra < rb else 1
                else:
                    sa, sb = str(va), str(vb)
                    c = -1 if sa < sb else (1 if sa > sb else 0)
            if c != 0:
                return -c if desc else c
        return 0
    return cmp


def _sort_key(value):
    # Match _cmp_rows: descending only reverses comparisons within a type.
    if value is None:
        return (3, '')
    if isinstance(value, str):
        return (1, value)
    if type(value) in (int, float) and math.isfinite(value):
        return (0, value)
    return (2, str(value))


def _fn_sort(args, ctx):
    ctx.check()
    try:
        table, src = _resolve_table(args, ctx)
        keys = []
        for k in args["keys"]:
            keys.append({"_idx": _col_index(table["columns"], k["column"]), "descending": bool(k.get("descending", False))})
        # Stable least-significant-key first. Compute one key per cell,
        # not two conversions per comparison. Keep the independent verifier.
        rows = table['rows']
        for k in reversed(keys):
            ctx.check()
            idx = k['_idx']
            if k['descending']:
                # Matches _cmp_rows exactly: descending is the reverse of the
                # ascending order, while None always sorts last and equal values
                # keep their original (or less-significant-key) order.
                non_none = [row for row in rows if row[idx] is not None]
                none = [row for row in rows if row[idx] is None]
                non_none.sort(key=lambda row: _sort_key(row[idx]), reverse=True)
                rows = non_none + none
            else:
                rows.sort(key=lambda row: _sort_key(row[idx]))
        _remember_table(ctx, table["columns"], rows, f"sort({src})")
        return _ok({"columns": table["columns"], "rows": rows, "row_count": len(rows)}, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_SORT_FAILED", f"排序失败（{type(exc).__name__}）")


def _verify_sort(args, env, vctx):
    data = env["data"]
    try:
        keys = [{"_idx": data["columns"].index(k["column"]), "descending": bool(k.get("descending", False))}
                for k in args["keys"]]
    except ValueError:
        return {"verified": False, "detail": "排序列不存在", "checks": []}
    cmp = _cmp_rows(keys)
    rows = data["rows"]
    order_ok = all(cmp(rows[i], rows[i + 1]) <= 0 for i in range(len(rows) - 1))
    ok = order_ok and data["row_count"] == len(rows)
    return {"verified": ok, "detail": "多键排序顺序与行数复核", "checks": [{"name": "sorted_order", "ok": ok}]}


def _compute_aggregate(columns: list[str], rows: list[list], group_by: list[str], metrics: list[dict]) -> tuple[list[str], list[list]]:
    g_idx = [_col_index(columns, c) for c in group_by]
    out_cols = list(group_by)
    m_specs = []
    for i, m in enumerate(metrics):
        op = m["op"]
        col = m.get("column")
        if op != "count" and not col:
            raise ToolError("E_INVALID_ARGS", f"{op} 指标必须指定 column。", safe_to_fallback=True)
        idx = _col_index(columns, col) if col else None
        name = m.get("name") or (f"count" if op == "count" and not col else f"{op}_{col}")
        base = name
        k = 2
        while name in out_cols:
            name = f"{base}_{k}"
            k += 1
        out_cols.append(name)
        m_specs.append((op, idx))
    groups: dict[tuple, list[list]] = {}
    if not g_idx:
        groups[()] = list(rows)
    else:
        for r in rows:
            key = tuple(r[i] for i in g_idx)
            groups.setdefault(key, []).append(r)
    out_rows = []
    for key, grp in groups.items():
        out_row = list(key)
        for op, idx in m_specs:
            if op == "count":
                if idx is None:
                    out_row.append(len(grp))
                else:
                    out_row.append(sum(1 for r in grp if r[idx] is not None and str(r[idx]).strip() != ""))
            else:
                vals = []
                for r in grp:
                    v = _to_num(r[idx])
                    if v is not None:
                        try:
                            fv = float(v)
                        except OverflowError:
                            continue
                        if math.isfinite(fv):
                            vals.append(fv)
                if not vals:
                    out_row.append(None)
                elif op == "sum":
                    out_row.append(sum(vals))
                elif op == "avg":
                    out_row.append(sum(vals) / len(vals))
                elif op == "min":
                    out_row.append(min(vals))
                elif op == "max":
                    out_row.append(max(vals))
        out_rows.append(out_row)
    return out_cols, out_rows


def _fn_aggregate(args, ctx):
    ctx.check()
    try:
        table, src = _resolve_table(args, ctx)
        group_by = list(args.get("group_by") or [])
        metrics = list(args["metrics"])
        out_cols, out_rows = _compute_aggregate(table["columns"], table["rows"], group_by, metrics)
        _remember_table(ctx, out_cols, out_rows, f"aggregate({src})")
        result = _ok({"columns": out_cols, "rows": out_rows, "row_count": len(out_rows)}, committed=False)
        # Invocation-scoped, including the implicit last_table case. A global
        # cache keyed only by arguments mixed different sessions' inputs.
        result['_aggregate_source'] = table
        return result
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_AGGREGATE_FAILED", f"聚合失败（{type(exc).__name__}）")


def _rows_equal(a: list, b: list) -> bool:
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if x is None or y is None:
            if x is not None or y is not None:
                return False
        elif isinstance(x, (int, float)) and not isinstance(x, bool) and isinstance(y, (int, float)) and not isinstance(y, bool):
            if isinstance(x, int) and isinstance(y, int):
                if x != y:
                    return False
            else:
                try:
                    if abs(float(x) - float(y)) > 1e-6:
                        return False
                except OverflowError:
                    if x != y:
                        return False
        elif x != y:
            return False
    return True


def _verify_aggregate(args, env, vctx):
    data = env["data"]
    src = env.pop('_aggregate_source', None)
    if src is None:
        return {"verified": False, "detail": "找不到聚合输入快照以独立重算", "checks": []}
    try:
        exp_cols, exp_rows = _compute_aggregate(src["columns"], src["rows"], list(args.get("group_by") or []), list(args["metrics"]))
    except Exception as exc:
        return {"verified": False, "detail": f"重算异常：{type(exc).__name__}", "checks": []}
    ok = data["columns"] == exp_cols and len(data["rows"]) == len(exp_rows) and data["row_count"] == len(exp_rows)
    if ok:
        for r1, r2 in zip(data["rows"], exp_rows):
            if not _rows_equal(r1, r2):
                ok = False
                break
    return {"verified": ok, "detail": "纯 Python 独立重算各分组指标一致（容差 1e-6）" if ok else "独立重算结果不一致",
            "checks": [{"name": "recomputed_equal", "ok": ok}]}


def _fn_to_csv(args, ctx):
    ctx.check()
    try:
        p = safe_path(args["path"], must_exist=False, allow_missing_leaf=True)
        if args.get("input") is not None:
            table = _normalize_input_table(args["input"])
        else:
            cols = [str(c) for c in (args.get("columns") or [])]
            rows = []
            for r in (args.get("rows") or []):
                row = list(r[:len(cols)])
                row.extend([""] * (len(cols) - len(row)))
                rows.append(row)
            table = {"columns": cols, "rows": rows}
        columns = table["columns"]
        if args.get("columns") and args.get("input") is not None:
            keep = [_col_index(columns, c) for c in args["columns"]]
            out_cols = [columns[i] for i in keep]
            out_rows = [[r[i] for i in keep] for r in table["rows"]]
        else:
            out_cols = columns
            out_rows = table["rows"]
        buf = io.StringIO(newline="")
        writer = csv.writer(buf, lineterminator="\r\n")
        writer.writerow(out_cols)
        for r in out_rows:
            writer.writerow(["" if v is None else v for v in r])
        final_bytes = buf.getvalue().encode("utf-8-sig")
        existed = os.path.isfile(p)
        if existed:
            with open(p, "rb") as f:
                orig_bytes = f.read()
        else:
            orig_bytes = None
        orig_sha = _sha256_bytes(orig_bytes) if orig_bytes is not None else None
        ctx.check()
        _atomic_write_bytes(p, final_bytes)
        new_sha = sha256_file(p)
        if ctx.task_ctx is not None:
            if existed:
                def undo_csv_overwrite(_p=p, _b=bytes(orig_bytes), _s=orig_sha):
                    try:
                        _atomic_write_bytes(_p, _b)
                        ok = sha256_file(_p) == _s
                        return {"ok": ok, "verified": ok}
                    except Exception as exc:
                        return {"ok": False, "verified": False, "error": type(exc).__name__}
                ctx.task_ctx.record_undo("恢复被覆盖 CSV 的原字节", undo_csv_overwrite)
            else:
                def undo_csv_new(_p=p, _s=new_sha):
                    try:
                        if not os.path.exists(_p):
                            return {"ok": True, "verified": True}
                        if sha256_file(_p) != _s:
                            return {"ok": False, "verified": False, "error": "CSV 已被后续修改，拒绝删除"}
                        os.remove(_p)
                        ok = not os.path.exists(_p)
                        return {"ok": ok, "verified": ok}
                    except Exception as exc:
                        return {"ok": False, "verified": False, "error": type(exc).__name__}
                ctx.task_ctx.record_undo("删除本次新建 CSV（仅内容未变时）", undo_csv_new)
        return _ok({"path": p, "row_count": len(out_rows), "column_count": len(out_cols),
                    "size_bytes": len(final_bytes), "sha256": new_sha}, committed=True)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_CSV_WRITE_FAILED", f"写出 CSV 失败（{type(exc).__name__}）", committed=True, fallback=False)


def _verify_to_csv(args, env, vctx):
    data = env["data"]
    p = data["path"]
    if not os.path.isfile(p):
        return {"verified": False, "detail": "CSV 文件未生成", "checks": []}
    if sha256_file(p) != data["sha256"] or os.path.getsize(p) != data["size_bytes"]:
        return {"verified": False, "detail": "CSV 文件哈希或大小与写入不一致", "checks": []}
    src = args.get('input') or args
    cols = [str(c) for c in src['columns']]
    selected = args.get('columns') if args.get('input') else None
    try:
        indices = [_col_index(cols, c) for c in selected] if selected else list(range(len(cols)))
    except ToolError as exc:
        return {"verified": False, "detail": f"导出列校验失败：{exc.message}", "checks": []}
    with open(p, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        content_ok = (len(indices) == data['column_count'] and len(src['rows']) == data['row_count']
                      and next(reader, None) == [cols[i] for i in indices])
        for row in src['rows']:
            vctx.check()
            if next(reader, None) != ['' if i >= len(row) or row[i] is None else str(row[i]) for i in indices]:
                content_ok = False
                break
        content_ok = content_ok and next(reader, None) is None
    return {"verified": content_ok, "detail": "csv.reader 独立读回表头、行数与全部单元格一致" if content_ok else "CSV 读回内容不一致",
            "checks": [{"name": "csv_readback", "ok": content_ok}]}


def get_tool_specs() -> list[ToolSpec]:
    path_prop = {"type": "string", "minLength": 1, "maxLength": 1024}
    table_in = {"type": "object",
                "properties": {"columns": {"type": "array", "items": {"type": "string"}},
                               "rows": {"type": "array", "items": {"type": "array"}}}}
    table_out_props = {"columns": {"type": "array", "items": {"type": "string"}},
                       "rows": {"type": "array", "items": {"type": "array"}},
                       "row_count": {"type": "integer"}}
    return [
        ToolSpec(
            name="data_from_csv",
            description="读取本地 CSV 为统一表格结构 columns+rows（utf-8-sig 回退 gbk），首行为列名（空表头自动补 列i），数字字符串转 int/float，行宽不齐自动补齐或截断。超过 5 万行或 64 列拒绝处理；写入 last_table 供后续筛选/排序/聚合链式调用。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop,
                                       "delimiter": {"type": "string", "enum": [",", "\t", ";", "|"]}},
                        "required": ["path"]},
            output_schema={"type": "object", "required": ["columns", "rows", "row_count", "column_count"],
                           "properties": {**table_out_props, "column_count": {"type": "integer"},
                                          "ragged_fixed": {"type": "integer"}}},
            when_to_use=("需要把 CSV 文件加载成表格进行后续筛选/聚合/导出时",),
            risk_level="read", risk_categories=(), timeout_sec=30.0,
            verify=_verify_from_csv, recordable=False, replayable=False, parameterizable=False, fn=_fn_from_csv,
        ),
        ToolSpec(
            name="data_filter",
            description="按一组条件筛选表格行（列名必须在 columns 中；gt/gte/lt/lte 为有限数值比较，非数值行不入选；in 要求 value 为数组）。未传 input 时自动作用于上一次表格结果 last_table，支持多步筛选链式执行，无副作用。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"conditions": {"type": "array", "items": {
                            "type": "object", "additionalProperties": False,
                            "properties": {"column": {"type": "string"},
                                           "op": {"type": "string", "enum": ["eq", "ne", "gt", "gte", "lt", "lte", "contains", "in", "not_empty"]},
                                           "value": {}},
                            "required": ["column", "op"]}},
                                       "input": table_in,
                                       "limit": {"type": "integer", "minimum": 1, "maximum": 50000}}},
            output_schema={"type": "object", "required": ["columns", "rows", "row_count", "input_row_count"],
                           "properties": {**table_out_props, "input_row_count": {"type": "integer"}}},
            when_to_use=("需要按数值或文本条件筛选表格记录时", "需要在上一次筛选结果上继续叠加筛选时"),
            risk_level="low", risk_categories=(), timeout_sec=30.0,
            verify=_verify_filter, recordable=True, replayable=True, parameterizable=True, fn=_fn_filter,
        ),
        ToolSpec(
            name="data_sort",
            description="按一个或多个列键对表格做多键稳定排序（descending 可指定降序，None 始终排最后，数值按数值比较、字符串按字典序）。未传 input 时作用于 last_table 并更新 last_table，纯内存无副作用。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"keys": {"type": "array", "minItems": 1, "items": {
                            "type": "object", "additionalProperties": False,
                            "properties": {"column": {"type": "string"}, "descending": {"type": "boolean"}},
                            "required": ["column"]}},
                                       "input": table_in},
                        "required": ["keys"]},
            output_schema={"type": "object", "required": ["columns", "rows", "row_count"],
                           "properties": table_out_props},
            when_to_use=("需要对表格按单列或多列排序时",),
            risk_level="low", risk_categories=(), timeout_sec=30.0,
            verify=_verify_sort, recordable=True, replayable=True, parameterizable=True, fn=_fn_sort,
        ),
        ToolSpec(
            name="data_aggregate",
            description="对表格做分组与聚合（count/sum/avg/min/max），group_by 为空时输出一行总计，否则按分组键首次出现顺序输出；sum/avg/min/max 仅统计可转有限数值的单元格，无有效数值返回 null。未传 input 时作用于 last_table 并更新 last_table，验证器独立重算核对。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"group_by": {"type": "array", "items": {"type": "string"}},
                                       "metrics": {"type": "array", "minItems": 1, "items": {
                                           "type": "object", "additionalProperties": False,
                                           "properties": {"column": {"type": "string"},
                                                          "op": {"type": "string", "enum": ["count", "sum", "avg", "min", "max"]},
                                                          "name": {"type": "string"}},
                                           "required": ["op"]}},
                                       "input": table_in},
                        "required": ["metrics"]},
            output_schema={"type": "object", "required": ["columns", "rows", "row_count"],
                           "properties": table_out_props},
            when_to_use=("需要统计总数、求和、均值、极值或按类别汇总数据时",),
            risk_level="low", risk_categories=(), timeout_sec=30.0,
            verify=_verify_aggregate, recordable=True, replayable=True, parameterizable=False, fn=_fn_aggregate,
        ),
        ToolSpec(
            name="data_to_csv",
            description="把表格数据以 utf-8-sig（Excel 打开中文不乱码）原子写入 CSV 文件。覆盖前备份原字节支持撤销恢复原内容；新建文件仅在撤销时 sha256 未变才删除。验证器用 csv.reader 独立读回核对。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop,
                                       "columns": {"type": "array", "items": {"type": "string"}},
                                       "rows": {"type": "array", "items": {"type": "array"}},
                                       "input": table_in},
                        "required": ["path"]},
            precondition=lambda a, c: None if (isinstance(a.get("input"), dict) or (a.get("columns") is not None and a.get("rows") is not None)) else "需提供 input 表格或同时提供 columns 与 rows",
            output_schema={"type": "object", "required": ["path", "row_count", "column_count", "size_bytes", "sha256"],
                           "properties": {"path": {"type": "string"}, "row_count": {"type": "integer"},
                                          "column_count": {"type": "integer"}, "size_bytes": {"type": "integer"},
                                          "sha256": {"type": "string"}}},
            when_to_use=("需要把查询/整理后的表格导出为 Excel 可读的中文 CSV 时",),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=60.0,
            verify=_verify_to_csv, recordable=True, replayable=True, parameterizable=True, fn=_fn_to_csv,
            param_hints={"path": "CSV输出路径"},
        ),
    ]
