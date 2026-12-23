"""One omnigent VM per workspace; every launch in it is an SSH session.

The first launch in a folder starts a supervisor (sandbox.py --serve), which
boots the VM and manages shutdown after the last local terminal closes.
Launches in one Git worktree use the same root, regardless of launch order.
Each workspace keeps its own state, seeded from shared personal defaults.

Locks in each run folder (flock):
  supervisor.lock  held exclusively by the supervisor and its QEMU
  start.lock       serializes client joins and supervisor shutdown checks
  clients.lock     shared by every client for the life of its session; the
                   supervisor's exclusive lock on it means the last one left
One lock covers the whole cache:
  up.lock          held while a start compares its root with running VMs and
                   takes supervisor.lock, so overlapping roots cannot race
"""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys

try:
    from .runtime_support import private_directory, replace_file
    from .workspace_control import ShutdownTimer
except ImportError:
    from runtime_support import private_directory, replace_file
    from workspace_control import ShutdownTimer

SLUG_LENGTH = 40
SUPERVISORS = []
GUEST_USER = 'fedora'
# Recorded only for VMs that power off by themselves, so not for `,omni up`.
TIMER_SETTINGS = ('grace (seconds)', 'unattended limit (seconds)')


# ---------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------

def slug(name):
    """Hostname-safe form of a folder name."""
    text = re.sub(r'[^a-z0-9-]+', '-', name.lower()).strip('-')[:SLUG_LENGTH].strip('-')
    return text or 'project'


def workspace_key(root):
    """Folder name for this root's run and state folders; unique per path."""
    return f'{slug(root.name)}-{hashlib.sha256(str(root).encode()).hexdigest()[:8]}'


# ---------------------------------------------------------------------
# Locks
# ---------------------------------------------------------------------

def open_lock(path):
    return os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)


