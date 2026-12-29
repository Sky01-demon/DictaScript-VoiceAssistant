"""R26-B4 follow-up: a small visible canvas may require parking the floating bar.

These are Win32 boundary mocks. No window is moved, no pointer input is sent.
"""
from __future__ import annotations

import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import actions
import canvas_target
import router


def inside(rect, x, y):
    return rect[0] <= x < rect[2] and rect[1] <= y < rect[3]


class CanvasParkingTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        p = self.stack.enter_context
        self.size = (1920, 1080)
        self.work = (0, 0, 1920, 1020)
        self.area = (212, 212, 688, 688)  # 476 x 476 px visible canvas, close to the bar
        self.hwnd, self.bar_hwnd = 45, 65001
        self.original = (100, 350, 860, 567)  # 760 x 217
        self.state = {'bar': self.original}
        self.calls = []
        self.fail_move = False
        self.fail_move_back = False
        p(mock.patch.object(actions, 'screen_size', return_value=self.size))
        p(mock.patch.object(canvas_target, '_canvas', return_value=(self.hwnd, self.area)))
        p(mock.patch.object(canvas_target, '_work_area_for_drawing', return_value=self.work))
        p(mock.patch.object(canvas_target, '_bar_window', side_effect=self._bar_window))
        p(mock.patch.object(canvas_target, '_rect_of', side_effect=self._rect_of))
        p(mock.patch.object(canvas_target, 'root_at', side_effect=self._root_at))
        for name, val in (('IsWindow', 1), ('IsWindowVisible', 1), ('IsIconic', 0)):
            p(mock.patch.object(canvas_target._u, name, return_value=val))
        p(mock.patch.object(canvas_target._u, 'SetWindowPos', side_effect=self._setpos))

    def _bar_window(self):
        return self.bar_hwnd, tuple(self.state['bar'])

    def _rect_of(self, hwnd):
        return tuple(self.state['bar']) if hwnd == self.bar_hwnd else None

    def _root_at(self, x, y):
        if inside(self.state['bar'], x, y):
            return self.bar_hwnd
        if inside(self.work, x, y):
            return self.hwnd
        return 999

    def _setpos(self, hwnd, after, x, y, cx, cy, flags):
        self.assertEqual((hwnd, after, cx, cy, flags), (self.bar_hwnd, 0, 0, 0,
                                                      canvas_target._MOVE_FLAGS))
        self.calls.append((x, y))
        l, t, r, b = self.state['bar']
        moving_back = (x, y) == self.original[:2] and self.state['bar'] != self.original
        if self.fail_move or (moving_back and self.fail_move_back):
            return 0
        self.state['bar'] = (x, y, x + r - l, y + b - t)
        return 1

    def _action(self):
        action = router._canvas_drag_kind('circle')
        canvas_target.plan(action, self.size)
        return action

    def _pixels(self, action):
        return [canvas_target.norm_to_px(x, y, self.size)
                for x, y in [(action['x'], action['y']), *action['points']]]

    def test_small_canvas_parks_bar_rigid_stroke_and_restores_exactly(self):
        action = self._action()
        shift = action['_bar_shift']
        self.assertEqual(shift['from'], list(self.original))
        self.assertEqual(self.state['bar'], self.original, 'planning must not move a window')
        box = canvas_target._bounds(self._pixels(action))
        self.assertFalse(canvas_target._overlaps(box, shift['to']))
        self.assertTrue(self.work[0] <= shift['to'][0] and shift['to'][2] <= self.work[2]
                        and self.work[1] <= shift['to'][1] and shift['to'][3] <= self.work[3])
        pixels = self._pixels(action)
        canvas_target.check_before_press(action, pixels[0][0], pixels[0][1], pixels[1:])
        self.assertEqual(list(self.state['bar']), shift['to'])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(action['_bar_shift_active'])
        for px, py in self._pixels(action):
            self.assertEqual(self._root_at(px, py), self.hwnd)
        ok, message = canvas_target.restore_bar(action)
        self.assertTrue(ok, message)
        self.assertEqual(list(self.state['bar']), list(self.original))
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn('_bar_shift_active', action)

    def test_changed_bar_since_plan_does_not_get_moved(self):
        action = self._action()
        self.state['bar'] = (self.original[0] - 1,)+self.original[1:]
        pixels = self._pixels(action)
        with self.assertRaises(canvas_target.Obstructed):
            canvas_target.check_before_press(action, pixels[0][0], pixels[0][1], pixels[1:])
        self.assertEqual(self.calls, [])
        self.assertFalse(action.get('_bar_shift_active'))
        self.assertEqual(self.state['bar'][0], self.original[0] - 1)

    def test_failed_park_does_not_press_or_mark_active(self):
        action = self._action()
        self.fail_move = True
        pixels = self._pixels(action)
        with self.assertRaises(canvas_target.Obstructed):
            canvas_target.check_before_press(action, pixels[0][0], pixels[0][1], pixels[1:])
        self.assertEqual(self.state['bar'], self.original)
        self.assertFalse(action.get('_bar_shift_active'))
        self.assertTrue(canvas_target.restore_bar(action)[0])

    def test_nearest_interior_parking_spot_is_used_instead_of_screen_edge_by_default(self):
        action = self._action()
        target = action['_bar_shift']['to']
        self.assertNotEqual(target[1], 0)  # a position immediately above the circle suffices
        self.assertLess(abs(target[1] - self.original[1]), self.original[1])
        self.assertTrue(self.work[1] <= target[1])

    def test_restore_never_overrides_the_user_repositioning_the_bar(self):
        action = self._action()
        px = self._pixels(action)
        canvas_target.check_before_press(action, px[0][0], px[0][1], px[1:])
        target = tuple(self.state['bar'])
        user_rect = (target[0] + 200, target[1] + 50, target[2] + 200, target[3] + 50)
        self.state['bar'] = user_rect
        ok, message = canvas_target.restore_bar(action)
        self.assertTrue(ok, message)
        self.assertEqual(self.state['bar'], user_rect)
        self.assertEqual(len(self.calls), 1)

    def test_no_room_for_both_bar_and_stroke_refuses_without_moving(self):
        work = (0, 0, 800, 510)
        area = (12, 12, 788, 498)
        points = [(326, 94), (500, 94), (634, 246), (634, 402), (500, 402), (326, 402)]
        self.state['bar'] = (20, 150, 780, 367)
        with mock.patch.object(canvas_target, '_work_area_for_drawing', return_value=work):
            self.assertIsNone(canvas_target._plan_with_bar_shift(points, area, self.hwnd))
        self.assertEqual(self.calls, [])

    def test_execute_actions_restores_bar_after_real_drag_adapter_success(self):
        action = self._action()
        dragged = {}
        def fake_drag(x, y, x2=None, y2=None, **kw):
            kw['before_press'](x, y)
            self.assertEqual(self.state['bar'], tuple(action['_bar_shift']['to']))
            dragged['after_before_press'] = self.state['bar']
            return {'success': True, 'released': True, 'down_sent': True, 'moved_steps': 56,
                    'to': [x2, y2]}
        ops = mock.Mock()
        ops.drag.side_effect = fake_drag
        with mock.patch.object(actions, '_backend', return_value=(ops, None, None)), \
                mock.patch.object(actions, 'screen_size', return_value=self.size):
            result = actions.execute_actions([action])
        self.assertTrue(result['results'][0]['ok'], result)
        self.assertFalse(result['cancelled'])
        self.assertEqual(self.state['bar'], self.original)
        self.assertEqual(dragged['after_before_press'], tuple(action['_bar_shift']['to']))
        self.assertNotIn('_bar_shift_active', action)

    def test_execute_actions_restores_bar_when_drag_adapter_raises_before_receipt(self):
        action = self._action()
        def broken_drag(x, y, **kw):
            kw['before_press'](x, y)
            self.assertNotEqual(self.state['bar'], tuple(action['_bar_shift']['to']))
            raise RuntimeError('simulated adapter interruption after hover')
        ops = mock.Mock()
        ops.drag.side_effect = broken_drag
        with mock.patch.object(actions, '_backend', return_value=(ops, None, None)), \
                mock.patch.object(actions, 'screen_size', return_value=self.size):
            result = actions.execute_actions([action])
        self.assertFalse(result['results'][0]['ok'])
        self.assertTrue(result['cancelled'])
        self.assertEqual(self.state['bar'], self.original)
        self.assertNotIn('_bar_shift_active', action)

    def test_restore_failure_never_reports_clean_success_and_does_not_retry_mouse_input(self):
        action = self._action()
        self.fail_move_back = True
        def fake_drag(x, y, x2=None, y2=None, **kw):
            kw['before_press'](x, y)
            return {'success': True, 'released': True, 'down_sent': True, 'moved_steps': 56,
                    'to': [x2, y2]}
        ops = mock.Mock()
        ops.drag.side_effect = fake_drag
        with mock.patch.object(actions, '_backend', return_value=(ops, None, None)), \
                mock.patch.object(actions, 'screen_size', return_value=self.size):
            result = actions.execute_actions([action])
        self.assertEqual(ops.drag.call_count, 1)
        self.assertFalse(result['results'][0]['ok'])
        self.assertTrue(result['cancelled'])
        self.assertEqual(result.get('error_code'), 'E_BAR_RESTORE_FAILED')
        self.assertIn('恢复原位', result.get('error', ''))
        self.assertEqual(self.state['bar'], tuple(action['_bar_shift']['to']))  # honest: still parked
        self.assertEqual(len(self.calls), 3)  # one drive-out + bounded two restore attempts


