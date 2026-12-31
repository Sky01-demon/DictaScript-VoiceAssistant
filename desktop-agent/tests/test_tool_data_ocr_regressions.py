"""Offline regressions for ToolRegistry timeout/resource guards and tools_data precision/columns."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop-agent"))

import hashlib  # noqa: E402
import agent_tools  # noqa: E402
import tools_data  # noqa: E402
from tool_registry import ToolContext, ToolRegistry, ToolSpec  # noqa: E402


def _spec(name, fn, *, risk="medium", timeout=5.0, params=None, verify=None, idempotent=False):
    return ToolSpec(
        name=name, description="机制测试工具（离线桩）",
        parameters=params or {"type": "object", "properties": {}, "additionalProperties": False},
        output_schema={"type": "object"},
        when_to_use=("机制测试",), risk_level=risk, risk_categories=(), timeout_sec=timeout,
        verify=verify or (lambda a, env, c: {"verified": True, "detail": "ok", "checks": []}),
        recordable=False, replayable=False, parameterizable=False,
        fn=fn, idempotent=idempotent,
    )


class ToolRegistryOCRTests(unittest.TestCase):
    def setUp(self):
        self.reg = ToolRegistry()
        self.addCleanup(self.reg.shutdown)

    def test_timeout_queued_future_never_executes_after_timeout_reported(self):
        old_ex = self.reg._executor
        old_ex.shutdown(wait=False)
        single = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ds-ocr-single")
        self.reg._executor = single
        self.addCleanup(single.shutdown, wait=False)

        release = threading.Event()
        self.addCleanup(release.set)
        calls = {"second": 0}

        def fn(args, ctx):
            if args["tag"] == "second":
                calls["second"] += 1
            return {"ok": True, "data": {"tag": args["tag"]}}

        self.reg.register(_spec("zz_ocr_timeout_write", fn, risk="medium", timeout=0.2,
                                params={"type": "object", "properties": {"tag": {"type": "string"}}, "required": ["tag"]}))
        # Occupy the only pool worker with an unrelated blocking job.
        occupier = single.submit(lambda: release.wait(5.0))
        self.addCleanup(occupier.cancel)

        r = self.reg.execute("zz_ocr_timeout_write", {"tag": "second"}, ToolContext())
        self.assertFalse(r["ok"])
        self.assertEqual(r.get("error_code"), "E_TIMEOUT", r)
        self.assertIs(r.get("side_effect_committed"), False, r)
        self.assertTrue(all(v == 0 for v in self.reg._resource_inflight.values()),
                        self.reg._resource_inflight)

        release.set()
        occupier.result(timeout=2.0)
        # Drain every task queued before this barrier in the single-worker pool.
        single.submit(lambda: None).result(timeout=2.0)
        self.assertEqual(calls["second"], 0, "handler ran AFTER execute() already returned E_TIMEOUT")
        retry = self.reg.execute("zz_ocr_timeout_write", {"tag": "second"}, ToolContext())
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(calls["second"], 1)
        self.assertTrue(all(v == 0 for v in self.reg._resource_inflight.values()),
                        self.reg._resource_inflight)

    def test_timeout_running_handler_holds_resource_until_handler_finishes(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = {"n": 0}

        def fn(args, ctx):
            calls["n"] += 1
            started.set()
            release.wait(3.0)
            return {"ok": True, "data": {"wrote": calls["n"]}}

        self.reg.register(_spec("zz_ocr_running_write", fn, risk="medium", timeout=0.2,
                                params={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}))
        box = {}
        t = threading.Thread(target=lambda: box.setdefault(
            "r", self.reg.execute("zz_ocr_running_write", {"path": "same-target"}, ToolContext())))
        t.start()
        self.assertTrue(started.wait(2.0))
        t.join(3.0)
        self.assertFalse(t.is_alive())
        r = box["r"]
        self.assertFalse(r["ok"])
        self.assertEqual(r.get("error_code"), "E_TIMEOUT", r)
        self.assertIs(r.get("side_effect_committed"), True, r)
        # The handler is still running, so the same target must remain busy.
        busy = self.reg.execute("zz_ocr_running_write", {"path": "same-target"}, ToolContext())
        self.assertEqual(busy.get("error_code"), "E_RESOURCE_BUSY", busy)
        release.set()
        deadline = time.time() + 3.0
        while time.time() < deadline and any(self.reg._resource_inflight.values()):
            time.sleep(0.02)
        self.assertTrue(all(v == 0 for v in self.reg._resource_inflight.values()),
                        self.reg._resource_inflight)
        retry = self.reg.execute("zz_ocr_running_write", {"path": "same-target"}, ToolContext())
        self.assertTrue(retry["ok"], retry)
        self.assertEqual(calls["n"], 2)

    def test_resource_busy_before_handler_is_not_side_effect_committed(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        calls = {"n": 0}

        def fn(args, ctx):
            calls["n"] += 1
            started.set()
            release.wait(3.0)
            return {"ok": True, "data": {"wrote": calls["n"]}}

        self.reg.register(_spec("zz_ocr_res_write", fn, risk="medium",
                                params={"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}))
        box = {}
        t = threading.Thread(target=lambda: box.setdefault("r", self.reg.execute("zz_ocr_res_write", {"path": "same-target"}, ToolContext())))
        t.start()
        self.assertTrue(started.wait(2.0))
        try:
            r2 = self.reg.execute("zz_ocr_res_write", {"path": "same-target"}, ToolContext())
            self.assertFalse(r2["ok"])
            self.assertEqual(r2.get("error_code"), "E_RESOURCE_BUSY", r2)
            self.assertIs(r2.get("side_effect_committed"), False, r2)
            self.assertEqual(calls["n"], 1, "second handler must never have started")
        finally:
            release.set()
            t.join(3.0)
        self.assertTrue(box["r"]["ok"], box.get("r"))
        self.assertTrue(all(v == 0 for v in self.reg._resource_inflight.values()))


class ToolsDataOCRTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ds_ocr_data_")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name).resolve()
        self.reg = ToolRegistry()
        for s in tools_data.get_tool_specs():
            self.reg.register(s)
        self.addCleanup(self.reg.shutdown)
        self.ctx = ToolContext(cfg={}, data_dir=str(self.dir))

    def test_large_integer_ids_above_2pow53_filter_exact(self):
        big1 = 9007199254740992
        big2 = 9007199254740993
        csv_p = self.dir / "big_ids.csv"
        csv_p.write_text(f"id,name\n{big1},first\n{big2},second\n", encoding="utf-8")
        loaded = self.reg.execute("data_from_csv", {"path": str(csv_p)}, self.ctx)
        self.assertTrue(loaded["ok"] and loaded["verified"], loaded)
        table = loaded["data"]

        eq1 = self.reg.execute("data_filter", {
            "input": table, "conditions": [{"column": "id", "op": "eq", "value": big1}],
        }, self.ctx)
        self.assertTrue(eq1["ok"], eq1)
        self.assertEqual(eq1["data"]["row_count"], 1, eq1["data"]["rows"])
        self.assertEqual(eq1["data"]["rows"][0][1], "first")
        self.assertIs(eq1["verified"], True)

        gt = self.reg.execute("data_filter", {
            "input": table, "conditions": [{"column": "id", "op": "gt", "value": big1}],
        }, self.ctx)
        self.assertTrue(gt["ok"], gt)
        self.assertEqual(gt["data"]["row_count"], 1, gt["data"]["rows"])
        self.assertEqual(gt["data"]["rows"][0][1], "second")
        self.assertIs(gt["verified"], True)

    def test_huge_integer_filter_does_not_overflow(self):
        huge = 10 ** 399 + 7
        csv_p = self.dir / "huge_ids.csv"
        csv_p.write_text(f"id,name\n{huge},huge_row\n5,small_row\n", encoding="utf-8")
        loaded = self.reg.execute("data_from_csv", {"path": str(csv_p)}, self.ctx)
        self.assertTrue(loaded["ok"] and loaded["verified"], loaded)
        table = loaded["data"]
        gt = self.reg.execute("data_filter", {
            "input": table, "conditions": [{"column": "id", "op": "gt", "value": 100}],
        }, self.ctx)
        self.assertTrue(gt["ok"], gt)
        self.assertEqual(gt["data"]["row_count"], 1, gt["data"]["rows"])
        self.assertEqual(gt["data"]["rows"][0][1], "huge_row")
        eq = self.reg.execute("data_filter", {
            "input": table, "conditions": [{"column": "id", "op": "eq", "value": huge}],
        }, self.ctx)
        self.assertTrue(eq["ok"], eq)
        self.assertEqual(eq["data"]["row_count"], 1, eq["data"]["rows"])
        self.assertEqual(eq["data"]["rows"][0][1], "huge_row")

    def test_to_csv_unknown_selected_column_fails_and_preserves_existing_file(self):
        out_p = self.dir / "export.csv"
        out_p.write_bytes(b"ORIGINAL_SENTINEL_BYTES")
        args = {
            "path": str(out_p),
            "input": {"columns": ["id", "name"], "rows": [["1", "alpha"]]},
            "columns": ["name", "typo_col"],
        }
        r = self.reg.execute("data_to_csv", args, self.ctx)
        self.assertFalse(r["ok"], r)
        self.assertEqual(r.get("error_code"), "E_COLUMN_NOT_FOUND", r)
        self.assertFalse(r.get("verified"), r)
        self.assertEqual(out_p.read_bytes(), b"ORIGINAL_SENTINEL_BYTES")

        # Direct verifier must also reject unknown selected columns rather than silently narrowing indices.
        # Craft the on-disk file so it matches the silently narrowed 'name'-only output and passes hash checks.
        import csv, io
        buf = io.StringIO(newline="")
        w = csv.writer(buf, lineterminator="\r\n")
        w.writerow(["name"])
        w.writerow(["alpha"])
        raw = buf.getvalue().encode("utf-8-sig")
        out_p.write_bytes(raw)
        fake_env = {"data": {"path": str(out_p), "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw),
                             "row_count": 1, "column_count": 1}}
        rep = tools_data._verify_to_csv(args, fake_env, self.ctx)
        self.assertIs(rep["verified"], False, rep)

    def test_to_csv_valid_subset_still_succeeds_and_verifies(self):
        out_p = self.dir / "valid_export.csv"
        r = self.reg.execute("data_to_csv", {
            "path": str(out_p),
            "input": {"columns": ["id", "name"], "rows": [["1", "alpha"], ["2", "beta"]]},
            "columns": ["name"],
        }, self.ctx)
        self.assertTrue(r["ok"] and r["verified"], r)
        text = out_p.read_text(encoding="utf-8-sig")
        self.assertEqual(text.splitlines(), ["name", "alpha", "beta"])


class OcrVerifierOCRTests(unittest.TestCase):
    def test_ocr_find_verify_rejects_nonmatching_nonempty_words(self):
        args = {"query": "确定"}
        env = {"data": {"found": True, "matches": [{"text": "确定", "rect": [0, 0, 60, 20]}]}}
        ctx = ToolContext()
        with patch.object(agent_tools.ImageGrab, "grab", return_value=object()), \
             patch.object(agent_tools.local_ocr, "ocr_words", return_value=[{"text": "取消"}, {"text": "关闭"}]):
            bad = agent_tools._ocr_find_verify(args, env, ctx)
        self.assertFalse(bad["verified"], f"nonmatching words must not verify OCR find: {bad}")

        with patch.object(agent_tools.ImageGrab, "grab", return_value=object()), \
             patch.object(agent_tools.local_ocr, "ocr_words", return_value=[{"text": "确 定"}]):
            good = agent_tools._ocr_find_verify(args, env, ctx)
        self.assertTrue(good["verified"], good)

    def test_ocr_read_verify_rejects_unrelated_first_line_words(self):
        env = {"data": {"line_count": 1, "lines": [{"text": "你好世界", "rect": [0, 0, 100, 20]}]}}
        ctx = ToolContext()
        with patch.object(agent_tools.ImageGrab, "grab", return_value=object()), \
             patch.object(agent_tools.local_ocr, "ocr_words", return_value=[{"text": "完全不同"}]):
            bad = agent_tools._ocr_read_verify({}, env, ctx)
        self.assertFalse(bad["verified"], f"unrelated words must not pass OCR line spot check: {bad}")

        with patch.object(agent_tools.ImageGrab, "grab", return_value=object()), \
             patch.object(agent_tools.local_ocr, "ocr_words", return_value=[{"text": "你好世界"}]):
            good = agent_tools._ocr_read_verify({}, env, ctx)
        self.assertTrue(good["verified"], good)


if __name__ == "__main__":
    unittest.main()
