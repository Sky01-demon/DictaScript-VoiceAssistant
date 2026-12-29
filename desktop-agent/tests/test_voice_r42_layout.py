"""Only generated pixels, fake Win32 and local stubs; no desktop, UIA or OCR."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wechat_session as wx
import wechat_uia as ui
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


class HeaderTests(unittest.TestCase):
    def setUp(self):
        self.native = self.enterContext(patch.object(wp, '_native', side_effect=AssertionError('native')))
        self.scan = self.enterContext(patch.object(wx, '_scan', side_effect=AssertionError('OCR')))

    def tearDown(self):
        self.native.assert_not_called()
        self.scan.assert_not_called()

    def layout(self, image, dpi=96, physical=True, client=1000):
        scale = dpi / 96
        width = round(client * scale)
        target = wx.Target(7, 8, 9, 10, '私密', 'qt51514qwindowicon', (-970, 40, width, round(700 * scale)), dpi)
        crop_width = min(round(650 * scale), round(width * .65)) if physical else min(round(520 * scale), round(width * .58))
        box = (0, 0, crop_width, round(56 * scale))
        with patch.object(wx, '_crop', side_effect=lambda _, area: image.crop(area)) as crop:
            try:
                return wx._layout(target, physical=physical)
            finally:
                crop.assert_called_once_with(target, box)

    def refused(self, image, **kwargs):
        with self.assertRaises(wx._Fail) as err:
            self.layout(image, **kwargs)
        self.assertEqual(err.exception.code, 'E_WECHAT_LAYOUT')
        self.assertNotRegex(str(err.exception), r'私密|[a-zA-Z0-9]')
        return str(err.exception)

    def test_one_physical_pixel_low_contrast_light_dark_and_blank_inset(self):
        for dpi in (96, 120, 144, 168, 192, 216):
            px = lambda n: round(n * dpi / 96)
            for bg, ink in ((245, 243), (34, 36)):
                with self.subTest(dpi=dpi, bg=bg):
                    x = px(316) + 1
                    image = Image.new('RGB', (px(650), px(56)), (bg,) * 3)
                    draw = ImageDraw.Draw(image)
                    draw.line((x, px(24), x, px(56) - 1), fill=(ink,) * 3)
                    draw.rectangle((0, px(56) - px(1), px(650), px(56)), fill=(120,) * 3)
                    # A search control and title strokes do not touch the bottom.
                    draw.rounded_rectangle((px(90), px(14), px(270), px(43)), radius=px(4), fill=(128,) * 3)
                    draw.rectangle((x + px(17), px(20), x + px(76), px(37)), fill=(190,) * 3)
                    for physical in (True, False):
                        self.assertEqual(self.layout(image, dpi, physical), x + 1)

    def test_subpixel_step_and_ridge_across_several_physical_pixels(self):
        for dpi in (96, 120, 144, 192):
            scale = dpi / 96
            for colors in ((240, 241, 242), (240, 239, 238, 239, 240), (240, 231, 231, 247)):
                with self.subTest(dpi=dpi, colors=colors):
                    x = round(277 * scale)
                    array = np.full((round(56 * scale), round(650 * scale), 3), colors[0], dtype=np.uint8)
                    for offset, value in enumerate(colors[1:]):
                        array[round(16 * scale):, x + offset:] = value
                    self.assertEqual(self.layout(Image.fromarray(array), dpi), x + len(colors) - 2)

    def test_luminance_conversion_can_hide_a_stable_colour_edge(self):
        image = Image.new('RGB', (650, 56), (225, 225, 225))
        ImageDraw.Draw(image).rectangle((346, 17, 649, 55), fill=(229, 223, 225))
        self.assertEqual(image.convert('L').getextrema(), (225, 225))
        self.assertEqual(self.layout(image), 346)

    def test_position_follows_observed_edge_not_client_fraction_or_dpi_guess(self):
        for physical, client, x in ((True, 600, 221), (True, 800, 454), (True, 1900, 608),
                                    (False, 600, 271), (False, 1200, 489)):
            with self.subTest(physical=physical, client=client, x=x):
                image = Image.new('RGB', (650, 56), '#181818')
                ImageDraw.Draw(image).rectangle((x, 0, 649, 55), fill='#2b2b2b')
                self.assertEqual(self.layout(image, physical=physical, client=client), x)

    def test_missing_search_control_partial_and_inverted_edges_do_not_authorize(self):
        image = Image.new('RGB', (650, 56), '#f5f5f5')
        absent = self.refused(image)
        for top, bottom in ((0, 45), (6, 51), (11, 47), (29, 55), (14, 55), (0, 55)):
            with self.subTest(top=top, bottom=bottom):
                item = image.copy()
                ImageDraw.Draw(item).rectangle((90, top, 285, bottom), fill='#a0a0a0')
                self.refused(item)
        for y in range(56):
            image.putpixel((298, y), (239 if y % 2 else 251,) * 3)
        self.refused(image)
        ImageDraw.Draw(image).line((298, 0, 298, 55), fill='#f4f4f4')
        self.assertNotEqual(absent, self.refused(image))

    def test_shadow_ramp_repeated_borders_noise_and_clipped_evidence_are_refused(self):
        image = Image.new('RGB', (650, 56), '#e8e8e8')
        for x in (175, 205, 648):
            item = image.copy()
            ImageDraw.Draw(item).rectangle((x, 0, 649, 55), fill='white')
            self.refused(item)
        for offsets in ((0, 2), (0, 5), (0, 20), (0, 230)):
            with self.subTest(offsets=offsets):
                item = image.copy()
                for offset in offsets:
                    ImageDraw.Draw(item).line((288 + offset, 0, 288 + offset, 55), fill='#dcdcdc')
                self.refused(item)
        ramp = np.full((56, 650, 3), 220, dtype=np.uint8)
        for i in range(12):
            ramp[:, 320 + i:] += 1
        self.refused(Image.fromarray(ramp))
        self.refused(Image.fromarray(np.random.default_rng(42).integers(212, 229, (56, 650, 3), dtype=np.uint8)))

    def test_new_weak_edge_and_old_strong_edge_must_not_compete(self):
        for top, bottom in ((0, 55), (0, 44), (17, 55)):
            for color in ('#b0b0b0', '#f3f3f3'):
                item = Image.new('RGB', (650, 56), '#f5f5f5')
                draw = ImageDraw.Draw(item)
                draw.line((320, 18, 320, 55), fill='#f3f3f3')
                draw.line((510, top, 510, bottom), fill=color)
                self.assertIn('多处', self.refused(item))

    def test_nearby_distinct_colour_ridges_are_not_one_dpi_stroke(self):
        item = Image.new('RGB', (650, 56), '#e0e0e0')
        draw = ImageDraw.Draw(item)
        draw.line((302, 0, 302, 55), fill='#c0e0e0')
        draw.line((304, 0, 304, 55), fill='#e0c0e0')
        self.refused(item)

    def test_small_search_panel_alongside_real_low_contrast_step(self):
        item = Image.new('RGB', (650, 56), '#f0f0f0')
        draw = ImageDraw.Draw(item)
        draw.rectangle((92, 12, 275, 45), fill='#f2f2f2')
        draw.rectangle((344, 23, 649, 55), fill='#f2f2f2')
        self.assertEqual(self.layout(item), 344)

    def test_misaligned_or_interrupted_profile_is_not_a_divider(self):
        for feature in ('gap', 'drift', 'texture'):
            with self.subTest(feature=feature):
                image = Image.new('RGB', (650, 56), '#f5f5f5')
                draw = ImageDraw.Draw(image)
                draw.line((301, 0, 301, 55), fill='#d0d0d0')
                if feature == 'gap':
                    draw.line((301, 29, 301, 34), fill='#f5f5f5')
                elif feature == 'drift':
                    draw.line((301, 37, 301, 55), fill='#f5f5f5')
                    draw.line((302, 37, 302, 55), fill='#d0d0d0')
                else:
                    draw.rectangle((297, 22, 298, 35), fill='#303030')
                self.refused(image)


class PhysicalFlowTests(unittest.TestCase):
    def setUp(self):
        w = self.w = FakeWindows()
        w.image, w.dpi = 'Weixin.exe', 96
        w.names = {w.root: 'Qt51514QWindowIcon', w.leaf: 'OtherQtRenderer'}
        w.origin = {w.root: (-900, 40), w.leaf: (-860, 88)}
        w.styles = {w.root: 0x90000000, w.leaf: 0}
        self.enterContext(patch.object(wp, '_native', return_value=(w, w, w)))
        self.enterContext(patch.object(wp, '_assistant_foreground', return_value=False))
        row = NS(pid=w.pid, image=r'c:\fakeapp\weixin.exe', minimized=False)
        win = NS(foreground=lambda: w.active, window=lambda h: row if h == w.root else None)
        self.enterContext(patch.object(wx.app_launch, '_Windows', return_value=win))
        self.enterContext(patch.object(wx.app_launch, '_installations', return_value={row.image: 'wechat'}))
        self.target, reason = wx.bind_target()
        self.assertIsNotNone(self.target, reason)
        self.enterContext(patch.object(ui, 'select_session', return_value={
            'ok': False, 'attempted': False, 'fallback_safe': True, 'error_code': 'E_WECHAT_UIA_EMPTY'}))
        self.enterContext(patch.object(wx, 'time', monotonic=lambda: w.now, sleep=w.sleep))
        self.image = Image.new('RGB', (1000, 900), '#f5f5f5')
        self.draw = ImageDraw.Draw(self.image)
        self.draw.line((314, 18, 314, 55), fill='#f3f3f3')
        for y in (68, 134, 200):
            self.draw.rectangle((74, y, 113, y + 39), fill='#247bc8')
            self.draw.rectangle((124, y + 2, 170, y + 15), fill='#111111')
        self.crop = self.enterContext(patch.object(wx, '_crop', side_effect=lambda _, box: self.image.crop(box)))
        self.scan = self.enterContext(patch.object(wx, '_scan', side_effect=self.recognize))
        self.names = iter(('合成甲组', '合成乙组', '合成丙组'))
        self.down = []
        self.click = Mock(side_effect=self.deliver)

    def tearDown(self):
        self.assertFalse(self.w.sent)
        self.assertEqual(self.w.open, self.w.closed)

    def recognize(self, tile, stop):
        name = next(self.names) if tile.height == 25 else ('合成乙组' if self.down else '其他组')
        return [(name, 7, 6, 63, 20)]

    def deliver(self, x, y, check):
        if not check():
            return False
        self.down.append((x, y))
        return True

    def select(self):
        result = wx.run('合成乙组', self.target, lambda: False, physical_click=self.click)
        self.assertNotIn('合成', repr(result))
        return result

    def test_exact_name_guarded_once_and_verified_without_preview_or_body_crops(self):
        result = self.select()
        self.assertTrue(result['ok'] and result['verified'], result)
        self.assertEqual(self.down, [(-748, 183)])
        allowed = {(0, 0, 650, 56), (57, 52, 156, 895), (321, 6, 761, 55)}
        allowed.update((117, y - 4, 307, y + 21) for y in (68, 134, 200))
        self.assertEqual({c.args[1] for c in self.crop.call_args_list}, allowed)

    def test_ambiguous_before_scan_does_not_read_another_region_or_click(self):
        self.draw.line((488, 17, 488, 55), fill='#e3e3e3')
        result = self.select()
        self.assertEqual(result['error_code'], 'E_WECHAT_LAYOUT')
        self.assertFalse(result['attempted'])
        self.crop.assert_called_once_with(self.target, (0, 0, 650, 56))
        self.scan.assert_not_called()
        self.click.assert_not_called()

    def test_missing_rows_or_partial_name_never_click(self):
        self.names = iter(('合成甲组', '合成乙组副本', '合成丙组'))
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_NOT_FOUND')
        self.draw.rectangle((0, 56, 999, 899), fill='#f5f5f5')
        self.assertEqual(self.select()['error_code'], 'E_WECHAT_ROWS')
        self.click.assert_not_called()

    def test_shifted_divider_or_covered_point_prevents_down_even_after_reservation(self):
        for change in ('divider', 'cover'):
            with self.subTest(change=change):
                self.names = iter(('合成甲组', '合成乙组', '合成丙组'))
                def mutate(x, y, check):
                    self.assertTrue(check())
                    if change == 'divider':
                        self.draw.line((314, 18, 314, 55), fill='#f5f5f5')
                        self.draw.line((317, 18, 317, 55), fill='#f3f3f3')
                    else:
                        self.w.hit = lambda x, y: None
                    return self.deliver(x, y, check)
                self.click.side_effect = mutate
                result = self.select()
                self.assertTrue(result['attempted'], result)
                self.assertFalse(result['ok'] or result['verified'])
                self.assertFalse(self.down)


class WeChat4xLayoutTests(unittest.TestCase):
    def test_unified_title_bar_fallback_detects_body_boundary_and_ocr_names(self):
        image = Image.new('RGB', (650, 56), '#2a2a2b')
        draw = ImageDraw.Draw(image)
        draw.rectangle((0, 32, 313, 55), fill='#3b3b3d')
        draw.rectangle((314, 32, 649, 55), fill='#1e1e1f')
        target = wx.Target(7, 8, 9, 10, '私密', 'qt51514qwindowicon', (-970, 40, 650, 56), 96)
        with patch.object(wx, '_crop', side_effect=lambda _, box: image.crop(box)) as crop:
            self.assertEqual(wx._layout(target, physical=True), 314)
        crop.assert_called_once_with(target, (0, 0, 422, 56))
        self.assertTrue(wx._CONTEXT.layout_new)
        self.assertTrue(wx._ocr_match_name('示例一工作群', '示例-工作群'))
        self.assertTrue(wx._ocr_match_title('示例一工作群 004）', '示例-工作群'))
        self.assertFalse(wx._ocr_match_title('示例-工作群交流群 004）', '示例-工作群'))
        self.assertFalse(wx._ocr_match_name('示例-工作群交流群', '示例-工作群'))
        self.assertFalse(wx._ocr_match_title('搜索', '示例-工作群'))
        wx._CONTEXT.layout_new = False

    def test_new_layout_ocr_find_and_title_use_strict_verified_regions(self):
        frame = Image.new('RGB', (919, 564), '#1e1e1f')
        target = wx.Target(7, 8, 9, 10, '私密', 'qt51514qwindowicon', (0, 0, 919, 564), 120)
        tile = frame.crop((140, 95, 462, 559))
        def scan(img, stop):
            if img.size == tile.size:
                return [('说明', 9, 5, 60, 20), ('示例一工作群', 8, 25, 103, 44),
                        ('其他行', 8, 60, 60, 80)]
            return [('示例一工作群 004）', 10, 30, 150, 48)]
        with patch.object(wx, '_crop', side_effect=lambda _, box: frame.crop(box)), \
                patch.object(wx, '_scan', side_effect=scan), \
                patch.object(wx, '_check'):
            wx._CONTEXT.layout_new = True
            point, box, raw = wx._find(target, 464, '示例-工作群', lambda: False)
            self.assertEqual(point, (195, 129))
            self.assertEqual(box, (143, 116, 248, 143))
            self.assertEqual(raw, frame.crop((143, 116, 248, 143)).tobytes())
            self.assertTrue(wx._title(target, 464, '示例-工作群', lambda: False))
            wx._CONTEXT.layout_new = False


if __name__ == '__main__':
    unittest.main()
