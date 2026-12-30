"""Build the unsigned per-user Windows installer and portable ZIP for a published package.

Usage (from the repository root, after scripts/build_native.py):
    .venv\\Scripts\\python.exe -I -B scripts\\build_installer.py --package dist\\DictaScript-Native --out dist\\release
"""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
THIRD_PARTY_MODELS = ROOT / "third-party-models"
MODEL_HASHES = {
    "engine/models/sensevoice-int8/model.int8.onnx":
        "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
    "engine/models/sensevoice-int8/tokens.txt":
        "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
    "engine/models/sensevoice-int8/silero_vad.onnx":
        "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
}
def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def csc() -> Path:
    candidate = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    if not candidate.is_file():
        raise SystemExit("C# compiler csc.exe was not found. Windows .NET Framework 4.x is required.")
    return candidate


def run(args: list[str], **kwargs) -> None:
    print("RUN", " ".join(args[:6]), "...", flush=True)
    subprocess.run(args, check=True, **kwargs)


def private_patterns() -> tuple[str, ...]:
    """Load deployment-specific privacy markers outside the public source tree.

    Maintainers keep one marker per line in the git-ignored
    ``.qa/private-patterns.txt`` (or pass ``DICTASCRIPT_PRIVATE_PATTERNS`` /
    ``DICTASCRIPT_PRIVATE_PATTERNS_FILE``).  Public checkouts have no private
    markers and still print a clear scan result.
    """
    raw = os.environ.get("DICTASCRIPT_PRIVATE_PATTERNS", "")
    patterns = [line.strip() for line in raw.splitlines() if line.strip()]
    file_value = os.environ.get("DICTASCRIPT_PRIVATE_PATTERNS_FILE", "").strip()
    paths = [Path(file_value)] if file_value else [ROOT / ".qa" / "private-patterns.txt"]
    for path in paths:
        try:
            if path.is_file():
                patterns.extend(line.strip() for line in path.read_text(encoding="utf-8").splitlines()
                                if line.strip())
        except OSError:
            pass
    return tuple(dict.fromkeys(patterns))


def scan_private(stage: Path) -> None:
    patterns = private_patterns()
    hits: list[str] = []
    for p in stage.rglob("*"):
        if not p.is_file():
            continue
        data = p.read_bytes()
        rel = p.relative_to(stage).as_posix()
        for marker in patterns:
            found = marker.encode("utf-8") in data or marker.encode("utf-16-le") in data
            if not found and marker.isascii():
                found = marker.lower().encode("utf-8") in data.lower()
            if found:
                hits.append(f"{rel}: {marker}")
    if hits:
        raise SystemExit("Privacy scan failed:\n" + "\n".join(hits[:30]))
    suffix = f" ({len(patterns)} local markers)" if patterns else " (no local markers configured)"
    print("PASS release privacy scan" + suffix, flush=True)


def make_payload_zip(stage: Path, destination: Path) -> None:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                z.write(p, p.relative_to(stage).as_posix())


def make_portable_zip(stage: Path, destination: Path, top: str) -> None:
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED, allowZip64=True) as z:
        for p in sorted(stage.rglob("*")):
            if p.is_file():
                z.write(p, top + "/" + p.relative_to(stage).as_posix())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--package", type=Path, default=ROOT / "dist/DictaScript-Native")
    ap.add_argument("--out", type=Path, default=ROOT / "dist/release")
    ap.add_argument("--version", default="1.0.4")
    opt = ap.parse_args()
    package, out = opt.package.resolve(strict=True), opt.out.resolve()
    version = opt.version
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise SystemExit("--version must be numeric X.Y.Z")
    for required in ("DictaScript.exe", "engine/engine.exe", "README.md", "LICENSE", "NOTICE", "THIRD-PARTY-NOTICES.md"):
        if not (package / required).is_file():
            raise SystemExit(f"package is incomplete: {required}")
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=".installer-", dir=out))
    try:
        stage = work / "package"
        shutil.copytree(package, stage, ignore=shutil.ignore_patterns("DictaScript.exe.WebView2", ".dictascript-native", "settings.json", "audit.jsonl", "*.log"))
        shutil.copytree(THIRD_PARTY_MODELS, stage / "third-party-models")
        for rel, expected in MODEL_HASHES.items():
            p = stage / rel
            if not p.is_file():
                raise SystemExit(f"release model asset missing: {rel}")
            actual = sha256(p)
            if actual != expected:
                raise SystemExit(f"model hash changed for {rel}: {actual}")
        scan_private(stage)
        uninstaller = work / "uninstall.exe"
        run([str(csc()), "/nologo", "/target:winexe", "/optimize+", "/platform:x64",
             f"/out:{uninstaller}", str(ROOT / "installer/Uninstaller.cs"), str(ROOT / "installer/Common.cs")])
        payload = work / "payload.zip"
        make_payload_zip(stage, payload)
        print(f"payload.zip {payload.stat().st_size / 1048576:.1f} MiB", flush=True)
        setup_name = f"DictaScript-VoiceAssistant-{version}-windows-x64-setup.exe"
        setup = out / setup_name
        icon = ROOT / "desktop-agent/assets/voice-assistant.ico"
        run([str(csc()), "/nologo", "/target:winexe", "/optimize+", "/platform:x64",
             "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll",
             f"/win32icon:{icon}",
             f"/resource:{payload},DictaScript.Payload.zip",
             f"/resource:{uninstaller},DictaScript.Uninstaller.exe",
             f"/out:{setup}",
             str(ROOT / "installer/Setup.cs"), str(ROOT / "installer/Common.cs")])
        portable_name = f"DictaScript-VoiceAssistant-{version}-windows-x64-portable.zip"
        portable = out / portable_name
        make_portable_zip(stage, portable, f"DictaScript-VoiceAssistant-{version}")
        sums = out / "SHA256SUMS.txt"
        sums.write_text(f"{sha256(setup)}  {setup_name}\n{sha256(portable)}  {portable_name}\n", encoding="utf-8")
        for p in (setup, portable):
            print(f"BUILT {p.name} {p.stat().st_size / 1048576:.1f} MiB sha256={sha256(p)}", flush=True)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
