#!/usr/bin/env python3
"""Package DictaScript for Windows x64 with the project .venv (no downloads).

The GUI and CLI share one _internal folder. Keep the entire DictaScript folder
when moving the package. Run build.ps1 -Install once on a clean checkout.
"""
from __future__ import annotations

import argparse
import hashlib
from importlib import metadata
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from uuid import uuid4

HERE = Path(__file__).resolve().parent
# -I keeps user packages/PYTHONPATH out of the build, including this script's
# own directory. Import just the local name constants; never import the agent.
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from app_icon import CLI_STEM, VOICE_NAME  # noqa: E402

REPO = HERE.parent
SRC_PYTHON = REPO / "src-python"
VENV = REPO / ".venv"
PYTHON = VENV / "Scripts" / "python.exe"
SITE = VENV / "Lib" / "site-packages"
# Same version source as build_macos.sh and scripts/build_installer.py.
VERSION = json.loads((REPO / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))["version"]
PACKAGE_DIR = VOICE_NAME
DEFAULT_BUILD_ROOT = REPO / "build"
DEFAULT_STAGE = REPO / "dist" / PACKAGE_DIR
MODEL_PATH = Path("models/sensevoice-int8")
MODEL_FILES = ("model.int8.onnx", "tokens.txt", "silero_vad.onnx")
BACKEND = ("common", "sysops", "procops", "desktop_ops", "uia", "windows", "screen_overlay")
NOTICES = ("LICENSE", "NOTICE", "THIRD-PARTY-NOTICES.md", "README.md")
MARKER = ".dictascript-package"
MARKER_BYTES = b"DictaScript Windows onedir v1\n"

# Only these project resources can enter the payload. In particular, never
# collect an entire web, model, source, user profile or recordings directory.
DATA_FILES = (
    (HERE / "web/index.html", "web"),
    (HERE / "web/voice-assistant.png", "web"),
    (HERE / "assets/voice-assistant.ico", "assets"),
    (HERE / "assets/voice-assistant.png", "assets"),
    (HERE / "script_runtime.py", "."),  # trusted template for exported replay scripts
    *((REPO / MODEL_PATH / name, MODEL_PATH.as_posix()) for name in MODEL_FILES),
)
NATIVE_FILES = (
    "_sounddevice_data/portaudio-binaries/libportaudio64bit.dll",
    "uiautomation/bin/UIAutomationClient_VC140_X64.dll",
    "sherpa_onnx/lib/onnxruntime.dll",
    "sherpa_onnx/lib/sherpa-onnx-c-api.dll",
    "sherpa_onnx/lib/sherpa-onnx-cxx-api.dll",
    "pythonnet/runtime/Python.Runtime.dll",
    "clr_loader/ffi/dlls/amd64/ClrLoader.dll",
    "webview/lib/Microsoft.Web.WebView2.Core.dll",
    "webview/lib/Microsoft.Web.WebView2.WinForms.dll",
    "webview/lib/runtimes/win-x64/native/WebView2Loader.dll",
)
# PyInstaller only warns about some missing modules; fail before producing
# an unusable release. Probe top-level names only (no UI/COM imports).
REQUIRED_MODULES = (
    "PIL", "numpy", "tkinter", "_tkinter", "sounddevice", "_sounddevice", "webrtcvad", "_webrtcvad",
    "sherpa_onnx", "webview", "clr", "pythonnet", "clr_loader", "cffi", "_cffi_backend",
    "comtypes", "uiautomation", "win32com", "pythoncom", "pywintypes",
)
HIDDEN_IMPORTS = (
    *(f"rpa_backend.{name}" for name in BACKEND),
    "script_runtime", "webview.platforms.winforms", "webview.platforms.edgechromium",
    "clr", "pythonnet", "clr_loader", "comtypes.client", "uiautomation",
    "win32com.client", "pythoncom", "pywintypes", "_sounddevice_data",
    "sounddevice", "webrtcvad", "sherpa_onnx.lib._sherpa_onnx", "tkinter.font",
)
EXCLUDES = (
    "PyInstaller", "_pyinstaller_hooks_contrib", "altgraph", "pefile", "win32ctypes",
    "setuptools", "pkg_resources", "pip", "wheel", "playwright", "cv2", "imageio_ffmpeg",
    "pynput", "comtypes.test", "webview.platforms.android", "webview.platforms.cocoa",
    "webview.platforms.gtk", "webview.platforms.qt",
)

