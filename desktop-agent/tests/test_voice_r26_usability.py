"""Voice UX failure cases. No microphone, desktop input, model or user config."""
from __future__ import annotations

import sys
import subprocess
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import canvas_target
import router
import scriptgen
import model_client
import webui


class UsabilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cfg = config.default_config()
        cfg['data_dir'] = tmp.name
        cfg['model']['cloud']['ai_config_path'] = str(self.root / 'no-ai.json')
        api = self.api = webui.DesktopWebApi(cfg, str(self.root / 'test.json'))
        for obj, attr in ((api, '_bubble'), (api, '_win_show'), (api, '_sync_overlay_anchor'),
                          (api, '_dismiss_persistent_bubble'), (webui, '_error_log')):
            self.enterContext(mock.patch.object(obj, attr))
        self.geo = [0, 200, 600, 100]
        api.hwnd = 42
        api._resolve_hwnd = lambda: 42
        api._rect = lambda: tuple(self.geo)
        api._set_geometry = lambda *a, **kw: self.geo.__setitem__(slice(None), a[:4])
        self.enterContext(mock.patch.object(webui, '_work_area_for_hwnd', return_value=(0, 0, 1920, 1020)))

    def wav(self, name='utterance.wav'):
        p = self.root / 'voice' / name
        p.parent.mkdir(exist_ok=True)
        p.write_bytes(b'RIFF')
        return str(p)

    def test_stop_during_asr_discards_late_success_and_failure(self):
        for fail in (False, True):
            with self.subTest(fail=fail):
                api = self.api
                api.state.update(voice_busy=True, phase='thinking')
                def transcribe(*_):
                    api.stop()
                    self.assertFalse(api.state['voice_busy'])
                    api.state.update(status='新一轮', phase='idle')
                    if fail:
                        raise RuntimeError('late error')
                    return {'text': '打开计算器'}
                wav = self.wav()
                with mock.patch.object(model_client, 'transcribe_wav', side_effect=transcribe), \
                        mock.patch.object(api, 'submit') as submit:
                    api._voice_worker(wav, 1.0)
                submit.assert_not_called()
                self.assertEqual(api.state['status'], '新一轮')
                self.assertFalse(api.state['voice_can_retry'])
                self.assertFalse(Path(wav).exists())

    def test_cancel_while_finishing_recorder_does_not_launch_asr(self):
        api = self.api
        wav = self.wav()
        api.state.update(voice_recording=True, phase='recording')
        rec = api._recorder = mock.Mock()
        def finish():
            api.stop()
            return {'path': wav, 'duration_sec': 1.0}
        rec.stop.side_effect = finish
        with mock.patch.object(webui.threading, 'Thread') as worker:
            api.voice_stop()
        worker.assert_not_called()
        self.assertFalse(api.state['voice_busy'])
        self.assertFalse(Path(wav).exists())

    def test_slow_asr_cancel_then_next_turn_cannot_be_overwritten(self):
        api = self.api
        started = threading.Event()
        def transcribe(cfg, wav):
            if 'first' in wav:
                started.set()
                time.sleep(1.2)
                return {'text': '点击清空内容'}
            return {'text': '打开计算器'}
        api.state.update(voice_busy=True, phase='thinking')
        with mock.patch.object(model_client, 'transcribe_wav', side_effect=transcribe), \
                mock.patch.object(api, 'submit', return_value={'ok': True}) as submit, \
                mock.patch.object(api.agent, 'run') as run:
            old = threading.Thread(target=api._voice_worker, args=(self.wav('first.wav'), 1.2))
            old.start()
            self.assertTrue(started.wait(2))
            time.sleep(.3)
            self.assertTrue(api.stop()['cancelled'])
            self.assertFalse(api.get_state()['voice_busy'])
            self.assertEqual(api.get_state()['phase'], 'cancelled')
            self.assertIn('不会执行', api.state['status'])
            api.state.update(voice_busy=True, phase='thinking', status='下一条')
            api._voice_worker(self.wav('next.wav'), 0.6)
            old.join(3)
            self.assertFalse(old.is_alive())
            submit.assert_called_once_with('打开计算器')
            run.assert_not_called()
            self.assertEqual(api.state['voice_transcript'], '打开计算器')
            self.assertEqual(api.state['status'], '下一条')

    def test_global_key_while_transcription_blocked(self):
        api = self.api
        api.state.update(voice_busy=True, phase='thinking')
        hotkey = threading.Event()
        ended = threading.Event()
        api.agent.stop.add_listener(lambda reason: ended.set())
        def slow(*_):
            hotkey.set()
            ended.wait(1.2)
            return {'text': '发送'}
        with mock.patch('actions._hotkey_down', side_effect=lambda _: hotkey.is_set()), \
                mock.patch.object(model_client, 'transcribe_wav', side_effect=slow), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(self.wav(), 1.2)
        self.assertTrue(ended.is_set())
        self.assertEqual(api.state['phase'], 'cancelled')
        self.assertFalse(api.state['voice_busy'])
        submit.assert_not_called()

    def test_cancel_in_postprocess_is_terminal(self):
        api = self.api
        api.state.update(voice_busy=True, phase='thinking')
        def cancel(*_):
            api.voice_cancel()
            return {'text': '发送'}
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text':'发送'}), \
                mock.patch.object(webui.voice_guard, 'apply_asr_postprocess', side_effect=cancel), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(self.wav(), .3)
        self.assertEqual(api.state['phase'], 'cancelled')
        self.assertFalse(api.state['voice_transcript'])
        submit.assert_not_called()

    def test_emergency_stop_or_exit_during_asr_cannot_relisten_or_execute(self):
        for why in ('hotkey', 'esc_double', 'exit'):
            api = self.api
            api.agent.stop.reset()  # voice_start clears the last turn's controller
            api.state.update(continuous=True, mode='continuous', voice_busy=True, phase='thinking')
            def finish(*_):
                if why == 'exit':
                    api.set_continuous(False)
                else:
                    api.agent.stop.request_stop(why)
                return {'text': '打开计算器'}
            with mock.patch.object(model_client, 'transcribe_wav', side_effect=finish), \
                    mock.patch.object(api, '_schedule_continuous_relisten') as arm, \
                    mock.patch.object(api, 'submit') as submit:
                api._voice_worker(self.wav(), 1.0)
            submit.assert_not_called()
            arm.assert_not_called()
            self.assertFalse(api.state['continuous'] or api.state['voice_busy'])

    def test_retry_is_review_only_and_never_autosends(self):
        api = self.api
        wav = self.wav('failed.wav')
        api.state.update(voice_can_retry=True, last_voice_wav=wav)
        jobs = []
        original = threading.Thread
        def capture(**kwargs):
            t = original(**kwargs)
            jobs.append(t)
            return t
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '发送'}), \
                mock.patch.object(api, 'submit') as submit, mock.patch.object(webui.threading, 'Thread', side_effect=capture):
            self.assertTrue(api.retry_last_voice()['ok'])
            for job in jobs:
                job.join(2)
        submit.assert_not_called()
        self.assertEqual(api.get_state()['voice_transcript'], '发送')
        self.assertTrue(api.get_state()['voice_review'])
        self.assertFalse(api.get_state()['voice_can_retry'])
        self.assertFalse(Path(wav).exists())
        token = api.get_state()['voice_generation']
        with mock.patch.object(api, 'submit', return_value={'ok':True}) as submit:
            self.assertFalse(api.send_review('过期', token-1)['ok'])
            self.assertTrue(api.send_review('新指令', token)['ok'])
            self.assertFalse(api.send_review('新指令', token)['ok'])
            submit.assert_called_once_with('新指令')

    def test_opt_in_review_and_pause_duration_persist_without_changing_defaults(self):
        api = self.api
        self.assertFalse(api.get_state()['voice_review_before_send'])
        self.assertEqual(api.get_state()['voice_silence_ms'], 500)
        self.assertFalse(api.set_voice_preferences(True, 100)['ok'])
        with mock.patch.object(webui, 'save_config', side_effect=OSError('disk')):
            self.assertFalse(api.set_voice_preferences(True, 900)['ok'])
            self.assertFalse(api.get_state()['voice_review_before_send'])
        self.assertTrue(api.set_voice_preferences(True, 900)['ok'])
        loaded = config.load_config(self.root / 'test.json')
        self.assertTrue(loaded['voice']['review_before_send'])
        self.assertEqual(loaded['voice']['silence_ms'], 900)
        api.state.update(voice_busy=True, phase='thinking')
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '打开计算器'}), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(self.wav(), 1.0)
        submit.assert_not_called()
        self.assertEqual(api.get_state()['voice_transcript'], '打开计算器')
        self.assertTrue(api.get_state()['voice_review'])

    def test_truncated_recording_review_reports_actual_limit_and_keeps_review_guard(self):
        api = self.api
        api.cfg['voice']['max_record_seconds'] = 37
        wav = self.wav('truncated-review.wav')
        api.state.update(voice_recording=True, phase='recording')
        rec = mock.Mock()
        rec.stop.return_value = {'path': wav, 'duration_sec': 37.0,
                                 'truncated': True, 'max_seconds': 37.0}
        api._recorder = rec
        captured = {}

        def capture(*args, **kwargs):
            captured.update(kwargs)
            return mock.Mock()

        with mock.patch.object(webui.threading, 'Thread', side_effect=capture):
            self.assertTrue(api.voice_stop()['ok'])
        self.assertTrue(captured['kwargs']['review_only'])
        self.assertEqual(captured['kwargs']['truncated_seconds'], 37.0)

        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '这是一段触顶的录音'}), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(wav, 37.0, **captured['kwargs'])
            submit.assert_not_called()

        state = api.get_state()
        self.assertTrue(state['voice_review'])
        self.assertEqual(state['voice_transcript'], '这是一段触顶的录音')
        self.assertEqual(state['voice_review_truncated_seconds'], 37.0)

        # Review stays a barrier to ordinary input and still supports an explicit edit/send.
        blocked = api.submit('绕过审阅直接执行')
        self.assertFalse(blocked['ok'])
        self.assertTrue(api.get_state()['voice_review'])
        with mock.patch.object(api, 'submit', return_value={'ok': True}) as submit:
            self.assertTrue(api.send_review('修改后的指令', api._voice_generation)['ok'])
            submit.assert_called_once_with('修改后的指令')

        final = api.get_state()
        self.assertFalse(final['voice_review'])
        self.assertIsNone(final['voice_review_truncated_seconds'])

    def test_review_notice_is_absent_for_normal_silence_opt_in_and_external_wav(self):
        api = self.api
        api.cfg['voice']['max_record_seconds'] = 37

        # A previous truncated review must not leak its notice into later reviews.
        api.state.update(voice_busy=True, phase='thinking')
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '触顶语音'}), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(self.wav('truncated-then-normal.wav'), 37.0,
                              review_only=True, truncated_seconds=37.0)
        submit.assert_not_called()
        self.assertTrue(api.get_state()['voice_review'])
        self.assertEqual(api.get_state()['voice_review_truncated_seconds'], 37.0)
        self.assertTrue(api.discard_voice()['ok'])
        self.assertIsNone(api.get_state()['voice_review_truncated_seconds'])

        # Normal silence end with opt-in review off still auto-sends and never marks truncation.
        api.state.update(voice_busy=True, phase='thinking')
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '普通静音结束'}), \
                mock.patch.object(api, 'submit', return_value={'ok': True}) as submit:
            api._voice_worker(self.wav('normal-auto.wav'), 1.0)
        submit.assert_called_once_with('普通静音结束')
        self.assertFalse(api.get_state()['voice_review'])
        self.assertIsNone(api.get_state()['voice_review_truncated_seconds'])

        # Normal silence end with opt-in review: review is protected, notice is absent.
        api.cfg['voice']['review_before_send'] = True
        api.state.update(voice_busy=True, phase='thinking')
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '先看文字'}), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(self.wav('normal-review.wav'), 1.0)
        submit.assert_not_called()
        state = api.get_state()
        self.assertTrue(state['voice_review'])
        self.assertIsNone(state['voice_review_truncated_seconds'])
        api.discard_voice()

        # Imported WAV review is also not a max-duration recording.
        api.state.update(voice_busy=True, phase='thinking')
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '外部文件'}), \
                mock.patch.object(api, 'submit') as submit:
            api._voice_worker(self.wav('external.wav'), 0.0, review_only=True)
        submit.assert_not_called()
        state = api.get_state()
        self.assertTrue(state['voice_review'])
        self.assertIsNone(state['voice_review_truncated_seconds'])
        api.discard_voice()

    def test_failed_cloud_settings_validation_is_atomic(self):
        api = self.api
        old = dict(api.cfg['voice']['cloud'])
        for value in (2, 'bad', float('nan')):
            result = api.set_voice_cloud_config({'base_url': 'https://example.invalid', 'timeout_sec': value})
            self.assertFalse(result['ok'])
            self.assertEqual(api.cfg['voice']['cloud'], old)

    def test_local_command_in_continuous_mode_rearms_once(self):
        api = self.api
        api.state.update(continuous=True, mode='continuous', voice_busy=True)
        with mock.patch.object(model_client, 'transcribe_wav', return_value={'text': '关闭边缘吸附'}), \
                mock.patch.object(api, '_schedule_continuous_relisten') as arm, \
                mock.patch.object(api.agent, 'run') as run:
            api._voice_worker(self.wav(), 1.0)
        run.assert_not_called()
        arm.assert_called_once_with(api._continuous_epoch)
        self.assertFalse(api.state['busy'] or api.state['voice_busy'])

    def test_local_ui_commands_relisten_only_when_requested(self):
        api = self.api
        with mock.patch.object(api, '_schedule_continuous_relisten') as arm:
            for continuous in (True, False):
                api.state.update(continuous=continuous, mode='continuous' if continuous else 'single')
                for phrase in ('缩成小窗', '展开小窗', '开启边缘吸附', '关闭边缘吸附'):
                    arm.reset_mock()
                    self.assertTrue(api.submit(phrase)['ok'])
                    self.assertEqual(arm.call_count, int(continuous))
                    self.assertEqual(api.state['continuous'], continuous)
                    self.assertNotEqual(api.state['phase'], 'done')

    def test_voice_review_cannot_be_bypassed_by_window_commands(self):
        api = self.api
        api.state.update(voice_review=True, phase='review', voice_transcript='发送')
        for cmd in ('缩成小窗', '展开小窗', '关闭边缘吸附'):
            self.assertFalse(api.submit(cmd)['ok'])
            self.assertEqual(api.state['phase'], 'review')
            self.assertTrue(api.state['voice_review'])
        api.discard_voice()
        self.assertFalse(api.state['voice_review'])

    def test_confirm_restores_old_rect_inside_monitor_without_activation(self):
        api = self.api
        self.geo[:] = [1650, 900, 600, 300]
        api.set_mini(True)
        api.state.update(busy=True)
        def reject(*args, **kwargs):
            self.assertFalse(kwargs['activate'])
            api.confirm(False)
        api._win_show.side_effect = reject
        self.assertFalse(api._hook_confirm({'descriptions':['示例']}))
        self.assertFalse(api.state['mini'] or api.state['compact'])
        self.assertLessEqual(self.geo[0]+self.geo[2], 1920)
        self.assertLessEqual(self.geo[1]+self.geo[3], 1020)

    def test_late_test_recording_does_not_replace_real_command(self):
        api = self.api
        api.state.update(voice_test_busy=True, phase='thinking')
        def cancel(*_):
            api.voice_test_cancel()
            api.state.update(status='新一条指令', phase='executing', busy=True)
            return {'text':'过期的测试'}
        with mock.patch.object(model_client, 'transcribe_wav', side_effect=cancel):
            api._voice_test_worker(self.wav('mic-test.wav'), .8)
        self.assertIsNone(api.state['voice_test_result'])
        self.assertEqual(api.state['status'], '新一条指令')

    def test_local_commands_and_mini_cannot_hide_blocking_states(self):
        api = self.api
        for state in (dict(phase='confirm', busy=True), dict(phase='recording', voice_recording=True),
                      dict(phase='thinking', voice_busy=True), dict(phase='recording', voice_test_active=True)):
            api.state.update(busy=False, voice_busy=False, voice_recording=False, voice_test_active=False)
            api.state.update(state)
            for phrase in ('缩成小窗', '展开小窗', '关闭边缘吸附'):
                self.assertFalse(api.submit(phrase)['ok'])
                self.assertEqual(api.state['phase'], state['phase'])
            self.assertFalse(api.set_mini(True)['ok'])
            self.assertFalse(api.state['mini'])
            if state['phase'] == 'confirm':
                self.assertFalse(api.set_compact(True)['ok'])
                self.assertTrue(api.confirm(False)['ok'])
                self.assertTrue(api.confirm_event.is_set())

    def test_resize_respects_work_area_and_pinned_edges(self):
        api = self.api
        for origin, anchor, want in (([400, 960, 640, 60], 'top', 720), ([400, 0, 640, 500], 'bottom', 0)):
            self.geo[:] = origin
            api.resize_height(300, 1, anchor)
            self.assertEqual(self.geo, [400, want, 640, 300])
        with mock.patch.object(webui, '_work_area_for_hwnd', return_value=(-1440, -300, 0, 500)):
            self.geo[:] = [-900, 450, 600, 50]
            api.resize_height(300, 1.25, 'top')
            self.assertEqual(self.geo, [-900, 125, 600, 375])

    def test_hidden_handle_drag_owns_geometry(self):
        api = self.api
        api.cfg['ui']['edge_auto_hide'] = True
        api._edge_hide_last_activity = time.time() - 3
        with mock.patch.object(webui, '_cursor_pos', return_value=(800, 800)) as pos, \
                mock.patch.object(webui.user32, 'IsWindowVisible', return_value=True), \
                mock.patch.object(webui, '_left_button_down', return_value=True):
            api._edge_auto_hide_tick()
            self.assertTrue(api.state['edge_hidden'])
            pos.return_value = (8, 220)
            api.drag_start(1)
            pos.return_value = (320, 300)
            api.drag_move(False, 1)
            location = list(self.geo)
            api._edge_auto_hide_tick()
            self.assertEqual(self.geo, location)
            api.drag_end(1)
            self.assertFalse(api.state['edge_hidden'])
            self.assertIsNone(api._edge_hide_saved)

    def test_window_moves_out_of_full_drag_path(self):
        self.geo[:] = [700, 420, 500, 180]
        self.api._current_plan = {'actions': [{'action': 'drag', 'x': 50, 'y': 500,
                                               'points': [[950, 500], [950, 620]]}]}
        with mock.patch('actions.screen_size', return_value=(1920, 1080)), \
                mock.patch.object(webui, '_screen_size', return_value=(1920, 1080)), \
                mock.patch.object(webui.user32, 'SetWindowPos', return_value=True):
            shift = self.api._shift_window_away_from_pointer_targets()
        self.assertIsNotNone(shift)
        self.assertFalse(shift['to'][1] <= 540 < shift['to'][1] + 180)

    def test_generated_replay_refuses_contradictory_mouse_receipt(self):
        out = self.root / 'replay'
        step = dict(action='drag', px=1, py=1, to_px=20, to_py=20)
        scriptgen.compile_recording({'id':'offline-r26', 'steps':[step, step]}, str(out))
        # Use an isolated backend, not the installed desktop input API.
        backend = self.root / 'mock' / 'rpa_backend'
        backend.mkdir(parents=True)
        for module in ('__init__', 'uia', 'procops'):
            (backend / (module+'.py')).write_text('', encoding='utf-8')
        (backend / 'desktop_ops.py').write_text(
            'def drag(*a, **kw):\n    return dict(success=True, released=False, down_sent=True)\n', encoding='utf-8')
        result = subprocess.run([sys.executable, '-B', str(out/'replay.py'), '--backend-dir', str(backend.parent)],
                                capture_output=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)['failed_step'], 1)
        self.assertIn('释放', result.stdout)

    def test_canvas_translation_stays_inside_target_and_preserves_every_delta(self):
        size = (1920, 1080)
        bar = (883, 446, 1833, 794)
        act = router.route_fast('在画布上画个圆', self.api.cfg)['actions'][0]
        original = [canvas_target.norm_to_px(x, y, size) for x, y in [(act['x'], act['y']), *act['points']]]
        with mock.patch.object(canvas_target, '_canvas', return_value=(45, (310, 200, 1610, 870))), \
                mock.patch.object(canvas_target, 'bar_rect', return_value=bar), \
                mock.patch.object(canvas_target, 'root_at', return_value=45) as hit, \
                mock.patch('actions.screen_size', return_value=size):
            canvas_target.plan(act, size)
            moved = [canvas_target.norm_to_px(x, y, size) for x, y in [(act['x'], act['y']), *act['points']]]
            self.assertEqual(len({(x-u,y-v) for (x,y),(u,v) in zip(original,moved)}), 1)
            self.assertFalse(canvas_target._overlaps(canvas_target._bounds(moved),bar))
            self.assertTrue(all(310<=x<1610 and 200<=y<870 for x,y in moved))
            self.assertEqual(moved[0], moved[-1])
            canvas_target.check_before_press(act,*moved[0],moved[1:])
            hit.return_value = 88
            with self.assertRaises(canvas_target.Obstructed):
                canvas_target.check_before_press(act,*moved[0],moved[1:])

    def test_canvas_without_a_safe_region_refuses_to_press(self):
        with mock.patch.object(canvas_target, 'root_at', return_value=123):
            with self.assertRaises(canvas_target.Obstructed):
                canvas_target._place([(5, 8),(40,50)], (0,0,100,100), (0,0,100,100), 123)

    def test_mini_region_transfer_and_clear_ownership(self):
        with mock.patch.object(webui.gdi32, 'CreateEllipticRgn', return_value=777) as create, \
                mock.patch.object(webui.user32, 'SetWindowRgn', return_value=1) as install, \
                mock.patch.object(webui.gdi32, 'DeleteObject') as delete, \
                mock.patch.object(webui, 'dwmapi', None):
            self.assertTrue(webui._window_region(42,(70,70)))
            create.assert_called_once_with(0,0,70,70)
            install.assert_called_once_with(42,777,True)
            self.assertTrue(webui._window_region(42,None))
            install.assert_called_with(42,None,True)
            delete.assert_not_called()
            install.return_value = 0
            self.assertFalse(webui._window_region(42,(70,70)))
            delete.assert_called_once_with(777)

    def test_mini_native_region_survives_move_and_clears_before_restore(self):
        api = self.api
        del api._set_geometry
        events = []
        def geometry(hwnd, after, x, y, w, h, flags):
            self.geo[:] = x, y, w, h
            events.append(('geo',w,h))
            return True
        def clip(hwnd,size):
            events.append(('clip',size))
            return True
        with mock.patch.object(webui.user32,'SetWindowPos',side_effect=geometry), \
                mock.patch.object(webui,'_window_region',side_effect=clip):
            self.assertTrue(api.set_mini(True)['ok'])
            api._set_geometry(200,300,70,70)
            self.assertTrue(api.set_mini(False)['ok'])
        self.assertEqual(events, [('geo',70,70),('clip',(70,70)),('geo',70,70),('clip',None),('geo',600,100)])
