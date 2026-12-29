"""One-shot, foreground-only browser tab close. No keys, clicks or page text.

The caller keeps the opaque token in memory across approval, never in a plan.
Only the shared UIA worker sees live controls or the address-bar value.
"""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import unicodedata
import weakref
from typing import NamedTuple

import host_window
from page_export import _CHROMIUM, _backend, _behind_bar, _cloaked, _image, _Error


_CURRENT = r'(?:当前(?:这个)?|这一个|这个|本|此)的?'
_OBJECT = (rf'(?:标签页|选项卡|(?:浏览器的?{_CURRENT}|{_CURRENT}(?:浏览器的?)?)(?:标签页?|选项卡|页面|网页)'
           rf'|(?:{_CURRENT})?百度的?(?:标签页?|页面|网页))')
_VERB = r'(?:关闭|关掉|关一下|关了|关)'
_COMMAND = re.compile(
    rf'(?:现在,?)?(?:你,?)?(?:(?:请你?|麻烦你?),?)?(?:帮我|替我|给我)?'
    rf'(?:{_VERB}{_OBJECT}|(?:把|将){_OBJECT}{_VERB})'
    r'(?:吧)?(?:,?不要关闭整个窗口)?[。.!]?')


def parse_command(text: str) -> dict | None:
    if not isinstance(text, str) or len(text) > 100:
        return None
    text = re.sub(r'\s+', '', unicodedata.normalize('NFKC', text))
    if _COMMAND.fullmatch(text):
        return {'action': 'browser_tab_close', 'site': 'baidu' if '百度' in text else ''}
    return None


def mentions(text: str) -> bool:
    """A clarification guard, never authority to close anything."""
    if not isinstance(text, str):
        return False
    text = re.sub(r'\s+', '', text)
    # A page can provide context for a separate button, not itself be the
    # object being closed. Do not conflate the two.
    if (re.search(r'点(?:击|一下)?(?:左|右)上角的?关闭(?:按钮)?[。！!]?$', text)
            and not re.search(r'标签|选项卡|百度|关(?:掉|闭)?(?:这个|当前)?(?:页面|网页)', text)):
        return False
    return bool(re.search(r'关(?!于|系|键|联|注)|退出|删掉|删除|移除|合上|close', text, re.I)
                and re.search(r'标签|标[题千迁前牵]页|选项卡|网页|页面|这(?:一)?页|当前页|百度|tab', text, re.I))


def enabled(cfg):
    safety = (cfg or {}).get('safety') or {}
    allowed = safety.get('allowed_actions')
    blocked = {re.sub(r'\s+', '', str(k)).lower().replace('control','ctrl') for k in safety.get('blocked_hotkeys') or ()}
    return (safety.get('allow_browser_tab_close', True) is True and 'ctrl+w' not in blocked
            and (allowed is None or {'press','hotkey'} <= set(allowed)))


_TIMEOUT = 5.0
_MAX_NODES = 1000
_SESSION_KEY = os.urandom(16)
_MESSAGES = {
    'E_TAB_ACTION': '未锁定本次授权的浏览器标签页，请重新发出指令。',
    'E_TAB_WINDOW': '请先将需要关闭的浏览器标签页切到前台。',
    'E_TAB_CHANGED': '浏览器窗口或选中标签页已变化，已停止。',
    'E_TAB_SITE': '请先切回百度标签页，再说关掉这个标签页。',
    'E_TAB_LAST': '无法确认还有其他标签页。为避免关闭整个浏览器窗口，未执行操作。',
    'E_TAB_BUTTON': '未找到可核验的标签页关闭按钮，未执行操作。',
    'E_TAB_UIA': '无法安全核验当前浏览器标签页，未执行操作。',
    'E_TAB_TIMEOUT': '浏览器控件响应超时，已停止，不会重试。',
    'E_TAB_UNVERIFIED': '未能核实原标签页已关闭，请手动检查，不会重试。',
    'E_STOPPED': '已停止关闭标签页。',
}


class _Refuse(Exception):
    pass


class _State(NamedTuple):
    window: tuple
    root: tuple
    strip: tuple
    tab: tuple
    tabs: frozenset
    button: tuple
    address: tuple


class _Token:
    __slots__ = ('__weakref__',)


