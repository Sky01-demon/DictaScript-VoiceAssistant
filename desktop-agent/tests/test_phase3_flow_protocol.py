"""Phase-3 flow_protocol 纯逻辑单元测试（零网络、零子进程、纯本地内存/临时目录）。"""
from __future__ import annotations

import ast
import copy
import json
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import flow_protocol as fp
from flow_protocol import (
    FORMAT,
    FORMAT_VERSION,
    SCHEMA_VERSION,
    MAX_NODES,
    MAX_DEPTH,
    MAX_SUBFLOW_DEPTH,
    NODE_TYPES,
    TRANSFORM_OPS,
    REVISION_EXCLUDE_KEYS,
    SAFE_FUNCTIONS,
    FlowProtocolError,
    ExpressionError,
    compute_revision,
    finalize_revision,
    new_flow_doc,
    iter_nodes,
    find_node,
    eval_expr,
    resolve_value,
    evaluate_condition,
    transform_data,
    validate_flow,
    validate_params,
    list_input_params,
    make_next_version,
    flow_diff,
)


class FakeSpec:
    def __init__(self, name, risk_level="read", replayable=True, recordable=True, parameters=None):
        self.name = name
        self.risk_level = risk_level
        self.replayable = replayable
        self.recordable = recordable
        self.parameters = parameters or {"type": "object", "properties": {}}


class FakeRegistry:
    def __init__(self, specs=()):
        self._tools = {s.name: s for s in specs}

    def get(self, name):
        return self._tools.get(str(name or "").replace(".", "_"))


def _step(nid, tool="excel_read", args=None, **extra):
    d = {"type": "step", "id": nid, "name": f"步骤{nid}", "tool": tool, "args": dict(args or {})}
    d.update(extra)
    return d


def _make_valid_flow():
    doc = new_flow_doc("季度销售汇总", description="测试流程", flow_id="flow_testflow01")
    doc["inputs_schema"] = {
        "type": "object",
        "properties": {
            "file_path": {"type": "string", "title": "文件路径"},
            "count": {"type": "integer", "default": 5},
            "min_amount": {"type": "number", "default": 10},
            "rows": {"type": "array"},
        },
        "required": ["file_path"],
        "additionalProperties": False,
    }
    doc["steps"] = [
        _step("n_read", tool="excel_read", args={"path": "${params.file_path}"}),
        {
            "type": "sequence", "id": "n_seq", "name": "顺序块",
            "children": [
                {
                    "type": "condition", "id": "n_cond", "when": "${params.count > 0}",
                    "then": [
                        {"type": "set_var", "id": "n_set", "var": "has_items", "value": True},
                    ],
                    "else": [
                        {"type": "set_var", "id": "n_set_zero", "var": "has_items", "value": False},
                    ],
                },
            ],
        },
        {
            "type": "loop", "id": "n_loop", "mode": "for_each", "source": "${params.rows}",
            "max_iterations": 100, "item_var": "cur_row", "index_var": "cur_idx",
            "body": [
                {
                    "type": "transform", "id": "n_trans", "op": "filter_rows",
                    "input": "${params.rows}",
                    "args": {"where": {"expr": "item.金额 >= params.min_amount"}},
                    "save_as": "kept_rows",
                },
            ],
        },
        {
            "type": "subflow", "id": "n_sub", "flow_id": "flow_child01",
            "version": 1, "params": {"count": "${params.count}"},
        },
    ]
    doc["outputs"] = [
        {"name": "saved_path", "from": "steps.n_read.path"},
        {"name": "total", "from": "${params.count}"},
    ]
    return finalize_revision(doc)


# ---------------------------------------------------------------------------
# 常量、元信息与源码安全红线
# ---------------------------------------------------------------------------

class TestModuleBasics(unittest.TestCase):
    def test_constants_and_exceptions(self):
        self.assertEqual(FORMAT, "ds-flow")
        self.assertEqual(FORMAT_VERSION, 1)
        self.assertEqual(SCHEMA_VERSION, "ds-flow/1.0")
        self.assertEqual(MAX_NODES, 600)
        self.assertEqual(MAX_DEPTH, 16)
        self.assertEqual(MAX_SUBFLOW_DEPTH, 8)
        self.assertEqual(NODE_TYPES, ("step", "sequence", "condition", "loop", "set_var", "transform", "subflow"))
        self.assertEqual(len(TRANSFORM_OPS), 15)
        self.assertEqual(TRANSFORM_OPS, (
            "map_column", "filter_rows", "sort_rows", "dedupe", "pick_fields", "merge_tables",
            "to_text", "to_json", "template", "regex_extract", "slice", "math_op", "length", "flatten",
            "select_columns",
        ))
        for k in ("revision", "runnable", "title", "description", "favorite", "category", "tags", "triggers", "archived"):
            self.assertIn(k, REVISION_EXCLUDE_KEYS)
        required_fns = {
            "len", "str", "int", "float", "bool", "abs", "round", "min", "max", "sum",
            "exists", "empty", "contains", "startswith", "endswith",
            "lower", "upper", "trim", "join", "split", "replace",
            "basename", "dirname", "extname", "file_stem", "path_join", "concat",
            "json_dumps", "json_loads", "today", "now",
        }
        self.assertTrue(required_fns.issubset(set(SAFE_FUNCTIONS)))
        self.assertTrue(issubclass(FlowProtocolError, ValueError))
        self.assertTrue(issubclass(ExpressionError, FlowProtocolError))

    def test_source_uses_no_eval_exec_network_or_subprocess(self):
        src = Path(fp.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        forbidden_modules = {"subprocess", "socket", "urllib", "http", "requests", "httpx", "asyncio"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.assertNotIn(node.func.id, ("eval", "exec", "__import__"))
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden_modules)
            if isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden_modules)

    def test_new_flow_doc_shape(self):
        d = new_flow_doc("我的流程", description="desc", category="财务")
        self.assertEqual(d["format"], "ds-flow")
        self.assertEqual(d["schema_version"], "ds-flow/1.0")
        self.assertRegex(d["flow_id"], r"^flow_[a-z0-9]{4,32}$")
        self.assertEqual(d["version"], 1)
        self.assertEqual(d["inputs_schema"]["additionalProperties"], False)
        self.assertEqual(d["healing_policy"], {"local_enabled": True, "ai_enabled": False})
        self.assertEqual(d["category"], "财务")
        self.assertFalse(d["runnable"])
        self.assertEqual(d["revision"], compute_revision(d))
        self.assertEqual(d["created_at"], d["updated_at"])


# ---------------------------------------------------------------------------
# 安全表达式求值
# ---------------------------------------------------------------------------

