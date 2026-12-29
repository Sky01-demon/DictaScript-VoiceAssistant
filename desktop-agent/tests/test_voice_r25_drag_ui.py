#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r25: held mouse drag / window transform / canvas real stroke + snap & mini API."""
from __future__ import annotations

import copy
import ctypes
import json
import subprocess
import sys
import tempfile
import time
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

import actions  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import router  # noqa: E402
import safety_gate  # noqa: E402
import script_recorder  # noqa: E402
import scriptgen  # noqa: E402
import webui  # noqa: E402
from rpa_backend import desktop_ops  # noqa: E402


class DragWindowActionTests(unittest.TestCase):
    def test_drag_endpoint_defaults_and_aliases(self):
        a = actions.validate_action({"action": "drag", "x": 200, "y": 300, "to_x": 600, "to_y": 700,
                                     "duration_ms": 99999, "hold_ms": -5, "button": "right"}, {})
        self.assertEqual((a["x"], a["y"], a["x2"], a["y2"]), (200.0, 300.0, 600.0, 700.0))
        self.assertEqual(a["duration"], 15000)
        self.assertEqual(a["hold_ms"], 0)
        self.assertEqual(a["button"], "right")
        b = actions.validate_action({"action": "drag", "x": 1, "y": 2, "x2": 3, "y2": 4, "duration": 1}, {})
        self.assertEqual(b["duration"], 50)
        self.assertEqual(b["hold_ms"], 80)
        self.assertEqual(b["button"], "left")

    def test_drag_points_validation_and_cap(self):
        a = actions.validate_action({"action": "drag", "x": 10, "y": 20,
                                     "points": [[100, 200], [300, 400]]}, {})
        self.assertEqual(a["x2"], 300.0)
        self.assertEqual(a["y2"], 400.0)
        self.assertEqual(len(a["points"]), 2)
        with self.assertRaises(actions.ActionPlanError) as cm:
            actions.validate_action({"action": "drag", "x": 0, "y": 0,
                                     "points": [[1, 1]] * 401}, {})
        self.assertIn("400", str(cm.exception))
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "drag", "x": 0, "y": 0, "points": [[1, 2, 3]]}, {})
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "drag", "x": 0, "y": 0}, {})
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "drag", "x": 0, "y": 0, "x2": 1001, "y2": 3}, {})

    def test_window_transform_validation(self):
        a = actions.validate_action({"action": "window_transform", "title": " Notepad ", "dx": 12, "dw": -100,
                                     "width": 800}, {})
        self.assertEqual(a["title"], "Notepad")
        self.assertEqual((a["dx"], a["dw"], a["width"]), (12, -100, 800))
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "window_transform"}, {})
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "window_transform", "width": 50}, {})
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "window_transform", "dx": 9999}, {})

    def test_prompt_describe_and_allowlist_expose_new_actions(self):
        for name in ("drag", "window_transform"):
            self.assertIn(name, actions.ALLOWED_ACTIONS)
        prompt = model_client.SYSTEM_PROMPT
        self.assertIn('"action":"drag"', prompt)
        self.assertIn('"action":"window_transform"', prompt)
        self.assertIn("draw", prompt)
        d = actions.describe_action(actions.validate_action(
            {"action": "drag", "x": 100, "y": 200, "points": [[110, 210]] * 16}, {}))
        self.assertIn("拖", d)
        self.assertIn("16", d)
        self.assertIn("窗口", actions.describe_action(
            actions.validate_action({"action": "window_transform", "dx": 120}, {})))


