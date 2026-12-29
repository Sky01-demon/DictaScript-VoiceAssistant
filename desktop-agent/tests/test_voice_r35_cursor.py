"""Exercise real cursor artwork but only simulated WinForms, monitors, and HWNDs."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import assistant_cursor as ac
import mini_edge


class CursorArtTests(unittest.TestCase):
    def test_compact_antialiased_two_tone_arrow_with_waveform_badge(self):
        image, hot = ac.render_cursor()
        self.assertEqual((image.mode, image.size), ('RGBA', (48, 48)))
        self.assertGreater(image.getpixel(hot)[3], 200)
        alpha = image.getchannel('A')
        self.assertLess(sum(alpha.tobytes()) / 255, 600)
        self.assertGreater(len(set(alpha.tobytes())), 30)
        self.assertEqual(alpha.getpixel((0, 0)), 0)
        colors = image.getcolors(image.width * image.height)
        self.assertGreater(sum(n for n, (r,g,b,a) in colors if r < 180 and 175 < g < b and b>235 and a > 235), 30)
        self.assertGreater(sum(n for n, (r,g,b,a) in colors if 80<r<145 and g<135 and b>170 and a > 235), 25)
        self.assertFalse(any(g > b + 20 and g > r + 30 and a > 235 for _,(r,g,b,a) in colors))
        # A light centre bar in the dark circular badge, well behind the tip.
        self.assertGreater(image.getpixel((30, 31))[1], 220)
        self.assertLess(image.getpixel((27, 27))[1], 100)

    def test_hollow_contact_feedback_anchor_and_distinct_states_at_multiple_dpis(self):
        for scale in (1, 1.25, 1.5, 2, 3):
            images = set()
            for kind in ('move', 'click', 'drag', 'scroll'):
                with self.subTest(kind=kind, scale=scale):
                    image, hot = ac.render_cursor(kind, scale)
                    self.assertEqual(hot, (round(12 * scale),) * 2)
                    self.assertEqual(image.size, (round(48 * scale),) * 2)
                    images.add(image.tobytes())
                    if kind == 'move':
                        continue
                    self.assertEqual(image.getpixel(hot)[3], 0)
                    if kind in ('click', 'drag'):
                        radius = round((7.5 if kind == 'click' else 5.8) * scale)
                        for dx, dy in [(0, radius), (0, -radius), (radius, 0), (-radius, 0)]:
                            self.assertGreater(image.getpixel((hot[0]+dx, hot[1]+dy))[3], 220)
            self.assertEqual(len(images), 4)


class CursorWindowTests(unittest.TestCase):
    def setUp(self):
        self.form = SimpleNamespace(IsDisposed=False, IsHandleCreated=True, InvokeRequired=True,
                                    Handle=SimpleNamespace(ToInt64=lambda: 501),
                                    Invoke=mock.Mock(side_effect=lambda fn: fn()))
        self.timer = mock.MagicMock()
        self.enterContext(mock.patch.dict(sys.modules, {
            'System': SimpleNamespace(Action=lambda fn: fn),
            'System.Windows.Forms': SimpleNamespace(Timer=lambda: self.timer),
        }))
        self.native = self.enterContext(mock.patch.multiple(
            mini_edge, _create=mock.DEFAULT, _upload=mock.DEFAULT, _position=mock.DEFAULT,
            _destroy=mock.DEFAULT, _visible=mock.DEFAULT, _iconic=mock.DEFAULT))
        self.native['_visible'].return_value = True
        self.native['_iconic'].return_value = False
        self.create, self.upload = self.native['_create'], self.native['_upload']
        self.move, self.destroy = self.native['_position'], self.native['_destroy']
        self.create.return_value = 502
        self.dpi = 96

        def get_info(monitor, info):
            info.monitor = ac.W.RECT(-1920, -120, 0, 960)
            return True

        def get_dpi(monitor, kind, dx, dy):
            dx.value = dy.value = self.dpi
            return 0

        self.monitor = self.enterContext(mock.patch.object(ac, '_monitor', return_value=23))
        self.enterContext(mock.patch.multiple(ac, _info=get_info, _dpi=get_dpi))
        self.clock = self.enterContext(mock.patch.object(ac, 'time')).monotonic
        self.clock.return_value = 7.0
        ac._sprite.cache_clear()
        self.addCleanup(ac._sprite.cache_clear)
        self.log = mock.Mock()
        self.cursor = ac.AssistantCursor(self.form, self.log)
        self.addCleanup(self.cursor.close)

    def test_owned_nonactivating_click_through_popup_and_premultiplied_pixels(self):
        self.assertTrue(self.cursor.show(-312, -45))
        self.form.Invoke.assert_called_once()
        self.create.assert_called_once_with(0x80000 | 0x20 | 0x80 | 0x8000000,
                                            'STATIC', '', 0x80000000, -324, -57,
                                            48, 48, 501, None, None, None)
        self.assertEqual(self.move.call_args.args[-1] & 0x255, 0x255)
        hwnd, x, y, side, pixels = self.upload.call_args.args
        self.assertEqual((hwnd, x, y, side), (502, -324, -57, 48))
        expected = ac.render_cursor()[0].tobytes()
        bgra = bytearray()
        for i in range(0, len(expected), 4):
            r, g, b, a = expected[i:i+4]
            bgra.extend(((b*a+127)//255, (g*a+127)//255, (r*a+127)//255, a))
        self.assertTrue(pixels == bgra)
        self.cursor.close()
        self.cursor.close()
        self.assertFalse(self.cursor.show(-300, 20))
        self.timer.Dispose.assert_called_once()
        self.destroy.assert_called_once_with(502)
        self.log.assert_not_called()

    def test_physical_hotspot_at_mixed_dpi_right_and_bottom_edges(self):
        self.dpi = 144
        self.assertTrue(self.cursor.show(-1, 959, kind='click'))
        _, x, y, side, pixels = self.upload.call_args.args
        image, (hx, hy) = ac.render_cursor('click', 1.5)
        self.assertEqual((x + side - 1 - hx, y + side - 1 - hy), (-1, 959))
        self.assertTrue(pixels == image.transpose(Image.Transpose.ROTATE_180).convert('RGBa').tobytes('raw', 'BGRa'))
        self.dpi = 120
        self.assertTrue(self.cursor.show(-800, 400, kind='click'))
        self.assertEqual(self.upload.call_args.args[1:4], (-815, 385, 60))
        self.create.assert_called_once()

    def test_drag_reuses_sprite_upload_window_and_timer_refreshes_deadline(self):
        with mock.patch.object(ac, 'render_cursor', wraps=ac.render_cursor) as render:
            for x in range(-900, -800):
                self.assertTrue(self.cursor.show(x, 32, kind='drag'))
            self.clock.return_value = 9.3
            self.assertTrue(self.cursor.show(-801, 32, kind='drag'))
            render.assert_called_once()
            self.create.assert_called_once()
            self.upload.assert_called_once()
            self.timer.Start.assert_called_once()
            self.assertLessEqual(self.timer.Interval, 100)
            self.clock.return_value = 10
            self.cursor._tick(None, None)
            self.timer.Stop.assert_not_called()
            self.clock.return_value = 12
            self.cursor._tick(None, None)
            self.cursor._tick(None, None)
            self.assertEqual(self.move.call_args.args[-1] & 0x94, 0x94)
            self.timer.Dispose.assert_called_once()
            self.assertTrue(self.cursor.show(-500, 200, kind='drag'))
            self.create.assert_called_once()
            self.upload.assert_called_once()
            self.cursor.hide()
            self.assertEqual(self.move.call_args.args[-1] & 0x94, 0x94)

    def test_hide_invalidates_pending_invoke_and_never_reports_queued_success(self):
        pending = []
        self.form.Invoke.side_effect = pending.append
        self.assertFalse(self.cursor.show(-312, 50))
        self.cursor.hide()
        for fn in reversed(pending):
            fn()
        self.create.assert_not_called()
        self.timer.Start.assert_not_called()

    def test_invalid_destination_invisible_or_minimized_owner_cannot_succeed(self):
        self.monitor.return_value = 0
        self.assertFalse(self.cursor.show(100, 50))
        self.monitor.return_value = 23
        self.assertFalse(self.cursor.show(-300, 30, ttl_ms=0))
        self.native['_iconic'].return_value = True
        self.assertFalse(self.cursor.show(-300, 30))
        self.create.assert_not_called()
        self.native['_iconic'].return_value = False
        self.native['_visible'].side_effect = lambda h: h == 501
        self.assertFalse(self.cursor.show(-300, 30))
        self.destroy.assert_called_once_with(502)

    def test_upload_error_destroys_popup_without_leaking_sensitive_details(self):
        self.upload.side_effect = OSError('private detail')
        self.assertFalse(self.cursor.show(-312, 50))
        self.destroy.assert_called_once_with(502)
        self.assertFalse(self.cursor.hwnd)
        self.log.assert_called_once()
        self.assertNotIn('private detail', str(self.log.call_args))

    def test_owner_disposal_drops_stale_handle_and_releases_timer(self):
        self.assertTrue(self.cursor.show(-312, 50))
        self.form.IsDisposed, self.form.IsHandleCreated, self.form.InvokeRequired = True, False, False
        self.cursor.close()
        self.timer.Dispose.assert_called_once()
        self.destroy.assert_not_called()
        self.assertFalse(self.cursor.hwnd)


if __name__ == '__main__':
    unittest.main()
