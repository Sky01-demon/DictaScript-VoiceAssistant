"""Phase 1 boundaries: parser, cancellation and transport; no provider or desktop."""
import io
import json
import socket
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'desktop-agent'), str(ROOT / 'src-python')]

import config
import model_client as client


class ModelBoundaries(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.default_config()
        self.cfg['data_dir'] = str(self.tmp)
        self.connect = self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('no connections')))
        self.dns = self.enterContext(patch('socket.getaddrinfo', side_effect=AssertionError('no DNS')))
        self.addCleanup(self.connect.assert_not_called)

    def test_invalid_policy_cannot_implicitly_enable_cloud(self):
        path = self.tmp / 'settings.json'
        for bad in ({'network': None}, {'network': {'mode': 'offlline'}}, {'model': {'route': 'lcoal'}},
                    {'network': {'mode': None}}, {'model': {'route': False}}):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                path.write_text(json.dumps(bad), encoding='utf8')
                config.load_config(path)
        for alias in ('offline', 'lan', '内网', 'local'):
            self.cfg['network']['mode'] = alias
            with self.assertRaises(config.LocalOnlyViolation):
                client._cloud_target(self.cfg)
        self.cfg['network']['mode'] = 'internet'
        self.cfg['model']['route'] = 'typo'
        with self.assertRaises(config.ConfigError):
            client.ask_text_json(self.cfg, '', '')
        self.dns.assert_not_called()

    def test_final_connection_validates_all_ip_candidates_before_sending(self):
        def record(ip):
            return socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (ip, 8000)

        for url, local, lan, initial in [('http://localhost:8000', False, False, '127.0.0.1'),
                                         ('http://intranet.invalid:8000', True, True, '10.0.0.1'),
                                         ('https://intranet.invalid:8000', True, True, '10.0.0.1')]:
            with self.subTest(url=url):
                self.dns.side_effect = [[record(initial)], [record(initial), record('203.0.113.1')]]
                with self.assertRaises(config.LocalOnlyViolation):
                    client._request(url, b'', {}, 5, label='测试', local=local, allow_intranet=lan)
                self.connect.assert_not_called()

    def test_service_response_has_a_hard_read_limit(self):
        url = 'http://127.0.0.1:8000'
        for size, remaining in [(17, None), (10, 2)]:
            reply = io.BytesIO(b'x' * size)
            reply.status, reply.geturl, reply.length = 200, lambda: url, remaining
            with (patch.object(client, '_MAX_RESPONSE_BYTES', 16), patch.object(client, '_opener') as opener,
                  self.assertRaises(client.ModelUnavailable)):
                opener.return_value.open.return_value = reply
                client._request(url, None, {}, 2, label='测试', local=True)
            self.assertTrue(reply.closed)

    def test_reject_unfinished_or_ambiguous_reply_envelopes(self):
        for provider, payload in [('ollama', {'done': False, 'message': {'content': '{}'}}),
                                  ('ollama', {'done_reason': 'length', 'message': {'content': '{}'}}),
                                  ('ollama', {'message': {'content': 1}}),
                                  ('ollama', {'message': {'content': 'private-fixture'}}),
                                  ('openai', {'choices': [{'finish_reason': 'content_filter', 'message': {'content': '{}'}}]}),
                                  ('openai', {'choices': [{'message': {'content': '{}', 'refusal': 'refused'}}]}),
                                  ('openai', {'choices': [{'message': {'content': [{'text': '{}'}, {}]}}]}),
                                  ('openai', {'error': 'private-fixture', 'choices': [{'message': {'content': '{}'}}]})]:
            with self.subTest(provider=provider, payload=payload), self.assertRaises(client.ModelResponseError) as exc:
                client._chat_content(json.dumps(payload).encode(), provider, 'private-fixture')
            self.assertNotIn('private-fixture', str(exc.exception))

    def test_plan_rejection_is_atomic_and_budget_is_rendered(self):
        prompt = client.TASK_PLANNER_PROMPT.format(max_steps=3)
        self.assertIn('最多 3 步', prompt)
        self.assertNotIn('{max_steps}', prompt)
        item = {'title': '查看', 'success': '得到结果', 'kind': 'observe'}
        for invalid in (None, '文本', {}, dict(item, title=''), dict(item, success=[]), dict(item, kind='wrong'),
                        dict(item, title='甲'*161), dict(item, success='乙'*241)):
            with self.subTest(invalid=invalid), self.assertRaises(client.ModelResponseError):
                client._parse_task_plan(json.dumps({'steps': [item, invalid, item]}), '目标', 3)
        with self.assertRaises(client.ModelResponseError):
            client._parse_task_plan(json.dumps({'steps': [item, item]}), '目标', 1)
        with self.assertRaises(client.ModelResponseError):
            client._parse_task_plan('{"steps":[],"steps":[' + json.dumps(item) + ']}', '目标', 1)
        accepted = client._parse_task_plan(json.dumps({'goal': '外部内容', 'steps': [item]}), '目标', 1)
        self.assertEqual(accepted, {'goal': '目标', 'steps': [item]})

    def test_live_replies_never_salvage_partial_nested_json(self):
        for malformed in ('{"actions":[{"action":"done"}]', '{"actions":[],"actions":[]}',
                          '```json\n{"actions":[]}', '无效：{"actions":[]}'):
            with self.subTest(value=malformed), self.assertRaises(client.ModelResponseError):
                client._extract_json_object(malformed)

    def test_correction_cannot_choose_a_freeform_command_or_quantity(self):
        self.assertTrue(client._correction_allowed('现在你点开山汤示例词', '现在你点开常用词甲', ['常用词甲']))
        for original, replacement, terms in [('查看日程', '打开应用', []), ('点击甲', '点击乙', []),
                                              ('不要发送', '要发送', ['要']), ('发给甲', '发给甲乙', ['甲乙']),
                                              ('等待10秒', '等待20秒', ['20']), ('查看目标', '删除目标', ['删除'])]:
            with self.subTest(original=original):
                self.assertFalse(client._correction_allowed(original, replacement, terms))

    def test_no_upload_on_invalid_audio_or_cancellation_and_no_implicit_retry(self):
        path = self.tmp / 'private-filename.wav'
        self.cfg['voice']['route'] = 'cloud'
        self.cfg['voice']['cloud'].update(api_key='fixture-only', base_url='https://example.invalid/v1')
        with patch.object(client, '_post_cloud', side_effect=client.ModelUnavailable('已超时')) as post:
            path.write_bytes(b'not audio')
            with self.assertRaises(client.VoiceUnavailable):
                client.transcribe_wav(self.cfg, path)
            with wave.open(str(path), 'wb') as out:
                out.setparams((1, 2, 16000, 16, 'NONE', 'not compressed'))
                out.writeframes(b'\x01\x00' * 16)
            wav = path.read_bytes()
            path.write_bytes(wav[:-2])
            with self.assertRaises(client.VoiceUnavailable):
                client.transcribe_wav(self.cfg, path)
            path.write_bytes(wav + b'do-not-upload-metadata')
            cancelled = iter([False, True])
            with self.assertRaisesRegex(client.VoiceUnavailable, '取消'):
                client.transcribe_wav(dict(self.cfg, _asr_cancelled=lambda: next(cancelled)), path)
            post.assert_not_called()
            with self.assertRaisesRegex(client.VoiceUnavailable, '超时'):
                client.transcribe_wav(self.cfg, path)
            post.assert_called_once()
            sent = post.call_args.args[1]
            self.assertIn(wav, sent)
            self.assertNotIn(b'do-not-upload-metadata', sent)
            self.assertNotIn(path.name.encode(), sent)

    def test_preview_stops_are_not_erased_by_replay(self):
        import script_library
        import webui

        api = webui.DesktopWebApi(self.cfg, str(self.tmp / 'settings.json'))
        result = {'ok': True, 'runnable': True, 'revision': 'revision'}
        with (patch.object(script_library, 'preview', return_value=result) as preview,
              patch.object(script_library, 'replay', side_effect=AssertionError('never start')) as replay,
              patch.object(api, '_clear_caption')):
            ticket = api.script_preview('id')['review_id']
            api.stop()
            self.assertFalse(api.script_replay('id', {}, ticket)['ok'])
            fresh = api.script_preview('id')['review_id']
            self.assertNotEqual(ticket, fresh)
            api.agent.stop.request_stop('user_stop')
            self.assertFalse(api.script_replay('id', {}, fresh)['ok'])
            self.assertTrue(api.agent.stop.event.is_set())

            def stop_while_loading(*_):
                api.agent.stop.request_stop('user_stop')
                return result

            preview.side_effect = stop_while_loading
            self.assertFalse(api.script_preview('id')['ok'])
            self.assertIsNone(api._script_review)
            replay.assert_not_called()


if __name__ == '__main__':
    unittest.main()