class TestExpressions(unittest.TestCase):
    def setUp(self):
        self.ctx = {
            "params": {
                "count": 12, "amount": 88.5, "flag": True, "zero": 0, "empty_s": "",
                "tags": ["a", "b"], "rows": [{"金额": 30, "城市": "北京"}, {"金额": 90, "城市": "上海"}],
                "nested": {"内层": {"值": 7}},
            },
            "vars": {"my_var": 9},
            "steps": {"s1": {"ok": True, "verified": True, "data": {"path": "D:/out.xlsx"}, "path": "D:/out.xlsx"}},
            "item": {"金额": 66},
            "index": 2,
        }

    def test_reject_dangerous_expressions(self):
        bad_exprs = [
            "__import__('os')",
            "().__class__",
            "[x for x in range(3)]",
            "lambda: 1",
            "open('D:/secret.txt')",
            "(1).__class__",
            "params.foo()",
            "params.__class__",
            "params._secret",
            "_hidden",
            "2**100000",
            "2 ** -100",
            "f'{params.count}'",
            "{k: v for k, v in params.items()}",
            "(x := 5)",
            "no_such_variable_xyz",
            "no_such_function_abc(1)",
            "getattr(params, 'count')",
            "params['rows'][0].keys()",
            "{'a': 1, **params}",
            "b'bytes'",
        ]
        for expr in bad_exprs:
            with self.subTest(expr=expr):
                with self.assertRaises(ExpressionError):
                    eval_expr(expr, self.ctx)

    def test_reject_oversized_expression_and_output(self):
        # 源码表达式本身超过 2000 字符
        with self.assertRaises(ExpressionError):
            eval_expr("1 + " * 1200 + "1", self.ctx)
        # 运行期字符串拼接超过 200_000 字符
        ctx = {"params": {"s": "汉" * 150_000}}
        with self.assertRaises(ExpressionError):
            eval_expr("params.s + params.s", ctx)
        with self.assertRaises(ExpressionError):
            eval_expr("concat(params.s, params.s)", ctx)
        with self.assertRaises(ExpressionError):
            eval_expr("replace(params.big, 'a', params.s)", {"params": {"big": "a" * 1000, "s": "b" * 1000}})
        # 非数值字符串乘法也被禁止（防内存放大）
        with self.assertRaises(ExpressionError):
            eval_expr("'x' * 1000000", {})

    def test_reject_non_mapping_attribute_and_unknown_keys(self):
        with self.assertRaises(ExpressionError):
            eval_expr("params.missing_key", self.ctx)
        with self.assertRaises(ExpressionError):
            eval_expr("params.count.real", self.ctx)
        with self.assertRaises(ExpressionError):
            eval_expr("params.rows[99]", self.ctx)
        with self.assertRaises(ExpressionError):
            eval_expr("params.tags['bad']", self.ctx)

    def test_arithmetic_compare_bool_and_index(self):
        self.assertEqual(eval_expr("params.count + 3 * 2", self.ctx), 18)
        self.assertEqual(eval_expr("${params.count > 10 and params.amount >= 88.5}", self.ctx), True)
        self.assertIs(eval_expr("params.count > 10 and params.amount > 100", self.ctx), False)
        self.assertIs(eval_expr("not (params.count == 13)", self.ctx), True)
        self.assertIs(eval_expr("not (params.count == 12)", self.ctx), False)
        self.assertEqual(eval_expr("-params.count + +5", self.ctx), -7)
        self.assertEqual(eval_expr("2 ** 8", self.ctx), 256)
        self.assertEqual(eval_expr("7 % 3 + 10 // 3", self.ctx), 4)
        self.assertEqual(eval_expr("item.金额", self.ctx), 66)
        self.assertEqual(eval_expr("params.nested.内层.值", self.ctx), 7)
        self.assertEqual(eval_expr("params.rows[0]['金额']", self.ctx), 30)
        self.assertEqual(eval_expr("params.rows[-1].城市", self.ctx), "上海")
        self.assertEqual(eval_expr("'b' in params.tags", self.ctx), True)
        self.assertEqual(eval_expr("'z' not in params.tags", self.ctx), True)
        self.assertEqual(eval_expr("params.count in (11, 12, 13)", self.ctx), True)
        self.assertEqual(eval_expr("my_var + 1", self.ctx), 10)  # vars 简写查找
        self.assertEqual(eval_expr("steps.s1.data.path", self.ctx), "D:/out.xlsx")
        self.assertEqual(eval_expr("${params.count} ", self.ctx), 12)
        self.assertEqual(eval_expr("10 / 4", self.ctx), 2.5)
        with self.assertRaises(ExpressionError):
            eval_expr("1 / 0", self.ctx)
        with self.assertRaises(ExpressionError):
            eval_expr("params.count > 'abc'", self.ctx)

    def test_slice_clamp_and_negative(self):
        ctx = {"params": {"rows": list(range(30_000)), "s": "abcdef"}}
        self.assertEqual(eval_expr("params.rows[0:20000]", ctx), list(range(10_000)))
        self.assertEqual(len(eval_expr("params.s[1:5]", ctx)), 4)
        self.assertEqual(eval_expr("params.s[1:5]", ctx), "bcde")
        self.assertEqual(eval_expr("params.s[-3:]", ctx), "def")

    def test_short_circuit_avoids_errors(self):
        self.assertIs(eval_expr("exists(params.nope) and params.nope > 0", self.ctx), False)
        self.assertIs(eval_expr("True or (1/0 > 0)", self.ctx), True)
        self.assertIs(eval_expr("False and totally_unknown_name", self.ctx), False)

    def test_safe_functions_all_work(self):
        c = self.ctx
        self.assertEqual(eval_expr("len(params.rows)", c), 2)
        self.assertEqual(eval_expr("str(params.count)", c), "12")
        self.assertEqual(eval_expr("int('42') + float('0.5')", c), 42.5)
        self.assertIs(eval_expr("bool(params.count)", c), True)
        self.assertEqual(eval_expr("abs(0 - 7)", c), 7)
        self.assertEqual(eval_expr("round(3.14159, 2)", c), 3.14)
        self.assertEqual(eval_expr("min(4, 2, 9)", c), 2)
        self.assertEqual(eval_expr("max(params.tags)", c), "b")
        self.assertEqual(eval_expr("sum([1,2,3])", c), 6)
        self.assertIs(eval_expr("empty(params.empty_s)", c), True)
        self.assertIs(eval_expr("empty(params.zero)", c), False)
        self.assertIs(eval_expr("contains(params.tags, 'a')", c), True)
        self.assertIs(eval_expr("contains('hello', 'ell')", c), True)
        self.assertIs(eval_expr("startswith('abcdef', 'abc')", c), True)
        self.assertIs(eval_expr("endswith('abcdef', 'def')", c), True)
        self.assertEqual(eval_expr("lower('AbC')", c), "abc")
        self.assertEqual(eval_expr("upper('AbC')", c), "ABC")
        self.assertEqual(eval_expr("trim('  hi  ')", c), "hi")
        self.assertEqual(eval_expr("join(['a','b','c'], '-')", c), "a-b-c")
        self.assertEqual(eval_expr("join(',', ['x','y'])", c), "x,y")
        self.assertEqual(eval_expr("split('a,b,c', ',')", c), ["a", "b", "c"])
        self.assertEqual(eval_expr("replace('aaa', 'a', 'b', 2)", c), "bba")
        self.assertEqual(eval_expr("basename('D:/dir/report.xlsx')", c), "report.xlsx")
        self.assertEqual(eval_expr("file_stem('D:/dir/report.xlsx')", c), "report")
        self.assertEqual(eval_expr("extname('D:/dir/report.xlsx')", c), ".xlsx")
        self.assertEqual(eval_expr("dirname('D:/dir/report.xlsx')", c).replace("\\", "/"), "D:/dir")
        joined = eval_expr("path_join('D:/', 'a', 'b.txt')", c).replace("\\", "/")
        self.assertTrue(joined.endswith("a/b.txt") or joined == "D:/a/b.txt", joined)
        self.assertEqual(eval_expr("concat('a', 1, True)", c), "a1True")
        self.assertEqual(eval_expr("concat([1], [2,3])", c), [1, 2, 3])
        dumped = eval_expr("json_dumps(params.tags)", c)
        self.assertEqual(json.loads(dumped), ["a", "b"])
        self.assertEqual(eval_expr("json_loads('[1, 2, 3]')", c), [1, 2, 3])
        with self.assertRaises(ExpressionError):
            eval_expr("json_loads(params.s)", {"params": {"s": "[" + "1," * 60_000 + "1]"}})
        self.assertRegex(eval_expr("today()", c), r"^\d{4}-\d{2}-\d{2}$")
        self.assertRegex(eval_expr("now()", c), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_exists_semantics(self):
        self.assertIs(eval_expr("exists(params.count)", self.ctx), True)
        self.assertIs(eval_expr("exists(params.zero)", self.ctx), True)  # 0 算存在
        self.assertIs(eval_expr("exists(params.flag)", self.ctx), True)
        self.assertIs(eval_expr("exists(params.empty_s)", self.ctx), False)
        self.assertIs(eval_expr("exists(params.no_key)", self.ctx), False)
        self.assertIs(eval_expr("exists(params.no_key.deep.attr[0])", self.ctx), False)
        self.assertIs(eval_expr("exists(None)", self.ctx), False)
        self.assertIs(eval_expr("exists([])", self.ctx), False)
        self.assertIs(eval_expr("exists({})", self.ctx), False)

    def test_ctx_root_defaults_when_missing(self):
        self.assertEqual(eval_expr("params", {}), {})
        self.assertEqual(eval_expr("vars", {}), {})
        self.assertEqual(eval_expr("steps", {}), {})
        self.assertIsNone(eval_expr("result", {}))
        self.assertIsNone(eval_expr("output", {}))
        self.assertIsNone(eval_expr("item", {}))
        self.assertIsNone(eval_expr("index", {}))
        self.assertIs(eval_expr("exists(result.verified)", {}), False)
        self.assertIs(eval_expr("exists(params.anything)", {}), False)

    def test_validate_ast_static_only(self):
        # 静态校验不应执行也不因未知运行时变量而失败（只查白名单与语法）
        tree = ast.parse("steps.s1.data + params.whatever", mode="eval")
        self.assertTrue(fp._validate_ast(tree))
        for bad in ("open('x')", "x.y()", "__import__('os')", "[i for i in a]"):
            t = ast.parse(bad, mode="eval")
            with self.assertRaises(ExpressionError):
                fp._validate_ast(t)


# ---------------------------------------------------------------------------
# resolve_value 类型化模板与条件判断
# ---------------------------------------------------------------------------

class TestResolveAndConditions(unittest.TestCase):
    def test_resolve_value_typed_and_deepcopy(self):
        ctx = {"params": {"count": 7, "rows": [{"金额": 10, "tags": ["a"]}], "obj": {"a": 1}}}
        v = resolve_value("${params.count}", ctx)
        self.assertIs(type(v), int)
        self.assertEqual(v, 7)
        rows = resolve_value("${params.rows}", ctx)
        self.assertIsInstance(rows, list)
        self.assertEqual(rows, [{"金额": 10, "tags": ["a"]}])
        self.assertIsNot(rows, ctx["params"]["rows"])
        rows[0]["tags"].append("mutated")
        rows[0]["金额"] = 999
        self.assertEqual(ctx["params"]["rows"][0], {"金额": 10, "tags": ["a"]})
        # 非字符串值与嵌套结构深拷贝
        src = {"n": "${params.count}", "arr": ["${params.rows}", "plain", 42]}
        out = resolve_value(src, ctx)
        self.assertEqual(out["n"], 7)
        self.assertEqual(out["arr"][0][0]["金额"], 10)
        self.assertEqual(out["arr"][2], 42)

    def test_resolve_value_mixed_interpolation_and_errors(self):
        ctx = {"params": {"index": 3, "count": 2}, "item": "苹果", "b": True, "n": None}
        self.assertEqual(resolve_value("第${params.index}个_${item}", ctx), "第3个_苹果")
        self.assertEqual(resolve_value("标志=${b} 空=${n} 数=${params.count}", ctx), "标志=true 空= 数=2")
        self.assertEqual(resolve_value("${params.obj}", {"params": {"obj": {"k": "值"}}}), {"k": "值"})
        self.assertEqual(resolve_value("无插值文本", ctx), "无插值文本")
        with self.assertRaises(ExpressionError):
            resolve_value("${params.not_exist}", ctx)
        with self.assertRaises(ExpressionError):
            resolve_value("${__import__('os')}", ctx)

    def test_condition_basic_and_kind_variants(self):
        self.assertIs(evaluate_condition(None, {}), True)
        self.assertIs(evaluate_condition(True, {}), True)
        self.assertIs(evaluate_condition(False, {}), False)
        ctx = {"params": {"x": 5}, "result": {"verified": True}, "output": "导出完成：成功", "item": {"金额": 20}}
        self.assertIs(evaluate_condition("${params.x == 5}", ctx), True)
        self.assertIs(evaluate_condition("params.x < 3", ctx), False)
        self.assertIs(evaluate_condition({"expr": "params.x * 2 == 10"}, ctx), True)
        self.assertIs(evaluate_condition({"kind": "expr", "expr": "params.x > 1"}, ctx), True)
        self.assertIs(evaluate_condition({"kind": "verified"}, ctx), True)
        self.assertIs(evaluate_condition({"kind": "verified"}, {}), False)
        self.assertIs(evaluate_condition({"kind": "text_contains", "text": "Hello World", "needle": "World"}, {}), True)
        self.assertIs(evaluate_condition({"kind": "text_contains", "needle": "成功"}, ctx), True)
        self.assertIs(evaluate_condition({"kind": "text_contains", "use_output": True, "text": "忽略我", "needle": "导出"}, ctx), True)
        self.assertIs(evaluate_condition({"kind": "field_truthy", "field": "params.x"}, ctx), True)
        self.assertIs(evaluate_condition({"kind": "field_truthy", "field": "item.金额"}, dict(ctx, row={"金额": 20})), True)
        self.assertIs(evaluate_condition({"kind": "field_truthy", "field": "params.missing"}, ctx), False)
        with self.assertRaises(ExpressionError):
            evaluate_condition({"kind": "totally_unknown_kind"}, ctx)
        with self.assertRaises(ExpressionError):
            evaluate_condition(12345, ctx)

    def test_condition_file_kinds_with_tempdir(self):
        with tempfile.TemporaryDirectory(prefix="ds_p3_proto_") as tmp:
            empty_f = Path(tmp) / "empty.txt"
            empty_f.write_text("", encoding="utf-8")
            full_f = Path(tmp) / "full.txt"
            full_f.write_text("数据内容", encoding="utf-8")
            missing_f = Path(tmp) / "missing.txt"
            ctx = {"params": {"full": str(full_f), "empty": str(empty_f), "missing": str(missing_f), "dir": tmp}}
            self.assertIs(evaluate_condition({"kind": "file_exists", "path": "${params.full}"}, ctx), True)
            self.assertIs(evaluate_condition({"kind": "file_exists", "path": "${params.missing}"}, ctx), False)
            self.assertIs(evaluate_condition({"kind": "file_exists", "path": tmp}, ctx), False)
            self.assertIs(evaluate_condition({"kind": "file_nonempty", "path": "${params.full}"}, ctx), True)
            self.assertIs(evaluate_condition({"kind": "file_nonempty", "path": "${params.empty}"}, ctx), False)
            self.assertIs(evaluate_condition({"kind": "file_nonempty", "path": "${params.missing}"}, ctx), False)
            self.assertIs(evaluate_condition({"kind": "dir_exists", "path": "${params.dir}"}, ctx), True)
            self.assertIs(evaluate_condition({"kind": "dir_exists", "path": "${params.full}"}, ctx), False)

    def test_condition_field_op_all_ops_and_aliases(self):
        ctx = {"params": {"n": 10, "s": "hello world", "lst": [1, 2, 3], "z": "", "e": [], "zero": 0}}
        cases = [
            ({"field": "params.n", "op": "eq", "value": 10}, True),
            ({"field": "params.n", "op": "=", "value": 11}, False),
            ({"field": "params.n", "op": "== ", "value": 10}, True),
            ({"field": "params.n", "op": "==", "value": 10}, True),
            ({"field": "params.n", "op": "ne", "value": 5}, True),
            ({"field": "params.n", "op": "gt", "value": 9}, True),
            ({"field": "params.n", "op": ">", "value": 10}, False),
            ({"field": "params.n", "op": "ge", "value": 10}, True),
            ({"field": "params.n", "op": ">=", "value": 11}, False),
            ({"field": "params.n", "op": "lt", "value": 11}, True),
            ({"field": "params.n", "op": "<", "value": 10}, False),
            ({"field": "params.n", "op": "<=", "value": 10}, True),
            ({"field": "params.s", "op": "contains", "value": "world"}, True),
            ({"field": "params.s", "op": "not_contains", "value": "xyz"}, True),
            ({"field": "params.lst", "op": "contains", "value": 2}, True),
            ({"field": 2, "op": "in", "value": "${params.lst}"}, True),
            ({"field": 99, "op": "not_in", "value": "${params.lst}"}, True),
            ({"field": "params.n", "op": "exists"}, True),
            ({"field": "params.missing", "op": "exists"}, False),
            ({"field": "params.zero", "op": "exists"}, True),
            ({"field": "params.n", "op": "truthy"}, True),
            ({"field": "params.n", "op": "falsy"}, False),
            ({"field": "params.missing", "op": "falsy"}, True),
            ({"field": "params.z", "op": "empty"}, True),
            ({"field": "params.e", "op": "empty"}, True),
            ({"field": "params.zero", "op": "empty"}, False),
            ({"field": "params.n", "op": "not_empty"}, True),
            ({"field": "params.s", "op": "startswith", "value": "hello"}, True),
            ({"field": "params.s", "op": "endswith", "value": "world"}, True),
            ({"left": "${params.n + 1}", "op": "gt", "value": 10}, True),
        ]
        for cond, expected in cases:
            with self.subTest(cond=cond):
                self.assertIs(evaluate_condition(cond, ctx), expected)
        # 类型不匹配比较按约定返回 False（不抛异常）
        self.assertIs(evaluate_condition({"field": "params.n", "op": "gt", "value": "abc"}, ctx), False)
        self.assertIs(evaluate_condition({"field": 5, "op": "contains", "value": 1}, ctx), False)
        self.assertIs(evaluate_condition({"field": 5, "op": "not_contains", "value": 1}, ctx), True)
        with self.assertRaises(ExpressionError):
            evaluate_condition({"field": "params.n", "op": "unknown_op", "value": 1}, ctx)


# ---------------------------------------------------------------------------
# 14 种 transform_data
# ---------------------------------------------------------------------------

class TestTransforms(unittest.TestCase):
    def test_01_map_column(self):
        rows = [{"金额": 10, "名": "a"}, {"金额": 20}, {"名": "c"}]
        self.assertEqual(transform_data("map_column", rows, {"column": "金额"}, {}), [10, 20, None])
        self.assertEqual(transform_data("map_column", rows, {"field": "名"}, {}), ["a", None, "c"])
        with self.assertRaises(FlowProtocolError):
            transform_data("map_column", rows, {}, {})

    def test_02_filter_rows_chinese_bare_field_and_expr(self):
        rows = [
            {"金额": 30, "城市": "北京"},
            {"金额": 50, "城市": "上海"},
            {"金额": 80, "城市": "上海"},
            {"城市": "广州"},  # 缺金额列的行直接不匹配裸列条件
        ]
        r1 = transform_data("filter_rows", rows, {"where": {"field": "金额", "op": ">=", "value": 50}}, {})
        self.assertEqual([r["城市"] for r in r1], ["上海", "上海"])
        # expr 中引用 item.金额，用所有行均含该列的数据验证表达式模式
        rows_all_have = [r for r in rows if "金额" in r]
        r2 = transform_data("filter_rows", rows_all_have, {"where": {"expr": "item.金额 >= 50"}}, {})
        self.assertEqual([r["金额"] for r in r2], [50, 80])
        r3 = transform_data("filter_rows", rows_all_have, {"where": "item.金额 > params.threshold"}, {"params": {"threshold": 50}})
        self.assertEqual([r["金额"] for r in r3], [80])
        r4 = transform_data("filter_rows", rows, {"where": {"field": "item.城市", "op": "eq", "value": "北京"}}, {})
        self.assertEqual(len(r4), 1)
        # 简写 column/op/value
        r5 = transform_data("filter_rows", rows, {"column": "金额", "op": "lt", "value": 60}, {})
        self.assertEqual([r["金额"] for r in r5], [30, 50])
        # 修改返回行不污染原数据
        r1[0]["金额"] = 0
        self.assertEqual(rows[1]["金额"], 50)
        with self.assertRaises(FlowProtocolError):
            transform_data("filter_rows", rows, {}, {})

    def test_03_sort_rows_desc_stable_none_safe(self):
        rows = [{"k": 3, "tag": "a"}, {"k": 1, "tag": "b"}, {"k": 2, "tag": "c"}, {"k": None, "tag": "d"}]
        asc = transform_data("sort_rows", rows, {"column": "k"}, {})
        self.assertEqual([r["k"] for r in asc[:3]], [1, 2, 3])
        self.assertIsNone(asc[-1]["k"])
        desc = transform_data("sort_rows", rows, {"column": "k", "descending": True}, {})
        non_none = [r["k"] for r in desc if r["k"] is not None]
        self.assertEqual(non_none, [3, 2, 1])
        desc2 = transform_data("sort_rows", [{"k": 1}, {"k": 3}, {"k": 2}], {"field": "k", "order": "DESC"}, {})
        self.assertEqual([r["k"] for r in desc2], [3, 2, 1])
        # 稳定性：相同 key 保持原始先后顺序
        eq_rows = [{"k": 2, "seq": 1}, {"k": 1, "seq": 2}, {"k": 2, "seq": 3}]
        st = transform_data("sort_rows", eq_rows, {"column": "k"}, {})
        self.assertEqual([r["seq"] for r in st], [2, 1, 3])
        # 原列表不被原地排序修改
        self.assertEqual(rows[0]["k"], 3)

    def test_04_dedupe(self):
        items = [{"a": 1, "b": 2}, {"b": 2, "a": 1}, {"a": 2, "b": 2}, {"a": 1, "b": 2}]
        out = transform_data("dedupe", items, {}, {})
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["a"], 1)
        by_col = [{"k": "x", "v": 1}, {"k": "x", "v": 2}, {"k": "y", "v": 3}]
        out2 = transform_data("dedupe", by_col, {"column": "k"}, {})
        self.assertEqual(out2, [{"k": "x", "v": 1}, {"k": "y", "v": 3}])

    def test_05_pick_fields(self):
        rows = [{"id": 1, "金额": 10, "备注": "x"}, {"id": 2, "金额": 20}]
        out = transform_data("pick_fields", rows, {"fields": ["金额", "id"]}, {})
        self.assertEqual(out, [{"金额": 10, "id": 1}, {"金额": 20, "id": 2}])
        self.assertEqual(list(out[0].keys()), ["金额", "id"])
        out2 = transform_data("pick_fields", rows, {"columns": ["id"]}, {})
        self.assertEqual(out2, [{"id": 1}, {"id": 2}])

    def test_06_merge_tables_union_columns(self):
        t1 = {"columns": ["id", "金额"], "rows": [{"id": 1, "金额": 100}]}
        t2 = [{"id": 2, "城市": "上海"}, {"id": 3, "金额": 80, "城市": "北京"}]
        merged = transform_data("merge_tables", [t1, t2], {}, {})
        self.assertEqual(merged["columns"], ["id", "金额", "城市"])
        self.assertEqual(len(merged["rows"]), 3)
        self.assertEqual(merged["rows"][0], {"id": 1, "金额": 100, "城市": None})
        self.assertEqual(merged["rows"][1], {"id": 2, "金额": None, "城市": "上海"})
        self.assertEqual(merged["rows"][2], {"id": 3, "金额": 80, "城市": "北京"})
        m2 = transform_data("merge_tables", None, {"tables": [t1, t1]}, {})
        self.assertEqual(m2["columns"], ["id", "金额"])
        self.assertEqual(len(m2["rows"]), 2)

    def test_07_to_text(self):
        self.assertEqual(transform_data("to_text", "原文", {}, {}), "原文")
        self.assertEqual(transform_data("to_text", ["a", "b", "c"], {}, {}), "a\nb\nc")
        self.assertEqual(transform_data("to_text", [1, 2], {"separator": ","}, {}), "1,2")
        self.assertEqual(transform_data("to_text", {"名": "张"}, {}, {}), json.dumps({"名": "张"}, ensure_ascii=False))
        self.assertEqual(transform_data("to_text", 42, {}, {}), "42")

    def test_08_to_json(self):
        s = transform_data("to_json", {"姓名": "张三", "n": [1, 2]}, {"indent": 2}, {})
        self.assertIn("张三", s)  # ensure_ascii=False
        self.assertIn("\n", s)
        self.assertEqual(json.loads(s), {"姓名": "张三", "n": [1, 2]})

    def test_09_template(self):
        inp = [{"金额": 5}]
        out_default = transform_data("template", inp, {}, {})
        self.assertEqual(out_default, inp)
        self.assertIsNot(out_default, inp)
        self.assertEqual(transform_data("template", "原文本", {}, {}), "原文本")
        s = transform_data("template", 25, {"template": "金额=${value}元"}, {})
        self.assertEqual(s, "金额=25元")
        typed = transform_data("template", [1, 2], {"template": "${it}"}, {})
        self.assertEqual(typed, [1, 2])
        self.assertEqual(transform_data("template", 5, {"template": "${value} + ${params.base}"}, {"params": {"base": 10}}), "5 + 10")

    def test_10_regex_extract(self):
        text = "订单A12金额30.5元；订单B34金额80元"
        all_g1 = transform_data("regex_extract", text, {"pattern": r"订单([A-Z]\d+)"}, {})
        self.assertEqual(all_g1, ["A12", "B34"])
        first_g1 = transform_data("regex_extract", text, {"pattern": r"金额(\d+\.\d+)", "first": True}, {})
        self.assertEqual(first_g1, "30.5")
        all_m = transform_data("regex_extract", "a1b22", {"pattern": r"\d+", "all": True}, {})
        self.assertEqual(all_m, ["1", "22"])
        all_flag_false = transform_data("regex_extract", "a1b22", {"pattern": r"\d+", "all": False}, {})
        self.assertEqual(all_flag_false, "1")
        no_first = transform_data("regex_extract", "abc", {"pattern": r"\d+", "first": True}, {})
        self.assertEqual(no_first, "")
        no_all = transform_data("regex_extract", "abc", {"pattern": r"\d+"}, {})
        self.assertEqual(no_all, [])
        bounded = transform_data("regex_extract", "x" * 20_000, {"pattern": "x"}, {})
        self.assertEqual(len(bounded), 10_000)
        with self.assertRaises(FlowProtocolError):
            transform_data("regex_extract", "x", {}, {})

    def test_11_slice(self):
        seq = [0, 1, 2, 3, 4, 5]
        self.assertEqual(transform_data("slice", seq, {"start": 1, "end": 4}, {}), [1, 2, 3])
        self.assertEqual(transform_data("slice", seq, {"start": 2}, {}), [2, 3, 4, 5])
        self.assertEqual(transform_data("slice", seq, {"start": -2}, {}), [4, 5])
        self.assertEqual(transform_data("slice", seq, {"start": 0, "end": 5, "step": 2}, {}), [0, 2, 4])
        self.assertEqual(transform_data("slice", seq, {"start": 0, "end": 0}, {}), [])
        self.assertEqual(transform_data("slice", "abcdef", {"start": 1, "end": 3}, {}), "bc")
        self.assertEqual(transform_data("slice", None, {}, {}), [])

    def test_12_math_op(self):
        self.assertEqual(transform_data("math_op", "10", {"op": "add", "value": "2.5"}, {}), 12.5)
        self.assertEqual(transform_data("math_op", 7, {"op": "sub", "value": 2}, {}), 5)
        self.assertEqual(transform_data("math_op", 6, {"op": "mul", "value": 7}, {}), 42)
        self.assertEqual(transform_data("math_op", 7, {"op": "div", "value": 2}, {}), 3.5)
        self.assertEqual(transform_data("math_op", 7, {"op": "mod", "b": 3}, {}), 1)
        self.assertEqual(transform_data("math_op", 5, {"op": "add", "value": "${params.b}"}, {"params": {"b": 4}}), 9)
        with self.assertRaises(ExpressionError):
            transform_data("math_op", 10, {"op": "div", "value": 0}, {})
        with self.assertRaises(ExpressionError):
            transform_data("math_op", 10, {"op": "mod", "value": 0}, {})
        with self.assertRaises(ExpressionError):
            transform_data("math_op", "abc", {"op": "add", "value": 1}, {})

    def test_13_length(self):
        self.assertEqual(transform_data("length", [1, 2, 3], {}, {}), 3)
        self.assertEqual(transform_data("length", "中文字符", {}, {}), 4)
        self.assertEqual(transform_data("length", {"a": 1}, {}, {}), 1)
        self.assertEqual(transform_data("length", None, {}, {}), 0)
        self.assertEqual(transform_data("length", 123, {}, {}), 0)

    def test_14_flatten_and_unknown_op(self):
        self.assertEqual(transform_data("flatten", [[1, 2], [3], 4, []], {}, {}), [1, 2, 3, 4])
        self.assertEqual(transform_data("flatten", [], {}, {}), [])
        with self.assertRaises(FlowProtocolError):
            transform_data("not_an_op", [], {}, {})

    def test_select_columns_table_dict_projection_and_order(self):
        tbl = {"columns": ["名称", "价格", "销量", "库存"], "rows": [["甲", 9, 3, 50], ["乙", 19, 8, 12]]}
        out = transform_data("select_columns", tbl, {"fields": ["销量", "名称"]}, {})
        self.assertEqual(out["columns"], ["销量", "名称"])
        self.assertEqual(out["rows"], [[3, "甲"], [8, "乙"]])
        # Reversed order must actually reorder both headers and every row's cells.
        out_rev = transform_data("select_columns", tbl, {"fields": ["库存", "价格", "名称"]}, {})
        self.assertEqual(out_rev["columns"], ["库存", "价格", "名称"])
        self.assertEqual(out_rev["rows"], [[50, 9, "甲"], [12, 19, "乙"]])

    def test_select_columns_string_field_lists_and_rows_forms(self):
        tbl = {"columns": ["名称", "价格", "销量"], "rows": [["甲", 9, 3]]}
        out = transform_data("select_columns", tbl, {"fields": "价格， 销量、名称"}, {})
        self.assertEqual(out, {"columns": ["价格", "销量", "名称"], "rows": [[9, 3, "甲"]]})
        out_dicts = transform_data("select_columns", [{"a": 1, "b": 2}], {"fields": ["b"]}, {})
        self.assertEqual(out_dicts, [{"b": 2}])
        out_2d = transform_data("select_columns", [[1, 2, 3]], {"fields": ["c", "a"], "source_columns": ["a", "b", "c"]}, {})
        self.assertEqual(out_2d, [[3, 1]])

    def test_select_columns_rejects_unknown_or_empty_fields_and_validates_in_flow(self):
        tbl = {"columns": ["名称", "价格"], "rows": [["甲", 9]]}
        with self.assertRaises(FlowProtocolError):
            transform_data("select_columns", tbl, {"fields": ["不存在的列"]}, {})
        with self.assertRaises(FlowProtocolError):
            transform_data("select_columns", tbl, {"fields": []}, {})
        with self.assertRaises(FlowProtocolError):
            transform_data("select_columns", tbl, {"fields": ["f%d" % i for i in range(70)]}, {})
        doc = _make_valid_flow()
        doc["steps"] = [{
            "id": "n1", "type": "transform", "op": "select_columns",
            "input": {"columns": ["名称", "价格"], "rows": [["甲", 9]]},
            "args": {"fields": "${params.fields}"}, "save_as": "proj", "enabled": True,
        }]
        doc["inputs_schema"] = {"type": "object", "properties": {"fields": {"type": "array"}}, "additionalProperties": False}
        fp.finalize_revision(doc)
        rep = fp.validate_flow(doc)
        self.assertTrue(rep["ok"], rep["errors"])
        self.assertTrue(rep["runnable"], rep["blocking_issues"])


