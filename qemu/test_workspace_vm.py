"""Workspace VM: names, root search, locks, seeding, SSH and the guest entry."""
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from qemu import workspace_vm
from qemu.workspace_vm import (slug, workspace_key, find_root, strip_host_block, newest_login,
                               prepare_state, acquire_vm, ssh_argv, write_json, open_lock, start_supervisor)
from qemu.sandbox_enter import parse_request, session_environment


class Fixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='workspace vm ')
        self.addCleanup(directory.cleanup)
        self.base = Path(directory.name).resolve()
        self.cache = self.base/'cache'
        self.cache.mkdir(mode=0o700)
        self.held = []
        self.addCleanup(lambda: [os.close(fd) for fd in self.held])

    def run_folder(self, root):
        run = self.cache/workspace_key(root)
        run.mkdir(mode=0o700, exist_ok=True)
        return run

    def fake_supervisor(self, root):
        """Hold supervisor.lock for root, as a running supervisor and its QEMU do."""
        run = self.run_folder(root)
        write_json(run/'launch.json', {'root': str(root), 'runtime_args': []})
        fd = open_lock(run/'supervisor.lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.held.append(fd)
        return fd

    def starter(self):
        calls = []
        def start(run, root):
            calls.append(root)
            self.fake_supervisor(root)
        return calls, start


class NameTests(unittest.TestCase):
    def test_slug_is_a_hostname(self):
        self.assertEqual(slug('listo'), 'listo')
        self.assertEqual(slug('My App!'), 'my-app')
        self.assertEqual(slug('---'), 'project')
        self.assertEqual(slug('ü'), 'project')
        long = slug('a'*39 + '-' + 'b'*300)
        self.assertEqual(long, 'a'*39)
        self.assertLessEqual(len(slug('x'*300)), 40)

    def test_same_folder_name_in_two_places_gets_two_keys(self):
        first, second = workspace_key(Path('/p/app')), workspace_key(Path('/q/app'))
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith('app-') and second.startswith('app-'))
        self.assertEqual(workspace_key(Path('/p/app')), first)


class RootTests(Fixture):
    def test_root_most_running_vm_wins(self):
        project = self.base/'p'/'listo'
        web = project/'web'
        web.mkdir(parents=True)
        self.assertEqual(find_root(web, self.cache), web)
        self.fake_supervisor(project)
        self.assertEqual(find_root(web, self.cache), project)
        self.fake_supervisor(self.base/'p')
        self.assertEqual(find_root(web, self.cache), self.base/'p')

    def test_sibling_child_stopped_and_mismatched_vms_are_ignored(self):
        project = self.base/'listo'
        (project/'web').mkdir(parents=True)
        (project/'api').mkdir()
        self.fake_supervisor(project/'api')
        self.fake_supervisor(project/'web'/'src')
        self.assertEqual(find_root(project/'web', self.cache), project/'web')
        # A run folder with a launch record but no supervisor is stopped.
        write_json(self.run_folder(project)/'launch.json', {'root': str(project)})
        self.assertEqual(find_root(project/'web', self.cache), project/'web')
        # A running VM whose recorded root differs (a hash collision) is not ours.
        fd = self.fake_supervisor(project)
        write_json(self.run_folder(project)/'launch.json', {'root': '/elsewhere'})
        self.assertEqual(find_root(project/'web', self.cache), project/'web')
        os.close(fd)
        self.held.remove(fd)


