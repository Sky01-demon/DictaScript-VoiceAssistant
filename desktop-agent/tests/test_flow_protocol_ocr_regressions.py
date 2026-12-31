"""Offline regressions for flow expression/param validation and set_param_defs atomicity."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
for name in ("desktop-agent", "src-python", "vendor/tauri-plugin-py-runtime/python-sdk"):
    p = str(ROOT / name)
    if p not in sys.path:
        sys.path.insert(0, p)

import config  # noqa: E402
import flow_protocol  # noqa: E402
import webui  # noqa: E402


class FlowProtocolEvalAndParamTests(unittest.TestCase):
    def test_boolop_and_or_return_operand_values_with_short_circuit(self):
        self.assertEqual(flow_protocol.eval_expr("'a' or 'b'", {}), "a")
        self.assertEqual(flow_protocol.eval_expr("'' or '默认'", {}), "默认")
        self.assertEqual(flow_protocol.eval_expr("'甲' and '乙'", {}), "乙")
        zero = flow_protocol.eval_expr("0 and '乙'", {})
        self.assertEqual(zero, 0)
        self.assertNotIsInstance(zero, bool)
        self.assertIs(flow_protocol.eval_expr("True or (1/0 > 0)", {}), True)
        self.assertIs(flow_protocol.eval_expr("False and totally_unknown_name", {}), False)

        self.assertEqual(flow_protocol.resolve_value("${params.name or '默认'}", {"params": {"name": "张三"}}), "张三")
        self.assertEqual(flow_protocol.resolve_value("${params.name or '默认'}", {"params": {"name": ""}}), "默认")

    def test_validate_params_explicit_none_nullable_vs_nonnullable(self):
        sch = {
            "type": "object",
            "properties": {
                "opt_nullable": {"type": ["string", "null"], "default": "DEF"},
                "req_nullable": {"type": ["string", "null"]},
                "plain": {"type": "string", "default": "DEF"},
            },
            "required": ["req_nullable"],
        }
        r = flow_protocol.validate_params(sch, {"opt_nullable": None, "req_nullable": None})
        self.assertTrue(r["ok"], r)
        self.assertIsNone(r["values"]["opt_nullable"])
        self.assertIsNone(r["values"]["req_nullable"])
        self.assertEqual(r["values"]["plain"], "DEF")

        r2 = flow_protocol.validate_params(sch, {"plain": None, "req_nullable": "ok"})
        self.assertFalse(r2["ok"], r2)
        self.assertNotIn("plain", r2["values"])

        sch_sens = {"type": "object", "properties": {"secret_token": {"type": "string", "sensitive": True}}}
        r3 = flow_protocol.validate_params(sch_sens, {"secret_token": None})
        self.assertFalse(r3["ok"], r3)
        self.assertNotIn("secret_token", r3["values"])

    def test_validate_flow_without_registry_uses_consistent_side_effect_default(self):
        doc = flow_protocol.new_flow_doc("无注册表静态校验默认值")
        doc["steps"] = [{
            "id": "s1", "type": "step", "name": "外部步骤", "tool": "some_external_tool",
            "args": {}, "critical": True, "on_error": {"action": "continue"}, "enabled": True,
        }]
        r = flow_protocol.validate_flow(doc)
        self.assertFalse(r["ok"], r)
        self.assertTrue(any("关键副作用步骤失败后不允许静默继续" in e for e in r["errors"]), r["errors"])

        doc2 = dict(doc, steps=[dict(doc["steps"][0], side_effect=False)])
        r2 = flow_protocol.validate_flow(doc2)
        self.assertFalse(any("关键副作用步骤失败后不允许静默继续" in e for e in r2["errors"]), r2["errors"])


class FlowBridgeSetParamDefsTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"DICTASCRIPT_HEADLESS_CHECK": "1"}))
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="ds_ocr_fp_")
        self.tmp = Path(self.tmp_obj.name)
        cfg = config.default_config()
        cfg.update(data_dir=str(self.tmp / "data"), double_esc=False, stop_hotkey="disabled")
        self.api = webui.DesktopWebApi(cfg, str(self.tmp / "settings.json"))
        for name in ("_win_show", "_rect", "_resolve_hwnd", "_sync_overlay_anchor", "_bubble"):
            self.enterContext(patch.object(self.api, name, return_value=None))
        self.enterContext(patch.object(webui, "_work_area_for_hwnd", return_value=None))

        def cleanup():
            fm = self.api._flow_mgr_existing()
            if fm is not None:
                try:
                    fm.close()
                except Exception:
                    pass
            self.api._shutdown()
            self.tmp_obj.cleanup()
        self.addCleanup(cleanup)

    def test_set_param_defs_rejects_missing_or_non_dict_parameters_atomically(self):
        path = str(self.tmp / "p.txt")
        doc = flow_protocol.new_flow_doc("参数定义保护测试")
        doc["inputs_schema"] = {
            "type": "object",
            "properties": {"target_path": {"type": "string", "title": "目标路径", "default": path, "minLength": 1}},
            "required": ["target_path"], "additionalProperties": False,
        }
        doc["param_ui"] = {"target_path": {"label": "目标路径", "ui": "text"}}
        doc["steps"] = [{"type": "step", "id": "s_write", "name": "写文件", "tool": "files_write",
                         "args": {"path": "${params.target_path}", "text": "hi"}, "enabled": True, "critical": True}]
        fm = self.api._flow_mgr()
        fm.confirm_cb = lambda p: True
        saved = fm.store.save_new(doc, registry=fm.registry)
        self.assertTrue(saved.get("ok"), saved)
        fid = saved["flow_id"]
        before = self.api.flow_get(fid)["flow"]
        v0 = before["version"]

        for extra in ({}, {"parameters": None}, {"parameters": "bad"}, {"parameters": [1]}, {"parameters": 123}):
            with self.subTest(payload=extra):
                r = self.api.flow_update(fid, json.dumps({"operations": [{"op": "set_param_defs", **extra}]}, ensure_ascii=False))
                self.assertFalse(r.get("ok"), r)
                self.assertEqual(r.get("error_code"), "E_INVALID_ARGS", r)
                cur = self.api.flow_get(fid)["flow"]
                self.assertEqual(cur["version"], v0)
                self.assertIn("target_path", (cur.get("inputs_schema") or {}).get("properties") or {})

        ok = self.api.flow_update(fid, json.dumps({"operations": [{"op": "set_param_defs", "parameters": {
            "target_path": {"type": "string", "label": "目标路径", "default": path, "required": True},
            "note": {"type": "string", "label": "备注"},
        }}]}, ensure_ascii=False))
        self.assertTrue(ok.get("ok"), ok)
        self.assertEqual(self.api.flow_get(fid)["flow"]["version"], v0 + 1)


if __name__ == "__main__":
    unittest.main()