# ---------------------------------------------------------------------------
# iter_nodes / find_node / validate_flow
# ---------------------------------------------------------------------------

class TestIterationAndValidation(unittest.TestCase):
    def test_iter_nodes_and_find_node(self):
        flow = _make_valid_flow()
        triples = list(iter_nodes(flow))
        ids_in_order = [n["id"] for n, _, _, _ in triples]
        self.assertEqual(ids_in_order, ["n_read", "n_seq", "n_cond", "n_set", "n_set_zero", "n_loop", "n_trans", "n_sub"])
        by_id = {n["id"]: (p, pl, idx) for n, p, pl, idx in triples}
        self.assertEqual(by_id["n_cond"][0], "steps[1].children[0]")
        self.assertEqual(by_id["n_set"][0], "steps[1].children[0].then[0]")
        self.assertEqual(by_id["n_set_zero"][0], "steps[1].children[0].else[0]")
        self.assertEqual(by_id["n_trans"][0], "steps[2].body[0]")
        parent_list, idx = by_id["n_set"][1], by_id["n_set"][2]
        self.assertEqual(parent_list[idx]["id"], "n_set")

        # 原始列表输入产生相同路径
        raw_paths = [p for _, p, _, _ in iter_nodes(flow["steps"])]
        self.assertEqual(raw_paths, [p for _, p, _, _ in triples])

        found, plist, i, path = find_node(flow, "n_trans")
        self.assertIsNotNone(found)
        self.assertEqual(found["id"], "n_trans")
        self.assertIs(plist[i], found)
        self.assertEqual(path, "steps[2].body[0]")
        self.assertEqual(find_node(flow, "no_such_node_id"), (None, None, -1, ""))

    def test_iter_nodes_max_depth_guard(self):
        nested = {"type": "sequence", "id": "lvl1", "children": []}
        cur = nested
        for i in range(2, 40):
            ch = {"type": "sequence", "id": f"lvl{i}", "children": []}
            cur["children"].append(ch)
            cur = ch
        limited = list(iter_nodes([nested], max_depth=3))
        self.assertEqual(len(limited), 3)
        all_limited = list(iter_nodes([nested]))  # 默认上限，不抛 RecursionError
        self.assertEqual(len(all_limited), MAX_DEPTH)

    def test_validate_flow_valid_all_node_types_and_pure(self):
        flow = _make_valid_flow()
        snapshot = copy.deepcopy(flow)
        res1 = validate_flow(flow)
        res2 = validate_flow(flow)
        self.assertEqual(flow, snapshot)  # 纯函数，不修改入参
        self.assertEqual(res1, res2)  # 确定性输出
        self.assertEqual(res1["errors"], [])
        self.assertEqual(res1["warnings"], [])
        self.assertEqual(res1["blocking_issues"], [])
        self.assertIs(res1["ok"], True)
        self.assertIs(res1["runnable"], True)
        self.assertIs(res1["revision_valid"], True)
        self.assertEqual(res1["revision"], flow["revision"])
        self.assertEqual(res1["node_count"], len(list(iter_nodes(flow))))

    def test_validate_flow_structural_errors(self):
        def broken(mutate):
            d = _make_valid_flow()
            mutate(d)
            return validate_flow(d)

        self.assertIs(validate_flow("not a dict")["ok"], False)
        r = broken(lambda d: d["steps"].clear())
        self.assertIn("流程没有任何步骤", r["errors"])
        self.assertIs(r["runnable"], False)

        self.assertIs(broken(lambda d: d.__setitem__("format", "bad"))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("format_version", True))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("schema_version", "ds-flow/2.0"))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("flow_id", "BAD ID"))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("version", 0))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("version", True))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("title", "   "))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("title", "x" * 81))["ok"], False)
        self.assertIs(broken(lambda d: d.__setitem__("title", 123))["ok"], False)

        r = broken(lambda d: d["inputs_schema"]["required"].append("no_prop"))
        self.assertTrue(any("no_prop" in e for e in r["errors"]))
        r = broken(lambda d: d["inputs_schema"]["properties"].__setitem__("bad_t", {"type": "unknown_type"}))
        self.assertIs(r["ok"], False)
        r = broken(lambda d: d.__setitem__("outputs", [{"name": "o1"}]))
        self.assertIs(r["ok"], False)

        # 重复 id / 非法 id / 非 dict 节点 / enabled / timeout
        r = broken(lambda d: d["steps"].append(_step("n_read")))
        self.assertTrue(any("重复" in e and "n_read" in e for e in r["errors"]))
        self.assertIs(broken(lambda d: d["steps"][0].__setitem__("id", "bad-id!"))["ok"], False)
        self.assertIs(broken(lambda d: d["steps"].append("not_dict"))["ok"], False)
        self.assertIs(broken(lambda d: d["steps"][0].__setitem__("enabled", "yes"))["ok"], False)
        self.assertIs(broken(lambda d: d["steps"][0].__setitem__("timeout_sec", 0.01))["ok"], False)
        self.assertIs(broken(lambda d: d["steps"][0].__setitem__("timeout_sec", 901))["ok"], False)

        # enabled=False 只加 warning，不禁用副作用回放约束以外的正常运行
        d = _make_valid_flow()
        d["steps"][0]["enabled"] = False
        finalize_revision(d)
        rw = validate_flow(d)
        self.assertIs(rw["ok"], True)
        self.assertIs(rw["runnable"], True)
        self.assertTrue(any("已被用户禁用" in w and "n_read" in w for w in rw["warnings"]))

        # UI 操作缺少定位信息只告警不报错
        d2 = _make_valid_flow()
        d2["steps"].append(_step("ui_act", tool="uia_click", args={}))
        finalize_revision(d2)
        rw2 = validate_flow(d2)
        self.assertIs(rw2["ok"], True)
        self.assertTrue(rw2["warnings"])
        d2["steps"][-1]["args"]["selector"] = "#btn-ok"
        rw3 = validate_flow(d2)
        self.assertFalse(any("未提供 locator" in w for w in rw3["warnings"]))

    def test_validate_flow_duplicate_and_overdepth(self):
        # 超深嵌套（超过 MAX_DEPTH 但低于 Python 递归限制）与极端深嵌套都不触发 RecursionError
        def deep_chain(levels):
            root = {"type": "sequence", "id": "seq_0", "children": []}
            cur = root
            for i in range(1, levels):
                ch = {"type": "sequence", "id": f"seq_{i}", "children": []}
                cur["children"].append(ch)
                cur = ch
            cur["children"].append(_step("leaf_step"))
            return root

        d1 = _make_valid_flow()
        d1["steps"] = [deep_chain(MAX_DEPTH + 3)]
        res1 = validate_flow(d1)
        self.assertIs(res1["ok"], False)
        self.assertIs(res1["runnable"], False)
        self.assertTrue(any("MAX_DEPTH" in e for e in res1["errors"]))

        d2 = _make_valid_flow()
        d2["steps"] = [deep_chain(1500)]
        res2 = validate_flow(d2)  # 显式栈保护，无 RecursionError
        self.assertIs(res2["runnable"], False)
        self.assertTrue(any("MAX_DEPTH" in e for e in res2["errors"]))

        # 节点数上限检查
        d3 = _make_valid_flow()
        d3["steps"] = [_step(f"s_{i}") for i in range(MAX_NODES + 5)]
        res3 = validate_flow(d3)
        self.assertTrue(any("MAX_NODES" in e for e in res3["errors"]))

    def test_validate_flow_loop_rules(self):
        def loop_flow(**kw):
            d = _make_valid_flow()
            base = {"type": "loop", "id": "lp", "mode": "while", "max_iterations": 10, "condition": "params.n < 3", "body": [_step("in_lp")]}
            base.update(kw)
            # 去掉旧的 id=lp 不存在的冲突；保留原步骤使 id 不冲突
            d["steps"].append(base)
            return validate_flow(d)

        self.assertIs(loop_flow()["ok"], True)
        self.assertIs(loop_flow(max_iterations=None)["ok"], False)
        d_miss = _make_valid_flow()
        d_miss["steps"].append({"type": "loop", "id": "lp2", "mode": "while", "condition": "True"})
        self.assertTrue(any("max_iterations" in e for e in validate_flow(d_miss)["errors"]))
        for bad_mi in (1001, 0, -1, True, "10", 2.5):
            r = loop_flow(max_iterations=bad_mi)
            self.assertIs(r["ok"], False, f"max_iterations={bad_mi!r} 应拒绝")
            self.assertTrue(any("max_iterations" in e for e in r["errors"]))
        self.assertIs(loop_flow(max_iterations=1000)["ok"], True)
        self.assertIs(loop_flow(condition="params.n < ${")["ok"], False)
        self.assertIs(loop_flow(condition="params.n < 3", item_var="params")["ok"], False)
        self.assertIs(loop_flow(item_var="1bad")["ok"], False)
        self.assertIs(loop_flow(mode="for_each", source="${params.rows}")["ok"], True)
        d_fe = _make_valid_flow()
        d_fe["steps"].append({"type": "loop", "id": "fe1", "mode": "for_each", "max_iterations": 10})
        self.assertTrue(any("source" in e for e in validate_flow(d_fe)["errors"]))
        d_rep = _make_valid_flow()
        d_rep["steps"].append({"type": "loop", "id": "rp1", "mode": "repeat", "max_iterations": 10})
        self.assertTrue(any("count" in e for e in validate_flow(d_rep)["errors"]))
        d_w = _make_valid_flow()
        d_w["steps"].append({"type": "loop", "id": "w1", "mode": "while", "max_iterations": 10})
        self.assertTrue(any("condition" in e for e in validate_flow(d_w)["errors"]))

    def test_validate_flow_unknown_type_on_error_branch_and_set_transform(self):
        d = _make_valid_flow()
        d["steps"].append({"type": "unknown_magic", "id": "u1"})
        self.assertIs(validate_flow(d)["ok"], False)

        # on_error.continue 用在关键副作用步 -> 结构错误
        d2 = _make_valid_flow()
        d2["steps"][0].update({"side_effect": True, "critical": True, "on_error": {"action": "continue"}})
        r2 = validate_flow(d2)
        self.assertIs(r2["ok"], False)
        self.assertTrue(any("关键副作用步骤失败后不允许静默继续" in e for e in r2["errors"]))

        # 普通非关键读步骤 on_error.continue 允许
        d3 = _make_valid_flow()
        d3["steps"][0].update({"side_effect": False, "on_error": {"action": "continue", "max_attempts": 2, "backoff_sec": 1}})
        self.assertIs(validate_flow(d3)["ok"], True)

        # on_error 参数边界与 bool 拒绝
        for bad_oe in (
            {"action": "explode"},
            {"action": "retry", "max_attempts": True},
            {"action": "retry", "max_attempts": 0},
            {"action": "retry", "max_attempts": 6},
            {"action": "retry", "backoff_sec": -1},
            {"action": "retry", "backoff_sec": 31},
            "abort",
        ):
            dd = _make_valid_flow()
            dd["steps"][0]["on_error"] = bad_oe
            self.assertIs(validate_flow(dd)["ok"], False, f"on_error={bad_oe!r} 应被拒绝")

        # branch 指向不存在节点报错；指向真实后置节点成功
        d4 = _make_valid_flow()
        d4["steps"][0]["on_error"] = {"action": "branch", "branch_node_id": "ghost_node"}
        self.assertTrue(any("ghost_node" in e for e in validate_flow(d4)["errors"]))
        d4["steps"][0]["on_error"]["branch_node_id"] = "n_sub"
        self.assertIs(validate_flow(d4)["ok"], True)

        # set_var / transform / timeout / 自引用 subflow / 超深 subflow 静态嵌套
        dd = _make_valid_flow()
        dd["steps"].append({"type": "set_var", "id": "sv_bad", "var": "steps", "value": 1})
        self.assertIs(validate_flow(dd)["ok"], False)
        dd2 = _make_valid_flow()
        dd2["steps"].append({"type": "transform", "id": "tr_bad", "op": "bad_op", "save_as": "params"})
        r_tr = validate_flow(dd2)
        self.assertIs(r_tr["ok"], False)
        self.assertEqual(len(r_tr["errors"]), 2)

        dd3 = _make_valid_flow()
        dd3["steps"].append({"type": "subflow", "id": "sub_self", "flow_id": dd3["flow_id"]})
        r_self = validate_flow(dd3)
        self.assertTrue(any("禁止子流程直接调用自身形成无限递归" in e for e in r_self["errors"]))
        for extra_sub in (
            {"flow_id": "not-a-flow-id"},
            {"flow_id": "flow_okchild", "version": 0},
            {"flow_id": "flow_okchild", "version": True},
            {"flow_id": "flow_okchild", "params": "not_dict"},
        ):
            dx = _make_valid_flow()
            node = {"type": "subflow", "id": "sub_bad"}
            node.update(extra_sub)
            dx["steps"].append(node)
            self.assertIs(validate_flow(dx)["ok"], False, extra_sub)

        # 静态嵌套 subflow 深度超过 MAX_SUBFLOW_DEPTH
        nest = {"type": "subflow", "id": "sub_0", "flow_id": "flow_sub000"}
        cur = nest
        for i in range(1, MAX_SUBFLOW_DEPTH + 2):
            ch = {"type": "subflow", "id": f"sub_{i}", "flow_id": f"flow_sub{i:03d}", "children": []}
            cur["children"] = [ch]
            cur = ch
        dn = _make_valid_flow()
        dn["steps"] = [nest]
        rn = validate_flow(dn)
        self.assertTrue(any("MAX_SUBFLOW_DEPTH" in e for e in rn["errors"]))

    def test_validate_flow_registry_tools_and_expressions(self):
        specs = [
            FakeSpec("excel_read", risk_level="read", parameters={
                "type": "object", "properties": {"path": {"type": "string"}},
                "required": ["path"], "additionalProperties": False,
            }),
            FakeSpec("uia_click", risk_level="high", replayable=True, recordable=True),
        ]
        reg = FakeRegistry(specs)

        # 流程中唯一的 step 工具是 excel_read，registry 里已注册 excel_read -> ok=True
        d = _make_valid_flow()
        r_unreg = validate_flow(d, registry=reg)
        self.assertIs(r_unreg["ok"], True, r_unreg["errors"])
        # 追加一个未注册工具步骤 -> 报未注册工具错误
        d_unreg2 = _make_valid_flow()
        d_unreg2["steps"].append(_step("n_ghost", tool="ghost_tool_xyz"))
        r_unreg2 = validate_flow(d_unreg2, registry=reg)
        self.assertIs(r_unreg2["ok"], False)
        self.assertTrue(any("未注册工具" in e and "ghost_tool_xyz" in e for e in r_unreg2["errors"]))

        # 注册工具 + args 带 spec schema 外的 extra 字段：交由引擎校验，validate_flow 不报结构错
        d_ok = _make_valid_flow()
        d_ok["steps"][0]["args"]["extra_unknown_field"] = "allowed_here"
        r_ok = validate_flow(d_ok, registry=reg)
        self.assertIs(r_ok["ok"], True, r_ok["errors"])
        self.assertIs(r_ok["runnable"], True)

        # 但 args 模板中的表达式语法错误必须被抓出，且消息含节点 id
        d_bad = _make_valid_flow()
        d_bad["steps"][0]["args"]["path"] = "${params.x + }"
        r_bad = validate_flow(d_bad, registry=reg)
        self.assertIs(r_bad["ok"], False)
        self.assertIs(r_bad["runnable"], False)
        self.assertTrue(any("n_read" in e for e in r_bad["errors"]))

        # 静态白名单拦截危险调用（绝不执行）
        d_evil = _make_valid_flow()
        d_evil["steps"][0]["args"]["cmd"] = "${__import__('os')}"
        r_evil = validate_flow(d_evil, registry=reg)
        self.assertIs(r_evil["ok"], False)
        self.assertTrue(any("n_read" in e for e in r_evil["errors"]))

        # 其他位置表达式静态检查：condition.when / loop.condition / success_conditions / set_var / transform / outputs
        cases = []
        d1 = _make_valid_flow()
        d1["steps"][1]["children"][0]["when"] = "${params.x >}"
        cases.append((d1, "n_cond"))
        d2 = _make_valid_flow()
        d2["steps"][2]["condition"] = None  # for_each 无 condition；改 loop 加 while condition 字符串坏语法
        d2["steps"][2]["mode"] = "while"
        d2["steps"][2]["condition"] = "lambda: 1"
        cases.append((d2, "n_loop"))
        d3 = _make_valid_flow()
        d3["steps"][0]["success_conditions"] = ["params.x >", {"expr": "obj.foo()"}]
        cases.append((d3, "n_read"))
        d4 = _make_valid_flow()
        d4["outputs"].append({"name": "bad_out", "from": "${steps.n_read.data["})
        cases.append((d4, "bad_out"))
        for flow_bad, expect_key in cases:
            rb = validate_flow(flow_bad)
            self.assertIs(rb["ok"], False)
            self.assertTrue(any(expect_key in e for e in rb["errors"]), (expect_key, rb["errors"]))

        # condition.when 合法表达式、outputs.from 裸路径均通过
        self.assertIs(validate_flow(_make_valid_flow(), registry=reg)["ok"], True)


