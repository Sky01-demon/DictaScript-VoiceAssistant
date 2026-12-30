"""One local WebView, one verified owner, one assistant instance. No dynamically exposed objects."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import tempfile
import threading
from typing import Any

from tauri_runtime import App, Command, TauriError

import config

# Phase 5: importing native_bridge must not import webui (or its pydantic /
# command modules) until the first ready/_init call. The real import lives in
# _load_webui() so Nuitka still compiles webui and every module it imports.
_CACHE: dict[str, Any] = {}


def _load_webui():
    mod = _CACHE.get('webui')
    if mod is None:
        import webui
        mod = webui
        _CACHE['webui'] = mod
    return mod


def _preload_webui():
    """Warm the UI engine while WebView2 is still loading its page."""
    try:
        _load_webui()
    except Exception:
        pass


def _allowed_methods() -> frozenset:
    cached = _CACHE.get('methods')
    if cached is None:
        webui = _load_webui()
        cached = (frozenset(webui.DesktopWebApi._JS_API_METHODS) - {'minimize', 'close_window'}) | {'emergency_stop'}
        _CACHE['methods'] = cached
    return cached


def __getattr__(name: str):
    if name == '_METHODS':
        return _allowed_methods()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


_STOP_METHODS = frozenset({'stop', 'emergency_stop'})
# Pure in-memory reads safe to serve on the event-loop thread (Phase 5).
_FAST_METHODS = frozenset({'get_state', 'agent_state'})
# These calls can start a turn, authorize work, or re-arm the microphone.
# Check their SDK-issued sequence *inside* the same lock as the state change.
_START_METHODS = frozenset({
    'submit', 'confirm', 'send_review', 'retry_last_voice', 'voice_start',
    'set_mode', 'set_continuous', 'voice_test_start', 'voice_test_retry', 'script_preview', 'script_replay',
    'agent_plan_preview', 'agent_plan_replay', 'flow_preview', 'flow_run',
})
_CHECK_METHODS = frozenset({
    'ready', 'get_state', 'submit', 'stop', 'emergency_stop', 'script_record_status', 'script_record_start',
    'script_record_stop', 'script_record_discard', 'script_save_result', 'script_list', 'script_preview',
    'script_replay', 'set_execution_style', 'save_model_profile',
})


def _deny():
    raise TauriError('forbidden', '该接口当前不可用。')


def _windowless_check_class(webui):
    class _WindowlessCheck(webui.DesktopWebApi):
        """Acceptance path: same engine, no HWND, audio, UI hooks, or external commands."""

        def ready(self, meta=None):
            return self.get_state()

        def _resolve_hwnd(self):
            return None

        def _win_show(self, *, activate=False):
            return None

        def _hook_before_execute(self):
            return False

    return _WindowlessCheck


def _check_permission(method, args):
    if method not in _CHECK_METHODS:
        _deny()
    if method == 'submit':
        match = re.fullmatch(r'等待 *([0-9]{3,4}) *毫秒', args[0]) if len(args) == 1 and type(args[0]) is str else None
        if not match or not 100 <= int(match[1]) <= 5000:
            _deny()
    if method == 'save_model_profile':
        if (len(args) != 1 or not isinstance(args[0], dict) or args[0].get('route') != 'local'
                or args[0].get('api_key') or not config.is_loopback_url(args[0].get('base_url', ''))):
            _deny()


class Session:
    def __init__(self):
        self.checking = os.environ.get('DICTASCRIPT_HEADLESS_CHECK') == '1'
        self._temp = None
        self.api = None
        self.hwnd = None
        self._init_lock = threading.Lock()
        self._closed = threading.Event()
        self._stop_id = 0
        # SDK cancellation discards a result, but cannot interrupt a synchronous
        # request (e.g. a file dialog). Do not let those occupy stop workers.
        self._ordinary = ThreadPoolExecutor(8, thread_name_prefix='ds-api')
        self._priority = ThreadPoolExecutor(2, thread_name_prefix='ds-stop')
        # Native host: overlap the expensive UI/engine imports with WebView2
        # startup. Headless checks keep their deterministic lazy import path.
        if not self.checking:
            threading.Thread(target=_preload_webui, name='ds-ui-preload', daemon=True).start()

    def _init(self, handle: int, args):
        if len(args) > 1 or (args and not isinstance(args[0], dict)):
            _deny()
        if self.checking:
            if handle != 0:
                _deny()
            # Never use a pre-existing user profile or script library during
            # diagnostics, even if the caller accidentally inherited overrides.
            self._temp = tempfile.TemporaryDirectory(prefix='ds-native-check-')
            root = Path(self._temp.name)
            cfg = config.default_config()
            cfg.update(data_dir=str(root / 'data'), config_path=str(root / 'settings.json'),
                       double_esc=False, stop_hotkey='disabled')
            cfg['safety']['allowed_actions'] = ['wait']
            cfg['voice'].update(enabled=False, llm_correction=False)
            api = _windowless_check_class(_load_webui())(cfg, cfg['config_path'])
        else:
            if not handle:
                _deny()
            import host_window
            from actions import _ensure_physical_pixels
            _ensure_physical_pixels()
            cfg = config.load_config()
            api = _load_webui().DesktopWebApi(cfg, cfg['config_path'])
            host_window.bind(api, handle)
            api.agent.hooks.before_capture = api._hook_before_capture
            api.agent.hooks.after_capture = api._hook_after_capture
        try:
            state = api.ready(*args)
        except Exception:
            api._shutdown()
            raise
        self.api, self.hwnd = api, handle
        return state

    def dispatch(self, method, args, hwnd, command=None):
        if (not isinstance(method, str) or method not in _allowed_methods() or type(args) is not list or len(args) > 12
                or type(hwnd) is not str or not re.fullmatch(r'0|[1-9][0-9]{0,19}', hwnd)):
            _deny()
        handle = int(hwnd)
        if self.checking:
            _check_permission(method, args)
        if command is not None and command.window != 'main':
            _deny()
        if self._closed.is_set() or (command is not None and command.cancelled):
            raise TauriError('cancelled', '调用已取消。')
        if method == 'ready':
            with self._init_lock:
                if self._closed.is_set():
                    _deny()
                if self.api is None:
                    return self._init(handle, args)
        api = self.api
        if api is None or self.hwnd != handle:
            _deny()
        # Do not hold a session-wide lock around I/O. A model check or file
        # dialog must not block another worker from dispatching emergency stop.
        if method in _STOP_METHODS:
            if args:
                _deny()
            # The plugin allocates increasing ids before sending frames. This
            # is not a renderer-supplied value. A late worker must never clear
            # the stop flag after this call has returned.
            if method == 'emergency_stop':
                api.agent.stop.request_stop('hotkey')
            with api.lock:
                if command is not None:
                    self._stop_id = max(self._stop_id, command.id)
                return api.stop()
        if not self.checking and method != 'voice_cancel' and api._resolve_hwnd() != handle:
            _deny()
        if method == 'ready':
            return api.get_state()
        if method == 'js_log':
            # An untrusted error, filename or URL must not reach logs verbatim.
            return api.js_log('renderer error')
        def cancelled():
            return self._closed.is_set() or (command is not None and (
                command.cancelled or command.id <= self._stop_id))

        if method == 'pick_wav':
            if args:
                _deny()
            # The modal dialog must run *outside* the state lock, with checks
            # at both ends (including a timeout while the dialog was open).
            return api._pick_wav(cancelled)
        if method in ('voice_stop', 'voice_test_stop', 'hotkey_toggle_voice'):
            if args:
                _deny()
            # Snapshot the actual recorder under lock. Its potentially slow
            # stop() runs unlocked; generation + identity guard its result.
            with api.lock:
                if cancelled():
                    raise TauriError('cancelled', '调用已取消。')
                test = method == 'voice_test_stop'
                recorder = api._test_recorder if test else api._recorder
                if method == 'hotkey_toggle_voice' and not api.state.get('voice_recording'):
                    return api.hotkey_toggle_voice()
                if recorder is None:
                    return {'ok': False, 'error': '当前没有在录音。'}
            return api._finish_mic_test(recorder) if test else api._finish_recording(recorder)
        if method in _START_METHODS:
            with api.lock:
                if cancelled():
                    raise TauriError('cancelled', '调用已取消。')
                return getattr(api, method)(*args)
        if self._closed.is_set() or (command is not None and command.cancelled):
            raise TauriError('cancelled', '调用已取消。')
        return getattr(api, method)(*args)

    def close(self):
        self._closed.set()
        self._ordinary.shutdown(wait=False, cancel_futures=True)
        self._priority.shutdown(wait=False, cancel_futures=True)
        with self._init_lock:
            api, self.api = self.api, None
        if api is not None:
            api._shutdown()
            for worker in (api.worker, getattr(api, '_compiling', None)):
                if worker and worker.is_alive() and worker is not threading.current_thread():
                    worker.join(timeout=1.6)
            if not self.checking:
                import screen_overlay
                screen_overlay.shutdown()
        if self._temp:
            self._temp.cleanup()
            self._temp = None


def install(app: App):
    session = Session()

    @app.command
    async def dispatch(method: str, args: list[Any], hwnd: str, command: Command):
        try:
            # Phase 5: get_state/agent_state are pure in-memory reads (tens of
            # microseconds). Running them directly on the event-loop thread
            # removes the executor hop/thread hand-off from every UI poll.
            # Everything else keeps the worker pools so blocking I/O, dialogs
            # and model calls never stall IPC or emergency stop.
            if method in _FAST_METHODS:
                return session.dispatch(method, args, hwnd, command)
            pool = session._priority if method in _STOP_METHODS else session._ordinary
            return await asyncio.get_running_loop().run_in_executor(
                pool, session.dispatch, method, args, hwnd, command)
        except TauriError:
            raise
        except config.ConfigError:
            raise TauriError('config', '无法读取本机配置，请检查当前 Windows 用户与设置文件。') from None
        except (TypeError, ValueError, OverflowError, KeyError):
            raise TauriError('invalid_args', '参数或窗口无效。') from None
        except Exception:
            raise TauriError('internal', '本机助手未能处理该请求。') from None

    @app.on('shutdown')
    def shutdown():
        session.close()

    return session
