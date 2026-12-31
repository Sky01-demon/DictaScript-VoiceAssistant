"""Place a deterministic local stroke on the working window, not the voice bar.

Only the local drawing router may choose a new centre. An arbitrary drag must
never be silently redirected. No screenshot or focus change is required.
"""
from __future__ import annotations

import ctypes
import sys
import os
import time
from ctypes import wintypes as wt

import host_window
from actions import norm_to_px
from app_icon import VOICE_NAME, CLI_STEM

_CANVAS_INSET = 12
_BAR_CLEARANCE = 14
_BAR_TITLE = VOICE_NAME
_MOVE_FLAGS = 0x0001 | 0x0004 | 0x0010  # SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
if sys.platform == "win32":
    _u = ctypes.WinDLL('user32', use_last_error=True)
    _k = ctypes.WinDLL('kernel32', use_last_error=True)
    _u.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _u.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    _u.WindowFromPoint.argtypes = [wt.POINT]
    _u.WindowFromPoint.restype = wt.HWND
    _u.GetAncestor.argtypes = [wt.HWND, wt.UINT]
    _u.GetAncestor.restype = wt.HWND
    _u.GetForegroundWindow.restype = wt.HWND
    _u.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    _u.FindWindowW.restype = wt.HWND
    _u.IsWindowVisible.argtypes = [wt.HWND]
    _u.IsIconic.argtypes = [wt.HWND]
    _u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    _u.IsWindow.argtypes = [wt.HWND]
    _u.IsWindow.restype = wt.BOOL
    _u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    _u.GetWindowThreadProcessId.restype = wt.DWORD
    _u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    _u.SetWindowPos.restype = wt.BOOL
    _k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k.OpenProcess.restype = wt.HANDLE
    _k.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    _k.QueryFullProcessImageNameW.restype = wt.BOOL
    _k.CloseHandle.argtypes = [wt.HANDLE]
    _k.CloseHandle.restype = wt.BOOL


else:
    _u = _k = None
class Obstructed(Exception):
    pass


def root_at(x, y):
    child = _u.WindowFromPoint(wt.POINT(x, y))
    return int(_u.GetAncestor(child, 2) or child or 0) if child else 0


def _rect_of(hwnd):
    rc = wt.RECT()
    if hwnd and _u.GetWindowRect(hwnd, ctypes.byref(rc)):
        return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
    return None


def _process_exe(hwnd):
    """Only relocate our own visible assistant, never another same-title app."""
    pid = wt.DWORD()
    if not _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
        return ''
    handle = _k.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ''
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(len(buf))
        if not _k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return ''
        return os.path.basename(buf.value).lower()
    finally:
        _k.CloseHandle(handle)


_OUR_GUI = {VOICE_NAME.lower() + '.exe', 'free-rpa-voice-assistant.exe', 'dictascript.exe', 'python.exe', 'pythonw.exe'}


def _bar_window():
    # Never borrow a same-titled Python process or a separate GUI from a CLI.
    hwnd = host_window.resolve() if host_window.bound() else _u.FindWindowW(None, _BAR_TITLE)
    pid = wt.DWORD()
    if (hwnd and _u.IsWindowVisible(hwnd) and not _u.IsIconic(hwnd)
            and _u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) and host_window.is_bar(hwnd, pid.value)
            and (host_window.bound() or _process_exe(hwnd) in _OUR_GUI)):
        rect = _rect_of(hwnd)
        if rect and rect[2] > rect[0] and rect[3] > rect[1]:
            return int(hwnd), rect
    return None, None


def bar_rect():
    return _bar_window()[1]


def _work_area_for_drawing():
    rc = wt.RECT()
    if _u.SystemParametersInfoW(48, 0, ctypes.byref(rc), 0):
        return int(rc.left), int(rc.top), int(rc.right), int(rc.bottom)
    return None


