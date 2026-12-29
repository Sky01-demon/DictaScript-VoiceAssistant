#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Unit tests for the safety gate + reusable-script compiler (pure, no Windows UI)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import safety_gate  # noqa: E402
import scriptgen  # noqa: E402
import script_recorder  # noqa: E402
import actions  # noqa: E402
import uia_snapshot  # noqa: E402
import hotkeys  # noqa: E402


def edit_desc():
    return {
        "window": {"hwnd": 12345, "title": "Lead-Fixture", "className": "WinForms", "processName": "python.exe", "pid": 777},
        "path": [{"controlType": "Edit", "name": "", "automationId": "txtContent", "className": "EDIT", "index": 1}],
    }


def button_desc():
    return {
        "window": {"hwnd": 12345, "title": "Lead-Fixture", "className": "WinForms", "processName": "python.exe", "pid": 777},
        "path": [{"controlType": "Button", "name": "保存并写入", "automationId": "btnSave", "className": "BUTTON", "index": 2}],
    }


def edit_anchor(**info):
    base = {"controlType": "Edit", "name": "", "automationId": "txtContent", "className": "EDIT", "isPassword": False}
    base.update(info)
    return {"descriptor": edit_desc(), "info": base}


def button_anchor():
    return {"descriptor": button_desc(), "info": {"controlType": "Button", "name": "保存并写入", "automationId": "btnSave"}}


def sample_recording(text="第一份内容 hello"):
    return {
        "id": "script-test-1", "name": "测试录制脚本", "createdAt": "2026-12-24T01:00:00+08:00",
        "instructions": [{"text": "输入文字 ...", "route": "fast"}],
        "steps": [
            {"step": 0, "action": "type", "text": text, "anchor": edit_anchor()},
            {"step": 1, "action": "press", "anchor": button_anchor(), "target_label": "Button「保存并写入」"},
        ],
    }


