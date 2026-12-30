"""Voice model discovery must never label chat/text models as ASR models."""
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import model_client
import model_settings


class VoiceModelFilterTests(unittest.TestCase):
    def test_filter_keeps_only_explicit_non_realtime_asr_models(self):
        candidates = [
            "qwen-plus", "qwen-turbo", "gpt-4o", "gpt-4o-audio-preview",
            "tts-1", "gpt-4o-mini-tts", "gpt-4o-realtime-preview", "qwen-omni-turbo",
            "whisper-1", "whisper-large-v3", "gpt-4o-transcribe", "gpt-4o-mini-transcribe",
            "qwen-audio-3.0-asr-flash", "asr-model", "FunAudioLLM/SenseVoiceSmall",
            "paraformer-v2", "paraformer-realtime-v2", "sense-voice", "speech-to-text",
        ]
        self.assertEqual(
            model_settings.filter_voice_models(candidates),
            ["whisper-1", "whisper-large-v3", "gpt-4o-transcribe", "gpt-4o-mini-transcribe",
             "qwen-audio-3.0-asr-flash", "asr-model", "FunAudioLLM/SenseVoiceSmall",
             "paraformer-v2", "sense-voice", "speech-to-text"],
        )

    def _cfg(self, base="https://gateway.invalid/v1", model="qwen-audio-3.0-asr-flash"):
        cfg = config.default_config()
        cfg["voice"]["cloud"].update(base_url=base, api_key="asr-fixture-key", model=model)
        return cfg

    def test_generic_gateway_drops_chat_tts_and_audio_preview_models(self):
        cfg = self._cfg()
        with patch.object(model_settings, "_catalogue", return_value=[
                "qwen-plus", "gpt-4o", "gpt-4o-audio-preview", "tts-1", "whisper-1"]):
            result = model_settings.voice_model_catalogue(cfg)
            legacy_names = model_settings.list_voice_models(cfg)
        self.assertEqual(result["models"], ["whisper-1"])
        self.assertEqual(result["source"], "service")
        self.assertEqual(result["current"], "whisper-1")
        self.assertEqual(legacy_names, ["whisper-1"])

    def test_magpie_transcription_kind_catalogue_is_used(self):
        cfg = self._cfg(base="http://127.0.0.1:3425/v1", model="qwen-token-plan/qwen-audio-3.0-asr-flash")
        cfg["voice"]["cloud"]["api_key"] = "magpie-fixture"
        calls = []
        def fake_catalogue(_cfg, url, _key, _timeout, *, local=False, query=None):
            calls.append((url, query))
            if query == {"kind": "transcription"}:
                return ["qwen-token-plan/qwen-audio-3.0-asr-flash", "opencode-zen/whisper-large-v3",
                        "deepseek/deepseek-transcribe"]
            return ["qwen-plus", "deepseek/deepseek-flash"]
        with patch.object(model_settings, "_catalogue", side_effect=fake_catalogue):
            result = model_settings.voice_model_catalogue(cfg)
        self.assertEqual(calls, [("http://127.0.0.1:3425/v1/models", {"kind": "transcription"})])
        self.assertEqual(result["models"], ["qwen-token-plan/qwen-audio-3.0-asr-flash",
                                            "opencode-zen/whisper-large-v3", "deepseek/deepseek-transcribe"])
        self.assertEqual(result["current"], "qwen-token-plan/qwen-audio-3.0-asr-flash")
        self.assertEqual(result["source"], "service")

    def test_kind_query_rejection_falls_back_to_plain_catalogue(self):
        cfg = self._cfg()
        def fake_catalogue(_cfg, url, _key, _timeout, *, local=False, query=None):
            if query:
                raise model_client.ModelUnavailable("不支持该查询参数 HTTP 400")
            return ["qwen-plus", "asr-fallback"]
        with patch.object(model_settings, "_catalogue", side_effect=fake_catalogue):
            result = model_settings.voice_model_catalogue(cfg)
        self.assertEqual(result["models"], ["asr-fallback"])

    def test_text_only_gateway_is_honestly_empty_not_relabelled(self):
        cfg = self._cfg(model="qwen-plus")
        with patch.object(model_settings, "_catalogue", return_value=["qwen-plus", "qwen-turbo", "gpt-4o"]):
            result = model_settings.voice_model_catalogue(cfg)
        self.assertEqual(result["models"], [])
        self.assertEqual(result["current"], "")
        self.assertIn("没有语音识别", result["notice"])
        self.assertIn("不会把文本模型", result["notice"])

    def test_dashscope_uses_builtin_asr_recommendation_without_text_catalogue_call(self):
        cfg = self._cfg(base="https://dashscope.aliyuncs.com/compatible-mode/v1", model="")
        with patch.object(model_settings, "_catalogue", side_effect=AssertionError("must not call /models")):
            result = model_settings.voice_model_catalogue(cfg)
        self.assertEqual(result["models"], ["qwen-audio-3.0-asr-flash"])
        self.assertEqual(result["source"], "recommended")
        self.assertEqual(result["current"], "qwen-audio-3.0-asr-flash")
        self.assertIn("内置推荐", result["notice"])

    def test_saved_text_model_is_not_offered_as_dashscope_asr_model(self):
        cfg = self._cfg(base="https://dashscope-intl.aliyuncs.com/compatible-mode/v1", model="qwen-plus")
        with patch.object(model_settings, "_catalogue", side_effect=AssertionError("must not call /models")):
            result = model_settings.voice_model_catalogue(cfg)
        self.assertEqual(result["models"], ["qwen-audio-3.0-asr-flash"])
        self.assertEqual(result["current"], "qwen-audio-3.0-asr-flash")
        self.assertIn("不是语音识别模型", result["notice"])

    def test_webui_returns_error_for_empty_catalogue_and_does_not_substitute_text_models(self):
        import webui
        dummy = SimpleNamespace(lock=threading.RLock(), cfg=self._cfg(), _checking_model=False,
                                _settings_locked=lambda: False)
        target = ("https://gateway.invalid/v1/audio/transcriptions", "whisper-1", "key", 12.0, "", "openai_audio")
        empty = {"models": [], "source": "service", "current": "", "notice": "没有语音识别模型"}
        with patch.object(model_client, "_voice_cloud_target", return_value=target), \
                patch.object(model_settings, "voice_model_catalogue", return_value=empty):
            result = webui.DesktopWebApi.list_voice_models(dummy)
        self.assertFalse(result["ok"])
        self.assertEqual(result["models"], [])
        self.assertIn("没有语音识别模型", result["error"])
        good = {"models": ["whisper-1"], "source": "service", "current": "whisper-1", "notice": ""}
        with patch.object(model_client, "_voice_cloud_target", return_value=target), \
                patch.object(model_settings, "voice_model_catalogue", return_value=good):
            result = webui.DesktopWebApi.list_voice_models(dummy)
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["whisper-1"])
        self.assertEqual(result["count"], 1)


if __name__ == "__main__":
    unittest.main()