class TestReplayabilityInvariant(unittest.TestCase):
    def test_non_replayable_side_effect_kept_and_blocks_even_disabled(self):
        for enabled in (True, False):
            d = _make_valid_flow()
            side_node = _step(
                "n_pay", tool="browser_pay",
                args={"selector": "#pay-btn"},
                side_effect=True, replayable=False, critical=True, enabled=enabled,
            )
            d["steps"].insert(0, side_node)
            before_ids = [n["id"] for n in d["steps"]]
            res = validate_flow(d)
            self.assertIs(res["ok"], True)  # 非结构语法错误，而是阻塞问题
            self.assertIs(res["runnable"], False)
            self.assertTrue(res["blocking_issues"])
            self.assertTrue(any("不支持自动回放" in b and "禁止跳过" in b for b in res["blocking_issues"]))
            # 步骤绝不被删除，仍在原位置
            self.assertIs(d["steps"][0], side_node)
            self.assertEqual([n["id"] for n in d["steps"]], before_ids)
            self.assertIn("n_pay", [n["id"] for n in d["steps"]])

    def test_recordable_false_and_spec_defaults(self):
        # recordable=False 同样阻塞
        d = _make_valid_flow()
        d["steps"][0].update({"side_effect": True, "recordable": False, "replayable": True})
        res = validate_flow(d)
        self.assertIs(res["runnable"], False)
        self.assertTrue(res["blocking_issues"])

        # spec 元数据推导：replayable=False 的副作用工具阻塞；read 工具 side_effect=False 不阻塞
        reg_bad = FakeRegistry([FakeSpec("sys_op", risk_level="high", replayable=False, recordable=True)])
        d2 = _make_valid_flow()
        d2["steps"] = [_step("s_sys", tool="sys_op")]
        self.assertIs(validate_flow(d2, registry=reg_bad)["runnable"], False)

        reg_read = FakeRegistry([FakeSpec("file_read", risk_level="read", replayable=True, recordable=True)])
        d3 = _make_valid_flow()
        d3["steps"] = [_step("s_read", tool="file_read")]
        r3 = validate_flow(d3, registry=reg_read)
        self.assertEqual(r3["blocking_issues"], [])
        self.assertIs(r3["runnable"], True)

        # 用户显式指定 replayable=True 覆盖 spec 默认 False
        d4 = _make_valid_flow()
        d4["steps"] = [_step("s_sys2", tool="sys_op", side_effect=False, replayable=True)]
        self.assertIs(validate_flow(d4, registry=reg_bad)["runnable"], True)


