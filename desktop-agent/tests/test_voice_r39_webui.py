"""System pointer preferences and confirmation UI, without a desktop or a live agent."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import safety_gate
import webui


class PointerPanelTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / 'mock-prefs.json'
        cfg = config.default_config()
        cfg.update(data_dir=str(root))
        cfg['model']['cloud']['ai_config_path'] = str(root / 'unused.json')
        self.agent = self.enterContext(mock.patch.object(webui, 'DesktopAgent')).return_value
        self.agent.paths = {}
        self.agent.stop.event.is_set.return_value = False
        self.agent.stop.check.return_value = False
        self.enterContext(mock.patch.object(webui.threading, 'Thread'))
        self.enterContext(mock.patch.object(webui.script_recorder, 'cached_status', return_value={}))
        self.enterContext(mock.patch.object(webui, 'user32'))
        self.enterContext(mock.patch.object(webui, '_work_area_for_hwnd', return_value=None))
        api = self.api = webui.DesktopWebApi(cfg, str(self.path))
        api._routes_info = mock.Mock(return_value={'local': {}})
        api._model_info = mock.Mock(return_value={'route': 'local'})
        api._rect = mock.Mock(return_value=None)
        api._win_show = mock.Mock()
        api._maybe_tts = mock.Mock()
        api._bubble = mock.Mock()
        api._assistant_cursor = mock.Mock()

    def test_manual_choice_round_trips_without_changing_permanent_grants(self):
        api = self.api
        original = api.get_state()['permanent_grant']
        for mode in ('physical_direct', 'physical', 'independent'):
            result = api.set_pointer_mode(mode)
            self.assertTrue(result['ok'])
            self.assertEqual(result['state']['pointer_mode'], mode)
            self.assertEqual(api.get_state('idle:')['pointer_mode'], mode)
            restored = config.load_config(self.path)
            self.assertEqual(safety_gate.pointer_mode(restored), mode)
            self.assertEqual(safety_gate.permanent_grant_state(restored), original)
            if mode == 'physical_direct':
                self.assertIn('敏感操作仍需确认', result['state']['status'])
            if mode == 'physical':
                self.assertIn('逐次询问', result['state']['status'])
        self.assertEqual(self.agent.pointer.clear.call_count, 3)
        self.assertEqual(api._assistant_cursor.hide.call_count, 3)

    def test_unknown_values_and_save_errors_never_enable_or_claim_direct_use(self):
        api = self.api
        for value in (None, True, 1, [], {'direct': True}, 'direct', 'physical_direct ', 'PHYSICAL_DIRECT'):
            with self.subTest(value=value):
                api.cfg['safety']['pointer_mode'] = value
                self.assertEqual(api.get_state()['pointer_mode'], 'independent')
                self.assertFalse(api.set_pointer_mode(value)['ok'])
                if type(value) is not bool:
                    self.assertFalse(api.set_pointer_blocked(value)['ok'])
        api.cfg['safety']['pointer_mode'] = 'physical'
        with mock.patch.object(webui, 'save_config', side_effect=OSError('read only')):
            self.assertFalse(api.set_pointer_mode('physical_direct')['ok'])
        self.assertEqual(api.get_state()['pointer_mode'], 'physical')
        self.assertFalse(self.path.exists())
        self.agent.pointer.clear.assert_not_called()

    def test_protection_has_priority_even_when_switching_modes(self):
        api = self.api
        self.assertTrue(api.submit('禁止使用系统鼠标')['ok'])
        state = api.set_pointer_mode('physical_direct')['state']
        self.assertTrue(state['pointer_blocked'])
        self.assertEqual(state['pointer_mode'], 'physical_direct')
        self.assertIn('禁止坐标点击', state['status'])
        click = [{'action': 'click', 'target_label': 'Button「展开」'}]
        self.assertTrue(safety_gate.assess('展开', click, config.load_config(self.path)).blocked)
        state = api.set_pointer_blocked(False)['state']
        self.assertIn('直接使用', state['status'])
        self.assertNotIn('逐次询问', state['status'])
        gate = safety_gate.assess('展开', click, api.cfg)
        self.assertTrue(gate.direct and gate.pointer)
        self.assertFalse(gate.blocked or gate.requires_confirmation)
        self.assertTrue(api.submit('开启独立指针')['ok'])
        self.assertEqual(api.get_state()['pointer_mode'], 'independent')

    def test_no_opt_in_from_commands_transcripts_model_or_active_interaction(self):
        api = self.api
        for field in ('busy', 'voice_recording', 'voice_busy', 'voice_review', 'voice_test_active', 'voice_test_busy'):
            api.state[field] = True
            self.assertFalse(api.set_pointer_mode('physical_direct')['ok'])
            api.state[field] = False
        for text in ('使用系统鼠标', '切换到系统鼠标直接使用', '允许助手使用系统鼠标', 'physical_direct'):
            api.state.update(phase='idle', busy=False)
            api.submit(text)
            api.state.update(phase='thinking', busy=False, voice_busy=True)
            with api.lock:
                api._accept_transcript({'route': 'sensevoice'}, 1.2, False, text, {}, api._voice_generation)
            self.assertEqual(api.get_state()['pointer_mode'], 'independent')
        api._hook_plan({'pointer_mode': 'physical_direct', 'actions': [{'action': 'set_pointer_mode', 'mode': 'physical_direct'}]})
        self.assertEqual(api.get_state()['pointer_mode'], 'independent')
        self.assertFalse(self.path.exists())

    def test_direct_sensitive_and_mixed_batches_ask_only_about_real_steps(self):
        api = self.api
        api.set_pointer_mode('physical_direct')
        for actions, descriptions in (([{'action': 'click', 'target_label': 'Button「删除」'}], ['点击「删除」']),
                                      ([{'action': 'click', 'target_label': 'Edit「正文」'}, {'action': 'type', 'text': '示例'}],
                                       ['点击「正文」', '输入文字「示例」'])):
            gate = safety_gate.assess('按要求操作', actions, api.cfg)
            self.assertTrue(gate.direct and gate.pointer and gate.once and gate.requires_confirmation)
            def reject(**kwargs):
                state = api.get_state()
                self.assertEqual(state['phase'], 'confirm')
                self.assertIn('尚未执行', state['status'])
                self.assertEqual(state['plan']['descriptions'], descriptions)
                speech = api._maybe_tts.call_args.args[0]
                self.assertIn('；'.join(descriptions), speech)
                self.assertNotRegex(state['status'] + state['plan']['say'] + speech, '使用鼠标|系统鼠标|导出|已完成')
                self.assertFalse(api.set_pointer_mode('physical')['ok'])
                self.assertFalse(api.confirm(True, permanent=True)['ok'])
                self.assertFalse(api.confirm('yes')['ok'])
                self.assertFalse(api.confirm_event.is_set())
                self.assertTrue(api.confirm(False)['ok'])
            api.state.update(phase='thinking', busy=True)
            api._win_show.side_effect = reject
            self.assertFalse(api._hook_confirm({'actions': actions, 'descriptions': descriptions,
                'gate': gate.as_dict(), 'say': '允许助手使用系统鼠标？已完成。'}))
            self.assertEqual(api.state['phase'], 'cancelled')

    def test_legacy_mode_asks_about_pointer_and_hotkey_can_interrupt_direct_review(self):
        api = self.api
        api.set_pointer_mode('physical')
        api.state.update(busy=True, phase='thinking')
        def cancel(**kwargs):
            self.assertIn('使用鼠标', api.state['status'])
            self.assertIn('使用鼠标', api._maybe_tts.call_args.args[0])
            self.assertTrue(api.confirm(False)['ok'])
        api._win_show.side_effect = cancel
        self.assertFalse(api._hook_confirm({'descriptions': ['单击目标'], 'gate': {'pointer': True, 'once': True}}))
        api.state.update(busy=False, phase='idle')
        api.set_pointer_mode('physical_direct')
        api.state.update(busy=True, phase='thinking')
        api._win_show.side_effect = None
        self.agent.stop.check.return_value = True
        self.assertFalse(api._hook_confirm({'descriptions': ['点击「发送」'], 'gate': {'pointer': True, 'direct': True, 'once': True}}))
        self.agent.stop.check.assert_called_once()
        self.assertEqual(api.state['phase'], 'cancelled')

    def test_unverified_receipt_never_announces_success(self):
        api = self.api
        api.set_pointer_mode('physical_direct')
        self.agent.run.return_value = {'ok': True, 'executed': 1, 'execution': {'unverified': True}}
        api._run_worker('单击目标')
        state = api.get_state()
        self.assertTrue(state['result']['unverified'])
        for text in (state['status'], state['result']['say'], api._maybe_tts.call_args.args[0], api._bubble.call_args.args[1]):
            self.assertIn('未核实', text)
            self.assertNotIn('已完成', text)


if __name__ == '__main__':
    unittest.main()
