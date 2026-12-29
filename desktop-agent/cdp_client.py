"""Minimal pure-stdlib loopback CDP client over RFC6455 WebSocket.

Only connects to ws://127.0.0.1:<port>/... endpoints belonging to a dedicated
Edge instance launched with an isolated --user-data-dir.
"""
from __future__ import annotations

import base64
from collections import deque
import hashlib
import json
import os
import socket
import struct
import threading
import time
from typing import Any, Callable
import urllib.parse

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_FRAME_BYTES = 32 * 1024 * 1024


class CdpError(RuntimeError):
    def __init__(self, code: Any, message: str):
        self.code = code
        self.message = str(message)
        super().__init__(f"CDP error {code}: {self.message}")


class WebSocketClient:
    """Small RFC6455 client for loopback text frames (masked sends, ping/pong, close)."""

    def __init__(self, url: str, *, timeout: float = 10.0):
        pu = urllib.parse.urlparse(url)
        if pu.scheme != "ws" or pu.hostname != "127.0.0.1" or not pu.port:
            raise CdpError("E_WS_ORIGIN", "只接受 ws://127.0.0.1:<port>/ 的回环 WebSocket 地址")
        self.url = url
        self.sock = socket.create_connection(("127.0.0.1", pu.port), timeout=timeout)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._send_lock = threading.Lock()
        self._closed = False
        path = pu.path or "/"
        if pu.query:
            path += "?" + pu.query
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{pu.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: http://127.0.0.1\r\n\r\n"
        ).encode("ascii")
        self.sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                self.sock.close()
                raise CdpError("E_WS_HANDSHAKE", "WebSocket 握手连接被关闭")
            buf += chunk
            if len(buf) > 65536:
                self.sock.close()
                raise CdpError("E_WS_HANDSHAKE", "WebSocket 握手响应过大")
        header_blob = buf.split(b"\r\n\r\n", 1)[0].decode("latin1")
        lines = header_blob.split("\r\n")
        if len(lines[0].split()) < 2 or lines[0].split()[1] != "101":
            self.sock.close()
            raise CdpError("E_WS_HANDSHAKE", f"WebSocket 握手状态异常: {lines[0][:80]}")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        expect = base64.b64encode(hashlib.sha1((key + WS_GUID).encode("ascii")).digest()).decode("ascii")
        if headers.get("sec-websocket-accept") != expect:
            self.sock.close()
            raise CdpError("E_WS_HANDSHAKE", "WebSocket Sec-WebSocket-Accept 校验失败")
        self.sock.settimeout(1.0)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        with self._send_lock:
            if self._closed:
                raise CdpError("E_WS_CLOSED", "WebSocket 已关闭")
            n = len(payload)
            head = bytearray([0x80 | (opcode & 0x0F)])
            if n < 126:
                head.append(0x80 | n)
            elif n < 65536:
                head.append(0x80 | 126)
                head.extend(struct.pack("!H", n))
            else:
                head.append(0x80 | 127)
                head.extend(struct.pack("!Q", n))
            mask = os.urandom(4)
            head.extend(mask)
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            try:
                self.sock.sendall(bytes(head) + masked)
            except OSError as exc:
                raise CdpError("E_WS_SEND", f"WebSocket 发送失败: {type(exc).__name__}") from None

    def send_text(self, text: str) -> None:
        self._send_frame(1, text.encode("utf-8"))

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            if self._closed:
                raise CdpError("E_WS_CLOSED", "WebSocket 已关闭")
            try:
                chunk = self.sock.recv(n - len(out))
            except TimeoutError:
                continue
            except OSError:
                if self._closed:
                    raise CdpError("E_WS_CLOSED", "WebSocket 已关闭") from None
                raise
            if not chunk:
                raise CdpError("E_WS_CLOSED", "WebSocket 对端关闭")
            out.extend(chunk)
        return bytes(out)

    def read_message(self) -> str:
        """Blocking (with 1s internal timeout loops) read of one complete text message."""
        msg_opcode = None
        parts: list[bytes] = []
        total = 0
        while True:
            b1, b2 = self._recv_exact(2)
            fin = bool(b1 & 0x80)
            opcode = b1 & 0x0F
            masked = bool(b2 & 0x80)
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if length > MAX_FRAME_BYTES:
                raise CdpError("E_WS_FRAME_TOO_LARGE", "WebSocket 帧超过 32 MiB 上限")
            mask_key = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(length) if length else b""
            if masked:
                payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
            if opcode == 8:  # close
                try:
                    self._send_frame(8, payload[:125])
                except Exception:
                    pass
                self._closed = True
                raise CdpError("E_WS_CLOSED", "WebSocket 收到 close 帧")
            if opcode == 9:  # ping -> pong
                self._send_frame(10, payload)
                continue
            if opcode == 10:  # pong
                continue
            if opcode in (1, 2):
                msg_opcode = opcode
                parts = [payload]
                total = len(payload)
            elif opcode == 0 and msg_opcode is not None:
                parts.append(payload)
                total += len(payload)
            else:
                continue
            if total > MAX_FRAME_BYTES:
                raise CdpError("E_WS_MESSAGE_TOO_LARGE", "WebSocket 消息超过 32 MiB 上限")
            if fin:
                data = b"".join(parts)
                msg_opcode = None
                parts = []
                return data.decode("utf-8", errors="replace")

    def close(self) -> None:
        if self._closed:
            try:
                self.sock.close()
            except OSError:
                pass
            return
        try:
            self._send_frame(8, b"")
        except Exception:
            pass
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class CdpBrowserConnection:
    """Browser-level CDP connection with background reader and per-request dispatch."""

    def __init__(self, ws_url: str):
        self._ws = WebSocketClient(ws_url)
        self._lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, tuple[threading.Event, dict[str, Any]]] = {}
        self._closed = threading.Event()
        self._reader_thread = threading.Thread(target=self._reader_loop, name="ds-cdp-reader", daemon=True)
        self.events: deque[dict[str, Any]] = deque(maxlen=500)
        self.event_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._reader_thread.start()

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def _reader_loop(self) -> None:
        try:
            while not self._closed.is_set():
                try:
                    raw = self._ws.read_message()
                except CdpError:
                    break
                except Exception:
                    if self._closed.is_set():
                        break
                    time.sleep(0.05)
                    continue
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                mid = msg.get("id")
                if isinstance(mid, int):
                    with self._lock:
                        entry = self._pending.pop(mid, None)
                    if entry is not None:
                        entry[1]["response"] = msg
                        entry[0].set()
                else:
                    self.events.append(msg)
                    for cb in list(self.event_listeners):
                        try:
                            cb(msg)
                        except Exception:
                            pass
        finally:
            self._closed.set()
            with self._lock:
                pending = list(self._pending.values())
                self._pending.clear()
            for ev, slot in pending:
                slot["error"] = {"code": "E_WS_CLOSED", "message": "CDP WebSocket 连接已断开"}
                ev.set()

    def call(self, method: str, params: dict[str, Any] | None = None, *,
             session_id: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
        if self._closed.is_set():
            raise CdpError("E_CDP_CLOSED", "CDP 连接已关闭")
        with self._lock:
            mid = self._next_id
            self._next_id += 1
            ev = threading.Event()
            slot: dict[str, Any] = {}
            self._pending[mid] = (ev, slot)
        payload: dict[str, Any] = {"id": mid, "method": method, "params": params or {}}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._ws.send_text(json.dumps(payload, ensure_ascii=False))
        except Exception as exc:
            with self._lock:
                self._pending.pop(mid, None)
            raise CdpError("E_CDP_SEND", f"CDP 命令发送失败: {method} ({type(exc).__name__})") from None
        if not ev.wait(max(0.05, float(timeout))):
            with self._lock:
                self._pending.pop(mid, None)
            raise CdpError("E_CDP_TIMEOUT", f"CDP 命令超时: {method}")
        if "error" in slot:
            err = slot["error"]
            raise CdpError(err.get("code", "E_CDP"), err.get("message", "CDP 调用失败"))
        resp = slot.get("response") or {}
        if "error" in resp:
            err = resp["error"] or {}
            raise CdpError(err.get("code", -32000), err.get("message", "CDP 返回错误"))
        return resp.get("result") or {}

    def close(self) -> None:
        if not self._closed.is_set():
            try:
                self.call("Browser.close", timeout=1.5)
            except Exception:
                pass
        self._closed.set()
        self._ws.close()
        if self._reader_thread.is_alive():
            self._reader_thread.join(timeout=2.0)
