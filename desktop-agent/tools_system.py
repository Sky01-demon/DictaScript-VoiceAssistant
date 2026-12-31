"""Phase-2 system/window/monitor/clipboard/image/app tools (native Win32 + local OCR)."""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
import hashlib
import math
import os
import sys
import time
import urllib.parse
from typing import Any, Callable

from PIL import Image, ImageChops, ImageGrab

import actions
import host_window
from local_ocr import ocr_words
from tool_registry import ToolError, ToolSpec

if sys.platform == "win32":
    _u32 = ct.WinDLL("user32", use_last_error=True)
    _k32 = ct.WinDLL("kernel32", use_last_error=True)
    _s32 = ct.WinDLL("shell32", use_last_error=True)


else:
    _u32 = _k32 = _s32 = None
class _RECT(ct.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


class _MONITORINFO(ct.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", _RECT), ("rcWork", _RECT), ("dwFlags", wt.DWORD)]


class _SHELLEXECUTEINFOW(ct.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD), ("fMask", wt.ULONG), ("hwnd", wt.HWND),
        ("lpVerb", wt.LPCWSTR), ("lpFile", wt.LPCWSTR), ("lpParameters", wt.LPCWSTR),
        ("lpDirectory", wt.LPCWSTR), ("nShow", ct.c_int), ("hInstApp", wt.HINSTANCE),
        ("lpIDList", ct.c_void_p), ("lpClass", wt.LPCWSTR), ("hkeyClass", wt.HANDLE),
        ("dwHotKey", wt.DWORD), ("hIcon", wt.HANDLE), ("hProcess", wt.HANDLE),
    ]


if sys.platform == "win32":
    EnumWindowsProc = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    MonitorEnumProc = ct.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ct.POINTER(_RECT), wt.LPARAM)

    _u32.EnumWindows.argtypes = [EnumWindowsProc, wt.LPARAM]
    _u32.EnumWindows.restype = wt.BOOL
    _u32.IsWindow.argtypes = [wt.HWND]
    _u32.IsWindow.restype = wt.BOOL
    _u32.IsWindowVisible.argtypes = [wt.HWND]
    _u32.IsWindowVisible.restype = wt.BOOL
    _u32.IsIconic.argtypes = [wt.HWND]
    _u32.IsIconic.restype = wt.BOOL
    _u32.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    _u32.GetWindowThreadProcessId.restype = wt.DWORD
    _u32.GetWindowTextLengthW.argtypes = [wt.HWND]
    _u32.GetWindowTextLengthW.restype = ct.c_int
    _u32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
    _u32.GetWindowTextW.restype = ct.c_int
    _u32.GetWindowRect.argtypes = [wt.HWND, ct.POINTER(_RECT)]
    _u32.GetWindowRect.restype = wt.BOOL
    _u32.GetForegroundWindow.argtypes = []
    _u32.GetForegroundWindow.restype = wt.HWND
    _u32.ShowWindow.argtypes = [wt.HWND, ct.c_int]
    _u32.ShowWindow.restype = wt.BOOL
    _u32.SetForegroundWindow.argtypes = [wt.HWND]
    _u32.SetForegroundWindow.restype = wt.BOOL
    _u32.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ct.c_int, ct.c_int, ct.c_int, ct.c_int, wt.UINT]
    _u32.SetWindowPos.restype = wt.BOOL
    _u32.OpenClipboard.argtypes = [wt.HWND]
    _u32.OpenClipboard.restype = wt.BOOL
    _u32.CloseClipboard.argtypes = []
    _u32.CloseClipboard.restype = wt.BOOL
    _u32.EmptyClipboard.argtypes = []
    _u32.EmptyClipboard.restype = wt.BOOL
    _u32.IsClipboardFormatAvailable.argtypes = [wt.UINT]
    _u32.IsClipboardFormatAvailable.restype = wt.BOOL
    _u32.GetClipboardData.argtypes = [wt.UINT]
    _u32.GetClipboardData.restype = wt.HANDLE
    _u32.SetClipboardData.argtypes = [wt.UINT, wt.HANDLE]
    _u32.SetClipboardData.restype = wt.HANDLE
    _u32.EnumDisplayMonitors.argtypes = [wt.HDC, ct.c_void_p, MonitorEnumProc, wt.LPARAM]
    _u32.EnumDisplayMonitors.restype = wt.BOOL
    _u32.GetMonitorInfoW.argtypes = [wt.HMONITOR, ct.c_void_p]
    _u32.GetMonitorInfoW.restype = wt.BOOL

    _k32.GlobalAlloc.argtypes = [wt.UINT, ct.c_size_t]
    _k32.GlobalAlloc.restype = wt.HANDLE
    _k32.GlobalLock.argtypes = [wt.HANDLE]
    _k32.GlobalLock.restype = ct.c_void_p
    _k32.GlobalUnlock.argtypes = [wt.HANDLE]
    _k32.GlobalUnlock.restype = wt.BOOL
    _k32.GlobalFree.argtypes = [wt.HANDLE]
    _k32.GlobalFree.restype = wt.HANDLE
    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.OpenProcess.restype = wt.HANDLE
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.CloseHandle.restype = wt.BOOL
    _k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ct.POINTER(wt.DWORD)]
    _k32.QueryFullProcessImageNameW.restype = wt.BOOL
    _k32.GetProcessId.argtypes = [wt.HANDLE]
    _k32.GetProcessId.restype = wt.DWORD
    _k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.WaitForSingleObject.restype = wt.DWORD
    _s32.ShellExecuteExW.argtypes = [ct.POINTER(_SHELLEXECUTEINFOW)]
    _s32.ShellExecuteExW.restype = wt.BOOL

else:
    EnumWindowsProc = MonitorEnumProc = None
CF_UNICODETEXT = 13
SW_RESTORE = 9
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_NOOWNERZORDER = 0x0200
_MOVE_FLAGS = SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER
_PROCESS_QUERY_LIMITED = 0x1000

_FORBIDDEN_NAMES = {
    "cmd.exe", "powershell.exe", "powershell_ise.exe", "pwsh.exe", "wscript.exe",
    "cscript.exe", "rundll32.exe", "reg.exe", "regedit.exe", "wmic.exe",
    "shutdown.exe", "taskkill.exe", "mshta.exe", "schtasks.exe", "forfiles.exe",
}
_FORBIDDEN_STEMS = {name[:-4] for name in _FORBIDDEN_NAMES}
_FORBIDDEN_EXTS = {".bat", ".cmd", ".ps1", ".vbs", ".vbe", ".jse", ".wsf", ".wsc", ".hta", ".scr", ".pif"}
_PNAME_CACHE: dict[int, str] = {}


def _obj(props: dict[str, Any], required: list[str] | None = None, *, extra: bool = False) -> dict[str, Any]:
    sch: dict[str, Any] = {"type": "object", "properties": props, "additionalProperties": extra}
    if required is not None:
        sch["required"] = required
    return sch


def _mac_window_row(hwnd: int) -> dict[str, Any] | None:
    """按 CGWindowNumber 查窗口行（macOS）。"""
    if sys.platform != 'darwin':
        return None
    try:
        import macos_platform
        for w in macos_platform.list_windows():
            if int(w.get('hwnd') or 0) == int(hwnd):
                return w
    except Exception:
        pass
    return None


def _pid_of(hwnd: int) -> int:
    if sys.platform == 'darwin':
        row = _mac_window_row(hwnd)
        return int(row.get('pid') or 0) if row else 0
    pid = wt.DWORD(0)
    _u32.GetWindowThreadProcessId(int(hwnd), ct.byref(pid))
    return int(pid.value)


def _title_of(hwnd: int) -> str:
    if sys.platform == 'darwin':
        row = _mac_window_row(hwnd)
        return str(row.get('title') or '') if row else ""
    n = int(_u32.GetWindowTextLengthW(int(hwnd)))
    if n <= 0:
        return ""
    buf = ct.create_unicode_buffer(n + 2)
    _u32.GetWindowTextW(int(hwnd), buf, n + 2)
    return buf.value


def _rect_of(hwnd: int) -> list[int] | None:
    if sys.platform == 'darwin':
        row = _mac_window_row(hwnd)
        return list(row.get('rect') or []) if row else None
    r = _RECT()
    if not _u32.GetWindowRect(int(hwnd), ct.byref(r)):
        return None
    return [int(r.left), int(r.top), int(r.right), int(r.bottom)]


