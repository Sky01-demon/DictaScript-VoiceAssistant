"""Synthetic USER32, UIA and message loop only. No live desktop or network."""
from __future__ import annotations

import ctypes
import os
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT.parent / 'src-python', ROOT / 'tests'):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import actions
import assistant_cursor
import browser_tab
import canvas_target
import config
import host_window as host
import mini_edge as edge
import page_export
import uia_snapshot
import virtual_pointer
import voice_caption
import webui
import window_pointer as wp
from rpa_backend import desktop_ops, uia, windows
from test_voice_r33_export import Windows as BrowserWindows
from test_voice_r40_visibility import OverlayWindows


class FakeHost(OverlayWindows):
    root, leaf, other = 90, 91, 92

    def __init__(self):
        super().__init__()
        self.parent = os.getpid() + 550
        self.pids[self.bar] = self.parent
        self.names[self.bar] = 'DictaScript.Main'
        self.extra[self.helper] = 0x080000A0
        self.first = self.bar
        self.props = {}
        self.behind(self.helper, self.tray, self.root)

    def SetPropW(self, h, key, value):
        self.props[h, key] = value
        return True

    def GetPropW(self, h, key):
        return self.props.get((h, key))

    def RemovePropW(self, h, key):
        return self.props.pop((h, key), None)


