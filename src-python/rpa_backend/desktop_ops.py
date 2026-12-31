"""兼容旧「鼠标键盘 / 窗口 / 截图」组件的桌面命令（Electron 版是 PowerShell 脚本，这里用 SendInput / ctypes）。"""
from __future__ import annotations

import base64
import ctypes
import io
import os
import sys
import time
from ctypes import wintypes as wt

import host_window

from . import windows as win
from .common import InputRejected, hotkey as send_hotkey
from .common import mouse_button_pressed, mouse_click, mouse_down, mouse_move, mouse_move_to, mouse_up
from .common import mouse_wheel, press_vk, type_text
from .sysops import cursor_pos

_VK = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "space": 0x20,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "insert": 0x2D,
    "printscreen": 0x2C,
    "volumemute": 0xAD,
    "volumedown": 0xAE,
    "volumeup": 0xAF,
    "nexttrack": 0xB0,
    "prevtrack": 0xB1,
    "playpause": 0xB3,
}
for _i in range(1, 13):
    _VK[f"f{_i}"] = 0x6F + _i

_VK_ALIASES = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "shift": "shift",
    "alt": "alt",
    "option": "alt",
    "win": "win",
    "windows": "win",
    "cmd": "win",
    "super": "win",
    "enter": "enter",
    "return": "enter",
    "esc": "esc",
    "escape": "esc",
    "del": "delete",
    "delete": "delete",
    "backspace": "backspace",
    "tab": "tab",
    "space": "space",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "pagedown": "pagedown",
    "insert": "insert",
    "printscreen": "printscreen",
    "f1": "f1",
    "f2": "f2",
    "f3": "f3",
    "f4": "f4",
    "f5": "f5",
    "f6": "f6",
    "f7": "f7",
    "f8": "f8",
    "f9": "f9",
    "f10": "f10",
    "f11": "f11",
    "f12": "f12",
}


def _vk_of(token: str) -> int | None:
    raw = str(token or "").strip()
    if not raw:
        return None
    low = raw.lower()
    canon = _VK_ALIASES.get(low, low)
    if canon in _VK:
        return _VK[canon]
    if len(raw) == 1:
        ch = raw.upper()
        if "A" <= ch <= "Z" or "0" <= ch <= "9":
            return ord(ch)
        if ch in "!@#$%^&*()_+-=[]{};:'\",.<>/?\\|`~":
            # 符号键用 VkKeyScanW 映射（含 Shift 状态时仍取基础键）
            try:
                import ctypes

                scan = ctypes.windll.user32.VkKeyScanW(ord(raw))
                if scan != -1:
                    return scan & 0xFF
            except Exception:
                pass
    return None


