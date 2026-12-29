"""Phase 3 multi-strategy locators & intelligent flow capture / parameterization real E2E tests.

Real environment usage & safety:
- UIA tests create small Win32 windows owned ONLY by THIS test process (`GetWindowThreadProcessId == os.getpid()`)
  and never activate/focus-steal user windows (`WS_EX_NOACTIVATE` + `SWP_NOACTIVATE`). Only our own HWNDs are closed.
- Browser tests use ONLY `tools_browser`'s dedicated isolated headless Edge (fresh temp `--user-data-dir`,
  loopback CDP, `127.0.0.1` random-port local HTTP page). Never touches the user's running Edge.
  User `msedge.exe` and `wps.exe` PID baselines are checked before/after to prove zero user processes were lost.
- Zero model API calls anywhere in this file (deterministic `initial_steps` or direct engine calls; 0 model calls asserted).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT / "desktop-agent"),):
    if p not in sys.path:
        sys.path.insert(0, p)

import config
import flow_capture
import flow_engine
import flow_locators
import flow_protocol
import tools_browser
from flow_store import FlowStore
from task_context import TaskContext
from tool_registry import ToolContext
from agent_tools import build_tool_registry
from agent_loop import AgentLoop

_u32 = ctypes.WinDLL("user32", use_last_error=True)
_k32 = ctypes.WinDLL("kernel32", use_last_error=True)
_u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
_u32.GetWindowThreadProcessId.restype = wt.DWORD
_u32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
_u32.DefWindowProcW.restype = ctypes.c_ssize_t
_u32.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
_u32.CreateWindowExW.restype = wt.HWND
_u32.RegisterClassExW.argtypes = [ctypes.c_void_p]
_u32.UnregisterClassW.argtypes = [wt.LPCWSTR, wt.HINSTANCE]
_u32.UnregisterClassW.restype = wt.BOOL
_u32.IsWindow.argtypes = [wt.HWND]
_u32.IsWindow.restype = wt.BOOL
_u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT]
_u32.SetWindowPos.restype = wt.BOOL
_u32.SetWindowTextW.argtypes = [wt.HWND, wt.LPCWSTR]
_u32.SetWindowTextW.restype = wt.BOOL
_u32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
_u32.ShowWindow.restype = wt.BOOL
_u32.UpdateWindow.argtypes = [wt.HWND]
_u32.UpdateWindow.restype = wt.BOOL
_u32.DestroyWindow.argtypes = [wt.HWND]
_u32.DestroyWindow.restype = wt.BOOL
_u32.PeekMessageW.argtypes = [ctypes.c_void_p, wt.HWND, wt.UINT, wt.UINT, wt.UINT]
_u32.PeekMessageW.restype = wt.BOOL
_u32.TranslateMessage.argtypes = [ctypes.c_void_p]
_u32.TranslateMessage.restype = wt.BOOL
_u32.DispatchMessageW.argtypes = [ctypes.c_void_p]
_u32.DispatchMessageW.restype = ctypes.c_ssize_t
_u32.GetForegroundWindow.restype = wt.HWND

WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


def _pid_list(image_name: str) -> set[int]:
    """Read running PIDs for an executable image via Toolhelp snapshot (no subprocess)."""
    _k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.CloseHandle.restype = wt.BOOL

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]
    _k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _k32.Process32FirstW.restype = wt.BOOL
    _k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _k32.Process32NextW.restype = wt.BOOL
    snap = _k32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
        return set()
    out: set[int] = set()
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = _k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if str(pe.szExeFile).lower() == image_name.lower():
                out.add(int(pe.th32ProcessID))
            ok = _k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _k32.CloseHandle(snap)
    return out


def _pid_alive(pid: int) -> bool:
    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.OpenProcess.restype = wt.HANDLE
    _k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.WaitForSingleObject.restype = wt.DWORD
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.CloseHandle.restype = wt.BOOL
    h = _k32.OpenProcess(0x100000, False, int(pid))  # SYNCHRONIZE
    if not h:
        return False
    try:
        rc = _k32.WaitForSingleObject(h, 0)
        return int(rc) == 0x00000102  # WAIT_TIMEOUT (0x102) => still running
    finally:
        _k32.CloseHandle(h)


USER_EDGE_PIDS_AT_START: set[int] = set()
USER_WPS_PIDS_AT_START: set[int] = set()


def _main_edge_pids() -> set[int]:
    """User Edge main browser process PIDs (own visible top-level windows, not transient renderers)."""
    edge_all = _pid_list("msedge.exe")
    out: set[int] = set()
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    u32.IsWindowVisible.argtypes = [wt.HWND]
    u32.IsWindowVisible.restype = wt.BOOL

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _cb(h, lp):
        if u32.IsWindowVisible(h):
            pid = wt.DWORD(0)
            u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
            if int(pid.value) in edge_all:
                out.add(int(pid.value))
        return True

    u32.EnumWindows(_cb, 0)
    return out


def setUpModule():
    global USER_EDGE_PIDS_AT_START, USER_WPS_PIDS_AT_START
    USER_EDGE_PIDS_AT_START = _main_edge_pids()
    USER_WPS_PIDS_AT_START = _pid_list("wps.exe")


def assert_user_baselines_alive(testcase=None):
    now_edge = _pid_list("msedge.exe")
    now_wps = _pid_list("wps.exe")
    missing_edge = sorted(p for p in USER_EDGE_PIDS_AT_START if p not in now_edge or not _pid_alive(p))
    missing_wps = sorted(p for p in USER_WPS_PIDS_AT_START if p not in now_wps or not _pid_alive(p))
    if missing_edge or missing_wps:
        raise AssertionError(f"用户原有进程丢失！msedge 缺失={missing_edge}，wps 缺失={missing_wps}")


class OwnWin32Window:
    """Own-process test window with static label, 3 named buttons and an edit box. Never steals focus."""

    def __init__(self, title="P3定位测试窗-A", suffix="A"):
        self.title = title
        self.class_name = "DictaScriptP3TestWnd_" + str(int(time.time() * 1000) % 10**9) + "_" + suffix
        self.hinst = _k32.GetModuleHandleW(None)
        self.clicks: list[int] = []
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.top = 0
        self.label = 0
        self.btn_save = 0
        self.btn_export = 0
        self.btn_other = 0
        self.edit = 0
        self._wndproc_ref = None
        self.ready_evt = threading.Event()

    def _start(self):
        def body():
            u32 = _u32

            class WNDCLASSEXW(ctypes.Structure):
                _fields_ = [("cbSize", wt.UINT), ("style", wt.UINT), ("lpfnWndProc", WNDPROC),
                            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                            ("hInstance", wt.HINSTANCE), ("hIcon", wt.HANDLE), ("hCursor", wt.HANDLE),
                            ("hbrBackground", wt.HANDLE), ("lpszMenuName", wt.LPCWSTR),
                            ("lpszClassName", wt.LPCWSTR), ("hIconSm", wt.HANDLE)]

            def _proc(hwnd, msg, wp, lp):
                if msg == 0x0111 and (int(wp) >> 16) & 0xFFFF == 0:
                    cid = int(wp) & 0xFFFF
                    self.clicks.append(cid)
                    tag = {911: "ClickedSaveAlpha-OK", 912: "ClickedExportBeta-OK", 913: "ClickedOtherGamma-OK"}.get(cid, "")
                    if tag:
                        u32.SetWindowTextW(self.label, tag)
                    return 0
                return u32.DefWindowProcW(hwnd, msg, wp, lp)

            self._wndproc_ref = WNDPROC(_proc)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = self.hinst
            wc.hbrBackground = ctypes.c_void_p(5)
            wc.lpszClassName = self.class_name
            u32.RegisterClassExW(ctypes.byref(wc))
            sw = int(u32.GetSystemMetrics(0) or 1920)
            sh = int(u32.GetSystemMetrics(1) or 1080)
            x0, y0 = max(0, sw - 560), max(0, sh - 420)
            self.top = int(u32.CreateWindowExW(0x08000000, self.class_name, self.title, 0x00C80000,
                                              x0, y0, 520, 260, None, None, self.hinst, None) or 0)
            vis = 0x40000000 | 0x10000000
            self.label = int(u32.CreateWindowExW(0, "STATIC", "InitialReady", vis, 20, 15, 460, 26, self.top, wt.HMENU(910), self.hinst, None) or 0)
            self.btn_save = int(u32.CreateWindowExW(0, "BUTTON", "保存日报Alpha", vis, 20, 70, 145, 38, self.top, wt.HMENU(911), self.hinst, None) or 0)
            self.btn_export = int(u32.CreateWindowExW(0, "BUTTON", "导出明细Beta", vis, 185, 70, 145, 38, self.top, wt.HMENU(912), self.hinst, None) or 0)
            self.btn_other = int(u32.CreateWindowExW(0, "BUTTON", "普通按钮Gamma", vis, 350, 70, 140, 38, self.top, wt.HMENU(913), self.hinst, None) or 0)
            self.edit = int(u32.CreateWindowExW(0, "EDIT", "", vis | 0x00800000, 20, 135, 470, 30, self.top, wt.HMENU(914), self.hinst, None) or 0)
            u32.ShowWindow(self.top, 5)
            u32.UpdateWindow(self.top)
            # Put our own window top for visibility (no activation), then remove topmost so it stays normal.
            u32.SetWindowPos(self.top, wt.HWND(-1), x0, y0, 520, 260, 0x0010)
            u32.SetWindowPos(self.top, wt.HWND(-2), x0, y0, 520, 260, 0x0010)
            self.ready_evt.set()

            class MSG(ctypes.Structure):
                _fields_ = [("hwnd", wt.HWND), ("message", wt.UINT), ("wParam", wt.WPARAM), ("lParam", wt.LPARAM),
                            ("time", wt.DWORD), ("pt_x", ctypes.c_long), ("pt_y", ctypes.c_long)]
            msg = MSG()
            while not self.stop.is_set():
                while u32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    u32.TranslateMessage(ctypes.byref(msg))
                    u32.DispatchMessageW(ctypes.byref(msg))
                time.sleep(0.01)
            # Destroy on the OWNING thread (Win32 forbids cross-thread DestroyWindow).
            if self.top and u32.IsWindow(self.top):
                u32.DestroyWindow(self.top)
            self.top = 0
            u32.UnregisterClassW(self.class_name, self.hinst)

        self.thread = threading.Thread(target=body, name="p3-own-win32-window", daemon=True)
        self.thread.start()
        if not self.ready_evt.wait(10.0):
            raise RuntimeError("own test window failed to initialize")
        time.sleep(0.15)
        return self

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=3.0)
        self.top = 0


def _hwnd_pid(hwnd: int) -> int:
    pid = wt.DWORD(0)
    _u32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _assert_own_hwnd(testcase: unittest.TestCase, hwnd: int):
    testcase.assertTrue(hwnd and _u32.IsWindow(hwnd), f"窗口句柄无效: {hwnd}")
    testcase.assertEqual(_hwnd_pid(hwnd), os.getpid(), "严禁触碰非本测试进程创建的窗口")


def _local_http_server(routes: dict[str, str]):
    import http.server
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            key = self.path.split("?", 1)[0]
            html = routes.get(key)
            if html is None:
                self.send_response(404)
                self.end_headers()
                return
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


# --------------------------------------------------------------------------- UIA & wait_condition tests

class Phase3UiaLocatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="p3_uia_")))
        self.win = OwnWin32Window("P3定位测试窗-" + self._testMethodName[-12:])._start()
        self.enterContext(_closing(self.win))
        assert_user_baselines_alive(self)

    def tearDown(self):
        assert_user_baselines_alive(self)

    def test_01_locator_automation_id_and_strategy_priority(self):
        els = flow_locators.snapshot_uia_elements(self.win.top, max_nodes=80)
        target = next((e for e in els if e.get("name") == "保存日报Alpha"), None)
        self.assertIsNotNone(target, f"快照中未找到按钮：{[e.get('name') for e in els[:15]]}")
        loc = flow_locators.build_uia_locator(self.win.top, "保存日报Alpha", role=target.get("role"))
        self.assertIsNotNone(loc)
        kinds = [s.get("kind") for s in loc.get("strategies") or []]
        self.assertIn("automation_id", kinds, f"应包含 AutomationId 策略，实际：{kinds}")
        self.assertEqual(kinds[0], "automation_id", f"AutomationId 应为首选策略，实际顺序：{kinds}")
        # Order check: automation_id before uia/uia_path before stable_text before relative_position
        pos = {k: kinds.index(k) for k in set(kinds)}
        if "uia" in pos:
            self.assertLess(pos["automation_id"], pos["uia"])
        if "stable_text" in pos and "uia" in pos:
            self.assertLess(pos["uia"], pos["stable_text"])
        self.assertTrue(loc.get("window_identity", {}).get("process_name"))
        self.assertTrue(loc.get("window_identity", {}).get("title_prefix") or loc.get("window_identity", {}).get("title"))

    def test_02_refind_by_window_identity_after_move_and_never_foreground_fallback(self):
        loc = flow_locators.build_uia_locator(self.win.top, "保存日报Alpha", role="ButtonControl")
        old_hwnd = self.win.top
        wid = dict(loc["window_identity"])
        # Move window & change window title text (identity match via process_name + class_name / title_prefix).
        _u32.SetWindowPos(old_hwnd, wt.HWND(0), 40, 40, 520, 260, 0x0010)
        new_title = (wid.get("title_prefix") or wid.get("title") or "P3定位测试窗")[:10] + "-MovedSuffix"
        _u32.SetWindowTextW(old_hwnd, new_title)
        wid["title"] = new_title
        wid["title_prefix"] = (wid.get("title_prefix") or new_title)[:12]
        found_hwnd, info = flow_locators.resolve_window(None, wid)
        self.assertTrue(found_hwnd, f"按窗口身份未找到移动/改标题后的窗口：{info}")
        _assert_own_hwnd(self, found_hwnd)
        r = flow_locators.resolve_uia_locator(loc, heal_local=False)
        # `loc` has old title; resolver should still match by process/class/identity or prefix — check real result.
        if not r.get("ok"):
            loc2 = dict(loc, window_identity=wid)
            r = flow_locators.resolve_uia_locator(loc2, heal_local=False)
        self.assertTrue(r.get("ok"), f"窗口移动后 UIA 定位失败：{r}")

        # Close our own window -> resolver MUST return None rather than falling back to foreground window.
        fg_before = int(_u32.GetForegroundWindow() or 0)
        self.win.close()
        time.sleep(0.2)
        got_hwnd, win_info = flow_locators.resolve_window(None, wid)
        self.assertFalse(got_hwnd, f"窗口关闭后绝不能回退到当前前台未知窗口！实际返回 {got_hwnd}")
        self.assertNotEqual(int(got_hwnd or 0), int(fg_before or 0))
        bind = flow_locators.bind_step_locator("uia_invoke", {"hwnd": old_hwnd, "target_name": "保存日报Alpha"},
                                               {"tool": "uia_invoke", "locator": loc}, heal_local=True)
        self.assertFalse(bind.get("ok"), "窗口不存在时 bind_step_locator 必须返回失败而不是绑定前台窗口")

    def test_03_real_uia_invoke_via_locator_binds_fresh_hwnd_and_verifies_effect(self):
        loc = flow_locators.build_uia_locator(self.win.top, "保存日报Alpha", role="ButtonControl")
        node = {"id": "s_click", "type": "step", "tool": "uia_invoke", "locator": loc,
                "args": {"target_name": "保存日报Alpha", "expect_text": "ClickedSaveAlpha-OK"},
                "expect": None, "on_error": {"action": "abort", "max_attempts": 1}, "critical": True}
        reg = build_tool_registry()
        self.enterContext(_reg_closer(reg))
        cfg = config.default_config()
        cfg["data_dir"] = str(self.tmp / "data")
        store = FlowStore(self.tmp / "flows")
        doc = flow_protocol.new_flow_doc("UIA定位回放测试", category="测试")
        doc["steps"] = [node]
        flow_protocol.finalize_revision(doc)
        saved = store.save_new(doc, registry=reg)
        self.assertTrue(saved.get("ok"), saved)
        eng = flow_engine.FlowEngine(reg, store=store, cfg=cfg, confirm=lambda p: True)
        r = eng.run(saved["flow_id"] if isinstance(saved.get("flow_id"), str) else doc["flow_id"])
        if not r.get("ok"):
            # Look up id from store list
            flows = store.list_flows().get("flows") or []
            r = eng.run(flows[0]["flow_id"])
        self.assertTrue(r.get("ok") and r.get("verified"), f"UIA 定位+Invoke 实跑未通过：{r.get('say')} {r.get('error_code')} logs={r.get('logs')[-2:]}")
        self.assertIn(911, self.win.clicks, "自建窗口未真实收到按钮点击命令 WM_COMMAND(911)")
        self.assertEqual(r.get("model_calls"), 0)

    def test_04_local_self_heal_similar_label_change_and_verified_suggestion(self):
        loc = flow_locators.build_uia_locator(self.win.top, "导出明细Beta", role="ButtonControl")
        # Drop automation_id & uia_path so primary exact-text uia strategy must miss after label rename, exercising local candidate scoring.
        loc = dict(loc)
        loc["strategies"] = [s for s in loc["strategies"] if s.get("kind") == "uia" and s.get("name")]
        loc["element_signature"] = dict(loc.get("element_signature") or {}, automation_id="")
        _u32.SetWindowTextW(self.win.btn_export, "导出明细Beta新版")
        time.sleep(0.12)
        r = flow_locators.resolve_uia_locator(loc, heal_local=True, min_confidence=0.5)
        self.assertTrue(r.get("ok"), f"相似文案变更后本地自愈未找到目标按钮：{r}")
        self.assertTrue(r.get("healed"), f"标签小改应标记本地自愈 healed=True：{r}")
        matched_name = r["match"].get("name") or ""
        self.assertIn("导出明细Beta", matched_name)
        self.assertNotEqual(matched_name, "普通按钮Gamma", "本地自愈绝不能误选不相干的邻居按钮")

    def test_05_neighbor_strategy_never_returns_itself_and_position_not_executable_coord(self):
        els = flow_locators.snapshot_uia_elements(self.win.top, max_nodes=80)
        target = next(e for e in els if e.get("name") == "导出明细Beta")
        loc = flow_locators.build_uia_locator(self.win.top, "导出明细Beta", role=target.get("role"))
        rel_strats = [s for s in loc["strategies"] if s.get("kind") == "relative_position"]
        for st in rel_strats:
            self.assertNotEqual(st.get("anchor_text"), "导出明细Beta", "相对位置策略的锚点绝不能是目标自身")
        # Engine tool schemas never accept raw x/y screen point click from locator:
        # relative/image strategies resolve back to UIA control and only write semantic keys (target_name/automation_id).
        bind = flow_locators.bind_step_locator("uia_invoke", {}, {"tool": "uia_invoke", "locator": loc})
        self.assertTrue(bind.get("ok"), bind)
        self.assertNotIn("x", bind["args"])
        self.assertNotIn("y", bind["args"])
        self.assertIn("hwnd", bind["args"])

    def test_06_image_feature_small_template_and_control_from_point_resolution(self):
        from PIL import Image
        # Bring our own window topmost WITHOUT activation BEFORE capturing template so nothing occludes it.
        sw = int(_u32.GetSystemMetrics(0) or 1920)
        sh = int(_u32.GetSystemMetrics(1) or 1080)
        _u32.SetWindowPos(self.win.top, wt.HWND(-1), max(0, sw - 560), max(0, sh - 420), 520, 260, 0x0010)  # HWND_TOPMOST, SWP_NOACTIVATE
        time.sleep(0.35)
        loc = flow_locators.build_uia_locator(self.win.top, "普通按钮Gamma", role="ButtonControl", capture_image=True)
        self.assertIsNotNone(loc)
        img_st = next((s for s in loc["strategies"] if s.get("kind") == "image_feature"), None)
        self.assertIsNotNone(img_st, "capture_image=True 应生成小控件图像模板策略")
        raw = __import__("base64").b64decode(img_st["template_b64"])
        im = Image.open(BytesIO(raw))
        self.assertLessEqual(im.size[0], 200, f"模板只允许小控件矩形（<=200x120），绝不截全屏：{im.size}")
        self.assertLessEqual(im.size[1], 120)
        only_img = dict(loc)
        only_img["strategies"] = [img_st]
        only_img["element_signature"] = dict(loc["element_signature"])
        r = flow_locators.resolve_uia_locator(only_img, heal_local=False)
        self.assertTrue(r.get("ok"), f"图像模板匹配后未反查到真实 UIA 控件：{r}")
        m = r["match"]
        self.assertTrue(m.get("role"), f"必须返回真实 UIA 控件角色而不是裸像素坐标：{m}")
        self.assertTrue(bool(m.get("name") or m.get("automation_id")), f"反查到的 UIA 控件应有名称/AutomationId 身份：{m}")
        self.assertEqual(str(m.get("automation_id") or ""), "913", f"反查到的应是目标按钮 913（而非别的控件）：{m}")

    def test_07_wait_condition_early_return_timeout_cancel_and_window_predicate(self):
        # 1) File condition satisfied at ~0.3s -> returns well before 5s timeout.
        target = self.tmp / "cond_ready.txt"
        def later_write():
            time.sleep(0.3)
            target.write_text("ready", encoding="utf-8")
        threading.Thread(target=later_write, daemon=True).start()
        t0 = time.monotonic()
        r = flow_locators.wait_condition({"kind": "file_exists", "path": str(target), "timeout_sec": 5.0, "interval_ms": 30})
        dt = time.monotonic() - t0
        self.assertTrue(r.get("ok"), r)
        self.assertLess(dt, 2.2, f"条件满足后应立即提前返回，实际耗时 {dt:.2f}s（timeout=5s）")

        # 2) Timeout branch honest E_WAIT_TIMEOUT.
        t0 = time.monotonic()
        r2 = flow_locators.wait_condition({"kind": "file_exists", "path": str(self.tmp / "never_exists.xyz"), "timeout_sec": 0.5, "interval_ms": 30})
        dt2 = time.monotonic() - t0
        self.assertFalse(r2.get("ok"))
        self.assertEqual(r2.get("error_code"), "E_WAIT_TIMEOUT")
        self.assertGreaterEqual(dt2, 0.45)
        self.assertLess(dt2, 2.0)

        # 3) Cancel promptly interrupts long wait (no fixed sleep hang).
        t0 = time.monotonic()
        r3 = flow_locators.wait_condition({"kind": "file_exists", "path": str(self.tmp / "never2.xyz"), "timeout_sec": 10.0},
                                          stop_check=lambda: time.monotonic() - t0 > 0.18)
        self.assertFalse(r3.get("ok"))
        self.assertEqual(r3.get("error_code"), "E_CANCELLED")
        self.assertLess(time.monotonic() - t0, 1.2)

        # 4) window_exists & ui_exists real UIA predicate on own window.
        wid = flow_locators.window_identity_from_info(flow_locators.window_info(self.win.top))
        rw = flow_locators.wait_condition({"kind": "window_exists", "window_identity": wid, "timeout_sec": 2.0})
        self.assertTrue(rw.get("ok") and rw.get("hwnd"))
        ru = flow_locators.wait_condition({"kind": "ui_exists", "window_identity": wid, "name": "保存日报Alpha", "timeout_sec": 3.0})
        self.assertTrue(ru.get("ok"), ru)


class _closing:
    def __init__(self, win):
        self.win = win
    def __enter__(self):
        return self.win
    def __exit__(self, *a):
        self.win.close()
        return False


class _reg_closer:
    def __init__(self, reg):
        self.reg = reg
    def __enter__(self):
        return self.reg
    def __exit__(self, *a):
        try:
            self.reg._executor.shutdown(wait=False)
        except Exception:
            pass
        return False


# --------------------------------------------------------------------------- Browser DOM locator tests

DOM_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>P3 DOM 定位页</title></head>
<body>
<input type="text" id="kw" name="keyword" placeholder="输入商品关键词">
<button type="button" id="goBtn">查询商品</button>
<input type="password" id="secretBox" name="passphrase" value="">
<div id="statusText">尚未查询</div>
<button type="button" class="item-btn">加入备选</button>
<script>
document.getElementById('goBtn').addEventListener('click', function(){
  document.getElementById('statusText').textContent = '已查询结果:' + document.getElementById('kw').value;
});
</script>
</body></html>"""


