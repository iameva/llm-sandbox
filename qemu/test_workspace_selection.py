"""Workspace selection, migration and VM access checks."""
import fcntl
import os
from pathlib import Path
import threading
import unittest
from unittest.mock import patch

from qemu import sandbox, workspace_up, workspace_vm as vm
from qemu.test_workspace_vm import Fixture


class WorktreeTests(Fixture):
    def setUp(self):
        super().setUp()
        self.repo = self.base/'my project'
        self.web = self.repo/'web'
        self.api = self.repo/'api'
        self.web.mkdir(parents=True)
        self.api.mkdir()
        (self.repo/'.git').mkdir()
        env = patch.dict(os.environ, SANDBOX_OMNIGENT_ROOT='')
        env.start()
        self.addCleanup(env.stop)

    def test_simultaneous_subfolders_share_the_worktree(self):
        calls, start = self.starter()
        results = []
        threads = [threading.Thread(target=lambda cwd: results.append(vm.acquire_vm(cwd, self.cache, start)),
                                    args=(cwd,)) for cwd in (self.web, self.api)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        for _, _, fd in results:
            os.close(fd)
        self.assertEqual(calls, [self.repo])
        self.assertEqual([root for root, _, _ in results], [self.repo, self.repo])

    def test_nested_worktree_and_override(self):
        self.fake_supervisor(self.repo)
        (self.web/'.git').write_text('gitdir: /elsewhere')
        self.assertEqual(vm.find_root(self.web, self.cache), self.web)
        self.assertEqual(vm.find_root(self.api, self.cache), self.repo)
        with patch.dict(os.environ, SANDBOX_OMNIGENT_ROOT=str(self.api)):
            self.assertEqual(vm.find_root(self.api, self.cache), self.api)
            with self.assertRaisesRegex(ValueError, 'ancestor'):
                vm.find_root(self.web, self.cache)

    def test_previous_subfolder_state_and_live_legacy_conflict(self):
        state = self.base/'states'/vm.workspace_key(self.web)
        state.mkdir(parents=True)
        with patch('sys.stderr') as stderr:
            vm.check_workspace(self.web, self.repo, self.cache, state.parent)
            messages = ''.join(call.args[0] for call in stderr.write.call_args_list)
            self.assertIn(str(state), messages)
            self.assertIn('SANDBOX_OMNIGENT_ROOT=', messages)
        self.fake_supervisor(self.web)
        with self.assertRaisesRegex(RuntimeError, 'older workspace VM'):
            vm.check_workspace(self.repo, self.repo, self.cache, state.parent)

    def test_start_that_races_with_up_checks_the_overlap_again(self):
        (self.web/'.git').mkdir()
        outer = self.run_folder(self.repo)
        up = vm.open_lock(self.cache/'up.lock')
        self.addCleanup(lambda: os.close(up) if up is not None else None)
        fcntl.flock(up, fcntl.LOCK_EX)
        waiting = threading.Event()
        errors = []

        def start(run, root):
            vm.start_supervisor(run, root, ['--disk', 'd'], 'state', Path('/not/started'))

        def launch():
            try:
                vm.acquire_vm(self.web, self.cache, start)
            except RuntimeError as exc:
                errors.append(str(exc))

        def said(*args, **kwargs):
            if 'another workspace' in args[0]:
                waiting.set()

        with patch.object(vm, 'print', said, create=True), patch.object(vm.subprocess, 'Popen') as popen:
            thread = threading.Thread(target=launch, daemon=True)
            thread.start()
            self.assertTrue(waiting.wait(10))
            # `up` can take the inner folder too: the waiting start lets it go.
            self.assertFalse(vm.exclusively_held(self.run_folder(self.web)/'start.lock'))
            self.fake_supervisor(self.repo)
            vm.write_json(outer/'launch.json', {'root': str(self.repo), 'explicit': True})
            os.close(up)
            up = None
            thread.join(10)
        self.assertEqual(len(errors), 1)
        self.assertIn('overlaps', errors[0])
        popen.assert_not_called()

    def test_up_sees_a_start_before_its_supervisor_runs(self):
        lock = vm.reserve_start(self.run_folder(self.repo), self.repo, ['--disk', 'd'])
        self.assertEqual(list(workspace_up.running_roots(self.cache)), [self.repo])
        os.close(lock)
        self.assertEqual(workspace_up.running_roots(self.cache), {})

    def test_batch_preserves_starting_folder(self):
        with patch.object(vm.os, 'execv') as execv, patch('sys.stderr'):
            vm.main(['once', '--cwd', str(self.web), '--vm-cache', str(self.cache),
                     '--state-root', str(self.base/'state'), '--shared-state', str(self.base/'shared'),
                     '--state-target', '/home/fedora/.omnigent', '--', '--batch', '--command', 'pwd'])
        argv = execv.call_args.args[1]
        self.assertEqual(argv[argv.index('--workspace')+1], str(self.repo))
        self.assertEqual(argv[argv.index('--project-relative')+1], 'web')


class SettingsTests(Fixture):
    def setUp(self):
        super().setUp()
        self.disk = self.base/'image'
        self.disk.touch()
        self.allow = self.base/'allow'
        self.allow.write_text('allowed.example')
        self.mount = f'{self.base}/state:/home/fedora/.omnigent'
        self.runtime = ['--disk', str(self.disk), '--allow-file', str(self.allow)]
        self.ports = ['--mcp-port', '9000', '--mcp-port', '8000']
        args = sandbox.argument_parser().parse_args([
            *self.runtime, *self.ports, '--workspace', str(self.base), '--serve', str(self.cache),
            '--mount', self.mount, '--env', 'TOKEN=private'])
        snapshot = self.base/'snapshot'
        snapshot.write_text(self.allow.read_text())
        vm.record_settings(args, self.disk, snapshot, sandbox.launch_settings(args.mount, [], [], [])['mounts'])

    def test_ports_are_a_set_and_secrets_stay_out_of_metadata(self):
        vm.check_settings(self.cache, self.base, self.runtime+self.ports[2:]+self.ports, self.mount)
        self.assertNotIn('private', (self.cache/'settings.json').read_text())

    def test_invalid_timers_do_not_affect_vms_from_up(self):
        args = sandbox.argument_parser().parse_args([
            *self.runtime, '--workspace', str(self.base), '--serve', str(self.cache),
            '--owner-fd', '9', '--mount', self.mount])
        with patch.dict(os.environ, SANDBOX_OMNIGENT_GRACE='invalid'):
            with self.assertRaisesRegex(ValueError, 'GRACE'):
                vm.check_settings(self.cache, self.base, self.runtime+self.ports, self.mount)
            vm.record_settings(args, self.disk, self.allow, sandbox.launch_settings(args.mount, [], [], [])['mounts'])
            vm.check_settings(self.cache, self.base, self.runtime, self.mount)

    def test_no_host_mcp_cannot_join(self):
        with self.assertRaisesRegex(RuntimeError, r'MCP ports in use .*9000.*requested \[\]'):
            vm.check_settings(self.cache, self.base, self.runtime, self.mount)

    def test_new_allowlist_at_same_path_cannot_join(self):
        self.allow.write_text('different.example')
        with self.assertRaisesRegex(RuntimeError, 'allowlist contents'):
            vm.check_settings(self.cache, self.base, self.runtime+self.ports, self.mount)

    def test_different_credentials_cannot_join(self):
        with self.assertRaisesRegex(RuntimeError, 'mounts differ'):
            vm.check_settings(self.cache, self.base, self.runtime+self.ports, self.mount+'2')

    def test_cpu_and_image_changes_warn(self):
        self.disk.unlink()
        self.disk.write_text('replacement')
        with patch('sys.stderr') as stderr:
            vm.check_settings(self.cache, self.base, self.runtime+self.ports+['--cpus', '8'], self.mount)
            messages = ''.join(call.args[0] for call in stderr.write.call_args_list)
            self.assertIn('CPUs in use 4, requested 8', messages)
            self.assertIn('image in use', messages)
