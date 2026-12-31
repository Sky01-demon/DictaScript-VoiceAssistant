"""Windows 窗口枚举与窗口级操作（纯 ctypes，不依赖第三方库）。"""
from __future__ import annotations

import ctypes
import sys
import time
from ctypes import wintypes as wt

from .common import ensure_dpi_aware

ensure_dpi_aware()

if sys.platform == 'win32':
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_APPWINDOW = 0x00040000
    GW_OWNER = 4

    SW_HIDE = 0
    SW_SHOWNORMAL = 1
    SW_SHOWMINIMIZED = 2
    SW_MAXIMIZE = 3
    SW_SHOWNOACTIVATE = 4
    SW_SHOW = 5
    SW_MINIMIZE = 6
    SW_RESTORE = 9

    WM_CLOSE = 0x0010
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    EnumWindowsProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    user32.EnumWindows.argtypes = [EnumWindowsProc, wt.LPARAM]
    user32.EnumWindows.restype = wt.BOOL
    user32.IsWindow.argtypes = [wt.HWND]
    user32.IsWindow.restype = wt.BOOL
    user32.IsWindowVisible.argtypes = [wt.HWND]
    user32.IsWindowVisible.restype = wt.BOOL
    user32.IsWindowEnabled.argtypes = [wt.HWND]
    user32.IsWindowEnabled.restype = wt.BOOL
    user32.IsIconic.argtypes = [wt.HWND]
    user32.IsIconic.restype = wt.BOOL
    user32.IsZoomed.argtypes = [wt.HWND]
    user32.IsZoomed.restype = wt.BOOL
    user32.GetForegroundWindow.restype = wt.HWND
    user32.GetWindow.argtypes = [wt.HWND, wt.UINT]
    user32.GetWindow.restype = wt.HWND
    user32.GetWindowTextLengthW.argtypes = [wt.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user32.GetWindowThreadProcessId.restype = wt.DWORD
    user32.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
    user32.GetWindowLongW.restype = ctypes.c_long
    user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wt.BOOL
    user32.SetForegroundWindow.argtypes = [wt.HWND]
    user32.SetForegroundWindow.restype = wt.BOOL
    user32.BringWindowToTop.argtypes = [wt.HWND]
    user32.BringWindowToTop.restype = wt.BOOL
    user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
    user32.AttachThreadInput.restype = wt.BOOL
    user32.SetFocus.argtypes = [wt.HWND]
    user32.SetFocus.restype = wt.HWND
    user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user32.PostMessageW.restype = wt.BOOL
    user32.MoveWindow.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.BOOL]
    user32.MoveWindow.restype = wt.BOOL
    user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetWindowRect.restype = wt.BOOL
    user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
    user32.GetClientRect.restype = wt.BOOL
    user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
    user32.ClientToScreen.restype = wt.BOOL
    user32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    user32.SetWindowPos.restype = wt.BOOL
    user32.SendMessageTimeoutW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
    user32.MonitorFromWindow.restype = wt.HANDLE
    user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.c_void_p]
    user32.GetMonitorInfoW.restype = wt.BOOL
    kernel32.GetCurrentThreadId.restype = wt.DWORD
    kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    kernel32.OpenProcess.restype = wt.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
    kernel32.CloseHandle.argtypes = [wt.HANDLE]
    kernel32.CloseHandle.restype = wt.BOOL

    # 这些系统壳窗口对自动化没有意义，列表里过滤掉
    _SKIP_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Button", "Static"}

    _process_name_cache: dict[int, str] = {}
else:
    user32 = None
    kernel32 = None
    GWL_EXSTYLE = None
    WS_EX_TOOLWINDOW = None
    WS_EX_APPWINDOW = None
    GW_OWNER = None
    SW_HIDE = None
    SW_SHOWNORMAL = None
    SW_SHOWMINIMIZED = None
    SW_MAXIMIZE = None
    SW_SHOWNOACTIVATE = None
    SW_SHOW = None
    SW_MINIMIZE = None
    SW_RESTORE = None
    WM_CLOSE = None
    PROCESS_QUERY_LIMITED_INFORMATION = None
    EnumWindowsProc = None
    _SKIP_CLASSES = None


class WindowError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


