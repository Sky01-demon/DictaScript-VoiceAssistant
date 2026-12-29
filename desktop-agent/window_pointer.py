"""Bound, client-only Win32 gestures. No desktop access at import time.

Binding is also used to guard UIA actions. A binding is NOT permission to send
window messages: that smaller allowlist is checked in dispatch(). A successful
send says nothing about what the application did with the message.
"""
from __future__ import annotations

import ctypes as C
import ntpath
import threading
import time
from ctypes import wintypes as W
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache
from typing import Callable

import host_window


_WM_MOVE, _WM_DOWN, _WM_UP = 0x0200, 0x0201, 0x0202
_WM_WHEEL, _WM_HWHEEL = 0x020A, 0x020E
_WHEELS = {'up': (_WM_WHEEL, 120), 'down': (_WM_WHEEL, -120),
           'right': (_WM_HWHEEL, 120), 'left': (_WM_HWHEEL, -120)}
_BUSY = threading.Lock()
_SHELL_CLASSES = {
    'progman', 'workerw', 'shell_traywnd', 'shell_secondarytraywnd', 'shelldll_defview',
    'traynotifywnd', 'notifyiconoverflowwindow', 'start', 'dv2controlhost', 'tooltips_class32',
    'applicationframewindow', 'windows.ui.core.corewindow', 'windows.ui.input.inputsite.windowclass',
    'xamlexplorerhostislandwindow', 'desktopwindowxamlsource', 'toastwnd', '#32768', '#32769',
    '#32770', '#32771', '#32772', 'sysshadow', 'tasklistthumbnailwnd', 'ime', 'msctfime ui',
}
_EXCLUDED_IMAGES = {
    'dictascript.exe', 'dictascript-cli.exe', 'dictascript 语音助手.exe', 'dictascript-voice-cli.exe',
    'free-rpa-next.exe', 'free-rpa-next-debug.exe', 'free-rpa-voice-assistant.exe',
    'free-rpa-voice-cli.exe', 'msedgewebview2.exe', 'explorer.exe', 'applicationframehost.exe',
    'shellexperiencehost.exe', 'startmenuexperiencehost.exe', 'shellhost.exe', 'sihost.exe',
    'searchhost.exe', 'searchapp.exe', 'textinputhost.exe', 'lockapp.exe', 'logonui.exe',
    'consent.exe', 'credentialuibroker.exe', 'winlogon.exe', 'dwm.exe', 'systemsettings.exe',
}
_EDIT = {'edit', 'richedit', 'richedit20a', 'richedit20w', 'richedit50w', 'richeditd2dpt'}
_WECHAT = {'wechat.exe', 'weixin.exe'}
_SCENE = threading.local()


class _Reason(Enum):
    # Only these literals may leave a failed scene probe. Never store a window,
    # process, exception (including its traceback), title or other user data.
    UNKNOWN = '暂时无法核对工作窗口，请将目标窗口放到前台后重试。'
    NO_FOREGROUND = '暂时没有前台窗口，请先切回要操作的应用。'
    FOCUS = '前台焦点不稳定、菜单已打开或正在捕获鼠标，已停止。'
    ASSISTANT = '当前是助手窗口，无法确认紧邻的工作窗口，请将目标应用切到前台。'
    CHANGED = '核对期间前台或工作窗口已切换，请重新指定。'
    ACCESS = '没有权限核对目标窗口或进程，请检查应用的运行权限。'
    IDENTITY = '无法确认目标窗口的进程身份，请切回原应用后重试。'
    SYSTEM = '系统界面、桌面、菜单和助手窗口不支持通用视觉点击。'
    HIDDEN = '工作窗口已隐藏、最小化或不在当前桌面，请先恢复显示。'
    VISIBILITY = '无法确认工作窗口在当前桌面可见，已停止操作。'
    OWNED = '当前是附属窗口或弹窗，请先关闭弹窗并切回主窗口。'
    HUNG = '工作窗口暂时无响应，请等应用恢复后重试。'
    DISABLED = '目标窗口已禁用，请先处理阻止操作的对话框。'
    STYLE = '当前窗口样式不支持通用视觉点击，请切回普通工作窗口。'
    SENSITIVE = '独立指针不操作密码输入框。'
    WECHAT = '微信自绘窗口不支持通用视觉点击，请用微信专用指令。'
    DPI = '无法核对窗口缩放和物理像素坐标，已停止操作。'
    RECT = '无法核对工作窗口客户区的位置或大小，请先恢复窗口。'


class _Problem(RuntimeError):
    def __init__(self, message, code='E_WINDOW_TARGET'):
        self.reason = message if isinstance(message, _Reason) else _Reason.UNKNOWN
        super().__init__(message.value if isinstance(message, _Reason) else message)
        self.code = code


class _Stopped(Exception):
    pass


