"""公共工具：DPI 感知、键鼠注入、剪贴板、控件类型归一化。"""
from __future__ import annotations

import ctypes
import os
import sys
import time
from typing import Optional

IS_WINDOWS = sys.platform == 'win32'
IS_MACOS = sys.platform == 'darwin'


def _use_mac_input() -> bool:
    """真实 macOS 运行走 CoreGraphics；单测 mock 了 user32 时仍走 Windows 路径。"""
    return IS_MACOS and user32 is None

# ctypes.wintypes 是纯 Python 类型定义，macOS 上也能导入（仅 Win32 *调用* 需要守卫）。
from ctypes import wintypes

if sys.platform == 'win32':
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # 64 位下必须给 Win32 函数声明参数/返回类型：默认 c_int 会把 HGLOBAL 指针截断，
    # 导致 GlobalAlloc / SetClipboardData 失败（剪贴板写入静默返回 False）。
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    ULONG_PTR = ctypes.c_size_t
else:
    user32 = None
    kernel32 = None
    ULONG_PTR = ctypes.c_size_t


def ensure_dpi_aware() -> None:
    """让本进程按物理像素工作（UIA 的 bounds 与鼠标坐标才一致）。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PER_MONITOR_AWARE_V2
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


ensure_dpi_aware()


# ---------- SendInput / 键鼠模拟 ----------
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


if user32 is not None:
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
if user32 is not None:
    user32.SendInput.restype = wintypes.UINT
if user32 is not None:
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
if user32 is not None:
    user32.SetCursorPos.restype = wintypes.BOOL
if user32 is not None:
    user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
if user32 is not None:
    user32.GetAsyncKeyState.restype = ctypes.c_short

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x01000

_MOUSE_DOWN_FLAGS = {
    "left": MOUSEEVENTF_LEFTDOWN,
    "right": MOUSEEVENTF_RIGHTDOWN,
    "middle": MOUSEEVENTF_MIDDLEDOWN,
}
_MOUSE_UP_FLAGS = {
    "left": MOUSEEVENTF_LEFTUP,
    "right": MOUSEEVENTF_RIGHTUP,
    "middle": MOUSEEVENTF_MIDDLEUP,
}
_MOUSE_VK = {"left": 0x01, "right": 0x02, "middle": 0x04}
_BUTTON_EVENTS = {*_MOUSE_DOWN_FLAGS.values(), *_MOUSE_UP_FLAGS.values()}


class InputRejected(OSError):
    """Win32 explicitly reported zero inserted events (not an unknown result)."""


def _input_error_detail() -> str:
    getter = getattr(ctypes, "get_last_error", None)
    code = getter() if callable(getter) else 0
    reason = "，系统拒绝访问，请检查目标窗口权限" if code == 5 else ""
    return f"GetLastError={code}{reason}"


def _send_inputs(items: list[INPUT]) -> int:
    """Require every event to be accepted; zero/partial sends are failures."""
    if not items:
        return 0
    arr = (INPUT * len(items))(*items)
    size = ctypes.sizeof(INPUT)
    # Win32 can reject input without setting an error (e.g. UIPI). A
    # successfully returned count below the batch size means some actions
    # (a button release, a key, a click) did not happen and must not be
    # reported as success. Callers that own multi-step gestures still handle
    # cleanup on the raised error.
    if hasattr(ctypes, "set_last_error"):
        ctypes.set_last_error(0)
    sent = user32.SendInput(len(items), arr, size)
    if sent != len(items):
        error_type = InputRejected if sent == 0 else OSError
        raise error_type(f"SendInput 失败: {sent}/{len(items)} ({_input_error_detail()})")
    return sent


def _vk_input(vk: int, up: bool = False) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.u.ki.wVk = vk
    inp.u.ki.wScan = 0
    inp.u.ki.dwFlags = KEYEVENTF_KEYUP if up else 0
    inp.u.ki.time = 0
    inp.u.ki.dwExtraInfo = 0
    return inp


def press_vk(vk: int, hold_ms: int = 15) -> None:
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_press_vk(vk, hold_ms=hold_ms)
        return
    # Down and up are separate strict sends. If the down was accepted but a
    # later failure occurs, always attempt the matching up so a key is not
    # left held (which could keep typing/repeating until the user intervenes).
    try:
        _send_inputs([_vk_input(vk)])
    except BaseException:
        try:
            _send_inputs([_vk_input(vk, up=True)])
        except Exception:
            pass
        raise
    _send_inputs([_vk_input(vk, up=True)])
    if hold_ms > 0:
        time.sleep(hold_ms / 1000.0)


def hotkey(vks: list[int]) -> None:
    """按顺序组合按键，例如 [VK_CONTROL, ord('A')]。"""
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_hotkey(vks)
        return
    downs = [_vk_input(v) for v in vks]
    ups = [_vk_input(v, up=True) for v in reversed(vks)]
    try:
        _send_inputs(downs)
    except BaseException:
        try:
            _send_inputs(ups)
        except Exception:
            pass
        raise
    try:
        time.sleep(0.02)
    finally:
        _send_inputs(ups)
        time.sleep(0.02)


def type_text(text: str, interval_ms: int = 0) -> None:
    """用 Unicode 注入逐字输入（中文/emoji 都可靠，不依赖剪贴板与输入法）。"""
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_type_text(text, interval_ms=interval_ms)
        return
    units = text.encode("utf-16-le")
    pairs: list[tuple[INPUT, INPUT]] = []
    for i in range(0, len(units), 2):
        code = int.from_bytes(units[i : i + 2], "little")
        down = INPUT()
        down.type = INPUT_KEYBOARD
        down.u.ki.wVk = 0
        down.u.ki.wScan = code
        down.u.ki.dwFlags = KEYEVENTF_UNICODE
        down.u.ki.time = 0
        down.u.ki.dwExtraInfo = 0
        up = INPUT()
        up.type = INPUT_KEYBOARD
        up.u.ki.wVk = 0
        up.u.ki.wScan = code
        up.u.ki.dwFlags = KEYEVENTF_UNICODE | KEYEVENTF_KEYUP
        up.u.ki.time = 0
        up.u.ki.dwExtraInfo = 0
        pairs.append((down, up))
    for down, up in pairs:
        try:
            _send_inputs([down])
        except BaseException:
            try:
                _send_inputs([up])
            except Exception:
                pass
            raise
        _send_inputs([up])
        if interval_ms > 0:
            time.sleep(interval_ms / 1000.0)


def mouse_move(x: int, y: int, *, strict: bool = False) -> None:
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_mouse_move(x, y)
        return
    if strict:
        ctypes.set_last_error(0)
    moved = user32.SetCursorPos(int(x), int(y))
    if strict and not moved:
        raise OSError(f"SetCursorPos 失败 ({_input_error_detail()})")
    time.sleep(0.01)


def mouse_move_to(x: int, y: int) -> None:
    """Drag must stop before pressing/moving further if positioning was refused."""
    mouse_move(x, y, strict=True)


def mouse_button_pressed(button: str) -> bool:
    """Only the high bit indicates current state; the low bit records a past press."""
    if not IS_WINDOWS:
        return False
    return bool(user32.GetAsyncKeyState(_MOUSE_VK[button]) & 0x8000)


def mouse_down(button: str = "left") -> None:
    """Send only the button-down half of a click (for drag/hold gestures)."""
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_mouse_down(button)
        return
    flag = _MOUSE_DOWN_FLAGS.get(str(button or "left").lower(), MOUSEEVENTF_LEFTDOWN)
    _send_inputs([INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, 0)))])


def mouse_up(button: str = "left") -> None:
    """Send only the button-up half (safe to call in a drag finally guard)."""
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_mouse_up(button)
        return
    flag = _MOUSE_UP_FLAGS.get(str(button or "left").lower(), MOUSEEVENTF_LEFTUP)
    _send_inputs([INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(0, 0, 0, flag, 0, 0)))])


def mouse_click(x: int, y: int, button: str = "left", click_count: int = 1, interval_ms: int = 60) -> None:
    """在屏幕物理坐标点击（先移动光标，再按次数按下/抬起）。"""
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_mouse_click(x, y, button=button, click_count=click_count, interval_ms=interval_ms)
        return
    button = (button or "left").lower()
    down_flag, up_flag = {
        "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
        "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
        "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
    }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
    mouse_move(x, y)
    time.sleep(0.03)
    for i in range(max(1, int(click_count))):
        down_evt = INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(0, 0, 0, down_flag, 0, 0)))
        up_evt = INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(0, 0, 0, up_flag, 0, 0)))
        try:
            _send_inputs([down_evt])
        except BaseException:
            try:
                _send_inputs([up_evt])
            except Exception:
                pass
            raise
        _send_inputs([up_evt])
        if i + 1 < click_count:
            time.sleep(interval_ms / 1000.0)


def mouse_wheel(delta: int, horizontal: bool = False) -> None:
    if _use_mac_input():
        from . import macos_ax
        macos_ax.cg_mouse_wheel(delta, horizontal=horizontal)
        return
    flag = MOUSEEVENTF_HWHEEL if horizontal else MOUSEEVENTF_WHEEL
    _send_inputs([INPUT(type=INPUT_MOUSE, u=_INPUTUNION(mi=MOUSEINPUT(0, 0, ctypes.c_uint32(delta).value, flag, 0, 0)))])


# ---------- 剪贴板 ----------
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def _utf8_env() -> dict[str, str]:
    """pbcopy/pbpaste 按 locale 变量决定编码；从访达启动的 .app 没有这些变量，中文会变乱码。"""
    return {**os.environ, "LC_ALL": "en_US.UTF-8"}


def set_clipboard_text(text: str) -> bool:
    if IS_MACOS:
        try:
            import subprocess
            proc = subprocess.run(["/usr/bin/pbcopy"], input=str(text).encode("utf-8"), capture_output=True,
                                  timeout=5, env=_utf8_env())
            return proc.returncode == 0
        except Exception:
            return False
    data = ctypes.create_unicode_buffer(text)
    size = ctypes.sizeof(data)
    if not user32.OpenClipboard(None):
        return False
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            kernel32.GlobalFree(handle)
            return False
        ctypes.memmove(ptr, ctypes.addressof(data), size)
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            return False
        return True
    finally:
        user32.CloseClipboard()


def get_clipboard_text() -> str:
    if IS_MACOS:
        try:
            import subprocess
            proc = subprocess.run(["/usr/bin/pbpaste"], capture_output=True, timeout=5, env=_utf8_env())
            if proc.returncode == 0:
                return proc.stdout.decode("utf-8", errors="replace")
        except Exception:
            pass
        return ""
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


# ---------- 通用小工具 ----------
def control_type_short(name: str) -> str:
    """uiautomation 的 'ButtonControl' → 'Button'，便于跨层匹配与前端展示。"""
    s = str(name or "")
    return s[:-7] if s.endswith("Control") and len(s) > 7 else s


def rect_dict(left: float, top: float, right: float, bottom: float) -> dict:
    return {
        "x": int(round(left)),
        "y": int(round(top)),
        "width": max(0, int(round(right - left))),
        "height": max(0, int(round(bottom - top))),
    }


def rect_center(bounds: Optional[dict]) -> tuple[int, int]:
    if not bounds or not bounds.get("width") or not bounds.get("height"):
        return (0, 0)
    return (
        int(round(bounds["x"] + bounds["width"] / 2)),
        int(round(bounds["y"] + bounds["height"] / 2)),
    )
