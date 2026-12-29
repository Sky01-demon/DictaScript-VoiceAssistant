"""Single, named WeChat session selection. No search or typing.

Qt can expose a visible application window but no usable UIA list. Only after
an explicitly non-dispatched UIA result, try to recognize fully visible title
strips locally. Only an explicitly supplied one-shot callback can perform a
physical click. No screenshots, recognized names or chat previews are logged.

The default bind_target() never looks for WeChat in the background. An explicit
literal user command may pass activate=True to bring the already running,
install-verified WeChat main window to the foreground before selection; the
login dialog, overlays and untrusted windows are never activated.
"""
from __future__ import annotations

import ctypes as C
import ntpath
import re
import threading
import time
import unicodedata
from ctypes import wintypes as W
from dataclasses import dataclass
from typing import Callable

import app_launch
import host_window
import window_pointer as wp


_CONTEXT = threading.local()


def binding_context():
    """Only reveal that the latest *failed* foreground check saw WeChat."""
    return getattr(_CONTEXT,'app','')


class _Fail(RuntimeError):
    def __init__(self, code, text, *, preflight=False):
        super().__init__(text)
        self.code = 'E_WECHAT_' + code
        self.preflight = bool(preflight)


@dataclass(frozen=True)
class Target:
    hwnd: int
    pid: int
    thread: int
    created: int
    path: str
    cls: str
    rect: tuple[int,int,int,int]
    dpi: int


def _trusted(original=None, *, entry=False):
    """Allow a Qt main client with WS_POPUP, never a menu or owned panel.

    This exception is private to this local action. It does not relax the
    generic vision guard, nor accept a name, handle or path from the model.
    """
    win = app_launch._Windows()
    fg = h = win.foreground()
    # Pressing the voice bar must not turn it into the intended work window.
    # Only our own non-modal app or the verified shell may delegate to one
    # adjacent work window. Never search the stack for a WeChat instance.
    if not fg:
        raise _Fail('FOREGROUND','暂时没有前台窗口，请先切回微信。')
    resolve = None
    row = win.window(h)
    own_bar = entry and wp.entry_bar_active(fg)
    if own_bar:
        resolve = wp.entry_work_hwnd
        h = resolve()
        row = win.window(h) if h else None
        if not row or row.minimized or ntpath.basename(row.image) not in wp._WECHAT:
            raise _Fail('ENTRY_BEHIND','助手后面的第一个工作窗口不是可核验的微信登录小窗。')
    elif wp._assistant_foreground():
        resolve = wp.work_hwnd
        h = resolve()
        row = win.window(h) if h else None
    # The bar or a verified desktop/taskbar layer can be the foreground while
    # the visible WeChat main window sits directly below. Only that dedicated
    # resolver is allowed to cross a verified overlay; a normal application
    # foreground never triggers a background search.
    if not row or ntpath.basename(row.image) not in ('weixin.exe','wechat.exe'):
        resolve = wp.wechat_work_hwnd
        h = resolve()
        row = win.window(h) if h else None
    if not row or row.minimized or host_window.is_self(row.pid, h) or ntpath.basename(row.image) not in wp._WECHAT:
        raise _Fail('FOREGROUND','请先切到微信主窗口，或说“激活微信”，再下达操作指令。')
    target = _validated_window(win,h,row,original,entry=entry)
    if (resolve and resolve()!=h) or win.foreground()!=fg:
        raise _Fail('CHANGED','在确认目标时切换了工作窗口，未操作。')
    return target


def _handoff_from_assistant(target):
    """Hand foreground from our own bar to a verified WeChat main window.

    WeChat 4.x is GPU-rendered: PrintWindow and physical clicks are reliable
    only while it is foreground. Typing in the bar leaves the bar foreground;
    hand focus back only when the bar is foreground and target is the verified
    work window beneath it. Never steals from an unrelated application.
    """
    try:
        if not host_window.bound():
            return False
        u,k,_=wp._native()
        focus=wp._focus(u)
        if focus[0]==target.hwnd:
            return True
        if not wp._assistant_foreground():
            return False
        bar=focus[0]
        if wp.wechat_work_hwnd()!=target.hwnd and wp.work_hwnd()!=target.hwnd:
            return False
        if _trusted(target)!=target:
            return False
        u.ShowWindow.argtypes=[C.c_void_p,C.c_int]
        u.BringWindowToTop.argtypes=[C.c_void_p]
        u.SetForegroundWindow.argtypes=[C.c_void_p]
        u.SetFocus.argtypes=[C.c_void_p]
        u.AttachThreadInput.argtypes=[C.c_uint32,C.c_uint32,C.c_int]
        k.GetCurrentThreadId.restype=C.c_uint32
        self_tid=int(k.GetCurrentThreadId() or 0)
        fg_tid=int(u.GetWindowThreadProcessId(bar,None) or 0)
        a1=bool(u.AttachThreadInput(self_tid,fg_tid,True)) if fg_tid and fg_tid!=self_tid else False
        a2=bool(u.AttachThreadInput(self_tid,target.thread,True)) if target.thread!=self_tid else False
        try:
            u.BringWindowToTop(target.hwnd)
            u.SetForegroundWindow(target.hwnd)
            u.SetFocus(target.hwnd)
        finally:
            if a2: u.AttachThreadInput(self_tid,target.thread,False)
            if a1: u.AttachThreadInput(self_tid,fg_tid,False)
        deadline=time.monotonic()+0.6
        while time.monotonic()<deadline:
            if wp._focus(u)[0]==target.hwnd:
                return True
            time.sleep(0.03)
        return wp._focus(u)[0]==target.hwnd
    except Exception:
        return False


