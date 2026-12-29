"""r26 action guards. No real desktop, input, model, config or audit files."""
from __future__ import annotations

import json
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import actions  # noqa: E402
import agent  # noqa: E402
import safety_gate as gate  # noqa: E402
import task_runner  # noqa: E402


def drag(**kw):
    return {"action": "drag", "x": 500, "y": 400, "x2": 800, "y2": 800, "button": "left", **kw}


class SignatureTests(unittest.TestCase):
    def test_three_strokes_with_one_vertex_are_not_a_loop(self):
        legs = [drag(x2=x, y2=y) for x, y in ((300, 700), (700, 700), (500, 100))]
        self.assertEqual(len(set(map(gate.action_signature, legs))), 3)
        self.assertFalse(gate.assess("画三笔", legs).blocked)
        self.assertEqual(gate.assess("画三笔", [legs[0]] * 3).block_code, "E_REPEAT_LOOP")

    def test_ordered_path_not_just_endpoint_or_point_count(self):
        prefix = [[x, 300] for x in range(100)]
        paths = [actions.validate_action(drag(points=prefix + middle + [[800, 800]]))
                 for middle in ([[200, 400], [300, 600]], [[300, 600], [200, 400]], [[200, 400], [301, 600]])]
        self.assertEqual(len(set(map(gate.action_signature, paths))), 3)
        self.assertFalse(gate.assess("画三笔", paths).blocked)
        self.assertTrue(gate.assess("画三笔", [paths[0]] * 3).blocked)

    def test_repeated_effect_not_disguised_by_label_or_syntax(self):
        clicks = [actions.validate_action({"action": "click", "x": 42, "y": 91, "duration": n})
                  for n in (0, 30, 60)]
        for a, label in zip(clicks, ("Button「1」", "Button「2」", "")):
            a["target_label"] = label
        self.assertTrue(gate.assess("点一下", clicks).blocked)
        self.assertTrue(gate.assess("点一下", [clicks[0]] * 3).blocked)
        self.assertEqual(len({gate.batch_signature([a]) for a in clicks}), 1)
        strokes = [actions.validate_action(a) for a in (
            drag(), drag(points=[[800, 800]]), {"action": "drag", "x": 500, "y": 400, "to_x": 800, "to_y": 800})]
        self.assertTrue(gate.assess("拖动", strokes).blocked)

    def test_window_target_and_all_axes_are_part_of_the_digest(self):
        base = {"action": "window_transform", "dx": 120, "title": "文档 A"}
        variants = [base] + [dict(base, **{k: value}) for k, value in
                             (("dx", -120), ("dy", 120), ("dw", 120), ("dh", 120),
                              ("width", 800), ("height", 800), ("title", "文档 B"))]
        hashes = set(map(gate.action_signature, variants))
        self.assertEqual(len(hashes), len(variants))
        self.assertTrue(all(len(h) == 24 and "文档" not in h for h in hashes))
        self.assertEqual(gate.action_signature(base), gate.action_signature(dict(base, dy=0, title="文档 a")))


class TargetTests(unittest.TestCase):
    def test_unknown_or_anonymous_click_start_and_destination_each_need_confirmation(self):
        named = drag(target_label="Pane「画布」", to_label="Pane「预览」")
        # A valid name removes only the unknown-coordinate risk, not the
        # one-shot consent required to move the physical pointer.
        d = gate.assess('拖到那边', [named], {'safety':{'pointer_mode':'physical'}})
        self.assertNotIn('coordinate_click', d.categories)
        self.assertTrue(d.pointer and d.once and d.requires_confirmation)
        for label in (None, "", " ", "Pane", "Pane「」", "控件「  」", "Edit「\u200b」", "Unknown「区域」"):
            with self.subTest(label=label):
                for action in ({"action": "click", "target_label": label},
                               dict(named, target_label=label), dict(named, to_label=label)):
                    d = gate.assess("拖到那边", [action])
                    self.assertIn("coordinate_click", d.categories, action)
                    self.assertTrue(d.requires_confirmation, action)

    def test_both_endpoints_contribute_risks_even_when_another_is_unknown(self):
        for label, risk in (("删\u200b除", "delete"), ("支付", "payment"), ("提交", "send"),
                            ("保存", "save_write"), ("密码", "credential"), ("充值", "payment")):
            with self.subTest(label=label):
                d = gate.assess("拖到那边", [drag(target_label="Pane「」", to_label=f"Button「{label}」")])
                self.assertEqual(set(d.categories), {"coordinate_click", risk})
                self.assertTrue(d.requires_confirmation)

    def test_password_flags_on_click_drag_and_snapshot_refs(self):
        named = drag(target_label="Edit「输入」", to_label="Edit「内容」")
        snapshot = {"elements": [{"controlType": "Edit", "name": "输入", "isPassword": True,
                                  "descriptor": {"window": {"hwnd": 1}, "path": []}}]}
        for a in ({"action": "click", "target_label": "Edit「输入」", "target_is_password": True},
                  dict(named, target_is_password=True), dict(named, to_target_is_password=True),
                  actions.validate_action({"action": "press", "target": 1, "sensitive": False}, snapshot=snapshot),
                  actions.validate_action({"action": "settext", "text": "x", "target": 1}, snapshot=snapshot)):
            with self.subTest(action=a["action"]):
                d = gate.assess("处理一下", [a])
                self.assertIn("credential", d.categories)
                self.assertTrue(d.requires_confirmation)

    def test_model_cannot_supply_probe_metadata(self):
        forged = {"target_label": "画布", "to_label": "预览", "target_is_password": False,
                  "to_target_is_password": False, "sensitive": False, "target_label_risks": [], "to_label_risks": []}
        _, parsed = actions.parse_plan_text(json.dumps([drag(**forged), {"action": "click", "x": 1, "y": 2, **forged}]))
        for a in parsed:
            self.assertFalse(forged.keys() & a.keys())
            self.assertIn("coordinate_click", gate.assess("处理一下", [a]).categories)


class OfflineAgentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        patch = stack.enter_context
        self.ops = mock.Mock()
        self.ops.window_transform.return_value = {"success": True}
        self.ops.drag.return_value = {"success": True, "released": True, "down_sent": True}
        self.ops.keys.return_value = self.ops.click.return_value = {"success": True}
        self.probe = mock.Mock(return_value={"info": {"controlType": "Pane", "name": "画布"}})
        patch(mock.patch.dict(sys.modules, {
            "rpa_backend": SimpleNamespace(uia=SimpleNamespace(at_point=self.probe)),
            "uia_snapshot": SimpleNamespace(parse_local_click_text=lambda _: ""),
        }))
        patch(mock.patch.object(actions, "_backend", return_value=(self.ops, None, None)))
        # No HWND is verified by this fixture. Unknown endpoints must still gate.
        self.canvas = patch(mock.patch.object(agent.canvas_target, 'plan'))
        for module in (agent, actions):
            patch(mock.patch.object(module, "screen_size", return_value=(1001, 1001)))
        patch(mock.patch.object(agent, "ensure_data_dirs", return_value={"audit": "memory"}))
        patch(mock.patch.object(agent.script_recorder, "has_session", return_value=False))
        patch(mock.patch.object(agent, "correct_transcript", return_value={}))
        patch(mock.patch.object(agent, "ask_vision", side_effect=AssertionError("unexpected model call")))
        self.status = mock.Mock()
        self.ag = agent.DesktopAgent({"uia_snapshot": False, "safety": {"enabled": True, 'pointer_mode':'physical'}},
                                     agent.RunHooks(status=self.status))
        self.ag.stop.check = mock.Mock(return_value=False)
        self.ag.capture_screen = mock.Mock(side_effect=AssertionError("unexpected capture"))
        self.ag._audit = mock.Mock()
        # An explicit, per-batch mouse decision is now required even when
        # canvas identity is verified. Never install a real input monitor here.
        self.guard = patch(mock.patch.object(agent,'PointerGuard'))
        self.guard.return_value.__enter__.return_value.taken_over.return_value = False

    def test_explicit_layout_commands_continue_but_duplicate_clicks_still_block(self):
        right, left = "把窗口往右移一点", "把窗口往左移一点"
        for command in (right, left, right, '再往右移一点', right, '把窗口放大一点'):
            res = self.ag.run(command)
            self.assertTrue(res["ok"], res)
            self.assertEqual((res["route"], res["executed"]), ("fast", 1))
        self.assertEqual([call.kwargs["dx"] for call in self.ops.window_transform.call_args_list], [120, -120, 120, 120, 120, 0])
        click = {'action':'click', 'x':1, 'y':1}
        self.assertTrue(gate.assess('点击', [click] * 3).blocked)

    def test_verified_canvas_with_missing_uia_preserves_fast_route_not_sensitive_bypass(self):
        self.canvas.side_effect = lambda action, size: action.update(_canvas_hwnd=17)
        self.probe.side_effect = RuntimeError('no UIA')
        self.assertEqual(self.ag.run('在画布上画个圆')['error_code'], 'E_CONFIRM_REQUIRED')
        self.ops.drag.assert_not_called()
        self.ag.hooks.confirm = mock.Mock(side_effect=[True,False])
        result = self.ag.run('在画布上画个圆')
        self.assertTrue(result['ok'], result)
        self.ops.drag.assert_called_once()
        self.assertIn('before_press', self.ops.drag.call_args.kwargs)
        self.probe.side_effect = [None, {'info': {'controlType':'Button', 'name':'支付'}}]
        self.assertIn('payment', self.ag.run('在画布上画个圆')['gate']['categories'])
        self.ops.drag.assert_called_once()

    def test_both_coordinates_reprobed_before_gate_including_last_path_point(self):
        forged = drag(points=[[20, 20], [60, 80]], target_label="Pane「画布」", to_label="Pane「画布」")
        self.probe.side_effect = [RuntimeError("probe failed"), {"info": {
            "controlType": "Edit", "name": "预览" * 40 + "支付", "isPassword": True, "value": "DO_NOT_READ"}}]
        self.ag.cfg["safety"].update(permanent_grant_enabled=True, permanent_grant_categories=["coordinate_click"])
        with mock.patch.object(agent, "route_fast", return_value={"actions": [forged]}):
            res = self.ag.run("拖到那边", auto_confirm=True)
        self.assertEqual(self.probe.call_args_list, [mock.call(500, 400), mock.call(60, 80)])
        self.assertEqual(res.get("error_code"), "E_CONFIRM_REQUIRED")
        self.assertEqual(set(res["gate"]["categories"]), {"coordinate_click", "payment", "credential"})
        self.assertNotIn("DO_NOT_READ", str(res) + str(self.ag._audit.call_args_list))
        self.ops.drag.assert_not_called()

    def test_anonymous_endpoint_and_failed_probe_do_not_bypass_auto_confirm(self):
        for end in ({"info": {"controlType": "Pane", "name": ""}}, None, RuntimeError("no UIA")):
            with self.subTest(end=end):
                self.ag._batch_history.clear()
                self.probe.side_effect = [{"info": {"controlType": "Pane", "name": "画布"}}, end]
                res = self.ag.run("在画布上画个圆", auto_confirm=True)
                self.assertEqual(res.get("error_code"), "E_CONFIRM_REQUIRED")
                self.assertIn("coordinate_click", res["gate"]["categories"])
        self.ops.drag.assert_not_called()

    def test_forged_click_label_cannot_survive_missing_uia(self):
        click = {"action": "click", "x": 10, "y": 20, "target_label": "Edit「内容」"}
        with mock.patch.dict(sys.modules, {"rpa_backend": None}), \
                mock.patch.object(agent, "route_fast", return_value={"actions": [click]}):
            res = self.ag.run("点这儿", auto_confirm=True)
        self.assertEqual(res.get("error_code"), "E_CONFIRM_REQUIRED")
        self.assertIn("coordinate_click", res["gate"]["categories"])
        self.ops.click.assert_not_called()

    def test_anonymous_id_flags_extra_risk_without_becoming_a_name_or_leaking_the_id(self):
        self.probe.side_effect = [{"info": {"controlType": "Pane", "name": "画布"}},
                                  {"info": {"controlType": "Button", "name": "", "automationId": "btnDelete_987"}}]
        self.ag.hooks.confirm = mock.Mock(return_value=False)
        self.ag.cfg["safety"].update(permanent_grant_enabled=True, permanent_grant_categories=["coordinate_click"])
        res = self.ag.run("在画布上画个圆", auto_confirm=True)
        self.ag.hooks.confirm.assert_called_once()
        self.assertEqual(set(res["gate"]["categories"]), {"coordinate_click", "delete"})
        self.assertEqual(res["stop_reason"], "user_rejected")
        self.assertNotIn("btnDelete_987", str(res) + str(self.ag._audit.call_args_list))
        self.ops.drag.assert_not_called()

    def test_untrusted_vision_plan_cannot_name_or_grant_its_own_targets(self):
        plan = [drag(target_label="Pane「画布」", to_label="Pane「预览」", to_target_is_password=False)]
        self.ag.capture_screen = mock.Mock(return_value={"jpeg": b"", "jpeg_bytes": 0, "sha256": "mock",
            "model_width": 1001, "model_height": 1001, "screen_width": 1001, "screen_height": 1001, "retained_path": ""})
        self.ag.stop.arm_takeover = mock.Mock()
        response = SimpleNamespace(raw_text=json.dumps(plan), provider="mock", endpoint="mock", model="mock",
                                   route="local", elapsed_ms=0, prompt_chars=0)
        self.probe.side_effect = [{"info": {"controlType": "Pane", "name": "画布"}},
                                  {"info": {"controlType": "Edit", "name": "内容", "isPassword": True}}]
        with mock.patch.object(agent, "route_fast", return_value=None), \
                mock.patch.object(agent, "ask_vision", return_value=response):
            res = self.ag.run("拖到那边", auto_confirm=True)
        self.assertEqual(res["route"], "vision")
        self.assertEqual(res.get("error_code"), "E_CONFIRM_REQUIRED")
        self.assertIn("credential", res["gate"]["categories"])
        self.ops.drag.assert_not_called()

    def test_uncertain_release_stops_before_click_move_and_type_even_on_estop(self):
        for reply in ({"success": False, "released": False},
                      {"success": False, "released": False, "stopped": True, "down_sent": True},
                      {"success": True, "released": False}, {"success": True}, OSError("injection failed")):
            with self.subTest(reply=reply):
                self.ops.drag.side_effect = [reply]
                res = actions.execute_actions([drag(), {"action": "click", "x": 0, "y": 0},
                                                {"action": "move", "x": 1, "y": 2}, {"action": "type", "text": "x"}])
                self.assertEqual((res["attempted"], res["executed"], res["cancelled"]), (1, 0, True))
                self.assertEqual(res["stop_reason"], "mouse_release_failed")
                row = res["results"][0]
                self.assertIs(row["released"], False)
                self.assertNotIn("已抬键", row["detail"])
                self.assertIn("手动", row["detail"])
                self.ops.click.assert_not_called()
                self.ops.keys.assert_not_called()

    def test_agent_surfaces_release_down_and_recovered_injection_errors(self):
        self.ag.hooks.confirm = mock.Mock(return_value=True)
        for reply, code, hint in (
            ({"released": False, "down_sent": True}, "E_MOUSE_RELEASE_FAILED", "手动"),
            ({"released": False, "down_sent": False}, "E_MOUSE_DOWN_FAILED", "未开始"),
            ({"released": True, "down_sent": True, "error": "抬键重试"}, "E_DRAG_FAILED", "释放"),
        ):
            with self.subTest(reply=reply):
                self.ag._batch_history.clear()
                self.ops.drag.return_value = {"success": False, **reply}
                res = self.ag.run("在画布上画个圆")
                self.assertTrue(res["cancelled"])
                self.assertFalse(res["ok"])
                self.assertEqual(res.get("error_code"), code)
                self.assertIn(hint, res["error"])
                self.assertEqual(res["say"], res["error"])
                self.status.assert_called_with(res["error"], "error")
                if not reply["down_sent"]:
                    self.assertNotIn("手动", res["error"])

    def test_verified_release_keeps_normal_stop_or_success_semantics(self):
        batch = [drag(), {"action": "type", "text": "x"}]
        self.assertEqual(actions.execute_actions(batch)["executed"], 2)
        self.ops.drag.return_value = {"success": False, "released": True, "stopped": True, "down_sent": False}
        controller = mock.Mock(reason="hotkey")
        controller.should_stop.return_value = False
        res = actions.execute_actions(batch, controller)
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["stop_reason"], "hotkey")
        self.assertNotIn("已抬键", res["results"][0]["detail"])
        self.ops.keys.assert_called_once()

    def test_injection_error_after_retry_is_not_blindly_replayed(self):
        self.ops.drag.return_value = {"success": False, "released": True, "down_sent": True, "stopped": True,
                                      "error": "mouse_up 抬键注入失败；重试后已确认抬键"}
        res = actions.execute_actions([drag(), {"action": "type", "text": "x"}])
        self.assertEqual((res["attempted"], res["executed"], res["cancelled"]), (1, 0, True))
        self.assertEqual(res["error_code"], "E_DRAG_FAILED")
        self.assertIn("释放", res["error"])
        self.assertIn("重试", res["results"][0]["backend_error"])
        self.ops.keys.assert_not_called()

    def test_long_task_does_not_retry_or_replace_manual_release_warning(self):
        self.ag.hooks.confirm = mock.Mock(return_value=True)
        plan = {"steps": [{"title": "拖动"}, {"title": "点击"}]}
        self.ops.drag.return_value = {"success": False, "released": False, "down_sent": True}
        with mock.patch.object(task_runner.TaskRunner, "_save"), \
                mock.patch.object(task_runner.model_client, "plan_task_steps", return_value=plan), \
                mock.patch.object(agent, "route_fast", return_value={"actions": [drag()]}):
            res = self.ag.run_task("拖动再点击", max_retries=2)
        self.ops.drag.assert_called_once()
        self.assertTrue(res["cancelled"])
        self.assertIn("手动", res["say"])
        self.assertEqual(res["task"]["steps"][1]["status"], "skipped")


if __name__ == "__main__":
    unittest.main()
