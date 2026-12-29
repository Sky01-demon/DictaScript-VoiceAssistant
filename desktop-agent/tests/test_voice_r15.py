#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r15 UX regressions: SenseVoice default/migration, Silero endpoint state machine,
single-shot voice_stop claim (no duplicate transcription), and UI asset wiring."""
from __future__ import annotations

import array
import json
import math
import sys
import tempfile
import threading
import time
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
import endpoint_vad  # noqa: E402
import model_client  # noqa: E402
import sensevoice_asr  # noqa: E402
import voice_input  # noqa: E402
import webui  # noqa: E402


def _wav(p: Path) -> Path:
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 1600)
    return p


class SenseVoiceRouteTests(unittest.TestCase):
    def test_default_dispatches_to_sensevoice_and_never_cloud_or_sapi(self):
        with tempfile.TemporaryDirectory() as td:
            wav = _wav(Path(td) / "t.wav")
            cfg = config.default_config()
            fake = {"text": "点击点一下我", "route": "sensevoice", "endpoint": "local-sensevoice",
                    "model": "SenseVoiceSmall int8", "elapsed_ms": 7, "bytes": wav.stat().st_size}
            with mock.patch("sensevoice_asr.transcribe_wav_sensevoice", return_value=fake) as m, \
                    mock.patch("sapi_asr.transcribe_wav_sapi", side_effect=AssertionError("sapi fallback must not run")), \
                    mock.patch.object(model_client, "_post_cloud", side_effect=AssertionError("cloud must not be called")):
                r = model_client.transcribe_wav(cfg, wav)
            self.assertEqual(r["route"], "sensevoice")
            self.assertEqual(r["text"], "点击点一下我")
            m.assert_called_once()

    def test_sensevoice_failure_has_no_silent_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            wav = _wav(Path(td) / "t.wav")
            cfg = config.default_config()
            with mock.patch("sensevoice_asr.transcribe_wav_sensevoice", side_effect=RuntimeError("model load failed")), \
                    mock.patch("sapi_asr.transcribe_wav_sapi", side_effect=AssertionError("sapi fallback must not run")), \
                    mock.patch.object(model_client, "_post_cloud", side_effect=AssertionError("cloud must not be called")):
                with self.assertRaises(model_client.VoiceUnavailable) as cm:
                    model_client.transcribe_wav(cfg, wav)
            self.assertIn("本机高精度语音识别不可用", str(cm.exception))
            self.assertIn("model load failed", str(cm.exception))

    def test_model_dir_resolution_and_silero_path(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "sensevoice-int8"
            d.mkdir()
            for f in ("model.int8.onnx", "tokens.txt", "silero_vad.onnx"):
                (d / f).write_bytes(b"x")
            cfg = config.default_config()
            cfg["voice"]["sensevoice_model_dir"] = str(d)
            self.assertEqual(sensevoice_asr.resolve_model_dir(cfg), d)
            self.assertEqual(sensevoice_asr.resolve_vad_model_path(cfg), d / "silero_vad.onnx")


class FakeVad:
    """Minimal stand-in for sherpa_onnx.VadModel used by AutoEndpointVAD."""
    def window_size(self):
        return 512

    def reset(self):
        pass

    def is_speech(self, samples):
        return max((abs(float(x)) for x in samples), default=0.0) > 0.02


def _frame(voiced: bool, n: int = 512) -> bytes:
    if voiced:
        vals = array.array("h", [int(1400 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(n)])
    else:
        vals = array.array("h", [0] * n)
    return vals.tobytes()


def _feed_ms(det, ms: int, voiced: bool):
    evs = []
    for _ in range(max(1, round(ms / 32.0))):
        evs.extend(det.feed(_frame(voiced)))
    return evs


class EndpointVadTests(unittest.TestCase):
    def make(self, **kw):
        base = dict(silence_ms=650, start_ms=120, min_speech_ms=250,
                    pre_speech_pad_ms=320, start_timeout_ms=10000, max_seconds=20.0)
        base.update(kw)
        return endpoint_vad.AutoEndpointVAD(FakeVad(), **base)

    def test_350ms_pause_does_not_split_and_final_silence_ends(self):
        det = self.make()
        evs = _feed_ms(det, 640, True)
        self.assertTrue(any(e["type"] == "start" for e in evs), evs)
        evs = _feed_ms(det, 352, False)  # mid-sentence pause < 650 ms
        self.assertFalse(any(e["type"] == "end" for e in evs), evs)
        evs = _feed_ms(det, 640, True)
        self.assertFalse(any(e["type"] == "end" for e in evs), evs)
        evs = _feed_ms(det, 700, False)
        ends = [e for e in evs if e["type"] == "end"]
        self.assertEqual(len(ends), 1, evs)
        self.assertEqual(ends[0]["reason"], "silence")
        self.assertGreater(ends[0]["voiced_ms"], 1000)

    def test_1200ms_gap_splits_into_two_utterances(self):
        det = self.make()
        _feed_ms(det, 640, True)
        evs1 = _feed_ms(det, 1200, False)
        self.assertTrue(any(e["type"] == "end" for e in evs1), evs1)
        _feed_ms(det, 640, True)
        evs2 = _feed_ms(det, 700, False)
        self.assertTrue(any(e["type"] == "end" for e in evs2), evs2)

    def test_80ms_blip_does_not_start_and_timeout_fires(self):
        det = self.make(start_timeout_ms=2000)
        evs = _feed_ms(det, 80, True)
        self.assertFalse(any(e["type"] == "start" for e in evs), evs)
        evs = _feed_ms(det, 2300, False)
        self.assertFalse(any(e["type"] == "end" for e in evs), evs)
        self.assertTrue(any(e["type"] == "timeout" for e in evs), evs)

    def test_flush_manual_returns_speech(self):
        det = self.make()
        _feed_ms(det, 640, True)
        evs = det.flush()
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["type"], "end")
        self.assertEqual(evs[0]["reason"], "manual")
        self.assertGreater(len(evs[0]["pcm"]), 1000)


class VoiceStopRaceTests(unittest.TestCase):
    def test_double_stop_only_transcribes_once(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            api = webui.DesktopWebApi(cfg)
            entered = threading.Event()
            release = threading.Event()
            calls = []

            class SlowRec:
                def stop(self):
                    calls.append("stop")
                    entered.set()
                    release.wait(3.0)
                    return {"path": str(Path(td) / "fake.wav"), "duration_sec": 1.0}

            api._recorder = SlowRec()
            api.state["voice_recording"] = True
            submitted = []
            with mock.patch.object(api, "_voice_worker", side_effect=lambda p, d, *, expected_generation: submitted.append((p, d, expected_generation))):
                t = threading.Thread(target=api.voice_stop)
                t.start()
                self.assertTrue(entered.wait(2.0))
                second = api.voice_stop()  # race while the first stop is in flight
                release.set()
                t.join(3.0)
            self.assertTrue(second.get("ignored"), second)
            self.assertEqual(calls, ["stop"], "recorder.stop must only be called once")
            time.sleep(0.1)
            self.assertEqual(len(submitted), 1, submitted)
            self.assertEqual(submitted[0][2], api._voice_generation)

    def test_no_speech_timeout_sets_auto_event_and_leaves_no_wav(self):
        try:
            vad_path = str(sensevoice_asr.resolve_vad_model_path())
        except Exception as exc:
            self.skipTest(f"VAD model not installed: {exc}")
        fake_sd = types.SimpleNamespace()

        class FakeStream:
            def __init__(self, **kw):
                self.frames = int(kw.get("blocksize") or 512)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, frames):
                import numpy as np
                return np.zeros((frames, 1), dtype="<i2"), False

        fake_sd.InputStream = FakeStream
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(sys.modules, {"sounddevice": fake_sd}):
            rec = voice_input.MicRecorder(16000, 20, auto_stop=True, silence_ms=650, min_speech_ms=250,
                                          no_speech_timeout_s=0.5, vad_model_path=vad_path)
            wav = Path(td) / "no-speech.wav"
            rec.start(wav)
            self.assertTrue(rec.auto_evt.wait(4.0), "timeout must wake the auto watcher")
            with self.assertRaises(voice_input.VoiceRecordError):
                rec.stop()
            self.assertFalse(wav.exists(), "no-speech timeout must not leave a WAV")

    def test_no_speech_is_friendly_cancel_not_red_error(self):
        cfg = config.default_config()
        api = webui.DesktopWebApi(cfg)

        class NoSpeechRec:
            def stop(self):
                raise voice_input.VoiceRecordError("没有听到说话声或说话太短，已自动取消（没有发送指令）。")

        api._recorder = NoSpeechRec()
        api.state["voice_recording"] = True
        r = api.voice_stop()
        self.assertTrue(r.get("ok"))
        self.assertTrue(r.get("cancelled"))
        st = api.get_state()
        self.assertEqual(st.get("status_kind"), "info")
        self.assertEqual(st.get("phase"), "idle")
        self.assertFalse(st.get("voice_recording"))
        self.assertFalse(st.get("voice_busy"))


class UiWiringTests(unittest.TestCase):
    def test_html_contains_voice_model_selector_meter_and_new_icon(self):
        html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        # The renderer mark is now an inline, scalable SVG; native window and
        # shortcut icons still use the packaged ICO/PNG files below.
        for needle in ("voiceRouteSenseVoice", "micLevelFill", "vadLabel", "lastHeard",
                       '<symbol id="tidalGlass"', '<use href="#tidalGlass"', 'id="voiceMark"'):
            self.assertIn(needle, html, needle)
        self.assertNotIn("run_id <code>", html)
        self.assertTrue((ROOT / "assets" / "voice-assistant.ico").is_file())
        self.assertTrue((ROOT / "assets" / "voice-assistant.png").is_file())
        self.assertTrue((ROOT / "web" / "voice-assistant.png").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
