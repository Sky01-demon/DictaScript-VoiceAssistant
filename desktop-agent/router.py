"""Fast local command router — mirrors Opensky's two-tier idea.

Simple deterministic commands (scroll / open allowlisted app / type / key /
common hotkeys / wait) are handled entirely on-device: **no screenshot, no
vision model**.  Only requests that genuinely need to see the screen fall
through to the local VLM route.
"""
from __future__ import annotations

import math
import re
from typing import Any
from urllib.parse import quote, urlsplit

from lazy_imports import LazyModule

# Phase 5: heavy shortcut modules resolve on first use (explicit imports live in
# lazy_imports.load_module so Nuitka still compiles them into the engine).
_actions_mod = LazyModule("actions")
app_launch = LazyModule("app_launch")
browser_tab = LazyModule("browser_tab")
browser_scroll = LazyModule("browser_scroll")
browser_reviews = LazyModule("browser_reviews")
assistant_motion = LazyModule("assistant_motion")
page_export = LazyModule("page_export")
product_batch = LazyModule("product_batch")
pointer_commands = LazyModule("pointer_commands")
quick_intents = LazyModule("quick_intents")
voice_reader = LazyModule("voice_reader")
voice_guard = LazyModule("voice_guard")
wechat_entry = LazyModule("wechat_entry")
wechat_window = LazyModule("wechat_window")

# target aliases for app opening; values are canonical keys of OPEN_APPS
_APP_WORDS: dict[str, str] = {
    "计算器": "calc", "calculator": "calc", "calc": "calc",
    "记事本": "notepad", "notepad": "notepad",
    "字符映射表": "charmap", "字符映射": "charmap", "charmap": "charmap",
    "资源管理器": "explorer", "文件资源管理器": "explorer", "explorer": "explorer",
    "画图": "mspaint", "mspaint": "mspaint", "paint": "mspaint",
}
_HOTKEY_WORDS = {
    "复制": "ctrl+c", "粘贴": "ctrl+v", "全选": "ctrl+a", "保存": "ctrl+s", "撤销": "ctrl+z",
    "重做": "ctrl+y", "查找": "ctrl+f", "剪切": "ctrl+x", "显示桌面": "win+d",
    "copy": "ctrl+c", "paste": "ctrl+v", "select all": "ctrl+a", "save": "ctrl+s",
    "undo": "ctrl+z", "redo": "ctrl+y", "find": "ctrl+f", "cut": "ctrl+x", "show desktop": "win+d",
}
_SCROLL_WORDS = {
    "up": ["向上滚动", "往上滚动", "向上滚", "往上滚", "向上翻", "scroll up", "page up"],
    "down": ["向下滚动", "往下滚动", "向下滚", "往下滚", "向下翻", "scroll down", "page down"],
    "left": ["向左滚动", "往左滚动", "scroll left"],
    "right": ["向右滚动", "往右滚动", "scroll right"],
}
_KEY_WORDS = {
    "回车": "enter", "enter": "enter", "return": "enter",
    "esc": "esc", "escape": "esc", "取消键": "esc",
    "tab": "tab", "制表键": "tab", "退格": "backspace", "backspace": "backspace",
    "删除键": "delete", "delete": "delete", "空格": "space", "space": "space",
    "上": "up", "下": "down", "左": "left", "右": "right",
    "home": "home", "end": "end", "pageup": "pageup", "pagedown": "pagedown",
}
_STOP_WORDS = {"停止", "停", "取消", "stop", "cancel", "停一下", "别动了", "停下",
               "别动", "别发了", "不要动", "不要发了", "不用了", "暂停"}
_CONTINUOUS_EXIT_PHRASES = ("退出对话", "退出持续对话", "退出连续对话", "退出持续模式",
                             "停止聆听", "停止倾听", "结束持续对话", "结束聆听",
                             "关闭持续对话", "关闭持续模式", "停止连续聆听")
_WEBSITE_ALIASES: dict[str, str] = {
    "哔哩哔哩": "https://www.bilibili.com/", "哔哩": "https://www.bilibili.com/",
    "b站": "https://www.bilibili.com/", "bilibili": "https://www.bilibili.com/",
    "百度": "https://www.baidu.com/", "百度一下": "https://www.baidu.com/", "baidu": "https://www.baidu.com/",
    "知乎": "https://www.zhihu.com/", "zhihu": "https://www.zhihu.com/",
    "淘宝": "https://www.taobao.com/", "淘宝网": "https://www.taobao.com/", "taobao": "https://www.taobao.com/",
    "天猫": "https://www.tmall.com/", "tmall": "https://www.tmall.com/",
    "京东": "https://www.jd.com/", "京东商城": "https://www.jd.com/", "jd": "https://www.jd.com/",
    "微博": "https://weibo.com/", "weibo": "https://weibo.com/",
    "抖音": "https://www.douyin.com/", "douyin": "https://www.douyin.com/",
    "小红书": "https://www.xiaohongshu.com/", "xiaohongshu": "https://www.xiaohongshu.com/",
    "豆瓣": "https://www.douban.com/", "douban": "https://www.douban.com/",
    "腾讯视频": "https://v.qq.com/", "爱奇艺": "https://www.iqiyi.com/",
    "优酷": "https://www.youku.com/", "网易": "https://www.163.com/",
    "新浪": "https://www.sina.com.cn/", "搜狐": "https://www.sohu.com/",
    "必应": "https://www.bing.com/", "bing": "https://www.bing.com/",
    "谷歌": "https://www.google.com/", "google": "https://www.google.com/",
    "github": "https://github.com/", "deepseek": "https://chat.deepseek.com/",
    "拼多多": "https://www.pinduoduo.com/", "美团": "https://www.meituan.com/",
    "百度贴吧": "https://tieba.baidu.com/", "贴吧": "https://tieba.baidu.com/",
}
_WEBSITE_POLITE = ("现在请你", "现在请", "请你帮我", "请你", "请帮我", "帮我", "给我", "请", "麻烦你", "麻烦",
                    "你可以帮我", "你可以", "你能帮我", "你能", "能不能", "能否", "可以", "我想", "我要", "帮忙")
