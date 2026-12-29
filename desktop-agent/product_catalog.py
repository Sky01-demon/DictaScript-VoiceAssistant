"""Read-only product-link discovery. Only the UIA worker sees browser values.

The caller owns approval and expiry. Its opaque token can be checked repeatedly
within that batch; it never contains an address, a control, or a page field.
"""
from __future__ import annotations

import hashlib
import re
import threading
import time
import weakref
from typing import NamedTuple

import browser_scroll as scroll
import browser_tab
import page_export
from page_export import _backend, _foreground
from product_links import normalize


_TIMEOUT = 8.0
_MAX_NODES = 5000
_MAX_URL = 4096
_CHROME = {'Pane', 'Group', 'Custom', 'TitleBar', 'ToolBar'}
_STRUCTURE = {'Pane', 'Group', 'Custom', 'List', 'ListItem', 'Table', 'DataItem'}
_ROLES = {'', 'region', 'group', 'generic', 'section', 'main', 'article', 'complementary',
          'list', 'listitem', 'table', 'rowgroup', 'row', 'cell', 'heading', 'navigation'}
_UNSAFE = re.compile(r'(?:^|;)\s*(?:aria-)?(?:hidden|disabled|form|required|editable|contenteditable|modal)'
                     r'\s*=\s*(?!(?:false|0)\s*(?:;|$))', re.I)
_LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
_SOURCE = re.compile(rf'(?P<scheme>https://)?(?P<host>(?:{_LABEL}\.)+{_LABEL})(?::443)?(?:[/?#].*)?',
                     re.I | re.ASCII)
_ERRORS = {
    'E_CATALOG_LIMIT': '请指定一到十个商品。',
    'E_CATALOG_WINDOW': '请先将目标浏览器切到前台。',
    'E_CATALOG_DOCUMENT': '无法确认唯一选中的标签和可见的非编辑网页。',
    'E_CATALOG_SOURCE': '无法核实当前网页的安全来源，请退出地址栏编辑后重试。',
    'E_CATALOG_CHANGED': '浏览器窗口、标签、网页或商品列表已变化，请重新确认。',
    'E_CATALOG_EMPTY': '当前网页没有可安全核验的可见商品链接。',
    'E_CATALOG_UIA': '无法安全核验当前网页的商品链接。',
    'E_CATALOG_TIMEOUT': '读取商品链接超时，请等页面稳定后重试。',
    'E_STOPPED': '已停止读取商品链接。',
}


class _Refuse(Exception):
    pass


class _Token:
    __slots__ = ('__weakref__',)


class _Snapshot(NamedTuple):
    limit: int
    window: tuple
    page: tuple
    address: tuple
    source: bytes
    products: bytes


_tokens = weakref.WeakKeyDictionary()
_lock = threading.Lock()


def _digest(values):
    # Length-prefix each entry: order, boundaries and the undisplayed tail count.
    digest = hashlib.sha256()
    for value in values:
        raw = value.encode('utf-8')
        digest.update(len(raw).to_bytes(4, 'big'))
        digest.update(raw)
    return digest.digest()


def _visible(node, pid):
    return (scroll._live(node, pid) and getattr(node, 'IsRequiredForForm', False) is False
            and not _UNSAFE.search(getattr(node, 'AriaProperties', '') or ''))


def _document(node,props):
    # Some browser providers also expose the document URL via a read-only
    # ValuePattern. A writable/unknown value or a text editor is never safe.
    if scroll._safe_region(node,props,document=True):
        return True
    return ((node.AriaRole or '').strip().casefold() in ('document','webarea','rootwebarea','')
            and node.GetPropertyValue(props.IsTextEditPatternAvailableProperty) is False
            and node.GetPropertyValue(props.IsValuePatternAvailableProperty) is True
            and getattr(props,'ValueIsReadOnlyProperty',None) is not None
            and node.GetPropertyValue(props.ValueIsReadOnlyProperty) is True)


def _safe(node, kind, props, pid):
    if not _visible(node, pid) or node.GetPropertyValue(props.IsTextEditPatternAvailableProperty) is not False:
        return False
    role = (node.AriaRole or '').strip().casefold()
    if kind == 'Hyperlink':
        return role in ('', 'link', 'hyperlink')
    return (role in _ROLES and getattr(node, 'IsKeyboardFocusable', False) is False
            and node.GetPropertyValue(props.IsValuePatternAvailableProperty) is False)


