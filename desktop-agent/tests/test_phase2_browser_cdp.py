"""Phase 2 browser DOM & cross-tab tests: real headless Edge + real CDP + local http.server only."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import socket
import subprocess
import sys
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from task_context import TaskContext
from tool_registry import ToolContext, ToolRegistry, validate_json
import tools_browser

PAGE1 = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>商品看板首页</title></head>
<body>
<h1>商品汇总看板</h1>
<table id="t1">
<tr><th>名称</th><th>单价</th><th>数量</th></tr>
<tr><td>机械键盘</td><td>299</td><td>12</td></tr>
<tr><td>无线鼠标</td><td>89</td><td>40</td></tr>
<tr><td>4K显示器</td><td>1599</td><td>5</td></tr>
<tr><td>USB集线器</td><td>69</td><td>25</td></tr>
</table>
<a href="/page2">查看第二页</a>
<button id="btn-sync" onclick="document.getElementById('status').textContent='已同步';document.getElementById('cnt').textContent=String(Number(document.getElementById('cnt').textContent)+1)">同步数据</button>
<div id="status">未同步</div><div id="cnt">0</div>
<input id="kw" type="text" placeholder="搜索关键词">
<button id="btn-submit" onclick="document.getElementById('out').textContent='已查询:'+document.getElementById('kw').value">提交</button>
<div id="out"></div>
<button id="btn-noop">无变化按钮</button>
<input id="pwd" type="password" value="secret-init">
</body></html>"""

