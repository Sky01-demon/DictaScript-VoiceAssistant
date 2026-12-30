#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")" && pwd)"
if [[ -d "$ROOT/dist/DictaScript.app" ]]; then
  exec open "$ROOT/dist/DictaScript.app"
fi
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  export PYTHONPATH="$ROOT/desktop-agent:$ROOT/src-python"
  exec "$ROOT/.venv/bin/python" "$ROOT/desktop-agent/webui.py" "$@"
fi
echo "请先运行 ./build_macos.sh 初始化环境并编译 DictaScript.app"
exit 1
