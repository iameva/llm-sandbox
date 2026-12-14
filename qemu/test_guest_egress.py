"""Transparent egress pieces, without root, nftables or a VM."""
import ipaddress
from pathlib import Path
import socket
import socketserver
import struct
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qemu import guest_egress
from qemu.guest_egress import (Names, RelayServer, dns_reply, open_tunnel, original_destination,
                               use_local_dns, PLACEHOLDERS, RELAY_PORT, RULES)


def query(name, kind=1, ident=0x1234, flags=0x0100, labels=None):
    labels = labels if labels is not None else [part.encode() for part in name.split('.') if part]
    qname = b''.join(bytes([len(label)])+label for label in labels)+b'\x00'
    return struct.pack('!HHHHHH', ident, flags, 1, 0, 0, 0)+qname+struct.pack('!HH', kind, 1)


def header(reply):
    return struct.unpack('!HHHHHH', reply[:12])


class NamesTests(unittest.TestCase):
    def test_each_name_keeps_one_placeholder_and_maps_back(self):
        names = Names()
        first, second = names.address('api.example.com'), names.address('other.example.com')
        self.assertNotEqual(first, second)
        self.assertEqual(names.address('api.example.com'), first)
        self.assertIn(first, PLACEHOLDERS)
        self.assertEqual(names.name(str(first)), 'api.example.com')
        self.assertIsNone(names.name('198.19.255.1'))
        self.assertIsNone(names.name('not an address'))

    def test_skips_zero_and_broadcast_looking_addresses_and_runs_out(self):
        names = Names(ipaddress.ip_network('198.18.0.0/23'))
        addresses = [names.address(f'host{n}.test') for n in range(600)]
        given = [a for a in addresses if a is not None]
        self.assertTrue(all(a.packed[-1] not in (0, 255) for a in given))
        self.assertEqual(len(given), 508)  # 510 hosts less 198.18.0.255 and 198.18.1.0
        self.assertIsNone(addresses[-1])


class DnsTests(unittest.TestCase):
    def test_a_query_gets_its_placeholder(self):
        names = Names()
        reply = dns_reply(query('API.Example.com'), names)
        ident, flags, questions, answers, _, _ = header(reply)
        self.assertEqual((ident, questions, answers), (0x1234, 1, 1))
        self.assertTrue(flags & 0x8000)
        self.assertEqual(flags & 0x000F, 0)
        self.assertEqual(flags & 0x0100, 0x0100)  # recursion desired, copied
        self.assertEqual(socket.inet_ntoa(reply[-4:]), str(names.address('api.example.com')))
        # The question is echoed unchanged before the answer.
        self.assertEqual(reply[12:12+len(query('API.Example.com'))-12], query('API.Example.com')[12:])

    def test_other_types_get_no_data_and_bad_names_none(self):
        names = Names()
        for kind in (28, 65, 15):  # AAAA, HTTPS, MX
            ident, flags, questions, answers, _, _ = header(dns_reply(query('example.com', kind), names))
            self.assertEqual((flags & 0xF, questions, answers), (0, 1, 0))
        for labels in ([b'bad name', b'com'], [b'-lead', b'com'], [b'\xff', b'com']):
            reply = dns_reply(query('', labels=labels), names)
            self.assertEqual(header(reply)[1] & 0xF, 3)
        self.assertIsNone(names.name('198.18.0.1'))  # no placeholder given for them

    def test_malformed_and_unsupported_queries(self):
        names = Names()
        self.assertIsNone(dns_reply(b'short', names))
        self.assertIsNone(dns_reply(query('example.com', flags=0x8100), names))  # a response
        self.assertEqual(header(dns_reply(query('example.com', flags=0x2900), names))[1] & 0xF, 4)
        pointer = query('example.com')[:12]+b'\xc0\x0c'+struct.pack('!HH', 1, 1)
        self.assertEqual(header(dns_reply(pointer, names))[1] & 0xF, 1)
        self.assertEqual(header(dns_reply(query('example.com')[:-3], names))[1] & 0xF, 1)
        two = bytearray(query('example.com'))
        two[5] = 2
        self.assertEqual(header(dns_reply(bytes(two), names))[1] & 0xF, 1)

    def test_out_of_placeholders_is_a_server_failure(self):
        names = Names(ipaddress.ip_network('198.18.0.0/30'))
        self.assertEqual(header(dns_reply(query('one.test'), names))[1] & 0xF, 0)
        self.assertEqual(header(dns_reply(query('two.test'), names))[1] & 0xF, 0)
        self.assertEqual(header(dns_reply(query('three.test'), names))[1] & 0xF, 2)


