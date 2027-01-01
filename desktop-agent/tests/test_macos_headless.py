# -*- coding: utf-8 -*-
"""Headless tests for the macOS AX / keyboard / clipboard helpers.

Quartz and ApplicationServices are replaced by fakes and every subprocess is
mocked, so nothing here reads the desktop, posts an event or touches the
clipboard. The macos_ax tests also run without PyObjC (including on Windows).
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC_PYTHON = ROOT.parent / "src-python"
for _p in (str(ROOT), str(SRC_PYTHON)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import macos_ax  # noqa: E402

IS_MACOS = sys.platform == "darwin"


class FakeQuartz:
    """Records posted events instead of sending them."""

    kCGHIDEventTap = 0
    kCGEventFlagMaskCommand = 1
    kCGEventFlagMaskControl = 2
    kCGEventFlagMaskAlternate = 4
    kCGEventFlagMaskShift = 8
    kCGEventMouseMoved = kCGEventLeftMouseDown = kCGEventLeftMouseUp = kCGMouseButtonLeft = 0

    def __init__(self):
        self.posted = []

    def CGPointMake(self, x, y):
        return (x, y)

    def CGEventCreateMouseEvent(self, _src, _kind, point, _button):
        return {"point": point}

    def CGEventCreateKeyboardEvent(self, _src, code, down):
        return {"code": code, "down": down}

    def CGEventSetFlags(self, event, flags):
        event["flags"] = flags

    def CGEventKeyboardSetUnicodeString(self, event, length, text):
        event["units"], event["text"] = length, text

    def CGEventPost(self, _tap, event):
        self.posted.append(event)


class FakeAS:
    """AXUIElement API over plain dicts. ``ignore_writes`` mimics apps that drop them."""

    def __init__(self, ignore_writes=False):
        self.ignore_writes = ignore_writes
        self.timeouts = []

    def AXUIElementCreateSystemWide(self):
        return "system-wide"

    def AXUIElementCreateApplication(self, pid):
        return {"pid": pid}

    def AXUIElementSetMessagingTimeout(self, elem, seconds):
        self.timeouts.append((elem, seconds))
        return 0

    def AXUIElementCopyAttributeValue(self, elem, attr, _out):
        return (0, elem[attr]) if attr in elem else (-25212, None)

    def AXUIElementSetAttributeValue(self, elem, attr, value):
        if not (attr == "AXValue" and self.ignore_writes):
            elem[attr] = value
        return 0

    def AXUIElementCopyElementAtPosition(self, target, x, y, _out):
        self.hit_test = (target, x, y)
        return (0, {"AXRole": "AXButton", "AXTitle": "OK"}) if x >= 0 else (-25200, None)


class MacAXCase(unittest.TestCase):
    def setUp(self):
        self.quartz, self.ax = FakeQuartz(), FakeAS()
        for name, value in {
            "Quartz": self.quartz, "AS": self.ax, "_AX_AVAILABLE": True, "_ax_timeout_set": False,
            "is_accessibility_trusted": lambda **_kw: True,
        }.items():
            patcher = patch.object(macos_ax, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)


class KeyboardTests(MacAXCase):
    def test_typing_counts_utf16_units(self):
        macos_ax._cg_type_text("a中😀𠮷")
        downs = [e for e in self.quartz.posted if e["down"]]
        self.assertEqual([(e["text"], e["units"]) for e in downs],
                         [("a", 1), ("中", 1), ("😀", 2), ("𠮷", 2)])

    def test_unknown_modifier_is_refused_not_dropped(self):
        for spec in ("fn+q", "hyper+a", "cmd+nope", "", "+"):
            with self.subTest(spec=spec):
                self.assertFalse(macos_ax._cg_key_combo(spec))
        self.assertEqual(self.quartz.posted, [])

    def test_known_combo_sets_flags(self):
        self.assertTrue(macos_ax._cg_key_combo("windows+Shift+a"))
        self.assertEqual([e["flags"] for e in self.quartz.posted], [1 | 8, 1 | 8])

    def test_invalid_keys_are_rejected_before_any_input(self):
        res = macos_ax.ax_desktop_input(click=[5, 5], text="hi", keys="fn+q")
        self.assertEqual(res["code"], "E_INVALID_KEYS")
        self.assertEqual(self.quartz.posted, [])


class SetTextTests(MacAXCase):
    def _set(self, elem, text, *, frontmost=7, count=1, **kw):
        match = {"name": "Field", "role": "EditControl", "rect": [0, 0, 9, 9], "_ax_elem": elem, "is_password": False}
        with patch.object(macos_ax, "_find_matching_ax", return_value=[match] * count), \
                patch.object(macos_ax, "foreground_window_macos", return_value={"hwnd": frontmost}):
            return macos_ax.ax_set_text(7, text, **kw)

    def test_ignored_write_is_not_reported_as_confirmed(self):
        self.ax.ignore_writes = True
        self.assertFalse(self._set({"AXValue": "10"}, "1")["value_matched"])
        self.assertFalse(self._set({"AXValue": "still here"}, "")["value_matched"])

    def test_successful_writes_are_confirmed(self):
        self.assertTrue(self._set({"AXValue": "old"}, "new")["value_matched"])
        self.assertTrue(self._set({"AXValue": "old"}, "")["value_matched"])
        elem = {"AXValue": "ab"}
        self.assertTrue(self._set(elem, "c", clear_first=False)["value_matched"])
        self.assertEqual(elem["AXValue"], "abc")

    def test_normalised_value_still_counts_as_written(self):
        self.assertTrue(macos_ax._write_confirmed("", "https://a.cn", "a.cn", "a.cn"))

    def test_enter_only_goes_to_the_frontmost_target_after_a_confirmed_write(self):
        self.assertTrue(self._set({"AXValue": ""}, "x", press_enter=True)["enter_sent"])
        self.assertEqual(len(self.quartz.posted), 2)
        self.quartz.posted.clear()
        self.assertFalse(self._set({"AXValue": ""}, "x", press_enter=True, frontmost=8)["enter_sent"])
        self.ax.ignore_writes = True
        self.assertFalse(self._set({"AXValue": ""}, "x", press_enter=True)["enter_sent"])
        self.assertEqual(self.quartz.posted, [])

    def test_out_of_range_index_never_falls_back_to_another_control(self):
        elem = {"AXValue": "keep"}
        self.assertEqual(self._set(elem, "x", count=2, index=5)["status"], "notfound")
        self.assertEqual(elem["AXValue"], "keep")
        self.assertEqual(self._set(elem, "x", count=2, index=2)["status"], "done")
        with patch.object(macos_ax, "_find_matching_ax", return_value=[{"name": "Only"}]):
            self.assertEqual(macos_ax.ax_invoke(7, index=3)["status"], "notfound")


class WindowMatchTests(MacAXCase):
    RECTS = {"A": [0, 0, 500, 400], "B": [600, 0, 900, 400]}

    def _match(self, title, rect, rects=None):
        rects = rects or self.RECTS
        info = {"pid": 42, "proc": "Notes", "title": title, "rect": rect}
        with patch.object(macos_ax, "_ax_windows_for_pid", return_value=[{"AXTitle": t} for t in rects]), \
                patch.object(macos_ax, "_ax_rect", side_effect=lambda w: rects[w["AXTitle"]]):
            found = macos_ax._match_ax_window_by_hwnd(1, info)
        return found and found["AXTitle"]

    def test_owner_name_placeholder_falls_back_to_unique_bounds(self):
        # Without Screen Recording permission CGWindowList has no titles.
        self.assertEqual(self._match("Notes", [600, 0, 900, 400]), "B")

    def test_owner_name_placeholder_never_matches_same_named_window(self):
        # The app has a window literally titled "Notes", but the target hwnd is
        # the title-less window at B. The placeholder "Notes" must not select A.
        rects = {"Notes": [0, 0, 500, 400], "Ideas": [600, 0, 900, 400]}
        self.assertEqual(self._match("Notes", [600, 0, 900, 400], rects), "Ideas")

    def test_placeholder_with_ambiguous_bounds_stays_fail_closed(self):
        self.assertIsNone(self._match("Notes", [0, 0, 500, 400], {"A": [0, 0, 500, 400], "B": [2, 0, 500, 400]}))

    def test_real_title_mismatch_stays_fail_closed(self):
        self.assertIsNone(self._match("Renamed", [600, 0, 900, 400]))


class MessagingTimeoutTests(MacAXCase):
    def test_timeout_is_set_once_for_the_whole_process(self):
        macos_ax._ax_app_element(1)
        macos_ax._ax_app_element(2)
        self.assertEqual(self.ax.timeouts, [("system-wide", macos_ax._AX_MESSAGING_TIMEOUT_S)])

    def test_timeout_failure_does_not_block_ax(self):
        with patch.object(self.ax, "AXUIElementSetMessagingTimeout", side_effect=RuntimeError):
            self.assertEqual(macos_ax._ax_app_element(3), {"pid": 3})


class ElementLookupTests(MacAXCase):
    def test_element_at_position_asks_the_app_or_the_whole_screen(self):
        self.assertEqual(macos_ax.element_at_position(5, 6)["name"], "OK")
        self.assertEqual(self.ax.hit_test, ("system-wide", 5.0, 6.0))
        macos_ax.element_at_position(5, 6, pid=42)
        self.assertEqual(self.ax.hit_test[0], {"pid": 42})
        self.assertIsNone(macos_ax.element_at_position(-1, 6))

    def test_window_text_search_covers_names_and_values_but_never_passwords(self):
        elements = [{"name": "Title", "value": "Milk"}, {"name": "hunter2", "value": "hunter2", "is_password": True}]
        with patch.object(macos_ax, "snapshot_ax_elements", return_value=elements):
            found = {text: macos_ax.ax_window_has_text(7, text) for text in ("Title", "Milk", "hunter2", "Eggs", "")}
        self.assertEqual(found, {"Title": True, "Milk": True, "hunter2": False, "Eggs": False, "": False})


@unittest.skipUnless(IS_MACOS, "macos_platform needs fcntl")
class MultiDisplayTests(unittest.TestCase):
    """Cocoa measures up from the bottom of the main display; CGEvent and CGWindow measure down from its top."""

    # name: (frame, visible frame) as Cocoa reports them, each (x, y, width, height)
    COCOA = {
        "main": ((0, 0, 1440, 900), (0, 60, 1440, 815)),  # 60pt Dock, 25pt menu bar
        "left": ((-1920, -180, 1920, 1080), (-1920, -180, 1920, 1055)),  # taller, tops aligned
        "above": ((200, 900, 1000, 500), (200, 900, 1000, 475)),
    }
    TOP_LEFT = {  # the same, each (left, top, right, bottom)
        "main": ((0, 0, 1440, 900), (0, 25, 1440, 840)),
        "left": ((-1920, 0, 0, 1080), (-1920, 25, 0, 1080)),
        "above": ((200, -500, 1200, 0), (200, -475, 1200, 0)),
    }

    def setUp(self):
        import macos_platform
        self.mac = macos_platform

    @staticmethod
    def _rect(x, y, w, h):
        return NS(origin=NS(x=x, y=y), size=NS(width=w, height=h))

    def _use(self, names, *, appkit=True):
        """Attach ``names``. Without ``appkit`` only CoreGraphics (top-left) answers."""
        rect = self._rect
        bounds = {}
        for i, name in enumerate(names, start=1):
            l, t, r, b = self.TOP_LEFT[name][0]
            bounds[i] = rect(l, t, r - l, b - t)
        screens = [NS(frame=lambda f=f: rect(*f), visibleFrame=lambda v=v: rect(*v))
                   for f, v in (self.COCOA[n] for n in names)]
        modules = {
            "Quartz": NS(CGMainDisplayID=lambda: 1, CGDisplayBounds=bounds.__getitem__,
                         CGGetActiveDisplayList=lambda _max, _ids, _n: (0, tuple(bounds), len(bounds))),
            "AppKit": NS(NSScreen=NS(screens=lambda: screens)) if appkit else None,  # None: import fails
        }
        self.enterContext(patch.dict(sys.modules, modules))

    def test_cocoa_frames_become_top_left_rects(self):
        self._use(["main", "left", "above"])
        self.assertEqual([(s["frame"], s["visible"]) for s in self.mac.screens_macos()], list(self.TOP_LEFT.values()))
        self.assertEqual(self.mac.virtual_screen_rect(), (-1920, -500, 3360, 1580))

    def test_core_graphics_fallback_is_not_flipped_again(self):
        self._use(["main", "left", "above"], appkit=False)
        frames = [frame for frame, _visible in self.TOP_LEFT.values()]
        self.assertEqual([s["frame"] for s in self.mac.screens_macos()], frames)
        self.assertEqual([s["visible"] for s in self.mac.screens_macos()], frames)

    def test_work_area_follows_the_display_holding_most_of_the_window(self):
        self._use(["main", "left", "above"])
        for rect, name in {
            None: "main",
            (100, 100, 400, 300): "main",
            (-900, 100, 1000, 300): "left",  # 900pt on the left display, 100pt on main
            (300, -400, 400, 300): "above",
            (5000, 400, 50, 50): "main",  # off every display: the nearest one
            (-5000, 400, 50, 50): "left",
            (700, -9000, 50, 50): "above",
        }.items():
            with self.subTest(rect=rect):
                self.assertEqual(self.mac.work_area_for_rect(rect), self.TOP_LEFT[name][1])

    def test_no_display_information_falls_back_to_a_default_size(self):
        with patch.dict(sys.modules, {"Quartz": None, "AppKit": None}):
            self.assertEqual(self.mac.screens_macos(), [])
            self.assertEqual(self.mac.virtual_screen_rect(), (0, 0, 1440, 900))
            self.assertEqual(self.mac.work_area_for_rect((1, 2, 3, 4)), (0, 0, 1440, 900))


@unittest.skipUnless(IS_MACOS, "macos_platform needs fcntl")
class ExistingInstanceTests(unittest.TestCase):
    def setUp(self):
        import macos_platform
        import single_instance
        self.mac, self.single = macos_platform, single_instance
        runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(macos_platform, "get_runtime_dir", lambda: runtime))
        self.scripts = []
        self.enterContext(patch.object(macos_platform.subprocess, "run", self._osascript))

    def _osascript(self, cmd, **_kw):
        self.scripts.append(cmd[-1])
        return NS(returncode=0)

    def test_the_lock_holder_is_raised_by_pid_not_by_name(self):
        first, detail = self.single.acquire_gui_instance()
        self.assertTrue(first, detail)
        self.addCleanup(self.mac.release_gui_lock, self.single.MUTEX_NAME)
        self.assertTrue(self.single.notify_existing_instance("DictaScript"))
        self.assertEqual(len(self.scripts), 1)
        self.assertIn(f"whose unix id is {os.getpid()})", self.scripts[0])
        # The main DictaScript app has the same name.
        self.assertNotIn("DictaScript", self.scripts[0])

    def test_without_a_usable_pid_no_process_is_touched(self):
        lock = self.mac._lock_path_for(self.single.MUTEX_NAME)
        self.assertFalse(self.single.notify_existing_instance())
        for content in (b"", b"abc", b"0", b"-1", b"\xff"):
            lock.write_bytes(content)
            with self.subTest(content=content):
                self.assertFalse(self.single.notify_existing_instance())
        self.assertEqual(self.scripts, [])

    def test_activate_pid_reports_a_missing_process(self):
        apps = {42: NS(activateWithOptions_=lambda _options: True)}
        appkit = NS(NSRunningApplication=NS(runningApplicationWithProcessIdentifier_=apps.get),
                    NSApplicationActivateIgnoringOtherApps=2)
        with patch.dict(sys.modules, {"AppKit": appkit}):
            self.assertTrue(self.mac.activate_pid(42))
            self.assertFalse(self.mac.activate_pid(43))


@unittest.skipUnless(IS_MACOS, "macos_platform needs fcntl")
class ClipboardTests(unittest.TestCase):
    TEXT = "中文 😀\r\n第二行"

    def _run(self, calls, returncode=0):
        def fake(cmd, **kw):
            calls.append((cmd, kw))
            return type("R", (), {"returncode": returncode, "stdout": self.TEXT.encode("utf-8")})()
        return fake

    def _assert_utf8(self, calls):
        for _cmd, kw in calls:
            self.assertEqual(kw["env"]["LC_ALL"], "en_US.UTF-8")
            self.assertEqual(kw["env"]["KEEP"], "1")
            self.assertNotIn("text", kw)

    def test_utf8_is_forced_when_launched_without_locale(self):
        import macos_platform
        from rpa_backend import common
        calls = []
        with patch.dict(os.environ, {"KEEP": "1"}, clear=True), \
                patch("subprocess.run", self._run(calls)):
            self.assertTrue(macos_platform.clipboard_set(self.TEXT))
            self.assertEqual(macos_platform.clipboard_get(), self.TEXT)
            self.assertTrue(common.set_clipboard_text(self.TEXT))
            self.assertEqual(common.get_clipboard_text(), self.TEXT)
        self.assertEqual(len(calls), 4)
        self._assert_utf8(calls)
        self.assertEqual(calls[0][1]["input"], self.TEXT.encode("utf-8"))

    def test_read_failure_is_an_error_not_an_empty_clipboard(self):
        import macos_platform
        with patch("subprocess.run", self._run([], returncode=1)):
            with self.assertRaises(OSError):
                macos_platform.clipboard_get()
            self.assertFalse(macos_platform.clipboard_set("x"))


@unittest.skipUnless(IS_MACOS, "needs PyObjC constants")
class SharedBackendTypingTests(unittest.TestCase):
    def test_rpa_backend_typing_counts_utf16_units(self):
        from rpa_backend import macos_ax as shared
        quartz = FakeQuartz()
        with patch.object(shared, "_Quartz", quartz), \
                patch.object(shared, "require_accessibility_trusted", lambda *_a: None):
            shared.cg_type_text("中😀")
        self.assertEqual([e["units"] for e in quartz.posted], [1, 1, 2, 2])


if __name__ == "__main__":
    unittest.main()
