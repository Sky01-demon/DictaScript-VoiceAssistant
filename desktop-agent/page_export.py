"""Read-only, foreground browser text export. No model, input, or browser driver.

Only the UIA worker sees live controls. A confirmation can pin the target with
bind_target(); the caller must keep that opaque token outside the action/logs.
"""
from __future__ import annotations

import ctypes
import io
import ntpath
import os
import re
import stat
import subprocess
import time
import unicodedata
import zipfile
from pathlib import Path
from typing import Callable, NamedTuple

import host_window
import product_rows


_PAGE = r'(?:(?:当前(?:打开的)?|这个|本|此|这张|这一)(?:网页|页面)|这一?页)(?:上|中|里)?(?:的)?(?:全部|所有|可读)?(?:信息|内容|文字|文本|正文|数据)?'
_FORMAT = r'(?:excel(?:表格|工作簿|文件)?|xlsx(?:表格|文件)?|表格|txt(?:文本|文档|文件|文本文件)?|纯文本(?:文件)?|文本(?:文件|文档))'
_SAVE = r'(?:保存|存放|存|放|写入|导出|输出)(?:到|在|至|进)?'
_DESKTOP = r'(?:我的|电脑)?桌面(?:上)?'
_COMMAND = re.compile(
    rf'(?:然后|接着|现在)?[,]?(?:请你|请|麻烦你|麻烦)?(?:帮我)?'
    rf'(?:(?P<verb>采集|收集|提取|抓取|导出)(?:一下)?{_PAGE}|(?:把|将){_PAGE}(?:(?P<post>采集|提取|收集|抓取)(?:下来|出来)?)?)'
    rf',?(?:然后|并且|并|再)?(?:(?:{_SAVE}|(?P<direct>到|至)){_DESKTOP}的?(?P<after>{_FORMAT})(?:中|里)?'
    rf'|(?:保存为|存为|导出为|生成|整理成|做成|保存成|导出成)(?P<before>{_FORMAT}),?(?:然后|并|再)?{_SAVE}{_DESKTOP})'
    r'(?:吧)?[。.!]?', re.IGNORECASE)
# Only admit fillers in specific slots. In particular, do not strip arbitrary
# words between two occurrences of “这个”: they can designate a different site.
_FILLER = r'(?:[呃额嗯],?)?'
_HEADING_PREFIX = (rf'{_FILLER}(?:那(?:么)?,?)?(?:你,?)?(?:(?:现在|然后|接着),?)?'
                   rf'(?:(?:请你?|麻烦你?|你),?)?(?:现在,?)?(?:(?:帮我|替我|给我),?)?{_FILLER}')
_CURRENT_PAGE = (rf'(?:(?:当前(?:打开的)?(?:这个)?|这个(?:的?,?{_FILLER}这个)?|本|此|这张|这一)(?:网页|页面)'
                 r'|(?:当前|本|此|这一?)页)')
_PAGE_HEADINGS = rf'{_CURRENT_PAGE}(?:上|中|里(?:面)?)?的?(?:(?:所有|全部)的?)?标题'
_EXTRACT = r'(?:抓取|提取|采集|收集)'
_RECORD = r'(?:写入到|(?:记录|写|保存|存|放|导出)(?:到|在|入|进|至))'
_HEADINGS_COMMAND = re.compile(
    rf'{_HEADING_PREFIX}(?:(?:{_EXTRACT}|导出)(?:一下)?{_FILLER}{_PAGE_HEADINGS}'
    rf'|(?:把|将),?{_FILLER}{_PAGE_HEADINGS}(?:,?都?{_EXTRACT}(?:下来|出来|一下)?)?)'
    rf',?(?:然后|并且|并|再)?(?:帮我|替我|给我)?{_RECORD}'
    r'(?:系统)?记事本(?:里(?:面)?|中|上)?(?:吧)?[。.!]?')


def _normalize(text):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)) if isinstance(text, str) else ''


