#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r13/r15 regressions: local ASR defaults & migration, Chinese numerals, 0-step
recording cleanup, local-UIA skip/ambiguity diagnostics."""
from __future__ import annotations

import json
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import model_client  # noqa: E402
import router  # noqa: E402
import script_recorder  # noqa: E402
import uia_snapshot  # noqa: E402
import webui  # noqa: E402


def _wav(p: Path) -> Path:
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    return p


class VoiceRouteConfigTests(unittest.TestCase):
    def test_default_is_local_sensevoice(self):
        cfg = config.default_config()
        self.assertEqual(cfg["voice"]["route"], "sensevoice")
        self.assertEqual(cfg["voice_route_version"], 3)

    def test_legacy_v1_cloud_default_migrates_to_sensevoice(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "old-config.json"
            p.write_text(json.dumps({"voice": {"enabled": True, "route": "cloud", "cloud": {"endpoint": ""}}}), encoding="utf-8")
            self.assertEqual(config.load_config(p)["voice"]["route"], "sensevoice")

    def test_v2_sapi_default_migrates_to_sensevoice(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v2-sapi.json"
            p.write_text(json.dumps({"voice_route_version": 2, "voice": {"route": "sapi"}}), encoding="utf-8")
            self.assertEqual(config.load_config(p)["voice"]["route"], "sensevoice")

    def test_v2_explicit_cloud_is_kept_after_reload_and_save(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "cfg.json"
            p.write_text(json.dumps({"voice_route_version": 2, "voice": {"route": "cloud"}}), encoding="utf-8")
            loaded = config.load_config(p)
            self.assertEqual(loaded["voice"]["route"], "cloud")
            saved = config.save_config(loaded, p)
            data = json.loads(saved.read_text(encoding="utf-8"))
            self.assertEqual(data["voice_route_version"], 3)
            self.assertEqual(config.load_config(saved)["voice"]["route"], "cloud")

    def test_v3_explicit_sapi_is_preserved(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "v3-sapi.json"
            cfg = config.default_config()
            cfg["voice"]["route"] = "sapi"
            config.save_config(cfg, p)
            self.assertEqual(config.load_config(p)["voice"]["route"], "sapi")

    def test_old_config_with_explicit_endpoint_does_not_auto_migrate(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "explicit.json"
            p.write_text(json.dumps({"voice": {"route": "cloud", "cloud": {"endpoint": "https://asr.example.invalid/native"}}}), encoding="utf-8")
            self.assertEqual(config.load_config(p)["voice"]["route"], "cloud")

    def test_set_voice_route_persists_and_blocks_cloud_in_intranet(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "web.json"
            cfg = config.default_config()
            cfg["config_path"] = str(p)
            cfg["data_dir"] = str(Path(td) / "data")
            api = webui.DesktopWebApi(cfg, config_path=str(p))
            self.assertEqual(api.get_state()["voice_route"], "sensevoice")
            r = api.set_voice_route("local")
            self.assertTrue(r["ok"], r)
            self.assertEqual(config.load_config(p)["voice"]["route"], "local")
            self.assertTrue(api.set_network_mode("intranet")["ok"])
            self.assertEqual(api.cfg["voice"]["route"], "sensevoice")
            self.assertFalse(api.set_voice_route("cloud")["ok"])


class OfflineSapiAsrTests(unittest.TestCase):
    def test_default_route_dispatches_to_sapi_and_never_calls_cloud(self):
        with tempfile.TemporaryDirectory() as td:
            wav = _wav(Path(td) / "t.wav")
            cfg = config.default_config()
            cfg["voice"]["route"] = "sapi"
            fake = {"text": "点击点一下我", "route": "sapi", "endpoint": "local-sapi",
                    "model": "Windows SAPI", "elapsed_ms": 5, "bytes": wav.stat().st_size}
            with mock.patch("sapi_asr.transcribe_wav_sapi", return_value=fake) as m, \
                    mock.patch.object(model_client, "_post_cloud", side_effect=AssertionError("cloud must not be called")):
                r = model_client.transcribe_wav(cfg, wav)
            self.assertEqual(r["route"], "sapi")
            self.assertEqual(r["text"], "点击点一下我")
            m.assert_called_once()
            self.assertEqual(m.call_args.kwargs.get("timeout_sec"), 30.0)

    def test_sapi_failure_is_voice_unavailable_without_cloud_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            wav = _wav(Path(td) / "t.wav")
            cfg = config.default_config()
            cfg["voice"]["route"] = "sapi"
            with mock.patch("sapi_asr.transcribe_wav_sapi", side_effect=RuntimeError("no recognizer")), \
                    mock.patch.object(model_client, "_post_cloud", side_effect=AssertionError("cloud must not be called")):
                with self.assertRaises(model_client.VoiceUnavailable) as cm:
                    model_client.transcribe_wav(cfg, wav)
            self.assertIn("本机离线语音识别不可用", str(cm.exception))

    def test_non_dashscope_gateway_uses_openai_audio_endpoint_not_native_path(self):
        with tempfile.TemporaryDirectory() as td:
            wav = _wav(Path(td) / "t.wav")
            cfg = config.default_config()
            cfg["voice"]["route"] = "cloud"
            cfg["voice"]["cloud"].update(base_url="http://127.0.0.1:3425/v1", api_key="k-test")
            captured = {}

            def fake_post(url, data, headers, timeout, *, label=""):
                captured.update(url=url, data=data, headers=headers, label=label)
                return 200, json.dumps({"text": "等待二百毫秒"}).encode("utf-8"), url

            with mock.patch.object(model_client, "_post_cloud", side_effect=fake_post):
                r = model_client.transcribe_wav(cfg, wav)
            self.assertEqual(captured["url"], "http://127.0.0.1:3425/v1/audio/transcriptions")
            self.assertIn("multipart/form-data", captured["headers"]["Content-Type"])
            self.assertIn(b'name="model"', captured["data"])
            self.assertIn(b"qwen-audio-3.0-asr-flash", captured["data"])
            self.assertEqual(r["route"], "cloud")
            self.assertEqual(r["protocol"], "openai_audio")
            self.assertEqual(r["text"], "等待二百毫秒")

    def test_dashscope_official_still_uses_native_protocol(self):
        cfg = config.default_config()
        cfg["voice"]["route"] = "cloud"
        cfg["voice"]["cloud"].update(base_url="https://dashscope.aliyuncs.com/compatible-mode/v1", api_key="k")
        url, model, key, _timeout, _path, protocol = model_client._voice_cloud_target(cfg)
        self.assertEqual(protocol, "dashscope_native")
        self.assertEqual(url, "https://dashscope.aliyuncs.com/api/v1/services/aigc/multimodal-generation/generation")


class ChineseNumeralRouterTests(unittest.TestCase):
    def test_cn_numbers(self):
        self.assertEqual(router._cn_or_int("二百"), 200)
        self.assertEqual(router._cn_or_int("两百"), 200)
        self.assertEqual(router._cn_or_int("两"), 2)
        self.assertEqual(router._cn_or_int("十五"), 15)
        self.assertEqual(router._cn_or_int("二百零五"), 205)
        self.assertEqual(router._cn_or_int("一千零一"), 1001)
        self.assertIsNone(router._cn_or_int("abc"))

    def test_sapi_text_routes_fast(self):
        r = router.route_fast("等待二百毫秒")
        self.assertIsNotNone(r, "中文数字 wait should be a fast local command")
        self.assertEqual(r["route"], "fast")
        self.assertEqual(r["actions"][0], {"action": "wait", "ms": 200})
        r2 = router.route_fast("等待两秒")
        self.assertIsNotNone(r2)
        self.assertEqual(r2["actions"][0]["ms"], 2000)
        r3 = router.route_fast("向下滚动三格")
        self.assertIsNotNone(r3)
        self.assertEqual(r3["actions"][0]["amount"], 3)


class ZeroStepRecordingCleanupTests(unittest.TestCase):
    def test_stop_zero_steps_ends_active_session_and_archives_failed(self):
        with tempfile.TemporaryDirectory() as td:
            paths = {"root": td, "scripts": str(Path(td) / "scripts")}
            st = script_recorder.start_session(paths, "empty")
            self.assertTrue(st["ok"])
            self.assertTrue(script_recorder.status(paths)["active"])
            out = script_recorder.finish_session(paths)
            self.assertFalse(out["ok"])
            self.assertTrue(out.get("recording_ended"))
            self.assertIn("已结束录制", out["error"])
            self.assertFalse(script_recorder.status(paths)["active"])
            self.assertFalse(script_recorder.session_path(paths).exists())
            self.assertTrue(Path(out["failed_archive"]).is_file())
            # can immediately start a fresh recording after the failure
            self.assertTrue(script_recorder.start_session(paths, "again")["ok"])
            script_recorder.discard_session(paths)


class LocalUiaDiagnosticsTests(unittest.TestCase):
    @staticmethod
    def _snap(*names):
        els = []
        for i, name in enumerate(names, 1):
            els.append({"num": i, "controlType": "Button", "name": name,
                        "automationId": f"b{i}", "patterns": ["Invoke"], "isPassword": False,
                        "descriptor": {"window": {"hwnd": 1}, "path": [], "strict": True}})
        return {"window": {"hwnd": 1, "title": "T"}, "elements": els, "truncated": False, "node_count": len(els) + 1}

    def test_ambiguous_and_not_found_have_distinct_diag(self):
        snap = self._snap("保存", "保存")
        diag = {}
        self.assertIsNone(uia_snapshot.try_local_click("点击 保存", snapshot=snap, diag=diag))
        self.assertEqual(diag.get("reason"), "ambiguous")
        self.assertEqual(diag.get("count"), 2)
        diag2 = {}
        self.assertIsNone(uia_snapshot.try_local_click("点击 没有", snapshot=self._snap("保存"), diag=diag2))
        self.assertEqual(diag2.get("reason"), "not_found")

    def test_ambiguous_click_stops_before_vision_and_audits_skip(self):
        import agent as agent_mod
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            cfg["model"] = {"route": "local", "provider": "openai_compatible",
                            "base_url": "http://127.0.0.1:9/v1", "model": "fake-vlm"}
            cfg["uia_snapshot"] = True
            ag = agent_mod.DesktopAgent(cfg)
            snap = self._snap("保存", "保存")
            with mock.patch.object(agent_mod, "route_fast", return_value=None), \
                    mock.patch.object(uia_snapshot, "capture", return_value=snap), \
                    mock.patch.object(agent_mod, "ask_vision", side_effect=AssertionError("ambiguous must not reach vision")):
                res = ag.run("点击 保存")
            self.assertFalse(res.get("ok"))
            self.assertEqual(res.get("error_code"), "E_UIA_AMBIGUOUS")
            self.assertIn("2 个同名按钮", res.get("error", ""))
            audit = Path(res.get("audit_file") or ag.paths["audit"]).read_text(encoding="utf-8")
            rows = [json.loads(line) for line in audit.splitlines() if line.strip()]
            skips = [r for r in rows if r.get("phase") == "local_uia_skip"]
            self.assertTrue(skips, rows)
            self.assertEqual(skips[-1].get("reason"), "ambiguous")
            self.assertEqual(skips[-1].get("match_count"), 2)

    def test_local_skip_exception_is_audited_then_falls_through(self):
        import agent as agent_mod
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            cfg["model"] = {"route": "local", "provider": "openai_compatible",
                            "base_url": "http://127.0.0.1:9/v1", "model": "fake-vlm"}
            cfg["uia_snapshot"] = True
            ag = agent_mod.DesktopAgent(cfg)

            def fake_capture(*a, **k):
                raise RuntimeError("uia boom")

            def fake_vision(*a, **k):
                return types.SimpleNamespace(raw_text='{"say":"视觉回答","actions":[]}', endpoint="127.0.0.1:9",
                                             provider="fake", model="fake-vlm", route="local", elapsed_ms=1,
                                             prompt_chars=0)

            def fake_screen(run_id):
                return {"jpeg": b"fakejpeg", "jpeg_bytes": 8, "sha256": "0" * 64,
                        "model_width": 100, "model_height": 100, "screen_width": 100, "screen_height": 100,
                        "retained_path": ""}

            with mock.patch.object(agent_mod, "route_fast", return_value=None), \
                    mock.patch.object(uia_snapshot, "capture", side_effect=fake_capture), \
                    mock.patch.object(agent_mod, "ask_vision", side_effect=fake_vision), \
                    mock.patch.object(ag, "capture_screen", side_effect=fake_screen):
                res = ag.run("点击 不存在")
            self.assertTrue(res.get("ok"), res)
            self.assertEqual(res.get("route"), "vision")
            rows = [json.loads(l) for l in Path(res.get("audit_file") or ag.paths["audit"]).read_text(encoding="utf-8").splitlines() if l.strip()]
            skips = [r for r in rows if r.get("phase") == "local_uia_skip"]
            self.assertEqual(skips[-1].get("reason"), "snapshot_exception")
            self.assertEqual(skips[-1].get('error'),'控件摘要不可用')
            self.assertNotIn('uia boom',str(skips))


if __name__ == "__main__":
    unittest.main(verbosity=2)
