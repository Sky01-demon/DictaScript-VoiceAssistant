"""Run offline checks in a temporary Windows profile, never the user's personal profile."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]


def _baseline_pids() -> set[int]:
    """Snapshot current PIDs via Toolhelp (stdlib only, no external tools)."""
    pids: set[int] = set()
    if os.name != "nt":
        return {os.getpid()}

    class _ENTRY(ctypes.Structure):
        _fields_ = [
            ("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wt.DWORD),
            ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
            ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD),
            ("szExeFile", wt.WCHAR * 260),
        ]

    k32 = ctypes.windll.kernel32
    first = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, ctypes.POINTER(_ENTRY))(("Process32FirstW", k32))
    nxt = ctypes.WINFUNCTYPE(wt.BOOL, wt.HANDLE, ctypes.POINTER(_ENTRY))(("Process32NextW", k32))
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == wt.HANDLE(-1).value:
        return {os.getpid()}
    try:
        e = _ENTRY()
        e.dwSize = ctypes.sizeof(_ENTRY)
        ok = first(snap, ctypes.byref(e))
        while ok:
            pids.add(int(e.th32ProcessID))
            ok = nxt(snap, ctypes.byref(e))
    finally:
        k32.CloseHandle(snap)
    return pids


def _terminate_owned_profile_processes(folder: Path, baseline_pids: set[int]) -> list[int]:
    """Terminate ONLY new processes whose command line references our unique dsqa-* temp dir.

    Never touches pre-existing user Office/browser processes (they are both in baseline_pids
    and their command lines do not reference our random temp directory).
    """
    killed: list[int] = []
    marker = str(folder).lower()
    ps = (
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -ne $null } | "
        "ForEach-Object { \"$($_.ProcessId)`t$($_.CommandLine)\" }"
    )
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                             capture_output=True, encoding="utf-8", errors="replace", timeout=15).stdout
    except Exception:
        return []
    if not out:
        return []
    for line in out.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        try:
            pid = int(parts[0].strip())
        except ValueError:
            continue
        cmd = parts[1].lower()
        if pid in baseline_pids or pid == os.getpid() or marker not in cmd:
            continue
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
            killed.append(pid)
        except Exception:
            pass
    return killed


def _cleanup_temp_profile(folder: Path, baseline_pids: set[int], log_path: Path) -> str:
    last_err = ""
    for attempt in range(15):
        try:
            shutil.rmtree(folder)
            return "cleaned"
        except OSError as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt == 3 or attempt == 8:
                _terminate_owned_profile_processes(folder, baseline_pids)
            time.sleep(0.5)
    with log_path.open("a", encoding="utf-8") as out:
        print(f"[qa-cleanup] warning: could not fully remove {folder}: {last_err}", file=out)
    return f"cleanup_failed: {last_err}"


def main():
    name, tool, *args = sys.argv[1:]
    if not re.fullmatch('[a-zA-Z0-9-]+', name):
        raise SystemExit('use a short test name')
    programs = {'venv': sys.executable, 'node': shutil.which('node')}
    if not programs.get(tool):
        raise SystemExit('choose venv or node')
    evidence = Path(os.environ.get('DICTASCRIPT_QA_DIR', ROOT / '.qa')).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    log = evidence / (name + '.log')
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(('DICTASCRIPT_', 'DESKTOP_AGENT_', 'FREE_RPA_', 'RPA_', 'PYTHONPATH'))
           and not k.upper().endswith(('APIKEY', 'API_KEY', 'ACCESS_TOKEN', 'SECRET_KEY'))}
    env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf8', PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1')
    local = Path(env['LOCALAPPDATA'])
    env.setdefault('CHROME_PATH', str(local / 'Google/Chrome/Application/chrome.exe'))
    env.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(local / 'ms-playwright'))

    baseline = _baseline_pids()
    tmp = Path(tempfile.mkdtemp(prefix='dsqa-', dir=local / 'Temp'))
    proc_return = 1
    start = time.monotonic()
    try:
        folder = tmp
        for key, sub in {'APPDATA': 'AppData/Roaming', 'LOCALAPPDATA': 'AppData/Local', 'USERPROFILE': '.', 'TEMP': 'AppData/Local/Temp',
                         'TMP': 'AppData/Local/Temp', 'DICTASCRIPT_DATA': 'data'}.items():
            (folder / sub).mkdir(parents=True, exist_ok=True)
            env[key] = str(folder / sub)
        env.update(DICTASCRIPT_CONFIG=str(folder / 'settings.json'), DICTASCRIPT_NO_HOTKEY='1',
                   DICTASCRIPT_SENSEVOICE_DIR=str(ROOT / 'models/sensevoice-int8'))
        with log.open('w', encoding='utf8') as out:
            proc = subprocess.run([programs[tool], *args], cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
            proc_return = proc.returncode
            print('\nEXIT=', proc.returncode, 'seconds=', round(time.monotonic() - start, 2), file=out)
            out.flush()
            os.fsync(out.fileno())
    finally:
        _cleanup_temp_profile(tmp, baseline, log)
    print(name, 'EXIT=', proc_return, 'evidence:', log)
    return proc_return


if __name__ == '__main__':
    raise SystemExit(main())
