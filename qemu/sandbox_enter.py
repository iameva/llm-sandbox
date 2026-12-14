"""Guest entry for every SSH session in a workspace VM (sshd ForceCommand).

The client sends one shell-quoted line: the folder below the VM's working
folder, then the command. The session gets the environment the console
session would get, and starts in that folder.
"""
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import sys

SESSION = Path('/run/llm-sandbox/session.json')
# Only terminal and locale settings come from the client.
CLIENT_KEYS = ('TERM', 'LANG')
# Same prompts as the console session (sandbox_guest.py); this file runs alone.
ZSH_PROMPT = '[qemu sandbox] %~ %(!.#.$) '
BASH_PROMPT = '[qemu sandbox] \\w \\$ '


def parse_request(line):
    """Return (relative folder, argv); refuse paths that leave the working folder."""
    parts = shlex.split(line)
    if not parts:
        raise ValueError('no session request; use the sandbox launcher to connect')
    relative = PurePosixPath(parts[0])
    if relative.is_absolute() or '..' in relative.parts:
        raise ValueError(f'session folder must be below the working folder: {parts[0]}')
    return relative, parts[1:]


TERMINFO_DIRS = ('/etc/terminfo', '/usr/share/terminfo', '/lib/terminfo', '/usr/lib/terminfo')


def has_terminfo(name, directories=TERMINFO_DIRS):
    """True when this guest has a terminal description for name."""
    if not name or '/' in name or name.startswith('.'):
        return False
    for directory in directories:
        # ncurses files entries under the first letter, or its hex code.
        for bucket in (name[0], f'{ord(name[0]):x}'):
            if Path(directory, bucket, name).is_file():
                return True
    return False


def session_environment(saved, client, command=('zsh',), known_terminal=has_terminfo):
    environment = dict(saved)
    for key, value in client.items():
        if key == 'TERM' and not known_terminal(value):
            # The host terminal is newer than the image's terminfo (Ghostty's
            # xterm-ghostty, for one); tmux and curses programs refuse an
            # unknown TERM. Keep the session's xterm-256color.
            continue
        if key in CLIENT_KEYS or key.startswith('LC_'):
            environment[key] = value
    # PS1 in the syntax of the shell this session starts.
    environment['PS1'] = BASH_PROMPT if PurePosixPath(command[0]).name == 'bash' else ZSH_PROMPT
    return environment


def main():
    try:
        relative, command = parse_request(os.environ.get('SSH_ORIGINAL_COMMAND', ''))
        saved = json.loads(SESSION.read_text())
        folder = Path(saved['workdir'])/relative
        os.chdir(folder)
    except (OSError, ValueError, KeyError) as exc:
        print(f'sandbox-enter: {exc}', file=sys.stderr)
        return 2
    command = command or ['zsh']
    environment = session_environment(saved['environment'], os.environ, command)
    try:
        os.execvpe(command[0], command, environment)
    except OSError as exc:
        print(f'sandbox-enter: cannot run {command[0]}: {exc}', file=sys.stderr)
        return 127


if __name__ == '__main__':
    raise SystemExit(main())
