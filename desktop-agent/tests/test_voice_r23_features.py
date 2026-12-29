#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r23 feature-level regression tests (router/guard/resampler/draw/retry/TTS)."""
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
REPO = ROOT.parent
for p in (str(ROOT), str(REPO / "src-python")):
    if p not in sys.path:
        sys.path.insert(0, p)

import actions  # noqa: E402
import audio_resample  # noqa: E402
import config  # noqa: E402
import model_client  # noqa: E402
import router  # noqa: E402
import scriptgen  # noqa: E402
import voice_guard  # noqa: E402
import webui  # noqa: E402


class RouterR23Tests(unittest.TestCase):
    def _route(self, text):
        return router.route_fast(text, config.default_config())

    def test_scroll_variants_and_tab_close(self):
        for text, want in (("继续往下滑", "down"), ("多拉一点慢慢滚动", "down"), ("往下滑一点", "down"),
                           ("向上翻", "up")):
            r = self._route(text)
            self.assertIsNotNone(r, text)
            self.assertEqual(r["actions"][0]["action"], "scroll")
            self.assertEqual(r["actions"][0]["direction"], want)
        self.assertGreaterEqual(self._route("多拉一点慢慢滚动")["actions"][0]["amount"], 4)
        r = self._route("关闭当前的标签页不要关闭整个窗口")
        self.assertEqual(r["actions"], [{"action": "browser_tab_close", "site": ""}])
        self.assertTrue(r['local_only_action'])
        r = self._route("关闭窗口")
        self.assertEqual(r["actions"][0]["action"], "window_close")
        self.assertTrue(any(a["action"] == "draw" and a["kind"] == "flower"
                            for a in self._route("画朵花给我看看")["actions"]))

    def test_send_bare_command_and_truncation_keeps_settext(self):
        self.assertFalse(voice_guard.is_ignorable_fragment("发送"))
        self.assertTrue(voice_guard.has_explicit_send_intent("发送"))
        self.assertEqual(self._route("发送")["actions"], [{"action": "key", "keys": "enter"}])
        a = [{"action": "settext", "target": 5, "target_label": "发送消息", "text": "你好"},
             {"action": "key", "keys": "enter"}]
        kept, note = voice_guard.truncate_unintended_send("帮我在聊天框写你好", a)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["action"], "settext")
        self.assertIn("未自动发送", note)
        self.assertEqual(voice_guard.truncate_unintended_send("写你好然后发送", a)[0], a)

    def test_new_actions_validate_and_capexample(self):
        cfg = config.default_config()
        cfg["safety"]["allowed_actions"] = ["draw"]
        a = actions.validate_action({"action": "draw", "kind": "flower", "x": 500, "y": 400,
                                     "size": 300, "duration_ms": 5000}, cfg)
        self.assertEqual(a["kind"], "flower")
        with self.assertRaises(actions.ActionPlanError):
            actions.validate_action({"action": "draw", "kind": "not-a-kind"}, cfg)


class AudioAndConfigR23Tests(unittest.TestCase):
    def test_resampler_attenuates_8k_and_preserves_440(self):
        import numpy as np
        fs = 48000
        t = np.arange(fs * 2) / fs
        x = 0.5 * np.sin(2 * np.pi * 440 * t) + 0.5 * np.sin(2 * np.pi * 8000 * t)
        pcm = (x * 32767).astype("<i2").tobytes()
        out, info = audio_resample.resample_pcm16_16k(pcm, fs, normalise=False)
        y = np.frombuffer(out, dtype="<i2").astype(float) / 32768.0
        self.assertEqual(len(y), 32000)
        self.assertEqual(info["method"], "fir-decimate-3")

        def amp(a, fr, rate):
            w = np.hanning(len(a)); sp = np.abs(np.fft.rfft(a * w)); f = np.fft.rfftfreq(len(a), 1 / rate)
            return sp[np.argmin(abs(f - fr))] / w.sum() * 2
        a440 = amp(y, 440, 16000) / amp(x, 440, fs)
        a8k = amp(y, 8000, 16000) / max(1e-12, amp(x, 8000, fs))
        self.assertGreater(a440, 0.95)
        self.assertLess(20 * np.log10(max(1e-12, a8k)), -40)

    def test_legacy_allowed_actions_union_only_and_grants_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "desktop-agent.json"
            p.write_text(json.dumps({"safety": {
                "allowed_actions": ["click", "move", "scroll", "type", "key", "hotkey", "open", "wait", "ask", "done"],
                "permanent_grant_enabled": True, "permanent_grant_categories": ["send"],
            }}), encoding="utf-8")
            cfg = config.load_config(p)
            self.assertIn("draw", cfg["safety"]["allowed_actions"])
            self.assertTrue(cfg["safety"]["permanent_grant_enabled"])
            self.assertEqual(cfg["safety"]["permanent_grant_categories"], ["send"])


