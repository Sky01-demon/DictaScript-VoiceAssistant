"""Session-level task context: entity references, undo journal, steering and tool-plan export.

Privacy: secrets/credential inputs are never stored in entity summaries or plan defaults.
"""
from __future__ import annotations

from collections import deque
import copy
import math
import threading
import time
import uuid
from typing import Any, Callable

from tool_registry import ToolContext

_UNDO = Callable[[], dict[str, Any]]


def _looks_secret(text: str) -> bool:
    import re
    s = str(text or "")
    if re.search(r"sk-[A-Za-z0-9_-]{12,}|api[_-]?key\s*[=:]\s*\S+", s, re.I):
        return True
    return False


def safe_label(text: Any, limit: int = 120) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ").strip()[:limit]
    return "[已脱敏]" if _looks_secret(s) else s


class TaskContext:
    """Persistent across turns of one assistant session, thread-safe."""

    def __init__(self, session_id: str | None = None):
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.lock = threading.RLock()
        self._cond = threading.Condition(self.lock)
        self._paused = False
        self._cancel = threading.Event()
        self._user_queue: deque[dict[str, Any]] = deque(maxlen=32)

        self.goal = ""
        self.phase = "idle"
        self.state = "idle"
        self.phase_log: list[dict[str, Any]] = []
        self.instruction_history: list[dict[str, Any]] = []

        self.entity_stack: list[dict[str, Any]] = []
        self.sibling_sets: dict[str, list[dict[str, Any]]] = {}
        self.data_slots: dict[str, Any] = {}
        self.turns: list[dict[str, Any]] = []
        self.current_turn: dict[str, Any] | None = None
        self.pending_plan: list[dict[str, Any]] = []
        self.plan_cursor = 0
        # Phase 3 in-memory session journal of tool steps actually executed by AgentLoop.
        # Never written to disk automatically; passwords/secrets are scrubbed on capture.
        self.flow_journal: list[dict[str, Any]] = []
        self._journal_seq = 0

        self.counters = {
            "model_calls": 0,
            "model_prompt_tokens": 0,
            "model_completion_tokens": 0,
            "model_tokens_reported": False,
            "cache_hits": 0,
            "tool_calls": 0,
            "verified_steps": 0,
            "unverified_steps": 0,
            "layer_switches": 0,
            "replans": 0,
            "full_screens_sent": 0,
            "roi_images_sent": 0,
        }

    # ------------------------------------------------------------------ lifecycle / steering
    def begin_turn(self, instruction: str) -> dict[str, Any]:
        with self.lock:
            # New explicit turn: previous turn must have finished (runtime enforces a single-run guard).
            self._cancel.clear()
            self.goal = instruction
            turn_id = "T" + uuid.uuid4().hex[:8]
            turn = {
                "turn_id": turn_id,
                "instruction": safe_label(instruction, 300),
                "started_at": time.time(),
                "finished_at": None,
                "ok": False,
                "verified": False,
                "cancelled": False,
                "rolled_back": False,
                "steps": [],
                "undo": [],
                "irreversible": [],
                "produced_entities": [],
                "undo_report": None,
            }
            self.turns.append(turn)
            self.turns = self.turns[-20:]
            self.current_turn = turn
            self.instruction_history.append({"turn_id": turn_id, "text": turn["instruction"], "ts": time.time()})
            self.instruction_history = self.instruction_history[-40:]
            self._paused = False
            self.state = "running"
            self.phase = "observe"
            return turn

    def set_phase(self, phase: str, detail: str = "") -> None:
        with self.lock:
            self.phase = phase
            self.phase_log.append({"phase": phase, "ts": round(time.time(), 3), "detail": safe_label(detail, 120)})
            self.phase_log = self.phase_log[-200:]

    def pause(self) -> bool:
        with self.lock:
            if self.state != "running":
                return False
            self._paused = True
            self.state = "paused"
            return True

    def resume(self) -> bool:
        with self.lock:
            if self.state != "paused" and not self._paused:
                return False
            self._paused = False
            if self.state == "paused":
                self.state = "running"
            self._cond.notify_all()
            return True

    def cancel(self) -> bool:
        with self.lock:
            changed = not self._cancel.is_set()
            self._cancel.set()
            self._paused = False
            if self.state in ("running", "paused"):
                self.state = "cancelled" if self.state == "paused" else self.state
            self._cond.notify_all()
            return changed

    def is_cancelled(self) -> bool:
        return self._cancel.is_set()

    def checkpoint(self) -> None:
        """Called at every phase boundary and inside long tools. Blocks while paused."""
        while True:
            with self.lock:
                if self._cancel.is_set():
                    raise InterruptedError("task cancelled by user")
                if not self._paused:
                    return
                self._cond.wait(timeout=0.2)

    def pause_check(self) -> None:
        self.checkpoint()

    def enqueue_user_input(self, text: str, kind: str = "append") -> dict[str, Any]:
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "error": "追加内容为空"}
        with self.lock:
            self._user_queue.append({"text": text[:1000], "kind": kind, "ts": time.time()})
            # Wake paused loop if user appended work (loop decides whether to keep paused or continue).
            self._cond.notify_all()
            return {"ok": True, "queued": True, "queue_len": len(self._user_queue), "state": self.state}

    def drain_user_inputs(self) -> list[dict[str, Any]]:
        with self.lock:
            items = list(self._user_queue)
            self._user_queue.clear()
            for item in items:
                self.instruction_history.append({"text": safe_label(item["text"], 200), "ts": item["ts"], "steer": True})
            self.instruction_history = self.instruction_history[-40:]
            return items

    def finish_turn(self, *, ok: bool, verified: bool, cancelled: bool, say: str = "") -> dict[str, Any]:
        with self.lock:
            t = self.current_turn
            if t is not None:
                t.update(ok=bool(ok), verified=bool(verified), cancelled=bool(cancelled),
                         finished_at=time.time(), say=safe_label(say, 300))
            self.state = "cancelled" if cancelled else ("completed" if ok and verified else "failed" if not ok else "idle")
            if not ok and not cancelled and self.state == "idle":
                self.state = "failed"
            self.phase = "complete"
            self._paused = False
            self._cond.notify_all()
            return copy.deepcopy({k: v for k, v in t.items() if k != "undo"}) if t else {}

    # ------------------------------------------------------------------ undo journal
    def record_undo(self, label: str, undo_fn: _UNDO) -> None:
        with self.lock:
            t = self.current_turn
            if t is None:
                return
            t["undo"].append({"label": safe_label(label, 120), "fn": undo_fn, "done": False})

    def record_irreversible(self, label: str) -> None:
        with self.lock:
            if self.current_turn is not None:
                self.current_turn["irreversible"].append(safe_label(label, 120))

    def rollback_last_turn(self, ctx: ToolContext | None = None) -> dict[str, Any]:
        """Roll back reversible effects of the latest non-rolled-back turn in LIFO order."""
        with self.lock:
            target = None
            for t in reversed(self.turns):
                if not t.get("rolled_back") and (t.get("undo") or t.get("irreversible")):
                    target = t
                    break
            if target is None:
                # Also allow rolling back a completed turn that had undoable side effects via data_slots last_undo.
                return {"ok": False, "error_code": "E_NOTHING_TO_UNDO", "rolled_back": 0,
                        "detail": "没有找到可安全撤销的上一次操作记录。"}
        rolled, failed = 0, []
        items = list(target["undo"])
        for item in reversed(items):
            if item.get("done"):
                continue
            if ctx is not None:
                try:
                    ctx.check()
                except Exception as exc:
                    failed.append({"label": item["label"], "error": str(exc)})
                    break
            try:
                r = item["fn"]() or {}
            except Exception as exc:
                r = {"ok": False, "error": type(exc).__name__}
            if r.get("ok") is True and r.get("verified", True) is not False:
                item["done"] = True
                rolled += 1
            else:
                failed.append({"label": item["label"], "error": str(r.get("error") or "撤销未通过环境复核")[:120]})
        with self.lock:
            target["rolled_back"] = (len(failed) == 0)
            target["undo_report"] = {"rolled_back": rolled, "failed_count": len(failed)}
        return {
            "ok": len(failed) == 0,
            "verified": len(failed) == 0,
            "turn_id": target["turn_id"],
            "rolled_back": rolled,
            "failed": failed,
            "irreversible_not_undone": list(target.get("irreversible") or []),
            "partial": bool(failed or target.get("irreversible")),
            "detail": ("已撤销可恢复的操作。" if not failed and not target.get("irreversible")
                       else f"已撤销 {rolled} 项，{len(failed)} 项未能安全撤销（可能存在不可自动还原的改动）。"),
        }

    # ------------------------------------------------------------------ entities / references
    def remember_entity(self, kind: str, label: str, *, ref: Any = None, rect: list[int] | None = None,
                        meta: dict[str, Any] | None = None, siblings_key: str | None = None,
                        sibling_index: int | None = None) -> dict[str, Any]:
        e = {
            "kind": str(kind), "label": safe_label(label, 120), "ref": copy.deepcopy(ref),
            "rect": list(rect) if rect else None, "meta": copy.deepcopy(meta or {}),
            "siblings_key": siblings_key, "sibling_index": sibling_index, "ts": time.time(),
        }
        with self.lock:
            self.entity_stack.append(e)
            self.entity_stack = self.entity_stack[-200:]
            if self.current_turn is not None:
                self.current_turn["produced_entities"].append({"kind": e["kind"], "label": e["label"]})
        return e

    def last_entity(self, kinds: tuple[str, ...] | None = None) -> dict[str, Any] | None:
        with self.lock:
            for e in reversed(self.entity_stack):
                if kinds is None or e["kind"] in kinds:
                    return copy.deepcopy(e)
        return None

    def set_siblings(self, key: str, items: list[dict[str, Any]]) -> None:
        """items: [{'entity': {...}, 'rect': [l,t,r,b] or None}, ...] ordered by position or display order."""
        with self.lock:
            self.sibling_sets[str(key)] = copy.deepcopy(items[-500:])
            self.sibling_sets = dict(list(self.sibling_sets.items())[-30:])

    def neighbor_entity(self, direction: str = "next", kinds: tuple[str, ...] | None = None) -> dict[str, Any] | None:
        """Resolve '旁边那个'/'右边那个' using real sibling ordering or spatial rects.

        Never returns the exact same entity (same ref/label) that the user just rejected.
        """
        cur = self.last_entity(kinds)
        if cur is None and kinds is not None:
            cur = self.last_entity()
        if cur is None:
            return None

        def _same(a: dict[str, Any], b: dict[str, Any]) -> bool:
            if a.get("ref") is not None and b.get("ref") is not None:
                return a.get("ref") == b.get("ref")
            return a.get("label") == b.get("label")

        direction = {"右": "right", "右边": "right", "左边": "left", "左": "left",
                     "上": "up", "上面": "up", "上方": "up", "下": "down", "下面": "down", "下方": "down",
                     "前一个": "prev", "上一个": "prev", "下一个": "next", "旁边": "next",
                     "旁边那个": "next"}.get(str(direction or "").strip(), str(direction or "next").lower())

        with self.lock:
            key = cur.get("siblings_key")
            items = copy.deepcopy(self.sibling_sets.get(key) or []) if key else []
            if not items and cur.get("kind") == "url" and "browser:tabs" in self.sibling_sets:
                # URL entity (from browser_open) -> anchor to matching tab in the real tab strip.
                tabs_items = copy.deepcopy(self.sibling_sets.get("browser:tabs") or [])
                for it in tabs_items:
                    ent = it.get("entity") or {}
                    ref = ent.get("ref") or {}
                    if isinstance(ref, dict) and ref.get("url") and ref.get("url") == cur.get("ref"):
                        key, items, cur = "browser:tabs", tabs_items, ent
                        break

        if not items:
            with self.lock:
                same = [e for e in reversed(self.entity_stack) if e["kind"] == cur["kind"]]
            # Deduplicate by identity preserving recency (cur is first occurrence of its own identity).
            dedup: list[dict[str, Any]] = []
            for e in same:
                if not any(_same(e, x) for x in dedup):
                    dedup.append(e)
            idx = next((i for i, e in enumerate(dedup) if _same(e, cur)), 0)
            if len(dedup) < 2:
                return None
            if direction in ("prev", "left"):
                return copy.deepcopy(dedup[idx - 1]) if idx > 0 else None
            if idx + 1 < len(dedup):
                return copy.deepcopy(dedup[idx + 1])
            return None

        idx = next((i for i, it in enumerate(items)
                    if it.get("entity") and _same(it["entity"], cur)), -1)
        if idx < 0:
            idx = cur.get("sibling_index") if isinstance(cur.get("sibling_index"), int) and 0 <= cur["sibling_index"] < len(items) else -1
        if idx < 0:
            return None

        # Spatial geometric neighbor preferred for explicit spatial directions when rects exist.
        r = cur.get("rect")
        if direction in ("left", "right", "up", "down") and r and len(r) == 4:
            cx, cy = (r[0] + r[2]) / 2, (r[1] + r[3]) / 2
            best, best_score = None, float("inf")
            for i, it in enumerate(items):
                if i == idx or not it.get("rect") or not it.get("entity"):
                    continue
                b = it["rect"]
                bx, by = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
                dx, dy = bx - cx, by - cy
                if direction == "right" and dx > 2:
                    score = math.hypot(dx, dy * 2.5)
                elif direction == "left" and dx < -2:
                    score = math.hypot(dx, dy * 2.5)
                elif direction == "up" and dy < -2:
                    score = math.hypot(dx * 2.5, dy)
                elif direction == "down" and dy > 2:
                    score = math.hypot(dx * 2.5, dy)
                else:
                    continue
                if score < best_score:
                    best, best_score = it["entity"], score
            if best is not None:
                return copy.deepcopy(best)
            if r is not None and any(it.get("rect") for it in items):
                return None

        def _skippable_role(entity: dict[str, Any]) -> bool:
            if cur.get("kind") != "element":
                return False
            role = str((entity.get("meta") or {}).get("role") or "").lower()
            if not role:
                return False
            return any(tok in role for tok in ("text", "pane", "group", "statusbar", "scrollbar", "thumb", "separator", "window"))

        step = -1 if direction in ("prev", "left") else 1
        n = len(items)
        wrap = direction in ("next",)
        for delta in range(1, n + 1):
            raw_idx = idx + step * delta
            cand_idx = (raw_idx % n) if wrap else raw_idx
            if cand_idx < 0 or cand_idx >= n:
                continue
            cand = items[cand_idx].get("entity")
            if cand and not _same(cand, cur) and not _skippable_role(cand):
                return copy.deepcopy(cand)
        return None

    def set_slot(self, name: str, value: Any) -> None:
        with self.lock:
            self.data_slots[str(name)] = value

    def get_slot(self, name: str, default: Any = None) -> Any:
        with self.lock:
            return self.data_slots.get(name, default)

    def record_step(self, step_summary: dict[str, Any]) -> None:
        with self.lock:
            self.counters["tool_calls"] += 1
            if step_summary.get("verified"):
                self.counters["verified_steps"] += 1
            elif step_summary.get("ok"):
                self.counters["unverified_steps"] += 1
            if self.current_turn is not None:
                clean = {k: v for k, v in step_summary.items() if k != "data"}
                data = step_summary.get("data")
                if isinstance(data, dict):
                    clean["data_keys"] = sorted(list(data.keys()))[:16]
                    clean["data_preview"] = _compact_preview(data)
                self.current_turn["steps"].append(clean)
                self.current_turn["steps"] = self.current_turn["steps"][-100:]

    # ------------------------------------------------------------------ Phase 3 flow journal
    def record_flow_journal(self, *, tool: str, args: dict[str, Any], env: dict[str, Any],
                            srec: dict[str, Any], spec: Any = None) -> None:
        """Retain one structured record of a real AgentLoop step execution in session memory only.

        - Only called on the real execution path (never for dry-run or replay_mode).
        - Password/secret/token argument values and password-field text are never stored.
        - Captures window identity and the live CSS selector recorded by tools_browser at action time.
        """
        try:
            targs, sensitive_keys, is_pw_target = _scrub_journal_args(tool, args or {})
            ts = float(srec.get("ts") or time.time())
            hwnd = int(targs.get("hwnd") or ((env.get("data") or {}).get("hwnd") if isinstance(env.get("data"), dict) else 0) or 0)
            dom_loc = None
            if str(tool).startswith("browser_") and tool in ("browser_click", "browser_fill", "browser_extract"):
                try:
                    import tools_browser
                    cands = tools_browser.recent_dom_locators(ts - 30.0, limit=40)
                    mine = [c for c in cands if c.get("tool") == tool and float(c.get("ts") or 0) <= ts + 0.5]
                    if mine:
                        dom_loc = mine[-1]
                        if dom_loc.get("is_password"):
                            is_pw_target = True
                except Exception:
                    dom_loc = None
            if is_pw_target and tool in ("browser_fill", "uia_set_text"):
                targs["text"] = "[敏感输入·运行时填写]"
                if "text" not in sensitive_keys:
                    sensitive_keys.append("text")
            win_id = _window_identity_of(hwnd) if hwnd else {}
            data_out = _bounded_journal_copy(env.get("data"))
            with self.lock:
                self._journal_seq += 1
                turn = self.current_turn or {}
                item = {
                    "seq": self._journal_seq,
                    "turn_id": str(turn.get("turn_id") or ""),
                    "turn_started_at": turn.get("started_at") or ts,
                    "instruction": str(turn.get("instruction") or "")[:300],
                    "tool": str(tool),
                    "args": targs,
                    "sensitive_arg_keys": sensitive_keys,
                    "ok": bool(env.get("ok")),
                    "verified": bool(srec.get("verified", env.get("verified"))),
                    "side_effect_committed": bool(srec.get("side_effect_committed", env.get("side_effect_committed", False))),
                    "layer": str(srec.get("layer") or env.get("layer") or ""),
                    "error_code": str(srec.get("error_code") or env.get("error_code") or ""),
                    "error": str(env.get("error") or "")[:200],
                    "elapsed_ms": env.get("elapsed_ms", srec.get("elapsed_ms")),
                    "cache_hit": bool(env.get("cache_hit")),
                    "risk_level": str(getattr(spec, "risk_level", "") or env.get("risk_level") or srec.get("risk_level") or ""),
                    "risk_categories": list(getattr(spec, "risk_categories", ()) or env.get("risk_categories") or srec.get("risk_categories") or []),
                    "ts": ts,
                    "output": data_out,
                    "dom_locator": dom_loc,
                    "window_identity": win_id,
                }
                self.flow_journal.append(item)
                self.flow_journal = self.flow_journal[-400:]
        except Exception:
            # Journaling is an observer of completed tool receipts and must never break execution.
            pass

    def flow_journal_snapshot(self, *, limit: int = 200) -> list[dict[str, Any]]:
        with self.lock:
            return copy.deepcopy(self.flow_journal[-max(1, min(int(limit or 200), 400)):])

    def clear_flow_journal(self) -> None:
        with self.lock:
            self.flow_journal = []


    # ------------------------------------------------------------------ tool-plan export for replay
    def export_trace_plan(self, registry, title: str = "刚才的过程") -> dict[str, Any]:
        """Build a declarative, parameterized ToolPlan from the latest completed non-cancelled turn.

        Never drops unsupported steps silently: any non-replayable/sensitive step marks runnable=False
        with an explicit reason, mirroring the script recorder's all-or-nothing contract.
        """
        with self.lock:
            source = None
            for t in reversed(self.turns):
                if t.get("steps") and not t.get("cancelled") and not t.get("rolled_back"):
                    source = t
                    break
            steps_src = copy.deepcopy(source["steps"] if source else [])
        if not source or not steps_src:
            return {"ok": False, "runnable": False, "error": "最近还没有可保存的执行步骤。"}
        steps, params, reasons, defaults = [], [], [], {}
        counter = 0
        for s in steps_src:
            tool_name = s.get("tool")
            spec = registry.get(tool_name)
            if spec is None:
                reasons.append(f"步骤工具 {tool_name} 未注册，不支持回放")
                continue
            if spec.risk_level == "read" and (not spec.recordable or not spec.replayable):
                # Pure observations leave no state behind; action steps below already carry
                # their concrete resolved arguments and re-verify preconditions on replay.
                continue
            if not spec.recordable or not spec.replayable:
                reasons.append(f"步骤工具 {tool_name} 不支持安全自动回放")
                continue
            args = copy.deepcopy(s.get("args") or {})
            # Parameterize fields hinted by spec.param_hints (or matching simple top-level strings).
            new_args = {}
            for k, v in args.items():
                hint = spec.param_hints.get(k) if spec.parameterizable else None
                if hint and isinstance(v, (str, int, float, bool)) and v != "" and k not in args.get("_no_param", []):
                    if isinstance(v, str) and _looks_secret(v):
                        reasons.append(f"{tool_name}.{k} 含敏感内容，不能保存为脚本默认值")
                        new_args[k] = v
                        continue
                counter += 1
                pname = f"{k}_{counter}" if hint else None
                if pname and len(params) < 32:
                    defaults[pname] = v
                    ptype = {"str": "string", "int": "integer", "float": "number", "bool": "boolean"}.get(type(v).__name__, "string")
                    params.append({"name": pname, "label": hint, "type": ptype,
                                   "default": copy.deepcopy(v),
                                   "display_default": safe_label(v, 60) if isinstance(v, str) else v,
                                   "sensitive": False})
                    new_args[k] = {"$param": pname}
                else:
                    new_args[k] = v
            if new_args:
                steps.append({"tool": tool_name, "arguments": new_args,
                              "expect": {"ok": True, "verified": True}})
        runnable = bool(steps) and not reasons
        return {
            "ok": True,
            "title": safe_label(title, 80),
            "runnable": runnable,
            "reasons": reasons,
            "parameters": params,
            "defaults": defaults,
            "steps": steps,
            "replay_calls_model": False,
            "created_from_turn": source["turn_id"],
        }


