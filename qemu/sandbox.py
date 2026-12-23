#!/usr/bin/env python3
"""Interactive rootless QEMU sandbox. No downloads or host changes.

The explicitly selected workspace is writable by the guest. Without --vm-dir, guest disk changes disappear on exit. With --vm-dir,
a private disk copy retains the guest home and credentials.
"""
import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time

try:
    from .workspace_control import OwnedControl, ShutdownTimer, WorkspaceControl
    from .sandbox_guest import ZSH_SETTINGS, seed_zshrc
    from .proxy_process import Processes
    from .network_relay import MCP_ADDRESS
    from .relay_guard import RelayGuard
    from .guest_verify import SHARED_SQLITE_STATE
    from .runtime_support import (bounded_integer, disk_cache, private_directory, replace_file,
                                  write_size, read_report, finish_artifacts, prune_artifacts, validate_base_image)
except ImportError:
    from workspace_control import OwnedControl, ShutdownTimer, WorkspaceControl
    from sandbox_guest import ZSH_SETTINGS, seed_zshrc
    from proxy_process import Processes
    from network_relay import MCP_ADDRESS
    from relay_guard import RelayGuard
    from guest_verify import SHARED_SQLITE_STATE
    from runtime_support import (bounded_integer, disk_cache, private_directory, replace_file,
                                 write_size, read_report, finish_artifacts, prune_artifacts, validate_base_image)


USER_DATA = """#!/bin/sh
exec </dev/null
set -eu
trap 'echo "Guest setup failed"; /sbin/poweroff' EXIT
mkdir -p /workspace /mnt/seed
mount -o ro LABEL=cidata /mnt/seed
modprobe virtiofs
mount -t virtiofs workspace /workspace
python3 - <<'GUEST'
import os, subprocess
interface, = [x for x in os.listdir('/sys/class/net') if x != 'lo']
for command in [
    ['ip', 'link', 'set', interface, 'up'],
    ['ip', 'addr', 'replace', '10.0.2.15/24', 'dev', interface],
    ['ip', 'route', 'replace', 'default', 'via', '10.0.2.2'],
]:
    subprocess.run(command, check=True)
GUEST
# Start the interactive session.
systemctl mask --now serial-getty@ttyS1.service
cp /mnt/seed/sandbox-session.service /etc/systemd/system/
systemctl daemon-reload
systemctl start --no-block sandbox-session.service
trap - EXIT
"""

UNIT = """[Unit]
Description=Disposable sandbox console
After=cloud-final.service
Conflicts=serial-getty@ttyS1.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 /mnt/seed/session.py
ExecStopPost=/usr/sbin/poweroff
StandardInput=tty
StandardOutput=tty
StandardError=tty
TTYPath=/dev/ttyS1
TTYReset=yes
TTYVHangup=yes
"""


def qemu_command(qemu, disk, seed, fs, port, memory_mib=2048, cpus=2, mcp_ports=(), mcp_guard=None, vsock=None):
    def forward(address, guest_port, host_port, guard=None):
        relay = shlex.join([sys.executable, str(Path(__file__).with_name('network_relay.py').resolve()),
                            *(['--guard', str(guard)] if guard is not None else []),
                            '--tcp', '127.0.0.1', str(host_port)])
        if ',' in relay:
            raise ValueError('relay path must not contain commas')
        return f'guestfwd=tcp:{address}:{guest_port}-cmd:{relay}'

    network = ['user,id=n,net=10.0.2.0/24,restrict=on,ipv6=off',
               forward('10.0.2.100', 3128, port)]
    for mcp_port in dict.fromkeys(mcp_ports):
        if type(mcp_port) is not int or not 1024 <= mcp_port <= 65535:
            raise ValueError('MCP ports must be integers from 1024 to 65535')
        if mcp_guard is None:
            raise ValueError('MCP forwarding requires a host lifetime guard')
        # The guest chooses neither a host nor a destination port on this relay.
        network.append(forward(MCP_ADDRESS, mcp_port, mcp_port, mcp_guard))
    return [
        qemu, '-machine', 'q35,accel=kvm', '-cpu', 'host', '-m', str(memory_mib), '-smp', str(cpus),
        '-object', f'memory-backend-memfd,id=mem,size={memory_mib}M,share=on',
        '-numa', 'node,memdev=mem', '-nodefaults', '-no-user-config',
        '-netdev', ','.join(network),
        '-device', 'virtio-net-pci,netdev=n',
        '-display', 'none', '-monitor', 'none',
        # The first UART remains the kernel/system console. Only the second
        # UART is attached to the user's terminal.
        '-chardev', f'file,id=machine,path={Path(seed).parent}/machine.log',
        '-serial', 'chardev:machine',
        '-chardev', 'stdio,id=console,signal=off', '-serial', 'chardev:console',
        '-no-reboot', '-drive', f'file={disk},format=qcow2,if=virtio',
        '-chardev', f'socket,id=fs,path={fs}',
        '-device', 'vhost-user-fs-pci,chardev=fs,tag=workspace',
        '-device', 'virtio-scsi-pci,id=seedbus',
        '-drive', f'file={seed},format=raw,if=none,id=seed,readonly=on',
        '-device', 'scsi-cd,drive=seed,bus=seedbus.0',
        # A workspace VM takes SSH sessions over vsock; the CID is reserved
        # on the passed descriptor, so no other VM can take it.
        *(['-device', f'vhost-vsock-pci,guest-cid={vsock[1]},vhostfd={vsock[0]}'] if vsock else []),
    ]


