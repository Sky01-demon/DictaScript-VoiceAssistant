"""FlowStore.save_version transactional failure and recovery regressions.

Run from the repository root:
    python -I -B -X utf8 desktop-agent/tests/test_flow_version_recovery.py
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
AGENT_DIR = HERE.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import flow_protocol  # noqa: E402
import flow_store  # noqa: E402
from flow_store import FlowStore  # noqa: E402


def make_flow(text: str = "v1") -> dict:
    doc = flow_protocol.new_flow_doc("版本恢复回归")
    doc["steps"] = [{
        "id": "n1",
        "type": "step",
        "name": "合成写文件步骤",
        "tool": "files_write",
        "args": {"path": "synthetic.txt", "text": text},
        "side_effect": True,
        "replayable": True,
        "recordable": True,
        "enabled": True,
    }]
    flow_protocol.finalize_revision(doc)
    return doc


class VersionRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ds-version-recovery-")
        self.root = Path(self._tmp.name) / "flows"
        self.store = FlowStore(root_dir=self.root)
        self.fid = self.store.save_new(make_flow("v1"))["flow_id"]
        self.folder = self.root / self.fid
        self.versions = self.folder / "versions"
        self.flow_path = self.folder / "flow.json"
        self.meta_path = self.folder / "meta.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _snapshot(self, store: FlowStore) -> dict:
        current = store.get(self.fid)
        return {
            "flow": self.flow_path.read_bytes(),
            "meta": self.meta_path.read_bytes(),
            "versions": {p.name: p.read_bytes() for p in sorted(self.versions.iterdir())},
            "version": current["version"],
            "text": current["steps"][0]["args"]["text"],
            "revision": current["revision"],
        }

    def _candidate(self, text: str) -> dict:
        cand = self.store.get(self.fid)
        cand["steps"][0]["args"]["text"] = text
        return cand

    def test_normal_save_retry_and_rollback_keep_history_bytes(self) -> None:
        v1_bytes = (self.versions / "v1.json").read_bytes()
        saved = self.store.save_version(self.fid, self._candidate("v2"), change_note="正常 v2")
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["version"], 2)
        self.assertEqual((self.versions / "v1.json").read_bytes(), v1_bytes)
        self.assertEqual(self.store.get(self.fid)["steps"][0]["args"]["text"], "v2")
        self.assertEqual(self.store.list_versions(self.fid)["current_version"], 2)

        reopened = FlowStore(root_dir=self.root)
        rolled = reopened.rollback_to_version(self.fid, 1)
        self.assertTrue(rolled["ok"], rolled)
        self.assertEqual(rolled["version"], 3)
        self.assertEqual(reopened.get(self.fid)["steps"][0]["args"]["text"], "v1")
        self.assertEqual((self.versions / "v1.json").read_bytes(), v1_bytes)
        self.assertEqual(
            [v["version"] for v in reopened.list_versions(self.fid)["versions"]],
            [3, 2, 1],
        )

    def test_each_write_failure_preserves_old_state_and_allows_retry_and_rollback(self) -> None:
        for fail_name in ("v2.json", "meta.json", "flow.json"):
            with self.subTest(fail=fail_name):
                with tempfile.TemporaryDirectory(prefix="ds-version-point-") as td:
                    root = Path(td) / "flows"
                    store = FlowStore(root_dir=root)
                    fid = store.save_new(make_flow("v1"))["flow_id"]
                    folder = root / fid
                    versions_dir = folder / "versions"
                    flow_path = folder / "flow.json"
                    meta_path = folder / "meta.json"

                    def snap(s: FlowStore) -> dict:
                        cur = s.get(fid)
                        return {
                            "flow": flow_path.read_bytes(),
                            "meta": meta_path.read_bytes(),
                            "versions": {p.name: p.read_bytes() for p in sorted(versions_dir.iterdir())},
                            "version": cur["version"],
                            "text": cur["steps"][0]["args"]["text"],
                            "revision": cur["revision"],
                        }

                    before = snap(store)
                    cand = store.get(fid)
                    cand["steps"][0]["args"]["text"] = "v2-should-not-commit"
                    real_write = flow_store._write_json

                    def flaky_write(path, obj):
                        if Path(path).name == fail_name:
                            raise flow_store.FlowStoreError(f"synthetic failure at {fail_name}")
                        return real_write(path, obj)

                    with mock.patch.object(flow_store, "_write_json", side_effect=flaky_write):
                        failed = store.save_version(fid, cand, change_note=f"fail {fail_name}")
                    self.assertFalse(failed["ok"], failed)
                    self.assertEqual(failed.get("error_code"), "E_STORE_WRITE", failed)
                    self.assertEqual(snap(store), before, f"{fail_name} failure changed old state")

                    reopened = FlowStore(root_dir=root)
                    self.assertEqual(snap(reopened), before, f"{fail_name} failure not clean after reopen")
                    self.assertEqual(
                        [v["version"] for v in reopened.list_versions(fid)["versions"]],
                        [1],
                    )

                    retried = reopened.save_version(fid, cand, change_note="retry")
                    self.assertTrue(retried["ok"], retried)
                    self.assertEqual(retried["version"], 2)
                    self.assertEqual(reopened.get(fid)["steps"][0]["args"]["text"], "v2-should-not-commit")
                    self.assertEqual((versions_dir / "v1.json").read_bytes(), before["versions"]["v1.json"])

                    rolled = reopened.rollback_to_version(fid, 1)
                    self.assertTrue(rolled["ok"], rolled)
                    self.assertEqual(rolled["version"], 3)
                    self.assertEqual(reopened.get(fid)["steps"][0]["args"]["text"], "v1")
                    self.assertEqual((versions_dir / "v1.json").read_bytes(), before["versions"]["v1.json"])
                    self.assertEqual(
                        [v["version"] for v in reopened.list_versions(fid)["versions"]],
                        [3, 2, 1],
                    )

    def test_existing_history_conflict_is_preserved_without_deleting_it(self) -> None:
        saved = self.store.save_version(self.fid, self._candidate("v2"), change_note="v2")
        self.assertTrue(saved["ok"], saved)
        before = self._snapshot(self.store)
        # An existing (possibly externally produced) snapshot must never be overwritten or removed.
        v3_path = self.versions / "v3.json"
        sentinel = b"PREEXISTING-HISTORY-MUST-NOT-BE-TOUCHED"
        v3_path.write_bytes(sentinel)
        try:
            res = self.store.save_version(self.fid, self._candidate("v3-attempt"), change_note="v3")
            self.assertFalse(res["ok"], res)
            self.assertEqual(res.get("error_code"), "E_VERSION_CONFLICT", res)
            self.assertEqual(v3_path.read_bytes(), sentinel)
            self.assertEqual(self.flow_path.read_bytes(), before["flow"])
            self.assertEqual(self.meta_path.read_bytes(), before["meta"])
            for name, raw in before["versions"].items():
                self.assertEqual((self.versions / name).read_bytes(), raw)
        finally:
            v3_path.unlink(missing_ok=True)

    def test_cleanup_failure_reports_explicit_recovery_error_without_losing_old_state(self) -> None:
        before = self._snapshot(self.store)
        cand = self._candidate("v2-cleanup-fails")
        real_write = flow_store._write_json

        def fail_flow(path, obj):
            if Path(path).name == "flow.json":
                raise flow_store.FlowStoreError("synthetic flow.json failure")
            return real_write(path, obj)

        with mock.patch.object(flow_store, "_write_json", side_effect=fail_flow), \
                mock.patch.object(Path, "unlink", side_effect=PermissionError("simulated locked snapshot")):
            res = self.store.save_version(self.fid, cand, change_note="cleanup failure")

        self.assertFalse(res["ok"], res)
        self.assertEqual(res.get("error_code"), "E_STORE_RECOVERY", res)
        self.assertIn("回滚", str(res.get("error") or ""))
        self.assertEqual(self.flow_path.read_bytes(), before["flow"])
        self.assertEqual(self.meta_path.read_bytes(), before["meta"])
        self.assertEqual((self.versions / "v1.json").read_bytes(), before["versions"]["v1.json"])
        # The new snapshot could not be removed; it is explicitly reported, not silently treated as committed.
        self.assertTrue((self.versions / "v2.json").exists())
        self.assertEqual(self.store.get(self.fid)["version"], 1)
        self.assertEqual(self.store.get(self.fid)["steps"][0]["args"]["text"], "v1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
