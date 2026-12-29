# -*- coding: utf-8 -*-
"""r21 long-task runner: explicit step list + per-step perceive/plan/gate/execute/verify.

One step = one normal DesktopAgent.run() call on the current screenshot.  The
next step is planned only after the previous one has really executed, so no
long blind coordinate chain is ever queued.  Plans and progress are persisted
to ``<data_dir>/tasks/<task_id>.json`` and mirrored to the local audit stream.
"""
from __future__ import annotations

import copy
from concurrent.futures import Future
import hashlib
import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import model_client
from pointer_commands import pointing_only
from quick_intents import read_only_request
from script_runtime import is_secret

TASK_SCHEMA = "dictascript.long-task/1"
DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_RETRIES = 2
DEFAULT_MAX_SECONDS = 1800.0
HARD_MAX_STEPS = 20
TEXT_STEP_KINDS = {"observe", "reply"}


def _normalize_step_kind(raw: Any) -> str:
    """Normalize the planner's step kind; empty means use the legacy heuristic."""
    k = str(raw or "").strip().lower()
    aliases = {
        "action": "action", "operate": "action", "operation": "action", "desktop": "action", "execute": "action",
        "observe": "observe", "read": "observe", "inspect": "observe", "analysis": "observe", "research": "observe",
        "reply": "reply", "answer": "reply", "respond": "reply", "response": "reply", "text": "reply",
    }
    return aliases.get(k, "")


_ACTION_VERBS = (
    "点击", "单击", "双击", "输入", "填写", "填入", "写入", "录入", "保存", "发送", "发给",
    "提交", "删除", "移除", "移动", "复制", "粘贴", "创建", "新建", "绘制", "关闭", "切换",
    "安装", "下载", "上传", "截屏", "截图", "拖动", "滚动", "勾选", "采集", "编辑", "重命名",
    "导入", "导出", "放进", "放入", "移到", "移至", "修复", "打开", "执行", "操作", "最大化",
    "最小化", "停止", "启动", "启用", "停用", "禁用", "重启", "修改", "清空", "设置", "调整",
    "缩放", "放大", "缩小", "拖拽", "测试", "写个", "写下",
)
_ACTION_ANY_RE = re.compile("|".join(re.escape(v) for v in _ACTION_VERBS))
_ACTION_MATCH_RE = re.compile(r"(?:" + "|".join(re.escape(v) for v in _ACTION_VERBS) + r"|画[一个朵只张])")
_ACTION_START_RE = re.compile("^(?:" + "|".join(re.escape(v) for v in _ACTION_VERBS) + r"|画[一个朵只张])")
# A title opening with one of these is usually an observation/answer, not an
# imperative.  Only a connected second action (e.g. 查看并保存) or an obvious
# file/desktop mutation overrides it.
_OBSERVE_REPLY_PREFIXES = tuple(sorted((
    "查看", "观察", "读取", "识别", "了解", "描述", "分析", "总结", "解释", "说明", "判断",
    "检查", "确认", "确定", "核对", "统计", "比较", "列出", "列出", "看看", "审视", "评估",
    "回顾", "回答", "回复", "撰写", "写一段", "写一篇", "告诉", "介绍", "汇报", "写出", "给出",
), key=len, reverse=True))
_REPLY_START_PREFIXES = ("回复", "回答", "撰写", "写一段", "写一篇", "告诉", "写出", "给出")
_SOFT_PREFIXES = tuple(sorted((
    "请先", "请帮我", "请你", "请", "帮我", "帮忙", "麻烦你", "麻烦", "先", "再", "再次", "然后",
    "接着", "现在", "立即", "直接", "给我",
), key=len, reverse=True))
_CONNECTOR_RE = re.compile(r"并且|并|而且|再|然后|接着|随后|之后|(?<![最之然以])后|，|,|；|;")
_MUTATION_WITH_OBJECT_RE = re.compile(
    r"(?:整理|清理|归档|分类|归类)(?!后|过|的|完).{0,24}"
    r"(?:桌面|文件|文件夹|目录|窗口|表格|数据|快捷方式|图片|图标|截图|记录|垃圾|缓存|磁盘)"
)


