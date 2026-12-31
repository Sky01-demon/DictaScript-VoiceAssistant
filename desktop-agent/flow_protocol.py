"""DictaScript 声明式自动化流程协议（ds-flow/1.0）纯逻辑模块。

本模块只定义和校验声明式流程文档（JSON/dict 结构）、版本哈希、流程差异、
表达式求值、条件判断与数据转换：

- 绝不读取、导入或执行流程目录中的任何 Python 代码；
- 绝不使用 Python 内建 ``eval()`` 或 ``exec()`` 求值表达式；
- 所有表达式仅通过 ``ast.parse(..., mode="eval")`` 生成语法树，先经
  ``_validate_ast`` 严格白名单静态检查，再由本模块自带的 AST 解释器遍历求值；
- 除 ``evaluate_condition`` 中显式的 ``file_exists`` / ``file_nonempty`` /
  ``dir_exists`` 运行时条件外，本模块不触碰文件系统、网络、子进程或外部账号。
"""
from __future__ import annotations

import ast
from collections.abc import Mapping
import copy
import datetime
import hashlib
import json
import math
import os
import re
import time
import uuid
from typing import Any, Iterator

try:
    from tool_registry import validate_json, SchemaError
except ImportError:  # pragma: no cover - direct file import fallback
    import sys as _sys
    _dir = os.path.dirname(os.path.abspath(__file__))
    if _dir not in _sys.path:
        _sys.path.insert(0, _dir)
    from tool_registry import validate_json, SchemaError


# ---------------------------------------------------------------------------
# 协议常量
# ---------------------------------------------------------------------------

FORMAT = "ds-flow"
FORMAT_VERSION = 1
SCHEMA_VERSION = "ds-flow/1.0"

MAX_NODES = 600
MAX_DEPTH = 16
MAX_SUBFLOW_DEPTH = 8

NODE_TYPES = (
    "step", "sequence", "condition", "loop", "set_var", "transform", "subflow",
)

TRANSFORM_OPS = (
    "map_column", "filter_rows", "sort_rows", "dedupe", "pick_fields", "merge_tables",
    "to_text", "to_json", "template", "regex_extract", "slice", "math_op", "length", "flatten",
    "select_columns",
)

REVISION_EXCLUDE_KEYS = (
    "revision", "runnable", "title", "description", "favorite", "category",
    "tags", "triggers", "archived",
)

SAFE_FUNCTIONS = tuple(sorted((
    "len", "str", "int", "float", "bool", "abs", "round", "min", "max", "sum",
    "exists", "empty", "contains", "startswith", "endswith",
    "lower", "upper", "trim", "join", "split", "replace",
    "basename", "dirname", "extname", "file_stem", "path_join", "concat",
    "json_dumps", "json_loads", "today", "now",
)))

MAX_EXPR_CHARS = 2000
MAX_STRING_LEN = 200_000
MAX_COLLECTION_LEN = 50_000
MAX_SLICE_ITEMS = 10_000
MAX_JSON_LOADS_CHARS = 100_000
MAX_INT_BITS = 16_384

_RESERVED_ROOT_NAMES = frozenset(("params", "vars", "steps", "item", "index", "result", "output", "env"))
_PARAM_RESERVED_NAMES = frozenset(("params", "vars", "steps", "env", "result", "output"))
_CHILD_KEYS = ("children", "then", "else", "body")
_FLOW_ID_RE = re.compile(r"^flow_[a-z0-9]{4,32}$")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9_]{1,40}$")
_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,30}$")
_FULL_TEMPLATE_RE = re.compile(r"^\$\{([^{}]+)\}$", re.S)
_TEMPLATE_RE = re.compile(r"\$\{([^{}]+)\}", re.S)
_JSON_SCHEMA_TYPES = frozenset(("object", "array", "string", "boolean", "integer", "number", "null"))
_MISSING = object()

# 明确的白名单 AST 节点类型；不在此集合中的节点一律拒绝。
_ALLOWED_AST_TYPES = frozenset({
    ast.Expression, ast.Constant, ast.Name, ast.Load, ast.Attribute, ast.Subscript, ast.Slice,
    ast.List, ast.Tuple, ast.Dict,
    ast.UnaryOp, ast.UAdd, ast.USub, ast.Not,
    ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.FloorDiv, ast.Pow,
    ast.BoolOp, ast.And, ast.Or,
    ast.Compare, ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
    ast.Call, ast.keyword,
})


class FlowProtocolError(ValueError):
    """流程协议错误（结构、参数或数据转换非法）。"""


class ExpressionError(FlowProtocolError):
    """表达式语法/静态白名单校验失败或运行时求值失败。"""


# ---------------------------------------------------------------------------
# 版本哈希与流程文档基础函数
# ---------------------------------------------------------------------------

def compute_revision(obj: dict) -> str:
    """计算流程程序部分的 canonical JSON SHA-256（仅排除顶层 REVISION_EXCLUDE_KEYS）。"""
    if not isinstance(obj, dict):
        raise FlowProtocolError("compute_revision 仅接受 dict")
    payload = {k: v for k, v in obj.items() if k not in REVISION_EXCLUDE_KEYS}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def finalize_revision(doc: dict) -> dict:
    """原地更新 doc['revision'] 并返回 doc。"""
    doc["revision"] = compute_revision(doc)
    return doc


def new_flow_doc(
    title: str,
    *,
    description: str = "",
    category: str = "未分类",
    flow_id: str | None = None,
) -> dict:
    """创建符合 ds-flow/1.0 结构的新流程文档（含初始 revision）。"""
    now_ts = time.time()
    doc = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "schema_version": SCHEMA_VERSION,
        "flow_id": flow_id or ("flow_" + uuid.uuid4().hex[:12]),
        "version": 1,
        "revision": None,
        "parent_revision": None,
        "change_note": "初始保存",
        "created_from": "session",
        "update_source": "create",
        "created_at": now_ts,
        "updated_at": now_ts,
        "title": title,
        "description": description,
        "category": category,
        "tags": [],
        "favorite": False,
        "triggers": [],
        "archived": False,
        "is_tool": False,
        "param_ui": {},
        "inputs_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "outputs": [],
        "output_checks": [],
        "variables": {},
        "data_dependencies": [],
        "steps": [],
        "blocking_issues": [],
        "runnable": False,
        "extraction_report": {},
        "healing_policy": {"local_enabled": True, "ai_enabled": False},
        "baseline_metrics": {},
    }
    return finalize_revision(doc)


# ---------------------------------------------------------------------------
# 节点遍历与查找
# ---------------------------------------------------------------------------

def iter_nodes(
    steps_or_flow: Any,
    max_depth: int = MAX_DEPTH,
) -> Iterator[tuple[dict, str, list, int]]:
    """确定性深度优先（先序）生成器，yield (node, path, parent_list, index)。

    递归进入 children / then / else / body 列表；根路径前缀为 steps。
    使用显式栈迭代，设深度保护上限，避免超深嵌套触发 RecursionError。
    """
    if isinstance(steps_or_flow, dict):
        root = steps_or_flow.get("steps") or []
    elif isinstance(steps_or_flow, list):
        root = steps_or_flow
    else:
        return
    if not isinstance(root, list):
        return
    try:
        requested = int(max_depth)
    except (TypeError, ValueError):
        requested = MAX_DEPTH
    eff_max = min(max(requested, 0), 200)

    stack: list[tuple[Any, str, list, int, int]] = []
    for i in range(len(root) - 1, -1, -1):
        stack.append((root[i], f"steps[{i}]", root, i, 1))
    while stack:
        node, path, parent_list, idx, depth = stack.pop()
        if not isinstance(node, dict):
            continue
        yield node, path, parent_list, idx
        if depth >= eff_max:
            continue
        for key in reversed(_CHILD_KEYS):
            child_list = node.get(key)
            if not isinstance(child_list, list) or not child_list:
                continue
            for j in range(len(child_list) - 1, -1, -1):
                stack.append((child_list[j], f"{path}.{key}[{j}]", child_list, j, depth + 1))


def find_node(flow: dict, node_id: str) -> tuple[Any, Any, int, str]:
    """按 id 查找第一个匹配节点，返回 (node_or_None, parent_list_or_None, index, path)。"""
    for node, path, parent_list, idx in iter_nodes(flow, max_depth=200):
        if node.get("id") == node_id:
            return node, parent_list, idx, path
    return None, None, -1, ""


# ---------------------------------------------------------------------------
# 安全表达式：解析、静态白名单校验、AST 解释器
# ---------------------------------------------------------------------------

def _strip_expr(expr: Any) -> str:
    if not isinstance(expr, str):
        raise ExpressionError("表达式必须是字符串")
    if len(expr) > MAX_EXPR_CHARS + 32:
        raise ExpressionError(f"表达式长度超过上限 {MAX_EXPR_CHARS} 字符")
    s = expr.strip()
    if s.startswith("${") and s.endswith("}"):
        s = s[2:-1].strip()
    if not s:
        raise ExpressionError("表达式不能为空")
    if len(s) > MAX_EXPR_CHARS:
        raise ExpressionError(f"表达式长度超过上限 {MAX_EXPR_CHARS} 字符")
    if s.count("(") > 200:
        raise ExpressionError("表达式括号嵌套过多")
    return s


def _parse_expr(expr: Any) -> ast.Expression:
    s = _strip_expr(expr)
    try:
        tree = ast.parse(s, mode="eval")
    except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError) as exc:
        raise ExpressionError(f"表达式语法错误: {str(exc)[:120]}") from None
    _validate_ast(tree)
    return tree


