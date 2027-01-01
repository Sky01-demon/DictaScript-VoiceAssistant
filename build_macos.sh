#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

die() { echo "ERROR: $*" >&2; exit 1; }

[[ "$(uname -s)" == "Darwin" ]] || die "build_macos.sh must run on macOS"

# pyproject.toml and the hash-locked requirements target exactly this version.
PY_VERSION="3.12"
is_supported_python() {
  [[ "$("$1" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)" == "$PY_VERSION" ]]
}

VENV_PY="$ROOT/.venv/bin/python"
if [[ ! -d "$ROOT/.venv" ]]; then
  PYTHON_BIN="${PYTHON_BIN:-$(command -v "python$PY_VERSION" || command -v python3 || true)}"
  if [[ -n "$PYTHON_BIN" ]] && is_supported_python "$PYTHON_BIN"; then
    echo "==> Creating .venv with $PYTHON_BIN"
    if command -v uv >/dev/null 2>&1; then
      uv venv --python "$PYTHON_BIN" "$ROOT/.venv"
    else
      "$PYTHON_BIN" -m venv "$ROOT/.venv"
    fi
  else
    die "Python $PY_VERSION is required (found: ${PYTHON_BIN:-none}); set PYTHON_BIN=/path/to/python$PY_VERSION"
  fi
fi
is_supported_python "$VENV_PY" || die "$ROOT/.venv is missing or not Python $PY_VERSION; remove it and re-run"

if [[ "${SKIP_INSTALL:-0}" != "1" ]]; then
  echo "==> Installing macOS dependencies"
  if command -v uv >/dev/null 2>&1; then
    uv pip install --python "$VENV_PY" --require-hashes -r "$ROOT/requirements-macos.txt"
  else
    "$VENV_PY" -m pip install --require-hashes -r "$ROOT/requirements-macos.txt"
  fi
fi

echo "==> Bytecode compilation check"
"$VENV_PY" -m compileall -q desktop-agent src-python

# Headless by default. Set DICTASCRIPT_LIVE_GUI_TESTS=1 to also run the tests that
# move real windows, open a test window and write to the login Keychain.
echo "==> Running macOS tests"
PYTHONPATH="$ROOT/desktop-agent:$ROOT/src-python" DICTASCRIPT_KEYCHAIN_BACKEND=memory \
  "$VENV_PY" -m pytest desktop-agent/tests/test_macos_*.py -q

echo "==> Verifying offline model SHA-256 hashes (all 3 files)"
"$VENV_PY" - "$ROOT" <<'PYEOF'
import sys
from pathlib import Path
root = Path(sys.argv[1])
sys.path.insert(0, str(root / "scripts"))
import download_models as dm
out_dir = root / "models" / "sensevoice-int8"
for name, expected in dm.EXPECTED_SHA256.items():
    f = out_dir / name
    if not f.is_file() or f.stat().st_size == 0:
        raise SystemExit(f"ERROR: missing or empty model file: {f}\nRun: .venv/bin/python scripts/download_models.py")
    got = dm.sha256_file(f)
    if got != expected:
        raise SystemExit(f"ERROR: SHA-256 mismatch for {name}: got {got[:16]}... expected {expected[:16]}...")
    print(f"  [ok] {name}: {f.stat().st_size:,} bytes")
PYEOF

# Same version source as the Windows installer (scripts/build_installer.py).
APP_VERSION="$("$VENV_PY" -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["version"])' "$ROOT/src-tauri/tauri.conf.json")"
[[ "$APP_VERSION" =~ ^[0-9]+(\.[0-9]+){1,2}$ ]] || die "unexpected version in src-tauri/tauri.conf.json: $APP_VERSION"

echo "==> Building macOS DictaScript.app $APP_VERSION with PyInstaller"
rm -rf "$ROOT/build/DictaScript" "$ROOT/dist/DictaScript" "$ROOT/dist/DictaScript.app"
"$VENV_PY" -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --onedir \
  --name DictaScript \
  --osx-bundle-identifier com.dictascript.voiceassistant \
  --icon "$ROOT/desktop-agent/assets/voice-assistant.png" \
  --paths "$ROOT/desktop-agent" \
  --paths "$ROOT/src-python" \
  --add-data "$ROOT/desktop-agent/web:web" \
  --add-data "$ROOT/desktop-agent/assets:assets" \
  --add-data "$ROOT/models/sensevoice-int8:models/sensevoice-int8" \
  --hidden-import macos_platform \
  --hidden-import macos_ax \
  --hidden-import macos_office \
  --hidden-import ApplicationServices \
  --hidden-import docx \
  --hidden-import openpyxl \
  --hidden-import rpa_backend \
  --hidden-import rpa_backend.common \
  --hidden-import rpa_backend.screen_overlay \
  --hidden-import rpa_backend.windows \
  --hidden-import rpa_backend.desktop_ops \
  --hidden-import rpa_backend.uia \
  --hidden-import rpa_backend.macos_ax \
  --hidden-import rpa_backend.platform_utils \
  --hidden-import rpa_backend.procops \
  --hidden-import rpa_backend.sysops \
  --hidden-import webview.platforms.cocoa \
  --hidden-import Quartz \
  --hidden-import sherpa_onnx \
  --hidden-import sounddevice \
  --hidden-import webrtcvad \
  --exclude-module tkinter.test \
  --exclude-module pytest \
  --exclude-module win32com \
  --exclude-module uiautomation \
  --exclude-module pythonnet \
  "$ROOT/desktop-agent/webui.py"

