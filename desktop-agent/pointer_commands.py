"""Single, explicit commands for the assistant pointer. No desktop or model access."""
from __future__ import annotations

import re
import unicodedata


_EXPLICIT_POSITION = re.compile(
    r'(?:鼠标|指针|光标).{0,10}(?:移|挪|放到|指向|定位|停在|悬停)|'
    r'(?:移动?|挪动?).{0,10}(?:鼠标|指针|光标)|'
    r'\b(?:move|place|position|point|hover|put|nudge)\b.{0,26}\b(?:mouse|pointer|cursor)\b', re.I)
_IMPLICIT_POSITION = re.compile(
    r'^(?:请你?|麻烦你?|劳驾|帮我|帮忙|给我|替我|你|现在|先|再|然后|接着|直接|只要|只需|只|仅需|仅|就|能不能|可不可以|能否|可以|我想让你|我需要你|我想|我要|嗯|呃|\s|[,，:：。]){0,20}+'
    r'(?:指向|指到|指一下|指一指|移(?:动)?(?:一下)?[到至]|挪(?:动)?[到至]|悬停(?:在|到|于)?|定位(?:到|至))'
    r'|^(?:(?:please|can you|could you|would you|just|only|now|then|first)\b[\s,:]*)*'
    r'(?:point\s+(?:at|to|toward[s]?)|move\s+(?:to|over)|hover\s+(?:on|over|at)|point\s+out)\b', re.I)


def pointing_only(text: str) -> bool:
    """Classify the original request, not a generated action or prior-turn text."""
    s = unicodedata.normalize('NFKC', str(text or '')).strip()
    s = ''.join(c for c in s if unicodedata.category(c) != 'Cf')
    s = re.sub(r'(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])', '', s)
    if s.startswith('【长任务'):
        # Scope the check to the actual goal and step, not previous results.
        fields = re.findall(r'(?m)^(?:【长任务[^\n】]*】总目标|当前子步骤):([^\n]*)',s)
        return any(pointing_only(t) for t in fields if not t.startswith('【长任务'))
    # Literal dictation is data, not a request to point at something.
    if re.match(r'^(?:请|帮我|请帮我)?(?:输入(?:文字|文本)?|打字|type\b)', s, re.I):
        return False
    if _EXPLICIT_POSITION.search(s):
        return True
    # Keep existing window-management commands distinct from pointing.
    if re.match(r'^(?:请|帮我|先|把)*(?:移动?|挪动?)(?:到|至)?(?:左|右)半(?:屏|边)$',s):
        return False
    return bool(_IMPLICIT_POSITION.match(s))


_MOUSE = r"(?:你的|你自己的|助手的?)?(?:虚拟|独立)?(?:鼠标(?:指针)?|指针)"
_EN_MOUSE = r"(?:(?:the|your) )?(?:mouse(?: pointer)?|pointer|cursor)"
_MOVE = r"(?:移动?|挪动?)"
_MOVING = rf"(?:[把将]?{_MOUSE}{_MOVE}|{_MOVE}{_MOUSE})"
_HERE = (rf"(?:这里|这儿|此处|这个位置|当前位置|当前坐标|当前{_MOUSE}位置|{_MOUSE}的?(?:当前|所在)?位置|"
         r"here|(?:the )?current (?:mouse |pointer )?position)")
_NUMBER = r"(?:[0-9]+|[零〇一二两三四五六七八九十百千万]+)"
_SIGNED = rf"[-负]?{_NUMBER}"
_SMALL = r"(?:一小?点点?儿?|一下|少许|a bit)"
_DELTA = rf"(?:{_SMALL}|{_NUMBER}(?:个?像素| *px)?)"
_DIRECTIONS = {"上": "up", "下": "down", "左": "left", "右": "right"}
_NUDGE_PX = 20

# Exact extrema and center in the same 0..1000 space as actions.norm_to_px.
_LANDMARKS = (
    (r"正?(?:中央|中间|中心点?)|正中|cent(?:er|re)", 500, 500),
    (r"左上角|(?:top|upper)[ -]left(?: corner)?", 0, 0),
    (r"右上角|(?:top|upper)[ -]right(?: corner)?", 1000, 0),
    (r"左下角|(?:bottom|lower)[ -]left(?: corner)?", 0, 1000),
    (r"右下角|(?:bottom|lower)[ -]right(?: corner)?", 1000, 1000),
    (r"(?:最左边|左[侧边]正?中间?)|center left", 0, 500),
    (r"(?:最右边|右[侧边]正?中间?)|center right", 1000, 500),
    (r"(?:最上边|顶部|上边)(?:正?中间?)?|top center", 500, 0),
    (r"(?:最下边|底部|下边)(?:正?中间?)?|bottom center", 500, 1000),
)


