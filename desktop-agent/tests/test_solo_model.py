"""Offline DictaScript profile tests: synthetic settings, no HTTP, desktop or microphone."""
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import model_client as client
import model_settings as settings


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("no DNS")))
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("no sockets")))
        self.opener = self.enterContext(patch.object(urllib.request, "build_opener"))
        self.cfg = config.default_config()
        self.cloud = self.cfg["model"]["cloud"]
        self.cloud.update(base_url="https://fixture.invalid/v1", model="fixture", api_key="chat-fixture-key")
        self.cfg["model"]["api_key"] = "local-fixture-key"
        self.asr = self.cfg["voice"]["cloud"]

    def fetch(self, response):
        def open_request(request, timeout):
            self.req = request
            self.timeout = timeout
            result = io.BytesIO(json.dumps(response).encode())
            result.status = 200
            result.geturl = lambda: request.full_url
            return result
        self.opener.return_value.open.side_effect = open_request

    def test_defaults_and_overrides_are_private_to_dictascript(self):
        self.assertEqual(config.APP_DIR, Path(os.environ["APPDATA"]) / "DictaScript")
        self.assertEqual(config.DEFAULT_CONFIG_PATH, config.APP_DIR / "settings.json")
        self.assertEqual(config.DEFAULT_DATA_DIR, Path(os.environ["LOCALAPPDATA"]) / "DictaScript/data")
        cfg = config.default_config()
        self.assertFalse(cfg["model"]["cloud"]["api_key"])
        self.assertEqual(cfg["voice"]["route"], "sensevoice")
        self.assertEqual(cfg["hotkeys"]["voice_toggle"], "ctrl+alt+d")
        self.assertFalse(cfg["safety"]["permanent_grant_enabled"])
        self.assertEqual(cfg["safety"]["pointer_mode"], "independent")
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {
            "DICTASCRIPT_CONFIG": str(Path(td) / "settings.json"), "DICTASCRIPT_DATA": td,
            "DICTASCRIPT_MODEL": "test-local", "DICTASCRIPT_PROVIDER": "openai_compatible",
            "DICTASCRIPT_NETWORK_MODE": "intranet", "DICTASCRIPT_MODEL_ROUTE": "local",
            "DICTASCRIPT_MODEL_URL": "http://10.0.0.5:8080/v1",
        }):
            loaded = config.load_config()
            self.assertEqual(loaded["config_path"], str(Path(td) / "settings.json"))
            self.assertEqual(loaded["data_dir"], td)
            self.assertTrue(loaded["local_only"])
            self.assertEqual(client._vision_url(loaded), ("http://10.0.0.5:8080/v1/chat/completions",
                                                         "openai_compatible", "test-local"))

    def test_no_ambient_keys_or_service_discovery(self):
        cfg = config.default_config()
        cfg["voice"]["cloud"].update(base_url="https://example.invalid/v1", api_key_env="UNRELATED_TEST_KEY")
        with patch.dict(os.environ, {"UNRELATED_TEST_KEY": "other-app-fixture"}), \
                patch.object(Path, "is_file", side_effect=AssertionError("no other configs")):
            with self.assertRaises(client.ModelUnavailable):
                client._cloud_target(cfg)
            with self.assertRaises(client.VoiceUnavailable):
                client._voice_cloud_target(cfg)
        self.opener.assert_not_called()

    def test_preview_and_prepare_preserve_unrelated_settings_and_do_not_send(self):
        original = copy.deepcopy(self.cfg)
        profile = settings.profile(self.cfg, "cloud")
        self.assertEqual(profile, dict(route="cloud", provider="openai_compatible", key_set=True,
                                       base_url=self.cloud["base_url"], model="fixture", timeout_sec=90))
        with patch.object(config, "save_config", side_effect=AssertionError("no write")):
            edited = settings.prepare(self.cfg, dict(profile, model="changed", api_key="", timeout_sec=32))
            self.assertEqual(client._cloud_target(edited)[1:4], ("changed", "chat-fixture-key", 32.0))
            edited["voice"]["hotwords"].append("different")
        self.assertEqual(self.cfg, original)
        self.opener.assert_not_called()

    def test_clear_key_on_address_or_provider_change_and_explicit_removal(self):
        for change in ({"clear_key": True}, {"base_url": "https://fixture.invalid/other"},
                       {"base_url": "https://new.invalid/v1"}, {"base_url": "http://fixture.invalid/v1"}):
            cfg = settings.prepare(self.cfg, dict(route="cloud", api_key="", **change))
            self.assertFalse(cfg["model"]["cloud"]["api_key"])
            with self.assertRaises(client.ModelUnavailable):
                settings.list_models(cfg, "cloud")
        changed = settings.prepare(self.cfg, {"route": "local", "provider": "openai_compatible"})
        self.assertTrue(changed["local_only"])
        self.assertFalse(changed["model"]["api_key"])
        self.assertEqual(changed["model"]["cloud"], self.cloud)
        self.opener.assert_not_called()

    def test_invalid_urls_timeout_and_keys_are_rejected_without_echoing(self):
        for change in ({"base_url": "https://name:secret@fixture.invalid/v1"}, {"timeout_sec": 2},
                       {"base_url": "https://fixture.invalid/v1?key=secret"}, {"timeout_sec": 181},
                       {"base_url": "https://fixture.invalid:bad"}, {"base_url": "file:///secret"},
                       {"api_key": "secret\r\nInjected: header"}, {"model": "   "}, {"timeout_sec": "nan"}):
            with self.assertRaises(config.ConfigError) as error:
                settings.prepare(self.cfg, dict(route="cloud", **change))
            self.assertNotIn("secret", str(error.exception))
        self.opener.assert_not_called()

    def test_network_guards_precede_all_discovery_and_test_calls(self):
        with self.assertRaises(config.LocalOnlyViolation):
            settings.prepare(self.cfg, {"route": "local", "base_url": "http://10.0.0.2/"})
        self.cfg["network"]["mode"] = "intranet"
        for operation in (lambda: settings.prepare(self.cfg, {"route": "cloud"}),
                          lambda: settings.list_models(self.cfg, "cloud"),
                          lambda: settings.test_connection(self.cfg, "cloud"),
                          lambda: settings.list_voice_models(self.cfg)):
            with self.assertRaises(config.LocalOnlyViolation):
                operation()
        self.cfg["model"]["base_url"] = "http://8.8.8.8"
        for operation in (settings.test_connection, settings.list_models):
            with self.assertRaises(config.LocalOnlyViolation):
                operation(self.cfg, "local")
        self.opener.assert_not_called()

    def test_openai_catalogue_uses_same_root_for_full_and_custom_urls(self):
        self.cloud["model"] = ""
        self.fetch({"data": [{"id": "first"}, {"id": "chat-fixture-key"}, {"id": "first"}, {"id": "last"}]})
        for src, path in (("", "/v1"), ("/v1/", "/v1"), ("/v1/chat/completions", "/v1"),
                          ("/tenant/v2", "/tenant/v2"), ("/chat/completions", "")):
            self.cloud["base_url"] = "https://fixture.invalid" + src
            self.assertEqual(settings.list_models(self.cfg, "cloud"), ["first", "last"])
            self.assertEqual(self.req.full_url, "https://fixture.invalid" + path + "/models")
            self.assertEqual(self.req.get_method(), "GET")
            self.assertEqual(self.req.get_header("Authorization"), "Bearer chat-fixture-key")
            self.assertIsNone(self.req.data)

    def test_local_ollama_and_openai_support_keys_no_proxies_and_no_redirects(self):
        self.fetch({"models": [{"name": "small:2b"}, {"model": "big:7b"}]})
        self.assertEqual(settings.list_models(self.cfg, "local"), ["small:2b", "big:7b"])
        self.assertEqual(self.req.full_url, "http://127.0.0.1:11434/api/tags")
        self.assertEqual(self.req.get_header("Authorization"), "Bearer local-fixture-key")
        proxy, redirect = self.opener.call_args.args
        self.assertEqual(proxy.proxies, {})
        with self.assertRaises(config.LocalOnlyViolation) as exc:
            redirect.redirect_request(None, None, 302, "", {}, "https://outside.invalid/?key=secret")
        self.assertNotIn("secret", str(exc.exception))
        self.fetch({"data": [{"id": "local-model"}]})
        draft = settings.prepare(self.cfg, dict(route="local", provider="openai_compatible",
                                                base_url="http://127.0.0.1:8000/v1/chat/completions"))
        self.assertEqual(settings.list_models(draft, "local"), ["local-model"])
        self.assertEqual(self.req.full_url, "http://127.0.0.1:8000/v1/models")
        self.assertIsNone(self.req.get_header("Authorization"))

    def test_test_connection_sends_only_short_fixed_plain_text(self):
        for route, reply in (("local", {"message": {"content": "OK"}}),
                             ("cloud", {"choices": [{"message": {"content": "chat-fixture-key"}}]})):
            self.fetch(reply)
            result = settings.test_connection(self.cfg, route)
            self.assertNotIn("chat-fixture-key", result)
            self.assertEqual(self.req.get_method(), "POST")
            payload = json.loads(self.req.data)
            self.assertEqual(payload["messages"], [{"role": "user", "content": "Reply OK."}])
            self.assertEqual(set(payload), {"messages", "stream", "model", "options" if route == "local" else "max_tokens"})
            self.assertNotIn(b"fixture-key", self.req.data)
        self.assertEqual(self.opener.return_value.open.call_count, 2)

    def test_no_false_success_or_disclosure_from_http_error_or_empty_reply(self):
        for response in ({}, {"error": "chat-fixture-key"}, {"choices": [{"message": {"content": " "}}]}):
            self.fetch(response)
            with self.assertRaises(client.ModelResponseError) as caught:
                settings.test_connection(self.cfg, "cloud")
            self.assertNotIn("chat-fixture-key", str(caught.exception))
        self.opener.return_value.open.side_effect = urllib.error.HTTPError(
            "https://fixture.invalid", 401, "chat-fixture-key", {}, io.BytesIO(b"chat-fixture-key"))
        with self.assertRaises(client.ModelUnavailable) as caught:
            settings.test_connection(self.cfg, "cloud")
        self.assertIn("401", str(caught.exception))
        self.assertNotIn("chat-fixture-key", str(caught.exception))

    def test_asr_must_use_explicit_matching_root_or_own_key(self):
        for base in ("", "https://other.invalid/v1", "https://fixture.invalid/tenant/v1",
                     "http://fixture.invalid/v1", "https://fixture.invalid:8080/v1"):
            self.asr["base_url"] = base
            with self.assertRaises(client.VoiceUnavailable):
                settings.list_voice_models(self.cfg)
        self.asr.update(base_url=self.cloud["base_url"], endpoint="https://other.invalid/native")
        with self.assertRaises(client.VoiceUnavailable):
            client._voice_cloud_target(self.cfg)
        self.opener.assert_not_called()
        self.asr["endpoint"] = ""
        self.assertEqual(client._voice_cloud_target(self.cfg)[2], "chat-fixture-key")
        self.asr.update(base_url="https://asr.invalid/v1", api_key="asr-fixture-key")
        self.fetch({"data": [{"id": "asr-model"}]})
        self.assertEqual(settings.list_voice_models(self.cfg), ["asr-model"])
        self.assertEqual(self.req.full_url, "https://asr.invalid/v1/models?kind=transcription")
        self.assertEqual(self.req.get_header("Authorization"), "Bearer asr-fixture-key")

    @unittest.skipUnless(os.name == "nt", "Windows current-user DPAPI")
    def test_protected_atomic_round_trip_and_tamper_rejection(self):
        self.asr.update(base_url="https://asr.invalid/v1", api_key="asr-fixture-key")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "settings.json"
            config.save_config(self.cfg, path)
            stored = path.read_text(encoding="utf-8")
            self.assertNotIn("fixture-key", stored)
            self.assertEqual(stored.count("dpapi:"), 3)
            loaded = config.load_config(path)
            self.assertEqual(loaded["model"], self.cfg["model"])
            self.assertEqual(loaded["voice"], self.cfg["voice"])
            self.assertNotIn("fixture-key", json.dumps(config.public_config(loaded)))
            with patch.dict(os.environ, {"DICTASCRIPT_MODEL_URL": "http://127.0.0.1:8888"}):
                self.assertFalse(config.load_config(path)["model"]["api_key"])
            with patch.object(config.os, "replace", side_effect=OSError("chat-fixture-key")):
                with self.assertRaises(config.ConfigError) as caught:
                    config.save_config(self.cfg, path)
            self.assertNotIn("fixture-key", str(caught.exception))
            self.assertEqual([path], list(Path(td).iterdir()))
            self.assertEqual(path.read_text(encoding="utf-8"), stored)
            path.write_text(stored.replace("fixture.invalid", "wrong.invalid"), encoding="utf-8")
            with self.assertRaises(config.ConfigError):
                config.load_config(path)

    def test_failed_key_protection_never_falls_back_to_plaintext(self):
        with tempfile.TemporaryDirectory() as td, patch.object(config.dictascript_dpapi, "protect",
                                                              side_effect=OSError("chat-fixture-key")):
            path = Path(td) / "settings.json"
            with self.assertRaises(config.ConfigError) as caught:
                config.save_config(self.cfg, path)
            self.assertNotIn("fixture-key", str(caught.exception))
            self.assertFalse(list(Path(td).iterdir()))


if __name__ == "__main__":
    unittest.main()
