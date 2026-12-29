"""A bounded, client-only rendering of the original Qt entry window's lower half.

Never obtain a desktop DC. The worker owns the DIB, not a pointer controller;
a slow PrintWindow cannot resume an action after cancellation or timeout.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import threading
import time

import wechat_session as wx
import window_pointer as wp


_BUSY = threading.Lock()
_TIMEOUT = .8
_CLIENT_FULL_CONTENT = 0x1 | 0x2  # PW_CLIENTONLY | PW_RENDERFULLCONTENT


def _verify(target):
    """Do not ask for a new rendering of a protected or replaced window."""
    if wx._trusted(target,entry=True) != target:
        raise wx._Fail('CHANGED','原微信小窗已发生变化，未继续读取。')
    u,_,d = wp._native()
    wp._check_root(u,d,target.hwnd)
    user = C.WinDLL('user32',use_last_error=True)
    affinity = W.DWORD()
    user.GetWindowDisplayAffinity.argtypes = (W.HWND,C.POINTER(W.DWORD))
    user.GetWindowDisplayAffinity.restype = W.BOOL
    if not user.GetWindowDisplayAffinity(target.hwnd,C.byref(affinity)) or affinity.value:
        raise wx._Fail('ENTRY_PROTECTED','无法确认微信小窗允许读取，未继续。请在微信中手动操作。')


def _render(target, active):
    from PIL import Image
    import mini_edge as gdi
    _,_,width,height = target.rect
    top = height//2
    rows = height-top
    if width < 1 or rows < 1 or width*height > 4_000_000:
        raise ValueError
    active()
    _verify(target)
    user = C.WinDLL('user32',use_last_error=True)
    graphics = C.WinDLL('gdi32',use_last_error=True)
    draw = gdi._bind(user,'PrintWindow',W.BOOL,W.HWND,W.HDC,W.UINT)
    clip = gdi._bind(graphics,'IntersectClipRect',C.c_int,W.HDC,C.c_int,C.c_int,C.c_int,C.c_int)
    bounds = gdi._bind(graphics,'GetClipBox',C.c_int,W.HDC,C.POINTER(W.RECT))
    flush = gdi._bind(graphics,'GdiFlush',W.BOOL)
    dc = bitmap = old = address = None
    stride = width*4
    size = stride*height
    try:
        # PrintWindow may reset a translated viewport or copy device pixels
        # directly. Keep its original 1:1 client coordinate system. Clip at
        # the actual client row, never rely on a negative viewport origin.
        dc = gdi._check(gdi._make_dc(None))
        head = gdi._BitmapHeader(C.sizeof(gdi._BitmapHeader),width,-height,1,32)
        data = C.c_void_p()
        bitmap = gdi._check(gdi._make_bmp(dc,C.byref(head),0,C.byref(data),None,0))
        old = gdi._check(gdi._select(dc,bitmap))
        address = gdi._check(data.value)
        C.memset(address,0,size)
        if clip(dc,0,top,width,height) not in (2,3):
            raise ValueError('empty render area')
        rect = W.RECT()
        if (bounds(dc,C.byref(rect))!=2 or
                (rect.left,rect.top,rect.right,rect.bottom)!=(0,top,width,height)):
            raise ValueError('unexpected client clip')
        active()
        _verify(target)
        active()
        gdi._check(draw(target.hwnd,dc,_CLIENT_FULL_CONTENT))
        gdi._check(flush())
        # Some providers ignore clipping. Never copy, inspect, OCR or save
        # anything above the permitted rows, and erase native storage on exit.
        C.memset(address,0,stride*top)
        active()
        _verify(target)
        active()
        return Image.frombytes('RGB',(width,rows),C.string_at(address+stride*top,stride*rows),'raw','BGRX',0,1)
    finally:
        if address:
            C.memset(address,0,size)
        if dc and old:
            gdi._select(dc,old)
        if bitmap:
            gdi._delete(bitmap)
        if dc:
            gdi._delete_dc(dc)


def read(target,check):
    """One bounded read, no activation or input. Discard all late results."""
    check()
    if not _BUSY.acquire(blocking=False):
        raise wx._Fail('ENTRY_BUSY','微信上一次取图还未结束，未再次请求。')
    expires = time.monotonic()+_TIMEOUT
    cancelled,done = threading.Event(),threading.Event()
    box = {}

    def active():
        if cancelled.is_set() or time.monotonic() >= expires:
            raise InterruptedError

    def work():
        try:
            active()
            image = _render(target,active)
            active()
            box['image'] = image
        except wx._Fail as exc:
            box['error'] = (exc.code.removeprefix('E_WECHAT_'),str(exc))
        except Exception:
            pass  # No provider strings, pixel buffers or stack frames leave the worker.
        finally:
            _BUSY.release()
            done.set()

    try:
        threading.Thread(target=work,name='wechat-dialog-render',daemon=True).start()
    except Exception:
        _BUSY.release()
        raise
    try:
        while not done.is_set() and time.monotonic()<expires:
            if done.wait(.035):
                break
            check()
        check()
        if not done.is_set() or time.monotonic()>=expires:
            raise wx._Fail('ENTRY_TIMEOUT','微信小窗取图超时，未点击，也不会在稍后补点。')
        if 'error' in box:
            raise wx._Fail(*box['error'])
        if 'image' not in box:
            raise wx._Fail('ENTRY_BLANK','微信小窗未返回可用画面，未点击。请在微信中手动操作。')
        return box['image']
    finally:
        cancelled.set()
        box.clear()
