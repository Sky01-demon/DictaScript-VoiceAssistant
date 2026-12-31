"""Release-integrity checks. Pure temporary files, no compiler or network."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import build_engine
import package_native


class BuildIntegrity(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.dist = self.work / 'compiled/tauri_sidecar.dist'
        self.dist.mkdir(parents=True)
        (self.dist / 'engine.exe').write_bytes(b'compiled-engine-v1')
        for i in range(12):
            (self.dist / f'm{i}.pyd').write_bytes(f'pyd-{i}'.encode())
        self.rust = self.work / 'rust'
        self.rust.mkdir()
        for name in ('dictascript.exe', 'probe.exe', 'WebView2Loader.dll'):
            (self.rust / name).write_bytes(('rust-' + name).encode())
        self.modules = ['native_bridge', 'webui', 'agent', 'model_client', 'assistant_bridge', 'host_window',
                        'dictascript_dpapi', 'script_recorder', 'script_runtime', 'scriptgen', 'script_library',
                        'sensevoice_asr', 'rpa_backend.uia', 'rpa_backend.desktop_ops', 'tauri_runtime.app',
                        '_dictascript_export']
        self.project = self.work / 'project'
        self.project.mkdir()
        for src, dest in build_engine.inputs():
            target = self.project / dest
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
        app_modules = [src.stem for src, _ in build_engine.inputs()
                       if src.parent == build_engine.APP and src.stem not in ('tauri_sidecar', 'ui', 'build_voice_exe')]
        self.all_modules = sorted(set(app_modules + self.modules))
        self.write_manifests()

    def write_manifests(self):
        (self.work / 'inputs.json').write_text(json.dumps(build_engine.source_manifest(self.project)))
        (self.work / 'artifacts.json').write_text(json.dumps(build_engine.artifact_digests(self.dist)))
        build_engine.write_rust_receipt(self.work, self.rust)
        self.write_report()

    def write_report(self, uncompiled=None, harden='yes'):
        rows = [f'<plugin name="tauri-runtime-hardening" user_enabled="{harden}"/>',
                '<module name="__main__" kind="PythonMainModule"/>']
        rows += [f'<module name="{n}" kind="{"Bytecode" if n == uncompiled else "CompiledPythonModule"}"/>'
                 for n in self.all_modules]
        (self.work / 'nuitka-report.xml').write_text('<nuitka>' + ''.join(rows) + '</nuitka>')

    def test_unchanged_snapshot_passes_and_tampered_engine_or_rust_fails(self):
        package_native.check_compilation(self.work, self.rust)
        (self.dist / 'engine.exe').write_bytes(b'trojan-engine')
        with self.assertRaisesRegex(RuntimeError, 'Compiled engine files differ'):
            package_native.check_compilation(self.work, self.rust)
        (self.dist / 'engine.exe').write_bytes(b'compiled-engine-v1')
        (self.dist / 'unexpected.dll').write_bytes(b'extra')
        with self.assertRaisesRegex(RuntimeError, 'Compiled engine files differ'):
            package_native.check_compilation(self.work, self.rust)
        (self.dist / 'unexpected.dll').unlink()
        (self.rust / 'dictascript.exe').write_bytes(b'stale-host')
        with self.assertRaisesRegex(RuntimeError, 'Rust build output changed'):
            package_native.check_compilation(self.work, self.rust)
        (self.rust / 'dictascript.exe').write_bytes(b'rust-dictascript.exe')
        with patch.object(package_native, 'rust_inputs', return_value={'desktop-agent/web/index.html': 'changed'}):
            with self.assertRaisesRegex(RuntimeError, 'Rust host or frontend changed'):
                package_native.check_compilation(self.work, self.rust)

    def test_uncompiled_business_module_and_disabled_hardening_fail(self):
        self.write_report(uncompiled='webui')
        with self.assertRaisesRegex(RuntimeError, 'Not a compiled application module: webui'):
            package_native.check_compilation(self.work, self.rust)
        self.write_report(uncompiled='router')
        if 'router' not in self.all_modules:
            self.all_modules.append('router')
        self.write_report(uncompiled='router')
        with self.assertRaisesRegex(RuntimeError, 'missing from compiled code'):
            package_native.check_compilation(self.work, self.rust)
        self.write_report(harden='no')
        with self.assertRaisesRegex(RuntimeError, 'hardening was not enabled'):
            package_native.check_compilation(self.work, self.rust)

    def test_macos_only_module_is_not_required_in_windows_engine(self):
        self.assertIn('macos_office', self.all_modules)
        self.all_modules.remove('macos_office')
        self.write_report()
        package_native.check_compilation(self.work, self.rust)
        # Other uncompiled business modules must still fail the check.
        self.all_modules.append('router')
        self.write_report(uncompiled='router')
        with self.assertRaisesRegex(RuntimeError, 'missing from compiled code'):
            package_native.check_compilation(self.work, self.rust)

    def test_release_destination_is_bounded(self):
        self.assertEqual(package_native.release_destination().name, 'DictaScript-Native')
        side = package_native.release_destination(ROOT / 'dist/DictaScript-Native-phase1')
        self.assertEqual(side.name, 'DictaScript-Native-phase1')
        for bad in (ROOT, ROOT / 'dist/DictaScript', ROOT / 'dist/other', self.work / 'DictaScript-Native-x',
                    ROOT / 'dist/DictaScript-Native/sub'):
            with self.assertRaises(RuntimeError):
                package_native.release_destination(bad)

    def test_rust_resource_allowlist_rejects_extra_files(self):
        fake_web = self.work / 'web'
        fake_web.mkdir()
        (fake_web / 'index.html').write_text('ok')
        (fake_web / 'voice-assistant.png').write_bytes(b'png')
        with patch.object(build_engine, 'WEB', fake_web):
            self.assertTrue(any(k.endswith('web/index.html') for k in build_engine.rust_inputs()))
            (fake_web / 'evil.js').write_text('alert(1)')
            with self.assertRaisesRegex(RuntimeError, 'Unexpected file in desktop-agent/web'):
                build_engine.rust_inputs()

    def test_staged_tree_or_asset_manifest_step_must_succeed(self):
        (self.project / 'webui.py').write_text('# tampered after staging', encoding='utf-8')
        with self.assertRaisesRegex(RuntimeError, 'Staged source tree differs'):
            package_native.check_compilation(self.work, self.rust)
        (self.project / 'webui.py').write_bytes((build_engine.APP / 'webui.py').read_bytes())
        package_native.check_compilation(self.work, self.rust)
        # add_assets used to fail at the end of a real Nuitka build on an undefined 'work'.
        fake_dist = self.work / 'asset-test.dist'
        fake_dist.mkdir()
        fake_root = self.work / 'fake-root'
        model_dir = fake_root / 'models/sensevoice-int8'
        model_dir.mkdir(parents=True)
        (model_dir / 'tokens.txt').write_text('token-data', encoding='utf-8')
        with patch.object(build_engine, 'DLLS', ()), \
                patch.object(build_engine, 'MODELS', ('tokens.txt',)), \
                patch.object(build_engine, 'ROOT', fake_root):
            build_engine.add_assets(fake_dist)
        self.assertEqual((fake_dist / 'models/sensevoice-int8/tokens.txt').read_text(encoding='utf-8'), 'token-data')
        self.assertTrue((fake_dist / 'assets/voice-assistant.png').is_file())
