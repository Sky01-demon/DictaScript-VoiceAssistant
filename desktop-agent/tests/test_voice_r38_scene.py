"""Only fake Win32 records; no DLL, actual windows, UIA, capture or input."""
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


class SceneWindows(FakeWindows):
    bar, helper, hint, tray, shell = range(50, 55)

    def __init__(self):
        super().__init__()
        self.names.update({self.bar: 'WindowsForms10.Window', self.helper: 'STATIC',
                           self.hint: 'OtherApp', self.other: 'OtherWork',
                           self.tray: 'Shell_TrayWnd', self.shell: 'Progman'})
        self.pids = {self.bar: os.getpid(), self.helper: os.getpid(), self.hint: self.pid + 1,
                     self.other: self.pid + 2, self.tray: self.pid + 3, self.shell: self.pid + 3}
        self.styles.update({h: 0x10CF0000 for h in self.pids})
        self.extra.update({h: 0 for h in self.pids})
        self.extra[self.bar] = 8
        self.styles[self.bar] = 0x90000000
        self.z, self.owners, self.hidden, self.mini, self.cloak = {}, {}, set(), set(), set()
        self.disabled, self.walks = set(), []

    def behind(self, *hits):
        self.active = self.focus = self.bar
        self.z = dict(zip((self.bar, *hits), hits))

    def GetWindowThreadProcessId(self, h, pid):
        pid._obj.value = self.pids.get(h, self.pid)
        return self.tid

    def GetAncestor(self, h, what):
        return self.root if h == self.leaf else h

    def GetWindow(self, h, what):
        if what == 4:
            return self.owners.get(h)
        if what == 2:
            self.walks.append(h)
            return self.z.get(h)
        raise AssertionError('unexpected navigation')

    def GetShellWindow(self):
        return self.shell

    def IsWindowVisible(self, h):
        return h not in self.hidden

    def IsWindowEnabled(self, h):
        return h not in self.disabled

    def IsIconic(self, h):
        return h in self.mini

    def DwmGetWindowAttribute(self, h, what, out, size):
        out._obj.value = int(h in self.cloak)
        return 0