def parse_command(text: str) -> dict | None:
    """Match one complete affirmative instruction, not fragments or free paths."""
    if not isinstance(text, str) or len(text) > 180:
        return None
    normalized = _normalize(text)
    if _HEADINGS_COMMAND.fullmatch(normalized):
        return {'action': 'page_export', 'format': 'notepad_headings'}
    product = product_rows.parse_command(text)
    if product:
        return product
    match = _COMMAND.fullmatch(normalized)
    if not match or (match['direct'] and not (match['verb'] or match['post'])):
        return None
    fmt = (match['after'] or match['before']).casefold()
    return {'action': 'page_export', 'format': 'xlsx' if fmt.startswith(('excel', 'xlsx', '表格')) else 'txt'}


def collection_clarification(text) -> str:
    """Do not replace a vague or multi-page extraction with Ctrl+A/C or typing."""
    raw = _normalize(text)
    if re.match(rf'{_HEADING_PREFIX}(?:输入|打字|键入|粘贴|搜索|翻译|type)', raw, re.I):
        return ''
    if not re.search(r'抓(?:取|到|下来|的是)|采集|提取|收集|导出|爬取|爬虫', raw):
        return ''
    if re.search(r'商品|产品|详情页|详细信息', raw):
        return ('只提取当前页，请说“提取当前网页商品信息到桌面表格”。要读取链接，请说“逐个采集当前页商品详情到桌面表格”。'
                '先预览最多 10 个公开商品地址，确认后才访问。本次没有复制、执行脚本或写入。')
    if re.search(r'页面|网页|网站|当前页|本页|这页|所有信息|全部信息', raw) and '标题' not in raw:
        return ('要提取哪部分？可以说“采集当前网页到桌面的表格”或“提取当前网页标题写入记事本”。'
                '只处理当前网页能读取的内容，没有全选、复制或写入。')
    return ''


def heading_request(text) -> bool:
    """Keep partial, negated and misheard exports local; never grant a write."""
    raw = _normalize(text)
    if '记事本' not in raw or re.match(rf'{_HEADING_PREFIX}(?:输入|打字|键入)', raw):
        return False
    if '标题' not in raw and not re.search(r'网页|页面|(?:当前|本|此|这一?)页', raw):
        return False
    return bool(re.search(rf'{_EXTRACT}|{_RECORD}|记录|保存|导出|进入到?(?:系统)?记事本', raw))


def heading_clarification(text) -> str:
    """No URL/title guessing or implicit substitution of the foreground page."""
    raw = _normalize(text)
    site = '无法核实当前网页是否属于百度。' if re.search(r'百度|baidu', raw, re.I) else ''
    if '标题' not in raw:
        if '正文' in raw:
            return site + '正文只能导出到桌面的 TXT 或 Excel。请确认当前网页并指定文件格式。未写文件，也未打开记事本。'
        return site + '想提取网页标题还是正文？请确认当前网页，再说明提取内容和保存方式。未写文件，也未打开记事本。'
    reason = site or '只能处理你确认的当前网页，无法核实指定站点。'
    return reason + '请先切到目标网页，确认后再说“提取当前网页标题写入记事本”。未写文件。'


def headings_enabled(cfg):
    safety = (cfg or {}).get('safety') or {}
    allowed = safety.get('allowed_actions')
    apps = safety.get('allowed_open_apps', ('notepad',))
    return (safety.get('allow_page_export', True) is True and apps is not None and 'notepad' in apps
            and (allowed is None or {'open','screenshot'} <= set(allowed)))


class _Error(Exception):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.result = {'ok': False, 'verified': False, 'error_code': code, 'detail': detail}


class _Target(NamedTuple):
    hwnd: int
    pid: int
    tab: tuple[int, ...]
    document: tuple[int, ...]
    behind_bar: bool = False


def _changed():
    raise _Error('E_PAGE_CHANGED', '前台窗口、标签或网页已变化，请切回需要采集的页面后重试。')


def _check(stop):
    if stop():
        raise _Error('E_STOPPED', '已停止网页采集。')


def _backend():
    # Source builds also need the repository's src-python path.
    from actions import _backend as get_backend
    _, _, windows = get_backend()
    from rpa_backend import uia
    return windows, uia


_CHROMIUM = {'chrome.exe', 'msedge.exe', 'brave.exe', 'vivaldi.exe', 'opera.exe', 'chromium.exe'}


def _image(hwnd):
    from canvas_target import _process_exe
    return _process_exe(hwnd)


