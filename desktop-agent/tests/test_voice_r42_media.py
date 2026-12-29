"""Offline media dispatch: real router, gate and VK lookup, no desktop I/O."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "desktop-agent"), str(ROOT / "src-python")]

import actions
import agent
import router
import uia_snapshot
import voice_reader
from rpa_backend import desktop_ops


class MediaCommands(unittest.TestCase):
    def setUp(self):
        # Keep even agent start-up, recording checks and audits in memory.
        self.enterContext(patch.object(agent, "ensure_data_dirs", return_value={"audit": "unused"}))
        self.enterContext(patch.object(agent.script_recorder, "has_session", return_value=False))
        self.ag = agent.DesktopAgent({"safety": {"enabled": True}, "uia_snapshot": False})
        self.ag._audit = Mock()
        self.ag.stop.check = Mock(return_value=False)
        for module in (agent, actions):
            self.enterContext(patch.object(module, "screen_size", return_value=(1280, 720)))
        self.press = self.enterContext(patch.object(desktop_ops, "press_vk"))
        self.combo = self.enterContext(patch.object(desktop_ops, "send_hotkey"))
        only_keys = SimpleNamespace(hotkey=desktop_ops.hotkey)
        self.backend = self.enterContext(patch.object(actions, "_backend", return_value=(only_keys, None, None)))
        for obj, name in ((self.ag, "capture_screen"), (uia_snapshot, "capture"),
                          (agent, "correct_transcript"), (agent, "ask_vision"),
                          (agent.model_client, "answer_text"), (agent.wechat_session, "bind_target")):
            forbidden = self.enterContext(patch.object(obj, name, side_effect=AssertionError(name)))
            self.addCleanup(forbidden.assert_not_called)

    def test_ambiguous_size_asks_locally_without_input_even_after_volume(self):
        self.assertEqual(self.ag.run("声音调小一点")["executed"], 1)
        self.press.reset_mock()
        self.backend.reset_mock()
        for phrase in ("再调小一点", "调大一点", "再小点", "大一些", "变小一点", "嗯，请再调小一点儿吧！",
                       "把它再调小一点", "把这个调大", "调高一些", "再调低一点", "减小", "再 加大 一点"):
            with self.subTest(phrase=phrase):
                result = self.ag.run(phrase)
                self.assertEqual((result["route"], result["actions"], result["executed"]), ("fast", [], 0))
                for word in ("窗口", "小窗", "音量", "字体", "？"):
                    self.assertIn(word, result["say"])
        self.backend.assert_not_called()
        self.press.assert_not_called()
        self.combo.assert_not_called()

    def test_six_allowlisted_media_keys_dispatch_one_exact_vk_each(self):
        for phrase, key, vk in (("请把音量再调小一点", "volumedown", 0xAE),
                                ("声音调大点", "volumeup", 0xAF),
                                ("关闭声音", "volumemute", 0xAD),
                                ("暂停音乐", "playpause", 0xB3),
                                ("下一首歌", "nexttrack", 0xB0),
                                ("上一曲", "prevtrack", 0xB1)):
            with self.subTest(key=key):
                self.press.reset_mock()
                result = self.ag.run(phrase)
                self.assertTrue(result["ok"], result)
                self.assertEqual(result["route"], "fast")
                self.assertEqual(result["actions"], [{"action": "key", "keys": key}])
                self.assertEqual(result["executed"], 1)
                self.assertTrue(result["execution"]["unverified"])
                self.press.assert_called_once_with(vk)
        self.combo.assert_not_called()

    def test_explicit_audio_and_existing_non_audio_routes(self):
        for key, phrases in (("volumeup", ("大声一点", "大点声", "再把声音调高一些", "音响加大")),
                             ("volumedown", ("小声一点", "小点声", "把音量调低一点", "声音再小一点")),
                             ("volumemute", ("静音", "音量静音")), ("playpause", ("播放音乐", "播放/暂停"))):
            for phrase in phrases:
                with self.subTest(phrase=phrase):
                    self.assertEqual(router.route_fast(phrase)["actions"], [{"action": "key", "keys": key}])
        for phrase, direction in (("字号调小一点", "smaller"), ("把小窗的字放大一点", "larger")):
            self.assertEqual(voice_reader.parse(phrase), (direction, None))
            self.assertEqual(router.route_fast(phrase)["actions"], [])
        for phrase in ("把窗口放大一点", "把窗口调小一点"):
            self.assertEqual(router.route_fast(phrase)["actions"][0]["action"], "window_transform")
        self.assertEqual(self.ag.run("暂停")["route"], "stop")
        self.assertEqual(router.route_fast("输入再调小一点")["actions"], [{"action": "type", "text": "再调小一点"}])
        self.assertFalse((router.route_fast("按volumedown") or {}).get("actions"))
        self.backend.assert_not_called()

    def test_negated_and_question_forms_do_not_dispatch_or_fall_back(self):
        for phrase in ("不要静音", "别把声音调小", "先别再调小一点", "不要再播放音乐", "音量调高？",
                       "能不能播放音乐", "下一首吗", "把音量调大可以吗？"):
            with self.subTest(phrase=phrase):
                result = self.ag.run(phrase)
                self.assertEqual((result["route"], result["actions"], result["executed"]), ("fast", [], 0))
        self.backend.assert_not_called()

    def test_unknown_names_and_numeric_vk_are_not_passed_through(self):
        for key in ("mediastop", "volume", "0xAE", "174", "vk_174", "volumedown+unknown"):
            with self.subTest(key=key):
                with self.assertRaises(actions.ActionPlanError):
                    actions.validate_action({"action": "key", "keys": key})
                self.assertFalse(desktop_ops.hotkey(key)["success"])
        self.press.assert_not_called()
        self.combo.assert_not_called()

    def test_disabled_media_does_not_fall_back_to_vision_or_other_keys(self):
        for safety in ({"allowed_actions": ["hotkey"]}, {"allowed_actions": []},
                       {"blocked_hotkeys": ["VolumeDown"]}):
            with self.subTest(safety=safety):
                self.ag.cfg["safety"] = safety
                result = self.ag.run("音量调小一点")
                self.assertEqual((result["route"], result["actions"], result["executed"]), ("fast", [], 0))
                self.assertIn("禁用", result["say"])
        self.backend.assert_not_called()

    def test_repeat_guard_and_input_failure_are_not_bypassed_or_retried(self):
        self.ag.cfg["safety"]["max_repeat_batches"] = 1
        self.assertEqual(self.ag.run("音量调小一点")["executed"], 1)
        self.assertEqual(self.ag.run("小声一点")["error_code"], "E_REPEAT_LOOP")
        self.press.assert_called_once_with(0xAE)
        self.press.reset_mock()
        self.press.side_effect = OSError("模拟拒绝")
        result = self.ag.run("下一首")
        self.assertFalse(result["ok"])
        self.assertEqual(result["executed"], 0)
        self.assertIn("模拟拒绝", result["say"])
        self.press.assert_called_once_with(0xB0)
        self.combo.assert_not_called()
