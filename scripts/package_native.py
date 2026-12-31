"""Assemble and verify the native payload, with no UI, credentials or third-party services."""
from __future__ import annotations

import argparse
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_engine import ROOT, SDK, SITE, VENDOR, APP, DLLS, MODELS, artifact_digests, digest, inputs, require, rust_inputs, source_manifest
from measure_native import isolated_env

DEST = ROOT/'dist/DictaScript-Native'
MARKER = '.dictascript-native'
IDENTITY = b'DictaScript native windows x64 v1\n'


def check_compilation(work, rust=None):
    work = Path(work).resolve()
    manifest = json.loads((work/'inputs.json').read_text(encoding='utf-8'))
    current = source_manifest()
    changed = sorted(p for p in current.keys() | manifest.keys() if current.get(p)!=manifest.get(p))
    require(not changed, 'Engine inputs changed; recompile: '+', '.join(changed))
    staged = work/'project'
    require(staged.is_dir() and staged.resolve()==staged, 'Missing staged source tree; recompile engine')
    staged_manifest = source_manifest(staged)
    require(staged_manifest==manifest, 'Staged source tree differs from inputs.json; recompile engine')
    require((work/'artifacts.json').is_file(), 'Missing compiled-artifact manifest; recompile engine')
    recorded_artifacts = json.loads((work/'artifacts.json').read_text(encoding='utf-8'))
    require(isinstance(recorded_artifacts,dict) and recorded_artifacts, 'Invalid compiled-artifact manifest')
    source = work/'compiled/tauri_sidecar.dist'
    require(source.is_dir() and source.resolve()==source, 'Unsafe compiled engine directory')
    actual_artifacts = artifact_digests(source)
    require(actual_artifacts==recorded_artifacts, 'Compiled engine files differ from build snapshot; recompile engine')
    doc = ElementTree.parse(work/'nuitka-report.xml')
    modules = {m.get('name'):m.get('kind') for m in doc.findall('.//module') if m.get('kind')}
    require(doc.find(".//plugin[@name='tauri-runtime-hardening'][@user_enabled='yes']") is not None,
            'SDK hardening was not enabled')
    require(modules.get('__main__')=='PythonMainModule', 'tauri_sidecar entry was not compiled as main module')
    for name in ('native_bridge','webui','agent','model_client','assistant_bridge','host_window','dictascript_dpapi',
                 'script_recorder','script_runtime','scriptgen','script_library','_dictascript_export',
                 'rpa_backend.uia','rpa_backend.desktop_ops','sensevoice_asr','tauri_runtime.app'):
        require(modules.get(name)=='CompiledPythonModule', 'Not a compiled application module: '+name)
    # macos_office is imported lazily only when sys.platform == "darwin";
    # the Windows engine never compiles it (the macOS PyInstaller build
    # bundles it explicitly via --hidden-import).
    expected_app = {src.stem for src, _ in inputs()
                    if src.parent==APP and src.name not in ('build_voice_exe.py','ui.py','tauri_sidecar.py',
                                                             'macos_office.py')}
    uncompiled = sorted(n for n in expected_app if modules.get(n)!='CompiledPythonModule')
    require(not uncompiled, 'Application modules missing from compiled code: '+', '.join(uncompiled))
    require(not {'webview','pythonnet','PyInstaller','nuitka','rpa_backend.ai','pynput'}.intersection(modules),
            'Unwanted modules in engine')
    if rust is not None:
        rust = Path(rust)
        require((work/'rust-inputs.json').is_file(), 'Missing Rust build receipt; run scripts/build_native.py')
        receipt = json.loads((work/'rust-inputs.json').read_text(encoding='utf-8'))
        require(receipt.get('inputs')==rust_inputs(), 'Rust host or frontend changed since cargo build; rebuild')
        for name in ('dictascript.exe','probe.exe','WebView2Loader.dll'):
            path = rust/name
            require(path.is_file() and digest(path)==(receipt.get('binaries') or {}).get(name),
                    'Rust build output changed or missing: '+name)
    print('PASS SDK hardening enabled and core modules compiled')


