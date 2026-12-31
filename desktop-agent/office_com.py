"""Office/WPS COM infrastructure: dedicated STA thread, DispatchEx isolation and PID-safe cleanup.

Only new instances created via DispatchEx are touched. Never attaches to a user's running
Office/WPS process and never terminates PIDs that existed before the call started.
"""
from __future__ import annotations

from concurrent.futures import Future
import ctypes
from ctypes import wintypes
import gc
import queue
import threading
import sys
import time

if sys.platform == 'win32':
    import winreg
    import pythoncom
    import win32com.client
else:
    winreg = None  # type: ignore[assignment]
    pythoncom = None  # type: ignore[assignment]
    win32com = None  # type: ignore[assignment]

SHEET_PROGIDS = ("Excel.Application", "Ket.Application")
DOC_PROGIDS = ("Word.Application", "Kwps.Application")

PROGID_EXES = {
    "Excel.Application": ("excel.exe", "wps.exe", "et.exe"),
    "Word.Application": ("winword.exe", "wps.exe"),
    "Ket.Application": ("et.exe", "wps.exe"),
    "Kwps.Application": ("wps.exe", "et.exe"),
}

ALL_OFFICE_EXES = ("excel.exe", "winword.exe", "wps.exe", "et.exe")

OFFICE_PROGID_APPS = {
    "excel": "Excel.Application",
    "word": "Word.Application",
    "wps_sheet": "Ket.Application",
    "wps_doc": "Kwps.Application",
}


class OfficeTimeoutError(TimeoutError):
    pass


# --------------------------------------------------------------------------- Win32 process helpers
if sys.platform == 'win32':
    _kernel32 = ctypes.windll.kernel32
    _user32 = ctypes.windll.user32
else:
    _kernel32 = None
    _user32 = None

TH32CS_SNAPPROCESS = 0x00000002
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_TERMINATE = 0x0001
WM_CLOSE = 0x0010


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


# Independent function prototypes immune to other modules mutating kernel32.*.argtypes.
if sys.platform == 'win32':
    _PROC32_FIRST_W = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))(
        ("Process32FirstW", _kernel32))
    _PROC32_NEXT_W = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W))(
        ("Process32NextW", _kernel32))
else:
    _PROC32_FIRST_W = None
    _PROC32_NEXT_W = None


def snapshot_process_pids(exe_names: tuple[str, ...] | list[str] | None = None) -> dict[int, str]:
    """Return {pid: exe_basename_lower} for all processes (or filtered by exe name)."""
    if sys.platform == "darwin":
        import os, subprocess
        wanted = {x.lower() for x in exe_names} if exe_names else None
        try:
            cp = subprocess.run(["/bin/ps", "-eo", "pid=,comm="], capture_output=True, text=True, timeout=5, check=False)
            out: dict[int, str] = {}
            for line in (cp.stdout or "").splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) != 2 or not parts[0].isdigit():
                    continue
                name = os.path.basename(parts[1].strip()).lower()
                if wanted is None or name in wanted:
                    out[int(parts[0])] = name
            return out
        except Exception:
            return {}
    if sys.platform != "win32":
        return {}
    wanted = {x.lower() for x in exe_names} if exe_names else None
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID_HANDLE_VALUE or not snap:
        return {}
    result: dict[int, str] = {}
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        ok = _PROC32_FIRST_W(snap, ctypes.byref(entry))
        while ok:
            name = str(entry.szExeFile).lower()
            if wanted is None or name in wanted:
                result[int(entry.th32ProcessID)] = name
            ok = _PROC32_NEXT_W(snap, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snap)
    return result


def office_process_pids(progid: str | None = None) -> set[int]:
    exes = PROGID_EXES.get(progid, ("excel.exe", "winword.exe", "et.exe", "wps.exe")) if progid else \
        ("excel.exe", "winword.exe", "et.exe", "wps.exe")
    return set(snapshot_process_pids(exes).keys())


def pid_exe_path(pid: int) -> str:
    h = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        _kernel32.CloseHandle(h)


def pid_is_alive(pid: int) -> bool:
    snap = snapshot_process_pids()
    return int(pid) in snap


