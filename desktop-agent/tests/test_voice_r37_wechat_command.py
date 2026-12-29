"""Pure, synthetic utterances; no interaction with WeChat or a desktop."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wechat_command import parse_command


class WeChatCommand(unittest.TestCase):
    def test_wechat_explicit(self):
        for text, title in [
            ("打开微信群聊「软件测试群」", "软件测试群"),
            ("帮我点开微信左侧的软件测试群", "软件测试群"),
            ("在微信里打开项目讨论组", "项目讨论组"),
            ("点开微信左边的「周末计划」", "周末计划"),
            ("请你，帮我把微信左侧的周末计划点开吧！", "周末计划"),
            ("麻烦你，在微信里帮我打开一下群聊：“QA 研发群（２）”，谢谢。", "QA 研发群（２）"),
            ("微信左边有一个软件交流群，你帮我点开它。", "软件交流群"),
            ("切换到微信左侧的会话『Team A-2』", "Team A-2"),
            ("在微信里打开下周计划群", "下周计划群"),
            ("打开微信里的2026群", "2026群"),
        ]:
            for active in (False, True):
                with self.subTest(text=text, active=active):
                    self.assertEqual(parse_command(text, wechat_active=active),
                                     {"action": "wechat_session", "name": title})

    def test_implicit_requires_active_wechat_and_a_session_cue(self):
        for text, title in [
            ("帮我点开左侧的春季研发群", "春季研发群"),
            ("帮我点开左边的项目讨论组", "项目讨论组"),
            ("帮我点开左边的周末计划", "周末计划"),
            ("帮我点开左侧的周末计划", "周末计划"),
            ("左边有个软件交流群帮我点开它", "软件交流群"),
            ("我左边的周末计划你帮我点开", "周末计划"),
            ("麻烦帮我点一下左边的“周末计划”吧，谢谢！", "周末计划"),
            ("请打开软件测试群", "软件测试群"),
            ("把左侧的项目讨论组打开一下", "项目讨论组"),
            ("点击左侧的软件测试群", "软件测试群"),
            ("打开左侧的：  软件测试群  。", "软件测试群"),
            ("帮我点开左边的那个叫软件测试群的群聊", "软件测试群"),
            ("左边有一个叫软件测试群的群聊帮我点开", "软件测试群"),
            ("左边有个叫「 软件测试群 」的群聊，帮我点开它！", "软件测试群"),
        ]:
            with self.subTest(text=text):
                self.assertIsNone(parse_command(text))
                self.assertEqual(parse_command(text, wechat_active=True),
                                 {"action": "wechat_session", "name": title})

    def test_location_and_existential_phrase_are_not_part_of_the_name(self):
        for text in [
            "左边的对话框有一个叫周末计划的，帮我点开",
            "左边的列表有一个叫周末计划的，帮我点开", "左边有个周末计划的，帮我点开",
            "帮我点开左侧有一个周末计划", "帮我点开左侧的有个周末计划", "帮我点开左边有个周末计划",
            "左侧有一个叫周末计划的，帮我点开它", "帮我点开左侧的列表里有一个叫「周末计划」的",
            *(f"左边的{scene}有一个叫周末计划的，帮我点开" for scene in
              ("位置", "上面", "栏目", "地方", "选项", "页面")),
        ]:
            with self.subTest(text=text):
                self.assertIsNone(parse_command(text))
                self.assertEqual(parse_command(text, wechat_active=True),
                                 {"action": "wechat_session", "name": "周末计划"})
        self.assertEqual(parse_command("微信左侧有个叫「有一个特别的」的，帮我点开"),
                         {"action": "wechat_session", "name": "有一个特别的"})
        self.assert_unhandled([
            "左边的其他窗口有一个叫周末计划的，帮我点开", "左边的列表有一个叫周末计划的，别点开",
            "左边的列表有一个叫周末计划的，帮我点开并发消息", "左边的列表有一个叫周末计划的",
        ])

    def test_ask_instead_of_guessing(self):
        for text in [
            "点开微信左边的群聊", "点开微信左侧的", "打开微信群聊", "打开微信左侧的那个群",
            "点开微信左侧的「」", "帮我点开左边的第一个群", "打开左侧的第２个会话",
            "帮我点开左边的那个", "点开左边的上一个群", "把左边的它打开",
            "打开微信左侧的最后一条会话", "点开微信左边最上面的那个群聊", "打开左边的所有群",
            "左边的列表有一个叫的，帮我点开", "帮我点开左侧的有个群聊",
        ]:
            with self.subTest(text=text):
                result = parse_command(text, wechat_active=True)
                self.assertEqual(set(result), {"action", "text"})
                self.assertEqual(result["action"], "ask")
                self.assertIn("请说完整群名", result["text"])
                if "微信" not in text:
                    self.assertIsNone(parse_command(text))

    def assert_unhandled(self, texts):
        for text in texts:
            for active in (False, True):
                with self.subTest(text=text, active=active):
                    self.assertIsNone(parse_command(text, wechat_active=active))

    def test_other_routes(self):
        self.assert_unhandled([
            "", "打开", "点开它", "打开微信", "请帮我打开微信吧！", "把微信打开", "打开浏览器",
            "打开周末计划", "点开「周末计划」", "点击左边的按钮", "打开左边的浏览器",
            "点开微信设置", "点开微信的通讯录", "点开微信小程序", "点开微信支付", "打开微信收藏",
            "打开微信朋友圈", "点开微信左侧的图标", "帮我打开微信的聊天记录", "点击左边的菜单",
            "点开右边的周末计划", "点开左边的「周末计划", "点开微信左边“周末计划」",
            "打开微信窗口", "打开微信电脑版", "打开微信的群聊列表", "打开微信右侧的周末计划", "打开对话框",
            "点击左边的链接", "点击左边", "打开左侧的开关", "点击左边的第一个按钮",
        ])

    def test_no_questions_negatives_or_narration(self):
        self.assert_unhandled([
            "不要打开微信左侧的软件测试群", "请别点开左边的测试群", "我不是让你点开微信测试群",
            "左边的周末计划你不要帮我点开", "在微信里不要打开项目讨论组", "难道要打开微信测试群？",
            "打开微信软件测试群？", "帮我点开微信左边的周末计划了吗", "点开微信左边的群聊是什么意思",
            "怎么打开微信左边的周末计划", "你刚才打开微信左边的周末计划", "点开微信测试群失败了",
            "软件交流群", "左侧有个软件交流群", "告诉我如何点开左边的群聊",
            "左边的群暂时不点开", "点开微信左边的群好不好", "微信无法打开", "微信可以打开",
        ])

    def test_no_search_send_or_multiple_actions(self):
        self.assert_unhandled([
            "在微信里搜索软件测试群", "搜索并打开微信软件测试群", "点开微信搜一下测试群",
            "给软件测试群发消息", "在微信里给项目讨论组发一句话", "点开微信软件测试群发个消息",
            "打开微信左边的周末计划发送消息", "帮我点开左边的项目讨论组说收到", "打开微信测试群并转发",
            "点开微信测试群然后回复好的", "点开微信左边的测试群，再关闭微信", "打开微信再点开测试群",
            "点开微信左侧的测试群和研发群", "点开微信左边的「软件测试群」「周末计划」",
            "点开微信左边的周末计划\n发消息", "点开左边的测试群、项目讨论组",
            "打开微信搜周末计划", "打开微信，发你好", "点开微信左边的周末计划发语音",
            "点开微信测试群或研发群", "打开微信里的测试群后发句你好",
        ])


if __name__ == "__main__":
    unittest.main()
