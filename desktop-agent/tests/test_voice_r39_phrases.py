"""Synthetic speech and fake windows only. No desktop, model or account access."""
from dataclasses import replace
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import voice_reader as reader
import wechat_command as sessions
import wechat_session as wx
import wechat_window as window
import window_pointer as wp
from test_voice_r38_wechat_window import WindowFake


class SessionPhrases(unittest.TestCase):
    def test_bound_click_and_dialog_names_are_literal(self):
        for text, name in (
            ('这么想，那你帮我点开左边的那个软件测试群，看到没有', '软件测试群'),
            ('这么想那你帮我点开左边的那个夏季讨论群看到没有', '夏季讨论群'),
            ('你好，帮我点击周末群计划', '周末群计划'),
            ('帮我点击软件测试群', '软件测试群'),
            ('你好，帮我点击周末计划', '周末计划'),
            ('帮我点开项目讨论的对话框', '项目讨论'),
            ('嗯，你好，点开周报的对话框吧，谢谢你。', '周报'),
            ('点击春季回顾', '春季回顾'),
            ('您好，请帮我点击一下「QA  组（２）」吧，谢谢！', 'QA  组（２）'),
            ('你好帮我点击下周计划', '下周计划'),
            ('帮我点击那个周末群计划', '周末群计划'),
            ('帮我点击“那个周末群计划”', '那个周末群计划'),
            ('帮我点击夏天的那个约定', '夏天的那个约定'),
            ('请帮我把「项目  A」的对话框点开吧，谢谢。', '项目  A'),
            ('点开“项目讨论的对话框”', '项目讨论的对话框'),
            ('那你帮我点开左侧的那个「那个夏天」的对话框，看到没有。', '那个夏天'),
            ('您好，点击左边的“音乐吧”，谢谢你！', '音乐吧'),
        ):
            with self.subTest(text=text):
                self.assertEqual(sessions.parse_active_session(text), {'action': 'wechat_session', 'name': name})
                self.assertIsNone(sessions.parse_command(text))
                self.assertIsNone(window.parse_command(text, wechat_active=True))
                self.assertFalse(reader.is_display_request(text))

    def test_no_new_unmarked_route_outside_bound_entry_point(self):
        for text in ('你好，帮我点击周末群计划', '你好，帮我点击周末计划', '点开项目讨论的对话框', '点击周报'):
            with self.subTest(text=text):
                self.assertIsNone(sessions.parse_command(text, wechat_active=True))
        for text, name in (
            ('你好，帮我点击微信左侧的那个项目讨论的对话框，谢谢。', '项目讨论'),
            ('您好，在微信里，请帮我点开“那个周末计划”，谢谢你！', '那个周末计划'),
            ('你好，微信左边有一个叫「项目组 2」的，帮我点开它，谢谢。', '项目组 2'),
            ('那你帮我把微信左侧的那个研发群点开吧，麻烦了。', '研发群'),
        ):
            with self.subTest(text=text):
                expected = {'action': 'wechat_session', 'name': name}
                self.assertEqual(sessions.parse_command(text), expected)
                self.assertEqual(sessions.parse_active_session(text), expected)

    def test_missing_name_never_becomes_a_partial_selection(self):
        for text in ('点击那个', '点击那个群', '点击那个人', '点击这个', '点击另一个', '帮我点击左边的那个',
                     '点开左侧的那个群聊', '点击左边的第一个', '点击项目和另一个群', '点开那个的对话框',
                     '帮我点开左侧的那个叫的群聊', '点击“未闭合', '点击周报”', '点击左边的「」'):
            with self.subTest(text=text):
                result = sessions.parse_active_session(text)
                self.assertIn((result or {}).get('action'), (None, 'ask'))

    def test_click_never_steals_controls_apps_or_system_operations(self):
        for name in (
            '微信', 'WeChat', '那个微信', '微信图标', '我的微信', '画图', 'Chrome', '浏览器', '计算器',
            '任务栏里的微信', '桌面上的微信', '系统', '屏幕', '桌面', '系统设置', '开始', '电源', '关机',
            '重启', '控制面板', '任务管理器', '显示桌面', '文件资源管理器', '应用', '那个应用程序', '软件',
            '关机键', '刷新', '启动微信', '坐标 10 20', '此处', '当前位置', '桌面左边', '清空内容', '转帐',
            '确定', '取消', '返回', '退出', '登录', '保存', '资料', '个人资料', '消息', '其他选项', '工具栏',
            '微信的通讯录', '搜索框', '输入框', '发送', '发消息', '发送按钮', '删除', '菜单', '菜单栏',
            '右上角', '更多', '下一步', '付款码', '红包', '转账', '微信支付', '钱包', '收款', '发红包',
            '那个按钮', '对话框', '聊天窗口', '关闭窗口', '最大化', '放大屏幕', '通知栏', '头像', '链接',
        ):
            with self.subTest(name=name):
                self.assertIsNone(sessions.parse_active_session('你好，帮我点击' + name))
                self.assertIsNone(sessions.parse_active_session('点击“' + name + '”'))

    def test_only_a_single_imperative_not_a_question_report_or_followup(self):
        for text in (
            '你好，请别帮我点击周末计划', '那你不要帮我点击周末计划', '这么想，那你别帮我点开左边的那个测试群，看到没有',
            '能不能帮我点击周末计划', '帮我点击周末群计划？', '你好，帮我点击周末计划可以吗', '点击周末计划行不行',
            '刚才你帮我点击周末计划', '我看到你点击周末计划', '你刚才点开左边的那个测试群，看到没有',
            '你点击了周报', '你点击的是周末群计划', '点击过周报', '把周报先别点开', '点击不存在',
            '点击周末计划失败了', '点击周末计划是什么意思', '你好，帮我点击周末计划，看到没有？',
            '看到没有', '点击周末计划，看到没有，再回复', '你好，帮我点击周末计划并发送消息',
            '帮我点击周末计划发你好', '帮我点击周末计划发图片', '点击周末计划后转账', '点击周末计划给他发个红包',
            '点击周末计划发晚上好', '点击周末计划发谢谢', '点击周末计划私聊他', '点击周末计划后关机',
            '点击周末计划还是日报', '点击A和B', '点击周报和A', '点击周报在哪里', '点击周末计划给他转200元',
            '点击项目讨论的对话框然后发消息', '点击周报查看记录', '点击周末计划再打开微信', '点击周报点一下发送',
            '点击周报和日报', '点击周末计划或日报', '点击周末计划、日报', '点击周末计划\n发送消息',
            '请把帮我点击周末计划发给他', '帮我打开周末计划', '请点击资料', '点一下周报',
        ):
            with self.subTest(text=text):
                self.assertIsNone(sessions.parse_active_session(text))


