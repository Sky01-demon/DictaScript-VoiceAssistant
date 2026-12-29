#!/usr/bin/env python
"""DictaScript 语音助手。

Two routes:
  * fast   — deterministic commands (scroll / open allowlisted app / type / key / hotkey / wait):
             NO screenshot, NO model call.
  * vision — capture the primary screen → the selected VLM route → validated plan →
             action review → built-in desktop operations.

Model route:
  * cloud — use an OpenAI-compatible service selected inside DictaScript. Only a
    user-triggered vision instruction sends the current screenshot; no background
    capture/upload. The key is protected by the current Windows profile.
  * local (optional) — loopback-only local VLM (Ollama / OpenAI-compatible).
  * Voice input (WAV / microphone) follows voice.route: sensevoice (default,
    local high-accuracy SenseVoiceSmall via sherpa-onnx), sapi (legacy fallback),
    cloud (DashScope/OpenAI-compatible gateway) or local loopback ASR.
    Screenshots/audio are in-memory or deleted after use; audit logs record
    hashes/metadata, never image/audio base64. See README.md.
"""
from __future__ import annotations

import argparse
import copy
from contextlib import nullcontext
from concurrent.futures import Future
import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from config import (  # noqa: E402
    ConfigError, LocalOnlyViolation, ensure_data_dirs, ensure_local_endpoint, is_loopback_url,
    load_config, public_config, save_config,
)
from router import dictation_text, is_stop_command, route_fast  # noqa: E402
import router  # noqa: E402  (already loaded by the from-import above)

# Phase 5: keep CLI --show-config / --self-check / startup light. The core
# action/model/router helpers stay eager for predictable error and typing
# behaviour; optional command modules resolve on first actual use. Real import
# statements remain in lazy_imports.load_module so Nuitka compiles them all.
from actions import (  # noqa: E402
    ActionPlanError, StopController, describe_action, execute_actions, parse_plan_text,
    norm_to_px, redact_actions_for_audit, screen_size,
)
from model_client import (  # noqa: E402
    ModelResponseError, ModelUnavailable, VoiceUnavailable, ask_vision,
    correct_transcript, transcribe_wav,
)
import model_client  # noqa: E402
from pointer_commands import pointing_only  # noqa: E402
from pointer_guard import PointerGuard  # noqa: E402
from virtual_pointer import AssistantPointer  # noqa: E402
from lazy_imports import LazyModule  # noqa: E402

safety_gate = LazyModule("safety_gate")
script_recorder = LazyModule("script_recorder")
voice_guard = LazyModule("voice_guard")
page_export = LazyModule("page_export")
product_batch = LazyModule("product_batch")
browser_tab = LazyModule("browser_tab")
browser_scroll = LazyModule("browser_scroll")
browser_reviews = LazyModule("browser_reviews")
quick_intents = LazyModule("quick_intents")
host_window = LazyModule("host_window")
voice_reader = LazyModule("voice_reader")
wechat_command = LazyModule("wechat_command")
wechat_entry = LazyModule("wechat_entry")
wechat_session = LazyModule("wechat_session")
wechat_window = LazyModule("wechat_window")
physical_target = LazyModule("physical_target")
window_pointer = LazyModule("window_pointer")
canvas_target = LazyModule("canvas_target")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _new_run_id(prefix: str = "AGT") -> str:
    return f"{prefix}-{time.strftime('%Y%m%d-%H%M%S')}-{hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:6]}"


def _needs_work_window(actions):
    """Only an initial keyboard or implicit close target is known at planning.

    A verified app launch must provide its *own* target at dispatch time.
    Never pass a window handle through a plan, confirmation or task file.
    """
    for a in actions:
        name = a.get('action')
        if name in ('open', 'app_launch'):
            return False
        if name == 'key' and a.get('keys') in ('volumeup','volumedown','volumemute','playpause','nexttrack','prevtrack'):
            continue
        if name in ('type', 'key', 'hotkey') or (name == 'window_close' and not a.get('title')):
            return True
    return False


def _scene_issue(original, current, stage):
    """Only public reason strings, never a handle, class, process or title."""
    if current is None:
        reason = window_pointer.scene_failure() or '未能确认当前可操作的工作窗口。'
        return stage + '_unavailable', reason
    if current == original:
        return '', ''
    if original[:6] != current[:6]:
        return stage + '_identity', '截图时的原窗口已切换或被替换，未复用旧位置。'
    if original[6][:5] != current[6][:5]:
        return stage + '_geometry', '原窗口的位置、大小或缩放已改变，请在窗口稳定后重新指定。'
    return stage + '_state', '原窗口的可操作状态已改变，未按旧位置点击。'


def _entry_plan(cfg, control, dry_run):
    """Only the literal request can propose the entry button, never a generated plan."""
    if not wechat_entry.enabled(cfg):
        return dict(route='fast', actions=[], error_code='E_WECHAT_ENTRY_DISABLED', local_only_action=True,
                    say='当前设置不允许直接点登录按钮。请手动点击微信的“进入微信”，我不会改用其他操作方式。')
    if not dry_run:
        target, reason = wechat_entry.bind()
        if not target:
            return dict(route='fast', actions=[], local_only_action=True,
                        error_code='E_WECHAT_ENTRY_WINDOW', say=reason)
        control.wechat_target = target
        control.entry_from_user = True  # consumed once; never supplied by action JSON
    return dict(route='fast', actions=[{'action':'wechat_entry'}], local_only_action=True,
                say='在本机核对微信登录小窗，只单击一次“进入微信”。扫码和手机确认请自行完成。')


def _wechat_plan(text, candidate, window, fast, cfg, control, dry_run):
    """Bind the literal human request before UIA, correction or model planning.

    A bare name is never a reason to go looking for WeChat in the background.
    Outside WeChat the ordinary button/shortcut route must still work.
    """
    if not (candidate or window):
        return fast
    if not window and fast and fast.get('local_only_action'):
        return fast
    action = window or candidate
    if action['action']=='ask':
        return {'route':'fast','actions':[],'say':action.get('text') or '请说出一个完整的微信会话名称。'}
    if dry_run:
        return {'route':'fast','actions':[action],'say':'预演不读取前台窗口，未执行微信操作。','local_only_action':True}
    safety=cfg.get('safety') or {}
    allowed=set(safety.get('allowed_actions') if safety.get('allowed_actions') is not None else
                ('click','press','screenshot','window_transform'))
    parent='window_transform' if window else 'press'
    if not safety.get('allow_'+action['action'],True) or parent not in allowed:
        return {'route':'fast','actions':[],'say':'安全设置已禁用此微信操作。'}
    # Implicit “点击项目” / “最大化当前窗口” may apply to an already
    # verified work window only. They cannot bring a background chat forward.
    explicit = (wechat_window.parse_command(text, wechat_active=False) == window
                if window else wechat_command.names_wechat(text, candidate))
    target, reason = wechat_session.bind_target(activate=explicit)
    if not target:
        # A parsed named request never falls through to generic vision/OCR
        # clicks on whatever happens to be under the old mouse point.
        return {'route':'fast','actions':[],'error_code':'E_WECHAT_FOREGROUND',
                'say':reason or '请先将微信主窗口放在前台，并保持会话列表可见。'}
    control.wechat_target=target
    control.wechat_reason=reason
    if not window and safety_gate.direct(cfg) and 'click' not in allowed:
        return {'route':'fast','actions':[],'say':'当前配置未开放微信会话的系统单击。'}
    control.wechat_visual=bool(not window and (safety_gate.independent(cfg) or safety_gate.direct(cfg)) and not safety.get('block_pointer')
                               and {'click','screenshot'}<=allowed)
    return {'route':'fast','actions':[action],'local_only_action':True,
            'say':('只调整已核对的微信主窗口，不使用键盘或鼠标。' if window else
                   '只在本机选择微信左侧的同名会话并核对标题，不会发送消息。')}


def _probe_coordinate_targets(actions: list[dict[str, Any]]) -> None:
    """Use local UIA only, even if a plan already claims to know the targets."""
    coords = [a for a in actions if a.get("action") in ("click", "drag")]
    if not coords:
        return
    try:
        from rpa_backend import uia
        size = screen_size()
    except Exception:
        uia = None

    def probe(x, y):
        if uia is None:
            return None
        try:
            return uia.at_point(*norm_to_px(x, y, size)).get("info")
        except Exception:
            return None  # A failed start must not prevent probing the end.

    for a in coords:
        safety_gate.annotate_uia_target(a, probe(a["x"], a["y"]))
        if a["action"] == "drag":
            points = a.get("points")
            end = points[-1] if points else (a["x2"], a["y2"])
            safety_gate.annotate_uia_target(a, probe(*end), endpoint=True)