class SafetyRouterTests(unittest.TestCase):
    def test_config_defaults_and_legacy_migration(self):
        c = config.default_config()
        self.assertTrue(c["ui"]["edge_snap"])
        self.assertFalse(c["ui"]["edge_auto_hide"])
        self.assertIn("drag", c["safety"]["allowed_actions"])
        self.assertIn("window_transform", c["safety"]["allowed_actions"])
        with tempfile.TemporaryDirectory() as td:
            c["data_dir"] = td
            c["safety"]["allowed_actions"] = ["click", "move", "scroll", "type", "key", "hotkey",
                                               "open", "open_url", "wait", "ask", "done"]
            p = config.save_config(c, Path(td) / "cfg.json")
            loaded = config.load_config(p)
            self.assertIn("drag", loaded["safety"]["allowed_actions"])
            self.assertIn("window_transform", loaded["safety"]["allowed_actions"])

    def test_safety_gate_drag_coordinate_and_risk_labels(self):
        self.assertIn("drag", safety_gate._SIDE_EFFECT)
        self.assertIn("window_transform", safety_gate._SIDE_EFFECT)
        bare = {"action": "drag", "x": 1, "y": 2, "x2": 3, "y2": 4}
        cats, _ = safety_gate.classify("拖一下", [bare])
        self.assertIn("coordinate_click", cats)
        risky = dict(bare, target_label="文件", to_label="删除按钮")
        cats2, reasons2 = safety_gate.classify("拖动文件到删除按钮", [risky])
        self.assertIn("delete", cats2)
        self.assertTrue(any("删除" in r for r in reasons2))
        pay = dict(bare, target_label="文件", to_label="支付按钮")
        cats3, _ = safety_gate.classify("拖动文件到支付按钮", [pay])
        self.assertIn("payment", cats3)

    def test_router_canvas_curves_and_window_transform(self):
        cfg = config.default_config()
        for phrase in ("在画布上画个圆", "用鼠标画一个圆", "在画图软件里画圆", "在画布里画一个椭圆",
                       "在画布上画个爱心", "在画布上画一条线", "在画布上画横线", "用鼠标画竖线"):
            r = router.route_fast(phrase, cfg)
            self.assertIsNotNone(r, phrase)
            self.assertEqual(r["route"], "fast")
            drag = [a for a in r["actions"] if a.get("action") == "drag"]
            self.assertEqual(len(drag), 1, phrase)
            self.assertGreaterEqual(len(drag[0].get("points") or []), 16, phrase)
            self.assertLessEqual(len(drag[0].get("points") or []), 64, phrase)
            self.assertGreaterEqual(drag[0].get("duration", 0), 1200)
            actions.validate_action(drag[0], cfg)
        # Plain decorative flower stays the transparent overlay draw (not real drag).
        plain = router.route_fast("画一朵花", cfg) or {}
        self.assertTrue(any(a.get("action") == "draw" for a in plain.get("actions") or []))
        for phrase in ("把窗口放大一点", "放大窗口一点", "把窗口拉大一点", "把窗口缩小一点"):
            r = router.route_fast(phrase, cfg) or {}
            wf = [a for a in r.get("actions") or [] if a.get("action") == "window_transform"]
            self.assertTrue(wf, phrase)
            self.assertTrue(wf[0].get("dw"), phrase)
        for phrase, sign in (("把窗口往右移一点", 1), ("把窗口往左移一点", -1),
                             ("把窗口往下移一点", 1), ("把窗口往上移一点", -1)):
            r = router.route_fast(phrase, cfg) or {}
            wf = [a for a in r.get("actions") or [] if a.get("action") == "window_transform"]
            self.assertTrue(wf, phrase)
            if "右" in phrase or "左" in phrase:
                self.assertEqual(wf[0].get("dx"), sign * 120)
                self.assertEqual(wf[0].get("dy"), 0)
            else:
                self.assertEqual(wf[0].get("dy"), sign * 120)
        mx = router.route_fast("最大化窗口", cfg) or {}
        self.assertTrue(any(a.get("action") == "hotkey" for a in mx.get("actions") or []))


