"""桌面元素级自动化（Windows UI Automation）。

设计要点（依据本机实测，见 docs/UIA桌面元素自动化-可行性方案.md）：
- 只用逐层 Children 遍历（`GetChildren`），禁止 FindAll(Descendants)（Chromium 上会卡到几分钟）；
- 每次调用都用「窗口句柄 + 路径描述符」重新定位，不把 COM 对象暴露给前端；
- 描述符里存每一层的索引 + controlType/name/automationId/className，重定位时逐层回退；
- 所有跨进程 UIA 调用都有限制（深度/节点数/超时）。
"""
from __future__ import annotations

import ctypes
import functools
import queue
import re
import threading
import time
import traceback
from typing import Any, Optional

import sys
if sys.platform == 'win32':
    import uiautomation as auto
else:
    auto = None

from . import windows as win
from .common import control_type_short, hotkey, mouse_click, press_vk, rect_center, rect_dict, type_text
from .sysops import cursor_pos

if auto is not None:
    auto.SetGlobalSearchTimeout(1.5)
try:
    auto.SetGlobalSearchInterval(0.05)
except Exception:
    pass

# py-runtime 的命令处理器跑在事件循环/线程池线程里，而 UIA 需要调用线程先初始化 COM。
# 每个线程只初始化一次（STA）；已经初始化过（例如主线程被 comtypes 初始化）则忽略返回值。
_com_tls = threading.local()


def normalize_class_name(cls: Any) -> str:
    """Strip process-volatile parts of UIA ClassName.

    WinForms embeds a per-process hash: ``WindowsForms10.EDIT.app.0.3296db7_r12_ad1``;
    WPF uses ``HwndWrapper[App;;<hash>]``. Those must not be part of a reusable
    anchor (a restarted process would never match). Native stable classes
    (Notepad, Chrome_WidgetWin_1, ...) are kept verbatim.
    """
    s = str(cls or "")
    if not s:
        return ""
    if ".app.0." in s:
        return s.split(".app.0.", 1)[0]
    if s.startswith("HwndWrapper["):
        return "HwndWrapper"
    return s


def _class_matches(want: str, actual: str) -> bool:
    w = str(want or "")
    a = str(actual or "")
    if not w:
        return True
    if a == w:
        return True
    if w == "HwndWrapper" and a.startswith("HwndWrapper["):
        return True
    if w.startswith("WindowsForms10.") and a.startswith(w + "."):
        return True
    return False


def _ensure_com() -> None:
    if getattr(_com_tls, "ready", False):
        return
    try:
        # UI Automation clients must run in a single-threaded apartment.  All
        # public functions are dispatched to the resident UIA thread below;
        # this STA init is the only fallback if a private helper is called on
        # an already-owning thread.
        ctypes.windll.ole32.CoInitializeEx(None, 0x0)
    except Exception:
        pass
    _com_tls.ready = True


# ---------------------------------------------------------------------------
# r23: one resident STA thread owns every UIAutomation COM object.
#
# uiautomation's module-level Automation/Control caches are not thread-safe.
# Previously worker, voice, anchor, hotkey and JS API threads all called into
# COM concurrently (sometimes in MTA), which produced 0x80010108 storms and
# native access-violation crashes.  Public functions below are wrapped at the
# end of this module: callers submit a closure to this one thread and wait for
# a pure-Python result.  Re-entrant calls from the UIA thread execute directly
# so resolve() -> tree() -> info() cannot deadlock on its own queue.
# ---------------------------------------------------------------------------
_UIA_QUEUE: "queue.Queue[Any]" = queue.Queue()
_UIA_THREAD: threading.Thread | None = None
_UIA_THREAD_IDENT: int | None = None
_UIA_START_LOCK = threading.Lock()
_UIA_EXEC_DEFAULT_TIMEOUT = 15.0


def _uia_thread_main() -> None:
    global _UIA_THREAD_IDENT
    _UIA_THREAD_IDENT = threading.get_ident()
    try:
        _ensure_com()
        while True:
            item = _UIA_QUEUE.get()
            if item is None:
                return
            fn, args, kwargs, box, done = item
            try:
                box["value"] = fn(*args, **kwargs)
            except BaseException as exc:  # propagate to the waiting caller
                box["error"] = exc
                box["traceback"] = exc.__traceback__
            finally:
                done.set()
    finally:
        try:
            ctypes.windll.ole32.CoUninitialize()
        except Exception:
            pass
        _UIA_THREAD_IDENT = None


def _uia_executor() -> threading.Thread:
    global _UIA_THREAD
    with _UIA_START_LOCK:
        if _UIA_THREAD is None or not _UIA_THREAD.is_alive():
            _UIA_THREAD = threading.Thread(target=_uia_thread_main,
                                           name="rpa-uia-sta", daemon=True)
            _UIA_THREAD.start()
        return _UIA_THREAD


def _run_in_uia_thread(fn, *args, timeout: float | None = None, **kwargs):
    """Execute fn on the single STA UIA thread and wait (bounded)."""
    if _UIA_THREAD_IDENT is not None and threading.get_ident() == _UIA_THREAD_IDENT:
        return fn(*args, **kwargs)
    _uia_executor()
    done = threading.Event()
    box: dict[str, Any] = {}
    gate = threading.Lock()
    state = {"cancelled": False, "started": False}

    def guarded():
        with gate:
            if state["cancelled"]:
                raise UiaError("uia_cancelled", "调用已超时，未在后台执行该操作")
            state["started"] = True
        return fn(*args, **kwargs)

    _UIA_QUEUE.put((guarded, (), {}, box, done))
    wait_s = float(timeout if timeout is not None else _UIA_EXEC_DEFAULT_TIMEOUT)
    if not done.wait(max(0.2, wait_s)):
        # If the job has not started, cancel it so it can never run after the
        # caller has given up (especially important for clicks and writes).
        with gate:
            if not state["started"]:
                state["cancelled"] = True
        raise UiaError("uia_timeout", f"UIA 操作超时（>{wait_s:.1f}s），已返回空结果")
    if "error" in box:
        exc = box["error"]
        try:
            raise exc.with_traceback(box.get("traceback"))
        except BaseException:
            raise
    return box.get("value")


def _uia_task_timeout(name: str, args: tuple, kwargs: dict) -> float:
    """Longer bound for blocking wait/pick calls; normal calls are bounded too."""
    try:
        if name == "wait_element":
            t = kwargs.get("timeout_sec", args[1] if len(args) > 1 else 5.0)
            return max(5.0, float(t) + 3.0)
        if name == "pick_at_cursor":
            t = kwargs.get("delay_ms", args[0] if args else 3000)
            return max(5.0, float(t) / 1000.0 + 3.0)
    except Exception:
        pass
    return _UIA_EXEC_DEFAULT_TIMEOUT

