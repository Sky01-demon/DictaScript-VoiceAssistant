# -*- coding: utf-8 -*-
"""Headless tests for the macOS AX / keyboard / clipboard helpers.

Quartz and ApplicationServices are replaced by fakes and every subprocess is
mocked, so nothing here reads the desktop, posts an event or touches the
clipboard. The macos_ax tests also run without PyObjC (including on Windows).
"""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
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