SPEC_TEMPLATE = '''
from PyInstaller.utils.win32.versioninfo import (
    VSVersionInfo, FixedFileInfo, StringFileInfo, StringTable, StringStruct, VarFileInfo, VarStruct,
)


def windows_version(stem):
    fields = {
        'CompanyName': GUI_NAME, 'ProductName': GUI_NAME,
        'FileDescription': stem, 'InternalName': stem, 'OriginalFilename': stem + '.exe',
        'FileVersion': VERSION, 'ProductVersion': VERSION,
    }
    parts = tuple(map(int, VERSION.split('.'))) + (0,)
    tables = [StringTable(lang, [StringStruct(k, v) for k, v in fields.items()])
              for lang in ('080404B0', '040904B0')]
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=parts, prodvers=parts, fileType=1, OS=0x40004),
        kids=[StringFileInfo(tables), VarFileInfo([VarStruct('Translation', [2052, 1200, 1033, 1200])])],
    )


a = Analysis([ENTRY], pathex=PATHS, binaries=BINARIES, datas=DATAS,
             hiddenimports=HIDDEN_IMPORTS, excludes=EXCLUDES)
pyz = PYZ(a.pure)


def executable(stem, console):
    return EXE(pyz, a.scripts, [], exclude_binaries=True, name=stem,
               version=windows_version(stem), icon=ICON, console=console,
               strip=False, upx=False, contents_directory='_internal')


gui = executable(GUI_NAME, False)
cli = executable(CLI_NAME, True)
coll = COLLECT(gui, cli, a.binaries, a.datas, strip=False, upx=False, name=GUI_NAME)
'''


def render_spec() -> str:
    # repr supplies Python literals even for paths containing spaces, quotes
    # and non-ASCII characters. No user-provided path is executable spec text.
    values = {
        "GUI_NAME": VOICE_NAME, "CLI_NAME": CLI_STEM, "VERSION": VERSION,
        "ENTRY": str(HERE / "agent.py"), "ICON": str(HERE / "assets/voice-assistant.ico"),
        "PATHS": [str(HERE), str(SRC_PYTHON)],
        "DATAS": [(str(p), dest) for p, dest in DATA_FILES],
        "BINARIES": [(str(SITE / p), Path(p).parent.as_posix()) for p in NATIVE_FILES],
        "HIDDEN_IMPORTS": list(HIDDEN_IMPORTS), "EXCLUDES": list(EXCLUDES),
    }
    return "".join(f"{k} = {v!r}\n" for k, v in values.items()) + SPEC_TEMPLATE


def require_files(files) -> None:
    for path in files:
        if not path.is_file() or not path.stat().st_size:
            raise ValueError(f"Missing or empty required file: {path}")


def check_inputs(pyi_lib: Path | None) -> None:
    if (sys.version_info[:2] != (3, 12) or sysconfig.get_platform() != "win-amd64"
            or Path(sys.prefix).resolve() != VENV.resolve()):
        raise ValueError(f"Use 64-bit Windows Python 3.12 from {PYTHON}, or run build.ps1 -Install")
    if pyi_lib and os.pathsep in str(pyi_lib):
        raise ValueError("--pyi-lib takes exactly one directory")
    missing = [name for name in REQUIRED_MODULES if find_spec(name) is None]
    if missing:
        raise ValueError(f"Missing runtime modules: {', '.join(missing)}; check Tcl/Tk and requirements.txt")
    backend = SRC_PYTHON / "rpa_backend"
    require_files([PYTHON, HERE / "agent.py", backend / "__init__.py",
                   (pyi_lib or SITE) / "PyInstaller/__main__.py"])
    require_files(backend / f"{name}.py" for name in BACKEND)
    require_files(SITE / name for name in NATIVE_FILES)
    resources = [src for src, _ in DATA_FILES] + [REPO / name for name in NOTICES]
    require_files(resources)
    for src in resources:
        if src.resolve() != src:
            raise ValueError(f"Bundle resources cannot be links: {src}")


def build_env(job: Path, pyi_lib: Path | None) -> dict[str, str]:
    # Ignore the caller's venv, Python path, model overrides and credentials.
    env = {k: v for k, v in os.environ.items() if k.upper() in {
        "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "SYSTEMDRIVE", "PROGRAMDATA",
        "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "TEMP", "TMP",
    }}
    system = Path(os.environ["SystemRoot"])
    env.update(
        PATH=os.pathsep.join(map(str, (PYTHON.parent, Path(sys.base_prefix), system / "System32", system))),
        VIRTUAL_ENV=str(VENV), PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1",
        PYTHONIOENCODING="utf-8", PYINSTALLER_CONFIG_DIR=str(job / "cache"),
    )
    if pyi_lib is not None:
        env["PYTHONPATH"] = str(pyi_lib)
    return env


def verify_bundle(folder: Path) -> None:
    internal = folder / "_internal"
    require_files(folder / (name + ".exe") for name in (VOICE_NAME, CLI_STEM))
    require_files(internal / dest / src.name for src, dest in DATA_FILES)
    require_files(internal / name for name in (*NATIVE_FILES, "webview/js/api.js"))


def check_destination(target: Path) -> None:
    # Never let a junction/symlink redirect an update. Only replace a previous
    # release produced here, and even then retain it under a unique backup name.
    if target.name != PACKAGE_DIR or target.resolve() != target or target.is_symlink() or target.is_junction():
        raise ValueError(f"Unsafe package destination: {target}")
    if target.exists():
        marker = target / MARKER
        if (not marker.is_file() or marker.is_symlink() or marker.stat().st_size != len(MARKER_BYTES)
                or marker.read_bytes() != MARKER_BYTES):
            raise ValueError(f"Not a DictaScript build; move the directory aside first: {target}")


