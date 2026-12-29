"""Local parsing and synthetic browser UIA only; no real windows or input."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import page_export as page
import router
import window_pointer
from test_voice_r33_export import Node, Windows


ACTION = {'action': 'page_export', 'format': 'notepad_headings'}
BAIDU = '那你现在请你帮我把呃这个百度的这个页面的所有标题抓取下来，记录到记事本里'
ASR = '提取当前页面进入到记事本里'


class Commands(unittest.TestCase):
    def test_full_current_page_commands_are_local_and_keep_the_same_schema(self):
        for text in ('提取当前页面的标题写入记事本', '提取当前网页标题写入记事本',
                     '把这个页面所有的标题抓取下来，记录到记事本里',
                     '那你现在请你帮我把呃这个页面的所有标题抓取下来，记录到记事本里',
                     '那你现在请你帮我把呃这个的这个页面的所有标题抓取下来，记录到记事本里',
                     '那你现在，请你帮我把呃，这个这个页面的所有标题抓取下来，记录到记事本里面。',
                     '嗯，那现在麻烦你帮我把这个，呃，这个网页上的全部标题都提取出来，然后保存到系统记事本！',
                     '请你现在帮我提取一下当前这个网页的所有标题，写入到记事本中'):
            with self.subTest(text=text):
                self.assertEqual(page.parse_command(text), ACTION)
                self.assertTrue(page.heading_request(text))
                route = router.route_fast(text)
                self.assertTrue(route['local_only_action'])
                self.assertEqual(route['actions'], [ACTION])
                self.assertEqual(router.route_fast(text, {'safety': {'allowed_open_apps': []}})['actions'], [])

    def test_named_site_never_becomes_unqualified_current_page(self):
        for text in (BAIDU, BAIDU.replace('百度', '知乎'), '提取百度页面的标题写入记事本',
                     '把这个baidu.com的页面的所有标题抓取下来，记录到记事本里'):
            with self.subTest(text=text):
                self.assertIsNone(page.parse_command(text))
                self.assertTrue(page.heading_request(text))
                reply = page.heading_clarification(text)
                self.assertIn('无法核实', reply)
                self.assertIn('提取当前网页标题写入记事本', reply)
                self.assertEqual(router.route_fast(text)['actions'], [])
        self.assertIn('百度', page.heading_clarification(BAIDU))
        self.assertIn('无法核实', page.heading_clarification('提取百度页面进入到记事本里'))

    def test_incomplete_export_never_authorizes_open_type_or_write(self):
        for text in (ASR, '提取当前页面，进入到记事本里。', '帮我提取当前页记录到记事本',
                     '提取当前网页写入记事本', '请把这个页面抓取下来，记录在记事本里',
                     '那你现在帮我把这一页放到记事本里', '提取当前页面的标题进入到记事本里'):
            with self.subTest(text=text):
                self.assertIsNone(page.parse_command(text))
                self.assertTrue(page.heading_request(text))
                route = router.route_fast(text)
                self.assertEqual((route['route'], route['actions']), ('fast', []))
        self.assertIn('标题还是正文', page.heading_clarification(ASR))
        self.assertIn('正文只能导出到桌面', page.heading_clarification('提取当前网页正文写入记事本'))

    def test_filler_does_not_remove_negative_questions_other_targets_or_extra_actions(self):
        cmd = '那你现在请你帮我把这个页面的所有标题抓取下来，记录到记事本里'
        for text in ('不要' + cmd, '如果' + cmd, cmd + '？', cmd + '并发给同事', cmd + r'D:\a.txt',
                     cmd.replace('记录', '别记录'), cmd.replace('标题', '密码'), cmd.replace('标题', '正文'),
                     cmd.replace('这个页面', '这个其他的这个页面'), cmd.replace('记事本', '现有记事本')):
            with self.subTest(text=text):
                self.assertIsNone(page.parse_command(text))
                self.assertEqual(router.route_fast(text)['actions'], [])
        for text in ('输入' + ASR, '请帮我打字' + cmd, '键入' + BAIDU, '打开记事本', '提取当前页面', None, []):
            self.assertFalse(page.heading_request(text), text)


class AssistantBinding(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.win = Windows()
        self.win.fg, self.win.order = 3, [3, 7, 12, 8]
        self.work = self.enterContext(mock.patch.object(window_pointer, 'work_hwnd', return_value=7))
        self.first = Node('Text', name='仅供模拟的首条标题', role='heading')
        self.tab = Node('TabItem', selected=True, rid=(9, 1), forbidden=True)
        self.doc = Node('Document', self.first, rid=(9, 2))
        self.root = Node('Window', self.tab, self.doc)
        self.root.NativeWindowHandle = 7
        self.lookup = mock.Mock(return_value=self.root)
        props = SimpleNamespace(SelectionItemIsSelectedProperty='selected', IsTextEditPatternAvailableProperty='editable',
                                IsValuePatternAvailableProperty='value')
        auto = SimpleNamespace(ControlFromHandle=self.lookup, PropertyId=props)
        uia = SimpleNamespace(auto=auto, _run_in_uia_thread=lambda fn, timeout: fn())
        self.enterContext(mock.patch.object(page, '_backend', return_value=(self.win, uia)))
        self.enterContext(mock.patch.object(page, '_desktop', return_value=self.tmp))
        self.image = self.enterContext(mock.patch.object(page, '_image', return_value='msedge.exe'))
        self.cloaked = self.enterContext(mock.patch.object(page, '_cloaked', return_value=False))
        self.enterContext(mock.patch.object(page, '_system_notepad', return_value=r'C:\Windows\System32\notepad.exe'))
        self.popen = self.enterContext(mock.patch.object(page.subprocess, 'Popen'))

    def bind(self):
        return page.bind_target(lambda: False)

    def reject(self, result, code=None):
        self.assertFalse(result['ok'], result)
        if code:
            self.assertEqual(result['error_code'], code, result)
        self.assertNotIn('target', result)
        self.assertNotIn(self.first.name, str(result))
        self.assertEqual(list(self.tmp.iterdir()), [])
        self.popen.assert_not_called()

    def test_first_browser_plus_work_proof_and_unique_tab_document(self):
        target = self.bind()['target']
        self.assertEqual((target.hwnd, target.pid), (7, self.win.pid[7]))
        self.assertEqual((self.first.reads, self.tab.reads, self.doc.reads), (0, 0, 0))
        self.work.reset_mock()
        result = page.run(ACTION, lambda: False, target=target)
        self.assertTrue(result['verified'], result)
        self.assertGreaterEqual(self.work.call_count, 3)
        self.assertEqual(Path(result['path']).read_text('utf-8-sig').splitlines(), [self.first.name])
        self.assertEqual(set(c.args for c in self.lookup.call_args_list), {(7,)})
        self.popen.assert_called_once()

    def test_disagreement_or_unavailable_work_proof_is_never_a_fallback(self):
        for proof in (0, 8, 12, '7', 7.0, None, True):
            with self.subTest(proof=proof):
                self.work.return_value = proof
                self.reject(self.bind(), 'E_PAGE_AMBIGUOUS')
        self.work.side_effect = RuntimeError(self.first.name)
        self.reject(self.bind())
        self.lookup.assert_not_called()

    def test_unbound_export_remains_ambiguous_even_if_work_is_known(self):
        self.reject(page.run({'action': 'page_export', 'format': 'txt'}, lambda: False), 'E_PAGE_AMBIGUOUS')
        self.reject(page.run(ACTION, lambda: False), 'E_PAGE_ACTION')
        self.work.assert_not_called()
        self.lookup.assert_not_called()

    def test_unknown_blocked_or_foreign_first_window_never_skipped(self):
        self.win.order = [3, 12, 7, 8]
        for cls in ('Notepad', '', 'Chrome_WidgetWin_1', 'Button', 'Static', 'Progman'):
            with self.subTest(cls=cls):
                self.win.classes[12] = cls
                self.reject(self.bind())
        self.win._is_alt_tab_window = lambda h: h != 12
        self.reject(self.bind())
        self.win.pid[12] = 0
        self.reject(self.bind())
        self.win.fg = 12
        self.work.reset_mock()
        self.reject(self.bind())
        self.work.assert_not_called()
        self.lookup.assert_not_called()

    def test_taskbar_class_alone_is_not_evidence_of_shell_ownership(self):
        self.win.order = [3, 11, 7, 8]
        self.win.user32.GetShellWindow = lambda: 12
        self.reject(self.bind())
        self.lookup.assert_not_called()
        self.win.pid[12] = self.win.pid[11]
        self.assertEqual(self.bind()['target'].hwnd, 7)

    def test_callback_stops_at_first_visible_blocker_even_if_work_points_deeper(self):
        self.win.order = [3, 12, 7, 8]
        visited = []

        def visible(h):
            visited.append(h)
            return True

        self.win.user32.IsWindowVisible = visible
        self.reject(self.bind())
        self.assertEqual(visited, [3, 12])
        self.lookup.assert_not_called()

    def test_verified_work_still_requires_live_browser_identity_and_safe_window(self):
        for image in ('', 'electron.exe', 'firefox.exe', 'msedgewebview2.exe'):
            with self.subTest(image=image):
                self.image.return_value = image
                self.reject(self.bind(), 'E_PAGE_BROWSER')
        self.image.return_value = 'chrome.exe'
        self.cloaked.return_value = True
        self.reject(self.bind(), 'E_PAGE_WINDOW')
        self.cloaked.return_value = False
        self.win.user32.IsWindowEnabled = lambda h: h != 7
        self.reject(self.bind(), 'E_PAGE_WINDOW')
        self.lookup.assert_not_called()

    def test_no_ui_text_before_unique_visible_selected_tab_and_document(self):
        for extra in (Node('TabItem', selected=True, forbidden=True), Node('Document', forbidden=True)):
            self.root.replace(self.tab, self.doc, extra)
            self.reject(self.bind(), 'E_PAGE_DOCUMENT')
        self.root.replace(self.tab, self.doc)
        self.tab.IsOffscreen = True
        self.reject(self.bind(), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)

    def test_proof_and_order_must_survive_binding_and_consent(self):
        self.work.side_effect = [7, 8]
        self.reject(self.bind())
        self.lookup.assert_not_called()
        self.work.side_effect = None
        target = self.bind()['target']
        self.work.return_value = 0
        self.reject(page.run(ACTION, lambda: False, target=target), 'E_PAGE_CHANGED')
        self.work.return_value = 7
        self.win.order = [3, 12, 7]
        self.reject(page.run(ACTION, lambda: False, target=target), 'E_PAGE_CHANGED')
        self.win.order = [3, 7, 12]
        self.tab.rid = (88, 22)
        self.reject(page.run(ACTION, lambda: False, target=target), 'E_PAGE_CHANGED')
        self.assertEqual(self.first.reads, 0)

    def test_proof_lost_while_collecting_stops_before_next_heading_or_write(self):
        target = self.bind()['target']
        second = Node('Text', name='不应读取', role='heading')
        self.doc.replace(self.first, second)

        def change():
            if self.first.reads:
                self.work.return_value = 8
            return False

        self.reject(page.run(ACTION, change, target=target), 'E_PAGE_CHANGED')
        self.assertEqual((self.first.reads, second.reads), (1, 0))

    def test_body_export_does_not_keep_reading_after_handoff_changes_either(self):
        target = self.bind()['target']
        second = Node('Text', name='不应读取')
        self.doc.replace(self.first, second)

        def change():
            if self.first.reads:
                self.win.order = [3, 12, 7]
            return False

        self.reject(page.run({'action': 'page_export', 'format': 'txt'}, change, target=target), 'E_PAGE_CHANGED')
        self.assertEqual((self.first.reads, second.reads), (1, 0))

    def test_change_after_file_write_preserves_receipt_but_never_launches(self):
        target = self.bind()['target']
        write = page._write

        def change(*args):
            created = write(*args)
            self.work.return_value = 0
            return created

        with mock.patch.object(page, '_write', side_effect=change):
            result = page.run(ACTION, lambda: False, target=target)
        self.assertEqual(result['error_code'], 'E_PAGE_CHANGED')
        self.assertTrue(result['file_verified'])
        self.assertFalse(result['ok'] or result['notepad_dispatched'])
        self.assertEqual(Path(result['path']).parent, self.tmp)
        self.popen.assert_not_called()


if __name__ == '__main__':
    unittest.main()