def _validated_window(win,h,row,original=None,*,entry=False,installs=None):
    """Validate a candidate's identity only. This is never authority to click."""
    if original is None:
        _CONTEXT.app='wechat'
    elif (h,row.pid,row.image)!=(original.hwnd,original.pid,original.path):
        raise _Fail('CHANGED','原微信窗口已被替换，已停止。')
    # Only the first bind does a filesystem walk. Follow-up probes verify the
    # *running image path*, process birth, thread, class and geometry instead.
    if original is None:
        if installs is None:
            installs = {ntpath.normcase(p) for p in app_launch._installations(win,'wechat')}
        if row.image not in installs:
            raise _Fail('APP','无法核实微信安装位置，未切换会话。')
    u,k,_ = wp._native()
    pid,root,tid,created,_,chain = wp._identity(u,k,h)
    cls = chain[-1][1]
    if (h != root or row.pid!=pid or len(chain)!=1 or
            not re.fullmatch(r'qt\d+qwindowicon|wechatmainwndforpc',cls) or
            wp._style(u,h,-20)&0x080000a0 or u.IsHungAppWindow(h)):
        raise _Fail('MAIN','请切回微信主聊天窗口，关闭浮层、菜单或单独打开的聊天窗口。')
    dpi = u.GetDpiForWindow(h)
    rc,pt = W.RECT(),W.POINT()
    if not dpi or u.GetAwarenessFromDpiAwarenessContext(u.GetThreadDpiAwarenessContext()) != 2:
        raise _Fail('DPI','当前线程无法核实微信缩放比例，未操作。')
    if not u.GetClientRect(h,C.byref(rc)) or not u.ClientToScreen(h,C.byref(pt)):
        raise _Fail('LAYOUT','无法核对微信客户区位置，未操作。')
    if entry:
        # The separate entry dialog is not the chat list. This opt-in check
        # must never broaden bind_target(), _valid(), or window commands.
        if (not cls.startswith('qt') or not 200*dpi <= rc.right*96 <= 550*dpi
                or not 270*dpi <= rc.bottom*96 <= 720*dpi or rc.bottom <= rc.right):
            raise _Fail('ENTRY_WINDOW','当前不是可核对的微信登录小窗。已在聊天界面时请直接说出会话名称。')
    elif rc.right*96 < dpi*600 or rc.bottom*96 < dpi*360:
        raise _Fail('LAYOUT','请在微信主窗口显示左侧会话列表，并保持窗口可见。')
    return Target(h,pid,tid,created,row.image,cls,(pt.x,pt.y,rc.right,rc.bottom),dpi)


def _activate_verified_main():
    """Activate one install-verified, non-minimized WeChat main window.

    Only called for an explicit literal user command via bind_target(activate=True).
    The candidate must pass the same identity, class, geometry and DPI checks as
    a foreground target before activation, and is re-verified after focus change.
    """
    win = app_launch._Windows()
    installs = {ntpath.normcase(p) for p in app_launch._installations(win,'wechat')}
    if not installs:
        return None
    try:
        handles = list(dict.fromkeys([win.foreground(), *win.handles()]))
    except Exception:
        return None
    for h in handles:
        try:
            row = win.window(h)
        except Exception:
            continue
        if not row or row.minimized or ntpath.normcase(row.image) not in installs:
            continue
        if ntpath.basename(row.image) not in wp._WECHAT:
            continue
        try:
            candidate = _validated_window(win, h, row, None, entry=False, installs=installs)
        except _Fail:
            continue
        except Exception:
            continue
        try:
            win.activate(candidate.hwnd)
        except Exception:
            return None
        deadline = time.monotonic() + 0.9
        while time.monotonic() < deadline:
            try:
                if win.foreground() == candidate.hwnd:
                    _CONTEXT.app = 'wechat'
                    return _trusted(candidate)
            except _Fail:
                pass
            time.sleep(0.03)
        return None
    return None


def bind_target(*, activate: bool = False):
    _CONTEXT.app=''
    try:
        return _trusted(),''
    except _Fail as exc:
        if activate and exc.code in ('E_WECHAT_FOREGROUND','E_WECHAT_ENTRY_BEHIND'):
            try:
                target = _activate_verified_main()
            except Exception:
                target = None
            if target is not None:
                return target,''
        return None,str(exc)
    except Exception:
        if activate:
            try:
                target = _activate_verified_main()
            except Exception:
                target = None
            if target is not None:
                return target,''
        return None,'未能核对微信主窗口，请将微信聊天列表放在前台再试。'


def _valid(target):
    try:
        return _trusted(target)==target
    except Exception:
        return False


def _check(target,stop):
    if stop():
        raise InterruptedError
    if not _valid(target):
        raise _Fail('CHANGED','微信窗口、位置或缩放已改变，本次操作已停止，请重新指定。')


def _printwindow_frame(target):
    """Client-only PrintWindow frame for GPU-composited Qt/WeChat 4.x windows.

    GetDC+BitBlt returns an all-black surface for the new WeChat renderer; it
    stays inside the bound client rectangle, never a desktop/screen DC.
    """
    from PIL import Image
    import mini_edge as gdi
    w,h = target.rect[2], target.rect[3]
    if not target.hwnd or w<1 or h<1 or w*h>8000000:
        return None
    u=C.WinDLL('user32',use_last_error=True)
    g=C.WinDLL('gdi32',use_last_error=True)
    draw=gdi._bind(u,'PrintWindow',W.BOOL,W.HWND,W.HDC,W.UINT)
    flush=gdi._bind(g,'GdiFlush',W.BOOL)
    dc=bmp=old=None
    try:
        dc=gdi._check(gdi._make_dc(None))
        head=gdi._BitmapHeader(C.sizeof(gdi._BitmapHeader),w,-h,1,32)
        data=C.c_void_p()
        bmp=gdi._check(gdi._make_bmp(dc,C.byref(head),0,C.byref(data),None,0))
        old=gdi._check(gdi._select(dc,bmp))
        address=gdi._check(data.value)
        C.memset(address,0,w*h*4)
        # PW_CLIENTONLY | PW_RENDERFULLCONTENT; never captures a screen DC.
        if draw(target.hwnd,dc,3)!=1:
            return None
        gdi._check(flush())
        return Image.frombytes('RGB',(w,h),C.string_at(address,w*h*4),'raw','BGRX',0,1)
    except Exception:
        return None
    finally:
        if dc and old: gdi._select(dc,old)
        if bmp: gdi._delete(bmp)
        if dc: gdi._delete_dc(dc)