def _smooth_move(x: int, y: int, duration_ms: int) -> None:
    duration = max(0, int(duration_ms or 0))
    if duration <= 0:
        mouse_move_to(x, y)
        return
    sx, sy = cursor_pos()
    steps = max(2, min(60, duration // 16))
    for i in range(1, steps + 1):
        t = i / steps
        mouse_move_to(int(round(sx + (x - sx) * t)), int(round(sy + (y - sy) * t)))
        time.sleep(duration / 1000.0 / steps)


def _foreground_hwnd_macos() -> int:
    """Return the frontmost window's CGWindowNumber (0 when unavailable)."""
    try:
        from . import macos_ax
        fg_info = macos_ax.foreground_window_macos()
        return int((fg_info or {}).get("hwnd") or 0)
    except Exception:
        return 0


def _check_expected_hwnd(expected_hwnd) -> None:
    if expected_hwnd is None:
        return
    if sys.platform == "darwin":
        # macOS：用 CGWindowList 的前台窗口做同样核对（不要碰 user32）。
        fg = _foreground_hwnd_macos()
    else:
        fg = win.user32.GetForegroundWindow()
    if not fg or int(fg) != int(expected_hwnd):
        raise InputRejected('前台窗口已变化，未向当前焦点输入。')


def click(
    x: float = 0,
    y: float = 0,
    button: str = "left",
    click_type: str = "click",
    click_count: int = 1,
    duration: int = 0,
    *,
    expected_hwnd=None,
) -> dict:
    tx, ty = int(round(x or 0)), int(round(y or 0))
    btn = str(button or "left").lower()
    ct = str(click_type or "click").lower()
    if ct == "move" or btn == "none":
        _smooth_move(tx, ty, duration)
        return {"success": True, "x": tx, "y": ty, "moved": True}
    _smooth_move(tx, ty, duration)
    count = max(1, int(click_count or 1))
    if ct == "dblclick":
        count = max(2, count)
    host_window.require_external_input((tx, ty))
    _check_expected_hwnd(expected_hwnd)
    mouse_click(tx, ty, button=btn, click_count=count)
    return {"success": True, "x": tx, "y": ty}


def _drag_should_stop(should_stop) -> bool:
    try:
        return bool(should_stop and should_stop())
    except Exception:
        return True


def _drag_sleep(ms: float, should_stop) -> bool:
    """Stop-aware sleep; returns True if a stop was requested."""
    deadline = time.monotonic() + max(0.0, float(ms)) / 1000.0
    while True:
        if _drag_should_stop(should_stop):
            return True
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(0.01, left))


def _release_drag_button(button: str, should_stop) -> tuple[bool, bool, str]:
    """Never let a stop request interrupt cleanup. An accepted UP alone is not proof."""
    errors = []
    up_sent = False
    stopped = False
    for attempt in range(4):  # initial UP + at most three retries
        if attempt:
            time.sleep(0.04)
            stopped = _drag_should_stop(should_stop) or stopped
        if not up_sent:
            try:
                mouse_up(button)
                up_sent = True
            except Exception as exc:  # noqa: BLE001 - an UP failure must not skip cleanup
                errors.append(f"mouse_up 抬键注入失败: {exc}")
        try:
            # The async state can lag the insertion of the UP into the input queue.
            if up_sent:
                time.sleep(0.01)
            held = mouse_button_pressed(button)
        except Exception as exc:  # noqa: BLE001
            # If UP was accepted, retry just the read rather than sending a stray UP.
            errors.append(f"GetAsyncKeyState 核验失败: {exc}")
            continue
        if held:
            errors.append(f"{button} 物理键仍按住")
            up_sent = False
        elif up_sent:
            if errors:
                errors.append("重试后已确认抬键")
            return True, stopped, "; ".join(dict.fromkeys(errors))
    return False, stopped, "抬键未确认；" + "; ".join(dict.fromkeys(errors))


def drag(
    x1: float,
    y1: float,
    x2: float | None = None,
    y2: float | None = None,
    button: str = "left",
    duration_ms: int = 500,
    hold_ms: int = 80,
    points=None,
    release_hold_ms: int = 40,
    should_stop=None,
    before_press=None,
) -> dict:
    """Physical-pixel held-button drag/polyline with verified mouse-up in finally.

    The button is pressed only after hovering at the start, held for hold_ms, then
    moved through smooth interpolated points while polling should_stop(). Once
    DOWN is accepted, every exit attempts UP for that same button, retrying only
    on failure. Recovery does not turn a failed gesture into clean success.
    """
    btn = str(button or "left").lower()
    try:
        x1, y1 = int(round(float(x1))), int(round(float(y1)))
    except Exception:
        return {"success": False, "from": [0, 0], "to": [0, 0], "moved_steps": 0,
                "stopped": False, "down_sent": False, "released": True, "error": "drag 起点坐标无效"}
    path: list[list[int]] = [[x1, y1]]
    try:
        if btn not in ("left", "right", "middle"):
            raise ValueError("不支持的鼠标按钮")
        if points is not None:
            if not isinstance(points, (list, tuple)) or len(points) > 400:
                raise ValueError("最多支持 400 个坐标点")
            for p in points:
                if (not isinstance(p, (list, tuple)) or len(p) != 2
                        or any(type(v) not in (int, float) for v in p)):
                    raise ValueError("point must be [x,y]")
                path.append([int(round(float(p[0]))), int(round(float(p[1])))])
        elif x2 is not None and y2 is not None:
            path.append([int(round(float(x2))), int(round(float(y2)))])
        if len(path) < 2:
            return {"success": False, "from": [x1, y1], "to": [x1, y1], "moved_steps": 0,
                    "stopped": False, "down_sent": False, "released": True, "error": "drag 缺少终点或 points 路径"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "from": [x1, y1], "to": [x1, y1], "moved_steps": 0,
                "stopped": False, "down_sent": False, "released": True, "error": f"drag 路径无效: {exc}"}
    try:
        requested_duration_ms = int(duration_ms)
        duration_ms = max(50, min(15000, requested_duration_ms))
        hold_ms = max(0, min(1000, int(hold_ms)))
        release_hold_ms = max(0, min(1000, int(release_hold_ms)))
    except Exception:
        duration_ms, hold_ms, release_hold_ms = 500, 80, 40
        requested_duration_ms = duration_ms

    segments = len(path) - 1
    # Never shortcut a corner. Reduce interpolation first, then extend the
    # schedule when even the original waypoints would exceed 100 moves/s.
    duration_ms = max(duration_ms, 10 * segments)
    step_budget = duration_ms // 10
    desired = max(2, round(duration_ms / (segments * 20)))
    steps_per_seg = min(desired, 140, step_budget // segments)
    total_steps = steps_per_seg * segments

    moved = 0
    stopped = False
    ok = False
    error = ""
    down_sent: bool | None = False
    released = False
    cur = [x1, y1]
    try:
        stopped = _drag_should_stop(should_stop)
        if not stopped:
            mouse_move_to(x1, y1)
            stopped = _drag_sleep(35, should_stop)
        if not stopped and before_press is not None:
            # Hover may have opened another window over the original canvas.
            # Validate at the last possible moment, before taking button ownership.
            before_press(x1, y1)
            stopped = _drag_should_stop(should_stop)
        if not stopped:
            host_window.require_external_input((x1, y1))
            # None means delivery is uncertain. Only a definitive rejection can
            # safely skip cleanup once an attempt has started.
            down_sent = None
            try:
                mouse_down(btn)
            except InputRejected:
                down_sent = False
                raise
            down_sent = True
            if _drag_sleep(hold_ms, should_stop):
                stopped = True
        if not stopped:
            reached_end = True
            move_begin = time.perf_counter()
            global_step = 0
            for si in range(segments):
                if stopped:
                    break
                ax, ay = path[si]
                bx, by = path[si + 1]
                for step in range(1, steps_per_seg + 1):
                    if _drag_should_stop(should_stop):
                        stopped = True
                        reached_end = False
                        break
                    t = step / float(steps_per_seg)
                    nx = int(round(ax + (bx - ax) * t))
                    ny = int(round(ay + (by - ay) * t))
                    host_window.require_external_input((nx, ny))
                    mouse_move_to(nx, ny)
                    cur = [nx, ny]
                    moved += 1
                    global_step += 1
                    # Absolute monotonic schedule: on Windows time.sleep can overshoot
                    # ~2x under coarse timer granularity, so sleep only the remaining
                    # time until this interpolated point's target instant.  If the
                    # machine falls behind, continue emitting points without adding
                    # extra cumulative delay.
                    target_t = move_begin + (duration_ms / 1000.0) * (global_step / float(total_steps))
                    delay = target_t - time.perf_counter()
                    if delay > 0:
                        if _drag_sleep(delay * 1000.0, should_stop):
                            stopped = True
                            reached_end = False
                            break
                    elif _drag_should_stop(should_stop):
                        stopped = True
                        reached_end = False
                        break
                if stopped:
                    break
            if not stopped:
                if _drag_sleep(release_hold_ms, should_stop):
                    stopped = True
                else:
                    ok = reached_end and moved > 0
    except Exception as exc:  # noqa: BLE001 - finally below must still raise the button
        error = f"{type(exc).__name__}: {exc}"
        if down_sent is None:
            error = "鼠标按下未确认；" + error
        ok = False
    finally:
        if down_sent is not False:
            released, stop_during_release, release_error = _release_drag_button(btn, should_stop)
            stopped = stopped or stop_during_release
            if release_error:
                error = (error + "; " if error else "") + release_error
        elif stopped:
            # Clean cancellation before DOWN: there is no button to release.
            released = True
    if stopped:
        ok = False
    return {
        "success": bool(ok and released and not stopped and not error),
        "from": [x1, y1],
        "to": cur,
        "moved_steps": int(moved),
        "requested_duration_ms": requested_duration_ms,
        "effective_duration_ms": duration_ms,
        "duration_extended": duration_ms > requested_duration_ms,
        "stopped": bool(stopped),
        "down_sent": down_sent,
        "released": bool(released),
        "error": error,
    }


def keys(text: str, *, expected_hwnd=None) -> dict:
    host_window.require_external_input()
    _check_expected_hwnd(expected_hwnd)
    type_text(str(text or ""))
    return {"success": True}


def hotkey(keys_text: str, *, expected_hwnd=None) -> dict:
    tokens = [t for t in str(keys_text or "").replace(" ", "").split("+") if t]
    if not tokens:
        return {"success": False, "error": "无法识别的快捷键: " + str(keys_text or "")}
    vks: list[int] = []
    for tok in tokens:
        vk = _vk_of(tok)
        if vk is None:
            return {"success": False, "error": "无法识别的快捷键: " + str(keys_text or "")}
        vks.append(vk)
    host_window.require_external_input()
    _check_expected_hwnd(expected_hwnd)
    # 单键（enter/tab/esc 等）：直接按一次，保留 keydown/keyup 间隔
    if len(vks) == 1:
        press_vk(vks[0])
    else:
        send_hotkey(vks)
    return {"success": True}


def scroll(x: float = 0, y: float = 0, direction: str = "down", amount: int = 3, *,
           expected_hwnd=None) -> dict:
    tx, ty = int(round(x or 0)), int(round(y or 0))
    if tx or ty:
        mouse_move_to(tx, ty)
        time.sleep(0.03)
    d = str(direction or "down").lower()
    n = max(1, int(amount or 3))
    host_window.require_external_input(cursor_pos())
    _check_expected_hwnd(expected_hwnd)
    if d == "up":
        mouse_wheel(120 * n)
    elif d == "down":
        mouse_wheel(-120 * n)
    elif d == "right":
        mouse_wheel(120 * n, horizontal=True)
    elif d == "left":
        mouse_wheel(-120 * n, horizontal=True)
    else:
        mouse_wheel(-120 * n)
    return {"success": True}


_WINDOW_HELPER_PROCESSES = {
    "shellexperiencehost.exe", "sihost.exe", "startmenuexperiencehost.exe",
    "searchhost.exe", "searchapp.exe", "lockapp.exe", "widgets.exe",
    "widgetservice.exe", "textinputhost.exe", "dwm.exe",
}
_UWP_CORE_CLASS = "windows.ui.core.corewindow"
_UWP_FRAME_CLASS = "applicationframewindow"


class _MonitorInfo(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
    ]


def _is_helper_window(window: dict) -> bool:
    proc = str(window.get("processName") or "").casefold()
    cls = str(window.get("className") or "").casefold()
    if proc in _WINDOW_HELPER_PROCESSES:
        return True
    return cls in {"tooltips_class32", "notifyiconoverflowwindow", "toastwnd"}


def _fills_work_area(hwnd: int) -> bool:
    """Frameless apps can fill a monitor's work area without WS_MAXIMIZE."""
    try:
        u = win.user32
        monitor = getattr(u, "MonitorFromWindow", None)
        get_info = getattr(u, "GetMonitorInfoW", None)
        if not callable(monitor) or not callable(get_info):
            return False
        info = _MonitorInfo()
        info.cbSize = ctypes.sizeof(_MonitorInfo)
        hmon = monitor(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not hmon or not get_info(hmon, ctypes.byref(info)):
            return False
        work = info.rcWork
        if work.right <= work.left or work.bottom <= work.top:
            return False
        rect = win._rect(hwnd)
        if ((int(rect["x"]), int(rect["y"]),
             int(rect["x"]) + int(rect["width"]), int(rect["y"]) + int(rect["height"]))
                == (int(work.left), int(work.top), int(work.right), int(work.bottom))):
            return True
        # Custom-maximized frameless windows (WeChat 4.x) keep invisible
        # resize borders outside the work area, while their client rect fills
        # it exactly. Check the visible client surface too.
        try:
            rc, pt = wt.RECT(), wt.POINT()
            if (u.GetClientRect(hwnd, ctypes.byref(rc))
                    and u.ClientToScreen(hwnd, ctypes.byref(pt))
                    and rc.right > 0 and rc.bottom > 0):
                return ((int(pt.x), int(pt.y), int(pt.x) + int(rc.right), int(pt.y) + int(rc.bottom))
                        == (int(work.left), int(work.top), int(work.right), int(work.bottom)))
        except Exception:
            pass
        return False
    except Exception:
        return False


def _is_work_window(window: dict) -> bool:
    """Extra exclusions for implicit targeting, including tool windows with APPWINDOW."""
    if not str(window.get("title") or "").strip() or window.get("visible") is False:
        return False
    if _is_helper_window(window):
        return False
    cls = str(window.get("className") or "").casefold()
    if cls == _UWP_CORE_CLASS:
        return False
    # WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT
    excluded = 0x00000008 | 0x00000080 | 0x08000000 | 0x00000020
    read_style = getattr(win.user32, "GetWindowLongW", None)
    try:
        style = int(read_style(int(window["hwnd"]), win.GWL_EXSTYLE)) if read_style else int(window.get("exStyle", 0) or 0)
    except Exception:
        style = int(window.get("exStyle", 0) or 0)
    return not (style & excluded)


def _restore_target_window(hwnd: int) -> bool:
    """Restore a normal, maximized, minimized or custom full-work-area window."""
    u = win.user32
    try:
        zoomed = bool(u.IsZoomed(hwnd))
        iconic = bool(u.IsIconic(hwnd))
    except Exception:
        return False
    fills = not zoomed and not iconic and _fills_work_area(hwnd)
    if not (zoomed or iconic or fills):
        return False
    if zoomed or iconic:
        u.ShowWindow(hwnd, win.SW_RESTORE)
    else:
        # WeChat 4.x and similar frameless clients track maximize themselves;
        # SC_RESTORE is the same command a taskbar "restore" sends.
        try:
            result = ctypes.c_size_t()
            u.SendMessageTimeoutW(hwnd, 0x0112, 0xF120, 0, 0x23, 250, ctypes.byref(result))
        except Exception:
            pass
    deadline = time.monotonic() + 0.7
    while time.monotonic() < deadline:
        time.sleep(0.04)
        try:
            if not bool(u.IsZoomed(hwnd)) and not bool(u.IsIconic(hwnd)) and not _fills_work_area(hwnd):
                return True
        except Exception:
            return False
    if fills:
        try:
            u.ShowWindow(hwnd, win.SW_RESTORE)
        except Exception:
            return False
        time.sleep(0.12)
        try:
            return not bool(u.IsZoomed(hwnd)) and not bool(u.IsIconic(hwnd)) and not _fills_work_area(hwnd)
        except Exception:
            return False
    return False


def _mac_window_transform(title: str, dx: int, dy: int, dw: int, dh: int,
                          width: int | None, height: int | None) -> dict:
    """macOS：AXUIElement 移动/缩放非自身窗口。"""
    from . import macos_ax
    own_pid = os.getpid()
    try:
        wins = win.list_windows(visible_only=True, title_only=True)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"枚举窗口失败: {exc}"}
    wins = [w for w in wins if int(w.get("pid") or 0) != own_pid and int(w.get("hwnd") or 0) > 0]
    if title:
        want = title.casefold()
        hits = [w for w in wins if want in str(w.get("title") or "").casefold()]
    else:
        hits = [w for w in wins if str(w.get("title") or "").strip()]
        active = [w for w in hits if w.get("active")]
        if active:
            hits = active + [w for w in hits if not w.get("active")]
    if not hits:
        if title:
            return {"success": False, "error": f"未找到标题包含「{title}」的非自身窗口"}
        return {"success": False, "error": "没有找到可操作的非自身普通窗口"}
    target = hits[0]
    hwnd = int(target["hwnd"])
    before = dict(target.get("bounds") or {})
    nw = int(width) if width is not None else int(before.get("width", 0)) + int(dw)
    nh = int(height) if height is not None else int(before.get("height", 0)) + int(dh)
    nx = int(before.get("x", 0)) + int(dx)
    ny = int(before.get("y", 0)) + int(dy)
    try:
        res = macos_ax.ax_move_resize_window(hwnd, nx, ny, nw, nh)
        after = dict(res.get("bounds") or {})
        placed = bool(res.get("success")) and abs(int(after.get("x", 0)) - nx) <= 12 \
            and abs(int(after.get("y", 0)) - ny) <= 12 \
            and abs(int(after.get("width", 0)) - nw) <= 12 \
            and abs(int(after.get("height", 0)) - nh) <= 12
        detail = (f"窗口「{str(target.get('title') or '')[:48]}」"
                  f"移到 ({int(after.get('x', 0))},{int(after.get('y', 0))}) "
                  f"尺寸 {int(after.get('width', 0))}×{int(after.get('height', 0))}")
        return {"success": placed, "ok": placed, "hwnd": hwnd,
                "title": str(target.get("title") or "")[:120],
                "before": before, "after": after, "detail": detail,
                "error": "" if placed else "AXUIElement 未达到目标位置/尺寸"}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "hwnd": hwnd, "title": str(target.get("title") or "")[:120],
                "error": f"window_transform 失败: {type(exc).__name__}: {exc}"}


def window_transform(
    title: str = "",
    dx: int = 0,
    dy: int = 0,
    dw: int = 0,
    dh: int = 0,
    width: int | None = None,
    height: int | None = None,
) -> dict:
    """Move/resize a non-self normal window via Win32 SetWindowPos.

    Without a title, prefer the eligible foreground HWND over topmost widgets.
    When the mic brings DictaScript itself to the foreground, fall back to the
    first non-self normal window in Z order.
    """
    try:
        dx, dy, dw, dh = int(dx or 0), int(dy or 0), int(dw or 0), int(dh or 0)
        width = None if width is None else int(width)
        height = None if height is None else int(height)
    except Exception:
        return {"success": False, "error": "窗口变换参数必须是整数"}
    if not any((dx, dy, dw, dh, width is not None, height is not None)):
        return {"success": False, "error": "window_transform 至少需要一个有效变换参数"}
    title = str(title or "").strip()
    if sys.platform == "darwin" and getattr(win, "user32", None) is None:
        # 仅当没有 Win32 user32（即真的在 macOS 上运行）时才走原生分支；
        # 单元测试会 mock windows.user32 来验证 Windows 逻辑，此时仍走原路径。
        return _mac_window_transform(title, dx, dy, dw, dh, width, height)
    own_processes = {"free-rpa-next.exe", "free-rpa-next-debug.exe", "dictascript.exe", "dictascript-cli.exe",
                     "dictascript 语音助手.exe", "dictascript-voice-cli.exe",
                     "free-rpa-voice-assistant.exe", "free-rpa-voice-cli.exe"}
    try:
        wins = win.list_windows(visible_only=True, title_only=True, include_tool_windows=False,
                                min_width=80, min_height=50)
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"枚举窗口失败: {exc}"}
    wins = [w for w in wins if host_window.external(w)
            and str(w.get("processName") or "").casefold() not in own_processes
            and not _is_helper_window(w)]
    # Win11 UWP apps expose both an ApplicationFrameWindow and an internal
    # CoreWindow with the same title. Prefer the frame (the user-visible window
    # that accepts move/resize); never let the helper duplicate win by Z order.
    frames = {str(w.get("title") or "").strip().casefold() for w in wins
              if str(w.get("className") or "").casefold() == _UWP_FRAME_CLASS
              and str(w.get("title") or "").strip()}
    if frames:
        wins = [w for w in wins if not (
            str(w.get("className") or "").casefold() == _UWP_CORE_CLASS
            and str(w.get("title") or "").strip().casefold() in frames)]
    if title:
        want = title.casefold()
        hits = [w for w in wins if want in str(w.get("title") or "").casefold()]
        hits.sort(key=lambda w: 0 if str(w.get("title") or "").strip().casefold() == want else 1)
    else:
        try:
            fg = int(win.user32.GetForegroundWindow() or 0)
            # Stable sort keeps the rest in Z order when the mic owns focus.
            wins.sort(key=lambda w: int(w["hwnd"]) != fg)
            hits = [w for w in wins if _is_work_window(w)]
        except Exception as exc:  # noqa: BLE001
            return {"success": False, "error": f"核验工作窗口失败: {exc}"}
    if not hits:
        if title:
            return {"success": False, "error": f"未找到标题包含「{title}」的非自身窗口"}
        return {"success": False, "error": "没有找到可操作的非自身普通窗口"}
    target = hits[0]
    hwnd = int(target["hwnd"])
    try:
        if not host_window.external(target, win._window_pid):
            return {"success": False, "error": "窗口身份已变化，未操作"}
        _restore_target_window(hwnd)
        if not host_window.external(target, win._window_pid):
            return {"success": False, "error": "窗口身份已变化，未操作"}
        before = win._rect(hwnd)
        nw = int(width) if width is not None else int(before["width"]) + dw
        nh = int(height) if height is not None else int(before["height"]) + dh
        nw = max(80, min(12000, nw))
        nh = max(50, min(12000, nh))
        nx = int(before["x"]) + dx
        ny = int(before["y"]) + dy
        # Some frameless clients (WeChat 4.x) persist their normal rect as the
        # full work area, so SC_RESTORE cannot create a smaller "normal" rect.
        # Asking to enlarge an already full-screen window is satisfied; never
        # call SetWindowPos into a clamped failure.
        if _fills_work_area(hwnd) and dx == 0 and dy == 0:
            grown_w = width is not None and width > int(before["width"]) or (width is None and dw > 0)
            grown_h = height is not None and height > int(before["height"]) or (height is None and dh > 0)
            smaller_w = width is not None and width < int(before["width"]) or (width is None and dw < 0)
            smaller_h = height is not None and height < int(before["height"]) or (height is None and dh < 0)
            if (grown_w or grown_h) and not smaller_w and not smaller_h:
                detail = (f"窗口「{str(target.get('title') or '')[:48]}」已铺满屏幕，"
                          f"无需继续放大（{int(before['width'])}×{int(before['height'])}）")
                return {"success": True, "ok": True, "hwnd": hwnd,
                        "title": str(target.get("title") or "")[:120],
                        "before": before, "after": before, "detail": detail,
                        "error": "", "already_full": True}
        flags = 0x0010 | 0x0004  # SWP_NOACTIVATE | SWP_NOZORDER
        if not host_window.external(target, win._window_pid):
            return {"success": False, "error": "窗口身份已变化，未变换"}
        ok = bool(win.user32.SetWindowPos(hwnd, None, nx, ny, nw, nh, flags))
        time.sleep(0.08)
        after = win._rect(hwnd)
        placed = (ok and abs(int(after["x"]) - nx) <= 10 and abs(int(after["y"]) - ny) <= 10
                  and abs(int(after["width"]) - nw) <= 10 and abs(int(after["height"]) - nh) <= 10)
        detail = (f"窗口「{str(target.get('title') or '')[:48]}」"
                  f"移到 ({int(after['x'])},{int(after['y'])}) "
                  f"尺寸 {int(after['width'])}×{int(after['height'])}")
        error = ""
        if not placed:
            error = (f"SetWindowPos 未达到目标位置/尺寸（期望 {nx},{ny} {nw}×{nh}，"
                     f"实际 {int(after['x'])},{int(after['y'])} {int(after['width'])}×{int(after['height'])}）")
        return {"success": bool(placed), "ok": bool(placed), "hwnd": hwnd,
                "title": str(target.get("title") or "")[:120],
                "before": before, "after": after, "detail": detail,
                "error": error}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "hwnd": hwnd, "title": str(target.get("title") or "")[:120],
                "error": f"window_transform 失败: {type(exc).__name__}: {exc}"}