def _validate_ast(tree: ast.AST) -> bool:
    """静态 AST 白名单校验：只检查结构，不执行任何函数、不访问任何变量值。

    校验通过返回 True，违反白名单抛出 ExpressionError。
    """
    if not isinstance(tree, ast.AST):
        raise ExpressionError("AST 节点无效")
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    count = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > 500:
            raise ExpressionError("表达式语法节点过多")
        if depth > 64:
            raise ExpressionError("表达式嵌套层级过深")
        if type(node) not in _ALLOWED_AST_TYPES:
            raise ExpressionError(f"不允许的语法结构: {type(node).__name__}")
        if isinstance(node, ast.Name):
            if node.id.startswith("_"):
                raise ExpressionError(f"禁止访问下划线开头的名称: {node.id}")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                raise ExpressionError(f"禁止访问下划线开头的属性: {node.attr}")
        elif isinstance(node, ast.Constant):
            v = node.value
            if not (v is None or isinstance(v, (str, int, float, bool))) or isinstance(v, complex):
                raise ExpressionError(f"不允许的常量类型: {type(v).__name__}")
            if isinstance(v, str) and len(v) > MAX_EXPR_CHARS:
                raise ExpressionError("字符串常量过长")
            if isinstance(v, int) and v.bit_length() > 4096:
                raise ExpressionError("整数字面量过大")
        elif isinstance(node, ast.Dict):
            if any(k is None for k in node.keys):
                raise ExpressionError("字典字面量不允许 ** 解包")
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
            if isinstance(node.right, ast.Constant) and isinstance(node.right.value, (int, float)):
                if not isinstance(node.right.value, bool) and abs(node.right.value) > 8:
                    raise ExpressionError("乘方指数绝对值不能超过 8")
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name):
                raise ExpressionError("只允许调用白名单函数名，禁止方法调用或属性调用")
            fname = node.func.id
            if fname not in SAFE_FUNCTIONS:
                raise ExpressionError(f"未知或不允许调用的函数: {fname}")
            if len(node.args) > 32 or len(node.keywords) > 16:
                raise ExpressionError("函数调用参数过多")
            for kw in node.keywords:
                if kw.arg is None or kw.arg.startswith("_"):
                    raise ExpressionError("函数调用不允许 ** 解包或下划线关键字参数")
        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))
    return True


def _check_size(val: Any) -> Any:
    """限制运行期中间/最终结果规模，防内存 DoS。"""
    if isinstance(val, str):
        if len(val) > MAX_STRING_LEN:
            raise ExpressionError(f"字符串结果长度超过上限 {MAX_STRING_LEN}")
    elif isinstance(val, (list, tuple, dict)):
        if len(val) > MAX_COLLECTION_LEN:
            raise ExpressionError(f"列表/字典项数超过上限 {MAX_COLLECTION_LEN}")
    elif isinstance(val, int) and not isinstance(val, bool):
        if val.bit_length() > MAX_INT_BITS:
            raise ExpressionError("整数结果过大")
    elif isinstance(val, float):
        if not math.isfinite(val):
            raise ExpressionError("浮点结果非有限值（溢出或非法数值）")
    return val


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _require_number(v: Any) -> int | float:
    if not _is_number(v):
        raise ExpressionError(f"需要数值类型，实际为 {type(v).__name__}")
    return v


def _is_nonempty(v: Any) -> bool:
    return not (v is None or v == "" or v == [] or v == {})


def _is_empty(v: Any) -> bool:
    return v is None or (isinstance(v, (str, list, tuple, dict)) and len(v) == 0)


def _lookup_name(name: str, ctx: dict) -> Any:
    if name in ("params", "vars", "steps"):
        v = ctx.get(name)
        return v if v is not None else {}
    if name in ("item", "index", "result", "output", "env"):
        return ctx.get(name)
    vars_map = ctx.get("vars")
    if isinstance(vars_map, Mapping) and name in vars_map:
        return vars_map[name]
    if name in ctx:
        # 支持 transform template 的 value/it 别名、row 别名等扩展上下文绑定。
        return ctx[name]
    raise ExpressionError(f"未知变量: {name}")


def _to_text_item(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=str)
    return str(v)


def _sf_len(x: Any) -> int:
    if not isinstance(x, (str, list, tuple, dict)):
        raise ExpressionError("len() 仅支持字符串、列表或字典")
    return len(x)


def _sf_str(x: Any) -> str:
    return _check_size(str(x))


def _sf_int(x: Any, base: Any = 10) -> int:
    try:
        if isinstance(x, str):
            s = x.strip()
            if len(s) > 200:
                raise ExpressionError("int() 字符串参数过长")
            b = int(base)
            if b == 10:
                return int(s, 10)
            return int(s, b)
        if isinstance(x, bool):
            return int(x)
        if _is_number(x):
            return int(x)
        raise ExpressionError("int() 参数类型不支持")
    except ExpressionError:
        raise
    except (ValueError, TypeError, OverflowError) as exc:
        raise ExpressionError(f"int() 转换失败: {type(exc).__name__}") from None


def _sf_float(x: Any) -> float:
    try:
        if isinstance(x, str) and len(x.strip()) > 200:
            raise ExpressionError("float() 字符串参数过长")
        r = float(x)
    except ExpressionError:
        raise
    except (ValueError, TypeError, OverflowError):
        raise ExpressionError("float() 转换失败") from None
    return _check_size(r)


def _sf_bool(x: Any) -> bool:
    return bool(x)


def _sf_abs(x: Any) -> int | float:
    return _check_size(abs(_require_number(x)))


def _sf_round(x: Any, ndigits: Any = None) -> int | float:
    v = _require_number(x)
    if ndigits is None:
        return _check_size(round(v))
    if isinstance(ndigits, bool) or not isinstance(ndigits, int):
        raise ExpressionError("round() 的 ndigits 必须为整数")
    nd = max(-100, min(100, ndigits))
    return _check_size(round(v, nd))


def _minmax_args(args: tuple) -> list:
    if len(args) == 1 and isinstance(args[0], (list, tuple)):
        vals = list(args[0])
    else:
        vals = list(args)
    if not vals:
        raise ExpressionError("min/max 不接受空序列")
    if len(vals) > MAX_COLLECTION_LEN:
        raise ExpressionError("min/max 序列过长")
    return vals


def _sf_min(*args: Any) -> Any:
    vals = _minmax_args(args)
    try:
        return _check_size(min(vals))
    except TypeError:
        raise ExpressionError("min() 元素不可比较") from None


def _sf_max(*args: Any) -> Any:
    vals = _minmax_args(args)
    try:
        return _check_size(max(vals))
    except TypeError:
        raise ExpressionError("max() 元素不可比较") from None


def _sf_sum(seq: Any) -> int | float:
    if not isinstance(seq, (list, tuple)):
        raise ExpressionError("sum() 参数必须为数值列表")
    if len(seq) > MAX_COLLECTION_LEN:
        raise ExpressionError("sum() 列表过长")
    total: int | float = 0
    for item in seq:
        total = total + _require_number(item)
        _check_size(total)
    return total


def _sf_empty(x: Any) -> bool:
    return _is_empty(x)


def _sf_contains(container: Any, item: Any) -> bool:
    if isinstance(container, str):
        if not isinstance(item, str):
            return False
        return item in container
    if isinstance(container, (list, tuple, Mapping)):
        try:
            return item in container
        except TypeError:
            return False
    raise ExpressionError("contains() 第一个参数必须是字符串、列表或字典")


def _sf_startswith(s: Any, prefix: Any) -> bool:
    if not isinstance(s, str) or not isinstance(prefix, str):
        raise ExpressionError("startswith() 参数必须为字符串")
    return s.startswith(prefix)


def _sf_endswith(s: Any, suffix: Any) -> bool:
    if not isinstance(s, str) or not isinstance(suffix, str):
        raise ExpressionError("endswith() 参数必须为字符串")
    return s.endswith(suffix)


def _sf_lower(s: Any) -> str:
    if not isinstance(s, str):
        raise ExpressionError("lower() 参数必须为字符串")
    return _check_size(s.lower())


def _sf_upper(s: Any) -> str:
    if not isinstance(s, str):
        raise ExpressionError("upper() 参数必须为字符串")
    return _check_size(s.upper())


def _sf_trim(s: Any) -> str:
    if not isinstance(s, str):
        raise ExpressionError("trim() 参数必须为字符串")
    return _check_size(s.strip())


def _sf_join(a: Any, b: Any = None) -> str:
    if isinstance(a, (list, tuple)) and (b is None or isinstance(b, str)):
        items, sep = a, (b if b is not None else "")
    elif isinstance(a, str) and isinstance(b, (list, tuple)):
        sep, items = a, b
    else:
        raise ExpressionError("join() 用法应为 join(list, sep) 或 join(sep, list)")
    if len(items) > MAX_COLLECTION_LEN:
        raise ExpressionError("join() 列表项数超限")
    parts = [_to_text_item(x) for x in items]
    total_len = sum(len(p) for p in parts) + len(sep) * max(0, len(parts) - 1)
    if total_len > MAX_STRING_LEN:
        raise ExpressionError("join() 拼接结果过长")
    return sep.join(parts)


def _sf_split(s: Any, sep: Any = None, maxsplit: Any = -1) -> list:
    if not isinstance(s, str):
        raise ExpressionError("split() 第一个参数必须为字符串")
    if sep is not None and not isinstance(sep, str):
        raise ExpressionError("split() 分隔符必须为字符串")
    if sep == "":
        raise ExpressionError("split() 分隔符不能为空字符串")
    if isinstance(maxsplit, bool) or not isinstance(maxsplit, int):
        raise ExpressionError("split() maxsplit 必须为整数")
    ms = max(-1, min(100_000, maxsplit))
    parts = s.split(sep, ms)
    if len(parts) > MAX_COLLECTION_LEN:
        raise ExpressionError("split() 结果列表过长")
    return parts


def _sf_replace(s: Any, old: Any, new: Any, count: Any = -1) -> str:
    if not (isinstance(s, str) and isinstance(old, str) and isinstance(new, str)):
        raise ExpressionError("replace() 的字符串参数必须为字符串类型")
    if old == "":
        raise ExpressionError("replace() 查找内容不能为空字符串")
    if isinstance(count, bool) or not isinstance(count, int):
        raise ExpressionError("replace() count 必须为整数")
    occurrences = s.count(old)
    if count >= 0:
        occurrences = min(occurrences, count)
    est = len(s) + occurrences * (len(new) - len(old))
    if est > MAX_STRING_LEN:
        raise ExpressionError("replace() 替换结果超过长度上限")
    return _check_size(s.replace(old, new, count))


def _sf_basename(p: Any) -> str:
    return os.path.basename(_to_text_item(p))


def _sf_dirname(p: Any) -> str:
    return os.path.dirname(_to_text_item(p))


def _sf_extname(p: Any) -> str:
    return os.path.splitext(_to_text_item(p))[1]


def _sf_file_stem(p: Any) -> str:
    return os.path.splitext(os.path.basename(_to_text_item(p)))[0]


