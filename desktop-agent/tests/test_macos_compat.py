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
for _p in (str(ROOT), str(SRC_PYTHON), str(ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from macos_fakes import use_fake_desktop  # noqa: E402

if sys.platform == "darwin":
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
        use_fake_desktop(self)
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

    def test_macos_native_ax_desktop_and_locators(self):
        import macos_ax, flow_locators
        use_fake_desktop(self)
        # _uia_run runs cleanly on macOS via worker thread
        self.assertEqual(tools_desktop._uia_run(lambda: 42), 42)
        guidance = macos_ax.accessibility_guidance()
        self.assertIn("trusted", guidance)
        self.assertIn("settings_url", guidance)
        wins = flow_locators.list_windows_win32(include_minimized=False)
        self.assertIsInstance(wins, list)
        if wins:
            info = flow_locators.window_info(wins[0]["hwnd"])
            self.assertIsNotNone(info)
            self.assertEqual(info["hwnd"], wins[0]["hwnd"])
            class _Ctx:
                task_ctx = None
                def check(self): pass
            obs = tools_desktop._desktop_observe({"hwnd": wins[0]["hwnd"], "max_nodes": 20}, _Ctx())
            self.assertTrue(obs["ok"])
            self.assertEqual(obs["layer"], "ax")
            # output_schema 不含 platform（additionalProperties:false），改为核对 schema 内字段
            self.assertIn("elements", obs["data"])
            v = tools_desktop._verify_desktop_observe({}, obs, None)
            self.assertTrue(v["verified"])

    def test_macos_native_office_xlsx_and_docx(self):
        import tools_office
        # Win32 STA is still rejected cleanly, while process snapshot & native Office backends work
        with self.assertRaises(RuntimeError):
            office_com.run_in_sta(lambda: None)
        pids = office_com.snapshot_process_pids()
        self.assertIsInstance(pids, dict)
        self.assertGreater(len(pids), 0)
        self.assertTrue(office_com.progid_installed("Excel.Application"))
        self.assertTrue(office_com.progid_installed("Word.Application"))

        class _Ctx:
            task_ctx = None
            def check(self): pass
            def remaining(self, d=60.0): return d
            def register_undo(self, *a, **kw): pass

        ctx = _Ctx()
        avail = tools_office._office_available({}, ctx)
        self.assertTrue(avail["ok"])
        self.assertIn("Excel.Application", avail["data"]["sheet_apps"])
        self.assertIn("Word.Application", avail["data"]["doc_apps"])

        with tempfile.TemporaryDirectory() as td:
            xlsx = str(Path(td) / "demo.xlsx")
            wres = tools_office._office_sheet_write(
                {"path": xlsx, "sheet_name": "测试表", "columns": ["姓名", "分数"], "rows": [["张三", 95], ["李四", 88]]},
                ctx,
            )
            self.assertTrue(wres["ok"])
            vw = tools_office._verify_sheet_write(
                {"columns": ["姓名", "分数"], "rows": [["张三", 95], ["李四", 88]]},
                wres, ctx,
            )
            self.assertTrue(vw["verified"], vw)
            ares = tools_office._office_sheet_append({"path": xlsx, "rows": [["王五", 92]]}, ctx)
            self.assertTrue(ares["ok"])
            # schema 字段是 total_rows（row_count 会被 additionalProperties:false 拒绝）
            # total_rows 与 Windows 一致：物理最后非空行（含表头）。
            self.assertEqual(ares["data"]["total_rows"], 4)
            self.assertEqual(ares["data"]["added"], 1)
            rres = tools_office._office_sheet_read({"path": xlsx}, ctx)
            self.assertTrue(rres["ok"])
            self.assertEqual(rres["data"]["row_count"], 3)
            self.assertEqual(rres["data"]["rows"][2], ["王五", 92])

            docx_path = str(Path(td) / "demo.docx")
            blocks = [
                {"type": "heading", "level": 1, "text": "DictaScript 测试报告"},
                {"type": "paragraph", "text": "macOS 原生 python-docx 读写验证通过。"},
            ]
            dw = tools_office._office_doc_write({"path": docx_path, "blocks": blocks}, ctx)
            self.assertTrue(dw["ok"])
            vdw = tools_office._verify_doc_write({"blocks": blocks}, dw, ctx)
            self.assertTrue(vdw["verified"], vdw)
            dr = tools_office._office_doc_read({"path": docx_path}, ctx)
            self.assertTrue(dr["ok"])
            self.assertIn("DictaScript 测试报告", dr["data"]["text"])
            self.assertIn("python-docx", dr["data"]["text"])

    def test_live_sensevoice_asr_and_silero_vad_when_models_present(self):
        import subprocess, wave
        import sensevoice_asr, endpoint_vad
        try:
            sensevoice_asr.resolve_model_dir()
            vad_path = sensevoice_asr.resolve_vad_model_path()
        except Exception:
            self.skipTest("Local offline SenseVoice/VAD weights not downloaded yet")
        with tempfile.TemporaryDirectory() as td:
            aiff = Path(td) / "sample.aiff"
            wav16k = Path(td) / "sample_16k.wav"
            subprocess.run(["/usr/bin/say", "-v", "Tingting", "-o", str(aiff), "打开浏览器并搜索今天北京天气"], check=True)
            subprocess.run(["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(aiff), str(wav16k)], check=True)
            vad_model = endpoint_vad.acquire_silero_vad(vad_path)
            events = []
            try:
                evad = endpoint_vad.AutoEndpointVAD(vad_model, silence_ms=500, min_speech_ms=150)
                with wave.open(str(wav16k), "rb") as wf:
                    pcm = wf.readframes(wf.getnframes())
                pcm_padded = pcm + bytes(16000 * 2 * 800 // 1000)
                for i in range(0, len(pcm_padded), 1024):
                    chunk = pcm_padded[i:i+1024]
                    if len(chunk) < 1024:
                        chunk += bytes(1024 - len(chunk))
                    events.extend(evad.feed(chunk))
            finally:
                endpoint_vad.release_silero_vad(vad_path, vad_model)
            types = [e.get("type") for e in events]
            self.assertIn("start", types)
            self.assertIn("end", types)
            res = sensevoice_asr.transcribe_wav_sensevoice(str(wav16k))
            self.assertEqual(res["route"], "sensevoice")
            self.assertIn("浏览器", res["text"])
            self.assertIn("天气", res["text"])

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
