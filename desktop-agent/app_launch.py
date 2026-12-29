"""Local, single-purpose app commands. Never use a title, input device or shell.

An executable path comes only from a fixed installation layout. Windows and
tray processes are *evidence* to compare with that list, not launch arguments.
The Win32 backend is lazy so parsing and offline tests need no desktop.
"""
from __future__ import annotations

import ctypes
import ntpath
import os
import re
import subprocess
import time
from ctypes import wintypes as wt
from typing import Callable, NamedTuple


_LABELS = {"wechat": "微信", "edge": "Edge", "chrome": "Chrome",
           "browser": "浏览器", "mspaint": "画图", "excel": "Excel",
           "wps": "WPS", "wps_sheets": "WPS 表格"}
_NAMES = {
    "wechat": r"(?:电脑(?:版)?|PC版|腾讯)?微信(?:电脑版|PC版)?|WeChat|Weixin",
    "edge": r"(?:微软|Microsoft)?(?:MS)?Edge(?:浏览器)?|微软浏览器",
    "chrome": r"(?:Google|谷歌)?Chrome(?:浏览器)?|谷歌浏览器",
    "browser": r"浏览器|browser",
    "mspaint": r"(?:(?:电脑|系统|Windows)(?:自带的?)?|微软)?(?:画图|画板|画布)|(?:MS|Microsoft)?Paint",
    "excel": r"(?a:(?:微软|Microsoft)?Excel(?:表格)?)",
    "wps": r"(?a:(?:金山)?WPS(?:Office)?)",
    "wps_sheets": r"(?a:(?:金山)?WPS(?:Office)?表格)",
}
_PREFIX = re.compile(
    r"^(?:我(?:现在|目前)?的?(?:需求|要求)是[:：]?|我(?:现在)?(?:需要|希望|想让|想要|要|想)|"
    r"麻烦你?|请你?|帮我|帮忙|替我|给我|你|现在|马上|直接|先|就|那(?:么)?|然后|嗯+|呃+)"
)
_OPEN = r"打开|开启|启动|运行|点开|开|open|launch|start|run"
_ACTIVATE = r"激活|唤醒|唤起|恢复|还原|显示|切换到|切换至|切回到?|切到|回到|调出(?:来)?|呼出|切出来|activate|switchto|focus"
_FRONT = r"(?:切换|切|调|带|提|放|拉|移)到(?:前台|最前面|前面)|显示出来|恢复出来"
_WECHAT_FRONT = re.compile(
    rf"(?P<open>打开|启动|开启)?(?P<target>{_NAMES['wechat']})(?:主?窗口|应用)?"
    r"(?:然后|并且|并|再)?(?:[把将](?:它|(?:这个|该)?(?:应用|程序|窗口)))?"
    r"(?:切换|切|调|带|提|放|拉|移)到(?:前台|最前面|前面)来?", re.I
)
_DIRECT = re.compile(rf"(?P<verb>{_OPEN}|{_ACTIVATE}|点击|点)(?:一下|下)?(?P<target>.+)", re.I)
_REVERSED = re.compile(
    rf"(?:把|将)(?P<target>.+?)(?:给我|帮我|给|直接)?(?P<verb>{_OPEN}|{_ACTIVATE}|{_FRONT})(?:一下|下)?", re.I
)
# Only browsers get this extra object-first grammar (including an omitted 把).
_BROWSER_FRONT = re.compile(
    r"(?:我让你)?(?:把|将)?(?P<target>.+?)(?:给我|帮我|给|直接)?"
    r"(?P<verb>前置(?:到前台)?|切(?:换)?到前台)来?(?:一下|下)?"
)
_TARGET = re.compile(
    r"(?:我的?)?(?:(?:电脑|桌面|屏幕)(?:上|上的|的)?)?"
    r"(?P<bar>(?:(?:下方|底部|下面|下边|最下方)的?)?任务栏(?:上面?|下方|下边|下面|底部|里(?:面)?|中)?的?)?"
    r"(?P<existing>(?:已经打开|已打开|正在运行|最小化|当前)的?)?"
    r"(?:这个|那个|一个|个)?(?:" + "|".join(f"(?P<{k}>{v})" for k, v in _NAMES.items()) + r")"
    r"(?:客户端|应用程序|应用|程序|软件|工具)?(?:的?(?:主?窗口|界面|图标))?", re.I
)
_ENDING = re.compile(r"(?:一下)?(?:吧|啊|呀|就好|就行)?(?:谢谢你?)?$")


