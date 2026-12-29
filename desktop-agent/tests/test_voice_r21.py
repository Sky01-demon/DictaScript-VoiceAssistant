#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r21: compact one-line window mode + pointer-drag geometry APIs."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import webui  # noqa: E402


class CompactAndDragApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="voice-r21-")
        self.addCleanup(self.tmp.cleanup)
        cfg = config.default_config()
        cfg["data_dir"] = str(Path(self.tmp.name) / "data")
        cfg.pop("config_path", None)
        self.api = webui.DesktopWebApi(cfg)

    def test_compact_state_roundtrip_and_whitelist(self):
        exposed = set(dir(self.api))
        for name in ("drag_start", "drag_move", "drag_end", "set_compact"):
            self.assertIn(name, exposed)
        self.assertFalse(self.api.get_state()["compact"])
        r = self.api.set_compact(True)
        self.assertTrue(r["ok"])
        self.assertTrue(r["state"]["compact"])
        self.assertTrue(self.api.get_state()["compact"])
        self.assertFalse(self.api.set_compact(False)["state"]["compact"])

    def test_drag_uses_actual_cursor_delta(self):
        calls = []

        def fake_geo(x, y, w, h, **kwargs):
            calls.append((x, y, w, h))

        with mock.patch.object(self.api, "_resolve_hwnd", return_value=42), \
                mock.patch.object(self.api, "_rect", return_value=(100, 200, 500, 300)), \
                mock.patch.object(webui, "_cursor_pos", side_effect=[(300, 400), (330, 430)]), \
                mock.patch.object(webui, "_virtual_screen_rect", return_value=(0, 0, 1920, 1080)), \
                mock.patch.object(webui, "_left_button_down", return_value=True), \
                mock.patch.object(self.api, "_set_geometry", side_effect=fake_geo):
            r0 = self.api.drag_start()
            r1 = self.api.drag_move()
            r2 = self.api.drag_end()
        self.assertTrue(r0["ok"])
        self.assertTrue(r1["ok"])
        self.assertEqual(calls, [(130, 230, 500, 300)])
        self.assertTrue(r2["ok"])
        self.assertFalse(self.api.drag_move()["ok"])

    def test_drag_is_clamped_to_screen(self):
        calls = []
        with mock.patch.object(self.api, "_resolve_hwnd", return_value=42), \
                mock.patch.object(self.api, "_rect", return_value=(100, 200, 500, 300)), \
                mock.patch.object(webui, "_cursor_pos", side_effect=[(300, 400), (5000, 5000)]), \
                mock.patch.object(webui, "_virtual_screen_rect", return_value=(0, 0, 1920, 1080)), \
                mock.patch.object(webui, "_left_button_down", return_value=True), \
                mock.patch.object(self.api, "_set_geometry", side_effect=lambda *a, **k: calls.append(a)):
            self.api.drag_start()
            r = self.api.drag_move()
        self.assertTrue(r["ok"])
        self.assertEqual(calls[0][:2], (1840, 1048))  # keep 80x32 drag handle visible in virtual screen

    def test_drag_ghost_guard_when_left_button_released(self):
        with mock.patch.object(self.api, "_resolve_hwnd", return_value=42), \
                mock.patch.object(self.api, "_rect", return_value=(100, 200, 500, 300)), \
                mock.patch.object(webui, "_cursor_pos", return_value=(300, 400)), \
                mock.patch.object(webui, "_left_button_down", return_value=False):
            self.assertTrue(self.api.drag_start()["ok"])
            r = self.api.drag_move()
            r2 = self.api.drag_move()
        self.assertFalse(r["ok"])
        self.assertTrue(r.get("ended"))
        self.assertFalse(r2["ok"])

    def test_compact_resize_keeps_top_edge_and_dragged_x(self):
        with mock.patch.object(self.api, "_resolve_hwnd", return_value=42), \
                mock.patch.object(self.api, "_rect", return_value=(700, 600, 500, 300)), \
                mock.patch.object(webui, "_virtual_screen_rect", return_value=(-1920, 0, 3840, 1080)), \
                mock.patch.object(self.api, "_set_geometry") as geo:
            r = self.api.resize_height(50, 1.0, "top")
        self.assertTrue(r["ok"])
        self.assertEqual(geo.call_args.args[:4], (700, 600, 500, 50))

    def test_resize_allows_one_line_height(self):
        with mock.patch.object(self.api, "_resolve_hwnd", return_value=42), \
                mock.patch.object(self.api, "_rect", return_value=(100, 200, 600, 300)), \
                mock.patch.object(webui, "_screen_size", return_value=(1920, 1080)), \
                mock.patch.object(self.api, "_set_geometry") as geo:
            r = self.api.resize_height(50, 1.0)
        self.assertTrue(r["ok"])
        self.assertEqual(r["h"], 50)
        self.assertEqual(geo.call_args.args[3], 50)


if __name__ == "__main__":
    unittest.main(verbosity=2)
