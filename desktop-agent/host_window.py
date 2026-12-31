"""One native voice bar per sidecar. No desktop access on import.

Only the Rust IPC adapter, never a JS method or an action, calls bind(). The
parent is NOT trusted by default: CLI and pywebview have unrelated parents.
"""
from __future__ import annotations

import ctypes as C
import os
import sys
import threading
from ctypes import wintypes as W
from dataclasses import dataclass
from functools import lru_cache


_IS_WINDOWS = sys.platform == 'win32'
_CLASS = 'DictaScript.Main'  # fixed by the Rust main window builder
_LOCK = threading.Lock()


@dataclass(frozen=True)
class _Identity:
    hwnd: int
    pid: int
    tid: int
    marker: str


_bound: _Identity | None = None


@lru_cache(maxsize=1)
def _native():
    if not _IS_WINDOWS:
        raise OSError('host_window 原生宿主绑定仅支持 Windows')
    u = C.WinDLL('user32', use_last_error=True)
    for fn, result, args in (
        (u.IsWindow, W.BOOL, (W.HWND,)),
        (u.WindowFromPhysicalPoint, W.HWND, (W.POINT,)),
        (u.GetForegroundWindow, W.HWND, ()),
        (u.GetAncestor, W.HWND, (W.HWND, W.UINT)),
        (u.GetWindow, W.HWND, (W.HWND, W.UINT)),
        (u.GetWindowThreadProcessId, W.DWORD, (W.HWND, C.POINTER(W.DWORD))),
        (u.GetClassNameW, C.c_int, (W.HWND, W.LPWSTR, C.c_int)),
        (u.SetPropW, W.BOOL, (W.HWND, W.LPCWSTR, W.HANDLE)),
        (u.GetPropW, W.HANDLE, (W.HWND, W.LPCWSTR)),
        (u.RemovePropW, W.HANDLE, (W.HWND, W.LPCWSTR)),
    ):
        fn.argtypes, fn.restype = args, result
    return u


def _parent_thread(hwnd: int, parent: int) -> int:
    u = _native()
    pid = W.DWORD()
    name = C.create_unicode_buffer(256)
    tid = u.GetWindowThreadProcessId(hwnd, C.byref(pid))
    if (not tid or pid.value != parent or not u.IsWindow(hwnd)
            or u.GetAncestor(hwnd, 2) != hwnd or u.GetWindow(hwnd, 4)  # GA_ROOT, GW_OWNER
            or not u.GetClassNameW(hwnd, name, len(name)) or name.value != _CLASS):
        return 0
    return int(tid)


def _valid(bar: _Identity) -> bool:
    try:
        # A new HWND on the same thread, even with the same recycled numeric
        # value and window class, does not inherit the old window's property.
        return (bool(bar.marker) and _parent_thread(bar.hwnd, bar.pid) == bar.tid
                and _native().GetPropW(bar.hwnd, bar.marker) == os.getpid())
    except OSError:
        return False


def bind(api, hwnd: int) -> None:
    """Pin a real, unowned top-level Tauri HWND. Never rebind on window loss."""
    global _bound
    if not _IS_WINDOWS:
        # macOS/其他平台没有 Win32 宿主窗口；不建立绑定，仅保留 hwnd 提示。
        return
    # USER handles are 32-bit even on Win64. Reject bool, pseudo-handles,
    # broadcast and values that would alias a real HWND after truncation.
    if type(hwnd) is not int or not 1 < hwnd < 0xFFFFFFFD or hwnd == 0xFFFF:
        raise ValueError('Invalid native window handle')
    with _LOCK:
        if _bound is not None:
            if hwnd != _bound.hwnd or api.window is not _bound or not _valid(_bound):
                raise RuntimeError('The native window is already bound')
            return
        parent = os.getppid()
        if parent <= 1 or parent == os.getpid() or not (tid := _parent_thread(hwnd, parent)):
            raise ValueError('Not the parent host window')
        bar = _Identity(hwnd, parent, tid, 'DictaScript.Sidecar.' + os.urandom(16).hex())
        u = _native()
        if not u.SetPropW(hwnd, bar.marker, os.getpid()):
            raise RuntimeError('Cannot mark the native window')
        if not _valid(bar) or os.getppid() != parent:
            u.RemovePropW(hwnd, bar.marker)
            raise RuntimeError('Native window changed during binding')
        # Keep webui's existing "has a GUI" safety checks enabled. The native
        # host is a token, not a pywebview Window or a general HWND setter.
        api.window = _bound = bar
        api.hwnd = hwnd


def bound() -> bool:
    """Stays true after destruction: no title lookup or fallback to another GUI."""
    return _bound is not None


def resolve() -> int | None:
    bar = _bound
    return bar.hwnd if bar and _valid(bar) else None


def release() -> None:
    """Retire the binding without allowing later trust in a replacement HWND."""
    global _bound
    with _LOCK:
        bar = _bound
        if bar and bar.marker:
            # Retire in Python too, even if USER32 cannot remove the property.
            _bound = _Identity(bar.hwnd, bar.pid, bar.tid, '')
            if _valid(bar):
                _native().RemovePropW(bar.hwnd, bar.marker)


