"""Phase-2 Agent Core contracts, loop invariants, layered routing and token-optimization tests.

Honesty note:
- Tests named *_protocol_* start a local 127.0.0.1 HTTP stub returning scripted OpenAI-shaped
  tool_calls / JSON payloads. They verify HTTP transport, tool schema construction, native tool_calls
  parsing, tool-result message pairing, cross-origin credential isolation and JSON-protocol fallback —
  they are PROTOCOL & LOOP MECHANISM tests, NOT real large-model capability acceptance.
- Loop recovery/completion tests that use callback planners are explicitly labeled loop mechanism
  tests. Real desktop/file/browser/Office verification lives in test_phase2_runtime_e2e.py and the
  four tool suites.
"""
from __future__ import annotations

import hashlib
import http.server
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from capability_router import CapabilityRouter, LayerCandidate
from agent_loop import AgentLoop, ToolSafetyGate
from agent_tools import build_tool_registry, find_text_layered
from model_client import ModelResponseError
import model_tool_client
from task_context import TaskContext
from token_optimizer import (
    CacheStore, ScreenChangeTracker, compress_step_history, crop_roi, image_jpeg_bytes, summarize_uia,
)
from tool_registry import RISK_LEVELS, SchemaError, ToolContext, ToolError, ToolRegistry, ToolSpec, validate_json


def _spec(name: str, fn, verify=None, *, risk_level: str = "read", cats=(), cacheable: bool = False,
          timeout_sec: float = 5.0, props: dict | None = None, required: list | None = None,
          recordable: bool = True, replayable: bool = True) -> ToolSpec:
    params = {"type": "object", "additionalProperties": False, "properties": props or {}, "required": required or []}
    vfn = verify or (lambda a, env, vc: {"verified": env.get("ok") is True, "detail": "ok"})
    return ToolSpec(
        name=name, description=f"测试工具 {name} 的功能描述", parameters=params,
        output_schema={"type": "object"}, when_to_use=("测试场景",), risk_level=risk_level,
        risk_categories=cats, timeout_sec=timeout_sec, verify=vfn, recordable=recordable,
        replayable=replayable, parameterizable=True, fn=fn, layers=("native_api",),
        cacheable=cacheable, cache_ttl_sec=5.0,
    )


