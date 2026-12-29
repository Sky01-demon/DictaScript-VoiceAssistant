"""Synthetic UIA and Win32 only; all files below a private temporary root."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import page_export as page


TXT = {'action': 'page_export', 'format': 'txt'}
XLSX = {'action': 'page_export', 'format': 'xlsx'}


class Commands(unittest.TestCase):
    def test_explicit_current_page_format_and_destination(self):
        for text, expected in [
            ('然后采集这个页面的所有信息放在桌面的表格里', XLSX),
            ('采集这个页面的信息保存到桌面的TXT文本', TXT),
            ('导出当前网页内容到桌面的表格', XLSX),
            ('采集这一页的所有信息到桌面的TXT文件', TXT),
            ('请帮我采集当前网页的文字，保存为 Excel 表格并放到桌面。', XLSX),
            ('把这个网页的内容保存到桌面上的ＴＸＴ文件！', TXT),
            ('帮我提取这个页面上的全部信息，放在桌面的xlsx表格中', XLSX),
            ('采集此网页的正文保存为txt文本，保存到桌面', TXT),
        ]:
            with self.subTest(text=text):
                self.assertEqual(page.parse_command(text), expected)

    def test_fragments_questions_other_targets_or_compound_instructions(self):
        for text in ('开始采集吧', 'TXT文本', '网页', '采集这个页面', '采集网页到桌面',
                     '采集当前网页的信息保存到桌面', '采集当前网页信息保存到下载目录的表格',
                     '采集所有标签的信息保存到桌面的表格', '采集该网站全部页面保存到桌面的表格',
                     '采集这个页面的密码保存到桌面的TXT文本', '采集这个页面保存到桌面的Excel或TXT',
                     '不要采集这个页面的信息保存到桌面的TXT文本', '采集当前网页保存到桌面的txt吗？',
                     '如果你采集当前网页保存到桌面的txt', '采集这个页面保存到桌面的TXT，然后发邮件',
                     '把这个页面的内容到桌面的TXT', '采集这页的信息到桌面的文件',
                     '采集这个页面的所有信息放在桌面的表格里并打开', '采集这个页面放到桌面的../test.txt',
                     '打开浏览器，然后采集这个页面的信息保存到桌面的TXT文本', None, [], ''):
            with self.subTest(text=text):
                self.assertIsNone(page.parse_command(text))


class Node:
    """Fail if anything reads chrome/fields, descends into forbidden nodes,
    or asks the provider for an input value or whole-document text.
    """
    def __init__(self, kind, *children, name=None, rid=(1, 1), selected=False, hidden=False,
                 password=False, role='', editable=False, value=False, focusable=False, forbidden=False):
        self.ControlTypeName = kind + 'Control'
        self.ProcessId = os.getpid() + 1
        self.name, self.rid = name, rid
        self.IsPassword, self.IsOffscreen = password, hidden
        self.IsKeyboardFocusable = focusable
        self.AriaRole = role
        self.props = {'selected': selected, 'editable': editable, 'value': value}
        self.forbidden = forbidden
        self.sibling = self.child = None
        self.reads = 0
        self.replace(*children)

    def replace(self, *children):
        self.child = children[0] if children else None
        for node, sibling in zip(children, [*children[1:], None]):
            node.sibling = sibling

    @property
    def Name(self):
        self.reads += 1
        if self.name is None:
            raise AssertionError('forbidden Name access')
        return self.name

    def GetPropertyValue(self, key):
        return self.props[key]

    def GetRuntimeId(self):
        return self.rid

    def GetFirstChildControl(self):
        if self.forbidden:
            raise AssertionError('forbidden subtree')
        return self.child

    def GetNextSiblingControl(self):
        return self.sibling


class Windows:
    _SKIP_CLASSES = {'Progman', 'Shell_TrayWnd'}

    def __init__(self):
        self.fg = 7
        self.order = [3, 7, 11]
        self.pid = {3: os.getpid(), 7: os.getpid() + 1, 8: os.getpid() + 2, 11: 100, 12: 101}
        self.classes = {3: 'Assistant', 7: 'Chrome_WidgetWin_1', 8: 'Chrome_WidgetWin_1',
                        11: 'Shell_TrayWnd', 12: 'Notepad'}
        self.minimized = set()
        self.user32 = SimpleNamespace(GetForegroundWindow=lambda: self.fg, IsWindowVisible=lambda _: True,
                                      IsWindowEnabled=lambda _: True, IsIconic=self.minimized.__contains__,
                                      EnumWindows=lambda cb, arg: all(cb(h, arg) for h in self.order))
        self.EnumWindowsProc = lambda fn: fn
        self._window_pid = self.pid.__getitem__
        self._class_name = self.classes.__getitem__
        self._is_alt_tab_window = lambda _: True


class Export(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.win = Windows()
        self.first = Node('Text', name='第一行')
        self.doc = Node('Document', self.first, rid=(8, 9))
        self.tab = Node('TabItem', selected=True, rid=(4, 6), forbidden=True)
        self.tabs = Node('Tab', self.tab, Node('TabItem', forbidden=True))
        self.root = Node('Window', Node('ToolBar', Node('Edit', forbidden=True)),
                         Node('Pane', self.tabs, self.doc, Node('Document', hidden=True, forbidden=True)))
        self.root.ProcessId = self.win.pid[7]
        self.root.NativeWindowHandle = 7
        self.lookup = mock.Mock(return_value=self.root)
        props = SimpleNamespace(SelectionItemIsSelectedProperty='selected', IsTextEditPatternAvailableProperty='editable',
                                IsValuePatternAvailableProperty='value')
        self.uia = SimpleNamespace(auto=SimpleNamespace(ControlFromHandle=self.lookup, PropertyId=props),
                                   _run_in_uia_thread=lambda fn, timeout: fn())
        self.backend = self.enterContext(mock.patch.object(page, '_backend', return_value=(self.win, self.uia)))
        self.desktop = self.enterContext(mock.patch.object(page, '_desktop', return_value=self.tmp))
        self.image = self.enterContext(mock.patch.object(page, '_image', return_value='msedge.exe'))
        self.cloaked = self.enterContext(mock.patch.object(page, '_cloaked', return_value=False))

    def export(self, action=TXT, stop=lambda: False, **kwargs):
        return page.run(action, stop, **kwargs)

    def failed(self, result, code=None):
        self.assertFalse(result['ok'])
        self.assertFalse(result['verified'])
        self.assertNotIn('path', result)
        self.assertTrue(result['error_code'])
        if code:
            self.assertEqual(result['error_code'], code, result)
        self.assertNotIn('第一行', str(result))
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_ordered_static_text_only_no_duplicate_removal_or_ui_values(self):
        self.doc.replace(
            self.first, Node('Group', Node('Text', name='同名\r\n同名')),
            Node('Edit', forbidden=True), Node('Button', forbidden=True), Node('ComboBox', forbidden=True),
            Node('Document', forbidden=True), Node('TabItem', forbidden=True), Node('Menu', forbidden=True),
            Node('Group', role='textbox', forbidden=True), Node('Pane', hidden=True, forbidden=True),
            Node('Group', password=True, forbidden=True), Node('Custom', editable=True, forbidden=True),
            Node('Group', focusable=True, forbidden=True),
            Node('Text', value=True), Node('Text', hidden=True), Node('Text', password=True),
            Node('Text', focusable=True), Node('Text', role='searchbox'),
            Node('Hyperlink', Node('Text', name='末尾📌'), value=True))
        result = self.export()
        self.assertTrue(result['ok'] and result['verified'], result)
        path = Path(result['path'])
        self.assertEqual(path.parent, self.tmp)
        self.assertEqual(path.suffix, '.txt')
        self.assertEqual(path.read_text('utf-8-sig').splitlines(), ['第一行', '同名', '同名', '末尾📌'])
        self.assertIn('当前网页可读正文', result['detail'])
        self.assertNotIn('第一行', str(result))
        self.assertEqual(self.lookup.call_args_list, [mock.call(7), mock.call(7)])
        self.assertEqual(self.first.reads, 1)

    def test_other_process_and_browser_toolbar_documents_are_never_read(self):
        foreign = Node('Group', forbidden=True)
        foreign.ProcessId = os.getpid() + 2
        self.doc.replace(foreign, self.first)
        self.root.replace(Node('ToolBar', Node('Document', forbidden=True)), self.tabs, self.doc)
        self.assertTrue(self.export()['ok'])
        self.assertEqual(self.first.reads, 1)

    def test_cloaked_window_and_hidden_selected_tab_fail_closed(self):
        self.cloaked.return_value = True
        self.failed(self.export(), 'E_PAGE_WINDOW')
        self.lookup.assert_not_called()
        self.cloaked.return_value = False
        self.tab.IsOffscreen = True
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)

    def test_switch_in_middle_of_a_read_stops_before_next_text(self):
        second = Node('Text', name='第二行')
        self.doc.replace(self.first, second)

        def switch_tab():
            if self.first.reads:
                self.tab.props['selected'] = False
            return False

        self.failed(self.export(stop=switch_tab), 'E_PAGE_CHANGED')
        self.assertEqual(second.reads, 0)
        self.desktop.assert_not_called()

    def test_excel_xml_inline_strings_no_formulas_links_or_truncation(self):
        values = ['=SUM(1,2)', '+2', '-3', '@cmd', 'a&<b>"', '=HYPERLINK("http://invalid")',
                  '</t></is><f>1+1</f>', '中文\x00', '_x000D_', '😀' * 18000]
        self.doc.replace(*(Node('Text', name=s) for s in values))
        result = self.export(XLSX)
        self.assertTrue(result['ok'] and result['verified'], result)
        path = Path(result['path'])
        self.assertEqual(path.suffix, '.xlsx')
        with zipfile.ZipFile(path) as book:
            self.assertIsNone(book.testzip())
            for part in book.namelist():
                self.assertNotIn(b'TargetMode="External"', book.read(part))
                ET.fromstring(book.read(part))
            sheet = ET.fromstring(book.read('xl/worksheets/sheet1.xml'))
        ns = {'s': page._MAIN}
        self.assertFalse(sheet.findall('.//s:f', ns))
        rows = sheet.findall('./s:sheetData/s:row', ns)[1:]
        texts = []
        for row in rows:
            _, cell = row.findall('s:c', ns)
            self.assertEqual(cell.attrib['t'], 'inlineStr')
            texts.append(cell.findtext('s:is/s:t', namespaces=ns))
        self.assertEqual(texts[:7], values[:7])
        self.assertEqual(texts[7:9], ['中文', '_x005F_x000D_'])
        self.assertEqual(''.join(texts[9:]), values[-1])

    def test_cannot_supply_a_path_or_an_invalid_format_or_forge_target(self):
        for action in ({**TXT, 'path': 'other'}, {**TXT, 'format': 'csv'}, {'action': 'open'}, {}, None):
            self.failed(self.export(action), 'E_PAGE_ACTION')
        self.failed(self.export(target={'hwnd': 7}), 'E_PAGE_ACTION')
        self.backend.assert_not_called()

    def test_bind_does_not_read_text_and_rejects_tab_or_document_change(self):
        bound = page.bind_target(lambda: False)
        self.assertTrue(bound['ok'], bound)
        self.assertEqual(self.first.reads, 0)
        self.assertNotIn('第一行', str(bound))
        self.tab.rid = (9, 9)
        self.failed(self.export(target=bound['target']), 'E_PAGE_CHANGED')
        self.tab.rid = (4, 6)
        self.doc.rid = (7, 9)
        self.failed(self.export(target=bound['target']), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)

    def test_stale_foreground_before_read_never_opens_new_uia_tree(self):
        token = page.bind_target(lambda: False)['target']
        self.win.fg = 8
        self.failed(self.export(target=token), 'E_PAGE_CHANGED')
        self.lookup.assert_called_once_with(7)

    def test_confirmation_can_cover_only_the_previously_pinned_top_window(self):
        token = page.bind_target(lambda: False)['target']
        self.win.fg = 3
        self.win.order = [3,12,7,8]
        self.failed(self.export(target=token), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)
        self.win.order = [3,7,12,8]
        self.assertTrue(self.export(target=token)['verified'])

    def test_loss_of_tab_during_export_never_writes(self):
        def switch():
            self.tab.rid = (3, 1)
            return self.tmp
        self.desktop.side_effect = switch
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 1)

    def test_foreground_unrelated_not_replaced_by_background_browser(self):
        self.win.fg = 12
        self.failed(self.export(), 'E_PAGE_BROWSER')
        self.win.fg = 7
        self.image.return_value = 'electron.exe'
        self.failed(self.export(), 'E_PAGE_BROWSER')
        self.lookup.assert_not_called()

    def test_assistant_excluded_only_when_unambiguous(self):
        self.win.fg = 3
        for other in (8, 12):
            self.win.order = [3, 7, other]
            self.failed(self.export(), 'E_PAGE_AMBIGUOUS')
        self.lookup.assert_not_called()
        self.win.order = [3, 7, 11]
        self.assertTrue(self.export()['ok'])

    def test_ambiguous_or_missing_documents_tabs_and_ids(self):
        for children in ((self.tabs,), (self.doc,), (self.tabs, self.doc, Node('Document', forbidden=True)),
                         (self.tabs, self.doc, Node('TabItem', selected=True, forbidden=True))):
            self.root.replace(*children)
            self.failed(self.export(), 'E_PAGE_DOCUMENT')
        self.root.replace(self.tabs, self.doc)
        self.tab.rid = ()
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)

    def test_empty_editable_or_oversized_document(self):
        self.doc.replace(Node('Text', name='  \r\n  '), Node('Edit', forbidden=True))
        self.failed(self.export(), 'E_PAGE_EMPTY')
        self.doc.props['editable'] = True
        self.failed(self.export(), 'E_PAGE_EDITABLE')
        self.doc.props['editable'] = False
        with mock.patch.object(page, '_MAX_NODES', 3):
            self.failed(self.export(), 'E_PAGE_LIMIT')
        self.desktop.assert_not_called()

    def test_early_and_mid_read_stop(self):
        self.failed(self.export(stop=lambda: True), 'E_STOPPED')
        self.backend.assert_not_called()
        self.failed(self.export(stop=lambda: self.first.reads > 0), 'E_STOPPED')
        self.desktop.assert_not_called()

    def test_uia_and_io_exceptions_do_not_return_secrets_or_partial_files(self):
        self.lookup.side_effect = RuntimeError('第一行')
        self.failed(self.export(), 'E_PAGE_UIA')
        self.lookup.side_effect = None
        with mock.patch.object(page.os, 'fsync', side_effect=OSError('第一行')):
            self.failed(self.export(), 'E_PAGE_WRITE')
        self.desktop.side_effect = OSError('第一行')
        self.failed(self.export(), 'E_PAGE_DESKTOP')

    def test_exclusive_create_refuses_existing_desktop_file(self):
        with mock.patch.object(page.time, 'strftime', return_value='20260101_000000'), \
             mock.patch.object(page.os, 'urandom', return_value=b'1234'):
            first = self.export()
            path = Path(first['path'])
            original = path.read_bytes()
            self.first.name = '不同正文'
            second = self.export()
            self.assertEqual(second['error_code'], 'E_PAGE_EXISTS')
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(self.tmp.iterdir()), [path])


if __name__ == '__main__':
    unittest.main()
