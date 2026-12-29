"""Offline synthetic fixtures only: every application, input and UIA primitive is fake."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import script_library as library
import script_recorder as recorder
import script_runtime as rt
import scriptgen


def anchor(kind="Edit", name="内容", aid="txtContent", *, password=False, process="notepad.exe"):
    leaf = {"controlType": kind, "name": name, "automationId": aid, "className": kind, "index": 1}
    return {"descriptor": {"window": {"processName": process, "className": "Notepad", "hwnd": 1,
                                     "title": "private-fixture-window", "topName": "private-fixture-caption"},
                           "path": [leaf], "strict": True},
            "info": {**leaf, "isPassword": password, "value": "private-fixture-hidden"}}


class LibraryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.paths = {"root": self.root, "scripts": self.root / "scripts"}
        self.agent = SimpleNamespace(cfg={}, paths=self.paths, _epoch=1, _batch_history=[],
                                     stop=SimpleNamespace(should_stop=Mock(return_value=False)))
        self.win = {"hwnd": 11, "pid": 12, "className": "Notepad"}
        self.windows = SimpleNamespace(active_window=Mock(return_value=self.win))
        self.desktop = SimpleNamespace(keys=Mock(return_value={"success": True}), hotkey=Mock(return_value={"success": True}))
        self.ctrl = SimpleNamespace(ProcessId=12, IsEnabled=True, IsOffscreen=False, IsPassword=False,
                                    Name="内容", AutomationId="txtContent", HasKeyboardFocus=True, SetFocus=Mock())
        self.pattern = SimpleNamespace(IsReadOnly=False, SetValue=Mock(), Invoke=Mock())
        self.uia = SimpleNamespace(_window_control=Mock(return_value=object()), _run_in_uia_thread=lambda fn, timeout: fn(),
                                   _resolve_from_window=Mock(return_value=self.ctrl), _ct=Mock(return_value="Edit"),
                                   _pattern=Mock(return_value=self.pattern), _read_value=Mock(return_value="new"),
                                   auto=SimpleNamespace(GetFocusedControl=Mock(return_value=self.ctrl)))
        self.backend = self.enterContext(patch.object(library, "_backend", return_value=(self.windows, self.desktop, self.uia)))
        self.image = self.enterContext(patch.object(rt, "_trusted_app", return_value="notepad"))
        self.start = self.enterContext(patch.object(rt, "_launch", return_value=11))
        self.local = self.enterContext(patch.object(library.app_launch, "run", return_value={
            "ok": True, "verified": True, "window": {"hwnd": 11}}))
        self.addCleanup(library._PREVIEWS.clear)

    def compile(self, *steps, sid="script-1", **extra):
        self.sid = sid
        self.folder = self.paths["scripts"] / sid
        return scriptgen.compile_recording({"steps": list(steps), "id": sid, "name": "测试脚本", **extra},
                                           self.folder, backend_hint="private-fixture-backend")

    def preview(self):
        return library.preview(self.paths, self.sid)

    def run_plan(self, params=None):
        view = self.preview()
        self.assertTrue(view["ok"], view)
        return library.replay(self.agent, self.sid, params or {}, revision=view["revision"])

    def rewrite(self, steps):
        plan = self.folder / "plan.json"
        manifest = self.folder / "manifest.json"
        data = json.loads(plan.read_text(encoding="utf-8"))
        data["steps"] = steps
        plan.write_text(json.dumps(data), encoding="utf-8")
        meta = json.loads(manifest.read_text(encoding="utf-8"))
        meta["artifacts"]["plan"]["sha256"] = hashlib.sha256(plan.read_bytes()).hexdigest()
        manifest.write_text(json.dumps(meta), encoding="utf-8")

    def assert_private(self, *extra):
        for path in self.root.rglob("*"):
            if path.is_file():
                data = path.read_text(encoding="utf-8")
                for banned in ("private-fixture", *extra):
                    self.assertNotIn(banned, data, path.name)

    def test_record_preview_then_real_interpreter_with_fake_backend(self):
        session = recorder.start_session(self.paths, "写一段文字")
        self.sid = session["session"]["id"]
        batch = [{"action": "open", "app": "notepad"}, {"action": "hotkey", "keys": "ctrl+a"},
                 {"action": "type", "text": "private-fixture-source"}]
        record = recorder.append_run(self.paths, instruction="private-fixture-command", route="private-fixture-route",
                                     run_id="private-fixture-id", actions=batch, anchors={2: anchor()},
                                     exec_res={"results": [{"index": i, "ok": True, "window": self.win,
                                                             "detail": "private-fixture-detail"} for i in range(3)]})
        self.assertEqual(record["step_map"], {0: 0, 1: 1, 2: 2})
        self.assert_private()
        result = recorder.finish_session(self.paths, backend_hint="private-fixture-dir")
        self.assertTrue(result["ok"], result)
        self.assertEqual(set(result["artifacts"]), {"workflow", "replay", "plan", "recording", "manifest"})
        rows = library.list_scripts(self.paths)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], self.sid)
        self.assertEqual(rows[0]["steps"], 3)
        view = self.preview()
        self.assertTrue(view["runnable"], view)
        self.assertEqual(len(view["actions"]), 3)
        self.assertEqual(view["parameters"][0]["name"], "text_1")
        self.assertFalse(view["parameters"][0]["default_set"])
        self.assertNotIn("private-fixture", json.dumps(view))
        result = library.replay(self.agent, self.sid, {"text_1": "private-fixture-runtime"}, revision=view["revision"])
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["executed"], 3)
        self.start.assert_called_once()
        self.desktop.hotkey.assert_called_once_with("ctrl+a")
        self.desktop.keys.assert_called_once_with("private-fixture-runtime")
        self.assertNotIn("private-fixture", json.dumps(result))
        self.assert_private()

    def test_excel_and_wps_use_only_trusted_install_adapter(self):
        for app in ("excel", "wps", "wps_sheets", "mspaint", "edge", "chrome"):
            with self.subTest(app=app):
                self.image.return_value = app
                act = {"action": "app_launch", "app": app, "activate_only": False}
                steps, failures = recorder._build_steps([act], {"results": [{"index": 0, "ok": True, "verified": True}]}, {}, 0)
                self.assertFalse(failures)
                self.compile(*steps)
                self.assertTrue(self.run_plan()["ok"])
                self.assertEqual(self.local.call_args.args[0], act)
        self.start.assert_not_called()

    def test_mixed_omissions_and_independent_pointer_are_not_silently_replayed(self):
        recorder.start_session(self.paths)
        batch = [{"action": "wechat_entry"}, {"action": "click", "x": 25, "y": 55},
                 {"action": "app_launch", "app": "wechat", "activate_only": True},
                 {"action": "open_url", "url": "private-fixture-url"}, {"action": "wait", "ms": 200}]
        res = recorder.append_run(self.paths, instruction="private-fixture-voice", route="fast", run_id="r",
                                  actions=batch, exec_res={"results": [{"index": i, "ok": True, "verified": True,
                                                                         "independent": i == 1} for i in range(5)]})
        self.assertEqual(res["step_map"], {4: 0})
        self.assertEqual(res["failures"], 4)
        self.sid = res["id"]
        self.assertTrue(recorder.finish_session(self.paths)["ok"])
        self.assertFalse(self.preview()["runnable"])
        self.assertFalse(self.run_plan()["ok"])
        self.assert_private()

    def test_late_anchor_must_not_restore_text_or_clear_existing_sensitive_flag(self):
        recorder.start_session(self.paths)
        act = {"action": "type", "text": "private-fixture-password", "sensitive": True}
        res = recorder.append_run(self.paths, actions=[act], instruction="private-fixture-instruction", route="test",
                                  run_id="test", exec_res={"results": [{"index": 0, "ok": True}]})
        self.sid = res["id"]
        future = Future()
        future.set_result(anchor())
        recorder.register_anchor_future(self.sid, 0, future)
        self.assert_private()
        result = recorder.finish_session(self.paths)
        self.assertTrue(result["ok"])
        view = self.preview()
        self.assertFalse(view["runnable"])
        self.assertTrue(view["parameters"][0]["sensitive"])
        self.assertFalse(self.run_plan({"text_1": "new"})["ok"])
        self.backend.assert_not_called()
        self.assert_private()

    def test_legacy_recording_never_leaks_labels_instructions_or_secrets(self):
        a = anchor(name="private-fixture-label", aid="private-fixture-id", password=True)
        self.compile({"action": "type", "text": "private-fixture-text", "anchor": a},
                     {"action": "draw", "kind": "text", "text": "private-fixture-draw"},
                     instructions=[{"text": "private-fixture-instruction"}],
                     failures=[{"detail": "private-fixture-detail"}], config={"api_key": "private-fixture-api"})
        self.assert_private()
        self.assertFalse(self.preview()["runnable"])
        self.assertNotIn("private-fixture", json.dumps(self.preview()))

    def test_recording_archive_never_stores_failure_detail(self):
        recorder.start_session(self.paths)
        recorder.append_run(self.paths, instruction="private-fixture-instruction", route="test", run_id="test",
                            actions=[{"action": "type", "text": "private-fixture-value"}],
                            exec_res={"results": [{"index": 0, "ok": False, "detail": "private-fixture-error"}]})
        out = recorder.finish_session(self.paths)
        self.assertFalse(out["ok"])
        self.assertTrue(Path(out["failed_archive"]).is_file())
        self.assert_private()

    def test_invalid_ids_special_names_and_linked_files_are_never_opened(self):
        self.compile({"action": "wait", "ms": 100})
        for sid in ("", "..", "../script-1", "..\\script-1", "A:script-1", "NUL", "LPT1", "script-1.",
                    "\\\\example\\share", "script-1:other", "script-1 ", None, True, {}):
            self.assertFalse(library.preview(self.paths, sid)["ok"], sid)
            self.assertFalse(library.replay(self.agent, sid, {})["ok"], sid)
        file = self.folder / "plan.json"
        os.link(file, self.root / "linked")
        self.assertFalse(self.preview()["ok"])
        self.assertFalse(library.list_scripts(self.paths))
        self.backend.assert_not_called()

    def test_replay_is_bound_to_exact_preview_even_if_manifest_is_rehashed(self):
        self.compile({"action": "open", "app": "notepad"})
        self.assertFalse(library.replay(self.agent, self.sid, {})["ok"])
        original = self.preview()["revision"]
        self.rewrite([{"action": "open", "app": "calc"}])
        self.assertFalse(library.replay(self.agent, self.sid, {}, revision=original)["ok"])
        self.start.assert_not_called()

    def test_non_plan_artifacts_are_never_interpreted_or_used_for_preview(self):
        self.compile({"action": "wait", "ms": 100})
        # Neither list nor playback consults any executable export, workflow,
        # absolute index path, recording, or externally supplied code.
        (self.folder / "replay.py").write_text("raise AssertionError('not a script input')", encoding="utf-8")
        for name in ("workflow.json", "recording.json"):
            (self.folder / name).write_text("private-fixture", encoding="utf-8")
        (self.folder.parent / "index.jsonl").write_text("private-fixture-index", encoding="utf-8")
        self.assertEqual(len(library.list_scripts(self.paths)), 1)
        self.assertTrue(self.run_plan()["ok"])
        self.backend.assert_not_called()

    def test_no_partial_execution_after_unsupported_or_modified_last_step(self):
        self.compile({"action": "open", "app": "notepad"})
        self.agent.cfg = {"safety": {"enabled": False, "permanent_grant_enabled": True,
                                      "permanent_grant_categories": ["command", "send", "credential"]}}
        unsafe = [{"action": "open", "app": "cmd"}, {"action": "open", "app": "calc", "exe": "other.exe"},
                  {"action": "app_launch", "app": "excel", "activate_only": False, "args": "unexpected"},
                  {"action": "app_launch", "app": "wechat", "activate_only": True}, {"action": "wechat_entry"},
                  {"action": "shell"}, {"action": "press", "target": {"hwnd": 1}}, {"action": "click", "x": 1, "y": 1},
                  {"action": "wait", "ms": 100000}, {"action": "wait", "ms": True},
                  {"action": "type", "param": "text_1", "sensitive": False, "default": "private-fixture"},
                  {"action": "type", "param": "text_1", "sensitive": True},
                  *({"action": "hotkey", "keys": k} for k in ("ctrl+v", "win+r", "ctrl+s", "alt+f4", "enter", "delete"))]
        for step in unsafe:
            with self.subTest(step=step):
                self.rewrite([{"action": "open", "app": "notepad"}, step])
                self.assertFalse(self.preview()["runnable"])
                result = self.run_plan()
                self.assertEqual((result["ok"], result["executed"], result["failed_step"]), (False, 0, 2))
                self.assertNotIn("private-fixture", json.dumps(result))
        self.backend.assert_not_called()

    def test_invalid_parameter_stops_before_opening_any_app(self):
        self.compile({"action": "open", "app": "notepad"}, {"action": "type", "text": "private-fixture-source"})
        for params in ({}, {"not_a_param": "bad"}, *({"text_1": v} for v in (
                "", 1, False, ["v"], "a\nb", "a\tb", "a\u2028b", "token=private-fixture", "=1+1", " ＋1", "x" * 2001))):
            result = self.run_plan(params)
            self.assertFalse(result["ok"], params)
            self.assertEqual(result["executed"], 0)
            self.assertNotIn("private-fixture", json.dumps(result))
        self.backend.assert_not_called()

    def test_policy_cannot_be_bypassed_and_repeat_gate_still_applies(self):
        self.compile({"action": "open", "app": "notepad"}, {"action": "hotkey", "keys": "ctrl+a"})
        for policy in ({"allowed_actions": []}, {"allowed_open_apps": ["calc"]}, {"blocked_hotkeys": ["ctrl+a"]},
                       {"allowed_actions": ["open"]}, {"allow_app_launch": False}):
            self.agent.cfg = {"safety": policy}
            self.assertFalse(self.run_plan()["ok"])
        self.agent.cfg = {"safety": {"enabled": False}}
        self.compile(*([{"action": "key", "keys": "tab"}] * 3))
        self.assertFalse(self.run_plan()["ok"])
        self.backend.assert_not_called()

    def test_strict_uia_press_and_set_value_verified(self):
        self.compile({"action": "press", "anchor": anchor()}, {"action": "settext", "text": "old", "anchor": anchor()})
        result = self.run_plan({"text_1": "new"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["executed"], 2)
        self.ctrl.SetFocus.assert_called_once()
        self.pattern.SetValue.assert_called_once_with("new")
        self.assertTrue(self.uia._resolve_from_window.call_args.args[1]["strict"])
        self.desktop.keys.assert_not_called()

    def test_verified_button_can_invoke_without_pointer_fallback(self):
        self.compile({"action": "press", "anchor": anchor("Button", "查找", "btnFind")})
        self.ctrl.Name, self.ctrl.AutomationId = "查找", "btnFind"
        self.uia._ct.return_value = "Button"
        result = self.run_plan()
        self.assertTrue(result["ok"], result)
        self.pattern.Invoke.assert_called_once()

    def test_changed_risky_or_password_control_rejected_even_after_preview(self):
        self.compile({"action": "press", "anchor": anchor("Button", "查找", "btnFind")})
        self.uia._ct.return_value = "Button"
        for name, aid, password in (("删除", "btnFind", False), ("查找", "allow", False), ("查找", "btnFind", True),
                                    ("进入微信", "btnFind", False), ("允许", "btnFind", False)):
            self.ctrl.Name, self.ctrl.AutomationId, self.ctrl.IsPassword = name, aid, password
            self.agent._batch_history.clear()
            self.assertFalse(self.run_plan()["ok"])
        self.pattern.Invoke.assert_not_called()

    def test_no_retries_no_provider_errors_no_raw_keyboard_on_uia_failure(self):
        self.compile({"action": "settext", "anchor": anchor()}, {"action": "open", "app": "notepad"})
        self.pattern.SetValue.side_effect = RuntimeError("private-fixture-value")
        result = self.run_plan({"text_1": "private-fixture-value"})
        self.assertEqual((result["ok"], result["executed"], result["failed_step"]), (False, 0, 1))
        self.assertNotIn("private-fixture", json.dumps(result))
        self.pattern.SetValue.assert_called_once()
        self.start.assert_not_called()
        self.desktop.keys.assert_not_called()

    def test_focus_switch_stops_before_first_key_and_between_chunks(self):
        self.compile({"action": "type"})
        self.ctrl.HasKeyboardFocus = False
        self.assertFalse(self.run_plan({"text_1": "x"})["ok"])
        self.desktop.keys.assert_not_called()
        self.ctrl.HasKeyboardFocus = True

        def switched(_):
            self.win["hwnd"] += 1
            return {"success": True}

        self.desktop.keys.side_effect = switched
        self.assertFalse(self.run_plan({"text_1": "a" * 100})["ok"])
        self.assertEqual(self.desktop.keys.call_count, 1)

    def test_stop_is_never_reset_and_stops_mid_wait_without_running_next_step(self):
        self.compile({"action": "wait", "ms": 5000}, {"action": "open", "app": "notepad"})
        self.agent.stop.should_stop.return_value = True
        self.assertTrue(self.run_plan()["cancelled"])
        self.agent.stop.should_stop.return_value = False
        with patch.object(rt.time, "sleep", side_effect=lambda _: setattr(self.agent, "_epoch", 2)):
            self.assertTrue(self.run_plan()["cancelled"])
        self.backend.assert_not_called()

    def test_export_dry_run_and_wait_do_not_need_project_or_pythonpath(self):
        self.compile({"action": "wait", "ms": 100})
        py = self.folder / "replay.py"
        text = py.read_text(encoding="utf-8")
        self.assertIn("DICTASCRIPT_BACKEND_DIR", text)
        self.assertNotIn(str(ROOT), text)
        self.assertNotIn("private-fixture", text)
        for args in (["--dry-run"], []):
            p = subprocess.run([sys.executable, "-I", "-B", str(py), *args], cwd=self.root, capture_output=True,
                               encoding="utf-8", timeout=15)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertTrue(json.loads(p.stdout)["ok"])

    def test_generated_script_rejects_fragile_coordinate_drag_without_backend(self):
        self.compile({"action": "drag", "px": 1, "py": 1, "to_px": 2, "to_py": 3})
        p = subprocess.run([sys.executable, "-I", "-B", str(self.folder / "replay.py")], cwd=self.root,
                           capture_output=True, encoding="utf-8", timeout=15)
        self.assertEqual(p.returncode, 1)
        self.assertEqual(json.loads(p.stdout)["failed_step"], 1)
        self.assertIn("释放", p.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
