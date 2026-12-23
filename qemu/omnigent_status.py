"""Monitor Omnigent from the guest service, independently of SSH sessions."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlsplit

POLL_SECONDS = 5
RETRY_SECONDS = 60
# VMs started by ,omni up exist to be reachable, so they retry sooner.
EXPLICIT_RETRY_SECONDS = 10
START_SECONDS = 15
STOP_SECONDS = 20
HARNESS_MOUNTS = {
    'claude': '.claude',
    'codex': '.config/codex',
    'pi': '.pi',
    'agy': '.gemini',
    'opencode': '.config/opencode',
}


def server_origin(url):
    """Keep the origin only. Omit credentials, paths, queries and fragments."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        if parts.scheme in ('http', 'https') and re.fullmatch('[a-z0-9.-]+', host):
            port = f':{parts.port}' if parts.port else ''
            return f'{parts.scheme}://{host}{port}'
    except ValueError:
        pass
    return ''


def configured_server(home):
    """Only start a remote host selected by the user's Omnigent configuration."""
    path = home/'.omnigent/config.yaml'
    if not path.is_file():
        return ''
    import yaml  # Provided by cloud-init in the Fedora guest.
    try:
        config = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ValueError('invalid Omnigent configuration') from exc
    url = config.get('server') if isinstance(config, dict) else None
    if not url or url == 'local':
        return ''
    if not isinstance(url, str) or not server_origin(url) or urlsplit(url).username is not None:
        raise ValueError('invalid Omnigent server')
    return url


def working(session):
    """Omnigent may report an idle conversation with a background task."""
    if not isinstance(session, dict):
        return None
    if session.get('background_work_running') is True:
        return True
    if session.get('status') in ('idle', 'waiting', 'failed'):
        return False
    if session.get('status') in ('running', 'launching'):
        return not (session.get('blocked_on') or session.get('pending_elicitations_count'))
    return None


def summarize(payload, server):
    """Read only the fields needed for shutdown. Never forward session text."""
    report = dict(connection='unknown', activity='unknown', server=server_origin(server),
                  tasks=0, login='unknown')
    rows = payload.get('daemons') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return report
    # Stale records may refer to a previous boot. A local shell before
    # the first agent launch has no daemon and no tasks.
    live = [row for row in rows if row.get('process') != 'offline']
    if not live:
        report.update(connection='offline' if server else 'local', activity='idle')
        return report
    # A user can sign in after starting a local-only session. That daemon
    # does not provide a connection to the newly configured remote server.
    if server and all(row.get('target') == 'local' for row in live):
        report['connection'] = 'offline'
    complete = True
    for row in live:
        local = row.get('target') == 'local'
        origin = server_origin(str(row.get('server_url') or ''))
        online = row.get('host_status') == 'online' and row.get('process') == 'online'
        if local and not server and report['connection'] == 'unknown' and online:
            report['connection'] = 'local'
        elif not local and origin and (not server or origin == report['server']):
            report['server'] = origin
            if online:
                report.update(connection='online', login='verified')
            elif row.get('host_status') == 'offline':
                report['connection'] = 'offline'
            elif '(401)' in str(row.get('error')):
                report['login'] = 'required'
        sessions = row.get('sessions')
        if not online or row.get('error') or not isinstance(sessions, list):
            complete = False
            continue
        for session in sessions:
            busy = working(session)
            if busy is None:
                complete = False
            elif busy:
                report['tasks'] += 1
    if report['tasks']:
        report['activity'] = 'active'
    elif complete:
        report['activity'] = 'idle'
    return report


def publish(folder, report):
    with tempfile.NamedTemporaryFile(dir=folder, mode='w', delete=False) as output:
        pending = Path(output.name)
        try:
            json.dump(report, output)
            output.flush()
            pending.replace(folder/'omnigent-status.json')
        finally:
            pending.unlink(missing_ok=True)


def missing_host(payload, server):
    """True when no live daemon serves, or may serve, this server.

    Two daemons for one server disconnect each other, so an unknown state or
    address counts as serving it, and so does the same host name with another
    scheme or port. A daemon that stays connected to a previous
    server keeps its sessions and does not count.
    """
    rows = payload.get('daemons') if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return False
    def host(url):
        return urlsplit(server_origin(str(url or ''))).hostname

    wanted = host(server)
    return not any(row.get('process') != 'offline' and row.get('target') != 'local'
                   and host(row.get('server_url')) in (None, wanted) for row in rows)


