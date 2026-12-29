"""One explicitly approved physical batch, one mouse-only Raw Input sink.

No native work happens at import or construction. Callers must check taken_over()
before each physical step (including drag steps); the guard never sends input.
"""
from __future__ import annotations

import ctypes as C
import threading

_PAGE_DESKTOP, _MOUSE = 1, 2
_RIDEV_INPUTSINK, _RIDEV_REMOVE = 0x100, 1
_HWND_MESSAGE, _WM_INPUT = -3, 0x00FF
_RID_INPUT, _RID_HEADER = 0x10000003, 0x10000005
_RIM_TYPEMOUSE, _MOUSE_MOVE_ABSOLUTE = 0, 1
_BUTTONS_AND_WHEELS = 0x0FFF  # down/up for buttons 1..5, vertical/horizontal wheel
_QS_RAWINPUT, _MWMO_INPUTAVAILABLE, _PM_REMOVE = 0x0400, 0x0004, 1
_WAIT_TIMEOUT = 258
_batch = threading.Lock()  # Raw Input registrations are per process, not per thread.

_WORD, _UINT, _LONG, _HANDLE = C.c_uint16, C.c_uint32, C.c_int32, C.c_void_p


class _Device(C.Structure):
    _fields_ = [('page', _WORD), ('usage', _WORD), ('flags', _UINT), ('target', _HANDLE)]


class _Header(C.Structure):
    _fields_ = [('kind', _UINT), ('size', _UINT), ('device', _HANDLE), ('param', C.c_size_t)]


class _MouseInput(C.Structure):
    # RAWINPUTHEADER + RAWMOUSE. The button union is DWORD-aligned.
    _fields_ = [('header', _Header), ('flags', _WORD), ('_pad', _WORD),
                ('buttons', _WORD), ('_data', _WORD), ('_raw', _UINT),
                ('dx', _LONG), ('dy', _LONG), ('_extra', _UINT)]


class _Message(C.Structure):
    _fields_ = [('hwnd', _HANDLE), ('message', _UINT), ('wparam', C.c_size_t),
                ('lparam', C.c_ssize_t), ('_unused', _UINT * 4)]


def _user32():
    # Private DLL instance: don't change any existing ctypes signatures in the GUI.
    dll = C.WinDLL('user32', use_last_error=True)

    def bind(name, result, *args):
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = result, args

    bind('CreateWindowExW', _HANDLE, _UINT, C.c_wchar_p, C.c_wchar_p, _UINT,
         _LONG, _LONG, _LONG, _LONG, _HANDLE, _HANDLE, _HANDLE, _HANDLE)
    bind('DestroyWindow', _LONG, _HANDLE)
    bind('IsWindow', _LONG, _HANDLE)
    bind('GetRegisteredRawInputDevices', _UINT, C.POINTER(_Device), C.POINTER(_UINT), _UINT)
    bind('RegisterRawInputDevices', _LONG, C.POINTER(_Device), _UINT, _UINT)
    bind('GetRawInputData', _UINT, _HANDLE, _UINT, _HANDLE, C.POINTER(_UINT), _UINT)
    bind('MsgWaitForMultipleObjectsEx', _UINT, _UINT, _HANDLE, _UINT, _UINT, _UINT)
    bind('PeekMessageW', _LONG, C.POINTER(_Message), _HANDLE, _UINT, _UINT, _UINT)
    bind('DefWindowProcW', C.c_ssize_t, _HANDLE, _UINT, C.c_size_t, C.c_ssize_t)
    return dll


def _registrations(api):
    # One bounded snapshot. Reject truncation, failed enumeration, and page-wide
    # subscriptions which may already own the mouse, even without an explicit HWND.
    devices = (_Device * 64)()
    capacity = _UINT(len(devices))
    count = api.GetRegisteredRawInputDevices(devices, C.byref(capacity), C.sizeof(_Device))
    if not 0 <= count <= len(devices) or capacity.value > len(devices):
        raise RuntimeError('无法核验鼠标接管保护的注册状态')
    return [(d.usage, d.flags, d.target) for d in devices[:count]
            if d.page == _PAGE_DESKTOP and d.usage in (0, _MOUSE)]


def _owns_mouse(api, hwnd):
    return _registrations(api) == [(_MOUSE, _RIDEV_INPUTSINK, hwnd)]


def _register(api, hwnd):
    device = _Device(_PAGE_DESKTOP, _MOUSE, _RIDEV_INPUTSINK if hwnd else _RIDEV_REMOVE, hwnd)
    if not api.RegisterRawInputDevices(C.byref(device), 1, C.sizeof(device)):
        raise RuntimeError('鼠标接管保护注册状态变更失败')