class RegistryContractTests(unittest.TestCase):
    def test_01_all_builtin_tools_have_full_metadata_and_valid_schemas(self):
        reg = build_tool_registry()
        self.assertGreaterEqual(len(reg.names()), 44, f"工具数不足：{len(reg.names())}")
        for name in reg.names():
            spec = reg.get(name)
            self.assertIsNotNone(spec)
            self.assertTrue(spec.description.strip(), name)
            self.assertEqual(spec.parameters.get("type"), "object", name)
            self.assertIsInstance(spec.output_schema, dict, name)
            self.assertTrue(spec.when_to_use, name)
            self.assertIn(spec.risk_level, RISK_LEVELS, name)
            self.assertGreater(spec.timeout_sec, 0, name)
            self.assertTrue(callable(spec.verify), name)
            for b in (spec.recordable, spec.replayable, spec.parameterizable):
                self.assertIs(type(b), bool, name)
        mt = reg.to_model_tools(reg.names()[:10])
        self.assertEqual(len(mt), 10)
        self.assertEqual(mt[0]["type"], "function")
        self.assertIn("parameters", mt[0]["function"])

    def test_02_strict_json_schema_rejects_bool_int_nan_extra_and_missing(self):
        sch = {"type": "object", "additionalProperties": False,
               "properties": {"n": {"type": "integer"}, "f": {"type": "number"}, "s": {"type": "string"}},
               "required": ["n"]}
        validate_json({"n": 3, "f": 1.5}, sch)
        for bad in ({"n": True}, {"n": 1.2}, {"n": "3"}, {"f": float("nan"), "n": 1},
                    {"f": float("inf"), "n": 1}, {"n": 1, "extra": 1}, {}):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                validate_json(bad, sch)

    def test_03_independent_verifier_overrides_handler_claim_and_cache_hits_only_pure_reads(self):
        reg = ToolRegistry(cache=CacheStore())
        state = {"val": "real-A", "fn_calls": 0, "mut_calls": 0}
        p = Path(tempfile.mkdtemp(prefix="ds-reg-")) / "state.txt"
        p.write_text("real-A", encoding="utf-8")
        self.addCleanup(lambda: p.unlink(missing_ok=True))

        def read_fn(a, ctx):
            state["fn_calls"] += 1
            # Handler claims verified=True, but data deliberately uses stale/wrong content in test mode.
            return {"ok": True, "verified": True, "side_effect_committed": False,
                    "data": {"val": "LIE-not-on-disk" if a.get("simulate_lie") else state["val"]}}

        def read_verify(a, env, vc):
            actual = p.read_text(encoding="utf-8")
            ok = env.get("data", {}).get("val") == actual
            return {"verified": ok, "detail": "与磁盘真实内容比对"}

        reg.register(_spec("qa_read_counter", read_fn, read_verify, cacheable=True,
                           props={"simulate_lie": {"type": "boolean"}}))
        reg.register(_spec("qa_mut_counter",
                           lambda a, c: (state.__setitem__("mut_calls", state["mut_calls"] + 1) or
                                         {"ok": True, "verified": True, "side_effect_committed": True, "data": {"n": state["mut_calls"]}}),
                           risk_level="low", cats=("input",), props={"path": {"type": "string"}}))

        good = reg.execute("qa_read_counter", {}, ToolContext())
        self.assertTrue(good["ok"] and good["verified"])
        cached = reg.execute("qa_read_counter", {}, ToolContext())
        self.assertTrue(cached["cache_hit"] and cached["verified"])
        self.assertEqual(state["fn_calls"], 1, "已验证纯读结果第二次应命中缓存而非重跑")

        lie = reg.execute("qa_read_counter", {"simulate_lie": True}, ToolContext())
        self.assertTrue(lie["ok"])
        self.assertFalse(lie["verified"], "处理器自称 verified=True 绝不能替代独立环境核验")
        self.assertEqual(lie["error_code"], "E_VERIFY_FAILED")

        for _ in range(2):
            m = reg.execute("qa_mut_counter", {"path": "unique-mut-1"}, ToolContext())
            self.assertFalse(m.get("cache_hit"))
        self.assertEqual(state["mut_calls"], 2, "副作用工具绝不缓存复用")

    def test_04_timeout_and_concurrent_resource_guard(self):
        reg = ToolRegistry(cache=CacheStore())
        t0 = time.monotonic()
        reg.register(_spec("qa_slow_read", lambda a, c: (time.sleep(0.9) or
                     {"ok": True, "verified": True, "side_effect_committed": False, "data": {}}),
                     timeout_sec=0.25))
        env = reg.execute("qa_slow_read", {}, ToolContext())
        self.assertFalse(env["ok"])
        self.assertEqual(env["error_code"], "E_TIMEOUT")
        self.assertFalse(env["side_effect_committed"])
        self.assertLess(time.monotonic() - t0, 0.85)

        started = threading.Event()
        mut_calls = []

        def slow_mut(a, c):
            mut_calls.append(1)
            started.set()
            time.sleep(0.5)
            return {"ok": True, "verified": True, "side_effect_committed": True, "data": {"done": True}}

        reg.register(_spec("qa_slow_mut", slow_mut, risk_level="medium", timeout_sec=5.0, props={"path": {"type": "string"}}))
        th = threading.Thread(target=lambda: reg.execute("qa_slow_mut", {"path": "X:\\same-target"}, ToolContext()), daemon=True)
        th.start()
        self.assertTrue(started.wait(2.0))
        second = reg.execute("qa_slow_mut", {"path": "X:\\same-target"}, ToolContext())
        th.join(3.0)
        self.assertFalse(second["ok"])
        self.assertEqual(second["error_code"], "E_RESOURCE_BUSY")
        self.assertEqual(len(mut_calls), 1, "同一目标资源的并发副作用调用必须被拒绝而不是重入")