_SENSITIVE_ARG_TOKENS = ("password", "passwd", "secret", "token", "api_key", "credential")


def _scrub_journal_args(tool: str, args: dict[str, Any]) -> tuple[dict[str, Any], list[str], bool]:
    out: dict[str, Any] = {}
    sensitive_keys: list[str] = []
    is_pw = False
    for k, v in list((args or {}).items())[:64]:
        if str(k).startswith("__"):
            continue
        kl = str(k).lower()
        if any(tok in kl for tok in _SENSITIVE_ARG_TOKENS):
            out[k] = "[已脱敏]"
            sensitive_keys.append(str(k))
            is_pw = True
            continue
        out[str(k)] = _bounded_journal_copy(v, max_str=8000, max_items=200)
    return out, sensitive_keys, is_pw


def _bounded_journal_copy(value: Any, max_str: int = 6000, max_items: int = 200, _depth: int = 0) -> Any:
    if _depth > 6:
        return "[深层结构略]"
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + "…[截断]"
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:40]:
            kl = str(k).lower()
            if any(tok in kl for tok in _SENSITIVE_ARG_TOKENS):
                out[str(k)] = "[已脱敏]"
            else:
                out[str(k)] = _bounded_journal_copy(v, max_str, max_items, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        vals = [_bounded_journal_copy(v, max_str, max_items, _depth + 1) for v in list(value)[:max_items]]
        return vals
    if isinstance(value, (int, float, bool)) or value is None:
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return None
        return value
    return str(type(value).__name__)


def _window_identity_of(hwnd: int) -> dict[str, Any]:
    """Cheap Win32 identity (process image base name + window class + title) — never relies on hwnd alone."""
    if not hwnd:
        return {}
    try:
        import ctypes
        import ctypes.wintypes as wt
        u32 = ctypes.windll.user32
        u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        pid = wt.DWORD(0)
        u32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
        tbuf = ctypes.create_unicode_buffer(512)
        cbuf = ctypes.create_unicode_buffer(256)
        u32.GetWindowTextW(int(hwnd), tbuf, 512)
        u32.GetClassNameW(int(hwnd), cbuf, 256)
        pname = ""
        try:
            from tools_system import _process_name
            pname = str(_process_name(int(pid.value)) or "")
        except Exception:
            pname = ""
        return {
            "hwnd_at_capture": int(hwnd), "pid_at_capture": int(pid.value),
            "process_name": pname, "class_name": cbuf.value[:120],
            "title": tbuf.value[:160],
        }
    except Exception:
        return {}


def _compact_preview(data: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for k, v in list(data.items())[:8]:
        if isinstance(v, str):
            out[k] = safe_label(v, 80)
        elif isinstance(v, (int, float, bool)) or v is None:
            out[k] = v
        elif isinstance(v, list):
            out[k] = f"[{len(v)} 项]"
        elif isinstance(v, dict):
            out[k] = f"{{…{len(v)} 键}}"
    return out
