"""Failure-path atomicity and diagnostics for mode switches and config keys.

Offline only: temp settings/data dirs, synthetic keys (never real), mocked window/DPAPI.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for name in ('desktop-agent', 'src-python', 'vendor/tauri-plugin-py-runtime/python-sdk'):
    p = str(ROOT / name)
    if p not in sys.path:
        sys.path.insert(0, p)

import config  # noqa: E402
import webui  # noqa: E402


class SettingsFailureAtomicityTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'DICTASCRIPT_HEADLESS_CHECK': '1'}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = config.default_config()
        cfg.update(data_dir=str(self.root / 'data'), double_esc=False, stop_hotkey='disabled')
        self.api = webui.DesktopWebApi(cfg, str(self.root / 'settings.json'))
        for name in ('_rect', '_resolve_hwnd', '_win_show', '_sync_overlay_anchor', '_bubble',
                     '_return_to_mini', '_maybe_tts', '_history_finish'):
            self.enterContext(patch.object(self.api, name, return_value=None))
        self.enterContext(patch.object(webui, '_work_area_for_hwnd', return_value=None))
        self.addCleanup(self.api._shutdown)

    def test_set_mode_task_rejected_while_busy_in_continuous_has_no_side_effects(self):
        api = self.api
        for state_patch in (
            {'busy': True, 'voice_busy': False, 'voice_recording': False, 'phase': 'executing'},
            {'busy': False, 'voice_busy': True, 'voice_recording': False, 'phase': 'thinking'},
        ):
            with self.subTest(state=state_patch['phase']):
                api.state.update(mode='continuous', continuous=True, **state_patch)
                epoch = api._continuous_epoch
                with patch.object(api, 'stop', return_value={'ok': True, 'cancelled': True}) as stop_mock:
                    r = api.set_mode('task')
                self.assertFalse(r['ok'])
                self.assertIn('长任务', r.get('error', ''))
                stop_mock.assert_not_called()
                self.assertTrue(api.state['continuous'])
                self.assertEqual(api.state['mode'], 'continuous')
                self.assertEqual(api._continuous_epoch, epoch)
        api.state.update(busy=False, voice_busy=False)

    def test_set_mode_idle_continuous_to_task_and_single_still_succeed(self):
        api = self.api

        def fake_stop(*_a, **_k):
            api.state.update(voice_recording=False, voice_busy=False, busy=False, phase='idle')
            return {'ok': True, 'cancelled': True}

        api.state.update(mode='continuous', continuous=True, busy=False, voice_busy=False,
                         voice_recording=True, phase='recording')
        with patch.object(api, 'stop', side_effect=fake_stop):
            r = api.set_mode('task')
        self.assertTrue(r['ok'], r)
        self.assertEqual(api.state['mode'], 'task')
        self.assertFalse(api.state['continuous'])

        api.state.update(mode='continuous', continuous=True, busy=False, voice_busy=False,
                         voice_recording=True, phase='recording')
        with patch.object(api, 'stop', side_effect=fake_stop):
            r2 = api.set_mode('single')
        self.assertTrue(r2['ok'], r2)
        self.assertEqual(api.state['mode'], 'single')
        self.assertFalse(api.state['continuous'])

    def test_transform_keys_reports_key_format_error_instead_of_misleading_dpapi_error(self):
        for bad_key, expected_part in (('bad key with space', '格式不正确'),
                                       ('line1\nline2', '格式不正确'),
                                       ('***', '真实的 API Key')):
            with self.subTest(kind='encrypt', expected=expected_part):
                cfg = config.default_config()
                cfg['model']['cloud']['api_key'] = bad_key
                with patch.object(config.dictascript_dpapi, 'protect', return_value='dpapi:ok') as prot:
                    with self.assertRaises(config.ConfigError) as ctx:
                        config._transform_keys(cfg, decrypt=False)
                msg = str(ctx.exception)
                self.assertIn(expected_part, msg)
                self.assertNotIn('DPAPI', msg)
                prot.assert_not_called()

        cfg = config.default_config()
        cfg['model']['cloud']['api_key'] = 'dpapi:cipher'
        with patch.object(config.dictascript_dpapi, 'unprotect', return_value='bad decrypted\nkey'):
            with self.assertRaises(config.ConfigError) as ctx:
                config._transform_keys(cfg, decrypt=True)
        self.assertIn('格式不正确', str(ctx.exception))
        self.assertNotIn('DPAPI', str(ctx.exception))

        cfg_ok = config.default_config()
        cfg_ok['model']['cloud']['api_key'] = 'sk-syntheticValidKey123'
        with patch.object(config.dictascript_dpapi, 'protect', return_value='dpapi:ciphertext') as prot:
            config._transform_keys(cfg_ok, decrypt=False)
        self.assertEqual(cfg_ok['model']['cloud']['api_key'], 'dpapi:ciphertext')
        self.assertEqual(prot.call_count, 1)

        with patch.object(config.dictascript_dpapi, 'protect', side_effect=RuntimeError('synthetic dpapi failure')):
            with self.assertRaises(config.ConfigError) as ctx2:
                config._transform_keys(config.default_config() | {'model': {**config.default_config()['model'], 'cloud': {**config.default_config()['model']['cloud'], 'api_key': 'sk-syntheticValidKey123'}}}, decrypt=False)
        self.assertIn('DPAPI', str(ctx2.exception))

    def test_run_worker_logs_internal_exception_without_leaking_details_to_user(self):
        api = self.api
        api.state.update(mode='single', busy=True, phase='thinking')
        with patch.object(webui.router, 'is_pure_wait', return_value=False), \
             patch.object(api, '_use_agent_core', return_value=False), \
             patch.object(api.agent, 'run', side_effect=RuntimeError('synthetic-internal-secret-detail')), \
             patch.object(webui, '_error_log') as err_log:
            api._run_worker('合成测试内部错误指令', history_id='hist-synthetic-1')
        self.assertTrue(err_log.called, 'internal submission exception must be written to local error log')
        logged = ' '.join(str(c.args[0]) for c in err_log.call_args_list)
        self.assertIn('RuntimeError', logged)
        self.assertFalse(api.state['busy'])
        shown = str(api.state.get('status') or '') + str(api.state.get('result') or '')
        self.assertNotIn('synthetic-internal-secret-detail', shown)


if __name__ == '__main__':
    unittest.main()