class CapabilityRouterTests(unittest.TestCase):
    def test_01_clean_failure_switches_layer_but_unverified_never_switches(self):
        calls = []

        def l1_ok_after_fail(a, c):
            calls.append("native_api")
            return {"ok": False, "verified": False, "side_effect_committed": False, "error_code": "E_UNSUPPORTED"}

        def l2_win(a, c):
            calls.append("uia")
            return {"ok": True, "verified": True, "side_effect_committed": False, "data": {"found": True}}

        r = CapabilityRouter().run([LayerCandidate("native_api", l1_ok_after_fail), LayerCandidate("uia", l2_win)],
                                   {}, ToolContext())
        self.assertTrue(r.ok and r.verified and r.layer == "uia")
        self.assertEqual(calls, ["native_api", "uia"])

        # ok=True but verified=False -> NEVER switch layer to try clicking/acting somewhere else
        calls.clear()
        r2 = CapabilityRouter().run([
            LayerCandidate("uia", lambda a, c: (calls.append("uia") or
                           {"ok": True, "verified": False, "side_effect_committed": True, "data": {}})),
            LayerCandidate("ocr", lambda a, c: (calls.append("ocr") or
                           {"ok": True, "verified": True, "side_effect_committed": True, "data": {}})),
        ], {}, ToolContext())
        self.assertFalse(r2.verified)
        self.assertTrue(r2.needs_reobserve)
        self.assertEqual(r2.error_code, "E_UNVERIFIED")
        self.assertEqual(calls, ["uia"], "已产生动作但结果未核实时绝不能自动换层再点一次")

    def test_02_committed_side_effect_failure_never_falls_through(self):
        calls = []
        r = CapabilityRouter().run([
            LayerCandidate("app_api", lambda a, c: (calls.append("app_api") or
                          {"ok": False, "verified": False, "side_effect_committed": True,
                           "error_code": "E_TIMEOUT", "error": "超时"})),
            LayerCandidate("uia", lambda a, c: (calls.append("uia") or
                          {"ok": True, "verified": True, "data": {}})),
        ], {}, ToolContext())
        self.assertFalse(r.ok)
        self.assertEqual(calls, ["app_api"])


