"""One direct user command for the literal 进入微信 button, never sign-in automation.

No account lookup, keystrokes, model, screen-wide image, retry, or phone
authorization. Pin the dialog for this turn, then inspect the button locally;
checking for the main chat view is a separate, read-only operation.
"""
from __future__ import annotations

import ntpath
import re
import time
import unicodedata

import safety_gate
import app_launch
import host_window
import window_pointer as wp
import wechat_session as wx
import wechat_surface


_COMMAND = re.compile(
    r'(?:现在|先|请你?|帮我|麻烦你?|你|给我|直接){0,6}'
    r'(?:(?:点击|单击|点一下|点)(?:一下)?(?:绿色的?)?)?'
    r'(?:进入微信|「进入微信」|“进入微信”)(?:的?按钮)?(?:吧|啊|谢谢)?[。！!]?'
)


def requested(text):
    return (isinstance(text, str) and len(text) <= 64 and text.isprintable()
            and _COMMAND.fullmatch(re.sub(r'[ ,，]', '', text)) is not None)


CLARIFY = '未点击登录按钮。请先打开微信，看到登录小窗后单独说“点击进入微信”。'
RECOVER = '切回微信并检测按钮'


def recovery_requested(text):
    """This requests an existing window and a probe, never an entry click."""
    return (isinstance(text,str) and len(text)<=56 and text.isprintable() and bool(re.fullmatch(
        r'(?:请你?|帮我|现在|你){0,4}(?:切回|激活|切换到)微信(?:登录小窗|窗口)?(?:并|然后|再)'
        r'(?:检查|检测)(?:一下)?(?:微信|登录|进入微信)?按钮[。!！]?',re.sub(r'[ ,，]','',text))))


def probe_requested(text):
    return (isinstance(text,str) and len(text)<=48 and text.isprintable() and
            bool(re.fullmatch(r'(?:请你?|帮我|现在|你){0,4}(?:检测|检查|识别)(?:一下)?'
                              r'(?:微信(?:登录|入口)?按钮|进入微信(?:的)?按钮)(?:吧)?[。!！]?',
                              re.sub(r'[ ,，]','',text))))


def mentions_entry(text):
    """A deny-only match, deliberately broader than the authorization grammar."""
    if not isinstance(text, str):
        return False
    s = ''.join(c for c in unicodedata.normalize('NFKC', text)
                if not c.isspace() and unicodedata.category(c) != 'Cf')
    # Explicit dictation is data, not a command. Entering a named group is a
    # separate operation, not an authorization to act on a login dialog.
    if re.match(r'^(?:现在|请你?|帮我|你|给我)*(?:输入|键入|打字|写下|粘贴)',s):
        return False
    if re.search(r'(?:切回|切换到|激活)微信.*(?:检测|检查).*按钮',s):
        return True
    if re.search(r'(?:检查|检测|识别).*微信(?:登录|入口)?按钮',s):
        return True
    if re.search(r'登[录陆]微信|微信登[录陆]',s):
        return True
    if '进入微信' not in s:
        return False
    if re.search(r'进入微信(?:的|左侧|左边|群|里|内|会话|聊天|中|[「“‘『])',s):
        import wechat_command
        if wechat_command.parse_active_session(text):
            return False
    return True


def protected_scene(scene):
    """A generic planner may not act on a compact WeChat client without a label."""
    if not scene or scene[4] not in ('weixin.exe', 'wechat.exe'):
        return False
    _, _, w, h, dpi = scene[6][:5]
    return not dpi or w*96 < dpi*600 or h*96 < dpi*360


def enabled(cfg):
    safety = cfg.get('safety') or {}
    allowed = safety.get('allowed_actions')
    return (safety_gate.direct(cfg) and not safety.get('block_pointer')
            and safety.get('allow_wechat_entry', True) is True
            and (allowed is None or {'screenshot', 'click'} <= set(allowed)))


