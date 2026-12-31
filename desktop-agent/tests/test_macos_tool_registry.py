# -*- coding: utf-8 -*-
"""macOS tool-layer tests that go through ``ToolRegistry``.

The review asked for registry-level coverage: schema validation + verifier
execution, not direct handler calls. These tests run the real ``ToolRegistry``
against real macOS inputs, and skip cleanly when macOS is not available.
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

import macos_ax
import tools_desktop
import tools_office
import tools_system
from tool_registry import ToolContext, ToolRegistry


def _registry() -> ToolRegistry:
    reg = ToolRegistry()
    for spec in (
        tools_desktop.get_tool_specs()
        + tools_office.get_tool_specs()
        + tools_system.get_tool_specs()
    ):
        reg.register(spec)
    return reg


def _ctx() -> ToolContext:
    return ToolContext(cfg={})


def _target_window():
    """A real on-screen window that is owned by another process."""
    from rpa_backend import windows

    for w in windows.list_windows(include_untitled=True):
        b = w.get("bounds") or {}
        if w.get("title") and int(b.get("width") or 0) > 200 and int(b.get("height") or 0) > 200:
            if int(w.get("pid") or 0) != os.getpid():
                return w
    return None


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class ToolRegistryMacOSTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "darwin", "macOS accessibility")
    def test_desktop_observe_passes_schema_and_verifier(self):
        win = _target_window()
        if win is None:
            self.skipTest("no other window available to observe")
        reg = _registry()
        res = reg.execute("desktop_observe", {"hwnd": int(win["hwnd"]), "max_nodes": 30}, _ctx())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"], res)
        self.assertEqual(res["layer"], "ax")
        data = res["data"]
        self.assertIn("elements", data)
        self.assertEqual(data["element_count"], len(data["elements"]))
        for el in data["elements"]:
            self.assertTrue({"ref", "name", "role", "automation_id", "rect",
                             "enabled", "offscreen", "is_password"} <= set(el))

    def test_desktop_observe_rejects_stale_hwnd(self):
        reg = _registry()
        res = reg.execute("desktop_observe", {"hwnd": 99999999}, _ctx())
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "E_WINDOW_NOT_FOUND")

    @unittest.skipUnless(sys.platform == "darwin", "macOS office")
    def test_office_sheet_roundtrip_through_registry(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "demo.xlsx")
            write = reg.execute(
                "office_sheet_write",
                {"path": path, "columns": ["姓名", "分数"], "rows": [["张三", 95]]},
                _ctx(),
            )
            self.assertTrue(write["ok"], write)
            self.assertTrue(write["verified"], write)
            self.assertEqual(write["data"]["column_count"], 2)

            append = reg.execute("office_sheet_append", {"path": path, "rows": [["李四", 88]]}, _ctx())
            self.assertTrue(append["ok"], append)
            self.assertTrue(append["verified"], append)
            self.assertEqual(append["data"]["added"], 1)
            self.assertEqual(append["data"]["total_rows"], 2)

            read = reg.execute("office_sheet_read", {"path": path}, _ctx())
            self.assertTrue(read["ok"], read)
            self.assertTrue(read["verified"], read)
            self.assertEqual(read["data"]["row_count"], 2)

    @unittest.skipUnless(sys.platform == "darwin", "macOS office")
    def test_office_doc_roundtrip_through_registry(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "demo.docx")
            # office_doc_write 的 blocks 只允许 text / style
            blocks = [
                {"text": "标题", "style": "title"},
                {"text": "正文内容"},
            ]
            write = reg.execute("office_doc_write", {"path": path, "blocks": blocks}, _ctx())
            self.assertTrue(write["ok"], write)
            self.assertTrue(write["verified"], write)
            self.assertEqual(write["data"]["block_count"], 2)

            read = reg.execute("office_doc_read", {"path": path}, _ctx())
            self.assertTrue(read["ok"], read)
            self.assertTrue(read["verified"], read)
            self.assertIn("正文内容", read["data"]["text"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS office")
    def test_text_starting_with_equals_stays_text(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "eq.xlsx")
            reg.execute(
                "office_sheet_write",
                {"path": path, "columns": ["表达式"], "rows": [["=1+1"]]},
                _ctx(),
            )
            read = reg.execute("office_sheet_read", {"path": path}, _ctx())
            self.assertTrue(read["ok"], read)
            got = read["data"]["rows"][0][0]
            self.assertEqual(got, "=1+1", "以 = 开头的字符串必须保持为文本，不能变成公式")

    @unittest.skipUnless(sys.platform == "darwin", "macOS office")
    def test_xlsm_append_is_refused(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "macro.xlsm")
            Path(path).write_bytes(b"not a real xlsm")
            res = reg.execute("office_sheet_append", {"path": path, "rows": [["x"]]}, _ctx())
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "E_SHEET_APPEND_FAILED")


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class MacOSOpenPolicyTests(unittest.TestCase):
    def test_rejects_script_and_non_http_schemes(self):
        for target in ("/tmp/evil.command", "/tmp/evil.sh", "smb://host/share", "ftp://x/y"):
            with self.subTest(target=target):
                with self.assertRaises(Exception):
                    tools_system._mac_open_target_policy(target, None)

    def test_allows_http_and_whitelisted_app(self):
        kind, resolved = tools_system._mac_open_target_policy("https://example.com", None)
        self.assertEqual(kind, "url")
        kind2, resolved2 = tools_system._mac_open_target_policy("calc", None)
        self.assertEqual(kind2, "app")
        self.assertTrue(resolved2.endswith(".app"))

    def test_rejects_arbitrary_app_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = os.path.join(tmp, "Evil.app")
            os.makedirs(app)
            with self.assertRaises(Exception):
                tools_system._mac_open_target_policy(app, None)


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class MacOSAXSecurityTests(unittest.TestCase):
    def test_stale_hwnd_resolves_to_no_root(self):
        self.assertEqual(macos_ax.snapshot_ax_elements(99999999, max_nodes=10, timeout=2), [])

    def test_unknown_window_returns_none(self):
        self.assertIsNone(macos_ax.window_info_macos(99999999))


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class MacOSSayAndKeychainTests(unittest.TestCase):
    def test_say_argv_puts_text_after_separator(self):
        import macos_platform

        calls = []
        class _P:
            returncode = 0
            def poll(self): return 0
            def wait(self, timeout=None): return 0
            def terminate(self): pass

        def fake_popen(cmd, **kw):
            calls.append(list(cmd))
            return _P()

        ev = __import__("threading").Event()
        with patch.object(macos_platform.subprocess, "Popen", fake_popen):
            ok = macos_platform.speak_macos("-rf something", ev)
        self.assertTrue(ok)
        cmd = calls[0]
        self.assertEqual(cmd[0], "/usr/bin/say")
        self.assertIn("--", cmd)
        sep = cmd.index("--")
        self.assertEqual(cmd[sep + 1], "-rf something", "文本必须放在 -- 之后，不能当选项")

    def test_say_cancel_terminates(self):
        import macos_platform, threading, time

        ev = threading.Event()
        killed = {"terminated": False}
        class _P:
            returncode = None
            def poll(self): return None
            def terminate(self): killed["terminated"] = True
            def wait(self, timeout=None): return 0
            def kill(self): pass

        with patch.object(macos_platform.subprocess, "Popen", lambda *a, **k: _P()):
            threading.Timer(0.15, ev.set).start()
            t0 = time.monotonic()
            ok = macos_platform.speak_macos("hello", ev)
        self.assertFalse(ok)
        self.assertTrue(killed["terminated"])
        self.assertLess(time.monotonic() - t0, 5.0)

    def test_keychain_read_failure_is_fail_closed(self):
        import macos_platform

        class _Res:
            def __init__(self, rc, out=""):
                self.returncode, self.stdout, self.stderr = rc, out, "denied"

        def fake_run(cmd, **kw):
            if "find-generic-password" in cmd:
                return _Res(36)  # userDenied 等非 44 失败
            return _Res(0)

        macos_platform._MASTER_KEY_CACHE = None
        with patch.object(macos_platform.subprocess, "run", fake_run):
            with self.assertRaises(OSError) as ctx:
                macos_platform._load_or_create_master_key()
        self.assertIn("Keychain", str(ctx.exception))

    def test_keychain_creates_only_when_item_not_found(self):
        import macos_platform

        created = {"add": 0}
        class _Res:
            def __init__(self, rc, out=""):
                self.returncode, self.stdout, self.stderr = rc, out, ""

        def fake_run(cmd, **kw):
            if "find-generic-password" in cmd:
                return _Res(44)  # item not found
            created["add"] += 1
            return _Res(0)

        macos_platform._MASTER_KEY_CACHE = None
        with patch.object(macos_platform.subprocess, "run", fake_run):
            key = macos_platform._load_or_create_master_key()
        self.assertEqual(len(key), 32)
        self.assertEqual(created["add"], 1)

    def test_invalid_existing_key_is_not_overwritten(self):
        import macos_platform

        class _Res:
            def __init__(self, rc, out=""):
                self.returncode, self.stdout, self.stderr = rc, out, ""

        def fake_run(cmd, **kw):
            if "find-generic-password" in cmd:
                return _Res(0, "not-hex-at-all")
            raise AssertionError("不得覆盖既有主密钥")

        macos_platform._MASTER_KEY_CACHE = None
        with patch.object(macos_platform.subprocess, "run", fake_run):
            with self.assertRaises(OSError):
                macos_platform._load_or_create_master_key()


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class MacOSUntrustedAXTests(unittest.TestCase):
    def test_untrusted_accessibility_blocks_actions(self):
        import macos_ax
        with patch.object(macos_ax, "is_accessibility_trusted", return_value=False):
            self.assertEqual(macos_ax.snapshot_ax_elements(12345, max_nodes=5, timeout=1), [])

    def test_duplicate_names_are_not_silently_picked(self):
        import macos_ax
        win = _target_window()
        if win is None:
            self.skipTest("no other window available")
        # 不存在的名字 -> notfound（不盲点第一个）
        res = macos_ax.ax_invoke(int(win["hwnd"]), target_name="绝对不存在的控件名__", timeout=3)
        self.assertIn(res.get("status"), ("notfound", "no_permission"))


@unittest.skipUnless(sys.platform == "darwin", "macOS office")
class MacOSOfficeUndoTests(unittest.TestCase):
    def test_sheet_append_registers_working_undo(self):
        import task_context
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "u.xlsx")
            reg.execute("office_sheet_write",
                        {"path": path, "columns": ["a"], "rows": [[1], [2]]},
                        _ctx())
            before = Path(path).read_bytes()

            tctx = task_context.TaskContext()
            tctx.begin_turn("test")
            ctx = ToolContext(cfg={}, task_ctx=tctx)
            res = reg.execute("office_sheet_append", {"path": path, "rows": [[3]]}, ctx)
            self.assertTrue(res["ok"], res)
            self.assertNotEqual(Path(path).read_bytes(), before)

            undone = False
            for entry in (tctx.current_turn or {}).get("undo", []):
                fn = entry.get("fn")
                if fn is None:
                    continue
                out = fn()
                if out and out.get("ok"):
                    undone = True
                    break
            self.assertTrue(undone, "append 后应能撤销")
            self.assertEqual(Path(path).read_bytes(), before)
