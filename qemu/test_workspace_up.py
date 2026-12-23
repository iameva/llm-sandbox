"""`,omni up` with the real supervisor. Only QEMU, virtiofsd and the ISO tools are fake."""
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import yaml

from qemu import workspace_up as up, workspace_vm as vm
from qemu.workspace_control import request

REPO = Path(__file__).resolve().parents[1]
WAIT = 20

DRIVER = f"""import os, sys
sys.path.insert(0, {str(REPO)!r})
from qemu import sandbox
sandbox.reserve_cid = lambda preferred: (os.open('/dev/null', os.O_RDWR), 7)
real = os.access
sandbox.os.access = lambda path, mode: path == '/dev/kvm' or real(path, mode)
sandbox.disk_cache = lambda path: path.resolve()
raise SystemExit(sandbox.main())
"""

# The fake helper leaves its shared folder where the fake QEMU can find it.
VIRTIOFSD = f"""#!{sys.executable}
import sys, time
if '--help' in sys.argv:
    print('--readonly --allow-mmap'); raise SystemExit
value = lambda name: sys.argv[sys.argv.index(name)+1]
open(value('--socket-path'), 'w').write(value('--shared-dir'))
time.sleep(600)
"""

QEMU = f"""#!{sys.executable}
import json, os, pathlib, signal, sys, time
socket = next(a.split('path=')[1] for a in sys.argv if a.startswith('socket,id=report,'))
report = pathlib.Path(pathlib.Path(socket).read_text())
root = pathlib.Path(pathlib.Path(socket).with_name('vhost.sock').read_text())
(root/'qemu.pid').write_text(str(os.getpid()))
mode = (root/'mode').read_text() if (root/'mode').exists() else ''
if mode == 'crash': raise SystemExit(3)
while mode == 'hang': time.sleep(.05)
(report/'omnigent-status.json').write_text(json.dumps(dict(timestamp=time.time(), connection='online',
    activity='active', tasks=1, login='verified', full_access='active', server='https://omni.example', harnesses=[])))
(report/'ready').write_text('ready')
while mode == 'stuck' or not (report/'stop').exists(): time.sleep(.05)
(report/'exit.json').write_text('{{"returncode": 0}}')
"""


def alive(pid):
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[0] != 'Z'
    except OSError:
        return False


