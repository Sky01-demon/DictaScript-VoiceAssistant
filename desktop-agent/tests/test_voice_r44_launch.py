"""Synthetic paths, windows and clocks only; no installed Office or desktop needed."""
from __future__ import annotations

import ntpath
import sys
import unittest
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_launch as launch
from wechat_command import parse_active_session


PF = r"C:\Program Files"
X86 = r"C:\Program Files (x86)"
SYSTEM = r"C:\Windows\System32"
PAINT = SYSTEM + r"\mspaint.exe"
EDGE = PF + r"\Microsoft\Edge\Application\msedge.exe"
EXCEL = PF + r"\Microsoft Office\root\Office16\EXCEL.EXE"
MSI_EXCEL = X86 + r"\Microsoft Office\Office16\EXCEL.EXE"
KINGSOFT = X86 + r"\Kingsoft\WPS Office"
VERSION = "12.1.0.10001"
OFFICE6 = ntpath.join(KINGSOFT, VERSION, "office6")
WPS = OFFICE6 + r"\wps.exe"
SHEETS = OFFICE6 + r"\et.exe"
USER = r"C:\Users\fixture\AppData\Local"


def action(app, activate=False):
    return {"action": "app_launch", "app": app, "activate_only": activate}


class Commands(unittest.TestCase):
    def test_only_explicit_app_labels_and_whole_utterances(self):
        for app, phrases in (
            ("excel", ("打开一个excel表格", "打开 Excel", "请帮我启动 Microsoft Excel。", "把Excel表格打开")),
            ("wps", ("打开WPS", "请你打开 wps office 吧", "帮我点开金山WPS软件")),
            ("wps_sheets", ("打开WPS表格", "启动一个 WPS 表格", "帮我把wps表格打开一下")),
            ("mspaint", ("帮我调出画布", "调出一下画布吧！", "把画布调出来")),
        ):
            for phrase in phrases:
                with self.subTest(phrase=phrase):
                    self.assertEqual(launch.parse_command(phrase), action(app))
        for label in ("一个excel表格", "Microsoft Excel", "WPS Office", "WPS 表格", "画布"):
            self.assertTrue(launch.is_app_target(label), label)
            self.assertIsNone(parse_active_session("点开" + label), label)

    def test_only_bring_existing_window_forward(self):
        for app, phrases in (
            ("browser", ("把浏览器前置", "现在我让你把浏览器切到前台来", "我现在需要你把浏览器前置到前台",
                         "浏览器前置到前台", "请你将浏览器窗口切换到前台来。")),
            ("edge", ("把 Microsoft Edge 浏览器前置",)),
            ("chrome", ("谷歌浏览器前置到前台",)),
            ("mspaint", ("激活画布", "切回画布", "调出已打开的画布", "调出任务栏上的画布", "调出画布窗口")),
            ("wechat", ("调出微信", "把微信调出来")),
            ("excel", ("切换到 Excel", "打开当前的 Excel 表格", "点击任务栏上的 Excel 图标")),
            ("wps", ("激活WPS", "把 WPS 切到前台")),
            ("wps_sheets", ("切回 WPS 表格", "打开最小化的 WPS 表格窗口")),
        ):
            for phrase in phrases:
                with self.subTest(phrase=phrase):
                    self.assertEqual(launch.parse_command(phrase), action(app, True))

    def test_never_repair_questions_negatives_names_dictation_or_document_actions(self):
        for phrase in (
            "打开影刀", "打开引刀", "打开引到", "打开影刀RPA", "打开引到网页", "打开一个表格", "表格",
            "Excel", "WPS", "新建一个Excel表格", "打开空白Excel表格", "打开Excel工作簿", "打开Excel文件",
            "打开WPS文档", "打开WPS云盘", "打开WPS表格中的月报", "打开WPS表格并保存", "打开 WPS 或 Excel",
            "打开WPS.exe", "打开WPS.lnk", "运行excel /s", "打开WPſ", "打开Excel&calc", "打开C:\\Excel.exe",
            "帮我点Excel", "点击WPS表格", "帮我去点开WPS", "帮我打开WPS？", "能打开一个Excel表格吗",
            "别打开Excel", "我没有让你打开WPS", "我让你打开WPS", "输入打开WPS", "请说打开WPS",
            "打开WPS\n打开Excel", "打开Excel后关闭", "帮我调出画布画个圆", "调出画布？", "请不要调出画布",
            "在画布上调出菜单", "调出当前网页的画布", "清空画布", "显示画布", "开画布",
            "前置到前台", "把网页前置", "浏览器打开", "把浏览器前置？", "别把浏览器前置", "浏览器前置了吗",
            "我让你把浏览器切到前台来你没做到", "输入现在我让你把浏览器切到前台来", "将浏览器前置后搜索",
            "把浏览器前置并打开WPS", "浏览器前置到前台，关闭标签", "我让你把微信切到前台来",
        ):
            with self.subTest(phrase=phrase):
                self.assertIsNone(launch.parse_command(phrase))