class DragOpsTests(unittest.TestCase):
    def test_drag_event_order_interpolation_and_finally(self):
        events = []

        def move(x, y):
            events.append(("move", int(x), int(y)))

        def down(button="left"):
            events.append(("down", button))

        def up(button="left"):
            events.append(("up", button))

        pts = [[200 + i * 10, 200 + i * 5] for i in range(12)]
        with mock.patch.object(desktop_ops, "mouse_move_to", side_effect=move), \
                mock.patch.object(desktop_ops, "mouse_down", side_effect=down), \
                mock.patch.object(desktop_ops, "mouse_up", side_effect=up):
            r = desktop_ops.drag(100, 100, duration_ms=250, hold_ms=0, points=pts)
        self.assertTrue(r["success"], r)
        self.assertTrue(r["released"])
        self.assertEqual(r["stopped"], False)
        self.assertGreaterEqual(r["moved_steps"], 20)
        downs = [e for e in events if e[0] == "down"]
        ups = [e for e in events if e[0] == "up"]
        self.assertEqual(len(downs), 1)
        self.assertEqual(len(ups), 1)
        self.assertLess(events.index(downs[0]), events.index(ups[0]))
        self.assertGreaterEqual(sum(1 for e in events if e[0] == "move"), 20)

    def test_drag_mouse_up_exactly_once_on_move_exception_and_stop(self):
        events = []
        state = {"n": 0}

        def move(x, y):
            state["n"] += 1
            events.append(("move", int(x), int(y)))
            if state["n"] == 4:
                raise RuntimeError("injected")

        with mock.patch.object(desktop_ops, "mouse_move_to", side_effect=move), \
                mock.patch.object(desktop_ops, "mouse_down", side_effect=lambda *a, **k: events.append(("down", "left"))), \
                mock.patch.object(desktop_ops, "mouse_up", side_effect=lambda *a, **k: events.append(("up", "left"))):
            r = desktop_ops.drag(100, 100, x2=300, y2=200, duration_ms=250, hold_ms=0)
        self.assertFalse(r["success"])
        self.assertTrue(r["released"])
        self.assertEqual(sum(1 for e in events if e[0] == "up"), 1)

        events.clear()
        state["n"] = 0

        def stop_after_three():
            return state["n"] >= 3

        with mock.patch.object(desktop_ops, "mouse_move_to", side_effect=move), \
                mock.patch.object(desktop_ops, "mouse_down", side_effect=lambda *a, **k: events.append(("down", "left"))), \
                mock.patch.object(desktop_ops, "mouse_up", side_effect=lambda *a, **k: events.append(("up", "left"))):
            r2 = desktop_ops.drag(100, 100, x2=500, y2=300, duration_ms=250, hold_ms=0,
                                  should_stop=stop_after_three)
        self.assertFalse(r2["success"])
        self.assertTrue(r2["stopped"])
        self.assertTrue(r2["released"])
        self.assertEqual(sum(1 for e in events if e[0] == "up"), 1)

    def test_script_recorder_and_scriptgen_drag_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            paths = {"root": str(Path(td) / "data"), "audit": str(Path(td) / "data" / "audit.jsonl")}
            Path(paths["root"]).mkdir(parents=True, exist_ok=True)
            script_recorder.start_session(paths, "r25-drag-rec")
            a = {"action": "drag", "x": 200, "y": 200, "x2": 500, "y2": 600,
                 "duration": 500, "points": [[300, 300], [500, 600]]}
            exec_res = {"results": [{"index": 0, "action": a, "ok": True, "detail": "dragged",
                                      "screen_x": 384, "screen_y": 216, "to_screen_x": 960, "to_screen_y": 648}],
                        "executed": 1, "attempted": 1, "cancelled": False, "screen": [1920, 1080]}
            script_recorder.append_run(paths, instruction="拖拽测试", route="fast", run_id="r1",
                                       actions=[a], exec_res=exec_res)
            sess = script_recorder.read_session(paths) or {}
            steps = sess.get("steps") or []
            self.assertTrue(steps, "drag 没有被录制")
            self.assertEqual(steps[0].get("action"), "drag")
            self.assertEqual((steps[0].get("px"), steps[0].get("to_px")), (384, 960))
            self.assertEqual(len(steps[0].get("points_px") or []), 2)
            out = Path(td) / "compiled"
            rec = {"id": "r25-drag-1", "name": "拖拽脚本", "steps": steps}
            scriptgen.compile_recording(rec, str(out), title="拖拽脚本")
            replay = next(Path(td).rglob("replay.py"))
            wf = next(Path(td).rglob("workflow.json"))
            wfj = json.loads(wf.read_text(encoding="utf-8"))
            self.assertTrue(any(n.get("data", {}).get("activityType") == "desktop.mouseDrag"
                                for n in wfj.get("nodes") or []))
            self.assertIn("mouse_drag", replay.read_text(encoding="utf-8"))
            p_dry = subprocess.run([sys.executable, str(replay), "--dry-run"], capture_output=True,
                                   text=True, encoding="utf-8", timeout=30)
            self.assertEqual(p_dry.returncode, 0, p_dry.stderr[-300:])


