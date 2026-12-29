"""Offline utterances and fake Win32 calls only; never touch a live desktop."""
import ctypes as C
import os
import sys
import unittest
from ctypes import wintypes as W
from dataclasses import replace
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import wechat_session as wx
import wechat_window as window
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


def action(op='maximize'):
    return {'action': 'wechat_window', 'operation': op}


class ParseTests(unittest.TestCase):
    def test_explicit_wechat_in_both_word_orders(self):
        for op, phrases in (
            ('maximize', ('放大微信', '帮我放大微信', '微信全屏', '把微信全屏', '把微信放大',
                          '请你帮我把微信最大化。', '帮我放大一下微信窗口', '微信的主窗口最大化',
                          '麻烦你，给我把微信窗口放大到全屏吧，谢谢！', '全屏显示微信',
                          '将微信的窗口切换到全屏', '请最大化 微 信 窗 口。', '把 WeChat 窗口放大一下',
                          '把微信调到最大', '让微信全屏显示', '把当前微信窗口放大到最大化')),
            ('restore', ('缩小微信', '帮我把微信缩小', '还原微信', '请把微信还原', '微信窗口还原',
                         '微信恢复正常大小', '把微信的窗口缩小一下吧。')),
            ('minimize', ('帮我最小化微信', '把微信最小化', '请把微信主窗口给我最小化一下！')),
        ):
            for phrase in phrases:
                for active in (False, True):
                    with self.subTest(phrase=phrase, active=active):
                        self.assertEqual(window.parse_command(phrase, wechat_active=active), action(op))

    def test_window_only_requires_wechat_context(self):
        for phrase, op in (('最大化窗口', 'maximize'), ('窗口最大化', 'maximize'), ('全屏显示', 'maximize'),
                           ('全屏', 'maximize'), ('把当前窗口放大', 'maximize'), ('最大化', 'maximize'),
                           ('帮我还原窗口', 'restore'), ('把这个窗口缩小一下', 'restore'),
                           ('把窗口最小化', 'minimize'), ('最小化', 'minimize')):
            with self.subTest(phrase=phrase):
                self.assertIsNone(window.parse_command(phrase))
                self.assertEqual(window.parse_command(phrase, wechat_active=True), action(op))

    def test_no_content_other_apps_launch_or_chat_actions(self):
        self.assert_unhandled((
            '', None, 7, '微信', '放大', '缩小', '还原', '把微信字体放大', '放大微信文字', '微信字号缩小',
            '请放大微信的字', '微信小窗放大', '小窗口全屏', '最大化小窗口', '放大阅读窗口', '微信网页全屏',
            '帮我把网页全屏显示', '微信图片放大', '全屏显示微信视频', '放大微信聊天记录', '微信二维码放大',
            '还原网页', '放大浏览器窗口', '把企业微信放大', '打开微信', '点开微信', '把微信激活', '切到微信',
            '把微信恢复到前台', '请恢复最小化的微信窗口', '打开微信窗口', '点开微信左边的全屏群',
            '打开微信里的放大群', '点开微信聊天窗口', '最小化微信聊天窗口', '打开微信里的最大化窗口',
            '请放大微信的主窗口里的文字', '输入放大微信', '微信放大两倍', '把窗口拉大一点',
        ))

    def test_no_questions_negatives_multi_actions_or_reports(self):
        self.assert_unhandled((
            '请不要帮我放大微信', '别最大化窗口', '暂时不全屏', '微信不能全屏', '放大微信失败了', '你刚才放大微信',
            '为什么微信不能全屏？', '如何放大微信', '帮我把微信最大化吗', '放大微信？', '微信全屏?',
            '能不能把微信放大', '全屏显示可以吗', '微信放大一点好吗', '打开微信并全屏', '放大微信再最小化',
            '把微信缩小，打开浏览器', '放大微信，发送消息', '全屏显示\n最小化窗口', '放大微信或还原微信',
            '请' * 120 + '放大微信',
        ))

    def assert_unhandled(self, phrases):
        for phrase in phrases:
            for active in (False, True):
                with self.subTest(phrase=phrase, active=active):
                    self.assertIsNone(window.parse_command(phrase, wechat_active=active))