def is_app_target(text: str) -> bool:
    """Reserve the same complete app labels for launch and session parsing."""
    return _TARGET.fullmatch(_ENDING.sub("", text.replace(" ", ""))) is not None


def parse_command(text: str) -> dict | None:
    """Match the entire *original* utterance, including any question marks."""
    if not isinstance(text, str) or not text or len(text) > 128:
        return None
    s = re.sub(r"[ \t\u3000,，]+", "", text.strip()).rstrip("。.!！")
    # A completed aside followed by a *new*, explicit request. Do not trim
    # arbitrary clauses, negations, or a dictation prefix to recover an app.
    s = re.sub(r'^就这样吧(?=(?:你|现在|请|帮我))', '', s)
    for _ in range(8):
        prefix = _PREFIX.match(s)
        if not prefix:
            break
        s = s[prefix.end():]
    s = _ENDING.sub("", s)
    # Narrow ASR restarts, not aliases for a contact named 信 or a request
    # to press the sign-in button. Still use the normal launch allowlist.
    if s in ('进打开微信', '把我打开微信'):
        s = '打开微信'
    # One target only: “打开微信，把应用调到前台” is a single launch,
    # while “微信切到前台” must never start a stopped application.
    front = _WECHAT_FRONT.fullmatch(s)
    if front:
        return {'action': 'app_launch', 'app': 'wechat', 'activate_only': not front['open']}
    # A single spoken lead-in or false start immediately before 点开. Never
    # drop arbitrary prefixes, repair 点击, or apply this to other programs.
    spoken = s.startswith(("去点开", "来点开", "打点开", "点点开"))
    if spoken:
        s = s[1:]
    cmd = _DIRECT.fullmatch(s) or _REVERSED.fullmatch(s) or _BROWSER_FRONT.fullmatch(s)
    if not cmd:
        return None
    target = _TARGET.fullmatch(cmd["target"])
    if not target or (spoken and not target["wechat"]):
        return None
    if cmd["verb"] in ("点击", "点") and not (target["bar"] or cmd["target"].endswith("图标")):
        return None  # A label in an arbitrary page is not an application command.
    app = next(key for key in _NAMES if target[key])
    if cmd.re is _BROWSER_FRONT and app not in ("browser", "edge", "chrome"):
        return None
    if app == "mspaint" and cmd["verb"] in ("开", "显示") and cmd["target"] in ("画图", "画布", "画板"):
        return None  # “开画图”/“显示画布” can refer to a drawing action in another application.
    # “调出画布” asks for Paint even on a fresh desktop. Do not turn other
    # requests for an existing window (e.g. 激活画布 or 调出微信) into launches.
    canvas = cmd["verb"] in ("调出", "调出来") and cmd["target"] == "画布"
    activate = bool(target["bar"] or target["existing"] or not (canvas or re.fullmatch(_OPEN, cmd["verb"], re.I)))
    return {"action": "app_launch", "app": app, "activate_only": activate}


# CSIDL constants for the machine's installation roots. No PATH search,
# user-writable app execution aliases, registry command lines or shortcuts.
_PROGRAM_FILES, _PROGRAM_FILES_X86, _SYSTEM = 0x26, 0x2A, 0x25
_INSTALL = {
    "wechat": (r"Tencent\Weixin\Weixin.exe", r"Tencent\WeChat\WeChat.exe"),
    "edge": (r"Microsoft\Edge\Application\msedge.exe",),
    "chrome": (r"Google\Chrome\Application\chrome.exe",),
    "excel": (r"Microsoft Office\root\Office16\EXCEL.EXE", r"Microsoft Office\Office16\EXCEL.EXE",
              r"Microsoft Office\Office15\EXCEL.EXE", r"Microsoft Office\Office14\EXCEL.EXE"),
}
_WPS_COMPONENTS = {"wps": "wps.exe", "wps_sheets": "et.exe"}
_WPS_VERSION = re.compile(r"[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{1,6}")
_PAINT_PACKAGE = re.compile(r"Microsoft\.Paint_\d+(?:\.\d+){3}_(?:x64|x86|arm64|arm)__8wekyb3d8bbwe", re.I)


def _direct_path(path: str) -> bool:
    return ntpath.normcase(os.path.realpath(path, strict=True)) == ntpath.normcase(path)


