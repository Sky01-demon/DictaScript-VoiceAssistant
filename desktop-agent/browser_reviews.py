"""One local review filter on the verified browser page. No input fallback."""
from __future__ import annotations

import re
import threading
import time
from typing import NamedTuple

import browser_scroll as scroll
from browser_scroll import _Refuse, _live, _normalize, _rid
from page_export import _backend, _foreground


LABELS = {'positive': '好评', 'neutral': '中评', 'negative': '差评',
          'photos': '有图', 'followup': '追评', 'all': '全部评价'}
_NAMES = {label: key for key, label in LABELS.items()}
_NAMES.update({verb + scope + noun: 'all' for verb in ('', '查看')
               for scope in ('全部', '所有', '全部的', '所有的') for noun in ('评价', '评论')})
_PREFIX = r'(?:你,?)?(?:现在,?)?(?:(?:请你?|麻烦你?|你),?)?(?:帮我|替我|给我)?'
_PAGE = r'(?:(?:当前(?:这个)?|这个|本|此)?(?:网页|页面|评论区)(?:上|里)?的?)?'
_CLICK = r'(?:(?:点击|点开|选择|选中|切换到|切到)(?:一下)?|点一下)'
_WORD = r'好评|中评|差评|有图|追评'
_ALL = r'(?:全部|所有)的?(?:评价|评论)'
_COMMAND = re.compile(
    rf'{_PREFIX}(?:{_CLICK}{_PAGE}(?P<filter>{_WORD}|(?:查看)?{_ALL})|查看(?P<all>{_ALL}))'
    r'(?:按钮|选项)?(?:吧|啊|呀)?[。.!]?')


def parse_command(text: str) -> dict | None:
    """Only a whole affirmative utterance can authorize the fixed enum."""
    if not isinstance(text, str) or len(text) > 120:
        return None
    match = _COMMAND.fullmatch(_normalize(text))
    if match:
        return {'action': 'browser_review', 'filter': _NAMES[match['filter'] or match['all']]}
    return None


def mentions(text: str) -> bool:
    """Catch questions, negations and ambiguous filters, not names or dictation."""
    raw = _normalize(text)
    if (not raw or re.search(r'微信|会话|聊天|群|好友|联系人|左边|左侧|发给|发消息', raw)
            or re.match(rf'{_PREFIX}(?:输入|打字|键入|搜索|翻译|type)', raw, re.I)
            or scroll.mentions(raw)):
        return False
    return bool(re.search(
        rf'(?:{_CLICK}|点|打开|查看|筛选|只看){_PAGE}(?:查看)?[「“"]?'
        rf'(?:{_WORD}|{_ALL}|评价|评论)(?=$|[。.,!?:;、()「」“”"0-9]|或|和|再|然后|还是|并|'
        r'按钮|选项|标签|链接|提交|发送|授权|允许|删除|的|区|评价|评论|吗|呢|吧|呀|啊|了|失败|没)', raw))


_TIMEOUT = 6.0
_MAX_NODES = 1800
_ROLES = {'TabItem': 'tab', 'RadioButton': 'radio', 'Button': 'button'}
_COUNT = r'[0-9０-９]{1,9}(?:[.．][0-9０-９]{1,2})?[千万]?[+＋]?'
_LABEL = re.compile(rf'({"|".join(_NAMES)})(?:[ 　]*(?:\({_COUNT}\)|（{_COUNT}）|{_COUNT}))?')
_UNSAFE = re.compile(r'permission|授权|权限|允许|submit|reset|href|(?:^|;)\s*(?:aria-)?'
                     r'(?:form|hidden|disabled|required|haspopup|modal|editable|contenteditable)'
                     r'\s*=\s*(?!false(?:;|$)|0(?:;|$))', re.I)
