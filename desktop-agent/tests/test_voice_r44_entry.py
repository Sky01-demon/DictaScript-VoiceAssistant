"""No desktop access: generated dialog pixels, fake targets and in-memory OCR only."""
from dataclasses import replace
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import wechat_entry as entry
import wechat_session as wx


def dialog(dpi=96, *, fill='#07c160', ink='white', text='进入微信', dx=0,
           radius=6, top=290, width=192, height=40, aa=1):
    """Dimensions in DIP, box exclusive; supersampling also blends the outline."""
    def px(n):
        return round(n*dpi/96)

    size = px(320), px(440)
    image = Image.new('RGB', (size[0]*aa, size[1]*aa), '#f4f4f4')
    draw = ImageDraw.Draw(image)
    x, y = px(160+dx-width/2), px(top)
    w, h = px(width), px(height)
    draw.rounded_rectangle((aa*x, aa*y, aa*(x+w)-1, aa*(y+h)-1), radius=aa*px(radius), fill=fill)
    if text:
        font = ImageFont.truetype(str(Path(os.environ['WINDIR'])/'Fonts/msyh.ttc'), aa*px(17))
        draw.text((aa*(x+w//2), aa*(y+h//2-px(2))), text, fill=ink, font=font, anchor='mm')
    if aa != 1:
        image = image.resize(size, Image.Resampling.LANCZOS)
    return image, (x, y, x+w, y+h)


class Entry(unittest.TestCase):
    def setUp(self):
        self.load()
        self.stop = Mock(return_value=False)
        self.trusted = self.enterContext(patch.object(wx, '_trusted', side_effect=lambda *_a, **_k: self.target))
        self.crop = self.enterContext(patch.object(wx, '_crop', side_effect=self.region))
        self.render = self.enterContext(patch.object(entry.wechat_surface, 'read',
            side_effect=lambda target,check:self.region(target,(0,self.image.height//2,*self.image.size))))
        self.hit = self.enterContext(patch.object(wx, '_physical_hit', return_value=('client', 'focus')))
        self.ready = self.enterContext(patch.object(entry, '_main_ready', return_value=True))
        self.scan = self.enterContext(patch.object(wx, '_scan', wraps=wx._scan))
        self.click = Mock(side_effect=lambda x, y, guard: guard() and guard())

    def load(self, dpi=96, **kwargs):
        self.image, self.box = dialog(dpi, **kwargs)
        self.target = wx.Target(19, 23, 37, 53, r'c:\synthetic\weixin.exe', 'qt51514qwindowicon',
                                (-707, 51, *self.image.size), dpi)

    def region(self, target, box):
        self.assertIs(target, self.target)
        w, h = self.image.size
        self.assertEqual(box, (0, h//2, w, h))
        return self.image.crop(box)

    def run_entry(self):
        result = entry.run(self.target, self.stop, self.click)
        self.assertNotIn(self.target.path, repr(result))
        if not result['ok']:
            diag = result['entry_diag']
            self.assertEqual(set(diag)-{'render','band'}, {'stage', 'width', 'height', 'dpi', 'candidates', 'blank'})
            self.assertTrue(all(type(v) is int for v in diag.values()))
            self.assertEqual((diag['width'], diag['height'], diag['dpi']), (*self.image.size, self.target.dpi))
        return result

    def test_real_local_ocr_for_dim_pale_rounded_offset_and_antialiased_buttons(self):
        for dpi, fill, ink, dx, radius, aa in (
                (96, '#91bdab', 'white', -20, 20, 1),
                (120, '#def9ec', '#173629', 24, 16, 3),
                (144, '#c9ecd7', '#087d40', 16, 20, 3),
                (168, '#07c160', '#f1f3f2', -18, 6, 2),
                (192, '#07c160', 'black', 0, 10, 1)):
            with self.subTest(dpi=dpi):
                self.load(dpi, fill=fill, ink=ink, dx=dx, radius=radius, aa=aa)
                self.scan.reset_mock(); self.click.reset_mock(); self.crop.reset_mock()
                result = self.run_entry()
                self.assertTrue(result['ok'] and result['verified'], result)
                self.scan.assert_called_once()
                self.click.assert_called_once()
                self.assertEqual(self.crop.call_count, 4)  # locate and three unchanged guards
                x, y, guard = self.click.call_args.args
                l, t, r, b = self.box
                self.assertAlmostEqual(x, self.target.rect[0]+(l+r)//2, delta=1)
                self.assertAlmostEqual(y, self.target.rect[1]+(t+b)//2, delta=1)
                self.assertFalse(guard())
                self.assertEqual(self.crop.call_count, 4)
                glyphs = self.scan.call_args.args[0]
                self.assertEqual(glyphs.mode, 'L')
                self.assertLessEqual(glyphs.width, r-l+2)
                self.assertLessEqual(glyphs.height, b-t+2)

    def test_uniform_or_nearly_uniform_qt_surface_remains_terminal_when_render_also_blank(self):
        for color in ('black', 'white', '#f3f3f3', '#252525', '#07c160'):
            with self.subTest(color=color):
                self.image = Image.new('RGB', self.image.size, color)
                if color == '#252525':
                    self.image.putpixel((100, 401), (33, 33, 33))
                self.crop.reset_mock()
                self.render.reset_mock()
                result = self.run_entry()
                self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_BLANK')
                self.assertEqual(result['entry_diag'], dict(stage=entry._BUTTON, width=320, height=440,
                                                           dpi=96, candidates=0, blank=1, render=1))
                self.render.assert_called_once()
                self.assertFalse(result['attempted'])
                self.crop.assert_called_once_with(self.target, (0, 220, 320, 440))
        self.hit.assert_not_called(); self.scan.assert_not_called(); self.click.assert_not_called()

    def test_reject_wrong_color_far_offset_bad_shape_or_visible_cut_edge(self):
        for kwargs in (dict(fill='#5f98d0'), dict(fill='#12ceca'), dict(fill='#8fcd20'), dict(fill='#d9dfdb'),
                       dict(dx=44), dict(width=80), dict(width=102, height=51), dict(height=18),
                       dict(top=220), dict(top=214), dict(top=406), dict(width=320, radius=20),
                       dict(width=300, dx=14), dict(width=300, dx=-14)):
            with self.subTest(kwargs=kwargs):
                self.load(**kwargs)
                result = self.run_entry()
                self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_BUTTON', result)
                self.assertEqual(result['entry_diag']['blank'], 0)
        self.scan.assert_not_called(); self.click.assert_not_called()

    def test_no_ranking_between_adjacent_stacked_or_partially_clipped_buttons(self):
        for other in ((88, 359, 231, 397), (88, 208, 231, 231), (88, 432, 231, 455), (208, 290, 307, 329)):
            with self.subTest(other=other):
                self.load(width=90, dx=-14) if other[1] == 290 else self.load()
                ImageDraw.Draw(self.image).rectangle(other, fill='#ceebdc')
                result = self.run_entry()
                self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_BUTTON')
                self.assertEqual(result['entry_diag']['candidates'], 2)
        self.scan.assert_not_called(); self.click.assert_not_called()

    def test_no_ink_or_insufficient_contrast_is_not_a_label(self):
        for kwargs in (dict(text=''), dict(ink='#0bc564')):
            self.load(**kwargs)
            result = self.run_entry()
            self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_LABEL')
        self.scan.assert_not_called(); self.click.assert_not_called()

    def test_precise_single_enclosed_label_required_and_ocr_data_never_exported(self):
        correct = ('进入微信', 62, 10, 130, 30)
        for rows in ([], [correct, correct], [('进入微信!', *correct[1:])], [('确认登录', *correct[1:])],
                     [('隐私资料001', *correct[1:])], [('进入微信', 0, 10, 191, 30)],
                     [('进入微信', 24, 10, 92, 30)], [('进入微信', 62, 1, 130, 17)]):
            with self.subTest(rows=rows):
                self.scan.reset_mock(); self.scan.return_value = rows
                result = self.run_entry()
                self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_LABEL')
                self.assertEqual(result['entry_diag']['stage'], entry._LABEL)
                self.assertNotIn('隐私', repr(result))
                self.scan.assert_called_once()
        self.click.assert_not_called(); self.ready.assert_not_called()

    def test_identity_geometry_scale_or_stop_changes_during_capture_veto_ocr(self):
        for changes in (dict(hwnd=99), dict(created=3), dict(pid=1), dict(dpi=192),
                        dict(rect=(-705, 51, 320, 440)), dict(rect=(-707, 51, 320, 450))):
            with self.subTest(changes=changes):
                self.trusted.side_effect = [self.target, replace(self.target, **changes)]
                self.crop.reset_mock()
                result = self.run_entry()
                self.assertEqual(result['error_code'], 'E_WECHAT_CHANGED')
                self.crop.assert_called_once()
        self.trusted.side_effect = [self.target]
        self.stop.side_effect = [False, True]
        self.assertTrue(self.run_entry()['cancelled'])
        self.hit.assert_not_called(); self.scan.assert_not_called(); self.click.assert_not_called()

    def test_wrong_crop_size_is_not_reinterpreted_or_retried(self):
        self.crop.side_effect = None
        self.crop.return_value = self.image
        result = self.run_entry()
        self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_CHANGED')
        self.assertEqual(result['entry_diag']['stage'], entry._CAPTURE)
        self.crop.assert_called_once(); self.scan.assert_not_called(); self.click.assert_not_called()

    def test_side_occlusion_with_center_clear(self):
        self.hit.side_effect = lambda _, x, y, **kw: 'other' if x < -600 else 'client'
        result = self.run_entry()
        self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_CHANGED')
        self.scan.assert_not_called(); self.click.assert_not_called()

    def test_no_second_ocr_or_press_if_blank_after_hover(self):
        def dispatch(x, y, guard):
            self.assertTrue(guard())
            self.image = Image.new('RGB', self.image.size, 'black')
            return guard()

        self.scan.return_value = [('进入微信', 62, 10, 130, 30)]
        self.click.side_effect = dispatch
        result = self.run_entry()
        self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_BLANK')
        self.assertEqual(result['entry_diag']['blank'], 1)
        self.assertFalse(result['verified'])
        self.render.assert_not_called()
        self.scan.assert_called_once(); self.click.assert_called_once(); self.ready.assert_not_called()

    def test_exact_label_is_not_a_receipt_for_phone_authorization(self):
        self.scan.return_value = [('进入微信', 62, 10, 130, 30)]
        self.ready.return_value = False
        result = self.run_entry()
        self.assertEqual(result['error_code'], 'E_WECHAT_ENTRY_PENDING')
        self.assertFalse(result['verified'] or result['ok'])
        self.assertIn('手机确认', result['detail'])
        self.assertEqual(result['entry_diag']['stage'], entry._MAIN)
        self.scan.assert_called_once(); self.click.assert_called_once(); self.ready.assert_called_once()


if __name__ == '__main__':
    unittest.main()
