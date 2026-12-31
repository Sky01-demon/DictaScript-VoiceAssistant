"""On-disk recording session for compiling voice/instruction runs into reusable scripts.

A session lives in ``<data_dir>/scripts/session.json`` so it even survives separate
CLI invocations (agent.py --record-start -> several runs -> --record-stop).  Only
successfully executed steps are recorded. Instructions, keystroke text, target
titles, arbitrary labels and backend diagnostics are never stored in a session.
"""
from __future__ import annotations

import sys
if sys.platform == 'darwin':
    import macos_platform

import hashlib
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import scriptgen
import script_runtime as runtime
from safety_gate import action_signature  # noqa: F401  (kept for callers/tests)


# One process-wide lock serializes every read-modify-write of a recording
# session (append/start/stop/discard).  Tests and CLI may call append_run from
# many threads directly; webui's background work uses the same functions.
_REC_LOCK = threading.RLock()
_STATUS_CACHE: dict[str, dict[str, Any]] = {}
_ANCHOR_COND = threading.Condition(_REC_LOCK)
_PENDING_ANCHORS = 0
_PENDING_ANCHOR_JOBS: dict[str, dict[int, Any]] = {}
_MAX_SESSION = 2_097_152


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def scripts_dir(paths: dict[str, Any]) -> Path:
    d = paths.get("scripts") if isinstance(paths, dict) else None
    if d is None:
        d = Path(paths["root"]) / "scripts"  # type: ignore[arg-type]
    p = Path(d)
    if paths.get("root") and p.absolute().parent != Path(paths["root"]).absolute():
        raise ValueError("无效的录制目录。")
    if (macos_platform.is_redirected_path(p) if sys.platform == 'darwin' else p.absolute() != p.resolve()):
        raise ValueError("不能使用重定向的录制目录。")
    p.mkdir(parents=True, exist_ok=True)
    return p


def session_path(paths: dict[str, Any]) -> Path:
    return scripts_dir(paths) / "session.json"


def _new_id() -> str:
    return "script-" + time.strftime("%Y%m%d-%H%M%S") + "-" + hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:4]


def read_session(paths: dict[str, Any]) -> dict[str, Any] | None:
    with _REC_LOCK:
        return _read_session_nolock(paths)


def _read_session_nolock(paths: dict[str, Any]) -> dict[str, Any] | None:
    p = session_path(paths)
    if not p.is_file() or (macos_platform.is_redirected_path(p) if sys.platform == 'darwin' else p.resolve() != p.absolute()) or p.stat().st_nlink != 1 or p.stat().st_size > _MAX_SESSION:
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("steps"), list):
            return scriptgen.clean_recording(data)
    except Exception:
        return None
    return None


