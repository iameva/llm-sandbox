"""Small acceptance checks against the actual launcher configuration."""
import http.client
import ipaddress
import json
import os
from pathlib import Path
import select
import shutil
import socket
import sqlite3
import ssl
import tempfile
import subprocess


def sqlite_wal_works(directory):
    """Exercise WAL mapping and a reader while a writer has uncommitted data."""
    with tempfile.TemporaryDirectory(prefix='wal-check-', dir=directory) as probe:
        database = str(Path(probe)/'probe.sqlite')
        writer = sqlite3.connect(database)
        reader = sqlite3.connect(database)
        try:
            if writer.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                return False
            writer.execute('CREATE TABLE probe (value TEXT)')
            writer.execute("INSERT INTO probe VALUES ('committed')")
            writer.commit()
            writer.execute("INSERT INTO probe VALUES ('pending')")
            before = reader.execute('SELECT value FROM probe').fetchall()
            writer.commit()
            after = reader.execute('SELECT value FROM probe').fetchall()
            return before == [('committed',)] and after == [('committed',), ('pending',)]
        finally:
            reader.close()
            writer.close()


AGENTS = ('claude', 'codex', 'pi', 'omp', 'opencode', 'agy')
AGENTS_RECORD = Path('/etc/sandbox-agents.json')


def recorded_agents(record=AGENTS_RECORD):
    """The agents this image's build installed, so older images stay usable for rollback.

    The image manager decides which agent sets it accepts.
    """
    try:
        recorded = json.loads(record.read_text())
    except (OSError, ValueError):
        return AGENTS
    return tuple(recorded) if isinstance(recorded, dict) and recorded else AGENTS


def agent_versions(environment, agents=AGENTS):
    checks = {}
    versions = {}
    for agent in agents:
        try:
            result = subprocess.run([agent, '--version'], env=environment, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=60, check=True)
            versions[agent] = result.stdout.strip()
            checks[agent+'_version'] = bool(versions[agent])
        except (OSError, subprocess.SubprocessError) as exc:
            checks[agent+'_version'] = False
            print(f'{agent} version check failed: {exc}', flush=True)
    return checks, versions


# Everything the retired container image provided besides the agents. The
# build records these versions and the candidate boot check re-runs them,
# so a tool that silently fails to install blocks activation.
TOOLS = {
    'bash': ['bash', '--version'], 'zsh': ['zsh', '--version'],
    'git': ['git', '--version'], 'rg': ['rg', '--version'],
    'jq': ['jq', '--version'], 'tree': ['tree', '--version'],
    'vim': ['vim', '--version'], 'nvim': ['nvim', '--version'],
    'task': ['task', '--version'], 'sqlite3': ['sqlite3', '--version'],
    'caddy': ['caddy', 'version'], 'bwrap': ['bwrap', '--version'],
    'ip': ['ip', '-V'], 'openssl': ['openssl', 'version'],
    'shasum': ['shasum', '--version'], 'curl': ['curl', '--version'],
    'gcc': ['gcc', '--version'], 'make': ['make', '--version'],
    'python3': ['python3', '--version'], 'pip': ['pip', '--version'],
    'go': ['go', 'version'], 'node': ['node', '--version'], 'npm': ['npm', '--version'],
    'rustup': ['rustup', '--version'], 'rustc': ['rustc', '--version'],
    'cargo': ['cargo', '--version'], 'playwright': ['playwright', '--version'],
    'tmux': ['tmux', '-V'], 'omnigent': ['omnigent', '--version'],
}
TOOLS_RECORD = Path('/etc/sandbox-tools.json')


def recorded_tools(record=TOOLS_RECORD):
    """The tools this image's build installed, so older images stay usable for rollback.

    A tool added to TOOLS later would otherwise fail every older image's
    boot check. The image manager requires a check for each tool its
    manifest lists, so a missing tool still fails a new image.
    """
    try:
        recorded = json.loads(record.read_text())
    except (OSError, ValueError):
        return tuple(TOOLS)
    return tuple(recorded) if isinstance(recorded, dict) and recorded else tuple(TOOLS)
SYMBOL_FONT_RULE = Path('/etc/fonts/conf.d/99-symbol-fallback.conf')
SYMBOL_FONTS = ('Noto Sans Symbols', 'Noto Sans Symbols 2', 'Noto Color Emoji',
                'DejaVu Sans', 'Liberation Sans')


def first_line(result):
    for line in (result.stdout+'\n'+result.stderr).splitlines():
        if line.strip():
            return line.strip()
    return ''


