"""A visual-only, click-through pointer for the Windows voice companion."""
from __future__ import annotations

import ctypes as C
import sys
import time
from ctypes import wintypes as W
from functools import lru_cache

from PIL import Image, ImageDraw

import mini_edge as _edge


def _geometry(scale):
    return round(48 * scale), round(12 * scale)


def render_cursor(kind='move', scale=1.0) -> tuple[Image.Image, tuple[int, int]]:
    """Straight-alpha artwork and its exact pixel hotspot, without a window."""
    if kind not in ('move', 'click', 'drag', 'scroll') or not .5 <= scale <= 8:
        raise ValueError('Invalid assistant cursor style or scale')
    side, hot = _geometry(scale)
    k = 6
    image = Image.new('RGBA', (side * k, side * k))
    draw = ImageDraw.Draw(image)
    navy, white = '#141c3e', '#f7f9ff'
    sky, iris = '#9ec5ff', '#7067df'

    def px(d):
        return round(k * scale * d)

    def pt(x, y):
        # Centre the vector origin on the target pixel, not between pixels.
        c = (hot + .5) * k - .5
        return round(c + k * scale * x), round(c + k * scale * y)

    def disc(x, y, r, color):
        draw.ellipse((pt(x-r, y-r), pt(x+r, y+r)), fill=color)

    # Pull the arrow back from a press so the underlying target stays visible.
    dx, dy = .7, 1
    if kind in ('click', 'drag'):
        radius = 7.5 if kind == 'click' else 5.8
        for r, w, ink in [(radius+1.65, 3.3, navy), (radius+.85, 1.7, sky)]:
            draw.ellipse((pt(-r, -r), pt(r, r)), outline=ink, width=px(w))
        dx, dy = radius * .68 + 1.3, radius * .74 + 1.3
    elif kind == 'scroll':
        for sign in (-1, 1):
            path = [pt(-4, 3.5*sign), pt(0, 7.5*sign), pt(4, 3.5*sign)]
            for w, ink in [(3.8, navy), (1.8, sky)]:
                draw.line(path, fill=ink, width=px(w), joint='curve')
        dx, dy = 5, 6

    # Folded arrow with a double keyline for both light and dark backgrounds.
    points = [(dx, dy), (dx+18, dy+9), (dx+9.5, dy+11), (dx+5, dy+19)]
    path = [pt(x, y) for x, y in points]
    for w, ink in [(4, navy), (2, white)]:
        draw.line(path + path[:1], fill=ink, width=px(w), joint='curve')
        for x, y in points:
            disc(x, y, w/2, ink)
    draw.polygon(path, fill=sky)
    draw.polygon([path[0], path[2], path[3]], fill=iris)

    # A miniature waveform, not a text label; no system font dependency.
    bx, by = dx + 17.5, dy + 18.5
    disc(bx, by, 7.8, white)
    disc(bx, by, 6.8, navy)
    for i, h in enumerate((1.4, 3, 4.5, 2.4, 1.2)):
        x = bx + (i-2) * 2.35
        draw.rounded_rectangle((pt(x-.75, by-h), pt(x+.75, by+h)),
                               radius=px(.75), fill=white if i == 2 else sky)
    return image.resize((side, side), Image.Resampling.LANCZOS), (hot, hot)


@lru_cache(maxsize=32)
def _sprite(kind, dpi, flip_x, flip_y):
    """Cache immutable premultiplied bytes, never a GDI resource or caller image."""
    image, (hx, hy) = render_cursor(kind, dpi / 96)
    if flip_x:
        image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        hx = image.width - 1 - hx
    if flip_y:
        image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
        hy = image.height - 1 - hy
    return hx, hy, image.convert('RGBa').tobytes('raw', 'BGRa')


class _MonitorInfo(C.Structure):
    _fields_ = [('size', W.DWORD), ('monitor', W.RECT), ('work', W.RECT), ('flags', W.DWORD)]


if sys.platform == 'win32':
    _u = C.WinDLL('user32', use_last_error=True)
    _monitor = _edge._bind(_u, 'MonitorFromPoint', W.HMONITOR, W.POINT, W.DWORD)
    _info = _edge._bind(_u, 'GetMonitorInfoW', W.BOOL, W.HMONITOR, C.POINTER(_MonitorInfo))
    _dpi = _edge._bind(C.WinDLL('shcore'), 'GetDpiForMonitor', W.LONG, W.HMONITOR, C.c_int,
                      C.POINTER(W.UINT), C.POINTER(W.UINT))
else:
    _u = None
    _monitor = None
    _info = None
    _dpi = None


