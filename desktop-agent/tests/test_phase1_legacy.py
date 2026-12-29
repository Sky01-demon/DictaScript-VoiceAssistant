"""Isolation and cancellation contracts for the optional Tk entry point; no real GUI."""
import copy
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
for directory in (ROOT / 'desktop-agent', ROOT / 'src-python'):
    if str(directory) not in sys.path:
        sys.path.insert(0, str(directory))

import config
import model_client
import ui


class LegacyEntryTests(unittest.TestCase):
    def setUp(self):
        self.cfg = config.default_config()
        self.cfg['data_dir'] = self.enterContext(tempfile.TemporaryDirectory())
        self.cfg.update(double_esc=False, stop_hotkey='disabled')
        for name in ('socket.socket.connect', 'PIL.ImageGrab.grab', 'tkinter.Tk'):
            guard = self.enterContext(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)

    def bar(self):
        def without_tk(obj):
            for name in ('entry', 'status_var', 'status_label', 'result_var', 'confirm_frame',
                         'confirm_plan', 'confirm_title', '_layout'):
                setattr(obj, name, Mock())
            obj.entry.get.return_value = ''

        with patch.object(ui.DesktopAgentUI, '_build', without_tk):
            return ui.DesktopAgentUI(Mock(), self.cfg)

    def test_no_implicit_cloud_or_substitute_endpoint(self):
        self.cfg['model']['cloud'].update(base_url='https://example.invalid/v1', api_key='chat-fixture')
        self.cfg['voice'].update(route='cloud', cloud={'api_key': 'asr-fixture'})
        self.cfg['safety'].update(permanent_grant_enabled=True, permanent_grant_categories=['send'],
                                  pointer_mode='physical_direct')
        original = copy.deepcopy(self.cfg)
        bar = self.bar()
        self.assertEqual(self.cfg, original)
        self.assertIs(bar.agent.cfg, bar.cfg)
        self.assertNotIn('fixture', repr(bar.cfg))
        self.assertEqual(bar.cfg['model']['route'], 'local')
        self.assertFalse(bar.cfg['model']['base_url'])
        self.assertTrue(bar.cfg['confirm_vision'])
        self.assertFalse(bar.cfg['voice']['llm_correction'])
        self.assertFalse(bar.cfg['voice']['enabled'])
        self.assertFalse(bar.cfg['safety']['permanent_grant_enabled'])
        self.assertEqual(bar.cfg['safety']['pointer_mode'], 'physical')
        with self.assertRaises((config.LocalOnlyViolation, model_client.ModelUnavailable)):
            bar.agent.capture_screen('no-endpoint')
        with patch.object(ui.filedialog, 'askopenfilename') as choose:
            bar._voice_clicked()
            choose.assert_not_called()

    def test_network_mode_does_not_expand_tk_to_lan(self):
        self.cfg['network']['mode'] = 'intranet'
        for url, allowed in [('http://127.0.0.1:8010/v1', True), ('https://10.1.2.3', False)]:
            self.cfg['model'].update(route='local', base_url=url)
            self.cfg['voice'].update(route='local', base_url=url)
            trial = ui._local_profile(self.cfg)
            self.assertEqual(trial['model']['base_url'], url if allowed else '')
            self.assertEqual(trial['voice']['enabled'], allowed)

    def test_stopped_or_closed_transcription_cannot_replace_next_draft(self):
        for stop in ('_stop', '_on_close', '_poll_hotkey'):
            bar = self.bar()
            bar.voice_busy = True
            generation = bar._voice_generation
            with patch.object(ui, '_hotkey_down', return_value=True):
                getattr(bar, stop)()
            self.assertFalse(bar.voice_busy)
            bar.voice_busy = True
            bar.status_var.reset_mock()
            bar._voice_ok(generation, {'text': '过期'})
            bar._voice_err(generation)
            self.assertTrue(bar.voice_busy)
            bar.entry.insert.assert_not_called()
            bar.status_var.set.assert_not_called()

    def test_transcript_requires_deliberate_submission(self):
        bar = self.bar()
        bar.voice_busy = True
        with patch.object(bar, '_send') as send:
            bar._voice_ok(bar._voice_generation, {'text': '等待 200 毫秒'})
            bar._on_return()
            send.assert_not_called()
            bar.entry.insert.assert_called_once_with(0, '等待 200 毫秒')
            self.assertIn('尚未执行', bar.status_var.set.call_args.args[0])
            bar._on_escape()
            self.assertFalse(bar._voice_review)

    def test_transcript_does_not_overwrite_user_draft(self):
        bar = self.bar()
        bar.voice_busy = True
        bar.entry.get.return_value = '保留我的文字'
        bar._voice_ok(bar._voice_generation, {'text': '等待 200 毫秒'})
        self.assertFalse(bar.voice_busy)
        bar.entry.delete.assert_not_called()
        bar.entry.insert.assert_not_called()

    def test_legacy_gui_does_not_start_if_instance_exists_or_lock_failed(self):
        for reply, code in (((False, 'already running'), 0), ((True, 'unavailable'), 1)):
            with patch('single_instance.acquire_gui_instance', return_value=reply), patch.object(ui.sys, 'stderr'):
                self.assertEqual(ui.run_ui(self.cfg), code)

    def test_stop_before_command_worker_cannot_be_reset(self):
        bar = self.bar()
        with patch.object(ui.threading, 'Thread') as thread:
            bar._start_run('等待 100 毫秒')
        bar._stop()
        with patch.object(bar.agent, 'run', side_effect=AssertionError('late execution')) as run:
            thread.call_args.kwargs['target'](*thread.call_args.kwargs['args'])
            run.assert_not_called()
        bar.bridge.pump()
        self.assertFalse(bar.busy)
        self.assertTrue(bar.agent.stop.event.is_set())

    def test_complete_review_and_no_auto_approval_from_enter(self):
        bar = self.bar()
        bar.busy = True
        action = {'action': 'type', 'text': '文字' * 80 + '\n结尾'}
        self.assertFalse(bar._show_confirm({'actions': [action]}))
        self.assertFalse(bar._show_confirm({'actions': [{'action': 'product_batch'}], 'descriptions': ['采集']}))
        payload = {'actions': [action], 'descriptions': ['输入文字']}
        self.assertTrue(bar._show_confirm(payload))
        self.assertIn(repr(action['text']), bar.confirm_plan.insert.call_args.args[1])
        bar._on_return()
        self.assertFalse(bar.confirm_event.is_set())
        bar._on_escape()
        self.assertTrue(bar.confirm_event.is_set())
        self.assertFalse(bar.confirm_decision)
        bar._stop()
        self.assertFalse(bar._show_confirm(payload))

    def test_compiled_overlay_preserves_module_search_path(self):
        import rpa_backend.screen_overlay
        clean = [p for p in sys.path if p != str(ROOT / 'src-python')]
        with patch.object(sys, 'path', list(clean)), patch.object(sys, 'frozen', False, create=True):
            wrapper = runpy.run_path(str(ROOT / 'desktop-agent/screen_overlay.py'), init_globals={'__compiled__': True})
            self.assertIs(wrapper['draw'], rpa_backend.screen_overlay.draw)
            self.assertEqual(sys.path, clean)


if __name__ == '__main__':
    unittest.main()
