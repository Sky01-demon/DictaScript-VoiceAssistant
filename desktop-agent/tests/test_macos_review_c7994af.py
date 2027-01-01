# -*- coding: utf-8 -*-
"""Regression tests for the c7994af maintainer review.

Import-safe on Windows: macOS modules are imported inside tests.
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SRC_PYTHON = ROOT.parent / "src-python"
for _p in (str(ROOT), str(SRC_PYTHON)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

IS_MACOS = sys.platform == "darwin"

# Opt-in: these tests move real windows, open a test window or write to the login Keychain.
LIVE_GUI = os.environ.get("DICTASCRIPT_LIVE_GUI_TESTS") == "1"


def _ctx():
    from tool_registry import ToolContext
    return ToolContext()


class ArrangeLoopTests(unittest.TestCase):
    """_window_arrange must move every target window (Windows + macOS)."""

    def _run(self, platform):
        import tools_system as ts
        moved = []
        rects = {11: [0, 0, 100, 100], 22: [5, 5, 105, 105], 33: [9, 9, 109, 109]}

        def fake_move(hwnd, x, y, w, h):
            moved.append(int(hwnd))
            rects[int(hwnd)] = [x, y, x + w, y + h]
            return {"success": True}

        class FakeU32:
            def SetWindowPos(self, hwnd, _a, x, y, w, h, _f):
                moved.append(int(hwnd))
                rects[int(hwnd)] = [x, y, x + w, y + h]
                return 1

        import macos_ax
        with patch.object(ts, "sys") as fake_sys, \
                patch.object(ts, "_arrange_targets", return_value=[11, 22, 33]), \
                patch.object(ts, "_work_rect", return_value=([0, 0, 1200, 800], None)), \
                patch.object(ts, "_rect_of", side_effect=lambda h: list(rects[int(h)])), \
                patch.object(macos_ax, "ax_move_resize_window", side_effect=fake_move), \
                patch.object(ts, "_u32", FakeU32(), create=True):
            fake_sys.platform = platform
            res = ts._window_arrange({"layout": "grid"}, _ctx())
        return moved, res

    def test_macos_moves_all_windows(self):
        moved, res = self._run("darwin")
        self.assertEqual(moved, [11, 22, 33], res)

    def test_windows_moves_all_windows(self):
        moved, res = self._run("win32")
        self.assertEqual(moved, [11, 22, 33], res)


@unittest.skipUnless(IS_MACOS, "macOS only")
class AppOpenPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _policy(self, target):
        import tools_system as ts
        return ts._mac_open_target_policy(str(target), _ctx())

    def _refused(self, target):
        from tool_registry import ToolError
        with self.assertRaises(ToolError):
            self._policy(target)

    def test_symlink_to_command_is_refused(self):
        evil = self.d / "evil.command"
        evil.write_text("echo hi\n")
        link = self.d / "note.txt"
        link.symlink_to(evil)
        self._refused(link)

    def test_trailing_slash_and_dot_are_refused(self):
        evil = self.d / "evil.command"
        evil.write_text("echo hi\n")
        self._refused(str(evil) + "/")
        self._refused(str(evil) + "/.")

    def test_extensionless_executable_is_refused(self):
        exe = self.d / "tool"
        exe.write_text("#!/bin/sh\necho hi\n")
        exe.chmod(0o755)
        self._refused(exe)

    def test_py_and_jar_are_refused(self):
        for name in ("a.py", "b.jar", "c.pl", "d.xlsm"):
            f = self.d / name
            f.write_text("x")
            self._refused(f)

    def test_plain_text_file_is_allowed(self):
        f = self.d / "readme.txt"
        f.write_text("hello")
        kind, resolved = self._policy(f)
        self.assertEqual(kind, "file")
        self.assertEqual(Path(resolved), f.resolve())

    def test_charmap_maps_to_allowed_font_book(self):
        kind, resolved = self._policy("charmap")
        self.assertEqual(kind, "app")
        self.assertTrue(str(resolved).endswith("Font Book.app"), resolved)
        from rpa_backend import procops
        self.assertIn("/System/Applications/Font Book.app", procops._MAC_APPS)


@unittest.skipUnless(IS_MACOS, "macOS only")
class ForegroundWindowTests(unittest.TestCase):
    def test_front_window_is_first_in_z_order_not_largest(self):
        from rpa_backend import macos_ax as rmax
        import macos_ax as dmax
        wins = [
            {"hwnd": 1, "pid": 50, "rect": [0, 0, 100, 100]},
            {"hwnd": 2, "pid": 50, "rect": [0, 0, 900, 900]},
        ]

        class Front:
            def processIdentifier(self):
                return 50

        class WS:
            @staticmethod
            def sharedWorkspace():
                return WS()

            def frontmostApplication(self):
                return Front()

        import AppKit
        with patch.object(AppKit, "NSWorkspace", WS), \
                patch.object(rmax, "_list_windows_macos", return_value=wins), \
                patch.object(rmax, "_ax_focused_window_number", return_value=0), \
                patch.object(dmax, "list_windows_macos", return_value=wins), \
                patch.object(dmax, "_ax_focused_window_number", return_value=0):
            self.assertEqual(rmax.foreground_window_macos()["hwnd"], 1)
            self.assertEqual(dmax.foreground_window_macos()["hwnd"], 1)
        with patch.object(AppKit, "NSWorkspace", WS), \
                patch.object(rmax, "_list_windows_macos", return_value=wins), \
                patch.object(rmax, "_ax_focused_window_number", return_value=2):
            self.assertEqual(rmax.foreground_window_macos()["hwnd"], 2)


@unittest.skipUnless(IS_MACOS, "macOS only")
class OfficeReviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _append_and_verify(self, path, rows):
        import tools_office as to
        reg_args = {"path": str(path), "rows": rows}
        env = to._office_sheet_append(reg_args, _ctx())
        self.assertTrue(env["ok"], env)
        return env, to._verify_sheet_append(reg_args, env, _ctx())

    def test_short_row_append_verifies(self):
        import openpyxl
        p = self.d / "short.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["a", "b", "c"])
        ws.append([1, 2, 3])
        wb.save(p)
        env, v = self._append_and_verify(p, [["only_a"]])
        self.assertTrue(v["verified"], v)

    def test_wrong_content_still_fails_verification(self):
        import openpyxl
        import macos_office
        import tools_office as to
        p = self.d / "neg.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["a", "b"])
        ws.append([1, 2])
        wb.save(p)
        args = {"path": str(p), "rows": [["x", "y"]]}
        env = to._office_sheet_append(args, _ctx())
        bad = dict(args, rows=[["x", "DIFFERENT"]])
        v = to._verify_sheet_append(bad, env, _ctx())
        self.assertFalse(v["verified"], v)

    def test_large_sheet_append_verifies(self):
        import openpyxl
        p = self.d / "large.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["a", "b"])
        for i in range(5100):
            ws.append([i, i])
        wb.save(p)
        env, v = self._append_and_verify(p, [["tail", "row"]])
        self.assertEqual(env["data"]["total_rows"], 5102)  # 表头 + 5100 行 + 追加 1 行
        self.assertTrue(v["verified"], v)

    def test_styled_blank_row_matches_windows_semantics(self):
        import openpyxl
        from openpyxl.styles import Font
        p = self.d / "styled.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["a", "b"])
        ws.append([1, 2])
        ws.append([3, 4])
        ws.cell(row=6, column=1).font = Font(bold=True)  # styled but empty
        wb.save(p)
        env, v = self._append_and_verify(p, [["n", "m"]])
        self.assertEqual(env["data"]["total_rows"], 4, env)
        self.assertTrue(v["verified"], v)
        wb2 = openpyxl.load_workbook(p)
        self.assertEqual(wb2.active.cell(row=4, column=1).value, "n")

    def test_merged_cells_short_row(self):
        import openpyxl
        p = self.d / "merged.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["a", "b", "c"])
        ws.append([1, 2, 3])
        ws.merge_cells("A1:B1")
        wb.save(p)
        env, v = self._append_and_verify(p, [["m"]])
        self.assertTrue(v["verified"], v)
        wb2 = openpyxl.load_workbook(p)
        self.assertEqual(wb2.active.cell(row=3, column=1).value, "m")

    def test_commit_then_raise_is_not_safe_to_fallback(self):
        import openpyxl
        import macos_office
        import tools_office as to
        from tool_registry import ToolError
        p = self.d / "commit.xlsx"
        wb = openpyxl.Workbook()
        wb.active.append(["a"])
        wb.save(p)
        real = macos_office.sheet_append
        calls = []

        def commit_then_raise(path, rows, sheet_name=None):
            calls.append(rows)
            real(path, rows, sheet_name)
            raise RuntimeError("after commit")

        with patch.object(macos_office, "sheet_append", side_effect=commit_then_raise):
            with self.assertRaises(ToolError) as cm:
                to._office_sheet_append({"path": str(p), "rows": [["z"]]}, _ctx())
        self.assertFalse(cm.exception.safe_to_fallback)
        self.assertEqual(len(calls), 1, "must not retry / duplicate write after commit")
        wb2 = openpyxl.load_workbook(p)
        vals = [r[0] for r in wb2.active.iter_rows(values_only=True)]
        self.assertEqual(vals, ["a", "z"])

    def test_numeric_first_row_generates_column_headers(self):
        import openpyxl
        import tools_office as to
        p = self.d / "numeric_first.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append([1, 2])
        ws.append([3, 4])
        wb.save(p)
        res = to._read_sheet_via_progid("auto", str(p), None, max_rows=100)
        self.assertEqual(res["columns"], ["列1", "列2"])
        self.assertEqual(res["rows"], [[1, 2], [3, 4]])
        self.assertEqual(res["row_count"], 2)

    def test_macro_refusal_surfaces_clear_reason(self):
        import tools_office as to
        from tool_registry import ToolError
        p_xlsm = self.d / "macro.xlsm"
        p_xlsm.write_bytes(b"fake")
        with self.assertRaises(ToolError) as cm1:
            to._office_sheet_append({"path": str(p_xlsm), "rows": [["x"]]}, _ctx())
        self.assertIn("VBA", cm1.exception.message)
        self.assertNotIn("(ValueError)", cm1.exception.message)

        p_xlam = self.d / "addin.xlam"
        p_xlam.write_bytes(b"fake")
        with self.assertRaises(ToolError) as cm2:
            to._read_sheet_via_progid("auto", str(p_xlam), None, max_rows=10)
        self.assertIn(".xlam", cm2.exception.message)

    def test_register_write_undo_cleans_backup_on_record_undo_error(self):
        import glob
        import tools_office as to
        p = self.d / "bak_clean.xlsx"
        p.write_bytes(b"orig")

        class BadTctx:
            def record_undo(self, label, fn):
                raise RuntimeError("undo stack full")

        ctx = _ctx()
        ctx.task_ctx = BadTctx()
        before = set(glob.glob(str(Path(tempfile.gettempdir()) / "ds_office_bak_*.tmp")))
        with self.assertRaises(RuntimeError):
            to._register_write_undo(ctx, str(p), True, "sha", b"orig")
        after = set(glob.glob(str(Path(tempfile.gettempdir()) / "ds_office_bak_*.tmp")))
        self.assertEqual(after - before, set(), "ds_office_bak_* must be cleaned up if record_undo raises")

    def test_date_and_formula_read(self):
        import datetime
        import openpyxl
        import macos_office
        p = self.d / "types.xlsx"
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["d", "f"])
        ws.append([datetime.datetime(2026, 1, 2, 3, 4, 5), "=1+1"])
        wb.save(p)
        r = macos_office.sheet_read(str(p))
        self.assertEqual(r["rows"][0][0], str(datetime.datetime(2026, 1, 2, 3, 4, 5)))
        self.assertEqual(r["rows"][0][1], "=1+1")


@unittest.skipUnless(IS_MACOS, "macOS only")
class VerificationHonestyTests(unittest.TestCase):
    def test_password_detection_uses_metadata_hints(self):
        import macos_ax as da_m
        from rpa_backend import macos_ax as m
        attrs = {"AXSubrole": "", "AXPlaceholderValue": ""}
        positives = [
            "请输入密码", "口令", "验证码", "Password", "Enter PIN", "PIN code",
            "API token", "Access Token", "Secret key", "Passcode",
        ]
        negatives = [
            "姓名", "Shipping address", "Mapping", "Spinner", "Token count",
            "Max token limit", "Shopping cart",
        ]
        with patch.object(m, "_ax_subrole", side_effect=lambda el: attrs.get("AXSubrole", "")), \
                patch.object(m, "_ax_role", return_value="AXTextField"), \
                patch.object(m, "_ax_attr", side_effect=lambda el, a, *d: attrs.get(a)), \
                patch.object(da_m, "_ax_attr", side_effect=lambda el, a, *d: attrs.get(a)):
            for txt_val in positives:
                attrs["AXPlaceholderValue"] = txt_val
                self.assertTrue(m._ax_is_password(object()), f"rpa_backend missed: {txt_val}")
                self.assertTrue(da_m._ax_is_password(object(), "AXTextField"), f"desktop-agent missed: {txt_val}")
            for txt_val in negatives:
                attrs["AXPlaceholderValue"] = txt_val
                self.assertFalse(m._ax_is_password(object()), f"rpa_backend false positive: {txt_val}")
                self.assertFalse(da_m._ax_is_password(object(), "AXTextField"), f"desktop-agent false positive: {txt_val}")
            attrs["AXPlaceholderValue"] = "Shipping address"
            attrs["AXSubrole"] = "AXSecureTextField"
            self.assertTrue(m._ax_is_password(object()))
            self.assertTrue(da_m._ax_is_password(object(), "AXTextField"))

    def test_index_readback_reads_requested_match(self):
        import tools_desktop as td
        import macos_ax
        matches = [
            {"name": "Same", "value": "first", "is_password": False, "_ax_elem": None},
            {"name": "Same", "value": "second", "is_password": False, "_ax_elem": None},
        ]
        with patch.object(macos_ax, "_find_matching_ax", return_value=matches):
            self.assertEqual(td._mac_readback(1, "Same", None, index=2), (True, "second"))
            self.assertEqual(td._mac_readback(1, "Same", None, index=1), (True, "first"))
            self.assertEqual(td._mac_readback(1, "Same", None, index=None), (False, None))

    def test_script_replay_refuses_self_window(self):
        import script_runtime as sr
        player = sr.Player(lambda: None, lambda: False)
        player.identity = (4242, os.getpid(), "TextEdit")
        class FakeWindows:
            def active_window(self):
                return {"hwnd": 4242, "pid": os.getpid(), "processName": "x"}

            def _window_pid(self, hwnd):
                return os.getpid()

        with patch.object(sr, "_trusted_app", return_value="TextEdit"):
            with self.assertRaises(sr.Refused) as cm:
                player._mac_control({"action": "press", "target": {"path": [{"controlType": "Edit", "name": "Edit", "automationId": ""}]}},
                                    "", FakeWindows(), object())
        self.assertIn("助手", str(cm.exception))

    def test_password_action_refuses_non_sensitive_and_unverified_when_sensitive(self):
        import actions
        class FakeUia:
            def _use_mac_ax(self):
                return True
            def inspect(self, desc):
                return {"isPassword": True}
            def set_value(self, desc, text, activate=False):
                return {"ok": True, "is_password": True, "value_matched": False}
        ctrl = type("C", (), {"should_stop": lambda self: False})()
        base_act = {
            "action": "settext",
            "text": "secret",
            "element": {"window": {"hwnd": 100, "pid": 999999}, "path": []},
        }
        with patch.object(actions.host_window, "external", return_value=True):
            r_refuse = actions._semantic_action(FakeUia(), dict(base_act, sensitive=False), ctrl)
            self.assertFalse(r_refuse["ok"])
            self.assertEqual(r_refuse.get("error_code"), "E_UIA_UNCONFIRMED")
            r_sens = actions._semantic_action(FakeUia(), dict(base_act, sensitive=True), ctrl)
            self.assertTrue(r_sens["ok"])
            self.assertFalse(r_sens["verified"])
            self.assertIn("不回读密码", r_sens["detail"])

    def test_select_toggle_requires_state_change_for_verified(self):
        import actions
        class FakeUia:
            def _use_mac_ax(self):
                return True
            def pattern_action(self, desc, method, activate=False):
                return {"ok": True}
        ctrl = type("C", (), {"should_stop": lambda self: False})()
        act = {
            "action": "press",
            "method": "toggle",
            "element": {"window": {"hwnd": 100, "pid": 999999}, "path": []},
        }
        with patch.object(actions.host_window, "external", return_value=True):
            with patch.object(actions, "_mac_control_state", side_effect=[0, 1]):
                r_changed = actions._semantic_action(FakeUia(), act, ctrl)
                self.assertTrue(r_changed["ok"])
                self.assertTrue(r_changed["verified"])
            with patch.object(actions, "_mac_control_state", side_effect=[0, 0]):
                r_same = actions._semantic_action(FakeUia(), act, ctrl)
                self.assertTrue(r_same["ok"])
                self.assertFalse(r_same["verified"])

    def test_window_action_honours_activated_false(self):
        from rpa_backend import desktop_ops, windows as rwin
        fake_win = {"hwnd": 555, "pid": 999999, "title": "Notes", "processName": "Notes"}
        with patch.object(desktop_ops.host_window, "external", return_value=True), \
                patch.object(rwin, "find_windows", return_value=[fake_win]), \
                patch.object(rwin, "activate", return_value={"hwnd": 555, "activated": False}) as act_mock:
            res = desktop_ops.window_action(action="activate", title="Notes")
        act_mock.assert_called_once_with(555)
        self.assertFalse(res["success"])
        self.assertIn("未能确认", res.get("error", ""))

    def test_forget_cached_master_key_clears_memory_backend(self):
        import macos_platform
        with patch.dict(os.environ, {"DICTASCRIPT_KEYCHAIN_BACKEND": "memory"}):
            macos_platform.forget_cached_master_key()
            k1 = macos_platform._load_or_create_master_key()
            self.assertEqual(macos_platform._load_or_create_master_key(), k1)
            macos_platform.forget_cached_master_key()
            self.assertIsNone(macos_platform._MEMORY_MASTER_KEY)
            k2 = macos_platform._load_or_create_master_key()
            self.assertNotEqual(k1, k2)


@unittest.skipUnless(IS_MACOS and LIVE_GUI, "macOS only; set DICTASCRIPT_LIVE_GUI_TESTS=1 to open a window")
class RealDuplicateControlTests(unittest.TestCase):
    """Real duplicate controls in a real AppKit window; does not patch _find_matching_ax."""

    def test_real_duplicate_text_fields(self):
        import shutil
        import subprocess
        import time
        swiftc = shutil.which("swiftc")
        if not swiftc:
            self.skipTest("swiftc not available to build the real duplicate-control window")
        src = Path(tempfile.mkdtemp()) / "dsdup.swift"
        src.write_text(r"""