def _post_wm_close_to_pid(pid: int) -> None:
    EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(hwnd, lparam):
        _, _, p = _window_pid(hwnd)
        if p == pid:
            _user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        return True

    _user32.EnumWindows(EnumWindowsProc(cb), 0)


def _window_pid(hwnd: int) -> tuple[int, int, int]:
    tid = _user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), None)
    # GetWindowThreadProcessId writes pid via pointer; use proper call below.
    pid = wintypes.DWORD(0)
    tid = _user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
    return int(tid), int(pid.value), int(hwnd)


def hwnd_to_pid(hwnd: int) -> int:
    if not hwnd:
        return 0
    _, pid, _ = _window_pid(int(hwnd))
    return int(pid)


def _looks_like_office_binary(path: str, exe_name: str) -> bool:
    if not path:
        return False
    low = path.lower()
    if exe_name.lower() not in low:
        return False
    return any(marker in low for marker in ("microsoft office", "\\office", "kingsoft", "\\wps office"))


def cleanup_new_processes(before_pids: set[int], exes: tuple[str, ...], preferred_pid: int = 0,
                          grace_sec: float = 5.0) -> list[int]:
    """Wait for our new instance PIDs to exit; only touch PIDs NOT in before_pids."""
    targets = set(exes)
    deadline = time.monotonic() + max(0.0, grace_sec)

    def candidates() -> set[int]:
        if preferred_pid and preferred_pid not in before_pids:
            # Exact window-handle PID of our own instance: never guess among shared wps.exe hosts.
            return {preferred_pid} if pid_is_alive(preferred_pid) else set()
        cur = {p for p, n in snapshot_process_pids(targets).items() if p not in before_pids}
        # wps.exe is a shared process name also used by external tools/PDF viewers; without a known
        # hwnd PID never force-terminate arbitrary new wps.exe processes.
        cur = {p for p in cur if not n_is_wps(p)}
        return cur

    def n_is_wps(pid: int) -> bool:
        return pid_exe_path(pid).lower().endswith("\\wps.exe")

    while time.monotonic() < deadline:
        if not candidates():
            return []
        time.sleep(0.2)

    remaining = sorted(candidates())
    killed: list[int] = []
    if not remaining:
        return killed
    for pid in remaining:
        _post_wm_close_to_pid(pid)
    time.sleep(1.0)
    for pid in remaining:
        if not pid_is_alive(pid) or pid in before_pids:
            continue
        path = pid_exe_path(pid)
        name = snapshot_process_pids((path.replace("/", "\\").rsplit("\\", 1)[-1],)).get(pid, "") if path else ""
        base = path.replace("/", "\\").rsplit("\\", 1)[-1] if path else ""
        if not _looks_like_office_binary(path, base):
            continue
        h = _kernel32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if h:
            try:
                if _kernel32.TerminateProcess(h, 1):
                    killed.append(int(pid))
            finally:
                _kernel32.CloseHandle(h)
    if killed:
        time.sleep(0.3)
    return killed