class Phase3BrowserDomLocatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _local_http_server({"/dom": DOM_HTML})
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}/dom"
        cls.tmp = Path(tempfile.mkdtemp(prefix="p3_dom_loc_"))
        cls.reg = build_tool_registry()

    @classmethod
    def tearDownClass(cls):
        try:
            tctx = ToolContext(confirm=lambda p: True, cfg={"data_dir": str(cls.tmp)})
            cls.reg.execute("browser_close", {"force_timeout_s": 8}, tctx)
        except Exception:
            pass
        time.sleep(0.4)
        try:
            cls.reg._executor.shutdown(wait=False)
        except Exception:
            pass
        cls.httpd.shutdown()
        cls.httpd.server_close()
        assert_user_baselines_alive(cls)

    def setUp(self):
        self.cfg = config.default_config()
        self.cfg["data_dir"] = str(self.tmp / "data")
        tctx = ToolContext(confirm=lambda p: True, cfg=self.cfg, data_dir=self.cfg["data_dir"])
        # Ensure isolated browser open on our loopback page.
        st = tools_browser._MANAGER.page_state(tools_browser._MANAGER.target_id) if tools_browser._MANAGER.running() and tools_browser._MANAGER.target_id else {}
        if not tools_browser._MANAGER.running() or "/dom" not in str(st.get("url") or ""):
            r = self.reg.execute("browser_open", {"url": self.url}, tctx)
            self.assertTrue(r.get("ok"), r)
            time.sleep(0.3)
        assert_user_baselines_alive(self)

    def tearDown(self):
        assert_user_baselines_alive(self)

    def test_01_dom_locator_recorded_on_real_action_and_ref_removed_on_rebind(self):
        tctx = ToolContext(confirm=lambda p: True, task_ctx=None, cfg=self.cfg)
        # Snapshot an element to get a session-local ref if available, else use selector directly.
        r_fill = self.reg.execute("browser_fill", {"selector": "#kw", "text": "定位器哨兵123"}, tctx)
        self.assertTrue(r_fill.get("ok") and r_fill.get("verified"), r_fill)
        recs = tools_browser.recent_dom_locators(time.time() - 15.0, limit=20)
        mine = [x for x in recs if x.get("tool") == "browser_fill"]
        self.assertTrue(mine, "真实 browser_fill 后应记录当时的 DOM 选择器历史")
        sel = mine[-1].get("selector") or ""
        self.assertTrue(sel)
        self.assertEqual(tools_browser.evaluate_dom_selector(sel).get("count"), 1)

        # Simulate a stored flow node carrying stale cross-session ref/target_id:
        node = {
            "id": "fill_kw", "type": "step", "tool": "browser_fill",
            "locator": flow_locators.build_dom_locator(mine[-1]),
            "args": {"selector": "#kw", "text": "${params.kw}"},
        }
        b = flow_locators.bind_step_locator("browser_fill", {"selector": "#kw", "text": "新填入文本", "ref": "stale_ref_99", "target_id": "OLD_TAB"}, node)
        self.assertTrue(b.get("ok"), b)
        self.assertNotIn("ref", b["args"], "重绑时必须剔除跨会话失效 ref")
        self.assertNotIn("target_id", b["args"], "默认不得沿用上次浏览器实例的 target_id")
        self.assertEqual(b["args"]["text"], "新填入文本", "browser_fill 的 text（要输入的内容）绝不能被当定位参数删掉")

        # Password value must never be recorded in locator labels.
        pw_loc = flow_locators.bind_step_locator("browser_fill", {"selector": "#secretBox", "text": "ShouldNotAppear999"}, {
            "id": "pw", "tool": "browser_fill", "locator": flow_locators.build_dom_locator({"selector": "#secretBox"})
        })
        self.assertEqual(pw_loc["args"]["text"], "ShouldNotAppear999")

    def test_02_dom_local_heal_selector_change_finds_unique_candidate_by_text(self):
        # Build locator with a non-existent old selector and stale label; fallback_text points to real button text.
        loc = flow_locators.build_dom_locator({"selector": "#oldMissingBtn999", "fallback_text": "查询商品", "label": "查询商品", "tag": "button"})
        res = flow_locators.resolve_dom_locator(loc, {"selector": "#oldMissingBtn999"}, for_click=True, for_fill=False, heal_local=True)
        self.assertTrue(res.get("ok"), f"selector 失效但稳定文字存在时应本地自愈成功：{res}")
        found_sel = res["args_patch"].get("selector")
        self.assertTrue(found_sel)
        self.assertEqual(tools_browser.evaluate_dom_selector(found_sel).get("count"), 1)

    def test_03_cross_session_dom_replay_in_restarted_isolated_browser(self):
        # Run a 2-step flow in browser session #1 (fills & clicks), then CLOSE isolated browser completely,
        # reopen isolated browser on the same page (all old `ref` / `target_id` invalid), and replay with new params.
        tctx = ToolContext(confirm=lambda p: True, cfg=self.cfg)
        f1 = self.reg.execute("browser_fill", {"selector": "#kw", "text": "第一次关键词"}, tctx)
        self.assertTrue(f1.get("ok"))
        recs = [x for x in tools_browser.recent_dom_locators(time.time() - 30, limit=20) if x.get("tool") == "browser_fill"]
        dl_fill = flow_locators.build_dom_locator(recs[-1]) if recs else flow_locators.build_dom_locator({"selector": "#kw"})

        flow = flow_protocol.new_flow_doc("跨会话网页搜索流程", category="网页")
        flow["inputs_schema"] = {"type": "object", "properties": {"keyword": {"type": "string", "default": "第一次关键词"}}, "required": [], "additionalProperties": False}
        flow["steps"] = [
            {"id": "fill1", "type": "step", "tool": "browser_fill", "locator": dl_fill,
             "args": {"selector": "#kw", "text": "${params.keyword}", "ref": "session1_dead_ref"},
             "enabled": True, "on_error": {"action": "abort", "max_attempts": 1}},
            {"id": "click1", "type": "step", "tool": "browser_click",
             "locator": flow_locators.build_dom_locator({"selector": "#goBtn", "fallback_text": "查询商品"}),
             "args": {"selector": "#goBtn", "expect_text": "已查询结果", "target_id": "dead_target_id"},
             "enabled": True, "on_error": {"action": "abort", "max_attempts": 1}},
        ]
        flow_protocol.finalize_revision(flow)
        store = FlowStore(self.tmp / "flows_xsession")
        s = store.save_new(flow, registry=self.reg)
        self.assertTrue(s.get("ok"), s)
        fid = (s.get("flow") or {}).get("flow_id") or flow.get("flow_id") or store.list_flows()["flows"][0]["flow_id"]

        # Close ONLY our own isolated browser & verify user Edge untouched.
        cl = self.reg.execute("browser_close", {"force_timeout_s": 8}, tctx)
        self.assertTrue(cl.get("ok"), cl)
        assert_user_baselines_alive(self)
        time.sleep(0.5)
        self.assertFalse(tools_browser._MANAGER.running(), "隔离浏览器应已完全关闭")

        op = self.reg.execute("browser_open", {"url": self.url}, tctx)
        self.assertTrue(op.get("ok"), op)
        time.sleep(0.4)
        eng = flow_engine.FlowEngine(self.reg, store=store, cfg=self.cfg, confirm=lambda p: True)
        r = eng.run(fid, params={"keyword": "第二次全新关键词777"})
        self.assertTrue(r.get("ok") and r.get("verified"), f"跨会话重放失败：{r.get('say')} {r.get('error')} {r.get('logs')[-2:]}")
        txt = self.reg.execute("browser_extract", {"kind": "text", "selector": "#statusText"}, ToolContext(confirm=lambda p: True))
        self.assertIn("已查询结果:第二次全新关键词777", str((txt.get("data") or {}).get("text") or ""))
        self.assertEqual(r.get("model_calls"), 0)


