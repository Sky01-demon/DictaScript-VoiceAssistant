"""Race, privacy and consent regressions. No device, model service or desktop input."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / name) for name in (
    'desktop-agent', 'src-python', 'vendor/tauri-plugin-py-runtime/python-sdk')]
import config
import native_bridge
from tauri_runtime import App, Command, TauriError
import webui


def command(number, window='main'):
    return Command(number, 'dispatch', window)


class NativeOrdering(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DICTASCRIPT_HEADLESS_CHECK='1'))
        self.app = App(stdio=False)
        self.session = native_bridge.install(self.app)
        self.addCleanup(self.session.close)
        self.session.dispatch('ready', [], '0', command(1))

    def test_stopped_before_worker_admission_never_starts_late(self):
        s = self.session
        for stop in ('stop', 'emergency_stop'):
            base = 10 if stop == 'stop' else 20
            self.assertTrue(s.dispatch(stop, [], '0', command(base))['ok'])
            for method, args in [('submit', ['等待 100 毫秒']), ('script_preview', ['old']),
                                 ('script_replay', ['old', {}, 'stale'])]:
                with self.assertRaises(TauriError) as exc:
                    s.dispatch(method, args, '0', command(base - 1))
                self.assertEqual(exc.exception.code, 'cancelled')
            self.assertFalse(s.api.state['busy'])
            self.assertTrue(s.dispatch('submit', ['等待 100 毫秒'], '0', command(base + 1))['ok'])
            s.api.worker.join(4)
            self.assertEqual(s.api.state['phase'], 'done')

    def test_emergency_pool_is_not_starved_by_ordinary_handlers(self):
        s = self.session
        ready = threading.Barrier(9, timeout=5)
        resume = threading.Event()

        def block():
            ready.wait()
            return resume.wait(6)

        async def exercise():
            # Use the actual registered coroutine, not Session.dispatch directly.
            rpc = self.app._router.get('dispatch').func
            return await asyncio.wait_for(rpc('emergency_stop', [], '0', command(3)), 2)

        jobs = [s._ordinary.submit(block) for _ in range(8)]
        try:
            ready.wait()
            self.assertTrue(asyncio.run(exercise())['ok'])
            self.assertTrue(s.api.agent.stop.event.is_set())
        finally:
            resume.set()
            for job in jobs:
                job.result(timeout=3)

    def test_wrong_sdk_window_cannot_drive_a_bound_session(self):
        for label in (None, '', 'other'):
            with self.assertRaises(TauriError) as exc:
                self.session.dispatch('submit', ['等待 100 毫秒'], '0', command(2, label))
            self.assertEqual(exc.exception.code, 'forbidden')
        self.assertIsNone(self.session.api.worker)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = config.default_config()
        cfg.update(data_dir=str(self.root / 'data'), double_esc=False, stop_hotkey='disabled')
        self.api = webui.DesktopWebApi(cfg, str(self.root / 'settings.json'))
        for name in ('_rect', '_resolve_hwnd', '_win_show', '_sync_overlay_anchor', '_bubble'):
            self.enterContext(patch.object(self.api, name, return_value=None))
        self.enterContext(patch.object(webui, '_work_area_for_hwnd', return_value=None))
        for target in ('socket.socket.connect', 'PIL.ImageGrab.grab', 'webui.MicRecorder'):
            blocked = self.enterContext(patch(target, side_effect=AssertionError(target)))
            self.addCleanup(blocked.assert_not_called)
        self.addCleanup(self.api._shutdown)

    def test_positive_approval_is_bound_to_the_displayed_plan_once(self):
        api = self.api
        ids = []
        self.assertTrue(api.set_permanent_grant(False, ['payment', 'credential', 'delete'])['ok'])
        self.assertFalse(api.set_permanent_grant('false', ['send'])['ok'])
        self.assertFalse(api.set_permanent_grant(True, ['credential'])['ok'])

        def review(**kwargs):
            current = api.get_state()['plan']['review_id']
            self.assertTrue(current)
            self.assertNotIn(current, ids)
            self.assertFalse(api.confirm(True)['ok'])
            self.assertFalse(api.confirm(True, True, ids[-1] if ids else 'stale')['ok'])
            self.assertFalse(api.confirm_event.is_set())
            ids.append(current)
            self.assertTrue(api.confirm(True, True, current)['ok'])
            self.assertFalse(api.confirm(True, False, current)['ok'])

        api._win_show.side_effect = review
        for _ in range(2):
            api.state.update(busy=True, phase='thinking')
            self.assertTrue(api._hook_confirm({'descriptions': ['提交'], 'gate': {'categories': ['send']}}))
        self.assertEqual(api.get_state()['permanent_grant']['categories'], ['send'])

    def test_sensitive_plan_is_not_echoed_to_renderer_or_speech(self):
        api = self.api
        api.state.update(busy=True)
        private = 'DO-NOT-ECHO-TEST'
        payload = dict(say=private, gate={'categories': ['credential']}, descriptions=[private],
                       actions=[dict(action='type', text=private, element={'name': private})])

        def review(**kwargs):
            state = api.get_state()
            self.assertNotIn(private, json.dumps(state))
            self.assertNotIn(private, str(api._maybe_tts.call_args))
            api._confirm_deadline = 0
            self.assertFalse(api.confirm(True, False, state['plan']['review_id'])['ok'])
            self.assertTrue(api.confirm(False)['ok'])

        api._win_show.side_effect = review
        with patch.object(api, '_maybe_tts'):
            self.assertFalse(api._hook_confirm(payload))
        self.assertEqual(payload['actions'][0]['text'], private)

    def test_bad_network_mode_and_write_failure_cannot_change_policy(self):
        api = self.api
        api.agent._recent_context = 'private local conversation'
        api._script_review = object()
        self.assertTrue(api.set_network_mode('intranet')['ok'])
        self.assertEqual(api.agent._recent_context, '')
        self.assertIsNone(api._script_review)
        api.agent._recent_context = 'stay local'
        for invalid in ('', 'intrnet', True, None):
            self.assertFalse(api.set_network_mode(invalid)['ok'])
        with patch.object(config, 'save_config', side_effect=OSError):
            self.assertFalse(api.set_network_mode('internet')['ok'])
        self.assertEqual(config.network_mode(api.cfg), 'intranet')
        self.assertEqual(api.agent._recent_context, 'stay local')
        self.assertTrue(api.set_route('local')['ok'])
        self.assertEqual(api.agent._recent_context, '')

    def test_changed_asr_service_never_receives_retained_audio(self):
        api = self.api
        wav = self.root / 'retained.wav'
        wav.touch()
        api.cfg['voice']['route'] = 'cloud'
        api.cfg['voice']['cloud']['base_url'] = 'https://first.invalid/v1'
        api._test_retry_target = api._retry_target = api._voice_target()
        api._test_last_wav = str(wav)
        api.state.update(voice_can_retry=True, last_voice_wav=str(wav))
        api._checking_model = True
        change = {'base_url': 'https://second.invalid/v1'}
        self.assertFalse(api.set_voice_cloud_config(change)['ok'])
        api._checking_model = False
        self.assertTrue(api.set_voice_cloud_config(change)['ok'])
        with patch.object(webui.threading, 'Thread') as worker:
            self.assertFalse(api.voice_test_retry()['ok'])
            self.assertFalse(api.retry_last_voice()['ok'])
            worker.assert_not_called()

    def test_ordinary_stop_cancels_mic_test_and_invalidates_review(self):
        api = self.api
        api._script_review = object()
        rec = api._test_recorder = Mock()
        api.state.update(voice_test_active=True)
        generation = api._test_generation
        self.assertTrue(api.stop()['cancelled'])
        self.assertGreater(api._test_generation, generation)
        rec.cancel.assert_called_once()
        self.assertIsNone(api._script_review)

    def test_only_direct_voice_enters_correction_path(self):
        api = self.api
        sources = []
        with patch.object(api, '_run_worker', side_effect=lambda _: sources.append(api.agent._submission.is_voice)):
            self.assertTrue(api.submit('等待 100 毫秒')['ok'])
            api.worker.join(2)
            api.state.update(busy=False, voice_busy=True)
            with api.lock:
                api._accept_transcript({}, .5, False, '等待 100 毫秒', {}, api._voice_generation)
            api.worker.join(2)
            api.state.update(busy=False, voice_review=True)
            self.assertTrue(api.send_review('等待 100 毫秒', api._voice_generation)['ok'])
            api.worker.join(2)
        self.assertEqual(sources, [False, True, False])

    def test_external_wav_and_truncated_recording_require_review(self):
        api = self.api
        wav = self.root / 'short.wav'
        wav.touch()
        api.window = object()
        api._resolve_hwnd.return_value = 1
        with (patch.object(webui.host_window, 'bound', return_value=True),
              patch.object(webui.host_window, 'pick_wav', return_value=str(wav)),
              patch.object(webui.threading, 'Thread') as worker):
            self.assertTrue(api.pick_wav()['ok'])
            self.assertTrue(worker.call_args.kwargs['kwargs']['review_only'])
            self.assertFalse(worker.call_args.kwargs['kwargs']['owned'])
            self.assertNotIn('truncated_seconds', worker.call_args.kwargs['kwargs'])
            api.state.update(voice_busy=False, voice_recording=True)
            api._recorder = Mock()
            api._recorder.stop.return_value = {'path': str(wav), 'duration_sec': 20, 'truncated': True}
            self.assertTrue(api.voice_stop()['ok'])
            self.assertTrue(worker.call_args.kwargs['kwargs']['review_only'])
            self.assertEqual(worker.call_args.kwargs['kwargs']['truncated_seconds'], 20.0)

    def test_barge_in_interrupts_speech_then_opens_microphone(self):
        """Phase 4 barge-in: stop playback first, open the mic only after SAPI ends."""
        api = self.api
        api._tts_speaking = True
        api._tts_done_evt.clear()
        started = threading.Event()
        created = []

        class FakeRecorder:
            def __init__(self, *a, **k):
                created.append(k)
                self.level = 0.0
                self.vad_phase = "listening"
                self.auto_evt = threading.Event()
                self._done_evt = threading.Event()

            def start(self, path):
                started.set()

            def stop(self):
                return {"path": "", "duration_sec": 0.0}

            def cancel(self):
                self._done_evt.set()
                self.auto_evt.set()

        with patch('sapi_tts.stop') as interrupt, patch.object(webui, 'MicRecorder', FakeRecorder):
            first = api.voice_start()
            second = api.voice_test_start()
            self.assertTrue(first['ok'] and first.get('barge_in'), first)
            self.assertTrue(second['ok'] and second.get('barge_in') and second.get('pending'), second)
            self.assertEqual(interrupt.call_count, 1, "已在打断播报时只请求停止一次")
            self.assertTrue(api._tts_speaking)
            self.assertFalse(started.wait(0.25), "播报回调尚未结束前绝不能打开麦克风")
            self.assertEqual(created, [])
            api._tts_finished(0)
            self.assertFalse(api._tts_speaking)
            self.assertTrue(started.wait(2.0), "播报真正停止后必须自动打开麦克风")
            deadline = time.time() + 2.0
            while not api.get_state()['voice_recording'] and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(api.get_state()['voice_recording'])
            self.assertEqual(len(created), 1)
            self.assertTrue(created[0].get('endpoint_adaptive'))
            api.voice_cancel()

    def test_detached_compilation_cannot_be_discarded_or_replaced(self):
        api = self.api
        api.state.update(script_generating=True, status='compiling')
        with patch.object(api.agent, 'record_discard') as discard:
            self.assertFalse(api.script_record_discard()['ok'])
            self.assertFalse(api.script_record_start('new')['ok'])
            self.assertFalse(api.script_record_stop()['ok'])
            discard.assert_not_called()
        self.assertTrue(api.state['script_generating'])
        self.assertEqual(api.state['status'], 'compiling')
