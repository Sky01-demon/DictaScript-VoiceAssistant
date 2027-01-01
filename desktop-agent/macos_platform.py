# -*- coding: utf-8 -*-
"""macOS native platform adapter for DictaScript Voice Assistant.

Provides native macOS equivalents for Windows-only subsystems:
- Application Support / Cache paths
- Keychain-backed authenticated secret protection (via /usr/bin/security)
- POSIX fcntl.flock single-instance guard
- Native /usr/bin/say interruptible TTS
- Screen metrics, cursor, window listing, clipboard, screenshot, and open helpers
  via Quartz (PyObjC) and native macOS CLI tools (osascript, pbcopy/pbpaste,
  screencapture, open, ps).

This module is only invoked on macOS (sys.platform == "darwin"); Windows code
paths remain 100% untouched.
"""
from __future__ import annotations

import base64
import fcntl
import getpass
import hashlib
import hmac
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

KEYCHAIN_SERVICE = "DictaScript.MasterKey.v1"
KEYCHAIN_PREFIX = "keychain:"

_MEMORY_MASTER_KEY: bytes | None = None
_MASTER_KEY_CACHE: bytes | None = None
_MASTER_KEY_LOCK = threading.Lock()
_LOCK_FDS: dict[str, int] = {}
_LOCK_GUARD = threading.Lock()


def get_app_dir() -> Path:
    return Path.home() / "Library" / "Application Support" / "DictaScript"


def get_data_dir() -> Path:
    return get_app_dir() / "data"


def get_runtime_dir() -> Path:
    return Path.home() / "Library" / "Caches" / "DictaScript"


def _keychain_account() -> str:
    return f"dictascript-{getpass.getuser()}"


def _sec_error_names() -> dict[int, str]:
    import Security  # type: ignore
    names = {
        "errSecSuccess": 0, "errSecItemNotFound": -25300, "errSecDuplicateItem": -25299,
        "errSecUserCanceled": -128, "errSecAuthFailed": -25293,
        "errSecInteractionNotAllowed": -25308, "errSecNoSuchKeychain": -25294,
        "errSecInvalidKeychain": -25295, "errSecNoAccessForItem": -25243,
        "errSecNotAvailable": -25291, "errSecDecode": -26275,
    }
    for name, fallback in names.items():
        val = getattr(Security, name, fallback)
        try:
            names[name] = int(val)
        except Exception:
            names[name] = fallback
    return names


def _sec_error_name(status: int, names: dict[int, str] | None = None) -> str:
    names = names or _sec_error_names()
    for k, v in names.items():
        if v == int(status):
            return k
    return f"OSStatus({int(status)})"


def _keychain_security_api():
    """Return (Security, CoreFoundation) or raise OSError if PyObjC is missing."""
    try:
        import Security  # type: ignore
        import CoreFoundation  # type: ignore
        return Security, CoreFoundation
    except Exception as exc:  # noqa: BLE001
        raise OSError(
            "缺少 PyObjC Security/CoreFoundation 依赖，无法访问 macOS Keychain 主密钥。"
            "请安装 requirements-macos.txt 中的 pyobjc-framework-Security。"
        ) from exc


def _keychain_lookup_key(security_mod, service: str, account: str) -> bytes | None:
    """Read the raw master key from the Keychain without any TTY interaction.

    Returns the bytes, or None when the item does not exist. Raises OSError for
    every other failure (locked keychain, user denied, etc.) so callers never
    overwrite an existing key they could not read.
    """
    names = _sec_error_names()
    query = {
        security_mod.kSecClass: security_mod.kSecClassGenericPassword,
        security_mod.kSecAttrService: service,
        security_mod.kSecAttrAccount: account,
        security_mod.kSecReturnData: True,
        security_mod.kSecMatchLimit: security_mod.kSecMatchLimitOne,
    }
    status, data = security_mod.SecItemCopyMatching(query, None)
    status = int(status)
    if status == 0:
        try:
            raw = bytes(data) if data is not None else b""
        except Exception as exc:  # noqa: BLE001
            raise OSError(f"macOS Keychain 主密钥读取失败：无法转换返回数据（{type(exc).__name__}）。") from exc
        return raw
    if status == names["errSecItemNotFound"]:
        return None
    raise OSError(
        f"macOS Keychain 读取失败（{int(status)} / {_sec_error_name(status, names)}）："
        "无法确认主密钥是否已存在，已停止，不会新建或覆盖既有密钥。"
    )