_WHY = {
    'E_WECHAT_ENTRY_BEHIND':'助手下方不是可核验的微信登录小窗。请说“切回微信并检测按钮”。',
    'E_WECHAT_FOREGROUND':'微信登录小窗不在前台或已最小化。请显示小窗，或说“切回微信并检测按钮”。',
    'E_WECHAT_APP':'无法核实微信安装位置，未读取窗口。请确认使用的是受支持的桌面版微信。',
    'E_WECHAT_MAIN':'当前是微信弹窗或不支持的窗口类型，请先切回微信登录小窗。',
    'E_WECHAT_DPI':'无法核对微信窗口的显示缩放，未读取画面。',
    'E_WECHAT_LAYOUT':'无法核对微信登录小窗的位置和大小，请先完整显示窗口。',
    'E_WECHAT_CHANGED':'核对时窗口或焦点已变化。请保持微信小窗在前台后重试。',
    'E_WECHAT_ENTRY_WINDOW':'当前微信窗口不是登录小窗。如果已经看到聊天列表，无需再进入。',
    'E_WECHAT_ENTRY_NONE':'没有找到已经显示的微信登录小窗。请先打开或还原微信，看到绿色按钮后再试。',
    'E_WECHAT_ENTRY_MULTIPLE':'有多个可能的微信登录小窗，未切换。请只保留目标小窗可见。',
    'E_WECHAT_ENTRY_ACTIVATE':'没有切到原微信小窗，请手动切到微信后说“检测微信按钮”。',
}


def _reason(exc):
    # Never pass a system error, process path, title or provider string to the UI.
    if isinstance(exc,wp._Problem):
        return {'FOCUS':'前台焦点不稳定，请松开鼠标并关闭菜单后再检测。',
                'CHANGED':_WHY['E_WECHAT_CHANGED'], 'ASSISTANT':_WHY['E_WECHAT_ENTRY_BEHIND'],
                'ACCESS':'没有权限核实微信窗口，未读取或点击。',
                'HIDDEN':'微信登录小窗不可见，请先还原窗口。',
                'OWNED':'助手与微信之间有弹窗，请先处理弹窗。',
                'DISABLED':'微信窗口被禁用，请先处理阻止操作的对话框。',
                'HUNG':'微信暂时没有响应，请稍后再试。'}.get(exc.reason.name,'未能安全核实微信窗口身份。')
    return _WHY.get(getattr(exc,'code',''),'无法核实微信登录小窗，未点击。请先让微信小窗完整显示。')


def bind():
    try:
        return wx._trusted(entry=True), ''
    except Exception as exc:
        return None, _reason(exc)


def _bring_entry(stop):
    """Explicit recovery only. No launch, restore, tray command, input or background pixels."""
    win = app_launch._Windows()
    initial = win.foreground()
    if not initial:
        raise wx._Fail('FOREGROUND','')
    paths = {ntpath.normcase(p) for p in app_launch._installations(win,'wechat')}
    if not paths:
        raise wx._Fail('APP','')

    def check():
        if stop():
            raise InterruptedError
        if win.foreground()!=initial:
            raise wx._Fail('CHANGED','')

    def unique():
        check()
        found = None
        handles = win.handles()
        if len(handles)>4096:
            raise wx._Fail('ENTRY_MULTIPLE','')
        for hwnd in dict.fromkeys(handles):
            check()
            row = win.window(hwnd)
            if not row or host_window.is_self(row.pid, hwnd) or row.minimized or row.image not in paths:
                continue
            try:
                candidate = wx._validated_window(win,hwnd,row,entry=True,installs=paths)
            except wx._Fail as exc:
                if exc.code in ('E_WECHAT_MAIN','E_WECHAT_ENTRY_WINDOW'):
                    continue
                raise
            if found is not None:
                raise wx._Fail('ENTRY_MULTIPLE','')
            found = candidate
        check()
        if not found:
            raise wx._Fail('ENTRY_NONE','')
        return found

    target = unique()
    if target!=unique():
        raise wx._Fail('CHANGED','')
    check()
    if initial!=target.hwnd:
        u,_,d = wp._native()
        focus = wp.entry_focus(u,d,initial)
        if focus[0]!=initial:
            raise wx._Fail('CHANGED','')
        row = win.window(target.hwnd)
        if (not row or row.minimized or wx._validated_window(win,target.hwnd,row,target,entry=True)!=target
                or wp.entry_focus(u,d,initial)!=focus):
            raise wx._Fail('CHANGED','')
        check()
        win.activate(target.hwnd)
        for _ in range(16):
            if stop():
                raise InterruptedError
            fg = win.foreground()
            if fg==target.hwnd:
                break
            if fg!=initial:
                raise wx._Fail('CHANGED','')
            time.sleep(.035)
    if stop():
        raise InterruptedError
    if win.foreground()!=target.hwnd:
        raise wx._Fail('ENTRY_ACTIVATE','')
    if wx._trusted(target,entry=True)!=target or win.foreground()!=target.hwnd:
        raise wx._Fail('CHANGED','')
    return target