class LockTests(Fixture):
    def setUp(self):
        super().setUp()
        self.root = self.base/'listo'
        self.root.mkdir()
        self.messages = []
        self.said = {}
        def record(*args, **kwargs):
            text = ' '.join(map(str, args))
            self.messages.append(text)
            for key, event in self.said.items():
                if key in text:
                    event.set()
        patcher = patch.object(workspace_vm, 'print', record, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def clients_free(self):
        fd = open_lock(self.run_folder(self.root)/'clients.lock')
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def test_first_client_starts_one_supervisor_and_the_next_joins_it(self):
        calls, start = self.starter()
        root, run, first = acquire_vm(self.root, self.cache, start)
        self.assertEqual((root, calls), (self.root, [self.root]))
        root, run, second = acquire_vm(self.root, self.cache, start)
        self.assertEqual(calls, [self.root])
        # The supervisor's exclusive lock succeeds only when both have left.
        self.assertFalse(self.clients_free())
        os.close(first)
        self.assertFalse(self.clients_free())
        os.close(second)
        self.assertTrue(self.clients_free())

    def test_two_first_clients_at_once_start_exactly_one_supervisor(self):
        calls, start = self.starter()
        results = []
        threads = [threading.Thread(target=lambda: results.append(acquire_vm(self.root, self.cache, start)))
                   for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(results), 2)
        self.assertEqual(calls, [self.root])
        for _, _, fd in results:
            os.close(fd)

    def test_client_waits_for_a_vm_that_powers_off_then_starts_a_new_one(self):
        calls, start = self.starter()
        supervisor = self.fake_supervisor(self.root)
        # Powering off: the supervisor holds clients.lock exclusively.
        stopping = open_lock(self.run_folder(self.root)/'clients.lock')
        fcntl.flock(stopping, fcntl.LOCK_EX | fcntl.LOCK_NB)
        waiting = self.said['powering off'] = threading.Event()
        results = []
        thread = threading.Thread(target=lambda: results.append(acquire_vm(self.root, self.cache, start)))
        thread.start()
        self.assertTrue(waiting.wait(10))
        self.assertEqual(calls, [])
        os.close(stopping)
        os.close(supervisor)
        self.held.remove(supervisor)
        thread.join(10)
        self.assertEqual(calls, [self.root])
        os.close(results[0][2])

    def test_subfolder_client_whose_parent_vm_stopped_after_the_search_starts_its_own(self):
        calls, start = self.starter()
        web = self.root/'web'
        web.mkdir()
        write_json(self.run_folder(self.root)/'launch.json', {'root': str(self.root)})
        with patch.object(workspace_vm, 'find_root', side_effect=[self.root, web]):
            root, run, fd = acquire_vm(web, self.cache, start)
        self.assertEqual((root, calls), (web, [web]))
        os.close(fd)

    def test_subfolder_client_joins_the_running_parent(self):
        calls, start = self.starter()
        (self.root/'web').mkdir()
        self.fake_supervisor(self.root)
        root, run, fd = acquire_vm(self.root/'web', self.cache, start)
        self.assertEqual((root, calls), (self.root, []))
        os.close(fd)

    def test_running_vm_recorded_for_another_root_is_never_joined(self):
        calls, start = self.starter()
        self.fake_supervisor(self.root)
        write_json(self.run_folder(self.root)/'launch.json', {'root': '/elsewhere'})
        with self.assertRaisesRegex(RuntimeError, 'belongs to a VM for /elsewhere'):
            acquire_vm(self.root, self.cache, start)
        self.assertEqual(calls, [])
        # The failed attempt left no client counted.
        fd = open_lock(self.run_folder(self.root)/'clients.lock')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.close(fd)

    def test_killed_client_no_longer_counts(self):
        calls, start = self.starter()
        _, run, fd = acquire_vm(self.root, self.cache, start)
        os.close(fd)
        holder = subprocess.Popen(
            [sys.executable, '-c',
             'import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR); '
             'fcntl.flock(fd, fcntl.LOCK_SH); print("locked", flush=True); sys.stdin.read()',
             str(run/'clients.lock')], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.assertEqual(holder.stdout.readline().strip(), 'locked')
        self.assertFalse(self.clients_free())
        holder.kill()
        holder.wait()
        holder.stdin.close()
        holder.stdout.close()
        self.assertTrue(self.clients_free())


class SeedTests(Fixture):
    CONFIG = 'host:\n  host_id: d053e45dc25c43c1818093fbace860db\n  name: sandbox\nserver: https://omni.example\n'

    def test_host_block_goes_and_everything_else_stays(self):
        self.assertEqual(strip_host_block(self.CONFIG), 'server: https://omni.example\n')
        text = 'a: 1\nhost:\n  name: x\n  list:\n  - y\nhosted: 2\nz:\n  host: kept\n'
        self.assertEqual(strip_host_block(text), 'a: 1\nhosted: 2\nz:\n  host: kept\n')
        self.assertEqual(strip_host_block('host: {name: x}\nserver: s\n'), 'server: s\n')
        self.assertEqual(strip_host_block('server: s\n'), 'server: s\n')

    def folder(self, name, tokens=None, config=None, modified=None):
        path = self.base/name
        path.mkdir(parents=True)
        if tokens is not None:
            (path/'auth_tokens.json').write_text(tokens)
            if modified is not None:
                os.utime(path/'auth_tokens.json', (modified, modified))
        if config is not None:
            (path/'config.yaml').write_text(config)
        return path

    def test_newest_login_wins(self):
        old = self.folder('old', '{"old": 1}', modified=1000)
        new = self.folder('new', '{"new": 1}', modified=2000)
        none = self.folder('none')
        self.assertEqual(newest_login([old, none, new]), new)
        self.assertIsNone(newest_login([none, self.base/'missing']))

    def test_new_workspace_gets_the_newest_login_without_a_host(self):
        shared = self.folder('shared', '{"shared": 1}', self.CONFIG, modified=1000)
        states = self.base/'states'
        newer = self.folder('states/other-12345678', '{"newer": 1}', 'server: https://newer.example\n',
                            modified=2000)
        root = self.base/'listo'
        state = prepare_state(root, states, shared)
        self.assertEqual(state, states/workspace_key(root))
        self.assertEqual((state/'auth_tokens.json').read_text(), '{"newer": 1}')
        self.assertEqual((state/'auth_tokens.json').stat().st_mode & 0o777, 0o600)
        self.assertEqual((state/'config.yaml').read_text(), 'server: https://newer.example\n')
        self.assertEqual(state.stat().st_mode & 0o777, 0o700)
        # An existing folder keeps its own login and identity.
        (state/'config.yaml').write_text('host:\n  name: listo\n')
        (newer/'auth_tokens.json').write_text('{"newest": 1}')
        prepare_state(root, states, shared)
        self.assertEqual((state/'auth_tokens.json').read_text(), '{"newer": 1}')
        self.assertEqual((state/'config.yaml').read_text(), 'host:\n  name: listo\n')

    def test_part_seeded_folder_seeds_again_and_no_login_leaves_it_empty(self):
        states = self.base/'states'
        root = self.base/'listo'
        state = prepare_state(root, states, self.base/'missing')
        self.assertEqual(list(state.iterdir()), [])
        (state/'auth_tokens.json').write_text('{"partial": 1}')
        shared = self.folder('shared', '{"shared": 1}', self.CONFIG)
        prepare_state(root, states, shared)
        self.assertEqual((state/'auth_tokens.json').read_text(), '{"shared": 1}')
        self.assertEqual((state/'config.yaml').read_text(), 'server: https://omni.example\n')

    def test_planted_links_are_neither_read_nor_followed(self):
        secret = self.base/'host-secret'
        secret.write_text('host secret')
        states = self.base/'states'
        root = self.base/'listo'
        # Another workspace's guest planted links to a host file.
        other = states/'other-12345678'
        other.mkdir(parents=True)
        (other/'auth_tokens.json').symlink_to(secret)
        shared = self.folder('shared', '{"shared": 1}', None, modified=1000)
        (shared/'config.yaml').symlink_to(secret)
        # The other folder's linked tokens do not count; the shared folder's
        # linked config makes it no source at all, so nothing is copied.
        state = prepare_state(root, states, shared)
        self.assertEqual(sorted(p.name for p in state.iterdir()), [])
        (shared/'config.yaml').unlink()
        # This folder's own guest planted links where the seed writes.
        root2 = self.base/'app'
        state2 = states/workspace_key(root2)
        state2.mkdir(mode=0o700)
        (state2/'auth_tokens.json').symlink_to(secret)
        for name in ('.auth_tokens.json.partial', '.config.yaml.partial'):
            (state2/name).symlink_to(secret)
        prepare_state(root2, states, shared)
        self.assertEqual(secret.read_text(), 'host secret')
        self.assertFalse((state2/'auth_tokens.json').is_symlink())
        self.assertEqual((state2/'auth_tokens.json').read_text(), '{"shared": 1}')

    def test_folder_in_use_is_not_seeded(self):
        states = self.base/'states'
        root = self.base/'listo'
        state = prepare_state(root, states, self.base/'missing')
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        self.held.append(fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        shared = self.folder('shared', '{"shared": 1}', self.CONFIG)
        prepare_state(root, states, shared)
        self.assertEqual(list(state.iterdir()), [])


class SupervisorStartTests(Fixture):
    FAKE = """import os, sys
argv = sys.argv[1:]
fd = int(argv[argv.index('--status-fd')+1])
print('argv', argv)
mode = os.environ['FAKE_MODE']
if mode == 'ready':
    os.write(fd, b'ready\\n')
elif mode == 'error':
    os.write(fd, b'error: no free vsock CID\\n')
sys.exit(0 if mode == 'ready' else 2)
"""

    def start(self, mode):
        fake = self.base/'sandbox.py'
        fake.write_text(self.FAKE)
        run = self.run_folder(self.base/'listo')
        with patch.dict(os.environ, {'FAKE_MODE': mode}):
            start_supervisor(run, self.base/'My App', ['--disk', 'd'], '/s:/home/fedora/.omnigent', fake)
        return run

    def test_ready_line_returns_and_records_the_launch(self):
        run = self.start('ready')
        self.assertEqual(json.loads((run/'launch.json').read_text()),
                         {'root': str(self.base/'My App'), 'runtime_args': ['--disk', 'd']})
        log = (run/'supervisor.log').read_text()
        for part in ("'--serve'", "'--hostname', 'my-app'", "'--project-name', 'My App'",
                     "'--mount', '/s:/home/fedora/.omnigent'", "'--disk', 'd'"):
            self.assertIn(part, log)

    def test_error_line_or_silent_exit_raises_with_the_log(self):
        with self.assertRaisesRegex(RuntimeError, 'no free vsock CID(.|\n)*supervisor.log'):
            self.start('error')
        with self.assertRaisesRegex(RuntimeError, 'exited before the VM was ready(.|\n)*argv'):
            self.start('silent')


class OnceTests(Fixture):
    def test_once_runs_sandbox_on_workspace_state_with_its_hostname(self):
        root = self.base/'My App'
        root.mkdir()
        with patch.object(workspace_vm.os, 'execv', side_effect=SystemExit(0)) as execv, \
             patch.object(workspace_vm, 'print', create=True):
            with self.assertRaises(SystemExit):
                workspace_vm.main(['once', '--cwd', str(root), '--state-root', str(self.base/'states'),
                                   '--shared-state', str(self.base/'none'), '--state-target', '/home/fedora/.omnigent',
                                   '--sandbox', '/x/sandbox.py', '--', '--disk', 'd', '--verify',
                                   '--command', 'true'])
        argv = execv.call_args.args[1]
        self.assertEqual(argv[1:4], ['/x/sandbox.py', '--disk', 'd'])
        state = self.base/'states'/workspace_key(root)
        self.assertTrue(state.is_dir())
        for pair in (['--workspace', str(root)], ['--hostname', 'my-app'], ['--project-name', 'My App'],
                     ['--mount', f'{state}:/home/fedora/.omnigent']):
            index = argv.index(pair[0])
            self.assertEqual(argv[index:index+2], pair)
        self.assertEqual(argv[-2:], ['--command', 'true'])

    def test_missing_command_is_an_error(self):
        with self.assertRaises(SystemExit), patch('sys.stderr'):
            workspace_vm.main(['attach', '--state-root', 's', '--shared-state', 'x', '--state-target', 't',
                               '--', '--disk', 'd'])


class SshTests(unittest.TestCase):
    def test_session_request_and_options(self):
        run = Path('/cache/run 1')
        argv = ssh_argv(run, 1234, Path('web/src'), ['omnigent', 'run', "it's"], tty=True, ssh='/usr/bin/ssh')
        self.assertEqual(argv[:3], ['/usr/bin/ssh', '-F', '/dev/null'])
        options = [argv[i+1] for i, item in enumerate(argv) if item == '-o']
        for option in ('IdentitiesOnly=yes', 'StrictHostKeyChecking=yes', 'BatchMode=yes',
                       'ProxyUseFdpass=yes', 'ForwardAgent=no', 'HostKeyAlias=llm-sandbox',
                       'UserKnownHostsFile="/cache/run 1/ssh/known_hosts"'):
            self.assertIn(option, options)
        proxy = next(o for o in options if o.startswith('ProxyCommand='))
        self.assertEqual(shlex.split(proxy.removeprefix('ProxyCommand='))[-2:], ['ssh-proxy', '1234'])
        self.assertIn('-tt', argv)
        self.assertEqual(parse_request(argv[-1]), (Path('web/src'), ['omnigent', 'run', "it's"]))
        self.assertIn('-T', ssh_argv(run, 1, Path('.'), ['true'], tty=False))

    def test_percent_in_paths_survives_ssh_expansion(self):
        with patch.object(workspace_vm.sys, 'executable', '/opt/py%d/python3'):
            argv = ssh_argv(Path('/c'), 7, Path('.'), ['zsh'], tty=False)
        proxy = next(item for item in argv if item.startswith('ProxyCommand='))
        self.assertIn('/opt/py%%d/python3', proxy)


class EnterTests(unittest.TestCase):
    def test_folder_must_stay_below_the_working_folder(self):
        self.assertEqual(parse_request(". zsh"), (Path('.'), ['zsh']))
        self.assertEqual(parse_request("'my web/src'"), (Path('my web/src'), []))
        for line in ('/etc zsh', '.. zsh', 'a/../b zsh', '', '   '):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_request(line)

    def test_only_terminal_and_locale_come_from_the_client(self):
        saved = {'PATH': '/guest/bin', 'TERM': 'xterm-256color', 'HTTPS_PROXY': 'http://10.0.2.100:3128'}
        client = {'PATH': '/evil', 'TERM': 'tmux-256color', 'LANG': 'en_GB.UTF-8', 'LC_TIME': 'C',
                  'HTTPS_PROXY': '', 'SSH_CONNECTION': 'x'}
        self.assertEqual(session_environment(saved, client, known_terminal=lambda name: True), {
            'PATH': '/guest/bin', 'TERM': 'tmux-256color', 'HTTPS_PROXY': 'http://10.0.2.100:3128',
            'LANG': 'en_GB.UTF-8', 'LC_TIME': 'C', 'PS1': '[qemu sandbox] %~ %(!.#.$) '})

    def test_unknown_client_terminal_keeps_the_session_terminal(self):
        saved = {'TERM': 'xterm-256color'}
        known = {'tmux-256color'}.__contains__
        self.assertEqual(session_environment(saved, {'TERM': 'xterm-ghostty'}, known_terminal=known)['TERM'],
                         'xterm-256color')
        self.assertEqual(session_environment(saved, {'TERM': 'tmux-256color'}, known_terminal=known)['TERM'],
                         'tmux-256color')

    def test_terminfo_lookup(self):
        from qemu.sandbox_enter import has_terminfo
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory)/'x').mkdir()
            (Path(directory)/'x'/'xterm-256color').write_text('')
            (Path(directory)/'78').mkdir()
            (Path(directory)/'78'/'xterm-kitty').write_text('')
            for name, found in (('xterm-256color', True), ('xterm-kitty', True), ('xterm-ghostty', False),
                                ('', False), ('../x/xterm-256color', False), ('.hidden', False)):
                self.assertEqual(has_terminfo(name, [directory]), found, name)

    def test_zshrc_is_seeded_once_and_never_replaced(self):
        from qemu.sandbox_guest import seed_zshrc, ZSHRC
        with tempfile.TemporaryDirectory() as home:
            seed_zshrc(home)
            self.assertEqual((Path(home)/'.zshrc').read_text(), ZSHRC)
            (Path(home)/'.zshrc').write_text('mine')
            seed_zshrc(home)
            self.assertEqual((Path(home)/'.zshrc').read_text(), 'mine')

    @unittest.skipUnless(shutil.which('zsh'), 'needs zsh')
    def test_new_and_existing_zshrc_keep_history_and_completion_cache_in_guest(self):
        from qemu.sandbox_guest import zsh_directory, ZSHRC
        with tempfile.TemporaryDirectory() as folder:
            settings = Path(folder)/'settings'
            settings.mkdir()
            home = Path(folder)/'guest'
            home.mkdir()
            local = zsh_directory(home, settings)
            for history in ('$HOME', '${ZDOTDIR:-$HOME}'):
                (settings/'.zshrc').write_text(ZSHRC.replace('$HOME/.zsh_history', history+'/.zsh_history'))
                result = subprocess.run(['zsh', '-dic', 'print -r -- "$HISTFILE"'],
                                        env={'HOME': str(home), 'ZDOTDIR': local, 'PATH': os.environ['PATH']},
                                        capture_output=True, text=True, check=True, timeout=10)
                self.assertTrue(Path(result.stdout.strip()).is_relative_to(home))
                self.assertEqual(list(settings.iterdir()), [settings/'.zshrc'])

    def test_prompt_follows_the_shell(self):
        from qemu import sandbox_enter, sandbox_guest
        self.assertEqual(session_environment({}, {}, ['/usr/bin/bash'])['PS1'], '[qemu sandbox] \\w \\$ ')
        self.assertEqual(session_environment({}, {}, ['omnigent', 'run'])['PS1'], '[qemu sandbox] %~ %(!.#.$) ')
        # The guest console and SSH sessions show the same prompts.
        self.assertEqual((sandbox_enter.ZSH_PROMPT, sandbox_enter.BASH_PROMPT),
                         (sandbox_guest.ZSH_PROMPT, sandbox_guest.BASH_PROMPT))
        self.assertEqual(sandbox_guest.prompt_for(['bash', '-i'], {'A': '1'}),
                         {'A': '1', 'PS1': sandbox_guest.BASH_PROMPT})
        self.assertEqual(sandbox_guest.prompt_for(['zsh'], {})['PS1'], sandbox_guest.ZSH_PROMPT)


if __name__ == '__main__':
    unittest.main()
