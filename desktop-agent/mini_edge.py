"""Per-pixel edge of the circular WebView2 companion on Windows.

The opaque WebView keeps rendering and receiving input in the centre. Its
binary window region ends *under* the solid part of this thin, click-through
layer. Only the desktop compositor knows the background behind the outer edge.
"""
from __future__ import annotations

import ctypes as C
import sys
import math
import queue
import threading
from ctypes import wintypes as W
from functools import lru_cache

import host_window


@lru_cache(maxsize=8)
def edge_bgra(side: int) -> bytes:
    """Top-down, premultiplied BGRA. Sample boundary pixels, not the whole disc."""
    if not 36 <= side <= 256:
        raise ValueError('Unexpected companion size')
    data = bytearray(4 * side * side)
    radius = side / 2
    # Grid centred on the actual physical pixel. The small inset lets the
    # entire antialiased contour fit inside the original window bounds.
    offsets = [(i + .5) / 16 - .5 for i in range(16)]
    limit = (radius - .25) ** 2
    coverage = {}
    for y in range(side):
        dy = y + .5 - radius
        for x in range(side):
            dx = x + .5 - radius
            depth = radius - math.hypot(dx, dy)
            if depth <= -.5 or depth >= 2.75:
                continue
            if depth < 1:
                # Mirror one octant. Only coverage is symmetric, not the light.
                key = tuple(sorted((abs(dx), abs(dy))))
                if key not in coverage:
                    xs = [(dx + i)**2 for i in offsets]
                    ys = [limit - (dy + j)**2 for j in offsets]
                    hits = sum(a <= b for a in xs for b in ys)
                    coverage[key] = round(255 * hits / 256)
                alpha = coverage[key]
            else:
                # The innermost 1px fades onto the live WebView. All pixels
                # excluded by the inset GDI clip underneath are covered first.
                alpha = round(255 * min(1., 2.75 - depth))
            if not alpha:
                continue
            # A single continuous bevel, no extra halo or hard SVG arc.
            light = .55 - .3 * dx / radius - .15 * dy / radius
            strength = light * min(1., max(0., 2.15 - depth))
            rgb = (22 + 134 * strength, 28 + 143 * strength, 58 + 194 * strength)
            at = 4 * (side * y + x)
            data[at:at+4] = bytes([*(round(v * alpha / 255) for v in reversed(rgb)), alpha])
    return bytes(data)


class _BitmapHeader(C.Structure):
    _fields_ = [('size', W.DWORD), ('width', W.LONG), ('height', W.LONG),
                ('planes', W.WORD), ('bpp', W.WORD), ('compression', W.DWORD),
                ('image_size', W.DWORD), ('xppm', W.LONG), ('yppm', W.LONG),
                ('used', W.DWORD), ('important', W.DWORD)]


class _Blend(C.Structure):
    _fields_ = [('op', C.c_ubyte), ('flags', C.c_ubyte),
                ('opacity', C.c_ubyte), ('format', C.c_ubyte)]


# Keep these prototypes private: pywebview supplies its own ctypes structures.
if sys.platform == "win32":
    _u = C.WinDLL('user32', use_last_error=True)
    _g = C.WinDLL('gdi32', use_last_error=True)


    def _bind(dll, name, result, *args):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = result, args
        return fn


    _create = _bind(_u, 'CreateWindowExW', W.HWND, W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD,
                    C.c_int, C.c_int, C.c_int, C.c_int, W.HWND, W.HMENU, W.HINSTANCE, C.c_void_p)
    _destroy = _bind(_u, 'DestroyWindow', W.BOOL, W.HWND)
    _visible = _bind(_u, 'IsWindowVisible', W.BOOL, W.HWND)
    _iconic = _bind(_u, 'IsIconic', W.BOOL, W.HWND)
    _rect = _bind(_u, 'GetWindowRect', W.BOOL, W.HWND, C.POINTER(W.RECT))
    _position = _bind(_u, 'SetWindowPos', W.BOOL, W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT)
    _update = _bind(_u, 'UpdateLayeredWindow', W.BOOL, W.HWND, W.HDC, C.POINTER(W.POINT),
                    C.POINTER(W.SIZE), W.HDC, C.POINTER(W.POINT), W.DWORD, C.POINTER(_Blend), W.DWORD)
    _make_dc = _bind(_g, 'CreateCompatibleDC', W.HDC, W.HDC)
    _delete_dc = _bind(_g, 'DeleteDC', W.BOOL, W.HDC)
    _make_bmp = _bind(_g, 'CreateDIBSection', W.HBITMAP, W.HDC, C.POINTER(_BitmapHeader),
                      W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD)
    _select = _bind(_g, 'SelectObject', W.HGDIOBJ, W.HDC, W.HGDIOBJ)
    _delete = _bind(_g, 'DeleteObject', W.BOOL, W.HGDIOBJ)
    _peek = _bind(_u, 'PeekMessageW', W.BOOL, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT)
    _get = _bind(_u, 'GetMessageW', C.c_int, C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT)
    _dispatch = _bind(_u, 'DispatchMessageW', C.c_ssize_t, C.POINTER(W.MSG))
    _post = _bind(_u, 'PostThreadMessageW', W.BOOL, W.DWORD, W.UINT, W.WPARAM, W.LPARAM)
    _set_prop = _bind(_u, 'SetPropW', W.BOOL, W.HWND, W.LPCWSTR, C.c_void_p)
    _rem_prop = _bind(_u, 'RemovePropW', C.c_void_p, W.HWND, W.LPCWSTR)
    _get_window = _bind(_u, 'GetWindow', W.HWND, W.HWND, W.UINT)
    _set_timer = _bind(_u, 'SetTimer', C.c_size_t, W.HWND, C.c_size_t, W.UINT, C.c_void_p)
    _kill_timer = _bind(_u, 'KillTimer', W.BOOL, W.HWND, C.c_size_t)


