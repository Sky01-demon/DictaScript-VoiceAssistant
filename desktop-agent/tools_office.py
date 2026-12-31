"""Office/WPS Excel-Word COM tools (all COM execution delegated to office_com STA worker)."""
from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import sys
import re
import shutil
import tempfile
import zipfile

from tool_registry import ToolError, ToolSpec
import office_com
from office_com import progid_installed, run_office_session

LAYER = "app_api"

_WIN_FORBIDDEN = (r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)", r"D:\LegacyAutomation")
if sys.platform == "darwin":
    _h = os.path.expanduser("~")
    _FORBIDDEN_PATHS = (
        "/System", "/Library", "/Applications", "/usr", "/bin", "/sbin",
        "/etc", "/private/etc", "/var/db", "/private/var/db",
        "/dev",
        os.path.join(_h, ".Trash"),
        os.path.join(_h, "Library", "Keychains"),
        os.path.join(_h, "Library", "LaunchAgents"),
    )
else:
    _FORBIDDEN_PATHS = _WIN_FORBIDDEN
FORBIDDEN_ROOTS = tuple(os.path.normcase(os.path.abspath(p)) for p in _FORBIDDEN_PATHS)

_SHEET_BAD_CHARS = re.compile(r"[\[\]:\*\?/\\]")
_READ_STAT_CACHE: dict[str, tuple[int, int]] = {}
# Keep last WPS probe diagnostics inspectable without polluting tool data schemas.
LAST_DIAGNOSTICS: dict[str, object] = {}


# --------------------------------------------------------------------------- helpers
def _ok(data: dict) -> dict:
    return {"ok": True, "data": data, "verified": True, "side_effect_committed": True, "layer": LAYER}


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _check_path(path, *, must_exist: bool, for_write: bool = False, suffix: str | None = None) -> str:
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise ToolError("E_INVALID_ARGS", "文件路径无效。", layer=LAYER, safe_to_fallback=True)
    full = os.path.abspath(path)
    # Check both the literal path and the symlink-resolved real path so a
    # symlink into a protected root cannot bypass the guard.
    candidates = [full]
    try:
        real = os.path.realpath(full)
        if real != full:
            candidates.append(real)
    except Exception:
        pass
    for cand in candidates:
        low = os.path.normcase(os.path.abspath(cand))
        for root in FORBIDDEN_ROOTS:
            if low == root or low.startswith(root + os.sep):
                raise ToolError("E_FORBIDDEN_PATH", "禁止访问系统目录或受保护目录下的文件。", layer=LAYER, safe_to_fallback=True)
    if suffix and not full.lower().endswith(suffix.lower()):
        raise ToolError("E_INVALID_ARGS", f"文件路径必须以 {suffix} 结尾。", layer=LAYER, safe_to_fallback=True)
    if must_exist and not os.path.isfile(full):
        raise ToolError("E_FILE_NOT_FOUND", "目标文件不存在或不是普通文件。", layer=LAYER, safe_to_fallback=True)
    if for_write:
        parent = os.path.dirname(full)
        if not os.path.isdir(parent):
            raise ToolError("E_INVALID_ARGS", "目标文件的父目录不存在。", layer=LAYER, safe_to_fallback=True)
        if os.path.isdir(full):
            raise ToolError("E_INVALID_ARGS", "目标路径是目录而非文件。", layer=LAYER, safe_to_fallback=True)
    return full


def _sanitize_sheet_name(name) -> str:
    s = _SHEET_BAD_CHARS.sub("_", str(name or "数据")).strip() or "数据"
    return s[:31]


def _norm_value(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        if math.isnan(v) or math.isinf(v):
            return str(v)
        if v.is_integer() and abs(v) < 1e15:
            return int(v)
        return v
    if isinstance(v, str):
        return v[:10000]
    if isinstance(v, (datetime.datetime, datetime.date, datetime.time)):
        return str(v)
    return str(v)[:10000]


def _cell_for_write(v):
    if v is None or isinstance(v, (bool, str, int)):
        return v
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ToolError("E_INVALID_ARGS", "表格单元格不允许非有限数值（inf/NaN）。", layer=LAYER, safe_to_fallback=True)
        return v
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))[:10000]
    raise ToolError("E_INVALID_ARGS", "表格单元格仅支持字符串、数值、布尔或空值。", layer=LAYER, safe_to_fallback=True)


def _matrix_from_used(val) -> list[list]:
    if val is None:
        return []
    if isinstance(val, (tuple, list)):
        if not val:
            return []
        if isinstance(val[0], (tuple, list)):
            return [[_norm_value(c) for c in row] for row in val]
        return [[_norm_value(c) for c in val]]
    return [[_norm_value(val)]]


def _parse_table(matrix: list[list]) -> tuple[list[str], list[list]]:
    if not matrix:
        return [], []
    ncols = max(len(r) for r in matrix)
    padded = [list(r) + [None] * (ncols - len(r)) for r in matrix]
    first = padded[0]
    non_empty = [c for c in first if c is not None and str(c).strip() != ""]
    all_empty_first = len(non_empty) == 0
    # Valid header: at least one non-empty string and not a pure numeric data row.
    has_str = any(isinstance(c, str) and c.strip() for c in first)
    non_num_only = not all(isinstance(c, (int, float)) and not isinstance(c, bool) or c is None for c in first)
    if has_str and non_num_only:
        columns: list[str] = []
        seen: set[str] = set()
        for i, c in enumerate(first):
            name = str(c).strip() if c is not None and str(c).strip() else f"列{i + 1}"
            if name in seen:
                name = f"列{i + 1}"
            base = name
            k = 2
            while name in seen:
                name = f"{base}_{k}"
                k += 1
            seen.add(name)
            columns.append(name[:100])
        rows = padded[1:]
    else:
        columns = [f"列{i + 1}" for i in range(ncols)]
        rows = padded[1:] if all_empty_first else padded
    # Trim trailing completely empty rows? Keep rows faithful except fully trailing empties.
    return columns, rows


def _candidate_progids(app_arg: str, kind: str) -> list[str]:
    if kind == "sheet":
        mapping = {"excel": "Excel.Application", "wps": "Ket.Application"}
        order = ["Excel.Application", "Ket.Application"] if app_arg in (None, "auto") else [mapping[app_arg]]
    else:
        mapping = {"word": "Word.Application", "wps": "Kwps.Application"}
        order = ["Word.Application", "Kwps.Application"] if app_arg in (None, "auto") else [mapping[app_arg]]
    avail = [p for p in order if progid_installed(p)]
    if not avail:
        raise ToolError("E_APP_UNAVAILABLE", "所需的 Office/WPS 组件未安装或未注册。", layer=LAYER, safe_to_fallback=True)
    return avail


def _open_workbook(app, session, path: str, readonly: bool):
    wbs = app.Workbooks
    last_exc = None
    for attempt in range(3):
        try:
            if attempt == 0:
                wb = wbs.Open(path, UpdateLinks=0, ReadOnly=readonly, AddToMru=False)
            elif attempt == 1:
                wb = wbs.Open(path, 0, readonly)
            else:
                wb = wbs.Open(path)
            session["wbs"].append(wb)
            return wb
        except Exception as exc:
            last_exc = exc
    raise last_exc or RuntimeError("无法打开工作簿")