def launch_settings(mounts, assets, environment, command, verify=False):
    result = {'mounts': [], 'assets': [], 'environment': {}, 'command': command, 'verify': verify}
    targets = set()
    for entry in mounts:
        source, separator, target = entry.partition(':')
        destination = Path(target)
        if (not separator or not destination.is_relative_to('/home/fedora')
                or destination == Path('/home/fedora') or '..' in destination.parts):
            raise ValueError('state mount target must be beneath /home/fedora')
        if target in targets:
            raise ValueError('duplicate state mount target')
        targets.add(target)
        path = Path(source).resolve()
        if ':' in str(path) or ',' in str(path):
            raise ValueError('state source path contains an unsupported separator')
        if path.exists() and not path.is_dir():
            raise ValueError('QEMU state mounts must be directories')
        mount = {'source': str(path), 'target': target}
        if destination == Path(ZSH_SETTINGS):
            mount['readonly'] = True
        result['mounts'].append(mount)
    for index, entry in enumerate(assets):
        source, separator, target = entry.partition(':')
        if not separator or not target.startswith('/opt/sandbox/') or '..' in Path(target).parts:
            raise ValueError('asset target must be beneath /opt/sandbox')
        path = Path(source).resolve(strict=True)
        if not path.is_file():
            raise ValueError('backend asset is not a file')
        result['assets'].append({'source': str(path), 'target': target, 'seed': f'asset-{index}'})
    for entry in environment:
        key, separator, value = entry.partition('=')
        if not key.isidentifier():
            raise ValueError('invalid environment variable name')
        result['environment'][key] = value if separator else os.environ.get(key, '')
    return result


# _IOW(VHOST_VIRTIO, 0x60, __u64) from linux/vhost.h.
VHOST_VSOCK_SET_GUEST_CID = 0x4008AF60
FIRST_GUEST_CID = 3
GUEST_CID_SPAN = 2**31 - FIRST_GUEST_CID


def reserve_cid(preferred, device='/dev/vhost-vsock', attempts=64):
    """Open a vhost-vsock descriptor that holds a free guest CID.

    The kernel refuses a CID another descriptor holds, so the reservation
    and the check are one step. QEMU takes the descriptor with vhostfd=.
    """
    fd = os.open(device, os.O_RDWR)
    try:
        for attempt in range(attempts):
            cid = FIRST_GUEST_CID + (preferred - FIRST_GUEST_CID + attempt) % GUEST_CID_SPAN
            try:
                fcntl.ioctl(fd, VHOST_VSOCK_SET_GUEST_CID, struct.pack('Q', cid))
                return fd, cid
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE:
                    raise
        raise RuntimeError(f'no free vsock CID after {attempts} tries')
    except BaseException:
        os.close(fd)
        raise


def die_with_parent():
    """Child setup: get SIGTERM when the supervisor dies, even by SIGKILL."""
    PR_SET_PDEATHSIG = 1
    ctypes.CDLL(None, use_errno=True).prctl(PR_SET_PDEATHSIG, signal.SIGTERM)


def valid_hostname(name):
    if not (1 <= len(name) <= 63 and name[0].isalnum() and name[-1].isalnum()
            and all(c.isdigit() or ('a' <= c <= 'z') or c == '-' for c in name)):
        raise ValueError('hostname must be 1-63 lowercase letters, digits or inner hyphens')
    return name


