"""r38: deterministic reader routing + real PIL pixels on a simulated caption surface."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import mini_edge
import voice_caption as caption
import voice_reader as reader
import webui


LARGER = ('放大这个文字太小了', '请你放大放大文字', '继续放大放大文字', '帮我放大放大文字', '再给我放大点字', '放大，放大文字。',
          '把小窗的字放大一点', '字幕大点', '放大一下字体', '字太小了', '字体太小了，放大一点',
          '嗯，帮我把小窗口里的文字调大一点吧', '把上一条回答的字再放大一点', '请把你的字调大一些',
          '把这个字放大', '小窗的字幕再大一点', '放大这个文字，太小了！')
GUARDED = ('不要把字放大', '别再缩小字幕', '不要放大这个文字太小了', '为什么字体变大了',
           '可以把字体放大吗？', '字体调大一点？', '放大这个文字太小了？', '字太小了吗', '字号怎么调',
           '放大', '放大一点', '放大放大', '帮我把这个放大', '缩小一下', '放大点我看不清字',
           '放大文字再缩小', '放大字然后打开微信', '请把这里的字变大一些再点确定', 'xx放大放大文字')
EXTERNAL = ('把微信的字放大', '放大微信窗口里的文字', '系统字体调大', '把浏览器字体改成20号',
            '网页字号放大一点', '调整系统缩放比例', '放大这个网页', '把微信聊天的文字调大')
UNRELATED = ('打开微信', '放大微信', '放大微信窗口', '把微信窗口放大一点', '缩小微信',
             '放大浏览器窗口', '请把窗口放大一点', '把画布放大一点', '放大图片', '音量调大点',
             '打开文件传输助手', '输入放大这个文字太小了', '帮我输入“放大放大文字”',
             '给他发送：字太小了', '发给小李：帮我放大放大文字', '复制这段“字太小了”',
             '在群里发一句字幕大点', '跟他说放大文字', '打开字号设置', '识别当前屏幕的文字')


class ReaderRoutingTests(unittest.TestCase):
    def test_affirmative_text_commands_only(self):
        cases = [(s, ('larger', None)) for s in LARGER]
        cases += [('字太大了', ('smaller', None)), ('缩小一下小窗的文字', ('smaller', None)),
                  ('把字幕调小一点', ('smaller', None)), ('小窗文字调到20号', ('size', 20)),
                  ('字幕字号设为二十四', ('size', 24)), ('把回答字体设置为１８号', ('size', 18)),
                  ('恢复默认字号', ('reset', None)), ('小窗字幕恢复默认', ('reset', None))]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(reader.parse(raw), expected)
                self.assertIs(reader.is_display_request(raw), True)
                self.assertFalse(reader.is_external_font_request(raw))

    def test_guard_is_not_permission_to_change_any_font(self):
        for raw in GUARDED + EXTERNAL + UNRELATED:
            with self.subTest(raw=raw):
                self.assertIsNone(reader.parse(raw, reading=True))
                self.assertIs(reader.is_display_request(raw), raw not in UNRELATED)
                self.assertIs(reader.is_external_font_request(raw), raw in EXTERNAL)
        for invalid in (None, 20, '', '  '):
            self.assertIs(reader.is_display_request(invalid), False)


class ReaderSurfaceTests(unittest.TestCase):
    def setUp(self):
        # No live agent, stop keys, configuration, audit, threads, microphone,
        # or native calls. Simulate both ends of the WebView/WinForms boundary.
        self.agent = self.enterContext(mock.patch.object(webui, 'DesktopAgent')).return_value
        self.agent.stop.check.return_value = False
        self.agent.paths = {}
        self.save = self.enterContext(mock.patch.object(webui, 'save_config'))
        self.thread = self.enterContext(mock.patch.object(webui.threading, 'Thread'))
        self.enterContext(mock.patch.object(webui.script_recorder, 'cached_status', return_value={}))
        self.log = self.enterContext(mock.patch.object(webui, '_error_log'))
        self.enterContext(mock.patch.object(webui, 'user32'))
        api = self.api = webui.DesktopWebApi(config.default_config(), 'not-accessed.json')
        api._routes_info = mock.Mock(return_value={'local': {}})
        api._model_info = mock.Mock(return_value={'route': 'local'})
        api._win_show = api._sync_overlay_anchor = api._maybe_tts = mock.Mock()
        api._set_geometry = mock.Mock(return_value=True)
        api._schedule_continuous_relisten = mock.Mock()
        api._continuous_epoch, api._voice_generation = 6, 11
        api.state.update(mini=True, compact=True, continuous=True, mode='continuous',
                         voice_transcript='用户原始问题，不应变成字幕')
        api._mini_restore = {'rect': [120, 205, 720, 240], 'compact': True}
        self.caption = api._caption = mock.Mock(spec=caption.VoiceCaption)
        self.answer = '仅测试回复内容。\n    这一行有缩进。\n' * 150 + '全文最后一句。'
        api.state['result'] = {'ok': True, 'say': self.answer, 'executed': 0, 'route': 'vision'}
        api._reader.remember(api.state['result'])
        self.key = api._reader.key

    def say(self, text, *, review=False):
        api = self.api
        api.state.update(phase='thinking', voice_busy=True)
        with api.lock:
            api._accept_transcript({'route': 'sensevoice'}, 1.1, review, text, {}, api._voice_generation)
        self.assertFalse(api.state['voice_busy'])

    def tearDown(self):
        self.agent.run.assert_not_called()
        self.agent.run_task.assert_not_called()
        self.thread.assert_not_called()
        self.log.assert_not_called()

    def test_live_mini_compact_and_cached_reply_resize_in_place(self):
        api = self.api
        initial = api._mini_restore
        for n, (mini, compact) in enumerate(((True, True), (True, False), (False, True)), 1):
            api.state.update(mini=mini, compact=compact)
            if n == 3:
                api.state['result'] = None  # the reader still has the full reply
            self.say(LARGER[n-1])
            size = 14 + n * 2
            self.assertEqual(self.caption.show.call_count, n)
            show = self.caption.show.call_args
            self.assertEqual(show.args, ('assistant', self.answer[:1024]))
            self.assertEqual(show.kwargs['font_size'], size)
            self.assertGreaterEqual(show.kwargs['ttl_ms'], 9000)
            self.assertEqual((api.state['mini'], api.state['compact']), (mini, compact))
            self.assertIs(api._mini_restore, initial)
            self.assertEqual((api._reader.key, api._reader.text, api._reader.font_size),
                             (self.key, self.answer, size))
            self.assertFalse(api._reader.expanded)
            self.assertEqual(api.state['voice_transcript'], '用户原始问题，不应变成字幕')
            self.assertEqual(api._schedule_continuous_relisten.call_count, n)
            api._schedule_continuous_relisten.assert_called_with(6)
            self.assertEqual(api._voice_generation, 11)
            self.assertTrue(api.state['continuous'])
            self.assertEqual(reader.AnswerReader(self.save.call_args.args[0]).font_size, size)
            self.assertNotIn('全文最后一句', str(self.save.call_args))
        self.caption.hide.assert_not_called()
        api._set_geometry.assert_not_called()
        api._win_show.assert_not_called()

    def test_explicit_reading_restores_full_text_after_font_change(self):
        for phrase, expected in (('展开全文', 'expand'), ('回答下一屏', 'next'), ('翻页', 'next')):
            api = self.api
            api.state.update(mini=True, compact=True, result=None)
            api._mini_restore = {'rect': [120, 205, 720, 240], 'compact': True}
            r = api.submit('小窗文字调到20号')
            self.assertTrue(r['ok'] and r['state']['mini'] and r['state']['compact'])
            self.assertEqual(r['state']['reader']['font_size'], 20)
            self.assertEqual(self.caption.show.call_args.kwargs['font_size'], 20)
            st = api.submit(phrase)['state']
            self.assertFalse(st['mini'] or st['compact'])
            self.assertTrue(st['reader']['expanded'])
            self.assertEqual((st['reader']['text'], st['reader']['command']), (self.answer, expected))
        self.assertIsNone(reader.parse('翻页'))
        self.assertIsNone(reader.parse('下一页', preview=True))
        self.assertIsNone(reader.parse('向下滚动', preview=True))

    def test_ambiguous_and_external_commands_are_local_and_nonmutating(self):
        api = self.api
        before = api.get_state()['reader']
        for i, raw in enumerate(GUARDED + EXTERNAL, 1):
            with self.subTest(raw=raw):
                if i % 2:
                    self.say(raw)
                else:
                    result = api.submit(raw)
                    self.assertTrue(result['ok'])
                    self.assertEqual(result['ui_command'], 'reader')
                self.assertEqual(self.caption.show.call_count, i)
                role, feedback = self.caption.show.call_args.args
                self.assertEqual(role, 'assistant')
                self.assertNotIn('仅测试回复内容', feedback)
                self.assertIn('其他应用' if raw in EXTERNAL else '没有调整', feedback)
                self.assertEqual(api.get_state()['reader'], before)
                self.assertEqual(api.state['result']['say'], self.answer)
                self.assertTrue(api.state['mini'] and api.state['compact'])
                self.assertEqual(api._schedule_continuous_relisten.call_count, i)
        self.save.assert_not_called()
        api._set_geometry.assert_not_called()
        for raw in UNRELATED:
            self.assertIsNone(api._handle_local_ui_command(raw), raw)

    def test_visible_feedback_without_answer_or_after_failed_or_non_answer_turn(self):
        api = self.api
        private = '不得重放的指令或错误明细'
        for result in ({'ok': True}, {'ok': False, 'error': private}, {'ok': True, 'cancelled': True},
                       {'ok': True, 'ignored': True}, {'ok': True, 'executed': 1},
                       {'ok': True, 'actions': [{'action': 'ask', 'text': private}]}):
            self.agent.run.return_value = dict(result, say=private if len(result) > 1 else '')
            api._run_worker('模拟上次请求')
            self.agent.run.reset_mock()
            self.caption.reset_mock()
            r = api.submit('字幕大点')
            self.assertTrue(r['ok'])
            self.caption.show.assert_called_once()
            self.assertEqual(self.caption.show.call_args.args, ('assistant', f'回答字号：{api._reader.font_size}'))
            self.assertEqual(self.caption.show.call_args.kwargs['font_size'], api._reader.font_size)
            self.assertNotIn(private, str(self.caption.show.call_args))
            self.assertTrue(api.state['mini'])

    def test_upper_limit_reset_persistence_failure_and_panel(self):
        api = self.api
        for raw, size in (('小窗文字调到24号', 24), ('字太小了', 24), ('重置字号', 14)):
            self.assertTrue(api.submit(raw)['ok'])
            self.assertEqual(self.caption.show.call_args.kwargs['font_size'], size)
        self.assertEqual(self.save.call_count, 2)
        self.save.side_effect = OSError('read only')
        self.caption.reset_mock()
        self.say('字太小了')
        self.assertIn('未能保存', self.caption.show.call_args.args[1])
        self.assertEqual(api._reader.font_size, 14)
        self.assertEqual(api.state['result']['say'], self.answer)
        self.assertEqual(api.cfg['ui']['answer_font_size'], 14)
        self.assertTrue(api.state['mini'] and api.state['continuous'])
        self.assertEqual(api._schedule_continuous_relisten.call_count, 4)
        self.save.side_effect = None
        self.caption.reset_mock()
        api.state.update(mini=False, compact=False)
        self.assertEqual(api.submit('字太小了')['state']['reader']['font_size'], 16)
        api.state.update(compact=True)
        api.cfg['voice']['bubble_position'] = 'off'
        self.assertEqual(api.submit('字太小了')['state']['reader']['font_size'], 18)
        self.caption.show.assert_not_called()
        api._set_geometry.assert_not_called()

    def test_review_requires_send_and_returns_to_previously_chosen_orb(self):
        api = self.api
        api._rect = mock.Mock(return_value=(450, 300, 70, 70))
        api._resolve_hwnd = mock.Mock(return_value=99)
        with mock.patch.object(webui, '_work_area_for_hwnd', return_value=(0, 0, 1280, 720)):
            self.say('字幕大点', review=True)
            self.save.assert_not_called()
            self.assertTrue(api.state['voice_review'])
            self.assertFalse(api.submit('字幕大点')['ok'])
            r = api.send_review('字幕大点', 11)
        self.assertTrue(r['state']['mini'])
        self.assertEqual(self.caption.show.call_args.args, ('assistant', self.answer[:1024]))
        self.assertEqual(self.caption.show.call_args.kwargs['font_size'], 16)
        api._schedule_continuous_relisten.assert_called_once_with(6)

    def test_greeting_reaches_local_reply_path_but_filler_does_not(self):
        with mock.patch.object(self.api, 'submit', return_value={'ok': True}) as submit:
            self.say('嗯')
            submit.assert_not_called()
            self.say('你好')
            submit.assert_called_once_with('你好')


class CaptionPixelsTests(unittest.TestCase):
    def test_font_ink_grows_and_wrapping_preserves_expand_cue_at_native_dpi(self):
        for dpi in (1, 1.25, 1.5, 2):
            before = 0
            for size in range(12, 25, 2):
                with self.subTest(dpi=dpi, size=size):
                    limit = round(420 * dpi)
                    image = caption.render_caption('assistant', '清晰文字', scale=dpi,
                                                   max_width=limit, font_size=size)
                    # Isolate white body ink only; exclude marker and chrome.
                    ink = image.getchannel('R').point(lambda r: 255 if r > 225 else 0)
                    x, y, r, b = ink.getbbox()
                    self.assertGreater(r-x, before)
                    before = r-x
                    self.assertTrue(0 < y < b < image.height)
                    draw = caption.ImageDraw.ImageDraw
                    with mock.patch.object(draw, 'text', autospec=True, side_effect=draw.text) as lines:
                        card = caption.render_caption('assistant', '长回答：中文 mixed text 123。' * 90,
                                                      scale=dpi, max_width=limit, font_size=size)
                    self.assertLessEqual(card.width, limit)
                    self.assertLessEqual(card.height, round(125 * dpi))
                    self.assertEqual(lines.call_count, 4)  # marker + three rows
                    self.assertIn('展开全文', lines.call_args.args[2])
                    for call in lines.call_args_list[1:]:
                        pos, line = call.args[1:3]
                        font = call.kwargs['font']
                        self.assertEqual(font.size, round(size * dpi))
                        self.assertLessEqual(pos[0] + font.getlength(line), card.width)

    def test_resize_uploads_new_pixels_to_same_popup_and_retains_position_policy(self):
        form = SimpleNamespace(IsDisposed=False, IsHandleCreated=True, InvokeRequired=False,
                               Handle=SimpleNamespace(ToInt64=lambda: 42))
        area = (0, 0, 1280, 720)
        scene = ((400, 100, 470, 170), area, (0, 0), 1)
        log = mock.Mock()
        with mock.patch.object(caption, '_scene', return_value=scene), \
                mock.patch.object(caption, '_new_timer', return_value=mock.MagicMock()), \
                mock.patch.multiple(mini_edge, _create=mock.Mock(return_value=99), _upload=mock.DEFAULT,
                                    _position=mock.DEFAULT, _destroy=mock.DEFAULT) as win:
            layer = caption.VoiceCaption(form, log)
            for size in (14, 16, 20, 24):
                layer.show('assistant', '一条短回复', font_size=size, position='bottom')
                layer.follow()
                uploaded = win['_upload'].call_args
                hwnd, x, y, w, pixels = uploaded.args
                expected = caption.render_caption('assistant', '一条短回复', font_size=size)
                self.assertEqual((hwnd, x, y + uploaded.kwargs['height']), (99, (1280-w)//2, 708))
                self.assertTrue(pixels == expected.convert('RGBa').tobytes('raw', 'BGRa'))
            mini_edge._create.assert_called_once()
            self.assertEqual(win['_upload'].call_count, 4)
            layer.close()
            win['_destroy'].assert_called_once_with(99)
        log.assert_not_called()


if __name__ == '__main__':
    unittest.main()
