"""Read fixed JSON artifacts, render safe previews, and replay without a Python launcher.

The CLI/WebUI obtain explicit one-run consent and pass the preview revision. The
library never loads code, commands, arguments, paths or model output from a script.
"""
from __future__ import annotations

import sys
if sys.platform == 'darwin':
    import macos_platform

import hashlib
import json
import secrets
import stat
import threading
import time
from pathlib import Path

import actions
import app_launch
import safety_gate
import script_runtime as rt


_LOCK = threading.Lock()
_PREVIEWS = {}
_PREVIEW_TTL = 300
_PLAYING = threading.Lock()


def _plain(path: Path, directory=False):
    """Reject symlinks, junctions, file reparse points, hardlinks and special files."""
    info = path.lstat()
    rt.require(not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    rt.require(stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return path


def _root(paths):
    root = Path(paths["scripts"]) if paths.get("scripts") else Path(paths["root"]) / "scripts"
    if paths.get("root"):
        rt.require(root.absolute().parent == Path(paths["root"]).absolute())
    rt.require((not macos_platform.is_redirected_path(root, strict=True)) if sys.platform == 'darwin' else root.absolute() == root.resolve(strict=True))
    return _plain(root, True)


def _object(pairs):
    result = dict(pairs)
    rt.require(len(result) == len(pairs))
    return result


def _read_json(path, limit):
    with _plain(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    rt.require(len(raw) <= limit)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_object), hashlib.sha256(raw).hexdigest()


def _load(root, script_id):
    rt.require(rt.valid_id(script_id))
    folder = _plain(root / script_id, True)
    rt.require(folder.resolve(strict=True).parent == root.resolve(strict=True))
    # Fixed basenames only. Never follow an index/manifest entry to another file.
    manifest, _ = _read_json(folder / "manifest.json", 256 * 1024)
    plan, revision = _read_json(folder / "plan.json", 1024 * 1024)
    rt.require(manifest["schema"] == "dictascript.script/1" and manifest["id"] == script_id == plan["id"])
    rt.require(manifest["artifacts"]["plan"] == {"file": "plan.json", "sha256": revision})
    summary = rt.inspect_plan(plan)
    summary["revision"] = revision
    return plan, summary


def list_scripts(paths) -> list[dict]:
    """Do not expose file paths, selectors, source instructions or values."""
    rows = []
    try:
        root = _root(paths)
        for entry in root.iterdir():
            if not rt.valid_id(entry.name):
                continue
            try:
                _, row = _load(root, entry.name)
                row.pop("revision")
                rows.append(row)
            except (OSError, ValueError, KeyError, TypeError, RecursionError, UnicodeError):
                continue
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return []
    return sorted(rows, key=lambda row: (row["compiledAt"], row["id"]), reverse=True)


def preview(paths, script_id) -> dict:
    try:
        root = _root(paths)
        _, summary = _load(root, script_id)
        # The digest identifies bytes; it is not consent. A fresh preview of
        # unchanged bytes supersedes the previous one, including in the CLI.
        ticket = secrets.token_hex(16)
        with _LOCK:
            _PREVIEWS.pop((root, script_id), None)
            if len(_PREVIEWS) >= 128:
                _PREVIEWS.pop(next(iter(_PREVIEWS)))
            _PREVIEWS[(root, script_id)] = (ticket, summary["revision"], time.monotonic() + _PREVIEW_TTL)
        summary["revision"] = ticket
        return summary
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return {**rt.failure("脚本不存在、格式错误或内容已变化，请重新录制。"), "runnable": False}


def _backend():
    desktop, _, windows = actions._backend()
    from rpa_backend import uia
    return windows, desktop, uia


def _launch(step, stop):
    result = app_launch.run(dict(step), stop)
    rt.require(result.get("ok") is True and result.get("verified") is True, "未能核实本机应用窗口，已停止。")
    return (result.get("window") or {}).get("hwnd")


def _safe_cfg(agent):
    cfg = agent.cfg or {}
    # Neither disabled gate nor permanent grants authorize automated high-risk work.
    return {**cfg, "safety": {**(cfg.get("safety") or {}), "enabled": True, "permanent_grant_enabled": False}}


def _allow(step, cfg):
    safety = cfg["safety"]
    kind = step["action"]
    allowed = safety.get("allowed_actions", actions.ALLOWED_ACTIONS)
    rt.require(("open" if kind == "app_launch" else kind) in allowed, "操作已被本机安全策略禁用。")
    if kind in ("open", "app_launch"):
        apps = set(safety.get("allowed_open_apps", actions.OPEN_APPS))
        rt.require(safety.get("allow_app_launch", True) is True and (step["app"] in apps or
                   (kind == "app_launch" and set(actions.OPEN_APPS).issubset(apps))), "应用不在本机启动白名单中。")
    if kind in ("key", "hotkey"):
        rt.require(step["keys"] not in {str(k).lower() for k in safety.get("blocked_hotkeys", [])}, "按键已禁用。")


def _gate(batch, cfg):
    result = safety_gate.assess("", batch, cfg)
    rt.require(not (result.blocked or result.requires_confirmation or result.once or result.pointer or result.independent),
               "涉及高风险、重复操作或单次授权，不能自动回放。")


def _preflight(agent, plan, values):
    cfg, batch = _safe_cfg(agent), []
    # Validate the entire script before the first step. The app_launch adapter is
    # a separate trusted capability: no user paths, arguments or shell allowed.
    for n, step in enumerate(plan["steps"], 1):
        try:
            _allow(step, cfg)
            kind = step["action"]
            if kind == "app_launch":
                # This adapter may only open/activate known local installations,
                # with a fresh explicit preview confirmation for this one run.
                action = dict(step)
                decision = safety_gate.assess("", [action], cfg)
                rt.require(not decision.blocked and set(decision.categories) <= {"command"})
                # Retain its own identity in the repeat check below.
                batch.append(action)
                continue
            if kind in ("press", "settext"):
                leaf = step["target"]["path"][-1]
                action = {"action": kind, "target_label": f"{leaf['controlType']}「{leaf['name']}」"}
                if kind == "settext":
                    action["text"] = values[step["param"]]
            elif kind == "type":
                action = actions.validate_action({"action": kind, "text": values[step["param"]]}, cfg)
            else:
                action = actions.validate_action(dict(step), cfg)
                rt.require(action == step)
            _gate([action], cfg)
            batch.append(action)
        except (ValueError, TypeError, KeyError):
            raise rt.Refused("该动作不受支持或已被本机安全策略禁止。", n) from None
    normal = [a for a in batch if a["action"] != "app_launch"]
    _gate(normal, cfg)
    rt.require(not safety_gate.assess("", batch, cfg).blocked, "重复动作过多，已停止。")
    signature = safety_gate.batch_signature(batch)
    history = getattr(agent, "_batch_history", None)
    if isinstance(history, list):
        repeated, _ = safety_gate.session_repeat_blocked(history, signature, cfg)
        rt.require(not repeated, "短时间内重复回放次数过多，请稍后再试。")
        history[:] = safety_gate.prune_history(history) + [(time.time(), signature)]


def replay(agent, script_id, params, *, revision=None) -> dict:
    """Run only the revision the user previewed; never reset the caller's stop."""
    if not _PLAYING.acquire(blocking=False):
        return rt.failure("已有脚本正在回放。")
    try:
        root = _root(agent.paths)
        with _LOCK:
            key = (root, script_id)
            last = _PREVIEWS.get(key)
            if not last or not isinstance(revision, str) or revision != last[0]:
                return rt.failure("请重新预览并确认，原预览无效或已使用。")
            # Consume before I/O: a failed load must not be retryable with old consent.
            del _PREVIEWS[key]
        plan, summary = _load(root, script_id)
        if time.monotonic() >= last[2] or last[1] != summary["revision"]:
            return rt.failure("预览已过期或脚本已变化，请重新预览并确认。")
        epoch = getattr(agent, "_epoch", None)

        def stop():
            return getattr(agent, "_epoch", None) != epoch or agent.stop.should_stop()

        def check_target(step, name, aid):
            cfg = _safe_cfg(agent)
            _allow(step, cfg)
            # Classify fresh UIA evidence, never a supplied label or risk flag.
            _gate([{"action": "press", "target_label": f"控件「{name} {aid}」"}], cfg)

        class LocalPlayer(rt.Player):
            def perform(self, step, values):
                _allow(step, _safe_cfg(agent))
                super().perform(step, values)

        if stop():
            return rt.failure("回放已停止。", cancelled=True)
        return rt.play(plan, params, LocalPlayer(_backend, stop, _launch, check_target,
                                                cancel_event=getattr(agent.stop, 'event', None)),
                       lambda p, values: _preflight(agent, p, values))
    except Exception:
        return rt.failure("脚本无法安全回放，已停止。请重新预览或录制。")
    finally:
        _PLAYING.release()
