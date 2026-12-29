"""Literal, synthetic utterances only. No windows, accounts or model calls."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app_launch
from wechat_command import parse_active_session, parse_command


class ActiveSessionTests(unittest.TestCase):
    def test_unmarked_titles_require_the_bound_window_entry_point(self):
        for text, name in (
            ("帮我点开周末计划", "周末计划"), ("点开周报", "周报"),
            ("请你，帮我点开一下「QA 研发（２）」吧，谢谢！", "QA 研发（２）"),
            ("点开下周计划", "下周计划"), ("帮我把周末计划点开", "周末计划"),
            ("麻烦帮我点开 Team A-2。", "Team A-2"),
        ):
            with self.subTest(text=text):
                self.assertIsNone(parse_command(text))
                self.assertIsNone(parse_command(text, wechat_active=True))
                self.assertIsNone(app_launch.parse_command(text))
                self.assertEqual(parse_active_session(text), {"action": "wechat_session", "name": name})

    def test_marked_phrases_use_the_same_literal_name(self):
        for text, name in (
            ("请点击“软件测试群”", "软件测试群"), ("帮我打开项目讨论组", "项目讨论组"),
            ("微信里帮我点开周报", "周报"), ("在微信里，请帮我点开‘周末计划’", "周末计划"),
            ("帮我点开微信左侧的周末计划", "周末计划"),
        ):
            with self.subTest(text=text):
                expected = {"action": "wechat_session", "name": name}
                self.assertEqual(parse_active_session(text), expected)
                self.assertEqual(parse_command(text, wechat_active=True), expected)

    def test_no_lossy_name_cleanup_or_blanket_homograph_bans(self):
        for name in ("和平饭店", "和风", "王和平", "永不言弃", "不二", "特别行动", "别样时光",
                     "特别", "音乐吧", "小呀", "小啊", "啦啦啦", "谢谢", "小组谢谢你", "音乐 吧", "研发群", "Team  A-02"):
            with self.subTest(name=name):
                expected = {"action": "wechat_session", "name": name}
                self.assertEqual(parse_active_session("帮我点开" + name), expected)
                self.assertEqual(parse_command("微信里帮我点开" + name), expected)
        self.assertEqual(parse_active_session("点开“朋友和同事”"),
                         {"action": "wechat_session", "name": "朋友和同事"})

    def assert_rejected(self, phrases):
        for text in phrases:
            with self.subTest(text=text):
                self.assertIsNone(parse_active_session(text))
                self.assertIsNone(parse_command(text, wechat_active=True))

    def test_no_generic_open_click_or_unspecified_target(self):
        self.assert_rejected((
            "打开周末计划", "帮我打开周末计划", "打开某应用", "打开应用商店", "点击保存", "请点击资料",
            "点一下周报", "进入周报", "切换到周报", "点开", "点开它", "点开这个", "点开第二个", "点开“”",
            "点开“周报」", "点开***", "点开那个人", "点开周报\n发消息", "帮我点开" + "名" * 160, "", None, 123,
        ))

    def test_no_apps_or_ui_controls(self):
        for target in (
            "微信", "我的微信", "电脑版微信", "WeChat", "微信窗口", "Chrome", "谷歌浏览器", "Microsoft Edge",
            "浏览器", "记事本", "计算器", "画图", "画板", "画布", "资源管理器", "任务栏中的浏览器",
            "微信设置", "通讯录", "发现", "视频号", "朋友圈", "小程序", "收藏", "文件夹", "菜单", "登录",
            "右上角", "右侧的周报", "确认", "返回", "保存", "下一步", "搜索框", "链接", "头像", "发送按钮",
            "新建聊天图标", "微信聊天记录", "微信的主窗口", "搜索聊天记录", "C:\\app.exe", "https://example.org",
            "微信聊天窗口", "好友列表", "加号", "更多选项", "应用商店", "地址栏", "文件管理器", "退出登录",
        ):
            self.assert_rejected(("帮我点开" + target, "微信里点开“" + target + "”"))

    def test_no_zoom_text_or_window_controls(self):
        self.assert_rejected((
            "放大微信", "帮我把微信放大", "帮我放大微信窗口", "把微信最大化", "帮我还原微信", "放大文字",
            "点开微信并最大化", "点开微信放大", "帮我点开微信全屏", "点开微信窗口再放大", "点开微信还原",
            "点开微信缩小一点", "点开字号", "点开字幕", "点开文字放大一点", "点开微信字体", "把字放大一点", "点开微信字大点",
        ))

    def test_no_questions_negation_search_send_payment_or_extra_steps(self):
        self.assert_rejected((
            "不要帮我点开周报", "请别点开周报", "先不点开周报", "我不是让你点开周报", "能不能帮我点开周报",
            "点开周报？", "点开周报?", "帮我点开周报了吗", "点开周报好不好", "点开周报可以吗", "怎么点开周报",
            "点开周报失败了", "点开周报不要发消息", "帮我搜一下周报", "点开微信搜周报", "点开周报查找小明",
            "点开周报发送消息", "点开周报发个消息", "点开周报发你好", "点开周报给小明发文字", "点开周报后回复",
            "点开周报发红包", "点开微信支付", "点开周报转账", "点开收款", "点开钱包", "点开周报，发消息",
            "点开张三和李四", "点开测试群和研发群", "点开周报或日报", "点开周报再打开设置", "点开周报然后截图",
            "点开周报并复制", "点开周报，关闭窗口", "点开“周报”转发", "点开周报、日报", "点开周报后读消息",
            "点开周报发早安", "点开周报看一下", "点开周报给他打电话", "点开周报语音通话", "点开周报转个账",
            "点开周报告诉他收到", "点开周报回一句", "点开周报好嘛", "点开周报还有日报", "点开周报退出",
        ))


class WeChatLaunchTests(unittest.TestCase):
    def test_spoken_variants_respect_existing_activation_constraints(self):
        for text, activate_only in (
            ("帮我去点开微信", False), ("帮我来点开微信", False), ("帮我打点开微信", False),
            ("帮我点点开微信", False), ("帮我把微信点开", False), ("请你帮我去点开一下微信吧！", False),
            ("帮我来点开任务栏里的微信", True), ("帮我去点开最小化的微信窗口", True),
        ):
            with self.subTest(text=text):
                self.assertEqual(app_launch.parse_command(text),
                                 {"action": "app_launch", "app": "wechat", "activate_only": activate_only})
                self.assertIsNone(parse_active_session(text))
                self.assertIsNone(parse_command(text, wechat_active=True))

    def test_no_ambiguous_click_arbitrary_repair_or_extra_action(self):
        for text in (
            "点击微信", "帮我点击微信", "帮我点微信", "帮我去点击微信", "帮我打点击微信", "帮我点点击微信",
            "帮我去点开微信？", "请不要帮我点点开微信", "能不能帮我来点开微信", "帮我去点开微信再发消息",
            "帮我打点开微信支付", "帮我点点开微信小程序", "帮我去点开微信.exe", "帮我把微信点开并最大化",
            "帮我来点开周报", "帮我去点开Chrome", "帮我去点开浏览器", "帮我打点开画图", "帮我来去点开微信",
        ):
            with self.subTest(text=text):
                self.assertIsNone(app_launch.parse_command(text))


if __name__ == "__main__":
    unittest.main()