class Execution(unittest.TestCase):
    def setUp(self):
        self.files = {PAINT, EDGE, EXCEL, MSI_EXCEL, WPS, SHEETS}
        self.windows = {}
        self.front = 0
        self.clock = 0.0
        self.api = self.enterContext(patch.object(launch, "_Windows", autospec=True)).return_value
        self.api.folder.side_effect = {0x26: PF, 0x2A: X86, 0x25: SYSTEM}.get
        self.api.paint_packages.return_value = []
        self.api.wps_entries.side_effect = lambda base: [VERSION] if base == KINGSOFT else []
        self.api.foreground.side_effect = lambda: self.front
        self.api.handles.side_effect = lambda: list(self.windows)
        self.api.window.side_effect = self.windows.get
        self.api.activate.side_effect = lambda hwnd: setattr(self, "front", hwnd)
        self.check = self.enterContext(patch.object(launch, "_regular_install", side_effect=self.files.__contains__))
        self.spawn = self.enterContext(patch.object(launch.subprocess, "Popen"))
        self.spawn.side_effect = lambda args, **kw: self.show(args[0])
        timer = self.enterContext(patch.object(launch, "time"))
        timer.monotonic.side_effect = lambda: self.clock
        timer.sleep.side_effect = lambda delay: setattr(self, "clock", self.clock + delay)

    def show(self, path, hwnd=17, pid=23, minimized=False):
        self.windows[hwnd] = launch._Window(hwnd, pid, ntpath.normcase(path), minimized)

    def execute(self, command, stop=lambda: False):
        return launch.run(launch.parse_command(command), stop)

    def assert_failure(self, result, code):
        self.assertFalse(result["ok"], result)
        self.assertFalse(result["verified"])
        self.assertEqual(result["error_code"], code, result)
        self.assertNotIn("window", result)
        self.assertNotIn("fixture", repr(result))

    def assert_launch(self, path):
        self.spawn.assert_called_once_with([path], executable=path, cwd=ntpath.dirname(path),
                                           shell=False, close_fds=True)

    def test_cold_launch_only_selected_component_without_files_or_arguments(self):
        for phrase, path, label in (("打开一个excel表格", EXCEL, "Excel"), ("打开WPS", WPS, "WPS"),
                                    ("打开WPS 表格", SHEETS, "WPS 表格"), ("帮我调出画布", PAINT, "画图")):
            with self.subTest(phrase=phrase):
                self.windows.clear()
                self.front = 0
                self.spawn.reset_mock()
                result = self.execute(phrase)
                self.assertTrue(result["ok"] and result["verified"], result)
                self.assertEqual(result["window"], {"hwnd": 17, "process": ntpath.basename(path)})
                self.assertEqual(result["detail"], f"{label}窗口已在前台。")
                self.assert_launch(path)
        self.api.tray_wechat.assert_not_called()

    def test_existing_verified_window_wins_over_launch_and_foreground_lookalike(self):
        for phrase, path in (("打开一个Excel表格", MSI_EXCEL), ("帮我调出画布", PAINT), ("打开WPS", WPS),
                             ("打开WPS表格", SHEETS), ("浏览器前置到前台", EDGE)):
            with self.subTest(phrase=phrase):
                self.show(ntpath.join(USER, ntpath.basename(path)), hwnd=99)
                self.front = 99
                self.show(path, minimized=True)
                self.api.restore.side_effect = lambda hwnd: self.show(path, hwnd)
                self.assertTrue(self.execute(phrase)["verified"])
                self.assertEqual(self.front, 17)
        self.spawn.assert_not_called()

    def test_absent_window_on_explicit_activation_never_launches(self):
        for phrase in ("切回画布", "激活画布", "调出已经打开的画布", "把浏览器前置", "激活Excel", "调出WPS", "切回WPS表格"):
            with self.subTest(phrase=phrase):
                self.assert_failure(self.execute(phrase), "E_APP_NO_WINDOW")
        self.api.activate.assert_not_called()
        self.spawn.assert_not_called()

    def test_no_substitution_for_unverified_or_unavailable_component(self):
        self.files.clear()
        self.files.update({WPS, ntpath.join(USER, "et.exe"), ntpath.join(USER, "EXCEL.EXE"), EXCEL + ".lnk"})
        self.show(WPS)
        for phrase, name in (("打开WPS表格", "WPS 表格"), ("打开Excel", "Excel")):
            result = self.execute(phrase)
            self.assert_failure(result, "E_APP_NOT_INSTALLED")
            self.assertIn(name, result["detail"])
            self.assertIn("Program Files", result["detail"])
        self.api.handles.assert_not_called()
        self.spawn.assert_not_called()

    def test_writer_or_untrusted_same_name_window_is_not_spreadsheet_success(self):
        self.show(WPS, hwnd=42)
        self.spawn.side_effect = lambda *a, **kw: self.show(ntpath.join(USER, "et.exe"))
        self.assert_failure(self.execute("打开WPS表格"), "E_APP_NO_WINDOW")
        self.assert_launch(SHEETS)
        self.api.activate.assert_not_called()

    def test_deny_untrusted_roots_before_any_lookup(self):
        self.api.folder.side_effect = {0x26: USER + r"\Program Files", 0x2A: r"\\server\Program Files (x86)"}.get
        for phrase in ("打开Excel", "打开WPS", "打开WPS表格"):
            self.assert_failure(self.execute(phrase), "E_APP_NOT_INSTALLED")
        self.api.wps_entries.assert_not_called()
        self.check.assert_not_called()
        self.spawn.assert_not_called()

    def test_only_fixed_or_numeric_wps_layouts_newest_numeric_version_first(self):
        older = WPS.replace(VERSION, "12.1.0.9999")
        fixed = KINGSOFT + r"\office6\wps.exe"
        self.files.update({older, fixed})
        self.api.wps_entries.side_effect = lambda base: ["12.1.0.9999", VERSION, "..", USER, "１２.1.0.9999",
            VERSION + r"\..", "12.1.0", VERSION + ".lnk", "12.1.0.123456789"] if base == KINGSOFT else []
        self.assertEqual(list(launch._installations(self.api, "wps")), [WPS, older, fixed])
        self.assertEqual(self.check.call_args_list, [call(PF + r"\Kingsoft\WPS Office\office6\wps.exe"),
                                                     call(WPS), call(older), call(fixed)])
        self.spawn.assert_not_called()

    def test_recheck_selected_install_and_window_identity_before_use(self):
        self.check.side_effect = lambda path: path == WPS and self.check.call_args_list.count(call(WPS)) == 1
        self.assert_failure(self.execute("打开WPS"), "E_APP_UNTRUSTED")
        self.check.side_effect = self.files.__contains__
        self.show(EXCEL)
        existing = self.windows[17]
        self.api.window.side_effect = [existing, existing._replace(pid=99)]
        self.assert_failure(self.execute("打开Excel"), "E_APP_WINDOW_CHANGED")
        self.api.activate.assert_not_called()
        self.spawn.assert_not_called()

    def test_cancellation_and_action_injection_do_not_start_anything(self):
        self.assert_failure(self.execute("打开WPS", lambda: True), "E_CANCELLED")
        for invalid in (action("影刀"), action("et.exe"), dict(action("excel"), args=["a.xlsx"]),
                        dict(action("wps"), path=WPS), dict(action("wps_sheets"), activate_only=0)):
            self.assert_failure(launch.run(invalid, lambda: False), "E_APP_INVALID")
        launch._Windows.assert_not_called()
        self.spawn.assert_not_called()


class NativeBoundary(unittest.TestCase):
    def test_wps_parent_must_be_direct_and_readable_before_enumeration(self):
        api = object.__new__(launch._Windows)  # bypass native initialization
        with patch.object(launch.os.path, "realpath", side_effect=[USER, FileNotFoundError(), KINGSOFT, KINGSOFT]), \
                patch.object(launch.os, "listdir", side_effect=[PermissionError(), [VERSION]]) as listing:
            self.assertEqual(api.wps_entries(KINGSOFT), [])
            self.assertEqual(api.wps_entries(KINGSOFT), [])
            listing.assert_not_called()
            self.assertEqual(api.wps_entries(KINGSOFT), [])
            self.assertEqual(api.wps_entries(KINGSOFT), [VERSION])
            self.assertEqual(listing.call_args_list, [call(KINGSOFT), call(KINGSOFT)])


if __name__ == "__main__":
    unittest.main()
