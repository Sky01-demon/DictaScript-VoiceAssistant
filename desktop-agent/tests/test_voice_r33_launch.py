"""Offline only: no real Windows, processes, installation paths, or user data."""
from __future__ import annotations

import ctypes
import ntpath
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = str(Path(__file__).resolve().parents[1])
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app_launch as launch  # noqa: E402


PF = r"C:\Program Files"
X86 = r"C:\Program Files (x86)"
SYSTEM = r"C:\Windows\System32"
WEIXIN = PF + r"\Tencent\Weixin\Weixin.exe"
WECHAT = X86 + r"\Tencent\WeChat\WeChat.exe"
EDGE = X86 + r"\Microsoft\Edge\Application\msedge.exe"
CHROME = PF + r"\Google\Chrome\Application\chrome.exe"
PAINT = SYSTEM + r"\mspaint.exe"
PACKAGE = "Microsoft.Paint_11.2406.28.0_x64__8wekyb3d8bbwe"
STORE_PAINT = PF + "\\WindowsApps\\" + PACKAGE + r"\PaintApp\mspaint.exe"
FAKE = r"C:\TestData\Downloads\Weixin.exe"


def action(app, activate=False):
    return {"action": "app_launch", "app": app, "activate_only": activate}


class CommandTests(unittest.TestCase):
    def test_reported_utterances(self):
        for command, expected in (
            ("我现在的需求是你帮我激活微信窗口", action("wechat", True)),
            ("帮我运行微信", action("wechat")),
            ("那你现在给我打开画布", action("mspaint")),
            ("你现在点开我任务栏下方的浏览器窗口", action("browser", True)),
        ):
            with self.subTest(command=command):
                self.assertEqual(launch.parse_command(command), expected)

    def test_natural_speech_punctuation_aliases_and_word_order(self):
        for app, activate, commands in (
            ("wechat", True, ("请把微信窗口切到前台。", "嗯，那请你帮我切回到电脑版微信吧！",
                              "帮我唤醒微信客户端", "把我的微信给调出来", "请恢复最小化的微信窗口",
                              "我现在的需求是：你帮我激活一下微信的主窗口，谢谢！")),
            ("wechat", False, ("打开微信", "帮我把微信打开一下", "启动电脑上的微信电脑版", "open WeChat",
                               "请你运行一下 Weixin 吧", "麻烦你打开我的微信客户端")),
            ("edge", False, ("打开 Microsoft Edge 浏览器", "给我开一下微软浏览器", "启动 msedge")),
            ("edge", True, ("把任务栏上的 Edge 浏览器窗口点开", "切换到微软 Edge")),
            ("chrome", False, ("麻烦帮忙启动谷歌浏览器", "请打开 Google Chrome", "运行CHROME浏览器")),
            ("chrome", True, ("点击屏幕下方任务栏里的谷歌浏览器图标", "切换至Chrome窗口")),
            ("browser", True, ("切回浏览器", "帮我打开已经打开的浏览器窗口", "点击任务栏中的浏览器",
                               "请你把浏览器给我切到最前面", "点一下任务栏上那个浏览器图标")),
            ("browser", False, ("请你打开浏览器窗口。", "open browser", "那现在帮我打开一个浏览器")),
            ("mspaint", False, ("帮我打开画板！", "打开系统自带的画图工具", "把画图软件打开", "launch MS Paint",
                               "运行 Windows 画图", "我想让你打开画布")),
        ):
            for command in commands:
                with self.subTest(command=command):
                    self.assertEqual(launch.parse_command(command), action(app, activate))

    def test_never_truncate_to_an_app_verb(self):
        for command in (
            "", None, 42, "微信", "浏览器窗口", "点微信", "你知道微信吗", "你能打开微信吗？",
            "请问怎么激活微信窗口", "可以打开画布", "能不能帮我打开微信", "打开微信？", "打开浏览器?",
            "微信怎么打不开", "我让你打开微信你没做到", "你刚刚打开微信了", "帮我运行微信失败",
            "请不要打开微信", "我不想打开微信", "先别打开微信", "不要激活微信窗口", "我想让你别打开浏览器",
            "请把微信消息发给小李", "打开微信给小明发消息", "给小明打开微信", "帮我打开微信消息",
            "打开微信支付", "打开微信联系人", "打开微信小程序", "打开微信聊天窗口", "打开企业微信",
            "打开微信然后点一下", "打开微信、打开浏览器", "请帮我把微信打开再给张三发你好",
            "打开浏览器并搜索天气", "帮我打开浏览器窗口，复制新闻", "打开浏览器 https://example.org",
            "打开画布画一个圆", "请打开画图并保存", "在画布上画图", "清除画布", "把画布放大一点",
            "运行微信.exe", "启动微信 --flag", "open chrome.exe", "打开 C:\\app\\Weixin.exe", "运行cmd",
            "打开微信\n打开Chrome", "请打开微信&calc", "打开微信；", "点击微信", "那" * 200 + "打开微信",
        ):
            with self.subTest(command=command):
                self.assertIsNone(launch.parse_command(command))