class TunnelTests(unittest.TestCase):
    def test_original_destination_reads_sockaddr(self):
        class Fake:
            def getsockopt(self, level, option, size):
                self.asked = (level, option, size)
                return struct.pack('!HH4s8x', socket.AF_INET, 443, socket.inet_aton('198.18.0.7'))
        fake = Fake()
        self.assertEqual(original_destination(fake), ('198.18.0.7', 443))
        self.assertEqual(fake.asked, (socket.SOL_IP, 80, 16))

    def test_open_tunnel_reports_status_and_keeps_early_bytes(self):
        for reply, expected in [(b'HTTP/1.1 200 Connection Established\r\n\r\nEARLY', (200, b'EARLY')),
                                (b'HTTP/1.1 403 host not on allowlist\r\nX: y\r\n\r\n', (403, b'')),
                                (b'garbage\r\n\r\n', (0, b''))]:
            with self.subTest(reply=reply):
                ours, proxy = socket.socketpair()
                with ours, proxy:
                    proxy.sendall(reply)
                    self.assertEqual(open_tunnel(ours, 'api.example.com', 443, timeout=5), expected)
                    sent = proxy.recv(4096)
                self.assertTrue(sent.startswith(b'CONNECT api.example.com:443 HTTP/1.1\r\n'))
        ours, proxy = socket.socketpair()
        with ours, proxy:
            proxy.shutdown(socket.SHUT_WR)  # reads the request, never answers
            with self.assertRaisesRegex(OSError, 'closed before replying'):
                open_tunnel(ours, 'api.example.com', 443, timeout=5)


class FakeProxy(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, status):
        self.status, self.requests = status, []
        super().__init__(('127.0.0.1', 0), FakeProxyHandler)


class FakeProxyHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.server.requests.append(self.rfile.readline().decode().strip())
        while self.rfile.readline() not in (b'\r\n', b''):
            pass
        self.wfile.write(f'HTTP/1.1 {self.server.status} X\r\n\r\n'.encode())
        if self.server.status == 200:
            self.wfile.write(self.rfile.read(4).upper())


class RelayTests(unittest.TestCase):
    def relay_through(self, status, name='api.example.com', known=True):
        names = Names()
        address = names.address(name) if known else ipaddress.ip_address('198.18.9.9')
        proxy = FakeProxy(status)
        relay = RelayServer(('127.0.0.1', 0), names, proxy=proxy.server_address)
        threads = [threading.Thread(target=s.serve_forever, kwargs={'poll_interval': .05}, daemon=True)
                   for s in (proxy, relay)]
        for thread in threads:
            thread.start()
        try:
            with patch.object(guest_egress, 'original_destination', return_value=(str(address), 8443)):
                with socket.create_connection(relay.server_address, timeout=5) as client:
                    client.sendall(b'ping')
                    received = b''
                    while chunk := client.recv(64):
                        received += chunk
            return received, proxy.requests, relay
        finally:
            for server in (proxy, relay):
                server.shutdown()
                server.server_close()

    def test_listed_name_is_relayed_through_the_proxy(self):
        received, requests, relay = self.relay_through(200)
        self.assertEqual(received, b'PING')
        self.assertEqual(requests, ['CONNECT api.example.com:8443 HTTP/1.1'])
        self.assertEqual(relay.outcome('api.example.com'), 200)

    def test_refused_name_is_closed_and_recorded(self):
        received, requests, relay = self.relay_through(403)
        self.assertEqual(received, b'')
        self.assertEqual(relay.outcome('api.example.com'), 403)

    def test_address_without_a_name_never_reaches_the_proxy(self):
        received, requests, relay = self.relay_through(200, known=False)
        self.assertEqual((received, requests), (b'', []))

    def test_outcomes_stay_bounded(self):
        relay = RelayServer(('127.0.0.1', 0), Names())
        try:
            for n in range(300):
                relay.record(f'host{n}.test', 403)
            self.assertIsNone(relay.outcome('host0.test'))
            self.assertEqual(relay.outcome('host299.test'), 403)
        finally:
            relay.server_close()


