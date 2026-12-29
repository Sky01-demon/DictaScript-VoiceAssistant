"""Recognize a request to open one named WeChat session. No UI or history access."""
from __future__ import annotations

import re

from app_launch import is_app_target, parse_command as parse_app_command


# Both verb-first and object-first speech are common. Only consume fillers at
# grammatical boundaries; never normalize or search for a substring of a title.
_LEAD_IN = re.compile(
    r"^(?:[嗯呃哦][ ,，]*)?(?:[你您]好[ ,，。!！]*)?"
    r"(?:(?:这么想[ ,，]*)?那(?:么)?[ ,，]*(?=你|请|麻烦|帮我|给我|替我))?"
)
_POLITE = r"(?:(?:请你?|麻烦你?|劳驾|你|帮我|帮忙|替我|给我|现在|直接|嗯|呃)[\s,，]*){0,5}"
_OPEN = r"(?P<verb>点开|打开|点击|点一下|切换到|切到|进入|选中)(?:一下|下(?=微信|左边|左侧|$))?"
_SCOPE = re.compile(
    r"(?:[在从]?(?:我的?)?(?P<wx>微信)(?:里面?|中|内)?的?[\s,，:：]*)?"
    r"(?:[在从]?(?:我的?)?(?P<left>左(?:侧|手?边))(?:的?(?:会话列表|聊天列表))?"
    r"(?:里面?|中)?的?[\s,，:：]*)?"
)
_VERB_FIRST = re.compile(rf"{_POLITE}{_OPEN}[\s,，]*(?P<target>.*)")
_OBJECT_FIRST = re.compile(
    rf"(?P<ba>[把将]?)(?P<target>.+?)[\s,，]*{_POLITE}{_OPEN}(?:它)?"
)
# Strip the same location and 有一个…的 frame in either word order. Do not
# discard arbitrary words before 有, or strip a final 的 from a literal name.
_PRESENT = re.compile(
    r"(?:(?:对话框|列表|位置|上面|栏目|地方|选项|页面|区域|侧栏|栏位|窗口)(?:里面?|中|上)?[\s,，]*)?"
    r"有一?个\s*(.*?)的?"
)
_QUOTES = {"「": "」", "『": "』", "“": "”", "‘": "’", "《": "》", '"': '"', "'": "'"}
_LABEL = re.compile(r"(?:群聊|会话|聊天窗口|对话框|(?:群|聊天)(?=[：:「『“‘《\"']))[\s:：]*")
_DIALOG_SUFFIX = re.compile(r"的 *(?:对话框|聊天窗口) *[吧呀啊啦]?(?:谢谢你?|麻烦了)?$")
_CALLED = re.compile(r"(?:[那这一]个)?(?:名叫|叫做?)[\s:：]*(.*?)(?:的(?:群聊?|讨论组|会话))?")
_GROUP = re.compile(r"(?:群聊?|讨论组)$")

