#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Unit tests for the local desktop agent's safety / routing / validation."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TEST_ROOT = Path(os.environ.get("AUDIT_MCP_TEST_ROOT") or (Path(tempfile.gettempdir()) / "dictascript-agent-tests"))
_TEST_ROOT.mkdir(parents=True, exist_ok=True)
_TMP = Path(tempfile.mkdtemp(prefix="unit-", dir=str(_TEST_ROOT)))
os.environ["DICTASCRIPT_DATA"] = str(_TMP)
os.environ["DICTASCRIPT_CONFIG"] = str(_TMP / "no-such-config.json")

import actions  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
from router import is_stop_command, route_fast  # noqa: E402


class RouterTests(unittest.TestCase):
    def test_scroll(self):
        p = route_fast("向下滚动")
        self.assertEqual(p["route"], "fast")
        self.assertEqual(p["actions"], [{"action": "scroll", "direction": "down", "amount": 3}])
        self.assertEqual(route_fast("向下滚动 5 格")["actions"][0]["amount"], 5)
        self.assertEqual(route_fast("scroll up 2")["actions"], [{"action": "scroll", "direction": "up", "amount": 2}])
        self.assertEqual(route_fast("向左滚动 4 次")["actions"][0]["direction"], "left")

    def test_open_allowlist(self):
        self.assertEqual(route_fast("打开计算器")["actions"], [{"action": "open", "app": "calc"}])
        self.assertEqual(route_fast("open calculator")["actions"], [{"action": "open", "app": "calc"}])
        self.assertEqual(route_fast("打开记事本")["actions"], [{"action": "open", "app": "notepad"}])
        self.assertIsNone(route_fast("打开终端"))      # not allowlisted → vision route; model can only ask
        self.assertIsNone(route_fast("open cmd"))

    def test_type_key_hotkey_wait(self):
        self.assertEqual(route_fast("输入文字：hello 本地")["actions"], [{"action": "type", "text": "hello 本地"}])
        self.assertEqual(route_fast("type: abc")["actions"], [{"action": "type", "text": "abc"}])
        self.assertEqual(route_fast("按回车")["actions"], [{"action": "key", "keys": "enter"}])
        self.assertEqual(route_fast("按 Esc")["actions"], [{"action": "key", "keys": "esc"}])
        self.assertEqual(route_fast("复制")["actions"], [{"action": "hotkey", "keys": "ctrl+c"}])
        self.assertEqual(route_fast("按 Ctrl+C")["actions"], [{"action": "hotkey", "keys": "ctrl+c"}])
        self.assertEqual(route_fast("等待 2 秒")["actions"], [{"action": "wait", "ms": 2000}])
        self.assertIsNone(route_fast("输入框在哪里"))

    def test_vision_fallthrough_and_stop(self):
        self.assertIsNone(route_fast("点击屏幕上的保存按钮"))
        self.assertIsNone(route_fast("帮我看看这个页面，然后点右上角的关闭"))
        self.assertIsNone(route_fast(""))
        for w in ("停止", "停", "取消", "stop", "cancel", "停一下"):
            self.assertTrue(is_stop_command(w), w)
        self.assertFalse(is_stop_command("停止滚动"))


