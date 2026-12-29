"""Per-assistant pointer, independent of the Win32 system cursor.

Movement is purely visual. A press must separately bind a window and an
accessible target. Never reposition the real mouse, restore it after a click,
or replay a gesture via another method after an uncertain dispatch.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, replace

import host_window
import safety_gate
import window_pointer
from actions import norm_to_px, screen_size


def _point(a, size):
    return norm_to_px(a['x'], a['y'], size)


def _root(x, y):
    from canvas_target import root_at
    return root_at(x, y)


def _center(size):
    """Never borrow the user's current cursor to decide where to scroll."""
    from actions import _backend
    _, _, windows = _backend()
    for w in windows.list_windows(visible_only=True, title_only=True, include_tool_windows=False):
        if not host_window.external(w) or w.get('minimized'):
            continue
        b = w.get('bounds') or {}
        x, y = b.get('x', 0)+b.get('width', 0)//2, b.get('y', 0)+b.get('height', 0)//2
        if 0 <= x < size[0] and 0 <= y < size[1] and _root(x,y) == w.get('hwnd'):
            return x, y
        break
    raise RuntimeError('没有明确的滚动区域。请先把助手指针移到目标区域。')


def _inspect(x, y):
    """Only read type/identity and safety metadata. No element values."""
    from actions import _backend
    _backend()
    from rpa_backend import uia

    def read():
        ctrl = uia.auto.ControlFromPoint(x,y)
        if ctrl is None:
            raise RuntimeError('没有找到可访问的控件。')
        info = uia.info(ctrl, with_patterns=True)
        rid = tuple(ctrl.GetRuntimeId() or ())
        return info, rid

    return uia._run_in_uia_thread(read, timeout=3.0)


def _fingerprint(info, rid, token):
    if (not rid or not info.get('enabled') or info.get('offscreen') or info.get('isPassword')
            or host_window.is_self(info.get('processId'), info.get('hwnd')) or info.get('processId') != token.pid):
        raise RuntimeError('无法确认目标控件，或目标已禁用、不可见、属于密码框。')
    return (rid, info['processId'], info.get('controlType'), info.get('name'), info.get('automationId'),
            tuple(sorted((info.get('bounds') or {}).items())))


def _pin(token, fingerprint):
    # No title, raw UIA name or application content in cross-turn state. The
    # gesture kind may legitimately change (a marker followed by a wheel).
    key = (token.root, token.hwnd, token.pid, token.tid, token.created, token.path,
           token.geometry, token.start, fingerprint)
    return hashlib.sha256(repr(key).encode('utf8', 'surrogatepass')).digest()


def _mark(point):
    """Read identity only. A pure move must work even on an unbindable area."""
    from actions import _backend
    token = window_pointer.bind(*point,kind='click')
    _backend()
    from rpa_backend import uia

    def identity():
        ctrl = uia.auto.ControlFromPoint(*point)
        if ctrl is None or ctrl.IsPassword:
            return None
        info = uia.info(ctrl,with_patterns=False)
        return _pin(token, _fingerprint(info,tuple(ctrl.GetRuntimeId() or ()),token))

    key = uia._run_in_uia_thread(identity, timeout=.25)
    return key if window_pointer.matches(token,*point) else None


def _cancelled():
    return {'ok': False, 'verified': False, 'cancelled': True, 'detail': '独立指针操作已停止。'}


def _method(a, info):
    if a['action'] != 'click' or a.get('button','left') != 'left' or a.get('clicks',1) != 1:
        return None
    patterns = {p.removesuffix('Pattern') for p in info.get('patterns', [])}
    kind = info.get('controlType')
    if 'SelectionItem' in patterns and kind in ('ListItem','TabItem','RadioButton','TreeItem'):
        return 'SelectionItem'
    if 'Toggle' in patterns and kind == 'CheckBox':
        return 'Toggle'
    if 'Invoke' in patterns and kind in ('Button','Hyperlink','MenuItem','SplitButton'):
        return 'Invoke'
    return None


@dataclass
class Binding:
    token: object
    points: list
    # Keep runtime IDs and full control names local to this run. Neither the
    # serialized plan nor the recording contains these references.
    identities: dict
    method: str | None


def _invoke(binding, stop):
    """Reacquire by point in one STA call. Do not activate or SetFocus."""
    from rpa_backend import uia
    point = binding.points[0]
    token, method = binding.token, binding.method
    deadline = time.monotonic()+4.0

    def apply():
        if stop() or time.monotonic() >= deadline:
            raise RuntimeError('操作已经取消或超时。')
        ctrl = uia.auto.ControlFromPoint(*point)
        info = uia.info(ctrl, with_patterns=False)
        if _fingerprint(info,tuple(ctrl.GetRuntimeId() or ()),token) != binding.identities[point]:
            raise RuntimeError('指针下的控件已经变化。')
        pattern = uia._pattern(ctrl, method+'Pattern')
        if pattern is None:
            raise RuntimeError('目标控件已不可用。')
        before = pattern.ToggleState if method == 'Toggle' else None
        if not window_pointer.matches(token,*point) or time.monotonic() >= deadline or stop():
            raise RuntimeError('原目标已改变或操作已停止。')
        if method == 'SelectionItem':
            pattern.Select()
            return bool(pattern.IsSelected)
        if method == 'Toggle':
            pattern.Toggle()
            return pattern.ToggleState != before
        pattern.Invoke()
        return None  # no generic way to prove an application's business outcome

    try:
        verified = uia._run_in_uia_thread(apply, timeout=4.)
    except Exception:
        verified = False
    if stop():
        return _cancelled()
    if verified is False:
        return {'ok':False,'verified':False,'method':'uia','error_code':'E_UIA_UNCONFIRMED',
                'detail':'无法核实控件操作，已停止，不会改用系统鼠标或补点。'}
    return {'ok':True,'verified':verified is True,'method':'uia_'+method.lower(),
            'detail':'已核实控件状态变化。' if verified else '已直接调用控件，应用内结果尚未核实。'}


