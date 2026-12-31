"""Offline desktop regressions. No real keyboard, mouse, windows, network or model."""
import sys
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'desktop-agent'), str(ROOT / 'src-python')]

import actions
import safety_gate
import script_runtime
import virtual_pointer
from rpa_backend import common, desktop_ops, screen_overlay as overlay, uia


class Policy(unittest.TestCase):
    def test_empty_allowlist_does_not_restore_defaults(self):
        for action, policy in [({'action': 'wait', 'ms': 200}, {'allowed_actions': []}),
                               ({'action': 'open', 'app': 'notepad'}, {'allowed_open_apps': []}),
                               ({'action': 'hotkey', 'keys': 'a'}, {'allowed_actions': ['hotkey']})]:
            with self.subTest(policy=policy), self.assertRaises(actions.ActionPlanError):
                actions.validate_action(action, {'safety': policy})

    def test_key_policy_understands_aliases_modifiers_and_single_keys(self):
        for kind, key, policy in [('hotkey', 'Shift + Control + Escape', []),
                                  ('hotkey', 'alt+ctrl+del', []),
                                  ('hotkey', 'alt+shift+f4', []),
                                  ('hotkey', 'shift+ctrl+s', ['Control + SHIFT + S']),
                                  ('key', 'return', [' Enter ']),
                                  ('key', 'del', ['Delete']),
                                  ('hotkey', 'ctrl++a', [])]:
            with self.subTest(key=key), self.assertRaises(actions.ActionPlanError):
                actions.validate_action(dict(action=kind, keys=key), {'safety': {'blocked_hotkeys': policy}})
        self.assertEqual(actions.normalize_hotkey('shift+Control+s'), 'ctrl+shift+s')
        self.assertEqual(actions.normalize_hotkey('shift+delete'), 'shift+delete')

    def test_non_finite_or_invalid_terminal_action_rejects_whole_batch(self):
        for batch in [[dict(action='wait', ms=200), dict(action='click', x=float('nan'), y=2)],
                      [dict(action='done'), dict(action='key', keys='space'), dict(action='done')],
                      [dict(action='wait', ms=10**400)], [dict(action='drag', x=50, y=40, duration=float('inf'))]]:
            with self.subTest(batch=batch), self.assertRaises(actions.ActionPlanError):
                actions.validate_plan(batch)

    def test_snapshot_numbers_are_not_coerced_or_truncated(self):
        snapshot = {'elements': [dict(descriptor={'window': {'hwnd': 11}, 'path': []})]}
        for target in (True, 1.4, '##1', '+1'):
            with self.subTest(target=target), self.assertRaises(actions.ActionPlanError):
                actions.validate_action(dict(action='press', target=target), snapshot=snapshot)

    def test_sensitive_uia_id_or_suffix_must_be_gated_before_truncation(self):
        for name, aid, risk in [('查看', 'btnDelete', 'delete'), ('普通' * 48 + '支付', '', 'payment'),
                                ('普通' * 48 + '允许', '', 'manual_permission')]:
            leaf = dict(name=name, automationId=aid, controlType='Button')
            item = dict(leaf, name=name[:80], descriptor={'window': {'hwnd': 11}, 'path': [leaf]})
            action = actions.validate_action(dict(action='press', target=1), snapshot={'elements': [item]})
            gate = safety_gate.assess('运行', [action])
            with self.subTest(risk=risk):
                if risk == 'manual_permission':
                    self.assertTrue(gate.blocked)
                else:
                    self.assertIn(risk, gate.categories)
                    self.assertTrue(gate.requires_confirmation)


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.ops, self.proc, self.win = Mock(), Mock(), Mock()
        self.enterContext(patch.object(actions, '_backend', return_value=(self.ops, self.proc, self.win)))
        self.enterContext(patch.object(actions, 'screen_size', return_value=(1001, 901)))
        self.window = dict(hwnd=111, pid=12345678, processName='notepad.exe', className='Notepad',
                           active=True, enabled=True, visible=True, minimized=False)
        self.win.active_window.return_value = self.window
        self.win.user32.GetForegroundWindow.return_value = 111
        self.win._window_pid.return_value = self.window['pid']
        self.win.find_windows.return_value = [self.window]
        self.proc.start.return_value = {'success': True, 'pid': 87654321}
        self.ops.hotkey.return_value = self.ops.keys.return_value = self.ops.click.return_value = {'success': True}
        self.trust = self.enterContext(patch.object(script_runtime, '_trusted_app', return_value='notepad'))

    def test_open_does_not_count_an_old_foreground_or_other_app(self):
        for candidate in (None, self.window, dict(self.window, hwnd=112, active=False),
                          dict(self.window, hwnd=113, processName='ApplicationFrameHost.exe')):
            with self.subTest(candidate=candidate):
                self.win.active_window.side_effect = [self.window, candidate]
                self.win.find_windows.return_value = [candidate] if candidate else []
                self.win.user32.GetForegroundWindow.return_value = (candidate or {}).get('hwnd')
                app = 'calc' if candidate and candidate['hwnd'] == 113 else 'notepad'
                result = actions.execute_actions([dict(action='open', app=app), dict(action='type', text='draft')],
                                                 tolerance={'open_window_timeout_ms': 0})
                self.assertEqual(result['executed'], 0)
                self.ops.keys.assert_not_called()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only .exe 启动语义")
    def test_open_checks_fresh_foreground_identity_and_pins_next_input(self):
        self.win.active_window.side_effect = [self.window, dict(self.window, hwnd=114)]
        self.win.user32.GetForegroundWindow.return_value = 114
        result = actions.execute_actions([dict(action='open', app='notepad'), dict(action='type', text='ok')],
                                         tolerance={'open_window_timeout_ms': 0})
        self.assertEqual(result['executed'], 2, result)
        self.assertTrue(result['results'][0]['verified'])
        self.assertEqual(self.ops.keys.call_args.kwargs['expected_hwnd'], 114)

    def test_missing_or_rejected_receipt_cannot_be_success(self):
        for name, method in [('type', 'keys'), ('key', 'hotkey'), ('scroll', 'scroll'), ('move', 'click')]:
            with self.subTest(name=name):
                getattr(self.ops, method).return_value = {}
                action = dict(action=name, text='abc', keys='tab')
                if name == 'move':
                    action.update(x=1, y=2)
                result = actions.execute_actions([action])
                self.assertEqual(result['executed'], 0)
                self.assertIn('error_code', result)

    def test_unconfirmed_input_never_triggers_followup_submit(self):
        for action in [dict(action='click', x=50, y=70, verify=False), dict(action='type', text='draft'),
                       dict(action='key', keys='tab')]:
            with self.subTest(kind=action['action']):
                result = actions.execute_actions([action, dict(action='key', keys='enter')])
                self.assertEqual(result['attempted'], 1, result)
                self.assertTrue(result['verify_failed'] and result['unverified'])
                self.assertIn('error_code', result)
                self.ops.hotkey.assert_not_called() if action['action'] != 'key' else self.ops.hotkey.assert_called_once()

    def test_implicit_close_does_not_guess_from_z_order_after_switch(self):
        self.win.list_windows.return_value = [dict(self.window, hwnd=117, title='Other')]
        self.win.user32.GetForegroundWindow.return_value = 117
        controller = NS(input_hwnd=111, should_stop=lambda: False)
        result = actions.execute_actions([dict(action='window_close')], controller)
        self.assertEqual(result['executed'], 0)
        self.win.close_window.assert_not_called()


