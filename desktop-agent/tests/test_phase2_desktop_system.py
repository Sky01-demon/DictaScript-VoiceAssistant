"""Real isolated Phase-2 desktop/system tests. No user process focus/input interference."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "desktop-agent"), str(ROOT / "src-python")]

from PIL import Image, ImageDraw, ImageFont

import host_window
import local_ocr
import task_context as task_context_mod
import tool_registry as tr
import tools_desktop
import tools_system

_u32 = ct.WinDLL("user32", use_last_error=True)
_k32 = ct.WinDLL("kernel32", use_last_error=True)


class _POINT(ct.Structure):
    _fields_ = [("x", wt.LONG), ("y", wt.LONG)]


class _MSG(ct.Structure):
    _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM),
                ("lParam", wt.LPARAM), ("time", wt.DWORD), ("pt", _POINT)]


_WNDPROC = ct.WINFUNCTYPE(ct.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class _WCX(ct.Structure):
    _fields_ = [
        ("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ct.c_int), ("cbWndExtra", ct.c_int), ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON), ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR), ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HICON),
    ]


_u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ct.c_int, ct.c_int,
                                ct.c_int, ct.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
_u32.CreateWindowExW.restype = wt.HWND
_u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_u32.DefWindowProcW.restype = ct.c_ssize_t
_u32.RegisterClassExW.argtypes = [ct.POINTER(_WCX)]
_u32.RegisterClassExW.restype = wt.ATOM
_u32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
_u32.UnregisterClassW.restype = wt.BOOL
_u32.DestroyWindow.argtypes = [wt.HWND]
_u32.DestroyWindow.restype = wt.BOOL
_u32.ShowWindow.argtypes = [wt.HWND, ct.c_int]
_u32.ShowWindow.restype = wt.BOOL
_u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT]
_u32.SetWindowPos.restype = wt.BOOL
_u32.GetWindowLongW.argtypes = [wt.HWND, ct.c_int]
_u32.GetWindowLongW.restype = ct.c_long
_u32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
_u32.SetWindowTextW.restype = wt.BOOL
_u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
_u32.GetWindowTextW.restype = ct.c_int
_u32.PeekMessageW.argtypes = [ct.POINTER(_MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
_u32.PeekMessageW.restype = wt.BOOL
_u32.TranslateMessage.argtypes = [ct.POINTER(_MSG)]
_u32.DispatchMessageW.argtypes = [ct.POINTER(_MSG)]
_u32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, wt.LPVOID, wt.UINT]
_u32.SystemParametersInfoW.restype = wt.BOOL
_k32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
_k32.GetModuleHandleW.restype = wt.HINSTANCE


def _pump_once() -> None:
    msg = _MSG()
    while _u32.PeekMessageW(ct.byref(msg), None, 0, 0, 1):  # PM_REMOVE
        _u32.TranslateMessage(ct.byref(msg))
        _u32.DispatchMessageW(ct.byref(msg))


def _pump_for(seconds: float) -> None:
    end = time.monotonic() + seconds
    while True:
        _pump_once()
        if time.monotonic() >= end:
            break
        time.sleep(0.01)


def _win_text(hwnd: int) -> str:
    buf = ct.create_unicode_buffer(1024)
    _u32.GetWindowTextW(int(hwnd), buf, 1024)
    return buf.value


class _NativeTestWindow:
    """WS_EX_NOACTIVATE test window with native EDIT (ValuePattern) and BUTTON (Invoke)."""

    def __init__(self):
        self.top = 0
        self.edit = 0
        self.pw_edit = 0
        self.label = 0
        self.alpha = 0
        self.dup_clicks = 0
        self.password_initial = "InitPass-Secret-99"
        self.class_name = f"DictaP2TestWnd{int(time.time() * 1000) % 100000000}{id(self) % 9973}"
        self.hinst = _k32.GetModuleHandleW(None)

        def _wp(hwnd, msg, wp, lp):
            if msg == 0x0111:  # WM_COMMAND
                cid = int(wp) & 0xFFFF
                code = (int(wp) >> 16) & 0xFFFF
                if code == 0 and cid == 301:
                    self.label_text_set("AlphaClicked")
                    _u32.SetWindowTextW(self.top, "P2AlphaClicked")
                    return 0
                if code == 0 and cid == 302:
                    self.label_text_set("BetaClicked")
                    return 0
                if code == 0 and cid in (303, 304):
                    self.dup_clicks += 1
                    self.label_text_set("DupClicked")
                    return 0
            return _u32.DefWindowProcW(hwnd, msg, wp, lp)

        self._wp = _wp
        self._cb = _WNDPROC(_wp)  # Keep callback alive for the whole window lifetime.

    def label_text_set(self, text: str) -> None:
        if self.label:
            _u32.SetWindowTextW(self.label, text)

    def create(self) -> None:
        wc = _WCX()
        wc.cbSize = ct.sizeof(_WCX)
        wc.lpfnWndProc = self._cb
        wc.hInstance = self.hinst
        wc.lpszClassName = self.class_name
        self._wc_ref = wc
        atom = _u32.RegisterClassExW(ct.byref(wc))
        if not atom:
            raise RuntimeError("RegisterClassExW failed")

        wr = tools_system._RECT()
        _u32.SystemParametersInfoW(48, 0, ct.byref(wr), 0)  # SPI_GETWORKAREA
        x = int(wr.left) + 20
        y = max(int(wr.top) + 20, int(wr.bottom) - 340)
        w, h = 560, 300
        ex_noactivate = 0x08000000
        self.top = int(_u32.CreateWindowExW(ex_noactivate | 0x80, self.class_name, "P2IsolatedNative",
                                           0x00C80000, x, y, w, h, None, None, self.hinst, None) or 0)
        if not self.top:
            raise RuntimeError("CreateWindowExW top failed")
        child_vis = 0x40000000 | 0x10000000  # WS_CHILD | WS_VISIBLE
        self.edit = int(_u32.CreateWindowExW(0, "EDIT", "", child_vis | 0x00800000, 20, 30, 340, 28,
                                            self.top, wt.HMENU(201), self.hinst, None) or 0)
        self.pw_edit = int(_u32.CreateWindowExW(0, "EDIT", "", child_vis | 0x00800000 | 0x20, 20, 68, 340, 28,
                                               self.top, wt.HMENU(202), self.hinst, None) or 0)
        _u32.SetWindowTextW(self.pw_edit, self.password_initial)
        self.alpha = int(_u32.CreateWindowExW(0, "BUTTON", "AlphaBtn", child_vis, 20, 108, 110, 32,
                                             self.top, wt.HMENU(301), self.hinst, None) or 0)
        _u32.CreateWindowExW(0, "BUTTON", "BetaBtn", child_vis, 140, 108, 110, 32,
                             self.top, wt.HMENU(302), self.hinst, None)
        _u32.CreateWindowExW(0, "BUTTON", "SameBtn", child_vis, 260, 108, 110, 32,
                             self.top, wt.HMENU(303), self.hinst, None)
        _u32.CreateWindowExW(0, "BUTTON", "SameBtn", child_vis, 380, 108, 110, 32,
                             self.top, wt.HMENU(304), self.hinst, None)
        self.label = int(_u32.CreateWindowExW(0, "STATIC", "InitialLabel", child_vis, 20, 156, 420, 26,
                                             self.top, wt.HMENU(305), self.hinst, None) or 0)
        # Never activate: SW_SHOWNOACTIVATE + SWP_NOACTIVATE | SWP_NOZORDER.
        _u32.ShowWindow(self.top, 4)
        _u32.SetWindowPos(self.top, None, x, y, w, h, 0x0004 | 0x0010 | 0x0040)
        _pump_for(0.25)

    def close(self) -> None:
        if self.top:
            _u32.DestroyWindow(self.top)
            self.top = 0
        _pump_for(0.1)
        try:
            _u32.UnregisterClassW(self.class_name, self.hinst)
        except Exception:
            pass


@contextmanager
def _native_window():
    win = _NativeTestWindow()
    try:
        win.create()
        yield win
    finally:
        win.close()
        _pump_for(0.1)


def _execute_pumping(registry: tr.ToolRegistry, name: str, args: dict,
                     ctx: tr.ToolContext | None = None, timeout: float = 25.0) -> dict:
    """Run registry.execute on a helper thread while the window-owning thread pumps messages."""
    box: dict = {}

    def _run():
        try:
            box["env"] = registry.execute(name, args, ctx)
        except Exception as exc:  # pragma: no cover - surfaced below
            box["exc"] = exc

    t = threading.Thread(target=_run, name="p2-test-caller")
    t.start()
    deadline = time.monotonic() + timeout
    while t.is_alive() and time.monotonic() < deadline:
        _pump_once()
        time.sleep(0.01)
    if t.is_alive():
        raise AssertionError(f"工具 {name} 超时未返回（窗口消息泵期间）")
    t.join(timeout=1.0)
    _pump_for(0.3)  # Flush asynchronous InvokePattern deliveries to our WndProc.
    if "exc" in box:
        raise box["exc"]
    return box["env"]


class Phase2DesktopSystemTests(unittest.TestCase):
    def setUp(self):
        self.registry = tr.ToolRegistry()
        self.registry.register_many(tools_system.get_tool_specs())
        self.registry.register_many(tools_desktop.get_tool_specs())

    def tearDown(self):
        self.registry.shutdown()

    def _tctx(self, tc=None):
        return tr.ToolContext(task_ctx=tc, cfg={"safety": {"blocked_hotkeys": ["ctrl+alt+f8"]}})

    def test_1_tool_specs_registry_and_catalog(self):
        expected = {
            "window_list", "window_focus", "window_arrange", "monitor_list", "clip_set", "clip_get",
            "image_info", "image_find_text", "image_diff", "app_open",
            "desktop_observe", "uia_invoke", "uia_set_text", "desktop_input",
        }
        self.assertEqual(set(self.registry.names()), expected)
        cat = {m["name"]: m for m in self.registry.catalog()}
        self.assertEqual(set(cat), expected)
        allowed_cats = {"send", "delete", "payment", "save_write", "close", "credential",
                        "command", "install", "input", "coordinate_click"}
        for spec in tools_system.get_tool_specs() + tools_desktop.get_tool_specs():
            with self.subTest(tool=spec.name):
                self.assertTrue(spec.description.strip())
                self.assertIsInstance(spec.when_to_use, (list, tuple))
                self.assertTrue(spec.when_to_use)
                self.assertTrue(callable(spec.verify) and callable(spec.fn))
                self.assertTrue(spec.parameters.get("type") == "object")
                self.assertTrue(spec.output_schema.get("type") == "object")
                self.assertTrue(set(spec.risk_categories) <= allowed_cats)
                self.assertIn(spec.risk_level, tr.RISK_LEVELS)
                for flag in ("recordable", "replayable", "parameterizable", "cacheable"):
                    self.assertIs(type(getattr(spec, flag)), bool)
                m = cat[spec.name]
                self.assertTrue(m["has_verifier"])
                self.assertNotIn("fn", m)
                self.assertIn("output_schema", m)

    def test_2_monitor_list_and_window_list_real(self):
        menv = self.registry.execute("monitor_list", {}, self._tctx())
        self.assertTrue(menv["ok"], menv)
        self.assertTrue(menv["verified"], menv)
        mons = menv["data"]["monitors"]
        self.assertGreaterEqual(menv["data"]["count"], 1)
        self.assertEqual(len(mons), menv["data"]["count"])
        for m in mons:
            self.assertGreater(m["width"], 0)
            self.assertGreater(m["height"], 0)
            self.assertTrue(m["left"] <= m["work_left"] <= m["work_right"] <= m["right"])
            self.assertTrue(m["top"] <= m["work_top"] <= m["work_bottom"] <= m["bottom"])

        tc = task_context_mod.TaskContext()
        wenv = self.registry.execute("window_list", {"max_results": 100}, self._tctx(tc))
        self.assertTrue(wenv["ok"], wenv)
        self.assertTrue(wenv["verified"], wenv)
        wins = wenv["data"]["windows"]
        self.assertEqual(wenv["data"]["count"], len(wins))
        self.assertIsInstance(wenv["data"]["foreground_hwnd"], int)
        for w in wins:
            self.assertTrue(host_window.external(w), f"非外部窗口混入: {w}")
            self.assertFalse(host_window.is_self(w["pid"], w["hwnd"]))
            self.assertEqual(len(w["rect"]), 4)
        siblings = tc.sibling_sets.get("windows:list", [])
        self.assertEqual(len(siblings), len(wins))

    def test_3_clipboard_set_get_and_undo_restore(self):
        old_avail, old_text = tools_system._read_clip_text()
        tc = task_context_mod.TaskContext()
        tc.begin_turn("phase2 isolated clipboard test")
        probe = f"隔离测试文本-αβ-12345-{int(time.time() * 1000) % 100000}"

        def _cleanup():
            try:
                _avail, cur = tools_system._read_clip_text()
                if cur != old_text:
                    tools_system._write_clip_text(old_text)
            except Exception:
                pass

        try:
            senv = self.registry.execute("clip_set", {"text": probe}, self._tctx(tc))
            self.assertTrue(senv["ok"], senv)
            self.assertTrue(senv["verified"], senv)
            self.assertEqual(senv["data"]["length"], len(probe))
            self.assertTrue(senv["data"]["restored_undo"])

            genv = self.registry.execute("clip_get", {}, self._tctx(tc))
            self.assertTrue(genv["ok"] and genv["verified"], genv)
            self.assertTrue(genv["data"]["available"])
            self.assertEqual(genv["data"]["text"], probe)
            self.assertEqual(genv["data"]["length"], len(probe))
            self.assertEqual(tc.get_slot("last_text"), probe)

            rb = tc.rollback_last_turn()
            self.assertTrue(rb["ok"], rb)
            self.assertTrue(rb["verified"], rb)
            self.assertEqual(rb["rolled_back"], 1)
            avail_now, text_now = tools_system._read_clip_text()
            self.assertTrue(avail_now)
            self.assertEqual(text_now, old_text)
        finally:
            _cleanup()
        _avail2, after_text = tools_system._read_clip_text()
        self.assertEqual(after_text, old_text)

    def test_4_real_local_winrt_ocr_and_image_tools(self):
        img = Image.new("RGB", (1000, 220), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        font = None
        for cand in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/arial.ttf"):
            try:
                font = ImageFont.truetype(cand, 44)
                break
            except Exception:
                continue
        if font is None:
            font = ImageFont.load_default()
        draw.text((40, 60), "Save Report 42", fill=(0, 0, 0), font=font)

        words = local_ocr.ocr_words(img)
        self.assertTrue(words, "真实 WinRT OCR 未识别出任何词")
        joined = " ".join(w["text"] for w in words).lower()
        self.assertTrue(any(tok in joined for tok in ("save", "report", "42")), f"OCR 文本异常: {joined}")
        for w in words:
            self.assertLess(w["left"], w["right"])
            self.assertLess(w["top"], w["bottom"])
            self.assertEqual(len(w["center"]), 2)
        lines = local_ocr.ocr_lines(img)
        self.assertTrue(lines)
        for ln in lines:
            self.assertTrue(ln["text"] and ln["right"] > ln["left"] and ln["bottom"] > ln["top"])

        query = next((tok for tok in ("Report", "Save", "42") if tok.lower() in joined), "Save")
        with tempfile.TemporaryDirectory(prefix="ds-p2-ocr-") as tmp:
            p1 = str(Path(tmp) / "before.png")
            p2 = str(Path(tmp) / "after.png")
            img.save(p1)
            img2 = img.copy()
            ImageDraw.Draw(img2).rectangle((500, 20, 720, 130), fill=(0, 0, 0))
            img2.save(p2)

            env = self.registry.execute("image_find_text", {"path": p1, "query": query}, self._tctx())
            self.assertTrue(env["ok"], env)
            self.assertTrue(env["verified"], env)
            self.assertEqual(env["layer"], "ocr")
            self.assertGreater(env["data"]["count"], 0)
            self.assertTrue(env["data"]["found_query"], env["data"])
            self.assertTrue(env["data"]["matches"])
            for m in env["data"]["matches"]:
                r = m["rect"]
                self.assertTrue(0 <= r[0] < r[2] <= 1000 and 0 <= r[1] < r[3] <= 220, r)

            ienv = self.registry.execute("image_info", {"path": p1}, self._tctx())
            self.assertTrue(ienv["ok"] and ienv["verified"], ienv)
            self.assertEqual(ienv["data"]["width"], 1000)
            self.assertEqual(len(ienv["data"]["perceptual_hash"]), 16)
            with open(p1, "rb") as f:
                self.assertEqual(ienv["data"]["sha256"], hashlib.sha256(f.read()).hexdigest())

            d0 = self.registry.execute("image_diff", {"before_path": p1, "after_path": p1}, self._tctx())
            self.assertTrue(d0["ok"] and d0["verified"], d0)
            self.assertFalse(d0["data"]["changed"])
            self.assertIsNone(d0["data"]["changed_bbox"])
            d1 = self.registry.execute("image_diff", {"before_path": p1, "after_path": p2}, self._tctx())
            self.assertTrue(d1["ok"] and d1["verified"], d1)
            self.assertTrue(d1["data"]["changed"])
            self.assertIsNotNone(d1["data"]["changed_bbox"])

        bad = self.registry.execute("image_info", {"path": __file__}, self._tctx())
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "E_IMAGE_INVALID")

    def test_5_uia_observe_and_set_text_valuepattern(self):
        secret_text = "精确回读-αβ-42"
        with _native_window() as win:
            self.assertTrue(_u32.GetWindowLongW(win.top, -20) & 0x08000000)  # WS_EX_NOACTIVATE
            tc = task_context_mod.TaskContext()
            obs = _execute_pumping(self.registry, "desktop_observe",
                                   {"hwnd": win.top, "max_nodes": 100}, self._tctx(tc))
            self.assertTrue(obs["ok"] and obs["verified"], obs)
            self.assertEqual(obs["layer"], "uia")
            d = obs["data"]
            self.assertEqual(d["window"]["hwnd"], win.top)
            self.assertEqual(d["element_count"], len(d["elements"]))
            roles = {el["role"] for el in d["elements"]}
            self.assertIn("EditControl", roles)
            self.assertIn("ButtonControl", roles)
            pw_items = [el for el in d["elements"] if el.get("is_password")]
            self.assertTrue(pw_items, "密码 EDIT 未标记 is_password")
            self.assertTrue(all("value" not in el for el in pw_items), "密码框泄露了 value 字段")
            self.assertNotIn(win.password_initial, json.dumps(d["elements"], ensure_ascii=False))
            sibs = tc.sibling_sets.get(f"uia:elements:{win.top}", [])
            self.assertEqual(len(sibs), len(d["elements"]))
            self.assertTrue(all(len(s["rect"]) == 4 for s in sibs))

            senv = _execute_pumping(self.registry, "uia_set_text",
                                    {"hwnd": win.top, "automation_id": "201", "text": secret_text},
                                    self._tctx())
            self.assertTrue(senv["ok"], senv)
            self.assertTrue(senv["verified"], senv)
            self.assertEqual(senv["data"]["method"], "uia_value")
            self.assertTrue(senv["data"]["value_matched"])
            self.assertEqual(senv["data"]["text_len"], len(secret_text))
            self.assertNotIn("text", senv["data"])
            self.assertEqual(_win_text(win.edit), secret_text)

            # Password field: refused, never read/written, value unchanged.
            penv = _execute_pumping(self.registry, "uia_set_text",
                                    {"hwnd": win.top, "automation_id": "202", "text": "NeverWriteThis"},
                                    self._tctx())
            self.assertFalse(penv["ok"])
            self.assertEqual(penv["error_code"], "E_PASSWORD_PROTECTED", penv)
            self.assertFalse(penv["side_effect_committed"])
            self.assertEqual(_win_text(win.pw_edit), win.password_initial)

            nenv = _execute_pumping(self.registry, "uia_set_text",
                                    {"hwnd": win.top, "target_name": "__NoSuchEditField_9X__", "text": "abc"},
                                    self._tctx())
            self.assertFalse(nenv["ok"])
            self.assertEqual(nenv["error_code"], "E_NOT_FOUND")
            self.assertTrue(nenv["safe_to_fallback"])
            self.assertFalse(nenv["side_effect_committed"])
        self.assertFalse(_u32.IsWindow(win.top))

    def test_6_uia_invoke_real_effect_ambiguity_and_fallback_semantics(self):
        with _native_window() as win:
            ienv = _execute_pumping(
                self.registry, "uia_invoke",
                {"hwnd": win.top, "target_name": "AlphaBtn", "role": "Button",
                 "expect_text": "AlphaClicked"}, self._tctx())
            self.assertTrue(ienv["ok"], ienv)
            self.assertTrue(ienv["verified"], ienv)
            self.assertEqual(ienv["layer"], "uia")
            self.assertTrue(ienv.get("layer_attempts"))
            self.assertEqual(ienv["data"]["method"], "invoke")
            self.assertEqual(_win_text(win.label), "AlphaClicked")
            self.assertEqual(win.dup_clicks, 0)

            # Two buttons share Name 'SameBtn': must refuse, never click either.
            amb = _execute_pumping(self.registry, "uia_invoke",
                                   {"hwnd": win.top, "target_name": "SameBtn", "role": "ButtonControl"},
                                   self._tctx())
            self.assertFalse(amb["ok"])
            self.assertEqual(amb["error_code"], "E_AMBIGUOUS", amb)
            self.assertFalse(amb["side_effect_committed"])
            self.assertEqual(win.dup_clicks, 0)
            self.assertEqual(_win_text(win.label), "AlphaClicked")

            miss = _execute_pumping(self.registry, "uia_invoke",
                                    {"hwnd": win.top, "target_name": "__MissingButton_QQ99__"},
                                    self._tctx())
            self.assertFalse(miss["ok"])
            self.assertEqual(miss["error_code"], "E_NOT_FOUND")
            self.assertTrue(miss["safe_to_fallback"])
            self.assertFalse(miss["side_effect_committed"])
            self.assertEqual(win.dup_clicks, 0)
        self.assertFalse(_u32.IsWindow(win.top))

    def test_7_input_and_app_open_safety_guards_do_not_dispatch(self):
        e1 = self.registry.execute("desktop_input", {"kind": "hotkey", "keys": "alt+f4"}, self._tctx())
        self.assertFalse(e1["ok"])
        self.assertEqual(e1["error_code"], "E_INPUT_POLICY")
        self.assertFalse(e1["side_effect_committed"])
        self.assertEqual(e1["layer"], "physical_input")

        fg = int(_u32.GetForegroundWindow() or 0)
        wrong_hwnd = max(100000, fg + 1234567)
        e2 = self.registry.execute("desktop_input",
                                   {"kind": "key", "keys": "f9", "expected_hwnd": wrong_hwnd},
                                   self._tctx())
        self.assertFalse(e2["ok"])
        self.assertEqual(e2["error_code"], "E_INPUT_TARGET_CHANGED", e2)
        self.assertFalse(e2["side_effect_committed"])

        for target, code in (("cmd.exe", "E_OPEN_FORBIDDEN"),
                             ("C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe", "E_OPEN_FORBIDDEN"),
                             ("powershell", "E_OPEN_FORBIDDEN"),
                             (str(ROOT / "__phase2_missing_local_file_928374.txt"), "E_OPEN_NOT_FOUND")):
            with self.subTest(target=target):
                r = self.registry.execute("app_open", {"target": target, "wait_window_ms": 100}, self._tctx())
                self.assertFalse(r["ok"])
                self.assertEqual(r["error_code"], code, r)
                self.assertFalse(r["side_effect_committed"])


if __name__ == "__main__":
    unittest.main()