class PlanValidationTests(unittest.TestCase):
    def test_valid_plan_and_parse(self):
        raw = '```json\n{"say":"点按钮","actions":[{"action":"click","x":500,"y":250,"button":"left","clicks":1},{"action":"scroll","direction":"down","amount":2}]}\n```'
        say, acts = actions.parse_plan_text(raw)
        self.assertEqual(say, "点按钮")
        self.assertEqual(len(acts), 2)
        self.assertEqual(acts[0], {"action": "click", "x": 500.0, "y": 250.0, "button": "left", "clicks": 1})
        # tolerate prose around JSON
        say2, acts2 = actions.parse_plan_text('好的，计划是：{"say":"x","actions":[{"action":"done"}]} 完成')
        self.assertEqual(acts2, [{"action": "done"}])

    def test_invalid_json(self):
        with self.assertRaises(actions.ActionPlanError):
            actions.parse_plan_text("not json at all")
        with self.assertRaises(actions.ActionPlanError):
            actions.parse_plan_text("")

    def test_bounds_and_allowlists(self):
        bad_actions = [
            {"action": "click", "x": 1001, "y": 10},
            {"action": "click", "x": -1, "y": 10},
            {"action": "click", "x": "500", "y": 10},
            {"action": "click", "x": 10},
            {"action": "shell", "cmd": "calc"},
            {"action": "open", "app": "cmd"},
            {"action": "open", "app": "C:\\Windows\\System32\\cmd.exe"},
            {"action": "hotkey", "keys": "win+r"},
            {"action": "hotkey", "keys": "alt+f4"},
            {"action": "hotkey", "keys": "ctrl+alt+delete"},
            {"action": "hotkey", "keys": "ctrl+shift+esc"},
            {"action": "type", "text": "x" * 2001},
            {"action": "type", "text": ""},
            {"action": "scroll", "direction": "diagonal"},
            {"action": "scroll", "amount": 11},
            {"action": "wait", "ms": 9999},
            {"action": "click", "x": True, "y": 10},
        ]
        for a in bad_actions:
            with self.assertRaises(actions.ActionPlanError, msg=str(a)):
                actions.validate_action(a, config.default_config())

    def test_action_limits_and_mixing(self):
        cfg = config.default_config()
        nine = [{"action": "wait", "ms": 100} for _ in range(9)]
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_plan({"actions": nine}, cfg)
        ok = [{"action": "wait", "ms": 100} for _ in range(8)]
        self.assertEqual(len(actions.validate_plan({"actions": ok}, cfg)[1]), 8)
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_plan({"actions": [{"action": "ask", "text": "?"}, {"action": "click", "x": 1, "y": 1}]}, cfg)
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_plan({"actions": [{"action": "done"}, {"action": "wait", "ms": 100}]}, cfg)

    def test_hotkey_normalization_and_open_alias(self):
        self.assertEqual(actions.validate_action({"action": "hotkey", "keys": "Control + C"}), {"action": "hotkey", "keys": "ctrl+c"})
        self.assertEqual(actions.validate_action({"action": "open", "app": "calc.exe"}), {"action": "open", "app": "calc"})
        self.assertEqual(actions.validate_action({"action": "click", "x": 0, "y": 1000, "clicks": 2}), {"action": "click", "x": 0.0, "y": 1000.0, "button": "left", "clicks": 2})
        self.assertEqual(actions.validate_action({"action": "click", "x": 1, "y": 2, "verify": False})["verify"], False)
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "click", "x": 1, "y": 2, "verify": "yes"})

    def test_coords_roundtrip(self):
        size = (1536, 864)
        self.assertEqual(actions.norm_to_px(0, 0, size), (0, 0))
        self.assertEqual(actions.norm_to_px(1000, 1000, size), (1535, 863))
        for px, py in ((100, 200), (768, 432), (1500, 800)):
            nx, ny = actions.px_to_norm(px, py, size)
            qx, qy = actions.norm_to_px(nx, ny, size)
            self.assertLessEqual(abs(qx - px), 1)
            self.assertLessEqual(abs(qy - py), 1)

    def test_describe_and_redact(self):
        a = actions.validate_action({"action": "type", "text": "secret-token-123456"})
        d = actions.describe_action(a)
        self.assertIn("输入文字", d)
        red = actions.redact_actions_for_audit([a, {"action": "click", "x": 1, "y": 2}])
        self.assertNotIn("text", red[0])
        self.assertEqual(red[0]["text_len"], len("secret-token-123456"))
        # 审计绝不落输入原文、短预览或可枚举的哈希前缀（r1 回归）。
        self.assertNotIn("text_preview", red[0])
        self.assertNotIn("text_sha256", red[0])
        self.assertNotIn("secret-tok", json.dumps(red, ensure_ascii=False))
        self.assertIn("text", a)  # original unchanged