def exclusively_held(path):
    """True when another process holds an exclusive flock on path."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def write_json(path, value):
    replace_file(path.parent, path.name, json.dumps(value).encode())


def running_vm(vm_cache, root):
    """The run folder of a running VM rooted at root, or None."""
    run = vm_cache/workspace_key(root)
    launch = read_json(run/'launch.json')
    # The recorded root guards against a hash collision.
    if launch and launch.get('root') == str(root) and exclusively_held(run/'supervisor.lock'):
        return run
    return None


def git_root(folder):
    """The nearest enclosing Git worktree, or None."""
    # Worktrees and submodules have a .git file. Never follow its pointer
    # to add a second writable export or run project commands on the host.
    for candidate in [folder, *folder.parents]:
        marker = candidate/'.git'
        if marker.is_dir() or marker.is_file():
            return candidate
    return None


def fixed_root(cwd):
    """An explicit root or the nearest Git worktree, independent of running VMs."""
    override = os.environ.get('SANDBOX_OMNIGENT_ROOT')
    if override:
        root = Path(override).expanduser().resolve(strict=True)
        if not root.is_dir() or not cwd.is_relative_to(root):
            raise ValueError('SANDBOX_OMNIGENT_ROOT must be the current directory or an ancestor')
        return root
    return git_root(cwd)


def find_root(cwd, vm_cache):
    root = fixed_root(cwd)
    if root:
        return root
    for candidate in [*reversed(cwd.parents), cwd]:
        if running_vm(vm_cache, candidate):
            return candidate
    return cwd


def check_workspace(cwd, root, vm_cache, state_root):
    """Explain changes to writable scope, state selection and linked Git metadata."""
    if cwd != root:
        print(f'Omnigent writable workspace: {root}', file=sys.stderr)
        for folder in [cwd, *cwd.parents]:
            if folder == root:
                break
            old = state_root/workspace_key(folder)
            if old.is_dir():
                print(f'Previous Omnigent state at {old}. To reopen it, use '
                      f'SANDBOX_OMNIGENT_ROOT={shlex.quote(str(folder))} ,omni', file=sys.stderr)
    for folder in [cwd, *cwd.parents]:
        marker = folder/'.git'
        if marker.is_file():
            print(f'Git metadata referenced by {marker} may be unavailable inside the VM. '
                  'Only the workspace is exported for this project.', file=sys.stderr)
            break
        if folder == root:
            break
    refuse_overlap(root, vm_cache)


def refuse_overlap(root, vm_cache):
    """Never export a folder that a VM from `,omni up`, or an old one, already has."""
    # Older supervisors keyed state by the first launch folder. Do not
    # silently create an overlapping VM during an upgrade.
    for record in vm_cache.glob('*/launch.json'):
        launch = read_json(record)
        if not isinstance(launch, dict) or not isinstance(launch.get('root'), str):
            continue
        other = Path(launch['root'])
        if other == root or not (root.is_relative_to(other) or other.is_relative_to(root)):
            continue
        if launch.get('explicit') and running_vm(vm_cache, other):
            raise RuntimeError(f'{root} overlaps {other}, which ,omni up is running. '
                               f'Work in {other}, or stop it first with ,omni stop {shlex.quote(str(other))}')
        if not (record.parent/'settings.json').exists() and running_vm(vm_cache, other):
            raise RuntimeError(f'An older workspace VM is running in {other}. '
                               'Close its terminals before opening this workspace.')


def effective_settings(args, disk, allow_file, mounts):
    """Compare resolved inputs, including the exact allowlist the proxy reads."""
    info = disk.stat()
    return {
        'MCP ports': sorted(set(args.mcp_port)),
        'allowlist': hashlib.sha256(allow_file.read_text().encode()).hexdigest(),
        'mounts': {mount['target']: mount['source'] for mount in mounts},
        'image': [str(disk), info.st_dev, info.st_ino, info.st_mtime_ns],
        'CPUs': args.cpus,
        'memory (MiB)': args.memory_mib,
        'proxy idle timeout': args.idle_timeout,
    }


def timer_settings():
    timer = ShutdownTimer()
    return dict(zip(TIMER_SETTINGS, (timer.grace, timer.maximum)))


def record_settings(args, disk, snapshot, mounts):
    settings = effective_settings(args, disk, snapshot, mounts)
    if args.owner_fd is None:
        settings.update(timer_settings())
    write_json(args.serve/'settings.json', settings)


def check_settings(run, root, runtime_args, state_mount):
    """Reject changes in access. Other settings can wait for a restart."""
    try:
        from .sandbox import argument_parser, launch_settings
    except ImportError:
        from sandbox import argument_parser, launch_settings
    args = argument_parser().parse_args([*runtime_args, '--workspace', str(root), '--mount', state_mount])
    mounts = launch_settings(args.mount, [], [], [])['mounts']
    requested = effective_settings(args, args.disk.resolve(strict=True), args.allow_file, mounts)
    active = read_json(run/'settings.json')
    if not isinstance(active, dict) or not active:
        raise RuntimeError('Cannot verify permissions for this running VM. Close it before joining.')
    if any(name in active for name in TIMER_SETTINGS):
        requested.update(timer_settings())
    changes = []
    for name, value in requested.items():
        current = active.get(name)
        if current == value or (name in TIMER_SETTINGS and name not in active):
            continue
        if name == 'mounts':
            if isinstance(current, dict):
                changed = sorted(key for key in current.keys() | value.keys() if current.get(key) != value.get(key))
                changes.append('state mounts differ at ' + ', '.join(changed))
            else:
                changes.append('cannot verify state mounts')
        elif name == 'allowlist':
            changes.append('allowlist contents differ')
        elif name == 'MCP ports':
            changes.append(f'MCP ports in use {current}, requested {value}')
        else:
            print(f'workspace VM: {name} in use {current}, requested {value}. '
                  'Use ,omni restart to apply changes.', file=sys.stderr)
    if changes:
        raise RuntimeError('. '.join(changes) + '. Refusing to join. Use ,omni restart when idle.')


# ---------------------------------------------------------------------
# Omnigent state
# ---------------------------------------------------------------------

def read_regular(path, limit=1024*1024):
    """Read a regular file, never through a symlink.

    State folders are guest-writable while a VM runs; a planted link must not
    copy a host file into another VM's state.
    """
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, 'rb') as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError(f'not a regular file: {path}')
        data = source.read(limit+1)
    if len(data) > limit:
        raise ValueError(f'larger than {limit} bytes: {path}')
    return data


def personal_defaults(source):
    """Select simple defaults, leaving identity and provider secrets behind."""
    try:
        data = read_regular(source/'config.yaml')
    except FileNotFoundError:
        return None
    try:
        import yaml
    except ImportError:
        raise ValueError('install PyYAML for Python 3 to copy Omnigent defaults') from None
    try:
        config = yaml.safe_load(data) or {}
    except (yaml.YAMLError, RecursionError):
        raise ValueError('cannot parse Omnigent config.yaml') from None
    if not isinstance(config, dict):
        raise ValueError('expected a mapping in Omnigent config.yaml')
    selected = {key: config[key] for key in ('server', 'default_agent', 'model')
                if isinstance(config.get(key), str)}
    harness = config.get('harness')
    if isinstance(harness, dict):
        harness = harness.get('default')
    if isinstance(harness, str):
        selected['harness'] = {'default': harness}
    return yaml.safe_dump(selected).encode() if selected else None


def seed_defaults(source, target, *, importing=False):
    """Copy defaults once. Never overwrite a workspace's own login."""
    if source.is_symlink():
        raise ValueError('the login source must not be a symlink')
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if importing:
                raise RuntimeError('shared Omnigent state is in use') from None
            return
        config = target/'config.yaml'
        tokens = target/'auth_tokens.json'
        if not importing and (config.exists() or config.is_symlink()):
            return
        has_login = tokens.exists() and not tokens.is_symlink()
        if importing and (has_login or tokens.is_symlink()):
            raise RuntimeError('shared login already exists. Sign in again using single mode to replace it.')
        defaults = personal_defaults(source) if not config.exists() else None
        if not has_login:
            try:
                data = read_regular(source/'auth_tokens.json')
            except FileNotFoundError:
                if importing:
                    raise RuntimeError(f'no login found in {source}') from None
                print('omnigent: no shared login. Sign in here, then use ,omni import-login . '
                      'on the host to seed future projects.', file=sys.stderr)
            else:
                replace_file(target, 'auth_tokens.json', data)
                print(f'omnigent: copied the login from {source}', file=sys.stderr)
        if defaults:
            replace_file(target, 'config.yaml', defaults)
    finally:
        os.close(fd)


