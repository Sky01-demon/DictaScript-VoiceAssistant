"""Local integration and release-contract checks. Never open a GUI, service or device."""
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SDK = ROOT/'vendor/tauri-plugin-py-runtime/python-sdk'
for path in (ROOT/'desktop-agent',ROOT/'src-python',SDK):
    sys.path.insert(0,str(path))

import config
import host_window
import native_bridge
import tauri_runtime
from tauri_runtime.cli import bundle
import webui


class NativeIntegration(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ,{'DICTASCRIPT_HEADLESS_CHECK':'1'}))
        self.enterContext(patch('socket.socket.connect',side_effect=AssertionError('no networking')))
        self.enterContext(patch('PIL.ImageGrab.grab',side_effect=AssertionError('no screenshot')))
        self.session = native_bridge.install(tauri_runtime.App(stdio=False))
        self.addCleanup(self.session.close)

    def call(self, name, *args, hwnd='0'):
        return self.session.dispatch(name,list(args),hwnd)

    def test_bridge_coverage_and_no_implicit_permissions(self):
        html = (ROOT/'desktop-agent/web/index.html').read_text(encoding='utf-8')
        rust = (ROOT/'src-tauri/src/bridge.rs').read_text(encoding='utf-8')
        browser = set(re.findall(r"'([a-z_]+)'", html.split('const bridgeMethods = [',1)[1].split('];',1)[0]))
        host = set(re.findall(r'"([a-z_]+)"',rust.split('const METHODS:',1)[1].split('];',1)[0]))
        self.assertEqual(browser, native_bridge._METHODS | {'minimize','close_window'})
        self.assertEqual(host,native_bridge._METHODS)
        acl = json.loads((ROOT/'src-tauri/capabilities/main.json').read_text(encoding='utf8'))
        self.assertEqual(acl['permissions'],['allow-ds-call'])
        self.assertEqual(acl['windows'],['main'])
        self.assertTrue(acl['local'])

    def test_owner_identity_and_fresh_profile(self):
        with self.assertRaises(tauri_runtime.TauriError):
            self.call('get_state')
        with patch.object(config,'load_config',side_effect=AssertionError('must not load user credentials')):
            ready = self.call('ready',{})
        self.assertFalse(ready['model_profiles']['cloud']['key_set'])
        self.assertFalse(ready['voice_enabled'])
        self.assertEqual(self.call('ready',{})['data_dir'],ready['data_dir'])
        for method, params in [('_public_state',[]), ('close_window',[]), ('voice_start',[]), ('pick_wav',[]),
                               ('submit',['打开记事本']), ('submit',['等待 200 毫秒，再发送']), ('submit',['等待 5001 毫秒'])]:
            with self.subTest(method=method), self.assertRaises(tauri_runtime.TauriError) as caught:
                self.call(method,*params)
            self.assertEqual(caught.exception.code,'forbidden')
        for handle in ('01','3','-1',True,2,{},'0x0'):
            with self.assertRaises(tauri_runtime.TauriError):
                self.call('get_state',hwnd=handle)
        self.session.close()
        self.assertFalse(Path(ready['data_dir']).exists())
        with self.assertRaises(tauri_runtime.TauriError):
            self.call('ready',{})

    def test_stop_before_worker_starts_cannot_be_reset_by_engine(self):
        self.call('ready',{})
        api = self.session.api
        pending, release = threading.Event(),threading.Event()
        original = api._run_worker
        def block(text):
            pending.set()
            if release.wait(5):
                original(text)
        with patch.object(api,'_run_worker',side_effect=block), patch.object(api.agent,'run',side_effect=AssertionError) as run:
            try:
                self.assertTrue(self.call('submit','等待 500 毫秒')['ok'])
                self.assertTrue(pending.wait(3))
                self.assertTrue(self.call('emergency_stop')['ok'])
            finally:
                release.set()
                api.worker.join(4)
            self.assertEqual(self.call('get_state')['phase'],'cancelled')
            run.assert_not_called()
        self.assertTrue(self.call('submit','等待 100 毫秒')['ok'])
        api.worker.join(5)
        self.assertEqual(self.call('get_state')['phase'],'done')

    def test_desktop_activation_requires_real_parent_and_never_receives_webview_override(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ,{'DICTASCRIPT_HEADLESS_CHECK':'0'}):
            cfg = config.default_config()
            cfg.update(data_dir=td,config_path=str(Path(td)/'test.json'))
            native = native_bridge.Session()
            with patch.object(config,'load_config',return_value=cfg), patch.object(host_window,'bind',side_effect=ValueError) as bind:
                with self.assertRaises(tauri_runtime.TauriError):
                    native.dispatch('ready',[{'hwnd':5}],'0')
                bind.assert_not_called()
                with self.assertRaises(ValueError):
                    native.dispatch('ready',[{'hwnd':5}],'123')
                self.assertEqual(bind.call_args.args[1],123)
                self.assertIsNone(native.api)
                native.close()

    def test_sdk_build_flags_and_developer_template(self):
        cfg = bundle.load_config(ROOT)
        self.assertTrue(cfg.harden)
        self.assertEqual((cfg.name,cfg.entry),('engine','tauri_sidecar.py'))
        self.assertIn(f'--user-plugin={bundle.plugin_path()}', bundle.nuitka_command(cfg,ROOT/'build',()))
        self.assertTrue(Path(bundle.plugin_path()).resolve().is_relative_to(SDK))
        self.assertNotIn('nuitka',sys.modules)


if __name__=='__main__':
    unittest.main()