_WEBSITE_BROWSER = ("在浏览器中", "在浏览器里", "在浏览器", "用浏览器")
_WEBSITE_VERBS = ("打开", "访问", "浏览", "进入", "去", "open", "visit", "launch", "start")
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(?::\d+)?(?:[/?#].*)?$", re.I)


def _strip_leading_tokens(s: str, tokens: tuple[str, ...]) -> str:
    changed = True
    while changed and s:
        changed = False
        for tok in tokens:
            if s.casefold().startswith(tok.casefold()):
                s = s[len(tok):].lstrip()
                changed = True
                break
    return s


def parse_website_command(text: str) -> dict[str, str] | None:
    """Return {'url': ...} for an explicit 'open website' command; None otherwise.

    Deterministic local route: known site aliases (e.g. 哔哩哔哩/B站/bilibili)
    or explicit http(s)/domain targets are opened in the default browser without
    screenshot or model. Unknown app names still fall through to the normal
    route so existing behaviour is unchanged.
    """
    s = _clean(text)
    if not s:
        return None
    for _ in range(3):
        before = s
        s = _strip_leading_tokens(s, _WEBSITE_POLITE)
        for pref in _WEBSITE_BROWSER:
            if s.casefold().startswith(pref.casefold()):
                s = s[len(pref):].lstrip()
                break
        if s == before:
            break
    s = _strip_leading_tokens(s, _WEBSITE_POLITE)
    verb = next((v for v in _WEBSITE_VERBS if s.casefold().startswith(v.casefold())), "")
    if not verb:
        return None
    rest = s[len(verb):].lstrip()
    if rest.startswith("一下"):
        rest = rest[2:].lstrip()
    for pref in ("网站", "网页", "网址"):
        if rest.startswith(pref):
            rest = rest[len(pref):].lstrip()
            break
    rest = rest.strip().strip("「」“”\"'‘’<>《》 ")
    rest = re.sub(r"[。.!！?？,，]+$", "", rest).strip()
    changed = True
    while changed and rest:
        if rest.replace(" ", "").casefold() in _WEBSITE_ALIASES:
            break
        changed = False
        for suf in ("网站", "网页", "网页版", "官网", "首页", "主页", "页面", "网址", "吧", "啊", "呀", "谢谢", "一下", "看看"):
            if rest.endswith(suf) and len(rest) > len(suf):
                rest = rest[:-len(suf)].rstrip()
                changed = True
                break
        if changed:
            continue
        if rest.endswith("的") and len(rest) > 1:
            rest = rest[:-1].rstrip()
            changed = True
    if not rest:
        return None
    key = rest.replace(" ", "").casefold()
    if key in _WEBSITE_ALIASES:
        return {"url": _WEBSITE_ALIASES[key], "label": rest}
    low = rest.casefold()
    if low.startswith(("http://", "https://")):
        candidate = rest
    elif low.startswith("www.") or _DOMAIN_RE.match(rest):
        candidate = "https://" + rest
    else:
        return None
    if any(ch.isspace() for ch in candidate):
        return None
    try:
        p = urlsplit(candidate)
    except Exception:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.hostname:
        return None
    return {"url": candidate, "label": rest}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).strip("。.!！?？ ")


def is_stop_command(text: str) -> bool:
    return _clean(text).lower() in _STOP_WORDS


def is_continuous_exit_command(text: str) -> bool:
    """Local zero-model exit phrase for the continuous conversation mode."""
    t = re.sub(r"[\s，。.!！?？、]+", "", _clean(text)).lower()
    if not t or re.search(
        r"(?:不要|不用|不想|不能|不可以|不许|不准|不需要|没必要|不打算|不准备|先别|暂时别|别|勿|禁止|不)"
        r"(?:再|继续|先|暂时|立刻|马上|现在就|这么|那么|急着|忙着)?"
        r"(?:退出|结束|关闭|停止|停)",
        t,
    ):
        return False
    return any(k in t for k in _CONTINUOUS_EXIT_PHRASES)


_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
              "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
_CN_UNITS = {"十": 10, "百": 100, "千": 1000, "万": 10000}
_CN_NUM_CHARS = "零〇一二两三四五六七八九十百千万"
_NUM_PAT = r"(\d+|[" + _CN_NUM_CHARS + r"]+)"


def _cn_or_int(s: str | None) -> int | None:
    """Parse ASCII digits or Chinese numerals (e.g. 二百/两/十五)."""
    if not s:
        return None
    text = str(s).strip()
    if text.isdigit():
        return int(text)
    total = 0
    section = 0
    number = 0
    seen = False
    for ch in text:
        if ch in _CN_DIGITS:
            number = _CN_DIGITS[ch]
            seen = True
        elif ch in _CN_UNITS:
            unit = _CN_UNITS[ch]
            seen = True
            if unit == 10000:
                section = (section + number) * unit
                total += section
                section = 0
                number = 0
            else:
                if number == 0:
                    number = 1
                section += number * unit
                number = 0
        else:
            return None
    return (total + section + number) if seen else None


def _parse_number(s: str | None, default: int) -> int:
    n = _cn_or_int(s)
    if n is None:
        return default
    return max(1, min(10, n))


def dictation_text(text: str) -> str | None:
    """Only normalize the instruction prefix. 吧/谢谢 and punctuation may be data."""
    if not isinstance(text, str):
        return None
    raw = voice_guard.strip_leading_fillers(text).lstrip(' ,，、')
    match = re.fullmatch(r'(?:(?:现在|请你?|麻烦你?|你|帮我|给我|替我|再|然后)[ ,，]*){0,5}'
                         r'(?:输入文字|输入文本|打字|输入|type(?![a-z]))[ \t]*[:：]?[ \t]*(.+)', raw, re.I | re.S)
    if match and match[1].strip() and not re.match(r'^(框|栏|处|在哪|位置)',match[1]):
        return match[1]
    return None


_WAIT_RE = re.compile(r"^(?:请)?(?:等待|等一下|wait)\s*" + _NUM_PAT + r"\s*(毫秒|ms|秒|s)$")


def looks_like_wait(text: str) -> bool:
    """Cheap prefix gate for the pure-wait rule (Phase 5).

    Plain string operations only: this runs at agent.run entry for every user
    instruction and must not load voice_guard or compile regexes on the common
    non-wait path. Filler/politeness forms keep flowing through the legacy
    end-of-route rule so their evaluation order relative to other intents is
    unchanged.
    """
    s = str(text or "").strip().lower()
    if s.startswith("请"):
        s = s[1:].lstrip()
    return s.startswith(("等待", "等一下", "wait"))


def match_wait(text: str, cfg: dict[str, Any] | None = None) -> tuple[bool, dict[str, Any] | None]:
    """Return (matched, fast-plan) for the legacy pure-wait rule.

    The rule, clamp and validate_action semantics are identical to the legacy
    tail of route_fast; exposing it lets route_fast recognise canonical wait
    phrases first and lets agent.run skip unrelated pre-route detectors.
    """
    t = _speech_command(text)
    if not t:
        return False, None
    m = _WAIT_RE.match(t.lower())
    if not m:
        return False, None
    n = _cn_or_int(m.group(1))
    if n is None:
        return True, None
    ms = n if m.group(2) in ("毫秒", "ms") else n * 1000
    ms = max(100, min(5000, ms))
    say = f"本地快捷指令：等待 {ms} ms（未调用模型/截图）"
    try:
        action = _actions_mod.validate_action({"action": "wait", "ms": ms}, cfg or {})
    except _actions_mod.ActionPlanError:
        return True, dict(route="fast", actions=[], error_code="E_FAST_DISALLOWED",
                          say="这项指令未通过本地安全校验，没有操作电脑或请求模型。")
    return True, {"route": "fast", "say": say, "actions": [action]}


def is_pure_wait(text: str, cfg: dict[str, Any] | None = None) -> bool:
    """True only for a complete wait command (not merely a 等待/等一下/wait prefix).

    Used by the webui worker/context fast paths: they may skip unrelated
    feature detectors only when the legacy pure-wait rule actually matched.
    """
    if not looks_like_wait(text):
        return False
    matched, plan = match_wait(text, cfg)
    return bool(matched and plan is not None)


def _speech_command(text: str) -> str:
    """Normalise spoken politeness/ITN punctuation for local matching only."""
    s = _clean(text)
    try:
        s = voice_guard.strip_leading_fillers(s)
    except Exception:
        pass
    s = s.strip(" \t\r\n，,。.!！?？、;；")
    # Strip common polite/continuation wrappers repeatedly, e.g.
    # "现在请你帮我继续往下滑吧" -> "往下滑".
    for _ in range(5):
        old = s
        s = re.sub(r"^(?:现在请你?|现在|请你|请帮我|请|麻烦你|麻烦|帮我|帮忙|给我|替我|"
                   r"你能不能|能不能|可不可以|可以帮我|你可以|你能|你帮我|你|那就|那|然后|接着|再|继续)\s*[,，]?\s*", "", s)
        if s == old:
            break
    s = re.sub(r"\s*(?:吧|啊|呀|呢|嘛|好吗|可以吗|谢谢)\s*$", "", s).strip()
    return s


_SEND_VERB = r"(?:发送(?:出去|出来|过去|一下|掉)?|发出去|发出来|发过去|发一下|发掉|发出|提交|发)"
_SEND_LEAD_TOKENS = tuple(sorted({
    "现在就", "请你", "麻烦你", "帮我", "帮忙", "给我", "直接", "立刻", "立即", "马上",
    "赶紧", "现在", "快", "先", "就", "可以", "能不能", "可不可以",
}, key=len, reverse=True))
_DRAFT_REF_RE = re.compile(
    r"^(?:"
    r"(?:这|那|刚才(?:的)?|刚刚(?:的)?|当前(?:的)?|现在的?|上面(?:的)?)"
    r"(?:那|这)?(?:一?句话|句话|话|(?:条|个)?消息|个?信息|段?话|段?文字|个?内容|文字|文本|内容|字|草稿|(?:条|个)?微信|输入(?:内容)?)?"
    r"|(?:刚|刚刚|刚才)(?:说|写|打|输入|填|发|问)(?:的|进去的|进去)?"
    r"(?:[那这]?(?:一?句话|句话|话)|[那这]?(?:条|个)?消息|[那这]?个?信息|[那这]?段?话|[那这]?段?文字|[那这]?个?内容|内容|文字|文本|字|(?:条|个)?微信)?"
    r"|(?:我|我们)?(?:输入|打|写|说)(?:的|进去的|进去)?(?:内容|文字|文本|字|话|消息|信息)(?:就行)?"
    r"|(?:输入框|聊天框|对话框)(?:里|中|里面|内)(?:的)?"
    r"(?:(?:这|那|刚才|刚刚)?(?:一?句话|句话|话|(?:条|个)?消息|个?信息|段?话|段?文字|个?内容|文字|文本|内容|字|输入)?)?"
    r"|草稿|文字|文本|消息|信息|内容|字|微信|输入|输入内容|当前输入|当前内容|输入框内容"
    r"|它|这个|那个"
    r")$"
)
_CURRENT_SEND_REJECT_RE = re.compile(
    r"发(?:给|到)|发送(?:给|到)|发向|转给|转发|回复给|回给|发消息(?:给|到)|发信息(?:给|到)|"
    r"在群里|到群里|群聊|好友|联系人|给|到"
)


def _is_current_send_command(t: str) -> bool:
    """True only for an instruction to send the *current draft* with Enter.

    This is intentionally narrow: recipient-addressed commands ("发给小王",
    "发送到群里"), new-message requests with unknown content ("发一条消息"),
    and failure reports ("发送消息发不出去") must never be mistaken for an
    approval to press Enter in whatever input box happens to be focused.
    """
    s = re.sub(r"[\s，,。.!！?？、;；:：…~～\"'“”‘’]+", "", str(t or "")).lower()
    if not s or len(s) > 32:
        return False
    for _ in range(5):
        for tok in _SEND_LEAD_TOKENS:
            if s.startswith(tok) and len(s) > len(tok):
                s = s[len(tok):]
                break
        else:
            break
    s = re.sub(r"(?:(?:吧|啊|呀|呢|嘛|谢谢|好吗|可以吗|行吗|就行|就好|就可以))+$", "", s)
    if not s or _CURRENT_SEND_REJECT_RE.search(s):
        return False

    # "回车" / "按回车" / "直接回车就行" / "按回车发送" / "回车发送"
    if re.fullmatch(r"(?:按(?:一下|下)?)?(?:回车键?|enter)(?:发送)?", s):
        return True

    # Verb first: 发送 / 发送消息 / 发送当前输入 / 发出去 / 提交
    m = re.fullmatch(r"(?:确认|确定)?(?:直接)?" + _SEND_VERB + r"(?P<obj>.*)", s)
    if m:
        obj = re.sub(r"^(?:我|我们)", "", m.group("obj").strip())
        return not obj or bool(_DRAFT_REF_RE.fullmatch(obj))

    # Object first: 把这句话发出去 / 把这条消息发送出去 / 将草稿发送
    m = re.fullmatch(
        r"(?:把|将)?(?P<obj>.+?)(?:给我|帮我|直接)?(?P<verb>" + _SEND_VERB + r")", s
    )
    if m:
        obj = re.sub(r"^(?:我|我们)", "", m.group("obj").strip())
        return bool(_DRAFT_REF_RE.fullmatch(obj))
    return False


def _extended_scroll(s: str) -> tuple[str, int] | None:
    """More natural spoken scrolling: 往下滑 / 继续往下滑 / 多拉一点慢慢滚动."""
    if not s or len(s) > 22 or not re.search(r"滚|滑|拉|翻", s):
        return None
    if re.search(r"打开|点击|按|输入|发送|截|画|关|删|搜索|搜一下|音量|播放|暂停|标签|最小|最大|切换", s):
        return None
    # A single 拉/翻 in 拉大, 拉黑, 翻译 etc. is not a command to scroll.
    if re.search(r'不要|不用|别|没[有能]?|不是|做不到|为什么|怎么|能否|哪里|什么|翻译|拉黑|拉大|拖动|滑稽',s):
        return None
    if re.search(r"向上|往上|上滚|上滑|上翻|上拉|往上翻|朝上", s):
        direction = "up"
    elif re.search(r"向下|往下|下滚|下滑|下翻|下拉|朝下|到底|到底部|底端", s):
        direction = "down"
    elif re.search(r"向左|往左|左滚|左滑|左移", s):
        direction = "left"
    elif re.search(r"向右|往右|右滚|右滑|右移", s):
        direction = "right"
    elif re.fullmatch(r'(?:多拉一点)?(?:慢慢)?滚动(?:一下|一点|一些)?|多拉一点',s):
        direction = 'down'
    else:
        return None
    nm = re.search(r"(" + _NUM_PAT + r")\s*(?:格|次|行|页|下)", s)
    if nm:
        n = _cn_or_int(nm.group(1))
        amount = max(1, min(10, int(n))) if n is not None else 3
    elif re.search(r"到底|到底部|到底端|全部滚|全部拉", s):
        amount = 10
    elif re.search(r"多拉|多滚|多滑|多翻|多拉一点|多一些", s):
        amount = 5
    elif re.search(r"一点|一下|少许|慢慢|小步|轻轻", s):
        amount = 2
    else:
        amount = 3
    return direction, amount


def _canvas_drag_kind(kind: str) -> dict[str, Any] | None:
    """Build a 0..1000 local drag action for a real canvas/paint stroke."""
    cx, cy = 500.0, 460.0
    if kind.startswith("line"):
        if kind == "line_v":
            x1, y1, x2, y2 = 500.0, 370.0, 500.0, 550.0
        elif kind == "line_h":
            x1, y1, x2, y2 = 410.0, 460.0, 590.0, 460.0
        else:
            x1, y1, x2, y2 = 410.0, 540.0, 590.0, 380.0
        pts = [[round(x1 + (x2 - x1) * i / 20.0, 2), round(y1 + (y2 - y1) * i / 20.0, 2)]
               for i in range(1, 21)]
        return {"action": "drag", "x": x1, "y": y1, "points": pts,
                "duration": 1200, "hold_ms": 80, "button": "left"}
    n = 56
    if kind == "heart":
        raw = []
        for i in range(n + 1):
            t = 2 * math.pi * i / n
            raw.append((16 * (math.sin(t) ** 3),
                        13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)))
        minx, maxx = min(x for x, _ in raw), max(x for x, _ in raw)
        miny, maxy = min(y for _, y in raw), max(y for _, y in raw)
        w, h = 160.0, 150.0
        pts = [[round(cx + (x - (minx + maxx) / 2) * w / max(1.0, maxx - minx), 2),
                round(cy - (y - (miny + maxy) / 2) * h / max(1.0, maxy - miny), 2)] for x, y in raw]
    else:
        rx, ry = (80.0, 80.0) if kind == "circle" else (96.0, 70.0)
        pts = [[round(cx + rx * math.cos(2 * math.pi * i / n), 2),
                round(cy + ry * math.sin(2 * math.pi * i / n), 2)] for i in range(n + 1)]
    start = pts[0]
    return {"action": "drag", "x": start[0], "y": start[1], "points": pts[1:],
            "duration": 1500, "hold_ms": 80, "button": "left"}


