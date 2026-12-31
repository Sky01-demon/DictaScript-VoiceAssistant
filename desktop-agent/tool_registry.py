"""Extensible Tool Registry: schemas, risk metadata, timeouts, verification and dispatch.

Design rules:
- Every tool declares metadata + JSON Schema for inputs and outputs + verification callable.
- No tool is dispatched by name string concatenation or getattr on untrusted input.
- Failed side-effecting calls are never silently retried by the router or loop.
- Tool names use [a-z0-9_] (valid both as Python identifiers and OpenAI function names).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import threading
import time
from typing import Any, Callable

RISK_LEVELS = ("read", "low", "medium", "high", "critical")
LAYERS = ("native_api", "app_api", "browser_dom", "uia", "ocr", "vision", "physical_input")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


class SchemaError(ValueError):
    pass


def validate_json(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Strict, bounded JSON Schema subset validator (never echoes secret values)."""
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: 非法 schema 定义")
    # An empty schema accepts every value; the caller already type-checked.
    if not schema:
        return
    if "const" in schema and value != schema["const"]:
        raise SchemaError(f"{path}: 值不等于指定常量")
    if "enum" in schema:
        opts = schema["enum"]
        if not isinstance(opts, list) or not any(_eq_json(value, x) for x in opts):
            raise SchemaError(f"{path}: 值不在允许枚举内")
    t = schema.get("type")
    if t is not None:
        types = t if isinstance(t, list) else [t]
        if not any(_match_type(value, item) for item in types):
            raise SchemaError(f"{path}: 类型应为 {t}")
    if "anyOf" in schema:
        subs = schema["anyOf"]
        if not isinstance(subs, list) or not subs:
            raise SchemaError(f"{path}: anyOf 为空")
        for sub in subs:
            try:
                validate_json(value, sub, path)
                break
            except SchemaError:
                continue
        else:
            raise SchemaError(f"{path}: 不满足 anyOf 任一分支")
    if "oneOf" in schema:
        subs = schema["oneOf"]
        hits = 0
        for sub in subs if isinstance(subs, list) else []:
            try:
                validate_json(value, sub, path)
                hits += 1
            except SchemaError:
                pass
        if hits != 1:
            raise SchemaError(f"{path}: 不满足 oneOf 唯一匹配（命中 {hits}）")
    if isinstance(value, dict):
        props = schema.get("properties") or {}
        if not isinstance(props, dict):
            raise SchemaError(f"{path}: properties 定义错误")
        for req in schema.get("required") or []:
            if req not in value:
                raise SchemaError(f"{path}: 缺少必填字段 {req}")
        if len(value) > int(schema.get("maxProperties", 256)):
            raise SchemaError(f"{path}: 字段数超出上限")
        add = schema.get("additionalProperties", True)
        for k, v in value.items():
            if not isinstance(k, str) or len(k) > 128:
                raise SchemaError(f"{path}: 存在非法字段名")
            if k in props:
                validate_json(v, props[k], f"{path}.{k}")
            elif add is False:
                raise SchemaError(f"{path}: 不允许额外字段 {k}")
            elif isinstance(add, dict):
                validate_json(v, add, f"{path}.{k}")
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise SchemaError(f"{path}: 数组长度小于 {schema['minItems']}")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise SchemaError(f"{path}: 数组长度超过 {schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            # Fast path for plain 2-D arrays (e.g. a 50k-row table): each item
            # must be an array, with no further constraints to walk.
            if item_schema == {"type": "array"}:
                for i, item in enumerate(value):
                    if not isinstance(item, list):
                        raise SchemaError(f"{path}[{i}]: 类型应为 ['array']")
            elif item_schema:
                for i, item in enumerate(value):
                    validate_json(item, item_schema, f"{path}[{i}]")
    elif isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise SchemaError(f"{path}: 字符串长度小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise SchemaError(f"{path}: 字符串长度超过 {schema['maxLength']}")
        if "pattern" in schema:
            try:
                ok = re.search(str(schema["pattern"]), value) is not None
            except re.error:
                ok = False
            if not ok:
                raise SchemaError(f"{path}: 字符串格式不匹配 pattern")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        for key, cmp in (("minimum", lambda a, b: a >= b), ("maximum", lambda a, b: a <= b),
                         ("exclusiveMinimum", lambda a, b: a > b), ("exclusiveMaximum", lambda a, b: a < b)):
            if key in schema and not cmp(value, schema[key]):
                raise SchemaError(f"{path}: 数值不满足 {key} 约束")


def _eq_json(a: Any, b: Any) -> bool:
    if isinstance(a, bool) != isinstance(b, bool):
        return False
    return a == b


def _match_type(value: Any, t: str) -> bool:
    if t == "object":
        return isinstance(value, dict)
    if t == "array":
        return isinstance(value, list)
    if t == "string":
        return isinstance(value, str)
    if t == "boolean":
        return isinstance(value, bool)
    if t == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if t == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        try:
            return math.isfinite(value)
        except (OverflowError, TypeError):
            return False
    if t == "null":
        return value is None
    raise SchemaError(f"未知 JSON Schema 类型: {t}")


class ToolError(RuntimeError):
    """Structured tool failure. safe_to_fallback=True ONLY if no side effect was committed."""

    def __init__(self, code: str, message: str, *, layer: str | None = None,
                 safe_to_fallback: bool = False, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)[:300]
        self.layer = layer
        self.safe_to_fallback = bool(safe_to_fallback)
        self.detail = dict(detail or {})


class ToolContext:
    """Per-call context passed into tools: cancellation, pause, deadline and TaskContext."""

    def __init__(self, *, stop_check: Callable[[], bool] | None = None,
                 pause_check: Callable[[], None] | None = None,
                 deadline: float | None = None, task_ctx: Any = None,
                 confirm: Callable[[dict[str, Any]], bool] | None = None,
                 cfg: dict[str, Any] | None = None, data_dir: str | None = None):
        self._stop_check = stop_check or (lambda: False)
        self._pause_check = pause_check or (lambda: None)
        self._local_cancel = threading.Event()
        self.deadline = deadline
        self.task_ctx = task_ctx
        self.confirm = confirm
        self.cfg = cfg or {}
        self.data_dir = data_dir

    def cancel_local(self) -> None:
        self._local_cancel.set()

    def cancelled(self) -> bool:
        return self._local_cancel.is_set() or bool(self._stop_check())

    def check(self) -> None:
        if self.cancelled():
            raise ToolError("E_CANCELLED", "任务已停止。", safe_to_fallback=False)
        self._pause_check()
        if self.cancelled():
            raise ToolError("E_CANCELLED", "任务已停止。", safe_to_fallback=False)
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise ToolError("E_TIMEOUT", "当前步骤已超过时间预算。", safe_to_fallback=False)

    def remaining(self, default: float = 30.0) -> float:
        if self.deadline is None:
            return float(default)
        return max(0.0, float(self.deadline) - time.monotonic())


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    output_schema: dict[str, Any]
    when_to_use: tuple[str, ...] | list[str]
    risk_level: str
    risk_categories: tuple[str, ...]
    timeout_sec: float
    verify: Callable[[dict[str, Any], dict[str, Any], ToolContext], dict[str, Any]]
    recordable: bool
    replayable: bool
    parameterizable: bool
    fn: Callable[[dict[str, Any], ToolContext], dict[str, Any]]
    precondition: Callable[[dict[str, Any], ToolContext], str | None] | None = None
    layers: tuple[str, ...] = ("native_api",)
    cacheable: bool = False
    cache_ttl_sec: float = 2.0
    idempotent: bool = False
    param_hints: dict[str, str] = field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        """Public metadata — never includes handler or verify callables."""
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "output_schema": self.output_schema,
            "when_to_use": list(self.when_to_use),
            "risk_level": self.risk_level,
            "risk_categories": list(self.risk_categories),
            "timeout_sec": float(self.timeout_sec),
            "has_verifier": callable(self.verify),
            "recordable": self.recordable,
            "replayable": self.replayable,
            "parameterizable": self.parameterizable,
            "layers": list(self.layers),
            "cacheable": self.cacheable,
            "idempotent": self.idempotent,
            "param_hints": dict(self.param_hints),
        }


def _scrub(text: Any, cfg: dict[str, Any] | None = None) -> str:
    s = str(text or "")[:400]
    secrets: list[str] = []
    def collect(v):
        if isinstance(v, dict):
            for k, item in v.items():
                if str(k).lower() in ("api_key", "apikey", "password", "token", "secret") and isinstance(item, str) and item:
                    secrets.append(item)
                else:
                    collect(item)
        elif isinstance(v, list):
            for item in v:
                collect(item)
    collect(cfg or {})
    for sec in secrets:
        if len(sec) >= 4:
            s = s.replace(sec, "•••")
    return s


class ToolRegistry:
    """Thread-safe registry with schema validation, timeouts and verified execution."""

    def __init__(self, cache: Any = None):
        self._lock = threading.RLock()
        self._tools: dict[str, ToolSpec] = {}
        self.cache = cache
        self._executor = ThreadPoolExecutor(max_workers=6, thread_name_prefix="ds-tool")
        self._busy_lock = threading.Lock()
        self._resource_inflight: dict[str, int] = {}
        self.stats = {"executions": 0, "verifications_failed": 0, "timeouts": 0, "cache_hits": 0}

    def register(self, spec: ToolSpec, *, replace: bool = False) -> None:
        if not isinstance(spec.name, str) or not _NAME_RE.match(spec.name):
            raise ValueError(f"非法工具名: {spec.name!r}")
        if not isinstance(spec.description, str) or not spec.description.strip():
            raise ValueError(f"{spec.name}: 缺少功能描述")
        for field_name in ("parameters", "output_schema"):
            sch = getattr(spec, field_name)
            if not isinstance(sch, dict) or not ("type" in sch or "properties" in sch or "anyOf" in sch):
                raise ValueError(f"{spec.name}: {field_name} 必须是有效的 JSON Schema 对象")
        if not isinstance(spec.when_to_use, (list, tuple)) or not spec.when_to_use:
            raise ValueError(f"{spec.name}: 必须声明使用条件 when_to_use")
        if spec.risk_level not in RISK_LEVELS:
            raise ValueError(f"{spec.name}: 非法风险等级 {spec.risk_level!r}")
        if not isinstance(spec.risk_categories, tuple):
            raise ValueError(f"{spec.name}: risk_categories 必须是 tuple")
        if not (0.1 <= float(spec.timeout_sec) <= 900.0):
            raise ValueError(f"{spec.name}: timeout_sec 超出范围")
        if not callable(spec.verify):
            raise ValueError(f"{spec.name}: 每个工具必须提供结果验证方法 verify")
        for bname in ("recordable", "replayable", "parameterizable", "cacheable", "idempotent"):
            if type(getattr(spec, bname)) is not bool:
                raise ValueError(f"{spec.name}: {bname} 必须是布尔值")
        if spec.risk_level in ("high", "critical") and spec.cacheable:
            raise ValueError(f"{spec.name}: 高风险/副作用工具不得缓存为成功结果")
        if any(l not in LAYERS for l in spec.layers) or not spec.layers:
            raise ValueError(f"{spec.name}: 非法 layers {spec.layers}")
        if not callable(spec.fn):
            raise ValueError(f"{spec.name}: fn 必须可调用")
        with self._lock:
            if spec.name in self._tools and not replace:
                raise ValueError(f"工具重复注册: {spec.name}")
            self._tools[spec.name] = spec

    def register_many(self, specs: list[ToolSpec]) -> None:
        for s in specs:
            self.register(s)

    def get(self, name: str) -> ToolSpec | None:
        key = str(name or "").strip().replace(".", "_")
        with self._lock:
            return self._tools.get(key)

    def names(self) -> list[str]:
        with self._lock:
            return sorted(self._tools)

    def metadata(self, name: str) -> dict[str, Any] | None:
        s = self.get(name)
        return s.metadata() if s else None

    def catalog(self) -> list[dict[str, Any]]:
        return [self._tools[n].metadata() for n in self.names()]

    def to_model_tools(self, names: list[str] | None = None) -> list[dict[str, Any]]:
        """OpenAI-compatible function definitions; callable fields never exported."""
        out = []
        selected = sorted(set(names)) if names else self.names()
        for n in selected:
            s = self.get(n)
            if s is None:
                continue
            out.append({
                "type": "function",
                "function": {
                    "name": s.name,
                    "description": (s.description + " 使用条件：" + "；".join(s.when_to_use)
                                    + f" [风险:{s.risk_level}, 可回放:{s.replayable}]")[:1000],
                    "parameters": s.parameters,
                },
            })
        return out

    def summary_for_prompt(self, names: list[str] | None = None, max_chars: int = 18000) -> str:
        """Compact structured text for models without native function calling."""
        lines: list[str] = []
        for n in (sorted(set(names)) if names else self.names()):
            s = self.get(n)
            if not s:
                continue
            req = s.parameters.get("required") or []
            props = s.parameters.get("properties") or {}
            fields = []
            for k, sch in list(props.items())[:20]:
                t = sch.get("type", "any")
                tag = "*" if k in req else ""
                enum = sch.get("enum")
                if isinstance(enum, list) and len(enum) <= 8:
                    t += "(" + "|".join(str(x) for x in enum) + ")"
                fields.append(f"{k}{tag}:{t}")
            lines.append(f"- {s.name}: {s.description[:110]} 使用场景:{'/'.join(s.when_to_use[:2])[:90]} "
                         f"参数[{', '.join(fields)}] 风险:{s.risk_level} 可回放:{s.replayable}")
        text = "\n".join(lines)
        return text[:max_chars]

    def _resource_key(self, spec: ToolSpec, args: dict[str, Any]) -> str:
        target = args.get("path") or args.get("source") or args.get("target") or args.get("url") or args.get("hwnd") or ""
        return f"{spec.layers[0]}:{spec.name.split('_')[0]}:{str(target)[:160]}"

    def execute(self, name: str, args: dict[str, Any], ctx: ToolContext | None = None,
                *, layer_hint: str | None = None, allow_cached: bool = True) -> dict[str, Any]:
        t0 = time.monotonic()
        ctx = ctx or ToolContext()
        spec = self.get(name)
        base = {"tool": str(name or ""), "ok": False, "verified": False}
        if spec is None:
            return {**base, "error_code": "E_UNKNOWN_TOOL", "error": f"未注册的工具：{str(name)[:40]}"}
        base["tool"] = spec.name
        base["risk_level"] = spec.risk_level
        base["risk_categories"] = list(spec.risk_categories)
        base["layer"] = layer_hint or spec.layers[0]
        handler_started = threading.Event()
        resource_lock = threading.Lock()
        resource_held = False
        rkey = None

        def release_resource() -> None:
            """Release the per-target in-flight reservation at most once."""
            nonlocal resource_held
            if not resource_held or rkey is None:
                return
            with resource_lock:
                if not resource_held:
                    return
                resource_held = False
            with self._busy_lock:
                self._resource_inflight[rkey] = max(0, self._resource_inflight.get(rkey, 1) - 1)

        try:
            ctx.check()
            if not isinstance(args, dict):
                raise ToolError("E_INVALID_ARGS", "工具参数必须是 JSON 对象", safe_to_fallback=True)
            try:
                validate_json(args, spec.parameters)
            except SchemaError as exc:
                raise ToolError("E_INVALID_ARGS", str(exc), safe_to_fallback=True) from None
            if spec.precondition is not None:
                why = spec.precondition(args, ctx)
                if why:
                    raise ToolError("E_PRECONDITION", str(why), safe_to_fallback=True)

            key = self._cache_key(spec, args, layer_hint) if spec.cacheable and self.cache is not None else None
            if allow_cached and key is not None:
                hit = self.cache.get(key)
                if hit is not None:
                    self.stats["cache_hits"] += 1
                    return {**hit, "cache_hit": True, "elapsed_ms": round((time.monotonic() - t0) * 1000, 2),
                            "args_digest": hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode()).hexdigest()[:12]}

            budget = min(float(spec.timeout_sec), ctx.remaining(float(spec.timeout_sec)) if ctx.deadline else float(spec.timeout_sec))
            budget = max(0.05, budget)
            child_cancel = threading.Event()

            # Wrap child context so a timed-out worker refuses to start further side effects.
            def stopped_for_child():
                return child_cancel.is_set() or ctx.cancelled()
            child_ctx = ToolContext(stop_check=stopped_for_child, pause_check=ctx._pause_check,
                                    deadline=min(time.monotonic() + budget, ctx.deadline) if ctx.deadline else time.monotonic() + budget,
                                    task_ctx=ctx.task_ctx, confirm=ctx.confirm, cfg=ctx.cfg, data_dir=ctx.data_dir)

            rkey = self._resource_key(spec, args) if spec.risk_level != "read" else None
            if rkey is not None:
                with self._busy_lock:
                    if self._resource_inflight.get(rkey, 0) > 0:
                        raise ToolError("E_RESOURCE_BUSY", "上一次针对同一目标的调用尚未退出，拒绝并发重复执行。", safe_to_fallback=False)
                    self._resource_inflight[rkey] = self._resource_inflight.get(rkey, 0) + 1
                    resource_held = True

            self.stats["executions"] += 1
            def run_handler():
                try:
                    if child_ctx.cancelled():
                        raise ToolError("E_CANCELLED", "调用已超时或取消，未启动工具执行。", safe_to_fallback=True)
                    handler_started.set()
                    return spec.fn(args, child_ctx)
                finally:
                    release_resource()

            fut = self._executor.submit(run_handler)
            try:
                env = fut.result(timeout=budget)
            except FutureTimeout:
                child_cancel.set()
                cancelled = fut.cancel()
                if cancelled:
                    # The queued handler will never run, so its finally block
                    # cannot release the reservation; release it here instead.
                    release_resource()
                self.stats["timeouts"] += 1
                # Only a handler that actually started can have committed a side
                # effect. A queued call cancelled before start did not run.
                committed = handler_started.is_set() and spec.risk_level != "read" and not spec.idempotent
                return {**base, "error_code": "E_TIMEOUT", "error": f"{spec.description[:30]} 超过 {budget:.1f}s 超时，已取消后续步骤；不会盲目重复。",
                        "side_effect_committed": committed, "layer": layer_hint or spec.layers[0],
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 2)}
            if not isinstance(env, dict):
                env = {"ok": False, "error_code": "E_INTERNAL", "error": "工具返回格式不是对象", "side_effect_committed": spec.risk_level != "read"}
            env = dict(env)
            env["tool"] = spec.name
            env["ok"] = env.get("ok") is True
            env.setdefault("layer", layer_hint or spec.layers[0])
            if not env["ok"]:
                env.setdefault("side_effect_committed", False if spec.risk_level == "read" else True)
            if env["ok"] and not env.get("error_code"):
                schema_ok = True
                try:
                    validate_json(env.get("data"), spec.output_schema)
                except SchemaError as exc:
                    schema_ok = False
                    env["schema_error"] = str(exc)
                # Run the independent environment verifier on every successful call.
                v_ctx = ToolContext(stop_check=ctx.cancelled, deadline=time.monotonic() + min(15.0, max(2.0, spec.timeout_sec)),
                                    task_ctx=ctx.task_ctx, cfg=ctx.cfg, data_dir=ctx.data_dir)
                try:
                    vfut = self._executor.submit(spec.verify, args, env, v_ctx)
                    vrep = vfut.result(timeout=min(15.0, max(2.0, spec.timeout_sec)))
                except Exception as exc:
                    vrep = {"verified": False, "detail": f"验证器异常：{type(exc).__name__}", "checks": []}
                if not isinstance(vrep, dict):
                    vrep = {"verified": False, "detail": "验证器未返回报告"}
                handler_verified = env.get("verified", True) is True
                v_ok = vrep.get("verified") is True
                env["verified"] = bool(handler_verified and v_ok and schema_ok)
                env["verification"] = vrep
                if not env["verified"]:
                    self.stats["verifications_failed"] += 1
                    env["error_code"] = env.get("error_code") or "E_VERIFY_FAILED"
                    env["error"] = env.get("error") or str(vrep.get("detail") or "环境结果验证未通过")[:300]
                if env["verified"] and key is not None:
                    self.cache.put(key, dict(env), ttl_sec=max(0.2, float(spec.cache_ttl_sec)))
            env["cache_hit"] = False
            env["risk_level"] = spec.risk_level
            env["risk_categories"] = list(spec.risk_categories)
            if env.get("error"):
                env["error"] = _scrub(env["error"], ctx.cfg)
            env["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 2)
            env["args_digest"] = hashlib.sha256(json.dumps(args, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:12]
            return env
        except ToolError as exc:
            release_resource()
            return {**base, "ok": False, "verified": False, "error_code": exc.code, "error": _scrub(exc.message, ctx.cfg),
                    "side_effect_committed": handler_started.is_set() and not exc.safe_to_fallback and spec.risk_level != "read",
                    "safe_to_fallback": exc.safe_to_fallback, "layer": exc.layer or layer_hint or spec.layers[0],
                    "detail": exc.detail, "elapsed_ms": round((time.monotonic() - t0) * 1000, 2)}
        except Exception as exc:  # Defensive: never crash loop with raw tool trace
            release_resource()
            return {**base, "ok": False, "verified": False, "error_code": "E_TOOL_EXCEPTION",
                    "error": f"{spec.name} 执行异常（{type(exc).__name__}），未继续重试。",
                    "side_effect_committed": handler_started.is_set() and spec.risk_level != "read",
                    "layer": layer_hint or spec.layers[0],
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 2)}

    @staticmethod
    def _cache_key(spec: ToolSpec, args: dict[str, Any], layer_hint: str | None) -> str:
        raw = json.dumps({"t": spec.name, "a": args, "l": layer_hint or spec.layers[0]}, sort_keys=True, ensure_ascii=False, default=str)
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