def _crop(target,box):
    """Copy just this client rectangle to memory, never the whole desktop."""
    from PIL import Image
    import mini_edge as gdi
    x,y,r,b = box
    w,h = r-x,b-y
    if not (0<=x<r<=target.rect[2] and 0<=y<b<=target.rect[3] and w*h<=8000000):
        raise _Fail('LAYOUT','无法安全识别微信区域，请将窗口调整为普通大小。')
    if not target.hwnd:
        raise _Fail('CAPTURE','无法确认目标。')
    # PrintWindow renders GPU-composited Qt/WeChat 4.x content faithfully.
    # GetDC+BitBlt on the same window can return a partial/stale surface that
    # still passes a flat-image check but breaks local OCR.
    frame=_printwindow_frame(target)
    if frame is not None:
        image=frame.crop((x,y,r,b))
        if max(hi-lo for lo,hi in image.getextrema())>6:
            return image
    u=C.WinDLL('user32',use_last_error=True)
    g=C.WinDLL('gdi32',use_last_error=True)
    get=gdi._bind(u,'GetDC',W.HDC,W.HWND)
    release=gdi._bind(u,'ReleaseDC',C.c_int,W.HWND,W.HDC)
    copy=gdi._bind(g,'BitBlt',W.BOOL,W.HDC,C.c_int,C.c_int,C.c_int,C.c_int,W.HDC,C.c_int,C.c_int,W.DWORD)
    flush=gdi._bind(g,'GdiFlush',W.BOOL)
    dc=get(target.hwnd)
    if not dc:
        raise _Fail('CAPTURE','未能取得微信窗口的可见区域。')
    dst=bmp=old=None
    try:
        dst=gdi._check(gdi._make_dc(dc))
        header=gdi._BitmapHeader(C.sizeof(gdi._BitmapHeader),w,-h,1,32)
        data=C.c_void_p()
        bmp=gdi._check(gdi._make_bmp(dc,C.byref(header),0,C.byref(data),None,0))
        old=gdi._check(gdi._select(dst,bmp))
        gdi._check(copy(dst,0,0,w,h,dc,x,y,0x00CC0020))
        gdi._check(flush())
        image=Image.frombytes('RGB',(w,h),C.string_at(gdi._check(data.value),w*h*4),'raw','BGRX',0,1)
    finally:
        if dst and old: gdi._select(dst,old)
        if bmp: gdi._delete(bmp)
        if dst: gdi._delete_dc(dst)
        release(target.hwnd,dc)
    return image


def _divider_profile(strip, first, last, unit):
    """Check one step or narrow ridge between flat shoulders, never two peaks."""
    import numpy as np
    margin=round(5*unit)
    if first<margin or last+margin>strip.shape[1]:
        return False
    local=strip[:,first-margin:last+margin]
    profile=np.median(local,axis=0)
    # Require the same local geometry in BOTH halves; a shadow, glyph or
    # intermittent control edge must not vote just by moving between columns.
    match=(np.abs(local-profile)<=1).all(axis=(1,2))
    if any(part.mean()<.9 for part in np.array_split(match,2)):
        return False
    if any(np.ptp(side,axis=0).max()>1 for side in (profile[:margin],profile[-margin:])):
        return False
    core=profile[margin-1:margin+last-first+1]
    # One physical pixel is enough, including at high DPI. A one-level
    # isolated difference isn't; adjacent subpixel steps may add up to two.
    if np.ptp(core,axis=0).max()<2:
        return False
    # A second, differently coloured ridge can be invisible to a per-channel
    # sign check. A single ridge does not return to its base in the middle.
    if np.any((core[1:-1]==core[0]).all(axis=1)):
        return False
    delta=np.diff(core,axis=0)
    for channel in delta.T:
        signs=np.sign(channel[channel!=0])
        if np.count_nonzero(np.diff(signs))>1:
            return False
    return True


def _closed_header_box(rgb, first, last, unit):
    """Veto a fill that returns to its background left of the search range."""
    import numpy as np
    left,right=rgb[:,first-1:first],rgb[:,last:last+1]
    if (left==right).all(axis=2).mean()>.5:  # ridge with matching shoulders
        return False
    # A tall search control can reach the foot of the crop, with only its
    # right edge inside the candidate range. Compare both colour histories
    # across the entire header, allowing a few pixels for rounded corners.
    gap=round(5*unit)
    outside=(rgb[:,:first-gap]==right).all(axis=2).mean(axis=0)>.9
    inside=(rgb[:,gap:first]==left).all(axis=2).mean(axis=0)>.9
    return bool((outside & inside).any())


_OCR_DASH = str.maketrans({c: '-' for c in '‐‑‒–—―−﹣－一'})


def _ocr_norm(text):
    s = unicodedata.normalize('NFKC', str(text or '')).translate(_OCR_DASH).lower()
    return re.sub(r'\s+', '', s)


def _ocr_member_only(text):
    return re.fullmatch(r'[（(]?[0-9]+[)）]', _ocr_norm(text)) is not None


def _ocr_match_name(text, name):
    if not isinstance(name, str) or not name.strip():
        return False
    t, n = _ocr_norm(text), _ocr_norm(name)
    return bool(n) and t == n


def _ocr_match_title(text, name):
    if not isinstance(name, str) or not name.strip():
        return False
    t, n = _ocr_norm(text), _ocr_norm(name)
    if not n or t in ('搜索', '微信'):
        return False
    if t == n:
        return True
    return t.startswith(n) and _ocr_member_only(t[len(n):])


def _layout(target, *, physical=False):
    """Locate a unique observed boundary using only the existing header crop."""
    import numpy as np
    unit = target.dpi/96
    w = target.rect[2]
    width=(min(round(650*unit),round(w*.65)) if physical else min(round(520*unit),round(w*.58)))
    height=round(56*unit)
    start,end=round((205 if physical else 230)*unit),width-2
    if round(unit)<1 or end<=start:
        raise _Fail('LAYOUT','无法核实微信顶栏范围，请保持微信主窗口完整可见。')
    header=_crop(target,(0,0,width,height))
    if header.size!=(width,height):
        raise _Fail('LAYOUT','无法核实微信顶栏范围，请保持微信主窗口完整可见。')
    # Allow a blank top inset, but insist on the same signed RGB transition
    # through the lower 32 DIP and down to the foot of the header. A thin
    # horizontal bottom rule can cover the final DIP. No sampling below it.
    rgb=np.asarray(header.convert('RGB'),dtype=np.int16)
    band=slice(round(23*unit),-round(1*unit))
    edge=np.diff(rgb[:,start:end+1],axis=1)
    def persistent(mask):
        return (mask.mean(axis=0)>=.9) & (mask[-round(6*unit):].mean(axis=0)>=.85) & mask[-1]
    cols=np.flatnonzero((persistent(edge[band]>0) | persistent(edge[band]<0)).any(axis=1))+start+1
    if not len(cols):
        # WeChat 4.x unified title bar: the left-list/chat boundary starts
        # ~32 DIP down instead of running under the top inset. Verify the
        # same signed persistent edge in the lower header sub-band.
        band2=slice(round(32*unit),-round(1*unit))
        area=rgb[band2]
        if area.shape[0] >= round(10*unit):
            edge2=np.diff(area[:,start:end+1],axis=1)
            def persistent2(mask):
                return ((mask.mean(axis=0)>=.9)
                        & (mask[-round(6*unit):].mean(axis=0)>=.85) & mask[-1])
            cols2=np.flatnonzero((persistent2(edge2>0) | persistent2(edge2<0)).any(axis=1))+start+1
            if len(cols2):
                strong2=np.flatnonzero((np.abs(edge2)>=2).any(axis=2).mean(axis=0)>.78)+start+1
                first2,last2=int(cols2[0]),int(cols2[-1])
                if last2-first2>round(3*unit) or np.any((strong2<first2) | (strong2>last2)):
                    raise _Fail('LAYOUT','微信顶栏有多处边界，无法确定左侧分隔线，请关闭搜索、菜单或浮层。')
                if not _divider_profile(area,first2,last2,unit) or _closed_header_box(area,first2,last2,unit):
                    raise _Fail('LAYOUT','微信左侧分隔线对比不足或两侧不清晰，请保持顶栏完整可见。')
                _CONTEXT.layout_new = True
                return last2
        raise _Fail('LAYOUT','微信顶栏未见连续到下沿的左侧分隔线，请展开双栏聊天界面并移开遮挡。')
    # Keep the original full-height veto, also for faint or isoluminant
    # edges interrupted near the bottom. Never rank competing locations.
    strong=np.flatnonzero((np.abs(edge)>=2).any(axis=2).mean(axis=0)>.78)+start+1
    first,last=int(cols[0]),int(cols[-1])
    if last-first>round(3*unit) or np.any((strong<first) | (strong>last)):
        raise _Fail('LAYOUT','微信顶栏有多处边界，无法确定左侧分隔线，请关闭搜索、菜单或浮层。')
    if not _divider_profile(rgb[band],first,last,unit) or _closed_header_box(rgb,first,last,unit):
        raise _Fail('LAYOUT','微信左侧分隔线对比不足或两侧不清晰，请保持顶栏完整可见。')
    _CONTEXT.layout_new = False
    return last