if sys.platform == 'win32':
    def _to_hwnd(hwnd: int) -> int:
        try:
            return int(hwnd)
        except Exception:
            raise WindowError("invalid_hwnd", f"无效的窗口句柄: {hwnd!r}")


    def exists(hwnd: int) -> bool:
        try:
            return bool(user32.IsWindow(_to_hwnd(hwnd)))
        except Exception:
            return False


    def _window_text(hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 2)
        user32.GetWindowTextW(hwnd, buf, length + 2)
        return buf.value


    def _class_name(hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(260)
        n = user32.GetClassNameW(hwnd, buf, 260)
        return buf.value if n else ""

    def _window_pid(hwnd: int) -> int:
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)


    def process_name(pid: int) -> str:
        """按 PID 取进程可执行文件名（带缓存）。"""
        if pid in _process_name_cache:
            return _process_name_cache[pid]
        name = ""
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if handle:
            try:
                size = wt.DWORD(1024)
                buf = ctypes.create_unicode_buffer(size.value)
                if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                    path = buf.value
                    name = path.replace("/", "\\").rstrip("\\").split("\\")[-1]
            finally:
                kernel32.CloseHandle(handle)
        _process_name_cache[pid] = name
        return name


    def _rect(hwnd: int) -> dict:
        r = wt.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return {"x": 0, "y": 0, "width": 0, "height": 0}
        return {
            "x": int(r.left),
            "y": int(r.top),
            "width": max(0, int(r.right - r.left)),
            "height": max(0, int(r.bottom - r.top)),
        }


    def get_window_info(hwnd: int) -> dict:
        hwnd = _to_hwnd(hwnd)
        if not user32.IsWindow(hwnd):
            raise WindowError("window_not_found", f"窗口已不存在（hwnd={hwnd}）")
        pid = _window_pid(hwnd)
        return {
            "hwnd": int(hwnd),
            "title": _window_text(hwnd),
            "className": _class_name(hwnd),
            "processName": process_name(pid),
            "pid": pid,
            "bounds": _rect(hwnd),
            "visible": bool(user32.IsWindowVisible(hwnd)),
            "enabled": bool(user32.IsWindowEnabled(hwnd)),
            "minimized": bool(user32.IsIconic(hwnd)),
            "maximized": bool(user32.IsZoomed(hwnd)),
            "active": bool(user32.GetForegroundWindow() == hwnd),
        }


    def _is_alt_tab_window(hwnd: int) -> bool:
        """是否属于「任务栏/Alt+Tab 会显示」的普通应用窗口。"""
        exstyle = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if exstyle & WS_EX_TOOLWINDOW and not (exstyle & WS_EX_APPWINDOW):
            return False
        if user32.GetWindow(hwnd, GW_OWNER):
            return False
        return True


    def list_windows(
        visible_only: bool = True,
        title_only: bool = False,
        include_tool_windows: bool = False,
        min_width: int = 0,
        min_height: int = 0,
    ) -> list[dict]:
        """枚举顶层窗口（按 Z 序，前台的在前）。"""
        foreground = user32.GetForegroundWindow()
        hwnds: list[int] = []

        def _cb(hwnd, _lparam):
            hwnds.append(int(hwnd))
            return True

        user32.EnumWindows(EnumWindowsProc(_cb), 0)

        out: list[dict] = []
        for hwnd in hwnds:
            try:
                if visible_only and not user32.IsWindowVisible(hwnd):
                    continue
                if not include_tool_windows and not _is_alt_tab_window(hwnd):
                    continue
                title = _window_text(hwnd)
                cls = _class_name(hwnd)
                if cls in _SKIP_CLASSES:
                    continue
                if title_only and not title:
                    continue
                bounds = _rect(hwnd)
                if min_width and bounds["width"] < min_width:
                    continue
                if min_height and bounds["height"] < min_height:
                    continue
                info = get_window_info(hwnd)
                info["title"] = title
                info["className"] = cls
                info["active"] = bool(foreground == hwnd)
                out.append(info)
            except Exception:
                continue
        return out


    def find_windows(
        process_name_filter: str = "",
        title_contains: str = "",
        title_exact: str = "",
        class_name: str = "",
        visible_only: bool = True,
    ) -> list[dict]:
        proc_key = (process_name_filter or "").lower().replace(".exe", "")
        title_l = (title_contains or "").lower()
        title_e = (title_exact or "").strip()
        cls_key = (class_name or "").strip()
        hits = []
        for w in list_windows(visible_only=visible_only, include_tool_windows=True):
            if proc_key and w["processName"].lower().replace(".exe", "") != proc_key:
                continue
            if title_e and w["title"] != title_e:
                continue
            if title_l and title_l not in w["title"].lower():
                continue
            if cls_key and w["className"] != cls_key:
                continue
            hits.append(w)
        # 标题精确匹配的优先，其次有标题的
        hits.sort(key=lambda x: (0 if (title_e and x["title"] == title_e) else 1, 0 if x["title"] else 1))
        return hits


    def active_window() -> dict | None:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        try:
            return get_window_info(hwnd)
        except Exception:
            return None


    def _require(hwnd: int) -> int:
        h = _to_hwnd(hwnd)
        if not user32.IsWindow(h):
            raise WindowError("window_not_found", f"窗口已不存在（hwnd={h}）")
        return h


    def activate(hwnd: int, timeout_ms: int = 800) -> dict:
        """把窗口带到前台并尽量激活（绕过 Windows 前台锁）。"""
        h = _require(hwnd)
        if user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        else:
            user32.ShowWindow(h, SW_SHOW)
        target_tid = user32.GetWindowThreadProcessId(h, None)
        self_tid = kernel32.GetCurrentThreadId()
        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        attached_fg = False
        attached_target = False
        try:
            if fg_tid and fg_tid != self_tid:
                attached_fg = bool(user32.AttachThreadInput(self_tid, fg_tid, True))
            if target_tid and target_tid != self_tid:
                attached_target = bool(user32.AttachThreadInput(self_tid, target_tid, True))
            user32.BringWindowToTop(h)
            user32.SetForegroundWindow(h)
            user32.SetFocus(h)
        finally:
            if attached_target:
                user32.AttachThreadInput(self_tid, target_tid, False)
            if attached_fg:
                user32.AttachThreadInput(self_tid, fg_tid, False)

        deadline = time.time() + max(0.1, timeout_ms / 1000.0)
        while time.time() < deadline:
            if user32.GetForegroundWindow() == h:
                break
            time.sleep(0.05)
        info = get_window_info(h)
        info["activated"] = bool(info["active"])
        return info


    def minimize(hwnd: int) -> dict:
        h = _require(hwnd)
        user32.ShowWindow(h, SW_MINIMIZE)
        time.sleep(0.08)
        return get_window_info(h)


    def maximize(hwnd: int) -> dict:
        h = _require(hwnd)
        user32.ShowWindow(h, SW_MAXIMIZE)
        time.sleep(0.12)
        return get_window_info(h)


    def restore(hwnd: int) -> dict:
        h = _require(hwnd)
        user32.ShowWindow(h, SW_RESTORE)
        time.sleep(0.12)
        return get_window_info(h)


    def close_window(hwnd: int, wait_ms: int = 500) -> dict:
        h = _require(hwnd)
        user32.PostMessageW(h, WM_CLOSE, 0, 0)
        deadline = time.time() + max(0.0, wait_ms / 1000.0)
        while time.time() < deadline:
            if not user32.IsWindow(h):
                return {"hwnd": int(h), "closed": True}
            time.sleep(0.05)
        return {"hwnd": int(h), "closed": not bool(user32.IsWindow(h))}


    def move_resize(hwnd: int, x: int, y: int, width: int, height: int) -> dict:
        h = _require(hwnd)
        if user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        ok = bool(user32.MoveWindow(h, int(x), int(y), max(1, int(width)), max(1, int(height)), True))
        time.sleep(0.08)
        info = get_window_info(h)
        info["success"] = ok
        return info

