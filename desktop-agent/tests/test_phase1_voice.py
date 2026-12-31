"""Offline voice safety checks. No device, account, remote model or desktop input."""
import queue
import sys
import tempfile
import threading
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import audio_resample
import endpoint_vad
import sapi_asr
import sapi_tts
import sensevoice_asr
import voice_guard
import voice_input


class CaptureTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.wav = Path(tmp) / 'sample.wav'

    def stream(self, read):
        stream = SimpleNamespace(read=read)

        class Input:
            def __init__(self, **kwargs):
                stream.options = kwargs

            def __enter__(self):
                return stream

            def __exit__(self, *_):
                pass

            def read(self, n):
                return stream.read(n)

        self.enterContext(patch.dict(sys.modules, sounddevice=SimpleNamespace(InputStream=Input)))
        return stream

    def test_default_pair_and_matching_host_apis_only(self):
        # sounddevice exposes a pair object, not list/tuple.
        class Pair:
            def __getitem__(self, index):
                return (2, 0)[index]

        sd = SimpleNamespace(
            default=SimpleNamespace(device=Pair()),
            query_hostapis=lambda: [{'name': 'MME'}, {'name': 'Windows WASAPI'}],
            query_devices=lambda: [dict(name=name, hostapi=api, max_input_channels=1, default_samplerate=48000)
                                   for name, api in [('camera', 0), ('loopback', 1), ('mic', 0), ('mic', 1)]],
        )
        self.assertEqual([d['index'] for d in voice_input.input_device_candidates(sd)], [3, 2])
        self.assertEqual([d['index'] for d in voice_input.input_device_candidates(sd, 0)], [0])
        sd.default.device = (-1, 0)
        with self.assertRaises(voice_input.VoiceRecordError):
            voice_input.input_device_candidates(sd)

    def test_silence_never_exceeds_capture_budget_with_real_silero(self):
        # 0.5 s cap << normal 10 s start timeout. Decode actual zero frames
        # through the packaged model, not a replacement voice recognizer.
        vad_path = sensevoice_asr.resolve_vad_model_path()
        counts = []

        def read(n):
            counts.append(n)
            if sum(counts) > 8000:
                raise AssertionError('recording exceeded its 0.5 second limit')
            return bytes(2 * n), False

        self.stream(read)
        rec = voice_input.MicRecorder(max_seconds=.5, vad_model_path=str(vad_path))
        rec.start(self.wav)
        self.assertTrue(rec.auto_evt.wait(5))
        with self.assertRaisesRegex(voice_input.VoiceRecordError, '没有听到'):
            rec.stop()
        self.assertFalse(rec._vad_error, 'must actually load Silero, not the fallback')
        self.assertEqual(sum(counts), 8000)
        self.assertFalse(self.wav.exists())

    def test_manual_cap_marks_truncation_and_preserves_exact_budget(self):
        self.stream(lambda n: (b'\x00\x04' * n, False))
        rec = voice_input.MicRecorder(max_seconds=.5, auto_stop=False)
        rec.start(self.wav)
        self.assertTrue(rec.auto_evt.wait(3))
        info = rec.stop()
        self.assertTrue(info['truncated'])
        self.assertEqual(info['duration_sec'], .5)
        samples, _ = audio_resample.read_wav_to_float16k(str(self.wav))
        self.assertEqual(len(samples), 8000)

    def test_muted_manual_capture_and_silent_local_files_never_submit_words(self):
        self.stream(lambda n: (bytes(2 * n), False))
        rec = voice_input.MicRecorder(max_seconds=.5, auto_stop=False)
        rec.start(self.wav)
        self.assertTrue(rec.auto_evt.wait(3))
        with self.assertRaisesRegex(voice_input.VoiceRecordError, '没有听到'):
            rec.stop()
        self.assertFalse(self.wav.exists())
        with wave.open(str(self.wav), 'wb') as w:
            w.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            w.writeframes(bytes(32000))
        with patch.object(sensevoice_asr, '_get_recognizer', side_effect=AssertionError('unexpected decode')):
            with self.assertRaisesRegex(sensevoice_asr.SenseVoiceAsrError, '没有听到'):
                sensevoice_asr.transcribe_wav_sensevoice(str(self.wav))
            with self.assertRaisesRegex(sapi_asr.SapiAsrError, '没有听到'):
                sapi_asr.transcribe_wav_sapi(str(self.wav))

    def test_webrtc_fallback_uses_supported_30_ms_frames(self):
        stream = self.stream(lambda n: (bytes(n * 2), False))
        with patch.object(endpoint_vad, 'create_silero_vad', side_effect=OSError('not installed')):
            rec = voice_input.MicRecorder(max_seconds=1, no_speech_timeout_s=.3, vad_model_path='missing')
            rec.start(self.wav)
            self.assertTrue(rec.auto_evt.wait(3))
            with self.assertRaisesRegex(voice_input.VoiceRecordError, '没有听到'):
                rec.stop()
        self.assertEqual(stream.options['blocksize'], 480)
        self.assertFalse(self.wav.exists())

    def test_fallback_reports_speech_pause_and_resumption(self):
        phases = []
        voiced = iter([True] * 9 + [False] * 2 + [True] + [False] * 12)

        def read(n):
            if not phases or phases[-1] != rec.vad_phase:
                phases.append(rec.vad_phase)
            return (b'\x00\x10' if next(voiced) else b'\x00\x00') * n, False

        self.stream(read)
        rec = voice_input.MicRecorder(silence_ms=500, endpoint_adaptive=True, vad_model_path='missing')
        with patch.object(endpoint_vad, 'acquire_silero_vad', side_effect=OSError('not installed')), \
                patch.dict(sys.modules, webrtcvad=None):
            rec.start(self.wav)
            self.assertTrue(rec.auto_evt.wait(3))
            info = rec.stop()
        self.assertTrue(info['vad_fallback'])
        self.assertTrue(info['auto_stop'])
        self.assertFalse(info['truncated'])
        self.assertEqual(phases, ['listening', 'speaking', 'silence_wait', 'speaking', 'silence_wait'])
        self.assertEqual(rec.vad_phase, 'idle')

    def test_discontinuous_samples_and_partial_writes_are_discarded(self):
        for data, overflow in ((bytes(1024), True), (b'', False)):
            with self.subTest(overflow=overflow):
                self.stream(lambda n: (data, overflow))
                rec = voice_input.MicRecorder(auto_stop=False)
                rec.start(self.wav)
                self.assertTrue(rec._done_evt.wait(3))
                with self.assertRaisesRegex(voice_input.VoiceRecordError, '录音不完整'):
                    rec.stop()
                self.assertFalse(self.wav.exists())
        self.stream(lambda n: (b'\x00\x04' * n, False))
        rec = voice_input.MicRecorder(max_seconds=.5, auto_stop=False)
        with patch.object(wave.Wave_write, 'writeframes', side_effect=OSError('disk full')):
            rec.start(self.wav)
            self.assertTrue(rec._done_evt.wait(3))
            with self.assertRaisesRegex(voice_input.VoiceRecordError, 'disk full'):
                rec.stop()
        self.assertFalse(self.wav.exists())

    def test_collision_does_not_delete_an_existing_file(self):
        self.wav.write_bytes(b'already here')
        rec = voice_input.MicRecorder()
        with self.assertRaises(voice_input.VoiceRecordError):
            rec.start(self.wav)
        rec.cancel()
        self.assertEqual(self.wav.read_bytes(), b'already here')

    def test_cancel_does_not_wait_on_a_stalled_driver_or_write_late(self):
        entered, release = threading.Event(), threading.Event()

        def read(n):
            entered.set()
            release.wait(4)
            return bytes(2 * n), False

        self.stream(read)
        rec = voice_input.MicRecorder(auto_stop=False)
        rec.start(self.wav)
        self.assertTrue(entered.wait(2))
        t = threading.Thread(target=rec.cancel)
        try:
            t.start()
            t.join(1)
            self.assertFalse(t.is_alive())
            self.assertFalse(rec.recording)
            with self.assertRaises(voice_input.VoiceRecordError):
                rec.start(self.wav)
        finally:
            release.set()
            t.join(2)
        self.assertTrue(rec._done_evt.wait(2))
        self.assertFalse(self.wav.exists())

    def test_reject_bad_rates_duration_and_truncation_before_fft_or_com(self):
        for rate, n, trim in [(1, 100, 0), (8000, 8000 * 61, 0), (44100, 256, 2)]:
            with self.subTest(rate=rate):
                with wave.open(str(self.wav), 'wb') as out:
                    out.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
                    out.writeframes(bytes(n * 2))
                if trim:
                    self.wav.write_bytes(self.wav.read_bytes()[:-trim])
                with patch.object(audio_resample, '_fft_resample', side_effect=AssertionError('unexpected FFT')), \
                        patch.object(sapi_asr.threading, 'Thread', side_effect=AssertionError('unexpected COM')):
                    with self.assertRaises(ValueError):
                        audio_resample.read_wav_to_float16k(str(self.wav))
                    with self.assertRaises(sapi_asr.SapiAsrError):
                        sapi_asr.transcribe_wav_sapi(str(self.wav))


