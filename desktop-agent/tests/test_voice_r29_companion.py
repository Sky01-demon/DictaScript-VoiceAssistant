"""Window and voice feedback regressions; no desktop I/O, microphone or network."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agent
import config
import voice_input
import webui


class CompanionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cfg = config.default_config()
        cfg['data_dir'] = tmp.name
        cfg['model']['cloud']['ai_config_path'] = str(self.root / 'missing.json')
        api = self.api = webui.DesktopWebApi(cfg)
        api._sync_overlay_anchor = mock.Mock()
        api._resolve_hwnd = lambda: 100
        api.hwnd = 100
        self.rect = [485, 640, 950, 270]
        api._rect = lambda: tuple(self.rect)
        api._set_geometry = lambda *a, **kw: self.rect.__setitem__(slice(None), a[:4])
        self.enterContext(mock.patch.object(webui, '_work_area_for_hwnd', return_value=(0, 0, 1920, 1020)))

    def test_three_sizes_keep_center_or_pinned_edge_without_rounding_drift(self):
        api = self.api
        for x, strip_x in [(0, 0), (485, 673), (970, 1345)]:
            self.rect[:] = x, 640, 950, 270
            for _ in range(3):
                api.set_compact(True)
                api.resize_height(56, 1.25, 'top')
                self.assertEqual(self.rect, [strip_x, 640, 575, 70])
                api.set_mini(True)
                self.assertTrue(api.resize_height(350, 1.25)['skipped'])
                self.assertEqual(self.rect[2:], [70, 70])
                api.set_mini(False)
                self.assertEqual(self.rect, [strip_x, 640, 575, 70])
                api.set_compact(False)
                api.resize_height(216, 1.25, 'top')
                self.assertEqual(self.rect, [x, 640, 950, 270])

    def test_restore_during_drag_cannot_revert_to_disc_size(self):
        api = self.api
        api.set_mini(True)
        with mock.patch.object(webui, '_cursor_pos', return_value=(1400, 780)), \
                mock.patch.object(webui, '_left_button_down', return_value=True), \
                mock.patch.object(webui, '_virtual_screen_rect', return_value=(0, 0, 1920, 1080)):
            self.assertTrue(api.drag_start(1, 28, 28)['ok'])
            api.drag_move(False, 1)
            self.assertEqual(self.rect, [1365, 745, 70, 70])
            api.set_mini(False)
            self.assertFalse(api.drag_move(True, 1)['ok'])
            self.assertFalse(api.drag_start(2, 28, 28)['ok'])
            self.assertEqual(self.rect, [485, 640, 950, 270])

    def test_no_snap_on_click_and_zero_inset_at_100_percent(self):
        api = self.api
        api.dpr = 1
        api.set_mini(True)
        self.assertFalse(api.drag_start(1, -2, 4)['ok'])
        with mock.patch.object(api, '_snap_window_to_edges') as snap:
            api.drag_start(2, 15, 25)
            api.drag_end(2, False)
            snap.assert_not_called()
        with mock.patch.object(webui, '_cursor_pos', return_value=(-100, -100)), \
                mock.patch.object(webui, '_virtual_screen_rect', return_value=(0, 0, 1920, 1080)):
            api.drag_start(3, 15, 25)
            api.drag_move(True, 3)
            self.assertEqual(self.rect, [0, 0, 56, 56])

    def test_signal_only_is_minimal_but_attention_always_gets_a_full_frame(self):
        api = self.api
        api.state.update(mini=True, phase='recording', voice_recording=True, voice_transcript='private',
                         result={'run_id':'r', 'say':'private', 'executed':1, 'ok':True})
        api._recorder = SimpleNamespace(level=.241, vad_phase='speaking')
        with mock.patch.object(api, '_routes_info', side_effect=AssertionError('no config on meter tick')):
            pulse = api.get_state('mini')
            self.assertTrue(pulse['signal_only'])
            self.assertNotIn('private', str(pulse))
            self.assertEqual(pulse['mic_level'], .241)
            self.assertEqual(pulse['vad_phase'], 'speaking')
            self.assertNotIn('plan', pulse)
        api.state.update(phase='confirm', plan={'say':'check'}, voice_recording=False)
        self.assertEqual(api.get_state('mini')['plan']['say'], 'check')
        api.state.update(phase='review', voice_review=True)
        self.assertIn('voice_transcript', api.get_state('mini'))
        api.state.update(mini=False, phase='recording', voice_recording=True, voice_review=False)
        self.assertIn('routes', api.get_state('mini'))
        self.assertIn('routes', api.get_state(api._voice_generation - 1))
        self.assertTrue(api.get_state(api._voice_generation)['signal_only'])
        api.state.update(voice_recording=False, voice_busy=True)
        self.assertIn('routes', api.get_state(api._voice_generation))

    def test_mini_pulse_tracks_speech_start_and_completion(self):
        api = self.api
        api.state.update(mini=True, phase='done')
        api.cfg['voice']['tts_enabled'] = True
        with mock.patch('sapi_tts.speak', return_value=True) as speak:
            api._maybe_tts('sample', api._continuous_epoch)
        pulse = api.get_state('mini')
        self.assertTrue(pulse['signal_only'])
        self.assertIs(pulse['voice_tts_speaking'], True)
        speak.call_args.kwargs['on_done']()
        pulse = api.get_state('mini')
        self.assertTrue(pulse['signal_only'])
        self.assertIs(pulse['voice_tts_speaking'], False)

    def test_manual_recording_measures_real_levels_without_enabling_vad(self):
        rec = voice_input.MicRecorder(16000, .5, auto_stop=False)
        stream = mock.MagicMock()
        stream.read.return_value = (b'\x00\x08' * 512, False)
        sd = SimpleNamespace(InputStream=mock.Mock(return_value=stream))
        with mock.patch.dict(sys.modules, {'sounddevice':sd}), \
                mock.patch.object(voice_input, 'input_device_candidates', return_value=[{'index':1,'rate':16000}]):
            rec.start(self.root / 'manual.wav')
            self.assertTrue(rec.auto_evt.wait(5))
            rec.stop()
            self.assertAlmostEqual(rec.level, .25, places=3)

    def test_only_moving_or_legacy_hosts_wait_for_compositor(self):
        api = self.api
        # Physical mode still parks the bar before scrolling at the user's
        # current pointer. Independent mode never uses that position.
        api.cfg['safety']['pointer_mode']='physical'
        self.assertIsNone(api.agent.hooks.before_capture)
        self.assertEqual(api.agent.hooks.capture_mask_rect(), tuple(self.rect))
        def scroll_receipt(actions, *args, **kwargs):
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]['action'], 'scroll')
            return {'results':[{'index':0, 'action':actions[0], 'ok':True}], 'executed':1,
                    'attempted':1, 'unverified':True}

        with mock.patch.object(agent, 'execute_actions', side_effect=scroll_receipt), \
                mock.patch.object(agent.time, 'sleep') as sleep:
            for moved in (None, {'to':[10, 20]}):
                sleep.reset_mock()
                with mock.patch.object(api, '_shift_window_away_from_pointer_targets', return_value=moved):
                    result = api.agent.run('向下滚动三格')
                self.assertTrue(result['ok'])
                self.assertTrue(result['execution']['unverified'])
                self.assertEqual(mock.call(.14) in sleep.call_args_list, bool(moved))
            api.agent.hooks.before_execute = lambda: None
            sleep.reset_mock()
            api.agent.run('向上滚动三格')
            sleep.assert_any_call(.14)
        with mock.patch.object(agent, 'execute_actions', return_value={'results':[], 'attempted':0}):
            result = api.agent.run('向上滚动三格')
        self.assertFalse(result['ok'])
        self.assertEqual(result['error_code'], 'E_INCOMPLETE_RECEIPT')


if __name__ == '__main__':
    unittest.main()
