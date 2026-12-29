"""Synthetic trees, Win32 state, patterns and clock. No desktop access."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser_scroll as scroll
import page_export
import window_pointer
from test_voice_r33_export import Windows


PAGE = {'action': 'browser_scroll_end', 'scope': 'page', 'edge': 'bottom'}
COMMENTS = dict(PAGE, scope='comments')
PRIVATE = '模拟私密内容，绝不能回显'


class Commands(unittest.TestCase):
    def test_spoken_restarts_mean_one_comments_action(self):
        for text in ('可以，现在请你把我把这个评论拉到最底下，让我看一下最后的',
                     '不是，能不能帮我把这个评论拉到最底下，帮我一直往下滚滚到最低',
                     '我让你继续滚，把这个评论滚到底部', '评论往下拉到底',
                     '请把评论区一次性拉到底部！', '把评论一直往下滚，滚到最低。',
                     '现在请你把这个评论区滚动到最下面', '滚到评论区的底部',
                     '你能不能帮我把这个评论往下拉到头啊？', '请帮我把当前网页的评论区滚到底'):
            with self.subTest(text=text):
                self.assertEqual(scroll.parse_command(text), COMMENTS)
                self.assertIs(scroll.mentions(text), True)

    def test_top_bottom_and_direction_bound_to_scope(self):
        for action, texts in (
            (PAGE, ('滚到底', '滚动到底部。', '把当前网页拉到最底下', '往下滚到头',
                    '请一次性滑到最下方', '把这个页面直接翻到页底', '一直 往下 滚滚到最低！')),
            (dict(PAGE, edge='top'), ('拉到最上面', '回到顶部', '滚到网页开头', '请往上滚到头', '一次性拉到顶')),
            (dict(COMMENTS, edge='top'), ('把评论拉到最上面', '评论区往上滚到顶', '滚动到这个评论列表的顶端')),
        ):
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(scroll.parse_command(text), action)
                    self.assertIs(scroll.mentions(text), True)

    def test_feedback_partial_negated_and_mixed_instructions_are_local_clarifications(self):
        for text in ('你能不能一次性拉到头啊', '你不能一次性滚到我想要的地方吗', '一次性拉到头',
                     '一直往下滚', '怎么只滚了三格', '你刚才没拉到底', '又没拉到头', '不是滚到底',
                     '请不要把这个评论滚到底', '别再往下拉', '不能滚到顶部', '不用往上翻', '别滚',
                     '你没有滚到最底下', '还没到最底下', '别帮我把评论拉到最底下', '你滚到哪儿了',
                     '继续滚', '滚一格', '滚动3格', '拉一下', '滑一下', '你为什么一直往下滚',
                     '评论往下滚三格', '把这个评论拉到那儿', '滚到想要的地方', '这个评论怎么没拉动',
                     '往上滚到最底下', '往下拉到顶部', '把页面滚到评论区底部', '拉到头再滚到底',
                     '把评论滚到顶部，帮我一直往下滚滚到最低', '不要先滚到顶再滚到底',
                     '把百度这个页面拉到底', '把所有窗口都滚到底', '把另外一个标签页往下滚到底',
                     '把微信评论拉到最底下', '把网页滚到底然后截图', '如果我说滚到底', '滚到底？',
                     '你刚刚是不是把评论滚到底了', '我想问问能不能滚到底', '滚到底' + ' ' * 160):
            with self.subTest(text=text):
                self.assertIsNone(scroll.parse_command(text))
                self.assertIs(scroll.mentions(text), True)

    def test_regular_steps_and_unrelated_commands_do_not_become_edges(self):
        for text in ('向下滚动', '向下滚动 3 格', '向上滚动三格', '鼠标滚轮往上滚动十行',
                     '向左滚动 4 次', '继续往下滑', '多拉一点慢慢滚动', '向上翻', '往下滑一点',
                     '现在请你帮我继续往下滑吧', 'scroll down 2', '打开网页', '拉大窗口', '翻译',
                     '写评论', '查看评论', '关掉当前标签页', '请帮我输入滚到底', '打字把评论拉到最底下',
                     None, [], 3, ''):
            with self.subTest(text=text):
                self.assertIsNone(scroll.parse_command(text))
                self.assertIs(scroll.mentions(text), False)


class Node:
    def __init__(self, kind, pid, name=None):
        self.ControlTypeName = kind + 'Control'
        self.ProcessId = pid
        self.rid = (5, id(self))
        self.IsPassword = self.IsOffscreen = False
        self.IsEnabled = True
        self.AriaRole = ''
        self.props = dict(selected=False, selectable=True, scroll=False, editable=False, value=False)
        self.name, self.reads, self.walks = name, 0, 0
        self.parent, self.nodes = None, []
        self.GetPattern = mock.Mock(side_effect=AssertionError('unexpected pattern'))

    def add(self, kind, name=None, **props):
        child = Node(kind, self.ProcessId, name)
        child.props.update(props)
        self.nodes.append(child)
        child.parent = self
        return child

    @property
    def Name(self):
        self.reads += 1
        if self.name is None:
            raise AssertionError('unexpected Name read')
        return self.name

    def GetRuntimeId(self):
        return self.rid

    def GetPropertyValue(self, key):
        return self.props[key]

    def GetParentControl(self):
        return self.parent

    def GetFirstChildControl(self):
        self.walks += 1
        return self.nodes[0] if self.nodes else None

    def GetNextSiblingControl(self):
        siblings = self.parent.nodes
        index = siblings.index(self) + 1
        return siblings[index] if index < len(siblings) else None


class Browser(unittest.TestCase):
    def setUp(self):
        self.win = Windows()
        self.clock = 0
        self.stopped = False
        self.root = Node('Window', self.win.pid[7])
        self.root.NativeWindowHandle = 7
        self.strip = self.root.add('Pane').add('Tab')
        self.tab = self.strip.add('TabItem', selected=True)
        self.other = self.strip.add('TabItem')
        self.bar = self.root.add('ToolBar').add('Edit', value=True)
        self.doc = self.root.add('Document', scroll=True)
        self.body = self.doc.add('Group')
        self.comments = self.body.add('Pane', '评论区', scroll=True)
        self.page_pattern = self.pattern(self.doc)
        self.comment_pattern = self.pattern(self.comments)
        self.lookup = mock.Mock(return_value=self.root)
        props = NS(IsSelectionItemPatternAvailableProperty='selectable', SelectionItemIsSelectedProperty='selected',
                   IsScrollPatternAvailableProperty='scroll', IsTextEditPatternAvailableProperty='editable',
                   IsValuePatternAvailableProperty='value')
        auto = NS(ControlFromHandle=self.lookup, PropertyId=props, PatternId=NS(ScrollPattern='scroll'))
        self.uia = NS(auto=auto, _run_in_uia_thread=lambda fn, timeout: fn())
        self.backend = self.enterContext(mock.patch.object(scroll, '_backend', return_value=(self.win, self.uia)))
        self.image = self.enterContext(mock.patch.object(page_export, '_image', return_value='msedge.exe'))
        self.cloaked = self.enterContext(mock.patch.object(page_export, '_cloaked', return_value=False))
        self.work = self.enterContext(mock.patch.object(window_pointer, 'work_hwnd', return_value=7))
        self.enterContext(mock.patch.object(scroll, 'time', monotonic=lambda: self.clock))

    @staticmethod
    def pattern(node):
        p = NS(VerticallyScrollable=True, VerticalScrollPercent=36.4)

        def setter(horizontal, vertical, waitTime):
            p.VerticalScrollPercent = vertical
            return True

        p.SetScrollPercent = mock.Mock(side_effect=setter)
        node.GetPattern.side_effect = {'scroll': p}.__getitem__
        return p

    def execute(self, action=COMMENTS, *, ok=False, attempted=False):
        result = scroll.run(action, lambda: self.stopped)
        self.assertEqual((result['ok'], result['verified'], result['attempted']), (ok, ok, attempted), result)
        self.assertEqual('error_code' in result, not ok)
        self.assertNotIn(PRIVATE, str(result))
        self.assertEqual(self.tab.reads + self.other.reads + self.bar.reads + self.doc.reads + self.body.reads, 0)
        self.assertEqual(self.tab.walks + self.other.walks + self.bar.walks, 0)
        self.assertTrue(all(call.args == (7,) for call in self.lookup.call_args_list))
        self.assertEqual(self.comment_pattern.SetScrollPercent.call_count + self.page_pattern.SetScrollPercent.call_count,
                         int(attempted))
        return result

    def test_page_never_descends_into_body_and_uses_vertical_only(self):
        result = self.execute(PAGE, ok=True, attempted=True)
        self.page_pattern.SetScrollPercent.assert_called_once_with(-1.0, 100.0, waitTime=0)
        self.assertEqual((self.doc.walks, self.comments.reads), (0, 0))
        self.assertIn('当前已加载', result['detail'])
        self.assertIn('动态加载', result['detail'])
        self.assertIn('网页', result['detail'])
        self.assertGreaterEqual(self.lookup.call_count, 3)
        self.work.assert_not_called()

    def test_comments_top_only_named_container_never_contents(self):
        hidden = [self.body.add(kind, scroll=True) for kind in (
            'List', 'ListItem', 'Edit', 'Text', 'Button', 'Document', 'DataGrid', 'Tree', 'Window', 'Tab')]
        hidden.extend([self.comments.add('List', scroll=True), self.comments.add('Text', scroll=True),
                       self.doc.add('Group', value=True, scroll=True), self.doc.add('Pane', editable=True, scroll=True)])
        for role in ('list', 'listbox', 'textbox', 'form', 'search', 'button', 'dialog', 'password', 'option'):
            node = self.body.add('Group', scroll=True)
            node.AriaRole = role
            hidden.append(node)
        for prop, value in (('IsOffscreen', True), ('IsPassword', True), ('IsEnabled', False), ('ProcessId', 0)):
            node = self.body.add('Custom', scroll=True)
            setattr(node, prop, value)
            hidden.append(node)
        result = self.execute(dict(COMMENTS, edge='top'), ok=True, attempted=True)
        self.comment_pattern.SetScrollPercent.assert_called_once_with(-1.0, 0.0, waitTime=0)
        self.assertIn('评论区', result['detail'])
        self.assertIn('顶部', result['detail'])
        self.doc.GetPattern.assert_not_called()
        for node in hidden:
            node.GetPattern.assert_not_called()
            self.assertEqual((node.reads, node.walks), (0, 0))

    def test_already_at_edge_is_verified_without_dispatch(self):
        self.comment_pattern.VerticalScrollPercent = 100
        self.execute(ok=True)
        self.assertGreaterEqual(self.lookup.call_count, 2)

    def test_strict_action_and_stop_before_backend(self):
        for action in (None, [], {}, dict(PAGE, action='scroll'), dict(PAGE, scope=['page']),
                       dict(PAGE, scope='list'), dict(PAGE, edge='left'), dict(PAGE, hwnd=7),
                       dict(COMMENTS, amount=10), {'action': 'browser_scroll_end', 'edge': 'bottom'}):
            self.assertEqual(self.execute(action)['error_code'], 'E_SCROLL_ACTION')
        self.stopped = True
        self.assertTrue(self.execute()['cancelled'])
        self.backend.assert_not_called()

    def test_untrusted_apps_spoofed_browser_and_hidden_windows_never_open_uia(self):
        for self.win.fg in (0, 12):
            self.execute()
        self.win.fg = 7
        for self.image.return_value in ('electron.exe', 'weixin.exe', 'firefox.exe', ''):
            self.execute()
        self.image.return_value = 'chrome.exe'
        self.cloaked.return_value = True
        self.execute()
        self.cloaked.return_value = False
        self.win.minimized.add(7)
        self.execute()
        self.lookup.assert_not_called()

    def test_assistant_requires_nearest_work_window_and_no_title_guess(self):
        self.win.fg = 3
        self.win.order = [3, 12, 7]
        self.execute()
        self.win.order = [3, 7, 8]
        for self.work.return_value in (8, 0, '7', None):
            self.execute()
        self.lookup.assert_not_called()
        self.work.return_value = 7
        self.execute(ok=True, attempted=True)
        self.comment_pattern.SetScrollPercent.assert_called_once_with(-1.0, 100.0, waitTime=0)
        self.assertGreaterEqual(self.work.call_count, 4)

    def test_reject_wrong_ambiguous_hidden_or_editable_document_and_tab(self):
        for node, prop, value in ((self.root, 'NativeWindowHandle', 8), (self.root, 'ProcessId', self.win.pid[8]),
                                  (self.tab, 'IsOffscreen', True), (self.doc, 'IsPassword', True),
                                  (self.doc, 'IsEnabled', False), (self.doc, 'AriaRole', 'textbox'),
                                  (self.strip, 'rid', self.doc.rid), (self.tab, 'rid', (True,)),
                                  (self.doc, 'rid', ()), (self.comments, 'rid', self.doc.rid)):
            with self.subTest(prop=prop), mock.patch.object(node, prop, value):
                self.execute()
        for node, prop, value in ((self.tab, 'selected', False), (self.other, 'selected', True),
                                  (self.tab, 'selected', 1), (self.tab, 'selectable', False),
                                  (self.doc, 'editable', True), (self.doc, 'value', True)):
            with mock.patch.dict(node.props, {prop: value}):
                self.execute(PAGE)
        for kind in ('Document', 'Tab'):
            with mock.patch.object(self.root, 'nodes', list(self.root.nodes)):
                self.root.add(kind)
                self.execute()
        self.doc.GetPattern.assert_not_called()
        self.comments.GetPattern.assert_not_called()

    def test_comment_label_must_be_unambiguous_scrollable_and_exact(self):
        for self.comments.name in ('', '发表评论', '我的评论草稿', '评论区 私密', '热门推荐', PRIVATE):
            self.execute()
        self.comments.name = '评论'
        with mock.patch.dict(self.comments.props, scroll=False):
            self.execute()
        self.body.add('Custom', '评论列表', scroll=True)
        self.execute()
        self.doc.GetPattern.assert_not_called()
        self.comments.GetPattern.assert_not_called()

    def test_absent_invalid_or_horizontal_only_patterns_are_not_scrollable(self):
        with mock.patch.object(self.comments.GetPattern, 'side_effect', lambda _: None):
            self.execute()
        with mock.patch.object(self.comment_pattern, 'VerticallyScrollable', False):
            self.execute()
        for value in (float('nan'), float('inf'), True, None, -1, 100.0001, '30'):
            with mock.patch.object(self.comment_pattern, 'VerticalScrollPercent', value):
                self.execute()

    def test_revalidate_after_pattern_lookup_before_the_only_dispatch(self):
        self.win.fg, self.win.order = 3, [3, 7, 8]
        for obj, prop, value in ((self.win, 'fg', 7), (self.win, 'order', [3, 8, 7]), (self.work, 'return_value', 0),
                                 (self.root, 'rid', (10,)), (self.tab, 'rid', (11,)), (self.strip, 'rid', (12,)),
                                 (self.doc, 'rid', (13,)), (self.comments, 'rid', (14,)), (self.body, 'nodes', []),
                                 (self.tab, 'props', dict(self.tab.props, selected=False)),
                                 (self.comments, 'name', '其他内容'), (self.comments, 'IsOffscreen', True),
                                 (self, 'stopped', True), (self, 'clock', 100)):
            with self.subTest(prop=prop), mock.patch.object(obj, prop, getattr(obj, prop)):
                self.comments.GetPattern.side_effect = lambda _: setattr(obj, prop, value) or self.comment_pattern
                self.execute()

    def test_detached_pattern_unstable_percent_or_target_change_never_retries(self):
        for event in ('exception', 'failure', 'unchanged', 'partial', 'dynamic', 'window', 'tab', 'doc',
                      'comments', 'stale', 'stop', 'timeout'):
            def perform(horizontal, vertical, waitTime):
                if event == 'exception':
                    raise RuntimeError(PRIVATE)
                if event == 'failure':
                    return False
                if event == 'unchanged':
                    return True
                self.comment_pattern.VerticalScrollPercent = vertical if event != 'partial' else 99.99
                if event == 'dynamic':
                    self.comment_pattern.VerticalScrollPercent = 80.5
                if event == 'window':
                    self.win.fg = 8
                if event == 'tab':
                    self.tab.props['selected'], self.other.props['selected'] = False, True
                if event in ('doc', 'comments'):
                    getattr(self, event).rid = (1, 88)
                if event == 'stale':
                    self.comments.GetPattern.side_effect = lambda _: NS(VerticallyScrollable=True, VerticalScrollPercent=8)
                if event == 'stop':
                    self.stopped = True
                if event == 'timeout':
                    self.clock += 30
                return True

            with self.subTest(event=event), mock.patch.object(self.win, 'fg', 7), mock.patch.dict(self.tab.props), \
                    mock.patch.dict(self.other.props), mock.patch.object(self.doc, 'rid', self.doc.rid), \
                    mock.patch.object(self.comments, 'rid', self.comments.rid):
                self.clock, self.stopped = 0, False
                self.comment_pattern = self.pattern(self.comments)
                self.comment_pattern.SetScrollPercent.side_effect = perform
                self.execute(attempted=True)
                self.comment_pattern.SetScrollPercent.assert_called_once_with(-1.0, 100.0, waitTime=0)

    def test_bounded_walk_and_expired_queued_work_cannot_dispatch(self):
        with mock.patch.object(scroll, '_MAX_NODES', 3):
            self.execute()
        self.lookup.reset_mock()

        def enqueue(fn, timeout):
            self.late = fn
            raise TimeoutError(PRIVATE)

        self.uia._run_in_uia_thread = enqueue
        self.assertEqual(self.execute()['error_code'], 'E_SCROLL_TIMEOUT')
        self.late()
        self.lookup.assert_not_called()
        self.comment_pattern.SetScrollPercent.assert_not_called()

    def test_timeout_after_dispatch_preserves_attempted(self):
        def timeout_after(fn, timeout):
            fn()
            exc = RuntimeError(PRIVATE)
            exc.code = 'uia_timeout'
            raise exc

        self.uia._run_in_uia_thread = timeout_after
        self.assertEqual(self.execute(attempted=True)['error_code'], 'E_SCROLL_TIMEOUT')


if __name__ == '__main__':
    unittest.main()