class ModelToolProtocolTests(unittest.TestCase):
    """协议与循环机制测试（本机回环 HTTP stub），非真实模型能力验收。"""

    def test_01_protocol_native_tool_calls_history_pairing_usage_and_cross_origin_key_isolation(self):
        received: list[dict] = []
        headers_seen: list[dict] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                received.append(body)
                headers_seen.append(dict(self.headers))
                # Check if this is a follow-up containing role='tool'
                has_tool_msg = any(m.get("role") == "tool" for m in body.get("messages", []))
                if has_tool_msg:
                    resp = {"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "已根据工具回执确认。"}}],
                            "usage": {"prompt_tokens": 210, "completion_tokens": 25}}
                else:
                    resp = {"choices": [{"finish_reason": "tool_calls", "message": {
                        "role": "assistant", "content": "先列出目录",
                        "tool_calls": [{"id": "call_srv_1", "type": "function",
                                        "function": {"name": "files_list", "arguments": json.dumps({"directory": "D:\\Demo"}, ensure_ascii=False)}}],
                    }}], "usage": {"prompt_tokens": 180, "completion_tokens": 30}}
                data = json.dumps(resp, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        # cfg uses local route pointing at loopback stub -> zero cloud calls, fake placeholder key only for scope test
        cfg = {
            "network": {"mode": "intranet"},
            "model": {"route": "local", "provider": "openai_compatible", "base_url": f"http://127.0.0.1:{port}/v1",
                      "model": "protocol-stub-model", "api_key": "", "timeout_sec": 5},
            "agent_core": {"roles": {"planner": {}}},
        }
        reg = build_tool_registry()
        tools = reg.to_model_tools(["files_list", "files_read"])
        t1 = model_tool_client.request_tool_turn(cfg, system_prompt="你是规划器", user_prompt="列出 D:\\Demo 的文件", tools=tools)
        self.assertEqual(t1.protocol, "native")
        self.assertEqual(len(t1.calls), 1)
        self.assertEqual(t1.calls[0].name, "files_list")
        self.assertEqual(t1.calls[0].arguments, {"directory": "D:\\Demo"})
        self.assertTrue(t1.tokens_reported and t1.prompt_tokens == 180 and t1.completion_tokens == 30)
        sent_tool_names = [x["function"]["name"] for x in received[0]["tools"]]
        self.assertEqual(sent_tool_names, ["files_list", "files_read"])

        # Pair tool result in OpenAI format -> next turn sends assistant(tool_calls) + role='tool' with matching tool_call_id
        msgs = [{"role": "user", "content": "列出 D:\\Demo 的文件"}]
        msgs = model_tool_client.append_turn_messages(t1.provider, msgs, t1, [{"ok": True, "verified": True, "data": {"count": 3}}])
        roles = [m["role"] for m in msgs]
        self.assertEqual(roles, ["user", "assistant", "tool"])
        tool_msg = msgs[-1]
        self.assertEqual(tool_msg["tool_call_id"], t1.calls[0].id)
        self.assertEqual(t1.calls[0].as_openai()["id"], t1.calls[0].id)
        self.assertEqual(json.loads(msgs[1]["tool_calls"][0]["function"]["arguments"]), {"directory": "D:\\Demo"})
        # Verify wire payload tool_call_id equals the id sent in assistant.tool_calls on the wire
        t2 = model_tool_client.request_tool_turn(cfg, system_prompt="你是规划器", user_prompt="", tools=tools, history_messages=msgs)
        self.assertEqual(t2.text, "已根据工具回执确认。")
        wire_msgs = received[-1]["messages"]
        wire_assistant = [m for m in wire_msgs if m.get("role") == "assistant" and m.get("tool_calls")][0]
        wire_tool = [m for m in wire_msgs if m.get("role") == "tool"][0]
        self.assertEqual(wire_assistant["tool_calls"][0]["id"], wire_tool["tool_call_id"])

        # Cross-origin role override must not carry main api_key
        cfg2 = json.loads(json.dumps(cfg))
        cfg2["model"]["api_key"] = "sk-testsecret-placeholder-1234567890"
        port2 = srv.server_address[1]  # same host different path is same origin; spin a second port to be cross-origin
        srv2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port2 = srv2.server_address[1]
        threading.Thread(target=srv2.serve_forever, daemon=True).start()
        self.addCleanup(srv2.server_close)
        self.addCleanup(srv2.shutdown)
        # Override role to a DIFFERENT port origin -> api_key must NOT be attached
        # (use loopback http port on different port = different origin; resolve_role compares origin)
        cfg2["agent_core"]["roles"]["fast"] = {"base_url": f"http://127.0.0.1:{port2}/v1", "provider": "openai_compatible", "model": "fast-stub"}
        # For local http non-loopback provider ensure local endpoint accepts loopback
        before_h = len(headers_seen)
        model_tool_client.request_tool_turn(cfg2, system_prompt="s", user_prompt="hi", tools=[], role="fast")
        hdr = headers_seen[-1]
        self.assertNotIn("Authorization", hdr, "跨 origin 角色覆盖绝不能携带主模型密钥")

    def test_02_protocol_json_fallback_on_http400_and_non_object_args_rejected(self):
        attempts = []

        class H400(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode("utf-8"))
                attempts.append(body)
                if "tools" in body and body.get("tools"):
                    self.send_response(400)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                    return
                resp = {"choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": json.dumps({"tool": "files_list", "arguments": {"directory": "D:\\JsonDemo"}, "say": "列目录"}, ensure_ascii=False),
                }}], "usage": {"prompt_tokens": 50, "completion_tokens": 12}}
                data = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H400)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        cfg = {"network": {"mode": "intranet"},
               "model": {"route": "local", "provider": "openai_compatible", "base_url": f"http://127.0.0.1:{port}/v1", "model": "m"}}
        reg = build_tool_registry()
        t = model_tool_client.request_tool_turn(cfg, system_prompt="s", user_prompt="u", tools=reg.to_model_tools(["files_list"]))
        self.assertEqual(t.protocol, "json")
        self.assertEqual(t.calls[0].name, "files_list")
        self.assertEqual(t.calls[0].arguments["directory"], "D:\\JsonDemo")
        self.assertEqual(len(attempts), 2, "原生 tools 400 后应回退一次 JSON 协议")

        # Non-object JSON arguments (array / number) must raise ModelResponseError before any tool runs
        with self.assertRaises(ModelResponseError):
            model_tool_client._parse_args("[1, 2, 3]")
        with self.assertRaises(ModelResponseError):
            model_tool_client._parse_args(42)


