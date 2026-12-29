"""Read-only WeChat structure check. Row AutomationIds contain names; never fetch them."""
import time

import wechat_session as wx
import wechat_uia as ui


_DETAIL = {
    'WX_UIA': '能定位微信左栏的会话行和右侧标题区域。未读取名称，也未测试切换。',
    'WX_LAYOUT': '微信未提供完整控件，只识别到左栏分隔线和头像行。未识别名称，也未测试切换。',
    'WX_TITLE': '能定位微信左栏的会话行，但未找到聊天标题区域。请先在右侧显示聊天窗口。',
    'WX_LIST': '微信未提供可辨认的会话列表。请展开左侧聊天列表后再检测。',
    'WX_ROWS': '未找到完整可见的会话行。请展开微信聊天列表，移开遮挡后再检测。',
    'WX_FORMAT': '无法确认微信的会话列表结构。请切回主聊天界面，关闭搜索和弹窗。',
    'WX_DIVIDER': '没能识别微信左栏分隔线。请展开左右分栏的聊天界面后再检测。',
    'WX_COVER': '无法确认微信会话区域可见。请移开遮挡并关闭菜单或弹窗。',
    'WX_CHANGED': '无法确认原微信主窗口。请保持窗口可见、位置不变后再检测。',
    'WX_TIMEOUT': '微信检测超时，请等微信响应后再试。',
    'WX_CANCELLED': '已停止微信检测。',
    'WX_ERROR': '无法安全检查微信界面，请切回微信主窗口后重试。',
}


def _failure(exc):
    if isinstance(exc, InterruptedError):
        return 'WX_CANCELLED'
    if isinstance(exc, TimeoutError) or getattr(exc, 'code', None) == 'uia_timeout':
        return 'WX_TIMEOUT'
    if isinstance(exc, (wx._Fail, ui._Stop)):
        return {'E_WECHAT_CHANGED': 'WX_CHANGED', 'E_WECHAT_COVER': 'WX_COVER',
                'E_WECHAT_LAYOUT': 'WX_DIVIDER', 'E_WECHAT_ROWS': 'WX_ROWS'}.get(exc.code, 'WX_ERROR')
    return 'WX_ERROR'


