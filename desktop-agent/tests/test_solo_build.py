"""Offline tests: no GUI, model loading, microphone, or PyInstaller invocation."""
from __future__ import annotations

import ast
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import app_icon
import build_voice_exe as pack
import sensevoice_asr as asr
import single_instance


class StandaloneTests(unittest.TestCase):
    def test_identity_and_build_inputs(self):
        self.assertEqual(app_icon.VOICE_NAME, "DictaScript")
        self.assertEqual(app_icon.CLI_STEM, "DictaScript-CLI")
        self.assertEqual(app_icon.VOICE_APP_ID, "DictaScript.Standalone.Desktop")
        self.assertEqual(single_instance.MUTEX_NAME, r"Local\DictaScript.Standalone.Desktop.GUI.Singleton.v1")
        self.assertEqual(pack.PYTHON, HERE.parent / ".venv/Scripts/python.exe")
        self.assertEqual(pack.DEFAULT_STAGE, HERE.parent / "dist/DictaScript")
        self.assertRegex(pack.VERSION, r"^\d+\.\d+\.\d+$")  # the spec turns it into a 4-part Windows version

    def test_spec_resource_and_backend_allowlists(self):
        text = pack.render_spec()
        compile(text, "DictaScript.spec", "exec")  # syntax only
        values = {n.targets[0].id: ast.literal_eval(n.value) for n in ast.parse(text).body
                  if isinstance(n, ast.Assign) and isinstance(n.value, (ast.List, ast.Constant))}
        self.assertEqual(values["PATHS"], [str(HERE), str(HERE.parent / "src-python")])
        self.assertEqual({name for name in values["HIDDEN_IMPORTS"] if name.startswith("rpa_backend.")},
                         {f"rpa_backend.{x}" for x in ("common", "windows", "sysops", "procops", "uia",
                                                        "desktop_ops", "screen_overlay")})
        self.assertTrue({"PyInstaller", "playwright", "cv2", "setuptools"} <= set(values["EXCLUDES"]))
        self.assertEqual({(Path(src).relative_to(pack.REPO).as_posix(), dest) for src, dest in values["DATAS"]}, {
            ("desktop-agent/web/index.html", "web"), ("desktop-agent/web/voice-assistant.png", "web"),
            ("desktop-agent/assets/voice-assistant.png", "assets"),
            ("desktop-agent/assets/voice-assistant.ico", "assets"), ("desktop-agent/script_runtime.py", "."),
            *((f"models/sensevoice-int8/{name}", "models/sensevoice-int8")
              for name in ("model.int8.onnx", "silero_vad.onnx", "tokens.txt")),
        })
        self.assertTrue(all(Path(src).is_relative_to(pack.SITE) for src, _ in values["BINARIES"]))

    def test_no_ambient_pythonpath_or_secrets(self):
        with patch.dict(os.environ, {"SystemRoot": r"C:\Windows", "PYTHONPATH": "other-python",
                                    "DICTASCRIPT_SENSEVOICE_DIR": "other-model", "API_KEY": "example"}, clear=True):
            env = pack.build_env(HERE, None)
            self.assertTrue({"PYTHONPATH", "DICTASCRIPT_SENSEVOICE_DIR", "API_KEY"}.isdisjoint(env))
            self.assertEqual(env["VIRTUAL_ENV"], str(pack.VENV))
            tools = HERE / "external tools"
            self.assertEqual(pack.build_env(HERE, tools)["PYTHONPATH"], str(tools))

    def test_source_and_moved_bundle_models_are_independent(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=True):
            self.assertEqual(asr._candidate_dirs(), [HERE.parent / "models/sensevoice-int8"])
            moved = Path(td).resolve() / "中文 空格"
            internal = moved / "_internal"
            models = internal / "models/sensevoice-int8"
            models.mkdir(parents=True)
            for name in pack.MODEL_FILES:
                (models / name).touch()
            with (patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", str(internal), create=True),
                  patch.object(sys, "executable", str(moved / "DictaScript.exe"))):
                self.assertEqual(asr._candidate_dirs(), [models])
                self.assertEqual(asr.resolve_model_dir(), models)
                self.assertEqual(asr.resolve_vad_model_path(), models / "silero_vad.onnx")
                os.environ["DICTASCRIPT_SENSEVOICE_DIR"] = "override"
                cfg = {"voice": {"sensevoice_model_dir": "explicit"}}
                self.assertEqual(asr._candidate_dirs(cfg), [moved / "explicit", moved / "override", models])


class PublishTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.work = root / "work area"
        self.out = self.work / "dist/DictaScript"
        self.stage = root / "release/DictaScript"
        self.enterContext(patch.object(pack, "DEFAULT_STAGE", self.stage))
        self.enterContext(patch.object(pack, "check_inputs"))
        self.enterContext(patch.object(pack, "build_env", return_value={}))
        self.run_mock = self.enterContext(patch.object(pack.subprocess, "run"))

    def fake_freeze(self, cmd, *, cwd, env):
        self.assertEqual(cmd[0], str(pack.PYTHON))
        self.assertNotIn("--clean", cmd)
        self.assertEqual(cwd.parent, self.work)
        folder = Path(cmd[cmd.index("--distpath") + 1]) / "DictaScript"
        self.assertFalse(folder.exists())
        internal = folder / "_internal"
        paths = [folder / "DictaScript.exe", folder / "DictaScript-CLI.exe", internal / "webview/js/api.js"]
        paths.extend(internal / dest / src.name for src, dest in pack.DATA_FILES)
        paths.extend(internal / p for p in pack.NATIVE_FILES)
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"test fixture")
        return pack.subprocess.CompletedProcess(cmd, 0)

    def test_no_stage_and_rebuild_do_not_clean_existing_work(self):
        self.run_mock.side_effect = self.fake_freeze
        sentinel = self.work / "work/unrelated.txt"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_text("keep")
        self.assertEqual(pack.main(["--build-root", str(self.work), "--no-stage"]), 0)
        self.assertTrue((self.out / "DictaScript-CLI.exe").is_file())
        self.assertFalse(self.stage.exists())
        (self.out / "local.txt").write_text("private")
        self.assertEqual(pack.main(["--build-root", str(self.work)]), 0)
        self.assertEqual(sentinel.read_text(), "keep")
        self.assertEqual(len(list(self.out.parent.glob("DictaScript.previous-*/local.txt"))), 1)
        self.assertFalse((self.stage / "local.txt").exists())
        self.assertTrue((self.stage / "_internal/script_runtime.py").is_file())
        self.assertTrue(all((self.stage / name).is_file() for name in pack.NOTICES))

    def test_unrelated_release_is_never_overwritten(self):
        self.stage.mkdir(parents=True)
        note = self.stage / "personal.txt"
        note.write_text("keep")
        with self.assertRaises(ValueError):
            pack.build(self.work, None, True)
        self.run_mock.assert_not_called()
        self.assertEqual(note.read_text(), "keep")

    def test_failed_or_incomplete_freeze_never_publishes(self):
        for code in (2, 0):
            self.run_mock.return_value = pack.subprocess.CompletedProcess([], code)
            if code:
                self.assertEqual(pack.build(self.work, None, True), code)
            else:
                with self.assertRaises(ValueError):
                    pack.build(self.work, None, True)
            self.assertFalse(self.out.exists())
            self.assertFalse(self.stage.exists())

    def test_failed_publish_rolls_back(self):
        self.stage.mkdir(parents=True)
        (self.stage / pack.MARKER).write_bytes(pack.MARKER_BYTES)
        with self.assertRaises(OSError):
            pack.publish(self.work / "missing", self.stage)
        self.assertTrue((self.stage / pack.MARKER).is_file())


if __name__ == "__main__":
    unittest.main()
