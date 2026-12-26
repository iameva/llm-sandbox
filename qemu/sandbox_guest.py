"""Guest console entry point; mounts only the host-selected exports."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys

import fcntl
import stat
import struct
import termios
import time
import traceback

try:
    from . import guest_egress
    from .network_relay import MCP_ADDRESS, loopback_forward
except ImportError:
    import guest_egress
    from network_relay import MCP_ADDRESS, loopback_forward


# Shells read PS1 from the environment, each in its own syntax. Sandbox shells
# are zsh; bash is the fallback on images built before zsh was added.
ZSH_PROMPT = '[qemu sandbox] %~ %(!.#.$) '
BASH_PROMPT = '[qemu sandbox] \\w \\$ '


# The host seeds this file before exporting the settings read-only.
ZSH_SETTINGS = '/home/fedora/.config/zsh'
ZSHRC = """# Edit ~/.config/llm-sandbox/zsh/.zshrc on the host.
HISTFILE=$HOME/.zsh_history
HISTSIZE=10000
SAVEHIST=10000
setopt hist_ignore_dups share_history interactive_comments
bindkey -e
autoload -Uz compinit && compinit -u
"""


def user_directories(path, user):
    """As root: create path and missing parents, owned by user."""
    missing = []
    while not (path.exists() or path.is_symlink()):
        missing.append(path)
        path = path.parent
    for directory in reversed(missing):
        directory.mkdir()
        os.chown(directory, user.pw_uid, user.pw_gid)


def bind_state(source, target, user):
    """As root: show a state export at its real path.

    A bind mount, not a symlink: omnigent refuses private folders with a
    symlinked ancestor, and tools that resolve paths see the real one.
    """
    target = Path(target)
    user_directories(target.parent, user)
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        # Preserve baked-in state inside this private VM disk.
        backup = target.with_name(target.name+'.image-state')
        if backup.exists() or backup.is_symlink():
            raise RuntimeError('state backup already exists: '+str(backup))
        target.rename(backup)
    user_directories(target, user)
    subprocess.run(['mount', '--bind', str(source), str(target)], check=True)


def seed_zshrc(home):
    """Write home/.zshrc unless one exists (the operator's, or the image's)."""
    try:
        with (Path(home)/'.zshrc').open('x') as output:
            output.write(ZSHRC)
    except FileExistsError:
        pass


def zsh_directory(home, settings):
    """Keep history and completion caches in the guest, even with the old .zshrc."""
    local = Path(home)/'.sandbox-zsh'
    local.mkdir(mode=0o700, exist_ok=True)
    for name in ('.zshenv', '.zprofile', '.zshrc', '.zlogin', '.zlogout'):
        link = local/name
        if not link.is_symlink() and not link.exists():
            link.symlink_to(Path(settings)/name)
    return str(local)


def omnigent_environment(mounts, sqlite_home=None, wrapper=Path('/usr/local/libexec/llm-sandbox/omnigent-codex')):
    """Omnigent filters CODEX_SQLITE_HOME and links shared memories into each home."""
    state = Path('/home/fedora/.omnigent')
    if not any(m['target'] == str(state) for m in mounts):
        return {}
    # The Omnigent export supports WAL and is locked to one VM at a time.
    sqlite_home = sqlite_home if sqlite_home is not None else state/'codex-sqlite'
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text(rf'''#!/bin/sh
set -eu
# The app-server and terminal for one session use the same private databases.
key=$(printf '%s' "${{CODEX_HOME:-$HOME/.codex}}" | sha256sum)
export CODEX_SQLITE_HOME="{sqlite_home}/omnigent-${{key%% *}}"
mkdir -p -m 700 "$CODEX_SQLITE_HOME"
exec codex -c "sqlite_home=\"$CODEX_SQLITE_HOME\"" "$@"
''')
    wrapper.chmod(0o755)
    # Omnigent filters the environment twice, at daemon and runner startup.
    return {
        'OMNIGENT_CODEX_PATH': str(wrapper),
        'OMNIGENT_RUNNER_ENV_PASSTHROUGH': ','.join((
            'PLAYWRIGHT_BROWSERS_PATH', 'ZDOTDIR',
            'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
            'http_proxy', 'https_proxy', 'no_proxy',
            'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', 'OMNIGENT_ANALYTICS',
        )),
    }


def prompt_for(command, environment):
    """The environment with PS1 in the syntax of the shell command starts."""
    shell = Path(command[0]).name if command else ''
    return {**environment, 'PS1': BASH_PROMPT if shell == 'bash' else ZSH_PROMPT}


def apply_terminal_size(fd=0, report=Path('/mnt/report/terminal.json')):
    if not os.isatty(fd):
        return
    try:
        source_fd = os.open(report, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(source_fd) as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                return
            size = json.loads(source.read(1024))
        rows, columns = size['rows'], size['columns']
        if type(rows) is not int or type(columns) is not int or not (1 <= rows <= 10000 and 1 <= columns <= 10000):
            return
        desired = struct.pack('HHHH', rows, columns, 0, 0)
        if fcntl.ioctl(fd, termios.TIOCGWINSZ, b'\0'*8)[:4] != desired[:4]:
            # The tty driver sends SIGWINCH to its foreground process group.
            fcntl.ioctl(fd, termios.TIOCSWINSZ, desired)
    except (OSError, ValueError, KeyError, TypeError):
        pass


SSH_DIR = Path('/etc/ssh/llm-sandbox')
ENTER = Path('/usr/local/libexec/llm-sandbox/sandbox-enter')
SESSION_DIR = Path('/run/llm-sandbox')
STOP_REQUEST = Path('/mnt/report/stop')

SSHD_CONFIG = """# Workspace VM sessions only; written at boot by the sandbox.
HostKey {ssh_dir}/host_ed25519
AuthorizedKeysFile {ssh_dir}/authorized_keys
AllowUsers {user}
PermitRootLogin no
AuthenticationMethods publickey
PubkeyAuthentication yes
PasswordAuthentication no
KbdInteractiveAuthentication no
# PAM accepts the image's locked-password account for key logins.
UsePAM yes
AllowAgentForwarding no
AllowTcpForwarding no
AllowStreamLocalForwarding no
X11Forwarding no
PermitTunnel no
PermitUserRC no
PermitUserEnvironment no
PrintMotd no
AcceptEnv LANG LC_*
ForceCommand /usr/bin/python3 {enter}
"""

# Our own vsock listener, started after boot when the virtio vsock driver is
# loaded. systemd-ssh-generator may have bound vsock port 22 early in boot
# through Fedora's sshd@.service, whose command line sets AuthorizedKeysFile;
# that socket is stopped so these units own the port.
SSH_SOCKET_UNIT = """[Unit]
Description=Workspace VM sessions over vsock