class AgentLoopMechanismTests(unittest.TestCase):
    """AgentLoop 循环编排机制测试（显式桩 planner 回调用于测恢复/完成判定机制，非模型能力验收）。"""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="ds-loop-test-"))
        self.cfg = {"safety": {"execution_style": "fluid"}, "agent_core": {"enabled": True, "max_replans": 4, "max_steps": 20}}

    def test_01_loop_recovers_from_failed_step_then_completes_real_file(self):
        reg = ToolRegistry(cache=CacheStore())
        target = self.td / "hello.txt"
        reg.register(_spec("qa_write_real",
                           lambda a, c: self._real_write(a, c), risk_level="low", cats=(), props={"path": {"type": "string"}, "text": {"type": "string"}},
                           required=["path", "text"]))
        reg.register(_spec("qa_read_real", lambda a, c: self._real_read(a, c),
                           verify=lambda a, env, vc: {"verified": env.get("ok") and Path(a["path"]).is_file()}, props={"path": {"type": "string"}}, required=["path"]))

        calls = []

        class StubPlanner:
            def __init__(self):
                self.stage = 0

            def plan_next(self, **kw):
                calls.append(kw["feedback"].get("kind"))
                self.stage += 1
                if self.stage == 1:
                    # Deliberate failure: read non-existent file (no side effects committed)
                    return {"action": "tool", "tool": "qa_read_real", "arguments": {"path": str(target)}}
                if self.stage == 2:
                    # Recover by writing real file then reading it
                    return {"action": "tool", "tool": "qa_write_real", "arguments": {"path": str(target), "text": "恢复后真实写入内容"}}
                if self.stage == 3:
                    return {"action": "tool", "tool": "qa_read_real", "arguments": {"path": str(target)}}
                return {"action": "complete", "say": "文件已写入并读回核实"}

        loop = AgentLoop(reg, self.cfg, confirm=lambda p: True)
        phases_seen = []
        loop.phase_cb = lambda p, d: phases_seen.append(p)
        res = loop.run("把测试内容写入临时文件并验证", context=TaskContext(), planner=StubPlanner(),
                       goal_checks=[{"name": "content_ok", "fn": lambda c, o, st: (
                           target.is_file() and target.read_text("utf-8") == "恢复后真实写入内容", "磁盘内容核对")}])
        self.assertTrue(res["ok"], res["say"])
        self.assertTrue(res["goal_verified"])
        self.assertEqual(target.read_text("utf-8"), "恢复后真实写入内容")
        for ph in ("observe", "think", "plan", "act", "verify", "recover", "complete"):
            self.assertIn(ph, phases_seen, f"缺少阶段 {ph}")

    @staticmethod
    def _real_write(a, ctx):
        Path(a["path"]).write_text(a["text"], encoding="utf-8")
        return {"ok": True, "verified": True, "side_effect_committed": True,
                "data": {"path": a["path"], "size": os.path.getsize(a["path"])}}

    @staticmethod
    def _real_read(a, ctx):
        p = Path(a["path"])
        if not p.is_file():
            return {"ok": False, "verified": False, "side_effect_committed": False, "error_code": "E_NOT_FOUND", "error": "文件不存在"}
        return {"ok": True, "verified": True, "side_effect_committed": False, "data": {"text": p.read_text("utf-8")}}

    def test_02_planner_fake_done_rejected_by_environment_goal_check(self):
        reg = ToolRegistry(cache=CacheStore())

        class FakeDonePlanner:
            def __init__(self):
                self.n = 0

            def plan_next(self, **kw):
                self.n += 1
                return {"action": "complete", "say": "模型口头声称已经全部完成！"}

        missing = self.td / "never_created.txt"
        loop = AgentLoop(reg, self.cfg, confirm=lambda p: True)
        res = loop.run("必须真实生成目标文件", context=TaskContext(), planner=FakeDonePlanner(),
                       goal_checks=[{"name": "file_exists", "kind": "file_exists", "path": str(missing)}])
        self.assertFalse(res["ok"])
        self.assertFalse(res["goal_verified"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["error_code"], "E_GOAL_NOT_MET")
        self.assertFalse(missing.exists())

    def test_03_unverified_side_effect_never_reinvoked_even_if_planner_requests_repeat(self):
        reg = ToolRegistry(cache=CacheStore())
        counter_file = self.td / "count.txt"
        counter_file.write_text("0", encoding="utf-8")

        def mut_fn(a, ctx):
            n = int(counter_file.read_text("utf-8")) + 1
            counter_file.write_text(str(n), encoding="utf-8")
            return {"ok": True, "verified": False, "side_effect_committed": True, "data": {"n": n}}

        reg.register(_spec("qa_unverified_mut", mut_fn, verify=lambda a, e, v: {"verified": False, "detail": "模拟后验不可读"},
                           risk_level="medium", cats=(), props={"path": {"type": "string"}}))

        class BlindRepeatPlanner:
            def plan_next(self, **kw):
                return {"action": "tool", "tool": "qa_unverified_mut", "arguments": {"path": "same-target"}}

        loop = AgentLoop(reg, self.cfg, confirm=lambda p: True)
        res = loop.run("执行一个结果无法立即核实的副作用操作", context=TaskContext(), planner=BlindRepeatPlanner())
        self.assertFalse(res["ok"])
        self.assertFalse(res["goal_verified"])
        self.assertEqual(counter_file.read_text("utf-8"), "1", "未核实副作用绝不可因规划器再次请求就重复执行！")
        self.assertEqual(res["error_code"], "E_UNVERIFIED_NO_RETRY")

    def test_04_safety_gate_blocks_payment_denial_and_missing_confirm_channel(self):
        reg = build_tool_registry()
        invoked = []
        reg.register(_spec("qa_pay_action",
                           lambda a, c: (invoked.append(1) or {"ok": True, "verified": True, "side_effect_committed": True, "data": {}}),
                           risk_level="high", cats=("payment",), props={"target_name": {"type": "string"}}))
        loop = AgentLoop(reg, self.cfg, confirm=None)
        # 1) payment with no confirm channel -> E_CONFIRM_UNAVAILABLE, never executed
        r1 = loop.run("支付测试", context=TaskContext(), initial_steps=[
            {"tool": "qa_pay_action", "arguments": {"target_name": "确认支付"}}], planner=None)
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error_code"], "E_CONFIRM_UNAVAILABLE")
        self.assertEqual(invoked, [])

        # 2) user denies -> E_CONFIRM_DENIED, never executed
        loop2 = AgentLoop(reg, self.cfg, confirm=lambda p: False)
        r2 = loop2.run("支付测试", context=TaskContext(), initial_steps=[
            {"tool": "qa_pay_action", "arguments": {"target_name": "确认支付"}}], planner=None)
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error_code"], "E_CONFIRM_DENIED")
        self.assertEqual(invoked, [])

        # 3) manual permission control label is hard-blocked even if user would click confirm
        loop3 = AgentLoop(reg, self.cfg, confirm=lambda p: True)
        r3 = loop3.run("点击权限按钮", context=TaskContext(), initial_steps=[
            {"tool": "uia_invoke", "arguments": {"target_name": "允许此应用更改设备"}}], planner=None)
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error_code"], "E_MANUAL_PERMISSION")

    def test_05_files_organize_dryrun_skips_confirm_but_real_move_requires_it(self):
        gate = ToolSafetyGate(self.cfg)
        reg = build_tool_registry()
        sp = reg.get("files_organize")
        d1 = gate.evaluate("files_organize", {"directory": str(self.td), "rule": "extension", "dry_run": True}, sp, "")
        d2 = gate.evaluate("files_organize", {"directory": str(self.td), "rule": "extension", "dry_run": False}, sp, "")
        self.assertFalse(d1["requires_confirmation"])
        self.assertTrue(d2["requires_confirmation"])
        self.assertIn("save_write", d2["categories"])


class TokenOptimizationTests(unittest.TestCase):
    def test_01_screen_roi_diff_and_jpeg_size_reduction_metrics(self):
        from PIL import Image, ImageDraw
        base = Image.new("RGB", (1280, 800), (245, 247, 250))
        d0 = ImageDraw.Draw(base)
        for y in range(0, 800, 24):
            d0.line((0, y, 1280, y), fill=(220, 225, 235), width=1)
        after = base.copy()
        da = ImageDraw.Draw(after)
        da.rectangle((500, 300, 620, 380), fill=(220, 40, 40))
        da.text((508, 330), "SENTINEL", fill=(255, 255, 255))

        tracker = ScreenChangeTracker(grid=16)
        s0 = tracker.capture(image=base)
        tracker._last = s0  # ensure baseline
        cmp = tracker.compare(tracker.capture(image=after))
        roi = cmp["roi"]
        roi_area = max(0, roi[2] - roi[0]) * max(0, roi[3] - roi[1])
        screen_area = 1280 * 800
        full_jpg = image_jpeg_bytes(after, quality=80)
        crop = crop_roi(after, roi, pad=16)
        roi_jpg = image_jpeg_bytes(crop, quality=80)

        ratio_area = roi_area / screen_area
        ratio_bytes = len(roi_jpg) / max(1, len(full_jpg))
        self.assertLess(cmp["changed_ratio"], 0.2, f"局部小变化瓦片比例应很小：{cmp['changed_ratio']}")
        self.assertLess(ratio_area, 0.10, f"ROI 面积占比应远小于全屏：{ratio_area:.4f}")
        self.assertLess(ratio_bytes, 0.5, f"局部截图 JPEG 字节占比：{ratio_bytes:.4f}")
        print(f"\n[TOKEN-METRIC] screen_change_tiles={cmp['changed_ratio']} roi_area_ratio={ratio_area:.4f} "
              f"roi_jpeg_bytes={len(roi_jpg)} full_jpeg_bytes={len(full_jpg)} byte_ratio={ratio_bytes:.4f}")

    def test_02_uia_summary_history_compression_and_cache_metrics(self):
        raw = []
        for i in range(400):
            raw.append({"name": "" if i % 3 else f"按钮{i}", "role": "Pane" if i % 3 else "Button",
                        "automationId": f"Ctl_{i}_long_identifier_string", "isPassword": False,
                        "value": "SECRET_SHOULD_NEVER_APPEAR" if i == 10 else ""})
        raw[10]["isPassword"] = True
        raw_json = json.dumps(raw, ensure_ascii=False)
        summary = summarize_uia(raw, max_nodes=80, max_chars=4000)
        self.assertNotIn("SECRET_SHOULD_NEVER_APPEAR", summary)
        uia_ratio = len(summary) / len(raw_json)
        self.assertLess(uia_ratio, 0.35)

        steps = [{"tool": f"tool_{i}", "ok": True, "verified": True, "layer": "uia", "args": {"target_name": f"控件{i}"},
                  "data": {"big": "x" * 600, "rows": list(range(50))}, "ts": time.time()} for i in range(40)]
        hist_raw = json.dumps(steps, ensure_ascii=False)
        hist_c = compress_step_history(steps, keep_recent=4, max_chars=3500)
        hist_ratio = len(hist_c) / len(hist_raw)
        self.assertLess(hist_ratio, 0.45)
        print(f"\n[TOKEN-METRIC] uia_raw_chars={len(raw_json)} uia_summary_chars={len(summary)} uia_ratio={uia_ratio:.4f} "
              f"hist_raw_chars={len(hist_raw)} hist_comp_chars={len(hist_c)} hist_ratio={hist_ratio:.4f}")


class ScriptMatchingTests(unittest.TestCase):
    def test_01_reusable_tool_plan_matching_read_only(self):
        from agent_runtime import AgentSessionRuntime
        with tempfile.TemporaryDirectory(prefix="ds-match-") as td:
            rt = AgentSessionRuntime(cfg={"data_dir": td, "agent_core": {"enabled": True}}, data_dir=td)
            saved = rt.plans.save({
                "title": "整理下载文件夹按扩展名",
                "steps": [{"tool": "files_mkdir", "arguments": {"path": str(Path(td) / "outdir")}}],
            }, rt.registry)
            self.assertTrue(saved["ok"])
            hits = rt.match_reusable_scripts("整理文件夹 按扩展名", limit=3)
            self.assertTrue(any(h["id"] == saved["id"] and h["kind"] == "tool_plan" for h in hits), hits)
            # Matching is read-only: plans list count unchanged and nothing executed
            self.assertEqual(len(rt.plans.list()), 1)


if __name__ == "__main__":
    unittest.main()