class _Gui(C.Structure):
    _fields_ = [('size', W.DWORD), ('flags', W.DWORD), ('active', W.HWND), ('focus', W.HWND),
                ('capture', W.HWND), ('menu', W.HWND), ('move', W.HWND), ('caret', W.HWND),
                ('rect', W.RECT)]


@dataclass(frozen=True)
class Token:
    hwnd: int
    pid: int
    root: int
    tid: int
    created: int
    image: str
    path: tuple  # leaf to root: (HWND, class, control id)
    geometry: tuple  # client origin, size, DPI and styles per element
    start: tuple[int, int]
    kind: str


@lru_cache(maxsize=1)
def _native():
    """Private DLL objects: don't modify other modules' ctypes declarations."""
    u = C.WinDLL('user32', use_last_error=True)
    k = C.WinDLL('kernel32', use_last_error=True)
    d = C.WinDLL('dwmapi', use_last_error=True)

    def proto(fn, result, *args):
        fn.restype, fn.argtypes = result, args

    for fn in (u.IsWindow, u.IsWindowVisible, u.IsWindowEnabled, u.IsIconic, u.IsHungAppWindow):
        proto(fn, W.BOOL, W.HWND)
    proto(u.GetForegroundWindow, W.HWND)
    proto(u.GetShellWindow, W.HWND)
    proto(u.GetGUIThreadInfo, W.BOOL, W.DWORD, C.POINTER(_Gui))
    proto(u.GetWindowThreadProcessId, W.DWORD, W.HWND, C.POINTER(W.DWORD))
    proto(u.GetAncestor, W.HWND, W.HWND, W.UINT)
    proto(u.GetWindow, W.HWND, W.HWND, W.UINT)
    proto(u.GetClassNameW, C.c_int, W.HWND, W.LPWSTR, C.c_int)
    proto(u.GetWindowLongW, W.LONG, W.HWND, C.c_int)
    proto(u.GetDlgCtrlID, C.c_int, W.HWND)
    proto(u.GetDpiForWindow, W.UINT, W.HWND)
    proto(u.GetThreadDpiAwarenessContext, W.HANDLE)
    proto(u.GetWindowDpiAwarenessContext, W.HANDLE, W.HWND)
    proto(u.GetAwarenessFromDpiAwarenessContext, C.c_int, W.HANDLE)
    proto(u.WindowFromPhysicalPoint, W.HWND, W.POINT)
    proto(u.MonitorFromPoint, W.HANDLE, W.POINT, W.DWORD)
    proto(u.ChildWindowFromPointEx, W.HWND, W.HWND, W.POINT, W.UINT)
    proto(u.GetClientRect, W.BOOL, W.HWND, C.POINTER(W.RECT))
    proto(u.ClientToScreen, W.BOOL, W.HWND, C.POINTER(W.POINT))
    proto(u.ScreenToClient, W.BOOL, W.HWND, C.POINTER(W.POINT))
    proto(u.SendMessageTimeoutW, C.c_ssize_t, W.HWND, W.UINT, C.c_size_t, C.c_ssize_t,
          W.UINT, W.UINT, C.POINTER(C.c_size_t))
    proto(d.DwmGetWindowAttribute, W.LONG, W.HWND, W.DWORD, C.c_void_p, W.DWORD)
    proto(k.OpenProcess, W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
    proto(k.GetProcessTimes, W.BOOL, W.HANDLE, *([C.POINTER(W.FILETIME)] * 4))
    proto(k.QueryFullProcessImageNameW, W.BOOL, W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD))
    proto(k.CloseHandle, W.BOOL, W.HANDLE)
    return u, k, d


def _process(k, pid):
    handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION only
    if not handle:
        raise _Problem(_Reason.ACCESS)
    try:
        name = C.create_unicode_buffer(1024)
        size = W.DWORD(len(name))
        times = [W.FILETIME() for _ in range(4)]
        if (not k.GetProcessTimes(handle, *(C.byref(t) for t in times))
                or not k.QueryFullProcessImageNameW(handle, 0, name, C.byref(size))
                or not 0 < size.value < len(name)):
            raise _Problem(_Reason.ACCESS if C.get_last_error() == 5 else _Reason.IDENTITY)
        created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        image = ntpath.basename(name.value).casefold()
        if not created or not image:
            raise _Problem(_Reason.IDENTITY)
        if image in _EXCLUDED_IMAGES:
            raise _Problem(_Reason.SYSTEM)
        return created, image
    finally:
        k.CloseHandle(handle)


def _window_ids(u, hwnd):
    pid = W.DWORD()
    tid = u.GetWindowThreadProcessId(hwnd, C.byref(pid))
    if not tid or not pid.value:
        raise _Problem(_Reason.IDENTITY)
    return pid.value, tid


def _class_name(u, hwnd):
    cls = C.create_unicode_buffer(256)
    if not 0 < u.GetClassNameW(hwnd, cls, len(cls)) < len(cls) - 1:
        raise _Problem(_Reason.IDENTITY)
    return cls.value.casefold()


