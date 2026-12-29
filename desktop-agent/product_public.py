"""One anonymous HTTPS GET for an already reviewed, canonical product URL."""
from __future__ import annotations

import http.client
import io
import ipaddress
import math
import re
import socket
import ssl
import threading
import time
from urllib.parse import unquote, urlsplit

import product_links


STOP_CODES = frozenset({'E_STOPPED', 'E_TIMEOUT', 'E_LOGIN', 'E_FORBIDDEN', 'E_RATE_LIMIT',
                        'E_UNSAFE_ADDRESS', 'E_URL', 'E_TLS'})
_MAX = 1 << 20
_DNS_SLOTS = threading.BoundedSemaphore(4)
_V4_DENY = tuple(map(ipaddress.ip_network, ('192.0.0.0/24', '192.88.99.0/24', '168.63.129.16/32')))
_V6_GLOBAL = ipaddress.ip_network('2000::/3')
_V6_DENY = tuple(map(ipaddress.ip_network, ('2001::/23', '2002::/16', '3fff::/20')))


class _Refuse(Exception):
    pass


def _resolve(host, remaining):
    # getaddrinfo has no portable timeout. Only DNS may outlive this call;
    # the worker never receives the request, a socket, or a continuation.
    end = time.monotonic() + min(2., remaining())
    answers, done = [], threading.Event()

    def lookup():
        try:
            if not done.is_set() and time.monotonic() < end:
                answers.extend(socket.getaddrinfo(host + '.', 443, socket.AF_UNSPEC,
                                                  socket.SOCK_STREAM, socket.IPPROTO_TCP))
        except Exception:
            answers.clear()
        finally:
            _DNS_SLOTS.release()
            done.set()

    if not _DNS_SLOTS.acquire(blocking=False):
        raise _Refuse('E_TIMEOUT')
    try:
        threading.Thread(target=lookup, daemon=True).start()
    except Exception:
        _DNS_SLOTS.release()
        raise
    try:
        while True:
            remaining()
            left = end - time.monotonic()
            if left <= 0:
                raise _Refuse('E_TIMEOUT')
            if done.is_set():
                break
            done.wait(min(.05, left))
    finally:
        done.set()
    if not answers:
        raise _Refuse('E_NETWORK')
    first = None
    for family, kind, proto, _, addr in answers:
        try:
            ip = ipaddress.ip_address(addr[0])
        except ValueError:
            raise _Refuse('E_UNSAFE_ADDRESS') from None
        if (kind != socket.SOCK_STREAM or proto != socket.IPPROTO_TCP or addr[1] != 443
                or not ip.is_global or ip.is_reserved or ip.is_multicast or '%' in addr[0]):
            raise _Refuse('E_UNSAFE_ADDRESS')
        if ip.version == 4:
            unsafe = family != socket.AF_INET or any(ip in net for net in _V4_DENY)
        else:
            # Exclude transition ranges (including NAT64, Teredo, 6to4), ISATAP and scope IDs.
            unsafe = (family != socket.AF_INET6 or addr[2:] != (0, 0) or ip not in _V6_GLOBAL
                      or any(ip in net for net in _V6_DENY)
                      or ip.packed[8:12] in (b'\0\0\x5e\xfe', b'\x02\0\x5e\xfe'))
        if unsafe:
            raise _Refuse('E_UNSAFE_ADDRESS')
        if first is None:
            first = family, str(ip)
    return first


class _Reader(io.RawIOBase):
    """Check every underlying read, even within a trickled header or chunk."""

    def __init__(self, sock, remaining):
        self.sock, self.remaining = sock, remaining
        self.budget = _MAX + 65536  # Also bound framing, interim responses and trailers.

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readable(self):
        return True

    def readinto(self, buf):
        if self.budget <= 0:
            raise _Refuse('E_SIZE')
        self.sock.settimeout(min(1., self.remaining()))
        n = self.sock.recv_into(buf, min(len(buf), self.budget))
        self.budget -= n
        return n


