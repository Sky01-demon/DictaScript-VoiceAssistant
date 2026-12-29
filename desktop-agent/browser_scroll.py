"""One vertical UIA scroll to a named edge. No input, focus change or fallback."""
from __future__ import annotations

import re
import threading
import time
import unicodedata
from typing import NamedTuple

from page_export import _backend, _foreground


_PREFIX = (r'(?:(?:可以|好的?|那就),?)?(?:现在,?)?'
           r'(?:(?:不是,?)?你?(?:能不能|可不可以)|请你?|麻烦你?|我让你|你)?'
           r',?(?:帮我|替我|给我)?')
_SCOPE = (r'(?:(?:当前(?:这个)?|这个|这一个|本|此)的?)?(?:网页|页面|(?:(?:网页|页面)的)?评论(?:区|列表)?)'
          r'|(?:当前|本|此|这一?)页')
_BOTTOM = r'最?底(?:部|端|下)?|最下(?:面|方|边|端)|最低(?:处|端)?|页底|末尾|结尾|最后(?:面)?'
_TOP = r'最?顶(?:部|端|上)?|最上(?:面|方|边|端)|最高(?:处|端)?|页首|页顶|开头'
_ADVERB = r'(?:直接|一下子|一次性|一直|一口气|继续|再)'
# Match the entire utterance. ASR repairs are restricted to known slots; never
# delete arbitrary words around a target or infer the direction from “到头”.
_COMMAND = re.compile(
    rf'{_PREFIX}(?:继续滚动?,?)?(?:{_ADVERB},?)?'
    rf'(?:(?:把我把|把|将)?(?P<before>{_SCOPE}),?)?'
    rf'(?:帮我|给我)?(?:{_ADVERB},?){{0,2}}(?:[往向朝]?(?P<direction>[上下]))?'
    rf'(?P<verb>滚动?|滑动?|拉动?|翻动?|回)(?:,?(?P=verb))?(?:到|至)'
    rf'(?:(?P<after>{_SCOPE})的?)?(?:(?P<bottom>{_BOTTOM})|(?P<top>{_TOP})|头)'
    rf'(?P<repeat>,?(?:帮我|给我)?一直[往向朝]下滚动?,?(?:滚动?)?到(?:{_BOTTOM}))?'
    r'(?P<last>,?让我看(?:一下|看)?最后的)?(?:吧|啊|呀|好吗)?[。.!?]?')


def _normalize(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)) if isinstance(text, str) else ''


def parse_command(text: str) -> dict | None:
    """Recognize one explicit edge, not a partial request, report or negation."""
    if not isinstance(text, str) or len(text) > 160:
        return None
    raw = _normalize(text)
    match = _COMMAND.fullmatch(raw)
    if not match or (match['before'] and match['after']):
        return None
    if raw.endswith('?') and not re.search('能不能|可不可以', raw):
        return None
    direction = '下' if match['bottom'] else '上' if match['top'] else match['direction']
    if (not direction or match['direction'] not in (None, direction)
            or direction != '下' and (match['repeat'] or match['last'])):
        return None
    scope = match['before'] or match['after'] or ''
    return {'action': 'browser_scroll_end', 'scope': 'comments' if '评论' in scope else 'page',
            'edge': 'bottom' if direction == '下' else 'top'}


# Ordinary directional wheel steps still belong to the existing local router.
# Never let a fragment such as “继续滚” or feedback share that fallback.
_STEPS = re.compile(
    r'(?:(?:现在|请你?|麻烦你?|你|帮我|给我|再|继续|然后|接着),?){0,5}'
    r'(?:(?:鼠标滚轮)?(?:[往向朝][上下左右]|[上下])(?:滚动?|滑动?|翻|拉)(?:网页|页面)?'
    r'(?:[0-9零〇一二两三四五六七八九十百千]+[格行页下次]?|一点|一下|少许|一些)?'
    r'|多拉一点慢慢滚动)(?:吧|啊|呀)?[。.!]?')