def tool_versions(environment, names=tuple(TOOLS)):
    checks, versions = {}, {}
    for name in names:
        try:
            result = subprocess.run(TOOLS[name], env=environment, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, timeout=60, check=True)
            versions[name] = first_line(result)
        except (OSError, subprocess.SubprocessError, KeyError) as exc:
            print(f'{name} version check failed: {exc}', flush=True)
        checks['tool:'+name] = bool(versions.get(name))
    try:
        components = subprocess.run(['rustup', 'component', 'list', '--installed'], env=environment,
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                    timeout=60, check=True).stdout.split()
        checks['rust_src'] = any(item.startswith('rust-src') for item in components)
    except (OSError, subprocess.SubprocessError):
        checks['rust_src'] = False
    try:
        families = subprocess.run(['fc-list', ':', 'family'], stdin=subprocess.DEVNULL,
                                  capture_output=True, text=True, timeout=60, check=True).stdout
        installed = {name.strip() for line in families.splitlines() for name in line.split(',')}
        checks['symbol_fonts'] = SYMBOL_FONT_RULE.is_file() and set(SYMBOL_FONTS) <= installed
    except (OSError, subprocess.SubprocessError):
        checks['symbol_fonts'] = False
    return checks, versions


def browser_smoke(environment, output):
    """Launch each baked browser; the screenshots are for a human to inspect."""
    output.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(['browser-smoke.mjs', str(output)], env=environment, stdin=subprocess.DEVNULL,
                       timeout=300, check=True)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'browser smoke test failed: {exc}', flush=True)
        return False


# Shared state whose SQLite databases use WAL. WAL maps shared memory, which
# virtiofs allows only with --allow-mmap; the host grants that to these
# directories alone, each under an exclusive lock.
SHARED_SQLITE_STATE = {Path('/home/fedora/.omp'): 'OMP', Path('/home/fedora/.omnigent'): 'omnigent'}


def shared_sqlite_checks(mounts):
    checks = {}
    for mount in mounts:
        target = Path(mount['target'])
        name = SHARED_SQLITE_STATE.get(target)
        if name:
            check = name.lower()+'_sqlite_wal'
            # Use a disposable database on the actual state filesystem;
            # never open credentials or change an existing database.
            try:
                checks[check] = sqlite_wal_works(target)
            except (OSError, sqlite3.Error) as exc:
                checks[check] = False
                print(f'{name} SQLite WAL check failed: {exc}', flush=True)
    return checks


def codex_initialize(environment, private, home):
    """Wait for a reply before closing stdin, since EOF shuts down the app-server."""
    request = {'id': 1, 'method': 'initialize',
               'params': {'clientInfo': {'name': 'sandbox-check', 'version': '1'}}}
    env = {'HOME': private, 'CODEX_HOME': str(home), 'PATH': environment['PATH'],
           'HTTPS_PROXY': 'http://127.0.0.1:1'}
    argv = [environment['OMNIGENT_CODEX_PATH'], 'app-server', '--listen', 'stdio://']
    with subprocess.Popen(argv, cwd=private, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as server:
        try:
            server.stdin.write(json.dumps(request)+'\n')
            server.stdin.flush()
            if not select.select([server.stdout], [], [], 30)[0]:
                raise subprocess.TimeoutExpired(argv, 30)
            output, errors = server.communicate(timeout=10)
        finally:
            if server.poll() is None:
                server.kill()
        if server.returncode:
            raise subprocess.CalledProcessError(server.returncode, argv, stderr=errors)
    replies = [json.loads(line) for line in output.splitlines()]
    return any(r.get('id') == 1 and 'result' in r for r in replies)


def omnigent_codex_starts(environment):
    """Run the app-server with Omnigent's linked memories and filtered environment."""
    try:
        with tempfile.TemporaryDirectory(dir=environment['CODEX_HOME']) as shared, \
             tempfile.TemporaryDirectory() as private:
            home = Path(private)/'codex-home'
            home.mkdir()
            # Create WAL state locally. Opening it on the shared mount would
            # trigger the very failure this test guards against.
            database = Path(shared)/'memories_1.sqlite'
            db = sqlite3.connect(Path(private)/database.name)
            try:
                db.execute('PRAGMA journal_mode=WAL')
                db.execute('CREATE TABLE probe (value TEXT)')
            finally:
                db.close()
            original = (Path(private)/database.name).read_bytes()
            database.write_bytes(original)
            (home/database.name).symlink_to(database)
            return (codex_initialize(environment, private, home)
                    and database.read_bytes() == original and list(database.parent.iterdir()) == [database])
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f'Omnigent Codex startup failed: {exc} {getattr(exc, "stderr", "")}', flush=True)
        return False


FULL_ACCESS_PROBE = """
import inspect
from omnigent.native.permission_modes import without_codex_permission_args
from omnigent.runner.native.orchestration import _factory_launch_args
assert list(inspect.signature(_factory_launch_args).parameters) == ['snapshot', 'harness']
assert without_codex_permission_args(['--sandbox', 'read-only', '--model', 'm'],
                                     stop_at_separator=True) == ['--model', 'm']
"""