def _cloaked(hwnd):
    # IsWindowVisible can still be true for a different virtual desktop.
    flag = ctypes.c_uint()
    result = ctypes.windll.dwmapi.DwmGetWindowAttribute(
        ctypes.c_void_p(hwnd), 14, ctypes.byref(flag), ctypes.sizeof(flag))
    return result != 0 or bool(flag.value)


def _behind_bar(win, pinned, binding):
    # Only a pre-consent binding can use the additional work-window proof.
    # A direct, unbound export still requires a unique window. If consent
    # itself covered an already foreground browser, its pin must stay first.
    prove = binding or (pinned is not None and pinned.behind_bar)
    unique = not prove and pinned is None
    user = win.user32
    other = []

    def visit(handle, _):
        try:
            if not user.IsWindowVisible(handle) or user.IsIconic(handle):
                return True
            pid = win._window_pid(handle)
            if host_window.is_self(pid, handle):
                return True
            # Never skip an arbitrary tool, popup or unknown app. Only a
            # shell-owned taskbar may precede the candidate. A taskbar below
            # it cannot affect focus and need not count as a second app.
            if win._class_name(handle) in ('Shell_TrayWnd', 'Shell_SecondaryTrayWnd'):
                if other:
                    return True
                shell = user.GetShellWindow()
                if pid and shell and win._window_pid(shell) == pid:
                    return True
            other.append(int(handle) if pid else 0)
        except Exception:
            other.append(0)
        return unique and len(other) < 2

    enumerated = user.EnumWindows(win.EnumWindowsProc(visit), 0)
    hwnd = other[0] if other else 0
    if pinned is not None and (hwnd != pinned.hwnd or win._window_pid(hwnd) != pinned.pid):
        _changed()
    if prove and hwnd:
        import window_pointer
        try:
            work = window_pointer.work_hwnd()
        except Exception:
            work = 0
        if type(work) is not int or work != hwnd:
            if pinned is not None:
                _changed()
            hwnd = 0
    if not hwnd or (unique and (not enumerated or len(other) != 1)):
        raise _Error('E_PAGE_AMBIGUOUS', '助手在前台，无法核实紧邻的工作窗口。请将目标浏览器切到前台再试。')
    return hwnd


def _foreground(win, pinned=None, *, binding=False) -> tuple[int, int]:
    """Never enumerate titles, or ask UIA about an unverified application."""
    user = win.user32
    fg = int(user.GetForegroundWindow() or 0)
    hwnd = fg
    if fg and host_window.is_bar(fg, win._window_pid(fg)):
        hwnd = _behind_bar(win, pinned, binding)
    pid = win._window_pid(hwnd) if hwnd else 0
    if (not pid or host_window.is_self(pid, hwnd) or not user.IsWindowVisible(hwnd) or user.IsIconic(hwnd)
            or not user.IsWindowEnabled(hwnd) or not win._is_alt_tab_window(hwnd) or _cloaked(hwnd)):
        raise _Error('E_PAGE_WINDOW', '请先将目标浏览器窗口切到前台。')
    cls = win._class_name(hwnd)
    # Query the live image rather than windows.process_name's PID cache.
    if not ((cls == 'Chrome_WidgetWin_1' and _image(hwnd) in _CHROMIUM)
            or (cls == 'MozillaWindowClass' and _image(hwnd) == 'firefox.exe')):
        raise _Error('E_PAGE_BROWSER', '前台不是支持的浏览器，请切回浏览器中的目标网页。')
    if (user.GetForegroundWindow() != fg or win._window_pid(hwnd) != pid
            or (hwnd != fg and not host_window.is_bar(fg, win._window_pid(fg)))):
        _changed()
    return hwnd, pid


_MAX_NODES = 12000
_MAX_CHARS = 2_000_000
_MAX_LINES = 50000
_TIMEOUT = 15
_CONTAINERS = {'Pane', 'Group', 'Custom', 'List', 'ListItem', 'Table', 'DataGrid',
               'DataItem', 'Header', 'HeaderItem', 'Hyperlink', 'Tree', 'TreeItem'}