def is_self(pid: int, hwnd: int = 0) -> bool:
    """Deny targeting both processes, even if the bar has just disappeared."""
    bar = _bound
    return pid == os.getpid() or (bar is not None and (pid == bar.pid or hwnd == bar.hwnd))


def external(window: dict, live_pid=None) -> bool:
    """Reject missing identities; recheck the live PID before targeting a row."""
    hwnd, pid = window.get('hwnd'), window.get('pid')
    return (type(hwnd) is int and 1 < hwnd < 0xFFFFFFFD and hwnd != 0xFFFF
            and type(pid) is int and pid > 0 and not is_self(pid, hwnd)
            and (live_pid is None or live_pid(hwnd) == pid))


def require_external_input(point=None) -> None:
    """Final negative guard only. Never redirect input or acquire focus."""
    if not bound():
        return
    if not resolve():
        raise RuntimeError('无法核实助手窗口，已停止输入。')
    u = _native()
    hit = u.GetForegroundWindow() if point is None else u.WindowFromPhysicalPoint(W.POINT(*point))
    # A WebView child can have a different PID than its top-level host.
    root = u.GetAncestor(hit, 2) if hit else None
    for hwnd in (root, hit):
        pid = W.DWORD()
        if (not hwnd or not u.GetWindowThreadProcessId(hwnd, C.byref(pid))
                or not pid.value or is_self(pid.value, hwnd)):
            raise RuntimeError('输入位置属于助手或无法核实，未执行操作。')


def is_bar(hwnd: int, pid: int) -> bool:
    """Stricter than exclusion: only the actual bar may delegate to another app."""
    bar = _bound
    if bar is None:
        return pid == os.getpid()
    return hwnd == bar.hwnd and pid == bar.pid and _valid(bar)


class _OpenFileName(C.Structure):
    _fields_ = [
        ('lStructSize', W.DWORD), ('hwndOwner', W.HWND), ('hInstance', W.HINSTANCE),
        ('lpstrFilter', W.LPCWSTR), ('lpstrCustomFilter', W.LPWSTR), ('nMaxCustFilter', W.DWORD),
        ('nFilterIndex', W.DWORD), ('lpstrFile', C.POINTER(W.WCHAR)), ('nMaxFile', W.DWORD),
        ('lpstrFileTitle', W.LPWSTR), ('nMaxFileTitle', W.DWORD), ('lpstrInitialDir', W.LPCWSTR),
        ('lpstrTitle', W.LPCWSTR), ('Flags', W.DWORD), ('nFileOffset', W.WORD),
        ('nFileExtension', W.WORD), ('lpstrDefExt', W.LPCWSTR), ('lCustData', W.LPARAM),
        ('lpfnHook', C.c_void_p), ('lpTemplateName', W.LPCWSTR), ('pvReserved', C.c_void_p),
        ('dwReserved', W.DWORD), ('FlagsEx', W.DWORD),
    ]


def pick_wav() -> str | None:
    """Only the native dialog supplies a filename. No path from IPC."""
    if not _IS_WINDOWS:
        import subprocess
        script = 'POSIX path of (choose file with prompt "选择 WAV 音频")'
        proc = subprocess.run(['/usr/bin/osascript', '-e', script], capture_output=True, text=True, timeout=300)
        if proc.returncode != 0:
            return None
        out = (proc.stdout or '').strip()
        return out or None
    owner = resolve()
    if not owner:
        raise RuntimeError('Voice window unavailable')
    dialog = C.WinDLL('comdlg32', use_last_error=True)
    dialog.GetOpenFileNameW.argtypes = [C.POINTER(_OpenFileName)]
    dialog.GetOpenFileNameW.restype = W.BOOL
    dialog.CommDlgExtendedError.argtypes = []
    dialog.CommDlgExtendedError.restype = W.DWORD
    buf = C.create_unicode_buffer(32768)
    # EXPLORER | FILEMUSTEXIST | PATHMUSTEXIST | NOCHANGEDIR | HIDEREADONLY
    # | DONTADDTORECENT. The buffer has no preselected path and no multiselect.
    opts = _OpenFileName(lStructSize=C.sizeof(_OpenFileName), hwndOwner=owner,
                         lpstrFilter='WAV 音频 (*.wav)\0*.wav\0\0', nFilterIndex=1,
                         lpstrTitle='选择 WAV 音频', lpstrDefExt='wav', lpstrFile=buf,
                         nMaxFile=len(buf), Flags=0x80000 | 0x1000 | 0x800 | 0x8 | 0x4 | 0x02000000)
    if not dialog.GetOpenFileNameW(C.byref(opts)):
        if dialog.CommDlgExtendedError():
            raise OSError('File dialog unavailable')
        return None
    if resolve() != owner:
        raise RuntimeError('Voice window changed')
    return buf.value