def _canvas(size):
    from actions import _backend
    desktop_ops, _, windows = _backend()
    fg = int(_u.GetForegroundWindow() or 0)
    wins = windows.list_windows(visible_only=True, title_only=True, include_tool_windows=False,
                                min_width=120, min_height=90)
    candidates = [w for w in wins if host_window.external(w) and not w.get('minimized')
                   and str(w.get('processName', '')).lower() not in {
                       VOICE_NAME.lower() + '.exe', CLI_STEM.lower() + '.exe',
                       'free-rpa-voice-assistant.exe', 'free-rpa-voice-cli.exe', 'free-rpa-next.exe',
                      'free-rpa-next-debug.exe', 'dictascript.exe'} and desktop_ops._is_work_window(w)]
    if not candidates:
        raise Obstructed('未找到可绘制的工作窗口，请先打开画布。')
    hwnd = next((w['hwnd'] for w in candidates if w['hwnd'] == fg), candidates[0]['hwnd'])
    rc, origin, work = wt.RECT(), wt.POINT(), wt.RECT()
    if not _u.GetClientRect(hwnd, ctypes.byref(rc)) or not _u.ClientToScreen(hwnd, ctypes.byref(origin)):
        raise Obstructed('无法确定画布客户区，未落笔。')
    if not _u.SystemParametersInfoW(48, 0, ctypes.byref(work), 0):  # SPI_GETWORKAREA
        raise Obstructed('无法确定屏幕工作区，未落笔。')
    return hwnd, (max(0, work.left, origin.x) + _CANVAS_INSET,
                  max(0, work.top, origin.y) + _CANVAS_INSET,
                  min(size[0], work.right, origin.x + rc.right) - _CANVAS_INSET,
                  min(size[1], work.bottom, origin.y + rc.bottom) - _CANVAS_INSET)


def _overlaps(box, other, margin=12):
    return bool(other and box[0] < other[2] + margin and box[2] >= other[0] - margin
                and box[1] < other[3] + margin and box[3] >= other[1] - margin)


def _bounds(pts):
    xs, ys = zip(*pts)
    return min(xs), min(ys), max(xs), max(ys)