# Cancelled approvals disappear with their tokens. Never deserialize a target.
_tokens = weakref.WeakKeyDictionary()
_token_lock = threading.Lock()


def _foreground(win):
    user = win.user32
    fg = int(user.GetForegroundWindow() or 0)
    hwnd = fg
    if fg and host_window.is_bar(fg, win._window_pid(fg)):
        try:
            hwnd = _behind_bar(win, None, binding=True)
        except _Error:
            raise _Refuse('E_TAB_WINDOW') from None
    pid = win._window_pid(hwnd) if hwnd else 0
    if (not pid or host_window.is_self(pid, hwnd) or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd)
            or not user.IsWindowEnabled(hwnd) or not win._is_alt_tab_window(hwnd) or _cloaked(hwnd)):
        raise _Refuse('E_TAB_WINDOW')
    cls, image = win._class_name(hwnd), _image(hwnd)
    if not ((cls == 'Chrome_WidgetWin_1' and image in _CHROMIUM)
            or (cls == 'MozillaWindowClass' and image == 'firefox.exe')):
        raise _Refuse('E_TAB_WINDOW')
    if (user.GetForegroundWindow() != fg or win._window_pid(hwnd) != pid
            or (hwnd != fg and not host_window.is_bar(fg, win._window_pid(fg)))):
        raise _Refuse('E_TAB_CHANGED')
    return hwnd, pid, image


# The unfocused omnibox may elide https://. Match the whole authority, not a
# substring or a title. No userinfo, escapes in the host, or alternate schemes.
_BAIDU = re.compile(r'(?:https?://)?(?P<host>(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)*baidu\.com)'
                    r'(?::(?P<port>[0-9]{1,5}))?(?:[/?#].*)?', re.I | re.ASCII)


def _baidu(value):
    if (type(value) is not str or len(value) > 8192 or not value.isprintable()
            or '\\' in value or re.search(r'\s', value)):
        return False
    match = _BAIDU.fullmatch(value)
    return bool(match and len(match['host']) <= 253 and 0 < int(match['port'] or 443) <= 65535)


def _address(node, image):
    if image == 'firefox.exe':
        return node.AutomationId in ('urlbar', 'urlbar-input')
    return node.AutomationId == 'addressEditBox' or node.ClassName == 'OmniboxViewViews'


def _close_button(node):
    name = node.Name
    return (name in ('关闭标签页', '关闭标签', '关闭选项卡', 'Close tab', 'Close Tab')
            or (name in ('关闭', 'Close') and (node.ClassName == 'TabCloseButton'
                                            or node.AutomationId in ('TabCloseButton', 'tab-close-button'))))


def _rid(node):
    value = tuple(node.GetRuntimeId() or ())
    if not 0 < len(value) <= 32 or any(type(i) is not int for i in value):
        raise _Refuse('E_TAB_UIA')
    return value


def _live(node, pid):
    return node.ProcessId == pid and not node.IsPassword and not node.IsOffscreen and node.IsEnabled


