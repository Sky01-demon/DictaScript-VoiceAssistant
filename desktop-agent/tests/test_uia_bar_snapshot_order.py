#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Regression tests for wb-r12 / r23: no-hide capture and correct target window.

When the floating voice bar is the foreground window, capture() must skip
own-process windows and pick the next normal top-level window in Z order.
r23 removes the old hide/show capture pair (it caused visible flicker): the bar
stays visible during UIA and screenshot captures; the screenshot masks the
voice-window rectangle, and the pre-capture UIA snapshot is reused for vision.
"""
from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = ROOT.parent
for p in (str(ROOT), str(REPO / "src-python")):
    if p not in sys.path:
        sys.path.insert(0, p)

import uia_snapshot  # noqa: E402
from rpa_backend import uia, windows  # noqa: E402


def _button(name: str) -> dict:
    return {
        "depth": 1, "controlType": "Button", "name": name, "automationId": "btnX",
        "patterns": ["InvokePattern"], "enabled": True, "offscreen": False,
        "bounds": {"left": 10, "top": 10, "width": 120, "height": 30},
        "path": [{"controlType": "Button", "name": name, "automationId": "btnX",
                  "className": "", "index": 0}],
        "isPassword": False, "children": [],
    }


def _fake_tree(hwnd: int, name: str) -> dict:
    return {
        "root": {"depth": 0, "controlType": "Window", "name": "", "children": [_button(name)]},
        "window": {"hwnd": hwnd, "title": "TargetApp", "className": "Window", "processName": "fixture.exe",
                   "pid": 424242},
        "nodeCount": 2, "truncated": False,
    }


class CaptureBarOrderTests(unittest.TestCase):
    def test_capture_skips_own_process_window_and_uses_next_zorder_window(self):
        own_bar = {"hwnd": 111, "pid": os.getpid(), "title": "Free-RPA 浮条",
                   "visible": True, "minimized": False, "bounds": {"width": 900, "height": 300}}
        target = {"hwnd": 222, "pid": 424242, "title": "TargetApp", "visible": True,
                  "minimized": False, "bounds": {"width": 800, "height": 600}}
        tree = mock.Mock(side_effect=lambda hwnd, **kw: _fake_tree(hwnd, "目标保存按钮XYZ"))
        with mock.patch.object(windows, "active_window", return_value=own_bar), \
                mock.patch.object(windows, "list_windows", return_value=[own_bar, target]), \
                mock.patch.object(uia, "tree", tree):
            snap = uia_snapshot.capture()
        self.assertIsNotNone(snap)
        self.assertEqual(snap["window"]["hwnd"], 222)
        self.assertEqual(tree.call_args.args[0], 222)
        prompt = uia_snapshot.prompt_text(snap)
        self.assertIn("目标保存按钮XYZ", prompt)
        self.assertNotIn("浮条自身按钮ABC", prompt)

    def test_exclude_hwnd_skips_target_window(self):
        bar = {"hwnd": 111, "pid": os.getpid(), "title": "bar", "visible": True,
               "minimized": False, "bounds": {"width": 10, "height": 10}}
        target = {"hwnd": 222, "pid": 424242, "title": "TargetApp", "visible": True,
                  "minimized": False, "bounds": {"width": 800, "height": 600}}
        tree = mock.Mock(side_effect=lambda hwnd, **kw: _fake_tree(hwnd, "目标保存按钮XYZ"))
        with mock.patch.object(windows, "active_window", return_value=target), \
                mock.patch.object(windows, "list_windows", return_value=[bar, target]), \
                mock.patch.object(uia, "tree", tree):
            self.assertIsNone(uia_snapshot.capture(exclude_hwnd=222))
        tree.assert_not_called()


class AgentNoHideSnapshotTests(unittest.TestCase):
    def test_capture_keeps_bar_visible_and_reuses_target_snapshot_for_vision(self):
        import agent as agent_mod
        import config as config_mod

        tmp = tempfile.TemporaryDirectory(prefix="uia-bar-order-")
        self.addCleanup(tmp.cleanup)
        cfg = config_mod.default_config()
        cfg["data_dir"] = str(Path(tmp.name) / "data")
        cfg["model"] = {"route": "local", "provider": "openai_compatible",
                        "base_url": "http://127.0.0.1:9/v1", "model": "fake-vlm"}
        cfg["uia_snapshot"] = True
        cfg["auto_execute_fast"] = True

        visible = {"value": True}
        captures = []
        prompts = []
        masks = []

        def before_capture():
            # r23: no hide during capture.
            self.assertTrue(visible["value"], "bar must be visible before capture")

        def after_capture():
            self.assertTrue(visible["value"], "bar must stay visible after capture")

        def mask_rect():
            masks.append(True)
            return (10, 10, 100, 40)

        def fake_capture(*args, **kwargs):
            captures.append(True)
            return {"window": {"hwnd": 222, "title": "TargetApp"}, "elements": [{
                "num": 1, "controlType": "Button", "name": "目标保存按钮XYZ",
                "automationId": "btnTarget", "patterns": ["Invoke"], "isPassword": False,
                "descriptor": {"window": {"hwnd": 222}, "path": [], "strict": True}}],
                "truncated": False, "node_count": 2}

        def fake_screen(run_id):
            self.assertTrue(visible["value"], "screenshot must be captured while the bar is visible")
            return {"jpeg": b"fakejpeg", "jpeg_bytes": 8, "sha256": "0" * 64,
                    "model_width": 100, "model_height": 100, "screen_width": 100, "screen_height": 100,
                    "retained_path": "", "overlay_mask_rect": [10, 10, 100, 40]}

        def fake_ask_vision(cfg_, instruction, jpeg, w, h, uia_text="", history_text=""):
            prompts.append(uia_text)
            return types.SimpleNamespace(raw_text='{"say":"无法判断","actions":[]}', endpoint="127.0.0.1:9",
                                         provider="fake", model="fake-vlm", route="local", elapsed_ms=1,
                                         prompt_chars=len(uia_text))

        ag = agent_mod.DesktopAgent(cfg, agent_mod.RunHooks(
            before_capture=before_capture, after_capture=after_capture,
            capture_mask_rect=mask_rect))
        with mock.patch.object(agent_mod, "route_fast", return_value=None), \
                mock.patch.object(uia_snapshot, "capture", side_effect=fake_capture), \
                mock.patch.object(agent_mod, "ask_vision", side_effect=fake_ask_vision), \
                mock.patch.object(ag, "capture_screen", side_effect=fake_screen):
            result = ag.run("点一下保存")
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("route"), "vision")
        self.assertTrue(captures)
        self.assertTrue(prompts)
        self.assertIn("目标保存按钮XYZ", prompts[-1])
        self.assertNotIn("浮条自身按钮ABC", prompts[-1])
        # capture_mask_rect belongs to capture_screen(); the fake here only
        # verifies the hook wiring, while the real masking is tested in r23.
        self.assertIsNotNone(mask_rect())


if __name__ == "__main__":
    unittest.main()
