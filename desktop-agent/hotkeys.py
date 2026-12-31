"""Global hotkey via Win32 RegisterHotKey (ctypes only — no pynput/LGPL dependency).

Used by the floating voice bar: default Ctrl+Alt+D toggles microphone recording.
The emergency stop Ctrl+Alt+Q / double-Esc is polled by StopController (also ctypes
GetAsyncKeyState) inside the model wait / execution loops, so it works there too.
"""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes
from typing import Callable

WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

_MODS = {"ctrl": MOD_CONTROL, "control": MOD_CONTROL, "alt": MOD_ALT, "shift": MOD_SHIFT,
         "win": MOD_WIN, "windows": MOD_WIN, "cmd": MOD_WIN, "super": MOD_WIN}
_NAMED = {"enter": 0x0D, "return": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09, "space": 0x20,
          "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "up": 0x26, "down": 0x28, "left": 0x25,
          "right": 0x27, "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
          "left": 0x25, "right": 0x27}


def _vk(token: str) -> int | None:
    t = token.strip().lower()
    if t in _NAMED:
        return int(_NAMED[t])
    if len(t) == 1 and t.isascii() and t.isalnum():
        return ord(t.upper())
    if t.startswith("f") and t[1:].isdigit() and 1 <= int(t[1:]) <= 24:
        return 0x70 + int(t[1:]) - 1
    return None


def parse_hotkey(combo: str) -> tuple[int, int]:
    """Return (modifier_flags, virtual_key). Raises ValueError on invalid syntax."""
    raw = str(combo or "").strip()
    if not raw:
        raise ValueError("empty hotkey")
    toks = [t.strip().lower() for t in raw.split("+") if t.strip()]
    if len(toks) < 2:
        raise ValueError("hotkey needs at least one modifier + a key")
    mods = 0
    for t in toks[:-1]:
        if t not in _MODS:
            raise ValueError(f"unsupported hotkey modifier: {t!r}")
        mods |= _MODS[t]
    vk = _vk(toks[-1])
    if vk is None:
        raise ValueError(f"unsupported hotkey key: {toks[-1]!r}")
    return mods, vk


class GlobalHotkeyThread(threading.Thread):
    """Registers one global hotkey in its own message-loop thread."""

    def __init__(self, combo: str, callback: Callable[[], None], name: str = "dictascript-hotkey"):
        super().__init__(daemon=True, name=name)
        self.combo = str(combo or "")
        self.callback = callback
        self.ready = threading.Event()
        self.error = ""
        self.msg_error = ""
        self._thread_id = 0
        self._registered = False

    def run(self) -> None:
        if sys.platform != "win32":
            self.error = "Global hotkey registration is Windows-only; use the UI button on macOS."
            self.ready.set()
            return
        try:
            mods, vk = parse_hotkey(self.combo)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            u32 = ctypes.WinDLL("user32", use_last_error=True)
            self._thread_id = int(k32.GetCurrentThreadId())
            if not u32.RegisterHotKey(None, 0x46525041, mods | MOD_NOREPEAT, vk):
                self.error = f"RegisterHotKey 失败（可能被其他程序占用）：{self.combo}；err={ctypes.get_last_error()}"
                self.ready.set()
                return
            self._registered = True
            self.ready.set()
            msg = wintypes.MSG()
            while True:
                ret = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                if msg.message == WM_HOTKEY:
                    try:
                        self.callback()
                    except Exception as exc:  # noqa: BLE001
                        self.msg_error = f"{type(exc).__name__}: {str(exc)[:160]}"
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {str(exc)[:160]}"
            self.ready.set()
        finally:
            try:
                if self._registered:
                    ctypes.WinDLL("user32").UnregisterHotKey(None, 0x46525041)
            except Exception:
                pass
            try:
                self.ready.set()
            except Exception:
                pass

    def stop(self) -> None:
        """Ask the message loop to quit (daemon thread; safe to call at shutdown)."""
        if sys.platform != "win32":
            return
        try:
            if self._thread_id and self.is_alive():
                ctypes.WinDLL("user32").PostThreadMessageW(wintypes.DWORD(self._thread_id), WM_QUIT, 0, 0)
        except Exception:
            pass


def start_global_hotkey(combo: str, callback: Callable[[], None], timeout: float = 2.0) -> GlobalHotkeyThread | None:
    """Start the hotkey thread and wait briefly for registration. Never raises."""
    try:
        th = GlobalHotkeyThread(combo, callback)
        th.start()
        th.ready.wait(timeout)
        return th
    except Exception:
        return None
