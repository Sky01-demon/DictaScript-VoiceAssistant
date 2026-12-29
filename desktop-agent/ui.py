"""Small always-on-top Tk bar for the local-only desktop agent.

Safety UX: vision plans are shown for explicit approval (Esc = cancel/stop).
The bar hides itself before screenshot capture and before
executing actions so it never covers the target it is about to click.
"""
from __future__ import annotations

import copy
import queue
import sys
import threading
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import tkinter as tk  # noqa: E402
from tkinter import filedialog  # noqa: E402

from actions import _hotkey_down  # noqa: E402
from app_icon import VOICE_NAME, set_app_identity  # noqa: E402
from agent import DesktopAgent, RunHooks  # noqa: E402
from config import is_loopback_url  # noqa: E402
from model_client import transcribe_wav  # noqa: E402

BG = "#151a21"
BG2 = "#1f2732"
FG = "#e8eef5"
MUTED = "#93a4b8"
ACCENT = "#5264bd"
WARN = "#d29922"
ERR = "#f85149"
FONT = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_MONO = ("Consolas", 9)


def _local_profile(cfg: dict[str, Any]) -> dict[str, Any]:
    """The legacy bar has no cloud consent UI. Never pick a substitute endpoint."""
    profile = copy.deepcopy(cfg)
    model = profile['model']
    if model.get('route') != 'local' or not is_loopback_url(model.get('base_url', '')):
        model.update(base_url='', model='', api_key='')
    model.update(route='local', cloud={})
    profile.update(local_only=True, confirm_vision=True)
    voice = profile['voice']
    route = voice.get('route')
    if route not in ('sensevoice', 'sapi') and not (
            route == 'local' and is_loopback_url(voice.get('base_url', ''))):
        voice.update(enabled=False, route='sensevoice', base_url='')
    voice.update(cloud={}, llm_correction=False, smart_correction=False)
    safety = profile['safety']
    safety.update(permanent_grant_enabled=False, permanent_grant_categories=[], allow_product_batch=False)
    if safety.get('pointer_mode') == 'physical_direct':
        safety['pointer_mode'] = 'physical'
    return profile


class UiBridge:
    """Thread-safe calls from the agent worker thread into Tk's main thread."""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()

    def call(self, fn: Callable, *args, **kwargs) -> Any:
        if threading.current_thread() is threading.main_thread():
            return fn(*args, **kwargs)
        ev = threading.Event()
        box: dict[str, Any] = {}
        self.q.put(("call", fn, args, kwargs, ev, box))
        if not ev.wait(timeout=20):
            raise TimeoutError("UI thread did not respond")
        if "exc" in box:
            raise box["exc"]
        return box.get("result")

    def post(self, fn: Callable, *args, **kwargs) -> None:
        self.q.put(("post", fn, args, kwargs, None, None))

    def pump(self) -> None:
        while True:
            try:
                kind, fn, args, kwargs, ev, box = self.q.get_nowait()
            except queue.Empty:
                break
            try:
                res = fn(*args, **kwargs)
                if box is not None:
                    box["result"] = res
            except Exception as exc:  # noqa: BLE001
                if box is not None:
                    box["exc"] = exc
            finally:
                if ev is not None:
                    ev.set()