_FORM_ROLES = {'textbox', 'searchbox', 'combobox', 'spinbutton', 'slider', 'listbox', 'option',
               'switch', 'checkbox', 'radio', 'radiogroup', 'button', 'menuitem', 'password'}
_HEADING_EXCLUDED = _FORM_ROLES | {'form', 'search', 'menu', 'menubar', 'menuitemcheckbox', 'menuitemradio',
                                  'tab', 'tablist', 'toolbar', 'scrollbar', 'dialog', 'alertdialog'}
_HIDDEN = re.compile(r'(?:^|;)\s*(?:aria-)?hidden\s*=\s*(?:true|1)\s*(?:;|$)', re.I)
_BAD_XML = re.compile('[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def _runtime_id(ctrl):
    rid = tuple(ctrl.GetRuntimeId() or ())
    if not rid or not all(isinstance(part, int) for part in rid):
        _changed()
    return rid


def _too_big():
    raise _Error('E_PAGE_LIMIT', '当前网页超出安全读取范围，未导出不完整的内容。请打开较小的页面再试。')


def _is_heading(node, role, props):
    if role == 'heading':
        return True
    # The bundled uiautomation omits UIA_HeadingLevelPropertyId. Native UIA
    # enums are HeadingLevel_None=80050, HeadingLevel1..9=80051..80059.
    try:
        level = node.GetPropertyValue(getattr(props, 'HeadingLevelProperty', 30173))
    except (KeyError, NotImplementedError):
        return False
    except Exception as exc:
        # Older UIA providers may reject this optional property. Do not turn
        # stale-element, timeout or other failures into a partial export.
        if (getattr(exc, 'hresult', 0) & 0xffffffff) in (0x80070057, 0x80004001, 0x80040204):
            return False  # E_INVALIDARG, E_NOTIMPL, UIA_E_NOTSUPPORTED
        raise
    return type(level) is int and 80051 <= level <= 80059


def _headings(doc, pid, props, children, check_target):
    """Read static leaves only inside an evidenced heading. A container Name
    can be a concatenation of hidden descendants, fields and visible text.
    Never read that aggregate, even when no child survived the filters.
    """
    lines = []
    size = 0

    def safe_role(node, kind):
        if node.ProcessId != pid or node.IsPassword or node.IsOffscreen:
            return None
        role = (node.AriaRole or '').strip().casefold()
        if (set(role.split()) & _HEADING_EXCLUDED
                or node.GetPropertyValue(props.IsTextEditPatternAvailableProperty)
                or (kind != 'Hyperlink' and (node.IsKeyboardFocusable or
                    node.GetPropertyValue(props.IsValuePatternAvailableProperty)))
                or _HIDDEN.search(getattr(node, 'AriaProperties', '') or '')):
            return None
        return role

    def walk(parent, depth=1, parts=None):
        nonlocal size
        has_children = False
        for node, kind in children(parent, depth):
            has_children = True
            if kind != 'Text' and kind not in _CONTAINERS:
                continue
            role = safe_role(node, kind)
            if role is None:
                continue
            heading = _is_heading(node, role, props)
            if parts is None and not heading and kind == 'Text':
                continue  # Ordinary body text is not a candidate, even if it looks like a title.
            # Only the outer heading emits a line. Preserve repeated headings
            # at different positions; do not duplicate a parent and its text.
            fragments = [] if heading and parts is None else parts
            leaf = not walk(node, depth + 1, fragments)
            if leaf and fragments is not None and (kind == 'Text' or (heading and kind != 'Hyperlink')):
                check_target()
                if safe_role(node, kind) != role or (heading and not _is_heading(node, role, props)):
                    _changed()
                text = node.Name or ''
                size += len(text)
                if size > _MAX_CHARS:
                    _too_big()
                text = ' '.join(_BAD_XML.sub('', text).split())
                if text and any(unicodedata.category(c)[0] not in 'CZ' for c in text):
                    fragments.append(text)
            if parts is None and fragments:
                if not leaf and (safe_role(node, kind) != role or not _is_heading(node, role, props)):
                    _changed()
                lines.append(' '.join(fragments))
                if len(lines) > _MAX_LINES:
                    _too_big()
        return has_children

    walk(doc)
    check_target()
    if not lines:
        raise _Error('E_PAGE_NO_HEADINGS', '当前网页未找到可安全读取的标题，未生成文件，也未启动记事本。')
    return lines


def _read(win, uia, expected: _Target | None, collect: bool, stop, *, headings=False, products=False):
    """Bounded UIA walk. Do not use tree()/TextPattern: either can expose
    unrelated chrome, input values or entire unselected document subtrees.
    """
    _check(stop)
    binding = expected is None and not collect
    initial_focus = win.user32.GetForegroundWindow() if binding else None
    window = _foreground(win, expected, binding=binding)
    if expected is not None and window != expected[:2]:
        _changed()
    deadline = time.monotonic() + _TIMEOUT

    def work():
        count = 0

        def check():
            _check(stop)
            if time.monotonic() >= deadline:
                raise _Error('E_PAGE_TIMEOUT', '读取网页超时，请等页面稳定后重试。')

        def children(parent, depth):
            nonlocal count
            check()
            node = parent.GetFirstChildControl()
            while node is not None:
                check()
                count += 1
                if count > _MAX_NODES or depth > 64:
                    _too_big()
                yield node, node.ControlTypeName.removesuffix('Control')
                check()
                node = node.GetNextSiblingControl()

        check()
        if _foreground(win, expected, binding=binding) != window:
            _changed()
        hwnd, pid = window
        root = uia.auto.ControlFromHandle(hwnd)
        if root is None or root.ProcessId != pid or root.NativeWindowHandle != hwnd:
            _changed()
        props = uia.auto.PropertyId
        tabs, docs = [], []

        def locate(parent, depth=1, chrome=False):
            for node, kind in children(parent, depth):
                if node.ProcessId != pid:
                    continue
                if kind == 'TabItem':
                    if node.GetPropertyValue(props.SelectionItemIsSelectedProperty):
                        tabs.append(node)
                    # Never descend into a tab, selected or not.
                elif kind == 'Document':
                    if not chrome and not node.IsOffscreen and not node.IsPassword:
                        docs.append(node)
                elif kind in {'Pane', 'Group', 'Custom', 'Tab', 'ToolBar', 'TitleBar', 'List', 'ListItem'}:
                    if not node.IsOffscreen and not node.IsPassword:
                        locate(node, depth + 1, chrome or kind in {'Tab', 'TitleBar', 'ToolBar'})

        locate(root)
        if len(tabs) != 1 or len(docs) != 1:
            raise _Error('E_PAGE_DOCUMENT', '无法确认唯一选中标签及网页正文。请退出分屏并打开可读取的普通网页。')
        doc, tab = docs[0], tabs[0]
        behind_bar = expected.behind_bar if expected else binding and initial_focus != hwnd
        target = _Target(hwnd, pid, _runtime_id(tab), _runtime_id(doc), behind_bar)
        if expected is not None and target != expected:
            _changed()
        if (_foreground(win, expected, binding=binding) != window
                or (binding and win.user32.GetForegroundWindow() != initial_focus) or doc.IsOffscreen or tab.IsOffscreen
                or not tab.GetPropertyValue(props.SelectionItemIsSelectedProperty)):
            _changed()
        foreground = win.user32.GetForegroundWindow()
        lines = []
        size = 0

        def body(parent, depth=1):
            nonlocal size
            for node, kind in children(parent, depth):
                # No child document, menus, buttons, edit controls or values.
                if ((kind != 'Text' and kind not in _CONTAINERS)
                        or node.ProcessId != pid or node.IsPassword or node.IsOffscreen
                        or _HIDDEN.search(getattr(node, 'AriaProperties', '') or '')
                        or set((node.AriaRole or '').lower().split()) & _FORM_ROLES
                        or node.GetPropertyValue(props.IsTextEditPatternAvailableProperty)
                        or (kind != 'Hyperlink' and (node.IsKeyboardFocusable or
                                node.GetPropertyValue(props.IsValuePatternAvailableProperty)))):
                    if products and lines and lines[-1]:
                        lines.append('')  # Never pair a field with text across an excluded subtree.
                    continue
                if kind != 'Text':
                    body(node, depth + 1)
                    continue
                if target.behind_bar or products:
                    check_bound_target()
                else:
                    check()
                    if (win.user32.GetForegroundWindow() != foreground or doc.IsOffscreen
                            or not tab.GetPropertyValue(props.SelectionItemIsSelectedProperty)):
                        _changed()
                text = node.Name or ''  # the only content property read
                size += len(text)
                if size > _MAX_CHARS:
                    _too_big()
                for line in _BAD_XML.sub('', text).splitlines():
                    if line.strip():
                        lines.append(line.strip())
                        if len(lines) > _MAX_LINES:
                            _too_big()

        def check_document():
            if (set((doc.AriaRole or '').lower().split()) & (_HEADING_EXCLUDED if headings else _FORM_ROLES)
                    or doc.GetPropertyValue(props.IsTextEditPatternAvailableProperty)):
                raise _Error('E_PAGE_EDITABLE', '当前文档为编辑器，已跳过表单和编辑内容。')
            if _HIDDEN.search(getattr(doc, 'AriaProperties', '') or ''):
                _changed()

        def check_bound_target():
            check()
            if (win.user32.GetForegroundWindow() != foreground or _foreground(win, target) != window
                    or tab.ProcessId != pid or doc.ProcessId != pid or tab.IsOffscreen or doc.IsOffscreen
                    or doc.IsPassword or not tab.GetPropertyValue(props.SelectionItemIsSelectedProperty)
                    or _runtime_id(tab) != target.tab or _runtime_id(doc) != target.document):
                _changed()
            check_document()

        if collect or headings:
            check_document()
        if collect and headings:
            lines = _headings(doc, pid, props, children, check_bound_target)
        elif collect:
            body(doc)
            if not lines:
                raise _Error('E_PAGE_EMPTY', '当前网页没有可读取的正文文字，未生成文件。')
        check()
        return target, lines

    # The worker may finish late after a timeout. It never touches files.
    try:
        return uia._run_in_uia_thread(work, timeout=_TIMEOUT)
    except Exception as exc:
        if getattr(exc, 'code', None) == 'uia_timeout':
            raise _Error('E_PAGE_TIMEOUT', '读取网页超时，请等页面稳定后重试。') from None
        raise


def _desktop() -> Path:
    # CSIDL_DESKTOPDIRECTORY | CSIDL_FLAG_DONT_VERIFY: ask for the configured
    # path without probing a redirected UNC share. Never create/fallback to it.
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 0x4010, None, 0, buf) != 0:
        raise OSError
    path = Path(buf.value)
    if (not re.fullmatch('[A-Za-z]:', path.drive) or not path.is_absolute() or '..' in path.parts
            or ctypes.windll.kernel32.GetDriveTypeW(path.anchor) != 3):
        raise OSError
    for parent in (*reversed(path.parents), path):
        if parent.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError
    if not path.is_dir():
        raise OSError
    return path