def route_fast(text: str, cfg: dict[str, Any] | None = None, *,
               pointer_size=None, pointer_position=None) -> dict[str, Any] | None:
    """Return {'route':'fast','say':...,'actions':[...]} or None if vision is needed."""
    raw = _clean(text)
    if not raw:
        return None
    content = dictation_text(text)
    if content is not None:
        try:
            action = _actions_mod.validate_action({'action':'type','text':content}, cfg or {})
        except _actions_mod.ActionPlanError:
            return dict(route='fast',actions=[],say='文字过长或当前设置禁止输入，没有操作。')
        return dict(route='fast',actions=[action],say=f'本地快捷指令：输入 {len(content)} 个字符（未调用模型/截图）')
    # Phase 5: canonical pure-wait phrases short-circuit before the other local
    # intents. For every phrase this gate accepts, the legacy rule at the tail
    # produced the same wait plan and all earlier predicates were falsy.
    if looks_like_wait(text):
        matched, wait_plan = match_wait(text, cfg)
        if matched:
            return wait_plan
    if wechat_entry.recovery_requested(text):
        return dict(route='fast',actions=[],say='只切回已打开的微信登录小窗并检测按钮，不点击。')
    if wechat_entry.probe_requested(text):
        return dict(route='fast',actions=[],say='只检测微信登录按钮，不执行点击。')
    reply = quick_intents.reply(text)
    if reply:
        return {'route':'fast','say':reply,'actions':[]}
    if assistant_motion.parse(text):
        return {'route':'fast','actions':[], 'say':'请在语音助手浮窗中说“悬浮球往下移”。不会在其他应用里模拟拖拽。'}
    batch = product_batch.parse_command(text)
    if batch:
        if not product_batch.enabled(cfg):
            return dict(route='fast',actions=[],local_only_action=True,
                        say='本地或内网模式、网页访问或导出限制不允许联网采集。可改说“提取当前网页商品信息到桌面表格”。')
        return dict(route='fast',actions=[batch],local_only_action=True,
                    say=f'先核对本页最多 {batch["limit"]} 个商品链接。确认后才联网读取公开详情，汇总到桌面新表格。')
    if product_batch.mentions(text):
        return dict(route='fast',actions=[],local_only_action=True,
                    say='没有访问链接或运行脚本。要批量整理公开详情，请说“逐个采集当前页商品详情到桌面表格”，'
                        '也可以说“提取当前页前五件商品详情到桌面表格”。最多 10 件，先预览再决定。')
    review = browser_reviews.parse_command(text)
    if review or browser_reviews.mentions(text):
        safety = (cfg or {}).get('safety') or {}
        if not review:
            return dict(route='fast',actions=[],local_only_action=True,
                        say='请在目标网页单独说“点击差评”或“查看全部评价”。我不会按微信联系人猜测。')
        if safety.get('allow_browser_review',True) is not True or 'press' not in safety.get('allowed_actions',['press']):
            return dict(route='fast',actions=[],local_only_action=True,say='当前设置不允许选择网页控件。')
        return dict(route='fast',actions=[review],local_only_action=True,
                    say='只操作当前网页中唯一可核验的评价选项，不移动鼠标。')
    if voice_reader.is_display_request(text):
        # The panel handles these locally. There is no desktop equivalent
        # for a CLI request, nor should a model be allowed to invent one.
        return {'route':'fast','actions':[],
                'say':'只调整助手字幕时，请在语音助手中说“字幕大一点”。未改变桌面或应用缩放。'}
    mode = ((cfg or {}).get('safety') or {}).get('pointer_mode')
    if re.fullmatch(r'(?:请|帮我|你|直接)*(?:开启|启用|打开|调用|用|使用|切换到)(?:我的)?系统鼠标(?:模式)?',raw):
        note = ('已使用系统鼠标，普通操作不再询问。' if mode=='physical_direct' else
                '请在设置 → 安全 → 操作方式中手动选择“系统鼠标 · 直接使用”。')
        return {'route':'fast','actions':[],'say':note}
    if mode not in ('physical','physical_direct'):
        if re.search(r'鼠标|指针|点击|单击|双击|点一下|拖|右击|左击|mouse|pointer|cursor|click|drag', text, re.I):
            from actions import screen_size
            if re.fullmatch(r'(?:请|帮我|你|给我|把|让)*(?:移动?一下|动一下|移动|挪动?一下)(?:你的|助手的?)?(?:鼠标|指针)(?:吧)?|(?:你的|助手的?)?(?:鼠标|指针)(?:动一下|移一下|移动一下|移动|挪一下)',raw):
                return {'route':'fast','actions':[], 'say':'想移到哪里？例如“鼠标移到屏幕中间”或“鼠标向右移一百像素”。'}
            point = pointer_commands.parse_command(text, pointer_size or screen_size(), pointer_position)
            if point:
                if point['action'] == 'ask':
                    return {'route':'fast', 'actions':[], 'say':point['text']}
                try:
                    action = _actions_mod.validate_action(point, cfg)
                except _actions_mod.ActionPlanError:
                    return {'route':'fast', 'actions':[], 'say':'这项指针操作不可用，未操作电脑。'}
                return {'route':'fast', 'say':'使用助手独立指针，不移动你的鼠标。', 'actions':[action],
                        'local_pointer':True, 'local_only_action':True}
            if re.search(r'鼠标|指针',raw) and re.search(r'不要|别再|不能|禁止|不准|不许|怎么|为什么|跳.*确认|又抢|失败了|没动|不干扰|[?？]',text):
                return {'route':'fast', 'actions':[], 'say':'独立指针不会挪动你的鼠标。试试“鼠标移到屏幕中间”或“鼠标向右移一百像素”。'}
    # A target label can itself contain a shortcut verb (e.g. 指向刷新页面按钮).
    # Never route the label as a command. Keep the original intent for vision.
    if pointer_commands.pointing_only(text):
        return None
    # These verbs are local capabilities, not part of the model's action
    # language. Parse the original utterance, before stripping question marks.
    local = app_launch.parse_command(text) or page_export.parse_command(text)
    if not local and re.fullmatch(r'(?:请你?|帮我|麻烦你?|你|给我)*(?:点击|点一下|点开)(?:一下)?微信(?:的)?(?:主)?窗口[。！!]?',text.strip()):
        # Explicitly naming the app window is a request to bring it forward,
        # not permission to click an arbitrary pixel in a conversation.
        local={'action':'app_launch','app':'wechat','activate_only':True}
    if local:
        safety = (cfg or {}).get('safety') or {}
        allowed = safety.get('allowed_actions')
        launch = local['action'] == 'app_launch'
        parent = 'open' if launch else 'screenshot'
        if (allowed is not None and parent not in allowed) or safety.get('allow_' + local['action']) is False:
            return {'route':'fast', 'say':'这项本地操作已被安全设置禁用，没有操作电脑。', 'actions':[]}
        if launch:
            apps = set(safety.get('allowed_open_apps', _actions_mod.OPEN_APPS))
            if local['app'] not in apps and not set(_actions_mod.OPEN_APPS).issubset(apps):
                return {'route':'fast','say':'此应用不在自定义启动白名单中，没有启动。','actions':[]}
            say = '通过系统定位应用并核对前台窗口，不移动鼠标。'
        elif local.get('format') == 'notepad_headings':
            if not page_export.headings_enabled(cfg):
                return {'route':'fast','actions':[], 'say':'当前设置不允许打开记事本，未读取或写入网页标题。'}
            say = '仅提取当前网页可访问的标题，新建桌面 TXT 文件并用系统记事本打开，不覆盖现有文档。'
        elif local.get('format') == 'products':
            say = '仅整理当前页明确标出的商品字段，另存为桌面新表格。不访问详情链接，也不操作剪贴板。'
        else:
            say = '将当前网页可读正文导出到桌面，不读取其他标签或表单输入。'
        return {'route':'fast','say':say,'actions':[local], 'local_only_action':True}
    if page_export.heading_request(text):
        return {'route':'fast', 'actions':[], 'say':page_export.heading_clarification(text)}
    note = page_export.collection_clarification(text)
    if note:
        return {'route':'fast','actions':[], 'say':note, 'local_only_action':True}
    if re.fullmatch(r'(?:请你?|帮我|现在|你)*(?:抓取|采集|提取|收集)(?:一下)?(?:(?:当前|这个)(?:页面|网页)的?)?(?:所有|全部)的?标题', raw):
        return {'route':'fast', 'actions':[], 'say':'要把网页标题保存到记事本吗？请先切到网页，再说“提取当前网页的标题，写入记事本”。未写文件。'}
    if re.fullmatch(r'(?:然后|那|请你|你|帮我|现在|是的|我需要你|给我|[，,\s])*(?:(?:重新|开始|继续)?采集(?:吧|一下|了吗|好了没)?(?:[，,?？]?给我看一下)?|[Tt](?:[Xx][Tt])?文本|(?:采集|导出)(?:当前|这个)?(?:网页|页面)(?:的)?(?:全部|所有)?(?:信息|文字|正文|内容)?(?:到桌面)?)', raw):
        return {'route':'fast','actions':[], 'say':'请先把网页放到前台，再说“采集当前网页到桌面的表格”或“采集当前网页到桌面的 TXT 文件”。我不会切换窗口去猜页面。'}
    if re.fullmatch(r'(?:现在|那|我|需要你|让你|要你|请你|你|帮我|直接|赶紧|继续|给我|[，,\s])*(?:操控|控制|接管|帮我玩)(?:这个|这款)?(?:游戏)?(?:[，,]?让(?:我|你)(?:获胜|赢))?', raw):
        return {'route':'fast','actions':[], 'say':'我不能持续接管实时游戏或保证获胜。请指定一个动作，例如“按空格”，不会自动连点或拖动鼠标。'}
    if re.fullmatch(r'(?:不[，,]?)?(?:你|并|根本|刚才|就|[，,\s])*(?:没有|没|并没有)(?:帮我)?(?:打开|运行|点开|启动|画出来|完成)(?:[，,](?:没有|你|并|打开|点开)*)*', raw):
        return {'route':'fast','actions':[], 'say':'上次的目标没有确认完成，我不会重放点击。请直接说应用名称和动作，例如“打开微信”。'}
    if re.fullmatch(r'(?:你|我|请|帮我|现在|能不能|用|直接|只|[，,\s])*(?:按键|键盘)(?:操作|控制|呢|吧|吗)?',raw):
        return {'route':'fast','actions':[], 'say':'可以说“按空格键”“按下 W”或“按向右键”。请先让目标窗口获得焦点。'}
    t = _speech_command(text)
    send_current = _is_current_send_command(t)
    ambiguous_close = voice_guard.is_ambiguous_close_instruction(raw)
    if voice_guard.is_ignorable_fragment(raw) and not send_current:
        return {"route": "fast", "ignored": True, "say": voice_guard.ignore_say(raw),
                "actions": [], "model_called": False}
    if not t:
        return None
    low = t.lower()

    def build(say: str, raw_actions: list[dict[str, Any]]) -> dict[str, Any]:
        try:
            actions = [_actions_mod.validate_action(a, cfg or {}) for a in raw_actions]
        except _actions_mod.ActionPlanError:
            # A recognised but prohibited command is NOT a routing miss. A
            # visual fallback could disclose a screenshot or guess a workaround.
            return dict(route='fast', actions=[], error_code='E_FAST_DISALLOWED',
                        say='这项指令未通过本地安全校验，没有操作电脑或请求模型。')
        return {"route": "fast", "say": say, "actions": actions}

    # Bind a specific browser tab, never a global Ctrl+W or wheel command.
    if browser_tab.mentions(text):
        tab = browser_tab.parse_command(text)
        if not tab:
            return build('没有关闭页面。请先选中目标，再说“关掉这个标签页”。', [])
        if not browser_tab.enabled(cfg):
            return build('安全设置已禁止关闭标签页，没有执行操作。', [])
        return dict(route='fast',local_only_action=True,actions=[tab],
                    say='只关闭浏览器当前选中的标签页，不能确认目标时停止。')
    scroll = browser_scroll.parse_command(text)
    if scroll:
        safety = (cfg or {}).get('safety') or {}
        if safety.get('allow_browser_scroll_end', True) is not True or 'scroll' not in safety.get('allowed_actions', ['scroll']):
            return build('安全设置已禁止滚动，没有执行操作。', [])
        return dict(route='fast',local_only_action=True,actions=[scroll],
                    say='只调整当前网页中已核对的滚动区域，不移动鼠标。')
    if browser_scroll.mentions(text):
        return build('请说清滚动范围和方向，例如“评论区滚到底部”“网页滚到顶部”或“往下滚三格”。没有滚动。', [])

    # 0) Explicit send of the current draft -> keyboard Enter, never a guessed
    # click on a send-button coordinate.  WeChat 4.2 moved/replaced the old
    # bottom-right send button with voice input, and a click there both fails
    # to send and can open an unrelated panel.  The safety gate still treats
    # Enter as "send" (confirmation or an explicit permanent grant).
    if send_current:
        return build("好的，直接按回车发送当前输入（安全门需确认或已授权）。",
                     [{"action": "key", "keys": "enter"}])

    selection = r'(?:记事本(?:里的?)?)?(?:这段|这篇|这些|这次|刚才)(?:(?:抓取|采集)的)?(?:内容|文字)'
    if re.fullmatch(rf'(?:请你?|你|帮我|现在)*(?:(?:把|将)?{selection}(?:给我)?(?:删掉|删除|清空)|(?:删除|删掉|清空){selection})', raw):
        return build('请先在记事本选中要删除的文字，再说“按删除键”。我不会猜选区或全选清空文档。', [])

    # 0) A bare 「关闭/关掉/退出」 with no target must not be turned into a
    # screenshot guess.  Ask which window/object; no action is executed.
    if ambiguous_close:
        return build(
            "要关闭哪个窗口或对象？请说明名称，例如“关闭微信窗口”或“关闭当前窗口”。"
            "如果只想关闭 DictaScript 语音浮窗，请直接点它自己的关闭按钮；我没有自动关闭任何窗口。",
            [],
        )

    if (re.search(r'截屏|截图|刷新|新建标签页|新标签页|切换窗口|切换应用|切换程序|切换标签页|'
                  r'返回上一页|前进一页|在画布|在画图|用鼠标画|窗口.{0,10}(?:缩小|放大|移动)', low)
            and re.search(r'不要|禁止|不准|不许|[别勿]|怎么|为什么|是否|如何|能否|[吗么？?]|如果|刚才', text)):
        return build('没有操作电脑。请单独说明要执行的动作。', [])

    if wechat_window.close_request(text):
        close = build('只请求关闭已核验的前台微信主窗口，不退出账号。',
                      [{'action':'window_close','title':'微信'}])
        return close or build('安全设置未允许关闭窗口，没有操作。', [])
    if re.search(r'微信主?窗口',low) and re.search(r'关掉|关闭|退出',low):
        return build('没有关闭窗口。需要关闭前台微信主窗口时，请单独说“关闭微信窗口”。', [])

    # 0.1) Local screen drawing (0 model / 0 screenshot). "擦掉" clears first.
    if re.fullmatch(r'(?:把)?(?:去掉|清除|擦掉|移除|取消)(?:刚才的?|这|那)?(?:一?朵花|一?只小?鸭子|幅画|个标注|些标注|个涂鸦)',low):
        return build('已请求清除助手的屏幕标注，不操作其他窗口。',[{'action':'draw','kind':'clear'}])
    if re.fullmatch(r'(?:(?:在|到)(?:这(?:个|张)?|当前)?(?:网页|页面|屏幕|桌面)(?:上|里|中)?)?(?:给我)?画(?:一|个|一只|只|一个|1只)?(?:可爱的?|黄色的?)?小?鸭子?(?:给我看(?:看)?)?', low):
        return build('在屏幕上临时显示一只小鸭子，不会修改页面或拖动鼠标。',
                     [{'action':'draw','kind':'duck','x':500,'y':430,'size':320,'duration_ms':6500}])
    if re.search(r"擦掉|擦除|清除画笔|清除画板|清除涂鸦|清除绘画|清空画笔|别画了|不要画了|把画擦掉|把花擦掉", low) and len(low) <= 30:
        return build("本地快捷指令：清除屏幕画笔（未调用模型/截图）", [{"action": "draw", "kind": "clear"}])
    # r25: real mouse drag strokes only when the user explicitly names a
    # canvas / paint-program context.  Plain "画一朵花" stays the r23 overlay.
    real_canvas = bool(re.search(r"在画布|在画图|用鼠标画|用鼠标在屏幕上画", low))
    if real_canvas and len(low) <= 40 and "画" in low:
        shape = ""
        if re.search(r"爱心|心形|红心", low):
            shape = "heart"
        elif re.search(r"椭圆", low):
            shape = "ellipse"
        elif re.search(r"圆|圈", low):
            shape = "circle"
        elif re.search(r"横线", low):
            shape = "line_h"
        elif re.search(r"竖线|竖直线", low):
            shape = "line_v"
        elif re.search(r"线|直线", low):
            shape = "line"
        if shape:
            action = _canvas_drag_kind(shape)
            if action:
                result = build("在画布上绘制一笔", [action])
                if result:
                    result['local_canvas'] = True  # router metadata, never parsed from a model action
                return result
    m = re.match(r"^(?:在)?(?:屏幕上|屏幕|桌面)(?:上)?(?:写|写一下|写下|写个|写一个|打|打个字)[：: ]*(.+)$", raw)
    if not m:
        m = re.match(r"^(?:屏幕标注|屏幕写字)[：: ]*(.+)$", raw)
    if m:
        body = m.group(1).strip().strip("「」“”\"' ")
        if body and len(body) <= 80:
            return build("本地快捷指令：屏幕文字标注（未调用模型/截图）",
                         [{"action": "draw", "kind": "text", "text": body,
                           "x": 500, "y": 410, "size": 280, "color": "#ffe066", "duration_ms": 6000}])
    if "画" in low and len(low) <= 26 and not re.search(r"打开|记事本|画图软件|画笔软件|保存|文件|图片", low):
        if re.search(r"花|玫瑰|梅", low):
            return build("本地快捷指令：在屏幕上画一朵花（未调用模型/截图）",
                         [{"action": "draw", "kind": "flower", "x": 500, "y": 410,
                           "size": 300, "duration_ms": 6500}])
        if re.search(r"爱心|心形|红心", low):
            return build("本地快捷指令：在屏幕上画一颗爱心（未调用模型/截图）",
                         [{"action": "draw", "kind": "heart", "x": 500, "y": 440,
                           "size": 280, "color": "#ff4d6d", "duration_ms": 6000}])
        if re.search(r"星|五角", low):
            return build("本地快捷指令：在屏幕上画一颗星（未调用模型/截图）",
                         [{"action": "draw", "kind": "star", "x": 500, "y": 430,
                           "size": 290, "color": "#ffd166", "duration_ms": 6000}])
        if re.search(r"笑脸|微笑|笑一个", low):
            return build("本地快捷指令：在屏幕上画一个笑脸（未调用模型/截图）",
                         [{"action": "draw", "kind": "smile", "x": 500, "y": 430,
                           "size": 290, "duration_ms": 6000}])
        if re.search(r"箭|指向", low):
            return build("本地快捷指令：在屏幕上画一个箭头（未调用模型/截图）",
                         [{"action": "draw", "kind": "arrow", "x": 500, "y": 460,
                           "size": 300, "color": "#38bdf8", "duration_ms": 6000}])
        if re.search(r"框|矩形|方框", low):
            return build("本地快捷指令：在屏幕上画一个框（未调用模型/截图）",
                         [{"action": "draw", "kind": "rect", "x": 500, "y": 450,
                           "size": 300, "color": "#22d3ee", "duration_ms": 5000}])
        if re.search(r"圆|圈", low):
            return build("本地快捷指令：在屏幕上画一个圆（未调用模型/截图）",
                         [{"action": "draw", "kind": "circle", "x": 500, "y": 440,
                           "size": 280, "color": "#22d3ee", "duration_ms": 5000}])
    if re.search(r"框一下|框选|框住|框个", low) and len(low) <= 20:
        return build("本地快捷指令：在屏幕上框选标注（未调用模型/截图）",
                     [{"action": "draw", "kind": "rect", "x": 500, "y": 450,
                       "size": 300, "color": "#22d3ee", "duration_ms": 5000}])

    # 0.2) Local screenshot (saved under data_dir/screenshots, no model call).
    if re.fullmatch(r'(?:(?:给我|帮我|把|将|对|保存|当前的?|整个|这个|屏幕|桌面|全屏|一张|一个|来张|来个|来)){0,6}'
                    r'(?:截图|截屏|截(?:一下|一张|个|一个|张|一幅)(?:屏幕|屏|图)|截取(?:当前|整个)?屏幕)'
                    r'(?:一下|一张|保存|并保存|保存下来)?', low):
        return build("本地快捷指令：截屏并保存（未调用模型）", [{"action": "screenshot"}])

    # 0.3) “再” is a continuation, not evidence that the object was volume.
    media = low.replace(" ", "").removesuffix("吗")
    # Recognize a negated command locally, but never authorize its key.
    negated = re.match(r"(?:先)?(?:别|不要|不用|不许|禁止|不准)再?", media)
    if negated:
        media = media[negated.end():]
    change = re.fullmatch(
        r"(?:把|将)?(?:(?P<audio>(?:系统|电脑)?(?:音量|声音|音响))|它|这个|那个)?"
        r"(?:再|稍微){0,2}(?:(?P<up>调大|调高|增大|加大|变大|改大|大|加|提高)|调小|调低|减小|降低|变小|改小|小|减|关小)"
        r"(?:一?点点?儿?|一些|些|一下)?", media)
    if change and not change["audio"]:
        if negated:
            return build("没有调整大小或音量。", [])
        return build("你想调整窗口、助手小窗、音量还是字体大小？请说出对象，例如“把音量调小一点”或“字幕大一点”。", [])

    media_key = None
    if (change and change["up"]) or re.fullmatch(r"大声一?点|大一?点声", media):
        media_key, label = "volumeup", "音量加"
    elif change or re.fullmatch(r"小声一?点|小一?点声", media):
        media_key, label = "volumedown", "音量减"
    elif re.fullmatch(r"(?:保持|开启|切换)?(?:静音|关闭声音|声音静音|关掉声音|音量静音)", media):
        media_key, label = "volumemute", "静音"
    elif re.fullmatch(r"(?:媒体)?(?:播放暂停|播放/暂停|暂停播放|播放|继续播放|暂停音乐|播放音乐)", media):
        media_key, label = "playpause", "播放/暂停媒体"
    elif re.fullmatch(r"(?:切到)?下一首(?:歌|音乐)?|下一曲|换个歌", media):
        media_key, label = "nexttrack", "下一首"
    elif re.fullmatch(r"(?:切到)?上一首(?:歌|音乐)?|上一曲", media):
        media_key, label = "prevtrack", "上一首"
    if media_key:
        if negated or re.search(r"能不能|可不可以|你能|吗|[？?]", text):
            return build("没有按媒体键。要执行操作，请直接说出指令。", [])
        # A disabled local key must not fall through to a vision guess.
        safety = (cfg or {}).get("safety") or {}
        allowed = safety.get("allowed_actions")
        blocked = {str(k).strip().lower() for k in safety.get("blocked_hotkeys") or []}
        if (allowed is not None and "key" not in allowed) or media_key in blocked:
            return build("安全设置已禁用此媒体键，没有执行操作。", [])
        return build(f"本地快捷指令：{label}（未调用模型/截图）", [{"action": "key", "keys": media_key}])

    # 0.4) Tab / window / navigation shortcuts (no vision needed).
    if re.search(r"新建标签页|新标签页|打开新标签页|开个新标签页|新开标签页", low) and len(low) <= 24:
        return build("本地快捷指令：新建标签页（Ctrl+T）", [{"action": "hotkey", "keys": "ctrl+t"}])
    if re.search(r"下一个标签页|切换标签页|切到下一个标签页|换一个标签页", low) and len(low) <= 24:
        return build("本地快捷指令：切换下一个标签页（Ctrl+Tab）", [{"action": "hotkey", "keys": "ctrl+tab"}])
    if re.search(r"刷新页面|刷新一下|刷新网页|刷新当前页|重新加载页面", low) and len(low) <= 20:
        return build("本地快捷指令：刷新页面（Ctrl+R）", [{"action": "hotkey", "keys": "ctrl+r"}])
    if re.search(r"返回上一页|后退一步|网页后退|回到上一页", low) and len(low) <= 20:
        return build("本地快捷指令：返回上一页（Alt+Left）", [{"action": "hotkey", "keys": "alt+left"}])
    if re.search(r"前进一页|网页前进|回到下一页", low) and len(low) <= 20:
        return build("本地快捷指令：前进一页（Alt+Right）", [{"action": "hotkey", "keys": "alt+right"}])
    if wechat_window.mentions_resize(low):
        # A literal single command will be handled by agent._wechat_plan.
        # Ambiguous speech must not become a resize of the first unrelated
        # window in Z order, a Win+Up shortcut, or a guessed desktop click.
        return build('未调整窗口。请说“最大化微信窗口”“还原微信窗口”或“最小化微信窗口”。', [])
    if re.fullmatch(r"(?:请)?(?:窗口)?最大化(?:窗口|一下)?|最大化它|最大", low):
        return build("本地快捷指令：最大化窗口（Win+Up）", [{"action": "hotkey", "keys": "win+up"}])
    if re.fullmatch(r"(?:请)?(?:窗口)?最小化(?:窗口|一下)?|最小化它|最小", low):
        return build("本地快捷指令：最小化窗口（Win+Down）", [{"action": "hotkey", "keys": "win+down"}])
    if ('窗口' in low and re.search(r'最大化|最小化|放到最大|调到最大',low)
            and re.search(r'不|没|别|禁止|取消|怎么|为什么|能否|是否|[?？]|然后|再点', text)):
        return build('未调整窗口。要调整微信，请直接说“最大化微信”或“还原微信窗口”。',[])
    if "最大化" in low and "窗口" in low and len(low) <= 20:
        return build("本地快捷指令：最大化窗口（Win+Up）", [{"action": "hotkey", "keys": "win+up"}])
    if "最小化" in low and "窗口" in low and len(low) <= 20:
        return build("本地快捷指令：最小化窗口（Win+Down）", [{"action": "hotkey", "keys": "win+down"}])
    # r25: small local window move/resize via SetWindowPos (never hijacks
    # maximize/minimize/snap-left/snap-right above).
    if ("窗口" in low and len(low) <= 30) or re.fullmatch(r"(?:往|向)[上下左右]移(?:动)?(?:一点|一下)?", low):
        if re.search(r"放大|拉大|变大|大一点", low) and "最大化" not in low:
            return build("本地快捷指令：窗口放大一点（未调用模型/截图）",
                         [{"action": "window_transform", "dw": 120, "dh": 80}])
        if re.search(r"缩小|变小|小一点", low) and "最小化" not in low:
            return build("本地快捷指令：窗口缩小一点（未调用模型/截图）",
                         [{"action": "window_transform", "dw": -120, "dh": -80}])
        move_dx = -120 if re.search(r"往左|向左|左移", low) else (120 if re.search(r"往右|向右|右移", low) else 0)
        move_dy = -120 if re.search(r"往上|向上|上移", low) else (120 if re.search(r"往下|向下|下移", low) else 0)
        if move_dx or move_dy:
            return build("本地快捷指令：移动窗口一点（未调用模型/截图）",
                         [{"action": "window_transform", "dx": move_dx, "dy": move_dy}])
    if re.search(r"切换窗口|切换应用|换一个窗口|切到下一个窗口|切换程序", low) and len(low) <= 20:
        return build("本地快捷指令：切换窗口（Alt+Tab）", [{"action": "hotkey", "keys": "alt+tab"}])
    if re.search(r"(?:窗口|它)?(?:靠左|放左边|贴左边|左半屏|移到左半边|到左半边|在左边)", low) and re.search(r"窗口|靠左|放左边|左半屏|移到|贴左边", low) and len(low) <= 20:
        return build("本地快捷指令：窗口靠左分屏（Win+Left）", [{"action": "hotkey", "keys": "win+left"}])
    if re.search(r"(?:窗口|它)?(?:靠右|放右边|贴右边|右半屏|移到右半边|到右半边|在右边)", low) and re.search(r"窗口|靠右|放右边|右半屏|移到|贴右边", low) and len(low) <= 20:
        return build("本地快捷指令：窗口靠右分屏（Win+Right）", [{"action": "hotkey", "keys": "win+right"}])
    if re.fullmatch(r"(?:请)?(?:关闭|关掉|关一下|关了|关)(?:当前|这个|整个)?(?:窗口|程序|应用)", t):
        return build("本地快捷指令：关闭当前窗口（安全门需确认或已授权）",
                     [{"action": "window_close"}])
    m = re.match(r"^(?:请)?(?:关闭|关掉|关一下|关了|关)\s*(.+?)(?:窗口|程序|应用)$", t)
    if m:
        target = m.group(1).strip()
        if target in ("当前", "这个", "整个", "正在用的", "现在的", "当前这个", "当前这个窗口", ""):
            target = ""
        # Tab commands were handled above without a global shortcut.
        if "标签" not in t:
            action: dict[str, Any] = {"action": "window_close"}
            if target:
                action["title"] = target
            return build(f"本地快捷指令：关闭窗口{('「' + target + '」') if target else ''}（安全门需确认或已授权）", [action])

    # 0.5) Search the web via local open_url (no vision model).
    m = re.match(r"^(?:在)?(?:网上|网页|百度|必应|谷歌)?\s*(?:搜索|搜一下|搜一搜|搜|查一下|查一查)\s*[：:]?\s*(.{1,160})$", t)
    if m and not re.fullmatch(r"什么|啥|怎么|哪里|多少", m.group(1).strip()):
        term = m.group(1).strip()
        if term and not re.search(r"文件|窗口|应用|文件夹|记录|日志", term):
            return build(f"本地快捷指令：搜索「{term[:40]}」（默认浏览器，未调用模型/截图）",
                         [{"action": "open_url", "url": "https://www.baidu.com/s?wd=" + quote(term)}])

    # 1) scroll: "向下滚动 3 格" / "scroll down 3" / natural variants
    for direction, words in _SCROLL_WORDS.items():
        for w in words:
            pat = r"^(?:请|麻烦)?\s*" + re.escape(w) + r"(?:\s*" + _NUM_PAT + r")?(?:\s*(?:格|次|行|下))?\s*$"
            m = re.match(pat, low, flags=re.I)
            if m:
                amount = _parse_number(m.group(1), 3)
                return build(f"本地快捷指令：{direction}滚动 {amount} 格（未调用模型/截图）", [{"action": "scroll", "direction": direction, "amount": amount}])
    m = re.match(r"^(?:请)?(?:滚动|scroll)\s*" + _NUM_PAT + r"\s*(?:格|次|行)?$", low)
    if m:
        amount = _parse_number(m.group(1), 3)
        return build(f"本地快捷指令：向下滚动 {amount} 格（未调用模型/截图）", [{"action": "scroll", "direction": "down", "amount": amount}])
    ext = _extended_scroll(low)
    if ext:
        direction, amount = ext
        return build(f"本地快捷指令：{direction}滚动 {amount} 格（未调用模型/截图）",
                     [{"action": "scroll", "direction": direction, "amount": amount}])

    # 2) open allowlisted app: "打开计算器" / "open calculator"
    # 1.5) explicit website opening (must be checked before the app whitelist):
    site = parse_website_command(raw)
    if site:
        return build(f"本地快捷指令：打开网站 {site['url']}（默认浏览器，未调用模型/截图）",
                     [{"action": "open_url", "url": site["url"]}])
    m = re.match(r"^(?:请|麻烦)?\s*(?:打开|启动|开一下|open|launch|start)\s*(.+)$", t, flags=re.I)
    if m:
        target = _clean(m.group(1)).lower()
        # strip polite suffix / quotes
        target = target.strip("「」\"' ")
        app = _APP_WORDS.get(target)
        if app:
            return build(f"本地快捷指令：打开 {app}（未调用模型/截图）", [{"action": "open", "app": app}])
        # Unknown app → do NOT silently call a model that cannot open arbitrary apps; let caller explain.
        return None

    # 4) single key: "按回车" / "按 Esc" / "press enter"
    m = re.fullmatch(r'(?:请)?(?:用键盘)?(?:按一下|按下|按|press)\s*(?:键盘上的?)?([a-z0-9\u4e00-\u9fff]+?)\s*(?:键)?', low)
    if m and not re.search(r'能不能|可不可以|是否|可以吗|[？?]', text):
        name = m[1]
        key = _KEY_WORDS.get(name) or _KEY_WORDS.get(name+'键')
        if re.fullmatch(r'(?:向|方向)?[上下左右]', name):
            key = _KEY_WORDS[name[-1]]
        if re.fullmatch(r'[a-z0-9]|f(?:[1-9]|1[0-2])', name):
            key = name
        if key:
            return build(f'本地快捷指令：按键 {key}（不移动鼠标）', [{'action':'key','keys':key}])

    # 5) named hotkeys / words: "复制" / "显示桌面" / "按 Ctrl+C" / "press ctrl+c"
    if low in _HOTKEY_WORDS:
        hk = _HOTKEY_WORDS[low]
        return build(f"本地快捷指令：快捷键 {hk}（未调用模型/截图）", [{"action": "hotkey", "keys": hk}])
    m = re.match(r"^(?:请)?(?:按下?|按一下|press)\s*((?:ctrl|alt|shift|win|cmd)\s*\+\s*[a-z0-9]+(?:\s*\+\s*[a-z0-9]+)?)$", low, flags=re.I)
    if m:
        hk = m.group(1).replace(" ", "")
        return build(f"本地快捷指令：快捷键 {hk}（未调用模型/截图）", [{"action": "hotkey", "keys": hk}])

    # 6) wait: "等待 1 秒" / "wait 500ms"
    m = re.match(r"^(?:请)?(?:等待|等一下|wait)\s*" + _NUM_PAT + r"\s*(毫秒|ms|秒|s)$", low)
    if m:
        n = _cn_or_int(m.group(1))
        if n is None:
            return None
        ms = n if m.group(2) in ("毫秒", "ms") else n * 1000
        ms = max(100, min(5000, ms))
        return build(f"本地快捷指令：等待 {ms} ms（未调用模型/截图）", [{"action": "wait", "ms": ms}])

    return None
