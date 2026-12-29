"""r27: removing the rectangular OS projection must not alter the circle."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import webui


class MiniShadowTests(unittest.TestCase):
    def setUp(self):
        webui._MINI_CLASS_STYLE.clear()

    def tearDown(self):
        webui._MINI_CLASS_STYLE.clear()

    def test_mini_disables_class_and_dwm_shadow_then_restores_exactly(self):
        style = 0x00000008 | webui.CS_DROPSHADOW
        def get_style(hwnd, index):
            self.assertEqual((hwnd, index), (42, webui.GCL_STYLE))
            return style
        def set_style(hwnd, index, value):
            nonlocal style
            self.assertEqual((hwnd, index), (42, webui.GCL_STYLE))
            old, style = style, value
            return old
        with mock.patch.object(webui.user32, 'GetClassLongPtrW', side_effect=get_style) as get, \
                mock.patch.object(webui.user32, 'SetClassLongPtrW', side_effect=set_style) as put, \
                mock.patch.object(webui, '_dwm_extend_frame') as extend, \
                mock.patch.object(webui, '_dwm_set_int') as set_int:
            webui._set_mini_window_shadow(42, True)
            self.assertFalse(style & webui.CS_DROPSHADOW)
            extend.assert_called_with(42, (0, 0, 0, 0))
            set_int.assert_called_with(42, webui.DWMWA_NCRENDERING_POLICY, webui.DWMNCRP_DISABLED)
            # Repeated region assertions while dragging must not overwrite the
            # remembered original class style with the already-cleared one.
            webui._set_mini_window_shadow(42, True)
            self.assertEqual(put.call_count, 1)
            webui._set_mini_window_shadow(42, False)
            self.assertEqual(style, 0x00000008 | webui.CS_DROPSHADOW)
            self.assertEqual(get.call_count, 2)  # remember, then read current before restoring the bit
            self.assertEqual(put.call_count, 2)
            extend.assert_called_with(42, (1, 1, 1, 1))
            set_int.assert_called_with(42, webui.DWMWA_NCRENDERING_POLICY, webui.DWMNCRP_ENABLED)
            self.assertEqual(webui._MINI_CLASS_STYLE, {})

    def test_mini_without_cs_dropshadow_only_disables_dwm_and_does_not_touch_class(self):
        with mock.patch.object(webui.user32, 'GetClassLongPtrW', return_value=0x00000008) as get, \
                mock.patch.object(webui.user32, 'SetClassLongPtrW') as put, \
                mock.patch.object(webui, '_dwm_extend_frame') as extend, \
                mock.patch.object(webui, '_dwm_set_int') as set_int:
            webui._set_mini_window_shadow(43, True)
            webui._set_mini_window_shadow(43, False)
        self.assertEqual(get.call_count, 1)
        put.assert_not_called()
        self.assertEqual([c.args for c in set_int.call_args_list],
                         [(43, 2, 1), (43, 2, 2)])
        self.assertEqual([c.args for c in extend.call_args_list],
                         [(43, (0, 0, 0, 0)), (43, (1, 1, 1, 1))])

    def test_region_owns_shadow_lifecycle_for_mini_and_restore(self):
        with mock.patch.object(webui.gdi32, 'CreateEllipticRgn', return_value=777), \
                mock.patch.object(webui.user32, 'SetWindowRgn', return_value=1), \
                mock.patch.object(webui, 'dwmapi', None), \
                mock.patch.object(webui, '_apply_window_frame') as frame, \
                mock.patch.object(webui, '_set_mini_window_shadow') as shadow:
            self.assertTrue(webui._window_region(42, (70, 70)))
            shadow.assert_called_once_with(42, True)
            shadow.reset_mock()
            self.assertTrue(webui._window_region(42, None))
            shadow.assert_called_once_with(42, False)
            frame.assert_called_once_with(42)

    @unittest.skipIf(webui.dwmapi is None, 'DWM unavailable')
    def test_dwm_extend_prototype_does_not_break_pywebviews_own_struct(self):
        # pywebview defines a different private _MARGINS class and calls this
        # untyped ctypes function during create_window. Pinning argtypes to our
        # class here would abort real GUI creation before the first frame.
        self.assertIsNone(webui.dwmapi.DwmExtendFrameIntoClientArea.argtypes)


if __name__ == '__main__':
    unittest.main()