def prepare_state(root, state_root, shared):
    """Use the shared folder as the only source for new workspaces."""
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = state_root/workspace_key(root)
    private_directory(state)
    try:
        seed_defaults(shared, state)
    except (OSError, ValueError) as exc:
        print(f'omnigent: could not copy defaults ({exc}). Log in inside the VM.', file=sys.stderr)
    return state


# ---------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------

def ssh_argv(run, cid, relative, command, tty, ssh='ssh'):
    keys = run/'ssh'
    proxy = shlex.join([sys.executable, str(Path(__file__).resolve()), 'ssh-proxy', str(cid)])
    return [
        ssh, '-F', '/dev/null', '-i', str(keys/'client_ed25519'),
        '-o', 'IdentitiesOnly=yes', '-o', 'IdentityAgent=none',
        '-o', f'UserKnownHostsFile="{keys/"known_hosts"}"', '-o', 'GlobalKnownHostsFile=/dev/null',
        '-o', 'StrictHostKeyChecking=yes', '-o', 'HostKeyAlias=llm-sandbox',
        '-o', 'BatchMode=yes', '-o', 'LogLevel=ERROR',
        '-o', 'ForwardAgent=no', '-o', 'ForwardX11=no', '-o', 'SendEnv=LANG LC_*',
        # ssh expands % in ProxyCommand.
        '-o', 'ProxyCommand='+proxy.replace('%', '%%'), '-o', 'ProxyUseFdpass=yes',
        '-tt' if tty else '-T', f'{GUEST_USER}@workspace-vm', '--',
        shlex.join([str(relative), *command]),
    ]


