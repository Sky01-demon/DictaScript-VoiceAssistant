"""Synthetic browser UIA, private temporary files and mock process creation only."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_launch
import page_export as page
from test_voice_r33_export import Node, Windows


ACTION = {'action': 'page_export', 'format': 'notepad_headings'}
COMMAND = '帮我抓取当前页面的所有的标题，并帮我记录在记事本里'
SYSTEM = r'C:\Windows\System32'
NOTEPAD = SYSTEM + r'\notepad.exe'
SECRET = '仅在标题文件出现的内容📌'


class Commands(unittest.TestCase):
    def test_whole_utterance_only(self):
        for text in (COMMAND, COMMAND + '。', '请帮我提取当前网页的所有标题，写入记事本！',
                     '把这个页面上的全部标题记录到记事本中', '请将这一页的标题提取出来，然后保存到系统记事本',
                     '采集本页标题，放在记事本里', '麻烦你帮我抓取 当前页面 的所有的标题, 并帮我记录在记事本里面'):
            with self.subTest(text=text):
                self.assertEqual(page.parse_command(text), ACTION)

    def test_noncommands_and_out_of_scope(self):
        for text in ('帮我抓取所有的标题', '抓取当前页面的所有标题', '帮我抓取所有的标题并记录在记事本里',
                     '帮我记录在记事本里', '打开记事本', '采集其他页面的标题写入记事本', '收集所有标签的标题写入记事本',
                     '提取当前网页正文写入记事本', '提取当前网页的全部密码写入记事本', '提取当前页面的标题并打开记事本',
                     '把当前页面的标题写入现有记事本', '提取当前网页的标题写入记事本D:\\sample.txt',
                     '不' + COMMAND, '不要' + COMMAND, '你能' + COMMAND + '吗', COMMAND + '？', COMMAND + '?',
                     COMMAND + '可以吗', COMMAND + '并发给同事', '先打开浏览器然后' + COMMAND, COMMAND + '\n删除文件',
                     COMMAND.replace('并帮我', '但不要'), '如果可以' + COMMAND, '请' * 200 + COMMAND, None, [], ''):
            with self.subTest(text=text):
                self.assertIsNone(page.parse_command(text))


class Headings(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='标题 test ')))
        self.win = Windows()
        self.first = Node('Text', name=SECRET, role='heading')
        self.doc = Node('Document', self.first, rid=(1, 2))
        self.tab = Node('TabItem', selected=True, rid=(1, 3), forbidden=True)
        self.tabs = Node('Tab', self.tab, Node('TabItem', forbidden=True))
        self.root = Node('Window', Node('ToolBar', Node('Document', forbidden=True)), self.tabs,
                         Node('Document', hidden=True, forbidden=True), self.doc)
        self.root.NativeWindowHandle = 7
        self.props = SimpleNamespace(SelectionItemIsSelectedProperty='selected',
                                     IsTextEditPatternAvailableProperty='editable',
                                     IsValuePatternAvailableProperty='value')
        self.uia = SimpleNamespace(auto=SimpleNamespace(ControlFromHandle=mock.Mock(return_value=self.root),
                                                       PropertyId=self.props),
                                   _run_in_uia_thread=lambda fn, timeout: fn())
        self.backend = self.enterContext(mock.patch.object(page, '_backend', return_value=(self.win, self.uia)))
        self.desktop = self.enterContext(mock.patch.object(page, '_desktop', return_value=self.tmp))
        self.enterContext(mock.patch.object(page, '_image', return_value='msedge.exe'))
        self.enterContext(mock.patch.object(page, '_cloaked', return_value=False))
        self.popen = self.enterContext(mock.patch.object(page.subprocess, 'Popen'))
        self.regular = self.enterContext(mock.patch.object(app_launch, '_regular_install', return_value=True))
        self.system = SYSTEM
        self.kernel = mock.Mock()
        self.kernel.GetDriveTypeW.return_value = 3

        def get_system(buf, n):
            buf.value = self.system
            return len(self.system)

        self.kernel.GetSystemDirectoryW.side_effect = get_system
        self.enterContext(mock.patch.object(page.ctypes, 'windll', SimpleNamespace(kernel32=self.kernel), create=True))
        self.target = page.bind_target(lambda: False)['target']
        self.assertEqual(self.first.reads, 0)
        self.backend.reset_mock()

    def export(self, stop=lambda: False, action=ACTION):
        return page.run(action, stop, target=self.target)

    def failed(self, result, code):
        self.assertFalse(result['ok'], result)
        self.assertFalse(result['verified'])
        self.assertEqual(result['error_code'], code, result)
        self.assertNotIn(SECRET, str(result))
        self.assertNotIn('path', result)
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.popen.assert_not_called()

    def saved(self, result, lines):
        self.assertNotIn(SECRET, str(result))
        self.assertTrue(result['file_verified'], result)
        self.assertFalse(result['display_verified'])
        path = Path(result['path'])
        self.assertEqual(path.parent, self.tmp)
        self.assertRegex(path.name, r'^网页标题_\d{8}_\d{6}_[a-f0-9]{8}\.txt$')
        self.assertEqual(path.read_bytes(), ('\r\n'.join(lines) + '\r\n').encode('utf-8-sig'))
        self.assertIn(path.name, result['detail'])
        return path

    def test_role_native_enum_nested_text_and_repetitions_in_document_order(self):
        body = Node('Text', forbidden=True)
        level = Node('Group', Node('Text', name='标题二'))
        level.props[30173] = 80052  # wrapper has no HeadingLevelProperty constant
        nested = Node('Group', Node('Text', role='heading', name='开头\r\n和\t中间'),
                      Node('Hyperlink', Node('Text', name='末尾'), focusable=True, value=True), role='HEADING')
        self.doc.replace(body, self.first, level, nested, Node('Custom', name=SECRET, role='heading'))
        result = self.export()
        self.assertTrue(result['ok'] and result['verified'] and result['notepad_dispatched'], result)
        self.assertIn('派发', result['detail'])
        self.assertIn('尚未核实', result['detail'])
        path = self.saved(result, [SECRET, '标题二', '开头 和 中间 末尾', SECRET])
        self.assertEqual((body.reads, self.first.reads, level.reads, nested.reads), (0, 1, 0, 0))
        self.regular.assert_called_once_with(NOTEPAD)
        self.popen.assert_called_once_with([NOTEPAD, str(path)], executable=NOTEPAD, cwd=SYSTEM,
                                           shell=False, close_fds=True)

    def test_only_real_heading_levels_never_roles_by_substring_or_visual_guesses(self):
        self.props.HeadingLevelProperty = 'level'
        invalid = [Node('Text', role='subheading'), Node('Text', role='banner'), Node('HeaderItem'),
                   Node('Header'), Node('Text', role='columnheader'), Node('Text', role='heading-fake')]
        for level in (None, 0, True, 1, 9, 80050, 80060, '80051', 80051.0):
            node = Node('Text')
            node.props['level'] = level
            invalid.append(node)
        valid = [Node('Text', name='一级'), Node('Text', name='九级')]
        valid[0].props['level'], valid[1].props['level'] = 80051, 80059
        self.doc.replace(*invalid, *valid)
        self.saved(self.export(), ['一级', '九级'])
        self.assertFalse(any(n.reads for n in invalid))

    def test_optional_uia_level_unsupported_is_not_a_heading_but_stale_node_stops(self):
        ordinary = Node('Text', forbidden=True)
        self.doc.replace(self.first, ordinary)
        error = RuntimeError(SECRET)
        error.hresult = 0x80040201  # UIA_E_ELEMENTNOTAVAILABLE

        def prop(key):
            if key == 30173:
                raise error
            return ordinary.props[key]

        ordinary.GetPropertyValue = prop
        self.failed(self.export(), 'E_PAGE_UIA')
        error.hresult = -2147024809  # E_INVALIDARG: older UIA does not know property 30173
        self.saved(self.export(), [SECRET])
        self.assertEqual(ordinary.reads, 0)

    def test_leaf_which_becomes_a_field_during_inspection_is_not_read(self):
        def change_type():
            self.first.AriaRole = 'textbox'
            return None

        self.first.GetFirstChildControl = change_type
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)

    def test_no_chrome_subdocument_form_password_hidden_or_aggregate_name(self):
        hidden = Node('Group', role='heading', forbidden=True)
        hidden.AriaProperties = 'level=2;aria-hidden=true;'
        foreign = Node('Text', role='heading', forbidden=True)
        foreign.ProcessId += 1
        denied = [hidden, foreign, Node('Edit', forbidden=True), Node('Button', forbidden=True),
                  Node('ComboBox', forbidden=True), Node('Document', forbidden=True), Node('TabItem', forbidden=True),
                  Node('Group', role='form', forbidden=True), Node('Text', role='heading textbox', forbidden=True),
                  Node('Text', role='heading', value=True, forbidden=True), Node('Pane', editable=True, forbidden=True),
                  Node('Text', role='heading', password=True, forbidden=True), Node('Group', hidden=True, forbidden=True),
                  Node('Custom', role='heading', focusable=True, forbidden=True), Node('Group', role='searchbox', forbidden=True)]
        mixed = Node('Group', *denied, Node('Text', name='只留可见文字'), role='heading')
        filtered = Node('Group', Node('Text', password=True, forbidden=True), role='heading')
        self.doc.replace(mixed, filtered, self.first)
        self.saved(self.export(), ['只留可见文字', SECRET])
        self.assertFalse(any(n.reads for n in [*denied, mixed, filtered, self.doc, self.tab]))

    def test_no_file_or_blank_notepad_without_readable_headings(self):
        ordinary = Node('Text', forbidden=True)
        self.doc.replace(ordinary, Node('Group', Node('Text', name='\x00\r\n\u200b'), role='heading'))
        self.failed(self.export(), 'E_PAGE_NO_HEADINGS')
        self.assertEqual(ordinary.reads, 0)
        self.doc.props['editable'] = True
        self.failed(self.export(), 'E_PAGE_EDITABLE')
        self.desktop.assert_not_called()
        self.regular.assert_not_called()

    def test_no_unbound_or_caller_supplied_argument(self):
        for target in (None, {'hwnd': 7}, tuple(self.target)):
            self.failed(page.run(ACTION, lambda: False, target=target), 'E_PAGE_ACTION')
        for extra in ('path', 'exe', 'args', 'text', 'target'):
            self.failed(self.export(action={**ACTION, extra: 'anything'}), 'E_PAGE_ACTION')
        self.backend.assert_not_called()

    def test_rejects_switched_binding_before_and_during_read_and_before_write(self):
        self.win.fg = 8
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.win.fg = 7
        self.tab.rid = (33, 99)
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.tab.rid = self.target.tab
        self.doc.rid = (21, 99)
        self.failed(self.export(), 'E_PAGE_CHANGED')
        self.doc.rid = self.target.document
        self.assertEqual(self.first.reads, 0)
        second = Node('Text', role='heading')
        self.doc.replace(self.first, second)

        def switch():
            if self.first.reads:
                self.doc.rid = (33, 88)
            return False

        self.failed(self.export(stop=switch), 'E_PAGE_CHANGED')
        self.assertEqual(second.reads, 0)
        self.doc.rid = self.target.document
        self.doc.replace(self.first)

        def change_after_read():
            self.tab.rid = (44, 88)
            return self.tmp

        self.desktop.side_effect = change_after_read
        self.failed(self.export(), 'E_PAGE_CHANGED')

    def test_stops_bounds_and_scrubbed_failures_do_not_dispatch(self):
        self.failed(self.export(stop=lambda: True), 'E_STOPPED')
        self.failed(self.export(stop=lambda: self.first.reads > 0), 'E_STOPPED')
        with mock.patch.object(page, '_MAX_CHARS', 3):
            self.failed(self.export(), 'E_PAGE_LIMIT')
        with mock.patch.object(page, '_MAX_NODES', 2):
            self.failed(self.export(), 'E_PAGE_LIMIT')
        with mock.patch.object(page, '_TIMEOUT', 0):
            self.failed(self.export(), 'E_PAGE_TIMEOUT')
        with mock.patch.object(self.first, 'GetPropertyValue', side_effect=RuntimeError(SECRET)):
            self.failed(self.export(), 'E_PAGE_UIA')
        with mock.patch.object(page.os, 'fsync', side_effect=OSError(SECRET)):
            self.failed(self.export(), 'E_PAGE_WRITE')
        self.desktop.side_effect = OSError(SECRET)
        self.failed(self.export(), 'E_PAGE_DESKTOP')

    def test_title_is_file_data_never_a_path_or_command(self):
        text = '" & other.exe %ComSpec% <x> | ../evil.txt ' + SECRET
        self.first.name = text
        result = self.export()
        path = self.saved(result, [text])
        self.assertEqual(self.popen.call_args.args, ([NOTEPAD, str(path)],))
        self.assertNotIn(SECRET, str(self.popen.call_args))

    def test_collision_never_overwrites_or_relaunches(self):
        with mock.patch.object(page.time, 'strftime', return_value='20261224_000000'), \
                mock.patch.object(page.os, 'urandom', return_value=b'1234'):
            path = self.saved(self.export(), [SECRET])
            original = path.read_bytes()
            self.first.name = '新标题'
            result = self.export()
            self.assertEqual(result['error_code'], 'E_PAGE_EXISTS')
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(self.tmp.iterdir()), [path])
            self.popen.assert_called_once()

    def test_untrusted_system_path_never_falls_back_to_shell_or_path(self):
        for self.system in ('', 'System32', r'\\server\Windows\System32', r'C:\other\System32',
                            SYSTEM + r'\..\other', SYSTEM + r'\notepad.exe'):
            with self.subTest(system=self.system):
                result = self.export()
                self.assertEqual(result['error_code'], 'E_PAGE_NOTEPAD')
                self.saved(result, [SECRET])
        self.system = SYSTEM
        self.kernel.GetDriveTypeW.return_value = 4
        self.assertEqual(self.export()['error_code'], 'E_PAGE_NOTEPAD')
        self.regular.assert_not_called()
        self.kernel.GetDriveTypeW.return_value = 3
        self.regular.return_value = False
        self.assertEqual(self.export()['error_code'], 'E_PAGE_NOTEPAD')
        self.regular.assert_called_once_with(NOTEPAD)
        self.popen.assert_not_called()

    def test_launch_failure_retains_verified_file_but_never_claims_display(self):
        self.popen.side_effect = OSError(SECRET)
        result = self.export()
        self.saved(result, [SECRET])
        self.assertEqual(result['error_code'], 'E_PAGE_NOTEPAD')
        self.assertFalse(result['ok'] or result['verified'] or result['notepad_dispatched'])
        self.assertIn('未能', result['detail'])
        self.popen.assert_called_once()

    def test_changes_after_writing_stop_dispatch_and_preserve_file_receipt(self):
        def stop_when_closed():
            return self.desktop.call_count > 1

        result = self.export(stop=stop_when_closed)
        self.saved(result, [SECRET])
        self.assertEqual(result['error_code'], 'E_STOPPED')
        write = page._write

        def changed(*args):
            created = write(*args)
            self.tab.rid = (41, 22)
            return created

        with mock.patch.object(page, '_write', side_effect=changed):
            result = self.export()
            self.saved(result, [SECRET])
            self.assertEqual(result['error_code'], 'E_PAGE_CHANGED')
        self.popen.assert_not_called()

    def test_changed_file_before_launch_not_opened(self):
        def change_file(_):
            path, = self.tmp.iterdir()
            path.write_bytes(b'')
            return True

        self.regular.side_effect = change_file
        result = self.export()
        self.assertEqual(result['error_code'], 'E_PAGE_FILE_CHANGED')
        self.assertFalse(result['notepad_dispatched'])
        self.popen.assert_not_called()

    def test_replaced_same_size_file_before_launch_not_opened(self):
        def replace_file(_):
            path, = self.tmp.iterdir()
            substitute = self.tmp / 'substitute.txt'
            substitute.write_bytes(b'x' * path.stat().st_size)
            substitute.replace(path)
            return True

        self.regular.side_effect = replace_file
        result = self.export()
        self.assertEqual(result['error_code'], 'E_PAGE_FILE_CHANGED')
        self.assertFalse(result['notepad_dispatched'])
        self.popen.assert_not_called()


if __name__ == '__main__':
    unittest.main()