def _write_session(paths: dict[str, Any], data: dict[str, Any]) -> None:
    data["updatedAt"] = _now()
    p = session_path(paths)
    safe = scriptgen.clean_recording(data)
    text = json.dumps(safe, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if len(text.encode("utf-8")) > _MAX_SESSION:
        raise scriptgen.CompileError("录制数据超出容量上限，请分段录制。")
    scriptgen._atomic_write(p, text)
    _STATUS_CACHE[_cache_key(paths)] = summarize(safe)


def _cache_key(paths: dict[str, Any]) -> str:
    d = paths.get("scripts") if isinstance(paths, dict) else None
    if d is None:
        d = Path(paths["root"]) / "scripts"
    return str(d)


def cached_status(paths: dict[str, Any]) -> dict[str, Any]:
    """In-memory status cache for 150ms UI polling (zero session.json disk reads)."""
    key = _cache_key(paths)
    with _REC_LOCK:
        hit = _STATUS_CACHE.get(key)
        if hit is not None:
            return dict(hit)
        st = status(paths)
        _STATUS_CACHE[key] = dict(st)
        return st


def invalidate_cache(paths: dict[str, Any]) -> None:
    with _REC_LOCK:
        _STATUS_CACHE.pop(_cache_key(paths), None)


def has_session(paths: dict[str, Any]) -> bool:
    with _REC_LOCK:
        return session_path(paths).is_file()


def start_session(paths: dict[str, Any], name: str = "") -> dict[str, Any]:
    with _REC_LOCK:
        existing = read_session(paths)
        if existing:
            return {"ok": False, "error": "已有进行中的录制会话；请先 --record-stop 或 --record-discard",
                    "session": summarize(existing)}
        if session_path(paths).exists():
            return {"ok": False, "error": "原录制无法安全读取，未覆盖。请先备份或丢弃原录制。"}
        sid = _new_id()
        data = {
            "schema": "dictascript.recording/1", "id": sid,
            "name": runtime.safe_title(name or ("语音脚本 " + time.strftime("%m-%d %H:%M"))),
            "createdAt": _now(), "updatedAt": _now(), "instructions": [], "steps": [],
            "failures": [], "runs": 0,
        }
        scripts_dir(paths).mkdir(parents=True, exist_ok=True)
        _write_session(paths, data)
        return {"ok": True, "session": summarize(data)}


def discard_session(paths: dict[str, Any]) -> dict[str, Any]:
    with _REC_LOCK:
        p = session_path(paths)
        if p.is_file():
            current = read_session(paths) or {}
            _PENDING_ANCHOR_JOBS.pop(current.get("id"), None)
            p.unlink()
            _STATUS_CACHE[_cache_key(paths)] = {"active": False}
            return {"ok": True, "discarded": True}
        _STATUS_CACHE[_cache_key(paths)] = {"active": False}
        return {"ok": True, "discarded": False}


def summarize(data: dict[str, Any] | None) -> dict[str, Any]:
    if not data:
        return {"active": False}
    return {"active": True, "id": data.get("id"), "name": data.get("name"),
            "steps": len(data.get("steps") or []), "runs": data.get("runs", 0),
            "createdAt": data.get("createdAt"), "updatedAt": data.get("updatedAt")}


def status(paths: dict[str, Any]) -> dict[str, Any]:
    with _REC_LOCK:
        return summarize(read_session(paths))


def _anchor_from_action(a: dict[str, Any]) -> dict[str, Any] | None:
    el = a.get("element")
    if not isinstance(el, dict):
        return None
    label = str(a.get("target_label") or "")
    ct = label.split("「", 1)[0] if "「" in label else "元素"
    nm = label.split("「", 1)[1].rstrip("」") if "「" in label else ""
    return scriptgen.clean_anchor({"descriptor": el, "info": {"controlType": ct, "name": nm,
                                         "isPassword": bool(a.get("sensitive"))}})


def _normalize_anchor(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    desc = raw.get("descriptor")
    info_src = raw.get("info") if isinstance(raw.get("info"), dict) else {}
    if not isinstance(desc, dict) and isinstance(raw.get("window"), dict) and isinstance(raw.get("path"), list):
        # Some UIA backends (and test stubs) return the descriptor itself with
        # window/path/info at top level instead of {"descriptor": ..., "info": ...}.
        desc = {"window": raw.get("window"), "path": raw.get("path")}
        if isinstance(raw.get("strict"), bool):
            desc["strict"] = raw["strict"]
    if not isinstance(desc, dict) or not isinstance(desc.get("path"), list) or not desc.get("window"):
        return None
    return scriptgen.clean_anchor({"descriptor": desc, "info": info_src})


def _incomplete(res: dict[str, Any]) -> bool:
    return (any(res.get(k) for k in ("cancelled", "stop_reason", "partial", "error", "error_code",
                                     "verify_failed", "unverified", "dry_run"))
            or any(res.get(k, True) is not True for k in ("ok", "verified", "display_verified")))


def _batch_issue(actions, execution):
    """Validate correspondence before projecting any receipts into replayable steps."""
    receipts = execution.get("results")
    if not isinstance(actions, list) or not isinstance(receipts, list) or not actions or len(actions) != len(receipts):
        return "incomplete"
    if execution.get("unverified") or any(isinstance(r, dict) and (r.get("verified") is False
            or r.get("display_verified") is False or r.get("unverified")) for r in receipts):
        return "unverified"
    if (_incomplete(execution) or any(not isinstance(r, dict) or _incomplete(r) for r in receipts)
            or any(type(execution[k]) is not int or execution[k] != len(actions)
                   for k in ("executed", "attempted") if k in execution)):
        return "incomplete"
    return None


def _build_steps(actions: list[dict[str, Any]], exec_res: dict[str, Any],
                 anchors: dict[int, Any], start_index: int,
                 step_map: dict[int, int] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    steps: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    w, h = (exec_res.get("screen") or [0, 0])[:2]
    issue = _batch_issue(actions, exec_res)
    for i, r in enumerate(exec_res.get("results") or []):
        if (not isinstance(r, dict) or type(r.get("index")) is not int or r["index"] != i
                or i >= len(actions) or not isinstance(actions[i], dict) or r.get("action", actions[i]) != actions[i]):
            failures.append({"step": start_index + len(steps), "reason": "incomplete"})
            continue
        a = actions[i]
        name = str(a.get("action") or "")
        if r.get("ok") is not True:
            failures.append({"step": start_index + len(steps), "reason": "incomplete"})
            continue
        if name in ("ask", "done"):
            continue
        if (name not in {"app_launch", "open", "type", "settext", "press", "key", "hotkey", "wait", "click",
                         "move", "drag", "scroll", "draw"} or r.get("independent") or a.get("independent")
                or (name == "app_launch" and (a.get("app") not in runtime.LOCAL_APPS or r.get("verified") is not True))):
            # Live foreground identity and per-turn consent cannot be replayed.
            failures.append({'step':start_index+len(steps),
                             'detail':'此动作依赖当次窗口身份或单次确认，不能自动录制。'})
            continue
        n = start_index + len(steps)
        s: dict[str, Any] = {"step": n, "index": n, "action": name, "ok": True}
        if name in ("press", "settext", "type"):
            anchor = _normalize_anchor(anchors.get(i)) if name == "type" else _anchor_from_action(a)
            if anchor:
                s["anchor"] = anchor
            if name in ("type", "settext"):
                s["sensitive"] = scriptgen._is_sensitive(a) or scriptgen._is_sensitive(s)
                s["text"] = ""
            if a.get("target_label_risks") or a.get("target_is_password"):
                s["unsafe"] = True
        elif name == "click":
            anchor = _normalize_anchor(anchors.get(i))
            if anchor:
                s["anchor"] = anchor
            s["x"] = a.get("x"); s["y"] = a.get("y")
            s["button"] = str(a.get("button") or "left")
            s["clicks"] = int(a.get("clicks") or 1)
            s["screen"] = [w, h]
            if r.get("screen_x") is not None and r.get("screen_y") is not None:
                s["px"] = int(r["screen_x"]); s["py"] = int(r["screen_y"])
            elif w and h and a.get("x") is not None:
                s["px"] = int(round(float(a["x"]) / 1000.0 * max(0, w - 1)))
                s["py"] = int(round(float(a["y"]) / 1000.0 * max(0, h - 1)))
        elif name == "move":
            s["px"] = r.get("screen_x"); s["py"] = r.get("screen_y")
            s["x"] = a.get("x"); s["y"] = a.get("y")
        elif name == "drag":
            s["x"] = a.get("x"); s["y"] = a.get("y")
            s["x2"] = a.get("x2"); s["y2"] = a.get("y2")
            s["button"] = str(a.get("button") or "left")
            s["duration"] = int(a.get("duration") or a.get("duration_ms") or 500)
            s["hold_ms"] = int(a.get("hold_ms") if a.get("hold_ms") is not None else 80)
            s["screen"] = [w, h]
            if r.get("screen_x") is not None and r.get("screen_y") is not None:
                s["px"] = int(r["screen_x"]); s["py"] = int(r["screen_y"])
            elif w and h and a.get("x") is not None:
                s["px"] = int(round(float(a["x"]) / 1000.0 * max(0, w - 1)))
                s["py"] = int(round(float(a["y"]) / 1000.0 * max(0, h - 1)))
            if r.get("to_screen_x") is not None and r.get("to_screen_y") is not None:
                s["to_px"] = int(r["to_screen_x"]); s["to_py"] = int(r["to_screen_y"])
            elif w and h and a.get("x2") is not None:
                s["to_px"] = int(round(float(a["x2"]) / 1000.0 * max(0, w - 1)))
                s["to_py"] = int(round(float(a["y2"]) / 1000.0 * max(0, h - 1)))
            if isinstance(a.get("points"), list) and a["points"]:
                if w and h:
                    s["points_px"] = [
                        [int(round(float(p[0]) / 1000.0 * max(0, w - 1))),
                         int(round(float(p[1]) / 1000.0 * max(0, h - 1)))]
                        for p in a["points"]
                    ]
                else:
                    s["points"] = a["points"]
            anchor = _normalize_anchor(anchors.get(i))
            if anchor:
                s["anchor"] = anchor
        elif name in ("hotkey", "key"):
            s["keys"] = str(a.get("keys") or "")
        elif name == "wait":
            s["ms"] = int(a.get("ms") or 0)
        elif name == "scroll":
            s["direction"] = str(a.get("direction") or "down")
            s["amount"] = int(a.get("amount") or 3)
            if a.get("x") is not None and w and h:
                s["px"] = int(round(float(a["x"]) / 1000.0 * max(0, w - 1)))
                s["py"] = int(round(float(a["y"]) / 1000.0 * max(0, h - 1)))
        elif name == "draw":
            # r23 RE/SD: screen annotation is pure display, replayable and
            # zero-model. Preserve its declarative parameters (no anchors).
            for _k in ("kind", "x", "y", "size", "color", "width",
                        "points", "duration_ms", "smooth"):
                if _k in a:
                    s[_k] = a[_k]
            s["sensitive"] = scriptgen._is_sensitive(a)
        elif name in ("open", "app_launch"):
            s.update(a)
        try:
            clean = scriptgen.clean_step(s, n)
        except (ValueError, KeyError, TypeError, AttributeError):
            failures.append({"step": n, "detail": "此动作不支持复用。"})
            continue
        if step_map is not None:
            step_map[i] = n
        steps.append(clean)
    # Keep successful steps for inspection, but an incomplete run must never
    # turn into a shorter runnable script, even if the final receipt is missing.
    if issue and not failures:
        failures.append({"step": start_index, "reason": issue})
    return steps, failures


def reusable_result(result: dict[str, Any], instruction: str) -> dict[str, Any] | None:
    """Keep a single sanitized, all-or-nothing candidate in memory, never a raw turn."""
    try:
        if (result.get('ok') is not True or not result.get('run_id') or 'script_recording' in result
                or result.get('route') not in ('fast', 'uia', 'vision') or runtime.is_secret(instruction)
                or _incomplete(result) or result.get('local_diagnostic') or (result.get('gate') or {}).get('once')):
            return None
        execution, batch = result['execution'], result['actions']
        if type(result.get('executed')) is not int or result['executed'] != len(batch):
            return None
        steps, failures = _build_steps(batch, execution, {}, 0)
        if failures or not steps or any(s['action'] in ('move','click','scroll','drag') for s in steps):
            return None
        now = _now()
        candidate = scriptgen.clean_recording({'id': _new_id(), 'steps': steps, 'runs': 1,
                                               'createdAt': now, 'updatedAt': now})
        preview = runtime.inspect_plan(scriptgen.make_plan(candidate))
        if not preview['runnable']:
            return None
        # Derive the name only from validated labels, not prompts or application content.
        label = preview['actions'][0] if steps[0]['action'] in ('open','app_launch','wait','draw') else '快捷操作'
        suffix = f"等 {len(steps)} 步" if len(steps) > 1 else ''
        candidate['name'] = runtime.safe_title(f"{label}{suffix} {time.strftime('%m-%d %H:%M')}")
        return candidate
    except (AttributeError, ValueError, TypeError, IndexError, KeyError, OverflowError):
        return None


def append_run(paths: dict[str, Any], *, instruction: str, route: str, run_id: str,
               actions: list[dict[str, Any]], exec_res: dict[str, Any],
               anchors: dict[int, Any] | None = None, allow_replay: bool = True) -> dict[str, Any] | None:
    """Append successfully executed steps of a run to the active recording session (if any)."""
    with _REC_LOCK:
        sess = read_session(paths)
        if not sess:
            return None
        start_step = len(sess.get("steps") or [])
        step_map: dict[int, int] = {}
        try:
            steps, failures = _build_steps(actions, exec_res, anchors or {}, start_step, step_map)
        except (TypeError, ValueError, IndexError, KeyError, AttributeError, OverflowError):
            steps, failures, step_map = [], [{"step": start_step, "reason": "incomplete"}], {}
        if start_step + len(steps) > runtime.MAX_STEPS:
            steps, step_map = [], {}
            failures.append({"step": start_step, "reason": "limit"})
        if allow_replay is not True:
            failures.append({"step": start_step, "reason": "once"})
        if runtime.is_secret(instruction):
            for step in steps:
                if step["action"] in ("type", "settext"):
                    step["sensitive"] = True
        sess["steps"] = list(sess.get("steps") or []) + steps
        sess["failures"] = list(sess.get("failures") or []) + failures
        sess["runs"] = int(sess.get("runs") or 0) + 1
        try:
            _write_session(paths, sess)
        except scriptgen.CompileError:
            # The old snapshot is still intact. Persist a small refusal rather
            # than making that snapshot appear to be the complete recording.
            steps, step_map = [], {}
            failures = [{"step": start_step, "reason": "limit"}]
            sess["steps"] = sess["steps"][:start_step]
            sess["failures"] = failures
            _write_session(paths, sess)
        return {"id": sess["id"], "recorded_steps": len(steps), "total_steps": len(sess["steps"]),
                "failures": len(failures), "first_step": start_step, "step_map": step_map}


def mark_incomplete(paths: dict[str, Any], session_id: str | None = None) -> bool:
    """Invalidate a stopped task even if it exited between action batches."""
    with _REC_LOCK:
        sess = read_session(paths)
        if not sess or (session_id is not None and sess["id"] != session_id):
            return False
        sess["failures"].append({"step": len(sess["steps"]), "reason": "task"})
        _write_session(paths, sess)
        return True


def redact_session(sess: dict[str, Any] | None) -> dict[str, Any] | None:
    """Defensive copy: no sensitive typed value can survive to disks/artifacts."""
    if not isinstance(sess, dict):
        return sess
    return scriptgen.clean_recording(sess)


def begin_anchor_job() -> None:
    global _PENDING_ANCHORS
    with _ANCHOR_COND:
        _PENDING_ANCHORS += 1


def end_anchor_job() -> None:
    global _PENDING_ANCHORS
    with _ANCHOR_COND:
        _PENDING_ANCHORS = max(0, _PENDING_ANCHORS - 1)
        _ANCHOR_COND.notify_all()


def wait_anchor_jobs(timeout: float = 1.5) -> bool:
    """Give best-effort async UIA anchor capture a bounded grace before snapshot."""
    deadline = time.time() + max(0.0, float(timeout))
    with _ANCHOR_COND:
        while _PENDING_ANCHORS > 0 and time.time() < deadline:
            _ANCHOR_COND.wait(max(0.01, deadline - time.time()))
        return _PENDING_ANCHORS == 0


def update_step_anchor(paths: dict[str, Any], session_id: str, step_no: int,
                       raw_anchor: Any) -> bool:
    """Best-effort async anchor enrichment for an already-recorded executed step."""
    aw = _normalize_anchor(raw_anchor)
    if not aw:
        return False
    with _REC_LOCK:
        sess = read_session(paths)
        if not sess or str(sess.get("id") or "") != str(session_id):
            return False
        steps = sess.get("steps") or []
        if step_no < 0 or step_no >= len(steps):
            return False
        s = steps[step_no]
        if not isinstance(s, dict) or s.get("anchor"):
            return False
        if s.get("action") in ("type", "settext") and (aw.get("info") or {}).get("isPassword"):
            s["sensitive"] = True
            s["text"] = ""
        s["anchor"] = aw
        _write_session(paths, sess)
        return True


def register_anchor_future(session_id: str, step_no: int, future: Any) -> None:
    """Tie an in-flight anchor capture to its recording session snapshot."""
    with _REC_LOCK:
        _PENDING_ANCHOR_JOBS.setdefault(str(session_id), {})[int(step_no)] = future


def _merge_pending_anchors(session_id: str, sess: dict[str, Any], timeout: float = 3.0) -> None:
    """Wait (bounded, outside the session lock) for this session's anchor futures and merge."""
    sid = str(session_id)
    with _REC_LOCK:
        jobs = dict(_PENDING_ANCHOR_JOBS.pop(sid, {}) or {})
    deadline = time.time() + max(0.0, float(timeout))
    steps = sess.get("steps") or []
    for step_no, fut in jobs.items():
        try:
            rem = max(0.0, deadline - time.time())
            val = fut.result(timeout=rem) if hasattr(fut, "result") else fut()
        except Exception:
            val = None
        if val is None:
            continue
        aw = _normalize_anchor(val)
        if not aw:
            continue
        try:
            sn = int(step_no)
        except Exception:
            continue
        if sn < 0 or sn >= len(steps) or not isinstance(steps[sn], dict):
            continue
        s = steps[sn]
        if s.get("action") not in ("type", "click") or s.get("anchor"):
            continue
        s["anchor"] = aw
        if s["action"] == "type" and (aw.get("info") or {}).get("isPassword"):
            s["sensitive"] = True


def take_session(paths: dict[str, Any]) -> dict[str, Any] | None:
    """Atomically detach the active session (future appends go to no old session)."""
    with _REC_LOCK:
        sess = read_session(paths)
        if not sess:
            _STATUS_CACHE[_cache_key(paths)] = {"active": False}
            return None
        try:
            session_path(paths).unlink()
        except FileNotFoundError:
            pass
        _STATUS_CACHE[_cache_key(paths)] = {"active": False}
        return redact_session(sess)


def finish_session(paths: dict[str, Any], *, backend_hint: str = "") -> dict[str, Any]:
    sess = take_session(paths)
    if not sess:
        return {"ok": False, "error": "没有进行中的录制会话"}
    return finish_taken(paths, sess, backend_hint=backend_hint)


def finish_taken(paths: dict[str, Any], sess: dict[str, Any], *, backend_hint: str = "") -> dict[str, Any]:
    """Compile an already-detached session snapshot (no active-session lock held)."""
    try:
        sess = scriptgen.clean_recording(sess)
        sid = sess["id"]
        _merge_pending_anchors(sid, sess, timeout=3.0)
        sess = scriptgen.clean_recording(sess)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {"ok": False, "error": "录制数据不完整，已结束录制。", "recording_ended": True}
    outdir = scripts_dir(paths) / sid
    try:
        outdir.mkdir(exist_ok=False)
        out = scriptgen.compile_recording(sess, outdir, backend_hint=backend_hint,
                                          title=str(sess.get("name") or ""))
    except Exception as exc:  # CompileError or unexpected compilation failure
        # Stopping must always leave the active-recording slot, even when no
        # script could be produced (e.g. 0 steps).  Otherwise the UI stays in
        # "录制中" forever and every further click repeats the same error.
        err = str(exc) if isinstance(exc, scriptgen.CompileError) else "脚本生成失败，请检查录制目录和权限。"
        archived = ""
        try:
            failed_dir = scripts_dir(paths) / "failed"
            failed_dir.mkdir(parents=True, exist_ok=True)
            if (macos_platform.is_redirected_path(failed_dir, strict=True) if sys.platform == 'darwin' else failed_dir.absolute() != failed_dir.resolve(strict=True)):
                raise ValueError("不能使用重定向的录制目录。")
            failed_path = failed_dir / f"{sid}.json"
            failed = dict(sess)
            failed["failedAt"] = _now()
            failed["error"] = err[:500]
            scriptgen._atomic_write(failed_path, json.dumps(failed, ensure_ascii=False, indent=2))
            archived = str(failed_path)
        except Exception:
            archived = ""
        return {"ok": False, "error": err + "（本次录制未生成脚本，已结束录制；可重新点击录制脚本）",
                "id": sid, "dir": str(outdir), "failed_archive": archived, "recording_ended": True}
    # index for UI / CLI list
    try:
        index = scripts_dir(paths) / "index.jsonl"
        if (macos_platform.is_redirected_path(index) if sys.platform == 'darwin' else index.absolute() != index.resolve()) or (index.exists() and (not index.is_file() or index.stat().st_nlink != 1)):
            return out
        with index.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"id": sid, "name": sess.get("name"), "compiledAt": _now(),
                                "steps": out.get("counts", {}).get("py_steps", 0),
                                "parameters": [p["name"] for p in out.get("parameters", [])],
                                "fragile": len(out.get("fragile", []))}, ensure_ascii=False) + "\n")
    except Exception:
        pass
    return out