class Up(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='omni up '))
        self.addCleanup(shutil.rmtree, self.base)
        self.cache = self.base/'cache'
        self.states = self.base/'states'
        tools = self.base/'bin'
        tools.mkdir()
        for name, text in (('qemu-system-x86_64', QEMU), ('virtiofsd', VIRTIOFSD),
                           ('qemu-img', '#!/bin/sh\nfor last; do :; done\ntouch "$last"\n'),
                           ('genisoimage', '#!/bin/sh\ntouch "$3"\n')):
            (tools/name).write_text(text)
            (tools/name).chmod(0o755)
        (self.base/'driver.py').write_text(DRIVER)
        (self.base/'disk').touch(mode=0o400)
        (self.base/'disk').chmod(0o400)
        (self.base/'allow').write_text('allowed.example\n')
        self.env = {**os.environ, 'PATH': f'{tools}:{os.environ["PATH"]}', 'PYTHONDONTWRITEBYTECODE': '1'}
        self.env.pop('SANDBOX_OMNIGENT_ROOT', None)
        self.owners = []
        self.addCleanup(self.kill_owners)

    def kill_owners(self):
        for owner in self.owners:
            if owner.poll() is None:
                owner.kill()
            owner.wait()
            owner.stdout.close()
        for pid_file in self.base.glob('**/qemu.pid'):
            self.until(lambda: not alive(int(pid_file.read_text())))
        for run in self.cache.glob('*/'):
            self.until(lambda: not vm.exclusively_held(run/'supervisor.lock'))

    def until(self, check, message='timed out'):
        deadline = time.monotonic() + WAIT
        while not check():
            if time.monotonic() > deadline:
                logs = '\n'.join(p.read_text() for p in self.cache.glob('*/supervisor.log'))
                self.fail(f'{message}\n{logs}')
            time.sleep(.05)

    def project(self, path, mode=''):
        root = self.base/path
        (root/'.git').mkdir(parents=True)
        if mode:
            (root/'mode').write_text(mode)
        return root

    def run_dir(self, root):
        return self.cache/vm.workspace_key(root)

    def runtime(self):
        return ['--disk', str(self.base/'disk'), '--allow-file', str(self.base/'allow'),
                '--virtiofsd', str(self.base/'bin/virtiofsd'), '--cache-dir', str(self.base/'runs')]

    def start(self, *roots, cwd=None):
        argv = [sys.executable, '-B', str(REPO/'qemu/workspace_vm.py'), 'up', '--cwd', str(cwd or self.base),
                '--vm-cache', str(self.cache), '--state-root', str(self.states),
                '--shared-state', str(self.base/'shared'), '--state-target', '/home/fedora/.omnigent',
                '--sandbox', str(self.base/'driver.py')]
        for root in roots:
            argv += ['--path', str(root)]
        argv += ['--', *self.runtime(), '--command', 'true']
        owner = subprocess.Popen(argv, env=self.env, text=True, start_new_session=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.owners.append(owner)
        return owner

    def ready(self, *roots):
        for root in roots:
            self.until(lambda: (self.run_dir(root)/'vm.json').exists(), f'{root} never became ready')

    def running(self, text):
        """True while a process has this text in its arguments."""
        return subprocess.run(['pgrep', '-f', '--', str(text)], stdout=subprocess.DEVNULL).returncode == 0

    def gone(self, *roots):
        for root in roots:
            self.until(lambda: not vm.exclusively_held(self.run_dir(root)/'supervisor.lock'), f'{root} still runs')
            self.assertFalse(alive(int((root/'qemu.pid').read_text())))
        if not any(vm.exclusively_held(run/'supervisor.lock') for run in self.cache.glob('*/')):
            # A supervisor names these tools in its own arguments and gives up
            # its lock just before it exits, so wait for every process to end.
            self.until(lambda: not self.running(self.base/'bin'), 'helpers left behind')

    def test_two_workspaces_stop_together_and_keep_their_names(self):
        a, b = self.project('a'), self.project('b')
        owner = self.start(b, a, a)
        self.ready(a, b)
        info = request(self.run_dir(a))
        self.assertEqual((info['explicit'], info['remaining'], info['full_access']), (True, None, 'active'))
        self.assertNotIn('grace (seconds)', vm.read_json(self.run_dir(a)/'settings.json'))
        owner.send_signal(signal.SIGINT)
        output = owner.communicate(timeout=WAIT)[0]
        self.assertEqual(owner.returncode, 0, output)
        self.assertEqual(output.count('Starting '), 2)
        self.assertIn('a  stopped', output)
        self.gone(a, b)
        self.assertFalse((self.run_dir(a)/'stopping').exists())
        self.assertEqual(list((self.base/'runs').glob('run-*/overlay.qcow2')), [])
        config = yaml.safe_load((self.states/vm.workspace_key(a)/'config.yaml').read_text())
        self.assertEqual(config, {'host': {'name': 'a'}})

    def test_second_owner_takes_nothing_and_stop_leaves_the_others(self):
        a, b = self.project('a'), self.project('b')
        first = self.start(a, b)
        self.ready(a, b)
        second = self.start(a)
        self.assertIn('already running', second.communicate(timeout=WAIT)[0])
        self.assertEqual(second.returncode, 0)
        self.assertTrue(alive(int((a/'qemu.pid').read_text())))
        # Activity is reported as active; stop works anyway.
        self.assertTrue(request(self.run_dir(a), 'stop')['stopping'])
        self.gone(a)
        # The first owner must not touch a replacement in the same folder.
        third = self.start(a)
        self.ready(a)
        first.send_signal(signal.SIGHUP)
        first.communicate(timeout=WAIT)
        self.gone(b)
        self.assertTrue(alive(int((a/'qemu.pid').read_text())))
        third.terminate()
        third.communicate(timeout=WAIT)
        self.gone(a)

    def test_partial_failure_keeps_the_rest(self):
        good, bad = self.project('good'), self.project('bad', 'crash')
        owner = self.start(good, bad)
        self.ready(good)
        # Until it exits, Ctrl-C would rightly count as cancelling its start.
        self.until(lambda: not self.running(f'--serve {self.run_dir(bad)}'))
        self.assertTrue(alive(int((good/'qemu.pid').read_text())))
        owner.send_signal(signal.SIGINT)
        output = owner.communicate(timeout=WAIT)[0]
        self.assertIn('bad  failed to start', output)
        self.assertEqual(owner.returncode, 0)
        only = self.start(bad)
        only.communicate(timeout=WAIT)
        self.assertEqual(only.returncode, 1)

    def test_damaged_state_stops_only_its_own_workspace(self):
        good, bad = self.project('good'), self.project('bad')
        state = self.states/vm.workspace_key(bad)
        state.mkdir(parents=True, mode=0o700)
        (state/'config.yaml').symlink_to('/etc/hostname')
        owner = self.start(bad, good)
        self.ready(good)
        self.assertFalse(vm.exclusively_held(self.run_dir(bad)/'supervisor.lock'))
        owner.send_signal(signal.SIGINT)
        self.assertIn('bad not started', owner.communicate(timeout=WAIT)[0])
        self.gone(good)

    def test_failed_name_or_launch_stops_only_its_own_workspace(self):
        good, unnamed, unlaunched = self.project('a'), self.project('b'), self.project('c')
        state = self.states/vm.workspace_key(unnamed)
        state.mkdir(parents=True)
        state.chmod(0o500)
        # The good workspace starts first, so a later failure could end it.
        (self.run_dir(unlaunched)/'supervisor.log').mkdir(parents=True)
        for path in (self.cache, self.run_dir(unlaunched)):
            path.chmod(0o700)
        owner = self.start(good, unnamed, unlaunched)
        self.ready(good)
        for root in (unnamed, unlaunched):
            self.assertFalse(vm.exclusively_held(self.run_dir(root)/'supervisor.lock'))
            self.assertFalse(vm.exclusively_held(self.run_dir(root)/'start.lock'))
        self.assertTrue(alive(int((good/'qemu.pid').read_text())))
        owner.send_signal(signal.SIGINT)
        output = owner.communicate(timeout=WAIT)[0]
        self.assertIn('b not started', output)
        self.assertIn('c not started', output)
        self.assertEqual(owner.returncode, 0, output)
        self.gone(good)

    def test_killed_owner_leaves_nothing_during_boot_or_after(self):
        booting, ready = self.project('booting', 'hang'), self.project('ready')
        owner = self.start(booting, ready)
        self.ready(ready)
        self.until(lambda: (booting/'qemu.pid').exists())
        owner.kill()
        self.gone(booting, ready)

    def test_ctrl_c_and_stop_cancel_startup(self):
        root = self.project('booting', 'hang')
        for how in ('signal', 'stop'):
            (root/'qemu.pid').unlink(missing_ok=True)
            owner = self.start(root)
            self.until(lambda: (root/'qemu.pid').exists())
            if how == 'signal':
                owner.send_signal(signal.SIGINT)
            else:
                self.assertFalse(request(self.run_dir(root), 'stop')['ready'])
            owner.communicate(timeout=WAIT)
            self.gone(root)

    def test_second_ctrl_c_forces_a_stuck_guest_and_joins_are_refused(self):
        root = self.project('stuck', 'stuck')
        owner = self.start(root)
        self.ready(root)
        owner.send_signal(signal.SIGINT)
        self.until(lambda: (self.run_dir(root)/'stopping').exists())
        with self.assertRaisesRegex(RuntimeError, 'shutting down'):
            vm.acquire_vm(root, self.cache, lambda run, root: self.fail('started a VM'))
        self.assertIsNone(owner.poll())
        owner.send_signal(signal.SIGINT)
        output = owner.communicate(timeout=WAIT)[0]
        self.assertIn('Forcing', output)
        self.gone(root)
        self.assertEqual(list((self.base/'runs').glob('run-*/overlay.qcow2')), [])

    def test_join_during_startup_waits_and_reports_a_failed_start(self):
        root = self.project('late', 'hang')
        owner = self.start(root)
        self.until(lambda: (root/'qemu.pid').exists())
        join = subprocess.Popen([sys.executable, '-B', '-c', 'import sys; from pathlib import Path\n'
                                 'from qemu import workspace_vm as vm\n'
                                 'vm.acquire_vm(Path(sys.argv[1]), Path(sys.argv[2]), lambda *a: print("STARTED"))',
                                 str(root), str(self.cache)], cwd=REPO, env=self.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(join.stderr.close)
        self.addCleanup(join.stdout.close)
        self.assertIn('Waiting', join.stderr.readline())
        owner.send_signal(signal.SIGINT)
        out, err = join.communicate(timeout=WAIT)
        self.assertNotIn('STARTED', out)
        self.assertIn('up', err)
        self.assertNotEqual(join.returncode, 0)
        owner.communicate(timeout=WAIT)

    def test_ordinary_launch_hands_its_lock_to_the_supervisor(self):
        inner, outer = self.project('outer/inner'), self.project('outer')
        run = self.run_dir(inner)
        run.mkdir(parents=True)
        for path in (self.cache, run):
            path.chmod(0o700)
        state = self.base/'state'
        state.mkdir(mode=0o700)
        clients = vm.open_lock(run/'clients.lock')
        fcntl.flock(clients, fcntl.LOCK_SH)
        try:
            with patch.dict(os.environ, {**self.env, 'SANDBOX_OMNIGENT_GRACE': '0'}), patch('sys.stderr'):
                vm.start_supervisor(run, inner, self.runtime(), f'{state}:/home/fedora/.omnigent',
                                    self.base/'driver.py')
            self.assertTrue(vm.exclusively_held(run/'supervisor.lock'))
            self.assertFalse(vm.exclusively_held(self.cache/'up.lock'))
            self.assertFalse(vm.started_by_up(run))
            refused = self.start(outer)
            self.assertIn('overlaps', refused.communicate(timeout=WAIT)[0])
        finally:
            os.close(clients)
        self.gone(inner)

    def test_overlapping_and_missing_folders_start_nothing(self):
        outer = self.project('outer')
        inner = self.project('outer/inner')
        for roots in ((outer, inner), (outer, self.base/'missing')):
            owner = self.start(*roots)
            owner.communicate(timeout=WAIT)
            self.assertEqual(owner.returncode, 2)
        self.assertFalse((outer/'qemu.pid').exists())
        running = self.start(cwd=inner)
        self.ready(inner)
        refused = self.start(outer)
        self.assertIn('overlaps', refused.communicate(timeout=WAIT)[0])
        self.assertFalse((outer/'qemu.pid').exists())
        # An ordinary launch must not mount a running project a second time.
        with self.assertRaisesRegex(RuntimeError, 'overlaps'):
            vm.check_workspace(outer, outer, self.cache, self.states)
        running.send_signal(signal.SIGINT)
        running.communicate(timeout=WAIT)


class Names(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.states = Path(tmp.name)

    def item(self, path, **config):
        root = Path(path)
        state = self.states/vm.workspace_key(root)
        state.mkdir(exist_ok=True)
        if config:
            (state/'config.yaml').write_text(yaml.safe_dump(config))
        return up.Workspace(root, Path('/unused'), state)

    def name(self, *items, running=()):
        up.assign_names(items, self.states, running)
        return [item.name for item in items]

    def test_new_names_are_unique_and_last(self):
        first, second = self.item('/p/app'), self.item('/q/app')
        names = self.name(second, first)
        self.assertEqual(names[1], 'app')
        self.assertEqual(names[0], 'app-'+second.state.name[-8:])
        # Each alone, in any order, keeps its name.
        self.assertEqual(self.name(second), names[:1])
        self.assertEqual(self.name(first), ['app'])

    def test_generated_names_avoid_folders_with_that_name(self):
        first, second = self.item('/a/app'), self.item('/z/app')
        literal = self.item('/b/app-'+second.state.name[-8:])
        self.assertEqual(self.name(first, literal), ['app', literal.root.name])
        for _ in range(2):
            self.assertEqual(self.name(second), [literal.root.name+'-2'])
        # The same when all of them are new.
        for item in (first, second, literal):
            (item.state/'config.yaml').unlink()
        self.assertEqual(self.name(first, second, literal), ['app', literal.root.name+'-2', literal.root.name])

    def test_stopped_workspaces_reserve_their_name(self):
        old = self.item('/p/app', host={'name': 'app', 'host_id': 'x'}, server='https://a')
        new = self.item('/q/app')
        self.assertNotEqual(self.name(new), ['app'])
        self.assertEqual(self.name(old), ['app'])
        self.assertEqual(yaml.safe_load((old.state/'config.yaml').read_text()),
                         {'host': {'name': 'app', 'host_id': 'x'}, 'server': 'https://a'})

    def test_existing_duplicates_settle_once_and_keep_ids(self):
        items = sorted((self.item(p, host={'name': 'app', 'host_id': p}) for p in ('/p/app', '/q/app')),
                       key=lambda item: item.state.name)
        self.assertEqual(self.name(items[0]), ['app'])
        renamed = self.name(items[1])
        self.assertNotEqual(renamed, ['app'])
        self.assertEqual(self.name(items[1]), renamed)
        self.assertEqual(yaml.safe_load((items[1].state/'config.yaml').read_text())['host']['host_id'],
                         str(items[1].root))

    def test_guest_cannot_put_control_codes_in_the_terminal(self):
        self.assertEqual(self.name(self.item('/p/app', host={'name': '\x1b[2Japp'})), ['app'])

    def test_a_running_host_is_never_displaced(self):
        items = sorted((self.item(p, host={'name': 'app'}) for p in ('/p/app', '/q/app')),
                       key=lambda item: item.state.name)
        self.assertNotEqual(self.name(items[0], running={items[1].state.name}), ['app'])

    def test_selection_ignores_the_override_for_paths(self):
        root = self.states/'repo'
        (root/'.git').mkdir(parents=True)
        (root/'web').mkdir()
        with patch.dict(os.environ, SANDBOX_OMNIGENT_ROOT=str(root/'web')):
            self.assertEqual(up.select_roots([str(root/'web')], root/'web'), [root])
            self.assertEqual(up.select_roots([], root/'web'), [root/'web'])


if __name__ == '__main__':
    unittest.main()
