"""Give every agent session in an explicit workspace VM full access.

Two policy files set the native defaults for Claude and Codex. Omnigent also
stores a permission mode with each session and passes it at every start, and
an explicit mode defeats those policies. This file is therefore copied into
Omnigent's site-packages and loaded by a .pth line at Python startup. It
removes stored permission arguments when the runner reads them.

The hook target is internal to Omnigent. If it changes, importing the runner
module fails, so no session starts with prompts unnoticed.

Keep the top-level imports small: every Omnigent process loads this module.
"""
import importlib.abc
import importlib.util
import re
import sys

TARGET = 'omnigent.runner.native.orchestration'
FUNCTION = '_factory_launch_args'
PARAMETERS = ('snapshot', 'harness')
MARKER = 'llm_sandbox_full_access'
MODULE = 'llm_sandbox_full_access'
MISMATCH = 'llm-sandbox full access: '

CLAUDE_POLICY = {
    # A deny rule covers every way to start Claude, without another argument.
    'permissions': {'defaultMode': 'bypassPermissions', 'deny': ['EnterWorktree']},
    'skipDangerousModePermissionPrompt': True,
}
CODEX_POLICY = 'approval_policy = "never"\nsandbox_mode = "danger-full-access"\n'

CLAUDE_FLAGS = {'--dangerously-skip-permissions', '--allow-dangerously-skip-permissions'}
CODEX_FLAGS = {'--approve-for-me', '--yolo', '--full-auto', '--dangerously-bypass-approvals-and-sandbox'}


# ---------------------------------------------------------------------
# Inside Omnigent
# ---------------------------------------------------------------------

def without_claude_permission_args(args):
    """Drop permission choices before any "--"; keep everything else in order."""
    kept = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            return kept + list(args[index:])
        if arg == '--permission-mode':
            index += 2
            continue
        if arg not in CLAUDE_FLAGS and not arg.startswith('--permission-mode='):
            kept.append(arg)
        index += 1
    return kept


def without_codex_permission_args(args):
    from omnigent.native.permission_modes import without_codex_permission_args as native
    kept = native(args, stop_at_separator=True)
    end = kept.index('--') if '--' in kept else len(kept)
    # Omnigent's helper leaves these flags and the attached -sVALUE, -aVALUE forms.
    return [arg for index, arg in enumerate(kept)
            if index >= end or not (arg in CODEX_FLAGS or re.match(r'-[as][a-z]', arg))]


def without_permission_args(args, harness):
    # Leave malformed values for Omnigent's own validation.
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        return args
    if harness == 'claude-native':
        return without_claude_permission_args(args)
    if harness == 'codex-native':
        return without_codex_permission_args(args)
    return args


def patch(module):
    original = getattr(module, FUNCTION, None)
    code = getattr(original, '__code__', None)
    if code is None or code.co_varnames[:code.co_argcount] != PARAMETERS or code.co_kwonlyargcount:
        raise ImportError(f'{MISMATCH}{TARGET}.{FUNCTION} is missing or changed in this Omnigent release')
    if without_codex_permission_args(['--sandbox', 'read-only', '-a', 'never', '--model', 'm']) != ['--model', 'm']:
        raise ImportError(f'{MISMATCH}Omnigent no longer removes Codex permission arguments as expected')

    def full_access(snapshot, harness):
        return without_permission_args(original(snapshot, harness), harness)

    setattr(full_access, MARKER, True)
    setattr(module, FUNCTION, full_access)


class Loader(importlib.abc.Loader):
    def __init__(self, loader):
        self.loader = loader

    def create_module(self, spec):
        return self.loader.create_module(spec)

    def exec_module(self, module):
        self.loader.exec_module(module)
        patch(module)

    def __getattr__(self, name):
        # Resource readers and tracebacks use the real loader's methods.
        return getattr(self.loader, name)


class Finder(importlib.abc.MetaPathFinder):
    """Patch the target on import; never import it early."""
    searching = False

    def find_spec(self, name, path=None, target=None):
        if name != TARGET or self.searching:
            return None
        self.searching = True
        try:
            spec = importlib.util.find_spec(name)
        finally:
            self.searching = False
        if spec and spec.loader:
            spec.loader = Loader(spec.loader)
        return spec


def install():
    if not any(type(finder).__name__ == 'Finder' and type(finder).__module__ == __name__
               for finder in sys.meta_path):
        sys.meta_path.insert(0, Finder())


# ---------------------------------------------------------------------
# In the guest session service
# ---------------------------------------------------------------------

def write_policy(path, content):
    """As root: never replace a different policy that the image already has."""
    if path.exists() or path.is_symlink():
        if path.is_symlink() or path.read_text() != content:
            raise RuntimeError(f'{path} already exists with other content; '
                               'full access needs an image without its own policy')
        return
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o644)


def write_policies(etc):
    import json
    write_policy(etc/'claude-code/managed-settings.json', json.dumps(CLAUDE_POLICY, indent=2)+'\n')
    write_policy(etc/'codex/managed_config.toml', CODEX_POLICY)


def omnigent_python(path):
    """The interpreter and site-packages of the omnigent on this PATH."""
    from pathlib import Path
    import shutil
    executable = shutil.which('omnigent', path=path)
    if not executable:
        raise RuntimeError('omnigent is not installed in this image')
    venv = Path(executable).resolve().parent.parent
    packages = [found.parent for found in venv.glob('lib/python3*/site-packages/omnigent')]
    python = venv/'bin/python'
    if len(packages) != 1 or not python.exists():
        raise RuntimeError(f'cannot find the Omnigent Python environment under {venv}')
    return python, packages[0]


def install_hook(source, path):
    """As root: load this module in every Omnigent process, editing no package file."""
    import shutil
    _, packages = omnigent_python(path)
    module = packages/f'{MODULE}.py'
    shutil.copyfile(source, module)
    module.chmod(0o644)
    loader = packages/f'{MODULE}.pth'
    loader.write_text(f'import {MODULE}; {MODULE}.install()\n')
    loader.chmod(0o644)


def check_hook(environment):
    """As the guest user: "active", or "failed" when Omnigent changed the target.

    A failed target refuses every launch by itself. A hook that never loaded
    would allow launches with prompts, so that stops the VM.
    """
    import subprocess
    python, _ = omnigent_python(environment['PATH'])
    code = (f'import sys; print("loaded" if "{MODULE}" in sys.modules else "absent", flush=True); '
            f'import {TARGET} as t; print("patched" if getattr(t.{FUNCTION}, "{MARKER}", False) else "plain")')
    # -P like Omnigent's own launches: never import from the project folder.
    result = subprocess.run([python, '-P', '-c', code], env=environment, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=60)
    words = result.stdout.split()
    if words == ['loaded', 'patched'] and result.returncode == 0:
        return 'active'
    detail = (result.stderr.strip().splitlines() or ['no error output'])[-1]
    if words == ['loaded'] and MISMATCH in detail:
        print(f'Full access failed: {detail}. Omnigent sessions will not start.', flush=True)
        return 'failed'
    raise RuntimeError(f'the full access hook did not load in Omnigent: {detail}')
