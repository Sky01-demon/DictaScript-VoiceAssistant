# -*- coding: utf-8 -*-
"""Regression tests for installer version consistency (issue #21).

The build generates one C# version source from ``--version`` (or the default
from ``src-tauri/tauri.conf.json``) and compiles it into both setup.exe and
uninstall.exe. On Windows these tests compile the real installer sources and
inspect the resulting file metadata and Common.Version.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "installer"
SCRIPT = ROOT / "scripts" / "build_installer.py"


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"{path.stem}_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _csc() -> Path | None:
    if os.name != "nt":
        return None
    path = Path(os.environ.get("WINDIR", r"C:\\Windows")) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    return path if path.is_file() else None


class InstallerVersionConsistencyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load(SCRIPT)

    def test_version_source_uses_requested_version(self):
        source = self.mod.version_source("1.2.3")
        self.assertIn('public const string Version = "1.2.3";', source)
        self.assertIn('public const string AssemblyVersion = "1.2.3.0";', source)

    def test_default_version_comes_from_tauri_config(self):
        expected = json.loads((ROOT / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(self.mod.app_version_from_config(), expected)

    def test_every_build_file_has_the_released_version(self):
        version = self.mod.app_version_from_config()
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        cargo = tomllib.loads((ROOT / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8"))
        lock = tomllib.loads((ROOT / "src-tauri" / "Cargo.lock").read_text(encoding="utf-8"))
        package = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))
        found = {
            "pyproject.toml": pyproject["project"]["version"],
            "package.json": package["version"],
            "Cargo.toml": cargo["package"]["version"],
            # build_native.py runs cargo --locked, which fails when these two differ.
            "Cargo.lock": next(p["version"] for p in lock["package"] if p["name"] == cargo["package"]["name"]),
            "build_voice_exe.py": _load(ROOT / "desktop-agent" / "build_voice_exe.py").VERSION,
        }
        self.assertEqual(found, dict.fromkeys(found, version))
        nuitka_args = pyproject["tool"]["tauri-runtime"]["build"]["nuitka-args"]
        self.assertIn(f"--product-version={version}.0", nuitka_args)
        self.assertIn(f"--file-version={version}.0", nuitka_args)

    def test_default_version_rejects_invalid_config(self):
        with tempfile.TemporaryDirectory(prefix="ds_installer_cfg_") as td:
            bad = Path(td) / "tauri.conf.json"
            bad.write_text('{"version": "1.0.6-beta"}', encoding="utf-8")
            with mock.patch.object(self.mod, "APP_VERSION_FILE", bad), \
                    self.assertRaises(ValueError) as cm:
                self.mod.app_version_from_config()
        self.assertIn("invalid app version", str(cm.exception))

    def test_version_validation_and_normalization(self):
        self.assertEqual(self.mod.normalize_version(" 01.02.03 "), "1.2.3")
        for bad in ("1.0", "1.0.6-beta", "v1.0.6", "1.65536.0", "", "1.2.3.4"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.mod.normalize_version(bad)

    def test_installer_sources_use_generated_version(self):
        for name in ("Common.cs", "Setup.cs", "Uninstaller.cs"):
            text = (INSTALLER / name).read_text(encoding="utf-8")
            self.assertIn("BuildVersion", text, name)
            self.assertNotRegex(text, r'(?i)(?:Assembly(?:File|Informational)?Version|Version)\s*=\s*"\d', name)
            self.assertNotRegex(text, r'(?i)AssemblyVersion\("\d', name)
        script = SCRIPT.read_text(encoding="utf-8")
        self.assertNotRegex(script, r'default="\d+\.\d+\.\d+"')
        self.assertIn("version_source(version)", script)
        self.assertGreaterEqual(script.count("str(version_file)"), 2)

    def test_compiled_installer_metadata_matches_requested_version(self):
        csc = _csc()
        if csc is None:
            self.skipTest("Windows .NET Framework csc.exe is required")
        with tempfile.TemporaryDirectory(prefix="ds_installer_ver_") as td:
            tmp = Path(td)
            version_file = tmp / "InstallerVersion.g.cs"
            version_file.write_text(self.mod.version_source("2.3.4"), encoding="utf-8")
            common = str(INSTALLER / "Common.cs")
            version_arg = str(version_file)

            setup = tmp / "setup.exe"
            self._csc_run(csc, [
                "/nologo", "/target:winexe", "/optimize+", "/platform:x64",
                "/r:System.IO.Compression.dll", "/r:System.IO.Compression.FileSystem.dll",
                f"/out:{setup}", str(INSTALLER / "Setup.cs"), common, version_arg,
            ])
            uninstaller = tmp / "uninstall.exe"
            self._csc_run(csc, [
                "/nologo", "/target:winexe", "/optimize+", "/platform:x64",
                f"/out:{uninstaller}", str(INSTALLER / "Uninstaller.cs"), common, version_arg,
            ])

            verifier_src = tmp / "verinfo.cs"
            verifier_src.write_text(
                "using System;\n"
                "using System.Diagnostics;\n"
                "class V { static int Main(string[] a) {\n"
                "  foreach (var p in a) {\n"
                "    var i = FileVersionInfo.GetVersionInfo(p);\n"
                "    Console.WriteLine(i.FileVersion + \"|\" + i.ProductVersion);\n"
                "  }\n"
                "  return 0;\n"
                "} }\n",
                encoding="utf-8",
            )
            verifier = tmp / "verinfo.exe"
            self._csc_run(csc, ["/nologo", "/target:exe", f"/out:{verifier}", str(verifier_src)])
            out = subprocess.run([str(verifier), str(setup), str(uninstaller)],
                                 check=True, capture_output=True, text=True).stdout.splitlines()
            self.assertEqual(out, ["2.3.4.0|2.3.4", "2.3.4.0|2.3.4"])

            probe_src = tmp / "versionprobe.cs"
            probe_src.write_text(
                "using System;\n"
                "class Probe { static int Main() {\n"
                "  Console.WriteLine(DictaScriptInstaller.Common.Version);\n"
                "  return 0;\n"
                "} }\n",
                encoding="utf-8",
            )
            probe = tmp / "versionprobe.exe"
            self._csc_run(csc, ["/nologo", "/target:exe", f"/out:{probe}",
                                str(probe_src), common, version_arg])
            got = subprocess.run([str(probe)], check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(got, "2.3.4")

    def _csc_run(self, csc, args):
        proc = subprocess.run([str(csc), *args], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr[-1200:])


if __name__ == "__main__":
    unittest.main()
