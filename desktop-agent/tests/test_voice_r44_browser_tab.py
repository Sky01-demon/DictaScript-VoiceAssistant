"""Synthetic Win32/UIA and clock only. No user profile, browser or input."""
import copy
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser_tab as bt


CURRENT = {'action': 'browser_tab_close', 'site': ''}
BAIDU = dict(CURRENT, site='baidu')
PRIVATE = 'https://news.baidu.com/s?q=私密'
PID = os.getpid() + 10


class Commands(unittest.TestCase):
    def test_only_full_affirmative_commands(self):
        for text in ('关掉这个标签页', '请关闭当前浏览器标签页', '现在，请你把这个标签关掉！',
                     '关闭标签页', '关掉这个页面', '你帮我关掉标签页', '关掉当前网页', '关闭选项卡',
                     '帮我关一下浏览器的当前标签页', '关闭当前的标签页不要关闭整个窗口'):
            self.assertEqual(bt.parse_command(text), CURRENT, text)
            self.assertIs(bt.mentions(text), True)
        for text in ('关掉百度的页面', '现在请你关掉百度的标签页', '将百度网页关闭',
                     '请你帮我关闭 百度 的 标签页。', '现在，关掉百度页面'):
            self.assertEqual(bt.parse_command(text), BAIDU, text)
            self.assertIs(bt.mentions(text), True)

    def test_related_unclear_speech_is_a_guard_not_an_action(self):
        for text in ('关掉标题页', '对的，是关掉这个……标签页', '请关闭百度的标题页', '关掉这个标前页',
                     '关掉那个标签页', '关掉所有标签页', '关闭一个标签页', '关掉几个页面', '关掉百度',
                     '关掉其他标签', '关闭微信的页面', '关掉百度的两个页面', '不要关掉当前标签页',
                     '别关百度的页面', '不需要关这个标签', '不用关闭网页', '能关闭百度的页面吗？',
                     '关掉这个标签页？', '把这个标签页关掉然后打开微信', '关闭这个标签页不要关闭当前页',
                     '怎么关掉百度的页面', '如果我说关掉百度的标签页', '关掉这个标签页' + ' ' * 100):
            self.assertIsNone(bt.parse_command(text), text)
            self.assertIs(bt.mentions(text), True, text)
        for text in ('关闭微信', '关掉声音', '关闭窗口', '新建标签页', '打开百度网页', '刷新页面',
                     '搜索关于百度的信息', None, 3, '', []):
            self.assertIsNone(bt.parse_command(text), text)
            self.assertIs(bt.mentions(text), False, text)


class Node:
    def __init__(self, kind, name=None, *, aid='', cls=''):
        self.ControlTypeName, self.ProcessId = kind + 'Control', PID
        self.rid, self.name = (4, id(self)), name
        self.ClassName, self.AutomationId = cls, aid
        self.IsPassword = self.IsOffscreen = self.HasKeyboardFocus = False
        self.IsEnabled = True
        self.props = {'selectable': True, 'selected': False, 'invokable': True, 'readable': True}
        self.parent, self.nodes, self.reads, self.walks = None, [], 0, 0
        self.GetPattern = mock.Mock(side_effect=AssertionError('Unexpected pattern'))

    def add(self, *args, **kwargs):
        item = Node(*args, **kwargs)
        self.nodes.append(item)
        item.parent = self
        return item

    @property
    def Name(self):
        self.reads += 1
        if self.name is None:
            raise AssertionError('Unexpected Name read')
        return self.name

    def GetRuntimeId(self):
        return self.rid

    def GetPropertyValue(self, prop):
        return self.props[prop]

    def GetFirstChildControl(self):
        self.walks += 1
        return self.nodes[0] if self.nodes else None

    def GetNextSiblingControl(self):
        items = self.parent.nodes
        index = items.index(self) + 1
        return items[index] if index < len(items) else None

    def GetParentControl(self):
        return self.parent


