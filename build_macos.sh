#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  for cand in "$ROOT/.venv/bin/python" "$(command -v python3.12 || true)" "$(command -v python3 || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      PYTHON_BIN="$cand"
      break
    fi
  done
fi
if [[ -z "$PYTHON_BIN" ]]; then
  echo "ERROR: no python3.12 / python3 found; set PYTHON_BIN=/path/to/python3.12" >&2
  exit 1
fi

if [[ ! -d "$ROOT/.venv" ]]; then
  echo "==> Creating .venv with $PYTHON_BIN"
  if command -v uv >/dev/null 2>&1; then
    uv venv --python "$PYTHON_BIN" "$ROOT/.venv"
  else
    "$PYTHON_BIN" -m venv "$ROOT/.venv"
  fi
fi

VENV_PY="$ROOT/.venv/bin/python"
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

echo "==> Running macOS compatibility + tool registry tests"
PYTHONPATH="$ROOT/desktop-agent:$ROOT/src-python" DICTASCRIPT_KEYCHAIN_BACKEND=memory \
  "$VENV_PY" -m pytest desktop-agent/tests/test_macos_compat.py desktop-agent/tests/test_macos_tool_registry.py desktop-agent/tests/test_macos_review_c7994af.py -q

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
        raise SystemExit(f"ERROR: missing or empty model file: {f}")
    got = dm.sha256_file(f)
    if got != expected:
        raise SystemExit(f"ERROR: SHA-256 mismatch for {name}: got {got[:16]}... expected {expected[:16]}...")
    print(f"  [ok] {name}: {f.stat().st_size:,} bytes")
PYEOF

MODEL_DATA_ARGS=()
if [ -f "$ROOT/models/sensevoice-int8/model.int8.onnx" ] && [ -f "$ROOT/models/sensevoice-int8/tokens.txt" ] && [ -f "$ROOT/models/sensevoice-int8/silero_vad.onnx" ]; then
  echo "==> Bundling local offline SenseVoice + Silero VAD models into .app"
  MODEL_DATA_ARGS+=(--add-data "$ROOT/models/sensevoice-int8:models/sensevoice-int8")
fi

echo "==> Building macOS DictaScript.app bundle with PyInstaller"
rm -rf "$ROOT/build/DictaScript" "$ROOT/dist/DictaScript" "$ROOT/dist/DictaScript.app"
"$VENV_PY" -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --onedir \
  --name DictaScript \
  --osx-bundle-identifier com.dictascript.voiceassistant \
  --paths "$ROOT/desktop-agent" \
  --paths "$ROOT/src-python" \
  --add-data "$ROOT/desktop-agent/web:web" \
  --add-data "$ROOT/desktop-agent/assets:assets" \
  ${MODEL_DATA_ARGS[@]+"${MODEL_DATA_ARGS[@]}"} \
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

echo "==> Patching Info.plist privacy usage descriptions"
PLIST="$ROOT/dist/DictaScript.app/Contents/Info.plist"
/usr/libexec/PlistBuddy -c "Delete :NSMicrophoneUsageDescription" "$PLIST" >/dev/null 2>&1 || true
/usr/libexec/PlistBuddy -c "Add :NSMicrophoneUsageDescription string DictaScript 需要访问麦克风以录制你的语音指令。" "$PLIST"
/usr/libexec/PlistBuddy -c "Delete :NSAppleEventsUsageDescription" "$PLIST" >/dev/null 2>&1 || true
/usr/libexec/PlistBuddy -c "Add :NSAppleEventsUsageDescription string DictaScript 需要控制其他应用以执行自动化操作。" "$PLIST"
/usr/libexec/PlistBuddy -c "Delete :NSAudioCaptureUsageDescription" "$PLIST" >/dev/null 2>&1 || true
/usr/libexec/PlistBuddy -c "Add :NSAudioCaptureUsageDescription string DictaScript 需要采集系统音频以进行语音识别。" "$PLIST"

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

echo "==> Re-signing bundle (ad-hoc)"
/usr/bin/codesign --force --deep --sign - "$ROOT/dist/DictaScript.app"

echo "==> Built: $ROOT/dist/DictaScript.app"
