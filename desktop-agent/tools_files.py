"""Phase 2 file management tools: list, plan, organize, undo, read, write, mkdir.

Safety invariants:
- All paths are resolved through realpath and checked against forbidden system/secret roots.
- Drive roots, user home root, protected legacy directories, Windows/Program Files/.git are never operable roots.
- No hard-delete tool exists. Undo only removes files created by us whose sha256 is unchanged,
  or empty directories created by us.
- Batch moves pre-validate EVERY move before touching the first file, and never overwrite
  on conflict ('rename' or 'skip' only).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import tempfile
import time

from tool_registry import ToolError, ToolSpec

_PROJECT_GIT = Path(__file__).resolve().parents[1] / ".git"
_FORBIDDEN_EXACT = [
    os.path.normcase(os.path.realpath(r"D:\LegacyAutomation")),
    os.path.normcase(os.path.abspath(r"D:\LegacyAutomation")),
    os.path.normcase(os.path.realpath(str(_PROJECT_GIT))),
    os.path.normcase(os.path.abspath(str(_PROJECT_GIT))),
]
_UNDO_DIRNAME = ".dictascript-undo"
_LAST_UNDO_MOVES: dict[str, list[dict]] = {}


def _norm(p: str) -> str:
    return os.path.normcase(os.path.normpath(p))


def _is_within(child: str, parent: str) -> bool:
    try:
        c, p = _norm(child), _norm(parent)
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def _home_roots() -> set[str]:
    out = set()
    for h in (os.path.expanduser("~"), os.environ.get("USERPROFILE") or ""):
        if h:
            try:
                out.add(_norm(os.path.realpath(h)))
                out.add(_norm(os.path.abspath(h)))
            except OSError:
                pass
    return out


def _check_not_forbidden(resolved: str) -> None:
    raw_norm = _norm(os.path.abspath(resolved))
    real_norm = _norm(os.path.realpath(resolved))
    drive, tail = os.path.splitdrive(raw_norm)
    parts = [p.lower() for p in tail.replace("/", "\\").strip("\\").split("\\") if p]
    if raw_norm == drive + "\\" or real_norm == os.path.splitdrive(real_norm)[0] + "\\":
        raise ToolError("E_PATH_FORBIDDEN", "禁止以盘符根目录作为操作目标。", safe_to_fallback=True)
    if raw_norm in _home_roots() or real_norm in _home_roots():
        raise ToolError("E_PATH_FORBIDDEN", "禁止以用户主目录根目录作为操作目标。", safe_to_fallback=True)
    for cand in (raw_norm, real_norm):
        for f in _FORBIDDEN_EXACT:
            if cand == f or cand.startswith(f + os.sep):
                raise ToolError("E_PATH_FORBIDDEN", "目标路径位于受保护目录内，已拒绝操作。", safe_to_fallback=True)
        # C:\Windows (and any drive's Windows system root)
        if parts and parts[0] == "windows":
            raise ToolError("E_PATH_FORBIDDEN", "禁止操作系统 Windows 目录。", safe_to_fallback=True)
        if parts and parts[0] in ("program files", "program files (x86)"):
            raise ToolError("E_PATH_FORBIDDEN", "禁止操作 Program Files 目录。", safe_to_fallback=True)
        if "$recycle.bin" in parts or "system volume information" in parts or ".git" in parts:
            raise ToolError("E_PATH_FORBIDDEN", "目标路径包含受保护的系统或版本控制目录。", safe_to_fallback=True)


def safe_path(path: str, *, must_exist: bool = True, allow_missing_leaf: bool = False) -> str:
    """Resolve an absolute path via realpath, enforcing forbidden roots and existence rules."""
    if not isinstance(path, str) or not path.strip():
        raise ToolError("E_PATH_UNSAFE", "路径不能为空。", safe_to_fallback=True)
    p = path.strip().strip("\x00")
    if not os.path.isabs(p):
        raise ToolError("E_PATH_UNSAFE", f"要求绝对路径：{p[:80]}", safe_to_fallback=True)
    abspath = os.path.abspath(p)
    _check_not_forbidden(abspath)
    real = os.path.realpath(abspath)
    _check_not_forbidden(real)
    if must_exist:
        if not os.path.exists(real):
            raise ToolError("E_PATH_NOT_FOUND", f"路径不存在：{real[:160]}", safe_to_fallback=True)
    elif not allow_missing_leaf:
        # Parent directory must already exist (and be safe)
        parent = os.path.dirname(real)
        if not os.path.isdir(parent):
            raise ToolError("E_PATH_NOT_FOUND", f"父目录不存在：{parent[:160]}", safe_to_fallback=True)
    return real


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: str, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            buf = f.read(chunk_size)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest()


def _is_hidden_or_system(path: str) -> bool:
    name = os.path.basename(path)
    if name.startswith("."):
        return True
    attrs = getattr(os.stat(path, follow_symlinks=False), "st_file_attributes", 0)
    return bool(attrs & 0x2)


def _atomic_write_bytes(target: str, data: bytes) -> None:
    parent = os.path.dirname(target)
    os.makedirs(parent, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode="wb", dir=parent, prefix=".ds-write-", delete=False)
    tmp_name = tmp.name
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
        except OSError:
            pass
        raise


def _ok(data: dict, *, committed: bool, layer: str = "native_api") -> dict:
    return {"ok": True, "data": data, "verified": True,
            "side_effect_committed": committed, "layer": layer}


def _err(code: str, msg: str, *, committed: bool = False, fallback: bool = True,
         data: dict | None = None) -> dict:
    env = {"ok": False, "error_code": code, "error": msg, "verified": False,
           "side_effect_committed": committed, "safe_to_fallback": fallback, "layer": "native_api"}
    if data is not None:
        env["data"] = data
    return env


def _unique_rename(dst: str) -> str:
    base_dir = os.path.dirname(dst)
    stem, ext = os.path.splitext(os.path.basename(dst))
    k = 1
    cand = dst
    while os.path.exists(cand):
        cand = os.path.join(base_dir, f"{stem} ({k}){ext}")
        k += 1
    return cand


# --------------------------------------------------------------------- plan / organize

def _category_for(path: str, size: int, rule: str) -> str:
    if rule == "extension":
        ext = os.path.splitext(path)[1].lower()
        return ext[1:].upper() if ext else "NO_EXT"
    if rule == "date_month":
        return time.strftime("%Y-%m", time.localtime(os.path.getmtime(path)))
    mib = 1024 * 1024
    if size < mib:
        return "小文件"
    if size < 10 * mib:
        return "中文件"
    return "大文件"


def _build_plan(directory: str, rule: str) -> dict:
    real_dir = safe_path(directory, must_exist=True)
    if not os.path.isdir(real_dir):
        raise ToolError("E_PATH_UNSAFE", "directory 不是文件夹。", safe_to_fallback=True)
    names = sorted(os.listdir(real_dir))
    candidates = []
    skipped = 0
    for name in names:
        if name == _UNDO_DIRNAME:
            skipped += 1
            continue
        full = os.path.join(real_dir, name)
        try:
            if not os.path.isfile(full) or os.path.islink(full) and not os.path.isfile(full):
                skipped += 1
                continue
            if not os.path.isfile(full) or _is_hidden_or_system(full):
                skipped += 1
                continue
            st = os.stat(full)
        except OSError:
            skipped += 1
            continue
        candidates.append((full, st.st_size))
    planned_sources = {_norm(src) for src, _ in candidates}
    used_dsts: set[str] = set()
    moves = []
    for src, size in candidates:
        cat = _category_for(src, size, rule)
        dst = os.path.join(real_dir, cat, os.path.basename(src))
        stem, ext = os.path.splitext(os.path.basename(src))
        k = 1
        while True:
            nd = _norm(dst)
            conflict_plan = nd in used_dsts
            conflict_disk = os.path.exists(dst) and nd not in planned_sources
            if not conflict_plan and not conflict_disk:
                break
            dst = os.path.join(real_dir, cat, f"{stem} ({k}){ext}")
            k += 1
        used_dsts.add(_norm(dst))
        if _norm(dst) == _norm(src):
            skipped += 1
            continue
        moves.append({"src": src, "dst": dst, "size": int(size), "sha256": sha256_file(src)})
    return {"directory": real_dir, "rule": rule, "moves": moves,
            "count": len(moves), "unchanged_count": skipped}


def _revert_moves(moves: list[dict], directory: str, manifest_path: str | None = None) -> dict:
    failed = []
    reverted = 0
    for m in reversed(moves):
        src, dst, size = m["src"], m["dst"], m["size"]
        try:
            if not os.path.isfile(dst) or os.path.getsize(dst) != size:
                failed.append({"src": src, "dst": dst, "reason": "目标文件缺失或大小已改变"})
                continue
            if os.path.exists(src):
                failed.append({"src": src, "dst": dst, "reason": "原位置已被占用，未覆盖"})
                continue
            # Never recreate directories outside the managed directory
            real_src_parent = os.path.realpath(os.path.dirname(src))
            if not _is_within(real_src_parent, directory):
                failed.append({"src": src, "dst": dst, "reason": "原路径越界"})
                continue
            os.makedirs(os.path.dirname(src), exist_ok=True)
            try:
                os.replace(dst, src)
            except OSError:
                shutil.move(dst, src)
            if os.path.isfile(src) and not os.path.exists(dst):
                reverted += 1
            else:
                failed.append({"src": src, "dst": dst, "reason": "移回后状态核对失败"})
        except Exception as exc:
            failed.append({"src": src, "dst": dst, "reason": type(exc).__name__})
    verified = (not failed)
    for m in moves:
        if not os.path.isfile(m["src"]) or os.path.exists(m["dst"]):
            verified = False
            break
    if verified and manifest_path:
        try:
            if os.path.isfile(manifest_path):
                os.remove(manifest_path)
            undo_dir = os.path.join(directory, _UNDO_DIRNAME)
            if os.path.isdir(undo_dir) and not os.listdir(undo_dir):
                os.rmdir(undo_dir)
        except OSError:
            pass
    return {"ok": verified and not failed, "verified": verified,
            "reverted": reverted, "failed": failed}


def _undo_list(moves: list[dict], directory: str, manifest_path: str | None = None):
    snapshot = [{"src": m["src"], "dst": m["dst"], "size": m["size"]} for m in moves]

    def undo_fn(_m=snapshot, _d=directory, _p=manifest_path):
        r = _revert_moves(_m, _d, _p)
        return {"ok": bool(r["ok"]), "verified": bool(r["verified"]),
                "error": ("" if r["ok"] else f"{len(r['failed'])} 项未能移回（原位置被占用或文件已变化）")}
    return undo_fn


# --------------------------------------------------------------------- fn handlers

def _fn_list(args, ctx):
    ctx.check()
    try:
        d = safe_path(args["directory"], must_exist=True)
        if not os.path.isdir(d):
            return _err("E_NOT_DIR", "directory 不是目录。")
        pattern = args.get("pattern") or "*"
        recursive = bool(args.get("recursive", False))
        max_items = int(args.get("max_items", 300))
        import fnmatch
        entries = []
        truncated = False
        if not recursive:
            for name in sorted(os.listdir(d)):
                if not fnmatch.fnmatch(name, pattern):
                    continue
                full = os.path.join(d, name)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                is_dir = os.path.isdir(full)
                entries.append({"name": name, "path": full,
                                "ext": "" if is_dir else os.path.splitext(name)[1].lower(),
                                "size": int(0 if is_dir else st.st_size),
                                "mtime": float(st.st_mtime), "is_dir": bool(is_dir)})
        else:
            for root, dirs, files in os.walk(d):
                dirs.sort()
                for name in sorted(files) + sorted(dirs):
                    full = os.path.join(root, name)
                    if not os.path.exists(full):
                        continue
                    if not fnmatch.fnmatch(name, pattern):
                        continue
                    st = os.stat(full)
                    is_dir = os.path.isdir(full)
                    entries.append({"name": name, "path": full,
                                    "ext": "" if is_dir else os.path.splitext(name)[1].lower(),
                                    "size": int(0 if is_dir else st.st_size),
                                    "mtime": float(st.st_mtime), "is_dir": bool(is_dir)})
        # Stable order: directories first, then files, each ordered by name.
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower(), e["name"]))
        truncated = len(entries) > max_items
        entries = entries[:max_items]
        if ctx.task_ctx is not None:
            key = f"files:{d}"
            siblings = []
            for idx, e in enumerate(entries):
                kind = "dir" if e["is_dir"] else "file"
                ent = ctx.task_ctx.remember_entity(kind, e["name"], ref=str(e["path"]), rect=None,
                                                  siblings_key=key, sibling_index=idx)
                siblings.append({"entity": {k: ent[k] for k in ("kind", "label", "ref", "rect", "meta", "siblings_key", "sibling_index")},
                                 "rect": None})
            ctx.task_ctx.set_siblings(key, siblings)
        return _ok({"directory": d, "entries": entries, "count": len(entries), "truncated": truncated}, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)


def _verify_list(args, env, vctx):
    d = env["data"]["directory"]
    ok = os.path.isdir(d)
    checks = [{"name": "directory_exists", "ok": ok}]
    if ok:
        exists_cnt = sum(1 for e in env["data"]["entries"] if os.path.exists(e["path"]))
        ok = exists_cnt == len(env["data"]["entries"])
        checks.append({"name": "entries_exist", "ok": ok, "expected": len(env["data"]["entries"]), "actual": exists_cnt})
    return {"verified": bool(ok), "detail": "目录列表复核" if ok else "目录或条目已变化", "checks": checks}


def _fn_plan(args, ctx):
    ctx.check()
    try:
        return _ok(_build_plan(args["directory"], args["rule"]), committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_PLAN_FAILED", f"生成整理计划失败（{type(exc).__name__}）")


def _verify_plan(args, env, vctx):
    data = env["data"]
    moves = data["moves"]
    dsts = [_norm(m["dst"]) for m in moves]
    uniq = len(dsts) == len(set(dsts))
    src_ok = all(os.path.isfile(m["src"]) and _is_within(m["src"], data["directory"]) for m in moves)
    ok = uniq and src_ok and len(moves) == data["count"]
    return {"verified": ok, "detail": "计划目标唯一且源文件仍在目录内" if ok else "计划目标重复或源文件变化",
            "checks": [{"name": "dst_unique", "ok": uniq}, {"name": "src_valid", "ok": src_ok}]}


def _fn_organize(args, ctx):
    ctx.check()
    directory = args["directory"]
    conflict = args.get("conflict") or "rename"
    dry_run = bool(args.get("dry_run", False))
    try:
        real_dir = safe_path(directory, must_exist=True)
        if not os.path.isdir(real_dir):
            return _err("E_NOT_DIR", "directory 不是文件夹。")
        planned: list[dict] = []
        if args.get("moves"):
            for item in args["moves"]:
                planned.append({"src": item["src"], "dst": item["dst"]})
        else:
            rule = args.get("rule") or "extension"
            planned = [{"src": m["src"], "dst": m["dst"]} for m in _build_plan(real_dir, rule)["moves"]]
        # Full pre-validation of every move before any filesystem change.
        checked = []
        seen_src = set()
        for item in planned:
            src = safe_path(item["src"], must_exist=True)
            dst = safe_path(item["dst"], must_exist=False, allow_missing_leaf=True)
            # Also check the non-resolved abspath of dst so '..' traversal out of directory is caught.
            raw_dst = _norm(os.path.abspath(item["dst"]))
            if not _is_within(src, real_dir) or src == _norm(real_dir):
                return _err("E_MOVE_OUT_OF_SCOPE", "源文件不在指定 directory 内，已整批拒绝且未移动任何文件。")
            if not os.path.isfile(src):
                return _err("E_MOVE_INVALID", "源路径不是普通文件，已整批拒绝。")
            if _norm(src) in seen_src:
                return _err("E_MOVE_INVALID", "同一源文件在批量移动中重复出现，已整批拒绝。")
            seen_src.add(_norm(src))
            undo_root = _norm(os.path.join(real_dir, _UNDO_DIRNAME))
            if (not _is_within(dst, real_dir) or not _is_within(raw_dst, real_dir)
                    or _norm(dst).startswith(undo_root) or raw_dst.startswith(undo_root)
                    or _norm(dst) == _norm(real_dir) or raw_dst == _norm(real_dir)):
                return _err("E_MOVE_OUT_OF_SCOPE", "目标路径越出指定 directory 或指向撤销目录，已整批拒绝且未移动任何文件。")
            if os.path.isdir(dst) and not os.path.isfile(dst):
                return _err("E_MOVE_INVALID", "目标路径已是文件夹。")
            anc = os.path.dirname(dst)
            while anc and not os.path.exists(anc):
                parent = os.path.dirname(anc)
                if parent == anc:
                    break
                anc = parent
            if anc and os.path.exists(anc) and not os.path.isdir(anc):
                return _err("E_MOVE_INVALID", "目标父路径包含普通文件，已整批拒绝且未移动任何文件。")
            size = os.path.getsize(src)
            checked.append({"src": src, "dst": dst, "size": int(size)})
        planned_count = len(checked)
        if dry_run:
            return _ok({"directory": real_dir, "dry_run": True, "moved": [], "moved_count": 0,
                        "planned_count": planned_count, "skipped_count": 0, "manifest_path": ""}, committed=False)

        moved: list[dict] = []
        skipped = 0
        manifest_moves: list[dict] = []
        undo_dir = os.path.join(real_dir, _UNDO_DIRNAME)
        # Guarantee unique manifest filename within the same second.
        base_stem = time.strftime("undo-%Y%m%d-%H%M%S") + "-"
        import random
        rnd = random.Random()
        while True:
            manifest_path = os.path.join(undo_dir, f"{base_stem}{rnd.randint(0, 9999):04d}.json")
            if not os.path.exists(manifest_path):
                break

        def write_manifest():
            os.makedirs(undo_dir, exist_ok=True)
            payload = {"directory": real_dir, "moves": manifest_moves}
            _atomic_write_bytes(manifest_path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))

        error_info = None
        error_code = "E_PARTIAL_MOVE"
        move_attempted = False
        for item in checked:
            src, dst, size = item["src"], item["dst"], item["size"]
            try:
                ctx.check()
                if _norm(src) == _norm(dst):
                    skipped += 1
                    continue
                final_dst = dst
                if os.path.exists(final_dst):
                    if conflict == "skip":
                        skipped += 1
                        continue
                    final_dst = _unique_rename(final_dst)
                move_attempted = True
                os.makedirs(os.path.dirname(final_dst), exist_ok=True)
                try:
                    os.replace(src, final_dst)
                except OSError:
                    shutil.move(src, final_dst)
                if not (os.path.isfile(final_dst) and os.path.getsize(final_dst) == size):
                    raise OSError("移动后目标校验失败")
                moved.append({"from": src, "to": final_dst, "size": size})
                manifest_moves.append({"src": src, "dst": final_dst, "size": size})
            except Exception as exc:
                if isinstance(exc, ToolError):
                    error_code = exc.code
                error_info = f"{type(exc).__name__}: {str(exc)[:120]}"
                break

        if manifest_moves:
            try:
                write_manifest()
            except OSError:
                manifest_path = ""
            if ctx.task_ctx is not None:
                ctx.task_ctx.record_undo("撤销批量整理", _undo_list(manifest_moves, real_dir, manifest_path or None))

        data = {"directory": real_dir, "dry_run": False, "moved": moved, "moved_count": len(moved),
                "planned_count": planned_count, "skipped_count": skipped, "manifest_path": manifest_path or ""}
        if error_info is not None:
            env = _err(error_code, f"部分移动失败（已移动 {len(moved)} 项，未自动重试）：{error_info}",
                       committed=bool(moved), fallback=False, data=data)
            env["side_effect_committed"] = bool(moved or move_attempted)
            env["safe_to_fallback"] = False
            return env
        return _ok(data, committed=bool(moved))
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_ORGANIZE_FAILED", f"整理失败（{type(exc).__name__}）")


def _verify_organize(args, env, vctx):
    data = env["data"]
    moved = data["moved"]
    checks = []
    cnt_ok = len(moved) == data["moved_count"]
    checks.append({"name": "moved_count_match", "ok": cnt_ok})
    if data["dry_run"]:
        ok = cnt_ok and data["moved_count"] == 0
        return {"verified": ok, "detail": "dry_run 未修改磁盘", "checks": checks}
    all_ok = cnt_ok
    for m in moved:
        dst_ok = os.path.isfile(m["to"]) and os.path.getsize(m["to"]) == m["size"]
        src_gone = not os.path.exists(m["from"])
        if not (dst_ok and src_gone):
            all_ok = False
            break
    checks.append({"name": "disk_state_verified", "ok": all_ok})
    return {"verified": all_ok, "detail": "移动结果磁盘复核通过" if all_ok else "移动目标大小/源位置复核不一致", "checks": checks}


def _fn_undo(args, ctx):
    ctx.check()
    try:
        d = safe_path(args["directory"], must_exist=True)
        undo_dir = os.path.join(d, _UNDO_DIRNAME)
        files = []
        if os.path.isdir(undo_dir):
            files = sorted(
                [os.path.join(undo_dir, n) for n in os.listdir(undo_dir)
                 if n.startswith("undo-") and n.endswith(".json")],
                key=lambda p: (os.path.getmtime(p), p), reverse=True)
        if not files:
            return _err("E_NO_UNDO", "该目录没有可撤销的批量整理清单。")
        manifest_path = files[0]
        raw_dst = _norm(os.path.abspath(manifest_path))
        if not _is_within(raw_dst, os.path.join(d, _UNDO_DIRNAME)):
            return _err("E_PATH_UNSAFE", "清单路径越界。")
        with open(manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        moves = manifest.get("moves") or []
        r = _revert_moves(moves, d, manifest_path)
        _LAST_UNDO_MOVES[manifest_path] = list(moves)
        if len(_LAST_UNDO_MOVES) > 32:
            for k in list(_LAST_UNDO_MOVES)[:-32]:
                _LAST_UNDO_MOVES.pop(k, None)
        return _ok({"directory": d, "reverted": int(r["reverted"]), "failed": r["failed"],
                    "manifest_used": manifest_path}, committed=bool(r["reverted"])) if r["ok"] else {
            **_err("E_UNDO_PARTIAL", "部分文件未能移回（原位置被占用或已变化）。", committed=bool(r["reverted"]), fallback=False),
            "data": {"directory": d, "reverted": int(r["reverted"]), "failed": r["failed"],
                     "manifest_used": manifest_path}}
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_UNDO_FAILED", f"撤销整理失败（{type(exc).__name__}）")


def _verify_undo(args, env, vctx):
    data = env["data"]
    moves = _LAST_UNDO_MOVES.get(data["manifest_used"])
    if moves is not None and not data["failed"]:
        ok = all(os.path.isfile(m["src"]) and not os.path.exists(m["dst"]) for m in moves)
        return {"verified": ok, "detail": "撤销后源文件恢复复核", "checks": [{"name": "restored", "ok": ok}]}
    ok = isinstance(data["reverted"], int) and data["reverted"] >= 0
    return {"verified": ok, "detail": "撤销数量核对", "checks": [{"name": "count_valid", "ok": ok}]}


def _fn_read(args, ctx):
    ctx.check()
    try:
        p = safe_path(args["path"], must_exist=True)
        if not os.path.isfile(p):
            return _err("E_NOT_FILE", "目标不是文件。")
        size = os.path.getsize(p)
        max_bytes = int(args.get("max_bytes", 5000000))
        if size > max_bytes:
            return _err("E_FILE_TOO_LARGE", f"文件大小 {size} 超过 max_bytes={max_bytes}。")
        with open(p, "rb") as f:
            raw = f.read()
        for enc in ("utf-8-sig", "utf-8", "gbk"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                text = None
        if text is None:
            return _err("E_NOT_TEXT_FILE", "文件无法用 utf-8/gbk 解码为文本。")
        sha = _sha256_bytes(raw)
        if ctx.task_ctx is not None:
            ctx.task_ctx.set_slot("last_text", text[:200000])
            ctx.task_ctx.remember_entity("text", f"{len(text)}字文本", ref=text[:200000])
        return _ok({"path": p, "text": text, "size_bytes": len(raw), "sha256": sha, "encoding": enc}, committed=False)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_READ_FAILED", f"读取文件失败（{type(exc).__name__}）")


def _verify_read(args, env, vctx):
    p = env["data"]["path"]
    ok = os.path.isfile(p)
    detail = "文件仍存在"
    if ok:
        h = sha256_file(p)
        ok = (h == env["data"]["sha256"])
        detail = "文件 sha256 与读取一致" if ok else "文件在读取后已变化"
    return {"verified": ok, "detail": detail, "checks": [{"name": "sha256_match", "ok": ok}]}


def _fn_write(args, ctx):
    ctx.check()
    try:
        p = safe_path(args["path"], must_exist=False, allow_missing_leaf=True)
        if os.path.exists(p) and not os.path.isfile(p):
            return _err("E_NOT_FILE", "目标路径存在但不是普通文件。")
        append = bool(args.get("append", False))
        text = args["text"]
        existed = os.path.isfile(p)
        if existed:
            with open(p, "rb") as f:
                orig_bytes = f.read()
        else:
            orig_bytes = None
        orig_sha = _sha256_bytes(orig_bytes) if orig_bytes is not None else None
        if append and existed:
            old_text = None
            for enc in ("utf-8-sig", "utf-8", "gbk"):
                try:
                    old_text = orig_bytes.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            if old_text is None:
                return _err("E_NOT_TEXT_FILE", "append 模式要求原文件为可解码文本。")
            final_text = old_text + text
            if len(final_text) > 2000000:
                return _err("E_TEXT_TOO_LONG", "拼接后文本超过 2000000 字符上限。")
            payload = text.encode("utf-8")
        else:
            final_text = text
            payload = final_text.encode("utf-8")
        final_bytes = final_text.encode("utf-8")
        ctx.check()
        _atomic_write_bytes(p, final_bytes)
        new_sha = sha256_file(p)
        new_size = os.path.getsize(p)
        if ctx.task_ctx is not None:
            if existed:
                snapshot_bytes = bytes(orig_bytes)
                snapshot_sha = str(orig_sha)

                written_new_sha = str(new_sha)

                def undo_overwrite(_p=p, _b=snapshot_bytes, _s=snapshot_sha, _new=written_new_sha):
                    try:
                        if not os.path.isfile(_p) or sha256_file(_p) != _new:
                            return {"ok": False, "verified": False, "error": "文件内容已被后续修改，拒绝覆盖恢复"}
                        _atomic_write_bytes(_p, _b)
                        ok = (sha256_file(_p) == _s)
                        return {"ok": ok, "verified": ok}
                    except Exception as exc:
                        return {"ok": False, "verified": False, "error": type(exc).__name__}
                ctx.task_ctx.record_undo("恢复原文件字节", undo_overwrite)
            else:
                written_sha = str(new_sha)

                def undo_create(_p=p, _s=written_sha):
                    try:
                        if not os.path.exists(_p):
                            return {"ok": True, "verified": True}
                        if sha256_file(_p) != _s:
                            return {"ok": False, "verified": False, "error": "文件内容已被后续修改，拒绝删除"}
                        os.remove(_p)
                        ok = not os.path.exists(_p)
                        return {"ok": ok, "verified": ok}
                    except Exception as exc:
                        return {"ok": False, "verified": False, "error": type(exc).__name__}
                ctx.task_ctx.record_undo("删除本次新建文件（仅内容未变时）", undo_create)
        return _ok({"path": p, "bytes_written": len(payload), "created": not existed,
                    "sha256": new_sha, "size_bytes": new_size}, committed=True)
    except ToolError as exc:
        return _err(exc.code, exc.message, committed=False)
    except Exception as exc:
        return _err("E_WRITE_FAILED", f"写入文件失败（{type(exc).__name__}）", committed=True, fallback=False)


def _verify_write(args, env, vctx):
    data = env["data"]
    p = data["path"]
    if not os.path.isfile(p):
        return {"verified": False, "detail": "写入后的文件不存在", "checks": []}
    actual_sha = sha256_file(p)
    actual_size = os.path.getsize(p)
    ok = actual_sha == data["sha256"] and actual_size == data["size_bytes"]
    detail = "写入文件 sha256 与大小复核一致"
    if args.get("append") and ok:
        tail = args["text"].encode("utf-8")
        with open(p, "rb") as f:
            raw = f.read()
        tail_ok = raw.endswith(tail)
        ok = ok and tail_ok and actual_size >= len(tail)
        detail += "；追加末尾内容一致" if tail_ok else "；追加末尾不一致"
    return {"verified": ok, "detail": detail, "checks": [{"name": "sha256_size", "ok": ok}]}


def _fn_mkdir(args, ctx):
    ctx.check()
    try:
        raw = args["path"]
        if not os.path.isabs(raw):
            return _err("E_PATH_UNSAFE", "path 必须是绝对路径。")
        real = safe_path(raw, must_exist=False, allow_missing_leaf=True)
        if os.path.exists(real):
            if os.path.isdir(real):
                return _ok({"path": real, "created": False}, committed=False)
            return _err("E_NOT_DIR", "路径已存在且不是目录。")
        # Ensure nearest existing ancestor is also allowed (already checked via realpath above).
        ctx.check()
        os.makedirs(real, exist_ok=False)
        if ctx.task_ctx is not None:
            def undo_mkdir(_p=real):
                try:
                    if os.path.isdir(_p) and not os.listdir(_p):
                        os.rmdir(_p)
                        ok = not os.path.exists(_p)
                        return {"ok": ok, "verified": ok}
                    return {"ok": False, "verified": False, "error": "目录非空或不存在，拒绝撤销删除"}
                except Exception as exc:
                    return {"ok": False, "verified": False, "error": type(exc).__name__}
            ctx.task_ctx.record_undo("删除本次新建空目录（仅空目录时）", undo_mkdir)
        return _ok({"path": real, "created": True}, committed=True)
    except ToolError as exc:
        return _err(exc.code, exc.message)
    except Exception as exc:
        return _err("E_MKDIR_FAILED", f"创建目录失败（{type(exc).__name__}）")


def _verify_mkdir(args, env, vctx):
    p = env["data"]["path"]
    ok = os.path.isdir(p)
    return {"verified": ok, "detail": "目录存在" if ok else "目录不存在", "checks": [{"name": "isdir", "ok": ok}]}


def get_tool_specs() -> list[ToolSpec]:
    path_prop = {"type": "string", "minLength": 1, "maxLength": 1024}
    return [
        ToolSpec(
            name="files_list",
            description="列出指定目录内的文件和一级子目录（默认不递归），稳定排序：目录在前、文件在后并按名称排序；返回名称/路径/扩展名/大小/修改时间，并把条目写入上下文供“刚才那个/旁边那个”引用。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"directory": path_prop, "pattern": {"type": "string", "maxLength": 200},
                                       "recursive": {"type": "boolean"},
                                       "max_items": {"type": "integer", "minimum": 1, "maximum": 2000}},
                        "required": ["directory"]},
            output_schema={"type": "object", "required": ["directory", "entries", "count", "truncated"],
                           "properties": {"directory": {"type": "string"},
                                          "entries": {"type": "array", "items": {
                                              "type": "object", "required": ["name", "path", "ext", "size", "mtime", "is_dir"],
                                              "properties": {"name": {"type": "string"}, "path": {"type": "string"},
                                                             "ext": {"type": "string"}, "size": {"type": "integer"},
                                                             "mtime": {"type": "number"}, "is_dir": {"type": "boolean"}}}},
                                          "count": {"type": "integer"}, "truncated": {"type": "boolean"}}},
            when_to_use=("需要查看文件夹里有哪些文件/子目录时", "需要为后续打开或相对引用某个文件建立上下文时"),
            risk_level="read", risk_categories=(), timeout_sec=15.0,
            verify=_verify_list, recordable=False, replayable=False, parameterizable=False,
            fn=_fn_list, cacheable=True, cache_ttl_sec=0.8,
        ),
        ToolSpec(
            name="files_plan",
            description="只生成文件分类整理计划不改动磁盘：支持 extension（扩展名大写不带点子目录，无扩展名归 NO_EXT）、date_month（修改时间 YYYY-MM）、size（小文件/中文件/大文件）。预先为冲突目标生成唯一 name (k).ext 目标路径并计算 sha256。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"directory": path_prop,
                                       "rule": {"type": "string", "enum": ["extension", "date_month", "size"]}},
                        "required": ["directory", "rule"]},
            output_schema={"type": "object", "required": ["directory", "rule", "moves", "count", "unchanged_count"],
                           "properties": {"directory": {"type": "string"}, "rule": {"type": "string"},
                                          "moves": {"type": "array", "items": {
                                              "type": "object", "required": ["src", "dst", "size", "sha256"],
                                              "properties": {"src": {"type": "string"}, "dst": {"type": "string"},
                                                             "size": {"type": "integer"}, "sha256": {"type": "string"}}}},
                                          "count": {"type": "integer"}, "unchanged_count": {"type": "integer"}}},
            when_to_use=("想先预览按规则整理文件会得到什么移动计划而不动磁盘时",),
            risk_level="read", risk_categories=(), timeout_sec=30.0,
            verify=_verify_plan, recordable=False, replayable=False, parameterizable=False, fn=_fn_plan,
        ),
        ToolSpec(
            name="files_organize",
            description="按 rule 或显式 moves 把文件在指定 directory 内批量归类移动。先全量预检所有 src/dst 都在 directory 内且源存在，再执行；冲突策略只允许 rename（自动改名）或 skip，绝不覆盖；支持 dry_run 预演，正式执行写撤销清单并支持撤销。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"directory": path_prop,
                                       "rule": {"type": "string", "enum": ["extension", "date_month", "size"]},
                                       "moves": {"type": "array", "maxItems": 1000, "items": {
                                           "type": "object", "additionalProperties": False,
                                           "properties": {"src": path_prop, "dst": path_prop},
                                           "required": ["src", "dst"]}},
                                       "conflict": {"type": "string", "enum": ["rename", "skip"]},
                                       "dry_run": {"type": "boolean"}},
                        "required": ["directory"]},
            precondition=lambda a, c: None if (a.get("rule") or a.get("moves")) else "rule 与 moves 至少需要提供一个",
            output_schema={"type": "object",
                           "required": ["directory", "dry_run", "moved", "moved_count", "planned_count", "skipped_count", "manifest_path"],
                           "properties": {"directory": {"type": "string"}, "dry_run": {"type": "boolean"},
                                          "moved": {"type": "array", "items": {
                                              "type": "object", "required": ["from", "to", "size"],
                                              "properties": {"from": {"type": "string"}, "to": {"type": "string"}, "size": {"type": "integer"}}}},
                                          "moved_count": {"type": "integer"}, "planned_count": {"type": "integer"},
                                          "skipped_count": {"type": "integer"}, "manifest_path": {"type": "string"}}},
            when_to_use=("需要按扩展名/月份/大小批量整理一个文件夹时", "拿到显式 src/dst 列表后要求在限定目录内批量移动时"),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=120.0,
            verify=_verify_organize, recordable=True, replayable=True, parameterizable=True,
            fn=_fn_organize, param_hints={"directory": "要整理的文件夹"},
            idempotent=False,
        ),
        ToolSpec(
            name="files_undo",
            description="读取指定目录 .dictascript-undo 下最新一份整理清单，把已移动文件安全移回原位置（dst 必须存在且大小未变、src 当前不存在才不覆盖地移回），成功后清理清单文件。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"directory": path_prop}, "required": ["directory"]},
            output_schema={"type": "object", "required": ["directory", "reverted", "failed", "manifest_used"],
                           "properties": {"directory": {"type": "string"}, "reverted": {"type": "integer"},
                                          "failed": {"type": "array"}, "manifest_used": {"type": "string"}}},
            when_to_use=("需要撤销上一次或某次批量文件整理、把文件移回原处时",),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=120.0,
            verify=_verify_undo, recordable=True, replayable=True, parameterizable=False, fn=_fn_undo,
        ),
        ToolSpec(
            name="files_read",
            description="读取已存在的文本文件（utf-8-sig -> utf-8 -> gbk 顺序尝试解码），有 max_bytes 上限保护；返回文本与 sha256，并写入 last_text 槽位。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop,
                                       "max_bytes": {"type": "integer", "minimum": 1024, "maximum": 20000000}},
                        "required": ["path"]},
            output_schema={"type": "object", "required": ["path", "text", "size_bytes", "sha256", "encoding"],
                           "properties": {"path": {"type": "string"}, "text": {"type": "string"},
                                          "size_bytes": {"type": "integer"}, "sha256": {"type": "string"},
                                          "encoding": {"type": "string"}}},
            when_to_use=("需要读取本地文本文件内容并校验哈希时",),
            risk_level="read", risk_categories=(), timeout_sec=30.0,
            verify=_verify_read, recordable=False, replayable=False, parameterizable=False, fn=_fn_read,
        ),
        ToolSpec(
            name="files_write",
            description="原子写入文本文件（utf-8）。覆盖已有文件前备份原字节以便撤销恢复；新建文件仅在撤销时 sha256 与刚写入一致才删除（用户改动过则拒绝删除）。支持 append 拼接并限制总长 200 万字符。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop, "text": {"type": "string", "maxLength": 2000000},
                                       "append": {"type": "boolean"}},
                        "required": ["path", "text"]},
            output_schema={"type": "object", "required": ["path", "bytes_written", "created", "sha256", "size_bytes"],
                           "properties": {"path": {"type": "string"}, "bytes_written": {"type": "integer"},
                                          "created": {"type": "boolean"}, "sha256": {"type": "string"},
                                          "size_bytes": {"type": "integer"}}},
            when_to_use=("需要把文本安全写入或覆盖到本地文件且要求可撤销时",),
            risk_level="medium", risk_categories=("save_write",), timeout_sec=60.0,
            verify=_verify_write, recordable=True, replayable=True, parameterizable=True,
            fn=_fn_write, param_hints={"path": "目标文件路径", "text": "写入文本"}, idempotent=True,
        ),
        ToolSpec(
            name="files_mkdir",
            description="幂等创建目录（已存在且是目录则直接返回 created=False）。本次新建的空目录支持通过撤销安全删除（目录非空时拒绝删除）。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"path": path_prop}, "required": ["path"]},
            output_schema={"type": "object", "required": ["path", "created"],
                           "properties": {"path": {"type": "string"}, "created": {"type": "boolean"}}},
            when_to_use=("需要在安全目录下新建一个文件夹时",),
            risk_level="low", risk_categories=("save_write",), timeout_sec=30.0,
            verify=_verify_mkdir, recordable=True, replayable=True, parameterizable=True,
            fn=_fn_mkdir, idempotent=True, param_hints={"path": "要创建的目录路径"},
        ),
    ]