# ---------------------------------------------------------------------------
# revision / validate_params / list_input_params / version / diff
# ---------------------------------------------------------------------------

class TestRevisionParamsAndDiff(unittest.TestCase):
    def test_compute_revision_and_revision_valid(self):
        doc = finalize_revision(_make_valid_flow())
        base_rev = compute_revision(doc)
        self.assertEqual(len(base_rev), 64)

        for k in REVISION_EXCLUDE_KEYS:
            if k == "revision":
                continue
            d2 = copy.deepcopy(doc)
            d2[k] = ["改变后的值", 123] if k in ("tags", "triggers") else ("不同字符串" if isinstance(doc.get(k), str) else (not doc.get(k)))
            self.assertEqual(compute_revision(d2), base_rev, f"修改排除键 {k} 不应改变 revision")
            self.assertIs(validate_flow(d2)["revision_valid"], True)

        # 改 revision 字段本身不改变 compute_revision，但 revision_valid 检测出篡改
        d_rev = copy.deepcopy(doc)
        d_rev["revision"] = "0" * 64
        self.assertEqual(compute_revision(d_rev), base_rev)
        self.assertIs(validate_flow(d_rev)["revision_valid"], False)

        # 改 steps 改变 revision 并触发篡改检测
        d3 = copy.deepcopy(doc)
        d3["steps"][0]["args"]["path"] = "${params.other_path}"
        self.assertNotEqual(compute_revision(d3), base_rev)
        self.assertIs(validate_flow(d3)["revision_valid"], False)
        finalize_revision(d3)
        self.assertIs(validate_flow(d3)["revision_valid"], True)

        # 仅顶层排除键生效：嵌套在节点内的同名键参与哈希
        d4 = copy.deepcopy(doc)
        d4["steps"][0]["title"] = "节点内部标题"
        self.assertNotEqual(compute_revision(d4), base_rev)

    def test_validate_params_defaults_unknown_types(self):
        sch = {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "default": 3, "title": "次数"},
                "ratio": {"type": "number"},
                "name": {"type": "string", "default": "默认名"},
            },
            "required": ["ratio"],
            "additionalProperties": False,
        }
        r = validate_params(sch, {"ratio": 1.5})
        self.assertIs(r["ok"], True)
        self.assertEqual(r["values"], {"count": 3, "ratio": 1.5, "name": "默认名"})
        # 深拷贝默认值
        sch_list = {"type": "object", "properties": {"arr": {"type": "array", "default": [1, 2]}}}
        r_arr = validate_params(sch_list, {})
        r_arr["values"]["arr"].append(99)
        self.assertEqual(sch_list["properties"]["arr"]["default"], [1, 2])

        # 未知参数一律拒绝
        r_unk = validate_params(sch, {"ratio": 2, "extra_key": "x"})
        self.assertIs(r_unk["ok"], False)
        self.assertTrue(any("未知参数" in e and "extra_key" in e for e in r_unk["errors"]))
        self.assertNotIn("extra_key", r_unk["values"])

        # 缺必填
        r_miss = validate_params(sch, {})
        self.assertIs(r_miss["ok"], False)
        self.assertIn("ratio", r_miss["missing"])
        self.assertTrue(any("缺少必填参数" in e for e in r_miss["errors"]))

        # bool 冒充 int / number 拒绝
        for k in ("count", "ratio"):
            rb = validate_params(sch, {"ratio": 1.0, k: True})
            self.assertIs(rb["ok"], False)
            self.assertNotIn(k, rb["values"])
        # 参数非 dict 报错
        self.assertIs(validate_params(sch, "bad")["ok"], False)
        # params=None 使用默认值，但 required 仍缺失
        self.assertIs(validate_params(sch, None)["ok"], False)

    def test_validate_params_sensitive_rules(self):
        sch = {
            "type": "object",
            "properties": {
                "api_token": {"type": "string", "sensitive": True, "title": "令牌", "default": "leaked_default", "pattern": "^\\d+$"},
                "normal": {"type": "string"},
            },
            "required": [],
        }
        # 即使不在 required 且 schema 有 default，sensitive 运行时必填
        r1 = validate_params(sch, {})
        self.assertIs(r1["ok"], False)
        self.assertIn("api_token", r1["missing"])
        self.assertNotIn("api_token", r1["values"])
        joined_err = " ".join(r1["errors"])
        self.assertIn("不保存默认值", joined_err)
        self.assertIn("敏感参数需运行时填写", joined_err)

        # 空字符串也视为未提供
        self.assertIs(validate_params(sch, {"api_token": ""})["ok"], False)
        # partial=True 跳过敏感必填
        rp = validate_params(sch, {}, partial=True)
        self.assertIs(rp["ok"], True)
        self.assertEqual(rp["missing"], [])
        # partial=True 已给值仍校验类型（不匹配 pattern 拒绝且不泄露原值）
        secret_bad = "TOP_SECRET_SHOULD_NOT_LEAK"
        r_leak = validate_params(sch, {"api_token": secret_bad}, partial=True)
        self.assertIs(r_leak["ok"], False)
        self.assertNotIn(secret_bad, json.dumps(r_leak, ensure_ascii=False))
        # 合法敏感值通过
        r_ok = validate_params(sch, {"api_token": "123456"})
        self.assertIs(r_ok["ok"], True)
        self.assertEqual(r_ok["values"]["api_token"], "123456")

    def test_validate_params_partial_semantics(self):
        sch = {
            "type": "object",
            "properties": {
                "a": {"type": "integer"},
                "b": {"type": "string"},
            },
            "required": ["a", "b"],
        }
        r = validate_params(sch, {"a": 5}, partial=True)
        self.assertIs(r["ok"], True)
        self.assertEqual(r["values"], {"a": 5})
        r_bad = validate_params(sch, {"a": "not_int"}, partial=True)
        self.assertIs(r_bad["ok"], False)

    def test_list_input_params_order_labels_and_sensitive_default(self):
        flow = {
            "inputs_schema": {
                "type": "object",
                "required": ["token"],
                "properties": {
                    "token": {"type": "string", "sensitive": True, "title": "令牌", "default": "hidden", "description": "API 令牌"},
                    "enabled": {"type": "boolean"},
                    "num": {"type": "integer", "default": 5},
                    "tags": {"type": "array"},
                    "objs": {"type": "array", "items": {"type": "object"}},
                    "raw": {"type": "array", "items": {"type": "string"}},
                },
            },
            "param_ui": {
                "token": {"label": "访问令牌", "ui": "password_text", "help": "运行时输入"},
                "num": {"label": "数值参数"},
            },
        }
        lst = list_input_params(flow)
        self.assertEqual([p["name"] for p in lst], ["token", "enabled", "num", "tags", "objs", "raw"])
        tok = lst[0]
        self.assertEqual(tok["label"], "访问令牌")
        self.assertEqual(tok["ui"], "password_text")
        self.assertEqual(tok["help"], "运行时输入")
        self.assertIs(tok["sensitive"], True)
        self.assertIsNone(tok["default"])
        self.assertIs(tok["has_default"], False)
        self.assertIs(tok["required"], True)

        self.assertEqual(lst[1]["ui"], "checkbox")
        self.assertEqual(lst[2]["ui"], "number")
        self.assertIs(lst[2]["has_default"], True)
        self.assertEqual(lst[2]["default"], 5)
        self.assertEqual(lst[3]["ui"], "tags")
        self.assertEqual(lst[4]["ui"], "json")
        self.assertEqual(lst[5]["ui"], "tags")
        self.assertEqual(lst[1]["label"], "enabled")
        self.assertEqual(lst[1]["help"], "")

    def test_multi_version_chain_and_store_meta_overlay(self):
        v1 = finalize_revision(_make_valid_flow())
        v2 = make_next_version(v1, change_note="第二版", source="edit")
        v2["steps"].append(_step("n_v2", tool="excel_read"))
        finalize_revision(v2)
        v3 = make_next_version(v2, change_note="第三版", source="ai_edit")
        self.assertEqual((v1["version"], v2["version"], v3["version"]), (1, 2, 3))
        self.assertEqual(v2["parent_revision"], v1["revision"])
        self.assertEqual(v3["parent_revision"], v2["revision"])
        self.assertEqual(v3["parent_revision"], compute_revision(v2))

        # 模拟 store.get() 叠加可变元信息：compute_revision 不变、revision_valid 仍为 True
        overlaid = copy.deepcopy(v3)
        overlaid.update({
            "title": "用户重命名", "favorite": True, "category": "收藏夹",
            "tags": ["重要"], "triggers": ["开始汇总"], "description": "新描述",
            "archived": True, "runnable": False,
        })
        self.assertEqual(compute_revision(overlaid), v3["revision"])
        self.assertIs(validate_flow(overlaid)["revision_valid"], True)
        # 但修改 runnable 不会使 runnable=True（因为哈希不含 runnable，validate_flow 重算 runnable）
        self.assertIs(validate_flow(overlaid)["runnable"], True)

    def test_make_next_version_and_flow_diff(self):
        old = _make_valid_flow()
        old["inputs_schema"]["properties"]["pwd"] = {"type": "string", "sensitive": True, "default": "old_secret"}
        finalize_revision(old)

        new = make_next_version(old, change_note="调整筛选阈值并新增节点", source="ai_edit")
        self.assertEqual(new["version"], 2)
        self.assertEqual(new["parent_revision"], old["revision"])
        self.assertEqual(new["change_note"], "调整筛选阈值并新增节点")
        self.assertEqual(new["update_source"], "ai_edit")
        self.assertNotEqual(new["revision"], old["revision"])
        self.assertIs(validate_flow(new)["revision_valid"], True)
        # 深拷贝隔离
        new["steps"][0]["args"]["path"] = "MUTATED"
        self.assertNotEqual(old["steps"][0]["args"]["path"], "MUTATED")
        # change_note 截断到 200
        long_note = "字" * 250
        n_long = make_next_version(old, change_note=long_note)
        self.assertEqual(len(n_long["change_note"]), 200)
        self.assertEqual(make_next_version(old)["update_source"], "edit")

        # 构造差异
        new = make_next_version(old, change_note="v2")
        # 修改节点 args 与 name
        new["steps"][0]["args"]["path"] = "${params.new_path}"
        new["steps"][0]["args"]["added_arg"] = 123
        new["steps"][0]["name"] = "读取新表格"
        # 删除节点 n_sub（顶层最后一个 subflow）
        new["steps"] = [n for n in new["steps"] if n["id"] != "n_sub"]
        # 新增节点
        new["steps"].append(_step("n_extra", tool="excel_read", args={"path": "D:/x.xlsx"}))
        # 参数新增/删除/变更（type/default/required）
        new["inputs_schema"]["properties"]["brand_new"] = {"type": "string"}
        del new["inputs_schema"]["properties"]["min_amount"]
        new["inputs_schema"]["properties"]["count"]["type"] = "number"      # type 变更
        new["inputs_schema"]["properties"]["rows"]["default"] = [1, 2]        # default 变更
        new["inputs_schema"]["required"] = ["file_path", "rows"]              # rows required 变更
        new["inputs_schema"]["properties"]["pwd"]["default"] = "changed_secret"  # sensitive default 不应算变更
        new["title"] = "新标题"
        new["category"] = "新分类"
        new["triggers"] = ["说一句话运行"]

        diff = flow_diff(old, new)
        self.assertEqual(diff["from_version"], old["version"])
        self.assertEqual(diff["to_version"], new["version"])
        self.assertEqual([x["id"] for x in diff["added_nodes"]], ["n_extra"])
        self.assertEqual([x["id"] for x in diff["removed_nodes"]], ["n_sub"])
        added_entry = diff["added_nodes"][0]
        for k in ("id", "name", "type", "path"):
            self.assertIn(k, added_entry)

        changed_ids = [c["id"] for c in diff["changed_nodes"]]
        self.assertIn("n_read", changed_ids)
        self.assertNotIn("n_seq", changed_ids)
        c_read = next(c for c in diff["changed_nodes"] if c["id"] == "n_read")
        self.assertIn("args", c_read["fields"])
        self.assertIn("name", c_read["fields"])
        self.assertIn("path", c_read["arg_keys"])
        self.assertIn("added_arg", c_read["arg_keys"])
        self.assertNotIn("timeout_sec", c_read["arg_keys"])

        pc = diff["param_changes"]
        self.assertEqual(pc["added"], ["brand_new"])
        self.assertEqual(pc["removed"], ["min_amount"])
        self.assertIn("count", pc["changed"])
        self.assertIn("rows", pc["changed"])
        self.assertNotIn("pwd", pc["changed"])  # 敏感参数默认值变化被忽略

        self.assertEqual(diff["meta_changes"]["title"], [old["title"], "新标题"])
        self.assertEqual(diff["meta_changes"]["category"], [old["category"], "新分类"])
        self.assertEqual(diff["meta_changes"]["triggers"], [old["triggers"], ["说一句话运行"]])
        self.assertIsInstance(diff["summary"], str)
        self.assertIn("新增节点 1 个", diff["summary"])

        # 无变化时 meta_changes 为空、changed/added/removed 为空
        same_diff = flow_diff(old, copy.deepcopy(old))
        self.assertEqual(same_diff["meta_changes"], {})
        self.assertEqual(same_diff["added_nodes"], [])
        self.assertEqual(same_diff["removed_nodes"], [])
        self.assertEqual(same_diff["changed_nodes"], [])
        self.assertEqual(same_diff["param_changes"], {"added": [], "removed": [], "changed": []})


if __name__ == "__main__":
    unittest.main()
