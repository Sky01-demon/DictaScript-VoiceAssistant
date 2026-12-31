"""The small, closed DictaScript instruction set, shared by GUI and Python export.

This module is also copied verbatim into the generated replay.py. At top level it
only imports the standard library (macOS-only helpers such as host_window and
rpa_backend.macos_ax are imported lazily inside _mac_control). The caller supplies
trusted platform services, never a module name, filename, event handler, selector
program or executable from a recording.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import sys
import time
import unicodedata
from pathlib import Path


PLAN_SCHEMA = "dictascript.plan/1"
MAX_STEPS = 200
SYSTEM_APPS = {"notepad": "notepad.exe", "calc": "calc.exe", "charmap": "charmap.exe",
               "explorer": "explorer.exe", "mspaint": "mspaint.exe"}
APP_NAMES = {"notepad": "记事本", "calc": "计算器", "charmap": "字符映射表", "explorer": "资源管理器",
             "mspaint": "画图", "excel": "Excel", "wps": "WPS 文字", "wps_sheets": "WPS 表格",
             "edge": "Edge", "chrome": "Chrome", "browser": "浏览器"}
LOCAL_APPS = set(APP_NAMES) - {"notepad", "calc", "charmap", "explorer"}
EDITORS = {"notepad", "wps", "excel", "wps_sheets"}
INTERACTIVE_APPS = EDITORS | {"calc", "mspaint", "charmap"}
IMAGE_APP = {**{v: k for k, v in SYSTEM_APPS.items()}, "calculatorapp.exe": "calc",
             "excel.exe": "excel", "wps.exe": "wps", "et.exe": "wps_sheets"}
MEDIA_KEYS = {"volumeup", "volumedown", "volumemute", "playpause", "nexttrack", "prevtrack"}
NAV_KEYS = {"tab", "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
            "shift+tab", "ctrl+home", "ctrl+end", "ctrl+a", "ctrl+f", "ctrl+left", "ctrl+right"}
SAFE_KEYS = NAV_KEYS | MEDIA_KEYS
DECORATIONS = {'duck':'小鸭子', 'flower':'花朵', 'heart':'爱心', 'smile':'笑脸', 'star':'星星',
               'rect':'矩形', 'circle':'圆形', 'arrow':'箭头'}
CONTROL_KINDS = {"Button", "Edit", "Document", "TabItem", "RadioButton", "ListItem", "CheckBox",
                 "ToolBar", "Pane", "Group", "Window", "Custom", "Text", "MenuItem", "MenuBar",
                 "Tab", "List", "ComboBox", "Tree", "TreeItem", "DataItem", "DataGrid", "ScrollBar"}
# Only fixed, non-user labels/IDs may leave the recorder. In particular neither
# Name (often the current input value) nor a window/document title is free text.
SAFE_NAMES = {"编辑", "文本编辑器", "文本编辑区域", "正文", "内容", "内容输入框", "输入框", "文档", "文本",
              "查找", "查找下一个", "查找上一个", "搜索", "搜索框", "放大", "缩小", "视图", "主页", "开始",
              "Edit", "Text", "Text editor", "Document", "Content", "Find", "Find next", "Find previous",
              "Search", "Zoom in", "Zoom out", "View", "Home", "Standard", "标准"} | set("0123456789")
SAFE_ID = re.compile(r"(?:[0-9]{1,6}|(?:btn|txt|button|edit|tab)?(?:content|editor|edit|document|text|input|"
                     r"search|find|findnext|findprevious|home|view|zoomin|zoomout|main|standard|body|number|"
                     r"num[0-9]|[0-9])(?:button|box|tab|control|area|editor|host|field)?[0-9]{0,2}|"
                     r"RichEditD2DPT|TextEditor|TextArea|NormalView|NotepadTextBox)", re.I | re.ASCII)
SAFE_CLASS = re.compile(r"(?:WindowsForms10\.(?:[A-Za-z]+)(?:\.\d+)?|HwndWrapper|Notepad|Edit|Button|"
                        r"RichEdit\w{0,12}|TextBox|TextBlock|Document|Pane|Control|WinForms|ApplicationFrameWindow|"
                        r"Windows\.UI\.Core\.CoreWindow|XLMAIN|XLDESK|EXCEL\d{1,2}|MSPaintApp|Calculator|"
                        r"Chrome_RenderWidgetHostHWND|#32770)", re.I | re.ASCII)
SECRET = re.compile(r"密码|验证码|口令|凭据|密钥|令牌|(?:passw(?:or)?d|passcode|passphrase|token|secret|api[ _-]?key|"
                    r"authorization|bearer\s+|private[ _-]?key|\bpwd\b|\bsk-[a-z0-9_-]{8,})", re.I)


class Refused(ValueError):
    """A fixed, user-safe reason. Never interpolate input, OS or provider errors."""

    def __init__(self, message="脚本格式不受支持，请重新录制。", step=None):
        super().__init__(message)
        self.step = step


def require(condition, reason="脚本格式不受支持，请重新录制。"):
    if not condition:
        raise Refused(reason)


def is_secret(text):
    value = unicodedata.normalize("NFKC", str(text or ""))
    value = "".join(c for c in value if unicodedata.category(c) not in ("Cf", "Cc"))
    return bool(SECRET.search(value) or SECRET.search(re.sub(r"\s+", "", value)))


def safe_title(name):
    name = name.strip() if isinstance(name, str) else ""
    if (not re.fullmatch(r"[\u4e00-\u9fffA-Za-z0-9 _：:()（）-]{1,48}", name) or is_secret(name)
            or re.search(r"\d{7,}|[A-Za-z0-9_-]{22,}", name)):
        return "录制脚本"
    return name


def valid_id(value):
    return (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", value) is not None
            and re.fullmatch(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9]|failed)", value, re.I) is None)


def _safe_ui(step):
    target = step.get("target")
    require(isinstance(target, dict) and set(target) == {"app", "path", "className"}, "缺少可靠的 UIA 控件标识。")
    require(target["app"] in INTERACTIVE_APPS, "无法核实 UIA 所属应用，拒绝操作。")
    require(not target["className"] or SAFE_CLASS.fullmatch(target["className"]))
    path = target["path"]
    require(isinstance(path, list) and 1 <= len(path) <= 24, "缺少可靠的 UIA 控件路径。")
    for part in path:
        require(isinstance(part, dict) and set(part) == {"controlType", "name", "automationId", "className", "index"})
        require(part["controlType"] in CONTROL_KINDS and type(part["index"]) is int and -1 <= part["index"] < 100000)
        require(all(isinstance(part[key], str) for key in ("name", "automationId", "className")))
        require(not part["name"] or part["name"] in SAFE_NAMES)
        require(not part["automationId"] or SAFE_ID.fullmatch(part["automationId"]))
        require(not part["className"] or SAFE_CLASS.fullmatch(part["className"]))
    leaf = path[-1]
    require(leaf["name"] or leaf["automationId"], "控件没有可安全复用的唯一标识。")
    kind = leaf["controlType"]
    if step["action"] in ("type", "settext"):
        require(kind in ("Edit", "Document") and target["app"] in EDITORS, "仅支持在已核实的编辑器输入。")
    else:
        require(kind in ("Edit", "Button", "TabItem", "RadioButton"), "此类控件不允许自动操作。")
        if kind != "Edit":
            require(leaf["name"] in SAFE_NAMES and (not leaf["name"].isdigit() or target["app"] == "calc"),
                    "此按钮没有可核实的低风险名称。")
    return target


_BLOCKED = {
    "mouse_drag": "坐标拖拽无法核实按下、落点和释放状态，不自动回放。",
    "coordinate": "不能根据历史屏幕坐标、滚动落点或指针状态盲目回放。",
    "unsafe_ui": "控件或窗口身份不确定，或涉及敏感操作，不能自动回放。",
    "unsupported": "此动作需要当次授权或不支持回放。",
    "key": "此按键可能提交、删除或触发其他操作，不能自动回放。",
}

# These identifiers are the only failure metadata allowed into the plan. Never
# interpolate a model response, application error or recorded value into a warning.
ISSUES = {
    "incomplete": "录制中有中断、失败或不完整的动作回执，不能只回放部分步骤。",
    "unverified": "部分操作已派发，但应用内效果未核实。请改用可核实的控件后重新录制。",
    "once": "录制中包含仅限当次授权的操作，不自动回放。",
    "limit": "录制超出步骤或容量上限，请分段重新录制。",
    "task": "长任务未完成，不能只回放此前的步骤。",
    "unsupported": "录制中有未执行或不能复用的动作。为避免遗漏关键步骤，请重新录制。",
}


def describe(step, number, param_number):
    """Validate exact shape before producing *any* UI-visible description."""
    require(isinstance(step, dict))
    kind = step.get("action")
    if kind == "blocked":
        require(set(step) == {"action", "reason"} and step["reason"] in _BLOCKED)
        raise Refused(_BLOCKED[step["reason"]])
    if kind in ("open", "app_launch"):
        keys = {"action", "app"} if kind == "open" else {"action", "app", "activate_only"}
        require(set(step) == keys and step["app"] in (SYSTEM_APPS if kind == "open" else LOCAL_APPS))
        require(type(step.get("activate_only", False)) is bool)
        return ("切换至" if step.get("activate_only") else "打开") + APP_NAMES[step["app"]], None
    if kind in ("key", "hotkey"):
        require(set(step) == {"action", "keys"} and step["keys"] in SAFE_KEYS, _BLOCKED["key"])
        require(kind != "key" or "+" not in step["keys"])
        return "按键 " + step["keys"].upper(), None
    if kind == "wait":
        require(set(step) == {"action", "ms"} and type(step["ms"]) is int and 100 <= step["ms"] <= 5000)
        return f"等待 {step['ms']} 毫秒", None
    if kind in ("type", "settext", "draw_text", "blocked_input"):
        require(set(step) in ({"action", "param", "sensitive"}, {"action", "param", "sensitive", "target"}))
        require(step["param"] == f"text_{param_number}" and type(step["sensitive"]) is bool)
        where = "已核实的编辑器"
        if "target" in step:
            target = _safe_ui(step)
            leaf = target["path"][-1]
            where = APP_NAMES[target["app"]] + " · " + (leaf["name"] or "编辑控件")
        elif kind == "settext":
            raise Refused("控件写入缺少严格 UIA 锚点，不改用键盘。")
        verb = "替换控件内容" if kind == "settext" else "输入文字"
        param = {"name": step["param"], "description": f"第 {number} 步 · {where}：{verb}（录制原文未保存）",
                 "sensitive": step["sensitive"], "default_set": False}
        return f"{where}：{verb}（{step['param']}）", param
    if kind == "press":
        require(set(step) == {"action", "target"})
        target = _safe_ui(step)
        leaf = target["path"][-1]
        return APP_NAMES[target["app"]] + " · 操作控件：" + (leaf["name"] or "输入框"), None
    if kind == "draw":
        if step == {'action':'draw','kind':'clear'}:
            return '清除助手的屏幕标注', None
        require(step['kind'] in DECORATIONS, '只能回放固定图形，不能回放自定义笔迹。')
        require(set(step) - {'color'} == {'action','kind','x','y','size','width','duration_ms'})
        for key, low in (('x',0),('y',0),('size',24)):
            require(type(step[key]) in (int,float) and low <= step[key] <= 1000)
        require(type(step['duration_ms']) is int and 500 <= step['duration_ms'] <= 60000)
        require(type(step['width']) is int and 1 <= step['width'] <= 20)
        require('color' not in step or re.fullmatch(r'#[0-9a-fA-F]{3}(?:[0-9a-fA-F]{3})?', step['color']))
        return '屏幕标注：' + DECORATIONS[step['kind']], None
    raise Refused()


def inspect_plan(plan):
    require(isinstance(plan, dict) and set(plan) - {"issues"} == {"schema", "id", "name", "steps", "omitted", "compiledAt"})
    require(plan["schema"] == PLAN_SCHEMA and valid_id(plan["id"]) and safe_title(plan["name"]) == plan["name"])
    require(isinstance(plan["compiledAt"], str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}[+-][0-9:]{5}", plan["compiledAt"]))
    require(type(plan["omitted"]) is int and plan["omitted"] >= 0)
    if "issues" in plan:
        issues = plan["issues"]
        require(isinstance(issues, list) and 1 <= len(issues) <= min(plan["omitted"], len(ISSUES))
                and all(isinstance(code, str) and code in ISSUES for code in issues))
    require(isinstance(plan["steps"], list) and 1 <= len(plan["steps"]) <= MAX_STEPS)
    labels, params, warnings, blocked = [], [], [], None
    if plan["omitted"]:
        warnings.extend(ISSUES[code] for code in plan.get("issues", ["unsupported"]))
        blocked = 1
    for n, step in enumerate(plan["steps"], 1):
        try:
            label, param = describe(step, n, len(params) + 1)
            labels.append(label)
            if param:
                params.append(param)
                if param["sensitive"]:
                    raise Refused("涉及凭据或密码框，请手动操作，不自动回放。")
                if step["action"] == "blocked_input":
                    raise Refused(_BLOCKED["unsafe_ui"])
                if step["action"] == "draw_text":
                    raise Refused("屏幕标注仅保留在工作流中，不自动回放。")
        except (KeyError, TypeError, ValueError) as exc:
            if len(labels) < n:
                labels.append("不可自动回放")
            blocked = blocked or n
            warnings.append(f"第 {n} 步：" + (str(exc) if isinstance(exc, Refused) else "不支持的脚本格式。"))
    if any(step.get("action") in ("type", "key", "hotkey", "press", "settext") for step in plan["steps"] if isinstance(step, dict)):
        warnings.append("回放前请核对目标窗口和输入焦点；只在已核实的前台应用操作，焦点变化即停止。")
    return {"ok": True, "id": plan["id"], "name": plan["name"], "compiledAt": plan["compiledAt"],
            "steps": len(labels), "parameters": params, "actions": labels, "warnings": warnings,
            "runnable": not blocked, "failed_step": blocked}


def validate_values(plan, summary, params):
    if not summary["runnable"]:
        raise Refused(summary["warnings"][0], summary["failed_step"])
    require(isinstance(params, dict) and set(params) <= {p["name"] for p in summary["parameters"]}, "参数名不匹配，请重新预览。")
    values = {}
    for n, step in enumerate(plan["steps"], 1):
        if "param" not in step:
            continue
        key = step["param"]
        value = params.get(key)
        if not isinstance(value, str) or not 1 <= len(value) <= 2000:
            raise Refused(f"请填写 {key}（1 至 2000 字）。", n)
        if is_secret(value) or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zl", "Zp") for c in value):
            raise Refused("不能自动输入凭据、换行或控制字符。", n)
        if unicodedata.normalize("NFKC", value).lstrip().startswith(("=", "+", "-", "@")):
            raise Refused("为防止触发表格公式，不允许输入公式前缀。", n)
        values[key] = value
    return values


def _folder(csidl):
    buf = ctypes.create_unicode_buffer(1024)
    require(ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0)
    path = Path(buf.value)
    require(path.is_absolute() and re.fullmatch(r"[A-Za-z]:", path.drive))
    return path


def _image(pid):
    from ctypes import wintypes as wt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wt.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    kernel.CloseHandle.argtypes = [wt.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)
    require(handle, "未能验证前台进程。")
    try:
        buf, length = ctypes.create_unicode_buffer(2048), wt.DWORD(2048)
        require(kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(length)), "未能验证应用安装位置。")
        return Path(buf.value)
    finally:
        kernel.CloseHandle(handle)


def _installations(app):
    """Never search PATH, a document location, environment variables or user aliases."""
    if app in SYSTEM_APPS:
        yield _folder(0x24 if app == "explorer" else 0x25) / SYSTEM_APPS[app]
        return
    for key in (0x26, 0x2A):
        base = _folder(key)
        if app == "excel":
            for release in ("root/Office16", "Office16", "Office15", "Office14"):
                yield base / "Microsoft Office" / release / "EXCEL.EXE"
        elif app in ("wps", "wps_sheets"):
            root = base / "Kingsoft" / "WPS Office"
            if root.is_dir() and root.resolve() == root:
                for version in [root, *root.iterdir()]:
                    if version == root or re.fullmatch(r"[0-9]{1,2}(?:\.[0-9]{1,6}){3}", version.name):
                        yield version / "office6" / ("wps.exe" if app == "wps" else "et.exe")
        elif app in ("edge", "chrome", "browser"):
            if app != "chrome":
                yield base / "Microsoft/Edge/Application/msedge.exe"
            if app != "edge":
                yield base / "Google/Chrome/Application/chrome.exe"


_PACKAGED = {"notepad": ("Microsoft.WindowsNotepad", "Notepad/Notepad.exe"),
             "calc": ("Microsoft.WindowsCalculator", "CalculatorApp.exe"),
             "mspaint": ("Microsoft.Paint", "PaintApp/mspaint.exe")}


def _packaged_app(image):
    root = _folder(0x26) / "WindowsApps"
    parts = image.relative_to(root).parts if image.is_relative_to(root) else ()
    if not parts:
        return ""
    for app, (product, relative) in _PACKAGED.items():
        if (re.fullmatch(re.escape(product) + r"_\d+(?:\.\d+){3}_(?:x64|x86|arm64)__8wekyb3d8bbwe", parts[0], re.I)
                and Path(*parts[1:]) == Path(relative)):
            return app
    return ""


def _hosted_child_pids(hwnd):
    from ctypes import wintypes as wt
    out, seen = [], set()
    user = ctypes.WinDLL("user32", use_last_error=True)
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    user.IsWindowVisible.argtypes = [wt.HWND]
    user.IsWindowVisible.restype = wt.BOOL
    callback_type = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user.EnumChildWindows.argtypes = [wt.HWND, callback_type, wt.LPARAM]
    user.EnumChildWindows.restype = wt.BOOL

    @callback_type
    def visit(child, _lp):
        try:
            if user.IsWindowVisible(child):
                pid = wt.DWORD(0)
                user.GetWindowThreadProcessId(child, ctypes.byref(pid))
                if pid.value and int(pid.value) not in seen:
                    seen.add(int(pid.value))
                    out.append(int(pid.value))
        except Exception:
            pass
        return True

    if hwnd:
        try:
            user.EnumChildWindows(wt.HWND(int(hwnd)), visit, 0)
        except Exception:
            pass
    return out


def _hosted_packaged_app(hwnd):
    for pid in _hosted_child_pids(hwnd):
        try:
            app = _packaged_app(_image(pid))
            if app in INTERACTIVE_APPS:
                return app
        except Exception:
            continue
    return ""


def _trusted_app(win):
    require(win and win.get("hwnd") and win.get("pid") and win.get("enabled") and win.get("visible")
            and not win.get("minimized"), "未找到可核实的前台应用。")
    image = _image(win["pid"])
    require(image.resolve(strict=True) == image, "前台应用不允许脚本输入。")
    app = IMAGE_APP.get(image.name.lower())
    if app in INTERACTIVE_APPS:
        if app in _PACKAGED and _packaged_app(image) == app:
            return app
        require(image in _installations(app), "应用不是受信任的本机安装。")
        return app
    if (image.name.lower() == "applicationframehost.exe" and str(win.get("className") or "") == "ApplicationFrameWindow"
            and image == _folder(0x24) / "System32" / "ApplicationFrameHost.exe"):
        hosted = _hosted_packaged_app(int(win.get("hwnd") or 0))
        require(hosted in INTERACTIVE_APPS, "前台应用不允许脚本输入。")
        return hosted
    raise Refused("前台应用不允许脚本输入。")


def _launch(step, stop, windows):
    app = step["app"]
    paths = [p for p in _installations(app) if p.is_file() and p.resolve(strict=True) == p]
    require(paths, "找不到受信任的应用安装。")
    previous = None
    if step.get("activate_only"):
        hits = [w for w in windows.list_windows() if w.get("pid") and w.get("processName", "").lower() in
                {p.name.lower() for p in paths} and _image(w["pid"]) in paths]
        require(len(hits) == 1 and not stop(), "未找到唯一可切换的应用窗口。")
        act_res = windows.activate(hits[0]["hwnd"])
        if sys.platform == "darwin" and isinstance(act_res, dict) and act_res.get("activated") is False:
            raise Refused("未能确认目标窗口已到前台，已停止。")
    else:
        if step["action"] == "open":
            # A still-foreground editor from before CreateProcess is not a
            # receipt for a new launch. Never type into the previous document.
            before = windows.active_window() or {}
            previous = (before.get("hwnd"), before.get("pid"))
        require(not stop(), "已停止回放。")
        exe = str(paths[0])
        subprocess.Popen([exe], executable=exe, cwd=str(paths[0].parent), shell=False, close_fds=True)
    deadline = time.monotonic() + 7
    while time.monotonic() < deadline and not stop():
        win = windows.active_window()
        if win and win.get("pid") and (win.get("hwnd"), win["pid"]) != previous:
            try:
                if _image(win["pid"]) in paths or (app in INTERACTIVE_APPS and _trusted_app(win) == app):
                    return win["hwnd"]
            except (Refused, OSError):
                pass
        time.sleep(0.06)
    raise Refused("未能确认应用已在前台，已停止。")


class Player:
    """One run, one foreground identity. No coordinate or keyboard fallbacks."""

    def __init__(self, backend, stop, launch=None, check_target=None, *, wait_overlay=False, cancel_event=None):
        self.backend, self.stop = backend, stop
        self.wait_overlay = wait_overlay
        self.cancel_event = cancel_event
        self.launch, self.check_target = launch, check_target
        self.identity = None
        self.expected = None

    def foreground(self, windows, target=None):
        win = windows.active_window()
        app = _trusted_app(win)
        identity = (win["hwnd"], win["pid"], app)
        require(not self.identity or self.identity == identity, "前台窗口已变化，已停止。")
        require(not self.expected or self.expected == app, "前台窗口不是刚才打开的应用。")
        if target:
            require(target["app"] == app and (not target["className"] or target["className"] == win.get("className")),
                    "UIA 目标窗口不匹配，已停止。")
        self.identity = identity
        return app

    def _mac_control(self, step, text, windows, uia, focus_id=None):
        """macOS：走 uia 的公开 API（内部桥接 AXUIElement）。"""
        deadline = time.monotonic() + 4.5
        target = step.get("target") or {}
        kind = step["action"]
        require(not self.stop() and time.monotonic() < deadline, "已停止或控件验证超时。")
        hwnd, pid, app = self.identity
        # 与 Windows 回放一致的守卫：前台窗口必须仍是本次回放锁定的外部窗口，
        # 不能是助手自身；并重新核对前台身份与目标控件。
        require(windows is not None and hasattr(windows, "active_window"),
                "无法核实前台窗口，已停止。")
        self.foreground(windows, target if isinstance(target, dict) and "app" in target else None)
        cur_hwnd, cur_pid, _cur_app = self.identity
        require(int(cur_hwnd) == int(hwnd) and int(cur_pid) == int(pid), "前台窗口已变化，已停止。")
        try:
            import host_window as _host_window
        except Exception:
            raise Refused("无法核实前台窗口，已停止。")
        live_pid = getattr(windows, "_window_pid", None)
        window = {"hwnd": int(hwnd), "pid": int(pid)}
        try:
            external_ok = bool(_host_window.external(window, live_pid if callable(live_pid) else None))
        except Exception:
            external_ok = False
        require(external_ok and not _host_window.is_self(int(pid), int(hwnd)),
                "目标窗口已变化或属于助手，已停止。")
        desc = {"window": window, "path": target.get("path") or [], "strict": True}
        try:
            from rpa_backend import macos_ax as _max
            el, _root, _wi = _max._resolve_element(desc)
            info = _max._ax_info(el, with_patterns=False, hwnd=int(hwnd))
        except Exception:
            raise Refused("无法核实目标控件，已停止。")
        el_pid = int(info.get("processId") or 0)
        require(el_pid == int(pid) and not _host_window.is_self(el_pid, int(hwnd)),
                "目标控件不属于当前前台窗口或属于助手，已停止。")
        require(bool(info.get("enabled", True)) and not info.get("offscreen"), "控件不可用或为密码框。")
        if kind in ("type", "settext"):
            require(not info.get("isPassword"), "控件不可用或为密码框。")
        if self.check_target:
            self.check_target(step, str(info.get("name") or ""), str(info.get("automationId") or ""))
        require(not self.stop() and time.monotonic() < deadline, "已停止或控件验证超时。")
        if kind in ("type", "settext"):
            require(app in EDITORS, "仅支持在已核实的编辑器输入。")
            res = uia.set_value(desc, text, activate=False)
            require(bool(res.get("ok")), "控件写入失败，已停止。")
            require(bool(res.get("value_matched")), "写入后未能确认内容，不会重复写入。")
            return None
        method = "invoke" if kind == "press" else str(step.get("method") or "invoke")
        res = uia.pattern_action(desc, method, activate=False)
        require(bool(res.get("ok")), "控件拒绝操作，已停止。")
        return None

    def _control(self, step, text, windows, uia, focus_id=None):
        deadline = time.monotonic() + 4.5
        target = step.get("target")
        kind = step["action"]
        # 只在真正的 macOS 后端（无 Windows UIA 对象）时走 AX 分支；单测用 fake
        # uia 模块验证 Windows 逻辑时仍走原路径。
        _gate = getattr(uia, "_use_mac_ax", None)
        if sys.platform == "darwin" and callable(_gate) and _gate() is True:
            return self._mac_control(step, text, windows, uia, focus_id)

        def ready():
            require(not self.stop() and time.monotonic() < deadline, "已停止或控件验证超时。")
            self.foreground(windows, target)
            require(not self.stop() and time.monotonic() < deadline, "已停止或控件验证超时。")

        def apply():
            ready()
            hwnd, pid, app = self.identity
            if target:
                # Resolve only from this exact foreground window. The backend's
                # generic window finder can fall back to the first matching process.
                ctrl = uia._resolve_from_window(uia._window_control(hwnd), {"strict": True, "path": target["path"]})
            else:
                ctrl = uia.auto.GetFocusedControl()
            require(ctrl is not None and ctrl.ProcessId == pid and ctrl.IsEnabled and not ctrl.IsOffscreen
                    and not ctrl.IsPassword, "控件不可用或为密码框。")
            ct, name, aid = uia._ct(ctrl), ctrl.Name, ctrl.AutomationId
            require(ct in ("Edit", "Document", "Button", "RadioButton", "TabItem")
                    and (not name or name in SAFE_NAMES) and (not aid or SAFE_ID.fullmatch(aid)),
                    "控件不是可核实的普通编辑区或按钮。")
            if target:
                leaf = target["path"][-1]
                require(ct == leaf["controlType"] and (not leaf["name"] or name == leaf["name"])
                        and (not leaf["automationId"] or aid == leaf["automationId"]), "目标控件已变化。")
            if self.check_target:
                self.check_target(step, name, aid)
            if kind in ("type", "settext"):
                require(app in EDITORS and ct in ("Edit", "Document"), "仅支持在已核实的编辑器输入。")
            if kind == "type":
                require(ctrl.HasKeyboardFocus, "输入焦点与录制不符。")
                # Re-resolving a similar Edit in the same HWND is not proof
                # that it owns the preceding chunk. Never retain the COM object.
                runtime_id = tuple(ctrl.GetRuntimeId()) if hasattr(ctrl, "GetRuntimeId") else ()
                require(not focus_id or focus_id == runtime_id, "输入焦点已变化，剩余文字未输入。")
                ready()
                return runtime_id
            if kind == "settext":
                pattern = uia._pattern(ctrl, "ValuePattern")
                require(pattern is not None and not pattern.IsReadOnly, "此控件不支持直接写入。")
                require(not ctrl.IsPassword and ctrl.IsEnabled, "控件状态已变化。")
                ready()
                require(pattern.SetValue(text) not in (False, None), "控件拒绝写入，已停止。")
                require(not ctrl.IsPassword and uia._read_value(ctrl) == text, "写入后未能确认内容，不会重复写入。")
            elif ct == "Edit":
                ready()
                require(ctrl.SetFocus() not in (False, None), "无法设置输入焦点，已停止。")
                require(ctrl.HasKeyboardFocus, "未能确认输入焦点。")
            elif ct in ("TabItem", "RadioButton"):
                pattern = uia._pattern(ctrl, "SelectionItemPattern")
                require(pattern is not None, "控件不支持直接选择。")
                ready()
                require(pattern.Select() not in (False, None), "控件拒绝选择，已停止。")
                require(pattern.IsSelected, "未能确认控件选中状态。")
            else:
                pattern = uia._pattern(ctrl, "InvokePattern")
                require(ct == "Button" and pattern is not None, "按钮不支持直接操作。")
                ready()
                require(pattern.Invoke() not in (False, None), "控件拒绝操作，已停止。")

        return uia._run_in_uia_thread(apply, timeout=5.0)

    def perform(self, step, values):
        kind = step["action"]
        if kind == "wait":
            end = time.perf_counter() + step["ms"] / 1000
            while not self.stop():
                remaining = end - time.perf_counter()
                if remaining <= 0:
                    break
                if self.cancel_event is not None and remaining > .017:
                    self.cancel_event.wait(min(.024, remaining - .016))
                else:
                    time.sleep(min(.004 if self.cancel_event is not None else .04, remaining))
            return
        if kind == "app_launch" and self.launch:
            hwnd = self.launch(step, self.stop)
        else:
            windows, desktop, uia = self.backend()
            require(not self.stop(), "已停止回放。")
            if kind == 'draw':
                from rpa_backend import screen_overlay
                if step['kind'] == 'clear':
                    require(screen_overlay.clear_draw(wait=True), '未核实标注已清除。')
                else:
                    require(screen_overlay.draw({k:v for k,v in step.items() if k != 'action'}), '屏幕标注不可用。')
                    if self.wait_overlay:
                        self.perform({'action':'wait', 'ms':step['duration_ms']}, {})
                return
            if kind in ("app_launch", "open"):
                hwnd = _launch(step, self.stop, windows)
            elif kind in ("key", "hotkey"):
                if step["keys"] not in MEDIA_KEYS:
                    require(self.foreground(windows) in EDITORS, "仅允许向已核实的编辑器发送导航按键。")
                require(not self.stop(), "已停止回放。")
                require(desktop.hotkey(step["keys"]).get("success") is True, "按键派发失败。")
                return
            elif kind in ("press", "type", "settext"):
                self.foreground(windows, step.get("target"))
                text = values.get(step.get("param"))
                focus_id = self._control(step, text, windows, uia)
                if kind == "type":
                    for pos in range(0, len(text), 32):
                        if pos:
                            self._control(step, text, windows, uia, focus_id)
                        self.foreground(windows, step.get("target"))
                        if pos:
                            require(focus_id, "无法确认输入控件仍是原控件，剩余文字未输入。")
                        require(not self.stop(), "已停止回放。")
                        require(desktop.keys(text[pos:pos + 32]).get("success") is True, "键盘输入失败，已停止。")
                return
            else:
                raise Refused()
        require(hwnd, "无法核实应用窗口。")
        self.expected = step["app"]
        self.identity = None
        if self.expected in INTERACTIVE_APPS:
            windows, _, _ = self.backend()
            self.foreground(windows)
            require(self.identity[0] == hwnd, "打开应用后前台窗口已变化。")


def failure(message, executed=0, step=None, cancelled=False):
    return {"ok": False, "say": message, "error": message, "executed": executed,
            "failed_step": step, "cancelled": cancelled}


def play(plan, params, player, preflight=None):
    done, n = 0, None
    try:
        summary = inspect_plan(plan)
        values = validate_values(plan, summary, params)
        if preflight:
            preflight(plan, values)
        unverified = False
        for n, step in enumerate(plan["steps"], 1):
            if player.stop():
                return failure("回放已停止。", done, n, True)
            player.perform(step, values)
            if player.stop():
                return failure("回放已停止，请核对当前步骤。", done, n, True)
            done += 1
            unverified |= step["action"] in ("key", "hotkey", "type", "press")
        say = f"已执行 {done} 步。" + ("按键或控件操作已派发，请核对应用内效果。" if unverified else "")
        return {"ok": True, "say": say, "executed": done, "failed_step": None,
                "cancelled": False, "unverified": unverified}
    except Refused as exc:
        return failure(str(exc), done, exc.step or n, bool(player.stop()))
    except Exception:
        return failure("无法安全核实当前步骤，已停止，不会重复执行。", done, n, bool(player.stop()))
