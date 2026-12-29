"""Compare the two packaged Windows CLIs, then run the real headless IPC probe.

From the repository root (stdlib only):
    python scripts/measure_native.py --engine <absolute-engine.exe> --probe <absolute-probe.exe> --rounds 5 --out .qa/native-benchmark.json

Every invocation gets a new process and profile. No warmup or cache flush; the
first round counts. This is not a GUI, WebView2, microphone or cloud benchmark.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import ctypes
from ctypes import wintypes
import json
import math
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
QA = ROOT / '.qa'
LEGACY = ROOT / 'dist/DictaScript/DictaScript-CLI.exe'
CASES = {
    'show_config': ['--show-config'],
    'wait_200ms': ['--json', '等待 200 毫秒'],
    'self_check': ['--self-check', '--json'],
}
IPC_FIELDS = (
    'start_to_ready_ms', 'first_get_state_ms', 'get_state_median_ms', 'get_state_p95_ms',
    'submit_ack_ms', 'submit_to_done_ms', 'save_to_list_ms', 'replay_ack_ms',
    'replay_to_done_ms', 'shutdown_ms', 'get_state_count', 'poll_ms',
)
SAMPLE_MS = 10
TIMEOUT = 150


class InvalidSample(Exception):
    """Only fixed messages and numeric diagnostics, never a command or payload."""


class ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
        ('PeakWorkingSetSize', ctypes.c_size_t), ('WorkingSetSize', ctypes.c_size_t),
        ('QuotaPeakPagedPoolUsage', ctypes.c_size_t), ('QuotaPagedPoolUsage', ctypes.c_size_t),
        ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t), ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
        ('PagefileUsage', ctypes.c_size_t), ('PeakPagefileUsage', ctypes.c_size_t),
    ]


def memory_reader():
    query = ctypes.WinDLL('psapi').GetProcessMemoryInfo
    query.argtypes = [wintypes.HANDLE, ctypes.POINTER(ProcessMemoryCounters), wintypes.DWORD]
    query.restype = wintypes.BOOL
    counters = ProcessMemoryCounters()
    counters.cb = ctypes.sizeof(counters)

    def peak(process):
        # Borrow Popen's live process handle; no PID-reuse race or extra handle to close.
        if query(int(process._handle), ctypes.byref(counters), counters.cb):
            return counters.PeakWorkingSetSize
        return 0  # a final query can race process teardown

    return peak


def isolated_env(work):
    # Allowlist, not a copy with selected keys removed. In particular, do not
    # inherit DICTASCRIPT_DATA/CONFIG, service keys, model overrides or proxies.
    env = {key: os.environ[key] for key in (
        'SystemRoot', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'PATHEXT', 'PROGRAMFILES',
        'PROGRAMFILES(X86)', 'PROGRAMW6432', 'PROGRAMDATA', 'NUMBER_OF_PROCESSORS',
        'PROCESSOR_ARCHITECTURE',
    ) if key in os.environ}
    win = Path(env['SystemRoot'])
    env.update(PATH=os.pathsep.join(map(str, (win / 'System32', win))),
               PYTHONUTF8='1', PYTHONNOUSERSITE='1', PYTHONDONTWRITEBYTECODE='1',
               DICTASCRIPT_NO_HOTKEY='1', DICTASCRIPT_HEADLESS_CHECK='1', TAURI_RUNTIME_DEBUG='0')
    for key, folder in {'USERPROFILE': 'home', 'HOME': 'home', 'APPDATA': 'roaming',
                        'LOCALAPPDATA': 'local', 'TEMP': 'tmp', 'TMP': 'tmp', 'TMPDIR': 'tmp'}.items():
        (work / folder).mkdir(exist_ok=True)
        env[key] = str(work / folder)
    return env


def read_stdout(stream):
    # --show-config serializes the config before printing it. Timestamp the
    # first byte separately from process exit, then drain even a full pipe.
    first = stream.read(1)
    ready = time.perf_counter_ns()
    return ready, first + stream.read()


def run_cli(command, options, peak, reader):
    start = time.perf_counter_ns()
    with subprocess.Popen(command, **options) as child:
        try:
            output = reader.submit(read_stdout, child.stdout)
            high = 0
            while True:
                high = max(high, peak(child))
                try:
                    child.wait(timeout=SAMPLE_MS / 1000)
                    break
                except subprocess.TimeoutExpired:
                    if time.perf_counter_ns() - start > TIMEOUT * 1_000_000_000:
                        raise InvalidSample('CLI timeout') from None
            end = time.perf_counter_ns()
            high = max(high, peak(child))
            ready, stdout = output.result(timeout=5)
        finally:
            if child.poll() is None:
                child.kill()
    if not high:
        raise InvalidSample('no working-set sample')
    return decode(child.returncode, stdout), {
        'first_stdout_ms': round((ready - start) / 1e6, 3),
        'wall_ms': round((end - start) / 1e6, 3),
        'peak_working_set_bytes': high,
    }


def decode(code, stdout):
    if code:
        raise InvalidSample(f'process exited with code {code}')
    payload = json.loads(stdout.decode('utf-8-sig'))
    if not isinstance(payload, dict):
        raise InvalidSample('expected a JSON object')
    return payload


def numbers(payload, fields):
    # Do not merge any child JSON into the report, even on the probe path.
    result = {}
    for name in fields:
        value = payload.get(name)
        if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
            raise InvalidSample(f'missing or invalid metric: {name}')
        result[name] = value
    return result


def measure(case, program, peak, reader):
    with tempfile.TemporaryDirectory(prefix='ds-bench-', dir=QA) as tmp:
        work = Path(tmp)
        options = dict(cwd=work, env=isolated_env(work), stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        if case == 'ipc':
            # probe.exe takes the engine path alone and starts its own stdio
            # sidecar. Neither the probe's RSS nor its lifetime is a GUI metric.
            proc = subprocess.run(program, timeout=TIMEOUT, **options)
            data = decode(proc.returncode, proc.stdout)
            if (not all(data.get(k) is True for k in ('ok', 'credentials_absent', 'private_method_rejected'))
                    or data.get('submit_executed') != 1 or data.get('replay_executed') != 1):
                raise InvalidSample('probe checks failed')
            metrics = numbers(data, IPC_FIELDS)
            if (metrics['get_state_count'] != 20 or metrics['submit_to_done_ms'] < 190
                    or metrics['replay_to_done_ms'] < 190):
                raise InvalidSample('incomplete probe run')
            return metrics

        settings = work / 'roaming/DictaScript/settings.json'
        root = work / 'local/DictaScript/data'
        if case == 'wait_200ms':
            # Only the wait runs an action. Restrict both CLIs identically,
            # including disabling the CLI's per-action keyboard polling.
            settings.parent.mkdir()
            settings.write_text(json.dumps({
                'network': {'mode': 'intranet'}, 'safety': {'allowed_actions': ['wait']},
                'voice': {'enabled': False, 'llm_correction': False},
                'double_esc': False, 'stop_hotkey': 'disabled',
            }), encoding='utf-8')
        data, metrics = run_cli([*program, *CASES[case]], options, peak, reader)
        if case == 'show_config':
            if (Path(data['config_path']) != settings or Path(data['data_dir']) != root
                    or data['model']['cloud']['base_url'] or data['model']['cloud']['api_key']
                    or data['model']['api_key'] or data['voice']['cloud']['api_key']
                    or data['voice']['route'] != 'sensevoice' or settings.exists()):
                raise InvalidSample('unexpected CLI profile')
        elif case == 'wait_200ms':
            if (data.get('ok') is not True or data.get('route') != 'fast' or data['model']
                    or data.get('actions') != [{'action': 'wait', 'ms': 200}] or data.get('executed') != 1
                    or data.get('cancelled') is not False or data.get('dry_run') is not False
                    or Path(data['audit_file']) != root / 'audit.jsonl' or (root / 'screenshots').exists()
                    or metrics['wall_ms'] < 190):
                raise InvalidSample('expected one completed offline wait')
        else:
            if (not all(data.get(k) is True for k in ('ok', 'standalone', 'bridge_ready', 'uia_loaded', 'asr_loaded'))
                    or data.get('audio_input_opened') is not False):
                raise InvalidSample('offline ASR check failed')
            metrics.update(numbers(data, ('asr_load_ms', 'silence_decode_ms')))
        return metrics


def medians(rows):
    return {key: median(row[key] for row in rows) for key in rows[0]}


def compare(samples):
    old = medians([s['legacy'] for s in samples])
    new = medians([s['native'] for s in samples])
    return {key: {'legacy': value, 'native': new[key],
                  'change_pct': round(100 * (new[key] - value) / value, 3) if value else None}
            for key, value in old.items()}


def benchmark(engine, probe, rounds):
    programs = {'legacy': [LEGACY], 'native': [engine, '--cli']}
    peak = memory_reader()
    cli = {case: {'samples': []} for case in CASES}
    ipc = []
    with ThreadPoolExecutor(max_workers=1) as reader:
        for n in range(1, rounds + 1):
            order = ['legacy', 'native'] if n % 2 else ['native', 'legacy']
            for case in CASES:
                row = {'round': n, 'order': order}
                for variant in order:
                    print(f'CLI {n}/{rounds}: {case} {variant}', file=sys.stderr, flush=True)
                    row[variant] = measure(case, programs[variant], peak, reader)
                cli[case]['samples'].append(row)
        for n in range(1, rounds + 1):
            print(f'IPC {n}/{rounds}: headless probe', file=sys.stderr, flush=True)
            ipc.append(measure('ipc', [probe, engine], peak, reader))
    for case in cli.values():
        case['medians'] = compare(case['samples'])
    return {
        'rounds': rounds, 'gui': 'not measured',
        'method': {
            'order': 'paired CLI, alternating first variant each round; then separate IPC runs',
            'cache': 'fresh process and profile each time; no warmups, no OS cache flush',
            'first_stdout_ms': 'launch to first stdout byte; show_config is the CLI startup proxy',
            'wall_ms': 'launch to exit; wait_200ms includes the actual wait',
            'peak_working_set_bytes': f'GetProcessMemoryInfo PeakWorkingSetSize, CLI process only, {SAMPLE_MS} ms sampling',
            'asr': 'offline self-check timings; one second of 16 kHz silence, no recording',
            'change_pct': '100 * (native median - legacy median) / legacy median; negative is lower; null for zero baseline',
            'ipc': 'real headless Rust probe; medians across runs, not pooled get_state percentiles',
        },
        'cli': cli, 'ipc': {'samples': ipc, 'medians': medians(ipc)},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path, required=True)
    parser.add_argument('--probe', type=Path, required=True)
    parser.add_argument('--rounds', type=int, default=5)
    parser.add_argument('--out', type=Path, default=QA / 'native-benchmark.json')
    args = parser.parse_args()
    if os.name != 'nt' or args.rounds < 1:
        parser.error('requires Windows and a positive number of rounds')
    for path, name in ((LEGACY, 'DictaScript-CLI.exe'), (args.engine, 'engine.exe'), (args.probe, 'probe.exe')):
        if not path.is_absolute() or path.drive.startswith('\\') or path.name.lower() != name.lower() or not path.is_file():
            parser.error(f'expected an existing absolute local path to {name}')
    out = args.out.resolve()
    if not out.is_relative_to(QA) or out.suffix.lower() != '.json' or out.name.lower() == 'settings.json':
        parser.error('--out must be a benchmark JSON file under .qa')
    out.parent.mkdir(parents=True, exist_ok=True)
    report = benchmark(args.engine, args.probe, args.rounds)
    # Never publish a partial comparison. Paths, config, credentials, diagnostic
    # text and raw CLI/probe output are not part of the report schema.
    with tempfile.TemporaryDirectory(prefix='ds-report-', dir=out.parent) as folder:
        pending = Path(folder) / 'report.json'
        pending.write_text(json.dumps(report, indent=2, allow_nan=False) + '\n', encoding='utf-8')
        pending.replace(out)
    print(json.dumps({'cli': {k: v['medians'] for k, v in report['cli'].items()},
                      'ipc': report['ipc']['medians'], 'gui': report['gui']}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except InvalidSample as exc:
        sys.exit(f'Benchmark failed: {exc}')
    except Exception as exc:
        # A subprocess exception or malformed response can include private text.
        sys.exit(f'Benchmark failed: {type(exc).__name__}')
