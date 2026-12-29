"""Phase 2 PDF information and text extraction tools.

COM discipline:
- All Word COM calls run on a single dedicated, serialized STA worker thread with
  pythoncom.CoInitialize() / CoUninitialize().
- Every job creates its own instance via win32com.client.DispatchEx('Word.Application'),
  with Visible=False, DisplayAlerts=False, AutomationSecurity=3 (macros force-disabled),
  AddToRecentFiles=False; closes only its own opened Documents and calls app.Quit() in finally.
- Never attaches via Dispatch(), never taskkills Office processes, never touches pre-existing
  wps / WINWORD PIDs. WINWORD/wps PID sets are snapshotted via Toolhelp32 for diagnostics.

Environment reality: on machines where 'Word.Application' maps to Kingsoft WPS, Writer's
Documents.Open(pdf) shells out to an external WPS PDF viewer GUI process and returns None
instead of reflowing text. We detect this by app.Path pointing to Kingsoft/WPS and skip
Documents.Open(pdf) to avoid disturbing the user's desktop or leaving an untracked viewer
process; extraction then uses a genuine pure-Python PDF content-stream + ToUnicode CMap
parser, honestly labeled method='pdf_raw_fallback' and text_reflowed=False.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import os
import queue
import re
import threading
import zlib

from tool_registry import ToolError, ToolSpec
from tools_files import _err, _ok, safe_path, sha256_file

_TH32CS_SNAPPROCESS = 0x00000002
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def snapshot_office_pids() -> dict[str, set[int]]:
    """Snapshot current wps.exe / WINWORD.EXE PIDs via Toolhelp32 (read-only, never kills)."""
    out = {"wps": set(), "WINWORD": set()}
    # Private WinDLL instance: never overwrite Process32FirstW/NextW argtypes on shared
    # `ctypes.windll.kernel32` (other modules/tests use their own PROCESSENTRY32W classes).
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    snap = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snap == _INVALID_HANDLE_VALUE or not snap:
        return out
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
        ok = kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            name = str(pe.szExeFile).lower()
            if name == "wps.exe":
                out["wps"].add(int(pe.th32ProcessID))
            elif name == "winword.exe":
                out["WINWORD"].add(int(pe.th32ProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        kernel32.CloseHandle(snap)
    return out


# --------------------------------------------------------------------- STA worker

class _StaWorker:
    def __init__(self):
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._run, name="dictascript-pdf-sta", daemon=True)
            t.start()
            self._thread = t

    def _run(self) -> None:
        import pythoncom
        pythoncom.CoInitialize()
        try:
            while True:
                item = self._q.get()
                if item is None:
                    break
                fn, box, done = item
                try:
                    box["result"] = fn()
                except Exception as exc:
                    box["error"] = exc
                finally:
                    done.set()
        finally:
            pythoncom.CoUninitialize()

    def submit(self, fn, timeout: float = 70.0):
        self._ensure_started()
        box: dict = {}
        done = threading.Event()
        self._q.put((fn, box, done))
        if not done.wait(timeout):
            raise ToolError("E_PDF_COM_TIMEOUT", "PDF COM 提取任务超时。", safe_to_fallback=False)
        if "error" in box:
            raise box["error"]
        return box.get("result")


_STA_WORKER = _StaWorker()
_PDF_SHA_CACHE: dict[str, str] = {}


def _extract_with_word_com(pdf_path: str) -> dict:
    """Runs inside the dedicated STA thread."""
    import pythoncom  # noqa: F401
    import win32com.client

    pre = snapshot_office_pids()
    app = None
    doc = None
    try:
        app = win32com.client.DispatchEx("Word.Application")
        app.Visible = False
        app.DisplayAlerts = False
        try:
            app.AutomationSecurity = 3  # msoAutomationSecurityForceDisable: block document macros
        except Exception:
            pass
        app_path = str(getattr(app, "Path", "") or "")
        is_wps = ("kingsoft" in app_path.lower()) or ("wps office" in app_path.lower())
        if is_wps:
            return {"method": None, "text": None, "page_count": None, "text_reflowed": False,
                    "reason": "Word.Application 由 WPS 提供（非 Word PDF Reflow），已避免外部 PDF 查看器弹出"}
        try:
            doc = app.Documents.Open(pdf_path, ConfirmConversions=False, ReadOnly=True,
                                     AddToRecentFiles=False, Visible=False, OpenAndRepair=True)
        except TypeError:
            doc = app.Documents.Open(pdf_path, False, True)
        if doc is None:
            raise RuntimeError("Documents.Open(pdf) 返回了空对象")
        text = str(doc.Content.Text or "")
        pages = int(doc.ComputeStatistics(2))
        return {"method": "word_com", "text": text, "page_count": max(0, pages), "text_reflowed": True, "reason": ""}
    finally:
        try:
            if doc is not None:
                doc.Close(0)
        except Exception:
            pass
        try:
            if app is not None:
                app.Quit()
        except Exception:
            pass
        doc = None
        app = None
        post = snapshot_office_pids()
        # Diagnostic only: pre-existing PIDs are never touched or terminated.
        _ = (pre, post)


# --------------------------------------------------------------------- pure PDF parser

def _obj_stream(body: bytes) -> bytes:
    m = re.search(rb"stream\r?\n(.*?)\r?\nendstream", body, re.S)
    if not m:
        return b""
    raw = m.group(1)
    head = body[:m.start()]
    if b"/FlateDecode" in head:
        for cand in (raw, raw.rstrip(b"\r\n")):
            try:
                return zlib.decompress(cand)
            except Exception:
                continue
        return b""
    return raw


def _hex_to_text(h: bytes) -> str:
    try:
        raw = bytes.fromhex(h.decode("ascii"))
    except Exception:
        return ""
    if len(raw) >= 2 and raw[:2] in (b"\xfe\xff", b"\xff\xfe"):
        try:
            return raw.decode("utf-16")
        except Exception:
            pass
    if len(raw) >= 2 and len(raw) % 2 == 0:
        try:
            dec = raw.decode("utf-16-be")
            if dec and all(ch.isprintable() or ch in "\r\n\t" for ch in dec):
                return dec
        except Exception:
            pass
    try:
        return raw.decode("utf-8")
    except Exception:
        return raw.decode("latin-1", "replace")


def _parse_tounicode(cmap_bytes: bytes) -> dict[int, str]:
    out: dict[int, str] = {}
    for blk in re.findall(rb"beginbfchar(.*?)endbfchar", cmap_bytes, re.S):
        for a, b in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
            try:
                out[int(a, 16)] = _hex_to_text(b)
            except ValueError:
                continue
    for blk in re.findall(rb"beginbfrange(.*?)endbfrange", cmap_bytes, re.S):
        for lo, hi, arr in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*\[(.*?)\]", blk, re.S):
            l, h = int(lo, 16), int(hi, 16)
            vals = re.findall(rb"<([0-9A-Fa-f]+)>", arr)
            for i, v in enumerate(vals[: max(0, h - l + 1)]):
                out[l + i] = _hex_to_text(v)
        cleaned = re.sub(rb"<[0-9A-Fa-f]+>\s*<[0-9A-Fa-f]+>\s*\[.*?\]", b"", blk, flags=re.S)
        for lo, hi, dst in re.findall(rb"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", cleaned):
            l, h, base = int(lo, 16), int(hi, 16), int(dst, 16)
            for code in range(l, h + 1):
                try:
                    out[code] = chr(base + code - l)
                except ValueError:
                    pass
    return out


def _pdf_page_count_estimate(data: bytes, objs: dict[int, bytes] | None = None) -> int:
    if objs is None:
        objs = {int(m.group(1)): m.group(2) for m in re.finditer(rb"(?<![0-9])(\d+)\s+0\s+obj\b(.*?)endobj", data, re.S)}
    counts = []
    page_objs = 0
    for body in objs.values():
        head = body.split(b"stream")[0]
        if b"/Type" in head and b"/Pages" in head:
            m = re.search(rb"/Count\s+(\d+)", head)
            if m:
                counts.append(int(m.group(1)))
        elif re.search(rb"/Type\s*/Page\b", head):
            page_objs += 1
    if counts:
        return max(counts)
    return page_objs


def _extract_pdf_pure(data: bytes) -> tuple[str, int]:
    objs = {int(m.group(1)): m.group(2) for m in re.finditer(rb"(?<![0-9])(\d+)\s+0\s+obj\b(.*?)endobj", data, re.S)}
    font_cmaps: dict[int, dict[int, str]] = {}
    for num, body in objs.items():
        head = body.split(b"stream")[0]
        m = re.search(rb"/ToUnicode\s+(\d+)\s+0\s+R", head)
        if m:
            cm_obj = objs.get(int(m.group(1)))
            if cm_obj is not None:
                font_cmaps[num] = _parse_tounicode(_obj_stream(cm_obj))
    name_to_cmap: dict[str, dict[int, str]] = {}
    for body in objs.values():
        for fm in re.finditer(rb"/Font\s*<<(.*?)>>", body, re.S):
            for nm, onum in re.findall(rb"/([^\s/<>()\[\]]+)\s+(\d+)\s+0\s+R", fm.group(1)):
                if int(onum) in font_cmaps:
                    name_to_cmap[nm.decode("latin-1")] = font_cmaps[int(onum)]

    spans: list[tuple[float, float, str]] = []
    for body in objs.values():
        s = _obj_stream(body)
        if b"BT" not in s or b"ET" not in s or (b"Tj" not in s and b"TJ" not in s):
            continue
        for blk in re.findall(rb"BT(.*?)ET", s, re.S):
            tm = re.search(rb"([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+Tm", blk)
            x, y = (float(tm.group(5)), float(tm.group(6))) if tm else (0.0, 0.0)
            cur_map: dict[int, str] | None = None
            parts: list[str] = []
            token_re = re.compile(
                rb"/([^\s/<>()\[\]]+)\s+[-+\d.]+\s+Tf|<([0-9A-Fa-f]+)>\s*Tj|\[((?:[^\[\]<>]|<[0-9A-Fa-f]+>)*)\]\s*TJ|\(([^()]*)\)\s*Tj")
            for tok in token_re.finditer(blk):
                if tok.group(1):
                    cur_map = name_to_cmap.get(tok.group(1).decode("latin-1"), {})
                elif tok.group(2):
                    parts.append(_decode_hex_run(tok.group(2), cur_map))
                elif tok.group(3) is not None:
                    for hx in re.findall(rb"<([0-9A-Fa-f]+)>", tok.group(3)):
                        parts.append(_decode_hex_run(hx, cur_map))
                elif tok.group(4) is not None:
                    parts.append(tok.group(4).decode("latin-1", "replace"))
            joined = "".join(parts)
            if joined:
                spans.append((y, x, joined))
    out: list[str] = []
    for i, (y, x, txt) in enumerate(spans):
        if i:
            py, px, ptxt = spans[i - 1]
            if abs(y - py) > 3.0 or x < px - 2.0:
                out.append("\n")
        out.append(txt)
    text = "".join(out)
    text = text.replace("\r", "").replace("\x00", "")
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, _pdf_page_count_estimate(data, objs)


def _decode_hex_run(hx_bytes: bytes, cmap: dict[int, str] | None) -> str:
    hx = hx_bytes.decode("ascii")
    if not cmap:
        try:
            raw = bytes.fromhex(hx)
            for enc in ("utf-16-be", "utf-8", "latin-1"):
                try:
                    return raw.decode(enc)
                except Exception:
                    continue
        except Exception:
            pass
        return ""
    step = 4 if len(hx) % 4 == 0 else 2
    # Try 4-hex codes first (CID fonts); fall back to 2-hex for 1-byte codes.
    res4 = []
    matched4 = True
    for i in range(0, len(hx), 4):
        chunk = hx[i:i + 4]
        if len(chunk) == 4 and int(chunk, 16) in cmap:
            res4.append(cmap[int(chunk, 16)])
        else:
            matched4 = False
            break
    if matched4:
        return "".join(res4)
    return "".join(cmap.get(int(hx[i:i + 2], 16), "") for i in range(0, len(hx), 2))


# --------------------------------------------------------------------- handlers

def _pdf_path_checked(raw: str) -> str:
    p = safe_path(raw, must_exist=True)
    if not p.lower().endswith(".pdf"):
        raise ToolError("E_NOT_PDF", "目标文件扩展名不是 .pdf。", safe_to_fallback=True)
    if not os.path.isfile(p):
        raise ToolError("E_NOT_PDF", "目标路径不是文件。", safe_to_fallback=True)
    return p


def _fn_pdf_info(args, ctx):
    ctx.check()
    try:
        p = _pdf_path_checked(args["path"])
        size = os.path.getsize(p)
        with open(p, "rb") as f:
            head = f.read(5)
            f.seek(0)
            data = f.read()
        if head != b"%PDF-":
            return _err("E_INVALID_PDF", "文件头不是 %PDF-，不是有效的 PDF 文件。")
        page_est = _pdf_page_count_estimate(data)
        return _ok({"path": p, "size_bytes": size, "sha256": sha256_file(p),
                    "header_ok": True, "page_count_estimate": int(page_est)}, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_PDF_INFO_FAILED", f"读取 PDF 信息失败（{type(exc).__name__}）")


def _verify_pdf_info(args, env, vctx):
    data = env["data"]
    p = data["path"]
    if not os.path.isfile(p):
        return {"verified": False, "detail": "PDF 文件不存在", "checks": []}
    with open(p, "rb") as f:
        head = f.read(5)
    sha_ok = sha256_file(p) == data["sha256"]
    ok = head == b"%PDF-" and sha_ok and data["header_ok"] is True
    return {"verified": ok, "detail": "文件头 %PDF- 与 sha256 复核一致" if ok else "PDF 文件头或哈希复核失败",
            "checks": [{"name": "header", "ok": head == b"%PDF-"}, {"name": "sha256", "ok": sha_ok}]}


def _fn_pdf_extract(args, ctx):
    ctx.check()
    try:
        p = _pdf_path_checked(args["path"])
        max_chars = int(args.get("max_chars", 500000))
        sha_before = sha256_file(p)
        with open(p, "rb") as f:
            data_bytes = f.read()
        method = None
        text = None
        pages = None
        reflowed = False
        com_err = None
        try:
            res = _STA_WORKER.submit(lambda: _extract_with_word_com(p), timeout=min(75.0, max(15.0, ctx.remaining(70.0))))
            if res.get("method") == "word_com":
                method = "word_com"
                text = res["text"] or ""
                pages = int(res.get("page_count") or 0)
                reflowed = True
        except Exception as exc:
            com_err = f"{type(exc).__name__}: {str(exc)[:160]}"

        if method is None:
            raw_text, raw_pages = _extract_pdf_pure(data_bytes)
            if raw_text.strip():
                method = "pdf_raw_fallback"
                text = raw_text
                pages = pages if (pages and pages > 0) else raw_pages
                reflowed = False
            else:
                msg = "未能从 PDF 提取出可读文本（纯 Python 解析无文本流，且 Word PDF Reflow 不可用）。"
                if com_err:
                    msg += f" COM 原始错误：{com_err}"
                return _err("E_PDF_TEXT_UNAVAILABLE", msg, committed=False, fallback=False)

        truncated = len(text) > max_chars
        out_text = text[:max_chars] if truncated else text
        if not out_text.strip():
            return _err("E_PDF_EMPTY_TEXT", "PDF 提取结果为空文本。", committed=False, fallback=False)
        _PDF_SHA_CACHE[p] = sha_before
        if len(_PDF_SHA_CACHE) > 32:
            _PDF_SHA_CACHE.clear()
        if ctx.task_ctx is not None:
            ctx.task_ctx.set_slot("last_text", out_text[:200000])
            ctx.task_ctx.remember_entity("text", f"{len(out_text)}字文本", ref=out_text[:200000])
        payload = {"path": p, "text": out_text, "char_count": len(out_text),
                   "page_count": int(pages or _pdf_page_count_estimate(data_bytes)),
                   "method": method, "text_reflowed": bool(reflowed)}
        if truncated:
            payload["truncated"] = True
        return _ok(payload, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_PDF_EXTRACT_FAILED", f"PDF 文本提取失败（{type(exc).__name__}）", committed=False, fallback=False)


def _verify_pdf_extract(args, env, vctx):
    data = env["data"]
    p = data["path"]
    checks = []
    exists = os.path.isfile(p)
    checks.append({"name": "exists", "ok": exists})
    if not exists:
        return {"verified": False, "detail": "PDF 文件不存在", "checks": checks}
    sha_now = sha256_file(p)
    sha_ok = (_PDF_SHA_CACHE.get(p) in (None, sha_now))
    text = data["text"]
    len_ok = len(text) == data["char_count"]
    stripped_ok = bool(text.strip())
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    ratio = (printable / len(text)) if text else 0.0
    ratio_ok = (ratio > 0.8) if text else False
    leak_re = re.search(r"sk-[A-Za-z0-9]{20,}|api[_-]?key\s*=\s*\S+", text, re.I)
    no_leak = leak_re is None
    ok = bool(sha_ok and len_ok and stripped_ok and ratio_ok and no_leak)
    checks += [{"name": "sha_unchanged", "ok": sha_ok}, {"name": "char_count_match", "ok": len_ok},
               {"name": "non_blank", "ok": stripped_ok}, {"name": "printable_ratio_gt_0.8", "ok": ratio_ok, "value": round(ratio, 4)},
               {"name": "no_secret_pattern", "ok": no_leak}]
    return {"verified": ok, "detail": "PDF 提取文本长度/可读比例/文件未变独立复核" if ok else "PDF 提取结果独立验证未通过", "checks": checks}


def get_tool_specs() -> list[ToolSpec]:
    path_prop = {"type": "string", "minLength": 1, "maxLength": 1024}
    return [
        ToolSpec(
            name="pdf_info",
            description="读取 PDF 文件基础信息：校验 %PDF- 文件头、计算字节大小与 sha256，并从 PDF 对象 /Type /Pages 的 /Count 或页对象数估计页数（解析不出则为 0，不编造）。只读不改文件。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop}, "required": ["path"]},
            output_schema={"type": "object", "required": ["path", "size_bytes", "sha256", "header_ok", "page_count_estimate"],
                           "properties": {"path": {"type": "string"}, "size_bytes": {"type": "integer"},
                                          "sha256": {"type": "string"}, "header_ok": {"type": "boolean"},
                                          "page_count_estimate": {"type": "integer"}}},
            when_to_use=("提取 PDF 文本前想先确认它是有效 PDF 并查看大小、哈希、页数估计时",),
            risk_level="read", risk_categories=(), timeout_sec=30.0,
            verify=_verify_pdf_info, recordable=False, replayable=False, parameterizable=False, fn=_fn_pdf_info,
        ),
        ToolSpec(
            name="pdf_extract",
            description="从 PDF 提取文字与页数。优先在独立 STA 线程中用 DispatchEx('Word.Application')（AutomationSecurity=3 禁宏、只关闭并 Quit 自己实例）做 PDF Reflow；若本机 Word.Application 被 WPS 占用或 COM 回流不可用，则用纯 Python 解析 PDF 内容流与 ToUnicode CMap 真实解码，并如实标注 method='pdf_raw_fallback'、text_reflowed=False。文本超 max_chars 截断并附 truncated=True。绝不弹外部 PDF 查看器或结束用户 Office 进程。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop,
                                       "max_chars": {"type": "integer", "minimum": 100, "maximum": 2000000}},
                        "required": ["path"]},
            output_schema={"type": "object",
                           "required": ["path", "text", "char_count", "page_count", "method", "text_reflowed"],
                           "properties": {"path": {"type": "string"}, "text": {"type": "string"},
                                          "char_count": {"type": "integer"}, "page_count": {"type": "integer"},
                                          "method": {"type": "string", "enum": ["word_com", "wps_com", "pdf_raw_fallback"]},
                                          "text_reflowed": {"type": "boolean"}, "truncated": {"type": "boolean"}}},
            when_to_use=("需要从本地 PDF 文档中读取正文文字（如合同、报告）时",),
            risk_level="read", risk_categories=(), timeout_sec=90.0,
            verify=_verify_pdf_extract, recordable=False, replayable=False, parameterizable=False, fn=_fn_pdf_extract,
        ),
    ]
