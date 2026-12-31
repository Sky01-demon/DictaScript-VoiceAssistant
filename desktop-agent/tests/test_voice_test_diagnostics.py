"""Offline regressions for mic-test endpoint diagnostics (issue #26)."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
import endpoint_vad
import model_client
import voice_input
import webui


class FakeVad:
    def window_size(self):
        return 512

    def reset(self):
        pass

    def is_speech(self, samples):
        return max((abs(float(x)) for x in samples), default=0.0) > 0.02


class MicRecorderEndpointDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self._n = 0

    def _record(self, flags, *, adaptive, max_seconds=20.0, fallback=False):
        self._n += 1
        wav = self.dir / f"diagnostics-{self._n}.wav"
        frames = iter(flags)

        def read(n):
            voiced = next(frames, False)
            unit = b"\x00\x10" if voiced else b"\x00\x00"
            return unit * n, False

        class Input:
            def __init__(self, **kwargs):
                self.options = kwargs

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def read(self, n):
                return read(n)

        self.enterContext(patch.dict(sys.modules, sounddevice=SimpleNamespace(InputStream=Input)))
        self.enterContext(patch.object(endpoint_vad, "release_silero_vad", return_value=None))
        if fallback:
            self.enterContext(patch.dict(sys.modules, webrtcvad=None))
            self.enterContext(patch.object(endpoint_vad, "acquire_silero_vad",
                                           side_effect=OSError("not installed")))
        else:
            self.enterContext(patch.object(endpoint_vad, "acquire_silero_vad", return_value=FakeVad()))
        rec = voice_input.MicRecorder(
            silence_ms=500, endpoint_adaptive=adaptive, max_seconds=max_seconds,
            no_speech_timeout_s=10.0, vad_model_path="fake-vad")
        rec.start(wav)
        self.assertTrue(rec.auto_evt.wait(4), "endpoint did not fire")
        return rec.stop()

    def test_adaptive_natural_endpoint_reports_actual_tail_and_threshold(self):
        cases = [
            ((61, 12, 11), 350, 352),
            ((44, 24, 16), 500, 512),
            ((0, 64, 20), 620, 640),
        ]
        for (pre, voiced, tail), threshold, tail_ms in cases:
            with self.subTest(pre=pre, voiced=voiced, tail=tail):
                info = self._record([False] * pre + [True] * voiced + [False] * tail, adaptive=True)
                self.assertEqual(info["endpoint"], {
                    "stop_reason": "endpoint",
                    "detection_path": "silero",
                    "threshold_ms": threshold,
                    "adaptive": True,
                    "tail_silence_ms": tail_ms,
                })
                self.assertTrue(info["auto_stop"])
                self.assertFalse(info["truncated"])

    def test_fixed_threshold_is_reported_when_adaptive_is_off(self):
        info = self._record([False] * 61 + [True] * 12 + [False] * 16, adaptive=False)
        self.assertEqual(info["endpoint"], {
            "stop_reason": "endpoint",
            "detection_path": "silero",
            "threshold_ms": 500,
            "adaptive": False,
            "tail_silence_ms": 512,
        })

    def test_max_cap_reports_reason_without_endpoint_threshold_or_tail(self):
        info = self._record([True] * 20, adaptive=True, max_seconds=0.5)
        self.assertEqual(info["endpoint"], {"stop_reason": "max", "detection_path": "silero"})
        self.assertTrue(info["truncated"])

    def test_fallback_detector_reports_its_own_path_and_values(self):
        info = self._record([True] * 9 + [False] * 12, adaptive=True, fallback=True)
        self.assertTrue(info["vad_fallback"])
        self.assertEqual(info["endpoint"], {
            "stop_reason": "endpoint",
            "detection_path": "fallback",
            "threshold_ms": 350,
            "adaptive": True,
            "tail_silence_ms": 360,
        })


class VoiceTestWorkerDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = config.default_config()
        cfg["data_dir"] = str(self.dir / "data")
        self.api = webui.DesktopWebApi(cfg, str(self.dir / "settings.json"))
        for name in ("_win_show", "_resolve_hwnd", "_sync_overlay_anchor", "_bubble"):
            self.enterContext(patch.object(self.api, name, return_value=None))
        self.wav = self.dir / "sample.wav"
        self.wav.write_bytes(b"RIFF")

    def _run(self, info, tr, generation=None):
        if generation is None:
            generation = self.api._test_generation
        with patch.object(model_client, "transcribe_wav", return_value=tr):
            self.api._voice_test_worker(str(self.wav), 1.25, info, generation)

    def test_result_exposes_bounded_endpoint_diag_and_decode_ms(self):
        self._run(
            {"endpoint": {
                "stop_reason": "endpoint", "detection_path": "silero", "adaptive": True,
                "threshold_ms": 350, "tail_silence_ms": 352, "device": "must-not-leak",
            }},
            {"text": "你好", "route": "sensevoice", "model": "m", "elapsed_ms": 80, "decode_ms": 60.4},
        )
        res = self.api.state["voice_test_result"]
        self.assertEqual(res["endpoint"], {
            "stop_reason": "endpoint", "detection_path": "silero",
            "threshold_ms": 350, "adaptive": True, "tail_silence_ms": 352,
        })
        self.assertEqual(res["decode_ms"], 60)
        self.assertEqual(res["elapsed_ms"], 80)
        self.assertEqual(res["duration_sec"], 1.25)

    def test_invalid_or_unknown_diag_values_are_dropped(self):
        self._run(
            {"endpoint": {
                "stop_reason": "evil", "detection_path": "<img>", "adaptive": True,
                "threshold_ms": -5, "tail_silence_ms": float("nan"), "extra": "x",
            }},
            {"text": "x", "route": "sensevoice", "model": "m", "elapsed_ms": 10},
        )
        res = self.api.state["voice_test_result"]
        self.assertEqual(res["text"], "x")
        self.assertNotIn("endpoint", res)
        self.assertNotIn("decode_ms", res)

    def test_retry_result_does_not_inherit_previous_endpoint_or_decode(self):
        self.api.state["voice_test_result"] = {
            "ok": True, "text": "old",
            "endpoint": {"stop_reason": "endpoint", "detection_path": "silero",
                         "threshold_ms": 350, "adaptive": True, "tail_silence_ms": 352},
            "decode_ms": 50,
        }
        self._run({}, {"text": "new", "route": "sensevoice", "model": "m", "elapsed_ms": 12})
        res = self.api.state["voice_test_result"]
        self.assertEqual(res["text"], "new")
        self.assertNotIn("endpoint", res)
        self.assertNotIn("decode_ms", res)
        self.assertEqual(res["elapsed_ms"], 12)

    def test_stale_worker_generation_does_not_overwrite_newer_result(self):
        self.api._test_generation = 2
        self.api.state.update(voice_test_busy=False, voice_test_result={"ok": True, "text": "newer"})
        self._run({"endpoint": {"stop_reason": "endpoint", "detection_path": "silero",
                                "threshold_ms": 350, "tail_silence_ms": 352}}, 
                  {"text": "stale", "route": "sensevoice", "model": "m", "elapsed_ms": 99}, generation=1)
        self.assertEqual(self.api.state["voice_test_result"], {"ok": True, "text": "newer"})


if __name__ == "__main__":
    unittest.main()