# A title slot is not a second instruction, an account feature, or a UI control.
# Check these before accepting even a quoted title. In particular 发 by itself
# is not a send verb in names such as 研发群.
_NOT_TITLE = re.compile(
    r"[，,。；;、！？?!\"'“”‘’「」『』《》:：]|[没勿]|不(?:要|是|用|需|想|能|可|准|许|行|好|对|了|存在)|"
    r"(?<!特)别(?:再|去|给|帮|动|点|的|$)|不$|取消|禁止|难道|无法|怎么|如何|能否|可否|是否|可以$|"
    r"[吗呢么嘛]|哪里|为啥|啥意思|失败|了$|然后|接着|顺便|同时|再|并|或|还是|以及|还有|帮我|帮忙|替我|给我|"
    r"打开|点开|点击|点一下|切换|切到|选中|进入|启动|关闭|关机|重启|按下|搜|找|查询|查看|输入|回车|删除|"
    r"转发|回复|私聊|说|复制|粘贴|保存|下载|清空|刷新|"
    r"发(?:送|给|到|出|消息|信息|一|个|条|句|文字|图片|文件|语音|视频|红包|你好|早安|收到|谢谢|[早晚]上好|微信)|"
    r"(?:给|跟|向).*(?:发|写|转)|后(?:发|写|打|转|看|读|去)|告诉|回(?:一句|个)|打字|看一下|"
    r"打.{0,3}电话|通话|开视频|加好友|扫码|退出|转(?:个?[账帐]|钱|\d+元)|打款|"
    r"(?:群聊?|讨论组|会话)(?:发|里|中|给|后|跟)|^(?:右边|右侧|右上|左上|右下|左下)"
)
_OTHER_UI = re.compile(
    r"按钮|图标|菜单|工具栏|任务栏|选项|链接|开关|输入框|设置|通讯录|小程序|支付|钱包|收款|付款|红包|"
    r"朋友圈|视频号|扫一扫|聊天记录|群公告|群成员|群管理|浏览器|资源管理器|计算器|记事本|"
    r"放大|缩小|调[大小]|变[大小]|[大小]一?点|缩放|最[大小]化|全屏|还原|恢复|窗口|字号|字体|字幕|"
    r"界面|侧栏|控件|鼠标|指针|按键|快捷键|右键|双击|单击|滚动|拖动|截图|通知栏|状态栏|开始栏|坐标|"
    r"^(?:桌面|屏幕|电脑|系统)(?:上面?|里|中|的|左|右|下)|"
    r"^(?:这个|那个)?(?:微信|收藏夹?|服务|发现|文件|好友|(?:好友|联系人|聊天|会话|群聊|消息)?列表|公众号|主页|首页|"
    r"登录|电脑版|网页版|客户端|应用(?:商店|程序)?|软件|程序|账号|二维码|看一看|工作台|加号|新建群聊|"
    r"系统|屏幕|画面|开始|电源|注销|锁屏|控制面板|任务管理器|显示桌面|终端|Windows|"
    r"此处|(?:现在|当前)的?位置|(?:个人)?资料卡?|聊天信息|详情|完成|同意|拒绝|允许|继续|[上下]一页|编辑|展开|收起|"
    r"确认|确定|返回|下一步|更多|新建|发送|消息|文本|文字|图片|视频|头像|对话框|[吧呀啊啦]|"
    r"桌面|网页|主?页面|网址|地址栏|文件夹|文件管理器|回收站|此电脑|字符映射表?|企业微信|钉钉|飞书|QQ|WPS|Word|Excel|"
    r"calc(?:ulator)?|notepad|explorer|charmap|mspaint|search|send|settings|ok)(?:键|一下|[吧呀啊啦]|谢谢你?)?$|"
    r"[/\\&|<>]|\.(?:exe|com|bat|cmd|lnk|txt|pdf|xlsx?|docx?|pptx?)$", re.I
)
_NUMBER = r"[\d零〇一二两三四五六七八九十百]+"
_UNNAMED = re.compile(
    r"它|他们|它们|这里|那里|左边|左侧|群名|会话名称|[这那]个人|另一个(?:群聊?|会话)?|"
    r"(?:最?[上下]面?|最近|最新|刚才|当前|置顶|未读|最后|倒数)?的?"
    rf"(?:[这那某哪]|任意|随便|所有|全部)?(?:第{_NUMBER}|{_NUMBER}(?=[个条行号])|几)?"
    r"(?:个|条|行|号|些)?的?(?:群聊?|群组|聊天群|讨论组|会话|聊天|聊天窗口|对话框|联系人|好友)?"
)


def parse_command(text: str, *, wechat_active: bool = False) -> dict | None:
    """Return a literal session name, ask for one, or leave the original route alone."""
    return _find_group(text, wechat_active=wechat_active) or _parse(text, wechat_active=wechat_active, bare_open=False)


def parse_active_session(text: str) -> dict | None:
    """Only after binding a WeChat work window, allow bare 点开/点击 + name."""
    return _find_group(text, wechat_active=True) or _spoken_group(text) or _parse(text, wechat_active=True, bare_open=True)