def _keychain_store_key(security_mod, service: str, account: str, key: bytes) -> None:
    """Store the hex-encoded (64 ASCII chars, same format as `security -w`) key."""
    names = _sec_error_names()
    item = {
        security_mod.kSecClass: security_mod.kSecClassGenericPassword,
        security_mod.kSecAttrService: service,
        security_mod.kSecAttrAccount: account,
        security_mod.kSecValueData: key.hex().encode("ascii"),
    }
    status, _item = security_mod.SecItemAdd(item, None)
    status = int(status)
    if status != 0:
        raise OSError(
            f"macOS Keychain 主密钥写入失败（{int(status)} / {_sec_error_name(status, names)}）。"
        )


def _keychain_delete_key(security_mod, service: str, account: str) -> None:
    try:
        security_mod.SecItemDelete({
            security_mod.kSecClass: security_mod.kSecClassGenericPassword,
            security_mod.kSecAttrService: service,
            security_mod.kSecAttrAccount: account,
        })
    except Exception:
        pass


def _load_or_create_master_key() -> bytes:
    """Return a 32-byte per-user master key stored in macOS Keychain.

    Uses Security.framework directly (SecItemCopyMatching / SecItemAdd) so no
    TTY-attached subprocess is ever spawned. The stored key is read back and
    compared byte-for-byte immediately after creation; a mismatch fails closed.
    """
    global _MEMORY_MASTER_KEY, _MASTER_KEY_CACHE
    with _MASTER_KEY_LOCK:
        if os.environ.get("DICTASCRIPT_KEYCHAIN_BACKEND") == "memory":
            if _MEMORY_MASTER_KEY is None:
                _MEMORY_MASTER_KEY = os.urandom(32)
            return _MEMORY_MASTER_KEY
        if _MASTER_KEY_CACHE is not None:
            return _MASTER_KEY_CACHE
        account = _keychain_account()
        security_mod, _cf = _keychain_security_api()
        raw = _keychain_lookup_key(security_mod, KEYCHAIN_SERVICE, account)
        if raw is not None:
            try:
                key = bytes.fromhex(raw.decode("ascii").strip())
                if len(key) == 32:
                    _MASTER_KEY_CACHE = key
                    return key
            except Exception:
                pass
            # 条目存在但内容不是合法的 32 字节密钥：绝不覆盖（会永久损坏已保存的
            # API Key）。fail-closed 返回错误，让用户自行处理 Keychain 条目。
            raise OSError(
                "macOS Keychain 中的主密钥条目存在但内容无效（不是 32 字节十六进制）。"
                "为避免覆盖既有密钥导致已保存的 API Key 永久不可解密，已停止。"
                "请检查「钥匙串访问」中的 DictaScript.MasterKey.v1 条目。"
            )
        key = os.urandom(32)
        _keychain_store_key(security_mod, KEYCHAIN_SERVICE, account, key)
        readback = _keychain_lookup_key(security_mod, KEYCHAIN_SERVICE, account)
        try:
            readback_key = bytes.fromhex(readback.decode("ascii").strip()) if readback else b""
        except Exception:
            readback_key = b""
        if readback is None or not hmac.compare_digest(readback_key, key):
            try:
                _keychain_delete_key(security_mod, KEYCHAIN_SERVICE, account)
            except Exception:
                pass
            raise OSError(
                "macOS Keychain 主密钥写入后回读不一致，已删除刚写入的条目并停止。"
            )
        _MASTER_KEY_CACHE = key
        return key


