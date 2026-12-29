#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Pure unit tests for the strict branching resolver & HWND-derived AutomationId cleanup."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPO = ROOT.parent
for p in (ROOT, REPO / "src-python"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from rpa_backend import uia  # noqa: E402


class Fake:
    def __init__(self, ct="Pane", name="", aid="", cls="WindowsForms10.Window.8", hwnd=0, children=None, rid=0):
        self.ControlTypeName = ct + "Control"
        self.Name = name
        self.AutomationId = aid
        self.ClassName = cls
        self.NativeWindowHandle = hwnd
        self._children = children or []
        self._rid = rid

    def GetChildren(self):
        return self._children

    def GetRuntimeId(self):
        return (self._rid,)


class StrictResolverTests(unittest.TestCase):
    def test_strict_empty_path_rejected(self):
        root = Fake("Window", "T", "", cls="WindowsForms10.Window.8", rid=0, children=[])
        with self.assertRaises(uia.UiaError) as cm:
            uia._resolve_from_window(root, {"window": {"hwnd": 1}, "path": [], "strict": True})
        self.assertEqual(cm.exception.code, "invalid_args")

    def test_path_level_clears_hwnd_derived_aid_only(self):
        pane = Fake("Pane", "", "6161240", hwnd=6161240)
        lv = uia._path_level(pane, 0)
        self.assertEqual(lv["automationId"], "")
        # real fixed numeric Win32 control id is preserved (does not equal its window handle)
        real = Fake("Button", "OK", "15", cls="Button", hwnd=999)
        self.assertEqual(uia._path_level(real, 1)["automationId"], "15")

    def _window_with_two_panes(self):
        # Two identical Pane shells (same type/class/name after HWND-aid cleanup).
        leaf_a = Fake("Edit", "内容", "txtA", cls="WindowsForms10.EDIT", rid=11)
        leaf_b = Fake("Edit", "内容", "txtA", cls="WindowsForms10.EDIT", rid=12)
        leaf_other = Fake("Edit", "其他", "txtB", cls="WindowsForms10.EDIT", rid=13)
        pane1 = Fake("Pane", "", "", rid=1, children=[leaf_a, leaf_other])
        pane2 = Fake("Pane", "", "", rid=2, children=[leaf_b])
        root = Fake("Window", "T", "", cls="WindowsForms10.Window.8", rid=0, children=[pane1, pane2])
        return root

    def desc(self, **leaf):
        return {"window": {"hwnd": 1, "title": "T"}, "strict": True,
                "path": [{"controlType": "Pane", "name": "", "automationId": "", "className": "WindowsForms10.Window.8", "index": 0},
                         {"controlType": "Edit", "name": "内容", "automationId": "txtA", "className": "WindowsForms10.EDIT", "index": 0}]}

    def test_intermediate_ambiguity_ok_if_unique_final_leaf(self):
        # Same final leaf reachable under both identical Panes by strict fields → final count 2 → ambiguous.
        root = self._window_with_two_panes()
        with self.assertRaises(uia.UiaError) as cm:
            uia._resolve_from_window(root, self.desc())
        self.assertEqual(cm.exception.code, "ambiguous_element")

    def test_branch_expansion_finds_unique_leaf_under_second_pane(self):
        # Only pane2 has the only matching leaf → branching finds it (old code stopped at ambiguous pane).
        leaf = Fake("Edit", "内容", "txtA", cls="WindowsForms10.EDIT", rid=21)
        other = Fake("Edit", "其他", "txtZ", cls="WindowsForms10.EDIT", rid=22)
        pane1 = Fake("Pane", "", "", rid=1, children=[other])
        pane2 = Fake("Pane", "", "", rid=2, children=[leaf])
        root = Fake("Window", "T", "", cls="WindowsForms10.Window.8", rid=0, children=[pane1, pane2])
        got = uia._resolve_from_window(root, self.desc())
        self.assertIs(got, leaf)

    def test_missing_leaf_with_two_identical_panes_is_not_found_not_index_guess(self):
        a = Fake("Button", "删除", "btnDanger", cls="Button", rid=31)
        b = Fake("Button", "删除", "btnDanger", cls="Button", rid=32)
        pane1 = Fake("Pane", "", "", rid=1, children=[a])
        pane2 = Fake("Pane", "", "", rid=2, children=[b])
        root = Fake("Window", "T", "", cls="WindowsForms10.Window.8", rid=0, children=[pane1, pane2])
        d = {"window": {"hwnd": 1, "title": "T"}, "strict": True,
             "path": [{"controlType": "Pane", "name": "", "automationId": "", "className": "WindowsForms10.Window.8", "index": 0},
                      {"controlType": "Button", "name": "写入文件", "automationId": "btnWrite", "className": "Button", "index": 0}]}
        with self.assertRaises(uia.UiaError) as cm:
            uia._resolve_from_window(root, d)
        self.assertEqual(cm.exception.code, "element_not_found")

    def test_strict_ignores_index_for_leaf_order_change(self):
        leaf = Fake("Edit", "内容", "txtA", cls="WindowsForms10.EDIT", rid=41)
        extra = Fake("Edit", "别的", "txtOther", cls="WindowsForms10.EDIT", rid=42)
        pane = Fake("Pane", "", "", rid=1, children=[extra, leaf])  # recorded index 0, now at 1
        root = Fake("Window", "T", "", cls="WindowsForms10.Window.8", rid=0, children=[pane])
        d = {"window": {"hwnd": 1, "title": "T"}, "strict": True,
             "path": [{"controlType": "Pane", "name": "", "automationId": "", "className": "WindowsForms10.Window.8", "index": 0},
                      {"controlType": "Edit", "name": "内容", "automationId": "txtA", "className": "WindowsForms10.EDIT", "index": 0}]}
        self.assertIs(uia._resolve_from_window(root, d), leaf)


if __name__ == "__main__":
    unittest.main(verbosity=2)
