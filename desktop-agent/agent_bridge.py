"""JS bridge methods for Agent Core runtime and ToolPlan preview/replay.

Kept in a dedicated mixin so DesktopWebApi inherits them while preserving __dir__ whitelisting.
Every method name uses lowercase letters and underscores only ([a-z_]+).
"""
from __future__ import annotations

import secrets
import threading
import time
from typing import Any


def _fail(msg: str, code: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error": str(msg)[:240]}
    if code:
        out["error_code"] = code
    return out


def _clean_params(params: Any) -> dict[str, Any] | None:
    if params is None:
        return {}
    if not isinstance(params, dict) or len(params) > 32:
        return None
    out = {}
    for k, v in params.items():
        if type(k) is not str or not k or len(k) > 64:
            return None
        if v is None or isinstance(v, (bool, int)):
            out[k] = v
        elif isinstance(v, float):
            if v != v or v in (float("inf"), float("-inf")):
                return None
            out[k] = v
        elif isinstance(v, str) and len(v) <= 2000:
            out[k] = v
        else:
            return None
    return out


class AgentBridgeMixin:
    """Requires DesktopWebApi attributes: lock, state, cfg, agent, _reader, _settings_locked, _hook_confirm, _result_summary."""

    def _rt_existing(self):
        return getattr(self.agent, "_agent_runtime", None)

    def _rt_ensure(self):
        import agent_runtime
        return agent_runtime.get_runtime(self.agent)

    def agent_pause(self):
        rt = self._rt_existing()
        if rt is None:
            return _fail("当前没有正在运行的智能体任务。", "E_NOT_RUNNING")
        r = rt.pause()
        return {**r, "agent": rt.public_state()}

    def agent_resume(self):
        rt = self._rt_existing()
        if rt is None:
            return _fail("当前没有暂停中的智能体任务。", "E_NOT_RUNNING")
        r = rt.resume()
        return {**r, "agent": rt.public_state()}

    def agent_steer(self, text):
        txt = str(text or "").strip()
        if not txt or len(txt) > 1000:
            return _fail("追加/纠正内容为空或过长。", "E_INVALID_ARGS")
        rt = self._rt_existing()
        if rt is None or self.context_not_running(rt):
            return _fail("当前没有正在执行或暂停的智能体任务可接收追加；请直接发送新指令。", "E_NOT_RUNNING")
        r = rt.steer(txt)
        return {**r, "agent": rt.public_state()}

    @staticmethod
    def context_not_running(rt) -> bool:
        return rt.context.state not in ("running", "paused")

    def agent_state(self):
        rt = self._rt_existing()
        if rt is None:
            return {"ok": True, "agent": {
                "running": False, "state": "idle", "phase": "idle", "current_tool": "",
                "last_verified": None, "steps_done": 0, "model_calls": 0, "cache_hits": 0, "can_save_trace": False,
            }, "plans": []}
        try:
            return {"ok": True, "agent": rt.public_state(), "plans": rt.plans.list(20)}
        except Exception:
            return _fail("读取智能体状态失败。", "E_AGENT_STATE")

    def agent_save_last(self, title=None):
        with self.lock:
            if self.state.get("busy"):
                return _fail("请先等当前任务完成或停止后再保存刚才的过程。")
            t = None if title is None else str(title)[:60]
        rt = self._rt_ensure()
        return rt.save_last_process(t)

    def agent_plan_list(self):
        try:
            rt = self._rt_ensure()
            return {"ok": True, "plans": rt.plans.list(50)}
        except Exception:
            return _fail("无法读取工具脚本列表。")

    def agent_plan_preview(self, plan_id, params=None):
        clean = _clean_params(params)
        if clean is None or type(plan_id) is not str:
            return _fail("参数格式不正确，请检查参数名称和值。")
        rt = self._rt_ensure()
        with self.lock:
            self._script_review = None
            if self._settings_locked() or self.state.get("script_generating"):
                return _fail("请先结束当前任务、录音或确认后再预览工具脚本。")
            # Fresh preview opens a fresh consent window (never inside replay).
            self.agent.stop.reset()
            try:
                res = rt.preview_plan(plan_id, clean)
            except Exception:
                return _fail("无法预览该工具脚本。")
            if self.agent.stop.event.is_set():
                rt.plans.revoke_all()
                return _fail("预览已取消，请重新核对脚本。")
            return res

    def agent_plan_replay(self, plan_id, params=None, review_id=None):
        # Accept (plan_id, review_id) or (plan_id, params, review_id)
        if review_id is None and type(params) is str and len(params) == 32:
            review_id, params = params, None
        clean = _clean_params(params)
        if clean is None or type(plan_id) is not str or type(review_id) is not str or not review_id:
            return _fail("参数或预览凭证格式不正确。")

        rt = self._rt_ensure()
        with self.lock:
            # Never reset stop here: a stop that arrived after preview must outlive Play.
            if (getattr(self, "_voice_queue", None) is not None
                    or getattr(self, "_voice_queue_drain_pending", False)):
                return _fail("有一条语音正在排队，请先取消排队或等它执行。")
            if (self.agent.stop.event.is_set() or self._settings_locked() or self.state.get("continuous")
                    or self.state.get("script_generating")):
                return _fail("请先停止录音、持续对话或当前操作，并确保本次预览后未按停止。")
            consumed = rt.plans.consume_ticket(plan_id, review_id, parameters=clean, registry=runtime_registry(rt))
            if not consumed.get("ok"):
                return _fail(consumed.get("error") or "回放凭证无效，请重新预览。", consumed.get("error_code") or "")
            if self.agent.stop.event.is_set() or self._closing:
                return _fail("回放已停止，未执行任何步骤。", "E_CANCELLED")

            self._last_reusable = None
            self._last_reusable_id = None
            self._run_started = time.time()
            steps_snapshot = list(consumed["steps"])
            title_snapshot = str(consumed["title"])
            self.state.update(busy=True, phase="executing", status="正在回放智能体工具脚本（零模型调用）…",
                              status_kind="executing", plan=None, result=None, task=None, notice=None)

        def work():
            try:
                if self._closing or self.agent.stop.event.is_set():
                    result = {"ok": False, "cancelled": True, "say": "回放已停止，未继续执行剩余步骤。", "executed": 0}
                else:
                    result = rt.run_consumed_plan_steps(steps_snapshot, title_snapshot, confirm_cb=self._hook_confirm)
            except Exception:
                result = {"ok": False, "error_code": "E_REPLAY", "say": "工具脚本回放异常中止，未自动重试。", "executed": 0}
            with self.lock:
                stopped = bool(result.get("cancelled"))
                ok = bool(result.get("ok")) and bool(result.get("goal_verified", result.get("verified", True))) and not stopped
                count = int(result.get("executed") or 0)
                msg = str(result.get("say") or result.get("error") or "回放结束。")
                summary = {
                    "ok": ok, "route": "agent_core", "executed": count, "say": msg,
                    "cancelled": stopped, "error": "" if ok or stopped else msg,
                    "error_code": "" if ok or stopped else str(result.get("error_code") or "E_REPLAY"),
                    "unverified": not ok and not stopped,
                    "execution": {"results": [], "unverified": not ok and not stopped},
                    "descriptions": [],
                    "run_id": "planreplay-" + secrets.token_hex(6),
                }
                self.state.update(busy=False, phase="cancelled" if stopped else "done" if ok else "error",
                                  status_kind="info" if stopped else "ok" if ok else "error", status=msg,
                                  plan=None, result=self._result_summary(summary))
                try:
                    self._reader.remember(self.state["result"])
                except Exception:
                    pass
                try:
                    self.agent._audit({
                        "phase": "agent_tool_plan_replay", "route": "agent_core", "tool_script_id": plan_id,
                        "executed": count, "ok": ok, "verified": bool(result.get("verified")),
                        "cancelled": stopped, "model_called": False,
                        "model_calls": int(((result.get("agent") or {}).get("model_calls")) or 0),
                    })
                except Exception:
                    pass

        self.worker = threading.Thread(target=work, name="dictascript-agent-plan-replay", daemon=True)
        self.worker.start()
        return {"ok": True}


def runtime_registry(rt):
    return rt.registry
