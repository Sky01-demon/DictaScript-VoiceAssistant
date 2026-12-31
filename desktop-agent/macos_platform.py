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


def _load_or_create_master_key() -> bytes:
    """Return a 32-byte per-user master key stored in macOS Keychain."""
    global _MEMORY_MASTER_KEY, _MASTER_KEY_CACHE
    with _MASTER_KEY_LOCK:
        if os.environ.get("DICTASCRIPT_KEYCHAIN_BACKEND") == "memory":
            if _MEMORY_MASTER_KEY is None:
                _MEMORY_MASTER_KEY = os.urandom(32)
            return _MEMORY_MASTER_KEY
        if _MASTER_KEY_CACHE is not None:
            return _MASTER_KEY_CACHE
        account = _keychain_account()
        find = subprocess.run(
            ["/usr/bin/security", "find-generic-password",
             "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if find.returncode == 0:
            raw_hex = find.stdout.strip()
            try:
                key = bytes.fromhex(raw_hex)
                if len(key) == 32:
                    _MASTER_KEY_CACHE = key
                    return key
            except ValueError:
                pass
            # 条目存在但内容不是合法的 32 字节密钥：绝不覆盖（会永久损坏已保存的
            # API Key）。fail-closed 返回错误，让用户自行处理 Keychain 条目。
            raise OSError(
                "macOS Keychain 中的主密钥条目存在但内容无效（不是 32 字节十六进制）。"
                "为避免覆盖既有密钥导致已保存的 API Key 永久不可解密，已停止。"
                "请检查「钥匙串访问」中的 DictaScript.MasterKey.v1 条目。"
            )
        if find.returncode != 44:
            # 除「item not found」(44) 之外的失败（锁定、用户拒绝、钥匙串不可用）
            # 也可能掩盖一个已存在的密钥 —— 绝不能因此新建并覆盖。
            raise OSError(
                f"macOS Keychain 读取失败 ({find.returncode}): "
                f"{(find.stderr or '').strip()[:160]}"
            )
        key = os.urandom(32)
        # 主密钥不进 argv（ps 可见）：-w 不带值时 security 从 stdin 读，
        # 要求输入两次（password + retype）。
        _hex = key.hex()
        add = subprocess.run(
            ["/usr/bin/security", "add-generic-password",
             "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
            input=f"{_hex}\n{_hex}\n",
            capture_output=True, text=True, timeout=10, check=False,
        )
        if add.returncode != 0:
            raise OSError(
                f"macOS Keychain operation failed ({add.returncode}): "
                f"{(add.stderr or '').strip()[:160]}"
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


def virtual_screen_rect() -> tuple[int, int, int, int]:
    w, h = screen_size()
    return 0, 0, w, h


def cursor_pos() -> tuple[int, int]:
    try:
        import Quartz  # type: ignore
        ev = Quartz.CGEventCreate(None)
        pt = Quartz.CGEventGetLocation(ev)
        return int(round(pt.x)), int(round(pt.y))
    except Exception:
        return 0, 0


def clipboard_get() -> str:
    res = subprocess.run(
        ["/usr/bin/pbpaste"],
        capture_output=True, text=True, timeout=5, check=False,
    )
    return res.stdout if res.returncode == 0 else ""


def clipboard_set(text: str) -> bool:
    res = subprocess.run(
        ["/usr/bin/pbcopy"],
        input=str(text), text=True, capture_output=True, timeout=5, check=False,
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