def _identity(u, k, hwnd):
    """Retain identity separately: UP must not retarget even after occlusion."""
    root = u.GetAncestor(hwnd, 2)  # GA_ROOT
    pid, tid = _window_ids(u, hwnd)
    if not root or host_window.is_self(pid, hwnd) or host_window.is_self(pid, root):
        raise _Problem(_Reason.IDENTITY if not root else _Reason.ASSISTANT)
    created, image = _process(k, pid)
    chain, node = [], hwnd
    for _ in range(24):
        if not node or not u.IsWindow(node) or _window_ids(u, node) != (pid, tid):
            raise _Problem(_Reason.IDENTITY)
        name = _class_name(u, node)
        if name in _SHELL_CLASSES or name.startswith(('windows.ui.', 'microsoft.ui.', 'xaml')):
            raise _Problem(_Reason.SYSTEM)
        chain.append((node, name, u.GetDlgCtrlID(node) if node != root else 0))
        if node == root:
            return pid, root, tid, created, image, tuple(chain)
        node = u.GetAncestor(node, 1)  # GA_PARENT (never follow an owner)
    raise _Problem('客户区层级过深，无法安全绑定。')


def _style(u, hwnd, index):
    C.set_last_error(0)
    value = u.GetWindowLongW(hwnd, index)
    if not value and C.get_last_error():
        raise _Problem(_Reason.ACCESS if C.get_last_error() == 5 else _Reason.STYLE)
    return value & 0xFFFFFFFF


def _hidden(u, d, hwnd):
    if not u.IsWindow(hwnd):
        raise _Problem(_Reason.IDENTITY)
    if not u.IsWindowVisible(hwnd) or u.IsIconic(hwnd):
        return True
    cloak = W.DWORD()
    status = d.DwmGetWindowAttribute(hwnd, 14, C.byref(cloak), C.sizeof(cloak))  # DWMWA_CLOAKED
    if status:
        raise _Problem(_Reason.ACCESS if status & 0xffffffff == 0x80070005 else _Reason.VISIBILITY)
    return bool(cloak.value)


def _check_root(u, d, hwnd):
    if _hidden(u, d, hwnd):
        raise _Problem(_Reason.HIDDEN)
    if u.GetWindow(hwnd, 4):  # GW_OWNER: never follow a popup to its owner
        raise _Problem(_Reason.OWNED)
    if u.IsHungAppWindow(hwnd):
        raise _Problem(_Reason.HUNG)
    if not u.IsWindowEnabled(hwnd):
        raise _Problem(_Reason.DISABLED)


def _geometry(u, d, root, path):
    _check_root(u, d, root)
    if u.GetAwarenessFromDpiAwarenessContext(u.GetThreadDpiAwarenessContext()) != 2:
        raise _Problem(_Reason.DPI)
    result = []
    for hwnd, cls, _ in path:
        style, ex = _style(u, hwnd, -16), _style(u, hwnd, -20)
        # POPUP / DISABLED; TOPMOST / TRANSPARENT / TOOLWINDOW / LAYERED /
        # LAYOUTRTL (mirrored coords) / NOACTIVATE. Never click through a child.
        if not u.IsWindowVisible(hwnd):
            raise _Problem(_Reason.HIDDEN)
        if not u.IsWindowEnabled(hwnd) or style & 0x08000000:
            raise _Problem(_Reason.DISABLED)
        bad_ex = 0x084800A8
        if hwnd != root:
            # Chromium render children (Chrome_RenderWidgetHostHWND) carry
            # WS_EX_TRANSPARENT for paint ordering only; without
            # WS_EX_LAYERED they are not click-through and receive real mouse
            # input. Rejecting 0x20 on children made every browser click fail
            # the independent-pointer style check.
            bad_ex &= ~0x20
        if style & 0x80000000 or ex & bad_ex or bool(style & 0x40000000) != (hwnd != root):
            raise _Problem(_Reason.STYLE)
        if (cls in _EDIT or cls.startswith(('richedit', 'windowsforms10.edit'))) and style & 0x20:
            raise _Problem(_Reason.SENSITIVE)
        origin, rc = W.POINT(), W.RECT()
        dpi = u.GetDpiForWindow(hwnd)
        if not dpi:
            raise _Problem(_Reason.DPI)
        if (not u.ClientToScreen(hwnd, C.byref(origin)) or not u.GetClientRect(hwnd, C.byref(rc))
                or rc.left or rc.top or rc.right <= 0 or rc.bottom <= 0):
            raise _Problem(_Reason.RECT)
        result.append((origin.x, origin.y, rc.right, rc.bottom, dpi, style, ex))
    return tuple(result)


def _point(x, y):
    if not all(type(n) is int and -32768 <= n <= 32767 for n in (x, y)):
        raise _Problem('独立指针坐标超出可安全表示的像素范围。')
    return W.POINT(x, y)