def release_destination(dest=None):
    target = Path(dest) if dest is not None else DEST
    target = target.absolute()
    require(not target.is_symlink() and target.resolve()==target, 'Unsafe release directory')
    dist = (ROOT/'dist').resolve()
    require(target.parent==dist and re.fullmatch(r'DictaScript-Native(?:-[A-Za-z0-9-]+)?',target.name),
            'Release destination must be dist/DictaScript-Native or dist/DictaScript-Native-<tag>')
    return target


def license_texts(output):
    folder = output / 'licenses'
    folder.mkdir()
    for name in ('LICENSE-MIT','LICENSE-APACHE'):
        shutil.copyfile(VENDOR/name,folder/('tauri-plugin-py-runtime-'+name))
        shutil.copyfile(SDK/name, folder/('tauri-runtime-sdk-'+name))
    packages = set()
    for req in ('requirements.txt','requirements-native.txt'):
        for line in (ROOT/req).read_text(encoding='utf8').splitlines():
            if '==' in line:
                packages.add(line.split('==',1)[0])
    index = []
    for name in sorted(packages-{'pywebview','pythonnet','clr-loader','bottle','proxy-tools'}):
        dist = metadata.distribution(name)
        count = 0
        for record in dist.files or ():
            if not record.name.upper().startswith(('LICENSE','NOTICE','COPYING','RUNTIME_LIBRARY_EXCEPTION')):
                continue
            source = Path(dist.locate_file(record))
            if (not source.is_file() or not source.resolve().is_relative_to(SITE.resolve())
                    or source.suffix.lower() not in ('','.txt','.md','.rst','.bsd','.mit','.apache','.rtf')):
                continue
            count += 1
            shutil.copyfile(source,folder/f'{name}-{count}-{record.name}')
        index.append(f'{name} {dist.version}: {count} license file(s) found')
    python = Path(sys.base_prefix)/'LICENSE.txt'
    if python.is_file():
        shutil.copyfile(python,folder/'Python-LICENSE.txt')
    index += ['', 'Rust dependency lock inventory (includes build-time and other platform dependencies):']
    lock = tomllib.loads((ROOT/'src-tauri/Cargo.lock').read_text(encoding='utf8'))
    cache = Path(os.environ.get('CARGO_HOME',Path.home()/'.cargo'))/'registry/src'
    for item in lock['package']:
        name = f"{item['name']}-{item['version']}"
        index.append(name)
        if 'source' not in item or not cache.is_dir():
            continue
        src = next((p/name for p in cache.iterdir() if (p/name).is_dir()), None)
        if not src: continue
        for p in src.iterdir():
            if p.name.upper().startswith(('LICENSE','COPYING','NOTICE')) and p.is_file() and p.resolve()==p:
                (folder/'rust'/name).mkdir(parents=True,exist_ok=True)
                shutil.copyfile(p,folder/'rust'/name/p.name)
    (folder/'inventory.txt').write_text('\n'.join(index)+'\n',encoding='utf8')


def include(directory,names):
    # Nuitka puts the ONNX DLL next to engine.exe. Do not also ship a redundant
    # wheel-path copy. Keep either if it is not byte-for-byte identical.
    path = Path(directory)
    if path.parts[-2:] == ('sherpa_onnx','lib') and 'onnxruntime.dll' in names:
        main = path.parents[1]/'onnxruntime.dll'
        if main.is_file() and digest(main) == digest(path/'onnxruntime.dll'):
            return {'onnxruntime.dll'}
    return set()