def mentions(text: str) -> bool:
    """Clarification guard only; this predicate never authorizes scrolling."""
    raw = _normalize(text)
    if (not raw or _STEPS.fullmatch(raw)
            or re.match(r'^(?:请你?|帮我|给我|你|现在){0,5}(?:输入|打字|键入|搜索|翻译|type)', raw, re.I)):
        return False
    return bool(re.search(r'滚|滑动|拉动|[上下左右][拉滑翻]|[拉滑翻](?:到|至|一[点下]|[上下])'
                          r'|(?:评论|网页|页面).*(?:[拉滑翻]|底部|最底|顶部|最上|最下|到头)'
                          r'|(?:回到?|没到|不到)(?:网页|页面|评论区?)?(?:最?[顶底]|最[上下低高]|开头|末尾)', raw))


_TIMEOUT = 6.0
_MAX_NODES = 1800
_CONTAINERS = {'Pane', 'Group', 'Custom'}
_LABELS = {'评论', '评论区', '评论列表', '全部评论'}
_ERRORS = {
    'E_SCROLL_ACTION': '请指定将当前网页或评论区滚到顶部或底部。',
    'E_SCROLL_WINDOW': '请先把目标浏览器切到前台，再发出滚动指令。',
    'E_SCROLL_CHANGED': '浏览器窗口、选中标签、网页或滚动区域已变化，已停止。',
    'E_SCROLL_DOCUMENT': '无法确认唯一选中的标签和可见网页，请退出分屏或编辑模式后重试。',
    'E_SCROLL_COMMENTS': '未能确认唯一、可见且可滚动的评论区，没有改滚整个网页。',
    'E_SCROLL_PATTERN': '当前区域没有可核验的垂直滚动位置，未滚动。',
    'E_SCROLL_UIA': '无法安全核验浏览器的滚动区域，未滚动。',
    'E_SCROLL_TIMEOUT': '浏览器响应超时，无法核实滚动结果，不会重试。',
    'E_SCROLL_UNVERIFIED': '已尝试滚动一次，未能核实到达指定位置，不会重试。',
    'E_STOPPED': '已停止，不会继续滚动。',
}


class _Refuse(Exception):
    pass


class _Target(NamedTuple):
    root: tuple
    strip: tuple
    tab: tuple
    document: tuple
    comments: tuple


def _rid(node):
    value = tuple(node.GetRuntimeId() or ())
    if not 0 < len(value) <= 32 or any(type(i) is not int for i in value):
        raise _Refuse('E_SCROLL_CHANGED')
    return value


def _live(node, pid):
    return (node.ProcessId == pid and node.IsOffscreen is False and node.IsPassword is False
            and node.IsEnabled is True)


def _safe_region(node, props, *, document=False):
    # Whitelist structural roles. Never inspect a Value, TextPattern, form,
    # list item, nested document, or the name of a title/tab/document.
    roles = ('', 'document', 'webarea', 'rootwebarea') if document else (
        '', 'region', 'group', 'generic', 'section', 'main', 'article', 'complementary')
    return ((node.AriaRole or '').strip().casefold() in roles
            and node.GetPropertyValue(props.IsTextEditPatternAvailableProperty) is False
            and node.GetPropertyValue(props.IsValuePatternAvailableProperty) is False)


def _position(pattern):
    if pattern is None or pattern.VerticallyScrollable is not True:
        raise _Refuse('E_SCROLL_PATTERN')
    value = pattern.VerticalScrollPercent
    if type(value) not in (float, int) or not 0 <= value <= 100:
        raise _Refuse('E_SCROLL_PATTERN')
    return value