VK_CONTROL = 0x11
VK_BACK = 0x08
VK_RETURN = 0x0D
VK_TAB = 0x09
VK_ESCAPE = 0x1B

_PATTERN_NAMES = [
    "InvokePattern",
    "ValuePattern",
    "TextPattern",
    "TogglePattern",
    "SelectionItemPattern",
    "ExpandCollapsePattern",
    "WindowPattern",
    "LegacyIAccessiblePattern",
]

# 自动点击时优先走 Invoke 的控件类型（快且不依赖坐标）；其余走真实鼠标
_INVOKE_FIRST_TYPES = {"Button", "CheckBox", "RadioButton", "MenuItem", "Hyperlink", "SplitButton", "TabItem"}


class UiaError(Exception):
    def __init__(self, code: str, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


# ---------- 基础读取 ----------

IS_MACOS = sys.platform == "darwin"
IS_WINDOWS = sys.platform == "win32"


def _mac_activate_checked(hwnd: int) -> None:
    """macOS：激活并核实；activated=False 时抛错，不再继续操作控件。"""
    res = win.activate(int(hwnd))
    if sys.platform == "darwin" and isinstance(res, dict) and res.get("activated") is False:
        raise UiaError("not_frontmost", "未能确认目标窗口已到前台，已停止控件操作")


def _use_mac_ax() -> bool:
    """真实 macOS 运行时走 AXUIElement；单测 mock 了 Windows UIA 逻辑时不走。"""
    if not IS_MACOS:
        return False
    # 单测用 patch.object(uia, "_resolve_control", ...) 验证 Windows 逻辑：
    # 此时 _resolve_control 已被替换，按 Windows 路径继续执行。
    rc = globals().get("_resolve_control")
    if rc is not None and getattr(rc, "__module__", "") != __name__:
        return False
    wc = globals().get("_window_control")
    if wc is not None and getattr(wc, "__module__", "") != __name__:
        return False
    return auto is None


def _call_mac_ax(fn_name: str, *args, **kwargs):
    from . import macos_ax
    try:
        return getattr(macos_ax, fn_name)(*args, **kwargs)
    except macos_ax.MacAXError as exc:
        raise UiaError(exc.code, exc.message, exc.data)


def accessibility_status() -> dict:
    if IS_MACOS:
        from . import macos_ax
        return macos_ax.accessibility_permission_status()
    return {"platform": "win32" if IS_WINDOWS else "other", "available": IS_WINDOWS, "trusted": IS_WINDOWS}


def open_accessibility_settings() -> dict:
    if IS_MACOS:
        from . import macos_ax
        return macos_ax.open_accessibility_settings()
    return {"ok": False, "error": "仅 macOS 需要打开辅助功能设置"}


def _children(ctrl) -> list:
    try:
        return list(ctrl.GetChildren() or [])
    except Exception:
        return []


def _bounds(ctrl) -> dict:
    try:
        r = ctrl.BoundingRectangle
        return rect_dict(r.left, r.top, r.right, r.bottom)
    except Exception:
        return {"x": 0, "y": 0, "width": 0, "height": 0}


def _pattern(ctrl, name: str):
    try:
        pid = getattr(auto.PatternId, name)
        return ctrl.GetPattern(pid)
    except Exception:
        return None


def _patterns(ctrl) -> list[str]:
    out = []
    for name in _PATTERN_NAMES:
        if _pattern(ctrl, name) is not None:
            out.append(name[:-7] if name.endswith("Pattern") else name)
    return out


def _ct(ctrl) -> str:
    try:
        return control_type_short(ctrl.ControlTypeName)
    except Exception:
        return "Unknown"


def _safe(obj, attr: str, default=""):
    try:
        v = getattr(obj, attr)
        return default if v is None else v
    except Exception:
        return default


def info(ctrl, with_patterns: bool = True) -> dict:
    data = {
        "controlType": _ct(ctrl),
        "name": str(_safe(ctrl, "Name", "")),
        "automationId": str(_safe(ctrl, "AutomationId", "")),
        "className": str(_safe(ctrl, "ClassName", "")),
        "bounds": _bounds(ctrl),
        "enabled": bool(_safe(ctrl, "IsEnabled", True)),
        "offscreen": bool(_safe(ctrl, "IsOffscreen", False)),
        "hwnd": int(_safe(ctrl, "NativeWindowHandle", 0) or 0),
        "processId": int(_safe(ctrl, "ProcessId", 0) or 0),
        # 只报告“这是密码框”，绝不读取/返回其 Value（记录与模型摘要都依赖这个标记）。
        "isPassword": bool(_safe(ctrl, "IsPassword", False)),
    }
    if with_patterns:
        data["patterns"] = _patterns(ctrl)
    return data


# ---------- Phase 5: one-call cached snapshots for bulk traversal ----------
# tree()/find() previously issued ~10 property RPCs + up to 8 GetPattern RPCs
# per node, then repeated several of them in _path_level(). A cache request
# scoped to the element only (never Descendants/Subtree: Chromium trees can
# hang for minutes) fetches the same values in one UIA call. It stays inside
# the already-existing per-level GetChildren walk and falls back to the live
# getters for non-COM/fake controls or any provider that rejects the cache.
_CACHE_TLS = threading.local()


def _cache_requests():
    reqs = getattr(_CACHE_TLS, "reqs", None)
    if reqs is not None:
        return reqs
    from uiautomation import uiautomation as _uiam
    com = _uiam._AutomationClient.instance().IUIAutomation
    props = auto.PropertyId
    base = [
        props.ControlTypeProperty, props.NameProperty, props.AutomationIdProperty,
        props.ClassNameProperty, props.BoundingRectangleProperty, props.IsEnabledProperty,
        props.IsOffscreenProperty, props.NativeWindowHandleProperty, props.ProcessIdProperty,
        props.IsPasswordProperty,
    ]
    avail = [(name, getattr(props, "Is" + name + "AvailableProperty")) for name in _PATTERN_NAMES]
    plain = com.CreateCacheRequest()
    patterns = com.CreateCacheRequest()
    for pid in base:
        plain.AddProperty(pid)
        patterns.AddProperty(pid)
    for _name, pid in avail:
        patterns.AddProperty(pid)
    plain.TreeScope = 1   # TreeScope_Element
    patterns.TreeScope = 1
    reqs = (plain, patterns, avail)
    _CACHE_TLS.reqs = reqs
    return reqs


class _CachedNode:
    """Immutable snapshot of one element's cached UIA properties."""

    __slots__ = ("ct", "name", "aid", "cls", "bounds", "enabled", "offscreen",
                 "hwnd", "process_id", "is_password", "patterns")

    def info(self, with_patterns: bool) -> dict:
        data = {
            "controlType": self.ct,
            "name": self.name,
            "automationId": self.aid,
            "className": self.cls,
            "bounds": dict(self.bounds),
            "enabled": self.enabled,
            "offscreen": self.offscreen,
            "hwnd": self.hwnd,
            "processId": self.process_id,
            "isPassword": self.is_password,
        }
        if with_patterns:
            data["patterns"] = list(self.patterns)
        return data

    def path_level(self, index: int) -> dict:
        aid = self.aid
        if aid.isdigit() and self.hwnd > 0 and str(self.hwnd) == aid:
            aid = ""
        return {
            "controlType": self.ct,
            "name": self.name,
            "automationId": aid,
            "className": normalize_class_name(self.cls),
            "index": int(index),
        }


def _cached_snapshot(ctrl, with_patterns: bool):
    """Return a _CachedNode, or None to request the legacy live-read fallback."""
    try:
        el = ctrl.Element
        if el is None or not hasattr(el, "BuildUpdatedCache"):
            return None
        plain_req, pattern_req, avail = _cache_requests()
        cached = el.BuildUpdatedCache(pattern_req if with_patterns else plain_req)
        if cached is None:
            return None
        try:
            ct = control_type_short(auto.ControlTypeNames[cached.CachedControlType])
        except Exception:
            ct = "Unknown"
        r = cached.CachedBoundingRectangle
        node = _CachedNode()
        node.ct = ct
        node.name = str(cached.CachedName or "")
        node.aid = str(cached.CachedAutomationId or "")
        node.cls = str(cached.CachedClassName or "")
        node.bounds = rect_dict(r.left, r.top, r.right, r.bottom)
        enabled = cached.CachedIsEnabled
        node.enabled = True if enabled is None else bool(enabled)
        node.offscreen = bool(cached.CachedIsOffscreen)
        node.hwnd = int(cached.CachedNativeWindowHandle or 0)
        node.process_id = int(cached.CachedProcessId or 0)
        node.is_password = bool(cached.CachedIsPassword)
        if with_patterns:
            get = cached.GetCachedPropertyValue
            node.patterns = [name[:-7] if name.endswith("Pattern") else name
                             for name, pid in avail if bool(get(pid))]
        else:
            node.patterns = []
        return node
    except Exception:
        return None


def _locator_matches_cached(node: _CachedNode, locator: dict) -> bool:
    ct = str(locator.get("controlType") or "")
    if ct and node.ct != control_type_short(ct):
        return False
    aid = locator.get("automationId")
    if aid is not None and str(aid) != "" and node.aid != str(aid):
        return False
    cls = locator.get("className")
    if cls is not None and str(cls) != "" and node.cls != str(cls):
        return False
    name = locator.get("name")
    if name is not None and str(name) != "" and node.name != str(name):
        return False
    contains = locator.get("nameContains")
    if contains is not None and str(contains) != "" and str(contains).lower() not in node.name.lower():
        return False
    return True


def _iter_children(ctrl):
    """Yield direct children lazily so find() can stop without reading trailing siblings."""
    first = getattr(ctrl, "GetFirstChildControl", None)
    if first is None:
        yield from _children(ctrl)
        return
    try:
        ch = first()
    except Exception:
        return
    while ch is not None:
        yield ch
        try:
            ch = ch.GetNextSiblingControl()
        except Exception:
            return


def _path_level(ctrl, index: int) -> dict:
    aid = str(_safe(ctrl, "AutomationId", ""))
    # WinForms gives unnamed container controls (Panel/SplitContainer/GroupBox...)
    # an AutomationId equal to their own HWND decimal string. That changes every
    # time a window is recreated, so never store it as an anchor. (Real Win32
    # numeric control IDs are NOT equal to NativeWindowHandle and are kept.)
    if aid.isdigit():
        try:
            hwnd_val = int(_safe(ctrl, "NativeWindowHandle", 0) or 0)
            if hwnd_val > 0 and str(hwnd_val) == aid:
                aid = ""
        except Exception:
            pass
    return {
        "controlType": _ct(ctrl),
        "name": str(_safe(ctrl, "Name", "")),
        "automationId": aid,
        "className": normalize_class_name(_safe(ctrl, "ClassName", "")),
        "index": int(index),
    }


def _runtime_id(ctrl):
    try:
        return tuple(ctrl.GetRuntimeId())
    except Exception:
        return None


def _index_of(parent, child) -> int:
    try:
        rid = _runtime_id(child)
        for i, c in enumerate(_children(parent)):
            if rid is not None and _runtime_id(c) == rid:
                return i
            if rid is None and _ct(c) == _ct(child) and _safe(c, "Name", "") == _safe(child, "Name", ""):
                return i
    except Exception:
        pass
    return -1


# ---------- 窗口定位 ----------
def _window_control(hwnd: int):
    """按句柄取 UIA 顶层窗口控件（比遍历整个桌面树快得多）。"""
    _ensure_com()
    if not win.exists(hwnd):
        raise UiaError("window_not_found", f"窗口已不存在（hwnd={hwnd}）")
    try:
        ctrl = auto.ControlFromHandle(int(hwnd))
    except Exception as exc:
        raise UiaError("uia_unavailable", f"无法通过 UIA 访问窗口 {hwnd}：{exc}")
    if ctrl is None:
        raise UiaError("uia_unavailable", f"窗口 {hwnd} 没有可用的 UIA 元素树（可能是自绘/游戏窗口）")
    return ctrl


def _window_desc(hwnd: int) -> dict:
    try:
        return win.get_window_info(hwnd)
    except Exception:
        return {"hwnd": int(hwnd), "title": "", "className": "", "processName": "", "pid": 0, "bounds": {}}


def _resolve_window(desc: dict) -> tuple[Any, dict]:
    desc = desc or {}
    strict = bool(desc.get("strict"))
    hwnd = int(desc.get("hwnd") or 0)
    if hwnd and win.exists(hwnd):
        # 句柄可能被系统复用给别的进程/别的窗口：先核对进程名+类名仍一致才直接用。
        # 不一致时继续走下面的标题/进程回退，绝不把动作发给别的窗口。
        cur = _window_desc(hwnd)
        want_proc = str(desc.get("processName") or "").lower()
        want_cls = str(desc.get("className") or "")
        want_pid = desc.get("pid") or desc.get("processId")
        cur_pid = cur.get("pid") or cur.get("processId") or 0
        pid_ok = not want_pid or (str(cur_pid).isdigit() and int(cur_pid) == int(want_pid))
        if (pid_ok and (not want_proc or str(cur.get("processName") or "").lower() == want_proc)
                and (not want_cls or _class_matches(want_cls, str(cur.get("className") or "")))):
            return _window_control(hwnd), cur
        if strict:
            raise UiaError("window_identity_changed", "目标窗口句柄身份已变化，严格模式拒绝切换窗口。")
    elif strict:
        raise UiaError("window_not_found", "原目标窗口已关闭或不存在，严格模式拒绝按名称重找其他窗口。")

    # 窗口被关闭/句柄变化：按进程名 + 标题重找
    proc = str(desc.get("processName") or "")
    title = str(desc.get("title") or "")
    cls = str(desc.get("className") or "")
    def _by_class(items):
        return [it for it in items if _class_matches(cls, str(it.get("className") or ""))] if cls else items

    hits = _by_class(win.find_windows(process_name_filter=proc, title_exact=title))
    if not hits and title:
        hits = _by_class(win.find_windows(process_name_filter=proc, title_contains=title))
    if not hits and proc:
        hits = _by_class(win.find_windows(process_name_filter=proc))
    if not hits:
        raise UiaError(
            "window_not_found",
            f"找不到目标窗口（进程={proc or '?'}，标题={title or '?'}），它可能已关闭",
        )
    hwnd = int(hits[0]["hwnd"])
    return _window_control(hwnd), _window_desc(hwnd)


# ---------- 描述符 ----------
def _climb_to_window(ctrl):
    root = auto.GetRootControl()
    root_rid = _runtime_id(root)
    chain = []
    cur = ctrl
    guard = 0
    while cur is not None and guard < 64:
        guard += 1
        rid = _runtime_id(cur)
        if rid is not None and root_rid is not None and rid == root_rid:
            break
        chain.append(cur)
        parent = None
        try:
            parent = cur.GetParentControl()
        except Exception:
            parent = None
        if parent is None:
            break
        p_rid = _runtime_id(parent)
        if p_rid is not None and root_rid is not None and p_rid == root_rid:
            break
        cur = parent
    chain.reverse()
    return chain  # [顶层窗口, ..., 目标]


def descriptor_of(ctrl) -> dict:
    chain = _climb_to_window(ctrl)
    if not chain:
        raise UiaError("element_not_found", "无法确定元素所属窗口")
    top = chain[0]
    hwnd = int(_safe(top, "NativeWindowHandle", 0) or 0)
    path = []
    parent = top
    for node in chain[1:]:
        idx = _index_of(parent, node)
        path.append(_path_level(node, idx))
        parent = node
    window = _window_desc(hwnd) if hwnd else {
        "hwnd": 0,
        "title": str(_safe(top, "Name", "")),
        "className": str(_safe(top, "ClassName", "")),
        "processName": "",
        "pid": int(_safe(top, "ProcessId", 0) or 0),
        "bounds": _bounds(top),
    }
    # 句柄存在时 _window_desc 返回原始 ClassName；描述符里存稳定归一化值。
    if window.get("className"):
        window["className"] = normalize_class_name(window.get("className"))
    # 顶层控件自身也作为描述符的兜底依据
    window["topControlType"] = _ct(top)
    window["topName"] = str(_safe(top, "Name", ""))
    window["topClassName"] = str(_safe(top, "ClassName", ""))
    return {"window": window, "path": path}


def _matches(ctrl, level: dict, ignore_name: bool = False) -> bool:
    want_ct = str(level.get("controlType") or "")
    if want_ct and _ct(ctrl) != want_ct:
        return False
    want_aid = str(level.get("automationId") or "")
    if want_aid and str(_safe(ctrl, "AutomationId", "")) != want_aid:
        return False
    want_cls = str(level.get("className") or "")
    if want_cls and not _class_matches(want_cls, str(_safe(ctrl, "ClassName", ""))):
        return False
    want_name = str(level.get("name") or "")
    if want_name and not ignore_name and str(_safe(ctrl, "Name", "")) != want_name:
        return False
    if not want_ct and not want_aid and not want_cls and not want_name:
        return False
    return True


def _resolve_from_window(window_ctrl, description: dict):
    path = list((description or {}).get("path") or [])
    # strict=True：生成脚本/可复用流程使用的严格模式。只接受逐字段完全匹配；
    # 不按兄弟 index 猜“名字变了但位置一样”的控件，也不忽略 name 放宽匹配 ——
    # 目标消失/改名时必须报错，绝不能把文本写进相邻的另一个输入框。
    strict = bool((description or {}).get("strict"))
    if strict:
        if not path:
            raise UiaError("invalid_args", "strict 模式需要非空 path（空路径会指向整个窗口，拒绝执行）")
        # Strict mode = breadth-first branch expansion, decide only at the LAST level.
        # Intermediate containers may match more than one child (e.g. a WinForms Panel
        # whose handle-derived AutomationId was stripped, leaving only ControlType +
        # stable class prefix as identity). Verify every branch until the leaf, then
        # accept ONLY exactly one final candidate; 0 → element_not_found, >1 → ambiguous.
        # Never use index to pick among final candidates.
        candidates = [window_ctrl]
        for depth, level in enumerate(path):
            nxt: list[Any] = []
            seen: set[Any] = set()
            for cand_parent in candidates:
                for ch in _children(cand_parent):
                    if not _matches(ch, level):
                        continue
                    rid = _runtime_id(ch)
                    key: Any = rid if rid is not None else id(ch)
                    if key in seen:
                        continue
                    seen.add(key)
                    nxt.append(ch)
            if not nxt:
                raise UiaError(
                    "element_not_found",
                    f"strict 第 {depth + 1} 层无匹配（期望 {level.get('controlType')} {level.get('name')!r} "
                    f"id={level.get('automationId')!r}）；已拒绝按位置猜测",
                    {"depth": depth, "level": level, "strict": True},
                )
            candidates = nxt
        if len(candidates) != 1:
            raise UiaError(
                "ambiguous_element",
                f"strict 模式最终匹配到 {len(candidates)} 个元素（期望唯一）；拒绝猜测",
                {"count": len(candidates), "strict": True},
            )
        return candidates[0]
    parent = window_ctrl
    for depth, level in enumerate(path):
        children = _children(parent)
        if not children:
            raise UiaError(
                "element_not_found",
                f"第 {depth + 1} 层没有子元素（目标：{level.get('controlType')} {level.get('name')!r}）",
                {"depth": depth, "level": level},
            )
        idx = int(level.get("index", -1))
        picked = None
        want_ct = str(level.get("controlType") or "")
        want_aid = str(level.get("automationId") or "")
        want_cls = str(level.get("className") or "")
        want_name = str(level.get("name") or "")
        # 1) 严格匹配：controlType + automationId + className + name 全部一致
        matched = [c for c in children if _matches(c, level)]
        if matched:
            # `index` is the child's absolute sibling index (as written by
            # _path_level). It is NOT relative to the filtered `matched` list.
            # WPF commonly exposes many DataItems with the same Name (e.g.
            # "OrderRow"); using matched[idx] shifted rows 0..2 to 1,2,0.
            # Prefer the same absolute-index child when it still matches.
            if 0 <= idx < len(children) and _matches(children[idx], level):
                picked = children[idx]
            else:
                picked = matched[0]
        elif 0 <= idx < len(children) and want_ct and _ct(children[idx]) == want_ct:
            # 2) 名称变了（动态文本等）：同一位置且控件类型一致，视为同一个元素
            picked = children[idx]
        elif want_aid or want_cls or not want_name:
            # 3) 有稳定锚点（automationId/className）或本来就没写名字：忽略 name 再找
            relaxed = [c for c in children if _matches(c, level, ignore_name=True)]
            if relaxed:
                if 0 <= idx < len(children) and _matches(children[idx], level, ignore_name=True):
                    picked = children[idx]
                else:
                    picked = relaxed[0]
        if picked is None:
            cand = [
                {"controlType": _ct(c), "name": str(_safe(c, "Name", ""))[:40], "automationId": str(_safe(c, "AutomationId", ""))}
                for c in children[:6]
            ]
            raise UiaError(
                "element_not_found",
                f"第 {depth + 1} 层找不到元素（期望 {level.get('controlType')} {level.get('name')!r}）；当前候选：{cand}",
                {"depth": depth, "level": level, "candidates": cand},
            )
        parent = picked
    return parent


def _resolve_control(description: dict):
    """Internal: returns a live COM control; call only on the STA UIA thread."""
    _ensure_com()
    if not isinstance(description, dict) or not description.get("window"):
        raise UiaError("invalid_args", "元素描述符格式不对：需要 {window, path}")
    wdesc = dict(description["window"])
    if description.get("strict"):
        wdesc["strict"] = True
    window_ctrl, _ = _resolve_window(wdesc)
    return _resolve_from_window(window_ctrl, description)


def focused() -> dict:
    """当前键盘焦点元素（只读描述符；可能含密码框标记 ``isPassword``，不读取其值）。"""
    if _use_mac_ax():
        return _call_mac_ax('focused')
    _ensure_com()
    try:
        ctrl = auto.GetFocusedControl()
    except Exception as exc:
        raise UiaError("uia_unavailable", f"读取焦点元素失败：{exc}")
    if ctrl is None:
        raise UiaError("no_focus", "当前没有可用的焦点元素")
    desc = descriptor_of(ctrl)
    return {"descriptor": desc, "info": info(ctrl, with_patterns=True)}


# ---------- 树 / 查找 / 取点 ----------
def _make_tree_node(ctrl, path: list, depth: int, max_depth: int, max_children: int, budget: dict,
                    with_patterns=False, cached: _CachedNode | None = None) -> dict:
    budget["count"] += 1
    node = (cached.info(with_patterns) if cached is not None
            else info(ctrl, with_patterns=with_patterns))
    node["path"] = path
    node["depth"] = depth
    node["key"] = ".".join(str(p.get("index", 0)) for p in path) or "root"
    try:
        children = _children(ctrl)
    except Exception:
        children = []
    node["childCount"] = len(children)
    node["children"] = []
    if depth < max_depth and children and budget["count"] < budget["max"]:
        for i, ch in enumerate(children[:max_children]):
            if budget["count"] >= budget["max"]:
                break
            child_cached = _cached_snapshot(ch, with_patterns)
            child_path = path + [child_cached.path_level(i) if child_cached is not None
                                  else _path_level(ch, i)]
            node["children"].append(
                _make_tree_node(ch, child_path, depth + 1, max_depth, max_children, budget,
                                with_patterns, child_cached)
            )
    return node


def tree(hwnd: int, max_depth: int = 4, max_children: int = 40, max_nodes: int = 600, with_patterns: bool = False) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('tree', hwnd, max_depth=max_depth, max_children=max_children, max_nodes=max_nodes, with_patterns=with_patterns)
    window_ctrl = _window_control(hwnd)
    window = _window_desc(hwnd)
    budget = {"count": 0, "max": max(10, int(max_nodes))}
    root = _make_tree_node(
        window_ctrl,
        [],
        0,
        max(0, min(8, int(max_depth))),
        max(1, min(200, int(max_children))),
        budget,
        with_patterns=with_patterns,
        cached=_cached_snapshot(window_ctrl, with_patterns),
    )
    return {
        "window": window,
        "root": root,
        "truncated": budget["count"] >= budget["max"],
        "nodeCount": budget["count"],
    }


def _locator_matches(ctrl, locator: dict) -> bool:
    ct = str(locator.get("controlType") or "")
    if ct and _ct(ctrl) != control_type_short(ct):
        return False
    aid = locator.get("automationId")
    if aid is not None and str(aid) != "":
        if str(_safe(ctrl, "AutomationId", "")) != str(aid):
            return False
    cls = locator.get("className")
    if cls is not None and str(cls) != "":
        if str(_safe(ctrl, "ClassName", "")) != str(cls):
            return False
    name = locator.get("name")
    if name is not None and str(name) != "":
        if str(_safe(ctrl, "Name", "")) != str(name):
            return False
    contains = locator.get("nameContains")
    if contains is not None and str(contains) != "":
        if str(contains).lower() not in str(_safe(ctrl, "Name", "")).lower():
            return False
    return True


def find(hwnd: int, locator: dict, max_depth: int = 8, limit: int = 10, max_nodes: int = 3000) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('find', hwnd, locator, max_depth=max_depth, limit=limit, max_nodes=max_nodes)
    if not isinstance(locator, dict):
        raise UiaError("invalid_args", "locator 必须是对象")
    window_ctrl = _window_control(hwnd)
    window = _window_desc(hwnd)
    max_depth = max(0, min(14, int(max_depth)))
    limit = max(1, min(200, int(limit)))
    scanned = {"n": 0}
    budget = max(50, int(max_nodes))
    matches: list[dict] = []

    def walk(ctrl, cached: _CachedNode | None, path: list, depth: int):
        if len(matches) >= limit or scanned["n"] >= budget:
            return
        scanned["n"] += 1
        node_info = None
        if path:
            if cached is not None:
                if _locator_matches_cached(cached, locator):
                    node_info = cached.info(with_patterns=True)
            elif _locator_matches(ctrl, locator):
                node_info = info(ctrl, with_patterns=True)
        if node_info is not None:
            matches.append(
                {
                    "descriptor": {"window": window, "path": path},
                    "info": node_info,
                }
            )
            if len(matches) >= limit:
                return
        if depth >= max_depth:
            return
        for i, ch in enumerate(_iter_children(ctrl)):
            if len(matches) >= limit or scanned["n"] >= budget:
                break
            child_cached = _cached_snapshot(ch, True)
            walk(ch, child_cached,
                 path + [child_cached.path_level(i) if child_cached is not None
                         else _path_level(ch, i)], depth + 1)

    walk(window_ctrl, None, [], 0)
    index = locator.get("index")
    if index is not None:
        try:
            n = int(index)
        except Exception:
            n = 1
        chosen = matches[n - 1] if 1 <= n <= len(matches) else None
        return {"found": chosen is not None, "matches": [chosen] if chosen else [], "scanned": scanned["n"], "total": len(matches)}
    return {"found": bool(matches), "matches": matches, "scanned": scanned["n"], "total": len(matches)}


def at_point(x: int, y: int) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('at_point', x, y)
    _ensure_com()
    try:
        ctrl = auto.ControlFromPoint(int(x), int(y))
    except Exception as exc:
        raise UiaError("uia_unavailable", f"取点失败：{exc}")
    if ctrl is None:
        raise UiaError("element_not_found", f"坐标 ({x}, {y}) 处没有 UIA 元素")
    desc = descriptor_of(ctrl)
    return {"descriptor": desc, "info": info(ctrl, with_patterns=True), "window": desc["window"]}


def pick_at_cursor(delay_ms: int = 3000, prompt: str = "") -> dict:
    """倒计时结束后取鼠标指针下的 UIA 元素（供编辑器「拾取桌面元素」使用）。"""
    if _use_mac_ax():
        return _call_mac_ax('pick_at_cursor', delay_ms=delay_ms, prompt=prompt)
    _ensure_com()
    delay = max(0, min(15000, int(delay_ms or 0)))
    if delay:
        time.sleep(delay / 1000.0)
    x, y = cursor_pos()
    try:
        ctrl = auto.ControlFromPoint(int(x), int(y))
    except Exception as exc:
        raise UiaError("uia_unavailable", f"取点失败：{exc}")
    if ctrl is None:
        raise UiaError("element_not_found", f"鼠标位置 ({x}, {y}) 处没有可用的 UIA 元素")
    desc = descriptor_of(ctrl)
    return {
        "descriptor": desc,
        "info": info(ctrl, with_patterns=True),
        "window": desc["window"],
        "cursor": {"x": int(x), "y": int(y)},
    }


# ---------- 动作 ----------
def _control_bounds(ctrl) -> dict:
    return _bounds(ctrl)


def click(
    description: Optional[dict] = None,
    x: Optional[int] = None,
    y: Optional[int] = None,
    button: str = "left",
    click_count: int = 1,
    mode: str = "auto",
    activate: bool = True,
) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('click', description, x, y, button=button, click_count=click_count, mode=mode, activate=activate)
    ctrl = None
    window = None
    if description:
        ctrl = _resolve_control(description)
        window = description.get("window") or {}
        bounds = _control_bounds(ctrl)
        cx, cy = rect_center(bounds)
        ctype = _ct(ctrl)
    elif x is not None and y is not None:
        cx, cy = int(x), int(y)
        ctype = ""
    else:
        raise UiaError("invalid_args", "click 需要 element 描述符，或提供 x / y 坐标")

    button = (button or "left").lower()
    click_count = max(1, int(click_count))
    mode = (mode or "auto").lower()

    if ctrl is not None and activate and window.get("hwnd"):
        try:
            win.activate(int(window["hwnd"]))
            time.sleep(0.06)
        except Exception:
            pass
        # If the window was minimized, the pre-activation UIA bounds are the
        # off-screen minimized rectangle. Re-read the element after restore so a
        # mouse click lands on the real control instead of at -32000,-32000.
        try:
            ctrl = _resolve_control(description)
            bounds = _control_bounds(ctrl)
            cx, cy = rect_center(bounds)
            ctype = _ct(ctrl)
        except Exception:
            pass

    if mode in ("auto", "invoke") and ctrl is not None and button == "left" and click_count == 1:
        inv = _pattern(ctrl, "InvokePattern")
        if inv is not None and (mode == "invoke" or ctype in _INVOKE_FIRST_TYPES):
            try:
                inv.Invoke()
                return {"ok": True, "method": "invoke", "x": cx, "y": cy, "controlType": ctype}
            except Exception as exc:
                if mode == "invoke":
                    raise UiaError("invoke_failed", f"UIA invoke 失败：{exc}")
                # 继续走鼠标点击

    if ctrl is not None and (cx == 0 and cy == 0):
        raise UiaError("no_bounds", "元素没有可用坐标（可能被隐藏或未渲染）")
    mouse_click(cx, cy, button=button, click_count=click_count)
    return {"ok": True, "method": "mouse", "x": cx, "y": cy, "controlType": ctype}


def _read_value(ctrl) -> Optional[str]:
    # A password editor's ValuePattern exposes the secret to UIA. Never read
    # it, including for write readback: this layer only reports the fact of
    # the write, not the credential.
    try:
        if bool(getattr(ctrl, "IsPassword", False)):
            return None
    except Exception:
        return None
    p = _pattern(ctrl, "ValuePattern")
    if p is not None:
        try:
            return str(p.Value).rstrip("\r\n")
        except Exception:
            return None
    return None


def set_value(description: dict, text: str, mode: str = "auto", clear: bool = True, activate: bool = True) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('set_value', description, text, mode=mode, clear=clear, activate=activate)
    ctrl = _resolve_control(description)
    window = description.get("window") or {}
    mode = (mode or "auto").lower()
    text = "" if text is None else str(text)
    try:
        is_password = bool(getattr(ctrl, "IsPassword", False))
    except Exception:
        is_password = False

    if mode in ("auto", "value"):
        p = _pattern(ctrl, "ValuePattern")
        if p is not None:
            try:
                readonly = bool(getattr(p, "IsReadOnly", False))
            except Exception:
                readonly = False
            if not readonly:
                try:
                    p.SetValue(text)
                    time.sleep(0.08)
                    readback = None if is_password else _read_value(ctrl)
                    if mode == "value" or is_password or (readback is not None and readback.rstrip("\r") == text):
                        return {"ok": True, "method": "value", "readback": readback}
                except Exception as exc:
                    if mode == "value":
                        raise UiaError("set_value_failed", f"ValuePattern 写入失败：{exc}")
        elif mode == "value":
            raise UiaError("no_value_pattern", "该元素不支持 ValuePattern（请改用 mode=keys）")

    # 键盘输入兜底：激活窗口 → 聚焦 → 清空 → Unicode 注入 → 回读。
    # 前台锁/焦点被抢时键会打到别的窗口，所以读回不一致就重新激活再试（最多 3 次）；
    # 只有 clear=True 才允许重试（否则会叠加输入）。
    hwnd = int(window.get("hwnd") or 0)
    readback = None
    for attempt in range(3):
        if activate and hwnd:
            try:
                win.activate(hwnd)
                time.sleep(0.12)
            except Exception:
                pass
        # 真实鼠标点一下目标控件：UIA 的 SetFocus 在部分窗口（尤其前台锁/对话框）里
        # 会「返回成功但键盘焦点没过去」，只点 SetFocus 会导致按键落到别的窗口。
        bounds = _control_bounds(ctrl)
        cx, cy = rect_center(bounds)
        if cx or cy:
            mouse_click(cx, cy, click_count=1)
            time.sleep(0.15)
        else:
            # 没有屏幕坐标（离屏/无窗口控件）才退回 UIA SetFocus；点得到时不要调用它，
            # 某些窗口里 SetFocus 会把刚点进去的键盘焦点又挪走。
            try:
                ctrl.SetFocus()
            except Exception:
                pass
            time.sleep(0.08)
        if clear:
            # 优先用 ValuePattern 清空：Ctrl+A 可能被别的程序注册成全局快捷键而切走前台；
            # 没有 ValuePattern 的控件才退回 Ctrl+A，并在按键后确认前台没被切走。
            cleared = False
            val_pat = _pattern(ctrl, "ValuePattern")
            if val_pat is not None:
                try:
                    if not bool(getattr(val_pat, "IsReadOnly", False)):
                        val_pat.SetValue("")
                        time.sleep(0.05)
                        cleared = True
                except Exception:
                    cleared = False
            if not cleared:
                hotkey([VK_CONTROL, ord("A")])
                time.sleep(0.04)
                press_vk(VK_BACK)
                time.sleep(0.04)
            # 无论哪种清空方式，注入文本前确认目标窗口仍在前台；被切走就重新激活并点一下
            try:
                fg = int(ctypes.windll.user32.GetForegroundWindow())
            except Exception:
                fg = hwnd
            if hwnd and fg != hwnd:
                try:
                    win.activate(hwnd)
                    time.sleep(0.12)
                except Exception:
                    pass
                if cx or cy:
                    mouse_click(cx, cy, click_count=1)
                    time.sleep(0.12)
        type_text(text)
        time.sleep(0.15)
        readback = None if is_password else _read_value(ctrl)
        if readback is None or readback.rstrip("\r") == text:
            break
        if not clear:
            break
    # A key-injection loop is not success merely because it ran. If we can
    # read the control back and the text did not stick (read-only, disabled,
    # focus stolen, etc.), report failure so the workflow can branch/error.
    if not is_password and readback is not None and readback.rstrip("\r") != text:
        return {
            "ok": False,
            "method": "keys",
            "readback": readback,
            "error": "写入后回读不一致（目标可能只读、禁用或输入未生效）",
        }
    return {"ok": True, "method": "keys", "readback": readback}


def get_text(description: dict, mode: str = "auto", max_length: int = 20000) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('get_text', description, mode=mode, max_length=max_length)
    ctrl = _resolve_control(description)
    mode = (mode or "auto").lower()
    max_length = max(1, min(200000, int(max_length)))
    try:
        is_password = bool(getattr(ctrl, "IsPassword", False))
    except Exception:
        is_password = True

    def _value():
        if is_password:
            return None
        p = _pattern(ctrl, "ValuePattern")
        if p is None:
            return None
        try:
            return str(p.Value or "").rstrip("\r\n")
        except Exception:
            return None

    def _text():
        if is_password:
            return None
        p = _pattern(ctrl, "TextPattern")
        if p is None:
            return None
        try:
            rng = p.DocumentRange
            return str(rng.GetText(max_length) or "").rstrip("\r\n")
        except Exception:
            return None

    def _name():
        return str(_safe(ctrl, "Name", "") or "")

    if mode == "value":
        v = _value()
        if is_password:
            raise UiaError("password_protected", "密码输入框内容不可读取")
        if v is None:
            raise UiaError("no_value_pattern", "该元素不支持 ValuePattern")
        return {"text": v, "source": "value"}
    if mode == "text":
        t = _text()
        if is_password:
            raise UiaError("password_protected", "密码输入框内容不可读取")
        if t is None:
            raise UiaError("no_text_pattern", "该元素不支持 TextPattern")
        return {"text": t, "source": "text"}
    if mode == "name":
        return {"text": _name(), "source": "name"}

    v = _value()
    # An empty ValuePattern value is a real value (e.g. an empty search box);
    # it must not silently degrade to the control's Name ("订单搜索框").
    if v is not None:
        return {"text": v, "source": "value"}
    t = _text()
    if t is not None:
        return {"text": t, "source": "text"}
    return {"text": _name(), "source": "name"}


def get_attribute(description: dict) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('get_attribute', description)
    ctrl = _resolve_control(description)
    data = info(ctrl, with_patterns=True)
    if not data.get("isPassword"):
        try:
            data["value"] = _read_value(ctrl)
        except Exception:
            data["value"] = None
    else:
        data["value"] = None
    for attr, key in [
        ("HasKeyboardFocus", "hasFocus"),
        ("IsKeyboardFocusable", "focusable"),
        ("HelpText", "helpText"),
        ("AcceleratorKey", "acceleratorKey"),
        ("AccessKey", "accessKey"),
        ("IsPassword", "isPassword"),
    ]:
        try:
            data[key] = getattr(ctrl, attr)
        except Exception:
            pass
    return data


def focus(description: dict, activate: bool = True) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('focus', description, activate=activate)
    ctrl = _resolve_control(description)
    window = description.get("window") or {}
    if activate and window.get("hwnd"):
        try:
            win.activate(int(window["hwnd"]))
            time.sleep(0.08)
        except Exception:
            pass
    ok = True
    try:
        ctrl.SetFocus()
    except Exception:
        ok = False
    return {"ok": ok}


def _visible(ctrl) -> bool:
    if _safe(ctrl, "IsOffscreen", False):
        return False
    b = _bounds(ctrl)
    return bool(b["width"] > 0 and b["height"] > 0)


def inspect_existing(description: dict, state: str = "exists") -> dict:
    if _use_mac_ax():
        return _call_mac_ax('inspect_existing', description, state=state)
    state = (state or "exists").lower()
    try:
        ctrl = _resolve_control(description)
    except UiaError as exc:
        if state == "absent":
            return {"matched": True, "exists": False, "visible": False}
        return {"matched": False, "exists": False, "visible": False, "error": exc.message}
    exists = True
    visible = _visible(ctrl)
    if state == "visible":
        matched = visible
    elif state == "absent":
        matched = False
    else:
        matched = True
    return {"matched": matched, "exists": exists, "visible": visible, "info": info(ctrl, with_patterns=True)}


def wait_element(description: dict, timeout_sec: float = 5.0, interval_ms: int = 250, state: str = "exists") -> dict:
    if _use_mac_ax():
        return _call_mac_ax('wait_element', description, timeout_sec=timeout_sec, interval_ms=interval_ms, state=state)
    state = (state or "exists").lower()
    timeout = max(0.0, min(120.0, float(timeout_sec)))
    interval = max(0.05, min(5.0, float(interval_ms) / 1000.0))
    started = time.time()
    last_info = None
    last_error = ""
    while True:
        try:
            ctrl = _resolve_control(description)
            exists = True
            visible = _visible(ctrl)
            last_info = info(ctrl, with_patterns=True)
            matched = (state == "visible" and visible) or (state in ("exists", "present") and exists)
        except UiaError as exc:
            exists = False
            visible = False
            matched = state == "absent"
            last_error = exc.message
        if matched:
            return {
                "found": True,
                "elapsedMs": int((time.time() - started) * 1000),
                "exists": exists,
                "visible": visible,
                "info": last_info,
            }
        if time.time() - started >= timeout:
            return {
                "found": False,
                "elapsedMs": int((time.time() - started) * 1000),
                "exists": exists,
                "visible": visible,
                "info": last_info,
                "error": last_error or f"等待超时：{state}",
            }
        time.sleep(interval)


def pattern_action(description: dict, action: str, activate: bool = True) -> dict:
    if _use_mac_ax():
        return _call_mac_ax('pattern_action', description, action, activate=activate)
    ctrl = _resolve_control(description)
    window = description.get("window") or {}
    action = (action or "").lower()
    if activate and window.get("hwnd"):
        try:
            win.activate(int(window["hwnd"]))
            time.sleep(0.06)
        except Exception:
            pass

    if action == "invoke":
        p = _pattern(ctrl, "InvokePattern")
        if p is None:
            raise UiaError("no_invoke_pattern", "该元素不支持 Invoke（可改用 click）")
        p.Invoke()
        return {"ok": True, "action": action}
    if action in ("toggle", "check", "uncheck"):
        p = _pattern(ctrl, "TogglePattern")
        if p is None:
            raise UiaError("no_toggle_pattern", "该元素不支持 Toggle/勾选")

        def toggle_state() -> str | None:
            try:
                v = p.ToggleState
                n = int(v)
                return {0: "off", 1: "on", 2: "indeterminate"}.get(n, str(v))
            except Exception:
                return None

        if action == "toggle":
            p.Toggle()
            time.sleep(0.1)
            return {"ok": True, "action": action, "state": toggle_state()}
        # check / uncheck：按需点击
        want_on = action == "check"
        on = toggle_state() == "on"
        if on != want_on:
            p.Toggle()
            time.sleep(0.1)
        return {"ok": True, "action": action, "state": toggle_state()}
    if action == "select":
        p = _pattern(ctrl, "SelectionItemPattern")
        if p is None:
            raise UiaError("no_selection_pattern", "该元素不支持 SelectionItem（可改用 click）")
        p.Select()
        time.sleep(0.08)
        return {"ok": True, "action": action, "selected": bool(_safe(p, "IsSelected", True))}
    if action in ("expand", "collapse"):
        p = _pattern(ctrl, "ExpandCollapsePattern")
        if p is None:
            raise UiaError("no_expand_pattern", "该元素不支持展开/收起")
        if action == "expand":
            p.Expand()
        else:
            p.Collapse()
        time.sleep(0.1)
        try:
            v = int(getattr(p, "ExpandCollapseState"))
            st = {0: "collapsed", 1: "expanded", 2: "partially_expanded", 3: "leaf_node"}.get(v, str(v))
        except Exception:
            st = None
        return {"ok": True, "action": action, "state": st}
    if action == "scroll_into_view":
        p = _pattern(ctrl, "ScrollItemPattern")
        if p is None:
            raise UiaError("no_scroll_item_pattern", "该元素不支持 ScrollIntoView")
        p.ScrollIntoView()
        return {"ok": True, "action": action}
    raise UiaError("invalid_args", f"不支持的动作: {action}（可用 invoke/toggle/check/uncheck/select/expand/collapse/scroll_into_view）")


def screenshot(description: Optional[dict] = None, hwnd: Optional[int] = None, save_path: str = "") -> dict:
    """截取元素区域（或其所在窗口）到 PNG，默认存到系统临时目录。"""
    if _use_mac_ax():
        return _call_mac_ax('screenshot', description, hwnd=hwnd, save_path=save_path)
    import os
    import tempfile

    from PIL import ImageGrab

    bounds = None
    if description:
        ctrl = _resolve_control(description)
        bounds = _control_bounds(ctrl)
    elif hwnd:
        bounds = win.get_window_info(int(hwnd))["bounds"]
    else:
        raise UiaError("invalid_args", "screenshot 需要 element 描述符或 hwnd")
    if not bounds or bounds["width"] <= 0 or bounds["height"] <= 0:
        raise UiaError("no_bounds", "目标区域没有有效尺寸")
    path = save_path.strip() or os.path.join(tempfile.gettempdir(), f"rpa-shot-{int(time.time() * 1000)}.png")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    img = ImageGrab.grab(bbox=(bounds["x"], bounds["y"], bounds["x"] + bounds["width"], bounds["y"] + bounds["height"]), all_screens=True)
    img.save(path)
    return {"path": path, "width": img.width, "height": img.height, "bounds": bounds}


# Public UIA entry points are wrapped only after every definition exists.
# `_resolve_control` deliberately remains private: it returns a live COM
# control and must never be handed to another thread.
_UIA_PUBLIC_NAMES = (
    "info", "descriptor_of", "focused", "tree", "find", "at_point",
    "pick_at_cursor", "click", "set_value", "get_text", "get_attribute",
    "focus", "inspect_existing", "wait_element", "pattern_action", "screenshot",
)


def _wrap_uia_public(fn):
    name = getattr(fn, "__name__", "uia")

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        timeout = _uia_task_timeout(name, args, kwargs)
        return _run_in_uia_thread(lambda: fn(*args, **kwargs), timeout=timeout)

    wrapped._uia_sta_wrapped = True  # type: ignore[attr-defined]
    return wrapped


for _uia_name in _UIA_PUBLIC_NAMES:
    globals()[_uia_name] = _wrap_uia_public(globals()[_uia_name])
del _uia_name