def _keystream(master_key: bytes, scope: str, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    scope_bytes = scope.encode("utf-8")
    while len(out) < length:
        msg = b"DictaScript/1:enc:" + scope_bytes + b":" + nonce + counter.to_bytes(4, "big")
        out.extend(hmac.new(master_key, msg, hashlib.sha256).digest())
        counter += 1
    return bytes(out[:length])


def _compute_mac(master_key: bytes, scope: str, nonce: bytes, ciphertext: bytes) -> bytes:
    msg = b"DictaScript/1:mac:" + scope.encode("utf-8") + b":" + nonce + ciphertext
    return hmac.new(master_key, msg, hashlib.sha256).digest()


def keychain_protect(value: str, scope: str) -> str:
    """Encrypt value bound to scope using the current user macOS Keychain key."""
    master = _load_or_create_master_key()
    plaintext = value.encode("utf-8")
    nonce = os.urandom(16)
    stream = _keystream(master, scope, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    mac = _compute_mac(master, scope, nonce, ciphertext)
    blob = nonce + mac + ciphertext
    return KEYCHAIN_PREFIX + base64.b64encode(blob).decode("ascii")


def keychain_unprotect(value: str, scope: str) -> str:
    """Decrypt a keychain: token and verify its scope-bound MAC."""
    if not value.startswith(KEYCHAIN_PREFIX):
        raise ValueError("Expected a protected Keychain value")
    blob = base64.b64decode(value[len(KEYCHAIN_PREFIX):], validate=True)
    if len(blob) < 48:
        raise OSError("Keychain ciphertext truncated")
    nonce = blob[:16]
    mac = blob[16:48]
    ciphertext = blob[48:]
    master = _load_or_create_master_key()
    expected = _compute_mac(master, scope, nonce, ciphertext)
    if not hmac.compare_digest(mac, expected):
        raise OSError("Keychain MAC verification failed (wrong scope or tampered data)")
    stream = _keystream(master, scope, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
    return plaintext.decode("utf-8")


def _lock_path_for(name: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", str(name or "dictascript")).strip("_") or "dictascript"
    try:
        base = get_runtime_dir()
        base.mkdir(parents=True, exist_ok=True)
    except Exception:
        base = Path(tempfile.gettempdir())
    return base / f"{safe}.lock"


def acquire_gui_lock(name: str) -> tuple[bool, str]:
    """Acquire an exclusive non-blocking POSIX flock. Keeps fd alive in-process."""
    lock_path = _lock_path_for(name)
    with _LOCK_GUARD:
        if name in _LOCK_FDS:
            return True, "first instance (already held)"
        fd = -1
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            _LOCK_FDS[name] = fd
            return True, "first instance"
        except BlockingIOError:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            return False, "already running"
        except Exception as exc:  # noqa: BLE001
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            return True, f"single-instance guard unavailable: {type(exc).__name__}: {exc}"


def release_gui_lock(name: str) -> None:
    with _LOCK_GUARD:
        fd = _LOCK_FDS.pop(name, None)
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def notify_existing_app(title: str = "DictaScript") -> bool:
    """Ask macOS to bring an existing DictaScript window forward."""
    safe = str(title or "DictaScript").replace('"', "").replace("\\", "")
    script = (
        f'tell application "System Events" to set frontmost of '
        f'(first process whose name contains "{safe}") to true'
    )
    try:
        res = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            capture_output=True, text=True, timeout=3, check=False,
        )
        return res.returncode == 0
    except Exception:
        return False


def speak_macos(text: str, cancelled: threading.Event, *, voice: str | None = None) -> bool:
    """Speak text via macOS /usr/bin/say, interrupting promptly on cancel."""
    if cancelled.is_set():
        return False
    cmd = ["/usr/bin/say"]
    if voice:
        cmd.extend(["-v", str(voice)])
    cmd.extend(["--", text])
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 120.0
    try:
        while proc.poll() is None:
            if cancelled.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return False
            if time.monotonic() >= deadline:
                proc.terminate()
                raise TimeoutError("本机语音播报超时")
            time.sleep(0.04)
        return proc.returncode == 0 and not cancelled.is_set()
    finally:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


def screen_size() -> tuple[int, int]:
    try:
        import Quartz  # type: ignore
        bounds = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
        w = int(bounds.size.width)
        h = int(bounds.size.height)
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    return 1440, 900


def screens_macos() -> list[dict[str, Any]]:
    """All displays as top-left-origin rects (points), same space as CGEvent/CGWindow.

    Cocoa NSScreen uses a bottom-left origin on the primary display; convert.
    Each item: {"frame": (l, t, r, b), "visible": (l, t, r, b)} where visible
    excludes the menu bar and Dock.
    """
    out: list[dict[str, Any]] = []
    try:
        import Quartz  # type: ignore
        main_h = float(Quartz.CGDisplayBounds(Quartz.CGMainDisplayID()).size.height)
        try:
            from AppKit import NSScreen  # type: ignore
            screens = list(NSScreen.screens() or [])
        except Exception:
            screens = []
        if screens:
            for sc in screens:
                f = sc.frame()
                v = sc.visibleFrame()
                def conv(rc):
                    l = float(rc.origin.x)
                    b = float(rc.origin.y)
                    w = float(rc.size.width)
                    h = float(rc.size.height)
                    top = main_h - (b + h)
                    return (int(round(l)), int(round(top)), int(round(l + w)), int(round(top + h)))
                out.append({"frame": conv(f), "visible": conv(v)})
            return out
        err, ids, count = Quartz.CGGetActiveDisplayList(16, None, None)
        for did in list(ids or [])[: int(count or 0)]:
            bnd = Quartz.CGDisplayBounds(did)
            l, t = int(round(bnd.origin.x)), int(round(bnd.origin.y))
            out.append({"frame": (l, t, l + int(round(bnd.size.width)), t + int(round(bnd.size.height))),
                        "visible": (l, t, l + int(round(bnd.size.width)), t + int(round(bnd.size.height)))})
    except Exception:
        out = []
    return out


def virtual_screen_rect() -> tuple[int, int, int, int]:
    screens = screens_macos()
    if screens:
        left = min(s["frame"][0] for s in screens)
        top = min(s["frame"][1] for s in screens)
        right = max(s["frame"][2] for s in screens)
        bottom = max(s["frame"][3] for s in screens)
        return left, top, right - left, bottom - top
    w, h = screen_size()
    return 0, 0, w, h


def work_area_for_rect(rect: tuple[int, int, int, int] | None) -> tuple[int, int, int, int]:
    """Visible work area of the display that contains most of ``rect`` (or the main display)."""
    screens = screens_macos()
    if not screens:
        w, h = screen_size()
        return 0, 0, w, h
    best = screens[0]
    if rect:
        x, y, w, h = rect
        def overlap(s):
            l, t, r, b = s["frame"]
            return max(0, min(x + w, r) - max(x, l)) * max(0, min(y + h, b) - max(y, t))
        best = max(screens, key=overlap)
        if overlap(best) == 0:
            cx, cy = x + w / 2, y + h / 2
            def dist(s):
                l, t, r, b = s["frame"]
                dx = max(l - cx, 0, cx - r)
                dy = max(t - cy, 0, cy - b)
                return dx * dx + dy * dy
            best = min(screens, key=dist)
    return tuple(best["visible"])  # type: ignore[return-value]


def cursor_pos() -> tuple[int, int]:
    try:
        import Quartz  # type: ignore
        ev = Quartz.CGEventCreate(None)
        pt = Quartz.CGEventGetLocation(ev)
        return int(round(pt.x)), int(round(pt.y))
    except Exception:
        return 0, 0


def _utf8_env() -> dict[str, str]:
    """Environment that makes pbcopy/pbpaste treat bytes as UTF-8.

    They pick the encoding from the locale variables. An app opened from Finder
    or the Dock has none, so Chinese text would be stored as mojibake, and reading
    it back through the same wrong encoding would still look correct.
    """
    return {**os.environ, "LC_ALL": "en_US.UTF-8"}


def clipboard_get() -> str:
    """Clipboard text ("" when there is none). Raises OSError if it cannot be read."""
    res = subprocess.run(
        ["/usr/bin/pbpaste"],
        capture_output=True, timeout=5, check=False, env=_utf8_env(),
    )
    if res.returncode != 0:
        raise OSError(f"pbpaste failed ({res.returncode})")
    return res.stdout.decode("utf-8", errors="replace")


def clipboard_set(text: str) -> bool:
    res = subprocess.run(
        ["/usr/bin/pbcopy"],
        input=str(text).encode("utf-8", errors="replace"),
        capture_output=True, timeout=5, check=False, env=_utf8_env(),
    )
    return res.returncode == 0


def screenshot_to_file(path: str | Path, region: tuple[int, int, int, int] | None = None) -> bool:
    cmd = ["/usr/sbin/screencapture", "-x"]
    if region is not None:
        x, y, w, h = (int(v) for v in region)
        cmd.extend(["-R", f"{x},{y},{w},{h}"])
    cmd.append(str(path))
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    return res.returncode == 0 and Path(path).is_file()


def list_windows() -> list[dict[str, Any]]:
    windows: list[dict[str, Any]] = []
    try:
        import Quartz  # type: ignore
        opts = (
            Quartz.kCGWindowListOptionOnScreenOnly
            | Quartz.kCGWindowListExcludeDesktopElements
        )
        info_list = Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or []
        for item in info_list:
            layer = int(item.get("kCGWindowLayer", 0) or 0)
            if layer != 0:
                continue
            bounds = item.get("kCGWindowBounds") or {}
            w = int(bounds.get("Width", 0) or 0)
            h = int(bounds.get("Height", 0) or 0)
            if w <= 0 or h <= 0:
                continue
            owner = str(item.get("kCGWindowOwnerName") or "")
            name = str(item.get("kCGWindowName") or "")
            title = name or owner
            x = int(bounds.get("X", 0) or 0)
            y = int(bounds.get("Y", 0) or 0)
            windows.append({
                "hwnd": int(item.get("kCGWindowNumber", 0) or 0),
                "pid": int(item.get("kCGWindowOwnerPID", 0) or 0),
                "process": owner,
                "title": title,
                "rect": [x, y, x + w, y + h],
            })
    except Exception:
        pass
    return windows


def activate_pid(pid: int) -> bool:
    """Bring the application with ``pid`` to the front (AppKit)."""
    try:
        from AppKit import NSRunningApplication, NSApplicationActivateIgnoringOtherApps  # type: ignore
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
        if app is None:
            return False
        return bool(app.activateWithOptions_(NSApplicationActivateIgnoringOtherApps))
    except Exception:
        return False


def active_window() -> dict[str, Any]:
    script = (
        'tell application "System Events"\n'
        '  set p to first process whose frontmost is true\n'
        '  set pname to name of p\n'
        '  set wname to ""\n'
        '  try\n'
        '    set wname to name of front window of p\n'
        '  end try\n'
        '  return pname & "||" & wname\n'
        'end tell'
    )
    try:
        res = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            capture_output=True, text=True, timeout=3, check=False,
        )
        if res.returncode == 0 and "||" in res.stdout:
            proc, title = res.stdout.strip().split("||", 1)
            return {"process": proc, "title": title or proc, "hwnd": 0}
    except Exception:
        pass
    return {"process": "", "title": "", "hwnd": 0}


def list_processes() -> list[dict[str, Any]]:
    procs: list[dict[str, Any]] = []
    try:
        res = subprocess.run(
            ["/bin/ps", "-axo", "pid=,comm="],
            capture_output=True, text=True, timeout=5, check=False,
        )
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    procs.append({"pid": int(parts[0]), "name": Path(parts[1]).name, "command": parts[1]})
    except Exception:
        pass
    return procs


def open_target(target: str) -> bool:
    res = subprocess.run(
        ["/usr/bin/open", "--", str(target)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    return res.returncode == 0


def open_app(app_name: str) -> bool:
    res = subprocess.run(
        ["/usr/bin/open", "-a", str(app_name), "--"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    return res.returncode == 0


def mouse_click(x: int, y: int, *, button: str = "left", clicks: int = 1) -> bool:
    try:
        import Quartz  # type: ignore
        btn_map = {
            "left": (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGMouseButtonLeft),
            "right": (Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGMouseButtonRight),
            "middle": (Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGMouseButtonCenter),
        }
        down_t, up_t, btn = btn_map.get(button, btn_map["left"])
        pt = (float(x), float(y))
        for i in range(1, max(1, int(clicks)) + 1):
            ev_down = Quartz.CGEventCreateMouseEvent(None, down_t, pt, btn)
            ev_up = Quartz.CGEventCreateMouseEvent(None, up_t, pt, btn)
            Quartz.CGEventSetIntegerValueField(ev_down, Quartz.kCGMouseEventClickState, i)
            Quartz.CGEventSetIntegerValueField(ev_up, Quartz.kCGMouseEventClickState, i)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_down)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev_up)
        return True
    except Exception:
        return False


def unsupported_error(feature: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": f"{feature} 仅支持 Windows，当前 macOS 环境未启用该 Windows 专有接口。",
        "platform": sys.platform,
        "unsupported_on_macos": True,
    }


def is_redirected_path(path: Path, *, strict: bool = False) -> bool:
    """Return True if path contains a symlink other than macOS root /var,/tmp,/etc -> /private/*."""
    abs_p = Path(path).absolute()
    res_p = abs_p.resolve(strict=strict)
    if abs_p == res_p:
        return False
    s_abs = str(abs_p)
    for prefix in ("/var/", "/tmp/", "/etc/"):
        if s_abs.startswith(prefix) and str(res_p) == "/private" + s_abs:
            return False
    if s_abs in ("/var", "/tmp", "/etc") and str(res_p) == "/private" + s_abs:
        return False
    return True


def forget_cached_master_key() -> None:
    """Drop the in-process master-key cache (does not touch the Keychain item)."""
    global _MASTER_KEY_CACHE, _MEMORY_MASTER_KEY
    with _MASTER_KEY_LOCK:
        _MASTER_KEY_CACHE = None
        _MEMORY_MASTER_KEY = None
