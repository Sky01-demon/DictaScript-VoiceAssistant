"""First-start scheduler recovery and normal due-run regressions.

Run from the repository root:
    python -I -B -X utf8 desktop-agent/tests/test_flow_schedule_resume.py
"""
from __future__ import annotations

import datetime
import sys
import tempfile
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


def make_flow() -> dict:
    doc = flow_protocol.new_flow_doc("定时恢复回归")
    doc["steps"] = [{
        "id": "n1",
        "type": "step",
        "name": "合成等待步骤",
        "tool": "files_write",
        "args": {"path": "synthetic.txt", "text": "ok"},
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

    def is_running(self):
        return False

    def run_flow(self, flow_id, *, params=None, trigger="manual", **_kw):
        self.calls.append((flow_id, dict(params or {}), trigger))
        return {"ok": True, "verified": True, "error_code": ""}


class ScheduleResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ds-schedule-resume-")
        self.root = Path(self._tmp.name) / "flows"
        self.store = FlowStore(root_dir=self.root)
        self.fid = self.store.save_new(make_flow())["flow_id"]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _set_schedule_at(self, ts: float, **kwargs):
        with mock.patch.object(flow_store.time, "time", return_value=ts):
            rec = self.store.set_schedule(self.fid, **kwargs)
        self.assertTrue(rec["ok"], rec)
        return rec["schedule"]

    def _edit_schedule(self, schedule_id: str, **fields):
        with self.store.lock:
            items = self.store._load_schedules_unlocked()
            for item in items:
                if item.get("schedule_id") == schedule_id:
                    item.update(fields)
                    break
            self.store._save_schedules_unlocked(items)

    def _get_schedule(self, schedule_id: str) -> dict:
        return next(s for s in self.store.list_schedules()["schedules"] if s["schedule_id"] == schedule_id)

    def test_missed_daily_and_weekly_jump_future_without_faking_last_run(self) -> None:
        day = datetime.datetime(2027, 1, 4, 8, 0)  # Monday local time
        t0 = day.timestamp()
        daily = self._set_schedule_at(t0, kind="daily", time_of_day="09:00")
        daily_due = daily["next_run_at"]
        self._edit_schedule(daily["schedule_id"], last_run_at=123456.5, last_result_ok=False)

        reopened = FlowStore(root_dir=self.root)
        after_daily_now = (day + datetime.timedelta(days=2, hours=2)).timestamp()  # Jan 6 10:00
        res = reopened.resume_schedules_after_restart(after_daily_now)
        self.assertEqual(res, 1)
        got = next(s for s in reopened.list_schedules()["schedules"] if s["schedule_id"] == daily["schedule_id"])
        expected = (day + datetime.timedelta(days=3, hours=1)).timestamp()  # Jan 7 09:00
        self.assertAlmostEqual(got["next_run_at"], expected, places=3)
        self.assertGreater(got["next_run_at"], after_daily_now)
        self.assertEqual(got["last_run_at"], 123456.5)
        self.assertIs(got["last_result_ok"], False)
        self.assertEqual(reopened.due_schedules(after_daily_now), [])

        # Weekly: Monday 09:00 missed, reopened Wednesday -> next Monday 09:00.
        weekly = self._set_schedule_at(t0, kind="weekly", time_of_day="09:00", weekdays=[day.weekday()])
        weekly_due = weekly["next_run_at"]
        self.assertAlmostEqual(weekly_due, daily_due, places=3)
        reopened2 = FlowStore(root_dir=self.root)
        after_weekly_now = (day + datetime.timedelta(days=2, hours=2)).timestamp()
        res2 = reopened2.resume_schedules_after_restart(after_weekly_now)
        self.assertEqual(res2, 1)
        got_w = next(s for s in reopened2.list_schedules()["schedules"] if s["schedule_id"] == weekly["schedule_id"])
        expected_w = (day + datetime.timedelta(days=7, hours=1)).timestamp()
        self.assertAlmostEqual(got_w["next_run_at"], expected_w, places=3)
        self.assertEqual(reopened2.due_schedules(after_weekly_now), [])

    def test_missed_interval_preserves_phase_and_does_not_touch_last_run(self) -> None:
        day = datetime.datetime(2027, 1, 4, 8, 0)
        t0 = day.timestamp()
        rec = self._set_schedule_at(t0, kind="interval", interval_min=10)
        sid = rec["schedule_id"]
        due = rec["next_run_at"]
        self._edit_schedule(sid, last_run_at=999.0, last_result_ok=True)
        reopen_at = due + 25 * 60.0
        reopened = FlowStore(root_dir=self.root)
        res = reopened.resume_schedules_after_restart(reopen_at)
        self.assertEqual(res, 1)
        got = next(s for s in reopened.list_schedules()["schedules"] if s["schedule_id"] == sid)
        self.assertAlmostEqual(got["next_run_at"], due + 3 * 600.0, places=3)
        self.assertNotAlmostEqual(got["next_run_at"], reopen_at + 600.0, places=3)
        self.assertEqual(got["last_run_at"], 999.0)
        self.assertIs(got["last_result_ok"], True)
        self.assertEqual(reopened.due_schedules(reopen_at), [])

    def test_future_and_exact_due_are_kept_for_normal_trigger(self) -> None:
        day = datetime.datetime(2027, 1, 4, 8, 0)
        t0 = day.timestamp()
        rec = self._set_schedule_at(t0, kind="interval", interval_min=5)
        sid = rec["schedule_id"]
        due = rec["next_run_at"]
        reopened = FlowStore(root_dir=self.root)
        # Strictly future: untouched.
        early = reopened.resume_schedules_after_restart(due - 1.0)
        self.assertEqual(early, 0)
        self.assertEqual(next(s for s in reopened.list_schedules()["schedules"] if s["schedule_id"] == sid)["next_run_at"], due)
        # Exact boundary: still due so the normal scheduler loop can dispatch it once.
        boundary = reopened.resume_schedules_after_restart(due)
        self.assertEqual(boundary, 0)
        self.assertEqual([s["schedule_id"] for s in reopened.due_schedules(due)], [sid])

        # Normal due run still fires once and advances to the next interval.
        mgr = RecorderManager(reopened)
        sched = flow_runtime.FlowScheduler(mgr)

        def tick(now: float):
            with mock.patch.object(flow_runtime.time, "time", return_value=now), \
                    mock.patch.object(sched._stop_event, "wait", side_effect=lambda _x: sched._stop_event.set()):
                sched._loop()
            sched._stop_event.clear()

        tick(due)
        sched._q.put_nowait(None)
        with mock.patch.object(flow_runtime.time, "time", return_value=due):
            sched._work_loop()
        self.assertEqual([c[0] for c in mgr.calls], [self.fid])
        self.assertEqual(mgr.calls[0][2], "schedule")
        after = next(s for s in reopened.list_schedules()["schedules"] if s["schedule_id"] == sid)
        self.assertEqual(after["last_run_at"], due)
        self.assertIs(after["last_result_ok"], True)
        self.assertGreater(after["next_run_at"], due)
        # A second tick at the same time does not duplicate the occurrence.
        tick(due)
        sched._q.put_nowait(None)
        with mock.patch.object(flow_runtime.time, "time", return_value=due):
            sched._work_loop()
        self.assertEqual(len(mgr.calls), 1)

    def test_disabled_schedule_is_untouched_by_resume(self) -> None:
        day = datetime.datetime(2027, 1, 4, 8, 0)
        rec = self._set_schedule_at(day.timestamp(), kind="daily", time_of_day="09:00", enabled=False)
        sid = rec["schedule_id"]
        self._edit_schedule(sid, next_run_at=1.0)
        reopened = FlowStore(root_dir=self.root)
        with mock.patch.object(reopened, "_save_schedules_unlocked") as save:
            res = reopened.resume_schedules_after_restart(day.timestamp() + 3600)
        self.assertEqual(res, 0)
        save.assert_not_called()
        got = next(s for s in reopened.list_schedules()["schedules"] if s["schedule_id"] == sid)
        self.assertIs(got["enabled"], False)
        self.assertEqual(got["next_run_at"], 1.0)
        self.assertEqual(reopened.due_schedules(10**12), [])

    def test_manager_runs_recovery_once_before_start_and_failure_never_starts_scheduler(self) -> None:
        day = datetime.datetime(2027, 1, 4, 8, 0)
        t0 = day.timestamp()
        rec = self._set_schedule_at(t0, kind="daily", time_of_day="09:00")
        sid = rec["schedule_id"]
        due = rec["next_run_at"]
        now = due + 86400 + 3600  # one missed day, one hour later

        mgr = flow_runtime.FlowManager(store=self.store, registry=FakeRegistry(), data_dir=str(self.root.parent))
        started = []

        with mock.patch.object(flow_runtime.FlowScheduler, "start", autospec=True, side_effect=lambda self: started.append(self)):
            with mock.patch.object(flow_store, "_write_json", side_effect=flow_store.FlowStoreError("synthetic write failure")), \
                    mock.patch.object(flow_store.time, "time", return_value=now):
                mgr.ensure_scheduler()
            self.assertIsNone(mgr._scheduler)
            self.assertEqual(started, [])
            self.assertEqual(self._get_schedule(sid)["next_run_at"], due)

            with mock.patch.object(flow_store.time, "time", return_value=now):
                mgr.ensure_scheduler()
            self.assertIsNotNone(mgr._scheduler)
            self.assertEqual(len(started), 1)
            got = self._get_schedule(sid)
            self.assertGreater(got["next_run_at"], now)
            self.assertAlmostEqual(got["next_run_at"], due + 2 * 86400, places=3)
            self.assertEqual(got["last_run_at"], None)
            self.assertEqual(got["last_result_ok"], None)

            # Already checked: a second ensure must not rerun resume even if scheduler was cleared.
            mgr._scheduler = None
            with mock.patch.object(self.store, "resume_schedules_after_restart", wraps=self.store.resume_schedules_after_restart) as spy, \
                    mock.patch.object(flow_store.time, "time", return_value=now):
                mgr.ensure_scheduler()
            self.assertEqual(spy.call_count, 0)
            self.assertEqual(len(started), 2)

    def test_direct_scheduler_start_recovers_before_spawning_threads(self) -> None:
        day = datetime.datetime(2027, 1, 4, 8, 0)
        t0 = day.timestamp()
        rec = self._set_schedule_at(t0, kind="daily", time_of_day="09:00")
        sid = rec["schedule_id"]
        due = rec["next_run_at"]
        now = due + 2 * 86400
        mgr = flow_runtime.FlowManager(store=self.store, registry=FakeRegistry(), data_dir=str(self.root.parent))
        sched = flow_runtime.FlowScheduler(mgr)
        created = []

        class FakeThread:
            def __init__(self, *args, **kwargs):
                created.append(self)

            def start(self):
                return None

            def is_alive(self):
                return False

            def join(self, timeout=None):
                return None

        with mock.patch.object(flow_runtime.threading, "Thread", FakeThread), \
                mock.patch.object(flow_store.time, "time", return_value=now):
            sched.start()
        self.assertEqual(len(created), 2)
        got = self._get_schedule(sid)
        self.assertGreater(got["next_run_at"], now)
        self.assertAlmostEqual(got["next_run_at"], due + 3 * 86400, places=3)
        self.assertIsNone(got["last_run_at"])
        self.assertIsNone(got["last_result_ok"])
        self.assertTrue(mgr._schedule_resume_checked)


if __name__ == "__main__":
    unittest.main(verbosity=2)
