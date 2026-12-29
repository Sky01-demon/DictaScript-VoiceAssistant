"""Phase 2 real-environment tests for files / data / pdf tools.

Everything runs inside tempfile.TemporaryDirectory. Office instances are created ONLY via
DispatchEx in isolated STA threads (never attached to user instances, never taskkilled).
"""
from __future__ import annotations

import csv
import hashlib
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "desktop-agent")]

from tool_registry import ToolContext, ToolRegistry
from task_context import TaskContext
import tools_data
import tools_files
import tools_pdf


def _make_pdf_fixture(docx_path: str, pdf_path: str, text: str) -> dict:
    """Create a real PDF via an isolated, invisible Word/WPS COM instance in its own STA thread."""
    import queue
    q: queue.Queue = queue.Queue()

    def worker():
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        app = None
        doc = None
        err = None
        pids_added = []
        try:
            before = tools_pdf.snapshot_office_pids()["wps"]
            app = win32com.client.DispatchEx("Word.Application")
            app.Visible = False
            app.DisplayAlerts = False
            app.AutomationSecurity = 3
            app_path = str(getattr(app, "Path", "") or "")
            doc = app.Documents.Add()
            doc.Content.Text = text
            doc.SaveAs2(docx_path, FileFormat=16)
            doc.SaveAs2(pdf_path, FileFormat=17)
            after = tools_pdf.snapshot_office_pids()["wps"]
            pids_added = sorted(after - before)
            doc.Close(0)
            doc = None
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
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
            pythoncom.CoUninitialize()
        q.put({"error": err, "app_path": app_path, "pids_added": pids_added})

    t = threading.Thread(target=worker, name="pdf-fixture-sta")
    t.start()
    t.join(timeout=90)
    t_res = q.get() if not q.empty() else {"error": "Timeout waiting for PDF fixture STA thread", "app_path": "", "pids_added": []}
    t_res["ok"] = t_res["error"] is None and os.path.isfile(pdf_path) and os.path.getsize(pdf_path) > 0
    return t_res


