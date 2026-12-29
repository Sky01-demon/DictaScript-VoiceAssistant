#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Non-UI tests for webui recording API / global-hotkey callback wiring."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import webui  # noqa: E402


class WebUiScriptApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="webui-script-api-")
        cfg = config.default_config()
        cfg["data_dir"] = str(Path(self.tmp.name) / "data")
        cfg.pop("config_path", None)
        self.api = webui.DesktopWebApi(cfg)

    def tearDown(self):
        self.tmp.cleanup()

    def test_whitelist_exposes_script_methods(self):
        exposed = set(dir(self.api))
        for name in ("script_record_start", "script_record_stop", "script_record_status", "script_record_discard", "set_voice_route"):
            self.assertIn(name, exposed)

    def test_record_start_status_discard_flow_non_ui(self):
        r = self.api.script_record_start("api-test")
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["state"]["script_recording"]["active"])
        st = self.api.script_record_status()
        self.assertTrue(st["script"]["active"])
        # stop detaches the session immediately and compiles in background;
        # zero-step failure must not leave the active recording slot stuck.
        r2 = self.api.script_record_stop()
        self.assertTrue(r2["ok"])
        self.assertTrue(r2.get("pending"))
        deadline = time.time() + 3.0
        state = r2["state"]
        while time.time() < deadline:
            state = self.api.get_state()
            if not state.get("script_generating") and state.get("status_kind") == "error":
                break
            time.sleep(0.02)
        self.assertIn("没有任何可执行步骤", state["status"])
        self.assertIn("之前已执行的动作不受影响", state["status"])
        self.assertEqual(state["status_kind"], "error")
        self.assertFalse(state["script_recording"]["active"])
        self.assertFalse(self.api.script_record_status()["script"]["active"])
        r3 = self.api.script_record_discard()
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["state"]["script_recording"]["active"])
        # after a failed stop the user can immediately start again; duplicate active start refused
        self.assertTrue(self.api.script_record_start("a")["ok"])
        self.assertFalse(self.api.script_record_start("b")["ok"])
        self.api.script_record_discard()

    def test_hotkey_toggle_respects_voice_enabled_without_recording(self):
        self.api.cfg["voice"]["enabled"] = False
        r = self.api.hotkey_toggle_voice()
        self.assertFalse(r["ok"])
        self.assertIn("语音输入已关闭", r.get("error", ""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