def _groups(indices):
    import numpy as np
    return np.split(indices, np.flatnonzero(np.diff(indices) > 1) + 1) if len(indices) else ()


# Numeric failure stages only; never return a position, colour, OCR string or image.
_BIND, _CAPTURE, _BUTTON, _LABEL, _RECHECK, _CLICK, _MAIN = range(1, 8)


def _button(image, unit, diag=None):
    """Find one complete green control. Never rank competing or clipped controls."""
    import numpy as np
    if diag is None:
        diag = {}
    diag.update(stage=_BUTTON, candidates=0, blank=0)
    rgb = image.convert('RGB')
    if max(high-low for low, high in rgb.getextrema()) <= 6:
        # GetDC(hwnd) can succeed but return a flat Qt surface. Never substitute
        # a desktop/screen DC, a different window, or an unverified UIA point.
        diag['blank'] = 1
        raise wx._Fail('ENTRY_BLANK', '微信小窗返回空白或近乎纯色画面，无法核对按钮，未点击。请手动操作。')
    pixels = np.asarray(rgb, dtype=np.int16)
    r, g, b = pixels.transpose(2, 0, 1)
    # Blending green with a neutral surface reduces chroma, not its hue.
    # Retain both a chroma floor and a bounded hue, not just g == max(rgb).
    gr, gb = g-r, g-b
    green = (g >= 105) & (gr >= 18) & (gb >= 9) & (4*gb >= gr) & (4*gr >= 3*gb)
    hits = []
    bands = 0
    for rows in _groups(np.flatnonzero(green.sum(axis=1) >= round(36 * unit))):
        y, bottom = int(rows[0]), int(rows[-1]) + 1
        if len(rows) < round(22*unit) and y and bottom < image.height:
            continue
        bands += 1
        # Separate side-by-side controls instead of joining their outer bounds.
        # A pill's extreme columns can be much shorter than its central columns.
        cols = np.flatnonzero(green[y:bottom].mean(axis=0) >= .12)
        for group in _groups(cols):
            x, right = int(group[0]), int(group[-1]) + 1
            if len(group) >= round(90*unit) and green[y:bottom, x:right].mean() >= .69:
                hits.append((x, y, right, bottom))
    diag['candidates'] = len(hits)
    if not hits and diag.get('render'):
        # Aggregate status only. Never retain a location, pixel, text or image.
        diag['band'] = 2 if bands else int(bool(green.any()))
        if not bands:
            raise wx._Fail('ENTRY_BUTTON','已读取微信小窗，但下半区没有完整的绿色按钮。请确认小窗显示的是“进入微信”，不是二维码或手机确认。未点击。')
    if len(hits) != 1:
        raise wx._Fail('ENTRY_BUTTON', '没有找到唯一完整的绿色“进入微信”按钮。请移开遮挡或手动操作。')
    x, y, right, bottom = hits[0]
    w, h = right-x, bottom-y
    if (min(x, y, image.width-right, image.height-bottom) < 1 or
            not round(22*unit) <= h <= round(68*unit) or w > round(350*unit) or w < 2.4*h or
            abs(x+right-image.width) > 2*min(32*unit, image.width*.10)):
        raise wx._Fail('ENTRY_BUTTON', '绿色按钮的边界、大小或位置无法核实，未点击。请保持小窗完整可见。')
    return hits[0]