class WindowFake(FakeWindows):
    assistant = FakeWindows.other + 1
    work = (-1920, 0, 0, 1040)

    def __init__(self):
        super().__init__()
        self.image = 'Weixin.exe'
        self.names[self.root] = 'Qt51514QWindowIcon'
        self.names[self.assistant] = 'FakeAssistant'
        self.styles[self.assistant] = 0x90000000
        self.extra[self.assistant] = 8
        self.next_hwnd = self.root
        self.bounds = (40, 50, 1040, 950)
        self.zoomed = self.iconic = False
        self.on_send = self.change

    def GetWindowThreadProcessId(self, hwnd, pid):
        if hwnd == self.assistant:
            pid._obj.value = os.getpid()
            return 27
        return super().GetWindowThreadProcessId(hwnd, pid)

    def GetAncestor(self, hwnd, what):
        if hwnd in (self.assistant, self.other):
            return hwnd
        return super().GetAncestor(hwnd, what)

    def GetWindow(self, hwnd, what):
        if hwnd == self.assistant and what == 2:  # GW_HWNDNEXT
            return self.next_hwnd
        return super().GetWindow(hwnd, what)

    def IsIconic(self, hwnd):
        return self.iconic

    def IsZoomed(self, hwnd):
        return self.zoomed

    def MonitorFromWindow(self, hwnd, flags):
        return 77 if hwnd == self.root and flags == 0 else None

    def GetMonitorInfoW(self, monitor, info):
        info._obj.work = W.RECT(*self.work)
        return monitor == 77 and info._obj.size == C.sizeof(info._obj)

    def GetWindowRect(self, hwnd, rc):
        rc._obj.left, rc._obj.top, rc._obj.right, rc._obj.bottom = self.bounds
        return hwnd == self.root

    def change(self, command):
        self.zoomed = command == 0xF030
        self.iconic = command == 0xF020
        if self.iconic:
            self.active = self.focus = self.other  # Normal system focus release.
        self.origin[self.root] = (-1920, 0)
        return 1

    def SendMessageTimeoutW(self, hwnd, msg, command, lp, flags, ms, result):
        self.sent.append((hwnd, msg, command, lp))
        if (hwnd != self.root or msg != 0x0112 or command not in (0xF030, 0xF120, 0xF020)
                or lp != 0 or flags != 0x23 or not 0 < ms <= 300):
            raise AssertionError('Unexpected window command')
        result._obj.value = 0
        return self.on_send(command)


