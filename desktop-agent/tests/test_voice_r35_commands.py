"""Pure parser and schema tests: every display dimension and position is synthetic."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from actions import norm_to_px, validate_action
from pointer_commands import parse_command


class PointerCommands(unittest.TestCase):
    size = (3840, 2160)
    pos = (1213, 619)

    def parse(self, text, kind, position=pos, size=size):
        result = parse_command(text, size, position)
        self.assertIsNotNone(result, text)
        self.assertEqual(kind, result["action"], text)
        validate_action(result)
        return result

    def test_screen_landmarks(self):
        for text, xy in [
            ("鼠标移到屏幕中间", (500, 500)), ("移动鼠标到屏幕中央", (500, 500)),
            ("把你的鼠标移动到左上角", (0, 0)), ("请你帮我把指针挪到屏幕的右上角吧！", (1000, 0)),
            ("麻烦你，把助手指针移至左下角，谢谢。", (0, 1000)), ("将鼠标指针放到右下角", (1000, 1000)),
            ("移动你的鼠标到屏幕的正中心", (500, 500)), ("Move your pointer to the top right corner.", (1000, 0)),
        ]:
            with self.subTest(text=text):
                a = self.parse(text, "move", None)
                self.assertEqual((a["x"], a["y"]), xy)

    def test_pixels_are_not_normalized_input_or_truncated_output(self):
        for text, xy in [
            ("把鼠标移动到 400，300", (400, 300)), ("鼠标移动到坐标（４００， ３０１）", (400, 301)),
            ("请把鼠标移到四百、三百零一", (400, 301)), ("移动指针到X=1213, Y=619", self.pos),
            ("把鼠标移到 3839 2159", (3839, 2159)), ("move the mouse to 0, 0", (0, 0)),
        ]:
            with self.subTest(text=text):
                a = self.parse(text, "move")
                self.assertEqual(norm_to_px(a["x"], a["y"], self.size), xy)
                for key, px, extent in zip(("x", "y"), xy, self.size):
                    self.assertAlmostEqual(a[key], px * 1000 / (extent - 1))

    def test_move_relative_to_assistant_or_center(self):
        for text, origin, xy in [
            ("鼠标向右移一百像素", self.pos, (1313, 619)), ("鼠标向右移一百像素", None, (2020, 1080)),
            ("把鼠标移到右边一点", self.pos, (1233, 619)), ("你的指针往上挪一小点儿", self.pos, (1213, 599)),
            ("你自己的鼠标往下移动一点点", self.pos, (1213, 639)),
            ("指针左移二十九个像素", self.pos, (1184, 619)), ("鼠标向下移动 1 px", self.pos, (1213, 620)),
            ("move your mouse right 1 pixel", (0, 0), (1, 0)),
        ]:
            with self.subTest(text=text, origin=origin):
                a = self.parse(text, "move", origin)
                self.assertEqual(norm_to_px(a["x"], a["y"], self.size), xy)

    def test_click_here_never_defaults_to_system_cursor(self):
        for text, button, clicks in [
            ("点击这里", "left", 1), ("在这里双击", "left", 2), ("用你的鼠标右击这里", "right", 1),
            ("右键点击鼠标当前位置", "right", 1), ("请在此处中键单击", "middle", 1),
            ("double-click here", "left", 2), ("right click here", "right", 1),
        ]:
            with self.subTest(text=text):
                a = self.parse(text, "click")
                self.assertEqual((a["button"], a["clicks"]), (button, clicks))
                self.assertEqual(norm_to_px(a["x"], a["y"], self.size), self.pos)
                self.assertIn("指针", self.parse(text, "ask", None)["text"])

    def test_explicit_click_and_drag_endpoints(self):
        click = self.parse("点击坐标 10，20", "click", None)
        self.assertEqual(norm_to_px(click["x"], click["y"], self.size), (10, 20))
        for text, origin, start, end in [
            ("把这里拖到右下角", self.pos, self.pos, (3839, 2159)),
            ("从当前指针位置拖动到坐标400，300", self.pos, self.pos, (400, 300)),
            ("用鼠标从 1，2 拖拽到 7，8", None, (1, 2), (7, 8)),
            ("drag from here to the top left", self.pos, self.pos, (0, 0)),
        ]:
            with self.subTest(text=text):
                a = self.parse(text, "drag", origin)
                self.assertEqual(norm_to_px(a["x"], a["y"], self.size), start)
                self.assertEqual(norm_to_px(a["x2"], a["y2"], self.size), end)
        self.assertIn("指针", self.parse("把这里拖到右下角", "ask", None)["text"])
        self.assertIsNone(parse_command("把这里拖到屏幕中央", self.size, (1920, 1080)))

    def test_scroll_mentions_pointer_and_has_bounded_amount(self):
        for text, direction, amount in [
            ("用你的鼠标往下滚三格", "down", 3), ("鼠标滚轮往上滚动十行", "up", 10),
            ("指针向左滚动", "left", 3), ("use your mouse to scroll right 2 steps", "right", 2),
        ]:
            with self.subTest(text=text):
                a = self.parse(text, "scroll")
                self.assertEqual((a["direction"], a["amount"]), (direction, amount))
                self.assertEqual(norm_to_px(a["x"], a["y"], self.size), self.pos)
                self.assertEqual(self.parse(text, "scroll", None),
                                 {"action": "scroll", "direction": direction, "amount": amount})
        self.parse("用鼠标在这里往上滚一格", "ask", None)

    def test_out_of_bounds_requests_explanation_never_clamps(self):
        for text, origin in [
            ("鼠标移到3840，500", None), ("点击100，2160", None), ("把鼠标移到负一，零", self.pos),
            ("鼠标左移1像素", (0, 0)), ("鼠标向下移一点", (1, 2159)), ("拖动这里到1，2160", self.pos),
            ("把这里拖到-1, 3", self.pos), ("点击这里", (5000, 10)), ("鼠标向左移动1像素", (3840, 0)),
        ]:
            with self.subTest(text=text):
                ask = self.parse(text, "ask", origin)
                self.assertEqual(set(ask), {"action", "text"})
                self.assertIn("屏幕", ask["text"])

    def test_only_explicit_single_commands(self):
        for text in [
            "", "移动", "移动鼠标", "移动窗口", "窗口往右挪一点", "向右移一点", "移动小球", "把小球移到左上角",
            "移动鼠标到微信", "点击保存", "点击微信", "用鼠标点击这里的保存按钮", "点击这里并付款", "用鼠标删除这里",
            "不要点击这里", "别动鼠标", "请不要把鼠标移到屏幕中央", "鼠标不要向下滚", "别用鼠标滚动", "取消点击这里",
            "鼠标向右移一百像素再点击这里", "鼠标向右移一下一下", "点击这里，点击这里", "在这里双击并发送", "先移动鼠标到右上角再往下滚",
            "点击这里？", "在这里双击是什么意思", "怎么把鼠标移动到左上角？", "移动个鼠标就跳个确认", "你没把鼠标移到左上角",
            "移动鼠标到屏幕中间了吗", "告诉我怎么点击这里", "鼠标移到左上角失败了", "刚才你点击这里", "你能移动鼠标吗",
            "点击", "点一下", "双击鼠标", "鼠标点那个", "拖到右下角", "把这里拖到微信", "这里拖到这里",
            "向下滚动", "往上滚三格", "scroll down 3", "鼠标滚动", "鼠标往下滚0格", "鼠标往下滚十一格",
            "鼠标向右移一百二像素", "鼠标向右移二三像素", "鼠标向左移0像素", "移动鼠标到400", "移动鼠标到1,2,3",
            "don't click here", "why did you click here", "move window to the center", "click send", "double click here and save",
        ]:
            for position in (None, self.pos):
                with self.subTest(text=text, position=position):
                    self.assertIsNone(parse_command(text, self.size, position))


if __name__ == "__main__":
    unittest.main()
