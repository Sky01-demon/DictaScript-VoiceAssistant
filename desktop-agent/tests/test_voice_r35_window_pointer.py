"""Synthetic Win32 records only. No desktop, DLL, target app or input device."""
from __future__ import annotations

import ctypes as C
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import window_pointer as wp


class FakeWindows:
    root = 0x12345678001 if C.sizeof(C.c_void_p) == 8 else 101
    leaf = root + 1
    other = root + 2

    def __init__(self):
        self.pid = os.getpid() + 77
        self.tid = 700
        self.birth = 23
        self.image = 'notepad.exe'
        self.child_id = 12
        self.names = {self.root: 'Notepad', self.leaf: 'Edit'}
        self.origin = {self.root: (40, 50), self.leaf: (100, 150)}
        self.styles = {self.root: 0x10CF0000, self.leaf: 0x50000004}
        self.extra = {self.root: 0, self.leaf: 0}
        self.hit = lambda x, y: self.leaf
        self.active, self.focus, self.capture = self.root, self.leaf, 0
        self.sent, self.open, self.closed = [], [], []
        self.handle_send = lambda msg: 1
        self.dpi = 144
        self.now, self.waits = 0., []

    def sleep(self, s):
        self.waits.append(s)
        self.now += s

    def OpenProcess(self, access, inherit, pid):
        if (access, inherit, pid) != (0x1000, False, self.pid):
            raise AssertionError('Only the bound client with limited query rights')
        self.open.append(pid)
        return pid

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True

    def GetProcessTimes(self, handle, born, *times):
        born._obj.dwLowDateTime = self.birth
        born._obj.dwHighDateTime = 17
        return True

    def QueryFullProcessImageNameW(self, handle, flags, buf, size):
        buf.value = 'C:\\FakeApp\\' + self.image
        size._obj.value = len(buf.value)
        return True

    def IsWindow(self, hwnd):
        return hwnd in self.names

    IsWindowVisible = IsWindowEnabled = IsWindow

    def IsIconic(self, hwnd):
        return False

    IsHungAppWindow = IsIconic

    def GetClassNameW(self, hwnd, buf, count):
        buf.value = self.names[hwnd]
        return len(buf.value)

    def GetWindowThreadProcessId(self, hwnd, pid):
        pid._obj.value = self.pid
        return self.tid

    def GetAncestor(self, hwnd, what):
        return self.root if what == 2 or hwnd == self.leaf else None

    def GetWindow(self, hwnd, what):
        return None

    def GetDlgCtrlID(self, hwnd):
        return self.child_id

    def GetWindowLongW(self, hwnd, what):
        return (self.styles if what == -16 else self.extra)[hwnd]

    def GetDpiForWindow(self, hwnd):
        return self.dpi

    def GetThreadDpiAwarenessContext(self):
        return 2

    def GetWindowDpiAwarenessContext(self, hwnd):
        return 2

    def GetAwarenessFromDpiAwarenessContext(self, ctx):
        return ctx

    def DwmGetWindowAttribute(self, hwnd, what, value, size):
        return 0

    def GetClientRect(self, hwnd, rect):
        rect._obj.right, rect._obj.bottom = (1000, 900) if hwnd == self.root else (500, 400)
        return True

    def ClientToScreen(self, hwnd, pt):
        pt._obj.x, pt._obj.y = self.origin[hwnd]
        return True

    def ScreenToClient(self, hwnd, pt):
        x, y = self.origin[hwnd]
        pt._obj.x -= x
        pt._obj.y -= y
        return True

    def ChildWindowFromPointEx(self, hwnd, pt, flags):
        return self.leaf if flags == 1 else self.other

    def MonitorFromPoint(self, pt, fallback):
        return 9 if fallback == 0 else None

    def WindowFromPhysicalPoint(self, pt):
        return self.hit(pt.x, pt.y)

    def GetForegroundWindow(self):
        return self.active

    def GetGUIThreadInfo(self, tid, gui):
        gui._obj.active, gui._obj.focus, gui._obj.capture = self.active, self.focus, self.capture
        return True

    def SendMessageTimeoutW(self, hwnd, msg, wp_, lp, flags, ms, result):
        self.sent.append((hwnd, msg, wp_, lp))
        if hwnd != self.leaf or flags != 0x23 or ms != 80:
            raise AssertionError('Unexpected target, flags or timeout')
        result._obj.value = 0  # A valid LRESULT, not evidence of application state.
        return self.handle_send(msg)