def _check_point(u, token, x, y):
    pt = _point(x, y)
    if not u.MonitorFromPoint(pt, 0) or u.WindowFromPhysicalPoint(pt) != token.hwnd:
        raise _Problem('目标点已被遮挡、离开屏幕或不再属于原窗口。')
    child = token.hwnd
    for (node, _, _), (ox, oy, width, height, *_) in zip(token.path, token.geometry):
        local = W.POINT(x, y)
        # CWP_SKIPINVISIBLE only: WindowFromPhysicalPoint alone can skip a
        # disabled child or a transparent static control and hit its parent.
        if (not u.ScreenToClient(node, C.byref(local)) or (local.x, local.y) != (x - ox, y - oy)
                or not (0 <= local.x < width and 0 <= local.y < height)
                or u.ChildWindowFromPointEx(node, local, 1) != child):
            raise _Problem('坐标不在原客户区内，或被其他控件遮挡。')
        child = node
    ox, oy = token.geometry[0][:2]
    _point(x - ox, y - oy)
    return x - ox, y - oy


def _same(u, k, token):
    if _identity(u, k, token.hwnd) != (token.pid, token.root, token.tid, token.created, token.image, token.path):
        raise _Problem('原窗口已关闭、替换或身份发生变化。')


_ENTRY_BAR = None


def remember_entry_bar(hwnd):
    """Register only the actual WinForms host or the pinned Rust window."""
    global _ENTRY_BAR
    _ENTRY_BAR = None
    if type(hwnd) is not int or hwnd <= 1:
        return False
    try:
        u, _, _ = _native()
        pid, tid = _window_ids(u, hwnd)
        cls = _class_name(u, hwnd)
        if (not host_window.is_bar(hwnd, pid)
                or (not host_window.bound() and not cls.startswith('windowsforms10.window'))
                or u.GetAncestor(hwnd, 2) != hwnd or u.GetWindow(hwnd, 4)):
            return False
        _ENTRY_BAR = (hwnd, pid, tid, cls)
        return True
    except Exception:
        return False


def entry_bar_active(hwnd):
    bar = _ENTRY_BAR
    return bool(bar and bar[0] == hwnd and host_window.is_bar(hwnd, bar[1]))


def entry_focus(u,d,hwnd):
    bar = _ENTRY_BAR
    return _entry_focus(u,d,bar) if bar and bar[0]==hwnd else _focus(u)


def _entry_focus(u, d, bar):
    """WebView2 may release keyboard focus between submit and the next paint.

    Only the cached bar, not a generic topmost/tool window, can use this path.
    The active root must remain stable even while the focus child is null.
    """
    hwnd, pid, tid, cls = bar
    _check_root(u, d, hwnd)
    if (bar != _ENTRY_BAR or u.GetForegroundWindow() != hwnd or u.GetAncestor(hwnd, 2) != hwnd
            or _window_ids(u, hwnd) != (pid, tid) or not host_window.is_bar(hwnd, pid)
            or _class_name(u, hwnd) != cls
            or _style(u, hwnd, -20) & 0x08000020 or _style(u, hwnd, -16) & 0x48000000):
        raise _Problem(_Reason.CHANGED)
    gui = _Gui(); gui.size = C.sizeof(gui)
    if (not u.GetGUIThreadInfo(0, C.byref(gui)) or gui.active != hwnd or gui.capture or gui.menu
            or gui.move or gui.flags & 0x1E or (gui.focus and u.GetAncestor(gui.focus, 2) != hwnd)):
        raise _Problem(_Reason.FOCUS)
    return hwnd, gui.focus


def entry_work_hwnd():
    """Resolve only the first visible work window behind the registered voice bar.

    Never walk past another program to find WeChat. Identity, layout and actual
    button ownership are checked separately by the entry-only adapter.
    """
    bar = _ENTRY_BAR
    if not bar:
        return 0
    u, _, d = _native()
    before = _entry_focus(u,d,bar)
    def first():
        current = bar[0]
        seen = {current}
        for _ in range(64):
            current = u.GetWindow(current,2)
            if not current or current in seen:
                break
            seen.add(current)
            if _hidden(u,d,current):
                continue
            pid, tid = _window_ids(u,current)
            cls = _class_name(u,current)
            if host_window.is_self(pid, current):
                # Our non-activating caption/edge is not a second work window.
                if cls not in _SHELL_CLASSES and _style(u,current,-20) & 0x08000000:
                    continue
                raise _Problem(_Reason.OWNED)
            if _shell_island(u, pid, cls):
                continue
            if cls in ('shell_traywnd','shell_secondarytraywnd','workerw','progman'):
                shell = u.GetShellWindow()
                if shell and _window_ids(u,shell)[0] == pid:
                    continue
                raise _Problem(_Reason.SYSTEM)
            if cls in ('tooltips_class32','sysshadow') and _style(u,current,-20) & 0x08000000:
                continue
            _check_root(u,d,current)
            return int(current),pid,tid
        raise _Problem(_Reason.ASSISTANT)
    selected = first()
    if first()!=selected or _entry_focus(u,d,bar)!=before:
        raise _Problem(_Reason.CHANGED)
    return selected[0]