class RetryDrawTtsR23Tests(unittest.TestCase):
    def test_retry_retains_and_clears_last_wav(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config(); cfg["data_dir"] = td
            api = webui.DesktopWebApi(cfg)
            wav = Path(td) / "voice" / "voice-test.wav"
            wav.parent.mkdir(parents=True, exist_ok=True); wav.write_bytes(b"RIFF")
            api.state["voice_busy"] = True
            with mock.patch.object(model_client, "transcribe_wav", side_effect=model_client.VoiceUnavailable("timeout")):
                api._voice_worker(str(wav), 1.0)
            st = api.get_state()
            self.assertTrue(st["voice_can_retry"])
            self.assertTrue(Path(st["last_voice_wav"]).is_file())
            retry_wav = st["last_voice_wav"]
            with mock.patch.object(model_client, "transcribe_wav", return_value={"text": "打开计算器", "route": "sensevoice"}), \
                    mock.patch.object(api, "submit", return_value={"ok": True}) as sub:
                api._voice_worker(retry_wav, 1.0)
            self.assertFalse(api.get_state()["voice_can_retry"])
            self.assertEqual(sub.call_args.args[0], "打开计算器")

    def test_draw_recording_compiles_to_supported_workflow_node(self):
        rec = {"id": "r23-draw-compile", "steps": [{"step": 0, "action": "draw", "kind": "flower",
                                                    "x": 500, "y": 410, "size": 300, "duration_ms": 6500}]}
        with tempfile.TemporaryDirectory() as td:
            r = scriptgen.compile_recording(rec, td)
            wf = json.loads((Path(td) / "workflow.json").read_text(encoding="utf-8"))
            self.assertIn("system.log", [n["data"]["activityType"] for n in wf["nodes"]])
            self.assertIn("'action': 'draw'", (Path(td) / "replay.py").read_text(encoding="utf-8"))
            self.assertEqual(r["counts"]["py_steps"], 1)

    def test_cloud_config_never_exposes_key(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config(); cfg["data_dir"] = td
            api = webui.DesktopWebApi(cfg, str(Path(td) / "cfg.json"))
            r = api.set_voice_cloud_config({"base_url": "http://127.0.0.1:3999/v1", "api_key": "unit-test-only-token",
                                            "model": "test-asr", "timeout_sec": 8})
            self.assertTrue(r["ok"])
            state = api.get_state()
            self.assertTrue(state["voice_cloud_key_set"])
            self.assertNotIn("unit-test-only-token", json.dumps(state, ensure_ascii=False))

    def test_tts_reads_ask_bubble(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config(); cfg["data_dir"] = td; cfg["voice"]["tts_enabled"] = True
            api = webui.DesktopWebApi(cfg)
            api.state.update({"busy": True, "phase": "thinking"})
            sp = mock.Mock(return_value=True)
            fake = types.SimpleNamespace(speak=sp, status=lambda: {})
            with mock.patch.object(api.agent, "run", return_value={"ok": True, "route": "vision", "say": "",
                                                                   "actions": [{"action": "ask", "text": "你想打开哪个软件？"}],
                                                                   "executed": 0}):
                # sapi_tts is imported lazily; inject a tiny fake module.
                with mock.patch.dict(sys.modules, {"sapi_tts": fake}), \
                        mock.patch.object(api, "_win_show"), mock.patch.object(api, "_schedule_continuous_relisten"):
                    api._run_worker("帮我想想")
            self.assertEqual(sp.call_count, 1)
            self.assertIn("你想打开哪个软件", sp.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
