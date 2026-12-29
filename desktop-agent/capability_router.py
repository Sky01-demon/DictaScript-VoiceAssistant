"""Layered capability router: pick cheapest reliable mechanism and switch on failure safely.

Canonical priority (user requirement 三):
  1. native_api       系统原生 API（文件、Win32、ShellExecute）
  2. app_api          应用程序接口（Office/WPS COM、应用官方接口）
  3. browser_dom      浏览器 DOM / CDP
  4. uia              Windows UI Automation
  5. ocr              本地 OCR 文字与位置
  6. vision           多模态视觉模型（消耗 token 与网络，最后才用）
  7. physical_input   物理鼠标键盘（干扰最高，最后兜底）

Safety invariant:
- Never fall through to another layer for a side-effecting action after effects may already be committed.
- ``ok=True`` with ``verified=False`` never triggers an automatic click/press on a lower layer.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import time
from typing import Any, Callable

from tool_registry import LAYERS, ToolContext

LAYER_RANK = {name: i + 1 for i, name in enumerate(LAYERS)}


@dataclass
class LayerCandidate:
    layer: str
    fn: Callable[[dict[str, Any], ToolContext], dict[str, Any]]
    available: Callable[[dict[str, Any], ToolContext], str | None] | None = None
    idempotent: bool = False
    note: str = ""

    def __post_init__(self):
        if self.layer not in LAYER_RANK:
            raise ValueError(f"未知能力层: {self.layer}")


@dataclass
class RouteResult:
    ok: bool
    verified: bool
    layer: str | None
    data: Any = None
    error_code: str = ""
    error: str = ""
    attempts: list[dict[str, Any]] = field(default_factory=list)
    needs_reobserve: bool = False
    side_effect_committed: bool = False
    layers_skipped: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "verified": self.verified,
            "layer": self.layer,
            "data": self.data,
            "error_code": self.error_code,
            "error": self.error,
            "layer_attempts": self.attempts,
            "layers_skipped": self.layers_skipped,
            "needs_reobserve": self.needs_reobserve,
            "side_effect_committed": self.side_effect_committed,
        }


class CapabilityRouter:
    """Orders candidates by canonical layer priority and executes with safe fallback."""

    def __init__(self, order: list[str] | tuple[str, ...] | None = None):
        self.order = tuple(order) if order else LAYERS
        if any(l not in LAYER_RANK for l in self.order):
            raise ValueError("路由层级顺序包含未知层")

    def run(self, candidates: list[LayerCandidate], args: dict[str, Any], ctx: ToolContext,
            *, max_attempts: int = 4) -> RouteResult:
        ctx.check()
        ordered = sorted(enumerate(candidates), key=lambda pair: (self.order.index(pair[1].layer)
                         if pair[1].layer in self.order else 99, pair[0]))
        attempts: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        last: dict[str, Any] | None = None
        executed = 0

        for _, cand in ordered:
            ctx.check()
            if executed >= max_attempts:
                skipped.append({"layer": cand.layer, "reason": "达到单层路由尝试上限，未继续换层重试"})
                continue
            if cand.available is not None:
                try:
                    why = cand.available(args, ctx)
                except Exception as exc:
                    why = f"可用性检查失败（{type(exc).__name__}）"
                if why:
                    skipped.append({"layer": cand.layer, "reason": str(why)[:140]})
                    continue
            executed += 1
            t0 = time.monotonic()
            try:
                out = cand.fn(args, ctx)
            except Exception as exc:
                out = {"ok": False, "verified": False,
                       "error_code": getattr(exc, "code", "E_LAYER_EXCEPTION"),
                       "error": f"{cand.layer} 层异常（{type(exc).__name__}）",
                       "side_effect_committed": getattr(exc, "safe_to_fallback", False) is False}
            if not isinstance(out, dict):
                out = {"ok": False, "verified": False, "error_code": "E_LAYER_FORMAT", "error": "层返回格式无效", "side_effect_committed": True}
            ok = out.get("ok") is True
            verified = out.get("verified") is True
            committed = out.get("side_effect_committed")
            if not isinstance(committed, bool):
                committed = False if (cand.idempotent or ok) else True
            ms = round((time.monotonic() - t0) * 1000, 2)
            attempts.append({
                "layer": cand.layer, "ok": ok, "verified": verified, "ms": ms,
                "committed": committed,
                "error_code": "" if ok else str(out.get("error_code") or "E_LAYER_FAILED")[:60],
            })
            last = dict(out)
            last["layer"] = cand.layer

            if ok and verified:
                res = RouteResult(ok=True, verified=True, layer=cand.layer, data=out.get("data"),
                                  attempts=attempts, layers_skipped=skipped)
                if len(attempts) > 1:
                    res.attempts[-1]["switched_after_layers"] = len(attempts) - 1
                return res

            if ok and not verified:
                # Dispatched but unconfirmed: never blind-click again on another layer.
                return RouteResult(ok=True, verified=False, layer=cand.layer, data=out.get("data"),
                                   attempts=attempts, layers_skipped=skipped,
                                   needs_reobserve=True, side_effect_committed=committed,
                                   error_code=str(out.get("error_code") or "E_UNVERIFIED"),
                                   error=str(out.get("error") or "已执行但结果未核实，需要重新观察环境，不会换层盲点。")[:300])

            # Failed call: safe to switch layers ONLY when nothing was committed (or candidate explicitly idempotent+safe).
            safe_switch = (out.get("safe_to_fallback") is True) or (committed is False) or (cand.idempotent and committed is False)
            if not safe_switch:
                return RouteResult(ok=False, verified=False, layer=cand.layer,
                                   data=out.get("data"), attempts=attempts, layers_skipped=skipped,
                                   needs_reobserve=True, side_effect_committed=committed,
                                   error_code=str(out.get("error_code") or "E_LAYER_FAILED"),
                                   error=str(out.get("error") or "该层操作失败且可能已产生副作用，已停止换层重试，等待重新观察。")[:300])
            last_error_code = str(out.get("error_code") or "E_LAYER_FAILED")
            last["error_code"] = last_error_code

        code = str((last or {}).get("error_code") or "E_ALL_LAYERS_UNAVAILABLE")
        msg = str((last or {}).get("error") or "所有可用执行层均未能完成该操作，已停止而不是盲目重试。")
        return RouteResult(ok=False, verified=False, layer=None, data=(last or {}).get("data"),
                           attempts=attempts, layers_skipped=skipped,
                           error_code=code, error=msg[:300])