class ScreenScaleTests(unittest.TestCase):
    def test_screen_size_fixes_dpi_before_the_first_metric_read(self):
        calls = []
        def metric(idx):
            calls.append('metric')
            return 1920 if idx == 0 else 1080
        with mock.patch.object(actions, '_ensure_physical_pixels',
                               side_effect=lambda: calls.append('dpi')), \
                mock.patch.object(actions.ctypes.windll.user32, 'GetSystemMetrics', side_effect=metric):
            self.assertEqual(actions.screen_size(), (1920, 1080))
        self.assertEqual(calls, ['dpi', 'metric', 'metric'])

    def test_mixed_logical_and_physical_scale_is_refused_before_planning(self):
        # Actual regression: screen_size returned logical 1536x864 before the
        # backend imported, while execution used physical 1920x1080. Never feed
        # a stale size into a pixel plan again.
        action = router._canvas_drag_kind('circle')
        with mock.patch.object(actions, 'screen_size', return_value=(1920, 1080)), \
                mock.patch.object(canvas_target, '_canvas') as locate:
            with self.assertRaises(canvas_target.Obstructed):
                canvas_target.plan(action, (1536, 864))
        locate.assert_not_called()
        self.assertNotIn('_canvas_hwnd', action)
        self.assertNotIn('_bar_shift', action)


if __name__ == '__main__':
    unittest.main()
