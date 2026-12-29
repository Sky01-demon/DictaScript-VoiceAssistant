"""Offline script regressions. No model, real application, keyboard or mouse."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import script_library as library
import script_recorder as recorder
import script_runtime as rt
import scriptgen


WAIT = {"action": "wait", "ms": 100}


class Scripts(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.paths = {"root": root, "scripts": root / "scripts"}
        self.agent = SimpleNamespace(cfg={}, paths=self.paths, stop=SimpleNamespace(should_stop=lambda: False))
        self.addCleanup(library._PREVIEWS.clear)
        self.addCleanup(recorder.invalidate_cache, self.paths)
        self.backend = self.enterContext(patch.object(library, "_backend", side_effect=AssertionError("desktop forbidden")))
        self.addCleanup(self.backend.assert_not_called)

    def append(self, actions, receipts, **flags):
        return recorder.append_run(self.paths, instruction="private-session-input", route="fast", run_id="one",
                                   actions=actions, exec_res={"results": receipts, **flags})

    def start_with_wait(self):
        sid = recorder.start_session(self.paths)["session"]["id"]
        self.append([WAIT], [{"index": 0, "ok": True, "action": WAIT}])
        return sid

    def assert_disabled(self, sid, warning=None):
        result = recorder.finish_session(self.paths)
        self.assertTrue(result["ok"], result)
        view = library.preview(self.paths, sid)
        self.assertFalse(view["runnable"], view)
        if warning:
            self.assertIn(warning, " ".join(view["warnings"]))
        replay = library.replay(self.agent, sid, {}, revision=view["revision"])
        self.assertFalse(replay["ok"], replay)
        self.assertEqual(replay["executed"], 0)
        for file in result["artifacts"].values():
            self.assertNotIn("private-session-input", Path(file).read_text(encoding="utf-8"))

    def test_missing_wrong_or_incomplete_receipt_cannot_enable_successful_prefix(self):
        good = {"index": 0, "ok": True, "action": WAIT}
        for receipts, flags in (
            ([], {}), ([good], {"cancelled": True}), ([good], {"verify_failed": True}),
            ([good], {"executed": 0}), ([good], {"error_code": "private-session-input"}),
            ([{**good, "index": -1}], {}), ([{**good, "index": False}], {}), ([good, good], {}),
            ([{**good, "action": {"action": "wait", "ms": 200}}], {}),
            ([{**good, "partial": True}], {}), ([{**good, "cancelled": True}], {}),
            ([{**good, "verified": False}], {}), ([{**good, "display_verified": False}], {}),
            ([{**good, "error": "private-session-input"}], {}),
        ):
            with self.subTest(receipts=receipts, flags=flags):
                sid = self.start_with_wait()
                self.append([WAIT], receipts, **flags)
                self.assert_disabled(sid)

    def test_unverified_typing_is_not_silently_promoted_to_success(self):
        sid = self.start_with_wait()
        action = {"action": "type", "text": "private-session-input"}
        self.append([action], [{"index": 0, "ok": True, "action": action}], unverified=True)
        self.assert_disabled(sid, "未核实")

    def test_stopped_task_can_only_invalidate_its_own_recording(self):
        sid = self.start_with_wait()
        self.assertFalse(recorder.mark_incomplete(self.paths, "previous"))
        self.assertTrue(recorder.mark_incomplete(self.paths, sid))
        self.assert_disabled(sid, "任务")
        self.assertFalse(recorder.mark_incomplete(self.paths, sid))

    def test_per_turn_authorization_does_not_become_replayable(self):
        sid = self.start_with_wait()
        recorder.append_run(self.paths, instruction="private-session-input", route="vision", run_id="two",
                            actions=[WAIT], exec_res={"results": [{"index": 0, "ok": True}]}, allow_replay=False)
        self.assert_disabled(sid, "授权")

    def test_overflow_must_not_leave_runnable_200_step_prefix(self):
        sid = recorder.start_session(self.paths)["session"]["id"]
        self.append([WAIT] * rt.MAX_STEPS, [{"index": i, "ok": True} for i in range(rt.MAX_STEPS)])
        appended = self.append([WAIT], [{"index": 0, "ok": True}])
        self.assertEqual(appended["recorded_steps"], 0)
        self.assertGreater(appended["failures"], 0)
        self.assert_disabled(sid, "上限")

    def test_capacity_or_malformed_session_does_not_overwrite_old_steps(self):
        sid = self.start_with_wait()
        with patch.object(recorder, "_MAX_SESSION", 600):
            self.append([WAIT] * 10, [{"index": i, "ok": True} for i in range(10)])
            self.assertEqual(recorder.status(self.paths)["steps"], 1)
        self.assert_disabled(sid, "容量")
        session = recorder.session_path(self.paths)
        session.write_bytes(b"corrupt")
        self.assertFalse(recorder.start_session(self.paths)["ok"])
        self.assertEqual(session.read_bytes(), b"corrupt")

    def test_after_the_fact_save_refuses_contradictory_receipts_or_one_turn_grant(self):
        receipt = {"index": 0, "ok": True, "action": WAIT}
        batch = {"ok": True, "actions": [WAIT], "executed": 1, "route": "fast", "run_id": "1"}
        for execution, extra in (({"results": [{**receipt, "error_code": "E_CANCEL"}]}, {}),
                                 ({"results": [{**receipt, "cancelled": True}]}, {}),
                                 ({"results": [receipt], "attempted": 0}, {}),
                                 ({"results": [receipt]}, {"gate": {"once": True}})):
            with self.subTest(execution=execution, extra=extra):
                self.assertIsNone(recorder.reusable_result({**batch, "execution": execution, **extra}, "等待"))

    def test_library_requires_one_recent_preview_not_a_listed_plan_hash(self):
        sid = self.start_with_wait()
        recorder.finish_session(self.paths)
        row = library.list_scripts(self.paths)[0]
        self.assertFalse(library.replay(self.agent, sid, {}, revision=row.get("revision"))["ok"])
        with patch.object(library.time, "monotonic", return_value=10):
            expired = library.preview(self.paths, sid)["revision"]
        with patch.object(library.time, "monotonic", return_value=310):
            self.assertFalse(library.replay(self.agent, sid, {}, revision=expired)["ok"])
        revision = library.preview(self.paths, sid)["revision"]
        self.assertEqual(library.list_scripts(self.paths)[0]["id"], sid)
        self.assertFalse(library.replay(self.agent, sid, {})["ok"])
        self.assertTrue(library.replay(self.agent, sid, {}, revision=revision)["ok"])
        self.assertFalse(library.replay(self.agent, sid, {}, revision=revision)["ok"])

    def test_repreview_supersedes_old_consent_even_for_identical_plan(self):
        sid = self.start_with_wait()
        recorder.finish_session(self.paths)
        old = library.preview(self.paths, sid)["revision"]
        new = library.preview(self.paths, sid)["revision"]
        self.assertNotEqual(old, new)
        self.assertFalse(library.replay(self.agent, sid, {}, revision=old)["ok"])
        self.assertTrue(library.replay(self.agent, sid, {}, revision=new)["ok"])

    def test_failed_reload_consumes_preview_even_if_original_artifact_restored(self):
        sid = self.start_with_wait()
        result = recorder.finish_session(self.paths)
        revision = library.preview(self.paths, sid)["revision"]
        plan = Path(result["artifacts"]["plan"])
        original = plan.read_bytes()
        plan.write_bytes(b"{}")
        self.assertFalse(library.replay(self.agent, sid, {}, revision=revision)["ok"])
        plan.write_bytes(original)
        self.assertFalse(library.replay(self.agent, sid, {}, revision=revision)["ok"])

    def test_parameter_numbers_and_semantics_survive_round_trip(self):
        sid = self.start_with_wait()
        leaf = {"controlType": "Edit", "name": "内容", "automationId": "txtContent", "className": "Edit", "index": 0}
        element = {"window": {"processName": "notepad.exe", "className": "Notepad"}, "path": [leaf]}
        actions = [{"action": "settext", "element": element, "text": "private-session-input"}, WAIT,
                   {"action": "settext", "element": element, "text": "private-session-input"}]
        self.append(actions, [{"index": i, "ok": True, "action": a, "verified": True} for i, a in enumerate(actions)])
        result = recorder.finish_session(self.paths)
        view = library.preview(self.paths, sid)
        self.assertTrue(view["runnable"], view)
        self.assertEqual([p["name"] for p in view["parameters"]], ["text_1", "text_2"])
        self.assertIn("内容", view["actions"][1])
        self.assertIn("替换", view["parameters"][1]["description"])
        self.assertNotIn("private-session-input", json.dumps(view))
        plan = json.loads(Path(result["artifacts"]["plan"]).read_text(encoding="utf-8"))
        self.assertNotIn("private-session-input", str(plan))
        for values in ({"text_1": "a", "text_2": "b"}, {"text_1": "c", "text_2": "d"}):
            self.assertEqual(rt.validate_values(plan, view, values), values)
        self.assertFalse(library.replay(self.agent, sid, {"text_1": "a", "text_2": "="},
                                        revision=view["revision"])["ok"])


class Playback(unittest.TestCase):
    def setUp(self):
        self.win = {"pid": 22, "hwnd": 42, "className": "Notepad"}
        self.windows = SimpleNamespace(active_window=lambda: self.win)
        self.desktop = SimpleNamespace(keys=Mock(return_value={"success": True}), hotkey=Mock(return_value={"success": True}))
        self.ctrl = SimpleNamespace(ProcessId=22, IsEnabled=True, IsOffscreen=False, IsPassword=False,
                                    Name="内容", AutomationId="txtContent", HasKeyboardFocus=True, SetFocus=lambda: False,
                                    GetRuntimeId=Mock(return_value=[1, 2, 3]))
        self.pattern = SimpleNamespace(IsReadOnly=False, IsSelected=True, Invoke=Mock(return_value=False),
                                       SetValue=Mock(return_value=False), Select=Mock(return_value=False))
        self.uia = SimpleNamespace(_run_in_uia_thread=lambda fn, timeout: fn(), _window_control=lambda hwnd: object(),
                                   _resolve_from_window=lambda *args: self.ctrl, auto=SimpleNamespace(GetFocusedControl=lambda: self.ctrl),
                                   _ct=lambda ctrl: self.kind, _pattern=lambda *args: self.pattern, _read_value=lambda ctrl: "new")
        self.kind = "Edit"
        self.player = rt.Player(lambda: (self.windows, self.desktop, self.uia), lambda: False)
        self.enterContext(patch.object(rt, "_trusted_app", return_value="notepad"))

    def test_same_window_similar_controls_cannot_split_parameter(self):
        self.ctrl.GetRuntimeId.side_effect = [[1, 2, 3], [1, 2, 4]]
        plan = scriptgen.make_plan(scriptgen.clean_recording({"steps": [{"action": "type"}]}))
        result = rt.play(plan, {"text_1": "x" * 50}, self.player)
        self.assertFalse(result["ok"], result)
        self.desktop.keys.assert_called_once_with("x" * 32)

    def test_false_pattern_receipts_stop_before_following_step(self):
        for kind, action, name, aid in (("Button", "press", "查找", "btnFind"), ("Edit", "press", "内容", "txtContent"),
                                       ("Edit", "settext", "内容", "txtContent"), ("TabItem", "press", "视图", "view")):
            with self.subTest(kind=kind, action=action):
                self.kind = kind
                self.ctrl.Name, self.ctrl.AutomationId = name, aid
                anchor = {"descriptor": {"window": {"processName": "notepad.exe", "className": "Notepad"}, "path": [
                    {"controlType": kind, "name": name, "automationId": aid, "index": 1}]}}
                rec = scriptgen.clean_recording({"steps": [{"action": action, "anchor": anchor}, {"action": "key", "keys": "tab"}]})
                result = rt.play(scriptgen.make_plan(rec), {"text_1": "new"} if action == "settext" else {}, self.player)
                self.assertEqual((result["ok"], result["executed"], result["failed_step"]), (False, 0, 1), result)
                self.desktop.hotkey.assert_not_called()

    def test_open_cannot_bind_an_already_foreground_document(self):
        with (patch.object(rt, "_installations", return_value=[Path(sys.executable)]),
              patch.object(rt, "_image", return_value=Path(sys.executable)),
              patch.object(rt.subprocess, "Popen") as launch,
              patch.object(rt.time, "monotonic", side_effect=[0, 1, 8]), patch.object(rt.time, "sleep")):
            with self.assertRaises(rt.Refused):
                rt._launch({"action": "open", "app": "notepad"}, lambda: False, self.windows)
            launch.assert_called_once()


class TrustedApplicationIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="p1_uwp_"))).resolve()
        self.appframe = self.tmp / "System32" / "ApplicationFrameHost.exe"
        self.appframe.parent.mkdir(parents=True)
        self.appframe.touch()
        self.calc = self.tmp / "WindowsApps" / "Microsoft.WindowsCalculator_11.2607.0.0_x64__8wekyb3d8bbwe" / "CalculatorApp.exe"
        self.calc.parent.mkdir(parents=True)
        self.calc.touch()
        self.win = {"hwnd": 525924, "pid": 22, "className": "ApplicationFrameWindow",
                    "enabled": True, "visible": True, "minimized": False}
        self.enterContext(patch.object(rt, "_folder", return_value=self.tmp))
        self.image_mock = self.enterContext(patch.object(rt, "_image", side_effect=lambda pid: self.appframe if pid == 22 else self.calc))
        self.pids = patch.object(rt, "_hosted_child_pids", return_value=[15008])
        self.enterContext(self.pids)

    def test_trusted_app_resolves_uwp_frame_only_with_trusted_hosted_child(self):
        self.assertEqual(rt._trusted_app(self.win), "calc")
        self.pids.return_value = [16009]
        self.image_mock.side_effect = lambda pid: self.appframe if pid == 22 else self.tmp / "untrusted.exe"
        with self.assertRaises(rt.Refused):
            rt._trusted_app(self.win)

    def test_launch_accepts_uwp_frame_after_verifying_hosted_child(self):
        previous = {"hwnd": 11, "pid": 33, "className": "Old", "enabled": True, "visible": True, "minimized": False}
        windows = SimpleNamespace(active_window=Mock(side_effect=[previous, self.win]), list_windows=Mock(return_value=[]))
        with (patch.object(rt, "_installations", return_value=[self.calc]),
              patch.object(rt.subprocess, "Popen") as launch,
              patch.object(rt.time, "monotonic", side_effect=[0, 1]), patch.object(rt.time, "sleep")):
            self.assertEqual(rt._launch({"action": "open", "app": "calc"}, lambda: False, windows), 525924)
            launch.assert_called_once()


if __name__ == "__main__":
    unittest.main()