class WindowPhrases(unittest.TestCase):
    def test_local_maximize_with_explicit_or_bound_target(self):
        expected = {'action': 'wechat_window', 'operation': 'maximize'}
        for text, explicit in (
            ('帮我把这个窗口放到最大', False), ('请把微信窗口调到最大', True), ('把微信最大化', True),
            ('你好，帮我把这个窗口放到最大吧，谢谢！', False), ('请把当前这个窗口调整到最大', False),
            ('您好，请将微信的主窗口调至最大。', True), ('帮我把这个微信窗口放大到最大', True),
            ('你好，放大微信', True), ('放大微信窗口', True), ('最大化当前窗口', False),
        ):
            with self.subTest(text=text):
                self.assertEqual(window.parse_command(text), expected if explicit else None)
                self.assertEqual(window.parse_command(text, wechat_active=True), expected)
                self.assertFalse(reader.is_display_request(text))
                self.assertIsNone(sessions.parse_active_session(text))

    def test_no_inferred_window_action(self):
        for text in (
            '把它放到最大', '最大', '放到最大', '把那个窗口放到最大', '把浏览器窗口放到最大',
            '把这个窗口稍微放大一点', '把窗口放大两倍', '不要把这个窗口放到最大', '别把微信最大化',
            '请不要把微信窗口调到最大', '你能把微信放到最大吗', '请把微信窗口调到最大？',
            '我刚才把微信窗口调到最大', '微信窗口已经最大化', '你这个还不是全屏', '把微信最大化失败了',
            '把这个窗口放到最大再点击周报', '打开微信并最大化', '把微信窗口调到最大，然后发送消息',
        ):
            with self.subTest(text=text):
                self.assertIsNone(window.parse_command(text, wechat_active=True))
                self.assertIsNone(window.parse_command(text))

    def test_screen_zoom_is_local_feedback_only(self):
        for text in ('放大屏幕', '把屏幕放大一点', '屏幕放大', '放大整个屏幕', '放大画面', '把画面放大',
                     '放大桌面', '帮我把整个桌面放大', '请放大一下这个画面', '不要放大屏幕', '画面能放大吗？',
                     '把屏幕放到最大', '把画面调到最大', '桌面大一点'):
            with self.subTest(text=text):
                self.assertTrue(reader.is_display_request(text))
                self.assertTrue(reader.is_external_font_request(text))
                self.assertIsNone(reader.parse(text, reading=True, preview=True))
                self.assertIsNone(window.parse_command(text, wechat_active=True))
                self.assertIsNone(sessions.parse_active_session(text))
        for text in ('放大微信', '把微信窗口放大', '把画布放大一点', '放大图片', '请把窗口放大一点',
                     '识别屏幕内容', '输入“放大屏幕”', '给他发送：把画面放大', '复制放大整个桌面'):
            with self.subTest(text=text):
                self.assertFalse(reader.is_display_request(text))