class SpeechTests(unittest.TestCase):
    def test_stop_purges_active_and_queued_speech_once_but_not_new_speech(self):
        # Drive the real queue with a COM-protocol fixture; no speaker I/O.
        self.enterContext(patch.object(sapi_tts, '_ensure'))
        self.enterContext(patch.object(sapi_tts, '_QUEUE', queue.Queue()))
        self.enterContext(patch.object(sapi_tts, '_CANCEL', threading.Event()))
        self.enterContext(patch.object(sapi_tts, '_STATE', dict(sapi_tts._STATE)))
        voice, done = Mock(), Mock()
        payload = '<audio src="example.wav"/>'
        self.assertTrue(sapi_tts.speak(payload, lambda: done('active')))
        self.assertTrue(sapi_tts.speak('next', lambda: done('queued')))

        def interrupt(timeout):
            self.assertEqual(timeout, 40)
            sapi_tts.stop()
            return False

        voice.WaitUntilDone.side_effect = interrupt
        sapi_tts._run_next(voice)
        sapi_tts._run_next(voice)
        self.assertEqual(voice.Speak.call_args_list, [call(payload, 17), call('', 18)])
        voice.WaitUntilDone.side_effect = None
        voice.WaitUntilDone.return_value = True
        self.assertTrue(sapi_tts.speak('fresh', lambda: done('new')))
        sapi_tts._run_next(voice)
        voice.Speak.assert_called_with('fresh', 17)
        self.assertEqual(done.call_args_list, [call('active'), call('queued'), call('new')])
        self.assertEqual(sapi_tts.pending(), 0)

    def test_quoted_data_and_negations_do_not_authorize_send(self):
        fill = dict(action='settext', target_label='发送消息', text='你好')
        triggers = [dict(action='key', keys='return'), dict(action='hotkey', keys='enter'),
                    dict(action='hotkey', keys='shift+enter'), dict(action='press', target_label='发\u200b送'),
                    dict(action='press', target_label='Submit'), dict(action='click', target_label_risks=['send'])]
        for instruction in ('输入“发送”', '键入「提交」', '不要自动发送', '别按一下回车', '不发送', '取消发送',
                            '请问如何发送', '只输入：发送', '点击「发送」是什么意思？'):
            with self.subTest(instruction=instruction):
                kept, note = voice_guard.truncate_unintended_send(instruction, [fill, *triggers])
                self.assertEqual(kept, [fill])
                self.assertIn('未自动发送', note)
        for instruction in ('输入“你好”然后发送', '问一下她来吗', '按 Enter', 'Ctrl + Enter', '发送'):
            self.assertTrue(voice_guard.has_explicit_send_intent(instruction), instruction)

    def test_corrections_are_literal_longest_first_and_non_recursive(self):
        cfg = {'asr_corrections': {'甲': '乙乙', '乙': '丙丙', '甲乙': '单独', '丙': '提交', '+': r'\1'}}
        info = voice_guard.apply_asr_postprocess('甲乙 甲 乙 +', cfg)
        self.assertEqual(info['text'], '单独 乙乙 丙丙 \\1')
        self.assertEqual(info['correction_hits'], 4)
