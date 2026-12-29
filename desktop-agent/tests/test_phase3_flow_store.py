"""Phase 3 FlowStore unit tests: persistence, versions, meta/triggers, stats, I/O, schedules.

Runs purely against per-test ``tempfile.TemporaryDirectory()`` directories.
No network, no subprocesses, no browser/Office/user process interaction, no symlinks created.
Paths under ``D:\\LegacyAutomation`` are used ONLY as inert string literals for pure normalization guards.
"""
from __future__ import annotations

import copy
import datetime
import hashlib
import importlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

AGENT_DIR = Path(__file__).resolve().parents[1]
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

# Allow the concurrently written flow_protocol module a bounded window to appear if needed.
_READY_NAMES = (
    "validate_flow", "validate_params", "compute_revision", "finalize_revision",
    "iter_nodes", "flow_diff", "list_input_params", "new_flow_doc",
)
for _attempt in range(45):
    try:
        _fp = importlib.import_module("flow_protocol")
        if all(hasattr(_fp, n) for n in _READY_NAMES):
            break
    except Exception:
        pass
    time.sleep(2)

flow_protocol = importlib.import_module("flow_protocol")
flow_store_mod = importlib.import_module("flow_store")
from flow_store import FlowStore, FlowStoreError  # noqa: E402


def make_step(step_id="n1", *, tool="file_read", args=None, name="本地处理", **extra):
    node = {
        "id": step_id, "type": "step", "name": name, "tool": tool,
        "args": copy.deepcopy(args) if args is not None else {"value": "hello"},
        "side_effect": False, "replayable": True, "recordable": True, "enabled": True,
    }
    node.update(extra)
    return node


def make_flow(title="测试流程", *, args=None, steps=None, properties=None, required=None, param_ui=None, **extra):
    doc = flow_protocol.new_flow_doc(title, description="用于单元测试的自动化流程", category="未分类")
    doc["steps"] = steps if steps is not None else [make_step("n1", args=args)]
    if properties is not None:
        doc["inputs_schema"] = {
            "type": "object",
            "properties": copy.deepcopy(properties),
            "required": list(required or []),
            "additionalProperties": False,
        }
    if param_ui is not None:
        doc["param_ui"] = copy.deepcopy(param_ui)
    for k, v in extra.items():
        doc[k] = copy.deepcopy(v)
    flow_protocol.finalize_revision(doc)
    return doc


class FakeRegistry:
    def __init__(self, specs=None):
        self._specs = dict(specs or {})

    def get(self, name):
        return self._specs.get(str(name or ""))


def fake_spec(*, risk_level="read", recordable=True, replayable=True, name="file_read"):
    return types.SimpleNamespace(
        name=name, risk_level=risk_level, recordable=recordable, replayable=replayable,
    )


