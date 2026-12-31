"""Offline regressions for basic window/app/voice fixes (Phase 11)."""
from __future__ import annotations

import ctypes
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

# 这些用例用 _FakeUser32 模拟 Windows user32 的 SetWindowPos/ShowWindow 语义；
# 在 macOS 上 windows 模块走 AX 分支，Win32 断言不适用。
_win_only = unittest.skipUnless(sys.platform == "win32", "Windows-only Win32 window semantics")
REPO = ROOT.parent
for path in (ROOT, REPO / "src-python"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import actions
import voice_caption
import voice_guard
import wechat_entry
import wechat_probe
import wechat_session as wx
import wechat_uia
from rpa_backend import desktop_ops, windows


class _FakeUser32:
    def __init__(self, rects, work=(0, 0, 1920, 1020), foreground=0):
        self.rects = {int(k): tuple(v) for k, v in rects.items()}
        self.work = work
        self.foreground = foreground
        self.zoomed = set()
        self.iconic = set()
        self.restore_calls = []
        self.pos_calls = []
        self.show_calls = []

    def GetForegroundWindow(self):
        return self.foreground

    def GetWindowLongW(self, hwnd, index):
        return 0

    def IsZoomed(self, hwnd):
        return int(hwnd) in self.zoomed

    def IsIconic(self, hwnd):
        return int(hwnd) in self.iconic

    def ShowWindow(self, hwnd, cmd):
        self.show_calls.append((int(hwnd), int(cmd)))
        return True

    def SendMessageTimeoutW(self, hwnd, msg, wparam, lparam, flags, ms, result):
        self.restore_calls.append((int(hwnd), int(msg), int(wparam)))
        return 1

    def MonitorFromWindow(self, hwnd, flags):
        return 900 if int(hwnd) in self.rects else 0

    def GetMonitorInfoW(self, hmon, ptr):
        info = ctypes.cast(ptr, ctypes.POINTER(desktop_ops._MonitorInfo)).contents
        left, top, right, bottom = self.work
        info.rcWork.left, info.rcWork.top, info.rcWork.right, info.rcWork.bottom = left, top, right, bottom
        return True

    def GetWindowRect(self, hwnd, ptr):
        x, y, w, h = self.rects[int(hwnd)]
        ptr._obj.left, ptr._obj.top = x, y
        ptr._obj.right, ptr._obj.bottom = x + w, y + h
        return True

    def SetWindowPos(self, hwnd, insert_after, x, y, w, h, flags):
        hwnd = int(hwnd)
        self.pos_calls.append((hwnd, int(x), int(y), int(w), int(h), int(flags)))
        self.rects[hwnd] = (int(x), int(y), int(w), int(h))
        return True


@_win_only
class WindowTransformSelectionTests(unittest.TestCase):
    def rows(self):
        return [
            dict(hwnd=101, pid=4242, title="设置", className="Windows.UI.Core.CoreWindow",
                 processName="SystemSettings.exe"),
            dict(hwnd=102, pid=4242, title="设置", className="ApplicationFrameWindow",
                 processName="ApplicationFrameHost.exe"),
            dict(hwnd=103, pid=4242, title="Windows 输入体验", className="Windows.UI.Core.CoreWindow",
                 processName="TextInputHost.exe"),
            dict(hwnd=201, pid=4242, title="微信", className="Qt51514QWindowIcon",
                 processName="Weixin.exe"),
        ]

    def call(self, rects, *, title="", **kwargs):
        u = _FakeUser32(rects)
        with mock.patch.object(windows, "list_windows", return_value=self.rows()), \
                mock.patch.object(windows, "user32", u), \
                mock.patch.object(windows, "_window_pid", return_value=4242), \
                mock.patch.object(desktop_ops, "time", types.SimpleNamespace(
                    sleep=lambda _: None, monotonic=lambda: 0.0)):
            result = desktop_ops.window_transform(title=title, **kwargs)
        return result, u

    def test_prefers_uwp_frame_over_corewindow_and_skips_input_helper(self):
        rects = {101: (0, 0, 1920, 1020), 102: (100, 100, 800, 600), 103: (0, 0, 1920, 1080)}
        result, u = self.call(rects, title="设置", dw=120, dh=80)
        self.assertTrue(result["success"], result)
        self.assertEqual(result["hwnd"], 102)
        self.assertEqual(u.pos_calls, [(102, 100, 100, 920, 680, 0x14)])
        missing, u2 = self.call(rects, title="Windows 输入体验", dw=120)
        self.assertFalse(missing["success"])
        self.assertEqual(u2.pos_calls, [])

    def test_custom_full_work_area_window_is_restored_then_resized(self):
        rects = {201: (0, 0, 1920, 1020)}
        u = _FakeUser32(rects)

        def restore_custom(hwnd, msg, wparam, lparam, flags, ms, result):
            u.restore_calls.append((int(hwnd), int(msg), int(wparam)))
            u.rects[int(hwnd)] = (120, 90, 1000, 700)
            return 1

        u.SendMessageTimeoutW = restore_custom
        with mock.patch.object(windows, "list_windows", return_value=self.rows()), \
                mock.patch.object(windows, "user32", u), \
                mock.patch.object(windows, "_window_pid", return_value=4242), \
                mock.patch.object(desktop_ops, "time", types.SimpleNamespace(
                    sleep=lambda _: None, monotonic=lambda: 0.0)):
            result = desktop_ops.window_transform(title="微信", dw=120, dh=80)
        self.assertTrue(result["success"], result)
        self.assertEqual(u.restore_calls, [(201, 0x0112, 0xF120)])
        self.assertEqual(u.pos_calls, [(201, 120, 90, 1120, 780, 0x14)])
        self.assertEqual((result["before"]["width"], result["before"]["height"]), (1000, 700))

    def test_full_area_enlarge_is_verified_noop_but_shrink_still_works(self):
        class Clock:
            def __init__(self):
                self.now = 0.0
            def monotonic(self):
                self.now += 0.2
                return self.now
            def sleep(self, seconds):
                self.now += seconds
        rects = {201: (0, 0, 1920, 1020)}
        u = _FakeUser32(rects)
        with mock.patch.object(windows, "list_windows", return_value=self.rows()), \
                mock.patch.object(windows, "user32", u), \
                mock.patch.object(windows, "_window_pid", return_value=4242), \
                mock.patch.object(desktop_ops, "time", Clock()):
            grow = desktop_ops.window_transform(title="微信", dw=120, dh=80)
            shrink = desktop_ops.window_transform(title="微信", dw=-120, dh=-80)
        self.assertTrue(grow["success"], grow)
        self.assertTrue(grow.get("already_full"))
        self.assertEqual(grow["before"], grow["after"])
        self.assertEqual(len(u.pos_calls), 1)
        self.assertTrue(shrink["success"], shrink)
        self.assertEqual(u.pos_calls[0][3:5], (1800, 940))

    def test_standard_maximized_window_uses_show_restore(self):
        rects = {201: (0, 0, 1000, 700)}
        u = _FakeUser32(rects)
        u.zoomed.add(201)
        def restore_zoom(hwnd, cmd):
            u.show_calls.append((int(hwnd), int(cmd)))
            u.zoomed.discard(int(hwnd))
            return True
        u.ShowWindow = restore_zoom
        with mock.patch.object(windows, "list_windows", return_value=self.rows()), \
                mock.patch.object(windows, "user32", u), \
                mock.patch.object(windows, "_window_pid", return_value=4242), \
                mock.patch.object(desktop_ops, "time", types.SimpleNamespace(
                    sleep=lambda _: None, monotonic=lambda: 0.0)):
            result = desktop_ops.window_transform(title="微信", dw=120, dh=80)
        self.assertTrue(result["success"], result)
        self.assertEqual(u.show_calls, [(201, windows.SW_RESTORE)])
        self.assertEqual(u.pos_calls, [(201, 0, 0, 1120, 780, 0x14)])


class OpenUrlVerificationTests(unittest.TestCase):
    def test_new_browser_window_marks_open_url_verified(self):
        class FakeWindows:
            def __init__(self):
                self.calls = 0
            def list_windows(self, **kwargs):
                self.calls += 1
                return [dict(hwnd=10, processName="DictaScript.exe", title="DictaScript")] if self.calls == 1 else [
                    dict(hwnd=10, processName="DictaScript.exe", title="DictaScript"),
                    dict(hwnd=20, processName="msedge.exe", title="Example")]
            def active_window(self):
                return dict(hwnd=10, processName="DictaScript.exe", title="DictaScript")
        fw = FakeWindows()
        backend = (types.SimpleNamespace(), types.SimpleNamespace(), fw)
        with mock.patch.object(actions, "_backend", return_value=backend), \
                mock.patch("webbrowser.open", return_value=True):
            res = actions.execute_actions([{"action": "open_url", "url": "https://example.com/"}])
        self.assertEqual(res["executed"], 1)
        self.assertTrue(res["results"][0]["ok"])
        self.assertIs(res["results"][0]["verified"], True)
        self.assertFalse(res["unverified"])

    def test_foreground_handoff_also_verifies_without_new_hwnd(self):
        rows = [dict(hwnd=10, processName="msedge.exe", title="Example")]
        # Browser window already existed, but the assistant was foreground before dispatch.
        class FakeWindows:
            def list_windows(self, **kwargs):
                return rows
            def active_window(self):
                return rows[0]
        ok, proc = actions._verify_browser_open(FakeWindows(), ({10, 99}, 99), timeout=0)
        self.assertTrue(ok)
        self.assertEqual(proc, "msedge.exe")

    def test_no_browser_evidence_stays_unverified(self):
        class FakeWindows:
            def list_windows(self, **kwargs):
                return [dict(hwnd=10, processName="DictaScript.exe", title="DictaScript")]
            def active_window(self):
                return dict(hwnd=10, processName="DictaScript.exe", title="DictaScript")
        ok, proc = actions._verify_browser_open(FakeWindows(), ({10}, 10), timeout=0)
        self.assertFalse(ok)
        self.assertEqual(proc, "")


class VoiceHotwordTests(unittest.TestCase):
    def test_chinese_hotword_tolerates_dash_and_space_variants(self):
        for raw in ("打开示例工作群", "打开示例 工作群", "打开示例—工作群", "打开示例-工作群"):
            with self.subTest(raw=raw):
                info = voice_guard.apply_asr_postprocess(raw, {"hotwords": ["示例-工作群"]})
                self.assertEqual(info["text"], "打开示例-工作群")
                self.assertEqual(info["hotword_hits"], 1)
        unchanged = voice_guard.apply_asr_postprocess("打开别的群", {"hotwords": ["示例-工作群"]})
        self.assertEqual(unchanged["text"], "打开别的群")
        self.assertEqual(unchanged["hotword_hits"], 0)


class CaptionShutdownTests(unittest.TestCase):
    def test_dispatch_failure_during_close_is_ignored_but_normal_failure_logs(self):
        log = mock.Mock()
        form = types.SimpleNamespace()
        with mock.patch.object(voice_caption._edge, "_on_ui", side_effect=RuntimeError("Voice window changed")):
            caption = voice_caption.VoiceCaption(form, log)
            caption.close()
            self.assertEqual(log.call_count, 0)
            caption2 = voice_caption.VoiceCaption(form, log)
            caption2.show("user", "打开微信")
            log.assert_called_once()
            self.assertIn("Voice caption dispatch failed", log.call_args.args[0])
            caption2.close()


@_win_only
class WeChatScrollFallbackTests(unittest.TestCase):
    def test_scroll_fallback_only_clicks_after_a_new_row_snapshot(self):
        target = wx.Target(7, 8, 9, 10, "x", "qt51514qwindowicon", (100, 100, 1000, 700), 96)
        observed = {"old": b"old"}
        with mock.patch.object(wx, "_check"), \
                mock.patch.object(wx, "_scroll_session_list") as scroll, \
                mock.patch.object(wx, "_find", side_effect=[
                    wx._Fail("NOT_FOUND", "none"), ("p", "b", b"raw")]), \
                mock.patch.object(wx, "time", types.SimpleNamespace(monotonic=lambda: 0.0)):
            got = wx._find_after_scroll(target, 314, "X", lambda: False, observed, 100.0)
        self.assertEqual(got, ("p", "b", b"raw"))
        self.assertEqual(scroll.call_count, 2)
        self.assertEqual(observed, {})

    def test_scroll_restores_cursor_and_sends_one_wheel_without_typing(self):
        pos = {"value": (123, 456)}
        set_calls, wheels = [], []
        def get_pos(ptr):
            ptr._obj.x, ptr._obj.y = pos["value"]
            return True
        def set_pos(x, y):
            set_calls.append((x, y))
            return True
        def mouse_event(flags, dx, dy, data, extra):
            wheels.append((flags, dx, dy, data))
        u = types.SimpleNamespace(
            GetCursorPos=mock.Mock(side_effect=get_pos),
            SetCursorPos=mock.Mock(side_effect=set_pos),
            mouse_event=mock.Mock(side_effect=mouse_event))
        target = wx.Target(7, 8, 9, 10, "x", "qt51514qwindowicon", (100, 100, 1000, 700), 96)
        with mock.patch.object(wx.C, "WinDLL", return_value=u), \
                mock.patch.object(wx, "_check"), \
                mock.patch.object(wx, "_hit") as hit, \
                mock.patch.object(wx, "time", types.SimpleNamespace(sleep=lambda _: None)):
            wx._scroll_session_list(target, 314, lambda: False)
        self.assertEqual(set_calls, [(257, 450), (123, 456)])
        self.assertEqual(wheels, [(0x0800, 0, 0, (-360) & 0xFFFFFFFF)])
        hit.assert_called_once_with(target, (157, 350))


class WeChatListReorderTests(unittest.TestCase):
    def _run(self, same_results):
        target = wx.Target(7, 8, 9, 10, "C:/fake/Weixin.exe", "qt51514qwindowicon",
                           (100, 100, 1000, 700), 96)
        state = {"down": [], "finds": 0, "callbacks": 0}
        points = [(200, 140), (200, 176), (200, 212), (200, 248)]

        def fake_find(t, divider, name, stop, *, observed=None):
            i = min(state["finds"], len(points) - 1)
            state["finds"] += 1
            point = points[i]
            box = (point[0] - 30, point[1] - 10, point[0] + 30, point[1] + 10)
            raw = bytes([65 + i]) * 8
            if observed is not None:
                observed[box] = raw
            return point, box, raw

        def fake_crop(t, box):
            return types.SimpleNamespace(tobytes=lambda: b"row")

        def factory():
            used = False

            def send(x, y, ready):
                nonlocal used
                if used:
                    return False
                used = True
                state["callbacks"] += 1
                if not ready():
                    return False
                state["down"].append((x, y))
                return True
            return send

        tests = self
        tests.assertEqual(len(same_results) >= 2, True)
        with mock.patch.object(wx, "_handoff_from_assistant", return_value=False), \
                mock.patch.object(wx, "_valid", return_value=True), \
                mock.patch.object(wx, "_layout", return_value=314), \
                mock.patch.object(wx, "_find", side_effect=fake_find), \
                mock.patch.object(wx, "_crop", side_effect=fake_crop), \
                mock.patch.object(wx, "_same_strip", side_effect=list(same_results)), \
                mock.patch.object(wx, "_physical_hit", return_value=("bind", ("focus",))), \
                mock.patch.object(wx, "_title", side_effect=lambda *a: bool(state["down"])), \
                mock.patch.object(wechat_uia, "select_session", return_value={
                    "ok": False, "attempted": False, "fallback_safe": True,
                    "error_code": "E_WECHAT_UIA_EMPTY"}), \
                mock.patch.object(wx, "time", types.SimpleNamespace(
                    monotonic=lambda: 100.0, sleep=lambda _s: None)):
            result = wx.run("合成目标组", target, lambda: False,
                            physical_click=factory(), physical_click_factory=factory,
                            scroll_list=True)
        return result, state

    def test_list_reorder_before_press_relocates_and_clicks_only_fresh_row(self):
        result, state = self._run([True, False, True, True, True, True])
        self.assertTrue(result["ok"] and result["verified"], result)
        self.assertTrue(result["attempted"])
        self.assertEqual(result["method"], "wechat_local_ocr_physical")
        self.assertEqual(state["finds"], 2)
        self.assertEqual(state["callbacks"], 2)
        self.assertEqual(state["down"], [(300, 276)])

    def test_exhausted_reorder_never_presses_stale_point(self):
        result, state = self._run([True, False] * 4)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "E_WECHAT_UNVERIFIED")
        self.assertFalse(result["attempted"])
        self.assertEqual(state["finds"], 4)
        self.assertEqual(state["callbacks"], 4)
        self.assertEqual(state["down"], [])


