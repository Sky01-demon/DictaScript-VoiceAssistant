"""Open a known system accessory without a shell, PATH search or user arguments.

Windows: original Win32 path (unchanged).
macOS: the same whitelist keys map to built-in application bundles, launched via
`open -a` with no shell involved.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_MAC_APPS = {
    '/System/Applications/Calculator.app',
    '/System/Applications/TextEdit.app',
    # Terminal 不在默认白名单：它是可执行任意命令的 shell 宿主
    '/System/Library/CoreServices/Finder.app',
    '/System/Applications/Preview.app',
    # charmap -> Font Book（actions.MAC_OPEN_APPS）
    '/System/Applications/Font Book.app',
}


def _resolve_mac(exe: str) -> Path:
    if exe not in _MAC_APPS:
        raise ValueError('未知的系统应用。')
    path = Path(exe)
    if not path.is_absolute() or not path.exists():
        raise OSError('无法核实系统程序。')
    return path


if sys.platform == 'darwin':

    def start(file_path: str) -> dict:
        try:
            path = _resolve_mac(str(file_path or ''))
            child = subprocess.Popen(['/usr/bin/open', '-a', str(path)], shell=False, close_fds=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {'success': True, 'pid': child.pid}
        except (ValueError, TypeError, OSError):
            return {'success': False, 'error': '无法核实或启动这个系统应用。'}

else:
    import ctypes
    from ctypes import wintypes as W

    _SYSTEM = {'calc.exe', 'notepad.exe', 'charmap.exe', 'mspaint.exe', 'explorer.exe'}

    def _resolve(exe: str) -> Path:
        if exe not in _SYSTEM:
            raise ValueError('未知的系统应用。')
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        folder = kernel.GetWindowsDirectoryW if exe == 'explorer.exe' else kernel.GetSystemDirectoryW
        folder.argtypes, folder.restype = (W.LPWSTR, W.UINT), W.UINT
        buffer = ctypes.create_unicode_buffer(512)
        if not 0 < folder(buffer, len(buffer)) < len(buffer):
            raise OSError('无法获取系统应用目录。')
        path = Path(buffer.value) / exe
        if not path.is_absolute() or not path.is_file() or path.resolve(strict=True) != path:
            raise OSError('无法核实系统程序。')
        return path

    def start(file_path: str) -> dict:
        try:
            path = _resolve(file_path)
            child = subprocess.Popen([str(path)], executable=str(path), cwd=str(path.parent), shell=False, close_fds=True)
            return {'success': True, 'pid': child.pid}
        except (ValueError, TypeError, OSError):
            return {'success': False, 'error': '无法核实或启动这个系统应用。'}