def _regular_install(path: str) -> bool:
    """Reject junction/symlink redirection, missing files and inaccessible roots."""
    try:
        return _direct_path(path) and os.path.isfile(path)
    except (ValueError, OSError):
        return False


def _installations(api: _Windows, app: str) -> dict[str, str]:
    """Map known absolute paths to canonical app ids, in launch preference order."""
    files = {}
    roots = [api.folder(_PROGRAM_FILES), api.folder(_PROGRAM_FILES_X86)]
    roots = [r for r in roots if re.fullmatch(r"[A-Za-z]:\\Program Files(?: \(x86\))?", r, re.I)]
    if app == "mspaint":
        system = api.folder(_SYSTEM)
        if re.fullmatch(r"[A-Za-z]:\\Windows\\System32", system, re.I):
            files[ntpath.join(system, "mspaint.exe")] = app
        # Windows 11 can return the packaged Paint window even when the
        # executable launched is the trusted System32 compatibility stub.
        for package in api.paint_packages():
            if _PAINT_PACKAGE.fullmatch(package):
                for root in roots:
                    files[ntpath.join(root, "WindowsApps", package, "PaintApp", "mspaint.exe")] = app
    elif app in _WPS_COMPONENTS:
        # Match one component only. A Writer window is never proof that the
        # requested spreadsheet component opened, even in a tabbed WPS build.
        for root in roots:
            base = ntpath.join(root, "Kingsoft", "WPS Office")
            versions = [v for v in api.wps_entries(base) if _WPS_VERSION.fullmatch(v)]
            versions.sort(key=lambda v: tuple(map(int, v.split("."))), reverse=True)
            for version in [*versions, ""]:  # also the fixed, unversioned layout
                files[ntpath.join(base, version, "office6", _WPS_COMPONENTS[app])] = app
    else:
        for key in (("edge", "chrome") if app == "browser" else (app,)):
            for relative in _INSTALL[key]:
                for root in roots:
                    files[ntpath.join(root, relative)] = key
    return {path: key for path, key in files.items() if _regular_install(path)}


class _Window(NamedTuple):
    hwnd: int
    pid: int
    image: str
    minimized: bool