def _number(s: str) -> int | None:
    """Read whole pixels/detents. Don't guess at omitted units such as 一百二."""
    if s.isascii() and s.isdigit():
        return int(s)
    s = s.replace("〇", "零").replace("两", "二")
    if s == "零":
        return 0
    if s.startswith("十"):
        s = "一" + s
    total = previous = 0
    while s:
        m = re.match(r"(零?)([一二三四五六七八九])([十百千万]?)", s)
        if not m:
            return None
        zero, digit, unit = m.groups()
        scale = {"": 1, "十": 10, "百": 100, "千": 1000, "万": 10000}[unit]
        if (previous and scale >= previous) or bool(zero) != (previous > 10 * scale):
            return None
        total += "零一二三四五六七八九".index(digit) * scale
        previous, s = scale, s[m.end():]
    return total


def _clean(text: str) -> str:
    # Keep coordinate separators, question marks, negatives and connectors.
    s = text.lower().translate(str.maketrans("，：－（）０１２３４５６７８９", ",:-()0123456789"))
    s = re.sub(r"(?<=[\u4e00-\u9fff]) | (?=[\u4e00-\u9fff])", "", " ".join(s.split()))
    s = s.rstrip("。.!！ ")
    for _ in range(4):
        s = re.sub(r"^(?:现在|请你?|麻烦你?|帮我|帮忙|替我|给我|直接|你(?!的|自己的)|please ),? *", "", s)
    s = re.sub(r",? *(?:谢谢|please)$", "", s)
    return re.sub(r",? *(?:吧|呀|啊|啦|(?:好吗|可以吗|行吗)[？?]?)$", "", s).strip()


def _pixels(x: int, y: int, size: tuple[int, int]) -> dict:
    w, h = size
    if not (0 <= x < w and 0 <= y < h):
        return {"action": "ask", "text": f"位置超出屏幕，请指定横坐标 0 到 {w - 1}、纵坐标 0 到 {h - 1} 以内的位置。"}
    # Integer rounding here would lose individual pixels on high-DPI displays.
    return {"x": x * 1000 / max(1, w - 1), "y": y * 1000 / max(1, h - 1)}


def _target(s: str, size: tuple[int, int], position: tuple[int, int] | None) -> dict | None:
    if re.fullmatch(_HERE, s):
        if position is None:
            return {"action": "ask", "text": "助手指针还没有定位。请先说“把鼠标移到屏幕中间”或指定像素坐标。"}
        return _pixels(*position, size)

    s = re.sub(r"^(?:屏幕(?:的)?|(?:the )?screen |the )", "", s)
    s = re.sub(r" of (?:the )?screen$", "", s)
    for pattern, x, y in _LANDMARKS:
        if re.fullmatch(pattern, s):
            return {"x": x, "y": y}

    s = re.sub(r"^(?:(?:像素)?坐标:?|coordinates?:? )", "", s).strip()
    if s.startswith("(") and s.endswith(")"):
        s = s[1:-1].strip()
    m = (re.fullmatch(rf"({_SIGNED})(?: *[,、] *| +)({_SIGNED})", s)
         or re.fullmatch(rf"x *[=:]? *({_SIGNED}) *,? *y *[=:]? *({_SIGNED})", s))
    if not m:
        return None
    x, y = (_number(n.lstrip("-负")) for n in m.groups())
    if x is None or y is None:
        return None
    return _pixels(-x if m[1][0] in "-负" else x, -y if m[2][0] in "-负" else y, size)


def _at(action: str, point: dict | None, **fields) -> dict | None:
    if not point or "action" in point:  # unmatched, or an explanation rather than coordinates
        return point
    return {"action": action, **point, **fields}