def verify(folder, rust):
    engine = folder/'engine/engine.exe'
    for name in ('DictaScript.exe','WebView2Loader.dll','engine/engine.exe','engine/python312.dll'):
        require((folder/name).is_file(), 'Missing component: '+name)
    for rel in DLLS:
        require((engine.parent/rel).is_file() or (engine.parent/Path(rel).name).is_file(), 'Missing native library: '+rel)
    for name in MODELS:
        rel = Path('models/sensevoice-int8')/name
        require(digest(ROOT/rel)==digest(engine.parent/rel), 'Missing or changed ASR asset: '+name)
    for path in folder.rglob('*'):
        require(path.absolute()==path.resolve() and path.suffix.lower() not in ('.py','.pyc','.pyo','.pdb','.wav','.key')
                and path.name.lower() not in ('settings.json','audit.jsonl','session.json','probe.exe'),
                'Unexpected package resource: '+path.name)
    with tempfile.TemporaryDirectory(prefix='ds-release-') as td:
        root = Path(td).resolve()
        env = isolated_env(root)
        def invoke(*args):
            r = subprocess.run(args, env=env,cwd=root,stdin=subprocess.DEVNULL, capture_output=True,timeout=120)
            require(r.returncode == 0, f'{Path(args[0]).name} check failed ({r.returncode}): {r.stderr[-400:]!r} {r.stdout[-320:]!r}')
            return json.loads(r.stdout.decode('utf-8-sig'))
        status = invoke(engine,'--cli','--self-check','--json')
        require(status['ok'] and status['standalone'] and status['asr_loaded'] and status['uia_loaded'] and not status['audio_input_opened'], 'Self-check failed')
        print('PASS isolated CLI self-check:',json.dumps(status,ensure_ascii=False),flush=True)
        probe = invoke(rust/'probe.exe',engine)
        require(probe['ok'] and probe['private_method_rejected'] and probe.get('wrong_window_rejected')
                and probe.get('pre_stop_turn_rejected') and probe['replay_executed']==1, 'Plugin probe failed')
        print('PASS Rust -> packaged sidecar -> preview and replay:',json.dumps(probe),flush=True)
        subprocess.run([sys.executable,'-I','-B',str(ROOT/'scripts/check_native_ipc.py'),'--engine',str(engine)],
                       cwd=root,env=env,stdin=subprocess.DEVNULL,check=True,timeout=120)


def publish(work, rust, dest=None):
    dest = release_destination(dest)
    check_compilation(work, rust)
    if dest.exists():
        marker = dest/MARKER
        require(marker.is_file() and marker.resolve()==marker and marker.read_bytes()==IDENTITY, 'Unrecognized existing release')
    dest.parent.mkdir(exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix='.native-',dir=dest.parent))
    shutil.copyfile(rust/'dictascript.exe',temp/'DictaScript.exe')
    shutil.copyfile(rust/'WebView2Loader.dll',temp/'WebView2Loader.dll')
    source = work/'compiled/tauri_sidecar.dist'
    require(source.resolve()==source and all(p.resolve()==p for p in source.rglob('*')), 'Linked engine artifact')
    shutil.copytree(source,temp/'engine',ignore=include)
    for doc in ('README.md','LICENSE','NOTICE','THIRD-PARTY-NOTICES.md'):
        shutil.copyfile(ROOT/doc,temp/doc)
    license_texts(temp)
    (temp/MARKER).write_bytes(IDENTITY)
    verify(temp,rust)
    for exe in ('DictaScript.exe','engine/engine.exe'):
        print(exe,'SHA256',digest(temp/exe))
    previous = None
    if dest.exists():
        previous = dest.with_name(dest.name+'.previous-'+uuid.uuid4().hex[:10])
        require(previous.resolve()==previous and not previous.exists(),'Unexpected backup path')
        dest.rename(previous)
    try:
        temp.rename(dest)
    except OSError:
        if previous and not dest.exists():
            previous.rename(dest)
        raise
    print('Published:',dest)
    return dest


if __name__=='__main__':
    for stream in (sys.stdout,sys.stderr):
        stream.reconfigure(encoding='utf8',errors='backslashreplace')
    parser = argparse.ArgumentParser()
    parser.add_argument('--work',type=Path,required=True)
    parser.add_argument('--rust',type=Path,required=True)
    parser.add_argument('--dest',type=Path,help='side-by-side target under dist (DictaScript-Native-*)')
    options = parser.parse_args()
    publish(options.work.resolve(strict=True),options.rust.resolve(strict=True),options.dest)