class WindowTests(unittest.TestCase):
    def setUp(self):
        w = self.w = WindowFake()
        self.target = wx.Target(w.root, w.pid, w.tid, (17 << 32) | w.birth,
                                r'c:\FakeApp\Weixin.exe', w.names[w.root].lower(), (40, 50, 1000, 900), w.dpi)
        patch = self.enterContext
        self.native = patch(mock.patch.object(wp, '_native', return_value=(w, w, w)))
        self.api = patch(mock.patch.object(window, '_window_api', return_value=w))
        self.valid = patch(mock.patch.object(wx, '_valid', return_value=True))
        patch(mock.patch.object(window, 'time', sleep=w.sleep))
        self.stop = mock.Mock(return_value=False)

    def tearDown(self):
        self.assertEqual(self.w.open, self.w.closed)
        self.assertFalse(wp._BUSY.locked())

    def execute(self, op='maximize'):
        result = window.run(action(op), self.target, self.stop)
        self.assertTrue(result['detail'])
        self.assertEqual(result['ok'], result['verified'])
        self.assertEqual(result['method'], 'wechat_window')
        if not result['ok']:
            self.assertTrue(result['error_code'])
        for private in ('FakeApp', 'Weixin.exe', 'private', str(self.w.root)):
            self.assertNotIn(private, str(result))
        return result

    def test_only_one_system_command_and_verify_original_window(self):
        for op, command in (('maximize', 0xF030), ('restore', 0xF120), ('minimize', 0xF020)):
            with self.subTest(op=op):
                w = self.w
                w.sent.clear()
                w.origin[w.root] = (40, 50)
                w.zoomed = op == 'restore'
                r = self.execute(op)
                self.assertTrue(r['ok'] and r['attempted'], r)
                self.assertEqual(w.sent, [(w.root, 0x0112, command, 0)])
                self.assertFalse(w.waits)
                if op != 'minimize':
                    self.assertEqual((w.active, w.focus), (w.root, w.leaf))
        self.assertEqual(self.valid.call_args, mock.call(self.target))

    def test_no_repeat_for_verified_state(self):
        for op in ('maximize', 'restore', 'minimize'):
            self.w.zoomed, self.w.iconic = op == 'maximize', op == 'minimize'
            r = self.execute(op)
            self.assertTrue(r['verified'], r)
            self.assertFalse(r['attempted'])
            self.assertIn('无需重复', r['detail'])
        self.assertFalse(self.w.sent)

    def test_frameless_requires_exact_visible_work_area_on_correct_monitor(self):
        w = self.w
        w.bounds = w.work
        self.assertFalse(self.execute()['attempted'])
        w.bounds = (-1919, 0, 1, 1040)  # Same size, wrong origin.
        w.on_send = lambda _: 1
        r = self.execute()
        self.assertFalse(r['ok'])
        self.assertTrue(r['attempted'])
        self.assertEqual(len(w.sent), 1)
        self.assertLess(w.now, .5)
        self.assertFalse(w.zoomed)

    def test_allow_delayed_state_observation_but_never_send_twice(self):
        w = self.w
        w.on_send = lambda _: 1
        def wait(dt):
            w.sleep(dt)
            if w.now >= .06:
                w.bounds = w.work
        with mock.patch.object(window.time, 'sleep', side_effect=wait):
            self.assertTrue(self.execute()['verified'])
        self.assertEqual(len(w.sent), 1)

    def test_unsupported_or_unbound_action_never_reads_native_state(self):
        for cmd in ({}, {**action(), 'hwnd': 17}, action('close'), action([]), {'action': 'wechat_session'}):
            self.assertFalse(window.run(cmd, self.target, self.stop)['attempted'])
        for target in (None, 55, replace(self.target, hwnd=0xFFFF), replace(self.target, hwnd=0)):
            self.assertFalse(window.run(action(), target, self.stop)['attempted'])
        self.native.assert_not_called()
        self.api.assert_not_called()
        self.valid.assert_not_called()

    def test_invalid_identity_geometry_focus_and_inaccessible_target_block_delivery(self):
        w = self.w
        self.valid.return_value = False
        self.assertFalse(self.execute()['attempted'])
        self.valid.return_value = True
        for field, value in (('pid', w.pid + 1), ('tid', 1), ('birth', 99), ('image', 'Other.exe'),
                             ('active', w.other), ('focus', w.other), ('capture', w.other), ('dpi', 96),
                             ('origin', {w.root: (41, 50)}), ('names', {w.root: 'OtherClass'})):
            with self.subTest(field=field), mock.patch.object(w, field, value):
                self.assertFalse(self.execute()['attempted'])
        for fn, value in (('IsWindowEnabled', False), ('IsWindowVisible', False), ('IsHungAppWindow', True),
                          ('GetWindow', w.other), ('GetMonitorInfoW', False), ('DwmGetWindowAttribute', -1),
                          ('OpenProcess', None), ('GetGUIThreadInfo', False), ('GetWindowRect', False)):
            with self.subTest(fn=fn), mock.patch.object(w, fn, return_value=value):
                self.assertFalse(self.execute()['attempted'])
        self.assertFalse(w.sent)

    def test_only_normal_assistant_may_own_foreground_over_original_work_window(self):
        w = self.w
        w.active = w.focus = w.assistant
        w.next_hwnd = 0
        self.assertFalse(self.execute()['attempted'])
        w.next_hwnd = w.other
        self.assertFalse(self.execute()['attempted'])
        w.next_hwnd = w.root
        with mock.patch.dict(w.names, {w.assistant: '#32770'}):
            self.assertFalse(self.execute()['attempted'])
        self.assertTrue(self.execute()['ok'])
        self.assertEqual((w.active, w.focus), (w.assistant, w.assistant))
        self.assertEqual(len(w.sent), 1)

    def test_focus_or_identity_change_while_validating_aborts(self):
        w = self.w
        def swap(_):
            w.focus = w.root
            return True
        self.valid.side_effect = swap
        self.assertFalse(self.execute()['attempted'])
        self.valid.side_effect = None
        def stop():
            if self.valid.call_count == 2:
                w.birth += 1
            return False
        self.stop.side_effect = stop
        self.assertFalse(self.execute()['attempted'])
        self.assertFalse(w.sent)

    def test_last_stop_check_and_in_progress_transition_abort_before_send(self):
        self.stop.side_effect = [False, False, True]
        self.assertTrue(self.execute()['cancelled'])
        self.stop.side_effect = None
        with mock.patch.object(self.w, 'IsZoomed', side_effect=[False, True]):
            self.assertFalse(self.execute()['attempted'])
        self.assertFalse(self.w.sent)

    def test_post_send_replacement_focus_change_or_wrong_state_never_succeeds(self):
        w = self.w
        for attr, value in (('pid', w.pid + 1), ('tid', 66), ('birth', 8), ('image', 'private.exe'),
                            ('names', {}), ('active', w.other), ('focus', w.root), ('iconic', True)):
            with self.subTest(attr=attr), mock.patch.object(w, attr, getattr(w, attr)):
                w.zoomed = False
                w.sent.clear()
                def send(_):
                    w.zoomed = True
                    setattr(w, attr, value)
                    return 1
                w.on_send = send
                r = self.execute()
                self.assertFalse(r['verified'])
                self.assertTrue(r['attempted'])
                self.assertEqual(len(w.sent), 1)

    def test_failure_or_uncertain_delivery_never_retried_and_exception_is_private(self):
        for callback in (lambda _: 0, mock.Mock(side_effect=OSError('private'))):
            self.w.sent.clear()
            self.w.on_send = callback
            r = self.execute()
            self.assertFalse(r['ok'])
            self.assertTrue(r['attempted'])
            self.assertEqual(len(self.w.sent), 1)
        self.assertFalse(self.w.waits)

    def test_stop_before_dispatch_during_validation_and_after_delivery(self):
        self.stop.return_value = True
        self.assertTrue(self.execute()['cancelled'])
        self.api.assert_not_called()
        self.stop.side_effect = lambda: self.valid.called
        self.assertTrue(self.execute()['cancelled'])
        self.assertFalse(self.w.sent)
        self.stop.side_effect = lambda: bool(self.w.sent)
        r = self.execute()
        self.assertTrue(r['cancelled'] and r['attempted'])
        self.assertFalse(r['ok'])
        self.assertEqual(len(self.w.sent), 1)

    def test_busy_and_stop_while_observing_do_not_repeat(self):
        with wp._BUSY:
            self.assertFalse(self.execute()['attempted'])
        self.w.on_send = lambda _: 1
        self.stop.side_effect = lambda: self.w.now > 0
        self.assertTrue(self.execute()['cancelled'])
        self.assertEqual(len(self.w.sent), 1)
        self.assertLessEqual(self.w.now, .03)


class NativeApiTests(unittest.TestCase):
    def test_extra_api_has_only_read_only_prototypes_and_pointer_width_handles(self):
        user = mock.Mock()
        with mock.patch.object(C, 'WinDLL', return_value=user, create=True):
            api = window._window_api()
        self.assertEqual(set(api._mock_children), {'IsZoomed', 'GetWindowRect', 'GetMonitorInfoW', 'MonitorFromWindow'})
        self.assertEqual(api.IsZoomed.argtypes, [W.HWND])
        self.assertIs(api.MonitorFromWindow.restype, W.HMONITOR)
        self.assertEqual(api.GetMonitorInfoW.argtypes, [W.HMONITOR, C.POINTER(window._Monitor)])


if __name__ == '__main__':
    unittest.main()