class _Windows:
    """Small Win32 surface; no title access, foreground-lock tricks or input."""

    def __init__(self):
        u = self.user = ctypes.WinDLL("user32", use_last_error=True)
        k = self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._folder = ctypes.WinDLL("shell32").SHGetFolderPathW
        self._folder.argtypes = [wt.HWND, ctypes.c_int, wt.HANDLE, wt.DWORD, wt.LPWSTR]
        self._cloak = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
        self._cloak.argtypes = [wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD]
        self._enum_proc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u.EnumWindows.argtypes = [self._enum_proc, wt.LPARAM]
        u.GetForegroundWindow.restype = wt.HWND
        u.GetWindow.argtypes = [wt.HWND, wt.UINT]
        u.GetWindow.restype = wt.HWND
        u.GetWindowLongW.argtypes = [wt.HWND, ctypes.c_int]
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        u.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
        u.MonitorFromWindow.restype = wt.HANDLE
        u.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
        u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        u.BringWindowToTop.argtypes = [wt.HWND]
        u.BringWindowToTop.restype = wt.BOOL
        u.SetFocus.argtypes = [wt.HWND]
        u.SetFocus.restype = wt.HWND
        u.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        u.AttachThreadInput.restype = wt.BOOL
        for f in (u.IsWindowVisible, u.IsWindowEnabled, u.IsIconic, u.SetForegroundWindow):
            f.argtypes = [wt.HWND]
        k.GetCurrentThreadId.restype = wt.DWORD
        k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k.OpenProcess.restype = wt.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k.CloseHandle.argtypes = [wt.HANDLE]
        k.K32EnumProcesses.argtypes = [ctypes.POINTER(wt.DWORD), wt.DWORD, ctypes.POINTER(wt.DWORD)]
        k.ProcessIdToSessionId.argtypes = [wt.DWORD, ctypes.POINTER(wt.DWORD)]

    def folder(self, csidl: int) -> str:
        buf = ctypes.create_unicode_buffer(260)
        return buf.value if self._folder(None, csidl, None, 0, buf) == 0 else ""

    def wps_entries(self, base: str) -> list[str]:
        """Only this one directory, never a recursive executable search."""
        try:
            return os.listdir(base) if _direct_path(base) else []
        except (ValueError, OSError):
            return []

    def paint_packages(self) -> list[str]:
        query = getattr(self.kernel, "GetPackagesByPackageFamily", None)
        if not query:
            return []
        query.argtypes = [wt.LPCWSTR, ctypes.POINTER(wt.UINT), ctypes.POINTER(wt.LPWSTR),
                          ctypes.POINTER(wt.UINT), wt.LPWSTR]
        family = "Microsoft.Paint_8wekyb3d8bbwe"
        count, size = wt.UINT(), wt.UINT()
        if query(family, ctypes.byref(count), None, ctypes.byref(size), None) != 122:  # insufficient buffer
            return []
        names, buf = (wt.LPWSTR * count.value)(), ctypes.create_unicode_buffer(size.value)
        if query(family, ctypes.byref(count), names, ctypes.byref(size), buf):
            return []
        return [names[i] for i in range(count.value)]

    def _image(self, pid: int) -> str:
        handle = self.kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wt.DWORD(len(buf))
            if self.kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return ntpath.normcase(buf.value)
            return ""
        finally:
            self.kernel.CloseHandle(handle)

    def tray_wechat(self, paths: set[str], should_stop: Callable[[], bool]) -> str:
        """A tray-only client may have no top-level HWND. Require our session."""
        pids, used = (wt.DWORD * 16384)(), wt.DWORD()
        own, session = wt.DWORD(), wt.DWORD()
        if (not self.kernel.ProcessIdToSessionId(os.getpid(), ctypes.byref(own))
                or not self.kernel.K32EnumProcesses(pids, ctypes.sizeof(pids), ctypes.byref(used))):
            return ""
        for pid in pids[:used.value // ctypes.sizeof(wt.DWORD)]:
            if should_stop():
                break
            if (pid and self.kernel.ProcessIdToSessionId(pid, ctypes.byref(session))
                    and own.value == session.value):
                image = self._image(pid)
                if image in paths:
                    return image
        return ""

    def foreground(self) -> int:
        return int(self.user.GetForegroundWindow() or 0)

    def handles(self) -> list[int]:
        result = []

        @self._enum_proc
        def collect(hwnd, _):
            result.append(int(hwnd))
            return True

        if not self.user.EnumWindows(collect, 0):
            raise OSError("EnumWindows")
        return result

    def window(self, hwnd: int) -> _Window | None:
        u, cloaked = self.user, wt.DWORD()
        if (not u.IsWindowVisible(hwnd) or not u.IsWindowEnabled(hwnd) or u.GetWindow(hwnd, 4)
                or u.GetWindowLongW(hwnd, -20) & 0x08000080  # NOACTIVATE / TOOLWINDOW
                or self._cloak(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) or cloaked.value):
            return None
        minimized, rect = bool(u.IsIconic(hwnd)), wt.RECT()
        if not minimized and (not u.GetWindowRect(hwnd, ctypes.byref(rect))
                              or rect.right <= rect.left or rect.bottom <= rect.top
                              or not u.MonitorFromWindow(hwnd, 0)):
            return None
        pid = wt.DWORD()
        if not u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) or not pid.value:
            return None
        image = self._image(pid.value)
        return _Window(hwnd, pid.value, image, minimized) if image else None

    def restore(self, hwnd: int) -> None:
        self.user.ShowWindowAsync(hwnd, 9)  # SW_RESTORE, only if minimized

    def activate(self, hwnd: int) -> None:
        # A plain SetForegroundWindow from a background process is denied by
        # the Windows foreground lock (returns 0; target stays behind). Attach
        # to the current foreground thread and the target UI thread for the
        # call, as the system activation rules require for a legitimate switch.
        u, k = self.user, self.kernel
        try:
            if u.IsIconic(hwnd):
                u.ShowWindow(hwnd, 9)   # SW_RESTORE
            else:
                u.ShowWindow(hwnd, 5)   # SW_SHOW
            target_tid = int(u.GetWindowThreadProcessId(hwnd, None) or 0)
            self_tid = int(k.GetCurrentThreadId() or 0)
            fg = u.GetForegroundWindow()
            fg_tid = int(u.GetWindowThreadProcessId(fg, None) or 0) if fg else 0
            attached_fg = attached_target = False
            try:
                if fg_tid and fg_tid != self_tid:
                    attached_fg = bool(u.AttachThreadInput(self_tid, fg_tid, True))
                if target_tid and target_tid != self_tid:
                    attached_target = bool(u.AttachThreadInput(self_tid, target_tid, True))
                u.BringWindowToTop(hwnd)
                u.SetForegroundWindow(hwnd)
                u.SetFocus(hwnd)
            finally:
                if attached_target:
                    u.AttachThreadInput(self_tid, target_tid, False)
                if attached_fg:
                    u.AttachThreadInput(self_tid, fg_tid, False)
        except Exception:
            pass