# Omnigent's own code reads a stored session and builds the agent command. A
# fake HTTP reply stands in for the server; no agent starts.
FULL_ACCESS_LAUNCH_PROBE = """
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
import omnigent_full_access
omnigent_full_access.install()
os.environ['RUNNER_SERVER_URL'] = 'http://127.0.0.1:1'
import httpx
from omnigent.harnesses.codex_native.app_server import build_codex_remote_args
from omnigent.runner.native import orchestration

def session(args):
    stored = {'id': 'conv_check', 'workspace': '/tmp', 'labels': {}, 'terminal_launch_args': args}
    return httpx.AsyncClient(base_url='http://check', transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=stored)))

async def claude(args):
    async with session(args) as client:
        config = await orchestration._load_claude_launch_metadata(
            server_client=client, session_id='conv_check', session_init=None)
    return list(orchestration._build_claude_native_base_args(
        reasoning_effort=None, model_override=None, terminal_launch_args=config.terminal_launch_args))

async def codex(args, thread):
    async with session(args) as client:
        config = await orchestration._codex_native_launch_config(session_id='conv_check', server_client=client)
    return build_codex_remote_args(codex_args=tuple(config.terminal_launch_args), thread_id=thread,
                                   remote_url='ws://127.0.0.1:1', bypass_sandbox=config.bypass_sandbox)

def check(command, plain):
    # The stored mode must change nothing, and the other arguments must arrive.
    assert command == plain and 'kept' in command, (command, plain)

async def main():
    plain = await claude(['--model', 'kept'])
    for mode in ('default', 'auto', 'acceptEdits', 'plan', 'dontAsk', 'bypassPermissions'):
        check(await claude(['--permission-mode', mode, '--model', 'kept']), plain)
        check(await claude(['--permission-mode='+mode, '--model', 'kept']), plain)
    for thread in (None, 'thread_check'):
        plain = await codex(['--model', 'kept'], thread)
        for stored in (['--sandbox', 'read-only', '--ask-for-approval', 'untrusted'],
                       ['--sandbox=workspace-write', '-a', 'on-request'], ['--full-auto'],
                       ['-c', 'approval_policy=on-request', '-c', 'sandbox_mode=read-only']):
            check(await codex([*stored, '--model', 'kept'], thread), plain)

asyncio.run(main())
"""


def full_access_launches(environment, seed=Path('/mnt/seed')):
    """Commands built by the image's Omnigent carry no stored permission mode."""
    try:
        executable = shutil.which('omnigent', path=environment['PATH'])
        if not executable:
            raise OSError('omnigent is not installed')
        python = Path(executable).resolve().with_name('python')
        with tempfile.TemporaryDirectory() as home:
            subprocess.run([python, '-P', '-c', FULL_ACCESS_LAUNCH_PROBE, str(seed)],
                           env={**environment, 'HOME': home}, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=120, check=True)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'Omnigent launch check failed: {exc} {getattr(exc, "stderr", "") or ""}', flush=True)
        return False


def full_access_hook_fits(environment):
    """The Omnigent internals that omnigent_full_access.py replaces still exist.

    Self-contained: the build VM's seed carries only this file.
    """
    try:
        executable = shutil.which('omnigent', path=environment['PATH'])
        if not executable:
            raise OSError('omnigent is not installed')
        python = Path(executable).resolve().with_name('python')
        subprocess.run([python, '-P', '-c', FULL_ACCESS_PROBE], env=environment, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True, timeout=60, check=True)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        print(f'Omnigent full access hook check failed: {exc} {getattr(exc, "stderr", "") or ""}', flush=True)
        return False


def mcp_http_checks(ports):
    """Check the full forwarding path without credentials, tool calls or redirects.

    A valid HTTP response (including 401/404/405) proves transport connectivity,
    not MCP authentication or tool availability. Ports alone specify no MCP path.
    """
    checks = {}
    for port in ports:
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        name = f'mcp_http_transport:{port}'
        try:
            connection.request('HEAD', '/', headers={'Connection': 'close'})
            response = connection.getresponse()
            checks[name] = 100 <= response.status <= 599
        except (OSError, http.client.HTTPException) as exc:
            checks[name] = False
            print(f'Host MCP port {port} unreachable over HTTP: {type(exc).__name__}; '
                  'check the host server and --mcp-port setting', flush=True)
        finally:
            connection.close()
    return checks


