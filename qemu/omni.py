"""Shortcuts for launching and managing Omnigent workspaces."""
import argparse
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import time

try:
    from .runtime_support import private_directory, validate_base_image
    from .workspace_control import ShutdownTimer, request
    from .workspace_vm import (exclusively_held, find_root, git_root, read_json, running_vm,
                               seed_defaults, slug, started_by_up, workspace_key)
except ImportError:
    from runtime_support import private_directory, validate_base_image
    from workspace_control import ShutdownTimer, request
    from workspace_vm import (exclusively_held, find_root, git_root, read_json, running_vm,
                               seed_defaults, slug, started_by_up, workspace_key)


HELP = """Usage: ,omni [COMMAND]

  ,omni up [PATH...]        Start workspaces and keep them online from this terminal
  ,omni                     Start the default agent
  ,omni codex               Start Codex (other Omnigent commands also work)
  ,omni shell               Open a shell in this workspace
  ,omni -- doctor           Run Omnigent’s own doctor command
  ,omni status              List running workspace VMs
  ,omni doctor              Check this workspace without starting a VM
  ,omni logs                Show the supervisor log and proxy log path
  ,omni stop [PATH]         Shut down this VM or the one for PATH
  ,omni restart [--force]   Shut down this VM and start a new session
  ,omni import-login PATH   Seed shared defaults from a signed-in project

A VM started with ,omni up runs until you press Ctrl-C there or use ,omni stop,
which interrupts running work. Options for ,omni up go before the paths:
--mcp-port PORT, --no-host-mcp. For a VM started by an ordinary launch, use
--force to interrupt sessions. Use ,omni -- COMMAND to skip shortcuts.
"""


def duration(seconds):
    if seconds is None:
        return '-'
    hours, rest = divmod(seconds, 3600)
    return f'{hours}:{rest // 60:02}:{rest % 60:02}'


def host_label(launch, root):
    name = launch.get('name')
    return name if isinstance(name, str) else slug(root.name)


def show_status(cache):
    rows = []
    for path in sorted(cache.glob('*/launch.json')):
        launch = read_json(path)
        if not isinstance(launch, dict) or not isinstance(launch.get('root'), str):
            continue
        root = Path(launch['root'])
        run = running_vm(cache, root)
        if run != path.parent:
            continue
        try:
            state = request(run)
        except (OSError, RuntimeError, ValueError):
            state = 'starting' if launch.get('explicit') and not (run/'vm.json').exists() else 'unavailable'
            rows.append((host_label(launch, root), str(root), '?', state, '-', '?', '-', '-'))
            continue
        explicit = state.get('explicit')
        shutdown = 'stopping' if state['stopping'] else 'manual' if explicit else duration(state['remaining'])
        connection = state['connection'] if state.get('ready', True) else 'starting'
        if state['remaining'] is not None and state['activity'] != 'idle':
            shutdown += ' limit'
        tasks = None if state['activity'] == 'unknown' else state['tasks']
        rows.append((host_label(launch, root), str(root), state['clients'], connection, state['login'], tasks,
                     duration(state['uptime']), shutdown))
    if not rows:
        print('No running Omnigent workspace VMs.')
        return
    rows.insert(0, ('HOST', 'PROJECT', 'TERMINALS', 'REMOTE', 'LOGIN', 'TASKS', 'UPTIME', 'SHUTDOWN'))
    widths = [max(len(str(item)) for item in column) for column in zip(*rows)]
    for row in rows:
        print('  '.join(str(item if item is not None else '?').ljust(width)
                        for item, width in zip(row, widths)).rstrip())


def doctor(root, run, state, shared):
    print(f'Workspace  {root}')
    print(f'State      {state}')
    for folder, label in ((state, 'Workspace'), (shared, 'Shared')):
        token = folder/'auth_tokens.json'
        present = not folder.is_symlink() and not token.is_symlink() and token.is_file()
        print(f'{label} login file  {"present" if present else "missing"}')
    if not run:
        print('VM stopped. Remote login, connection and harnesses cannot be verified.')
        return
    settings = read_json(run/'settings.json') or {}
    for target, source in sorted(settings.get('mounts', {}).items()):
        print(f'{target}  {source}' + ('' if Path(source).is_dir() else ' (missing on host)'))
    ports = settings.get('MCP ports', [])
    print('MCP ports  ' + (', '.join(map(str, ports)) or 'none'))
    info = request(run)
    print(f'Server     {info["server"] or "unknown"}')
    print(f'Connection {info["connection"]}')
    print(f'Login      {info["login"]}')
    print(f'Activity   {info["activity"]}')
    if info.get('explicit'):
        print(f'Full access  {info.get("full_access", "unknown")}')
    print('Harnesses  ' + (', '.join(info['harnesses']) or 'unknown'))
    if info['login'] == 'required':
        print('Run ,omni login SERVER_URL to sign in.')
    if info['connection'] != 'online':
        print('Check the configured server and the proxy decisions shown by ,omni logs.')


