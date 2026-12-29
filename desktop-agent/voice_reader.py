"""Local last-answer reader. Nothing in this module operates another window."""
from __future__ import annotations

import re
import unicodedata
import uuid


DEFAULT_FONT = 14
FONT_ACTIONS = {'larger', 'smaller', 'size', 'reset'}
NAVIGATION = {'next', 'prev', 'top', 'bottom'}
COMMANDS = FONT_ACTIONS | NAVIGATION | {'show', 'expand', 'collapse'}
_ANSWER = r'(?:(?:上(?:一)?条|上一个|上一段|刚才|刚刚|之前|这条|这个|当前|你的|助手)(?:的)?)?(?:回答|回复|答复|答案|正文|全文|长文|阅读区|阅读窗口)'
_SIZE = r'(?:字号|字体|文字|字儿?|字體|文本|字幕)'
_SURFACE = r'(?:(?:语音)?助手|迷你小窗|小窗口?|浮窗|悬浮窗|声纹球|小球|紧凑模式|回答面板|字幕窗|气泡)'
_SUBJECT = (rf'(?:这个|这段|这些|这里的|你的|上面的|当前的)?'
            rf'(?:{_SURFACE}(?:里|上|里面|上面)?的?)?(?:{_ANSWER}的?)?'
            rf'(?:字幕的?)?{_SIZE}(?:大小)?')
_STEP = r'(?:一?点点?儿?|一些|些|一号|两号|一下|下)'
_SCALE = r'(?:放大|缩小|缩放|调[大小]|变[大小]|增大|加大|减小|改[大小])'
_DICTATION = re.compile(r'输入|键入|打字|打出|写下|写入|粘贴|发送|发给|发到|发消息|发一[句条]|'
                        r'告诉|回复[他她对]|转发|复制|搜索|翻译|朗读|(?:对|跟).{1,12}说')
_SCREEN = r'(?:桌面|屏幕|显示器|画面)'
_EXTERNAL = re.compile(rf'微信|系统|电脑|{_SCREEN}|浏览器|网页|页面|网站|聊天|文档|表格|记事本|'
                       r'应用|软件|程序|视频|钉钉|飞书|Windows|WeChat|Chrome|Edge|Word|Excel|WPS|QQ', re.I)
_CHINESE_SIZE = {
    ('十' if n < 20 else '二十') + ('一二三四五六七八九'[n%10-1] if n%10 else ''):n
    for n in range(10,30)
}
_PAGING = {
    'next': r'(?:翻页|下(?:一|1)?(?:屏|页)|(?:向|往)?下(?:翻|滚动?|滑)(?:一页|一屏|一下|一点)?|翻到下(?:一|1)?页|继续往下(?:看|读))',
    'prev': r'(?:上(?:一|1)?(?:屏|页)|(?:向|往)?上(?:翻|滚动?|滑)(?:一页|一屏|一下|一点)?|翻到上(?:一|1)?页)',
    'top': r'(?:回到|跳到|翻到|滚到|返回|看)(?:最)?(?:开头|顶部|顶端|前面|上面|第一屏|第一页)',
    'bottom': r'(?:回到|跳到|翻到|滚到|返回|看)(?:最)?(?:末尾|底部|底端|后面|下面|结尾|最后一屏|最后一页)',
}


def _normalize(text: str) -> str:
    # Keep question marks, negation and quotes intact. Never apply these
    # substitutions to the actual transcript, a chat name or dictation.
    s = unicodedata.normalize('NFKC', text).strip().rstrip('。.!！')
    s = re.sub(r'[\s,，、。]+','',s)
    s = re.sub(r'^(?:嗯|哦|呃|请你?|麻烦你?|你(?!的)|帮我|帮忙|给我|现在|再|然后|把|将){0,9}+','',s)
    return re.sub(r'(?:吧|呀|啊|谢谢){1,2}$','',s)


def _font_command(s):
    # Require a text object and a single, consistent direction. Repeated ASR
    # words are emphasis, not multiple steps. “字太小” means *increase*.
    s = s.removeprefix('继续')
    for action, direction, verbs, complaint in (
        ('larger', '大', r'(?:放大|调大|加大|增大|变大|改大)', '小'),
        ('smaller', '小', r'(?:缩小|调小|减小|变小|改小)', '大'),
    ):
        change = rf'(?:再|帮我|给我)?(?:{verbs}){{1,3}}{_STEP}?'
        reason = rf'(?:还是|还|实在)?(?:太|有点|有些|好|很|特别){complaint}了?'
        if re.fullmatch(rf'{_SUBJECT}(?:{change}|再?{direction}{_STEP}?|{reason}(?:{change})?)'
                        rf'|{change}{_SUBJECT}(?:{reason}|{_STEP})?', s):
            return action, None
    if re.fullmatch(rf'(?:恢复|重置|还原)(?:默认|原来)?{_SUBJECT}|{_SUBJECT}(?:恢复默认|重置|还原)', s):
        return 'reset', None
    m = re.fullmatch(rf'{_SUBJECT}(?:设置|调节|调|改|设|放大|缩小)?(?:为|成|到)?'
                     r'(\d{1,3}|[一二两三四五六七八九十]{1,3})(?:号|像素|px)?', s, re.I)
    if m:
        raw = m[1].replace('两','二')
        return 'size', int(raw) if raw.isdecimal() else _CHINESE_SIZE.get(raw, 0)
    return None


