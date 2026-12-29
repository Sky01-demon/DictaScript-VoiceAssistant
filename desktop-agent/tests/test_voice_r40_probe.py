"""Fake UIA and synthetic PIL pixels only; never attach to a desktop."""
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wechat_probe as probe
import wechat_session as wx
import wechat_uia as ui
from test_voice_r37_wechat_uia import Node


class ProbeTests(unittest.TestCase):
    def setUp(self):
        mock = self.enterContext
        self.target = wx.Target(11, 7, 8, 99, '私密路径', 'qt51514qwindowicon', (-800, 40, 1000, 700), 96)
        self.stop = Mock(return_value=False)
        self.clock = 0
        mock(patch.object(probe, 'time', monotonic=lambda: self.clock))
        self.valid = mock(patch.object(wx, '_valid', return_value=True))
        self.hit = mock(patch.object(wx, '_physical_hit'))
        self.crop = mock(patch.object(wx, '_crop', side_effect=AssertionError('unexpected capture')))
        self.forbidden = [mock(patch.object(module, name, side_effect=AssertionError(name)))
                          for module, name in ((wx, '_press'), (wx, '_deliver'), (wx, '_scan'), (wx, '_find'),
                                               (wx, '_title'), (wx, 'run'), (ui, 'select_session'), (wx.wp, '_native'))]
        self.root = Node('Window', box=(-800, 40, 200, 740))
        self.root.NativeWindowHandle = 11
        self.pane = self.root.add(Node('Pane'))
        self.sessions = self.pane.add(Node('List', 'session_list', (-730, 110, -490, 730)))
        self.row = self.sessions.add(Node('ListItem', box=(-730, 120, -490, 180)))
        del self.row.AutomationId  # reading this field could expose the contact or group name
        self.row.no_walk = True
        self.row.GetPattern = self.row.GetPropertyValue = Mock(side_effect=AssertionError('pattern'))
        self.title = self.pane.add(Node('Text', ui._TITLE + '.title', (-460, 55, -300, 88)))
        self.auto = NS(ControlFromHandle=Mock(return_value=self.root), ControlFromPoint=Mock(return_value=self.row))
        self.backend = NS(auto=self.auto, _run_in_uia_thread=lambda fn, timeout: fn())
        self.prepare = mock(patch.object(ui, '_backend', return_value=self.backend))

    def tearDown(self):
        self.row.GetPattern.assert_not_called()
        for call in self.forbidden:
            call.assert_not_called()
        for node in (self.root, self.sessions, self.row, self.title):
            self.assertEqual(node.reads, 0)

    def expect(self, code, visual=True):
        result = probe.probe(self.target, self.stop, allow_visual=visual)
        self.assertEqual(set(result), {'ok', 'method', 'code', 'detail'})
        self.assertEqual(result['code'], code, result)
        self.assertIs(result['ok'], code in ('WX_UIA', 'WX_LAYOUT'))
        self.assertIn(result['method'], ('uia', 'layout', 'none'))
        self.assertNotRegex(result['detail'], r'私密|[a-zA-Z0-9]')
        return result

    def test_structure_only_no_row_id_name_account_body_or_pattern(self):
        for node in (Node('List', 'chat_message_list'), Node('Edit'), Node('Document'),
                     Node('Pane', cls='mmui::ContactHeadView')):
            node.no_walk = True
            self.pane.add(node)
        self.auto.ControlFromPoint.return_value = self.row.add(Node('Text'))
        self.assertEqual(self.expect('WX_UIA', False)['method'], 'uia')
        self.hit.assert_called_once_with(self.target, -610, 150)
        self.crop.assert_not_called()

    def test_missing_or_misplaced_title_does_not_imply_switching(self):
        for field, value in [('AutomationId', 'changed'), ('IsOffscreen', True), ('IsPassword', True),
                             ('box', (-460, 500, -300, 550)), ('ClassName', 'mmui::ContactHeadView')]:
            with self.subTest(field=field), patch.object(self.title, field, value):
                self.expect('WX_TITLE')
        self.crop.assert_not_called()

    def test_changed_structure_or_unsafe_row_never_falls_back(self):
        for obj, attr, value, code in [
                (self.root, 'ProcessId', 5, 'WX_CHANGED'), (self.root, 'NativeWindowHandle', 9, 'WX_CHANGED'),
                (self.sessions, 'ControlTypeName', 'PaneControl', 'WX_FORMAT'),
                (self.sessions, 'box', (-270, 110, 140, 730), 'WX_FORMAT'),
                (self.sessions, 'IsOffscreen', True, 'WX_FORMAT'), (self.row, 'IsEnabled', False, 'WX_ROWS'),
                (self.row, 'IsPassword', True, 'WX_ROWS'), (self.row, 'IsOffscreen', True, 'WX_ROWS'),
                (self.row, 'ProcessId', 9, 'WX_ROWS'), (self.row, 'box', (-730, 105, -490, 160), 'WX_ROWS')]:
            with self.subTest(attr=attr), patch.object(obj, attr, value):
                self.expect(code)
        self.pane.add(Node('List', 'session_list'))
        self.expect('WX_FORMAT')
        self.crop.assert_not_called()

    def test_occlusion_and_unsafe_provider_are_terminal(self):
        for hit in (None, Node('Button'), Node('ListItem')):
            self.auto.ControlFromPoint.return_value = hit
            self.expect('WX_COVER')
        self.auto.ControlFromHandle.side_effect = RuntimeError('私密控件信息')
        self.expect('WX_ERROR')
        self.crop.assert_not_called()

    def test_invalid_cancelled_or_changed_target(self):
        self.assertFalse(probe.probe(None, self.stop)['ok'])
        self.stop.return_value = True
        self.expect('WX_CANCELLED')
        self.valid.assert_not_called()
        self.stop.return_value = False
        self.valid.return_value = False
        self.expect('WX_CHANGED')
        self.prepare.assert_not_called()
        self.valid.return_value = True
        self.auto.ControlFromHandle.side_effect = lambda _: setattr(self.valid, 'return_value', False)
        self.expect('WX_CHANGED')
        self.crop.assert_not_called()

    def test_queued_worker_expires_even_before_deadline(self):
        def queue(fn, timeout):
            self.late = fn
            raise TimeoutError('私密错误')
        self.backend._run_in_uia_thread = queue
        self.expect('WX_TIMEOUT')
        self.late()
        self.auto.ControlFromHandle.assert_not_called()
        self.crop.assert_not_called()

    def test_late_mutation_and_invalid_receipt_fail_closed(self):
        for obj, attr, value, code in [(self.root, 'ProcessId', 5, 'WX_CHANGED'),
                                       (self.sessions, 'AutomationId', 'changed', 'WX_CHANGED'),
                                       (self.row, 'rid', (18,), 'WX_CHANGED'),
                                       (self.stop, 'return_value', True, 'WX_CANCELLED'),
                                       (self, 'clock', 10, 'WX_TIMEOUT')]:
            def mutate(*args):
                setattr(obj, attr, value)
                return self.row
            with self.subTest(attr=attr):
                original = getattr(obj, attr)
                try:
                    self.auto.ControlFromPoint.side_effect = mutate
                    self.expect(code)
                finally:
                    setattr(obj, attr, original)
        self.backend._run_in_uia_thread = lambda fn, timeout: {'detail': '私密数据'}
        self.expect('WX_ERROR')
        self.crop.assert_not_called()

    def test_absent_controls_require_explicit_visual_permission_and_qt(self):
        self.sessions.nodes.clear()
        self.expect('WX_ROWS', False)
        self.pane.nodes.clear()
        for value in (False, 1, None):
            self.expect('WX_LIST', value)
        self.target = replace(self.target, cls='wechatmainwndforpc')
        self.expect('WX_LIST')
        self.hit.assert_not_called()
        self.crop.assert_not_called()

    def test_layout_only_header_and_avatar_lane_no_text_or_ocr(self):
        self.auto.ControlFromHandle.return_value = None
        image = Image.new('RGB', (1000, 700), '#f5f5f5')
        draw = ImageDraw.Draw(image)
        self.crop.side_effect = lambda target, box: image.crop(box)
        self.expect('WX_DIVIDER')
        draw.rectangle((315, 0, 999, 699), fill='white')
        self.expect('WX_ROWS')
        for y in (68, 134, 200):
            draw.rectangle((74, y, 113, y + 39), fill='#247bc8')
        self.crop.reset_mock()
        result = self.expect('WX_LAYOUT')
        self.assertEqual(result['method'], 'layout')
        self.assertIn('未测试切换', result['detail'])
        self.assertEqual([c.args[1] for c in self.crop.call_args_list], [(0, 0, 650, 56), (57, 52, 156, 695)])

    def test_covered_or_expired_layout_stops_before_next_crop(self):
        self.auto.ControlFromHandle.return_value = None
        self.hit.side_effect = wx._Fail('COVER', '私密原因')
        self.expect('WX_COVER')
        self.crop.assert_not_called()
        self.hit.side_effect = None
        for obj, attr, value, code in [(self, 'clock', 10, 'WX_TIMEOUT'), (self.stop, 'return_value', True, 'WX_CANCELLED'),
                                      (self.valid, 'return_value', False, 'WX_CHANGED')]:
            def changed(*args, **kwargs):
                setattr(obj, attr, value)
                return 315
            self.clock, self.valid.return_value, self.stop.return_value = 0, True, False
            with patch.object(wx, '_layout', side_effect=changed):
                self.expect(code)
        self.crop.assert_not_called()


if __name__ == '__main__':
    unittest.main()