def _process_name(pid: int) -> str:
    if pid in _PNAME_CACHE:
        return _PNAME_CACHE[pid]
    name = ""
    h = _k32.OpenProcess(_PROCESS_QUERY_LIMITED, False, int(pid))
    if h:
        try:
            buf = ct.create_unicode_buffer(1024)
            size = wt.DWORD(1024)
            if _k32.QueryFullProcessImageNameW(h, 0, buf, ct.byref(size)):
                p = buf.value.replace("/", "\\").rstrip("\\")
                name = p.split("\\")[-1]
        finally:
            _k32.CloseHandle(h)
    if len(_PNAME_CACHE) < 2048 and name:
        _PNAME_CACHE[pid] = name
    return name


def _window_info(hwnd: int) -> dict[str, Any] | None:
    if sys.platform == 'darwin':
        row = _mac_window_row(hwnd)
        if row is None:
            return None
        pid = int(row.get("pid") or 0)
        fg_info = None
        try:
            import macos_ax
            fg_info = macos_ax.foreground_window_macos()
        except Exception:
            pass
        fg = int((fg_info or {}).get("hwnd") or 0)
        return {
            "hwnd": int(hwnd),
            "title": str(row.get("title") or ""),
            "pid": pid,
            "process_name": str(row.get("process") or ""),
            "rect": list(row.get("rect") or [0, 0, 0, 0]),
            "active": bool(fg == int(hwnd)),
            "minimized": bool(row.get("minimized", False)),
        }
    if not _u32.IsWindow(int(hwnd)):
        return None
    pid = _pid_of(hwnd)
    rect = _rect_of(hwnd) or [0, 0, 0, 0]
    fg = int(_u32.GetForegroundWindow() or 0)
    return {
        "hwnd": int(hwnd),
        "title": _title_of(hwnd),
        "pid": pid,
        "process_name": _process_name(pid),
        "rect": rect,
        "active": bool(fg == int(hwnd)),
        "minimized": bool(_u32.IsIconic(int(hwnd))),
    }


def _top_windows() -> list[dict[str, Any]]:
    if sys.platform == 'darwin':
        import macos_platform
        return [{**w, 'visible': True, 'minimized': False, 'foreground': False} for w in macos_platform.list_windows()]
    hwnds: list[int] = []
    cb = EnumWindowsProc(lambda h, _lp: (hwnds.append(int(h)), True)[1])
    _u32.EnumWindows(cb, 0)
    out = []
    for h in hwnds:
        info = _window_info(h)
        if info is not None:
            out.append(info)
    return out


def _external(w: dict[str, Any]) -> bool:
    try:
        return bool(host_window.external(w, live_pid=_pid_of))
    except Exception:
        return False


# --------------------------------------------------------------------------- monitors

def _monitors() -> list[dict[str, Any]]:
    if sys.platform == 'darwin':
        import macos_platform
        w, h = macos_platform.screen_size()
        return [{'index': 0, 'primary': True, 'left': 0, 'top': 0, 'right': w, 'bottom': h, 'width': w, 'height': h, 'work_left': 0, 'work_top': 0, 'work_right': w, 'work_bottom': h}]
    rows: list[dict[str, Any]] = []

    def _cb(hmon, _hdc, _rect_ptr, _lp):
        mi = _MONITORINFO()
        mi.cbSize = ct.sizeof(_MONITORINFO)
        if _u32.GetMonitorInfoW(hmon, ct.byref(mi)):
            r, w = mi.rcMonitor, mi.rcWork
            rows.append({
                "index": len(rows), "left": int(r.left), "top": int(r.top),
                "right": int(r.right), "bottom": int(r.bottom),
                "width": int(r.right - r.left), "height": int(r.bottom - r.top),
                "work_left": int(w.left), "work_top": int(w.top),
                "work_right": int(w.right), "work_bottom": int(w.bottom),
                "primary": bool(mi.dwFlags & 1),
            })
        return True

    cb = MonitorEnumProc(_cb)
    if not _u32.EnumDisplayMonitors(None, None, cb, 0):
        raise RuntimeError("EnumDisplayMonitors 失败")
    rows.sort(key=lambda m: (not m["primary"], m["left"], m["top"]))
    for i, m in enumerate(rows):
        m["index"] = i
    return rows


def _work_rect(monitor_index: int | None) -> tuple[list[int], int]:
    mons = _monitors()
    if not mons:
        raise RuntimeError("未检测到显示器")
    chosen = None
    if monitor_index is not None:
        if not (0 <= int(monitor_index) < len(mons)):
            raise ToolError("E_MONITOR_INDEX", "显示器索引超出范围。", safe_to_fallback=True)
        chosen = mons[int(monitor_index)]
    else:
        chosen = next((m for m in mons if m["primary"]), mons[0])
    wr = [chosen["work_left"], chosen["work_top"], chosen["work_right"], chosen["work_bottom"]]
    return wr, int(chosen["index"])


# --------------------------------------------------------------------------- clipboard

def _open_clipboard() -> bool:
    for attempt in range(10):
        if _u32.OpenClipboard(None):
            return True
        if attempt < 9:
            time.sleep(0.05)
    return False


def _read_clip_text() -> tuple[bool, str]:
    if sys.platform == 'darwin':
        import macos_platform
        txt = macos_platform.clipboard_get()
        return True, txt
    if not _open_clipboard():
        raise RuntimeError("无法打开剪贴板（持续忙）")
    try:
        if not _u32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return False, ""
        h = _u32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return False, ""
        ptr = _k32.GlobalLock(h)
        if not ptr:
            return False, ""
        try:
            text = ct.wstring_at(ptr)
        finally:
            _k32.GlobalUnlock(h)
        return True, str(text or "")
    finally:
        _u32.CloseClipboard()


def _write_clip_text(text: str) -> None:
    if sys.platform == 'darwin':
        import macos_platform
        if not macos_platform.clipboard_set(text):
            raise OSError('pbcopy failed')
        return
    payload = str(text).encode("utf-16-le") + b"\x00\x00"
    if not _open_clipboard():
        raise RuntimeError("无法打开剪贴板（持续忙）")
    try:
        if not _u32.EmptyClipboard():
            raise RuntimeError("EmptyClipboard 失败")
        hmem = _k32.GlobalAlloc(0x0042, len(payload))  # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not hmem:
            raise RuntimeError("GlobalAlloc 失败")
        ptr = _k32.GlobalLock(hmem)
        if not ptr:
            _k32.GlobalFree(hmem)
            raise RuntimeError("GlobalLock 失败")
        try:
            ct.memmove(ptr, payload, len(payload))
        finally:
            _k32.GlobalUnlock(hmem)
        if not _u32.SetClipboardData(CF_UNICODETEXT, hmem):
            _k32.GlobalFree(hmem)
            raise RuntimeError("SetClipboardData 失败")
        # Ownership of hmem now belongs to the system; never GlobalFree it.
    finally:
        _u32.CloseClipboard()


# --------------------------------------------------------------------------- image helpers

def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _ahash(image: Image.Image) -> str:
    small = image.convert("L").resize((8, 8), Image.Resampling.LANCZOS)
    px = list(small.tobytes())
    avg = sum(px) / float(len(px) or 1)
    bits = 0
    for p in px:
        bits = (bits << 1) | (1 if p >= avg else 0)
    return f"{bits:016x}"


def _image_info_data(args: dict[str, Any]) -> dict[str, Any]:
    path = str(args["path"])
    with Image.open(path) as im:
        im.load()
        width, height, mode = int(im.width), int(im.height), str(im.mode)
        ah = _ahash(im)
    return {
        "path": path, "exists": True, "width": width, "height": height,
        "mode": mode, "size_bytes": int(os.path.getsize(path)),
        "sha256": _sha256(path), "perceptual_hash": ah,
    }


