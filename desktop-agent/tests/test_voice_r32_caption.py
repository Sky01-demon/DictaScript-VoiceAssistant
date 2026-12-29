"""Real caption pixels; synthetic monitors, pointer, clock, WinForms and HWNDs."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mini_edge
import voice_caption as vc


class CaptionArtTests(unittest.TestCase):
    def test_one_compact_dark_card_with_distinct_roles_and_clear_type(self):
        for role, ink in [('user', (177, 204, 255)), ('assistant', (210, 198, 255))]:
            card = vc.render_caption(role, '已打开报表。')
            self.assertEqual(card.mode, 'RGBA')
            self.assertLess(card.width, 200)
            self.assertEqual(card.height, 44)
            self.assertEqual(card.getpixel((0, 0))[3], 0)
            self.assertGreater(len(set(card.getchannel('A').tobytes())), 20)
            colors = {color: count for count, color in card.getcolors(card.width * card.height)}
            base = max(colors, key=colors.get)
            self.assertTrue(base[0] < base[1] < base[2] < 60 and base[3] > 230)
            self.assertGreater(colors[(*ink, 255)], 5)
            self.assertGreater(colors[(245, 249, 255, 255)], 60)

    def test_dpi_and_three_lines_with_measured_ellipsis(self):
        text = '请将这份数据放在表格末尾，保留所有格式和字体。' * 80
        short = vc.render_caption('user', '  下一页\n  好的   ')
        self.assertEqual(short.size, vc.render_caption('user', '下一页 好的').size)
        self.assertIsNone(vc.render_caption('user', '  ').getbbox())
        for scale, limit in [(1, 150), (1.25, 420), (1.5, 270), (2, 420)]:
            with self.subTest(scale=scale, limit=limit):
                image = vc.render_caption('assistant', text, scale=scale, max_width=limit)
                self.assertLessEqual(image.width, limit)
                self.assertEqual(image.height, round(44 * scale) + 2 * round(23 * scale))
        font = vc._font(16)
        for sample in (text, 'iii' * 80, 'WWW' * 80):
            rows = vc._lines(sample, font, 215)
            self.assertEqual(len(rows), 3)
            self.assertTrue(rows[-1].endswith('…'))
            self.assertTrue(all(font.getlength(line) <= 215 for line in rows))

    def test_position_obeys_negative_monitor_work_area_and_avoids_both_owners(self):
        work, size = (-1280, -140, 0, 820), (380, 92)
        for anchor in [(-1280, -140, -1210, -70), (-70, 750, 0, 820),
                       (-940, 750, -340, 820), (-720, 390, -650, 460)]:
            for position in ('above', 'bottom'):
                with self.subTest(anchor=anchor, position=position):
                    x, y = vc._place(anchor, work, (1000, 400), size, position, 1.25)
                    self.assertTrue(work[0] < x < x+size[0] < work[2])
                    self.assertTrue(work[1] < y < y+size[1] < work[3])
                    self.assertTrue(y + size[1] < anchor[1] or y > anchor[3] or
                                    x + size[0] < anchor[0] or x > anchor[2])
                    if position == 'bottom' and anchor[3] < 700:
                        self.assertEqual((x, y), (-830, 713))
        self.assertIsNone(vc._place((0, 0, 460, 62), (0, 0, 470, 100), (12, 30), size, 'above', 1))

    def test_scene_uses_nearest_monitors_work_rect_and_fails_closed_without_cursor(self):
        def info(handle, result):
            self.assertEqual(handle, 93)
            result.monitor = vc.W.RECT(-1920, 0, 0, 1080)
            result.work = vc.W.RECT(-1920, 0, 0, 1020)
            return True

        def rect(hwnd, result):
            result.left, result.top, result.right, result.bottom = -500, 100, -430, 170
            return True

        with mock.patch.multiple(mini_edge, _visible=lambda _: True, _iconic=lambda _: False, _rect=rect), \
             mock.patch.multiple(vc, _monitor=mock.DEFAULT, _info=info, _dpi=lambda _: 144, _cursor=mock.DEFAULT) as api:
            api['_monitor'].return_value = 93
            self.assertEqual(vc._scene(421), ((-500, 100, -430, 170), (-1920, 0, 0, 1020), (0, 0), 1.5))
            api['_monitor'].assert_called_once_with(421, 2)
            api['_cursor'].return_value = False
            self.assertIsNone(vc._scene(421))


class CaptionWindowTests(unittest.TestCase):
    def setUp(self):
        self.log = mock.Mock()
        self.form = SimpleNamespace(IsDisposed=False, IsHandleCreated=True, InvokeRequired=True,
                                    Handle=SimpleNamespace(ToInt64=lambda: 421), Invoke=mock.Mock())
        self.form.Invoke.side_effect = lambda fn: fn()
        self.timer = mock.MagicMock()
        self.enterContext(mock.patch.dict(sys.modules, {
            'System': SimpleNamespace(Action=lambda fn: fn),
            'System.Windows.Forms': SimpleNamespace(Timer=lambda: self.timer),
        }))
        self.native = self.enterContext(mock.patch.multiple(
            mini_edge, _create=mock.DEFAULT, _destroy=mock.DEFAULT,
            _upload=mock.DEFAULT, _position=mock.DEFAULT))
        self.create = self.native['_create']
        self.create.return_value = 422
        self.upload = self.native['_upload']
        self.move = self.native['_position']
        self.scene = self.enterContext(mock.patch.object(vc, '_scene'))
        self.area = (0, 0, 1280, 720)
        self.anchor = (610, 400, 670, 460)
        self.scene.return_value = self.anchor, self.area, (0, 0), 1
        self.clock = self.enterContext(mock.patch.object(vc, 'time')).monotonic
        self.clock.return_value = 20.0
        self.caption = vc.VoiceCaption(self.form, self.log)
        self.addCleanup(self.caption.close)

    def test_ui_owned_click_through_popup_and_exact_top_down_premultiplication(self):
        self.caption.show('user', '打开文件夹')
        self.form.Invoke.assert_called_once()
        self.create.assert_called_once()
        style, cls, title, popup, _, _, width, height, owner, *_ = self.create.call_args.args
        # WS_EX_LAYERED | TRANSPARENT | TOOLWINDOW | NOACTIVATE. WS_POPUP, not CHILD.
        self.assertEqual(style, 0x80000 | 0x20 | 0x80 | 0x8000000)
        self.assertEqual((cls, title, popup, owner), ('STATIC', '', 0x80000000, 421))
        self.assertEqual(self.move.call_args.args[-1] & 0x54, 0x54)  # show with no focus/z-order change
        expected = vc.render_caption('user', '打开文件夹')
        self.assertEqual((width, height), expected.size)
        self.assertEqual(self.upload.call_args.kwargs, {'height': height})
        hwnd, _, _, side, pixels = self.upload.call_args.args
        self.assertEqual((hwnd, side), (422, width))
        raw = expected.tobytes()
        bgra = bytearray()
        for i in range(0, len(raw), 4):
            r, g, b, a = raw[i:i+4]
            bgra.extend(((b*a+127)//255, (g*a+127)//255, (r*a+127)//255, a))
        self.assertTrue(pixels == bgra, 'expected premultiplied top-down BGRA')
        self.caption.close()
        self.caption.close()
        self.caption.show('user', '已关闭')
        self.assertEqual(self.form.Invoke.call_count, 2)
        self.native['_destroy'].assert_called_once_with(422)
        self.timer.Dispose.assert_called_once()
        self.log.assert_not_called()

    def test_replacement_expiry_and_stale_ticks_cannot_revive_a_caption(self):
        self.caption.show('user', '你好', ttl_ms=2000)
        self.clock.return_value = 21.5
        self.caption.show('assistant', '有需要我处理的吗？', ttl_ms=3000)
        self.assertLessEqual(self.timer.Interval, 100)
        self.timer.Start.assert_called_once()
        self.create.assert_called_once()
        self.assertEqual(self.upload.call_count, 2)
        self.clock.return_value = 22.1
        self.caption._tick(None, None)
        self.assertFalse(self.move.call_args.args[-1] & 0x80)
        self.clock.return_value = 24.5
        self.caption._tick(None, None)
        self.assertTrue(self.move.call_args.args[-1] & 0x80)
        self.timer.Stop.assert_called_once()
        self.timer.Dispose.assert_called_once()
        self.move.reset_mock()
        self.caption.hide()
        self.caption._tick(None, None)
        self.caption.follow()
        self.move.assert_not_called()
        self.log.assert_not_called()

    def test_persistent_question_yields_to_pointer_and_owner_without_rerender(self):
        self.caption.show('assistant', '继续吗？', persistent=True)
        x, y = self.move.call_args.args[2:4]
        w, h = self.create.call_args.args[6:8]
        self.assertEqual(y + h, self.anchor[1] - 12)
        self.clock.return_value += 3600
        self.scene.return_value = self.anchor, self.area, (x - 8, y + 3), 1
        self.move.side_effect = lambda *_: self.caption.follow() or True  # synchronous re-entry
        self.caption._tick(None, None)
        self.assertGreater(self.move.call_args.args[3], self.anchor[3])
        self.assertEqual(self.move.call_count, 2)
        self.scene.return_value = None  # owner minimized or pointer location unavailable
        self.caption.follow()
        self.assertTrue(self.move.call_args.args[-1] & 0x80)
        self.scene.return_value = (90, 100, 150, 160), self.area, (900, 50), 1
        self.caption.follow()
        self.assertEqual(self.move.call_args.args[2:4], ((240-w)//2, 100-12-h))
        self.upload.assert_called_once()
        self.move.reset_mock()
        self.caption.hide()
        self.caption.hide()
        self.caption._tick(None, None)
        self.move.assert_called_once()
        self.assertTrue(self.move.call_args.args[-1] & 0x80)
        self.log.assert_not_called()

    def test_dynamic_dpi_and_no_safe_location_then_show_only_current_content(self):
        self.scene.return_value = self.anchor, (0, 0, 1280, 490), (640, 380), 1
        self.caption.show('assistant', '一条消息')
        self.create.assert_not_called()
        self.scene.return_value = self.anchor, self.area, (0, 0), 1
        self.caption.follow()
        self.assertEqual(self.upload.call_args.kwargs['height'], 44)
        self.scene.return_value = self.anchor, self.area, (0, 0), 1.5
        self.caption.follow()
        self.assertEqual(self.upload.call_args.kwargs['height'], 66)
        self.create.assert_called_once()
        self.caption.show('user', ' ')
        self.assertTrue(self.move.call_args.args[-1] & 0x80)
        self.log.assert_not_called()

    def test_hide_invalidates_even_a_show_still_in_the_invoke_queue(self):
        pending = []
        self.form.Invoke.side_effect = pending.append
        self.caption.show('user', '旧内容')
        self.caption.hide()
        for action in reversed(pending):
            action()
        self.create.assert_not_called()
        self.timer.Start.assert_not_called()

    def test_failed_upload_cleans_up_without_logging_private_text(self):
        self.upload.side_effect = OSError('保密内容')
        self.caption.show('user', '保密内容')
        self.native['_destroy'].assert_called_once_with(422)
        self.timer.Dispose.assert_called_once()
        self.assertEqual(self.caption.hwnd, 0)
        self.log.assert_called_once()
        self.assertNotIn('保密内容', str(self.log.call_args))

    def test_owner_teardown_stops_timer_without_reusing_an_invalid_hwnd(self):
        self.caption.show('assistant', '是否继续？', persistent=True)
        self.form.IsDisposed = True
        self.form.IsHandleCreated = False
        self.form.InvokeRequired = False
        self.caption._tick(None, None)
        self.caption.close()
        self.timer.Dispose.assert_called_once()
        self.native['_destroy'].assert_not_called()
        self.assertFalse(self.caption.hwnd)
        self.log.assert_not_called()


if __name__ == '__main__':
    unittest.main()
