"""Cold-start optimisations: lazy audio imports, background UI preload, deferred warmup."""
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT.parent
sys.path[:0] = [str(ROOT), str(PKG / 'src-python'), str(PKG / 'vendor/tauri-plugin-py-runtime/python-sdk')]

import config
import webui


class LazyAudioTests(unittest.TestCase):
    def test_importing_webui_does_not_import_numpy_or_voice_input(self):
        code = (
            "import sys,time;"
            f"sys.path[:0]=[{str(ROOT)!r},{str(PKG / 'src-python')!r},{str(PKG / 'vendor/tauri-plugin-py-runtime/python-sdk')!r}];"
            "import webui;"
            "assert 'numpy' not in sys.modules and 'voice_input' not in sys.modules, 'eager audio import'"
        )
        r = subprocess.run([sys.executable, '-I', '-B', '-c', code], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr[-600:])

    def test_lazy_micrecorder_still_constructs_real_recorder_class_on_demand(self):
        import voice_input
        fake = Mock()
        with patch.object(voice_input, 'MicRecorder', return_value=fake) as impl:
            got = webui.MicRecorder(16000, 20, auto_stop=False)
        self.assertIs(got, fake)
        impl.assert_called_once_with(16000, 20, auto_stop=False)


class DeferredWarmupTests(unittest.TestCase):
    def _api(self, voice):
        api = object.__new__(webui.DesktopWebApi)
        api.cfg = {'voice': voice}
        api._warmup_started = False
        return api

    def test_only_sensevoice_enabled_schedules_warmup(self):
        for voice, want in [({'enabled': True, 'route': 'sensevoice'}, True),
                            ({'enabled': False, 'route': 'sensevoice'}, False),
                            ({'enabled': True, 'route': 'cloud'}, False),
                            ({'enabled': True, 'route': 'sapi'}, False)]:
            api = self._api(voice)
            with patch.object(webui.threading, 'Thread') as thread:
                self.assertIs(api._schedule_voice_warmup(), want)
            if want:
                thread.assert_called_once()
                self.assertEqual(thread.call_args.kwargs.get('name'), 'voice-model-warmup')
                self.assertTrue(thread.call_args.kwargs.get('daemon'))
            else:
                thread.assert_not_called()

    def test_warmup_runs_delayed_in_worker_not_during_ready(self):
        api = self._api({'enabled': True, 'route': 'sensevoice'})
        with patch.object(webui.threading, 'Thread') as thread:
            self.assertTrue(api._schedule_voice_warmup())
        target = thread.call_args.kwargs.get('target')
        self.assertIsNotNone(target)
        with patch.object(webui.time, 'sleep') as sleep, patch('sensevoice_asr.warmup') as warm:
            target()
        sleep.assert_called_once_with(0.12)
        warm.assert_called_once_with(api.cfg)
        # Scheduling is one-shot for the lifetime of the api.
        with patch.object(webui.threading, 'Thread') as another:
            self.assertFalse(api._schedule_voice_warmup())
        another.assert_not_called()


class NativePreloadTests(unittest.TestCase):
    def test_native_session_preloads_ui_in_background_only_when_not_headless(self):
        import native_bridge
        with patch.dict(os.environ, {'DICTASCRIPT_HEADLESS_CHECK': '1'}):
            with patch.object(native_bridge, '_preload_webui') as preload:
                session = native_bridge.Session()
                time.sleep(0.03)
                preload.assert_not_called()
                session.close()
        called = threading.Event()
        with patch.dict(os.environ, {'DICTASCRIPT_HEADLESS_CHECK': '0'}):
            with patch.object(native_bridge, '_preload_webui', side_effect=called.set):
                session = native_bridge.Session()
                self.assertTrue(called.wait(1.0))
                session.close()


if __name__ == '__main__':
    unittest.main()
