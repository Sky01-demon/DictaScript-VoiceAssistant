# -*- coding: utf-8 -*-
"""Optional local SAPI speech feedback (r23) — dedicated serial daemon thread.

Callers only enqueue text; the SAPI COM object is created and used exclusively
inside one daemon thread. The desktop UI pauses microphone re-listening while
a speech job is outstanding to prevent the assistant from hearing itself.
"""
from __future__ import annotations

import queue
import sys
import threading
import time
from typing import Callable

_QUEUE: queue.Queue[tuple[str, Callable[[], None] | None, threading.Event]] = queue.Queue()
_THREAD: threading.Thread | None = None
_LOCK = threading.Lock()
_CANCEL = threading.Event()
_STATE = {"last_error": "", "spoken": 0, "last_text_len": 0}

# SAPI SpeechVoiceSpeakFlags. Model responses and page text must be spoken
# literally, never interpreted as SAPI XML, an audio reference or a filename.
_ASYNC, _PURGE, _NOT_XML = 1, 2, 16


def stop() -> None:
    """Cancel all existing speech, without waiting on COM or the UI callback."""
    global _CANCEL
    with _LOCK:
        _CANCEL.set()
        _CANCEL = threading.Event()


def _play(voice, text: str, cancelled: threading.Event) -> bool:
    """SAPI belongs to this worker. Do not pass its COM proxy to the caller."""
    if cancelled.is_set():
        return False
    if voice == "macos-say":
        import macos_platform
        return macos_platform.speak_macos(text, cancelled)
    completed = False
    try:
        voice.Speak(text, _ASYNC | _NOT_XML)
        deadline = time.monotonic() + 120
        while not cancelled.is_set():
            if voice.WaitUntilDone(40):
                completed = True
                return not cancelled.is_set()
            if time.monotonic() >= deadline:
                raise TimeoutError('本机语音播报超时')
        return False
    finally:
        if not completed:
            voice.Speak('', _PURGE | _NOT_XML)


def _run_next(voice) -> None:
    text, done, cancelled = _QUEUE.get()
    try:
        if voice is not None and _play(voice, text, cancelled):
            _STATE["spoken"] += 1
            _STATE["last_text_len"] = len(text)
    except Exception as exc:  # noqa: BLE001
        _STATE["last_error"] = f"语音播报失败：{type(exc).__name__}"
    finally:
        if done is not None:
            try:
                done()
            except Exception:
                pass
        _QUEUE.task_done()


def _thread_main() -> None:
    if sys.platform == "darwin":
        while True:
            _run_next("macos-say")
    voice = None
    try:
        import pythoncom  # type: ignore
        pythoncom.CoInitialize()
    except Exception:
        pass
    try:
        import win32com.client  # type: ignore
        voice = win32com.client.Dispatch("SAPI.SpVoice")
    except Exception as exc:  # noqa: BLE001
        _STATE["last_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        voice = None
    while True:
        _run_next(voice)


def _ensure() -> None:
    global _THREAD
    with _LOCK:
        if _THREAD is None or not _THREAD.is_alive():
            _THREAD = threading.Thread(target=_thread_main, name="dictascript-sapi-tts", daemon=True)
            _THREAD.start()


def speak(text: str, on_done: Callable[[], None] | None = None) -> bool:
    s = " ".join(str(text or "").split())[:300]
    if not s:
        if on_done:
            try:
                on_done()
            except Exception:
                pass
        return False
    try:
        _ensure()
        with _LOCK:
            _QUEUE.put_nowait((s, on_done, _CANCEL))
        return True
    except Exception as exc:  # noqa: BLE001
        _STATE["last_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
        if on_done:
            try:
                on_done()
            except Exception:
                pass
        return False


def pending() -> int:
    return int(_QUEUE.unfinished_tasks)


def status() -> dict:
    return {"thread_alive": bool(_THREAD and _THREAD.is_alive()), "pending": pending(),
            "spoken": _STATE["spoken"], "last_error": _STATE["last_error"]}