def parse(text: str, *, reading=False, preview=False):
    """Only consume ordinary paging while the user is actually reading."""
    if not isinstance(text,str) or not text or len(text)>80:
        return None
    s = _normalize(text)
    if re.fullmatch(rf'(?:展开|打开|查看|显示|放开|看)(?:一下)?{_ANSWER}(?:全文|完整内容|全部内容)?|{_ANSWER}(?:展开|显示全部|显示完整|看全文)|(?:显示|查看|展开)(?:完整|全部)(?:的)?(?:回答|回复|内容|答案)|进入阅读模式',s):
        return 'expand',None
    if re.fullmatch(rf'(?:收起|折叠|合上|关闭){_ANSWER}|{_ANSWER}(?:收起|折叠)|退出阅读模式|收起全文',s) or (reading and s in ('收起','折叠','收起来')):
        return 'collapse',None
    if re.fullmatch(r'(?:再看|重看|重新显示)(?:一次)?(?:刚才的|上条|上一条|上次的)?(?:回答|回复|答案)',s):
        return 'show',None
    article = re.match(rf'^{_ANSWER}(?:的)?',s)
    tail = s[article.end():] if article else s
    if preview and s == '翻页':
        return 'next', None
    if article or reading:
        # Local ASR can transcribe a standalone 屏 as 瓶 and 字号 as 四号.
        # These aliases exist *only* in the reader; do not globally rewrite
        # dictation, page commands, chat names or a calendar date.
        tail = re.sub(r'^([上下])(?:一|1)[瓶平评频]$',r'\1一屏',tail)
        tail = re.sub(r'^(?:4号|四号|字号)(?:掉|调)到(?=\d{2}(?:号)?$)','字号调到',tail)
        for action,pattern in _PAGING.items():
            if re.fullmatch(pattern,tail):
                return action,None
    return _font_command(tail)


def is_display_request(text: str) -> bool:
    """Guard, NOT authorization: non-commands must not become desktop zoom.

    Do not treat dictated content, app names or window-resize commands as a
    request to change the reader. Only parse() authorizes an actual change.
    """
    if not isinstance(text, str) or not text:
        return False
    s = _normalize(text)
    if _DICTATION.search(s):
        return False
    command = parse(text)
    if command and command[0] in FONT_ACTIONS:
        return True
    if re.search(r'字号|字体|字體|文字|字幕|文本|(?<![名数签写错单])字', s):
        return bool(re.search(rf'{_SCALE}|[大小](?:点|一点|一些|了)|(?:太|有点|有些|很|好)[大小]|'
                              r'大小|恢复默认|重置|还原|调到|改成|设置为|\d+号|看不清|(?:怎么|如何)调', s))
    if s == '缩小成小窗':  # existing command for the mini orb, not text scaling
        return False
    # Intercept screen zoom without authorizing a font change or swallowing
    # window commands such as 放大微信. The UI supplies local feedback only.
    if re.search(_SCREEN, s) and re.search(rf'{_SCALE}|最[大小]化?|[大小]{_STEP}', s):
        return True
    if re.search(rf'{_SURFACE}|{_ANSWER}|网页|页面', s) and re.search(_SCALE, s):
        return True
    if '缩放' in s and _EXTERNAL.search(s):
        return True
    return bool(re.fullmatch(rf'(?:别|不要|不用|怎么|如何|能不能|可以|再|帮我|给我|这个|它|这儿|这里)*'
                             rf'(?:放大|缩小|缩放){{1,3}}(?:这个|它|这里|{_STEP}|了|吗|呢|\?)*', s))


def is_external_font_request(text: str) -> bool:
    """Distinguish explicit external text from an unclear assistant request."""
    if not is_display_request(text):
        return False
    first = re.split(r'然后|接着|再打开|并打开', _normalize(text), maxsplit=1)[0]
    return bool(_EXTERNAL.search(first))


class AnswerReader:
    def __init__(self, cfg):
        value = (cfg.get('ui') or {}).get('answer_font_size', DEFAULT_FONT)
        self.font_size = value if type(value) is int and 12<=value<=24 else DEFAULT_FONT
        self.seq = 0
        self.close()

    def close(self):
        self.key = self.text = self.command = ''
        self.expanded = False
        self._preview = False

    def remember(self, result, *, preview=True):
        self.close()
        if (result.get('cancelled') or not result.get('ok') or result.get('error')
                or result.get('error_code') or result.get('ignored') or result.get('route') in ('ignore', 'stop')):
            return
        self.text = str(result.get('say') or '').strip()
        if self.text:
            self.key = uuid.uuid4().hex
            self._preview = preview and not (result.get('executed') or result.get('unverified'))

    def caption_text(self, result):
        """Only re-show a successful answer, never a command, failure or draft."""
        if not self._preview:
            return ''
        if result is not None and (not result.get('ok') or result.get('cancelled') or result.get('error')
                or result.get('error_code') or str(result.get('say') or '').strip() != self.text):
            return ''
        return self.text

    def state(self, result, *, hidden=False):
        text = '' if hidden or self.text==(result or {}).get('say') else self.text
        return dict(key='' if hidden else self.key, text=text, expanded=not hidden and self.expanded,
                    font_size=self.font_size,seq=self.seq,command='' if hidden else self.command)

    def apply(self, command, value, save_font):
        if command not in COMMANDS:
            raise ValueError('未知阅读指令')
        if command not in FONT_ACTIONS and not self.text:
            raise ValueError('还没有可以展开的回答。')
        if command in FONT_ACTIONS:
            size = {'larger':min(self.font_size+2,24), 'smaller':max(self.font_size-2,12),
                    'reset':DEFAULT_FONT, 'size':value}[command]
            if type(size) is not int or not 12<=size<=24:
                raise ValueError('请指定 12 到 24 之间的字号。')
            if size != self.font_size:
                save_font(size)
                self.font_size = size
            msg = f'回答字号：{size}'
        else:
            self.expanded = command != 'collapse'
            msg = '回答已收起' if not self.expanded else '正在阅读上条回答'
        self.command = command
        self.seq += 1
        return msg
