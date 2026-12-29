"""Exercise the real draw queue on an in-memory canvas, without Tk, Win32 or input."""
import ctypes
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import Mock, patch


# Load privately so the Win32 stub cannot leak into other suites' runtime imports.
source = Path(__file__).resolve().parents[2] / "src-python/rpa_backend/screen_overlay.py"
spec = importlib.util.spec_from_file_location("_duck_overlay", source)
overlay = importlib.util.module_from_spec(spec)
with patch.object(ctypes, "windll", create=True):
    spec.loader.exec_module(overlay)


class Canvas:
    def __init__(self):
        self.items = {}
        self.serial = 0

    def add(self, kind, points, style):
        self.serial += 1
        self.items[self.serial] = (kind, points, style)
        return self.serial

    def create_polygon(self, points, **style):
        return self.add("polygon", points, style)

    def create_line(self, *points, **style):
        return self.add("line", points, style)

    def create_oval(self, *points, **style):
        return self.add("oval", points, style)

    def delete(self, item):
        del self.items[item]


class DuckTests(unittest.TestCase):
    def setUp(self):
        self.manager = overlay._OverlayManager()
        self.manager.draw_canvas = Canvas()
        self.manager._canvas_wh = Mock(return_value=(1600, 1000))
        self.manager.root = Mock()
        self.clock = self.enterContext(patch.object(overlay, "time")).time
        self.clock.return_value = 100.0
        self.items = self.manager.draw_canvas.items

    def tearDown(self):
        self.assertEqual(self.manager.error, "")
        self.assertIsNone(self.manager.thread)
        self.assertEqual(overlay._USER32.mock_calls, [])

    def draw(self, **options):
        self.manager.enqueue(("draw", {"kind": "duck", **options}))
        self.manager._poll()
        self.assertEqual(self.manager.error, "")
        self.assertTrue(self.items)
        self.assertEqual(list(self.items), self.manager._draw_items)

    def test_duck_is_multicolour_vector_art_with_complete_cubic_paths(self):
        self.draw(size=320)
        fills = {style["fill"] for _, _, style in self.items.values()}
        # Yellow body, orange bill, dark eye and turquoise water, not a text fallback.
        self.assertTrue({"#ffe34c", "#ff9634", "#412a24", "#78def0"} <= fills)
        for kind, points, style in self.items.values():
            if kind != "oval":
                self.assertEqual(style["smooth"], "raw")
                self.assertEqual((len(points) - 2) % 6, 0)
                self.assertGreaterEqual(style["width"], 1)
            if kind == "polygon":
                self.assertEqual(points[:2], points[-2:])

    def test_normalized_anchor_and_uniform_scale_including_tiny_ducks(self):
        for size in (24, 72, 96, 240, 320, 900):
            with self.subTest(size=size):
                self.draw(x=625, y=470, size=size)
                for axis, center in enumerate((1000, 470)):
                    values = [v for _, points, _ in self.items.values() for v in points[axis::2]]
                    self.assertLessEqual(max(abs(v - center) for v in values), size / 2)
                    self.assertGreater(max(values) - min(values), size * .8)

    def test_clear_and_expiry_remove_all_layers_without_restarting(self):
        self.draw()
        self.manager._handle(("clear_draw",))
        self.assertFalse(self.items)
        self.assertEqual(self.manager._draw_expire, 0)
        self.draw(duration_ms=6500)
        self.clock.return_value = 106.49
        self.manager._poll()
        self.assertTrue(self.items)
        self.clock.return_value = 106.50
        self.manager._poll()
        self.assertFalse(self.items)
        self.assertEqual(self.manager.status()["draw_items"], 0)
