"""Resolve one visible Weixin session on the shared UIA worker.

The caller owns window validation. Only the chat title may supply a Name;
session row Names include previews, and ContactHeadView is the account.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable


_TIMEOUT = 5.0
_TITLE = 'content_view.top_content_view.title_h_view.left_v_view'
_ITEM = 'session_item_'
_CONTAINERS = {'Pane', 'Group', 'Custom', 'Tab', 'TabItem', 'ToolBar', 'Header'}
_TYPES = _CONTAINERS | {'List', 'ListItem', 'Text', 'Button'}
_LOWER = str.maketrans('ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
_MEMBERS = re.compile(r' ?(?:\([0-9]+\)|（[0-9]+）)')
_PLACEHOLDERS = {'聊天记录', '搜索', '搜索聊天记录', '请输入', '微信', 'search', 'chat history', 'wechat'}


def _title_matches(title, name):
    # No trimming, normalization, regex interpolation or stripping of parts
    # of the requested name (which might itself end in parentheses).
    title, name = title.translate(_LOWER), name.translate(_LOWER)
    return name not in _PLACEHOLDERS and (title == name or (
        title.startswith(name) and _MEMBERS.fullmatch(title[len(name):]) is not None))


class _Stop(Exception):
    def __init__(self, code, detail, *, fallback=False):
        self.code, self.detail, self.fallback = code, detail, fallback


def _changed():
    raise _Stop('E_WECHAT_CHANGED', '微信窗口、会话或位置已变化，已停止。')


def _timeout():
    raise _Stop('E_WECHAT_UIA_TIMEOUT', '微信控件响应超时，已停止，不会重试。')


def _backend():
    from actions import _backend as prepare
    prepare()  # make src-python available in source builds
    from rpa_backend import uia
    return uia


def _rect(ctrl):
    r = ctrl.BoundingRectangle
    return r.left, r.top, r.right, r.bottom


def _inside(box, area):
    x, y, r, b = box
    return area[0] <= x < r <= area[2] and area[1] <= y < b <= area[3]


def _rid(ctrl):
    value = tuple(ctrl.GetRuntimeId() or ())
    if not value or not all(type(i) is int for i in value):
        _changed()
    return value


def _select(auto, hwnd, pid, name, check, dispatch, *, physical=False):
    """All live UIA objects stay on this thread. Never call tree/info/find."""
    check()
    root = auto.ControlFromHandle(hwnd)
    if root is None:
        raise _Stop('E_WECHAT_UIA_EMPTY', '微信未提供可读取的控件。', fallback=True)
    window = _rect(root)
    if physical:
        window_id, window_cls = _rid(root), root.ClassName
    budget = 1600

    def stable():
        check()
        if (root.NativeWindowHandle != hwnd or root.ProcessId != pid or root.IsOffscreen
                or not root.IsEnabled or _rect(root) != window or not _inside(window, window)):
            _changed()
        if physical and (_rid(root) != window_id or root.ClassName != window_cls):
            _changed()

    def children(parent, depth=1, *, rows=False):
        nonlocal budget
        check()
        node = parent.GetFirstChildControl()
        while node is not None:
            check(window=False)
            budget -= 1
            if budget < 0 or depth > 24:
                raise _Stop('E_WECHAT_UIA_LIMIT', '微信控件过多，无法完整核对会话。')
            kind = node.ControlTypeName.removesuffix('Control')
            if kind in _TYPES:
                if node.ProcessId == pid and not node.IsPassword:
                    yield node, kind
                elif (rows and kind == 'ListItem') or kind == 'List':
                    _changed()
            check(window=False)
            node = node.GetNextSiblingControl()

    def locate(parent, title=False, depth=1):
        # Do not descend into lists (including messages), edits, documents,
        # account controls, individual rows or embedded windows.
        for node, kind in children(parent, depth):
            if kind == 'ListItem' or node.ClassName == 'mmui::ContactHeadView':
                continue
            if not title and node.AutomationId == 'session_list':
                if kind == 'List':
                    yield node
                else:
                    _changed()
            if kind == 'List':
                continue
            if node.IsOffscreen:
                continue
            if title:
                aid = node.AutomationId or ''
                if aid == _TITLE or aid.startswith(_TITLE + '.'):
                    yield node
            if kind in _CONTAINERS:
                yield from locate(node, title, depth + 1)

    stable()
    lists = list(locate(root))
    stable()
    if not lists:
        raise _Stop('E_WECHAT_UIA_LIST', '微信未提供会话列表控件。', fallback=True)
    if len(lists) != 1:
        raise _Stop('E_WECHAT_AMBIGUOUS', '检测到多个会话列表，无法确认目标。')
    sessions = lists[0]
    area = _rect(sessions)
    list_id = _rid(sessions)
    if physical:
        list_cls = sessions.ClassName
    if not _inside(area, window) or area[0] + area[2] >= window[0] + window[2]:
        _changed()

    def check_list():
        stable()
        if (sessions.IsOffscreen or not sessions.IsEnabled or sessions.ProcessId != pid
                or _rid(sessions) != list_id or sessions.AutomationId != 'session_list' or _rect(sessions) != area):
            _changed()
        if physical and (sessions.IsPassword or sessions.ClassName != list_cls):
            _changed()

    wanted = name.translate(_LOWER)

    def find_row(initial=False, source=sessions):
        check_list()
        matches = []
        readable = unknown = False
        for node, kind in children(source, rows=True):
            if kind != 'ListItem':
                continue
            aid = node.AutomationId or ''
            if not aid.startswith(_ITEM) or aid == _ITEM:
                if not node.IsOffscreen:
                    unknown = True
                continue
            readable = True
            if aid[len(_ITEM):].translate(_LOWER) == wanted:
                matches.append(node)
        check_list()
        if not readable and initial:
            raise _Stop('E_WECHAT_UIA_EMPTY', '微信未提供可读取的会话标识。', fallback=True)
        if len(matches) > 1:
            raise _Stop('E_WECHAT_AMBIGUOUS', '左侧列表有重名会话，无法唯一选择。')
        if not matches:
            raise _Stop('E_WECHAT_NOT_FOUND', '左侧可见列表中未找到完全匹配的会话。')
        if unknown:
            raise _Stop('E_WECHAT_UIA_PARTIAL', '部分会话标识不可读，无法排除重名。')
        return matches[0]

    row = find_row(initial=True)
    row_id, box, aid = _rid(row), _rect(row), row.AutomationId
    if not aid.startswith(_ITEM) or aid[len(_ITEM):].translate(_LOWER) != wanted:
        _changed()
    x, y = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    if physical:
        row_cls = row.ClassName
        if (not all(type(n) is int for n in box) or box[2] - box[0] < 8 or box[3] - box[1] < 8
                or len({window_id, list_id, row_id}) != 3):
            _changed()

    def guard(*, rescan=False):
        if rescan:
            if physical:
                # A provider may retain a detached (and still readable) list.
                # Confirm uniqueness and identity again from the current root.
                now = list(locate(root))
                if (len(now) != 1 or _rid(now[0]) != list_id or _rect(now[0]) != area
                        or now[0].ClassName != list_cls or now[0].IsOffscreen or not now[0].IsEnabled):
                    _changed()
            current = find_row(source=now[0] if physical else sessions)
            if _rid(current) != row_id or _rect(current) != box or current.AutomationId != aid:
                _changed()
            if physical and (current.ClassName != row_cls or current.IsOffscreen or not current.IsEnabled):
                _changed()
        check_list()
        if (not _inside(box, area) or row.IsOffscreen or not row.IsEnabled or row.IsPassword
                or row.ProcessId != pid or _rid(row) != row_id or _rect(row) != box
                or row.AutomationId != aid or (physical and row.ClassName != row_cls)):
            _changed()
        # IsOffscreen alone does not rule out another window or a popup.
        hit = auto.ControlFromPoint(x, y)
        for _ in range(6):
            if hit is None or hit.ProcessId != pid or hit.IsPassword:
                break
            if _rid(hit) == row_id:
                if _rect(hit) != box or hit.AutomationId != aid or _rect(row) != box or row.AutomationId != aid:
                    _changed()
                if physical and (hit.ClassName != row_cls or hit.ControlTypeName != 'ListItemControl'
                                 or hit.IsOffscreen or not hit.IsEnabled or _rid(row) != row_id):
                    _changed()
                check()
                return
            if hit.ControlTypeName in ('WindowControl', 'ListControl', 'ListItemControl', 'EditControl'):
                break
            if physical and hit.ControlTypeName not in ('TextControl', 'PaneControl', 'GroupControl', 'CustomControl'):
                break  # Never click a button or other actionable child.
            hit = hit.GetParentControl()
        raise _Stop('E_WECHAT_OBSCURED', '会话被遮挡或无法确认可见，已停止。')

    def title_matches():
        titles = set()
        for node in locate(root, title=True):
            bounds = _rect(node)
            if (bounds[0] >= area[2] and _inside(bounds, window)
                    and bounds[1] < window[1] + (window[3] - window[1]) // 3):
                check()
                value = node.Name
                if value and value.translate(_LOWER) not in _PLACEHOLDERS:
                    titles.add(value)
        return len(titles) == 1 and _title_matches(next(iter(titles)), name)

    guard()
    if physical:
        # Do not even request a pattern. The callback runs synchronously on
        # this STA; its final check can rescan here without queueing another job.
        already = title_matches()
        guard(rescan=True)
        if already:
            return
        dispatch(x, y, lambda: guard(rescan=True))
        selectable = False
    else:
        # uiautomation.GetPattern swallows COM errors. Require an explicit false
        # availability property before considering a different pattern or OCR.
        props, ids = auto.PropertyId, auto.PatternId
        selectable = row.GetPropertyValue(props.IsSelectionItemPatternAvailableProperty)
        if selectable is True:
            pattern = row.GetPattern(ids.SelectionItemPattern)
            action = None if pattern.IsSelected else pattern.Select
        elif selectable is False:
            invokable = row.GetPropertyValue(props.IsInvokePatternAvailableProperty)
            if invokable is False:
                guard(rescan=True)
                raise _Stop('E_WECHAT_UIA_PATTERN', '微信会话未提供选择或调用模式。', fallback=True)
            if invokable is not True:
                _changed()
            action = row.GetPattern(ids.InvokePattern).Invoke
        else:
            _changed()
        guard(rescan=True)
        if selectable and pattern.IsSelected != (action is None):
            _changed()
        if action is not None:
            dispatch(action)

    # Only observe after dispatch. Do not repeat an uncertain action.
    until = time.monotonic() + 0.8
    while True:
        guard()
        if title_matches() and (not selectable or pattern.IsSelected):
            guard(rescan=True)
            if physical and time.monotonic() >= until:
                _timeout()
            return
        if (not physical and action is None) or time.monotonic() >= until:
            raise _Stop('E_WECHAT_UNVERIFIED', '未能核对当前会话标题和选中状态，已停止。')
        time.sleep(0.06)


def select_session(hwnd: int, pid: int, name: str, valid: Callable[[], bool],
                   should_stop: Callable[[], bool], *, dispatch_point=None) -> dict:
    """Return only a sanitized receipt. A worker timeout does not cancel its queue."""
    deadline = time.monotonic() + _TIMEOUT
    lock = threading.Lock()
    closed = attempted = False

    def check(window=True):
        if closed or time.monotonic() >= deadline:
            _timeout()
        if should_stop():
            raise _Stop('E_STOPPED', '已停止选择微信会话。')
        if window:
            if not valid():
                _changed()
            if closed or time.monotonic() >= deadline:
                _timeout()
            if should_stop():
                raise _Stop('E_STOPPED', '已停止选择微信会话。')
        if closed or time.monotonic() >= deadline:
            _timeout()

    def reserve():
        nonlocal attempted
        check()
        # The timeout handler and dispatch reservation are mutually exclusive.
        # Never hold this lock across a possibly blocking COM call.
        with lock:
            if closed or attempted or time.monotonic() >= deadline:
                _timeout()
            attempted = True

    def dispatch(action):
        reserve()
        if action(waitTime=0) is not True:
            raise _Stop('E_WECHAT_UNVERIFIED', '微信未确认控件操作，已停止，不会重试。')

    def click(x, y, guard):
        # The adapter pins the native hit and reserves just before dispatch.
        # No COM object or queued operation is passed to the input backend.
        dispatch_point(x, y, guard, reserve, check)
        check()

    def work():
        try:
            check()
            physical = dispatch_point is not None
            _select(uia.auto, hwnd, pid, name, check, click if physical else dispatch, physical=physical)
            check()
        except _Stop as exc:
            return exc.code, exc.detail, exc.fallback
        except InterruptedError:
            return 'E_STOPPED', '已停止选择微信会话。', False
        except Exception:
            # No provider exception (or traceback holding COM references)
            # crosses the STA boundary.
            return 'E_WECHAT_UIA', '微信控件操作异常，已停止，不会重试。', False
        return '', '已核对当前微信会话标题。', False

    try:
        if (type(hwnd) is not int or hwnd <= 0 or type(pid) is not int or pid <= 0
                or not isinstance(name, str) or not name.strip() or not name.isprintable()):
            raise _Stop('E_WECHAT_TARGET', '微信窗口或会话名称无效。')
        check()
        uia = _backend()
        check()
        try:
            code, detail, fallback = uia._run_in_uia_thread(work, timeout=deadline - time.monotonic())
        finally:
            with lock:
                closed = True
        if should_stop():
            raise _Stop('E_STOPPED', '已停止选择微信会话。')
        if time.monotonic() >= deadline:
            _timeout()
        if (not code or fallback) and not valid():
            _changed()
        if should_stop():
            raise _Stop('E_STOPPED', '已停止选择微信会话。')
        if time.monotonic() >= deadline:
            _timeout()
    except _Stop as exc:
        code, detail, fallback = exc.code, exc.detail, False
    except Exception as exc:
        fallback = False
        if isinstance(exc, TimeoutError) or getattr(exc, 'code', None) == 'uia_timeout':
            code, detail = 'E_WECHAT_UIA_TIMEOUT', '微信控件响应超时，已停止，不会重试。'
        else:
            code, detail = 'E_WECHAT_UIA', '微信控件操作异常，已停止，不会重试。'
    method = 'wechat_uia_physical' if dispatch_point is not None else 'wechat_uia'
    result = dict(ok=not code, verified=not code, method=method, attempted=attempted, detail=detail)
    if code:
        result['error_code'] = code
    if code == 'E_STOPPED':
        result['cancelled'] = True
    if fallback and not attempted:
        result['fallback_safe'] = True
    return result