class LocalGuardTests(unittest.TestCase):
    def test_loopback_only(self):
        for good in ("http://127.0.0.1:11434", "http://localhost:11434/v1", "http://[::1]:8080", "http://127.0.0.2:1"):
            self.assertTrue(config.is_loopback_url(good), good)
        for bad in ("https://api.openai.com/v1", "http://8.8.8.8:11434", "http://0.0.0.0:11434", "http://localhost.evil.com:11434",
                    "http://192.168.1.5:11434", "file:///etc/passwd", "ftp://127.0.0.1/x", ""):
            self.assertFalse(config.is_loopback_url(bad), bad)

    def test_ensure_endpoint_rejects_cloud(self):
        with self.assertRaises(config.LocalOnlyViolation):
            config.ensure_local_endpoint("https://api.openai.com/v1")
        self.assertEqual(config.ensure_local_endpoint("http://127.0.0.1:11434/"), "http://127.0.0.1:11434")
        with self.assertRaises(config.LocalOnlyViolation):
            config.ensure_local_endpoint("http://localhost.evil.com:11434")

    def test_vision_url_and_asr_guard(self):
        import wave
        guard_wav = _TMP / "guard.wav"
        with wave.open(str(guard_wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 160)
        cfg = config.default_config()
        cfg["model"]["route"] = "local"
        cfg["model"]["base_url"] = "https://api.openai.com/v1"
        with self.assertRaises(config.LocalOnlyViolation):
            model_client._vision_url(cfg)
        cfg2 = config.default_config()
        cfg2["voice"]["enabled"] = True
        cfg2["voice"]["route"] = "local"
        cfg2["voice"]["base_url"] = "https://api.openai.com/v1"
        with mock.patch.object(model_client, "_local_post", side_effect=AssertionError("must not call")):
            with self.assertRaises(config.LocalOnlyViolation):
                model_client.transcribe_wav(cfg2, guard_wav)
        local = config.default_config(); local["model"]["route"] = "local"
        self.assertEqual(model_client._vision_url(local)[0], "http://127.0.0.1:11434/api/chat")
        cfg3 = config.default_config(); cfg3["model"]["route"] = "local"; cfg3["model"]["provider"] = "openai_compatible"; cfg3["model"]["base_url"] = "http://127.0.0.1:1234/v1"
        self.assertEqual(model_client._vision_url(cfg3)[0], "http://127.0.0.1:1234/v1/chat/completions")
        cfg4 = config.default_config(); cfg4["voice"]["enabled"] = True; cfg4["voice"]["route"] = "local"
        with self.assertRaises(model_client.VoiceUnavailable):
            model_client.transcribe_wav(cfg4, _TMP / "missing.wav")

    def test_model_route_defaults_and_public_config(self):
        p = _TMP / "cfg.json"
        draft = config.default_config()
        draft["model"].update(route="local", api_key="test-secret-key")
        config.save_config(draft, p)
        cfg = config.load_config(p)
        self.assertTrue(cfg["local_only"])
        self.assertEqual(cfg["model"]["route"], "local")
        pub = config.public_config(cfg)
        self.assertIn(pub["model"]["api_key"], ("", "***"))
        self.assertNotIn("test-secret-key", json.dumps(pub))
        # Default is cloud (user feedback: local model was not required).
        self.assertEqual(config.default_config()["model"]["route"], "cloud")
        self.assertFalse(config.default_config()["local_only"])

    def test_cloud_route_uses_private_profile_and_never_logs_key(self):
        cfg = config.default_config()
        cfg["model"]["cloud"].update(base_url="https://example.invalid/compatible-mode/v1",
                                     model="vision-model-x", api_key="sk-unit-test-secret", timeout_sec=42)
        url, model, key, timeout, path = model_client._cloud_target(cfg)
        self.assertEqual(url, "https://example.invalid/compatible-mode/v1/chat/completions")
        self.assertEqual(model, "vision-model-x")
        self.assertEqual(key, "sk-unit-test-secret")
        self.assertEqual(timeout, 42.0)
        captured = {}
        def fake_post(url, data, headers, timeout, *, label=""):
            captured.update(url=url, headers=headers, label=label, timeout=timeout)
            body = {"choices": [{"message": {"content": '{"say":"ok","actions":[{"action":"done"}]}'}}]}
            return 200, json.dumps(body).encode(), url
        with mock.patch.object(model_client, "_post_cloud", side_effect=fake_post):
            resp = model_client.ask_vision(cfg, "测试", b"\xff\xd8\xff\xe0" + b"x" * 100, 1280, 720)
        self.assertEqual(resp.route, "cloud")
        self.assertEqual(resp.model, "vision-model-x")
        self.assertEqual(captured["url"], "https://example.invalid/compatible-mode/v1/chat/completions")
        self.assertEqual(captured["headers"].get("Authorization"), "Bearer sk-unit-test-secret")
        self.assertNotIn("sk-unit-test-secret", str(resp))
        self.assertNotIn("test-secret-key", str(resp))

    def test_cloud_voice_route_uses_dashscope_asr_and_never_leaks_key(self):
        import wave
        wav_path = _TMP / "voice-unit.wav"
        with wave.open(str(wav_path), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 1600)
        cfg = config.default_config()
        cfg["voice"]["route"] = "cloud"
        cfg["voice"]["cloud"].update(base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
                                     api_key="sk-voice-unit-secret", timeout_sec=33)
        captured = {}

        def fake_post(url, data, headers, timeout, *, label=""):
            captured.update(url=url, data=data, headers=headers, timeout=timeout, label=label)
            body = {"text": "打开计算器。", "output": {"text": "打开计算器。"}, "usage": {"duration": 2.0}}
            return 200, json.dumps(body, ensure_ascii=False).encode("utf-8"), url

        with mock.patch.object(model_client, "_post_cloud", side_effect=fake_post):
            res = model_client.transcribe_wav(cfg, wav_path)
        self.assertEqual(res["route"], "cloud")
        self.assertEqual(res["text"], "打开计算器。")
        self.assertEqual(res["model"], "qwen-audio-3.0-asr-flash")
        self.assertEqual(captured["url"], "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation")
        self.assertEqual(captured["label"], "云端语音识别")
        self.assertEqual(captured["headers"].get("Authorization"), "Bearer sk-voice-unit-secret")
        payload = json.loads(captured["data"].decode("utf-8"))
        self.assertEqual(payload["model"], "qwen-audio-3.0-asr-flash")
        self.assertEqual(payload["parameters"]["format"], "wav")
        self.assertEqual(payload["parameters"]["sample_rate"], 16000)
        audio_item = payload["input"]["messages"][0]["content"][0]
        self.assertEqual(audio_item["type"], "input_audio")
        self.assertTrue(audio_item["input_audio"]["data"].startswith("data:audio/wav;base64,"))
        self.assertNotIn("sk-voice-unit-secret", json.dumps(res, ensure_ascii=False))


class StopTests(unittest.TestCase):
    def test_request_stop(self):
        c = actions.StopController(config.default_config())
        c.reset()
        self.assertFalse(c.check())
        c.request_stop("user_stop")
        self.assertTrue(c.should_stop())
        self.assertEqual(c.reason, "user_stop")

    def test_takeover_detection(self):
        c = actions.StopController({"takeover_pixels": 12, "stop_hotkey": "ctrl+alt+q"})
        with mock.patch.object(actions, "cursor_pos", return_value=(100, 100)):
            c.reset(); c.arm_takeover(); self.assertFalse(c.check(watch_takeover=True))
        with mock.patch.object(actions, "cursor_pos", return_value=(105, 105)):
            self.assertFalse(c.check(watch_takeover=True))
        with mock.patch.object(actions, "cursor_pos", return_value=(120, 100)):
            self.assertTrue(c.check(watch_takeover=True))
        self.assertEqual(c.reason, "takeover")
        c.disarm_takeover()
        c.reset()
        with mock.patch.object(actions, "cursor_pos", return_value=(500, 500)):
            self.assertFalse(c.check(watch_takeover=True))


class ToleranceTests(unittest.TestCase):
    """Bounded click-verify/retry tolerance (ShadowBot 稳健点击出现版 analog), without real mouse."""

    def _tol(self, attempts=3):
        return {"verify_clicks": True, "pre_ready_timeout_ms": 0, "ready_stable_ms": 0,
                "click_max_attempts": attempts, "click_verify_timeout_ms": 30,
                "click_verify_interval_ms": 20, "verify_radius_px": 50, "min_screen_change_ratio": 0.01}

    def test_legacy_retry_limit_never_reissues_unconfirmed_click(self):
        fake_ops = mock.Mock()
        fake_ops.click = mock.Mock(return_value={"success": True})
        no = {"changed": False, "by": "none", "ratio": 0.0, "stopped": False}
        yes = {"changed": True, "by": "region", "ratio": 0.5, "stopped": False}
        res: dict = {}
        a = {"action": "click", "x": 100, "y": 200, "button": "left", "clicks": 1}
        with mock.patch.object(actions, "_wait_region_stable", return_value=True), \
             mock.patch.object(actions, "_grab_gray_region", return_value=object()), \
             mock.patch.object(actions, "_foreground_sig", return_value=("1", "Target")), \
             mock.patch.object(actions, "_wait_click_effect", side_effect=[no, yes]) as eff:
            actions._exec_click(fake_ops, res, a, 100, 200, (1000, 800), self._tol(5), None)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(fake_ops.click.call_count, 1)
        self.assertEqual(eff.call_count, 1)

    def test_click_gives_up_after_max_attempts_bounded(self):
        fake_ops = mock.Mock()
        fake_ops.click = mock.Mock(return_value={"success": True})
        no = {"changed": False, "by": "none", "ratio": 0.0, "stopped": False}
        res: dict = {}
        a = {"action": "click", "x": 10, "y": 20, "button": "left", "clicks": 1}
        with mock.patch.object(actions, "_wait_region_stable", return_value=True), \
             mock.patch.object(actions, "_grab_gray_region", return_value=object()), \
             mock.patch.object(actions, "_foreground_sig", return_value=("1", "Target")), \
             mock.patch.object(actions, "_wait_click_effect", return_value=no) as eff:
            actions._exec_click(fake_ops, res, a, 10, 20, (1000, 800), self._tol(3), None)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["attempts"], 1)
        self.assertEqual(fake_ops.click.call_count, 1)
        self.assertTrue(res.get("_verify_failed"))
        self.assertIn("未变化", res["detail"])

    def test_verify_false_skips_verification(self):
        fake_ops = mock.Mock()
        fake_ops.click = mock.Mock(return_value={"success": True})
        res: dict = {}
        a = {"action": "click", "x": 10, "y": 20, "button": "left", "clicks": 1, "verify": False}
        with mock.patch.object(actions, "_wait_click_effect", side_effect=AssertionError("must not verify")):
            actions._exec_click(fake_ops, res, a, 10, 20, (1000, 800), self._tol(3), None)
        self.assertTrue(res["ok"])
        self.assertEqual(fake_ops.click.call_count, 1)
        self.assertNotIn("verified", res)

    def test_verify_bbox_and_diff_ratio(self):
        self.assertEqual(actions._verify_bbox(0, 0, 1000, 800, 50), (0, 0, 50, 50))
        self.assertEqual(actions._verify_bbox(990, 790, 1000, 800, 50), (940, 740, 999, 799))
        from PIL import Image
        a = Image.new("L", (100, 100), 0)
        b = Image.new("L", (100, 100), 0)
        self.assertEqual(actions._diff_ratio(a, b), 0.0)
        c = Image.new("L", (100, 100), 255)
        self.assertAlmostEqual(actions._diff_ratio(a, c), 1.0, places=5)


