"""Real native IPC: repeated actions, busy rejection, stop latency and recovery.

Run with the project Python on Windows. Omit --engine for the source sidecar.
The existing check profile permits only wait actions. No UI, hooks or network.
"""
import argparse
import ctypes
from ctypes import wintypes
import json
import math
from pathlib import Path
from statistics import median
import sys
import tempfile
from time import perf_counter, sleep

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_native_ipc import Child, require, wire


def stats(times):
    return dict(n=len(times), median_ms=round(median(times), 3),
                p95_ms=round(sorted(times)[math.ceil(.95 * len(times)) - 1], 3),
                max_ms=round(max(times), 3))


def run(child, rounds):
    def wait_for(phase):
        end = perf_counter() + 8
        while perf_counter() < end:
            state = child.call('get_state')
            require(state['phase'] != 'error', str((state.get('result') or {}).get('error_code')))
            if state['phase'] == phase and not state['script_generating']:
                return state
            sleep(.001)
        raise TimeoutError(phase)

    handles = ctypes.WinDLL('kernel32').GetProcessHandleCount
    handles.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    handles.restype = wintypes.BOOL

    def count():
        out = wintypes.DWORD()
        require(handles(int(child.process._handle), ctypes.byref(out)), 'handle query failed')
        return out.value

    require(isinstance(child.receive(), wire.Hello), 'no hello')
    child.writer.write(wire.Ready(protocol=2, app=wire.AppInfo(name='DictaScript', version='1.0.0')))
    ready = child.call('ready', {})
    require(ready['ready'] and not ready['voice_enabled'], 'unexpected profile')
    samples, stops, recovery, readings = [], [], [], {}
    prev = None
    for i in range(rounds):
        ms = 100 + i
        start = perf_counter()
        require(child.call('submit', f'等待 {ms} 毫秒')['ok'], 'submit rejected')
        result = wait_for('done')['result']
        took = 1000 * (perf_counter() - start)
        require(took >= ms - 1 and result['ok'] and result['executed'] == 1
                and not result['cancelled'] and result['run_id'] != prev, 'wait receipt')
        prev = result['run_id']
        samples.append(took - ms)
        if i == 0:
            require(child.call('script_save_result', prev)['ok'], 'save failed')
            sid = wait_for('done')['script_last']['id']
            require(child.call('script_preview', sid)['runnable'], 'not runnable')
        if i in (0, 7, 15, 31, 47, 63, 95, 127, rounds - 1):
            readings[str(i + 1)] = count()

    for i in range(rounds):
        require(child.call('submit', f'等待 {3000 + i} 毫秒')['ok'], 'long wait rejected')
        wait_for('executing')
        require(not child.call('submit', '等待 150 毫秒')['ok'], 'accepted while busy')
        # Sample different parts of the action, independent of its polling period.
        sleep((8 + (17 * i) % 53) / 1000)
        start = perf_counter()
        require(child.call('emergency_stop' if i % 2 else 'stop')['ok'], 'stop failed')
        state = wait_for('cancelled')
        stops.append(1000 * (perf_counter() - start))
        require(not state['busy'] and state['result']['cancelled'] and
                not state['result']['can_save_script'], 'cancelled run was reusable')
        if i % 8 == 0 or i == rounds - 1:
            start = perf_counter()
            require(child.call('submit', f'等待 {500 + i} 毫秒')['ok'], 'recovery rejected')
            result = wait_for('done')['result']
            recovery.append(1000 * (perf_counter() - start) - 500 - i)
            require(result['ok'] and result['executed'] == 1 and not result['cancelled'], 'recovery failed')
    readings['after_stops'] = count()
    child.writer.write(wire.Shutdown(timeout_ms=5000))
    require(child.process.wait(timeout=8) == 0 and not Path(ready['data_dir']).exists(), 'shutdown failed')
    return dict(first_overhead_ms=round(samples[0], 3), wait_overhead=stats(samples),
                stop_to_cancelled=stats(stops), recovery_overhead=stats(recovery), handles=readings)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', type=Path)
    parser.add_argument('--rounds', type=int, default=64, choices=range(2, 201), metavar='2..200')
    opts = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='ds-stop-') as td:
        client = Child(Path(td).resolve(), opts.engine)
        try:
            print(json.dumps(run(client, opts.rounds)))
        finally:
            client.close()
