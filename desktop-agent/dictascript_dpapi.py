"""Windows current-user DPAPI. No plaintext or machine-wide fallback."""
from __future__ import annotations

import base64
import ctypes as C
import sys
from ctypes import wintypes as W


class _Blob(C.Structure):
    _fields_ = [("size", W.DWORD), ("data", C.c_void_p)]


def _crypt(data: bytes, scope: str, *, decrypt: bool) -> bytes:
    # Bind ciphertext to this profile and address as well as the Windows user.
    crypt = C.WinDLL("crypt32", use_last_error=True)
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    blob_ptr = C.POINTER(_Blob)
    function.argtypes = [blob_ptr, C.c_void_p, blob_ptr, C.c_void_p, C.c_void_p, W.DWORD, blob_ptr]
    function.restype = W.BOOL
    free = C.WinDLL("kernel32").LocalFree
    free.argtypes = [C.c_void_p]
    free.restype = C.c_void_p
    source = C.create_string_buffer(data)
    context = C.create_string_buffer(("DictaScript/1:" + scope).encode("utf-8"))
    payload = _Blob(len(data), C.addressof(source))
    entropy = _Blob(len(context) - 1, C.addressof(context))
    result = _Blob()
    try:
        # CRYPTPROTECT_UI_FORBIDDEN; deliberately no CRYPTPROTECT_LOCAL_MACHINE.
        if not function(C.byref(payload), None, C.byref(entropy), None, None, 1, C.byref(result)):
            raise OSError("DPAPI operation failed")
        return C.string_at(result.data, result.size)
    finally:
        C.memset(source, 0, len(source))
        if result.data:
            C.memset(result.data, 0, result.size)
            free(result.data)


def protect(value: str, scope: str) -> str:
    if sys.platform == "darwin":
        import macos_platform
        return macos_platform.keychain_protect(value, scope)
    encrypted = _crypt(value.encode("utf-8"), scope, decrypt=False)
    return "dpapi:" + base64.b64encode(encrypted).decode("ascii")


def unprotect(value: str, scope: str) -> str:
    if sys.platform == "darwin":
        import macos_platform
        return macos_platform.keychain_unprotect(value, scope)
    if not value.startswith("dpapi:"):
        raise ValueError("Expected a protected key")
    encrypted = base64.b64decode(value[6:], validate=True)
    return _crypt(encrypted, scope, decrypt=True).decode("utf-8")