def _assistant_root(u, d, fg):
    # The frameless bar itself can be topmost. Its menus, dialogs and
    # click-through rendering layers are not a foreground handoff.
    _check_root(u, d, fg)
    if (u.GetAncestor(fg, 2) != fg or _class_name(u, fg) in _SHELL_CLASSES
            or _style(u, fg, -20) & 0x080000A0 or _style(u, fg, -16) & 0x48000000):
        raise _Problem(_Reason.ASSISTANT)


def _assistant_foreground() -> bool:
    """True only for a stable foreground bar; never a target authorization."""
    try:
        u, _, d = _native()
        focus = _focus(u)
        if not host_window.is_bar(focus[0], _window_ids(u, focus[0])[0]):
            return False
        _assistant_root(u, d, focus[0])
        return _focus(u) == focus
    except Exception:
        return False


def _shell_island(u, pid, name):
    """Win11 taskbar XAML helper (zero-size, visible, owned by the shell).

    It sits directly below an always-on-top assistant bar in Z order. It is
    neither the taskbar nor a work window, and treating it as the first app
    blocked every work-window/WeChat/typing handoff while the bar was focused.
    """
    if not name.startswith('xamlexplorerhostislandwindow'):
        return False
    try:
        shell = u.GetShellWindow()
        return bool(shell and _window_ids(u, shell)[0] == pid)
    except Exception:
        return False


def _candidate(u, d, fg):
    """Stop at the FIRST other visible app, even if unusable or untrusted."""
    pid, tid = _window_ids(u, fg)
    if not host_window.is_self(pid, fg):
        return fg, pid, tid  # no Z-order walk from another app, even a tooltip
    if not host_window.is_bar(fg, pid):
        raise _Problem(_Reason.ASSISTANT)
    _assistant_root(u, d, fg)
    seen, hwnd = {fg}, fg
    for _ in range(64):
        hwnd = u.GetWindow(hwnd, 2)  # GW_HWNDNEXT
        if not hwnd or hwnd in seen:
            break
        seen.add(hwnd)
        pid, tid = _window_ids(u, hwnd)
        if _hidden(u, d, hwnd):
            continue
        name = _class_name(u, hwnd)
        if host_window.is_self(pid, hwnd):
            if host_window.bound() and (name in _SHELL_CLASSES or not _style(u, hwnd, -20) & 0x08000000):
                raise _Problem(_Reason.OWNED)
            continue
        if _shell_island(u, pid, name):
            continue
        if name in ('shell_traywnd', 'shell_secondarytraywnd'):
            # A class name alone cannot prove this is the persistent taskbar.
            shell = u.GetShellWindow()
            if shell and _window_ids(u, shell)[0] == pid:
                continue
            raise _Problem(_Reason.SYSTEM)
        ex = _style(u, hwnd, -20)
        if ex & 0x08000000 and (name in ('tooltips_class32', 'sysshadow') or
                               (ex & 0xA0 == 0xA0 and name not in _SHELL_CLASSES)):
            continue  # NOACTIVATE + hint or click-through tool, not an arbitrary palette
        return hwnd, pid, tid
    raise _Problem(_Reason.ASSISTANT)


def _snapshot(root, pid, tid, created, image, path, geometry):
    # Only ignore root taskbar presence and paint buffering. Keep the full raw
    # bits on every Token: no relaxation of bind/matches/dispatch revalidation.
    *area, ex = geometry[-1]
    return root, pid, tid, created, image, path[-1], (*area, ex & ~0x02040000)


def _probe(*, scene):
    _SCENE.failure = ''
    try:
        u, k, d = _native()
        focus = _focus(u)
        fg = focus[0]
        candidate = _candidate(u, d, fg)
        hwnd = candidate[0]
        pid, root, tid, created, image, path = _identity(u, k, hwnd)
        if (root, pid, tid) != candidate:
            raise _Problem(_Reason.CHANGED)
        if scene:
            if image in _WECHAT:
                _check_root(u, d, root)
                raise _Problem(_Reason.WECHAT)
            geometry = _geometry(u, d, root, path)
            result = _snapshot(root, pid, tid, created, image, path, geometry)
        else:
            _check_root(u, d, root)
            if _style(u, root, -20) & 0x080000A0 or _style(u, root, -16) & 0x48000000:
                raise _Problem(_Reason.STYLE)
            rect = W.RECT()
            if not u.GetClientRect(root, C.byref(rect)) or rect.right <= 0 or rect.bottom <= 0:
                raise _Problem(_Reason.RECT)
            result = int(root)
        # A foreground HWND alone cannot prove the app behind the bar stayed
        # the same. Re-resolve it after the potentially slow process/DPI calls.
        if _candidate(u, d, fg) != candidate or _focus(u) != focus:
            raise _Problem(_Reason.CHANGED)
        return result
    except _Problem as exc:
        _SCENE.failure = exc.reason.value
    except PermissionError:
        _SCENE.failure = _Reason.ACCESS.value
    except Exception:
        _SCENE.failure = _Reason.UNKNOWN.value
    return None


