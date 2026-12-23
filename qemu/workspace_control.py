"""Manage one running workspace VM without opening a terminal in it."""
import fcntl
import json
import math
import os
import socket
import time

try:
    from .runtime_support import read_report
except ImportError:
    from runtime_support import read_report


def _seconds(name, default, minimum):
    value = os.environ.get(name) or str(default)
    if not value.isdecimal() or len(value) > 6 or not minimum <= int(value) <= 604800:
        raise ValueError(f'{name} must be between {minimum} and 604800 seconds')
    return int(value)


class ShutdownTimer:
    """Only local clients reset the maximum unattended time."""

    def __init__(self):
        self.grace = _seconds('SANDBOX_OMNIGENT_GRACE', 300, 0)
        self.maximum = _seconds('SANDBOX_OMNIGENT_MAX_UNATTENDED', 7200, 1)
        self.limit = None
        self.idle_until = None

    def update(self, now, local, activity):
        if local:
            self.limit = self.idle_until = None
            return None
        if self.grace == 0:
            return 0
        if self.limit is None:
            self.limit = now + self.maximum
        if activity != 'idle':
            self.idle_until = None
        elif self.idle_until is None:
            self.idle_until = now + self.grace
        deadline = min(self.limit, self.idle_until or self.limit)
        return max(0, math.ceil(deadline - now))


def guest_status(report_dir):
    """Accept only fresh, bounded status fields from the guest-writable export."""
    unknown = dict(activity='unknown', connection='unknown', server='', login='unknown',
                   tasks=None, harnesses=[], full_access='unknown')
    try:
        row = read_report(report_dir/'omnigent-status.json')
        if not isinstance(row, dict):
            return unknown
        timestamp = row.get('timestamp')
        if type(timestamp) not in (float, int) or not -5 <= time.time() - timestamp < 30:
            return unknown
    except (OSError, ValueError, OverflowError, RecursionError):
        return unknown

    result = unknown.copy()
    for key, choices in [('connection', ('online', 'offline', 'local')),
                         ('activity', ('active', 'idle')), ('login', ('verified', 'required')),
                         ('full_access', ('active', 'failed'))]:
        if row.get(key) in choices:
            result[key] = row[key]
    tasks = row.get('tasks')
    if type(tasks) is int and 0 <= tasks <= 100000:
        result['tasks'] = tasks
        if tasks:
            result['activity'] = 'active'
    elif result['activity'] == 'idle':
        result['activity'] = 'unknown'
    server = row.get('server')
    if isinstance(server, str) and server.isprintable() and len(server) <= 512:
        result['server'] = server
    names = row.get('harnesses')
    if isinstance(names, list):
        result['harnesses'] = [name for name in names[:32] if isinstance(name, str)
                               and name.isprintable() and len(name) <= 64]
    return result


def _client_count(fd):
    """Linux exposes flock owners for display. Only flock itself decides shutdown."""
    info = os.fstat(fd)
    key = f'{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:{info.st_ino}'
    try:
        with open('/proc/locks') as locks:
            count = 0
            for line in locks:
                fields = line.split()
                if len(fields) >= 6 and fields[1] == 'FLOCK' and fields[3] == 'READ' and fields[5] == key:
                    count += 1
            return count or None
    except OSError:
        return None


def _address(run, operation):
    # Use the private run directory even when its path exceeds sockaddr_un.
    fd = os.open(run, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        operation(f'/proc/self/fd/{fd}/control.sock')
    finally:
        os.close(fd)


def request(run, action='status', force=False):
    if action not in ('status', 'stop'):
        raise ValueError('unknown VM control request')
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as client:
        client.settimeout(3)
        _address(run, client.connect)
        client.sendall(b'force' if force and action == 'stop' else action.encode())
        data = client.recv(32768)
    if not data:
        raise RuntimeError('workspace supervisor closed the connection')
    reply = json.loads(data)
    if 'error' in reply:
        raise RuntimeError(reply['error'])
    return reply


class WorkspaceControl:
    """Polled by the supervisor. A successful stop keeps new clients out until exit."""

    def __init__(self, run, clients_lock, report_dir, timer):
        self.clients_lock = clients_lock
        self.report_dir = report_dir
        self.timer = timer
        self.started = time.monotonic()
        self.stopping = False
        self.path = run/'control.sock'
        self.path.unlink(missing_ok=True)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        try:
            _address(run, self.listener.bind)
            self.listener.listen(16)
            self.listener.setblocking(False)
            self.start_lock = os.open(run/'start.lock', os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            self.listener.close()
            raise

    def stop_listening(self):
        if self.listener.fileno() >= 0:
            self.listener.close()
            self.path.unlink(missing_ok=True)

    def close(self):
        self.stop_listening()
        os.close(self.start_lock)

    def poll(self):
        try:
            peer, _ = self.listener.accept()
        except BlockingIOError:
            self.update(None)
        else:
            with peer:
                peer.settimeout(.1)
                try:
                    action = peer.recv(32)
                except OSError:
                    action = None
                result = self.update(action)
                try:
                    peer.sendall(json.dumps(result).encode())
                except OSError:
                    pass
        if self.stopping:
            self.stop_listening()
        return self.stopping

    def update(self, action):
        # Clients take start.lock before testing clients.lock. Hold it while
        # checking for the last client so an attach cannot mistake a brief
        # idle check for a shutdown. Keep it until exit when stopping.
        try:
            fcntl.flock(self.start_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {'error': 'A client is starting. Retry when it has attached.'}
        try:
            try:
                fcntl.flock(self.clients_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                local = False
            except BlockingIOError:
                local = True
            now = time.monotonic()
            if local and action is None:
                self.timer.update(now, True, None)
                return
            status = guest_status(self.report_dir)
            remaining = self.timer.update(now, local, status['activity'])
            if remaining == 0:
                self.stopping = True
            if action == b'stop' and not self.stopping and (local or status['activity'] != 'idle'):
                reason = 'local terminals are open' if local else f"activity is {status['activity']}"
                return {'error': f'Cannot stop because {reason}. Use --force to interrupt sessions.'}
            if action in (b'stop', b'force'):
                self.stopping = True
            if action is not None:
                status.update(clients=_client_count(self.clients_lock) if local else 0,
                              uptime=int(now-self.started), remaining=remaining, stopping=self.stopping)
                return status
        finally:
            if not self.stopping:
                fcntl.flock(self.clients_lock, fcntl.LOCK_UN)
                fcntl.flock(self.start_lock, fcntl.LOCK_UN)


class OwnedControl(WorkspaceControl):
    """Control for a VM from `,omni up`: no timers, and stop always works.

    Terminal and activity counts are information only. The listener opens
    before the guest is ready, so a stop also cancels startup.
    """

    def __init__(self, run, clients_lock, report_dir):
        super().__init__(run, clients_lock, report_dir, None)
        self.marker = run/'stopping'
        self.ready = False

    def begin_stop(self):
        self.stopping = True
        self.marker.touch(mode=0o600)

    def update(self, action):
        if action is None:
            return None
        if action in (b'stop', b'force'):
            self.begin_stop()
        # Count through /proc only. Testing the lock would look like a
        # shutdown to a client that attaches at the same moment.
        return {**guest_status(self.report_dir), 'clients': _client_count(self.clients_lock) or 0,
                'uptime': int(time.monotonic()-self.started), 'remaining': None,
                'stopping': self.stopping, 'ready': self.ready, 'explicit': True}
