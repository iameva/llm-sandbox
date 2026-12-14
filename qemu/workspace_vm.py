"""One omnigent VM per workspace; every launch in it is an SSH session.

The first launch in a folder starts a supervisor (sandbox.py --serve), which
boots the VM and powers it off once its last session ends. A launch in a
subfolder joins the root-most running VM above it. Each workspace keeps its
own omnigent state folder, seeded with the newest omnigent login.

Locks in each run folder (flock):
  supervisor.lock  held exclusively by the supervisor and its QEMU
  start.lock       held by a client while it looks for or starts a supervisor
  clients.lock     shared by every client for the life of its session; the
                   supervisor's exclusive lock on it means the last one left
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
except ImportError:
    from runtime_support import private_directory, replace_file

SLUG_LENGTH = 40
SUPERVISORS = []
GUEST_USER = 'fedora'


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


def find_root(cwd, vm_cache):
    """The root-most folder at or above cwd with a running VM, else cwd."""
    for candidate in [*reversed(cwd.parents), cwd]:
        if running_vm(vm_cache, candidate):
            return candidate
    return cwd


# ---------------------------------------------------------------------
# Omnigent state
# ---------------------------------------------------------------------

def strip_host_block(text):
    """Drop the top-level host: block, the shape yaml.safe_dump writes.

    omnigent then makes a new host id and takes the VM hostname as its name.
    """
    kept = []
    skipping = False
    for line in text.splitlines(keepends=True):
        if re.match(r'host:(\s|$)', line):
            skipping = True
            continue
        if skipping and (line[:1] in (' ', '\t', '-') or not line.strip()):
            continue
        skipping = False
        kept.append(line)
    return ''.join(kept)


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


def newest_login(folders):
    """The folder whose auth_tokens.json changed last, or None. Symlinks do not count."""
    best = None
    for folder in folders:
        try:
            info = (folder/'auth_tokens.json').lstat()
        except OSError:
            continue
        if folder.is_symlink() or not stat.S_ISREG(info.st_mode):
            continue
        if best is None or info.st_mtime > best[0]:
            best = (info.st_mtime, folder)
    return best[1] if best else None


def prepare_state(root, state_root, shared):
    """Make this workspace's omnigent folder; seed it if omnigent has not set it up."""
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    state = state_root/workspace_key(root)
    private_directory(state)
    if (state/'config.yaml').exists():
        return state
    # The sandbox holds this same lock while a VM uses the folder.
    fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return state  # In use; whoever holds it has a working folder.
        others = [shared, *(path for path in state_root.iterdir() if path != state and path.is_dir())]
        try:
            source = newest_login(others)
            if source is None:
                print('omnigent: no login found to copy; log in inside the VM once.', file=sys.stderr)
                return state
            tokens = read_regular(source/'auth_tokens.json')
            try:
                config = read_regular(source/'config.yaml').decode()
            except FileNotFoundError:
                config = None
            replace_file(state, 'auth_tokens.json', tokens)
            if config is not None:
                # Last, so a folder seeded part-way seeds again next time.
                replace_file(state, 'config.yaml', strip_host_block(config).encode())
            print(f'omnigent: copied the login from {source}', file=sys.stderr)
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            print(f'omnigent: could not copy a login ({exc}); log in inside the VM once.', file=sys.stderr)
        return state
    finally:
        os.close(fd)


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