def window_action(action: str = "maximize", title: str = "") -> dict:
    act = str(action or "maximize").lower()
    title = str(title or "").strip()
    if title:
        hits = [w for w in win.find_windows(title_contains=title) if host_window.external(w)]
        if not hits:
            return {"success": False, "error": f"未找到标题包含「{title}」的窗口"}
        target = hits[0]
        target_name = title
    else:
        target = win.active_window()
        if not target:
            return {"success": False, "error": "找不到前台窗口"}
        target_name = "前台窗口"
    hwnd = int(target["hwnd"])
    try:
        if (not host_window.external(target, win._window_pid)
                or str(target.get('processName') or '').casefold() in ('weixin.exe', 'wechat.exe')):
            return {"success": False, "error": "窗口已变化、属于助手或需专门核验，未操作"}
        if act == "activate":
            act_res = win.activate(hwnd)
            if isinstance(act_res, dict) and act_res.get("activated") is False:
                return {"success": False, "target": target_name, "hwnd": hwnd,
                        "error": "未能确认目标窗口已到前台"}
        elif act == "minimize":
            win.minimize(hwnd)
        elif act == "maximize":
            win.maximize(hwnd)
        elif act == "restore":
            win.restore(hwnd)
        elif act == "close":
            win.close_window(hwnd)
        else:
            return {"success": False, "error": f"不支持的窗口操作: {act}"}
        return {"success": True, "target": target_name, "hwnd": hwnd}
    except Exception as exc:
        return {"success": False, "error": f"窗口操作失败: {exc}"}


def screenshot() -> dict:
    """全屏截图，返回 dataUrl（与旧 Electron desktop:screenshot 返回结构一致）。"""
    try:
        from PIL import ImageGrab

        img = ImageGrab.grab(all_screens=True)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data = base64.b64encode(buf.getvalue()).decode("ascii")
        return {"success": True, "dataUrl": "data:image/png;base64," + data, "width": img.width, "height": img.height}
    except Exception as exc:
        return {"success": False, "error": str(exc)}
