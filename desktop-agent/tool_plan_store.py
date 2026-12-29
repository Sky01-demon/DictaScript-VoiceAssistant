"""Declarative ToolPlan storage, integrity-checked previews and one-time replay tickets.

Security model mirrors the phase-1 script library hardening:
- Plans live at <data_dir>/tool_scripts/<plan_id>/tool_plan.json with an atomic write and
  a SHA-256 revision bound to title/parameters/defaults/steps.
- Replay requires a prior preview. Each preview issues ONE random review_id ticket (300s TTL,
  monotonic clock) that invalidates earlier tickets for the same (plan_id, revision).
- Tickets are popped atomically BEFORE any validation so they can never be replayed twice.
- Replaying never resets stop flags and never calls any model: it executes deterministically
  through AgentLoop.run_replay with safety confirmations and environment verification per step.
- Plans that contain non-recordable/non-replayable side-effect steps, unregistered tools,
  undeclared parameters or secret-looking defaults are stored for inspection but runnable=False
  and cannot receive an executable review ticket.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any

from agent_loop import resolve_params
from tool_registry import SchemaError, validate_json

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,40}$")
_PARAM_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,40}$")
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{12,}|api[_-]?key\s*[=:]\s*\S+)", re.I)
REVIEW_TTL_SEC = 300.0


def _canonical_hash(core: dict[str, Any]) -> str:
    raw = json.dumps(core, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _contains_secret(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_SECRET_RE.search(value))
    if isinstance(value, dict):
        return any(_contains_secret(v) for v in value.values())
    if isinstance(value, list):
        return any(_contains_secret(v) for v in value)
    return False


def _iter_param_refs(node: Any) -> list[str]:
    refs: list[str] = []
    if isinstance(node, dict):
        if set(node.keys()) == {"$param"}:
            refs.append(str(node["$param"]))
        else:
            for v in node.values():
                refs.extend(_iter_param_refs(v))
    elif isinstance(node, list):
        for v in node:
            refs.extend(_iter_param_refs(v))
    return refs


def _validate_param_value(name: str, value: Any, ptype: str) -> Any:
    if ptype == "string":
        if not isinstance(value, str):
            raise ValueError(f"参数 {name} 应为字符串")
        if len(value) > 4000:
            raise ValueError(f"参数 {name} 长度超出限制")
    elif ptype == "integer":
        if type(value) is not int:
            raise ValueError(f"参数 {name} 应为整数")
    elif ptype == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise ValueError(f"参数 {name} 应为有限数值")
    elif ptype == "boolean":
        if type(value) is not bool:
            raise ValueError(f"参数 {name} 应为布尔值")
    else:
        raise ValueError(f"参数 {name} 的类型声明不支持：{ptype}")
    return value


class ToolPlanStore:
    def __init__(self, root_dir: str | os.PathLike | None):
        base = Path(root_dir or Path.home() / ".dictascript-agent-data")
        self.base_dir = base / "tool_scripts"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # (plan_id, revision) -> (review_id, monotonic_expires_at, bound_params)
        self._reviews: dict[tuple[str, str], tuple[str, float, dict[str, Any]]] = {}

    # ------------------------------------------------------------------ disk helpers

    def _dir_for(self, plan_id: str) -> Path:
        pid = str(plan_id or "")
        if not _ID_RE.fullmatch(pid):
            raise ValueError("非法的工具脚本 ID")
        p = (self.base_dir / pid).resolve()
        if self.base_dir.resolve() not in p.parents:
            raise ValueError("工具脚本路径越界")
        return p

    def _file_for(self, plan_id: str) -> Path:
        return self._dir_for(plan_id) / "tool_plan.json"

    @staticmethod
    def _core_of(plan: dict[str, Any]) -> dict[str, Any]:
        return {
            "title": plan["title"],
            "parameters": plan.get("parameters") or [],
            "defaults": plan.get("defaults") or {},
            "steps": plan["steps"],
        }

    @staticmethod
    def _compute_runnable(plan: dict[str, Any], registry=None) -> tuple[bool, list[str]]:
        fresh: list[str] = []
        steps = plan.get("steps")
        if not isinstance(steps, list) or not steps:
            fresh.append("没有任何可回放的步骤")
            steps = []
        declared = {p["name"] for p in (plan.get("parameters") or []) if isinstance(p, dict) and "name" in p}
        for p in (plan.get("parameters") or []):
            if not isinstance(p, dict) or not _PARAM_NAME_RE.fullmatch(str(p.get("name") or "")):
                fresh.append("存在非法的参数名")
                continue
            if p.get("sensitive") is True:
                fresh.append(f"参数 {p['name']} 标记为敏感参数，不支持写入本地脚本回放")
        for s in steps:
            if not isinstance(s, dict) or not s.get("tool"):
                fresh.append("存在缺少工具名的步骤")
                continue
            tname = str(s["tool"])
            args = s.get("arguments") if isinstance(s.get("arguments"), dict) else {}
            for ref in _iter_param_refs(args):
                if ref not in declared:
                    fresh.append(f"步骤引用了未声明的参数 {ref}")
            for k, v in args.items():
                if not isinstance(v, dict) and _contains_secret(v):
                    fresh.append(f"{tname}.{k} 疑似包含密钥/凭据原文，不能作为脚本默认值保存")
            if registry is not None:
                spec = registry.get(tname)
                if spec is None:
                    fresh.append(f"步骤工具 {tname} 当前未注册")
                elif not spec.recordable or not spec.replayable:
                    fresh.append(f"步骤工具 {tname} 标记为不可录制/回放，不支持自动回放")
        return (len(fresh) == 0 and len(steps) > 0), fresh

    # ------------------------------------------------------------------ public API

    def save(self, plan: dict[str, Any], registry=None, *, title: str | None = None) -> dict[str, Any]:
        if not isinstance(plan, dict):
            raise ValueError("脚本内容必须是对象")
        raw_steps = plan.get("steps")
        if not isinstance(raw_steps, list) or not raw_steps:
            return {"ok": False, "error": "没有可保存的步骤。"}
        clean_steps: list[dict[str, Any]] = []
        for s in raw_steps:
            if not isinstance(s, dict) or not isinstance(s.get("tool"), str):
                return {"ok": False, "error": "脚本中存在非法步骤。"}
            args = copy.deepcopy(s.get("arguments") if isinstance(s.get("arguments"), dict) else s.get("args") or {})
            exp = s.get("expect") if isinstance(s.get("expect"), dict) else {"ok": True, "verified": True}
            clean_steps.append({"tool": s["tool"], "arguments": args,
                                "expect": {k: v for k, v in exp.items() if k in ("ok", "verified", "fields", "data_contains")}})

        clean_params: list[dict[str, Any]] = []
        defaults = dict(plan.get("defaults") or {})
        seen_p = set()
        for p in (plan.get("parameters") or []):
            if not isinstance(p, dict):
                return {"ok": False, "error": "参数声明格式错误。"}
            name = str(p.get("name") or "")
            if not _PARAM_NAME_RE.fullmatch(name) or name in seen_p:
                return {"ok": False, "error": f"参数名不合法或重复：{name[:30]}"}
            seen_p.add(name)
            ptype = str(p.get("type") or "string")
            default = copy.deepcopy(defaults[name]) if name in defaults else copy.deepcopy(p.get("default"))
            defaults[name] = default
            clean_params.append({
                "name": name, "label": str(p.get("label") or name)[:60],
                "type": ptype, "default": copy.deepcopy(default), "sensitive": bool(p.get("sensitive") is True),
            })

        pid = str(plan.get("id") or f"plan_{secrets.token_hex(6)}")
        if not _ID_RE.fullmatch(pid):
            pid = f"plan_{secrets.token_hex(6)}"
        entry: dict[str, Any] = {
            "format_version": 1,
            "id": pid,
            "title": str(title or plan.get("title") or "刚才的过程")[:80],
            "created_at": float(plan.get("created_at") or time.time()),
            "parameters": clean_params,
            "defaults": copy.deepcopy(defaults),
            "steps": clean_steps,
            "replay_calls_model": False,
        }
        _, struct_reasons = self._compute_runnable(entry, registry)
        reasons = []
        for r in list(plan.get("reasons") or [])[:20] + struct_reasons:
            if r and r not in reasons:
                reasons.append(str(r)[:160])
        entry["reasons"] = reasons
        entry["runnable"] = not reasons
        entry["revision"] = _canonical_hash(self._core_of(entry))

        target = self._file_for(pid)
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8")
        tmp = target.with_name(f".tool_plan.{secrets.token_hex(4)}.tmp")
        with open(tmp, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
        # A newly saved revision supersedes prior tickets for this plan_id.
        with self._lock:
            for key in list(self._reviews.keys()):
                if key[0] == pid:
                    self._reviews.pop(key, None)
        return {"ok": True, "id": pid, "title": entry["title"], "revision": entry["revision"],
                "runnable": entry["runnable"], "reasons": entry["reasons"],
                "step_count": len(clean_steps), "parameter_count": len(clean_params)}

    def load(self, plan_id: str, registry=None) -> dict[str, Any]:
        path = self._file_for(plan_id)
        if not path.is_file():
            raise FileNotFoundError("未找到该工具脚本")
        obj = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or not isinstance(obj.get("steps"), list):
            raise ValueError("工具脚本文件格式损坏")
        want_rev = _canonical_hash(self._core_of(obj))
        if want_rev != obj.get("revision"):
            raise ValueError("工具脚本文件已被外部改动，校验失败，拒绝回放")
        runnable, reasons = self._compute_runnable(obj, registry)
        # Keep explicit non-structural reasons recorded at save time too.
        for r in (obj.get("reasons") or []):
            if r not in reasons:
                reasons.append(r)
        obj["runnable"] = bool(runnable and not reasons)
        obj["reasons"] = reasons
        return obj

    def list(self, limit: int = 50) -> list[dict[str, Any]]:
        out = []
        try:
            dirs = sorted(self.base_dir.iterdir(), key=lambda d: d.stat().st_mtime, reverse=True)
        except OSError:
            return []
        for d in dirs:
            f = d / "tool_plan.json"
            if not f.is_file():
                continue
            try:
                obj = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and obj.get("id"):
                    out.append({
                        "id": obj["id"], "title": str(obj.get("title") or "")[:80],
                        "runnable": bool(obj.get("runnable")),
                        "step_count": len(obj.get("steps") or []),
                        "parameter_count": len(obj.get("parameters") or []),
                        "created_at": obj.get("created_at"), "revision": str(obj.get("revision") or "")[:16],
                        "reasons": list(obj.get("reasons") or [])[:5],
                    })
            except Exception:
                continue
            if len(out) >= max(1, min(200, int(limit))):
                break
        return out

    def preview(self, plan_id: str, *, registry=None, parameters: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            plan = self.load(plan_id, registry)
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:200]}
        if not plan.get("runnable"):
            with self._lock:
                for key in list(self._reviews.keys()):
                    if key[0] == plan_id:
                        self._reviews.pop(key, None)
            return {"ok": True, "id": plan_id, "title": plan["title"], "runnable": False,
                    "reasons": plan["reasons"], "review_id": None, "steps": len(plan["steps"]),
                    "model_calls_required": 0, "replay_calls_model": False}

        defaults = dict(plan.get("defaults") or {})
        for p in plan["parameters"]:
            if "name" in p:
                defaults.setdefault(p["name"], p.get("default"))
        supplied = parameters or {}
        if not isinstance(supplied, dict):
            return {"ok": False, "error": "参数必须是对象"}
        known = {p["name"]: p for p in plan["parameters"]}
        for k in supplied:
            if k not in known:
                return {"ok": False, "error": f"未知参数：{str(k)[:40]}"}
        resolved_params = dict(defaults)
        try:
            for name, value in supplied.items():
                p = known[name]
                resolved_params[name] = _validate_param_value(name, value, p["type"])
            for name, p in known.items():
                if name in resolved_params:
                    _validate_param_value(name, resolved_params[name], p["type"])
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        # Parameter presence check for all $param references after substitution defaults.
        # Validate non-placeholder literal arguments against tool input schemas where possible:
        if registry is not None:
            for idx, st in enumerate(plan["steps"]):
                spec = registry.get(st["tool"])
                if spec is None:
                    return {"ok": False, "error": f"步骤工具 {st['tool']} 未注册"}
                # Build a check by substituting a type-compatible dummy for placeholder refs in this step
                dummy_args = copy.deepcopy(st["arguments"])
                _fill_dummy_params(dummy_args, known, resolved_params)
                try:
                    validate_json(dummy_args, spec.parameters)
                except SchemaError as exc:
                    return {"ok": False, "error": f"第 {idx + 1} 步参数不符合工具 Schema：{str(exc)[:160]}"}

        review_id = secrets.token_hex(16)
        expires = time.monotonic() + REVIEW_TTL_SEC
        with self._lock:
            # New preview invalidates older preview tickets for the same plan_id (all revisions).
            for key in list(self._reviews.keys()):
                if key[0] == plan_id:
                    self._reviews.pop(key, None)
            self._reviews[(plan_id, plan["revision"])] = (review_id, expires, copy.deepcopy(resolved_params))
        return {
            "ok": True, "id": plan_id, "title": plan["title"], "revision": plan["revision"],
            "runnable": True, "review_id": review_id, "steps": len(plan["steps"]),
            "step_count": len(plan["steps"]),
            "parameters": [{"name": p["name"], "label": p["label"], "type": p["type"],
                            "default": copy.deepcopy(resolved_params.get(p["name"])), "sensitive": False}
                           for p in plan["parameters"]],
            "reasons": [],
            "model_calls_required": 0, "replay_calls_model": False,
            "expires_in_sec": int(REVIEW_TTL_SEC),
        }

    def consume_ticket(self, plan_id: str, review_id: str, *,
                       parameters: dict[str, Any] | None = None, registry=None) -> dict[str, Any]:
        """Atomically consume ONE preview ticket and validate TTL/revision/params without executing."""
        with self._lock:
            matched_key = None
            matched = None
            for key, val in list(self._reviews.items()):
                if key[0] == plan_id and secrets.compare_digest(str(val[0]), str(review_id or "")):
                    matched_key = key
                    matched = val
                    self._reviews.pop(key, None)
                    break
            if matched is None:
                return {"ok": False, "error_code": "E_INVALID_REVIEW",
                        "error": "回放凭证无效、已被使用或已因新的预览/停止操作失效，请重新预览后再确认回放。",
                        "model_calls": 0}
        _rid, expires_at, bound_params = matched
        if time.monotonic() >= expires_at:
            return {"ok": False, "error_code": "E_REVIEW_EXPIRED", "error": "回放确认已超时（5 分钟），请重新预览。", "model_calls": 0}

        try:
            plan = self.load(plan_id, registry)
        except Exception as exc:
            return {"ok": False, "error_code": "E_PLAN_CHANGED", "error": f"脚本已变化或损坏：{exc}", "model_calls": 0}
        if matched_key != (plan_id, plan["revision"]) or not plan.get("runnable"):
            return {"ok": False, "error_code": "E_PLAN_CHANGED", "error": "脚本版本已变化或当前不可回放，请重新预览。", "model_calls": 0}

        params = dict(bound_params)
        if parameters:
            known = {p["name"]: p for p in plan["parameters"]}
            try:
                for k, v in parameters.items():
                    if k not in known:
                        raise ValueError(f"未知参数 {k}")
                    params[k] = _validate_param_value(k, v, known[k]["type"])
            except ValueError as exc:
                return {"ok": False, "error_code": "E_INVALID_ARGS", "error": str(exc), "model_calls": 0}

        try:
            resolved_steps = []
            for st in plan["steps"]:
                resolved_steps.append({
                    "tool": st["tool"],
                    "arguments": resolve_params(st["arguments"], params),
                    "expect": st.get("expect") or {"ok": True, "verified": True},
                })
        except Exception as exc:
            return {"ok": False, "error_code": "E_INVALID_ARGS", "error": str(exc), "model_calls": 0}

        return {"ok": True, "steps": resolved_steps, "title": plan["title"], "revision": plan["revision"], "plan_id": plan_id}

    def replay(self, plan_id: str, review_id: str, *, loop, context=None, confirm_cb=None,
               parameters: dict[str, Any] | None = None, registry=None, on_confirm_change=None) -> dict[str, Any]:
        """Consume the one-time ticket atomically, then verify TTL, integrity and run with zero models."""
        consumed = self.consume_ticket(plan_id, review_id, parameters=parameters, registry=registry)
        if not consumed.get("ok"):
            return consumed
        res = loop.run_replay(consumed["steps"], {}, context=context, confirm_cb=confirm_cb, title=consumed["title"])
        mc = ((res.get("agent") or {}).get("model_calls"))
        res["tool_script_id"] = plan_id
        res["model_calls_zero_confirmed"] = (mc == 0)
        return res

    def revoke_all(self) -> int:
        with self._lock:
            n = len(self._reviews)
            self._reviews.clear()
            return n


def _fill_dummy_params(args: Any, known: dict[str, dict], resolved: dict[str, Any]) -> None:
    """Validate structure by substituting real resolved defaults into placeholder positions."""
    if not isinstance(args, dict):
        return
    for k, v in list(args.items()):
        if isinstance(v, dict) and set(v.keys()) == {"$param"}:
            name = str(v["$param"])
            if name in resolved:
                args[k] = copy.deepcopy(resolved[name])
            elif name in known:
                ptype = known[name]["type"]
                args[k] = {"string": "", "integer": 1, "number": 1.0, "boolean": False}.get(ptype, "")
        elif isinstance(v, dict):
            _fill_dummy_params(v, known, resolved)
        elif isinstance(v, list):
            for item in v:
                if isinstance(item, dict):
                    _fill_dummy_params(item, known, resolved)