def _walk(root, check, descend):
    """Bounded, structural traversal. Yield leaves only; never use aggregate text."""
    remaining = _MAX_NODES

    def visit(parent, path):
        nonlocal remaining
        check()
        node = parent.GetFirstChildControl()
        while node is not None:
            check()
            remaining -= 1
            if remaining < 0 or len(path) >= 32:
                raise _Refuse('E_CATALOG_UIA')
            kind = node.ControlTypeName.removesuffix('Control')
            if descend(node, kind):
                yield from visit(node, path + ((node, kind, scroll._rid(node)),))
            else:
                yield node, kind, path
            check()
            node = node.GetNextSiblingControl()

    yield from visit(root, ())


def _origin(value):
    if (type(value) is not str or not 0 < len(value) <= _MAX_URL or not value.isprintable()
            or '\\' in value or any(c.isspace() for c in value)):
        raise _Refuse('E_CATALOG_SOURCE')
    match = _SOURCE.fullmatch(value)
    if not match or len(match['host']) > 253:
        raise _Refuse('E_CATALOG_SOURCE')
    return match['host'].lower(), bool(match['scheme'])


def _address(auto, window, image, page, doc, check, verify):
    hwnd, pid = window
    props = auto.PropertyId
    verify()
    root = auto.ControlFromHandle(hwnd)
    if (root.NativeWindowHandle != hwnd or not _visible(root, pid) or scroll._rid(root) != page.root):
        raise _Refuse('E_CATALOG_CHANGED')

    def chrome(node, kind):
        return kind in _CHROME and _visible(node, pid)

    bars = []
    for node, kind, path in _walk(root, check, chrome):
        if (kind == 'Edit' and any(k == 'ToolBar' for _, k, _ in path)
                and _visible(node, pid) and browser_tab._address(node, image)):
            bars.append((node, path))
    if len(bars) != 1:
        raise _Refuse('E_CATALOG_SOURCE')
    bar, path = bars[0]
    rid = scroll._rid(bar)

    def ready():
        verify()
        parent = page.root
        for ancestor, kind, identity in path:
            if (not chrome(ancestor, kind) or ancestor.ControlTypeName.removesuffix('Control') != kind
                    or scroll._rid(ancestor) != identity or scroll._rid(ancestor.GetParentControl()) != parent):
                raise _Refuse('E_CATALOG_CHANGED')
            parent = identity
        if (rid in page[:4] or not _visible(bar, pid) or bar.HasKeyboardFocus is not False
                or bar.ControlTypeName.removesuffix('Control') != 'Edit' or not browser_tab._address(bar, image)
                or scroll._rid(bar) != rid or scroll._rid(bar.GetParentControl()) != parent
                or bar.GetPropertyValue(props.IsValuePatternAvailableProperty) is not True):
            raise _Refuse('E_CATALOG_SOURCE')
        check()

    ready()
    pattern = bar.GetPattern(auto.PatternId.ValuePattern)
    ready()
    raw = pattern.Value
    ready()
    host, explicit = _origin(raw)
    if explicit:
        return rid, raw, bar
    # Only accept an explicit URL from the non-editable document's UIA Value property.
    # Never infer a scheme, use a title, or consult a document's legacy text.
    source = doc.GetPropertyValue(props.ValueValueProperty)
    ready()
    if _origin(source) != (host, True):
        raise _Refuse('E_CATALOG_SOURCE')
    return rid, source, bar


