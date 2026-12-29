"""End-to-end real-COM tests for Phase 2 Office/WPS tools.

Never mocks COM. Protects pre-existing user Office/WPS processes by asserting their
baseline PIDs remain alive throughout, and that no newly spawned Office processes linger.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

# Ensure desktop-agent is importable when unittest discovery is invoked from repo root.
_DA_DIR = str(Path(__file__).resolve().parents[1])
if _DA_DIR not in sys.path:
    sys.path.insert(0, _DA_DIR)

from tool_registry import ToolContext, ToolRegistry
from task_context import TaskContext
import office_com
import tools_office

WPS_REPORT: list[str] = []


def _pids_by_name(names: tuple[str, ...]) -> set[int]:
    return set(office_com.snapshot_process_pids(names).keys())


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _pid_age_seconds(pid: int) -> float:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return 0.0
    try:
        c, e, k, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        if not k32.GetProcessTimes(h, ctypes.byref(c), ctypes.byref(e), ctypes.byref(k), ctypes.byref(u)):
            return 0.0
        ft = (int(c.dwHighDateTime) << 32) | int(c.dwLowDateTime)
        created = (ft - 116444736000000000) / 1e7
        return max(0.0, time.time() - created)
    finally:
        k32.CloseHandle(h)


def _wait_pids_gone(new_pids: set[int], timeout: float = 10.0) -> set[int]:
    deadline = time.monotonic() + timeout
    remaining = set(new_pids)
    while time.monotonic() < deadline:
        alive = office_com.snapshot_process_pids()
        remaining = {p for p in remaining if p in alive}
        if not remaining:
            return set()
        time.sleep(0.4)
    return remaining


class Phase2OfficeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.baseline_wps = _pids_by_name(("wps.exe",))
        # Long-lived WPS processes (>3 min old at test start) belong to the user session; other
        # concurrent QA groups spawn short-lived /pdf WPS helpers that exit on their own schedule.
        cls.user_long_wps = {p for p in cls.baseline_wps if _pid_age_seconds(p) > 180.0}
        cls.baseline_et = _pids_by_name(("et.exe",))
        cls.baseline_excel = _pids_by_name(("excel.exe",))
        cls.baseline_winword = _pids_by_name(("winword.exe",))
        cls.baseline_wpsupdate = _pids_by_name(("wpsupdate.exe",))
        cls.tmp_ctx = tempfile.TemporaryDirectory(prefix="ds_office_test_")
        cls.tmpdir = Path(cls.tmp_ctx.name)
        cls.registry = ToolRegistry()
        cls.registry.register_many(tools_office.get_tool_specs())
        cls.base_pid_snapshot = (
            cls.user_long_wps | cls.baseline_et | cls.baseline_excel | cls.baseline_winword
        )
        print(f"\n[baseline] long-lived user wps PIDs={sorted(cls.user_long_wps)} (all wps={sorted(cls.baseline_wps)}) et={sorted(cls.baseline_et)} "
              f"excel={sorted(cls.baseline_excel)} winword={sorted(cls.baseline_winword)}")

    @classmethod
    def tearDownClass(cls) -> None:
        # Wait briefly for any slow COM server shutdown of processes spawned during tests, then assert.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            leftover_x = _pids_by_name(("excel.exe",)) - cls.baseline_excel
            leftover_w = _pids_by_name(("winword.exe",)) - cls.baseline_winword
            leftover_e = _pids_by_name(("et.exe",)) - cls.baseline_et
            if not leftover_x and not leftover_w and not leftover_e:
                break
            time.sleep(0.5)
        new_x = _pids_by_name(("excel.exe",)) - cls.baseline_excel
        new_w = _pids_by_name(("winword.exe",)) - cls.baseline_winword
        new_e = _pids_by_name(("et.exe",)) - cls.baseline_et
        alive_now = _pids_by_name(("wps.exe",)) | _pids_by_name(("et.exe", "excel.exe", "winword.exe"))
        dead_baseline = sorted(p for p in cls.base_pid_snapshot if not office_com.pid_is_alive(p))
        print(f"[teardown] baseline user PIDs dead={dead_baseline}; leftover new excel={new_x} winword={new_w} et={new_e}")
        # WPS COM startup may launch wpsupdate.exe under the redirected qa.py APPDATA, keeping
        # wpsupdate_*.log open past qa.py's TemporaryDirectory cleanup. Only handle NEW wpsupdate PIDs
        # (absent from baseline and located in Kingsoft directory); never touch baseline processes.
        upd_deadline = time.monotonic() + 15.0
        while time.monotonic() < upd_deadline:
            new_upd = _pids_by_name(("wpsupdate.exe",)) - cls.baseline_wpsupdate
            if not new_upd:
                break
            time.sleep(0.5)
        new_upd = _pids_by_name(("wpsupdate.exe",)) - cls.baseline_wpsupdate
        import ctypes
        k32 = ctypes.windll.kernel32
        for pid in sorted(new_upd):
            path = office_com.pid_exe_path(pid)
            if not (path.lower().endswith("wpsupdate.exe") and "kingsoft" in path.lower()):
                continue
            h = k32.OpenProcess(0x0001, False, int(pid))  # PROCESS_TERMINATE
            if h:
                try:
                    k32.TerminateProcess(h, 0)
                finally:
                    k32.CloseHandle(h)
        time.sleep(1.5)
        for line in WPS_REPORT:
            print("[WPS-REPORT]", line)
        cls.registry.shutdown()
        cls.tmp_ctx.cleanup()
        if dead_baseline:
            raise AssertionError(f"用户原有进程被杀死了: {dead_baseline}")
        if new_x or new_w or new_e:
            raise AssertionError(f"残留了本次测试新拉起的 Office 进程: excel={new_x} winword={new_w} et={new_e}")

    def setUp(self) -> None:
        self._test_start = time.monotonic()
        self._wps_pids_before = _pids_by_name(("wps.exe",))

    def tearDown(self) -> None:
        # Assert user's long-lived pre-existing WPS processes are still alive.
        dead_wps = [p for p in self.user_long_wps if not office_com.pid_is_alive(p)]
        self.assertEqual(dead_wps, [], f"测试期间用户长期驻留 wps 进程消失: {dead_wps}")
        elapsed = time.monotonic() - self._test_start
        print(f"[case] {self._testMethodName} elapsed={elapsed:.2f}s")

    def _ctx(self, tctx: TaskContext | None = None, budget: float = 110.0) -> ToolContext:
        return ToolContext(task_ctx=tctx, deadline=time.monotonic() + budget)

    def test_1_office_available(self):
        env = self.registry.execute("office_available", {}, self._ctx())
        self.assertTrue(env["ok"], env)
        self.assertTrue(env["verified"], env)
        d = env["data"]
        self.assertIn("Excel.Application", d["sheet_apps"])
        self.assertIn("Word.Application", d["doc_apps"])
        self.assertEqual(d["preferred_sheet"], "Excel.Application")
        self.assertEqual(d["preferred_doc"], "Word.Application")
        self.assertTrue(self.registry.get("office_available").cacheable)
        self.assertEqual(self.registry.get("office_available").risk_categories, ())

    def test_2_sheet_write_read_append_and_undo(self):
        xlsx = str(self.tmpdir / "销售统计.xlsx")
        tctx = TaskContext()
        tctx.begin_turn("写表格")
        cols = ["名称", "数量", "单价"]
        rows = [
            ["苹果", 10, 2.5],
            ["香蕉", 20, 3.2],
            ["橙子", 15, 4.1],
            ["梨", 8, 5.0],
            ["葡萄", 30, 6.75],
        ]
        wenv = self.registry.execute("office_sheet_write",
                                     {"path": xlsx, "columns": cols, "rows": rows, "sheet_name": "水果表"},
                                     self._ctx(tctx))
        self.assertTrue(wenv["ok"], wenv)
        self.assertTrue(wenv["verified"], wenv)
        self.assertEqual(wenv["data"]["row_count"], 5)
        self.assertEqual(wenv["data"]["app_used"], "Excel.Application")
        self.assertEqual(tctx.data_slots.get("last_table") is None, True)  # write does not set last_table

        st_before = os.stat(xlsx)
        renv = self.registry.execute("office_sheet_read", {"path": xlsx, "max_rows": 100}, self._ctx(tctx))
        st_after = os.stat(xlsx)
        self.assertTrue(renv["ok"], renv)
        self.assertTrue(renv["verified"], renv)
        self.assertEqual(renv["data"]["columns"], cols)
        self.assertEqual(renv["data"]["rows"], rows)
        self.assertEqual(renv["data"]["sheet"], "水果表")
        self.assertEqual(st_before.st_mtime_ns, st_after.st_mtime_ns)
        self.assertEqual(st_before.st_size, st_after.st_size)
        self.assertEqual(tctx.get_slot("last_table")["columns"], cols)

        # Read non-existent sheet -> clean E_SHEET_NOT_FOUND without side effects.
        s_miss = self.registry.execute("office_sheet_read", {"path": xlsx, "sheet": "不存在的工作表"}, self._ctx())
        self.assertFalse(s_miss["ok"])
        self.assertEqual(s_miss["error_code"], "E_SHEET_NOT_FOUND")
        self.assertFalse(s_miss["side_effect_committed"])

        # Append 2 rows -> read back total 7 rows and check appended values.
        tctx2 = TaskContext()
        tctx2.begin_turn("追加")
        extra = [["芒果", 12, 7.5], ["西瓜", 3, 18.0]]
        aenv = self.registry.execute("office_sheet_append", {"path": xlsx, "rows": extra}, self._ctx(tctx2))
        self.assertTrue(aenv["ok"], aenv)
        self.assertTrue(aenv["verified"], aenv)
        self.assertEqual(aenv["data"]["added"], 2)
        # total_rows is the physical last non-empty row (1 header + 5 data + 2 appended = 8);
        # office_sheet_read strips header into columns so its row_count is 7 data rows.
        self.assertEqual(aenv["data"]["total_rows"], 8)
        renv2 = self.registry.execute("office_sheet_read", {"path": xlsx}, self._ctx())
        self.assertTrue(renv2["ok"] and renv2["verified"], renv2)
        self.assertEqual(renv2["data"]["row_count"], 7)
        self.assertEqual(renv2["data"]["rows"][-2:], extra)
        # Undo append restores pre-append bytes too.
        rb_app = tctx2.rollback_last_turn()
        self.assertTrue(rb_app["ok"], rb_app)

        # Overwrite undo test: snapshot exact bytes before overwrite, then rollback.
        orig_bytes = _read_bytes(xlsx)
        tctx3 = TaskContext()
        tctx3.begin_turn("覆盖表格")
        wenv2 = self.registry.execute("office_sheet_write",
                                      {"path": xlsx, "columns": ["新列"], "rows": [["新值", ], ["第二行"]]},
                                      self._ctx(tctx3))
        self.assertTrue(wenv2["ok"] and wenv2["verified"], wenv2)
        self.assertNotEqual(_read_bytes(xlsx), orig_bytes)
        rb = tctx3.rollback_last_turn()
        self.assertTrue(rb["ok"] and rb["verified"], rb)
        self.assertEqual(_read_bytes(xlsx), orig_bytes)

        # New-file undo: only deletes when sha256 still matches what we wrote.
        new_xlsx = str(self.tmpdir / "待撤销新建.xlsx")
        tctx4 = TaskContext()
        tctx4.begin_turn("新建表格")
        wnew = self.registry.execute("office_sheet_write",
                                     {"path": new_xlsx, "columns": ["A"], "rows": [[1]]}, self._ctx(tctx4))
        self.assertTrue(wnew["ok"], wnew)
        self.assertTrue(os.path.isfile(new_xlsx))
        rb_new = tctx4.rollback_last_turn()
        self.assertTrue(rb_new["ok"], rb_new)
        self.assertFalse(os.path.exists(new_xlsx))

    def test_3_doc_write_and_read(self):
        docx = str(self.tmpdir / "验收文档.docx")
        sentinel = "这是用于端到端验收的真实段落哨兵 98765。"
        blocks = [
            {"text": "标题一", "style": "title"},
            {"text": "第二章", "style": "heading"},
            {"text": sentinel, "style": "normal"},
        ]
        tctx = TaskContext()
        wenv = self.registry.execute("office_doc_write", {"path": docx, "blocks": blocks}, self._ctx(tctx))
        self.assertTrue(wenv["ok"], wenv)
        self.assertTrue(wenv["verified"], wenv)
        self.assertEqual(wenv["data"]["block_count"], 3)
        self.assertTrue(os.path.isfile(docx))

        st_before = os.stat(docx)
        renv = self.registry.execute("office_doc_read", {"path": docx}, self._ctx(tctx))
        st_after = os.stat(docx)
        self.assertTrue(renv["ok"], renv)
        self.assertTrue(renv["verified"], renv)
        txt = renv["data"]["text"]
        self.assertIn(sentinel, txt)
        self.assertIn("标题一", txt)
        self.assertIn("第二章", txt)
        self.assertGreaterEqual(renv["data"]["paragraphs"], 3)
        self.assertEqual(renv["data"]["char_count"], len(txt))
        self.assertEqual(st_before.st_mtime_ns, st_after.st_mtime_ns)
        self.assertEqual(tctx.get_slot("last_text"), txt[:200000])

    def test_4_edge_cases(self):
        # Empty rows writes header-only xlsx cleanly.
        xlsx = str(self.tmpdir / "只有表头.xlsx")
        wenv = self.registry.execute("office_sheet_write",
                                     {"path": xlsx, "columns": ["甲", "乙"], "rows": []}, self._ctx())
        self.assertTrue(wenv["ok"] and wenv["verified"], wenv)
        renv = self.registry.execute("office_sheet_read", {"path": xlsx}, self._ctx())
        self.assertTrue(renv["ok"], renv)
        self.assertEqual(renv["data"]["columns"], ["甲", "乙"])
        self.assertEqual(renv["data"]["row_count"], 0)

        # Non-finite float rejected cleanly.
        bad = self.registry.execute("office_sheet_write",
                                    {"path": str(self.tmpdir / "bad.xlsx"), "columns": ["A"],
                                     "rows": [[float("inf")]]}, self._ctx())
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "E_INVALID_ARGS")
        self.assertFalse(os.path.exists(str(self.tmpdir / "bad.xlsx")))

        # Illegal worksheet characters sanitized safely.
        sname_bad = "测试[表]:*?/\\"
        ws_env = self.registry.execute("office_sheet_write",
                                       {"path": str(self.tmpdir / "工作表名清理.xlsx"), "columns": ["A"],
                                        "rows": [[1]], "sheet_name": sname_bad}, self._ctx())
        self.assertTrue(ws_env["ok"] and ws_env["verified"], ws_env)
        clean = ws_env["data"]["sheet_name"]
        self.assertTrue(clean)
        self.assertLessEqual(len(clean), 31)
        for ch in "[]:*?/\\":
            self.assertNotIn(ch, clean)

        # Missing file -> clean error and no leftover processes.
        miss = self.registry.execute("office_sheet_read",
                                     {"path": str(self.tmpdir / "根本不存在_12345.xlsx")}, self._ctx())
        self.assertFalse(miss["ok"])
        self.assertEqual(miss["error_code"], "E_FILE_NOT_FOUND")
        self.assertFalse(miss["side_effect_committed"])
        mdoc = self.registry.execute("office_doc_read",
                                     {"path": str(self.tmpdir / "不存在文档.docx")}, self._ctx())
        self.assertFalse(mdoc["ok"])
        self.assertFalse(mdoc["side_effect_committed"])

        # Forbidden directory write is refused before COM starts.
        fbd = self.registry.execute("office_sheet_write",
                                    {"path": r"C:\Windows\Temp\ds_forbidden_test.xlsx", "columns": ["A"],
                                     "rows": [[1]]}, self._ctx())
        self.assertFalse(fbd["ok"])
        self.assertEqual(fbd["error_code"], "E_FORBIDDEN_PATH")
        self.assertFalse(os.path.exists(r"C:\Windows\Temp\ds_forbidden_test.xlsx"))

    def test_5_wps_optional_probe(self):
        av = self.registry.execute("office_available", {}, self._ctx())
        self.assertTrue(av["ok"])
        wps_pids_before = _pids_by_name(("wps.exe",))
        if "Ket.Application" not in av["data"]["sheet_apps"]:
            WPS_REPORT.append("Ket.Application 未在注册表注册，跳过 WPS 表格实测。")
            return
        xlsx = str(self.tmpdir / "wps_测试.xlsx")
        t0 = time.monotonic()
        ctx = ToolContext(deadline=time.monotonic() + 75.0)
        # Direct fn call (bypasses registry 120s budget so we bound WPS at 75s via context deadline).
        spec = self.registry.get("office_sheet_write")
        try:
            raw = spec.fn({"path": xlsx, "columns": ["名称", "值"], "rows": [["甲", 1], ["乙", 2]],
                           "sheet_name": "WPS页", "app": "wps"}, ctx)
            dt = time.monotonic() - t0
            if raw.get("ok"):
                vrep = spec.verify({"path": xlsx, "columns": ["名称", "值"], "rows": [["甲", 1], ["乙", 2]],
                                    "app": "wps"}, {"ok": True, "data": raw["data"]}, self._ctx())
                self.assertTrue(vrep.get("verified"), vrep)
                renv = self.registry.execute("office_sheet_read", {"path": xlsx}, self._ctx())
                self.assertTrue(renv["ok"], renv)
                self.assertEqual(renv["data"]["rows"][:2], [["甲", 1], ["乙", 2]])
                WPS_REPORT.append(f"Ket.Application (app='wps') 写出 2 行 xlsx 成功并经独立读回验证一致，耗时 {dt:.2f}s；"
                                  f"data.app_used={raw['data']['app_used']}")
            else:
                WPS_REPORT.append(f"Ket.Application (app='wps') 返回失败 error_code={raw.get('error_code')} "
                                  f"error={raw.get('error')} 耗时 {dt:.2f}s（未伪造通过）。")
        except Exception as exc:
            WPS_REPORT.append(f"Ket.Application (app='wps') 抛出异常 {type(exc).__name__}: {str(exc)[:200]}，"
                              f"耗时 {time.monotonic() - t0:.2f}s（如实记录）。")

        # After WPS probe: all user's baseline wps processes still alive; any wps PIDs spawned by this
        # probe that did not exit are cleaned ONLY by office_com's new-PID cleanup (never touch before set).
        time.sleep(2.0)
        new_wps = _pids_by_name(("wps.exe",)) - self.baseline_wps - wps_pids_before
        for p in list(new_wps):
            # Check if it belongs to our temp output or et host; never terminate baseline PIDs.
            path = office_com.pid_exe_path(p)
            if path and "kingsoft" in path.lower() and office_com.pid_is_alive(p):
                # Give a couple seconds for natural exit; office_com cleanup already ran.
                pass
        still_new_wps = {p for p in new_wps if office_com.pid_is_alive(p)}
        if still_new_wps:
            WPS_REPORT.append(f"注意：WPS 探测后仍有新增 wps PID 存活 {sorted(still_new_wps)}（未触碰基线 PID）。")
        for p in self.user_long_wps:
            self.assertTrue(office_com.pid_is_alive(p), f"用户原有长期驻留 wps PID {p} 已消失！")


if __name__ == "__main__":
    unittest.main()