[Socket]
ListenStream=vsock::22
Accept=yes
"""
SSH_SERVICE_UNIT = """[Unit]
Description=Workspace VM session

[Service]
ExecStart=-/usr/sbin/sshd -i -f {ssh_dir}/sshd_config
StandardInput=socket
StandardError=journal
"""


def setup_ssh(user, seed=Path('/mnt/seed')):
    """As root: key-only SSH for uid 1000, every session through sandbox-enter."""
    SSH_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    for name, target, mode in (('ssh_host_ed25519', 'host_ed25519', 0o600),
                               ('ssh_client.pub', 'authorized_keys', 0o644)):
        shutil.copyfile(seed/name, SSH_DIR/target)
        (SSH_DIR/target).chmod(mode)
    (SSH_DIR/'sshd_config').write_text(SSHD_CONFIG.format(ssh_dir=SSH_DIR, user=user.pw_name, enter=ENTER))
    (SSH_DIR/'sshd_config').chmod(0o644)
    ENTER.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    shutil.copyfile(seed/'sandbox_enter.py', ENTER)
    ENTER.chmod(0o755)
    claude = ENTER.with_name('omnigent-claude')
    shutil.copyfile(seed/'omnigent_claude.py', claude)
    claude.chmod(0o755)
    units = Path('/etc/systemd/system')
    (units/'llm-sandbox-ssh.socket').write_text(SSH_SOCKET_UNIT)
    (units/'llm-sandbox-ssh@.service').write_text(SSH_SERVICE_UNIT.format(ssh_dir=SSH_DIR))
    subprocess.run(['systemctl', 'daemon-reload'], check=True)
    subprocess.run(['systemctl', 'stop', 'sshd-vsock.socket'], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(['systemctl', 'start', 'llm-sandbox-ssh.socket'], check=True)
    SESSION_DIR.mkdir(mode=0o700, exist_ok=True)
    os.chown(SESSION_DIR, user.pw_uid, user.pw_gid)


def write_session(environment, workdir, target=None):
    """Everything sandbox-enter needs to start a session like the console one."""
    target = target or SESSION_DIR/'session.json'
    partial = target.with_name('.session.json')
    descriptor = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w') as output:
        json.dump({'environment': environment, 'workdir': str(workdir)}, output)
    partial.rename(target)


def project_folder(root, relative):
    path = Path(relative)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError('project folder must be relative to the workspace')
    directory = (root/path).resolve(strict=True)
    if not directory.is_relative_to(root) or not directory.is_dir():
        raise ValueError('project folder must be inside the workspace')
    return directory


def guest_path(home):
    return (f'{home}/.cargo/bin:{home}/.local/bin:{home}/.opencode/bin:'
            f'{home}/.bun/bin:/usr/local/bin:/usr/bin:/bin')


def session():
    user = pwd.getpwuid(1000)
    config = json.loads(Path('/mnt/seed/session.json').read_text())
    mounts = config.get('mounts', [])
    for index in [len(mounts), *range(len(mounts))]:
        target = Path(f'/mnt/state{index}') if index < len(mounts) else Path('/mnt/report')
        target.mkdir(parents=True, exist_ok=True)
        tag = f'state{index}' if index < len(mounts) else 'report'
        readonly = index < len(mounts) and mounts[index].get('readonly')
        options = ['-o', 'ro'] if readonly else []
        subprocess.run(['mount', '-t', 'virtiofs', *options, tag, str(target)], check=True)
    for asset in config.get('assets', []):
        target = Path(asset['target'])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(Path('/mnt/seed')/asset['seed'], target)
    # Standalone Codex keeps its SQLite files on the guest disk. Its shared
    # configuration mount is not exclusively locked for WAL access.
    sqlite_home = Path('/var/lib/llm-sandbox/codex-sqlite')
    sqlite_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    sqlite_home.chmod(0o700)
    os.chown(sqlite_home, user.pw_uid, user.pw_gid)
    # Verification uses a disposable database and leaves the shared state alone.
    omnigent_env = omnigent_environment(mounts, sqlite_home if config.get('verify') else None)
    # A second view of the project under its own name, so tools that label
    # sessions by folder tell projects apart. Needs root to mount.
    workdir = config.get('workdir')
    if workdir:
        workdir = Path(workdir)
        if workdir.parent != Path('/work') or workdir.name in ('', '.', '..'):
            raise RuntimeError(f'workdir must be one folder beneath /work: {workdir}')
        workdir.mkdir(parents=True, exist_ok=True)
        subprocess.run(['mount', '--bind', '/workspace', str(workdir)], check=True)
    else:
        workdir = Path('/workspace')
    if config.get('serve'):
        setup_ssh(user)
    # ,omni up: every session gets full access, whatever mode Omnigent stored.
    explicit = config.get('serve') and config.get('explicit')
    if explicit:
        import omnigent_full_access
        omnigent_full_access.write_policies(Path('/etc'))
        omnigent_full_access.install_hook('/mnt/seed/omnigent_full_access.py', guest_path(user.pw_dir))
    # Needs root: nftables, port 53 and the resolver. Without it, only
    # clients that honour HTTPS_PROXY reach the network, as before.
    try:
        egress = guest_egress.start()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        egress = None
        print(f'Transparent egress unavailable ({exc}); only clients that use HTTPS_PROXY '
              'can reach the network.', flush=True)
    for index, item in enumerate(mounts):
        bind_state(f'/mnt/state{index}', item['target'], user)
    os.setgroups([])
    os.setgid(user.pw_gid)
    os.setuid(user.pw_uid)
    for relative in ('.config/codex', '.claude'):
        (Path(user.pw_dir)/relative).mkdir(mode=0o700, parents=True, exist_ok=True)
    if config.get('project_relative'):
        workdir = project_folder(workdir, config['project_relative'])
    os.chdir(workdir)
    environment = {
        **config.get('environment', {}),
        **omnigent_env,
        'HOME': user.pw_dir,
        'USER': user.pw_name,
        'LOGNAME': user.pw_name,
        'PATH': guest_path(user.pw_dir),
        # Browsers baked into the image, shared and read-only. A project on
        # another Playwright version points this under /workspace instead.
        'PLAYWRIGHT_BROWSERS_PATH': '/opt/ms-playwright',
        'CODEX_HOME': f'{user.pw_dir}/.config/codex',
        'CODEX_SQLITE_HOME': str(sqlite_home),
        'TERM': 'xterm-256color',
        'http_proxy': 'http://10.0.2.100:3128',
        'https_proxy': 'http://10.0.2.100:3128',
        'HTTP_PROXY': 'http://10.0.2.100:3128',
        'HTTPS_PROXY': 'http://10.0.2.100:3128',
        'NO_PROXY': 'localhost,127.0.0.1,::1',
        'no_proxy': 'localhost,127.0.0.1,::1',
        'PS1': ZSH_PROMPT,
    }
    environment.setdefault('CLAUDE_CONFIG_DIR', f'{user.pw_dir}/.claude')
    if any(m['target'] == ZSH_SETTINGS for m in mounts):
        environment['ZDOTDIR'] = zsh_directory(user.pw_dir, ZSH_SETTINGS)
    else:
        seed_zshrc(user.pw_dir)
    with ExitStack() as forwards:
        for port in config.get('mcp_ports', []):
            forwards.enter_context(loopback_forward(port, (MCP_ADDRESS, port)))
        if config.get('serve'):
            from guest_verify import shared_sqlite_checks
            failed = [check for check, passed in shared_sqlite_checks(mounts).items() if not passed]
            if failed:
                raise RuntimeError('shared state does not support SQLite WAL mapping ('+', '.join(failed)+'); '
                                   'update the host launcher and virtiofsd')
            from omnigent_status import start, start_explicit
            if explicit or config.get('mcp_ports'):
                environment['OMNIGENT_CLAUDE_PATH'] = str(ENTER.with_name('omnigent-claude'))
            if explicit:
                # Before write_session, which lets sessions join.
                full_access = omnigent_full_access.check_hook(environment)
                forwards.callback(start_explicit(environment, mounts, full_access))
                write_session(environment, workdir)
            else:
                write_session(environment, workdir)
                forwards.callback(start(environment, mounts))
            Path('/mnt/report/ready').write_text('ready')
            print(f'\nWorkspace VM ready. {workdir} is the writable host directory. '
                  'Sessions arrive over SSH; this console takes no input.\n', flush=True)
            # The host asks for power-off once its last session has ended.
            while not STOP_REQUEST.exists():
                time.sleep(1)
            return 0
        apply_terminal_size()
        Path('/mnt/report/ready').write_text('ready')
        shown = '/workspace' if workdir == Path('/workspace') else f'/workspace (also {workdir})'
        print(f'\nQEMU sandbox ready. {shown} is your writable host directory.\n'
              'Network access goes through the allowlisted HTTPS proxy, with or without proxy settings, '
              'plus any opted-in host MCP ports. '
              'Exit powers off the VM.\n', flush=True)
        if config.get('mcp_ports'):
            print('Host MCP forwards: '+', '.join(f'127.0.0.1:{p}' for p in config['mcp_ports']), flush=True)
        if config.get('verify'):
            from guest_verify import verify
            return verify(mounts, sqlite_home, environment, config.get('verify_image', False),
                          mcp_ports=config.get('mcp_ports', []), egress=egress,
                          hostname=config.get('hostname'), egress_probe=config.get('egress_probe'))
        from guest_verify import shared_sqlite_checks
        failed = [check for check, passed in shared_sqlite_checks(mounts).items() if not passed]
        if failed:
            raise RuntimeError('shared state does not support SQLite WAL mapping ('+', '.join(failed)+'); '
                               'update the host launcher and virtiofsd, then rerun this launcher with --check')
        command = config.get('command')
        if not command:
            command = ['bash', '--noprofile', '--norc', '-i'] if config['agent'] == 'shell' else [config['agent']]
        if command[0] == 'zsh' and not shutil.which('zsh', path=environment['PATH']):
            # Images built before zsh was added; keeps rollback usable.
            command = ['bash', *command[1:]]
        child = subprocess.Popen(command, env=prompt_for(command, environment))
        while child.poll() is None:
            time.sleep(1)
            apply_terminal_size()
        return child.returncode


def main():
    report = {'returncode': 2}
    try:
        report['returncode'] = session()
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
        traceback.print_exc()
    finally:
        # Flush the resume command and drain the serial driver before the
        # service powers off the machine.
        try:
            for stream in (sys.stdout, sys.stderr):
                stream.flush()
            if os.isatty(1):
                termios.tcdrain(1)
        except (OSError, termios.error):
            # A disconnected terminal must not prevent the exit report.
            pass
        try:
            if os.geteuid() == 0:
                user = pwd.getpwuid(1000)
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)
            pending = Path('/mnt/report/exit.pending')
            pending.write_text(json.dumps(report))
            pending.rename('/mnt/report/exit.json')
        except OSError:
            print('Could not write guest exit report; see console log.', flush=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