_FIND_GROUP = re.compile(
    rf'{_POLITE}(?P<scope>在?微信(?:里|中|内)?)?找到(?:一下)?(?P<app>微信(?:里|中|内)?的?)?'
    r'(?:(?:群聊|聊天群)[：:]?\s*(?P<label>.+)|(?P<name>.+?)(?:这个|那个|的)?(?:聊天群|群聊))'
)


def _find_group(text: str, *, wechat_active: bool) -> dict | None:
    """Only the local, exact-title selector; never turn this into a search or send."""
    if not isinstance(text, str) or '找到' not in text or len(text) > 160 or not text.isprintable():
        return None
    m = _FIND_GROUP.fullmatch(text.strip().rstrip('。！! '))
    if not m or not (m['scope'] or m['app'] or wechat_active):
        return None
    title = (m['label'] or m['name']).strip()
    if title[:1] in _QUOTES and title.endswith(_QUOTES[title[0]]):
        title = title[1:-1].strip()
    if len(title) >= 2 and _parse('点开' + title, wechat_active=True, bare_open=True) == {
            'action': 'wechat_session', 'name': title}:
        return {'action': 'wechat_session', 'name': title}
    return {'action': 'ask', 'text': '请单独说出完整的群聊名称，暂未切换会话。'}


def names_wechat(text: str, candidate: dict) -> bool:
    """Require an explicit app scope, never 微信 inside a quoted chat title."""
    if '微信' not in text or candidate.get('action') != 'wechat_session':
        return False
    if parse_command(text) == candidate:
        return True
    # The spoken form is also accepted with no app name. Every clause must
    # have an explicit scope to authorize changing foreground applications.
    parts = re.split('[，,]', text.strip().rstrip('。.!！ '))
    return bool(_spoken_group(text) == candidate and all(
        (m := _SPOKEN_GROUP.fullmatch(p.strip())) and m['wx']
        for p in parts
    ))


_SPOKEN_GROUP = re.compile(
    r'(?:现在|先|再|你|请你?|帮我|把我|给我|麻烦你?){0,6}'
    r'(?:点击|点开|点一下|点到|切换到|切到|进入|打开|点|开)(?:嗯|呃)?'
    r'(?:(?P<wx>微信)(?:里面?|中)?的?)?(?:左(?:边|侧)的?)?'
    r'(?:最上面(?:的)?)?(?P<title>.+?)(?:最上面(?:的)?)?(?:这|那)个群(?:聊|里)[啊呀吧啦]?'
)


def _spoken_group(text: str) -> dict | None:
    """'点 X 那个群聊' names X, not a row number or an arbitrary pixel.

    Only consume a complete framing clause. If ASR duplicated it, both
    clauses must independently name the exact same session. A conflicting
    or incomplete selection is a request to clarify, never a cloud click.
    """
    if not isinstance(text, str) or not text.isprintable() or len(text) > 160:
        return None
    s = text.strip().rstrip('。.!！ ')
    parts = re.split(r'[，,]', s)
    if len(parts) > 2:
        return None
    matches = [_SPOKEN_GROUP.fullmatch(part.strip()) for part in parts]
    if not all(matches):
        return None
    names = [m['title'].strip() for m in matches]
    # Reuse all the original name, command, application and UI exclusions.
    # Do not normalize a candidate a second time: it must round-trip literally.
    actions = [_parse('点开' + n, wechat_active=True, bare_open=True) for n in names]
    if (any(n != names[0] for n in names) or any(len(n) < 2 or len(n) > 60 or
            re.search(r'最上面|第[一二三四五六七八九十\d]+个|另一个|[这那]个群|点到|(?:先|再)?帮我', n)
            or a != {'action':'wechat_session','name':n} for n, a in zip(names,actions))):
        return {'action':'ask', 'text':'请说完整群名或会话名称，我不会按位置猜选。'}
    return actions[0]