class SnapMiniTests(unittest.TestCase):
    def _api(self, td, rect):
        c = config.default_config()
        c["data_dir"] = td
        c["config_path"] = str(Path(td) / "cfg.json")
        api = webui.DesktopWebApi(c, c["config_path"])
        sim = {"rect": list(rect), "calls": []}
        api.hwnd = 123
        api._resolve_hwnd = lambda: 123
        api._rect = lambda: tuple(sim["rect"])
        def fake_set(x, y, w, h, **kw):
            sim["calls"].append((int(x), int(y), int(w), int(h)))
            sim["rect"] = [int(x), int(y), int(w), int(h)]
        api._set_geometry = fake_set
        return api, sim

    def test_edge_snap_work_area_and_non_edge_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            api, sim = self._api(td, [300, 250, 500, 240])
            with mock.patch.object(webui, "_work_area_for_hwnd", return_value=(0, 0, 1920, 1020)):
                for i, rect, edge in ((0, [12, 250, 500, 240], lambda r: r[0] == 0),
                                      (1, [1920 - 500 - 20, 250, 500, 240], lambda r: r[0] + r[2] == 1920),
                                      (2, [300, 15, 500, 240], lambda r: r[1] == 0),
                                      (3, [300, 1020 - 240 - 20, 500, 240], lambda r: r[1] + r[3] == 1020)):
                    sim["rect"] = list(rect); sim["calls"].clear()
                    out = api._snap_window_to_edges()
                    self.assertTrue(out.get("snapped"), (i, out))
                    self.assertTrue(edge(sim["rect"]), (i, sim["rect"]))
                sim["rect"] = [300, 250, 500, 240]; sim["calls"].clear()
                out = api._snap_window_to_edges()
                self.assertFalse(out.get("snapped"))
                self.assertEqual(sim["calls"], [])
                self.assertEqual(sim["rect"], [300, 250, 500, 240])

    def test_mini_size_and_exact_restore(self):
        with tempfile.TemporaryDirectory() as td:
            rect = [350, 900, 520, 240]
            api, sim = self._api(td, rect)
            with mock.patch.object(webui, "_work_area_for_hwnd", return_value=(0, 0, 1920, 1020)):
                r = api.set_mini(True)
            self.assertTrue(r["ok"])
            self.assertTrue(api.get_state()["mini"])
            mini_rect = tuple(sim["rect"])
            self.assertGreaterEqual(mini_rect[2], 30); self.assertLessEqual(mini_rect[2], 110)
            self.assertGreaterEqual(mini_rect[3], 30); self.assertLessEqual(mini_rect[3], 110)
            self.assertTrue(0 <= mini_rect[0] and mini_rect[0] + mini_rect[2] <= 1920)
            self.assertTrue(0 <= mini_rect[1] and mini_rect[1] + mini_rect[3] <= 1020)
            with mock.patch.object(webui, "_work_area_for_hwnd", return_value=(0, 0, 1920, 1020)):
                r2 = api.set_mini(False)
            self.assertTrue(r2["ok"])
            self.assertFalse(api.get_state()["mini"])
            self.assertEqual(sim["rect"], rect)

    def test_voice_mini_phrases_are_local_zero_model_and_api_whitelisted(self):
        with tempfile.TemporaryDirectory() as td:
            api, sim = self._api(td, [300, 250, 500, 240])
            exposed = set(dir(api))
            self.assertIn("set_mini", exposed)
            self.assertIn("set_edge_auto_hide", exposed)
            with mock.patch.object(webui, "_work_area_for_hwnd", return_value=(0, 0, 1920, 1020)), \
                    mock.patch.object(api.agent, "run") as agent_run:
                r = api.submit("缩成小窗")
                self.assertTrue(r["ok"])
                self.assertEqual(r.get("route"), "fast")
                self.assertTrue(api.get_state()["mini"])
                self.assertFalse(api.get_state()["busy"])
                agent_run.assert_not_called()
                r2 = api.submit("展开小窗")
                self.assertTrue(r2["ok"])
                self.assertEqual(r2.get("route"), "fast")
                self.assertFalse(api.get_state()["mini"])
                agent_run.assert_not_called()
            self.assertEqual(api.cfg["ui"]["edge_snap"], True)
            off = api.submit("关闭边缘吸附")
            self.assertTrue(off["ok"])
            self.assertFalse(api.cfg["ui"]["edge_snap"])
            on = api.submit("开启边缘吸附")
            self.assertTrue(on["ok"])
            self.assertTrue(api.cfg["ui"]["edge_snap"])
            rr = api.set_edge_auto_hide(False)
            self.assertTrue(rr["ok"])
            self.assertFalse(api.cfg["ui"]["edge_auto_hide"])

    def test_edge_auto_hide_tick_restores_on_hover_and_never_during_busy(self):
        with tempfile.TemporaryDirectory() as td:
            api, sim = self._api(td, [0, 250, 500, 240])
            api.cfg["ui"]["edge_auto_hide"] = True
            api._edge_hide_last_activity = time.time() - 10
            with mock.patch.object(webui, "_work_area_for_hwnd", return_value=(0, 0, 1920, 1020)), \
                    mock.patch.object(webui, "_cursor_pos", return_value=(1000, 500)), \
                    mock.patch.object(webui.user32, "IsWindowVisible", return_value=True):
                api._edge_auto_hide_tick()
                self.assertTrue(api.get_state()["edge_hidden"])
                self.assertEqual(sim["rect"], [16 - 500, 250, 500, 240])
                # Busy/recording/confirmation must always bring it fully back.
                api.state["busy"] = True
                api._edge_auto_hide_tick()
                self.assertFalse(api.get_state()["edge_hidden"])
                self.assertEqual(sim["rect"], [0, 250, 500, 240])
                api.state["busy"] = False
                api._edge_hide_last_activity = time.time() - 10
                api._edge_auto_hide_tick()
                self.assertTrue(api.get_state()["edge_hidden"])
                with mock.patch.object(webui, "_cursor_pos", return_value=(-480, 300)):
                    api._edge_auto_hide_tick()
                self.assertFalse(api.get_state()["edge_hidden"])
                self.assertEqual(sim["rect"], [0, 250, 500, 240])


if __name__ == "__main__":
    unittest.main(verbosity=2)
