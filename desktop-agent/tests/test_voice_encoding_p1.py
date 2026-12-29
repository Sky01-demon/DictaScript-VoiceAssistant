#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""P1 regression: CLI/replay JSON and help must be UTF-8 even when the Windows
console default code page is cp936 and PYTHONUTF8/PYTHONIOENCODING are unset."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scriptgen  # noqa: E402


def _clean_env(tmp: Path) -> dict:
    env = os.environ.copy()
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    env["PYTHONUTF8"] = "0"
    env["DICTASCRIPT_CONFIG"] = str(tmp / "no-such-config.json")
    env["DICTASCRIPT_DATA"] = str(tmp / "agent-data")
    return env


class VoiceEncodingTests(unittest.TestCase):
    def setUp(self):
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="voice-encoding-")
        self.tmp = Path(self.tmp_obj.name)
        self.env = _clean_env(self.tmp)

    def tearDown(self):
        self.tmp_obj.cleanup()

    def test_agent_json_stdout_is_valid_utf8_without_pythonutf8(self):
        r = subprocess.run([sys.executable, str(ROOT / "agent.py"), "--json", "等待 200 毫秒"],
                           cwd=str(ROOT), env=self.env, capture_output=True, timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-800:])
        text = r.stdout.decode("utf-8")  # must not raise
        rows = [json.loads(line) for line in text.splitlines() if line.strip().startswith("{")]
        self.assertTrue(rows and rows[-1].get("ok"), text[-500:])
        self.assertEqual(rows[-1].get("route"), "fast")
        self.assertIn("等待", rows[-1].get("say", ""))

    def test_generated_replay_help_is_valid_utf8_without_pythonutf8(self):
        from test_voice_script import sample_recording
        out = scriptgen.compile_recording(sample_recording(text="emoji 🎉 中文"), self.tmp / "rec-out")
        self.assertTrue(out.get("ok"), out)
        replay = str(out["artifacts"]["replay"])
        r = subprocess.run([sys.executable, replay, "--help"], cwd=str(self.tmp),
                           env=self.env, capture_output=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr.decode("utf-8", "replace")[-800:])
        text = r.stdout.decode("utf-8")  # must not raise
        self.assertIn("--dry-run", text)
        self.assertIn("DictaScript", text)


if __name__ == "__main__":
    unittest.main()