class SceneTests(unittest.TestCase):
    def setUp(self):
        w = self.w = SceneWindows()
        self.enterContext(mock.patch.object(wp, '_native', return_value=(w, w, w)))

    def tearDown(self):
        self.assertEqual(self.w.open, self.w.closed)
        self.assertFalse(self.w.sent)

    def rejected(self, phrase):
        self.assertIsNone(wp.scene_window())
        self.assertIn(phrase, wp.scene_failure())

    def test_foreground_only_never_searches_for_wechat(self):
        w = self.w
        w.z[w.root] = w.other
        self.assertEqual(wp.work_hwnd(), w.root)
        self.assertFalse(wp._assistant_foreground())
        self.assertEqual(wp.scene_window()[:5], (w.root, w.pid, w.tid, (17 << 32) | w.birth, w.image))
        for blocked in (w.hidden, w.mini, w.cloak, w.disabled):
            blocked.add(w.root)
            self.assertEqual(wp.work_hwnd(), 0)
            self.rejected('禁用' if blocked is w.disabled else '隐藏')
            blocked.clear()
        w.image = 'Explorer.EXE'
        self.rejected('系统')
        self.assertEqual(wp.work_hwnd(), 0)
        self.assertFalse(w.walks)

    def test_own_bar_only_skips_confirmed_non_work_layers(self):
        w = self.w
        w.behind(w.helper, w.tray, w.hint, w.root, w.other)
        self.assertTrue(wp._assistant_foreground())
        for ignored in (w.hidden, w.mini, w.cloak):
            ignored.add(w.hint)
            self.assertEqual(wp.work_hwnd(), w.root)
            self.assertEqual(wp.scene_window()[0], w.root)
            ignored.clear()
        w.extra[w.hint] = 0x080000A0
        self.assertEqual(wp.work_hwnd(), w.root)
        w.names[w.hint] = 'tooltips_class32'
        w.extra[w.hint] = 0x08000000
        self.assertEqual(wp.work_hwnd(), w.root)
        self.assertNotIn(w.root, w.walks)
        w.pids[w.tray] += 1  # a class name alone is not proof of a taskbar
        self.assertEqual(wp.work_hwnd(), 0)
        self.rejected('系统')

    def test_no_walk_past_unrelated_or_unsupported_visible_app(self):
        w = self.w
        w.image = 'Weixin.exe'
        w.behind(w.hint, w.root)
        for ex in (0, 8, 0x20, 0x80, 0x80000, 0x08000000, 0x08000080):
            w.extra[w.hint] = ex
            with mock.patch.object(w, 'OpenProcess', return_value=0):
                self.assertEqual(wp.work_hwnd(), 0)
                self.rejected('权限')
        self.assertNotIn(w.hint, w.walks)
        self.assertFalse(w.open)

    def test_assistant_alone_cycle_and_unsafe_foreground(self):
        w = self.w
        w.behind(w.helper, w.bar)
        self.assertEqual(wp.work_hwnd(), 0)
        self.rejected('助手')
        w.behind(w.root)
        w.owners[w.bar] = w.helper
        self.assertFalse(wp._assistant_foreground())
        self.assertEqual(wp.work_hwnd(), 0)
        self.rejected('弹窗')
        w.owners.clear()
        w.capture = w.bar
        self.assertFalse(wp._assistant_foreground())
        self.assertEqual(wp.work_hwnd(), 0)
        self.rejected('焦点')
        w.capture = w.focus = 0
        self.rejected('焦点')
        w.active = None
        self.rejected('没有前台')

    def test_wechat_special_path_never_opens_generic_coordinates(self):
        w = self.w
        w.names[w.root] = 'Qt51514QWindowIcon'
        for image in ('Weixin.exe', 'WeChat.exe'):
            w.image = image
            for style in (0x90000000, 0x10CF0000):
                w.styles[w.root] = style
                self.assertEqual(wp.work_hwnd(), w.root)
                self.rejected('微信自绘')
                with self.assertRaisesRegex(RuntimeError, '微信'):
                    wp.bind(120, 160, kind='click')
            w.behind(w.helper, w.root)
            self.assertEqual(wp.work_hwnd(), w.root)
            self.rejected('通用视觉点击')

    def test_unsupported_style_owned_hung_and_dpi_have_specific_failures(self):
        w = self.w
        for extra in (8, 0x20, 0x80, 0x80000, 0x400000, 0x08000000):
            with mock.patch.dict(w.extra, {w.root: extra}):
                self.rejected('样式')
        with mock.patch.dict(w.styles, {w.root: 0x90000000}):
            self.rejected('样式')
        with mock.patch.dict(w.owners, {w.root: w.other}):
            self.rejected('弹窗')
            self.assertEqual(wp.work_hwnd(), 0)
        with mock.patch.object(w, 'GetClientRect', return_value=True):
            self.assertEqual(wp.work_hwnd(), 0)
            self.rejected('大小')
        for fn, result, detail in [('OpenProcess', 0, '权限'), ('DwmGetWindowAttribute', -1, '可见'),
                                   ('GetDpiForWindow', 0, '缩放'), ('GetThreadDpiAwarenessContext', 1, '缩放'),
                                   ('IsHungAppWindow', True, '无响应'), ('ClientToScreen', False, '位置')]:
            with self.subTest(fn=fn), mock.patch.object(w, fn, return_value=result):
                self.rejected(detail)

    def test_focus_and_bar_neighbor_rechecked_after_geometry(self):
        w = self.w

        def switch(h):
            w.active = w.focus = w.other
            return 144

        with mock.patch.object(w, 'GetDpiForWindow', side_effect=switch):
            self.rejected('切换')
        w.behind(w.root)

        def reorder(h):
            w.behind(w.other, w.root)
            return 144

        with mock.patch.object(w, 'GetDpiForWindow', side_effect=reorder):
            self.rejected('切换')

    def test_only_paint_and_taskbar_flags_ignored_in_scene_not_dispatch(self):
        w = self.w
        before = wp.scene_window()
        self.assertEqual(len(before), 7)
        token = wp.bind(120, 160, kind='click')
        w.extra[w.root] = 0x02040000
        self.assertEqual(wp.scene_window(), before)
        self.assertTrue(wp.belongs_to_scene(wp.bind(120, 160, kind='click'), before))
        self.assertFalse(wp.matches(token, 120, 160))
        for attr, value in [('birth', 44), ('tid', 13), ('dpi', 96), ('image', 'other.exe')]:
            with mock.patch.object(w, attr, value):
                self.assertNotEqual(wp.scene_window(), before)
        with mock.patch.dict(w.origin, {w.root: (50, 51)}):
            self.assertNotEqual(wp.scene_window(), before)
        with mock.patch.dict(w.styles, {w.root: w.styles[w.root] ^ 0x01000000}):
            self.assertNotEqual(wp.scene_window(), before)
        w.extra[w.root] = 0
        self.assertTrue(wp.matches(token, 120, 160))
        w.hit = lambda *_: w.other
        self.assertFalse(wp.matches(token, 120, 160))

    def test_failure_is_static_thread_local_and_reset_on_success(self):
        w = self.w
        with mock.patch.object(w, 'OpenProcess', side_effect=PermissionError('SECRET')):
            self.rejected('权限')
        first = wp.scene_failure()
        self.assertNotIn('SECRET', first)
        received = []

        def worker():
            received.append(wp.scene_failure())
            with mock.patch.object(w, 'GetClassNameW', side_effect=RuntimeError('SECRET')):
                received.extend((wp.work_hwnd(), wp.scene_failure()))

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        self.assertEqual(received[:2], ['', 0])
        self.assertNotIn('SECRET', received[2])
        self.assertTrue(received[2])
        self.assertEqual(first, wp.scene_failure())
        self.assertEqual(wp.work_hwnd(), w.root)
        self.assertEqual(wp.scene_failure(), '')
        self.assertIsNotNone(wp.scene_window())
        self.assertEqual(wp.scene_failure(), '')


if __name__ == '__main__':
    unittest.main()