def _strip_soft_prefix(value: str) -> str:
    s = value.lstrip(" \t\r\n，,。:：")
    changed = True
    while changed and s:
        changed = False
        for p in _SOFT_PREFIXES:
            if s.startswith(p) and len(s) > len(p):
                s = s[len(p):].lstrip(" \t\r\n，,。:：")
                changed = True
                break
    return s


def _starts_with_any(value: str, prefixes: tuple[str, ...]) -> str:
    for p in prefixes:
        if value.startswith(p):
            return p
    return ""


def _connected_action(value: str) -> bool:
    for m in _CONNECTOR_RE.finditer(value):
        raw = value[m.end():].lstrip(" \t\r\n，,。:：")
        if not raw:
            continue
        if raw.startswith(("把", "将")):
            if _ACTION_ANY_RE.search(raw):
                return True
            continue
        raw = raw.lstrip("再把将 ")
        if _ACTION_START_RE.match(raw):
            return True
    return False


def _has_unnegated_action(value: str) -> bool:
    for m in _ACTION_MATCH_RE.finditer(value):
        before = value[max(0, m.start() - 4):m.start()]
        after = value[m.end():m.end() + 5]
        if before.endswith(("不要", "别", "不", "未", "没", "没有", "尚未", "禁止", "已", "已经")):
            continue
        # "保存成功/输入的内容/执行结果" are result descriptions, not a command.
        # Direct-object imperatives like "保存文件/关闭窗口" are intentionally NOT skipped.
        if after.startswith(("的", "成功")):
            continue
        return True
    return False


def _looks_like_action_text(text: Any) -> bool:
    """Recognise an imperative action without mistaking observation titles.

    A title like "查看并总结刚才输入的内容" starts with an observation verb:
    words inside its object ("输入", "文件", "操作") are *content*, not an
    instruction to perform that action.  Such a title only becomes an action
    when it has a connected second imperative ("查看并保存") or clearly
    mutates a desktop/file object ("整理桌面上的文件").

    Other titles ("保存文件", "关闭窗口", "把图片放进文件夹", "在画布上绘制")
    are actions even when the verb has a direct object; this is intentionally
    different from simply ignoring words followed by "文件/窗口".
    """
    value = str(text or "").strip().lower()
    if not value:
        return False
    s = _strip_soft_prefix(value)
    prefix = _starts_with_any(s, _OBSERVE_REPLY_PREFIXES)
    if prefix:
        rest = s[len(prefix):]
        if _MUTATION_WITH_OBJECT_RE.search(s):
            return True
        return _connected_action(rest)
    if _MUTATION_WITH_OBJECT_RE.search(s):
        return True
    return _has_unnegated_action(s)


def _infer_step_kind(title: Any, success: Any) -> str:
    """Best-effort kind for older/mocked plans that do not carry a planner kind.

    The planner now labels each step explicitly.  Missing/unknown kinds default
    to the strict action path.  Only a title with no action-mutation cue and a
    clear read/reply title becomes a text step — never infer text just because
    a step mentions a file, files, or what was typed before.
    """
    title_text = str(title or "").strip().lower()
    text = (title_text + " " + str(success or "")).strip().lower()
    if not text:
        return "action"
    if _looks_like_action_text(title_text):
        return "action"
    s = _strip_soft_prefix(title_text)
    prefix = _starts_with_any(s, _OBSERVE_REPLY_PREFIXES)
    if prefix:
        return "reply" if _starts_with_any(s, _REPLY_START_PREFIXES) else "observe"
    if _looks_like_action_text(text):
        return "action"
    if any(h in text for h in ("查看", "观察", "读取", "识别", "分析", "总结", "提取", "列出", "回答", "回复", "说明", "判断", "核对", "统计", "比较")):
        return "reply" if any(h in text for h in ("回复", "回答")) else "observe"
    return "action"


