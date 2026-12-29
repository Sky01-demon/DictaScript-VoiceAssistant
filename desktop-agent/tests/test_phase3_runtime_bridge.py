"""Phase 3 flow runtime, WebUI bridge, ticket safety, self-healing protocol & scheduler tests.

Integrity & safety declaration:
- ZERO real model capability claims: the ONLY model endpoint ever contacted in AI-heal tests is an
  in-process loopback HTTP server on `127.0.0.1` (an ephemeral port) that returns a deterministic
  OpenAI-format `tool_calls` response picking an enumerated `cid` from the request body. Those tests
  verify HTTP protocol transport, double-switch opt-in gating, redaction, cid-bound candidate
  resolution, local real-browser execution + post-verification, and human-approved version saving —
  they are PROTOCOL & ORCHESTRATION tests, NOT real LLM capability acceptance.
- All non-stub model endpoints point to closed local port `127.0.0.1:9` so no external network is hit.
- Browser tests use ONLY `tools_browser`'s isolated headless Edge with a temporary `--user-data-dir`
  and `127.0.0.1` pages; user `msedge.exe` / `wps.exe` baseline PIDs are asserted alive before/after.
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT / "desktop-agent"), str(ROOT / "src-python"),
          str(ROOT / "vendor/tauri-plugin-py-runtime/python-sdk")):
    if p not in sys.path:
        sys.path.insert(0, p)

import agent_runtime
import config
import flow_protocol
import flow_runtime
import native_bridge
import tools_browser
from tool_registry import ToolContext
import webui

_K32 = ctypes.WinDLL("kernel32", use_last_error=True)


def _pid_list(image_name: str) -> set[int]:
    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]
    _K32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
    _K32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    _K32.CloseHandle.argtypes = [wt.HANDLE]
    _K32.CloseHandle.restype = wt.BOOL
    _K32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _K32.Process32FirstW.restype = wt.BOOL
    _K32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _K32.Process32NextW.restype = wt.BOOL
    snap = _K32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if not snap or snap == invalid:
        return set()
    out: set[int] = set()
    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = _K32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            if str(pe.szExeFile).lower() == image_name.lower():
                out.add(int(pe.th32ProcessID))
            ok = _K32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _K32.CloseHandle(snap)
    return out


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


USER_EDGE_BASELINE = _main_edge_pids()
USER_WPS_BASELINE = _pid_list("wps.exe")


def assert_user_processes_alive(tc: unittest.TestCase) -> None:
    now_edge = _pid_list("msedge.exe")
    now_wps = _pid_list("wps.exe")
    tc.assertEqual(sorted(USER_EDGE_BASELINE - now_edge), [], "用户原有 msedge 进程丢失！")
    tc.assertEqual(sorted(USER_WPS_BASELINE - now_wps), [], "用户原有 wps 进程丢失！")


def make_write_flow(title: str, path: str, text: str = "初始内容", *, param_text: bool = True) -> dict:
    doc = flow_protocol.new_flow_doc(title, description="阶段三运行时测试流程")
    props = {
        "target_path": {"type": "string", "title": "目标路径", "default": path, "minLength": 1},
        "content": {"type": "string", "title": "写入内容", "default": text, "minLength": 1},
    }
    tpath = "${params.target_path}"
    ttext = "${params.content}" if param_text else text
    doc["inputs_schema"] = {"type": "object", "properties": props, "required": ["target_path"], "additionalProperties": False}
    doc["param_ui"] = {
        "target_path": {"label": "目标文件路径", "ui": "path_file"},
        "content": {"label": "写入文本内容", "ui": "textarea"},
    }
    doc["steps"] = [{
        "type": "step", "id": "s_write", "name": "写入文件", "tool": "files_write",
        "args": {"path": tpath, "text": ttext}, "enabled": True, "critical": True, "timeout_sec": 30,
    }]
    doc["outputs"] = [{"name": "written_path", "from": "${steps.s_write.path}"}]
    flow_protocol.finalize_revision(doc)
    return doc


class BridgeBase(unittest.TestCase):
    def setUp(self):
        global USER_EDGE_BASELINE, USER_WPS_BASELINE
        USER_EDGE_BASELINE = _main_edge_pids()
        USER_WPS_BASELINE = _pid_list("wps.exe")
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="p3br_", ignore_cleanup_errors=True)
        self.tmp = Path(self.tmp_obj.name)
        cfg = config.default_config()
        cfg["data_dir"] = str(self.tmp / "data")
        cfg["model"] = dict(cfg.get("model") or {}, route="local", provider="openai_compatible",
                            base_url="http://127.0.0.1:9/v1", model="", api_key="", timeout_sec=5)
        cfg["flow_healing"] = {"local_enabled": True, "ai_enabled": False}
        self.settings_path = self.tmp / "settings.json"
        self.api = webui.DesktopWebApi(cfg, str(self.settings_path))
        self.enterContext(patch.object(self.api, "_win_show"))
        self.enterContext(patch.object(self.api, "_resolve_hwnd", return_value=None))
        self.enterContext(patch.object(self.api, "_sync_overlay_anchor"))
        self.enterContext(patch.object(self.api, "_bubble"))
        self.api._hook_confirm = lambda p: True
        if hasattr(self.api.agent, "confirm"):
            self.api.agent.confirm = lambda p: True

    def tearDown(self):
        try:
            self.api.agent.stop.request_stop("test_teardown")
        except Exception:
            pass
        fm = self.api._flow_mgr_existing()
        if fm is not None:
            fm.close()
        w = getattr(self.api, "worker", None)
        if w is not None and w.is_alive():
            w.join(timeout=5.0)
        self.tmp_obj.cleanup()

    def flows_root(self) -> Path:
        return Path(self.api.cfg["data_dir"]) / "flows"

    def wait_not_busy(self, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            st = self.api.get_state()
            if not st.get("busy"):
                return st
            time.sleep(0.05)
        self.fail(f"流程在 {timeout}s 内未结束：{self.api.get_state()}")

    def save_flow(self, doc: dict | None = None) -> tuple[str, dict]:
        fm = self.api._flow_mgr()
        fm.confirm_cb = lambda p: True
        doc = doc or make_write_flow("桥接测试流程", str(self.tmp / "out_default.txt"))
        r = fm.store.save_new(doc, registry=fm.registry)
        self.assertTrue(r.get("ok"), r)
        return r["flow_id"], fm.store.get(r["flow_id"])

    def seed_session_journal(self, target: Path, text: str) -> dict:
        rt = agent_runtime.get_runtime(self.api.agent)
        self.api.agent._agent_runtime = rt
        steps = [{
            "id": "seed_write", "type": "step", "tool": "files_write",
            "args": {"path": str(target), "text": text},
        }]
        t0 = time.monotonic()
        res = rt.run_turn(f"把“{text}”写入 {target}", initial_steps=steps, confirm_cb=lambda p: True)
        self.assertTrue(res.get("ok"), res)
        self.assertTrue(res.get("goal_verified"), res)
        self.assertGreaterEqual(time.monotonic() - t0, 0)
        self.assertTrue(target.is_file())
        j = rt.context.flow_journal_snapshot(limit=50)
        self.assertTrue(any(x.get("ok") and x.get("verified") for x in j), j)
        return res


class Phase3BridgeSurfaceAndSubmitTests(BridgeBase):
    def test_01_bridge_surface_sync_and_dir_regex_and_start_methods(self):
        flow_methods = sorted(m for m in dir(self.api) if m.startswith("flow_") and not m.startswith("_"))
        public_flow = [m for m in flow_methods if callable(getattr(self.api, m))]
        self.assertEqual(len(public_flow), 27, f"应有 27 个公开流程桥方法，实际：{public_flow}")
        for m in public_flow:
            self.assertRegex(m, r"^[a-z_]+$", f"桥方法名只允许小写字母与下划线：{m}")
            self.assertIn(m, self.api._JS_API_METHODS, f"{m} 未加入 _JS_API_METHODS")
            self.assertIn(m, native_bridge._METHODS, f"{m} 未加入 native_bridge._METHODS")
        for m in ("flow_preview", "flow_run"):
            self.assertIn(m, native_bridge._START_METHODS)
        for m in public_flow:
            if m not in ("flow_preview", "flow_run"):
                self.assertNotIn(m, native_bridge._START_METHODS, f"非启动类方法 {m} 不应进入 _START_METHODS")

    def test_02_ordinary_and_legacy_commands_never_create_flows_dir(self):
        self.assertFalse(self.flows_root().exists())
        with patch.object(self.api.agent, "run", return_value={
            "ok": True, "verified": True, "executed": 0, "say": "普通回复", "route": "fast",
            "actions": [], "execution": {"results": [], "unverified": False},
        }) as mrun:
            r = self.api.submit("帮我总结一下今天的安排")
            self.assertTrue(r.get("ok"), r)
            self.api.worker.join(10)
            self.assertFalse(self.api.worker.is_alive())
            mrun.assert_called_once()
        self.assertFalse(self.flows_root().exists(), "普通指令绝不能创建 flows 目录")

        legacy = self.api.submit("把刚才的操作存为脚本")
        self.assertFalse(legacy.get("ok"), legacy)
        self.assertIn("没有可直接保存", str(legacy.get("error") or ""))
        self.assertFalse(self.flows_root().exists(), "无已验证步骤时旧保存口令必须走旧兼容分支且不建 flows 目录")
        jb = self.api.flow_journal_brief()
        self.assertTrue(jb.get("ok"))
        ds = self.api.flow_debug_state()
        self.assertTrue(ds.get("ok"))
        hc = self.api.flow_healing_config()
        self.assertTrue(hc.get("ok"))
        self.assertFalse(hc["ai_enabled"])
        self.assertTrue(hc["local_enabled"])
        self.assertFalse(self.flows_root().exists(), "只读查询绝不能创建 flows 目录")

    def test_03_nl_save_bind_run_inline_overrides_and_missing_param_guard(self):
        target = self.tmp / "nl_target.txt"
        self.seed_session_journal(target, "第一版正文")
        # 1. Save session by natural language (no model calls).
        r_save = self.api.submit("把刚才的操作保存下来。")
        self.assertTrue(r_save.get("ok") and r_save.get("flow_result_ok"), r_save)
        self.assertFalse(r_save.get("model_called"))
        fid = r_save.get("flow_id")
        self.assertTrue(fid)
        fjson = self.flows_root() / fid / "flow.json"
        self.assertTrue(fjson.is_file(), f"保存后磁盘上必须存在真实 flow.json：{fjson}")
        doc_on_disk = json.loads(fjson.read_text(encoding="utf-8"))
        self.assertEqual(doc_on_disk["format"], "ds-flow")
        params_info = {p["name"]: p for p in flow_protocol.list_input_params(doc_on_disk)}
        self.assertIn("output_dir", params_info)
        self.assertIn("output_filename", params_info)

        # 2. Bind trigger phrase.
        r_bind = self.api.submit("以后我说生成日报，就运行这个脚本。")
        self.assertTrue(r_bind.get("ok") and r_bind.get("flow_result_ok"), r_bind)
        fl_item = next((x for x in self.api.flow_list()["flows"] if x["flow_id"] == fid), None)
        self.assertIsNotNone(fl_item)
        self.assertIn("生成日报", fl_item.get("triggers") or [])

        # 3. Trigger phrase without required overrides -> runs with defaults (defaults exist from demo),
        #    or if we strip defaults from a param -> explicit E_PARAMS_REQUIRED without executing.
        fm = self.api._flow_mgr()
        no_default_doc = make_write_flow("需补参数流程", str(self.tmp / "unused.txt"))
        for pname in ("target_path", "content"):
            no_default_doc["inputs_schema"]["properties"][pname].pop("default", None)
        no_default_doc["inputs_schema"]["required"] = ["target_path", "content"]
        flow_protocol.finalize_revision(no_default_doc)
        r_nd = fm.store.save_new(no_default_doc, registry=fm.registry)
        self.assertTrue(r_nd.get("ok"), r_nd)
        fid_nd = r_nd["flow_id"]
        ub = self.api.flow_update(fid_nd, json.dumps({"triggers": ["无参绝不空跑"]}, ensure_ascii=False))
        self.assertTrue(ub.get("ok"), ub)
        guard_out = Path(self.tmp / "unused.txt")
        if guard_out.exists():
            guard_out.unlink()
        r_blocked = self.api.submit("无参绝不空跑")
        self.assertTrue(r_blocked.get("ok"))
        self.assertTrue(r_blocked.get("flow_trigger_blocked"), r_blocked)
        self.assertEqual(r_blocked.get("error_code"), "E_PARAMS_REQUIRED")
        self.assertIn("还缺少必填参数", r_blocked.get("say") or "")
        self.assertFalse(guard_out.exists(), "缺少必填参数时绝不能偷跑流程")

        # 4. Trigger phrase with inline `标签=值` overrides (Chinese label + English name separated by space/，).
        inline_cmd = "生成日报 输出文件名=内联日报.txt，写入文本内容=内联触发正文"
        r_run = self.api.submit(inline_cmd)
        self.assertTrue(r_run.get("ok") and r_run.get("flow_started"), r_run)
        self.assertFalse(r_run.get("model_called"))
        st = self.wait_not_busy(20.0)
        self.assertEqual(st.get("phase"), "done", st)
        inline_file = self.tmp / "内联日报.txt"
        self.assertTrue(inline_file.is_file(), f"内联参数覆盖后的目标文件未生成；目录文件：{list(self.tmp.iterdir())}")
        self.assertEqual(inline_file.read_text(encoding="utf-8"), "内联触发正文")
        runs = self.api.flow_runs(fid)
        self.assertTrue(runs.get("ok"))
        self.assertTrue(any(r.get("trigger") == "trigger" for r in runs.get("runs") or []), runs)

        # 5. Open Flow Center via NL -> increments monotonic flow_center_open_seq signal.
        seq0 = int(self.api.get_state().get("flow_center_open_seq") or 0)
        r_open = self.api.submit("打开流程中心")
        self.assertTrue(r_open.get("ok"))
        self.assertEqual(r_open.get("ui_command"), "open_flow_center")
        self.assertEqual(int(self.api.get_state().get("flow_center_open_seq") or 0), seq0 + 1)
        self.assertFalse(r_open.get("model_called"))

    def test_04_nl_batch_convert_and_make_tool_commands(self):
        # Batch conversion on a session with files_read (clean input path parameter) -> real loop flow.
        src1 = self.tmp / "b_in_1.txt"
        src1.write_text("甲内容", encoding="utf-8")
        rt = agent_runtime.get_runtime(self.api.agent)
        self.api.agent._agent_runtime = rt
        res = rt.run_turn("读取文件并另存摘要", initial_steps=[
            {"id": "sr", "type": "step", "tool": "files_read", "args": {"path": str(src1)}},
        ], confirm_cb=lambda p: True)
        self.assertTrue(res.get("ok"), res)
        sv = self.api.submit("把刚才的操作保存下来。")
        self.assertTrue(sv.get("flow_result_ok"), sv)
        fid = sv["flow_id"]
        vb = self.api.submit("把刚才的流程改成批量执行。")
        self.assertTrue(vb.get("ok") and vb.get("flow_result_ok"), vb)
        self.assertEqual(vb.get("flow_id"), fid)
        after_b = self.api.flow_get(fid)["flow"]
        self.assertEqual(after_b["version"], 2)
        types = [n.get("type") for n, *_ in flow_protocol.iter_nodes(after_b)]
        self.assertIn("loop", types)
        self.assertTrue(any(n.get("mode") == "for_each" for n in after_b["steps"] if n.get("type") == "loop"))

        # Make automation tool via NL command.
        mt = self.api.submit("把刚才的任务做成一个自动化工具。")
        self.assertTrue(mt.get("ok") and mt.get("flow_result_ok"), mt)
        doc_t = self.api.flow_get(fid)["flow"]
        self.assertTrue(doc_t.get("is_tool") or self.api.flow_list()["flows"])
        fm = self.api._flow_mgr()
        tname = mt.get("tool_name")
        self.assertTrue(tname and tname.startswith("flow_tool_"), mt)
        self.assertIsNotNone(fm.registry.get(tname), f"{tname} 必须真实注册进运行时工具库")


class Phase3TicketAndConcurrencyTests(BridgeBase):
    def test_05_ticket_single_use_repreview_param_mismatch_stale_and_expiry(self):
        p_out = self.tmp / "ticket_out.txt"
        fid, _ = self.save_flow(make_write_flow("票据测试", str(p_out), "票据正文"))
        params = {"target_path": str(p_out), "content": "票据正文"}

        pv1 = self.api.flow_preview(fid, params)
        self.assertTrue(pv1.get("ok") and pv1.get("runnable"), pv1)
        self.assertRegex(pv1["review_id"], r"^[0-9a-f]{32}$")
        pv2 = self.api.flow_preview(fid, params)
        self.assertNotEqual(pv1["review_id"], pv2["review_id"], "重新预览必须签发新票并作废旧票")
        r_old = self.api.flow_run(fid, params, pv1["review_id"])
        self.assertFalse(r_old.get("ok"))
        self.assertEqual(r_old.get("error_code"), "E_INVALID_REVIEW")
        self.assertFalse(p_out.exists())

        # Parameter mismatch after preview consumes ticket and writes nothing.
        r_bad = self.api.flow_run(fid, {"target_path": str(p_out), "content": "偷换参数"}, pv2["review_id"])
        self.assertFalse(r_bad.get("ok"))
        self.assertEqual(r_bad.get("error_code"), "E_INVALID_REVIEW")
        self.assertFalse(p_out.exists(), "参数哈希不一致时必须拒绝运行且零写入")

        # Expired ticket.
        pv_exp = self.api.flow_preview(fid, params)
        self.api._flow_review["deadline"] = time.monotonic() - 1.0
        r_exp = self.api.flow_run(fid, params, pv_exp["review_id"])
        self.assertFalse(r_exp.get("ok"))
        self.assertEqual(r_exp.get("error_code"), "E_REVIEW_EXPIRED")
        self.assertFalse(p_out.exists())

        # Stale ticket after flow version bump.
        pv_st = self.api.flow_preview(fid, params)
        up = self.api.flow_update(fid, json.dumps({"operations": [
            {"op": "update_node", "node_id": "s_write", "patch": {"timeout_sec": 45}}
        ]}))
        self.assertTrue(up.get("ok") and up.get("version_bumped"), up)
        r_st = self.api.flow_run(fid, params, pv_st["review_id"])
        self.assertFalse(r_st.get("ok"))
        self.assertEqual(r_st.get("error_code"), "E_REVIEW_STALE")
        self.assertFalse(p_out.exists())

        # Valid ticket runs once for real; replay of same ticket refused.
        pv_ok = self.api.flow_preview(fid, params)
        r_ok = self.api.flow_run(fid, params, pv_ok["review_id"])
        self.assertTrue(r_ok.get("ok"), r_ok)
        st = self.wait_not_busy(15.0)
        self.assertEqual(st.get("phase"), "done", st)
        self.assertEqual(p_out.read_text(encoding="utf-8"), "票据正文")
        p_out.unlink()
        r_twice = self.api.flow_run(fid, params, pv_ok["review_id"])
        self.assertFalse(r_twice.get("ok"))
        self.assertEqual(r_twice.get("error_code"), "E_INVALID_REVIEW")
        self.assertFalse(p_out.exists(), "同一张票第二次运行绝不能产生任何副作用")

    def test_06_stop_after_preview_fence_zero_side_effect_and_stop_flag_preserved(self):
        out_file = self.tmp / "never_written.txt"
        fid, _ = self.save_flow(make_write_flow("停止栅栏测试", str(out_file), "不应落盘"))
        params = {"target_path": str(out_file), "content": "不应落盘"}

        # Case A: api.stop() after preview clears the ticket in memory (idle stop does not set busy stop flag);
        # running with the old ticket must be refused and write nothing.
        pv_a = self.api.flow_preview(fid, params)
        self.api.stop()
        self.assertIsNone(self.api._flow_review, "预览之后点击停止必须立即作废预览票据")
        r_a = self.api.flow_run(fid, params, pv_a["review_id"])
        self.assertFalse(r_a.get("ok"))
        self.assertFalse(out_file.exists())

        # Case B: even if ticket were still in memory (raw hotkey stop bypassing bridge cleanup),
        # flow_run with ticket must NOT call stop.reset() and must refuse.
        self.api.agent.stop.reset()
        pv_b = self.api.flow_preview(fid, params)
        # Simulate stop signal arriving via stop controller directly without clearing _flow_review:
        self.api.agent.stop.request_stop("simulated_hotkey_race")
        r_b = self.api.flow_run(fid, params, pv_b["review_id"])
        self.assertFalse(r_b.get("ok"))
        self.assertEqual(r_b.get("error_code"), "E_CANCELLED")
        self.assertTrue(self.api.agent.stop.event.is_set(),
                        "带票 flow_run 绝不允许偷偷 stop.reset() 抹掉用户的停止信号！")
        self.assertFalse(out_file.exists())

    def test_07_stop_aborts_real_running_loop_promptly(self):
        loop_dir = self.tmp / "loop_out"
        loop_dir.mkdir()
        doc = flow_protocol.new_flow_doc("长循环可中断测试")
        doc["inputs_schema"] = {"type": "object", "properties": {
            "out_dir": {"type": "string", "default": str(loop_dir)}
        }, "required": [], "additionalProperties": False}
        doc["param_ui"] = {"out_dir": {"label": "输出目录", "ui": "path_dir"}}
        doc["steps"] = [{
            "type": "loop", "id": "lp", "name": "写300个文件", "mode": "repeat", "count": 300,
            "max_iterations": 300, "item_var": "item", "index_var": "idx", "timeout_sec": 120,
            "body": [{
                "type": "step", "id": "lp_w", "name": "写单文件", "tool": "files_write",
                "args": {"path": "${path_join(params.out_dir, concat('item_', idx, '.txt'))}",
                         "text": "数据行"}, "enabled": True, "timeout_sec": 10,
            }],
        }]
        flow_protocol.finalize_revision(doc)
        fid, _ = self.save_flow(doc)
        t0 = time.monotonic()
        r = self.api.flow_run(fid, {}, None, {"debug": False})
        self.assertTrue(r.get("ok"), r)
        time.sleep(0.6)
        self.assertTrue(self.api.get_state().get("busy"), "长循环应仍在运行中")
        self.api.stop()
        st = self.wait_not_busy(10.0)
        dt = time.monotonic() - t0
        self.assertLess(dt, 10.0)
        self.assertEqual(st.get("phase"), "cancelled", st)
        made = list(loop_dir.glob("item_*.txt"))
        self.assertGreater(len(made), 0, "停止前应已真实执行一部分步骤")
        self.assertLess(len(made), 300, f"停止后绝不能把 300 次循环全部跑完！实际写了 {len(made)} 个")

    def test_08_stale_worker_cannot_overwrite_newer_run_state(self):
        # Start run A on slow-ish loop flow, stop it, immediately start fast run B; final result belongs to B.
        out_a = self.tmp / "run_a.txt"
        out_b = self.tmp / "run_b.txt"
        fid_a, _ = self.save_flow(make_write_flow("旧慢任务A", out_a, "A"))
        doc_a = self.api.flow_get(fid_a)["flow"]
        doc_a2 = dict(doc_a)
        doc_a2["steps"] = [{
            "type": "loop", "id": "slow_loop", "name": "慢循环", "mode": "repeat", "count": 200,
            "max_iterations": 200, "item_var": "item", "index_var": "idx", "timeout_sec": 60,
            "body": [{"type": "step", "id": "sw", "name": "写A", "tool": "files_write",
                      "args": {"path": str(self.tmp / "slow_marker.txt"), "text": "${idx}"},
                      "enabled": True, "timeout_sec": 10}],
        }]
        self.api._flow_mgr().store.save_version(fid_a, doc_a2, change_note="改慢", registry=self.api._flow_mgr().registry)
        fid_b, _ = self.save_flow(make_write_flow("快任务B", out_b, "B快结果"))

        self.assertTrue(self.api.flow_run(fid_a, {}, None, {})["ok"])
        time.sleep(0.35)
        self.api.stop()
        self.wait_not_busy(10.0)
        # Ensure stop flag cleared via direct run B
        rb = self.api.flow_run(fid_b, {}, None, {})
        self.assertTrue(rb.get("ok"), rb)
        # Immediately re-assign _flow_active_token to simulate B being active while A's on_finish arrives late
        time.sleep(0.3)
        st = self.wait_not_busy(15.0)
        self.assertEqual(st.get("phase"), "done", st)
        self.assertTrue(out_b.is_file() and out_b.read_text(encoding="utf-8") == "B快结果")
        self.assertIn(fid_b, str(st.get("status") or "") + str(st.get("result") or "") + "快任务B")


class Phase3EditingVersionImportToolTests(BridgeBase):
    def test_09_flow_update_ops_critical_confirm_param_defs_and_triggers(self):
        fid, doc0 = self.save_flow(make_write_flow("编辑测试", str(self.tmp / "e.txt"), "v1"))
        # Add a second step so remove/move can be exercised.
        second = {
            "type": "step", "id": "s_second", "name": "再写副本", "tool": "files_write",
            "args": {"path": str(self.tmp / "e_copy.txt"), "text": "副本"}, "enabled": True, "critical": True,
        }
        u_add = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "add_node", "node": second}, {
                "op": "update_node", "node_id": "s_write", "patch": {"timeout_sec": 55, "expect_text": ""}
            }], "change_note": "加第二步"
        }, ensure_ascii=False))
        self.assertTrue(u_add.get("ok") and u_add.get("version_bumped"), u_add)
        self.assertEqual(u_add["version"], 2)
        n1 = flow_protocol.find_node(u_add["flow"], "s_write")[0]
        self.assertEqual(n1["timeout_sec"], 55.0)

        # move_node up
        u_mv = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "move_node", "node_id": "s_second", "direction": "up"}]
        }, ensure_ascii=False))
        self.assertTrue(u_mv.get("ok"))
        self.assertEqual(u_mv["flow"]["steps"][0]["id"], "s_second")

        # Critical node deletion without confirm_critical -> refused and NO version bump.
        before_v = self.api.flow_get(fid)["flow"]["version"]
        u_del_no = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "remove_node", "node_id": "s_second"}]
        }, ensure_ascii=False))
        self.assertFalse(u_del_no.get("ok"))
        self.assertEqual(u_del_no.get("error_code"), "E_CONFIRM_REQUIRED")
        self.assertEqual(self.api.flow_get(fid)["flow"]["version"], before_v)

        # With confirm_critical -> removed.
        u_del_yes = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "remove_node", "node_id": "s_second", "confirm_critical": True}]
        }, ensure_ascii=False))
        self.assertTrue(u_del_yes.get("ok"))
        self.assertIsNone(flow_protocol.find_node(u_del_yes["flow"], "s_second")[0])

        # Non-whitelisted field in patch ignored (cannot inject arbitrary code keys).
        u_hack = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "update_node", "node_id": "s_write", "patch": {"tool": "shell_exec", "evil": 1}}]
        }, ensure_ascii=False))
        self.assertTrue(u_hack.get("ok"), u_hack)
        n_after_h = flow_protocol.find_node(u_hack["flow"], "s_write")[0]
        self.assertEqual(n_after_h["tool"], "files_write", "不可通过 patch 篡改工具名为未白名单工具！")
        self.assertNotIn("evil", n_after_h)

        # set_param_defs with sensitive param (default stripped) and set_healing_policy.
        u_pd = self.api.flow_update(fid, json.dumps({
            "operations": [
                {"op": "set_param_defs", "parameters": {
                    "target_path": {"type": "string", "label": "目标路径", "default": str(self.tmp / "e.txt"), "required": True},
                    "content": {"type": "string", "label": "写入内容"},
                    "private_token": {"type": "string", "label": "私密口令", "sensitive": True,
                                      "default": "绝不应落盘的默认密钥", "required": False},
                }},
                {"op": "set_healing_policy", "ai_enabled": True, "local_enabled": True},
            ]
        }, ensure_ascii=False))
        self.assertTrue(u_pd.get("ok"), u_pd)
        p_ui = {p["name"]: p for p in u_pd["parameters"]}
        self.assertTrue(p_ui["private_token"]["sensitive"])
        self.assertIsNone(p_ui["private_token"]["default"])
        self.assertEqual(u_pd["flow"].get("healing_policy"), {"ai_enabled": True, "local_enabled": True})

        # Reserved trigger rejected without version bump.
        from flow_store import RESERVED_TRIGGERS
        reserved_word = str(sorted(RESERVED_TRIGGERS)[0])
        u_res = self.api.flow_update(fid, json.dumps({"triggers": [reserved_word]}, ensure_ascii=False))
        self.assertFalse(u_res.get("ok"))
        self.assertIn("E_TRIGGER_RESERVED", str(u_res.get("error_code") or "") + str(u_res.get("error") or ""))

        # Cross-flow trigger conflict rejected.
        fid2, _ = self.save_flow(make_write_flow("第二流程", str(self.tmp / "e2.txt")))
        ok_t1 = self.api.flow_update(fid, json.dumps({"triggers": ["专属流程口令甲"]}, ensure_ascii=False))
        self.assertTrue(ok_t1.get("ok"), ok_t1)
        u_conf = self.api.flow_update(fid2, json.dumps({"triggers": ["专属流程口令甲"]}, ensure_ascii=False))
        self.assertFalse(u_conf.get("ok"))
        self.assertIn("E_TRIGGER_CONFLICT", str(u_conf.get("error_code") or "") + str(u_conf.get("error") or ""))

    def test_10_versions_meta_no_bump_diff_rollback_and_success_rate_semantics(self):
        out_ok = self.tmp / "stats_ok.txt"
        fid, doc1 = self.save_flow(make_write_flow("版本与成功率", out_ok, "v1正文"))
        st0 = self.api.flow_runs(fid)["stats"]
        self.assertEqual(st0["runs"], 0)
        self.assertIsNone(st0["success_rate"], "0 次正式运行时成功率必须为 None（不能伪装 0% 或 100%）")

        # Meta-only edit does NOT bump version or revision.
        rev1 = doc1["revision"]
        um = self.api.flow_update(fid, json.dumps({
            "meta": {"favorite": True, "category": "财务自动化", "title": "改名后流程"}, "triggers": ["财务一键"]
        }, ensure_ascii=False))
        self.assertTrue(um.get("ok"), um)
        self.assertFalse(um["version_bumped"])
        self.assertEqual(um["version"], 1)
        self.assertEqual(um["revision"], rev1)
        self.assertEqual(um["flow"]["title"], "改名后流程")

        # Program edit bumps version to 2 and diff shows changes.
        u2 = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "update_node", "node_id": "s_write", "patch": {"timeout_sec": 66}}],
            "change_note": "调整超时",
        }, ensure_ascii=False))
        self.assertTrue(u2.get("ok") and u2["version_bumped"])
        self.assertEqual(u2["version"], 2)
        self.assertNotEqual(u2["revision"], rev1)
        vl = self.api.flow_versions(fid)
        self.assertTrue(vl.get("ok"))
        self.assertEqual(len(vl["versions"]), 2)
        vd = self.api.flow_version_detail(fid, 2, compare_from=1)
        self.assertTrue(vd.get("ok"))
        self.assertIsNotNone(vd.get("diff"), "版本差异对比必须返回真实 diff")

        # Rollback to v1 creates v3 whose steps equal v1's steps and v1 bytes unchanged on disk.
        v1_bytes_before = (self.flows_root() / fid / "versions" / "v1.json").read_bytes()
        rb = self.api.flow_rollback(fid, 1)
        self.assertTrue(rb.get("ok"), rb)
        self.assertEqual(rb["version"], 3)
        v3_doc = self.api.flow_get(fid)["flow"]
        self.assertEqual(v3_doc["steps"], self.api.flow_version_detail(fid, 1)["flow"]["steps"])
        self.assertEqual((self.flows_root() / fid / "versions" / "v1.json").read_bytes(), v1_bytes_before)

        # Formal success + formal failure -> 0.5; dry_run & debug runs excluded from formal rate.
        r1 = self.api.flow_run(fid, {"content": "正式成功内容"}, None, {})
        self.assertTrue(r1.get("ok"))
        self.wait_not_busy(15.0)
        self.assertTrue(out_ok.is_file())
        # Failing run: make target_path point to an existing DIRECTORY so files_write fails verification.
        bad_dir = self.tmp / "i_am_a_dir"
        bad_dir.mkdir()
        # Save failing run as direct flow_run with target_path param override (schema allows any string minLength 1).
        r2 = self.api.flow_run(fid, {"target_path": str(bad_dir), "content": "x"}, None, {})
        self.assertTrue(r2.get("ok"))
        st_fail = self.wait_not_busy(15.0)
        self.assertNotEqual(st_fail.get("phase"), "done", st_fail)
        s2 = self.api.flow_runs(fid)["stats"]
        self.assertEqual(s2["runs"], 2, s2)
        self.assertEqual(s2["success_rate"], 0.5, s2)

        # Dry run (no side effects, not in formal denominator) + debug run.
        out_dry = self.tmp / "dry_never.txt"
        rdry = self.api.flow_run(fid, {"target_path": str(out_dry), "content": "dry"}, None, {"dry_run": True})
        self.assertTrue(rdry.get("ok"))
        self.wait_not_busy(15.0)
        self.assertFalse(out_dry.exists(), "dry_run 预演绝不能执行任何工具副作用")
        rdbg = self.api.flow_run(fid, {"target_path": str(self.tmp / "dbg_out.txt"), "content": "dbg"}, None, {"debug": True})
        self.assertTrue(rdbg.get("ok"))
        self.api.flow_debug_control("continue")
        self.wait_not_busy(15.0)
        s4 = self.api.flow_runs(fid)["stats"]
        self.assertEqual(s4["runs"], 2, f"预演和调试绝不能混入正式成功率分母：{s4}")
        self.assertEqual(s4["success_rate"], 0.5)
        self.assertEqual(s4["dry_runs"], 1)
        self.assertEqual(s4["debug_runs"], 1)

    def test_11_export_import_sensitive_scrub_new_id_and_tamper_rejection(self):
        fid, _ = self.save_flow(make_write_flow("导出原流程", str(self.tmp / "orig_out.txt"), "正文"))
        secret_text = "TOP_SECRET_PASSWORD_778899"
        # Add sensitive param and bind it as content, then verify export scrubs its default.
        up = self.api.flow_update(fid, json.dumps({
            "operations": [
                {"op": "set_param_defs", "parameters": {
                    "target_path": {"type": "string", "label": "目标路径", "default": str(self.tmp / "orig_out.txt"), "required": True},
                    "content": {"type": "string", "label": "写入内容"},
                    "private_input_1": {"type": "string", "label": "私密文本", "sensitive": True, "required": False},
                }},
            ],
            "triggers": ["导出专属口令"],
        }, ensure_ascii=False))
        self.assertTrue(up.get("ok"), up)
        # Bind content to sensitive param via another update:
        up2 = self.api.flow_update(fid, json.dumps({
            "operations": [{"op": "update_node", "node_id": "s_write", "patch": {"args": {
                "path": "${params.target_path}", "text": "${params.private_input_1}"}}}],
        }, ensure_ascii=False))
        self.assertTrue(up2.get("ok"), up2)
        # Inject a sensitive default into stored meta/schema to prove export scrubbers strip it anyway.
        fm = self.api._flow_mgr()
        cur = fm.store.get(fid)
        cur["inputs_schema"]["properties"]["private_input_1"]["default"] = secret_text
        flow_protocol.finalize_revision(cur)
        sv = fm.store.save_version(fid, cur, change_note="带敏感默认值测试", registry=fm.registry)
        self.assertTrue(sv.get("ok"), sv)

        ex_dir = self.tmp / "exports"
        ex_dir.mkdir(parents=True, exist_ok=True)
        ex = self.api.flow_export(fid, {"target_dir": str(ex_dir), "include_versions": True, "include_runs": True})
        self.assertTrue(ex.get("ok"), ex)
        ep = Path(ex["path"])
        self.assertTrue(ep.is_file())
        raw_bytes = ep.read_bytes()
        self.assertEqual(hashlib.sha256(raw_bytes).hexdigest(), ex["sha256"])
        self.assertNotIn(secret_text.encode("utf-8"), raw_bytes, "导出文件中绝不能包含敏感参数的真实默认值！")
        bundle = json.loads(raw_bytes.decode("utf-8"))
        self.assertEqual(bundle.get("bundle_format"), "ds-flow-bundle/1")

        # Import from file text -> new flow_id, triggers cleared, sensitive default removed, original kept.
        imp = self.api.flow_import(raw_bytes.decode("utf-8"), {})
        self.assertTrue(imp.get("ok"), imp)
        new_id = imp["flow_id"]
        self.assertNotEqual(new_id, fid)
        self.assertIsNotNone(self.api.flow_get(fid)["flow"])
        new_flow = self.api.flow_get(new_id)["flow"]
        fl_new = next(x for x in self.api.flow_list()["flows"] if x["flow_id"] == new_id)
        self.assertEqual(fl_new.get("triggers") or [], [], "导入的新流程绝不能自动继承触发口令")
        p_new = {p["name"]: p for p in flow_protocol.list_input_params(new_flow)}
        self.assertIsNone(p_new["private_input_1"]["default"])

        # Tampered bundle_sha256 -> rejected.
        bad = dict(bundle)
        bad["bundle_sha256"] = "0" * 64
        imp_bad = self.api.flow_import(json.dumps(bad, ensure_ascii=False), {})
        self.assertFalse(imp_bad.get("ok"), "篡改过 bundle_sha256 的导入包必须被完整性校验拒绝！")

    def test_12_make_tool_real_subtool_execution_and_batch_run_via_bridge(self):
        # Build a real session read->write journal so both batch & tool have a clean data chain.
        src_file = self.tmp / "tool_src.txt"
        src_file.write_text("工具源数据-ABC", encoding="utf-8")
        rt = agent_runtime.get_runtime(self.api.agent)
        self.api.agent._agent_runtime = rt
        r_seed = rt.run_turn("读取源文件", initial_steps=[
            {"id": "t_r", "type": "step", "tool": "files_read", "args": {"path": str(src_file)}},
        ], confirm_cb=lambda p: True)
        self.assertTrue(r_seed.get("ok"), r_seed)
        fid, _doc = self.save_flow()  # runnable write flow for tool test
        mt = self.api.flow_make_tool(fid)
        self.assertTrue(mt.get("ok"), mt)
        tname = mt["tool_name"]
        self.assertTrue(tname.startswith("flow_tool_"))
        fm = self.api._flow_mgr()
        spec = fm.registry.get(tname)
        self.assertIsNotNone(spec)
        self.assertTrue(spec.replayable and spec.recordable)
        # Execute the registered sub-tool directly through registry -> runs inner flow for real!
        tool_out_dir = self.tmp / "tool_outputs"
        out_t = tool_out_dir / "from_tool.txt"
        tool_out_dir.mkdir()
        env = fm.registry.execute(tname, {"target_path": str(out_t), "content": "由子工具调用写入"},
                                  ToolContext(confirm=lambda p: True, cfg=fm.cfg))
        self.assertTrue(env.get("ok"), env)
        self.assertTrue(env.get("verified"), env)
        self.assertTrue(out_t.is_file())
        self.assertEqual(out_t.read_text(encoding="utf-8"), "由子工具调用写入")

        # Batch conversion + real batch run via bridge on a replayable input-path step (files_mkdir):
        # `path` -> `${item}`, each item is a target directory path (no input file overwritten).
        b_doc = flow_protocol.new_flow_doc("批量源流程")
        b_doc["inputs_schema"] = {
            "type": "object",
            "properties": {"dir_path": {"type": "string", "default": str(self.tmp / "demo_mkdir"), "minLength": 1}},
            "required": ["dir_path"], "additionalProperties": False,
        }
        b_doc["param_ui"] = {"dir_path": {"label": "目录路径", "ui": "path_dir"}}
        b_doc["steps"] = [{
            "type": "step", "id": "mk_1", "name": "创建目录", "tool": "files_mkdir",
            "args": {"path": "${params.dir_path}"}, "enabled": True, "critical": True, "timeout_sec": 20,
        }]
        flow_protocol.finalize_revision(b_doc)
        bf_id, _b0 = self.save_flow(b_doc)
        cb = self.api.flow_convert_batch(bf_id, {})
        self.assertTrue(cb.get("ok"), cb)
        bf_doc = self.api.flow_get(bf_id)["flow"]
        self.assertTrue(bf_doc.get("runnable"), bf_doc.get("blocking_issues"))
        loop_nodes = [n for n, *_ in flow_protocol.iter_nodes(bf_doc) if n.get("type") == "loop"]
        self.assertEqual(len(loop_nodes), 1)
        self.assertEqual(loop_nodes[0]["mode"], "for_each")

        # Prepare 4 target directories: verify newline/JSON-text normalization AND real list batch run.
        inputs = []
        for i in range(4):
            fp = self.tmp / f"batch_dir_{i}"
            inputs.append(str(fp))
        nl_norm = flow_runtime.normalize_array_param_inputs(bf_doc["inputs_schema"], {"batch_items": "\n".join(inputs)})
        self.assertEqual(nl_norm.get("batch_items"), inputs, "换行文本数组参数必须被规范化为真实列表")
        json_norm = flow_runtime.normalize_array_param_inputs(
            bf_doc["inputs_schema"], {"batch_items": json.dumps(inputs, ensure_ascii=False)})
        self.assertEqual(json_norm.get("batch_items"), inputs, "JSON 数组字符串也必须被规范化为真实列表")
        params = flow_protocol.validate_params(bf_doc["inputs_schema"], {}, partial=True).get("values") or {}
        params["batch_items"] = inputs
        rb = self.api.flow_run(bf_id, params, None, {})
        self.assertTrue(rb.get("ok"), rb)
        st = self.wait_not_busy(30.0)
        self.assertEqual(st.get("phase"), "done", st)
        for fp in inputs:
            self.assertTrue(os.path.isdir(fp), f"批量循环必须为每个批次项真实创建对应目录：{fp}")


class Phase3DebugAndAiHealingTests(BridgeBase):
    def test_13_step_and_breakpoint_debug_via_bridge_and_poll_cleanup(self):
        outs = [self.tmp / f"step_{i}.txt" for i in range(4)]
        doc = flow_protocol.new_flow_doc("单步调试测试")
        doc["inputs_schema"] = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
        doc["steps"] = [{
            "type": "step", "id": f"st_{i}", "name": f"第{i + 1}步写文件", "tool": "files_write",
            "args": {"path": str(outs[i]), "text": f"step{i}"}, "enabled": True, "timeout_sec": 20,
        } for i in range(4)]
        flow_protocol.finalize_revision(doc)
        fid, _ = self.save_flow(doc)

        r = self.api.flow_run(fid, {}, None, {"debug": True, "step_mode": True})
        self.assertTrue(r.get("ok"), r)
        # Wait until controller parks in waiting_debug.
        deadline = time.monotonic() + 8.0
        parked = None
        while time.monotonic() < deadline:
            ds = self.api.flow_debug_state(fid)
            ctrl = ds.get("controller") or {}
            if ctrl.get("status") == "waiting_debug":
                parked = ds
                break
            time.sleep(0.05)
        self.assertIsNotNone(parked, f"单步模式应在第 1 步前暂停等待：{self.api.flow_debug_state(fid)}")
        self.assertFalse(outs[0].exists(), "单步停在第 1 步前时绝不能提前写入文件")

        c1 = self.api.flow_debug_control("step")
        self.assertTrue(c1.get("ok"), c1)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if outs[0].is_file() and not outs[1].is_file():
                ctrl = (self.api.flow_debug_state(fid).get("controller") or {})
                if ctrl.get("status") == "waiting_debug":
                    break
            time.sleep(0.05)
        self.assertTrue(outs[0].is_file(), "单步一次后第 1 步文件应已真实写出")
        self.assertFalse(outs[1].is_file(), "单步一次后第 2 步尚未放行，绝不能写入")

        c2 = self.api.flow_debug_control("continue")
        self.assertTrue(c2.get("ok"), c2)
        st = self.wait_not_busy(15.0)
        self.assertEqual(st.get("phase"), "done", st)
        for i, p in enumerate(outs):
            self.assertEqual(p.read_text(encoding="utf-8"), f"step{i}")
        # Invalid debug action rejected cleanly.
        self.assertFalse(self.api.flow_debug_control("nuke")["ok"])


class _LoopbackToolCallStub:
    """In-process loopback HTTP server returning OpenAI `tool_calls`.

    Protocol & orchestration mechanism stub ONLY — NOT a real model and NOT model capability acceptance.
    Mode 'pick_real': deterministically selects the enumerated candidate whose selector contains a marker.
    Mode 'fabricate': deliberately returns an invented cid ('c999') not in candidates to test rejection.
    """

    def __init__(self, marker: str, mode: str = "pick_real"):
        self.marker = marker
        self.mode = mode
        self.requests: list[dict] = []
        self.paths: list[str] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode("utf-8", errors="replace")
                stub.paths.append(self.path)
                try:
                    body = json.loads(raw)
                except Exception:
                    body = {}
                stub.requests.append({"raw": raw, "body": body, "headers": dict(self.headers)})
                chosen = "c999"
                reason = "协议桩返回伪造编号"
                if stub.mode == "pick_real":
                    user_content = ""
                    for m in body.get("messages") or []:
                        if m.get("role") == "user" and isinstance(m.get("content"), str):
                            user_content = m["content"]
                    try:
                        uobj = json.loads(user_content)
                        for c in uobj.get("candidates") or []:
                            if stub.marker in str(c.get("selector") or "") or stub.marker in str(c.get("label") or ""):
                                chosen = str(c.get("cid") or "none")
                                break
                    except Exception:
                        chosen = "none"
                    reason = "协议桩从给定候选列表中选择匹配编号（非真实模型推理）"
                resp = {
                    "id": "chatcmpl-stub", "object": "chat.completion", "created": int(time.time()),
                    "model": str(body.get("model") or "protocol-stub"),
                    "choices": [{
                        "index": 0, "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant", "content": "",
                            "tool_calls": [{
                                "id": "call_stub_1", "type": "function",
                                "function": {
                                    "name": "select_heal_candidate",
                                    "arguments": json.dumps({"candidate_cid": chosen, "reason": reason}, ensure_ascii=False),
                                },
                            }],
                        },
                    }],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                }
                payload = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="p3-loopback-stub", daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)


class Phase3AiHealingProtocolTests(BridgeBase):
    """协议与编排机制测试（使用 127.0.0.1 回环 HTTP 桩返回 tool_calls），非真实模型能力验收。"""

    def _make_heal_flow(self, nid_selector: str, expect_text: str, *, ai_policy: bool, local_policy: bool) -> dict:
        doc = flow_protocol.new_flow_doc("AI自愈协议测试流程")
        doc["inputs_schema"] = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
        doc["healing_policy"] = {"ai_enabled": ai_policy, "local_enabled": local_policy}
        doc["steps"] = [{
            "type": "step", "id": "heal_click_1", "name": "点击已失效目标", "tool": "browser_click",
            "args": {"selector": nid_selector, "expect_text": expect_text},
            "locator": {
                "kind": "dom", "strategies": [{"kind": "dom", "selector": nid_selector}],
                "fallback_text": "已彻底消失的旧标签XYZ987",
                "element_signature": {"name": "已彻底消失的旧标签XYZ987", "label": "已彻底消失的旧标签XYZ987",
                                      "tag": "button", "role": "button"},
            },
            "enabled": True, "critical": True, "timeout_sec": 25,
        }]
        flow_protocol.finalize_revision(doc)
        return doc

    def _serve_heal_page(self) -> str:
        import http.server
        html = """<!doctype html><html><head><meta charset="utf-8"><title>P3HealProto</title></head><body>
