"""`,omni up`: start workspace VMs and own them from one foreground terminal.

Each VM's supervisor holds the read end of its own lifetime pipe and only this
process holds the write end. Closing it, or dying in any way, stops that VM.
A supervisor never outlives its owner, and an owner can never stop a VM that
somebody else started later in the same folder.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import os
from pathlib import Path
import re
import select
import shlex
import signal
import subprocess
import sys
import time

try:
    from . import workspace_vm as vm
    from .runtime_support import private_directory, replace_file
    from .workspace_control import request
except ImportError:
    import workspace_vm as vm
    from runtime_support import private_directory, replace_file
    from workspace_control import request

POLL_SECONDS = .2
STATUS_SECONDS = 2
FORCE_SECONDS = 15
START_LOCK_SECONDS = 5


@dataclass
class Workspace:
    root: Path
    run: Path
    state: Path
    name: str = ''
    process: subprocess.Popen = None
    owner: int = None         # write end of the lifetime pipe
    status: int = None        # read end of the readiness pipe
    start_lock: int = None    # held until ready, so that joins wait
    supervisor_lock: int = None
    message: bytes = b''
    ready: bool = False
    shown: str = ''

    def close(self, *names):
        for name in names or ('owner', 'status', 'start_lock', 'supervisor_lock'):
            fd = getattr(self, name)
            if fd is not None:
                os.close(fd)
                setattr(self, name, None)


def say(text='', error=False):
    """Print without failing when the terminal has gone away."""
    try:
        print(text, file=sys.stderr if error else sys.stdout, flush=True)
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------
# Selection
# ---------------------------------------------------------------------

def select_roots(paths, cwd):
    """Resolve every requested workspace before anything starts."""
    if paths:
        # SANDBOX_OMNIGENT_ROOT names one folder, so it only applies to `up` alone.
        folders = [Path(path).expanduser() for path in paths]
        for folder in folders:
            if not folder.is_dir():
                raise ValueError(f'no such folder: {folder}')
        folders = [folder.resolve(strict=True) for folder in folders]
        roots = [vm.git_root(folder) or folder for folder in folders]
    else:
        roots = [vm.fixed_root(cwd) or cwd]
    roots = sorted(set(roots))
    for index, root in enumerate(roots):
        for other in roots[index+1:]:
            if other.is_relative_to(root):
                raise ValueError(f'{other} is inside {root}. Start only one of them.')
    return roots


def running_roots(cache):
    """Roots of all running or starting VMs, found through their locks."""
    roots = {}
    for record in cache.glob('*/launch.json'):
        launch = vm.read_json(record)
        if isinstance(launch, dict) and isinstance(launch.get('root'), str):
            root = Path(launch['root'])
            if vm.running_vm(cache, root) == record.parent:
                roots[root] = launch
    return roots


# ---------------------------------------------------------------------
# Host names
# ---------------------------------------------------------------------

def load_config(state):
    """The workspace's Omnigent settings. The guest can write this file."""
    try:
        import yaml
    except ImportError:
        raise RuntimeError('install PyYAML for Python 3 to use ,omni up') from None
    try:
        data = vm.read_regular(state/'config.yaml')
    except FileNotFoundError:
        return {}
    try:
        config = yaml.safe_load(data) or {}
    except (yaml.YAMLError, RecursionError):
        raise ValueError(f'cannot parse {state}/config.yaml') from None
    if not isinstance(config, dict):
        raise ValueError(f'expected a mapping in {state}/config.yaml')
    return config


def host_name(state):
    host = load_config(state).get('host')
    name = host.get('name') if isinstance(host, dict) else None
    # The guest can write this, and it reaches the terminal.
    return name if isinstance(name, str) and name.isprintable() and 0 < len(name) <= 64 else None


def store_host_name(state, name):
    """Omnigent completes a host section that has a name but no ID."""
    import yaml
    config = load_config(state)
    host = config.get('host')
    config['host'] = {**(host if isinstance(host, dict) else {}), 'name': name}
    replace_file(state, 'config.yaml', yaml.safe_dump(config).encode())


def valid_hostname(name):
    return name if re.fullmatch(r'[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?', name) else vm.slug(name)


def unused_name(item, stored, others):
    """The folder name with part of the key. A folder can already have that name."""
    base = name = f'{vm.slug(item.root.name)}-{item.state.name[-8:]}'
    taken = {*others, *(name for state, name in stored.items() if state != item.state)}
    number = 2
    while name in taken:
        name = f'{base}-{number}'
        number += 1
    return name