def _mouse_activity(api, handle) -> bool:
    packet = _MouseInput()
    header_size = C.sizeof(_Header)
    size = _UINT(header_size)
    try:
        # Never read the body of non-mouse or device-less input (e.g. SendInput).
        # Raw Input cannot distinguish virtual HID drivers exposing a real handle.
        if api.GetRawInputData(handle, _RID_HEADER, C.byref(packet), C.byref(size), header_size) != header_size:
            raise RuntimeError('鼠标接管保护无法读取设备头')
        if packet.header.kind != _RIM_TYPEMOUSE or not packet.header.device:
            return False
        size.value = C.sizeof(packet)
        if packet.header.size != size.value or api.GetRawInputData(
                handle, _RID_INPUT, C.byref(packet), C.byref(size), header_size) != C.sizeof(packet):
            raise RuntimeError('鼠标接管保护无法读取鼠标事件')
        if packet.header.kind != _RIM_TYPEMOUSE or not packet.header.device:
            return False
        # An absolute report can also move to (0, 0). Keep no position or history.
        return bool(packet.flags & _MOUSE_MOVE_ABSOLUTE or packet.dx or packet.dy
                    or packet.buttons & _BUTTONS_AND_WHEELS)
    finally:
        C.memset(C.byref(packet), 0, C.sizeof(packet))


def _pending_activity(api, hwnd) -> bool:
    msg = _Message()
    try:
        if not api.PeekMessageW(C.byref(msg), hwnd, _WM_INPUT, _WM_INPUT, _PM_REMOVE):
            return False
        if msg.message != _WM_INPUT or msg.hwnd != hwnd:  # WM_QUIT bypasses filters
            raise RuntimeError('鼠标接管保护已中断')
        try:
            return _mouse_activity(api, msg.lparam)
        finally:
            # Required cleanup for foreground WM_INPUT, even on a failed read.
            api.DefWindowProcW(hwnd, _WM_INPUT, msg.wparam, msg.lparam)
    finally:
        C.memset(C.byref(msg), 0, C.sizeof(msg))


class PointerGuard:
    """Single-use guard. True also means the monitor is not live: fail closed."""

    def __init__(self):
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._cleanup_failed = False
        self._thread = threading.Thread(target=self._watch, name='DictaScript-pointer', daemon=True)

    def __enter__(self) -> PointerGuard:
        if self._thread.ident is not None or not _batch.acquire(blocking=False):
            raise RuntimeError('不能重复或并发执行物理操作')
        try:
            self._thread.start()
            if not self._ready.wait(2.0) or self.taken_over():
                raise RuntimeError('鼠标接管保护未就绪或用户已接管，已停止物理操作')
            return self
        except BaseException:
            self._close()
            raise

    def taken_over(self) -> bool:
        return not self._ready.is_set() or self._stopped.is_set()

    def __exit__(self, exc_type, exc, tb):
        self._close()
        if self._cleanup_failed and exc_type is None:
            raise RuntimeError('鼠标接管保护清理失败，已停止物理操作')

    def _close(self):
        self._stopped.set()
        if self._thread.ident is not None:
            self._thread.join()
        _batch.release()

    def _watch(self):
        hwnd, registered = None, False
        try:
            api = _user32()
            # Built-in message-only window; no custom callback or focus change.
            hwnd = api.CreateWindowExW(0, 'STATIC', None, 0, 0, 0, 0, 0, _HWND_MESSAGE, None, None, None)
            if not hwnd or _registrations(api) or self._stopped.is_set():
                return
            _register(api, hwnd)
            registered = True
            while not self._stopped.is_set():
                if not api.IsWindow(hwnd) or not _owns_mouse(api, hwnd):
                    return
                if _pending_activity(api, hwnd):
                    return
                if not self._ready.is_set():
                    self._ready.set()
                # Input wakes immediately. The timeout bounds idle shutdown and
                # revalidates ownership even when no WM_INPUT can reach us.
                result = api.MsgWaitForMultipleObjectsEx(0, None, 20, _QS_RAWINPUT, _MWMO_INPUTAVAILABLE)
                if result not in (0, _WAIT_TIMEOUT):
                    return
        except Exception:
            # Never propagate input buffers/traces or continue without protection.
            self._stopped.set()
        finally:
            self._stopped.set()
            self._ready.set()
            if hwnd:
                try:
                    # A later registration belongs to someone else. Never
                    # remove it or try to restore a stale snapshot over it.
                    if registered and _owns_mouse(api, hwnd):
                        _register(api, None)
                except Exception:
                    self._cleanup_failed = True
                try:
                    if not api.DestroyWindow(hwnd):
                        self._cleanup_failed = True
                except Exception:
                    self._cleanup_failed = True
