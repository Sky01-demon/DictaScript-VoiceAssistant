"""Offline extraction of one explicitly described, public product. No DOM or I/O."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from time import monotonic

import product_rows


_LIMIT = 1 << 20
_VOID = set('area base br col embed hr img input link meta param source track wbr'.split())
_SKIP = set('form button input textarea select option script style template noscript iframe '
            'object svg canvas nav footer aside dialog menu video audio pre code details '
            'xmp plaintext noembed noframes comment address'.split())
_NONPUBLIC = re.compile(r'推荐|猜你喜欢|相关商品|相似商品|看了又看|为你精选|热销榜|评论|评价|'
                        r'买家秀|个人信息|订单信息|支付信息|商家信息|用户信息|收货信息|'
                        r'recommended|relatedproducts|customersalsobought|reviews|comments', re.I)
_UNSAFE = re.compile(
    r'hidden|invisible|sr-only|display:none|visibility:(?:hidden|collapse)|opacity:0|font-size:0|'
    r'recommend|related|similar|suggest|carousel|upsell|cross-sell|review|comment|rating|'
    r'customer|user|profile|account|order|address|payment|checkout|cart|seller|merchant|'
    r'推荐|猜你喜欢|相关商品|评价|评论|用户|个人|商家|订单|支付|收货|登录', re.I)
_GATE = re.compile(
    r'访问被拒|拒绝访问|禁止访问|无权访问|访问受限|访问过于频繁|请求过于频繁|验证码|安全验证|安全检查|'
    r'人机验证|滑块验证|身份验证|请先登[录陆]|请登[录陆](?:后|$)|需要登[录陆]|登录后(?:查看|访问)|'
    r'accessdenied|forbidden|toomanyrequests|captcha|verifyyouarehuman|justamoment|'
    r'signinrequired|loginrequired|pleaselogin|pleasesignin|authenticationrequired', re.I)
_LOGIN = re.compile(r'登[录陆]|登录页|log[- ]?in|sign[- ]?in|^40[13]$|^429$', re.I)
_SCHEMA = {'https://schema.org', 'http://schema.org', 'https://schema.org/', 'http://schema.org/'}


def _require(condition):
    if not condition:
        raise ValueError


def _object(pairs):
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


def _number(s):
    _require(re.fullmatch(r'[0-9]{1,8}(?:\.[0-9]{1,2})?', s))
    return s


def _decode(data):
    # Bound nesting before entering json's recursive decoder, ignoring quoted brackets.
    depth = 0
    quoted = escaped = False
    for char in data:
        if escaped:
            escaped = False
        elif quoted and char == '\\':
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted and char in '[{':
            depth += 1
            _require(depth <= 24)
        elif not quoted and char in ']}':
            depth -= 1
    return json.loads(data, object_pairs_hook=_object, parse_float=str, parse_int=str,
                      parse_constant=_number)


def _candidate(data):
    root = _decode(data)
    _require(isinstance(root, dict))
    nodes = root.get('@graph', [root])
    _require(isinstance(nodes, list) and len(nodes) <= 128)
    if '@graph' in root:
        _require('@type' not in root)
    found = None
    for node in nodes:
        _require(isinstance(node, dict))
        kind = node.get('@type')
        if kind in ('ItemList', 'ProductGroup', 'ProductCollection') or isinstance(kind, list):
            raise ValueError
        if kind != 'Product':
            continue
        _require(found is None and root.get('@context') in _SCHEMA and
                 node.get('@context', root['@context']) in _SCHEMA)
        found = node
    # Do not reinterpret nested/recommended or malformed product data as static fields.
    if found is None:
        _require(not re.search(r'product', json.dumps(root), re.I))
    return found


def _safe(row):
    for value in row:
        compact = re.sub(r'[\W_]', '', value).lower()
        _require(not re.search(r'login|signin|checkout|creditcard|invoice|mobile|userid|'
                               r'contact|shipping|银行卡|密钥|口令|个人|买家|评论|商家|卖家', compact))
        _require('//' not in value and not re.search(r'\d{10}', re.sub(r'\D', '', value)))
    return row


def _structured(item):
    brand = item.get('brand', '')
    if isinstance(brand, dict):
        _require(brand.get('@type') == 'Brand' and '@context' not in brand)
        brand = brand['name']
    price = currency = ''
    if 'offers' in item:
        offer = item['offers']
        if isinstance(offer, list):
            _require(len(offer) == 1)
            offer = offer[0]
        _require(isinstance(offer, dict) and offer.get('@type') == 'Offer' and
                 not any(k in offer for k in ('@context', 'lowPrice', 'highPrice', 'priceSpecification')))
        price = _number(offer['price'])
        if 'priceCurrency' in offer:
            currency = offer['priceCurrency']
            _require(re.fullmatch('[A-Z]{3}', currency))
    values = (item['name'], price, item.get('size', ''), item.get('model', ''),
              brand, item.get('sku', ''))
    # Validate individual values before joining: a value must never inject a new label.
    for key, value in zip(product_rows.COLUMNS, values):
        _require(isinstance(value, str) and (not value or product_rows._valid(key, value)))
    _require(values[0] and any(values[1:]))
    return _safe((values[0], (currency + ' ' + price).strip(), *values[2:]))


class _Page(HTMLParser):
    def __init__(self, check_only):
        super().__init__()
        self.deadline = monotonic() + .4
        self.check_only = check_only
        self.stack = []
        self.lines = []
        self.scripts = []
        self.blocked = self.ld = False
        self.static_end = self.hidden_css = False
        self.count = 0

    def expired(self):
        return monotonic() > self.deadline

    def handle_starttag(self, tag, attrs):
        self.count += 1
        _require(self.count <= 16000 and len(self.stack) < 64 and len(attrs) <= 96 and not self.expired())
        a = {k: (v or '').lower() for k, v in attrs}
        _require(len(a) == len(attrs))
        marker = ''.join(a.get(k, '') for k in ('id', 'class', 'role', 'style', 'itemprop', 'aria-label',
                                                'data-role', 'data-section', 'data-testid'))
        marker = ''.join(marker.split())
        if (tag == 'input' and a.get('type') == 'password') or 'captcha' in marker:
            self.blocked = True
        parent = self.stack[-1][1] if self.stack else False
        private = (parent or 'hidden' in a or 'inert' in a or 'contenteditable' in a or
                   a.get('aria-hidden', '').strip() == 'true' or bool(_UNSAFE.search(marker)))
        skip = private or tag in _SKIP
        if tag == 'script':
            self.ld = (not self.check_only and not private and not self.static_end and 'src' not in a and
                       a.get('type', '').strip() == 'application/ld+json')
        if skip and not parent:
            self.lines.append('')
        if tag not in _VOID:
            self.stack.append((tag, skip))

    def handle_endtag(self, tag):
        if tag == 'script':
            self.ld = False
        if tag in _VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break

    def handle_data(self, data):
        _require(not self.expired())
        tag, skip = self.stack[-1] if self.stack else ('', False)
        if tag == 'script' and self.ld:
            _require(len(data) <= 131072 and len(self.scripts) < 16)
            self.scripts.append(data)
        if tag == 'style' and re.search(r'display\s*:\s*none|visibility\s*:\s*hidden|opacity\s*:\s*0', data, re.I):
            self.hidden_css = True  # No CSS engine to prove which nodes those rules hide.
        if tag in ('script', 'style', 'template', 'noscript'):
            return
        _require(len(data) <= 32768 or not data.strip())
        text = ''.join(data.split())
        if (_GATE.search(text) or (tag in ('title', 'h1', 'h2') and _LOGIN.search(text)) or
                (tag in ('', 'body', 'main', 'form') and _LOGIN.fullmatch(text))):
            self.blocked = True
        if self.check_only or skip or self.static_end or any(t in ('head', 'title') for t, _ in self.stack):
            return
        if _NONPUBLIC.search(text):
            self.static_end = True
            return
        for line in data.splitlines():
            if line.strip():
                self.lines.append(line.strip())
                _require(len(self.lines) <= 16000)

    def parse(self, html):
        _require(type(html) is str and 0 < len(html) <= _LIMIT and '\x00' not in html)
        # Reject tag storms and long malformed tokens before HTMLParser's tolerant regexes.
        _require(html.count('<') <= 32000 and not re.search(r'<[a-zA-Z/!][^>]{8192}', html))
        self.feed(html)
        self.close()
        _require(not self.expired())


def restricted(html: str) -> bool:
    """Recognise explicit login, challenge and access-denied pages, not ordinary nav links."""
    page = _Page(True)
    try:
        page.parse(html)
    except (ValueError, TypeError, AssertionError, RecursionError, OverflowError, IndexError):
        pass
    return page.blocked


def extract(html: str) -> tuple[str, ...] | None:
    """Fail closed; never return a partial batch, a diagnostic or source markup."""
    try:
        page = _Page(False)
        page.parse(html)
        _require(not page.blocked and not page.ld)
        found = None
        for script in page.scripts:
            item = _candidate(script)
            if item is not None:
                _require(found is None)
                found = item
            _require(not page.expired())
        if found is not None:
            return _structured(found)
        _require(not page.hidden_css)
        rows = product_rows.rows(page.lines, page.expired)
        if len(rows) == 1:
            return _safe(rows[0])
    except (ValueError, TypeError, KeyError, AssertionError, RecursionError, OverflowError, IndexError):
        pass
    return None