def publish(new: Path, target: Path) -> None:
    check_destination(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if target.exists():
        backup = target.with_name(f"{PACKAGE_DIR}.previous-{uuid4().hex[:12]}")
        target.rename(backup)
        print(f"Previous package retained: {backup}", flush=True)
    try:
        new.rename(target)
    except OSError:
        if backup is not None and not target.exists():
            backup.rename(target)
        raise
    print(f"Package: {target}", flush=True)


def collect_licenses(folder: Path) -> None:
    """Copy license texts only, never the entire development environment or RECORD."""
    dest = folder / 'licenses'
    dest.mkdir()
    index = []
    dist_names = [line.split('==')[0] for line in (REPO/'requirements.txt').read_text(encoding='utf8').splitlines() if '==' in line]
    for name in [*dist_names, 'PyInstaller']:
        try:
            dist = metadata.distribution(name)
        except metadata.PackageNotFoundError:
            index.append(name + ': no local distribution metadata')
            continue
        copied = 0
        for record in dist.files or ():
            if not record.name.upper().startswith(('LICENSE','NOTICE','COPYING')):
                continue
            source = Path(dist.locate_file(record))
            if (not source.is_file() or not source.resolve().is_relative_to(SITE.resolve())
                    or source.suffix.lower() not in ('', '.txt', '.md', '.rst', '.bsd', '.mit')):
                continue
            copied += 1
            shutil.copyfile(source, dest / f'{name}-{copied}-{record.name}')
        index.append(f'{name} {dist.version}: {copied} license file(s) found')
    python_license = Path(sys.base_prefix) / 'LICENSE.txt'
    if python_license.is_file():
        shutil.copyfile(python_license, dest / 'Python-LICENSE.txt')
    (dest/'inventory.txt').write_text('\n'.join(index)+'\n',encoding='utf-8')


def build(root: Path, pyi_lib: Path | None, stage: bool) -> int:
    check_inputs(pyi_lib)
    output = root / "dist" / PACKAGE_DIR
    check_destination(output)
    if root.is_relative_to(DEFAULT_STAGE):
        raise ValueError("--build-root must be outside the released DictaScript folder")
    if stage and output != DEFAULT_STAGE:
        check_destination(DEFAULT_STAGE)
        if DEFAULT_STAGE.is_relative_to(output):
            raise ValueError("Build output must not overlap the release directory; choose another --build-root")
    root.mkdir(parents=True, exist_ok=True)
    # Never pass a pre-existing directory to PyInstaller COLLECT. Leave the
    # private spec, work files and warnings in place for diagnostics.
    job = Path(tempfile.mkdtemp(prefix="job-", dir=root))
    spec = job / f"{PACKAGE_DIR}.spec"
    spec.write_text(render_spec(), encoding="utf-8")
    cmd = [str(PYTHON), "-B", "-s", "-P", "-m", "PyInstaller", "--distpath", str(job / "dist"),
           "--workpath", str(job / "work"), str(spec)]
    print(f"Building {PACKAGE_DIR} {VERSION}: {spec}", flush=True)
    result = subprocess.run(cmd, cwd=job, env=build_env(job, pyi_lib))
    if result.returncode:
        return result.returncode
    new = job / "dist" / PACKAGE_DIR
    verify_bundle(new)
    for name in NOTICES:
        shutil.copyfile(REPO / name, new / name)
    collect_licenses(new)
    (new / MARKER).write_bytes(MARKER_BYTES)
    publish(new, output)
    if stage and output != DEFAULT_STAGE:
        # Stage next to the target so the final rename stays on one volume.
        DEFAULT_STAGE.parent.mkdir(parents=True, exist_ok=True)
        incoming = DEFAULT_STAGE.with_name(f".{PACKAGE_DIR}.incoming-{uuid4().hex[:12]}")
        shutil.copytree(output, incoming)
        verify_bundle(incoming)
        publish(incoming, DEFAULT_STAGE)
    for stem in (VOICE_NAME, CLI_STEM):
        exe = output / f"{stem}.exe"
        with exe.open("rb") as f:
            print(f"{exe.name} SHA256={hashlib.file_digest(f, 'sha256').hexdigest()}")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--build-root", type=Path, default=DEFAULT_BUILD_ROOT,
                    help="Work directory; output: <build-root>/dist/DictaScript (default: project/build)")
    ap.add_argument("--no-stage", action="store_true", help="Do not also publish to project/dist/DictaScript")
    ap.add_argument("--pyi-lib", type=Path, help="Optional trusted folder containing PyInstaller and its dependencies")
    args = ap.parse_args(argv)
    try:
        return build(args.build_root.resolve(), args.pyi_lib.resolve() if args.pyi_lib else None, not args.no_stage)
    except (ValueError, OSError) as exc:
        print(f"DictaScript build failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