def _collect(auto, window, check, guard, limit, expected):
    pid, props = window[1], auto.PropertyId
    guard()
    image = page_export._image(window[0])

    def locate(pinned):
        guard()
        page, doc, recheck = scroll._locate(auto, window, False, check, pinned,
                                           require_scroll=False, document_check=_document)

        def verify():
            recheck()
            if not _visible(doc, pid):
                raise _Refuse('E_CATALOG_DOCUMENT')
            guard()

        address, source, bar = _address(auto, window, image, page, doc, check, verify)

        def verify_source():
            verify()
            if bar.HasKeyboardFocus is not False or not _visible(bar, pid) or scroll._rid(bar) != address:
                raise _Refuse('E_CATALOG_CHANGED')

        return page, doc, verify_source, address, source

    page, doc, verify, address, source = locate(expected.page if expected else None)
    origin = _digest((source,))
    if expected and (address != expected.address or origin != expected.source):
        raise _Refuse('E_CATALOG_CHANGED')

    def structural(node, kind):
        return kind in _STRUCTURE and _safe(node, kind, props, pid)

    def link_value(node, path):
        rid = scroll._rid(node)

        def ready():
            verify()
            parent = page.document
            for part, kind, identity in path + ((node, 'Hyperlink', rid),):
                check()
                if (identity in page[:4] or identity == address or scroll._rid(part) != identity
                        or scroll._rid(part.GetParentControl()) != parent or not _safe(part, kind, props, pid)
                        or part.ControlTypeName.removesuffix('Control') != kind):
                    raise _Refuse('E_CATALOG_CHANGED')
                parent = identity
            guard()

        for legacy in (False, True):
            available = (props.IsLegacyIAccessiblePatternAvailableProperty if legacy
                         else props.IsValuePatternAvailableProperty)
            if node.GetPropertyValue(available) is not True:
                continue
            ready()
            pattern_id = auto.PatternId.LegacyIAccessiblePattern if legacy else auto.PatternId.ValuePattern
            pattern = node.GetPattern(pattern_id)
            if pattern is None or (not legacy and getattr(pattern, 'IsReadOnly', True) is not True):
                return None
            ready()  # Pattern lookup can block while the foreground or tab changes.
            href = pattern.Value
            ready()
            if type(href) is str and href:
                return normalize(source, href) if len(href) <= _MAX_URL else None
        return None

    urls = {}
    for node, kind, path in _walk(doc, check, structural):
        if kind == 'Hyperlink' and _safe(node, kind, props, pid):
            url = link_value(node, path)
            if type(url) is str and 0 < len(url) <= _MAX_URL:
                urls[url] = None

    # A detached document may still answer COM calls. Reopen the pinned root
    # and require the same unique tab, document, toolbar and source again.
    _, _, _, final_address, final_source = locate(page)
    state = _Snapshot(limit, window, page, address, origin, _digest(urls))
    if (address != final_address or source != final_source or (expected and expected != state)):
        raise _Refuse('E_CATALOG_CHANGED')
    if not urls:
        raise _Refuse('E_CATALOG_EMPTY')
    guard()
    return state, tuple(urls)[:limit], len(urls) > limit


def scan(limit: int, stop, *, expected=None) -> dict:
    """Preview up to limit links, or verify the complete ordered batch again."""
    deadline = time.monotonic() + _TIMEOUT
    closed = threading.Event()

    def active():
        if closed.is_set() or time.monotonic() >= deadline:
            raise _Refuse('E_CATALOG_TIMEOUT')
        if stop():
            raise _Refuse('E_STOPPED')

    def check():
        active()
        if win.user32.GetForegroundWindow() != foreground:
            raise _Refuse('E_CATALOG_CHANGED')

    def guard():
        check()
        if _foreground(win, binding=True) != window:
            raise _Refuse('E_CATALOG_CHANGED')
        check()

    def work():
        try:
            guard()
            return _collect(uia.auto, window, check, guard, limit, pinned), ''
        except _Refuse as exc:
            return None, exc.args[0]
        except scroll._Refuse as exc:
            return None, 'E_CATALOG_CHANGED' if pinned or exc.args[0] == 'E_SCROLL_CHANGED' else 'E_CATALOG_DOCUMENT'
        except Exception:
            return None, 'E_CATALOG_UIA'  # Never transport a provider exception off the STA.

    try:
        if type(limit) is not int or not 1 <= limit <= 10:
            raise _Refuse('E_CATALOG_LIMIT')
        pinned = None
        if expected is not None:
            with _lock:
                pinned = _tokens.get(expected) if type(expected) is _Token else None
            if not pinned or pinned.limit != limit:
                raise _Refuse('E_CATALOG_CHANGED')
        active()
        win, uia = _backend()
        foreground = win.user32.GetForegroundWindow()
        try:
            window = _foreground(win, binding=True)
        except Exception:
            raise _Refuse('E_CATALOG_WINDOW') from None
        if pinned and pinned.window != window:
            raise _Refuse('E_CATALOG_CHANGED')
        check()
        try:
            result, code = uia._run_in_uia_thread(work, timeout=deadline - time.monotonic())
        finally:
            closed.set()  # The backend may leave timed-out work queued.
        if stop():
            raise _Refuse('E_STOPPED')
        if time.monotonic() >= deadline:
            raise _Refuse('E_CATALOG_TIMEOUT')
        if not code:
            if win.user32.GetForegroundWindow() != foreground or _foreground(win, binding=True) != window:
                raise _Refuse('E_CATALOG_CHANGED')
            state, urls, more = result
            if expected is None:
                expected = _Token()
                with _lock:
                    _tokens[expected] = state
            return {'ok': True, 'target': expected, 'urls': urls, 'more': more}
    except _Refuse as exc:
        code = exc.args[0]
    except Exception as exc:
        code = ('E_CATALOG_TIMEOUT' if isinstance(exc, TimeoutError) or getattr(exc, 'code', '') == 'uia_timeout'
                else 'E_CATALOG_UIA')
    return {'ok': False, 'error_code': code, 'detail': _ERRORS[code]}