class SafetyGateTests(unittest.TestCase):
    def test_hotkey_parser_and_stop_listener(self):
        self.assertEqual(hotkeys.parse_hotkey("ctrl+alt+v"), (hotkeys.MOD_CONTROL | hotkeys.MOD_ALT, ord("V")))
        self.assertEqual(hotkeys.parse_hotkey("win + shift + f5")[1], 0x74)
        for bad in ("", "v", "ctrl+alt", "hyper+v"):
            with self.assertRaises(ValueError, msg=bad):
                hotkeys.parse_hotkey(bad)
        got = []
        st = actions.StopController({})
        st.add_listener(got.append)
        st.request_stop("hotkey")
        self.assertTrue(st.event.is_set())
        self.assertEqual(st.reason, "hotkey")
        self.assertEqual(got, ["hotkey"])
        st.reset()
        self.assertFalse(st.event.is_set())
        self.assertEqual(got, ["hotkey"])

    def test_plain_typing_is_not_high_risk(self):
        acts = [actions.validate_action({"action": "type", "text": "hello"})]
        d = safety_gate.assess("输入文字 hello", acts)
        self.assertFalse(d.requires_confirmation)
        self.assertFalse(d.blocked)

    def test_quoted_data_is_not_an_intent(self):
        d = safety_gate.assess("输入文字「请勿发送」", [])
        self.assertNotIn("send", d.categories)

    def test_send_button_is_high_risk(self):
        d = safety_gate.assess("点击发送", [{"action": "press", "target_label": "Button「发送」"}])
        self.assertIn("send", d.categories)
        self.assertTrue(d.requires_confirmation)

    def test_save_hotkey_is_high_risk(self):
        d = safety_gate.assess("按 ctrl+s", [{"action": "hotkey", "keys": "ctrl+s"}])
        self.assertIn("save_write", d.categories)
        self.assertTrue(d.requires_confirmation)

    def test_delete_key_is_high_risk(self):
        d = safety_gate.assess("按删除键", [{"action": "key", "keys": "delete"}])
        self.assertIn("delete", d.categories)
        self.assertTrue(d.requires_confirmation)

    def test_multiline_type_is_send_risk(self):
        for text in ("abc123\n", "第一行\n第二行", "x\r\ny", "a\u2028b"):
            d = safety_gate.assess("输入账号 abc", [{"action": "type", "text": text}])
            self.assertIn("send", d.categories, text)
            self.assertTrue(d.requires_confirmation, text)

    def test_enter_alone_always_requires_confirmation(self):
        self.assertTrue(safety_gate.assess("按一下键", [{"action": "key", "keys": "enter"}]).requires_confirmation)
        self.assertTrue(safety_gate.assess("确认", [{"action": "hotkey", "keys": "ctrl+enter"}]).requires_confirmation)

    def test_zero_width_obfuscation_does_not_bypass(self):
        d = safety_gate.assess("请点击删\u200b除", [{"action": "press", "target_label": "Button「确定」"}])
        self.assertIn("delete", d.categories)
        self.assertTrue(d.requires_confirmation)

    def test_coordinate_click_without_label_requires_confirmation(self):
        d = safety_gate.assess("帮我点一下这里", [{"action": "click", "x": 400, "y": 300}])
        self.assertIn("coordinate_click", d.categories)
        self.assertTrue(d.requires_confirmation)
        # A label is not permission to move the system pointer.
        d2 = safety_gate.assess("帮我点一下这里", [{"action": "click", "x": 400, "y": 300, "target_label": "Edit「内容」"}],
                                {'safety':{'pointer_mode':'physical'}})
        self.assertTrue(d2.requires_confirmation and d2.once)
        self.assertNotIn('coordinate_click', d2.categories)
        self.assertFalse(safety_gate.assess('点击内容', [{'action':'press','target_label':'Edit「内容」'}]).requires_confirmation)
        # probe-attached dangerous label forces confirmation even with neutral instruction
        d3 = safety_gate.assess("帮我点一下这里", [{"action": "click", "x": 400, "y": 300, "target_label": "Button「删除全部」"}])
        self.assertTrue(d3.requires_confirmation)

    def test_quoted_local_click_name_extraction(self):
        self.assertEqual(uia_snapshot.parse_local_click_text("点击小窗口中的“保存并记录”按钮。"), "保存并记录")
        self.assertEqual(uia_snapshot.parse_local_click_text("点一下「发送」按钮"), "发送")
        self.assertEqual(uia_snapshot.parse_local_click_text("点击 保存并记录"), "保存并记录")
        self.assertEqual(uia_snapshot.parse_local_click_text("点击发送"), "发送")
        self.assertIsNone(uia_snapshot.parse_local_click_text("点击这个按钮"))
        self.assertIsNone(uia_snapshot.parse_local_click_text("点击“发送”按钮，然后关闭窗口"))
        self.assertIsNone(uia_snapshot.parse_local_click_text("点一下那个"))
        self.assertIsNone(uia_snapshot.parse_local_click_text("帮我看看这个按钮"))

    def test_enter_after_text_is_send(self):
        d = safety_gate.assess("输入然后回车", [{"action": "type", "text": "hi"}, {"action": "key", "keys": "enter"}])
        self.assertIn("send", d.categories)

    def test_password_field_settext_is_credential(self):
        d = safety_gate.assess("填写表单", [{"action": "settext", "text": "x", "target_label": "Edit「密码」", "sensitive": True}])
        self.assertIn("credential", d.categories)
        self.assertTrue(d.requires_confirmation)

    def test_in_batch_repeat_loop_blocked(self):
        one = {"action": "scroll", "direction": "down", "amount": 3}
        self.assertFalse(safety_gate.assess("向下滚动", [one, one]).blocked)
        d = safety_gate.assess("向下滚动", [one, one, one])
        self.assertTrue(d.blocked)
        self.assertEqual(d.block_code, "E_REPEAT_LOOP")

    def test_cross_batch_repeat_history(self):
        sig = safety_gate.batch_signature([{"action": "scroll", "direction": "down", "amount": 3}])
        hist = [(100.0, sig), (110.0, sig)]
        blocked, msg = safety_gate.session_repeat_blocked(hist, sig, {}, now=120.0)
        self.assertTrue(blocked)
        self.assertIn("疑似", msg)
        blocked2, _ = safety_gate.session_repeat_blocked(hist, sig, {}, now=10000.0)
        self.assertFalse(blocked2)

    def test_signature_has_no_clear_text(self):
        sig = safety_gate.action_signature({"action": "type", "text": "MyP@ssw0rd"})
        self.assertNotIn("MyP@ssw0rd", sig)
        self.assertEqual(len(sig), 24)

    def test_audit_redaction_has_no_preview_or_hash(self):
        red = actions.redact_actions_for_audit([{"action": "type", "text": "short"}, {"action": "settext", "text": "x"}])
        self.assertEqual(red[0]["text_len"], 5)
        self.assertNotIn("text_preview", red[0])
        self.assertNotIn("text_sha256", red[0])
        self.assertNotIn("text", red[1])
        self.assertEqual(red[1]["text_len"], 1)


class ScriptGenTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="voice-script-test-")
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def compile(self, rec=None):
        return scriptgen.compile_recording(rec or sample_recording(), self.dir / "out")

    def test_compiles_both_artifacts_with_native_structure(self):
        out = self.compile()
        self.assertTrue(out["ok"])
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        types = [n["data"]["activityType"] for n in wf["nodes"]]
        self.assertEqual(types, ["start", "uia.wait", "uia.setValue", "uia.wait", "uia.click", "flow.end"])
        self.assertEqual(len(wf["elements"]), 2)
        self.assertEqual(len(wf["variables"]), 1)
        self.assertEqual(wf["variables"][0]["name"], "text_1")
        # A placeholder, not a plaintext recording, survives the export.
        set_val = wf["nodes"][2]["data"]["config"]
        self.assertEqual(set_val["text"], "{{text_1}}")
        self.assertTrue(set_val["failOnError"])
        self.assertEqual(set_val["elementId"], wf["nodes"][1]["data"]["config"]["elementId"])
        self.assertEqual(wf["nodes"][4]["data"]["activityType"], "uia.click")
        self.assertTrue(wf["nodes"][4]["data"]["config"]["failOnError"])
        for e in wf["elements"]:
            self.assertEqual(e["selectorType"], "desktop")
            self.assertTrue(e["desktop"]["strict"])
        # every consecutive pair linked linearly
        self.assertEqual(len(wf["edges"]), len(wf["nodes"]) - 1)
        for a, b in zip(wf["edges"], wf["edges"][1:]):
            self.assertEqual(a["target"], b["source"])

    def test_descriptors_sanitized_drops_volatile_bounds(self):
        rec = sample_recording()
        rec["steps"][0]["anchor"]["descriptor"]["window"]["bounds"] = {"x": 1, "y": 2, "width": 3, "height": 4}
        out = self.compile(rec)
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        self.assertNotIn("bounds", wf["elements"][0]["desktop"]["window"])
        for lv in wf["elements"][0]["desktop"]["path"]:
            self.assertEqual(set(lv), {"controlType", "name", "automationId", "className", "index"})

    def test_volatile_winforms_and_wpf_classnames_normalized(self):
        self.assertEqual(scriptgen._norm_cls("WindowsForms10.EDIT.app.0.3296db7_r12_ad1"), "WindowsForms10.EDIT")
        self.assertEqual(scriptgen._norm_cls("WindowsForms10.Window.8.app.0.abcd_r12_ad1"), "WindowsForms10.Window.8")
        self.assertEqual(scriptgen._norm_cls("HwndWrapper[DefaultDomain;;1234abcd]"), "HwndWrapper")
        self.assertEqual(scriptgen._norm_cls("Notepad"), "Notepad")
        rec = sample_recording()
        rec["steps"][0]["anchor"]["descriptor"]["path"][0]["className"] = "WindowsForms10.EDIT.app.0.3296db7_r12_ad1"
        rec["steps"][1]["anchor"]["descriptor"]["path"][0]["className"] = "WindowsForms10.BUTTON.app.0.3296db7_r12_ad1"
        out = self.compile(rec)
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        got = [e["desktop"]["path"][0]["className"] for e in wf["elements"]]
        self.assertEqual(got, ["WindowsForms10.EDIT", "WindowsForms10.BUTTON"])

    def test_labels_use_the_referenced_element_not_the_last_compiled_one(self):
        rec = sample_recording()
        rec["steps"][0]["anchor"]["info"]["name"] = "内容输入框"
        rec["steps"][1]["anchor"]["info"]["name"] = "保存按钮"
        rec["steps"].append({"step": 2, "action": "type", "text": "第二条", "anchor": edit_anchor()})
        rec["steps"][2]["anchor"]["info"]["name"] = "内容输入框"
        out = self.compile(rec)
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        labels = [n["data"]["label"] for n in wf["nodes"]]
        third_wait = [l for l in labels if l.startswith("等待就绪：输入框")]
        self.assertEqual(len(third_wait), 2)
        self.assertTrue(all("内容输入框" in l for l in third_wait))
        self.assertFalse(any("保存按钮" in l and "等" in l for l in labels))

    def test_parameter_privacy_with_quotes_newlines_braces_emoji(self):
        val = '她说 "你好"\n第二行 🚀 {{not_a_var}} --flag \'x\''
        out = self.compile({"id": "script-param", "steps": [{"action": "type", "text": val}]})
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        self.assertEqual(wf["variables"][0]["defaultValue"], "")
        for file in out["artifacts"].values():
            self.assertNotIn("not_a_var", Path(file).read_text(encoding="utf-8"))
        # run dry-run with a different value through the generated script (no backend needed)
        py = out["artifacts"]["replay"]
        other = "第二个 '值' 🌟\n{{nope}}"
        r = subprocess.run([sys.executable, py, "--dry-run", "--text-1=" + other],
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('"dry_run": true', r.stdout)
        self.assertNotIn("nope", r.stderr + r.stdout)
        # Dry run does not need real parameters, a desktop or even the backend.
        r2 = subprocess.run([sys.executable, py, "--dry-run"], capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=60)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertFalse(json.loads(r2.stdout)["parameters"][0]["default_set"])

    def test_replay_script_is_valid_python_with_argparse_options(self):
        out = self.compile()
        src = Path(out["artifacts"]["replay"]).read_text(encoding="utf-8")
        compile(src, "replay.py", "exec")
        self.assertIn("text_1", src)
        self.assertIn('name.replace("_", "-")', src)
        self.assertIn("--dry-run", src)
        self.assertIn("rpa_backend", src)
        self.assertIn("SCRIPT_ID", src)

    def test_coordinate_fallback_marked_fragile(self):
        rec = {"id": "s", "name": "n", "steps": [
            {"step": 0, "action": "click", "x": 500, "y": 500, "button": "left", "clicks": 1,
             "screen": [1000, 800], "px": 500, "py": 400, "anchor": None}]}
        out = self.compile(rec)
        self.assertEqual(out["fragile"][0]["kind"], "coordinate_only")
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        node = [n for n in wf["nodes"] if n["data"]["activityType"] == "desktop.mouseClick"][0]
        self.assertEqual(node["data"]["config"]["x"], 500)
        self.assertEqual(node["data"]["config"]["y"], 400)
        self.assertEqual(len(wf["elements"]), 0)

    def test_type_without_anchor_is_keyboard_and_fragile(self):
        rec = {"id": "s", "name": "n", "steps": [{"step": 0, "action": "type", "text": "hello", "anchor": None}]}
        out = self.compile(rec)
        self.assertEqual(out["fragile"][0]["kind"], "unverified_focus")
        wf = json.loads(Path(out["artifacts"]["workflow"]).read_text(encoding="utf-8"))
        self.assertIn("desktop.keyboard", [n["data"]["activityType"] for n in wf["nodes"]])

    def test_empty_recording_raises(self):
        with self.assertRaises(scriptgen.CompileError):
            scriptgen.compile_recording({"id": "x", "name": "x", "steps": []}, self.dir / "x")

    def test_password_recording_compiled_as_sensitive_required_param(self):
        rec = sample_recording()
        rec["steps"][0]["anchor"]["info"]["isPassword"] = True
        secret = rec["steps"][0]["text"]
        out = scriptgen.compile_recording(rec, self.dir / "x")
        self.assertTrue(out["ok"], out)
        sens = [p for p in out["parameters"] if p.get("sensitive")]
        self.assertTrue(sens)
        self.assertFalse(sens[0]["default_set"])
        for fn in ("recording.json", "workflow.json", "replay.py"):
            p = Path(out["dir"]) / fn
            if p.is_file():
                self.assertNotIn(secret, p.read_text(encoding="utf-8"))

    def test_unknown_action_raises(self):
        rec = {"id": "s", "name": "n", "steps": [{"step": 0, "action": "teleport"}]}
        with self.assertRaises(scriptgen.CompileError):
            scriptgen.compile_recording(rec, self.dir / "x")

    def test_weak_anchor_click_falls_back_only_if_coords_exist(self):
        rec = {"id": "s", "name": "n", "steps": [{"step": 0, "action": "press",
              "anchor": {"descriptor": {"window": {"hwnd": 1}, "path": [{"controlType": "Button", "name": "", "automationId": "", "className": "", "index": 0}]}, "info": {}}}]}
        with self.assertRaises(scriptgen.CompileError):
            scriptgen.compile_recording(rec, self.dir / "x")

    def test_recorder_session_roundtrip(self):
        paths = {"root": self.dir, "scripts": self.dir / "scripts"}
        r = script_recorder.start_session(paths, "roundtrip 脚本")
        self.assertTrue(r["ok"])
        self.assertFalse(script_recorder.start_session(paths, "dup")["ok"])
        acts = [{"action": "type", "text": "录制的文本"}]
        exec_res = {"results": [{"index": 0, "action": acts[0], "ok": True, "detail": "typed 5 chars"}],
                    "screen": [1920, 1080]}
        rec = script_recorder.append_run(paths, instruction="输入文字 录制的文本", route="fast", run_id="R1",
                                         actions=acts, exec_res=exec_res,
                                         anchors={0: {"descriptor": edit_desc(), "info": {"controlType": "Edit", "automationId": "txtContent"}}})
        self.assertEqual(rec["recorded_steps"], 1)
        st = script_recorder.status(paths)
        self.assertEqual(st["steps"], 1)
        out = script_recorder.finish_session(paths, backend_hint=str(ROOT.parent / "src-python"))
        self.assertTrue(out["ok"], out)
        self.assertTrue(Path(out["artifacts"]["workflow"]).is_file())
        self.assertTrue(Path(out["artifacts"]["replay"]).is_file())
        self.assertFalse(script_recorder.has_session(paths))
        self.assertTrue((paths["scripts"] / "index.jsonl").is_file())

    def test_recorder_skips_failed_steps_but_logs_failure(self):
        paths = {"root": self.dir, "scripts": self.dir / "scripts"}
        script_recorder.start_session(paths, "failed step")
        acts = [{"action": "click", "x": 1, "y": 2}, {"action": "type", "text": "ok"}]
        exec_res = {"results": [
            {"index": 0, "action": acts[0], "ok": False, "detail": "click failed"},
            {"index": 1, "action": acts[1], "ok": True, "detail": "typed"},
        ], "screen": [1000, 1000]}
        rec = script_recorder.append_run(paths, instruction="x", route="vision", run_id="R2",
                                         actions=acts, exec_res=exec_res, anchors={})
        self.assertEqual(rec["recorded_steps"], 1)
        self.assertEqual(rec["failures"], 1)
        sess = script_recorder.read_session(paths)
        self.assertEqual(len(sess["steps"]), 1)
        self.assertEqual(sess["steps"][0]["action"], "type")


class UiaSnapshotActionTests(unittest.TestCase):
    def snap(self):
        d1 = edit_desc(); d1["strict"] = True
        return {"window": {"hwnd": 1, "title": "T"}, "truncated": False, "elements": [
            {"num": 1, "controlType": "Edit", "name": "内容", "automationId": "txtContent",
             "patterns": ["Value"], "isPassword": False, "descriptor": d1},
            {"num": 2, "controlType": "Edit", "name": "密码", "automationId": "txtPassword",
             "patterns": ["Value"], "isPassword": True,
             "descriptor": {"window": {"hwnd": 1, "title": "T"}, "path": [{"controlType": "Edit", "name": "密码", "automationId": "txtPassword", "className": "", "index": 2}], "strict": True}},
        ]}

    def test_press_and_settext_only_reference_snapshot_numbers(self):
        snap = self.snap()
        a = actions.validate_action({"action": "press", "target": 1}, {}, snap)
        self.assertEqual(a["target"], 1)
        self.assertTrue(a["element"]["strict"])
        b = actions.validate_action({"action": "settext", "target": "#1", "text": "hi"}, {}, snap)
        self.assertEqual(b["text"], "hi")
        c = actions.validate_action({"action": "settext", "target": 2, "text": "secret"}, {}, snap)
        self.assertTrue(c.get("sensitive"))
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "press", "target": 99}, {}, snap)
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "press", "target": 1}, {}, None)

    def test_parse_plan_with_snapshot_resolves_descriptor(self):
        raw = json.dumps({"say": "写内容", "actions": [
            {"action": "settext", "target": 1, "text": "new"}, {"action": "press", "target": 1}]}, ensure_ascii=False)
        say, acts = actions.parse_plan_text(raw, {}, self.snap())
        self.assertEqual([a["action"] for a in acts], ["settext", "press"])
        self.assertEqual(acts[0]["element"]["path"][-1]["automationId"], "txtContent")

    def test_prompt_text_is_bounded_and_flags_password_field(self):
        txt = uia_snapshot.prompt_text(self.snap())
        self.assertIn("#1 Edit「内容」", txt)
        self.assertIn("id=txtContent", txt)
        self.assertIn("密码框", txt)
        self.assertNotIn("password-value", txt)
        long_snap = {"elements": [{"num": i, "controlType": "Button", "name": "x" * 60, "automationId": ""} for i in range(1, 200)]}
        self.assertLessEqual(len(uia_snapshot.prompt_text(long_snap)), 5000)


if __name__ == "__main__":
    unittest.main(verbosity=2)
