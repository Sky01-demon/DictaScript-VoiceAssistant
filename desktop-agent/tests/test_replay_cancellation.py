"""Targeted offline regression: ToolPlan replay cancellation boundaries.

Uses the real AgentLoop.run_replay, TaskContext, ToolRegistry and ToolSafetyGate
with synthetic tools/recorders only. No desktop, network, microphone, model or
real user data is touched.
"""
from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_loop import AgentLoop, EnvironmentObserver  # noqa: E402
from task_context import TaskContext  # noqa: E402
from tool_registry import ToolRegistry, ToolSpec  # noqa: E402


class ReplayCancellationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="replay-cancel-")
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = self._tmp.name
        self.actions: list[str] = []
        self.stop_flag = {"stop": False}
        self._registries: list[ToolRegistry] = []

    def tearDown(self):
        for reg in self._registries:
            try:
                reg.shutdown()
            except Exception:
                pass

    # ------------------------------------------------------------------ helpers

    def spec(self, name: str, fn, *, risk: str = "read", cats: tuple[str, ...] = (),
             verify=None) -> ToolSpec:
        return ToolSpec(
            name=name,
            description=f"合成测试工具 {name}",
            parameters={"type": "object", "properties": {"value": {"type": "string"}},
                        "required": [], "additionalProperties": False},
            output_schema={"type": "object"},
            when_to_use=["合成回放测试"],
            risk_level=risk,
            risk_categories=tuple(cats),
            timeout_sec=5.0,
            verify=verify or (lambda args, env, ctx: {"verified": True, "detail": "synthetic-ok"}),
            recordable=True,
            replayable=True,
            parameterizable=True,
            fn=fn,
        )

    def loop(self, specs: list[ToolSpec], *, external_stop=None, phase_cb=None,
             settle_ms: int = 0, cls=AgentLoop) -> AgentLoop:
        reg = ToolRegistry()
        for sp in specs:
            reg.register(sp)
        self._registries.append(reg)
        loop = cls(
            reg,
            {"safety": {"execution_style": "fluid"}},
            observer=EnvironmentObserver(probes={}, screen_enabled=False),
            external_stop=external_stop if external_stop is not None else (lambda: self.stop_flag["stop"]),
            phase_cb=phase_cb,
            data_dir=self.data_dir,
        )
        loop.lcfg.settle_ms = settle_ms
        return loop

    def ok_tool(self, name: str, *, risk: str = "read", cats: tuple[str, ...] = (), on_call=None):
        def fn(args, ctx):
            self.actions.append(name)
            if on_call is not None:
                on_call(args, ctx)
            return {"ok": True, "data": {"value": name}}
        return self.spec(name, fn, risk=risk, cats=cats)

    def invalid_tool(self, name: str):
        def fn(args, ctx):
            self.actions.append(name)
            return {"ok": False, "error_code": "E_SYNTHETIC_FAIL", "error": "合成失败"}
        return self.spec(name, fn)

    def unverified_tool(self, name: str):
        def fn(args, ctx):
            self.actions.append(name)
            return {"ok": True, "data": {"value": name}}
        return self.spec(name, fn, verify=lambda args, env, ctx: {"verified": False, "detail": "环境未核实"})

    def step(self, tool: str, expect: dict | None = None):
        return {"tool": tool, "arguments": {}, "expect": expect if expect is not None else {"ok": True, "verified": True}}

    def replay(self, loop: AgentLoop, steps: list[dict], *, ctx: TaskContext | None = None,
               confirm_cb=None):
        ctx = ctx or TaskContext()
        res = loop.run_replay(steps, {}, context=ctx, confirm_cb=confirm_cb, title="取消回归")
        return res, ctx

    def assert_history_consistent(self, res: dict, ctx: TaskContext, *, turn_cancelled: bool):
        turn = ctx.turns[-1]
        self.assertIs(turn, ctx.current_turn)
        self.assertEqual(turn["ok"], res["ok"])
        self.assertEqual(turn["verified"], res["verified"])
        self.assertEqual(turn["cancelled"], res["cancelled"])
        self.assertIs(turn["cancelled"], turn_cancelled)
        self.assertEqual(turn["say"], res["say"])
        self.assertEqual(len(turn["steps"]), len(res["agent"]["steps"]))
        self.assertEqual(ctx.state, "cancelled" if res["cancelled"] else ("completed" if res["ok"] and res["verified"] else "failed"))
        self.assertEqual(ctx.counters["tool_calls"], len(res["agent"]["steps"]))
        self.assertEqual(ctx.counters["verified_steps"], sum(1 for s in res["agent"]["steps"] if s.get("verified")))
        self.assertEqual(len(res["actions"]), len(res["agent"]["steps"]))
        self.assertEqual(res["attempted"], len(res["agent"]["steps"]))
        self.assertEqual(res["executed"], sum(1 for s in res["agent"]["steps"] if s.get("verified")))
        self.assertEqual(len(res["execution"]["results"]), len(res["agent"]["steps"]))
        for rec, out in zip(res["agent"]["steps"], res["execution"]["results"]):
            self.assertEqual(rec["tool"], out["tool"])
            self.assertEqual(rec["ok"], out["ok"])
            self.assertEqual(rec["verified"], out["verified"])
        self.assertEqual(res["agent"]["model_calls"], 0)
        self.assertTrue(res["agent"]["model_calls_zero_confirmed"])
        self.assertFalse(turn.get("rolled_back"))

    def assert_cancelled(self, res: dict, ctx: TaskContext, *, attempted: int, executed: int):
        self.assertTrue(res["cancelled"])
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertFalse(res["goal_verified"])
        self.assertEqual(res["error_code"], "E_CANCELLED")
        self.assertEqual((res["attempted"], res["executed"]), (attempted, executed))
        self.assertTrue(("停止" in res["say"]) or ("取消" in res["say"]), res["say"])
        self.assertNotIn("已撤销", res["say"])
        self.assertNotIn("已回滚", res["say"])
        self.assertFalse(ctx.turns[-1].get("rolled_back"))
        self.assert_history_consistent(res, ctx, turn_cancelled=True)

    # ------------------------------------------------------------------ controls

    def test_normal_success_is_unchanged(self):
        loop = self.loop([self.ok_tool("syn_a"), self.ok_tool("syn_b")])
        res, ctx = self.replay(loop, [self.step("syn_a"), self.step("syn_b")])
        self.assertEqual((res["ok"], res["verified"], res["goal_verified"], res["cancelled"]), (True, True, True, False))
        self.assertEqual(res["error_code"], "")
        self.assertEqual((res["attempted"], res["executed"]), (2, 2))
        self.assertEqual(self.actions, ["syn_a", "syn_b"])
        self.assertEqual(ctx.state, "completed")
        self.assert_history_consistent(res, ctx, turn_cancelled=False)

    def test_normal_failure_and_unverified_are_unchanged(self):
        loop = self.loop([self.invalid_tool("syn_fail"), self.ok_tool("syn_after")])
        res, ctx = self.replay(loop, [self.step("syn_fail"), self.step("syn_after")])
        self.assertEqual((res["ok"], res["verified"], res["cancelled"]), (False, False, False))
        self.assertEqual(res["error_code"], "E_SYNTHETIC_FAIL")
        self.assertEqual((res["attempted"], res["executed"]), (1, 0))
        self.assertEqual(self.actions, ["syn_fail"])
        self.assertIn("未通过验证", res["say"])
        self.assert_history_consistent(res, ctx, turn_cancelled=False)

        self.actions.clear()
        loop2 = self.loop([self.unverified_tool("syn_unver"), self.ok_tool("syn_after")])
        res2, ctx2 = self.replay(loop2, [self.step("syn_unver"), self.step("syn_after")])
        self.assertEqual((res2["ok"], res2["verified"], res2["cancelled"]), (False, False, False))
        self.assertEqual(self.actions, ["syn_unver"])
        self.assertEqual((res2["attempted"], res2["executed"]), (1, 0))
        self.assertIn("未通过验证", res2["say"])
        self.assert_history_consistent(res2, ctx2, turn_cancelled=False)

    def test_confirmation_denied_and_allowed_controls_are_unchanged(self):
        tool = self.ok_tool("syn_sensitive", cats=("delete",))
        loop = self.loop([tool, self.ok_tool("syn_after")])
        seen = []

        def deny(_payload):
            seen.append("deny")
            return False

        res, ctx = self.replay(loop, [self.step("syn_sensitive"), self.step("syn_after")], confirm_cb=deny)
        self.assertEqual((res["ok"], res["verified"], res["cancelled"]), (False, False, False))
        self.assertEqual(res["error_code"], "E_CONFIRM_DENIED")
        self.assertEqual((res["attempted"], res["executed"]), (0, 0))
        self.assertEqual(self.actions, [])
        self.assertEqual(seen, ["deny"])
        self.assertIn("未获确认", res["say"])
        self.assert_history_consistent(res, ctx, turn_cancelled=False)

        loop2 = self.loop([self.ok_tool("syn_sensitive", cats=("delete",))])
        seen2 = []

        def allow(_payload):
            seen2.append("allow")
            return True

        res2, ctx2 = self.replay(loop2, [self.step("syn_sensitive")], confirm_cb=allow)
        self.assertEqual((res2["ok"], res2["verified"], res2["cancelled"]), (True, True, False))
        self.assertEqual(res2["attempted"], 1)
        self.assertEqual(self.actions, ["syn_sensitive"])
        self.assertEqual(seen2, ["allow"])
        self.assert_history_consistent(res2, ctx2, turn_cancelled=False)

    # ------------------------------------------------------------------ last / only tool cancellation

    def test_single_tool_external_stop_during_execution_is_cancelled(self):
        tool = self.ok_tool("syn_cancel_ext", on_call=lambda args, ctx: self.stop_flag.__setitem__("stop", True))
        loop = self.loop([tool])
        res, ctx = self.replay(loop, [self.step("syn_cancel_ext")])
        self.assert_cancelled(res, ctx, attempted=1, executed=1)
        self.assertEqual(self.actions, ["syn_cancel_ext"])
        self.assertEqual(res["agent"]["steps"][0]["tool"], "syn_cancel_ext")
        self.assertTrue(res["agent"]["steps"][0]["verified"])
        self.assertNotIn("全部经环境核实", res["say"])

    def test_single_tool_internal_cancel_during_execution_is_cancelled(self):
        tool = self.ok_tool("syn_cancel_int", on_call=lambda args, ctx: ctx.task_ctx.cancel())
        loop = self.loop([tool])
        res, ctx = self.replay(loop, [self.step("syn_cancel_int")])
        self.assert_cancelled(res, ctx, attempted=1, executed=1)
        self.assertEqual(self.actions, ["syn_cancel_int"])
        self.assertTrue(res["agent"]["steps"][0]["verified"])

    def test_tool_returning_e_cancelled_is_cancelled_even_without_next_loop(self):
        def cancel_inside(args, ctx):
            self.actions.append("syn_tool_cancel")
            self.stop_flag["stop"] = True
            ctx.check()  # raises ToolError(E_CANCELLED) after the handler started

        tool = self.spec("syn_tool_cancel", cancel_inside, risk="low")
        loop = self.loop([tool])
        res, ctx = self.replay(loop, [self.step("syn_tool_cancel")])
        self.assert_cancelled(res, ctx, attempted=1, executed=0)
        self.assertEqual(self.actions, ["syn_tool_cancel"])
        rec = res["agent"]["steps"][0]
        self.assertFalse(rec["ok"])
        self.assertFalse(rec["verified"])
        self.assertEqual(rec["error_code"], "E_CANCELLED")

    def test_multi_step_last_tool_cancel_is_cancelled_and_keeps_prior_steps(self):
        for mode in ("external", "internal"):
            with self.subTest(mode=mode):
                self.actions.clear()
                self.stop_flag["stop"] = False
                first = self.ok_tool("syn_first")
                if mode == "external":
                    last = self.ok_tool("syn_last", on_call=lambda a, c: self.stop_flag.__setitem__("stop", True))
                else:
                    last = self.ok_tool("syn_last", on_call=lambda a, c: c.task_ctx.cancel())
                loop = self.loop([first, last])
                res, ctx = self.replay(loop, [self.step("syn_first"), self.step("syn_last")])
                self.assert_cancelled(res, ctx, attempted=2, executed=2)
                self.assertEqual(self.actions, ["syn_first", "syn_last"])
                self.assertTrue(all(s["verified"] for s in res["agent"]["steps"]))

    def test_multi_step_non_last_tool_cancel_stops_later_steps(self):
        for mode in ("external", "internal"):
            with self.subTest(mode=mode):
                self.actions.clear()
                self.stop_flag["stop"] = False
                first = self.ok_tool("syn_first")
                if mode == "external":
                    second = self.ok_tool("syn_second", on_call=lambda a, c: self.stop_flag.__setitem__("stop", True))
                else:
                    second = self.ok_tool("syn_second", on_call=lambda a, c: c.task_ctx.cancel())
                third = self.ok_tool("syn_third")
                loop = self.loop([first, second, third])
                res, ctx = self.replay(loop, [self.step("syn_first"), self.step("syn_second"), self.step("syn_third")])
                self.assert_cancelled(res, ctx, attempted=2, executed=2)
                self.assertEqual(self.actions, ["syn_first", "syn_second"])

    def test_non_last_pre_exec_cancel_never_calls_that_tool(self):
        calls = {"n": 0}

        def hook(_tool):
            calls["n"] += 1
            if calls["n"] == 2:
                self.stop_flag["stop"] = True

        loop = self.loop([self.ok_tool("syn_first"), self.ok_tool("syn_second"), self.ok_tool("syn_third")])
        loop.tool_hook = hook
        res, ctx = self.replay(loop, [self.step("syn_first"), self.step("syn_second"), self.step("syn_third")])
        self.assert_cancelled(res, ctx, attempted=1, executed=1)
        self.assertEqual(self.actions, ["syn_first"])
        self.assertEqual(calls["n"], 2)

    # ------------------------------------------------------------------ confirmation / pre-execution

    def test_confirmation_callback_cancel_never_executes_tool(self):
        for mode in ("external", "internal"):
            with self.subTest(mode=mode):
                self.actions.clear()
                self.stop_flag["stop"] = False
                ctx = TaskContext()
                tool = self.ok_tool("syn_sensitive", cats=("delete",))
                loop = self.loop([tool])

                def confirm_then_cancel(_payload, _mode=mode):
                    if _mode == "external":
                        self.stop_flag["stop"] = True
                    else:
                        ctx.cancel()
                    return True

                res = loop.run_replay([self.step("syn_sensitive")], {}, context=ctx,
                                      confirm_cb=confirm_then_cancel, title="确认中取消")
                self.assert_cancelled(res, ctx, attempted=0, executed=0)
                self.assertEqual(self.actions, [])

    def test_cancel_after_confirmation_before_execution_never_starts_tool(self):
        for mode in ("external", "internal"):
            with self.subTest(mode=mode):
                self.actions.clear()
                self.stop_flag["stop"] = False
                ctx = TaskContext()
                tool = self.ok_tool("syn_sensitive", risk="low", cats=("delete",))
                loop = self.loop([tool])

                def hook(_tool):
                    if mode == "external":
                        self.stop_flag["stop"] = True
                    else:
                        ctx.cancel()

                loop.tool_hook = hook
                res = loop.run_replay([self.step("syn_sensitive")], {}, context=ctx,
                                      confirm_cb=lambda _p: True, title="确认后取消")
                self.assert_cancelled(res, ctx, attempted=0, executed=0)
                self.assertEqual(self.actions, [], "取消到达后不得启动工具")

    # ------------------------------------------------------------------ verification / settle / final receipt

    def test_cancel_during_verification_of_last_step_is_cancelled(self):
        for mode in ("external", "internal"):
            with self.subTest(mode=mode):
                self.actions.clear()
                self.stop_flag["stop"] = False
                ctx = TaskContext()
                fired = {"done": False}

                def phase(name, _detail):
                    if name == "verify" and not fired["done"]:
                        fired["done"] = True
                        if mode == "external":
                            self.stop_flag["stop"] = True
                        else:
                            ctx.cancel()

                loop = self.loop([self.ok_tool("syn_verify_cancel")], phase_cb=phase)
                res = loop.run_replay([self.step("syn_verify_cancel")], {}, context=ctx, title="验证中取消")
                self.assert_cancelled(res, ctx, attempted=1, executed=1)
                self.assertEqual(self.actions, ["syn_verify_cancel"])
                self.assertTrue(res["agent"]["steps"][0]["verified"])

    def test_cancel_during_settle_preserves_verified_step_and_stops_next(self):
        timer = {"obj": None}

        def phase(name, _detail):
            if name == "verify" and timer["obj"] is None:
                timer["obj"] = threading.Timer(0.05, lambda: self.stop_flag.__setitem__("stop", True))
                timer["obj"].daemon = True
                timer["obj"].start()

        loop = self.loop(
            [self.ok_tool("syn_settle", risk="low"), self.ok_tool("syn_after")],
            phase_cb=phase,
            settle_ms=300,
        )
        res, ctx = self.replay(loop, [self.step("syn_settle"), self.step("syn_after")])
        timer["obj"].join(timeout=1.5)
        self.assert_cancelled(res, ctx, attempted=1, executed=1)
        self.assertEqual(self.actions, ["syn_settle"])
        self.assertTrue(res["agent"]["steps"][0]["verified"])

    def test_cancel_arriving_right_after_settle_is_not_lost(self):
        class LateAfterSettleLoop(AgentLoop):
            late_flag = None

            def _sleep_interruptible(self, context, seconds):
                super()._sleep_interruptible(context, seconds)
                if self.late_flag is not None:
                    self.late_flag["stop"] = True

        loop = self.loop([self.ok_tool("syn_settle_late", risk="low")], settle_ms=10, cls=LateAfterSettleLoop)
        loop.late_flag = self.stop_flag
        res, ctx = self.replay(loop, [self.step("syn_settle_late")])
        self.assert_cancelled(res, ctx, attempted=1, executed=1)
        self.assertEqual(self.actions, ["syn_settle_late"])
        self.assertTrue(res["agent"]["steps"][0]["verified"])

    def test_cancel_arriving_at_final_receipt_is_not_reported_as_success(self):
        class StopBeforeFinalReceiptLoop(AgentLoop):
            final_flag = None

            def _replay_finish(self, context, results, ok, verified, cancelled, t0, say, code, base_mc):
                if ok and not cancelled and self.final_flag is not None:
                    self.final_flag["stop"] = True
                return super()._replay_finish(context, results, ok, verified, cancelled, t0, say, code, base_mc)

        loop = self.loop([self.ok_tool("syn_final")], settle_ms=0, cls=StopBeforeFinalReceiptLoop)
        loop.final_flag = self.stop_flag
        res, ctx = self.replay(loop, [self.step("syn_final")])
        self.assert_cancelled(res, ctx, attempted=1, executed=1)
        self.assertEqual(self.actions, ["syn_final"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
