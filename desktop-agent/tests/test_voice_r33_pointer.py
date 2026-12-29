"""Synthetic bytes and a fake message queue only. Never open user32 or a window."""
from __future__ import annotations

import ctypes as C
import struct
import sys
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pointer_guard as pg


_HEADER = struct.Struct('<IIQQ' if C.sizeof(C.c_void_p) == 8 else '<IIII')
_MOUSE = struct.Struct('<H2xHHIiiI')


def packet(*, kind=0, device=42, flags=0, buttons=0, dx=0, dy=0):
    return (_HEADER.pack(kind, _HEADER.size + _MOUSE.size, device, 1)
            + _MOUSE.pack(flags, buttons, 0, 0, dx, dy, 0))


class FakeUser32:
    hwnd = 0x123456781234 if _HEADER.size == 24 else 42

    def __init__(self):
        self.created = []
        self.destroyed = []
        self.devices = []
        self.writes = []
        self.reads = []
        self.payload = b''
        self.wakeup = threading.Event()
        self.processed = threading.Event()
        self.DefWindowProcW = mock.Mock(side_effect=lambda *args: self.processed.set())

    def CreateWindowExW(self, *args):
        self.created.append((threading.get_ident(), args))
        return self.hwnd

    def IsWindow(self, hwnd):
        return hwnd == self.hwnd and len(self.created) > len(self.destroyed)

    def DestroyWindow(self, hwnd):
        self.destroyed.append((threading.get_ident(), hwnd))
        return True

    def GetRegisteredRawInputDevices(self, out, count, stride):
        for i, device in enumerate(self.devices):
            out[i] = pg._Device(*device)
        return len(self.devices)

    def RegisterRawInputDevices(self, ptr, count, stride):
        dev = ptr._obj
        row = (dev.page, dev.usage, dev.flags, dev.target)
        self.writes.append(row)
        if dev.flags == 1:
            self.devices.remove((1, 2, 0x100, self.hwnd))
        else:
            self.devices.append(row)
        return True

    def MsgWaitForMultipleObjectsEx(self, n, handles, ms, mask, flags):
        if (n, handles, mask, flags) != (0, None, 0x400, 4):
            raise AssertionError('Wait for raw input only')
        return 0 if self.wakeup.wait(ms / 1000) else 258

    def PeekMessageW(self, ptr, hwnd, first, last, flags):
        if (hwnd, first, last, flags) != (self.hwnd, 0xFF, 0xFF, 1):
            raise AssertionError('Expected only WM_INPUT for our message window')
        if not self.wakeup.is_set():
            return False
        self.wakeup.clear()
        msg = ptr._obj
        msg.hwnd, msg.message, msg.wparam, msg.lparam = hwnd, 0xFF, 1, 71
        return True

    def GetRawInputData(self, handle, command, ptr, size, header_size):
        self.reads.append(command)
        self.scratch = ptr._obj
        part = self.payload[:_HEADER.size] if command == 0x10000005 else self.payload
        if header_size != _HEADER.size or len(part) > min(size._obj.value, C.sizeof(self.scratch)):
            return 0xFFFFFFFF
        C.memmove(ptr, part, len(part))
        return len(part)


class PointerTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeUser32()
        self.loader = self.enterContext(mock.patch.object(pg, '_user32', return_value=self.api))

    def test_win32_layout_and_synthetic_hardware(self):
        self.assertEqual(C.sizeof(pg._Header), _HEADER.size)
        self.assertEqual(C.sizeof(pg._MouseInput), _HEADER.size + 24)
        self.assertEqual(C.sizeof(pg._Device), 8 + C.sizeof(C.c_void_p))
        self.assertEqual(C.sizeof(pg._Message), 48 if _HEADER.size == 24 else 32)
        for event in [dict(dx=-1), dict(dy=1), dict(flags=1), *(dict(buttons=1 << i) for i in range(12))]:
            with self.subTest(event=event):
                self.api.payload = packet(**event)
                self.assertTrue(pg._mouse_activity(self.api, 71))
                self.assertEqual(bytes(self.api.scratch), bytes(len(self.api.payload)))
        for event in [dict(), dict(flags=4), dict(buttons=0x8000)]:
            self.api.payload = packet(**event)
            self.assertFalse(pg._mouse_activity(self.api, 71))

    def test_device_less_injection_and_non_mouse_never_read_body(self):
        for metadata in [dict(device=0), dict(kind=1), dict(kind=2)]:
            self.api.payload = packet(**metadata, flags=1, dx=1, buttons=1)
            self.assertFalse(pg._mouse_activity(self.api, 71))
        self.assertEqual(self.api.reads, [0x10000005] * 3)

    def test_lazy_one_batch_message_only_window_and_exact_removal(self):
        unrelated = (1, 6, 0x100, 73)
        self.api.devices.append(unrelated)
        guard = pg.PointerGuard()
        self.loader.assert_not_called()
        with guard as active:
            self.assertIs(active, guard)
            self.assertFalse(active.taken_over())
            owner, args = self.api.created[0]
            self.assertNotEqual(owner, threading.get_ident())
            self.assertEqual(args, (0, 'STATIC', None, 0, 0, 0, 0, 0, -3, None, None, None))
            self.assertEqual(self.api.writes, [(1, 2, 0x100, self.api.hwnd)])
            with self.assertRaises(RuntimeError), pg.PointerGuard():
                self.fail('concurrent guard entered')
        self.assertEqual(self.api.writes[-1], (1, 2, 1, None))
        self.assertEqual(self.api.devices, [unrelated])
        self.assertEqual(self.api.destroyed, [(owner, self.api.hwnd)])
        self.assertFalse(guard._thread.is_alive())
        self.assertTrue(guard.taken_over())
        with self.assertRaises(RuntimeError), guard:
            self.fail('guard was reused')

    def test_takeover_latches_and_detaches_immediately(self):
        with pg.PointerGuard() as guard:
            self.api.payload = packet(buttons=0x800)
            self.api.wakeup.set()
            guard._thread.join(1)
            self.assertTrue(guard.taken_over())
            self.assertFalse(guard._thread.is_alive())
            self.assertEqual(self.api.devices, [])
            self.api.DefWindowProcW.assert_called_once_with(self.api.hwnd, 0xFF, 1, 71)

    def test_injected_report_does_not_disarm_next_takeover(self):
        with pg.PointerGuard() as guard:
            self.api.payload = packet(device=0, dx=400)
            self.api.wakeup.set()
            self.assertTrue(self.api.processed.wait(1))
            self.assertFalse(guard.taken_over())
            self.api.payload = packet(dy=1)
            self.api.wakeup.set()
            self.assertTrue(guard._stopped.wait(1))
            self.assertTrue(guard.taken_over())
        self.assertEqual(self.api.reads, [0x10000005, 0x10000005, 0x10000003])

    def test_device_activity_during_startup_refuses_entry(self):
        self.api.payload = packet(dx=-1)
        self.api.wakeup.set()
        with self.assertRaises(RuntimeError), pg.PointerGuard():
            self.fail('activity was pending on entry')
        self.assertEqual(self.api.devices, [])
        self.assertEqual(len(self.api.destroyed), 1)

    def test_bad_input_stops_with_cleanup(self):
        with pg.PointerGuard() as guard:
            self.api.payload = packet(dx=1)[:-1]
            self.api.wakeup.set()
            self.assertTrue(guard._stopped.wait(1))
            self.assertTrue(guard.taken_over())
        self.api.DefWindowProcW.assert_called_once()
        self.assertEqual(self.api.devices, [])

    def test_existing_mouse_or_page_registration_never_overwritten(self):
        for row in [(1, 2, 0x100, 344), (1, 2, 0, None), (1, 0, 0x20, 71)]:
            self.api.devices = [row]
            with self.assertRaises(RuntimeError), pg.PointerGuard():
                self.fail('overwrote existing registration')
            self.assertEqual(self.api.devices, [row])
        self.assertFalse(self.api.writes)
        self.assertEqual(len(self.api.destroyed), 3)

    def test_external_replacement_stops_without_unregistering_it(self):
        replacement = (1, 2, 0x100, 55)
        with pg.PointerGuard() as guard:
            self.api.devices = [replacement]
            self.assertTrue(guard._stopped.wait(1))
            self.assertTrue(guard.taken_over())
        self.assertEqual(self.api.devices, [replacement])
        self.assertEqual(len(self.api.writes), 1)

    def test_initialization_failures_refuse_batch_and_release_lock(self):
        for function, result in [('CreateWindowExW', 0), ('GetRegisteredRawInputDevices', 0xFFFFFFFF),
                                 ('RegisterRawInputDevices', 0), ('RegisterRawInputDevices', 1)]:
            with self.subTest(function=function, result=result), \
                    mock.patch.object(self.api, function, return_value=result), \
                    self.assertRaises(RuntimeError), pg.PointerGuard():
                self.fail('protection unavailable')
        self.assertEqual(len(self.api.destroyed), 3)
        self.assertFalse(self.api.writes)

    def test_unverifiable_ownership_never_triggers_blind_removal(self):
        with self.assertRaisesRegex(RuntimeError, '清理失败'), pg.PointerGuard() as guard:
            self.api.GetRegisteredRawInputDevices = mock.Mock(return_value=0xFFFFFFFF)
            self.assertTrue(guard._stopped.wait(1))
            self.assertTrue(guard.taken_over())
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(len(self.api.destroyed), 1)

    def test_client_exception_preserved_and_cleanup_error_not_silent(self):
        with self.assertRaisesRegex(ValueError, 'batch'), pg.PointerGuard():
            raise ValueError('batch')
        self.assertEqual(self.api.devices, [])
        self.assertEqual(len(self.api.destroyed), 1)
        with self.assertRaisesRegex(RuntimeError, '清理失败'), pg.PointerGuard():
            self.api.RegisterRawInputDevices = mock.Mock(return_value=0)
        self.assertEqual(len(self.api.destroyed), 2)


if __name__ == '__main__':
    unittest.main()
