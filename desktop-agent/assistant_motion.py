"""Only move the assistant's own window, never translate a panel request to a drag."""
from __future__ import annotations

import re


_PREFIX = r'(?:(?:好的?|那|嗯|现在|请你?|麻烦你?|帮我|给我|我(?:现在)?(?:需要|想让|让)你|你(?!(?:的|这个|自己))){0,6})'
_PANEL = (r'(?:(?:你(?:自己)?的?|助手的?)?(?:这个|那个)?(?:语音助手|助手面板|悬浮球|悬浮窗|声纹球|小球|浮窗|小窗)'
          r'|(?:你(?:自己)?的?|助手的?)(?:这个|那个)?(?:窗口|弹窗|面板)|你自己)')
_MOVE = r'(?:移(?:动)?|挪(?:动)?|拖(?:动)?|拖到|拖拽|拉)'
_DIRECTION = r'(?P<direction>[上下左右])(?:边|面|方|侧)?'
_STEP = r'(?:一?点点?儿?|一些|一下|一点距离)?'
_CORNER = r'(?P<corner>左上|右上|左下|右下)角'
_REQUEST = re.compile(
    rf'{_PREFIX}(?:(?:把|将|让)?(?:{_MOVE}(?:一下)?)?){_PANEL}(?:给我|再|稍微)?'
    rf'(?:(?:往|向|朝){_DIRECTION}{_MOVE}{_STEP}|{_MOVE}(?:到|至)?(?:屏幕|桌面)?(?:的)?'
    rf'(?:{_CORNER}|(?P<edge>[上下左右])(?:边|面|方|侧|角|端)|(?P<center>中间|中央))'
    rf'|(?P<short>[上下左右])移{_STEP})'
    r'(?:吧|啊|谢谢)?(?:(?:别|不要)再?挡(?:住|着)?(?:我的?)?(?:视线|屏幕|内容|文字|页面|操作|鼠标|'
    r'看(?:这(?:个|些)?)?(?:东西|页面|内容|评论|网页|视频|屏幕|文字|商品|字)|这(?:个|边)的?字)?(?:了|啊)?)?'
)


def parse(text):
    if not isinstance(text, str) or len(text) > 96 or not text.isprintable():
        return None
    s = re.sub(r'[ ,，、]+', '', text).rstrip('。.!！~～')
    m = _REQUEST.fullmatch(s)
    if m:
        return m['corner'] or m['center'] or m['edge'] or m['direction'] or m['short']
    # An unknown motion involving the assistant must not reach the external
    # pointer planner, even when the utterance contains a correction/aside.
    if (not re.match(rf'{_PREFIX}(?:输入|打字|键入|写下|粘贴|发送|搜索)',s)
            and re.search(r'悬浮球|声纹球|助手面板|你的?(?:这个)?(?:悬?浮窗|弹窗|小球|小窗)',s)
            and re.search(r'拖|往[上下左右]|[上下左右]移|移动|挪|挡|移到|移开',s)):
        return 'clarify'
    return None


def position(direction, rect, area, dpr):
    """Return physical coordinates wholly inside this monitor's work area."""
    x, y, w, h = rect
    left, top, right, bottom = area
    right -= w
    bottom -= h
    if w < 1 or h < 1 or right < left or bottom < top:
        raise ValueError('invalid window or work area')
    inset = max(0, round(12 * dpr))
    step = max(1, round(100 * dpr))
    if direction in ('中间', '中央'):
        x, y = (left + right) // 2, (top + bottom) // 2
    elif direction in ('左上','右上','左下','右下'):
        x = left + inset if '左' in direction else right - inset
        y = top + inset if '上' in direction else bottom - inset
    else:
        dx, dy = {'左':(-1,0),'右':(1,0),'上':(0,-1),'下':(0,1)}[direction]
        x, y = x + dx*step, y + dy*step
    return max(left, min(x,right)), max(top, min(y,bottom))
