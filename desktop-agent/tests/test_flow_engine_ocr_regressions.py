"""Regression tests for flow engine resume, subflow record keys and non-critical defaults.

Offline only: real FlowStore in TemporaryDirectory, real files_write tool for local temp files,
one explicit read-only stub ToolSpec for failure-injection mechanism testing.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import flow_protocol  # noqa: E402
from flow_engine import FlowEngine, RunController  # noqa: E402
from flow_store import FlowStore  # noqa: E402
from agent_tools import build_tool_registry  # noqa: E402
from tool_registry import ToolSpec  # noqa: E402


def _step(nid, tool, args, **extra):
    d = {"id": nid, "type": "step", "tool": tool, "name": nid, "args": args}
    d.update(extra)
    return d


def _wstep(nid, path, text, **extra):
    return _step(nid, "files_write", {"path": path, "text": text}, **extra)


class FlowEngineOCRRegressions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = build_tool_registry()
        cls.probe_spec = ToolSpec(
            name="zz_ocr_read_probe",
            description="机制测试桩：只读工具失败注入（非真实模型能力）",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            output_schema={"type": "object"},
            when_to_use=("机制测试",),
            risk_level="read",
            risk_categories=(),
            timeout_sec=5.0,
            verify=lambda a, env, c: {"verified": bool(env.get("verified")), "detail": "probe", "checks": []},
            recordable=False, replayable=False, parameterizable=False,
            fn=lambda a, c: {"ok": False, "verified": False, "error_code": "E_PROBE_MISS",
                             "error": "synthetic read miss", "side_effect_committed": False},
        )
        cls.reg.register(cls.probe_spec, replace=True)

    @classmethod
    def tearDownModule(cls):
        try:
            cls.reg.shutdown()
        except Exception:
            pass

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ds_ocr_flow_")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.store = FlowStore(root_dir=self.base / "flows")

    def _finalize(self, doc):
        report = flow_protocol.validate_flow(doc, registry=self.reg)
        self.assertTrue(report["ok"], f"validate_flow failed: {report.get('errors')}")
        self.assertTrue(report["runnable"], f"not runnable: {report.get('blocking_issues')}")
        doc["blocking_issues"] = report["blocking_issues"]
        doc["runnable"] = report["runnable"]
        return flow_protocol.finalize_revision(doc)

    def _save(self, doc):
        saved = self.store.save_new(self._finalize(doc), registry=self.reg)
        self.assertTrue(saved.get("ok"), saved)
        return saved

    def _run_bg(self, ctrl, fid, **kw):
        box = {}
        def target():
            eng = FlowEngine(self.reg, store=self.store, confirm=lambda p: True)
            try:
                box["res"] = eng.run(fid, controller=ctrl, confirm_cb=lambda p: True, **kw)
            except Exception as exc:
                box["exc"] = exc
        t = threading.Thread(target=target, daemon=True)
        t.start()
        return t, box

    def _wait_waiting(self, ctrl, node_id, timeout=5.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            snap = ctrl.snapshot()
            if snap.get("status") == "waiting_debug" and snap.get("waiting_node_id") == node_id:
                return snap
            time.sleep(0.02)
        self.fail(f"controller did not reach waiting_debug at {node_id}: {ctrl.snapshot()}")

    def test_resume_from_breakpoint_waiting_debug_releases_flow(self):
        pa = self.base / "bp_a.txt"
        pb = self.base / "bp_b.txt"
        doc = flow_protocol.new_flow_doc("断点恢复回归")
        doc["steps"] = [_wstep("s1", str(pa), "A"), _wstep("s2", str(pb), "B")]
        fid = self._save(doc)["flow_id"]
        ctrl = RunController(step_mode=False, breakpoints=["s2"])
        t, box = self._run_bg(ctrl, fid, debug=True, record_history=False)
        self.addCleanup(ctrl.stop)
        self._wait_waiting(ctrl, "s2")
        self.assertTrue(pa.is_file() and not pb.exists())

        r = ctrl.resume()
        self.assertTrue(r.get("ok"), r)
        t.join(3.0)
        self.assertFalse(t.is_alive(), f"resume() from waiting_debug left flow blocked: {ctrl.snapshot()}")
        if "exc" in box:
            self.fail(f"flow raised: {box['exc']!r}")
        self.assertTrue(box["res"].get("ok"), box.get("res"))
        self.assertTrue(pb.is_file())

    def test_resume_from_step_mode_waiting_debug_releases_flow(self):
        pa = self.base / "sm_a.txt"
        pb = self.base / "sm_b.txt"
        doc = flow_protocol.new_flow_doc("单步恢复回归")
        doc["steps"] = [_wstep("s1", str(pa), "A"), _wstep("s2", str(pb), "B")]
        fid = self._save(doc)["flow_id"]
        ctrl = RunController(step_mode=True)
        t, box = self._run_bg(ctrl, fid, step_mode=True, debug=True, record_history=False)
        self.addCleanup(ctrl.stop)
        self._wait_waiting(ctrl, "s1")

        self.assertTrue(ctrl.resume().get("ok"))
        t.join(3.0)
        self.assertFalse(t.is_alive(), f"resume() from step-mode waiting_debug stayed blocked: {ctrl.snapshot()}")
        self.assertNotIn("exc", box)
        self.assertTrue(box["res"].get("ok"), box.get("res"))
        self.assertTrue(pa.is_file() and pb.is_file())

    def test_subflow_outputs_cannot_overwrite_reserved_step_status_keys(self):
        sub_target = self.base / "sub_out.txt"
        sub = flow_protocol.new_flow_doc("子流程保留字输出")
        sub["steps"] = [
            _wstep("w", str(sub_target), "ok-body"),
            {"id": "v_f", "type": "set_var", "var": "f_flag", "value": False},
            {"id": "v_s", "type": "set_var", "var": "f_str", "value": "spoofed_string"},
            {"id": "v_e", "type": "set_var", "var": "f_extra", "value": "kept_extra"},
        ]
        sub["outputs"] = [
            {"name": "ok", "from": "${vars.f_flag}"},
            {"name": "verified", "from": "${vars.f_flag}"},
            {"name": "run_id", "from": "${vars.f_str}"},
            {"name": "data", "from": "${vars.f_str}"},
            {"name": "extra_val", "from": "${vars.f_extra}"},
        ]
        sub_fid = self._save(sub)["flow_id"]

        parent = flow_protocol.new_flow_doc("父流程检查子步骤记录")
        parent["steps"] = [{
            "id": "sub1", "type": "subflow", "name": "子流程", "flow_id": sub_fid, "params": {},
        }]
        parent["outputs"] = [
            {"name": "sub_ok", "from": "${steps.sub1.ok}"},
            {"name": "sub_verified", "from": "${steps.sub1.verified}"},
            {"name": "sub_run_id", "from": "${steps.sub1.run_id}"},
            {"name": "sub_data_is_dict", "from": "${steps.sub1.data}"},
            {"name": "sub_extra", "from": "${steps.sub1.extra_val}"},
        ]
        parent_fid = self._save(parent)["flow_id"]
        eng = FlowEngine(self.reg, store=self.store, confirm=lambda p: True)
        res = eng.run(parent_fid, confirm_cb=lambda p: True)
        self.assertTrue(res.get("ok"), res)
        outs = res.get("outputs") or {}
        self.assertIs(outs.get("sub_ok"), True)
        self.assertIs(outs.get("sub_verified"), True)
        self.assertNotEqual(outs.get("sub_run_id"), "spoofed_string")
        self.assertTrue(str(outs.get("sub_run_id") or "").startswith("run_"), outs.get("sub_run_id"))
        self.assertIsInstance(outs.get("sub_data_is_dict"), dict)
        self.assertEqual(outs.get("sub_extra"), "kept_extra")

    def test_default_noncritical_read_step_honours_on_error_continue(self):
        marker = self.base / "after_read.txt"
        doc = flow_protocol.new_flow_doc("只读非关键步骤失败后继续")
        doc["steps"] = [
            _step("r1", "zz_ocr_read_probe", {}, on_error={"action": "continue"}),
            _wstep("w2", str(marker), "reached-after-noncritical"),
        ]
        fid = self._save(doc)["flow_id"]
        eng = FlowEngine(self.reg, store=self.store, confirm=lambda p: True)
        res = eng.run(fid, confirm_cb=lambda p: True)
        self.assertTrue(marker.is_file(), f"flow aborted instead of continuing non-critical read failure: {res}")
        self.assertEqual(marker.read_text(encoding="utf-8"), "reached-after-noncritical")
        self.assertNotEqual(res.get("error_code"), "E_PROBE_MISS", res)


if __name__ == "__main__":
    unittest.main()
