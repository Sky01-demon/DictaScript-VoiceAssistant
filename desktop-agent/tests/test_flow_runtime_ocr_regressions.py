"""Offline regressions for FlowManager sync run_flow activity registration and apply_healing args."""
from __future__ import annotations

import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop-agent"))

from flow_runtime import FlowManager  # noqa: E402


class _FakeStore:
    def __init__(self, flow):
        self.flow = flow
        self.saved_candidate = None

    def get(self, flow_id, version=None):
        return self.flow

    def get_run(self, *a, **k):
        return None

    def save_version(self, flow_id, candidate, **kw):
        self.saved_candidate = candidate
        return {"ok": True, "flow_id": flow_id, "version": 2, "flow": candidate}


def _bare_manager(flow, engine_run):
    fm = FlowManager.__new__(FlowManager)
    fm._lock = threading.RLock()
    fm._local_cancel = threading.Event()
    fm._active_ctrl = None
    fm._active_worker = None
    fm._active_run_id = ""
    fm._active_flow_id = ""
    fm._run_gen = 0
    fm._last_run_summary = {}
    fm._closed = False
    fm.cfg = {}
    fm.external_stop = lambda: False
    fm.confirm_cb = lambda p: True
    fm.store = _FakeStore(flow)
    fm.engine = type("_FakeEngine", (), {"run": staticmethod(engine_run)})()
    fm.registry = None
    return fm


class FlowRuntimeOCRTests(unittest.TestCase):
    def test_sync_run_flow_registers_active_run_and_blocks_reentrant_start(self):
        flow = {"flow_id": "f_sync", "version": 1, "inputs_schema": {}, "steps": []}
        seen = {}
        inner_workers = []

        def fake_engine_run(doc, **kw):
            seen["calls"] = seen.get("calls", 0) + 1
            if seen["calls"] == 1:
                seen["is_running_inside"] = fm.is_running()
                seen["debug_active_inside"] = fm.debug_state().get("active")
                seen["ctrl_passed"] = kw.get("controller") is not None
                seen["reentrant"] = fm.start_run_async("f_sync")
                w = fm._active_worker
                if w is not None and w is not threading.current_thread():
                    inner_workers.append(w)
            return {"ok": True, "verified": True, "run_id": kw.get("run_id") or "run_sync", "outputs": {}}

        fm = _bare_manager(flow, fake_engine_run)
        try:
            r = fm.run_flow("f_sync", trigger="schedule")
        finally:
            for w in inner_workers:
                w.join(timeout=2.0)

        self.assertTrue(r.get("ok"), r)
        self.assertTrue(seen.get("is_running_inside"), "is_running() must be True while sync run_flow is executing")
        self.assertTrue(seen.get("debug_active_inside"), "debug_state() must report active during sync run_flow")
        self.assertTrue(seen.get("ctrl_passed"), "sync run_flow must pass a RunController to engine.run")
        self.assertFalse((seen.get("reentrant") or {}).get("ok"), f"reentrant start_run_async during active sync run must be rejected: {seen.get('reentrant')}")
        self.assertEqual(seen.get("reentrant", {}).get("error_code"), "E_FLOW_BUSY")
        self.assertFalse(fm.is_running(), "is_running() must clear after sync run_flow finishes")
        self.assertIsNone(fm._active_ctrl)

    def test_apply_healing_normalizes_missing_step_args_for_patch_and_dom_selector(self):
        base_flow = {
            "flow_id": "fh", "version": 1, "title": "t",
            "steps": [
                {"id": "s_patch", "type": "step", "tool": "files_write", "name": "写"},
                {"id": "s_dom", "type": "step", "tool": "browser_click", "name": "点"},
            ],
        }
        loc_plain = {"kind": "uia", "strategies": [{"kind": "uia", "automation_id": "x"}]}
        r1_mgr = _bare_manager(base_flow, lambda d, **kw: {})
        out1 = r1_mgr.apply_healing("fh", {
            "node_id": "s_patch", "new_locator_patch": loc_plain, "args_patch": {"text": "patched_text"},
        })
        self.assertTrue(out1.get("ok"), out1)
        cand_steps = {s["id"]: s for s in r1_mgr.store.saved_candidate["steps"]}
        self.assertEqual((cand_steps["s_patch"].get("args") or {}).get("text"), "patched_text",
                         "args_patch must not be dropped when node originally omitted args")

        loc_dom = {"kind": "dom", "strategies": [{"kind": "dom", "selector": "#submit-btn"}]}
        r2_mgr = _bare_manager(base_flow, lambda d, **kw: {})
        out2 = r2_mgr.apply_healing("fh", {
            "node_id": "s_dom", "new_locator_patch": loc_dom, "args_patch": {"selector": "#submit-btn"},
        })
        self.assertTrue(out2.get("ok"), out2)
        cand2 = {s["id"]: s for s in r2_mgr.store.saved_candidate["steps"]}
        self.assertEqual(cand2["s_dom"]["args"]["selector"], "#submit-btn")


if __name__ == "__main__":
    unittest.main()