def _layout(x, y, kind):
    """Use the destination monitor, not the monitor containing the voice panel."""
    monitor = _monitor(W.POINT(x, y), 0)  # MONITOR_DEFAULTTONULL, including monitor gaps
    info = _MonitorInfo(C.sizeof(_MonitorInfo))
    if not monitor or not _info(monitor, info):
        return None
    dx, dy = W.UINT(), W.UINT()
    dpi = dx.value if _dpi(monitor, 0, dx, dy) == 0 and dx.value else 96
    side, hot = _geometry(dpi / 96)
    # Mirror near the bottom/right edges instead of shifting the hotspot.
    key = (kind, dpi, x + side - hot > info.monitor.right, y + side - hot > info.monitor.bottom)
    hx, hy, pixels = _sprite(*key)
    return key, x - hx, y - hy, side, pixels


class AssistantCursor:
    """One owned STATIC popup. All HWND and timer work runs on the form thread."""

    def __init__(self, form, log):
        self.form, self.log = form, log
        self.hwnd = self._owner = 0
        self._shape = self._timer = self._request = None
        self._closed = False
        self._tick = self._expire

    def _on_ui(self, fn):
        result = False

        def run():
            nonlocal result
            try:
                owner = _edge._owner(self.form)
                if owner != self._owner:
                    # Win32 destroys owned popups with their owner. Never touch
                    # an old handle which might already have been recycled.
                    self._owner, self.hwnd, self._shape = owner, 0, None
                    self._clear()
                if owner:
                    result = bool(fn())
            except Exception as exc:
                self._clear(destroy=True)
                self.log(f'Assistant cursor unavailable ({type(exc).__name__})')

        try:
            _edge._on_ui(self.form, run)
        except Exception as exc:
            self.log(f'Assistant cursor dispatch failed ({type(exc).__name__})')
        return result

    def show(self, x: int, y: int, *, kind='move', ttl_ms=2400) -> bool:
        """Show or refresh at a physical screen pixel; do not report queued work."""
        if self._closed:
            return False
        request = self._request = object()

        def apply():
            if self._closed or request is not self._request:
                return False
            if ttl_ms <= 0 or _edge._iconic(self._owner) or not _edge._visible(self._owner):
                self._clear()
                return False
            layout = _layout(x, y, kind)
            if not layout:
                self._clear()
                return False
            key, left, top, side, pixels = layout
            if self._closed or request is not self._request:
                return False
            if not self.hwnd:
                self.hwnd = _edge._check(_edge._create(
                    _edge.MiniEdge.STYLE, 'STATIC', '', 0x80000000, left, top, side, side,
                    self._owner, None, None, None))
            if key != self._shape:
                _edge._upload(self.hwnd, left, top, side, pixels)
                self._shape = key
            # NOSIZE | NOZORDER | NOACTIVATE | SHOWWINDOW | NOOWNERZORDER
            _edge._check(_edge._position(self.hwnd, None, left, top, 0, 0, 0x255))
            if not _edge._visible(self.hwnd):
                self._clear(destroy=True)
                return False
            self._expires = time.monotonic() + ttl_ms / 1000
            if self._timer is None:
                if isinstance(self.form, _edge.NativeLayers):
                    self._timer = self.form.watch(self._tick)
                else:
                    from System.Windows.Forms import Timer
                    self._timer = Timer()
                    self._timer.Interval = 50
                    self._timer.Tick += self._tick
                    self._timer.Start()
            return not self._closed and request is self._request

        return self._on_ui(apply)

    def _expire(self, *_):
        if self._timer is not None and (self._closed or time.monotonic() >= self._expires):
            self._on_ui(lambda: self._clear(destroy=self._closed))

    def _clear(self, destroy=False):
        if self._timer is not None:
            timer, self._timer = self._timer, None
            _edge._stop_timer(self.form, timer, self._tick)
        if self.hwnd and destroy:
            _edge._destroy(self.hwnd)
            self.hwnd, self._shape = 0, None
        elif self.hwnd:
            # NOSIZE | NOMOVE | NOZORDER | NOACTIVATE | HIDEWINDOW | NOOWNERZORDER
            _edge._check(_edge._position(self.hwnd, None, 0, 0, 0, 0, 0x297))

    def hide(self):
        if not self._closed and self._request is not None:
            self._request = None
            self._on_ui(lambda: self._clear() if self._request is None else None)

    def close(self):
        if not self._closed:
            self._closed, self._request = True, None
            self._on_ui(lambda: self._clear(destroy=True))