def assign_names(workspaces, state_root, running=()):
    """Give each workspace one lasting name. Call with none of them running.

    A stored name stays. When two workspaces already share one, the first key
    in sorted order keeps it, whichever starts first, so the result is stable.
    A running host is never renamed, so its name is always taken.
    Returns (workspace, error) for each one whose name cannot be stored.
    """
    failures = []
    requested = {item.state for item in workspaces}
    others = {}
    for folder in state_root.iterdir():
        if folder in requested or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            name = host_name(folder)
        except (OSError, ValueError):
            continue  # An unreadable neighbour must not block this workspace.
        if name:
            others.setdefault(name, []).append(folder.name)
    stored = {item.state: host_name(item.state) for item in workspaces}
    # Named workspaces first, so a new one never takes an existing name.
    for item in sorted(workspaces, key=lambda item: (stored[item.state] is None, item.root)):
        key = item.state.name
        plain = vm.slug(item.root.name)
        name = stored[item.state]
        if name is None:
            taken = plain in others or plain in [n for s, n in stored.items() if s != item.state]
            name = unused_name(item, stored, others) if taken else plain
        else:
            sharing = others.get(name, []) + [s.name for s, n in stored.items() if n == name and s != item.state]
            if any(other < key or other in running for other in sharing):
                name = unused_name(item, stored, others)
        if name != stored[item.state]:
            try:
                store_host_name(item.state, name)
            except (OSError, ValueError) as exc:
                failures.append((item, exc))
                continue
            stored[item.state] = name
        item.name = name
    return failures


# ---------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------

