"""Read a caller-supplied name strip with the local Windows OCR engine only."""

from __future__ import annotations

import ctypes as ct
import math
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, suppress
from functools import cache
from itertools import groupby
from uuid import UUID

from PIL import Image, ImageOps


_Row = tuple[str, int, int, int, int]
_Stop = Callable[[], bool]
_TIMEOUT = 5.0
_MAX_PIXELS = 4_000_000
_MAX_SIDE = 10_000
_PTR, _UINT = ct.c_void_p, ct.c_uint32


class _NoEngine(Exception):
    pass


class _Rect(ct.Structure):
    _fields_ = [(name, ct.c_float) for name in ("x", "y", "width", "height")]


class _WinRT:
    """Small typed subset of the Windows Runtime ABI. No COM objects are cached."""

    def __init__(self):
        dll = ct.WinDLL("combase.dll", winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32
        proto = ct.WINFUNCTYPE
        hr, out = ct.HRESULT, ct.POINTER(_PTR)
        self.initialize = proto(ct.c_int32, ct.c_int)(('RoInitialize', dll))
        self.uninitialize = proto(None)(('RoUninitialize', dll))
        self.create_string = proto(hr, ct.c_wchar_p, _UINT, out)(('WindowsCreateString', dll))
        self.delete_string = proto(hr, _PTR)(('WindowsDeleteString', dll))
        self.string_data = proto(_PTR, _PTR, ct.POINTER(_UINT))(('WindowsGetStringRawBuffer', dll))
        self.factory = proto(hr, _PTR, ct.c_char_p, out)(('RoGetActivationFactory', dll))

        # Slots 0..2 implement IUnknown; IInspectable adds 3..5. All methods
        # below return HRESULT (ctypes checks it) except IUnknown::Release.
        self.query = proto(hr, ct.c_char_p, out)(0, 'QueryInterface')
        self.release = proto(ct.c_ulong)(2, 'Release')
        self.language = proto(hr, _PTR, out)(6, 'ILanguageFactory.CreateLanguage')
        self.engine = proto(hr, _PTR, out)(9, 'IOcrEngineStatics.TryCreateFromLanguage')
        self.buffer = proto(hr, _UINT, ct.c_char_p, out)(9, 'ICryptographicBufferStatics.CreateFromByteArray')
        self.bitmap = proto(hr, _PTR, ct.c_int, ct.c_int, ct.c_int, out)(9, 'ISoftwareBitmapStatics.CreateCopyFromBuffer')
        self.recognize = proto(hr, _PTR, out)(6, 'IOcrEngine.RecognizeAsync')
        self.status = proto(hr, ct.POINTER(ct.c_int))(7, 'IAsyncInfo.Status')
        self.cancel = proto(hr)(9, 'IAsyncInfo.Cancel')
        self.close = proto(hr)(10, 'IAsyncInfo.Close')
        self.result = proto(hr, out)(8, 'IAsyncOperation.GetResults')
        self.lines = proto(hr, out)(6, 'IOcrResult.Lines')
        self.words = proto(hr, out)(6, 'IOcrLine.Words')
        self.size = proto(hr, ct.POINTER(_UINT))(7, 'IVectorView.Size')
        self.get_at = proto(hr, _UINT, out)(6, 'IVectorView.GetAt')
        self.bounds = proto(hr, ct.POINTER(_Rect))(6, 'IOcrWord.BoundingRect')
        self.text = proto(hr, out)(7, 'IOcrWord.Text')

    def start(self, stack: ExitStack):
        code = self.initialize(1)  # RO_INIT_MULTITHREADED
        if code == -2147417850:  # RPC_E_CHANGED_MODE: caller already uses STA
            code = self.initialize(0)
        if code < 0:
            raise _NoEngine
        stack.callback(self.uninitialize)

    def string(self, stack: ExitStack, value: str):
        h = _PTR()
        self.create_string(value, len(value), ct.byref(h))  # ASCII class names and tags
        stack.callback(self.delete_string, h)
        return h

    def ref(self, stack: ExitStack, method, *args):
        obj = _PTR()
        method(*args, ct.byref(obj))
        if not obj:
            raise _NoEngine
        stack.callback(self.release, obj)
        return obj

    def statics(self, stack: ExitStack, name: str, iid: str):
        return self.ref(stack, self.factory, self.string(stack, name), UUID(iid).bytes_le)

    def read_text(self, word) -> str:
        text, length = _PTR(), _UINT()
        self.text(word, ct.byref(text))
        try:
            data = self.string_data(text, ct.byref(length))
            return ct.wstring_at(data, length.value) if data else ""
        finally:
            self.delete_string(text)


@cache
def _api() -> _WinRT:
    if sys.platform != "win32":
        raise _NoEngine
    return _WinRT()


def _check(should_stop: _Stop, deadline: float) -> None:
    if should_stop():
        raise InterruptedError
    if time.monotonic() >= deadline:
        raise TimeoutError


def _wait(api, info, should_stop: _Stop, deadline: float) -> None:
    state = ct.c_int()
    try:
        while True:
            _check(should_stop, deadline)
            api.status(info, ct.byref(state))
            if state.value == 1:  # Completed
                return
            if state.value != 0:  # Canceled or Error
                raise OSError
            time.sleep(0.01)
    except BaseException:
        # IAsyncInfo.Close is not legal while a cancellation is pending. Drop
        # our references via ExitStack; WinRT owns remaining in-flight work.
        with suppress(Exception):
            api.cancel(info)
        raise


def _recognize(image: Image.Image, should_stop: _Stop, deadline: float) -> list[list[_Row]]:
    api = _api()
    with ExitStack() as stack:
        api.start(stack)
        languages = api.statics(stack, 'Windows.Globalization.Language', '9b0252ac-0c27-44f8-b792-9793fb66c63e')
        ocr = api.statics(stack, 'Windows.Media.Ocr.OcrEngine', '5bffa85a-3384-3540-9940-699120d428a8')
        # The Chinese recognizer also handles Latin words. Never silently
        # substitute an English-only profile for missing Chinese support.
        language = api.ref(stack, api.language, languages, api.string(stack, 'zh-Hans-CN'))
        engine = api.ref(stack, api.engine, ocr, language)
        _check(should_stop, deadline)

        # These two WinRT factories copy the raw Gray8 pixels into an owned
        # SoftwareBitmap. No files, helper processes or image codecs involved.
        buffers = api.statics(stack, 'Windows.Security.Cryptography.CryptographicBuffer',
                              '320b7e22-3cb0-4cdf-8663-1d28910065eb')
        bitmaps = api.statics(stack, 'Windows.Graphics.Imaging.SoftwareBitmap',
                              'df0385db-672f-4a9d-806e-c2442f343e86')
        data = image.tobytes()
        buffer = api.ref(stack, api.buffer, buffers, len(data), data)
        bitmap = api.ref(stack, api.bitmap, bitmaps, buffer, 62, image.width, image.height)  # Gray8
        _check(should_stop, deadline)
        op = api.ref(stack, api.recognize, engine, bitmap)
        info = api.ref(stack, api.query, op, UUID('00000036-0000-0000-c000-000000000046').bytes_le)
        _wait(api, info, should_stop, deadline)
        try:
            result = api.ref(stack, api.result, op)
        finally:
            api.close(info)

        lines = api.ref(stack, api.lines, result)
        count = _UINT()
        api.size(lines, ct.byref(count))
        output = []
        for i in range(count.value):
            _check(should_stop, deadline)
            with ExitStack() as row:
                line = api.ref(row, api.get_at, lines, i)
                words = api.ref(row, api.words, line)
                size = _UINT()
                api.size(words, ct.byref(size))
                items = []
                for j in range(size.value):
                    if j and j % 32 == 0:
                        _check(should_stop, deadline)
                    word = api.ref(row, api.get_at, words, j)
                    rect = _Rect()
                    api.bounds(word, ct.byref(rect))
                    text = ' '.join(api.read_text(word).split())
                    if text and rect.width > 0 and rect.height > 0:
                        items.append((text, math.floor(rect.x), math.floor(rect.y),
                                      math.ceil(rect.x + rect.width), math.ceil(rect.y + rect.height)))
                output.append(items)
        return output


def _prepare(image: Image.Image) -> tuple[Image.Image, int]:
    width, height = image.size
    area, side = width * height, max(width, height)
    if min(width, height) <= 0 or side > _MAX_SIDE or area > _MAX_PIXELS:
        raise ValueError
    scale = min(3, _MAX_SIDE // side, math.isqrt(_MAX_PIXELS // area))
    gray = image.convert('L')
    if sum(gray.histogram()[:128]) > area // 2:  # dark theme
        gray = ImageOps.invert(gray)
    gray = ImageOps.autocontrast(gray)
    # Estimate ink height on the original. Preserve thin low-resolution strokes,
    # but separate touching radicals at normal UI font sizes after enlargement.
    ink = gray.point(lambda p: 255 if p < 190 else 0).getprojection()[1]
    tallest = max((sum(run) for on, run in groupby(ink) if on), default=0)
    pivot = 125 if tallest < 15 else 85
    if scale > 1:
        gray = gray.resize((width * scale, height * scale), Image.Resampling.LANCZOS)
    gray = gray.point(lambda p: (p - pivot) * 3 + 127)
    return gray, scale


def _separator(a: str, b: str, gap: int, height: int) -> str:
    # WinRT splits Han characters and sometimes fragments Latin words too.
    # Use the actual space between glyphs, not the locale's line.Text spacing.
    if not (a.isalnum() and b.isalnum()) or not (a.isascii() or b.isascii()):
        return ''
    threshold = 0.5 if a.isdigit() and b.isdigit() else 0.22
    return ' ' if gap >= threshold * height else ''


def _rows(lines: list[list[_Row]], scale: int, width: int, height: int) -> list[_Row]:
    rows = []
    for line in lines:
        parts = []
        for word, left, top, right, bottom in sorted(line, key=lambda w: w[1]):
            if parts:
                text, x, y, r, b = parts[-1]
                gap = left - r
                glyph_height = max(b - y, bottom - top)
                # OCR sometimes assigns a distant timestamp to the same line.
                if gap <= 1.6 * glyph_height:
                    space = _separator(text[-1], word[0], gap, glyph_height)
                    parts[-1] = (text + space + word, x, min(y, top), max(r, right), max(b, bottom))
                    continue
            parts.append((word, left, top, right, bottom))
        for text, x, y, r, b in parts:
            left, top = max(0, x // scale), max(0, y // scale)
            right, bottom = min(width, math.ceil(r / scale)), min(height, math.ceil(b / scale))
            if left < right and top < bottom:
                rows.append((text, left, top, right, bottom))
    # The recognizer can return complete columns, or assign smaller right-hand
    # text a slightly earlier Y. Read overlapping rows left-to-right.
    ordered = []
    band = []
    for item in sorted(rows, key=lambda w: w[2] + w[4]):
        if band and (item[2] + item[4]) / 2 >= band[0][4]:
            ordered.extend(sorted(band, key=lambda w: w[1]))
            band = []
        band.append(item)
    ordered.extend(sorted(band, key=lambda w: w[1]))
    return ordered


def scan(image: Image.Image, should_stop: _Stop) -> list[_Row]:
    """Return (text, left, top, right, bottom) in input pixels, right and bottom exclusive."""
    try:
        deadline = time.monotonic() + _TIMEOUT
        _check(should_stop, deadline)
        gray, scale = _prepare(image)
        _check(should_stop, deadline)
        if image.height <= 48 and 2 * gray.width * gray.height <= _MAX_PIXELS:
            # Windows may deskew an isolated short line at an arbitrary angle.
            # Give it a second, identical baseline; report only the first strip.
            doubled = Image.new('L', (gray.width, 2 * gray.height), 255)
            doubled.paste(gray, (0, 0))
            doubled.paste(gray, (0, gray.height))
            lines = _recognize(doubled, should_stop, deadline)
            lines = [[w for w in line if w[2] + w[4] < 2 * gray.height] for line in lines]
        else:
            lines = _recognize(gray, should_stop, deadline)
        result = _rows(lines, scale, *image.size)
        _check(should_stop, deadline)
        return result
    except InterruptedError:
        raise InterruptedError('本机文字识别已停止。') from None
    except TimeoutError:
        raise RuntimeError('本机文字识别超时。') from None
    except _NoEngine:
        raise RuntimeError('Windows 本机中文文字识别引擎不可用。') from None
    except Exception:
        raise RuntimeError('本机文字识别失败，请检查图像和 Windows 中文识别组件。') from None