def start_host(server, options):
    """Start or reuse the native background host. Returns True if login is required.

    The command waits up to 30 seconds for registration. Ending it sooner
    leaves the daemon running, and the daemon reconnects by itself.
    """
    try:
        result = subprocess.run(['omnigent', 'host', '--background', '--non-interactive',
                                 '--no-open', '--server', server],
                                timeout=START_SECONDS, **{**options, 'stderr': subprocess.STDOUT},
                                stdout=subprocess.PIPE)
    except (OSError, subprocess.SubprocessError):
        return False
    output = result.stdout or b''
    return result.returncode != 0 and (b'omnigent login' in output or b'401' in output)


def monitor(environment, mounts, stop, folder=Path('/mnt/report'), explicit=False,
            full_access='unknown', attempted=None):
    home = Path(environment['HOME'])
    targets = {item['target'] for item in mounts}
    available = [name for name, mount in HARNESS_MOUNTS.items()
                 if str(home/mount) in targets and shutil.which(name, path=environment['PATH'])]
    options = dict(env=environment, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Give the first interactive session a chance to start its own daemon.
    # Shell-only launches get a background host after two status polls.
    # Explicit VMs start the host before any session can join.
    retry = time.monotonic() + (0 if explicit else 2 * POLL_SECONDS)
    login_required = False
    while not stop.is_set():
        server = ''
        payload = None
        try:
            server = configured_server(home)
            # --sessions sends one request per old session, 13 seconds for 28 of
            # them. Only the shutdown timers need that, and explicit VMs have none.
            sessions = [] if explicit else ['--sessions']
            output = subprocess.check_output(
                ['omnigent', 'host', 'status', '--all', *sessions, '--json'], timeout=12, **options)
            payload = json.loads(output)
        except (OSError, ValueError, ImportError, subprocess.SubprocessError):
            pass
        report = summarize(payload, server)
        if explicit:
            if report['connection'] == 'online':
                login_required = False
            elif login_required and report['login'] == 'unknown':
                report['login'] = 'required'
            # An empty session list means "not requested" here, not "idle".
            report.update(full_access=full_access, activity='unknown', tasks=None)
        report.update(timestamp=time.time(), harnesses=available)
        try:
            publish(folder, report)
        except OSError:
            pass  # The supervisor treats missing or stale reports as unknown.
        # Use the same daemon registry as native run, codex and claude.
        # Never restart a live daemon while it is reconnecting.
        if explicit:
            # A local-only daemon does not count, even with active sessions:
            # the user may have signed in after it started.
            wanted = server and full_access != 'failed' and missing_host(payload, server)
        else:
            wanted = server and report['connection'] == 'offline' and report['activity'] == 'idle'
        if wanted and time.monotonic() >= retry and not stop.is_set():
            if explicit:
                login_required = start_host(server, options)
                retry = time.monotonic() + EXPLICIT_RETRY_SECONDS
            else:
                retry = time.monotonic() + RETRY_SECONDS
                try:
                    subprocess.run(['omnigent', 'host', '--background', '--non-interactive',
                                    '--no-open', '--server', server],
                                   stdout=subprocess.DEVNULL, timeout=15, **options)
                except (OSError, subprocess.SubprocessError):
                    pass
            if attempted and not attempted.is_set():
                attempted.set()
                continue  # Report the result without waiting for the next poll.
        if attempted:
            attempted.set()
        stop.wait(POLL_SECONDS)


def start(environment, mounts):
    """Keep the console responsive to power-off requests during server outages."""
    stop = threading.Event()
    threading.Thread(target=monitor, args=(environment, mounts, stop), daemon=True).start()
    return stop.set


def start_explicit(environment, mounts, full_access, folder=Path('/mnt/report')):
    """Try to start the host before sessions join; return the shutdown callback.

    An unreachable server or missing login delays boot by START_SECONDS at most.
    """
    stop, attempted = threading.Event(), threading.Event()
    thread = threading.Thread(target=monitor, args=(environment, mounts, stop, folder),
                              kwargs=dict(explicit=True, full_access=full_access, attempted=attempted),
                              daemon=True)
    thread.start()
    attempted.wait(START_SECONDS)

    def finish():
        # End retries first, or a start still in progress could outlive the stop.
        stop.set()
        thread.join(START_SECONDS + 1)
        try:
            subprocess.run(['omnigent', 'stop'], env=environment, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=STOP_SECONDS)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f'Omnigent did not stop cleanly ({type(exc).__name__}). Continuing power-off.', flush=True)
    return finish