class FlowStoreTestCase(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory(prefix="ds_p3_store_")
        self.addCleanup(self.td.cleanup)
        self.base = Path(self.td.name)
        self.root = self.base / "flows"
        self.store = FlowStore(root_dir=self.root)

    # ------------------------------------------------------------------
    # Layout, IDs and path safety
    # ------------------------------------------------------------------
    def test_root_layout_and_none_root_defaults(self):
        self.assertEqual(self.store.root, self.root.resolve())
        self.assertTrue(self.root.is_dir())
        self.assertFalse((self.root / "flows").exists(), "never nest flows/flows")
        self.assertFalse((self.root / "_schedules.json").exists())
        listed = self.store.list_flows()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["total"], 0)
        self.assertEqual(listed["all_total"], 0)
        self.assertIn("未分类", listed["categories"])
        self.assertEqual(listed["flows"], [])

        custom_data = self.base / "custom_data"
        st2 = FlowStore(root_dir=None, data_dir=custom_data)
        self.assertEqual(st2.root, (custom_data / "flows").resolve())
        self.assertTrue(st2.root.is_dir())
        self.assertFalse((st2.root / "flows").exists())

        env_data = self.base / "env_data"
        with mock.patch.dict(os.environ, {"DICTASCRIPT_DATA": str(env_data)}):
            st3 = FlowStore(root_dir=None)
        self.assertEqual(st3.root, (env_data / "flows").resolve())

    def test_flow_id_validation_and_forbidden_path_pure_strings(self):
        bad_ids = ["../x", "flow_ABCD", "", "flow_a", "flow_" + "a" * 33, "flow_../12", 123, None, "flow_a/b"]
        for bad in bad_ids:
            with self.assertRaises(ValueError, msg=f"flow_id={bad!r}"):
                self.store.get(bad)
            with self.assertRaises(ValueError):
                self.store._validate_flow_id(bad)

        self.assertTrue(flow_store_mod._forbidden_path("D:\\LegacyAutomation"))
        self.assertTrue(flow_store_mod._forbidden_path("D:\\LegacyAutomation\\foo.json"))
        self.assertTrue(flow_store_mod._forbidden_path("d:\\ziZhi\\..\\LegacyAutomation\\sub\\x.json"))
        self.assertTrue(self.store._forbidden_path("D:\\LegacyAutomation\\deep\\dir\\a.dsflow.json"))
        self.assertFalse(flow_store_mod._forbidden_path(str(self.base / "flows" / "flow_abc123.json")))
        self.assertFalse(flow_store_mod._forbidden_path("D:\\LegacyAutomation_backup_not_same\\foo.json"))

        # Forbidden-path imports/exports return error dicts purely from string checks.
        r_imp = self.store.import_flow("D:\\LegacyAutomation\\foo.json")
        self.assertFalse(r_imp["ok"])
        r_exp = self.store.export_flow("flow_abcd1234", target_dir="D:\\LegacyAutomation\\out")
        self.assertFalse(r_exp["ok"])

    # ------------------------------------------------------------------
    # Save / get / meta / revision invariants
    # ------------------------------------------------------------------
    def test_save_new_get_program_meta_split_and_revision_invariant(self):
        flow = make_flow("  原始标题  ", category="数据")
        flow["tags"] = ["标签A", "标签B"]
        flow["is_tool"] = False
        saved = self.store.save_new(flow)
        self.assertTrue(saved["ok"], saved)
        fid = saved["flow_id"]
        self.assertTrue(fid.startswith("flow_"))
        self.assertEqual(saved["version"], 1)
        self.assertTrue(saved["runnable"])

        folder = self.root / fid
        on_disk_prog = json.loads((folder / "flow.json").read_text(encoding="utf-8"))
        self.assertNotIn("title", on_disk_prog, "flow.json stores program fields only")
        self.assertIn("is_tool", on_disk_prog)
        self.assertFalse(on_disk_prog["is_tool"])
        meta_disk = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_disk["title"], "原始标题")
        self.assertEqual(meta_disk["category"], "数据")
        self.assertIsNone(meta_disk["stats"]["success_rate"])
        self.assertEqual(meta_disk["stats"]["runs"], 0)

        got = self.store.get(fid)
        self.assertEqual(got["title"], "原始标题")
        self.assertEqual(got["revision"], saved["revision"])
        self.assertEqual(flow_protocol.compute_revision(got), got["revision"])
        self.assertIsNone(self.store.get("flow_ffff0000"))

        # Mutable meta updates never change revision or create a version.
        upd = self.store.update_meta(
            fid, title="新标题", favorite=True, category="办公效率", tags=["星标", "常用"],
            description="新描述", triggers=["整理周报"], archived=False,
        )
        self.assertTrue(upd["ok"], upd)
        got2 = self.store.get(fid)
        self.assertEqual(got2["title"], "新标题")
        self.assertTrue(got2["favorite"])
        self.assertEqual(got2["category"], "办公效率")
        self.assertEqual(got2["tags"], ["星标", "常用"])
        self.assertEqual(got2["triggers"], ["整理周报"])
        self.assertEqual(got2["revision"], saved["revision"])
        self.assertEqual(got2["version"], 1)
        self.assertEqual(flow_protocol.compute_revision(got2), got2["revision"])
        lv = self.store.list_versions(fid)
        self.assertEqual(lv["current_version"], 1)
        self.assertEqual(len(lv["versions"]), 1)

    def test_save_new_on_conflict_modes_and_invalid_id_reassignment(self):
        flow = make_flow("冲突测试", flow_id="flow_fixed001")
        s1 = self.store.save_new(flow, on_conflict="error")
        self.assertTrue(s1["ok"])
        self.assertEqual(s1["flow_id"], "flow_fixed001")

        dup = self.store.save_new(flow, on_conflict="error")
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["error_code"], "E_FLOW_EXISTS")

        s2 = self.store.save_new(flow)  # default on_conflict="new_id"
        self.assertTrue(s2["ok"])
        self.assertNotEqual(s2["flow_id"], "flow_fixed001")

        weird = make_flow("无ID", flow_id="../bad")
        s3 = self.store.save_new(weird, on_conflict="error")
        self.assertTrue(s3["ok"])
        self.assertRegex(s3["flow_id"], r"^flow_[a-z0-9]{4,32}$")
        self.assertEqual(len(list(self.root.iterdir())), 3)

    def test_save_new_invalid_structure_writes_nothing(self):
        bad = make_flow("空步骤", steps=[])
        res = self.store.save_new(bad)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "E_FLOW_INVALID")
        self.assertTrue(res["errors"])
        self.assertFalse(res["runnable"])
        self.assertEqual(list(self.root.iterdir()), [], "invalid flow must not create folders or files")

        bad2 = make_flow("非法节点类型")
        bad2["steps"][0]["type"] = "python_eval"
        res2 = self.store.save_new(bad2)
        self.assertFalse(res2["ok"])
        self.assertEqual(list(self.root.iterdir()), [])

        # Also empty steps on a flow whose explicit flow_id is new: nothing written.
        bad3 = make_flow("非法ID附带空步骤", steps=[], flow_id="flow_newbad01")
        res3 = self.store.save_new(bad3)
        self.assertFalse(res3["ok"])
        self.assertFalse((self.root / "flow_newbad01").exists())

    def test_blocking_issues_saved_runnable_false_and_steps_kept(self):
        step = make_step("n1", side_effect=True, replayable=False, recordable=False)
        flow = make_flow("含不可回放步骤", steps=[step])
        saved = self.store.save_new(flow)
        self.assertTrue(saved["ok"], saved)
        self.assertFalse(saved["runnable"])
        self.assertTrue(saved["blocking_issues"])
        fid = saved["flow_id"]

        got = self.store.get(fid)
        self.assertFalse(got["runnable"])
        self.assertEqual(len(got["steps"]), 1, "non-replayable step must not be deleted")
        self.assertEqual(got["steps"][0]["id"], "n1")
        self.assertTrue(got["blocking_issues"])
        self.assertEqual(flow_protocol.compute_revision(got), got["revision"])

        summary = self.store.list_flows()["flows"][0]
        self.assertFalse(summary["runnable"])
        self.assertGreaterEqual(summary["blocking_count"], 1)
        self.assertEqual(summary["step_count"], 1)
        self.assertEqual(summary["node_count"], 1)
        self.assertIsNone(summary["stats"]["success_rate"])

        # Disabling the step still must not hide blocking issue, per protocol contract.
        flow2 = make_flow("禁用不可回放步骤", steps=[make_step("n1", side_effect=True, replayable=False, enabled=False)])
        saved2 = self.store.save_new(flow2)
        self.assertTrue(saved2["ok"])
        self.assertFalse(saved2["runnable"])

    def test_is_tool_and_revalidate_keep_revision_valid(self):
        fid = self.store.save_new(make_flow("工具标记"))["flow_id"]
        upd = self.store.update_meta(fid, is_tool=True)
        self.assertTrue(upd["ok"], upd)
        got = self.store.get(fid)
        self.assertTrue(got["is_tool"])
        self.assertTrue(json.loads((self.root / fid / "meta.json").read_text(encoding="utf-8"))["is_tool"])
        self.assertEqual(flow_protocol.compute_revision(got), got["revision"])

        self.assertFalse(self.store.update_meta(fid, is_tool="yes")["ok"])
        upd2 = self.store.update_meta(fid, is_tool=False)
        self.assertTrue(upd2["ok"])
        got2 = self.store.get(fid)
        self.assertFalse(got2["is_tool"])
        self.assertEqual(flow_protocol.compute_revision(got2), got2["revision"])

        # revalidate updates blocking_issues/runnable while keeping hashes valid on disk.
        reg_ok = FakeRegistry({"file_read": fake_spec(replayable=True, recordable=True)})
        step = make_step("n1", side_effect=True, replayable=True, recordable=True)
        # Remove explicit replayable so registry metadata drives defaults.
        step_no_flags = {k: v for k, v in step.items() if k not in ("replayable", "recordable")}
        f2 = make_flow("动态校验流程", steps=[step_no_flags])
        fid2 = self.store.save_new(f2, registry=reg_ok)["flow_id"]
        self.assertTrue(self.store.get(fid2)["runnable"])
        reg_bad = FakeRegistry({"file_read": fake_spec(replayable=False, recordable=False)})
        rep = self.store.revalidate(fid2, registry=reg_bad)
        self.assertFalse(rep["runnable"])
        self.assertTrue(rep["blocking_issues"])
        got3 = self.store.get(fid2)
        self.assertFalse(got3["runnable"])
        self.assertEqual(flow_protocol.compute_revision(got3), got3["revision"])
        self.assertEqual(self.store.list_versions(fid2)["current_version"], 1)
        # Also historical snapshot stays loadable with valid hash.
        got_h1 = self.store.get(fid2, version=1)
        self.assertIsNotNone(got_h1)
        self.assertEqual(flow_protocol.compute_revision(got_h1), got_h1["revision"])

    # ------------------------------------------------------------------
    # Versioning, rollback, diff, tamper
    # ------------------------------------------------------------------
    def test_save_version_immutable_history_and_invalid_atomic(self):
        fid = self.store.save_new(make_flow("版本流程", args={"value": "v1_text"}))["flow_id"]
        v1_bytes_before = (self.root / fid / "versions" / "v1.json").read_bytes()
        flow_json_v1 = (self.root / fid / "flow.json").read_bytes()

        s2 = self.store.save_version(
            fid, lambda cur: cur["steps"][0]["args"].update({"value": "v2_text"}),
            change_note="修改参数", source="edit",
        )
        self.assertTrue(s2["ok"], s2)
        self.assertEqual(s2["version"], 2)
        self.assertEqual((self.root / fid / "versions" / "v1.json").read_bytes(), v1_bytes_before)

        lv = self.store.list_versions(fid)
        self.assertEqual(lv["current_version"], 2)
        self.assertEqual([v["version"] for v in lv["versions"]], [2, 1])
        self.assertEqual(lv["versions"][1]["change_note"], "初始保存")
        self.assertEqual(lv["versions"][0]["change_note"], "修改参数")
        self.assertTrue(all(v["runnable"] for v in lv["versions"]))

        g1 = self.store.get(fid, version=1)
        self.assertEqual(g1["steps"][0]["args"]["value"], "v1_text")
        self.assertEqual(g1["version"], 1)
        self.assertEqual(flow_protocol.compute_revision(g1), g1["revision"])
        g2 = self.store.get(fid)
        self.assertEqual(g2["steps"][0]["args"]["value"], "v2_text")
        self.assertEqual(g2["parent_revision"], g1["revision"])
        # Historical snapshot overlaid with current meta but keeps own revision/version.
        self.store.update_meta(fid, title="改名后标题")
        g1_after = self.store.get(fid, version=1)
        self.assertEqual(g1_after["title"], "改名后标题")
        self.assertEqual(g1_after["version"], 1)
        self.assertEqual(g1_after["revision"], g1["revision"])
        self.assertEqual(flow_protocol.compute_revision(g1_after), g1_after["revision"])

        # Invalid save_version writes nothing at all.
        flow_json_v2 = (self.root / fid / "flow.json").read_bytes()
        bad_cand = self.store.get(fid)
        bad_cand["steps"] = []
        bad_res = self.store.save_version(fid, bad_cand, change_note="非法更新")
        self.assertFalse(bad_res["ok"])
        self.assertEqual(bad_res["error_code"], "E_FLOW_INVALID")
        self.assertTrue(bad_res["errors"])
        self.assertEqual((self.root / fid / "flow.json").read_bytes(), flow_json_v2)
        self.assertFalse((self.root / fid / "versions" / "v3.json").exists())
        self.assertEqual(self.store.list_versions(fid)["current_version"], 2)

        # Callable returning a dict explicitly also works; missing flow returns error.
        ret_dict = self.store.save_version(fid, lambda cur: {**cur, "variables": {"k": 1}})
        self.assertTrue(ret_dict["ok"])
        self.assertEqual(ret_dict["version"], 3)
        self.assertFalse(self.store.save_version("flow_missing1", lambda c: c)["ok"])
        self.assertIsNone(self.store.get(fid, version=99))

    def test_rollback_and_diff_versions(self):
        fid = self.store.save_new(make_flow("差异流程", args={"value": "aaa"}))["flow_id"]
        cand2 = self.store.get(fid)
        cand2["steps"][0]["args"]["value"] = "bbb"
        cand2["steps"].append(make_step("n2", name="第二步", args={"k": 2}))
        s2 = self.store.save_version(fid, cand2, change_note="加节点改参数")
        self.assertTrue(s2["ok"])

        diff_res = self.store.diff_versions(fid, 1, 2)
        self.assertTrue(diff_res["ok"], diff_res)
        diff = diff_res["diff"]
        self.assertEqual(diff.get("from_version"), 1)
        self.assertEqual(diff.get("to_version"), 2)
        added_ids = [x["id"] for x in diff.get("added_nodes", [])]
        changed_ids = [x["id"] for x in diff.get("changed_nodes", [])]
        self.assertIn("n2", added_ids)
        self.assertIn("n1", changed_ids)

        self.assertEqual(self.store.diff_versions(fid, 1, 99)["error_code"], "E_VERSION_NOT_FOUND")
        self.assertEqual(self.store.rollback_to_version(fid, 99)["error_code"], "E_VERSION_NOT_FOUND")

        rb = self.store.rollback_to_version(fid, 1)
        self.assertTrue(rb["ok"], rb)
        self.assertEqual(rb["version"], 3)
        self.assertEqual(rb["rolled_back_from_version"], 1)
        lv = self.store.list_versions(fid)
        self.assertEqual(lv["current_version"], 3)
        self.assertEqual([v["version"] for v in lv["versions"]], [3, 2, 1])
        self.assertEqual(lv["versions"][0]["update_source"], "rollback")
        g3 = self.store.get(fid)
        g1 = self.store.get(fid, version=1)
        self.assertEqual(g3["steps"], g1["steps"])
        self.assertEqual(g3["parent_revision"], s2["revision"])
        self.assertEqual(flow_protocol.compute_revision(g3), g3["revision"])

    def test_tamper_detection_and_graceful_list_export_delete(self):
        fid = self.store.save_new(make_flow("防篡改流程", args={"value": "safe"}))["flow_id"]
        folder = self.root / fid
        flow_path = folder / "flow.json"
        tampered = json.loads(flow_path.read_text(encoding="utf-8"))
        tampered["steps"][0]["args"]["value"] = "evil_modified"
        flow_path.write_text(json.dumps(tampered, ensure_ascii=False, indent=2), encoding="utf-8")

        with self.assertRaises(FlowStoreError):
            self.store.get(fid)
        with self.assertRaises(FlowStoreError):
            self.store._load_program(fid)

        exp = self.store.export_flow(fid)
        self.assertFalse(exp["ok"])
        listed = self.store.list_flows()
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["total"], 1)
        broken = listed["flows"][0]
        self.assertFalse(broken["ok_load"])
        self.assertIn("load_error", broken)
        self.assertFalse(broken["runnable"])

        # delete() removes a tampered folder without requiring loading it.
        self.assertTrue(self.store.delete(fid)["ok"])
        self.assertFalse(folder.exists())
        self.assertEqual(self.store.delete(fid)["error_code"], "E_FLOW_NOT_FOUND")

        # Also version snapshot tampering raises on historical read, not on get() of current.
        fid2 = self.store.save_new(make_flow("历史防篡改"))["flow_id"]
        v1_path = self.root / fid2 / "versions" / "v1.json"
        v1_doc = json.loads(v1_path.read_text(encoding="utf-8"))
        v1_doc["variables"] = {"injected": True}
        v1_path.write_text(json.dumps(v1_doc, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(FlowStoreError):
            self.store.get(fid2, version=1)
        self.assertIsNotNone(self.store.get(fid2))

    def test_thread_concurrent_save_version_no_lost_updates(self):
        fid = self.store.save_new(make_flow("并发流程"))["flow_id"]
        results = []
        lock = threading.Lock()

        def worker(idx: int):
            for j in range(3):
                res = self.store.save_version(
                    fid, lambda cur: cur["variables"].update({f"t{idx}_{j}": idx * 10 + j}),
                    change_note=f"并发 {idx}-{j}", source="edit",
                )
                with lock:
                    results.append(res)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertTrue(all(r.get("ok") for r in results), results)
        versions = sorted(r["version"] for r in results)
        self.assertEqual(versions, list(range(2, 14)))
        lv = self.store.list_versions(fid)
        self.assertEqual(lv["current_version"], 13)
        self.assertEqual(len(lv["versions"]), 13)
        got = self.store.get(fid)
        self.assertEqual(flow_protocol.compute_revision(got), got["revision"])
        self.assertEqual(len(got["variables"]), 12)

    # ------------------------------------------------------------------
    # update_meta / triggers / list_flows
    # ------------------------------------------------------------------
    def test_update_meta_validation_rules(self):
        fid = self.store.save_new(make_flow("元数据"))["flow_id"]
        for bad_kwargs in (
            {"title": ""}, {"title": "   "}, {"title": "x" * 81}, {"title": 123},
            {"description": "x" * 501}, {"favorite": "yes"}, {"favorite": 1},
            {"archived": 0}, {"category": "a/b"}, {"category": "a\\b"}, {"category": "x" * 41},
            {"tags": "not_list"}, {"tags": ["ok", ""]}, {"tags": ["x" * 25]},
            {"tags": [f"t{i}" for i in range(21)]},
        ):
            res = self.store.update_meta(fid, **bad_kwargs)
            self.assertFalse(res["ok"], f"expected failure for {bad_kwargs}")
            self.assertEqual(res["error_code"], "E_INVALID_META")

        # Category empty string normalizes to 未分类; tags dedupe order preserved.
        ok = self.store.update_meta(fid, category="   ", tags=["甲", "乙", "甲"], description="")
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["meta"]["category"], "未分类")
        self.assertEqual(ok["meta"]["tags"], ["甲", "乙"])

    def test_triggers_normalize_reserved_and_cross_flow_conflict(self):
        f_a = make_flow("流程甲", triggers=["  周报汇总。 "])
        sa = self.store.save_new(f_a)
        self.assertTrue(sa["ok"], sa)
        fid_a = sa["flow_id"]
        self.assertEqual(self.store.get(fid_a)["triggers"], ["周报汇总"])

        # Conflict on another flow uses normalized comparison and reports conflict info.
        s_b = self.store.save_new(make_flow("流程乙"))
        fid_b = s_b["flow_id"]
        conflict = self.store.update_meta(fid_b, triggers=["，周报汇总！"])
        self.assertFalse(conflict["ok"])
        self.assertEqual(conflict["error_code"], "E_TRIGGER_CONFLICT")
        self.assertEqual(conflict["conflict_flow_id"], fid_a)
        self.assertEqual(conflict["conflict_title"], "流程甲")
        self.assertEqual(self.store.get(fid_b)["triggers"], [])

        # Reserved words rejected even after punctuation/whitespace normalization.
        for word in ("停止", " 停止。 ", "，急停！", "取消", "脚本库"):
            r = self.store.update_meta(fid_b, triggers=[word])
            self.assertFalse(r["ok"])
            self.assertEqual(r["error_code"], "E_TRIGGER_RESERVED")

        # Length & count bounds.
        self.assertEqual(self.store.update_meta(fid_b, triggers=["一"])["error_code"], "E_INVALID_META")
        self.assertEqual(self.store.update_meta(fid_b, triggers=[f"词{i:02d}" for i in range(11)])["error_code"], "E_INVALID_META")

        # Self update keeps own triggers; clearing releases them for another flow.
        keep = self.store.update_meta(fid_a, triggers=["周报汇总", "周报汇总", "汇总周报"])
        self.assertTrue(keep["ok"])
        self.assertEqual(keep["meta"]["triggers"], ["周报汇总", "汇总周报"])
        self.assertTrue(self.store.update_meta(fid_a, triggers=[])["ok"])
        rebind = self.store.update_meta(fid_b, triggers=["周报汇总"])
        self.assertTrue(rebind["ok"], rebind)

        # save_new with conflicting triggers fails cleanly without creating a folder.
        before_dirs = sorted(p.name for p in self.root.iterdir())
        bad_save = self.store.save_new(make_flow("抢触发词", triggers=["周报汇总"]))
        self.assertFalse(bad_save["ok"])
        self.assertEqual(bad_save["error_code"], "E_TRIGGER_CONFLICT")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), before_dirs)

    def test_list_flows_filtering_sorting_and_categories(self):
        props = {"inv_no": {"type": "string", "title": "发票编号"}}
        ui = {"inv_no": {"label": "发票号码", "ui": "text", "help": ""}}
        f1 = make_flow("财务报表整理", properties=props, param_ui=ui, category="财务", tags=["月度"], triggers=["整理财报"])
        f2 = make_flow("邮件自动归档", category="办公", tags=["邮箱"], triggers=["收邮件"])
        f3 = make_flow("库存同步", category="仓储", tags=["SKU"])
        a = self.store.save_new(f1)["flow_id"]
        b = self.store.save_new(f2)["flow_id"]
        c = self.store.save_new(f3)["flow_id"]
        self.store.update_meta(b, favorite=True)

        # Make a newer non-favorite flow after favorite to prove favorite-first ordering.
        f4 = make_flow("财务对账助手", category="财务")
        d = self.store.save_new(f4)["flow_id"]
        self.store.update_meta(d, favorite=False)

        all_res = self.store.list_flows()
        self.assertTrue(all_res["ok"])
        self.assertEqual(all_res["total"], 4)
        self.assertEqual(all_res["all_total"], 4)
        self.assertTrue(all_res["flows"][0]["favorite"])
        self.assertIn("财务", all_res["categories"])
        self.assertIn("办公", all_res["categories"])
        self.assertIn("未分类", all_res["categories"])

        by_title = self.store.list_flows(query="邮件")["flows"]
        self.assertEqual([x["flow_id"] for x in by_title], [b])
        by_tag = self.store.list_flows(query="sku")["flows"]
        self.assertEqual([x["flow_id"] for x in by_tag], [c])
        by_trigger = self.store.list_flows(query="收邮件")["flows"]
        self.assertEqual([x["flow_id"] for x in by_trigger], [b])
        by_param_label = self.store.list_flows(query="发票号码")["flows"]
        self.assertEqual([x["flow_id"] for x in by_param_label], [a])
        by_param_name = self.store.list_flows(query="INV_NO")["flows"]
        self.assertEqual([x["flow_id"] for x in by_param_name], [a])

        self.assertEqual(self.store.list_flows(category="财务")["total"], 2)
        self.assertEqual(self.store.list_flows(category="全部")["total"], 4)
        self.assertEqual(self.store.list_flows(favorites_only=True)["total"], 1)
        self.assertTrue(all(x["favorite"] for x in self.store.list_flows(favorites_only=True)["flows"]))

        # Archive flow b: excluded by default, included on request, categories exclude its unique tags/category.
        self.store.update_meta(b, archived=True, category="归档专属分类")
        self.assertEqual(self.store.list_flows()["total"], 3)
        self.assertEqual(self.store.list_flows()["all_total"], 3)
        self.assertNotIn("归档专属分类", self.store.list_flows()["categories"])
        inc = self.store.list_flows(include_archived=True)
        self.assertEqual(inc["all_total"], 3)
        self.assertEqual(inc["total"], 4)
        self.assertTrue(all(self.store.get(x["flow_id"]) is not None for x in inc["flows"]))
        for item in all_res["flows"]:
            self.assertIsNone(item["stats"]["success_rate"])

    # ------------------------------------------------------------------
    # Runs, stats, logs, sensitive redaction, pruning
    # ------------------------------------------------------------------
    def test_run_lifecycle_and_formal_success_rate_stats(self):
        fid = self.store.save_new(make_flow("运行流程"))["flow_id"]
        s = self.store.start_run(fid, params={"x": "1"}, trigger="voice")
        self.assertTrue(s["ok"], s)
        rid1 = s["run"]["run_id"]
        self.assertEqual(s["run"]["status"], "running")
        self.assertEqual(s["run"]["trigger"], "voice")
        # Running run does NOT affect formal finished stats yet.
        st0 = self.store.stats(fid)
        self.assertEqual(st0["runs"], 0)
        self.assertIsNone(st0["success_rate"])

        self.store.append_run_log(fid, rid1, {"step_id": "n1", "msg": "started"})
        self.store.add_healing_event(fid, rid1, {"node_id": "n1", "strategy": "relocate"})
        self.store.update_run_progress(fid, rid1, {"executed": 1, "verified_count": 0, "debug_state": {"phase": "run"}, "ok": True})
        mid = self.store.get_run(fid, rid1)
        self.assertEqual(len(mid["steps_log"]), 1)
        self.assertEqual(len(mid["healing_events"]), 1)
        self.assertEqual(mid["executed"], 1)
        self.assertNotIn("ok", mid.get("debug_state", {}))

        fin1 = self.store.finish_run(fid, rid1, ok=True, verified=True, outputs={"path": "out.txt"}, executed=2, verified_count=2)
        self.assertTrue(fin1["ok"])
        self.assertEqual(fin1["run"]["status"], "done")
        self.assertTrue(fin1["run"]["ok"] and fin1["run"]["verified"])
        self.assertIsNotNone(fin1["run"]["duration_ms"])
        self.assertEqual(fin1["stats"]["success_rate"], 1.0)
        self.assertEqual(fin1["stats"]["runs"], 1)

        rid2 = self.store.start_run(fid)["run"]["run_id"]
        self.store.finish_run(fid, rid2, ok=False, verified=False, error_code="E_STEP_FAIL", error="步骤失败")
        st2 = self.store.stats(fid)
        self.assertEqual(st2["runs"], 2)
        self.assertEqual(st2["success_runs"], 1)
        self.assertEqual(st2["verified_runs"], 1)
        self.assertEqual(st2["failed_runs"], 1)
        self.assertEqual(st2["success_rate"], 0.5)
        self.assertFalse(st2["last_ok"])
        self.assertEqual(st2["last_error_code"], "E_STEP_FAIL")
        self.assertIsNotNone(st2["last_run_at"])

        # Debug and dry-run runs do not affect formal success_rate but are tracked and listed.
        rid_dbg = self.store.start_run(fid, debug=True)["run"]["run_id"]
        self.store.finish_run(fid, rid_dbg, ok=True, verified=True)
        rid_dry = self.store.start_run(fid, dry_run=True)["run"]["run_id"]
        self.store.finish_run(fid, rid_dry, ok=True, verified=True)
        st3 = self.store.stats(fid)
        self.assertEqual(st3["runs"], 2)
        self.assertEqual(st3["success_rate"], 0.5)
        self.assertEqual(st3["debug_runs"], 1)
        self.assertEqual(st3["dry_runs"], 1)
        self.assertFalse(st3["last_ok"])  # last_ok reflects latest formal run only

        lr = self.store.list_runs(fid, limit=50)
        self.assertTrue(lr["ok"])
        self.assertEqual(lr["total"], 4)
        run_ids = {r["run_id"] for r in lr["runs"]}
        self.assertTrue({rid1, rid2, rid_dbg, rid_dry}.issubset(run_ids))

        # Cancelled formal run counts in failed_runs & cancelled_runs.
        rid_c = self.store.start_run(fid)["run"]["run_id"]
        self.store.finish_run(fid, rid_c, ok=True, verified=True, cancelled=True)
        st4 = self.store.recompute_stats(fid)
        self.assertEqual(st4["runs"], 3)
        self.assertEqual(st4["cancelled_runs"], 1)
        self.assertEqual(st4["failed_runs"], 2)
        self.assertEqual(st4["success_runs"], 1)
        self.assertEqual(st4["success_rate"], round(1 / 3, 4))
        self.assertEqual(self.store.stats(fid), st4)
        meta_on_disk = json.loads((self.root / fid / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta_on_disk["stats"]["runs"], 3)

        # Cross-flow and global list_runs isolation.
        fid_other = self.store.save_new(make_flow("别的流程"))["flow_id"]
        self.assertEqual(self.store.list_runs(fid_other)["total"], 0)
        self.assertFalse(self.store.list_runs(fid_other)["ok"] is False)
        self.assertFalse(self.store.list_runs("flow_nonexist9")["ok"])
        self.assertEqual(self.store.list_runs(None)["total"], 5)
        self.assertEqual(self.store.list_runs("")["total"], 5)

        # Missing run log append is a safe no-op; finish missing run returns error dict.
        self.store.append_run_log(fid, "run_notfound1", {"x": 1})
        self.assertFalse(self.store.finish_run(fid, "run_notfound1", ok=True, verified=True)["ok"])
        self.assertIsNone(self.store.get_run(fid, "bad_run_id"))

    def test_sensitive_values_never_appear_in_run_files_raw_bytes(self):
        props = {
            "api_password": {"type": "string", "sensitive": True},
            "token": {"type": "string", "sensitive": True},
            "username": {"type": "string"},
        }
        fid = self.store.save_new(make_flow("敏感参数流程", properties=props))["flow_id"]
        s1 = "Zx9SecretPwd_778899aa"
        s2 = "Qw8NestedPass_112233bb"
        s3 = "Ak7KeyValue_445566cc"
        s4 = "Tk6TokenVal_667788dd"
        s5 = "Cd5Credential_990011ee"
        s6 = "LogSecret_556677ff"
        s7 = "OutSecret_889900gg"
        secrets = [s1, s2, s3, s4, s5, s6, s7]

        params = {
            "api_password": s1,
            "token": s2,
            "username": "alice",
            "note_with_secret": f"prefix-{s1}-suffix",
            "nested": {"password": s3, "safe": "ok"},
            "arr": [{"api_key": s4}, {"credential": s5}],
        }
        s = self.store.start_run(fid, params=params, trigger="manual")
        self.assertTrue(s["ok"])
        rid = s["run"]["run_id"]
        ps = s["run"]["params_summary"]
        self.assertEqual(ps["api_password"], flow_store_mod.SENSITIVE_PLACEHOLDER)
        self.assertEqual(ps["token"], flow_store_mod.SENSITIVE_PLACEHOLDER)
        self.assertEqual(ps["nested"]["password"], flow_store_mod.SENSITIVE_PLACEHOLDER)
        self.assertEqual(ps["username"], "alice")

        self.store.append_run_log(fid, rid, {"password": s6, "msg": "m" * 5000, "detail": "x" * 3000})
        self.store.add_healing_event(fid, rid, {"secret": s6, "hint": "ok"})
        self.store.finish_run(
            fid, rid, ok=True, verified=True,
            outputs={"api_key": s7, "summary": "normal"}, error="",
        )

        folder = self.root / fid
        files = [p for p in folder.rglob("*") if p.is_file()]
        self.assertGreaterEqual(len(files), 4)
        for fp in files:
            raw = fp.read_bytes()
            for sec in secrets:
                self.assertNotIn(sec.encode("utf-8"), raw, f"secret leaked in {fp.name}")
        rec = self.store.get_run(fid, rid)
        self.assertEqual(rec["outputs"]["api_key"], flow_store_mod.SENSITIVE_PLACEHOLDER)
        self.assertEqual(rec["outputs"]["summary"], "normal")
        self.assertEqual(len(rec["steps_log"][0]["msg"]), 2000)
        self.assertLessEqual(len(rec["steps_log"][0]["detail"]), 2000)

    def test_list_runs_sorting_pagination_and_status_filter(self):
        fid = self.store.save_new(make_flow("分页流程"))["flow_id"]
        run_ids = []
        for i in range(5):
            r = self.store.start_run(fid, run_id=f"run_page{i:04d}")["run"]["run_id"]
            run_ids.append(r)
            self.store.finish_run(fid, r, ok=(i % 2 == 0), verified=(i % 2 == 0))
        # Pin exact deterministic started_at values on run files (run files carry no content hash).
        for i, rid in enumerate(run_ids):
            p = self.root / fid / "runs" / f"{rid}.json"
            rec = json.loads(p.read_text(encoding="utf-8"))
            rec["started_at"] = 1000.0 + i * 100.0
            rec["status"] = "done" if i % 2 == 0 else "error"
            p.write_text(json.dumps(rec, ensure_ascii=False), encoding="utf-8")

        page1 = self.store.list_runs(fid, limit=2, offset=0)
        self.assertTrue(page1["ok"])
        self.assertEqual(page1["total"], 5)
        self.assertEqual([r["run_id"] for r in page1["runs"]], [run_ids[4], run_ids[3]])

        page2 = self.store.list_runs(fid, limit=2, offset=2)
        self.assertEqual([r["run_id"] for r in page2["runs"]], [run_ids[2], run_ids[1]])
        self.assertEqual(page2["total"], 5)

        tail = self.store.list_runs(fid, limit=50, offset=4)
        self.assertEqual([r["run_id"] for r in tail["runs"]], [run_ids[0]])

        only_done = self.store.list_runs(fid, status="done")
        self.assertEqual(only_done["total"], 3)
        self.assertTrue(all(r["status"] == "done" for r in only_done["runs"]))

        capped = self.store.list_runs(fid, limit=99999, offset=0)
        self.assertLessEqual(len(capped["runs"]), 200)
        self.assertEqual(capped["total"], 5)

    def test_prune_runs_caps_max_kept_and_keeps_newest(self):
        fid = self.store.save_new(make_flow("裁剪流程"))["flow_id"]
        with mock.patch.object(flow_store_mod, "MAX_RUNS_KEPT", 5):
            rids = []
            for _ in range(8):
                rid = self.store.start_run(fid)["run"]["run_id"]
                rids.append(rid)
                # Ensure distinct mtime ordering monotonic with creation.
                os.utime(self.root / fid / "runs" / f"{rid}.json", None)
                time.sleep(0.01)
            left = sorted(p.name for p in (self.root / fid / "runs").glob("run_*.json"))
            self.assertEqual(len(left), 5)
            self.assertIn(f"{rids[-1]}.json", left)
            self.assertNotIn(f"{rids[0]}.json", left)
            self.assertTrue(self.store.finish_run(fid, rids[-1], ok=True, verified=True)["ok"])

    # ------------------------------------------------------------------
    # Export / Import
    # ------------------------------------------------------------------
    def test_export_import_roundtrip_scrubs_secrets_and_preserves_history(self):
        sec_default = "DefSecret_123456xyz"
        sec_literal = "LitSecret_987654xyz"
        props = {
            "secret_pwd": {"type": "string", "sensitive": True, "default": sec_default},
            "folder": {"type": "string", "default": "C:\\Work"},
        }
        flow = make_flow(
            '导出/测:试? "标题"', properties=props,
            args={"password": sec_literal, "safe_arg": "keep_me", "ref": "${params.folder}"},
            triggers=["导出测试触发词"], favorite=True, category="财务",
        )
        flow["param_ui"] = {"secret_pwd": {"label": "密码", "ui": "text", "help": "运行时输入"}}
        s1 = self.store.save_new(flow)
        self.assertTrue(s1["ok"], s1)
        orig_id = s1["flow_id"]
        self.assertTrue(self.store.get(orig_id)["runnable"])  # args literal password is not a blocking issue

        cand = self.store.get(orig_id)
        cand["steps"][0]["args"]["safe_arg"] = "keep_me_v2"
        s2 = self.store.save_version(orig_id, cand, change_note="v2变更")
        self.assertTrue(s2["ok"])
        self.store.start_run(orig_id)  # create a run record to optionally include
        r_ids = self.store.list_runs(orig_id)["runs"]
        self.store.finish_run(orig_id, r_ids[0]["run_id"], ok=True, verified=True)

        export_dir = self.base / "exports"
        export_dir.mkdir()
        exp = self.store.export_flow(orig_id, target_dir=str(export_dir), include_versions=True, include_runs=True)
        self.assertTrue(exp["ok"], exp)
        self.assertTrue(exp["filename"].endswith(".dsflow.json"))
        self.assertTrue(exp["filename"].startswith("导出_测_试") or exp["filename"].endswith(".dsflow.json"))
        fp = Path(exp["path"])
        self.assertTrue(fp.is_file())
        self.assertEqual(exp["bytes"], fp.stat().st_size)
        self.assertEqual(exp["sha256"], hashlib.sha256(fp.read_bytes()).hexdigest())

        bundle = json.loads(fp.read_text(encoding="utf-8"))
        self.assertEqual(bundle["bundle_format"], "ds-flow-bundle/1")
        check_b = {k: v for k, v in bundle.items() if k != "bundle_sha256"}
        expected_bhash = hashlib.sha256(
            json.dumps(check_b, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        self.assertEqual(bundle["bundle_sha256"], expected_bhash)
        self.assertEqual(exp["bundle_sha256"], expected_bhash)
        self.assertNotIn("triggers", bundle["meta"])
        self.assertIn("versions", bundle)
        self.assertIn("runs", bundle)

        raw_text = fp.read_text(encoding="utf-8")
        self.assertNotIn(sec_default, raw_text)
        self.assertNotIn(sec_literal, raw_text)
        self.assertIn("keep_me_v2", raw_text)
        self.assertNotIn("default", bundle["flow"]["inputs_schema"]["properties"]["secret_pwd"])

        # Default target_dir (root.parent / flow_exports) also works when omitted.
        exp_default = self.store.export_flow(orig_id)
        self.assertTrue(exp_default["ok"], exp_default)
        self.assertTrue(Path(exp_default["path"]).is_file())
        self.assertEqual(Path(exp_default["path"]).parent, (self.root.parent / "flow_exports").resolve())

        # Import from file path -> brand new flow, history preserved, triggers cleared.
        imp = self.store.import_flow(str(fp))
        self.assertTrue(imp["ok"], imp)
        new_id = imp["flow_id"]
        self.assertNotEqual(new_id, orig_id)
        self.assertEqual(imp["original_flow_id"], orig_id)
        self.assertTrue(imp["triggers_cleared"])
        self.assertTrue(imp["sensitive_defaults_cleared"])
        self.assertTrue(imp["runnable"])
        self.assertEqual(imp["version_count"], 2)
        self.assertEqual(imp["version"], 2)
        self.assertEqual(imp["title"], self.store.get(orig_id)["title"])

        got_new = self.store.get(new_id)
        self.assertEqual(got_new["triggers"], [])
        self.assertFalse(got_new["favorite"])
        self.assertEqual(got_new["category"], "财务")
        self.assertNotIn("default", got_new["inputs_schema"]["properties"]["secret_pwd"])
        self.assertEqual(got_new["steps"][0]["args"]["password"], "")
        self.assertEqual(got_new["steps"][0]["args"]["safe_arg"], "keep_me_v2")
        self.assertEqual(flow_protocol.compute_revision(got_new), got_new["revision"])

        lv_new = self.store.list_versions(new_id)
        self.assertEqual(lv_new["current_version"], 2)
        self.assertEqual(len(lv_new["versions"]), 2)
        g_v1 = self.store.get(new_id, version=1)
        self.assertEqual(g_v1["steps"][0]["args"]["safe_arg"], "keep_me")
        self.assertEqual(flow_protocol.compute_revision(g_v1), g_v1["revision"])
        self.assertEqual(self.store.get(new_id)["steps"][0]["args"]["safe_arg"], "keep_me_v2")

        # Original flow untouched; no run records imported implicitly.
        self.assertEqual(self.store.get(orig_id)["triggers"], ["导出测试触发词"])
        self.assertEqual(self.store.list_runs(new_id)["total"], 0)

        # Import from JSON text string and from bare flow doc both mint distinct ids.
        imp_text = self.store.import_flow(fp.read_text(encoding="utf-8"), include_history=False)
        self.assertTrue(imp_text["ok"], imp_text)
        self.assertEqual(imp_text["version_count"], 1)
        self.assertEqual(self.store.list_versions(imp_text["flow_id"])["current_version"], 1)

        bare = self.store.get(orig_id)
        imp_bare = self.store.import_flow(bare)
        self.assertTrue(imp_bare["ok"], imp_bare)
        self.assertNotIn(imp_bare["flow_id"], {orig_id, new_id, imp_text["flow_id"]})

    def test_import_rejects_tampered_unsupported_invalid_large_and_bad_history(self):
        fid = self.store.save_new(make_flow("导入负例源"))["flow_id"]
        export_dir = self.base / "exp_neg"
        export_dir.mkdir()
        exp = self.store.export_flow(fid, target_dir=str(export_dir))
        self.assertTrue(exp["ok"])
        bundle = json.loads(Path(exp["path"]).read_text(encoding="utf-8"))

        tampered = copy.deepcopy(bundle)
        tampered["flow"]["title"] = "被外部改过"
        r_tamper = self.store.import_flow(tampered)
        self.assertFalse(r_tamper["ok"])
        self.assertEqual(r_tamper["error_code"], "E_IMPORT_TAMPERED")

        bad_ver = copy.deepcopy(bundle)
        bad_ver["bundle_format"] = "ds-flow-bundle/99"
        r_ver = self.store.import_flow(bad_ver)
        self.assertFalse(r_ver["ok"])
        self.assertEqual(r_ver["error_code"], "E_IMPORT_VERSION_UNSUPPORTED")

        r_nonflow = self.store.import_flow({"hello": "world"})
        self.assertFalse(r_nonflow["ok"])
        self.assertEqual(r_nonflow["error_code"], "E_IMPORT_INVALID")
        self.assertIn("ds-flow", r_nonflow["error"])

        # Non-flow JSON file.
        nf_path = self.base / "plain.json"
        nf_path.write_text('{"foo": 1}', encoding="utf-8")
        self.assertEqual(self.store.import_flow(str(nf_path))["error_code"], "E_IMPORT_INVALID")

        # Missing file and bad suffix and invalid JSON text.
        self.assertFalse(self.store.import_flow(str(self.base / "missing.json"))["ok"])
        bad_suffix = self.base / "note.txt"
        bad_suffix.write_text("{}", encoding="utf-8")
        self.assertFalse(self.store.import_flow(str(bad_suffix))["ok"])
        self.assertFalse(self.store.import_flow("{not valid json")["ok"])

        # > 4MiB JSON text and > 4MiB file are rejected before parsing.
        big_text = '{"pad":"' + ("a" * (4 * 1024 * 1024 + 64)) + '"}'
        self.assertEqual(self.store.import_flow(big_text)["error_code"], "E_IMPORT_TOO_LARGE")
        big_file = self.base / "big.dsflow.json"
        big_file.write_text(big_text, encoding="utf-8")
        self.assertEqual(self.store.import_flow(str(big_file))["error_code"], "E_IMPORT_TOO_LARGE")

        # Bare ds-flow doc with structural error -> E_FLOW_INVALID, no new flow written.
        count_before = len(self.store.list_flows()["flows"])
        r_bad_struct = self.store.import_flow(make_flow("坏结构", steps=[]))
        self.assertFalse(r_bad_struct["ok"])
        self.assertEqual(r_bad_struct["error_code"], "E_FLOW_INVALID")
        self.assertEqual(len(self.store.list_flows()["flows"]), count_before)

        # Construct signed bundle with non-contiguous out-of-order historical versions incl. an invalid one.
        self.store.save_version(fid, lambda c: c["steps"][0]["args"].update({"value": "newer"}))
        v_early = self.store.get(fid, version=1)
        v_early["version"] = 2
        v_mid = copy.deepcopy(v_early)
        v_mid["version"] = 7
        v_mid["steps"][0]["args"]["value"] = "mid_value"
        flow_protocol.finalize_revision(v_mid)
        cur = self.store.get(fid)
        v_bad = copy.deepcopy(v_early)
        v_bad["version"] = 50
        v_bad["steps"] = []  # invalid -> skipped
        custom = {
            "bundle_format": "ds-flow-bundle/1",
            "exported_at": time.time(),
            "app": "DictaScript",
            "flow": cur,
            "meta": {"title": cur["title"]},
            "versions": [v_mid, v_bad, v_early],
        }
        custom["bundle_sha256"] = hashlib.sha256(
            json.dumps(custom, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        r_custom = self.store.import_flow(custom)
        self.assertTrue(r_custom["ok"], r_custom)
        cid = r_custom["flow_id"]
        lv = self.store.list_versions(cid)
        self.assertEqual(lv["current_version"], 3)
        self.assertEqual([v["version"] for v in lv["versions"]], [3, 2, 1])
        self.assertFalse((self.root / cid / "versions" / "v4.json").exists())
        self.assertEqual(r_custom["version_count"], 3)
        self.assertEqual(self.store.get(cid, version=1)["steps"][0]["args"]["value"], "hello")
        self.assertEqual(self.store.get(cid, version=2)["steps"][0]["args"]["value"], "mid_value")
        self.assertEqual(self.store.get(cid)["steps"][0]["args"]["value"], "newer")

    def test_export_target_dir_validation_and_include_flags(self):
        fid = self.store.save_new(make_flow("导出开关"))["flow_id"]
        nonexist = self.base / "does_not_exist_dir"
        r1 = self.store.export_flow(fid, target_dir=str(nonexist))
        self.assertFalse(r1["ok"])
        self.assertEqual(r1["error_code"], "E_INVALID_TARGET_DIR")
        self.assertFalse(nonexist.exists())

        some_file = self.base / "afile.txt"
        some_file.write_text("x", encoding="utf-8")
        r2 = self.store.export_flow(fid, target_dir=str(some_file))
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error_code"], "E_INVALID_TARGET_DIR")

        out_dir = self.base / "exp_flags"
        out_dir.mkdir()
        exp = self.store.export_flow(fid, target_dir=str(out_dir), include_versions=False, include_runs=False)
        self.assertTrue(exp["ok"])
        bundle = json.loads(Path(exp["path"]).read_text(encoding="utf-8"))
        self.assertNotIn("versions", bundle)
        self.assertNotIn("runs", bundle)

    # ------------------------------------------------------------------
    # Schedules
    # ------------------------------------------------------------------
    def test_schedule_initially_empty_and_rule_validation(self):
        self.assertEqual(self.store.list_schedules(), {"ok": True, "schedules": []})
        self.assertFalse((self.root / "_schedules.json").exists(), "never create schedules file implicitly")
        self.assertEqual(self.store.due_schedules(time.time()), [])
        self.assertFalse((self.root / "_schedules.json").exists())

        fid = self.store.save_new(make_flow("定时规则流程"))["flow_id"]
        self.assertEqual(
            self.store.set_schedule("flow_missing1", kind="daily", time_of_day="09:00")["error_code"],
            "E_FLOW_NOT_FOUND",
        )
        bad_cases = [
            {"kind": "interval", "interval_min": 1},
            {"kind": "interval", "interval_min": 2.5},
            {"kind": "interval", "interval_min": True},
            {"kind": "interval", "interval_min": 1441},
            {"kind": "daily", "time_of_day": "25:00"},
            {"kind": "daily", "time_of_day": "09:60"},
            {"kind": "daily", "time_of_day": "9:00"},
            {"kind": "daily", "time_of_day": None},
            {"kind": "weekly", "time_of_day": "09:00", "weekdays": []},
            {"kind": "weekly", "time_of_day": "09:00", "weekdays": [7]},
            {"kind": "weekly", "time_of_day": "09:00", "weekdays": [True]},
            {"kind": "weekly", "time_of_day": "09:00", "weekdays": [0.0]},
            {"kind": "hourly"},
            {"kind": "daily", "time_of_day": "09:00", "enabled": "yes"},
        ]
        for kw in bad_cases:
            r = self.store.set_schedule(fid, **kw)
            self.assertFalse(r["ok"], f"should fail: {kw}")
            self.assertEqual(r["error_code"], "E_SCHEDULE_RULE", kw)
        self.assertEqual(self.store.list_schedules()["schedules"], [])

        # Valid weekly dedupes & sorts weekdays; interval >=5 accepted.
        rw = self.store.set_schedule(fid, kind="weekly", time_of_day="08:15", weekdays=[3, 1, 3, 0])
        self.assertTrue(rw["ok"], rw)
        self.assertEqual(rw["schedule"]["weekdays"], [0, 1, 3])
        self.assertEqual(rw["schedule"]["time_of_day"], "08:15")
        self.assertIsNone(rw["schedule"]["interval_min"])
        self.assertTrue(str(rw["schedule"]["schedule_id"]).startswith("sch_"))
        ri = self.store.set_schedule(fid, kind="interval", interval_min=5)
        self.assertTrue(ri["ok"])
        self.assertEqual(ri["schedule"]["interval_min"], 5)
        self.assertEqual(ri["schedule"]["weekdays"] if "weekdays" in ri["schedule"] else None, None)

    def test_schedule_next_run_at_due_and_advance_pure_time(self):
        fid = self.store.save_new(make_flow("定时推进"))["flow_id"]
        # Fixed local wall-clock reference times.
        base_day = datetime.datetime(2026, 12, 28)  # arbitrary fixed date
        now_0800 = base_day.replace(hour=8, minute=0).timestamp()
        now_0900 = base_day.replace(hour=9, minute=0).timestamp()
        now_1000 = base_day.replace(hour=10, minute=0).timestamp()

        rec_daily = {"enabled": True, "kind": "daily", "time_of_day": "09:00"}
        self.assertEqual(self.store._compute_next_run(rec_daily, now_0800), base_day.replace(hour=9).timestamp())
        tomorrow_0900 = (base_day + datetime.timedelta(days=1)).replace(hour=9).timestamp()
        self.assertEqual(self.store._compute_next_run(rec_daily, now_0900), tomorrow_0900, "strictly greater than now")
        self.assertEqual(self.store._compute_next_run(rec_daily, now_1000), tomorrow_0900)
        self.assertIsNone(self.store._compute_next_run({**rec_daily, "enabled": False}, now_0800))

        # Weekly: pick today's weekday and tomorrow's weekday to check exact next occurrences.
        wd_today = base_day.weekday()
        wd_next = (wd_today + 1) % 7
        rec_weekly = {"enabled": True, "kind": "weekly", "time_of_day": "07:30", "weekdays": [wd_today, wd_next]}
        expected_w = (base_day + datetime.timedelta(days=1)).replace(hour=7, minute=30).timestamp()
        self.assertEqual(self.store._compute_next_run(rec_weekly, now_0800), expected_w)
        rec_weekly_same = {"enabled": True, "kind": "weekly", "time_of_day": "09:30", "weekdays": [wd_today]}
        expected_w2 = base_day.replace(hour=9, minute=30).timestamp()
        self.assertEqual(self.store._compute_next_run(rec_weekly_same, now_0800), expected_w2)

        # due_schedules inclusive at exact due time, never returns disabled schedules even if next_run_at in past.
        s = self.store.set_schedule(fid, kind="interval", interval_min=10)["schedule"]
        sid = s["schedule_id"]
        nxt = s["next_run_at"]
        self.assertEqual(self.store.due_schedules(nxt - 1), [])
        due_exact = self.store.due_schedules(nxt)
        self.assertEqual([x["schedule_id"] for x in due_exact], [sid])

        # Disabled schedule with manually forged past next_run_at must never be due.
        spath = self.root / "_schedules.json"
        data = json.loads(spath.read_text(encoding="utf-8"))
        data["schedules"].append({
            "schedule_id": "sch_forged000", "flow_id": fid, "enabled": False, "kind": "interval",
            "interval_min": 5, "next_run_at": 1.0, "params": {},
        })
        spath.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertNotIn("sch_forged000", [x["schedule_id"] for x in self.store.due_schedules(10**12)])

        # advance interval at now = first_due + 25min -> next multiple of interval strictly > now.
        now_adv = nxt + 25 * 60.0
        self.store.advance_schedule(sid, now_adv, ok=True)
        after = [x for x in self.store.list_schedules()["schedules"] if x["schedule_id"] == sid][0]
        self.assertEqual(after["last_run_at"], now_adv)
        self.assertTrue(after["last_result_ok"])
        self.assertGreater(after["next_run_at"], now_adv)
        steps_advanced = round((after["next_run_at"] - nxt) / 600.0)
        self.assertEqual(steps_advanced, 3)
        self.assertAlmostEqual(after["next_run_at"] - nxt, 3 * 600.0, places=6)

        # advance daily wraps to next day strictly > now.
        sd = self.store.set_schedule(fid, kind="daily", time_of_day="09:00", schedule_id=None)["schedule"]
        self.store.advance_schedule(sd["schedule_id"], now_0900, ok=False)
        daily_after = [x for x in self.store.list_schedules(fid)["schedules"] if x["schedule_id"] == sd["schedule_id"]][0]
        self.assertEqual(daily_after["next_run_at"], tomorrow_0900)
        self.assertFalse(daily_after["last_result_ok"])

    def test_schedule_sensitive_params_runnable_gating_update_and_delete(self):
        props = {
            "secret_pwd": {"type": "string", "sensitive": True},
            "count": {"type": "integer", "minimum": 1},
        }
        runnable_flow = make_flow("可定时流程", properties=props)
        fid = self.store.save_new(runnable_flow)["flow_id"]
        sec = "ScheduleSecret_999111"
        r_sens = self.store.set_schedule(fid, kind="daily", time_of_day="09:00", params={"secret_pwd": sec})
        self.assertFalse(r_sens["ok"])
        self.assertEqual(r_sens["error_code"], "E_SCHEDULE_SENSITIVE_PARAM")
        self.assertIn("敏感参数", r_sens["error"])

        # Also a sensitive key by name even if schema marks it non-sensitive.
        fid_kw = self.store.save_new(make_flow("关键词敏感", properties={"password": {"type": "string"}}))["flow_id"]
        r_kw = self.store.set_schedule(fid_kw, kind="daily", time_of_day="09:00", params={"password": sec})
        self.assertFalse(r_kw["ok"])
        self.assertEqual(r_kw["error_code"], "E_SCHEDULE_SENSITIVE_PARAM")

        # Wrong param type rejected by validate_params(partial=True).
        r_bad_param = self.store.set_schedule(fid, kind="daily", time_of_day="09:00", params={"count": "abc"})
        self.assertFalse(r_bad_param["ok"])
        self.assertEqual(r_bad_param["error_code"], "E_SCHEDULE_PARAMS")

        # Valid non-sensitive schedule params stored and no secret ever persisted.
        r_ok = self.store.set_schedule(fid, kind="daily", time_of_day="09:00", params={"count": 3}, enabled=False)
        self.assertTrue(r_ok["ok"], r_ok)
        rec = r_ok["schedule"]
        self.assertIsNone(rec["next_run_at"])
        self.assertEqual(rec["params"], {"count": 3})
        self.assertEqual(self.store.set_schedule_enabled("sch_unknown00", True)["error_code"], "E_SCHEDULE_NOT_FOUND")

        # Enable computes a future next_run_at.
        en = self.store.set_schedule_enabled(rec["schedule_id"], True)
        self.assertTrue(en["ok"], en)
        self.assertTrue(en["schedule"]["enabled"])
        self.assertIsNotNone(en["schedule"]["next_run_at"])
        self.assertGreater(en["schedule"]["next_run_at"], time.time())

        # Update in place by schedule_id preserves schedule_id and created_at.
        created_at = rec["created_at"]
        upd = self.store.set_schedule(
            fid, kind="daily", time_of_day="10:30", params={"count": 5}, enabled=True,
            schedule_id=rec["schedule_id"],
        )
        self.assertTrue(upd["ok"], upd)
        self.assertEqual(upd["schedule"]["schedule_id"], rec["schedule_id"])
        self.assertEqual(upd["schedule"]["created_at"], created_at)
        self.assertEqual(upd["schedule"]["time_of_day"], "10:30")
        self.assertEqual(len(self.store.list_schedules(fid)["schedules"]), 1)
        self.assertEqual(self.store.list_schedules("flow_other11")["schedules"], [])

        dis = self.store.set_schedule_enabled(rec["schedule_id"], False)
        self.assertTrue(dis["ok"])
        self.assertFalse(dis["schedule"]["enabled"])
        self.assertIsNone(dis["schedule"]["next_run_at"])
        self.assertEqual(self.store.set_schedule_enabled(rec["schedule_id"], "yes")["error_code"], "E_SCHEDULE_RULE")

        # Non-runnable flow gating.
        bad_step = make_step("n1", side_effect=True, replayable=False, recordable=False)
        non_run_id = self.store.save_new(make_flow("不可回放流程", steps=[bad_step]))["flow_id"]
        self.assertFalse(self.store.get(non_run_id)["runnable"])
        r_notrun = self.store.set_schedule(non_run_id, kind="daily", time_of_day="09:00", enabled=True)
        self.assertFalse(r_notrun["ok"])
        self.assertEqual(r_notrun["error_code"], "E_FLOW_NOT_RUNNABLE")
        draft = self.store.set_schedule(non_run_id, kind="daily", time_of_day="09:00", enabled=False)
        self.assertTrue(draft["ok"], draft)
        self.assertIsNone(draft["schedule"]["next_run_at"])
        self.assertEqual(
            self.store.set_schedule_enabled(draft["schedule"]["schedule_id"], True)["error_code"],
            "E_FLOW_NOT_RUNNABLE",
        )

        # delete_schedule idempotent.
        del1 = self.store.delete_schedule(rec["schedule_id"])
        self.assertEqual(del1, {"ok": True, "deleted": True})
        del2 = self.store.delete_schedule(rec["schedule_id"])
        self.assertEqual(del2, {"ok": True, "deleted": False})

        # No secret string ever written to _schedules.json.
        raw_sch = (self.root / "_schedules.json").read_bytes()
        self.assertNotIn(sec.encode("utf-8"), raw_sch)

    # ------------------------------------------------------------------
    # Heal suggestions storage
    # ------------------------------------------------------------------
    def test_heal_suggestion_add_sanitization_and_defaults(self):
        fid = self.store.save_new(make_flow("自愈建议流程"))["flow_id"]
        missing = self.store.add_heal_suggestion("flow_notexist9", {"reason": "x"})
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error_code"], "E_FLOW_NOT_FOUND")
        self.assertFalse((self.root / "flow_notexist9").exists())

        secret_pw = "HealSecretPw_123456"
        secret_tk = "HealSecretTk_654321"
        long_b64 = "B64_" + ("A" * 62000)
        sug_in = {
            "flow_id": "flow_spoofed99",  # must be overwritten with real flow_id
            "reason": "R" * 3000,
            "new_locator_patch": {"template_b64": long_b64, "password": secret_pw},
            "candidates": list(range(80)),
            "api_key": secret_tk,
            "extra_secret_key": secret_pw,
        }
        r = self.store.add_heal_suggestion(fid, sug_in)
        self.assertTrue(r["ok"], r)
        saved = r["suggestion"]
        self.assertRegex(saved["suggestion_id"], r"^sug_[a-z0-9]{10}$")
        self.assertEqual(saved["flow_id"], fid)
        self.assertEqual(saved["status"], "pending_review")
        self.assertIsInstance(saved["created_at"], float)
        self.assertIsNone(saved["applied_version"])
        self.assertEqual(len(saved["reason"]), 2000)
        self.assertEqual(len(saved["candidates"]), 50)
        self.assertEqual(saved["new_locator_patch"]["template_b64"], long_b64[:60000])
        self.assertEqual(len(saved["new_locator_patch"]["template_b64"]), 60000)
        self.assertEqual(saved["new_locator_patch"]["password"], "[敏感·已省略]")
        self.assertEqual(saved["api_key"], "[敏感·已省略]")
        self.assertEqual(saved["extra_secret_key"], "[敏感·已省略]")
        # Input dict was deep-copied (mutating result does not mutate input).
        saved["reason"] = "changed"
        self.assertNotEqual(sug_in["reason"], "changed")

        raw_disk = (self.root / fid / "heal_suggestions.json").read_bytes()
        self.assertNotIn(secret_pw.encode("utf-8"), raw_disk)
        self.assertNotIn(secret_tk.encode("utf-8"), raw_disk)
        parsed = json.loads(raw_disk.decode("utf-8"))
        self.assertEqual(list(parsed.keys()), ["suggestions"])
        self.assertEqual(len(parsed["suggestions"]), 1)

        # Explicit suggestion_id is preserved.
        r2 = self.store.add_heal_suggestion(fid, {"suggestion_id": "sug_custom01", "status": "applied"})
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["suggestion"]["suggestion_id"], "sug_custom01")
        self.assertEqual(r2["suggestion"]["status"], "applied")
        self.assertFalse(self.store.add_heal_suggestion(fid, "not_a_dict")["ok"])

    def test_heal_suggestion_list_aggregate_sort_filter_and_corrupt_skip(self):
        fid_a = self.store.save_new(make_flow("建议流程A"))["flow_id"]
        fid_b = self.store.save_new(make_flow("建议流程B"))["flow_id"]
        self.assertEqual(self.store.list_heal_suggestions(fid_a), {"ok": True, "suggestions": []})
        self.assertEqual(self.store.list_heal_suggestions("flow_does_not_exist"), {"ok": True, "suggestions": []})

        # Seed explicit created_at via file after adding to test deterministic desc sort & status filter.
        self.store.add_heal_suggestion(fid_a, {"suggestion_id": "sug_a1", "status": "pending_review"})
        self.store.add_heal_suggestion(fid_a, {"suggestion_id": "sug_a2", "status": "applied"})
        self.store.add_heal_suggestion(fid_b, {"suggestion_id": "sug_b1", "status": "pending_review"})

        for folder, mapping in ((fid_a, {"sug_a1": 100.0, "sug_a2": 300.0}), (fid_b, {"sug_b1": 200.0})):
            p = self.root / folder / "heal_suggestions.json"
            data = json.loads(p.read_text(encoding="utf-8"))
            for item in data["suggestions"]:
                item["created_at"] = mapping[item["suggestion_id"]]
            p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

        la = self.store.list_heal_suggestions(fid_a)
        self.assertTrue(la["ok"])
        self.assertEqual([s["suggestion_id"] for s in la["suggestions"]], ["sug_a2", "sug_a1"])

        filtered = self.store.list_heal_suggestions(fid_a, status="pending_review")
        self.assertEqual([s["suggestion_id"] for s in filtered["suggestions"]], ["sug_a1"])
        self.assertEqual(len(self.store.list_heal_suggestions(fid_a, status="dismissed")["suggestions"]), 0)

        # flow_id None or "" aggregates all flows sorted by created_at desc.
        all_none = self.store.list_heal_suggestions(None)
        all_empty = self.store.list_heal_suggestions("")
        expected_order = ["sug_a2", "sug_b1", "sug_a1"]
        self.assertTrue(all_none["ok"])
        self.assertEqual([s["suggestion_id"] for s in all_none["suggestions"]], expected_order)
        self.assertEqual([s["suggestion_id"] for s in all_empty["suggestions"]], expected_order)

        # Corrupt single flow's heal_suggestions.json file -> skipped, aggregate does not crash.
        (self.root / fid_b / "heal_suggestions.json").write_text("{corrupted json", encoding="utf-8")
        after_corrupt = self.store.list_heal_suggestions(None)
        self.assertTrue(after_corrupt["ok"])
        self.assertEqual([s["suggestion_id"] for s in after_corrupt["suggestions"]], ["sug_a2", "sug_a1"])
        self.assertEqual(self.store.list_heal_suggestions(fid_b), {"ok": True, "suggestions": []})

    def test_heal_suggestion_update_whitelist_and_cap_200(self):
        fid = self.store.save_new(make_flow("建议更新流程"))["flow_id"]
        sid = self.store.add_heal_suggestion(fid, {"reason": "initial"})["suggestion"]["suggestion_id"]

        not_found = self.store.update_heal_suggestion(fid, "sug_missing0", status="applied")
        self.assertFalse(not_found["ok"])
        self.assertEqual(not_found["error_code"], "E_SUGGESTION_NOT_FOUND")

        upd = self.store.update_heal_suggestion(
            fid, sid, status="applied",
            fields={"applied_version": 3, "note": "已应用到 v3", "rogue_field": "should_not_appear"},
        )
        self.assertTrue(upd["ok"], upd)
        self.assertEqual(upd["suggestion"]["status"], "applied")
        self.assertEqual(upd["suggestion"]["applied_version"], 3)
        self.assertEqual(upd["suggestion"]["note"], "已应用到 v3")
        self.assertNotIn("rogue_field", upd["suggestion"])

        # Persisted to disk & queryable via status filter; clear applied_version back to None works.
        found = self.store.list_heal_suggestions(fid, status="applied")["suggestions"]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["applied_version"], 3)
        upd_none = self.store.update_heal_suggestion(fid, sid, fields={"applied_version": None})
        self.assertTrue(upd_none["ok"])
        self.assertIsNone(upd_none["suggestion"]["applied_version"])

        # Invalid field types rejected atomically without mutating stored item.
        for bad_fields in ({"applied_version": "v3"}, {"applied_version": True}, {"note": 123}, {"note": "x" * 301}):
            bad = self.store.update_heal_suggestion(fid, sid, status="dismissed", fields=bad_fields)
            self.assertFalse(bad["ok"], bad_fields)
            self.assertEqual(bad["error_code"], "E_INVALID_SUGGESTION")
        self.assertEqual(self.store.list_heal_suggestions(fid)["suggestions"][0]["status"], "applied")
        self.assertFalse(self.store.update_heal_suggestion(fid, sid, status=123)["ok"])

        # 200-item cap: seed 198 older items, add 5 -> keep last 200 (195 oldest-kept + 5 new).
        old_items = [
            {"suggestion_id": f"sug_old{i:03d}", "flow_id": fid, "status": "dismissed", "created_at": 1000.0 + i}
            for i in range(198)
        ]
        (self.root / fid / "heal_suggestions.json").write_text(
            json.dumps({"suggestions": old_items}, ensure_ascii=False), encoding="utf-8",
        )
        new_ids = []
        for j in range(5):
            r = self.store.add_heal_suggestion(fid, {"suggestion_id": f"sug_new{j:03d}", "reason": "fresh"})
            self.assertTrue(r["ok"])
            new_ids.append(r["suggestion"]["suggestion_id"])
        on_disk = json.loads((self.root / fid / "heal_suggestions.json").read_text(encoding="utf-8"))["suggestions"]
        self.assertEqual(len(on_disk), 200)
        disk_ids = [s["suggestion_id"] for s in on_disk]
        self.assertEqual(disk_ids[:3], ["sug_old003", "sug_old004", "sug_old005"])
        self.assertEqual(disk_ids[-5:], new_ids)
        self.assertNotIn("sug_old000", disk_ids)
        self.assertNotIn("sug_old002", disk_ids)


if __name__ == "__main__":
    unittest.main()