import AppKit
let app = NSApplication.shared
app.setActivationPolicy(.regular)
let win = NSWindow(contentRect: NSMakeRect(200, 200, 320, 160), styleMask: [.titled], backing: .buffered, defer: false)
win.title = "DSDupTest"
for (i, y) in [90, 40].enumerated() {
    let tf = NSTextField(frame: NSMakeRect(20, CGFloat(y), 260, 24))
    tf.setAccessibilityLabel("DupField")
    tf.stringValue = "v\(i)"
    win.contentView!.addSubview(tf)
}
win.makeKeyAndOrderFront(nil)
app.activate(ignoringOtherApps: true)
DispatchQueue.main.asyncAfter(deadline: .now() + 40) { exit(0) }
app.run()
""", encoding="utf-8")
        binary = src.with_suffix("")
        cp = subprocess.run([swiftc, "-O", str(src), "-o", str(binary)], capture_output=True, text=True)
        self.assertEqual(cp.returncode, 0, cp.stderr[-500:])
        proc = subprocess.Popen([str(binary)])

        try:
            import macos_ax
            if not macos_ax.is_accessibility_trusted(prompt=False):
                self.skipTest("accessibility not trusted")
            hwnd = None
            deadline = time.time() + 10
            while time.time() < deadline and hwnd is None:
                for w in macos_ax.list_windows_macos(include_minimized=True):
                    if w.get("pid") == proc.pid and str(w.get("title") or "") == "DSDupTest":
                        hwnd = int(w["hwnd"])
                time.sleep(0.2)
            if hwnd is None:
                self.skipTest("test window not visible (no GUI session?)")
            matches = []
            deadline = time.time() + 5
            while time.time() < deadline and len(matches) < 2:
                matches = macos_ax._find_matching_ax(hwnd, target_name="DupField", editable_only=True, timeout=3)
                time.sleep(0.2)
            self.assertGreaterEqual(len(matches), 2, "expected two real duplicate fields")
            res = macos_ax.ax_set_text(hwnd, "x", target_name="DupField")
            self.assertEqual(res.get("status"), "ambiguous", res)
        finally:
            proc.terminate()
            proc.wait(timeout=5)
            shutil.rmtree(src.parent, ignore_errors=True)




class ExportedReplayStandaloneTests(unittest.TestCase):
    """Cross-platform test: exported replay.py must run from a temp dir without desktop-agent on sys.path."""

    def test_exported_replay_runs_without_top_level_host_window(self):
        import subprocess
        import scriptgen
        with tempfile.TemporaryDirectory() as td:
            out = Path(td).resolve() / "compiled"
            rec = {
                "id": "standalone-replay-1",
                "name": "Standalone Replay",
                "steps": [{"action": "wait", "ms": 10}],
            }
            scriptgen.compile_recording(rec, str(out), title="Standalone Replay")
            replay = next(out.rglob("replay.py"))
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            proc = subprocess.run(
                [sys.executable, "-I", str(replay), "--dry-run"],
                cwd=str(replay.parent),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-500:])
            self.assertNotIn("ModuleNotFoundError", proc.stderr)


if __name__ == "__main__":
    unittest.main()
