"""Only synthetic speech, browser trees, patterns and clocks; no desktop access."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import browser_reviews as reviews
import page_export
import window_pointer
from test_voice_r44_scroll import Node, Windows


NEG = {'action': 'browser_review', 'filter': 'negative'}
ALL = dict(NEG, filter='all')
PRIVATE = '模拟私密内容，绝不回显'


class Commands(unittest.TestCase):
    def test_only_fixed_filters(self):
        for key, texts in {
            'all': ('你现在请你点开查看全部评价', '现在请你点开查看所有的评论', '请你点开查看所有的评论',
                    '请帮我点击全部评论。', '查看全部评价', '点开所有的评价', '点击查看所有评论'),
            'negative': ('点击差评', '点开差评', '现在，请你点击一下当前网页的差评按钮！'),
            'positive': ('点一下好评',), 'neutral': ('选择中评',), 'photos': ('切换到有图',),
            'followup': ('请帮我选中追评选项',),
        }.items():
            for text in texts:
                with self.subTest(text=text):
                    self.assertEqual(reviews.parse_command(text), dict(NEG, filter=key))
                    self.assertIs(reviews.mentions(text), True)

    def test_clarify_negations_questions_feedback_and_compound_requests(self):
        for text in ('不要点击差评', '别点开好评', '没有点击差评', '点击差评吗？', '你怎么没点开查看所有评论',
                     '别查看全部评价', '如果我说点击差评', '点击差评或中评', '点击差评再点好评',
                     '点击“差评”', '点击差评链接', '点击差评提交', '点开评论', '点击差评然后截图', '点击差评' + ' ' * 130):
            with self.subTest(text=text):
                self.assertIsNone(reviews.parse_command(text))
                self.assertIs(reviews.mentions(text), True)

    def test_leave_people_input_and_scrolling_to_their_own_routes(self):
        for text in ('点击差评群', '点击差评君', '点击差评助手', '点击微信里的差评', '在微信点击好评',
                     '请帮我输入点击差评', '打字查看全部评论', '键入差评', 'type 点击差评',
                     '把评论拉到最底下', '查看全部评论并滚到底', '把差评向上翻', '滚到评论区的底部',
                     '写评论', '发表差评', '给他好评', '差评', '评价', None, [], 1, ''):
            with self.subTest(text=text):
                self.assertIsNone(reviews.parse_command(text))
                self.assertIs(reviews.mentions(text), False)


class Browser(unittest.TestCase):
    def setUp(self):
        self.clock, self.stopped = 0, False
        self.win = Windows()
        self.root = Node('Window', self.win.pid[7])
        self.root.NativeWindowHandle = 7
        self.strip = self.root.add('Pane').add('Tab')
        self.tab = self.strip.add('TabItem', selected=True)
        self.other = self.strip.add('TabItem')
        self.bar = self.root.add('ToolBar').add('Edit', value=True)
        self.doc = self.root.add('Document', scroll=False)
        self.body = self.doc.add('Group')
        self.target = self.body.add('TabItem', '差评（23）', invokable=True)
        self.select = NS(IsSelected=False, Select=mock.Mock(side_effect=self.select_item))
        self.invoke = NS(Invoke=mock.Mock(return_value=True))
        self.target.GetPattern.side_effect = {'select': self.select, 'invoke': self.invoke}.__getitem__
        self.lookup = mock.Mock(return_value=self.root)
        props = NS(IsSelectionItemPatternAvailableProperty='selectable', SelectionItemIsSelectedProperty='selected',
                   IsInvokePatternAvailableProperty='invokable', IsTextEditPatternAvailableProperty='editable',
                   IsValuePatternAvailableProperty='value')
        patterns = NS(SelectionItemPattern='select', InvokePattern='invoke')
        auto = NS(ControlFromHandle=self.lookup, PropertyId=props, PatternId=patterns)
        self.uia = NS(auto=auto, _run_in_uia_thread=lambda fn, timeout: fn())
        self.backend = self.enterContext(mock.patch.object(reviews, '_backend', return_value=(self.win, self.uia)))
        self.image = self.enterContext(mock.patch.object(page_export, '_image', return_value='msedge.exe'))
        self.enterContext(mock.patch.object(page_export, '_cloaked', return_value=False))
        self.work = self.enterContext(mock.patch.object(window_pointer, 'work_hwnd', return_value=7))
        self.enterContext(mock.patch.object(reviews, 'time', monotonic=lambda: self.clock))

    def select_item(self, waitTime):
        self.select.IsSelected = self.target.props['selected'] = True
        return True

    def execute(self, action=NEG, *, ok=False, attempted=False):
        self.select.Select.reset_mock()
        self.invoke.Invoke.reset_mock()
        result = reviews.run(action, lambda: self.stopped)
        self.assertEqual((result['ok'], result['verified'], result['attempted']), (ok, ok, attempted), result)
        self.assertEqual('error_code' in result, not ok)
        self.assertNotIn(PRIVATE, str(result))
        self.assertEqual(self.select.Select.call_count + self.invoke.Invoke.call_count, int(attempted))
        self.assertTrue(all(call.args == (7,) for call in self.lookup.call_args_list))
        self.assertFalse(any(n.reads for n in (self.strip, self.tab, self.other, self.bar, self.doc, self.body)))
        self.assertFalse(any(n.walks for n in (self.tab, self.other, self.bar, self.target)))
        return result

    def test_only_exact_names_with_optional_counts_and_prefer_select(self):
        self.body.ControlTypeName, self.body.AriaRole = 'TabControl', 'tablist'
        for label, key in (('差评（23）', 'negative'), ('好评 999+', 'positive'), ('有图(１.２万+)', 'photos'),
                           ('中评', 'neutral'), ('追评10', 'followup'), ('全部评价', 'all'), ('全部评论', 'all'),
                           ('查看全部评价', 'all'), ('查看所有评论', 'all'), ('查看所有的评论', 'all')):
            with self.subTest(label=label):
                self.select.IsSelected = self.target.props['selected'] = False
                self.target.name = label
                result = self.execute(dict(NEG, filter=key), ok=True, attempted=True)
                self.assertIn('选中', result['detail'])
                self.select.Select.assert_called_once_with(waitTime=0)
                self.invoke.Invoke.assert_not_called()
                self.assertGreaterEqual(self.lookup.call_count, 3)

    def test_already_selected_radio_is_not_dispatched(self):
        self.body.AriaRole = 'radiogroup'
        self.target.ControlTypeName, self.target.AriaRole = 'RadioButtonControl', 'radio'
        self.select.IsSelected = self.target.props['selected'] = True
        self.execute(ok=True)

    def test_invoke_only_receipt_is_not_success(self):
        self.target.ControlTypeName, self.target.name = 'ButtonControl', '查看所有评论（23）'
        self.target.props.update(selectable=False)
        result = self.execute(ALL, attempted=True)
        self.invoke.Invoke.assert_called_once_with(waitTime=0)
        self.assertIn('未能核实', result['detail'])
        self.assertIn('不会重试', result['detail'])

    def test_reject_extra_fields_and_stop_before_backend(self):
        for action in (None, [], {}, dict(NEG, action='click'), dict(NEG, filter='差评'), dict(NEG, filter=[]),
                       dict(NEG, filter='delete'), dict(NEG, target=7), dict(NEG, name='差评')):
            self.assertEqual(self.execute(action)['error_code'], 'E_REVIEW_ACTION')
        self.stopped = True
        self.assertTrue(self.execute()['cancelled'])
        self.backend.assert_not_called()

    def test_require_verified_foreground_or_work_window(self):
        self.image.return_value = 'weixin.exe'
        self.execute()
        self.image.return_value = 'chrome.exe'
        self.win.fg, self.win.order = 3, [3, 7, 8]
        self.work.return_value = 8
        self.execute()
        self.lookup.assert_not_called()
        self.work.return_value = 7
        self.execute(ok=True, attempted=True)

    def test_reject_split_document_wrong_tab_and_stale_identity(self):
        for kind in ('Document', 'Tab'):
            with mock.patch.object(self.root, 'nodes', list(self.root.nodes)):
                self.root.add(kind)
                self.execute()
        for node, prop, value in ((self.tab, 'selected', False), (self.other, 'selected', True),
                                  (self.doc, 'editable', True), (self.doc, 'value', True)):
            with mock.patch.dict(node.props, {prop: value}):
                self.execute()
        for node, prop, value in ((self.doc, 'AriaRole', 'textbox'), (self.tab, 'IsOffscreen', True),
                                  (self.target, 'rid', self.doc.rid), (self.target, 'parent', self.doc),
                                  (self.target, 'rid', (True,)), (self.body, 'rid', self.tab.rid)):
            with mock.patch.object(node, prop, value):
                self.execute()
        self.target.GetPattern.assert_not_called()

    def test_never_read_body_form_link_password_hidden_or_permission_controls(self):
        blocked = [self.body.add(kind) for kind in ('Edit', 'Text', 'List', 'Document', 'Hyperlink', 'Window',
                                                     'CheckBox', 'ComboBox', 'MenuItem', 'ToolBar', 'DataGrid')]
        for role in ('form', 'search', 'link', 'password', 'dialog', 'textbox', 'menu', 'alertdialog'):
            node = self.body.add('Group')
            node.AriaRole = role
            blocked.append(node)
        for prop, value in (('IsOffscreen', True), ('IsEnabled', False), ('IsPassword', True), ('ProcessId', 0),
                            ('IsRequiredForForm', True), ('AriaRole', 'link'), ('AriaRole', 'checkbox'),
                            ('AriaProperties', 'aria-hidden=true;'), ('AriaProperties', 'type=submit'),
                            ('AriaProperties', 'permission=camera'), ('AriaProperties', 'haspopup=dialog')):
            node = self.body.add('Button')
            setattr(node, prop, value)
            blocked.append(node)
        blocked.extend((self.body.add('Button', value=True), self.body.add('RadioButton', editable=True)))
        for node in blocked:
            node.add('Button', '差评')
        self.execute(ok=True, attempted=True)
        for node in blocked:
            self.assertEqual((node.reads, node.walks), (0, 0))
            node.GetPattern.assert_not_called()

    def test_reject_inexact_names_and_duplicate_aliases(self):
        for self.target.name in ('', '差评群', '发差评', '授权查看差评', '差评(2)提交', '差评，允许', '差 评',
                                 '差评(2', '差评()', '差评\n', '差评退款', '中评', PRIVATE):
            self.execute()
        self.target.name = '查看全部评价'
        self.body.add('Button', '全部评论', selectable=False, invokable=True)
        self.execute(ALL)
        self.target.GetPattern.assert_not_called()

    def test_uncertain_pattern_never_falls_back(self):
        for data in ({'selectable': None}, {'selectable': 0}, {'selectable': False, 'invokable': 1},
                     {'selectable': False, 'invokable': False}, {'selected': 0}, {'selected': True}):
            with mock.patch.dict(self.target.props, data):
                self.execute()
        self.target.GetPattern.side_effect = RuntimeError(PRIVATE)
        self.execute()

    def test_recheck_after_pattern_lookup_before_dispatch(self):
        for obj, attr, value in ((self.win, 'fg', 8), (self.tab, 'rid', (55,)), (self.doc, 'rid', (66,)),
                                 (self.target, 'rid', (77,)), (self.target, 'name', '差评（24）'),
                                 (self.body, 'nodes', []), (self.body, 'AriaRole', 'form'),
                                 (self.target, 'IsOffscreen', True), (self.target, 'AriaRole', 'link'),
                                 (self, 'stopped', True), (self, 'clock', 25)):
            with self.subTest(attr=attr), mock.patch.object(obj, attr, getattr(obj, attr)):
                self.target.GetPattern.side_effect = lambda _: setattr(obj, attr, value) or self.select
                self.execute()
        self.target.GetPattern.side_effect = lambda _: self.body.add('Button', '差评') and self.select
        self.execute()

    def test_never_retry_after_failure_stale_or_unverified_selection(self):
        for event in ('error', 'false', 'unchanged', 'doc', 'stop', 'timeout'):
            def perform(waitTime):
                if event == 'error':
                    raise RuntimeError(PRIVATE)
                if event == 'doc':
                    self.select_item(waitTime)
                    self.doc.rid = (99,)
                if event == 'stop':
                    self.stopped = True
                if event == 'timeout':
                    self.clock = 15
                return event != 'false'

            with self.subTest(event=event):
                self.select.IsSelected = self.target.props['selected'] = False
                self.select.Select.side_effect = perform
                self.clock, self.stopped = 0, False
                result = self.execute(attempted=True)
                self.assertIn('不会重试', result['detail'])
                self.assertEqual(bool(result.get('cancelled')), event == 'stop')
                self.select.Select.assert_called_once_with(waitTime=0)

    def test_budget_and_late_worker_cannot_dispatch(self):
        with mock.patch.object(reviews, '_MAX_NODES', 1):
            self.execute()
        self.lookup.reset_mock()

        def enqueue(fn, timeout):
            self.late = fn
            raise TimeoutError(PRIVATE)

        self.uia._run_in_uia_thread = enqueue
        self.assertEqual(self.execute()['error_code'], 'E_REVIEW_TIMEOUT')
        self.late()
        self.lookup.assert_not_called()
        self.select.Select.assert_not_called()


if __name__ == '__main__':
    unittest.main()