class StartupBusy(Exception):
    """Another start holds up.lock."""


def reserve_start(run, root, runtime_args):
    """Record root and return its supervisor.lock, held, for the supervisor.

    Never waits for up.lock: the caller holds start.lock, which `,omni up`
    takes while it holds up.lock.
    """
    # Keep environment values and credentials out of the launch record.
    disk = runtime_args.index('--disk')
    startup = open_lock(run.parent/'up.lock')
    try:
        try:
            fcntl.flock(startup, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise StartupBusy from None
        refuse_overlap(root, run.parent)
        write_json(run/'launch.json', {'root': str(root), 'runtime_args': runtime_args[disk:disk+2]})
        supervisor = open_lock(run/'supervisor.lock')
        try:
            # start.lock keeps other starts out, so only a brief probe can hold it.
            fcntl.flock(supervisor, fcntl.LOCK_EX)
        except BaseException:
            os.close(supervisor)
            raise
        return supervisor
    finally:
        os.close(startup)


def start_supervisor(run, root, runtime_args, state_mount, sandbox):
    """Start sandbox.py --serve for root and wait for its ready or error line."""
    supervisor = reserve_start(run, root, runtime_args)
    try:
        read_end = launch_supervisor(run, root, runtime_args, state_mount, sandbox, supervisor)
    finally:
        os.close(supervisor)
    with os.fdopen(read_end) as status:
        line = status.readline().strip()
    if line != 'ready':
        tail = ''.join((run/'supervisor.log').read_text(errors='replace').splitlines(keepends=True)[-15:])
        reason = line.removeprefix('error: ') or 'the supervisor exited before the VM was ready'
        raise RuntimeError(f'{reason}\n--- {run}/supervisor.log (end) ---\n{tail}')


def launch_supervisor(run, root, runtime_args, state_mount, sandbox, supervisor):
    """Hand the reserved lock to a new supervisor. Returns its status pipe."""
    print(f'Starting the omnigent VM for {root}…', file=sys.stderr, flush=True)
    read_end, write_end = os.pipe()
    argv = [sys.executable, str(sandbox), *runtime_args,
            '--serve', str(run), '--status-fd', str(write_end),
            '--supervisor-lock-fd', str(supervisor),
            '--workspace', str(root), '--project-name', root.name,
            '--hostname', slug(root.name), '--mount', state_mount]
    with (run/'supervisor.log').open('w') as log:
        # Its own session: the supervisor outlives this terminal. It inherits
        # supervisor.lock only: close_fds keeps this client's shared lock out.
        # Kept referenced: it is meant to outlive this call, and often this process.
        # Same working folder as the client, so relative paths in
        # runtime_args (SANDBOX_ALLOW_FILE, SANDBOX_QEMU_DISK, ...) still work.
        SUPERVISORS.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                            pass_fds=(write_end, supervisor), start_new_session=True))
    os.close(write_end)
    return read_end


UP_HINT = 'Run ,omni up first.'


def started_by_up(run):
    return (read_json(run/'launch.json') or {}).get('explicit') is True


def refuse_stopping(run, root):
    """A VM from `,omni up` that is shutting down takes no new sessions."""
    if (run/'stopping').exists() and exclusively_held(run/'supervisor.lock'):
        raise RuntimeError(f'the VM for {root} is shutting down. Wait, then run ,omni up.')


def with_permission_default(command, flag):
    """Put a legacy permission flag right after the harness name."""
    for index, word in enumerate(command):
        if word in ('claude', 'codex'):
            return [*command[:index+1], flag, *command[index+1:]]
    return command


