"""Phase 3 flow storage, version history, run statistics, bundle I/O and explicit schedules.

Pure local persistence under a single flows root directory. Stdlib + ``flow_protocol`` only.
Never accesses protected legacy automation directories (checked with pure string
path normalization before any I/O),
never touches the network, never executes schedules by itself, and never follows symlinks.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
import uuid
from typing import Any, Callable

import flow_protocol
from flow_protocol import (  # noqa: F401  (re-exported per store contract)
    FlowProtocolError,
    compute_revision,
    finalize_revision,
    flow_diff,
    iter_nodes,
    list_input_params,
    new_flow_doc,
    validate_flow,
    validate_params,
)


BUNDLE_FORMAT = "ds-flow-bundle/1"
MAX_RUNS_KEPT = 500
MAX_IMPORT_BYTES = 4 * 1024 * 1024
SENSITIVE_PLACEHOLDER = "[敏感·已省略]"
SCHEDULE_SENSITIVE_MESSAGE = "定时执行不保存敏感参数（密码/凭据），请先在流程中移除此类步骤或改用手动运行"
NOT_RUNNABLE_SCHEDULE_MESSAGE = "流程当前不可回放（存在未解除的阻塞问题），不能启用定时执行"

_FLOW_ID_RE = re.compile(r"^flow_[a-z0-9]{4,32}$")
_RUN_ID_RE = re.compile(r"^run_[a-z0-9]{4,32}$")
_HHMM_RE = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
_VERSION_FILE_RE = re.compile(r"^v(\d+)\.json$")

# Meta fields stored in meta.json and overlaid onto program docs on read.
# All seven keys below are listed in flow_protocol REVISION_EXCLUDE_KEYS, so overlaying
# them never changes compute_revision(doc).
OVERLAY_META_KEYS = ("title", "description", "category", "tags", "favorite", "triggers", "archived")
# Mutable library meta excluded from the program snapshot on disk. ``is_tool`` is kept in
# program documents because it is NOT in REVISION_EXCLUDE_KEYS (and mirrored into meta.json).
PROGRAM_EXCLUDE_KEYS = frozenset({
    "title", "description", "category", "tags", "favorite", "triggers", "archived", "stats",
})
VOLATILE_COMPARE_KEYS = frozenset({
    "version", "parent_revision", "revision", "change_note", "update_source",
    "updated_at", "created_at", "blocking_issues", "runnable",
})
SENSITIVE_KEY_TOKENS = ("password", "passwd", "secret", "token", "api_key", "apikey", "credential")
RESERVED_TRIGGERS = frozenset({
    "停止", "急停", "取消", "取消任务", "暂停", "继续", "退出", "保存脚本",
    "把刚才的操作保存下来", "脚本库", "设置", "打开设置", "刷新",
})
_TRIGGER_STRIP_CHARS = "，。！？,.!?、：:；; \t\r\n　"
_FINISHED_FORMAL_STATUSES = ("done", "error", "cancelled")
_RUN_PROGRESS_FIELDS = ("status", "executed", "verified_count", "debug_state")


class FlowStoreError(Exception):
    pass


class _MetaError(Exception):
    def __init__(self, error_code: str, message: str, extra: dict | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.extra = dict(extra or {})

    def to_dict(self) -> dict:
        return {"ok": False, "error_code": self.error_code, "error": self.message, **copy.deepcopy(self.extra)}


def _normalize_trigger(text: Any) -> str:
    s = str(text if text is not None else "")
    return s.strip().strip(_TRIGGER_STRIP_CHARS).strip()


def _is_sensitive_key(key: Any) -> bool:
    kl = str(key).lower()
    return any(tok in kl for tok in SENSITIVE_KEY_TOKENS)


def _forbidden_path(p: Any) -> bool:
    """Pure string/normalization check — never lists, stats, resolves or opens the target."""
    if p is None:
        return False
    try:
        raw = os.fspath(p)
    except TypeError:
        raw = str(p)
    if not isinstance(raw, str) or not raw:
        return False
    try:
        norm = os.path.normcase(os.path.normpath(os.path.abspath(raw)))
    except (OSError, ValueError):
        return True
    parts = [part.lower() for part in re.split(r"[\\/]+", norm) if part]
    if any(part == "legacyautomation" for part in parts):
        return True
    forbidden_root = os.path.normcase(os.path.normpath("D:\\LegacyAutomation"))
    return norm == forbidden_root or norm.startswith(forbidden_root + os.sep)


def _canonical_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")


def _bundle_hash(bundle_without_hash: dict) -> str:
    return hashlib.sha256(_canonical_json_bytes(bundle_without_hash)).hexdigest()


def _write_json(path: Path | str, obj: Any) -> None:
    """Atomic UTF-8 JSON write in the same directory with fsync + os.replace."""
    p = Path(path)
    if p.is_symlink():
        raise FlowStoreError("拒绝写入符号链接文件")
    parent = p.parent
    if parent.is_symlink():
        raise FlowStoreError("拒绝写入符号链接目录")
    try:
        parent.mkdir(parents=True, exist_ok=True)
        tmp = parent / f".{os.getpid()}.{uuid.uuid4().hex[:10]}.tmp"
    except OSError as exc:
        raise FlowStoreError(f"准备写入文件失败: {type(exc).__name__}") from exc
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    except Exception as exc:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(exc, FlowStoreError):
            raise
        raise FlowStoreError(f"原子写入文件失败: {type(exc).__name__}") from exc


def _read_json_strict(path: Path) -> Any:
    if path.is_symlink():
        raise FlowStoreError("拒绝读取符号链接文件")
    try:
        raw = path.read_text(encoding="utf-8")
        return json.loads(raw)
    except FlowStoreError:
        raise
    except Exception as exc:
        raise FlowStoreError(f"流程文件损坏或不可读取: {type(exc).__name__}") from exc


def _sanitize_suggestion_value(value: Any, *, _key: str = "", _depth: int = 0) -> Any:
    """Heal suggestion scrubber: strings<=2000 (template_b64<=60000), lists<=50, redact secrets."""
    if _depth > 24:
        return None
    if isinstance(value, dict):
        out = {}
        for k, v in list(value.items())[:100]:
            key = str(k)[:128]
            if _is_sensitive_key(key):
                out[key] = SENSITIVE_PLACEHOLDER
            else:
                out[key] = _sanitize_suggestion_value(v, _key=key, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_suggestion_value(v, _depth=_depth + 1) for v in list(value)[:50]]
    if isinstance(value, str):
        limit = 60000 if _key == "template_b64" else 2000
        return value[:limit]
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else str(value)
    try:
        return str(value)[:2000]
    except Exception:
        return ""


def _valid_hhmm(value: Any) -> bool:
    return isinstance(value, str) and _HHMM_RE.fullmatch(value) is not None


def _safe_int(value: Any, default: int = 0) -> int:
    if type(value) is int:
        return value
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        f = float(value)
        return f if f == f and abs(f) != float("inf") else default
    except (TypeError, ValueError, OverflowError):
        return default


def _next_run_ts(rec: dict, now_ts: float) -> float | None:
    """Pure local-time schedule calculation; strictly > now_ts when enabled."""
    if not rec.get("enabled"):
        return None
    now_f = float(now_ts)
    kind = rec.get("kind")
    if kind == "interval":
        mins = int(rec.get("interval_min") or 5)
        return now_f + mins * 60.0
    hhmm = str(rec.get("time_of_day") or "00:00")
    try:
        hh_s, mm_s = hhmm.split(":", 1)
        hh, mm = int(hh_s), int(mm_s)
    except (ValueError, TypeError):
        hh, mm = 0, 0
    base_dt = datetime.datetime.fromtimestamp(now_f)
    midnight = datetime.datetime(base_dt.year, base_dt.month, base_dt.day, hh, mm)
    if kind == "daily":
        cand = midnight
        for _ in range(3):
            if cand.timestamp() > now_f:
                return cand.timestamp()
            cand = cand + datetime.timedelta(days=1)
        return (midnight + datetime.timedelta(days=2)).timestamp()
    if kind == "weekly":
        weekdays = set(rec.get("weekdays") or [])
        for offset in range(15):
            cand = midnight + datetime.timedelta(days=offset)
            if cand.weekday() in weekdays and cand.timestamp() > now_f:
                return cand.timestamp()
        return (midnight + datetime.timedelta(days=7)).timestamp()
    return None


def _sanitize_json(value: Any, max_str: int = 2000, max_items: int = 50, _depth: int = 0) -> Any:
    """JSON-safe deep copy: redact sensitive keys, bound strings/collections/depth."""
    if _depth > 24:
        return None
    if isinstance(value, dict):
        out = {}
        items = list(value.items())[:max_items]
        for k, v in items:
            key = str(k)[:128]
            if _is_sensitive_key(key):
                out[key] = SENSITIVE_PLACEHOLDER
            else:
                out[key] = _sanitize_json(v, max_str, max_items, _depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(v, max_str, max_items, _depth + 1) for v in list(value)[:max_items]]
    if isinstance(value, str):
        return value[:max_str]
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else str(value)
    try:
        return str(value)[:max_str]
    except Exception:
        return ""


class FlowStore:
    """Local flow library rooted directly at ``root_dir`` (never creates nested ``flows/``)."""

    MAX_RUNS_KEPT = MAX_RUNS_KEPT

    def __init__(self, root_dir, *, data_dir=None):
        self.lock = threading.RLock()
        if root_dir is None:
            base = Path(data_dir or os.environ.get("DICTASCRIPT_DATA") or (Path.home() / ".dictascript"))
            root_path = base / "flows"
        else:
            root_path = Path(root_dir)
        if _forbidden_path(root_path):
            raise FlowStoreError("流程根目录不能位于受保护目录中")
        self.root = root_path.resolve()
        if _forbidden_path(self.root):
            raise FlowStoreError("流程根目录不能位于受保护目录中")
        if self.root.is_symlink():
            raise FlowStoreError("流程根目录不能是符号链接")
        self.root.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Low-level path / IO helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _forbidden_path(p) -> bool:
        return _forbidden_path(p)

    def _write_json(self, path, obj) -> None:
        _write_json(path, obj)

    @staticmethod
    def _validate_flow_id(flow_id) -> str:
        if not isinstance(flow_id, str) or not _FLOW_ID_RE.fullmatch(flow_id):
            raise ValueError("非法流程 ID")
        return flow_id

    @staticmethod
    def _validate_run_id(run_id) -> str:
        if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
            raise ValueError("非法运行 ID")
        return run_id

    def _flow_folder(self, flow_id: str, *, must_exist: bool = False) -> Path:
        self._validate_flow_id(flow_id)
        folder = self.root / flow_id
        if folder.is_symlink():
            raise FlowStoreError("流程目录不能是符号链接")
        if folder.exists():
            if not folder.is_dir() or folder.resolve().parent != self.root:
                raise FlowStoreError("非法流程目录位置")
        elif must_exist:
            raise FlowStoreError("流程目录不存在")
        return folder

    def _load_program(self, flow_id: str, version: int | None = None) -> dict:
        """Read flow.json or versions/v{version}.json and enforce revision hash integrity."""
        folder = self._flow_folder(flow_id, must_exist=True)
        if version is None:
            path = folder / "flow.json"
            expected_version = None
        else:
            vnum = _safe_int(version, -1)
            if vnum < 1:
                raise FlowStoreError("非法历史版本号")
            path = folder / "versions" / f"v{vnum}.json"
            expected_version = vnum
        if not path.exists() and not path.is_symlink():
            raise FlowStoreError("流程版本文件不存在")
        doc = _read_json_strict(path)
        if not isinstance(doc, dict):
            raise FlowStoreError("流程文档格式损坏")
        if doc.get("flow_id") != flow_id:
            raise FlowStoreError("流程文件 flow_id 与所在目录不一致")
        if expected_version is not None and (type(doc.get("version")) is not int or doc.get("version") != expected_version):
            raise FlowStoreError("版本文件版本号与文件名不一致")
        rev = doc.get("revision")
        if not isinstance(rev, str) or not rev or compute_revision(doc) != rev:
            raise FlowStoreError("脚本内容哈希不匹配，文件可能被外部篡改，已拒绝加载")
        return doc

    def _load_meta(self, flow_id: str, *, required: bool = True) -> dict | None:
        folder = self._flow_folder(flow_id)
        path = folder / "meta.json"
        if not path.exists() and not path.is_symlink():
            if required:
                raise FlowStoreError("流程元数据文件缺失")
            return None
        meta = _read_json_strict(path)
        if not isinstance(meta, dict):
            raise FlowStoreError("meta.json 内容损坏")
        return meta

    @staticmethod
    def _program_only(flow: dict) -> dict:
        if not isinstance(flow, dict):
            raise FlowStoreError("流程文档必须是字典")
        prog = {k: copy.deepcopy(v) for k, v in flow.items() if k not in PROGRAM_EXCLUDE_KEYS}
        prog["is_tool"] = bool(prog.get("is_tool", False))
        return prog

    @staticmethod
    def _zero_stats() -> dict:
        return {
            "runs": 0, "success_runs": 0, "verified_runs": 0, "failed_runs": 0,
            "debug_runs": 0, "dry_runs": 0, "cancelled_runs": 0,
            "success_rate": None, "last_run_at": None, "last_ok": None, "last_error_code": "",
        }

    @staticmethod
    def _clean_tags(value: Any, *, strict: bool = False) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            if strict:
                raise _MetaError("E_INVALID_META", "标签 tags 必须是字符串列表")
            return []
        out: list[str] = []
        for item in value:
            if not isinstance(item, str):
                if strict:
                    raise _MetaError("E_INVALID_META", "每个标签必须是字符串")
                continue
            t = item.strip()
            if not t or len(t) > 24:
                if strict:
                    raise _MetaError("E_INVALID_META", "每个标签长度须为 1..24 个字符")
                continue
            if t not in out:
                out.append(t)
        if len(out) > 20:
            if strict:
                raise _MetaError("E_INVALID_META", "标签数量不能超过 20 个")
            out = out[:20]
        return out

    @staticmethod
    def _normalize_trigger(text: Any) -> str:
        return _normalize_trigger(text)

    def _all_existing_triggers(self, *, exclude_flow_id: str | None = None) -> list[tuple[str, str, str]]:
        """Return [(normalized_trigger, flow_id, title)] from other flows' meta.json."""
        out: list[tuple[str, str, str]] = []
        try:
            entries = sorted(self.root.iterdir(), key=lambda p: p.name)
        except OSError:
            return out
        for entry in entries:
            if not _FLOW_ID_RE.fullmatch(entry.name) or entry.name == exclude_flow_id:
                continue
            try:
                if not entry.is_dir() or entry.is_symlink():
                    continue
                meta_path = entry / "meta.json"
                if meta_path.is_symlink() or not meta_path.is_file():
                    continue
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    continue
                title = str(meta.get("title") or entry.name)
                for trig in meta.get("triggers") or []:
                    nt = _normalize_trigger(trig)
                    if nt:
                        out.append((nt, entry.name, title))
            except Exception:
                continue
        return out

    def _validate_triggers(self, triggers, *, exclude_flow_id: str | None = None) -> list[str]:
        if triggers is None:
            return []
        if not isinstance(triggers, list):
            raise _MetaError("E_INVALID_META", "触发词 triggers 必须是字符串列表")
        reserved_norm = {_normalize_trigger(r) for r in RESERVED_TRIGGERS}
        normalized: list[str] = []
        for item in triggers:
            if not isinstance(item, str):
                raise _MetaError("E_INVALID_META", "每个触发词必须是字符串")
            nt = _normalize_trigger(item)
            if not (2 <= len(nt) <= 30):
                raise _MetaError("E_INVALID_META", f"触发词「{nt}」长度须为 2..30 个字符")
            if nt not in normalized:
                normalized.append(nt)
        if len(normalized) > 10:
            raise _MetaError("E_INVALID_META", "触发词数量不能超过 10 个")
        for nt in normalized:
            if nt in reserved_norm:
                raise _MetaError("E_TRIGGER_RESERVED", f"触发词「{nt}」是系统保留指令，请使用其它触发词")
        existing = self._all_existing_triggers(exclude_flow_id=exclude_flow_id)
        if existing:
            lookup = {}
            for nt, fid, ftitle in existing:
                lookup.setdefault(nt, (fid, ftitle))
            for nt in normalized:
                hit = lookup.get(nt)
                if hit is not None:
                    raise _MetaError(
                        "E_TRIGGER_CONFLICT",
                        f"触发词「{nt}」已被流程「{hit[1]}」绑定",
                        {"conflict_flow_id": hit[0], "conflict_title": hit[1]},
                    )
        return normalized

    def _build_meta(self, flow: dict, *, triggers: list[str], now: float | None = None) -> dict:
        now_ts = time.time() if now is None else float(now)
        cat = str(flow.get("category") or "未分类").strip()
        if not cat or len(cat) > 40 or "/" in cat or "\\" in cat or any(ord(c) < 32 for c in cat):
            cat = "未分类"
        title = str(flow.get("title") or "未命名流程").strip()[:80] or "未命名流程"
        return {
            "flow_id": flow["flow_id"],
            "title": title,
            "description": str(flow.get("description") or "")[:500],
            "category": cat,
            "tags": self._clean_tags(flow.get("tags"), strict=False),
            "favorite": bool(flow.get("favorite", False)),
            "triggers": list(triggers),
            "archived": bool(flow.get("archived", False)),
            "is_tool": bool(flow.get("is_tool", False)),
            "created_at": _safe_float(flow.get("created_at"), now_ts),
            "updated_at": _safe_float(flow.get("updated_at"), now_ts),
            "stats": self._zero_stats(),
        }

    @staticmethod
    def _validation_view(prog: dict, meta: dict) -> dict:
        view = copy.deepcopy(prog)
        for k in OVERLAY_META_KEYS:
            if k in meta:
                view[k] = copy.deepcopy(meta[k])
        if "title" not in view or not view.get("title"):
            view["title"] = str(meta.get("title") or prog.get("flow_id") or "未命名流程")
        return view

    def _core_signature(self, doc: dict) -> str:
        prog = self._program_only(doc)
        core = {k: v for k, v in prog.items() if k not in VOLATILE_COMPARE_KEYS}
        return hashlib.sha256(_canonical_json_bytes(core)).hexdigest()

    def _prepare_version_doc(
        self, candidate: dict, meta_for_validation: dict, *, flow_id: str, version: int,
        parent_revision: str | None, change_note: str, update_source: str,
        registry=None, now: float | None = None,
    ) -> tuple[dict | None, dict]:
        now_ts = time.time() if now is None else float(now)
        prog = self._program_only(candidate)
        prog["flow_id"] = flow_id
        prog["version"] = int(version)
        prog["parent_revision"] = parent_revision
        prog["change_note"] = str(change_note or "")[:200] or "初始保存"
        prog["update_source"] = str(update_source or prog.get("update_source") or "create")[:40]
        prog["updated_at"] = now_ts
        if prog.get("created_at") is None:
            prog["created_at"] = now_ts
        vdoc = self._validation_view(prog, meta_for_validation)
        report = validate_flow(vdoc, registry=registry)
        if report.get("errors"):
            return None, report
        prog["blocking_issues"] = [str(x) for x in (report.get("blocking_issues") or [])]
        prog["runnable"] = bool(report.get("runnable", False))
        finalize_revision(prog)
        return prog, report

    # ------------------------------------------------------------------
    # Save / load / versions / meta
    # ------------------------------------------------------------------
    def save_new(
        self, flow: dict, *, registry=None, versions_on_import: list[dict] | None = None,
        on_conflict: str = "new_id",
    ) -> dict:
        with self.lock:
            if not isinstance(flow, dict):
                return {"ok": False, "error_code": "E_FLOW_INVALID", "error": "流程结构校验失败",
                        "errors": ["流程必须是 JSON 对象"], "runnable": False}
            meta_overlay = {
                "title": flow.get("title"), "description": flow.get("description"),
                "category": flow.get("category") or "未分类", "tags": flow.get("tags") or [],
                "favorite": bool(flow.get("favorite", False)), "triggers": [], "archived": False,
            }
            requested_id = flow.get("flow_id")
            valid_req = isinstance(requested_id, str) and _FLOW_ID_RE.fullmatch(requested_id) is not None
            exists_req = False
            if valid_req:
                folder_req = self.root / requested_id
                exists_req = folder_req.exists() or folder_req.is_symlink()
            if exists_req and on_conflict == "error":
                return {"ok": False, "error_code": "E_FLOW_EXISTS", "error": "同名流程 ID 已存在，拒绝覆盖"}

            new_id = requested_id if (valid_req and not exists_req) else ""
            if not new_id:
                while True:
                    candidate_id = "flow_" + uuid.uuid4().hex[:12]
                    if not (self.root / candidate_id).exists() and not (self.root / candidate_id).is_symlink():
                        new_id = candidate_id
                        break

            # Validate structure using the resolved new flow_id (missing/invalid incoming
            # flow_id gets fresh ID per contract; structural errors still block all writes).
            cur_prog_view = self._program_only(flow)
            cur_prog_view["flow_id"] = new_id
            cur_view = self._validation_view(cur_prog_view, meta_overlay)
            cur_report = validate_flow(cur_view, registry=registry)
            if cur_report.get("errors"):
                return {
                    "ok": False, "error_code": "E_FLOW_INVALID", "error": "流程结构校验失败",
                    "errors": list(cur_report.get("errors") or []), "runnable": False,
                }

            try:
                clean_triggers = self._validate_triggers(flow.get("triggers") or [], exclude_flow_id=None)
            except _MetaError as exc:
                return exc.to_dict()

            try:
                folder = self._flow_folder(new_id)
                if _forbidden_path(folder):
                    raise FlowStoreError("流程目录位于受保护路径")
            except (ValueError, FlowStoreError) as exc:
                return {"ok": False, "error_code": "E_STORE_PATH", "error": str(exc)}

            now_ts = time.time()
            extra_warnings: list[str] = []
            prepared: list[dict] = []

            if versions_on_import is not None:
                raw_items = [copy.deepcopy(v) for v in versions_on_import if isinstance(v, dict)]
                raw_items.sort(key=lambda v: _safe_int(v.get("version"), 0))
                valid_items: list[tuple[int, dict]] = []
                for item in raw_items:
                    orig_v = _safe_int(item.get("version"), 0)
                    prog_item = self._program_only(item)
                    prog_item["flow_id"] = new_id
                    iv = self._validation_view(prog_item, meta_overlay)
                    rep_i = validate_flow(iv, registry=registry)
                    if rep_i.get("errors"):
                        extra_warnings.append(f"已跳过结构不合法的历史版本 v{orig_v}（不计入导入历史）")
                        continue
                    valid_items.append((orig_v, item))
                # Ensure last historical entry corresponds to current flow program content.
                cur_sig = self._core_signature(cur_prog_view)
                if not valid_items:
                    valid_items.append((_safe_int(flow.get("version"), 1), flow))
                else:
                    last_orig_v, last_item = valid_items[-1]
                    last_prog = self._program_only(last_item)
                    last_prog["flow_id"] = new_id
                    if self._core_signature(last_prog) != cur_sig:
                        valid_items.append((_safe_int(flow.get("version"), 1), flow))
                for idx, (orig_v, item) in enumerate(valid_items, start=1):
                    note = item.get("change_note") or (f"导入自历史 v{orig_v}" if orig_v else f"导入自历史第 {idx} 版")
                    if idx == len(valid_items) and cur_sig == self._core_signature(item):
                        note = item.get("change_note") or note
                    prog_doc, report = self._prepare_version_doc(
                        item, meta_overlay, flow_id=new_id, version=idx,
                        parent_revision=None if idx == 1 else prepared[-1]["revision"],
                        change_note=str(note), update_source=str(item.get("update_source") or "import"),
                        registry=registry, now=_safe_float(item.get("updated_at"), now_ts),
                    )
                    if prog_doc is None:
                        # Current flow already passed validation above; only reachable if
                        # the appended current item used divergent program fields.
                        return {
                            "ok": False, "error_code": "E_FLOW_INVALID", "error": "流程结构校验失败",
                            "errors": list(report.get("errors") or []), "runnable": False,
                        }
                    if idx == 1:
                        created = _safe_float(flow.get("created_at"), now_ts)
                        prog_doc["created_at"] = created
                        finalize_revision(prog_doc)
                    prepared.append(prog_doc)
            else:
                note = str(flow.get("change_note") or "初始保存")[:200] or "初始保存"
                prog_doc, report = self._prepare_version_doc(
                    flow, meta_overlay, flow_id=new_id, version=1, parent_revision=None,
                    change_note=note, update_source=str(flow.get("update_source") or "create"),
                    registry=registry, now=_safe_float(flow.get("updated_at"), now_ts),
                )
                if prog_doc is None:
                    return {
                        "ok": False, "error_code": "E_FLOW_INVALID", "error": "流程结构校验失败",
                        "errors": list(report.get("errors") or []), "runnable": False,
                    }
                prog_doc["created_at"] = _safe_float(flow.get("created_at"), now_ts)
                finalize_revision(prog_doc)
                prepared.append(prog_doc)

            last_prog = prepared[-1]
            meta_flow_view = dict(flow)
            meta_flow_view["flow_id"] = new_id
            meta_flow_view["is_tool"] = last_prog["is_tool"]
            meta = self._build_meta(meta_flow_view, triggers=clean_triggers, now=now_ts)
            meta["created_at"] = prepared[0].get("created_at", now_ts)
            meta["updated_at"] = last_prog.get("updated_at", now_ts)

            try:
                folder.mkdir(parents=True, exist_ok=False)
                (folder / "versions").mkdir(parents=True, exist_ok=False)
                (folder / "runs").mkdir(parents=True, exist_ok=False)
                for prog_doc in prepared:
                    _write_json(folder / "versions" / f"v{prog_doc['version']}.json", prog_doc)
                _write_json(folder / "flow.json", last_prog)
                _write_json(folder / "meta.json", meta)
            except Exception as exc:
                try:
                    if folder.exists() and not folder.is_symlink() and folder.resolve().parent == self.root:
                        shutil.rmtree(folder, ignore_errors=True)
                except Exception:
                    pass
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": f"保存流程失败: {exc}"}

            return {
                "ok": True,
                "flow_id": new_id,
                "version": last_prog["version"],
                "revision": last_prog["revision"],
                "title": meta["title"],
                "runnable": bool(last_prog.get("runnable", False)),
                "blocking_issues": list(last_prog.get("blocking_issues") or []),
                "warnings": list(cur_report.get("warnings") or []) + extra_warnings,
            }

    def get(self, flow_id: str, version: int | None = None) -> dict | None:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if version is None:
                target = folder / "flow.json"
            else:
                vnum = _safe_int(version, -1)
                if vnum < 1:
                    return None
                target = folder / "versions" / f"v{vnum}.json"
            if target.is_symlink():
                raise FlowStoreError("拒绝读取符号链接流程文件")
            if not target.exists():
                return None
            if not folder.is_dir() or folder.resolve().parent != self.root:
                return None
            prog = self._load_program(flow_id, version)
            meta = self._load_meta(flow_id, required=False)
            out = copy.deepcopy(prog)
            if meta:
                for k in OVERLAY_META_KEYS:
                    if k in meta:
                        out[k] = copy.deepcopy(meta[k])
            else:
                out.setdefault("title", flow_id)
            # ``is_tool`` belongs to the revision-covered program doc; meta mirrors it.
            out["is_tool"] = bool(prog.get("is_tool", False))
            return out

    def list_versions(self, flow_id: str) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.is_dir():
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            current = self._load_program(flow_id, None)
            versions_dir = folder / "versions"
            vnums: list[int] = []
            if versions_dir.is_dir() and not versions_dir.is_symlink():
                for entry in versions_dir.iterdir():
                    m = _VERSION_FILE_RE.fullmatch(entry.name)
                    if m and not entry.is_symlink():
                        vnums.append(int(m.group(1)))
            items = []
            for vn in sorted(set(vnums), reverse=True):
                doc = self._load_program(flow_id, vn)
                items.append({
                    "version": doc["version"],
                    "revision": doc["revision"],
                    "change_note": str(doc.get("change_note") or ""),
                    "update_source": str(doc.get("update_source") or ""),
                    "updated_at": doc.get("updated_at"),
                    "runnable": bool(doc.get("runnable", False)),
                })
            return {
                "ok": True, "flow_id": flow_id,
                "current_version": int(current.get("version", 1)),
                "versions": items,
            }

    def save_version(
        self, flow_id: str, candidate, *, change_note: str = "", source: str = "edit",
        registry=None,
    ) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not (folder / "flow.json").exists():
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            current = self._load_program(flow_id)
            meta = self._load_meta(flow_id)
            current_full = self.get(flow_id)
            if current_full is None:
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}

            if callable(candidate):
                work = copy.deepcopy(current_full)
                produced = candidate(work)
                cand = work if produced is None else produced
            elif isinstance(candidate, dict):
                cand = copy.deepcopy(candidate)
            else:
                return {"ok": False, "error_code": "E_FLOW_INVALID", "error": "候选流程必须是字典或可调用函数",
                        "errors": ["candidate 类型不合法"]}
            if not isinstance(cand, dict):
                return {"ok": False, "error_code": "E_FLOW_INVALID", "error": "候选流程必须是字典",
                        "errors": ["候选流程不是 JSON 对象"]}

            prog = self._program_only(cand)
            prog["flow_id"] = flow_id
            prog["version"] = int(current.get("version", 1)) + 1
            prog["parent_revision"] = current.get("revision")
            prog["change_note"] = str(change_note or "").strip()[:200] or "更新流程"
            prog["update_source"] = str(source or "edit")[:40]
            prog["updated_at"] = time.time()
            if current.get("created_at") is not None:
                prog["created_at"] = current["created_at"]
            if current.get("created_from"):
                prog["created_from"] = current["created_from"]

            vdoc = self._validation_view(prog, meta)
            report = validate_flow(vdoc, registry=registry)
            if report.get("errors"):
                return {
                    "ok": False, "error_code": "E_FLOW_INVALID", "error": "流程结构校验失败",
                    "errors": list(report.get("errors") or []),
                }
            prog["blocking_issues"] = [str(x) for x in (report.get("blocking_issues") or [])]
            prog["runnable"] = bool(report.get("runnable", False))
            finalize_revision(prog)

            vpath = folder / "versions" / f"v{prog['version']}.json"
            if vpath.exists() or vpath.is_symlink():
                return {"ok": False, "error_code": "E_VERSION_CONFLICT", "error": "目标版本快照已存在，拒绝覆盖历史版本"}
            try:
                _write_json(vpath, prog)
                _write_json(folder / "flow.json", prog)
                meta["updated_at"] = prog["updated_at"]
                meta["is_tool"] = bool(prog.get("is_tool", False))
                _write_json(folder / "meta.json", meta)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            return {
                "ok": True, "flow_id": flow_id, "version": prog["version"], "revision": prog["revision"],
                "runnable": bool(prog.get("runnable", False)),
                "blocking_issues": list(prog.get("blocking_issues") or []),
                "warnings": list(report.get("warnings") or []),
            }

    def rollback_to_version(self, flow_id: str, version: int, *, registry=None) -> dict:
        with self.lock:
            self._validate_flow_id(flow_id)
            vnum = _safe_int(version, -1)
            if vnum < 1:
                return {"ok": False, "error_code": "E_VERSION_NOT_FOUND", "error": f"历史版本 v{version} 不存在"}
            folder = self._flow_folder(flow_id)
            vpath = folder / "versions" / f"v{vnum}.json"
            if not vpath.exists():
                return {"ok": False, "error_code": "E_VERSION_NOT_FOUND", "error": f"历史版本 v{vnum} 不存在"}
            snap = self._load_program(flow_id, vnum)
            res = self.save_version(
                flow_id, copy.deepcopy(snap),
                change_note=f"回滚到历史版本 v{vnum}", source="rollback", registry=registry,
            )
            if res.get("ok"):
                res["rolled_back_from_version"] = vnum
            return res

    def diff_versions(self, flow_id: str, from_version: int, to_version: int) -> dict:
        with self.lock:
            self._validate_flow_id(flow_id)
            fv, tv = _safe_int(from_version, -1), _safe_int(to_version, -1)
            folder = self._flow_folder(flow_id)
            if fv < 1 or not (folder / "versions" / f"v{fv}.json").is_file():
                return {"ok": False, "error_code": "E_VERSION_NOT_FOUND", "error": f"历史版本 v{from_version} 不存在"}
            if tv < 1 or not (folder / "versions" / f"v{tv}.json").is_file():
                return {"ok": False, "error_code": "E_VERSION_NOT_FOUND", "error": f"历史版本 v{to_version} 不存在"}
            old_doc = self._load_program(flow_id, fv)
            new_doc = self._load_program(flow_id, tv)
            diff = flow_protocol.flow_diff(old_doc, new_doc)
            return {"ok": True, "diff": diff}

    def update_meta(
        self, flow_id: str, *, title=None, description=None, favorite=None, category=None,
        tags=None, triggers=None, archived=None, is_tool=None,
    ) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.is_dir() or not (folder / "meta.json").exists():
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            try:
                meta = self._load_meta(flow_id)
                prog = self._load_program(flow_id)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_FLOW_TAMPERED", "error": str(exc)}

            # is_tool is part of the revision-covered program document. Route changes
            # through save_version so program, meta and revision stay consistent.
            if is_tool is not None:
                if type(is_tool) is not bool:
                    return {"ok": False, "error_code": "E_INVALID_META", "error": "is_tool 必须是布尔值"}
                if is_tool != bool(prog.get("is_tool", False)):
                    cand = self.get(flow_id) or dict(prog)
                    cand["is_tool"] = is_tool
                    sv = self.save_version(flow_id, cand, change_note="更新工具属性标记", source="meta")
                    if not sv.get("ok"):
                        return sv
                    meta = self._load_meta(flow_id)
                    prog = self._load_program(flow_id)

            try:
                if title is not None:
                    if not isinstance(title, str) or not (1 <= len(title.strip()) <= 80):
                        raise _MetaError("E_INVALID_META", "标题长度须为 1..80 个字符")
                    meta["title"] = title.strip()
                if description is not None:
                    if not isinstance(description, str) or len(description) > 500:
                        raise _MetaError("E_INVALID_META", "描述长度不能超过 500 字符")
                    meta["description"] = description
                if favorite is not None:
                    if type(favorite) is not bool:
                        raise _MetaError("E_INVALID_META", "favorite 必须是布尔值")
                    meta["favorite"] = favorite
                if archived is not None:
                    if type(archived) is not bool:
                        raise _MetaError("E_INVALID_META", "archived 必须是布尔值")
                    meta["archived"] = archived
                if category is not None:
                    if not isinstance(category, str):
                        raise _MetaError("E_INVALID_META", "category 必须是字符串")
                    s = category.strip()
                    if s == "":
                        s = "未分类"
                    if len(s) > 40 or "/" in s or "\\" in s or any(ord(c) < 32 for c in s):
                        raise _MetaError("E_INVALID_META", "分类名长度须为 1..40 且不能包含斜杠或控制字符")
                    meta["category"] = s
                if tags is not None:
                    meta["tags"] = self._clean_tags(tags, strict=True)
                if triggers is not None:
                    meta["triggers"] = self._validate_triggers(triggers, exclude_flow_id=flow_id)
            except _MetaError as exc:
                return exc.to_dict()

            meta["is_tool"] = bool(prog.get("is_tool", False))
            meta["updated_at"] = time.time()
            try:
                _write_json(folder / "meta.json", meta)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            return {"ok": True, "meta": copy.deepcopy(meta)}

    def revalidate(self, flow_id: str, registry=None) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.is_dir() or not (folder / "flow.json").exists():
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            prog = self._load_program(flow_id)
            meta = self._load_meta(flow_id, required=False) or {"title": flow_id}
            report = validate_flow(self._validation_view(prog, meta), registry=registry)
            new_blocking = [str(x) for x in (report.get("blocking_issues") or [])]
            new_runnable = bool(report.get("runnable", False))
            updated = copy.deepcopy(prog)
            updated["blocking_issues"] = new_blocking
            updated["runnable"] = new_runnable
            finalize_revision(updated)
            if updated != prog:
                # Persist only validation-derived fields; keep flow.json and the current
                # version snapshot consistent and hash-valid. Version number unchanged.
                vnum = int(updated.get("version", 1))
                vpath = folder / "versions" / f"v{vnum}.json"
                try:
                    if vpath.is_file() and not vpath.is_symlink():
                        _write_json(vpath, updated)
                    _write_json(folder / "flow.json", updated)
                except FlowStoreError as exc:
                    return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc), "runnable": False}
            out = dict(report)
            out["ok"] = bool(report.get("ok", False))
            out["flow_id"] = flow_id
            out["version"] = updated["version"]
            out["revision"] = updated["revision"]
            out["revision_valid"] = True
            return out

    def delete(self, flow_id: str) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.exists() or not folder.is_dir():
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            if folder.is_symlink() or folder.resolve().parent != self.root:
                raise FlowStoreError("拒绝删除符号链接或越界目录")
            try:
                shutil.rmtree(folder)
            except OSError as exc:
                return {"ok": False, "error_code": "E_STORE_DELETE", "error": f"删除流程失败: {type(exc).__name__}"}
            return {"ok": True}

    # ------------------------------------------------------------------
    # Library listing
    # ------------------------------------------------------------------
    def _summary_for_broken(self, flow_id: str) -> dict:
        meta: dict = {}
        try:
            mp = self.root / flow_id / "meta.json"
            if mp.is_file() and not mp.is_symlink():
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta = loaded
        except Exception:
            meta = {}
        return {
            "ok_load": False, "load_error": "内容校验失败",
            "flow_id": flow_id, "title": str(meta.get("title") or flow_id),
            "description": str(meta.get("description") or ""),
            "category": str(meta.get("category") or "未分类"),
            "tags": list(meta.get("tags") or []) if isinstance(meta.get("tags"), list) else [],
            "favorite": bool(meta.get("favorite", False)),
            "triggers": [], "archived": bool(meta.get("archived", False)),
            "is_tool": bool(meta.get("is_tool", False)),
            "version": _safe_int(meta.get("current_version"), 0) or 0,
            "revision": "", "runnable": False,
            "blocking_issues": ["脚本文件校验失败，已拒绝加载"],
            "blocking_count": 1, "step_count": 0, "node_count": 0, "disabled_count": 0,
            "inputs": [], "inputs_count": 0, "stats": self._zero_stats(),
            "created_at": _safe_float(meta.get("created_at"), 0.0),
            "updated_at": _safe_float(meta.get("updated_at"), 0.0),
        }

    def list_flows(
        self, *, query: str = "", category: str | None = None,
        favorites_only: bool = False, include_archived: bool = False,
    ) -> dict:
        with self.lock:
            all_items: list[dict] = []
            try:
                entries = sorted(self.root.iterdir(), key=lambda p: p.name)
            except OSError:
                entries = []
            for entry in entries:
                if not _FLOW_ID_RE.fullmatch(entry.name):
                    continue
                try:
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                except OSError:
                    continue
                fid = entry.name
                try:
                    doc = self.get(fid)
                    if doc is None:
                        continue
                    meta = self._load_meta(fid, required=False) or {}
                    st = self.stats(fid)
                except Exception:
                    all_items.append(self._summary_for_broken(fid))
                    continue

                try:
                    nodes = [n for (n, _p, _pl, _i) in iter_nodes(doc) if isinstance(n, dict)]
                except Exception:
                    nodes = []
                try:
                    inputs = list_input_params(doc)
                except Exception:
                    inputs = []
                blocking = list(doc.get("blocking_issues") or [])
                cat = str(meta.get("category") or doc.get("category") or "未分类")
                all_items.append({
                    "ok_load": True,
                    "flow_id": fid,
                    "title": str(doc.get("title") or meta.get("title") or fid),
                    "description": str(doc.get("description") or ""),
                    "category": cat,
                    "tags": list(doc.get("tags") or []),
                    "favorite": bool(doc.get("favorite", False)),
                    "triggers": list(doc.get("triggers") or []),
                    "archived": bool(doc.get("archived", False)),
                    "is_tool": bool(doc.get("is_tool", False)),
                    "version": doc.get("version"),
                    "revision": doc.get("revision"),
                    "runnable": bool(doc.get("runnable", False)),
                    "blocking_issues": blocking,
                    "blocking_count": len(blocking),
                    "step_count": sum(1 for n in nodes if n.get("type") == "step"),
                    "node_count": len(nodes),
                    "disabled_count": sum(1 for n in nodes if n.get("enabled") is False),
                    "inputs": inputs,
                    "inputs_count": len(inputs),
                    "stats": st,
                    "created_at": _safe_float(meta.get("created_at"), 0.0),
                    "updated_at": _safe_float(meta.get("updated_at"), doc.get("updated_at") or 0.0),
                })

            non_archived = [s for s in all_items if not s["archived"]]
            categories = sorted({s["category"] for s in non_archived if s.get("category")} | {"未分类"})
            all_total = len(non_archived)
            pool = list(all_items) if include_archived else non_archived

            q = str(query or "").strip().lower()
            cat_filter = category if (category is not None and category not in ("", "全部")) else None

            def matches(s: dict) -> bool:
                if s.get("archived") and not include_archived:
                    return False
                if favorites_only and s.get("favorite") is not True:
                    return False
                if cat_filter is not None and s.get("category") != cat_filter:
                    return False
                if q:
                    hay: list[str] = [
                        str(s.get("title") or "").lower(),
                        str(s.get("description") or "").lower(),
                        str(s.get("category") or "").lower(),
                    ]
                    hay.extend(str(t).lower() for t in (s.get("tags") or []))
                    hay.extend(str(t).lower() for t in (s.get("triggers") or []))
                    for inp in s.get("inputs") or []:
                        if isinstance(inp, dict):
                            hay.append(str(inp.get("name") or "").lower())
                            hay.append(str(inp.get("label") or "").lower())
                    if not any(q in h for h in hay):
                        return False
                return True

            matching = [s for s in pool if matches(s)]
            matching.sort(key=lambda s: (
                0 if s.get("favorite") else 1,
                -_safe_float(s.get("updated_at"), 0.0),
                str(s.get("flow_id") or ""),
            ))
            return {
                "ok": True, "flows": matching, "categories": categories,
                "total": len(matching), "all_total": all_total,
            }

    # ------------------------------------------------------------------
    # Run history & statistics
    # ------------------------------------------------------------------
    def _runs_dir(self, flow_id: str) -> Path:
        return self._flow_folder(flow_id) / "runs"

    def _read_run_unlocked(self, flow_id: str, run_id: str) -> dict | None:
        try:
            self._validate_run_id(run_id)
            rdir = self._runs_dir(flow_id)
        except (ValueError, FlowStoreError):
            return None
        path = rdir / f"{run_id}.json"
        try:
            if path.is_symlink() or not path.is_file():
                return None
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _iter_run_records_unlocked(self, flow_id: str) -> list[dict]:
        try:
            rdir = self._runs_dir(flow_id)
        except (ValueError, FlowStoreError):
            return []
        if not rdir.is_dir() or rdir.is_symlink():
            return []
        out: list[dict] = []
        try:
            files = list(rdir.glob("run_*.json"))
        except OSError:
            return out
        for p in files:
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("run_id"):
                    out.append(data)
            except Exception:
                continue
        return out

    def _prune_runs_unlocked(self, flow_id: str, *, protect_run_id: str | None = None) -> None:
        try:
            rdir = self._runs_dir(flow_id)
        except (ValueError, FlowStoreError):
            return
        if not rdir.is_dir() or rdir.is_symlink():
            return
        max_kept = int(MAX_RUNS_KEPT)
        if max_kept < 1:
            max_kept = 1
        items: list[tuple[float, str, Path]] = []
        try:
            for p in rdir.glob("run_*.json"):
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    items.append((p.stat().st_mtime, p.name, p))
                except OSError:
                    continue
        except OSError:
            return
        if len(items) <= max_kept:
            return
        items.sort(key=lambda t: (t[0], t[1]))
        to_delete = len(items) - max_kept
        deleted = 0
        for _mt, _name, p in items:
            if deleted >= to_delete:
                break
            if protect_run_id and p.name == f"{protect_run_id}.json":
                continue
            try:
                p.unlink()
                deleted += 1
            except OSError:
                continue

    @staticmethod
    def _params_summary(inputs_schema: dict, params: dict | None) -> tuple[dict, set[str]]:
        props = (inputs_schema or {}).get("properties") or {}
        if not isinstance(props, dict):
            props = {}
        sensitive_names = {
            k for k, ps in props.items() if isinstance(ps, dict) and ps.get("sensitive") is True
        }
        clean_params = params if isinstance(params, dict) else {}
        # Collect sensitive secret strings (len>=3) to scrub them even if echoed inside
        # non-sensitive values — defense in depth so raw files never contain them.
        secret_literals: list[str] = []
        for k in sensitive_names:
            val = clean_params.get(k)
            if isinstance(val, str) and len(val) >= 3 and val not in secret_literals:
                secret_literals.append(val)

        def scrub_string(s: str, limit: int) -> str:
            text = s
            for sec in secret_literals:
                if sec in text:
                    text = text.replace(sec, SENSITIVE_PLACEHOLDER)
            return text[:limit]

        def conv(v: Any, depth: int = 0) -> Any:
            if depth > 12:
                return None
            if isinstance(v, dict):
                out = {}
                for kk, vv in list(v.items())[:30]:
                    key = str(kk)[:80]
                    out[key] = SENSITIVE_PLACEHOLDER if _is_sensitive_key(key) else conv(vv, depth + 1)
                return out
            if isinstance(v, (list, tuple)):
                return [conv(x, depth + 1) for x in list(v)[:30]]
            if isinstance(v, str):
                return scrub_string(v, 200)
            if v is None or type(v) in (bool, int):
                return v
            if isinstance(v, float):
                return v
            return scrub_string(str(v), 200)

        summary: dict = {}
        for k, v in clean_params.items():
            key = str(k)[:80]
            if k in sensitive_names or _is_sensitive_key(key):
                summary[key] = SENSITIVE_PLACEHOLDER
            else:
                summary[key] = conv(v)
        return _sanitize_json(summary, max_str=200, max_items=50), sensitive_names

    def start_run(
        self, flow_id, *, run_id=None, version=None, params=None, trigger="manual",
        debug=False, dry_run=False, flow_snapshot=None,
    ) -> dict:
        with self.lock:
            self._validate_flow_id(flow_id)
            if run_id is not None:
                try:
                    self._validate_run_id(run_id)
                except ValueError:
                    return {"ok": False, "error_code": "E_INVALID_RUN_ID", "error": "非法运行 ID"}
            try:
                flow = self.get(flow_id, version)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_FLOW_TAMPERED", "error": str(exc)}
            if flow is None:
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在或指定版本不存在"}
            if isinstance(flow_snapshot, dict):
                # Keep verified store identity/version/revision, allow caller snapshot only
                # when it matches the resolved flow revision.
                pass

            runs_dir = self._runs_dir(flow_id)
            runs_dir.mkdir(parents=True, exist_ok=True)
            while True:
                rid = run_id or ("run_" + uuid.uuid4().hex[:12])
                if not _RUN_ID_RE.fullmatch(rid) or (runs_dir / f"{rid}.json").exists():
                    run_id = None
                    continue
                run_id = rid
                break

            params_summary, _sensitive_names = self._params_summary(flow.get("inputs_schema") or {}, params)
            now = time.time()
            record = {
                "run_id": run_id, "flow_id": flow_id, "title": str(flow.get("title") or ""),
                "version": flow.get("version"), "revision": flow.get("revision"),
                "trigger": str(trigger or "manual")[:20],
                "debug": bool(debug), "dry_run": bool(dry_run),
                "status": "running", "ok": False, "verified": False, "cancelled": False,
                "started_at": now, "finished_at": None, "duration_ms": None,
                "params_summary": params_summary, "steps_log": [], "healing_events": [],
                "outputs": {}, "error_code": "", "error": "", "executed": 0, "verified_count": 0,
            }
            try:
                _write_json(runs_dir / f"{run_id}.json", record)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            self._prune_runs_unlocked(flow_id, protect_run_id=run_id)
            return {"ok": True, "run": copy.deepcopy(record)}

    def append_run_log(self, flow_id: str, run_id: str, entry: dict) -> None:
        with self.lock:
            rec = self._read_run_unlocked(flow_id, run_id)
            if rec is None:
                return
            try:
                clean = json.loads(json.dumps(_sanitize_json(entry, max_str=2000, max_items=50), ensure_ascii=False, default=str))
            except Exception:
                clean = {"note": "日志序列化失败已省略"}
            log = rec.get("steps_log")
            if not isinstance(log, list):
                log = []
            log.append(clean if isinstance(clean, dict) else {"value": clean})
            rec["steps_log"] = log[-5000:]
            try:
                _write_json(self._runs_dir(flow_id) / f"{run_id}.json", rec)
            except FlowStoreError:
                return

    def add_healing_event(self, flow_id: str, run_id: str, event: dict) -> None:
        with self.lock:
            rec = self._read_run_unlocked(flow_id, run_id)
            if rec is None:
                return
            clean = _sanitize_json(event, max_str=2000, max_items=50)
            events = rec.get("healing_events")
            if not isinstance(events, list):
                events = []
            events.append(clean if isinstance(clean, dict) else {"value": clean})
            rec["healing_events"] = events[-500:]
            try:
                _write_json(self._runs_dir(flow_id) / f"{run_id}.json", rec)
            except FlowStoreError:
                return

    def update_run_progress(self, flow_id: str, run_id: str, fields: dict) -> None:
        with self.lock:
            if not isinstance(fields, dict):
                return
            rec = self._read_run_unlocked(flow_id, run_id)
            if rec is None:
                return
            for key in _RUN_PROGRESS_FIELDS:
                if key not in fields:
                    continue
                val = fields[key]
                if key == "status":
                    rec[key] = str(val or "")[:30]
                elif key in ("executed", "verified_count"):
                    if type(val) is int:
                        rec[key] = val
                    elif isinstance(val, (int, float)) and not isinstance(val, bool):
                        rec[key] = int(val)
                else:
                    rec[key] = _sanitize_json(val, max_str=2000, max_items=50)
            try:
                _write_json(self._runs_dir(flow_id) / f"{run_id}.json", rec)
            except FlowStoreError:
                return

    def finish_run(
        self, flow_id: str, run_id: str, *, ok: bool, verified: bool, cancelled: bool = False,
        status: str = "", outputs: dict | None = None, error_code: str = "", error: str = "",
        executed: int | None = None, verified_count: int | None = None,
    ) -> dict:
        with self.lock:
            rec = self._read_run_unlocked(flow_id, run_id)
            if rec is None:
                return {"ok": False, "error_code": "E_RUN_NOT_FOUND", "error": "运行记录不存在"}
            cancelled_b = bool(cancelled)
            ok_b = bool(ok and not cancelled_b)
            now = time.time()
            started = _safe_float(rec.get("started_at"), now)
            st = str(status or "") or ("cancelled" if cancelled_b else ("done" if (ok and verified) else "error"))
            if cancelled_b and st == "running":
                st = "cancelled"
            rec.update({
                "ok": ok_b,
                "verified": bool(verified and ok_b),
                "cancelled": cancelled_b,
                "status": st,
                "finished_at": now,
                "duration_ms": round(max(0.0, (now - started) * 1000.0), 2),
                "outputs": _sanitize_json(outputs or {}, max_str=1000, max_items=100),
                "error_code": str(error_code or "")[:80],
                "error": str(error or "")[:300],
            })
            if executed is not None and not isinstance(executed, bool):
                try:
                    rec["executed"] = int(executed)
                except (TypeError, ValueError):
                    pass
            if verified_count is not None and not isinstance(verified_count, bool):
                try:
                    rec["verified_count"] = int(verified_count)
                except (TypeError, ValueError):
                    pass
            try:
                _write_json(self._runs_dir(flow_id) / f"{run_id}.json", rec)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            self._prune_runs_unlocked(flow_id, protect_run_id=run_id)
            st_dict = self._recompute_stats_unlocked(flow_id)
            return {"ok": True, "run": copy.deepcopy(rec), "stats": st_dict}

    def _recompute_stats_unlocked(self, flow_id: str) -> dict:
        records = self._iter_run_records_unlocked(flow_id)
        formal: list[dict] = []
        debug_runs = 0
        dry_runs = 0
        for r in records:
            is_dry = bool(r.get("dry_run"))
            is_debug = bool(r.get("debug"))
            if is_dry:
                dry_runs += 1
            if is_debug and not is_dry:
                debug_runs += 1
            if not is_dry and not is_debug and r.get("status") in _FINISHED_FORMAL_STATUSES:
                formal.append(r)

        runs = len(formal)
        success_runs = sum(1 for r in formal if r.get("ok") and r.get("verified") and not r.get("cancelled"))
        cancelled_runs = sum(1 for r in formal if r.get("cancelled") or r.get("status") == "cancelled")
        failed_runs = runs - success_runs
        success_rate = round(success_runs / runs, 4) if runs > 0 else None

        last_run_at = None
        if records:
            last_run_at = max(_safe_float(r.get("started_at"), 0.0) for r in records)
        last_ok = None
        last_error_code = ""
        if formal:
            formal_sorted = sorted(formal, key=lambda r: (_safe_float(r.get("started_at"), 0.0), str(r.get("run_id") or "")))
            latest_formal = formal_sorted[-1]
            last_ok = bool(latest_formal.get("ok"))
            last_error_code = str(latest_formal.get("error_code") or "")

        st = {
            "runs": runs, "success_runs": success_runs, "verified_runs": success_runs,
            "failed_runs": failed_runs, "debug_runs": debug_runs, "dry_runs": dry_runs,
            "cancelled_runs": cancelled_runs, "success_rate": success_rate,
            "last_run_at": last_run_at, "last_ok": last_ok, "last_error_code": last_error_code,
        }
        try:
            meta = self._load_meta(flow_id, required=False)
            if meta is not None:
                meta["stats"] = copy.deepcopy(st)
                _write_json(self._flow_folder(flow_id) / "meta.json", meta)
        except Exception:
            pass
        return st

    def stats(self, flow_id: str) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.is_dir():
                return self._zero_stats()
            meta = self._load_meta(flow_id, required=False)
            cached = (meta or {}).get("stats")
            if isinstance(cached, dict) and "runs" in cached and "success_rate" in cached:
                base = self._zero_stats()
                for k in base:
                    if k in cached:
                        base[k] = copy.deepcopy(cached[k])
                return base
            return self._recompute_stats_unlocked(flow_id)

    def recompute_stats(self, flow_id: str) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.is_dir():
                return self._zero_stats()
            return self._recompute_stats_unlocked(flow_id)

    def list_runs(
        self, flow_id: str | None = None, *, limit: int = 50, offset: int = 0,
        status: str | None = None,
    ) -> dict:
        with self.lock:
            if flow_id:
                folder = self._flow_folder(flow_id)
                if not folder.is_dir():
                    return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
                records = self._iter_run_records_unlocked(flow_id)
            else:
                records = []
                try:
                    entries = list(self.root.iterdir())
                except OSError:
                    entries = []
                for entry in entries:
                    if not _FLOW_ID_RE.fullmatch(entry.name):
                        continue
                    try:
                        if entry.is_dir() and not entry.is_symlink():
                            records.extend(self._iter_run_records_unlocked(entry.name))
                    except OSError:
                        continue
            if status:
                records = [r for r in records if r.get("status") == status]
            records.sort(key=lambda r: (-_safe_float(r.get("started_at"), 0.0), str(r.get("run_id") or "")))
            total = len(records)
            lim_raw = _safe_int(limit, 50)
            off_raw = _safe_int(offset, 0)
            lim = max(1, min(lim_raw if lim_raw is not None else 50, 200))
            off = max(0, off_raw)
            return {"ok": True, "runs": copy.deepcopy(records[off: off + lim]), "total": total}

    def get_run(self, flow_id: str, run_id: str) -> dict | None:
        with self.lock:
            self._validate_flow_id(flow_id)
            if not isinstance(run_id, str) or not _RUN_ID_RE.fullmatch(run_id):
                return None
            rec = self._read_run_unlocked(flow_id, run_id)
            return copy.deepcopy(rec) if rec is not None else None

    # ------------------------------------------------------------------
    # Heal suggestions (<flow>/heal_suggestions.json, capped at 200 items)
    # ------------------------------------------------------------------
    @staticmethod
    def _read_heal_suggestions_unlocked(folder: Path) -> list[dict]:
        path = folder / "heal_suggestions.json"
        try:
            if path.is_symlink() or not path.is_file():
                return []
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("suggestions"), list):
            return []
        return [copy.deepcopy(s) for s in data["suggestions"] if isinstance(s, dict)]

    def add_heal_suggestion(self, flow_id: str, suggestion: dict) -> dict:
        with self.lock:
            folder = self._flow_folder(flow_id)
            if not folder.is_dir() or not (folder / "flow.json").is_file():
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            if not isinstance(suggestion, dict):
                return {"ok": False, "error_code": "E_INVALID_SUGGESTION", "error": "suggestion 必须是 JSON 对象"}

            sanitized = _sanitize_suggestion_value(suggestion)
            clean = json.loads(json.dumps(sanitized, ensure_ascii=False, default=str))
            items = self._read_heal_suggestions_unlocked(folder)

            sid = clean.get("suggestion_id")
            existing_ids = {s.get("suggestion_id") for s in items}
            if not isinstance(sid, str) or not sid.strip():
                while True:
                    sid = "sug_" + uuid.uuid4().hex[:10]
                    if sid not in existing_ids:
                        break
            else:
                sid = sid.strip()[:80]
            clean["suggestion_id"] = sid
            clean["flow_id"] = flow_id
            if not isinstance(clean.get("status"), str) or not clean.get("status"):
                clean["status"] = "pending_review"
            created = clean.get("created_at")
            if created is None or isinstance(created, bool) or not isinstance(created, (int, float)):
                clean["created_at"] = time.time()
            if type(clean.get("applied_version")) is not int:
                clean["applied_version"] = None

            items.append(clean)
            items = items[-200:]
            try:
                _write_json(folder / "heal_suggestions.json", {"suggestions": items})
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            return {"ok": True, "suggestion": copy.deepcopy(clean)}

    def list_heal_suggestions(self, flow_id: str | None = None, status: str | None = None) -> dict:
        with self.lock:
            folders: list[Path] = []
            if flow_id is None or flow_id == "":
                try:
                    entries = sorted(self.root.iterdir(), key=lambda p: p.name)
                except OSError:
                    entries = []
                for entry in entries:
                    if not _FLOW_ID_RE.fullmatch(entry.name):
                        continue
                    try:
                        if entry.is_dir() and not entry.is_symlink():
                            folders.append(entry)
                    except OSError:
                        continue
            else:
                try:
                    folder = self._flow_folder(flow_id)
                except (ValueError, FlowStoreError):
                    return {"ok": True, "suggestions": []}
                if folder.is_dir() and folder.resolve().parent == self.root:
                    folders = [folder]

            merged: list[dict] = []
            for folder in folders:
                for s in self._read_heal_suggestions_unlocked(folder):
                    if status and s.get("status") != status:
                        continue
                    merged.append(s)
            merged.sort(key=lambda s: -_safe_float(s.get("created_at"), 0.0))
            return {"ok": True, "suggestions": merged}

    def update_heal_suggestion(
        self, flow_id: str, suggestion_id: str, *, status: str | None = None,
        fields: dict | None = None,
    ) -> dict:
        with self.lock:
            try:
                folder = self._flow_folder(flow_id)
            except (ValueError, FlowStoreError):
                return {"ok": False, "error_code": "E_SUGGESTION_NOT_FOUND", "error": "自愈建议不存在"}
            items = self._read_heal_suggestions_unlocked(folder) if folder.is_dir() else []
            target_idx = -1
            for idx, item in enumerate(items):
                if isinstance(suggestion_id, str) and item.get("suggestion_id") == suggestion_id:
                    target_idx = idx
                    break
            if target_idx < 0:
                return {"ok": False, "error_code": "E_SUGGESTION_NOT_FOUND", "error": "自愈建议不存在"}

            updated = copy.deepcopy(items[target_idx])
            if status is not None:
                if not isinstance(status, str) or not status.strip():
                    return {"ok": False, "error_code": "E_INVALID_SUGGESTION", "error": "status 必须是非空字符串"}
                updated["status"] = status.strip()[:40]
            if fields is not None:
                if not isinstance(fields, dict):
                    return {"ok": False, "error_code": "E_INVALID_SUGGESTION", "error": "fields 必须是字典"}
                if "applied_version" in fields:
                    av = fields["applied_version"]
                    if av is not None and type(av) is not int:
                        return {"ok": False, "error_code": "E_INVALID_SUGGESTION",
                                "error": "applied_version 必须是整数或 None"}
                    updated["applied_version"] = av
                if "note" in fields:
                    note_val = fields["note"]
                    if not isinstance(note_val, str) or len(note_val) > 300:
                        return {"ok": False, "error_code": "E_INVALID_SUGGESTION",
                                "error": "note 必须是长度不超过 300 的字符串"}
                    updated["note"] = note_val

            items[target_idx] = updated
            try:
                _write_json(folder / "heal_suggestions.json", {"suggestions": items})
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            return {"ok": True, "suggestion": copy.deepcopy(updated)}

    # ------------------------------------------------------------------
    # Export / Import
    # ------------------------------------------------------------------
    @staticmethod
    def _scrub_sensitive_for_export(doc: dict) -> dict:
        out = copy.deepcopy(doc) if isinstance(doc, dict) else {}
        schema = out.get("inputs_schema")
        if isinstance(schema, dict):
            props = schema.get("properties")
            if isinstance(props, dict):
                for prop in props.values():
                    if isinstance(prop, dict) and prop.get("sensitive") is True:
                        prop.pop("default", None)

        def walk(node: Any) -> Any:
            if isinstance(node, dict):
                cleaned = {}
                for k, v in node.items():
                    if _is_sensitive_key(k) and isinstance(v, str) and v != "" and not v.lstrip().startswith("${"):
                        cleaned[k] = ""
                    else:
                        cleaned[k] = walk(v)
                return cleaned
            if isinstance(node, list):
                return [walk(x) for x in node]
            return node

        return walk(out)

    def export_flow(
        self, flow_id: str, *, target_dir: str | None = None,
        include_versions: bool = False, include_runs: bool = False,
    ) -> dict:
        with self.lock:
            self._validate_flow_id(flow_id)
            try:
                full = self.get(flow_id)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_FLOW_TAMPERED", "error": str(exc)}
            if full is None:
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}

            scrubbed_flow = self._scrub_sensitive_for_export(full)
            scrubbed_flow["triggers"] = []
            meta_part = {
                "title": full.get("title") or "",
                "description": full.get("description") or "",
                "category": full.get("category") or "未分类",
                "tags": list(full.get("tags") or []),
                "favorite": bool(full.get("favorite", False)),
                "is_tool": bool(full.get("is_tool", False)),
            }
            bundle: dict[str, Any] = {
                "bundle_format": BUNDLE_FORMAT,
                "exported_at": time.time(),
                "app": "DictaScript",
                "flow": scrubbed_flow,
                "meta": meta_part,
            }
            if include_versions:
                vres = self.list_versions(flow_id)
                if not vres.get("ok"):
                    return vres
                vnums = sorted(v["version"] for v in vres["versions"])[-100:]
                vlist = []
                for vn in vnums:
                    snap = self.get(flow_id, version=vn)
                    if snap is not None:
                        item = self._scrub_sensitive_for_export(snap)
                        item["triggers"] = []
                        vlist.append(item)
                bundle["versions"] = vlist
            if include_runs:
                runs_res = self.list_runs(flow_id, limit=100)
                bundle["runs"] = runs_res.get("runs", []) if runs_res.get("ok") else []

            bundle_sha256 = _bundle_hash(bundle)
            bundle["bundle_sha256"] = bundle_sha256

            if target_dir is None:
                out_dir = (self.root.parent / "flow_exports").resolve()
                if _forbidden_path(out_dir):
                    return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "默认导出目录位于受保护路径"}
                try:
                    if out_dir.is_symlink():
                        return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "导出目录不能是符号链接"}
                    out_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "无法创建默认导出目录"}
            else:
                if _forbidden_path(target_dir):
                    return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "目标目录位于禁止访问的受保护路径"}
                try:
                    tp = Path(target_dir).expanduser()
                    if tp.is_symlink():
                        return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "目标目录不能是符号链接"}
                    if not tp.exists() or not tp.is_dir():
                        return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "导出目标目录不存在或不是目录"}
                    out_dir = tp.resolve()
                except OSError:
                    return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "导出目标目录无效"}
                if _forbidden_path(out_dir):
                    return {"ok": False, "error_code": "E_INVALID_TARGET_DIR", "error": "目标目录位于禁止访问的受保护路径"}

            raw_title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(full.get("title") or "")).strip()[:40]
            safe_title = raw_title.rstrip(". ") or "flow"
            filename = f"{safe_title}_{flow_id}_v{full.get('version', 1)}.dsflow.json"
            file_path = out_dir / filename
            try:
                _write_json(file_path, bundle)
                raw_bytes = file_path.read_bytes()
            except (FlowStoreError, OSError) as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": f"导出文件写入失败: {exc}"}
            return {
                "ok": True, "path": str(file_path), "filename": file_path.name,
                "bytes": len(raw_bytes), "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                "bundle_sha256": bundle_sha256,
            }

    def import_flow(self, source, *, registry=None, include_history: bool = True) -> dict:
        with self.lock:
            data: dict | None = None
            if isinstance(source, dict):
                data = copy.deepcopy(source)
            elif isinstance(source, (str, os.PathLike)):
                source_text = os.fspath(source)
                if not isinstance(source_text, str):
                    return {"ok": False, "error_code": "E_IMPORT_INVALID", "error": "导入路径必须是文本字符串"}
                if isinstance(source, str) and source_text.lstrip().startswith("{"):
                    try:
                        size = len(source.encode("utf-8"))
                    except UnicodeEncodeError:
                        return {"ok": False, "error_code": "E_IMPORT_INVALID", "error": "导入文本编码无效"}
                    if size > MAX_IMPORT_BYTES:
                        return {"ok": False, "error_code": "E_IMPORT_TOO_LARGE", "error": "导入内容超过 4MiB 大小限制"}
                    try:
                        parsed = json.loads(source)
                    except Exception:
                        return {"ok": False, "error_code": "E_IMPORT_INVALID",
                                "error": "无法读取或解析导入文件（仅支持 JSON 格式的 .dsflow.json 文件）"}
                    if not isinstance(parsed, dict):
                        return {"ok": False, "error_code": "E_IMPORT_INVALID", "error": "导入 JSON 顶层必须是对象"}
                    data = parsed
                else:
                    # Pure string guard BEFORE touching filesystem in any way.
                    if _forbidden_path(source):
                        return {"ok": False, "error_code": "E_FORBIDDEN_PATH", "error": "禁止从受保护目录导入文件"}
                    try:
                        p = Path(source).expanduser()
                        if _forbidden_path(p) or p.is_symlink():
                            return {"ok": False, "error_code": "E_FORBIDDEN_PATH" if _forbidden_path(p) else "E_IMPORT_INVALID",
                                    "error": "禁止访问受保护路径或符号链接"}
                        if not p.exists() or not p.is_file():
                            return {"ok": False, "error_code": "E_IMPORT_INVALID",
                                    "error": "无法读取或解析导入文件（仅支持 JSON 格式的 .dsflow.json 文件）"}
                        st_size = p.stat().st_size
                        if st_size > MAX_IMPORT_BYTES:
                            return {"ok": False, "error_code": "E_IMPORT_TOO_LARGE", "error": "导入文件超过 4MiB 大小限制"}
                        rp = p.resolve()
                        if _forbidden_path(rp):
                            return {"ok": False, "error_code": "E_FORBIDDEN_PATH", "error": "禁止从受保护目录导入文件"}
                        if p.suffix.lower() not in (".json", ".dsflow"):
                            return {"ok": False, "error_code": "E_IMPORT_INVALID",
                                    "error": "导入文件后缀必须是 .json 或 .dsflow（支持 .dsflow.json）"}
                        raw = p.read_bytes()
                        if len(raw) > MAX_IMPORT_BYTES:
                            return {"ok": False, "error_code": "E_IMPORT_TOO_LARGE", "error": "导入文件超过 4MiB 大小限制"}
                        parsed = json.loads(raw.decode("utf-8"))
                    except Exception:
                        return {"ok": False, "error_code": "E_IMPORT_INVALID",
                                "error": "无法读取或解析导入文件（仅支持 JSON 格式的 .dsflow.json 文件）"}
                    if not isinstance(parsed, dict):
                        return {"ok": False, "error_code": "E_IMPORT_INVALID", "error": "导入文件 JSON 顶层必须是对象"}
                    data = parsed
            else:
                return {"ok": False, "error_code": "E_IMPORT_INVALID", "error": "导入来源必须是字典、JSON 文本或文件路径"}

            if "bundle_format" in data:
                if data.get("bundle_format") != BUNDLE_FORMAT:
                    return {"ok": False, "error_code": "E_IMPORT_VERSION_UNSUPPORTED", "error": "不支持的导入包格式版本"}
                given_hash = data.get("bundle_sha256")
                if given_hash is not None:
                    try:
                        payload = {k: v for k, v in data.items() if k != "bundle_sha256"}
                        calc = _bundle_hash(payload)
                    except Exception:
                        calc = ""
                    if not isinstance(given_hash, str) or calc != given_hash:
                        return {
                            "ok": False, "error_code": "E_IMPORT_TAMPERED",
                            "error": "导入包校验哈希不一致，文件可能被修改或损坏",
                        }
                flow_in = data.get("flow")
                if not isinstance(flow_in, dict):
                    return {"ok": False, "error_code": "E_IMPORT_INVALID", "error": "导入包缺少有效的 flow 字段"}
                base_flow = copy.deepcopy(flow_in)
                meta_part = data.get("meta") if isinstance(data.get("meta"), dict) else {}
                for mk in ("title", "description", "category", "tags", "favorite", "is_tool"):
                    if mk in meta_part and meta_part[mk] is not None:
                        base_flow[mk] = copy.deepcopy(meta_part[mk])
                raw_versions = data.get("versions")
                versions = raw_versions if (include_history and isinstance(raw_versions, list)) else None
            elif data.get("format") == "ds-flow":
                base_flow = copy.deepcopy(data)
                versions = None
            else:
                return {"ok": False, "error_code": "E_IMPORT_INVALID",
                        "error": "不是 DictaScript 智能流程文件（缺少 ds-flow 格式标识）"}

            orig_id = base_flow.get("flow_id")
            clean_flow = self._scrub_sensitive_for_export(base_flow)
            new_id = "flow_" + uuid.uuid4().hex[:12]
            while (self.root / new_id).exists() or (self.root / new_id).is_symlink():
                new_id = "flow_" + uuid.uuid4().hex[:12]
            clean_flow["flow_id"] = new_id
            clean_flow["triggers"] = []
            clean_flow["favorite"] = False

            report = validate_flow(clean_flow, registry=registry)
            if report.get("errors"):
                return {
                    "ok": False, "error_code": "E_FLOW_INVALID", "error": "导入流程结构校验失败",
                    "errors": list(report.get("errors") or []), "runnable": False,
                }

            clean_versions: list[dict] | None = None
            if versions:
                candidates: list[tuple[int, dict]] = []
                for item in versions:
                    if not isinstance(item, dict):
                        continue
                    orig_v = _safe_int(item.get("version"), 0)
                    iv = self._scrub_sensitive_for_export(item)
                    iv["flow_id"] = new_id
                    iv["triggers"] = []
                    rep_i = validate_flow(iv, registry=registry)
                    if rep_i.get("errors"):
                        continue
                    candidates.append((orig_v, iv))
                candidates.sort(key=lambda t: t[0])
                cur_sig = self._core_signature(clean_flow)
                clean_versions = []
                if candidates:
                    last_core = self._core_signature(candidates[-1][1])
                    for orig_v, iv in candidates[:-1]:
                        iv["change_note"] = f"导入自历史 v{orig_v}" if orig_v else "导入自历史版本"
                        clean_versions.append(iv)
                    last_iv = candidates[-1][1]
                    if last_core == cur_sig:
                        last_iv["change_note"] = "导入（当前版本）"
                        clean_versions.append(last_iv)
                    else:
                        last_iv["change_note"] = f"导入自历史 v{candidates[-1][0]}" if candidates[-1][0] else "导入自历史版本"
                        clean_versions.append(last_iv)
                        appended = copy.deepcopy(clean_flow)
                        appended["change_note"] = "导入（当前版本）"
                        clean_versions.append(appended)
                else:
                    clean_versions = None
            if clean_versions:
                # Pre-number sequentially in desired chronological order so save_new's
                # ascending version sort preserves this exact sequence without re-appending.
                for pos, item in enumerate(clean_versions, start=1):
                    item["version"] = pos
                    item["flow_id"] = new_id

            saved = self.save_new(
                clean_flow, registry=registry,
                versions_on_import=clean_versions, on_conflict="new_id",
            )
            if not saved.get("ok"):
                return saved
            return {
                "ok": True,
                "flow_id": saved["flow_id"],
                "original_flow_id": orig_id,
                "title": saved["title"],
                "version": saved["version"],
                "version_count": saved["version"],
                "runnable": saved["runnable"],
                "triggers_cleared": True,
                "sensitive_defaults_cleared": True,
            }

    # ------------------------------------------------------------------
    # Explicit schedules (never created implicitly, never executed here)
    # ------------------------------------------------------------------
    def _schedules_path(self) -> Path:
        return self.root / "_schedules.json"

    def _load_schedules_unlocked(self) -> list[dict]:
        path = self._schedules_path()
        if path.is_symlink():
            raise FlowStoreError("拒绝读取符号链接计划文件")
        if not path.exists():
            return []
        data = _read_json_strict(path)
        if not isinstance(data, dict) or not isinstance(data.get("schedules"), list):
            raise FlowStoreError("_schedules.json 内容格式损坏")
        return [copy.deepcopy(s) for s in data["schedules"] if isinstance(s, dict)]

    def _save_schedules_unlocked(self, schedules: list[dict]) -> None:
        _write_json(self._schedules_path(), {"schedules": schedules})

    def _compute_next_run(self, rec: dict, now_ts: float) -> float | None:
        return _next_run_ts(rec, now_ts)

    def set_schedule(
        self, flow_id: str, *, kind: str, time_of_day: str | None = None,
        weekdays: list[int] | None = None, interval_min: int | None = None,
        params: dict | None = None, enabled: bool = True, schedule_id: str | None = None,
    ) -> dict:
        with self.lock:
            self._validate_flow_id(flow_id)
            try:
                flow = self.get(flow_id)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_FLOW_TAMPERED", "error": str(exc)}
            if flow is None:
                return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
            if type(enabled) is not bool:
                return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "enabled 必须为布尔值"}
            if enabled and not flow.get("runnable"):
                return {"ok": False, "error_code": "E_FLOW_NOT_RUNNABLE", "error": NOT_RUNNABLE_SCHEDULE_MESSAGE}

            if kind not in ("daily", "weekly", "interval"):
                return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "kind 必须为 daily / weekly / interval"}
            t_time = None
            t_weekdays = None
            t_interval = None
            if kind == "daily":
                if not _valid_hhmm(time_of_day):
                    return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "daily 定时需要合法的 time_of_day（HH:MM，24 小时制）"}
                t_time = time_of_day
            elif kind == "weekly":
                if not _valid_hhmm(time_of_day):
                    return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "weekly 定时需要合法的 time_of_day（HH:MM）"}
                if not isinstance(weekdays, list) or not weekdays:
                    return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "weekly 需要非空 weekdays 列表（0=周一 .. 6=周日）"}
                for wd in weekdays:
                    if type(wd) is not int or not (0 <= wd <= 6):
                        return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "weekdays 每个元素必须是 0..6 的整数"}
                t_time = time_of_day
                t_weekdays = sorted(set(weekdays))
            else:
                if type(interval_min) is not int or not (5 <= interval_min <= 1440):
                    return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "interval_min 必须为 5..1440 的整数（分钟）"}
                t_interval = interval_min

            schema = flow.get("inputs_schema") or {}
            props = schema.get("properties") or {}
            sensitive_names = {
                k for k, ps in props.items() if isinstance(ps, dict) and ps.get("sensitive") is True
            }
            raw_params = params if params is not None else {}
            if not isinstance(raw_params, dict):
                return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "定时参数 params 必须为字典"}
            for pk, pv in raw_params.items():
                is_sensitive = pk in sensitive_names or _is_sensitive_key(pk)
                if is_sensitive and pv not in (None, "", [], {}):
                    return {"ok": False, "error_code": "E_SCHEDULE_SENSITIVE_PARAM", "error": SCHEDULE_SENSITIVE_MESSAGE}
            stored_params = {
                copy.deepcopy(k): copy.deepcopy(v) for k, v in raw_params.items()
                if k not in sensitive_names and not _is_sensitive_key(k)
            }
            vres = validate_params(schema, stored_params, partial=True)
            if not vres.get("ok"):
                return {
                    "ok": False, "error_code": "E_SCHEDULE_PARAMS", "error": "定时参数校验失败",
                    "errors": list(vres.get("errors") or []),
                }

            now_ts = time.time()
            try:
                items = self._load_schedules_unlocked()
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_READ", "error": str(exc)}

            prev = None
            replace_index = None
            if schedule_id is not None:
                if not isinstance(schedule_id, str):
                    return {"ok": False, "error_code": "E_SCHEDULE_NOT_FOUND", "error": "定时计划不存在"}
                for idx, s in enumerate(items):
                    if s.get("schedule_id") == schedule_id:
                        if s.get("flow_id") != flow_id:
                            return {"ok": False, "error_code": "E_SCHEDULE_NOT_FOUND", "error": "定时计划不属于指定流程"}
                        prev = s
                        replace_index = idx
                        break
                if prev is None:
                    return {"ok": False, "error_code": "E_SCHEDULE_NOT_FOUND", "error": "定时计划不存在"}
            else:
                existing_ids = {s.get("schedule_id") for s in items}
                while True:
                    sid = "sch_" + uuid.uuid4().hex[:10]
                    if sid not in existing_ids:
                        schedule_id = sid
                        break

            rec = {
                "schedule_id": schedule_id,
                "flow_id": flow_id,
                "enabled": enabled,
                "kind": kind,
                "time_of_day": t_time,
                "weekdays": t_weekdays,
                "interval_min": t_interval,
                "params": stored_params,
                "next_run_at": None,
                "last_run_at": prev.get("last_run_at") if prev else None,
                "last_result_ok": prev.get("last_result_ok") if prev else None,
                "created_at": _safe_float(prev.get("created_at"), now_ts) if prev else now_ts,
                "updated_at": now_ts,
                "state_rev": (_safe_int(prev.get("state_rev"), 0) if prev else 0) + 1,
            }
            rec["next_run_at"] = self._compute_next_run(rec, now_ts) if enabled else None
            if replace_index is not None:
                items[replace_index] = rec
            else:
                items.append(rec)
            try:
                self._save_schedules_unlocked(items)
            except FlowStoreError as exc:
                return {"ok": False, "error_code": "E_STORE_WRITE", "error": str(exc)}
            return {"ok": True, "schedule": copy.deepcopy(rec)}

    def list_schedules(self, flow_id: str | None = None) -> dict:
        with self.lock:
            items = self._load_schedules_unlocked()
            if flow_id is not None:
                items = [s for s in items if s.get("flow_id") == flow_id]
            return {"ok": True, "schedules": copy.deepcopy(items)}

    def set_schedule_enabled(self, schedule_id: str, enabled: bool) -> dict:
        with self.lock:
            if type(enabled) is not bool:
                return {"ok": False, "error_code": "E_SCHEDULE_RULE", "error": "enabled 必须为布尔值"}
            items = self._load_schedules_unlocked()
            target = None
            for s in items:
                if s.get("schedule_id") == schedule_id:
                    target = s
                    break
            if target is None:
                return {"ok": False, "error_code": "E_SCHEDULE_NOT_FOUND", "error": "定时计划不存在"}
            now_ts = time.time()
            if enabled:
                flow = self.get(target.get("flow_id"))
                if flow is None:
                    return {"ok": False, "error_code": "E_FLOW_NOT_FOUND", "error": "流程不存在"}
                if not flow.get("runnable"):
                    return {"ok": False, "error_code": "E_FLOW_NOT_RUNNABLE", "error": NOT_RUNNABLE_SCHEDULE_MESSAGE}
                target["enabled"] = True
                target["next_run_at"] = self._compute_next_run(target, now_ts)
            else:
                target["enabled"] = False
                target["next_run_at"] = None
            target["updated_at"] = now_ts
            target["state_rev"] = _safe_int(target.get("state_rev"), 0) + 1
            self._save_schedules_unlocked(items)
            return {"ok": True, "schedule": copy.deepcopy(target)}

    def delete_schedule(self, schedule_id: str) -> dict:
        with self.lock:
            items = self._load_schedules_unlocked()
            remaining = [s for s in items if s.get("schedule_id") != schedule_id]
            existed = len(remaining) != len(items)
            if existed:
                self._save_schedules_unlocked(remaining)
            return {"ok": True, "deleted": existed}

    def due_schedules(self, now: float, *, claim: bool = False) -> list[dict]:
        with self.lock:
            items = self._load_schedules_unlocked()
            now_f = float(now)
            due = [
                s for s in items
                if s.get("enabled") is True and s.get("next_run_at") is not None
                and _safe_float(s.get("next_run_at"), float("inf")) <= now_f
            ]
            due.sort(key=lambda s: _safe_float(s.get("next_run_at"), 0.0))
            if claim and due:
                # Read, claim and advance under one lock. Never enqueue a failed write.
                for rec in due:
                    self._advance_schedule_record(rec, now_f, None)
                    rec["state_rev"] = _safe_int(rec.get("state_rev"), 0) + 1
                self._save_schedules_unlocked(items)
            return copy.deepcopy(due)

    def schedule_is_current(self, item: dict) -> bool:
        """An edit, toggle, deletion or a newer occurrence invalidates a queued item."""
        with self.lock:
            return any(
                rec.get("enabled") is True
                and rec.get("schedule_id") == item["schedule_id"]
                and rec.get("flow_id") == item["flow_id"]
                and rec.get("state_rev") == item["state_rev"]
                for rec in self._load_schedules_unlocked()
            )

    def finish_scheduled_occurrence(self, item: dict, ok: bool) -> None:
        """Only update the claimed occurrence; never advance the next trigger twice."""
        with self.lock:
            items = self._load_schedules_unlocked()
            for rec in items:
                if rec.get("schedule_id") == item["schedule_id"] and rec.get("state_rev") == item["state_rev"]:
                    rec["last_result_ok"] = bool(ok)
                    self._save_schedules_unlocked(items)
                    return

    def advance_schedule(self, schedule_id: str, now: float, *, ok: bool | None = None) -> None:
        with self.lock:
            items = self._load_schedules_unlocked()
            now_f = float(now)
            changed = False
            for rec in items:
                if rec.get("schedule_id") != schedule_id:
                    continue
                self._advance_schedule_record(rec, now_f, ok)
                changed = True
                break
            if changed:
                self._save_schedules_unlocked(items)

    def _advance_schedule_record(self, rec: dict, now_f: float, ok: bool | None) -> None:
        rec["last_run_at"] = now_f
        if ok is not None:
            rec["last_result_ok"] = bool(ok)
        if rec.get("enabled"):
            if rec.get("kind") == "interval":
                mins = rec.get("interval_min") or 5
                step = float(mins) * 60.0
                nxt = _safe_float(rec.get("next_run_at"), now_f)
                iters = 0
                while nxt <= now_f and iters < 10000:
                    nxt += step
                    iters += 1
                if nxt <= now_f:
                    nxt = self._compute_next_run(rec, now_f) or (now_f + step)
                rec["next_run_at"] = nxt
            else:
                rec["next_run_at"] = self._compute_next_run(rec, now_f)
        else:
            rec["next_run_at"] = None
        rec["updated_at"] = time.time()

