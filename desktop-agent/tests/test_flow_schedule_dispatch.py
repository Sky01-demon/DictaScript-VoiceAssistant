"""Scheduler dispatch revalidation, busy-skip and queue ordering regressions.

Run from the repository root:
    python -I -B -X utf8 desktop-agent/tests/test_flow_schedule_dispatch.py
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
AGENT_DIR = HERE.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import flow_protocol  # noqa: E402
import flow_runtime  # noqa: E402
import flow_store  # noqa: E402
from flow_store import FlowStore  # noqa: E402


def make_flow(title: str) -> dict:
    doc = flow_protocol.new_flow_doc(title)
    doc["inputs_schema"] = {
        "type": "object",
        "properties": {"count": {"type": "integer"}},
        "required": [],
        "additionalProperties": False,
    }
    doc["steps"] = [{
        "id": "n1",
        "type": "step",
        "name": "合成步骤",
        "tool": "files_write",
        "args": {"path": "synthetic.txt", "text": title},
        "side_effect": True,
        "replayable": True,
        "recordable": True,
        "enabled": True,
    }]
    flow_protocol.finalize_revision(doc)
    return doc


class FakeRegistry:
    def get(self, _name):
        return None


class RecorderManager:
    def __init__(self, store):
        self.store = store
        self._closed = False
        self.calls = []
        self.lock_checks = []

    def is_running(self):
        return False

    def run_flow(self, flow_id, *, params=None, trigger="manual", **_kw):
        self.calls.append((flow_id, dict(params or {}), trigger))
        # Prove the scheduler is not holding the store lock while the flow executes.
        acquired = []
        def probe():
            got = self.store.lock.acquire(blocking=False)
            if got:
                self.store.lock.release()
            acquired.append(got)
        t = threading.Thread(target=probe, daemon=True)
        t.start()
        t.join(1.0)
        self.lock_checks.append(bool(acquired and acquired[0]))
        return {"ok": True, "verified": True, "error_code": ""}


class ScheduleDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ds-schedule-dispatch-")
        self.root = Path(self._tmp.name) / "flows"
        self.store = FlowStore(root_dir=self.root)
        self.fid_a = self.store.save_new(make_flow("流程A"))["flow_id"]
        self.fid_b = self.store.save_new(make_flow("流程B"))["flow_id"]
        self.t0 = time.time()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _schedule(self, fid: str, ts: float, **kwargs) -> dict:
        with mock.patch.object(time, "time", return_value=ts):
            res = self.store.set_schedule(fid, **kwargs)
        self.assertTrue(res["ok"], res)
        return res["schedule"]

    def _tick(self, sched, now: float) -> None:
        with mock.patch.object(time, "time", return_value=now), \
                mock.patch.object(sched._stop_event, "wait", side_effect=lambda _x: sched._stop_event.set()):
            sched._loop()
        sched._stop_event.clear()

    def _drain(self, sched, now: float) -> None:
        sched._q.put_nowait(None)
        with mock.patch.object(time, "time", return_value=now):
            sched._work_loop()

    def _schedule_by_id(self, sid: str, store: FlowStore | None = None) -> dict | None:
        store = store or self.store
        return next((s for s in store.list_schedules()["schedules"] if s["schedule_id"] == sid), None)

    def test_flow_running_when_b_due_records_busy_skip_and_never_runs_b_later(self) -> None:
        t0 = self.t0
        a = self._schedule(self.fid_a, t0, kind="interval", interval_min=5)
        b = self._schedule(self.fid_b, t0, kind="interval", interval_min=6)
        due_a = a["next_run_at"]  # t0 + 300
        due_b = b["next_run_at"]  # t0 + 360
        self.assertGreater(due_b, due_a)
        manager = flow_runtime.FlowManager(store=self.store, registry=FakeRegistry(), data_dir=str(self.root.parent))
        entered = threading.Event()
        release = threading.Event()
        engine_calls = []
        engine_lock = threading.Lock()

        def fake_engine_run(flow_doc, **_kw):
            fid = flow_doc["flow_id"] if isinstance(flow_doc, dict) else str(flow_doc)
            with engine_lock:
                engine_calls.append(fid)
            if fid == self.fid_a:
                entered.set()
                self.assertTrue(release.wait(5.0))
            return {"ok": True, "verified": True, "error_code": "", "run_id": "fake"}

        manager.engine.run = fake_engine_run
        sched = flow_runtime.FlowScheduler(manager)
        self._tick(sched, due_a)
        worker = threading.Thread(target=sched._work_loop, daemon=True)
        worker.start()
        try:
            self.assertTrue(entered.wait(3.0), "A did not start")
            self.assertTrue(manager.is_running(), "A must be registered as the active flow")
            # B becomes due while A is still running. It must be recorded as E_FLOW_BUSY and not run later.
            self._tick(sched, due_b)
            self.assertEqual(sched._q.qsize(), 0, "A busy occurrence must not be queued")
            sched._q.put_nowait(None)
        finally:
            release.set()
            worker.join(4.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(engine_calls, [self.fid_a], "B must never run after A finishes")
        runs_b = self.store.list_runs(self.fid_b, limit=20)["runs"]
        busy = [r for r in runs_b if r.get("trigger") == "schedule" and r.get("error_code") == "E_FLOW_BUSY"]
        self.assertEqual(len(busy), 1, runs_b)
        self.assertFalse(busy[0]["ok"])
        self.assertFalse(busy[0]["verified"])
        b_after = self._schedule_by_id(b["schedule_id"])
        self.assertIsNotNone(b_after)
        self.assertGreater(b_after["next_run_at"], due_b)
        self.assertIsNotNone(b_after["last_run_at"])
        self.assertIs(b_after["last_result_ok"], False)
        a_after = self._schedule_by_id(a["schedule_id"])
        self.assertGreater(a_after["next_run_at"], due_a)
        self.assertIs(a_after["last_result_ok"], True)
        self.assertFalse(sched._q.qsize())

    def test_queued_snapshot_is_revalidated_before_dispatch(self) -> None:
        due = self.t0 + 300.0
        cases = ("unchanged", "disabled", "disable_reenable", "changed_params", "deleted")
        for mode in cases:
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory(prefix="ds-queue-revalidate-") as td:
                    store = FlowStore(root_dir=Path(td) / "flows")
                    fid = store.save_new(make_flow("排队校验"))["flow_id"]
                    with mock.patch.object(time, "time", return_value=self.t0):
                        rec = store.set_schedule(fid, kind="interval", interval_min=5, params={"count": 3})["schedule"]
                    sid = rec["schedule_id"]
                    due = rec["next_run_at"]
                    mgr = RecorderManager(store)
                    sched = flow_runtime.FlowScheduler(mgr)
                    self._tick(sched, due)
                    if mode == "disabled":
                        with mock.patch.object(time, "time", return_value=due):
                            self.assertTrue(store.set_schedule_enabled(sid, False)["ok"])
                    elif mode == "disable_reenable":
                        with mock.patch.object(time, "time", return_value=due):
                            self.assertTrue(store.set_schedule_enabled(sid, False)["ok"])
                            self.assertTrue(store.set_schedule_enabled(sid, True)["ok"])
                    elif mode == "changed_params":
                        with mock.patch.object(time, "time", return_value=due):
                            self.assertTrue(store.set_schedule(
                                fid, kind="interval", interval_min=7, params={"count": 9},
                                enabled=True, schedule_id=sid,
                            )["ok"])
                    elif mode == "deleted":
                        self.assertTrue(store.delete_schedule(sid)["deleted"])

                    snapshot = None if mode == "deleted" else next(
                        (s for s in store.list_schedules()["schedules"] if s["schedule_id"] == sid), None
                    )
                    rev_before = _state_rev(snapshot) if snapshot else None
                    self._drain(sched, due)
                    if mode == "unchanged":
                        self.assertEqual([c[0] for c in mgr.calls], [fid], mgr.calls)
                        self.assertEqual(mgr.calls[0][1], {"count": 3})
                        self.assertEqual(mgr.lock_checks, [True], "store lock was held during flow execution")
                        after = self._schedule_by_id(sid, store)
                        self.assertGreater(after["next_run_at"], due)
                        self.assertIs(after["last_result_ok"], True)
                        self.assertEqual(after["last_run_at"], due)
                    else:
                        self.assertEqual(mgr.calls, [], f"{mode}: invalid snapshot must not run")
                        if mode == "deleted":
                            self.assertIsNone(self._schedule_by_id(sid, store))
                        else:
                            after = self._schedule_by_id(sid, store)
                            self.assertIsNotNone(after)
                            self.assertEqual(_state_rev(after), rev_before, f"{mode}: invalid snapshot rewrote schedule")
                            if mode == "disabled":
                                self.assertIs(after["enabled"], False)
                                self.assertIsNone(after["next_run_at"])
                                self.assertIsNone(after["last_result_ok"])
                            elif mode == "disable_reenable":
                                self.assertIs(after["enabled"], True)
                                self.assertIsNotNone(after["next_run_at"])
                                self.assertIsNone(after["last_result_ok"])
                                self.assertEqual(after["interval_min"], 5)
                            elif mode == "changed_params":
                                self.assertEqual(after["params"], {"count": 9})
                                self.assertEqual(after["interval_min"], 7)
                                self.assertIsNone(after["last_result_ok"])
                    # No duplicate dispatch after the snapshot was consumed.
                    self._tick(sched, due + 1)
                    self._drain(sched, due + 1)
                    if mode == "unchanged":
                        self.assertEqual(len(mgr.calls), 1)
                    else:
                        self.assertEqual(mgr.calls, [])

    def test_two_idle_schedules_with_the_same_deadline_run_serially(self) -> None:
        self._schedule(self.fid_a, self.t0, kind="interval", interval_min=5)
        self._schedule(self.fid_b, self.t0, kind="interval", interval_min=5)
        manager = RecorderManager(self.store)
        sched = flow_runtime.FlowScheduler(manager)
        self._tick(sched, self.t0 + 300)
        self._drain(sched, self.t0 + 300)
        self.assertEqual([call[0] for call in manager.calls], [self.fid_a, self.fid_b])

    def test_disable_during_flow_load_does_not_reach_engine(self) -> None:
        rec = self._schedule(self.fid_a, self.t0, kind="interval", interval_min=5)
        manager = flow_runtime.FlowManager(store=self.store, registry=FakeRegistry(), data_dir=str(self.root.parent))
        sched = flow_runtime.FlowScheduler(manager)
        self._tick(sched, rec["next_run_at"])
        original = self.store.get

        def disable_during_load(*args, **kwargs):
            doc = original(*args, **kwargs)
            self.store.set_schedule_enabled(rec["schedule_id"], False)
            return doc

        with mock.patch.object(self.store, "get", side_effect=disable_during_load) as load, \
                mock.patch.object(manager.engine, "run") as engine:
            self._drain(sched, rec["next_run_at"])
        load.assert_called_once()
        engine.assert_not_called()
        self.assertFalse(manager.is_running())
        self.assertFalse(self._schedule_by_id(rec["schedule_id"])["enabled"])

    def test_claim_write_failure_does_not_dispatch_or_lose_the_occurrence(self) -> None:
        rec = self._schedule(self.fid_a, self.t0, kind="interval", interval_min=5)
        manager = RecorderManager(self.store)
        sched = flow_runtime.FlowScheduler(manager)
        due = rec["next_run_at"]
        with mock.patch.object(self.store, "_save_schedules_unlocked", side_effect=flow_store.FlowStoreError("write")):
            self._tick(sched, due)
        self.assertTrue(sched._q.empty())
        self.assertEqual(self._schedule_by_id(rec["schedule_id"]), rec)
        self._tick(sched, due + 1)
        self._drain(sched, due + 1)
        self.assertEqual(manager.calls, [(self.fid_a, {}, "schedule")])

    def test_change_during_execution_is_not_overwritten_by_finalize(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ds-queue-midrun-") as td:
            store = FlowStore(root_dir=Path(td) / "flows")
            fid = store.save_new(make_flow("运行中修改"))["flow_id"]
            with mock.patch.object(time, "time", return_value=self.t0):
                rec = store.set_schedule(fid, kind="interval", interval_min=5)["schedule"]
            sid = rec["schedule_id"]
            due = rec["next_run_at"]

            class MutatingManager(RecorderManager):
                def run_flow(self, flow_id, *, params=None, trigger="manual", **_kw):
                    self.calls.append((flow_id, dict(params or {}), trigger))
                    with mock.patch.object(time, "time", return_value=due + 1):
                        assert self.store.set_schedule_enabled(sid, False)["ok"]
                    return {"ok": True, "verified": True}

            mgr = MutatingManager(store)
            sched = flow_runtime.FlowScheduler(mgr)
            self._tick(sched, due)
            self._drain(sched, due)
            self.assertEqual(len(mgr.calls), 1)
            after = self._schedule_by_id(sid, store)
            self.assertIs(after["enabled"], False)
            self.assertIsNone(after["next_run_at"])
            self.assertIsNone(after["last_result_ok"], "finalize must not write back a disabled schedule")

    def test_normal_due_run_fires_once_and_external_busy_skips(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ds-queue-normal-") as td:
            store = FlowStore(root_dir=Path(td) / "flows")
            fid = store.save_new(make_flow("正常派发"))["flow_id"]
            with mock.patch.object(time, "time", return_value=self.t0):
                rec = store.set_schedule(fid, kind="daily", time_of_day="09:00")["schedule"]
            sid = rec["schedule_id"]
            due = rec["next_run_at"]
            mgr = RecorderManager(store)
            sched = flow_runtime.FlowScheduler(mgr)
            self._tick(sched, due)
            self._tick(sched, due)  # same tick again must not duplicate the queued occurrence
            self.assertEqual(sched._q.qsize(), 1)
            self._drain(sched, due)
            self.assertEqual(len(mgr.calls), 1)
            self.assertEqual(mgr.calls[0][0], fid)
            self.assertEqual(mgr.lock_checks, [True])
            after = self._schedule_by_id(sid, store)
            self.assertGreater(after["next_run_at"], due)
            self.assertIs(after["last_result_ok"], True)
            self.assertEqual(after["last_run_at"], due)

            # A flow started manually after enqueue but before dispatch must also cause E_FLOW_BUSY skip.
            with mock.patch.object(time, "time", return_value=self.t0):
                rec2 = store.set_schedule(fid, kind="daily", time_of_day="09:00", schedule_id=None)["schedule"]
            sid2 = rec2["schedule_id"]
            due2 = rec2["next_run_at"]
            self._tick(sched, due2)
            # Make the next dispatch see an externally running flow.
            old_is_running = mgr.is_running
            mgr.is_running = lambda: True
            try:
                self._drain(sched, due2)
            finally:
                mgr.is_running = old_is_running
            self.assertEqual(len(mgr.calls), 1)
            after2 = self._schedule_by_id(sid2, store)
            self.assertGreater(after2["next_run_at"], due2)
            self.assertIs(after2["last_result_ok"], False)
            runs = store.list_runs(fid, limit=20)["runs"]
            self.assertTrue(any(r.get("error_code") == "E_FLOW_BUSY" and r.get("trigger") == "schedule" for r in runs), runs)


def _state_rev(rec: dict | None) -> int:
    if not isinstance(rec, dict):
        return 0
    try:
        return int(rec.get("state_rev") or 0)
    except (TypeError, ValueError):
        return 0


if __name__ == "__main__":
    unittest.main(verbosity=2)
