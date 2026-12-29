"""A real click must still hit the object the user asked about.

No input on import. Callers supply a live, cancellable physical-pointer guard.
The WeChat adapter supplies a synchronous verified-row predicate; generic
vision clicks use a request-local window pin and a patch of the actual image.
"""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass
from typing import Callable

import safety_gate
import window_pointer as wp


def _ready(control):
    return (control.pointer_guard is not None and not control.should_stop() and
            safety_gate.direct(control.agent.cfg) and
            not (control.agent.cfg.get('safety') or {}).get('block_pointer'))


def _input_clear():
    # A click with an already-held modifier/button can be a drag, selection
    # extension or shortcut. Never synthesize a key-up for the user's input.
    user=C.WinDLL('user32',use_last_error=True)
    user.GetAsyncKeyState.argtypes=[C.c_int]
    user.GetAsyncKeyState.restype=C.c_short
    return not any(user.GetAsyncKeyState(k)&0x8000 for k in (1,2,4,5,6,16,17,18,91,92))


def _at(x,y):
    u,_,_=wp._native()
    target=wp._point(x,y)
    return bool(u.MonitorFromPoint(target,0) and u.WindowFromPhysicalPoint(target))


def click_once(ops,control,x:int,y:int,check:Callable[[],bool],button='left') -> bool:
    """Revalidate after hover. Do not re-position between check and DOWN."""
    if (button not in ('left','right','middle') or type(x) is not int or type(y) is not int or
            not callable(check) or not _ready(control) or not _at(x,y) or not _input_clear()):
        return False
    if check() is not True or not _ready(control):
        return False
    ops.mouse_move_to(x,y)  # backend checks SetCursorPos and raises on failure
    if (not _ready(control) or check() is not True or not _input_clear() or
            ops.cursor_pos() != (x,y) or not _ready(control)):
        return False
    # mouse_down/up use the backend's strict SendInput count checks. Never
    # retry a press; release even if the caller was stopped in the meantime.
    ops.mouse_down(button)
    try:
        ops.mouse_up(button)
    except Exception:
        try:
            released,_,_=ops._release_drag_button(button,control.should_stop)
        except Exception:
            released=False
        if not released:
            control.request_stop('mouse_release_failed')
        return False
    return True


def wechat_click(control):
    """Issue exactly one callback, never expose it to scripts or model JSON."""
    used=False
    def send(x,y,check):
        nonlocal used
        if used or not _ready(control) or control.wechat_target is None:
            return False
        used=True
        from actions import _backend
        ops,_,_=_backend()
        return click_once(ops,control,x,y,check)
    return send


def scene():
    """No screen read, no title; only the frontmost work window is eligible."""
    try:
        h=wp.work_hwnd() or wp.visible_work_hwnd()
        if not h:
            return None
        u,k,d=wp._native()
        pid,root,tid,born,image,path=wp._identity(u,k,h)
        wp._check_root(u,d,root)
        if root!=h or len(path)!=1 or wp._style(u,h,-20)&0x080000A0:
            return None
        origin,rc=W.POINT(),W.RECT()
        dpi=u.GetDpiForWindow(h)
        if (not dpi or not u.ClientToScreen(h,C.byref(origin)) or not u.GetClientRect(h,C.byref(rc)) or
                rc.right<=0 or rc.bottom<=0 or u.GetAwarenessFromDpiAwarenessContext(u.GetThreadDpiAwarenessContext())!=2):
            return None
        return (root,pid,tid,born,image,path[-1],(origin.x,origin.y,rc.right,rc.bottom,dpi))
    except Exception:
        return None


def _point_identity(x,y,original):
    if original is None or scene()!=original:
        return None
    u,k,_=wp._native();p=wp._point(x,y)
    h=u.WindowFromPhysicalPoint(p)
    if not h or not u.IsWindowEnabled(h) or not u.IsWindowVisible(h):
        return None
    pid,root,tid,born,image,path=wp._identity(u,k,h)
    if (root,pid,tid,born,image)!=original[:5]:
        return None
    return h,path


def _visible_patch(box):
    from PIL import ImageGrab
    return ImageGrab.grab(bbox=box).convert('L')


@dataclass(frozen=True)
class ScreenPoint:
    point:tuple
    original:tuple
    identity:tuple
    box:tuple
    image:object

    def check(self):
        try:
            current=_visible_patch(self.box)
            if self.image.size!=current.size:
                return False
            # Compare residuals after removing a uniform hover tint; an
            # average color alone cannot detect a replacement label.
            import numpy as np
            before=np.asarray(self.image,dtype=np.int16)
            after=np.asarray(current,dtype=np.int16)
            delta=after-before
            tint=float(np.median(delta))
            if abs(tint)>60 or float(np.mean(np.abs(delta-tint)>28))>.022:
                return False
            return _point_identity(*self.point,self.original)==self.identity
        except Exception:
            return False


def bind(point,original,frame,mask):
    """Use the same unscaled ImageGrab frame, not an untrusted model label."""
    if not original or frame is None:
        raise RuntimeError('无法核实看屏时的原窗口，请把目标应用切到前台。')
    x,y=point
    if mask:
        ox,oy,w,h=mask
        if ox-4<=x<ox+w+4 and oy-4<=y<oy+h+4:
            raise RuntimeError('点击位置被助手遮挡，请先挪开浮窗。')
    identity=_point_identity(x,y,original)
    if not identity:
        raise RuntimeError('落点已被遮挡或不在原窗口，未点击。')
    box=(max(0,x-32),max(0,y-14),min(frame.width,x+33),min(frame.height,y+15))
    return ScreenPoint(point,original,identity,box,frame.crop(box).convert('L'))