def _wps_cmdline_map(pids: set[int]) -> dict[int, str]:
    """Fetch command lines for the given PIDs (read-only CIM query)."""
    if not pids:
        return {}
    import subprocess
    id_list = ",".join(str(int(p)) for p in pids)
    ps = (f"Get-CimInstance Win32_Process -Filter \"ProcessId={next(iter(pids))}\" | Out-Null; "
          f"Get-CimInstance Win32_Process | Where-Object {{ {id_list} -contains $_.ProcessId }} | "
          f"Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=20)
        import json
        items = json.loads(r.stdout) if r.stdout.strip() else []
        if isinstance(items, dict):
            items = [items]
        return {int(i["ProcessId"]): str(i.get("CommandLine") or "") for i in items}
    except Exception:
        return {}


def _snapshot_tree(root: str) -> dict[str, bytes]:
    out = {}
    for base, dirs, files in os.walk(root):
        for d in dirs:
            full_d = os.path.join(base, d)
            out[os.path.relpath(full_d, root) + "\\"] = b"<DIR>"
        for f in files:
            full = os.path.join(base, f)
            with open(full, "rb") as fh:
                out[os.path.relpath(full, root)] = fh.read()
    return out


class Phase2FilesDataPdfTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = ToolRegistry()
        for mod in (tools_files, tools_data, tools_pdf):
            cls.reg.register_many(mod.get_tool_specs())

    @classmethod
    def tearDownClass(cls):
        cls.reg.shutdown()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ds-p2-test-")
        self.dir = self._tmp.name
        self.tc = TaskContext()
        self.ctx = ToolContext(task_ctx=self.tc)

    def tearDown(self):
        self._tmp.cleanup()

    def run_tool(self, name: str, args: dict, ctx: ToolContext | None = None):
        env = self.reg.execute(name, args, ctx or self.ctx)
        return env

    # ------------------------------------------------------------------ 1. path safety
    def test_01_path_safety_and_atomic_precheck(self):
        for bad in (r"C:\Windows\System32", r"D:\LegacyAutomation", "C:\\"):
            with self.subTest(bad=bad):
                env = self.run_tool("files_list", {"directory": bad})
                self.assertFalse(env["ok"], f"应当拒绝 {bad}: {env}")
                self.assertFalse(env.get("side_effect_committed", False))

        # files_organize escaping directory via ../ in dst and src: rejected pre-execution, zero moves.
        work = os.path.join(self.dir, "work")
        os.makedirs(work)
        a_path = os.path.join(work, "a.txt")
        outside_path = os.path.join(self.dir, "outside.txt")
        with open(a_path, "wb") as f:
            f.write(b"alpha-keep")
        with open(outside_path, "wb") as f:
            f.write("外部文件不动".encode("utf-8"))

        esc_dst = os.path.join(work, "..", "escaped_out.txt")
        env1 = self.run_tool("files_organize", {
            "directory": work,
            "moves": [{"src": a_path, "dst": os.path.join(work, "sub", "b.txt")},
                      {"src": a_path, "dst": esc_dst}],
            "conflict": "rename",
        })
        self.assertFalse(env1["ok"], env1)
        self.assertFalse(env1["side_effect_committed"], env1)
        self.assertEqual(os.listdir(work), ["a.txt"])
        self.assertFalse(os.path.exists(esc_dst))
        self.assertFalse(os.path.exists(os.path.join(self.dir, "work", "sub")))

        env2 = self.run_tool("files_organize", {
            "directory": work,
            "moves": [{"src": os.path.join(work, "..", "outside.txt"), "dst": os.path.join(work, "inside.txt")}],
        })
        self.assertFalse(env2["ok"], env2)
        self.assertFalse(env2["side_effect_committed"])
        self.assertTrue(os.path.isfile(a_path))
        with open(outside_path, "rb") as f:
            self.assertEqual(f.read(), "外部文件不动".encode("utf-8"))

        # Also forbidden protected legacy paths directly rejected by safe_path helper.
        with self.assertRaises(Exception):
            tools_files.safe_path(r"D:\LegacyAutomation", must_exist=False, allow_missing_leaf=True)

    # ------------------------------------------------------------------ 2. batch organize loop
    def test_02_organize_dryrun_real_undo_and_neighbors(self):
        exts = [".txt", ".txt", ".txt", ".txt",
                ".csv", ".csv", ".csv", ".csv",
                ".json", ".json", ".json",
                ".md", ".md", ".md",
                ".log", ".log", ".log",
                "", "", ""]
        self.assertEqual(len(exts), 20)
        orig_bytes: dict[str, bytes] = {}
        for i, ext in enumerate(exts):
            name = f"资料{i:02d}{ext}" if ext else f"无扩展{i:02d}"
            content = f"标记-{i}-{name}：中文正文内容。".encode("utf-8")
            with open(os.path.join(self.dir, name), "wb") as f:
                f.write(content)
            orig_bytes[name] = content

        # Pre-existing conflicting targets inside TXT (or category) folder: must never be overwritten.
        txt_dir = os.path.join(self.dir, "TXT")
        os.makedirs(txt_dir)
        conflict1 = os.path.join(txt_dir, "资料00.txt")
        conflict2 = os.path.join(txt_dir, "资料01.txt")
        pre_b1, pre_b2 = b"PRE_EXISTING_CONFLICT_1", b"PRE_EXISTING_CONFLICT_2"
        with open(conflict1, "wb") as f:
            f.write(pre_b1)
        with open(conflict2, "wb") as f:
            f.write(pre_b2)

        before_snap = _snapshot_tree(self.dir)
        dry = self.run_tool("files_organize", {"directory": self.dir, "rule": "extension", "dry_run": True})
        self.assertTrue(dry["ok"] and dry["verified"], dry)
        self.assertTrue(dry["data"]["dry_run"])
        self.assertEqual(dry["data"]["moved"], [])
        self.assertEqual(dry["data"]["planned_count"], 20)
        self.assertFalse(dry["side_effect_committed"])
        self.assertEqual(_snapshot_tree(self.dir), before_snap, "dry_run 后磁盘必须完全未变")

        # Plan tool also leaves disk untouched and unique dsts.
        plan = self.run_tool("files_plan", {"directory": self.dir, "rule": "extension"})
        self.assertTrue(plan["ok"] and plan["verified"], plan)
        self.assertEqual(plan["data"]["count"], 20)
        self.assertEqual(_snapshot_tree(self.dir), before_snap)

        # Sibling neighbor resolution on files_list results.
        fl = self.run_tool("files_list", {"directory": self.dir, "max_items": 100})
        self.assertTrue(fl["ok"] and fl["verified"], fl)
        entries = fl["data"]["entries"]
        self.assertGreaterEqual(len(entries), 10)
        # Pick a non-last entry from ctx.entity_stack, make it current, neighbor('right') = next in display order.
        pick_idx = 2
        pick_ent = next(e for e in self.tc.entity_stack
                        if e.get("siblings_key") and e.get("sibling_index") == pick_idx)
        self.tc.remember_entity(pick_ent["kind"], pick_ent["label"], ref=pick_ent["ref"], rect=None,
                                siblings_key=pick_ent["siblings_key"], sibling_index=pick_ent["sibling_index"])
        nb = self.tc.neighbor_entity("right")
        self.assertIsNotNone(nb)
        ordered_paths = [e["path"] for e in entries]
        self.assertEqual(nb["ref"], ordered_paths[pick_idx + 1],
                         "neighbor_entity('right') 应返回显示顺序相邻的下一个条目")

        # Real organize in its own turn so rollback_last_turn targets it cleanly.
        self.tc.begin_turn("测试批量整理")
        real = self.run_tool("files_organize", {"directory": self.dir, "rule": "extension", "conflict": "rename"})
        self.assertTrue(real["ok"] and real["verified"], real)
        self.assertEqual(real["data"]["moved_count"], 20)
        self.assertTrue(os.path.isfile(real["data"]["manifest_path"]))

        # Verify via os.listdir: category folder file counts and byte-identical original contents.
        expected_counts = {"TXT": 6, "CSV": 4, "JSON": 3, "MD": 3, "LOG": 3, "NO_EXT": 3}
        for sub, cnt in expected_counts.items():
            sub_path = os.path.join(self.dir, sub)
            self.assertTrue(os.path.isdir(sub_path), sub)
            self.assertEqual(len(os.listdir(sub_path)), cnt, f"{sub} 文件数不符: {os.listdir(sub_path)}")
        moved_contents = []
        for sub in expected_counts:
            for n in os.listdir(os.path.join(self.dir, sub)):
                with open(os.path.join(self.dir, sub, n), "rb") as f:
                    moved_contents.append(f.read())
        orig_multiset = sorted(list(orig_bytes.values()) + [pre_b1, pre_b2])
        self.assertEqual(sorted(moved_contents), orig_multiset, "移动后文件内容多重集必须与原文件+预置冲突文件完全一致")
        with open(conflict1, "rb") as f:
            self.assertEqual(f.read(), pre_b1)
        with open(conflict2, "rb") as f:
            self.assertEqual(f.read(), pre_b2)
        # Renamed files exist under (1) names, not overwriting pre-existing.
        self.assertTrue(os.path.isfile(os.path.join(txt_dir, "资料00 (1).txt")))
        self.assertTrue(os.path.isfile(os.path.join(txt_dir, "资料01 (1).txt")))

        # Rollback via TaskContext.rollback_last_turn: everything back to original root names.
        rb = self.tc.rollback_last_turn(self.ctx)
        self.assertTrue(rb["ok"] and rb["verified"], rb)
        for name, content in orig_bytes.items():
            p = os.path.join(self.dir, name)
            self.assertTrue(os.path.isfile(p), f"未恢复原文件 {name}")
            with open(p, "rb") as f:
                self.assertEqual(f.read(), content)
        with open(conflict1, "rb") as f:
            self.assertEqual(f.read(), pre_b1)
        self.assertFalse(os.path.exists(os.path.join(self.dir, tools_files._UNDO_DIRNAME)))

        # Also exercise files_undo tool itself (including renamed-conflict item returning to original src).
        self.tc.begin_turn("第二次整理")
        real2 = self.run_tool("files_organize", {"directory": self.dir, "rule": "extension", "conflict": "rename"})
        self.assertTrue(real2["ok"], real2)
        undo_env = self.run_tool("files_undo", {"directory": self.dir})
        self.assertTrue(undo_env["ok"] and undo_env["verified"], undo_env)
        self.assertEqual(undo_env["data"]["reverted"], 20)
        self.assertFalse(os.path.exists(undo_env["data"]["manifest_used"]))
        for name, content in orig_bytes.items():
            with open(os.path.join(self.dir, name), "rb") as f:
                self.assertEqual(f.read(), content)

    # ------------------------------------------------------------------ 3. write + read + undo
    def test_03_files_write_read_and_undo(self):
        p = os.path.join(self.dir, "新建文本.txt")
        text = "新文件哨兵-Gamma-42\n第二行中文。"
        self.tc.begin_turn("新建并读取文本")
        w = self.run_tool("files_write", {"path": p, "text": text})
        self.assertTrue(w["ok"] and w["verified"], w)
        self.assertTrue(w["data"]["created"])
        r = self.run_tool("files_read", {"path": p})
        self.assertTrue(r["ok"] and r["verified"], r)
        self.assertEqual(r["data"]["text"], text)
        self.assertIn(r["data"]["encoding"], ("utf-8-sig", "utf-8"))
        self.assertEqual(self.tc.get_slot("last_text"), text)
        rb = self.tc.rollback_last_turn(self.ctx)
        self.assertTrue(rb["ok"], rb)
        self.assertFalse(os.path.exists(p), "新建文件撤销后应被安全删除")

        # Overwrite existing -> undo restores exact original bytes; append also covered.
        with open(p, "wb") as f:
            f.write("原始字节-不可丢\r\n".encode("utf-8"))
        with open(p, "rb") as f:
            orig_disk = f.read()
        self.tc.begin_turn("覆盖文本")
        w2 = self.run_tool("files_write", {"path": p, "text": "覆盖后的内容"})
        self.assertTrue(w2["ok"] and w2["verified"], w2)
        self.assertFalse(w2["data"]["created"])
        w3 = self.run_tool("files_write", {"path": p, "text": "【追加尾】", "append": True})
        self.assertTrue(w3["ok"] and w3["verified"], w3)
        self.assertTrue(w3["data"]["sha256"])
        rb2 = self.tc.rollback_last_turn(self.ctx)
        self.assertTrue(rb2["ok"], rb2)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), orig_disk, "覆盖撤销必须恢复原字节")

        # Hash guard: if user modified file after creation, undo must NOT delete it.
        self.tc.begin_turn("新建后又被外部修改")
        self.run_tool("files_write", {"path": p + ".new", "text": "v1"})
        with open(p + ".new", "w", encoding="utf-8") as f:
            f.write("用户后来修改过的内容")
        rb3 = self.tc.rollback_last_turn(self.ctx)
        self.assertFalse(rb3["ok"])
        self.assertTrue(os.path.isfile(p + ".new"))

        # files_mkdir idempotency + empty-dir undo.
        dpath = os.path.join(self.dir, "子目录A")
        self.tc.begin_turn("建目录")
        mk1 = self.run_tool("files_mkdir", {"path": dpath})
        mk2 = self.run_tool("files_mkdir", {"path": dpath})
        self.assertTrue(mk1["data"]["created"] and not mk2["data"]["created"])
        self.assertTrue(self.tc.rollback_last_turn(self.ctx)["ok"])
        self.assertFalse(os.path.exists(dpath))

    # ------------------------------------------------------------------ 4. data pipeline
    def test_04_data_csv_filter_aggregate_export_chain(self):
        csv_path = os.path.join(self.dir, "采购表.csv")
        raw_rows = [
            ["类别", "商品", "price"],
            ["水果", "苹果", "15.5"],
            ["水果", "樱桃", "30"],
            ["水果", "芒果", "25"],
            ["蔬菜", "白菜", "8"],
            ["蔬菜", "番茄", "28"],
            ["文具", "铅笔", "2"],
        ]
        with open(csv_path, "w", encoding="utf-8", newline="") as f:
            csv.writer(f).writerows(raw_rows)

        t0 = self.run_tool("data_from_csv", {"path": csv_path})
        self.assertTrue(t0["ok"] and t0["verified"], t0)
        self.assertEqual(t0["data"]["row_count"], 6)
        self.assertEqual(t0["data"]["columns"], ["类别", "商品", "price"])
        self.assertIsInstance(t0["data"]["rows"][0][2], float)
        self.assertIsInstance(t0["data"]["rows"][1][2], int)

        # Chained filter without input -> acts on last_table (price > 20 -> 樱桃30, 芒果25, 番茄28).
        f_env = self.run_tool("data_filter", {"conditions": [{"column": "price", "op": "gt", "value": 20}]})
        self.assertTrue(f_env["ok"] and f_env["verified"], f_env)
        self.assertEqual(f_env["data"]["row_count"], 3)
        self.assertEqual(f_env["data"]["input_row_count"], 6)

        # Missing column error must be E_COLUMN_NOT_FOUND and leave last_table untouched.
        last_before = self.tc.get_slot("last_table")
        bad = self.run_tool("data_filter", {"conditions": [{"column": "不存在的价格", "op": "gt", "value": 1}]})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "E_COLUMN_NOT_FOUND", bad)
        self.assertFalse(bad.get("side_effect_committed", True))
        self.assertEqual(self.tc.get_slot("last_table"), last_before)

        # Sort chained on filtered table by price descending -> 30, 28, 25.
        s_env = self.run_tool("data_sort", {"keys": [{"column": "price", "descending": True}]})
        self.assertTrue(s_env["ok"] and s_env["verified"], s_env)
        self.assertEqual([r[2] for r in s_env["data"]["rows"]], [30, 28, 25])

        # Aggregate chained without input on the filtered/sorted last_table grouped by 类别.
        agg = self.run_tool("data_aggregate", {
            "group_by": ["类别"],
            "metrics": [{"op": "sum", "column": "price", "name": "总价"},
                        {"op": "avg", "column": "price", "name": "均价"},
                        {"op": "count", "name": "数量"}],
        })
        self.assertTrue(agg["ok"] and agg["verified"], agg)
        self.assertEqual(agg["data"]["columns"], ["类别", "总价", "均价", "数量"])
        self.assertEqual(agg["data"]["rows"], [["水果", 55.0, 27.5, 2], ["蔬菜", 28.0, 28.0, 1]])

        # Export CSV via input explicitly (precondition), independent read-back.
        out_csv = os.path.join(self.dir, "汇总导出.csv")
        ex = self.run_tool("data_to_csv", {"path": out_csv,
                                           "input": {"columns": agg["data"]["columns"], "rows": agg["data"]["rows"]}})
        self.assertTrue(ex["ok"] and ex["verified"], ex)
        with open(out_csv, "r", encoding="utf-8-sig", newline="") as f:
            back = list(csv.reader(f))
        self.assertEqual(len(back), 3)
        self.assertEqual(back[0], ["类别", "总价", "均价", "数量"])
        self.assertEqual(back[1], ["水果", "55.0", "27.5", "2"])
        self.assertEqual(back[2], ["蔬菜", "28.0", "28.0", "1"])

        # E_NO_TABLE_INPUT on fresh TaskContext without last_table.
        fresh = ToolContext(task_ctx=TaskContext())
        none_env = self.run_tool("data_filter", {"conditions": []}, ctx=fresh)
        self.assertFalse(none_env["ok"])
        self.assertEqual(none_env["error_code"], "E_NO_TABLE_INPUT")

    # ------------------------------------------------------------------ 5. PDF real roundtrip
    def test_05_pdf_real_roundtrip_and_process_safety(self):
        pids_before = tools_pdf.snapshot_office_pids()
        sentinel = "PDF哨兵Alpha-789"
        full_text = f"第一段：{sentinel}\r\n第二段：多段落中文与 English words 混合内容验证。"
        docx_path = os.path.join(self.dir, "往返样本.docx")
        pdf_path = os.path.join(self.dir, "往返样本.pdf")
        fix = _make_pdf_fixture(docx_path, pdf_path, full_text)
        self.assertTrue(fix["ok"], f"Word COM PDF 导出不可用，原始错误：{fix}")
        self.assertTrue(fix["app_path"], "应取得真实 COM Application.Path")
        with open(pdf_path, "rb") as f:
            self.assertEqual(f.read(5), b"%PDF-")

        info = self.run_tool("pdf_info", {"path": pdf_path})
        self.assertTrue(info["ok"] and info["verified"], info)
        self.assertEqual(info["data"]["header_ok"], True)
        self.assertGreaterEqual(info["data"]["page_count_estimate"], 1)

        ex = self.run_tool("pdf_extract", {"path": pdf_path})
        self.assertTrue(ex["ok"] and ex["verified"], ex)
        d = ex["data"]
        compact = re.sub(r"\s+", "", d["text"])
        self.assertIn(sentinel, compact, f"PDF 提取文本未包含哨兵：method={d['method']} 文本={d['text'][:200]!r}")
        self.assertGreaterEqual(d["page_count"], 1)
        self.assertIn(d["method"], ("word_com", "wps_com", "pdf_raw_fallback"))
        self.assertEqual(d["text_reflowed"], d["method"] in ("word_com", "wps_com"))
        self.assertTrue(self.tc.get_slot("last_text"))
        print(f"\n[PDF-EVIDENCE] method={d['method']} text_reflowed={d['text_reflowed']} "
              f"page_count={d['page_count']} char_count={d['char_count']} "
              f"app_path_wps={'kingsoft' in fix['app_path'].lower()} "
              f"wps_before={sorted(pids_before['wps'])}", flush=True)

        # Process safety: no leftover WINWORD spawned by us; user main desktop wps processes still alive;
        # no lingering process referencing our temporary PDF path (e.g. external WPS PDF viewer).
        pids_after = tools_pdf.snapshot_office_pids()
        self.assertTrue(pids_after["WINWORD"] <= pids_before["WINWORD"],
                        f"新增了未退出的 WINWORD 进程：{pids_after['WINWORD'] - pids_before['WINWORD']}")
        new_wps = pids_after["wps"] - pids_before["wps"]
        cmd_map = _wps_cmdline_map(new_wps)
        leftover_viewers = [pid for pid, cl in cmd_map.items() if self.dir in cl or pdf_path in cl]
        self.assertEqual(leftover_viewers, [], f"存在引用测试 PDF 的残留进程：{leftover_viewers}")
        # Non-kill invariant (strictly stronger than non-empty intersection, and valid when user had 0 WPS):
        # EVERY pre-existing wps PID present before the test must still be present afterwards.
        self.assertTrue(pids_before["wps"] <= pids_after["wps"],
                        f"原有 wps 进程有丢失（测试前 {sorted(pids_before['wps'])}，测试后 {sorted(pids_after['wps'])}，缺失 {sorted(pids_before['wps'] - pids_after['wps'])}）")

        # pdf_extract must not leave our fixture wps PIDs spawned (if any) holding our temp file.
        for pid in fix.get("pids_added", []):
            if pid in new_wps:
                cl = _wps_cmdline_map({pid}).get(pid, "")
                self.assertNotIn(self.dir, cl)


if __name__ == "__main__":
    unittest.main()