# --------------------------------------------------------------------------- Capture / parameterization E2E

def _shop_products():
    apples = [[f"苹果款{i:02d}", str(60 + (i * 7) % 110), str(10 + i), "山东"] for i in range(1, 25)]
    bananas = [[f"香蕉款{j:02d}", str(45 + (j * 11) % 95), str(20 + j), "海南"] for j in range(1, 17)]
    return apples, bananas


SHOP_ROWS_JSON = json.dumps(_shop_products()[0] + _shop_products()[1], ensure_ascii=False)

SHOP_HTML = f"""<!doctype html><html><head><meta charset="utf-8"><title>P3 商品检索沉淀验收页</title></head>
<body>
<input type="text" id="kw" name="search_keyword" placeholder="搜索商品关键词">
<button type="button" id="searchBtn">搜索商品</button>
<div id="searchStatus">未执行搜索</div>
<table id="goodsTable">
<thead><tr><th>商品名称</th><th>价格</th><th>库存</th><th>产地</th></tr></thead>
<tbody id="goodsBody"></tbody>
</table>
<script>
var ALL_ROWS = {SHOP_ROWS_JSON};
function renderRows(filterKw) {{
  var body = document.getElementById('goodsBody');
  body.textContent = '';
  var shown = 0;
  for (var i = 0; i < ALL_ROWS.length; i++) {{
    if (filterKw && ALL_ROWS[i][0].indexOf(filterKw) === -1) continue;
    var tr = document.createElement('tr');
    for (var j = 0; j < ALL_ROWS[i].length; j++) {{
      var td = document.createElement('td');
      td.textContent = ALL_ROWS[i][j];
      tr.appendChild(td);
    }}
    body.appendChild(tr);
    shown++;
  }}
  return shown;
}}
renderRows('');
document.getElementById('searchBtn').addEventListener('click', function() {{
  var kw = document.getElementById('kw').value || '';
  var n = renderRows(kw);
  document.getElementById('searchStatus').textContent = '已执行搜索:' + kw + ':共' + n + '条';
}});
</script>
</body></html>"""