def window(path, hwnd=17, pid=23, minimized=False):
    return launch._Window(hwnd, pid, ntpath.normcase(path), minimized)


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.files = {WEIXIN, WECHAT, EDGE, CHROME, PAINT, STORE_PAINT}
        self.windows = {}
        self.front = 0
        self.clock = 0.0
        self.api = self.enterContext(mock.patch.object(launch, "_Windows", autospec=True)).return_value
        self.api.folder.side_effect = {0x26: PF, 0x2A: X86, 0x25: SYSTEM}.get
        self.api.paint_packages.return_value = [PACKAGE]
        self.api.tray_wechat.return_value = ""
        self.api.foreground.side_effect = lambda: self.front
        self.api.handles.side_effect = lambda: list(self.windows)
        self.api.window.side_effect = self.windows.get
        self.api.activate.side_effect = lambda hwnd: setattr(self, "front", hwnd)
        self.check = self.enterContext(mock.patch.object(launch, "_regular_install", side_effect=self.files.__contains__))
        self.spawn = self.enterContext(mock.patch.object(launch.subprocess, "Popen"))
        self.time = self.enterContext(mock.patch.object(launch, "time"))
        self.time.monotonic.side_effect = lambda: self.clock
        self.time.sleep.side_effect = lambda delay: setattr(self, "clock", self.clock + delay)

    def show(self, path, hwnd=17, pid=23, minimized=False):
        self.windows[hwnd] = window(path, hwnd, pid, minimized)

    def execute(self, app, activate=False, stop=lambda: False):
        return launch.run(action(app, activate), stop)

    def assert_success(self, result, process, hwnd=17):
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["verified"])
        self.assertEqual(result["window"], {"hwnd": hwnd, "process": process})
        self.assertIn("前台", result["detail"])
        self.assertNotIn(":\\", repr(result))
        self.assertNotIn("title", repr(result))

    def assert_failure(self, result, code):
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["verified"])
        self.assertEqual(result["error_code"], code, result)
        self.assertNotIn("window", result)
        self.assertNotIn("private", repr(result))
        self.assertRegex(result["detail"], "[一-龥]")

    def assert_launch(self, path):
        self.spawn.assert_called_once_with([path], executable=path, cwd=ntpath.dirname(path),
                                           shell=False, close_fds=True)

    def test_existing_window_is_preferred_even_for_run(self):
        self.show(FAKE, 13)
        self.show(WECHAT)
        self.assert_success(self.execute("wechat"), "WeChat.exe")
        self.api.activate.assert_called_once_with(17)
        self.api.tray_wechat.assert_not_called()
        self.spawn.assert_not_called()

    def test_foreground_generic_browser_wins_and_requires_no_focus_call(self):
        self.show(EDGE, 19)
        self.show(CHROME)
        self.front = 17
        self.assert_success(self.execute("browser", True), "chrome.exe")
        self.api.activate.assert_not_called()
        self.api.restore.assert_not_called()
        self.spawn.assert_not_called()

    def test_specific_browser_ignores_other_and_restores_once(self):
        self.show(EDGE, 19)
        self.front = 19
        self.show(CHROME, minimized=True)
        self.api.restore.side_effect = lambda hwnd: self.show(CHROME, hwnd)
        self.assert_success(self.execute("chrome", True), "chrome.exe")
        self.api.restore.assert_called_once_with(17)
        self.api.activate.assert_called_once_with(17)
        self.spawn.assert_not_called()

    def test_no_target_window_or_untrusted_tray_does_not_cold_launch_on_activate(self):
        self.api.tray_wechat.return_value = ntpath.normcase(FAKE)
        self.show(FAKE)
        for app in ("wechat", "browser", "edge", "chrome", "mspaint"):
            with self.subTest(app=app):
                self.assert_failure(self.execute(app, True), "E_APP_NO_WINDOW")
        self.api.tray_wechat.assert_called_once()
        self.api.activate.assert_not_called()
        self.spawn.assert_not_called()

    def test_tray_uses_exact_running_install_and_waits_for_real_window(self):
        self.api.tray_wechat.return_value = ntpath.normcase(WECHAT)

        def sleep(delay):
            self.clock += delay
            if self.clock > 0.12:
                self.show(WECHAT)

        self.time.sleep.side_effect = sleep
        self.assert_success(self.execute("wechat", True), "WeChat.exe")
        self.assert_launch(WECHAT)
        self.assertGreater(self.clock, 0.12)

    def test_cold_launch_weixin_without_arguments(self):
        self.spawn.side_effect = lambda *a, **kw: self.show(WEIXIN)
        self.assert_success(self.execute("wechat"), "Weixin.exe")
        self.assert_launch(WEIXIN)

    def test_process_presence_never_proves_success_or_relaunches(self):
        self.api.tray_wechat.return_value = ntpath.normcase(WEIXIN)
        self.assert_failure(self.execute("wechat", True), "E_APP_NO_WINDOW")
        self.assert_launch(WEIXIN)
        self.api.activate.assert_not_called()
        # Cold starts of packaged apps may take up to the 15s window timeout.
        self.assertLess(self.clock, 16)

    def test_generic_browser_launch_ignores_unrelated_new_window(self):
        self.spawn.side_effect = lambda *a, **kw: self.show(CHROME)
        self.assert_failure(self.execute("browser"), "E_APP_NO_WINDOW")
        self.assert_launch(EDGE)
        self.api.activate.assert_not_called()

    def test_browser_can_cold_launch_chrome_when_edge_absent(self):
        self.files.discard(EDGE)
        self.spawn.side_effect = lambda *a, **kw: self.show(CHROME)
        self.assert_success(self.execute("browser"), "chrome.exe")
        self.assert_launch(CHROME)

    def test_windows_paint_package_handoff(self):
        self.spawn.side_effect = lambda *a, **kw: self.show(STORE_PAINT)
        self.assert_success(self.execute("mspaint"), "mspaint.exe")
        self.assert_launch(PAINT)

    def test_missing_app_invalid_roots_and_package_traversal(self):
        self.files.clear()
        self.assert_failure(self.execute("wechat"), "E_APP_NOT_INSTALLED")
        self.check.reset_mock()
        self.check.side_effect = lambda _: True
        self.api.folder.side_effect = lambda _: r"C:\TestData\Program Files"
        self.assert_failure(self.execute("edge"), "E_APP_NOT_INSTALLED")
        self.api.folder.side_effect = {0x26: PF, 0x2A: X86, 0x25: r"\\host\Windows\System32"}.get
        self.api.paint_packages.return_value = [r"..\..\private", PACKAGE + ".fake", r"C:\Program Files"]
        self.assert_failure(self.execute("mspaint"), "E_APP_NOT_INSTALLED")
        self.check.assert_not_called()
        self.spawn.assert_not_called()

    def test_recheck_before_spawn_and_no_private_error_text(self):
        self.check.side_effect = [True, False, False]
        self.assert_failure(self.execute("edge"), "E_APP_UNTRUSTED")
        self.spawn.assert_not_called()
        self.check.side_effect = self.files.__contains__
        self.spawn.side_effect = PermissionError(FAKE)
        self.assert_failure(self.execute("edge"), "E_APP_LAUNCH")
        self.assert_launch(EDGE)
        self.api.handles.side_effect = OSError(FAKE)
        self.assert_failure(self.execute("edge"), "E_APP_SYSTEM")
        self.assert_launch(EDGE)

    def test_foreground_denied_or_minimized_does_not_count_as_success(self):
        self.show(EDGE)
        self.api.activate.side_effect = None
        self.api.activate.return_value = True
        self.assert_failure(self.execute("edge"), "E_APP_FOREGROUND")
        self.front = 17
        self.show(EDGE, minimized=True)
        self.assert_failure(self.execute("edge"), "E_APP_FOREGROUND")
        self.assertGreaterEqual(self.api.activate.call_count, 1)
        self.api.restore.assert_called_once()
        self.spawn.assert_not_called()

    def test_reused_hwnd_cannot_be_activated_or_verified(self):
        self.show(WEIXIN)
        self.api.window.side_effect = [window(WEIXIN), window(WEIXIN, pid=99)]
        self.assert_failure(self.execute("wechat"), "E_APP_WINDOW_CHANGED")
        self.api.activate.assert_not_called()
        self.api.window.side_effect = [window(WEIXIN), window(WEIXIN), window(FAKE)]
        self.assert_failure(self.execute("wechat"), "E_APP_WINDOW_CHANGED")
        self.api.activate.assert_called_once()
        self.spawn.assert_not_called()

    def test_cancellation_before_during_launch_and_after_restore(self):
        self.assert_failure(self.execute("edge", stop=lambda: True), "E_CANCELLED")
        launch._Windows.assert_not_called()
        self.assert_failure(self.execute("edge", stop=lambda: self.clock > 0.1), "E_CANCELLED")
        self.assert_launch(EDGE)
        self.show(EDGE, minimized=True)
        self.api.restore.side_effect = lambda hwnd: self.show(EDGE, hwnd)
        self.assert_failure(self.execute("edge", stop=lambda: self.api.restore.called), "E_CANCELLED")
        self.api.activate.assert_not_called()

    def test_rejects_injected_arguments_unknown_apps_and_non_boolean_flags(self):
        valid = action("wechat")
        for invalid in (None, {}, {"action": "app_launch", "app": "wechat"},
                        dict(valid, app=FAKE), dict(valid, app=["chrome"]), dict(valid, app="cmd"),
                        dict(valid, activate_only="false"), dict(valid, activate_only=0),
                        dict(valid, action="open"), dict(valid, path=FAKE), dict(valid, args=["--flag"])):
            with self.subTest(invalid=invalid):
                self.assert_failure(launch.run(invalid, lambda: False), "E_APP_INVALID")
        launch._Windows.assert_not_called()
        self.spawn.assert_not_called()


