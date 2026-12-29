"""Phase 4 UI/UX + voice interaction tests.

No microphone, GUI, network, real model or Office process is used. All endpoints
point to closed loopback ports; every claim about barge-in / adaptive endpoint /
history / file preview is backed by a real local call or a real PCM/file fixture.
"""
from __future__ import annotations

import array
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT / "desktop-agent"), str(ROOT / "src-python"),
          str(ROOT / "vendor/tauri-plugin-py-runtime/python-sdk")):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_runtime
import config
import endpoint_vad
import native_bridge
import voice_input
import webui


class _ApiBase(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="p4uv_", ignore_cleanup_errors=True)
        self.addCleanup(self.tmp_obj.cleanup)
        self.tmp = Path(self.tmp_obj.name)
        self.data = self.tmp / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        cfg = config.default_config()
        cfg["data_dir"] = str(self.data)
        cfg["model"] = dict(cfg.get("model") or {}, route="local", provider="openai_compatible",
                            base_url="http://127.0.0.1:9/v1", model="", api_key="", timeout_sec=5)
        self.settings = self.tmp / "settings.json"
        self.api = webui.DesktopWebApi(cfg, str(self.settings))
        for name in ("_win_show", "_resolve_hwnd", "_sync_overlay_anchor", "_bubble"):
            self.enterContext(patch.object(self.api, name, return_value=None))
        self.addCleanup(self._cleanup_api)

    def _cleanup_api(self):
        try:
            self.api.agent.stop.request_stop("test_teardown")
        except Exception:
            pass
        worker = getattr(self.api, "worker", None)
        if worker is not None and worker.is_alive():
            worker.join(timeout=4.0)


class ConfigAndThemeTests(_ApiBase):
    def test_defaults_include_phase4_fields_and_legacy_config_merges_them(self):
        cfg = config.default_config()
        self.assertEqual(cfg["ui"]["theme"], "dark")
        self.assertIs(cfg["voice"]["endpoint_adaptive"], True)
        self.assertEqual(cfg["ui"]["answer_font_size"], 14)
        # A legacy JSON file without the new keys must load with safe defaults.
        self.settings.write_text(json.dumps({"ui": {"edge_snap": False}, "voice": {"silence_ms": 900}}),
                                 encoding="utf-8")
        loaded = config.load_config(self.settings)
        self.assertEqual(loaded["ui"]["theme"], "dark")
        self.assertIs(loaded["voice"]["endpoint_adaptive"], True)
        self.assertIs(loaded["ui"]["edge_snap"], False)
        self.assertEqual(loaded["voice"]["silence_ms"], 900)
        # Save/reload keeps the explicit values.
        loaded["ui"]["theme"] = "light"
        loaded["voice"]["endpoint_adaptive"] = False
        config.save_config(loaded, self.settings)
        again = config.load_config(self.settings)
        self.assertEqual(again["ui"]["theme"], "light")
        self.assertIs(again["voice"]["endpoint_adaptive"], False)

    def test_theme_setter_validates_persists_and_failure_keeps_old_value(self):
        self.assertEqual(self.api.get_state()["ui_theme"], "dark")
        for bad in ("blue", "", None, 1, ["light"]):
            r = self.api.set_ui_theme(bad)
            self.assertFalse(r["ok"], bad)
            self.assertEqual(self.api.get_state()["ui_theme"], "dark")
        with patch.object(webui, "save_config", side_effect=OSError("disk full")):
            r = self.api.set_ui_theme("light")
        self.assertFalse(r["ok"])
        self.assertEqual(self.api.get_state()["ui_theme"], "dark")
        self.assertEqual(self.api.cfg["ui"]["theme"], "dark")
        r = self.api.set_ui_theme("light")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["state"]["ui_theme"], "light")
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8"))["ui"]["theme"], "light")
        # A fresh process (fresh DesktopWebApi using the saved file) sees light.
        reloaded_cfg = config.load_config(self.settings)
        self.assertEqual(reloaded_cfg["ui"]["theme"], "light")
        self.assertTrue(self.api.set_ui_theme("dark")["ok"])
        self.assertEqual(self.api.get_state()["ui_theme"], "dark")

    def test_new_bridge_methods_are_whitelisted_and_not_start_methods(self):
        for m in ("set_ui_theme", "set_subtitle_size", "preview_file"):
            self.assertIn(m, self.api._JS_API_METHODS)
            self.assertIn(m, native_bridge._METHODS)
            self.assertNotIn(m, native_bridge._START_METHODS)
        before = self.api.get_state()
        for field in ("ui_theme", "voice_endpoint_adaptive", "voice_tts_speaking", "subtitle_size", "history"):
            self.assertIn(field, before)
        html = (ROOT / "desktop-agent/web/index.html").read_text(encoding="utf-8")
        browser = html.split("const bridgeMethods = [", 1)[1].split("];", 1)[0]
        for m in ("set_ui_theme", "set_subtitle_size", "preview_file"):
            self.assertIn(f"'{m}'", browser)

    def test_idle_ticket_invalidates_when_history_or_speech_state_changes(self):
        first = self.api.get_state("idle:")
        ticket = first["idle_ticket"]
        self.assertEqual(self.api.get_state(ticket).get("unchanged"), True)
        self.api._history_record("新指令")
        changed = self.api.get_state(ticket)
        self.assertNotIn("unchanged", changed)
        self.assertEqual(changed["history"][0]["instruction"], "新指令")

    def test_voice_preferences_optional_adaptive_keeps_legacy_two_arg_calls(self):
        st = self.api.get_state()
        self.assertIs(st["voice_endpoint_adaptive"], True)
        self.assertFalse(self.api.set_voice_preferences(True, 900, "yes")["ok"])
        self.assertTrue(self.api.set_voice_preferences(True, 900)["ok"])
        st = self.api.get_state()
        self.assertTrue(st["voice_review_before_send"])
        self.assertEqual(st["voice_silence_ms"], 900)
        self.assertIs(st["voice_endpoint_adaptive"], True, "旧两参数调用不得改变自然端点开关")
        r = self.api.set_voice_preferences(True, 900, False)
        self.assertTrue(r["ok"], r)
        self.assertIs(r["state"]["voice_endpoint_adaptive"], False)
        saved = json.loads(self.settings.read_text(encoding="utf-8"))["voice"]
        self.assertIs(saved["endpoint_adaptive"], False)
        with patch.object(webui, "save_config", side_effect=OSError("disk")):
            self.assertFalse(self.api.set_voice_preferences(True, 900, True)["ok"])
        self.assertIs(self.api.get_state()["voice_endpoint_adaptive"], False)
        with self.api.lock:
            self.api.state["busy"] = True
        self.assertFalse(self.api.set_voice_preferences(True, 900, True)["ok"])
        with self.api.lock:
            self.api.state["busy"] = False
        self.assertIs(self.api.get_state()["voice_endpoint_adaptive"], False)

    def test_subtitle_size_validates_persists_updates_reader_and_failure_is_atomic(self):
        self.assertEqual(self.api.get_state()["subtitle_size"], 14)
        for bad in (11, 25, 0, -1, True, "16", 16.0, None):
            r = self.api.set_subtitle_size(bad)
            self.assertFalse(r["ok"], repr(bad))
            self.assertEqual(self.api.get_state()["subtitle_size"], 14)
        r = self.api.set_subtitle_size(20)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["state"]["subtitle_size"], 20)
        self.assertEqual(r["state"]["reader"]["font_size"], 20)
        self.assertEqual(json.loads(self.settings.read_text(encoding="utf-8"))["ui"]["answer_font_size"], 20)
        # Existing answer reader gets a new seq so the panel repaints the new size.
        self.api._reader.text = "一段回答"
        self.api._reader.key = "reply-p4"
        seq = self.api._reader.seq
        r = self.api.set_subtitle_size(16)
        self.assertTrue(r["ok"], r)
        self.assertGreater(self.api._reader.seq, seq)
        self.assertEqual(self.api._reader.font_size, 16)
        self.assertEqual(r["state"]["reader"]["font_size"], 16)
        with patch.object(webui, "save_config", side_effect=OSError("disk")):
            self.assertFalse(self.api.set_subtitle_size(22)["ok"])
        self.assertEqual(self.api.get_state()["subtitle_size"], 16)
        self.assertEqual(self.api.cfg["ui"]["answer_font_size"], 16)
        with self.api.lock:
            self.api.state["busy"] = True
        self.assertFalse(self.api.set_subtitle_size(18)["ok"])
        with self.api.lock:
            self.api.state["busy"] = False
        self.assertEqual(self.api.get_state()["subtitle_size"], 16)
        self.assertFalse(self.api.reader_control("larger", "wrong-key")["ok"])