def _place(points, area, bar, hwnd):
    """Clip the search space, never the stroke. Minimize translation."""
    x, y, x2, y2 = _bounds(points)
    w, h = x2 - x, y2 - y
    left, top, right, bottom = area
    if right - left <= w or bottom - top <= h:
        raise Obstructed('画布可见区域太小，请先放大画布再画。')
    xs = [x, left, right - w - 1, (left + right - w) // 2]
    ys = [y, top, bottom - h - 1, (top + bottom - h) // 2]
    if bar:
        xs.extend([bar[0] - w - 14, bar[2] + 14])
        ys.extend([bar[1] - h - 14, bar[3] + 14])
    candidates = sorted({(xx - x, yy - y) for xx in xs for yy in ys
                         if left <= xx < right - w and top <= yy < bottom - h},
                        key=lambda d: (d[0]**2 + d[1]**2, d))
    for dx, dy in candidates:
        shifted = [(px + dx, py + dy) for px, py in points]
        if not _overlaps(_bounds(shifted), bar) and all(root_at(*p) == hwnd for p in shifted):
            return shifted
    raise Obstructed('画布被浮窗或其他窗口遮挡，请移开遮挡或放大画布。未落笔。')


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


def _nearest_stroke(box, area, target, margin=_BAR_CLEARANCE):
    """Nearest rigid translation in the canvas's visible area avoiding target."""
    l, t, r, b = area
    x, y, x2, y2 = box
    w, h = x2 - x, y2 - y
    max_x, max_y = r - w - 1, b - h - 1
    if max_x < l or max_y < t:
        return None
    bx, by, br, bb = target
    regions = [(l, max_x, t, max_y),  # unconstrained, then the four sides of the bar
               (l, min(max_x, bx - margin - w), t, max_y),
               (max(l, br + margin), max_x, t, max_y),
               (l, max_x, t, min(max_y, by - margin - h)),
               (l, max_x, max(t, bb + margin), max_y)]
    best = None
    for xlo, xhi, ylo, yhi in regions:
        # Every feasible placement is in one of these four half-planes of the
        # bar. Clamp each region to its nearest point and compare all of them.
        if xlo > xhi or ylo > yhi:
            continue
        sx, sy = _clamp(x, xlo, xhi), _clamp(y, ylo, yhi)
        delta = (sx - x, sy - y)
        cost = delta[0] ** 2 + delta[1] ** 2
        if not _overlaps((sx, sy, sx + w, sy + h), target) and (best is None or cost < best[0]):
            best = (cost, delta)
    return best[1] if best is not None else None


def _plan_with_bar_shift(points, area, hwnd):
    """Fallback only: park the bar elsewhere in the same work area, not on the path."""
    bar_hwnd, original = _bar_window()
    work = _work_area_for_drawing()
    if not bar_hwnd or not original or not work:
        return None
    bx, by, br, bb = original
    bw, bh = br - bx, bb - by
    wl, wt_, wr, wb = work
    if wl > bx or wt_ > by or wr < br or wb < bb:
        return None  # never move a window that did not start wholly in this work area
    xs = {wl, wr - bw, (wl + wr - bw) // 2, _clamp(bx, wl, wr - bw)}
    ys = {wt_, wb - bh, (wt_ + wb - bh) // 2, _clamp(by, wt_, wb - bh)}
    box = _bounds(points)
    xs.update((box[2] + _BAR_CLEARANCE, box[0] - _BAR_CLEARANCE - bw, box[2] - bw))
    ys.update((box[3] + _BAR_CLEARANCE, box[1] - _BAR_CLEARANCE - bh, box[3] - bh))
    targets = sorted({(x, y) for x in xs for y in ys if wl <= x <= wr - bw and wt_ <= y <= wb - bh},
                     key=lambda q: (((q[0] != bx or q[1] != by),
                                     (q[0] - bx) ** 2 + (q[1] - by) ** 2), q))
    cache, options = {}, []
    for tx, ty in targets:
        target = (tx, ty, tx + bw, ty + bh)
        delta = _nearest_stroke(box, area, target)
        if delta is None:
            continue
        moved = (tx, ty) != (bx, by)
        shifted = [(px + delta[0], py + delta[1]) for px, py in points]
        roots = cache.get(delta)
        if roots is None:
            roots = {root_at(px, py) for px, py in shifted}
            cache[delta] = roots
        if roots - {hwnd, bar_hwnd}:
            continue
        if not moved and roots != {hwnd}:
            continue
        cost = (moved, delta[0] ** 2 + delta[1] ** 2, (tx - bx) ** 2 + (ty - by) ** 2, target)
        options.append((cost, shifted, original, target, moved))
    if not options:
        return None
    _, shifted, original, target, moved = min(options, key=lambda q: q[0])
    shift = None
    if moved:
        shift = {'hwnd': int(bar_hwnd), 'from': list(original), 'to': list(target)}
    return shifted, shift


def plan(action, size):
    from actions import screen_size as current_screen_size
    if tuple(int(v) for v in size) != tuple(int(v) for v in current_screen_size()):
        # Never convert normalized pixels with a different DPI scale from the
        # one execution will use: 1536-wide planning on a 1920-wide input space
        # pushes a clear stroke onto the bar.
        raise Obstructed('屏幕像素尺度发生变化，未落笔；请松开缩放后重试。')
    hwnd, area = _canvas(size)
    shape = [(action['x'], action['y']), *action['points']]
    pixels = [norm_to_px(x, y, size) for x, y in shape]
    action.pop('_bar_shift', None)
    action.pop('_bar_shift_active', None)
    shift = None
    try:
        placed = _place(pixels, area, bar_rect(), hwnd)
    except Obstructed as original_error:
        fallback = _plan_with_bar_shift(pixels, area, hwnd)
        if fallback is None:
            raise original_error
        placed, shift = fallback
    # Retain sub-normalized-unit precision (integer 0..1000 would round by
    # multiple physical pixels on wide screens).
    coords = [[round(x * 1000 / (size[0]-1), 5), round(y * 1000 / (size[1]-1), 5)] for x, y in placed]
    action.update(x=coords[0][0], y=coords[0][1], points=coords[1:], x2=coords[-1][0], y2=coords[-1][1],
                  _canvas_hwnd=int(hwnd))
    if shift:
        action['_bar_shift'] = shift


def _move_bar_for_stroke(action, x, y, points):
    """Relay a planned temporary move at hover time, without activating the bar."""
    info = action.get('_bar_shift')
    if not info:
        return
    hwnd = int(info['hwnd'])
    original = tuple(int(v) for v in info['from'])
    target = tuple(int(v) for v in info['to'])
    if not _u.IsWindow(hwnd) or not _u.IsWindowVisible(hwnd) or _u.IsIconic(hwnd):
        raise Obstructed('语音浮窗已隐藏或关闭，未落笔。')
    current = _rect_of(hwnd)
    if current != original:
        raise Obstructed('语音浮窗在绘制前已移动，未落笔。')
    work = _work_area_for_drawing()
    if (not work or target[2] <= target[0] or target[3] <= target[1]
            or work[0] > target[0] or work[1] > target[1]
            or work[2] < target[2] or work[3] < target[3]
            or _overlaps(_bounds([(x, y), *points]), target)):
        raise Obstructed('无法确认语音浮窗的临时停靠位置，未落笔。')
    if _bar_window() != (hwnd, original):
        raise Obstructed('无法重新确认语音浮窗身份或位置，未落笔。')
    if not _u.SetWindowPos(hwnd, 0, target[0], target[1], 0, 0, _MOVE_FLAGS):
        raise Obstructed('无法临时移开语音浮窗，未落笔。')
    action['_bar_shift_active'] = True
    if _rect_of(hwnd) != target:
        restored, message = restore_bar(action)
        raise Obstructed(('语音浮窗未按预期移开，已恢复原位置，未落笔。' if restored else
                          '语音浮窗未按预期移开，且' + (message or '未能确认恢复原位置') + ' 未落笔。'))


def restore_bar(action):
    """Restore only the window we parked, and only if nobody has moved it since."""
    if not action.get('_bar_shift_active'):
        return True, ''
    info = action.get('_bar_shift') or {}
    try:
        hwnd = int(info['hwnd'])
        original = tuple(int(v) for v in info['from'])
        target = tuple(int(v) for v in info['to'])
    except (KeyError, TypeError, ValueError):
        return False, '语音浮窗临时位置记录无效，请手动检查浮窗位置。'
    if not _u.IsWindow(hwnd):
        action.pop('_bar_shift_active', None)
        return True, ''
    for attempt in range(2):
        current = _rect_of(hwnd)
        if current is None:
            return False, '无法读取语音浮窗位置以确认恢复，请手动检查浮窗位置。'
        if current != target:
            action.pop('_bar_shift_active', None)
            return True, ''  # someone moved it themselves: never clobber their position
        if _bar_window() != (hwnd, target):
            return False, '无法重新确认原语音浮窗，未移动窗口。'
        if _u.SetWindowPos(hwnd, 0, original[0], original[1], 0, 0, _MOVE_FLAGS) and _rect_of(hwnd) == original:
            action.pop('_bar_shift_active', None)
            return True, ''
        if attempt == 0:
            time.sleep(0.04)
    # Keep the flag: a later explicit retry (or the caller's safety report) must
    # know the bar was parked by us and still needs checking, not assume success.
    return False, '语音浮窗已结束绘制，但未能确认恢复原位；请手动检查浮窗位置。'


def check_before_press(action, x, y, points):
    """Never act on an overlay that appeared between planning and mouse-down."""
    _move_bar_for_stroke(action, x, y, points)
    hwnd = action.get('_canvas_hwnd')
    bar = bar_rect()
    if hwnd:
        path = [(x, y), *points]
        if _overlaps(_bounds(path), bar, margin=0) or any(root_at(*pt) != hwnd for pt in path):
            raise Obstructed('画布已移动或被遮挡，请确认画布后再试。')
    elif bar and _overlaps((x, y, x, y), bar, margin=0):
        raise Obstructed('拖拽起点被语音浮窗遮挡，请先移开浮窗。')


if sys.platform != "win32":
    # macOS/其他平台没有 Win32 客户区/工作区/浮窗停放 API：整条画布守卫直接跳过，
    # 不阻断拖拽动作，也绝不执行依赖 user32 的逻辑。同时禁止直接调用依赖 Win32
    # 句柄/进程的 helper（防止上层误调用时触发 NoneType 崩溃）。
    def root_at(x, y):  # noqa: D103
        return 0

    def bar_rect():  # noqa: D103
        return None

    def _unsupported(name):  # noqa: D103
        def _fn(*_a, **_k):
            raise Obstructed(f"当前平台不支持 {name}（仅 Windows 提供 Win32 画布守卫）。")
        return _fn

    _rect_of = _unsupported("_rect_of")
    _process_exe = _unsupported("_process_exe")

    def plan(action, size):  # noqa: D103
        from actions import screen_size as current_screen_size
        # 保留尺度检查（纯 Python，不依赖 Win32），其余停放逻辑因缺少 user32 跳过。
        if tuple(int(v) for v in size) != tuple(int(v) for v in current_screen_size()):
            raise Obstructed("屏幕像素尺度发生变化，未落笔；请松开缩放后重试。")
        action.pop("_bar_shift", None)
        action.pop("_bar_shift_active", None)
        return action

    def check_before_press(action, x, y, points):  # noqa: D103
        return None

    def restore_bar(action):  # noqa: D103
        return True, ""