def _button_image(target, check, diag, *, initial=False):
    _, _, w, h = target.rect
    top = h // 2
    check()
    diag.update(stage=_CAPTURE, candidates=0, blank=0)
    # A Qt compositor can present a visible window while GetDC is uniformly
    # black. Switch only at initial acquisition. Never change source on hover,
    # an uncertain label, occlusion, an error, or an ambiguous button.
    if diag.get('render'):
        region = wechat_surface.read(target,check)
    else:
        region = wx._crop(target, (0, top, w, h))
    check()
    if region.size != (w, h-top):
        raise wx._Fail('ENTRY_CHANGED', '无法核实登录窗口范围，没有点击。')
    if initial and max(high-low for low,high in region.convert('RGB').getextrema())<=6:
        diag.update(render=1,blank=1)
        region = wechat_surface.read(target,check)
        check()
        if region.size != (w,h-top):
            raise wx._Fail('ENTRY_CHANGED','微信小窗的重新绘制范围不一致，没有点击。')
    box = _button(region, target.dpi / 96, diag)
    x, y, right, bottom = box
    return (x, top+y, right, top+bottom), region.crop(box).convert('RGB')


def _lettering(tile):
    """Contrast against the local fill handles light, dark and tinted lettering."""
    from PIL import Image
    import numpy as np
    pixels = np.asarray(tile, dtype=np.int16)
    fill = np.median(pixels, axis=(0, 1)).astype(np.int16)
    delta = np.abs(pixels-fill).max(axis=2)
    background = delta <= 8
    if background.mean() < .69:
        raise wx._Fail('ENTRY_BUTTON', '绿色按钮底色不完整，未点击。')
    # Exclude rounded corners and antialiased edges. Ink must be enclosed by
    # the same fill in all four directions; never OCR the surrounding dialog.
    enclosed = (np.logical_or.accumulate(background, axis=1) &
                np.logical_or.accumulate(background[:, ::-1], axis=1)[:, ::-1] &
                np.logical_or.accumulate(background, axis=0) &
                np.logical_or.accumulate(background[::-1], axis=0)[::-1])
    delta[~enclosed | background] = 0
    contrast = int(np.percentile(delta, 99.5))
    if contrast < 18:
        raise wx._Fail('ENTRY_LABEL', '按钮文字不清晰，未点击。扫码和手机确认请由你完成。')
    gray = 255 - np.minimum(delta.astype(np.int32)*255 // contrast, 255)
    return Image.fromarray(gray.astype('uint8'))


def _button_hit(target, box, diag):
    """Pin the actual center and veto covered parts of the button interior."""
    l, t, r, b = box
    ox, oy = target.rect[:2]
    point = ox+(l+r)//2, oy+(t+b)//2
    def verify(x,y,part):
        try:
            return wx._physical_hit(target,x,y,entry_diag=diag)
        except wx._Fail:
            diag['part']=part
            raise
        except Exception:
            diag.update(part=part,hit=9)
            raise wx._Fail('ENTRY_UNAVAILABLE','系统未能核对微信按钮的落点，未点击。') from None

    hit = verify(*point,1)
    inset = (b-t)//4
    for x in (l+inset, r-1-inset):
        for y in (t+inset, b-1-inset):
            if verify(ox+x,oy+y,2) != hit:
                raise wx._Fail('ENTRY_CHANGED', '按钮未完整显示在原微信小窗内，未点击。')
    return point, hit


def _locate(target, stop, check, diag):
    box, tile = _button_image(target, check, diag, initial=True)
    point, hit = _button_hit(target, box, diag)
    unit = target.dpi / 96
    diag['stage'] = _LABEL
    glyphs = _lettering(tile)
    check()
    rows = wx._scan(glyphs, stop)
    if (len(rows) != 1 or wx._norm(rows[0][0]) != '进入微信' or
            not (0 < rows[0][1] < rows[0][3] < tile.width and 0 < rows[0][2] < rows[0][4] < tile.height)
            or abs(rows[0][1] + rows[0][3] - tile.width) > 16 * unit
            or abs(rows[0][2] + rows[0][4] - tile.height) > 12 * unit):
        raise wx._Fail('ENTRY_LABEL', '未能核对按钮文字“进入微信”，没有点击。扫码和手机确认请由你完成。')
    return point, hit, box, tile.tobytes()


def _main_ready(original, stop):
    import wechat_probe
    # The login dialog can disappear while the main window materializes.
    # Only observe; never activate or send a second click. WeChat 4.x can
    # take ~20s to build the main chat window on a cold enter; poll up to 30s.
    win = app_launch._Windows()
    try:
        installs = {ntpath.normcase(p) for p in app_launch._installations(win, 'wechat')}
    except Exception:
        return False
    try:
        deadline = time.monotonic() + 30
        if not isinstance(deadline, (int, float)):
            deadline = None
    except Exception:
        deadline = None
    for _ in range(200):
        if deadline is not None and time.monotonic() >= deadline:
            break
        if stop():
            return False
        main, _ = wx.bind_target()
        if main is not None:
            if (main.pid, main.created, main.path) != (original.pid, original.created, original.path):
                return False
            check = wechat_probe.probe(main, stop)
            if check.get('code') in ('WX_UIA', 'WX_LAYOUT') and check.get('ok') and not stop():
                return True
            # The main window may be foreground while still rendering; keep
            # polling instead of treating the first incomplete probe as final.
            time.sleep(.15)
            continue
        # The new main window can open without taking foreground. Verify it
        # read-only: same process birth/path, validated main geometry/class,
        # and a rendered two-pane chat layout. Never click or activate.
        try:
            for hwnd in dict.fromkeys(win.handles()):
                if stop():
                    return False
                row = win.window(hwnd)
                if (not row or row.pid != original.pid or row.minimized
                        or host_window.is_self(row.pid, hwnd) or row.image not in installs):
                    continue
                try:
                    cand = wx._validated_window(win, hwnd, row, None, entry=False, installs=installs)
                except Exception:
                    continue
                if (cand.pid, cand.created, cand.path) != (original.pid, original.created, original.path):
                    continue
                try:
                    wx._CONTEXT.layout_new = False
                    wx._layout(cand, physical=True)
                except Exception:
                    continue
                return True
        except Exception:
            pass
        time.sleep(.15)
    return False


def _inspect(target, stop, click=None):
    probe = click is None
    result = dict(ok=False, verified=False, attempted=False, method='wechat_entry')
    diag = dict(stage=_BIND, width=0, height=0, dpi=0, candidates=0, blank=0)

    def check():
        if stop():
            raise InterruptedError
        if wx._trusted(target, entry=True) != target:
            raise wx._Fail('CHANGED', '登录窗口已变化，未继续操作。')

    try:
        if not isinstance(target, wx.Target) or (not probe and not callable(click)):
            raise wx._Fail('ENTRY_WINDOW', '未锁定微信登录小窗，没有点击。')
        diag.update(width=target.rect[2], height=target.rect[3], dpi=target.dpi)
        point, hit, box, pixels = _locate(target, stop, check, diag)
        diag['stage'] = _RECHECK

        def unchanged():
            if pixels is None:
                return False
            # Re-evaluate uniqueness even if a second button appeared away
            # from the original point. Never repeat OCR or guess a new point.
            current, tile = _button_image(target, check, diag)
            diag['stage'] = _RECHECK
            if current != box or not wx._same_strip(pixels, tile):
                return False
            if _button_hit(target, current, diag) != (point, hit):
                return False
            check()
            diag['stage'] = _CLICK
            return not stop()

        if not unchanged():
            raise wx._Fail('ENTRY_CHANGED', '按钮已变化，未点击。请保持登录小窗无遮挡。')
        if probe:
            pixels = None
            result.update(ok=True,verified=True,detail='已核对唯一可见的“进入微信”按钮。仅检测，未点击。',
                          entry_diag=diag)
            return result
        result['attempted'] = True
        try:
            if click(*point, unchanged) is not True:
                raise wx._Fail('ENTRY_UNVERIFIED', '按钮位置、遮挡或鼠标状态发生变化，未能核对点击，不会重试。')
        finally:
            pixels = None  # A retained guard may never re-acquire the dialog.
        diag['stage'] = _MAIN
        if _main_ready(target, stop):
            result.update(ok=True, verified=True, detail='已核对微信主窗口和会话列表。')
        else:
            result.update(error_code='E_WECHAT_ENTRY_PENDING',
                          detail='已单击“进入微信”，还没核实聊天界面。请检查手机确认或登录进度，我不会再点。')
    except InterruptedError:
        result.update(cancelled=True, error_code='E_CANCELLED', detail='已停止，不会重复点击。')
    except wx._Fail as exc:
        result.update(error_code=exc.code, detail=str(exc))
    except Exception:
        result.update(error_code='E_WECHAT_ENTRY_UNAVAILABLE', detail='无法安全核对微信登录窗口，未继续操作。')
    if not result['ok']:
        result['entry_diag'] = diag
    return result


def run(target,stop,click):
    if not callable(click):
        return dict(ok=False,verified=False,attempted=False,method='wechat_entry',
                    error_code='E_WECHAT_ENTRY_DISABLED',detail='未获得本次单击条件，没有点击。')
    return _inspect(target,stop,click)


def diagnose(cfg,stop,*,bring=False):
    """Locate and recheck the button without ever receiving a click capability."""
    def permitted():
        safety = cfg.get('safety') or {}
        allowed = safety.get('allowed_actions') or []
        if bring:
            from actions import OPEN_APPS
            apps = set(safety.get('allowed_open_apps') or [])
            if ('open' not in allowed or safety.get('allow_app_launch',True) is not True
                    or ('wechat' not in apps and not set(OPEN_APPS).issubset(apps))):
                return False
        return safety.get('allow_wechat_entry',True) is True and 'screenshot' in allowed

    if not permitted():
        return dict(ok=False,code='WECHAT_ENTRY_DISABLED',detail='当前设置不允许此次窗口检测，没有取图或点击。')
    if stop():
        return dict(ok=False,code='WX_CANCELLED',detail='已停止检测。')
    if bring:
        try:
            target = _bring_entry(lambda: stop() or not permitted())
        except InterruptedError:
            return dict(ok=False,code='WX_CANCELLED',detail='已停止，未点击微信按钮。')
        except Exception as exc:
            return dict(ok=False,code='WECHAT_ENTRY_WINDOW',detail=_reason(exc),method='entry_recovery')
    else:
        target, reason = bind()
        if not target:
            return dict(ok=False,code='WECHAT_ENTRY_WINDOW',detail=reason)
    result = _inspect(target,lambda: stop() or not permitted())
    result['code'] = result.get('error_code','').removeprefix('E_')
    result['method'] = 'entry_recovery' if bring else 'entry_probe'
    result['switched_for_probe'] = bring
    if result.get('ok') and not enabled(cfg):
        result['detail'] += '当前未启用直接单击，请自行点击。'
    return result
