"""Exercise local CLI, compilation and exported code from an unrelated empty cwd.

The tested command is a wait, never a GUI, account, microphone, or service.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def check_bundle(folder: Path):
    from PyInstaller.archive.readers import CArchiveReader
    internal = folder / '_internal'
    modules = {}
    for name in ('DictaScript.exe', 'DictaScript-CLI.exe'):
        reader = CArchiveReader(str(folder / name))
        modules[name] = set(reader.open_embedded_archive('PYZ.pyz').toc)
    assert modules['DictaScript.exe'] == modules['DictaScript-CLI.exe']
    names = modules['DictaScript.exe']
    required = {'webui','model_settings','script_library','script_runtime','scriptgen','assistant_bridge',
                'webview.platforms.winforms','webview.platforms.edgechromium','sensevoice_asr','voice_input',
                'sherpa_onnx','sounddevice','single_instance','dictascript_dpapi','rpa_backend.uia','rpa_backend.windows'}
    assert not required - names, sorted(required - names)
    assert not {'tauri_runtime','rpa_backend.ai','rpa_backend.scheduler','pynput','PyInstaller','playwright'} & names
    for name in ('web/index.html','script_runtime.py'):
        assert (internal / name).read_bytes() == (ROOT / 'desktop-agent' / name).read_bytes()
    for name in ('model.int8.onnx','silero_vad.onnx','tokens.txt'):
        target = Path('models/sensevoice-int8') / name
        with (internal / target).open('rb') as left, (ROOT / target).open('rb') as right:
            assert hashlib.file_digest(left, 'sha256').digest() == hashlib.file_digest(right, 'sha256').digest()
    print('PASS GUI and CLI share embedded runtime; HTML, export template and three ASR assets match')


def verify(package=None, *, health=True):
    if package:
        package = Path(package).resolve(strict=True)
        check_bundle(package)
        program = [str(package / 'DictaScript-CLI.exe')]
    else:
        program = [sys.executable, '-I', '-B', str(ROOT / 'desktop-agent/agent.py')]
    with tempfile.TemporaryDirectory(prefix='standalone-') as td:
        work = Path(td).resolve()
        env = {k:v for k,v in os.environ.items() if k.upper() in {
            'SYSTEMROOT','WINDIR','SYSTEMDRIVE','PROGRAMFILES','PROGRAMFILES(X86)','PROGRAMW6432',
            'NUMBER_OF_PROCESSORS','COMSPEC','PROCESSOR_ARCHITECTURE','PROGRAMDATA','PATHEXT'}}
        system = Path(os.environ['SystemRoot'])
        env.update(PATH=os.pathsep.join(map(str,(system/'System32',system))), DICTASCRIPT_NO_HOTKEY='1',
                   PYTHONNOUSERSITE='1',PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1')
        for key, directory in {'USERPROFILE':'home', 'APPDATA':'roaming', 'LOCALAPPDATA':'local',
                               'TEMP':'tmp', 'TMP':'tmp'}.items():
            (work / directory).mkdir(exist_ok=True)
            env[key] = str(work / directory)

        def invoke(*args, cmd=program):
            start = time.monotonic()
            result = subprocess.run([*cmd,*args], cwd=work, env=env, capture_output=True, timeout=90,
                                    stdin=subprocess.DEVNULL, encoding='utf-8', errors='replace')
            if result.returncode:
                raise RuntimeError(f'{args}: {result.returncode}: {result.stdout[-500:]} {result.stderr[-1400:]}')
            out = json.loads(result.stdout)
            assert out.get('ok', True), args
            print('PASS', args, f'{time.monotonic()-start:.2f}s')
            return out

        if health:
            checks = invoke('--self-check','--json')
            assert checks['asr_loaded'] and checks['bridge_ready'] and checks['uia_loaded']
            print('OFFLINE', json.dumps(checks, ensure_ascii=False))
        cfg = invoke('--show-config')
        assert not cfg['model']['cloud']['base_url'] and not cfg['model']['cloud']['api_key']
        assert Path(cfg['data_dir']) == work / 'local/DictaScript/data'
        assert Path(cfg['config_path']) == work / 'roaming/DictaScript/settings.json'
        assert cfg['voice']['route'] == 'sensevoice'
        assert invoke('--scripts','--json')['scripts'] == []
        started = invoke('--record-start','--record-name','本机验收','--json')
        sid = started['session']['id']
        for delay in (200, 300):
            receipt = invoke(f'等待 {delay} 毫秒','--json')
            assert receipt['actions'] == [{'action':'wait','ms':delay}]
            assert not receipt['model'] and receipt['executed'] == 1 and receipt['route'] == 'fast'
            assert receipt['script_recording']['recorded_steps'] == 1
        done = invoke('--record-stop','--json')
        assert done['runnable'] and done['id'] == sid
        root = work / 'local/DictaScript/data/scripts' / sid
        assert Path(done['dir']) == root
        for key,name in {'plan':'plan.json','workflow':'workflow.json','recording':'recording.json',
                         'manifest':'manifest.json','replay':'replay.py'}.items():
            file = root / name
            assert Path(done['artifacts'][key]) == file
            text = file.read_text(encoding='utf-8')
            assert 'LegacyAutomation' not in text and str(ROOT) not in text and str(work) not in text
            assert '等待 200 毫秒' not in text, name
        assert invoke('--scripts','--json')['scripts'][0]['id'] == sid
        p = invoke('--preview',sid,'--json')
        assert p['actions'] == ['等待 200 毫秒', '等待 300 毫秒'] and p['runnable']
        assert invoke('--replay',sid,'--dry-run','--json')['actions'] == p['actions']
        python = [sys.executable, '-I', '-B', str(root / 'replay.py')]
        assert invoke('--dry-run',cmd=python)['actions'] == p['actions']
        start = time.monotonic()
        assert invoke(cmd=python)['executed'] == 2 and time.monotonic()-start >= .48
        assert not (work / 'roaming/DictaScript/settings.json').exists()
        assert not (work / 'local/DictaScript/data/screenshots').exists()
        print('PASS local record -> 5 artifacts -> list -> preview -> real two-step Python replay; no model configuration')


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    parser = argparse.ArgumentParser()
    parser.add_argument('--package', type=Path)
    parser.add_argument('--skip-health', action='store_true')
    args = parser.parse_args()
    verify(args.package, health=not args.skip_health)