echo "==> Patching Info.plist (version + privacy usage descriptions)"
PLIST="$ROOT/dist/DictaScript.app/Contents/Info.plist"
set_plist_string() {
  /usr/libexec/PlistBuddy -c "Delete :$1" "$PLIST" >/dev/null 2>&1 || true
  /usr/libexec/PlistBuddy -c "Add :$1 string $2" "$PLIST"
}
# PyInstaller's command line cannot set the version and writes 0.0.0.
set_plist_string CFBundleShortVersionString "$APP_VERSION"
set_plist_string CFBundleVersion "$APP_VERSION"
set_plist_string NSMicrophoneUsageDescription "DictaScript 需要访问麦克风以录制你的语音指令。"
set_plist_string NSAppleEventsUsageDescription "DictaScript 需要控制其他应用以执行自动化操作。"
set_plist_string NSAudioCaptureUsageDescription "DictaScript 需要采集系统音频以进行语音识别。"

echo "==> Bundling license texts into the .app"
LIC_DIR="$ROOT/dist/DictaScript.app/Contents/Resources/licenses"
mkdir -p "$LIC_DIR"
for f in LICENSE NOTICE THIRD-PARTY-NOTICES.md; do
  [ -f "$ROOT/$f" ] && cp "$ROOT/$f" "$LIC_DIR/"
done
for f in "$ROOT"/third-party-models/*.txt; do
  [ -f "$f" ] && cp "$f" "$LIC_DIR/"
done
[ -f "$ROOT/third-party-models/README.md" ] && cp "$ROOT/third-party-models/README.md" "$LIC_DIR/third-party-models-README.md"
# 第三方 Python 发行包的许可文本（从构建用 .venv 的 dist-info 复制）
TP_DIR="$LIC_DIR/third-party"
mkdir -p "$TP_DIR"
"$VENV_PY" - "$ROOT/.venv" "$TP_DIR" <<'PYEOF'
import sys
from importlib import metadata
from pathlib import Path
out = Path(sys.argv[2])
lines = []
for dist in sorted(metadata.distributions(), key=lambda d: (d.metadata["Name"] or "").lower()):
    name = dist.metadata["Name"] or "unknown"
    copied = []
    for f in dist.files or []:
        fn = Path(str(f)).name.upper()
        if ".dist-info" in str(f) and (fn.startswith("LICENSE") or fn.startswith("LICENCE") or fn.startswith("COPYING") or fn.startswith("NOTICE")):
            src = Path(dist.locate_file(f))
            if src.is_file():
                dst_dir = out / f"{name}-{dist.version}"
                dst_dir.mkdir(parents=True, exist_ok=True)
                (dst_dir / Path(str(f)).name).write_bytes(src.read_bytes())
                copied.append(Path(str(f)).name)
    lines.append(f"{name}=={dist.version}\t" + (", ".join(copied) if copied else "NO LICENSE FILE FOUND"))
(out / "inventory.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
PYEOF

# An ad-hoc signature changes on every build, so macOS asks again for Accessibility,
# Microphone and Keychain access. Set CODESIGN_IDENTITY to a certificate to keep them.
CODESIGN_IDENTITY="${CODESIGN_IDENTITY:--}"
echo "==> Re-signing bundle (identity: $CODESIGN_IDENTITY)"
# Extended attributes (Finder info, iCloud Drive) make codesign refuse the bundle.
/usr/bin/xattr -cr "$ROOT/dist/DictaScript.app"
/usr/bin/codesign --force --deep --sign "$CODESIGN_IDENTITY" "$ROOT/dist/DictaScript.app"
/usr/bin/codesign --verify --deep --strict "$ROOT/dist/DictaScript.app"

echo "==> Built: $ROOT/dist/DictaScript.app ($APP_VERSION)"