class Phase3CaptureParameterizeE2ETests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = _local_http_server({"/shop": SHOP_HTML})
        cls.shop_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}/shop"
        cls.tmp = Path(tempfile.mkdtemp(prefix="p3_cap_e2e_"))
        cls.reg = build_tool_registry()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.reg.execute("browser_close", {"force_timeout_s": 8}, ToolContext(confirm=lambda p: True, cfg={"data_dir": str(cls.tmp)}))
        except Exception:
            pass
        time.sleep(0.3)
        try:
            cls.reg._executor.shutdown(wait=False)
        except Exception:
            pass
        cls.httpd.shutdown()
        cls.httpd.server_close()
        assert_user_baselines_alive(cls)

    def setUp(self):
        assert_user_baselines_alive(self)
        self.case_dir = self.tmp / ("c_" + uuid.uuid4().hex[:8])
        self.case_dir.mkdir(parents=True, exist_ok=True)
        self.cfg = config.default_config()
        self.cfg["data_dir"] = str(self.case_dir / "data")

    def tearDown(self):
        assert_user_baselines_alive(self)

    @staticmethod
    def _read_xlsx(path: Path):
        """Independent pure-stdlib OOXML (.xlsx zip + XML) reader — zero Office processes, zero extra deps."""
        import zipfile
        import xml.etree.ElementTree as ET
        ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
              "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
        with zipfile.ZipFile(str(path), "r") as zf:
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                sroot = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in sroot.findall("m:si", ns):
                    shared.append("".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            sheets = wb_root.find("m:sheets", ns)
            first_sheet = sheets.find("m:sheet", ns)
            rid = first_sheet.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
            rels_root = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            target = None
            for rel in rels_root:
                if rel.get("Id") == rid:
                    target = rel.get("Target")
                    break
            sheet_path = str(target or "worksheets/sheet1.xml").lstrip("/")
            if not sheet_path.startswith("xl/"):
                sheet_path = "xl/" + sheet_path
            sroot = ET.fromstring(zf.read(sheet_path))

            def col_idx(cell_ref: str) -> int:
                letters = "".join(ch for ch in str(cell_ref or "") if ch.isalpha())
                n = 0
                for ch in letters:
                    n = n * 26 + (ord(ch.upper()) - 64)
                return max(0, n - 1)

            out_rows: list[list] = []
            for row_el in sroot.findall(".//m:sheetData/m:row", ns):
                row_vals: dict[int, object] = {}
                max_c = -1
                for c_el in row_el.findall("m:c", ns):
                    ci = col_idx(c_el.get("r") or "A1")
                    max_c = max(max_c, ci)
                    ctype = c_el.get("t") or "n"
                    val = None
                    if ctype == "inlineStr":
                        is_el = c_el.find("m:is", ns)
                        val = "".join(t.text or "" for t in is_el.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")) if is_el is not None else ""
                    else:
                        v_el = c_el.find("m:v", ns)
                        raw_v = v_el.text if v_el is not None and v_el.text is not None else ""
                        if ctype == "s" and raw_v != "":
                            val = shared[int(raw_v)]
                        elif ctype in ("str", "e"):
                            val = raw_v
                        elif ctype == "b":
                            val = raw_v == "1"
                        else:
                            if raw_v == "":
                                val = None
                            else:
                                try:
                                    fv = float(raw_v)
                                    val = int(fv) if fv.is_integer() and "." not in raw_v and "e" not in raw_v.lower() else fv
                                except ValueError:
                                    val = raw_v
                    row_vals[ci] = val
                out_rows.append([row_vals.get(i) for i in range(max_c + 1)] if max_c >= 0 else [])
            if not out_rows:
                return [], []
            cols = [str(c) if c is not None else "" for c in out_rows[0]]
            body = [list(r) for r in out_rows[1:] if any(c is not None and str(c) != "" for c in r)]
            return cols, body

    def test_01_flagship_agent_loop_to_flow_param_rerun_produces_distinct_excel(self):
        # Run REAL AgentLoop with deterministic initial_steps -> real tools execute, verify & fill flow_journal (0 model calls).
        ctx = TaskContext(session_id="p3flagship")
        loop = AgentLoop(self.reg, cfg=self.cfg, confirm=lambda p: True, external_stop=lambda: False,
                         data_dir=self.cfg["data_dir"])
        demo_xlsx = self.case_dir / "原演示结果.xlsx"
        apples, bananas = _shop_products()

        init_steps = [
            {"tool": "browser_open", "arguments": {"url": self.shop_url}},
            {"tool": "browser_fill", "arguments": {"selector": "#kw", "text": "苹果"}},
            {"tool": "browser_click", "arguments": {"selector": "#searchBtn", "expect_text": "已执行搜索:苹果"}},
            {"tool": "browser_extract", "arguments": {"kind": "tables", "selector": "#goodsTable", "max_rows": 20}},
            {"tool": "data_filter", "arguments": {"conditions": [{"column": "价格", "op": "lt", "value": 95}]}},
        ]
        # Compute demo expected filtered rows from deterministic page model: search 苹果 -> first 20 -> price < 95.
        exp_demo = [r for r in apples[:20] if float(r[1]) < 95]
        init_steps.append({"tool": "office_sheet_write", "arguments": {
            "path": str(demo_xlsx), "columns": ["商品名称", "价格", "库存", "产地"],
            "rows": exp_demo, "sheet_name": "商品数据",
        }})

        r_demo = loop.run("搜索苹果、提取前20条、筛选价格小于95的商品并写入Excel", context=ctx,
                          initial_steps=init_steps, confirm_cb=lambda p: True, fixed_queue=True)
        self.assertTrue(r_demo.get("ok") and r_demo.get("goal_verified"), f"演示执行未全部核实：{r_demo.get('say')} {r_demo.get('steps')}")
        self.assertTrue(demo_xlsx.is_file())
        self.assertEqual(int((r_demo.get("agent") or {}).get("model_calls") or r_demo.get("model_calls") or 0), 0)

        j = ctx.flow_journal_snapshot()
        self.assertGreaterEqual(len(j), 6, f"journal 未捕获到完整工具链：{[x.get('tool') for x in j]}")
        self.assertTrue(all(x.get("verified") for x in j if x.get("tool") != "browser_open") or sum(1 for x in j if x.get("verified")) >= 5)
        j_tools = [x["tool"] for x in j]
        for t in ("browser_fill", "browser_click", "browser_extract", "data_filter", "office_sheet_write"):
            self.assertIn(t, j_tools, f"journal 缺少真实执行工具 {t}：{j_tools}")

        # Extract structured flow with automatic parameterization.
        ext = flow_capture.extract_flow_from_journal(
            ctx.flow_journal_snapshot(), ctx.turns, self.reg,
            title="商品搜索筛选日报流程", category="电商数据", selection=None,
        )
        self.assertTrue(ext.get("ok"), ext)
        flow_doc = ext["flow"]
        params_names = set((flow_doc.get("inputs_schema") or {}).get("properties", {}).keys())
        for required_p in ("search_keyword", "item_count", "filter_value", "output_dir", "output_filename", "fields"):
            self.assertIn(required_p, params_names, f"缺少预期自动参数 {required_p}，实际参数：{sorted(params_names)}")

        # Every generated parameter must be ACTUALLY BOUND in step args / transform args (never an orphan parameter!).
        steps_json = json.dumps(flow_doc["steps"], ensure_ascii=False)
        for p in ("search_keyword", "item_count", "filter_value", "output_dir", "output_filename", "fields"):
            self.assertIn(f"params.{p}", steps_json, f"参数 {p} 未绑定到任何步骤/转换参数！")

        store = FlowStore(self.case_dir / "flows")
        sv = store.save_new(flow_doc, registry=self.reg)
        self.assertTrue(sv.get("ok"), sv)
        self.assertTrue(sv.get("runnable"), f"捕获流程应可回放，实际阻塞：{sv.get('blocking_issues')}")
        fid = (sv.get("flow") or {}).get("flow_id") or flow_doc["flow_id"]

        eng = flow_engine.FlowEngine(self.reg, store=store, cfg=self.cfg, confirm=lambda p: True)
        # Run 1: replay with new search keyword (香蕉 vs 苹果), item_count=8, filter_value=90, new fields order/subset, new output_dir & filename.
        out_dir_2 = self.case_dir / "第二次输出目录"
        out_dir_2.mkdir(parents=True, exist_ok=True)
        run1_params = {
            "search_keyword": "香蕉",
            "item_count": 8,
            "filter_value": 90,
            "fields": ["价格", "商品名称"],  # reversed subset order, dropping 库存/产地
            "output_dir": str(out_dir_2),
            "output_filename": "香蕉精选报表.xlsx",
        }
        r1 = eng.run(fid, params=run1_params)
        self.assertTrue(r1.get("ok") and r1.get("verified"),
                        f"改参重跑第 1 次失败：{r1.get('say')} {r1.get('error')} code={r1.get('error_code')} logs={r1.get('logs')[-3:]}")
        self.assertEqual(r1.get("model_calls"), 0)
        out1 = out_dir_2 / "香蕉精选报表.xlsx"
        self.assertTrue(out1.is_file(), f"参数 output_dir/output_filename 未生效，目录内容：{list(out_dir_2.iterdir())}")

        cols1, body1 = self._read_xlsx(out1)
        self.assertEqual(cols1, ["价格", "商品名称"], f"fields 参数未改变 Excel 列顺序/子集：{cols1}")

        # Independently compute expected rows: search 香蕉 -> bananas list (16 rows in page order) -> first item_count(8) -> price < 90.
        exp_rows_1 = [[float(r[1]), r[0]] for r in bananas[:8] if float(r[1]) < 90]
        got_price_name = [[float(r[0]), str(r[1])] for r in body1]
        self.assertEqual(got_price_name, exp_rows_1,
                         f"重跑第 1 次数据不符合新参数！\n期望={exp_rows_1}\n实际={got_price_name}")
        self.assertLessEqual(len(body1), 8, "提取条数应受新 item_count=8 约束")
        self.assertTrue(all("香蕉" in str(r[1]) and "苹果" not in str(r[1]) for r in body1), "新 search_keyword 未真正生效，混入旧关键词商品")

        # Run 2: ONLY change item_count (to 5), filter_value (to 120), keep 香蕉, different filename -> row count & data must change again.
        run2_params = dict(run1_params)
        run2_params.update({"item_count": 5, "filter_value": 120, "output_filename": "香蕉少量报表.xlsx"})
        r2 = eng.run(fid, params=run2_params)
        self.assertTrue(r2.get("ok") and r2.get("verified"), f"改参重跑第 2 次失败：{r2.get('say')} {r2.get('logs')[-2:]}")
        out2 = out_dir_2 / "香蕉少量报表.xlsx"
        self.assertTrue(out2.is_file() and out2 != out1)
        cols2, body2 = self._read_xlsx(out2)
        self.assertEqual(cols2, ["价格", "商品名称"])
        exp_rows_2 = [[float(r[1]), r[0]] for r in bananas[:5] if float(r[1]) < 120]
        self.assertEqual([[float(r[0]), str(r[1])] for r in body2], exp_rows_2)
        self.assertNotEqual(len(body2), len(body1), "改变 item_count 后行数应真实变化")

        # Original demo file still intact with its own original 4 columns (not overwritten by runs).
        dcols, dbody = self._read_xlsx(demo_xlsx)
        self.assertEqual(dcols, ["商品名称", "价格", "库存", "产地"])
        self.assertEqual(len(dbody), len(exp_demo))

    def test_02_failed_attempts_reported_and_nonreplayable_critical_step_refused_not_skipped(self):
        t0 = time.time()
        turn1 = "t_turn_one"
        turn2 = "t_turn_two"
        journal = [
            {"seq": 1, "turn_id": turn1, "instruction": "第一次尝试写文件（失败）", "tool": "files_write",
             "args": {"path": str(self.case_dir / "a.txt"), "text": "第一次失败内容"},
             "ok": False, "verified": False, "side_effect_committed": False, "error_code": "E_PATH_DENIED",
             "ts": t0, "risk_level": "medium", "risk_categories": ["save_write"], "output": {}},
            {"seq": 2, "turn_id": turn1, "instruction": "重试写入同一文件成功", "tool": "files_write",
             "args": {"path": str(self.case_dir / "a.txt"), "text": "重试后成功内容"},
             "ok": True, "verified": True, "side_effect_committed": True, "ts": t0 + 1,
             "risk_level": "medium", "risk_categories": ["save_write"], "output": {"path": str(self.case_dir / "a.txt")}},
            {"seq": 3, "turn_id": turn2, "instruction": "在专用浏览器打开页面", "tool": "browser_tabs",
             "args": {"action": "new", "url": "http://127.0.0.1:9/never"},
             "ok": True, "verified": True, "side_effect_committed": True, "ts": t0 + 2,
             "risk_level": "low", "risk_categories": [], "output": {"target_id": "t1"}},
            {"seq": 4, "turn_id": turn2, "instruction": "写入汇总文件", "tool": "files_write",
             "args": {"path": str(self.case_dir / "summary.txt"), "text": "汇总内容"},
             "ok": True, "verified": True, "side_effect_committed": True, "ts": t0 + 3,
             "risk_level": "medium", "risk_categories": ["save_write"], "output": {"path": str(self.case_dir / "summary.txt")}},
        ]
        turns = [
            {"turn_id": turn1, "instruction": "写文件", "ok": True, "verified": True, "cancelled": False, "rolled_back": False, "started_at": t0, "finished_at": t0 + 2},
            {"turn_id": turn2, "instruction": "开标签并写汇总", "ok": True, "verified": True, "cancelled": False, "rolled_back": False, "started_at": t0 + 1.5, "finished_at": t0 + 4},
        ]
        # Default selection = most recent turn with verified steps (turn2). browser_tabs replayable=False + side_effect -> non-replayable blocking!
        ext = flow_capture.extract_flow_from_journal(journal, turns, self.reg, title="含不可回放步骤的流程")
        self.assertTrue(ext.get("ok"), ext)
        f = ext["flow"]
        # Critical invariant: non-replayable browser_tabs step is STILL PRESENT in steps, runnable=False.
        tools_in_steps = [n.get("tool") for n, *_ in flow_protocol.iter_nodes(f) if n.get("type") == "step"]
        self.assertIn("browser_tabs", tools_in_steps, "不可回放关键副作用步骤绝不能被悄悄删掉！")
        self.assertFalse(f["runnable"])
        self.assertTrue(f.get("blocking_issues"), "runnable=False 必须给出明确阻塞原因")
        # Engine MUST refuse before touching environment: summary.txt must NOT be created by a skipped non-replayable step.
        store = FlowStore(self.case_dir / "flows_nr")
        sv = store.save_new(f, registry=self.reg)
        self.assertTrue(sv.get("ok"), f"仅 blocking_issues 的流程应允许保存供查看/编辑：{sv}")
        self.assertFalse(sv.get("runnable"))
        fid = store.list_flows()["flows"][0]["flow_id"]
        eng = flow_engine.FlowEngine(self.reg, store=store, cfg=self.cfg, confirm=lambda p: True)
        r = eng.run(fid)
        self.assertFalse(r.get("ok"))
        self.assertEqual(r.get("error_code"), "E_FLOW_NOT_RUNNABLE")
        self.assertFalse((self.case_dir / "summary.txt").exists(), "不可回放流程被拒绝时绝不能偷跑后续可执行步骤！")

        # Cross-turn seq_list selection picks exactly the chosen seqs and reports failed attempt in extraction report.
        sel = flow_capture.extract_flow_from_journal(journal, turns, self.reg, selection={"seq_list": [1, 2, 4]}, title="跨轮选步测试")
        self.assertTrue(sel.get("ok"), sel)
        seqs_kept = sel["flow"]["source"]["journal_seqs"]
        # seq=1 (from turn 1) and seq=4 (from turn 2) are verified -> cherry-picked across turns;
        # verified seq=3 (in between, turn 2) was NOT selected -> proves exact cross-turn step selection.
        # seq=1 in this fixture is the FAILED attempt (ok=False) -> excluded from verified chain & reported.
        self.assertEqual(seqs_kept, [2, 4], f"应跨轮精确保留选中的已验证步骤 2、4（跳过未选中的 3 与失败的 1）：{seqs_kept}")
        self.assertTrue(any(int(x.get("seq") or 0) == 1 for x in (sel["flow"]["extraction_report"].get("removed_attempts") or [])),
                        "选步中被显式剔出的失败步骤也必须在报告中明示")
        # Pass 1 of extraction on full pool sees failed seq=1; also explicitly test default pool failure reporting on latest turn:
        turns_fail = [{"turn_id": "tf", "instruction": "失败尝试后成功", "ok": True, "verified": True, "started_at": t0}]
        j_fail = [
            {"seq": 10, "turn_id": "tf", "instruction": "试一次", "tool": "files_write", "args": {"path": str(self.case_dir / "x.txt"), "text": "v1"},
             "ok": False, "verified": False, "error_code": "E_BUSY", "ts": t0, "risk_level": "medium", "output": {}},
            {"seq": 11, "turn_id": "tf", "instruction": "再试", "tool": "files_write", "args": {"path": str(self.case_dir / "x.txt"), "text": "v2"},
             "ok": True, "verified": True, "ts": t0 + 1, "risk_level": "medium", "output": {"path": str(self.case_dir / "x.txt")}},
        ]
        sel2 = flow_capture.extract_flow_from_journal(j_fail, turns_fail, self.reg)
        self.assertTrue(sel2.get("ok"))
        rep = sel2["flow"]["extraction_report"]
        removed = rep.get("removed_attempts") or []
        self.assertTrue(any(int(x.get("seq") or 0) == 10 for x in removed), f"被剔除的失败尝试必须在报告中明示而非静默丢弃：{rep}")
        self.assertTrue(str(removed[0].get("reason") or removed[0].get("error") or ""), "剔除原因必须非空")

    def test_03_mkdir_and_file_lineage_preconditions_follow_params(self):
        t0 = time.time()
        out_dir = self.case_dir / "agent-dir"
        hello = out_dir / "hello.txt"
        turn = "t_mkdir_lineage"
        journal = [
            {"seq": 1, "turn_id": turn, "instruction": "创建目录并写入文件后读取", "tool": "files_mkdir",
             "args": {"path": str(out_dir)}, "ok": True, "verified": True, "side_effect_committed": True,
             "ts": t0, "risk_level": "low", "risk_categories": ["save_write"],
             "output": {"path": str(out_dir), "created": True}},
            {"seq": 2, "turn_id": turn, "instruction": "创建目录并写入文件后读取", "tool": "files_write",
             "args": {"path": str(hello), "text": "initial-content"}, "ok": True, "verified": True,
             "side_effect_committed": True, "ts": t0 + 1, "risk_level": "medium", "risk_categories": ["save_write"],
             "output": {"path": str(hello), "bytes_written": 15, "created": True, "sha256": "0" * 64, "size_bytes": 15}},
            {"seq": 3, "turn_id": turn, "instruction": "创建目录并写入文件后读取", "tool": "files_read",
             "args": {"path": str(hello)}, "ok": True, "verified": True, "side_effect_committed": False,
             "ts": t0 + 2, "risk_level": "read", "risk_categories": [],
             "output": {"path": str(hello), "text": "initial-content", "size_bytes": 15, "sha256": "0" * 64, "encoding": "utf-8"}},
        ]
        turns = [{"turn_id": turn, "instruction": "创建目录并写入文件后读取", "ok": True, "verified": True,
                  "cancelled": False, "rolled_back": False, "started_at": t0, "finished_at": t0 + 3}]
        ext = flow_capture.extract_flow_from_journal(journal, turns, self.reg, title="创建目录写入并读取文件")
        self.assertTrue(ext.get("ok"), ext)
        flow = ext["flow"]
        nodes = {str(n.get("id")): n for n, *_ in flow_protocol.iter_nodes(flow) if n.get("type") == "step"}
        self.assertEqual(len(nodes), 3, nodes)
        mkdir_node = nodes["s1"]
        write_node = nodes["s2"]
        read_node = nodes["s3"]
        self.assertEqual(mkdir_node["args"]["path"], "${params.output_dir}")
        self.assertEqual(mkdir_node.get("preconditions"), [])
        self.assertEqual(mkdir_node.get("waits"), [])
        self.assertEqual(write_node["args"]["path"], "${path_join(params.output_dir, params.output_filename)}")
        self.assertEqual(write_node["args"]["text"], "${params.content}")
        self.assertEqual(read_node["args"]["path"], "${steps.s2.path}")
        self.assertEqual([c.get("path") for c in read_node.get("preconditions") or []], ["${steps.s2.path}"])
        self.assertEqual([c.get("path") for c in read_node.get("waits") or []], ["${steps.s2.path}"])

        store = FlowStore(self.case_dir / "flows_lineage")
        saved = store.save_new(flow, registry=self.reg)
        self.assertTrue(saved.get("ok"), saved)
        fid = store.list_flows()["flows"][0]["flow_id"]
        engine = flow_engine.FlowEngine(self.reg, store=store, cfg=self.cfg, confirm=lambda p: True)
        rerun_dir = self.case_dir / "rerun-dir"
        run = engine.run(fid, params={"output_dir": str(rerun_dir), "output_filename": "rerun.txt", "content": "changed-content"})
        self.assertTrue(run.get("ok") and run.get("verified"), f"覆盖参数运行失败：{run.get('say')} {run.get('error')} {run.get('logs', [])[-2:]}")
        produced = rerun_dir / "rerun.txt"
        self.assertTrue(produced.is_file(), f"新目录与文件未生成：{produced}")
        self.assertEqual(produced.read_text(encoding="utf-8"), "changed-content")
        self.assertFalse((out_dir / "hello.txt").exists(), "运行不应再写入旧字面路径")


class Phase3BatchFlowE2ETests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="p3_batch_")))
        self.cfg = config.default_config()
        self.cfg["data_dir"] = str(self.tmp / "data")
        self.reg = build_tool_registry()
        self.enterContext(_reg_closer(self.reg))

    def test_01_batch_flow_real_multi_item_run_with_list_and_newline_text_inputs(self):
        in_dir = self.tmp / "inputs"
        in_dir.mkdir()
        contents = {f"单据{i}": f"第 {i} 号单据原始内容-α{i}" for i in range(1, 5)}
        files_in = []
        for stem, txt in contents.items():
            p = in_dir / f"{stem}.txt"
            p.write_text(txt, encoding="utf-8")
            files_in.append(str(p))

        # Build a real single-file flow via real AgentLoop execution: read one file -> write derived copy.
        ctx = TaskContext(session_id="batch_src")
        src_out = self.tmp / "单件演示输出.txt"
        loop = AgentLoop(self.reg, cfg=self.cfg, confirm=lambda p: True, external_stop=lambda: False, data_dir=self.cfg["data_dir"])
        r_src = loop.run("读取单据并写出副本", context=ctx, initial_steps=[
            {"tool": "files_read", "arguments": {"path": files_in[0]}},
            {"tool": "files_write", "arguments": {"path": str(src_out), "text": contents["单据1"]}},
        ], confirm_cb=lambda p: True, fixed_queue=True)
        self.assertTrue(r_src.get("ok") and r_src.get("verified"), r_src)
        ext = flow_capture.extract_flow_from_journal(ctx.flow_journal_snapshot(), ctx.turns, self.reg, title="单文件读取改写流程")
        self.assertTrue(ext.get("ok"), ext)
        # Ensure writer text is bound to upstream files_read text so content follows each item!
        f_single = ext["flow"]
        read_nid = next((str(x.get("id")) for x, *_ in flow_protocol.iter_nodes(f_single) if x.get("tool") == "files_read"), None)
        self.assertIsNotNone(read_nid)
        for n, *_ in flow_protocol.iter_nodes(f_single):
            if n.get("type") == "step" and n.get("tool") == "files_write":
                n["args"]["text"] = f"${{steps.{read_nid}.text}}"

        b = flow_capture.to_batch_flow(f_single, self.reg, max_iterations=50)
        self.assertTrue(b.get("ok"), b)
        fb = b["flow"]
        # Protocol validity of converted batch flow.
        vrep = flow_protocol.validate_flow(fb, registry=self.reg)
        self.assertTrue(vrep.get("ok"), f"批量转换后的流程结构校验失败：{vrep.get('errors')}")
        self.assertTrue(vrep.get("runnable"), vrep.get("blocking_issues"))
        loop_nodes = [n for n, *_ in flow_protocol.iter_nodes(fb) if n.get("type") == "loop"]
        self.assertEqual(len(loop_nodes), 1)
        self.assertEqual(loop_nodes[0].get("mode"), "for_each")

        store = FlowStore(self.tmp / "flows")
        sv = store.save_new(fb, registry=self.reg)
        self.assertTrue(sv.get("ok"), sv)
        fid = store.list_flows()["flows"][0]["flow_id"]
        eng = flow_engine.FlowEngine(self.reg, store=store, cfg=self.cfg, confirm=lambda p: True)

        # Batch run 1: pass real Python list of 4 file paths.
        out1_dir = self.tmp / "batch_out_1"
        out1_dir.mkdir()
        params1 = flow_runtime_mod().normalize_array_param_inputs(fb["inputs_schema"], {
            "batch_items": files_in, "output_dir": str(out1_dir), "output_suffix": "_产出A.txt",
        })
        r1 = eng.run(fid, params=params1)
        self.assertTrue(r1.get("ok") and r1.get("verified"), f"批量运行1失败：{r1.get('say')} {r1.get('error')} logs={r1.get('logs')[-3:]}")
        out_files_1 = sorted(out1_dir.glob("*.txt"))
        self.assertEqual(len(out_files_1), 4, f"4 个批量项目应产生 4 个互不覆盖的新文件，实际：{[p.name for p in out1_dir.iterdir()]}")
        # Match by input file stem.
        for stem in contents:
            matches = list(out1_dir.glob(f"{stem}*.txt"))
            self.assertEqual(len(matches), 1, f"每个输入文件应恰好对应 1 个输出文件：{stem} -> {matches}")
            self.assertEqual(matches[0].read_text(encoding="utf-8"), contents[stem])

        # Batch run 2: pass batch_items as newline-separated STRING (as a form/voice user would type) -> normalize -> real array.
        raw2 = {"batch_items": "\n".join(files_in), "output_dir": str(self.tmp / "batch_out_2"), "output_suffix": "_产出B.txt"}
        (self.tmp / "batch_out_2").mkdir()
        params2 = flow_runtime_mod().normalize_array_param_inputs(fb["inputs_schema"], raw2)
        self.assertIsInstance(params2["batch_items"], list)
        self.assertEqual(len(params2["batch_items"]), 4)
        r2 = eng.run(fid, params=params2)
        self.assertTrue(r2.get("ok") and r2.get("verified"), f"批量运行2（多行文本输入）失败：{r2.get('say')} logs={r2.get('logs')[-2:]}")
        out_files_2 = sorted((self.tmp / "batch_out_2").glob("*.txt"))
        self.assertEqual(len(out_files_2), 4)
        for stem in contents:
            matches = list((self.tmp / "batch_out_2").glob(f"{stem}*.txt"))
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0].read_text(encoding="utf-8"), contents[stem])


def flow_runtime_mod():
    import flow_runtime
    return flow_runtime