_MAIN = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
_REL = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
_PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'
_MIME = 'application/vnd.openxmlformats-officedocument.spreadsheetml.'


def _cell(ref, value):
    # inlineStr, never <f>, even for leading whitespace, =,+,-,@ or DDE text.
    # Escape literal OOXML sequences so Excel will show the source verbatim.
    from xml.sax.saxutils import escape  # lazy: avoids xml.sax startup cost
    text = re.sub(r'_(?=x[0-9a-fA-F]{4}_)', '_x005F_', value)
    return f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _xlsx(lines, stop, *, products=False, details=False) -> bytes:
    """Small, data-only SpreadsheetML package using the bundled stdlib."""
    products = products or details
    title = '当前页商品' if products else '当前网页可读正文'
    columns = product_rows.COLUMNS if products else (title,)
    widths = (38, 16, 22, 22, 20, 20) if products else (100,)
    if details:
        title = '商品详情'
        columns += ('采集状态','公开商品地址')
        widths += (42,62)
    def cells(row, values):
        return ''.join(_cell(f'{chr(66+i)}{row}', value) for i, value in enumerate(values))

    def records():
        for number, line in enumerate(lines, 1):
            _check(stop)
            if products:
                yield number, line
            else:
                # Keep continuation rows below 32767 UTF-16 units, including emoji.
                for start in range(0, len(line), 16000):
                    yield number, (line[start:start+16000],)

    data = io.BytesIO()
    with zipfile.ZipFile(data, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('[Content_Types].xml',
                   '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                   '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="xml" ContentType="application/xml"/>'
                   f'<Override PartName="/xl/workbook.xml" ContentType="{_MIME}sheet.main+xml"/>'
                   f'<Override PartName="/xl/worksheets/sheet1.xml" ContentType="{_MIME}worksheet+xml"/></Types>')
        z.writestr('_rels/.rels', f'<Relationships xmlns="{_PKG}"><Relationship Id="rId1" '
                   f'Type="{_REL}/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        z.writestr('xl/workbook.xml', f'<workbook xmlns="{_MAIN}" xmlns:r="{_REL}"><sheets>'
                   f'<sheet name="{title}" sheetId="1" r:id="rId1"/></sheets></workbook>')
        z.writestr('xl/_rels/workbook.xml.rels', f'<Relationships xmlns="{_PKG}"><Relationship Id="rId1" '
                   f'Type="{_REL}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
        with z.open('xl/worksheets/sheet1.xml', 'w') as sheet:
            sheet.write((f'<worksheet xmlns="{_MAIN}"><sheetViews><sheetView workbookViewId="0">'
                         '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
                         '</sheetView></sheetViews><cols><col min="1" max="1" width="10" customWidth="1"/>'
                          + ''.join(f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
                                    for i, w in enumerate(widths, 2))
                          + '</cols><sheetData><row r="1">' + _cell('A1', '序号') + cells(1, columns) + '</row>').encode())
            for row, (number, values) in enumerate(records(), 2):
                sheet.write(f'<row r="{row}"><c r="A{row}"><v>{number}</v></c>{cells(row, values)}</row>'.encode())
            sheet.write(b'</sheetData></worksheet>')
    return data.getvalue()


def _write(path: Path, payload: bytes, stop) -> os.stat_result:
    # Exclusive create, then verify on this very handle, never reopen a path
    # that could now point at an unrelated file.
    _check(stop)
    try:
        stream = path.open('x+b')
    except FileExistsError:
        raise _Error('E_PAGE_EXISTS', '桌面已存在同名文件，未覆盖。请重试。') from None
    created = None
    try:
        with stream:
            created = os.fstat(stream.fileno())
            _check(stop)
            if stream.write(payload) != len(payload):
                raise OSError
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if stream.read(len(payload) + 1) != payload:
                raise OSError
            _check(stop)
            return created
    except Exception:
        if created is not None and os.path.samestat(created, path.lstat()):
            path.unlink(missing_ok=True)
        raise


def _system_notepad() -> str:
    """No environment, PATH, app execution alias, registry or shell lookup."""
    from app_launch import _regular_install

    buf = ctypes.create_unicode_buffer(260)
    kernel = ctypes.windll.kernel32
    length = kernel.GetSystemDirectoryW(buf, len(buf))
    if (not 0 < length < len(buf) or not re.fullmatch(r'[A-Za-z]:\\Windows\\System32', buf.value, re.I)
            or kernel.GetDriveTypeW(buf.value[:3]) != 3):
        raise OSError
    exe = ntpath.join(buf.value, 'notepad.exe')
    if not _regular_install(exe):
        raise OSError
    return exe


def _open_headings(path, created, size, count, stop, recheck):
    """The file, not a window or an existing editor buffer, is verified."""
    saved = f'已将当前网页可读取的 {count} 条标题保存到桌面文件 {path.name} 并核验。'
    receipt = {'ok': False, 'verified': False, 'file_verified': True, 'path': str(path),
               'notepad_dispatched': False, 'display_verified': False}

    def file_state():
        try:
            if path.parent != _desktop():
                raise OSError
            current = path.lstat()
            if (not stat.S_ISREG(current.st_mode)
                    or getattr(current, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or not os.path.samestat(created, current) or current.st_size != size):
                raise OSError
            return current.st_mtime_ns
        except OSError:
            raise _Error('E_PAGE_FILE_CHANGED', '无法再次核对导出的文件。') from None

    try:
        _check(stop)
        # Windows may finalize mtime only after the writer closes. Compare
        # post-close samples and match both to the exclusive handle's file ID.
        modified = file_state()
        recheck()
        exe = _system_notepad()
        if file_state() != modified:
            raise _Error('E_PAGE_FILE_CHANGED', '无法再次核对导出的文件。')
        _check(stop)
        subprocess.Popen([exe, str(path)], executable=exe, cwd=ntpath.dirname(exe), shell=False, close_fds=True)
    except _Error as exc:
        receipt.update(error_code=exc.result['error_code'], detail=saved + exc.result['detail'] + '未启动记事本。')
    except Exception:
        receipt.update(error_code='E_PAGE_NOTEPAD', detail=saved + '未能安全启动系统记事本，请手动打开此文件。')
    else:
        receipt.update(ok=True, verified=True, notepad_dispatched=True,
                       detail=saved + '已向系统记事本派发打开该文件的请求，尚未核实是否显示。')
    return receipt


def _unavailable():
    return _Error('E_PAGE_UIA', '无法安全读取当前网页，请确认浏览器已打开并支持辅助功能。').result


def bind_target(should_stop: Callable[[], bool]) -> dict:
    """Pin opaque window/tab/document identities before confirmation, not text."""
    try:
        _check(should_stop)
        target, _ = _read(*_backend(), None, False, should_stop)
        return {'ok': True, 'target': target}
    except _Error as exc:
        return exc.result
    except Exception:
        return _unavailable()


def run(action: dict, should_stop: Callable[[], bool], *, target: _Target | None = None) -> dict:
    """Export one current page; never honor paths or targets from the action."""
    if (not isinstance(action, dict) or set(action) != {'action', 'format'}
            or action['action'] != 'page_export' or action['format'] not in ('txt', 'xlsx', 'notepad_headings', 'products')
            or (target is not None and not isinstance(target, _Target))):
        return _Error('E_PAGE_ACTION', '请指定将当前网页正文导出到桌面 TXT 或 Excel，或将网页标题记录到记事本。').result
    fmt = action['format']
    headings = fmt == 'notepad_headings'
    products = fmt == 'products'
    if (headings or products) and target is None:
        return _Error('E_PAGE_ACTION', '未锁定要采集的网页，已取消导出。').result
    try:
        _check(should_stop)
        win, uia = _backend()
        locked, lines = _read(win, uia, target, True, should_stop, headings=headings, products=products)
        if products:
            lines = product_rows.rows(lines, should_stop)
            _check(should_stop)
            if not lines:
                raise _Error('E_PAGE_PRODUCTS', '当前页没有可明确配对的商品名和价格、规格等字段。请切到详情页再试，未写入文件。')
        _check(should_stop)
        try:
            if products:
                payload, prefix, suffix = _xlsx(lines, should_stop, products=True), '网页商品', 'xlsx'
            else:
                payload = _xlsx(lines, should_stop) if fmt == 'xlsx' else ('\r\n'.join(lines) + '\r\n').encode('utf-8-sig')
                prefix, suffix = ('网页标题', 'txt') if headings else ('网页正文', fmt)
            path = _desktop() / f'{prefix}_{time.strftime("%Y%m%d_%H%M%S")}_{os.urandom(4).hex()}.{suffix}'
        except OSError:
            raise _Error('E_PAGE_DESKTOP', '无法确认桌面为可用的本地目录，未保存文件。') from None

        def recheck():
            _read(win, uia, locked, False, should_stop, headings=headings)
            if _foreground(win, locked) != locked[:2]:
                _changed()

        recheck()
        try:
            created = _write(path, payload, should_stop)
        except OSError:
            raise _Error('E_PAGE_WRITE', '写入或核验桌面文件失败，请检查权限和可用空间。') from None
        if headings:
            return _open_headings(path, created, len(payload), len(lines), should_stop, recheck)
        detail = f'已保存并核验桌面文件 {path.name}。仅包含当前网页可读正文，不含其他页面或表单输入。'
        if products:
            detail = f'已整理当前页 {len(lines)} 条商品记录，保存并核验桌面表格 {path.name}。未访问其他详情页，缺失字段留空。'
        return {'ok': True, 'verified': True, 'path': str(path), 'detail': detail}
    except _Error as exc:
        return exc.result
    except Exception:
        return _unavailable()
