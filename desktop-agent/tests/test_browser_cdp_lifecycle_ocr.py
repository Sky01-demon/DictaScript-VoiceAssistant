"""Offline regressions for CDP reader fatal socket errors and browser_close retry honesty."""
from __future__ import annotations

from collections import deque
from types import SimpleNamespace
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop-agent"))

import cdp_client  # noqa: E402
import tools_browser  # noqa: E402
from tool_registry import ToolContext  # noqa: E402


class CdpReaderLoopOCRTests(unittest.TestCase):
    def _bare_conn(self, read_fn):
        conn = cdp_client.CdpBrowserConnection.__new__(cdp_client.CdpBrowserConnection)
        conn._ws = SimpleNamespace(read_message=read_fn)
        conn._lock = threading.Lock()
        conn._next_id = 2
        ev = threading.Event()
        slot = {}
        conn._pending = {1: (ev, slot)}
        conn._closed = threading.Event()
        conn.events = deque(maxlen=500)
        conn.event_listeners = []
        return conn, ev, slot

    def test_fatal_oserror_in_reader_loop_closes_and_wakes_pending_once(self):
        calls = []

        def boom():
            calls.append(1)
            raise ConnectionResetError(10054, "synthetic peer reset")

        conn, ev, slot = self._bare_conn(boom)
        t = threading.Thread(target=conn._reader_loop, daemon=True)
        t.start()
        self.addCleanup(conn._closed.set)
        self.addCleanup(t.join, timeout=1.0)
        t.join(0.8)
        self.assertFalse(t.is_alive(), "reader thread must exit on fatal socket OSError, not spin forever")
        self.assertTrue(conn.closed)
        self.assertTrue(ev.is_set(), "pending CDP callers must be woken immediately on disconnect")
        self.assertEqual((slot.get("error") or {}).get("code"), "E_WS_CLOSED")
        self.assertLessEqual(len(calls), 3, f"reader must not spin retrying a reset socket: {len(calls)} calls")

    def test_cdp_error_eof_still_closes_cleanly(self):
        def eof():
            raise cdp_client.CdpError("E_WS_CLOSED", "peer closed")

        conn, ev, slot = self._bare_conn(eof)
        conn._reader_loop()
        self.assertTrue(conn.closed)
        self.assertTrue(ev.is_set())


class FakeProc:
    def __init__(self, pid=42424):
        self.pid = pid
        self.exited = False

    def poll(self):
        return 0 if self.exited else None

    def wait(self, timeout=None):
        if self.exited:
            return 0
        raise subprocess.TimeoutExpired("fake-msedge", timeout or 0)


class BrowserCloseRetryOCRTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ds_ocr_bc_")
        self.addCleanup(self._tmp.cleanup)
        self.pdir = str(Path(self._tmp.name) / "ds-browser-fakeprof")
        Path(self.pdir).mkdir(parents=True, exist_ok=True)
        self.proc = FakeProc()
        self._saved = {k: getattr(tools_browser._MANAGER, k) for k in
                       ("proc", "conn", "port", "profile_dir", "last_close", "sessions", "refs", "target_id")}

        def restore():
            for k, v in self._saved.items():
                setattr(tools_browser._MANAGER, k, v)
            self._tmp.cleanup()
        self.addCleanup(restore)

        tools_browser._MANAGER.proc = self.proc
        tools_browser._MANAGER.conn = None
        tools_browser._MANAGER.port = 9223
        tools_browser._MANAGER.profile_dir = self.pdir
        tools_browser._MANAGER.last_close = {}

        clk = [1000.0]
        fake_time = SimpleNamespace(monotonic=lambda: clk[0], sleep=lambda s: clk.__setitem__(0, clk[0] + max(s, 0.05)))
        self.enterContext(patch.object(tools_browser, "time", fake_time))
        self.enterContext(patch.object(tools_browser, "_kill_own_tree_if_verified", lambda pid, pdir: None))
        self.enterContext(patch.object(tools_browser, "_pid_exists", lambda pid: (pid != 0 and not self.proc.exited)))
        self.enterContext(patch.object(tools_browser, "_port_accepts_ws", lambda port: (port == 9223 and not self.proc.exited)))
        self.ctx = ToolContext()

    def test_second_close_after_unexited_first_never_reports_fake_verified(self):
        r1 = tools_browser._close_fn({}, self.ctx)
        v1 = tools_browser._close_verify({}, r1, self.ctx)
        self.assertFalse(r1.get("verified"))
        self.assertFalse(v1.get("verified"))
        self.assertIs(tools_browser._MANAGER.proc, self.proc,
                      "failed close must keep proc handle so user can retry stopping the same browser")
        self.assertEqual(tools_browser._MANAGER.port, 9223)

        r2 = tools_browser._close_fn({}, self.ctx)
        v2 = tools_browser._close_verify({}, r2, self.ctx)
        self.assertFalse(r2.get("verified"), r2)
        self.assertIs(r2["data"]["closed"], False, r2)
        self.assertFalse(v2.get("verified"), v2)

        # Once the process really exits, a subsequent close succeeds honestly.
        self.proc.exited = True
        r3 = tools_browser._close_fn({}, self.ctx)
        v3 = tools_browser._close_verify({}, r3, self.ctx)
        self.assertTrue(r3.get("verified"), r3)
        self.assertTrue(v3.get("verified"), v3)
        self.assertIsNone(tools_browser._MANAGER.proc)


if __name__ == "__main__":
    unittest.main()