def _mask_overlay_region(image: Any, rect: Any, screen_size: tuple[int, int] | None = None) -> list[int] | None:
    """Paint the voice-window rectangle out of a screenshot, never hiding the window.

    ``rect`` is (left, top, width, height) in physical screen pixels. The image
    may already have been resized for the model; scale the rectangle into the
    image coordinate space. Returns the masked [x, y, w, h] or None.
    """
    if not rect:
        return None
    try:
        x, y, w, h = (int(float(v)) for v in rect)
    except Exception:
        return None
    if w <= 0 or h <= 0:
        return None
    sw, sh = screen_size if screen_size else (image.width, image.height)
    if sw <= 0 or sh <= 0:
        return None
    sx, sy = image.width / float(sw), image.height / float(sh)
    x0 = max(0, min(image.width - 1, int(round(x * sx))))
    y0 = max(0, min(image.height - 1, int(round(y * sy))))
    x1 = max(0, min(image.width, int(round((x + w) * sx))))
    y1 = max(0, min(image.height, int(round((y + h) * sy))))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    from PIL import ImageDraw, ImageFont
    draw = ImageDraw.Draw(image)
    fill = (16, 21, 30)
    border = (255, 190, 72)
    draw.rectangle([x0, y0, x1 - 1, y1 - 1], fill=fill, outline=border,
                   width=max(2, min(5, int(min(x1 - x0, y1 - y0) * 0.012))))
    label = "DictaScript voice bar (self) - ignored"
    size = max(13, min(30, int((y1 - y0) * 0.13)))
    try:
        font = ImageFont.truetype("segoeuib.ttf", size)
    except Exception:
        try:
            font = ImageFont.truetype("segoeui.ttf", size)
        except Exception:
            font = ImageFont.load_default()
    try:
        draw.text((x0 + 12, y0 + max(8, (y1 - y0 - size) // 2)), label,
                  fill=(255, 224, 151), font=font)
    except Exception:
        pass
    return [x0, y0, x1 - x0, y1 - y0]


@dataclass
class RunHooks:
    """Optional hooks used by the Tk bar (all called from the worker thread except the confirm event wait)."""
    status: Callable[[str, str], None] | None = None
    before_capture: Callable[[], bool | None] | None = None
    after_capture: Callable[[], None] | None = None
    # r23: a callback returning the voice-window rect in physical screen px.
    # capture_screen() masks this area instead of hiding the always-on-top bar.
    capture_mask_rect: Callable[[], tuple[int, int, int, int] | None] | None = None
    # Transient text must be removed before acquisition, not after ImageGrab.
    clear_caption: Callable[[], None] | None = None
    # False means the host did not move/hide, so no compositor wait is needed.
    before_execute: Callable[[], bool | None] | None = None
    after_execute: Callable[[], None] | None = None
    confirm: Callable[[dict[str, Any]], bool] | None = None
    plan: Callable[[dict[str, Any]], None] | None = None
    show_pointer: Callable[..., bool] | None = None
    # Local-only geometry for avoiding an already bound login dialog. Never
    # attach HWNDs, positions or other private data to a plan or audit record.
    avoid_entry: Callable[[tuple[int,int,int,int]], bool] | None = None


class _RunStop:
    """Per-run cancellation view.

    A run is cancelled when: its own token was set by a stop request, a newer
    run superseded it (epoch mismatch), or the shared stop controller reports a
    hotkey/user stop. A later run's ``self.stop.reset()`` can never clear an
    earlier run's token — this is the epoch/counter rule from OpenSky.
    """

    def __init__(self, agent: "DesktopAgent", token: dict[str, Any]):
        self.agent = agent
        self.token = token
        self.pointer_guard = None
        self.independent = False
        self.pointer = None
        self.bindings = {}
        self.pointer_size = None
        self.page_target = None
        self.product_ticket = None
        self.tab_target = None
        self.browser_request = None
        self.wechat_target = None
        self.wechat_visual = False
        self.entry_from_user = False
        self.direct_mode = False
        self.physical_points = {}
        self.input_hwnd = None
        self.deadline = None

    @property
    def reason(self) -> str:
        return str(self.token.get("reason") or self.agent.stop.reason or "stopped")

    @property
    def event(self) -> threading.Event:
        # A later run can clear the shared stop event, but never this token.
        return self.token['cancel']

    def _mark(self, reason: str) -> None:
        if not self.token["cancel"].is_set():
            self.token["reason"] = reason or "stopped"
        self.token["cancel"].set()

    def check(self, *, watch_takeover: bool = False) -> bool:
        if self.token["cancel"].is_set():
            return True
        if self.deadline is not None and time.monotonic() >= self.deadline:
            self._mark('task_timeout')
            return True
        if self.token.get("epoch") != self.agent._epoch:
            self._mark("superseded")
            return True
        if self.pointer_guard is not None and self.pointer_guard.taken_over():
            self._mark('takeover')
            return True
        if self.pointer_guard is not None and self.direct_mode and (not safety_gate.direct(self.agent.cfg)
                or (self.agent.cfg.get('safety') or {}).get('block_pointer')):
            self._mark('pointer_mode_changed')
            return True
        if self.agent.stop.check(watch_takeover=watch_takeover):
            self._mark(self.agent.stop.reason or "stopped")
            return True
        return False

    def should_stop(self) -> bool:
        return self.check(watch_takeover=False)

    def request_stop(self, reason: str = "user_stop") -> None:
        self._mark(reason)

    def arm_takeover(self) -> None:
        self.agent.stop.arm_takeover()

    def disarm_takeover(self) -> None:
        self.agent.stop.disarm_takeover()

    def reset(self) -> None:
        # A per-run controller never resets itself; resetting is exclusively
        # the start-of-a-new-run operation on DesktopAgent.stop.
        return None


class DesktopAgent:
    def __init__(self, cfg: dict[str, Any], hooks: RunHooks | None = None):
        self.cfg = cfg
        self.hooks = hooks or RunHooks()
        self.pointer = AssistantPointer(self.hooks.show_pointer)
        self.paths = ensure_data_dirs(cfg)
        self.stop = StopController(cfg)
        self.last_run_id = ""
        # Last few user/assistant turns for webui follow-ups ("确认/继续/发给它").
        # Only used for vision prompt context; never written to audit logs.
        self._recent_context = ""
        self._runs_lock = threading.Lock()
        self._submission = threading.local()
        self._epoch = 0
        self._active_run: dict[str, Any] | None = None
        self.stop.add_listener(self._on_stop_request)
        # 跨批次防循环：只保存 (时间戳, 批次签名) — 签名是哈希，不含输入原文。
        self._batch_history: list[tuple[float, str]] = []

    def _on_stop_request(self, reason: str) -> None:
        with self._runs_lock:
            self._cancel_active(reason or 'stopped')

    def _cancel_active(self, reason: str) -> None:
        # Called under _runs_lock. Older epochs are already cancelled, so
        # retaining their events (and Windows handles) buys us nothing.
        tok = self._active_run
        if tok is not None and not tok['cancel'].is_set():
            tok['reason'] = reason
            tok['cancel'].set()

    def _begin_run(self) -> dict[str, Any]:
        # An async GUI submission resets *before* it is published as busy. A
        # subsequent stop must survive routing, planning and every task step.
        if not getattr(self._submission, 'armed', False):
            self.stop.reset()
        with self._runs_lock:
            self._cancel_active('superseded')
            self._epoch += 1
            tok = {"epoch": self._epoch, "cancel": threading.Event(), "reason": ""}
            self._active_run = tok
            return tok

    # ---- local audit -------------------------------------------------------
    def _audit(self, entry: dict[str, Any]) -> None:
        try:
            # Persist only execution metadata. Do not retain arbitrary text from
            # the prompt, a provider error, a control name or a desktop receipt.
            rec = {"ts":_now_iso(), "app":"DictaScript"}
            for k,v in entry.items():
                if type(v) in (int,float,bool):
                    rec[k]=v
                elif k in ('phase','route','model_route','run_id','decision','reason','stage','guard',
                           'error_code','block_code','stop_reason','method','voice_route','task_id') and (
                        isinstance(v,str) and re.fullmatch(r'[a-zA-Z0-9_.:-]{1,96}',v)):
                    rec[k]=v
            if entry.get('phase')=='local_uia_skip' and entry.get('error'):
                rec['error']='控件摘要不可用'
            if 'categories' in entry:
                rec['categories']=[c for c in entry.get('categories') or [] if c in safety_gate.CATEGORY_LABELS]
            if 'actions' in entry:
                rec['actions']=[{'action':a['action']} for a in entry['actions'] if isinstance(a,dict)
                                and re.fullmatch(r'[a-z_]{1,40}',str(a.get('action') or ''))]
            diag=entry.get('entry_diag') or next((r.get('entry_diag') for r in entry.get('results') or []
                                                 if isinstance(r,dict) and r.get('entry_diag')),None)
            if isinstance(diag,dict):
                rec['entry_diag']={k:v for k,v in diag.items() if type(v) is int and k in
                                   ('width','height','dpi','stage','blank','candidates','render','band','renderer','part','hit')}
            with open(self.paths["audit"], "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _status(self, text: str, kind: str = "info") -> None:
        if self.hooks.status:
            try:
                self.hooks.status(text, kind)
            except Exception:
                pass

    # ---- local screenshot (primary display) --------------------------------
    def capture_screen(self, run_id: str) -> dict[str, Any]:
        # This is the live vision capture boundary. Do not acquire pixels if
        # the selected provider has no usable endpoint, key or model.
        if (self.cfg.get('model') or {}).get('route') == 'local':
            if not model_client._vision_url(self.cfg)[2].strip():
                raise ModelUnavailable('请先在设置中填写本地模型 ID。')
        else:
            model_client._cloud_target(self.cfg)
        from PIL import ImageGrab
        if self.hooks.clear_caption:
            self.hooks.clear_caption()
        img = ImageGrab.grab()  # primary display; coordinates match ImageGrab / SendInput physical pixels
        width, height = img.size
        sc = self.cfg.get("screenshot") or {}
        max_edge = int(sc.get("max_edge") or 1280)
        quality = int(sc.get("jpeg_quality") or 82)
        out = img if img.mode == "RGB" else img.convert("RGB")
        long_edge = max(out.size)
        if long_edge > max_edge:
            ratio = max_edge / float(long_edge)
            out = out.resize((max(1, int(out.width * ratio)), max(1, int(out.height * ratio))))
        masked_rect = None
        original_mask = None
        if self.hooks.capture_mask_rect:
            original_mask = self.hooks.capture_mask_rect()
            masked_rect = _mask_overlay_region(out, original_mask, (width, height))
        buf = io.BytesIO()
        # Same quality and decoded pixels as optimize=True; skipping the extra
        # optimization pass saves ~3 ms per captured frame (Phase 5).
        out.save(buf, format="JPEG", quality=quality, optimize=False)
        jpeg = buf.getvalue()
        sha = hashlib.sha256(jpeg).hexdigest()
        retained_path = ""
        if sc.get("retain"):
            sdir = self.paths["screenshots"]
            sdir.mkdir(parents=True, exist_ok=True)
            p = sdir / f"{run_id}.jpg"
            p.write_bytes(jpeg)
            retained_path = str(p)
            try:
                files = sorted(sdir.glob("*.jpg"), key=lambda x: x.stat().st_mtime, reverse=True)
                for old in files[max(1, int(sc.get("retain_max") or 20)):]:
                    old.unlink(missing_ok=True)
            except Exception:
                pass
        return {
            "jpeg": jpeg, "jpeg_bytes": len(jpeg), "sha256": sha,
            "model_width": out.width, "model_height": out.height,
            "screen_width": width, "screen_height": height,
            "retained_path": retained_path,
            "overlay_mask_rect": masked_rect,
            # Never place the unscaled image in a prompt, receipt or audit.
            **({'_direct_frame':img,'_direct_mask':original_mask} if safety_gate.direct(self.cfg) or
               (host_window.bound() and not safety_gate.independent(self.cfg)) else {}),
        }

    # ---- confirmation ------------------------------------------------------
    def _ask_confirm(self, plan: dict[str, Any], meta: dict[str, Any] | None = None) -> bool:
        payload = {**plan, "model_meta": meta or {}}
        if self.hooks.confirm:
            try:
                return bool(self.hooks.confirm(payload))
            except Exception:
                return False
        return False

    # ---- main entry --------------------------------------------------------
    # ---- reusable-script recording (delegates to script_recorder) ----------
    def record_start(self, name: str = "") -> dict[str, Any]:
        return script_recorder.start_session(self.paths, name)

    def record_stop(self) -> dict[str, Any]:
        return script_recorder.finish_session(self.paths)

    def record_status(self) -> dict[str, Any]:
        return script_recorder.status(self.paths)

    def record_discard(self) -> dict[str, Any]:
        return script_recorder.discard_session(self.paths)

    def run_task(self, goal: str, *, on_update=None, **kwargs: Any) -> dict[str, Any]:
        """Decompose a high-level goal and execute one verified step at a time."""
        from task_runner import TaskRunner
        armed = getattr(self._submission, 'armed', False)
        if not armed:
            self.stop.reset()
        self._submission.armed = True  # No step may clear a stop that arrived during planning.
        runner = TaskRunner(self, on_update=on_update)
        session_id = None
        result = None
        try:
            if script_recorder.has_session(self.paths):
                session_id = script_recorder.status(self.paths).get('id')
            result = runner.run(goal, **kwargs)
            return result
        finally:
            # Persistent native sidecars must not retain completed task objects.
            self.stop.remove_listener(runner._listener)
            self._submission.armed = armed
            if session_id and (not result or not result.get('ok') or result.get('cancelled')):
                # A failed later step may not reach execute_actions at all.
                # Never offer the successful prefix as a complete recording.
                script_recorder.mark_incomplete(self.paths, session_id)

    def _text_turn(self, instruction, base, control, dry_run):
        """One text call, no desktop dependencies. A late reply cannot execute."""
        started=time.monotonic()
        result={'run_id':base['run_id'],'route':'text','actions':[],'descriptions':[],
                'executed':0,'dry_run':dry_run,'ok':True,'cancelled':False,
                'model':{'route':base['model_route']},'audit_file':str(self.paths['audit'])}
        box={}
        request_cfg = copy.deepcopy(self.cfg)
        def request():
            try:
                if not control.token['cancel'].is_set() and not self.stop.event.is_set():
                    box['answer']=model_client.answer_text(request_cfg,instruction)
            except Exception as exc:
                # Provider exceptions can contain request fragments or secrets.
                box['error']='E_LOCAL_ONLY' if isinstance(exc,LocalOnlyViolation) else 'E_TEXT_RESPONSE'
        if dry_run:
            result['say']='纯文字问答预演，不截图、不操作电脑。'
        elif not control.should_stop():
            self._status('正在回答 · 仅使用本条文字，不看屏幕','thinking')
            worker=threading.Thread(target=request,daemon=True,name='voice-text-only')
            worker.start()
            while worker.is_alive() and not control.should_stop():
                worker.join(.04)
        if control.should_stop():
            result.update(cancelled=True,stop_reason=control.reason,say='已停止回答，未操作电脑。')
        elif not dry_run:
            if 'answer' in box:
                result['say']=box['answer']
            else:
                msg=('内网模式不调用云端问答，请切换至本地模型。' if box.get('error')=='E_LOCAL_ONLY' else
                     '未收到完整文字回答，请检查所选模型或稍后重试。没有转为看屏操作。')
                result.update(ok=False,error_code=box.get('error','E_TEXT_RESPONSE'),error=msg,say=msg)
        elapsed=int((time.monotonic()-started)*1000)
        result['model']['elapsed_ms']=elapsed
        self._audit({'run_id':base['run_id'],'phase':'result','route':'text','executed':0,
                     'ok':result['ok'],'cancelled':result['cancelled'],'error_code':result.get('error_code'),
                     'screenshot_taken':False,'elapsed_ms':elapsed,'answer_len':len(result['say'])})
        return result

    def run_agent(self, instruction: str, *, auto_confirm: bool = False, dry_run: bool = False,
                  confirm_hook=None, source: str = "user") -> dict[str, Any]:
        """Run the phase-2 Tool Registry + seven-phase Agent Loop runtime.

        Kept separate from run()/run_task() so legacy callers and their contracts are untouched.
        """
        import agent_runtime
        rt = agent_runtime.get_runtime(self)
        confirm_cb = confirm_hook if callable(confirm_hook) else (None if auto_confirm else getattr(self.hooks, "confirm", None))
        if auto_confirm and confirm_cb is None:
            confirm_cb = lambda _payload: True
        res = rt.run_turn(str(instruction or "").strip(), confirm_cb=confirm_cb, dry_run=bool(dry_run))
        try:
            self.last_run_id = str(res.get("run_id") or "")
            self._audit({"run_id": res.get("run_id") or "", "phase": "result", "route": "agent_core",
                         "ok": bool(res.get("ok")), "verified": bool(res.get("verified")),
                         "goal_verified": bool(res.get("goal_verified")), "cancelled": bool(res.get("cancelled")),
                         "executed": int(res.get("executed") or 0), "error_code": str(res.get("error_code") or ""),
                         "model_called": bool((res.get("agent") or {}).get("model_calls")), "source": source})
        except Exception:
            pass
        return res

    def run(self, instruction: str, *, auto_confirm: bool = False, dry_run: bool = False,
            allow_high_risk: bool = False, task_step: bool = False,
            source: str = "user", position_only: bool = False,
            task_kind: str = 'action', task_deadline: float | None = None) -> dict[str, Any]:
        instruction = str(instruction or "").strip()
        original_instruction = instruction
        read_only_step = task_step and task_kind != 'action'
        # Phase 5: pure wait commands are fully determined by the local wait
        # rule. For canonical user utterances the detectors below are provably
        # empty, so evaluate the rule first and skip loading unrelated modules.
        early_wait = None
        if (source == 'user' and not task_step and not position_only and instruction
                and router.looks_like_wait(instruction)):
            wait_matched, wait_plan = router.match_wait(instruction, self.cfg)
            if wait_matched:
                early_wait = wait_plan
        if early_wait is not None:
            bring = False
            position_only = position_only or pointing_only(instruction)
        else:
            bring = wechat_entry.recovery_requested(instruction)
            if bring or wechat_entry.probe_requested(instruction):
                if dry_run or task_step or position_only or source!='user':
                    return dict(ok=True,route='fast',actions=[],executed=0,dry_run=dry_run,cancelled=False,
                                local_diagnostic=True,model_called=False,screenshot_taken=False,actions_attempted=False,
                                say='只接受你直接发出的按钮检测指令。本次未读取微信，也没有点击。')
                return self.probe_wechat_local(entry_button=True,bring=bring)
            if not task_step and instruction in ('检测微信', '检查微信'):
                if dry_run or position_only or source != 'user':
                    return dict(ok=True, route='fast', actions=[], executed=0, dry_run=dry_run, cancelled=False,
                                local_diagnostic=True, model_called=False, screenshot_taken=False, actions_attempted=False,
                                say='未检查实际窗口，没有执行微信操作。')
                return self.probe_wechat_local()
            # Latch before proof-reading. A correction, planner, temporary grant
            # or CLI flag can never broaden a request to indicate a location.
            position_only = position_only or pointing_only(instruction)
        run_id = _new_run_id()
        self.last_run_id = run_id
        t_start = time.time()
        confirm_wait_ms = 0
        model_cfg = self.cfg.get("model") or {}
        model_route = str(model_cfg.get("route") or "cloud").lower()
        policy = (
            "cloud vision via DictaScript settings; screenshot sent only for user-triggered "
            "vision instructions; no background capture; screenshots in-memory unless retain=true"
            if model_route == "cloud" else
            "loopback-only local VLM; screenshots in-memory unless retain=true"
        )
        session_request = window_request = None
        if early_wait is not None:
            # Equivalent to the falsy detector results verified for every pure
            # wait phrase accepted by looks_like_wait().
            dictated = read_only_request = batch_intent = False
            entry_request = entry_related = False
            local_reply = None
            display_only = text_only = False
            audit_text = instruction
        else:
            dictated = dictation_text(instruction) is not None
            read_only_request = not (task_step or dictated) and quick_intents.read_only_request(instruction)
            batch_intent = not dictated and product_batch.mentions(instruction)
            entry_request = wechat_entry.requested(instruction)
            entry_related = entry_request or wechat_entry.mentions_entry(instruction)
            if not entry_request and entry_related:
                # This must precede generic UIA name lookup, which strips quotes
                # and punctuation and would otherwise convert a question to Invoke.
                local_reply = wechat_entry.CLARIFY
            else:
                local_reply = quick_intents.reply(instruction) if not (task_step or dictated) else None
            display_only = not (task_step or dictated) and voice_reader.is_display_request(instruction)
            text_only = (source=='user' and not (batch_intent or task_step or position_only or display_only or local_reply
                                                 or page_export.collection_clarification(instruction))
                         and quick_intents.text_question(instruction))
            if not (dictated or batch_intent or position_only or task_step or display_only or local_reply or text_only or entry_request
                    or browser_reviews.mentions(instruction)) and source == 'user':
                # Check the literal command before correction or vision. The name
                # is never sourced from a model, a chat preview, or task history.
                window_request = wechat_window.parse_command(instruction,wechat_active=True)
                if not window_request:
                    session_request = wechat_command.parse_active_session(instruction)
            audit_text = ('[微信登录请求]' if entry_related else '[微信会话选择]' if session_request else
                          '[听写输入]' if dictated else '[商品详情采集]' if batch_intent else '[文字问答]' if text_only else instruction)
        base = {
            "run_id": run_id, "instruction": audit_text,
            "local_only": bool(self.cfg.get("local_only")),
            "model_route": model_route, "policy": policy,
        }
        self._audit({**base, "phase": "start", "model": {k: model_cfg.get(k) for k in ("route", "provider", "base_url", "model")}})

        if not instruction:
            return {"ok": False, "run_id": run_id, "error_code": "E_EMPTY", "error": "指令为空"}
        if is_stop_command(instruction):
            self._audit({**base, "phase": "result", "route": "stop", "cancelled": True, "stop_reason": "stop_command", "say": "已停止（未执行任何操作）"})
            return {"ok": True, "run_id": run_id, "route": "stop", "cancelled": True, "stop_reason": "stop_command", "say": "已停止（未执行任何操作）", "actions": []}
        # r23 R1: content-free fillers / fragments never reach a model or action.
        if not task_step and not local_reply and voice_guard.is_ignorable_fragment(instruction):
            ignore_say = voice_guard.ignore_say(instruction)
            self._audit({**base, "phase": "ignored_voice_fragment", "route": "ignore",
                         "say": ignore_say, "executed": 0, "model_called": False})
            self._status(ignore_say, "info")
            return {"ok": True, "run_id": run_id, "ignored": True, "route": "ignore",
                    "executed": 0, "actions": [], "say": ignore_say,
                    "cancelled": False, "model_called": False}

        # Epoch token for this run. Only this start-of-run path resets the shared
        # stop controller; stop requests during confirm/model wait are preserved.
        run_token = self._begin_run()
        run_stop = _RunStop(self, run_token)
        run_stop.deadline = task_deadline

        def stop_before_dispatch():
            note = {'task_timeout': '超过任务时间上限，未继续执行。',
                    'input_target_changed': '原输入窗口已切换或无法核实，请将目标窗口置于前台后重试。'}.get(
                        run_stop.reason, '操作已停止，没有继续执行。')
            self._audit({**base, 'phase':'result', 'route':'stop', 'cancelled':True,
                         'stop_reason':run_stop.reason, 'executed':0})
            return dict(ok=False, cancelled=True, run_id=run_id, route='stop', actions=[], executed=0,
                        stop_reason=run_stop.reason, say=note)

        if (getattr(self._submission, 'armed', False) and self.stop.event.is_set()) or run_stop.should_stop():
            return stop_before_dispatch()

        # ---- route ----------------------------------------------------------
        if text_only:
            return self._text_turn(instruction,base,run_stop,dry_run)
        if local_reply or display_only:
            say=local_reply or '字号只在助手内调节，不进行桌面点击或缩放。'
            result=dict(ok=True,route='fast',say=say,actions=[],executed=0,descriptions=[],
                        dry_run=dry_run,cancelled=False,model_called=False,screenshot_taken=False,
                        elapsed_ms=int((time.time()-t_start)*1000))
            self._audit({**base,'phase':'result',**result})
            self._status(say,'info')
            return dict(result, run_id=run_id,audit_file=str(self.paths['audit']))
        initial_mode = safety_gate.pointer_mode(self.cfg)
        independent = initial_mode=='independent'
        run_stop.direct_mode = initial_mode=='physical_direct'
        native = host_window.bound() and not dry_run
        pin_physical = run_stop.direct_mode or (native and not independent)
        # A pure-wait plan never consults screen geometry (only routing/pointer/
        # draw/vision paths do), so avoid the DPI/Win32 helper import for it.
        size = None if early_wait is not None else screen_size()
        if early_wait is not None:
            fast = early_wait
        elif entry_request:
            if task_step or source != 'user' or position_only:
                fast = dict(route='fast', actions=[], error_code='E_WECHAT_ENTRY_USER',
                            say='请你单独下达“进入微信”指令，未执行其他来源的登录请求。')
            else:
                fast = _entry_plan(self.cfg, run_stop, dry_run)
        else:
            fast = route_fast(instruction, self.cfg, pointer_size=size, pointer_position=self.pointer.position(size))
            fast = _wechat_plan(instruction,session_request,window_request,fast,self.cfg,run_stop,dry_run)
        # Only a literal, original request authorizes browser navigation. The
        # token and the per-session tab fingerprint never enter the model/log.
        tab_sig = None
        local_actions = (fast or {}).get('actions') or []
        local_action = local_actions[0] if len(local_actions)==1 else {}
        kind = local_action.get('action')
        if kind == 'product_batch' and (task_step or source!='user' or position_only or not fast.get('local_only_action')
                                        or local_action!=product_batch.parse_command(instruction)):
            fast = dict(route='fast',actions=[],error_code='E_BATCH_SCOPE',say='请你单独发出批量采集指令，未读取链接。')
        if kind == 'window_close' and local_action.get('title') == '微信':
            if task_step or position_only or source != 'user' or not wechat_window.close_request(instruction):
                fast = dict(route='fast', actions=[], say='请单独说“关闭微信窗口”，不会按标题猜测。')
            elif not dry_run:
                target, reason = wechat_session.bind_target()
                if not target:
                    fast = dict(route='fast', actions=[], error_code='E_WECHAT_FOREGROUND',
                                say=reason or '未核验到前台微信主窗口，没有关闭窗口。')
                else:
                    run_stop.wechat_target = target
        if kind in ('browser_tab_close','browser_scroll_end','browser_review'):
            adapter = {'browser_tab_close':browser_tab,'browser_scroll_end':browser_scroll,'browser_review':browser_reviews}[kind]
            if (task_step or source != 'user' or position_only or not fast.get('local_only_action')
                    or adapter.parse_command(instruction) != local_action):
                fast = dict(route='fast', actions=[], error_code='E_BROWSER_SCOPE',
                            say='请单独说出需要操作的浏览器标签页、滚动区域或评价筛选项，未操作。')
            elif not dry_run and kind == 'browser_tab_close':
                self._status('正在核对当前标签页…','thinking')
                bound = browser_tab.bind_target(local_action, run_stop.should_stop)
                if not (bound.get('ok') and bound.get('target') and bound.get('signature')):
                    fast = dict(route='fast',actions=[],error_code=bound.get('error_code') or 'E_TAB_WINDOW',
                                say=bound.get('detail') or '未能确定当前选中标签页，没有关闭窗口。')
                else:
                    run_stop.tab_target, tab_sig = bound['target'], bound['signature']
            elif not dry_run:
                run_stop.browser_request = dict(local_action)
        if (kind == 'page_export' and (source != 'user' or task_step or position_only)
                or task_step and page_export.collection_clarification(instruction)):
            fast = dict(route='fast', actions=[], error_code='E_PAGE_SCOPE',
                        say='请单独指定要导出的当前网页和文件格式，未读取或写入内容。')
        if fast and fast.get('local_only_action') and task_step and fast.get('actions'):
            # A planner-generated subgoal is not the original user utterance.
            fast = None
        input_candidate = None
        if native and not read_only_step and (not fast or _needs_work_window(fast.get('actions', []))):
            input_candidate = window_pointer.work_hwnd()
        uia_fast = None
        uia_snap_pre: dict[str, Any] | None = None
        uia_ambiguous: dict[str, Any] | None = None
        if not fast:
            local_name = ""
            try:
                import uia_snapshot
                # r23: never hide the always-on-top bar. uia_snapshot.capture()
                # excludes our own PID and chooses the next normal window in
                # Z order; screenshots mask the bar rectangle in capture_screen().
                # 先为“点击 X”本地候选抓一次；匹配不上走视觉时复用这张快照。
                local_name = str(uia_snapshot.parse_local_click_text(instruction) or "")
                if local_name:
                    snapshot_error = False
                    try:
                        if self.hooks.before_capture and self.hooks.before_capture() is not False:
                            time.sleep(0.16)
                        try:
                            if run_stop.should_stop():
                                return stop_before_dispatch()
                            uia_snap_pre = uia_snapshot.capture()
                        finally:
                            if self.hooks.after_capture:
                                self.hooks.after_capture()
                    except Exception as exc:  # noqa: BLE001
                        snapshot_error = True
                        uia_snap_pre = None
                        self._audit({**base, "phase": "local_uia_skip", "reason": "snapshot_exception",
                                     "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
                    if uia_snap_pre is None:
                        if not snapshot_error:
                            self._audit({**base, "phase": "local_uia_skip", "reason": "snapshot_unavailable"})
                    else:
                        diag: dict[str, Any] = {}
                        uia_fast = uia_snapshot.try_local_click(
                            instruction, self.cfg, snapshot=uia_snap_pre, diag=diag)
                        if not uia_fast:
                            reason = str(diag.get("reason") or "unknown")
                            mcount = int(diag.get("count") or 0)
                            skip = {**base, "phase": "local_uia_skip", "reason": reason, "match_count": mcount}
                            if diag.get("error"):
                                skip["error"] = str(diag["error"])[:240]
                            self._audit(skip)
                            if reason == "ambiguous":
                                uia_ambiguous = {"reason": reason, "count": mcount, "name": local_name}
            except Exception as exc:  # noqa: BLE001
                uia_fast = None
                self._audit({**base, "phase": "local_uia_skip", "reason": "exception",
                             "error": f"{type(exc).__name__}: {str(exc)[:200]}"})
        if uia_ambiguous:
            acount = int(uia_ambiguous.get("count") or 2)
            aname = str(uia_ambiguous.get("name") or "")
            err = f"界面上有 {acount} 个同名按钮「{aname}」，无法确定点哪一个。请补充位置或换个说法（已停止，未交给视觉模型猜测，也未执行任何点击）。"
            self._status(err, "error")
            self._audit({**base, "phase": "error", "route": "uia", "error_code": "E_UIA_AMBIGUOUS",
                         "error": err, "match_count": acount, "reason": "ambiguous"})
            return {"ok": False, "run_id": run_id, "route": "uia", "error_code": "E_UIA_AMBIGUOUS",
                    "error": err, "say": "", "actions": [], "cancelled": False, "executed": 0,
                    "audit_file": str(self.paths["audit"])}
        route = "fast" if fast else ("uia" if uia_fast else "vision")
        correction_info: dict[str, Any] = {}
        # r23: local fast/UIA has already been tried. Only now, immediately
        # before an expensive/vision path, optionally let the configured cloud
        # text model proof-read the transcript (<=4s, original on any failure).
        if run_stop.should_stop():
            return stop_before_dispatch()
        if (route == 'vision' and not task_step and not position_only and
                getattr(self._submission, 'is_voice', True)):
            try:
                corr = correct_transcript(copy.deepcopy(self.cfg), instruction)
            except Exception:
                corr = {"text": instruction, "ok": False, "attempted": True, "changed": False,
                        "model": "", "elapsed_ms": 0, "error": "纠错失败，已保留原文。"}
            if run_stop.should_stop():
                return stop_before_dispatch()
            correction_info = {k: corr.get(k) for k in
                               ("attempted", "ok", "changed", "model", "elapsed_ms", "error")}
            if corr.get("attempted"):
                self._audit({**base, "phase": "voice_correction", **correction_info})
            cand = str(corr.get("text") or "").strip()
            if corr.get("ok") and cand and cand != instruction:
                instruction = cand
                position_only = pointing_only(cand)
                base["instruction"] = ('[微信登录请求]' if wechat_entry.mentions_entry(cand) else
                                       '[商品详情采集]' if product_batch.mentions(cand) else instruction)
                # A proofreader cannot invent a login request on the user's behalf.
                if product_batch.mentions(cand) or product_batch.parse_command(cand):
                    fast2 = {'route':'fast','actions':[], 'say':'请亲自确认商品采集范围，未根据纠错结果访问链接。'}
                elif browser_tab.mentions(cand) or browser_scroll.mentions(cand) or browser_reviews.mentions(cand):
                    fast2 = {'route':'fast','actions':[], 'say':'请直接说出要操作的网页目标，未根据纠错结果操作。'}
                elif wechat_entry.mentions_entry(cand):
                    fast2 = {'route':'fast', 'actions':[], 'say':wechat_entry.CLARIFY}
                elif page_export.parse_command(cand) or page_export.heading_request(cand) or page_export.collection_clarification(cand):
                    fast2 = {'route':'fast', 'actions':[], 'say':'请直接说出需要导出的网页和目标。未写入记事本。'}
                else:
                    fast2 = route_fast(instruction, self.cfg)
                if fast2 and not fast2.get('local_only_action'):
                    fast = fast2
                    route = "fast"
            elif corr.get("ok") and not cand:
                # Model judged the text filler-only: do not send it to vision.
                fast = {"route": "fast", "say": "已忽略语气词/环境闲聊片段（未执行任何动作）",
                        "actions": [], "ignored": True}
                route = "fast"
        say = ""
        actions: list[dict[str, Any]] = []
        model_info: dict[str, Any] = {}
        scene = None
        scene_stage = scene_reason = ''
        self._status("正在识别指令…" if route == "vision" else ("本地 UIA 元素点击" if route == "uia" else "本地快捷指令"), "info")

        if fast:
            say = fast.get("say", "")
            actions = fast.get("actions") or []
            if (not dry_run and fast.get("local_canvas") and len(actions) == 1
                    and actions[0].get("action") == "drag" and actions[0].get("points")):
                try:
                    canvas_target.plan(actions[0], screen_size())
                except (canvas_target.Obstructed, OSError) as exc:
                    msg = str(exc) or "无法确认画布位置，请将画布置于前台。"
                    self._status(msg, "error")
                    self._audit({**base, "phase":"result", "route":"fast", "error_code":"E_CANVAS_BLOCKED", "executed":0})
                    return {"ok":False, "run_id":run_id, "route":"fast", "executed":0, "cancelled":True,
                            "error_code":"E_CANVAS_BLOCKED", "error":msg, "say":msg, "actions":[]}
            self._audit({**base, "phase": "plan", "route": "fast", "say": say, "actions": redact_actions_for_audit(actions), "model_called": False, "screenshot_taken": False})
        elif uia_fast:
            say = uia_fast.get("say", "")
            actions = uia_fast.get("actions") or []
            self._audit({**base, "phase": "plan", "route": "uia", "say": say,
                         "actions": redact_actions_for_audit(actions), "model_called": False, "screenshot_taken": False})
        else:
            # Vision route: capture only for the active DictaScript profile.
            # UIA 控件摘要（只含 Name/ControlType/AutomationId/patterns；不读值、密码框只标类型）
            # 让模型优先回答 press/settext #编号，而不是凭空猜坐标。
            allow_uia = bool(self.cfg.get("uia_snapshot", True))
            request_cfg = copy.deepcopy(self.cfg)
            request_history = self._recent_context
            uia_snap = uia_snap_pre if allow_uia else None
            uia_text = ""
            try:
                if self.hooks.before_capture and self.hooks.before_capture() is not False:
                    time.sleep(0.16)
                try:
                    if run_stop.should_stop():
                        return stop_before_dispatch()
                    # 浮条始终显示（不隐藏、不闪烁）：UIA 摘要排除自身 PID，
                    # 截图则把浮窗所在矩形遮罩掉，两者仍来自同一时段。
                    if uia_snap is None and allow_uia:
                        try:
                            import uia_snapshot
                            uia_snap = uia_snapshot.capture()
                        except Exception:
                            uia_snap = None
                    if (independent or pin_physical) and not dry_run and not position_only:
                        inspect_scene = window_pointer.scene_window if independent else physical_target.scene
                        scene = inspect_scene()
                        if wechat_entry.protected_scene(scene):
                            note = (wechat_entry.CLARIFY if re.search(r'微信|绿色按钮|登录按钮', instruction) else
                                    '当前工作窗口是微信小窗，不能在这里执行其他应用的指令。请先切到目标窗口，例如说“把浏览器前置”。')
                            self._status(note,'info')
                            self._audit({**base,'phase':'result','route':'fast','ok':False,'executed':0,
                                         'error_code':'E_WECHAT_ENTRY_REQUIRED','screenshot_taken':False})
                            return dict(ok=False, route='fast', run_id=run_id, actions=[], executed=0, cancelled=False,
                                        error_code='E_WECHAT_ENTRY_REQUIRED', error=note,
                                        say=note, screenshot_taken=False)
                        if scene is None:
                            scene_stage,scene_reason = _scene_issue(None,None,'initial')
                    if run_stop.should_stop():
                        return stop_before_dispatch()
                    shot = self.capture_screen(run_id)
                    if scene is not None:
                        scene_stage,scene_reason = _scene_issue(scene,inspect_scene(),'capture')
                finally:
                    if self.hooks.after_capture:
                        self.hooks.after_capture()
            except (ConfigError, ModelUnavailable, LocalOnlyViolation) as exc:
                self._status(str(exc), 'error')
                self._audit({**base, 'phase': 'error', 'route': 'vision', 'error_code': 'E_MODEL_CONFIG',
                             'executed': 0, 'screenshot_taken': False})
                return {'ok': False, 'run_id': run_id, 'route': 'vision', 'error_code': 'E_MODEL_CONFIG',
                        'error': str(exc), 'executed': 0, 'screenshot_taken': False}
            except Exception as exc:  # noqa: BLE001
                err = f"本地截图失败：{type(exc).__name__}: {str(exc)[:160]}"
                self._status(err, "error")
                self._audit({**base, "phase": "error", "route": "vision", "error_code": "E_SCREENSHOT", "error": err})
                return {"ok": False, "run_id": run_id, "route": "vision", "error_code": "E_SCREENSHOT", "error": err}
            if run_stop.should_stop():
                return stop_before_dispatch()
            if uia_snap and uia_snap.get("elements"):
                try:
                    import uia_snapshot
                    uia_text = uia_snapshot.prompt_text(uia_snap)
                except Exception:
                    uia_text = ""
            model_meta: dict[str, Any] = {
                "route": model_route,
                "provider": model_cfg.get("provider") if model_route == "local" else "openai_compatible",
                "model": model_cfg.get("model") if model_route == "local" else "",
                "base_url": model_cfg.get("base_url") if model_route == "local" else "",
                "screenshot_sha256": shot["sha256"], "screenshot_bytes": shot["jpeg_bytes"],
                "screen": [shot["screen_width"], shot["screen_height"]],
                "model_image": [shot["model_width"], shot["model_height"]],
                "screenshot_retained": bool(shot["retained_path"]), "screenshot_path": shot["retained_path"],
                "screenshot_overlay_masked": bool(shot.get("overlay_mask_rect")),
                "uia_elements": len((uia_snap or {}).get("elements") or []),
                "voice_correction": correction_info,
            }
            model_info = model_meta
            self._status(
                "正在云端视觉模型思考…（仅本次截图发送给已配置模型；Ctrl+Alt+Q 可急停）"
                if model_route == "cloud" else
                "正在本机视觉模型思考…（截图仅在本机回环；Ctrl+Alt+Q 可急停）",
                "thinking",
            )
            result_box: dict[str, Any] = {}

            def _call() -> None:
                try:
                    if not run_token['cancel'].is_set() and not self.stop.event.is_set():
                        result_box["resp"] = ask_vision(request_cfg, instruction, shot["jpeg"], shot["screen_width"],
                                                        shot["screen_height"], uia_text=uia_text,
                                                        history_text=request_history)
                except Exception as exc:  # noqa: BLE001
                    result_box["error"] = exc

            if run_stop.should_stop():
                return stop_before_dispatch()
            if not independent:
                run_stop.arm_takeover()
            th = threading.Thread(target=_call, name="vision-model-call", daemon=True)
            th.start()
            cancelled = False
            while th.is_alive():
                if run_stop.check(watch_takeover=not independent):
                    cancelled = True
                    break
                time.sleep(0.03)
            if not cancelled:
                cancelled = run_stop.check(watch_takeover=not independent)
            if not independent:
                run_stop.disarm_takeover()
            if not cancelled and run_token["cancel"].is_set():
                cancelled = True
            if cancelled:
                reason = run_stop.reason
                note = {"takeover": "检测到你在模型思考期间接管了鼠标，已取消本次操作（未执行任何动作）。",
                        "hotkey": "检测到急停热键，已取消本次操作（未执行任何动作）。"}.get(reason, "已停止本次操作（未执行任何动作）。")
                self._status(note, "cancelled")
                self._audit({**base, "phase": "result", "route": "vision", "cancelled": True, "stop_reason": reason, "say": note, "actions": [], **model_meta})
                return {"ok": True, "run_id": run_id, "route": "vision", "cancelled": True, "stop_reason": reason, "say": note, "actions": [], "model": model_meta, "audit_file": str(self.paths["audit"])}
            resp = result_box.get("resp")
            if resp is None:
                exc = result_box.get("error")
                if isinstance(exc, LocalOnlyViolation):
                    err, code = str(exc), "E_LOCAL_ONLY"
                elif isinstance(exc, ModelUnavailable):
                    err, code = str(exc), "E_MODEL_UNAVAILABLE"
                elif isinstance(exc, ModelResponseError):
                    err, code = str(exc), "E_MODEL_RESPONSE"
                else:
                    err, code = '视觉模型调用失败，请检查模型配置和网络连接。', 'E_MODEL'
                self._status(err, "error")
                self._audit({**base, "phase": "error", "route": "vision", "error_code": code, "error": err, **model_meta})
                return {"ok": False, "run_id": run_id, "route": "vision", "error_code": code, "error": err, "model": model_meta, "audit_file": str(self.paths["audit"])}
            model_meta.update({
                "endpoint": resp.endpoint, "provider": resp.provider, "model": resp.model, "route": resp.route,
                "elapsed_ms": resp.elapsed_ms, "prompt_chars": resp.prompt_chars,
            })
            model_info = model_meta
            try:
                say, actions = parse_plan_text(resp.raw_text, self.cfg, snapshot=uia_snap)
            except ActionPlanError as exc:
                err = f"模型计划未通过安全校验，已拒绝执行：{str(exc)[:300]}"
                self._status(err, "error")
                self._audit({**base, "phase": "plan_rejected", "route": "vision", "error_code": "E_PLAN_INVALID", "error": err, "raw_text_len": len(resp.raw_text), "actions": [], **model_meta})
                return {"ok": False, "run_id": run_id, "route": "vision", "error_code": "E_PLAN_INVALID", "error": err, "model": model_meta, "audit_file": str(self.paths["audit"])}
            self._audit({**base, **model_meta, 'model_route': model_route, 'phase': 'plan', 'route': 'vision',
                         'say': say, 'actions': redact_actions_for_audit(actions), 'raw_text_len': len(resp.raw_text)})

        if (read_only_step and route != 'vision') or ((read_only_step or read_only_request) and
                any(a['action'] not in ('ask', 'done') for a in actions)):
            # The model prompt is not an access-control boundary. Reject *before*
            # pointer binding, confirmation, script recording or any dispatch.
            note = '只读请求不能操作桌面，已拒绝不符合要求的计划。'
            self._audit({**base, 'phase':'blocked', 'route':route, 'error_code':'E_TASK_READ_ONLY', 'executed':0})
            return dict(ok=False, run_id=run_id, route=route, actions=[], executed=0, cancelled=False,
                        error_code='E_TASK_READ_ONLY', error=note, say=note)
        if native and _needs_work_window(actions):
            if not input_candidate or window_pointer.work_hwnd() != input_candidate:
                run_stop.request_stop('input_target_changed')
                return stop_before_dispatch()
            run_stop.input_hwnd = input_candidate
        manual = quick_intents.manual_prompt(say) if route == 'vision' and actions else None
        if manual:
            say, actions = manual, []
            self._audit({**base, 'phase':'voice_guard', 'guard':'manual_permission', 'executed':0})
        if position_only and any(a['action'] not in ('move','wait','ask','done') for a in actions):
            say = '你只要求定位，已拦下附带操作。请指定屏幕位置或像素坐标。'
            self._audit({**base,'phase':'voice_guard','guard':'pointing_only','route':route,'executed':0})
            actions = []
        if route == 'vision':
            for action in actions:
                if action.get('action') == 'drag':
                    action['_check_voice_bar'] = True
        pointer_error = ''
        if independent:
            run_stop.independent = True
            run_stop.pointer = self.pointer
            run_stop.pointer_size = size
            # A marker never requires a supported/interactive target. Other
            # gestures bind BEFORE confirmation and recheck at dispatch.
            if not dry_run and any(a['action'] in ('click','drag','scroll') for a in actions):
                if self.hooks.clear_caption:
                    self.hooks.clear_caption()
                if route == 'vision' and not run_stop.should_stop():
                    if not scene_reason and (size != (shot['screen_width'],shot['screen_height']) or size != screen_size()):
                        scene_stage = 'display_size'
                        scene_reason = '截图与当前显示尺寸不一致，未使用旧坐标。请检查屏幕缩放或显示器切换。'
                    if not scene_reason:
                        scene_stage,scene_reason = _scene_issue(scene,window_pointer.scene_window(),'planning')
                    pointer_error = scene_reason
                    if pointer_error:
                        self._audit({**base,'phase':'scene_guard','stage':scene_stage,'executed':0,
                                     'elapsed_ms':int((time.time()-t_start)*1000)})
                for i,a in enumerate(actions):
                    if pointer_error:
                        break
                    if a['action'] not in ('click','drag','scroll'):
                        continue
                    if a['action'] != 'scroll' and (self.cfg.get('safety') or {}).get('block_pointer'):
                        continue  # no inspection when even coordinate gestures are prohibited
                    if run_stop.should_stop():
                        break
                    if a['action'] in ('click','drag'):
                        safety_gate.annotate_uia_target(a,None)
                        if a['action']=='drag':
                            safety_gate.annotate_uia_target(a,None,endpoint=True)
                    try:
                        here = bool(fast and fast.get('local_pointer') and (re.search(
                            r'这里|这儿|此处|这个位置|当前位置|当前坐标|所在位置|指针的?位置|鼠标的?位置|here|current',instruction,re.I)
                            or (a['action']=='scroll' and a.get('x') is not None)))
                        run_stop.bindings[i] = self.pointer.bind(a,size,require_previous=here,scene=scene)
                    except Exception as exc:
                        pointer_error = str(exc)[:160] if isinstance(exc,RuntimeError) else '无法核对独立指针下的目标控件。'
                        break
        else:
            _probe_coordinate_targets(actions)
            if (pin_physical and not dry_run and route=='vision' and
                    any(a['action']=='click' for a in actions) and not run_stop.should_stop()):
                try:
                    if scene_reason:
                        raise RuntimeError(scene_reason)
                    if size != (shot['screen_width'],shot['screen_height']) or size!=screen_size():
                        raise RuntimeError('屏幕缩放或尺寸变化，未复用旧坐标。')
                    for i,a in enumerate(actions):
                        if a['action']=='click':
                            pt=norm_to_px(a['x'],a['y'],size)
                            run_stop.physical_points[i]=physical_target.bind(pt,scene,
                                shot.get('_direct_frame'),shot.get('_direct_mask'))
                except Exception as exc:
                    pointer_error = str(exc)[:150] if isinstance(exc,RuntimeError) else '无法核对系统鼠标目标，已停止。'
                finally:
                    shot.pop('_direct_frame',None)

        # r23 R4: a plan that only fills a chat box must not append an implicit
        # send/enter. An explicit “发送” (or 提交) keeps the send trigger.
        if not dry_run and not task_step and actions:
            kept, guard_note = voice_guard.truncate_unintended_send(original_instruction, actions)
            if len(kept) != len(actions):
                removed = len(actions) - len(kept)
                # Bindings are keyed by the plan's original indices. Removing
                # a mid-plan trigger must never retarget a later action.
                if any(a['action'] not in ('wait','done') and a is not actions[i] for i, a in enumerate(kept)):
                    note = '计划含未要求的发送和后续操作，已整批停止。请重新指定操作。'
                    return dict(ok=False, run_id=run_id, route=route, actions=[], executed=0, cancelled=False,
                                error_code='E_UNINTENDED_SEND', error=note, say=note)
                actions = kept
                if not actions and independent:
                    say = '目标是发送或提交控件。没有明确的发送指令，未点击。'
                else:
                    say = (str(say or "").strip() + ("；" if str(say or "").strip() else "") + guard_note).strip()
                self._audit({**base, "phase": "voice_guard", "guard": "unintended_send_truncated",
                             "removed_send_actions": removed, "note": guard_note})
        plan_public = [describe_action(a) for a in actions]
        if independent:
            for i,a in enumerate(actions):
                if a['action'] in ('move','click','drag','scroll'):
                    label = str(a.get('target_label') or '')
                    plan_public[i] = plan_public[i].replace('当前鼠标位置','助手定位区域').replace('鼠标','助手指针')
                    if label:
                        plan_public[i] += ' · ' + label
        meta_public = {"route": route, "independent": independent, "model_route": model_info.get("route") or ("local-uia" if route == "uia" else model_route),
                       "model": {k: model_info.get(k) for k in ("provider", "model", "elapsed_ms")} if model_info else {},
                       "screen": list(screen_size())}

        if self.hooks.plan:
            try:
                self.hooks.plan({"say": say, "actions": actions, "descriptions": plan_public, **meta_public})
            except Exception:
                pass

        # no executable actions (ask / done / empty / local preflight error)
        if not actions or all(a["action"] in ("ask", "done") for a in actions):
            local_error = str(fast.get('error_code') or '') if fast else ''
            self._status(say or "完成", "error" if local_error else "info")
            self._audit({**base, "phase": "result", "route": route, "say": say, "actions": redact_actions_for_audit(actions), "executed": 0, "dry_run": dry_run,
                         'ok': not local_error, **({'error_code':local_error,'error':say} if local_error else {}),
                         'elapsed_ms':int((time.time()-t_start)*1000)})
            return {"ok": not local_error, "run_id": run_id, "route": route, "say": say, "actions": actions, "descriptions": plan_public,
                    "dry_run": dry_run, "executed": 0, "cancelled": False, "model": model_info,
                    **({'error_code':local_error,'error':say} if local_error else {}),
                    "audit_file": str(self.paths["audit"])}

        # ---- safety gate (high-risk confirmation + loop guards) --------------
        gate = safety_gate.assess(original_instruction, actions, self.cfg)
        if original_instruction != instruction:
            gate.requires_confirmation = gate.once = True
            gate.reasons.append('语音纠错改变了原指令，请核对本次操作。')
        if task_step and gate.requires_confirmation:
            gate.once = True  # a generated subgoal cannot inherit standing consent
        if route == 'vision' and any(a['action'] in ('open_url','screenshot') for a in actions):
            gate.requires_confirmation = gate.once = True
            gate.reasons.append('模型建议访问网址或保存屏幕，请核对目标与数据。')
        if pointer_error and not gate.blocked and not run_stop.should_stop():
            gate.blocked,gate.block_code = True,'E_POINTER_TARGET'
            gate.block_reason = pointer_error + (' 未切换到系统鼠标。' if independent else ' 未移动系统鼠标。')
        self._audit({**base, "phase": "gate", **gate.as_dict()})
        batch_sig = ""
        if not dry_run:
            self._batch_history = safety_gate.prune_history(self._batch_history)
            # Separate tabs are distinct effects, even when the user repeats
            # “关掉这个标签页”. The same tab retains the same limit across aliases.
            batch_sig = 'tab:' + tab_sig if tab_sig else safety_gate.batch_signature(actions)
            # Step/retry limits alone cannot detect repeated *successful*
            # side effects across planner-generated subgoals.
            repeated, repeat_msg = (False, "")
            # r23 A5 correction: exemption is by *action type*, never by "new
            # user turn". Pure navigation/display batches (scroll/move/wait/draw)
            # have no external side effect and may repeat freely; any batch with
            # a side-effecting action (key/enter/hotkey/click/type/open/...)
            # keeps the original r21 cross-batch anti-double-send guard intact.
            pure_navigation = bool(actions) and all(
                a.get("action") in {"scroll", "move", "wait", "draw"} or
                (route == "fast" and a.get("action") in ('window_transform','browser_scroll_end')) for a in actions)
            # A batch's identity is only known after the read-only preview.
            if not pure_navigation and kind!='product_batch':
                repeated, repeat_msg = safety_gate.session_repeat_blocked(self._batch_history, batch_sig, self.cfg)
            if gate.blocked or repeated:
                msg = gate.block_reason if gate.blocked else repeat_msg
                code = gate.block_code if (gate.blocked and gate.block_code) else "E_REPEAT_LOOP"
                self._status(f"⛔ {msg}", "error")
                self._audit({**base, "phase": "blocked", "route": route, "error_code": code, "error": msg,
                             'ok':False, 'executed':0, 'elapsed_ms':int((time.time()-t_start)*1000),
                             "actions": redact_actions_for_audit(actions), **gate.as_dict()})
                return {"ok": False, "run_id": run_id, "route": route, "error_code": code, "error": msg,
                        "say": msg, "actions": actions, "descriptions": plan_public, "dry_run": False,
                        "executed": 0, "cancelled": False, "gate": gate.as_dict(), "model": model_info,
                        "audit_file": str(self.paths["audit"])}

        def _stopped_response(reason: str):
            note = {
                "takeover": "你已接管鼠标，本次操作已取消（未执行任何动作）。",
                "hotkey": "检测到急停热键，已取消本次操作（未执行任何动作）。",
                "superseded": "已有更新的指令接管，本次操作已取消（未执行任何动作）。",
            }.get(reason, "已停止本次操作（未执行任何动作）。")
            self._status(note, "cancelled")
            self._audit({**base, "phase": "result", "route": route, "cancelled": True, "stop_reason": reason,
                         "say": note, "actions": redact_actions_for_audit(actions), "executed": 0, **gate.as_dict()})
            return {"ok": True, "run_id": run_id, "route": route, "cancelled": True, "stop_reason": reason,
                    "say": note, "actions": actions, "descriptions": plan_public, "dry_run": False,
                    "executed": 0, "gate": gate.as_dict(), "model": model_info,
                    "audit_file": str(self.paths["audit"])}

        # 任何在 gate 之前/期间到达的停止（或更新指令使得 epoch 失效）都在确认前生效。
        if run_stop.check(watch_takeover=False):
            return _stopped_response(run_stop.reason)

        # ---- confirmation ---------------------------------------------------
        review_each = (self.cfg.get('safety') or {}).get('execution_style')=='review'
        ordinary_confirm = review_each or (
            (route == "vision" and bool(self.cfg.get("confirm_vision", True)))
            or (route in ("fast", "uia") and not bool(self.cfg.get("auto_execute_fast", True)))
        )
        if not review_each and ((gate.independent and safety_gate.display_only(actions)) or (gate.direct and not gate.once)):
            ordinary_confirm = False
        need_confirm = ((not auto_confirm) and ordinary_confirm) or gate.requires_confirmation
        # auto_confirm 只跳过“普通视觉确认”，绝不跳过高风险确认；自动测试要显式传 allow_high_risk=True。
        if auto_confirm and allow_high_risk and not gate.once:
            need_confirm = False
        permanent_used = False
        # Explicit opt-in for users who enabled permanent grants for every
        # grantable category: allow those grants to cover a batch even when a
        # mixed multi-action plan or independent-pointer plan would normally
        # force a one-off confirmation. Payment/credential and blocked
        # (clarify/manual-permission/system) plans are never affected because
        # permanent_grant_allows() refuses excluded categories and blocks
        # return before reaching this point.
        bypass_once = bool((self.cfg.get("safety") or {}).get("bypass_confirm_with_grants"))
        bypass_ok = bool(bypass_once and not (
            set(gate.categories or []) & set(safety_gate.GRANT_EXCLUDED_BY_DEFAULT)))
        grants_allow = safety_gate.permanent_grant_allows(self.cfg, gate.categories)
        if (not review_each and need_confirm and gate.requires_confirmation
                and (not gate.once or bypass_once)
                and (grants_allow or bypass_ok)):
            # Independent explicit user opt-in; never changes auto_confirm semantics.
            need_confirm = False
            # `permanent_used` drives the revocation recheck below; an empty
            # category list (e.g. the vision open_url guard) is cleared by the
            # explicit bypass flag, not by a category grant.
            permanent_used = grants_allow
        if dry_run:
            self._audit({**base, "phase": "decision", "route": route, "decision": "dry_run", "actions": redact_actions_for_audit(actions)})
            self._audit({**base, "phase": "result", "route": route, "say": say, "actions": redact_actions_for_audit(actions), "executed": 0, "dry_run": True})
            self._status("预演（dry-run）：未执行动作", "info")
            return {"ok": True, "run_id": run_id, "route": route, "say": say, "actions": actions, "descriptions": plan_public,
                    "dry_run": True, "executed": 0, "cancelled": False, "gate": gate.as_dict(), "model": model_info, "audit_file": str(self.paths["audit"])}
        if need_confirm and not self.hooks.confirm:
            # CLI/无界面：没有确认渠道就必须拒绝，不能当作已批准。
            msg = "高风险动作需要明确确认，但当前没有确认渠道：已拒绝执行（未执行任何动作）" if gate.requires_confirmation else "需要确认但当前没有确认渠道：已拒绝执行（未执行任何动作）"
            self._status(msg, "cancelled")
            self._audit({**base, "phase": "decision", "route": route, "decision": "rejected_no_confirm_channel",
                         "actions": redact_actions_for_audit(actions), **gate.as_dict()})
            return {"ok": False, "run_id": run_id, "route": route, "say": msg, "error_code": "E_CONFIRM_REQUIRED",
                    "error": msg, "actions": actions, "dry_run": False, "executed": 0, "cancelled": True,
                    "stop_reason": "no_confirm_channel", "gate": gate.as_dict(), "model": model_info,
                    "audit_file": str(self.paths["audit"])}
        if need_confirm:
            review = {}
            if kind=='product_batch':
                self._status('正在本机核对当前网页的商品链接，尚未联网…','thinking')
                preview = product_batch.preview(local_action,lambda: run_stop.should_stop() or not product_batch.enabled(self.cfg))
                if run_stop.should_stop():
                    return _stopped_response(run_stop.reason)
                if not preview.get('ok'):
                    msg = preview.get('detail') or '无法预览商品链接，未访问详情页。'
                    code = preview.get('error_code') or 'E_CATALOG_EMPTY'
                    self._status(msg,'error')
                    self._audit({**base,'phase':'result','route':route,'ok':False,'executed':0,'error_code':code})
                    return dict(ok=False,route=route,run_id=run_id,say=msg,error=msg,error_code=code,executed=0,actions=[])
                batch_sig = 'products:' + preview['signature']
                repeated,_ = safety_gate.session_repeat_blocked(self._batch_history,batch_sig,self.cfg)
                if repeated:
                    msg='刚刚已处理过同一组商品，请先核对结果。这次没有再次访问网站。'
                    self._status(msg,'error')
                    self._audit({**base,'phase':'blocked','route':route,'ok':False,'executed':0,'error_code':'E_REPEAT_LOOP'})
                    return dict(ok=False,route=route,run_id=run_id,say=msg,error=msg,error_code='E_REPEAT_LOOP',executed=0,actions=[])
                # Only the confirmation channel may see these normalized addresses.
                # The plan, log, history, scripts, TTS and final receipt have no URLs.
                review = {'say':preview['summary'], 'product_preview':list(preview['urls'])}
            if any(a.get('action') == 'page_export' for a in actions):
                bound = page_export.bind_target(run_stop.should_stop)
                if not bound.get('ok') or not bound.get('target'):
                    msg = bound.get('detail') or '未能确定要采集的网页，未写文件。'
                    code = bound.get('error_code') or 'E_PAGE_DOCUMENT'
                    self._status(msg, 'error')
                    self._audit({**base, 'phase':'result', 'route':route, 'ok':False, 'error_code':code, 'executed':0})
                    return {'ok':False, 'run_id':run_id, 'route':route, 'error':msg,'say':msg,
                            'error_code':code,'executed':0,'actions':actions,'gate':gate.as_dict(),
                            'cancelled':run_stop.should_stop(),'stop_reason':run_stop.reason if run_stop.should_stop() else ''}
                run_stop.page_target = bound['target']
            if run_stop.should_stop():
                return _stopped_response(run_stop.reason)
            if gate.independent:
                say = '请核对操作内容和目标。助手将使用独立指针，不移动你的鼠标。'
            elif gate.direct:
                say = '请核对具体操作和目标。已选择直接使用系统鼠标，无需另行授权鼠标。'
            elif gate.pointer:
                say = '这次需要使用系统鼠标。只有你同意才执行，移动鼠标即可中止。'
            self._status('等待你单次授权' if gate.once else '等待确认…（Enter 执行 / Esc 取消）', 'waiting')
            confirm_started = time.monotonic()
            approved = self._ask_confirm({"say": say, "actions": actions, "descriptions": plan_public,
                                          "gate": gate.as_dict(), **meta_public, **review}, model_info)
            confirm_wait_ms = max(0, int((time.monotonic() - confirm_started) * 1000))
            if run_stop.deadline is not None:
                run_stop.deadline += confirm_wait_ms / 1000.0
            if not approved:
                self._status("已取消（未执行任何动作）", "cancelled")
                self._audit({**base, "phase": "decision", "route": route, "decision": "rejected_by_user", "actions": redact_actions_for_audit(actions), **gate.as_dict()})
                self._audit({**base, "phase": "result", "route": route, "cancelled": True, "stop_reason": "user_rejected", "say": "已取消（未执行任何动作）", "actions": redact_actions_for_audit(actions), "executed": 0, **gate.as_dict()})
                return {"ok": True, "run_id": run_id, "route": route, "say": "已取消（未执行任何动作）", "actions": actions, "dry_run": False, "executed": 0, "cancelled": True, "stop_reason": "user_rejected", "gate": gate.as_dict(), "model": model_info, "confirm_wait_ms": confirm_wait_ms, "audit_file": str(self.paths["audit"])}
            if kind=='product_batch':
                run_stop.product_ticket = preview['ticket']
            grant_now = not review_each and not gate.once and safety_gate.permanent_grant_allows(self.cfg, gate.categories)
            if grant_now:
                permanent_used = True
            self._audit({**base, "phase": "decision", "route": route,
                         "decision": "approved_by_permanent_grant" if grant_now else "approved_by_user",
                         "actions": redact_actions_for_audit(actions), **gate.as_dict()})
        else:
            _decision = ('direct_pointer' if gate.direct and not permanent_used else
                         'approved_by_permanent_grant' if permanent_used
                          else ("auto_confirm" if auto_confirm else "auto_execute_fast"))
            self._audit({**base, "phase": "decision", "route": route, "decision": _decision,
                         "actions": redact_actions_for_audit(actions)})

        # 确认期间收到急停也绝不能被清除：这里在 execute_actions 之前再按 epoch/令牌复核。
        if run_stop.check(watch_takeover=False):
            return _stopped_response(run_stop.reason)

        # Revocation is immediate: if a grant covered this batch when it was
        # planned/confirmed but has since been revoked, do not use stale cache.
        if permanent_used and not safety_gate.permanent_grant_allows(self.cfg, gate.categories):
            _msg = "永久授权已撤销，本次未执行；请重新下达指令并重新确认。"
            self._status(_msg, "cancelled")
            self._audit({**base, "phase": "result", "route": route, "cancelled": True,
                         "stop_reason": "permanent_grant_revoked", "say": _msg,
                         "actions": redact_actions_for_audit(actions), "executed": 0, **gate.as_dict()})
            return {"ok": True, "run_id": run_id, "route": route, "cancelled": True,
                     "stop_reason": "permanent_grant_revoked", "say": _msg, "actions": actions,
                     "descriptions": plan_public, "dry_run": False, "executed": 0,
                     "gate": gate.as_dict(), "model": model_info, "confirm_wait_ms": confirm_wait_ms,
                     "audit_file": str(self.paths["audit"])}

        # ---- execute --------------------------------------------------------
        if (gate.pointer or any(a.get('action') in ('click', 'drag') for a in actions)) and (
                self.cfg.get('safety') or {}).get('block_pointer'):
            return _stopped_response('pointer_blocked')
        if initial_mode != safety_gate.pointer_mode(self.cfg):
            return _stopped_response('pointer_mode_changed')
        recording_active = script_recorder.has_session(self.paths)
        anchors: dict[int, Any] = {}
        anchor_futures: dict[int, Future] = {}

        def _anchor_fetch(i: int, a: dict[str, Any]) -> Any:
            """Best-effort UIA anchor (slow cross-process call; never on action path)."""
            try:
                from rpa_backend import uia as _uia
                name = str(a.get("action") or "")
                if name == "type":
                    return _uia.focused()
                elif name == "click":
                    from actions import norm_to_px, screen_size as _screen_size
                    w0, h0 = _screen_size()
                    px0, py0 = norm_to_px(a["x"], a["y"], (w0, h0))
                    return _uia.at_point(px0, py0)
            except Exception:
                return None
            return None

        def _capture_anchor(i: int, a: dict[str, Any]) -> None:
            """Start async anchor capture; the click/type itself must not wait for UIA."""
            if (not recording_active or (independent and a.get('action') == 'click') or
                    str(a.get("action") or "") not in ("type", "click")):
                return
            fut: Future = Future()
            anchor_futures[i] = fut
            def _run(idx: int = i, act: dict[str, Any] = a) -> None:
                try:
                    val = _anchor_fetch(idx, act)
                except Exception:
                    val = None
                try:
                    fut.set_result(val)
                except Exception:
                    pass
            th = threading.Thread(target=_run, name="record-anchor", daemon=True)
            th.start()

        exec_res = None
        try:
            with (PointerGuard() if gate.pointer else nullcontext()) as monitor:
                run_stop.pointer_guard = monitor
                if run_stop.should_stop():
                    return _stopped_response(run_stop.reason)
                moved = bool(self.hooks.before_execute and self.hooks.before_execute() is not False)
                if (run_stop.entry_from_user and isinstance(run_stop.wechat_target,wechat_session.Target)
                        and self.hooks.avoid_entry and not run_stop.should_stop()):
                    moved = self.hooks.avoid_entry(run_stop.wechat_target.rect) or moved
                if moved:
                    time.sleep(0.14)
                if run_stop.should_stop():
                    return _stopped_response(run_stop.reason)
                if run_stop.input_hwnd and window_pointer.work_hwnd() != run_stop.input_hwnd:
                    run_stop.request_stop('input_target_changed')
                    return stop_before_dispatch()
                self._status('独立指针 · 你的鼠标可继续使用' if gate.independent else
                             '正在使用鼠标 · 你一移动就停止' if gate.pointer else '正在执行…（Ctrl+Alt+Q 可急停）', 'executing')
                exec_res = execute_actions(actions, run_stop, tolerance=self.cfg.get('tolerance') or {},
                                           on_before_action=_capture_anchor)
        except RuntimeError as exc:
            # Do not retry an unknown dispatch or lose an existing drag-release
            # warning if the monitor tears down unsuccessfully.
            if exec_res is None:
                exec_res = {'results':[], 'executed':0, 'attempted':0}
            exec_res['cancelled'] = True
            if not exec_res.get('error_code'):
                exec_res.update(error_code='E_POINTER_GUARD' if gate.pointer else 'E_OPERATION_STOPPED',
                                stop_reason='safety_stop',error=f'已停止本次操作：{str(exc)[:140]}')
        finally:
            run_stop.pointer_guard = None
            run_stop.entry_from_user = False
            run_stop.product_ticket = None
            run_stop.tab_target = run_stop.browser_request = None
            run_stop.page_target = run_stop.wechat_target = None
            if self.hooks.after_execute:
                try:
                    self.hooks.after_execute()
                except Exception:
                    pass
        # audit results (redact typed text; keep screen coords for local traceability)
        audit_results = []
        for r in exec_res.get("results", []):
            rr = {k: v for k, v in r.items() if k != "action"}
            rr["action"] = redact_actions_for_audit([r.get("action") or {}])[0]
            audit_results.append(rr)
        receipts = exec_res.get('results') or []
        ok = (not exec_res.get('cancelled') and not exec_res.get('verify_failed') and
              not exec_res.get('error_code') and not exec_res.get('error') and len(receipts) == len(actions)
              and all(r.get('ok') is True for r in receipts))
        if not ok and not exec_res.get('cancelled') and not exec_res.get('error_code') and len(receipts) != len(actions):
            exec_res.update(error_code='E_INCOMPLETE_RECEIPT', error='执行回执不完整，已停止。请核对当前界面。')
        stop_reason = exec_res.get("stop_reason", "")
        # Never let the plan's optimistic say text mask a mouse safety stop.
        failure = {k: exec_res[k] for k in ("error_code", "error") if exec_res.get(k)}
        if failure:
            say = failure.get("error") or "执行异常，已停止后续动作。"
        elif (exec_res.get('cancelled') and exec_res.get('results') and
              exec_res['results'][-1].get('file_verified')):
            say = exec_res['results'][-1]['detail']
        elif exec_res.get('cancelled'):
            say = ('鼠标已交还给你，本次剩余操作已取消。' if stop_reason == 'takeover'
                   else '鼠标按键释放未能核实，请先检查按键再操作。' if stop_reason=='mouse_release_failed'
                   else '操作已停止，未继续执行剩余步骤。')
        elif len(actions) == 1 and actions[0].get('action') in ('page_export', 'app_launch','wechat_session','wechat_window','wechat_entry',
                                                               'browser_tab_close','browser_scroll_end','browser_review','product_batch'):
            say = exec_res['results'][0]['detail']
        elif not ok:
            say = next((r.get('detail') for r in exec_res.get('results',[]) if not r.get('ok') and r.get('detail')), '动作未能完成。')
        elif gate.independent:
            last = next((r for r in reversed(exec_res.get('results',[])) if r.get('independent')), None)
            if last:
                say = last['detail']
                if exec_res.get('unverified') and '核实' not in say:
                    say += ' 应用内效果未核实。'
        elif exec_res.get('unverified'):
            say = '已派发操作，尚未确认目标是否完成。请核对当前界面，不会自动重试。'
        # A verified already-selected row, a stopped preflight and an unmatched
        # name are not prior clicks. Do not turn the next attempt into a loop.
        no_press = (len(actions)==1 and actions[0].get('action') in ('wechat_session','wechat_entry','browser_tab_close','browser_review') and
                            all(r.get('attempted') is False for r in exec_res.get('results',[])))
        if not dry_run and not no_press and exec_res.get("attempted", 0) > 0 and batch_sig:
            self._batch_history.append((time.time(), batch_sig))
        unresolved_anchor_ids: set[int] = set()
        if recording_active:
            for _i, _fut in anchor_futures.items():
                if not _fut.done():
                    unresolved_anchor_ids.add(_i)
                else:
                    try:
                        anchors[_i] = _fut.result(timeout=0)
                    except Exception:
                        anchors[_i] = None
        rec_info = None
        if recording_active:
            try:
                rec_info = script_recorder.append_run(
                    self.paths, instruction=original_instruction, route=route, run_id=run_id,
                    actions=actions, exec_res=exec_res, anchors=anchors, allow_replay=not gate.once)
            except Exception as exc:  # noqa: BLE001
                self.warnings_for_record = f"录制追加失败：{type(exc).__name__}: {str(exc)[:120]}"
                rec_info = {"error": self.warnings_for_record}
            if rec_info and rec_info.get("id") and unresolved_anchor_ids:
                # Some successful actions depend on a live identity and are not
                # recordable. Use the recorder's actual mapping, not an offset.
                for i,step_no in (rec_info.get('step_map') or {}).items():
                    if i in unresolved_anchor_ids and i in anchor_futures:
                        script_recorder.register_anchor_future(str(rec_info['id']),step_no,anchor_futures[i])
        self._audit({**base, "phase": "result", "route": route, "say": say, "actions": redact_actions_for_audit(actions),
                     "results": audit_results, "executed": exec_res.get("executed"), "attempted": exec_res.get("attempted"),
                     "cancelled": bool(exec_res.get("cancelled")), "stop_reason": stop_reason, "ok": ok, **failure,
                     'unverified': bool(exec_res.get('unverified')),
                     "elapsed_ms": int((time.time() - t_start) * 1000)})
        if failure:
            self._status(say, "error")
        elif exec_res.get("cancelled"):
            self._status(f"已停止（{stop_reason or 'stop'}），执行了 {exec_res.get('executed', 0)}/{len(actions)} 个动作", "cancelled")
        elif ok and exec_res.get('unverified'):
            self._status(say, 'info')
        elif ok:
            self._status(f"已完成 {len(actions)} 个动作", "ok")
        else:
            self._status("部分动作执行失败，详见输出/审计日志", "error")
        out = {
            "ok": ok, "run_id": run_id, "route": route, "say": say, "actions": actions,
            "descriptions": plan_public, "dry_run": False, "executed": exec_res.get("executed", 0),
            "cancelled": bool(exec_res.get("cancelled")), "stop_reason": stop_reason,
            "execution": exec_res, "model": model_info, "gate": gate.as_dict(), "confirm_wait_ms": confirm_wait_ms, **failure,
            "audit_file": str(self.paths["audit"]),
        }
        if rec_info is not None:
            out["script_recording"] = rec_info
        return out

    def probe_wechat_local(self, *, entry_button=False, bring=False) -> dict[str, Any]:
        """Read-only local diagnostic. No full-screen capture, model, mouse or send."""
        import wechat_probe
        run_id = _new_run_id()
        self.last_run_id = run_id
        t_start = time.time()
        token = self._begin_run()
        control = _RunStop(self, token)
        base = {'run_id': run_id, 'instruction': '[微信按钮检测]' if entry_button else '[微信可用性检测]',
                'local_only': True, 'app': 'DictaScript'}
        self._audit({**base, 'phase': 'start', 'route': 'fast', 'model_called': False})
        self._status('正在切回微信登录小窗，只检测、不点击…' if bring else '正在只读检测微信界面，不点击、不发消息…', 'thinking')
        try:
            if entry_button and self.hooks.clear_caption:
                self.hooks.clear_caption()
            result = (wechat_entry.diagnose(self.cfg,control.should_stop,bring=bring) if entry_button else
                      wechat_probe.diagnose(control.should_stop))
        except Exception:
            result = dict(ok=False, code='WX_ERROR', detail='无法安全检查微信界面，请切回微信主窗口后重试。', method='none')
        detail = str(result.get('detail') or '未能完成微信检测。')
        stopped = control.should_stop()
        if stopped:
            detail = '已停止微信检测，没有点击或发消息。'
        ok = bool(result.get('ok')) and not stopped
        out = {'ok': ok, 'run_id': run_id, 'route': 'fast', 'say': detail, 'actions': [],
               'descriptions': [], 'executed': 0, 'cancelled': stopped,
               **({'stop_reason': control.reason} if stopped else {}),
                'local_diagnostic': True, 'model_called': False, 'screenshot_taken': False,
               **({'entry_recovery': True} if bring else {}),
                'actions_attempted': False, 'audit_file': str(self.paths['audit'])}
        if not ok and not stopped:
            out.update(error_code='E_' + str(result.get('code') or 'WX_ERROR'), error=detail)
        self._audit({**base, 'phase': 'result', 'route': 'fast', 'ok': ok, 'say': detail,
                     'executed': 0, 'attempted': 0, 'cancelled': stopped,
                     'error_code': out.get('error_code'), 'method': result.get('method'),
                     **({'entry_recovery':True} if bring else {}),
                     **({'entry_diag':result['entry_diag']} if entry_button and result.get('entry_diag') else {}),
                     'model_called': False, 'screenshot_taken': False,
                     'elapsed_ms': int((time.time() - t_start) * 1000)})
        self._status(detail, 'ok' if ok else 'cancelled' if stopped else 'error')
        return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _print_result_human(res: dict[str, Any]) -> None:
    if res.get("error"):
        print(f"❌ {res.get('error')}")
        return
    if res.get("cancelled"):
        print(f"⏹ {res.get('say') or '已取消'}（原因：{res.get('stop_reason') or 'stop'}）")
        return
    if res.get("route") == "stop":
        print("⏹ 已停止")
        return
    route = res.get("route")
    model_route = (res.get("model") or {}).get("route") or ""
    if route == "fast":
        print('路线：本地快捷指令')
    elif route == "uia":
        print("路线：本地 UIA 元素点击（无模型 / 无截图；元素名前核对）")
    elif route == 'text':
        print('路线：纯文字问答（未截图，未操作电脑）')
    else:
        print(f"路线：视觉模型（{'云端 · 已配置模型；仅本次截图' if model_route == 'cloud' else '仅本地 loopback'}）")
    if res.get("say"):
        print(f"说明：{res['say']}")
    for i, d in enumerate(res.get("descriptions") or []):
        print(f"  {i + 1}. {d}")
    if res.get("dry_run"):
        print("预演模式（dry-run）：未执行任何动作")
        return
    ex = res.get("execution") or {}
    for r in ex.get("results", []):
        mark = "✅" if r.get("ok") else "❌"
        print(f"  {mark} 动作 {r.get('index', 0) + 1}：{r.get('detail', '')}")
    label = '已派发，结果未核实' if ex.get('unverified') else '有成功回执'
    print(f"执行：{res.get('executed', 0)} 个{label}；run_id={res.get('run_id')}；审计日志：{res.get('audit_file')}")


_DIAG_FILE = None


def _install_diagnostics(cfg: dict[str, Any]) -> None:
    """Persist unhandled/native crash traces for the windowed exe (stderr is invisible there)."""
    global _DIAG_FILE
    if _DIAG_FILE is not None:
        return
    try:
        base = Path(cfg.get("data_dir") or ".")
        base.mkdir(parents=True, exist_ok=True)
        f = open(base / "voice-diagnostics.log", "a", encoding="utf-8", buffering=1)
        _DIAG_FILE = f
        f.write(f"\n=== start {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} exe={sys.executable} ===\n")
        try:
            import faulthandler
            faulthandler.enable(file=f, all_threads=True)
        except Exception:
            pass

        def _excepthook(exc_type, exc, tb):
            try:
                f.write('UNHANDLED: ' + exc_type.__name__ + '\n' + ''.join(traceback.format_tb(tb)))
                f.flush()
            except Exception:
                pass
            try:
                sys.__excepthook__(exc_type, exc, tb)
            except Exception:
                pass

        def _thread_hook(args):
            try:
                f.write('UNHANDLED THREAD: ' + args.exc_type.__name__ + '\n' + ''.join(traceback.format_tb(args.exc_traceback)))
                f.flush()
            except Exception:
                pass

        sys.excepthook = _excepthook
        try:
            threading.excepthook = _thread_hook
        except Exception:
            pass
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    # Windows 默认控制台代码页常是 cp936；--json 的调用方按 UTF-8 读，
    # 含 emoji 时 cp936 还会直接 UnicodeEncodeError。统一强制 UTF-8 输出。
    for _stream in (sys.stdout, sys.stderr):
        if _stream is not None and hasattr(_stream, "reconfigure"):
            try:
                _stream.reconfigure(encoding="utf-8", errors="backslashreplace")
            except Exception:
                pass
    ap = argparse.ArgumentParser(description="DictaScript · 独立桌面助手，支持离线语音、自定义模型和脚本复用")
    ap.add_argument("instruction", nargs="?", default="", help="文字指令；省略则打开浮窗")
    ap.add_argument("--config", default="", help="配置文件路径（默认 %%APPDATA%%\\DictaScript\\settings.json）")
    ap.add_argument("--auto-confirm", action="store_true", help="自动执行普通操作，不适用于敏感动作")
    ap.add_argument("--allow-high-risk", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--dry-run", action="store_true", help="识别/校验计划但不执行动作")
    ap.add_argument("--wav", default="", help="WAV 语音文件 → 按 voice.route 识别（默认本机高精度 AI SenseVoice；可选 sapi/cloud/local）")
    ap.add_argument("--ui", action="store_true", help="打开常驻浮窗（默认 WebView2 现代界面）")
    ap.add_argument("--legacy-ui", action="store_true", help="使用旧的 Tk 浮窗（备用）")
    ap.add_argument("--json", action="store_true", help="仅输出 UTF-8 JSON 结果（供测试/脚本）")
    ap.add_argument("--write-config", action="store_true", help="在本机创建或更新独立配置；服务地址、模型和 Key 可在设置中填写")
    ap.add_argument("--show-config", action="store_true", help="显示当前配置（api_key 打码）")
    ap.add_argument('--self-check', action='store_true', help='离线自检：加载语音模型和界面桥接，不录音、不联网、不执行桌面动作')
    ap.add_argument("--record-start", action="store_true", help="开始录制可复用脚本（后续每条已执行指令都会追加）")
    ap.add_argument("--record-name", default="", help="录制脚本名称（配合 --record-start）")
    ap.add_argument("--record-stop", action="store_true", help="结束录制并编译 workflow.json + replay.py")
    ap.add_argument("--record-discard", action="store_true", help="丢弃当前录制会话")
    ap.add_argument("--record-status", action="store_true", help="查看当前录制会话")
    library=ap.add_mutually_exclusive_group()
    library.add_argument('--scripts',action='store_true',help='列出本机脚本库')
    library.add_argument('--preview',metavar='ID',help='预览脚本步骤和参数，不执行')
    library.add_argument('--replay',metavar='ID',help='预览并交互确认后回放，不调用模型')
    args = ap.parse_args(argv)
    if args.allow_high_risk:
        print("--allow-high-risk 仅供隔离自动化测试；独立版不提供确认绕过。", file=sys.stderr)
        return 2
    if args.self_check:
        from offline_check import check
        result = check()
        print(json.dumps(result, ensure_ascii=False, indent=None if args.json else 2))
        return 0 if result['ok'] else 1
    try:
        cfg = load_config(args.config or None)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.write_config:
        p = save_config(cfg, args.config or None)
        print(f"已写入本地配置：{p}")
        return 0
    if args.show_config:
        print(json.dumps(public_config(cfg), ensure_ascii=False, indent=2))
        return 0

    _install_diagnostics(cfg)

    if args.scripts or args.preview or args.replay:
        import script_library
        owner=DesktopAgent(cfg)
        if args.scripts:
            result={'ok':True,'scripts':script_library.list_scripts(owner.paths)}
        else:
            result=script_library.preview(owner.paths,args.preview or args.replay)
        revision=result.pop('revision',None)
        if args.replay and result.get('ok') and not args.dry_run:
            if not result.get('runnable') or not revision or script_recorder.has_session(owner.paths):
                result={'ok':False,'error':'脚本不可回放或当前正在录制，请先预览。'}
            elif not sys.stdin.isatty() or not sys.stderr.isatty():
                result={'ok':False,'error':'回放需要交互确认；可用 --preview 或 --dry-run 安全检查。'}
            else:
                import getpass
                for i,line in enumerate(result['actions'],1):
                    print(f'{i}. {line}',file=sys.stderr)
                for warning in result.get('warnings') or []:
                    print('注意：'+warning,file=sys.stderr)
                values={}
                for param in result.get('parameters') or []:
                    val=getpass.getpass(param['name']+'（输入不回显）: ')
                    if val or not param.get('default_set'):
                        values[param['name']]=val
                print('只运行本次预览的步骤？[y/N] ',end='',file=sys.stderr,flush=True)
                if sys.stdin.readline().strip().lower() in ('y','yes','是'):
                    owner.stop.reset()
                    result=script_library.replay(owner,args.replay,values,revision=revision)
                else:
                    result={'ok':False,'cancelled':True,'error':'已取消。'}
                values.clear()
        print(json.dumps(result,ensure_ascii=False,indent=None if args.json else 2))
        return 0 if result.get('ok') else 1

    if args.record_start or args.record_stop or args.record_discard or args.record_status:
        branch_agent = DesktopAgent(cfg)
        if args.record_start:
            rr = branch_agent.record_start(args.record_name)
        elif args.record_stop:
            rr = branch_agent.record_stop()
        elif args.record_discard:
            rr = branch_agent.record_discard()
        else:
            rr = branch_agent.record_status()
        if args.json:
            print(json.dumps(rr, ensure_ascii=False))
        elif args.record_stop and rr.get("ok"):
            print("✅ 已生成可复用脚本：" + str(rr.get("id")))
            print("  workflow: " + str((rr.get("artifacts") or {}).get("workflow")))
            print("  replay:   " + str((rr.get("artifacts") or {}).get("replay")))
            print("  参数: " + ", ".join(p.get("name", "") for p in rr.get("parameters") or []))
            for w in rr.get("warnings") or []:
                print("  ⚠️ " + w)
            for f in rr.get("fragile") or []:
                print(f"  ⚠️ fragile step {f.get('step')}: {f.get('kind')} — {f.get('reason')}")
        elif args.record_stop:
            print("❌ 编译失败：" + str(rr.get("error")))
        else:
            print(json.dumps(rr, ensure_ascii=False, indent=2))
        return 0 if rr.get("ok", True) else 1

    if args.ui or (not args.instruction and not args.wav):
        if '__compiled__' in globals():
            print('请使用 DictaScript.exe 打开原生界面。命令行用 engine.exe --cli --help。', file=sys.stderr)
            return 2
        if args.legacy_ui:
            from ui import run_ui
            return run_ui(cfg)
        from webui import run_web_ui
        return run_web_ui(cfg, config_path=cfg.get("config_path"))

    interactive = bool(sys.stdin and sys.stderr and sys.stdin.isatty() and sys.stderr.isatty())
    instruction = args.instruction
    if args.wav:
        if not args.dry_run and not interactive:
            msg = '录音指令必须在交互终端核对转写后再执行。可使用 --dry-run 仅转写。'
            print(json.dumps({'ok':False, 'error_code':'E_CONFIRM_REQUIRED', 'error':msg}, ensure_ascii=False)
                  if args.json else msg)
            return 1
        try:
            tr = transcribe_wav(cfg, args.wav)
        except (LocalOnlyViolation, VoiceUnavailable, ModelUnavailable) as exc:
            err = str(exc)
            if args.json:
                print(json.dumps({"ok": False, "error_code": "E_VOICE", "error": err}, ensure_ascii=False))
            else:
                print(f"❌ {err}")
            return 1
        instruction = tr["text"]
        if args.dry_run:
            print(json.dumps({'ok':True, 'route':'transcript', 'dry_run':True, 'transcript':instruction,
                              'actions':[], 'executed':0}, ensure_ascii=False) if args.json else instruction)
            return 0
        vlabel = {"cloud": "云端语音识别", "sapi": "本机离线 SAPI 语音识别",
                  "sensevoice": "本机高精度 AI 语音识别（SenseVoice）"}.get(str(tr.get("route")), "本地语音识别")
        print(f'🎤 {vlabel}：{instruction!r}\n将这段转写作为指令提交？[y/N] ',
              file=sys.stderr, end='', flush=True)
        if sys.stdin.readline().strip().lower() not in ('y','yes','是'):
            if args.json:
                print(json.dumps({'ok':False, 'cancelled':True, 'executed':0}))
            return 1

    hooks = RunHooks()
    if not args.json:
        hooks.status = lambda text, kind="info": print(f"[{kind}] {text}", file=sys.stderr, flush=True)

    def _cli_confirm(payload: dict[str, Any]) -> bool:
        print("\n⚠️ 待确认动作（模型建议，尚未执行）：", file=sys.stderr)
        if payload.get("say"):
            print(f"  说明：{payload['say']}", file=sys.stderr)
        for i, d in enumerate(payload.get("descriptions") or []):
            print(f"  {i + 1}. {d}", file=sys.stderr)
        if payload.get('product_preview'):
            for i,url in enumerate(payload['product_preview'],1):
                print(f'  {i}. {url}',file=sys.stderr)
        print("执行这些动作？[y/N] ", end="", file=sys.stderr, flush=True)
        try:
            ans = sys.stdin.readline().strip().lower()
        except Exception:
            ans = ""
        return ans in ("y", "yes", "是", "执行", "确认", "1")

    if interactive and not args.dry_run and not args.allow_high_risk:
        hooks.confirm = _cli_confirm
    agent = DesktopAgent(cfg, hooks=hooks)
    agent._submission.is_voice = False  # typed or explicitly reviewed; do not rewrite via ASR correction
    res = agent.run(instruction, auto_confirm=args.auto_confirm, dry_run=args.dry_run, allow_high_risk=args.allow_high_risk)
    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        _print_result_human(res)
        if res.get("script_recording"):
            print("● 录制中：" + json.dumps(res["script_recording"], ensure_ascii=False))
    return 0 if res.get('ok') and not res.get('cancelled') else 1


if __name__ == "__main__":
    raise SystemExit(main())