def _sf_path_join(*parts: Any) -> str:
    if not parts or len(parts) > 32:
        raise ExpressionError("path_join() 需要 1-32 个路径片段")
    strs = [_to_text_item(p) for p in parts]
    return _check_size(os.path.join(*strs))


def _sf_concat(*args: Any) -> Any:
    if args and all(isinstance(a, list) for a in args):
        total = sum(len(a) for a in args)
        if total > MAX_COLLECTION_LEN:
            raise ExpressionError("concat() 列表拼接项数超限")
        out: list = []
        for a in args:
            out.extend(a)
        return out
    parts = [_to_text_item(a) for a in args]
    if sum(len(p) for p in parts) > MAX_STRING_LEN:
        raise ExpressionError("concat() 字符串拼接过长")
    return "".join(parts)


def _sf_json_dumps(obj: Any) -> str:
    try:
        return _check_size(json.dumps(obj, ensure_ascii=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ExpressionError(f"json_dumps() 序列化失败: {type(exc).__name__}") from None


def _sf_json_loads(s: Any) -> Any:
    if not isinstance(s, str):
        raise ExpressionError("json_loads() 参数必须为字符串")
    if len(s) > MAX_JSON_LOADS_CHARS:
        raise ExpressionError("json_loads() 输入超过 100000 字符上限")
    try:
        obj = json.loads(s)
    except (json.JSONDecodeError, ValueError, RecursionError):
        raise ExpressionError("json_loads() JSON 解析失败") from None
    return _check_size(obj)


def _sf_today() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d")


def _sf_now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


_SAFE_IMPL = {
    "len": _sf_len, "str": _sf_str, "int": _sf_int, "float": _sf_float, "bool": _sf_bool,
    "abs": _sf_abs, "round": _sf_round, "min": _sf_min, "max": _sf_max, "sum": _sf_sum,
    "empty": _sf_empty, "contains": _sf_contains,
    "startswith": _sf_startswith, "endswith": _sf_endswith,
    "lower": _sf_lower, "upper": _sf_upper, "trim": _sf_trim,
    "join": _sf_join, "split": _sf_split, "replace": _sf_replace,
    "basename": _sf_basename, "dirname": _sf_dirname, "extname": _sf_extname,
    "file_stem": _sf_file_stem, "path_join": _sf_path_join, "concat": _sf_concat,
    "json_dumps": _sf_json_dumps, "json_loads": _sf_json_loads,
    "today": _sf_today, "now": _sf_now,
}


def _eval_call(node: ast.Call, ctx: dict) -> Any:
    fname = node.func.id  # _validate_ast 已保证 func 为白名单 ast.Name
    if fname == "exists":
        if len(node.args) != 1 or node.keywords:
            raise ExpressionError("exists() 只接受 1 个位置参数")
        try:
            val = _eval_node(node.args[0], ctx)
        except Exception:
            return False
        return _is_nonempty(val)
    args = [_eval_node(a, ctx) for a in node.args]
    kwargs = {kw.arg: _eval_node(kw.value, ctx) for kw in node.keywords}
    fn = _SAFE_IMPL.get(fname)
    if fn is None:
        raise ExpressionError(f"未知函数: {fname}")
    try:
        result = fn(*args, **kwargs)
    except ExpressionError:
        raise
    except Exception as exc:
        raise ExpressionError(f"函数 {fname} 执行失败: {type(exc).__name__}") from None
    return _check_size(result)


def _eval_binop(node: ast.BinOp, ctx: dict) -> Any:
    a = _eval_node(node.left, ctx)
    b = _eval_node(node.right, ctx)
    op = node.op
    if isinstance(op, ast.Add):
        if _is_number(a) and _is_number(b):
            return _check_size(a + b)
        if isinstance(a, str) and isinstance(b, str):
            if len(a) + len(b) > MAX_STRING_LEN:
                raise ExpressionError("字符串相加结果过长")
            return a + b
        if isinstance(a, list) and isinstance(b, list):
            if len(a) + len(b) > MAX_COLLECTION_LEN:
                raise ExpressionError("列表相加结果项数超限")
            return a + b
        raise ExpressionError("+ 仅支持 数值+数值、字符串+字符串、列表+列表")
    if isinstance(op, (ast.Sub, ast.Mult)):
        x, y = _require_number(a), _require_number(b)
        try:
            if isinstance(op, ast.Sub):
                return _check_size(x - y)
            if isinstance(x, int) and isinstance(y, int) and x.bit_length() + y.bit_length() > MAX_INT_BITS:
                raise ExpressionError("乘法整数结果过大")
            return _check_size(x * y)
        except OverflowError:
            raise ExpressionError("数值乘法溢出") from None
    if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)):
        x, y = _require_number(a), _require_number(b)
        if y == 0:
            raise ExpressionError("除零错误：除数不能为 0")
        try:
            if isinstance(op, ast.Div):
                return _check_size(x / y)
            if isinstance(op, ast.FloorDiv):
                return _check_size(x // y)
            return _check_size(x % y)
        except (ZeroDivisionError, OverflowError, ValueError) as exc:
            raise ExpressionError(f"算术运算失败: {type(exc).__name__}") from None
    if isinstance(op, ast.Pow):
        x, y = _require_number(a), _require_number(b)
        if abs(y) > 8:
            raise ExpressionError("乘方指数绝对值不能超过 8")
        try:
            res = x ** y
        except (ZeroDivisionError, OverflowError, ValueError) as exc:
            raise ExpressionError(f"乘方运算失败: {type(exc).__name__}") from None
        if isinstance(res, complex):
            raise ExpressionError("不支持复数结果")
        return _check_size(res)
    raise ExpressionError(f"不支持的二元运算符: {type(op).__name__}")


def _eval_compare(node: ast.Compare, ctx: dict) -> bool:
    left = _eval_node(node.left, ctx)
    for op, comp in zip(node.ops, node.comparators):
        right = _eval_node(comp, ctx)
        try:
            if isinstance(op, ast.Eq):
                ok = left == right
            elif isinstance(op, ast.NotEq):
                ok = left != right
            elif isinstance(op, ast.Lt):
                ok = left < right
            elif isinstance(op, ast.LtE):
                ok = left <= right
            elif isinstance(op, ast.Gt):
                ok = left > right
            elif isinstance(op, ast.GtE):
                ok = left >= right
            elif isinstance(op, ast.In):
                if not isinstance(right, (str, list, tuple, Mapping)):
                    raise ExpressionError("in 右侧必须为字符串、列表或字典")
                ok = left in right
            elif isinstance(op, ast.NotIn):
                if not isinstance(right, (str, list, tuple, Mapping)):
                    raise ExpressionError("not in 右侧必须为字符串、列表或字典")
                ok = left not in right
            else:
                raise ExpressionError("不支持的比较运算符")
        except ExpressionError:
            raise
        except TypeError as exc:
            raise ExpressionError(f"比较运算类型不匹配: {type(exc).__name__}") from None
        if not ok:
            return False
        left = right
    return True


def _eval_node(node: ast.AST, ctx: dict) -> Any:
    if isinstance(node, ast.Constant):
        return _check_size(node.value)
    if isinstance(node, ast.Name):
        return _check_size(_lookup_name(node.id, ctx))
    if isinstance(node, ast.Attribute):
        obj = _eval_node(node.value, ctx)
        if isinstance(obj, Mapping):
            try:
                return _check_size(obj[node.attr])
            except KeyError:
                raise ExpressionError(f"字段不存在: {node.attr}") from None
        raise ExpressionError(f"不支持在 {type(obj).__name__} 类型上访问属性 .{node.attr}")
    if isinstance(node, ast.Subscript):
        obj = _eval_node(node.value, ctx)
        sl = node.slice
        if isinstance(sl, ast.Slice):
            if not isinstance(obj, (list, str, tuple)):
                raise ExpressionError("切片仅支持列表或字符串")
            lower = _eval_node(sl.lower, ctx) if sl.lower is not None else None
            upper = _eval_node(sl.upper, ctx) if sl.upper is not None else None
            step = _eval_node(sl.step, ctx) if sl.step is not None else None
            for v in (lower, upper, step):
                if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                    raise ExpressionError("切片索引必须为整数")
            if step == 0:
                raise ExpressionError("切片步长不能为 0")
            try:
                res = obj[slice(lower, upper, step)][:MAX_SLICE_ITEMS]
            except (TypeError, ValueError):
                raise ExpressionError("切片参数非法") from None
            return _check_size(res)
        key = _eval_node(sl, ctx)
        if isinstance(obj, Mapping):
            try:
                return _check_size(obj[key])
            except KeyError:
                raise ExpressionError(f"字典键不存在: {str(key)[:60]}") from None
            except TypeError:
                raise ExpressionError("字典索引键类型不可哈希") from None
        if isinstance(obj, (list, tuple, str)):
            if isinstance(key, bool) or not isinstance(key, int):
                raise ExpressionError("列表/字符串索引必须为整数")
            try:
                return _check_size(obj[key])
            except IndexError:
                raise ExpressionError(f"索引越界: {key}") from None
        raise ExpressionError(f"不支持对 {type(obj).__name__} 类型进行索引")
    if isinstance(node, ast.List):
        items = [_eval_node(e, ctx) for e in node.elts]
        return _check_size(items)
    if isinstance(node, ast.Tuple):
        items = tuple(_eval_node(e, ctx) for e in node.elts)
        return _check_size(items)
    if isinstance(node, ast.Dict):
        out = {}
        for k_node, v_node in zip(node.keys, node.values):
            if k_node is None:
                raise ExpressionError("字典字面量不允许 ** 解包")
            k = _eval_node(k_node, ctx)
            try:
                out[k] = _eval_node(v_node, ctx)
            except TypeError:
                raise ExpressionError("字典键不可哈希") from None
        return _check_size(out)
    if isinstance(node, ast.UnaryOp):
        val = _eval_node(node.operand, ctx)
        if isinstance(node.op, ast.Not):
            return not val
        num = _require_number(val)
        return _check_size(-num if isinstance(node.op, ast.USub) else +num)
    if isinstance(node, ast.BinOp):
        return _eval_binop(node, ctx)
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            val: Any = True
            for v in node.values:
                val = _eval_node(v, ctx)
                if not val:
                    return _check_size(val)
            return _check_size(val)
        val = False
        for v in node.values:
            val = _eval_node(v, ctx)
            if val:
                return _check_size(val)
        return _check_size(val)
    if isinstance(node, ast.Compare):
        return _eval_compare(node, ctx)
    if isinstance(node, ast.Call):
        return _eval_call(node, ctx)
    raise ExpressionError(f"不支持的表达式节点: {type(node).__name__}")


def eval_expr(expr: str, ctx: dict) -> Any:
    """使用 AST 白名单解释器求值表达式（支持裸表达式或整体 ${...} 包裹）。"""
    ctx = ctx if isinstance(ctx, dict) else (dict(ctx) if isinstance(ctx, Mapping) else {})
    tree = _parse_expr(expr)
    return _check_size(_eval_node(tree.body, ctx))


# ---------------------------------------------------------------------------
# 类型化模板与条件判断
# ---------------------------------------------------------------------------

def _format_template_val(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        s = v
    elif isinstance(v, (int, float)):
        s = str(v)
    elif isinstance(v, (list, dict)):
        try:
            s = json.dumps(v, ensure_ascii=False)
        except (TypeError, ValueError):
            s = str(v)
    else:
        s = str(v)
    if len(s) > MAX_STRING_LEN:
        raise ExpressionError("模板插值内容超过长度上限")
    return s


def resolve_value(value: Any, ctx: dict) -> Any:
    """递归解析值：整体 ${...} 返回类型化深拷贝，混合文本做安全插值。"""
    if isinstance(value, str):
        stripped = value.strip()
        m = _FULL_TEMPLATE_RE.match(stripped)
        if m is not None:
            return copy.deepcopy(eval_expr(m.group(1).strip(), ctx))
        if "${" not in value:
            return value

        def _repl(match: re.Match) -> str:
            return _format_template_val(eval_expr(match.group(1).strip(), ctx))

        out = _TEMPLATE_RE.sub(_repl, value)
        if len(out) > MAX_STRING_LEN:
            raise ExpressionError("模板插值结果超过长度上限")
        return out
    if isinstance(value, list):
        return [resolve_value(v, ctx) for v in value]
    if isinstance(value, dict):
        return {k: resolve_value(v, ctx) for k, v in value.items()}
    return copy.deepcopy(value)


_NON_PATH_PREFIXES = ("params.", "vars.", "item.", "row.", "steps.", "env.", "result.", "output.")


def _is_bare_row_field(field: Any) -> bool:
    return (
        isinstance(field, str)
        and bool(field)
        and "${" not in field
        and not field.startswith(_NON_PATH_PREFIXES)
        and field not in _RESERVED_ROOT_NAMES
    )


def _resolve_field_value(field: Any, ctx: dict) -> Any:
    if isinstance(field, str):
        if not field:
            return ""
        if "${" in field:
            return resolve_value(field, ctx)
        row = ctx.get("row")
        if _is_bare_row_field(field) and isinstance(row, Mapping) and field in row:
            return row[field]
        return resolve_value("${" + field + "}", ctx)
    return resolve_value(field, ctx)


_COND_OPS = frozenset({
    "eq", "ne", "gt", "ge", "lt", "le",
    "contains", "not_contains", "in", "not_in",
    "exists", "truthy", "falsy", "startswith", "endswith",
    "empty", "not_empty",
})

_COND_OP_ALIASES = {
    ">=": "ge", "<=": "le", ">": "gt", "<": "lt",
    "=": "eq", "==": "eq", "!=": "ne", "<>": "ne",
}


def _normalize_op(op_raw: Any) -> str:
    s = str(op_raw if op_raw is not None else "eq").strip()
    if s in _COND_OP_ALIASES:
        return _COND_OP_ALIASES[s]
    s_low = s.lower()
    if s_low in _COND_OP_ALIASES:
        return _COND_OP_ALIASES[s_low]
    if s_low in _COND_OPS:
        return s_low
    raise ExpressionError(f"未知条件操作符: {op_raw!r}")


def _eval_op_on_left(op: str, left: Any, value_spec: Any, ctx: dict) -> bool:
    if op == "exists":
        return _is_nonempty(left)
    if op == "truthy":
        return bool(left)
    if op == "falsy":
        return not bool(left)
    if op == "empty":
        return _is_empty(left)
    if op == "not_empty":
        return not _is_empty(left)

    right = resolve_value(value_spec, ctx)
    if op == "eq":
        return bool(left == right)
    if op == "ne":
        return bool(left != right)
    try:
        if op == "gt":
            return bool(left > right)
        if op == "ge":
            return bool(left >= right)
        if op == "lt":
            return bool(left < right)
        if op == "le":
            return bool(left <= right)
        if op == "contains":
            return bool(right in left)
        if op == "not_contains":
            return not bool(right in left)
        if op == "in":
            return bool(left in right)
        if op == "not_in":
            return not bool(left in right)
        if op == "startswith":
            return left is not None and str(left).startswith(str(right))
        if op == "endswith":
            return left is not None and str(left).endswith(str(right))
    except TypeError:
        # 类型不匹配的包含/比较：否定形式视为不包含，肯定形式为 False。
        if op in ("not_contains", "not_in"):
            return True
        return False
    except (ValueError, OverflowError):
        return False
    raise ExpressionError(f"未知条件操作符: {op!r}")


def evaluate_condition(cond: Any, ctx: dict) -> bool:
    """求值条件（None/bool/表达式字符串/kind 字典/field-op 字典）为 bool。"""
    ctx = ctx if isinstance(ctx, Mapping) else {}
    if cond is None:
        return True
    if isinstance(cond, bool):
        return cond
    if isinstance(cond, str):
        return bool(eval_expr(cond, ctx))
    if not isinstance(cond, dict):
        raise ExpressionError(f"不支持的条件格式: {type(cond).__name__}")

    if "expr" in cond:
        return bool(eval_expr(cond.get("expr"), ctx))

    if "kind" in cond:
        kind = cond.get("kind")
        if kind == "expr":
            return bool(eval_expr(cond.get("expr", ""), ctx))
        if kind == "verified":
            res = ctx.get("result")
            return bool(res.get("verified")) if isinstance(res, Mapping) else False
        if kind in ("file_exists", "file_nonempty", "dir_exists"):
            raw_path = resolve_value(cond.get("path", ""), ctx)
            p = str(raw_path or "")
            if not p:
                return False
            try:
                if kind == "file_exists":
                    return bool(os.path.isfile(p))
                if kind == "file_nonempty":
                    return bool(os.path.isfile(p) and os.path.getsize(p) > 0)
                return bool(os.path.isdir(p))
            except OSError:
                return False
        if kind == "text_contains":
            needle = resolve_value(cond.get("needle", ""), ctx)
            if cond.get("use_output", False) or "text" not in cond:
                hay = ctx.get("output", "")
                if isinstance(hay, str) and "${" in hay:
                    hay = resolve_value(hay, ctx)
            else:
                hay = resolve_value(cond.get("text"), ctx)
            return str(needle) in str(hay)
        if kind == "field_truthy":
            f = cond.get("field") or cond.get("path")
            if f is None:
                return False
            try:
                return bool(_resolve_field_value(f, ctx))
            except ExpressionError:
                return False
        raise ExpressionError(f"未知条件类型 kind: {kind!r}")

    op = _normalize_op(cond.get("op", "eq"))
    unary_safe = op in ("exists", "truthy", "falsy", "empty", "not_empty")
    if "left" in cond:
        left_spec = cond.get("left")
    else:
        left_spec = cond.get("field")

    if unary_safe:
        try:
            if "left" in cond:
                left = resolve_value(left_spec, ctx)
            else:
                left = _resolve_field_value(left_spec, ctx)
        except Exception:
            left = None
        return _eval_op_on_left(op, left, None, ctx)

    if "left" in cond:
        left = resolve_value(left_spec, ctx)
    else:
        left = _resolve_field_value(left_spec, ctx)
    return _eval_op_on_left(op, left, cond.get("value"), ctx)


# ---------------------------------------------------------------------------
# 数据转换（14 种 TRANSFORM_OPS）
# ---------------------------------------------------------------------------

def _require_list(val: Any, op: str) -> list:
    if val is None:
        return []
    if not isinstance(val, list):
        raise FlowProtocolError(f"{op} 输入必须为列表")
    return val


def _resolve_if_template(v: Any, ctx: dict) -> Any:
    if isinstance(v, str) and "${" in v:
        return resolve_value(v, ctx)
    return v


def _to_math_number(v: Any) -> int | float:
    if isinstance(v, bool):
        raise ExpressionError("数学运算不支持布尔值")
    if isinstance(v, (int, float)):
        return _check_size(v)
    if isinstance(v, str):
        s = v.strip()
        if len(s) > 100:
            raise ExpressionError("数值字符串过长")
        try:
            if re.fullmatch(r"[+-]?\d+", s):
                return int(s, 10)
            f = float(s)
            return _check_size(f)
        except (ValueError, OverflowError):
            raise ExpressionError(f"无法转换为数值的字符串: {s[:40]!r}") from None
    raise ExpressionError(f"非数值类型无法参与数学运算: {type(v).__name__}")


def _sort_rows_impl(input_val: list, col: str, descending: bool) -> list:
    rows = list(input_val)

    def _key(r: Any) -> tuple:
        v = r.get(col) if isinstance(r, Mapping) else None
        return (v is None, v)

    try:
        return sorted(rows, key=_key, reverse=descending)
    except TypeError:
        # 混合不可直接比较类型（如 str 与 int 混排）时退化为类型分组+字符串比较，保持稳定。
        def _safe_key(r: Any) -> tuple:
            v = r.get(col) if isinstance(r, Mapping) else None
            if v is None:
                return (True, 0, "")
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return (False, 1, v)
            if isinstance(v, bool):
                return (False, 1, int(v))
            return (False, 2, str(v))
        return sorted(rows, key=_safe_key, reverse=descending)


def transform_data(op: str, input_val: Any, args: dict | None, ctx: dict | None) -> Any:
    """执行声明式数据转换（15 种白名单操作），不调用任何外部工具。"""
    args = args if isinstance(args, dict) else {}
    ctx = ctx if isinstance(ctx, Mapping) else {}

    if op == "map_column":
        col = args.get("column") or args.get("field")
        if not col or not isinstance(col, str):
            raise FlowProtocolError("map_column 缺少 column/field 参数")
        rows = _require_list(input_val, op)
        return [r.get(col) if isinstance(r, Mapping) else None for r in rows]

    if op == "filter_rows":
        rows = _require_list(input_val, op)
        where = args.get("where")
        out: list = []
        if where is not None:
            if not isinstance(where, (dict, str)):
                raise FlowProtocolError("filter_rows 的 where 必须为条件字典或表达式字符串")
            for row in rows:
                row_ctx = dict(ctx, item=row, row=row)
                if isinstance(where, dict) and _is_bare_row_field(where.get("field")) and "left" not in where:
                    f = where["field"]
                    vars_map = ctx.get("vars") if isinstance(ctx.get("vars"), Mapping) else {}
                    if not (isinstance(row, Mapping) and f in row) and f not in vars_map and f not in ctx:
                        continue
                if evaluate_condition(where, row_ctx):
                    out.append(copy.deepcopy(row))
            return out
        col = args.get("column") or args.get("field")
        if not col or not isinstance(col, str):
            raise FlowProtocolError("filter_rows 缺少 where 条件或 column 参数")
        cop = _normalize_op(args.get("op", "eq"))
        for row in rows:
            val = row.get(col) if isinstance(row, Mapping) else None
            rctx = dict(ctx, item=row, row=row)
            if _eval_op_on_left(cop, val, args.get("value"), rctx):
                out.append(copy.deepcopy(row))
        return out

    if op == "sort_rows":
        col = args.get("column") or args.get("field")
        if not col or not isinstance(col, str):
            raise FlowProtocolError("sort_rows 缺少 column/field 参数")
        descending = bool(args.get("descending", False)) or str(args.get("order", "")).lower() == "desc"
        return _sort_rows_impl(_require_list(input_val, op), col, descending)

    if op == "dedupe":
        rows = _require_list(input_val, op)
        col = args.get("column") or args.get("field")
        seen: set[str] = set()
        out = []
        for r in rows:
            target = (r.get(col) if isinstance(r, Mapping) else None) if col else r
            try:
                key = json.dumps(target, sort_keys=True, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                key = repr(target)
            if key not in seen:
                seen.add(key)
                out.append(copy.deepcopy(r))
        return out

    if op == "pick_fields":
        fields = args.get("fields") or args.get("columns") or []
        if isinstance(fields, str):
            fields = [fields]
        if not isinstance(fields, list):
            raise FlowProtocolError("pick_fields 的 fields 必须为字段名数组")
        fields = [str(f) for f in fields]
        rows = _require_list(input_val, op)
        return [{k: (r.get(k) if isinstance(r, Mapping) else None) for k in fields} for r in rows]

    if op == "merge_tables":
        tables = input_val if input_val is not None else args.get("tables")
        if not isinstance(tables, list):
            raise FlowProtocolError("merge_tables 输入必须为表格列表")
        ordered_cols: list[str] = []
        col_seen: set[str] = set()
        norm_tables: list[tuple[list[str], list]] = []
        for t in tables:
            if isinstance(t, Mapping):
                raw_cols = t.get("columns")
                t_cols = [str(c) for c in raw_cols] if isinstance(raw_cols, list) else []
                t_rows = t.get("rows") if isinstance(t.get("rows"), list) else []
            elif isinstance(t, list):
                t_cols = []
                t_rows = t
            else:
                raise FlowProtocolError("merge_tables 中每个表必须是含 columns/rows 的对象或行字典列表")
            derived: list[str] = []
            for r in t_rows:
                if isinstance(r, Mapping):
                    for k in r.keys():
                        ks = str(k)
                        if ks not in derived:
                            derived.append(ks)
            combined = list(dict.fromkeys(t_cols + derived))
            norm_tables.append((combined, t_rows))
            for c in combined:
                if c not in col_seen:
                    col_seen.add(c)
                    ordered_cols.append(c)
        merged_rows = []
        for _, t_rows in norm_tables:
            for r in t_rows:
                src = r if isinstance(r, Mapping) else {}
                merged_rows.append({c: copy.deepcopy(src.get(c)) for c in ordered_cols})
        return {"columns": ordered_cols, "rows": merged_rows}

    if op == "to_text":
        if isinstance(input_val, str):
            return input_val
        if isinstance(input_val, (list, tuple)):
            sep = str(args.get("separator", "\n"))
            s = sep.join(str(x) for x in input_val)
            return _check_size(s)
        if isinstance(input_val, (int, float, bool)) and not isinstance(input_val, str):
            return str(input_val)
        try:
            return _check_size(json.dumps(input_val, ensure_ascii=False))
        except (TypeError, ValueError):
            return _check_size(str(input_val))

    if op == "to_json":
        indent = args.get("indent")
        if indent is not None and (isinstance(indent, bool) or not isinstance(indent, int)):
            raise FlowProtocolError("to_json 的 indent 必须为整数或 null")
        try:
            return json.dumps(input_val, ensure_ascii=False, indent=indent)
        except (TypeError, ValueError, RecursionError) as exc:
            raise FlowProtocolError(f"to_json 序列化失败: {type(exc).__name__}") from None

    if op == "template":
        if "template" not in args or args.get("template") is None:
            if isinstance(input_val, str):
                return input_val
            tmpl: Any = "${value}"
        else:
            tmpl = args.get("template")
        return resolve_value(tmpl, dict(ctx, value=input_val, it=input_val))

    if op == "regex_extract":
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise FlowProtocolError("regex_extract 缺少 pattern 参数")
        if len(pattern) > 1000:
            raise FlowProtocolError("regex_extract 的 pattern 过长")
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise FlowProtocolError(f"非法正则表达式: {str(exc)[:120]}") from None
        s = str(input_val if input_val else "")[:100_000]
        first_mode = bool(args.get("first")) or not args.get("all", True)
        if first_mode:
            m = compiled.search(s)
            if m is None:
                return ""
            val = m.group(1) if m.groups() else m.group(0)
            return val if val is not None else ""
        return compiled.findall(s)[:10_000]

    if op == "slice":
        seq = input_val if input_val is not None else []
        if not isinstance(seq, (list, tuple, str)):
            raise FlowProtocolError("slice 输入必须为列表或字符串")
        start_raw = _resolve_if_template(args.get("start", 0), ctx)
        end_raw = _resolve_if_template(args.get("end"), ctx)
        step_raw = _resolve_if_template(args.get("step", 1), ctx)
        try:
            start = int(start_raw) if start_raw is not None and start_raw != "" else 0
            end = int(end_raw) if end_raw is not None and end_raw != "" else None
            step = int(step_raw) if step_raw is not None and step_raw != "" else 1
        except (TypeError, ValueError):
            raise FlowProtocolError("slice 的 start/end/step 必须为整数") from None
        if step == 0:
            raise FlowProtocolError("slice 的 step 不能为 0")
        return seq[start:end:step][:MAX_COLLECTION_LEN]

    if op == "math_op":
        a_raw = _resolve_if_template(input_val, ctx)
        b_raw = args.get("value", args.get("b", 0))
        b_raw = _resolve_if_template(b_raw, ctx)
        a = _to_math_number(a_raw)
        b = _to_math_number(b_raw)
        mop = str(args.get("op", "add")).strip().lower()
        mop = {"+": "add", "-": "sub", "*": "mul", "/": "div", "%": "mod"}.get(mop, mop)
        try:
            if mop == "add":
                res = a + b
            elif mop == "sub":
                res = a - b
            elif mop == "mul":
                res = a * b
            elif mop == "div":
                if b == 0:
                    raise ExpressionError("除零错误：math_op div 除数不能为 0")
                res = a / b
            elif mop == "mod":
                if b == 0:
                    raise ExpressionError("除零错误：math_op mod 除数不能为 0")
                res = a % b
            else:
                raise FlowProtocolError(f"math_op 不支持的运算: {args.get('op')!r}")
        except OverflowError:
            raise ExpressionError("math_op 数值溢出") from None
        return _check_size(res)

    if op == "length":
        if input_val is None:
            return 0
        if isinstance(input_val, (str, list, tuple, dict)):
            return len(input_val)
        return 0

    if op == "flatten":
        items = _require_list(input_val, op)
        out = []
        for x in items:
            if isinstance(x, list):
                out.extend(x)
            else:
                out.append(x)
            if len(out) > MAX_COLLECTION_LEN:
                raise FlowProtocolError("flatten 结果项数超过上限")
        return out

    if op == "select_columns":
        raw_fields = args.get("fields") or args.get("columns")
        if isinstance(raw_fields, str):
            fields = [p.strip() for p in re.split(r"[,，、;；\s]+", raw_fields) if p.strip()]
        elif isinstance(raw_fields, (list, tuple)):
            fields = [str(p).strip() for p in raw_fields if str(p).strip()]
        else:
            fields = []
        if not fields:
            raise FlowProtocolError("select_columns 缺少 fields/columns 字段列表")
        if len(fields) > 64:
            raise FlowProtocolError("select_columns 字段数不能超过 64")
        # Case 1: table dict {columns: [...], rows: [...]} -> project to new {columns, rows}
        if isinstance(input_val, Mapping) and isinstance(input_val.get("columns"), list) and isinstance(input_val.get("rows"), list):
            src_cols = [str(c) for c in input_val["columns"]]
            missing = [f for f in fields if f not in src_cols]
            if missing:
                raise FlowProtocolError(f"select_columns 字段不在表格列中：{', '.join(missing[:5])}（现有列：{', '.join(src_cols[:12])}）")
            indices = [src_cols.index(f) for f in fields]
            out_rows = []
            for r in input_val["rows"]:
                if isinstance(r, Mapping):
                    out_rows.append([r.get(f) for f in fields])
                elif isinstance(r, (list, tuple)):
                    out_rows.append([r[i] if 0 <= i < len(r) else None for i in indices])
                else:
                    raise FlowProtocolError("select_columns 表格行必须是数组或对象")
            return _check_size({"columns": list(fields), "rows": out_rows})
        # Case 2: list of dict rows
        if isinstance(input_val, (list, tuple)) and (not input_val or isinstance(input_val[0], Mapping)):
            out_list = []
            for r in input_val:
                miss = [f for f in fields if f not in r]
                if miss:
                    raise FlowProtocolError(f"select_columns 字段不在行对象中：{', '.join(miss[:5])}")
                out_list.append({f: r.get(f) for f in fields})
            return _check_size(out_list)
        # Case 3: list of array rows with explicit args['source_columns']
        if isinstance(input_val, (list, tuple)) and isinstance(args.get("source_columns"), list):
            src_cols = [str(c) for c in args["source_columns"]]
            missing = [f for f in fields if f not in src_cols]
            if missing:
                raise FlowProtocolError(f"select_columns 字段不在表格列中：{', '.join(missing[:5])}")
            indices = [src_cols.index(f) for f in fields]
            return _check_size([[r[i] if 0 <= i < len(r) else None for i in indices] for r in input_val])
        raise FlowProtocolError("select_columns 输入必须是 {columns, rows} 表格、对象行列表或提供 source_columns")

    raise FlowProtocolError(f"未知数据转换操作 op: {op!r}")


# ---------------------------------------------------------------------------
# 流程结构静态校验
# ---------------------------------------------------------------------------

def _validate_expr_static(expr: Any, label: str, errors: list[str]) -> None:
    if not isinstance(expr, str):
        errors.append(f"{label} 表达式必须为字符串")
        return
    try:
        _parse_expr(expr)
    except ExpressionError as exc:
        errors.append(f"{label} 表达式不合法: {str(exc)[:160]}")


def _collect_template_exprs(value: Any, label: str, errors: list[str]) -> None:
    stack: list[tuple[str, Any]] = [(label, value)]
    while stack:
        loc, cur = stack.pop()
        if isinstance(cur, str):
            for m in _TEMPLATE_RE.finditer(cur):
                inner = m.group(1).strip()
                if inner:
                    _validate_expr_static(inner, f"{loc} 内嵌模板", errors)
                else:
                    errors.append(f"{loc} 内嵌模板表达式为空")
        elif isinstance(cur, dict):
            for k in reversed(list(cur.keys())):
                stack.append((f"{loc}.{k}", cur[k]))
        elif isinstance(cur, (list, tuple)):
            for i in range(len(cur) - 1, -1, -1):
                stack.append((f"{loc}[{i}]", cur[i]))


def _valid_var_name(v: Any) -> bool:
    return isinstance(v, str) and bool(_VAR_NAME_RE.match(v)) and v not in _PARAM_RESERVED_NAMES


def _spec_attr(spec: Any, attr: str, default: Any) -> Any:
    if spec is None:
        return default
    if isinstance(spec, Mapping):
        return spec.get(attr, default)
    return getattr(spec, attr, default)


def _is_ui_action_tool(tool: Any) -> bool:
    if not isinstance(tool, str):
        return False
    if tool in ("browser_click", "browser_fill", "click", "fill", "ui_click", "ui_input"):
        return True
    return tool.startswith(("uia_", "ui_"))


def validate_flow(flow: dict, *, registry=None) -> dict:
    """纯函数静态校验流程文档；绝不修改传入 flow。

    返回确定性字典：
    ok, errors, warnings, blocking_issues, runnable, node_count, revision, revision_valid。
    """
    errors: list[str] = []
    warnings: list[str] = []
    blocking_issues: list[str] = []

    if not isinstance(flow, dict):
        return {
            "ok": False,
            "errors": ["流程文档必须是 JSON 对象（dict）"],
            "warnings": [],
            "blocking_issues": [],
            "runnable": False,
            "node_count": 0,
            "revision": None,
            "revision_valid": False,
        }

    raw_rev = flow.get("revision")
    rev_out = raw_rev if isinstance(raw_rev, (str, type(None))) else None
    try:
        computed_rev = compute_revision(flow)
    except Exception:
        computed_rev = None
    revision_valid = bool(isinstance(raw_rev, str) and raw_rev and computed_rev and raw_rev == computed_rev)

    # 1. 顶层结构检查（固定顺序）
    if flow.get("format") != FORMAT:
        errors.append(f"format 必须为 {FORMAT}（当前: {flow.get('format')!r}）")
    fv = flow.get("format_version")
    if isinstance(fv, bool) or not isinstance(fv, int) or fv != FORMAT_VERSION:
        errors.append(f"format_version 必须为 {FORMAT_VERSION}")
    if flow.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version 必须为 {SCHEMA_VERSION}")
    fid = flow.get("flow_id")
    if not isinstance(fid, str) or not _FLOW_ID_RE.match(fid):
        errors.append(f"flow_id 格式非法（需匹配 ^flow_[a-z0-9]{{4,32}}$）: {fid!r}")
    ver = flow.get("version")
    if isinstance(ver, bool) or not isinstance(ver, int) or ver < 1:
        errors.append(f"version 必须为 >=1 的整数: {ver!r}")
    title = flow.get("title")
    if not isinstance(title, str) or not title.strip() or len(title) > 80:
        errors.append("title 必须为长度 1-80 的非空字符串")

    sch = flow.get("inputs_schema")
    if not isinstance(sch, dict):
        errors.append("inputs_schema 必须为对象")
    else:
        if sch.get("type") != "object":
            errors.append("inputs_schema.type 必须为 object")
        props = sch.get("properties")
        if not isinstance(props, dict):
            errors.append("inputs_schema.properties 必须为对象")
            props = {}
        else:
            for pname, psch in props.items():
                if not isinstance(pname, str) or not isinstance(psch, dict):
                    errors.append(f"inputs_schema.properties 存在非法参数定义: {pname!r}")
                    continue
                if "type" in psch:
                    t = psch["type"]
                    t_ok = (isinstance(t, str) and t in _JSON_SCHEMA_TYPES) or (
                        isinstance(t, list) and bool(t)
                        and all(isinstance(x, str) and x in _JSON_SCHEMA_TYPES for x in t)
                    )
                    if not t_ok:
                        errors.append(f"参数 {pname} 的 JSON Schema type 非法: {t!r}")
        req = sch.get("required", [])
        if req is None:
            req = []
        if not isinstance(req, list) or any(not isinstance(r, str) for r in req):
            errors.append("inputs_schema.required 必须为字符串数组")
        else:
            for r in req:
                if r not in props:
                    errors.append(f"inputs_schema.required 引用了不存在的参数: {r}")

    outs = flow.get("outputs")
    if outs is None and "outputs" not in flow:
        outs = []
    if not isinstance(outs, list):
        errors.append("outputs 必须为数组")
        outs = []
    for i, o in enumerate(outs):
        if not isinstance(o, dict):
            errors.append(f"outputs[{i}] 必须为含 name 与 from 的对象")
            continue
        oname = o.get("name")
        if not isinstance(oname, str) or not oname.strip():
            errors.append(f"outputs[{i}] 缺少有效 name")
        ofrom = o.get("from")
        if "from" not in o or not isinstance(ofrom, str) or not ofrom.strip():
            errors.append(f"outputs[{i}]（{oname}）缺少有效的 from 表达式")
        else:
            _validate_expr_static(ofrom, f"outputs[{i}]({oname}) 的 from", errors)

    steps = flow.get("steps")
    if not isinstance(steps, list):
        errors.append("steps 必须为数组")
        steps = []
    elif not steps:
        errors.append("流程没有任何步骤")

    # 2. 显式栈预扫描（先检查深度与节点数，避免深递归 RecursionError；防循环引用）
    entries: list[tuple[Any, str, int, int]] = []  # (node, path, depth, subflow_depth)
    stack: list[tuple[Any, str, int, int]] = []
    expanded_lists: set[int] = set()
    if isinstance(steps, list):
        expanded_lists.add(id(steps))
        for i in range(len(steps) - 1, -1, -1):
            stack.append((steps[i], f"steps[{i}]", 1, 0))

    max_seen_depth = 0
    first_over_depth_path = ""
    first_over_subflow_path = ""
    truncated = False
    while stack:
        if len(entries) >= 50_000:
            truncated = True
            break
        node, path, depth, sub_depth = stack.pop()
        entries.append((node, path, depth, sub_depth))
        if depth > max_seen_depth:
            max_seen_depth = depth
        if depth > MAX_DEPTH and not first_over_depth_path:
            first_over_depth_path = path
        cur_sub_depth = sub_depth + (1 if isinstance(node, dict) and node.get("type") == "subflow" else 0)
        if cur_sub_depth > MAX_SUBFLOW_DEPTH and not first_over_subflow_path:
            first_over_subflow_path = path
        if not isinstance(node, dict) or depth >= 200:
            continue
        for key in reversed(_CHILD_KEYS):
            child_list = node.get(key)
            if not isinstance(child_list, list) or not child_list:
                continue
            if id(child_list) in expanded_lists:
                errors.append(f"节点（{path}.{key}）子节点列表存在循环引用")
                continue
            expanded_lists.add(id(child_list))
            for j in range(len(child_list) - 1, -1, -1):
                stack.append((child_list[j], f"{path}.{key}[{j}]", depth + 1, cur_sub_depth))

    if first_over_depth_path:
        errors.append(f"流程嵌套深度超过上限 MAX_DEPTH={MAX_DEPTH}（位置 {first_over_depth_path}）")
    if first_over_subflow_path:
        errors.append(f"子流程嵌套深度超过上限 MAX_SUBFLOW_DEPTH={MAX_SUBFLOW_DEPTH}（位置 {first_over_subflow_path}）")

    all_node_ids: set[str] = set()
    for node, _, _, _ in entries:
        if isinstance(node, dict) and isinstance(node.get("id"), str):
            all_node_ids.add(node["id"])

    node_count = sum(1 for node, _, _, _ in entries if isinstance(node, dict))
    if node_count > MAX_NODES or truncated:
        errors.append(f"节点总数 {node_count}{'+' if truncated else ''} 超过上限 MAX_NODES={MAX_NODES}")

    # 3. 按先序逐个节点检查
    seen_ids: set[str] = set()
    for node, path, depth, _sub_depth in entries:
        if not isinstance(node, dict):
            errors.append(f"节点（{path}）不是 JSON 对象")
            continue

        ntype = node.get("type")
        nid = node.get("id")
        nid_s = nid if isinstance(nid, str) and nid else path
        nname = node.get("name") if isinstance(node.get("name"), str) and node.get("name") else nid_s

        type_known = ntype in NODE_TYPES
        if not type_known:
            errors.append(f"节点 {nid_s} 未知节点类型: {ntype!r}")

        if not isinstance(nid, str) or not _NODE_ID_RE.match(nid):
            errors.append(f"节点 id 非法（需匹配 ^[A-Za-z0-9_]{{1,40}}$，位置 {path}）: {nid!r}")
        if isinstance(nid, str):
            if nid in seen_ids:
                errors.append(f"节点 id 重复: {nid}（位置 {path}）")
            else:
                seen_ids.add(nid)

        if "enabled" in node and not isinstance(node["enabled"], bool):
            errors.append(f"节点 {nid_s} 的 enabled 必须为布尔值")
        if node.get("enabled") is False:
            warnings.append(f"步骤「{nname}」({nid_s}) 已被用户禁用，运行时将跳过并记录日志")

        if "timeout_sec" in node and node["timeout_sec"] is not None:
            tv = node["timeout_sec"]
            t_ok = False
            if not isinstance(tv, bool):
                try:
                    ft = float(tv)
                    t_ok = math.isfinite(ft) and 0.1 <= ft <= 900
                except (TypeError, ValueError, OverflowError):
                    t_ok = False
            if not t_ok:
                errors.append(f"节点 {nid_s} 的 timeout_sec 必须在 0.1..900 之间: {tv!r}")

        # 获取工具 spec（仅查询元信息，绝不执行）
        spec = None
        tool = node.get("tool")
        side_effect_for_err = bool(node.get("side_effect", True))
        if ntype == "step" and isinstance(tool, str) and tool.strip() and registry is not None:
            try:
                spec = registry.get(tool)
            except Exception:
                spec = None
            spec_risk = _spec_attr(spec, "risk_level", None)
            side_effect_for_err = bool(node.get("side_effect", spec_risk != "read" if spec is not None else True))

        oe = node.get("on_error")
        if oe is not None and "on_error" in node:
            if not isinstance(oe, dict):
                errors.append(f"节点 {nid_s} 的 on_error 必须为对象")
            else:
                action = oe.get("action")
                if action not in ("abort", "retry", "continue", "branch"):
                    errors.append(f"节点 {nid_s} 的 on_error.action 非法: {action!r}")
                if "max_attempts" in oe and oe["max_attempts"] is not None:
                    ma = oe["max_attempts"]
                    if isinstance(ma, bool) or not isinstance(ma, int) or not (1 <= ma <= 5):
                        errors.append(f"节点 {nid_s} 的 on_error.max_attempts 必须为 1..5 整数: {ma!r}")
                if "backoff_sec" in oe and oe["backoff_sec"] is not None:
                    bv = oe["backoff_sec"]
                    b_ok = False
                    if not isinstance(bv, bool):
                        try:
                            fb = float(bv)
                            b_ok = math.isfinite(fb) and 0 <= fb <= 30
                        except (TypeError, ValueError, OverflowError):
                            b_ok = False
                    if not b_ok:
                        errors.append(f"节点 {nid_s} 的 on_error.backoff_sec 必须在 0..30 之间: {bv!r}")
                if action == "branch":
                    bid = oe.get("branch_node_id")
                    if not isinstance(bid, str) or not _NODE_ID_RE.match(bid) or bid not in all_node_ids:
                        errors.append(f"节点 {nid_s} 的 on_error branch_node_id 指向不存在或非法的节点: {bid!r}")
                if action == "continue" and ntype == "step" and side_effect_for_err and node.get("critical") is True:
                    errors.append(f"节点 {nid_s} 关键副作用步骤失败后不允许静默继续（on_error=continue）")

        # 节点内表达式静态校验（固定字段顺序）
        if ntype == "condition":
            w = node.get("when")
            if isinstance(w, str):
                _validate_expr_static(w, f"节点 {nid_s} 的 condition.when", errors)
            elif isinstance(w, dict) and isinstance(w.get("expr"), str):
                _validate_expr_static(w["expr"], f"节点 {nid_s} 的 condition.when", errors)
        if ntype == "loop":
            lc = node.get("condition")
            if isinstance(lc, str):
                _validate_expr_static(lc, f"循环节点 {nid_s} 的 condition", errors)
            elif isinstance(lc, dict) and isinstance(lc.get("expr"), str):
                _validate_expr_static(lc["expr"], f"循环节点 {nid_s} 的 condition", errors)
        if ntype == "step":
            sc = node.get("success_conditions")
            if isinstance(sc, str):
                _validate_expr_static(sc, f"步骤 {nid_s} 的 success_conditions", errors)
            elif isinstance(sc, list):
                for k, item in enumerate(sc):
                    if isinstance(item, str):
                        _validate_expr_static(item, f"步骤 {nid_s} 的 success_conditions[{k}]", errors)
                    elif isinstance(item, dict) and "expr" in item and isinstance(item.get("expr"), str):
                        _validate_expr_static(item["expr"], f"步骤 {nid_s} 的 success_conditions[{k}]", errors)

        # 类型专属检查
        if ntype == "step":
            if not isinstance(tool, str) or not tool.strip():
                errors.append(f"步骤 {nid_s} 缺少有效 tool")
            elif registry is not None and spec is None:
                errors.append(f"步骤引用了未注册工具: {tool}")

            args = node.get("args", {})
            if not isinstance(args, dict):
                errors.append(f"步骤 {nid_s} 的 args 必须为对象")

            spec_risk = _spec_attr(spec, "risk_level", None)
            side_effect = bool(node.get("side_effect", spec_risk != "read" if spec is not None else True))
            replayable = bool(node["replayable"]) if "replayable" in node else (
                bool(_spec_attr(spec, "replayable", True)) if spec is not None else True
            )
            recordable = bool(node["recordable"]) if "recordable" in node else (
                bool(_spec_attr(spec, "recordable", True)) if spec is not None else True
            )
            # 关键不变量：不可回放/不可录制的副作用步骤保留在 flow['steps'] 中，仅报阻塞；
            # 即使用户设 enabled=False 也不能绕过回放约束。
            if side_effect and (not replayable or not recordable):
                blocking_issues.append(
                    f"步骤「{nname}」({tool}) 不支持自动回放（recordable/replayable=False），"
                    "已保留在流程中，禁止跳过它执行后续步骤"
                )

            if "locator" in node and node["locator"] is not None and not isinstance(node["locator"], dict):
                errors.append(f"步骤 {nid_s} 的 locator 必须为对象")
            if _is_ui_action_tool(tool):
                arg_d = args if isinstance(args, dict) else {}
                has_target = any(
                    node.get(k) or arg_d.get(k)
                    for k in ("locator", "selector", "target_name", "text", "automation_id")
                )
                if not has_target:
                    warnings.append(
                        f"步骤「{nname}」({nid_s}) 为界面操作但未提供 locator/selector/target_name/text/automation_id"
                    )

        elif ntype == "loop":
            mode = node.get("mode")
            if mode not in ("for_each", "repeat", "while"):
                errors.append(f"循环节点 {nid_s} 的 mode 必须为 for_each/repeat/while: {mode!r}")
            mi = node.get("max_iterations")
            if isinstance(mi, bool) or not isinstance(mi, int) or not (1 <= mi <= 1000):
                errors.append(f"循环节点 {nid_s} 的 max_iterations 必须为 1..1000 整数: {mi!r}")
            if mode == "for_each" and "source" not in node:
                errors.append(f"for_each 循环节点 {nid_s} 缺少 source")
            if mode == "repeat" and "count" not in node:
                errors.append(f"repeat 循环节点 {nid_s} 缺少 count")
            if mode == "while" and "condition" not in node:
                errors.append(f"while 循环节点 {nid_s} 缺少 condition")
            for vkey in ("item_var", "index_var"):
                if vkey in node and node[vkey] is not None and not _valid_var_name(node[vkey]):
                    errors.append(f"循环节点 {nid_s} 的 {vkey} 非法或为保留名: {node[vkey]!r}")

        elif ntype == "set_var":
            if not _valid_var_name(node.get("var")):
                errors.append(f"set_var 节点 {nid_s} 的 var 非法或为保留名: {node.get('var')!r}")

        elif ntype == "transform":
            if node.get("op") not in TRANSFORM_OPS:
                errors.append(f"transform 节点 {nid_s} 的 op 非法: {node.get('op')!r}")
            if "save_as" in node and node["save_as"] is not None and not _valid_var_name(node["save_as"]):
                errors.append(f"transform 节点 {nid_s} 的 save_as 非法: {node['save_as']!r}")

        elif ntype == "subflow":
            sfid = node.get("flow_id")
            if not isinstance(sfid, str) or not _FLOW_ID_RE.match(sfid):
                errors.append(f"subflow 节点 {nid_s} 的 flow_id 非法: {sfid!r}")
            if isinstance(sfid, str) and sfid and sfid == flow.get("flow_id"):
                errors.append(f"禁止子流程直接调用自身形成无限递归（节点 {nid_s} 调用 {sfid}）")
            if "version" in node and node["version"] is not None:
                sv = node["version"]
                if isinstance(sv, bool) or not isinstance(sv, int) or sv < 1:
                    errors.append(f"subflow 节点 {nid_s} 的 version 非法: {sv!r}")
            if "params" in node and node["params"] is not None and not isinstance(node["params"], dict):
                errors.append(f"subflow 节点 {nid_s} 的 params 必须为对象")

        # 模板内嵌表达式静态校验
        if ntype == "step" and isinstance(node.get("args"), dict):
            _collect_template_exprs(node["args"], f"步骤 {nid_s} 的 args", errors)
        elif ntype == "set_var" and "value" in node:
            _collect_template_exprs(node["value"], f"节点 {nid_s} 的 set_var.value", errors)
        elif ntype == "transform":
            if "input" in node:
                _collect_template_exprs(node["input"], f"节点 {nid_s} 的 transform.input", errors)
            if isinstance(node.get("args"), dict):
                _collect_template_exprs(node["args"], f"节点 {nid_s} 的 transform.args", errors)

    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    blocking_issues = list(dict.fromkeys(blocking_issues))

    return {
        "ok": not errors,
        "errors": errors,
        "warnings": warnings,
        "blocking_issues": blocking_issues,
        "runnable": bool(not errors and not blocking_issues),
        "node_count": node_count,
        "revision": rev_out,
        "revision_valid": revision_valid,
    }


# ---------------------------------------------------------------------------
# 参数校验与参数展示元信息
# ---------------------------------------------------------------------------

def validate_params(
    inputs_schema: dict,
    params: dict | None = None,
    *,
    partial: bool = False,
) -> dict:
    """按 inputs_schema 校验运行参数（additionalProperties=False 语义，不泄露敏感值）。"""
    errors: list[str] = []
    missing: list[str] = []
    values: dict[str, Any] = {}

    if not isinstance(inputs_schema, dict):
        return {
            "ok": False,
            "values": {},
            "errors": ["inputs_schema 必须为对象"],
            "missing": [],
        }
    props = inputs_schema.get("properties")
    if not isinstance(props, dict):
        props = {}
    req_raw = inputs_schema.get("required")
    required = [r for r in req_raw if isinstance(r, str)] if isinstance(req_raw, list) else []

    if params is None:
        given: dict = {}
    elif isinstance(params, dict):
        given = params
    else:
        given = {}
        errors.append("params 必须为对象（dict）")

    for k in given.keys():
        if k not in props:
            errors.append(f"未知参数: {k}")

    for pname, raw_psch in props.items():
        psch = raw_psch if isinstance(raw_psch, dict) else {}
        label = str(psch.get("title") or pname)
        sensitive = bool(psch.get("sensitive"))
        candidate: Any = _MISSING

        if sensitive:
            # 敏感参数只能来自本次运行显式提供的非空值，绝不使用 schema 中保存的默认值。
            if pname in given and given[pname] is not None and given[pname] != "":
                candidate = given[pname]
        else:
            if pname in given:
                candidate = given[pname]
            elif "default" in psch and psch["default"] is not None:
                candidate = copy.deepcopy(psch["default"])

        if candidate is _MISSING:
            need = sensitive or (pname in required)
            if need and not partial:
                missing.append(pname)
                if sensitive:
                    errors.append(
                        f"敏感参数「{label}」必须由本次运行显式提供（不保存默认值）；敏感参数需运行时填写"
                    )
                else:
                    errors.append(f"缺少必填参数: {label}")
            continue

        clean_schema = {k: v for k, v in psch.items() if k not in ("sensitive", "title", "description")}
        try:
            validate_json(candidate, clean_schema, path=f"$.{pname}")
        except SchemaError as exc:
            detail = str(exc).split(": ", 1)[-1] if ": " in str(exc) else str(exc)
            errors.append(f"参数「{label}」（{pname}）校验失败: {detail[:160]}")
            continue
        values[pname] = copy.deepcopy(candidate)

    return {
        "ok": not errors,
        "values": values,
        "errors": list(dict.fromkeys(errors)),
        "missing": list(dict.fromkeys(missing)),
    }


def _default_ui_for_type(prop: dict) -> str:
    t = prop.get("type", "string")
    if isinstance(t, list):
        non_null = [x for x in t if x != "null"]
        t = non_null[0] if non_null else "string"
    if t == "boolean":
        return "checkbox"
    if t in ("integer", "number"):
        return "number"
    if t == "array":
        items = prop.get("items")
        if isinstance(items, dict) and (items.get("type") == "object" or "properties" in items):
            return "json"
        return "tags"
    if t == "object":
        return "json"
    return "text"


def list_input_params(flow: dict) -> list[dict]:
    """按 inputs_schema.properties 插入顺序生成 UI 参数元信息列表。"""
    if not isinstance(flow, dict):
        return []
    sch = flow.get("inputs_schema")
    sch = sch if isinstance(sch, dict) else {}
    props = sch.get("properties")
    props = props if isinstance(props, dict) else {}
    req = sch.get("required")
    req = req if isinstance(req, list) else []
    ui_map = flow.get("param_ui")
    ui_map = ui_map if isinstance(ui_map, dict) else {}

    out: list[dict] = []
    for pname, raw_prop in props.items():
        prop = raw_prop if isinstance(raw_prop, dict) else {}
        u = ui_map.get(pname) if isinstance(ui_map.get(pname), dict) else {}
        sensitive = bool(prop.get("sensitive"))
        default_val = prop.get("default")
        out.append({
            "name": pname,
            "label": u.get("label") or prop.get("title") or pname,
            "type": prop.get("type", "string"),
            "required": pname in req,
            "has_default": (not sensitive) and "default" in prop and default_val is not None,
            "default": None if sensitive else copy.deepcopy(default_val),
            "sensitive": sensitive,
            "ui": u.get("ui") or _default_ui_for_type(prop),
            "help": u.get("help") or prop.get("description") or "",
        })
    return out


# ---------------------------------------------------------------------------
# 版本演进与差异对比
# ---------------------------------------------------------------------------

def make_next_version(
    prev_flow: dict,
    *,
    change_note: str = "",
    source: str = "edit",
) -> dict:
    """深拷贝上一版本，递增 version、记录 parent_revision 并重算 revision。"""
    new_doc = copy.deepcopy(prev_flow)
    try:
        prev_ver = int(prev_flow.get("version", 1))
        if isinstance(prev_flow.get("version"), bool):
            prev_ver = 1
    except (TypeError, ValueError):
        prev_ver = 1
    new_doc["version"] = max(0, prev_ver) + 1
    new_doc["parent_revision"] = prev_flow.get("revision")
    new_doc["change_note"] = str(change_note or "")[:200]
    new_doc["update_source"] = str(source or "edit")
    new_doc["updated_at"] = time.time()
    return finalize_revision(new_doc)


def _node_summary_entry(node: dict, path: str) -> dict:
    return {
        "id": node.get("id"),
        "name": node.get("name") or node.get("id") or "",
        "type": node.get("type") or "",
        "path": path,
    }


def _param_signature(psch: dict, pname: str, required_list: list) -> dict:
    sensitive = bool(psch.get("sensitive"))
    return {
        "type": psch.get("type"),
        "default": None if sensitive else psch.get("default"),
        "required": pname in required_list,
        "sensitive": sensitive,
    }


def flow_diff(old_flow: dict, new_flow: dict) -> dict:
    """比较两个流程版本的节点、参数与可编辑元信息差异。"""
    old_flow = old_flow if isinstance(old_flow, dict) else {}
    new_flow = new_flow if isinstance(new_flow, dict) else {}

    old_nodes: dict[Any, tuple[dict, str]] = {}
    for n, path, _, _ in iter_nodes(old_flow, max_depth=200):
        nid = n.get("id")
        if isinstance(nid, str) and nid and nid not in old_nodes:
            old_nodes[nid] = (n, path)

    new_nodes: dict[Any, tuple[dict, str]] = {}
    for n, path, _, _ in iter_nodes(new_flow, max_depth=200):
        nid = n.get("id")
        if isinstance(nid, str) and nid and nid not in new_nodes:
            new_nodes[nid] = (n, path)

    added_nodes = [
        _node_summary_entry(n, path) for nid, (n, path) in new_nodes.items() if nid not in old_nodes
    ]
    removed_nodes = [
        _node_summary_entry(n, path) for nid, (n, path) in old_nodes.items() if nid not in new_nodes
    ]

    changed_nodes = []
    for nid, (n_node, n_path) in new_nodes.items():
        if nid not in old_nodes:
            continue
        o_node = old_nodes[nid][0]
        if o_node == n_node:
            continue
        ordered_keys = list(dict.fromkeys(list(o_node.keys()) + list(n_node.keys())))
        fields = [k for k in ordered_keys if o_node.get(k, _MISSING) != n_node.get(k, _MISSING)]
        arg_keys: list[str] = []
        if "args" in fields:
            o_args = o_node.get("args") if isinstance(o_node.get("args"), dict) else {}
            n_args = n_node.get("args") if isinstance(n_node.get("args"), dict) else {}
            ak_ordered = list(dict.fromkeys(list(o_args.keys()) + list(n_args.keys())))
            arg_keys = [k for k in ak_ordered if o_args.get(k, _MISSING) != n_args.get(k, _MISSING)]
        changed_nodes.append({
            "id": nid,
            "name": n_node.get("name") or nid,
            "path": n_path,
            "fields": fields,
            "arg_keys": arg_keys,
        })

    o_sch = old_flow.get("inputs_schema") if isinstance(old_flow.get("inputs_schema"), dict) else {}
    n_sch = new_flow.get("inputs_schema") if isinstance(new_flow.get("inputs_schema"), dict) else {}
    o_props = o_sch.get("properties") if isinstance(o_sch.get("properties"), dict) else {}
    n_props = n_sch.get("properties") if isinstance(n_sch.get("properties"), dict) else {}
    o_req = o_sch.get("required") if isinstance(o_sch.get("required"), list) else []
    n_req = n_sch.get("required") if isinstance(n_sch.get("required"), list) else []

    p_added = [k for k in n_props.keys() if k not in o_props]
    p_removed = [k for k in o_props.keys() if k not in n_props]
    p_changed = []
    for k in n_props.keys():
        if k not in o_props:
            continue
        o_p = o_props[k] if isinstance(o_props[k], dict) else {}
        n_p = n_props[k] if isinstance(n_props[k], dict) else {}
        if _param_signature(o_p, k, o_req) != _param_signature(n_p, k, n_req):
            p_changed.append(k)

    meta_changes: dict[str, list] = {}
    for mkey in ("title", "category", "triggers"):
        if old_flow.get(mkey) != new_flow.get(mkey):
            meta_changes[mkey] = [copy.deepcopy(old_flow.get(mkey)), copy.deepcopy(new_flow.get(mkey))]

    summary = (
        f"版本 v{old_flow.get('version')} → v{new_flow.get('version')}："
        f"新增节点 {len(added_nodes)} 个，删除节点 {len(removed_nodes)} 个，修改节点 {len(changed_nodes)} 个；"
        f"参数新增 {len(p_added)} 个、删除 {len(p_removed)} 个、变更 {len(p_changed)} 个"
    )
    if meta_changes:
        summary += f"；元信息变更 {len(meta_changes)} 项（{'、'.join(meta_changes.keys())}）"

    return {
        "from_version": old_flow.get("version"),
        "to_version": new_flow.get("version"),
        "added_nodes": added_nodes,
        "removed_nodes": removed_nodes,
        "changed_nodes": changed_nodes,
        "param_changes": {
            "added": p_added,
            "removed": p_removed,
            "changed": p_changed,
        },
        "meta_changes": meta_changes,
        "summary": summary,
    }
