"""Synthetic UIA, foreground, clock and policy only. No browser or input."""
import copy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import page_export
import product_catalog as catalog
from test_voice_r44_scroll import Node, Windows


SOURCE = 'https://shop.example/list?q=私密'
BASE = 'https://shop.example/product/'
PRIVATE = 'https://else.example/私密'


class Browser(unittest.TestCase):
    def setUp(self):
        self.clock, self.stopped, self.worker = 0, False, False
        self.win = Windows()
        self.root = Node('Window', self.win.pid[7])
        self.root.NativeWindowHandle = 7
        self.strip = self.root.add('Pane').add('Tab')
        self.tab = self.strip.add('TabItem', selected=True)
        self.other = self.strip.add('TabItem')
        self.toolbar = self.root.add('ToolBar')
        self.bar = self.address(self.toolbar)
        self.doc = self.root.add('Document', url=SOURCE)
        self.body = self.doc.add('Group').add('List').add('ListItem')
        self.first = self.link(BASE + 'a')
        props = NS(IsSelectionItemPatternAvailableProperty='selectable', SelectionItemIsSelectedProperty='selected',
                   IsTextEditPatternAvailableProperty='editable', IsValuePatternAvailableProperty='value',
                   IsLegacyIAccessiblePatternAvailableProperty='legacy', ValueValueProperty='url')
        self.lookup = mock.Mock(side_effect=self.open_root)
        patterns = NS(ValuePattern='value', LegacyIAccessiblePattern='legacy')
        auto = NS(PropertyId=props, PatternId=patterns, ControlFromHandle=self.lookup)
        self.uia = NS(auto=auto, _run_in_uia_thread=self.run_sta)
        self.backend = self.enterContext(mock.patch.object(catalog, '_backend', return_value=(self.win, self.uia)))
        self.image = self.enterContext(mock.patch.object(page_export, '_image', return_value='msedge.exe'))
        self.enterContext(mock.patch.object(page_export, '_cloaked', return_value=False))
        self.work = self.enterContext(mock.patch('window_pointer.work_hwnd', return_value=7))
        self.enterContext(mock.patch.object(catalog, 'time', monotonic=lambda: self.clock))
        self.policy = self.enterContext(mock.patch.object(catalog, 'normalize', side_effect=self.normalize))

    def open_root(self, hwnd):
        self.assertTrue(self.worker)
        self.assertEqual(hwnd, 7)
        return self.root

    def run_sta(self, fn, timeout):
        self.assertTrue(0 < timeout <= catalog._TIMEOUT)
        self.worker = True
        try:
            return fn()
        finally:
            self.worker = False

    def normalize(self, source, href):
        self.assertTrue(self.worker)
        return href.split('?')[0] if href.startswith(BASE) else None

    @staticmethod
    def address(parent):
        bar = parent.add('Edit', value=True)
        bar.AutomationId, bar.ClassName, bar.HasKeyboardFocus = 'addressEditBox', '', False
        bar.pattern = NS(Value=SOURCE)
        bar.GetPattern.side_effect = {'value': bar.pattern}.__getitem__
        return bar

    def link(self, href, *, legacy=False):
        node = self.body.add('Hyperlink', value=not legacy, legacy=legacy)
        node.pattern = NS(Value=href)
        node.GetPattern.side_effect = {('legacy' if legacy else 'value'): node.pattern}.__getitem__
        return node

    def scan(self, limit=3, expected=None, *, fail=False):
        result = catalog.scan(limit, lambda: self.stopped, expected=expected)
        self.assertIs(result['ok'], not fail, result)
        self.assertNotIn('私密', repr(result))
        if fail:
            self.assertEqual(set(result), {'ok', 'error_code', 'detail'})
            self.assertNotIn('https', repr(result))
            self.assertEqual(result['detail'], catalog._ERRORS[result['error_code']])
        else:
            self.assertEqual(set(result), {'ok', 'target', 'urls', 'more'})
            self.assertIs(type(result['urls']), tuple)
            self.assertIs(type(result['more']), bool)
            self.assertNotIn('https', repr(result['target']))
        for node in (self.root, self.tab, self.other, self.bar, self.body, self.doc, self.first):
            self.assertEqual(node.reads, 0)
        return result

    def test_normalize_dedupe_limit_and_legacy_without_body_or_input(self):
        self.link(BASE + 'a?ref=私密')
        self.link(PRIVATE)
        self.link('')
        self.link(None)
        second = self.link(BASE + 'b', legacy=True)
        self.link(BASE + 'c')
        result = self.scan(2)
        self.assertEqual(result['urls'], (BASE + 'a', BASE + 'b'))
        self.assertIs(result['more'], True)
        self.assertEqual(self.policy.call_args_list, [mock.call(SOURCE, url) for url in
                         (BASE + 'a', BASE + 'a?ref=私密', PRIVATE, BASE + 'b', BASE + 'c')])
        second.GetPattern.assert_called_once_with('legacy')
        self.assertIs(self.scan(3)['more'], False)
        self.assertEqual(self.scan(10)['urls'], (BASE + 'a', BASE + 'b', BASE + 'c'))
        self.doc.GetPattern.assert_not_called()
        self.assertFalse(any(n.walks for n in (self.first, self.tab, self.other, self.bar, second)))

    def test_no_links_or_bad_values_never_return_partial_data(self):
        for href in ('', None, False, PRIVATE, 'x' * 4097):
            self.first.pattern.Value = href
            self.assertEqual(self.scan(fail=True)['error_code'], 'E_CATALOG_EMPTY')
        self.first.GetPattern.side_effect = RuntimeError(PRIVATE)
        self.assertEqual(self.scan(fail=True)['error_code'], 'E_CATALOG_UIA')

    def test_reusable_identity_only_token_and_full_undisplayed_order(self):
        b, c = self.link(BASE + 'b'), self.link(BASE + 'c')
        token = self.scan(1)['target']
        self.assertNotIn('https', repr(catalog._tokens[token]))
        self.assertIs(self.scan(1, token)['target'], token)
        self.link(BASE + 'a?ref=私密')
        self.assertIs(self.scan(1, token)['target'], token)
        for order in ([self.first, c, b], [self.first, b], [b, self.first, c]):
            with mock.patch.object(self.body, 'nodes', order):
                self.assertEqual(self.scan(1, token, fail=True)['error_code'], 'E_CATALOG_CHANGED')
        with mock.patch.object(c.pattern, 'Value', BASE + 'd'):
            self.scan(1, token, fail=True)
        self.backend.reset_mock()
        self.scan(2, token, fail=True)
        for forged in (copy.copy(token), {}, [], 1, object()):
            self.scan(1, forged, fail=True)
        self.backend.assert_not_called()

    def test_limit_and_early_stop_before_backend(self):
        for limit in (True, False, -1, 0, 11, 1.0, '2', None, []):
            self.assertEqual(self.scan(limit, fail=True)['error_code'], 'E_CATALOG_LIMIT')
        self.stopped = True
        self.assertEqual(self.scan(fail=True)['error_code'], 'E_STOPPED')
        self.backend.assert_not_called()

    def test_only_verified_browser_and_nearest_work_window(self):
        self.image.return_value = 'other.exe'
        self.scan(fail=True)
        self.image.return_value = 'chrome.exe'
        self.win.fg = 3
        self.work.return_value = 8
        self.scan(fail=True)
        self.lookup.assert_not_called()
        self.work.return_value = 7
        self.scan()

    def test_never_touch_excluded_subtrees_or_fake_toolbar(self):
        excluded = [self.body.add(kind) for kind in ('Text', 'Edit', 'Button', 'Document', 'Window',
                                                      'ToolBar', 'ComboBox', 'Tab', 'Menu', 'CheckBox')]
        excluded.append(self.address(self.doc.add('ToolBar')))
        for role in ('form', 'dialog', 'search', 'textbox', 'button', 'listbox', 'password', 'link form'):
            for kind in ('Group', 'Hyperlink'):
                n = self.body.add(kind)
                n.AriaRole = role
                excluded.append(n)
        for attr, value in (('IsPassword', True), ('IsOffscreen', True), ('ProcessId', -1), ('IsEnabled', False),
                            ('AriaProperties', 'aria-hidden=true;'), ('AriaProperties', 'contenteditable=true'),
                            ('IsRequiredForForm', True)):
            for kind in ('Group', 'Hyperlink'):
                n = self.body.add(kind)
                setattr(n, attr, value)
                excluded.append(n)
        excluded.extend([self.body.add('Pane', value=True), self.body.add('Hyperlink', editable=True)])
        for n in excluded:
            n.add('Hyperlink', value=True)
        self.scan()
        self.policy.assert_called_once_with(SOURCE, BASE + 'a')
        for n in excluded:
            n.GetPattern.assert_not_called()
            self.assertEqual((n.reads, n.walks), (0, 0))

    def test_refuse_ambiguous_tab_document_and_address_before_value(self):
        for obj, name, value in ((self.bar, 'HasKeyboardFocus', True), (self.bar, 'IsOffscreen', True),
                                 (self.bar, 'AutomationId', ''), (self.bar, 'IsPassword', True),
                                 (self.toolbar, 'ControlTypeName', 'PaneControl'), (self.doc, 'AriaRole', 'form'),
                                 (self.doc, 'AriaProperties', 'hidden=true'), (self.bar, 'rid', self.doc.rid)):
            with mock.patch.object(obj, name, value, create=True):
                self.scan(fail=True)
        for node, prop in ((self.doc, 'value'), (self.doc, 'editable'), (self.other, 'selected')):
            with mock.patch.dict(node.props, {prop: True}):
                self.scan(fail=True)
        with mock.patch.object(self.root, 'nodes', list(self.root.nodes)):
            self.root.add('Document')
            self.scan(fail=True)
        self.address(self.toolbar)
        self.scan(fail=True)
        self.bar.GetPattern.assert_not_called()
        self.first.GetPattern.assert_not_called()

    def test_no_inferred_https_or_legacy_document_fallback(self):
        for source in ('', PRIVATE + '\n', 'http://shop.example/', 'https://user@shop.example/',
                       'javascript:shop.example', '//shop.example/', 'shop.example:444', 'shop.example\\a'):
            self.bar.pattern.Value = source
            self.scan(fail=True)
        self.bar.pattern.Value = 'SHOP.EXAMPLE/list'
        for value in (None, '', 'shop.example/', 'http://shop.example/', 'https://shop.example.evil/',
                      'https://shop.example:444', 'https://shop.example@else.example/'):
            self.doc.props['url'] = value
            self.scan(fail=True)
        self.policy.assert_not_called()
        self.first.GetPattern.assert_not_called()
        self.doc.props['url'] = SOURCE
        self.scan()
        self.policy.assert_called_once_with(SOURCE, BASE + 'a')
        self.doc.GetPattern.assert_not_called()

    def test_read_only_browser_url_requires_a_true_read_only_property(self):
        self.uia.auto.PropertyId.ValueIsReadOnlyProperty='readonly'
        self.bar.pattern.Value='shop.example/list'
        self.doc.props.update(value=True,readonly=True)
        self.scan()
        for readonly in (None,False,1):
            self.doc.props['readonly']=readonly
            self.scan(fail=True)
        self.doc.props.update(readonly=True,editable=True)
        self.scan(fail=True)
        self.doc.GetPattern.assert_not_called()

    def test_pin_window_pid_and_every_browser_identity_before_reading_again(self):
        token = self.scan()['target']
        self.first.GetPattern.reset_mock()
        for obj, attr, value in ((self.win, 'fg', 8), (self.root, 'rid', (1,)), (self.strip, 'rid', (2,)),
                                 (self.tab, 'rid', (3,)), (self.doc, 'rid', (4,)), (self.bar, 'rid', (5,)),
                                 (self.bar.pattern, 'Value', SOURCE + 'changed')):
            with mock.patch.object(obj, attr, value):
                self.scan(expected=token, fail=True)
        with mock.patch.dict(self.win.pid, {7: 1234567}):
            self.scan(expected=token, fail=True)
        self.first.GetPattern.assert_not_called()

    def test_interrupt_between_pattern_lookup_and_value_never_reads_or_continues(self):
        following = self.link(BASE + 'b')
        for obj, attr, value in ((self.win, 'fg', 8), (self, 'stopped', True), (self, 'clock', 99),
                                 (self.bar, 'HasKeyboardFocus', True),
                                 (self.body, 'AriaRole', 'form'), (self.first, 'IsOffscreen', True),
                                 (self.doc, 'rid', (88,)), (self.tab, 'rid', (91,)), (self.first, 'parent', self.doc)):
            with self.subTest(attr=attr), mock.patch.object(obj, attr, getattr(obj, attr)):
                value_read = mock.PropertyMock(return_value=PRIVATE)
                pattern = type('Pattern', (), {'Value': value_read})()
                self.first.GetPattern.side_effect = lambda _: setattr(obj, attr, value) or pattern
                self.scan(fail=True)
                value_read.assert_not_called()
        following.GetPattern.assert_not_called()
        self.policy.assert_not_called()

    def test_link_hidden_during_value_read_does_not_reach_policy(self):
        def hide(_):
            self.first.IsOffscreen = True
            return PRIVATE

        self.first.GetPattern.side_effect = lambda _: type('Pattern', (), {'Value': property(hide)})()
        self.scan(fail=True)
        self.policy.assert_not_called()

    def test_reopen_root_and_recheck_source_before_returning(self):
        for obj, attr, value in ((self.bar.pattern, 'Value', SOURCE + 'changed'), (self.bar, 'HasKeyboardFocus', True),
                                 (self.root, 'nodes', self.root.nodes[:-1]), (self.win, 'fg', 8)):
            with mock.patch.object(obj, attr, getattr(obj, attr)):
                self.policy.side_effect = lambda *args: setattr(obj, attr, value) or BASE + 'a'
                self.scan(fail=True)

    def test_bounded_walk_and_expired_queued_work(self):
        with mock.patch.object(catalog, '_MAX_NODES', 1):
            self.scan(fail=True)
        self.lookup.reset_mock()

        def queue(fn, timeout):
            self.late = fn
            raise TimeoutError(PRIVATE)

        self.uia._run_in_uia_thread = queue
        self.assertEqual(self.scan(fail=True)['error_code'], 'E_CATALOG_TIMEOUT')
        self.late()
        self.lookup.assert_not_called()


if __name__ == '__main__':
    unittest.main()