class ShellWindows(WindowFake):
    desktop, tray = 51, 52

    def __init__(self):
        super().__init__()
        self.names.update({self.desktop: 'Progman', self.tray: 'Shell_TrayWnd', self.other: 'OtherApp'})
        self.active, self.focus, self.first = self.tray, 0, self.root
        self.gui = {}

    def GetShellWindow(self):
        return self.desktop

    def GetWindowThreadProcessId(self, h, pid):
        if h in (self.desktop, self.tray, self.other):
            pid._obj.value = self.pid + (2 if h == self.other else 1)
            return 42
        return super().GetWindowThreadProcessId(h, pid)

    def GetAncestor(self, h, which):
        return h if h in (self.tray, self.desktop) else super().GetAncestor(h, which)

    def GetWindow(self, h, which):
        if which == 0:
            return self.first
        if which == 2 and h in (self.other, self.tray):
            return self.root
        return super().GetWindow(h, which)

    def GetGUIThreadInfo(self, tid, gui):
        super().GetGUIThreadInfo(tid, gui)
        for name, value in self.gui.items():
            setattr(gui._obj, name, value)
        return True


class ShellFocusTests(unittest.TestCase):
    def setUp(self):
        w = self.w = ShellWindows()
        self.target = wx.Target(w.root, w.pid, w.tid, (17 << 32) | w.birth, r'c:\fakeapp\weixin.exe',
                                w.names[w.root].lower(), (40, 50, 1000, 900), w.dpi)
        self.cmd = window.parse_command('帮我把这个窗口放到最大', wechat_active=True)
        self.native = self.enterContext(patch.object(wp, '_native', return_value=(w, w, w)))
        self.enterContext(patch.object(window, '_window_api', return_value=w))
        self.enterContext(patch.object(window, 'time', sleep=w.sleep))
        self.api = self.enterContext(patch.object(wx.app_launch, '_Windows')).return_value
        self.api.foreground.side_effect = lambda: w.active
        self.api.window.side_effect = lambda h: (SimpleNamespace(pid=w.pid, image=self.target.path, minimized=False)
                                                 if h == w.root else None)
        self.valid = self.enterContext(patch.object(wx, '_valid', wraps=wx._valid))

    def tearDown(self):
        self.assertEqual(self.w.open, self.w.closed)
        self.assertFalse(wp._BUSY.locked())
        self.api.activate.assert_not_called()

    def test_verified_shell_with_or_without_keyboard_focus_uses_original_window_once(self):
        w = self.w
        for fg, child in ((w.desktop, 0), (w.tray, 0), (w.tray, w.tray)):
            with self.subTest(fg=fg, child=child):
                w.active, w.focus, w.first = fg, child, w.tray
                w.zoomed, w.origin[w.root] = False, (40, 50)
                w.sent.clear()
                result = window.run(self.cmd, self.target, lambda: False)
                self.assertTrue(result['verified'], result)
                self.assertEqual(w.sent, [(w.root, 0x112, 0xF030, 0)])
                self.assertEqual((w.active, w.focus), (fg, child))

    def test_never_skip_foreground_or_covering_app_and_never_accept_unsafe_gui(self):
        w = self.w
        for attr, value in (('first', w.other), ('first', 0), ('active', w.other), ('active', w.root),
                            ('active', w.assistant), ('active', 0), ('active', 0xFFFF), ('focus', w.leaf),
                            ('focus', 0xFFFF), ('capture', w.tray), ('gui', {'move': w.tray}),
                            ('gui', {'menu': w.tray}), ('gui', {'flags': 4}), ('gui', {'active': w.desktop})):
            with self.subTest(attr=attr, value=value), patch.object(w, attr, value):
                self.assertFalse(window.run(self.cmd, self.target, lambda: False)['attempted'])
        self.assertFalse(w.sent)

    def test_recheck_work_window_around_validation_and_before_send(self):
        w = self.w
        self.valid.return_value = True  # isolate the adapter's own focus rechecks
        for side_effect in ((w.root, 0), (w.root, w.root, w.other)):
            with self.subTest(side_effect=side_effect), patch.object(wp, 'wechat_work_hwnd', side_effect=side_effect):
                result = window.run(self.cmd, self.target, lambda: False)
                self.assertEqual(result.get('error_code'), 'E_WECHAT_WINDOW_FOCUS')
                self.assertFalse(result['attempted'])
        self.valid.side_effect = lambda _: w.names.pop(w.root) is not None
        self.assertFalse(window.run(self.cmd, self.target, lambda: False)['attempted'])
        self.assertFalse(w.sent)

    def test_invalid_handles_never_enter_native_code(self):
        stop = Mock(return_value=False)
        for h in (None, True, -1, 0, 1, 0xFFFF, 0xFFFFFFFF, (1 << 64) - 1, 1 << 64):
            with self.subTest(h=h):
                self.assertFalse(window.run(self.cmd, replace(self.target, hwnd=h), stop)['attempted'])
        self.native.assert_not_called()


if __name__ == '__main__':
    unittest.main()