def _lane_bands(lane,x0,y0,limit,divider,px,*,physical):
    import numpy as np
    # Find contiguous avatar rows by color difference from their side margins.
    left=lane[:,:max(1,px(3)),:];right=lane[:,-max(1,px(3)):,:]
    ref=np.median(np.concatenate((left,right),axis=1),axis=1,keepdims=True)
    diff=np.max(np.abs(lane-ref),axis=2)
    active=(diff>14).sum(axis=1)>=px(10)
    at=np.flatnonzero(active)
    groups=[] if not len(at) else np.split(at,np.flatnonzero(np.diff(at)>px(3))+1)
    bands=[]
    for g in groups:
        top,bot=y0+int(g[0]),y0+int(g[-1])+1
        if not px(28)<=bot-top<=px(50) or top<=y0 or bot>=limit-1:
            continue
        rows=diff[int(g[0]):int(g[-1])+1]
        ink=np.flatnonzero((rows>14).mean(axis=0)>.35)
        if not len(ink) or not px(24)<=ink[-1]-ink[0]+1<=px(48):
            continue
        x=x0+int(ink[-1])+px(4)
        if physical:
            if (ink[0]<px(2) or ink[-1]>=lane.shape[1]-px(2) or
                    abs((ink[-1]-ink[0]+1)-(bot-top))>px(8) or not px(94)<=x<=px(149)):
                continue
        elif not px(101)<=x<=px(127):
            continue
        # Conservative: name is in the upper half of the row, never the
        # time marker or second-line chat preview. Reject a clipped match.
        bands.append((x,top-px(4),divider-px(8),top+px(21)))
    return bands


def _name_bands(target,divider,*,physical=False):
    """Locate rows from aligned avatar blocks. Never OCR lower preview lines."""
    import numpy as np
    s=target.dpi/96
    def px(n): return round(s*n)
    limit=min(target.rect[3]-px(5),px(1600))
    # Only inspect contrast in the avatar lane; no face recognition or storage.
    y0=px(52)
    if physical:
        # The navigation rail and avatars vary in width between Qt releases.
        # Fit complete, square-ish blocks with clear margins in one crop. Do
        # not pick one arbitrary lane when the evidence disagrees.
        left=px(57)
        strip=np.asarray(_crop(target,(left,y0,px(156),limit)),dtype=np.int16)
        bands=[]
        for start in range(57,99,3):
            for width in (46,55):
                x0=px(start)
                lane=strip[:,x0-left:px(start+width)-left,:]
                for box in _lane_bands(lane,x0,y0,limit,divider,px,physical=True):
                    if not any(abs(box[0]-x)<=px(3) and abs(box[1]-y)<=px(2) for x,y,_,_ in bands):
                        bands.append(box)
        bands.sort(key=lambda box:box[1])
        if bands and max(b[0] for b in bands)-min(b[0] for b in bands)>px(8):
            raise _Fail('ROWS','左栏会话行没有对齐，未点击。请展开微信聊天列表。')
    else:
        x0=px(68)
        lane=np.asarray(_crop(target,(x0,y0,px(121),limit)),dtype=np.int16)
        bands=_lane_bands(lane,x0,y0,limit,divider,px,physical=False)
    if len(bands)<2 or any(b[1]-a[1]<px(49) for a,b in zip(bands,bands[1:])):
        raise _Fail('ROWS','没有识别到清晰的会话行，请显示微信聊天列表，勿遮挡头像和名称。')
    return bands


def _norm(text):
    # Do not erase punctuation, digits, or Latin word boundaries.
    s=unicodedata.normalize('NFC',text).strip()
    return re.sub(r'(?<=[\u3400-\u9fff]) +(?=[\u3400-\u9fff])','',s).lower()


def _scan(image,stop):
    from local_text_scan import scan
    try:
        return scan(image,stop)
    except InterruptedError:
        raise
    except Exception:
        raise _Fail('OCR','Windows 本机文字识别不可用或超时，请检查简体中文 OCR 语言组件。') from None


