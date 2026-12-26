"""Check the interactive launch boundary without starting a VM."""
import json
import os
import shutil
from pathlib import Path
import subprocess
import tempfile
import unittest
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qemu.sandbox import (USER_DATA, qemu_command, launch_settings, project_workdir, reserve_cid,
                          valid_hostname, VHOST_VSOCK_SET_GUEST_CID)
from qemu.sandbox_guest import write_session, SSHD_CONFIG, SSH_SOCKET_UNIT, SSH_SERVICE_UNIT
from qemu.proxy_process import Processes
from qemu.guest_verify import (sqlite_wal_works, agent_versions, shared_sqlite_checks, recorded_agents,
                                recorded_tools, tool_versions, AGENTS, TOOLS)


class SandboxTests(unittest.TestCase):
    def test_only_omnigent_gets_a_wrapper_and_each_codex_home_has_its_own_sqlite_directory(self):
        from qemu.sandbox_guest import omnigent_environment
        with tempfile.TemporaryDirectory(prefix='codex test ') as directory:
            root = Path(directory)
            wrapper = root/'omnigent-codex'
            mounts = [{'target': '/home/fedora/.config/codex'}]
            self.assertEqual(omnigent_environment(mounts, root, wrapper), {})
            self.assertFalse(wrapper.exists())
            mounts.append({'target': '/home/fedora/.omnigent'})
            omnigent_environment(mounts, wrapper=wrapper)
            self.assertIn('CODEX_SQLITE_HOME="/home/fedora/.omnigent/codex-sqlite/', wrapper.read_text())
            env = omnigent_environment(mounts, root, wrapper)
            self.assertEqual(env['OMNIGENT_CODEX_PATH'], str(wrapper))
            self.assertCountEqual(env['OMNIGENT_RUNNER_ENV_PASSTHROUGH'].split(','), [
                'PLAYWRIGHT_BROWSERS_PATH', 'ZDOTDIR',
                'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY',
                'http_proxy', 'https_proxy', 'no_proxy',
                'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC', 'OMNIGENT_ANALYTICS',
            ])
            codex = root/'codex'
            codex.write_text('''#!/bin/sh
printf '%s\\n' "$CODEX_SQLITE_HOME" "$@"
''')
            codex.chmod(0o755)

            def launch(session):
                result = subprocess.run([wrapper, 'app-server', 'two words', ''],
                                        env={'PATH': f"{root}:{os.environ['PATH']}", 'CODEX_HOME': str(root/session)},
                                        capture_output=True, text=True, check=True)
                path, *args = result.stdout.splitlines()
                self.assertEqual(args, ['-c', f'sqlite_home="{path}"', 'app-server', 'two words', ''])
                self.assertTrue(Path(path).is_dir())
                self.assertEqual(Path(path).parent, root)
                return path

            first = launch('one')
            self.assertNotEqual(first, launch('two'))
            (Path(first)/'state.sqlite').write_text('saved state')
            wrapper.unlink()
            omnigent_environment(mounts, root, wrapper)
            self.assertEqual(first, launch('one'))
            self.assertEqual((Path(first)/'state.sqlite').read_text(), 'saved state')

    @unittest.skipUnless(shutil.which('codex'), 'needs the Codex CLI')
    def test_real_omnigent_codex_startup_with_linked_memories(self):
        from qemu.guest_verify import omnigent_codex_starts
        from qemu.sandbox_guest import omnigent_environment
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = omnigent_environment([{'target': '/home/fedora/.omnigent'}], root, root/'wrapper')
            env.update(CODEX_HOME=directory, PATH=os.environ['PATH'])
            self.assertTrue(omnigent_codex_starts(env))
            self.assertEqual(len(list(root.glob('omnigent-*/memories_1.sqlite'))), 1)

    def test_state_is_bind_mounted_at_its_real_path_with_user_owned_parents(self):
        from types import SimpleNamespace
        from qemu.sandbox_guest import bind_state
        user = SimpleNamespace(pw_uid=1000, pw_gid=1000)
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            (home/'.claude').mkdir()
            (home/'.claude'/'baked').write_text('image')
            (home/'.omnigent').symlink_to('/mnt/old')
            with patch('qemu.sandbox_guest.subprocess.run') as run, patch('qemu.sandbox_guest.os.chown') as chown:
                bind_state('/mnt/state0', home/'.claude', user)
                bind_state('/mnt/state1', home/'.omnigent', user)
                bind_state('/mnt/state2', home/'.config'/'zsh', user)
            self.assertEqual([c.args[0] for c in run.call_args_list], [
                ['mount', '--bind', '/mnt/state0', str(home/'.claude')],
                ['mount', '--bind', '/mnt/state1', str(home/'.omnigent')],
                ['mount', '--bind', '/mnt/state2', str(home/'.config'/'zsh')]])
            self.assertEqual((home/'.claude.image-state'/'baked').read_text(), 'image')
            for path in ('.claude', '.omnigent', '.config', '.config/zsh'):
                self.assertTrue((home/path).is_dir() and not (home/path).is_symlink(), path)
            self.assertEqual(sorted(Path(c.args[0]).relative_to(home).as_posix() for c in chown.call_args_list),
                             ['.claude', '.config', '.config/zsh', '.omnigent'])
            with self.assertRaisesRegex(RuntimeError, 'state backup already exists'), \
                 patch('qemu.sandbox_guest.subprocess.run'), patch('qemu.sandbox_guest.os.chown'):
                (home/'.claude').rmdir()
                (home/'.claude').mkdir()
                bind_state('/mnt/state0', home/'.claude', user)

    def test_workspace_vm_gets_a_vsock_device_and_one_shot_vms_do_not(self):
        argv = qemu_command('qemu', 'disk', '/run/seed.iso', 'fs.sock', 3128, vsock=(9, 1234))
        self.assertIn('vhost-vsock-pci,guest-cid=1234,vhostfd=9', argv)
        self.assertFalse(any('vsock' in item for item in qemu_command('qemu', 'disk', '/run/seed.iso', 'fs.sock', 3128)))

    def test_cid_reservation_skips_cids_in_use(self):
        import errno, struct
        tried = []
        def ioctl(fd, request, value):
            self.assertEqual(request, VHOST_VSOCK_SET_GUEST_CID)
            tried.append(struct.unpack('Q', value)[0])
            if len(tried) < 3:
                raise OSError(errno.EADDRINUSE, 'in use')
        with patch('qemu.sandbox.os.open', return_value=99), patch('qemu.sandbox.os.close') as close, \
             patch('qemu.sandbox.fcntl.ioctl', side_effect=ioctl):
            self.assertEqual(reserve_cid(2**31), (99, 5))
            close.assert_not_called()
        # The first CID wraps into the valid range; 0 to 2 are reserved.
        self.assertEqual(tried, [3, 4, 5])
        with patch('qemu.sandbox.os.open', return_value=99), patch('qemu.sandbox.os.close') as close, \
             patch('qemu.sandbox.fcntl.ioctl', side_effect=OSError(errno.EADDRINUSE, 'in use')):
            with self.assertRaises(RuntimeError):
                reserve_cid(10, attempts=4)
            close.assert_called_once_with(99)

    def test_egress_probe_is_the_first_plain_allowlisted_name(self):
        from qemu.sandbox import egress_probe
        self.assertEqual(egress_probe('# comment\n\n1.2.3.4\n.Crates.io  # both\napi.anthropic.com\n'), 'crates.io')
        self.assertEqual(egress_probe('api.anthropic.com # x\n'), 'api.anthropic.com')
        self.assertIsNone(egress_probe('# only comments\n10.0.0.1\n'))

    def test_hostnames(self):
        for name in ('listo', 'my-app', 'a', 'x'*63):
            self.assertEqual(valid_hostname(name), name)
        for name in ('', '-a', 'a-', 'A', 'a_b', 'x'*64, 'a.b'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                valid_hostname(name)

    def test_session_record_is_private_and_sshd_forces_the_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/'session.json'
            write_session({'PATH': '/bin'}, Path('/work/listo'), target)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(target.read_text()), {'environment': {'PATH': '/bin'}, 'workdir': '/work/listo'})
        config = SSHD_CONFIG.format(ssh_dir='/etc/ssh/x', user='fedora', enter='/e')
        for line in ('ForceCommand /usr/bin/python3 /e', 'AllowUsers fedora', 'PasswordAuthentication no',
                     'AuthenticationMethods publickey', 'AllowTcpForwarding no', 'PermitRootLogin no'):
            self.assertIn(line+'\n', config)
        self.assertIn('ListenStream=vsock::22\nAccept=yes\n', SSH_SOCKET_UNIT)
        self.assertIn('ExecStart=-/usr/sbin/sshd -i -f /etc/ssh/x/sshd_config\n', SSH_SERVICE_UNIT.format(ssh_dir='/etc/ssh/x'))

    def test_project_workdir_is_one_folder_beneath_work(self):
        self.assertEqual(project_workdir('listo'), '/work/listo')
        self.assertEqual(project_workdir('my app'), '/work/my app')
        for name in ('', '.', '..', 'a/b', '/', 'a\nb', 'x' * 256):
            with self.subTest(name=name), self.assertRaises(ValueError):
                project_workdir(name)

    def test_sqlite_probe_checks_shared_filesystem_and_reports_mapping_failure(self):
        mounts = [{'target': '/home/fedora/.omp'}, {'target': '/home/fedora/.omnigent'},
                  {'target': '/home/fedora/.pi'}]
        with patch('qemu.guest_verify.sqlite_wal_works', return_value=True) as probe:
            self.assertEqual(shared_sqlite_checks(mounts),
                             {'omp_sqlite_wal': True, 'omnigent_sqlite_wal': True})
            self.assertEqual([call.args for call in probe.call_args_list],
                             [(Path('/home/fedora/.omp'),), (Path('/home/fedora/.omnigent'),)])
        with patch('qemu.guest_verify.sqlite_wal_works', side_effect=OSError('SHMMAP')):
            self.assertEqual(shared_sqlite_checks(mounts[:1]), {'omp_sqlite_wal': False})
        self.assertEqual(shared_sqlite_checks([]), {})

    def test_agent_version_timeout_or_empty_output_fails_but_checks_remaining_agents(self):
        environment = {'HOME': '/private-guest-home'}
        responses = [subprocess.CompletedProcess([], 0, 'claude 1\n'),
                     subprocess.TimeoutExpired('codex', 60),
                     subprocess.CompletedProcess([], 0, ''),
                     FileNotFoundError('omp missing'),
                     subprocess.CompletedProcess([], 0, 'opencode 1\n'),
                     subprocess.CompletedProcess([], 0, 'agy 1\n')]
        with patch('qemu.guest_verify.subprocess.run', side_effect=responses) as run:
            checks, versions = agent_versions(environment)
        self.assertEqual(checks, {'claude_version': True, 'codex_version': False,
                                 'pi_version': False, 'omp_version': False, 'opencode_version': True,
                                 'agy_version': True})
        self.assertEqual(versions['opencode'], 'opencode 1')
        self.assertEqual(run.call_count, 6)
        for call in run.call_args_list:
            self.assertIs(call.kwargs['env'], environment)
            self.assertEqual(call.kwargs['timeout'], 60)
            self.assertEqual(call.kwargs['stdin'], subprocess.DEVNULL)

    def test_image_record_selects_agents_to_check(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory)/'sandbox-agents.json'
            self.assertEqual(recorded_agents(record), AGENTS)
            # Earlier images record their own agents, including the retired gemini.
            record.write_text('{"claude": "1", "codex": "1", "pi": "1", "omp": "1", "opencode": "1", "gemini": "1"}')
            self.assertEqual(recorded_agents(record), ('claude', 'codex', 'pi', 'omp', 'opencode', 'gemini'))
            for broken in ('[]', '{}', 'not json'):
                record.write_text(broken)
                self.assertEqual(recorded_agents(record), AGENTS)

    def test_image_record_selects_tools_to_check(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory)/'sandbox-tools.json'
            self.assertEqual(recorded_tools(record), tuple(TOOLS))
            # Images built before tmux and omnigent record neither.
            record.write_text('{"bash": "1", "zsh": "1"}')
            self.assertEqual(recorded_tools(record), ('bash', 'zsh'))
            for broken in ('[]', '{}', 'not json'):
                record.write_text(broken)
                self.assertEqual(recorded_tools(record), tuple(TOOLS))
        def fake_run(command, **kwargs):
            return subprocess.CompletedProcess(command, 0, f'{command[0]} 1.0\n', '')
        with patch('qemu.guest_verify.subprocess.run', side_effect=fake_run):
            checks, versions = tool_versions({}, ('bash', 'retired'))
        self.assertEqual(versions, {'bash': 'bash 1.0'})
        self.assertTrue(checks['tool:bash'])
        # A recorded tool the host no longer knows fails instead of crashing.
        self.assertFalse(checks['tool:retired'])
        self.assertNotIn('tool:tmux', checks)

    def test_tool_probes_record_first_line_and_fail_missing_tools(self):
        environment = {'PATH': '/guest/bin'}
        def fake_run(command, **kwargs):
            if command[0] == 'cargo':
                raise FileNotFoundError('cargo')
            if command[0] == 'rustup' and command[1] == 'component':
                return subprocess.CompletedProcess(command, 0, 'rust-src\nrustc-x86_64\n', '')
            if command[0] == 'fc-list':
                return subprocess.CompletedProcess(command, 0, 'DejaVu Sans,DejaVu Sans Condensed\n', '')
            # Some tools print their version only on stderr.
            return subprocess.CompletedProcess(command, 0, '', f'\n{command[0]} 1.0\nmore\n')
        with patch('qemu.guest_verify.subprocess.run', side_effect=fake_run):
            checks, versions = tool_versions(environment)
        self.assertFalse(checks['tool:cargo'])
        self.assertNotIn('cargo', versions)
        self.assertEqual(versions['zsh'], 'zsh 1.0')
        self.assertEqual(set(versions), set(TOOLS) - {'cargo'})
        self.assertTrue(checks['rust_src'])
        # Missing Noto symbol fonts, and no fontconfig rule outside a guest.
        self.assertFalse(checks['symbol_fonts'])

    def test_sqlite_probe_supports_wal_and_preserves_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            existing = Path(directory)/'state_5.sqlite'
            existing.write_bytes(b'existing state must not be opened or changed')
            self.assertTrue(sqlite_wal_works(directory))
            self.assertEqual(existing.read_bytes(), b'existing state must not be opened or changed')
            self.assertEqual(list(Path(directory).iterdir()), [existing])

    def test_restricted_proxy_forward_uses_explicit_disk(self):
        command = qemu_command('/usr/bin/qemu', Path('/disk.qcow2'),
                               Path('/seed.iso'), Path('/run/fs.sock'), 42123)
        network = command[command.index('-netdev')+1]
        self.assertIn('restrict=on,ipv6=off', network)
        self.assertEqual(network.count('guestfwd='), 1)
        self.assertIn('10.0.2.100:3128-cmd:', network)
        self.assertNotIn('hostfwd=', network)
        self.assertNotIn('-snapshot', command)
        self.assertEqual(command[command.index('-monitor')+1], 'none')
        self.assertNotIn('-enable-kvm', command)  # KVM is selected by machine.
        self.assertIn('q35,accel=kvm', command)
        self.assertEqual(command[command.index('-cpu')+1], 'host')

    def test_guest_boot_script_is_valid_shell(self):
        subprocess.run(['sh', '-n'], input=USER_DATA, text=True, check=True)

    def test_state_validation_rejects_root_and_traversal(self):
        for target in ('/home/fedora', '/etc', '/home/fedora/../../etc'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                launch_settings(['/tmp/state:'+target], [], [], ['codex'])

    def test_launch_settings_keep_literal_arguments_and_do_not_create_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory)/'not-created'
            config = launch_settings([str(state)+':/home/fedora/.config/codex'], [],
                                     ['TEST_VALUE=two words'], ['codex', '$(literal)', ''])
            self.assertEqual(config['command'], ['codex', '$(literal)', ''])
            self.assertEqual(config['environment'], {'TEST_VALUE': 'two words'})
            self.assertFalse(state.exists())

    def test_selected_allowlist_is_copied_and_not_replaced_by_fixture(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            allow = base/'selected.txt'
            allow.write_text('selected.example\n')
            processes = Processes(base, allow_file=allow)
            self.assertEqual(processes.allow.read_text(), 'selected.example\n')
            allow.write_text('changed.example\n')
            self.assertEqual(processes.allow.read_text(), 'selected.example\n')


if __name__ == '__main__':
    unittest.main()
