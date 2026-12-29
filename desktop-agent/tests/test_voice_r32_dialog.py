"""Continuous session and caption contracts. No live microphone, apps or input."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import webui
import voice_caption


class DialogTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cfg = config.default_config()
        cfg['data_dir'] = tmp.name
        cfg['model']['cloud']['ai_config_path'] = str(self.root / 'none.json')
        api = self.api = webui.DesktopWebApi(cfg, str(self.root / 'test.json'))
        api._continuous_epoch = 5
        api.state.update(continuous=True, mode='continuous')
        api._sync_overlay_anchor = mock.Mock()
        api._win_show = mock.Mock()
        api.hwnd = 42
        api.window = SimpleNamespace(native=object())
        self.rect = [480, 550, 790, 264]
        api._rect = lambda: tuple(self.rect)
        api._resolve_hwnd = lambda: 42
        api._set_geometry = lambda *a, **kw: self.rect.__setitem__(slice(None), a[:4])
        self.enterContext(mock.patch.object(webui, '_work_area_for_hwnd', return_value=(0, 0, 1920, 1020)))
        self.enterContext(mock.patch.object(webui, '_error_log'))
        self.layer = self.enterContext(mock.patch.object(voice_caption, 'VoiceCaption'))
        self.caption = self.layer.return_value

    def test_live_mini_roundtrip_preserves_capture_and_token(self):
        api = self.api
        api._recorder = rec = mock.Mock(level=.42, vad_phase='speaking')
        api._voice_generation = 8
        for phase, recording, recognizing, busy in [('recording',True,False,False),
                ('thinking',False,True,False), ('thinking',False,False,True)]:
            api.state.update(voice_recording=recording,voice_busy=recognizing,busy=busy,phase=phase)
            self.assertTrue(api.set_mini(True)['ok'])
            pulse = api.get_state('mini')
            self.assertTrue(pulse['mini'] and pulse['continuous'])
            self.assertEqual((pulse['phase'],pulse['voice_generation'],pulse['mic_level']), (phase,8,.42))
            self.assertTrue(api.set_mini(False)['ok'])
            self.assertEqual(self.rect,[480,550,790,264])
            self.assertEqual(api._continuous_epoch,5)
            self.assertIs(api._recorder,rec)
        rec.cancel.assert_not_called()
        rec.stop.assert_not_called()

    def test_continuous_relisten_keeps_the_ball_and_emergency_stop_exits(self):
        api = self.api
        api.set_mini(True)
        api.state.update(busy=True,phase='thinking')
        rec = mock.Mock(level=.32, vad_phase='listening')
        with mock.patch.object(api.agent,'run',return_value={'ok':True,'say':'已完成','executed':1}), \
                mock.patch.object(api, '_schedule_continuous_relisten') as schedule:
            api._run_worker('下一页')
        schedule.assert_called_once_with(5)
        api._recorder = rec
        api.state.update(voice_recording=True,phase='recording')
        with mock.patch.object(api,'_schedule_continuous_relisten') as schedule:
            api.stop()
        rec.cancel.assert_called_once()
        schedule.assert_called_once_with(5)
        self.assertTrue(api.state['continuous'] and api.state['mini'])
        api._on_stop_request('hotkey')
        self.assertFalse(api.state['continuous'])
        self.assertEqual(api.state['mode'],'single')
        with mock.patch.object(api,'voice_start') as start:
            api._schedule_continuous_relisten(5)
        start.assert_not_called()

    def test_only_unblocked_continuous_mic_may_shrink(self):
        api = self.api
        for k in ('voice_test_active','voice_test_busy','voice_review'):
            api.state[k] = True
            self.assertFalse(api.set_mini(True)['ok'])
            api.state[k] = False
        api.state['phase']='confirm'
        self.assertFalse(api.set_mini(True)['ok'])
        api.state.update(continuous=False,mode='single',phase='recording',voice_recording=True)
        self.assertFalse(api.set_mini(True)['ok'])

    def test_review_restores_surface_then_returns_only_for_current_session(self):
        api = self.api
        api.set_mini(True)
        self.rect[:2] = [30, 165]
        api.state.update(voice_busy=True,phase='thinking')
        with mock.patch.object(api,'submit') as submit, mock.patch.object(api,'_voice_current',return_value=True):
            api._accept_transcript({'route':'sensevoice'},1.1,True,'打开计算器',{},api._voice_generation)
        submit.assert_not_called()
        self.assertFalse(api.state['mini'])
        self.assertTrue(api.state['voice_review'])
        self.assertFalse(api.set_mini(True)['ok'])
        with mock.patch.object(webui.threading,'Thread') as thread:
            api.discard_voice()
            thread.assert_called_once()
        self.assertTrue(api.state['mini'])
        self.assertEqual(self.rect, [30,165,70,70])
        self.assertTrue(api.state['continuous'])
        self.assertIsNone(api._resume_mini_epoch)
        api._expand_for_attention()
        api._continuous_epoch += 1
        api._return_to_mini(5)
        self.assertFalse(api.state['mini'])

    def test_deferred_mini_is_applied_before_speaking_the_result(self):
        api = self.api
        api.state.update(busy=True, phase='executing')
        api._hook_before_execute()
        self.assertTrue(api.set_mini(True)['state']['mini_pending'])
        api._hook_after_execute()
        with mock.patch.object(api.agent,'run',return_value={'ok':True,'say':'已完成','executed':1}), \
                mock.patch.object(api,'_schedule_continuous_relisten'):
            api._run_worker('下一页')
        self.assertTrue(api.state['mini'] and api.state['continuous'])
        self.caption.show.assert_called_once()
        self.assertEqual(self.caption.show.call_args.args, ('assistant','已完成'))

    def test_confirm_is_not_covered_and_stays_visible_until_decided(self):
        api=self.api
        api.set_mini(True)
        api.state.update(busy=True,phase='thinking')
        api._bubble('user','准备发送')
        def reject(**kwargs):
            self.assertFalse(api.state['mini'])
            self.assertFalse(api.set_mini(True)['ok'])
            self.assertEqual(api.state['phase'],'confirm')
            self.assertFalse(kwargs['activate'])
            api.confirm(False)
        api._win_show.side_effect=reject
        self.assertFalse(api._hook_confirm({'descriptions':['发送消息']}))
        self.caption.show.assert_called_once()
        self.assertGreater(self.caption.hide.call_count,0)
        self.assertFalse(api.state['mini'])
        api.state['busy']=False
        api._return_to_mini(5)
        self.assertTrue(api.state['mini'])

    def test_defer_while_dispatching_and_do_not_reopen_after_user_exit(self):
        api=self.api
        api.state.update(busy=True,phase='executing')
        api._hook_before_execute()
        self.assertTrue(api.set_mini(True)['pending'])
        self.assertTrue(api.resize_height(310)['skipped'])
        self.assertFalse(api.state['mini'])
        api._hook_after_execute()
        api.state['busy']=False
        api.set_continuous(False)
        api._return_to_mini(5)
        self.assertFalse(api.state['mini'])

    def test_full_panel_and_off_setting_never_duplicate_floating_text(self):
        api=self.api
        api._bubble('user','上次听到')
        self.layer.assert_not_called()
        api.set_compact(True)
        api._bubble('assistant','已找到')
        self.caption.show.assert_called_once()
        self.assertTrue(api.set_bubble_position('off')['ok'])
        self.assertEqual(config.load_config(self.root/'test.json')['voice']['bubble_position'],'off')
        api._bubble('assistant','不应悬浮')
        self.caption.show.assert_called_once()
        self.assertFalse(api.set_bubble_position('unknown')['ok'])
        with mock.patch.object(webui,'save_config',side_effect=OSError('read only')):
            self.assertFalse(api.set_bubble_position('above')['ok'])
        self.assertEqual(api.cfg['voice']['bubble_position'],'off')

    def test_caption_disappears_before_capture_and_dispatch(self):
        from PIL import Image
        api=self.api
        api.set_mini(True)
        api.cfg['model']['route'] = 'local'
        api._bubble('user','这条字幕不应该进截图')
        def capture():
            self.caption.hide.assert_called_once()
            return Image.new('RGB',(320,180))
        with mock.patch('PIL.ImageGrab.grab',side_effect=capture):
            api.agent.capture_screen('local-test')
        self.caption.hide.reset_mock()
        api._hook_before_execute()
        self.caption.hide.assert_called_once()
        api._bubble('assistant','执行中不能重新显示')
        self.caption.show.assert_called_once()
        api._hook_after_execute()

    def test_scroll_at_cursor_parks_bar_and_unavailable_space_stops_input(self):
        api=self.api
        api._current_plan={'actions':[{'action':'scroll','direction':'down','amount':1}]}
        original=list(self.rect)
        def move(_h,_z,x,y,*_):
            self.rect[:2]=x,y
            return True
        with mock.patch.object(webui,'_cursor_pos',return_value=(500,600)), \
                mock.patch.object(webui.user32,'SetWindowPos',side_effect=move):
            self.assertTrue(api._hook_before_execute())
            self.assertNotEqual(original,self.rect)
            api._hook_after_execute()
            self.assertEqual(original,self.rect)
            with mock.patch.object(webui,'_work_area_for_hwnd',return_value=(480,550,1270,814)):
                with self.assertRaisesRegex(RuntimeError,'避开'):
                    api._hook_before_execute()
                api._hook_after_execute()


if __name__ == '__main__':
    unittest.main()
