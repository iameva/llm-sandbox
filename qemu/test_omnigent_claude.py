"""Claude gets the selected proxy alongside Omnigent's own MCP bridge."""
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from qemu import omnigent_claude
from qemu.omnigent_claude import forwarded_servers, launch_args


class ClaudeProxyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.project = self.home/'app'
        self.project.mkdir()
        config = self.home/'.config/codex/config.toml'
        config.parent.mkdir(parents=True)
        config.write_text('[mcp_servers.local-server]\nurl="http://127.0.0.1:8000/mcp"\n')
        self.bridge = ['--mcp-config', '{"mcpServers":{"omnigent":{"command":"bridge"}}}',
                       '--settings', '/path with spaces', '-p', 'hello']

    def test_proxy_and_bridge_coexist_without_changing_user_config(self):
        args = launch_args(self.bridge, self.home, self.project, [8000])
        self.assertEqual(args[2:], self.bridge)
        self.assertEqual(json.loads(args[1]), {'mcpServers': {
            'local-server': {'type': 'http', 'url': 'http://127.0.0.1:8000/mcp'}}})
        self.assertFalse((self.home/'.claude').exists())

    def test_no_forward_or_strict_probe_keeps_original_arguments(self):
        for args, ports in [(self.bridge, []), (self.bridge, [8765]),
                            (['--strict-mcp-config', *self.bridge], [8000]),
                            (['--version'], [8000]), (['--mcp-config', 'custom.json'], [8000])]:
            self.assertEqual(launch_args(args, self.home, self.project, ports), args)

    def test_native_config_wins(self):
        for path in [self.home/'.claude/.claude.json', self.project/'.mcp.json']:
            path.parent.mkdir(exist_ok=True)
            path.write_text('{"mcpServers":{"local-server":{"command":"existing"}}}')
            self.assertEqual(launch_args(self.bridge, self.home, self.project, [8000]), self.bridge)
            path.unlink()

    def test_only_forwarded_loopback_urls_without_extra_settings(self):
        url = 'http://localhost:8000/mcp'
        config = {'ok': {'url': url}, 'secret': {'url': url, 'http_headers': {'key': 'secret'}},
                  'remote': {'url': 'https://remote.example:8000/mcp'}, 'token': {'url': url+'?key=secret'},
                  'disabled': {'url': url, 'enabled': False}, 'command': {'command': 'other'},
                  'other': {'url': 'http://127.0.0.1:8080/mcp'}}
        self.assertEqual(forwarded_servers(config, [8000]),
                         {'ok': {'type': 'http', 'url': 'http://127.0.0.1:8000/mcp'}})

    def run_main(self, args, session):
        seed = self.home/'session.json'
        seed.write_text(json.dumps(session))
        with (patch.object(omnigent_claude, 'Path', side_effect=lambda p: seed if 'seed' in str(p) else Path(p)) as path,
              patch.object(sys, 'argv', ['omnigent-claude', *args]), patch.object(sys, 'stderr', io.StringIO()),
              patch.object(omnigent_claude.os, 'execvp') as execute):
            path.home.return_value, path.cwd.return_value = self.home, self.project
            result = omnigent_claude.main()
        return result, execute.call_args.args[1][1:] if execute.called else None

    def test_explicit_vm_rejects_worktrees_and_leaves_the_mode_to_the_policy(self):
        explicit = {'explicit': True}
        for option in (['--worktree'], ['--worktree=x'], ['-w'], ['-w', 'x'], ['-wx'], ['-pw']):
            self.assertEqual(self.run_main(option, explicit), (2, None))
            self.assertEqual(self.run_main(option, {})[1], option)
        for args, kept in [(['--permission-mode', 'plan', '-p', 'hi'], ['-p', 'hi']),
                           (['--permission-mode=auto', '--', '-w', '--permission-mode', 'x'],
                            ['--', '-w', '--permission-mode', 'x']),
                           (['--append-system-prompt', 'use --worktree', '--version'],
                            ['--append-system-prompt', 'use --worktree', '--version'])]:
            self.assertEqual(self.run_main(args, explicit)[1], kept)
            self.assertEqual(self.run_main(args, {})[1], args)

    def test_explicit_vm_keeps_forwarded_servers(self):
        args = self.run_main(['--permission-mode', 'plan', *self.bridge], {'explicit': True, 'mcp_ports': [8000]})[1]
        self.assertEqual(args[2:], self.bridge)
        self.assertIn('local-server', args[1])
