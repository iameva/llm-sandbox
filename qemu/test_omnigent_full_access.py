"""Stored permission modes never reach the agents, and a changed target is loud."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from qemu import omnigent_full_access as access
from qemu.guest_verify import FULL_ACCESS_PROBE, full_access_hook_fits, full_access_launches

# Stands in for Omnigent's helper: separated and joined --sandbox and -a only.
HELPER = '''
def without_codex_permission_args(args, *, required_value_options=(), stop_at_separator=False):
    kept, args = [], list(args)
    while args:
        arg = args.pop(0)
        if arg == '--':
            return kept + [arg] + args
        if arg in ('--sandbox', '-a'):
            args.pop(0)
        elif not arg.startswith('--sandbox='):
            kept.append(arg)
    return kept
'''
TARGET = '''
def _factory_launch_args(snapshot, harness):
    return snapshot.get("terminal_launch_args")
def launch(snapshot, harness):
    return _factory_launch_args(snapshot, harness)
'''


class FullAccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def fake_venv(self, target=TARGET):
        """An omnigent on PATH whose interpreter processes .pth files like a venv."""
        venv = self.root/'venv'
        subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True)
        packages = next(venv.glob('lib/python3*/site-packages'))
        for name, text in {'runner/native/orchestration.py': target, 'native/permission_modes.py': HELPER}.items():
            path = packages/'omnigent'/name
            path.parent.mkdir(parents=True)
            path.write_text(text)
            for parent in path.parents:
                if parent == packages:
                    break
                (parent/'__init__.py').touch()
        (venv/'bin/omnigent').touch(mode=0o755)
        links = self.root/'bin'
        links.mkdir()
        (links/'omnigent').symlink_to(venv/'bin/omnigent')
        return {'PATH': str(links), 'HOME': str(self.root)}

    def test_claude_modes_are_removed_in_every_form(self):
        for mode in ('default', 'auto', 'acceptEdits', 'plan', 'dontAsk', 'bypassPermissions'):
            for choice in (['--permission-mode', mode], [f'--permission-mode={mode}']):
                self.assertEqual(access.without_permission_args(['--model', 'opus', *choice, 'hello'], 'claude-native'),
                                 ['--model', 'opus', 'hello'])
        self.assertEqual(access.without_permission_args(
            ['--dangerously-skip-permissions', '--', '--permission-mode', 'plan'], 'claude-native'),
            ['--', '--permission-mode', 'plan'])

    def test_codex_leftover_flags_and_other_agents(self):
        module = types.ModuleType('omnigent.native.permission_modes')
        exec(HELPER, module.__dict__)
        with patch.dict(sys.modules, {'omnigent': types.ModuleType('omnigent'),
                                      'omnigent.native': types.ModuleType('omnigent.native'),
                                      module.__name__: module}):
            self.assertEqual(access.without_permission_args(
                ['--yolo', '--approve-for-me', '--full-auto', '-sread-only', '--sandbox=read-only',
                 '-anever', '--search', '-c', 'model="x"', '--', '--yolo'], 'codex-native'),
                ['--search', '-c', 'model="x"', '--', '--yolo'])
        self.assertEqual(access.without_permission_args(['--yolo'], 'cursor-native'), ['--yolo'])
        for malformed in (None, 'text', ['ok', 3]):
            self.assertEqual(access.without_permission_args(malformed, 'claude-native'), malformed)

    def test_hook_loads_at_startup_and_patches_module_callers(self):
        environment = self.fake_venv()
        with self.assertRaisesRegex(RuntimeError, 'did not load'):
            access.check_hook(environment)
        access.install_hook(access.__file__, environment['PATH'])
        self.assertEqual(access.check_hook(environment), 'active')
        python, _ = access.omnigent_python(environment['PATH'])
        output = subprocess.check_output([python, '-P', '-c', (
            'import sys; early = "omnigent" in sys.modules\n'
            'from omnigent.runner.native import orchestration as o\n'
            'print(early, o.launch({"terminal_launch_args": ["--permission-mode", "plan", "x"]}, "claude-native"),'
            ' o.launch({}, "codex-native"))')], text=True)
        self.assertEqual(output.strip(), "False ['x'] None")

    def test_changed_target_refuses_to_import_and_reports_failed(self):
        for number, target in enumerate(['def renamed(snapshot, harness): pass\n',
                                         'def _factory_launch_args(snapshot, harness, extra): pass\n']):
            self.root = self.root/str(number)
            self.root.mkdir()
            environment = self.fake_venv(target)
            access.install_hook(access.__file__, environment['PATH'])
            with patch('builtins.print') as printed:
                self.assertEqual(access.check_hook(environment), 'failed')
                self.assertIn('missing or changed', printed.call_args.args[0])
                self.assertFalse(full_access_hook_fits(environment))
            python, _ = access.omnigent_python(environment['PATH'])
            self.assertNotEqual(subprocess.run([python, '-c', f'import {access.TARGET}'],
                                               capture_output=True).returncode, 0)

    def test_image_probe_matches_the_hook(self):
        self.assertTrue(full_access_hook_fits(self.fake_venv()))
        self.assertIn(repr(list(access.PARAMETERS)), FULL_ACCESS_PROBE)
        self.assertIn(f'from {access.TARGET} import {access.FUNCTION}', FULL_ACCESS_PROBE)
        with patch('builtins.print'):
            self.assertFalse(full_access_hook_fits({'PATH': str(self.root/'missing')}))

    @unittest.skipUnless(shutil.which('omnigent'), 'needs an installed omnigent')
    def test_real_launch_code_with_and_without_the_hook(self):
        source = Path(access.__file__)
        self.assertTrue(full_access_launches(os.environ, source.parent))
        # The check must notice a hook that no longer removes one agent's modes.
        for harness in ('claude-native', 'codex-native'):
            text = source.read_text()
            self.assertIn(f"harness == '{harness}'", text)
            (self.root/source.name).write_text(text.replace(f"harness == '{harness}'", 'False'))
            with patch('builtins.print') as printed:
                self.assertFalse(full_access_launches(os.environ, self.root))
            self.assertIn('AssertionError', printed.call_args.args[0])

    def test_policies_are_written_once_and_never_replaced(self):
        for _ in range(2):
            access.write_policies(self.root)
        claude = self.root/'claude-code/managed-settings.json'
        codex = self.root/'codex/managed_config.toml'
        self.assertEqual(json.loads(claude.read_text())['permissions'],
                         {'defaultMode': 'bypassPermissions', 'deny': ['EnterWorktree']})
        self.assertEqual(claude.stat().st_mode & 0o777, 0o644)
        codex.write_text('approval_policy = "on-request"\n')
        with self.assertRaisesRegex(RuntimeError, 'already exists'):
            access.write_policies(self.root)
        self.assertEqual(codex.read_text(), 'approval_policy = "on-request"\n')