def _locate(auto, window, comments, check, expected=None, *, require_scroll=True, document_check=None):
    """Reopen the pinned root; only visit chrome and structural containers."""
    check()
    hwnd, pid = window
    root = auto.ControlFromHandle(hwnd)
    if root is None or root.NativeWindowHandle != hwnd or not _live(root, pid):
        raise _Refuse('E_SCROLL_CHANGED')
    props = auto.PropertyId
    budget = _MAX_NODES

    def children(parent, depth=1):
        nonlocal budget
        check()
        node = parent.GetFirstChildControl()
        while node is not None:
            check()
            budget -= 1
            if budget < 0 or depth > 32:
                raise _Refuse('E_SCROLL_UIA')
            yield node, node.ControlTypeName.removesuffix('Control')
            check()
            node = node.GetNextSiblingControl()

    strips, tabs, docs = [], [], []

    def chrome(parent, depth=1, toolbar=False):
        for node, kind in children(parent, depth):
            if kind == 'TabItem':  # orphan, outside a browser tab strip
                raise _Refuse('E_SCROLL_DOCUMENT')
            if kind not in _CONTAINERS and kind not in ('Tab', 'Document', 'TitleBar', 'ToolBar'):
                continue
            if not _live(node, pid):
                continue
            if kind == 'Tab':
                strips.append(node)
            elif kind == 'Document':
                if not toolbar:
                    docs.append(node)
            else:
                chrome(node, depth + 1, toolbar or kind in ('TitleBar', 'ToolBar'))

    chrome(root)
    if len(strips) != 1 or len(docs) != 1:
        raise _Refuse('E_SCROLL_DOCUMENT')
    strip, doc = strips[0], docs[0]
    for item, kind in children(strip):
        if kind != 'TabItem':
            continue
        if item.ProcessId != pid or item.GetPropertyValue(props.IsSelectionItemPatternAvailableProperty) is not True:
            raise _Refuse('E_SCROLL_DOCUMENT')
        selected = item.GetPropertyValue(props.SelectionItemIsSelectedProperty)
        if type(selected) is not bool:
            raise _Refuse('E_SCROLL_DOCUMENT')
        if selected:
            tabs.append(item)
    def safe_doc():
        if document_check is not None:
            return document_check(doc,props)
        return _safe_region(doc,props,document=True)

    if len(tabs) != 1 or not _live(tabs[0], pid) or not safe_doc():
        raise _Refuse('E_SCROLL_DOCUMENT')
    tab = tabs[0]
    base = (_rid(root), _rid(strip), _rid(tab), _rid(doc))
    if len(set(base)) != len(base) or (expected and expected[:4] != base):
        raise _Refuse('E_SCROLL_CHANGED')
    found = []

    def regions(parent, depth=1):
        for node, kind in children(parent, depth):
            if kind not in _CONTAINERS or not _live(node, pid) or not _safe_region(node, props):
                continue
            if node.GetPropertyValue(props.IsScrollPatternAvailableProperty) is True:
                check()
                if node.Name in _LABELS:
                    found.append(node)
            regions(node, depth + 1)

    if comments:
        regions(doc)
        if len(found) != 1:
            raise _Refuse('E_SCROLL_COMMENTS')
        target = found[0]
    else:
        target = doc
    identity = _Target(*base, _rid(target) if comments else ())
    if identity.comments in base or (expected and identity != expected):
        raise _Refuse('E_SCROLL_CHANGED')

    def recheck():
        check()
        if (root.NativeWindowHandle != hwnd or not _live(root, pid) or not _live(strip, pid)
                or not _live(tab, pid) or not _live(doc, pid) or not safe_doc()
                or tuple(map(_rid, (root, strip, tab, doc))) != base
                or _rid(tab.GetParentControl()) != identity.strip
                or tab.GetPropertyValue(props.SelectionItemIsSelectedProperty) is not True):
            raise _Refuse('E_SCROLL_CHANGED')
        if comments and (not _live(target, pid) or _rid(target) != identity.comments
                         or not _safe_region(target, props) or target.Name not in _LABELS):
            raise _Refuse('E_SCROLL_CHANGED')
        if require_scroll and target.GetPropertyValue(props.IsScrollPatternAvailableProperty) is not True:
            raise _Refuse('E_SCROLL_PATTERN')
        check()

    recheck()
    return identity, target, recheck


