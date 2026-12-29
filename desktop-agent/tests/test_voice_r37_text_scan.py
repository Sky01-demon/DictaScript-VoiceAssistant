"""No desktop access: only synthetic, in-memory name strips and fake word boxes."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import local_text_scan as ocr


class TextScanTests(unittest.TestCase):
    def setUp(self):
        self.image = Image.new('RGB', (160, 36), 'white')

    def test_reading_order_gaps_spacing_and_exclusive_pixel_bounds(self):
        # OCR can return whole columns rather than rows or split one Latin word.
        words = [
            [('B', 4, 66, 14, 88), ('eta', 16, 66, 48, 88), ('Test', 58, 66, 106, 88)],
            [('组', 36, 8, 64, 35), ('小', 5, 7, 34, 34), ('15:00', 346, 5, 441, 33)],
            [('16:30', 340, 64, 488, 86)],
        ]
        with patch.object(ocr, '_recognize', return_value=words):
            self.assertEqual(ocr.scan(self.image, lambda: False), [
                ('小组', 1, 2, 22, 12), ('15:00', 115, 1, 147, 11),
                ('Beta Test', 1, 22, 36, 30), ('16:30', 113, 21, 160, 29),
            ])

    def test_no_engine_and_internal_errors_have_safe_messages(self):
        for error in (ocr._NoEngine(), OSError('private test text'), TimeoutError('private test text')):
            with self.subTest(error=type(error)), patch.object(ocr, '_recognize', side_effect=error):
                with self.assertRaisesRegex(RuntimeError, '本机') as caught:
                    ocr.scan(self.image, lambda: False)
                self.assertNotIn('private test text', str(caught.exception))

    def test_invalid_dimensions_rejected_before_engine(self):
        with patch.object(ocr, '_recognize') as engine:
            for size in ((0, 3), (10001, 2)):
                with self.assertRaises(RuntimeError):
                    ocr.scan(Image.new('L', size), lambda: False)
            engine.assert_not_called()

    def test_stop_before_engine_and_before_return(self):
        with patch.object(ocr, '_recognize', return_value=[]) as engine:
            with self.assertRaises(InterruptedError):
                ocr.scan(self.image, lambda: True)
            engine.assert_not_called()
            with self.assertRaises(InterruptedError):
                ocr.scan(self.image, lambda: engine.called)

    def test_pending_operation_canceled_on_stop_or_timeout(self):
        for stop, deadline, reason in [(True, float('inf'), InterruptedError), (False, 0, TimeoutError)]:
            api, info = Mock(), object()
            with self.assertRaises(reason):
                ocr._wait(api, info, lambda: stop, deadline)
            api.cancel.assert_called_once_with(info)


@unittest.skipUnless(sys.platform == 'win32', 'Requires the installed Windows OCR recognizer')
class WindowsTextScanTests(unittest.TestCase):
    def test_real_isolated_band_returns_one_original_row(self):
        font = ImageFont.truetype(str(Path(os.environ['WINDIR']) / 'Fonts' / 'msyh.ttc'), 18)
        for title in ('软件测试群', '项目讨论组', '文件传输助手'):
            strip = Image.new('RGB', (220, 32), 'white')
            ImageDraw.Draw(strip).text((8, 3), title, font=font, fill='#222222')
            rows = ocr.scan(strip, lambda: False)
            self.assertEqual([row[0] for row in rows], [title])
            self.assertTrue(0 <= rows[0][2] < rows[0][4] <= strip.height)

    def test_real_chinese_english_time_and_dark_theme(self):
        names = ['软件测试群', '项目讨论组', '文件传输助手', 'Beta Test Team']
        font_path = str(Path(os.environ['WINDIR']) / 'Fonts' / 'msyh.ttc')
        for size, background, ink in [(24, '#ffffff', '#222222'), (18, '#303030', '#dcdcdc')]:
            with self.subTest(size=size):
                image = Image.new('RGB', (400, 192), background)
                draw = ImageDraw.Draw(image)
                font = ImageFont.truetype(font_path, size)
                for i, name in enumerate(names):
                    draw.text((8, 6 + i * 48), name, font=font, fill=ink)
                    draw.text((300, 6 + i * 48), '13:45', font=font, fill=ink)
                before = image.tobytes()
                rows = ocr.scan(image, lambda: False)
                self.assertEqual(image.tobytes(), before)
                labels = [row for row in rows if row[1] < 250]
                self.assertEqual([row[0] for row in labels], names)
                self.assertEqual(len(rows) - len(labels), len(names))
                for i, (_, x, y, r, b) in enumerate(labels):
                    self.assertTrue(5 <= x <= 12 and x < r < 250)
                    self.assertTrue(i * 48 <= y < b <= (i + 1) * 48)

    def test_cancel_real_async_operation_then_reuse_engine(self):
        image = Image.new('L', (192, 32), 255)
        original_wait = ocr._wait

        def cancel(api, info, should_stop, deadline):
            original_wait(api, info, lambda: True, deadline)

        with patch.object(ocr, '_wait', side_effect=cancel):
            with self.assertRaises(InterruptedError):
                ocr.scan(image, lambda: False)
        self.assertEqual(ocr.scan(image, lambda: False), [])


if __name__ == '__main__':
    unittest.main()