class WindowPointerTests(unittest.TestCase):
    start = (120, 160)

    def setUp(self):
        w = self.win = FakeWindows()
        self.native = self.enterContext(mock.patch.object(wp, '_native', return_value=(w, w, w)))
        self.enterContext(mock.patch.object(wp, 'time', monotonic=lambda: w.now, sleep=w.sleep))
        self.points = []

    def tearDown(self):
        self.assertEqual(self.win.open, self.win.closed)
        self.assertFalse(wp._BUSY.locked())

    def bind(self, kind='click'):
        return wp.bind(*self.start, kind=kind)

    def send(self, token, points=None, stop=lambda: False, callback=None, **extra):
        action = {'action': token.kind, **extra}
        return wp.dispatch(token, action, points or [self.start], stop,
                           callback or (lambda x, y: self.points.append((x, y))))

    def messages(self):
        return [m[1] for m in self.win.sent]

    def test_no_native_access_for_move_or_invalid_input(self):
        for args in [(120, 160, 'move'), (1.0, 2, 'click'), (True, 2, 'scroll'), (1, -32769, 'drag')]:
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                wp.bind(args[0], args[1], kind=args[2])
        self.native.assert_not_called()

    def test_ctypes_prototypes_use_pointer_width_and_no_input_or_activation_api(self):
        libraries = {name: mock.Mock() for name in ('user32', 'kernel32', 'dwmapi')}
        self.assertEqual(C.sizeof(wp._Gui), 72 if C.sizeof(C.c_void_p) == 8 else 48)
        with mock.patch.object(C, 'WinDLL', side_effect=lambda name, **_: libraries[name]):
            u, k, _ = self.loader()
        self.assertIs(u.WindowFromPhysicalPoint.restype, C.c_void_p)
        self.assertIs(k.OpenProcess.restype, C.c_void_p)
        self.assertIs(u.SendMessageTimeoutW.restype, C.c_ssize_t)
        self.assertEqual(u.SendMessageTimeoutW.argtypes[2:4], (C.c_size_t, C.c_ssize_t))
        self.assertEqual(u.SendMessageTimeoutW.argtypes[-1], C.POINTER(C.c_size_t))
        for name in ('SendInput', 'PostMessageW', 'SetFocus', 'SetForegroundWindow', 'SetCursorPos',
                     'SetCapture', 'AttachThreadInput', 'SetWindowPos', 'SendMessageW', 'mouse_event'):
            self.assertNotIn(name, u._mock_children)

    loader = staticmethod(wp._native.__wrapped__)

    def test_bind_without_focus_locks_full_target_not_foreground(self):
        w = self.win
        token = self.bind()
        self.assertEqual((token.hwnd, token.root, token.pid), (w.leaf, w.root, w.pid))
        self.assertEqual(token.created, (17 << 32) | w.birth)
        w.active = w.focus = w.other
        self.assertTrue(wp.matches(token, 150, 185))
        for name, value in [('birth', 24), ('tid', 55), ('pid', w.pid + 1), ('image', 'other.exe'),
                            ('child_id', 99), ('dpi', 96), ('hit', lambda x, y: w.other)]:
            with self.subTest(name=name), mock.patch.object(w, name, value):
                self.assertFalse(wp.matches(token, *self.start))
        for obj, value in [(w.names, 'Scintilla'), (w.origin, (99, 150)), (w.styles, 0x50000024)]:
            with mock.patch.dict(obj, {w.leaf: value}):
                self.assertFalse(wp.matches(token, *self.start))
        self.assertFalse(w.sent)

    def test_shell_assistant_password_and_system_targets_rejected(self):
        w = self.win
        for name in ['Progman', 'WorkerW', 'SHELL_TRAYWND', 'Shell_SecondaryTrayWnd', 'Start',
                     '#32768', '#32770', 'Windows.UI.Core.CoreWindow', 'ApplicationFrameWindow']:
            with self.subTest(name=name), mock.patch.dict(w.names, {w.root: name}), self.assertRaises(RuntimeError):
                self.bind()
        for exe in ['Explorer.exe', 'StartMenuExperienceHost.exe', 'DictaScript 语音助手.exe',
                    'DictaScript-Voice-CLI.exe', 'ShellExperienceHost.exe', 'ApplicationFrameHost.exe']:
            with self.subTest(exe=exe), mock.patch.object(w, 'image', exe), self.assertRaises(RuntimeError):
                self.bind()
        with mock.patch.object(w, 'pid', os.getpid()), self.assertRaises(RuntimeError):
            self.bind()
        with mock.patch.dict(w.styles, {w.leaf: w.styles[w.leaf] | 0x20}), self.assertRaisesRegex(RuntimeError, '密码'):
            self.bind('scroll')
        self.assertFalse(w.sent)

    def test_disabled_owned_cloaked_overlay_missing_permissions_fail_closed(self):
        w = self.win
        for fn, value in [('IsWindowVisible', False), ('IsWindowEnabled', False), ('IsIconic', True),
                          ('IsHungAppWindow', True), ('GetWindow', w.other), ('GetDpiForWindow', 0),
                          ('DwmGetWindowAttribute', -1), ('MonitorFromPoint', None), ('OpenProcess', None),
                          ('GetProcessTimes', False), ('QueryFullProcessImageNameW', False),
                          ('ChildWindowFromPointEx', w.other), ('GetThreadDpiAwarenessContext', 0),
                          ('ScreenToClient', False), ('ClientToScreen', False), ('WindowFromPhysicalPoint', None)]:
            with self.subTest(fn=fn), mock.patch.object(w, fn, return_value=value), self.assertRaises(RuntimeError):
                self.bind()
        for ex in (8, 0x20, 0x80, 0x80000, 0x400000, 0x8000000):
            with mock.patch.dict(w.extra, {w.root: ex}), self.assertRaises(RuntimeError):
                self.bind()
        for x, y in [(99, 150), (100, 149), (600, 550), (599, 550), (600, 549)]:
            with self.assertRaises(RuntimeError):
                wp.bind(x, y, kind='click')
        self.assertFalse(w.sent)

    def test_transparent_chromium_render_child_allowed_but_transparent_root_still_rejected(self):
        w = self.win
        # Chrome/Edge expose WS_EX_TRANSPARENT on Chrome_RenderWidgetHostHWND
        # for paint ordering only (not layered => not click-through). Rejecting
        # 0x20 on children made every browser click fail E_POINTER_TARGET.
        with mock.patch.dict(w.extra, {w.leaf: 0x20}):
            token = self.bind()
            self.assertTrue(wp.matches(token, *self.start))
        with mock.patch.dict(w.extra, {w.root: 0x20}), self.assertRaises(RuntimeError):
            self.bind()

    def test_bind_for_uia_but_no_untrusted_click_through(self):
        w = self.win
        for cls in ['Button', 'ListBox', 'CustomCanvas', 'ComboBox', 'Chrome_RenderWidgetHostHWND']:
            with mock.patch.dict(w.names, {w.leaf: cls}):
                self.assertEqual(self.send(self.bind())['error_code'], 'E_WINDOW_UNSUPPORTED')
        w.focus = w.other
        self.assertFalse(self.send(self.bind())['ok'])
        w.active, w.focus = w.other, w.other
        self.assertFalse(self.send(self.bind())['ok'])
        for flag in ['target_is_password', 'to_target_is_password', 'sensitive']:
            self.assertFalse(self.send(self.bind('scroll'), **{flag: True})['ok'])
        self.assertFalse(w.sent)

    def test_only_single_left_click_in_client_space_and_no_business_receipt(self):
        w = self.win
        receipt = self.send(self.bind(), msg=0x10, hwnd=w.other, wparam=1234, lparam=4321)
        self.assertTrue(receipt['ok'])
        self.assertFalse(receipt['verified'])
        self.assertIn('未核实', receipt['detail'])
        self.assertEqual(receipt['method'], 'window_message')
        self.assertEqual(w.sent, [(w.leaf, 0x201, 1, 10 << 16 | 20), (w.leaf, 0x202, 0, 10 << 16 | 20)])
        self.assertEqual(self.points, [self.start])

    def test_scroll_uses_signed_screen_point_and_correct_notches_in_background(self):
        w = self.win
        w.active, w.focus = w.other, w.other
        w.origin = {w.root: (-300, -250), w.leaf: (-220, -190)}
        w.image = 'msedge.exe'
        w.names = {w.root: 'Chrome_WidgetWin_1', w.leaf: 'Chrome_RenderWidgetHostHWND'}
        self.start = (-170, -80)
        packed = ((-80 & 0xFFFF) << 16) | (-170 & 0xFFFF)
        token = self.bind('scroll')
        for direction, msg, delta in [('up', 0x20A, 120), ('down', 0x20A, -120),
                                      ('left', 0x20E, -120), ('right', 0x20E, 120)]:
            w.sent.clear()
            self.assertTrue(self.send(token, direction=direction, amount=3)['ok'])
            self.assertEqual(w.sent, [(w.leaf, msg, (delta & 0xFFFF) << 16, packed)] * 3)

    def test_reject_invalid_action_and_path_without_partial_delivery(self):
        click, drag, wheel = self.bind(), self.bind('drag'), self.bind('scroll')
        a = self.start
        for token, args in [(click, {'action': 'drag'}), (click, {'button': 'right'}), (click, {'clicks': 2}),
                            (wheel, {'amount': 11}), (wheel, {'direction': 'sideways'}), (drag, {}),
                            (wheel, {'points': [a, a]}), (click, {'points': [(121, 160)]}),
                            (drag, {'points': [a, a]}), (drag, {'points': [a, (33000, 165)]}),
                            (drag, {'points': [a, (30000, 165)]}), (drag, {'points': [a] * 402})]:
            with self.subTest(args=args):
                self.assertFalse(self.send(token, **args)['ok'])
        self.assertFalse(self.win.sent)

    def test_classic_paint_drag_checks_interpolation_and_preserves_corner(self):
        w = self.win
        w.image = 'mspaint.exe'
        w.names = {w.root: 'MSPaintApp', w.leaf: 'MSPaintView'}
        p = [self.start, (140, 160), (140, 176)]
        r = self.send(self.bind('drag'), p, duration=100, hold_ms=80)
        self.assertTrue(r['ok'])
        self.assertEqual(self.messages(), [0x201] + [0x200] * 5 + [0x202])
        self.assertEqual(self.points, [self.start, (127, 160), (133, 160), (140, 160), (140, 168), (140, 176)])
        self.assertEqual(w.sent[-1], (w.leaf, 0x202, 0, 26 << 16 | 40))
        self.assertTrue(all(msg[2] == 1 for msg in w.sent[:-1]))
        self.assertLessEqual(max(w.waits), .015)
        self.assertAlmostEqual(w.now, .180)

    def test_partial_obstruction_prevents_down_even_when_endpoints_match(self):
        w = self.win
        w.hit = lambda x, y: w.other if 140 < x < 150 else w.leaf
        r = self.send(self.bind('drag'), [self.start, (180, 160)])
        self.assertFalse(r['ok'])
        self.assertFalse(w.sent)

    def test_obstruction_after_down_releases_last_known_client_point(self):
        w = self.win
        def moved(x, y):
            if x > self.start[0]:
                w.hit = lambda *pt: w.other
        r = self.send(self.bind('drag'), [self.start, (144, 160)], callback=moved)
        self.assertFalse(r['ok'])
        self.assertEqual(self.messages(), [0x201, 0x200, 0x202])
        self.assertEqual(w.sent[-1], (w.leaf, 0x202, 0, 10 << 16 | 28))

    def test_focus_change_after_down_or_after_final_message_aborts(self):
        w = self.win
        for change_msg, attr in [(0x201, 'active'), (0x201, 'capture'), (0x202, 'focus'), (0x20A, 'active')]:
            w.sent.clear()
            def send(msg):
                if msg == change_msg:
                    setattr(w, attr, w.other)
                return 1
            with self.subTest(change_msg=change_msg, attr=attr), mock.patch.object(w, attr, getattr(w, attr)):
                w.handle_send = send
                wheel = change_msg == 0x20A
                r = self.send(self.bind('scroll' if wheel else 'click'))
                self.assertEqual(r['error_code'], 'E_WINDOW_FOCUS')
                self.assertEqual(self.messages(), [0x20A] if wheel else [0x201, 0x202])

    def test_ambiguous_timeout_or_exception_never_retries_but_attempts_one_up(self):
        w = self.win
        for failure in (0x201, 0x200, 0x202, 0x20A):
            for raises in (True, False):
                w.sent.clear()
                def send(msg):
                    if msg == failure and raises:
                        raise OSError('synthetic')
                    return msg != failure
                w.handle_send = send
                if failure == 0x20A:
                    r = self.send(self.bind('scroll'), amount=8)
                else:
                    r = self.send(self.bind('drag'), [self.start, (136, 160)])
                self.assertFalse(r['ok'])
                self.assertFalse(r['verified'])
                self.assertEqual(self.messages().count(failure), 1)
                self.assertEqual(self.messages().count(0x202), int(failure != 0x20A))
                if failure == 0x202:
                    self.assertEqual(r['error_code'], 'E_WINDOW_RELEASE')

    def test_handle_reuse_after_down_never_sends_up_to_replacement(self):
        w = self.win
        for attr, replacement in [('birth', 33), ('pid', w.pid + 99), ('tid', 321), ('child_id', 123)]:
            w.sent.clear()
            with mock.patch.object(w, attr, getattr(w, attr)):
                r = self.send(self.bind(), callback=lambda x, y: setattr(w, attr, replacement))
                self.assertEqual(r['error_code'], 'E_WINDOW_RELEASE')
                self.assertEqual(self.messages(), [0x201])

    def test_user_stop_before_during_hold_and_between_notches(self):
        w = self.win
        drag = self.bind('drag')
        p = [self.start, (230, 210)]
        self.assertTrue(self.send(drag, p, stop=lambda: True)['cancelled'])
        self.assertFalse(w.sent)
        r = self.send(drag, p, hold_ms=1000, stop=lambda: w.now > .025)
        self.assertTrue(r['cancelled'])
        self.assertTrue(r['stop_reason'])
        self.assertEqual(self.messages(), [0x201, 0x202])
        self.assertLessEqual(w.now, .04)
        w.sent.clear()
        r = self.send(self.bind('scroll'), amount=9, stop=lambda: bool(w.sent))
        self.assertTrue(r['cancelled'])
        self.assertEqual(self.messages(), [0x20A])

    def test_stop_plus_uncertain_release_preserves_both_failures(self):
        w = self.win
        w.handle_send = lambda msg: msg != 0x202
        r = self.send(self.bind(), stop=lambda: bool(w.sent))
        self.assertTrue(r['cancelled'])
        self.assertTrue(r['stop_reason'])
        self.assertEqual(r['error_code'], 'E_WINDOW_RELEASE')
        self.assertEqual(self.messages(), [0x201, 0x202])

    def test_callback_fault_and_nested_dispatch_cannot_leave_down_or_duplicate(self):
        w = self.win
        token = self.bind()
        nested = []
        def callback(x, y):
            nested.append(self.send(token))
            raise ValueError('synthetic private text')
        r = self.send(token, callback=callback)
        self.assertFalse(r['ok'])
        self.assertNotIn('private', str(r))
        self.assertEqual(nested[0]['error_code'], 'E_WINDOW_BUSY')
        self.assertEqual(self.messages(), [0x201, 0x202])
        w.sent.clear()
        self.assertTrue(self.send(token)['ok'])


if __name__ == '__main__':
    unittest.main()
