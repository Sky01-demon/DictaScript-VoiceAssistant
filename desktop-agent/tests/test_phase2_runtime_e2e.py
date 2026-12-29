"""Phase-2 real end-to-end task acceptance on local environment only.

Every test verifies actual environment outcomes (disk file sets/hashes, COM re-opened Excel cell
values, real CDP tab URLs/active target IDs, real Win32 window UIA/static text and click counts),
never merely "mouse moved" or "API returned True".

Constraints honored:
- No paid cloud service, no real API keys, no real user accounts. Local HTML pages are served by a
  127.0.0.1 ephemeral HTTP server with zero external resources.
- Browser uses tools_browser's dedicated headless Edge with its own temporary profile (--remote-debugging-port=0).
  User's personal Edge and WPS processes are snapshotted and asserted untouched.
- Office COM goes through tools_office's DispatchEx isolation (never attaches to user's WPS/Excel).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import http.server
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_runtime import AgentSessionRuntime, should_use_agent_core
from task_context import TaskContext
from tool_registry import ToolContext, ToolSpec


# --------------------------------------------------------------------------- Process baseline helper

_k32 = ctypes.windll.kernel32
_u32 = ctypes.windll.user32


class _ProcEntry(ctypes.Structure):
    _fields_ = [
        ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
        ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
        ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260),
    ]


def _process_names() -> dict[int, str]:
    first = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, ctypes.POINTER(_ProcEntry))(("Process32FirstW", _k32))
    nxt = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, ctypes.POINTER(_ProcEntry))(("Process32NextW", _k32))
    snap = _k32.CreateToolhelp32Snapshot(2, 0)
    out = {}
    if snap and snap != wt.HANDLE(-1).value:
        try:
            e = _ProcEntry()
            e.dwSize = ctypes.sizeof(_ProcEntry)
            ok = first(snap, ctypes.byref(e))
            while ok:
                out[int(e.th32ProcessID)] = str(e.szExeFile).lower()
                ok = nxt(snap, ctypes.byref(e))
        finally:
            _k32.CloseHandle(snap)
    return out


def _pids_of(name: str) -> set[int]:
    return {pid for pid, n in _process_names().items() if n == name.lower()}


def _main_edge_pids() -> set[int]:
    """PIDs of user Edge processes that own visible top-level browser windows (main browser process,
    not ephemeral `--type=renderer/gpu/utility` helper processes that rotate during normal tab use)."""
    edge_all = _pids_of("msedge.exe")
    out: set[int] = set()
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    u32.IsWindowVisible.argtypes = [wt.HWND]
    u32.IsWindowVisible.restype = wt.BOOL

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, lp):
        if u32.IsWindowVisible(h):
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            if int(pid.value) in edge_all:
                out.add(int(pid.value))
        return True

    u32.EnumWindows(_cb, 0)
    return out


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _wait_until(pred, timeout: float = 5.0, interval: float = 0.03) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(interval)
    return bool(pred())


# --------------------------------------------------------------------------- Win32 3-button no-activate window

_u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
_u32.GetWindowTextW.restype = ctypes.c_int
_u32.IsWindow.argtypes = [wt.HWND]
_u32.IsWindow.restype = wt.BOOL
_u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_u32.DefWindowProcW.restype = ctypes.c_longlong
_u32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
_u32.SetWindowTextW.restype = wt.BOOL
_u32.DestroyWindow.argtypes = [wt.HWND]
_u32.DestroyWindow.restype = wt.BOOL
_u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_u32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
_u32.GetForegroundWindow.restype = wt.HWND


class _Msg(ctypes.Structure):
    _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM), ("lParam", wt.LPARAM),
                ("time", wt.DWORD), ("pt", wt.POINT)]


_u32.PeekMessageW.argtypes = [ctypes.POINTER(_Msg), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
_u32.TranslateMessage.argtypes = [ctypes.POINTER(_Msg)]
_u32.DispatchMessageW.argtypes = [ctypes.POINTER(_Msg)]


def _pump_once():
    msg = _Msg()
    while _u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
        _u32.TranslateMessage(ctypes.byref(msg))
        _u32.DispatchMessageW(ctypes.byref(msg))


def _get_text(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _u32.GetWindowTextW(int(hwnd), buf, 512)
    return buf.value


def _run_pumped(fn, *args, **kwargs):
    """Run blocking fn in worker while main thread pumps Win32 messages (InvokePattern WM_COMMAND delivery)."""
    box: dict = {}

    def _target():
        try:
            box["res"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = exc

    th = threading.Thread(target=_target, daemon=True)
    th.start()
    end = time.monotonic() + 90.0
    while th.is_alive() and time.monotonic() < end:
        _pump_once()
        time.sleep(0.015)
    _pump_once()
    th.join(2.0)
    if "exc" in box:
        raise box["exc"]
    if "res" not in box:
        raise TimeoutError("pumped operation timed out")
    return box["res"]


class _ThreeBtnWindow:
    def __init__(self):
        self.top = self.label = 0
        self.buttons: list[int] = []
        self.click_log: list[str] = []
        self.class_name = f"DictaP2Neighbor{int(time.time() * 1000) % 10000000}{id(self) % 997}"
        self.hinst = _k32.GetModuleHandleW(None)
        self.WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        class WNDCLASSEX(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", self.WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE),
                ("hIcon", wt.HANDLE), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HANDLE),
                ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HANDLE),
            ]

        self._WCX = WNDCLASSEX
        self.WCX = None

        def _wp(hwnd, msg, wp, lp):
            if msg == 0x0111 and (int(wp) >> 16) & 0xFFFF == 0:
                cid = int(wp) & 0xFFFF
                names = {511: "左按钮Alpha", 512: "中按钮Bravo", 513: "右按钮Charlie"}
                tags = {511: "Clicked-L", 512: "Clicked-M", 513: "Clicked-R"}
                if cid in names:
                    self.click_log.append(names[cid])
                    _u32.SetWindowTextW(self.label, tags[cid])
                    return 0
            return _u32.DefWindowProcW(hwnd, msg, wp, lp)

        self._cb = self.WNDPROC(_wp)

    def create(self):
        wc = self._WCX()
        wc.cbSize = ctypes.sizeof(self._WCX)
        wc.lpfnWndProc = self._cb
        wc.hInstance = self.hinst
        wc.lpszClassName = self.class_name
        self.WCX = wc
        _u32.RegisterClassExW.argtypes = [ctypes.POINTER(self._WCX)]
        if not _u32.RegisterClassExW(ctypes.byref(wc)):
            raise RuntimeError("RegisterClassExW failed")
        # Place near bottom-right of primary screen, WS_EX_NOACTIVATE so never steals user focus.
        x0 = max(0, int(_u32.GetSystemMetrics(0)) - 520)
        y0 = max(0, int(_u32.GetSystemMetrics(1)) - 320)
        _u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                        wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        _u32.CreateWindowExW.restype = wt.HWND
        self.top = int(_u32.CreateWindowExW(0x08000000, self.class_name, "P2NeighborTestWindow",
                                           0x00C80000, x0, y0, 500, 220, None, None, self.hinst, None) or 0)
        vis = 0x40000000 | 0x10000000
        self.label = int(_u32.CreateWindowExW(0, "STATIC", "Ready", vis, 20, 15, 450, 24, self.top, wt.HMENU(510), self.hinst, None) or 0)
        b1 = int(_u32.CreateWindowExW(0, "BUTTON", "左按钮Alpha", vis, 20, 70, 120, 36, self.top, wt.HMENU(511), self.hinst, None) or 0)
        b2 = int(_u32.CreateWindowExW(0, "BUTTON", "中按钮Bravo", vis, 175, 70, 120, 36, self.top, wt.HMENU(512), self.hinst, None) or 0)
        b3 = int(_u32.CreateWindowExW(0, "BUTTON", "右按钮Charlie", vis, 330, 70, 120, 36, self.top, wt.HMENU(513), self.hinst, None) or 0)
        self.buttons = [b1, b2, b3]
        _u32.ShowWindow(self.top, 5)
        _u32.UpdateWindow(self.top)

    def close(self):
        if self.top and _u32.IsWindow(self.top):
            _u32.DestroyWindow(self.top)
            _pump_once()
        if self.class_name:
            _u32.UnregisterClassW(self.class_name, self.hinst)


# --------------------------------------------------------------------------- Loopback HTML server

HTML_1 = """<!doctype html><html><head><meta charset="utf-8"><title>Alpha商品页</title></head><body>
<h1>Alpha商品表</h1><table id="t1"><tr><th>商品编码</th><th>商品名称</th><th>销量</th></tr>
<tr><td>007</td><td>苹果Alpha-11</td><td>120</td></tr>
<tr><td>015</td><td>橙子Gamma-33</td><td>75</td></tr></table></body></html>"""

HTML_2 = """<!doctype html><html><head><meta charset="utf-8"><title>Beta商品页</title></head><body>
<h1>Beta商品表</h1><table id="t2"><tr><th>商品编码</th><th>商品名称</th><th>销量</th></tr>
<tr><td>009</td><td>香蕉Beta-22</td><td>88</td></tr></table></body></html>"""

HTML_DOM = """<!doctype html><html><head><meta charset="utf-8"><title>DOM交互测试页</title></head><body>
<input id="kw" type="text" placeholder="关键词输入框" value="">
<button id="go" type="button">执行搜索按钮</button>
<div id="out">未点击初始状态</div>
<script>
document.getElementById('go').addEventListener('click', function(){
  var v = document.getElementById('kw').value;
  document.getElementById('out').textContent = '已点中哨兵-DOM-OK|' + v;
});
</script></body></html>"""


class _QuietHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/p1"):
            html = HTML_1
        elif self.path.startswith("/p2"):
            html = HTML_2
        elif self.path.startswith("/dom"):
            html = HTML_DOM
        else:
            html = "<html><body>ok</body></html>"
        b = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def log_message(self, *a):
        pass


# --------------------------------------------------------------------------- E2E Test Suite

class Phase2RealE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.edge_before = _main_edge_pids()
        cls.wps_before = _pids_of("wps.exe")
        cls.td_root = Path(tempfile.mkdtemp(prefix="ds-p2-e2e-"))
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _QuietHandler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()
        cls.u1 = f"http://127.0.0.1:{cls.port}/p1"
        cls.u2 = f"http://127.0.0.1:{cls.port}/p2"
        cls.u_dom = f"http://127.0.0.1:{cls.port}/dom"

    @classmethod
    def tearDownClass(cls):
        # Close only our own dedicated headless browser instance via its tool.
        try:
            from agent_tools import build_tool_registry
            reg = build_tool_registry()
            reg.execute("browser_close", {}, ToolContext(cfg={}))
        except Exception:
            pass
        cls.srv.shutdown()
        cls.srv.server_close()
        edge_after = _pids_of("msedge.exe")
        wps_after = _pids_of("wps.exe")
        assert cls.edge_before.issubset(edge_after), f"用户原有 msedge 进程丢失：{cls.edge_before - edge_after}"
        # Strict non-kill invariant: every WPS PID that existed before this class must still exist (empty set OK).
        assert cls.wps_before <= wps_after, f"用户原有 wps 进程有丢失（缺失 {cls.wps_before - wps_after}）"
        for _ in range(8):
            try:
                shutil.rmtree(cls.td_root)
                break
            except OSError:
                time.sleep(0.4)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="case-", dir=str(self.td_root)))
        self.cfg = {
            "data_dir": str(self.tmp / "data"),
            "network": {"mode": "intranet"},
            "model": {"route": "local", "provider": "ollama", "base_url": "http://127.0.0.1:9", "model": "", "timeout_sec": 2},
            "agent_core": {"enabled": True, "max_steps": 30, "max_model_calls": 2, "max_replans": 4, "task_timeout_sec": 180.0, "roles": {}},
            "safety": {"execution_style": "fluid"},
        }
        self.rt = AgentSessionRuntime(cfg=self.cfg, data_dir=str(self.tmp / "data"))

    def tearDown(self):
        # Ensure no lingering paused loop on this runtime.
        self.rt.context.resume()
        self.rt.context.cancel()

    def _confirm_yes(self, _payload):
        return True

    def _read_xlsx_rows(self, path: str) -> tuple[list[str], list[list]]:
        env = self.rt.registry.execute("office_sheet_read", {"path": path}, ToolContext(cfg=self.cfg))
        self.assertTrue(env.get("ok") and env.get("verified"), f"独立重开 Excel 失败：{env.get('error')}")
        d = env["data"]
        return list(d.get("columns") or []), [list(r) for r in (d.get("rows") or [])]

    # ------------------------------------------------------------------ 1. File batch

    def test_01_file_organize_preview_real_and_context_rollback(self):
        src = self.tmp / "批量原始文件"
        src.mkdir()
        exts = [".txt", ".log", ".csv", ".md"]
        orig = {}
        for i in range(20):
            p = src / f"记录_{i:02d}{exts[i % 4]}"
            p.write_text(f"内容哨兵-{i:02d}-唯一校验串", encoding="utf-8")
            orig[p.name] = _sha(p)
        orig_set = set(orig)

        # 1) Preview via natural instruction ("预览/不移动") must not touch disk and must not need confirmation
        r_prev = self.rt.run_turn(f"把 {src} 按扩展名整理一下（预览不移动）", confirm_cb=None)
        self.assertTrue(r_prev["ok"] and r_prev["goal_verified"], f"预演失败：{r_prev['say']}")
        self.assertEqual(set(p.name for p in src.iterdir() if p.is_file()), orig_set, "预演整理不得移动任何文件")

        # 2) Real organize through AgentLoop
        r_run = self.rt.run_turn(f"把 {src} 按扩展名整理", confirm_cb=self._confirm_yes)
        self.assertTrue(r_run["ok"] and r_run["goal_verified"], f"实跑整理失败：{r_run['say']}")
        self.assertEqual(r_run["agent"]["model_calls"], 0)
        moved_files = [p for p in src.rglob("*") if p.is_file() and ".dictascript-undo" not in str(p)]
        moved_hashes = sorted(_sha(p) for p in moved_files)
        self.assertEqual(moved_hashes, sorted(orig.values()), "整理后文件内容哈希多重集必须与整理前完全一致")
        subdirs = {p.parent.name.lower() for p in moved_files}
        self.assertTrue({e[1:] for e in exts}.issubset(subdirs), f"分类子目录不符合预期：{subdirs}")

        # 3) "刚才的内容不要了，重新来。" -> rollback real disk moves and verify
        r_rb = self.rt.run_turn("刚才的内容不要了，重新来。", confirm_cb=self._confirm_yes)
        self.assertTrue(r_rb["ok"], f"回滚失败：{r_rb}")
        restored = {p.name: _sha(p) for p in src.iterdir() if p.is_file()}
        self.assertEqual(set(restored.keys()), orig_set, "回滚后根目录文件名集合应恢复")
        self.assertEqual(restored, orig, "回滚后每个文件的 sha256 内容必须与最初一致")

    # ------------------------------------------------------------------ 2. CSV chain + table context

    def test_02_csv_filter_sort_export_xlsx_and_context_table(self):
        import csv as _csv
        csv_in = self.tmp / "销售数据.csv"
        rows = [
            ["A007", "上海", 88], ["B009", "北京", 120], ["C003", "深圳", 30],
            ["D012", "杭州", 65], ["E018", "广州", 50], ["F021", "成都", 15],
        ]
        with csv_in.open("w", encoding="utf-8-sig", newline="") as f:
            w = _csv.writer(f)
            w.writerow(["编号", "城市", "金额"])
            w.writerows(rows)
        out_xlsx = self.tmp / "筛选结果.xlsx"
        goal = f"读取 {csv_in}，筛选 金额>=50 并导出到 {out_xlsx} 表格"
        r = self.rt.run_turn(goal, confirm_cb=self._confirm_yes)
        self.assertTrue(r["ok"] and r["goal_verified"], f"CSV 管道失败：{r['say']} | {r.get('agent', {}).get('steps', [])[-2:]}")
        self.assertEqual(r["agent"]["model_calls"], 0)
        cols, back_rows = self._read_xlsx_rows(str(out_xlsx))
        self.assertEqual(cols, ["编号", "城市", "金额"])
        # String identifier code 'A007' stays string while numeric column 金额 stays numeric; every amount >= 50
        codes = [str(row[0]) for row in back_rows]
        self.assertIn("A007", codes)
        self.assertTrue(all(float(row[2]) >= 50 for row in back_rows), f"筛选结果存在金额<50的行：{back_rows}")
        expected_count = sum(1 for row in rows if row[2] >= 50)
        self.assertEqual(len(back_rows), expected_count)

        # Contextual: 把这些整理成表格 -> new xlsx from current last_table
        r2 = self.rt.run_turn("把这些整理成表格。", confirm_cb=self._confirm_yes)
        self.assertTrue(r2["ok"] and r2["goal_verified"], f"上下文整理成表格失败：{r2}")
        exports = list((Path(self.cfg["data_dir"]) / "exports").glob("整理表格_*.xlsx"))
        self.assertEqual(len(exports), 1)
        c2, r2_rows = self._read_xlsx_rows(str(exports[0]))
        self.assertEqual(c2, cols)
        self.assertEqual(len(r2_rows), expected_count)

    # ------------------------------------------------------------------ 3. PDF -> Excel pipeline

    def test_03_pdf_extract_and_export_to_excel_real(self):
        # Generate a real PDF using Word.Application COM (WPS Writer on this machine) ExportAsFixedFormat.
        import pythoncom
        import win32com.client as wc

        docx_path = self.tmp / "pdf_source.docx"
        pdf_path = self.tmp / "sentinel_source.pdf"
        sentinel = "跨文档哨兵Kimi-888"
        baseline_pids = set(_pids_of("wps.exe")) | set(_pids_of("WINWORD.EXE"))

        def make_pdf():
            pythoncom.CoInitialize()
            app = None
            doc = None
            try:
                app = wc.DispatchEx("Word.Application")
                app.Visible = False
                try:
                    app.DisplayAlerts = False
                    app.AutomationSecurity = 3
                except Exception:
                    pass
                doc = app.Documents.Add()
                rng = doc.Content
                rng.Text = f"{sentinel}\r\n第二行编码 007 保留测试内容。\r\n第三行 DictaScript Phase2 PDF"
                doc.SaveAs2(str(docx_path), FileFormat=16)
                doc.ExportAsFixedFormat(OutputFileName=str(pdf_path), ExportFormat=17)
                try:
                    doc.Close(SaveChanges=False)
                except Exception:
                    pass
                doc = None
                try:
                    app.Quit()
                except Exception:
                    # WPS Writer sometimes exits its COM server immediately after PDF export (RPC server gone).
                    pass
            finally:
                doc = None
                app = None
                pythoncom.CoUninitialize()

        t = threading.Thread(target=make_pdf, daemon=True)
        t.start()
        t.join(60.0)
        self.assertFalse(t.is_alive(), "生成 PDF 的 Word COM 线程超时")
        self.assertTrue(pdf_path.is_file() and pdf_path.stat().st_size > 200, "PDF 未真实生成")

        out_xlsx = self.tmp / "PDF提取表.xlsx"
        r = self.rt.run_turn(f"提取 {pdf_path} 的文字并整理成表格保存到 {out_xlsx}", confirm_cb=self._confirm_yes)
        self.assertTrue(r["ok"] and r["goal_verified"], f"PDF->Excel 失败：{r['say']} | {r.get('error')}")
        self.assertEqual(r["agent"]["model_calls"], 0)
        _c, back_rows = self._read_xlsx_rows(str(out_xlsx))
        joined = json.dumps(back_rows, ensure_ascii=False)
        self.assertIn(sentinel[:10], joined, f"Excel 回读内容未包含 PDF 哨兵文本：{joined[:300]}")

    # ------------------------------------------------------------------ 4. Cross-tab + save trace + parameterized replay

    def test_04_cross_tab_merge_save_trace_and_parameterized_replay(self):
        out_merged = self.tmp / "跨标签合并.xlsx"
        r1 = self.rt.run_turn(f"打开 {self.u1} 和 {self.u2} 提取表格并汇总导出到 {out_merged}", confirm_cb=self._confirm_yes)
        self.assertTrue(r1["ok"] and r1["goal_verified"], f"跨标签提取汇总失败：{r1['say']}")
        self.assertEqual(r1["agent"]["model_calls"], 0)
        cols, rows = self._read_xlsx_rows(str(out_merged))
        flat = json.dumps(rows, ensure_ascii=False)
        self.assertIn("苹果Alpha-11", flat)
        self.assertIn("香蕉Beta-22", flat)
        self.assertIn("007", flat, "编号 '007' 在跨标签提取写 Excel 时必须保留前导零字符串")
        self.assertIn("009", flat)

        # Save cross-tab trace: contains browser_tabs (replayable=False) -> stored for viewing, runnable=False honestly
        r_save1 = self.rt.run_turn("把刚刚完成的过程保存下来。", confirm_cb=self._confirm_yes)
        self.assertTrue(r_save1.get("tool_script") and r_save1["tool_script"]["ok"])
        ts1 = r_save1["tool_script"]
        self.assertFalse(ts1["runnable"], "含不可回放标签切换步骤的轨迹应如实标记 runnable=False，绝不删步凑跑")
        pv_bad = self.rt.preview_plan(ts1["id"])
        self.assertTrue(pv_bad["ok"] and pv_bad["runnable"] is False and pv_bad["review_id"] is None)

        # Now run single-URL replayable pipeline: browser_open + office_sheet_write
        single_xlsx = self.tmp / "单页原表.xlsx"
        r2 = self.rt.run_turn(f"打开 {self.u1} 提取表格并导出到 {single_xlsx}", confirm_cb=self._confirm_yes)
        self.assertTrue(r2["ok"] and r2["goal_verified"], f"单页导出失败：{r2['say']}")

        r_save2 = self.rt.run_turn("把刚刚完成的过程保存下来。", confirm_cb=self._confirm_yes)
        self.assertTrue(r_save2.get("tool_script", {}).get("runnable"), f"轨迹应可回放：{r_save2}")
        plan_id = r_save2["tool_script"]["id"]

        pv1 = self.rt.preview_plan(plan_id)
        self.assertTrue(pv1["ok"] and pv1["runnable"] and pv1["review_id"], pv1)
        self.assertEqual(pv1["model_calls_required"], 0)
        path_param = next(p["name"] for p in pv1["parameters"] if str(p["default"]).lower().endswith(".xlsx"))

        replay_xlsx = self.tmp / "参数化回放产物.xlsx"
        self.assertFalse(replay_xlsx.exists(), "回放产物在回放前不应存在（确保不是读取旧文件冒充）")
        pv2 = self.rt.preview_plan(plan_id, parameters={path_param: str(replay_xlsx)})
        self.assertTrue(pv2["ok"] and pv2["review_id"])
        # New preview invalidates pv1's ticket
        self.assertNotEqual(pv1["review_id"], pv2["review_id"])

        rep = self.rt.replay_plan(plan_id, pv2["review_id"], confirm_cb=self._confirm_yes)
        self.assertTrue(rep["ok"] and rep["goal_verified"], f"参数化回放失败：{rep}")
        self.assertEqual(rep["agent"]["model_calls"], 0)
        self.assertTrue(rep.get("model_calls_zero_confirmed"))
        self.assertTrue(replay_xlsx.is_file(), "回放必须用新参数真实生成新的 Excel 文件")
        _rc, replay_rows = self._read_xlsx_rows(str(replay_xlsx))
        self.assertIn("苹果Alpha-11", json.dumps(replay_rows, ensure_ascii=False))

        # Ticket one-time use: reusing pv2's ticket fails and never touches file mtime
        mtime_before = replay_xlsx.stat().st_mtime_ns
        rep_again = self.rt.replay_plan(plan_id, pv2["review_id"], confirm_cb=self._confirm_yes)
        self.assertFalse(rep_again["ok"])
        self.assertEqual(rep_again["error_code"], "E_INVALID_REVIEW")
        self.assertEqual(replay_xlsx.stat().st_mtime_ns, mtime_before)

        # revoke_all invalidates outstanding tickets (mirrors emergency stop invalidation)
        pv3 = self.rt.preview_plan(plan_id)
        self.assertTrue(pv3.get("review_id"))
        self.rt.plans.revoke_all()
        rep3 = self.rt.replay_plan(plan_id, pv3["review_id"], confirm_cb=self._confirm_yes)
        self.assertFalse(rep3["ok"] and rep3.get("goal_verified"), "撤销票据后绝不执行回放")

        self.rt.registry.execute("browser_close", {}, ToolContext(cfg=self.cfg))

    # ------------------------------------------------------------------ 5. Open last & tab neighbor

    def test_05_open_last_and_tab_neighbor_context(self):
        # Routing boundary first: fresh runtime must NOT capture contextual phrases or old test phrases
        fresh_rt = AgentSessionRuntime(cfg=self.cfg, data_dir=str(self.tmp / "fresh_data"))
        self.assertFalse(should_use_agent_core("不是复制", {}, self.cfg, fresh_rt))
        self.assertFalse(should_use_agent_core("打开刚才那个。", {}, self.cfg, fresh_rt))
        self.assertFalse(should_use_agent_core("把这些整理成表格。", {}, self.cfg, fresh_rt))
        self.assertTrue(should_use_agent_core("智能体：整理这个文件夹", {}, self.cfg, fresh_rt))

        # Open u1 then navigate to a third URL directly, then "打开刚才那个" should reopen last remembered url entity
        r_open1 = self.rt.run_turn(f"打开 {self.u1}", confirm_cb=self._confirm_yes)
        self.assertTrue(r_open1["ok"] and r_open1["goal_verified"], r_open1)
        # Establish two explicit tabs and tab siblings via browser_tabs(list)
        tnew = self.rt.registry.execute("browser_tabs", {"action": "new", "url": self.u2}, ToolContext(task_ctx=self.rt.context, cfg=self.cfg))
        self.assertTrue(tnew.get("ok") and tnew.get("verified"))
        tlist = self.rt.registry.execute("browser_tabs", {"action": "list"}, ToolContext(task_ctx=self.rt.context, cfg=self.cfg))
        self.assertTrue(tlist.get("ok") and tlist.get("verified"))
        tabs = tlist["data"]["tabs"]
        self.assertGreaterEqual(len(tabs), 2)

        # Switch to first tab so current active tab is known, then click/open it contextually, then neighbor
        tid0 = tabs[0]["target_id"]
        tid1 = tabs[1]["target_id"]
        self.rt.registry.execute("browser_tabs", {"action": "switch", "target_id": tid0}, ToolContext(task_ctx=self.rt.context, cfg=self.cfg))
        # Anchor context on tab0 explicitly via entity API (tab0 was in browser_tabs list)
        tab_entities = [e for e in self.rt.context.entity_stack if e["kind"] == "tab"]
        self.assertGreaterEqual(len(tab_entities), 2)
        anchor = next(e for e in tab_entities if (e.get("ref") or {}).get("target_id") == tid0)
        self.rt.context.remember_entity("tab", anchor["label"], ref=anchor["ref"], siblings_key=anchor["siblings_key"], sibling_index=anchor["sibling_index"])

        # Open tab0 via contextual reference? '打开刚才那个' for tab kind? Use neighbor directly: 不是这个，是旁边那个
        r_nei = self.rt.run_turn("不是这个，是旁边那个。", confirm_cb=self._confirm_yes)
        self.assertTrue(r_nei["ok"] and r_nei["goal_verified"], f"标签邻居切换失败：{r_nei}")
        info = self.rt.context.get_slot("last_tabs_action") or {}
        cur_tid = info.get("current_target_id")
        self.assertNotEqual(cur_tid, tid0, "旁边那个必须切换到与刚才不同的真实标签页")
        self.assertIn(cur_tid, {t["target_id"] for t in tabs})

        # "打开刚才那个" on a URL entity: run u1 then browser_tabs action new to move away, then 打开刚才那个
        self.rt.context.remember_entity("url", self.u1, ref=self.u1)
        r_last = self.rt.run_turn("打开刚才那个。", confirm_cb=self._confirm_yes)
        self.assertTrue(r_last["ok"] and r_last["goal_verified"], f"打开刚才那个失败：{r_last}")
        self.assertTrue(should_use_agent_core("打开刚才那个。", {}, self.cfg, self.rt))

        self.rt.registry.execute("browser_close", {}, ToolContext(cfg=self.cfg))

    # ------------------------------------------------------------------ 6. Spatial neighbor Win32 button click

    def test_06_spatial_neighbor_win32_button_click(self):
        win = _ThreeBtnWindow()
        win.create()
        self.addCleanup(win.close)
        fg_before = int(_u32.GetForegroundWindow())

        # Observe UIA tree to populate element siblings with real screen rects
        obs_env = _run_pumped(lambda: self.rt.registry.execute(
            "desktop_observe", {"hwnd": win.top, "include_ocr": False, "max_nodes": 80},
            ToolContext(task_ctx=self.rt.context, cfg=self.cfg)))
        self.assertTrue(obs_env.get("ok") and obs_env.get("verified"), f"desktop_observe 失败：{obs_env}")

        # 1) Click middle button by name with expect_text -> verified via real window static text
        r_mid = _run_pumped(lambda: self.rt.run_turn(
            "点击“中按钮Bravo”，期望显示“Clicked-M”", confirm_cb=self._confirm_yes))
        self.assertTrue(r_mid["ok"] and r_mid["goal_verified"], f"中按钮点击未核实：{r_mid['say']} | {r_mid.get('agent', {}).get('steps')}")
        self.assertEqual(_get_text(win.label), "Clicked-M")
        self.assertEqual(win.click_log, ["中按钮Bravo"])

        # 2) "不是这个，是旁边那个。" -> spatial sibling click on adjacent button, NOT middle button again
        r_nei = _run_pumped(lambda: self.rt.run_turn("不是这个，是旁边那个。", confirm_cb=self._confirm_yes))
        self.assertTrue(r_nei["ok"] and r_nei["goal_verified"], f"旁边按钮点击未核实：{r_nei['say']} | {r_nei.get('execution')}")
        self.assertEqual(len(win.click_log), 2, f"应恰好点击两次不同按钮，实际 click_log={win.click_log}")
        self.assertEqual(win.click_log[0], "中按钮Bravo")
        self.assertIn(win.click_log[1], ("左按钮Alpha", "右按钮Charlie"), f"第二次应点在空间相邻按钮上：{win.click_log}")
        self.assertEqual(win.click_log.count("中按钮Bravo"), 1, "绝不能把中间按钮再点一次")
        # Window must never have stolen foreground focus
        self.assertNotEqual(int(_u32.GetForegroundWindow()), win.top)

        win.close()
        self.assertFalse(_u32.IsWindow(win.top))

    # ------------------------------------------------------------------ 7. Pause / steer / resume / cancel via DesktopWebApi

    def _register_pump_tool(self, rt, name: str = "qa_pump_wait"):
        def _fn(a, ctx):
            ms = int(a.get("ms") or 1000)
            end = time.monotonic() + ms / 1000.0
            steps = 0
            while time.monotonic() < end:
                ctx.check()  # blocks inside pause_check while paused; raises ToolError E_CANCELLED when cancelled
                time.sleep(0.025)
                steps += 1
            return {"ok": True, "verified": True, "side_effect_committed": False,
                    "data": {"ticks": steps, "ms": ms}}

        rt.registry.register(ToolSpec(
            name=name, description="测试专用可暂停计时探针（纯等待不写盘）",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"ms": {"type": "integer"}}, "required": ["ms"]},
            output_schema={"type": "object"}, when_to_use=("测试暂停控制",), risk_level="read",
            risk_categories=(), timeout_sec=30.0,
            verify=lambda a, e, v: {"verified": e.get("ok") is True and (e.get("data") or {}).get("ticks", 0) > 0},
            recordable=False, replayable=False, parameterizable=False, fn=_fn,
        ))

    def test_07_pause_steer_resume_via_webui_submit_and_cancel_via_stop(self):
        import webui
        self._register_pump_tool(self.rt)
        api = webui.DesktopWebApi(self.cfg)
        api.agent._agent_runtime = self.rt
        api.agent.hooks.confirm = self._confirm_yes

        f1 = self.tmp / "stage1.txt"
        f2_old = self.tmp / "old_unexecuted.txt"
        f_new = self.tmp / "steer_added.txt"

        steps = [
            {"tool": "files_write", "arguments": {"path": str(f1), "text": "第一阶段完成"}},
            {"tool": "qa_pump_wait", "arguments": {"ms": 3200}},
            {"tool": "files_write", "arguments": {"path": str(f2_old), "text": "旧计划后续文件"}},
        ]
        box = {}

        def run_bg():
            box["res"] = self.rt.run_turn("受控多步写入队列", confirm_cb=self._confirm_yes, initial_steps=steps)

        t = threading.Thread(target=run_bg, daemon=True)
        t.start()
        try:
            self.assertTrue(_wait_until(lambda: f1.is_file(), 10.0), "第一步文件未及时落盘")
            # Mark webui busy state as during active submission so submit() takes the in-flight branch
            with api.lock:
                api.state.update(busy=True, phase="thinking", status="正在执行…", status_kind="thinking")

            r_pause = api.submit("暂停")
            self.assertTrue(r_pause.get("ok") and r_pause.get("agent_control") == "paused", r_pause)
            self.assertEqual(self.rt.context.state, "paused")

            # While paused, send a concrete correction/append via api.submit (real GUI busy path)
            steer_text = f"把“追加要求-已生效”写入 {f_new}"
            r_steer = api.submit(steer_text)
            self.assertTrue(r_steer.get("ok") and r_steer.get("steered"), f"暂停中追加失败：{r_steer}")

            # Snapshot disk state: during 0.9s of paused time nothing new may be written
            snapshot = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.tmp.glob("*.txt")}
            time.sleep(0.9)
            after_snap = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.tmp.glob("*.txt")}
            self.assertEqual(snapshot, after_snap, "暂停期间磁盘上绝不能发生任何新文件写入或修改！")
            self.assertFalse(f_new.exists())

            r_resume = api.submit("继续")
            self.assertTrue(r_resume.get("ok") and r_resume.get("agent_control") == "resumed", r_resume)
            t.join(25.0)
            self.assertFalse(t.is_alive(), "恢复后循环未按时完成")
            res = box["res"]
            self.assertTrue(res.get("ok") and res.get("goal_verified"), f"恢复后结果未达成：{res['say']}")
            self.assertTrue(f_new.is_file(), "追加的新文件必须真实写入")
            self.assertEqual(f_new.read_text("utf-8"), "追加要求-已生效")
            self.assertFalse(f2_old.exists(), "被追加/纠正替换掉的旧剩余步骤不应再执行")
        finally:
            self.rt.context.resume()
            with api.lock:
                api.state.update(busy=False)
            t.join(5.0)

        # Second run: cancel via real api.stop() must stop promptly and never execute remaining file write
        f_cancel_before = self.tmp / "before_cancel.txt"
        f_cancel_after = self.tmp / "after_cancel.txt"
        steps2 = [
            {"tool": "files_write", "arguments": {"path": str(f_cancel_before), "text": "已写入"}},
            {"tool": "qa_pump_wait", "arguments": {"ms": 9000}},
            {"tool": "files_write", "arguments": {"path": str(f_cancel_after), "text": "不应执行"}},
        ]
        box2 = {}
        t2 = threading.Thread(target=lambda: box2.setdefault("res", self.rt.run_turn("可取消测试队列", confirm_cb=self._confirm_yes, initial_steps=steps2)), daemon=True)
        # begin_turn clears context._cancel from previous turn; api.agent.stop may have been touched by api.stop later
        api.agent.stop.reset()
        with api.lock:
            api.state.update(busy=True, phase="thinking", status="正在执行…", status_kind="thinking")
        t2.start()
        try:
            self.assertTrue(_wait_until(lambda: f_cancel_before.is_file(), 10.0))
            t_stop0 = time.monotonic()
            sres = api.stop()
            self.assertTrue(sres.get("ok"))
            t2.join(6.0)
            self.assertFalse(t2.is_alive(), "api.stop() 后智能体未在 6 秒内退出")
            elapsed = time.monotonic() - t_stop0
            self.assertLess(elapsed, 6.0)
            time.sleep(0.4)
            self.assertTrue(f_cancel_before.is_file())
            self.assertFalse(f_cancel_after.exists(), "取消后剩余步骤文件绝不能落盘！")
            r2 = box2["res"]
            self.assertFalse(r2["ok"])
            self.assertTrue(r2["cancelled"] or r2["error_code"] == "E_CANCELLED", r2.get("error_code"))
        finally:
            api.agent.stop.reset()
            with api.lock:
                api.state.update(busy=False)
            t2.join(5.0)

    # ------------------------------------------------------------------ 8. Web DOM fill + click verification

    def test_08_web_dom_fill_and_click_real_verification(self):
        goal = f'打开 {self.u_dom} 在输入框输入“搜索哨兵XYZ”，然后点击“执行搜索按钮”，期望出现“已点中哨兵-DOM-OK”'
        r = self.rt.run_turn(goal, confirm_cb=self._confirm_yes)
        self.assertTrue(r["ok"] and r["goal_verified"], f"网页 DOM 交互未达成：{r['say']} | {r.get('agent', {}).get('steps')}")
        self.assertEqual(r["agent"]["model_calls"], 0)
        # Independent CDP DOM probe to confirm exact page DOM state contains our typed value (proving input + click both landed)
        from tools_browser import _MANAGER
        tid = _MANAGER.target_id
        raw = _MANAGER.call_fn(tid, "function(){var kw=document.getElementById('kw');var out=document.getElementById('out');return {v: kw?kw.value:'', t: out?out.textContent:''};}", [], timeout=10.0)
        self.assertEqual(raw.get("v"), "搜索哨兵XYZ", f"输入框实际 DOM value 不符：{raw}")
        self.assertIn("已点中哨兵-DOM-OK|搜索哨兵XYZ", raw.get("t") or "", f"点击后 DOM 结果文本不符：{raw}")
        self.rt.registry.execute("browser_close", {}, ToolContext(cfg=self.cfg))


if __name__ == "__main__":
    unittest.main()