class HistoryTests(_ApiBase):
    def _run(self, text):
        r = self.api.submit(text)
        self.assertTrue(r["ok"], r)
        self.api.worker.join(timeout=5)
        self.assertFalse(self.api.worker.is_alive(), "worker did not finish")
        return self.api.get_state()

    def test_history_tracks_real_worker_flow_local_review_and_rejected_paths(self):
        ok_result = {"ok": True, "route": "fast", "say": "已打开计算器", "actions": [], "executed": 0,
                     "execution": {"results": [], "unverified": False}}
        with patch.object(self.api.agent, "run", return_value=ok_result) as run:
            st = self._run("打开计算器")
            self.assertEqual(run.call_count, 1)
            hist = st["history"]
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["instruction"], "打开计算器")
            self.assertEqual(hist[0]["reply"], "已打开计算器")
            self.assertIs(hist[0]["ok"], True)
            self.assertIs(hist[0]["pending"], False)
            self.assertTrue(hist[0]["id"].startswith("h"))

            # Failed run is recorded honestly.
            fail_result = {"ok": False, "route": "fast", "error": "没有找到窗口", "say": "",
                           "actions": [], "executed": 0, "execution": {"results": [], "unverified": False}}
            run.return_value = fail_result
            st = self._run("帮我点那个按钮")
            self.assertEqual(st["history"][0]["instruction"], "帮我点那个按钮")
            self.assertIs(st["history"][0]["ok"], False)
            self.assertEqual(st["history"][0]["reply"], "没有找到窗口")
            self.assertEqual(st["history"][1]["instruction"], "打开计算器")

            # Local UI command path (font size) is recorded without any model call.
            calls = run.call_count
            r = self.api.submit("字号调到 20")
            self.assertTrue(r["ok"], r)
            self.assertEqual(run.call_count, calls, "本地字号指令不应进入模型")
            st = self.api.get_state()
            self.assertEqual(st["history"][0]["instruction"], "字号调到 20")
            self.assertIs(st["history"][0]["ok"], True)
            self.assertIn("回答字号", st["history"][0]["reply"])
            self.assertEqual(st["history"][1]["instruction"], "帮我点那个按钮")

            # Flow precheck path is recorded and never starts a worker.
            before = len(self.api.get_state()["history"])
            with patch.object(self.api, "_flow_precheck_submit",
                              return_value={"ok": True, "say": "已打开流程中心"}), \
                    patch.object(self.api, "_run_submission") as submission:
                r = self.api.submit("打开流程中心")
            self.assertTrue(r["ok"], r)
            submission.assert_not_called()
            st = self.api.get_state()
            self.assertEqual(len(st["history"]), before + 1)
            self.assertEqual(st["history"][0]["instruction"], "打开流程中心")
            self.assertEqual(st["history"][0]["reply"], "已打开流程中心")
            self.assertIs(st["history"][0]["ok"], True)

            # Rejected busy submit never enters history.
            before = len(st["history"])
            with self.api.lock:
                self.api.state["busy"] = True
            try:
                r = self.api.submit("执行中被拒绝")
            finally:
                with self.api.lock:
                    self.api.state["busy"] = False
            self.assertFalse(r["ok"])
            self.assertEqual(len(self.api.get_state()["history"]), before)

            # Voice-review send goes through real submit and is recorded once.
            with self.api.lock:
                self.api.state["voice_review"] = True
                self.api._voice_generation = 5
            run.return_value = ok_result
            r = self.api.send_review("核对后的指令", 5)
            self.assertTrue(r["ok"], r)
            self.api.worker.join(timeout=5)
            st = self.api.get_state()
            self.assertEqual(st["history"][0]["instruction"], "核对后的指令")
            self.assertIs(st["history"][0]["ok"], True)
            self.assertEqual(st["history"][1]["instruction"], "打开流程中心")

    def test_history_caps_scrubs_sanitizes_and_is_never_persisted(self):
        for i in range(30):
            self.api._history_record(f"第{i + 1}条指令")
        hist = self.api.get_state()["history"]
        self.assertEqual(len(hist), 24)
        self.assertEqual(hist[0]["instruction"], "第30条指令")
        self.assertEqual(hist[-1]["instruction"], "第7条指令")
        # Secrets and long text are scrubbed/truncated before entering memory/state.
        self.api._history_record("调用 api_key=sk-abcdefghijk123456 帮我看看", reply="token: supersecret")
        head = self.api.get_state()["history"][0]
        self.assertNotIn("sk-abcdefghijk123456", json.dumps(head, ensure_ascii=False))
        self.assertNotIn("supersecret", json.dumps(head, ensure_ascii=False))
        self.assertIn("***", head["instruction"])
        self.assertIn("***", head["reply"])
        long_ins = "长" * 400
        self.api._history_record(long_ins, reply="回" * 400)
        head = self.api.get_state()["history"][0]
        self.assertLessEqual(len(head["instruction"]), 200)
        self.assertLessEqual(len(head["reply"]), 160)
        self.assertEqual(self.api._history_record("   "), "")
        self.assertEqual(len(self.api.get_state()["history"]), 24)
        hid = self.api._history_record("会过期的条目", pending=True)
        self.assertEqual(self.api.get_state()["history"][0]["id"], hid)
        self.api._history_expire(hid)
        self.assertIs(self.api.get_state()["history"][0]["pending"], False)
        self.assertIs(self.api.get_state()["history"][0]["ok"], False)
        # History is memory-only: nothing under data_dir or the settings file stores it.
        self.api.set_ui_theme("dark")  # force a real config write
        self.assertNotIn("history", json.loads(self.settings.read_text(encoding="utf-8")))
        for p in self.data.rglob("*"):
            if p.is_file():
                self.assertNotIn("第30条指令", p.read_text(encoding="utf-8", errors="ignore"))

    def test_history_entry_pending_then_finished_by_worker(self):
        gate = threading.Event()
        seen = {}

        def slow_run(text, **kw):
            seen["busy"] = self.api.state["busy"]
            seen["history"] = self.api.get_state()["history"]
            gate.wait(3)
            return {"ok": True, "route": "fast", "say": "慢回复", "actions": [], "executed": 0,
                    "execution": {"results": [], "unverified": False}}

        with patch.object(self.api.agent, "run", side_effect=slow_run):
            self.assertTrue(self.api.submit("慢指令")["ok"])
            deadline = time.time() + 3
            while "history" not in seen and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(seen.get("busy"))
            self.assertEqual(seen["history"][0]["instruction"], "慢指令")
            self.assertIs(seen["history"][0]["pending"], True)
            self.assertIs(seen["history"][0]["ok"], None)
            gate.set()
            self.api.worker.join(timeout=5)
        st = self.api.get_state()
        self.assertIs(st["history"][0]["pending"], False)
        self.assertIs(st["history"][0]["ok"], True)
        self.assertEqual(st["history"][0]["reply"], "慢回复")


