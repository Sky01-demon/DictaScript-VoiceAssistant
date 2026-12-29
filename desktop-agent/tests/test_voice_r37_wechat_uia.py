"""Pure fake UIA: no desktop, native libraries, real worker, or account."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wechat_uia as wx


_NAME = '研发 A+[1]群'
_TITLE = 'content_view.top_content_view.title_h_view.left_v_view.title'
_BOX = (80, 120, 320, 190)
_HEADER = (350, 24, 620, 68)


class Node:
    def __init__(self, kind, aid='', box=_BOX, *, title=None, cls=''):
        self.ControlTypeName, self.AutomationId = kind + 'Control', aid
        self.box, self.title, self.ClassName = box, title, cls
        self.ProcessId, self.NativeWindowHandle, self.rid = 7, 0, (1, id(self))
        self.IsOffscreen = self.IsPassword = self.no_walk = False
        self.IsEnabled = True
        self.nodes, self.parent = [], None
        self.patterns = {}
        self.reads = 0

    @property
    def Name(self):
        self.reads += 1
        if self.title is None:
            raise AssertionError('Read outside title region')
        return self.title

    @property
    def BoundingRectangle(self):
        return NS(**dict(zip(('left', 'top', 'right', 'bottom'), self.box)))

    def add(self, child):
        child.parent = self
        self.nodes.append(child)
        return child

    def GetRuntimeId(self):
        return self.rid

    def GetFirstChildControl(self):
        if self.no_walk:
            raise AssertionError('Descended into a protected subtree')
        return self.nodes[0] if self.nodes else None

    def GetNextSiblingControl(self):
        nodes = self.parent.nodes
        n = nodes.index(self) + 1
        return nodes[n] if n < len(nodes) else None

    def GetParentControl(self):
        return self.parent

    def GetPropertyValue(self, prop):
        return prop in self.patterns

    def GetPattern(self, pattern):
        return self.patterns[pattern]


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0
        self.stopped = False
        self.current = True
        self.root = Node('Window', box=(0, 0, 1000, 700))
        self.root.NativeWindowHandle = 10
        self.pane = self.root.add(Node('Pane'))
        self.sessions = self.pane.add(Node('List', 'session_list', (80, 80, 320, 700)))
        self.row = self.sessions.add(Node('ListItem', 'session_item_' + _NAME))
        self.row.no_walk = True
        self.title = self.pane.add(Node('Text', _TITLE, _HEADER, title=''))
        self.pattern = NS(IsSelected=False, Select=mock.Mock(side_effect=self.select),
                          Invoke=mock.Mock(side_effect=self.invoke))
        self.row.patterns = {'select': self.pattern, 'invoke': self.pattern}
        auto = NS(ControlFromHandle=mock.Mock(return_value=self.root), ControlFromPoint=mock.Mock(return_value=self.row),
                  PropertyId=NS(IsSelectionItemPatternAvailableProperty='select', IsInvokePatternAvailableProperty='invoke'),
                  PatternId=NS(SelectionItemPattern='select', InvokePattern='invoke'))
        self.uia = NS(auto=auto, _run_in_uia_thread=lambda fn, timeout: fn())
        self.backend = self.enterContext(mock.patch.object(wx, '_backend', return_value=self.uia))
        self.enterContext(mock.patch.object(wx, 'time', monotonic=lambda: self.clock, sleep=self.advance))

    def advance(self, seconds):
        self.clock += seconds

    def select(self, waitTime):
        self.pattern.IsSelected = True
        return self.invoke(waitTime)

    def invoke(self, waitTime):
        self.title.title = _NAME + ' （123）'
        return True

    def run_ui(self, name=_NAME):
        result = wx.select_session(10, 7, name, lambda: self.current, lambda: self.stopped)
        self.assertEqual(result['method'], 'wechat_uia')
        self.assertEqual(result['ok'], result['verified'])
        self.assertEqual(result['attempted'], self.pattern.Select.called or self.pattern.Invoke.called)
        self.assertEqual('error_code' in result, not result['ok'])
        self.assertNotIn('研发', repr(result))
        self.assertNotIn('私密', repr(result))
        self.assertEqual(self.row.reads, 0)
        self.assertLessEqual(self.pattern.Select.call_count + self.pattern.Invoke.call_count, 1)
        return result

    def refused(self, code=None, attempted=False, **kwargs):
        result = self.run_ui(**kwargs)
        self.assertFalse(result['ok'], result)
        self.assertEqual(result['attempted'], attempted, result)
        self.assertNotIn('fallback_safe', result)
        if code:
            self.assertEqual(result['error_code'], code, result)
        return result

    def test_selects_exact_item_only_and_reads_only_the_title(self):
        self.sessions.add(Node('ListItem', 'session_item_其他会话', title=_NAME))
        for node in [Node('List', 'chat_message_list'), Node('Edit', 'chat_input_field'),
                     Node('Document', _TITLE), Node('Pane', _TITLE, _HEADER, cls='mmui::ContactHeadView')]:
            node.no_walk = True
            self.pane.add(node)
        secret = self.pane.add(Node('Text', _TITLE, _HEADER))
        secret.IsPassword = True
        self.pane.add(Node('Text', _TITLE + '_impostor', (0, 320, 400, 420)))
        self.pane.add(Node('Text', _TITLE, _HEADER, title='聊天记录'))
        self.pane.add(Node('Text', 'not.' + _TITLE, _HEADER))
        self.uia.auto.ControlFromPoint.return_value = self.row.add(Node('Text'))
        self.assertTrue(self.run_ui(_NAME.lower())['verified'])
        self.pattern.Select.assert_called_once_with(waitTime=0)
        self.pattern.Invoke.assert_not_called()
        self.assertGreater(self.title.reads, 0)
        self.assertEqual(secret.reads, 0)

    def test_title_must_be_literal_with_at_most_one_member_count(self):
        for suffix in ['', '(7)', ' （7）', ' (123)', '（9876）']:
            self.assertTrue(wx._title_matches(_NAME.lower() + suffix, _NAME))
        for title in ['前' + _NAME, _NAME + ' ', _NAME + '群', _NAME + '(21）', _NAME + '(1)(2)',
                      _NAME + ' (21)\n', _NAME + '(群主)', _NAME + '…', _NAME + '（7人）', '研发 a+[１]群']:
            self.assertFalse(wx._title_matches(title, _NAME), title)
        self.assertFalse(wx._title_matches('研发', '研发群'))
        self.assertFalse(wx._title_matches('Straße', 'STRASSE'))
        self.assertTrue(wx._title_matches('原名(2) (9)', '原名(2)'))

    def test_no_match_never_uses_preview_or_non_session_rows(self):
        self.row.title = _NAME
        self.row.AutomationId += '备份'
        self.pane.add(Node('List', 'other')).add(Node('ListItem', 'session_item_' + _NAME))
        self.refused('E_WECHAT_NOT_FOUND')

    def test_ambiguous_or_incompletely_readable_rows_never_click(self):
        other = self.sessions.add(Node('ListItem', 'session_item_' + _NAME.lower()))
        self.refused('E_WECHAT_AMBIGUOUS')
        other.AutomationId = ''
        self.refused('E_WECHAT_UIA_PARTIAL')
        self.pane.add(Node('List', 'session_list'))
        self.refused('E_WECHAT_AMBIGUOUS')

    def test_only_unexposed_tree_list_ids_or_patterns_allow_fallback(self):
        self.row.patterns.clear()
        for change in ['patterns', 'ids', 'list', 'tree']:
            if change == 'ids':
                self.row.AutomationId = ''
            if change == 'list':
                self.sessions.AutomationId = 'other'
            if change == 'tree':
                self.uia.auto.ControlFromHandle.return_value = None
            result = self.run_ui()
            self.assertTrue(result.get('fallback_safe'), result)
            self.assertFalse(result['ok'] or result['attempted'])

    def test_only_explicitly_invoke_only_row_invokes(self):
        del self.row.patterns['select']
        self.assertTrue(self.run_ui()['ok'])
        self.pattern.Invoke.assert_called_once_with(waitTime=0)
        self.pattern.Select.assert_not_called()

    def test_unavailable_advertised_selection_does_not_try_invoke(self):
        self.row.patterns['select'] = None
        self.refused('E_WECHAT_UIA')
        self.row.GetPropertyValue = mock.Mock(side_effect=ValueError('私密'))
        self.refused('E_WECHAT_UIA')

    def test_already_selected_requires_title_and_never_redispatches(self):
        self.pattern.IsSelected = True
        self.title.title = _NAME + '备份'
        self.refused('E_WECHAT_UNVERIFIED')
        self.title.title = _NAME
        result = self.run_ui()
        self.assertTrue(result['verified'])
        self.assertFalse(result['attempted'])

    def test_title_mismatch_after_successful_select_is_not_success(self):
        self.title.AutomationId = 'chat_input_field'
        self.pane.add(Node('Text', _TITLE, _HEADER, title=_NAME + ' (其他)'))
        self.refused('E_WECHAT_UNVERIFIED', attempted=True)
        self.assertEqual(self.title.reads, 0)

    def test_conflicting_titles_or_account_name_cannot_prove_success(self):
        self.pattern.IsSelected = True
        self.title.title = _NAME
        self.pane.add(Node('Text', _TITLE, _HEADER, title='其他标题'))
        self.refused('E_WECHAT_UNVERIFIED')
        self.title.ClassName = 'mmui::ContactHeadView'
        self.title.reads = 0
        self.refused('E_WECHAT_UNVERIFIED')
        self.assertEqual(self.title.reads, 0)

    def test_target_or_foreground_lost_before_unavailable_pattern_fallback(self):
        def unavailable(prop):
            self.current = False
            return False
        self.row.GetPropertyValue = unavailable
        self.refused('E_WECHAT_CHANGED')

    def test_select_exception_or_false_receipt_counts_as_attempt(self):
        self.pattern.Select.side_effect = RuntimeError('私密')
        self.refused('E_WECHAT_UIA', attempted=True)
        self.pattern.Select.reset_mock(side_effect=True)
        self.pattern.Select.return_value = False
        self.refused('E_WECHAT_UNVERIFIED', attempted=True)

    def test_wrong_window_pid_disabled_password_clipping_or_occlusion(self):
        for obj, prop, value in [(self.root, 'NativeWindowHandle', 99), (self.root, 'ProcessId', 88),
                                  (self.row, 'IsEnabled', False), (self.row, 'IsPassword', True),
                                  (self.row, 'ProcessId', 8), (self.row, 'IsOffscreen', True),
                                  (self.row, 'box', (90, 30, 300, 170)), (self.sessions, 'IsOffscreen', True),
                                  (self.sessions, 'box', (600, 60, 900, 650))]:
            with self.subTest(prop=prop, value=value), mock.patch.object(obj, prop, value):
                self.refused()
        self.row.patterns.clear()
        self.uia.auto.ControlFromPoint.return_value = Node('Window')
        self.refused('E_WECHAT_OBSCURED')

    def test_recheck_for_moved_recycled_removed_repeated_or_switched_target(self):
        for change in ('position', 'duplicate', 'runtime', 'window', 'removed', 'stop', 'timeout'):
            def mutate(_):
                if change == 'position':
                    self.row.box = (80, 121, 320, 191)
                elif change == 'duplicate':
                    self.sessions.add(Node('ListItem', self.row.AutomationId))
                elif change == 'runtime':
                    self.row.rid = (555,)
                elif change == 'window':
                    self.current = False
                elif change == 'removed':
                    self.sessions.nodes.clear()
                elif change == 'stop':
                    self.stopped = True
                else:
                    self.clock += wx._TIMEOUT + 1
                return self.pattern

            with self.subTest(change=change), mock.patch.object(self.row, 'GetPattern', side_effect=mutate), \
                    mock.patch.object(self.sessions, 'nodes', [self.row]), mock.patch.object(self.row, 'rid', (1, 2)), \
                    mock.patch.object(self.row, 'box', _BOX):
                self.clock, self.current, self.stopped = 0, True, False
                self.assertEqual(self.refused().get('cancelled', False), change == 'stop')

    def test_cancel_before_entry_or_after_dispatch(self):
        self.stopped = True
        self.assertTrue(self.refused('E_STOPPED')['cancelled'])
        self.backend.assert_not_called()
        self.stopped = False
        self.pattern.Select.side_effect = lambda **kw: setattr(self, 'stopped', True) or True
        self.assertTrue(self.refused('E_STOPPED', attempted=True)['cancelled'])

    def test_timed_out_queued_callback_cannot_even_open_tree(self):
        def queued(fn, timeout):
            self.late = fn
            raise TimeoutError('私密')
        self.uia._run_in_uia_thread = queued
        self.refused('E_WECHAT_UIA_TIMEOUT')
        self.late()  # deliberately before the nominal deadline
        self.uia.auto.ControlFromHandle.assert_not_called()
        self.pattern.Select.assert_not_called()

    def test_timeout_after_dispatch_cannot_lose_attempted_flag(self):
        def late(fn, timeout):
            fn()
            exc = RuntimeError('私密')
            exc.code = 'uia_timeout'
            raise exc
        self.uia._run_in_uia_thread = late
        self.refused('E_WECHAT_UIA_TIMEOUT', attempted=True)


if __name__ == '__main__':
    unittest.main()
