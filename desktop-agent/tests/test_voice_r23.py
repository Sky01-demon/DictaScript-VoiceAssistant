#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r23 regression tests: no-hide screenshot mask, continuous ASR retry, smart correction."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
REPO = ROOT.parent
for p in (str(ROOT), str(REPO / "src-python")):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent as agent_mod  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import webui  # noqa: E402


class LowValueTranscriptTests(unittest.TestCase):
    def test_filler_only_is_low_value_but_real_commands_are_not(self):
        for text in ("嗯", "嗯嗯……", "呃，那个那个", "啊！", "哦", "唉"):
            self.assertTrue(webui._looks_like_low_value_transcript(text), text)
        for text in ("嗯帮我打开计算器", "点击清空内容", "这个本来就很耗额度", "关闭这个标签页"):
            self.assertFalse(webui._looks_like_low_value_transcript(text), text)


class ContinuousRetryTests(unittest.TestCase):
    def _api(self, td):
        cfg = config.default_config()
        cfg["data_dir"] = str(Path(td) / "data")
        cfg["voice"]["route"] = "sensevoice"
        return webui.DesktopWebApi(cfg)

    def _wav(self, td):
        wav = Path(td) / "v.wav"
        wav.write_bytes(b"x")
        return wav

    def test_asr_exception_in_continuous_keeps_mode_and_reschedules(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            with api.lock:
                api.state.update({"continuous": True, "mode": "continuous",
                                  "voice_busy": True, "voice_transcript": ""})
                api._continuous_epoch = 5
            with mock.patch.object(model_client, "transcribe_wav", side_effect=RuntimeError("boom")), \
                    mock.patch.object(api, "_schedule_continuous_relisten") as sr, \
                    mock.patch.object(api, "_win_show"):
                api._voice_worker(str(self._wav(td)), 1.0)
            st = api.get_state()
            self.assertTrue(st["continuous"], "ASR failure must not exit continuous mode")
            self.assertEqual(st["mode"], "continuous")
            self.assertEqual(st["status_kind"], "info")
            self.assertIn("已继续聆听", st["status"])
            self.assertNotIn("已退出", st["status"])
            self.assertFalse(st["voice_busy"])
            sr.assert_called_once_with(5)

    def test_filler_only_transcript_in_continuous_does_not_submit_or_exit(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            with api.lock:
                api.state.update({"continuous": True, "mode": "continuous", "voice_busy": True})
                api._continuous_epoch = 6
            with mock.patch.object(model_client, "transcribe_wav", return_value={"text": "嗯，呃……"}), \
                    mock.patch.object(api, "submit", side_effect=AssertionError("filler must not submit")), \
                    mock.patch.object(api, "_schedule_continuous_relisten") as sr:
                api._voice_worker(str(self._wav(td)), 1.0)
            st = api.get_state()
            self.assertTrue(st["continuous"])
            self.assertEqual(st["mode"], "continuous")
            self.assertIn("只听到语气词", st["status"])
            sr.assert_called_once_with(6)

    def test_submit_failure_in_continuous_keeps_mode_and_reschedules(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            with api.lock:
                api.state.update({"continuous": True, "mode": "continuous", "voice_busy": True})
                api._continuous_epoch = 7
            with mock.patch.object(model_client, "transcribe_wav", return_value={"text": "打开计算器"}), \
                    mock.patch.object(api, "submit", return_value={"ok": False, "error": "上一条指令还在执行"}), \
                    mock.patch.object(api, "_schedule_continuous_relisten") as sr:
                api._voice_worker(str(self._wav(td)), 1.0)
            st = api.get_state()
            self.assertTrue(st["continuous"])
            self.assertEqual(st["mode"], "continuous")
            self.assertEqual(st["status_kind"], "info")
            self.assertIn("已继续聆听", st["status"])
            sr.assert_called_once_with(7)

    def test_recorder_error_in_continuous_keeps_mode_and_reschedules(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)

            class BrokenRecorder:
                def stop(self):
                    raise RuntimeError("mic disconnected")

            with api.lock:
                api.state.update({"continuous": True, "mode": "continuous",
                                  "voice_recording": True, "voice_busy": False})
                api._continuous_epoch = 8
                api._recorder = BrokenRecorder()
                api._voice_stopping = False
            with mock.patch.object(api, "_schedule_continuous_relisten") as sr:
                r = api.voice_stop()
            st = api.get_state()
            self.assertFalse(r["ok"])
            self.assertTrue(r["recoverable"])
            self.assertTrue(st["continuous"])
            self.assertEqual(st["mode"], "continuous")
            self.assertEqual(st["status_kind"], "info")
            self.assertIn("已继续聆听", st["status"])
            sr.assert_called_once_with(8)

    def test_asr_exception_in_single_mode_still_reports_error(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            with api.lock:
                api.state.update({"continuous": False, "mode": "single", "voice_busy": True})
            with mock.patch.object(model_client, "transcribe_wav", side_effect=RuntimeError("boom")), \
                    mock.patch.object(api, "_win_show"):
                api._voice_worker(str(self._wav(td)), 1.0)
            st = api.get_state()
            self.assertFalse(st["continuous"])
            self.assertEqual(st["phase"], "error")
            self.assertEqual(st["status_kind"], "error")


class SmartCorrectionTests(unittest.TestCase):
    def _cfg(self):
        cfg = config.default_config()
        cfg["voice"]["smart_correction"] = True
        cfg["voice"]["hotwords"] = ["常用词甲", "常用词乙"]
        cfg["model"]["route"] = "cloud"
        return cfg

    def test_enabled_by_default_and_explicit_disable_never_calls_model(self):
        cfg = config.default_config()
        self.assertTrue(cfg["voice"]["llm_correction"])
        cfg["voice"]["llm_correction"] = False
        with mock.patch.object(model_client, "ask_text_json") as ask:
            r = model_client.correct_transcript(cfg, "点击清空内容")
        ask.assert_not_called()
        self.assertFalse(r["attempted"])
        self.assertEqual(r["text"], "点击清空内容")

    def test_cloud_correction_fixes_homophone_and_includes_hotwords(self):
        cfg = self._cfg()
        raw = "现在你点开山汤示例词"
        with mock.patch.object(model_client, "ask_text_json", return_value='{"text":"现在你点开常用词甲"}') as ask:
            r = model_client.correct_transcript(cfg, raw, hotwords=cfg["voice"]["hotwords"])
        self.assertTrue(r["ok"])
        self.assertTrue(r["changed"])
        self.assertEqual(r["text"], "现在你点开常用词甲")
        prompt = ask.call_args.args[2]
        self.assertIn("常用词甲", prompt)
        self.assertIn(raw, prompt)
        self.assertNotIn("wav", prompt.lower())

    def test_cloud_correction_error_returns_original_text(self):
        cfg = self._cfg()
        raw = "点击清空内容"
        with mock.patch.object(model_client, "ask_text_json", side_effect=RuntimeError("gateway down")):
            r = model_client.correct_transcript(cfg, raw)
        self.assertFalse(r["ok"])
        self.assertTrue(r["attempted"])
        self.assertEqual(r["text"], raw)
        self.assertFalse(r["changed"])
        self.assertNotIn("gateway down", r["error"])
        self.assertIn("保留原始", r["error"])

    def test_cloud_correction_rejects_wild_rewrite(self):
        cfg = self._cfg()
        raw = "点击清空内容"
        huge = "点击清空内容然后打开浏览器并发送消息" * 8
        with mock.patch.object(model_client, "ask_text_json", return_value=json.dumps({"text": huge}, ensure_ascii=False)):
            r = model_client.correct_transcript(cfg, raw)
        self.assertEqual(r["text"], raw)
        self.assertFalse(r["changed"])
        self.assertIn("幅度过大", r["error"])

    def test_intranet_and_local_model_never_call_cloud_correction(self):
        raw = "点击清空内容"
        cfg = self._cfg()
        cfg["network"]["mode"] = "intranet"
        with mock.patch.object(model_client, "ask_text_json") as ask:
            r = model_client.correct_transcript(cfg, raw)
        ask.assert_not_called()
        self.assertEqual(r["text"], raw)
        cfg = self._cfg()
        cfg["model"]["route"] = "local"
        with mock.patch.object(model_client, "ask_text_json") as ask:
            r = model_client.correct_transcript(cfg, raw)
        ask.assert_not_called()
        self.assertEqual(r["text"], raw)

    def test_voice_worker_submits_raw_text_and_does_not_call_llm_before_local_route(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            api = webui.DesktopWebApi(cfg)
            wav = Path(td) / "v.wav"
            wav.write_bytes(b"x")
            with api.lock:
                api.state.update({"continuous": False, "mode": "single", "voice_busy": True})
            with mock.patch.object(model_client, "transcribe_wav", return_value={"text": "山汤示例词", "route": "sensevoice"}), \
                    mock.patch.object(model_client, "correct_transcript") as corr, \
                    mock.patch.object(api, "submit", return_value={"ok": True}) as sub:
                api._voice_worker(str(wav), 1.0)
            corr.assert_not_called()
            sub.assert_called_once_with("山汤示例词")

    def test_voice_worker_applies_user_correction_table_before_submit(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            cfg["voice"]["asr_corrections"] = {"山汤示例词": "常用词甲"}
            api = webui.DesktopWebApi(cfg)
            wav = Path(td) / "v.wav"
            wav.write_bytes(b"x")
            with api.lock:
                api.state.update({"continuous": False, "mode": "single", "voice_busy": True})
            with mock.patch.object(model_client, "transcribe_wav", return_value={"text": "山汤示例词", "route": "sensevoice"}), \
                    mock.patch.object(model_client, "correct_transcript") as corr, \
                    mock.patch.object(api, "submit", return_value={"ok": True}) as sub:
                api._voice_worker(str(wav), 1.0)
            corr.assert_not_called()
            sub.assert_called_once_with("常用词甲")


class ScreenshotMaskTests(unittest.TestCase):
    def test_mask_scales_to_resized_image_and_never_touches_outside(self):
        img = Image.new("RGB", (200, 100), (240, 240, 240))
        rect = agent_mod._mask_overlay_region(img, (100, 50, 100, 40), (400, 200))
        self.assertEqual(rect, [50, 25, 50, 20])
        self.assertNotEqual(img.getpixel((70, 35)), (240, 240, 240))
        self.assertEqual(img.getpixel((70, 35))[0] < 80, True)
        self.assertEqual(img.getpixel((10, 10)), (240, 240, 240))

    def test_agent_capture_screen_masks_own_window_rectangle(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            cfg["screenshot"]["max_edge"] = 1280
            cfg['model']['route'] = 'local'
            hooks = agent_mod.RunHooks(capture_mask_rect=lambda: (100, 50, 100, 40))
            ag = agent_mod.DesktopAgent(cfg, hooks)
            fake = Image.new("RGB", (400, 200), (240, 240, 240))
            with mock.patch("PIL.ImageGrab.grab", return_value=fake):
                shot = ag.capture_screen("r23-mask-test")
            self.assertEqual(shot["overlay_mask_rect"], [100, 50, 100, 40])
            out = Image.open(io.BytesIO(shot["jpeg"])).convert("RGB")
            self.assertLess(sum(out.getpixel((150, 70))), 300)
            self.assertGreater(sum(out.getpixel((20, 20))), 650)

    def test_hooks_never_hide_window_and_mask_hook_returns_rect(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            api = webui.DesktopWebApi(cfg)
            with mock.patch.object(api, "_win_hide", side_effect=AssertionError("must not hide")), \
                    mock.patch.object(api, "_win_show", side_effect=AssertionError("must not show during capture")):
                api._hook_before_capture()
                api._hook_after_capture()
            with mock.patch.object(api, "_rect", return_value=(100, 50, 100, 40)):
                self.assertEqual(api._hook_capture_mask_rect(), (100, 50, 100, 40))

    def test_no_click_through_toggle_and_bar_is_shifted_off_pointer_target(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            api = webui.DesktopWebApi(cfg)
            self.assertFalse(hasattr(api, "_should_click_through_for_execute"))
            import actions as actions_mod
            w, h = 1920, 1080
            px, py = 960, 540
            nx, ny = actions_mod.px_to_norm(px, py, (w, h))
            api._current_plan = {"route": "vision", "actions": [{"action": "click", "x": nx, "y": ny}]}
            api._resolve_hwnd = lambda: 1234
            api._rect = lambda: (800, 480, 500, 120)
            calls = []
            def fake_swp(*a):
                calls.append(a)
                return 1
            with mock.patch.object(webui, "_screen_size", return_value=(w, h)), \
                    mock.patch.object(webui.user32, "SetWindowPos", side_effect=fake_swp), \
                    mock.patch.object(webui, "_error_log"), \
                    mock.patch.object(api, "_sync_overlay_anchor"):
                info = api._shift_window_away_from_pointer_targets()
            self.assertIsNotNone(info)
            self.assertNotEqual(info["to"], [800, 480])
            rect = info["to"] + [500, 120]
            self.assertFalse(rect[0] <= px < rect[0] + rect[2] and rect[1] <= py < rect[1] + rect[3])
            self.assertTrue(calls)
            # Window stays visible/interactive: no click-through/make-transparent toggling.
            self.assertFalse(hasattr(webui, "_should_click_through_for_execute"))
            with mock.patch.object(api, "_win_hide", side_effect=AssertionError("must not hide")):
                api._hook_before_execute()
                api._hook_after_execute()


class VoiceSettingsTests(unittest.TestCase):
    def test_toggle_and_hotwords_persist_and_normalize(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            path = Path(td) / "desktop-agent.json"
            api = webui.DesktopWebApi(cfg, str(path))
            self.assertTrue(api.get_state()["voice_smart_correction"])
            r = api.set_voice_smart_correction(False)
            self.assertTrue(r["ok"], r)
            self.assertFalse(api.get_state()["voice_smart_correction"])
            r = api.set_voice_smart_correction(True)
            self.assertTrue(r["ok"], r)
            r = api.set_voice_hotwords("常用词甲、常用词乙，常用词丙; 常用词甲")
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["hotwords"], ["常用词甲", "常用词乙", "常用词丙"])
            disk = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(disk["voice"]["llm_correction"])
            self.assertEqual(disk["voice"]["hotwords"], ["常用词甲", "常用词乙", "常用词丙"])
            # persist across reload
            cfg2 = config.load_config(path)
            self.assertTrue(cfg2["voice"]["llm_correction"])
            self.assertEqual(cfg2["voice"]["hotwords"], ["常用词甲", "常用词乙", "常用词丙"])


if __name__ == "__main__":
    unittest.main()