else:
    # macOS（以及其它非 Windows 平台）：CoreGraphics + AXUIElement 提供与 Win32 同名的 API。
    from .platform_utils import IS_MACOS as _IS_MACOS, unsupported_platform_message as _unsupported

    def _mac_frontmost_pid() -> int:
        if not _IS_MACOS:
            return 0
        try:
            from AppKit import NSWorkspace  # type: ignore
            app = NSWorkspace.sharedWorkspace().frontmostApplication()
            return int(app.processIdentifier()) if app is not None else 0
        except Exception:
            return 0

    def _mac_list_windows(include_invisible: bool = False, include_untitled: bool = False,
                          only_top_level: bool = True) -> list[dict]:
        """枚举 macOS 窗口（真实 CGWindowNumber 作为 hwnd），与工具层保持同一体系。

        不再使用 pid*1000+idx 之类的合成句柄：hwnd 统一为 Quartz 的
        kCGWindowNumber，因此工具层与 rpa_backend 拿到的是同一套句柄。
        """
        if not _IS_MACOS:
            return []
        try:
            from .macos_ax import _list_windows_macos as list_windows_macos
        except Exception:
            return []
        try:
            rows = list_windows_macos(include_minimized=True)
        except Exception:
            return []
        items: list[dict] = []
        for w in rows:
            try:
                rect = w.get("rect") or [0, 0, 0, 0]
                x0, y0, x1, y1 = (int(v) for v in rect)
                title = str(w.get("title") or "")
                if not include_untitled and not title.strip():
                    continue
                width, height = max(0, x1 - x0), max(0, y1 - y0)
                if not include_invisible and (width <= 1 or height <= 1):
                    continue
                items.append({
                    "hwnd": int(w.get("hwnd") or 0),
                    "title": title,
                    "className": str(w.get("process") or ""),
                    "pid": int(w.get("pid") or 0),
                    "processName": str(w.get("process") or ""),
                    "bounds": {"x": x0, "y": y0, "width": width, "height": height},
                    "visible": bool(w.get("visible", True)),
                    "minimized": bool(w.get("minimized", False)),
                    "maximized": False,
                    "active": False,
                })
            except Exception:
                continue
        return items

    def _rect(hwnd: int) -> dict:
        try:
            for w in list_windows(include_untitled=True):
                if int(w["hwnd"]) == int(hwnd):
                    b = w.get("bounds") or {}
                    return {"x": int(b.get("x", 0)), "y": int(b.get("y", 0)),
                            "width": int(b.get("width", 0)), "height": int(b.get("height", 0))}
        except Exception:
            pass
        return {"x": 0, "y": 0, "width": 0, "height": 0}

    def _window_pid(hwnd: int) -> int:
        try:
            for w in list_windows(include_untitled=True):
                if int(w["hwnd"]) == int(hwnd):
                    return int(w.get("pid") or 0)
        except Exception:
            pass
        return 0

    def _class_name(hwnd: int) -> str:
        try:
            for w in list_windows(include_untitled=True):
                if int(w["hwnd"]) == int(hwnd):
                    return str(w.get("className") or "")
        except Exception:
            pass
        return ""

    def _is_alt_tab_window(hwnd: int) -> bool:
        try:
            for w in list_windows(include_untitled=True):
                if int(w["hwnd"]) == int(hwnd):
                    return bool(w.get("visible", True))
        except Exception:
            pass
        return False

    def exists(hwnd: int) -> bool:
        try:
            return any(int(w["hwnd"]) == int(hwnd) for w in list_windows(include_untitled=True))
        except Exception:
            return False

    def get_window_info(hwnd: int) -> dict:
        for w in list_windows(include_untitled=True):
            if int(w["hwnd"]) == int(hwnd):
                return w
        raise WindowError("window_not_found", f"窗口已不存在（hwnd={hwnd}）")

    def process_name(pid: int) -> str:
        for w in list_windows(include_untitled=True):
            if int(w.get("pid") or 0) == int(pid):
                return str(w.get("processName") or "")
        return ""

    def list_windows(visible_only: bool = True, title_only: bool = False, include_tool_windows: bool = False,
                     min_width: int = 0, min_height: int = 0,
                     include_invisible: bool = False, include_untitled: bool = False,
                     only_top_level: bool = True) -> list[dict]:
        wins = _mac_list_windows(
            include_invisible=include_invisible or not visible_only,
            include_untitled=include_untitled or not title_only,
            only_top_level=only_top_level,
        )
        out = []
        for w in wins:
            if min_width and int(w["bounds"]["width"]) < min_width:
                continue
            if min_height and int(w["bounds"]["height"]) < min_height:
                continue
            out.append(w)
        return out

    def find_windows(process_name_filter: str = "", title_contains: str = "", title_exact: str = "",
                     class_name: str = "", visible_only: bool = True, **kwargs) -> list[dict]:
        proc_key = str(process_name_filter or kwargs.get("process") or "").lower().replace(".exe", "")
        title_l = str(title_contains or kwargs.get("title") or "").lower()
        title_e = str(title_exact or "").strip()
        cls_key = str(class_name or "").strip()
        hits = []
        for w in list_windows(visible_only=visible_only, include_tool_windows=True):
            if proc_key and str(w.get("processName") or "").lower().replace(".exe", "") != proc_key:
                continue
            if title_e and str(w.get("title") or "") != title_e:
                continue
            if title_l and title_l not in str(w.get("title") or "").lower():
                continue
            if cls_key and str(w.get("className") or "") != cls_key:
                continue
            hits.append(w)
        hits.sort(key=lambda x: (0 if (title_e and x.get("title") == title_e) else 1, 0 if x.get("title") else 1))
        return hits

    def active_window() -> dict | None:
        wins = list_windows(include_untitled=True)
        for w in wins:
            if w.get("active"):
                return w
        if _IS_MACOS:
            # Resolve the real CGWindowNumber for the frontmost application's
            # window (never synthetic pid*1000+1 arithmetic).
            try:
                from . import macos_ax
                fg = macos_ax.foreground_window_macos()
                if fg is not None and int(fg.get("hwnd") or 0) > 0:
                    for w in wins:
                        if int(w.get("hwnd") or 0) == int(fg["hwnd"]):
                            return {**w, "active": True}
                    try:
                        api = get_window_info(int(fg["hwnd"]))
                        return {**api, "active": True}
                    except Exception:
                        pass
            except Exception:
                pass
        return wins[0] if wins else None

    def activate(hwnd: int, timeout_ms: int = 800) -> dict:
        """把窗口所在应用带到前台，并核实前台窗口真的变成了它。"""
        if not _IS_MACOS:
            raise WindowError("unsupported_platform", _unsupported("窗口激活"))
        info = get_window_info(hwnd)
        pid = int(info.get("pid") or 0)
        if pid <= 0:
            raise WindowError("activate_failed", f"无法确定窗口 {hwnd} 的进程")
        try:
            from AppKit import NSRunningApplication, NSApplicationActivateIgnoringOtherApps  # type: ignore
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app is not None:
                app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps)
        except Exception:
            pass
        # 应用级激活只会把该应用的某个窗口带到前面；再对指定窗口 AXRaise +
        # AXMain，确保同一应用的多个窗口中被激活的是请求的那一个。
        try:
            from . import macos_ax as _max
            ax_win = _max._ax_window_for_hwnd(int(hwnd))[0]
            if ax_win is not None and _max._AS is not None:
                _max._AS.AXUIElementPerformAction(ax_win, "AXRaise")
                try:
                    _max._AS.AXUIElementSetAttributeValue(ax_win, "AXMain", True)
                except Exception:
                    pass
        except Exception:
            pass
        # 核实前台窗口确实是我们要求的那个（不是"调用了激活 API"就算成功）。
        deadline = time.time() + max(0.1, int(timeout_ms) / 1000.0)
        activated = False
        while time.time() < deadline:
            try:
                from . import macos_ax
                fg = macos_ax.foreground_window_macos()
                if fg and int(fg.get("hwnd") or 0) == int(hwnd):
                    activated = True
                    break
            except Exception:
                pass
            time.sleep(0.05)
        info["activated"] = activated
        return info

    def minimize(hwnd: int) -> dict:
        if not _IS_MACOS:
            raise WindowError("unsupported_platform", _unsupported("最小化窗口"))
        from . import macos_ax
        try:
            return macos_ax.ax_minimize_window(int(hwnd))
        except macos_ax.MacAXError as exc:
            raise WindowError(exc.code, exc.message)

    def maximize(hwnd: int) -> dict:
        if not _IS_MACOS:
            raise WindowError("unsupported_platform", _unsupported("最大化窗口"))
        from . import macos_ax
        try:
            return macos_ax.ax_maximize_window(int(hwnd))
        except macos_ax.MacAXError as exc:
            raise WindowError(exc.code, exc.message)

    def restore(hwnd: int) -> dict:
        return activate(hwnd)

    def close_window(hwnd: int, wait_ms: int = 500) -> dict:
        if not _IS_MACOS:
            raise WindowError("unsupported_platform", _unsupported("关闭窗口"))
        from . import macos_ax
        try:
            return macos_ax.ax_close_window(int(hwnd))
        except macos_ax.MacAXError as exc:
            raise WindowError(exc.code, exc.message)

    def move_resize(hwnd: int, x: int, y: int, width: int, height: int) -> dict:
        if not _IS_MACOS:
            raise WindowError("unsupported_platform", _unsupported("移动/缩放窗口"))
        from . import macos_ax
        try:
            return macos_ax.ax_move_resize_window(int(hwnd), int(x), int(y), int(width), int(height))
        except macos_ax.MacAXError as exc:
            raise WindowError(exc.code, exc.message)
