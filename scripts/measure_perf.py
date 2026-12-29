"""Phase 5 repeatable A/B performance benchmark for the packaged native build.

Covers, with the exact same tasks and sampling method for every variant:
  cli   --show-config, --json 等待 200 毫秒, --self-check --json
        (reuses scripts/measure_native.py so the metric definitions are identical)
  asr   real Chinese speech WAVs transcribed by packaged `engine.exe --cli --dry-run --wav`
        (cold process + model load per run; records exact transcript for quality parity)
  ipc   real headless Rust `probe.exe <engine.exe>` runs
  gui   serial real-window DictaScript.exe runs under a disposable isolated profile:
        - window visible (Win32 IsWindowVisible + class DictaScript.Main)
        - WebView2 DOM in UIA (statusText/cmdInput/etc. present)
        - engine ready applied in UI (statusText leaves static HTML placeholder)
        - panel interactive (#app inert=false -> UIA IsEnabled True)
        - first task (`等待 200 毫秒`): feedback + status done + result card visible
        - second warm task in the same process (`second_*`)
        - process-tree / engine / WebView2 memory, threads, handles and idle CPU
          measured at fixed offsets after ready (t_ready+8s settle, 8..11s CPU window)
        - graceful shutdown time via WM_CLOSE, then a warm-profile restart
          (same settings.json on disk) measuring `warm_*` milestones.

Safety / fairness rules:
  * Variants are interleaved round by round and the order alternates each round.
  * GUI runs are strictly serial (one assistant window at a time per machine mutex).
  * Every launch gets an allowlisted environment; fresh profile for cold rounds,
    the same isolated profile for warm-restart rounds. OS page cache is never flushed.
  * Never terminates or touches a PID that existed before this script started.
  * Writes JSON only inside `.qa/`; never includes credentials or child free text.

Example (interleaved A/B):
  .venv/Scripts/python.exe -B scripts/measure_perf.py ^
    --variant base=D:/DictaScript/dist/DictaScript-Native-agent4b ^
    --variant opt=D:/DictaScript/dist/DictaScript-Native ^
    --probe base=C:/DictaScript-QA/phase5-baseline-bin/probe.exe ^
    --probe opt=C:/DictaScript-QA/rust-v1/target/release/probe.exe ^
    --rounds 6 --out .qa/phase5-ab.json
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
QA = ROOT / '.qa'
sys.path.insert(0, str(ROOT / 'scripts'))
import measure_native as mn  # noqa: E402

INITIAL_STATUS = '点「说话」开始，或输入指令'
MIB = 1024 * 1024

kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
u32 = ctypes.WinDLL('user32', use_last_error=True)

TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPTHREAD = 0x00000004
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
        ('th32ProcessID', wintypes.DWORD), ('th32DefaultHeapID', ctypes.c_size_t),
        ('th32ModuleID', wintypes.DWORD), ('cntThreads', wintypes.DWORD),
        ('th32ParentProcessID', wintypes.DWORD), ('pcPriClassBase', ctypes.c_long),
        ('dwFlags', wintypes.DWORD), ('szExeFile', wintypes.WCHAR * 260),
    ]


class THREADENTRY32(ctypes.Structure):
    _fields_ = [
        ('dwSize', wintypes.DWORD), ('cntUsage', wintypes.DWORD),
        ('th32ThreadID', wintypes.DWORD), ('th32OwnerProcessID', wintypes.DWORD),
        ('tpBasePri', ctypes.c_long), ('tpDeltaPri', ctypes.c_long), ('dwFlags', wintypes.DWORD),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [('dwLowDateTime', wintypes.DWORD), ('dwHighDateTime', wintypes.DWORD)]


kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(THREADENTRY32)]
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE, ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME), ctypes.POINTER(FILETIME)]
kernel32.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, ctypes.c_size_t, ctypes.c_ssize_t]
u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t), ctypes.c_ssize_t]
u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
u32.IsWindowVisible.argtypes = [wintypes.HWND]
u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]

_psapi_query = ctypes.WinDLL('psapi').GetProcessMemoryInfo
_psapi_query.argtypes = [wintypes.HANDLE, ctypes.POINTER(mn.ProcessMemoryCounters), wintypes.DWORD]
_psapi_query.restype = wintypes.BOOL


def _pmc_bytes(h: int) -> tuple[int, int]:
    c = mn.ProcessMemoryCounters()
    c.cb = ctypes.sizeof(c)
    if _psapi_query(wintypes.HANDLE(h), ctypes.byref(c), c.cb):
        return int(c.WorkingSetSize), int(c.PagefileUsage)
    return 0, 0


def snapshot_processes() -> dict[int, dict]:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    out: dict[int, dict] = {}
    if not snap or snap == INVALID_HANDLE_VALUE:
        return out
    try:
        e = PROCESSENTRY32W()
        e.dwSize = ctypes.sizeof(e)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(e))
        while ok:
            out[int(e.th32ProcessID)] = {
                'pid': int(e.th32ProcessID),
                'ppid': int(e.th32ParentProcessID),
                'name': str(e.szExeFile),
            }
            ok = kernel32.Process32NextW(snap, ctypes.byref(e))
    finally:
        kernel32.CloseHandle(snap)
    return out


def thread_counts() -> dict[int, int]:
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    counts: dict[int, int] = {}
    if not snap or snap == INVALID_HANDLE_VALUE:
        return counts
    try:
        e = THREADENTRY32()
        e.dwSize = ctypes.sizeof(e)
        ok = kernel32.Thread32First(snap, ctypes.byref(e))
        while ok:
            pid = int(e.th32OwnerProcessID)
            counts[pid] = counts.get(pid, 0) + 1
            ok = kernel32.Thread32Next(snap, ctypes.byref(e))
    finally:
        kernel32.CloseHandle(snap)
    return counts


def process_stats(pids: set[int]) -> dict:
    ws = private = cpu_100ns = handles = threads = 0
    tc = thread_counts()
    for pid in pids:
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            continue
        try:
            w, pv = _pmc_bytes(h)
            ws += w
            private += pv
            kt, ut, st, wt = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            if kernel32.GetProcessTimes(h, ctypes.byref(kt), ctypes.byref(ut), ctypes.byref(st), ctypes.byref(wt)):
                cpu_100ns += ((kt.dwHighDateTime << 32) | kt.dwLowDateTime) + ((ut.dwHighDateTime << 32) | ut.dwLowDateTime)
            hc = wintypes.DWORD(0)
            if kernel32.GetProcessHandleCount(h, ctypes.byref(hc)):
                handles += int(hc.value)
        finally:
            kernel32.CloseHandle(h)
        threads += tc.get(pid, 0)
    return {
        'ws_mb': round(ws / MIB, 3),
        'private_mb': round(private / MIB, 3),
        'cpu_s': round(cpu_100ns / 1e7, 6),
        'handles': handles,
        'threads': threads,
    }


def descendant_pids(root_pid: int, procs: dict[int, dict] | None = None) -> set[int]:
    procs = procs or snapshot_processes()
    by_parent: dict[int, list[int]] = {}
    for pid, info in procs.items():
        by_parent.setdefault(info['ppid'], []).append(pid)
    out = {root_pid}
    stack = [root_pid]
    while stack:
        cur = stack.pop()
        for child in by_parent.get(cur, ()):
            if child not in out and child in procs:
                out.add(child)
                stack.append(child)
    return out


def visible_hwnd_for_pid(pid: int) -> int:
    found: list[int] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t)
    def _cb(hwnd, lp):
        p = wintypes.DWORD(0)
        u32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if int(p.value) == pid and u32.IsWindowVisible(hwnd):
            buf = ctypes.create_unicode_buffer(128)
            u32.GetClassNameW(hwnd, buf, 128)
            if buf.value == 'DictaScript.Main':
                found.append(int(hwnd))
                return False
        return True

    u32.EnumWindows(_cb, 0)
    return found[0] if found else 0


def percentile(values: list[float], q: float) -> float:
    vals = sorted(float(v) for v in values)
    if not vals:
        return 0.0
    pos = (len(vals) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return round(vals[lo], 4)
    return round(vals[lo] + (vals[hi] - vals[lo]) * (pos - lo), 4)


def summarize(samples: list[dict]) -> dict:
    if not samples:
        return {}
    keys = [k for k, v in samples[0].items() if isinstance(v, (int, float)) and type(v) is not bool and k != 'round']
    out = {}
    for k in keys:
        vals = [s[k] for s in samples if k in s]
        out[k] = {'median': round(statistics.median(vals), 4), 'p95': percentile(vals, 0.95),
                  'min': min(vals), 'max': max(vals), 'n': len(vals)}
    return out


def isolated_gui_env(work: Path, cfg: dict) -> dict[str, str]:
    env = {key: os.environ[key] for key in (
        'SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'PATHEXT', 'PROGRAMFILES',
        'PROGRAMFILES(X86)', 'PROGRAMW6432', 'PROGRAMDATA', 'NUMBER_OF_PROCESSORS',
        'PROCESSOR_ARCHITECTURE',
    ) if key in os.environ}
    win = Path(env['SystemRoot'])
    for key, folder in {'USERPROFILE': 'home', 'HOME': 'home', 'APPDATA': 'roaming',
                        'LOCALAPPDATA': 'local', 'TEMP': 'tmp', 'TMP': 'tmp', 'TMPDIR': 'tmp'}.items():
        (work / folder).mkdir(parents=True, exist_ok=True)
        env[key] = str(work / folder)
    env.update(PATH=os.pathsep.join(map(str, (win / 'System32', win))),
               PYTHONUTF8='1', PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1',
               DICTASCRIPT_NO_HOTKEY='1', TAURI_RUNTIME_DEBUG='0')
    # Native GUI uses DICTASCRIPT_CONFIG / DICTASCRIPT_DATA overrides (same as Phase 4 GUI verifier).
    cfg_path = work / 'settings.json'
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
    env['DICTASCRIPT_CONFIG'] = str(cfg_path)
    env['DICTASCRIPT_DATA'] = str(work / 'data')
    return env


def default_gui_cfg() -> dict:
    # Offline local loopback model URL (port 9 is closed) so zero network is needed;
    # voice enabled with SenseVoice route so real ASR background warmup runs as in production.
    return {
        'network': {'mode': 'intranet'},
        'model': {'route': 'local', 'provider': 'ollama', 'base_url': 'http://127.0.0.1:9',
                  'model': 'offline-perf-bench', 'api_key': '', 'timeout_sec': 3,
                  'cloud': {'base_url': '', 'model': '', 'api_key': ''}},
        'voice': {'enabled': True, 'route': 'sensevoice', 'llm_correction': False,
                  'tts_enabled': False, 'endpoint_adaptive': True},
        'agent_core': {'enabled': True},
        'ui': {'theme': 'dark', 'answer_font_size': 14},
        'safety': {'allowed_actions': ['wait']},
        'double_esc': False,
        'stop_hotkey': 'disabled',
    }


def webview_cmdline_pids(work: Path) -> set[int]:
    marker = str(work).lower()
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='msedgewebview2.exe'\" | "
          "Where-Object { $_.CommandLine -and $_.CommandLine.ToLower().Contains('" + marker.replace("'", "''") + "') } | "
          "ForEach-Object { $_.ProcessId }")
    try:
        r = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', ps],
                           capture_output=True, text=True, timeout=30)
    except Exception:
        return set()
    return {int(t) for t in r.stdout.split() if t.strip().isdigit()}


def run_one_gui_session(dist: Path, work: Path, cfg: dict, protected_pids: set[int], warm: bool) -> dict:
    import pythoncom
    import uiautomation as auto
    import uiautomation.uiautomation as uiam
    pythoncom.CoInitialize()

    # Raw COM IUIAutomation calls (FindFirst/FindAll execute inside the WebView2
    # process in one cross-process call; avoids thousands of per-node Python UIA walks).
    uia_client = uiam._AutomationClient.instance()
    uia = uia_client.IUIAutomation
    uia_core = uia_client.UIAutomationCore
    aid_prop = auto.PropertyId.AutomationIdProperty
    scope_desc = 4  # TreeScope_Descendants (UIAutomationCore.h)
    scope_child = 2  # TreeScope_Children (UIAutomationCore.h)
    true_cond = uia.CreateTrueCondition()
    wanted_ids = ('statusText', 'cmdInput', 'sendBtn')
    conds = {aid: uia.CreatePropertyCondition(aid_prop, aid) for aid in (*wanted_ids, 'resultHost')}
    conds['resultHost'] = conds['resultHost']
    result_cond = uia.CreatePropertyCondition(aid_prop, 'resultHost')

    def raw_find(root_el, cond):
        try:
            el = root_el.FindFirst(scope_desc, cond)
            return el if el else None
        except Exception:
            return None

    def raw_find_card(root_el):
        # Plain <div> containers (like #resultHost) are outside FindFirst's control
        # view, so walk raw elements once (only called AFTER latency is recorded).
        walker = uia.RawViewWalker
        stack = [root_el]
        seen = 0
        while stack and seen < 4000:
            el = stack.pop()
            seen += 1
            try:
                if str(el.CurrentAutomationId or '') == 'resultHost':
                    return el
            except Exception:
                pass
            kids = []
            try:
                child = walker.GetFirstChildElement(el)
                guard = 0
                while child and guard < 64:
                    guard += 1
                    kids.append(child)
                    child = walker.GetNextSiblingElement(child)
            except Exception:
                pass
            stack.extend(reversed(kids))
        return None

    def read_status_text(st_el):
        """Return text on a valid UIA read, or None on transient COM failure.

        Never conflate a failed read with an empty status string.
        """
        for _ in range(2):
            try:
                arr = st_el.FindAll(scope_child, true_cond)
                parts = []
                if arr:
                    for i in range(arr.Length):
                        try:
                            nm = arr.GetElement(i).CurrentName
                            if nm:
                                parts.append(nm)
                        except Exception:
                            pass
                return " ".join(parts) if parts else str(st_el.CurrentName or '')
            except Exception:
                time.sleep(0.003)
        return None

    exe = dist / 'DictaScript.exe'
    env = isolated_gui_env(work, cfg)
    t_launch = time.perf_counter_ns()
    proc = subprocess.Popen([str(exe)], cwd=str(dist), env=env, stdin=subprocess.DEVNULL)
    hwnd = 0
    tracked: set[int] = {proc.pid}
    out: dict = {'warm': warm}

    def ms_now() -> float:
        return (time.perf_counter_ns() - t_launch) / 1e6

    def tree_pids() -> set[int]:
        nonlocal tracked
        procs = snapshot_processes()
        descendants = descendant_pids(proc.pid, procs) - protected_pids
        tracked |= descendants
        return tracked

    try:
        deadline = t_launch + 45_000_000_000
        while time.perf_counter_ns() < deadline:
            hwnd = visible_hwnd_for_pid(proc.pid)
            if hwnd:
                break
            time.sleep(0.005)
        if not hwnd:
            raise RuntimeError('GUI window DictaScript.Main not visible within 45s')
        out['window_visible_ms'] = round(ms_now(), 3)

        root_c = auto.ControlFromHandle(hwnd)
        root_el = root_c.Element
        t_dom_dl = time.perf_counter() + 40.0
        els: dict[str, object] = {}
        t_status_dom_ms = None
        while time.perf_counter() < t_dom_dl and len(els) < len(wanted_ids):
            for aid in wanted_ids:
                if aid not in els:
                    el = raw_find(root_el, conds[aid])
                    if el is not None:
                        els[aid] = el
                        if aid == 'statusText':
                            t_status_dom_ms = ms_now()
            if len(els) < len(wanted_ids):
                time.sleep(0.015)
        if len(els) < len(wanted_ids):
            raise RuntimeError(f'UIA controls missing: {sorted(set(wanted_ids) - set(els))}')
        out['status_dom_ms'] = round(t_status_dom_ms if t_status_dom_ms is not None else ms_now(), 3)
        out['ui_dom_ms'] = round(ms_now(), 3)

        st_el = els['statusText']
        cmd_el = els['cmdInput']

        pids_dom = tree_pids()
        procs_dom = snapshot_processes()
        eng_dom = {pid for pid in pids_dom if procs_dom.get(pid, {}).get('name', '').lower() == 'engine.exe'}
        out['engine_ws_at_dom_mb'] = process_stats(eng_dom)['ws_mb']

        t_ready_at = None
        s = ''
        while time.perf_counter() < t_dom_dl:
            s = read_status_text(st_el)
            if s and s != INITIAL_STATUS:
                t_ready_at = time.perf_counter_ns()
                break
            time.sleep(0.012)
        if t_ready_at is None:
            raise RuntimeError('engine ready status was not applied in UI')
        out['engine_ready_ms'] = round((t_ready_at - t_launch) / 1e6, 3)
        out['engine_ready_status'] = s[:80]

        while time.perf_counter() < t_dom_dl:
            try:
                s_chk = read_status_text(st_el)
                if bool(cmd_el.CurrentIsEnabled) and s_chk and s_chk != INITIAL_STATUS:
                    out['interactive_ms'] = round(ms_now(), 3)
                    break
            except Exception:
                pass
            time.sleep(0.01)
        out.setdefault('interactive_ms', out['engine_ready_ms'])

        pids_now = tree_pids()
        procs = snapshot_processes()
        eng_pids = {pid for pid in pids_now if procs.get(pid, {}).get('name', '').lower() == 'engine.exe'}
        out['engine_ws_at_ready_mb'] = process_stats(eng_pids)['ws_mb']

        if warm:
            return _close_and_finish(proc, hwnd, tracked, protected_pids, work, out)

        vp_tid = auto.PatternId.ValuePattern
        inv_tid = auto.PatternId.InvokePattern
        # Cast to typed pattern interfaces via uiautomation wrapper for comtypes methods
        # Raw typed COM patterns: uiautomation's wrapper adds time.sleep(0.5)
        # (OPERATION_WAIT_TIME) to every SetValue/Invoke call. Bypass it.
        vp_raw = els['cmdInput'].GetCurrentPattern(vp_tid).QueryInterface(uia_core.IUIAutomationValuePattern)
        inv_raw = els['sendBtn'].GetCurrentPattern(inv_tid).QueryInterface(uia_core.IUIAutomationInvokePattern)

        def submit_once():
            # UIA ValuePattern can transiently reject a call while WebView2 is
            # repainting its input (observed as a COMError on the third task).
            # Retry only the idempotent text set; time the successful attempt.
            set_ms = None
            last_exc = None
            for attempt in range(6):
                try:
                    t_set0 = time.perf_counter()
                    vp_raw.SetValue('等待 200 毫秒')
                    set_ms = (time.perf_counter() - t_set0) * 1000.0
                    break
                except Exception as exc:  # noqa: BLE001 - transient COM rejection
                    last_exc = exc
                    time.sleep(0.06 * (attempt + 1))
            if set_ms is None:
                raise last_exc
            t_set1 = time.perf_counter()
            t_click = time.perf_counter_ns()
            inv_raw.Invoke()
            t_inv = time.perf_counter()
            return set_ms, (t_inv - t_set1) * 1000.0, t_click, int(t_inv * 1e9)

        before = read_status_text(st_el)

        def await_task(t0: int, before_status: str):
            """Measure from click (t0) to first non-done busy feedback and completion.

            Observed per-turn status sequence in the real WebView2 window:
              ready/done -> '正在等待指令回执…' -> '正在执行…' -> '已完成 ...'
            Transient failed reads (None or empty) are skipped and never change state.
            Repeating the same command produces the identical '已完成 ...' text each
            turn, and the UI briefly re-renders the previous turn's state when
            `submit` ack clears local `actionWaiting` before the next get_state poll
            arrives. Any '已完成' seen <190 ms after click is therefore stale (a real
            200 ms wait turn cannot finish that fast); this is the same 190 ms floor
            that scripts/measure_native.py enforces on IPC submit_to_done_ms.
            """
            t_fb = None
            t_done = None
            done_txt = ''
            end = time.perf_counter() + 20.0
            s_now = before_status
            while time.perf_counter() < end:
                s_now = read_status_text(st_el)
                now = time.perf_counter_ns()
                if s_now:
                    if t_fb is None and s_now != before_status and not s_now.startswith('已完成'):
                        t_fb = now
                    if t_fb is not None and s_now.startswith('已完成') and (now - t0) >= 190_000_000:
                        t_done = now
                        done_txt = s_now
                        break
                time.sleep(0.008)
            return t_fb, t_done, done_txt, s_now

        set_ms, inv_ms, t_click0, t_after_inv0 = submit_once()
        out['setvalue_ms'] = round(set_ms, 3)
        out['invoke_ms'] = round(inv_ms, 3)
        fb, done, done_txt, last_s = await_task(t_click0, before or '就绪')
        if done is None or fb is None:
            raise RuntimeError(f'first task did not finish cleanly (fb={fb}, last={last_s!r})')
        out['first_feedback_ms'] = round((fb - t_click0) / 1e6, 3)
        out['first_task_done_ms'] = round((done - t_click0) / 1e6, 3)
        out['first_task_done_after_invoke_return_ms'] = round((done - t_after_inv0) / 1e6, 3)

        # Result card must actually be present and visible in UIA (never just a label).
        t_card_dl = time.perf_counter() + 4.0
        card_ok = False
        while time.perf_counter() < t_card_dl:
            card_el = raw_find_card(root_el)
            try:
                if card_el and not bool(card_el.CurrentIsOffscreen):
                    card_ok = True
                    break
            except Exception:
                pass
            time.sleep(0.05)
        out['first_result_card_visible'] = card_ok
        if not card_ok:
            raise RuntimeError('result card not visible in UIA after done status')

        set2, inv2, t_click2, _ = submit_once()
        out['second_setvalue_ms'] = round(set2, 3)
        out['second_invoke_ms'] = round(inv2, 3)
        fb2, done2, done_txt2, last2 = await_task(t_click2, done_txt)
        if done2 is None or fb2 is None:
            raise RuntimeError(f'second task did not finish cleanly (fb={fb2}, last={last2!r})')
        out['second_feedback_ms'] = round((fb2 - t_click2) / 1e6, 3)
        out['second_task_done_ms'] = round((done2 - t_click2) / 1e6, 3)

        # Fixed post-ready settle offset (t_ready + 8s) for memory and WebView2 snapshot.
        while time.perf_counter_ns() - t_ready_at < 8_000_000_000:
            time.sleep(0.05)
        pids_now = tree_pids()
        procs = snapshot_processes()
        wv_extra = webview_cmdline_pids(work) - protected_pids
        all_pids = pids_now | wv_extra
        tracked |= all_pids
        by_name = {pid: procs.get(pid, {}).get('name', '').lower() for pid in all_pids}
        for pid in wv_extra:
            if pid not in by_name:
                by_name[pid] = 'msedgewebview2.exe'
        eng_pids = {pid for pid, nm in by_name.items() if nm == 'engine.exe'}
        host_pids = {pid for pid, nm in by_name.items() if nm == 'dictascript.exe'}
        wv_pids = {pid for pid, nm in by_name.items() if nm == 'msedgewebview2.exe'}
        es = process_stats(eng_pids)
        hs = process_stats(host_pids)
        wvs = process_stats(wv_pids)
        ts = process_stats(all_pids)
        out['engine_ws_after_warm_mb'] = es['ws_mb']
        out['engine_private_after_warm_mb'] = es['private_mb']
        out['host_ws_after_warm_mb'] = hs['ws_mb']
        out['webview_ws_sum_after_warm_mb'] = wvs['ws_mb']
        out['webview_private_sum_after_warm_mb'] = wvs['private_mb']
        out['tree_ws_sum_after_warm_mb'] = ts['ws_mb']
        out['tree_private_sum_after_warm_mb'] = ts['private_mb']
        out['webview_proc_count'] = len(wv_pids)
        out['engine_threads'] = es['threads']
        out['engine_handles'] = es['handles']
        out['tree_threads'] = ts['threads']

        # Idle CPU over [t_ready+8s, t_ready+11s] (3s wall window).
        while time.perf_counter_ns() - t_ready_at < 8_000_000_000:
            time.sleep(0.05)
        cpu_t0 = time.perf_counter()
        c_eng0 = process_stats(eng_pids)['cpu_s']
        c_wv0 = process_stats(wv_pids)['cpu_s']
        c_ts0 = process_stats(all_pids)['cpu_s']
        time.sleep(3.0)
        c_eng1 = process_stats(eng_pids)['cpu_s']
        c_wv1 = process_stats(wv_pids)['cpu_s']
        c_ts1 = process_stats(all_pids)['cpu_s']
        cpu_t1 = time.perf_counter()
        win_s = cpu_t1 - cpu_t0
        out['idle_cpu_window_s'] = round(win_s, 3)
        out['engine_idle_cpu_ms_per_s'] = round((c_eng1 - c_eng0) * 1000.0 / win_s, 2)
        out['webview_idle_cpu_ms_per_s'] = round((c_wv1 - c_wv0) * 1000.0 / win_s, 2)
        out['tree_idle_cpu_ms_per_s'] = round((c_ts1 - c_ts0) * 1000.0 / win_s, 2)

        # Third warm task after warmup/settle window: pure steady-state warm latency.
        set3, inv3, t_click3, _ = submit_once()
        out['settled_invoke_ms'] = round(inv3, 3)
        fb3, done3, done_txt3, last3 = await_task(t_click3, done_txt2)
        if done3 is None or fb3 is None:
            raise RuntimeError(f'settled third task did not finish cleanly (fb={fb3}, last={last3!r})')
        out['settled_feedback_ms'] = round((fb3 - t_click3) / 1e6, 3)
        out['settled_task_done_ms'] = round((done3 - t_click3) / 1e6, 3)

        return _close_and_finish(proc, hwnd, tracked, protected_pids, work, out)
    finally:
        if proc.poll() is None:
            try:
                u32.PostMessageW(hwnd, 0x0010, 0, 0) if hwnd else None
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass


def _close_and_finish(proc, hwnd, tracked: set[int], protected_pids: set[int], work: Path, out: dict) -> dict:
    out['exit_code'] = None
    try:
        if hwnd and proc.poll() is None:
            t_close = time.perf_counter_ns()
            u32.PostMessageW(hwnd, 0x0010, 0, 0)
            proc.wait(timeout=30)
            out['shutdown_host_ms'] = round((time.perf_counter_ns() - t_close) / 1e6, 3)
        elif proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
        out['exit_code'] = proc.poll()
        t_end = time.time() + 15.0
        while time.time() < t_end:
            procs = snapshot_processes()
            alive_pkg = [p for p in tracked
                         if p not in protected_pids
                         and procs.get(p, {}).get('name', '').lower() in ('dictascript.exe', 'engine.exe', 'msedgewebview2.exe')]
            wv_alive = webview_cmdline_pids(work) - protected_pids if time.time() > t_end - 14.0 else set()
            if not alive_pkg and not wv_alive:
                break
            time.sleep(0.1)
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
    procs_now = snapshot_processes()
    out['remaining_pkg_pids'] = sorted(
        p for p in tracked
        if p not in protected_pids and procs_now.get(p, {}).get('name', '').lower() in ('dictascript.exe', 'engine.exe')
    )
    out['remaining_webview_pids'] = sorted(webview_cmdline_pids(work) - protected_pids)
    return out


def run_gui_pair(variants: dict[str, Path], rounds: int) -> dict:
    import pythoncom  # noqa: F401
    import uiautomation  # noqa: F401
    protected = set(snapshot_processes().keys())
    samples: dict[str, list[dict]] = {k: [] for k in variants}
    warm_samples: dict[str, list[dict]] = {k: [] for k in variants}
    roots: dict[str, Path] = {k: Path(tempfile.mkdtemp(prefix=f'ds-p5g-{k}-', dir=QA)) for k in variants}
    cfg = default_gui_cfg()
    try:
        for n in range(1, rounds + 1):
            order = list(variants.keys()) if n % 2 else list(reversed(list(variants.keys())))
            for name in order:
                print(f'GUI {n}/{rounds}: {name} (cold profile)', file=sys.stderr, flush=True)
                row = run_one_gui_session(variants[name], roots[name], cfg, protected, warm=False)
                row['round'] = n
                samples[name].append(row)
                # Ensure clean state before warm restart (never touch pre-existing PIDs).
                time.sleep(1.0)
                print(f'GUI {n}/{rounds}: {name} (warm profile restart)', file=sys.stderr, flush=True)
                wrow = run_one_gui_session(variants[name], roots[name], cfg, protected, warm=True)
                wrow['round'] = n
                warm_samples[name].append(wrow)
                time.sleep(1.0)
    finally:
        for r in roots.values():
            shutil.rmtree(r, ignore_errors=True)
    return {
        'cold': {k: {'samples': v, 'summary': summarize(v)} for k, v in samples.items()},
        'warm_restart': {k: {'samples': v, 'summary': summarize(v)} for k, v in warm_samples.items()},
    }


def run_asr_pair(variants: dict[str, Path], fixtures_dir: Path, rounds: int) -> dict:
    names = ['cmd_short.wav', 'cmd_mid.wav', 'cmd_long.wav', 'cmd_nums.wav']
    wavs = []
    for fn in names:
        p = fixtures_dir / fn
        if not p.is_file():
            raise RuntimeError(f'missing fixture {fn}')
        wavs.append(p)
    peak = mn.memory_reader()
    from concurrent.futures import ThreadPoolExecutor
    rows: dict[str, list[dict]] = {k: [] for k in variants}
    transcripts: dict[str, dict[str, list[str]]] = {k: {fn: [] for fn in names} for k in variants}
    with ThreadPoolExecutor(max_workers=1) as reader:
        for n in range(1, rounds + 1):
            order = list(variants.keys()) if n % 2 else list(reversed(list(variants.keys())))
            for name in order:
                for wav in wavs:
                    print(f'ASR {n}/{rounds}: {name} {wav.name}', file=sys.stderr, flush=True)
                    with tempfile.TemporaryDirectory(prefix='ds-p5asr-', dir=QA) as tmp:
                        work = Path(tmp)
                        settings = work / 'roaming/DictaScript/settings.json'
                        settings.parent.mkdir(parents=True, exist_ok=True)
                        settings.write_text(json.dumps({
                            'network': {'mode': 'intranet'},
                            # Use each build's default SenseVoice thread setting
                            # (Phase 4 default 4; Phase 5 default follows logical
                            # CPUs, clamped 1..8) so this measures default UX.
                            'voice': {'enabled': True, 'route': 'sensevoice', 'llm_correction': False,
                                      'sensevoice_use_itn': True},
                            'safety': {'allowed_actions': ['wait']},
                            'double_esc': False, 'stop_hotkey': 'disabled',
                        }), encoding='utf-8')
                        options = dict(cwd=work, env=mn.isolated_env(work), stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       creationflags=subprocess.CREATE_NO_WINDOW)
                        cmd = [str(variants[name] / 'engine/engine.exe'), '--cli', '--dry-run',
                               '--wav', str(wav), '--json']
                        data, m = mn.run_cli(cmd, options, peak, reader)
                        if data.get('ok') is not True or not isinstance(data.get('transcript'), str):
                            raise RuntimeError('ASR CLI transcription failed')
                        rows[name].append({
                            'round': n, 'fixture': wav.name,
                            'wall_ms': m['wall_ms'], 'first_stdout_ms': m['first_stdout_ms'],
                            'peak_ws_mb': round(m['peak_working_set_bytes'] / MIB, 3),
                        })
                        transcripts[name][wav.name].append(data['transcript'])
    return {
        'samples': rows,
        'by_fixture': {
            k: {
                fn: {
                    'wall_median_ms': round(statistics.median(
                        r['wall_ms'] for r in rows[k] if r['fixture'] == fn), 3),
                    'wall_p95_ms': percentile([r['wall_ms'] for r in rows[k] if r['fixture'] == fn], 0.95),
                    'peak_ws_mb_median': round(statistics.median(
                        r['peak_ws_mb'] for r in rows[k] if r['fixture'] == fn), 3),
                    'transcripts_unique': sorted(set(transcripts[k][fn])),
                    'identical_all_rounds': len(set(transcripts[k][fn])) == 1,
                }
                for fn in names
            }
            for k in variants
        },
    }


def run_cli_and_ipc(variants: dict[str, Path], probes: dict[str, Path], rounds: int) -> dict:
    peak = mn.memory_reader()
    cli_cases = tuple(mn.CASES.keys())
    cli_rows = {name: {c: [] for c in cli_cases} for name in variants}
    ipc_rows: dict[str, list[dict]] = {name: [] for name in variants}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as reader:
        for n in range(1, rounds + 1):
            order = list(variants.keys()) if n % 2 else list(reversed(list(variants.keys())))
            for case in cli_cases:
                for name in order:
                    print(f'CLI {n}/{rounds}: {case} {name}', file=sys.stderr, flush=True)
                    prog = [str(variants[name] / 'engine/engine.exe'), '--cli']
                    m = mn.measure(case, prog, peak, reader)
                    m['round'] = n
                    cli_rows[name][case].append(m)
            for name in order:
                print(f'IPC {n}/{rounds}: {name}', file=sys.stderr, flush=True)
                m = mn.measure('ipc', [str(probes[name]), str(variants[name] / 'engine/engine.exe')], peak, reader)
                m['round'] = n
                ipc_rows[name].append(m)
    cli_summary = {
        name: {c: summarize(cli_rows[name][c]) for c in cli_cases}
        for name in variants
    }
    return {
        'cli': {'samples': cli_rows, 'summary': cli_summary},
        'ipc': {name: {'samples': v, 'summary': summarize(v)} for name, v in ipc_rows.items()},
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--variant', action='append', required=True, metavar='LABEL=DIST_DIR',
                    help='packaged native directory containing DictaScript.exe and engine/engine.exe (2+ for A/B)')
    ap.add_argument('--probe', action='append', default=[], metavar='LABEL=PROBE_EXE',
                    help='optional per-variant headless probe.exe; defaults to variant/probe.exe')
    ap.add_argument('--mode', default='cli,asr,ipc,gui')
    ap.add_argument('--rounds', type=int, default=6)
    ap.add_argument('--gui-rounds', type=int, default=5)
    ap.add_argument('--fixtures-dir', type=Path, default=QA / 'phase5-asr-fixtures')
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()

    variants: dict[str, Path] = {}
    for item in args.variant:
        label, _, p = item.partition('=')
        d = Path(p).resolve()
        if not label or not (d / 'DictaScript.exe').is_file() or not (d / 'engine/engine.exe').is_file():
            raise SystemExit(f'invalid --variant {item}')
        variants[label] = d
    probes: dict[str, Path] = {}
    for item in args.probe:
        label, _, p = item.partition('=')
        pr = Path(p).resolve()
        if label not in variants or not pr.is_file():
            raise SystemExit(f'invalid --probe {item}')
        probes[label] = pr
    for label in variants:
        probes.setdefault(label, variants[label] / 'probe.exe')

    out = args.out.resolve()
    if not out.is_relative_to(QA) or out.suffix.lower() != '.json':
        raise SystemExit('--out must be a .json path inside .qa')
    modes = {m.strip() for m in args.mode.split(',') if m.strip()}
    report: dict = {
        'started_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'variants': {k: str(v) for k, v in variants.items()},
        'probes': {k: str(v) for k, v in probes.items()},
        'mode': sorted(modes),
        'method': {
            'interleave': 'paired per round; first variant alternates each round; GUI strictly serial',
            'cli_ipc': 'identical to scripts/measure_native.py (measure_native.measure), fresh process+profile, 10 ms peak WS sampling',
            'asr_wav': 'packaged `engine.exe --cli --dry-run --wav <16k WAV> --json` cold process incl. model load; exact transcript recorded',
            'gui': 'UIA cached statusText (#app inert) + Win32 window visibility; wait task 等待 200 毫秒; fixed t_ready+8s..11s idle CPU window; warm restart reuses same profile settings.json',
            'percentile': 'linear interpolation rank=(n-1)*q',
            'cold_definition': 'fresh process + fresh isolated profile; OS page cache NOT flushed (no admin cache purge)',
        },
    }
    if 'cli' in modes or 'ipc' in modes:
        r = run_cli_and_ipc(variants, probes, args.rounds)
        if 'cli' not in modes:
            del r['cli']
        if 'ipc' not in modes:
            del r['ipc']
        report.update(r)
    if 'asr' in modes:
        report['asr'] = run_asr_pair(variants, args.fixtures_dir.resolve(), args.rounds)
    if 'gui' in modes:
        report['gui'] = run_gui_pair(variants, args.gui_rounds)
    report['finished_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='ds-p5report-', dir=out.parent) as td:
        tmp = Path(td) / 'report.json'
        tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        tmp.replace(out)
    print(json.dumps({'ok': True, 'out': str(out), 'modes': sorted(modes)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
