# -*- coding: utf-8 -*-
"""Run the real build_macos.sh in a temp tree with a stub .venv/bin/python.

The stub records its arguments and fakes PyInstaller, so there is no install, no
network, no model download and no real app. PlistBuddy, xattr and codesign are
the real tools, working only on the fake bundle.
"""
from __future__ import annotations

import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

STUB = r"""#!/bin/bash
echo "$* [live=${DICTASCRIPT_LIVE_GUI_TESTS:-}]" >> "$STUB_LOG"
case "$1 $2" in
  "-c import sys; print"*) echo "$STUB_PY_VERSION" ;;
  "-c "*) exec "$REAL_PYTHON" "$@" ;;
  "- "*) cat > /dev/null ;;
  "-m PyInstaller")
    app=dist/DictaScript.app/Contents
    mkdir -p "$app/MacOS"
    printf '#!/bin/sh\n' > "$app/MacOS/DictaScript"
    chmod +x "$app/MacOS/DictaScript"
    cp "$STUB_PLIST" "$app/Info.plist" ;;
esac
"""


@unittest.skipUnless(sys.platform == "darwin", "macOS only")
class BuildScriptTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shutil.copy(REPO / "build_macos.sh", self.root)
        for name in ("LICENSE", "NOTICE"):
            (self.root / name).write_text(name, encoding="utf-8")
        self._version("7.8.9")
        plist = self.root / "stub.plist"
        plist.write_bytes(plistlib.dumps({
            "CFBundleExecutable": "DictaScript", "CFBundleIdentifier": "test.dictascript",
            "CFBundlePackageType": "APPL", "CFBundleShortVersionString": "0.0.0",
        }))
        python = self.root / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.write_text(STUB, encoding="utf-8")
        python.chmod(0o755)
        self.log = self.root / "calls.log"
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.root), "SKIP_INSTALL": "1",
            "STUB_LOG": str(self.log), "STUB_PLIST": str(plist), "STUB_PY_VERSION": "3.12",
            "REAL_PYTHON": sys.executable,
        }

    def _version(self, value):
        conf = self.root / "src-tauri/tauri.conf.json"
        conf.parent.mkdir(exist_ok=True)
        conf.write_text(json.dumps({"version": value}), encoding="utf-8")

    def _build(self, **env):
        return subprocess.run(["/bin/bash", "build_macos.sh"], cwd=self.root, env={**self.env, **env},
                              capture_output=True, text=True, timeout=60)

    def test_build_stamps_version_signs_and_stays_headless(self):
        res = self._build()
        self.assertEqual(res.returncode, 0, res.stderr)
        app = self.root / "dist/DictaScript.app"
        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        self.assertEqual(info["CFBundleShortVersionString"], "7.8.9")
        self.assertEqual(info["CFBundleVersion"], "7.8.9")
        self.assertIn("麦克风", info["NSMicrophoneUsageDescription"])
        self.assertTrue((app / "Contents/Resources/licenses/LICENSE").is_file())
        self.assertTrue((app / "Contents/_CodeSignature").is_dir())
        calls = self.log.read_text(encoding="utf-8").splitlines()
        tests = next(c for c in calls if c.startswith("-m pytest"))
        self.assertTrue(tests.endswith("[live=]"), tests)
        bundle = next(c for c in calls if c.startswith("-m PyInstaller"))
        self.assertIn("--icon", bundle)
        self.assertIn("models/sensevoice-int8:models/sensevoice-int8", bundle)

    def test_wrong_python_version_fails_before_doing_anything(self):
        res = self._build(STUB_PY_VERSION="3.9")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not Python 3.12", res.stderr)
        self.assertEqual(len(self.log.read_text(encoding="utf-8").splitlines()), 1)

    def test_missing_python_names_the_fix_and_creates_no_venv(self):
        shutil.rmtree(self.root / ".venv")
        res = self._build(PYTHON_BIN="/nonexistent/python")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("PYTHON_BIN=/path/to/python3.12", res.stderr)
        self.assertFalse((self.root / ".venv").exists())

    def test_invalid_version_stops_before_packaging(self):
        self._version("1.0-beta; rm")
        res = self._build()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("unexpected version", res.stderr)
        self.assertFalse((self.root / "dist").exists())


if __name__ == "__main__":
    unittest.main()