def _fail(code: str, detail: str) -> dict:
    return {"ok": False, "verified": False, "error_code": code, "detail": detail}


def _find(api: _Windows, paths: set[str]) -> _Window | None:
    foreground = api.foreground()
    for hwnd in dict.fromkeys([foreground, *api.handles()]):  # foreground, then Z order
        if hwnd and (w := api.window(hwnd)) and w.image in paths:
            return w
    return None


def _activate_windowsapps_paint(api: _Windows, expected: set[str]) -> bool:
    """Launch the signed packaged Paint through IApplicationActivationManager.

    Popen on the WindowsApps executable path returns success but the process
    exits without a window on this Windows build; the shell-free activation
    manager launches the same verified package and returns its real PID.
    Only the fixed, signature-checked Paint package family is allowed.
    """
    try:
        import uuid
        ok = False
        for package in api.paint_packages():
            if _PAINT_PACKAGE.fullmatch(package):
                ok = True
                break
        if not ok:
            return False
        class _GUID(ctypes.Structure):
            _fields_ = [("d1", ctypes.c_uint32), ("d2", ctypes.c_uint16),
                        ("d3", ctypes.c_uint16), ("d4", ctypes.c_ubyte * 8)]
            def __init__(self, value: str):
                data = uuid.UUID(value.strip("{}")).bytes_le
                self.d1 = int.from_bytes(data[0:4], "little")
                self.d2 = int.from_bytes(data[4:6], "little")
                self.d3 = int.from_bytes(data[6:8], "little")
                for i in range(8):
                    self.d4[i] = data[8 + i]
        ole = ctypes.WinDLL("ole32", use_last_error=True)
        ole.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        ole.CoInitializeEx.restype = ctypes.c_long
        ole.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, ctypes.c_uint32,
                                         ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        ole.CoCreateInstance.restype = ctypes.c_long
        init = ole.CoInitializeEx(None, 2)  # COINIT_APARTMENTTHREADED
        initialized = (init & 0xFFFFFFFF) in (0, 1)
        ptr = ctypes.c_void_p()
        try:
            clsid = _GUID("{45BA127D-10A8-46EA-8AB7-56EA9078943C}")
            iid = _GUID("{2e941141-7f97-4756-ba1d-9decde894a3d}")
            if (ole.CoCreateInstance(ctypes.byref(clsid), None, 1, ctypes.byref(iid),
                                     ctypes.byref(ptr)) & 0xFFFFFFFF) != 0 or not ptr:
                return False
            vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
            activate = ctypes.WINFUNCTYPE(
                ctypes.c_long, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                ctypes.c_int, ctypes.POINTER(ctypes.c_uint32))(vtable[3])
            pid = ctypes.c_uint32(0)
            hr = activate(ptr, "Microsoft.Paint_8wekyb3d8bbwe!App", None, 0, ctypes.byref(pid))
            if (hr & 0xFFFFFFFF) != 0 or not pid.value:
                return False
            image = api._image(int(pid.value))
            return ntpath.normcase(image) in expected
        finally:
            if ptr:
                try:
                    vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(ptr)
                except Exception:
                    pass
            if initialized:
                ole.CoUninitialize()
    except Exception:
        return False


