"""Offline URL policy for visible product links. No guessing links from text.

Page URLs are provenance only: never forward the search, referral, or hash.
Return only the exact public product address that will be shown for approval.
DNS and TLS validation are separate requirements of the network reader.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit


_HOST = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}')
_LOCAL = ('.local', '.localhost', '.internal', '.home.arpa', '.lan', '.invalid', '.onion', '.localdomain')
_GENERIC = re.compile(r'/(?:product|products|item|goods)/([a-zA-Z0-9][a-zA-Z0-9_-]{0,79})(?:\.html?)?/?')
_RESERVED = re.compile(r'(?:^|[-_])(?:add|admin|api|auth|buy|cart|change|checkout|create|delete|edit|export|'
                       r'favorite|follow|like|login|logout|manage|new|order|pay|payment|remove|reset|save|'
                       r'search|share|sign|subscribe|token|unsubscribe|update|upload|wishlist)(?:$|[-_])',re.I)
# Explicit, finite transitions from catalogue hosts to their product host. No
# suffix matching or wildcard subdomains; no merchant-provided redirectors.
_SITES = {
    'item.jd.com': ({'jd.com','www.jd.com','search.jd.com','list.jd.com'}, r'/[1-9][0-9]{0,19}\.html', ''),
    'item.taobao.com': ({'taobao.com','www.taobao.com','s.taobao.com'}, r'/item\.htm', 'id'),
    'detail.tmall.com': ({'tmall.com','www.tmall.com','list.tmall.com','s.taobao.com','www.taobao.com'}, r'/item\.htm', 'id'),
    'mobile.yangkeduo.com': ({'www.pinduoduo.com'}, r'/goods\.html', 'goods_id'),
    'detail.1688.com': ({'www.1688.com','s.1688.com'}, r'/offer/[1-9][0-9]{0,19}\.html', ''),
}
_TRACKING = re.compile(r'utm_[a-z0-9_]+|spm|scm|ref|source|from|gclid|fbclid|skuId|pvid|abbucket|ns|priceTId|utparam', re.I)


def _parts(value):
    if (type(value) is not str or not 10 < len(value) <= 4096 or not value.isprintable()
            or re.search(r'[\s\\]',value) or value[:8].lower() != 'https://'):
        return None
    try:
        p = urlsplit(value)
        host = p.hostname or ''
    except ValueError:
        return None
    if (len(host) > 253 or not p.netloc.isascii() or p.netloc.lower() not in (host,host+':443')
            or not _HOST.fullmatch(host) or host.endswith(_LOCAL) or 'xn--' in host):
        return None
    return p


def normalize(source_url: str, href: str) -> str | None:
    """No I/O. Accept an explicit ID or one same-host product slug, nothing else."""
    source, link = _parts(source_url), _parts(href)
    if not source or not link:
        return None
    host, key = link.hostname, ''
    if host in _SITES:
        allowed, pattern, key = _SITES[host]
        if source.hostname != host and source.hostname not in allowed:
            return None
        if not re.fullmatch(pattern,link.path):
            return None
    elif source.hostname == host:
        match = _GENERIC.fullmatch(link.path)
        if not match or _RESERVED.search(match[1]) or re.search(r'[a-fA-F0-9]{32}', match[1]):
            return None
    else:
        return None
    item = None
    for entry in link.query.split('&') if link.query else ():
        name, eq, value = entry.partition('=')
        if not eq or len(value)>512:
            return None
        if key and name == key:
            if item is not None or not re.fullmatch(r'[1-9][0-9]{0,19}',value):
                return None
            item = value
        elif not _TRACKING.fullmatch(name):
            return None
    if key and not item:
        return None
    return f'https://{host}{link.path}' + (f'?{key}={item}' if key else '')