def work_hwnd() -> int:
    """Return the current work HWND or 0; never search for an app by name.

    Only our own stable foreground bar can expose the nearest work window.
    This is a candidate, NOT proof of focus, app trust or permission to act.
    Dedicated adapters must verify identity, layout and eligibility themselves.
    """
    return _probe(scene=False) or 0


def _foreground_layer(u):
    """Return the verified shell/assistant layer owning focus, or 0.

    A WS_EX_NOACTIVATE voice bar can keep its visual overlay while Windows
    reports a desktop/taskbar foreground. Explore only below those two
    specifically verified layers, never from an unrelated app.
    """
    fg=u.GetForegroundWindow()
    shell=u.GetShellWindow()
    if not fg or not shell:
        return 0
    shell_pid=_window_ids(u,shell)[0]
    classes={'progman','workerw','shell_traywnd','shell_secondarytraywnd'}
    if (_window_ids(u,fg)[0]==shell_pid and _class_name(u,fg) in classes) or _assistant_foreground():
        return fg
    return 0


def _overlay_work_hwnd(*, wechat_only: bool) -> int:
    """First genuine visible application below a verified overlay layer.

    Own helper windows and shell surfaces may be skipped; any other app, owned
    popup or unreadable window is terminal. WeChat-specific callers still
    independently verify install path, identity, row and title; generic callers
    must still pass a point-bound geometry/style/identity check.
    """
    try:
        u,k,d=_native()
        fg=_foreground_layer(u)
        if not fg:
            return 0
        shell=u.GetShellWindow()
        shell_pid=_window_ids(u,shell)[0]
        classes={'progman','workerw','shell_traywnd','shell_secondarytraywnd'}
        gui=_Gui();gui.size=C.sizeof(gui)
        if (not u.GetGUIThreadInfo(0,C.byref(gui)) or gui.active!=fg or gui.capture or gui.menu or
                gui.move or gui.flags & 0x1E):
            return 0
        # Own bar: begin strictly below the foreground layer so a window above
        # a topmost bar can never become the target. A verified desktop/taskbar
        # is at the bottom of the normal stack, so scan its visible apps from
        # the top (a desktop may report foreground while apps remain visible).
        from_bar = host_window.is_self(_window_ids(u, fg)[0], fg)
        if from_bar and not _assistant_foreground():
            return 0
        h=u.GetWindow(fg,2 if from_bar else 0)
        seen=set()
        while h and h not in seen and len(seen)<128:
            seen.add(h)
            if not _hidden(u,d,h):
                pid,_=_window_ids(u,h)
                cls=_class_name(u,h)
                if host_window.is_self(pid, h):
                    if (cls in _SHELL_CLASSES or (host_window.bound() and not host_window.is_bar(h, pid)
                                                  and not _style(u, h, -20) & 0x08000000)):
                        return 0
                elif pid==shell_pid and cls in classes:
                    pass
                elif _shell_island(u, pid, cls):
                    pass
                elif cls in ('tooltips_class32','sysshadow') and _style(u,h,-20)&0x08000000:
                    pass
                else:
                    _check_root(u,d,h)
                    _,root,_,_,image,_=_identity(u,k,h)
                    ok = (root == h and u.GetForegroundWindow() == fg and (not wechat_only or image in _WECHAT)
                          and (not from_bar or _assistant_foreground()))
                    return int(h) if ok else 0
            h=u.GetWindow(h,2)
    except Exception:
        pass
    return 0


def visible_work_hwnd() -> int:
    """Topmost visible real application under a verified helper/shell layer."""
    return _overlay_work_hwnd(wechat_only=False)


def wechat_work_hwnd() -> int:
    """Topmost visible application must be WeChat; never search behind another app."""
    return _overlay_work_hwnd(wechat_only=True)


def scene_window() -> tuple | None:
    """Request-local (root, pid, tid, birth, image, root class tuple, geometry).

    None rejects generic visual coordinates; call scene_failure() immediately
    on this thread. Do not send the snapshot to a prompt, UI or audit log.
    """
    return _probe(scene=True)


def scene_failure() -> str:
    """Last work_hwnd/scene_window failure on this thread; '' before/after success."""
    return getattr(_SCENE, 'failure', '')


def belongs_to_scene(token, scene):
    return scene is not None and scene == _snapshot(token.root, token.pid, token.tid, token.created,
                                                    token.image, token.path, token.geometry)


