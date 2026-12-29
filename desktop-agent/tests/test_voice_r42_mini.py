"""Assistant-only UI commands and synchronous drag receipts; no live HWND, ASR or agent."""
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import config
import webui


class MiniTests(unittest.TestCase):
    def setUp(self):
        self.agent = self.enterContext(mock.patch.object(webui, 'DesktopAgent')).return_value
        self.agent.paths = {}
        self.agent.stop.check.return_value = False
        self.thread = self.enterContext(mock.patch.object(webui.threading, 'Thread'))
        self.enterContext(mock.patch.object(webui.script_recorder, 'cached_status', return_value={}))
        self.enterContext(mock.patch.object(webui, 'save_config'))
        self.log = self.enterContext(mock.patch.object(webui, '_error_log'))
        self.user = self.enterContext(mock.patch.object(webui, 'user32'))
        self.user.GetWindowLongW.return_value = webui.WS_EX_TOPMOST
        self.user.SetWindowPos.side_effect = self.position
        self.clip = self.enterContext(mock.patch.object(webui, '_window_region', return_value=True))
        self.cursor = self.enterContext(mock.patch.object(webui, '_cursor_pos', return_value=(450, 240)))
        self.enterContext(mock.patch.object(webui, '_left_button_down', return_value=True))
        self.enterContext(mock.patch.object(webui, '_virtual_screen_rect', return_value=(0, 0, 1920, 1080)))
        self.enterContext(mock.patch.object(webui, '_work_area_for_hwnd', return_value=(0, 0, 1920, 1020)))
        api = self.api = webui.DesktopWebApi(config.default_config(), 'unused.json')
        api._routes_info = mock.Mock(return_value={'local': {}})
        api._bubble = mock.Mock()
        api._sync_overlay_anchor = mock.Mock()
        api._schedule_continuous_relisten = mock.Mock()
        api._remove_voice_file = mock.Mock()
        api.hwnd = 42
        self.rect = [400, 200, 600, 240]
        api._rect = lambda: tuple(self.rect)

    def position(self, hwnd, after, x, y, w, h, flags):
        self.assertEqual(hwnd, 42)
        if not flags & webui.SWP_NOMOVE:
            self.rect[:2] = x, y
        if not flags & webui.SWP_NOSIZE:
            self.rect[2:] = w, h
        return True

    def tearDown(self):
        # A queued WebView worker would start a task or a vision/screenshot turn.
        self.thread.assert_not_called()
        self.agent.run.assert_not_called()
        self.agent.run_task.assert_not_called()

    def say(self, text, review=False):
        api = self.api
        api.state.update(phase='thinking', voice_busy=True)
        with api.lock:
            api._accept_transcript({'route': 'sensevoice'}, 1., review, text, {}, api._voice_generation)
        self.assertFalse(api.state['voice_busy'] or api.state['busy'])

    def test_voice_examples_are_local_and_rearm_once(self):
        api = self.api
        api.state.update(continuous=True, mode='continuous')
        for phrase in ('自己缩小', '我让你把这个全文收起来', '我现在想让你切换到小窗状态',
                       '我让你把这个面板收起来', '我现在想让你切换到小窗模式', '面板缩小',
                       '浮窗缩小', '我让你把这个浮窗收起来', '我让你把这个浮文收起来', '语音助手面板缩小'):
            with self.subTest(phrase=phrase):
                api.set_mini(False)
                api._schedule_continuous_relisten.reset_mock()
                self.say(phrase)
                self.assertTrue(api.state['mini'] and api.state['continuous'])
                self.assertEqual(api.state['voice_transcript'], phrase)
                self.assertEqual(api.state['phase'], 'idle')
                api._schedule_continuous_relisten.assert_called_once_with(api._continuous_epoch)

    def test_polite_and_legacy_forms_restore_previous_geometry_in_task_mode(self):
        api = self.api
        api.state.update(mode='task', compact=True)
        for enter, leave in (
            ('缩成小窗', '展开小窗'), ('缩小成小窗', '恢复小窗'), ('缩成小球', '退出小窗'),
            ('小窗模式', '展开迷你小窗'), ('收起为小窗', '小窗展开'),
            ('嗯，现在麻烦你把这个悬浮窗收起来吧，谢谢！', '请把这个小窗展开一下。'),
            ('帮我把助手面板缩小一点', '恢复助手面板'), ('请收起面板', '把面板展开'),
            ('我想让你切换成小窗模式', '退出小窗模式'), ('切到小窗状态', '退出小窗状态'),
            ('把语音助手缩成小窗', '请切回面板'), ('进入小窗模式', '恢复面板'),
            ('把你自己缩小一下', '还原悬浮窗'), ('小窗状态', '展开浮窗'),
        ):
            with self.subTest(enter=enter, leave=leave):
                for text, want in ((enter, True), (leave, False)):
                    result = api.submit(text)
                    self.assertEqual((result.get('route'), result.get('ui_command')), ('fast', 'set_mini'), text)
                    self.assertTrue(result['ok'] and result['state']['compact'])
                    self.assertIs(result['state']['mini'], want)
                    self.assertEqual(self.rect, [665, 200, 70, 70] if want else [400, 200, 600, 240])

    def test_full_text_homophone_depends_on_visible_reader_only(self):
        api = self.api
        answer = {'ok': True, 'say': '缓存的回答'}
        api._reader.remember(answer)
        api._reader.expanded = True
        api.state.update(result=answer, voice_transcript='先前问题')
        self.say('我让你把这个全文收起来')
        self.assertFalse(api._reader.expanded or api.state['mini'])
        self.assertEqual(api._reader.command, 'collapse')
        self.assertEqual(api.state['voice_transcript'], '先前问题')
        self.assertIs(api.state['result'], answer)
        self.assertEqual(api.submit('收起全文')['ui_command'], 'reader')
        self.assertEqual(api.submit('把小窗的文字缩小一点')['ui_command'], 'reader')
        self.user.SetWindowPos.assert_not_called()
        self.say('我让你把这个全文收起来')
        self.assertTrue(api.state['mini'])

    def test_not_app_or_ordinary_window_commands_questions_content_or_mixed_actions(self):
        api = self.api
        for text in ('把微信窗口缩小', '微信切换到小窗模式', '把微信面板收起来', '把浏览器切到小窗',
                     '把这个窗口缩小一下', '收起窗口', '恢复窗口', '把当前窗口放大', '最小化', '收起来',
                     '请收起控制面板', '自己缩小吗', '你自己缩小？', '别把自己缩小', '不要切换到小窗模式',
                     '我不是让你把这个面板收起来', '能不能收起面板', '请问如何退出小窗', '小窗模式？',
                     '缩成小窗?', '展开小窗？', '收起面板然后打开浏览器', '面板缩小，发消息',
                     '输入我现在想让你切换到小窗状态', '复制“面板缩小”', '“缩成小窗”', '发给他：退出小窗',
                     '我让你把这个全文收起来了吗', '把网页全文收起来', '浮文', '全文', '请' * 120 + '收起面板'):
            with self.subTest(text=text):
                self.assertIsNone(api._handle_local_ui_command(text))
        # Existing display guard can clarify zoom ambiguity, but cannot change mode.
        for text in ('缩小', '放大一点', '缩小微信小窗', '不要把语音助手缩小', '把浏览器浮窗缩小'):
            result = api._handle_local_ui_command(text)
            self.assertNotEqual((result or {}).get('ui_command'), 'set_mini', text)
        self.user.SetWindowPos.assert_not_called()
        self.assertFalse(api.state['mini'])

    def test_pending_review_blocking_states_and_native_failure_cannot_claim_success(self):
        api = self.api
        text = '面板缩小'
        for state in ({'busy': True}, {'phase': 'confirm'}, {'voice_busy': True}, {'voice_recording': True}):
            with mock.patch.dict(api.state, state):
                self.assertFalse(api.submit(text)['ok'])
        self.say(text, review=True)
        self.assertTrue(api.state['voice_review'])
        self.assertFalse(api.submit(text)['ok'])
        self.user.SetWindowPos.assert_not_called()
        self.user.SetWindowPos.side_effect = None
        self.user.SetWindowPos.return_value = False
        self.assertFalse(api.send_review(text, api._voice_generation)['ok'])
        self.assertTrue(api.state['voice_review'])
        self.assertFalse(api.state['mini'])

    def test_drag_moves_without_resize_reorder_or_repeating_stationary_frames(self):
        api = self.api
        self.user.GetWindowLongW.return_value = 0  # frontmost watch, not the drag, repairs this
        self.assertTrue(api.drag_start(1)['ok'])
        self.assertTrue(api.drag_move(False, 1)['ok'])
        self.user.SetWindowPos.assert_not_called()
        self.cursor.return_value = (480, 260)
        self.rect[2:] = 640, 250  # a DPI change since pointerdown
        self.assertTrue(api.drag_move(False, 1)['ok'])
        self.assertEqual(self.rect, [430, 220, 640, 250])
        flags = self.user.SetWindowPos.call_args.args[-1]
        required = webui.SWP_NOACTIVATE | webui.SWP_NOSIZE | webui.SWP_NOZORDER | 0x0400  # NOSENDCHANGING
        self.assertEqual(flags & required, required)
        self.assertFalse(flags & 0x4000)  # ASYNCWINDOWPOS would only acknowledge queueing
        self.assertTrue(api.drag_move(True, 1)['ended'])
        self.user.SetWindowPos.assert_called_once()
        self.assertFalse(api.drag_move(True, 1)['ok'])

    def test_drag_failure_is_not_success_and_final_failure_clears_the_gesture(self):
        api = self.api
        self.assertTrue(api.drag_start(2)['ok'])
        self.cursor.return_value = (460, 255)
        self.user.SetWindowPos.side_effect = [False, OSError('simulated native failure')]
        with mock.patch.object(api, '_snap_window_to_edges') as snap:
            self.assertFalse(api.drag_move(False, 2)['ok'])
            self.assertFalse(api.drag_move(True, 2)['ok'])
            snap.assert_not_called()
        self.assertFalse(api._user_dragged)
        self.assertIsNone(api._drag_state)
        self.log.assert_called_once()
        self.assertIn('simulated native failure', self.log.call_args.args[0])


if __name__ == '__main__':
    unittest.main()
