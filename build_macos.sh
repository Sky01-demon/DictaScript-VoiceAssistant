#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
cd "$ROOT"

PYTHON_BIN="${PYTHON_BIN:-}"
if [[ -z "$PYTHON_BIN" ]]; then
  for cand in "$ROOT/.venv/bin/python" "/Users/ssd/.local/bin/python3.12" "$(command -v python3.12 || true)" "$(command -v python3 || true)"; do
    if [[ -n "$cand" && -x "$cand" ]]; then
      PYTHON_BIN="$cand"
      break
    fi
  done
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
    uv pip install --python "$VENV_PY" -r "$ROOT/requirements-macos.txt"
  else
    "$VENV_PY" -m pip install -r "$ROOT/requirements-macos.txt"
  fi
fi

echo "==> Bytecode compilation check"
"$VENV_PY" -m compileall -q desktop-agent src-python

echo "==> Running macOS compatibility tests"
PYTHONPATH="$ROOT/desktop-agent:$ROOT/src-python" DICTASCRIPT_KEYCHAIN_BACKEND=memory \
  "$VENV_PY" -m pytest desktop-agent/tests/test_macos_compat.py -q

MODEL_DATA_ARGS=()
if [ -f "$ROOT/models/sensevoice-int8/model.int8.onnx" ] && [ -f "$ROOT/models/sensevoice-int8/tokens.txt" ]; then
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

echo "==> Re-signing bundle (ad-hoc)"
codesign --force --deep --sign - "$ROOT/dist/DictaScript.app"

echo "==> Built: $ROOT/dist/DictaScript.app"
