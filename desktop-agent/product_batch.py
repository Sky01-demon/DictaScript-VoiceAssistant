"""One reviewed list of public products, read serially. No model or browser input."""
from __future__ import annotations

from collections import Counter
import hashlib
import os
import re
import threading
import time
import unicodedata
import weakref

import page_export
import product_catalog
import product_detail
import product_links
import product_public
import product_rows


MAX_ITEMS = 10
_NUMBERS = {str(i):i for i in range(1,MAX_ITEMS+1)}
_NUMBERS.update({s:i for i,s in enumerate('一二三四五六七八九十',1)}, 两=2)
_PREFIX = r'(?:(?:那|现在|请你?|麻烦你?|你|帮我|给我|替我),?){0,5}'
_PAGE = r'(?:(?:当前(?:这个)?|这个|本|此|这一)(?:网页|页面|列表)|(?:当前|本|此|这一?)页)(?:上|中|里)?的?'
_COUNT = r'前(10|[1-9一二三四五六七八九十两])(?:件|个|款)'
_VERB = r'(?:提取|采集|抓取|收集|整理|汇总|导出)'
_DETAIL = r'商品的?(?:详情(?:页(?:信息)?)?|详细信息)'
_SAVE = r',?(?:然后|并且|并|再)?(?:保存|导出|汇总|写入|整理)?(?:到|至|在)(?:我的)?桌面上?的?(?:表格|(?:excel|xlsx)(?:表格|文件)?)(?:中|里)?'
_COMMAND = re.compile(
    rf'{_PREFIX}(?:(?:逐个|逐条|批量|依次){_VERB}{_PAGE}(?:{_COUNT}|每一?个|所有|全部)?的?{_DETAIL}'
    rf'|{_VERB}{_PAGE}(?:{_COUNT}|每一?个|每一?件|每一?款)的?{_DETAIL}'
    rf'|(?:把|将){_PAGE}(?:{_COUNT}|每一?个|每一?件|每一?款|所有|全部)?的?商品(?:链接)?'
    rf'(?:逐个|逐条|依次|分别)(?:点开|打开|点进去),?{_VERB}(?:商品)?(?:详情|详细信息))'
    rf'{_SAVE}(?:吧)?[。.!]?', re.I)
EXAMPLE = '逐个采集当前页商品详情到桌面表格'


def parse_command(text):
    if not isinstance(text,str) or len(text)>140 or not text.isprintable():
        return None
    raw = unicodedata.normalize('NFKC',text).replace(' ','')
    cmd = _COMMAND.fullmatch(raw)
    if not cmd:
        return None
    n = next((v for v in cmd.groups() if v), '10')
    return {'action':'product_batch','limit':_NUMBERS[n]}


def mentions(text):
    """A guard, not a route to approve anything. Leave r44 single-page exports intact."""
    if not isinstance(text,str):
        return False
    s = re.sub(r'\s+','',text)
    if re.match(r'^(?:请你?|你|现在|帮我|给我|替我){0,5}(?:输入|打字|键入|搜索|翻译|粘贴|type)',s,re.I):
        return False
    return bool(re.search(r'商品|产品|详情页',s) and re.search(r'采集|提取|收集|抓|汇总|爬取|导出|整理|逐个|批量|每一?[个件款].*点',s)
                and re.search(r'逐个|批量|逐条|依次|分别|每一?[个件款]|前.{1,5}[件个款]|点进去|详情页|商品链接|脚本|翻页',s))


def enabled(cfg):
    cfg = cfg or {}
    safety = cfg.get('safety') or {}
    network = (cfg.get('network') or {}).get('mode','internet')
    allowed = safety.get('allowed_actions',('open_url','screenshot'))
    return (network == 'internet' and cfg.get('local_only',False) is False
            and safety.get('allow_page_export',True) is True and safety.get('allow_product_batch',True) is True
            and isinstance(allowed,(list,tuple,set)) and {'open_url','screenshot'} <= set(allowed))


def _valid(action):
    return (type(action) is dict and set(action)=={'action','limit'} and action['action']=='product_batch'
            and type(action['limit']) is int and 1 <= action['limit'] <= MAX_ITEMS)


def _fail(code,detail):
    return dict(ok=False,verified=False,error_code=code,detail=detail)


class _Ticket:
    __slots__ = ('__weakref__',)


_pending = weakref.WeakKeyDictionary()
_lock = threading.Lock()
_SESSION_KEY = os.urandom(32)
_INVALID = '本次预览已失效，请重新发出采集指令。'
_STOPPED = '已停止采集，没有继续请求，也没有保存表格。'
_CHANGED = '原网页或商品列表已变化，已停止，未保存表格。请重新确认列表。'