_ERRORS = {
    'E_REVIEW_ACTION': '请单独指定一个网页评价筛选项。',
    'E_REVIEW_WINDOW': '请先将目标浏览器切到前台。',
    'E_REVIEW_DOCUMENT': '无法确认唯一选中的标签和可见的非编辑网页，未操作。',
    'E_REVIEW_CONTROL': '未找到唯一可核验的可见评价筛选控件，未操作。',
    'E_REVIEW_CHANGED': '窗口、标签、网页或筛选控件已变化，已停止。',
    'E_REVIEW_UIA': '无法安全核验网页筛选控件，未操作。',
    'E_REVIEW_TIMEOUT': '浏览器响应超时，未能核实筛选结果，不会重试。',
    'E_REVIEW_UNVERIFIED': '已尝试操作一次，未能核实筛选结果，不会重试。',
    'E_STOPPED': '已停止筛选网页评价。',
}


class _Target(NamedTuple):
    page: tuple
    path: tuple
    label: str
    selectable: bool


def _safe(node, kind, props, pid):
    if (not _live(node, pid) or getattr(node, 'IsRequiredForForm', False) is not False
            or _UNSAFE.search(getattr(node, 'AriaProperties', '') or '')):
        return False
    if kind == 'Document':
        return scroll._safe_region(node, props, document=True)
    role = (node.AriaRole or '').strip().casefold()
    if kind in _ROLES:
        if role not in ('', _ROLES[kind]):
            return False
    elif kind == 'Tab':
        if role not in ('', 'tablist'):
            return False
    elif role not in ('tablist', 'radiogroup'):
        return scroll._safe_region(node, props)
    return (node.GetPropertyValue(props.IsTextEditPatternAvailableProperty) is False
            and node.GetPropertyValue(props.IsValuePatternAvailableProperty) is False)


def _locate(auto, window, key, check, expected=None):
    page, doc, recheck_page = scroll._locate(auto, window, False, check,
                                              expected.page if expected else None, require_scroll=False)
    pid, props = window[1], auto.PropertyId
    if not _safe(doc, 'Document', props, pid):
        raise _Refuse('E_REVIEW_DOCUMENT')
    budget, found = _MAX_NODES, []

    def walk(parent, path):
        nonlocal budget
        check()
        node = parent.GetFirstChildControl()
        while node is not None:
            check()
            budget -= 1
            if budget < 0 or len(path) >= 32:
                raise _Refuse('E_REVIEW_UIA')
            kind = node.ControlTypeName.removesuffix('Control')
            if kind in _ROLES and _safe(node, kind, props, pid):
                check()
                label = node.Name  # Never read body, field, tab-strip or container names.
                match = _LABEL.fullmatch(label) if type(label) is str and len(label) <= 40 else None
                if match and _NAMES[match[1]] == key:
                    found.append((path + ((node, kind),), label))
                    if len(found) > 1:
                        raise _Refuse('E_REVIEW_CONTROL')
            elif (kind in scroll._CONTAINERS or kind == 'Tab') and _safe(node, kind, props, pid):
                walk(node, path + ((node, kind),))
            check()
            node = node.GetNextSiblingControl()

    walk(doc, ())
    if not found:
        raise _Refuse('E_REVIEW_CONTROL')
    path, label = found[0]
    target = path[-1][0]

    def mode():
        selectable = target.GetPropertyValue(props.IsSelectionItemPatternAvailableProperty)
        if selectable is True or (selectable is False and
                                  target.GetPropertyValue(props.IsInvokePatternAvailableProperty) is True):
            return selectable
        raise _Refuse('E_REVIEW_CONTROL')

    ids = tuple((_rid(node), kind) for node, kind in path)
    state = _Target(page, ids, label, mode())
    if (len(set(page[:4]) | {rid for rid, _ in ids}) != 4 + len(ids) or (expected and state != expected)):
        raise _Refuse('E_REVIEW_CHANGED')

    def recheck():
        recheck_page()
        if not _safe(doc, 'Document', props, pid):
            raise _Refuse('E_REVIEW_CHANGED')
        parent = page.document
        for (node, kind), (rid, _) in zip(path, ids):
            check()
            if (node.ControlTypeName.removesuffix('Control') != kind or not _safe(node, kind, props, pid)
                    or _rid(node) != rid or _rid(node.GetParentControl()) != parent):
                raise _Refuse('E_REVIEW_CHANGED')
            parent = rid
        if target.Name != label or mode() != state.selectable:
            raise _Refuse('E_REVIEW_CHANGED')
        check()

    recheck()
    return state, target, recheck


