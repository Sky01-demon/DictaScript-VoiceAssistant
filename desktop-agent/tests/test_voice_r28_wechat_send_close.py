"""r28 regressions from the real WeChat voice report (2026-12-26).

The audit showed two separate unsafe guesses:
1. “把这句话发出去” fell through to vision, which clicked the old bottom-right
   send-button coordinates (in WeChat 4.2 that location is no longer Send).
   Sending the current draft must use Enter directly.
2. “然后现在请你关闭” had no object; vision guessed the WeChat X button and
   closed the whole window (even though close/coordinate grants were present).
   A bare close must ask for clarification and never plan/execute a click.

Everything here is offline: no real model, screen, mouse, keyboard, config or
WeChat process is touched.
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import agent  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import router  # noqa: E402
import safety_gate  # noqa: E402
import voice_guard  # noqa: E402


class WeChatSendRouteTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {"safety": {"enabled": True}}

    def _is_enter(self, text: str) -> bool:
        r = router.route_fast(text, self.cfg)
        return bool(r and r.get("route") == "fast"
                    and r.get("actions") == [{"action": "key", "keys": "enter"}])

    def test_explicit_send_current_draft_uses_enter_never_coordinate_click(self):
        for text in (
            "把这句话发出去", "把这句话发送出去吧", "把这条消息发出去",
            "把刚才那句话发送出去", "把刚才说的发出去", "把当前输入发出去",
            "把输入框里的文字发出去", "把输入框里的话发出去", "把输入框里的这句话发出去",
            "把这个发出去", "把它发送出去", "发送消息", "发送当前输入",
            "发送当前内容", "发消息", "直接回车", "回车发送", "按回车发送",
            "直接回车就行", "确认发送", "直接发送", "发出去吧",
            "帮我把这句话发出去", "然后现在请你把这句话发出去",
            "把刚才说的话发出去", "把这个消息发送出去", "把这条微信发出去",
            "发送我刚刚输入的内容", "把刚写的文字发出去", "发过去",
            "那你直接发送吧", "按回车就行",
        ):
            with self.subTest(text=text):
                r = router.route_fast(text, self.cfg)
                self.assertIsNotNone(r, text)
                self.assertEqual(r["route"], "fast", text)
                self.assertEqual(r["actions"], [{"action": "key", "keys": "enter"}], text)
                self.assertFalse(any(a.get("action") == "click" for a in r["actions"]), text)

    def test_recipient_new_message_and_failure_report_are_not_local_enter(self):
        for text in (
            "把这句话发给L", "发送消息给张三", "发消息给文件传输助手",
            "把这句话发到群里", "发到群里", "把这条消息转发给小王",
            "发送消息发不出去，会把微信窗口关掉", "发送消息发不出去",
            "为什么发不出去", "帮我写一句你好", "发给L今天有没有",
        ):
            with self.subTest(text=text):
                r = router.route_fast(text, self.cfg)
                self.assertFalse(
                    bool(r and r.get("actions") == [{"action": "key", "keys": "enter"}]),
                    (text, r),
                )

    def test_natural_ask_question_is_a_send_intent_and_keeps_enter(self):
        for text in (
            "你问一下今天有没有", "帮我问一下明天几点开会", "你问一问L在不在",
            "替我问候一下他", "告诉他我晚点到", "回复她好的", "发送消息",
            "把这句话发出去", "直接回车就行",
        ):
            with self.subTest(text=text):
                self.assertTrue(voice_guard.has_explicit_send_intent(text), text)
        actions = [
            {"action": "click", "x": 100, "y": 900, "target_label": "Pane「输入」"},
            {"action": "type", "text": "今天有没有？"},
            {"action": "key", "keys": "enter"},
        ]
        kept, note = voice_guard.truncate_unintended_send("你问一下今天有没有", actions)
        self.assertEqual(kept, actions)
        self.assertEqual(note, "")

    def test_guard_still_blocks_unintended_and_negated_send(self):
        actions = [
            {"action": "settext", "target": 5, "target_label": "发送消息", "text": "你好"},
            {"action": "key", "keys": "enter"},
        ]
        for text in (
            "帮我在聊天框写你好", "只输入不要发送", "先别发", "别按回车",
            "不要发送消息", "帮我写一句今天有没有，先别发出去",
            "发送消息发不出去，会把微信窗口关掉", "为什么发送失败",
        ):
            with self.subTest(text=text):
                self.assertFalse(voice_guard.has_explicit_send_intent(text), text)
                kept, note = voice_guard.truncate_unintended_send(text, actions)
                self.assertEqual(kept, [actions[0]], text)
                self.assertIn("未自动发送", note)


class BareCloseClarificationTests(unittest.TestCase):
    def test_only_bare_or_pronoun_close_is_ambiguous(self):
        for text in (
            "然后现在请你关闭", "关闭", "关闭吧", "关掉", "直接关掉", "请你关闭",
            "关一下", "退出", "结束", "把它关掉", "把这个关了",
        ):
            with self.subTest(text=text):
                self.assertTrue(voice_guard.is_ambiguous_close_instruction(text), text)
        for text in (
            "关闭微信窗口", "关闭当前窗口", "把微信窗口关掉", "关闭记事本",
            "关闭声音", "关闭持续对话", "关闭标签页", "把窗口最小化",
            "不要关闭微信", "关闭微信窗口并打开记事本", "帮我问一下今天有没有",
        ):
            with self.subTest(text=text):
                self.assertFalse(voice_guard.is_ambiguous_close_instruction(text), text)

    def test_router_asks_without_any_action_or_model(self):
        for text in ("然后现在请你关闭", "关闭吧", "把它关掉"):
            with self.subTest(text=text):
                r = router.route_fast(text, {"safety": {"enabled": True}})
                self.assertIsNotNone(r, text)
                self.assertEqual(r["route"], "fast")
                self.assertEqual(r["actions"], [])
                self.assertIn("哪个", r["say"])
                self.assertIn("没有自动关闭", r["say"])
        explicit_current = router.route_fast("关闭当前窗口", {"safety": {"enabled": True}})
        self.assertEqual(explicit_current["actions"], [{"action": "window_close"}])
        explicit_wechat = router.route_fast("关闭微信窗口", {"safety": {"enabled": True}})
        self.assertEqual(explicit_wechat["actions"], [{"action": "window_close", "title": "微信"}])

    def test_gate_blocks_ambiguous_close_even_with_all_permanent_grants(self):
        cfg = {"safety": {
            'pointer_mode': 'physical',
            "enabled": True, "permanent_grant_enabled": True,
            "permanent_grant_categories": ["close", "coordinate_click", "send", "delete"],
        }}
        click_x = [{"action": "click", "x": 986.0, "y": 18.0,
                    "target_label": "Window「微信」"}]
        d = safety_gate.assess("然后现在请你关闭", click_x, cfg)
        self.assertTrue(d.blocked)
        self.assertEqual(d.block_code, "E_CLARIFY_CLOSE")
        self.assertTrue(d.requires_confirmation)
        self.assertIn("close", d.categories)
        self.assertTrue(safety_gate.permanent_grant_allows(cfg, ["close"]))
        # A Window name cannot vouch for an X-button coordinate. Even with
        # both old grants this gesture also needs a one-shot mouse decision.
        d2 = safety_gate.assess("关闭微信窗口", click_x, cfg)
        self.assertFalse(d2.blocked)
        self.assertEqual(set(d2.categories), {'close', 'coordinate_click'})
        self.assertTrue(d2.once and d2.pointer and d2.requires_confirmation)
        self.assertTrue(safety_gate.permanent_grant_allows(cfg, d2.categories))
        # Volume mute is not a window close request.
        mute = [{"action": "key", "keys": "volumemute"}]
        d3 = safety_gate.assess("关闭声音", mute, cfg)
        self.assertFalse(d3.blocked)
        self.assertNotIn("close", d3.categories)

    def test_model_prompt_prefers_enter_and_asks_about_objectless_close(self):
        prompt = model_client.SYSTEM_PROMPT
        self.assertIn("用 key enter 发送", prompt)
        self.assertIn("不要按旧版布局猜", prompt)
        self.assertIn("右下角", prompt)
        self.assertIn("只说「关闭/关掉」", prompt)
        self.assertIn("用 ask 询问", prompt)
        rendered = prompt.format(max_actions=8, width=1280, height=720)
        self.assertIn("右下角", rendered)


class OfflineAgentReplayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.status = mock.Mock()
        self.hooks = agent.RunHooks(status=self.status)
        self.cfg = config.default_config()
        self.cfg["data_dir"] = str(Path(self.tmp.name) / "data")
        self.cfg["uia_snapshot"] = False
        self.cfg["safety"].update(
            enabled=True, permanent_grant_enabled=True,
            permanent_grant_categories=["close", "coordinate_click", "send"],
        )
        self.ag = agent.DesktopAgent(self.cfg, self.hooks)
        self.ag.hooks.confirm = mock.Mock(side_effect=AssertionError("unexpected confirmation prompt"))
        self.ag.capture_screen = mock.Mock(side_effect=AssertionError("unexpected screenshot"))
        self.ask = mock.Mock(side_effect=AssertionError("unexpected model call"))
        self.exec_patch = mock.patch.object(
            agent, "execute_actions",
            return_value={"executed": 1, "attempted": 1, "cancelled": False, "stop_reason": "",
                          "results": [{"index": 0, "ok": True, "detail": "offline key enter"}]},
        )
        self.execute = self.exec_patch.start()
        self.addCleanup(self.exec_patch.stop)
        self.ask_patch = mock.patch.object(agent, "ask_vision", self.ask)
        self.ask_patch.start()
        self.addCleanup(self.ask_patch.stop)

    def _audit(self):
        p = Path(self.ag.paths["audit"])
        return [json.loads(line) for line in p.read_text("utf-8").splitlines() if line.strip()]

    def test_explicit_send_runs_only_key_enter_via_send_grant(self):
        res = self.ag.run("把这句话发出去")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["route"], "fast")
        self.assertEqual(res["executed"], 1)
        self.assertEqual(res["actions"], [{"action": "key", "keys": "enter"}])
        self.assertEqual(self.execute.call_args.args[0], [{"action": "key", "keys": "enter"}])
        self.assertEqual(self.ask.call_count, 0)
        self.assertEqual(self.ag.capture_screen.call_count, 0)
        self.assertEqual(self.ag.hooks.confirm.call_count, 0)
        rows = self._audit()
        plan = next(r for r in rows if r.get("phase") == "plan")
        gate = next(r for r in rows if r.get("phase") == "gate")
        decision = next(r for r in rows if r.get("phase") == "decision")
        self.assertFalse(plan["model_called"])
        self.assertFalse(plan["screenshot_taken"])
        self.assertEqual(decision["decision"], "approved_by_permanent_grant")
        self.assertIn("send", gate["categories"])
        self.assertNotIn("coordinate_click", gate["categories"])
        self.assertFalse(any("click" in str(r.get("actions")) for r in rows))

    def test_objectless_close_asks_and_never_reaches_gate_or_executor(self):
        self.execute.reset_mock()
        res = self.ag.run("然后现在请你关闭")
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["route"], "fast")
        self.assertEqual(res["executed"], 0)
        self.assertEqual(res["actions"], [])
        self.assertIn("没有自动关闭", res["say"])
        self.execute.assert_not_called()
        self.ask.assert_not_called()
        self.assertEqual(self.ag.capture_screen.call_count, 0)

    def test_defence_in_depth_if_a_vision_like_close_plan_reaches_agent(self):
        # Simulate any future route bypassing the router: the gate must still
        # stop a click on WeChat's top-right X even with close+coordinate grants.
        fake = {"route": "fast", "say": "猜一个关闭按钮",
                "actions": [{"action": "click", "x": 986.0, "y": 18.0}]}
        with mock.patch.object(agent, "route_fast", return_value=fake):
            res = self.ag.run("然后现在请你关闭")
        self.assertFalse(res["ok"])
        self.assertEqual(res.get("error_code"), "E_CLARIFY_CLOSE")
        self.assertIn("关闭对象不明确", res.get("say", ""))
        self.execute.assert_not_called()
        self.ask.assert_not_called()
        decision_rows = [r for r in self._audit() if r.get("phase") == "blocked"]
        self.assertTrue(decision_rows)
        self.assertTrue(decision_rows[-1]["blocked"])
        self.assertEqual(decision_rows[-1]["block_code"], "E_CLARIFY_CLOSE")


if __name__ == "__main__":
    unittest.main()