def _execute(app: str, activate_only: bool, should_stop: Callable[[], bool]) -> dict:
    cancelled = _fail("E_CANCELLED", "已停止切换应用。")
    if should_stop():
        return cancelled
    api = _Windows()
    label = _LABELS[app]
    files = _installations(api, app)
    if not files:
        if app == "excel" or app in _WPS_COMPONENTS:
            return _fail("E_APP_NOT_INSTALLED", f"无法在 Program Files 中核实 {label} 的安装路径，未启动或切换。"
                         "仅支持指定的系统级安装，不会尝试用户目录或快捷方式。")
        return _fail("E_APP_NOT_INSTALLED", f"在受信任的安装目录中未找到{label}，请检查是否已安装。")
    paths = {ntpath.normcase(path): path for path in files}
    w = _find(api, set(paths))
    if should_stop():
        return cancelled
    if not w:
        tray = api.tray_wechat(set(paths), should_stop) if app == "wechat" else ""
        if should_stop():
            return cancelled
        if activate_only and tray not in paths:
            return _fail("E_APP_NO_WINDOW", f"没有找到可切换的{label}窗口。如需启动，请说“打开{label}”。")
        path = paths.get(tray, next(iter(files)))
        if not _regular_install(path):
            return _fail("E_APP_UNTRUSTED", f"无法核实{label}的安装路径，未启动。")
        if should_stop():
            return cancelled
        paint_package = (app == "mspaint" and paths and
                         all("\\windowsapps\\" in p and p.endswith("\\paintapp\\mspaint.exe")
                             for p in paths))
        if paint_package:
            if not _activate_windowsapps_paint(api, set(paths)):
                return _fail("E_APP_LAUNCH", f"未能启动{label}，请检查安装和运行权限。")
        else:
            try:
                subprocess.Popen([path], executable=path, cwd=ntpath.dirname(path), shell=False, close_fds=True)
            except OSError:
                return _fail("E_APP_LAUNCH", f"未能启动{label}，请检查安装和运行权限。")
        # The selected browser must not be mistaken for another browser that
        # happens to open in parallel. Paint may hand off to its signed package.
        expected = set(paths) if app == "mspaint" else {ntpath.normcase(path)}
        # Cold starts of packaged apps (WeChat 4.x, Edge, Calculator) can
        # exceed 7s on this machine before their first visible window exists.
        deadline = time.monotonic() + 15
        while not w:
            if should_stop():
                return cancelled
            w = _find(api, expected)
            if not w:
                if time.monotonic() >= deadline:
                    return _fail("E_APP_NO_WINDOW", f"已请求启动{label}，但未能核实对应的可见窗口。请检查任务栏或系统托盘。")
                time.sleep(0.08)

    # Re-read identity before any focus request and again to verify it. The
    # process alone, an HWND reused by a different PID, or an API return value
    # is never evidence of success. Do not repeatedly fight a focus change.
    restored = requested = False
    attempts = 0
    next_activate = 0.0
    # A cold-launched Chromium/Edge window may appear before its message
    # loop/focus handshake is ready. Retry activation a few times instead of
    # giving up after a single early SetForegroundWindow.
    deadline = time.monotonic() + 2.5
    while True:
        if should_stop():
            return cancelled
        current = api.window(w.hwnd)
        if not current or current[:3] != w[:3]:
            return _fail("E_APP_WINDOW_CHANGED", f"{label}窗口已关闭或更换，已停止切换。")
        if not current.minimized and api.foreground() == w.hwnd:
            path = paths[w.image]
            return {"ok": True, "verified": True, "detail": f"{_LABELS[files[path]]}窗口已在前台。",
                    "window": {"hwnd": w.hwnd, "process": ntpath.basename(path)}}
        now = time.monotonic()
        if current.minimized:
            if not restored:
                if should_stop():
                    return cancelled
                api.restore(w.hwnd)
                restored = True
                next_activate = now + 0.25
        elif attempts < 5 and now >= next_activate:
            if should_stop():
                return cancelled
            api.activate(w.hwnd)
            requested = True
            attempts += 1
            next_activate = now + 0.45
        if time.monotonic() >= deadline:
            return _fail("E_APP_FOREGROUND", f"已找到{label}窗口，但未能确认切到前台。请从任务栏手动切换。")
        time.sleep(0.06)


def run(action: dict, should_stop: Callable[[], bool]) -> dict:
    """Execute only the exact allowlisted action schema; never echo user data."""
    if (not isinstance(action, dict) or set(action) != {"action", "app", "activate_only"}
            or action["action"] != "app_launch" or not isinstance(action["app"], str)
            or action["app"] not in _LABELS or not isinstance(action["activate_only"], bool)
            or not callable(should_stop)):
        return _fail("E_APP_INVALID", "仅支持明确指定的微信、Edge、Chrome、浏览器、画图、Excel、WPS 或 WPS 表格指令。")
    try:
        return _execute(action["app"], action["activate_only"], should_stop)
    except Exception:
        # OS exceptions may contain private paths. A failed observation is not
        # grounds to launch another process or try a less constrained action.
        return _fail("E_APP_SYSTEM", "无法安全核验应用窗口，请检查当前 Windows 桌面及访问权限。")