def run(action: dict, stop) -> dict:
    """Reserve at most one dispatch. An Invoke receipt alone never proves success."""
    deadline = time.monotonic() + _TIMEOUT
    lock = threading.Lock()
    closed = attempted = False

    def check():
        if closed or time.monotonic() >= deadline:
            raise _Refuse('E_REVIEW_TIMEOUT')
        if stop():
            raise _Refuse('E_STOPPED')

    def guard():
        check()
        if (win.user32.GetForegroundWindow() != foreground or _foreground(win, binding=True) != window
                or win.user32.GetForegroundWindow() != foreground):
            raise _Refuse('E_REVIEW_CHANGED')
        check()

    def measure(expected=None):
        guard()
        auto = uia.auto
        state, node, recheck = _locate(auto, window, key, check, expected)
        guard()
        if state.selectable:
            pattern = node.GetPattern(auto.PatternId.SelectionItemPattern)
            selected = pattern.IsSelected
            dispatch = pattern.Select
        else:
            selected = False
            dispatch = node.GetPattern(auto.PatternId.InvokePattern).Invoke
        # Pattern lookup can block or leave a detached node readable. Reopen
        # the pinned root and prove uniqueness before using the original pattern.
        guard()
        _, current, _ = _locate(auto, window, key, check, state)
        if state.selectable and (type(selected) is not bool or pattern.IsSelected is not selected
                                 or current.GetPropertyValue(auto.PropertyId.SelectionItemIsSelectedProperty) is not selected):
            raise _Refuse('E_REVIEW_CHANGED')
        recheck()
        guard()
        return state, dispatch, selected

    def work():
        nonlocal attempted
        try:
            state, dispatch, selected = measure()
            if not selected:
                if not callable(dispatch):
                    raise _Refuse('E_REVIEW_CONTROL')
                with lock:  # A timed-out worker can remain queued; never hold this across COM.
                    if closed or attempted or time.monotonic() >= deadline:
                        raise _Refuse('E_REVIEW_TIMEOUT')
                    attempted = True
                if dispatch(waitTime=0) is not True or not state.selectable or not measure(state)[2]:
                    raise _Refuse('E_REVIEW_UNVERIFIED')
            return ''
        except _Refuse as exc:
            return exc.args[0].replace('E_SCROLL_', 'E_REVIEW_')
        except Exception:
            return 'E_REVIEW_UIA'  # No provider errors, labels or controls leave the worker.

    try:
        if (type(action) is not dict or set(action) != {'action', 'filter'}
                or any(type(v) is not str for v in action.values())
                or action['action'] != 'browser_review' or action['filter'] not in LABELS):
            raise _Refuse('E_REVIEW_ACTION')
        key = action['filter']
        check()
        win, uia = _backend()
        foreground = win.user32.GetForegroundWindow()
        try:
            window = _foreground(win, binding=True)
        except Exception:
            raise _Refuse('E_REVIEW_WINDOW') from None
        guard()
        try:
            code = uia._run_in_uia_thread(work, timeout=deadline - time.monotonic())
        finally:
            with lock:
                closed = True
        if stop():
            raise _Refuse('E_STOPPED')
        if time.monotonic() >= deadline:
            raise _Refuse('E_REVIEW_TIMEOUT')
        if code == '':
            return dict(ok=True, verified=True, attempted=attempted,
                        detail=f'已核实网页的“{LABELS[key]}”筛选项处于选中状态。')
    except _Refuse as exc:
        code = exc.args[0]
    except Exception as exc:
        code = ('E_REVIEW_TIMEOUT' if isinstance(exc, TimeoutError) or getattr(exc, 'code', '') == 'uia_timeout'
                else 'E_REVIEW_UIA')
    if attempted and code not in ('E_REVIEW_TIMEOUT', 'E_STOPPED'):
        code = 'E_REVIEW_UNVERIFIED'
    if type(code) is not str or code not in _ERRORS:
        code = 'E_REVIEW_UIA'
    result = dict(ok=False, verified=False, attempted=attempted, error_code=code, detail=_ERRORS[code])
    if code == 'E_STOPPED':
        result['cancelled'] = True
        if attempted:
            result['detail'] += _ERRORS['E_REVIEW_UNVERIFIED']
    return result