class WebUiApiTests(unittest.TestCase):
    def test_js_api_is_whitelisted_before_pywebview_introspection(self):
        # pywebview recursively walks dir(js_api) and dereferences public attributes.
        # A public .window attribute made it descend into the .NET WebView2 object
        # until maximum recursion depth, killing the app right after "ready".
        import webui
        api = webui.DesktopWebApi(config.default_config())
        names = set(dir(api))
        self.assertEqual(names, set(api._JS_API_METHODS))
        self.assertIn("submit", names)
        self.assertIn("ready", names)
        self.assertNotIn("window", names)
        self.assertNotIn("agent", names)
        self.assertNotIn("cfg", names)

    def test_cloud_model_list_and_selection(self):
        import webui
        import model_settings
        settings = _TMP / "cfg-cloud-picker.json"
        cfg = config.default_config()
        cfg["model"]["cloud"].update(base_url="https://test.invalid/v1", api_key="sk-test-secret-9999", model="old-model")
        api = webui.DesktopWebApi(cfg, config_path=str(settings))
        draft = {"route": "cloud", "provider": "openai_compatible", "base_url": "https://test.invalid/v1",
                 "model": "", "api_key": "", "clear_key": False, "timeout_sec": 30}
        with mock.patch.object(model_settings, "list_models", return_value=["alpha-model", "beta-model"]) as mocked:
            r = api.list_profile_models(draft)
        self.assertTrue(r["ok"])
        self.assertEqual(r["models"], ["alpha-model", "beta-model"])
        self.assertNotIn("sk-test-secret-9999", json.dumps(r))
        mocked.assert_called_once()
        self.assertEqual(api.cfg["model"]["cloud"]["model"], "old-model")

        saved = api.save_model_profile(dict(draft, model="beta-model"))
        self.assertTrue(saved["ok"], saved)
        after = config.load_config(settings)["model"]["cloud"]
        self.assertEqual(after["model"], "beta-model")
        self.assertEqual(after["api_key"], "sk-test-secret-9999")
        self.assertNotIn("sk-test-secret-9999", settings.read_text(encoding="utf-8"))
        self.assertNotIn("sk-test-secret-9999", json.dumps(saved))

        self.assertFalse(api.save_model_profile(dict(draft, model="   "))["ok"])
        before = settings.read_bytes()
        api.state["busy"] = True
        self.assertFalse(api.save_model_profile(dict(draft, model="alpha-model"))["ok"])
        self.assertEqual(settings.read_bytes(), before)

    def test_network_mode_switch_blocks_cloud_route(self):
        import webui
        p = _TMP / "cfg-webui-net.json"
        cfg = config.default_config()
        cfg["config_path"] = str(p)
        cfg["data_dir"] = str(_TMP)
        api = webui.DesktopWebApi(cfg, config_path=str(p))
        r = api.set_network_mode("intranet")
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(api.cfg["network"]["mode"], "intranet")
        self.assertEqual(api.cfg["model"]["route"], "local")
        self.assertEqual(api.cfg["voice"]["route"], "sensevoice")
        blocked = api.set_route("cloud")
        self.assertFalse(blocked.get("ok"))
        self.assertIn("内网模式", blocked.get("error", ""))
        self.assertEqual(api.cfg["model"]["route"], "local")
        saved = config.load_config(p)
        self.assertEqual(saved["network"]["mode"], "intranet")
        self.assertEqual(saved["model"]["route"], "local")
        self.assertEqual(saved["voice"]["route"], "sensevoice")