else:
    _u = _g = None
    _create = _destroy = _visible = _iconic = _rect = _position = _update = None
    _make_dc = _delete_dc = _make_bmp = _select = _delete = None
    _peek = _get = _dispatch = _post = _set_prop = _rem_prop = _get_window = _set_timer = _kill_timer = None
def _check(value):
    if not value:
        raise C.WinError(C.get_last_error())
    return value


class NativeLayers:
    """One lazy Win32 message thread for all sidecar-owned STATIC popups.

    There is no WinForms loop in a Nuitka sidecar. Neither the IPC pool nor a
    timer thread may create a HWND and leave its messages unpumped. Native
    messages are wakeups only: the work and result stay in the Python queue.
    """
    _WAKE = 0x8001  # WM_APP + 1

    def __init__(self):
        self.owner = _check(host_window.resolve())
        self._tasks = queue.SimpleQueue()
        self._ticks = set()
        self._timer = 0
        self._ready = threading.Event()
        self._closed = False
        self._thread = threading.Thread(target=self._pump, name='desktop-native-layers', daemon=True)
        self._thread.start()
        if not self._ready.wait(1) or self._closed:
            self.close()
            raise RuntimeError('Layer thread unavailable')

    def _pump(self):
        msg = W.MSG()
        try:
            _peek(msg, None, 0, 0, 0)  # allocate the thread's Win32 message queue
            self._ready.set()
            while not self._closed and _get(msg, None, 0, 0) > 0:
                if self._closed or host_window.resolve() != self.owner:
                    break
                if msg.hWnd:
                    _dispatch(msg)
                elif msg.message == 0x0113 and self._timer and msg.wParam == self._timer:  # WM_TIMER
                    for fn in tuple(self._ticks):
                        if fn in self._ticks:
                            fn()
                elif msg.message == self._WAKE:
                    try:
                        run = self._tasks.get_nowait()
                    except queue.Empty:
                        continue
                    run()
        finally:
            self._closed = True
            self._ready.set()
            if self._timer:
                _kill_timer(None, self._timer)
            self._ticks.clear()
            # Thread exit also destroys any remaining windows on this thread.
            while not self._tasks.empty():
                self._tasks.get_nowait()()

    def call(self, fn):
        if self._closed or host_window.resolve() != self.owner:
            raise RuntimeError('Voice window changed')
        if threading.current_thread() is self._thread:
            return fn()
        done = threading.Event()
        errors = []

        def run():
            try:
                if self._closed or host_window.resolve() != self.owner:
                    raise RuntimeError('Voice window changed')
                fn()
            except Exception as exc:
                errors.append(exc)
            finally:
                done.set()

        self._tasks.put(run)
        if not _post(self._thread.native_id, self._WAKE, 0, 0) or not done.wait(1):
            self.close()
            raise RuntimeError('Layer update timed out')
        if errors:
            raise errors[0]

    def watch(self, fn):
        if not self._timer:
            self._timer = _check(_set_timer(None, 0, 50, None))
        self._ticks.add(fn)
        return fn

    def unwatch(self, fn):
        self._ticks.discard(fn)
        if not self._ticks and self._timer:
            _kill_timer(None, self._timer)
            self._timer = 0

    def close(self):
        if not self._closed:
            self._closed = True
            if self._ready.is_set():
                _post(self._thread.native_id, self._WAKE, 0, 0)
            if threading.current_thread() is not self._thread:
                self._thread.join(.4)


def _on_ui(form, fn):
    if isinstance(form, NativeLayers):
        form.call(fn)
    elif form.InvokeRequired:
        from System import Action
        form.Invoke(Action(fn))
    else:
        fn()


def _owner(form):
    if isinstance(form, NativeLayers):
        return form.owner if host_window.resolve() == form.owner else 0
    return int(form.Handle.ToInt64()) if not form.IsDisposed and form.IsHandleCreated else 0


def _stop_timer(form, timer, fn):
    if isinstance(form, NativeLayers):
        form.unwatch(fn)
    else:
        timer.Stop()
        timer.Tick -= fn
        timer.Dispose()