def _check(api, token, x, y):
    u, k, d = api
    _same(u, k, token)
    if _geometry(u, d, token.root, token.path) != token.geometry:
        raise _Problem('原窗口位置、缩放或控件状态发生变化。')
    return _check_point(u, token, x, y)


def bind(x: int, y: int, *, kind: str) -> Token:
    """Pin exactly the visible client at the physical screen point, never focus."""
    if kind not in ('click', 'drag', 'scroll'):
        raise RuntimeError('仅点击、拖动和滚动可绑定窗口。')
    try:
        pt = _point(x, y)
        api = u, k, d = _native()
        hwnd = u.WindowFromPhysicalPoint(pt)
        if not hwnd:
            raise _Problem('该位置没有可绑定的窗口。')
        pid, root, tid, created, image, path = _identity(u, k, hwnd)
        if image in _WECHAT:
            raise _Problem(_Reason.WECHAT)
        token = Token(hwnd, pid, root, tid, created, image, path, _geometry(u, d, root, path), (x, y), kind)
        _check(api, token, x, y)
        return token
    except _Problem:
        raise
    except Exception as exc:
        raise RuntimeError('无法安全核对独立指针的目标窗口。') from exc


def matches(token: Token, x: int, y: int) -> bool:
    try:
        if not isinstance(token, Token):
            return False
        _check(_native(), token, x, y)
        return True
    except Exception:
        return False


def _focus(u):
    fg, gui = u.GetForegroundWindow(), _Gui()
    gui.size = C.sizeof(gui)
    if not fg:
        raise _Problem(_Reason.NO_FOREGROUND, 'E_WINDOW_FOCUS')
    if (not u.GetGUIThreadInfo(0, C.byref(gui)) or gui.active != fg or not gui.focus
            or gui.capture or gui.menu or gui.move or gui.flags & 0x1E):
        raise _Problem(_Reason.FOCUS, 'E_WINDOW_FOCUS')
    return fg, gui.focus


def _permitted(u, token, focus, action):
    leaf, root = token.path[0][1], token.path[-1][1]
    # No control-agnostic button fallback. Known editors must already own
    # keyboard focus; never ask a background control to acquire it via DOWN.
    editor = (leaf in _EDIT and bool(token.geometry[0][5] & 4)) or leaf == 'scintilla'  # ES_MULTILINE
    paint = token.image == 'mspaint.exe' and root == 'mspaintapp' and leaf == 'mspaintview'
    chrome = (token.image in ('chrome.exe', 'msedge.exe') and root == 'chrome_widgetwin_1'
              and leaf == 'chrome_renderwidgethosthwnd')
    if any(action.get(k) for k in ('sensitive', 'target_is_password', 'to_target_is_password')):
        raise _Problem('独立指针不操作敏感控件。')
    if u.GetAwarenessFromDpiAwarenessContext(u.GetWindowDpiAwarenessContext(token.hwnd)) != 2:
        raise _Problem('目标窗口的缩放方式无法安全映射物理像素。')
    if token.kind == 'scroll':
        if editor or paint or chrome or leaf in ('syslistview32', 'systreeview32', 'listbox'):
            return
    elif (editor or paint) and focus == (token.root, token.hwnd):
        return
    raise _Problem('该区域不支持免抢焦点的窗口消息，请使用可直接操作的控件或已聚焦的编辑区。',
                   'E_WINDOW_UNSUPPORTED')


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise _Problem('独立指针动作参数无效。', 'E_WINDOW_ARGUMENT')
    return value


def _plan(token, action, points):
    if (not isinstance(token, Token) or action.get('action') != token.kind
            or token.kind not in ('click', 'drag', 'scroll') or not 1 <= len(points) <= 401
            or (token.kind == 'drag') != (len(points) > 1)):
        raise _Problem('动作和原绑定不一致或路径无效。', 'E_WINDOW_ARGUMENT')
    for x, y in points:
        _point(x, y)
    if tuple(points[0]) != token.start:
        raise _Problem('动作起点不是原绑定坐标。')
    if token.kind == 'scroll':
        if action.get('direction', 'down') not in _WHEELS:
            raise _Problem('不支持的滚动方向。', 'E_WINDOW_ARGUMENT')
        return [token.start], 0, _integer(action.get('amount', 3), 1, 10)
    clicks = action.get('clicks', 1)
    if action.get('button', 'left') != 'left' or type(clicks) is not int or clicks != 1:
        raise _Problem('窗口消息仅支持左键单击或左键拖动。', 'E_WINDOW_UNSUPPORTED')
    if token.kind == 'click':
        return [token.start], 0, 0
    hold = _integer(action.get('hold_ms', 80), 0, 1000)
    duration = _integer(action.get('duration', 500), 50, 15000)
    path = [token.start]
    for bx, by in points[1:]:
        ax, ay = path[-1]
        steps = (max(abs(bx - ax), abs(by - ay)) + 7) // 8
        if len(path) + steps > 801:
            raise _Problem('拖动路径过长，无法安全投递。', 'E_WINDOW_ARGUMENT')
        for i in range(1, steps + 1):
            path.append((ax + round((bx - ax) * i / steps), ay + round((by - ay) * i / steps)))
    if len(path) < 2:
        raise _Problem('拖动路径没有位移。', 'E_WINDOW_ARGUMENT')
    return path, hold, duration


