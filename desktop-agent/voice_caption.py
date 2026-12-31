"""One click-through caption for the small Windows voice companion."""
from __future__ import annotations

import ctypes as C
import sys
import math
import os
import time
from ctypes import wintypes as W
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

import mini_edge as _edge


@lru_cache(maxsize=12)
def _font(size, bold=False):
    if sys.platform == 'darwin':
        for cand in ('/System/Library/Fonts/PingFang.ttc', '/System/Library/Fonts/STHeiti Medium.ttc', '/System/Library/Fonts/Helvetica.ttc'):
            if os.path.exists(cand):
                try:
                    return ImageFont.truetype(cand, size)
                except Exception:
                    pass
        return ImageFont.load_default()
    fonts = os.path.join(os.environ.get('WINDIR', r'C:\Windows'), 'Fonts')
    return ImageFont.truetype(os.path.join(fonts, 'msyhbd.ttc' if bold else 'msyh.ttc'), size)


def _lines(text, font, width):
    """Measure glyph advances, not character counts. Bound work to three lines."""
    result = []
    while text:
        # Avoid measuring hundreds of invisible characters on the UI thread.
        lo, hi = 0, min(32, len(text))
        while hi < len(text) and font.getlength(text[:hi]) <= width:
            lo, hi = hi, min(len(text), hi * 2)
        while lo < hi:
            n = (lo + hi + 1) // 2
            if font.getlength(text[:n]) <= width:
                lo = n
            else:
                hi = n - 1
        if lo == len(text):
            result.append(text)
            break
        if len(result) == 2 or not lo:
            while lo and font.getlength(text[:lo].rstrip() + '…') > width:
                lo -= 1
            result.append(text[:lo].rstrip() + '…')
            break
        # Keep short Latin words together and avoid orphaned Chinese punctuation.
        if text[lo-1:lo+1].isascii() and text[lo-1:lo+1].isalnum():
            space = text.rfind(' ', lo // 2, lo)
            if space > 0:
                lo = space
        if lo > 1 and (text[lo] in '，。！？、；：）】》”’' or text[lo-1] in '（【《“‘'):
            lo -= 1
        result.append(text[:lo].rstrip())
        text = text[lo:].lstrip()
    return result


def render_caption(kind, text, *, scale=1.0, max_width=420, font_size=16) -> Image.Image:
    """Render straight-alpha RGBA. max_width is in physical pixels, not DIPs."""
    text = ' '.join(str(text or '').replace('\0', ' ').split())[:1024]
    if not text:
        return Image.new('RGBA', (1, 1))
    max_width = max(1, int(max_width))
    scale = min(float(scale), max(32, max_width) / 100)

    def px(value):
        return max(1, round(value * scale))

    user = kind == 'user'
    label = '你' if user else '助手'
    accent = '#b1ccff' if user else '#d2c6ff'
    chip = '#25395e' if user else '#353259'
    # Use the reader's logical pixels for the body only. Keep the marker and
    # width compact, and scale glyphs and line spacing together at native DPI.
    size = font_size if type(font_size) is int and 12 <= font_size <= 24 else 16
    font, small = _font(px(size)), _font(px(13), True)
    line_height = px(round(size * 1.44))
    badge = math.ceil(small.getlength(label)) + px(16)
    start = px(11) + badge + px(10)
    lines = _lines(text, font, max_width - start - px(14))
    # Keep the floating card small and click-through; the original full answer
    # stays in the reader. Show a way to reach it, not just a trailing ellipsis.
    if not user and len(lines) == 3 and lines[-1].endswith('…'):
        usable = max_width - start - px(14)
        for hint in ('…  说「展开全文」', '… 展开全文', '展开全文'):
            if font.getlength(hint) > usable:
                continue
            tail = lines[-1][:-1].rstrip()
            while tail and font.getlength(tail + hint) > usable:
                tail = tail[:-1].rstrip()
            lines[-1] = tail + hint
            break
    width = start + math.ceil(max(map(font.getlength, lines))) + px(14)
    height = px(size + 28) + (len(lines) - 1) * line_height

    # Supersample the rounded rim and tinted speaker marker only. Draw the
    # text at device resolution afterwards to retain YaHei's glyph hinting.
    k = 3
    card = Image.new('RGBA', (width * k, height * k))
    draw = ImageDraw.Draw(card)
    draw.rounded_rectangle((0, 0, card.width - 1, card.height - 1), radius=px(16)*k,
                           fill=(22, 27, 49, 248), outline=(70, 80, 123, 245), width=px(1)*k)
    x, y = px(11), px((size + 28) / 2)
    draw.rounded_rectangle((x*k, (y-px(12))*k, (x+badge)*k-1, (y+px(12))*k-1),
                           radius=px(8)*k, fill=chip)
    card = card.resize((width, height), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(card)
    draw.text((x + badge // 2, y - round(.6 * scale)), label, font=small, fill=accent, anchor='mm')
    for i, line in enumerate(lines):
        draw.text((start, y + i * line_height - round(.8 * scale)), line, font=font,
                  fill='#f5f9ff', anchor='lm')
    if width > max_width:  # narrower than even one glyph and its speaker mark
        card = card.resize((max_width, max(1, round(height * max_width / width))), Image.Resampling.LANCZOS)
    return card


def _place(anchor, work, cursor, size, position, scale, previous=None):
    """Screen-pixel LTRB rectangles, including work areas left of the primary."""
    left, top, right, bottom = work
    ax, ay, ar, ab = anchor
    w, h = size
    gap = round(12 * scale)
    x = max(left + gap, min(right - gap - w, (ax + ar - w) // 2))
    middle = (left + right - w) // 2
    low = bottom - gap - h
    candidates = []
    if position == 'bottom':
        candidates.extend([(middle, low), (middle, low - h - 3 * gap), (middle, ay - gap - h)])
    candidates.extend([(x, ay - gap - h), (x, ab + gap), (middle, low)])
    for x, y in candidates:
        if x < left + gap or x + w > right - gap or y < top + gap or y > low:
            continue
        if x < ar + gap and x + w > ax - gap and y < ab + gap and y + h > ay - gap:
            continue
        # A slightly wider re-entry margin avoids flicker at the threshold.
        margin = round((22 if previous == (x, y) else 34) * scale)
        if x - margin <= cursor[0] < x + w + margin and y - margin <= cursor[1] < y + h + margin:
            continue
        return x, y
    return None  # don't cover the pointer just to keep a question on screen


class _MonitorInfo(C.Structure):
    _fields_ = [('size', W.DWORD), ('monitor', W.RECT), ('work', W.RECT), ('flags', W.DWORD)]


if sys.platform == 'win32':
    _u = C.WinDLL('user32', use_last_error=True)  # no ctypes.windll prototype changes
    _monitor = _edge._bind(_u, 'MonitorFromWindow', W.HMONITOR, W.HWND, W.DWORD)
    _info = _edge._bind(_u, 'GetMonitorInfoW', W.BOOL, W.HMONITOR, C.POINTER(_MonitorInfo))
    _cursor = _edge._bind(_u, 'GetCursorPos', W.BOOL, C.POINTER(W.POINT))
    _dpi = _edge._bind(_u, 'GetDpiForWindow', W.UINT, W.HWND)
else:
    _u = None
    _monitor = None
    _info = None
    _cursor = None
    _dpi = None


def _scene(owner):
    if not _edge._visible(owner) or _edge._iconic(owner):
        return None
    rc, point = W.RECT(), W.POINT()
    info = _MonitorInfo(C.sizeof(_MonitorInfo))
    monitor = _monitor(owner, 2)  # MONITOR_DEFAULTTONEAREST
    if not (monitor and _info(monitor, info) and _edge._rect(owner, rc) and _cursor(point)):
        return None
    area = info.work
    return ((rc.left, rc.top, rc.right, rc.bottom), (area.left, area.top, area.right, area.bottom),
            (point.x, point.y), (_dpi(owner) or 96) / 96)


def _new_timer(handler):
    from System.Windows.Forms import Timer
    timer = Timer()
    timer.Interval = 60
    timer.Tick += handler
    return timer


class VoiceCaption:
    """One owned, non-activating STATIC popup. Only its UI thread touches it."""

    def __init__(self, form, log):
        self.form, self.log = form, log
        self.hwnd = self._owner = 0
        self._closed = self._moving = False
        self._request = self._timer = self._at = None
        self._text = ''
        self._tick = lambda *_: self.follow()

    def _on_ui(self, fn):
        def run():
            try:
                if not _edge._owner(self.form):
                    self.hwnd = 0  # Win32 already destroyed the owned popup
                    self._clear()
                else:
                    fn()
            except Exception as exc:
                try:
                    self._clear(destroy=True)
                except Exception:
                    pass
                if not self._closed:
                    self.log(f'Voice caption unavailable ({type(exc).__name__})')

        # No locks or synchronous owner Move/Resize callbacks: a worker may
        # already hold its geometry lock when it calls us after SetWindowPos.
        try:
            _edge._on_ui(self.form, run)
        except Exception as exc:
            if not self._closed:
                self.log(f'Voice caption dispatch failed ({type(exc).__name__})')

    def show(self, kind, text, *, persistent=False, ttl_ms=5200, position='above', font_size=16):
        if self._closed:
            return
        text = str(text or '').strip()
        if not text:
            self.hide()
            return
        # A hide/close or a newer show can overtake a queued Form.Invoke.
        request = self._request = object()

        def apply():
            if request is not self._request or self._closed:
                return
            self._kind, self._text, self._position = kind, text[:1024], position
            self._font_size = font_size
            self._expires = None if persistent else time.monotonic() + max(0, int(ttl_ms)) / 1000
            self._layout = None
            if self._timer is None:
                if isinstance(self.form, _edge.NativeLayers):
                    self._timer = self.form.watch(self._tick)
                else:
                    self._timer = _new_timer(self._tick)
                    self._timer.Start()
            self._refresh()

        self._on_ui(apply)

    def follow(self):
        if self._text and not self._closed and not self._moving:
            self._on_ui(self._refresh)

    def _refresh(self):
        if not self._text or self._moving or self._request is None:
            return
        if self._expires is not None and time.monotonic() >= self._expires:
            self._clear()
            return
        self._moving = True
        try:
            owner = _edge._owner(self.form)
            if not owner:
                return
            if owner != self._owner:
                # Recreating the form's handle also destroys its owned HWNDs.
                self._owner, self.hwnd, self._at, self._layout = owner, 0, None, None
            scene = _scene(owner)
            if not scene:
                self._withdraw()
                return
            anchor, work, cursor, scale = scene
            limit = min(round(420 * scale), work[2] - work[0] - 2 * round(12 * scale))
            if limit < round(100 * scale):
                self._withdraw()
                return
            if self._layout != (limit, scale, self._font_size):
                image = render_caption(self._kind, self._text, scale=scale, max_width=limit,
                                       font_size=self._font_size)
                self._size = image.size
                self._pixels = image.convert('RGBa').tobytes('raw', 'BGRa')
                self._layout = limit, scale, self._font_size
            at = _place(anchor, work, cursor, self._size, self._position, scale, self._at)
            if at is None:
                self._withdraw()
                return
            if self._request is None or self._closed:
                return  # cancelled while Pillow was rasterizing
            width, height = self._size
            if not self.hwnd:
                self.hwnd = _edge._check(_edge._create(_edge.MiniEdge.STYLE, 'STATIC', '', 0x80000000,
                                                       *at, width, height, owner, None, None, None))
            if self._pixels is not None:
                _edge._upload(self.hwnd, *at, width, self._pixels, height=height)
                self._pixels = None
            if at != self._at:
                # NOSIZE | NOZORDER | NOACTIVATE | SHOWWINDOW
                _edge._check(_edge._position(self.hwnd, None, *at, 0, 0, 0x55))
                self._at = at
        finally:
            self._moving = False

    def _withdraw(self):
        if self.hwnd and self._at is not None:
            # NOSIZE | NOMOVE | NOZORDER | NOACTIVATE | HIDEWINDOW
            _edge._check(_edge._position(self.hwnd, None, 0, 0, 0, 0, 0x97))
        self._at = None

    def _clear(self, destroy=False):
        self._text = ''
        self._layout = self._pixels = None
        if self._timer is not None:
            timer, self._timer = self._timer, None
            _edge._stop_timer(self.form, timer, self._tick)
        if destroy and self.hwnd:
            _edge._destroy(self.hwnd)
            self.hwnd = 0
        self._withdraw()

    def hide(self):
        if self._closed:
            return
        pending, self._request = self._request, None
        if pending is not None or self._text:
            self._on_ui(lambda: self._clear() if self._request is None else None)

    def close(self):
        if not self._closed:
            self._closed = True
            self._request = None
            self._on_ui(lambda: self._clear(destroy=True))
