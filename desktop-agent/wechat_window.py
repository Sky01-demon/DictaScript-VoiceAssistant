"""One local window command for an already bound WeChat main window."""
from __future__ import annotations

import ctypes as C
import ntpath
import re
import time
from ctypes import wintypes as W
from typing import Callable

import host_window
import wechat_session as wx
import window_pointer as wp


_POLITE = re.compile(r'^(?:在这(?:个图|张图|个界面)中)?(?:[你您]好[!！。]?|请你?|麻烦你?|你|帮我|帮忙|给我|替我|现在|直接|先|嗯|呃|那){0,7}')
_WINDOW = r'(?:(?:当前|现在)的?)?(?:这个)?主?窗口'
_APP = r'(?:我的?|这个|当前的?)?(?:电脑版|腾讯)?(?:微信|wechat|weixin)(?:电脑版|客户端)?(?:的?(?:这个)?主?窗口|的?界面)?'
_OP = (r'放大|最大化|全屏(?:显示)?|(?:调整?|放大?|切换|设置?|变)(?:到|至|为|成)(?:全屏(?:显示)?|最大化?)|'
       r'还原(?:到?原来的?大小)?|恢复(?:到?原来的?|正常)大小|缩小|最小化')
_VERB_FIRST = re.compile(rf'(?P<verb>{_OP})(?:一下|下)?(?P<obj>{_APP}|{_WINDOW})', re.I)
_OBJECT_FIRST = re.compile(rf'[把将让]?(?P<obj>{_APP}|{_WINDOW})(?:给我|帮我|给|直接)?(?P<verb>{_OP})', re.I)


def mentions_resize(text: str) -> bool:
    """Fallback guard, never an authorization to alter the active window."""
    return bool('窗口' in text and re.search(r'微信|卫信|wechat|weixin', text, re.I)
                and re.search(r'最[大小]|[放缩拉变调][大小]|[大小]一?点|全屏|还原|缩放', text))


def close_request(text):
    """Only explicitly closing the main window; not exiting or logging out."""
    if not isinstance(text, str) or len(text) > 64 or not text.isprintable():
        return False
    s = re.sub(r'[ ,，]+', '', text).rstrip('。.!！')
    return bool(re.fullmatch(r'(?:请你?|你|帮我|现在|给我|麻烦你?){0,5}'
                             r'(?:(?:关掉|关闭)微信主?窗口|(?:把|将)?微信主?窗口(?:关掉|关闭))(?:吧)?', s))


def parse_command(text: str, *, wechat_active: bool = False) -> dict | None:
    """Match a whole direct request, not a fragment of dictation or a chat name."""
    if not isinstance(text, str) or not text or len(text) > 100 or not text.isprintable():
        return None
    s = re.sub(r'[ ,，]+', '', text).rstrip('。.!！')
    s = _POLITE.sub('', s)
    s = re.sub(r'(?:一下|下)?[吧啊呀啦]?(?:谢谢你?)?$', '', s)
    # Speech restarts only next to a complete, named window command. Never
    # replace a homophone in dictated text or in a contact name.
    s = re.sub(r'^把我呃?(?=(?:放大|最大化|还原|最小化)(?:这个)?微信窗口$)', '', s)
    s = re.sub(r'^(放大|最大化|还原|最小化)卫信窗口$', r'\1微信窗口', s)
    tail = re.fullmatch(r'(?:把我)?把这个呃?窗口(放到最大|调到最大|最大化|放到全屏)吧?微信', s)
    if tail:
        s = '微信窗口' + tail[1]
    cmd = _VERB_FIRST.fullmatch(s) or _OBJECT_FIRST.fullmatch(s)
    if cmd:
        if not wechat_active and re.fullmatch(_WINDOW, cmd['obj']):
            return None
        verb = cmd['verb']
    elif wechat_active and s in ('最大化', '最小化', '全屏', '全屏显示'):
        verb = s  # Bare 放大、缩小、还原 can refer to content or an edit.
    else:
        return None
    if verb == '最小化':
        operation = 'minimize'
    elif verb.startswith(('还原', '恢复', '缩小')):
        operation = 'restore'
    else:
        operation = 'maximize'
    return {'action': 'wechat_window', 'operation': operation}


_WM_SYSCOMMAND = 0x0112
_COMMAND = {'maximize': 0xF030, 'restore': 0xF120, 'minimize': 0xF020}
_LABEL = {'maximize': '最大化', 'restore': '还原为普通窗口', 'minimize': '最小化'}


