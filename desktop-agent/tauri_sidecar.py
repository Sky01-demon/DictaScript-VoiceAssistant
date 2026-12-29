"""DictaScript native entry. The Rust supervisor owns stdin/stdout except in explicit CLI mode."""
from __future__ import annotations

from pathlib import Path
import os
import sys


def main(argv):
    if '__compiled__' not in globals():
        here = Path(__file__).resolve().parent
        root = here.parent
        sys.path[:0] = [str(here), str(root / 'src-python'), str(root / 'vendor/tauri-plugin-py-runtime/python-sdk')]
    if argv and argv[0] == '--cli':
        # Keep the CLI on the same compiled implementation without initializing
        # the IPC engine / Pydantic for a one-shot command.
        from agent import main as cli
        args = argv[1:]
        if not args or '--ui' in args or '--legacy-ui' in args:
            print('使用 DictaScript.exe 打开浮窗；命令行用 engine.exe --cli --help。', file=sys.stderr)
            return 2
        return cli(args)
    if argv or sys.stdin is None or sys.stdin.isatty():
        return 2
    os.environ['TAURI_RUNTIME_DEBUG'] = '0'
    import tauri_runtime
    app = tauri_runtime.App(max_workers=8)
    from native_bridge import install
    install(app)
    app.run()


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