class BargeInTests(_ApiBase):
    def test_tts_state_then_barge_in_waits_for_real_stop_and_starts_mic(self):
        self.api.cfg["voice"]["tts_enabled"] = True
        captured = {}

        def fake_speak(text, on_done=None):
            captured["text"] = text
            captured["on_done"] = on_done
            return True

        with patch("sapi_tts.speak", side_effect=fake_speak):
            self.api._maybe_tts("你好，这是播报", self.api._continuous_epoch)
        self.assertTrue(self.api._tts_speaking)
        self.assertFalse(self.api._tts_done_evt.is_set())
        self.assertTrue(self.api.get_state()["voice_tts_speaking"])
        self.assertEqual(captured["text"], "你好，这是播报")
        self.assertTrue(callable(captured["on_done"]))

        started = threading.Event()
        created = []

        class FakeRecorder:
            def __init__(self, *a, **k):
                created.append(k)
                self.level = 0.0
                self.vad_phase = "listening"
                self.auto_evt = threading.Event()
                self._done_evt = threading.Event()

            def start(self, path):
                started.set()

            def cancel(self):
                self._done_evt.set()
                self.auto_evt.set()

            def stop(self):
                return {"path": "", "duration_sec": 0.0}

        with patch("sapi_tts.stop") as interrupt, patch.object(webui, "MicRecorder", FakeRecorder):
            r = self.api.voice_start()
            self.assertTrue(r["ok"], r)
            self.assertTrue(r.get("barge_in"), r)
            self.assertEqual(interrupt.call_count, 1)
            self.assertEqual(created, [], "播报回调尚未结束前不得打开麦克风")
            self.assertFalse(started.wait(0.25))
            self.assertTrue(self.api.get_state()["voice_tts_speaking"])
            captured["on_done"]()  # real SAPI completion callback
            self.assertFalse(self.api._tts_speaking)
            self.assertTrue(self.api._tts_done_evt.is_set())
            self.assertTrue(started.wait(2.0), "SAPI 真正结束后应自动开始录音")
            deadline = time.time() + 2.0
            while not self.api.get_state()["voice_recording"] and time.time() < deadline:
                time.sleep(0.02)
            st = self.api.get_state()
            self.assertTrue(st["voice_recording"])
            self.assertFalse(st["voice_tts_speaking"])
            self.assertEqual(len(created), 1)
            self.assertIs(created[0].get("endpoint_adaptive"), True)
            self.api.voice_cancel()

    def test_barge_in_timeout_never_opens_mic_while_speech_still_active(self):
        with self.api.lock:
            self.api._tts_speaking = True
            self.api._barge_in_pending = True
        done_evt = Mock()
        done_evt.wait.return_value = True
        with patch.object(self.api, "_tts_done_evt", done_evt), \
                patch.object(webui, "MicRecorder", side_effect=AssertionError("mic must not open")):
            self.api._barge_in_worker(False)
        st = self.api.get_state()
        self.assertFalse(self.api._barge_in_pending)
        self.assertTrue(self.api._tts_speaking)
        self.assertEqual(st["status_kind"], "error")
        self.assertIn("未能及时停止", st["status"])
        self.assertFalse(st["voice_recording"])
        self.assertFalse(st["voice_test_active"])

    def test_voice_test_start_returns_barge_in_instead_of_opening_mic(self):
        with self.api.lock:
            self.api._tts_speaking = True
        spawned = []

        class DummyThread:
            def __init__(self, *a, **k):
                spawned.append((a, k))

            def start(self):
                pass

        with patch("sapi_tts.stop") as interrupt, patch.object(webui.threading, "Thread", DummyThread):
            r = self.api.voice_test_start()
        self.assertTrue(r["ok"], r)
        self.assertTrue(r.get("barge_in"), r)
        self.assertEqual(interrupt.call_count, 1)
        self.assertEqual(len(spawned), 1)
        st = self.api.get_state()
        self.assertFalse(st["voice_test_active"])
        self.assertIn("打断播报", st["status"])
        self.assertTrue(self.api._barge_in_pending)
        # The deferred worker never ran in this test; reset the in-memory flags.
        self.api._barge_in_pending = False
        self.api._tts_speaking = False
        self.api._tts_done_evt.set()

    def test_voice_start_passes_endpoint_adaptive_option_to_recorder(self):
        class FakeRecorder:
            def __init__(self, *a, **k):
                self.kwargs = k
                self.level = 0.0
                self.vad_phase = "listening"
                self.auto_evt = threading.Event()
                self._done_evt = threading.Event()

            def start(self, path):
                pass

            def cancel(self):
                self._done_evt.set()
                self.auto_evt.set()

            def stop(self):
                return {"path": "", "duration_sec": 0.0}

        for expected in (True, False):
            self.api.cfg["voice"]["endpoint_adaptive"] = expected
            created = []

            def factory(*a, **k):
                created.append(k)
                return FakeRecorder()

            with patch.object(webui, "MicRecorder", factory):
                r = self.api.voice_start()
                self.assertTrue(r["ok"], r)
                self.assertEqual(len(created), 1)
                self.assertIs(created[0].get("endpoint_adaptive"), expected)
                self.api.voice_cancel()
                deadline = time.time() + 2
                while self.api.get_state()["voice_recording"] and time.time() < deadline:
                    time.sleep(0.02)