def _resolve_step_kind(declared: Any, title: Any, success: Any) -> str:
    """Resolve planner kind + code-side safety check against the step title."""
    d = _normalize_step_kind(declared)
    if _looks_like_action_text(title):
        return "action"
    return d or _infer_step_kind(title, success)


def _text_completion(kind: str, res: dict[str, Any]) -> str:
    """Return the validated text answer for an observe/reply step, else ''.

    A model claim is accepted only for a step that the planner (or legacy
    heuristic) classified as not requiring a desktop action.  Action steps
    still require a real successful execution receipt; ask/filler results are
    never treated as an answer.
    """
    if kind not in TEXT_STEP_KINDS or not isinstance(res, dict):
        return ""
    if (not res.get('ok') or res.get('cancelled') or res.get('ignored') or res.get('dry_run')
            or res.get('executed') or res.get('error_code') or res.get('route') not in ('vision', 'text')):
        return ""
    actions = res.get('actions', [])
    if not isinstance(actions, list) or any(not isinstance(a, dict) or a.get('action') != 'done' for a in actions):
        return ""
    return res['say'].strip() if isinstance(res.get('say'), str) else ''


def _action_completion(step: dict[str, Any], res: dict[str, Any]) -> bool:
    """Require a complete ordered receipt, not a nonempty list of past effects."""
    execution = res.get('execution') or {}
    rows = execution.get('results') or []
    planned = res.get('actions') or []
    if (step['kind'] != 'action' or not res.get('ok') or res.get('dry_run') or res.get('error_code')
            or res.get('unverified') or res.get('cancelled') or execution.get('cancelled')
            or execution.get('verify_failed') or execution.get('unverified') or execution.get('error_code')
            or execution.get('executed', len(rows)) != len(rows) or execution.get('attempted', len(rows)) != len(rows)
            or not rows or len(rows) != len(planned) or res.get('executed') != len(rows)):
        return False
    for i, (row, action) in enumerate(zip(rows, planned)):
        if (row.get('ok') is not True or row.get('index') != i or row.get('action') != action
                or row.get('verified') is False or row.get('display_verified') is False
                or row.get('partial') or row.get('error_code') or not action.get('action')):
            return False
    names = {a['action'] for a in planned} - {'done', 'ask'}
    if not names or any(a['action'] == 'ask' for a in planned):
        return False
    if names == {'wait'}:
        # A wait receipt can verify only the actual requested wait. It cannot
        # be used as proof of opening, editing or saving anything.
        from router import route_fast
        request = route_fast(step['title'], {'safety': {'allowed_actions': ['wait']}})
        return bool(request and request['actions'] == [a for a in planned if a['action'] == 'wait'])
    if names <= {'wait', 'draw', 'move', 'screenshot'}:
        # Display-only adapters have no effect on an application or its files.
        return bool(re.search(r'画|绘制|标注|指向|定位|鼠标|指针|截屏|截图|\b(?:draw|point|screenshot)\b',
                              step['title'], re.I))
    return True


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