def parse_command(text: str, size: tuple[int, int], position: tuple[int, int] | None) -> dict | None:
    """Parse one utterance, using only the caller's remembered assistant pixel position."""
    if not text or len(text) > 128 or min(size) <= 0:
        return None
    s = _clean(text)

    # Movement needs an explicit subject: e.g. 往右移一点 already means window movement.
    m = (re.fullmatch(rf"[把将]?{_MOUSE}[向往朝]?([上下左右])(?:边|侧)?{_MOVE}({_DELTA})", s)
         or re.fullmatch(rf"(?:{_MOVING}|[把将]?{_MOUSE})[向往朝到]([上下左右])(?:边|侧)?({_DELTA})", s)
         or re.fullmatch(rf"(?:move|nudge) {_EN_MOUSE} (up|down|left|right) (a bit|[0-9]+)(?: *(?:pixels?|px))?", s))
    if m:
        direction, distance = m.groups()
        direction = _DIRECTIONS.get(direction, direction)
        step = (_NUDGE_PX if re.fullmatch(_SMALL, distance)
                else _number(re.sub(r"(?:个?像素| *px)$", "", distance)))
        if not step:
            return None
        x, y = position if position is not None else (size[0] // 2, size[1] // 2)
        if not (0 <= x < size[0] and 0 <= y < size[1]):
            return _pixels(x, y, size)
        dx, dy = {"left": (-step, 0), "right": (step, 0), "up": (0, -step), "down": (0, step)}[direction]
        return _at("move", _pixels(x + dx, y + dy, size))

    m = re.fullmatch(rf"(?:{_MOVING}(?:到|至)|[把将]?{_MOUSE}(?:放到|定位到)|move {_EN_MOUSE} to )(.+)", s)
    if m:
        return _at("move", _target(m[1], size, position))

    # Bare scroll commands must still take the original router path.
    m = (re.fullmatch(rf"(?:用|让)?{_MOUSE}(?:滚轮)?(在这里)?[往向朝]([上下左右])滚动?(?:({_NUMBER})(?:格|行|下|次)?)?", s)
         or re.fullmatch(rf"(?:use {_EN_MOUSE} to scroll|scroll {_EN_MOUSE})( here)? (up|down|left|right)(?: ([0-9]+)(?: notches| steps)?)?", s))
    if m:
        here, direction, count = m.groups()
        amount = _number(count) if count else 3
        if amount is None or not 1 <= amount <= 10:
            return None
        fields = {"direction": _DIRECTIONS.get(direction, direction), "amount": amount}
        if here or position is not None:
            return _at("scroll", _target("这里", size, position), **fields)
        return {"action": "scroll", **fields}

    # Parse both endpoints before asking about a missing position; a compound or
    # named command (e.g. 把这里拖到微信) is not a local coordinate instruction.
    m = (re.fullmatch(rf"(?:用{_MOUSE})?[把将从]?(.+?)拖[动拽]?(?:到|至)(.+)", s)
         or re.fullmatch(rf"(?:用{_MOUSE})?拖[动拽]?(.+?)(?:到|至)(.+)", s)
         or re.fullmatch(r"drag (?:from )?(.+?) to (.+)", s))
    if m:
        if all(re.fullmatch(_HERE, t) for t in m.groups()):
            return None
        start, end = (_target(t, size, position) for t in m.groups())
        if not start or not end:
            return None
        if "action" in start:
            return start
        if "action" in end:
            return end
        # A zero-length drag may turn into a click. On an even-width display
        # a normalized center and its remembered physical pixel differ slightly.
        def pixel(point):
            return tuple(round(point[k] / 1000 * (n - 1)) for k, n in zip(("x", "y"), size))

        if pixel(start) == pixel(end):
            return None
        return {"action": "drag", **start, "x2": end["x"], "y2": end["y"], "button": "left"}

    click = r"(?:(?:左键|右键|中键)?(?:点击|单击|双击|点)(?:一下)?|右击|左击)"
    m = (re.fullmatch(rf"(?:用?{_MOUSE})?({click})(?:在)?(.+)", s)
         or re.fullmatch(rf"(?:use {_EN_MOUSE} to )?((?:(?:double|right|left|middle)[ -])?click) (?:on )?(.+)", s))
    if m:
        verb, target = m.groups()
    elif m := re.fullmatch(rf"(?:用?{_MOUSE})?在(.+?)({click})", s):
        target, verb = m.groups()
    else:
        return None
    button = "right" if verb.startswith(("右", "right")) else "middle" if verb.startswith(("中", "middle")) else "left"
    clicks = 2 if verb.startswith(("双", "double")) or "双击" in verb else 1
    return _at("click", _target(target, size, position), button=button, clicks=clicks)
