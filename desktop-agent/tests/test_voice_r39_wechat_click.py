"""Pure fake UIA, fake windows and synthetic title strips. No live desktop."""
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wechat_session as wx
import wechat_uia as ui
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows
from test_voice_r37_wechat_uia import Node


NAME = '合成目标组'
PATH = r'c:\program files\tencent\weixin\weixin.exe'


class ClickTests(unittest.TestCase):
    def setUp(self):
        mock = self.enterContext
        w = self.w = FakeWindows()
        w.dpi = 96
        w.image = 'Weixin.exe'
        w.names = {w.root: 'Qt51514QWindowIcon', w.leaf: 'OtherQtRenderer'}
        w.styles = {w.root: 0x90000000, w.leaf: 0}
        w.origin = {w.root: (-900, 40), w.leaf: (-860, 88)}
        mock(patch.object(wp, '_native', return_value=(w, w, w)))
        self.adjacent = mock(patch.object(wp, 'wechat_work_hwnd', return_value=0, create=True))
        self.assistant = mock(patch.object(wp, '_assistant_foreground', return_value=False))
        self.work = mock(patch.object(wp, 'work_hwnd', return_value=0))
        self.row_info = NS(pid=w.pid, image=PATH, minimized=False)
        def activate_main(h):
            w.active, w.focus = int(h), w.leaf
        api = NS(foreground=lambda: w.active,
                 window=lambda h: self.row_info if h == w.root else None,
                 handles=lambda: [w.root], activate=Mock(side_effect=activate_main))
        self.api = api
        mock(patch.object(wx.app_launch, '_Windows', return_value=api))
        mock(patch.object(wx.app_launch, '_installations', return_value={PATH: 'wechat'}))
        self.target, reason = wx.bind_target()
        self.assertIsNotNone(self.target, reason)
        self.stop = Mock(return_value=False)
        self.crop = mock(patch.object(wx, '_crop', side_effect=AssertionError('no capture')))
        self.send = mock(patch.object(wx, '_deliver', side_effect=AssertionError('no WM')))
        self.scan = mock(patch.object(wx, '_scan', side_effect=AssertionError('no OCR')))
        for module in (wx, ui):
            mock(patch.object(module, 'time', monotonic=lambda: w.now, sleep=w.sleep))

        def node(*args, **kwargs):
            n = Node(*args, **kwargs)
            n.ProcessId = w.pid
            return n

        self.root = node('Window', box=(-900, 40, 100, 940))
        self.root.NativeWindowHandle = w.root
        self.sessions = self.root.add(node('List', 'session_list', (-820, 100, -600, 900)))
        self.row = self.sessions.add(node('ListItem', 'session_item_' + NAME, (-820, 150, -600, 216)))
        self.row.GetPropertyValue = Mock(side_effect=AssertionError('no pattern query'))
        self.row.GetPattern = Mock(side_effect=AssertionError('no Select or Invoke'))
        self.title = self.root.add(node('Text', ui._TITLE, (-562, 53, -390, 85), title='其他合成标题'))
        self.auto = NS(ControlFromHandle=Mock(return_value=self.root), ControlFromPoint=Mock(return_value=self.row))
        self.backend = NS(auto=self.auto, _run_in_uia_thread=lambda fn, timeout: fn())
        mock(patch.object(ui, '_backend', return_value=self.backend))
        self.down = []
        self.click = Mock(side_effect=self.deliver)

    def tearDown(self):
        self.row.GetPropertyValue.assert_not_called()
        self.row.GetPattern.assert_not_called()
        self.assertEqual(self.row.reads, 0)
        self.assertFalse(self.w.sent)
        self.send.assert_not_called()
        self.assertEqual(self.w.open, self.w.closed)

    def deliver(self, x, y, check):
        if not check() or not check():  # before move and immediately before DOWN
            return False
        self.down.append((x, y))
        self.title.title = NAME + ' （31）'
        return True

    def select(self, visual=True):
        self.click.reset_mock()
        r = wx.run(NAME, self.target, self.stop, allow_visual=visual, physical_click=self.click)
        self.assertEqual(r['ok'], r['verified'])
        self.assertEqual(r['attempted'], self.click.called, r)
        self.assertLessEqual(self.click.call_count, 1)
        self.assertNotIn(NAME, repr(r))
        self.assertNotIn('私密', repr(r))
        self.assertNotIn(PATH, repr(r))
        return r

    def test_default_binding_is_strict_but_explicit_named_request_activates_verified_main(self):
        self.w.active = self.w.other  # another app owns the foreground
        self.assertIsNone(wx.bind_target()[0])
        self.api.activate.assert_not_called()
        target, reason = wx.bind_target(activate=True)
        self.assertEqual(target, self.target, reason)
        self.api.activate.assert_called_once_with(self.w.root)
        self.assertEqual(self.w.active, self.w.root)

    def test_uia_absolute_screen_point_no_pattern_and_no_pixels(self):
        result = self.select(visual=False)
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['method'], 'wechat_uia_physical')
        self.assertEqual(self.down, [(-710, 183)])
        self.assertFalse(self.click.call_args.args[2]())  # expired callback
        self.assertFalse(self.select()['attempted'])  # already there
        self.crop.assert_not_called()

    def test_ambiguous_missing_partial_or_obstructed_never_uses_ocr(self):
        for prop, value in [('IsOffscreen', True), ('IsEnabled', False), ('IsPassword', True),
                            ('box', (-820, 145, -600, 940)), ('AutomationId', 'session_item_' + NAME + '备用')]:
            with self.subTest(prop=prop), patch.object(self.row, prop, value):
                r = self.select()
                self.assertFalse(r['ok'] or r['attempted'])
        other = Node('ListItem', self.row.AutomationId, self.row.box)
        other.ProcessId = self.w.pid
        self.sessions.add(other)
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_AMBIGUOUS')
        self.sessions.nodes.pop()
        self.auto.ControlFromPoint.return_value = None
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_OBSCURED')
        self.crop.assert_not_called()

    def test_final_uia_check_is_live_same_thread_and_sticky(self):
        w = self.w
        for obj, prop, value in [(self.row, 'rid', (17,)), (self.row, 'ClassName', 'recycled'),
                                 (self.row, 'box', (-820, 151, -600, 217)), (self.sessions, 'nodes', []),
                                 (self.sessions, 'rid', (18,)), (self.sessions, 'ClassName', 'new'),
                                 (self.root, 'rid', (19,)), (self.row_info, 'image', r'c:\other\weixin.exe'),
                                 (w, 'capture', w.leaf), (w, 'child_id', 83), (w, 'birth', 27),
                                 (w, 'tid', 900), (w, 'pid', w.pid + 1), (w, 'dpi', 144),
                                 (w, 'hit', lambda *args: None), (self.stop, 'side_effect', lambda: True),
                                 (self.auto, 'ControlFromPoint', lambda *args: None), (w, 'now', 7.0)]:
            def changed(x, y, check):
                old = getattr(obj, prop)
                try:
                    setattr(obj, prop, value)
                    checks.append(check())
                finally:
                    setattr(obj, prop, old)
                checks.append(check())
                return True  # even a buggy callback cannot report success
            with self.subTest(prop=prop):
                checks = []
                self.click.side_effect = changed
                self.assertFalse(self.select()['ok'])
                self.assertEqual(checks, [False, False])
        self.crop.assert_not_called()

    def test_cross_thread_check_never_touches_sta(self):
        checks = []
        def cross(x, y, check):
            t = threading.Thread(target=lambda: checks.append(check()))
            t.start(); t.join(1)
            return True
        self.click.side_effect = cross
        self.assertFalse(self.select()['ok'])
        self.assertEqual(checks, [False])

    def test_late_duplicate_or_native_cover_before_press(self):
        def duplicate(x, y, check):
            if not check():
                return False
            other = Node('ListItem', self.row.AutomationId, self.row.box)
            other.ProcessId = self.w.pid
            self.sessions.add(other)
            return self.deliver(x, y, check)
        self.click.side_effect = duplicate
        self.assertFalse(self.select()['ok'])
        self.assertFalse(self.down)
        self.sessions.nodes.pop()
        with patch.object(self.w, 'ChildWindowFromPointEx', return_value=self.w.other):
            self.assertFalse(self.select()['attempted'])
        self.crop.assert_not_called()

    def test_ambiguous_callback_does_not_retry_or_use_ocr(self):
        for send in (lambda x, y, check: True, lambda x, y, check: check() and False,
                     lambda x, y, check: check(), RuntimeError('私密')):
            self.click.side_effect = send
            r = self.select()
            self.assertTrue(r['attempted']); self.assertFalse(r['ok'])
        self.crop.assert_not_called()

    def test_timeout_or_stop_even_after_receipt_and_matching_title(self):
        for reason in ('timeout', 'stop', 'change'):
            def late(x, y, check):
                delivered = self.deliver(x, y, check)
                if reason == 'stop':
                    self.stop.return_value = True
                elif reason == 'timeout':
                    self.w.now += ui._TIMEOUT
                else:
                    self.w.names[self.w.leaf] = 'Replaced'
                return delivered
            self.stop.return_value = False
            self.title.title = ''
            self.click.side_effect = late
            r = self.select()
            self.assertTrue(r['attempted']); self.assertFalse(r['ok'])
            self.assertEqual(bool(r.get('cancelled')), reason == 'stop')
        self.crop.assert_not_called()

    def test_worker_timeout_never_runs_queued_callback(self):
        def queue(fn, timeout):
            self.late = fn
            raise TimeoutError('私密')
        self.backend._run_in_uia_thread = queue
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_UIA_TIMEOUT')
        self.late()
        self.auto.ControlFromHandle.assert_not_called()
        self.click.assert_not_called(); self.crop.assert_not_called()

    def test_timeout_after_worker_dispatch_keeps_attempted_and_no_second_click(self):
        def lost_receipt(fn, timeout):
            fn()
            raise TimeoutError('私密')
        self.backend._run_in_uia_thread = lost_receipt
        r = self.select()
        self.assertEqual(r['error_code'], 'E_WECHAT_UIA_TIMEOUT')
        self.assertTrue(r['attempted'])
        self.assertEqual(len(self.down), 1)
        self.crop.assert_not_called()

    def test_missing_or_unsafe_non_dispatch_receipt_never_allows_ocr(self):
        for extra in ({}, {'attempted': True}, {'attempted': False, 'error_code': 'E_WECHAT_UIA_PATTERN'},
                      {'attempted': False, 'cancelled': True}, {'attempted': False, 'fallback_safe': False}):
            result = {'ok': False, 'verified': False, 'fallback_safe': True,
                      'error_code': 'E_WECHAT_UIA_EMPTY', **extra}
            with patch.object(ui, 'select_session', return_value=result):
                self.assertEqual(wx.run(NAME, self.target, self.stop, physical_click=self.click), result)
        self.crop.assert_not_called(); self.click.assert_not_called()

    def test_verified_adjacent_work_window_and_late_replacement(self):
        self.w.active = self.w.other
        self.w.focus = 0
        self.assertIsNone(wx.bind_target()[0])
        self.adjacent.return_value = self.w.root
        self.assertEqual(wx.bind_target()[0], self.target)
        self.assertTrue(self.select()['ok'])
        self.adjacent.side_effect = [self.w.root, 0]
        self.assertIsNone(wx.bind_target()[0])
        self.adjacent.reset_mock()
        self.assistant.return_value = True
        # r40: own bar + unusable first work window may consult the strict
        # visible-WeChat resolver; it still refuses when that returns nothing.
        self.assertIsNone(wx.bind_target()[0])
        self.assertTrue(self.adjacent.called)
        self.adjacent.reset_mock()
        self.work.return_value = self.w.root
        self.assertEqual(wx.bind_target()[0], self.target)
        self.work.side_effect = [self.w.root, 0]
        self.assertIsNone(wx.bind_target()[0])
        self.adjacent.assert_not_called()

    def visual_list(self, *, avatar=74, divider=315):
        self.auto.ControlFromHandle.return_value = None
        img = Image.new('RGB', (1000, 900), '#f5f5f5')
        d = ImageDraw.Draw(img)
        d.rectangle((divider, 0, 999, 899), fill='white')
        for y in (68, 134, 200):
            d.rectangle((avatar, y, avatar+39, y+39), fill='#247bc8')
            d.rectangle((avatar+50, y+2, avatar+105, y+15), fill='#111111')
        self.crop.side_effect = lambda _, box: img.crop(box)
        titles = iter(['其他组', NAME, '模拟小组'])
        def scan(tile, stop):
            name = self.title.title if tile.height > 30 else next(titles)
            return [(name, 7, 6, 63, 20)]
        self.scan.side_effect = scan
        return img

    def test_ocr_click_on_name_after_hover_and_verify_title(self):
        for avatar, divider in [(74, 315), (90, 568), (64, 270)]:
            with self.subTest(avatar=avatar):
                self.title.title = ''
                img = self.visual_list(avatar=avatar, divider=divider)
                def hover(x, y, check):
                    d = ImageDraw.Draw(img)
                    d.rectangle((avatar+40, 126, divider-1, 182), fill='#dedede')
                    d.rectangle((avatar+50, 136, avatar+105, 149), fill='#111111')
                    return self.deliver(x, y, check)
                self.click.side_effect = hover
                r = self.select()
                self.assertTrue(r['ok'], r)
                self.assertEqual(r['method'], 'wechat_local_ocr_physical')
                self.assertEqual(self.down[-1], (-900+avatar+78, 40+143))

    def test_ocr_fail_closed_when_disabled_duplicate_or_unverified(self):
        self.visual_list()
        self.assertEqual(self.select(visual=False)['error_code'], 'E_WECHAT_VISUAL_DISABLED')
        self.crop.assert_not_called()
        self.scan.side_effect = None
        self.scan.return_value = [(NAME, 7, 6, 63, 20)]
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_AMBIGUOUS')
        self.visual_list()
        self.click.side_effect = lambda x, y, check: check()
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_UNVERIFIED')
        self.click.assert_called_once()

    def test_ocr_final_guard_rejects_changed_ink_other_rows_timeout_and_stop(self):
        for reason in ('changed', 'duplicate', 'timeout', 'stop'):
            img = self.visual_list()
            def mutate(x, y, check):
                if reason == 'changed':
                    img.putpixel((145, 140), (250, 250, 250))
                elif reason == 'duplicate':
                    img.putpixel((145, 75), (250, 250, 250))
                elif reason == 'timeout':
                    self.w.now += 8
                else:
                    self.stop.return_value = True
                return self.deliver(x, y, check)
            self.click.side_effect = mutate
            r = self.select()
            self.assertFalse(r['ok']); self.assertTrue(r['attempted'])
            self.assertEqual(bool(r.get('cancelled')), reason == 'stop')
            self.assertFalse(self.down)

    def test_ocr_does_not_act_on_slow_last_strip_or_accept_late_title(self):
        for late in (3, 5):
            self.visual_list()
            self.title.title = ''
            scan = self.scan.side_effect
            def slow(tile, stop):
                if self.scan.call_count == late:
                    self.w.now += 8
                return scan(tile, stop)
            self.scan.reset_mock()
            self.scan.side_effect = slow
            result = self.select()
            self.assertEqual(result['error_code'], 'E_WECHAT_OCR_TIMEOUT')
            self.assertEqual(result['attempted'], late == 5)


if __name__ == '__main__':
    unittest.main()
