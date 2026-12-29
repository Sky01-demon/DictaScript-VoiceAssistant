#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r17 regressions: local deterministic website opening (open_url fast route)."""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import actions  # noqa: E402
import agent as agent_mod  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import router  # noqa: E402
import safety_gate  # noqa: E402
import webui  # noqa: E402


class WebsiteRouterTests(unittest.TestCase):
    def test_bilibili_alias_with_polite_prefix_and_suffix(self):
        for text in ("现在请你给我打开哔哩哔哩", "给我打开哔哩哔哩网站", "请帮我打开哔哩哔哩官网。",
                     "在浏览器打开B站", "用浏览器访问bilibili"):
            site = router.parse_website_command(text)
            self.assertIsNotNone(site, text)
            self.assertEqual(site["url"], "https://www.bilibili.com/", text)
            plan = router.route_fast(text, config.default_config())
            self.assertIsNotNone(plan, text)
            self.assertEqual(plan["route"], "fast", text)
            self.assertEqual(plan["actions"][0], {"action": "open_url", "url": "https://www.bilibili.com/"}, text)

    def test_other_aliases_and_direct_urls(self):
        self.assertEqual(router.parse_website_command("打开百度一下")["url"], "https://www.baidu.com/")
        self.assertEqual(router.parse_website_command("打开 example.com")["url"], "https://example.com")
        self.assertEqual(router.parse_website_command("打开 https://example.com/a?b=1")["url"],
                         "https://example.com/a?b=1")
        self.assertEqual(router.parse_website_command("打开 www.example.org/x")["url"],
                         "https://www.example.org/x")
        self.assertIsNone(router.parse_website_command("打开计算器"))
        self.assertIsNone(router.parse_website_command("打开不存在的网站"))
        self.assertIsNone(router.parse_website_command("打开 file:///C:/Windows/win.ini"))

    def test_open_url_validation_rejects_dangerous_schemes(self):
        cfg = config.default_config()
        a = actions.validate_action({"action": "open_url", "url": "https://example.com/a?b=1"}, cfg)
        self.assertEqual(a, {"action": "open_url", "url": "https://example.com/a?b=1"})
        for bad in ("file:///C:/Windows/win.ini", "javascript:alert(1)", "data:text/html,x",
                    "https://user:pass@example.com/", "https://example.com/a b", "", "ftp://example.com/x"):
            with self.assertRaises(actions.ActionPlanError, msg=bad):
                actions.validate_action({"action": "open_url", "url": bad}, cfg)

    def test_safety_gate_allows_plain_open_url_fast_route(self):
        cfg = config.default_config()
        a = actions.validate_action({"action": "open_url", "url": "https://www.bilibili.com/"}, cfg)
        dec = safety_gate.assess("给我打开哔哩哔哩网站", [a], cfg)
        self.assertFalse(dec.blocked)
        self.assertFalse(dec.requires_confirmation)

    def test_execute_open_url_uses_default_browser(self):
        a = {"action": "open_url", "url": "https://example.com/"}
        fake_backend = (types.SimpleNamespace(), types.SimpleNamespace(), types.SimpleNamespace())
        with mock.patch.object(actions, "_backend", return_value=fake_backend), \
                mock.patch("webbrowser.open", return_value=True) as m:
            res = actions.execute_actions([a])
        self.assertEqual(res["executed"], 1)
        self.assertTrue(res["results"][0]["ok"])
        m.assert_called_once_with("https://example.com/", new=2, autoraise=True)

    def test_old_allowed_actions_migrate_to_include_open_url(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "old-actions.json"
            old = ["click", "move", "scroll", "type", "key", "hotkey", "open", "wait", "ask", "done", "press", "settext"]
            p.write_text('{"safety":{"allowed_actions":' + __import__("json").dumps(old) + '}}', encoding="utf-8")
            loaded = config.load_config(p)
            self.assertIn("open_url", loaded["safety"]["allowed_actions"])
        self.assertIn("open_url", config.default_config()["safety"]["allowed_actions"])
        actual = config.load_config()
        self.assertIn("open_url", actual["safety"]["allowed_actions"])


class ConfirmationPromptAndContextTests(unittest.TestCase):
    def test_prompt_delegates_high_risk_to_local_confirm_gate(self):
        self.assertIn("安全门会自动弹出确认框", model_client.SYSTEM_PROMPT)
        self.assertIn("不要直接拒绝，也不要用 ask 代替操作计划", model_client.SYSTEM_PROMPT)
        self.assertNotIn("用 ask 请用户手动确认或拒绝", model_client.SYSTEM_PROMPT)

    def test_ask_vision_includes_recent_history(self):
        cfg = config.default_config()
        captured = {}

        def fake_post(url, data, headers, timeout, *, label=""):
            captured["data"] = data
            body = {"choices": [{"message": {"content": '{"say":"好的","actions":[]}'}}]}
            return 200, json.dumps(body, ensure_ascii=False).encode("utf-8"), url

        with mock.patch.object(model_client, "_cloud_target",
                               return_value=("https://example.invalid/v1/chat/completions", "m", "k", 30, "p")), \
                mock.patch.object(model_client, "_post_cloud", side_effect=fake_post):
            model_client.ask_vision(cfg, "确认呢", b"jpeg", 100, 100,
                                    history_text="用户：帮我发你好\n助手：请确认是否发送")
        payload = json.loads(captured["data"].decode("utf-8"))
        text = payload["messages"][1]["content"][0]["text"]
        self.assertIn("最近几轮对话", text)
        self.assertIn("帮我发你好", text)
        self.assertIn("用户指令：确认呢", text)

    def test_webui_run_worker_remembers_last_turn(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            api = webui.DesktopWebApi(cfg)
            with mock.patch.object(api.agent, "run", return_value={"ok": True, "route": "vision", "say": "请确认是否发送", "actions": [], "executed": 0}):
                api._run_worker("帮我发送你好")
            self.assertIn("用户：帮我发送你好", api.agent._recent_context)
            self.assertIn("助手：请确认是否发送", api.agent._recent_context)

    def test_high_risk_plan_calls_confirm_hook_and_never_executes_unapproved(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            cfg["model"] = {"route": "local", "provider": "openai_compatible",
                            "base_url": "http://127.0.0.1:9/v1", "model": "fake-vlm"}
            cfg["confirm_vision"] = False
            seen = []

            def _confirm(payload):
                seen.append(payload)
                return False

            ag = agent_mod.DesktopAgent(cfg, hooks=agent_mod.RunHooks(confirm=_confirm))
            resp = types.SimpleNamespace(
                raw_text='{"say":"已准备好，请确认","actions":[{"action":"type","text":"你好"},{"action":"key","keys":"enter"}]}',
                endpoint="127.0.0.1:9", provider="fake", model="fake-vlm", route="local",
                elapsed_ms=1, prompt_chars=10)
            screen = {"jpeg": b"fakejpeg", "jpeg_bytes": 8, "sha256": "0" * 64,
                      "model_width": 100, "model_height": 100, "screen_width": 100, "screen_height": 100,
                      "retained_path": ""}
            with mock.patch.object(agent_mod, "route_fast", return_value=None), \
                    mock.patch.object(agent_mod, "ask_vision", return_value=resp), \
                    mock.patch.object(ag, "capture_screen", return_value=screen):
                res = ag.run("帮我发送一句你好")
            self.assertEqual(len(seen), 1, f"high-risk plan must invoke the local confirmation hook: {res}")
            self.assertTrue(seen[0].get("gate", {}).get("requires_confirmation"))
            self.assertTrue(res.get("cancelled"), res)
            self.assertEqual(res.get("executed"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