class IntranetModeTests(unittest.TestCase):
    def test_intranet_url_classification(self):
        for good in ("http://127.0.0.1:11434", "http://localhost:11434", "http://192.168.0.101:11434",
                     "http://10.1.2.3:8000/v1", "http://172.20.0.5:8080", "http://100.64.1.1:80",
                     "http://[fd00::1]:11434", "http://169.254.1.2:8000"):
            self.assertTrue(config.is_intranet_url(good), good)
        for bad in ("https://api.openai.com/v1", "http://8.8.8.8:11434", "http://1.1.1.1/x",
                    "http://0.0.0.0:11434", "file:///etc/passwd"):
            self.assertFalse(config.is_intranet_url(bad), bad)
        self.assertEqual(config.ensure_intranet_endpoint("http://192.168.0.101:8000/"), "http://192.168.0.101:8000")
        with self.assertRaises(config.LocalOnlyViolation):
            config.ensure_intranet_endpoint("https://api.openai.com/v1")

    def test_load_and_save_network_mode(self):
        p = _TMP / "cfg-net.json"
        p.write_text(json.dumps({"network": {"mode": "intranet"},
                                 "model": {"route": "local", "base_url": "http://10.0.0.5:11434"}}), encoding="utf-8")
        cfg = config.load_config(p)
        self.assertEqual(cfg["network"]["mode"], "intranet")
        self.assertEqual(config.network_mode(cfg), "intranet")
        p2 = _TMP / "cfg-net-saved.json"
        config.save_config(cfg, p2)
        self.assertEqual(config.load_config(p2)["network"]["mode"], "intranet")
        self.assertEqual(config.load_config(_TMP / "no-such-config.json")["network"]["mode"], "internet")

    def test_intranet_allows_private_model_urls_but_blocks_public(self):
        cfg = config.default_config()
        cfg["model"].update({"route": "local", "base_url": "http://192.168.0.101:11434"})
        with self.assertRaises(config.LocalOnlyViolation):
            model_client._vision_url(cfg)
        cfg["network"]["mode"] = "intranet"
        self.assertEqual(model_client._vision_url(cfg)[0], "http://192.168.0.101:11434/api/chat")
        cfg["model"]["base_url"] = "https://api.openai.com/v1"
        with self.assertRaises(config.LocalOnlyViolation):
            model_client._vision_url(cfg)
        cfg["voice"]["route"] = "local"
        cfg["voice"]["base_url"] = "http://192.168.0.101:8000"
        self.assertEqual(config.ensure_model_endpoint(cfg, cfg["voice"]["base_url"]), "http://192.168.0.101:8000")

    def test_intranet_blocks_cloud_vision_and_voice(self):
        import wave
        wav = _TMP / "intranet-voice.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
            w.writeframes(b"\x00\x00" * 1600)
        cfg = config.default_config()
        cfg["network"]["mode"] = "intranet"
        cfg["voice"]["route"] = "cloud"
        with self.assertRaises(config.LocalOnlyViolation):
            model_client._cloud_target(cfg)
        with self.assertRaises(config.LocalOnlyViolation):
            model_client.ask_vision(cfg, "x", b"\xff\xd8\xff\xe0" + b"x" * 100, 100, 100)
        with self.assertRaises(config.LocalOnlyViolation):
            model_client._voice_cloud_target(cfg)
        with self.assertRaises(config.LocalOnlyViolation):
            model_client.transcribe_wav(cfg, wav)

    def test_intranet_private_ip_vision_request_is_real(self):
        import http.server
        import socket
        import threading
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0) or 0)
                body = self.rfile.read(n)
                seen.update(path=self.path, body=body, remote=self.client_address[0])
                resp = {"message": {"content": json.dumps(
                    {"say": "intranet works", "actions": [{"action": "done"}]}, ensure_ascii=False)}}
                data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        srv = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        ip = socket.gethostbyname(socket.gethostname())
        if ip.startswith("127."):
            srv.shutdown(); srv.server_close()
            self.skipTest("no non-loopback private address on this host")
        try:
            cfg = config.default_config()
            cfg["network"]["mode"] = "intranet"
            cfg["model"].update({"route": "local", "provider": "ollama", "base_url": f"http://{ip}:{port}",
                                 "model": "intranet-vlm", "timeout_sec": 10})
            resp = model_client.ask_vision(cfg, "测试内网", b"\xff\xd8\xff\xe0" + b"x" * 200, 100, 100)
            self.assertEqual(resp.route, "local")
            self.assertIn("intranet works", resp.raw_text)
            self.assertEqual(seen.get("path"), "/api/chat")
            self.assertEqual(seen.get("remote"), ip)
        finally:
            srv.shutdown(); srv.server_close()


def tearDownModule():
    try:
        shutil.rmtree(_TMP, ignore_errors=True)
    except Exception:
        pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