def _open_doc_readonly(app, session, path: str):
    last_exc = None
    for attempt in range(3):
        try:
            if attempt == 0:
                doc = app.Documents.Open(path, ConfirmConversions=False, ReadOnly=True, AddToRecentFiles=False)
            elif attempt == 1:
                doc = app.Documents.Open(path, False, True)
            else:
                doc = app.Documents.Open(path)
            session["docs"].append(doc)
            return doc
        except Exception as exc:
            last_exc = exc
    raise last_exc or RuntimeError("无法打开文档")


def _get_sheet(wb, sheet_name: str | None):
    sheets = wb.Worksheets
    if sheet_name:
        try:
            ws = sheets.Item(str(sheet_name))
            # Touch Name so a non-existent sheet raising on Item is handled cleanly.
            _ = ws.Name
            return ws, str(ws.Name)
        except Exception:
            raise ToolError("E_SHEET_NOT_FOUND", f"工作簿中不存在名为“{str(sheet_name)[:40]}”的工作表。",
                            layer=LAYER, safe_to_fallback=True)
    ws = sheets.Item(1)
    return ws, str(ws.Name)


def _read_sheet_via_progid(progid: str, path: str, sheet_name: str | None, max_rows: int,
                           timeout: float = 60.0):
    if sys.platform == "darwin":
        import macos_office
        try:
            r = macos_office.sheet_read(path, sheet_name=sheet_name, max_rows=max_rows)
        except KeyError as exc:
            raise ToolError("E_SHEET_NOT_FOUND", f"未找到工作表：{sheet_name}", layer=LAYER, safe_to_fallback=True) from exc
        except macos_office.MacroFormatError as exc:
            raise ToolError("E_SHEET_READ_FAILED", str(exc), layer=LAYER, safe_to_fallback=True) from exc
        # 与 Windows 相同的表头判定（_parse_table）：保留首行原始类型（数值首行不当表头）。
        raw_first = r.get("raw_first_row")
        if raw_first is not None and (raw_first or r["rows"]):
            matrix = [list(raw_first)] + [list(x) for x in r["rows"]]
        elif r["columns"] or r["rows"]:
            matrix = [list(r["columns"])] + [list(x) for x in r["rows"]]
        else:
            matrix = []
        cols, rows = _parse_table(matrix) if matrix else ([], [])
        truncated = bool(r["truncated"])
        if len(rows) > max_rows:
            truncated = True
            rows = rows[:max_rows]
        return {
            "sheet": r["sheet_name"],
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "column_count": len(cols),
            "truncated": truncated,
        }
    def body(app, session):
        wb = _open_workbook(app, session, path, True)
        ws, real_name = _get_sheet(wb, sheet_name)
        used = ws.UsedRange
        matrix = _matrix_from_used(used.Value)
        cols, rows = _parse_table(matrix)
        truncated = len(rows) > max_rows
        rows = rows[:max_rows]
        return {
            "sheet": real_name,
            "columns": cols,
            "rows": rows,
            "row_count": len(rows),
            "column_count": len(cols),
            "truncated": truncated,
        }

    return run_office_session(progid, body, timeout=timeout)


def _find_first_existing_sheet(wb):
    return wb.Worksheets.Item(1)


def _last_nonempty_row(matrix: list[list]) -> int:
    last = 0
    for idx, row in enumerate(matrix, start=1):
        if any(c is not None and str(c) != "" for c in row):
            last = idx
    return last