def make_ssh_keys(directory):
    """Fresh client and host keys for one workspace VM, and a pinned known_hosts."""
    keygen = shutil.which('ssh-keygen')
    if not keygen:
        raise ValueError('a workspace VM needs ssh-keygen and ssh on the host')
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(mode=0o700)
    for name in ('client_ed25519', 'host_ed25519'):
        subprocess.run([keygen, '-q', '-t', 'ed25519', '-N', '', '-C', 'llm-sandbox', '-f', str(directory/name)],
                       check=True, timeout=30, stdin=subprocess.DEVNULL)
    host_public = (directory/'host_ed25519.pub').read_text().split()
    (directory/'known_hosts').write_text(f'llm-sandbox {host_public[0]} {host_public[1]}\n')


def owner_gone(fd):
    """True once the `,omni up` process has closed its end or died."""
    return bool(select.select([fd], [], [], 0)[0])


def stop_on_sigterm():
    """A forced stop still runs the cleanup below, once and uninterrupted."""
    def stop(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise KeyboardInterrupt('forced shutdown')
    signal.signal(signal.SIGTERM, stop)


def egress_probe(allowlist_text):
    """An allowlisted name for the guest's positive egress check, or None."""
    for raw in allowlist_text.splitlines():
        name = raw.split('#', 1)[0].strip().lower().lstrip('.')
        if name and not name.replace('.', '').isdigit() and ':' not in name and '*' not in name:
            return name
    return None


def project_workdir(name):
    """Guest path for a second view of /workspace, named after the project.

    Tools that label work by its folder, such as omnigent, then tell projects
    apart; /workspace is the same in every VM.
    """
    if (not name or name in ('.', '..') or '/' in name or len(name.encode()) > 255
            or not name.isprintable()):
        raise ValueError('project name must be one printable path component')
    return f'/work/{name}'


def check_helpers(vm, helpers, shutdown_grace=2):
    stopped = []
    for name, child in helpers:
        status = child.poll()
        if status is not None:
            stopped.append(f'{name} (exit {status})')
    if not stopped:
        return
    # QEMU can disconnect virtiofsd immediately before its own process exits.
    # Reap QEMU if it is finishing; otherwise a lost helper remains fatal.
    # No guest-supplied completion marker can extend this bounded grace.
    try:
        vm.wait(timeout=shutdown_grace)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('required helper exited while QEMU remained running: '
                           + ', '.join(stopped) + '; stopping this VM') from exc


def sqlite_state_name(mount):
    """The agent whose shared SQLite state this mount carries, or None."""
    return SHARED_SQLITE_STATE.get(Path(mount['target']))


def lock_sqlite_state(path, name):
    """Lock the directory inode so aliases and different cache paths agree."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise RuntimeError(f'shared {name} state is already in use; close the other {name} sandbox first') from exc
    except BaseException:
        os.close(fd)
        raise
    return fd


def state_cache_options(exclusive_sqlite=False):
    # SQLite WAL needs shared mappings. Only exclusively locked SQLite
    # state can opt in; project files and other state keep uncached I/O.
    return ['--cache=never', *(['--allow-mmap'] if exclusive_sqlite else [])]


def check_state_support(virtiofsd, mounts):
    """Check export options before creating any state or starting a VM."""
    sqlite_names = [name for name in map(sqlite_state_name, mounts) if name]
    readonly = any(m.get('readonly') for m in mounts)
    if not (sqlite_names or readonly):
        return
    result = subprocess.run([virtiofsd, '--help'], capture_output=True, text=True,
                            check=True, timeout=10)
    if readonly and '--readonly' not in result.stdout:
        raise ValueError('zsh settings require virtiofsd with --readonly support. Update host virtiofsd.')
    if sqlite_names and '--allow-mmap' not in result.stdout:
        name = ' and '.join(sqlite_names)
        raise ValueError(f'{name} requires virtiofsd with --allow-mmap support. Update host virtiofsd.')


def argument_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--disk', type=Path, required=True, help='previously verified Fedora qcow2')
    parser.add_argument('--workspace', type=Path, required=True, help='existing directory; guest writes persist here')
    parser.add_argument('--allow-file', type=Path, required=True, help='explicit HTTPS hostname allowlist')
    parser.add_argument('--virtiofsd', default=shutil.which('virtiofsd') or '/usr/libexec/virtiofsd')
    parser.add_argument('--check', action='store_true', help='validate inputs and tools without writing or starting anything')
    parser.add_argument('--agent', choices=['shell', 'claude', 'codex', 'pi', 'omp', 'opencode', 'agy'], default='shell')
    parser.add_argument('--vm-dir', type=Path,
                        help='dedicated VM storage directory; guest home and logins persist inside its disk')
    parser.add_argument('--mount', action='append', default=[], help='explicit live state directory SOURCE:GUEST_TARGET')
    parser.add_argument('--asset', action='append', default=[], help='backend file SOURCE:GUEST_TARGET')
    parser.add_argument('--env', action='append', default=[], help='guest NAME=value, or inherited NAME')
    parser.add_argument('--batch', action='store_true', help='noninteractive command; console goes to the run log')
    parser.add_argument('--serve', type=Path, metavar='RUN_DIR',
                        help='run as a workspace VM supervisor: take SSH sessions over vsock and power off '
                             'after the last local client leaves and the grace period expires')
    parser.add_argument('--status-fd', type=int,
                        help='with --serve: write "ready" or "error: ..." to this descriptor')
    parser.add_argument('--owner-fd', type=int,
                        help='with --serve: run until this pipe closes, without idle timers')
    parser.add_argument('--supervisor-lock-fd', type=int, help='with --serve: supervisor.lock, already held')
    parser.add_argument('--hostname', type=valid_hostname, help='guest hostname (default sandbox)')
    parser.add_argument('--project-name',
                        help='also show the workspace at /work/NAME in the guest and start the command there')
    parser.add_argument('--project-relative', type=Path, help='start a one-off command below /work/NAME')
    parser.add_argument('--verify', action='store_true', help='check this launch configuration inside the guest')
    parser.add_argument('--verify-image', action='store_true',
                        help='also check installed agents, tools and browsers (writes screenshots to the workspace)')
    parser.add_argument('--command', nargs=argparse.REMAINDER, help='exact guest command and arguments')
    # Sized for cargo builds and a browser or two; the guest's /tmp is a tmpfs
    # that shares this memory.
    parser.add_argument('--memory-mib', type=bounded_integer(512, 1048576), default=8192)
    parser.add_argument('--cpus', type=bounded_integer(1, 1024), default=4)
    parser.add_argument('--boot-timeout', type=bounded_integer(1, 604800), default=600)
    parser.add_argument('--batch-timeout', type=bounded_integer(0, 604800), default=0,
                        help='seconds after guest readiness; 0 means no command deadline')
    parser.add_argument('--idle-timeout', type=bounded_integer(0, 604800), default=0,
                        help='proxy tunnel inactivity seconds; 0 keeps idle tunnels open')
    parser.add_argument('--mcp-port', type=bounded_integer(1024, 65535), action='append', default=[],
                        help='opt in to host 127.0.0.1:PORT at guest 127.0.0.1:PORT (repeatable)')
    parser.add_argument('--cache-dir', type=Path,
                        default=Path(os.environ.get('XDG_CACHE_HOME', str(Path.home()/'.cache')))/'llm-sandbox/qemu')
    parser.add_argument('--keep-artifacts', action='store_true', help='retain bounded diagnostics, never the disposable disk')
    return parser


def main():
    parser = argument_parser()
    args = parser.parse_args()
    args.verify = args.verify or args.verify_image
    if os.geteuid() == 0:
        parser.error('run as your normal user, without sudo')
    try:
        cache = disk_cache(args.cache_dir)
        settings = launch_settings(args.mount, args.asset, args.env, args.command, args.verify)
        settings['verify_image'] = args.verify_image
        settings['mcp_ports'] = list(dict.fromkeys(args.mcp_port))
        if args.project_name is not None:
            settings['workdir'] = project_workdir(args.project_name)
        if args.project_relative is not None:
            if (not args.project_name or args.serve or args.project_relative.is_absolute()
                    or '..' in args.project_relative.parts):
                raise ValueError('--project-relative needs a folder below a one-off project root')
            settings['project_relative'] = str(args.project_relative)
        if args.hostname:
            settings['hostname'] = args.hostname
        if args.serve:
            if args.batch or args.verify or args.vm_dir:
                raise ValueError('--serve cannot be combined with --batch, --verify or --vm-dir')
            args.serve = args.serve.resolve()
            settings['serve'] = True
            if args.owner_fd is not None:
                settings['explicit'] = True
            for fd in (args.owner_fd, args.supervisor_lock_fd):
                if fd is not None:
                    os.set_inheritable(fd, False)
        elif any(fd is not None for fd in (args.status_fd, args.owner_fd, args.supervisor_lock_fd)):
            raise ValueError('--status-fd, --owner-fd and --supervisor-lock-fd need --serve')
        disk = args.disk.resolve(strict=True)
        workspace = args.workspace.resolve(strict=True)
        allow = args.allow_file.resolve(strict=True)
        if not disk.is_file() or not workspace.is_dir() or not allow.is_file():
            raise ValueError('disk and allowlist must be files; workspace must be a directory')
        validate_base_image(disk)
        if disk.is_relative_to(workspace):
            raise ValueError('the base image must be outside the shared workspace')
        if workspace == Path('/') or workspace == Path.home().resolve():
            raise ValueError('select a project directory, not your home or filesystem root')
        vm_dir = args.vm_dir.resolve() if args.vm_dir else None
        if vm_dir and (vm_dir == workspace or vm_dir.is_relative_to(workspace)):
            raise ValueError('VM storage must be outside the shared workspace')
        if vm_dir and (',' in str(vm_dir) or not shutil.which('qemu-img')):
            raise ValueError('persistent VM storage requires qemu-img and a path without commas')
        for mount in settings['mounts']:
            state_source = Path(mount['source'])
            if disk.is_relative_to(state_source) or (vm_dir and vm_dir.is_relative_to(state_source)):
                raise ValueError('state export must not contain VM storage')
        if not allow.read_text().strip():
            raise ValueError('allowlist is empty')
        if args.verify:
            settings['egress_probe'] = egress_probe(allow.read_text())
        if any(',' in str(path) for path in (disk, workspace, Path(__file__).resolve())):
            raise ValueError('paths must not contain commas')
        qemu = shutil.which('qemu-system-x86_64')
        maker = next((shutil.which(x) for x in ('genisoimage', 'xorrisofs', 'mkisofs') if shutil.which(x)), None)
        if not qemu or not maker or not shutil.which('qemu-img') or not os.access(args.virtiofsd, os.X_OK):
            raise ValueError('QEMU, qemu-img, virtiofsd and an ISO maker must already be installed')
        check_state_support(args.virtiofsd, settings['mounts'])
        if not os.access('/dev/kvm', os.R_OK | os.W_OK):
            raise ValueError('KVM access required')
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))
    exports_paths = [workspace, *[Path(m['source']) for m in settings['mounts']]]
    if any(cache.is_relative_to(path) for path in exports_paths):
        parser.error('QEMU cache must be outside all guest exports')
    if args.serve and any(args.serve.is_relative_to(path) for path in exports_paths):
        parser.error('the workspace VM run directory must be outside all guest exports')
    if args.check:
        print(f'Prerequisites available. Writable workspace: {workspace}. No files created.')
        return 0
    if not sys.stdin.isatty() and not args.verify and not args.batch and not args.serve:
        parser.error('an interactive terminal is required')
    base = None
    try:
        private_directory(cache)
        prune_artifacts(cache)
        base = Path(tempfile.mkdtemp(prefix='run-', dir=cache))
        sockets = Path(tempfile.mkdtemp(prefix='qemu-sockets-', dir='/tmp'))
    except (OSError, ValueError) as exc:
        if base is not None:
            base.rmdir()
        parser.error(f'cannot prepare QEMU run storage: {exc}')
    # Keep control files outside the guest export, even for a workspace such
    # as /tmp that could otherwise expose all runs.
    if any(sockets.is_relative_to(path) for path in exports_paths):
        base.rmdir()
        sockets.rmdir()
        parser.error('workspace contains the runtime directory; choose a narrower workspace')
    terminal_settings = None
    children = []
    helpers = []
    logs = []
    proxies = None
    mcp_guard = None
    vm_lock = None
    sqlite_locks = {}
    supervisor_lock = None
    control = None
    clients_lock = None
    vsock = None
    status = os.fdopen(args.status_fd, 'w') if args.status_fd is not None else None
    stopping = None
    success = False
    previous_winch = None
    resized = True
    def on_resize(signum, frame):
        nonlocal resized
        resized = True
    print(f'Writable workspace: {workspace}\nPrivate run artifacts: {base}', flush=True)
    try:
        if args.serve:
            timer = ShutdownTimer() if args.owner_fd is None else None
            if args.owner_fd is not None:
                stop_on_sigterm()
            private_directory(args.serve)
            supervisor_lock = args.supervisor_lock_fd
            if supervisor_lock is None:
                supervisor_lock = os.open(args.serve/'supervisor.lock', os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(supervisor_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('a supervisor already runs for this workspace VM')
            clients_lock = os.open(args.serve/'clients.lock', os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
            for name in ('vm.json', 'stopping'):
                (args.serve/name).unlink(missing_ok=True)
            make_ssh_keys(args.serve/'ssh')
            vsock = reserve_cid(int(hashlib.sha256(str(args.serve).encode()).hexdigest()[:8], 16))
        for mount in settings['mounts']:
            Path(mount['source']).mkdir(mode=0o700, parents=True, exist_ok=True)
            if Path(mount['target']) == Path(ZSH_SETTINGS):
                seed_zshrc(mount['source'])
            name = sqlite_state_name(mount)
            if name:
                sqlite_locks[mount['source']] = lock_sqlite_state(mount['source'], name)
                print(f'Shared {name} state: exclusive access; do not open it from another VM '
                      f'or host {name} process.', flush=True)
        if vm_dir:
            vm_dir.mkdir(mode=0o700, parents=False, exist_ok=True)
            vm_lock = (vm_dir/'lock').open('a')
            try:
                fcntl.flock(vm_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('this VM directory is already in use')
            private_disk = vm_dir/'disk.qcow2'
            manifest = vm_dir/'vm.json'
            if not private_disk.exists():
                # Exclusive lock and a separate partial name prevent an
                # interrupted conversion from becoming a usable VM disk.
                partial = vm_dir/'creating.qcow2'
                if partial.exists() or manifest.exists():
                    raise RuntimeError('incomplete VM creation; inspect VM directory or choose a new one')
                subprocess.run([shutil.which('qemu-img'), 'convert', '-f', 'qcow2',
                                '-O', 'qcow2', str(disk), str(partial)], check=True, timeout=600)
                manifest.write_text(json.dumps({'base_disk': str(disk)}))
                partial.rename(private_disk)
            elif not manifest.exists() or json.loads(manifest.read_text()).get('base_disk') != str(disk):
                raise RuntimeError('VM directory does not match the selected base image')
            disk = private_disk
        else:
            base_disk = disk
            overlay = base/'overlay.qcow2'
            subprocess.run([shutil.which('qemu-img'), 'create', '-f', 'qcow2',
                            '-F', 'qcow2', '-b', str(disk), str(overlay)],
                           check=True, timeout=30, stdout=subprocess.DEVNULL)
            disk = overlay
        proxies = Processes(base, allow_file=allow, idle_timeout=args.idle_timeout,
                            preexec_fn=die_with_parent if args.serve else None)
        if args.serve:
            try:
                from .workspace_vm import record_settings
            except ImportError:
                from workspace_vm import record_settings
            record_settings(args, base_disk, proxies.allow, settings['mounts'])
        proxies.start('sandbox')
        helpers.append(('HTTPS proxy', proxies.children['sandbox']))
        if settings['mcp_ports']:
            mcp_guard = RelayGuard(sockets/'mcp.guard')
        source = base/'seed'
        source.mkdir(mode=0o700)
        files = {
            'user-data': USER_DATA,
            'meta-data': f'instance-id: {base.name}\nlocal-hostname: {args.hostname or "sandbox"}\n',
            'network-config': 'version: 2\nethernets: {}\n',
            'sandbox-session.service': UNIT,
            'session.json': json.dumps({'agent': args.agent, **settings}),
        }
        for name, content in files.items():
            (source/name).write_text(content)
        shutil.copyfile(Path(__file__).with_name('sandbox_guest.py'), source/'session.py')
        shutil.copyfile(Path(__file__).with_name('guest_verify.py'), source/'guest_verify.py')
        shutil.copyfile(Path(__file__).with_name('network_relay.py'), source/'network_relay.py')
        shutil.copyfile(Path(__file__).with_name('guest_egress.py'), source/'guest_egress.py')
        serve_files = []
        if args.serve or args.verify_image:
            # The image check runs the hook against the image's own Omnigent.
            shutil.copyfile(Path(__file__).with_name('omnigent_full_access.py'), source/'omnigent_full_access.py')
            serve_files = ['omnigent_full_access.py']
        if args.serve:
            shutil.copyfile(Path(__file__).with_name('sandbox_enter.py'), source/'sandbox_enter.py')
            for name in ('omnigent_status.py', 'omnigent_claude.py'):
                shutil.copyfile(Path(__file__).with_name(name), source/name)
            shutil.copyfile(args.serve/'ssh'/'client_ed25519.pub', source/'ssh_client.pub')
            shutil.copyfile(args.serve/'ssh'/'host_ed25519', source/'ssh_host_ed25519')
            serve_files += ['sandbox_enter.py', 'omnigent_status.py', 'omnigent_claude.py',
                            'ssh_client.pub', 'ssh_host_ed25519']
        for asset in settings['assets']:
            shutil.copyfile(asset['source'], source/asset['seed'])
        seed = base/'seed.iso'
        subprocess.run([maker, '-quiet', '-output', str(seed), '-volid', 'cidata',
                        '-joliet', '-rock', *files, 'session.py', 'guest_verify.py', 'network_relay.py',
                        'guest_egress.py', *serve_files,
                        *[a['seed'] for a in settings['assets']]], cwd=source, check=True, timeout=60)
        fs = sockets/'vhost.sock'
        log = (base/'virtiofsd.log').open('w')
        logs.append(log)
        daemon = subprocess.Popen([
            args.virtiofsd, '--socket-path', str(fs), '--shared-dir', str(workspace),
            '--sandbox=namespace', '--cache=never',
            f'--uid-map=:1000:{os.getuid()}:1:', f'--gid-map=:1000:{os.getgid()}:1:',
        ], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
            preexec_fn=die_with_parent if args.serve else None)
        children.append(daemon)
        helpers.append(('workspace virtiofsd', daemon))
        deadline = time.monotonic()+15
        while not fs.exists():
            if daemon.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError('virtiofsd failed to start; inspect its log')
            time.sleep(.1)
        command = qemu_command(qemu, disk, seed, fs, proxies.ports['sandbox'], args.memory_mib, args.cpus,
                               settings['mcp_ports'], mcp_guard.path if mcp_guard else None, vsock)
        report_dir = base/'report'
        report_dir.mkdir(mode=0o700)
        exports = [(Path(m['source']), f'state{i}', m.get('readonly', False))
                   for i, m in enumerate(settings['mounts'])]
        exports.append((report_dir, 'report', False))
        for path, tag, readonly in exports:
            socket_path = sockets/f'{tag}.sock'
            state_log = (base/f'{tag}.virtiofsd.log').open('w')
            logs.append(state_log)
            helper = subprocess.Popen([
                args.virtiofsd, '--socket-path', str(socket_path), '--shared-dir', str(path),
                '--sandbox=namespace', *state_cache_options(str(path) in sqlite_locks),
                *(['--readonly'] if readonly else []),
                f'--uid-map=:1000:{os.getuid()}:1:', f'--gid-map=:1000:{os.getgid()}:1:',
            ], stdin=subprocess.DEVNULL, stdout=state_log, stderr=state_log, start_new_session=True,
                pass_fds=(sqlite_locks[str(path)],) if str(path) in sqlite_locks else (),
                preexec_fn=die_with_parent if args.serve else None)
            children.append(helper)
            helpers.append((f'{tag} virtiofsd', helper))
            deadline = time.monotonic()+15
            while not socket_path.exists():
                if helper.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError('virtiofsd failed to start: '+tag)
                time.sleep(.1)
            command += ['-chardev', f'socket,id={tag},path={socket_path}',
                        '-device', f'vhost-user-fs-pci,chardev={tag},tag={tag}']
        if not (args.verify or args.batch or args.serve):
            command[command.index('stdio,id=console,signal=off')] += f',logfile={base}/console.log'
        if args.verify or args.batch or args.serve:
            command[command.index('stdio,id=console,signal=off')] = f'file,id=console,path={base}/console.log'

        (base/'launch.json').write_text(json.dumps({'workspace': str(workspace), 'argv': command}, indent=2))
        if sys.stdin.isatty() and not (args.batch or args.verify or args.serve):
            terminal_settings = termios.tcgetattr(sys.stdin.fileno())
            previous_winch = signal.signal(signal.SIGWINCH, on_resize)
            write_size(report_dir, os.get_terminal_size(sys.stdin.fileno()))
        if not (args.batch or args.verify):
            print('Starting sandbox…', flush=True)
        if args.owner_fd is not None:
            control = OwnedControl(args.serve, clients_lock, report_dir)
            if owner_gone(args.owner_fd):
                raise RuntimeError('startup cancelled')
        # Keep the state locked if the launcher is killed before QEMU exits.
        # A supervisor's lock also stays held until QEMU is gone, so no new
        # supervisor starts beside a VM that is still shutting down.
        held = [*sqlite_locks.values(), *([vsock[0], supervisor_lock] if args.serve else [])]
        vm = subprocess.Popen(command, pass_fds=tuple(held),
                              preexec_fn=die_with_parent if args.serve else None)
        children.append(vm)
        boot_deadline = time.monotonic()+args.boot_timeout
        command_timeout = args.batch_timeout or (900 if args.verify else 0)
        batch_deadline = None
        while vm.poll() is None:
            if resized and previous_winch is not None:
                resized = False
                write_size(report_dir, os.get_terminal_size(sys.stdin.fileno()))
            if (report_dir/'ready').exists() and batch_deadline is None:
                batch_deadline = time.monotonic()+command_timeout if command_timeout else float('inf')
                if args.serve:
                    if args.owner_fd is None:
                        control = WorkspaceControl(args.serve, clients_lock, report_dir, timer)
                    else:
                        control.ready = True
                    vm_info = args.serve/'vm.json.tmp'
                    vm_info.write_text(json.dumps({'cid': vsock[1], 'pid': os.getpid(), 'run': str(base)}))
                    vm_info.rename(args.serve/'vm.json')
                    if status:
                        try:
                            status.write('ready\n')
                            status.close()
                        except OSError:
                            pass  # The starting client has gone; the lock check below still applies.
                        status = None
                    limits = f'Grace {timer.grace}s, unattended limit {timer.maximum}s.' if timer else 'No idle limit.'
                    print(f'Workspace VM ready. {limits}', flush=True)
            if args.owner_fd is not None and stopping is None and owner_gone(args.owner_fd):
                control.begin_stop()
            if control and stopping is None and (control.stopping or control.poll()):
                if args.owner_fd is not None and not control.ready:
                    raise RuntimeError('startup cancelled')
                print('Workspace shutdown requested or timer expired. Powering off.', flush=True)
                (args.serve/'vm.json').unlink(missing_ok=True)
                replace_file(report_dir, 'stop', b'stop')
                stopping = time.monotonic()
            if stopping is not None and time.monotonic() > stopping+120:
                raise TimeoutError('guest did not power off within 120 seconds of the stop request')
            if (args.batch or args.verify) and batch_deadline is not None and time.monotonic() > batch_deadline:
                raise TimeoutError(f'guest command exceeded {command_timeout} seconds')
            if not (report_dir/'ready').exists() and time.monotonic() > boot_deadline:
                raise TimeoutError(f'guest did not start within {args.boot_timeout} seconds; inspect machine.log and console.log')
            check_helpers(vm, helpers)
            if mcp_guard is not None:
                mcp_guard.check()
            time.sleep(.2)
        if vm.returncode:
            return vm.returncode
        try:
            exit_report = read_report(report_dir/'exit.json')
        except (OSError, ValueError) as exc:
            raise RuntimeError('guest stopped without a valid exit report; guest setup may have failed; '
                               'inspect machine.log, console.log and virtiofsd logs') from exc
        if exit_report.get('error'):
            print('Guest setup failed: '+exit_report['error'], file=sys.stderr)
        if type(exit_report.get('returncode')) is not int:
            raise RuntimeError('guest exit report has no integer return code; inspect machine.log and console.log')
        success = exit_report['returncode'] == 0
        if args.verify and (report_dir/'verify.json').exists():
            print(json.dumps(read_report(report_dir/'verify.json'), indent=2))
        return exit_report['returncode'] if exit_report['returncode'] >= 0 else 128-exit_report['returncode']
    except (Exception, KeyboardInterrupt) as exc:
        print(f'\nSandbox stopped: {exc}', file=sys.stderr)
        if status:
            try:
                status.write(f'error: {exc}\n')
            except OSError:
                pass  # The waiting client has gone.
        return 2
    finally:
        if args.owner_fd is not None:
            # A forced stop that arrives now must not interrupt the cleanup.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        if status:
            try:
                status.close()
            except OSError:
                pass
        if control:
            control.stop_listening()
            (args.serve/'vm.json').unlink(missing_ok=True)
        # Cancel MCP relays even when the external server leaves streams open.
        # This also closes automatically on abrupt launcher death (Unix socket EOF).
        if mcp_guard is not None:
            mcp_guard.close()
        if previous_winch is not None:
            signal.signal(signal.SIGWINCH, previous_winch)
        for child in reversed(children):
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        if terminal_settings is not None:
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, terminal_settings)
            except (OSError, termios.error):
                pass  # The host terminal may have disconnected.
        if proxies:
            proxies.close()
        for log in logs:
            log.close()
        if vm_lock:
            vm_lock.close()
        for fd in sqlite_locks.values():
            os.close(fd)
        if vsock:
            os.close(vsock[0])
        if clients_lock is not None:
            os.close(clients_lock)
        shutil.rmtree(sockets)
        keep = args.keep_artifacts or not success
        finish_artifacts(base, keep)
        prune_artifacts(cache)
        persistence = 'Guest disk changes persist in '+str(vm_dir) if vm_dir else 'Guest disk changes are discarded'
        artifacts = f'Diagnostics retained at {base}' if keep else 'Temporary run artifacts removed'
        print(f'\n{artifacts}. Workspace edits persist. {persistence}.')
        # Release start.lock last so a waiting client sees the completed shutdown.
        if supervisor_lock is not None:
            if args.owner_fd is not None:
                (args.serve/'stopping').unlink(missing_ok=True)
            os.close(supervisor_lock)
        if control:
            control.close()


def entrypoint():
    def interrupt(signum, frame):
        raise KeyboardInterrupt(f'signal {signum}')
    signal.signal(signal.SIGTERM, interrupt)
    return main()


if __name__ == '__main__':
    raise SystemExit(entrypoint())