class _Monitor(C.Structure):
    _fields_ = [('size', W.DWORD), ('screen', W.RECT), ('work', W.RECT), ('flags', W.DWORD)]


def _window_api():
    # Keep our extra declarations private; wp._native owns the identity and
    # pointer-width SendMessageTimeoutW prototypes shared by the adapters.
    u = C.WinDLL('user32', use_last_error=True)
    u.IsZoomed.argtypes = [W.HWND]
    u.IsZoomed.restype = W.BOOL
    u.GetWindowRect.argtypes = [W.HWND, C.POINTER(W.RECT)]
    u.GetWindowRect.restype = W.BOOL
    u.MonitorFromWindow.argtypes = [W.HWND, W.DWORD]
    u.MonitorFromWindow.restype = W.HMONITOR
    u.GetMonitorInfoW.argtypes = [W.HMONITOR, C.POINTER(_Monitor)]
    u.GetMonitorInfoW.restype = W.BOOL
    return u


def _fills_work_area(api, hwnd):
    # Some frameless clients size themselves without setting WS_MAXIMIZE.
    # Require all four edges on the actual monitor, not a size percentage.
    rc, info = W.RECT(), _Monitor()
    info.size = C.sizeof(info)
    monitor = api.MonitorFromWindow(hwnd, 0)  # MONITOR_DEFAULTTONULL
    if (not monitor or not api.GetMonitorInfoW(monitor, C.byref(info))
            or info.work.right <= info.work.left or info.work.bottom <= info.work.top
            or not api.GetWindowRect(hwnd, C.byref(rc)) or rc.right <= rc.left or rc.bottom <= rc.top):
        raise wx._Fail('WINDOW_LAYOUT', '无法核对微信窗口所在屏幕及大小，已停止。')
    work = info.work
    return (rc.left, rc.top, rc.right, rc.bottom) == (work.left, work.top, work.right, work.bottom)


def _real_handle(h):
    # No broadcast, HWND_TOP/BOTTOM, negative pseudo-handles or pointer wrap.
    return (type(h) is int and 1 < h < C.c_size_t(-3).value
            and h not in (0xFFFF, 0xFFFFFFFD, 0xFFFFFFFE, 0xFFFFFFFF))


def _focus(u, target):
    try:
        fg = u.GetForegroundWindow()
        if not _real_handle(fg) or not u.IsWindow(fg) or not u.IsWindow(target.hwnd):
            raise ValueError
        if fg == target.hwnd or host_window.is_bar(fg, wp._window_ids(u, fg)[0]):
            active, child = wp._focus(u)
            if active != fg or (fg != target.hwnd and wp.work_hwnd() != target.hwnd
                                and not (wp._assistant_foreground() and wp.wechat_work_hwnd() == target.hwnd)):
                raise ValueError
        else:
            # A verified desktop/taskbar may have no keyboard focus. The
            # shell resolver stops at the first visible app, never searches
            # for WeChat. Repeat the GUI check after resolving the work HWND.
            if wp.wechat_work_hwnd() != target.hwnd:
                raise ValueError
            gui = wp._Gui()
            gui.size = C.sizeof(gui)
            if (not u.GetGUIThreadInfo(0, C.byref(gui)) or gui.active != fg or gui.capture
                    or gui.menu or gui.move or gui.flags & 0x1E):
                raise ValueError
            child = gui.focus
        if child and (not _real_handle(child) or not u.IsWindow(child) or u.GetAncestor(child, 2) != fg):
            raise ValueError
        if u.GetForegroundWindow() != fg:
            raise ValueError
        return fg, child
    except Exception:
        raise wx._Fail('WINDOW_FOCUS', '前台焦点不稳定，请保持微信主窗口可用。') from None


