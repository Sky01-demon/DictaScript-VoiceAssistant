"""Offline regressions for hotword literal replacement and text-question scope guards."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop-agent"))

import agent  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import quick_intents  # noqa: E402
import router  # noqa: E402
import voice_guard  # noqa: E402


class HotwordLiteralReplacementTests(unittest.TestCase):
    def test_hotword_with_backslashes_never_breaks_or_mangles_postprocess(self):
        text = r"请打开 D:\work 和 C:\new 目录"
        cfg = {
            "hotwords": [r"D:\work", r"C:\new"],
            "asr_corrections": {"目录": "文件夹"},
        }
        out = voice_guard.apply_asr_postprocess(text, cfg)
        s = out["text"]
        self.assertIn(r"D:\work", s)
        self.assertIn(r"C:\new", s)
        self.assertNotIn("\n", s, "backslash-n inside hotword must stay two literal characters, not newline")
        self.assertIn("文件夹", s, "unrelated correction table must still run")
        self.assertGreaterEqual(out.get("correction_hits", 0), 1)

    def test_hotword_replacement_never_interprets_group_reference(self):
        # Even when matched text differs in case/spacing, output must equal literal hotword.
        out = voice_guard.apply_asr_postprocess(r"路径 d:\work 已就绪", {"hotwords": [r"D:\work"]})
        self.assertNotIn("\\1", out["text"])
        self.assertIn(r"D:\work", out["text"])


class TextQuestionScopeTests(unittest.TestCase):
    def test_text_question_does_not_steal_dictation_or_local_search(self):
        for phrase in ("打字这句话是什么意思", "请帮我打字复利是什么意思", "type hello 是什么意思",
                       "输入什么是现金流", "搜索复利是什么意思", "搜一下复利是什么意思", "查一下什么是通货膨胀"):
            with self.subTest(phrase=phrase):
                self.assertFalse(quick_intents.text_question(phrase), phrase)

        for keep in ("什么是现金流", "人工智能是什么", "请介绍一下海洋"):
            self.assertTrue(quick_intents.text_question(keep), keep)

        # Local route_fast really owns the excluded dictation/search phrases.
        cfg = config.default_config()
        d_plan = router.route_fast("打字这句话是什么意思", cfg)
        self.assertIsNotNone(d_plan)
        self.assertEqual(d_plan["actions"][0].get("action"), "type")
        self.assertEqual(d_plan["actions"][0].get("text"), "这句话是什么意思")

        s_plan = router.route_fast("搜索复利是什么意思", cfg)
        self.assertIsNotNone(s_plan)
        self.assertEqual(s_plan["actions"][0].get("action"), "open_url")
        self.assertIn("baidu.com/s?wd=", s_plan["actions"][0].get("url", ""))


class AgentLaneIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config.default_config()
        self.cfg["data_dir"] = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg["model"]["route"] = "cloud"
        self.ag = agent.DesktopAgent(self.cfg)
        self.ag.stop.check = Mock(return_value=False)
        self.ag.capture_screen = Mock(side_effect=AssertionError("no screenshot"))
        self.text_turn_spy = self.enterContext(patch.object(
            self.ag, "_text_turn",
            return_value={"ok": True, "route": "text", "dry_run": True, "say": "TEXT_LANE_SENTINEL", "actions": []},
        ))
        self.enterContext(patch.object(agent, "screen_size", return_value=(1920, 1080)))
        self.enterContext(patch.object(agent, "execute_actions", side_effect=AssertionError("no real action execution")))
        self.post = self.enterContext(patch.object(model_client, "_post_cloud", side_effect=AssertionError("no cloud POST")))

    def test_agent_dry_run_routes_dictation_and_search_away_from_text_lane(self):
        for phrase in ("打字这句话是什么意思", "搜索复利是什么意思"):
            with self.subTest(phrase=phrase):
                self.text_turn_spy.reset_mock()
                r = self.ag.run(phrase, dry_run=True)
                self.text_turn_spy.assert_not_called()
                self.assertNotEqual(r.get("say"), "TEXT_LANE_SENTINEL")
                self.assertEqual(r.get("route"), "fast", r)

        # Control: a genuine pure question still goes to the text lane.
        self.text_turn_spy.reset_mock()
        r_ok = self.ag.run("什么是现金流", dry_run=True)
        self.assertEqual(self.text_turn_spy.call_count, 1)
        self.assertEqual(r_ok.get("say"), "TEXT_LANE_SENTINEL")


class RouterNegationAndAliasTests(unittest.TestCase):
    def test_continuous_exit_negation_not_treated_as_exit(self):
        for bad in ("不要退出对话", "别退出对话", "不要停止聆听", "先别退出持续对话",
                    "我不想退出对话", "不要关闭持续对话", "不退出对话", "不能退出对话",
                    "不要再退出对话", "先不要关闭持续对话"):
            self.assertFalse(router.is_continuous_exit_command(bad), bad)
        for good in ("退出对话", "请退出对话", "停止聆听", "退出持续对话",
                     "退出对话，不用了", "退出对话，不想再聊了", "停止聆听，不用了",
                     "退出对话，不用继续了", "不用了，退出对话", "退出对话，别担心",
                     "别担心，退出对话", "不聊了，退出对话"):
            self.assertTrue(router.is_continuous_exit_command(good), good)

    def test_tieba_alias_not_stripped_as_modal_ba(self):
        self.assertIn("贴吧", router._WEBSITE_ALIASES)
        p1 = router.parse_website_command("打开贴吧")
        self.assertIsNotNone(p1)
        self.assertEqual(p1["url"], router._WEBSITE_ALIASES["贴吧"])
        p2 = router.parse_website_command("打开百度贴吧")
        self.assertIsNotNone(p2)
        self.assertEqual(p2["url"], router._WEBSITE_ALIASES["贴吧"])
        plan = router.route_fast("打开贴吧", config.default_config())
        self.assertIsNotNone(plan, "route_fast must open tieba locally instead of falling through to vision")
        self.assertEqual(plan["actions"][0].get("action"), "open_url")
        self.assertEqual(plan["actions"][0].get("url"), router._WEBSITE_ALIASES["贴吧"])


if __name__ == "__main__":
    unittest.main()