def _upload(hwnd, x, y, side, pixels, *, height=None):
    """The compositor copies the DIB; no bitmap or DC survives the upload."""
    height = side if height is None else height
    if not (0 < side <= 4096 and 0 < height <= 4096) or len(pixels) != side * height * 4:
        raise ValueError('Invalid layered bitmap')
    header = _BitmapHeader(C.sizeof(_BitmapHeader), side, -height, 1, 32)
    bits = C.c_void_p()
    dc = _check(_make_dc(None))
    bmp = old = None
    try:
        bmp = _check(_make_bmp(dc, C.byref(header), 0, C.byref(bits), None, 0))
        C.memmove(_check(bits.value), pixels, len(pixels))
        old = _check(_select(dc, bmp))
        _check(_update(hwnd, None, W.POINT(x, y), W.SIZE(side, height), dc, W.POINT(0, 0),
                       0, _Blend(0, 0, 255, 1), 2))  # AC_SRC_ALPHA / ULW_ALPHA
    finally:
        if old:
            _select(dc, old)
        if bmp:
            _delete(bmp)
        _delete_dc(dc)


class MiniEdge:
    """An owned, non-activating window on the layer or WinForms UI thread."""

    # WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    STYLE = 0x00080000 | 0x20 | 0x80 | 0x08000000

    def __init__(self, form, log):
        self.form = form
        self.log = log
        self.hwnd = self.owner = self.side = 0
        self._handler = self._follow
        self._at = None

    def attach(self, owner, side):
        pixels = edge_bgra(side)

        def install():
            if _owner(self.form) != owner:
                raise RuntimeError('Voice window changed')
            rc = W.RECT()
            _check(_rect(owner, rc))
            # STATIC has no CS_DROPSHADOW, no focus target and no taskbar icon.
            # Named 'mini_edge' (and tagged with a window property) so external
            # checks can identify the owned layered rim regardless of which
            # process (host vs sidecar) enumerates the windows.
            child = _check(_create(self.STYLE, 'STATIC', 'mini_edge', 0x80000000, rc.left, rc.top,
                                   side, side, owner, None, None, None))  # WS_POPUP
            try:
                _set_prop(child, 'DictaScript.MiniEdge', owner)
            except Exception:
                pass
            try:
                _upload(child, rc.left, rc.top, side, pixels)
                self.owner, self.hwnd, self.side = owner, child, side
                if isinstance(self.form, NativeLayers):
                    self.form.watch(self._handler)
                else:
                    self.form.Move += self._handler
                    self.form.Resize += self._handler
                    self.form.VisibleChanged += self._handler
                self._position()
            except Exception:
                self._detach(child)
                raise

        _on_ui(self.form, install)

    def _position(self):
        rc = W.RECT()
        if not self.hwnd or not _rect(self.owner, rc):
            return
        show = (_visible(self.owner) and not _iconic(self.owner) and
                rc.right - rc.left == rc.bottom - rc.top == self.side)
        # Place the rim directly ABOVE the owner in Z order. SetWindowPos puts
        # the positioned window AFTER hWndInsertAfter (below it), so inserting
        # AFTER the window immediately above the owner puts us right between
        # that window and the owner (or HWND_TOP when the owner is already on
        # top). Never use insert_after=owner (that puts us BELOW the owner), and
        # never rely on SWP_NOZORDER when the owner is re-asserted HWND_TOPMOST.
        flags = 0x0001 | 0x0004  # SWP_NOSIZE | SWP_NOACTIVATE
        flags |= 0x0040 if show else 0x0080  # SWP_SHOWWINDOW / SWP_HIDEWINDOW
        if show:
            above = _get_window(self.owner, 3) if self.hwnd else None  # GW_HWNDPREV
            insert_after = above if above and above != self.hwnd else 0  # 0 = HWND_TOP
        else:
            flags |= 0x0010  # SWP_NOZORDER while hiding
            insert_after = None
        _check(_position(self.hwnd, insert_after, rc.left, rc.top, 0, 0, flags))
        self._at = (rc.left, rc.top, show)

    def sync(self):
        if isinstance(self.form, NativeLayers):
            _on_ui(self.form, self._follow)

    def _follow(self, *_):
        # Called synchronously during SetWindowPos. Never acquire the worker's
        # geometry lock from here, or a cross-thread move could deadlock.
        try:
            self._position()
        except OSError as exc:
            self.log(f'Miniature edge move failed: {exc}')

    def _detach(self, child):
        try:
            if child:
                _rem_prop(child, 'DictaScript.MiniEdge')
        except Exception:
            pass
        self.hwnd = self.owner = self.side = 0
        self._at = None
        try:
            if isinstance(self.form, NativeLayers):
                self.form.unwatch(self._handler)
            else:
                self.form.Move -= self._handler
                self.form.Resize -= self._handler
                self.form.VisibleChanged -= self._handler
        finally:
            _destroy(child)

    def close(self):
        if not self.hwnd:
            return
        if not _owner(self.form):
            # Destroying an owner destroys its owned windows as well.
            self.hwnd = self.owner = self.side = 0
            return
        _on_ui(self.form, lambda: self._detach(self.hwnd))