class DesktopAgentUI:
    def __init__(self, root: tk.Tk, cfg: dict[str, Any]):
        self.root = root
        self.cfg = _local_profile(cfg)
        self.bridge = UiBridge(root)
        self.agent: DesktopAgent | None = None
        self.busy = False
        self.voice_busy = False
        self._voice_generation = 0
        self._voice_review = False
        self.pending_confirm: dict[str, Any] | None = None
        self.confirm_event = threading.Event()
        self.confirm_decision = False
        self._hotkey_was_down = False
        self._build()
        self.agent = DesktopAgent(self.cfg, hooks=self._hooks())
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.bind("<Return>", self._on_return)
        self.root.bind("<Escape>", self._on_escape)
        self.root.after(40, self._pump_loop)
        self.root.after(120, self._poll_hotkey)
        self.entry.focus_set()

    # ---- layout ------------------------------------------------------------
    def _build(self) -> None:
        r = self.root
        r.title(VOICE_NAME)
        r.configure(bg=BG)
        r.resizable(False, False)
        try:
            r.attributes("-topmost", True)
        except Exception:
            pass
        self._sw, self._sh = r.winfo_screenwidth(), r.winfo_screenheight()
        self._width = 880
        self._layout(214)

        head = tk.Frame(r, bg=BG)
        head.pack(fill="x", padx=14, pady=(10, 2))
        tk.Label(head, text=VOICE_NAME, bg=BG, fg=FG, font=("Microsoft YaHei UI", 12, "bold")).pack(side="left")
        tk.Label(head, text="  备用界面 · 模型与语音仅限本机 · 导入录音先核对文字", bg=BG, fg=MUTED, font=FONT_SMALL).pack(side="left")

        row = tk.Frame(r, bg=BG)
        row.pack(fill="x", padx=14, pady=(6, 2))
        self.entry = tk.Entry(row, bg="#0d1117", fg=FG, insertbackground=FG, relief="flat", font=FONT,
                              highlightthickness=1, highlightbackground="#334155", highlightcolor="#9db4ff")
        self.entry.pack(side="left", fill="x", expand=True, ipady=7)
        tk.Button(row, text="发送", command=self._send, bg=ACCENT, fg="white", activebackground="#697bd0", relief="flat",
                  font=FONT, padx=14, cursor="hand2").pack(side="left", padx=(8, 0))
        tk.Button(row, text="语音 WAV", command=self._voice_clicked, bg=BG2, fg=FG, activebackground="#2b3644", relief="flat",
                  font=FONT, padx=10, cursor="hand2").pack(side="left", padx=(6, 0))
        tk.Button(row, text="停止 Esc", command=self._stop, bg="#5a2b2b", fg=FG, activebackground="#7a3838", relief="flat",
                  font=FONT, padx=10, cursor="hand2").pack(side="left", padx=(6, 0))

        self.status_var = tk.StringVar(value=("就绪。输入一条指令，例如“打开计算器”。" if self.cfg['model'].get('base_url')
                                              else "仅可用本机快捷指令。要使用模型，请在主界面配置并启用本机模型。"))
        self.status_label = tk.Label(r, textvariable=self.status_var, bg=BG, fg=MUTED, font=FONT_SMALL, anchor="w", justify="left")
        self.status_label.pack(fill="x", padx=14, pady=(4, 2))

        # confirm panel (hidden until a vision/fast plan needs explicit approval)
        self.confirm_frame = tk.Frame(r, bg=BG2, highlightthickness=1, highlightbackground="#3a4a5c")
        self.confirm_title = tk.Label(self.confirm_frame, text="", bg=BG2, fg=FG, font=FONT, anchor="w", justify="left", wraplength=830)
        self.confirm_title.pack(fill="x", padx=10, pady=(7, 2))
        plan = tk.Frame(self.confirm_frame, bg=BG2)
        plan.pack(fill="x", padx=10, pady=(0, 3))
        scroll = tk.Scrollbar(plan)
        scroll.pack(side="right", fill="y")
        self.confirm_plan = tk.Text(plan, height=5, wrap="char", bg=BG2, fg="#cfe1f3", font=FONT_SMALL,
                                    state="disabled", yscrollcommand=scroll.set)
        self.confirm_plan.pack(fill="x", expand=True)
        scroll.configure(command=self.confirm_plan.yview)
        btns = tk.Frame(self.confirm_frame, bg=BG2)
        btns.pack(fill="x", padx=10, pady=(0, 7))
        tk.Button(btns, text="确认执行", command=self._approve, bg=ACCENT, fg="white", activebackground="#697bd0",
                  relief="flat", font=FONT, padx=14, cursor="hand2").pack(side="left")
        tk.Button(btns, text="取消 (Esc)", command=self._reject, bg="#39424f", fg=FG, activebackground="#4c5868",
                  relief="flat", font=FONT, padx=14, cursor="hand2").pack(side="left", padx=(8, 0))
        tk.Label(btns, text="  预览 ≠ 已执行；确认后才会操作电脑", bg=BG2, fg=WARN, font=FONT_SMALL).pack(side="left", padx=(8, 0))

        self.result_var = tk.StringVar(value="")
        self.result_label = tk.Label(r, textvariable=self.result_var, bg=BG, fg="#ced6ff", font=FONT_SMALL, anchor="w", justify="left", wraplength=840)
        self.result_label.pack(fill="x", padx=14, pady=(2, 8))

    def _layout(self, height: int) -> None:
        x = max(0, (self._sw - self._width) // 2)
        y = max(0, self._sh - height - 70)
        self.root.geometry(f"{self._width}x{height}+{x}+{y}")

    # ---- thread bridge / loops --------------------------------------------
    def _pump_loop(self) -> None:
        self.bridge.pump()
        self.root.after(40, self._pump_loop)

    def _poll_hotkey(self) -> None:
        try:
            down = _hotkey_down(str(self.cfg.get("stop_hotkey") or "ctrl+alt+q"))
            if down and not self._hotkey_was_down and (self.busy or self.voice_busy or self.pending_confirm is not None):
                self._stop()
            self._hotkey_was_down = down
        except Exception:
            pass
        self.root.after(120, self._poll_hotkey)

    # ---- hooks -------------------------------------------------------------
    def _hooks(self) -> RunHooks:
        b = self.bridge
        return RunHooks(
            status=lambda text, kind="info": b.post(self._set_status, text, kind),
            before_capture=lambda: b.call(self._hide_bar),
            after_capture=lambda: b.call(self._show_bar),
            before_execute=lambda: b.call(self._hide_bar),
            after_execute=lambda: b.call(self._show_bar),
            confirm=self._ask_confirm,
            plan=lambda payload: b.post(self._set_plan_preview, payload),
        )

    def _ask_confirm(self, payload: dict[str, Any]) -> bool:
        try:
            if not self.bridge.call(self._show_confirm, payload):
                return False
        except Exception:
            return False
        return self.confirm_event.wait(timeout=900) and self.confirm_decision

    # ---- UI state helpers (main thread) -----------------------------------
    def _set_status(self, text: str, kind: str = "info") -> None:
        self.status_var.set(text)
        color = {"error": ERR, "cancelled": WARN, "waiting": WARN, "ok": "#b7aeff", "executing": "#8cc8ff", "thinking": "#8cc8ff"}.get(kind, MUTED)
        self.status_label.configure(fg=color)

    def _set_plan_preview(self, payload: dict[str, Any]) -> None:
        # optional informational line; confirmation is shown separately
        pass

    def _hide_bar(self) -> None:
        try:
            self.root.withdraw()
        except Exception:
            pass

    def _show_bar(self) -> None:
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.attributes("-topmost", True)
        except Exception:
            pass

    def _show_confirm(self, payload: dict[str, Any]) -> bool:
        actions = payload.get('actions') or []
        descs = payload.get('descriptions') or []
        if (not self.busy or not self.agent or self.agent.stop.event.is_set() or not actions
                or len(descs) != len(actions) or payload.get('product_preview')
                or any(a.get('action') == 'product_batch' for a in actions)):
            return False
        self.confirm_event.clear()
        self.confirm_decision = False
        lines = []
        for i, (action, desc) in enumerate(zip(actions, descs), 1):
            lines.append(f"{i}. {desc}")
            if action.get('action') in ('type', 'settext'):
                lines.append(f"   完整输入：{action['text']!r}")
        self.confirm_title.configure(text=f"请核对以下 {len(actions)} 个动作，点击确认执行或按 Esc 取消。")
        self.confirm_plan.configure(state="normal")
        self.confirm_plan.delete('1.0', 'end')
        self.confirm_plan.insert('1.0', '\n'.join(lines))
        self.confirm_plan.configure(state="disabled")
        self.confirm_plan.yview_moveto(0)
        self.confirm_frame.pack(fill="x", padx=14, pady=(4, 2))
        self._layout(420)
        self._show_bar()
        self.pending_confirm = payload
        return True

    def _hide_confirm(self) -> None:
        try:
            self.confirm_frame.pack_forget()
            self.confirm_plan.configure(state='normal')
            self.confirm_plan.delete('1.0', 'end')
            self.confirm_plan.configure(state='disabled')
        except Exception:
            pass
        self.pending_confirm = None
        self._layout(214)

    def _approve(self) -> None:
        if self.pending_confirm is None:
            return
        if not self.agent or self.agent.stop.event.is_set():
            self._reject()
            return
        self.confirm_decision = True
        self._hide_confirm()
        self._set_status("已确认，开始执行…（Ctrl+Alt+Q / Esc 可急停）", "executing")
        self.confirm_event.set()

    def _reject(self) -> None:
        if self.pending_confirm is None:
            return
        self.confirm_decision = False
        self._hide_confirm()
        self._set_status("已取消（未执行动作）", "cancelled")
        self.confirm_event.set()

    # ---- actions -----------------------------------------------------------
    def _on_return(self, _evt=None):
        # Repeated Enter from the file picker or a submission is not consent.
        if not self._voice_review and self.pending_confirm is None and not self.busy and not self.voice_busy:
            self._send()
        return "break"

    def _on_escape(self, _evt=None):
        if self.pending_confirm is not None:
            self._reject()
        elif self.busy or self.voice_busy:
            self._stop()
        elif self._voice_review:
            self.entry.delete(0, 'end')
            self._voice_review = False
            self._set_status('已丢弃识别文字。', 'cancelled')
        return "break"

    def _stop(self) -> None:
        if self.voice_busy:
            self._voice_generation += 1
            self.voice_busy = False
            self._set_status("已取消识别，不会填入或发送文字。", "cancelled")
        if self.pending_confirm is not None:
            self._reject()
        try:
            if self.agent:
                self.agent.stop.request_stop("user_stop")
        except Exception:
            pass
        if self.busy:
            self._set_status("正在停止…（若模型仍在返回，其结果会被丢弃）", "cancelled")

    def _send(self) -> None:
        text = self.entry.get().strip()
        if not text or self.busy or self.voice_busy:
            return
        self._voice_review = False
        self.entry.delete(0, "end")
        self.result_var.set("")
        self._start_run(text)

    def _start_run(self, text: str) -> None:
        if self.busy or self.agent is None:
            return
        self.agent.stop.reset()
        self.busy = True
        self.confirm_event.clear()
        self.confirm_decision = False
        self._hide_confirm()
        self._set_status("正在识别指令…", "thinking")
        th = threading.Thread(target=self._worker_run, args=(text,), name="agent-run", daemon=True)
        th.start()

    def _worker_run(self, text: str) -> None:
        agent = self.agent
        if agent is None:
            return
        agent._submission.armed = True
        agent._submission.is_voice = False  # text reviewed or typed by the user
        try:
            if agent.stop.event.is_set():
                res = {'ok': False, 'cancelled': True, 'say': '指令已停止。'}
            else:
                res = agent.run(text, auto_confirm=False, dry_run=False)
        except Exception:
            res = {"ok": False, "error_code": "E_UI", "error": "执行异常，请核对当前窗口。"}
        finally:
            agent._submission.armed = False
        self.bridge.post(self._on_done, res)

    def _on_done(self, res: dict[str, Any]) -> None:
        self.busy = False
        self._hide_confirm()
        if res.get("error"):
            self._set_status(f"❌ {res.get('error')}", "error")
            self.result_var.set("")
        elif res.get("cancelled"):
            self._set_status(f"⏹ {res.get('say') or '已取消'}（{res.get('stop_reason') or 'stop'}）", "cancelled")
        elif res.get("route") == "stop":
            self._set_status("⏹ 已停止", "cancelled")
        else:
            ex = res.get("execution") or {}
            if res.get("dry_run"):
                self._set_status("预演完成（未执行）", "info")
            elif ex.get("cancelled"):
                self._set_status(f"⏹ 已停止（{ex.get('stop_reason') or 'stop'}）；已执行 {res.get('executed', 0)}/{len(res.get('actions') or [])}", "cancelled")
            elif not res.get('ok'):
                self._set_status('未完成，请核对当前窗口。', 'error')
            elif ex.get('unverified') or res.get('unverified'):
                self._set_status('已派发操作，目标结果未核实。', 'waiting')
            else:
                self._set_status(f"已完成：{res.get('executed', 0)} 个动作。", 'ok')
        descs = res.get("descriptions") or []
        extra = ("\n" + "\n".join(f"  {i + 1}. {d}" for i, d in enumerate(descs))) if descs and not res.get("error") else ""
        self.result_var.set((res.get("say") or "") + extra)
        try:
            self.entry.focus_set()
        except Exception:
            pass

    # ---- local voice WAV (loopback ASR) -----------------------------------
    def _voice_clicked(self) -> None:
        if self.busy or self.voice_busy:
            return
        if self.entry.get().strip():
            self._set_status('请先发送或移除输入框中的文字，避免被录音覆盖。', 'waiting')
            return
        if not self.cfg['voice'].get('enabled'):
            self._set_status('请在主界面启用本机语音识别后再导入。', 'error')
            return
        path = filedialog.askopenfilename(title="选择本地 WAV 语音文件（仅本机识别）", filetypes=[("WAV 语音", "*.wav")])
        if not path:
            return
        if Path(path).suffix.casefold() != '.wav' or not Path(path).is_absolute() or not Path(path).is_file():
            self._set_status('请选择有效的 WAV 录音。', 'error')
            return
        self._voice_generation += 1
        self.voice_busy = True
        self._set_status("正在本机识别语音（不会上传到云端）…", "thinking")
        threading.Thread(target=self._voice_worker, args=(path, self._voice_generation), name="voice-asr", daemon=True).start()

    def _voice_worker(self, path: str, generation: int) -> None:
        if generation != self._voice_generation:
            return
        try:
            tr = transcribe_wav(self.cfg, path)
            self.bridge.post(self._voice_ok, generation, tr)
        except Exception:
            self.bridge.post(self._voice_err, generation)

    def _voice_ok(self, generation: int, tr: dict[str, Any]) -> None:
        if generation != self._voice_generation or not self.voice_busy:
            return
        self.voice_busy = False
        text = str(tr.get('text') or '').strip()
        if not text or not text.isprintable():
            self._set_status('识别文字为空或包含无法显示的字符，请重新录音。', 'error')
            return
        if self.entry.get().strip():
            self._set_status('已保留你刚输入的文字，不覆盖、不发送识别结果。', 'waiting')
            return
        self.entry.delete(0, "end")
        self.entry.insert(0, text)
        self._voice_review = True
        self._set_status('识别完成，尚未执行。核对后点击“发送”，或按 Esc 丢弃。', 'waiting')

    def _voice_err(self, generation: int) -> None:
        if generation != self._voice_generation or not self.voice_busy:
            return
        self.voice_busy = False
        self._set_status('本机语音识别未成功，请检查录音及本机模型。', 'error')

    def _on_close(self) -> None:
        self._voice_generation += 1
        self.voice_busy = False
        self.confirm_decision = False
        try:
            if self.agent:
                self.agent.stop.request_stop("window_closed")
        except Exception:
            pass
        self.confirm_event.set()
        try:
            self.root.destroy()
        except Exception:
            pass


def run_ui(cfg: dict[str, Any]) -> int:
    # The explicit --legacy-ui entry shares the native and WebView GUI lock.
    # Do not try to wake a generic same-title window or run without the lock.
    from single_instance import acquire_gui_instance
    first, detail = acquire_gui_instance()
    if not first:
        return 0
    if detail != 'first instance':
        if sys.stderr:
            print('无法核实 DictaScript 单实例锁，已停止启动。', file=sys.stderr)
        return 1
    set_app_identity()
    root = tk.Tk()
    DesktopAgentUI(root, cfg)
    root.mainloop()
    return 0