def _state(native, api, target, focus, *, before=False, minimizing=False):
    u, k, dwm = native
    h = target.hwnd
    cloak = W.DWORD()
    if (not u.IsWindowVisible(h) or not u.IsWindowEnabled(h) or u.IsHungAppWindow(h)
            or u.GetWindow(h, 4) or dwm.DwmGetWindowAttribute(h, 14, C.byref(cloak), C.sizeof(cloak))
            or cloak.value):
        raise wx._Fail('WINDOW_CHANGED', '微信主窗口不可用或已被替换，已停止。')
    if u.IsIconic(h):
        state = 'minimize'
    elif api.IsZoomed(h) or _fills_work_area(api, h):
        state = 'maximize'
    else:
        state = 'restore'
    if before and state != 'minimize':
        pt, rc = W.POINT(), W.RECT()
        if (not u.ClientToScreen(h, C.byref(pt)) or not u.GetClientRect(h, C.byref(rc))
                or (pt.x, pt.y, rc.right, rc.bottom) != target.rect or u.GetDpiForWindow(h) != target.dpi):
            raise wx._Fail('WINDOW_CHANGED', '微信窗口的位置、大小或缩放已改变，已停止。')
    # Recheck identity *after* reading state. Geometry is expected to change;
    # the owning thread, process lifetime, class and root HWND must not.
    identity = wp._identity(u, k, h)
    if identity != (target.pid, h, target.thread, target.created, ntpath.basename(target.path).casefold(),
                    ((h, target.cls, 0),)):
        raise wx._Fail('WINDOW_CHANGED', '微信窗口身份已改变，已停止。')
    # Minimizing naturally releases the foreground / changes the work window.
    if not (minimizing and state == 'minimize') and _focus(u, target) != focus:
        raise wx._Fail('WINDOW_FOCUS', '前台焦点已改变，已停止。')
    return state


def run(action: dict, target: wx.Target, stop: Callable[[], bool]) -> dict:
    """Dispatch at most one bounded system command. Never activate or retarget."""
    result = dict(ok=False, verified=False, attempted=False, method='wechat_window')

    def check_stop():
        if stop():
            raise InterruptedError

    try:
        if (not isinstance(action, dict) or set(action) != {'action', 'operation'}
                or action['action'] != 'wechat_window' or not isinstance(action['operation'], str)
                or action['operation'] not in _COMMAND or not callable(stop)):
            raise wx._Fail('WINDOW_ARGUMENT', '仅支持一次微信窗口最大化、还原或最小化。')
        check_stop()
        if not isinstance(target, wx.Target) or not _real_handle(target.hwnd):
            raise wx._Fail('WINDOW_TARGET', '请先将微信主窗口放在前台。')
        op = action['operation']
        if not wp._BUSY.acquire(blocking=False):
            raise wx._Fail('WINDOW_BUSY', '已有窗口操作正在执行，未重复调整。')
        try:
            native, api = wp._native(), _window_api()
            u = native[0]
            focus = _focus(u, target)
            valid = wx._valid(target)
            check_stop()
            if not valid:
                raise wx._Fail('WINDOW_CHANGED', '微信主窗口已变化或无法核验，未调整。')
            initial = _state(native, api, target, focus, before=True)
            # The callback may itself take time. Last check the original window
            # after it returns and never dispatch if a transition has started.
            check_stop()
            if _state(native, api, target, focus, before=True) != initial:
                raise wx._Fail('WINDOW_CHANGED', '微信窗口状态正在变化，未重复调整。')
            if initial == op:
                result.update(ok=True, verified=True, detail=f'微信已{_LABEL[op]}，无需重复调整。')
                return result
            if initial == 'minimize':
                raise wx._Fail('WINDOW_CHANGED', '微信主窗口已最小化，未切换前台。')
            result['attempted'] = True
            # SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT. A zero
            # LRESULT is normal; neither it nor delivery proves the outcome.
            sent = u.SendMessageTimeoutW(target.hwnd, _WM_SYSCOMMAND, _COMMAND[op], 0,
                                         0x23, 250, C.byref(C.c_size_t()))
            check_stop()
            if not sent:
                raise wx._Fail('WINDOW_SEND', '微信未响应或拒绝了窗口操作，结果不确定，未重试。')
            for sample in range(12):
                if sample:
                    time.sleep(.03)
                    check_stop()
                state = _state(native, api, target, focus, minimizing=op == 'minimize')
                check_stop()
                if state == op:
                    result.update(ok=True, verified=True, detail=f'微信已{_LABEL[op]}，已核对窗口状态。')
                    return result
                if state != initial:
                    break
            raise wx._Fail('WINDOW_UNVERIFIED', f'未能确认微信已{_LABEL[op]}，未重复操作。')
        finally:
            wp._BUSY.release()
    except InterruptedError:
        result.update(cancelled=True, error_code='E_CANCELLED', detail='已停止调整微信窗口。')
    except wx._Fail as exc:
        result.update(error_code=exc.code, detail=str(exc))
    except Exception:
        result.update(error_code='E_WECHAT_WINDOW_UNAVAILABLE', detail='无法安全核验微信窗口，已停止且不会重试。')
    return result