def _send(u, token, msg, wparam, point):
    # No arbitrary message ids, handles from action JSON, pointers in LPARAM,
    # retries or asynchronous queue of gestures surviving cancellation.
    if msg not in (_WM_DOWN, _WM_UP, _WM_MOVE, _WM_WHEEL, _WM_HWHEEL):
        raise _Problem('不支持的窗口消息。')
    x, y = point
    packed = (x & 0xFFFF) | ((y & 0xFFFF) << 16)
    result = C.c_size_t()
    # SMTO_BLOCK | SMTO_ABORTIFHUNG | SMTO_ERRORONEXIT. Unknown delivery is
    # terminal. Never treat the window procedure's LRESULT as an action receipt.
    if not u.SendMessageTimeoutW(token.hwnd, msg, wparam, packed, 0x23, 80, C.byref(result)):
        raise _Problem('目标未响应或拒绝窗口消息；结果不确定，已停止且不会重试。', 'E_WINDOW_SEND')


def _dispatch(api, token, action, plan, should_stop, on_point):
    u, k, _ = api
    path, hold, duration = plan
    focus = _focus(u)
    _permitted(u, token, focus, action)

    def check_focus():
        if _focus(u) != focus:
            raise _Problem('前台窗口或焦点发生变化，已停止；请核对目标状态。', 'E_WINDOW_FOCUS')

    def guard():
        if should_stop():
            raise _Stopped
        check_focus()

    def wait_until(deadline):
        while True:
            guard()
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(0.015, left))

    def ready(point):
        # Run callbacks before the last identity/geometry check. Even a slow
        # stop callback must not open a gap for a replacement window.
        guard()
        local = _check(api, token, *point)
        check_focus()
        return local

    # Check the entire interpolated path before DOWN, then each point again
    # immediately before sending. Visibility is never inferred from endpoints.
    for pt in path[1:]:
        guard()
        _check_point(u, token, *pt)
    local = ready(token.start)
    if token.kind == 'scroll':
        msg, delta = _WHEELS[action.get('direction', 'down')]
        for i in range(duration):
            if i:
                wait_until(time.monotonic() + 0.025)
                ready(token.start)
            _send(u, token, msg, (delta & 0xFFFF) << 16, token.start)
            guard()
            if not i:
                on_point(*token.start)
    else:
        try:
            _send(u, token, _WM_DOWN, 1, local)
            guard()
            on_point(*token.start)
            if token.kind == 'drag':
                wait_until(time.monotonic() + hold / 1000)
                start = time.monotonic()
                for i, pt in enumerate(path[1:], 1):
                    wait_until(start + duration / 1000 * i / (len(path) - 1))
                    nxt = ready(pt)
                    _send(u, token, _WM_MOVE, 1, nxt)
                    local = nxt
                    guard()
                    on_point(*pt)
            ready(path[-1])
        finally:
            # Even a timeout/exception on DOWN may mean it reached the client.
            # No hit test here: only the original identity at the last sent
            # client point can receive UP, never a new occupant of that pixel.
            try:
                _same(u, k, token)
                _send(u, token, _WM_UP, 0, local)
            except Exception as exc:
                raise _Problem('未能确认向原窗口投递释放消息，已停止；请手动核对。',
                               'E_WINDOW_RELEASE') from exc
    ready(path[-1])


def dispatch(token: Token, action: dict, points: list[tuple[int, int]],
             should_stop: Callable[[], bool], on_point: Callable[[int, int], None]) -> dict:
    """Single, non-reentrant gesture. `ok` means delivered, not verified."""
    result = {'method': 'window_message', 'verified': False, 'ok': False}

    def stop_requested():
        if should_stop():
            result.update(cancelled=True, stop_reason='stopped')
            return True
        return False

    try:
        if stop_requested():
            raise _Stopped
        plan = _plan(token, action, points)
        if not _BUSY.acquire(blocking=False):
            raise _Problem('已有窗口手势在执行，未重复投递。', 'E_WINDOW_BUSY')
        try:
            _dispatch(_native(), token, action, plan, stop_requested, on_point)
        finally:
            _BUSY.release()
        result.update(ok=True, detail='已向原窗口投递手势，未移动系统鼠标；未核实应用内结果。')
    except _Stopped:
        result.update(detail='独立指针操作已停止；已投递的部分无法撤销。')
    except _Problem as exc:
        result.update(error_code=exc.code, detail=str(exc))
    except Exception:
        result.update(error_code='E_WINDOW_UNCONFIRMED', detail='窗口操作未能确认，已停止且不会重试。')
    return result
