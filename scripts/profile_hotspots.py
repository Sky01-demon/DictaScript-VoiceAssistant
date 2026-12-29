"""Source-level microbenchmarks for Phase 5 hotspots (run from repo root with .venv Python).

Every measurement is local and deterministic; isolated temporary profiles are used
for DesktopWebApi; no model network calls, no real microphone, no user data.
The same script is run on the pre-optimization tree and the optimized tree, so
before/after numbers use identical tasks and statistics.

Usage:
  .venv/Scripts/python.exe -B -X utf8 scripts/profile_hotspots.py --out .qa/phase5-micro-baseline.json
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
from ctypes import wintypes
import io
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
AGENT = ROOT / 'desktop-agent'
SRC_PY = ROOT / 'src-python'
SDK = ROOT / 'vendor/tauri-plugin-py-runtime/python-sdk'


def median(values):
    return round(statistics.median(values), 4)


def bench(fn, n):
    fn()
    t0 = time.perf_counter()
    for _ in range(n):
        fn()
    return (time.perf_counter() - t0) / n * 1e6  # microseconds/call


def cold_import_ms(module: str, reps: int = 5) -> list[float]:
    env = dict(os.environ)
    env['PYTHONPATH'] = os.pathsep.join(str(p) for p in (AGENT, SRC_PY, SDK))
    env['DICTASCRIPT_NO_HOTKEY'] = '1'
    env['PYTHONDONTWRITEBYTECODE'] = '1'
    vals = []
    for _ in range(reps):
        t0 = time.perf_counter()
        subprocess.run([sys.executable, '-B', '-c', f'import {module}'], env=env,
                       cwd=str(ROOT), check=True, capture_output=True)
        vals.append(round((time.perf_counter() - t0) * 1000, 2))
    return vals


def child_interpreters():
    """Fresh-process first-call vs warm-call costs for the CLI fast route."""
    code = r'''
import json, sys, time, tempfile
from pathlib import Path
sys.path[:0] = [r"%AGENT%", r"%SRC%", r"%SDK%"]
tmp = Path(tempfile.mkdtemp(prefix="ds-p5-fast-"))
import os
os.environ["DICTASCRIPT_CONFIG"] = str(tmp / "settings.json")
os.environ["DICTASCRIPT_DATA"] = str(tmp / "data")
import config, router, voice_reader, quick_intents
cfg = config.load_config(None)
out = {}
for name, fn in [
    ("route_fast", lambda: router.route_fast("等待 200 毫秒", cfg)),
    ("is_display_request", lambda: voice_reader.is_display_request("等待 200 毫秒")),
    ("quick_intents_reply", lambda: quick_intents.reply("等待 200 毫秒")),
]:
    t0 = time.perf_counter(); fn(); first = (time.perf_counter()-t0)*1e6
    t0 = time.perf_counter()
    for _ in range(50): fn()
    warm = (time.perf_counter()-t0)/50*1e6
    out[name] = {"first_us": round(first,1), "warm_us": round(warm,1)}
print("FAST_JSON=" + json.dumps(out))
'''.replace('%AGENT%', str(AGENT)).replace('%SRC%', str(SRC_PY)).replace('%SDK%', str(SDK))
    samples = []
    for _ in range(3):
        r = subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code],
                           capture_output=True, text=True, encoding='utf-8', timeout=60)
        line = next(l for l in r.stdout.splitlines() if l.startswith('FAST_JSON='))
        samples.append(json.loads(line[len('FAST_JSON='):]))
    return {
        k: {'first_us_median': median([s[k]['first_us'] for s in samples]),
            'warm_us_median': median([s[k]['warm_us'] for s in samples])}
        for k in samples[0]
    }


def winforms_uia_bench():
    """Real UIA COM traversal against a WinForms window created by our own child process.

    ~100 native WinForms controls across 5 GroupBoxes (depth 3). Records timings and
    canonical hashes of the returned tree/find data so the optimized implementation
    can be checked for exact output equality.
    """
    import hashlib
    ps = r"""
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
$f = New-Object System.Windows.Forms.Form
$f.Text = 'DictaScript-Perf-UIA-Target'
$f.Width = 680; $f.Height = 620; $f.StartPosition = 'Manual'; $f.Left = 80; $f.Top = 80
for ($g = 0; $g -lt 5; $g++) {
  $grp = New-Object System.Windows.Forms.GroupBox
  $grp.Text = "Group $g"; $grp.Left = 10; $grp.Top = (8 + $g * 116); $grp.Width = 650; $grp.Height = 110
  for ($i = 0; $i -lt 6; $i++) {
    $lbl = New-Object System.Windows.Forms.Label; $lbl.Text = "Row $g-$i"; $lbl.Left = (8 + $i * 104); $lbl.Top = 22; $lbl.Width = 88; $lbl.Height = 20
    $btn = New-Object System.Windows.Forms.Button; $btn.Text = "按钮$g-$i"; $btn.Left = (8 + $i * 104); $btn.Top = 44; $btn.Width = 88; $btn.Height = 26
    $tb = New-Object System.Windows.Forms.TextBox; $tb.Left = (8 + $i * 104); $tb.Top = 74; $tb.Width = 88
    $grp.Controls.Add($lbl); $grp.Controls.Add($btn); $grp.Controls.Add($tb)
  }
  $f.Controls.Add($grp)
}
[System.Windows.Forms.Application]::EnableVisualStyles()
$f.Add_Shown({ $f.Activate() })
[System.Windows.Forms.Application]::Run($f)
"""
    child = subprocess.Popen(['powershell', '-NoProfile', '-NonInteractive', '-STA', '-Command', ps],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        u32 = ctypes.WinDLL('user32', use_last_error=True)
        u32.EnumWindows.argtypes = [ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t), ctypes.c_ssize_t]
        u32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u32.IsWindowVisible.argtypes = [wintypes.HWND]
        found = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, ctypes.c_ssize_t)
        def cb(h, lp):
            p = wintypes.DWORD(0)
            u32.GetWindowThreadProcessId(h, ctypes.byref(p))
            if int(p.value) == child.pid and u32.IsWindowVisible(h):
                buf = ctypes.create_unicode_buffer(128)
                u32.GetClassNameW(h, buf, 128)
                if buf.value.startswith('WindowsForms10.Window'):
                    found.append(int(h))
                    return False
            return True
        t0 = time.perf_counter()
        while time.perf_counter() - t0 < 25 and not found:
            u32.EnumWindows(cb, 0)
            time.sleep(0.05)
        if not found:
            return {'error': 'WinForms window not found'}
        hwnd = found[0]
        time.sleep(0.8)
        sys.path[:0] = [str(AGENT), str(SRC_PY), str(SDK)]
        from rpa_backend import uia
        out = {'target': 'WinForms', 'window_class_prefix': 'WindowsForms10.Window'}
        first_tree = uia.tree(hwnd, max_depth=3, max_children=40, max_nodes=600, with_patterns=False)
        out['tree_plain_node_count'] = first_tree.get('nodeCount', 0)
        t = []
        last_tree = None
        for _ in range(5):
            t0 = time.perf_counter()
            last_tree = uia.tree(hwnd, max_depth=3, max_children=40, max_nodes=600, with_patterns=False)
            t.append((time.perf_counter() - t0) * 1000)
        out['tree_plain_ms_samples'] = [round(x, 2) for x in t]
        out['tree_plain_ms_median'] = round(statistics.median(t), 2)
        out['tree_plain_node_count'] = last_tree.get('nodeCount', 0)

        t = []
        last_tree_p = None
        for _ in range(5):
            t0 = time.perf_counter()
            last_tree_p = uia.tree(hwnd, max_depth=3, max_children=40, max_nodes=600, with_patterns=True)
            t.append((time.perf_counter() - t0) * 1000)
        out['tree_patterns_ms_samples'] = [round(x, 2) for x in t]
        out['tree_patterns_ms_median'] = round(statistics.median(t), 2)
        out['tree_patterns_node_count'] = last_tree_p.get('nodeCount', 0)

        loc = {'controlType': 'Button', 'nameContains': '按钮'}
        f0 = uia.find(hwnd, loc, max_depth=4, limit=5, max_nodes=600)
        out['find_scanned'] = f0.get('scanned')
        out['find_total_limit5'] = f0.get('total')
        t = []
        last_find = None
        for _ in range(5):
            t0 = time.perf_counter()
            last_find = uia.find(hwnd, loc, max_depth=4, limit=5, max_nodes=600)
            t.append((time.perf_counter() - t0) * 1000)
        out['find_ms_samples'] = [round(x, 2) for x in t]
        out['find_ms_median'] = round(statistics.median(t), 2)

        # Full traversal: ask for all buttons (exceeds 30) so every node is scanned.
        t0 = time.perf_counter()
        all_find = uia.find(hwnd, loc, max_depth=4, limit=200, max_nodes=600)
        all_find_ms = (time.perf_counter() - t0) * 1000
        out['find_all_scanned'] = all_find.get('scanned')
        out['find_all_total'] = all_find.get('total')
        out['find_all_ms'] = round(all_find_ms, 2)

        # Stable canonical digests (strip volatile bounds only where needed? keep full).
        def canon(obj):
            return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()
        out['tree_plain_sha256'] = canon(last_tree)
        out['tree_patterns_sha256'] = canon(last_tree_p)
        out['find_limit5_sha256'] = canon(last_find)
        out['find_all_sha256'] = canon(all_find)

        # Phase 5 provenance check: force the live-getter fallback in this same
        # window/process and compare the two implementations field by field.
        # Only the transient window focus flag is normalised when comparing the
        # two find() calls (it can flip between consecutive RPCs).
        def _stable(obj):
            if isinstance(obj, dict):
                res = {}
                for k, v in obj.items():
                    if k == 'active':
                        continue
                    if k in ('hwnd', 'pid', 'processId'):
                        continue
                    if k == 'automationId' and isinstance(v, str) and v.isdigit():
                        continue
                    res[k] = _stable(v)
                return res
            if isinstance(obj, list):
                return [_stable(v) for v in obj]
            return obj

        def _norm_focus(obj):
            if isinstance(obj, dict):
                return {k: (None if k == 'active' else _norm_focus(v)) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_norm_focus(v) for v in obj]
            return obj

        optimized = {
            'tree_plain': last_tree, 'tree_patterns': last_tree_p,
            'find_limit5': last_find, 'find_all': all_find,
        }
        uia_snapshot = uia._cached_snapshot
        uia._cached_snapshot = lambda *a, **k: None
        try:
            legacy = {
                'tree_plain': uia.tree(hwnd, max_depth=3, max_children=40, max_nodes=600, with_patterns=False),
                'tree_patterns': uia.tree(hwnd, max_depth=3, max_children=40, max_nodes=600, with_patterns=True),
                'find_limit5': uia.find(hwnd, loc, max_depth=4, limit=5, max_nodes=600),
                'find_all': uia.find(hwnd, loc, max_depth=4, limit=200, max_nodes=600),
            }
        finally:
            uia._cached_snapshot = uia_snapshot
        out['legacy_equals_optimized'] = {
            k: _norm_focus(legacy[k]) == _norm_focus(optimized[k]) for k in optimized
        }
        out['legacy_stable_sha256'] = {k: canon(_stable(v)) for k, v in legacy.items()}
        out['optimized_stable_sha256'] = {k: canon(_stable(v)) for k, v in optimized.items()}
        # A couple of concrete numbers for readability.
        out['find_all_match_names_first3'] = [m['info']['name'] for m in all_find.get('matches', [])[:3]]
        out['tree_root_child_count'] = len(last_tree.get('root', {}).get('children', []))
        return out
    finally:
        try:
            child.kill()
            child.wait(timeout=5)
        except Exception:
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()
    out_path = args.out.resolve()
    if not out_path.is_relative_to(ROOT / '.qa'):
        raise SystemExit('--out must be inside .qa')
    report = {'started_at': time.strftime('%Y-%m-%d %H:%M:%S')}

    # 1. Cold module imports
    mods = ['config', 'tauri_runtime', 'agent', 'webui', 'native_bridge']
    report['cold_import_ms'] = {}
    for m in mods:
        vals = cold_import_ms(m, 5)
        report['cold_import_ms'][m] = {'samples': vals, 'median': median(vals)}

    # 2. Fast-route first call vs warm in fresh child processes
    report['cli_fastpath_us'] = child_interpreters()

    # 3. DesktopWebApi state costs (isolated profile)
    sys.path[:0] = [str(AGENT), str(SRC_PY), str(SDK)]
    tmp = Path(tempfile.mkdtemp(prefix='ds-p5-micro-'))
    os.environ['DICTASCRIPT_CONFIG'] = str(tmp / 'settings.json')
    os.environ['DICTASCRIPT_DATA'] = str(tmp / 'data')
    import config as config_mod
    cfg = config_mod.load_config(None)
    cfg['data_dir'] = str(tmp / 'data')
    cfg['config_path'] = str(tmp / 'settings.json')
    Path(cfg['data_dir']).mkdir(parents=True, exist_ok=True)
    import webui
    t0 = time.perf_counter()
    api = webui.DesktopWebApi(cfg, str(tmp / 'settings.json'))
    init_ms = (time.perf_counter() - t0) * 1000
    st = api.get_state()
    idle_ticket = st.get('idle_ticket', '')
    payload_bytes = len(json.dumps(st, ensure_ascii=False).encode('utf-8'))
    report['state_poll'] = {
        'api_init_ms': round(init_ms, 3),
        'full_payload_bytes': payload_bytes,
        'get_state_full_us': round(bench(lambda: api.get_state(), 2000), 2),
        'get_state_idle_unchanged_us': round(bench(lambda: api.get_state(api._idle_ticket or 'idle:'), 2000), 2),
        'get_state_forced_revalidate_us': round(bench(lambda: (setattr(api, '_idle_deadline', 0.0), api.get_state(api._idle_ticket or 'idle:')), 300), 2),
    }
    api._closing = True

    # 4. Screen capture / change tracker / JPEG encode (synthetic deterministic desktop)
    from PIL import Image, ImageDraw, ImageChops, ImageFont
    img = Image.new('RGB', (1920, 1080), (245, 247, 250))
    d = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype(r'C:\Windows\Fonts\msyh.ttc', 22)
    except Exception:
        font = ImageFont.load_default()
    for gx in range(0, 1920, 160):
        d.line((gx, 0, gx, 1080), fill=(220, 226, 236), width=1)
    for gy in range(0, 1080, 90):
        d.line((0, gy, 1920, gy), fill=(220, 226, 236), width=1)
    for i in range(24):
        x = 40 + (i % 6) * 300
        y = 40 + (i // 6) * 220
        d.rectangle((x, y, x + 250, y + 160), fill=(255, 255, 255), outline=(180, 190, 205), width=2)
        d.text((x + 12, y + 12), f'项目 {i} · 数据表格 汇总', fill=(30, 35, 45), font=font)
        d.rectangle((x + 12, y + 80, x + 180, y + 110), fill=(200 + (i * 5) % 50, 70, 80))
    after = img.copy()
    da = ImageDraw.Draw(after)
    da.rectangle((700, 420, 900, 520), fill=(220, 40, 40))
    da.text((710, 440), '状态已更新', fill=(255, 255, 255), font=font)
    import token_optimizer as to
    tr = to.ScreenChangeTracker(grid=16)
    snap0 = tr.capture(image=img)
    tr._last = snap0
    snap1 = tr.capture(image=after)
    cmp = tr.compare(snap1)
    report['screen_tracker'] = {
        'capture_ms': round(bench(lambda: tr.capture(image=img), 25) / 1000, 3),
        'compare_us': round(bench(lambda: tr.compare(snap0), 200), 2),
        'changed_ratio_rect': cmp['changed_ratio'],
        'changed_tiles': cmp['changed_tiles'],
        'tiles_len': len(snap0.tiles),
    }
    # JPEG encode timing/bytes/pixel equality (full 1280 and ROI)
    full = img.copy()
    ratio = 1280 / max(full.size)
    full = full.resize((int(full.width * ratio), int(full.height * ratio)))

    def jpeg_enc(im, q, optimize):
        buf = io.BytesIO()
        im.save(buf, format='JPEG', quality=q, optimize=optimize)
        return buf.getvalue()
    b_opt = jpeg_enc(full, 82, True)
    b_fast = jpeg_enc(full, 82, False)
    dec_opt = Image.open(io.BytesIO(b_opt)).convert('RGB')
    dec_fast = Image.open(io.BytesIO(b_fast)).convert('RGB')
    diff = ImageChops.difference(dec_opt, dec_fast)
    equal_pixels = diff.getbbox() is None
    report['jpeg'] = {
        'full_image_px': list(full.size),
        'encode_optimize_true_ms': round(bench(lambda: jpeg_enc(full, 82, True), 8) / 1000, 3),
        'encode_optimize_false_ms': round(bench(lambda: jpeg_enc(full, 82, False), 8) / 1000, 3),
        'bytes_optimize_true': len(b_opt),
        'bytes_optimize_false': len(b_fast),
        'decoded_pixels_identical': equal_pixels,
        'convert_rgb_copy_ms_on_rgb': round(bench(lambda: img.convert('RGB'), 15) / 1000, 3),
        'image_jpeg_bytes_ms': round(bench(lambda: to.image_jpeg_bytes(full, quality=82), 8) / 1000, 3),
        'image_jpeg_bytes_len': len(to.image_jpeg_bytes(full, quality=82)),
    }

    # 5. Real screen grab timing (in-memory only, no pixels persisted)
    try:
        from PIL import ImageGrab
        t = []
        for _ in range(10):
            t0 = time.perf_counter()
            rim = ImageGrab.grab()
            t.append((time.perf_counter() - t0) * 1000)
            rim.close()
        report['screen_grab_ms_median'] = round(statistics.median(t), 2)
        report['screen_grab_ms_samples'] = [round(x, 2) for x in t]
    except Exception as exc:
        report['screen_grab_error'] = type(exc).__name__

    # 6. Silero VAD creation and reset
    try:
        from endpoint_vad import create_silero_vad, AutoEndpointVAD
        vadp = str(ROOT / 'models/sensevoice-int8/silero_vad.onnx')
        # warm sherpa import once
        import sherpa_onnx  # noqa: F401
        vals = []
        for _ in range(5):
            t0 = time.perf_counter()
            v = create_silero_vad(vadp)
            vals.append((time.perf_counter() - t0) * 1000)
        vd = create_silero_vad(vadp)
        reset_ok = hasattr(vd, 'reset')
        t0 = time.perf_counter()
        for _ in range(100):
            vd.reset()
        reset_us = (time.perf_counter() - t0) / 100 * 1e6
        t0 = time.perf_counter()
        for _ in range(100):
            AutoEndpointVAD(vd, silence_ms=500, adaptive=True)
        aep_us = (time.perf_counter() - t0) / 100 * 1e6
        report['vad'] = {
            'create_ms_samples': [round(x, 2) for x in vals],
            'create_ms_median': round(statistics.median(vals), 2),
            'has_reset': reset_ok,
            'reset_us': round(reset_us, 2),
            'auto_endpoint_with_cached_vad_init_us': round(aep_us, 2),
        }
    except Exception as exc:
        report['vad'] = {'error': type(exc).__name__ + ': ' + str(exc)[:160]}

    # 7. Thread pool / asyncio executor hop costs
    from concurrent.futures import ThreadPoolExecutor
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)

    async def run_exec(n, pool):
        t0 = time.perf_counter()
        for _ in range(n):
            await loop.run_in_executor(pool, lambda: 1)
        return (time.perf_counter() - t0) / n * 1e6
    pool = ThreadPoolExecutor(1)
    # warm worker
    loop.run_until_complete(run_exec(5, pool))
    report['executor'] = {
        'run_in_executor_us': round(loop.run_until_complete(run_exec(500, pool)), 2),
    }
    pool.shutdown(wait=True)
    loop.close()

    # 8. UIA against our own Tk window
    try:
        report['uia'] = winforms_uia_bench()
    except Exception as exc:
        report['uia'] = {'error': type(exc).__name__ + ': ' + str(exc)[:160]}

    report['finished_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'ok': True, 'out': str(out_path)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