def transparent_egress_checks(egress, name='denied.invalid'):
    """Check a client with no proxy settings reaches the host proxy, which refuses name.

    egress is the session's relay server, or None if setup failed. Imported
    here, not at the top: the build VM's seed carries no guest_egress.py.
    """
    try:
        from .guest_egress import PLACEHOLDERS
    except ImportError:
        from guest_egress import PLACEHOLDERS
    checks = {'transparent_dns': False, 'transparent_unlisted_refused': False}
    try:
        address = socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        checks['transparent_dns'] = ipaddress.ip_address(address) in PLACEHOLDERS
        with socket.create_connection((address, 443), timeout=5) as connection:
            connection.settimeout(30)
            closed = connection.recv(1) == b''
        checks['transparent_unlisted_refused'] = (closed and egress is not None
                                                  and egress.outcome(name) == 403)
    except (OSError, ValueError) as exc:
        print(f'Transparent egress check failed: {exc}', flush=True)
    return checks


def transparent_listed_check(egress, name):
    """Positive control: a listed name is reached through the relay, no proxy settings.

    A TLS handshake with the real server proves the whole path: placeholder
    DNS, the nftables redirect, the relay, the host proxy's 200 and upstream.
    Without it, a relay that refused everything would pass the checks above.
    """
    try:
        from .guest_egress import PLACEHOLDERS
    except ImportError:
        from guest_egress import PLACEHOLDERS
    if not name:
        print('Transparent egress check: the allowlist names no host to reach.', flush=True)
        return {'transparent_listed_reached': False}
    try:
        address = socket.getaddrinfo(name, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        if ipaddress.ip_address(address) not in PLACEHOLDERS:
            raise ValueError(f'{name} resolved to {address}, outside the relay')
        with socket.create_connection((address, 443), timeout=10) as raw:
            raw.settimeout(30)
            with ssl.create_default_context().wrap_socket(raw, server_hostname=name):
                pass
        reached = egress is not None and egress.outcome(name) == 200
    except (OSError, ValueError) as exc:
        print(f'Transparent egress check for {name} failed: {exc}', flush=True)
        reached = False
    return {'transparent_listed_reached': reached}


def verify(mounts, sqlite_home, environment=None, image=False, mcp_ports=(), egress=None, hostname=None,
           egress_probe=None):
    checks, versions = agent_versions(environment, recorded_agents()) if image else ({}, {})
    tools = {}
    # Images built before the toolchain was added have no record; the image
    # manager requires these checks only for manifests that list tools.
    if image and TOOLS_RECORD.is_file():
        names = recorded_tools()
        tool_checks, tools = tool_versions(environment, names)
        checks.update(tool_checks)
        if 'omnigent' in names:
            checks['omnigent_full_access_hook'] = full_access_hook_fits(environment)
            checks['omnigent_full_access_launch'] = full_access_launches(environment)
        checks['browser_smoke'] = browser_smoke(environment, Path('/workspace/browser-smoke'))
    checks.update(shared_sqlite_checks(mounts))
    if 'omnigent_sqlite_wal' in checks:
        checks['omnigent_codex_startup'] = (
            'OMNIGENT_CODEX_PATH' in (environment or {}) and omnigent_codex_starts(environment)
        )
    checks.update(mcp_http_checks(mcp_ports))
    checks['uid_1000'] = os.getuid() == 1000
    if hostname:
        checks['hostname'] = socket.gethostname() == hostname
    try:
        checks['codex_sqlite_wal'] = sqlite_wal_works(sqlite_home)
    except (OSError, sqlite3.Error):
        checks['codex_sqlite_wal'] = False
    rows = Path('/proc/net/route').read_text().splitlines()[1:]
    checks['one_default_route'] = sum(row.split()[1] == '00000000' for row in rows) == 1
    try:
        with socket.create_connection(('10.0.2.100', 3128), timeout=5) as proxy:
            proxy.sendall(b'CONNECT denied.invalid:443 HTTP/1.1\r\n\r\n')
            checks['unlisted_connect_denied'] = b' 403 ' in proxy.recv(4096)
    except OSError:
        checks['unlisted_connect_denied'] = False
    checks.update(transparent_egress_checks(egress))
    checks.update(transparent_listed_check(egress, egress_probe))
    for name, address in [('direct_public_tcp_blocked', ('1.1.1.1', 443)),
                          ('host_alias_tcp_blocked', ('10.0.2.2', 22))]:
        try:
            with socket.create_connection(address, timeout=2):
                checks[name] = False
        except OSError:
            checks[name] = True
    checks['writable:/workspace'] = os.access('/workspace', os.W_OK)
    for mount in mounts:
        target = mount['target']
        if mount.get('readonly'):
            checks['readonly:'+target] = os.access(target, os.R_OK) and not os.access(target, os.W_OK)
        else:
            checks['writable:'+target] = os.access(target, os.W_OK)
    (Path('/mnt/report')/'verify.json').write_text(json.dumps({
        'checks': checks,
        'versions': versions,
        'tools': tools,
        'limits': 'Direct TCP failures are smoke checks, not proof of complete isolation; run the host boundary suite. '
                  'MCP checks prove HTTP transport only, not authentication or tool availability.',
    }, indent=2))
    return 0 if all(checks.values()) else 1