# --------------------------------------------------------------------------- undo helpers
def _register_write_undo(ctx, path: str, existed_before: bool, written_sha: str | None,
                          original_bytes: bytes | None = None) -> None:
    """登记撤销动作。

    ``original_bytes`` 是写入前抓取的原文件内容（不再从磁盘重读 —— 写入之后
    磁盘上已经是新内容，重读会备份出错误的数据）。
    """
    tctx = getattr(ctx, "task_ctx", None)
    if tctx is None:
        return
    if existed_before:
        if original_bytes is None:
            return  # 没有写入前的原始字节，无法安全撤销：不登记假的撤销
        bak_fd, bak_path = tempfile.mkstemp(prefix="ds_office_bak_", suffix=".tmp")
        try:
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(bak_fd, 0o600)
            except OSError:
                pass
            with os.fdopen(bak_fd, "wb") as f:
                bak_fd = -1
                f.write(original_bytes)
                try:
                    f.flush()
                    os.fsync(f.fileno())
                except OSError:
                    pass
            orig_sha = hashlib.sha256(original_bytes).hexdigest()

            def undo_restore(p=path, b=bak_path, sha=orig_sha):
                try:
                    if not os.path.isfile(b):
                        return {"ok": False, "error": "备份文件已不存在，无法恢复。"}
                    tmp = p + ".undo_tmp"
                    with open(b, "rb") as src, open(tmp, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                        try:
                            dst.flush()
                            os.fsync(dst.fileno())
                        except OSError:
                            pass
                    os.replace(tmp, p)
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass
                    ok = os.path.isfile(p) and _sha256_file(p) == sha
                    if ok:
                        try:
                            os.remove(b)
                        except OSError:
                            pass
                    return {"ok": ok, "verified": ok} if ok else {"ok": False, "error": "恢复后哈希校验不一致。"}
                except Exception as exc:
                    return {"ok": False, "error": f"恢复原文件失败：{type(exc).__name__}"}
            tctx.record_undo("恢复原文件", undo_restore)
        except BaseException:
            if bak_fd >= 0:
                try:
                    os.close(bak_fd)
                except OSError:
                    pass
            try:
                if os.path.exists(bak_path):
                    os.remove(bak_path)
            except OSError:
                pass
            raise
    else:
        def undo_remove_new(p=path, sha=written_sha):
            try:
                if not os.path.isfile(p):
                    return {"ok": False, "error": "新建文件已不存在。"}
                if not sha or _sha256_file(p) != sha:
                    return {"ok": False, "error": "文件已被后续修改，为保护数据不删除该文件。"}
                os.remove(p)
                return {"ok": not os.path.exists(p), "verified": not os.path.exists(p)}
            except Exception as exc:
                return {"ok": False, "error": f"撤销新建文件失败：{type(exc).__name__}"}
        tctx.record_undo("删除本次新建的文件", undo_remove_new)


def _verify_last_table(args: dict, env: dict, vctx) -> dict:
    data = env.get("data") or {}
    path = str(data.get("path") or args.get("path") or "")
    checks = []
    try:
        exists = os.path.isfile(path)
        checks.append({"name": "file_exists", "ok": exists})
        if not exists:
            return {"verified": False, "detail": "读取后文件不存在", "checks": checks}
        stat = os.stat(path)
        prev = _READ_STAT_CACHE.get(os.path.abspath(path))
        unchanged = (prev is not None and prev == (stat.st_mtime_ns, stat.st_size))
        checks.append({"name": "readonly_mtime_size_unchanged", "ok": unchanged})
        r_ok = data.get("row_count") == len(data.get("rows") or []) and data.get("column_count") == len(data.get("columns") or [])
        checks.append({"name": "shape_consistent", "ok": r_ok})
        ok = bool(exists and unchanged and r_ok)
        return {"verified": ok, "detail": "只读校验通过（原文件大小与修改时间未变）" if ok else "只读校验失败：原文件元数据变化或行列计数不一致",
                "checks": checks}
    except Exception as exc:
        return {"verified": False, "detail": f"验证异常：{type(exc).__name__}", "checks": checks}


# --------------------------------------------------------------------------- tool implementations
def _office_available(args, ctx):
    ctx.check()
    sheet_apps = [p for p in office_com.SHEET_PROGIDS if progid_installed(p)]
    doc_apps = [p for p in office_com.DOC_PROGIDS if progid_installed(p)]
    data = {
        "sheet_apps": sheet_apps,
        "doc_apps": doc_apps,
        "preferred_sheet": sheet_apps[0] if sheet_apps else "",
        "preferred_doc": doc_apps[0] if doc_apps else "",
    }
    env = _ok(data)
    env["side_effect_committed"] = False
    return env


def _verify_available(args, env, vctx):
    d = env.get("data") or {}
    sheets = [p for p in office_com.SHEET_PROGIDS if progid_installed(p)]
    docs = [p for p in office_com.DOC_PROGIDS if progid_installed(p)]
    ok = d.get("sheet_apps") == sheets and d.get("doc_apps") == docs
    return {"verified": ok, "detail": "注册表 ProgID 复核一致" if ok else "注册表 ProgID 复核不一致", "checks": [{"name": "progid_registry", "ok": ok}]}


def _office_sheet_read(args, ctx):
    ctx.check()
    path = _check_path(args.get("path"), must_exist=True)
    sheet = args.get("sheet") or None
    max_rows = int(args.get("max_rows", 5000))
    progid_list = _candidate_progids("auto", "sheet")
    st_before = os.stat(path)
    _READ_STAT_CACHE[path] = (st_before.st_mtime_ns, st_before.st_size)
    last_err: Exception | None = None
    for progid in progid_list:
        ctx.check()
        try:
            part = _read_sheet_via_progid(progid, path, sheet, max_rows, timeout=min(60.0, max(15.0, ctx.remaining(60.0))))
            used = "openpyxl" if sys.platform == "darwin" else progid
            data = {"path": path, **part, "app_used": used}
            ctx.task_ctx and ctx.task_ctx.set_slot("last_table", {"columns": data["columns"], "rows": data["rows"], "source": path})
            if ctx.task_ctx is not None:
                ctx.task_ctx.remember_entity("table", f"{data['row_count']}行数据",
                                            ref={"columns": data["columns"], "rows": data["rows"]})
            return _ok(data)
        except ToolError as exc:
            last_err = exc
            if exc.code == "E_SHEET_NOT_FOUND":
                raise
        except Exception as exc:
            last_err = exc
            # Keep before-state snapshot consistent if a failed progid touched nothing.
            st_now = os.stat(path)
            _READ_STAT_CACHE[path] = (st_now.st_mtime_ns, st_now.st_size)
    raise ToolError("E_SHEET_READ_FAILED", f"读取工作簿失败（{type(last_err).__name__}）。", layer=LAYER, safe_to_fallback=True)


def _verify_sheet_write(args, env, vctx):
    data = env.get("data") or {}
    path = str(data.get("path") or "")
    checks = []
    try:
        if not os.path.isfile(path):
            return {"verified": False, "detail": "写出的 xlsx 文件不存在", "checks": checks}
        size_ok = os.path.getsize(path) == data.get("size_bytes")
        sha_ok = _sha256_file(path) == data.get("sha256")
        checks.append({"name": "size", "ok": size_ok})
        checks.append({"name": "sha256", "ok": sha_ok})
        zip_ok = False
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                zip_ok = "xl/workbook.xml" in zf.namelist()
        checks.append({"name": "xlsx_zip_structure", "ok": zip_ok})
        content_ok = False
        detail = ""
        if size_ok and sha_ok and zip_ok:
            progid = str(data.get("app_used") or "Excel.Application")
            try:
                # Independent fresh read-only COM open to compare written content.
                back = _read_sheet_via_progid(progid, path, data.get("sheet_name"), max(1, len(args.get("rows") or [])) + 5,
                                              timeout=min(12.0, vctx.remaining(12.0)))
                exp_cols = list(args.get("columns") or [])
                exp_rows = [[_norm_value(_cell_for_write(c)) for c in (list(r)[:len(exp_cols)] + [None] * max(0, len(exp_cols) - len(r)))]
                            for r in (args.get("rows") or [])]
                got_cols = back["columns"]
                got_rows = back["rows"]
                cols_ok = got_cols == exp_cols
                if len(exp_rows) <= 500:
                    rows_ok = got_rows[:len(exp_rows)] == exp_rows and back["row_count"] == len(exp_rows)
                else:
                    rows_ok = back["row_count"] >= len(exp_rows) and got_rows[:5] == exp_rows[:5] and got_rows[len(exp_rows) - 5:len(exp_rows)] == exp_rows[-5:]
                content_ok = bool(cols_ok and rows_ok)
                detail = "" if content_ok else f"表头/数据比对不一致（cols_ok={cols_ok}, rows_ok={rows_ok}, 读回行数={back['row_count']}）"
            except Exception as exc:
                detail = f"独立只读 COM 回读异常：{type(exc).__name__}: {str(exc)[:80]}"
        checks.append({"name": "com_readback_content", "ok": content_ok})
        ok = all(c["ok"] for c in checks)
        return {"verified": ok, "detail": "独立只读回读与哈希校验一致" if ok else (detail or "文件哈希/结构校验失败"), "checks": checks}
    except Exception as exc:
        return {"verified": False, "detail": f"验证器异常：{type(exc).__name__}", "checks": checks}


def _mac_commit_state(path: str, before_sha: str | None) -> bool:
    """True if the file on disk differs from its pre-call content (or appeared)."""
    try:
        if not os.path.isfile(path):
            return before_sha is not None
        return _sha256_file(path) != before_sha
    except Exception:
        return True


def _office_sheet_write(args, ctx):
    ctx.check()
    path = _check_path(args.get("path"), must_exist=False, for_write=True, suffix=".xlsx")
    columns = [str(c) for c in (args.get("columns") or [])]
    if not columns or len(columns) > 64:
        raise ToolError("E_INVALID_ARGS", "表头列数须在 1..64 之间。", layer=LAYER, safe_to_fallback=True)
    raw_rows = args.get("rows") or []
    if len(raw_rows) > 50000:
        raise ToolError("E_INVALID_ARGS", "数据行数不能超过 50000。", layer=LAYER, safe_to_fallback=True)
    ncols = len(columns)
    norm_rows: list[tuple] = []
    for r in raw_rows:
        if not isinstance(r, list):
            raise ToolError("E_INVALID_ARGS", "每行必须是数组。", layer=LAYER, safe_to_fallback=True)
        vals = [_cell_for_write(c) for c in r[:ncols]]
        if len(vals) < ncols:
            vals.extend([None] * (ncols - len(vals)))
        norm_rows.append(tuple(vals))

    sheet_name = _sanitize_sheet_name(args.get("sheet_name") or "数据")
    existed_before = os.path.isfile(path)
    orig_bytes = None
    if existed_before:
        try:
            with open(path, "rb") as _f:
                orig_bytes = _f.read()
        except OSError:
            orig_bytes = None

    if sys.platform == "darwin":
        import macos_office
        before_sha = hashlib.sha256(orig_bytes).hexdigest() if orig_bytes is not None else None
        try:
            res = macos_office.sheet_write(path, columns, [list(r) for r in norm_rows], sheet_name=sheet_name)
        except BaseException as exc:
            changed = _mac_commit_state(path, before_sha)
            if not isinstance(exc, Exception):
                raise
            raise ToolError("E_SHEET_WRITE_FAILED", f"写入工作簿失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=not changed) from exc
        # 文件字节已落盘：后续任何失败都必须标记已提交、不可回退。
        try:
            sha = res["sha256"]
            size_b = res["size_bytes"]
            _register_write_undo(ctx, path, existed_before, sha, original_bytes=orig_bytes)
            # output_schema 只允许 path/sheet_name/row_count/column_count/
            # size_bytes/sha256/app_used（columns 不在其中）
            data = {
                "path": path,
                "sheet_name": res["sheet_name"],
                "row_count": len(raw_rows),
                "column_count": len(columns),
                "size_bytes": size_b,
                "sha256": sha,
                "app_used": "openpyxl",
            }
            if ctx.task_ctx is not None:
                ctx.task_ctx.set_slot("last_table", {"columns": columns, "rows": [list(r) for r in norm_rows], "source": path})
            return _ok(data)
        except Exception as exc:
            raise ToolError("E_SHEET_WRITE_FAILED",
                            f"工作簿已写入但收尾登记失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=False) from exc

    progid_list = _candidate_progids(args.get("app") or "auto", "sheet")
    # Windows path backup (kept identical to previous behaviour).
    orig_bak = ""
    if existed_before:
        orig_fd, orig_bak = tempfile.mkstemp(prefix="ds_office_orig_", suffix=".tmp")
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(orig_fd, 0o600)
        except OSError:
            pass
        with os.fdopen(orig_fd, "wb") as dst, open(path, "rb") as src:
            shutil.copyfileobj(src, dst)
            try:
                dst.flush()
                os.fsync(dst.fileno())
            except OSError:
                pass
    last_exc: Exception | None = None
    committed = False
    for progid in progid_list:
        ctx.check()
        tmp_fd, tmp_xlsx = tempfile.mkstemp(prefix="ds_office_out_", suffix=".xlsx", dir=os.path.dirname(path))
        os.close(tmp_fd)
        try:
            os.remove(tmp_xlsx)
        except OSError:
            pass
        try:
            def body(app, session, p_out=tmp_xlsx):
                wb = app.Workbooks.Add()
                session["wbs"].append(wb)
                ws = wb.Worksheets.Item(1)
                ws.Name = sheet_name
                all_rows = [tuple(columns)] + norm_rows
                # Write non-string scalars in bulk, then set text-formatted NumberFormat='@' for string cells
                # so numeric-looking strings ('8', '007' IDs/codes) are NOT silently coerced to numbers.
                bulk_rows = []
                string_cells = []
                for ri, row in enumerate(all_rows, start=1):
                    brow = []
                    for ci, val in enumerate(row, start=1):
                        if isinstance(val, str):
                            brow.append(None)
                            string_cells.append((ri, ci, val))
                        else:
                            brow.append(val)
                    bulk_rows.append(tuple(brow))
                rng = ws.Range(ws.Cells(1, 1), ws.Cells(len(all_rows), ncols))
                rng.Value = tuple(bulk_rows)
                for ri, ci, sval in string_cells:
                    cell = ws.Cells(ri, ci)
                    cell.NumberFormat = "@"
                    cell.Value = sval
                try:
                    session["own_pid"] = office_com.extract_own_pid(app)
                except Exception:
                    pass
                wb.SaveAs(p_out, FileFormat=51)
                wb.Close(SaveChanges=False)
                session["wbs"] = [w for w in session["wbs"] if w is not wb]
                return True

            run_office_session(progid, body, timeout=min(75.0, max(20.0, ctx.remaining(75.0))))
            if not os.path.isfile(tmp_xlsx):
                raise RuntimeError("SaveAs 未生成目标临时文件")
            os.replace(tmp_xlsx, path)
            committed = True
            sha = _sha256_file(path)
            size_b = os.path.getsize(path)
            # Custom undo registration (preserve exact pre-existing backup bytes).
            tctx = getattr(ctx, "task_ctx", None)
            if tctx is not None:
                if existed_before:
                    def undo_restore(p=path, b=orig_bak, sha0=None):
                        try:
                            orig = _sha256_file(b)
                            tmp_u = p + ".undo_tmp"
                            with open(b, "rb") as src, open(tmp_u, "wb") as dst:
                                shutil.copyfileobj(src, dst)
                            os.replace(tmp_u, p)
                            try:
                                os.chmod(p, 0o600)
                            except OSError:
                                pass
                            ok = os.path.isfile(p) and _sha256_file(p) == orig
                            if ok:
                                try:
                                    os.remove(b)
                                except OSError:
                                    pass
                            return {"ok": ok, "verified": ok}
                        except Exception as exc:
                            return {"ok": False, "error": f"撤销恢复失败：{type(exc).__name__}"}
                    tctx.record_undo("恢复原文件", undo_restore)
                else:
                    def undo_del(p=path, s=sha):
                        try:
                            if os.path.isfile(p) and _sha256_file(p) == s:
                                os.remove(p)
                                return {"ok": True, "verified": True}
                            return {"ok": False, "error": "文件已变化或不存在，未删除。"}
                        except Exception as exc:
                            return {"ok": False, "error": str(exc)[:120]}
                    tctx.record_undo("删除新建表格文件", undo_del)
            data = {
                "path": path,
                "sheet_name": sheet_name,
                "row_count": len(raw_rows),
                "column_count": ncols,
                "size_bytes": size_b,
                "sha256": sha,
                "app_used": progid,
            }
            return _ok(data)
        except Exception as exc:
            last_exc = exc
            committed = committed or False
            if not committed:
                try:
                    if os.path.exists(tmp_xlsx):
                        os.remove(tmp_xlsx)
                except OSError:
                    pass
                continue
            break
        finally:
            try:
                if os.path.exists(tmp_xlsx):
                    os.remove(tmp_xlsx)
            except OSError:
                pass
    if orig_bak and os.path.isfile(orig_bak):
        try:
            os.remove(orig_bak)
        except OSError:
            pass
    raise ToolError("E_SHEET_WRITE_FAILED", f"写入工作簿失败（{type(last_exc).__name__}），目标文件未被覆盖或已完成清理。",
                    layer=LAYER, safe_to_fallback=not committed)


def _office_sheet_append(args, ctx):
    ctx.check()
    path = _check_path(args.get("path"), must_exist=True, for_write=True)
    rows = args.get("rows") or []
    if not rows or len(rows) > 10000:
        raise ToolError("E_INVALID_ARGS", "追加行数须在 1..10000 之间。", layer=LAYER, safe_to_fallback=True)
    norm_rows = []
    max_w = 1
    for r in rows:
        if not isinstance(r, list) or not r:
            raise ToolError("E_INVALID_ARGS", "追加的每一行必须是非空数组。", layer=LAYER, safe_to_fallback=True)
        vals = tuple(_cell_for_write(c) for c in r)
        norm_rows.append(vals)
        max_w = max(max_w, len(vals))

    with open(path, "rb") as _f:
        orig_bytes = _f.read()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    if sys.platform == "darwin":
        import macos_office
        try:
            res = macos_office.sheet_append(path, [list(r) for r in norm_rows], sheet_name=args.get("sheet_name") or None)
        except macos_office.MacroFormatError as exc:
            changed = _mac_commit_state(path, orig_sha)
            raise ToolError("E_SHEET_APPEND_FAILED", str(exc),
                            layer=LAYER, safe_to_fallback=not changed) from exc
        except Exception as exc:
            changed = _mac_commit_state(path, orig_sha)
            raise ToolError("E_SHEET_APPEND_FAILED", f"追加工作簿失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=not changed) from exc
        # File bytes are now committed: report committed side effect and no fallback.
        try:
            # output_schema 只允许 path/added/total_rows/size_bytes/app_used
            added_n = int(res.get("appended_rows") or len(norm_rows))
            # 与 Windows 路径一致：登记撤销，可把工作簿恢复成追加前的字节。
            tctx = getattr(ctx, "task_ctx", None)
            if tctx is not None:
                def undo_append(p=path, b=orig_bytes, s=orig_sha):
                    try:
                        tmp_u = p + ".undo_tmp"
                        with open(tmp_u, "wb") as dst:
                            dst.write(b)
                            try:
                                dst.flush()
                                os.fsync(dst.fileno())
                            except OSError:
                                pass
                        os.replace(tmp_u, p)
                        try:
                            os.chmod(p, 0o600)
                        except OSError:
                            pass
                        ok = _sha256_file(p) == s
                        return {"ok": ok, "verified": ok}
                    except Exception as exc:  # noqa: BLE001
                        return {"ok": False, "error": str(exc)[:120]}
                tctx.record_undo("恢复原工作簿内容", undo_append)
            total_rows = int(res.get("total_rows") or 0)
            if not total_rows:
                # row_count only counts data rows (excluding header).
                total_rows = int(res.get("row_count") or 0) + 1
            data = {
                "path": path,
                "added": added_n,
                "total_rows": total_rows,
                "size_bytes": int(res.get("size_bytes") or 0),
                "app_used": "openpyxl",
            }
            return _ok(data)
        except Exception as exc:
            raise ToolError("E_SHEET_APPEND_FAILED",
                            f"追加已写入但收尾登记失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=False) from exc
    progid_list = _candidate_progids("auto", "sheet")
    last_exc: Exception | None = None
    committed = False
    for progid in progid_list:
        ctx.check()
        holder = {"orig_last": 0, "ncols": 0}
        try:
            def body(app, session):
                wb = _open_workbook(app, session, path, False)
                ws = _find_first_existing_sheet(wb)
                used = ws.UsedRange
                mat = _matrix_from_used(used.Value)
                orig_last = _last_nonempty_row(mat)
                holder["orig_last"] = orig_last
                holder["ncols"] = max_w
                start = orig_last + 1
                end = orig_last + len(norm_rows)
                rng = ws.Range(ws.Cells(start, 1), ws.Cells(end, max_w))
                # Pad rows to max_w rectangle
                rect = tuple(tuple(list(r) + [None] * (max_w - len(r))) for r in norm_rows)
                rng.Value = rect
                wb.Save()
                wb.Close(SaveChanges=False)
                session["wbs"] = [w for w in session["wbs"] if w is not wb]
                return True

            run_office_session(progid, body, timeout=min(60.0, max(20.0, ctx.remaining(60.0))))
            committed = True
            tctx = getattr(ctx, "task_ctx", None)
            if tctx is not None:
                def undo_append(p=path, b=orig_bytes, s=orig_sha):
                    try:
                        tmp_u = p + ".undo_tmp"
                        with open(tmp_u, "wb") as dst:
                            dst.write(b)
                        os.replace(tmp_u, p)
                        try:
                            os.chmod(p, 0o600)
                        except OSError:
                            pass
                        ok = _sha256_file(p) == s
                        return {"ok": ok, "verified": ok}
                    except Exception as exc:
                        return {"ok": False, "error": str(exc)[:120]}
                tctx.record_undo("恢复原工作簿内容", undo_append)
            data = {
                "path": path,
                "added": len(norm_rows),
                "total_rows": int(holder["orig_last"]) + len(norm_rows),
                "size_bytes": os.path.getsize(path),
                "app_used": progid,
            }
            return _ok(data)
        except Exception as exc:
            last_exc = exc
            if committed:
                break
    raise ToolError("E_SHEET_APPEND_FAILED", f"追加工作簿失败（{type(last_exc).__name__}）。",
                    layer=LAYER, safe_to_fallback=not committed)


def _verify_sheet_append(args, env, vctx):
    data = env.get("data") or {}
    path = str(data.get("path") or "")
    checks = []
    try:
        size_ok = os.path.isfile(path) and os.path.getsize(path) == data.get("size_bytes")
        checks.append({"name": "size", "ok": size_ok})
        if sys.platform == "darwin":
            # macOS：用 openpyxl 独立回读最后几行，逐格核对追加内容（不走 Windows COM）。
            content_ok = False
            detail = ""
            if size_ok:
                try:
                    import macos_office
                    added = int(data.get("added") or 0)
                    raw_rows = args.get("rows") or []
                    # 不用 sheet_read 的 5000 行上限，直接读末尾；并按共同宽度补齐短行。
                    tail_res = macos_office.sheet_tail(path, args.get("sheet_name") or None, added)
                    last_row = int(tail_res.get("last_row") or 0)
                    got_tail = tail_res.get("tail") or []
                    if added:
                        if len(raw_rows) < added:
                            detail = "追加参数行数与回读不一致"
                        width = max([len(r) for r in got_tail] + [len(r) for r in raw_rows[:added]] + [1])

                        def _pad(row):
                            vals = [_norm_value(c) for c in list(row)[:width]]
                            vals += [None] * max(0, width - len(vals))
                            return [None if v == "" else v for v in vals]

                        mismatch = []
                        for i, r in enumerate(raw_rows[:added]):
                            if i >= len(got_tail):
                                mismatch.append(i)
                                continue
                            exp_norm = _pad([_cell_for_write(c) for c in r])
                            if _pad(got_tail[i]) != exp_norm:
                                mismatch.append(i)
                        content_ok = (last_row == int(data.get("total_rows") or 0)
                                      and len(got_tail) == added and not mismatch)
                        if not content_ok and not detail:
                            detail = (f"追加回读核对不一致：last_row={last_row} "
                                      f"期望 {data.get('total_rows')}，mismatch={mismatch[:5]}")
                    else:
                        content_ok = True
                except Exception as exc:  # noqa: BLE001
                    detail = f"追加回读失败：{type(exc).__name__}"
            checks.append({"name": "append_readback", "ok": content_ok})
            ok = all(c["ok"] for c in checks)
            return {"verified": ok, "detail": "追加行数与末尾内容回读一致" if ok else detail, "checks": checks}
        content_ok = False
        detail = ""
        if size_ok:
            progid = str(data.get("app_used") or "Excel.Application")

            def raw_last(app, session):
                wb = _open_workbook(app, session, path, True)
                ws = wb.Worksheets.Item(1)
                mat = _matrix_from_used(ws.UsedRange.Value)
                last = _last_nonempty_row(mat)
                return last, mat

            last_row, mat = run_office_session(progid, raw_last, timeout=min(12.0, vctx.remaining(12.0)))
            added = int(data.get("added") or 0)
            tail_start = max(0, last_row - added)
            tail_raw = mat[tail_start:last_row]
            width = max([len(r) for r in tail_raw] + [len(r) for r in (args.get("rows") or [])] + [1])
            exp_norm = [[_norm_value(_cell_for_write(c)) for c in (list(r)[:width] + [None] * max(0, width - len(r)))]
                        for r in (args.get("rows") or [])]
            tail_cmp = [[_norm_value(c) for c in (list(r)[:width] + [None] * max(0, width - len(r)))]
                        for r in tail_raw[-added:]] if added else []
            content_ok = (last_row == data.get("total_rows")) and (tail_cmp == exp_norm)
            detail = "" if content_ok else f"追加回读核对不一致：last_row={last_row} 期望 {data.get('total_rows')}"
        checks.append({"name": "append_readback", "ok": content_ok})
        ok = all(c["ok"] for c in checks)
        return {"verified": ok, "detail": "追加行数与末尾内容回读一致" if ok else detail, "checks": checks}
    except Exception as exc:
        return {"verified": False, "detail": f"追加验证异常：{type(exc).__name__}", "checks": checks}


_STYLE_CONST = {"title": -63, "heading": -2, "normal": -1}


def _office_doc_write(args, ctx):
    ctx.check()
    path = _check_path(args.get("path"), must_exist=False, for_write=True, suffix=".docx")
    blocks = args.get("blocks") or []
    if not blocks or len(blocks) > 5000:
        raise ToolError("E_INVALID_ARGS", "文档块数量须在 1..5000 之间。", layer=LAYER, safe_to_fallback=True)
    for b in blocks:
        if not isinstance(b, dict) or not isinstance(b.get("text"), str) or len(b["text"]) > 20000:
            raise ToolError("E_INVALID_ARGS", "文档块格式或长度不合法。", layer=LAYER, safe_to_fallback=True)
    existed_before = os.path.isfile(path)
    orig_backup = None
    if existed_before:
        with open(path, "rb") as _f:
            orig_backup = _f.read()
    orig_sha = hashlib.sha256(orig_backup).hexdigest() if existed_before else None

    if sys.platform == "darwin":
        import macos_office
        try:
            res = macos_office.doc_write(path, blocks)
        except Exception as exc:
            changed = _mac_commit_state(path, orig_sha)
            raise ToolError("E_DOC_WRITE_FAILED", f"写入 Word 文档失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=not changed) from exc
        # 文件字节已落盘：后续异常必须标记为已提交且不可回退。
        try:
            # output_schema 只允许 path/block_count/char_count/size_bytes/sha256/app_used
            _register_write_undo(ctx, path, existed_before, str(res.get("sha256") or ""),
                                 original_bytes=orig_backup)
            data = {
                "path": path,
                "block_count": len(blocks),
                "char_count": sum(len(b["text"]) for b in blocks),
                "size_bytes": res["size_bytes"],
                "sha256": res["sha256"],
                "app_used": "python-docx",
            }
            if ctx.task_ctx is not None:
                ctx.task_ctx.set_slot("last_text", "\n".join(str(b.get("text") or "") for b in blocks)[:200000])
            return _ok(data)
        except Exception as exc:
            raise ToolError("E_DOC_WRITE_FAILED",
                            f"文档已写入但收尾登记失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=False) from exc

    progid_list = _candidate_progids(args.get("app") or "auto", "doc")
    last_exc: Exception | None = None
    committed = False
    total_chars = sum(len(b["text"]) for b in blocks)
    for progid in progid_list:
        ctx.check()
        fd, tmp_docx = tempfile.mkstemp(prefix="ds_doc_out_", suffix=".docx", dir=os.path.dirname(path))
        os.close(fd)
        try:
            os.remove(tmp_docx)
        except OSError:
            pass
        try:
            def body(app, session, p_out=tmp_docx):
                doc = app.Documents.Add()
                session["docs"].append(doc)
                for b in blocks:
                    rng = doc.Content
                    rng.Collapse(0)  # wdCollapseEnd
                    start_pos = rng.Start
                    txt = b["text"]
                    rng.InsertAfter(txt + "\r")
                    st = _STYLE_CONST.get(str(b.get("style") or "normal"), -1)
                    try:
                        pr = doc.Range(start_pos, start_pos + max(1, len(txt)))
                        pr.Style = st
                    except Exception:
                        pass
                try:
                    session["own_pid"] = office_com.extract_own_pid(app)
                except Exception:
                    pass
                doc.SaveAs(tmp_docx, FileFormat=16)
                doc.Close(SaveChanges=False)
                session["docs"] = [d for d in session["docs"] if d is not doc]
                return True

            run_office_session(progid, body, timeout=min(75.0, max(20.0, ctx.remaining(75.0))))
            if not os.path.isfile(tmp_docx):
                raise RuntimeError("SaveAs 未生成临时 docx")
            os.replace(tmp_docx, path)
            committed = True
            sha = _sha256_file(path)
            size_b = os.path.getsize(path)
            tctx = getattr(ctx, "task_ctx", None)
            if tctx is not None:
                if existed_before and orig_backup is not None:
                    bbytes = orig_backup
                    def undo_doc_restore(p=path, bb=bbytes, s0=orig_sha):
                        try:
                            tmp_u = p + ".undo_tmp"
                            with open(tmp_u, "wb") as dst:
                                dst.write(bb)
                            os.replace(tmp_u, p)
                            try:
                                os.chmod(p, 0o600)
                            except OSError:
                                pass
                            ok = _sha256_file(p) == s0
                            return {"ok": ok, "verified": ok}
                        except Exception as exc:
                            return {"ok": False, "error": str(exc)[:120]}
                    tctx.record_undo("恢复原 Word 文档", undo_doc_restore)
                else:
                    def undo_doc_del(p=path, s=sha):
                        try:
                            if os.path.isfile(p) and _sha256_file(p) == s:
                                os.remove(p)
                                return {"ok": True, "verified": True}
                            return {"ok": False, "error": "文件已变化，未删除。"}
                        except Exception as exc:
                            return {"ok": False, "error": str(exc)[:120]}
                    tctx.record_undo("删除新建 Word 文档", undo_doc_del)
            data = {
                "path": path,
                "block_count": len(blocks),
                "char_count": total_chars,
                "size_bytes": size_b,
                "sha256": sha,
                "app_used": progid,
            }
            return _ok(data)
        except Exception as exc:
            last_exc = exc
            if committed:
                break
        finally:
            try:
                if os.path.exists(tmp_docx):
                    os.remove(tmp_docx)
            except OSError:
                pass
    raise ToolError("E_DOC_WRITE_FAILED", f"写入 Word 文档失败（{type(last_exc).__name__}）。",
                    layer=LAYER, safe_to_fallback=not committed)


def _verify_doc_write(args, env, vctx):
    data = env.get("data") or {}
    path = str(data.get("path") or "")
    checks = []
    try:
        size_ok = os.path.isfile(path) and os.path.getsize(path) == data.get("size_bytes")
        sha_ok = os.path.isfile(path) and _sha256_file(path) == data.get("sha256")
        checks.append({"name": "size", "ok": size_ok})
        checks.append({"name": "sha256", "ok": sha_ok})
        content_ok = False
        detail = ""
        if size_ok and sha_ok:
            if sys.platform == "darwin":
                import macos_office
                part = macos_office.doc_read(path, max_chars=200000)
                txt = part["text"]
                blocks = args.get("blocks") or []
                missing = [i for i, b in enumerate(blocks) if str(b.get("text") or "").strip() not in txt]
                non_empty = bool(txt.strip()) and data.get("char_count", 0) > 0
                content_ok = not missing and non_empty
                detail = "" if content_ok else f"文档回读缺失块索引 {missing[:5]}"
                checks.append({"name": "doc_readback", "ok": content_ok})
                ok = all(c["ok"] for c in checks)
                return {"verified": ok, "detail": "文档内容独立只读回读一致" if ok else detail, "checks": checks}
            progid = str(data.get("app_used") or "Word.Application")

            def read_text(app, session):
                doc = _open_doc_readonly(app, session, path)
                txt = str(doc.Content.Text or "")
                return txt.replace("\r\n", "\n").replace("\r", "\n"), len(doc.Paragraphs)

            txt, paras = run_office_session(progid, read_text, timeout=min(12.0, vctx.remaining(12.0)))
            blocks = args.get("blocks") or []
            missing = [i for i, b in enumerate(blocks) if str(b.get("text") or "").strip() not in txt]
            non_empty = bool(txt.strip()) and data.get("char_count", 0) > 0
            content_ok = not missing and non_empty
            detail = "" if content_ok else f"文档回读缺失块索引 {missing[:5]}"
        checks.append({"name": "doc_readback", "ok": content_ok})
        ok = all(c["ok"] for c in checks)
        return {"verified": ok, "detail": "文档内容独立只读回读一致" if ok else detail, "checks": checks}
    except Exception as exc:
        return {"verified": False, "detail": f"文档验证异常：{type(exc).__name__}", "checks": checks}


def _office_doc_read(args, ctx):
    ctx.check()
    path = _check_path(args.get("path"), must_exist=True)
    max_chars = int(args.get("max_chars", 500000))
    if sys.platform == "darwin":
        import macos_office
        st_before = os.stat(path)
        try:
            part = macos_office.doc_read(path, max_chars=max_chars)
        except macos_office.MacroFormatError as exc:
            raise ToolError("E_DOC_READ_FAILED", str(exc),
                            layer=LAYER, safe_to_fallback=True) from exc
        except Exception as exc:
            raise ToolError("E_DOC_READ_FAILED", f"读取 Word 文档失败（{type(exc).__name__}）。",
                            layer=LAYER, safe_to_fallback=True) from exc
        st_after = os.stat(path)
        if (st_before.st_mtime_ns, st_before.st_size) == (st_after.st_mtime_ns, st_after.st_size):
            # 与 Windows 分支同样登记只读快照，供 _verify_doc_read 判定文件未被改动。
            _READ_STAT_CACHE[os.path.abspath(path)] = (st_before.st_mtime_ns, st_before.st_size)
        else:
            _READ_STAT_CACHE.pop(os.path.abspath(path), None)
        # output_schema 只允许 path/text/char_count/paragraphs/pages/
        # truncated/app_used（backend 会被 additionalProperties:false 拒绝）
        data = {
            "path": path,
            "text": part["text"],
            "char_count": len(part["text"]),
            "paragraphs": part["paragraphs"],
            "pages": part["pages"],
            "truncated": part["truncated"],
            "app_used": str(part.get("app_used") or "python-docx"),
        }
        if ctx.task_ctx is not None:
            ctx.task_ctx.set_slot("last_text", data["text"][:200000])
            ctx.task_ctx.remember_entity("text", f"{data['char_count']}字文本", ref=data["text"][:200000])
        return _ok(data)
    st_before = os.stat(path)
    progid_list = _candidate_progids(args.get("app") or "auto", "doc")
    last_exc: Exception | None = None
    for progid in progid_list:
        ctx.check()
        try:
            def body(app, session):
                doc = _open_doc_readonly(app, session, path)
                full = str(doc.Content.Text or "")
                truncated = len(full) > max_chars
                text = full[:max_chars]
                try:
                    paras = int(doc.Paragraphs.Count)
                except Exception:
                    paras = 0
                try:
                    pages = int(doc.ComputeStatistics(2))
                except Exception:
                    pages = 0
                return {"text": text, "paragraphs": paras, "pages": pages, "truncated": truncated}

            part = run_office_session(progid, body, timeout=min(60.0, max(20.0, ctx.remaining(60.0))))
            st_after = os.stat(path)
            unchanged_open = (st_before.st_mtime_ns, st_before.st_size) == (st_after.st_mtime_ns, st_after.st_size)
            data = {
                "path": path,
                "text": part["text"],
                "char_count": len(part["text"]),
                "paragraphs": part["paragraphs"],
                "pages": part["pages"],
                "truncated": part["truncated"],
                "app_used": progid,
            }
            # Verify compares against pre-open snapshot only if file stayed identical across open.
            if unchanged_open:
                _READ_STAT_CACHE[path] = (st_before.st_mtime_ns, st_before.st_size)
            else:
                _READ_STAT_CACHE.pop(path, None)
            if ctx.task_ctx is not None:
                ctx.task_ctx.set_slot("last_text", data["text"][:200000])
                ctx.task_ctx.remember_entity("text", f"{data['char_count']}字文本", ref=data["text"][:200000])
            return _ok(data)
        except Exception as exc:
            last_exc = exc
            continue
    raise ToolError("E_DOC_READ_FAILED", f"读取文档失败（{type(last_exc).__name__}）。", layer=LAYER, safe_to_fallback=True)


def _verify_doc_read(args, env, vctx):
    data = env.get("data") or {}
    path = str(data.get("path") or args.get("path") or "")
    checks = []
    try:
        exists = os.path.isfile(path)
        checks.append({"name": "exists", "ok": exists})
        if not exists:
            return {"verified": False, "detail": "文件不存在", "checks": checks}
        st = os.stat(path)
        prev = _READ_STAT_CACHE.get(os.path.abspath(path))
        unchanged = prev is not None and prev == (st.st_mtime_ns, st.st_size)
        cc_ok = data.get("char_count") == len(data.get("text") or "")
        checks.append({"name": "readonly_unchanged", "ok": unchanged})
        checks.append({"name": "char_count", "ok": cc_ok})
        ok = exists and unchanged and cc_ok
        return {"verified": ok, "detail": "只读未改动原文件且字数一致" if ok else "只读校验未通过", "checks": checks}
    except Exception as exc:
        return {"verified": False, "detail": f"验证异常：{type(exc).__name__}", "checks": checks}


# --------------------------------------------------------------------------- specs
def get_tool_specs() -> list[ToolSpec]:
    sheet_app_schema = {"type": "string", "enum": ["auto", "excel", "wps"]}
    doc_app_schema = {"type": "string", "enum": ["auto", "word", "wps"]}
    return [
        ToolSpec(
            name="office_available",
            description="只读检查注册表中 Excel、Word 与 WPS 表格/文字 COM ProgID 是否可用，返回可用列表与默认首选 ProgID。不启动任何 Office/WPS 进程。",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema={
                "type": "object",
                "properties": {
                    "sheet_apps": {"type": "array", "items": {"type": "string"}},
                    "doc_apps": {"type": "array", "items": {"type": "string"}},
                    "preferred_sheet": {"type": "string"},
                    "preferred_doc": {"type": "string"},
                },
                "required": ["sheet_apps", "doc_apps", "preferred_sheet", "preferred_doc"],
                "additionalProperties": False,
            },
            when_to_use=("不确定本机装有 Microsoft Excel/Word 还是 WPS 表格/文字时先调用",),
            risk_level="read", risk_categories=(), timeout_sec=15.0,
            verify=_verify_available, recordable=False, replayable=False, parameterizable=False,
            fn=_office_available, layers=(LAYER,), cacheable=True, cache_ttl_sec=60.0,
        ),
        ToolSpec(
            name="office_sheet_read",
            description="以只读方式打开本地 .xlsx/.xls 工作簿（Excel 优先、WPS 表格备选，独立不可见进程），读取指定或首个工作表的表头与数据行，返回 columns、rows、行列数与截断标记；不修改原文件。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 1024},
                    "sheet": {"type": "string", "maxLength": 100},
                    "max_rows": {"type": "integer", "minimum": 1, "maximum": 50000},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "sheet": {"type": "string"},
                    "columns": {"type": "array", "items": {"type": "string"}},
                    "rows": {"type": "array", "items": {"type": "array"}},
                    "row_count": {"type": "integer"},
                    "column_count": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                    "app_used": {"type": "string"},
                },
                "required": ["path", "sheet", "columns", "rows", "row_count", "column_count", "truncated", "app_used"],
                "additionalProperties": False,
            },
            when_to_use=("需要把 Excel 或 WPS 表格内容读入上下文做分析、汇总或核对时",),
            risk_level="read", risk_categories=(), timeout_sec=90.0,
            verify=_verify_last_table, recordable=False, replayable=False, parameterizable=False,
            fn=_office_sheet_read, layers=(LAYER,),
        ),
        ToolSpec(
            name="office_sheet_write",
            description="用 Excel/WPS 表格 COM 新建工作簿并批量写入表头（第 1 行）与数据行（A2 起），原子保存为指定 .xlsx 文件（path 必须以 .xlsx 结尾），覆盖前支持备份撤销，返回路径、行列数、大小与 sha256。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 1024, "pattern": r"(?i)\.xlsx$"},
                    "columns": {"type": "array", "minItems": 1, "maxItems": 64, "items": {"type": "string", "maxLength": 200}},
                    "rows": {"type": "array", "maxItems": 50000, "items": {"type": "array"}},
                    "sheet_name": {"type": "string", "maxLength": 31},
                    "app": sheet_app_schema,
                },
                "required": ["path", "columns", "rows"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "sheet_name": {"type": "string"},
                    "row_count": {"type": "integer"},
                    "column_count": {"type": "integer"},
                    "size_bytes": {"type": "integer"},
                    "sha256": {"type": "string"},
                    "app_used": {"type": "string"},
                },
                "required": ["path", "sheet_name", "row_count", "column_count", "size_bytes", "sha256", "app_used"],
                "additionalProperties": False,
            },
            when_to_use=("需要生成一份新的 Excel 数据表（.xlsx）时", "需要把整理后的二维数据批量落成表格文件时"),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=120.0,
            verify=_verify_sheet_write, recordable=True, replayable=True, parameterizable=True,
            fn=_office_sheet_write, layers=(LAYER,), param_hints={"path": "表格文件路径"},
        ),
        ToolSpec(
            name="office_sheet_append",
            description="在现有可写工作簿的第一个工作表末尾追加数据行并保存，返回新增行数、追加后总行数、文件大小与实际使用的 COM ProgID；覆盖写入前自动备份以便撤销。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 1024},
                    "rows": {"type": "array", "minItems": 1, "maxItems": 10000, "items": {"type": "array"}},
                },
                "required": ["path", "rows"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "added": {"type": "integer"},
                    "total_rows": {"type": "integer"},
                    "size_bytes": {"type": "integer"},
                    "app_used": {"type": "string"},
                },
                "required": ["path", "added", "total_rows", "size_bytes", "app_used"],
                "additionalProperties": False,
            },
            when_to_use=("向已有 Excel 或 WPS 表格继续追加若干行记录时",),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=120.0,
            verify=_verify_sheet_append, recordable=True, replayable=True, parameterizable=False,
            fn=_office_sheet_append, layers=(LAYER,),
        ),
        ToolSpec(
            name="office_doc_write",
            description="用 Word/WPS 文字 COM 新建文档并按顺序插入 title/heading/normal 样式段落，原子保存为 .docx（path 必须以 .docx 结尾），支持撤销，返回段落块数、字数、文件大小与 sha256。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 1024, "pattern": r"(?i)\.docx$"},
                    "blocks": {
                        "type": "array", "minItems": 1, "maxItems": 5000,
                        "items": {
                            "type": "object",
                            "properties": {
                                "text": {"type": "string", "maxLength": 20000},
                                "style": {"type": "string", "enum": ["title", "heading", "normal"]},
                            },
                            "required": ["text"],
                            "additionalProperties": False,
                        },
                    },
                    "app": doc_app_schema,
                },
                "required": ["path", "blocks"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "block_count": {"type": "integer"},
                    "char_count": {"type": "integer"},
                    "size_bytes": {"type": "integer"},
                    "sha256": {"type": "string"},
                    "app_used": {"type": "string"},
                },
                "required": ["path", "block_count", "char_count", "size_bytes", "sha256", "app_used"],
                "additionalProperties": False,
            },
            when_to_use=("需要生成一份带标题层级的中文 Word 文档（.docx）时",),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=120.0,
            verify=_verify_doc_write, recordable=True, replayable=True, parameterizable=True,
            fn=_office_doc_write, layers=(LAYER,), param_hints={"path": "文档文件路径"},
        ),
        ToolSpec(
            name="office_doc_read",
            description="以只读方式打开本地 .docx/.doc 文档（Word 优先、WPS 文字备选，独立不可见实例），提取正文文本、字数、段落数与页数，超出 max_chars 截断；不修改原文件且不加入最近打开列表。",
            parameters={
                "type": "object",
                "properties": {
                    "path": {"type": "string", "maxLength": 1024},
                    "max_chars": {"type": "integer", "minimum": 100, "maximum": 2000000},
                    "app": doc_app_schema,
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            output_schema={
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "text": {"type": "string"},
                    "char_count": {"type": "integer"},
                    "paragraphs": {"type": "integer"},
                    "pages": {"type": "integer"},
                    "truncated": {"type": "boolean"},
                    "app_used": {"type": "string"},
                },
                "required": ["path", "text", "char_count", "paragraphs", "pages", "truncated", "app_used"],
                "additionalProperties": False,
            },
            when_to_use=("需要读取 Word 或 WPS 文字文档正文用于总结或检索时",),
            risk_level="read", risk_categories=(), timeout_sec=90.0,
            verify=_verify_doc_read, recordable=False, replayable=False, parameterizable=False,
            fn=_office_doc_read, layers=(LAYER,),
        ),
    ]