class NativeBoundaryTests(unittest.TestCase):
    def test_rejects_junction_and_missing_install_without_touching_disk(self):
        with mock.patch.object(launch.os.path, "realpath", side_effect=[FAKE, FileNotFoundError(), WEIXIN]), \
                mock.patch.object(launch.os.path, "isfile", return_value=True) as exists:
            self.assertFalse(launch._regular_install(WEIXIN))
            self.assertFalse(launch._regular_install(WEIXIN))
            self.assertTrue(launch._regular_install(WEIXIN))
            exists.assert_called_once_with(WEIXIN)

    def test_native_window_filter_skips_hidden_tool_owned_and_cloaked(self):
        api = object.__new__(launch._Windows)  # no DLL initialization
        u = api.user = mock.Mock()
        u.IsWindowVisible.return_value = u.IsWindowEnabled.return_value = True
        u.GetWindow.return_value = u.GetWindowLongW.return_value = 0
        api._cloak = mock.Mock(return_value=0)
        api._image = mock.Mock()
        for method, value in ((u.IsWindowVisible, False), (u.IsWindowEnabled, False), (u.GetWindow, 1),
                              (u.GetWindowLongW, 0x80), (u.GetWindowLongW, 0x08000000), (api._cloak, 1)):
            prev, method.return_value = method.return_value, value
            self.assertIsNone(api.window(17))
            method.return_value = prev

        def cloaked(hwnd, attr, out, size):
            out._obj.value = 1
            return 0

        api._cloak.side_effect = cloaked
        self.assertIsNone(api.window(17))
        api._image.assert_not_called()

    def test_native_tray_lookup_rejects_other_session_and_same_basename(self):
        api = object.__new__(launch._Windows)
        k = api.kernel = mock.Mock()

        def processes(pids, size, used):
            pids[:3] = [11, 12, 13]
            used._obj.value = 3 * ctypes.sizeof(launch.wt.DWORD)
            return True

        def session(pid, result):
            result._obj.value = 2 if pid == 11 else 1
            return True

        k.K32EnumProcesses.side_effect = processes
        k.ProcessIdToSessionId.side_effect = session
        expected = ntpath.normcase(WEIXIN)
        api._image = mock.Mock(side_effect={11: expected, 12: ntpath.normcase(FAKE), 13: expected}.get)
        with mock.patch.object(launch.os, "getpid", return_value=10):
            self.assertEqual(api.tray_wechat({expected}, lambda: False), expected)
        self.assertEqual(api._image.call_args_list, [mock.call(12), mock.call(13)])


if __name__ == "__main__":
    unittest.main()
