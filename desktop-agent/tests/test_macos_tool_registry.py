# -*- coding: utf-8 -*-
"""macOS tool-layer tests that go through ``ToolRegistry``.

The review asked for registry-level coverage: schema validation + verifier
execution, not direct handler calls. These tests run the real ``ToolRegistry``
against a fake desktop (see macos_fakes), or the real one when opted in, and
skip cleanly when macOS / PyObjC is not available (e.g. on Windows).

IMPORTANT: no macOS-only module is imported at module import time so that
``python -m unittest discover`` on Windows can import this file and cleanly
skip every test.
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
for _p in (str(ROOT), str(SRC_PYTHON), str(ROOT / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from macos_fakes import FRONT_HWND, LIVE_GUI, use_fake_desktop  # noqa: E402

IS_MACOS = sys.platform == "darwin"


def _has_pyobjc() -> bool:
    if not IS_MACOS:
        return False
    try:
        import Quartz  # noqa: F401
        import ApplicationServices  # noqa: F401
        return True
    except Exception:
        return False


MACOS_READY = _has_pyobjc()


def _registry():
    import tools_desktop
    import tools_office
    import tools_system
    from tool_registry import ToolRegistry

    reg = ToolRegistry()
    for spec in (
        tools_desktop.get_tool_specs()
        + tools_office.get_tool_specs()
        + tools_system.get_tool_specs()
    ):
        reg.register(spec)
    return reg


def _ctx():
    from tool_registry import ToolContext
    return ToolContext(cfg={})


def _target_window():
    """A real on-screen, external, non-minimized window owned by another process."""
    if not MACOS_READY:
        return None
    from rpa_backend import windows
    import tools_system as ts

    for w in windows.list_windows(include_untitled=True):
        b = w.get("bounds") or {}
        if w.get("title") and int(b.get("width") or 0) > 200 and int(b.get("height") or 0) > 200:
            if int(w.get("pid") or 0) != os.getpid():
                info = ts._window_info(int(w["hwnd"]))
                if info and not info.get("minimized") and ts._external(info):
                    return w
    return None


@unittest.skipUnless(MACOS_READY, "macOS + PyObjC only")
class ToolRegistryMacOSTests(unittest.TestCase):
    def setUp(self):
        use_fake_desktop(self)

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

    def test_window_list_passes_schema_and_verifier(self):
        reg = _registry()
        res = reg.execute("window_list", {"max_results": 20}, _ctx())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["verified"], res)
        data = res["data"]
        self.assertEqual(data["count"], len(data["windows"]))
        self.assertIsInstance(data["foreground_hwnd"], int)
        if not LIVE_GUI:
            self.assertEqual(data["foreground_hwnd"], FRONT_HWND)
            self.assertEqual([w["hwnd"] for w in data["windows"] if w["active"]], [FRONT_HWND])

    def test_window_focus_rejects_stale_hwnd(self):
        reg = _registry()
        res = reg.execute("window_focus", {"hwnd": 99999999}, _ctx())
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "E_WINDOW_NOT_FOUND")

    @unittest.skipUnless(LIVE_GUI, "set DICTASCRIPT_LIVE_GUI_TESTS=1 to move a real window")
    def test_window_arrange_with_hwnd_list_verifies_or_reports_failure(self):
        win = _target_window()
        if win is None:
            self.skipTest("no other window available to arrange")
        reg = _registry()
        res = reg.execute(
            "window_arrange", {"layout": "grid", "hwnds": [int(win["hwnd"])]}, _ctx()
        )
        # Either it arranged the window (and verified the new frame) or the
        # window refused AX resize (E_ARRANGE_FAILED, no silent success).
        self.assertIn(res.get("error_code"), (None, "E_ARRANGE_FAILED"), res)
        if res["ok"]:
            self.assertTrue(res["verified"], res)
            self.assertEqual(res["data"]["count"], len(res["data"]["arranged"]))
        else:
            self.assertFalse(bool(res.get("verified")))

    def test_app_open_schema_accepts_and_verifier_runs(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "note.txt")
            Path(target).write_text("hello", encoding="utf-8")
            import tools_system as _ts
            with patch("macos_platform.open_target", return_value=True), \
                    patch.object(_ts, "_top_windows", return_value=[]):
                res = reg.execute("app_open", {"target": target, "wait_window_ms": 0}, _ctx())
            self.assertTrue(res["ok"], res)
            # The output schema accepted the macOS data payload.
            self.assertEqual(res["data"]["target"], target)
            self.assertNotIn("platform", res["data"])
            self.assertIn("window_hwnd", res["data"])
            self.assertIn("opened_request_sent", res["data"])
            # No window appeared (fake open_target): verifier must report unverified.
            self.assertFalse(res["verified"])
            self.assertEqual(res["error_code"], "E_VERIFY_FAILED", res)

    def test_app_open_rejects_terminal_and_app_bundles(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("Evil.app", "Evil2.APP"):
                app = os.path.join(tmp, name)
                os.makedirs(app, exist_ok=True)
                res = reg.execute("app_open", {"target": app}, _ctx())
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["error_code"], "E_OPEN_POLICY", res)
            # .app/Contents/MacOS executable is refused too.
            bundle = os.path.join(tmp, "Fake.app", "Contents", "MacOS")
            os.makedirs(bundle)
            exe = os.path.join(bundle, "Fake")
            Path(exe).write_text("#!/bin/sh\n", encoding="utf-8")
            res = reg.execute("app_open", {"target": exe}, _ctx())
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["error_code"], "E_OPEN_POLICY", res)
            # Symlink to a .app resolves to .app and is refused.
            link = os.path.join(tmp, "link.app")
            os.symlink(os.path.join(tmp, "Evil.app"), link)
            res = reg.execute("app_open", {"target": link}, _ctx())
            self.assertFalse(res["ok"], res)
            self.assertEqual(res["error_code"], "E_OPEN_POLICY", res)
        # Terminal.app is no longer whitelisted.
        res = reg.execute("app_open", {"target": "/System/Applications/Utilities/Terminal.app"}, _ctx())
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["error_code"], "E_OPEN_POLICY", res)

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
            # total_rows = physical last row including header (1 header + 1 data + 1 appended)
            self.assertEqual(append["data"]["total_rows"], 3)

            read = reg.execute("office_sheet_read", {"path": path}, _ctx())
            self.assertTrue(read["ok"], read)
            self.assertTrue(read["verified"], read)
            self.assertEqual(read["data"]["row_count"], 2)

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

    def test_apostrophe_equals_string_roundtrips_verbatim(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "eq2.xlsx")
            reg.execute(
                "office_sheet_write",
                {"path": path, "columns": ["表达式"], "rows": [["'=1+1"]]},
                _ctx(),
            )
            read = reg.execute("office_sheet_read", {"path": path}, _ctx())
            self.assertTrue(read["ok"], read)
            self.assertTrue(read["verified"], read)
            self.assertEqual(read["data"]["rows"][0][0], "'=1+1")

    def test_xlsm_append_is_refused(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "macro.xlsm")
            Path(path).write_bytes(b"not a real xlsm")
            res = reg.execute("office_sheet_append", {"path": path, "rows": [["x"]]}, _ctx())
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "E_SHEET_APPEND_FAILED")

    def test_xlsm_xltm_xlam_are_refused_before_load(self):
        import macos_office
        with tempfile.TemporaryDirectory() as tmp:
            for ext in (".xlsm", ".xltm", ".xlam"):
                p = os.path.join(tmp, "macro" + ext)
                Path(p).write_bytes(b"not real")
                with self.assertRaises(ValueError):
                    macos_office.sheet_append(p, [["x"]])

    def test_uia_verifiers_reject_missing_window(self):
        reg = _registry()
        # uia_invoke / uia_set_text on an unknown hwnd must fail cleanly via
        # tool error (not an exception) — verifier paths also exist.
        import tools_desktop
        inv = reg.execute("uia_invoke", {"hwnd": 99999999, "target_name": "X"}, _ctx())
        self.assertFalse(inv["ok"], inv)
        stx = reg.execute("uia_set_text", {"hwnd": 99999999, "target_name": "X", "text": "a"}, _ctx())
        self.assertFalse(stx["ok"], stx)
        # Verifier callables must be directly callable and return a dict report.
        v = tools_desktop._verify_uia_set_text(
            {"hwnd": 99999999, "text": "a"}, {"data": {"hwnd": 99999999}}, None
        )
        self.assertIn("verified", v)
        self.assertFalse(v["verified"])
        v2 = tools_desktop._verify_uia_invoke(
            {"hwnd": 99999999}, {"data": {"hwnd": 99999999}}, None
        )
        self.assertIn("verified", v2)

    def test_uia_set_text_schema_accepts_optional_index(self):
        reg = _registry()
        spec = reg.get("uia_set_text")
        props = (spec.parameters or {}).get("properties") or {}
        self.assertIn("index", props)
        s2 = reg.get("uia_invoke")
        self.assertIn("index", (s2.parameters or {}).get("properties") or {})

    def test_uia_ambiguous_returns_e_ambiguous_via_handler(self):
        """Duplicate AX matches without explicit index must yield E_AMBIGUOUS."""
        import macos_ax
        import tools_desktop
        dup = [{"name": "Same", "role": "ButtonControl", "ax_role": "AXButton",
                "rect": [0, 0, 20, 20], "_ax_elem": None, "is_password": False},
               {"name": "Same", "role": "ButtonControl", "ax_role": "AXButton",
                "rect": [30, 0, 50, 20], "_ax_elem": None, "is_password": False}]
        class _Ctx:
            task_ctx = None
            def check(self): pass
        with patch.object(macos_ax, "is_accessibility_trusted", return_value=True), \
                patch.object(macos_ax, "_find_matching_ax", return_value=dup), \
                patch.object(tools_desktop, "_resolve_target_hwnd",
                             return_value=(1, True, None)):
            r1 = tools_desktop._uia_invoke({"hwnd": 1, "target_name": "Same"}, _Ctx())
            r2 = tools_desktop._uia_set_text({"hwnd": 1, "target_name": "Same", "text": "x"}, _Ctx())
        self.assertFalse(r1["ok"], r1)
        self.assertEqual(r1["error_code"], "E_AMBIGUOUS", r1)
        self.assertFalse(r2["ok"], r2)
        self.assertEqual(r2["error_code"], "E_AMBIGUOUS", r2)


@unittest.skipUnless(IS_MACOS, "macOS only")
class MacOSOpenPolicyTests(unittest.TestCase):
    def _tool(self):
        import tools_system
        return tools_system

    def test_rejects_script_and_non_http_schemes(self):
        ts = self._tool()
        for target in ("/tmp/evil.command", "/tmp/evil.sh", "smb://host/share", "ftp://x/y"):
            with self.subTest(target=target):
                with self.assertRaises(Exception):
                    ts._mac_open_target_policy(target, None)

    def test_allows_http_and_whitelisted_app(self):
        ts = self._tool()
        kind, resolved = ts._mac_open_target_policy("https://example.com", None)
        self.assertEqual(kind, "url")
        kind2, resolved2 = ts._mac_open_target_policy("calc", None)
        self.assertEqual(kind2, "app")
        self.assertTrue(resolved2.endswith(".app"))

    def test_rejects_arbitrary_app_bundle_and_case_variants(self):
        ts = self._tool()
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("Evil.app", "Evil2.APP"):
                app = os.path.join(tmp, name)
                os.makedirs(app, exist_ok=True)
                with self.assertRaises(Exception):
                    ts._mac_open_target_policy(app, None)
            exe = os.path.join(tmp, "X.app", "Contents", "MacOS", "X")
            os.makedirs(os.path.dirname(exe))
            Path(exe).write_text("#!/bin/sh\n")
            with self.assertRaises(Exception):
                ts._mac_open_target_policy(exe, None)
            link = os.path.join(tmp, "sym.app")
            os.symlink(os.path.join(tmp, "Evil.app"), link)
            with self.assertRaises(Exception):
                ts._mac_open_target_policy(link, None)

    def test_terminal_not_whitelisted(self):
        ts = self._tool()
        self.assertNotIn("/System/Applications/Utilities/Terminal.app", ts._MAC_ALLOWED_APPS)
        with self.assertRaises(Exception):
            ts._mac_open_target_policy("/System/Applications/Utilities/Terminal.app", None)


@unittest.skipUnless(IS_MACOS, "macOS only")
class MacOSAXSecurityTests(unittest.TestCase):
    def setUp(self):
        use_fake_desktop(self)

    def test_stale_hwnd_resolves_to_no_root(self):
        import macos_ax
        self.assertEqual(macos_ax.snapshot_ax_elements(99999999, max_nodes=10, timeout=2), [])

    def test_unknown_window_returns_none(self):
        import macos_ax
        self.assertIsNone(macos_ax.window_info_macos(99999999))

    def test_alive_hwnd_without_unique_title_match_never_falls_back(self):
        import macos_ax
        # An alive hwnd whose CGWindow row has a title that matches no AXWindow
        # must fail-closed (root None), never fall back to the focused/first window.
        fake_info = {"hwnd": 777, "pid": 4242, "title": "≈莫名其妙的标题",
                     "proc": "X", "rect": [0, 0, 500, 400]}
        fake_wins = [{"AXTitle": "Other Window"}]
        with patch.object(macos_ax, "window_info_macos", return_value=fake_info), \
                patch.object(macos_ax, "_ax_windows_for_pid", return_value=fake_wins), \
                patch.object(macos_ax, "_ax_attr", side_effect=lambda e, a: e.get(a) if isinstance(e, dict) else None), \
                patch.object(macos_ax, "_ax_rect", return_value=[0, 0, 500, 400]):
            root, pid = macos_ax._ax_root_for_window(777)
        self.assertIsNone(root)
        self.assertEqual(pid, 0)


@unittest.skipUnless(IS_MACOS, "macOS only")
class MacOSSayAndKeychainTests(unittest.TestCase):
    def setUp(self):
        # Keychain tests must exercise the real Security.framework path, not
        # the in-memory test backend used by build_macos.sh.
        self._env_patch = patch.dict(os.environ, {}, clear=False)
        self._env_patch.start()
        os.environ.pop("DICTASCRIPT_KEYCHAIN_BACKEND", None)

    def tearDown(self):
        try:
            self._env_patch.stop()
        except Exception:
            pass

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
        # Simulate SecItemCopyMatching returning a non-not-found error.
        with patch.object(macos_platform, "_keychain_lookup_key",
                          side_effect=OSError("macOS Keychain 读取失败 (-128 / errSecUserCanceled)")):
            macos_platform._MASTER_KEY_CACHE = None
            with self.assertRaises(OSError) as ctx:
                macos_platform._load_or_create_master_key()
        self.assertIn("Keychain", str(ctx.exception))

    def test_keychain_creates_only_when_item_not_found_and_reads_back(self):
        import macos_platform
        svc = "DictaScript.Test.Service"
        acct = "dictascript-test"
        created = {"add": 0}
        store = {}
        sec = macos_platform._keychain_security_api()[0]

        def fake_add(item, out):
            created["add"] += 1
            store[(str(item.get(sec.kSecAttrService)), str(item.get(sec.kSecAttrAccount)))] = bytes(item.get(sec.kSecValueData))
            return (0, None)

        def fake_copy(query, out):
            key = (str(query.get(sec.kSecAttrService)), str(query.get(sec.kSecAttrAccount)))
            if key not in store:
                return (macos_platform._sec_error_names()["errSecItemNotFound"], None)
            return (0, store[key])

        orig_svc = macos_platform.KEYCHAIN_SERVICE
        orig_acct = macos_platform._keychain_account
        macos_platform.KEYCHAIN_SERVICE = svc
        macos_platform._keychain_account = lambda: acct
        macos_platform._MASTER_KEY_CACHE = None
        try:
            with patch.object(sec, "SecItemAdd", side_effect=fake_add), \
                    patch.object(sec, "SecItemCopyMatching", side_effect=fake_copy):
                key = macos_platform._load_or_create_master_key()
                self.assertEqual(len(key), 32)
                self.assertEqual(created["add"], 1)
                # Re-reading the same stored key must not create another item.
                macos_platform._MASTER_KEY_CACHE = None
                key2 = macos_platform._load_or_create_master_key()
                self.assertEqual(key, key2)
                self.assertEqual(created["add"], 1)
        finally:
            macos_platform.KEYCHAIN_SERVICE = orig_svc
            macos_platform._keychain_account = orig_acct
            macos_platform._MASTER_KEY_CACHE = None

    def test_keychain_mismatch_on_readback_fails_and_cleans_up(self):
        import macos_platform
        svc = "DictaScript.Test.Service2"
        acct = "dictascript-test2"
        sec = macos_platform._keychain_security_api()[0]
        deleted = {"count": 0}
        state = {"seq": 0}

        def fake_add(item, out):
            return (0, None)

        def fake_copy(query, out):
            state["seq"] += 1
            if state["seq"] == 1:
                return (macos_platform._sec_error_names()["errSecItemNotFound"], None)
            # Return a different key on readback -> mismatch.
            return (0, b"00" * 32)

        def fake_delete(mod, service, account):
            # _keychain_delete_key is called to clean up the mismatched item.
            deleted["count"] += 1

        orig_svc = macos_platform.KEYCHAIN_SERVICE
        orig_acct = macos_platform._keychain_account
        macos_platform.KEYCHAIN_SERVICE = svc
        macos_platform._keychain_account = lambda: acct
        macos_platform._MASTER_KEY_CACHE = None
        try:
            with patch.object(sec, "SecItemAdd", side_effect=fake_add), \
                    patch.object(sec, "SecItemCopyMatching", side_effect=fake_copy), \
                    patch.object(macos_platform, "_keychain_delete_key", side_effect=fake_delete):
                with self.assertRaises(OSError):
                    macos_platform._load_or_create_master_key()
            self.assertGreaterEqual(deleted["count"], 1)
        finally:
            macos_platform.KEYCHAIN_SERVICE = orig_svc
            macos_platform._keychain_account = orig_acct
            macos_platform._MASTER_KEY_CACHE = None

    def test_invalid_existing_key_is_not_overwritten(self):
        import macos_platform
        with patch.object(macos_platform, "_keychain_lookup_key", return_value=b"not-hex-at-all"), \
                patch.object(macos_platform, "_keychain_store_key", side_effect=AssertionError("不得覆盖既有主密钥")):
            macos_platform._MASTER_KEY_CACHE = None
            with self.assertRaises(OSError):
                macos_platform._load_or_create_master_key()

    @unittest.skipUnless(LIVE_GUI, "set DICTASCRIPT_LIVE_GUI_TESTS=1 to use the login Keychain")
    def test_real_keychain_roundtrip(self):
        """Real Security.framework creation + readback (uses a throwaway service name)."""
        import macos_platform
        try:
            import Security
        except Exception:
            self.skipTest("Security framework unavailable")
        svc = f"DictaScript.Test.{os.getpid()}"
        acct = f"dictascript-test-{os.getpid()}"
        orig_svc = macos_platform.KEYCHAIN_SERVICE
        orig_acct = macos_platform._keychain_account
        macos_platform.KEYCHAIN_SERVICE = svc
        macos_platform._keychain_account = lambda: acct
        macos_platform._MASTER_KEY_CACHE = None
        try:
            Security.SecItemDelete({
                Security.kSecClass: Security.kSecClassGenericPassword,
                Security.kSecAttrService: svc,
                Security.kSecAttrAccount: acct,
            })
            k1 = macos_platform._load_or_create_master_key()
            self.assertEqual(len(k1), 32)
            macos_platform._MASTER_KEY_CACHE = None
            k2 = macos_platform._load_or_create_master_key()
            self.assertEqual(k1, k2)
        finally:
            macos_platform.KEYCHAIN_SERVICE = orig_svc
            macos_platform._keychain_account = orig_acct
            macos_platform._MASTER_KEY_CACHE = None
            Security.SecItemDelete({
                Security.kSecClass: Security.kSecClassGenericPassword,
                Security.kSecAttrService: svc,
                Security.kSecAttrAccount: acct,
            })


@unittest.skipUnless(IS_MACOS, "macOS only")
class MacOSUntrustedAXTests(unittest.TestCase):
    def setUp(self):
        use_fake_desktop(self)

    def test_untrusted_accessibility_blocks_actions(self):
        import macos_ax
        with patch.object(macos_ax, "is_accessibility_trusted", return_value=False):
            self.assertEqual(macos_ax.snapshot_ax_elements(12345, max_nodes=5, timeout=1), [])

    def test_duplicate_names_are_not_silently_picked(self):
        import macos_ax
        # Synthetic duplicate controls: without an explicit index, both
        # ax_invoke and ax_set_text must return status 'ambiguous'.
        dup = [
            {"name": "Same", "role": "ButtonControl", "ax_role": "AXButton",
             "rect": [0, 0, 20, 20], "_ax_elem": None, "is_password": False},
            {"name": "Same", "role": "ButtonControl", "ax_role": "AXButton",
             "rect": [30, 0, 50, 20], "_ax_elem": None, "is_password": False},
        ]
        with patch.object(macos_ax, "is_accessibility_trusted", return_value=True), \
                patch.object(macos_ax, "_find_matching_ax", return_value=dup):
            r1 = macos_ax.ax_invoke(1, target_name="Same")
            r2 = macos_ax.ax_set_text(1, "x", target_name="Same")
        self.assertEqual(r1.get("status"), "ambiguous", r1)
        self.assertEqual(r2.get("status"), "ambiguous", r2)
        self.assertEqual(r1.get("count"), 2)
        # A nonexistent name still reports notfound (never blind-clicks the first).
        if _has_pyobjc():
            win = _target_window()
            if win is not None:
                res = macos_ax.ax_invoke(int(win["hwnd"]), target_name="绝对不存在的控件名__", timeout=3)
                self.assertIn(res.get("status"), ("notfound", "no_permission"))


@unittest.skipUnless(MACOS_READY, "macOS office only")
class MacOSOfficeUndoTests(unittest.TestCase):
    def test_sheet_append_registers_working_undo(self):
        import task_context
        from tool_registry import ToolContext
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

    def test_sheet_append_verifier_compares_tail_values(self):
        reg = _registry()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "v.xlsx")
            reg.execute("office_sheet_write",
                        {"path": path, "columns": ["a", "b"], "rows": [[1, "x"]]}, _ctx())
            res = reg.execute("office_sheet_append", {"path": path, "rows": [[2, "y"]]}, _ctx())
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["verified"], res)
            self.assertEqual(res["data"]["total_rows"], 3)

    def test_protected_roots_and_symlink_enforced(self):
        import tools_office
        for p in ("/etc/hosts", "/private/etc/hosts", "/System/x.xlsx", "/Library/x.xlsx",
                  "/var/db/x.xlsx"):
            with self.assertRaises(tools_office.ToolError):
                tools_office._check_path(p, must_exist=False, for_write=True, suffix=".xlsx")
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "ok.xlsx")
            link = os.path.join(tmp, "evil.xlsx")
            os.symlink("/etc/hosts", link)
            with self.assertRaises(tools_office.ToolError):
                tools_office._check_path(link, must_exist=False, for_write=True, suffix=".xlsx")
            self.assertEqual(tools_office._check_path(target, must_exist=False, for_write=True, suffix=".xlsx"), target)


@unittest.skipUnless(IS_MACOS, "macOS only")
class MacOSActionsRuntimeBranchTests(unittest.TestCase):
    """Exercise the macOS branches of actions._semantic_action and
    script_runtime.Player._mac_control with mocked UIA backends."""

    def setUp(self):
        use_fake_desktop(self)

    class _FakeUia:
        def __init__(self, res):
            self.res = res
            self.calls = []
            self.win = type("W", (), {"_window_pid": staticmethod(lambda hwnd: 4242)})()

        def _use_mac_ax(self):
            return True

        def set_value(self, desc, text, activate=False):
            self.calls.append(("set_value", desc, text))
            return dict(self.res)

        def focus(self, desc, activate=False):
            self.calls.append(("focus", desc))
            return {"ok": True}

        def pattern_action(self, desc, method, activate=False):
            self.calls.append(("pattern_action", method))
            return dict(self.res)

    def test_actions_semantic_action_settext_uses_value_matched(self):
        import actions
        uia = self._FakeUia({"ok": True, "value_matched": True})
        action = {"action": "settext", "text": "hello",
                  "element": {"window": {"hwnd": 7, "pid": 4242}, "path": []}}
        with patch("actions.host_window.external", return_value=True):
            out = actions._semantic_action(uia, action, None)
        self.assertTrue(out["ok"])
        self.assertTrue(out["verified"])
        self.assertEqual(out["method"], "value")
        # value_matched false => unverified + E_UIA_UNCONFIRMED
        uia2 = self._FakeUia({"ok": True, "value_matched": False})
        with patch("actions.host_window.external", return_value=True):
            out2 = actions._semantic_action(uia2, action, None)
        self.assertFalse(out2["verified"])
        self.assertEqual(out2.get("error_code"), "E_UIA_UNCONFIRMED")

    def test_actions_semantic_action_rejects_stale_or_self_window(self):
        import actions
        uia = self._FakeUia({"ok": True, "value_matched": True})
        action = {"action": "settext", "text": "x",
                  "element": {"window": {"hwnd": 7, "pid": 4242}, "path": []}}
        with patch("actions.host_window.external", return_value=False):
            out = actions._semantic_action(uia, action, None)
        self.assertFalse(out["ok"])
        self.assertEqual(out.get("error_code"), "E_SELF_WINDOW")
        self.assertEqual(uia.calls, [])
        # Raising external check must not be swallowed as success.
        with patch("actions.host_window.external", side_effect=RuntimeError("boom")):
            out2 = actions._semantic_action(uia, action, None)
        self.assertFalse(out2["ok"])

    def test_actions_semantic_action_invoke(self):
        import actions
        uia = self._FakeUia({"ok": True})
        action = {"action": "invoke", "method": "invoke",
                  "element": {"window": {"hwnd": 7, "pid": 4242}, "path": []}}
        with patch("actions.host_window.external", return_value=True):
            out = actions._semantic_action(uia, action, None)
        self.assertTrue(out["ok"])
        self.assertEqual(out["method"], "invoke")
        # invoke can't be independently verified -> verified False (not faked)
        self.assertFalse(out["verified"])

    def test_script_runtime_mac_control_settext_and_press(self):
        import script_runtime
        pl = script_runtime.Player.__new__(script_runtime.Player)
        pl.stop = lambda: False
        pl.check_target = None
        pl.expected = None
        pl.identity = (7, 4242, "notepad")

        # R5-5 守卫会重新核对前台窗口与目标控件；这里提供与 identity 一致的
        # 外部前台窗口和一个普通可用控件，原有断言保持不变。
        class _FakeWindows:
            def active_window(self):
                return {"hwnd": 7, "pid": 4242}

            def _window_pid(self, hwnd):
                return 4242

        from rpa_backend import macos_ax as _max
        _fake_info = {"processId": 4242, "enabled": True, "offscreen": False,
                      "isPassword": False, "name": "Edit", "automationId": ""}
        _guard_patches = [
            patch.object(script_runtime, "_trusted_app", return_value="notepad"),
            patch.object(_max, "_resolve_element", return_value=(object(), None, {"hwnd": 7, "pid": 4242})),
            patch.object(_max, "_ax_info", return_value=dict(_fake_info)),
        ]
        for _gp in _guard_patches:
            _gp.start()
        self.addCleanup(lambda: [_gp.stop() for _gp in _guard_patches])
        _fw = _FakeWindows()

        # settext: ok + value_matched True passes
        uia = self._FakeUia({"ok": True, "value_matched": True})
        step = {"action": "settext", "target": {"path": [{"controlType": "Edit", "name": "Edit",
                                                           "automationId": ""}]}}
        pl._mac_control(step, "hi", _fw, uia)
        self.assertEqual(uia.calls[0][0], "set_value")

        # settext value_matched False -> Refused (never silent success)
        uia2 = self._FakeUia({"ok": True, "value_matched": False})
        with self.assertRaises(script_runtime.Refused):
            pl._mac_control(step, "hi", _fw, uia2)

        # press -> pattern_action invoke
        uia3 = self._FakeUia({"ok": True})
        pl._mac_control({"action": "press", "target": {}}, "", _fw, uia3)
        self.assertEqual(uia3.calls[0][0], "pattern_action")
        self.assertEqual(uia3.calls[0][1], "invoke")

        # press refused -> Refused
        uia4 = self._FakeUia({"ok": False})
        with self.assertRaises(script_runtime.Refused):
            pl._mac_control({"action": "press", "target": {}}, "", _fw, uia4)


if __name__ == "__main__":
    unittest.main()
