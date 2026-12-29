#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r24 regression tests: long-task text/observation steps no longer abort.

The r23 TaskRunner accepted only steps with executed>0 and a real action receipt.
That made legitimate "查看当前桌面 / 回复一段话" steps fail twice and skip every
remaining step.  These tests pin the fix: observe/reply steps are verified by a
non-empty text answer, action steps still require a real receipt, confirmation
wait time is not charged to the task budget, and completed-step context is
passed to the next step.
"""
from __future__ import annotations

import json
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

import agent as agent_mod  # noqa: E402
import actions  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import task_runner  # noqa: E402
import webui  # noqa: E402


class TaskTextStepTests(unittest.TestCase):
    def _make_agent(self, td):
        cfg = config.default_config()
        cfg["data_dir"] = td
        cfg["auto_execute_fast"] = True
        cfg["confirm_vision"] = False
        return agent_mod.DesktopAgent(cfg)

    @staticmethod
    def _action_result(act="draw", say="已执行"):
        return {"ok": True, "route": "vision", "say": say, "actions": [{"action": act}],
                "executed": 1, "cancelled": False,
                "execution": {"results": [{"index": 0, "ok": True,
                                             "action": {"action": act}, "detail": "ok"}]}}

    def test_reply_and_observe_steps_advance_to_action_step(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [
                {"title": "回复一段话", "success": "给出一段完整回复", "kind": "reply"},
                {"title": "查看当前屏幕确认画布", "success": "说明当前画布状态", "kind": "observe"},
                {"title": "画一朵花", "success": "屏幕上出现花朵", "kind": "action"},
            ]}
            calls = []

            def fake_run(instr, **kw):
                calls.append(instr)
                idx = len(calls)
                if idx == 1:
                    return {"ok": True, "route": "vision", "say": "好的，这是一段回复：愿你今天顺利。",
                            "actions": [], "executed": 0, "cancelled": False,
                            "execution": {"results": []}}
                if idx == 2:
                    return {"ok": True, "route": "vision", "say": "当前是桌面画布，可以绘制。",
                            "actions": [{"action": "done"}], "executed": 0, "cancelled": False}
                return self._action_result("draw", "已画好一朵花。")

            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=fake_run):
                r = ag.run_task("请先回复一段话，然后画一朵花")
            self.assertTrue(r["ok"], r)
            steps = r["task"]["steps"]
            self.assertEqual([s["status"] for s in steps], ["done", "done", "done"])
            self.assertEqual(steps[0]["verification"], "text")
            self.assertEqual(steps[1]["verification"], "text")
            self.assertEqual(steps[2]["verification"], "action")
            self.assertEqual(steps[0]["executed"], 0)
            self.assertEqual(len(calls), 3)
            self.assertIn("观察/文本步骤", calls[0])
            self.assertIn("桌面操作步骤", calls[2])
            self.assertIn("已完成步骤摘要", calls[1])
            self.assertIn("回复一段话", calls[1])
            self.assertIn("愿你今天顺利", r["task"]["answer"])
            self.assertIn("愿你今天顺利", r["say"])
            self.assertEqual(r["executed"], 1)
            saved = json.loads(Path(r["task_file"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["status"], "done")
            self.assertEqual(saved["steps"][0]["kind"], "reply")

    def test_legacy_plan_without_kind_uses_safe_title_fallback(self):
        """The actual r23 failed task began with '查看当前桌面与已打开的应用'."""
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [
                {"title": "查看当前桌面与已打开的应用，确认正在处理的任务",
                 "success": "已识别当前活动窗口及其所属文档或界面"},
                {"title": "在记事本里写入一行字", "success": "文本已写入"},
            ]}
            calls = []

            def fake_run(instr, **kw):
                calls.append(instr)
                if len(calls) == 1:
                    return {"ok": True, "route": "vision", "say": "当前前台是记事本，已看到报名序号.txt。",
                            "actions": [], "executed": 0, "cancelled": False,
                            "execution": {"results": []}}
                return self._action_result("type", "已写入")

            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=fake_run):
                r = ag.run_task("查看当前桌面然后写入一行字")
            self.assertTrue(r["ok"], r)
            self.assertEqual([s["status"] for s in r["task"]["steps"]], ["done", "done"])
            self.assertEqual(r["task"]["steps"][0]["kind"], "observe")
            self.assertEqual(r["task"]["steps"][1]["kind"], "action")
            self.assertEqual(len(calls), 2)

    def test_action_step_still_rejects_text_only_claim(self):
        """No fake success: an action step with zero execution receipt must fail."""
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [
                {"title": "画一朵花", "success": "屏幕上出现花朵", "kind": "action"},
                {"title": "保存画好的图片", "success": "文件存在", "kind": "action"},
            ]}
            calls = []

            def fake_run(instr, **kw):
                calls.append(instr)
                return {"ok": True, "route": "vision", "say": "我已经画好了，完成了。",
                        "actions": [], "executed": 0, "cancelled": False,
                        "execution": {"results": []}}

            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=fake_run):
                r = ag.run_task("画一朵花并保存", max_retries=1)
            self.assertFalse(r["ok"], r)
            self.assertEqual(len(calls), 2)  # one initial + one retry, then stop
            self.assertEqual(r["task"]["steps"][0]["status"], "failed")
            self.assertEqual(r["task"]["steps"][1]["status"], "skipped")
            self.assertFalse(r["task"]["steps"][0].get("verified"))

    def test_legacy_heuristic_handles_negated_action_words(self):
        # The real r23 plan's second step was "检查文档…未保存内容" and was
        # wrongly treated as an action by a naive substring rule.
        self.assertEqual(task_runner._infer_step_kind("检查文档或任务中的未完成部分，如草稿、待填项、报错或未保存内容", ""), "observe")
        self.assertEqual(task_runner._infer_step_kind("保存当前修改并检查是否还有剩余未完成项", ""), "action")
        self.assertEqual(task_runner._infer_step_kind("不要发送消息，只查看内容", ""), "observe")

    def test_mixed_action_titles_never_fall_through_to_text_completion(self):
        action_titles = [
            "整理桌面上的文件，把图片放进 Images 文件夹",
            "检查并修复所有失效的快捷方式",
            "分析并整理桌面上的文件",
            "整理一下桌面，把文件归类到文件夹",
        ]
        for title in action_titles:
            with self.subTest(title=title):
                self.assertEqual(task_runner._infer_step_kind(title, "已完成"), "action")
                # A planner mislabelling this as reply must still be overridden by code.
                self.assertEqual(task_runner._resolve_step_kind("reply", title, "已完成"), "action")
        for title in ("查看并总结刚才输入的内容", "列出所有已安装程序", "确认是否已保存成功", "查看保存按钮",
                      "查看窗口是否关闭"):
            with self.subTest(title=title):
                self.assertEqual(task_runner._infer_step_kind(title, ""), "observe")

    def test_observation_titles_with_action_words_as_content_keep_declared_kind(self):
        """Reviewer regression: "查看截图/查看整理后的文件" etc. are observe, not action."""
        observe_titles = [
            "查看刚才输入到输入框的文字", "查看截图", "查看当前打开了哪些窗口",
            "查看执行操作的记录", "查看输入法状态", "查看当前执行到哪一步", "查看操作说明",
            "查看整理后的文件", "查看清理后的桌面", "查看最后保存的文件",
            "再次查看保存按钮", "查看并总结刚才输入的内容",
        ]
        for title in observe_titles:
            with self.subTest(title=title, kind="observe"):
                self.assertEqual(task_runner._looks_like_action_text(title), False)
                self.assertEqual(task_runner._resolve_step_kind("observe", title, "说明所见"), "observe")
        for title in ("总结操作流程", "解释这个操作", "回复一段话"):
            with self.subTest(title=title, kind="reply"):
                self.assertEqual(task_runner._resolve_step_kind("reply", title, ""), "reply")

    def test_action_verbs_with_direct_objects_are_never_text_completed(self):
        """Reviewer regression B: 保存文件/关闭窗口 must not be skipped by a noun rule."""
        action_titles = [
            "保存文件", "关闭窗口", "删除文件", "打开文件夹", "移动文件", "下载文件", "关闭程序",
            "重命名文件", "复制文件", "安装程序", "最大化窗口", "修改文件名", "清空回收站",
        ]
        for title in action_titles:
            with self.subTest(title=title):
                self.assertEqual(task_runner._looks_like_action_text(title), True)
                self.assertEqual(task_runner._resolve_step_kind("reply", title, "文件已保存"), "action")
                self.assertEqual(task_runner._infer_step_kind(title, "文件已保存"), "action")

    def test_observe_action_words_only_become_action_when_connected_imperative(self):
        self.assertEqual(task_runner._resolve_step_kind("observe", "查看并保存文件", ""), "action")
        self.assertEqual(task_runner._resolve_step_kind("observe", "检查并修复所有失效的快捷方式", ""), "action")
        self.assertEqual(task_runner._resolve_step_kind("observe", "查看当前屏幕，并点击刷新", ""), "action")
        self.assertEqual(task_runner._resolve_step_kind("reply", "查看整理后的文件", ""), "reply")

    def test_mislabelled_reply_on_action_step_still_requires_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [
                {"title": "打开记事本并输入今天日期", "success": "日期已输入", "kind": "reply"}]}
            fake = {"ok": True, "route": "vision", "say": "已经输入好了", "actions": [],
                    "executed": 0, "cancelled": False, "execution": {"results": []}}
            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", return_value=fake):
                r = ag.run_task("打开记事本输入日期", max_retries=0)
            self.assertFalse(r["ok"], r)
            st = r["task"]["steps"][0]
            self.assertEqual(st["kind"], "action")
            self.assertEqual(st.get("kind_override_from"), "reply")
            self.assertEqual(st["status"], "failed")

    def test_ask_is_not_accepted_as_text_answer(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [
                {"title": "回复一段话", "success": "给出回复", "kind": "reply"}]}
            ask_res = {"ok": True, "route": "vision", "say": "需要你补充信息",
                       "actions": [{"action": "ask", "text": "你想回复谁？"}], "executed": 1,
                       "cancelled": False,
                       "execution": {"results": [{"index": 0, "ok": True,
                                                    "action": {"action": "ask", "text": "你想回复谁？"}}]}}
            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", return_value=ask_res):
                r = ag.run_task("回复一段话", max_retries=0)
            self.assertFalse(r["ok"], r)
            self.assertEqual(r["task"]["steps"][0]["status"], "failed")
            self.assertEqual(r["task"]["steps"][0]["attempts"], 1)

    def test_default_deadline_is_30_minutes_and_configurable(self):
        c = config.default_config()
        self.assertEqual(c["task"]["max_seconds"], 1800.0)
        self.assertEqual(task_runner.DEFAULT_MAX_SECONDS, 1800.0)
        self.assertEqual(c["task"]["max_steps"], task_runner.DEFAULT_MAX_STEPS)
        self.assertEqual(c["task"]["max_retries"], task_runner.DEFAULT_MAX_RETRIES)

    def test_save_config_preserves_task_budget(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            cfg["task"]["max_seconds"] = 60.0
            cfg["task"]["max_tries"] = 1  # unknown custom key is harmless; known fields must persist
            p = config.save_config(cfg, Path(td) / "desktop-agent.json")
            loaded = config.load_config(p)
            self.assertEqual(loaded["task"]["max_seconds"], 60.0)
            self.assertEqual(loaded["task"]["max_steps"], task_runner.DEFAULT_MAX_STEPS)
            self.assertEqual(loaded["task"]["max_retries"], task_runner.DEFAULT_MAX_RETRIES)

    def test_long_reply_is_not_silently_cut_at_500(self):
        say = "测试" * 600  # 1200 CJK chars
        parsed_say, acts = actions.parse_plan_text(
            json.dumps({"say": say, "actions": []}, ensure_ascii=False), config.default_config())
        self.assertEqual(acts, [])
        self.assertEqual(parsed_say, say)
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [
                {"title": "回复一段话", "success": "给出完整回复", "kind": "reply"}]}
            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", return_value={
                        "ok": True, "route": "vision", "say": say, "actions": [],
                        "executed": 0, "cancelled": False, "execution": {"results": []}}):
                r = ag.run_task("回复一段话")
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["task"]["answer"], say)
            self.assertEqual(r["say"], say)
            self.assertEqual(len(r["task"]["steps"][0]["answer"]), 1200)

    def test_confirmation_wait_extends_deadline(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            ag.cfg["task"] = {"max_seconds": 1.0, "max_retries": 0, "max_steps": 4}
            plan = {"goal": "g", "steps": [
                {"title": "画一朵花", "success": "屏幕有花", "kind": "action"},
                {"title": "再画一颗星", "success": "屏幕有星", "kind": "action"},
            ]}
            n = {"n": 0}

            def fake_run(instr, **kw):
                n["n"] += 1
                out = self._action_result("draw", "已执行")
                if n["n"] == 1:
                    out["confirm_wait_ms"] = 10000
                return out

            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=fake_run), \
                    mock.patch.object(task_runner.time, "monotonic", side_effect=[0.0, 0.0, 2.0]):
                r = ag.run_task("画花再画星")
            self.assertTrue(r["ok"], r)
            self.assertEqual([s["status"] for s in r["task"]["steps"]], ["done", "done"])
            self.assertEqual(r["task"]["confirm_wait_ms"], 10000)

    def test_planner_returns_kind_and_prompt_requests_it(self):
        raw = json.dumps({"steps": [
            {"title": "查看界面", "success": "说出窗口", "kind": "observe"},
            {"title": "画一朵花", "success": "屏幕有花", "kind": "action"},
            {"title": "写一段回复", "success": "有文字", "type": "answer"},
        ]}, ensure_ascii=False)
        with mock.patch.object(model_client, "ask_text_json", return_value=raw):
            plan = model_client.plan_task_steps(config.default_config(), "测试", max_steps=5)
        self.assertEqual([s["kind"] for s in plan["steps"]], ["observe", "action", "reply"])
        self.assertIn('"kind"', model_client.TASK_PLANNER_PROMPT)
        self.assertIn("observe", model_client.TASK_PLANNER_PROMPT)
        self.assertIn("reply", model_client.TASK_PLANNER_PROMPT)


class ConfirmWaitAgentTest(unittest.TestCase):
    def test_agent_run_reports_confirmation_wait_ms(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            cfg["model"] = {"route": "local", "provider": "openai_compatible",
                            "base_url": "http://127.0.0.1:9/v1", "model": "fake-vlm"}
            cfg["confirm_vision"] = False

            def _confirm(payload):
                time.sleep(0.05)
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
            self.assertTrue(res.get("cancelled"), res)
            self.assertGreaterEqual(int(res.get("confirm_wait_ms") or 0), 30)


class TaskWebUiTests(unittest.TestCase):
    def test_task_text_answer_reaches_done_state_and_bubble(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            api = webui.DesktopWebApi(cfg)
            task = {"id": "T-r24", "goal": "g", "status": "done", "executed": 0, "steps": [
                {"index": 0, "title": "回复一段话", "success": "给出回复", "kind": "reply",
                 "status": "done", "attempts": 1, "executed": 0, "verified": True,
                 "verification": "text", "detail": "这是回复正文", "answer": "这是回复正文"}]}
            res = {"ok": True, "route": "task", "task": task, "say": "这是回复正文",
                   "executed": 0, "actions": [], "error": "", "cancelled": False}
            api.state.update({"mode": "task", "busy": True, "phase": "thinking"})
            with mock.patch.object(api.agent, "run_task", return_value=res) as rt, \
                    mock.patch.object(api, "_bubble") as bub, \
                    mock.patch.object(api, "_maybe_tts"), \
                    mock.patch.object(api, "_win_show"), \
                    mock.patch.object(api, "_schedule_continuous_relisten"):
                api._run_worker("回复一段话")
            rt.assert_called_once()
            st = api.get_state()
            self.assertEqual(st["phase"], "done")
            self.assertIn("各步已按计划验证", st["status"])
            self.assertEqual(st["result"]["say"], "这是回复正文")
            self.assertEqual(st["task"]["steps"][0]["verification"], "text")
            self.assertTrue(any(c.args[:2] == ("assistant", "这是回复正文") for c in bub.call_args_list))


class VoiceGuardTaskStepTests(unittest.TestCase):
    """WB-R24B-BLOCKER-A1: voice dictation guard must not edit task_step plans."""

    def _drive(self, goal, steps, responder):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        cfg = config.default_config()
        cfg["data_dir"] = td.name
        cfg["auto_execute_fast"] = True
        cfg["confirm_vision"] = False
        cfg["uia_snapshot"] = False
        cfg["takeover_pixels"] = 1000000
        cfg["voice"]["llm_correction"] = False
        ag = agent_mod.DesktopAgent(cfg, hooks=agent_mod.RunHooks(confirm=lambda payload: True))
        seen, vision_calls = [], []
        screen = {"jpeg": b"\xff\xd8\xff\xe0" + b"x" * 32, "jpeg_bytes": 36, "sha256": "0" * 64,
                  "model_width": 100, "model_height": 100, "screen_width": 100, "screen_height": 100,
                  "retained_path": "", "overlay_mask_rect": None}

        def fake_execute(actions, run_stop, tolerance=None, on_before_action=None, **kw):
            seen.append([dict(a) for a in actions])
            if on_before_action:
                for i, a in enumerate(actions):
                    on_before_action(i, a)
            results = [{"index": i, "action": a, "ok": True, "detail": "mock-ok",
                        "attempts": 1, "verified": True} for i, a in enumerate(actions)]
            return {"results": results, "executed": len(results), "attempted": len(results),
                    "cancelled": False, "stop_reason": "", "screen": [1920, 1080]}

        def fake_vision(cfg_, instruction, jpeg, w, h, **kw):
            vision_calls.append(instruction)
            out = responder(instruction, len(vision_calls))
            return types.SimpleNamespace(
                raw_text=json.dumps(out, ensure_ascii=False), endpoint="mock://local", provider="mock",
                model="mock-vlm", elapsed_ms=1, image_bytes=len(jpeg), image_sha256="",
                screenshot_width=w, screenshot_height=h, prompt_chars=len(instruction), route="local")

        with mock.patch.object(model_client, "plan_task_steps",
                               return_value={"goal": goal, "steps": steps}), \
                mock.patch.object(agent_mod, "route_fast", return_value=None), \
                mock.patch.object(agent_mod, "ask_vision", side_effect=fake_vision), \
                mock.patch.object(agent_mod, "execute_actions", side_effect=fake_execute), \
                mock.patch.object(agent_mod.DesktopAgent, "capture_screen", return_value=screen), \
                mock.patch("uia_snapshot.parse_local_click_text", return_value=""):
            res = ag.run_task(goal)
        return res, seen, vision_calls, ag

    def test_task_step_enter_survives_dialog_confirm_guard(self):
        steps = [
            {"title": "按回车确认保存对话框", "kind": "action", "success": "对话框已关闭"},
            {"title": "回复处理结果", "kind": "reply", "success": "已给出结果"},
        ]

        def responder(instruction, call_no):
            if "回复处理结果" in instruction:
                return {"say": "已确认保存并关闭窗口。", "actions": []}
            return {"say": "确认对话框", "actions": [{"action": "key", "keys": "enter"}]}

        res, seen, vision_calls, _ag = self._drive("处理记事本保存提示并关闭窗口", steps, responder)
        self.assertTrue(res["ok"], res)
        task = res["task"]
        self.assertEqual([s["status"] for s in task["steps"]], ["done", "done"])
        self.assertEqual(task["steps"][0].get("executed"), 1)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], [{"action": "key", "keys": "enter"}])
        self.assertNotIn("未自动发送", str(task["steps"][0].get("detail") or ""))
        self.assertIn("已确认保存并关闭窗口", res["say"])
        self.assertEqual(len(vision_calls), 2)  # one plan call per step, no retry from a stripped Enter

    def test_task_step_enter_not_polluted_by_negated_goal_clause(self):
        steps = [{"title": "在群里发送测试消息", "kind": "action", "success": "消息已发送"}]

        def responder(instruction, call_no):
            return {"say": "发送测试消息", "actions": [{"action": "key", "keys": "enter"}]}

        res, seen, _calls, _ag = self._drive(
            "先把文件备份好，不要发送给任何人，确认备份完成后在群里发送测试消息", steps, responder)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["task"]["status"], "done")
        self.assertEqual(res["task"]["steps"][0]["status"], "done")
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0], [{"action": "key", "keys": "enter"}])
        self.assertEqual(res["task"]["steps"][0].get("executed"), 1)

    def test_non_task_voice_dictation_still_strips_unintended_enter(self):
        """The r23 guard must still protect normal (task_step=False) voice commands."""
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            cfg["auto_execute_fast"] = True
            cfg["confirm_vision"] = False
            cfg["uia_snapshot"] = False
            cfg["takeover_pixels"] = 1000000
            ag = agent_mod.DesktopAgent(cfg)
            seen = []
            screen = {"jpeg": b"\xff\xd8\xff\xe0" + b"x" * 32, "jpeg_bytes": 36, "sha256": "0" * 64,
                      "model_width": 100, "model_height": 100, "screen_width": 100, "screen_height": 100,
                      "retained_path": "", "overlay_mask_rect": None}

            def fake_execute(actions, run_stop, tolerance=None, on_before_action=None, **kw):
                seen.append([dict(a) for a in actions])
                results = [{"index": i, "action": a, "ok": True, "detail": "mock-ok"} for i, a in enumerate(actions)]
                return {"results": results, "executed": len(results), "attempted": len(results),
                        "cancelled": False, "stop_reason": ""}

            raw = {"say": "好的", "actions": [{"action": "type", "text": "明天见"},
                                               {"action": "key", "keys": "enter"}]}
            resp = types.SimpleNamespace(
                raw_text=json.dumps(raw, ensure_ascii=False), endpoint="mock://local", provider="mock",
                model="mock-vlm", elapsed_ms=1, prompt_chars=10, route="local")
            with mock.patch.object(agent_mod, "route_fast", return_value=None), \
                    mock.patch.object(agent_mod, "ask_vision", return_value=resp), \
                    mock.patch.object(agent_mod, "execute_actions", side_effect=fake_execute), \
                    mock.patch.object(ag, "capture_screen", return_value=screen), \
                    mock.patch("uia_snapshot.parse_local_click_text", return_value=""):
                res = ag.run("写一句明天见")
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(seen), 1)
            self.assertEqual(seen[0], [{"action": "type", "text": "明天见"}])
            self.assertNotIn("enter", [a.get("keys") for a in res.get("actions") or []])
            self.assertIn("未自动发送", res.get("say") or "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