class AdaptiveEndpointTests(unittest.TestCase):
    class FakeVad:
        def window_size(self):
            return 512

        def reset(self):
            pass

        def is_speech(self, samples):
            return max((abs(float(x)) for x in samples), default=0.0) > 0.02

    @staticmethod
    def frame(voiced):
        if voiced:
            vals = array.array("h", [int(1400 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(512)])
            return vals.tobytes()
        return b"\0\0" * 512

    def _feed(self, det, ms, voiced):
        evs = []
        for _ in range(max(1, round(ms / 32.0))):
            evs.extend(det.feed(self.frame(voiced)))
        return evs

    def test_adaptive_short_utterance_ends_sooner_with_real_threshold(self):
        det = endpoint_vad.AutoEndpointVAD(self.FakeVad(), silence_ms=500, start_ms=120, min_speech_ms=250,
                                           pre_speech_pad_ms=320, start_timeout_ms=10000, max_seconds=20.0,
                                           adaptive=True)
        self._feed(det, 352, True)
        evs = self._feed(det, 416, False)
        ends = [e for e in evs if e["type"] == "end"]
        self.assertEqual(len(ends), 1, evs)
        self.assertEqual(ends[0]["threshold_ms"], 350, "短句阈值 = 500*0.7 = 350ms")
        self.assertLess(ends[0]["silence_ms_seen"], 500)
        self.assertGreaterEqual(ends[0]["silence_ms_seen"], 350)

        fixed = endpoint_vad.AutoEndpointVAD(self.FakeVad(), silence_ms=500, start_ms=120, min_speech_ms=250,
                                             pre_speech_pad_ms=320, start_timeout_ms=10000, max_seconds=20.0)
        self._feed(fixed, 352, True)
        evs = self._feed(fixed, 416, False)
        self.assertFalse(any(e["type"] == "end" for e in evs), "旧默认必须在 500ms 前保持固定阈值行为")
        evs = self._feed(fixed, 160, False)
        ends = [e for e in evs if e["type"] == "end"]
        self.assertEqual(len(ends), 1, evs)
        self.assertEqual(ends[0]["threshold_ms"], 500)

    def test_adaptive_long_utterance_tolerates_natural_pause(self):
        det = endpoint_vad.AutoEndpointVAD(self.FakeVad(), silence_ms=500, start_ms=120, min_speech_ms=250,
                                           pre_speech_pad_ms=320, start_timeout_ms=10000, max_seconds=20.0,
                                           adaptive=True)
        self._feed(det, 2208, True)
        evs = self._feed(det, 608, False)
        self.assertFalse(any(e["type"] == "end" for e in evs), "长句 608ms 停顿还不应切断")
        evs = self._feed(det, 32, False)
        ends = [e for e in evs if e["type"] == "end"]
        self.assertEqual(len(ends), 1, evs)
        self.assertEqual(ends[0]["threshold_ms"], 620, "长句阈值 = 500*1.25 = 620ms")
        self.assertGreaterEqual(ends[0]["voiced_ms"], 2000)

    def test_adaptive_medium_utterance_keeps_base_threshold(self):
        det = endpoint_vad.AutoEndpointVAD(self.FakeVad(), silence_ms=500, start_ms=120, min_speech_ms=250,
                                           pre_speech_pad_ms=320, start_timeout_ms=10000, max_seconds=20.0,
                                           adaptive=True)
        self._feed(det, 960, True)
        evs = self._feed(det, 480, False)
        self.assertFalse(any(e["type"] == "end" for e in evs), evs)
        evs = self._feed(det, 32, False)
        ends = [e for e in evs if e["type"] == "end"]
        self.assertEqual(len(ends), 1, evs)
        self.assertEqual(ends[0]["threshold_ms"], 500)

    def test_fallback_speech_endpoint_detector_adaptive(self):
        voiced = b"\x01\x00" * 480
        quiet = b"\x00\x00" * 480

        def build(adaptive):
            return voice_input.SpeechEndpointDetector(
                sample_rate=16000, frame_ms=30, silence_ms=500, min_speech_ms=250,
                no_speech_timeout_s=10.0, max_seconds=20.0, is_voiced=lambda b: any(b), adaptive=adaptive)

        det = build(True)
        for _ in range(9):  # 270ms voiced
            det.feed(voiced)
        results = []
        for _ in range(12):  # 360ms silence >= 350ms adaptive threshold
            results.append(det.feed(quiet))
        self.assertIn("endpoint", results, results)
        self.assertEqual(det.last_threshold_ms, 350)
        self.assertEqual(results.index("endpoint"), 11)

        fixed = build(False)
        for _ in range(9):
            fixed.feed(voiced)
        fixed_results = []
        for _ in range(12):
            fixed_results.append(fixed.feed(quiet))
        self.assertNotIn("endpoint", fixed_results)
        for _ in range(5):
            fixed_results.append(fixed.feed(quiet))
        self.assertIn("endpoint", fixed_results)
        self.assertEqual(fixed.last_threshold_ms, 500)

    def test_mic_recorder_adaptive_is_opt_in(self):
        self.assertIs(voice_input.MicRecorder().endpoint_adaptive, False)
        self.assertIs(voice_input.MicRecorder(endpoint_adaptive=True).endpoint_adaptive, True)


class PreviewAndFilesTests(_ApiBase):
    @staticmethod
    def _write_xlsx(path: Path, rows, sheet: str = "销售", second: str = "说明") -> None:
        """Write a minimal real .xlsx (OOXML zip) so preview is tested without openpyxl/Office."""
        shared: list[str] = []
        index: dict[str, int] = {}

        def sid(text: str) -> int:
            if text not in index:
                index[text] = len(shared)
                shared.append(text)
            return index[text]

        xml_rows = []
        for r, row in enumerate(rows, 1):
            cells = []
            for c, val in enumerate(row):
                ref = chr(65 + c) + str(r)
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    cells.append(f'<c r="{ref}"><v>{val}</v></c>')
                else:
                    cells.append(f'<c r="{ref}" t="s"><v>{sid(str(val))}</v></c>')
            xml_rows.append(f'<row r="{r}">' + "".join(cells) + "</row>")
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        sheet_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                     f'<worksheet xmlns="{ns}"><sheetData>' + "".join(xml_rows) + "</sheetData></worksheet>")
        ss_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                  f'<sst xmlns="{ns}" count="{len(shared)}" uniqueCount="{len(shared)}">' +
                  "".join("<si><t>" + s + "</t></si>" for s in shared) + "</sst>")
        wb_xml = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                  f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                  f'<sheets><sheet name="{sheet}" sheetId="1" r:id="rId1"/><sheet name="{second}" sheetId="2" r:id="rId2"/></sheets></workbook>')
        rels = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
                '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>'
                '</Relationships>')
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", rels)
            zf.writestr("xl/sharedStrings.xml", ss_xml)
            zf.writestr("xl/worksheets/sheet1.xml", sheet_xml)
            zf.writestr("xl/worksheets/sheet2.xml", f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{ns}"><sheetData/></worksheet>')

    def _make_files(self):
        (self.data / "note.txt").write_text("你好，世界\nline2\n", encoding="utf-8")
        (self.data / "big.txt").write_text("A" * (96 * 1024 + 500), encoding="utf-8")
        (self.data / "table.csv").write_text("name,count\n苹果,3\n香蕉,5\n", encoding="utf-8")
        (self.data / "data.bin").write_bytes(b"\x00\x01\x02binary")
        from PIL import Image
        Image.new("RGB", (4, 4), (10, 20, 30)).save(self.data / "shot.png")
        self._write_xlsx(self.data / "sheet.xlsx", [["商品", "数量", "金额"], ["机械键盘", 3, 1197], ["无线鼠标", 5, 645]])
        return self.data / "note.txt", self.data / "big.txt", self.data / "table.csv", self.data / "data.bin", self.data / "shot.png", self.data / "sheet.xlsx"

    def test_preview_supports_text_table_image_binary_and_rejects_bad_input(self):
        note, big, csv_file, binary, png, xlsx = self._make_files()
        r = self.api.preview_file(str(note))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "text")
        self.assertEqual(r["name"], "note.txt")
        self.assertIn("你好，世界", r["text"])
        self.assertFalse(r["truncated"])

        r = self.api.preview_file("table.csv")
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "text")
        self.assertIn("苹果,3", r["text"])

        r = self.api.preview_file(str(big))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "text")
        self.assertTrue(r["truncated"])
        self.assertIn("仅显示前部内容", r["text"])
        self.assertLess(len(r["text"]), 100 * 1024)

        r = self.api.preview_file(str(xlsx))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "table")
        self.assertEqual(r["sheet"], "销售")
        self.assertEqual(r["sheets"][:2], ["销售", "说明"])
        self.assertIsInstance(r["rows"], list)
        self.assertEqual(r["rows"][0][:3], ["商品", "数量", "金额"])
        self.assertEqual(r["rows"][1][:3], ["机械键盘", "3", "1197"])
        self.assertEqual(r["rows_shown"], 3)

        r = self.api.preview_file(str(png))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "image")
        self.assertTrue(r["data_url"].startswith("data:image/png;base64,"))
        self.assertFalse(r["truncated"])

        r = self.api.preview_file(str(binary))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "binary")
        self.assertEqual(r["text"], "")
        self.assertTrue(r["hint"])

        for bad in ("", 123, None, "x" * 600, "bad\x00name"):
            r = self.api.preview_file(bad)
            self.assertFalse(r["ok"], repr(bad))
        self.assertFalse(self.api.preview_file("missing.txt")["ok"])
        self.assertFalse(self.api.preview_file(str(self.data))["ok"], "目录不是文件")

    def test_preview_allowlist_limits_arbitrary_paths_and_traversal(self):
        outside = self.tmp / "outside-secret.txt"
        outside.write_text("不应被任意读取", encoding="utf-8")
        (self.data / "sub").mkdir()
        (self.data / "sub" / "inside.txt").write_text("内部文件", encoding="utf-8")
        r = self.api.preview_file(str(outside))
        self.assertFalse(r["ok"])
        self.assertIn("只能预览", r["error"])
        r = self.api.preview_file("..\\outside-secret.txt")
        self.assertFalse(r["ok"])
        r = self.api.preview_file(str(self.data / ".." / "outside-secret.txt"))
        self.assertFalse(r["ok"])
        self.assertTrue(self.api.preview_file(str(self.data / "sub" / "inside.txt"))["ok"])
        # Sibling directory whose name shares data_dir as a string prefix must also be rejected.
        sibling = self.tmp / (self.data.name + "_evil")
        sibling.mkdir()
        (sibling / "secret.txt").write_text("兄弟目录秘密", encoding="utf-8")
        r = self.api.preview_file(str(sibling / "secret.txt"))
        self.assertFalse(r["ok"])
        self.assertIn("只能预览", r["error"])

    def test_preview_text_uses_bounded_stream_read_not_read_bytes(self):
        big = self.data / "huge.log"
        big.write_bytes(b"B" * (300 * 1024))
        with patch.object(Path, "read_bytes", side_effect=AssertionError("unbounded read_bytes is forbidden")):
            r = self.api.preview_file(str(big))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "text")
        self.assertTrue(r["truncated"])
        self.assertLessEqual(len(r["text"]), self.api._PREVIEW_TEXT_LIMIT + 200)

    def test_preview_xlsx_streams_first_40_rows_and_rejects_compression_bombs(self):
        ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
        many = [["商品", "编号"]] + [[f"商品{i}", i] for i in range(1, 51)]
        self._write_xlsx(self.data / "many.xlsx", many)
        r = self.api.preview_file(str(self.data / "many.xlsx"))
        self.assertTrue(r["ok"] and r["kind"] == "table", r)
        self.assertEqual(r["rows_shown"], 40)
        self.assertEqual(len(r["rows"]), 40)
        self.assertTrue(r["truncated"])
        self.assertEqual(r["rows"][0], ["商品", "编号"])
        self.assertEqual(r["rows"][1][0], "商品1")
        self.assertEqual(r["rows"][39][0], "商品39")

        # 1) sharedStrings bomb: tiny compressed zip, >16 MiB declared uncompressed strings.
        ss_bomb = ('<?xml version="1.0" encoding="UTF-8"?><sst xmlns="' + ns + '">'
                   + "<si><t>abcdefgh</t></si>" * 1_000_000 + "</sst>").encode("utf-8")
        wb_xml = f'<workbook xmlns="{ns}"><sheets><sheet name="S" r:id="rId1" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"/></sheets></workbook>'
        rels = '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Target="worksheets/sheet1.xml"/></Relationships>'
        ws = f'<worksheet xmlns="{ns}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData></worksheet>'
        bomb1 = self.data / "ss_bomb.xlsx"
        with zipfile.ZipFile(bomb1, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", rels)
            zf.writestr("xl/sharedStrings.xml", ss_bomb)
            zf.writestr("xl/worksheets/sheet1.xml", ws)
        with zipfile.ZipFile(bomb1) as zf:
            self.assertGreater(zf.getinfo("xl/sharedStrings.xml").file_size, 16 * 1024 * 1024)
        self.assertLess(bomb1.stat().st_size, 1024 * 1024)
        t0 = time.monotonic()
        r1 = self.api.preview_file(str(bomb1))
        self.assertTrue(r1["ok"] and r1["kind"] == "binary", r1)
        self.assertIn("Excel / WPS", r1["hint"])
        self.assertLess(time.monotonic() - t0, 5.0)

        # 2) Worksheet XML bomb with a huge non-row text node before sheetData: stream budget stops it.
        tail_ws = ws[ws.index("<sheetData>") + len("<sheetData>"):]
        ws_bomb = ('<worksheet xmlns="' + ns + '"><pad>' + ("x" * 11_000_000)
                   + "</pad><sheetData>" + tail_ws).encode("utf-8")
        bomb2 = self.data / "ws_bomb.xlsx"
        with zipfile.ZipFile(bomb2, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/workbook.xml", wb_xml)
            zf.writestr("xl/_rels/workbook.xml.rels", rels)
            zf.writestr("xl/worksheets/sheet1.xml", ws_bomb)
        self.assertLess(bomb2.stat().st_size, 1024 * 1024)
        t1 = time.monotonic()
        r2 = self.api.preview_file(str(bomb2))
        self.assertTrue(r2["ok"] and r2["kind"] == "binary", r2)
        self.assertLess(time.monotonic() - t1, 5.0)

    def test_preview_allows_current_result_outputs_only_while_current(self):
        ext = self.tmp / "外部结果.txt"
        ext.write_text("外部结果内容", encoding="utf-8")
        other = self.tmp / "另一个.txt"
        other.write_text("另一个", encoding="utf-8")
        self.assertFalse(self.api.preview_file(str(ext))["ok"])
        with self.api.lock:
            self.api.state["result"] = {"ok": True, "route": "flow", "outputs": {"written_path": str(ext)}}
        st = self.api.get_state()
        files = st["result"]["files"]
        self.assertEqual([f["name"] for f in files], ["外部结果.txt"])
        self.assertEqual(files[0]["size"], ext.stat().st_size)
        r = self.api.preview_file(str(ext))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["text"], "外部结果内容")
        # A new result replaces the allowlist; the previous output is no longer readable.
        with self.api.lock:
            self.api.state["result"] = {"ok": True, "route": "flow", "outputs": {"written_path": str(other)}}
        self.assertFalse(self.api.preview_file(str(ext))["ok"])
        self.assertTrue(self.api.preview_file(str(other))["ok"])

    def test_result_files_filter_missing_dirs_and_cap_at_eight(self):
        paths = []
        for i in range(10):
            p = self.data / f"out_{i}.txt"
            p.write_text(str(i), encoding="utf-8")
            paths.append(str(p))
        dir_path = self.tmp / "out_dir"
        dir_path.mkdir()
        missing = self.tmp / "does-not-exist.txt"
        with self.api.lock:
            self.api.state["result"] = {"ok": True, "route": "flow",
                                        "outputs": {f"f{i}": p for i, p in enumerate(paths + [str(dir_path), str(missing)])}}
        files = self.api.get_state()["result"]["files"]
        self.assertEqual(len(files), 8)
        names = [f["name"] for f in files]
        self.assertEqual(names, [f"out_{i}.txt" for i in range(8)])
        self.assertTrue(all(Path(f["path"]).is_file() for f in files))
        self.assertNotIn("out_dir", names)
        self.assertNotIn("does-not-exist.txt", names)

    def test_agent_journal_exposes_sanitized_steps_files_and_preview(self):
        target_dir = self.tmp / "agent_out"
        target_dir.mkdir()
        target = target_dir / "p4_Agent报告.txt"
        marker = "P4_SECRET_MARKER_9f3a"
        rt = agent_runtime.get_runtime(self.api.agent)
        self.api.agent._agent_runtime = rt
        steps = [{"id": "p4_write", "type": "step", "tool": "files_write",
                  "args": {"path": str(target), "text": marker}}]
        res = rt.run_turn(f"把“{marker}”写入 {target}", initial_steps=steps, confirm_cb=lambda p: True)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_text(encoding="utf-8"), marker)
        summary = self.api._result_summary({
            **res, "ok": True, "route": "agent_core", "run_id": res.get("run_id") or "run_p4",
            "say": "已写入文件。", "error": "", "error_code": "", "executed": 1, "actions": [],
            "descriptions": [], "execution": {"results": [], "unverified": False}, "cancelled": False,
        })
        self.assertEqual([f["name"] for f in summary["files"]], ["p4_Agent报告.txt"])
        with self.api.lock:
            self.api.state["result"] = summary
        st = self.api.get_state()
        agent = st["agent"]
        self.assertIn("recent_steps", agent)
        self.assertEqual(len(agent["recent_steps"]), 1, agent)
        step = agent["recent_steps"][0]
        self.assertEqual(step["tool"], "files_write")
        self.assertIs(step["ok"], True)
        self.assertIs(step["verified"], True)
        self.assertEqual(step["brief"], "p4_Agent报告.txt")
        self.assertEqual(set(step.keys()), {"seq", "tool", "ok", "verified", "elapsed_ms", "brief"},
                         "活动时间线不得回传原始 args/output/say")
        dump = json.dumps(agent, ensure_ascii=False)
        self.assertNotIn(marker, dump, "模型/文件正文不得进入活动时间线")
        self.assertNotIn(str(target_dir), dump, "活动时间线只显示文件名，不暴露目录")
        files = st["result"]["files"]
        self.assertEqual([f["name"] for f in files], ["p4_Agent报告.txt"])
        self.assertEqual(files[0]["path"], str(target))
        self.assertNotIn(marker, json.dumps(files, ensure_ascii=False))
        r = self.api.preview_file(str(target))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["kind"], "text")
        self.assertEqual(r["text"], marker)
        # After a new turn without a write, the old journal files are not carried over.
        other_summary = self.api._result_summary({
            "ok": True, "route": "agent_core", "run_id": "run_other", "say": "仅回复。", "executed": 0,
            "actions": [], "descriptions": [], "execution": {"results": [], "unverified": False},
        })
        self.assertEqual(other_summary["files"], [])
        with self.api.lock:
            self.api.state["result"] = other_summary
        self.assertEqual(self.api.get_state()["result"]["files"], [])
        self.assertFalse(self.api.preview_file(str(target))["ok"], "旧结果文件不得继续越权预览")

    def test_agent_public_state_fallback_shape_and_activity_brief_rules(self):
        with patch.object(self.api.agent, "_agent_runtime", None, create=True):
            fb = self.api._agent_public_state()
        for key in ("running", "state", "phase", "current_tool", "current_detail", "recent_steps",
                    "elapsed_ms", "last_verified", "steps_done", "model_calls", "cache_hits", "can_save_trace"):
            self.assertIn(key, fb)
        self.assertEqual(fb["recent_steps"], [])
        brief = agent_runtime._activity_brief
        self.assertEqual(brief({"rows": [{"a": 1}] * 32, "text": "secret"}), "32 条数据")
        self.assertEqual(brief({"path": r"C:\Users\someone\Desktop\月报.xlsx", "rows_written": 3}), "月报.xlsx")
        self.assertEqual(brief({"rows_written": 3}), "3 行")
        self.assertEqual(brief({"matched": 12}), "12 项")
        self.assertEqual(brief({"count": 4}), "4 项")
        self.assertEqual(brief({"pages": 2}), "2 页")
        self.assertEqual(brief({"title": "商品列表 - 淘宝"}), "商品列表 - 淘宝")
        self.assertEqual(brief({"url": "https://example.com/a/b"}), "example.com")
        self.assertEqual(brief({"items": [1, 2, 3]}), "3 项结果")
        self.assertEqual(brief({"api_key": "sk-secret", "text": "private content"}), "")
        self.assertEqual(brief("not-a-dict"), "")
        self.assertEqual(brief({"title": "长" * 99}), "长" * 36)
        self.assertEqual(brief({"path": "C:\\x\\" + "a" * 80 + ".txt"}), ("a" * 80 + ".txt")[:48])

    def test_dispatch_only_goal_verified_turn_lists_files_once_and_never_reuses_old_turn(self):
        """Real xlsx/COM steps can be ok but not tool-verified (executed=0) while the
        goal check verified the output; the Phase 4 file snapshot must still list that
        real file for this turn, exactly once, and never leak into a later turn."""
        from agent_runtime import get_runtime
        target = self.tmp / "dispatch_only.txt"
        marker = "DISPATCH_ONLY_SENTINEL"
        rt = get_runtime(self.api.agent)
        self.api.agent._agent_runtime = rt
        steps = [{"id": "s_w", "type": "step", "tool": "files_write",
                  "args": {"path": str(target), "text": marker}}]
        res = rt.run_turn(f"把“{marker}”写入 {target}", initial_steps=steps, confirm_cb=lambda p: True)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(target.is_file())
        dispatch_res = {**res, "ok": True, "route": "agent_core", "run_id": "run_dispatch_only",
                        "say": "目标状态已由独立环境断言核实通过。", "error": "", "error_code": "",
                        "executed": 0, "actions": [], "descriptions": [],
                        "execution": {"results": [], "unverified": False}, "cancelled": False}
        summary = self.api._result_summary(dispatch_res)
        self.assertEqual([f["name"] for f in summary["files"]], ["dispatch_only.txt"],
                         "executed=0 但本轮真实产出的文件必须仍进入文件卡片")
        with self.api.lock:
            self.api.state["result"] = summary
        st = self.api.get_state()
        self.assertEqual([f["name"] for f in st["result"]["files"]], ["dispatch_only.txt"])
        self.assertEqual(st["agent"]["recent_steps"][0]["brief"], "dispatch_only.txt")
        pv = self.api.preview_file(str(target))
        self.assertTrue(pv["ok"], pv)
        self.assertEqual(pv["text"], marker)
        # Same runtime turn summarized again (or a new text-only turn) must not repeat it.
        again = self.api._result_summary(dispatch_res)
        self.assertEqual(again["files"], [])
        with self.api.lock:
            self.api.state["result"] = again
        self.assertEqual(self.api.get_state()["result"]["files"], [])
        self.assertFalse(self.api.preview_file(str(target))["ok"])
        # A brand-new real turn with another file lists only the new file.
        target2 = self.tmp / "dispatch_only_2.txt"
        res2 = rt.run_turn(f"把“{marker}”写入 {target2}",
                           initial_steps=[{"id": "s_w2", "type": "step", "tool": "files_write",
                                           "args": {"path": str(target2), "text": marker}}],
                           confirm_cb=lambda p: True)
        self.assertTrue(res2.get("ok"), res2)
        summary2 = self.api._result_summary({**res2, "ok": True, "route": "agent_core",
                                             "run_id": "run_dispatch_2", "executed": 0,
                                             "say": "完成", "error": "", "error_code": "",
                                             "actions": [], "descriptions": [],
                                             "execution": {"results": [], "unverified": False}})
        self.assertEqual([f["name"] for f in summary2["files"]], ["dispatch_only_2.txt"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