def _scan(auto, window, site, check, *, after=False):
    """Read only browser chrome. Require one strip and direct sibling tabs."""
    check()
    hwnd, pid, image = window
    root = auto.ControlFromHandle(hwnd)
    if root is None or root.NativeWindowHandle != hwnd or not _live(root, pid):
        raise _Refuse('E_TAB_CHANGED')
    props = auto.PropertyId
    budget = _MAX_NODES

    def children(parent, depth=1):
        nonlocal budget
        check()
        node = parent.GetFirstChildControl()
        while node is not None:
            check()
            budget -= 1
            if budget < 0 or depth > 20:
                raise _Refuse('E_TAB_UIA')
            yield node, node.ControlTypeName.removesuffix('Control')
            check()
            node = node.GetNextSiblingControl()

    items, bars = {}, []

    def locate(parent, depth=1, toolbar=False, owner=None):
        for node, kind in children(parent, depth):
            if kind == 'TabItem':
                # Newer Chromium/Edge nests the real tab strip inside wrapper
                # Tab/Pane controls (and its UIA parent chain can be incomplete).
                # Use the nearest Tab container from our own container walk;
                # an orphan TabItem (no Tab ancestor in the chrome tree) is
                # refused.
                if owner is None:
                    raise _Refuse('E_TAB_UIA')
                key = _rid(owner)
                if key not in items:
                    items[key] = (owner, [])
                items[key][1].append(node)
                continue
            if kind not in ('Pane', 'Group', 'Custom', 'TitleBar', 'ToolBar', 'Tab', 'Edit'):
                continue  # never enter Documents, subwindows, menus or page controls
            if not _live(node, pid):
                continue
            if kind == 'Tab':
                locate(node, depth + 1, toolbar, node)
            elif kind == 'Edit':
                if site and not after and toolbar and _address(node, image):
                    bars.append(node)
            else:
                locate(node, depth + 1, toolbar or kind == 'ToolBar', owner)

    locate(root)
    # Exactly one group of TabItems (one real tab strip). Empty wrapper Tab
    # controls (Edge exposes a sibling Tab-like actions bar too) are harmless;
    # any TabItem in a second strip forms a second group and is rejected.
    if len(items) != 1:
        raise _Refuse('E_TAB_UIA')
    ((strip, strip_items),) = items.values()
    strip_rid = _rid(strip)
    if not strip_items:
        raise _Refuse('E_TAB_UIA')
    tabs, selected = set(), []
    for item in strip_items:
        rid = _rid(item)
        if (not _live(item, pid) or rid in tabs or rid == strip_rid
                or item.GetPropertyValue(props.IsSelectionItemPatternAvailableProperty) is not True):
            raise _Refuse('E_TAB_UIA')
        active = item.GetPropertyValue(props.SelectionItemIsSelectedProperty)
        if type(active) is not bool:
            raise _Refuse('E_TAB_UIA')
        tabs.add(rid)
        if active:
            selected.append(item)
    if len(selected) != 1:
        raise _Refuse('E_TAB_UIA')
    tab = selected[0]
    button, address = None, ()
    if not after:
        if len(tabs) < 2:
            raise _Refuse('E_TAB_LAST')
        buttons = [node for node, kind in children(tab)
                   if kind == 'Button' and _live(node, pid) and _close_button(node)]
        if (len(buttons) != 1 or _rid(buttons[0].GetParentControl()) != _rid(tab)
                or buttons[0].GetPropertyValue(props.IsInvokePatternAvailableProperty) is not True):
            raise _Refuse('E_TAB_BUTTON')
        button = buttons[0]
        if site:
            if (len(bars) != 1 or bars[0].HasKeyboardFocus
                    or bars[0].GetPropertyValue(props.IsValuePatternAvailableProperty) is not True):
                raise _Refuse('E_TAB_SITE')
            bar = bars[0]
            address = _rid(bar)
            check()
            if (not _baidu(bar.GetPattern(auto.PatternId.ValuePattern).Value) or bar.HasKeyboardFocus
                    or not _live(bar, pid) or not _address(bar, image) or _rid(bar) != address):
                raise _Refuse('E_TAB_SITE')
    state = _State(window, _rid(root), _rid(strip), _rid(tab), frozenset(tabs),
                   _rid(button) if button is not None else (), address)
    ids = [state.root, state.strip, *tabs, *filter(bool, (state.button, address))]
    if (len(ids) != len(set(ids)) or state.tab not in tabs or not _live(tab, pid)
            or tab.GetPropertyValue(props.SelectionItemIsSelectedProperty) is not True):
        raise _Refuse('E_TAB_CHANGED')
    check()
    return state, button