def _parse(text: str, *, wechat_active: bool, bare_open: bool) -> dict | None:
    if not isinstance(text, str) or not text or len(text) > 160 or not text.isprintable():
        return None
    if '前' in text and parse_app_command(text):
        return None
    s = _LEAD_IN.sub("", text.strip().rstrip("。.!！~～，, "))
    # Unseparated final particles can be literal (e.g. 音乐吧). Only a
    # separator, closing quote or final verb establishes a speech boundary.
    s = re.sub(r"(?:[,，]|(?<=[」』”’》\"'])) *(?:谢谢你?|麻烦了)$", "", s).rstrip()
    s = re.sub(r"(?:[,，]|(?<=[」』”’》\"'])|(?<=[点打]开)) *[吧呀啊啦]$", "", s)
    polite = re.match(_POLITE, s)
    s = s[polite.end():]
    outer = _SCOPE.match(s)
    rest = s[outer.end():]
    command = _VERB_FIRST.fullmatch(rest)
    if command:
        target = command["target"].strip()
        if target.startswith(("了", "过", "的是")):
            return None  # 你点开了… / 点击过… are reports, not imperatives.
        # ASR may omit the comma before this exact aside. Require a direct
        # request before the verb, never an incidental 帮我 in the title.
        if target.endswith("看到没有") and re.search(r"帮我|请|麻烦|替我|给我", polite[0] + rest[:command.start("verb")]):
            target = target.removesuffix("看到没有").rstrip(" ,，")
    else:
        command = _OBJECT_FIRST.fullmatch(rest)
        if not command or not (outer["left"] or command["ba"]):
            return None
        target = command["target"].strip()

    if is_app_target(target):
        return None
    inner = _SCOPE.match(target)
    wx = outer["wx"] or inner["wx"]
    left = outer["left"] or inner["left"]
    if not wx and not wechat_active:
        return None
    target = target[inner.end():].strip()
    if not target and not (left and (wx or s.endswith("的"))):  # Leave 打开微信 to the app launcher.
        return None

    present = _PRESENT.fullmatch(target) if left else None
    if present:
        target = present[1].strip()
    elif left and target[:1] not in _QUOTES and re.search(r"有一?个", target):
        return None  # Unknown location or extra clause, not a session name.
    # These frames must be outside quotes. “那个夏天” is a literal title;
    # 那个“夏天” names 夏天. Never shorten an unresolved 那个人 to 人.
    target = _DIALOG_SUFFIX.sub("", target).rstrip()
    if target.startswith("那个") and not _UNNAMED.fullmatch(target.replace(" ", "")):
        target = target[2:].lstrip()
    label = _LABEL.match(target)
    if label:
        target = target[label.end():].strip()
        if not target and label[0].startswith(("对话框", "聊天窗口")):
            return None  # Bare 对话框/聊天窗口 is a UI request, not a name.
    called = _CALLED.fullmatch(target)
    if called:
        target = called[1].strip()
    quoted = target[:1] in _QUOTES
    if quoted:
        if len(target) < 2 or target[-1] != _QUOTES[target[0]]:
            return None
        target = target[1:-1].strip()
    compact = target.replace(" ", "")
    marked = wx or left or (label and label[0].startswith("群")) or _GROUP.search(compact)
    if not marked and not (bare_open and command["verb"] in ("点开", "点击")):
        return None
    if _NOT_TITLE.search(compact) or _OTHER_UI.search(compact) or is_app_target(compact):
        return None
    # 和 can also be part of a name. Reject likely unquoted lists without
    # splitting them, but keep e.g. 和平饭店 and quoted titles intact.
    if not quoted and re.search(r"(?:群聊?|讨论组|会话)和|.{2,}和.{2,}|^[A-Za-z0-9]和.|.和[A-Za-z0-9]$", compact):
        return None
    if _UNNAMED.fullmatch(compact):
        if not marked:
            return None
        return {"action": "ask", "text": "请说完整群名或会话名称，我只会点开微信左侧的一个会话。"}
    if not any(c.isalnum() for c in compact):
        return None
    return {"action": "wechat_session", "name": target}
