"""Offline regressions for files_organize partial-move precheck/undo and files_write overwrite undo."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "desktop-agent"))

import tools_files  # noqa: E402
from task_context import TaskContext  # noqa: E402
from tool_registry import ToolContext, ToolError, ToolRegistry  # noqa: E402


class FilesUndoSafetyOCRTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ds_ocr_fs_")
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name).resolve()
        self.reg = ToolRegistry()
        for s in tools_files.get_tool_specs():
            self.reg.register(s)
        self.addCleanup(self.reg.shutdown)
        self.tc = TaskContext()
        self.ctx = ToolContext(task_ctx=self.tc)

    def _write(self, p: Path, data: bytes = b"payload") -> Path:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        return p

    def test_organize_cancel_mid_batch_still_writes_manifest_undo_and_commit_flag(self):
        a = self._write(self.dir / "a.txt", b"AAA")
        b = self._write(self.dir / "b.txt", b"BBB")
        c = self._write(self.dir / "c.txt", b"CCC")
        dst1 = self.dir / "sub1" / "a.txt"
        dst2 = self.dir / "sub2" / "b.txt"
        self.tc.begin_turn("整理中取消")

        ctx = ToolContext(task_ctx=self.tc)
        orig_check = ctx.check
        calls = {"n": 0}

        def counting_check():
            calls["n"] += 1
            if calls["n"] == 3:
                raise ToolError("E_CANCELLED", "任务已停止。", safe_to_fallback=False)
            return orig_check()

        with patch.object(ctx, "check", side_effect=counting_check):
            r = tools_files._fn_organize({
                "directory": str(self.dir),
                "moves": [
                    {"src": str(a), "dst": str(dst1)},
                    {"src": str(b), "dst": str(dst2)},
                    {"src": str(c), "dst": str(self.dir / "sub3" / "c.txt")},
                ],
            }, ctx)

        self.assertFalse(r["ok"], r)
        self.assertEqual(r.get("error_code"), "E_CANCELLED", r)
        self.assertIs(r.get("side_effect_committed"), True, r)
        self.assertIs(r.get("safe_to_fallback"), False, r)
        self.assertEqual(r.get("data", {}).get("moved_count"), 1, r)
        self.assertFalse(a.exists())
        self.assertTrue(dst1.is_file())
        self.assertTrue(b.is_file(), "second file must not move after cancellation")

        undo_dir = self.dir / tools_files._UNDO_DIRNAME
        manifests = sorted(undo_dir.glob("undo-*.json")) if undo_dir.is_dir() else []
        self.assertEqual(len(manifests), 1, "partial move must persist an undo manifest")
        manifest = json.loads(manifests[0].read_text(encoding="utf-8"))
        self.assertEqual(len(manifest.get("moves") or []), 1)
        self.assertTrue(self.tc.current_turn and len(self.tc.current_turn.get("undo") or []) == 1,
                        "partial move must register an undo callback in current turn")

        rb = self.tc.rollback_last_turn(ToolContext(task_ctx=self.tc))
        self.assertTrue(rb["ok"], rb)
        self.assertTrue(a.is_file() and a.read_bytes() == b"AAA")
        self.assertFalse(dst1.exists())

    def test_organize_cancel_before_first_move_has_zero_side_effects(self):
        a = self._write(self.dir / "a.txt", b"AAA")
        ctx = ToolContext(task_ctx=self.tc)
        orig_check = ctx.check
        calls = {"n": 0}

        def counting_check():
            calls["n"] += 1
            if calls["n"] == 2:
                raise ToolError("E_CANCELLED", "任务已停止。", safe_to_fallback=False)
            return orig_check()

        with patch.object(ctx, "check", side_effect=counting_check):
            r = tools_files._fn_organize({
                "directory": str(self.dir),
                "moves": [{"src": str(a), "dst": str(self.dir / "sub" / "a.txt")}],
            }, ctx)
        self.assertFalse(r["ok"])
        self.assertEqual(r.get("error_code"), "E_CANCELLED", r)
        self.assertIs(r.get("side_effect_committed"), False, r)
        self.assertIs(r.get("safe_to_fallback"), False, r)
        self.assertTrue(a.is_file() and a.read_bytes() == b"AAA")
        self.assertEqual(r.get("data", {}).get("moved_count"), 0)
        undo_dir = self.dir / tools_files._UNDO_DIRNAME
        self.assertFalse(undo_dir.exists() and list(undo_dir.glob("undo-*.json")))

    def test_organize_prevalidation_rejects_file_ancestor_without_partial_move(self):
        a = self._write(self.dir / "a.txt", b"AAA")
        b = self._write(self.dir / "b.txt", b"BBB")
        blocker = self._write(self.dir / "blocker", b"NOT_A_DIR")
        r = self.reg.execute("files_organize", {
            "directory": str(self.dir),
            "moves": [
                {"src": str(a), "dst": str(self.dir / "sub" / "a.txt")},
                {"src": str(b), "dst": str(blocker / "b.txt")},
            ],
        }, self.ctx)
        self.assertFalse(r["ok"], r)
        self.assertEqual(r.get("error_code"), "E_MOVE_INVALID", r)
        self.assertIs(r.get("side_effect_committed"), False, r)
        self.assertTrue(a.is_file() and a.read_bytes() == b"AAA", "first file must not be moved on precheck failure")
        self.assertTrue(b.is_file() and b.read_bytes() == b"BBB")
        self.assertFalse((self.dir / "sub").exists())
        self.assertEqual(blocker.read_bytes(), b"NOT_A_DIR")

    def test_undo_overwrite_refuses_to_clobber_external_user_edit(self):
        p = self._write(self.dir / "doc.txt", b"ORIGINAL_BYTES")
        self.tc.begin_turn("覆盖文件")
        w = self.reg.execute("files_write", {"path": str(p), "text": "ASSISTANT_WRITE"}, self.ctx)
        self.assertTrue(w["ok"] and w["verified"], w)
        p.write_bytes(b"USER_LATER_EDIT")
        rb = self.tc.rollback_last_turn(self.ctx)
        self.assertFalse(rb["ok"], rb)
        self.assertEqual(rb.get("rolled_back"), 0, rb)
        self.assertEqual(p.read_bytes(), b"USER_LATER_EDIT", "rollback must never clobber later user edits")

        q = self._write(self.dir / "clean.txt", b"CLEAN_ORIG")
        self.tc.begin_turn("干净覆盖可正常撤销")
        w2 = self.reg.execute("files_write", {"path": str(q), "text": "v2"}, self.ctx)
        self.assertTrue(w2["ok"], w2)
        rb2 = self.tc.rollback_last_turn(self.ctx)
        self.assertTrue(rb2["ok"], rb2)
        self.assertEqual(q.read_bytes(), b"CLEAN_ORIG")


if __name__ == "__main__":
    unittest.main()
