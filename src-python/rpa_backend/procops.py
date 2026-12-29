"""Open a known Windows accessory without a shell, PATH search or user arguments."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as W
import os
from pathlib import Path
import subprocess


_SYSTEM = {'calc.exe','notepad.exe','charmap.exe','mspaint.exe','explorer.exe'}


def _resolve(exe: str) -> Path:
    if exe not in _SYSTEM:
        raise ValueError('未知的系统应用。')
    kernel = ctypes.WinDLL('kernel32',use_last_error=True)
    folder = kernel.GetWindowsDirectoryW if exe=='explorer.exe' else kernel.GetSystemDirectoryW
    folder.argtypes,folder.restype = (W.LPWSTR,W.UINT),W.UINT
    buffer=ctypes.create_unicode_buffer(512)
    if not 0 < folder(buffer,len(buffer)) < len(buffer):
        raise OSError('无法获取系统应用目录。')
    path=Path(buffer.value)/exe
    if not path.is_absolute() or not path.is_file() or path.resolve(strict=True)!=path:
        raise OSError('无法核实系统程序。')
    return path


def start(file_path: str) -> dict:
    try:
        path=_resolve(file_path)
        child=subprocess.Popen([str(path)],executable=str(path),cwd=str(path.parent),shell=False,close_fds=True)
        return {'success':True,'pid':child.pid}
    except (ValueError,TypeError,OSError):
        return {'success':False,'error':'无法核实或启动这个系统应用。'}
