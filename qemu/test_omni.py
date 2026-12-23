"""Exercise the installed launcher against a temporary home and a real control socket."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import threading
import time
import unittest

from qemu.workspace_control import OwnedControl, ShutdownTimer, WorkspaceControl
from qemu.workspace_vm import workspace_key

REPO = Path(__file__).resolve().parents[1]


class OmniTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='omni tests ')
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.env = {'HOME': str(self.home), 'PATH': os.environ['PATH']}
        subprocess.run(['sh', 'install.sh'], cwd=REPO, env=self.env, check=True)
        self.config = self.home/'.config/llm-sandbox'
        self.project = self.home/'my project'
        self.web = self.project/'web'
        self.web.mkdir(parents=True)
        (self.project/'.git').mkdir()
        self.key = workspace_key(self.project)
        self.run_dir = self.home/'.cache/llm-sandbox/omnigent-vm'/self.key

    def omni(self, *args, check=True, **env):
        return subprocess.run([self.home/'.local/bin/,omni', *args], env={**self.env, **env},
                              text=True, capture_output=True, cwd=self.web, check=check, timeout=10)

    def test_reinstall_retires_old_launcher_and_keeps_native_commands(self):
        old = self.home/'.local/bin/,omnigent-sandbox.sh'
        self.assertFalse(old.exists())
        old.write_text('old launcher')
        subprocess.run(['sh', 'install.sh'], cwd=REPO, env=self.env, check=True)
        self.assertFalse(old.exists())
        env = dict(SANDBOX_DRY_RUN='1', SANDBOX_QEMU_DISK='/images/example')
        for command in ('doctor', 'stop', '--help'):
            argv = shlex.split(self.omni('--', command, **env).stdout)
            self.assertEqual(argv[argv.index('--command')+1:], ['omnigent', command])

    def test_inspection_without_image_or_state(self):
        self.assertIn('No running', self.omni('status').stdout)
        self.assertIn(self.key, self.omni('doctor').stdout)
        self.assertIn('no supervisor log', self.omni('logs', check=False).stderr)
        self.assertFalse(self.run_dir.exists())
        self.assertFalse((self.config/'omnigent-workspaces').exists())

    def test_launch_shortcuts_and_extra_harnesses(self):
        env = dict(SANDBOX_DRY_RUN='1', SANDBOX_QEMU_DISK='/images/example')
        for args, expected in [((), ['omnigent', 'run']), (('shell',), ['zsh']),
                               (('codex', '-p', 'hello world'), ['omnigent', 'codex', '-p', 'hello world'])]:
            argv = shlex.split(self.omni(*args, **env).stdout)
            self.assertEqual(argv[argv.index('--command')+1:], expected)
            self.assertFalse(any(x.endswith('/.gemini') for x in argv))
        argv = shlex.split(self.omni(**env, SANDBOX_OMNIGENT_EXTRAS='agy,opencode,agy').stdout)
        for mount in ('.gemini', '.config/opencode', '.local/share/opencode'):
            self.assertEqual(sum(x.endswith(':/home/fedora/'+mount) for x in argv), 1)
        bad = self.omni(**env, SANDBOX_OMNIGENT_EXTRAS='unknown', check=False)
        self.assertNotEqual(bad.returncode, 0)

    def test_up_passes_folders_and_access_options(self):
        env = dict(SANDBOX_DRY_RUN='1', SANDBOX_QEMU_DISK='/images/example')
        argv = shlex.split(self.omni('up', '--mcp-port', '8000', '../my app', 'b', **env).stdout)
        self.assertEqual(argv[2], 'up')
        self.assertEqual([argv[i+1] for i, a in enumerate(argv) if a == '--path'], ['../my app', 'b'])
        self.assertEqual(argv[argv.index('--mcp-port')+1], '8000')
        self.assertFalse(any('dangerously' in a for a in argv))
        self.assertNotIn('--path', shlex.split(self.omni('up', **env).stdout))
        self.assertIn('unknown ,omni up option', self.omni('up', '--force', **env, check=False).stderr)
        self.assertNotEqual(self.omni('up', **env, SANDBOX_OMNIGENT_VM='single', check=False).returncode, 0)

    def test_stop_by_path_and_restart_with_an_owned_vm(self):
        self.run_dir.mkdir(parents=True, mode=0o700)
        self.run_dir.parent.chmod(0o700)
        (self.run_dir/'launch.json').write_text(json.dumps(
            {'root': str(self.project), 'explicit': True, 'name': 'my-project-x'}))
        (self.run_dir/'vm.json').write_text('{}')
        report = self.home/'report'
        report.mkdir()
        lock = (self.run_dir/'supervisor.lock').open('w')
        fcntl.flock(lock, fcntl.LOCK_EX)
        with (self.run_dir/'clients.lock').open('w') as clients:
            fcntl.flock(clients, fcntl.LOCK_SH)
            control = OwnedControl(self.run_dir, clients.fileno(), report)
            control.ready = True
            def supervise():
                while not control.poll():
                    time.sleep(.02)
                control.close()
                lock.close()
            thread = threading.Thread(target=supervise)
            thread.start()
            status = self.omni('status').stdout
            self.assertIn('my-project-x', status)
            self.assertIn('manual', status)
            self.assertIn('Full access  unknown', self.omni('doctor').stdout)
            self.assertIn('belongs to an ,omni up', self.omni('restart', '--force', check=False).stderr)
            self.assertIn('no workspace VM', self.omni('stop', str(self.home), check=False).stderr)
            other = self.project/'other'
            (other/'.git').mkdir(parents=True)
            self.assertIn('no workspace VM', self.omni('stop', str(other), check=False).stderr)
            # An open terminal does not block it, and --force is not needed.
            self.assertIn('Stopped', self.omni('stop', str(self.web)).stdout)
            thread.join(5)
            self.assertFalse(thread.is_alive())

    def test_import_login_selects_one_project_and_preserves_shared_login(self):
        source = self.config/'omnigent-workspaces'/self.key
        source.mkdir(parents=True)
        (source/'auth_tokens.json').write_text('{"token": "private"}')
        (source/'config.yaml').write_text('server: https://test.example\nhost: {name: old}\n')
        result = self.omni('import-login', '..')
        self.assertNotIn('private', result.stdout+result.stderr)
        shared = self.config/'omnigent'
        self.assertEqual((shared/'config.yaml').read_text(), 'server: https://test.example\n')
        self.assertEqual((shared/'auth_tokens.json').stat().st_mode & 0o777, 0o600)
        (source/'auth_tokens.json').write_text('{}')
        self.assertIn('already exists', self.omni('import-login', '..', check=False).stderr)
        self.assertIn('private', (shared/'auth_tokens.json').read_text())

    def test_installed_subfolder_join_checks_access_before_starting_ssh(self):
        run = self.run_dir
        run.mkdir(parents=True, mode=0o700)
        run.parent.chmod(0o700)
        (run/'launch.json').write_text(json.dumps({'root': str(self.project)}))
        (run/'vm.json').write_text(json.dumps({'cid': 77}))
        image = self.home/'image'
        image.touch(mode=0o400)
        info = image.stat()
        settings = {
            'MCP ports': [8000],
            'allowlist': hashlib.sha256((self.config/'egress-allowlist.txt').read_bytes()).hexdigest(),
            'image': [str(image), info.st_dev, info.st_ino, info.st_mtime_ns],
            'mounts': {f'/home/fedora/{target}': str(self.config/source) for source, target in (
                ('zsh', '.config/zsh'), ('claude', '.claude'), ('codex', '.config/codex'),
                ('orca', '.orca'), ('pi', '.pi'), ('omnigent-workspaces/'+self.key, '.omnigent'))},
            'CPUs': 4, 'memory (MiB)': 8192, 'proxy idle timeout': 0,
            'grace (seconds)': 300, 'unattended limit (seconds)': 7200,
        }
        (run/'settings.json').write_text(json.dumps(settings))
        ssh = self.home/'.local/bin/ssh'
        ssh.write_text('#!/bin/bash\necho "${!#}"\n')
        ssh.chmod(0o755)
        env = dict(PATH=f'{ssh.parent}:' + os.environ['PATH'], SANDBOX_QEMU_DISK=str(image),
                   SANDBOX_MCP_PORTS='8000')
        with (run/'supervisor.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            refused = self.omni('--no-host-mcp', 'codex', check=False, **env)
            self.assertIn('Refusing to join', refused.stderr)
            self.assertEqual(refused.stdout, '')
            self.assertEqual(self.omni('codex', **env).stdout.strip(), 'web omnigent codex --dangerously-bypass-approvals-and-sandbox')

    def test_status_logs_doctor_and_stop(self):
        self.exercise_running_workspace('stop')

    def test_restart_validates_before_stopping_and_launches_again(self):
        self.exercise_running_workspace('restart')

    def exercise_running_workspace(self, action):
        run = self.run_dir
        run.mkdir(parents=True, mode=0o700)
        run.parent.chmod(0o700)
        (run/'launch.json').write_text(json.dumps({'root': str(self.project)}))
        (run/'supervisor.log').write_text('started successfully')
        (run/'vm.json').write_text(json.dumps({'run': str(run)}))
        (run/'omnigent-status.json').write_text(json.dumps(dict(
            activity='idle', timestamp=time.time(), tasks=0, connection='online',
            login='verified', harnesses=['codex'], server='https://test.example')))
        with (run/'clients.lock').open('a') as clients, (run/'supervisor.lock').open('a') as supervisor:
            fcntl.flock(supervisor, fcntl.LOCK_EX)
            control = WorkspaceControl(run, clients.fileno(), run, ShutdownTimer())
            done = threading.Event()

            def serve():
                try:
                    while not done.wait(.01) and not control.poll():
                        pass
                finally:
                    control.close()
                    fcntl.flock(supervisor, fcntl.LOCK_UN)

            worker = threading.Thread(target=serve)
            worker.start()
            try:
                self.assertIn('online', self.omni('status').stdout)
                self.assertIn('codex', self.omni('doctor').stdout)
                self.assertIn('sandbox.process-decisions.jsonl', self.omni('logs').stdout)
                self.assertIn('Would restart', self.omni('restart', SANDBOX_DRY_RUN='1').stdout)
                if action == 'stop':
                    self.assertIn('Stopped', self.omni('stop').stdout)
                else:
                    image = self.home/'image'
                    failed = self.omni('restart', check=False, SANDBOX_QEMU_DISK=str(image))
                    self.assertNotEqual(failed.returncode, 0)
                    self.assertFalse(control.stopping)
                    image.touch(mode=0o400)
                    # Capture the relaunched command instead of booting QEMU.
                    runtime = self.config/'qemu/workspace_vm.py'
                    runtime.rename(runtime.with_name('real_workspace_vm.py'))
                    runtime.write_text(
                        'import os, sys\n'
                        'from real_workspace_vm import *\n'
                        "if __name__ == '__main__':\n"
                        '    print(os.environ["SANDBOX_OMNIGENT_ROOT"])\n'
                        '    print(sys.argv[-2:])\n')
                    result = self.omni('restart', SANDBOX_QEMU_DISK=str(image))
                    self.assertIn(str(self.project), result.stdout)
                    self.assertIn("['omnigent', 'run']", result.stdout)
            finally:
                done.set()
                worker.join()
