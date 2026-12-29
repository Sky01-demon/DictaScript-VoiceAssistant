"""Edge blending, real GDI clip coverage and lifetime. No screen or input."""
import ctypes as C
import math
import sys
import unittest
from ctypes import wintypes as W
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import mini_edge
import webui


class EdgeTests(unittest.TestCase):
    def test_actual_gdi_clip_plus_alpha_has_one_symmetric_contour(self):
        g = C.WinDLL('gdi32')
        g.CreateEllipticRgn.restype = W.HANDLE
        g.PtInRegion.argtypes = [W.HANDLE, C.c_int, C.c_int]
        g.DeleteObject.argtypes = [W.HANDLE]
        # Include odd sizes and both ends of the allowed physical size range.
        for side in (48, 56, 59, 63, 70, 84, 98, 99, 110):
            with self.subTest(side=side):
                raw = mini_edge.edge_bgra(side)
                self.assertIs(raw, mini_edge.edge_bgra(side))
                self.assertEqual(len(raw), 4 * side**2)
                region = g.CreateEllipticRgn(1, 1, side, side)
                self.assertTrue(region)
                alpha = bytearray(side**2)
                try:
                    for i in range(side**2):
                        y, x = divmod(i, side)
                        b, green, r, a = raw[4*i:4*i+4]
                        self.assertLessEqual(max(b, green, r), a, 'not premultiplied')
                        alpha[i] = 255 if g.PtInRegion(region, x, y) else a
                        d = side / 2 - math.hypot(x + .5 - side / 2, y + .5 - side / 2)
                        if d >= 1:
                            self.assertEqual(alpha[i], 255, (x, y, 'hole at join'))
                        if d <= -.5:
                            self.assertEqual(alpha[i], 0, (x, y, 'bleed'))
                        if d >= 2.75:
                            self.assertEqual(a, 0, 'must not cover live content')
                finally:
                    g.DeleteObject(region)
                self.assertGreater(len(set(alpha)), 20)
                self.assertEqual(alpha, alpha[::-1])
                for y in range(side):
                    row = alpha[y*side:(y+1)*side]
                    self.assertEqual(row, row[::-1])
                    left = row[:side//2]
                    self.assertEqual(list(left), sorted(left))

    def test_inset_region_matches_the_tested_gdi_geometry(self):
        with mock.patch.object(webui.gdi32, 'CreateEllipticRgn', return_value=111) as create, \
                mock.patch.object(webui.user32, 'SetWindowRgn', return_value=1), \
                mock.patch.object(webui, '_set_mini_window_shadow'), \
                mock.patch.object(webui, 'dwmapi', None):
            self.assertTrue(webui._window_region(42, (70, 70), inset=True))
            create.assert_called_once_with(1, 1, 70, 70)

    def test_mini_clips_own_hwnd_and_never_attaches_an_overlay_window(self):
        # An overlapping cross-thread MiniEdge popup steals foreground/focus on
        # hardware mouse clicks and breaks both click-to-expand and dragging.
        api = object.__new__(webui.DesktopWebApi)
        api._mini_edge = None
        api.window = SimpleNamespace(native=object())
        with mock.patch.object(mini_edge, 'MiniEdge') as edge, \
                mock.patch.object(webui.host_window, 'bound', return_value=True), \
                mock.patch.object(api, '_layer_host', side_effect=AssertionError('no overlay layer host')) as layers, \
                mock.patch.object(webui, '_window_region', return_value=True) as clip:
            self.assertTrue(api._clip_mini(42, (70, 70)))
            edge.assert_not_called()
            layers.assert_not_called()
            clip.assert_called_once_with(42, (70, 70))
            self.assertIsNone(api._mini_edge)

    def test_clip_mini_releases_stale_edge_and_propagates_region_failure(self):
        api = object.__new__(webui.DesktopWebApi)
        stale = mock.Mock()
        api._mini_edge = stale
        with mock.patch.object(mini_edge, 'MiniEdge') as edge, \
                mock.patch.object(webui, '_window_region', side_effect=[False, True]) as clip:
            self.assertFalse(api._clip_mini(42, (70, 70)))
            self.assertIsNone(api._mini_edge)
            stale.close.assert_called_once()
            self.assertTrue(api._clip_mini(42, (56, 56)))
            edge.assert_not_called()
            self.assertEqual(clip.call_args_list, [mock.call(42, (70, 70)), mock.call(42, (56, 56))])

    def test_failed_upload_frees_both_gdi_objects_and_restores_selected_bitmap(self):
        with mock.patch.multiple(mini_edge, _make_dc=mock.DEFAULT, _make_bmp=mock.DEFAULT,
                                 _delete_dc=mock.DEFAULT, _delete=mock.DEFAULT,
                                 _select=mock.DEFAULT, _update=mock.DEFAULT) as fn, \
                mock.patch.object(C, 'memmove'):
            fn['_make_dc'].return_value = 22
            def dib(*args):
                args[3]._obj.value = 100
                return 33
            fn['_make_bmp'].side_effect = dib
            fn['_select'].return_value = 44
            fn['_update'].return_value = False
            with self.assertRaises(OSError):
                mini_edge._upload(11, 0, 0, 56, mini_edge.edge_bgra(56))
            self.assertEqual(fn['_select'].call_args_list, [mock.call(22, 33), mock.call(22, 44)])
            fn['_delete'].assert_called_once_with(33)
            fn['_delete_dc'].assert_called_once_with(22)


if __name__ == '__main__':
    unittest.main()
