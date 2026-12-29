"""Parse only explicit product fields from pre-filtered, visible page text."""
from __future__ import annotations

import re
import unicodedata
from typing import Callable


_PAGE = r'(?:(?:当前(?:打开的)?(?:这个)?|这个|本|此|这一)(?:网页|页面)|(?:当前|本|此|这一?)页)'
_OBJECT = rf'{_PAGE}(?:上|中|里)?的?(?:(?:全部|所有|可见)的?)?商品(?:的)?(?:信息|详情)'
_BOOK = r'(?:表格|(?:excel|xlsx)(?:表格|文件|工作簿)?)'
_DESKTOP = r'(?:我的|电脑)?桌面(?:上)?'
_VERB = r'(?:提取|采集|收集|抓取)'
_COMMAND = re.compile(
    rf'(?:请你?|麻烦你?)?(?:帮我)?(?:(?P<verb>{_VERB}|导出)(?:一下)?{_OBJECT}'
    rf'|(?:把|将){_OBJECT}(?P<post>{_VERB}(?:下来|出来)?)?)'
    rf',?(?:然后|并且|并|再)?(?:(?:(?:导出|保存|写入|存)(?:到|至|在)|(?P<direct>到|至))'
    rf'{_DESKTOP}的?{_BOOK}(?:里|中)?|(?:导出为|保存为|整理成|生成){_BOOK},?(?:并|再|然后)?'
    rf'(?:保存|存)(?:到|至|在){_DESKTOP})(?:吧)?[。.!]?', re.I)


def parse_command(text: str) -> dict | None:
    """Require a complete current-page command with desktop and workbook."""
    if not isinstance(text, str) or len(text) > 180:
        return None
    match = _COMMAND.fullmatch(re.sub(r'\s+', '', unicodedata.normalize('NFKC', text)))
    if not match or (match['direct'] and not (match['verb'] or match['post'])):
        return None
    return {'action': 'page_export', 'format': 'products'}


COLUMNS = ('商品名称', '价格', '规格', '型号', '品牌', '货号')
_LABELS = {key: key for key in COLUMNS}
_LABELS.update({'商品名': '商品名称', '品名': '商品名称', '商品标题': '商品名称',
                '商品价格': '价格', '售价': '价格', '单价': '价格', '商品货号': '货号'})
_KEY = '|'.join(sorted(_LABELS, key=len, reverse=True))
_FIELD = re.compile(rf'({_KEY})(?: *[:：] *(.*)| +(.+))?')
_NEXT = re.compile(rf'(?<! )(?: *[；;|｜，,] *| +)(?=(?:{_KEY}) *[:：])')
_PRICE = re.compile(r'(?:[¥￥$]|人民币|RMB|CNY)? *[0-9]{1,8}(?:\.[0-9]{1,2})? *元?', re.I)
_TEXT = re.compile(r'[一-鿿a-zA-Z0-9Ａ-Ｚａ-ｚ０-９][一-鿿a-zA-Z0-9Ａ-Ｚａ-ｚ０-９ .·_+*/×%°℃()（）【】\-]*')
_PRIVATE = re.compile(
    r'电话|手机号|联系|姓名|用户|收件|收货|地址|邮箱|微信|客服|密码|验证码|证件|身份证|'
    r'订单|支付|付款|实付|结算|金额|银行|卡号|账号|帐号|账户|余额|转账|下单|购买|购物车|登录|注册|'
    r'首页|返回|收藏|推荐|猜你喜欢|更多|下一页|上一页|加入|详情|评价|促销|优惠|'
    r'http|password|email|\bphone|payment|account|address|token', re.I)


def _valid(key, value):
    # Check a compact copy for disguised numbers/keywords; never rewrite values.
    if not value or len(value) > (96 if key == COLUMNS[0] else 48):
        return False
    compact = re.sub(r'[^一-鿿a-zA-Z0-9]', '', unicodedata.normalize('NFKC', value))
    if (_PRIVATE.search(compact) or re.search(r'\d{10}', compact) or compact in _LABELS
            or re.search(r'www\.|\.[a-z]{2,}', value, re.I)):
        return False
    if key == '价格':
        return bool(_PRICE.fullmatch(value))
    return bool(_TEXT.fullmatch(value)) and not (key == COLUMNS[0] and compact.isdecimal())


def rows(lines: list[str], stop: Callable[[], bool]) -> list[tuple[str, ...]]:
    """Return data only, in COLUMNS order. Empty cells mean absent fields.

    A name starts a record. Unknown lines end it; a bare key consumes only
    its immediate neighbour. Reject ambiguous/oversized/cancelled batches as
    a whole, never returning a prefix. Exceptions from stop propagate.
    """
    if not isinstance(lines, (list, tuple)) or len(lines) > 50000:
        return []
    result, current, pending = [], {}, None
    orphan = False
    size = 0

    def finish():
        if len(current) > 1:
            result.append(tuple(current.get(key, '') for key in COLUMNS))
        current.clear()

    for line in lines:
        if stop() or not isinstance(line, str) or len(line) > 512:
            return []
        size += len(line)
        if size > 2_000_000 or len(result) > 1000:
            return []
        for part in _NEXT.split(line.strip(' ')):
            match = _FIELD.fullmatch(part)
            if pending:
                if match or not _valid(pending, part):
                    return []
                current[pending], pending = part, None
                continue
            if not match:
                finish()
                orphan = False
                continue
            key = _LABELS[match[1]]
            if key == COLUMNS[0]:
                if orphan or len(current) == 1:
                    return []  # Two names without a field: possible table columns.
                finish()
            elif not current:
                orphan = True  # A run with fields preceding names has no reliable order.
                continue
            if key in current:
                return []  # No evidence for which value belongs to this product.
            value = match[2] or match[3]
            if not value:
                pending = key
            elif _valid(key, value):
                current[key] = value
            else:
                return []
    if len(current) == 1:
        return []
    finish()
    return [] if stop() or pending or len(result) > 1000 else result