def preview(action, stop):
    """UIA only. URL strings may go to the transient review panel, never to audit or TTS."""
    if not _valid(action):
        return _fail('E_BATCH_SCOPE',_INVALID)
    if stop():
        return _fail('E_STOPPED',_STOPPED)
    limit = action['limit']
    result = product_catalog.scan(limit,stop)
    if not result.get('ok'):
        return result
    urls = result['urls']
    if (type(urls) is not tuple or not 1 <= len(urls) <= limit
            or any(not url or product_links.normalize(url,url)!=url for url in urls) or len(set(urls))!=len(urls)):
        return _fail('E_BATCH_LINKS','无法核实唯一的公开商品地址，未联网。')
    if stop():
        return _fail('E_STOPPED',_STOPPED)
    ticket = _Ticket()
    with _lock:
        _pending[ticket] = (time.monotonic()+300,limit,result['target'],urls,result['more'])
    hint = '只取前' if result['more'] else '共找到'
    signature = hashlib.blake2s('\n'.join(sorted(urls)).encode(),key=_SESSION_KEY,digest_size=16).hexdigest()
    return dict(ok=True,ticket=ticket,urls=urls,signature=signature,
                summary=f'本页{hint} {len(urls)} 个可核实的商品链接。确认后逐个联网读取公开详情，'
                        '不使用登录信息。结果和下列地址将保存到桌面新表格。请保持列表页面不变。')


_REASONS = {
    'E_LOGIN':'需要登录或验证', 'E_FORBIDDEN':'网站拒绝访问', 'E_RATE_LIMIT':'网站限流',
    'E_UNSAFE_ADDRESS':'地址不符合公网要求', 'E_URL':'地址不符合要求', 'E_TLS':'无法验证安全连接',
    'E_HTTP':'网站未返回完整页面', 'E_TIMEOUT':'读取超时', 'E_NETWORK':'无法连接网站',
    'E_SIZE':'网页超过大小限制', 'E_ENCODING':'页面编码不支持', 'E_CONTENT_TYPE':'不是 HTML 网页',
    'E_REDIRECT':'页面要求跳转', 'E_FIELDS':'没有明确的公开商品字段，可能需要动态加载',
}


def _wait(stop, delay):
    until = time.monotonic()+delay
    while not stop():
        left = until-time.monotonic()
        if left<=0:
            return
        time.sleep(min(.05,left))
    raise InterruptedError


def run(action, ticket, stop, progress):
    """Consume the exact approved list once; don't substitute new links or follow redirects."""
    with _lock:
        state = _pending.pop(ticket,None) if type(ticket) is _Ticket else None
    if not state or not _valid(action) or state[1]!=action['limit'] or time.monotonic()>=state[0]:
        return _fail('E_BATCH_SCOPE',_INVALID)
    _,limit,target,urls,more = state

    def unchanged():
        if stop():
            raise InterruptedError
        now = product_catalog.scan(limit,stop,expected=target)
        if stop() or now.get('error_code')=='E_STOPPED':
            raise InterruptedError
        return (now.get('ok') and now.get('target') is target and now.get('urls')==urls
                and now.get('more') is more)

    try:
        progress('正在复核刚才确认的商品列表…')
        if not unchanged():
            return _fail('E_CATALOG_CHANGED',_CHANGED)
        rows, issues, success = [], Counter(), 0
        deadline = time.monotonic()+60
        halt = ''
        for index,url in enumerate(urls,1):
            if stop():
                raise InterruptedError
            data = None
            if halt:
                reason = '未请求：'+_REASONS[halt]
            else:
                if index>1:
                    _wait(stop,.6)
                progress(f'正在读取公开商品详情 {index}/{len(urls)} · 已提取 {success} 件')
                if stop():
                    raise InterruptedError
                html,code = product_public.fetch(url,stop,deadline=deadline)
                if stop() or code=='E_STOPPED':
                    raise InterruptedError
                if not code:
                    if product_detail.restricted(html):
                        code='E_LOGIN'
                    else:
                        data = product_detail.extract(html)
                        if not data:
                            code='E_FIELDS'
                if code in product_public.STOP_CODES:
                    halt = code
                reason = _REASONS.get(code,'无法读取详情') if code else '已提取'
            if data:
                success += 1
            else:
                issues[reason] += 1
            rows.append((*(data or ('',)*len(product_rows.COLUMNS)),reason,url))
        if stop():
            raise InterruptedError
        issue_text = '；'.join(f'{k} {n} 件' for k,n in issues.items())
        if not success:
            return _fail(halt or 'E_BATCH_EMPTY',f'未提取到商品，未生成表格。{issue_text}。')
        progress('正在核对来源并生成桌面表格…')
        payload = page_export._xlsx(rows,stop,details=True)
        if not unchanged():
            return _fail('E_CATALOG_CHANGED',_CHANGED)
        path = page_export._desktop() / f'商品详情_{time.strftime("%Y%m%d_%H%M%S")}_{os.urandom(4).hex()}.xlsx'
        page_export._write(path,payload,stop)
        note = f'本批 {len(urls)} 件，已提取 {success} 件。'
        if issues:
            note += issue_text+'。'
        if more:
            note += f'只处理了前 {limit} 个链接。'
        return dict(ok=True,verified=True,file_verified=True,partial=bool(issues),collected=success,total=len(urls),
                    detail=note+f'已保存并核验桌面表格 {path.name}。')
    except InterruptedError:
        return dict(_fail('E_STOPPED',_STOPPED),cancelled=True)
    except page_export._Error as exc:
        return exc.result
    except OSError:
        return _fail('E_BATCH_WRITE','无法安全写入桌面新表格，请检查目录和可用空间。')
    except Exception:
        return _fail('E_BATCH_FAILED','无法核实采集结果，已停止，没有自动重试。')