class AssistantPointer:
    """Remember only a pixel, screen size and an opaque target identity."""
    def __init__(self, display=None):
        self.display = display
        self._last = None

    def position(self, size):
        last = self._last
        return last[0] if last and size == last[1] else None

    def clear(self):
        self._last = None

    def _show(self, point, kind):
        if self.display is not None and not self.display(*point,kind=kind):
            raise RuntimeError('独立指针暂时无法显示，未切换到系统鼠标。请恢复语音助手窗口。')

    def move(self, a, size, stop):
        dest = _point(a, size)
        start = self.position(size) or (size[0]//2, size[1]//2)
        duration = min(1000,max(0,int(a.get('duration',180)))) / 1000
        if start != dest and duration and self.display is not None:
            begin = time.monotonic()
            while not stop():
                t = (time.monotonic()-begin) / duration
                if t >= 1:
                    break
                f = t*t*(3-2*t)
                self._show(tuple(round(s+(d-s)*f) for s,d in zip(start,dest)), 'move')
                time.sleep(.016)
        if stop():
            return {'ok':False,'cancelled':True,'detail':'独立指针已停止。'}
        try:
            target = _mark(dest)
        except Exception:
            # Marker-only actions are allowed everywhere. Never treat an
            # unavailable identity as permission to press an arbitrary target.
            target = None
        if stop():
            return _cancelled()
        self._show(dest,'move')
        if stop():
            return {'ok':False,'cancelled':True,'detail':'独立指针已停止。'}
        self._last = dest,size,target
        text = ('助手指针已移到' if self.display is not None else '已设置独立坐标（无可视窗口）')
        return {'ok':True,'method':'independent_move','verified':True,'screen_x':dest[0],'screen_y':dest[1],
                'detail':f'{text} ({dest[0]}, {dest[1]})，未移动你的鼠标。'}

    def bind(self, a, size, *, require_previous=False, scene=None):
        pos = self.position(size)
        start = _point(a,size) if a.get('x') is not None else pos or _center(size)
        points = [start]
        if a['action'] == 'drag':
            points += [norm_to_px(x,y,size) for x,y in a.get('points') or [(a['x2'],a['y2'])]]
        token = window_pointer.bind(*start,kind=a['action'])
        if scene is not None and not window_pointer.belongs_to_scene(token,scene):
            raise RuntimeError('该位置不属于看屏时的原窗口，请重新定位。')
        reuse = require_previous or (a.get('x') is None and self._last is not None)
        if reuse and (pos != start or not self._last or not self._last[2]):
            raise RuntimeError('未能确认上次定位的控件，请重新定位助手指针。')
        if a.get('_canvas_hwnd') and token.root != a['_canvas_hwnd']:
            raise RuntimeError('画布已经变化，请重新定位。')
        identities = {}
        method = None
        for point in dict.fromkeys((start, points[-1])):
            if host_window.bound() and not window_pointer.matches(token, *point):
                raise RuntimeError('定位期间窗口或落点已改变。')
            info,rid = _inspect(*point)
            identities[point] = _fingerprint(info,rid,token)
            if point == start:
                if reuse and self._last[2] != _pin(token,identities[point]):
                    raise RuntimeError('上次定位的窗口或控件已变化，请重新定位助手指针。')
                method = _method(a,info)
            if a['action'] != 'scroll':
                safety_gate.annotate_uia_target(a,info,endpoint=point != start)
                if a['action'] == 'drag' and points[-1] == start:
                    safety_gate.annotate_uia_target(a,info,endpoint=True)
        if not window_pointer.matches(token,*start):
            raise RuntimeError('定位期间窗口已改变，请重新定位。')
        return Binding(token,points,identities,method)

    def perform(self, a, size, binding, stop):
        # Latch pre-dispatch cancellation. A hook can request stop while a
        # blocking Win32/UIA check is in progress, including on an error path.
        if stop():
            return _cancelled()
        current_size = screen_size()
        if stop():
            return _cancelled()
        if size != current_size:
            raise RuntimeError('屏幕尺寸已改变，请重新定位。')
        if a['action'] == 'move':
            return self.move(a,size,stop)
        if not binding:
            raise RuntimeError('缺少已核对的窗口，未执行独立指针操作。')
        token, points = binding.token, binding.points
        for point,original in binding.identities.items():
            if stop():
                return _cancelled()
            try:
                matches = window_pointer.matches(token,*point)
                if stop():
                    return _cancelled()
                same = matches and _fingerprint(*_inspect(*point),token) == original
            except Exception:
                if stop():
                    return _cancelled()
                raise
            if stop():
                return _cancelled()
            if not same:
                raise RuntimeError('助手指针的落点已经变化，请重新定位。')
        if stop():
            return _cancelled()

        def draw(x,y):
            if not stop():
                self._show((x,y), a['action'])

        try:
            draw(*points[0])
        except Exception:
            if stop():
                return _cancelled()
            raise
        if stop():
            return _cancelled()
        if binding.method:
            result = _invoke(binding,stop)
        else:
            result = window_pointer.dispatch(token,a,points,stop,draw)
        if result.get('ok') and not stop():
            # Never adopt whatever appeared AFTER a click or navigation.
            # Drag endpoints share the original window but have their own pixel.
            last_token = replace(token,start=points[-1]) if points[-1]!=points[0] else token
            self._last = points[-1],size,_pin(last_token,binding.identities[points[-1]])
        else:
            self.clear()
        return result
