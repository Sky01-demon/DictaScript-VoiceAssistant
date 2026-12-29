"""Offline security regressions for r41; no desktop, network, mic or real keys."""
import contextlib
import ctypes
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "desktop-agent"), str(ROOT / "desktop-agent" / "tests"),
                str(ROOT / "src-python")]

import agent
import config
import voice_guard
from rpa_backend import common, uia


class GuardAndConfig(unittest.TestCase):
    def test_unintended_send_guard_removes_every_trigger_even_after_done(self):
        actions = [
            {"action": "type", "text": "secret"},
            {"action": "click", "target_label": "发送按钮"},
            {"action": "wait", "seconds": 1},
            {"action": "done"},
        ]
        kept, note = voice_guard.truncate_unintended_send("只输入这段文字，不要发送", actions)
        self.assertEqual(kept, [actions[0], actions[2], actions[3]])
        self.assertIn("未自动发送", note)
        # Explicit intent keeps all triggers.
        self.assertEqual(voice_guard.truncate_unintended_send("输入后发送", actions)[0], actions)

    def test_public_config_redacts_all_key_shapes_without_masking_env_names(self):
        cfg = config.default_config()
        cfg["model"]["api_key"] = "KEY-ONE"
        cfg["voice"]["cloud"]["api_key"] = "KEY-TWO"
        cfg["another"] = {"nested": {"Authorization": "Bearer KEY-THREE",
                                     "client_secret": "KEY-FOUR", "token": "KEY-FIVE"}}
        cfg["model"]["api_key_env"] = "MY_KEY_ENV"
        text = json.dumps(config.public_config(cfg))
        for secret in ("KEY-ONE", "KEY-TWO", "KEY-THREE", "KEY-FOUR", "KEY-FIVE"):
            self.assertNotIn(secret, text)
        self.assertIn("MY_KEY_ENV", text)

    def test_unsafe_cli_flags_are_gated_off_in_production(self):
        env = {k: v for k, v in os.environ.items() if k != "RPA_ENABLE_UNSAFE_CLI_TESTS"}
        with patch.dict(os.environ, env, clear=True), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = agent.main(["--auto-confirm", "--allow-high-risk", "点击确认按钮"])
        self.assertEqual(code, 2)
        self.assertIn("隔离自动化测试", err.getvalue())


class BackendBoundaries(unittest.TestCase):
    def test_no_platform_runner_or_scheduler_required(self):
        from rpa_backend import sysops,procops
        self.assertFalse(hasattr(sysops,'run_command'))
        self.assertFalse(hasattr(procops,'kill'))
        with patch.object(procops.subprocess,'Popen') as launch:
            for target in ('../calc.exe','cmd.exe','notepad.exe /c','powershell.exe','D:/Unexpected/notepad.exe'):
                self.assertFalse(procops.start(target)['success'])
            launch.assert_not_called()

    def test_partial_sendinput_is_not_success(self):
        fake = Mock()
        fake.SendInput.return_value = 1
        with patch.object(common, "user32", fake):
            with self.assertRaises(OSError):
                common._send_inputs([common.INPUT(), common.INPUT()])
        fake.SendInput.return_value = 0
        with patch.object(common, "user32", fake):
            with self.assertRaises(common.InputRejected):
                common._send_inputs([common.INPUT()])
        fake.SendInput.return_value = 2
        with patch.object(common, "user32", fake):
            self.assertEqual(common._send_inputs([common.INPUT(), common.INPUT()]), 2)

    def test_failed_key_injection_always_attempts_key_release(self):
        fake = Mock()
        flags = []
        def send(count, arr, size):
            flags.extend(item.u.ki.dwFlags for item in arr[:count])
            return 0
        fake.SendInput.side_effect = send
        with patch.object(common, "user32", fake):
            with self.assertRaises(common.InputRejected):
                common.press_vk(0x41, hold_ms=0)
            self.assertEqual(flags, [0, common.KEYEVENTF_KEYUP])
            flags.clear()
            # First batch (two key-downs) is rejected, so the hotkey must still
            # try to release both keys before propagating the failure.
            fake.SendInput.side_effect = None
            fake.SendInput.return_value = 0
            with self.assertRaises(common.InputRejected):
                common.hotkey([common.VK_CONTROL if hasattr(common, "VK_CONTROL") else 0x11, 0x41])
            calls = fake.SendInput.call_args_list
            self.assertGreaterEqual(len(calls), 2)

    def test_password_value_never_read_or_returned(self):
        secret = "do-not-return-this-password"
        value_pattern = NS(Value=secret, IsReadOnly=False, SetValue=Mock())
        ctrl = NS(IsPassword=True, Name="密码框", AutomationId="pwd", ClassName="Edit",
                  ControlTypeName="EditControl")
        with patch.object(uia, "_resolve_control", return_value=ctrl), \
                patch.object(uia, "_pattern", return_value=value_pattern):
            with self.assertRaises(uia.UiaError):
                uia.get_text({}, mode="value")
            got = uia.get_attribute({})
        self.assertIsNone(got["value"])
        self.assertNotIn(secret, repr(got))
        with patch.object(uia, "_resolve_control", return_value=ctrl), \
                patch.object(uia, "_pattern", return_value=value_pattern):
            written = uia.set_value({}, "new-secret", mode="value")
        self.assertTrue(written["ok"])
        self.assertIsNone(written["readback"])
        self.assertNotIn("new-secret", repr(written))

    def test_standalone_diagnostic_never_turns_into_login(self):
        import wechat_entry
        self.assertFalse(wechat_entry.requested('检测微信按钮'))
        self.assertTrue(wechat_entry.probe_requested('检测微信按钮'))
        self.assertFalse(wechat_entry.enabled(config.default_config()))

    def test_batch_reader_rejects_private_and_local_targets(self):
        import product_links
        for domain in ('http://localhost','ftp://example.com','https://user:pw@example.com',
                       'https://127.0.0.1','https://169.254.169.254'):
            self.assertIsNone(product_links.normalize(domain,domain+'/products/example'))


if __name__ == "__main__":
    unittest.main()