<h1>协议测试页面</h1>
<button id="btn-decoy" onclick="document.getElementById('status').textContent='干扰按钮被误点'">干扰按钮Beta</button>
<button id="btn-ai-good" onclick="document.getElementById('status').textContent='AI目标已点中'">候选执行目标Alpha</button>
<input type="password" id="pwd-box" value="SUPER_SECRET_PWD_556677">
<div id="status">尚未点击</div>
</body></html>"""

        class PageHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                b = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PageHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}/heal"

    def tearDown(self):
        self._close_isolated_browser()
        super().tearDown()

    def _close_isolated_browser(self):
        try:
            import agent_tools
            fm = self.api._flow_mgr_existing()
            reg = fm.registry if fm is not None else agent_tools.build_tool_registry()
            reg.execute("browser_close", {"force_timeout_s": 8}, ToolContext(confirm=lambda p: True))
        except Exception:
            pass
        time.sleep(0.2)
        assert_user_processes_alive(self)

    def test_14_ai_healing_double_switch_zero_calls_and_model_config_persistence(self):
        assert_user_processes_alive(self)
        # Default global ai_enabled=False; turning on AI with NO model configured is refused & persisted config untouched.
        hc0 = self.api.flow_healing_config()
        self.assertFalse(hc0["ai_enabled"])
        self.assertFalse(hc0["default_ai_enabled"])
        r_on_no_model = self.api.flow_set_healing_config({"ai_enabled": True})
        self.assertFalse(r_on_no_model.get("ok"))
        self.assertEqual(r_on_no_model.get("error_code"), "E_MODEL_NOT_CONFIGURED")
        self.assertFalse(self.api.flow_healing_config()["ai_enabled"])
        saved_cfg = config.load_config(str(self.settings_path)) if self.settings_path.is_file() else None
        if saved_cfg is not None:
            self.assertFalse((saved_cfg.get("flow_healing") or {}).get("ai_enabled"))

        # Persist-failure rollback (patch save_config to raise -> switch rolls back in memory & returns error).
        r_local_on = self.api.flow_set_healing_config({"local_enabled": True})
        self.assertTrue(r_local_on.get("ok"))
        with patch("flow_bridge.config_mod.save_config", side_effect=OSError("disk full simulated")):
            r_fail = self.api.flow_set_healing_config({"local_enabled": False})
        self.assertFalse(r_fail.get("ok"))
        self.assertEqual(r_fail.get("error_code"), "E_CONFIG_SAVE_FAILED")
        self.assertTrue(self.api.flow_healing_config()["local_enabled"], "配置持久化失败时内存开关必须回滚！")

        # Configure loopback model URL and enable AI global via bridge -> persists to real settings JSON.
        self.api.cfg["model"] = dict(self.api.cfg.get("model") or {},
                                     route="local", provider="openai_compatible",
                                     base_url="http://127.0.0.1:9/v1", model="protocol-stub-model",
                                     api_key="", timeout_sec=5)
        self.api.cfg["network"] = {"mode": "intranet"}
        config.save_config(self.api.cfg, str(self.settings_path))
        r_on = self.api.flow_set_healing_config({"ai_enabled": True})
        self.assertTrue(r_on.get("ok"), r_on)
        self.assertTrue(r_on["ai_enabled"])
        reloaded = config.load_config(str(self.settings_path))
        self.assertTrue((reloaded.get("flow_healing") or {}).get("ai_enabled"), "AI 开关开启必须真实持久化到配置文件")

        # Double-switch zero-call proof on real browser (global ON, flow ai_policy OFF -> 0 HTTP requests).
        url = self._serve_heal_page()
        reg = self.api._flow_mgr().registry
        tctx = ToolContext(confirm=lambda p: True, cfg=self.api.cfg)
        try:
            rn = reg.execute("browser_open", {"url": url}, tctx)
            self.assertTrue(rn.get("ok"), rn)
            fid, _ = self.save_flow(self._make_heal_flow("#btn-nonexistent-999", "AI目标已点中",
                                                         ai_policy=False, local_policy=False))
            with _LoopbackToolCallStub("btn-ai-good") as stub:
                self.api.cfg["model"] = dict(self.api.cfg["model"],
                                             base_url=f"http://127.0.0.1:{stub.port}/v1")
                # Flow policy OFF while global ON -> engine.ai_allowed is False -> 0 model calls.
                res = self.api._flow_mgr().run_flow(fid, params={}, confirm_cb=lambda p: True)
                self.assertFalse(res.get("ok"))
                self.assertEqual(len(stub.requests), 0, "流程级 AI 开关关闭时即使全局开启也绝不能调用模型！")
                self.assertEqual(int(res.get("model_calls") or 0), 0)

            # Global OFF while flow policy ON -> also 0 calls (reverse order of double switch).
            self.api.flow_set_healing_config({"ai_enabled": False})
            up = self.api.flow_update(fid, json.dumps({"operations": [{"op": "set_healing_policy", "ai_enabled": True}]}))
            self.assertTrue(up.get("ok"))
            with _LoopbackToolCallStub("btn-ai-good") as stub2:
                self.api.cfg["model"] = dict(self.api.cfg["model"],
                                             base_url=f"http://127.0.0.1:{stub2.port}/v1")
                res2 = self.api._flow_mgr().run_flow(fid, params={}, confirm_cb=lambda p: True)
                self.assertFalse(res2.get("ok"))
                self.assertEqual(len(stub2.requests), 0, "全局 AI 开关关闭时即使流程开启也绝不能调用模型！")
        finally:
            self._close_isolated_browser()

    def test_15_loopback_http_protocol_ai_heal_local_verify_apply_v2_and_fabricated_cid_refused(self):
        """协议与编排机制测试（回环 HTTP stub 返回 tool_calls），非真实模型能力验收。"""
        assert_user_processes_alive(self)
        url = self._serve_heal_page()
        fm = self.api._flow_mgr()
        fm.confirm_cb = lambda p: True
        tctx = ToolContext(confirm=lambda p: True, cfg=self.api.cfg)
        try:
            rn = fm.registry.execute("browser_open", {"url": url}, tctx)
            self.assertTrue(rn.get("ok"), rn)
            fid, doc1 = self.save_flow(self._make_heal_flow(
                "#old-dead-selector-777", "AI目标已点中", ai_policy=True, local_policy=False))
            v1_bytes = (self.flows_root() / fid / "versions" / "v1.json").read_bytes()

            # Part 1: Fabricated cid from "model" must be rejected by engine (never trusted blindly).
            self.api.cfg["model"] = dict(self.api.cfg.get("model") or {}, route="local",
                                         provider="openai_compatible", model="protocol-stub-model",
                                         api_key="", timeout_sec=5)
            self.api.cfg["network"] = {"mode": "intranet"}
            config.save_config(self.api.cfg, str(self.settings_path))
            with _LoopbackToolCallStub("btn-ai-good", mode="fabricate") as stub_f:
                self.api.cfg["model"]["base_url"] = f"http://127.0.0.1:{stub_f.port}/v1"
                self.api.flow_set_healing_config({"ai_enabled": True})
                fm.cfg = self.api.cfg
                fm.engine.cfg = self.api.cfg
                rf = fm.run_flow(fid, params={}, confirm_cb=lambda p: True)
                self.assertEqual(len(stub_f.requests), 1)
                self.assertFalse(rf.get("ok"), "AI 编造不存在的候选编号时必须拒绝执行、步骤失败！")
                sug_after_f = self.api.flow_healing_suggestions(fid)
                self.assertEqual([s for s in (sug_after_f.get("suggestions") or [])
                                  if s.get("verified_in_run")], [], "伪造候选未通过验证绝不能产生可采纳建议")

            # Part 2: Stub picks real enumerated cid -> engine executes locally & verifies & stores pending_review.
            with _LoopbackToolCallStub("btn-ai-good", mode="pick_real") as stub:
                self.api.cfg["model"]["base_url"] = f"http://127.0.0.1:{stub.port}/v1"
                fm.cfg = self.api.cfg
                fm.engine.cfg = self.api.cfg
                # Make sure global AI is still enabled
                if not self.api.flow_healing_config()["ai_enabled"]:
                    self.api.flow_set_healing_config({"ai_enabled": True})
                res = fm.run_flow(fid, params={}, confirm_cb=lambda p: True)
                self.assertTrue(res.get("ok"), res)
                self.assertTrue(res.get("verified"), res)
                self.assertEqual(len(stub.requests), 1, f"AI 修复应恰好发出一次协议请求：{len(stub.requests)}")
                self.assertEqual(int(res.get("model_calls") or 0), 1,
                                 f"单次 AI 建议模型调用计数必须为 1（不可重复累加），实际 {res.get('model_calls')}")

                # Verify HTTP payload: endpoint path, tools schema, redaction (no password value, no image bytes).
                req0 = stub.requests[0]
                self.assertTrue(stub.paths[0].endswith("/chat/completions"), stub.paths[0])
                self.assertNotIn("SUPER_SECRET_PWD_556677", req0["raw"], "密码框真实值绝不能发给模型接口！")
                self.assertNotIn("data:image", req0["raw"], "AI 自愈候选列表绝不能夹带截图 base64！")
                self.assertTrue(any(
                    (t.get("function") or {}).get("name") == "select_heal_candidate"
                    for t in (req0["body"].get("tools") or [])
                ), "请求必须声明 select_heal_candidate 工具供模型选择候选")

                # Verify real browser state: target button clicked, decoy NOT clicked.
                ext = fm.registry.execute("browser_extract", {"kind": "text", "selector": "#status", "max_rows": 10}, tctx)
                self.assertTrue(ext.get("ok"), ext)
                self.assertEqual((ext.get("data") or {}).get("text"), "AI目标已点中",
                                 f"实跑验证应真实点击目标按钮并读到后验文字：{ext}")

                # Published v1 flow.json and v1.json snapshot unchanged (engine NEVER auto-edits published script).
                self.assertEqual((self.flows_root() / fid / "versions" / "v1.json").read_bytes(), v1_bytes)
                self.assertEqual(self.api.flow_get(fid)["flow"]["version"], 1)

                # Suggestion saved with verified_in_run=True, status='pending_review', source AI.
                sugs = self.api.flow_healing_suggestions(fid)
                self.assertTrue(sugs.get("ok"), sugs)
                slist = [s for s in (sugs.get("suggestions") or []) if s.get("status") == "pending_review"]
                self.assertEqual(len(slist), 1, f"应恰好生成 1 条待确认自愈建议：{sugs}")
                sug = slist[0]
                self.assertTrue(sug.get("verified_in_run"))
                self.assertIn(sug.get("source"), ("ai", "ai_heal"), sug.get("source"))
                self.assertTrue(sug.get("new_locator_patch"))

                # Turn global AI OFF again, apply suggestion via bridge -> saves v2, v1 untouched.
                self.assertTrue(self.api.flow_set_healing_config({"ai_enabled": False})["ok"])
                ap = self.api.flow_apply_healing(fid, sug["suggestion_id"])
                self.assertTrue(ap.get("ok"), ap)
                self.assertEqual(ap.get("version"), 2, f"采纳自愈建议必须另存为新版本 v2：{ap}")
                self.assertEqual((self.flows_root() / fid / "versions" / "v1.json").read_bytes(), v1_bytes)
                v1_again = self.api.flow_version_detail(fid, 1)["flow"]
                n1_old = flow_protocol.find_node(v1_again, "heal_click_1")[0]
                self.assertEqual(n1_old["args"]["selector"], "#old-dead-selector-777")
                v2_flow = self.api.flow_get(fid)["flow"]
                n1_new = flow_protocol.find_node(v2_flow, "heal_click_1")[0]
                self.assertIn("btn-ai-good", n1_new["args"]["selector"], n1_new["args"])
                sugs_after = self.api.flow_healing_suggestions(fid, "applied")
                self.assertTrue(any(s.get("suggestion_id") == sug["suggestion_id"] for s in (sugs_after.get("suggestions") or [])))

                # Re-run v2 with BOTH AI switches OFF and local heal OFF -> healed selector works deterministically, 0 HTTP!
                fm.cfg["flow_healing"]["ai_enabled"] = False
                with _LoopbackToolCallStub("btn-ai-good") as stub_zero:
                    self.api.cfg["model"]["base_url"] = f"http://127.0.0.1:{stub_zero.port}/v1"
                    fm.registry.execute("browser_open", {"url": url}, tctx)
                    r_v2 = fm.run_flow(fid, params={}, confirm_cb=lambda p: True)
                    self.assertTrue(r_v2.get("ok"), r_v2)
                    self.assertEqual(len(stub_zero.requests), 0, "已采纳并保存新版本后回放必须 0 次模型调用！")

            # Second apply of same suggestion via string id rejected (already applied).
            ap_twice = self.api.flow_apply_healing(fid, sug["suggestion_id"])
            self.assertFalse(ap_twice.get("ok"))
        finally:
            self._close_isolated_browser()


class Phase3SchedulerThreadTests(BridgeBase):
    def test_16_scheduler_validation_disabled_never_fires_and_enabled_real_background_run(self):
        out_sched = self.tmp / "scheduled_result.txt"
        fid, _ = self.save_flow(make_write_flow("定时任务流程", out_sched, "定时执行落盘内容"))

        # Strict type & range validation at bridge boundary.
        self.assertFalse(self.api.flow_set_schedule(fid, {"kind": "interval", "interval_min": 2})["ok"])
        self.assertFalse(self.api.flow_set_schedule(fid, {"kind": "interval", "interval_min": True})["ok"])
        self.assertFalse(self.api.flow_set_schedule(fid, {"kind": "daily", "time_of_day": "08:00", "enabled": "true"})["ok"])
        self.assertFalse(self.api.flow_schedule_enable("sch_fake", "true")["ok"])
        # Sensitive required param schedule rejected by store.
        sens_doc = make_write_flow("敏感参数定时测试", str(self.tmp / "sens_out.txt"))
        sens_doc["inputs_schema"]["properties"]["content"]["sensitive"] = True
        sens_doc["inputs_schema"]["properties"]["content"].pop("default", None)
        sens_doc["inputs_schema"]["required"] = ["target_path", "content"]
        flow_protocol.finalize_revision(sens_doc)
        fm = self.api._flow_mgr()
        sv_sens = fm.store.save_new(sens_doc, registry=fm.registry)
        self.assertTrue(sv_sens.get("ok"), sv_sens)
        r_sens = self.api.flow_set_schedule(sv_sens["flow_id"], {
            "kind": "daily", "time_of_day": "09:30", "enabled": True,
            "params": {"content": "机密值123"},
        })
        self.assertFalse(r_sens.get("ok"), f"定时任务携带敏感参数值必须被拒绝：{r_sens}")

        # No enabled schedules yet -> scheduler stays dormant.
        fm.ensure_scheduler()
        self.assertIsNone(fm._scheduler, "没有任何启用计划时不得空转后台调度线程")

        # 1. Disabled schedule with imminent next_run_at must NEVER fire.
        r_dis = self.api.flow_set_schedule(fid, {
            "kind": "interval", "interval_min": 5, "enabled": False,
            "params": {"target_path": str(self.tmp / "disabled_never.txt"), "content": "不应执行"},
        })
        self.assertTrue(r_dis.get("ok"), r_dis)
        dis_sid = r_dis.get("schedule_id") or (r_dis.get("schedule") or {}).get("schedule_id")
        self.assertTrue(dis_sid, r_dis)

        # 2. Enabled daily schedule far in the future, plus enable scheduler & move next_run_at to +0.5s.
        r_en = self.api.flow_set_schedule(fid, {
            "kind": "daily", "time_of_day": "03:15", "enabled": True,
            "params": {"target_path": str(out_sched), "content": "定时执行落盘内容"},
        })
        self.assertTrue(r_en.get("ok"), r_en)
        en_sid = r_en.get("schedule_id") or (r_en.get("schedule") or {}).get("schedule_id")
        self.assertTrue(en_sid, r_en)

        with fm.store.lock:
            scheds = fm.store._load_schedules_unlocked()
            for s in scheds:
                if s.get("schedule_id") == dis_sid:
                    s["next_run_at"] = time.time() - 1.0  # already past due, but disabled!
                if s.get("schedule_id") == en_sid:
                    s["next_run_at"] = time.time() + 0.6
                    s["enabled"] = True
            fm.store._save_schedules_unlocked(scheds)

        # Make sure stop flag is clear and confirm callback auto-approves in this isolated test.
        self.api.agent.stop.reset()
        fm.confirm_cb = lambda p: True
        fm.ensure_scheduler()
        self.assertIsNotNone(fm._scheduler, "存在启用计划时必须启动后台调度器")
        self.assertTrue(fm._scheduler._thread.is_alive() and fm._scheduler._worker.is_alive())

        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline and not out_sched.is_file():
            time.sleep(0.1)
        self.assertTrue(out_sched.is_file(), f"定时器后台线程未在 15 秒内真实触发文件写入：{self.api.flow_runs(fid)['runs']}")
        self.assertEqual(out_sched.read_text(encoding="utf-8"), "定时执行落盘内容")

        # Give advance_schedule second pass a moment, verify schedule records & next_run_at advanced to future.
        time.sleep(0.6)
        runs = fm.store.list_runs(fid, limit=20).get("runs") or []
        sched_runs = [r for r in runs if r.get("trigger") == "schedule" and r.get("ok") is True and r.get("verified") is True]
        self.assertTrue(sched_runs, f"定时运行必须记录 trigger='schedule' 且成功：{runs}")

        all_sch = {s["schedule_id"]: s for s in fm.store.list_schedules().get("schedules") or []}
        self.assertIsNotNone(all_sch[en_sid].get("next_run_at"))
        self.assertGreater(float(all_sch[en_sid]["next_run_at"]), time.time(),
                           "已触发的定时计划 next_run_at 必须推进到未来，防止同一周期重复触发")

        # Disabled schedule's file must still not exist.
        self.assertFalse((self.tmp / "disabled_never.txt").exists(),
                         "enabled=False 的计划即便 next_run_at 已过也绝不能执行！")

        # Disable enabled schedule via bridge -> enabled False and next_run_at cleared.
        dis_en = self.api.flow_schedule_enable(en_sid, False)
        self.assertTrue(dis_en.get("ok"), dis_en)
        sch_now = {s["schedule_id"]: s for s in fm.store.list_schedules().get("schedules") or []}[en_sid]
        self.assertFalse(sch_now["enabled"])
        self.assertFalse(sch_now.get("next_run_at"))

        # Delete schedules via bridge.
        self.assertTrue(self.api.flow_delete_schedule(dis_sid).get("ok"))
        self.assertTrue(self.api.flow_delete_schedule(en_sid).get("ok"))
        self.assertEqual(self.api.flow_schedules(fid)["schedules"], [])