def _structure(auto, target, check):
    """Run entirely on the shared UIA thread; return only a status literal."""
    check()
    root = auto.ControlFromHandle(target.hwnd)
    check()
    if root is None:
        return 'WX_LIST'
    x, y, width, height = target.rect
    client = x, y, x + width, y + height
    budget = 1600

    def visible(node):
        return (node.ProcessId == target.pid and not node.IsPassword
                and not node.IsOffscreen and node.IsEnabled)

    def children(parent, depth=1):
        nonlocal budget
        check()
        node = parent.GetFirstChildControl()
        while node is not None:
            check(False)
            budget -= 1
            if depth > 24 or budget < 0:
                raise ui._Stop('E_WECHAT_UIA_LIMIT', '')
            yield node, node.ControlTypeName.removesuffix('Control')
            check(False)
            node = node.GetNextSiblingControl()

    lists, headers = [], []

    def locate(parent, depth=1):
        for node, kind in children(parent, depth):
            if kind not in ui._TYPES or kind == 'ListItem':
                continue
            if node.ProcessId != target.pid or node.IsPassword:
                if kind == 'List':
                    ui._changed()
                continue
            if node.ClassName == 'mmui::ContactHeadView':
                continue
            aid = node.AutomationId or ''
            if aid == 'session_list':
                lists.append((node, kind))
            elif kind != 'List' and not node.IsOffscreen:
                if aid == ui._TITLE or aid.startswith(ui._TITLE + '.'):
                    headers.append(ui._rect(node))
                elif kind in ui._CONTAINERS:
                    locate(node, depth + 1)

    def stable():
        return root.NativeWindowHandle == target.hwnd and visible(root) and ui._rect(root) == window

    window = ui._rect(root)
    if not stable() or not ui._inside(window, window):
        return 'WX_CHANGED'
    locate(root)
    check()
    if not stable():
        return 'WX_CHANGED'
    if not lists:
        return 'WX_LIST'
    if len(lists) != 1 or lists[0][1] != 'List':
        return 'WX_FORMAT'
    sessions = lists[0][0]
    area = ui._rect(sessions)
    if (not visible(sessions) or not ui._inside(area, window) or not ui._inside(area, client)
            or area[0] + area[2] >= window[0] + window[2]):
        return 'WX_FORMAT'
    empty = True
    for row, kind in children(sessions):
        empty = False
        if kind != 'ListItem' or not visible(row):
            continue
        box = ui._rect(row)
        l, t, r, b = box
        if not ui._inside(box, area) or r - l < 8 or b - t < 8:
            continue
        rid = ui._rid(row)
        px, py = (l + r) // 2, (t + b) // 2
        check()
        wx._physical_hit(target, px, py)  # read-only native ownership check
        check()
        hit = auto.ControlFromPoint(px, py)
        check(False)
        if ui._rid(row) != rid or ui._rect(row) != box:
            return 'WX_CHANGED'
        for _ in range(6):
            check(False)
            if hit is None or not visible(hit):
                break
            if hit.ControlTypeName == 'ListItemControl' and ui._rid(hit) == rid:
                if (not stable() or not visible(row) or not visible(sessions) or ui._rect(sessions) != area
                        or sessions.AutomationId != 'session_list'
                        or ui._rid(row) != rid or ui._rect(row) != box or ui._rect(hit) != box):
                    return 'WX_CHANGED'
                for header in headers:
                    if (ui._inside(header, client) and header[0] >= area[2]
                            and header[1] < y + height // 3):
                        return 'WX_UIA'
                return 'WX_TITLE'
            if hit.ControlTypeName not in ('TextControl', 'PaneControl', 'GroupControl', 'CustomControl'):
                break
            hit = hit.GetParentControl()
        return 'WX_COVER'
    if not stable() or not visible(sessions) or sessions.AutomationId != 'session_list' or ui._rect(sessions) != area:
        return 'WX_CHANGED'
    return 'WX_EMPTY' if empty else 'WX_ROWS'


def probe(target, stop, *, allow_visual=True) -> dict:
    """Inspect a caller-bound target. Success only describes the observed structure."""
    deadline = time.monotonic() + ui._TIMEOUT
    closed = False
    method = 'none'

    def check(window=True):
        if closed or time.monotonic() >= deadline:
            raise TimeoutError
        if window:
            wx._check(target, stop)
            check(False)
        elif stop():
            raise InterruptedError

    def work():
        try:
            return _structure(backend.auto, target, check)
        except Exception as exc:  # never transport a provider traceback or COM object
            return _failure(exc)

    try:
        if not isinstance(target, wx.Target):
            return dict(ok=False, code='WX_CHANGED', detail=_DETAIL['WX_CHANGED'], method=method)
        check()
        backend = ui._backend()
        check()
        method = 'uia'
        code = backend._run_in_uia_thread(work, timeout=deadline - time.monotonic())
        if type(code) is not str or code == 'WX_LAYOUT':
            code = 'WX_ERROR'
        check()
        if code in ('WX_LIST', 'WX_EMPTY'):
            if allow_visual is True and target.cls != 'wechatmainwndforpc':
                method = 'layout'
                x, y = target.rect[:2]
                scale = target.dpi / 96
                wx._physical_hit(target, x + round(240 * scale), y + round(28 * scale))
                check()
                divider = wx._layout(target, physical=True)
                check()
                if getattr(wx._CONTEXT, 'layout_new', False):
                    # WeChat 4.x unified title bar: verify the visible left
                    # session list has OCR-readable rows instead of the old
                    # avatar-lane geometry.
                    x0, x1 = round(112 * scale), divider - round(2 * scale)
                    y0 = round(76 * scale)
                    y1 = min(target.rect[3] - round(4 * scale), y0 + round(1500 * scale))
                    if x1 - x0 < round(80 * scale) or y1 - y0 < round(120 * scale):
                        raise wx._Fail('ROWS', '没有识别到清晰的会话列表。')
                    tile = wx._crop(target, (x0, y0, x1, y1))
                    check()
                    rows = wx._scan(tile, stop)
                    check()
                    if len(rows or ()) < 2:
                        raise wx._Fail('ROWS', '没有识别到清晰的会话行。')
                    wx._physical_hit(target, x + divider - round(20 * scale), y + round(120 * scale))
                    check()
                else:
                    wx._physical_hit(target, x + round(94 * scale), y + round(88 * scale))
                    check()
                    bands = wx._name_bands(target, divider, physical=True)
                    check()
                    l, t, r, b = bands[0]
                    wx._physical_hit(target, x + (l + r) // 2, y + (t + b) // 2)
                    check()
                code = 'WX_LAYOUT'
            elif code == 'WX_EMPTY':
                code = 'WX_ROWS'
    except Exception as exc:
        code = _failure(exc)
    finally:
        closed = True  # a worker may still be queued after a timeout
    if code not in _DETAIL:
        code = 'WX_ERROR'
    return dict(ok=code in ('WX_UIA', 'WX_LAYOUT'), code=code, detail=_DETAIL[code], method=method)


def diagnose(stop) -> dict:
    """Bind a verified visible WeChat main window, then inspect read-only."""
    try:
        target, reason = wx.bind_target()
    except Exception:
        target, reason = None, ''
    if target is None or stop():
        detail = reason or '请先把微信主窗口和左侧会话列表显示在桌面，再点“检测微信”。'
        return dict(ok=False, code='WX_UNAVAILABLE', detail=detail, method='none')
    return probe(target, stop, allow_visual=True)
