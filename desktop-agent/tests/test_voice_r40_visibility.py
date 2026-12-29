"""Fake Win32 z-order records only: overlay shells never authorize other apps."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import window_pointer as wp
import physical_target
from test_voice_r38_scene import SceneWindows


class OverlayWindows(SceneWindows):
    def GetWindow(self, h, what):
        if what == 0:
            return self.first
        return super().GetWindow(h, what)


class OverlayResolution(unittest.TestCase):
    def setUp(self):
        w = self.w = OverlayWindows()
        self.enterContext(mock.patch.object(wp, "_native", return_value=(w, w, w)))
        w.names[w.root] = "Qt51514QWindowIcon"
        w.styles[w.root] = 0x90000000
        w.extra[w.root] = 0
        w.names[w.shell] = "Progman"
        w.names[w.tray] = "Shell_TrayWnd"
        w.image = "Weixin.exe"
        w.first = w.bar
        w.behind(w.tray, w.root)

    def test_own_bar_skips_only_verified_tray_and_finds_visible_wechat(self):
        w = self.w
        self.assertTrue(wp._assistant_foreground())
        self.assertEqual(wp.wechat_work_hwnd(), w.root)
        self.assertEqual(wp.visible_work_hwnd(), w.root)
        # Unsupported work app is returned for generic binding, not treated as
        # WeChat; its own point-bound scene checks still decide usability.
        w.image = "Notepad.exe"
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), w.root)

    def test_window_above_foreground_bar_is_never_the_target(self):
        w = self.w
        # Even if a topmost window is above our bar in the global z-order,
        # assistant-foreground resolution starts at the window below the bar.
        w.first = w.other
        w.behind(w.bar, w.root)
        self.assertTrue(wp._assistant_foreground())
        self.assertEqual(wp.visible_work_hwnd(), w.root)
        self.assertEqual(wp.wechat_work_hwnd(), w.root)

    def test_unverified_or_non_shell_first_app_is_never_searched_past(self):
        w = self.w
        w.image = "Weixin.exe"
        w.behind(w.bar, w.other, w.root)
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), 0)
        w.behind(w.bar, w.tray, w.root)
        w.pids[w.tray] = w.pid
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), 0)

    def test_shell_xaml_island_between_bar_and_wechat_is_skipped(self):
        w = self.w
        # Real Win11: Shell_TrayWnd then a zero-size XamlExplorerHostIsland
        # owned by explorer.exe sit below the topmost bar before WeChat.
        w.names[w.hint] = 'XamlExplorerHostIslandWindow_WASDK'
        w.pids[w.hint] = w.pids[w.shell]
        w.hidden.discard(w.hint)
        w.behind(w.bar, w.tray, w.hint, w.root)
        self.assertEqual(wp.work_hwnd(), w.root)
        self.assertEqual(wp.wechat_work_hwnd(), w.root)
        self.assertEqual(wp.visible_work_hwnd(), w.root)
        with mock.patch.object(wp, '_ENTRY_BAR', None):
            self.assertTrue(wp.remember_entry_bar(w.bar))
            self.assertEqual(wp.entry_work_hwnd(), w.root)

    def test_verified_shell_desktop_without_keyboard_focus_can_delegate(self):
        w = self.w
        w.behind(w.root)
        w.active, w.focus, w.first = w.shell, 0, w.shell
        w.z = {w.shell: w.root, w.root: None}
        self.assertFalse(wp._assistant_foreground())
        self.assertEqual(wp.wechat_work_hwnd(), w.root)
        self.assertEqual(wp.visible_work_hwnd(), w.root)
        # Unknown desktop overlay (e.g. a start/menu layer) is not skipped.
        w.names[w.shell] = "Windows.UI.Core.CoreWindow"
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), 0)

    def test_regular_foreground_app_is_never_searched_behind(self):
        w = self.w
        w.first = w.root
        w.z = {w.root: None}
        w.active, w.focus = w.root, w.root
        w.image = "Notepad.exe"
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), 0)
        # Foreground being another app's window still cannot use the overlay path.
        self.assertFalse(wp._assistant_foreground())

    def test_owned_popup_or_captured_gui_stops(self):
        w = self.w
        w.owners[w.root] = w.other
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), 0)

    def test_desktop_layer_between_own_bar_and_work_does_not_break_verified_direct_target(self):
        w = self.w
        # Progman is a verified shell layer but not a taskbar; the old work
        # candidate returned it and ordinary vision rejected it as system UI.
        w.first = w.bar
        w.behind(w.shell, w.root)
        self.assertEqual(wp.work_hwnd(), 0)
        self.assertEqual(wp.wechat_work_hwnd(), w.root)
        self.assertEqual(wp.visible_work_hwnd(), w.root)
        self.assertEqual(physical_target.scene()[:5], (w.root, w.pid, w.tid, (17 << 32) | w.birth, "weixin.exe"))
        w.image = "Notepad.exe"
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(physical_target.scene()[0], w.root)
        # If the first app is not an eligible work window, never search below it.
        w.image = "Weixin.exe"
        w.extra[w.root] = 0x08000000
        self.assertIsNone(physical_target.scene())
        w.owners.clear()
        w.capture = w.leaf
        self.assertEqual(wp.wechat_work_hwnd(), 0)
        self.assertEqual(wp.visible_work_hwnd(), 0)


if __name__ == "__main__":
    unittest.main()