def run(action: dict, stop) -> dict:
    """Perform at most one SetScrollPercent and verify the same live target."""
    deadline = time.monotonic() + _TIMEOUT
    closed = attempted = False
    lock = threading.Lock()

    def check():
        if closed or time.monotonic() >= deadline:
            raise _Refuse('E_SCROLL_TIMEOUT')
        if stop():
            raise _Refuse('E_STOPPED')

    def guard():
        check()
        if (win.user32.GetForegroundWindow() != foreground or _foreground(win, binding=True) != window
                or win.user32.GetForegroundWindow() != foreground):
            raise _Refuse('E_SCROLL_CHANGED')
        check()

    def measure(expected=None):
        guard()
        state, target, recheck = _locate(uia.auto, window, comments, check, expected)
        guard()
        pattern = target.GetPattern(uia.auto.PatternId.ScrollPattern)
        before = _position(pattern)
        # Pattern lookup may block or leave detached controls readable. A new
        # walk must still prove uniqueness under the original window and tab.
        guard()
        _locate(uia.auto, window, comments, check, state)
        if _position(pattern) != before:
            raise _Refuse('E_SCROLL_CHANGED')
        recheck()
        guard()
        return state, pattern, before

    def work():
        nonlocal attempted
        try:
            state, pattern, before = measure()
            if before != edge:
                # A timeout does not dequeue the STA task. Reserve the only
                # dispatch atomically, but never hold the lock across COM.
                with lock:
                    if closed or attempted or time.monotonic() >= deadline:
                        raise _Refuse('E_SCROLL_TIMEOUT')
                    attempted = True
                if pattern.SetScrollPercent(-1.0, edge, waitTime=0) is not True:
                    raise _Refuse('E_SCROLL_UNVERIFIED')
                _, _, after = measure(state)
                if after != edge:
                    raise _Refuse('E_SCROLL_UNVERIFIED')
            return ''
        except _Refuse as exc:
            return exc.args[0]
        except Exception:
            return 'E_SCROLL_UIA'  # provider strings and controls never leave the STA

    try:
        if (type(action) is not dict or set(action) != {'action', 'scope', 'edge'}
                or any(type(v) is not str for v in action.values()) or action['action'] != 'browser_scroll_end'
                or action['scope'] not in ('page', 'comments') or action['edge'] not in ('bottom', 'top')):
            raise _Refuse('E_SCROLL_ACTION')
        comments = action['scope'] == 'comments'
        edge = 100.0 if action['edge'] == 'bottom' else 0.0
        check()
        win, uia = _backend()
        foreground = win.user32.GetForegroundWindow()
        try:
            # When the assistant is in front, binding=True requires agreement
            # between the immediately underlying browser and work_hwnd().
            window = _foreground(win, binding=True)
        except Exception:
            raise _Refuse('E_SCROLL_WINDOW') from None
        guard()
        try:
            code = uia._run_in_uia_thread(work, timeout=deadline - time.monotonic())
        finally:
            with lock:
                closed = True
        if stop():
            raise _Refuse('E_STOPPED')
        if time.monotonic() >= deadline:
            raise _Refuse('E_SCROLL_TIMEOUT')
        if code == '':
            subject = '评论区' if comments else '网页'
            position = '底部' if edge else '顶部'
            return {'ok': True, 'verified': True, 'attempted': attempted,
                    'detail': f'已核实{subject}位于当前已加载内容的{position}。动态加载的内容可能还会增加。'}
    except _Refuse as exc:
        code = exc.args[0]
    except Exception as exc:
        code = ('E_SCROLL_TIMEOUT' if isinstance(exc, TimeoutError) or getattr(exc, 'code', '') == 'uia_timeout'
                else 'E_SCROLL_UIA')
    if attempted and code not in ('E_SCROLL_TIMEOUT', 'E_STOPPED'):
        code = 'E_SCROLL_UNVERIFIED'
    result = {'ok': False, 'verified': False, 'attempted': attempted, 'error_code': code,
              'detail': _ERRORS[code]}
    if code == 'E_STOPPED':
        result['cancelled'] = True
    return result
