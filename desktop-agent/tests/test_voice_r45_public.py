"""Synthetic HTTP transcripts only. Never resolve a name or open a socket."""
import io
from pathlib import Path
import socket
import ssl
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import product_public as public


URL = 'https://shop.example.com/products/tea-cup'
IP = '93.184.216.34'
HTML = '<title>茶杯</title>'


def answer(ip):
    addr = (ip, 443, 0, 0) if ':' in ip else (ip, 443)
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    return family, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', addr


class Fetch(unittest.TestCase):
    def setUp(self):
        self.dns = self.enterContext(patch.object(socket, 'getaddrinfo', return_value=[answer(IP)]))
        self.sock = self.enterContext(patch.object(socket, 'socket'))
        self.context = self.enterContext(patch.object(ssl, 'SSLContext'))
        self.tcp = self.sock.return_value.__enter__.return_value
        self.wrap = self.context.return_value.wrap_socket
        self.tls = self.wrap.return_value.__enter__.return_value
        self.tls.recv_into.side_effect = self.receive
        self.reply()

    def reply(self, body=HTML.encode(), status=200, headers='', mime='text/html; charset=UTF-8'):
        head = f'HTTP/1.1 {status} Test\r\nContent-Type: {mime}\r\n{headers}\r\n'
        self.stream = io.BytesIO(head.encode() + body)

    def receive(self, buf, size):
        return self.stream.readinto(memoryview(buf)[:size])

    def fetch(self, stop=lambda: False, seconds=5):
        return public.fetch(URL, stop, deadline=time.monotonic() + seconds)

    def test_pinned_one_shot_and_no_ambient_credentials(self):
        self.reply(headers='Set-Cookie: internal=synthetic\r\n')
        self.assertEqual(self.fetch(), (HTML, ''))
        self.dns.assert_called_once_with('shop.example.com.', 443, socket.AF_UNSPEC,
                                         socket.SOCK_STREAM, socket.IPPROTO_TCP)
        self.sock.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        self.tcp.connect.assert_called_once_with((IP, 443))
        self.context.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        self.context.return_value.load_default_certs.assert_called_once_with()
        self.wrap.assert_called_once_with(self.tcp, server_hostname='shop.example.com',
                                          suppress_ragged_eofs=False)
        self.tls.sendall.assert_called_once_with(
            b'GET /products/tea-cup HTTP/1.1\r\nHost: shop.example.com\r\nAccept: text/html\r\n'
            b'Accept-Encoding: identity\r\nConnection: close\r\n\r\n')
        self.wrap.return_value.__exit__.assert_called_once()
        self.sock.return_value.__exit__.assert_called_once()

    def test_public_ipv6_is_pinned_too(self):
        ip = '2606:4700:4700::1111'
        self.dns.return_value = [answer(ip), answer(IP)]
        self.assertEqual(self.fetch(), (HTML, ''))
        self.tcp.connect.assert_called_once_with((ip, 443))

    def test_requires_already_canonical_product_before_dns(self):
        for url in (URL + '?ref=abc', URL + '#foo', URL.replace('.com/', '.com:443/'),
                    URL.replace('https:', 'http:'), URL.replace('tea-cup', 'checkout')):
            self.assertEqual(public.fetch(url, lambda: False, deadline=time.monotonic() + 2), ('', 'E_URL'))
        self.dns.assert_not_called()

    def test_one_unsafe_address_in_any_position_blocks_the_entire_set(self):
        for bad in ('127.0.0.1', '10.0.1.2', '169.254.169.254', '100.64.0.1', '0.0.0.0', '224.0.0.1',
                    '192.0.0.9', '192.88.99.1', '192.0.2.1', '198.18.0.1', '240.0.0.1', '168.63.129.16',
                    '::', '::1', '::ffff:93.184.216.34', '64:ff9b::a00:1', '64:ff9b:1::1', '2001::1',
                    '2001:db8::1', '2002:7f00:1::', '3fff::1', 'fec0::1', 'fd00::1', 'fe80::1%2',
                    'ff02::1', '2606:4700:1:1:0:5efe:7f00:1', 'not-an-address'):
            with self.subTest(ip=bad):
                self.dns.return_value = [answer(IP), answer(bad)]
                self.assertEqual(self.fetch(), ('', 'E_UNSAFE_ADDRESS'))
        self.sock.assert_not_called()

    def test_no_retry_or_error_detail(self):
        self.dns.return_value = [answer(IP), answer('93.184.216.35')]
        self.tcp.connect.side_effect = OSError('synthetic exception text')
        self.assertEqual(self.fetch(), ('', 'E_NETWORK'))
        self.tcp.connect.assert_called_once()
        self.tls.sendall.assert_not_called()

    def test_certificate_failure_never_sends(self):
        self.wrap.side_effect = ssl.SSLCertVerificationError('synthetic')
        self.assertEqual(self.fetch(), ('', 'E_TLS'))
        self.tls.sendall.assert_not_called()

    def test_no_redirect_or_challenge_followup(self):
        for status, headers, code in ((301, 'Location: /products/other\r\n', 'E_REDIRECT'),
                                      (302, 'Location: /login\r\n', 'E_LOGIN'), (401, '', 'E_LOGIN'),
                                      (407, '', 'E_LOGIN'), (403, '', 'E_FORBIDDEN'), (429, '', 'E_RATE_LIMIT'),
                                      (200, 'WWW-Authenticate: Basic\r\n', 'E_LOGIN'), (500, '', 'E_HTTP'),
                                      (206, '', 'E_HTTP'), (204, '', 'E_HTTP')):
            with self.subTest(status=status):
                self.reply(status=status, headers=headers)
                self.tls.sendall.reset_mock()
                self.assertEqual(self.fetch(), ('', code))
                self.tls.sendall.assert_called_once()
                self.assertEqual(code in public.STOP_CODES, code not in ('E_HTTP', 'E_REDIRECT'))

    def test_strict_response_type_charset_and_framing(self):
        for mime, extra, data, code in (
            ('text/plain', '', b'abc', 'E_CONTENT_TYPE'), ('text/html; charset=utf-7', '', b'x', 'E_ENCODING'),
            ('text/html', '', b'\xff', 'E_ENCODING'), ('text/html', 'Content-Encoding: gzip\r\n', b'x', 'E_ENCODING'),
            ('text/html', 'Transfer-Encoding: deflate\r\n', b'x', 'E_ENCODING'),
            ('text/html', 'Content-Type: text/html\r\n', b'x', 'E_HTTP'),
            ('text/html', 'Content-Length: 4\r\n', b'x', 'E_HTTP'),
            ('text/html', 'Content-Length: 1\r\nTransfer-Encoding: chunked\r\n', b'x', 'E_HTTP'),
            ('text/html', 'Transfer-Encoding: chunked\r\n', b'2\r\nx', 'E_HTTP'),
            ('text/html', 'Content-Length: 1048577\r\n', b'x', 'E_SIZE'),
            ('text/html', '', b'x' * 1048577, 'E_SIZE')):
            with self.subTest(mime=mime, extra=extra):
                self.reply(data, mime=mime, headers=extra)
                self.assertEqual(self.fetch(), ('', code))
        self.reply(HTML.encode('gbk'), mime='text/html; charset="GBK"')
        self.assertEqual(self.fetch(), (HTML, ''))
        self.reply(b'1\r\nx\r\n0\r\n\r\n', headers='Transfer-Encoding: chunked\r\n')
        self.assertEqual(self.fetch(), ('x', ''))
        self.reply(b'x' * 1048576)
        self.assertEqual(self.fetch(), ('x' * 1048576, ''))

    def test_deadline_and_stop_before_dns_and_before_send(self):
        self.assertEqual(self.fetch(seconds=0), ('', 'E_TIMEOUT'))
        self.assertEqual(self.fetch(lambda: True), ('', 'E_STOPPED'))
        self.assertEqual(self.fetch(lambda: 1 / 0), ('', 'E_STOPPED'))
        self.dns.assert_not_called()
        self.assertEqual(self.fetch(lambda: self.wrap.called), ('', 'E_STOPPED'))
        self.tls.sendall.assert_not_called()

    def test_slow_dns_cannot_connect_later(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()

        def blocked(*args):
            entered.set()
            release.wait(2)
            finished.set()
            return [answer(IP)]

        self.dns.side_effect = blocked
        try:
            self.assertEqual(self.fetch(seconds=.15), ('', 'E_TIMEOUT'))
            self.assertTrue(entered.is_set())
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(1))
        self.sock.assert_not_called()

    def test_trickled_headers_and_body_cannot_extend_deadline(self):
        now = [0.]

        def drip(buf, size):
            now[0] += .2
            return self.receive(buf, 1)

        self.tls.recv_into.side_effect = drip
        with patch.object(public.time, 'monotonic', side_effect=lambda: now[0]):
            self.assertEqual(self.fetch(seconds=1), ('', 'E_TIMEOUT'))
        self.reply(b'x' * 20000)
        self.tls.recv_into.reset_mock()
        self.tls.recv_into.side_effect = self.receive
        self.assertEqual(self.fetch(lambda: self.tls.recv_into.call_count >= 2), ('', 'E_STOPPED'))


if __name__ == '__main__':
    unittest.main()