def logs(run):
    path = run/'supervisor.log'
    if not path.is_file():
        raise RuntimeError('no supervisor log for this workspace')
    print(f'Supervisor log  {path}')
    info = read_json(run/'vm.json') or {}
    if info.get('run'):
        print('Proxy decisions  ' + str(Path(info['run'])/'sandbox.process-decisions.jsonl'))
    with path.open('rb') as log:
        log.seek(max(0, path.stat().st_size - 65536))
        print(log.read().decode(errors='replace'), end='')


def ask_to_stop(run, force):
    # A VM that has just started may not listen yet.
    deadline = time.monotonic() + 10
    while True:
        try:
            return request(run, action='stop', force=force)
        except (FileNotFoundError, ConnectionRefusedError):
            if (run/'stopping').exists():
                return  # Already shutting down. Wait for it.
            if time.monotonic() >= deadline or not exclusively_held(run/'supervisor.lock'):
                raise RuntimeError('the VM does not answer. Check ,omni logs.') from None
            time.sleep(.2)


def stop(run, force):
    with (run/'supervisor.lock').open('rb') as lock:
        ask_to_stop(run, force)
        deadline = time.monotonic() + 150
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RuntimeError('shutdown still pending. Check ,omni logs.')
                time.sleep(.2)


def selected_root(path, cache):
    """The workspace for a path, even if its folder has gone."""
    path = path.expanduser().resolve()
    root = git_root(path) or path
    # Never an outer workspace: the caller named this one.
    return path if running_vm(cache, path) else root


def main(argv):
    home = Path.home()
    launcher = [str(home/'.local/bin/,sandbox-run.sh'), 'omnigent']
    config = home/'.config/llm-sandbox'
    shared = config/'omnigent'
    states = config/'omnigent-workspaces'
    cache = Path(os.environ.get('XDG_CACHE_HOME', home/'.cache')).expanduser().resolve()/'llm-sandbox/omnigent-vm'
    command = argv[0] if argv else ''
    if command in ('--help', '-h', 'help'):
        print(HELP)
        return
    if command == 'up':
        os.execv(launcher[0], [*launcher, '--up', *argv[1:]])
    if command not in ('status', 'doctor', 'logs', 'stop', 'restart', 'import-login'):
        if command == '--':
            argv = argv[1:]
        elif command == 'shell':
            argv = ['--shell', *argv[1:]]
        os.execv(launcher[0], [*launcher, *argv])
    parser = argparse.ArgumentParser(prog=f',omni {command}')
    if command in ('stop', 'restart'):
        parser.add_argument('--force', action='store_true')
        if command == 'stop':
            parser.add_argument('path', nargs='?', type=Path)
    elif command == 'import-login':
        parser.add_argument('project', type=Path)
    args = parser.parse_args(argv[1:])
    if command == 'status':
        return show_status(cache)
    if command == 'import-login':
        project = args.project.expanduser().resolve(strict=True)
        source = states/workspace_key(project)
        if not source.is_dir():
            raise RuntimeError(f'no workspace state at {source}. Give the exact project root.')
        if os.environ.get('SANDBOX_DRY_RUN') == '1':
            print(f'Would import login from {source} into {shared}')
            return
        private_directory(shared)
        seed_defaults(source, shared, importing=True)
        return
    if getattr(args, 'path', None):
        root = selected_root(args.path, cache)
    else:
        root = find_root(Path.cwd(), cache)
    run = running_vm(cache, root)
    if command == 'logs':
        return logs(cache/workspace_key(root))
    if command == 'doctor':
        return doctor(root, run, states/workspace_key(root), shared)
    if not run:
        raise RuntimeError(f'no workspace VM running for {root}')
    if os.environ.get('SANDBOX_DRY_RUN') == '1':
        print(f'Would {command} {root}')
        return
    if command == 'restart' and started_by_up(run):
        raise RuntimeError('this VM belongs to an ,omni up terminal. Use ,omni stop, then ,omni up.')
    if command == 'restart':
        # Keep the same root even when a non-Git child loses its running ancestor.
        os.environ.update(SANDBOX_OMNIGENT_ROOT=str(root), SANDBOX_OMNIGENT_VM='workspace')
        # Catch invalid overrides before shutting down a working VM.
        ShutdownTimer()
        if os.environ.get('SANDBOX_QEMU_DISK'):
            disk = Path(os.environ['SANDBOX_QEMU_DISK']).resolve(strict=True)
            if not disk.is_file():
                raise ValueError(f'expected an image file at {disk}')
            validate_base_image(disk)
        allow = Path(os.environ.get('SANDBOX_ALLOW_FILE') or config/'egress-allowlist.txt')
        if not allow.is_file() or not allow.read_text().strip():
            raise ValueError(f'missing or empty allowlist at {allow}')
        subprocess.run(launcher, env={**os.environ, 'SANDBOX_DRY_RUN': '1'},
                       stdout=subprocess.DEVNULL, check=True)
    stop(run, args.force)
    if command == 'restart':
        os.execv(launcher[0], launcher)
    print(f'Stopped {root}')


if __name__ == '__main__':
    try:
        main(sys.argv[1:])
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        print(f',omni: {exc}', file=sys.stderr)
        raise SystemExit(1)