class UiaReceipts(unittest.TestCase):
    def test_strict_target_never_falls_back_to_a_similar_window(self):
        target = {'strict': True, 'window': dict(hwnd=100, pid=1234, processName='example.exe'),
                  'path': [dict(controlType='Edit', name='内容')]}
        with (patch.object(uia.win, 'exists', return_value=False), patch.object(uia.win, 'find_windows',
              return_value=[dict(hwnd=101)]) as find, patch.object(uia, '_window_desc'),
              patch.object(uia, '_window_control'), patch.object(uia, '_resolve_from_window')):
            with self.assertRaises(uia.UiaError):
                uia._resolve_control(target)
            find.assert_not_called()

    def test_queued_uia_work_cannot_execute_after_caller_timeout(self):
        started, release, done = threading.Event(), threading.Event(), threading.Event()
        late = Mock()

        def occupy():
            started.set()
            release.wait(5)

        def blocking_call():
            uia._run_in_uia_thread(occupy, timeout=6)
            done.set()

        thread = threading.Thread(target=blocking_call)
        thread.start()
        try:
            self.assertTrue(started.wait(2))
            with self.assertRaises(uia.UiaError):
                uia._run_in_uia_thread(late, timeout=0.2)
        finally:
            release.set()
            thread.join(3)
        self.assertTrue(done.is_set())
        uia._run_in_uia_thread(lambda: None, timeout=1)
        late.assert_not_called()

    def test_provider_rejection_overrides_already_matching_readback(self):
        ctrl = NS(ProcessId=1234, NativeWindowHandle=122, IsEnabled=True, IsOffscreen=False, IsPassword=False,
                  SetFocus=Mock(return_value=False), HasKeyboardFocus=True)
        for method in ('invoke', 'focus', 'select', 'value'):
            with self.subTest(method=method):
                pattern = Mock(IsSelected=True, IsReadOnly=False)
                pattern.Invoke.return_value = pattern.Select.return_value = pattern.SetValue.return_value = False
                backend = NS(_run_in_uia_thread=lambda fn, timeout: fn(), _resolve_control=lambda desc: ctrl,
                             _pattern=lambda c, n: pattern, _read_value=lambda c: 'ok', win=NS(_window_pid=lambda h: 1234))
                spec = dict(action='settext' if method == 'value' else 'press', text='ok', method=method,
                            element={'window': dict(hwnd=111, pid=1234), 'path': [{'controlType': 'Edit'}], 'strict': True})
                result = actions._semantic_action(backend, spec, None)
                self.assertFalse(result['ok'], result)


class Win32(unittest.TestCase):
    def test_rejected_move_cannot_click_at_previous_cursor(self):
        with (patch.object(common, 'user32') as user, patch.object(desktop_ops, 'mouse_click') as click,
              patch.object(desktop_ops, 'cursor_pos', return_value=(10, 20))):
            user.SetCursorPos.return_value = 0
            with self.assertRaises(OSError):
                desktop_ops.click(10, 20)
            click.assert_not_called()

    def test_transparency_flags_must_be_observed_after_request(self):
        with patch.object(overlay, '_USER32') as user:
            user.GetWindowLongW.return_value = 0
            user.SetWindowPos.return_value = 1
            self.assertFalse(overlay._make_click_through(123))
            user.GetWindowLongW.return_value = 0x080800a0
            self.assertTrue(overlay._make_click_through(123))
            user.SetWindowPos.return_value = 0
            self.assertFalse(overlay._make_click_through(123))