# --------------------------------------------------------------------------- COM registration helpers
def progid_installed(progid: str) -> bool:
    if sys.platform == "darwin":
        import macos_office
        if progid in SHEET_PROGIDS:
            return progid == "Excel.Application" and macos_office.has_openpyxl()
        if progid in DOC_PROGIDS:
            return progid == "Word.Application" and macos_office.has_python_docx()
        return False
    try:
        key = winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, progid + r"\CLSID")
        winreg.CloseKey(key)
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- STA worker thread
class _StaWorker:
    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _ensure_thread(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(target=self._run, name="ds-office-sta", daemon=True)
            self._thread = t
            t.start()

    def _run(self) -> None:
        pythoncom.CoInitialize()
        try:
            while True:
                item = self._q.get()
                if item is None:
                    break
                fn, fut = item
                try:
                    result = fn()
                except BaseException as exc:
                    try:
                        if not fut.done():
                            fut.set_exception(exc)
                    except Exception:
                        pass
                else:
                    try:
                        if not fut.done():
                            fut.set_result(result)
                    except Exception:
                        pass
        finally:
            pythoncom.CoUninitialize()

    def submit(self, fn, timeout: float | None = 60.0):
        self._ensure_thread()
        fut: Future = Future()
        self._q.put((fn, fut))
        try:
            return fut.result(timeout=timeout)
        except Exception as exc:
            from concurrent.futures import TimeoutError as FutureTimeout
            if isinstance(exc, FutureTimeout):
                raise OfficeTimeoutError(f"Office STA 调用超时（{timeout}s）") from None
            raise


_WORKER: _StaWorker | None = None
_WORKER_LOCK = threading.Lock()


def get_sta_worker() -> _StaWorker:
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is None:
            _WORKER = _StaWorker()
        return _WORKER


def run_in_sta(fn, timeout: float = 60.0):
    """Run fn() on the dedicated STA thread and return only pure Python results."""
    if sys.platform != "win32":
        raise RuntimeError("Windows Office/WPS COM automation is not supported on macOS.")
    return get_sta_worker().submit(fn, timeout=timeout)


# --------------------------------------------------------------------------- App lifecycle helper
def _safe_set(obj, attr: str, value) -> None:
    try:
        setattr(obj, attr, value)
    except Exception:
        pass


def extract_own_pid(app, hwnd_candidates: list[int] | None = None) -> int:
    """Best-effort PID of our own COM instance via window handle (never guesses user PIDs)."""
    for hwnd in list(hwnd_candidates or []):
        pid = hwnd_to_pid(hwnd)
        if pid:
            return pid
    for expr in ("Hwnd",):
        try:
            pid = hwnd_to_pid(getattr(app, expr))
            if pid:
                return pid
        except Exception:
            pass
    try:
        pid = hwnd_to_pid(app.ActiveWindow.Hwnd)
        if pid:
            return pid
    except Exception:
        pass
    return 0


def run_office_session(progid: str, body_fn, *, timeout: float = 60.0):
    """Execute body_fn(app, session) on STA with isolated DispatchEx and full cleanup.

    body_fn returns pure Python data; that return value is returned directly.
    Must be called from a non-STA caller thread; internally dispatches to the STA thread.
    """
    def _sta_main():
        # Snapshot ALL office-family PIDs first so user processes of any host (wps/et/excel/winword)
        # are in before_pids and can never be treated as a newly spawned process of ours.
        before_pids = set(snapshot_process_pids(ALL_OFFICE_EXES).keys())
        exes = PROGID_EXES.get(progid, ("excel.exe", "winword.exe"))
        app = None
        session = {"wbs": [], "docs": [], "own_pid": 0, "progid": progid}
        own_pid = 0
        result = None
        try:
            app = win32com.client.DispatchEx(progid)
            _safe_set(app, "Visible", False)
            _safe_set(app, "DisplayAlerts", False)
            _safe_set(app, "AutomationSecurity", 3)
            if progid == "Excel.Application":
                _safe_set(app, "AskToUpdateLinks", False)
            # Detect actual host binary (e.g. Word.Application may be provided by WPS Writer).
            try:
                app_path = str(getattr(app, "Path", "") or "").lower()
                session["app_path"] = app_path
                if "kingsoft" in app_path and progid in ("Word.Application", "Excel.Application"):
                    exes = ("winword.exe", "wps.exe") if progid == "Word.Application" else ("excel.exe", "wps.exe", "et.exe")
            except Exception:
                pass
            result = body_fn(app, session)
            try:
                own_pid = int(session.get("own_pid") or 0) or extract_own_pid(app)
            except Exception:
                own_pid = int(session.get("own_pid") or 0)
            return result
        except Exception:
            raise
        finally:
            for wb in list(session.get("wbs") or []):
                try:
                    wb.Close(SaveChanges=False)
                except Exception:
                    try:
                        wb.Close(False)
                    except Exception:
                        pass
            for doc in list(session.get("docs") or []):
                try:
                    doc.Close(SaveChanges=False)
                except Exception:
                    try:
                        doc.Close(False)
                    except Exception:
                        pass
            session["wbs"] = []
            session["docs"] = []
            if app is not None and not own_pid:
                try:
                    own_pid = extract_own_pid(app)
                except Exception:
                    pass
            if app is not None:
                try:
                    app.Quit()
                except Exception:
                    pass
            app = None
            gc.collect()
            cleanup_new_processes(before_pids, exes, preferred_pid=own_pid, grace_sec=5.0)

    return run_in_sta(_sta_main, timeout=timeout)
