# -*- coding: utf-8 -*-
"""macOS compatibility unit tests for DictaScript Voice Assistant."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC_PYTHON = ROOT.parent / "src-python"
for _p in (str(ROOT), str(SRC_PYTHON)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config
import dictascript_dpapi
import hotkeys
import office_com
import sapi_tts
import single_instance
import tools_desktop
import tools_system
import webui
from tool_registry import ToolError


@unittest.skipUnless(sys.platform == "darwin", "macOS-specific compatibility tests")
class MacOSCompatTests(unittest.TestCase):
    def test_config_dirs_use_application_support(self):
        expected_app = Path.home() / "Library" / "Application Support" / "DictaScript"
        self.assertEqual(config.APP_DIR, expected_app)
        self.assertEqual(config.DEFAULT_DATA_DIR, expected_app / "data")

    def test_keychain_protect_unprotect_and_scope_binding(self):
        with patch.dict(os.environ, {"DICTASCRIPT_KEYCHAIN_BACKEND": "memory"}):
            token = dictascript_dpapi.protect("sk-test-secret-12345", "scope-a")
            self.assertTrue(token.startswith("keychain:"))
            self.assertNotIn("sk-test-secret-12345", token)
            self.assertEqual(dictascript_dpapi.unprotect(token, "scope-a"), "sk-test-secret-12345")
            with self.assertRaises(OSError):
                dictascript_dpapi.unprotect(token, "scope-b")
            tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
            with self.assertRaises(OSError):
                dictascript_dpapi.unprotect(tampered, "scope-a")
            with self.assertRaises(config.ConfigError):
                config.validate_key(token)

    def test_config_save_and_load_encrypts_keys_with_keychain(self):
        with patch.dict(os.environ, {"DICTASCRIPT_KEYCHAIN_BACKEND": "memory"}):
            with tempfile.TemporaryDirectory() as td:
                cfg_path = Path(td) / "settings.json"
                cfg = config.default_config()
                cfg["model"]["cloud"]["base_url"] = "https://api.example.com/v1"
                cfg["model"]["cloud"]["model"] = "demo-model"
                cfg["model"]["cloud"]["api_key"] = "sk-live-demo-key"
                config.save_config(cfg, cfg_path)
                raw = cfg_path.read_text(encoding="utf-8")
                self.assertIn("keychain:", raw)
                self.assertNotIn("sk-live-demo-key", raw)
                loaded = config.load_config(cfg_path)
                self.assertEqual(loaded["model"]["cloud"]["api_key"], "sk-live-demo-key")

    def test_posix_flock_single_instance_blocks_second_process(self):
        import macos_platform
        lock_name = f"DictaScript.TestLock.{os.getpid()}"
        try:
            first, detail = single_instance.acquire_gui_instance(lock_name)
            self.assertTrue(first, detail)
            code = (
                "import sys; sys.path.insert(0, " + repr(str(ROOT)) + "); "
                "import single_instance; ok, d = single_instance.acquire_gui_instance(" + repr(lock_name) + "); "
                "print('OK' if ok else 'LOCKED')"
            )
            proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=10)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "LOCKED")
        finally:
            macos_platform.release_gui_lock(lock_name)

    def test_macos_tts_say_completion_and_cancel(self):
        import macos_platform

        class _FakeProc:
            def __init__(self, polls):
                self._polls = list(polls)
                self.returncode = 0
                self.terminated = False
            def poll(self):
                if self._polls:
                    return self._polls.pop(0)
                return 0
            def terminate(self):
                self.terminated = True
                self._polls = [-15]
                self.returncode = -15
            def wait(self, timeout=None):
                return self.returncode
            def kill(self):
                self.returncode = -9

        done = threading.Event()
        fake_ok = _FakeProc([None, 0])
        with patch("macos_platform.subprocess.Popen", return_value=fake_ok):
            self.assertTrue(macos_platform.speak_macos("你好", done))

        cancel = threading.Event()
        cancel.set()
        self.assertFalse(macos_platform.speak_macos("被取消", cancel))
        self.assertTrue(sapi_tts.status()["pending"] >= 0)

    def test_hotkey_thread_graceful_on_macos(self):
        th = hotkeys.start_global_hotkey("ctrl+alt+d", lambda: None, timeout=1.0)
        self.assertIsNotNone(th)
        self.assertTrue(th.ready.is_set())
        self.assertTrue(bool(th.error))
        th.stop()

    def test_screen_monitors_windows_and_symlink_guard(self):
        import macos_platform
        w, h = macos_platform.screen_size()
        self.assertGreater(w, 0)
        self.assertGreater(h, 0)
        mons = tools_system._monitors()
        self.assertGreaterEqual(len(mons), 1)
        self.assertEqual(mons[0]["width"], w)
        with tempfile.TemporaryDirectory() as td:
            real_dir = Path(td) / "real"
            real_dir.mkdir()
            link_dir = Path(td) / "link"
            link_dir.symlink_to(real_dir)
            self.assertFalse(macos_platform.is_redirected_path(real_dir, strict=True))
            self.assertTrue(macos_platform.is_redirected_path(link_dir, strict=True))

    def test_win32_only_subsystems_return_clean_errors(self):
        with self.assertRaises(ToolError) as ctx:
            tools_desktop._uia_run(lambda: None)
        self.assertEqual(ctx.exception.code, "E_PLATFORM_UNSUPPORTED")
        with self.assertRaises(RuntimeError):
            office_com.run_in_sta(lambda: None)
        self.assertEqual(office_com.snapshot_process_pids(), {})

    def test_webui_api_instantiates_cleanly_on_macos(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = str(Path(td) / "data")
            api = webui.DesktopWebApi(cfg, config_path=str(Path(td) / "settings.json"))
            try:
                st = api.get_state()
                self.assertIsInstance(st, dict)
                self.assertIn("phase", st)
            finally:
                api._shutdown()


if __name__ == "__main__":
    unittest.main()