@contextmanager
def startup_lock(cache):
    """One `up` at a time compares roots, chooses names and reserves folders."""
    fd = vm.open_lock(cache/'up.lock')
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def reserve(item):
    """Take the workspace, or return False if a VM already runs or starts there."""
    deadline = time.monotonic() + START_LOCK_SECONDS
    while True:
        if vm.exclusively_held(item.run/'supervisor.lock'):
            return False
        item.start_lock = vm.open_lock(item.run/'start.lock')
        item.supervisor_lock = vm.open_lock(item.run/'supervisor.lock')
        try:
            fcntl.flock(item.start_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            # Handed to the supervisor below, so the folder is never free in between.
            fcntl.flock(item.supervisor_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            item.close('start_lock', 'supervisor_lock')
            if time.monotonic() >= deadline:
                raise RuntimeError(f'another command is starting {item.root}. Try again.') from None
            time.sleep(.1)


def spawn(item, runtime_args, state_target, sandbox):
    for name in ('vm.json', 'stopping', 'settings.json', 'control.sock'):
        (item.run/name).unlink(missing_ok=True)
    disk = runtime_args.index('--disk')
    vm.write_json(item.run/'launch.json', {
        'root': str(item.root), 'runtime_args': runtime_args[disk:disk+2],
        'explicit': True, 'name': item.name})
    owner_read, item.owner = os.pipe()
    item.status, status_write = os.pipe()
    argv = [sys.executable, str(sandbox), *runtime_args,
            '--serve', str(item.run), '--status-fd', str(status_write),
            '--owner-fd', str(owner_read), '--supervisor-lock-fd', str(item.supervisor_lock),
            '--workspace', str(item.root), '--project-name', item.root.name,
            '--hostname', valid_hostname(item.name), '--mount', f'{item.state}:{state_target}']
    try:
        with (item.run/'supervisor.log').open('w') as log:
            # Its own session: Ctrl-C reaches only this process.
            item.process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                pass_fds=(status_write, owner_read, item.supervisor_lock))
    finally:
        os.close(owner_read)
        os.close(status_write)
        item.close('supervisor_lock')


def end(process):
    """Wait for a supervisor whose pipe has closed; insist if it does not go."""
    for insist in (process.terminate, process.kill):
        try:
            process.wait(timeout=FORCE_SECONDS)
            return
        except subprocess.TimeoutExpired:
            insist()
    process.wait()


def start_all(roots, cache, state_root, shared, state_target, runtime_args, sandbox):
    """Return the workspaces started here and how many could not start."""
    owned = []
    failed = 0

    def drop(item, exc):
        # One workspace that cannot start must not keep the others down.
        nonlocal failed
        say(f'{item.root} not started: {exc}', error=True)
        item.close()
        owned.remove(item)
        failed += 1

    with startup_lock(cache):
        running = running_roots(cache)
        for root in roots:
            for other in running:
                if root != other and (root.is_relative_to(other) or other.is_relative_to(root)):
                    raise ValueError(f'{root} overlaps {other}, which is running. Stop it first with '
                                     f',omni stop {shlex.quote(str(other))}')
        try:
            for root in roots:
                vm.check_workspace(root, root, cache, state_root)
                key = vm.workspace_key(root)
                item = Workspace(root, cache/key, state_root/key)
                try:
                    private_directory(item.run)
                    reserved = reserve(item)
                except (OSError, RuntimeError, ValueError) as exc:
                    owned.append(item)
                    drop(item, exc)
                    continue
                if reserved:
                    owned.append(item)
                    continue
                launch = vm.read_json(item.run/'launch.json') or {}
                if launch.get('explicit'):
                    say(f'{root} is already running. Its own ,omni up terminal keeps it.')
                else:
                    say(f'{root} is already running without ,omni up, so its idle timers still apply. '
                        f'To replace it: ,omni stop {shlex.quote(str(root))} && ,omni up {shlex.quote(str(root))}')
            for item in list(owned):
                try:
                    vm.prepare_state(item.root, state_root, shared)
                    host_name(item.state)
                except (OSError, ValueError) as exc:
                    drop(item, exc)
            for item, exc in assign_names(owned, state_root, {vm.workspace_key(root) for root in running}):
                drop(item, exc)
            for item in list(owned):
                say(f'Starting {item.name}  {item.root}')
                try:
                    spawn(item, runtime_args, state_target, sandbox)
                except (OSError, ValueError) as exc:
                    drop(item, exc)
        except BaseException:
            for item in owned:
                item.close()
            for item in owned:
                if item.process:
                    end(item.process)
            raise
    return owned, failed


# ---------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------

def describe(item):
    """One line of state for the terminal."""
    folder = shlex.quote(str(item.root))
    try:
        info = request(item.run)
    except (OSError, RuntimeError, ValueError):
        return ''
    if info.get('full_access') == 'failed':
        return 'FULL ACCESS FAILED  See ,omni doctor. Sessions may refuse to start.'
    if info['connection'] == 'online':
        return f'online  {item.root}'
    signed_in = (item.state/'auth_tokens.json').is_file()
    if info['login'] == 'required' or (not signed_in and info['connection'] in ('offline', 'local')):
        return f'login required  cd {folder} && ,omni login {shlex.quote(info["server"] or "SERVER_URL")}'
    if info['connection'] == 'local':
        return f'no server  cd {folder} && ,omni login SERVER_URL'
    return f'{"offline" if info["connection"] == "offline" else "connecting"}  {item.root}'


def log_tail(run, lines=15):
    try:
        text = (run/'supervisor.log').read_text(errors='replace')
    except OSError:
        return ''
    return '\n'.join(text.splitlines()[-lines:])


class Owner:
    def __init__(self, workspaces):
        self.live = list(workspaces)
        self.stops = 0
        self.started = 0
        self.forced = None

    def on_signal(self, signum, frame):
        # A closed terminal can send SIGHUP after Ctrl-C; only a repeat forces.
        if signum != signal.SIGHUP or not self.stops:
            self.stops += 1

    def read_status(self, item):
        while item.status is not None and select.select([item.status], [], [], 0)[0]:
            data = os.read(item.status, 4096)
            item.message += data
            if not data or b'\n' in item.message:
                item.close('status')
        if item.status is None and not item.ready and item.message.startswith(b'ready\n'):
            item.ready = True
            self.started += 1
            item.close('start_lock')

    def finished(self, item, stopping):
        code = item.process.returncode
        item.close()
        self.live.remove(item)
        if item.ready:
            failed = code and not self.forced
            say(f'{item.name}  stopped' + (f' with an error. See {item.run}/supervisor.log' if failed else ''))
            return
        reason = item.message.decode(errors='replace').strip().removeprefix('error: ')
        if stopping and reason in ('', 'startup cancelled', 'forced shutdown'):
            say(f'{item.name}  startup cancelled')
        else:
            say(f'{item.name}  failed to start: {reason or "the supervisor exited"}\n'
                f'--- {item.run}/supervisor.log (end) ---\n{log_tail(item.run)}', error=True)

    def run(self):
        """Watch the VMs until all have stopped. Return the exit code."""
        next_status = 0
        requested = False
        hinted = False
        while self.live:
            # First, so that an earlier crash is not reported as a cancelled start.
            for item in list(self.live):
                self.read_status(item)
                if item.process.poll() is not None:
                    self.read_status(item)
                    self.finished(item, requested)
            if self.stops and not requested:
                requested = True
                say('\nStopping. Press Ctrl-C again to force.')
                for item in self.live:
                    item.close('owner')
            if self.stops > 1 and self.forced is None:
                self.forced = time.monotonic()
                say('\nForcing shutdown.')
                for item in self.live:
                    item.process.terminate()
            if self.forced and time.monotonic() > self.forced + FORCE_SECONDS:
                for item in self.live:
                    item.process.kill()
            if not requested and time.monotonic() >= next_status:
                for item in self.live:
                    line = describe(item) if item.ready else ''
                    if line and line != item.shown:
                        item.shown = line
                        say(f'{item.name}  {line}')
                if self.started and not hinted:
                    hinted = True
                    say('Press Ctrl-C to stop these workspaces.')
                next_status = time.monotonic() + STATUS_SECONDS
            if self.live:
                time.sleep(POLL_SECONDS)
        return 0 if self.started or requested else 1


def up(args, runtime_args):
    cwd = Path(args.cwd).resolve(strict=True)
    cache = Path(args.vm_cache).expanduser().resolve()
    private_directory(cache)
    state_root = Path(args.state_root).expanduser()
    state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    sandbox = Path(args.sandbox or Path(__file__).with_name('sandbox.py'))
    roots = select_roots(args.path, cwd)

    # Before the first VM starts, so a signal can never leave one behind.
    owner = Owner([])
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, owner.on_signal)
    owner.live, failed = start_all(roots, cache, state_root, Path(args.shared_state).expanduser(),
                           args.state_target, runtime_args, sandbox)
    if not owner.live:
        return 1 if failed else 0
    return owner.run()