class TaskRunner:
    def __init__(self, agent: Any, on_update: Callable[[dict[str, Any]], None] | None = None):
        self.agent = agent
        self.cfg = agent.cfg
        self.paths = agent.paths
        self.on_update = on_update
        self.cancelled = False
        self.stop_reason = ""
        self._lock = threading.RLock()
        self._listener = self._on_stop
        try:
            agent.stop.add_listener(self._listener)
        except Exception:
            pass

    def _on_stop(self, reason: str) -> None:
        with self._lock:
            self.cancelled = True
            self.stop_reason = str(reason or "stopped")

    def _dir(self) -> Path:
        d = Path(self.paths.get("root") or Path(self.paths.get("audit") or ".").parent) / "tasks"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _save(self, task: dict[str, Any]) -> str:
        p = self._dir() / (str(task.get("id") or "task") + ".json")
        task["file"] = str(p)
        # Keep the live task for execution. Never write a recognised credential
        # to disk in a goal, planner description, screen answer or failure.
        saved = dict(task, steps=[dict(s) for s in task['steps']])
        for record in [saved, *saved['steps']]:
            for field in ('goal','title','success','answer','say','detail','error'):
                if field in record and is_secret(record[field]):
                    record[field] = '[敏感内容未保存]'
        last: Exception | None = None
        for attempt in range(5):
            tmp = p.with_name(
                f"{p.stem}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.{uuid.uuid4().hex[:4]}.json.tmp"
            )
            try:
                tmp.write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(p)
                last = None
                break
            except Exception as exc:  # noqa: BLE001
                last = exc
                try:
                    tmp.unlink(missing_ok=True)
                except Exception:
                    pass
                if attempt < 4:
                    time.sleep(0.04 * (attempt + 1))
        if last is not None:
            # Progress file persistence is best-effort; it must never kill a user's task.
            task["persist_warning"] = f"{type(last).__name__}: {str(last)[:160]}"
            try:
                self._audit(task, phase="task_save_warning", error=task["persist_warning"])
            except Exception:
                pass
        try:
            if self.on_update:
                self.on_update(json.loads(json.dumps(task, ensure_ascii=False)))
        except Exception:
            pass
        return str(p)

    def _skip_remaining(self, task: dict[str, Any], after_index: int, detail: str) -> None:
        for later in task["steps"][after_index + 1:]:
            if later.get("status") in ("pending", "running"):
                later["status"] = "skipped"
                later["detail"] = detail

    def _audit(self, task: dict[str, Any], **entry: Any) -> None:
        try:
            self.agent._audit({"task_id": task.get("id"), "goal": task.get("goal"), **entry})
        except Exception:
            pass

    def _check_stop(self, task: dict[str, Any], status: str = "cancelled") -> bool:
        if self.agent.stop.event.is_set() and not self.cancelled:
            self._on_stop(self.agent.stop.reason)
        with self._lock:
            if not self.cancelled:
                return False
            task['status'] = status
            task['reason'] = self.stop_reason or task.get('reason') or 'stopped'
        # Never keep the cancellation lock across disk I/O or a UI callback.
        task['finishedAt'] = _now()
        self._audit(task, phase='task_done', status=status, executed=task['executed'], stop_reason=task['reason'])
        self._save(task)
        return True

    def _plan(self, goal: str, max_steps: int, deadline: float) -> list[dict[str, Any]]:
        """Only a provider request can outlive cancellation; it has no executor."""
        cfg = copy.deepcopy(self.cfg)
        pending = Future()
        stop_event = self.agent.stop.event

        def request():
            if stop_event.is_set() or not pending.set_running_or_notify_cancel():
                return
            try:
                pending.set_result(model_client.plan_task_steps(cfg, goal, max_steps))
            except Exception as exc:
                pending.set_exception(exc)

        worker = threading.Thread(target=request, daemon=True, name='dictascript-task-plan')
        worker.start()
        while worker.is_alive():
            worker.join(.04)
            if self.cancelled or self.agent.stop.should_stop():
                pending.cancel()
                return []
            if worker.is_alive() and time.monotonic() >= deadline:
                pending.cancel()
                raise TimeoutError('task deadline')
        if self.cancelled or stop_event.is_set():
            return []
        plan = pending.result()
        steps = plan.get('steps') if isinstance(plan, dict) else None
        if (not isinstance(steps, list) or len(steps) > max_steps or any(
                not isinstance(s, dict) or not isinstance(s.get('title'), str) or not s['title'].strip()
                for s in steps)):
            raise ValueError('incomplete task plan')
        return steps

    def _cfg_limit(self, key: str, default: Any) -> Any:
        try:
            t = self.cfg.get("task") if isinstance(self.cfg.get("task"), dict) else {}
            v = t.get(key)
            return default if v is None else v
        except Exception:
            return default

    def run(self, goal: str, *, max_steps: int | None = None,
            max_retries: int | None = None) -> dict[str, Any]:
        goal = str(goal or "").strip()
        if not goal:
            return {"ok": False, "route": "task", "error_code": "E_EMPTY", "error": "长任务目标为空"}
        try:
            max_steps = int(max_steps if max_steps is not None
                            else self._cfg_limit("max_steps", DEFAULT_MAX_STEPS))
            max_retries = int(max_retries if max_retries is not None
                              else self._cfg_limit("max_retries", DEFAULT_MAX_RETRIES))
        except Exception:
            max_steps, max_retries = DEFAULT_MAX_STEPS, DEFAULT_MAX_RETRIES
        max_steps = max(1, min(HARD_MAX_STEPS, max_steps))
        max_retries = max(0, min(5, max_retries))
        try:
            max_seconds = float(self._cfg_limit("max_seconds", DEFAULT_MAX_SECONDS))
            if not math.isfinite(max_seconds) or max_seconds <= 0:
                raise ValueError('invalid time budget')
        except Exception:
            max_seconds = DEFAULT_MAX_SECONDS
        deadline = time.monotonic() + max_seconds
        tid = "TASK-" + time.strftime("%Y%m%d-%H%M%S") + "-" + hashlib.sha1(
            (goal + str(time.time_ns())).encode("utf-8")).hexdigest()[:4]
        task: dict[str, Any] = {
            "schema": TASK_SCHEMA, "id": tid, "goal": goal, "status": "planning",
            "createdAt": _now(), "startedAt": time.time(),
            "max_steps": max_steps, "max_retries": max_retries, "max_seconds": max_seconds,
            "steps": [], "current": -1, "executed": 0, "error": "",
        }
        self._save(task)
        if self._check_stop(task):
            return self._return(task, cancelled=True)
        try:
            raw_steps = self._plan(goal, max_steps, deadline)
        except Exception as exc:  # noqa: BLE001
            if self._check_stop(task):
                return self._return(task, cancelled=True)
            if isinstance(exc, TimeoutError):
                task['reason'] = 'timeout'
                msg = '任务拆解超过时间上限，未执行任何动作。'
            else:
                # A provider exception may include a request payload or key.
                msg = '任务拆解失败，请检查模型连接、计划格式和步数上限。没有执行动作。'
            task["status"] = "failed"
            task["error"] = msg
            task["finishedAt"] = _now()
            self._audit(task, phase="task_plan", status="failed", error=msg)
            self._save(task)
            return {"ok": False, "route": "task", "task_id": tid, "error_code": "E_TASK_PLAN",
                    "error": msg, "say": msg, "actions": [], "executed": 0,
                    "cancelled": False, "task": task, "task_file": task.get("file")}
        if self._check_stop(task):
            return self._return(task, cancelled=True)
        if not raw_steps:
            msg = "模型没有给出可执行的子步骤"
            task["status"] = "failed"; task["error"] = msg; task["finishedAt"] = _now()
            self._audit(task, phase="task_plan", status="failed", error=msg)
            self._save(task)
            return {"ok": False, "route": "task", "task_id": tid, "error_code": "E_TASK_PLAN",
                    "error": msg, "say": msg, "actions": [], "executed": 0,
                    "cancelled": False, "task": task, "task_file": task.get("file")}
        for i, st in enumerate(raw_steps):
            title = str(st.get("title") or "")
            success = str(st.get("success") or "")
            declared_kind = _normalize_step_kind(st.get("kind") or st.get("type"))
            kind = _resolve_step_kind(declared_kind, title, success)
            entry = {"index": i, "title": title, "success": success, "kind": kind,
                     "status": "pending", "attempts": 0, "executed": 0, "detail": "", "verified": False}
            if declared_kind and declared_kind != kind:
                # Keep an audit trail when the code-side action-cue safety check
                # overrides a mislabelled observe/reply plan step.
                entry["kind_override_from"] = declared_kind
            task["steps"].append(entry)
        task["status"] = "running"
        self._save(task)
        self._audit(task, phase="task_plan", status="planned",
                    steps=[{"index": s["index"], "title": s["title"], "success": s["success"]}
                           for s in task["steps"]])
        try:
            return self._run_loop(task, goal, max_retries, deadline)
        except Exception:
            task["status"] = "failed"
            task["error"] = '长任务执行异常，已停止。请检查当前界面，不会自动重试。'
            task["finishedAt"] = _now()
            for s in task.get("steps") or []:
                if s.get("status") == "running":
                    s["status"] = "failed"; s["detail"] = task['error']
                elif s.get("status") == "pending":
                    s["status"] = "skipped"; s["detail"] = "任务异常中止，未执行"
            self._audit(task, phase="task_step", status="failed", error=task["error"])
            self._audit(task, phase="task_done", status="failed", executed=int(task.get("executed") or 0),
                        error=task["error"])
            try:
                self._save(task)
            except Exception:
                pass
            return self._return(task, cancelled=False)

    def _run_loop(self, task: dict[str, Any], goal: str, max_retries: int, deadline: float) -> dict[str, Any]:
        all_ok = True
        goal_points_only = pointing_only(goal)
        read_only_goal = read_only_request(goal)
        for i, step in enumerate(task["steps"]):
            last_sig, repeat_sig = '', 0
            if self._check_stop(task):
                self._skip_remaining(task, i - 1, "任务已取消，未执行")
                self._save(task)
                return self._return(task, cancelled=True)
            step["status"] = "running"; task["current"] = i; task["executed"] = int(task.get("executed") or 0)
            self._save(task)
            self._audit(task, phase="task_step", step=i, status="running", title=step["title"],
                        success=step["success"], kind=step.get("kind") or "action")
            step_ok = False
            last_detail = ""
            for attempt in range(max_retries + 1):
                if self._check_stop(task):
                    self._skip_remaining(task, i - 1, "任务已取消，未执行")
                    self._save(task)
                    return self._return(task, cancelled=True)
                if time.monotonic() >= deadline:
                    task['reason'] = 'timeout'
                    step['detail'] = '超过总运行时间上限，未继续执行。'
                    break
                step["attempts"] = attempt + 1
                kind = _resolve_step_kind(step.get("kind"), step.get("title"), step.get("success"))
                step["kind"] = kind
                if kind == 'action' and (read_only_goal or step.get('kind_override_from') in TEXT_STEP_KINDS):
                    step['detail'] = '操作步骤与只读要求或计划类型冲突，没有执行。'
                    break
                retry_note = "" if attempt == 0 else (
                    "上一次没有给出符合要求的文本答案。请直接回答当前子步骤，不要用 ask 代替回答。"
                    if kind in TEXT_STEP_KINDS else
                    "上一次没有通过本步验证（未取得实际执行回执）。请换一种可行做法，只完成当前这一小步。"
                )
                if kind in TEXT_STEP_KINDS:
                    kind_line = (
                        "本步是观察/文本步骤：无需操作桌面。请在 say 中给出完整、可核对的答案，"
                        "actions 留空；不要用 ask 代替回答，也不要为了凑动作而操作桌面。"
                    )
                    tail_line = "只回答当前子步骤，不要提前回答后续步骤；给出答案后立即结束。"
                else:
                    kind_line = (
                        "本步是桌面操作步骤：必须实际执行桌面动作；只有动作成功执行并收到回执才算完成。"
                        "不能只用文字声称已完成。"
                    )
                    tail_line = "只做当前子步骤，不要提前执行后续步骤；完成后立即停止操作。"
                previous_lines: list[str] = []
                for j, prev in enumerate(task["steps"][:i]):
                    if prev.get("status") == "done":
                        brief = str(prev.get("detail") or prev.get("success") or "").replace("\n", " ")[:100]
                        previous_lines.append(f"{j + 1}. {str(prev.get('title') or '')[:70]} → {brief}")
                history_block = (
                    "\n已完成步骤摘要（仅供承接，不要重做）：\n" + "\n".join(previous_lines[-5:])
                    if previous_lines else ""
                )
                instr = (
                    f"【长任务 {i + 1}/{len(task['steps'])}】总目标：{goal}\n"
                    f"当前子步骤：{step['title']}\n完成标志：{step['success'] or step['title']}\n"
                    f"{kind_line}\n{retry_note}{history_block}\n{tail_line}"
                )
                try:
                    # A planner may expand a pointer-only goal into a click.
                    # Do not infer intent from generated history or success text.
                    res = self.agent.run(instr, auto_confirm=False, dry_run=False, task_step=True,
                                         task_kind=kind, task_deadline=deadline,
                                         position_only=goal_points_only or pointing_only(step['title']))
                except Exception:  # A partial dispatch cannot be ruled out.
                    res = {'ok': False, 'error_code': 'E_TASK_STEP', 'error': '未取得可靠回执，已停止。'}
                try:
                    waited_ms = max(0, int(res.get("confirm_wait_ms") or 0))
                except Exception:
                    waited_ms = 0
                if waited_ms:
                    # Waiting for the human to approve a high-risk action is not
                    # task execution time.  Pause the deadline for that wait so
                    # a long task does not time out while the user is reading
                    # the confirmation card.
                    deadline += waited_ms / 1000.0
                    task["confirm_wait_ms"] = int(task.get("confirm_wait_ms") or 0) + waited_ms
                execution = res.get('execution') or {}
                rows = execution.get('results') or []
                ex = sum(1 for r in rows if r.get('ok') is True and
                         (r.get('action') or {}).get('action') not in (None, 'ask', 'done'))
                step['executed'] += ex
                task['executed'] += ex
                if res.get('stop_reason') == 'task_timeout' and not self.cancelled:
                    task['reason'] = 'timeout'
                    step['detail'] = '超过总运行时间上限，未继续执行。'
                    break
                if res.get("cancelled") or self.cancelled or execution.get('cancelled'):
                    step["status"] = "cancelled"
                    step["detail"] = str(res.get("say") or res.get("stop_reason") or res.get("error") or "stopped")[:200]
                    task["status"] = "cancelled"; task["reason"] = str(res.get("stop_reason") or self.stop_reason or "stopped")
                    if res.get("error_code") in ("E_MOUSE_RELEASE_FAILED", "E_MOUSE_DOWN_FAILED", "E_DRAG_FAILED"):
                        task["say"] = step["detail"]  # Preserve manual recovery instructions in the final bubble.
                    task["finishedAt"] = _now()
                    self._audit(task, phase="task_step", step=i, status="cancelled",
                                executed=int(res.get("executed") or 0), stop_reason=task["reason"])
                    self._audit(task, phase="task_done", status="cancelled",
                                executed=int(task.get("executed") or 0), stop_reason=task["reason"])
                    self._skip_remaining(task, i, "任务已取消，未执行")
                    self._save(task)
                    return self._return(task, cancelled=True)
                last_detail = str(res.get('error') or res.get('say') or '')[:240]
                step["detail"] = last_detail
                if (not res.get('ok') or res.get('error_code') or res.get('unverified') or
                        execution.get('error_code') or execution.get('verify_failed') or execution.get('unverified')):
                    # A provider error, a policy denial or an uncertain dispatch
                    # is not an invitation to try a different tool automatically.
                    step['detail'] = str(res.get('error') or '动作结果无法核实，已停止，未重试。')[:240]
                    break
                text_answer = _text_completion(kind, res)
                if text_answer and not rows and not execution.get('attempted'):
                    step_ok = True
                    step["verified"] = True
                    step["verification"] = "text"
                    step['verification_scope'] = '仅检查文字答复格式，未独立核实内容。'
                    step["answer"] = text_answer
                    step["detail"] = text_answer[:600]
                    break
                if _action_completion(step, res):
                    step_ok = True
                    step["verified"] = True
                    step["verification"] = "action"
                    step['verification_scope'] = '核对动作回执，未独立核实业务结果。'
                    step['detail'] = f'已核对 {ex} 个动作回执。'
                    break
                if (execution.get('attempted') or (not rows and res.get('executed')) or any(
                        (row.get('action') or {}).get('action') not in ('ask','done') for row in rows)):
                    step['detail'] = '动作回执缺失、不完整或与任务类型不符，已停止，未重试。'
                    break
                last_detail = '没有收到符合本步要求的文字答复或执行回执。'
                step['detail'] = last_detail
                # no-progress guard: repeated identical action batches
                sig = hashlib.sha1(json.dumps(res.get("actions") or [], ensure_ascii=False,
                                              sort_keys=True).encode("utf-8")).hexdigest()
                if sig and sig == last_sig:
                    repeat_sig += 1
                elif sig:
                    last_sig, repeat_sig = sig, 1
                self._audit(task, phase="task_step", step=i, status="retry",
                            attempt=attempt + 1, executed=ex, detail=last_detail)
                if repeat_sig >= 2:
                    step["detail"] = (last_detail + "（相同动作重复，已停止重试）")[:300]
                    break
                if attempt >= max_retries:
                    break
                time.sleep(0.15)
            if step_ok:
                step["status"] = "done"
                self._audit(task, phase="task_step", step=i, status="done", executed=step.get("executed"),
                            attempts=step.get("attempts"), verified=True,
                            kind=step.get("kind") or "action", verification=step.get("verification") or "action")
                self._save(task)
                continue
            step["status"] = "failed"
            if not step.get("detail"):
                step["detail"] = "未执行任何动作或未通过执行验证"
            task["status"] = "failed"; task["error"] = f"第 {i + 1} 步未完成：{step['detail']}"
            self._audit(task, phase="task_step", step=i, status="failed", detail=step["detail"],
                        attempts=step.get("attempts"), verified=False)
            all_ok = False
            # Mark remaining steps explicitly, never leave them ambiguous.
            for later in task["steps"][i + 1:]:
                later["status"] = "skipped"
                later["detail"] = "前一步未完成，任务已停止"
            break
        if all_ok and all(s.get("status") == "done" for s in task["steps"]):
            task["status"] = "done"; task["error"] = ""
            task["finishedAt"] = _now()
            summary = f"已处理 {len(task['steps'])} 步，核对了 {task['executed']} 个动作回执。请核对实际业务结果。"
            answers = [str(s.get("answer") or "").strip() for s in task["steps"]
                       if s.get("status") == "done" and str(s.get("answer") or "").strip()]
            if answers:
                task["answer"] = "\n\n".join(answers)
                task["summary"] = summary
                # Let the final assistant bubble carry the actual text result
                # (e.g. the reply paragraph) instead of only a generic summary.
                task["say"] = task["answer"]
            else:
                task["say"] = summary
        else:
            if task.get('status') == 'running':
                task['status'] = 'failed'
            task["finishedAt"] = _now()
        self._audit(task, phase="task_done", status=task.get("status"),
                    executed=int(task.get("executed") or 0), error=task.get("error") or "")
        self._save(task)
        return self._return(task, cancelled=False)

    def _return(self, task: dict[str, Any], *, cancelled: bool) -> dict[str, Any]:
        ok = task.get("status") == "done"
        say = str(task.get("say") or (("长任务已停止：" + str(task.get("reason") or "已取消"))
                                      if cancelled else
                                      (task.get("error") or f"长任务{task.get('status')}")))
        return {"ok": ok, "route": "task", "task_id": task.get("id"), "task": task,
                "task_file": task.get("file"), "say": say, "actions": [],
                "executed": int(task.get("executed") or 0), "cancelled": bool(cancelled),
                "stop_reason": str(task.get("reason") or "") if cancelled else "",
                "error": "" if ok else ("" if cancelled else str(task.get("error") or say))[:400],
                "error_code": "" if ok or cancelled else "E_TASK_FAILED",
                "audit_file": str(self.agent.paths.get("audit") or "")}
