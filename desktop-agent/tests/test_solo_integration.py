"""Offline, windowless integration: no provider, desktop input, capture or audio device."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'src-python'))

import app_launch
import config
import model_client
import model_settings
import safety_gate
import script_recorder
import scriptgen
import webui


class StandaloneBridgeTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = self.folder / 'settings.json'
        cfg = config.default_config()
        cfg['data_dir'] = str(self.folder / 'data')
        api = self.api = webui.DesktopWebApi(cfg, str(self.settings))
        self.enterContext(patch.object(api, '_win_show'))
        self.enterContext(patch.object(api, '_resolve_hwnd', return_value=None))
        self.enterContext(patch.object(api, '_sync_overlay_anchor'))
        self.enterContext(patch.object(api, '_bubble'))
        self.http = self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network forbidden')))
        self.grab = self.enterContext(patch('PIL.ImageGrab.grab', side_effect=AssertionError('capture forbidden')))
        self.addCleanup(self.http.assert_not_called)
        self.addCleanup(self.grab.assert_not_called)

    def wait_for_worker(self):
        self.api.worker.join(12)
        self.assertFalse(self.api.worker.is_alive())
        return self.api.get_state()['result']

    def execute_wait(self):
        self.assertTrue(self.api.submit('等待 200 毫秒')['ok'])
        result = self.wait_for_worker()
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['executed'], 1)
        return result

    def saved(self):
        self.api._compiling.join(8)
        self.assertFalse(self.api.state['script_generating'])
        sid = self.api.state['script_last']['id']
        view = self.api.script_preview(sid)
        self.assertTrue(view['runnable'], view)
        self.assertNotIn('revision', view)
        return sid, view['review_id']

    def test_successful_turn_save_once_preview_real_wait_and_replay(self):
        api = self.api
        self.assertIn('script_save_result', dir(api))
        self.assertNotIn('_save_completed_turn', dir(api))
        result = self.execute_wait()
        self.assertTrue(result['can_save_script'])
        self.assertEqual(api.script_list()['scripts'], [])
        self.assertFalse(api.script_save_result('stale')['ok'])
        with patch.object(api.agent, 'run', side_effect=AssertionError('must not re-execute')):
            self.assertTrue(api.script_save_result(result['run_id'])['ok'])
            self.assertFalse(api.script_save_result(result['run_id'])['ok'])
            sid, ticket = self.saved()
            self.assertEqual(api.script_list()['scripts'][0]['actions'], ['等待 200 毫秒'])
            self.assertFalse(api.script_replay(sid, {}, 'wrong')['ok'])
            self.assertTrue(api.script_replay(sid, {}, ticket)['ok'])
            self.assertFalse(api.script_replay(sid, {}, ticket)['ok'])
            replay = self.wait_for_worker()
            self.assertTrue(replay['ok'], replay)
            self.assertEqual(replay['executed'], 1)
            self.assertFalse(replay.get('can_save_script'))
            self.assertFalse(api.script_save_result(result['run_id'])['ok'])
        audit = api.agent.paths['audit'].read_text(encoding='utf-8')
        self.assertIn('script_replay', audit)
        self.assertNotIn('等待 200 毫秒', audit)

    def test_voice_text_handoff_saves_instead_of_sending_a_new_command(self):
        self.execute_wait()
        api = self.api
        api.state.update(voice_busy=True, phase='thinking')
        with api.lock, patch.object(api.agent, 'run', side_effect=AssertionError('must be local')):
            api._accept_transcript({}, 1, False, '把刚才的操作存为脚本。', {}, api._voice_generation)
        self.assertEqual(api.state['phase'], 'done')
        self.saved()
        self.assertFalse(api.submit('把刚才的操作存为脚本')['ok'])

    def test_explicit_recording_never_creates_duplicate_and_review_expires(self):
        api = self.api
        self.assertTrue(api.script_record_start('流程一')['ok'])
        result = self.execute_wait()
        self.assertFalse(result['can_save_script'])
        self.assertTrue(api.script_record_stop()['ok'])
        sid, ticket = self.saved()
        self.assertTrue(api.set_execution_style('review')['ok'])
        self.assertFalse(api.script_replay(sid, {}, ticket)['ok'])
        self.assertTrue(config.load_config(self.settings)['confirm_vision'])
        self.assertTrue(api.set_execution_style('fluid')['ok'])
        self.assertFalse(config.load_config(self.settings)['confirm_vision'])
        self.assertEqual(len(api.script_list()['scripts']), 1)

    def test_storage_is_parameter_only_and_no_partial_or_unverified_capture(self):
        action = {'action': 'type', 'text': 'ordinary-content-never-persist'}
        receipt = {'ok':True, 'index':0, 'detail':'private receipt', 'action':action}
        result = dict(ok=True, run_id='one', route='fast', executed=1, actions=[action], execution={'results':[receipt]})
        candidate = script_recorder.reusable_result(result, 'private instruction')
        self.assertTrue(candidate)
        plan = scriptgen.make_plan(candidate)
        self.assertEqual(plan['steps'][0]['param'], 'text_1')
        self.assertNotIn(action['text'], str(candidate))
        self.assertNotIn('private', str(candidate))
        for change in ({'cancelled':True},{'dry_run':True},{'executed':0},{'route':'task'},
                       {'execution':dict(results=[receipt], unverified=True)}, {'actions':[action,action]},
                       {'execution':dict(results=[dict(receipt, partial=True)])}):
            self.assertIsNone(script_recorder.reusable_result({**result, **change}, '输入文字'))
        self.assertIsNone(script_recorder.reusable_result(result, '输入密码'))

    def test_draw_replay_is_decorative_and_never_an_input(self):
        import screen_overlay
        from rpa_backend import screen_overlay as runtime_overlay
        api = self.api
        with (patch.object(screen_overlay, 'draw', return_value=True) as draw,
              patch.object(runtime_overlay, 'draw', new=draw)):
            self.assertTrue(api.submit('画一只鸭子')['ok'])
            result = self.wait_for_worker()
            self.assertTrue(result['can_save_script'], result)
            self.assertTrue(api.script_save_result(result['run_id'])['ok'])
            sid, ticket = self.saved()
            self.assertEqual(draw.call_count, 1)
            self.assertTrue(api.script_replay(sid, {}, ticket)['ok'])
            replay = self.wait_for_worker()
            self.assertTrue(replay['ok'], replay)
            self.assertEqual(draw.call_count, 2)
            self.assertEqual(draw.call_args_list[0], draw.call_args_list[1])

    def test_launch_shortcut_only_for_exact_literal_single_target(self):
        cfg = self.api.cfg
        text = '打开 Excel'
        action = app_launch.parse_command(text)
        self.assertTrue(action)
        self.assertFalse(safety_gate.assess(text, [action], cfg).requires_confirmation)
        self.assertTrue(safety_gate.assess('打开浏览器', [action], cfg).requires_confirmation)
        self.assertTrue(safety_gate.assess(text, [dict(action, args='something')], cfg).requires_confirmation)
        self.assertTrue(safety_gate.assess(text, [action, {'action':'wait','ms':200}], cfg).requires_confirmation)
        cfg['safety']['execution_style'] = 'review'
        self.assertTrue(safety_gate.assess(text, [action], cfg).requires_confirmation)

    def test_config_never_expands_restricted_allowlist_and_http_has_no_credentials(self):
        self.settings.write_text(json.dumps({'safety':{'allowed_actions':['wait']}}), encoding='utf-8')
        self.assertEqual(config.load_config(self.settings)['safety']['allowed_actions'], ['wait'])
        with self.assertRaises(config.ConfigError):
            model_settings.prepare(self.api.cfg, dict(route='cloud', model='unit', base_url='http://test.invalid', api_key='test'))
        with self.assertRaises(model_client.ModelUnavailable):
            self.api.agent.capture_screen('unconfigured')


if __name__ == '__main__':
    unittest.main()