class WeChatEntryReadyTests(unittest.TestCase):
    def test_incomplete_probe_keeps_polling_until_main_layout_ready(self):
        clock = {"t": 0.0}

        class FakeTime:
            @staticmethod
            def monotonic():
                return clock["t"]

            @staticmethod
            def sleep(seconds):
                clock["t"] += seconds

        original = types.SimpleNamespace(pid=7, created=8, path="C:/fake/Weixin.exe")
        main = types.SimpleNamespace(pid=7, created=8, path="C:/fake/Weixin.exe", hwnd=99)
        with mock.patch.object(wechat_entry, "time", FakeTime), \
                mock.patch.object(wechat_entry.app_launch, "_Windows", return_value=object()), \
                mock.patch.object(wechat_entry.app_launch, "_installations",
                                  return_value=["C:/fake/Weixin.exe"]), \
                mock.patch.object(wx, "bind_target", return_value=(main, "")), \
                mock.patch.object(wechat_probe, "probe", side_effect=[
                    {"ok": False, "code": "WX_ROWS"},
                    {"ok": True, "code": "WX_LAYOUT"}]) as probe:
            ready = wechat_entry._main_ready(original, lambda: False)
        self.assertTrue(ready)
        self.assertEqual(probe.call_count, 2)
        self.assertGreaterEqual(clock["t"], 0.15)
        self.assertLess(clock["t"], 1.0)

    def test_mismatched_main_identity_still_rejected(self):
        original = types.SimpleNamespace(pid=7, created=8, path="C:/fake/Weixin.exe")
        main = types.SimpleNamespace(pid=7, created=999, path="C:/fake/Weixin.exe", hwnd=99)
        with mock.patch.object(wechat_entry, "time", types.SimpleNamespace(monotonic=lambda: 0.0, sleep=lambda _: None)), \
                mock.patch.object(wechat_entry.app_launch, "_Windows", return_value=object()), \
                mock.patch.object(wechat_entry.app_launch, "_installations",
                                  return_value=["C:/fake/Weixin.exe"]), \
                mock.patch.object(wx, "bind_target", return_value=(main, "")):
            self.assertFalse(wechat_entry._main_ready(original, lambda: False))


if __name__ == "__main__":
    unittest.main()