def _image_find_data(args: dict[str, Any]) -> dict[str, Any]:
    path = args.get("path")
    if path is not None:
        with Image.open(str(path)) as im:
            im.load()
            rgb = im.convert("RGB")
            words_raw = ocr_words(rgb)
            ox = oy = 0
    else:
        reg = [int(v) for v in args["region"]]
        shot = ImageGrab.grab(bbox=tuple(reg))
        words_raw = ocr_words(shot)
        ox, oy = reg[0], reg[1]

    words: list[dict[str, Any]] = []
    for w in words_raw:
        l, t, r, b = int(w["left"]) + ox, int(w["top"]) + oy, int(w["right"]) + ox, int(w["bottom"]) + oy
        words.append({"text": str(w["text"]), "bbox": [l, t, r, b],
                      "center": [(l + r) // 2, (t + b) // 2]})
    matches: list[dict[str, Any]] = []
    query = str(args.get("query") or "").strip()
    if query:
        ql = query.lower()
        for w in words:
            if ql in w["text"].lower():
                matches.append({"text": w["text"], "rect": list(w["bbox"]), "center": list(w["center"])})
    return {"words": words, "count": len(words), "found_query": bool(matches), "matches": matches}


def _load_diff_image(path_key: str, region_key: str, args: dict[str, Any]) -> Image.Image:
    if args.get(path_key) is not None:
        with Image.open(str(args[path_key])) as im:
            return im.convert("L").copy()
    r = tuple(int(v) for v in args[region_key])
    return ImageGrab.grab(bbox=r).convert("L")


def _image_diff_data(args: dict[str, Any]) -> dict[str, Any]:
    a = _load_diff_image("before_path", "before_region", args)
    b = _load_diff_image("after_path", "after_region", args)
    tw, th = max(1, min(a.width, b.width)), max(1, min(a.height, b.height))
    if a.size != (tw, th):
        a = a.resize((tw, th), Image.Resampling.LANCZOS)
    if b.size != (tw, th):
        b = b.resize((tw, th), Image.Resampling.LANCZOS)
    diff = ImageChops.difference(a, b)
    hist = diff.histogram()
    total = float(tw * th)
    mean_abs = sum(i * c for i, c in enumerate(hist)) / total
    changed_px = sum(hist[17:])  # grayscale delta > 16
    ratio = changed_px / total
    mask = diff.point(lambda p: 255 if p > 16 else 0)
    bbox = mask.getbbox()
    return {
        "changed_ratio": float(ratio), "mean_abs_diff": float(mean_abs),
        "changed_bbox": [int(v) for v in bbox] if bbox else None,
        "image_size": [int(tw), int(th)], "changed": bool(ratio >= 0.001),
    }


# --------------------------------------------------------------------------- window arrange

def _layout_rects(layout: str, work: list[int], n: int) -> list[list[int]]:
    if n <= 0:
        return []
    l, t, r, b = work
    w, h = max(1, r - l), max(1, b - t)
    out: list[list[int]] = []
    if layout == "horizontal":
        for i in range(n):
            x0 = l + (w * i) // n
            x1 = l + (w * (i + 1)) // n
            out.append([x0, t, x1, b])
    elif layout == "vertical":
        for i in range(n):
            y0 = t + (h * i) // n
            y1 = t + (h * (i + 1)) // n
            out.append([l, y0, r, y1])
    else:
        cols = max(1, int(math.ceil(math.sqrt(n))))
        rows = max(1, int(math.ceil(n / cols)))
        gap = 4
        cw, ch = max(1, (w - gap * (cols - 1)) // cols), max(1, (h - gap * (rows - 1)) // rows)
        for i in range(n):
            row, col = divmod(i, cols)
            x0, y0 = l + col * (cw + gap), t + row * (ch + gap)
            x1 = r if col == cols - 1 else x0 + cw
            y1 = b if row == rows - 1 else y0 + ch
            out.append([x0, y0, x1, y1])
    return out


def _arrange_targets(args: dict[str, Any]) -> list[int]:
    hwnds = [int(h) for h in (args.get("hwnds") or [])]
    tf = str(args.get("title_filter") or "").strip().lower()
    picked: list[int] = []
    if hwnds:
        for h in hwnds[:16]:
            info = _window_info(h)
            if info and not info["minimized"] and _external(info):
                picked.append(h)
    else:
        for info in _top_windows():
            if len(picked) >= (16 if tf else 4):
                break
            if info["minimized"] or not info["title"].strip():
                continue
            if sys.platform == 'darwin':
                if not _mac_window_alive(info["hwnd"]) or not _external(info):
                    continue
            else:
                if not _u32.IsWindowVisible(info["hwnd"]) or not _external(info):
                    continue
            if tf and tf not in info["title"].lower():
                continue
            if info["hwnd"] not in picked:
                picked.append(info["hwnd"])
    return list(dict.fromkeys(picked))


def _windows_overlap(a: list[int], b: list[int], tol: int = 4) -> bool:
    ow = min(a[2], b[2]) - max(a[0], b[0])
    oh = min(a[3], b[3]) - max(a[1], b[1])
    return ow > tol and oh > tol


# --------------------------------------------------------------------------- app_open

def _check_target_safe(target: str) -> None:
    raw = target.strip().strip('"')
    base = os.path.basename(raw.replace("/", "\\")).lower()
    first = re_split_first(base)
    stem, ext = os.path.splitext(base)
    if base in _FORBIDDEN_NAMES or first in _FORBIDDEN_NAMES or stem in _FORBIDDEN_STEMS or first[:-4] in _FORBIDDEN_STEMS:
        raise ToolError("E_OPEN_FORBIDDEN", "禁止启动命令行或脚本宿主程序。", safe_to_fallback=False)
    if ext in _FORBIDDEN_EXTS:
        raise ToolError("E_OPEN_FORBIDDEN", "禁止通过通用打开工具执行脚本文件。", safe_to_fallback=False)


def re_split_first(base: str) -> str:
    parts = base.split(None, 1)
    return parts[0] if parts else ""


def _shell_open(path_or_url: str, wait_ms: int, before_hwnds: set[int]) -> tuple[int | None, int | None, bool]:
    sei = _SHELLEXECUTEINFOW()
    sei.cbSize = ct.sizeof(_SHELLEXECUTEINFOW)
    sei.fMask = 0x00000040  # SEE_MASK_NOCLOSEPROCESS
    sei.lpVerb = "open"
    sei.lpFile = path_or_url
    sei.nShow = 1
    if not _s32.ShellExecuteExW(ct.byref(sei)) or int(sei.hInstApp or 0) <= 32:
        raise RuntimeError("ShellExecuteEx 未能发起打开请求")
    hproc = sei.hProcess
    pid = int(_k32.GetProcessId(hproc)) if hproc else None
    deadline = time.monotonic() + max(0.0, min(wait_ms, 30000) / 1000.0)
    window_hwnd = None
    alive = False
    try:
        while True:
            if hproc:
                alive = _k32.WaitForSingleObject(hproc, 0) == 0x00000102  # WAIT_TIMEOUT
            for w in _top_windows():
                h = w["hwnd"]
                if h not in before_hwnds and _u32.IsWindowVisible(h) and w["title"].strip():
                    window_hwnd = int(h)
                    break
            if window_hwnd is not None or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if window_hwnd is not None and not pid:
            pid = _pid_of(window_hwnd)
        if window_hwnd is not None:
            alive = bool(_u32.IsWindow(window_hwnd))
    finally:
        if hproc:
            _k32.CloseHandle(hproc)
    return pid, window_hwnd, bool(alive)


def _pid_alive(pid: int) -> bool:
    h = _k32.OpenProcess(0x00100000 | _PROCESS_QUERY_LIMITED, False, int(pid))  # SYNCHRONIZE
    if not h:
        return False
    try:
        return _k32.WaitForSingleObject(h, 0) == 0x00000102
    finally:
        _k32.CloseHandle(h)


# --------------------------------------------------------------------------- verify functions

def _vr(ok: bool, detail: str, checks: list[Any] | None = None) -> dict[str, Any]:
    return {"verified": bool(ok), "detail": detail, "checks": list(checks or [])}


def _mac_window_alive(hwnd: int) -> bool:
    if sys.platform != 'darwin':
        return False
    try:
        import macos_platform
        return any(int(w.get('hwnd') or 0) == int(hwnd) for w in macos_platform.list_windows())
    except Exception:
        return False


def _mac_pid_alive(pid: int) -> bool:
    if sys.platform != 'darwin':
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except Exception:
        return False


def _verify_window_list(args, env, vctx):
    data = env.get("data") or {}
    wins = data.get("windows") or []
    live_ok = True
    for w in wins[:25]:
        h = int(w["hwnd"])
        if sys.platform == 'darwin':
            alive = _mac_window_alive(h)
            pid = _pid_of(h) if alive else 0
        else:
            alive = _u32.IsWindow(h)
            pid = _pid_of(h) if alive else 0
        if not h or not alive or not host_window.external({"hwnd": h, "pid": pid}):
            live_ok = False
            break
    ok = live_ok and data.get("count") == len(wins) and isinstance(data.get("foreground_hwnd"), int)
    return _vr(ok, "窗口句柄与数量已独立复核", [{"count": len(wins), "live_ok": live_ok}])


def _verify_window_focus(args, env, vctx):
    hwnd = int((env.get("data") or {}).get("hwnd") or args.get("hwnd") or 0)
    if sys.platform == 'darwin':
        fg_now = 0
        try:
            import macos_ax
            fg_info = macos_ax.foreground_window_macos()
            fg_now = int((fg_info or {}).get("hwnd") or 0)
        except Exception:
            pass
        ok = bool(hwnd and _mac_window_alive(hwnd) and fg_now == hwnd)
        return _vr(ok, "已重新读取真实前台窗口" if ok else "真实前台窗口仍不是目标窗口",
                   [{"foreground_hwnd": fg_now, "target_hwnd": hwnd}])
    fg_now = int(_u32.GetForegroundWindow() or 0) if hwnd else 0
    ok = bool(hwnd and _u32.IsWindow(hwnd) and fg_now == hwnd)
    return _vr(ok, "已重新读取真实前台窗口" if ok else "真实前台窗口仍不是目标窗口（可能被前台锁拦截）",
               [{"foreground_hwnd": fg_now, "target_hwnd": hwnd}])


def _verify_window_arrange(args, env, vctx):
    arranged = (env.get("data") or {}).get("arranged") or []
    try:
        work, _ = _work_rect(args.get("monitor_index"))
        targets = _layout_rects(args.get("layout") or "grid", work, len(arranged))
    except Exception:
        return _vr(False, "无法重新计算目标工作区", [])
    rects: list[list[int]] = []
    pos_ok = len(targets) == len(arranged)
    for item, target in zip(arranged, targets):
        r = _rect_of(int(item["hwnd"]))
        if r is None:
            pos_ok = False
            break
        rects.append(r)
        if any(abs(r[i] - target[i]) > 8 for i in range(4)):
            pos_ok = False
    overlap = any(_windows_overlap(rects[i], rects[j], 4) for i in range(len(rects)) for j in range(i + 1, len(rects)))
    ok = pos_ok and not overlap and len(rects) == len(arranged)
    return _vr(ok, "窗口实时位置与布局复核完成", [{"overlap": overlap, "checked": len(rects)}])


def _verify_monitor_list(args, env, vctx):
    try:
        mons = _monitors()
    except Exception:
        return _vr(False, "重新枚举显示器失败", [])
    data = env.get("data") or {}
    shape_ok = all(m["width"] > 0 and m["height"] > 0 and
                   m["left"] <= m["work_left"] <= m["work_right"] <= m["right"] and
                   m["top"] <= m["work_top"] <= m["work_bottom"] <= m["bottom"] for m in mons)
    ok = len(mons) > 0 and data.get("count") == len(mons) and shape_ok
    return _vr(ok, "显示器与工作区已重新枚举核对", [{"monitors": len(mons)}])


def _verify_clip_set(args, env, vctx):
    try:
        avail, text = _read_clip_text()
        ok = avail and text == str(args.get("text") or "")
    except Exception as exc:
        return _vr(False, f"重新读取剪贴板失败（{type(exc).__name__}）", [])
    return _vr(ok, "已重新读取剪贴板并与目标文本精确比较", [{"match": ok}])


def _verify_clip_get(args, env, vctx):
    try:
        avail, text = _read_clip_text()
    except Exception:
        return _vr(False, "重新读取剪贴板失败", [])
    data = env.get("data") or {}
    ok = avail == data.get("available") and (not avail or text == data.get("text"))
    return _vr(ok, "剪贴板读取结果已与当前环境独立核对", [{"available": avail}])


def _verify_image_info(args, env, vctx):
    try:
        cur = _image_info_data(args)
        d = env.get("data") or {}
        ok = cur["sha256"] == d.get("sha256") and cur["width"] == d.get("width") and cur["height"] == d.get("height")
    except Exception:
        return _vr(False, "重新读取图像文件失败", [])
    return _vr(ok, "已独立重算文件 SHA-256 和尺寸", [{"hash_match": ok}])


def _verify_image_find_text(args, env, vctx):
    d = env.get("data") or {}
    words = d.get("words") or []
    boxes_ok = all(len(w.get("bbox", [])) == 4 and w["bbox"][2] > w["bbox"][0] and w["bbox"][3] > w["bbox"][1] for w in words)
    consistent = d.get("count") == len(words) and d.get("found_query") == bool(d.get("matches"))
    exists_ok = True
    if args.get("path") is not None:
        exists_ok = os.path.isfile(str(args["path"]))
    ok = boxes_ok and consistent and exists_ok
    return _vr(ok, "OCR 坐标框与图像来源环境一致性已核对", [{"words": len(words), "boxes_ok": boxes_ok}])


def _verify_image_diff(args, env, vctx):
    try:
        cur = _image_diff_data(args)
    except Exception:
        return _vr(False, "重新计算图像差分失败", [])
    d = env.get("data") or {}
    ok = (abs(cur["mean_abs_diff"] - float(d.get("mean_abs_diff", -1))) < 1e-6 and
          cur["image_size"] == d.get("image_size") and cur["changed"] == d.get("changed"))
    return _vr(ok, "图像差分已独立重算", [{"changed": cur["changed"]}])


def _verify_app_open(args, env, vctx):
    d = env.get("data") or {}
    if sys.platform == 'darwin':
        hwnd = d.get("window_hwnd")
        if hwnd:
            ok = bool(_mac_window_alive(int(hwnd)))
            return _vr(ok, "检测到的新窗口仍然有效" if ok else "新窗口已消失", [{"hwnd": int(hwnd)}])
        pid = d.get("pid")
        if d.get("process_alive") and pid:
            ok = _mac_pid_alive(int(pid))
            return _vr(ok, "已检查目标进程存活状态" if ok else "目标进程已退出", [{"pid": int(pid)}])
        return _vr(False, "已发出打开请求，未确认窗口出现", [])
    hwnd = d.get("window_hwnd")
    if hwnd:
        ok = bool(_u32.IsWindow(int(hwnd)))
        return _vr(ok, "检测到的新窗口句柄仍然有效" if ok else "新窗口已消失", [{"hwnd": int(hwnd)}])
    pid = d.get("pid")
    if d.get("process_alive") and pid:
        ok = _pid_alive(int(pid))
        return _vr(ok, "已检查目标进程存活状态", [{"pid": int(pid)}])
    return _vr(False, "已发出打开请求，未确认窗口出现", [])


# --------------------------------------------------------------------------- tool handlers

def _window_list(args, ctx):
    ctx.check()
    tf = str(args.get("title_filter") or "").strip().lower()
    pf = str(args.get("process_name") or "").strip().lower()
    limit = int(args.get("max_results") or 50)
    if sys.platform == 'darwin':
        import macos_platform
        fg_info = macos_platform.active_window() if hasattr(macos_platform, 'active_window') else None
        fg = int((fg_info or {}).get("hwnd") or 0)
        if not fg:
            try:
                import macos_ax
                fg = int((macos_ax.foreground_window_macos() or {}).get("hwnd") or 0)
            except Exception:
                fg = 0
    else:
        fg = int(_u32.GetForegroundWindow() or 0)
    rows: list[dict[str, Any]] = []
    for w in _top_windows():
        if not _external(w):
            continue
        pname = str(w.get("process_name") or w.get("process") or "")
        wtitle = str(w.get("title") or "")
        if tf and tf not in wtitle.lower():
            continue
        if pf and pf not in pname.lower():
            continue
        rows.append({
            "hwnd": w["hwnd"], "title": wtitle, "pid": w["pid"],
            "process_name": pname, "rect": w["rect"],
            "active": bool(fg == w["hwnd"]), "minimized": w.get("minimized", False),
        })
        if len(rows) >= limit:
            break
    skey = "windows:list"
    if ctx.task_ctx is not None:
        siblings = []
        for i, w in enumerate(rows):
            e = ctx.task_ctx.remember_entity(
                "window", w["title"] or w["process_name"] or f"窗口{w['hwnd']}",
                ref={"hwnd": w["hwnd"]}, rect=list(w["rect"]),
                meta={"pid": w["pid"], "process_name": w["process_name"]},
                siblings_key=skey, sibling_index=i,
            )
            siblings.append({"entity": e, "rect": list(w["rect"])})
        ctx.task_ctx.set_siblings(skey, siblings)
    return {"ok": True, "data": {"windows": rows, "count": len(rows), "foreground_hwnd": fg},
            "verified": True, "side_effect_committed": False, "layer": "native_api"}


def _focus_precondition(args, ctx):
    if not args.get("hwnd") and not str(args.get("title") or "").strip():
        return "window_focus 至少需要 hwnd 或 title 之一"
    return None


def _window_focus(args, ctx):
    ctx.check()
    hwnd = int(args["hwnd"]) if args.get("hwnd") else 0
    if not hwnd:
        needle = str(args["title"]).strip().lower()
        for w in _top_windows():
            if needle in w["title"].lower() and _external(w):
                hwnd = w["hwnd"]
                break
    if sys.platform == 'darwin':
        if not hwnd or not _mac_window_alive(hwnd):
            raise ToolError("E_WINDOW_NOT_FOUND", "目标窗口不存在。", safe_to_fallback=True)
        pid = _pid_of(hwnd)
        if not _external({"hwnd": hwnd, "pid": pid}):
            return {"ok": False, "error_code": "E_SELF_WINDOW", "error": "目标属于助手自身窗口，拒绝激活。",
                    "side_effect_committed": False, "safe_to_fallback": False, "layer": "native_api"}
        title = _title_of(hwnd)
        try:
            import macos_platform
            macos_platform.activate_pid(pid)
        except Exception:
            pass
        deadline = time.monotonic() + 0.6
        fg_now = False
        while time.monotonic() < deadline:
            ctx.check()
            try:
                import macos_ax
                fg_info = macos_ax.foreground_window_macos()
                fg_now = int((fg_info or {}).get("hwnd") or 0) == hwnd
            except Exception:
                fg_now = False
            if fg_now:
                break
            time.sleep(0.05)
        return {"ok": True, "data": {"hwnd": hwnd, "foreground_now": fg_now, "title": title},
                "verified": fg_now, "side_effect_committed": True, "layer": "native_api"}
    if not hwnd or not _u32.IsWindow(hwnd):
        raise ToolError("E_WINDOW_NOT_FOUND", "目标窗口不存在。", safe_to_fallback=True)
    pid = _pid_of(hwnd)
    if not _external({"hwnd": hwnd, "pid": pid}):
        return {"ok": False, "error_code": "E_SELF_WINDOW", "error": "目标属于助手自身窗口，拒绝激活。",
                "side_effect_committed": False, "safe_to_fallback": False, "layer": "native_api"}
    title = _title_of(hwnd)
    if _u32.IsIconic(hwnd):
        _u32.ShowWindow(hwnd, SW_RESTORE)
        time.sleep(0.05)
    _u32.SetForegroundWindow(hwnd)
    deadline = time.monotonic() + 0.6
    fg_now = False
    while time.monotonic() < deadline:
        ctx.check()
        fg_now = int(_u32.GetForegroundWindow() or 0) == hwnd
        if fg_now:
            break
        time.sleep(0.05)
    fg_now = int(_u32.GetForegroundWindow() or 0) == hwnd
    return {"ok": True, "data": {"hwnd": hwnd, "foreground_now": fg_now, "title": title},
            "verified": fg_now, "side_effect_committed": True, "layer": "native_api"}


def _window_arrange(args, ctx):
    ctx.check()
    layout = args.get("layout") or "grid"
    work, _ = _work_rect(args.get("monitor_index"))
    targets = _arrange_targets(args)
    if not targets:
        return {"ok": False, "error_code": "E_NO_WINDOWS", "error": "没有可排列的外部非最小化窗口。",
                "side_effect_committed": False, "safe_to_fallback": True, "layer": "native_api"}
    slots = _layout_rects(layout, work, len(targets))
    originals: dict[int, list[int]] = {}
    moved: list[int] = []
    for hwnd, rect in zip(targets, slots):
        ctx.check()
        old = _rect_of(hwnd)
        if old is not None:
            originals[hwnd] = list(old)
        if sys.platform == 'darwin':
            try:
                import macos_ax
                res = macos_ax.ax_move_resize_window(int(hwnd), int(rect[0]), int(rect[1]),
                                                     int(rect[2] - rect[0]), int(rect[3] - rect[1]))
                ok = bool(res.get("success"))
            except Exception:
                ok = False
        else:
            ok = bool(_u32.SetWindowPos(hwnd, None, rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1], _MOVE_FLAGS))
        if ok:
            moved.append(hwnd)
        else:
            return {"ok": False, "error_code": "E_ARRANGE_FAILED", "error": f"移动窗口句柄 {hwnd} 失败。",
                    "side_effect_committed": bool(moved), "safe_to_fallback": False, "layer": "native_api"}

    if ctx.task_ctx is not None and originals:
        snapshot = {int(h): tuple(r) for h, r in originals.items()}

        def _undo(snap=snapshot):
            restored = 0
            for h, box in snap.items():
                if sys.platform == 'darwin':
                    if not _mac_window_alive(h):
                        continue
                    try:
                        import macos_ax
                        res = macos_ax.ax_move_resize_window(int(h), int(box[0]), int(box[1]),
                                                             int(box[2] - box[0]), int(box[3] - box[1]))
                        moved_ok = bool(res.get("success"))
                    except Exception:
                        moved_ok = False
                else:
                    if not _u32.IsWindow(h):
                        continue
                    moved_ok = bool(_u32.SetWindowPos(h, None, box[0], box[1], box[2] - box[0], box[3] - box[1], _MOVE_FLAGS))
                if moved_ok:
                    cur = _rect_of(h)
                    if cur and all(abs(cur[i] - box[i]) <= 8 for i in range(4)):
                        restored += 1
            return {"ok": restored == len(snap), "verified": restored == len(snap)}

        ctx.task_ctx.record_undo("恢复窗口排列前的位置", _undo)
    arranged = []
    for h in targets:
        r = _rect_of(h) or [0, 0, 0, 0]
        arranged.append({"hwnd": int(h), "rect": [int(v) for v in r]})
    return {"ok": True, "data": {"arranged": arranged, "count": len(arranged)},
            "verified": True, "side_effect_committed": True, "layer": "native_api"}


def _monitor_list(args, ctx):
    ctx.check()
    mons = _monitors()
    return {"ok": True, "data": {"monitors": mons, "count": len(mons)},
            "verified": bool(mons), "side_effect_committed": False, "layer": "native_api"}


def _clip_set(args, ctx):
    ctx.check()
    text = str(args.get("text") or "")
    try:
        _old_avail, old_text = _read_clip_text()
    except Exception:
        _old_avail, old_text = False, ""
    ctx.check()
    try:
        _write_clip_text(text)
    except Exception as exc:
        return {"ok": False, "error_code": "E_CLIP_SET_FAILED", "error": f"写入剪贴板失败（{type(exc).__name__}）。",
                "side_effect_committed": True, "safe_to_fallback": False, "layer": "native_api"}
    if ctx.task_ctx is not None:
        snap = str(old_text)

        def _undo_clip(saved=snap):
            try:
                _write_clip_text(saved)
                avail, cur = _read_clip_text()
                ok = avail and cur == saved
                return {"ok": ok, "verified": ok}
            except Exception:
                return {"ok": False, "verified": False, "error": "恢复剪贴板异常"}

        ctx.task_ctx.record_undo("恢复原剪贴板", _undo_clip)
    return {"ok": True, "data": {"length": len(text), "restored_undo": True},
            "verified": True, "side_effect_committed": True, "layer": "native_api"}


def _clip_get(args, ctx):
    ctx.check()
    avail, text = _read_clip_text()
    if text and ctx.task_ctx is not None:
        ctx.task_ctx.set_slot("last_text", text[:200000])
        ctx.task_ctx.remember_entity("text", f"{len(text)}字文本", ref=text[:200000])
    return {"ok": True, "data": {"text": text, "length": len(text), "available": bool(avail)},
            "verified": True, "side_effect_committed": False, "layer": "native_api"}


def _image_info(args, ctx):
    ctx.check()
    try:
        data = _image_info_data(args)
    except Exception:
        raise ToolError("E_IMAGE_INVALID", "文件不存在或不是可读取的图片。", safe_to_fallback=True)
    return {"ok": True, "data": data, "verified": True, "side_effect_committed": False, "layer": "native_api"}


def _image_find_pre(args, ctx):
    if args.get("path") is None and args.get("region") is None:
        return "需要 path 或 region 至少一项"
    if args.get("path") is not None and not os.path.isfile(str(args["path"])):
        return "图片路径不存在或不是文件"
    reg = args.get("region")
    if reg is not None and not (len(reg) == 4 and reg[2] > reg[0] and reg[3] > reg[1]):
        return "region 必须是 [l,t,r,b] 且右下角大于左上角"
    return None


def _image_find_text(args, ctx):
    ctx.check()
    try:
        data = _image_find_data(args)
    except Exception as exc:
        raise ToolError("E_OCR_FAILED", f"本机 OCR 识别失败（{type(exc).__name__}）。", safe_to_fallback=True)
    return {"ok": True, "data": data, "verified": True, "side_effect_committed": False, "layer": "ocr"}


def _diff_pre(args, ctx):
    has_paths = args.get("before_path") is not None or args.get("after_path") is not None
    has_regs = args.get("before_region") is not None or args.get("after_region") is not None
    if has_paths and has_regs:
        return "文件对与区域对只能选择一组"
    if has_paths:
        bp, ap = args.get("before_path"), args.get("after_path")
        if not bp or not ap or not os.path.isfile(str(bp)) or not os.path.isfile(str(ap)):
            return "before_path 与 after_path 必须成对提供且文件存在"
        return None
    if has_regs:
        br, ar = args.get("before_region"), args.get("after_region")
        for r in (br, ar):
            if not r or len(r) != 4 or not (r[2] > r[0] and r[3] > r[1]):
                return "before_region 与 after_region 必须是有效 [l,t,r,b]"
        return None
    return "必须提供 before_path/after_path 或 before_region/after_region"


def _image_diff(args, ctx):
    ctx.check()
    try:
        data = _image_diff_data(args)
    except Exception as exc:
        raise ToolError("E_IMAGE_DIFF_FAILED", f"图像差分失败（{type(exc).__name__}）。", safe_to_fallback=True)
    return {"ok": True, "data": data, "verified": True, "side_effect_committed": False, "layer": "native_api"}


_MAC_FORBIDDEN_EXTS = {
    ".command", ".terminal", ".sh", ".zsh", ".bash", ".csh", ".ksh", ".scpt", ".applescript",
    ".scptd", ".workflow", ".action", ".dmg", ".pkg", ".mpkg", ".install", ".rtf",  # rtf 可含链接
    # 脚本 / 可执行内容：交给默认程序可能直接执行
    ".py", ".pyw", ".pyc", ".pyz", ".jar", ".pl", ".rb", ".php", ".js", ".mjs", ".lua",
    ".exe", ".com", ".bat", ".cmd", ".msi", ".bin", ".run", ".tool", ".inetloc", ".fileloc",
    ".webloc", ".prefpane", ".osax", ".plugin", ".kext", ".appex", ".saver", ".qlgenerator",
    # 含宏的 Office 文档
    ".xlsm", ".xltm", ".xlam", ".xlsb", ".docm", ".dotm", ".pptm", ".potm", ".ppam", ".sldm",
}
_MAC_SCRIPT_SHEBANGS = (b"#!",)
# 注意：Terminal.app 已从白名单移除（可执行任意命令）。
_MAC_ALLOWED_APPS = {
    "/System/Applications/Calculator.app",
    "/System/Applications/TextEdit.app",
    "/System/Library/CoreServices/Finder.app",
    "/System/Applications/Preview.app",
    "/Applications/Google Chrome.app",
    "/Applications/Microsoft Edge.app",
    "/Applications/Safari.app",
    "/Applications/WeChat.app",
    "/Applications/Sublime Text.app",
    # charmap 在 macOS 上映射到无害的字形查看器 Font Book（actions.MAC_OPEN_APPS）
    "/System/Applications/Font Book.app",
}
_MAC_ALLOWED_APPS_RAW = {p.lower() for p in _MAC_ALLOWED_APPS}


def _mac_in_app_bundle(path: str) -> bool:
    """True if ``path`` is (or resolves into) a .app bundle."""
    low = path.lower()
    return low.endswith(".app") or ".app/" in low


def _mac_forbidden_ext(path: str) -> bool:
    base = os.path.basename(str(path).rstrip("/")).lower().rstrip()
    # 去掉结尾的 "/."、"/.." 之类残留
    while base in (".", ".."):
        base = ""
    _stem, ext = os.path.splitext(base)
    return ext in _MAC_FORBIDDEN_EXTS


def _mac_file_is_executable_content(path: str) -> bool:
    """普通文件若带可执行位、Mach-O/脚本魔数，视为可执行内容。"""
    try:
        st = os.stat(path)
    except OSError:
        return True
    if not os.path.isfile(path):
        return False
    if st.st_mode & 0o111:
        return True
    try:
        with open(path, "rb") as f:
            head = f.read(4)
    except OSError:
        return True
    if head.startswith(b"#!"):
        return True
    if head in (b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
                b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"):
        return True
    return False


def _mac_open_target_policy(target: str, ctx) -> tuple[str, str]:
    """macOS 打开目标的白名单策略。返回 (kind, resolved)。

    先 realpath，再同时校验原始路径与解析后的真实路径：符号链接、结尾的
    "/" 或 "/." 都不能绕过扩展名/可执行检查。
    """
    raw = target.strip().strip('"')
    if "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise ToolError("E_OPEN_POLICY", "只允许打开 http/https 网址。", safe_to_fallback=False)
        if parsed.username or parsed.password:
            raise ToolError("E_OPEN_POLICY", "网址不能携带用户名或密码。", safe_to_fallback=False)
        return ("url", raw)
    # Resolve symlinks and normalise before any extension / whitelist checks.
    expanded = os.path.expanduser(raw)
    real = os.path.realpath(expanded)
    real_low = real.lower()
    if _mac_forbidden_ext(raw) or _mac_forbidden_ext(expanded) or _mac_forbidden_ext(real):
        raise ToolError("E_OPEN_FORBIDDEN", "禁止通过通用打开工具执行脚本、可执行内容或安装包。", safe_to_fallback=False)
    # 白名单应用（按 .app 全路径或白名单键名）
    import actions as _actions
    key = raw
    if key in _actions.OPEN_APPS:
        resolved = _actions._open_target(key)
        if _mac_in_app_bundle(str(resolved)) and str(resolved).lower() not in _MAC_ALLOWED_APPS_RAW:
            raise ToolError("E_OPEN_POLICY", "只能打开白名单内的应用。", safe_to_fallback=False)
        return ("app", resolved)
    for allowed in _MAC_ALLOWED_APPS:
        if real_low == allowed.lower() or os.path.abspath(expanded).lower().rstrip("/") == allowed.lower():
            return ("app", allowed)
    # Any .app bundle (including .APP, symlinks resolving to .app, or binaries
    # inside .app/Contents/MacOS/...) is refused unless explicitly whitelisted.
    if _mac_in_app_bundle(raw) or _mac_in_app_bundle(real):
        if real_low in _MAC_ALLOWED_APPS_RAW:
            return ("app", real)
        raise ToolError("E_OPEN_POLICY", "只能打开白名单内的应用。", safe_to_fallback=False)
    full = real
    if not os.path.exists(full):
        raise ToolError("E_OPEN_NOT_FOUND", "本地文件或目录不存在，且不是白名单应用。", safe_to_fallback=False)
    if os.path.isdir(full):
        return ("file", full)
    if _mac_file_is_executable_content(full) or (os.path.lexists(expanded) and not os.path.islink(expanded)
                                                 and _mac_file_is_executable_content(expanded)):
        raise ToolError("E_OPEN_FORBIDDEN", "目标是可执行文件或脚本，拒绝打开。", safe_to_fallback=False)
    return ("file", full)


def _mac_expected_owner_names(kind: str, resolved: str) -> set[str] | None:
    """打开目标应当由哪个应用显示窗口。返回小写名称集合；无法判断时返回 None。"""
    def stem(pth: str) -> str:
        return os.path.splitext(os.path.basename(str(pth).rstrip("/")))[0].lower()
    try:
        if kind == "app":
            names = {stem(resolved)}
            try:
                from Foundation import NSBundle  # type: ignore
                b = NSBundle.bundleWithPath_(str(resolved))
                info = b.infoDictionary() if b is not None else None
                if info:
                    for k in ("CFBundleDisplayName", "CFBundleName", "CFBundleExecutable"):
                        v = info.get(k)
                        if v:
                            names.add(str(v).lower())
            except Exception:
                pass
            return names
        from AppKit import NSWorkspace  # type: ignore
        from Foundation import NSURL  # type: ignore
        ws = NSWorkspace.sharedWorkspace()
        if kind == "url":
            url = NSURL.URLWithString_(str(resolved))
        else:
            url = NSURL.fileURLWithPath_(str(resolved))
        app_url = ws.URLForApplicationToOpenURL_(url) if url is not None else None
        if app_url is None:
            return None
        path = str(app_url.path())
        names = {stem(path)}
        try:
            from Foundation import NSBundle  # type: ignore
            b = NSBundle.bundleWithPath_(path)
            info = b.infoDictionary() if b is not None else None
            if info:
                for k in ("CFBundleDisplayName", "CFBundleName", "CFBundleExecutable"):
                    v = info.get(k)
                    if v:
                        names.add(str(v).lower())
        except Exception:
            pass
        return names
    except Exception:
        return None


def _app_open(args, ctx):
    ctx.check()
    target = str(args.get("target") or "").strip()
    if not target or len(target) > 2048:
        raise ToolError("E_OPEN_TARGET", "打开目标为空或过长。", safe_to_fallback=False)
    if sys.platform == 'darwin':
        # macOS 与 Windows 走同一套前置策略：不允许任意 .command/.app/URL scheme
        # 或任意 app 名直接交给 /usr/bin/open。
        import macos_platform
        try:
            kind, resolved = _mac_open_target_policy(target, ctx)
        except ToolError as exc:
            return {"ok": False, "error_code": exc.code, "error": exc.message,
                    "side_effect_committed": False, "safe_to_fallback": False, "layer": "native_api"}
        ctx.check()
        wait_ms = int(args.get("wait_window_ms", 4000))
        before_hwnds = {w["hwnd"] for w in _top_windows()}
        expected_owners = _mac_expected_owner_names(kind, str(resolved))
        try:
            if kind == "url":
                ok = macos_platform.open_target(resolved)
            elif kind == "app":
                ok = macos_platform.open_app(resolved)
            else:
                ok = macos_platform.open_target(resolved)
        except Exception as exc:
            return {"ok": False, "error_code": "E_OPEN_FAILED",
                    "error": f"发起打开请求失败（{type(exc).__name__}）。",
                    "side_effect_committed": False, "safe_to_fallback": False, "layer": "native_api"}
        # 在限定时间内观察新窗口出现（与 Windows 分支一致），用于 verifier 复核。
        hwnd = None
        deadline = time.monotonic() + max(0.0, min(wait_ms, 30000)) / 1000.0
        while ok and hwnd is None and time.monotonic() < deadline:
            ctx.check()
            for w in _top_windows():
                h = int(w.get("hwnd") or 0)
                if not (h and h not in before_hwnds and str(w.get("title") or "").strip()):
                    continue
                # 只把属于被打开应用的新窗口算作成功证据（R5-7）。
                if expected_owners is not None:
                    owner = str(w.get("process") or "").strip().lower()
                    if owner not in expected_owners:
                        continue
                elif kind == "app":
                    continue
                hwnd = h
                break
            if hwnd is None:
                time.sleep(0.05)
        pid = _pid_of(hwnd) if hwnd else None
        alive = bool(hwnd and _mac_pid_alive(int(pid or 0))) if pid else False
        if not alive:
            # Fall back to process check for the target app if possible.
            alive = False
        verified = bool(ok and hwnd)
        if not verified and ok:
            # Request was accepted but no new window observed: not verified.
            verified = False
        env = {'ok': bool(ok),
               'data': {'target': target, 'pid': pid, 'window_hwnd': hwnd,
                        'process_alive': bool(alive), 'opened_request_sent': bool(ok)},
               'verified': verified,
               'side_effect_committed': bool(ok), 'layer': 'native_api'}
        if not verified:
            env["error"] = "已发出打开请求，未确认窗口出现" if ok else "发起打开请求失败"
        return env
    try:
        _check_target_safe(target)
    except ToolError as exc:
        return {"ok": False, "error_code": exc.code, "error": exc.message,
                "side_effect_committed": False, "safe_to_fallback": False, "layer": "native_api"}

    low = target.lower()
    before_hwnds = {w["hwnd"] for w in _top_windows()}
    wait_ms = int(args.get("wait_window_ms", 4000))
    launched = False
    try:
        if low.startswith(("http://", "https://")):
            actions.validate_action({"action": "open_url", "url": target}, ctx.cfg)
            ctx.check()
            pid, hwnd, alive = _shell_open(target, wait_ms, before_hwnds)
            launched = True
        else:
            base = os.path.basename(target.lower())
            app_key = None
            for k, exe in actions.OPEN_APPS.items():
                if target.lower() == k or base == exe.lower() and target.lower() == exe.lower():
                    app_key = k
                    break
            if app_key is not None:
                actions.validate_action({"action": "open", "app": app_key}, ctx.cfg)
                ctx.check()
                pid, hwnd, alive = _shell_open(str(actions.OPEN_APPS[app_key]), wait_ms, before_hwnds)
                launched = True
            else:
                full = os.path.abspath(target)
                if not os.path.exists(full):
                    return {"ok": False, "error_code": "E_OPEN_NOT_FOUND", "error": "本地文件或目录不存在，且不是白名单应用。",
                            "side_effect_committed": False, "safe_to_fallback": False, "layer": "native_api"}
                ctx.check()
                os.startfile(full)
                launched = True
                pid, hwnd = None, None
                deadline = time.monotonic() + min(max(0, wait_ms), int(ctx.remaining(4.0) * 1000)) / 1000.0
                while time.monotonic() < deadline and not ctx.cancelled():
                    for w in _top_windows():
                        h = w["hwnd"]
                        if h not in before_hwnds and _u32.IsWindowVisible(h) and w["title"].strip():
                            hwnd = int(h)
                            break
                    if hwnd is not None:
                        break
                    time.sleep(0.1)
                alive = bool(hwnd and _u32.IsWindow(hwnd))
                if hwnd and pid is None:
                    pid = _pid_of(hwnd)
    except ToolError as exc:
        return {"ok": False, "error_code": exc.code, "error": exc.message,
                "side_effect_committed": bool(launched), "safe_to_fallback": False, "layer": "native_api"}
    except actions.ActionPlanError as exc:
        return {"ok": False, "error_code": "E_OPEN_POLICY", "error": str(exc)[:200],
                "side_effect_committed": bool(launched), "safe_to_fallback": False, "layer": "native_api"}
    except Exception as exc:
        return {"ok": False, "error_code": "E_OPEN_FAILED", "error": f"发起打开请求失败（{type(exc).__name__}）。",
                "side_effect_committed": bool(launched), "safe_to_fallback": False, "layer": "native_api"}

    verified = hwnd is not None
    msg = "已确认新窗口出现" if verified else "已发出打开请求，未确认窗口出现"
    env = {"ok": True, "data": {"target": target, "pid": pid, "window_hwnd": hwnd,
                               "process_alive": bool(alive), "opened_request_sent": True},
           "verified": verified, "side_effect_committed": True, "layer": "native_api"}
    if not verified:
        env["error"] = msg
    return env


# --------------------------------------------------------------------------- specs

_RECT_SCHEMA = {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer"}}


def get_tool_specs() -> list[ToolSpec]:
    specs: list[ToolSpec] = []

    specs.append(ToolSpec(
        name="window_list",
        description="只读枚举外部非自身顶层窗口，返回标题、PID、进程名、位置、最小化与前台状态，不激活任何窗口。",
        parameters=_obj({"title_filter": {"type": "string", "maxLength": 200},
                         "process_name": {"type": "string", "maxLength": 200},
                         "max_results": {"type": "integer", "minimum": 1, "maximum": 200}}, required=[]),
        output_schema=_obj({
            "windows": {"type": "array", "items": _obj({
                "hwnd": {"type": "integer"}, "title": {"type": "string"}, "pid": {"type": "integer"},
                "process_name": {"type": "string"}, "rect": _RECT_SCHEMA,
                "active": {"type": "boolean"}, "minimized": {"type": "boolean"},
            })},
            "count": {"type": "integer"}, "foreground_hwnd": {"type": "integer"},
        }),
        when_to_use=("需要查找用户正在使用的外部应用窗口、按标题或进程筛选窗口时",),
        risk_level="read", risk_categories=(), timeout_sec=8.0,
        verify=_verify_window_list, recordable=False, replayable=False, parameterizable=False,
        fn=_window_list, cacheable=True, cache_ttl_sec=0.6, layers=("native_api",), idempotent=True,
    ))

    specs.append(ToolSpec(
        name="window_focus",
        description="尝试将指定外部窗口恢复并置为前台；返回真实 GetForegroundWindow 复核结果，不保证突破 Windows 前台锁。",
        parameters=_obj({"hwnd": {"type": "integer", "minimum": 1},
                         "title": {"type": "string", "maxLength": 300}}, required=[]),
        output_schema=_obj({"hwnd": {"type": "integer"}, "foreground_now": {"type": "boolean"},
                            "title": {"type": "string"}}),
        when_to_use=("用户明确要求切换到某个已知外部窗口且已给出 hwnd 或标题时",),
        risk_level="low", risk_categories=(), timeout_sec=8.0,
        verify=_verify_window_focus, recordable=False, replayable=True, parameterizable=False,
        fn=_window_focus, precondition=_focus_precondition, layers=("native_api",),
    ))

    arrange_item = _obj({"hwnd": {"type": "integer"}, "rect": _RECT_SCHEMA})
    specs.append(ToolSpec(
        name="window_arrange",
        description="把外部非最小化窗口排列到指定显示器工作区（横排/竖排/网格），不改 Z-order 或抢焦点，支持撤销原位置。",
        parameters=_obj({"layout": {"type": "string", "enum": ["horizontal", "vertical", "grid"]},
                         "hwnds": {"type": "array", "items": {"type": "integer"}, "minItems": 0, "maxItems": 16},
                         "title_filter": {"type": "string", "maxLength": 200},
                         "monitor_index": {"type": "integer", "minimum": 0}}, required=["layout"]),
        output_schema=_obj({"arranged": {"type": "array", "items": arrange_item},
                            "count": {"type": "integer"}}),
        when_to_use=("用户要求并排或平铺整理多个外部应用窗口位置时",),
        risk_level="low", risk_categories=(), timeout_sec=12.0,
        verify=_verify_window_arrange, recordable=True, replayable=True, parameterizable=False,
        fn=_window_arrange, layers=("native_api",), idempotent=True,
    ))

    mon_schema = _obj({k: ({"type": "boolean"} if k == "primary" else {"type": "integer"})
                       for k in ("index", "left", "top", "right", "bottom", "width", "height",
                                 "work_left", "work_top", "work_right", "work_bottom", "primary")})
    specs.append(ToolSpec(
        name="monitor_list",
        description="只读枚举本机所有显示器及主显示器标记，返回物理边界和可用工作区坐标。",
        parameters=_obj({}, required=[]),
        output_schema=_obj({"monitors": {"type": "array", "items": mon_schema}, "count": {"type": "integer"}}),
        when_to_use=("需要了解多显示器布局、选择窗口排列所在显示器时",),
        risk_level="read", risk_categories=(), timeout_sec=5.0,
        verify=_verify_monitor_list, recordable=False, replayable=False, parameterizable=False,
        fn=_monitor_list, layers=("native_api",), idempotent=True,
    ))

    specs.append(ToolSpec(
        name="clip_set",
        description="把文本写入 Windows Unicode 剪贴板并回读核对，同时记录恢复旧剪贴板的撤销操作。",
        parameters=_obj({"text": {"type": "string", "maxLength": 200000}}, required=["text"]),
        output_schema=_obj({"length": {"type": "integer"}, "restored_undo": {"type": "boolean"}}),
        when_to_use=("需要把一段文本放入剪贴板供用户或其他应用粘贴时",),
        risk_level="low", risk_categories=(), timeout_sec=10.0,
        verify=_verify_clip_set, recordable=True, replayable=True, parameterizable=True,
        fn=_clip_set, layers=("native_api",), param_hints={"text": "剪贴板内容"},
    ))

    specs.append(ToolSpec(
        name="clip_get",
        description="只读读取 Windows Unicode 剪贴板文本；非文本剪贴板返回 available=False 而不报错。",
        parameters=_obj({}, required=[]),
        output_schema=_obj({"text": {"type": "string"}, "length": {"type": "integer"},
                            "available": {"type": "boolean"}}),
        when_to_use=("需要读取用户当前剪贴板中的文字内容时",),
        risk_level="read", risk_categories=(), timeout_sec=8.0,
        verify=_verify_clip_get, recordable=False, replayable=False, parameterizable=False,
        fn=_clip_get, layers=("native_api",), idempotent=True,
    ))

    specs.append(ToolSpec(
        name="image_info",
        description="只读读取本地图片尺寸、色彩模式、文件大小、SHA-256 和 8x8 aHash 感知哈希，并独立重算校验。",
        parameters=_obj({"path": {"type": "string", "minLength": 1, "maxLength": 2048}}, required=["path"]),
        output_schema=_obj({
            "path": {"type": "string"}, "exists": {"type": "boolean"},
            "width": {"type": "integer"}, "height": {"type": "integer"}, "mode": {"type": "string"},
            "size_bytes": {"type": "integer"}, "sha256": {"type": "string"},
            "perceptual_hash": {"type": "string"},
        }),
        when_to_use=("需要确认图片文件信息或计算图片哈希以比较文件变化时",),
        risk_level="read", risk_categories=(), timeout_sec=10.0,
        verify=_verify_image_info, recordable=False, replayable=False, parameterizable=False,
        fn=_image_info, layers=("native_api",), idempotent=True,
    ))

    specs.append(ToolSpec(
        name="image_find_text",
        description="对本地图片或屏幕指定区域做本机 WinRT OCR，返回词级 bbox、中心点及 query 匹配，只识别不点击。",
        parameters=_obj({"path": {"type": "string", "maxLength": 2048},
                         "region": _RECT_SCHEMA, "query": {"type": "string", "maxLength": 200}}, required=[]),
        output_schema=_obj({
            "words": {"type": "array", "items": _obj({
                "text": {"type": "string"}, "bbox": _RECT_SCHEMA,
                "center": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}},
            })},
            "count": {"type": "integer"}, "found_query": {"type": "boolean"},
            "matches": {"type": "array", "items": _obj({
                "text": {"type": "string"}, "rect": _RECT_SCHEMA,
                "center": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}},
            })},
        }),
        when_to_use=("需要在截图或图片中查找文字位置供后续定位（本工具本身不点击）时",),
        risk_level="read", risk_categories=(), timeout_sec=15.0,
        verify=_verify_image_find_text, recordable=False, replayable=False, parameterizable=False,
        fn=_image_find_text, precondition=_image_find_pre, layers=("ocr",), idempotent=True,
    ))

    diff_props = {"changed_ratio": {"type": "number"}, "mean_abs_diff": {"type": "number"},
                  "changed_bbox": _RECT_SCHEMA, "image_size": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "integer"}},
                  "changed": {"type": "boolean"}}
    diff_props["changed_bbox"] = {"type": ["array", "null"], "minItems": 4, "maxItems": 4,
                                  "items": {"type": "integer"}}
    specs.append(ToolSpec(
        name="image_diff",
        description="比较两张图片文件或两组屏幕区域的灰度差异，输出平均绝对差、变化像素比例和外接框，只读不写。",
        parameters=_obj({"before_path": {"type": "string", "maxLength": 2048},
                         "after_path": {"type": "string", "maxLength": 2048},
                         "before_region": _RECT_SCHEMA, "after_region": _RECT_SCHEMA}, required=[]),
        output_schema=_obj(diff_props),
        when_to_use=("需要判断界面截图或两张图片是否发生变化及变化区域时",),
        risk_level="read", risk_categories=(), timeout_sec=15.0,
        verify=_verify_image_diff, recordable=False, replayable=False, parameterizable=False,
        fn=_image_diff, precondition=_diff_pre, layers=("native_api",), idempotent=True,
    ))

    specs.append(ToolSpec(
        name="app_open",
        description="安全打开已存在的本地文件/目录、http(s) 网址或白名单小工具（calc/notepad/charmap/explorer/mspaint）；严禁命令行与脚本宿主。",
        parameters=_obj({"target": {"type": "string", "minLength": 1, "maxLength": 2048},
                         "wait_window_ms": {"type": "integer", "minimum": 0, "maximum": 30000}}, required=["target"]),
        output_schema=_obj({
            "target": {"type": "string"}, "pid": {"type": ["integer", "null"]},
            "window_hwnd": {"type": ["integer", "null"]}, "process_alive": {"type": "boolean"},
            "opened_request_sent": {"type": "boolean"},
        }),
        when_to_use=("用户明确要求打开某个已存在文件、文件夹、网址或白名单系统小工具时",),
        risk_level="medium", risk_categories=(), timeout_sec=20.0,
        verify=_verify_app_open, recordable=True, replayable=False, parameterizable=False,
        fn=_app_open, layers=("native_api",),
    ))
    return specs
