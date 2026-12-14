"""Send every guest TCP connection through the host proxy, with no client settings.

A DNS stub answers each name with its own placeholder address. nftables
redirects TCP to those addresses to a local relay, which maps the address
back to the name and asks the host proxy for CONNECT name:port. The host
proxy still decides. Root in the guest can undo all of this, but that only
loses access: the VM's one route out is still the host proxy.
"""
import ipaddress
from pathlib import Path
import re
import socket
import socketserver
import struct
import subprocess
import threading

try:
    from .network_relay import LoopbackServer, connect_upstream, relay
except ImportError:
    from network_relay import LoopbackServer, connect_upstream, relay


PROXY = ('10.0.2.100', 3128)
# Reserved for benchmarking (RFC 2544); never routed, so never a real host.
PLACEHOLDERS = ipaddress.ip_network('198.18.0.0/15')
# Host MCP forwards use ports 1024-65535 on 127.0.0.1; a lower port never collides.
RELAY_PORT = 1023
DNS_PORT = 53
TTL = 300
SO_ORIGINAL_DST = 80
TABLE = 'llm_sandbox_egress'
RESOLVED_UNITS = ('systemd-resolved.service', 'systemd-resolved-varlink.socket',
                  'systemd-resolved-monitor.socket')
LABEL = re.compile(r'[a-z0-9_]([a-z0-9_-]*[a-z0-9_])?')

RULES = f"""
table ip {TABLE}
delete table ip {TABLE}
table ip {TABLE} {{
    chain to_relay {{
        type nat hook output priority -100; policy accept;
        ip daddr {PLACEHOLDERS} meta l4proto tcp redirect to :{RELAY_PORT}
        ip daddr != 127.0.0.0/8 udp dport 53 redirect to :{DNS_PORT}
    }}
    chain fail_fast {{
        type filter hook output priority 0; policy accept;
        ip daddr {{ 127.0.0.0/8, 10.0.2.0/24 }} accept
        meta l4proto tcp reject with tcp reset
        reject
    }}
}}
"""


class Names:
    """Give each name one placeholder address for the session, and map it back."""

    def __init__(self, network=PLACEHOLDERS):
        # Skip .0 and .255: some clients treat them as network or broadcast.
        self._free = (a for a in network.hosts() if a.packed[-1] not in (0, 255))
        self._by_name = {}
        self._by_address = {}
        self._lock = threading.Lock()

    def address(self, name):
        with self._lock:
            if name not in self._by_name:
                address = next(self._free, None)
                if address is None:
                    return None
                self._by_name[name] = address
                self._by_address[address] = name
            return self._by_name[name]

    def name(self, address):
        try:
            address = ipaddress.ip_address(address)
        except ValueError:
            return None
        with self._lock:
            return self._by_address.get(address)


def dns_reply(query, names):
    """Answer one DNS query; None drops a datagram that is not a query."""
    if len(query) < 12:
        return None
    ident, flags, count = struct.unpack('!HHH', query[:6])
    if flags & 0x8000:
        return None
    opcode = flags >> 11 & 0xF
    # Response, same opcode, authoritative, recursion desired copied, available.
    reply_flags = 0x8000 | opcode << 11 | 0x0400 | flags & 0x0100 | 0x0080

    def reply(rcode, question=b'', answer=b''):
        return (struct.pack('!HHHHHH', ident, reply_flags | rcode, 1 if question else 0,
                            1 if answer else 0, 0, 0) + question + answer)

    if opcode != 0:
        return reply(4)  # not implemented
    if count != 1:
        return reply(1)  # format error
    labels, offset = [], 12
    while True:
        if offset >= len(query):
            return reply(1)
        length = query[offset]
        offset += 1
        if not length:
            break
        if length > 63:  # also refuses compression pointers
            return reply(1)
        labels.append(query[offset:offset+length])
        offset += length
    if offset+4 > len(query):
        return reply(1)
    question = query[12:offset+4]
    kind, klass = struct.unpack('!HH', query[offset:offset+4])
    try:
        parts = [label.decode('ascii').lower() for label in labels]
    except UnicodeDecodeError:
        return reply(3, question)
    name = '.'.join(parts)
    if len(name) > 253 or not all(LABEL.fullmatch(part) for part in parts):
        return reply(3, question)  # no such name
    if klass != 1 or kind != 1 or not name:
        return reply(0, question)  # no data of this type
    address = names.address(name)
    if address is None:
        return reply(2, question)  # out of placeholders
    answer = b'\xc0\x0c' + struct.pack('!HHIH', 1, 1, TTL, 4) + address.packed
    return reply(0, question, answer)


class DnsHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data, sock = self.request
        answer = dns_reply(data, self.server.names)
        if answer:
            sock.sendto(answer, self.client_address)


def original_destination(sock):
    raw = sock.getsockopt(socket.SOL_IP, SO_ORIGINAL_DST, 16)
    port, address = struct.unpack_from('!2xH4s', raw)
    return socket.inet_ntoa(address), port


def open_tunnel(upstream, name, port, timeout=30):
    """Ask the host proxy for a tunnel; return its status and any early bytes."""
    upstream.settimeout(timeout)
    upstream.sendall(f'CONNECT {name}:{port} HTTP/1.1\r\nHost: {name}:{port}\r\n\r\n'.encode('ascii'))
    response = b''
    while b'\r\n\r\n' not in response:
        if len(response) > 8192:
            raise OSError('proxy reply too long')
        data = upstream.recv(4096)
        if not data:
            raise OSError('proxy closed before replying')
        response += data
    head, _, early = response.partition(b'\r\n\r\n')
    status = head.split(b'\r\n', 1)[0].split()
    return (int(status[1]) if len(status) > 1 and status[1].isdigit() else 0), early


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            address, port = original_destination(self.request)
            name = self.server.names.name(address)
            if name is None:
                return
            with socket.socket() as upstream:
                connect_upstream(upstream, self.server.proxy)
                status, early = open_tunnel(upstream, name, port)
                self.server.record(name, status)
                if status != 200:
                    return
                if early:
                    self.request.sendall(early)
                relay(upstream, self.request.fileno(), self.request.fileno())
        except (OSError, ValueError):
            # A refused, unreachable or closed peer ends only this connection.
            pass


class RelayServer(LoopbackServer):
    def __init__(self, address, names, proxy=PROXY):
        super().__init__(address, RelayHandler)
        # Browsers open many connections at once; MCP forwards need far fewer.
        self.slots = threading.BoundedSemaphore(256)
        self.names = names
        self.proxy = proxy
        self._outcomes = {}
        self._outcome_lock = threading.Lock()

    def record(self, name, status):
        with self._outcome_lock:
            self._outcomes.pop(name, None)
            self._outcomes[name] = status
            while len(self._outcomes) > 256:
                del self._outcomes[next(iter(self._outcomes))]

    def outcome(self, name):
        """The host proxy's last status for name, for boot checks."""
        with self._outcome_lock:
            return self._outcomes.get(name)


def serve(server):
    threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .5}, daemon=True).start()


def use_local_dns(resolv=Path('/etc/resolv.conf')):
    # Stop systemd-resolved for this boot so the system resolver falls
    # through to the stub. Its socket units would start it again on demand.
    mask = subprocess.run(['systemctl', 'mask', '--runtime', *RESOLVED_UNITS],
                          capture_output=True, text=True, timeout=30)
    if mask.returncode:
        raise RuntimeError('could not mask systemd-resolved: '+mask.stderr.strip())
    # Units this image lacks fail to stop; masking already covers them.
    subprocess.run(['systemctl', 'stop', *RESOLVED_UNITS], capture_output=True, timeout=30)
    resolv.unlink(missing_ok=True)
    resolv.write_text('# Written by the sandbox session; see guest_egress.py.\nnameserver 127.0.0.1\n')


def start():
    """Set up as root; return the relay server, whose outcome() the boot check reads."""
    names = Names()
    dns = socketserver.UDPServer(('127.0.0.1', DNS_PORT), DnsHandler)
    dns.names = names
    try:
        relay_server = RelayServer(('127.0.0.1', RELAY_PORT), names)
    except BaseException:
        dns.server_close()
        raise
    try:
        rules = subprocess.run(['nft', '-f', '-'], input=RULES, text=True,
                               capture_output=True, timeout=30)
        if rules.returncode:
            raise RuntimeError('nft refused the rules: '+rules.stderr.strip())
        use_local_dns()
    except BaseException:
        dns.server_close()
        relay_server.server_close()
        raise
    serve(dns)
    serve(relay_server)
    return relay_server
