"""Phase 3 独立验收测试：flow_engine.py 结构化流程运行时引擎。

验收边界与诚实声明：
- 本文件只测试 flow_engine.py（联动真实 flow_protocol.py、flow_store.py、flow_locators.py、
  tool_registry.py 与真实 files_write / files_read / browser_click 工具）。
- 全程离线：零 socket 网络连接，不启动浏览器、不操作 Office、不杀进程、不触碰用户窗口，
  所有文件读写均限制在测试自建的 tempfile.TemporaryDirectory() 目录内。
- 引擎的流程图解释、参数模板解析、条件/循环、真实磁盘 IO、子流程调用、超时、有界重试、
  调试断点/单步/暂停/停止、运行日志与 FlowStore 落盘持久化全部为真实执行。
- 仅在重试/防重复副作用/超时分支测试中使用自定义 ToolSpec 桩回调；这些桩均显式标注
  “机制测试桩（非真实模型能力验收）”，只替代被测工具的触发结果，绝不替代引擎机制本身。
- AI 自愈测试使用 spy 回调验证默认关闭（绝不调用模型），spy 本身不是模型桩而是防调用探针。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import flow_protocol
from flow_engine import FlowEngine, RunController
from flow_store import FlowStore
from agent_tools import build_tool_registry
from tool_registry import ToolSpec


_SHARED_REG = None
_SHARED_REG_LOCK = threading.Lock()


def _get_registry():
    global _SHARED_REG
    with _SHARED_REG_LOCK:
        if _SHARED_REG is None:
            _SHARED_REG = build_tool_registry()
        return _SHARED_REG


def tearDownModule():
    global _SHARED_REG
    with _SHARED_REG_LOCK:
        if _SHARED_REG is not None:
            try:
                _SHARED_REG.shutdown()
            except Exception:
                try:
                    _SHARED_REG._executor.shutdown(wait=False)
                except Exception:
                    pass
            _SHARED_REG = None


# --------------------------------------------------------------------------- 节点构造辅助

def _step(nid, tool, args, name="", **extra):
    d = {"id": nid, "type": "step", "tool": tool, "name": name or nid, "args": args}
    d.update(extra)
    return d


def _wstep(nid, path, text, **extra):
    return _step(nid, "files_write", {"path": path, "text": text}, **extra)


def _rstep(nid, path, **extra):
    return _step(nid, "files_read", {"path": path}, **extra)


def _schema(props: dict, required: list[str]) -> dict:
    return {
        "type": "object",
        "properties": props,
        "required": list(required),
        "additionalProperties": False,
    }


class _MemStore:
    """极简内存 fake store：仅用于验证引擎对 store 接口的调用契约（其余测试全部走真实 FlowStore）。"""

    def __init__(self):
        self.flows = {}
        self.start_calls = []
        self.log_entries = []
        self.finish_calls = []
        self.heal_events = []

    def get(self, flow_id, version=None):
        return self.flows.get(flow_id)

    def start_run(self, flow_id, **kw):
        self.start_calls.append((flow_id, kw))
        rid = kw.get("run_id") or ("run_" + uuid.uuid4().hex[:12])
        return {"ok": True, "run": {"run_id": rid}}

    def append_run_log(self, flow_id, run_id, entry):
        self.log_entries.append((flow_id, run_id, entry))

    def add_healing_event(self, flow_id, run_id, event):
        self.heal_events.append((flow_id, run_id, event))

    def finish_run(self, flow_id, run_id, **kw):
        self.finish_calls.append((flow_id, run_id, kw))
        return {"ok": True}


class FlowEngineAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = _get_registry()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="ds_p3_engine_acc_")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name).resolve()
        self.store = FlowStore(root_dir=self.base / "flows")
        self.confirm_payloads = []

        def _confirm(payload):
            self.confirm_payloads.append(payload)
            return True

        self._confirm = _confirm

    # ------------------------------------------------------------------ 通用辅助
    def _engine(self, *, store="default", **kw) -> FlowEngine:
        kw.setdefault("confirm", self._confirm)
        if store == "default":
            store = self.store
        return FlowEngine(self.reg, store=store, **kw)

    def _finalize(self, doc: dict, *, expect_runnable: bool = True) -> dict:
        report = flow_protocol.validate_flow(doc, registry=self.reg)
        self.assertTrue(
            report["ok"],
            f"测试数据构造有误（validate_flow 未通过）: {report.get('errors')}",
        )
        if expect_runnable:
            self.assertTrue(
                report["runnable"],
                f"测试数据预期可运行但存在阻塞项: {report.get('blocking_issues')}",
            )
        doc["blocking_issues"] = report["blocking_issues"]
        doc["runnable"] = report["runnable"]
        doc = flow_protocol.finalize_revision(doc)
        return doc

    def _save(self, doc: dict, *, expect_runnable: bool = True) -> dict:
        doc = self._finalize(doc, expect_runnable=expect_runnable)
        saved = self.store.save_new(doc, registry=self.reg)
        self.assertTrue(saved.get("ok"), f"store.save_new 失败: {saved}")
        if expect_runnable:
            self.assertTrue(saved["runnable"], f"保存后流程意外不可运行: {saved}")
        return saved

    def _run(self, flow_or_id, *, engine: FlowEngine | None = None, params=None, **kw):
        eng = engine or self._engine()
        kw.setdefault("confirm_cb", self._confirm)
        return eng.run(flow_or_id, params=params, **kw)

    def _new_dir(self, name: str) -> Path:
        p = self.base / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _read_text(self, p: Path) -> str:
        with open(p, "r", encoding="utf-8") as f:
            return f.read()

    def _assert_realpath_eq(self, actual: str, expected: Path):
        self.assertEqual(os.path.realpath(str(actual)), os.path.realpath(str(expected)))

    def _wait_ctrl(self, ctrl: RunController, pred, timeout: float = 5.0, desc: str = "") -> dict:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = ctrl.snapshot()
            if pred(last):
                return last
            time.sleep(0.02)
        self.fail(f"控制器未在 {timeout}s 内满足条件（{desc}），最后 snapshot={last}")

    def _start_bg(self, ctrl: RunController, target_fn):
        box: dict = {}

        def _runner():
            try:
                box["res"] = target_fn()
            except BaseException as exc:  # noqa: BLE001
                box["exc"] = exc

        t = threading.Thread(target=_runner, daemon=True)

        def _cleanup():
            try:
                ctrl.stop()
            except Exception:
                pass
            if t.is_alive():
                t.join(timeout=3.0)

        self.addCleanup(_cleanup)
        t.start()
        return t, box

    def _join_ok(self, t: threading.Thread, box: dict, timeout: float = 5.0) -> dict:
        t.join(timeout=timeout)
        self.assertFalse(t.is_alive(), f"后台引擎线程在 {timeout}s 内未退出")
        if "exc" in box:
            raise box["exc"]
        self.assertIn("res", box, "后台线程未返回引擎结果")
        return box["res"]

    # ================================================================== 1. 顺序/参数化/数据依赖
    def test_01_sequential_param_and_upstream_output_binding_two_runs(self):
        out_a = self._new_dir("run1_dir_a")
        out_b = self._new_dir("run2_dir_b")
        doc = flow_protocol.new_flow_doc("参数化顺序写入读取")
        doc["inputs_schema"] = _schema(
            {
                "output_dir": {"type": "string"},
                "output_filename": {"type": "string"},
                "content": {"type": "string"},
            },
            ["output_dir", "output_filename", "content"],
        )
        doc["steps"] = [
            _wstep("s1", "${path_join(params.output_dir, params.output_filename)}", "${params.content}"),
            _rstep("s2", "${steps.s1.path}"),
        ]
        doc["outputs"] = [
            {"name": "written_path", "from": "${steps.s1.path}"},
            {"name": "read_back", "from": "${steps.s2.text}"},
        ]
        saved = self._save(doc)
        fid = saved["flow_id"]

        p1 = {"output_dir": str(out_a), "output_filename": "out_a.txt", "content": "关键词甲-第一次内容-α"}
        r1 = self._run(fid, params=p1)
        self.assertTrue(r1["ok"], f"第一次运行失败: {r1}")
        self.assertTrue(r1["verified"])
        file_a = out_a / "out_a.txt"
        self.assertTrue(file_a.is_file(), "第一次运行的真实文件未落在目录 A")
        self.assertEqual(self._read_text(file_a), p1["content"])
        self.assertEqual(r1["outputs"]["read_back"], p1["content"])
        self._assert_realpath_eq(r1["outputs"]["written_path"], file_a)

        p2 = {"output_dir": str(out_b), "output_filename": "out_b.txt", "content": "关键词乙-第二次全新内容-β"}
        r2 = self._run(fid, params=p2)
        self.assertTrue(r2["ok"], f"第二次运行失败: {r2}")
        self.assertTrue(r2["verified"])
        file_b = out_b / "out_b.txt"
        self.assertTrue(file_b.is_file(), "第二次运行的真实文件未落在目录 B")
        self.assertEqual(self._read_text(file_b), p2["content"])
        self.assertEqual(r2["outputs"]["read_back"], p2["content"], "步骤2必须读回当次新文件而非第一次旧路径")
        self._assert_realpath_eq(r2["outputs"]["written_path"], file_b)
        self.assertNotEqual(
            os.path.realpath(r1["outputs"]["written_path"]),
            os.path.realpath(r2["outputs"]["written_path"]),
        )
        self.assertEqual(self._read_text(file_a), p1["content"], "第二次运行不得篡改第一次目录文件")
        self.assertEqual(sorted(os.listdir(out_a)), ["out_a.txt"])
        self.assertEqual(sorted(os.listdir(out_b)), ["out_b.txt"])

    # ================================================================== 2. 条件判断
    def test_02_condition_expr_true_and_false_mutually_exclusive_branches(self):
        for case_name, x_val, expect_then in (("true_case", 15, True), ("false_case", 3, False)):
            with self.subTest(case=case_name):
                out_dir = self._new_dir(f"cond_{case_name}")
                doc = flow_protocol.new_flow_doc(f"条件判断 {case_name}")
                doc["inputs_schema"] = _schema(
                    {"x": {"type": "integer"}, "output_dir": {"type": "string"}},
                    ["x", "output_dir"],
                )
                doc["steps"] = [
                    {
                        "id": "c1",
                        "type": "condition",
                        "name": "x 是否 >= 10",
                        "when": "params.x >= 10",
                        "then": [_wstep("s_then", "${path_join(params.output_dir, 'then_branch.txt')}", "走了then")],
                        "else": [_wstep("s_else", "${path_join(params.output_dir, 'else_branch.txt')}", "走了else")],
                    }
                ]
                fid = self._save(doc)["flow_id"]
                res = self._run(fid, params={"x": x_val, "output_dir": str(out_dir)})
                self.assertTrue(res["ok"], f"条件流程运行失败: {res}")
                self.assertTrue(res["verified"])
                then_p = out_dir / "then_branch.txt"
                else_p = out_dir / "else_branch.txt"
                if expect_then:
                    self.assertTrue(then_p.is_file(), "真分支文件应存在")
                    self.assertEqual(self._read_text(then_p), "走了then")
                    self.assertFalse(else_p.exists(), "假分支文件绝不应存在（分支互斥）")
                else:
                    self.assertTrue(else_p.is_file(), "假分支文件应存在")
                    self.assertEqual(self._read_text(else_p), "走了else")
                    self.assertFalse(then_p.exists(), "真分支文件绝不应存在（分支互斥）")

    def test_03_condition_dict_when_and_local_file_wait(self):
        out_dir = self._new_dir("cond_dict")
        trigger_file = out_dir / "ready.flag"
        trigger_file.write_text("ready", encoding="utf-8")

        doc = flow_protocol.new_flow_doc("dict条件与文件条件等待")
        doc["inputs_schema"] = _schema(
            {
                "x": {"type": "integer"},
                "output_dir": {"type": "string"},
                "trigger_file": {"type": "string"},
            },
            ["x", "output_dir", "trigger_file"],
        )
        target = out_dir / "dict_then.txt"
        doc["steps"] = [
            {
                "id": "c_dict",
                "type": "condition",
                "when": {"field": "params.x", "op": "ge", "value": 10},
                "then": [
                    _wstep(
                        "s_w",
                        str(target),
                        "dict-then-ok",
                        waits=[{"kind": "file_exists", "path": "${params.trigger_file}", "timeout_sec": 2.0}],
                    )
                ],
                "else": [_wstep("s_else2", str(out_dir / "dict_else.txt"), "dict-else")],
            }
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(
            fid,
            params={"x": 10, "output_dir": str(out_dir), "trigger_file": str(trigger_file)},
        )
        self.assertTrue(res["ok"], f"dict 条件流程失败: {res}")
        self.assertTrue(target.is_file())
        self.assertEqual(self._read_text(target), "dict-then-ok")
        self.assertFalse((out_dir / "dict_else.txt").exists())

    def test_04_condition_expr_error_aborts_not_else(self):
        out_dir = self._new_dir("cond_err")
        doc = flow_protocol.new_flow_doc("条件表达式异常停止")
        doc["inputs_schema"] = _schema({"output_dir": {"type": "string"}}, ["output_dir"])
        doc["steps"] = [
            {
                "id": "c_bad",
                "type": "condition",
                "when": "params.nonexistent_key_abc >= 10",
                "then": [_wstep("s_then_e", str(out_dir / "then_err.txt"), "then")],
                "else": [_wstep("s_else_e", str(out_dir / "else_err.txt"), "else")],
            },
            _wstep("s_after", str(out_dir / "after_err.txt"), "after"),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, params={"output_dir": str(out_dir)})
        self.assertFalse(res["ok"], "条件表达式异常必须失败停止")
        self.assertFalse(res["verified"])
        self.assertEqual(res["error_code"], "E_CONDITION_EXPR")
        self.assertFalse((out_dir / "then_err.txt").exists())
        self.assertFalse((out_dir / "else_err.txt").exists(), "条件异常绝不假装走 else 分支")
        self.assertFalse((out_dir / "after_err.txt").exists(), "条件失败后不得继续执行后续步骤")
        failed_logs = [e for e in res["logs"] if e.get("node_id") == "c_bad"]
        self.assertTrue(failed_logs)
        self.assertEqual(failed_logs[-1].get("status"), "failed")
        self.assertEqual(failed_logs[-1].get("error_code"), "E_CONDITION_EXPR")

    # ================================================================== 3. 循环
    def test_05_for_each_writes_items_with_index(self):
        out_dir = self._new_dir("foreach_ok")
        doc = flow_protocol.new_flow_doc("for_each批量写文件")
        doc["inputs_schema"] = _schema(
            {
                "batch_items": {"type": "array", "items": {"type": "string"}},
                "output_dir": {"type": "string"},
            },
            ["batch_items", "output_dir"],
        )
        doc["steps"] = [
            {
                "id": "lp1",
                "type": "loop",
                "mode": "for_each",
                "source": "${params.batch_items}",
                "max_iterations": 20,
                "body": [
                    _wstep("body_w", "${path_join(params.output_dir, concat(item, '.txt'))}", "idx=${index}")
                ],
            }
        ]
        fid = self._save(doc)["flow_id"]
        items = ["apple", "banana", "cherry"]
        res = self._run(fid, params={"batch_items": items, "output_dir": str(out_dir)})
        self.assertTrue(res["ok"], f"for_each 失败: {res}")
        self.assertTrue(res["verified"])
        expected_names = sorted(f"{it}.txt" for it in items)
        self.assertEqual(sorted(os.listdir(out_dir)), expected_names, "磁盘文件集合必须与循环项精确一致")
        for idx, name in enumerate(items):
            self.assertEqual(self._read_text(out_dir / f"{name}.txt"), f"idx={idx}")
        loop_logs = [e for e in res["logs"] if e.get("node_id") == "lp1"]
        self.assertTrue(loop_logs)
        self.assertEqual(loop_logs[-1].get("iterations"), 3)

    def test_06_for_each_over_max_iterations_zero_files_written(self):
        out_dir = self._new_dir("foreach_limit")
        doc = flow_protocol.new_flow_doc("for_each超上限零写入")
        doc["inputs_schema"] = _schema(
            {
                "batch_items": {"type": "array", "items": {"type": "string"}},
                "output_dir": {"type": "string"},
            },
            ["batch_items", "output_dir"],
        )
        doc["steps"] = [
            {
                "id": "lp_lim",
                "type": "loop",
                "mode": "for_each",
                "source": "${params.batch_items}",
                "max_iterations": 3,
                "body": [
                    _wstep("body_w_lim", "${path_join(params.output_dir, concat(item, '.txt'))}", "should-not-write")
                ],
            },
            _wstep("after_lp", str(out_dir / "after_loop.txt"), "after"),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, params={"batch_items": ["a", "b", "c", "d", "e"], "output_dir": str(out_dir)})
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["error_code"], "E_LOOP_LIMIT")
        self.assertEqual(os.listdir(out_dir), [], "循环开始前必须检查上限，已写文件数必须为 0")
        self.assertFalse((out_dir / "after_loop.txt").exists())

    def test_07_repeat_loop_three_iterations(self):
        out_dir = self._new_dir("repeat_ok")
        doc = flow_protocol.new_flow_doc("repeat循环3次")
        doc["inputs_schema"] = _schema({"output_dir": {"type": "string"}}, ["output_dir"])
        doc["steps"] = [
            {
                "id": "lp_rep",
                "type": "loop",
                "mode": "repeat",
                "count": 3,
                "max_iterations": 10,
                "body": [
                    _wstep("rep_w", "${path_join(params.output_dir, concat('r_', str(index), '.txt'))}", "rep=${index}")
                ],
            }
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, params={"output_dir": str(out_dir)})
        self.assertTrue(res["ok"], f"repeat 失败: {res}")
        self.assertEqual(sorted(os.listdir(out_dir)), ["r_0.txt", "r_1.txt", "r_2.txt"])
        for i in range(3):
            self.assertEqual(self._read_text(out_dir / f"r_{i}.txt"), f"rep={i}")

    def test_08_while_loop_counter_stops_at_condition(self):
        out_dir = self._new_dir("while_ok")
        doc = flow_protocol.new_flow_doc("while计数器循环")
        doc["variables"] = {"counter": 0}
        doc["inputs_schema"] = _schema({"output_dir": {"type": "string"}}, ["output_dir"])
        doc["steps"] = [
            {
                "id": "lp_wh",
                "type": "loop",
                "mode": "while",
                "condition": "vars.counter < 4",
                "max_iterations": 20,
                "body": [
                    _wstep(
                        "wh_w",
                        "${path_join(params.output_dir, concat('w_', str(vars.counter), '.txt'))}",
                        "counter=${vars.counter}",
                    ),
                    {"id": "wh_inc", "type": "set_var", "var": "counter", "value": "${vars.counter + 1}", "scope": "flow"},
                ],
            }
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, params={"output_dir": str(out_dir)})
        self.assertTrue(res["ok"], f"while 正常循环失败: {res}")
        self.assertTrue(res["verified"])
        self.assertEqual(sorted(os.listdir(out_dir)), ["w_0.txt", "w_1.txt", "w_2.txt", "w_3.txt"])
        for i in range(4):
            self.assertEqual(self._read_text(out_dir / f"w_{i}.txt"), f"counter={i}")
        loop_logs = [e for e in res["logs"] if e.get("node_id") == "lp_wh"]
        self.assertTrue(loop_logs)
        self.assertEqual(loop_logs[-1].get("iterations"), 4)

    def test_09_while_infinite_hits_max_iterations_exact_body_runs(self):
        out_dir = self._new_dir("while_limit")
        log_file = out_dir / "count.log"
        doc = flow_protocol.new_flow_doc("while超上限恰好5次")
        doc["inputs_schema"] = _schema({"output_dir": {"type": "string"}}, ["output_dir"])
        doc["steps"] = [
            {
                "id": "lp_inf",
                "type": "loop",
                "mode": "while",
                "condition": "1 == 1",
                "max_iterations": 5,
                "body": [
                    _step(
                        "wh_append",
                        "files_write",
                        {"path": str(log_file), "text": "tick\n", "append": True},
                    )
                ],
            }
        ]
        fid = self._save(doc)["flow_id"]
        t0 = time.monotonic()
        res = self._run(fid, params={"output_dir": str(out_dir)})
        elapsed = time.monotonic() - t0
        self.assertFalse(res["ok"], "while 达到上限且条件仍真必须返回失败而非成功")
        self.assertFalse(res["verified"])
        self.assertEqual(res["error_code"], "E_LOOP_LIMIT")
        self.assertLess(elapsed, 10.0, "while 必须有界快速停止绝不无限循环")
        self.assertTrue(log_file.is_file(), "循环体应真实写盘 5 次")
        content = self._read_text(log_file)
        self.assertEqual(content, "tick\n" * 5, f"循环体磁盘追加次数必须恰好为 5，实际内容={content!r}")
        self.assertEqual(len(content.splitlines()), 5)
        loop_logs = [e for e in res["logs"] if e.get("node_id") == "lp_inf"]
        self.assertTrue(loop_logs)
        self.assertEqual(loop_logs[-1].get("iterations"), 5)
        self.assertEqual(loop_logs[-1].get("status"), "failed")

    # ================================================================== 4. 变量作用域与数据转换
    def test_10_set_var_and_transform_pipeline_saved_and_written(self):
        out_dir = self._new_dir("transform")
        out_file = out_dir / "picked.json"
        rows = [
            {"name": "a", "amount": 5, "extra": "x"},
            {"name": "b", "amount": 20, "extra": "y"},
            {"name": "c", "amount": 15, "extra": "z"},
            {"name": "d", "amount": 15, "extra": "w"},
        ]
        doc = flow_protocol.new_flow_doc("变量与数据转换链")
        doc["inputs_schema"] = _schema(
            {
                "rows": {"type": "array", "items": {"type": "object"}},
                "threshold": {"type": "integer"},
                "output_file": {"type": "string"},
            },
            ["rows", "threshold", "output_file"],
        )
        doc["steps"] = [
            {"id": "v_init", "type": "set_var", "var": "raw_rows", "value": "${params.rows}"},
            {
                "id": "t_filter",
                "type": "transform",
                "op": "filter_rows",
                "input": "${vars.raw_rows}",
                "args": {"where": {"field": "item.amount", "op": "ge", "value": "${params.threshold}"}},
                "save_as": "high_rows",
            },
            {
                "id": "t_pick",
                "type": "transform",
                "op": "pick_fields",
                "input": "${vars.high_rows}",
                "args": {"fields": ["name", "amount"]},
                "save_as": "picked",
            },
            {
                "id": "t_names",
                "type": "transform",
                "op": "map_column",
                "input": "${vars.picked}",
                "args": {"column": "name"},
                "save_as": "names",
            },
            _wstep("s_json", "${params.output_file}", "${json_dumps(vars.picked)}"),
        ]
        doc["outputs"] = [
            {"name": "names", "from": "${vars.names}"},
            {"name": "picked", "from": "${vars.picked}"},
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, params={"rows": rows, "threshold": 15, "output_file": str(out_file)})
        self.assertTrue(res["ok"], f"转换流程失败: {res}")
        self.assertTrue(res["verified"])

        expected_picked = [{"name": "b", "amount": 20}, {"name": "c", "amount": 15}, {"name": "d", "amount": 15}]
        self.assertTrue(out_file.is_file())
        disk_text = self._read_text(out_file)
        self.assertEqual(json.loads(disk_text), expected_picked)
        self.assertEqual(disk_text, json.dumps(expected_picked, ensure_ascii=False))
        self.assertEqual(res["outputs"]["picked"], expected_picked)
        self.assertEqual(res["outputs"]["names"], ["b", "c", "d"])

    # ================================================================== 5. 子流程
    def test_11_subflow_params_outputs_and_save_outputs_to(self):
        sub_dir = self._new_dir("subflow_files")
        sub_target = sub_dir / "sub_created.txt"
        mirror_file = sub_dir / "mirror.txt"

        sub_doc = flow_protocol.new_flow_doc("子流程A-写文件并输出路径")
        sub_doc["inputs_schema"] = _schema(
            {"target_file": {"type": "string"}, "content": {"type": "string"}},
            ["target_file", "content"],
        )
        sub_doc["steps"] = [_wstep("w", "${params.target_file}", "${params.content}")]
        sub_doc["outputs"] = [
            {"name": "saved_path", "from": "${steps.w.path}"},
            {"name": "saved_bytes", "from": "${steps.w.bytes_written}"},
        ]
        sub_saved = self._save(sub_doc)
        sub_fid = sub_saved["flow_id"]

        parent = flow_protocol.new_flow_doc("父流程调用子流程")
        parent["inputs_schema"] = _schema(
            {
                "target_file": {"type": "string"},
                "content": {"type": "string"},
                "mirror_file": {"type": "string"},
            },
            ["target_file", "content", "mirror_file"],
        )
        parent["steps"] = [
            {
                "id": "sub1",
                "type": "subflow",
                "name": "调用子流程A",
                "flow_id": sub_fid,
                "params": {"target_file": "${params.target_file}", "content": "${params.content}"},
                "save_outputs_to": "sub_out",
            },
            _wstep("s_mirror", "${params.mirror_file}", "${vars.sub_out.saved_path}"),
        ]
        parent["outputs"] = [
            {"name": "via_var", "from": "${vars.sub_out.saved_path}"},
            {"name": "via_step", "from": "${steps.sub1.saved_path}"},
        ]
        parent_fid = self._save(parent)["flow_id"]

        text = "子流程真实落盘内容-xyz"
        res = self._run(
            parent_fid,
            params={"target_file": str(sub_target), "content": text, "mirror_file": str(mirror_file)},
        )
        self.assertTrue(res["ok"], f"父流程调用子流程失败: {res}")
        self.assertTrue(res["verified"])
        self.assertTrue(sub_target.is_file(), "子流程内部文件未真实落盘")
        self.assertEqual(self._read_text(sub_target), text)
        self._assert_realpath_eq(res["outputs"]["via_var"], sub_target)
        self._assert_realpath_eq(res["outputs"]["via_step"], sub_target)
        self.assertTrue(mirror_file.is_file())
        self._assert_realpath_eq(self._read_text(mirror_file), sub_target)

        # 子流程自身也通过真实 FlowStore 记录了一次 trigger="subflow" 的运行历史
        sub_runs = self.store.list_runs(sub_fid, limit=10)
        self.assertTrue(sub_runs["ok"])
        self.assertEqual(sub_runs["total"], 1)
        self.assertEqual(sub_runs["runs"][0]["trigger"], "subflow")
        self.assertTrue(sub_runs["runs"][0]["ok"])
        self.assertTrue(sub_runs["runs"][0]["verified"])

    def test_12_subflow_indirect_cycle_a_b_a_aborts_fast(self):
        fid_a = "flow_" + uuid.uuid4().hex[:12]
        fid_b = "flow_" + uuid.uuid4().hex[:12]

        doc_a = flow_protocol.new_flow_doc("循环子流程A", flow_id=fid_a)
        doc_a["steps"] = [{"id": "call_b", "type": "subflow", "flow_id": fid_b, "params": {}}]
        doc_b = flow_protocol.new_flow_doc("循环子流程B", flow_id=fid_b)
        doc_b["steps"] = [{"id": "call_a", "type": "subflow", "flow_id": fid_a, "params": {}}]

        sa = self._save(doc_a)
        sb = self._save(doc_b)
        self.assertEqual(sa["flow_id"], fid_a)
        self.assertEqual(sb["flow_id"], fid_b)

        t0 = time.monotonic()
        res = self._run(fid_a, params={})
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 10.0, "间接循环调用必须在 10 秒内被栈防护拒绝，绝不无限递归")
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["error_code"], "E_SUBFLOW_CYCLE")

    def test_13_subflow_not_replayable_rejected_and_blocks_parent_rest(self):
        sub_dir = self._new_dir("sub_nonreplay")
        sub_inside_file = sub_dir / "sub_inside.txt"
        after_file = sub_dir / "after_sub.txt"

        sub_doc = flow_protocol.new_flow_doc("含不可回放步的子流程")
        sub_doc["inputs_schema"] = _schema({"sub_out_path": {"type": "string"}}, ["sub_out_path"])
        sub_doc["steps"] = [
            _wstep("bad_sub_w", "${params.sub_out_path}", "sub-data", side_effect=True, replayable=False)
        ]
        sub_saved = self._save(sub_doc, expect_runnable=False)
        self.assertFalse(sub_saved["runnable"])
        self.assertTrue(sub_saved["blocking_issues"])

        parent = flow_protocol.new_flow_doc("调用不可回放子流程的父流程")
        parent["inputs_schema"] = _schema(
            {"sub_out_path": {"type": "string"}, "after_path": {"type": "string"}},
            ["sub_out_path", "after_path"],
        )
        parent["steps"] = [
            {
                "id": "sub_bad",
                "type": "subflow",
                "flow_id": sub_saved["flow_id"],
                "params": {"sub_out_path": "${params.sub_out_path}"},
            },
            _wstep("after_sub_w", "${params.after_path}", "parent-after"),
        ]
        parent_fid = self._save(parent)["flow_id"]
        res = self._run(parent_fid, params={"sub_out_path": str(sub_inside_file), "after_path": str(after_file)})
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(res["error_code"], "E_FLOW_NOT_RUNNABLE")
        self.assertFalse(sub_inside_file.exists(), "不可回放子流程内部步骤绝不应被执行")
        self.assertFalse(after_file.exists(), "子流程失败后父流程后续写文件步骤绝不应执行")

    # ================================================================== 6. 关键步骤失败绝不跳步
    def test_14_critical_step_failure_stops_following_writes(self):
        work = self._new_dir("crit_fail")
        blocker_file = work / "blocker.txt"
        blocker_file.write_text("i-am-a-regular-file", encoding="utf-8")
        illegal_target = str(blocker_file / "sub" / "x.txt")
        should_not = work / "should_not_exist.txt"

        doc = flow_protocol.new_flow_doc("关键写失败不跳步")
        doc["steps"] = [
            _wstep("s1", illegal_target, "must-fail"),
            _wstep("s2", str(should_not), "must-never-run"),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertFalse(should_not.exists(), "关键步骤失败后后续写文件绝不允许执行（磁盘文件不存在）")
        self.assertEqual(self._read_text(blocker_file), "i-am-a-regular-file", "原普通文件内容不得被破坏")
        self.assertTrue(res["error_code"], "失败结果必须有非空 error_code")

        logs_s1 = [e for e in res["logs"] if e.get("node_id") == "s1"]
        self.assertTrue(logs_s1, "运行日志必须记录失败节点 s1")
        self.assertEqual(logs_s1[-1]["status"], "failed")
        self.assertTrue(logs_s1[-1].get("error_code"))
        self.assertFalse([e for e in res["logs"] if e.get("node_id") == "s2" and e.get("status") == "ok"])

        # 真实 FlowStore 持久化的 steps_log 同样包含失败节点与错误码
        rec = self.store.get_run(fid, res["run_id"])
        self.assertIsNotNone(rec)
        self.assertFalse(rec["ok"])
        self.assertFalse(rec["verified"])
        persisted_s1 = [e for e in rec["steps_log"] if e.get("node_id") == "s1"]
        self.assertTrue(persisted_s1)
        self.assertEqual(persisted_s1[-1].get("status"), "failed")
        self.assertTrue(persisted_s1[-1].get("error_code"))

    def test_15_missing_input_file_read_failure_stops_next_write(self):
        work = self._new_dir("read_fail")
        missing = work / "definitely_missing_input_12345.txt"
        should_not = work / "should_not_exist_after_read.txt"
        doc = flow_protocol.new_flow_doc("读取不存在文件后停止")
        doc["steps"] = [
            _rstep("r_missing", str(missing)),
            _wstep("w_after_r", str(should_not), "never"),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertFalse(should_not.exists())
        self.assertFalse(missing.exists())

    # ================================================================== 7. 不可回放关键步骤拒绝运行
    def test_16_non_replayable_flow_refused_no_steps_executed_or_deleted(self):
        for mode_idx, flag_key in enumerate(("replayable", "recordable")):
            with self.subTest(flag=flag_key):
                work = self._new_dir(f"nonreplay_{mode_idx}")
                bad_target = work / "bad_step_target.txt"
                normal_target = work / "normal_step_target.txt"
                doc = flow_protocol.new_flow_doc(f"不可回放拒绝运行 {flag_key}")
                bad_node = _wstep("n_bad", str(bad_target), "bad", side_effect=True)
                bad_node[flag_key] = False
                doc["steps"] = [bad_node, _wstep("n_good", str(normal_target), "good")]

                saved = self._save(doc, expect_runnable=False)
                self.assertTrue(saved["ok"])
                self.assertFalse(saved["runnable"])
                self.assertTrue(saved["blocking_issues"])

                stored = self.store.get(saved["flow_id"])
                self.assertIsNotNone(stored)
                self.assertFalse(stored["runnable"])
                self.assertEqual(
                    [n["id"] for n in stored["steps"]],
                    ["n_bad", "n_good"],
                    "系统绝不能偷删不可回放关键步骤",
                )

                res = self._run(saved["flow_id"])
                self.assertFalse(res["ok"])
                self.assertFalse(res["verified"])
                self.assertEqual(res["error_code"], "E_FLOW_NOT_RUNNABLE")
                self.assertIn("不可复用", res["say"])
                self.assertIn("关键步骤", res["say"])
                self.assertTrue(res.get("blocking_issues"))
                self.assertFalse(bad_target.exists(), "不可回放步骤本身不得执行")
                self.assertFalse(normal_target.exists(), "正常后续写文件节点也绝不执行（既不跳步也不偷删）")

                rec = self.store.get_run(saved["flow_id"], res["run_id"])
                self.assertIsNotNone(rec, "拒绝运行也应留下真实失败运行记录")
                self.assertFalse(rec["ok"])
                self.assertEqual(rec["error_code"], "E_FLOW_NOT_RUNNABLE")

    # ================================================================== 8. on_error 有界重试（机制测试桩）
    def test_17_on_error_retry_succeeds_on_third_attempt_exact_count(self):
        # 机制测试桩（非真实模型能力验收）：仅模拟“前 2 次失败、第 3 次成功”的工具触发条件；
        # 引擎重试循环、参数解析、环境独立 verify 调用、attempt 日志与 FlowStore 持久化均真实执行。
        calls = {"n": 0}

        def _fn(args, ctx):
            ctx.check()
            calls["n"] += 1
            if calls["n"] < 3:
                return {
                    "ok": False, "verified": False, "error_code": "E_TRANSIENT_STUB",
                    "error": f"第{calls['n']}次模拟瞬时失败", "data": {}, "side_effect_committed": False,
                }
            return {"ok": True, "verified": True, "data": {"n": 3}, "side_effect_committed": False}

        spec = ToolSpec(
            name="stub_p3_flaky3",
            description="机制测试桩：前两次失败第三次成功的只读桩工具",
            parameters={"type": "object", "additionalProperties": False, "properties": {}},
            output_schema={"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
            when_to_use=("机制测试桩（非真实模型能力验收）",),
            risk_level="read", risk_categories=(), timeout_sec=5.0,
            verify=lambda a, env, vc: {
                "verified": env.get("ok") is True and (env.get("data") or {}).get("n") == 3,
                "detail": "核对桩返回 n==3",
            },
            recordable=True, replayable=True, parameterizable=True, idempotent=True,
            fn=_fn, layers=("native_api",),
        )
        self.reg.register(spec, replace=True)

        doc = flow_protocol.new_flow_doc("重试第3次成功")
        doc["steps"] = [
            _step("s1", "stub_p3_flaky3", {}, on_error={"action": "retry", "max_attempts": 3, "backoff_sec": 0.05})
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid)
        self.assertTrue(res["ok"], f"第3次应重试成功: {res}")
        self.assertTrue(res["verified"])
        self.assertEqual(calls["n"], 3, "桩调用次数必须精确等于 3（成功即停，不多跑）")
        self.assertEqual(res["stats"]["attempts"], 3)
        self.assertEqual(res["stats"]["retries"], 2)
        self.assertEqual(res["verified_count"], 1)

        node_logs = [e for e in res["logs"] if e.get("node_id") == "s1"]
        self.assertEqual([e["attempt"] for e in node_logs], [1, 2, 3], "日志必须包含多次 attempt 记录")
        self.assertEqual([e["status"] for e in node_logs], ["failed", "failed", "ok"])

        rec = self.store.get_run(fid, res["run_id"])
        persisted_attempts = [e["attempt"] for e in rec["steps_log"] if e.get("node_id") == "s1"]
        self.assertEqual(persisted_attempts, [1, 2, 3], "持久化 steps_log 同样记录每次 attempt")

    def test_18_on_error_retry_exhausts_max_attempts_two_exact(self):
        # 机制测试桩（非真实模型能力验收）：仅提供“永远失败”的工具回调；
        # 最大尝试次数截断、退避中断检查与失败终止均由真实引擎与真实注册表执行。
        calls = {"n": 0}

        def _fn(args, ctx):
            ctx.check()
            calls["n"] += 1
            return {
                "ok": False, "verified": False, "error_code": "E_ALWAYS_FAIL_STUB",
                "error": "机制测试桩：恒定失败", "data": {}, "side_effect_committed": False,
            }

        spec = ToolSpec(
            name="stub_p3_always_fail",
            description="机制测试桩：恒定失败的只读桩工具",
            parameters={"type": "object", "additionalProperties": False, "properties": {}},
            output_schema={"type": "object"},
            when_to_use=("机制测试桩（非真实模型能力验收）",),
            risk_level="read", risk_categories=(), timeout_sec=5.0,
            verify=lambda a, env, vc: {"verified": env.get("ok") is True, "detail": "ok"},
            recordable=True, replayable=True, parameterizable=True, idempotent=True,
            fn=_fn, layers=("native_api",),
        )
        self.reg.register(spec, replace=True)

        doc = flow_protocol.new_flow_doc("重试耗尽上限2次")
        doc["steps"] = [
            _step("s1", "stub_p3_always_fail", {}, on_error={"action": "retry", "max_attempts": 2, "backoff_sec": 0.05})
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(calls["n"], 2, "max_attempts=2 时桩必须恰好调用 2 次后停止失败")
        self.assertEqual(res["stats"]["attempts"], 2)
        self.assertEqual(res["stats"]["retries"], 1)
        self.assertEqual(res["error_code"], "E_ALWAYS_FAIL_STUB")
        attempts = [e["attempt"] for e in res["logs"] if e.get("node_id") == "s1"]
        self.assertEqual(attempts, [1, 2])

    def test_19_committed_unverified_side_effect_never_auto_retried(self):
        # 机制测试桩（非真实模型能力验收）：仅模拟“已提交副作用但未核实”的工具返回 envelope；
        # 引擎防重发安全判定、独立 verify 裁决、失败终止与错误说明全部真实执行。
        calls = {"n": 0}

        def _fn(args, ctx):
            ctx.check()
            calls["n"] += 1
            return {
                "ok": True,
                "verified": False,
                "side_effect_committed": True,
                "data": {"committed_marker": calls["n"]},
            }

        spec = ToolSpec(
            name="stub_p3_unverified_commit",
            description="机制测试桩：返回已提交副作用但未核实的低风险桩工具",
            parameters={"type": "object", "additionalProperties": False, "properties": {}},
            output_schema={"type": "object", "properties": {"committed_marker": {"type": "integer"}}},
            when_to_use=("机制测试桩（非真实模型能力验收）",),
            risk_level="low", risk_categories=(), timeout_sec=5.0,
            verify=lambda a, env, vc: {"verified": False, "detail": "机制测试桩：独立环境复核确认未核实"},
            recordable=True, replayable=True, parameterizable=True, idempotent=False,
            fn=_fn, layers=("native_api",),
        )
        self.reg.register(spec, replace=True)

        doc = flow_protocol.new_flow_doc("副作用未核实绝不自动重试")
        doc["steps"] = [
            _step(
                "s1", "stub_p3_unverified_commit", {},
                on_error={"action": "retry", "max_attempts": 4, "backoff_sec": 0.05},
            )
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(calls["n"], 1, "已提交副作用未核实时即使配置重试 4 次，实际调用次数也必须严格等于 1")
        self.assertEqual(res["stats"]["attempts"], 1)
        self.assertEqual(res["stats"]["retries"], 0)
        self.assertIn("禁止自动重试", res["error"])
        fail_logs = [e for e in res["logs"] if e.get("node_id") == "s1" and e.get("status") == "failed"]
        self.assertTrue(fail_logs)
        self.assertTrue(fail_logs[-1].get("side_effect_committed"))

    # ================================================================== 9. 超时
    def test_20_step_timeout_aborts_within_budget_no_followup(self):
        work = self._new_dir("timeout_test")
        should_not = work / "after_timeout_should_not_exist.txt"

        def _slow_fn(args, ctx):
            # 机制测试桩（非真实模型能力验收）：故意睡眠超过超时预算，验证真实 Future 超时中断机制。
            time.sleep(0.8)
            return {"ok": True, "verified": True, "data": {"slept": True}, "side_effect_committed": False}

        spec = ToolSpec(
            name="stub_p3_slow_sleep",
            description="机制测试桩：故意睡眠超时的纯读桩工具",
            parameters={"type": "object", "additionalProperties": False, "properties": {}},
            output_schema={"type": "object"},
            when_to_use=("机制测试桩（非真实模型能力验收）",),
            risk_level="read", risk_categories=(), timeout_sec=0.4,
            verify=lambda a, env, vc: {"verified": env.get("ok") is True, "detail": "ok"},
            recordable=True, replayable=True, parameterizable=True, idempotent=True,
            fn=_slow_fn, layers=("native_api",),
        )
        self.reg.register(spec, replace=True)

        doc = flow_protocol.new_flow_doc("步骤超时快速失败")
        doc["steps"] = [
            _step("slow1", "stub_p3_slow_sleep", {}, timeout_sec=0.3),
            _wstep("after_timeout", str(should_not), "never"),
        ]
        fid = self._save(doc)["flow_id"]
        t0 = time.monotonic()
        res = self._run(fid)
        elapsed = time.monotonic() - t0

        self.assertFalse(res["ok"], "超时的步骤不得被当作成功")
        self.assertFalse(res["verified"])
        self.assertIn(res["error_code"], ("E_TIMEOUT", "E_NODE_TIMEOUT"), f"实际 error_code={res['error_code']}")
        self.assertLess(elapsed, 3.0, f"超时步骤必须在预算内快速失败而不卡死，实际耗时 {elapsed:.3f}s")
        self.assertFalse(should_not.exists(), "超时失败后绝不执行后续写文件步骤")
        timeout_logs = [e for e in res["logs"] if e.get("node_id") == "slow1"]
        self.assertTrue(timeout_logs)
        self.assertEqual(timeout_logs[-1]["status"], "timeout")

    # ================================================================== 10. dry_run 零副作用
    def test_21_dry_run_zero_side_effect_and_excluded_from_formal_stats(self):
        work = self._new_dir("dry_run")
        target = work / "dry_target.txt"
        doc = flow_protocol.new_flow_doc("dry_run预演流程")
        doc["steps"] = [
            _wstep("w_dry", str(target), "dry-run-must-not-write"),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, dry_run=True)
        self.assertTrue(res["dry_run"])
        self.assertTrue(res["ok"], f"dry_run 静态预演本身应通过: {res}")
        self.assertEqual(res["executed"], 0)
        self.assertFalse(res["verified"])
        self.assertFalse(target.exists(), "dry_run 绝不产生真实磁盘写入副作用")

        rec = self.store.get_run(fid, res["run_id"])
        self.assertIsNotNone(rec)
        self.assertTrue(rec["dry_run"])
        self.assertFalse(rec["verified"])

        listed = self.store.list_runs(fid, limit=10)
        self.assertEqual(listed["total"], 1)
        self.assertTrue(listed["runs"][0]["dry_run"])

        stats = self.store.stats(fid)
        self.assertEqual(stats["runs"], 0, "dry_run 不计入正式运行次数")
        self.assertIsNone(stats["success_rate"], "零正式运行时 success_rate 必须为 None 而非伪造 0.0")
        self.assertEqual(stats["dry_runs"], 1)

    # ================================================================== 11. 断点调试与单步
    def test_22_step_mode_single_step_verified_on_disk(self):
        work = self._new_dir("step_mode")
        pa = work / "A.txt"
        pb = work / "B.txt"
        pc = work / "C.txt"
        doc = flow_protocol.new_flow_doc("三步单步调试真实写盘")
        doc["steps"] = [
            _wstep("s1", str(pa), "content-A"),
            _wstep("s2", str(pb), "content-B"),
            _wstep("s3", str(pc), "content-C"),
        ]
        fid = self._save(doc)["flow_id"]
        ctrl = RunController(step_mode=True)
        eng = self._engine()
        t, box = self._start_bg(
            ctrl,
            lambda: self._run(fid, engine=eng, controller=ctrl, step_mode=True, debug=True),
        )

        snap1 = self._wait_ctrl(
            ctrl,
            lambda s: s["status"] == "waiting_debug" and s["waiting_node_id"] == "s1",
            desc="进入 s1 前等待",
        )
        self.assertEqual(snap1["waiting_node_id"], "s1")
        self.assertFalse(pa.exists(), "单步停在第一步前时 A 不得存在")
        self.assertFalse(pb.exists(), "单步停在第一步前时 B 不得存在")
        self.assertFalse(pc.exists(), "单步停在第一步前时 C 不得存在")

        self.assertTrue(ctrl.step_once().get("ok"))
        self._wait_ctrl(
            ctrl,
            lambda s: s["status"] == "waiting_debug" and s["waiting_node_id"] == "s2",
            desc="第一次单步后停在 s2 前",
        )
        self.assertTrue(pa.is_file(), "执行第一步后 A 必须真实写入磁盘")
        self.assertEqual(self._read_text(pa), "content-A")
        self.assertFalse(pb.exists(), "尚未单步执行第二步时 B 不得存在")
        self.assertFalse(pc.exists(), "尚未执行第三步时 C 不得存在")

        self.assertTrue(ctrl.step_once().get("ok"))
        self._wait_ctrl(
            ctrl,
            lambda s: s["status"] == "waiting_debug" and s["waiting_node_id"] == "s3",
            desc="第二次单步后停在 s3 前",
        )
        self.assertTrue(pa.is_file())
        self.assertTrue(pb.is_file(), "第二次单步后 B 必须真实写入磁盘")
        self.assertEqual(self._read_text(pb), "content-B")
        self.assertFalse(pc.exists(), "未放行第三步时 C 不得存在")

        self.assertTrue(ctrl.run_to_breakpoint().get("ok"))
        res = self._join_ok(t, box)
        self.assertTrue(res["ok"], f"单步放行后整体应成功: {res}")
        self.assertTrue(res["verified"])
        self.assertTrue(pc.is_file())
        self.assertEqual(self._read_text(pc), "content-C")

        # debug=True 的真实运行记入 debug_runs，不污染正式成功率
        stats = self.store.stats(fid)
        self.assertEqual(stats["runs"], 0)
        self.assertIsNone(stats["success_rate"])
        self.assertEqual(stats["debug_runs"], 1)

    def test_23_breakpoint_stops_before_target_then_resumes(self):
        work = self._new_dir("breakpoints")
        pa = work / "bp_A.txt"
        pb = work / "bp_B.txt"
        pc = work / "bp_C.txt"
        doc = flow_protocol.new_flow_doc("断点调试流程")
        doc["steps"] = [
            _wstep("s1", str(pa), "bp-A"),
            _wstep("s2", str(pb), "bp-B"),
            _wstep("s3", str(pc), "bp-C"),
        ]
        fid = self._save(doc)["flow_id"]
        ctrl = RunController(step_mode=False, breakpoints=["s2"])
        eng = self._engine()
        t, box = self._start_bg(
            ctrl,
            lambda: self._run(fid, engine=eng, controller=ctrl, debug=True, breakpoints=["s2"]),
        )

        self._wait_ctrl(
            ctrl,
            lambda s: s["status"] == "waiting_debug" and s["waiting_node_id"] == "s2",
            desc="直接运行到断点 s2 前停下",
        )
        self.assertTrue(pa.is_file(), "断点在 s2 前，s1 应已执行落盘 A")
        self.assertEqual(self._read_text(pa), "bp-A")
        self.assertFalse(pb.exists(), "断点必须停在 s2 执行前，B 尚不存在")
        self.assertFalse(pc.exists(), "断点必须停在 s2 执行前，C 尚不存在")

        self.assertTrue(ctrl.run_to_breakpoint().get("ok"))
        res = self._join_ok(t, box)
        self.assertTrue(res["ok"], f"断点放行后应成功完成: {res}")
        self.assertTrue(res["verified"])
        for p, expected in ((pa, "bp-A"), (pb, "bp-B"), (pc, "bp-C")):
            self.assertTrue(p.is_file())
            self.assertEqual(self._read_text(p), expected)

    def test_24_pause_blocks_execution_and_resume_completes(self):
        work = self._new_dir("pause_resume")
        paths = [work / f"pause_{i}.txt" for i in range(3)]
        doc = flow_protocol.new_flow_doc("暂停与继续流程")
        doc["steps"] = [_wstep(f"p{i}", str(p), f"pause-body-{i}") for i, p in enumerate(paths)]
        fid = self._save(doc)["flow_id"]

        ctrl = RunController(step_mode=False)
        self.assertTrue(ctrl.pause())
        eng = self._engine()
        t, box = self._start_bg(
            ctrl,
            lambda: self._run(fid, engine=eng, controller=ctrl, record_history=False),
        )

        # 真实验证暂停窗口内引擎挂起、磁盘零新增文件（测试侧观察窗口，非引擎同步 sleep）
        time.sleep(0.3)
        snap = ctrl.snapshot()
        self.assertTrue(snap["paused"])
        self.assertEqual(snap["status"], "paused")
        self.assertTrue(t.is_alive(), "暂停时引擎线程应保持存活等待而非退出")
        for p in paths:
            self.assertFalse(p.exists(), "pause 生效期间磁盘绝不新增文件")

        resumed = ctrl.resume()
        self.assertTrue(resumed.get("ok"))
        res = self._join_ok(t, box)
        self.assertTrue(res["ok"], f"resume 后应跑完全部步骤: {res}")
        self.assertTrue(res["verified"])
        for i, p in enumerate(paths):
            self.assertTrue(p.is_file())
            self.assertEqual(self._read_text(p), f"pause-body-{i}")

    def test_25_stop_during_debug_cancels_without_remaining_files(self):
        work = self._new_dir("debug_stop")
        pa = work / "stop_A.txt"
        pb = work / "stop_B.txt"
        pc = work / "stop_C.txt"
        doc = flow_protocol.new_flow_doc("调试中停止流程")
        doc["steps"] = [
            _wstep("s1", str(pa), "stop-A"),
            _wstep("s2", str(pb), "stop-B"),
            _wstep("s3", str(pc), "stop-C"),
        ]
        fid = self._save(doc)["flow_id"]
        ctrl = RunController(step_mode=True)
        eng = self._engine()
        t, box = self._start_bg(
            ctrl,
            lambda: self._run(fid, engine=eng, controller=ctrl, debug=True, record_history=False),
        )
        self._wait_ctrl(ctrl, lambda s: s["status"] == "waiting_debug" and s["waiting_node_id"] == "s1")
        ctrl.step_once()
        self._wait_ctrl(
            ctrl,
            lambda s: s["status"] == "waiting_debug" and s["waiting_node_id"] == "s2",
            desc="停在第二步前准备停止",
        )
        self.assertTrue(pa.is_file())
        self.assertFalse(pb.exists())

        t_stop0 = time.monotonic()
        stop_ret = ctrl.stop()
        self.assertTrue(stop_ret.get("cancelled"))
        res = self._join_ok(t, box, timeout=5.0)
        stop_elapsed = time.monotonic() - t_stop0
        self.assertLess(stop_elapsed, 3.0, "stop() 后线程必须迅速退出")
        self.assertTrue(res["cancelled"], f"stop 后结果 cancelled 必须为 True: {res}")
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertTrue(pa.is_file(), "已执行的第一步文件保留真实状态")
        self.assertFalse(pb.exists(), "停止后后续文件 B 不生成")
        self.assertFalse(pc.exists(), "停止后后续文件 C 不生成")

    # ================================================================== 12. 输出参数与结果校验
    def test_26_outputs_template_binding_and_output_checks_pass_and_fail(self):
        work = self._new_dir("outputs_checks")
        target_ok = work / "out_ok.txt"
        doc_ok = flow_protocol.new_flow_doc("输出参数与校验通过")
        doc_ok["steps"] = [_wstep("s1", str(target_ok), "payload-ok")]
        doc_ok["outputs"] = [{"name": "result_file", "from": "${steps.s1.path}"}]
        doc_ok["output_checks"] = [{"expr": "output.result_file != ''"}]
        fid_ok = self._save(doc_ok)["flow_id"]
        r_ok = self._run(fid_ok)
        self.assertTrue(r_ok["ok"], f"output_checks 通过时流程应成功: {r_ok}")
        self.assertTrue(r_ok["verified"])
        self.assertIn("result_file", r_ok["outputs"])
        self._assert_realpath_eq(r_ok["outputs"]["result_file"], target_ok)

        target_bad = work / "out_bad.txt"
        doc_bad = flow_protocol.new_flow_doc("输出校验不通过")
        doc_bad["steps"] = [_wstep("s1", str(target_bad), "payload-bad")]
        doc_bad["outputs"] = [{"name": "result_file", "from": "${steps.s1.path}"}]
        doc_bad["output_checks"] = [{"expr": "output.result_file == 'nonexistent-wrong-path.txt'"}]
        fid_bad = self._save(doc_bad)["flow_id"]
        r_bad = self._run(fid_bad)
        self.assertFalse(r_bad["ok"], "output_checks 不满足时绝不能标记 ok=True")
        self.assertFalse(r_bad["verified"], "output_checks 失败时 verified 必须为 False")
        self.assertEqual(r_bad["error_code"], "E_OUTPUT_CHECK_FAILED")
        self._assert_realpath_eq(r_bad["outputs"]["result_file"], target_bad)
        self.assertTrue(target_bad.is_file(), "步骤本身已真实执行写盘，失败来自结果校验而非未执行")

        rec = self.store.get_run(fid_bad, r_bad["run_id"])
        self.assertIsNotNone(rec)
        self.assertFalse(rec["ok"])
        self.assertFalse(rec["verified"])
        self.assertEqual(rec["error_code"], "E_OUTPUT_CHECK_FAILED")

    def test_27_outputs_bare_dotted_from_resolves(self):
        work = self._new_dir("outputs_bare_from")
        target = work / "bare_from.txt"
        doc = flow_protocol.new_flow_doc("裸路径from输出解析")
        doc["steps"] = [_wstep("s1", str(target), "bare-ok")]
        # 契约与 flow_engine._eval_ref 文档均声明支持裸表达式 "steps.s1.path"（不带 ${} 包裹）
        doc["outputs"] = [{"name": "result_file", "from": "steps.s1.path"}]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid)
        self.assertTrue(res["ok"])
        self.assertTrue(res["verified"])
        self.assertNotEqual(
            res["outputs"].get("result_file"),
            "steps.s1.path",
            "from 为裸表达式 steps.s1.path 时必须解析为真实路径值，而不是原样字符串字面量",
        )
        self.assertTrue(isinstance(res["outputs"].get("result_file"), str))
        self._assert_realpath_eq(res["outputs"]["result_file"], target)

    # ================================================================== 13. 运行历史与日志持久化
    def test_28_run_history_steps_log_and_stats_success_rate_persisted(self):
        work = self._new_dir("history_stats")
        good_target = work / "formal_good.txt"
        blocker_file = work / "regular_blocker.txt"
        blocker_file.write_text("blocker", encoding="utf-8")
        bad_target = str(blocker_file / "sub" / "cannot_create.txt")

        doc = flow_protocol.new_flow_doc("正式运行历史与成功率")
        doc["inputs_schema"] = _schema({"target_path": {"type": "string"}}, ["target_path"])
        doc["steps"] = [
            _wstep("w1", "${params.target_path}", "formal-body"),
            _rstep("r1", "${steps.w1.path}"),
        ]
        fid = self._save(doc)["flow_id"]
        self.assertEqual(self.store.stats(fid)["runs"], 0)
        self.assertIsNone(self.store.stats(fid)["success_rate"])

        r1 = self._run(fid, params={"target_path": str(good_target)})
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["verified"])
        rec1 = self.store.get_run(fid, r1["run_id"])
        self.assertIsNotNone(rec1)
        self.assertEqual(rec1["status"], "done")
        self.assertTrue(rec1["ok"])
        self.assertTrue(rec1["verified"])
        self.assertIsInstance(rec1["duration_ms"], (int, float))
        self.assertTrue(rec1["steps_log"], "持久化的 steps_log 非空")

        for nid in ("w1", "r1"):
            entries = [e for e in rec1["steps_log"] if e.get("node_id") == nid]
            self.assertTrue(entries, f"steps_log 缺少节点 {nid} 的记录")
            ok_entries = [e for e in entries if e.get("status") == "ok"]
            self.assertTrue(ok_entries, f"节点 {nid} 缺少 status='ok' 的日志")
            entry = ok_entries[-1]
            for key in ("status", "duration_ms", "verified", "node_id"):
                self.assertIn(key, entry, f"日志条目缺少字段 {key}")
            self.assertIs(type(entry["verified"]), bool)
            self.assertTrue(entry["verified"])
            self.assertIsInstance(entry["duration_ms"], (int, float))
            self.assertGreaterEqual(entry["duration_ms"], 0)

        st1 = self.store.stats(fid)
        self.assertEqual(st1["runs"], 1)
        self.assertIsInstance(st1["success_rate"], float)
        self.assertEqual(st1["success_rate"], 1.0)

        # 再次跑一次失败的正式运行（真实文件工具写入非法路径失败）
        r2 = self._run(fid, params={"target_path": bad_target})
        self.assertFalse(r2["ok"])
        self.assertFalse(r2["verified"])
        rec2 = self.store.get_run(fid, r2["run_id"])
        self.assertIsNotNone(rec2)
        self.assertEqual(rec2["status"], "error")
        self.assertFalse(rec2["ok"])
        self.assertTrue(rec2["error_code"])

        st2 = self.store.stats(fid)
        self.assertEqual(st2["runs"], 2)
        self.assertEqual(st2["success_runs"], 1)
        self.assertEqual(st2["failed_runs"], 1)
        self.assertIsInstance(st2["success_rate"], float)
        self.assertEqual(st2["success_rate"], 0.5)

        listed = self.store.list_runs(fid, limit=10)
        self.assertEqual(listed["total"], 2)
        self.assertEqual(len(listed["runs"]), 2)
        self.assertGreaterEqual(listed["runs"][0]["started_at"], listed["runs"][1]["started_at"])

        # 重新实例化一个 FlowStore 指向同一目录，验证跨实例真实磁盘持久化而非内存缓存
        reopened = FlowStore(root_dir=self.store.root)
        st2_re = reopened.stats(fid)
        self.assertEqual(st2_re["runs"], 2)
        self.assertEqual(st2_re["success_rate"], 0.5)
        rec1_re = reopened.get_run(fid, r1["run_id"])
        self.assertIsNotNone(rec1_re)
        self.assertTrue(rec1_re["steps_log"])

    def test_29_engine_calls_minimal_store_interface_contract(self):
        work = self._new_dir("mem_store_test")
        target = work / "mem_store_real_file.txt"
        doc = flow_protocol.new_flow_doc("内存store契约测试")
        doc["steps"] = [_wstep("only_w", str(target), "mem-store-real-write")]
        doc = self._finalize(doc)
        mem_store = _MemStore()
        eng = self._engine(store=mem_store)
        res = self._run(doc, engine=eng, params={}, record_history=True)
        self.assertTrue(res["ok"], f"配合内存 store 引擎执行失败: {res}")
        self.assertTrue(res["verified"])
        self.assertTrue(target.is_file(), "真实 files_write 依然落盘到临时目录")
        self.assertEqual(self._read_text(target), "mem-store-real-write")

        self.assertEqual(len(mem_store.start_calls), 1)
        self.assertEqual(mem_store.start_calls[0][0], doc["flow_id"])
        self.assertTrue(mem_store.log_entries, "引擎应向 store.append_run_log 推送步骤日志")
        self.assertTrue(any(e.get("node_id") == "only_w" for _f, _r, e in mem_store.log_entries))
        self.assertEqual(len(mem_store.finish_calls), 1)
        self.assertTrue(mem_store.finish_calls[0][2]["ok"])
        self.assertTrue(mem_store.finish_calls[0][2]["verified"])

    # ================================================================== 14. AI 自愈默认关闭
    def test_30_ai_heal_default_off_never_calls_suggester(self):
        spy_calls = []

        def _spy(payload):
            spy_calls.append(payload)
            raise AssertionError("默认配置下绝不允许调用 AI 模型自愈建议器！")

        eng = FlowEngine(self.reg, store=self.store, cfg={}, confirm=self._confirm, ai_suggester=_spy)
        doc = flow_protocol.new_flow_doc("默认关闭AI自愈定位失败")
        # browser_click 的 spec recordable/replayable=True，runnable=True；
        # 不存在的 selector 会在真实 bind_step_locator 阶段失败且不启动浏览器、不联网。
        doc["steps"] = [
            _step("bc1", "browser_click", {"selector": "#nonexistent-xyz-999"}),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, engine=eng)
        self.assertEqual(len(spy_calls), 0, "默认配置下 ai_suggester 调用次数必须为 0")
        self.assertEqual(res["model_calls"], 0)
        self.assertIs(res["model_called"], False)
        self.assertFalse(res["ok"])
        self.assertFalse(res["verified"])
        self.assertEqual(
            res["error_code"], "E_DOM_LOCATOR_NOT_FOUND",
            "必须真实走到 DOM 定位失败分支，而不是因流程不可回放提前被拒绝",
        )

    def test_31_ai_heal_double_opt_in_global_only_still_off(self):
        spy_calls = []

        def _spy(payload):
            spy_calls.append(payload)
            return {"model_calls": 1, "model_called": True, "chosen_cid": "c0"}

        eng = FlowEngine(
            self.reg, store=self.store,
            cfg={"flow_healing": {"local_enabled": True, "ai_enabled": True}},
            confirm=self._confirm, ai_suggester=_spy,
        )
        doc = flow_protocol.new_flow_doc("双重开关仅全局开仍不调模型")
        doc["healing_policy"] = {"local_enabled": True, "ai_enabled": False}
        doc["steps"] = [
            _step("bc1", "browser_click", {"selector": "#nonexistent-xyz-999"}),
        ]
        fid = self._save(doc)["flow_id"]
        res = self._run(fid, engine=eng)
        self.assertEqual(len(spy_calls), 0, "仅全局开启而流程 healing_policy.ai_enabled=False 时仍必须 0 调用模型")
        self.assertEqual(res["model_calls"], 0)
        self.assertIs(res["model_called"], False)
        self.assertFalse(res["ok"])

    # ================================================================== 附：参数静态/运行前校验不产生副作用
    def test_32_param_validation_rejects_unknown_and_missing_before_side_effect(self):
        work = self._new_dir("param_guard")
        target = work / "param_guard_never.txt"
        doc = flow_protocol.new_flow_doc("运行参数严格校验")
        doc["inputs_schema"] = _schema({"content": {"type": "string"}}, ["content"])
        doc["steps"] = [_wstep("w_param", str(target), "${params.content}")]
        fid = self._save(doc)["flow_id"]

        for case, bad_params in (
            ("missing_required", {}),
            ("unknown_extra", {"content": "hi", "unexpected_param": 1}),
            ("wrong_type", {"content": 123}),
        ):
            with self.subTest(case=case):
                res = self._run(fid, params=bad_params)
                self.assertFalse(res["ok"])
                self.assertFalse(res["verified"])
                self.assertEqual(res["error_code"], "E_INVALID_PARAMS")
                self.assertFalse(target.exists(), f"参数校验失败（{case}）不得产生任何磁盘写入")

    # ================================================================== 附：节点级亚秒超时预算契约
    def test_33_node_timeout_subsecond_budget_respected(self):
        # 机制测试桩（非真实模型能力验收）：纯读桩仅睡眠 0.8s（不触发网络/文件副作用）；
        # spec.timeout_sec 故意给足 5.0s，单独检验节点 timeout_sec=0.3（schema 合法范围 0.1..900）是否被真实遵守。
        def _sleep_08(args, ctx):
            time.sleep(0.8)
            return {"ok": True, "verified": True, "data": {"done": True}, "side_effect_committed": False}

        spec = ToolSpec(
            name="stub_p3_node_timeout_probe",
            description="机制测试桩：睡眠0.8秒验证节点亚秒超时预算的纯读桩工具",
            parameters={"type": "object", "additionalProperties": False, "properties": {}},
            output_schema={"type": "object"},
            when_to_use=("机制测试桩（非真实模型能力验收）",),
            risk_level="read", risk_categories=(), timeout_sec=5.0,
            verify=lambda a, env, vc: {"verified": env.get("ok") is True, "detail": "ok"},
            recordable=True, replayable=True, parameterizable=True, idempotent=True,
            fn=_sleep_08, layers=("native_api",),
        )
        self.reg.register(spec, replace=True)

        doc = flow_protocol.new_flow_doc("节点0.3秒超时预算")
        doc["steps"] = [_step("subsec1", "stub_p3_node_timeout_probe", {}, timeout_sec=0.3)]
        # _save 内部已断言 validate_flow ok=True 且 runnable=True（确认 0.3 秒配置在协议上合法）
        fid = self._save(doc)["flow_id"]
        t0 = time.monotonic()
        res = self._run(fid)
        elapsed = time.monotonic() - t0

        self.assertFalse(
            res["ok"],
            f"节点配置 timeout_sec=0.3（协议允许 0.1..900）时，睡眠 0.8s 的步骤必须超时失败；"
            f"实际却成功返回（引擎疑似把节点超时预算强行抬高到了 >=1s），elapsed={elapsed:.3f}s, res_ok={res['ok']}",
        )
        self.assertFalse(res["verified"])
        self.assertIn(res["error_code"], ("E_TIMEOUT", "E_NODE_TIMEOUT"))
        self.assertLess(elapsed, 0.3 + 1.2, f"节点超时应在 0.3s 预算附近快速触发，实际耗时 {elapsed:.3f}s")


if __name__ == "__main__":
    unittest.main()
