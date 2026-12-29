"""Build a private standalone engine snapshot using the pinned Tauri SDK's Nuitka plugin."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / '.venv/Lib/site-packages'
APP = ROOT / 'desktop-agent'
BACKEND = ROOT / 'src-python/rpa_backend'
WEB = ROOT / 'desktop-agent/web'
VENDOR = ROOT / 'vendor/tauri-plugin-py-runtime'
SDK = VENDOR / 'python-sdk'
MODELS = ('model.int8.onnx', 'tokens.txt', 'silero_vad.onnx')
DLLS = ('uiautomation/bin/UIAutomationClient_VC140_X64.dll',
        '_sounddevice_data/portaudio-binaries/libportaudio64bit.dll',
        'sherpa_onnx/lib/onnxruntime.dll', 'sherpa_onnx/lib/sherpa-onnx-c-api.dll',
        'sherpa_onnx/lib/sherpa-onnx-cxx-api.dll')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def inputs():
    # Never copy a whole developer environment or data folder into the build.
    yield ROOT / 'pyproject.toml', 'pyproject.toml'
    for p in sorted(APP.glob('*.py')):
        if p.name not in ('build_voice_exe.py','ui.py'):
            yield p, p.name
    for p in sorted(BACKEND.glob('*.py')):
        yield p, 'rpa_backend/' + p.name
    for p in sorted((SDK/'tauri_runtime').glob('*.py')):
        yield p, 'tauri_runtime/' + p.name


def artifact_digests(root):
    """Hash every file in a build output tree; reject links or reparse escapes."""
    root = Path(root)
    result = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink() or path.resolve() != path.absolute():
            raise RuntimeError(f'Linked build artifact: {path.name}')
        if path.is_file():
            result[path.relative_to(root).as_posix()] = digest(path)
    return result


def rust_inputs():
    """Inputs embedded into the Rust executable, including the WebView page."""
    web_files = sorted(p for p in WEB.rglob('*') if p.is_file())
    names = {p.relative_to(WEB).as_posix() for p in web_files}
    require(names == {'index.html', 'voice-assistant.png'},
            'Unexpected file in desktop-agent/web; update the explicit resource allowlist')
    paths = [ROOT/'src-tauri/Cargo.toml', ROOT/'src-tauri/Cargo.lock', ROOT/'src-tauri/build.rs',
             ROOT/'src-tauri/tauri.conf.json']
    for sub in ('src', 'capabilities'):
        paths.extend(p for p in (ROOT/'src-tauri'/sub).rglob('*') if p.is_file())
    paths.extend(web_files)
    def key(path):
        return (path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT)
                else 'web/' + path.relative_to(WEB).as_posix())
    return {key(p): digest(p) for p in sorted(set(paths))}


def source_manifest(project=None):
    """Hashes of the exact staged Python sources plus SDK hardening sources."""
    base = Path(project) if project is not None else None
    manifest = {}
    for src, dest in inputs():
        path = (base/dest) if base is not None else src
        manifest[dest] = digest(path)
    for path in (SDK/'tauri_runtime/hardening').rglob('*'):
        if path.suffix in ('.py', '.c', '.h'):
            manifest['sdk/' + path.relative_to(SDK).as_posix()] = digest(path)
    return manifest


def write_rust_receipt(work, rust_dir):
    rust_dir = Path(rust_dir)
    names = ('dictascript.exe', 'probe.exe', 'WebView2Loader.dll')
    for name in names:
        require((rust_dir/name).is_file(), f'Missing Rust build output: {name}')
    receipt = {'inputs': rust_inputs(),
               'binaries': {name: digest(rust_dir/name) for name in names}}
    (Path(work)/'rust-inputs.json').write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding='utf8')


def stage(project):
    project.mkdir()
    for src, dest in inputs():
        require(src.is_file() and src.resolve() == src, f'Unexpected source: {src}')
        path = project/dest
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, path)
    code = (project/'script_runtime.py').read_text(encoding='utf-8')
    (project/'_dictascript_export.py').write_text('SOURCE = ' + repr(code) + '\n', encoding='utf-8')


def compile_environment(project):
    keep = {'APPDATA','LOCALAPPDATA','USERPROFILE','WINDIR','SYSTEMROOT','SYSTEMDRIVE','PROGRAMDATA',
            'PROGRAMFILES','PROGRAMW6432','PROGRAMFILES(X86)','PATHEXT','PROCESSOR_ARCHITECTURE','TEMP','TMP',
            'NUMBER_OF_PROCESSORS','COMSPEC','CC','CXX','PATH','NUITKA_CACHE_DIR'}
    env = {k:v for k,v in os.environ.items() if k.upper() in keep}
    env.update(PYTHONUTF8='1',PYTHONIOENCODING='utf-8',PYTHONDONTWRITEBYTECODE='1',PYTHONNOUSERSITE='1',
               TAURI_RUNTIME_PROJECT_ROOT=str(project), VIRTUAL_ENV=str(ROOT/'.venv'))
    return env


def build(work, jobs):
    require(sys.version_info[:2] == (3,12) and sysconfig.get_platform() == 'win-amd64'
            and Path(sys.prefix).resolve() == ROOT/'.venv', 'Use this project’s .venv (CPython 3.12 x64)')
    require(not work.exists() and work.resolve() == work and str(work).isascii(), 'Choose a NEW, ASCII-only build directory')
    require(shutil.which('gcc') and shutil.which('g++'), 'Put MinGW GCC and G++ on PATH first')
    require(1 <= jobs <= 16, 'jobs must be between 1 and 16')
    sys.path.insert(0, str(SDK))
    from tauri_runtime.cli import bundle
    cfg = bundle.load_config(ROOT)
    require(cfg.entry == 'tauri_sidecar.py' and cfg.name == 'engine' and cfg.harden, 'Require the hardened engine preset')
    work.mkdir(parents=True)
    project = work / 'project'
    stage(project)
    output = work / 'compiled'
    report = work / 'nuitka-report.xml'
    flags = [f'--jobs={jobs}', f'--report={report}', f'--windows-icon-from-ico={APP / "assets/voice-assistant.ico"}']
    cmd = bundle.nuitka_command(cfg,output,flags)
    # No automatic downloads. All optional compiler dependencies must be installed locally.
    cmd.remove('--assume-yes-for-downloads')
    require(f'--user-plugin={bundle.plugin_path()}' in cmd, 'The requested hardening plugin was not selected')
    print('Nuitka with tauri-runtime-hardening; isolated tree:',work,flush=True)
    code = subprocess.run(cmd, cwd=project, env=compile_environment(project), stdin=subprocess.DEVNULL).returncode
    require(code == 0, f'Nuitka failed: {code}')
    engine = output/'tauri_sidecar.dist'
    require((engine/'engine.exe').is_file(), 'No compiled engine')
    # Record the hashes of the snapshot, not of potentially newer working files.
    manifest = source_manifest(project)
    (work/'inputs.json').write_text(json.dumps(manifest,indent=2),encoding='utf8')
    add_assets(engine)
    artifacts = artifact_digests(engine)
    require('engine.exe' in artifacts and len(artifacts) > 10, 'Incomplete compiled engine tree')
    (work/'artifacts.json').write_text(json.dumps(artifacts, indent=2, sort_keys=True), encoding='utf8')
    print('Hardened engine:',engine/'engine.exe',flush=True)


def add_assets(engine):
    for rel in DLLS:
        source, dest = SITE/rel, engine/rel
        require(source.is_file() and source.resolve()==source, f'Invalid runtime library: {rel}')
        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source,dest)
    for rel in ('assets/voice-assistant.ico','assets/voice-assistant.png'):
        (engine/rel).parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(APP/rel,engine/rel)
    for name in MODELS:
        rel = Path('models/sensevoice-int8') / name
        source = ROOT / rel
        require(source.is_file() and source.resolve()==source, f'Invalid model: {name}')
        (engine/rel).parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,engine/rel)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--work',type=Path,required=True)
    parser.add_argument('--jobs',type=int,default=2)
    args = parser.parse_args()
    build(args.work.absolute(),args.jobs)