PAGE2 = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>第二页明细表</title></head>
<body>
<h1>第二页区域明细</h1>
<table id="t2">
<tr><th>城市</th><th>销量</th></tr>
<tr><td>上海</td><td>101</td></tr>
<tr><td>北京</td><td>202</td></tr>
<tr><td>深圳</td><td>303</td></tr>
</table>
<p>第二页独立内容标记 PAGE2-OK</p>
</body></html>"""


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = PAGE1 if self.path in ("/", "/index.html") else PAGE2 if self.path == "/page2" else None
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260)]


def _msedge_pids() -> set[int]:
    pids: set[int] = set()
    kernel32 = ctypes.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if snap in (0, -1, 0xFFFFFFFFFFFFFFFF):
        return pids
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == "msedge.exe":
                pids.add(int(entry.th32ProcessID))
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return pids


def _edge_pids_with_profile(profile_dir: str) -> list[int]:
    if not profile_dir:
        return []
    script = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe'\" "
              "| Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                         capture_output=True, text=True, timeout=20).stdout.strip()
    if not out:
        return []
    data = json.loads(out)
    if isinstance(data, dict):
        data = [data]
    needle = os.path.basename(os.path.normpath(profile_dir))
    return [int(r["ProcessId"]) for r in data if needle in str(r.get("CommandLine") or "")]


class TestBrowserCdpReal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.initial_msedge = _msedge_pids()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.http_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.http_thread.start()

        cls.registry = ToolRegistry()
        specs = tools_browser.get_tool_specs()
        for s in specs:
            cls.registry.register(s)
        cls.specs_by_name = {s.name: s for s in specs}
        cls.task_ctx = TaskContext()
        cls.ctx = ToolContext(task_ctx=cls.task_ctx)
        cls.open_data = None
        cls.root_pid = None
        cls.profile_dir = None

    @classmethod
    def tearDownClass(cls):
        try:
            tools_browser.registry_close = cls.registry.execute("browser_close", {}, cls.ctx)
        except Exception:
            pass
        tools_browser._reset_for_tests()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        time.sleep(0.3)
        now = _msedge_pids()
        missing = cls.initial_msedge - now
        assert not missing, f"用户原有 msedge 进程丢失: {missing}"

    def _run(self, name: str, args: dict):
        r = self.registry.execute(name, args, self.ctx)
        return r

    def test_01_open_navigate_snapshot_and_schema(self):
        r1 = self._run("browser_open", {"url": self.base + "/"})
        self.assertTrue(r1.get("ok"), r1)
        self.assertTrue(r1.get("verified"), r1)
        self.assertTrue(r1["data"]["headless"])
        self.assertFalse(r1["data"]["reused"])
        self.assertEqual(r1["data"]["title"], "商品看板首页")
        type(self).open_data = r1["data"]
        type(self).root_pid = r1["data"]["pid"]
        type(self).profile_dir = tools_browser._MANAGER.profile_dir

        r_reuse = self._run("browser_open", {})
        self.assertTrue(r_reuse["ok"])
        self.assertTrue(r_reuse["data"]["reused"])

        nav = self._run("browser_navigate", {"url": self.base + "/"})
        self.assertTrue(nav["ok"], nav)
        self.assertTrue(nav["verified"], nav)
        self.assertEqual(nav["data"]["ready_state"], "complete")

        snap = self._run("browser_snapshot", {})
        self.assertTrue(snap["ok"], snap)
        self.assertTrue(snap["verified"], snap)
        validate_json(snap["data"], self.specs_by_name["browser_snapshot"].output_schema)
        self.assertEqual(snap["data"]["title"], "商品看板首页")
        self.assertIn("商品汇总看板", snap["data"]["headings"])
        self.assertTrue(any(l["href"].endswith("/page2") for l in snap["data"]["links"]))
        names = [e["name"] for e in snap["data"]["elements"]]
        self.assertIn("提交", names)
        self.assertIn("同步数据", names)
        # password field never leaks its value
        pwd_els = [e for e in snap["data"]["elements"] if e["is_password"]]
        self.assertTrue(pwd_els and all(e["value_preview"] == "" for e in pwd_els))
        type(self).snap1 = snap["data"]
        # TaskContext sibling tracking present
        sibs = self.task_ctx.sibling_sets.get(f"browser:{snap['data']['target_id']}:{snap['data']['generation']}")
        self.assertTrue(sibs and len(sibs) == len(snap["data"]["elements"]))

    def test_02_fill_and_stale_ref(self):
        kw = next(e for e in type(self).snap1["elements"] if e["tag"] == "input" and not e["is_password"])
        fill = self._run("browser_fill", {"ref": kw["ref"], "text": "测试关键词XYZ"})
        self.assertTrue(fill["ok"], fill)
        self.assertTrue(fill["verified"], fill)
        self.assertTrue(fill["data"]["value_matched"])
        self.assertEqual(fill["data"]["text_len"], len("测试关键词XYZ"))
        self.assertNotIn("测试关键词XYZ", json.dumps(fill["data"]))

        # Password refusal
        pwd_ref = next(e["ref"] for e in type(self).snap1["elements"] if e["is_password"])
        pr = self._run("browser_fill", {"ref": pwd_ref, "text": "should-not-write"})
        self.assertFalse(pr["ok"])
        self.assertEqual(pr["error_code"], "E_PASSWORD_FIELD")
        self.assertFalse(pr["side_effect_committed"])

        # Nonexistent ref -> stale/not found and no side effect
        bad = self._run("browser_fill", {"ref": "r99999", "text": "abc"})
        self.assertFalse(bad["ok"])
        self.assertIn(bad["error_code"], ("E_STALE_REF", "E_NOT_FOUND"))
        self.assertFalse(bad["side_effect_committed"])

        # Stale ref after navigation to page2 -> E_STALE_REF, side_effect_committed False
        stale_ref = next(e["ref"] for e in type(self).snap1["elements"] if e["name"] == "同步数据")
        nav = self._run("browser_navigate", {"url": self.base + "/page2"})
        self.assertTrue(nav["ok"], nav)
        self.assertIn("第二页", nav["data"]["title"])
        stale = self._run("browser_click", {"ref": stale_ref})
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error_code"], "E_STALE_REF")
        self.assertFalse(stale["side_effect_committed"])

    def test_03_click_verification_and_noop(self):
        # Return to page 1 and snapshot fresh
        nav = self._run("browser_navigate", {"url": self.base + "/"})
        self.assertTrue(nav["ok"], nav)
        snap = self._run("browser_snapshot", {})["data"]
        type(self).snap1 = snap

        # Fill + click submit button by text with expect_text
        fill = self._run("browser_fill", {"selector": "#kw", "text": "测试关键词XYZ"})
        self.assertTrue(fill["verified"], fill)
        click = self._run("browser_click", {"text": "提交", "expect_text": "已查询:测试关键词XYZ"})
        self.assertTrue(click["ok"], click)
        self.assertTrue(click["verified"], click)
        self.assertTrue(click["data"]["text_observed"])

        # Click sync button by ref with expect_text
        sync_ref = next(e["ref"] for e in snap["elements"] if e["name"] == "同步数据")
        c2 = self._run("browser_click", {"ref": sync_ref, "expect_text": "已同步"})
        self.assertTrue(c2["ok"] and c2["verified"], c2)

        # Click no-op button: DOM click dispatched but nothing changes -> ok True, verified False
        noop = self._run("browser_click", {"selector": "#btn-noop"})
        self.assertTrue(noop["ok"], noop)
        self.assertFalse(noop["verified"])

        # Ambiguous text ('button' matching multiple?) -> use selector matching multiple
        amb = self._run("browser_click", {"selector": "button"})
        self.assertFalse(amb["ok"])
        self.assertEqual(amb["error_code"], "E_AMBIGUOUS")
        self.assertFalse(amb["side_effect_committed"])

    def test_04_cross_tab_extract_and_close(self):
        t1 = self._run("browser_tabs", {"action": "list"})
        self.assertTrue(t1["ok"], t1)
        tab1_id = t1["data"]["current_target_id"]
        self.assertTrue(any(t["target_id"] == tab1_id for t in t1["data"]["tabs"]))

        newr = self._run("browser_tabs", {"action": "new", "url": self.base + "/page2"})
        self.assertTrue(newr["ok"], newr)
        tab2_id = newr["data"]["current_target_id"]
        self.assertNotEqual(tab2_id, tab1_id)
        lst = self._run("browser_tabs", {"action": "list"})
        self.assertGreaterEqual(lst["data"]["count"], 2)

        sw1 = self._run("browser_tabs", {"action": "switch", "target_id": tab1_id})
        self.assertTrue(sw1["ok"] and sw1["verified"], sw1)
        ex1 = self._run("browser_extract", {"kind": "tables", "target_id": tab1_id})
        self.assertTrue(ex1["ok"] and ex1["verified"], ex1)
        self.assertEqual(ex1["data"]["columns"], ["名称", "单价", "数量"])
        self.assertEqual(len(ex1["data"]["rows"]), 4)
        self.assertIn(["机械键盘", "299", "12"], ex1["data"]["rows"])
        self.assertEqual(self.task_ctx.get_slot("last_table")["rows"], ex1["data"]["rows"])

        sw2 = self._run("browser_tabs", {"action": "switch", "target_id": tab2_id})
        self.assertTrue(sw2["ok"] and sw2["verified"], sw2)
        # ensure tab2 page loaded
        time.sleep(0.4)
        ex2 = self._run("browser_extract", {"kind": "tables", "target_id": tab2_id})
        self.assertTrue(ex2["ok"] and ex2["verified"], ex2)
        self.assertEqual(ex2["data"]["columns"], ["城市", "销量"])
        self.assertEqual(ex2["data"]["rows"], [["上海", "101"], ["北京", "202"], ["深圳", "303"]])
        # Merge cross-tab extracted data and confirm disjoint real values
        merged = ex1["data"]["rows"] + ex2["data"]["rows"]
        self.assertEqual(len(merged), 7)

        links = self._run("browser_extract", {"kind": "links", "target_id": tab1_id})
        self.assertTrue(links["ok"] and links["verified"], links)
        self.assertTrue(links["data"]["count"] >= 1)
        text_ex = self._run("browser_extract", {"kind": "text", "target_id": tab2_id})
        self.assertIn("PAGE2-OK", text_ex["data"]["text"])

        close_t2 = self._run("browser_tabs", {"action": "close", "target_id": tab2_id})
        self.assertTrue(close_t2["ok"] and close_t2["verified"], close_t2)
        ids_after = [t["target_id"] for t in close_t2["data"]["tabs"]]
        self.assertNotIn(tab2_id, ids_after)
        self.assertIn(tab1_id, ids_after)

        # Closing nonexistent tab returns E_TAB_NOT_FOUND without side effect
        again = self._run("browser_tabs", {"action": "close", "target_id": tab2_id})
        self.assertFalse(again["ok"])
        self.assertEqual(again["error_code"], "E_TAB_NOT_FOUND")
        self.assertFalse(again["side_effect_committed"])

    def test_05_navigate_connection_refused(self):
        # Reserve then release a port so connection is refused deterministically
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(("127.0.0.1", 0))
        free_port = s.getsockname()[1]
        s.close()
        r = self._run("browser_navigate", {"url": f"http://127.0.0.1:{free_port}/x", "timeout_ms": 8000})
        self.assertFalse(r["ok"], r)
        self.assertIn(r.get("error_code"), ("E_PAGE_LOAD_ERROR", "E_NAV_FAILED"), r)
        self.assertTrue(r.get("side_effect_committed"))

    def test_06_clean_close_and_user_edge_untouched(self):
        info = tools_browser._MANAGER
        pdir = info.profile_dir
        pid = info.proc.pid if info.proc else 0
        r = self._run("browser_close", {})
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["verified"], r)
        self.assertTrue(r["data"]["closed"])
        self.assertTrue(r["data"]["own_process_exited"])
        self.assertTrue(r["data"]["profile_cleaned"])
        self.assertFalse(os.path.exists(pdir))
        # Ensure no leftover msedge processes reference our profile path
        deadline = time.monotonic() + 4.0
        residual = _edge_pids_with_profile(pdir or "")
        while residual and time.monotonic() < deadline:
            time.sleep(0.3)
            residual = _edge_pids_with_profile(pdir or "")
        self.assertEqual(residual, [])
        now = _msedge_pids()
        self.assertTrue(type(self).initial_msedge.issubset(now),
                        f"用户原有 msedge 进程减少: {type(self).initial_msedge - now}")
