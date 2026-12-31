# -*- coding: utf-8 -*-
"""macOS native Office document engine (openpyxl + python-docx + textutil/AppleScript).

Replaces Windows COM (Excel.Application / Word.Application) on macOS without
requiring Microsoft Office to be running, while preserving identical schemas,
atomic writes, and independent readback verification.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


def has_openpyxl() -> bool:
    try:
        import openpyxl  # noqa: F401
        return True
    except Exception:
        return False


def has_python_docx() -> bool:
    try:
        import docx  # noqa: F401
        return True
    except Exception:
        return False


def installed_macos_office_apps() -> dict[str, bool]:
    return {
        "microsoft_excel": Path("/Applications/Microsoft Excel.app").is_dir(),
        "microsoft_word": Path("/Applications/Microsoft Word.app").is_dir(),
        "libreoffice": Path("/Applications/LibreOffice.app").is_dir() or bool(shutil.which("soffice")),
        "numbers": Path("/Applications/Numbers.app").is_dir(),
        "pages": Path("/Applications/Pages.app").is_dir(),
        "textutil": Path("/usr/bin/textutil").is_file(),
    }


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_cell(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if isinstance(v, float) and v.is_integer():
            return int(v)
        return v
    # 与 Windows COM 路径的 _norm_value 一致：日期/时间用 str()（空格分隔），不用 isoformat。
    return str(v)


_MACRO_EXTS = (".xlsm", ".xltm", ".xlam")


class MacroFormatError(ValueError):
    """Raised when an Office format with VBA macros is refused."""


def _refuse_macro_format(path: str) -> None:
    """Refuse macro-enabled Office formats before loading/saving.

    openpyxl / python-docx silently drop VBA; saving would strip macros.
    """
    low = str(path).lower()
    for ext in _MACRO_EXTS:
        if low.endswith(ext):
            raise MacroFormatError(f"macOS 后端不支持保留 VBA 宏的 {ext} 文件写入/读取")


def _text_safe(v: Any) -> Any:
    """No-op kept for call-site compatibility.

    Text fidelity is handled by `_set_cell_value`: cells are explicitly typed
    as strings (data_type='s'), so strings that start with '=' are never parsed
    as formulas and the value itself is never mutated.
    """
    return v


def _text_unsafe(v: Any) -> Any:
    """No-op kept for compatibility (values are stored verbatim)."""
    return v


def _set_cell_value(cell, v: Any) -> None:
    """Write one value into an openpyxl cell without formula coercion.

    - strings are always written as text (data_type='s'), so '=1+1' stays a
      string and round-trips verbatim (no leading apostrophe is injected);
    - numeric/bool/empty values keep normal typed behaviour.
    """
    if isinstance(v, str):
        cell.value = v
        cell.data_type = "s"
        # Force Excel-style text quoting when the string would look like a
        # formula, without mutating the stored value.
        if v.startswith("="):
            try:
                cell.quotePrefix = True
            except Exception:
                pass
    else:
        cell.value = v


def _write_rows(ws, start_row: int, rows: list[list[Any]]) -> int:
    """Write ``rows`` starting at row ``start_row`` (1-based), cell by cell."""
    r = start_row
    for row in rows:
        for c_idx, val in enumerate(row, start=1):
            _set_cell_value(ws.cell(row=r, column=c_idx), val)
        r += 1
    return r


def _atomic_save_wb(wb, path: str) -> None:
    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ds_xlsx_", suffix=".xlsx", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        os.close(fd)
        wb.save(tmp_path)
        with open(tmp_path, "rb") as f:
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        # 包括 KeyboardInterrupt / SystemExit：不留下 .ds_xlsx_* / .ds_docx_* 临时文件。
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def sheet_read(path: str, sheet_name: str | None = None, max_rows: int = 5000) -> dict[str, Any]:
    import openpyxl

    if str(path).lower().endswith(".xlam"):
        raise MacroFormatError("macOS 后端不支持读取 .xlam 宏加载项文件")

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    wb_formula = None
    try:
        sheets = list(wb.sheetnames)
        if sheet_name:
            if sheet_name not in sheets:
                raise KeyError(f"Sheet not found: {sheet_name}")
            ws = wb[sheet_name]
            chosen = sheet_name
        else:
            chosen = sheets[0]
            ws = wb[chosen]

        matrix: list[list[Any]] = []
        truncated = False
        formula_rows: list[list[Any]] | None = None
        for idx, row in enumerate(ws.iter_rows(values_only=True)):
            if idx >= max_rows + 1:
                # 还有更多行 —— 记下截断标志，别静默丢掉数据。
                truncated = True
                break
            matrix.append([_norm_cell(c) for c in row])
        # 公式单元格：没有缓存值时 data_only 读到 None。此时退回公式文本，
        # 避免把有内容的公式格当成空格（B-10）。
        if any(c is None for r in matrix for c in r):
            try:
                wb_formula = openpyxl.load_workbook(path, data_only=False, read_only=True)
                wsf = wb_formula[chosen]
                formula_rows = []
                for idx, row in enumerate(wsf.iter_rows(values_only=True)):
                    if idx >= len(matrix):
                        break
                    formula_rows.append(list(row))
                for ri, row in enumerate(matrix):
                    if ri >= len(formula_rows):
                        break
                    for ci, c in enumerate(row):
                        if c is None and ci < len(formula_rows[ri]):
                            fv = formula_rows[ri][ci]
                            if isinstance(fv, str) and fv.startswith("="):
                                row[ci] = fv
            except Exception:
                pass
        # Trim trailing completely empty rows
        while matrix and all(c is None or c == "" for c in matrix[-1]):
            matrix.pop()
        if not matrix:
            return {
                "sheet_name": chosen,
                "sheets": sheets,
                "columns": [],
                "raw_first_row": [],
                "rows": [],
                "row_count": 0,
                "total_rows": 0,
                "truncated": truncated,
            }
        raw_first_row = list(matrix[0])
        columns = [str(c) if c is not None else "" for c in raw_first_row]
        data_rows = matrix[1:]
        if len(data_rows) > max_rows:
            truncated = True
            data_rows = data_rows[:max_rows]
        return {
            "sheet_name": chosen,
            "sheets": sheets,
            "columns": columns,
            "raw_first_row": raw_first_row,
            "rows": data_rows,
            "row_count": len(data_rows),
            # Physical last non-empty row including header (matches Windows UsedRange semantics).
            "total_rows": len(matrix),
            "truncated": truncated,
        }
    finally:
        wb.close()
        if wb_formula is not None:
            try:
                wb_formula.close()
            except Exception:
                pass


def sheet_tail(path: str, sheet_name: str | None, count: int) -> dict[str, Any]:
    """Return the last ``count`` non-empty rows and the physical last non-empty row.

    Unlike sheet_read there is no 5000-row cap, so append verification works on
    large sheets.
    """
    import openpyxl

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    try:
        chosen = sheet_name if sheet_name and sheet_name in wb.sheetnames else wb.sheetnames[0]
        ws = wb[chosen]
        rows: list[tuple[int, list[Any]]] = []
        for idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
            rows.append((idx, [_norm_cell(c) for c in row]))
        while rows and all(c is None or c == "" for c in rows[-1][1]):
            rows.pop()
        last = rows[-1][0] if rows else 0
        tail = [r for _i, r in rows[-max(0, int(count)):]] if count else []
        return {"sheet_name": chosen, "last_row": last, "tail": tail}
    finally:
        wb.close()


def sheet_write(path: str, columns: list[Any], rows: list[list[Any]], sheet_name: str = "数据") -> dict[str, Any]:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name[:31] or "数据"
    col_n = len(columns)
    all_rows: list[list[Any]] = [[_norm_cell(c) for c in columns]]
    for r in rows:
        padded = list(r)[:col_n] + [None] * max(0, col_n - len(r))
        all_rows.append([_norm_cell(c) for c in padded])
    try:
        _write_rows(ws, 1, all_rows)
        _atomic_save_wb(wb, path)
    finally:
        wb.close()

    return {
        "path": path,
        "sheet_name": ws.title,
        "columns": [str(c) for c in columns],
        "row_count": len(rows),
        "size_bytes": os.path.getsize(path),
        "sha256": _sha256(path),
        "app_used": "macos.openpyxl",
    }


def sheet_append(path: str, rows: list[list[Any]], sheet_name: str | None = None) -> dict[str, Any]:
    import openpyxl

    # openpyxl 默认 load_workbook 丢弃 VBA，且 save 不能保留宏文件；
    # 这时必须显式拒绝，不能静默剥离宏。
    _refuse_macro_format(path)

    wb = openpyxl.load_workbook(path)
    try:
        if sheet_name:
            if sheet_name not in wb.sheetnames:
                raise KeyError(f"Sheet not found: {sheet_name}")
            ws = wb[sheet_name]
        else:
            # 与 Windows 分支一致：追加到"第一个工作表"（Worksheets.Item(1)），
            # 而不是 wb.active —— 后者可能是任意被激活的 sheet。
            ws = wb[wb.sheetnames[0]]
        # Append after the last non-empty row (same as Windows UsedRange semantics).
        # ws.max_row 会把只有样式的空行也算进去，所以按单元格值找最后一行。
        last_nonempty = 0
        for idx, row in enumerate(ws.iter_rows(min_row=1, max_row=max(1, ws.max_row), values_only=True), start=1):
            if any(c is not None and str(c) != "" for c in row):
                last_nonempty = idx
        before_rows = max(0, last_nonempty - 1)
        start_row = last_nonempty + 1 if last_nonempty else 1
        _write_rows(ws, start_row, [[_norm_cell(c) for c in r] for r in rows])
        _atomic_save_wb(wb, path)
        after_last = 0
        for idx, row in enumerate(ws.iter_rows(min_row=1, max_row=max(1, ws.max_row), values_only=True), start=1):
            if any(c is not None and str(c) != "" for c in row):
                after_last = idx
        after_rows = max(0, after_last - 1)
        return {
            "path": path,
            "sheet_name": ws.title,
            "appended_rows": len(rows),
            "before_row_count": before_rows,
            "row_count": after_rows,
            "total_rows": int(after_last),
            "size_bytes": os.path.getsize(path),
            "sha256": _sha256(path),
            "app_used": "macos.openpyxl",
        }
    finally:
        wb.close()


def doc_write(path: str, blocks: list[dict[str, Any]]) -> dict[str, Any]:
    import docx

    doc = docx.Document()
    para_count = 0
    for b in blocks:
        # office_doc_write 的 schema 只给 text / style（title|heading|normal），
        # 旧的 type/level 字段兼容保留但不再是主路径。
        style = str(b.get("style") or "").lower()
        btype = str(b.get("type") or "").lower()
        txt = str(b.get("text") or "")
        if style == "title":
            doc.add_heading(txt, level=0)
        elif style == "heading" or btype == "heading":
            level = max(1, min(9, int(b.get("level") or 1)))
            doc.add_heading(txt, level=level)
        elif btype in ("bullet", "list", "list_item"):
            doc.add_paragraph(txt, style="List Bullet")
        else:
            doc.add_paragraph(txt)
        para_count += 1

    parent = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".ds_docx_", suffix=".docx", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        os.close(fd)
        doc.save(tmp_path)
        with open(tmp_path, "rb") as f:
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except BaseException:
        # 包括 KeyboardInterrupt / SystemExit：不留下 .ds_xlsx_* / .ds_docx_* 临时文件。
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    return {
        "path": path,
        "block_count": len(blocks),
        "paragraph_count": para_count,
        "size_bytes": os.path.getsize(path),
        "sha256": _sha256(path),
        "app_used": "macos.python-docx",
    }


def doc_read(path: str, max_chars: int = 50000) -> dict[str, Any]:
    _refuse_macro_format(path)
    ext = Path(path).suffix.lower()
    if ext == ".docx":
        import docx

        doc = docx.Document(path)
        paras = [p.text for p in doc.paragraphs]
        for tbl in doc.tables:
            for row in tbl.rows:
                paras.append("\t".join(c.text.strip() for c in row.cells))
        full = "\n".join(paras)
        truncated = len(full) > max_chars
        text = full[:max_chars]
        return {
            "text": text,
            "paragraphs": len(paras),
            "pages": max(1, (len(full) // 1800) + 1),
            "truncated": truncated,
            "app_used": "macos.python-docx",
        }
    # Fallback for .doc / .rtf via macOS native /usr/bin/textutil
    if Path("/usr/bin/textutil").is_file():
        cp = subprocess.run(
            ["/usr/bin/textutil", "-convert", "txt", "-stdout", path],
            capture_output=True, text=True, timeout=20, check=False,
        )
        if cp.returncode == 0:
            full = cp.stdout
            truncated = len(full) > max_chars
            text = full[:max_chars]
            lines = [ln for ln in full.splitlines() if ln.strip()]
            return {
                "text": text,
                "paragraphs": len(lines),
                "pages": max(1, (len(full) // 1800) + 1),
                "truncated": truncated,
                "app_used": "macos.textutil",
            }
    raise RuntimeError(f"Unsupported document format on macOS: {ext}")