def _find_new(target, divider, name, stop, *, observed=None):
    """WeChat 4.x unified-title layout: OCR the visible left session list.

    The left list has no UIA list control and its modern theme no longer
    matches the old avatar-lane geometry. Scan only the verified client
    session-list rectangle; the matched text center is the click point.
    """
    s=target.dpi/96
    if len(name)<2 or len(name)>60:
        raise _Fail('NAME','请使用完整且清晰可见的会话名。')
    x0,x1=round(112*s),divider-round(2*s)
    y0=round(76*s)
    y1=min(target.rect[3]-round(4*s), y0+round(1500*s))
    if x1-x0<round(80*s) or y1-y0<round(120*s):
        raise _Fail('LAYOUT','无法安全识别微信会话列表，请将窗口调整为普通大小。')
    box=(x0,y0,x1,y1)
    _check(target,stop)
    tile=_crop(target,box)
    rows=_scan(tile,stop)
    _check(target,stop)
    hits=[]
    for row in rows or ():
        try:
            text,l,t,r,b=row
        except Exception:
            continue
        if not isinstance(text,str) or not text.strip():
            continue
        if not (round(4*s)<=l<r<=tile.width-round(4*s)):
            continue
        if not (round(9*s)<=b-t<=round(30*s)):
            continue
        if not _ocr_match_name(text,name):
            continue
        hits.append(((x0+(l+r)//2, y0+(t+b)//2), (l,t,r,b)))
    if not hits:
        raise _Fail('NOT_FOUND','可见列表里未找到完整同名会话。请核对识别文字、把目标滚到可见位置或拉宽左栏。')
    if len(hits)!=1:
        raise _Fail('AMBIGUOUS','有多个同名会话，未选择。请手动核对。')
    point,(rl,rt,rr,rb)=hits[0]
    # Snapshot only the matched row strip. A hover tint on one row changes
    # the whole-pane bytes non-uniformly and would abort every real click;
    # _same_strip tolerates a uniform tint on this small strip while still
    # detecting scrolling, replaced rows or changed text.
    pad_x,pad_y=round(4*s),round(3*s)
    cx0=max(0,rl-pad_x); cy0=max(0,rt-pad_y)
    cx1=min(tile.width,rr+pad_x); cy1=min(tile.height,rb+pad_y)
    row_box=(x0+cx0,y0+cy0,x0+cx1,y0+cy1)
    row_raw=tile.crop((cx0,cy0,cx1,cy1)).tobytes()
    if observed is not None:
        observed[row_box]=row_raw
    return point, row_box, row_raw


def _scroll_session_list(target, divider, stop):
    """Scroll the verified left conversation list by a bounded wheel step.

    Only used after an explicit named request found no match in the currently
    visible rows. Cursor position is saved and restored; no click/typing/search.
    """
    s=target.dpi/96
    lx=target.rect[0]+max(round(70*s), min(divider//2, divider-round(20*s)))
    ly=target.rect[1]+max(round(130*s), target.rect[3]//2)
    if not (target.rect[0]<lx<target.rect[0]+divider
            and target.rect[1]+round(70*s)<=ly<target.rect[1]+target.rect[3]-round(12*s)):
        raise _Fail('LAYOUT','无法定位微信会话列表以滚动。')
    _check(target,stop)
    _hit(target,(lx-target.rect[0],ly-target.rect[1]))
    u=C.WinDLL('user32',use_last_error=True)
    u.GetCursorPos.argtypes=[C.POINTER(W.POINT)]
    u.GetCursorPos.restype=W.BOOL
    u.SetCursorPos.argtypes=[C.c_int,C.c_int]
    u.SetCursorPos.restype=W.BOOL
    u.mouse_event.argtypes=[W.DWORD,W.DWORD,W.DWORD,W.DWORD,C.c_void_p]
    u.mouse_event.restype=None
    pt=W.POINT()
    saved=bool(u.GetCursorPos(C.byref(pt)))
    try:
        _check(target,stop)
        if not u.SetCursorPos(int(lx),int(ly)):
            raise _Fail('SCROLL','无法定位到微信会话列表，未滚动。')
        time.sleep(0.06)
        _check(target,stop)
        u.mouse_event(0x0800,0,0,int(-360)&0xFFFFFFFF,None)
    finally:
        if saved:
            try:
                u.SetCursorPos(int(pt.x),int(pt.y))
            except Exception:
                pass
    time.sleep(0.25)
    _check(target,stop)


def _find_after_scroll(target, divider, name, stop, observed, deadline):
    """Bounded downward scan of the visible conversation list after NOT_FOUND."""
    last=None
    for _ in range(4):
        _check(target,stop)
        if time.monotonic()>=deadline:
            break
        _scroll_session_list(target,divider,stop)
        _check(target,stop)
        observed.clear()
        try:
            return _find(target,divider,name,stop,observed=observed)
        except _Fail as exc:
            if exc.code!='E_WECHAT_NOT_FOUND':
                raise
            last=exc
    raise last or _Fail('NOT_FOUND','可见列表里未找到完整同名会话。')


def _find(target,divider,name,stop,*,observed=None):
    if getattr(_CONTEXT,'layout_new',False):
        return _find_new(target,divider,name,stop,observed=observed)
    if len(name)<2 or len(name)>60:
        raise _Fail('NAME','请使用完整且清晰可见的会话名。')
    bands=_name_bands(target,divider,physical=True) if observed is not None else _name_bands(target,divider)
    s=target.dpi/96
    # A stitched list can be deskewed as a paragraph by Windows at 125%.
    # Scan isolated title strips instead. Keep no OCR text outside this call.
    hits=[]
    deadline=time.monotonic()+7
    for box in bands:
        _check(target,stop)
        if time.monotonic()>deadline:
            raise _Fail('OCR_TIMEOUT','本机会话识别超时，未点击，请稍后重试。')
        tile=_crop(target,box)
        rows=_scan(tile,stop)
        if observed is not None:
            observed[box]=tile.tobytes()
        if not rows:
            continue
        text,l,t,r,b=rows[0]
        if observed is not None and not (0<=l<r<=tile.width and 0<=t<b<=tile.height):
            raise _Fail('INEXACT','无法核实会话名称的位置，未点击。')
        if _norm(text)!=_norm(name) or l>round(24*s) or b-t<round(9*s):
            continue
        if r>=tile.width-round(4*s) or any(x[1]-r<round(20*s) or not re.fullmatch(
                r'\d{1,2}[:：]\d{2}|昨天|星期[一二三四五六日]',x[0]) for x in rows[1:]):
            raise _Fail('INEXACT','会话名称有省略或附加文字，未点击。')
        hits.append((box,tile.tobytes(),(box[0]+(l+r)//2,box[1]+(t+b)//2)))
    if not hits:
        raise _Fail('NOT_FOUND','可见列表里未找到完整同名会话。请核对识别文字、把目标滚到可见位置或拉宽左栏。')
    if len(hits)!=1:
        raise _Fail('AMBIGUOUS','有多个同名会话，未选择。请手动核对。')
    box,original,point=hits[0]
    return point,box,original


def _title_new(target, divider, name, stop):
    s=target.dpi/96
    left=divider+round(8*s)
    right=min(target.rect[2]-round(70*s), left+round(420*s))
    top,bottom=round(24*s),round(84*s)
    if right-left<round(80*s) or bottom<=top:
        return False
    _check(target,stop)
    tile=_crop(target,(left,top,right,bottom))
    rows=_scan(tile,stop)
    _check(target,stop)
    if not rows:
        return False
    text,l,t,r,b=rows[0]
    if l>round(40*s) or r>=tile.width-2 or not _ocr_match_title(text,name):
        return False
    return all(_ocr_member_only(row[0]) for row in rows[1:])


def _title(target,divider,name,stop):
    if getattr(_CONTEXT,'layout_new',False):
        return _title_new(target,divider,name,stop)
    from wechat_uia import _title_matches
    s=target.dpi/96
    left=divider+round(6*s)
    width=min(target.rect[2]-round(92*s)-left,round(440*s))
    if width<round(80*s):
        return False
    tile=_crop(target,(left,round(6*s),left+width,round(55*s)))
    rows=_scan(tile,stop)
    if not rows:
        return False
    text,l,t,r,b=rows[0]
    if l>round(36*s) or r>=width-2 or not _title_matches(_norm(text),_norm(name)):
        return False
    return all(re.fullmatch(r'[(（][0-9]+[)）]',row[0]) for row in rows[1:])


def _hit(target,point):
    u,k,_=wp._native()
    sx,sy=target.rect[0]+point[0],target.rect[1]+point[1]
    h=u.WindowFromPhysicalPoint(W.POINT(sx,sy))
    if not h:
        raise _Fail('COVER','会话行不可见，请移开遮挡。')
    pid,root,tid,born,image,path=wp._identity(u,k,h)
    if ((root,pid,tid,born)!=(target.hwnd,target.pid,target.thread,target.created) or len(path)>3 or
            any(cls not in ('mmuirendersubwindowhw','weixin',target.cls) for _,cls,_ in path)):
        raise _Fail('COVER','会话行被其他窗口遮挡或不是微信列表，未点击。')
    pt=W.POINT(sx,sy);rc=W.RECT()
    if (not u.IsWindowVisible(h) or not u.IsWindowEnabled(h) or not u.ScreenToClient(h,C.byref(pt)) or
            not u.GetClientRect(h,C.byref(rc)) or not (0<=pt.x<rc.right and 0<=pt.y<rc.bottom)):
        raise _Fail('COVER','会话行不在可操作区域。')
    return wp.Token(h,pid,root,tid,born,image,path,(),(sx,sy),'click'),(pt.x,pt.y)


def _deliver(target,point,token,client,stop):
    u,k,_=wp._native()
    if not wp._BUSY.acquire(blocking=False):
        raise _Fail('BUSY','已有独立指针操作，未重复选择会话。')
    try:
        _check(target,stop)
        focus=wp._focus(u)
        if (focus[0]!=target.hwnd and not (wp._assistant_foreground() and
                (wp.work_hwnd()==target.hwnd or wp.wechat_work_hwnd()==target.hwnd))):
            raise _Fail('CHANGED','操作前的前台不再是微信或助手，未点击。')
        if _hit(target,point)!=(token,client) or wp._focus(u)!=focus:
            raise _Fail('CHANGED','微信列表已经变化，未点击。')
        if stop(): raise InterruptedError
        try:
            wp._send(u,token,wp._WM_DOWN,1,client)
        finally:
            # Never retarget the release, even on an uncertain DOWN.
            wp._same(u,k,token)
            wp._send(u,token,wp._WM_UP,0,client)
    finally:
        wp._BUSY.release()


def _entry_render_layer(u,k,target,node,expected,reported,pt,path,area):
    """Prove a non-interactive WeChat surface, not just a matching parent PID.

    ChildWindowFromPointEx(..., SKIPINVISIBLE) tests rectangles. The actual
    mouse hit can be the parent when a disabled/transparent renderer covers
    the whole client. Only this entry-specific cross-check may reconcile them.
    """
    if not reported or reported==node or reported==expected:
        return None
    try:
        pid,root,tid,born,image,chain=wp._identity(u,k,reported)
        if ((pid,root,tid,born,image)!=(target.pid,target.hwnd,target.thread,target.created,
                                      ntpath.basename(target.path).casefold())
                or chain[1:]!=path or chain[0][1] not in ('mmuirendersubwindowhw','weixin',target.cls)
                or u.GetAncestor(reported,1)!=node or not u.IsWindowVisible(reported)):
            return None
        style,ex=wp._style(u,reported,-16),wp._style(u,reported,-20)
        if (not style & 0x40000000 or style & 0x80000000 or ex & 0x00400080
                or u.GetDpiForWindow(reported)!=target.dpi):
            return None
        # Skip neither an enabled button nor an unrelated transparent sibling.
        # Win32 must agree that ignoring this layer exposes the original hit.
        disabled=not u.IsWindowEnabled(reported)
        if (not (disabled or ex & 0x20) or u.ChildWindowFromPointEx(node,pt,7)!=expected):
            return None
        rect,origin=W.RECT(),W.POINT()
        if (not u.GetClientRect(reported,C.byref(rect)) or not u.ClientToScreen(reported,C.byref(origin))
                or (origin.x,origin.y,rect.right,rect.bottom)!=area
                or u.ChildWindowFromPointEx(reported,pt,1) not in (None,reported)
                or u.ChildWindowFromPointEx(node,pt,1)!=reported):
            return None
        return chain[0],style,ex,disabled
    except Exception:
        return None


def _session_render_layer(u,k,target,node,expected,reported,pt,path,area):
    """Allow only WeChat 4.x's full-client layered transparent render child.

    Newer WeChat paints the whole client in an enabled, layered, transparent
    same-process child; WindowFromPhysicalPoint still resolves to the root.
    A plain transparent child without WS_EX_LAYERED is not accepted (old
    session checks stay strict), and every identity/rectangle/DPI check must
    agree before treating it as a non-interactive surface.
    """
    if not reported or reported==node or reported==expected:
        return None
    try:
        pid,root,tid,born,image,chain=wp._identity(u,k,reported)
        if ((pid,root,tid,born,image)!=(target.pid,target.hwnd,target.thread,target.created,
                                      ntpath.basename(target.path).casefold())
                or chain[1:]!=path or chain[0][1] not in ('mmuirendersubwindowhw','weixin',target.cls)
                or u.GetAncestor(reported,1)!=node or not u.IsWindowVisible(reported)):
            return None
        style,ex=wp._style(u,reported,-16),wp._style(u,reported,-20)
        if (not style & 0x40000000 or style & 0x80000000
                or not ex & 0x80000 or not ex & 0x20 or ex & 0x00400080
                or not u.IsWindowEnabled(reported) or u.GetDpiForWindow(reported)!=target.dpi):
            return None
        if u.ChildWindowFromPointEx(node,pt,7)!=expected:
            return None
        rect,origin=W.RECT(),W.POINT()
        if (not u.GetClientRect(reported,C.byref(rect)) or not u.ClientToScreen(reported,C.byref(origin))
                or (origin.x,origin.y,rect.right,rect.bottom)!=area
                or u.ChildWindowFromPointEx(reported,pt,1) not in (None,reported)
                or u.ChildWindowFromPointEx(node,pt,1)!=reported):
            return None
        return chain[0],style,ex,False
    except Exception:
        return None


def _physical_hit(target,x,y,*,entry_diag=None):
    """Pin a screen pixel and its entire visible client chain, not a WM sink."""
    ox,oy,width,height=target.rect
    if not (type(x) is int and type(y) is int and ox<=x<ox+width and oy<=y<oy+height):
        raise _Fail('COVER','会话位置不在原窗口内，已停止。')
    login=entry_diag is not None

    def deny(reason,note):
        if login:
            entry_diag['hit']=reason
            raise _Fail('COVER',note+'，未点击。')
        raise _Fail('COVER','会话位置被遮挡或不在原客户区，已停止。')

    u,k,_=wp._native()
    point=W.POINT(x,y)
    h=u.WindowFromPhysicalPoint(point)
    if not h or not u.MonitorFromPoint(point,0):
        if login:
            deny(1,'微信按钮不在可见屏幕内，请完整显示登录小窗')
        raise _Fail('COVER','会话位置不可见，已停止。')
    try:
        pid,root,tid,born,image,path=wp._identity(u,k,h)
    except wp._Problem as exc:
        if login:
            if exc.reason==wp._Reason.ASSISTANT:
                deny(2,'助手浮窗遮住了微信按钮，请先移开浮窗')
            deny(3,'无法核对按钮上方的窗口，请先移开菜单或其他浮层')
        if exc.reason==wp._Reason.ASSISTANT:
            raise _Fail('COVER','会话行被助手浮窗遮挡，请移开浮窗或滚动会话列表。') from None
        raise _Fail('COVER','会话位置被其他窗口或系统界面遮挡，已停止。') from None
    if ((root,pid,tid,born,image)!=(target.hwnd,target.pid,target.thread,target.created,ntpath.basename(target.path))
            or path[-1]!=(root,target.cls,0)):
        if login:
            deny(4,'微信按钮被其他窗口遮住，请切回原微信小窗')
        raise _Fail('COVER','目标点不属于原微信窗口，已停止。')
    # Same-process, same-thread native children may be Qt renderers of
    # different classes. Require a stable identity, not WM-specific styles.
    geometry=[]
    layers=[]
    child=h
    for depth,(node,cls,_) in enumerate(path):
        rc,pt,origin=W.RECT(),W.POINT(x,y),W.POINT()
        if not u.IsWindowVisible(node) or not u.IsWindowEnabled(node) or cls in wp._EDIT:
            deny(5,'微信按钮区域存在禁用控件或输入框')
        if (not u.GetClientRect(node,C.byref(rc)) or not u.ClientToScreen(node,C.byref(origin))
                or not u.ScreenToClient(node,C.byref(pt))):
            deny(6,'无法取得微信按钮所在区域的坐标')
        if (pt.x,pt.y)!=(x-origin.x,y-origin.y) or not (0<=pt.x<rc.right and 0<=pt.y<rc.bottom):
            deny(7,'微信按钮坐标和窗口范围不一致，请保持窗口在同一屏幕')
        area=(origin.x,origin.y,rc.right,rc.bottom)
        reported=u.ChildWindowFromPointEx(node,pt,1)
        if reported!=child:
            layer=(_entry_render_layer(u,k,target,node,child,reported,pt,path[depth:],area)
                   if login else _session_render_layer(u,k,target,node,child,reported,pt,path[depth:],area))
            if layer is None:
                deny(8,'微信按钮下的控件与实际落点不一致，请确认没有弹层')
            layers.append((depth,layer))
            if login:
                entry_diag['renderer']=1
        geometry.append(area)
        child=node
    gui=wp._Gui();gui.size=C.sizeof(gui)
    if (geometry[-1]!=target.rect or not u.GetGUIThreadInfo(0,C.byref(gui)) or not gui.active
            or gui.active!=u.GetForegroundWindow() or gui.capture or gui.move or gui.menu or gui.flags & 0x1e
            or u.WindowFromPhysicalPoint(point)!=h):
        raise _Fail('CHANGED','微信前台或鼠标状态已变，已停止。')
    binding=(path,tuple(geometry))
    if layers:
        binding+= (tuple(layers),)
    return binding,(gui.active,gui.focus)


def _press(target,x,y,click,guard,reserve,check):
    """Invoke only once; close the final check even if the backend throws."""
    check()
    original=_physical_hit(target,x,y)
    owner=threading.get_ident()
    active=True
    checked=failed=False

    def ready():
        nonlocal checked,failed
        if not active or failed or threading.get_ident()!=owner:
            failed=True
            return False
        try:
            check()
            guard()
            check()
            if _physical_hit(target,x,y)!=original:
                raise _Fail('CHANGED','微信会话位置已变，已停止。')
            check(window=False)  # stop and expiry even after the last native call
            checked=True
            return True
        except Exception:
            failed=True
            return False

    reserve()
    try:
        delivered=click(x,y,ready)
    finally:
        active=False
        guard=None  # a retained check must not keep UIA rows or pixels alive
    check()
    if delivered is not True and failed and not checked:
        # The callback's pre-click guard rejected the press before mouse-down.
        raise _Fail('UNVERIFIED','未能确认原会话位置或单击结果，已停止，不会重复点击。', preflight=True)
    if failed or not checked or delivered is not True:
        raise _Fail('UNVERIFIED','未能确认原会话位置或单击结果，已停止，不会重复点击。')
    # A click may legitimately activate WeChat or move keyboard focus.
    if _physical_hit(target,x,y)[0]!=original[0]:
        raise _Fail('CHANGED','点击后微信会话位置已变，未重复点击。')
    check()


def _same_strip(original,tile):
    """Accept a uniform hover tint, never a new or displaced glyph."""
    if original==tile.tobytes():
        return True
    import numpy as np
    before=np.frombuffer(original,dtype=np.uint8).reshape(tile.height,tile.width,3).astype(np.int16)
    after=np.asarray(tile,dtype=np.int16)
    bg0=np.median(before,axis=(0,1)); bg1=np.median(after,axis=(0,1))
    shift=bg1-bg0
    if np.max(np.abs(shift))>48 or not np.any(shift):
        return False
    # Each antialiased pixel is a blend of the same ink and the changing
    # background. Its delta must lie between zero and the background delta.
    change=after-before
    return bool(np.all(change>=np.minimum(0,shift)-3) and np.all(change<=np.maximum(0,shift)+3)
                and np.all(np.abs(change[np.max(np.abs(before-bg0),axis=2)<=3]-shift)<=4))


def run(name,target,stop,*,allow_visual=True,
        physical_click: Callable[[int,int,Callable[[],bool]],bool] | None=None,
        scroll_list: bool=False, physical_click_factory: Callable[[],Callable] | None=None):
    """Only this direct user intent can opt into the local WeChat adapter."""
    import wechat_uia
    attempted=False
    physical=physical_click is not None
    method='wechat_uia_physical' if physical else 'wechat_uia'
    try:
        if not isinstance(target,Target) or not name or not name.isprintable():
            raise _Fail('TARGET','请保持微信主窗口在前台，并说出一个完整会话名称。')
        _handoff_from_assistant(target)
        _check(target,stop)
        if physical:
            if not callable(physical_click):
                raise _Fail('TARGET','微信单击未就绪，已停止。')
            def dispatch(x,y,guard,reserve,check):
                try:
                    _press(target,x,y,physical_click,guard,reserve,check)
                except _Fail as exc:
                    raise wechat_uia._Stop(exc.code,str(exc)) from None
            r=wechat_uia.select_session(target.hwnd,target.pid,name,lambda:_valid(target),stop,
                                        dispatch_point=dispatch)
            if not (r.get('ok') is False and r.get('attempted') is False and r.get('fallback_safe') is True
                    and r.get('error_code') in ('E_WECHAT_UIA_EMPTY','E_WECHAT_UIA_LIST')):
                return r
        else:
            r=wechat_uia.select_session(target.hwnd,target.pid,name,lambda:_valid(target),stop)
        if r.get('attempted') or r.get('cancelled') or not r.get('fallback_safe'):
            return r
        if not allow_visual or (physical and allow_visual is not True):
            raise _Fail('VISUAL_DISABLED','微信未开放会话控件，当前设置禁止坐标选择或本地识图，未点击。')
        if target.cls=='wechatmainwndforpc':
            raise _Fail('VERSION','当前微信版本没有可用会话控件，未进行图像操作。')
        method='wechat_local_ocr_physical' if physical else 'wechat_local_ocr'
        deadline=time.monotonic()+7
        def check(window=True):
            if window:
                _check(target,stop)
            if physical and stop():
                raise InterruptedError
            if physical and time.monotonic()>=deadline:
                raise _Fail('OCR_TIMEOUT','本机会话识别超时，已停止，不会重复点击。')

        check()
        if physical:
            click=physical_click
            attempts=4 if scroll_list else 1
            for attempt in range(attempts):
                observed={}
                _CONTEXT.layout_new=False
                divider=_layout(target,physical=True)
                try:
                    point,box,original=_find(target,divider,name,stop,observed=observed)
                except _Fail as exc:
                    if not scroll_list or exc.code!='E_WECHAT_NOT_FOUND':
                        raise
                    point,box,original=_find_after_scroll(target,divider,name,stop,observed,deadline)
                x,y=target.rect[0]+point[0],target.rect[1]+point[1]
                check()
                _physical_hit(target,x,y)
                if _title(target,divider,name,stop):
                    check()
                    return dict(ok=True,verified=True,attempted=False,method=method,
                                detail='当前已是目标微信会话，标题已核对。')
                check()

                def guard(divider=divider, observed=observed):
                    if (_layout(target,physical=True)!=divider or
                            any(not _same_strip(raw,_crop(target,area)) for area,raw in observed.items())):
                        raise _Fail('CHANGED','微信列表或会话名称已变化，已停止。')

                def reserve():
                    nonlocal attempted
                    check()
                    attempted=True

                try:
                    guard()
                except _Fail:
                    if scroll_list and attempt+1<attempts:
                        time.sleep(0.2)
                        check()
                        if physical_click_factory:
                            click=physical_click_factory()
                        continue
                    raise
                try:
                    _press(target,x,y,click,guard,reserve,check)
                except _Fail as exc:
                    if scroll_list and exc.preflight:
                        # Preflight rejection is provably before mouse-down (live list reorder).
                        attempted=False
                        if attempt+1<attempts:
                            time.sleep(0.2)
                            check()
                            if physical_click_factory:
                                click=physical_click_factory()
                            continue
                    raise
                break
            deadline=time.monotonic()+2
        else:
            _CONTEXT.layout_new=False
            divider=_layout(target)
            point,box,original=_find(target,divider,name,stop)
            check()
            token,local=_hit(target,point)
            if _title(target,divider,name,stop):
                check()
                return dict(ok=True,verified=True,attempted=False,method=method,detail='当前已是目标微信会话，标题已核对。')
            check()
            if _layout(target)!=divider or _crop(target,box).tobytes()!=original:
                raise _Fail('CHANGED','微信列表已滚动或会话行发生变化，未点击。')
            attempted=True
            _deliver(target,point,token,local,stop)
        for delay in (.12,.22,.35):
            time.sleep(delay);check()
            if _title(target,divider,name,stop):
                if physical and _layout(target,physical=True)!=divider:
                    raise _Fail('CHANGED','微信布局已变，无法确认选择结果。')
                check()
                return dict(ok=True,verified=True,attempted=True,method=method,
                            detail='已切换微信会话并核对聊天标题，没有发送消息。')
        raise _Fail('UNVERIFIED','微信未显示匹配的聊天标题，不能确认切换成功，未重复点击。')
    except InterruptedError:
        return dict(ok=False,verified=False,attempted=attempted,method=method,cancelled=True,detail='已停止微信会话选择。')
    except _Fail as exc:
        return dict(ok=False,verified=False,attempted=attempted,method=method,error_code=exc.code,detail=str(exc))
    except Exception:
        return dict(ok=False,verified=False,attempted=attempted,method=method,error_code='E_WECHAT_UNAVAILABLE',
                    detail='微信未能确认操作，已停止，不会重复点击。' if physical else
                           '微信未能确认操作，已停止，不会改用系统鼠标或重复点击。')