def acquire_vm(cwd, vm_cache, start, validate=None):
    """Find or start the VM for cwd. Returns (root, run, clients lock fd).

    start(run, root) starts a supervisor for root and returns when it is ready.
    """
    while True:
        root = find_root(cwd, vm_cache)
        run = vm_cache/workspace_key(root)
        private_directory(run)
        refuse_stopping(run, root)
        start_lock = open_lock(run/'start.lock')
        clients = None
        explicit = False
        try:
            try:
                fcntl.flock(start_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('Waiting for the workspace VM to start…', file=sys.stderr, flush=True)
                explicit = started_by_up(run)
                fcntl.flock(start_lock, fcntl.LOCK_EX)
                refuse_stopping(run, root)
            clients = open_lock(run/'clients.lock')
            try:
                fcntl.flock(clients, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                # The supervisor holds it: it is powering off. Wait, then search again.
                os.close(clients)
                clients = None
                os.close(start_lock)
                start_lock = None
                print('The workspace VM is powering off; waiting…', file=sys.stderr, flush=True)
                waiter = open_lock(run/'supervisor.lock')
                fcntl.flock(waiter, fcntl.LOCK_SH)
                os.close(waiter)
                continue
            if exclusively_held(run/'supervisor.lock'):
                recorded = (read_json(run/'launch.json') or {}).get('root')
                if recorded != str(root):
                    raise RuntimeError(f'{run} belongs to a VM for {recorded}, not {root}; '
                                       'end that VM, or remove the folder once it has stopped')
            else:
                if explicit:
                    raise RuntimeError(f'the VM for {root} did not start. {UP_HINT}')
                if root != cwd and root != fixed_root(cwd):
                    # The VM above stopped after the search; search again.
                    os.close(clients)
                    clients = None
                    continue
                try:
                    start(run, root)
                except StartupBusy:
                    # Let go of start.lock, wait, then search again.
                    os.close(clients)
                    os.close(start_lock)
                    clients = start_lock = None
                    print('Waiting for another workspace to start…', file=sys.stderr, flush=True)
                    waiter = open_lock(vm_cache/'up.lock')
                    fcntl.flock(waiter, fcntl.LOCK_SH)
                    os.close(waiter)
                    continue
            # Keep start.lock until access checks pass. A rejected join must
            # not reset the unattended timer.
            if validate:
                validate(run, root)
            result, clients = (root, run, clients), None
            return result
        finally:
            if clients is not None:
                os.close(clients)
            if start_lock is not None:
                os.close(start_lock)


def run_session(run, root, cwd, command, ssh):
    info = read_json(run/'vm.json')
    if not info or type(info.get('cid')) is not int:
        raise RuntimeError(f'the workspace VM gave no vsock address; see {run}/supervisor.log')
    argv = ssh_argv(run, info['cid'], cwd.relative_to(root), command, sys.stdin.isatty(), ssh)
    child = subprocess.Popen(argv)

    def forward(signum, frame):
        child.send_signal(signum)
    # Ctrl-C belongs to the remote program; ssh carries it. Termination
    # reaches ssh, and this process keeps its lock until ssh has gone.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, forward)
    returncode = child.wait()
    if returncode == 255:
        print(f'\nworkspace VM: SSH failed; see {run}/supervisor.log', file=sys.stderr)
    return returncode


def attach(args, runtime_args, command):
    cwd = Path(args.cwd).resolve(strict=True)
    vm_cache = Path(args.vm_cache).expanduser().resolve()
    private_directory(vm_cache)
    sandbox = Path(args.sandbox or Path(__file__).with_name('sandbox.py'))
    ssh = shutil.which('ssh')
    if not ssh:
        raise RuntimeError('a workspace VM needs ssh on the host')

    state_root = Path(args.state_root).expanduser()
    check_workspace(cwd, find_root(cwd, vm_cache), vm_cache, state_root)

    def start(run, root):
        state = prepare_state(root, state_root, Path(args.shared_state).expanduser())
        start_supervisor(run, root, runtime_args, f'{state}:{args.state_target}', sandbox)

    def validate(run, root):
        state = state_root/workspace_key(root)
        check_settings(run, root, runtime_args, f'{state}:{args.state_target}')

    root, run, clients = acquire_vm(cwd, vm_cache, start, validate)
    try:
        if root != cwd:
            print(f'Joining the omnigent VM for {root}.', file=sys.stderr, flush=True)
        if args.permission_default and not started_by_up(run):
            # VMs from `,omni up` give every session full access by policy.
            command = with_permission_default(command, args.permission_default)
        return run_session(run, root, cwd, command, ssh)
    finally:
        os.close(clients)


def once(args, runtime_args, command):
    """One VM for one command (--check, batch), on this workspace's state."""
    cwd = Path(args.cwd).resolve(strict=True)
    vm_cache = Path(args.vm_cache).expanduser().resolve()
    root = find_root(cwd, vm_cache)
    check_workspace(cwd, root, vm_cache, Path(args.state_root).expanduser())
    state = prepare_state(root, Path(args.state_root).expanduser(), Path(args.shared_state).expanduser())
    sandbox = Path(args.sandbox or Path(__file__).with_name('sandbox.py'))
    argv = [sys.executable, str(sandbox), *runtime_args,
            '--workspace', str(root), '--project-name', root.name, '--hostname', slug(root.name),
            '--mount', f'{state}:{args.state_target}']
    if cwd != root:
        argv.extend(['--project-relative', str(cwd.relative_to(root))])
    argv.extend(['--command', *command])
    os.execv(argv[0], argv)


def ssh_proxy(cid):
    """ProxyCommand with ProxyUseFdpass: hand ssh a connected vsock socket."""
    connection = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    connection.connect((cid, 22))
    with socket.socket(fileno=os.dup(1)) as channel:
        socket.send_fds(channel, [b'\0'], [connection.fileno()])
    connection.close()
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='action', required=True)
    cache = Path(os.environ.get('XDG_CACHE_HOME', str(Path.home()/'.cache')))/'llm-sandbox/omnigent-vm'
    for name in ('attach', 'once', 'up'):
        sub = commands.add_parser(name)
        sub.add_argument('--cwd', default='.')
        sub.add_argument('--state-root', required=True, help='parent of the per-workspace omnigent folders')
        sub.add_argument('--shared-state', required=True, help='the shared omnigent folder, a login source')
        sub.add_argument('--state-target', required=True, help='guest path of the omnigent folder')
        sub.add_argument('--sandbox', help='path of sandbox.py')
        sub.add_argument('--vm-cache', default=str(cache))
        if name == 'attach':
            sub.add_argument('--permission-default', help='flag for VMs that have no permission policy')
        elif name == 'up':
            sub.add_argument('--path', action='append', default=[], help='workspace to start (repeatable)')
    proxy = commands.add_parser('ssh-proxy')
    proxy.add_argument('cid', type=int)
    # attach, once and up: OPTIONS -- SANDBOX.PY OPTIONS --command ARGV...
    tail = []
    if '--' in argv:
        index = argv.index('--')
        argv, tail = argv[:index], argv[index+1:]
    args = parser.parse_args(argv)
    try:
        if args.action == 'ssh-proxy':
            return ssh_proxy(args.cid)
        if '--command' not in tail:
            parser.error(f'{args.action} needs -- SANDBOX OPTIONS --command ARGV...')
        index = tail.index('--command')
        if args.action == 'up':
            try:
                from .workspace_up import up
            except ImportError:
                from workspace_up import up
            return up(args, tail[:index])
        run = attach if args.action == 'attach' else once
        return run(args, tail[:index], tail[index+1:])
    except (OSError, RuntimeError, ValueError) as exc:
        print(f'workspace VM: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