def _execute(action, stop, *, binding, target=None):
    deadline = time.monotonic() + _TIMEOUT
    lock = threading.Lock()
    closed = attempted = False
    expected = None

    def check():
        if closed or time.monotonic() >= deadline:
            raise _Refuse('E_TAB_TIMEOUT')
        if stop():
            raise _Refuse('E_STOPPED')
        if closed or time.monotonic() >= deadline:
            raise _Refuse('E_TAB_TIMEOUT')

    def guard():
        check()
        if _foreground(win) != window:
            raise _Refuse('E_TAB_CHANGED')
        check()

    def dispatch(invoke):
        nonlocal attempted
        guard()
        # A timeout does not remove a queued STA task. Close the gate and
        # reserve the single dispatch under one lock, never held across COM.
        with lock:
            if closed or attempted or time.monotonic() >= deadline:
                raise _Refuse('E_TAB_TIMEOUT')
            attempted = True
        if invoke(waitTime=0) is not True:
            raise _Refuse('E_TAB_UNVERIFIED')

    def work():
        try:
            guard()
            auto = uia.auto
            state, button = _scan(auto, window, site, check)
            guard()
            if binding:
                return state, ''
            if state != expected:
                raise _Refuse('E_TAB_CHANGED')
            invoke = button.GetPattern(auto.PatternId.InvokePattern).Invoke
            # Pattern lookup can block or leave a detached control readable.
            # Re-open the original root and repeat *all* checks, including site.
            current, _ = _scan(auto, window, site, check)
            if (current != state or not _live(button, window[1]) or _rid(button) != state.button
                    or not _close_button(button) or _rid(button.GetParentControl()) != state.tab):
                raise _Refuse('E_TAB_CHANGED')
            dispatch(invoke)
            # Poll read-only: only the exact original sibling set, minus the
            # pinned tab, proves success. A selection change alone does not.
            until = time.monotonic() + 0.8
            for _ in range(12):
                guard()
                now, _ = _scan(auto, window, '', check, after=True)
                guard()
                if now.root != state.root or now.strip != state.strip:
                    break
                if now.tabs == state.tabs - {state.tab} and now.tab != state.tab:
                    return None, ''
                if now.tabs != state.tabs or time.monotonic() >= until:
                    break
                time.sleep(0.06)
            return None, 'E_TAB_UNVERIFIED'
        except _Refuse as exc:
            return None, exc.args[0]
        except Exception:
            # Do not return provider strings, exceptions or live UIA objects.
            return None, 'E_TAB_UIA'

    site = ''
    try:
        if not binding:
            with _token_lock:
                grant = _tokens.pop(target, None) if type(target) is _Token else None
            if grant is None:
                raise _Refuse('E_TAB_ACTION')
            expected, approved_site = grant
        if (type(action) is not dict or set(action) != {'action', 'site'}
                or type(action['action']) is not str or action['action'] != 'browser_tab_close'
                or type(action['site']) is not str or action['site'] not in ('', 'baidu')):
            raise _Refuse('E_TAB_ACTION')
        site = action['site']
        if not binding and approved_site != site:
            raise _Refuse('E_TAB_ACTION')
        check()
        win, uia = _backend()
        window = _foreground(win)
        if expected is not None and window != expected.window:
            raise _Refuse('E_TAB_CHANGED')
        check()
        try:
            state, code = uia._run_in_uia_thread(work, timeout=deadline - time.monotonic())
        finally:
            with lock:
                closed = True
        if stop():
            raise _Refuse('E_STOPPED')
        if time.monotonic() >= deadline:
            raise _Refuse('E_TAB_TIMEOUT')
        if not code and binding:
            token = _Token()
            with _token_lock:
                _tokens[token] = state, site
            signature = hashlib.blake2s(repr((window, state.tab)).encode(), key=_SESSION_KEY, digest_size=16)
            return {'ok': True, 'target': token, 'signature': signature.hexdigest()}
        if not code and attempted:
            return {'ok': True, 'verified': True, 'attempted': True, 'detail': '已核实原标签页已关闭。'}
    except _Refuse as exc:
        code = exc.args[0]
    except Exception as exc:
        code = ('E_TAB_TIMEOUT' if isinstance(exc, TimeoutError) or getattr(exc, 'code', '') == 'uia_timeout'
                else 'E_TAB_UIA')
    if attempted and code not in ('E_TAB_TIMEOUT', 'E_STOPPED'):
        code = 'E_TAB_UNVERIFIED'
    elif site and code in ('E_TAB_WINDOW', 'E_TAB_CHANGED', 'E_TAB_UIA'):
        code = 'E_TAB_SITE'
    result = {'ok': False, 'error_code': code, 'detail': _MESSAGES[code]}
    if not binding:
        result.update(verified=False, attempted=attempted)
        if code == 'E_STOPPED':
            result['cancelled'] = True
    return result


def bind_target(action: dict, stop) -> dict:
    """Pin identities and requested scope before confirmation. No Invoke."""
    return _execute(action, stop, binding=True)


def run(action: dict, stop, *, target=None) -> dict:
    """Consume an approved token once; never bind a new tab during execution."""
    return _execute(action, stop, binding=False, target=target)