def _decode(response):
    status, headers = response.status, response.headers
    if status == 403:
        raise _Refuse('E_FORBIDDEN')
    if status == 429:
        raise _Refuse('E_RATE_LIMIT')
    if status in (401, 407, 511) or 'WWW-Authenticate' in headers:
        raise _Refuse('E_LOGIN')
    if 300 <= status < 400:
        location = unquote(headers.get('Location', ''))
        if re.search(r'login|log-in|sign[-_]?in|auth|captcha|verify|登录|验证', location, re.I):
            raise _Refuse('E_LOGIN')
        raise _Refuse('E_REDIRECT')
    if not 200 <= status < 300 or status in (204, 205, 206) or 'Content-Range' in headers or headers.defects:
        raise _Refuse('E_HTTP')

    def field(name, default=''):
        values = headers.get_all(name, [default])
        if len(values) != 1:
            raise _Refuse('E_HTTP')
        return values[0].strip().lower()

    transfer = field('Transfer-Encoding')
    if transfer not in ('', 'chunked') or field('Content-Encoding', 'identity') != 'identity':
        raise _Refuse('E_ENCODING')
    length = field('Content-Length')
    if 'Content-Length' in headers:
        if transfer or not re.fullmatch(r'[0-9]+', length):
            raise _Refuse('E_HTTP')
        if len(length) > 10 or int(length) > _MAX:
            raise _Refuse('E_SIZE')
    mime = re.fullmatch(r'text/html(?:[ \t]*;[ \t]*charset[ \t]*=[ \t]*("?)([a-z0-9._-]+)\1)?',
                        field('Content-Type'))
    if not mime:
        raise _Refuse('E_CONTENT_TYPE')
    charset = mime[2] or 'utf-8'
    if charset not in ('utf-8', 'utf8', 'us-ascii', 'gb2312', 'gbk', 'gb18030', 'big5'):
        raise _Refuse('E_ENCODING')
    data = response.read(_MAX + 1)
    if len(data) > _MAX:
        raise _Refuse('E_SIZE')
    if not data or (length and len(data) != int(length)):
        raise _Refuse('E_HTTP')
    if b'\0' in data:
        raise _Refuse('E_ENCODING')
    return data.decode('utf-8-sig' if charset in ('utf-8', 'utf8') else charset, 'strict')


def fetch(url: str, stop, *, deadline: float) -> tuple[str, str]:
    """Fetch once before the absolute monotonic deadline; never expose exceptions."""
    def remaining():
        try:
            cancelled = bool(stop())
        except Exception:
            cancelled = True
        if cancelled:
            raise _Refuse('E_STOPPED')
        left = end - time.monotonic()
        if left <= 0:
            raise _Refuse('E_TIMEOUT')
        return left

    try:
        if not math.isfinite(deadline):
            raise _Refuse('E_TIMEOUT')
        end = min(deadline, time.monotonic() + 8.)
        remaining()
        if not isinstance(url, str) or not url or product_links.normalize(url, url) != url:
            raise _Refuse('E_URL')
        parts = urlsplit(url)
        host = parts.hostname
        if parts.scheme != 'https' or not host or parts.netloc != host or parts.fragment:
            raise _Refuse('E_URL')
        target = parts.path + ('?' + parts.query if parts.query else '')
        request = (f'GET {target} HTTP/1.1\r\nHost: {host}\r\nAccept: text/html\r\n'
                   'Accept-Encoding: identity\r\nConnection: close\r\n\r\n').encode('ascii')
        family, ip = _resolve(host, remaining)
        remaining()
        # PROTOCOL_TLS_CLIENT verifies both chain and hostname. Unlike
        # create_default_context this does not enable SSLKEYLOGFILE logging.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_default_certs()
        with socket.socket(family, socket.SOCK_STREAM, socket.IPPROTO_TCP) as tcp:
            tcp.settimeout(min(2., remaining()))
            tcp.connect((ip, 443))
            tcp.settimeout(min(2., remaining()))
            with ctx.wrap_socket(tcp, server_hostname=host, suppress_ragged_eofs=False) as tls:
                tls.settimeout(min(1., remaining()))
                tls.sendall(request)
                with http.client.HTTPResponse(_Reader(tls, remaining)) as response:
                    response.begin()
                    html = _decode(response)
        remaining()
        return html, ''
    except _Refuse as exc:
        return '', exc.args[0]
    except TimeoutError:
        return '', 'E_TIMEOUT'
    except ssl.SSLError:
        return '', 'E_TLS'
    except UnicodeDecodeError:
        return '', 'E_ENCODING'
    except http.client.HTTPException:
        return '', 'E_HTTP'
    except Exception:
        return '', 'E_NETWORK'
