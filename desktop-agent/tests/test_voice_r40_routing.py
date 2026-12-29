"""No live mouse, screen, UIA, OCR or network. Synthetic route/result checks."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import physical_target
import wechat_probe
import wechat_session as wx


class NamedSessionNoFallback(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = config.default_config()
        self.cfg.update(data_dir=self.temp, uia_snapshot=False)
        self.cfg["safety"]["pointer_mode"] = "physical_direct"
        self.ag = agent.DesktopAgent(self.cfg)
        self.ag.stop.check = Mock(return_value=False)
        self.enterContext(patch.object(agent, "correct_transcript", side_effect=AssertionError("no cloud")))
        self.enterContext(patch.object(agent, "ask_vision", side_effect=AssertionError("no model")))
        self.capture = Mock(side_effect=AssertionError("no screen"))
        self.ag.capture_screen = self.capture
        self.enterContext(patch.object(actions, "_backend", side_effect=AssertionError("no input")))
        self.bind = self.enterContext(patch.object(wx, "bind_target", return_value=(None, "语音助手后方没有可核实的微信主窗口。")))

    def test_parsed_session_bind_failure_never_goes_to_generic_vision(self):
        for text in ("帮我点开左边的那个软件测试群，看到没有", "你好，帮我点击周报", "点开左侧的软件测试群"):
            with self.subTest(text=text):
                r = self.ag.run(text)
                self.assertFalse(r["ok"], r)
                self.assertEqual(r["route"], "fast")
                self.assertEqual(r["error_code"], "E_WECHAT_FOREGROUND")
                self.assertEqual(r["executed"], 0)
                self.assertEqual(r["actions"], [])
                self.assertIn("微信主窗口", r["say"])
                self.bind.assert_called()
        self.capture.assert_not_called()

    def test_missing_name_asks_without_binding(self):
        r = self.ag.run("帮我点击左边的那个")
        self.assertEqual(r["route"], "fast")
        self.assertEqual(r["actions"], [])
        self.bind.assert_not_called()
        self.capture.assert_not_called()

    def test_dry_run_does_not_bind_or_touch_anything(self):
        r = self.ag.run("帮我点开左边的那个软件测试群", dry_run=True)
        self.assertTrue(r["dry_run"])
        self.assertEqual(r["actions"], [{"action": "wechat_session", "name": "软件测试群"}])
        self.bind.assert_not_called()
        self.capture.assert_not_called()


class ReadOnlyProbeCommand(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg = config.default_config()
        self.cfg["data_dir"] = self.temp
        self.ag = agent.DesktopAgent(self.cfg)
        self.ag.stop.check = Mock(return_value=False)
        self.enterContext(patch.object(agent, "correct_transcript", side_effect=AssertionError("no cloud")))
        self.enterContext(patch.object(agent, "ask_vision", side_effect=AssertionError("no model")))
        self.ag.capture_screen = Mock(side_effect=AssertionError("no screen"))
        self.enterContext(patch.object(actions, "_backend", side_effect=AssertionError("no input")))

    def test_local_command_reports_structure_and_never_loads_screen(self):
        self.enterContext(patch.object(wechat_probe, "diagnose", return_value={
            "ok": True, "code": "WX_UIA", "method": "uia", "detail": wechat_probe._DETAIL["WX_UIA"]}))
        for text in ("检测微信", "检查微信"):
            r = self.ag.run(text)
            self.assertTrue(r["ok"], r)
            self.assertTrue(r["local_diagnostic"])
            self.assertEqual(r["route"], "fast")
            self.assertEqual(r["actions"], [])
            self.assertFalse(r["screenshot_taken"])
            self.assertEqual(r["say"], wechat_probe._DETAIL["WX_UIA"])

    def test_failure_is_honest_and_never_claims_switch(self):
        self.enterContext(patch.object(wechat_probe, "diagnose", return_value={
            "ok": False, "code": "WX_LAYOUT", "method": "layout",
            "detail": wechat_probe._DETAIL["WX_LAYOUT"]}))
        r = self.ag.run("检测微信")
        self.assertFalse(r["ok"])
        self.assertEqual(r["actions"], [])
        self.assertEqual(r["error_code"], "E_WX_LAYOUT")
        self.assertIn("未测试切换", r["say"])
        self.assertNotIn("已验证可切换", r["say"])


if __name__ == "__main__":
    unittest.main()