class Browser(unittest.TestCase):
    def setUp(self):
        self.clock = 0
        self.stopped = False
        self.fg, self.order, self.visited = 10, [1, 10, 11], []
        self.pids = {1: os.getpid(), 10: PID, 11: PID + 1, 12: PID + 2, 13: PID + 3}
        self.classes = {1: 'Assistant', 10: 'Chrome_WidgetWin_1', 11: 'Chrome_WidgetWin_1',
                        12: 'Notepad', 13: 'WeixinMainWindow'}
        self.images = {10: 'msedge.exe', 11: 'chrome.exe', 12: 'notepad.exe', 13: 'weixin.exe'}
        user = NS(GetForegroundWindow=lambda: self.fg, IsIconic=lambda h: False,
                  IsWindowVisible=lambda h: True, IsWindowEnabled=lambda h: True, EnumWindows=self.enumerate)
        self.win = NS(user32=user, EnumWindowsProc=lambda f: f, _class_name=self.classes.__getitem__,
                      _window_pid=self.pids.__getitem__, _is_alt_tab_window=lambda h: True, _SKIP_CLASSES=set())
        self.root = Node('Window')
        self.root.NativeWindowHandle = 10
        self.strip = self.root.add('Pane').add('Tab')
        self.tab = self.strip.add('TabItem', '百度 私密')
        self.tab.props['selected'] = True
        self.other = self.strip.add('TabItem')
        self.button = self.tab.add('Button', '关闭标签页')
        self.invoke = mock.Mock(side_effect=self.remove)
        self.pattern = NS(Invoke=self.invoke)
        self.button.GetPattern.side_effect = {'invoke': self.pattern}.__getitem__
        self.toolbar = self.root.add('ToolBar')
        self.address = self.toolbar.add('Edit', aid='addressEditBox')
        self.value = NS(Value=PRIVATE)
        self.address.GetPattern.side_effect = {'value': self.value}.__getitem__
        self.doc = self.root.add('Document', '百度 私密')
        self.doc.add('ToolBar').add('Edit', aid='addressEditBox')
        self.doc.add('Tab').add('TabItem').add('Button', '关闭标签页')
        self.decoy = self.root.add('TitleBar').add('Button', '关闭标签页')
        self.other_button = self.other.add('Button', '关闭标签页')
        self.other_button.GetPattern.side_effect = {'invoke': self.pattern}.__getitem__
        self.lookup = mock.Mock(return_value=self.root)
        props = NS(IsSelectionItemPatternAvailableProperty='selectable', SelectionItemIsSelectedProperty='selected',
                   IsInvokePatternAvailableProperty='invokable', IsValuePatternAvailableProperty='readable')
        auto = NS(ControlFromHandle=self.lookup, PropertyId=props, PatternId=NS(InvokePattern='invoke', ValuePattern='value'))
        self.uia = NS(auto=auto, _run_in_uia_thread=lambda fn, timeout: fn())
        self.backend = self.enterContext(mock.patch.object(bt, '_backend', return_value=(self.win, self.uia)))
        self.image = self.enterContext(mock.patch.object(bt, '_image', side_effect=self.images.__getitem__))
        self.cloaked = self.enterContext(mock.patch.object(bt, '_cloaked', return_value=False))
        self.work = self.enterContext(mock.patch('window_pointer.work_hwnd', return_value=10))
        self.enterContext(mock.patch.object(bt, 'time', monotonic=lambda: self.clock, sleep=self.advance))

    def test_assistant_foreground_requires_independent_agreement(self):
        self.fg = 1
        self.work.return_value = 11
        self.assertEqual(self.bind(refuse=True)['error_code'], 'E_TAB_WINDOW')
        self.button.GetPattern.assert_not_called()

    def enumerate(self, callback, arg):
        for hwnd in self.order:
            self.visited.append(hwnd)
            if not callback(hwnd, arg):
                return False
        return True

    def advance(self, delta):
        self.clock += delta

    def remove(self, waitTime):
        self.strip.nodes.remove(self.tab)
        self.other.props['selected'] = True
        return True

    def bind(self, action=CURRENT, *, refuse=False):
        result = bt.bind_target(action, lambda: self.stopped)
        self.assertEqual(result['ok'], not refuse, result)
        self.assertEqual(set(result), {'ok', 'error_code', 'detail'} if refuse else {'ok', 'target', 'signature'})
        self.assertNotIn('私密', repr(result))
        self.assertNotIn('baidu.com', repr(result))
        return result

    def close(self, token, action=CURRENT, *, ok=False, attempted=False):
        result = bt.run(action, lambda: self.stopped, target=token)
        self.assertEqual(result['ok'], ok, result)
        self.assertEqual(result['verified'], ok, result)
        self.assertEqual(result['attempted'], attempted, result)
        self.assertEqual('error_code' in result, not ok, result)
        self.assertNotIn('私密', repr(result))
        self.assertNotIn('baidu.com', repr(result))
        self.assertLessEqual(self.invoke.call_count, 1)
        return result

    def test_verified_one_shot_no_page_title_omnibox_or_unselected_reads(self):
        token = self.bind()['target']
        self.button.GetPattern.assert_not_called()
        self.close(token, ok=True, attempted=True)
        self.invoke.assert_called_once_with(waitTime=0)
        self.close(token)
        self.assertEqual(self.doc.walks + self.doc.reads + self.tab.reads + self.decoy.reads, 0)
        self.assertEqual(self.other.walks + self.other.reads, 0)
        self.address.GetPattern.assert_not_called()
        self.decoy.GetPattern.assert_not_called()

    def test_signature_bound_to_tab_not_phrasing_or_site_scope(self):
        sig = self.bind()['signature']
        self.assertRegex(sig, '^[0-9a-f]{32}$')
        self.assertEqual(sig, self.bind(BAIDU)['signature'])
        self.tab.props['selected'], self.other.props['selected'] = False, True
        self.assertNotEqual(sig, self.bind()['signature'])

    def test_baidu_only_explicit_address_bar_and_host_boundary(self):
        for value in ('baidu.com', 'www.baidu.com/s?x=1', 'HTTPS://A.B.BAIDU.COM:443/#a', PRIVATE):
            self.value.Value = value
            self.bind(BAIDU)
        self.close(self.bind(BAIDU)['target'], BAIDU, ok=True, attempted=True)
        self.assertEqual(self.address.GetPattern.call_count, 7)  # never read the newly selected tab
        self.assertEqual(self.doc.walks + self.doc.reads + self.tab.reads, 0)

    def test_lookalike_urls_and_untrusted_values_refused_without_disclosure(self):
        for value in ('', None, 'www.baidu.com.evil.invalid', 'notbaidu.com', 'https://user@baidu.com',
                      'https://baidu.com@else.invalid', 'https://evil.invalid/baidu.com', 'data://baidu.com',
                      'file://baidu.com/', 'https://百度.com', 'javascript:baidu.com', 'a..baidu.com',
                      'http://baidu.com\n.evil', 'baidu.com\\@example.org', 'baidu.com is a search',
                      'baidu.com%2f.evil', 'baidu.com:99999', 'https://baıdu.com', 'baidu.com/' + 'a' * 8192):
            with self.subTest(value=str(value)[:50]):
                self.value.Value = value
                result = self.bind(BAIDU, refuse=True)
                self.assertEqual(result['detail'], '请先切回百度标签页，再说关掉这个标签页。')
        self.invoke.assert_not_called()

    def test_typed_focused_hidden_duplicate_or_non_toolbar_edit_is_not_proof(self):
        for prop, value in [('HasKeyboardFocus', True), ('IsPassword', True), ('IsOffscreen', True),
                            ('IsEnabled', False), ('AutomationId', ''), ('ProcessId', PID + 1)]:
            with mock.patch.object(self.address, prop, value):
                self.bind(BAIDU, refuse=True)
        with mock.patch.object(self.toolbar, 'ControlTypeName', 'PaneControl'):
            self.bind(BAIDU, refuse=True)
        self.toolbar.add('Edit', cls='OmniboxViewViews')
        self.bind(BAIDU, refuse=True)
        self.address.GetPattern.assert_not_called()
        self.assertEqual(self.doc.walks, 0)

    def test_wrong_apps_and_browser_spoofs_never_open_a_tree(self):
        for self.fg in (0, 12, 13):
            self.bind(refuse=True)
        self.fg = 10
        for image in ('weixin.exe', 'electron.exe', 'firefox.exe', 'notepad.exe'):
            self.images[10] = image
            self.bind(refuse=True)
        self.images[10] = 'chrome.exe'
        self.cloaked.return_value = True
        self.bind(refuse=True)
        self.lookup.assert_not_called()
        self.assertEqual(self.visited, [])

    def test_assistant_never_searches_behind_first_work_window(self):
        self.fg = 1
        self.order = [1, 13, 10]
        self.bind(BAIDU, refuse=True)
        self.assertEqual(self.visited, [1, 13])
        self.lookup.assert_not_called()
        self.order = [1, 10, 11]
        token = self.bind()['target']
        self.assertNotIn(11, self.visited)
        self.order = [1, 12, 10]
        self.close(token)
        self.lookup.assert_called_once_with(10)
        self.invoke.assert_not_called()

    def test_only_exact_scoped_issued_token_and_strict_action_can_run(self):
        for action in (None, {}, {'action': 'browser_tab_close'}, dict(CURRENT, site=None),
                       dict(CURRENT, action='hotkey'), dict(CURRENT, site='other'), dict(CURRENT, hwnd=10)):
            self.bind(action, refuse=True)
        for forged in (None, {}, object(), bt._Token(), {'hwnd': 10}):
            self.close(forged)
        self.backend.assert_not_called()
        token = self.bind(BAIDU)['target']
        self.close(copy.copy(token), BAIDU)
        self.close(token, CURRENT)
        self.close(token, BAIDU)
        self.invoke.assert_not_called()

    def test_reject_last_ambiguous_unselected_or_unreadable_tabs(self):
        with mock.patch.object(self.strip, 'nodes', [self.tab]):
            self.assertEqual(self.bind(refuse=True)['error_code'], 'E_TAB_LAST')
        for node, prop, value in ((self.tab, 'IsOffscreen', True), (self.tab, 'ProcessId', 0),
                                  (self.other, 'rid', self.tab.rid), (self.other, 'rid', (True,)),
                                  (self.other, 'IsEnabled', False), (self.tab, 'IsPassword', True),
                                  (self.root, 'NativeWindowHandle', 11), (self.root, 'ProcessId', PID + 1)):
            with mock.patch.object(node, prop, value):
                self.bind(refuse=True)
        for node, prop, value in ((self.tab, 'selected', False), (self.other, 'selected', True),
                                  (self.other, 'selected', None), (self.other, 'selectable', False)):
            with mock.patch.dict(node.props, {prop: value}):
                self.bind(refuse=True)
        # A second real strip (TabItem inside another Tab) is still refused,
        # while the current Edge's empty wrapper Tab containers are harmless.
        self.root.add('Tab').add('TabItem')
        self.bind(refuse=True)
        self.invoke.assert_not_called()

    def test_only_unique_direct_invokable_tab_close_button(self):
        for name in ('关闭窗口', '关闭所有标签页', 'Close other tabs', '关闭', '×', '继续', 'Close tab 私密'):
            with mock.patch.object(self.button, 'name', name):
                self.bind(refuse=True)
        for prop, value in [('IsPassword', True), ('IsOffscreen', True), ('ProcessId', PID + 1),
                            ('IsEnabled', False), ('ControlTypeName', 'CustomControl')]:
            with mock.patch.object(self.button, prop, value):
                self.bind(refuse=True)
        with mock.patch.dict(self.button.props, invokable=False):
            self.bind(refuse=True)
        self.tab.add('Button', 'Close tab')
        self.bind(refuse=True)
        self.invoke.assert_not_called()

    def test_nested_edge_tab_wrappers_are_accepted_but_second_strip_still_refused(self):
        # Current Edge: root > Pane > Tab(wrapper) > Pane > Pane > Tab(real)
        #   > Pane > Pane > Pane > TabItem > Button(关闭标签页)
        root = Node('Window')
        root.NativeWindowHandle = 10
        wrapper = root.add('Pane').add('Tab', '标签页栏')
        strip = wrapper.add('Pane').add('Pane').add('Tab')
        first = strip.add('Pane').add('Pane').add('Pane').add('TabItem', 'A')
        first.props['selected'] = True
        first.add('Button', '关闭标签页')
        second = strip.add('Pane').add('Pane').add('Pane').add('TabItem', 'B')
        second.add('Button', '关闭标签页')
        self.lookup.return_value = root
        state, button = bt._scan(self.uia.auto, (10, PID, 'msedge.exe'), '', lambda: None)
        self.assertEqual(len(state.tabs), 2)
        self.assertIsNotNone(button)
        # A TabItem outside the real strip (a second strip) is still refused.
        strip2 = root.add('Tab')
        strip2.add('TabItem', 'C')
        with self.assertRaises(bt._Refuse):
            bt._scan(self.uia.auto, (10, PID, 'msedge.exe'), '', lambda: None)

    def test_window_tab_and_address_changes_after_binding_fail_closed(self):
        for node, prop, value in ((self, 'fg', 11), (self.root, 'rid', (10,)), (self.tab, 'rid', (11,)),
                                  (self.button, 'rid', (12,)), (self.strip, 'rid', (13,)),
                                  (self.address, 'rid', (14,)), (self.value, 'Value', 'other.example'),
                                  (self.strip, 'nodes', [self.tab])):
            with self.subTest(prop=prop):
                token = self.bind(BAIDU)['target']
                with mock.patch.object(node, prop, value):
                    self.close(token, BAIDU)
        self.invoke.assert_not_called()

    def test_recheck_after_pattern_lookup_catches_late_change_before_dispatch(self):
        for node, prop, value in ((self, 'fg', 12), (self.strip, 'nodes', [self.tab]),
                                  (self.tab, 'nodes', []), (self.value, 'Value', 'other.example'),
                                  (self, 'stopped', True), (self, 'clock', 70)):
            with self.subTest(prop=prop), mock.patch.object(node, prop, getattr(node, prop)):
                token = self.bind(BAIDU)['target']
                self.button.GetPattern.side_effect = lambda _: setattr(node, prop, value) or self.pattern
                self.close(token, BAIDU)
                self.invoke.assert_not_called()

    def test_switch_without_removal_is_not_success_and_never_retries(self):
        def switch(waitTime):
            self.tab.props['selected'], self.other.props['selected'] = False, True
            return True
        self.invoke.side_effect = switch
        result = self.close(self.bind()['target'], attempted=True)
        self.assertEqual(result['error_code'], 'E_TAB_UNVERIFIED')
        self.invoke.assert_called_once_with(waitTime=0)

    def test_provider_error_timeout_or_lost_window_after_invoke_is_not_success(self):
        for event in ('exception', 'false', 'timeout', 'window', 'stop', 'wrong-tab'):
            def fail(waitTime):
                if event == 'exception':
                    raise RuntimeError(PRIVATE)
                if event == 'timeout':
                    self.clock += 20
                if event == 'window':
                    self.fg = 12
                if event == 'stop':
                    self.stopped = True
                if event == 'wrong-tab':
                    self.strip.nodes = [self.tab]
                return event != 'false'

            with self.subTest(event=event), mock.patch.object(self.strip, 'nodes', [self.tab, self.other]):
                self.clock, self.fg, self.stopped = 0, 10, False
                self.invoke.reset_mock()
                self.invoke.side_effect = fail
                self.close(self.bind()['target'], attempted=True)
                self.invoke.assert_called_once_with(waitTime=0)

    def test_budget_stop_and_queued_timeout_prevent_dispatch(self):
        self.stopped = True
        self.assertEqual(self.bind(refuse=True)['error_code'], 'E_STOPPED')
        self.backend.assert_not_called()
        self.stopped = False
        with mock.patch.object(bt, '_MAX_NODES', 2):
            self.bind(refuse=True)
        token = self.bind()['target']
        self.lookup.reset_mock()

        def queued(fn, timeout):
            self.late = fn
            raise TimeoutError(PRIVATE)

        self.uia._run_in_uia_thread = queued
        self.assertEqual(self.close(token)['error_code'], 'E_TAB_TIMEOUT')
        self.late()  # deliberately before the deadline, after the caller returned
        self.lookup.assert_not_called()
        self.invoke.assert_not_called()

    def test_timeout_after_dispatch_cannot_forget_attempt(self):
        def timeout_after(fn, timeout):
            fn()
            exc = RuntimeError(PRIVATE)
            exc.code = 'uia_timeout'
            raise exc

        token = self.bind()['target']
        self.uia._run_in_uia_thread = timeout_after
        self.assertEqual(self.close(token, attempted=True)['error_code'], 'E_TAB_TIMEOUT')
        self.invoke.assert_called_once_with(waitTime=0)


if __name__ == '__main__':
    unittest.main()