class NativeWindowTests(unittest.TestCase):
    def setUp(self):
        self.w = w = FakeHost()
        self.enterContext(patch.object(host, '_bound', None))
        self.enterContext(patch.object(host, '_native', return_value=w))
        self.enterContext(patch.object(host.os, 'getppid', return_value=w.parent))
        self.enterContext(patch.object(wp, '_native', return_value=(w, w, w)))
        self.enterContext(patch.object(wp, '_ENTRY_BAR', None))
        self.user = self.enterContext(patch.object(webui, 'user32'))
        self.user.GetWindowThreadProcessId.side_effect = w.GetWindowThreadProcessId
        self.dialog = self.enterContext(patch.object(host.C, 'WinDLL')).return_value
        self.enterContext(patch.object(webui, '_error_log'))
        self.enterContext(patch.object(webui, 'DesktopAgent'))
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = config.default_config()
        cfg['voice']['enabled'] = True
        cfg['data_dir'] = str(self.tmp)
        self.api = webui.DesktopWebApi(cfg, str(self.tmp / 'settings.json'))
        self.api.agent.stop.event.is_set.return_value = False

    def bind(self):
        host.bind(self.api, self.w.bar)
        return self.w

    def test_reject_aliases_parent_spoof_wrong_class_and_owned_window(self):
        w = self.w
        for value in (True, 0, 1, -1, 0xffff, 0xfffffffd, 0xffffffff, 2**32+w.bar, str(w.bar)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                host.bind(self.api, value)
        for table, value in ((w.pids, os.getpid()), (w.pids, w.pid), (w.owners, w.root),
                             (w.names, 'Other'), (w.names, 'dictascript.main')):
            with patch.dict(table, {w.bar: value}), self.assertRaises(ValueError):
                self.bind()
        with patch.object(w, 'GetAncestor', return_value=w.root), self.assertRaises(ValueError):
            self.bind()
        with patch.object(w, 'SetPropW', return_value=False), self.assertRaises(RuntimeError):
            self.bind()
        with patch.object(host.os, 'getppid', side_effect=[w.parent, w.pid]), self.assertRaises(RuntimeError):
            self.bind()
        self.assertFalse(host.bound())
        self.assertFalse(w.props)
        self.assertIsNone(self.api.window)

    def test_revalidation_no_title_fallback_no_rebinding_after_recycling(self):
        w = self.bind()
        self.bind()  # same session and same live HWND only
        self.assertEqual(self.api._resolve_hwnd(), w.bar)
        self.assertFalse(host.is_bar(w.helper, os.getpid()))
        self.assertFalse(host.is_bar(w.other, w.parent))
        with self.assertRaises(RuntimeError):
            host.bind(NS(window=None), w.bar)
        for table, value in ((w.pids, w.pid), (w.names, 'Other'), (w.owners, w.root)):
            with patch.dict(table, {w.bar: value}):
                self.assertIsNone(self.api._resolve_hwnd())
        with patch.object(w, 'tid', 99):
            self.assertIsNone(host.resolve())
        w.props.clear()
        self.assertIsNone(self.api._resolve_hwnd())
        self.assertFalse(self.api._set_geometry(0, 0, 80, 80))
        self.user.SetWindowPos.assert_not_called()
        self.user.FindWindowW.assert_not_called()
        with self.assertRaises(RuntimeError):
            self.bind()

    def test_retired_binding_remains_excluded_even_if_removeprop_fails(self):
        w = self.bind()
        with patch.object(w, 'RemovePropW', return_value=0):
            host.release()
        self.assertTrue(host.bound())
        self.assertTrue(host.is_self(w.parent, 900))
        self.assertTrue(host.is_self(w.pid, w.bar))
        self.assertTrue(host.is_self(os.getpid(), 900))
        self.assertIsNone(host.resolve())
        self.assertFalse(host.is_bar(w.bar, w.parent))

    def test_unbound_pywebview_checks_live_ownership_without_trusting_parent(self):
        w = self.w
        self.assertFalse(host.is_self(w.parent))
        self.api.window = NS(native=NS(Handle=w.helper))
        self.assertEqual(self.api._resolve_hwnd(), w.helper)
        self.user.FindWindowW.return_value = w.bar
        w.pids[w.helper] = w.pid
        self.assertIsNone(self.api._resolve_hwnd())
        self.assertFalse(wp.remember_entry_bar(w.bar))
        w.names[w.helper], w.pids[w.helper] = 'WindowsForms10.Window.8.app.demo', os.getpid()
        self.assertTrue(wp.remember_entry_bar(w.helper))

    def test_verified_foreground_handoff_stops_at_first_app_and_preserves_wechat_checks(self):
        w = self.bind()
        self.assertTrue(wp.remember_entry_bar(w.bar))
        self.assertEqual(wp.work_hwnd(), w.root)
        self.assertEqual(wp.entry_work_hwnd(), w.root)
        w.image = 'Weixin.exe'
        self.assertEqual(wp.wechat_work_hwnd(), w.root)
        self.assertIsNone(wp.scene_window())
        with self.assertRaisesRegex(RuntimeError, '微信'):
            wp.bind(120, 160, kind='click')
        w.behind(w.other, w.root)
        self.assertFalse(wp.wechat_work_hwnd())
        self.assertNotIn(w.other, w.walks)
        w.behind(w.root)
        w.props.clear()
        self.assertFalse(wp.entry_bar_active(w.bar))
        self.assertFalse(wp.work_hwnd())
        self.assertFalse(wp.wechat_work_hwnd())
        self.assertFalse(w.sent)

    def test_host_helpers_and_engine_are_not_foreground_delegates_or_click_targets(self):
        w = self.bind()
        for hwnd, pid in ((w.bar, w.parent), (w.helper, os.getpid()), (w.other, w.parent)):
            w.pids[hwnd] = pid
            w.hit = lambda x, y: hwnd
            with self.assertRaisesRegex(RuntimeError, '助手'):
                wp.bind(120, 160, kind='click')
            if hwnd != w.bar:
                w.active = w.focus = hwnd
                self.assertFalse(wp.work_hwnd())
                self.assertFalse(wp._assistant_foreground())
        self.assertFalse(w.open or w.sent)

    def test_physical_input_denied_for_host_child_even_with_webview_pid(self):
        w = self.bind()
        with patch.object(w, 'GetAncestor', side_effect=lambda h, what: w.bar if h == w.leaf else h), \
                patch.object(desktop_ops, '_smooth_move'), patch.object(desktop_ops, 'mouse_click') as click, \
                patch.object(desktop_ops, 'type_text') as text:
            with self.assertRaises(RuntimeError):
                desktop_ops.click(40, 50)
            with self.assertRaises(RuntimeError):
                desktop_ops.keys('never')
            click.assert_not_called()
            text.assert_not_called()

    def test_browser_target_only_behind_verified_bar(self):
        w = self.bind()
        win = BrowserWindows()
        win.fg = w.bar
        win.pid[w.bar], win.pid[w.other] = w.parent, w.parent
        win.order = [w.bar, 3, 7]
        for module in (browser_tab, page_export):
            with patch.object(module, '_image', return_value='msedge.exe'), \
                    patch.object(module, '_cloaked', return_value=False), patch.object(wp, 'work_hwnd', return_value=7):
                self.assertEqual(module._foreground(win)[0], 7)
                win.fg = w.other
                with self.assertRaises((browser_tab._Refuse, page_export._Error)):
                    module._foreground(win)
                win.fg = w.bar
                with patch.dict(w.props, clear=True), self.assertRaises((browser_tab._Refuse, page_export._Error)):
                    module._foreground(win)

    def test_snapshot_excludes_both_processes_and_rechecks_live_identity(self):
        w = self.bind()
        def row(hwnd, pid):
            return dict(hwnd=hwnd, pid=pid, title='Window', bounds=dict(width=500, height=300))
        bar, engine, work = row(w.bar, w.parent), row(w.helper, os.getpid()), row(w.root, w.pid)
        node = dict(depth=1, controlType='Button', name='not-for-prompt', processId=w.parent,
                    bounds=dict(width=10, height=10))
        with patch.object(windows, 'active_window', return_value=bar), \
                patch.object(windows, 'list_windows', return_value=[bar, engine, row(55, w.parent), work]), \
                patch.object(windows, '_window_pid', return_value=w.pid) as live, \
                patch.object(uia, 'tree', return_value=dict(window=work, root={'children': [node]})) as tree:
            snap = uia_snapshot.capture()
            self.assertEqual(snap['window']['hwnd'], w.root)
            self.assertNotIn('not-for-prompt', str(snap))
            self.assertEqual(tree.call_args.args[0], w.root)
            tree.return_value['window'] = bar
            self.assertIsNone(uia_snapshot.capture())
            tree.reset_mock()
            live.return_value = w.parent
            self.assertIsNone(uia_snapshot.capture())
            tree.assert_not_called()

    def test_replaced_transform_and_close_target_do_not_receive_messages(self):
        w = self.bind()
        rows = [dict(hwnd=h, pid=pid, title='Synthetic') for h, pid in
                ((w.bar, w.parent), (w.helper, os.getpid()), (w.other, w.parent), (w.root, w.pid))]
        with patch.object(windows, 'list_windows', return_value=rows), \
                patch.object(windows, '_window_pid', return_value=w.parent) as live, \
                patch.object(windows, 'user32') as user, patch.object(windows, 'close_window') as close, \
                patch.object(actions, 'screen_size', return_value=(800, 600)), \
                patch.object(actions, '_backend', return_value=(desktop_ops, None, windows)):
            self.assertFalse(desktop_ops.window_transform(title='Synthetic', dx=10)['success'])
            result = actions.execute_actions([dict(action='window_close', title='Synthetic')])
            self.assertFalse(result['results'][0]['ok'])
            self.assertEqual([c.args[0] for c in live.call_args_list], [w.root, w.root])
            close.assert_not_called()
            user.SetWindowPos.assert_not_called()
            user.ShowWindow.assert_not_called()

    def test_implicit_scroll_skips_all_host_rows(self):
        w = self.bind()
        rows = [dict(hwnd=h, pid=pid, bounds=dict(x=100, y=50, width=80, height=60)) for h, pid in
                ((w.other, w.parent), (w.helper, os.getpid()), (w.root, w.pid))]
        with patch.object(windows, 'list_windows', return_value=rows), \
                patch.object(virtual_pointer, '_root', return_value=w.root):
            self.assertEqual(virtual_pointer._center((800, 600)), (140, 80))

    def test_no_canvas_relocation_by_title_or_after_owner_replacement(self):
        w = self.bind()
        with patch.object(canvas_target, '_u') as user, patch.object(canvas_target, '_rect_of', return_value=(0, 0, 40, 40)):
            user.GetWindowThreadProcessId.side_effect = w.GetWindowThreadProcessId
            user.IsIconic.return_value = False
            self.assertEqual(canvas_target._bar_window()[0], w.bar)
            w.props.clear()
            self.assertEqual(canvas_target._bar_window(), (None, None))
            action = {'_bar_shift_active': True, '_bar_shift': {'hwnd': w.bar, 'from': [4, 5, 44, 45], 'to': [0, 0, 40, 40]}}
            self.assertFalse(canvas_target.restore_bar(action)[0])
            user.SetWindowPos.assert_not_called()
            user.FindWindowW.assert_not_called()

    def test_mask_or_stop_on_changed_host_during_capture(self):
        w = self.bind()
        def rect(h, ptr):
            ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = (20, 30, 120, 110)
            return True
        self.user.GetWindowRect.side_effect = rect
        self.api._hook_before_capture()
        self.assertEqual(self.api._hook_capture_mask_rect(), (12, 22, 116, 96))
        w.props.clear()
        self.assertGreater(self.api._hook_capture_mask_rect()[2], 8192)
        with self.assertRaises(RuntimeError):
            self.api._hook_after_capture()
        with self.assertRaises(RuntimeError):
            self.api._hook_before_execute()

    def test_autosize_is_frozen_during_capture_so_ui_updates_cannot_abort_screenshot(self):
        w = self.bind()
        def rect(h, ptr):
            ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = (20, 30, 120, 110)
            return True
        self.user.GetWindowRect.side_effect = rect
        self.api._capturing = False
        self.api._hook_before_capture()
        self.assertTrue(self.api._capturing)
        self.user.SetWindowPos.reset_mock()
        result = self.api.resize_height(300, 1.25, 'bottom')
        self.assertTrue(result.get('skipped'), result)
        self.user.SetWindowPos.assert_not_called()
        self.api._hook_after_capture()
        self.assertFalse(self.api._capturing)
        self.assertEqual(getattr(self.api._capture, 'rect', None), None)

    def test_owned_windows_dialog_is_only_wav_source_and_stop_invalidates_selection(self):
        w = self.bind()
        chosen = self.tmp / '选择.WAV'
        chosen.write_bytes(b'RIFF\0\0\0\0WAVE')
        def select(ptr):
            opts = ptr._obj
            self.assertEqual(opts.hwndOwner, w.bar)
            self.assertEqual(opts.lStructSize, 152 if ctypes.sizeof(ctypes.c_void_p) == 8 else 88)
            self.assertTrue(opts.Flags & 0x1000 and opts.Flags & 8 and not opts.Flags & 0x200)
            self.assertEqual(opts.lpstrFile[0], '\0')
            for i, value in enumerate(str(chosen)):
                opts.lpstrFile[i] = value
            return 1
        self.dialog.GetOpenFileNameW.side_effect = select
        self.assertEqual(host.pick_wav(), str(chosen))
        with self.assertRaises(TypeError):
            self.api.pick_wav(str(chosen))
        with patch.object(webui.threading, 'Thread') as worker:
            with patch.object(host, 'pick_wav', side_effect=lambda: self.api.stop() and str(chosen)):
                self.assertTrue(self.api.pick_wav()['cancelled'])
            worker.assert_not_called()
            self.assertTrue(self.api.pick_wav()['ok'])
            self.assertEqual(worker.call_args.kwargs['args'][0], str(chosen))
            self.assertFalse(worker.call_args.kwargs['kwargs']['owned'])
            worker.return_value.start.assert_called_once()

    def test_wav_cancel_error_or_non_wav_never_transcribed(self):
        self.bind()
        self.dialog.GetOpenFileNameW.return_value = 0
        with patch.object(webui.threading, 'Thread') as worker:
            self.dialog.CommDlgExtendedError.return_value = 0
            self.assertTrue(self.api.pick_wav()['cancelled'])
            self.dialog.CommDlgExtendedError.return_value = 1
            self.assertFalse(self.api.pick_wav()['ok'])
            with patch.object(host, 'pick_wav', return_value=str(self.tmp / 'not-a-wav.txt')):
                self.assertFalse(self.api.pick_wav()['ok'])
            self.assertFalse(self.api._picking_wav)
            worker.assert_not_called()

    def test_native_caption_and_cursor_share_a_pumped_thread_while_mini_has_no_overlay(self):
        w = self.bind()
        messages, threads = queue.Queue(), set()
        def get(msg, *_):
            msg.message = messages.get(timeout=3)
            return 1
        def post(tid, code, *_):
            messages.put(code)
            return 1
        def create(*args):
            threads.add(threading.get_ident())
            return 200 + len(create_calls.mock_calls)
        def rect(hwnd, rc):
            rc.left, rc.top, rc.right, rc.bottom = (100, 100, 156, 156)
            return True
        scene = ((100, 100, 156, 156), (0, 0, 1200, 900), (900, 700), 1)
        create_calls, destroyed, uploaded = Mock(side_effect=create), Mock(), Mock()
        with patch.multiple(edge, _peek=Mock(), _get=get, _post=post, _set_timer=Mock(return_value=90),
                            _kill_timer=Mock(), _create=create_calls, _upload=uploaded, _rect=rect,
                            _visible=lambda h: True, _iconic=lambda h: False, _position=Mock(return_value=1),
                            _destroy=destroyed, _dispatch=Mock()), \
                patch.object(voice_caption, '_scene', return_value=scene), \
                patch.object(assistant_cursor, '_layout', return_value=('move', 5, 10, 4, bytes(64))), \
                patch.object(webui, '_window_region', return_value=True) as region_clip, \
                patch.object(webui.safety_gate, 'independent', return_value=True):
            self.api.state['mini'] = True
            self.api.cfg['voice']['bubble_position'] = 'above'
            layers = self.api._layer_host()
            try:
                self.api._bubble('assistant', '离线渲染')
                self.assertTrue(self.api._show_pointer(17, 22))
                self.assertTrue(self.api._clip_mini(w.bar, (56, 56)))
                self.assertEqual(threads, {layers._thread.ident})
                region_clip.assert_called_once_with(w.bar, (56, 56))
                # Caption + pointer cursor share the pump; the mini orb itself
                # is clipped on its own HWND with NO overlapping MiniEdge popup.
                self.assertEqual(len(layers._ticks), 2)
                self.assertEqual(uploaded.call_count, 2)
                self.assertIsNone(self.api._mini_edge)
                for call in create_calls.call_args_list:
                    self.assertEqual(call.args[0], 0x080800A0)
                    self.assertEqual(call.args[8], w.bar)
                self.api._clear_caption()
                self.assertEqual(len(layers._ticks), 0)
                self.api._shutdown()
                self.assertEqual(destroyed.call_count, 2)
                self.assertFalse(layers._thread.is_alive())
                self.assertFalse(self.api._show_pointer(17, 22))
            finally:
                layers.close()


if __name__ == '__main__':
    unittest.main()