def start_supervisor(run, root, runtime_args, state_mount, sandbox):
    """Start sandbox.py --serve for root and wait for its ready or error line."""
    write_json(run/'launch.json', {'root': str(root), 'runtime_args': runtime_args})
    read_end, write_end = os.pipe()
    argv = [sys.executable, str(sandbox), *runtime_args,
            '--serve', str(run), '--status-fd', str(write_end),
            '--workspace', str(root), '--project-name', root.name,
            '--hostname', slug(root.name), '--mount', state_mount]
    with (run/'supervisor.log').open('w') as log:
        # Its own session: the supervisor outlives this terminal. No inherited
        # locks: close_fds keeps this client's shared lock out of it.
        # Kept referenced: it is meant to outlive this call, and often this process.
        # Same working folder as the client, so relative paths in
        # runtime_args (SANDBOX_ALLOW_FILE, SANDBOX_QEMU_DISK, ...) still work.
        SUPERVISORS.append(subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                            pass_fds=(write_end,), start_new_session=True))
    os.close(write_end)
    with os.fdopen(read_end) as status:
        line = status.readline().strip()
    if line != 'ready':
        tail = ''.join((run/'supervisor.log').read_text(errors='replace').splitlines(keepends=True)[-15:])
        reason = line.removeprefix('error: ') or 'the supervisor exited before the VM was ready'
        raise RuntimeError(f'{reason}\n--- {run}/supervisor.log (end) ---\n{tail}')


def acquire_vm(cwd, vm_cache, start):
    """Find or start the VM for cwd. Returns (root, run, clients lock fd).

    start(run, root) starts a supervisor for root and returns when it is ready.
    """
    while True:
        root = find_root(cwd, vm_cache)
        run = vm_cache/workspace_key(root)
        private_directory(run)
        start_lock = open_lock(run/'start.lock')
        clients = None
        try:
            try:
                fcntl.flock(start_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print('Waiting for the workspace VM to start…', file=sys.stderr, flush=True)
                fcntl.flock(start_lock, fcntl.LOCK_EX)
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
                if root != cwd:
                    # The VM above stopped after the search; search again.
                    os.close(clients)
                    clients = None
                    continue
                start(run, root)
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

    def start(run, root):
        state = prepare_state(root, Path(args.state_root).expanduser(), Path(args.shared_state).expanduser())
        print(f'Starting the omnigent VM for {root}…', file=sys.stderr, flush=True)
        start_supervisor(run, root, runtime_args, f'{state}:{args.state_target}', sandbox)

    root, run, clients = acquire_vm(cwd, vm_cache, start)
    try:
        launch = read_json(run/'launch.json') or {}
        if launch.get('runtime_args') != runtime_args:
            print('workspace VM: this launch asks for other VM settings than the running VM uses; '
                  'end its sessions to apply them.', file=sys.stderr)
        if root != cwd:
            print(f'Joining the omnigent VM for {root}.', file=sys.stderr, flush=True)
        return run_session(run, root, cwd, command, ssh)
    finally:
        os.close(clients)


def once(args, runtime_args, command):
    """One VM for one command (--check, batch), on this workspace's state."""
    root = Path(args.cwd).resolve(strict=True)
    state = prepare_state(root, Path(args.state_root).expanduser(), Path(args.shared_state).expanduser())
    sandbox = Path(args.sandbox or Path(__file__).with_name('sandbox.py'))
    argv = [sys.executable, str(sandbox), *runtime_args,
            '--workspace', str(root), '--project-name', root.name, '--hostname', slug(root.name),
            '--mount', f'{state}:{args.state_target}', '--command', *command]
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
    for name in ('attach', 'once'):
        sub = commands.add_parser(name)
        sub.add_argument('--cwd', default='.')
        sub.add_argument('--state-root', required=True, help='parent of the per-workspace omnigent folders')
        sub.add_argument('--shared-state', required=True, help='the shared omnigent folder, a login source')
        sub.add_argument('--state-target', required=True, help='guest path of the omnigent folder')
        sub.add_argument('--sandbox', help='path of sandbox.py')
        if name == 'attach':
            sub.add_argument('--vm-cache', default=str(cache))
    proxy = commands.add_parser('ssh-proxy')
    proxy.add_argument('cid', type=int)
    # attach and once: OPTIONS -- SANDBOX.PY OPTIONS --command ARGV...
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
        run = attach if args.action == 'attach' else once
        return run(args, tail[:index], tail[index+1:])
    except (OSError, RuntimeError, ValueError) as exc:
        print(f'workspace VM: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