class SetupTests(unittest.TestCase):
    def test_rules_redirect_placeholders_and_dns_and_refuse_the_rest(self):
        self.assertIn(f'ip daddr {PLACEHOLDERS} meta l4proto tcp redirect to :{RELAY_PORT}', RULES)
        self.assertIn('udp dport 53 redirect to :53', RULES)
        self.assertIn('ip daddr { 127.0.0.0/8, 10.0.2.0/24 } accept', RULES)
        self.assertIn('reject with tcp reset', RULES)
        # Recreating the table makes setup idempotent.
        self.assertLess(RULES.index('delete table'), RULES.index('chain'))
        # Host MCP forwards start at 1024 on the same loopback address.
        self.assertLess(RELAY_PORT, 1024)

    def test_local_dns_replaces_the_resolved_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/'stub-resolv.conf'
            target.write_text('nameserver 127.0.0.53\n')
            resolv = Path(directory)/'resolv.conf'
            resolv.symlink_to(target)
            with patch('qemu.guest_egress.subprocess.run') as run:
                run.return_value.returncode = 0
                use_local_dns(resolv)
            self.assertFalse(resolv.is_symlink())
            self.assertIn('nameserver 127.0.0.1\n', resolv.read_text())
            self.assertEqual(target.read_text(), 'nameserver 127.0.0.53\n')
            self.assertEqual(run.call_args_list[0].args[0][:3], ['systemctl', 'mask', '--runtime'])

    def test_local_dns_stops_when_masking_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            resolv = Path(directory)/'resolv.conf'
            resolv.write_text('nameserver 127.0.0.53\n')
            with patch('qemu.guest_egress.subprocess.run') as run:
                run.return_value.returncode = 1
                run.return_value.stderr = 'denied'
                with self.assertRaisesRegex(RuntimeError, 'denied'):
                    use_local_dns(resolv)
            self.assertEqual(resolv.read_text(), 'nameserver 127.0.0.53\n')


class CheckTests(unittest.TestCase):
    def checks(self, address, outcome, egress=True):
        from qemu.guest_verify import transparent_egress_checks

        class Relay:
            def outcome(self, name):
                return outcome if name == 'denied.invalid' else None

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, value):
                pass

            def recv(self, size):
                return b''

        with patch('qemu.guest_verify.socket.getaddrinfo',
                   return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]), \
                patch('qemu.guest_verify.socket.create_connection', return_value=Connection()):
            return transparent_egress_checks(Relay() if egress else None)

    def test_both_pass_when_the_proxy_refuses_through_the_relay(self):
        self.assertEqual(self.checks('198.18.0.5', 403),
                         {'transparent_dns': True, 'transparent_unlisted_refused': True})

    def test_real_address_or_missing_relay_or_other_status_fails(self):
        self.assertFalse(self.checks('93.184.216.34', 403)['transparent_dns'])
        self.assertFalse(self.checks('198.18.0.5', 403, egress=False)['transparent_unlisted_refused'])
        self.assertFalse(self.checks('198.18.0.5', 200)['transparent_unlisted_refused'])
        self.assertFalse(self.checks('198.18.0.5', None)['transparent_unlisted_refused'])

    def test_lookup_failure_fails_both(self):
        from qemu.guest_verify import transparent_egress_checks
        with patch('qemu.guest_verify.socket.getaddrinfo', side_effect=socket.gaierror('no resolver')):
            self.assertEqual(transparent_egress_checks(None),
                             {'transparent_dns': False, 'transparent_unlisted_refused': False})


class ListedCheckTests(unittest.TestCase):
    def check(self, address, outcome, handshake=None, name='api.anthropic.com', egress=True):
        from qemu.guest_verify import transparent_listed_check

        class Relay:
            def outcome(self, asked):
                return outcome if asked == name else None

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def settimeout(self, value):
                pass

        class Context:
            def wrap_socket(self, raw, server_hostname):
                self.server_hostname = server_hostname
                if handshake:
                    raise handshake
                return Connection()

        context = Context()
        with patch('qemu.guest_verify.socket.getaddrinfo',
                   return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]), \
                patch('qemu.guest_verify.socket.create_connection', return_value=Connection()), \
                patch('qemu.guest_verify.ssl.create_default_context', return_value=context), \
                patch('builtins.print'):
            result = transparent_listed_check(Relay() if egress else None, name)
        if name and handshake is None and address.startswith('198.18.'):
            self.assertEqual(context.server_hostname, name)
        return result['transparent_listed_reached']

    def test_tls_through_the_relay_with_a_proxy_200_passes(self):
        self.assertTrue(self.check('198.18.0.9', 200))

    def test_each_broken_link_fails(self):
        import ssl
        self.assertFalse(self.check('93.184.216.34', 200))           # DNS went around the relay
        self.assertFalse(self.check('198.18.0.9', 403))              # proxy refused
        self.assertFalse(self.check('198.18.0.9', 200, egress=False))
        self.assertFalse(self.check('198.18.0.9', 200, ssl.SSLError('bad certificate')))
        self.assertFalse(self.check('198.18.0.9', 200, ConnectionResetError()))
        self.assertFalse(self.check('198.18.0.9', 200, name=None))


if __name__ == '__main__':
    unittest.main()
