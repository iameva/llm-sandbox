"""Exercise launchers with a temporary home and a stub QEMU runtime."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[1]


class RunnerFixture(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sandbox tests ")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.capture = self.home / "argv.json"
        stub = self.home / "stub"
        stub.mkdir()
        # The launcher runs every helper through python3. Only the VM
        # runtime is replaced; backend selection and images.py stay real.
        python = stub / "python3"
        python.write_text(
            "#!/bin/sh\n"
            'case "$1" in\n'
            "*/qemu/sandbox.py|*/qemu/workspace_vm.py)\n"
            f"    exec {sys.executable} -c 'import json, os, sys; "
            'open(os.environ["CAPTURE"], "w").write(json.dumps(sys.argv[1:])); '
            "sys.exit(int(os.environ.get(\"RUNNER_EXIT\", \"0\")))' \"$@\" ;;\n"
            "esac\n"
            f'exec {sys.executable} "$@"\n'
        )
        python.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("SANDBOX_")}
        self.env.update(HOME=str(self.home), PATH=f"{stub}:{os.environ['PATH']}",
                        CAPTURE=str(self.capture), OPENAI_API_KEY="", DEEPSEEK_API_KEY="",
                        SANDBOX_QEMU_DISK="/images/agents.qcow2")
        subprocess.run(["sh", "install.sh"], cwd=REPO, env=self.env,
                       check=True, capture_output=True)
        # Baseline launcher tests exercise native behavior without configured defaults.
        (self.home / ".config/llm-sandbox/backends.json").write_text("{}")
        (self.home / ".config/deepseek.api").write_text("test-key")
        self.zsh_mount = f"{self.home}/.config/llm-sandbox/zsh:/home/fedora/.config/zsh"

    def launch(self, agent, *args, **env):
        return subprocess.run(["bash", str(REPO / "sandbox-run.sh"), agent, *args],
                              cwd=REPO, env={**self.env, **env},
                              capture_output=True, text=True)

    def argv(self):
        return json.loads(self.capture.read_text())

    def values(self, option):
        argv = self.argv()
        return [argv[i + 1] for i, item in enumerate(argv) if item == option]

    def agent_mounts(self):
        """Mounts other than the zsh settings every VM gets."""
        return [m for m in self.values("--mount") if m != self.zsh_mount]

    def command(self):
        argv = self.argv()
        return argv[argv.index("--command") + 1:]


class RunnerTests(RunnerFixture):
    def test_agents_select_commands_and_preserve_argument_order(self):
        commands = {
            "claude": ["claude", "--dangerously-skip-permissions"],
            "codex": ["codex", "--dangerously-bypass-approvals-and-sandbox"],
            "deepseek-claude": ["claude", "--dangerously-skip-permissions", "--model", "deepseek-v4-pro"],
            "opencode": ["opencode"], "pi": ["pi"], "omp": ["omp"],
            "agy": ["agy", "--dangerously-skip-permissions"], "llm": ["zsh"],
            "omnigent": ["omnigent"],
        }
        for agent, command in commands.items():
            with self.subTest(agent=agent):
                result = self.launch(agent, "--example", "two words", "$(literal)", "")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.command(), [*command, "--example", "two words", "$(literal)", ""])
                argv = self.argv()
                if agent == "omnigent":
                    self.assertTrue(argv[0].endswith("/qemu/workspace_vm.py"))
                    self.assertEqual(argv[argv.index("--cwd") + 1], str(REPO))
                    self.assertNotIn("--workspace", argv)
                else:
                    self.assertTrue(argv[0].endswith("/qemu/sandbox.py"))
                    self.assertEqual(argv[argv.index("--workspace") + 1], str(REPO))
                for mount in self.agent_mounts():
                    source, target = mount.split(":", 1)
                    self.assertTrue(source.startswith(str(self.home / ".config/llm-sandbox/")))
                    self.assertTrue(target.startswith("/home/fedora/"))

    def test_every_agent_mounts_the_zsh_settings_first(self):
        for agent, env in (("claude", {}), ("codex", {}), ("llm", {}), ("omnigent", {}),
                           ("omnigent", {"SANDBOX_OMNIGENT_VM": "single"})):
            with self.subTest(agent=agent, env=env):
                self.assertEqual(self.launch(agent, **env).returncode, 0)
                self.assertEqual(self.values("--mount")[0], self.zsh_mount)

    def test_installed_entry_point(self):
        result = subprocess.run([str(self.home / ".local/bin/,codex-sandbox.sh"), "--resume"],
                                env=self.env, cwd=REPO, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.command(), ["codex", "--dangerously-bypass-approvals-and-sandbox", "--resume"])
        self.assertTrue(self.argv()[0].startswith(str(self.home / ".config/llm-sandbox/qemu/")))

    def test_removed_isolation_modes_fail_before_launch(self):
        for mode in ("container", "gvisor", "vm"):
            with self.subTest(mode=mode):
                result = self.launch("codex", SANDBOX_ISOLATION=mode)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("no longer supported", result.stderr)
                self.assertFalse(self.capture.exists())
        self.assertEqual(self.launch("codex", SANDBOX_ISOLATION="qemu").returncode, 0)

    def test_runtime_failure_propagates(self):
        self.assertEqual(self.launch("codex", RUNNER_EXIT="42").returncode, 42)

    def test_dry_run_does_not_create_state(self):
        result = self.launch("claude", SANDBOX_DRY_RUN="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sandbox.py", result.stdout)
        self.assertFalse(self.capture.exists())
        self.assertFalse((self.home / ".config/llm-sandbox/claude").exists())

    def test_claude_migration_preserves_existing_config(self):
        root = self.home / ".config/llm-sandbox"
        (root / ".claude.json").write_text('{"legacy": true}')
        self.assertEqual(self.launch("claude").returncode, 0)
        config = root / "claude/.claude.json"
        self.assertEqual(config.read_text(), '{"legacy": true}')
        self.assertEqual((root / ".claude.json").read_text(), '{"legacy": true}')
        config.write_text('{"current": true}')
        self.assertEqual(self.launch("claude").returncode, 0)
        self.assertEqual(config.read_text(), '{"current": true}')
        self.assertIn("CLAUDE_CONFIG_DIR=/home/fedora/.claude", self.values("--env"))

    def test_shell_keeps_agent_mount(self):
        self.assertEqual(self.launch("codex", "--shell", "-c", "echo hello").returncode, 0)
        self.assertEqual(self.command(), ["zsh", "-c", "echo hello"])
        self.assertIn(f"{self.home}/.config/llm-sandbox/codex:/home/fedora/.config/codex",
                      self.agent_mounts())

    def test_check_verifies_the_agent_configuration(self):
        self.assertEqual(self.launch("codex", "--check", "ignored").returncode, 0)
        self.assertIn("--verify", self.argv())
        self.assertEqual(self.command(), ["true"])
        self.assertIn(f"{self.home}/.config/llm-sandbox/codex:/home/fedora/.config/codex",
                      self.agent_mounts())

    def test_llm_shell_mounts_only_requested_state(self):
        self.assertEqual(self.launch("llm").returncode, 0)
        self.assertEqual(self.agent_mounts(), [])
        self.assertEqual(self.launch("llm", SANDBOX_LLM_AGENTS="claude,codex").returncode, 0)
        targets = [mount.split(":", 1)[1] for mount in self.agent_mounts()]
        self.assertEqual(targets, ["/home/fedora/.claude", "/home/fedora/.config/codex", "/home/fedora/.orca"])
        self.assertNotEqual(self.launch("llm", SANDBOX_LLM_AGENTS="aider").returncode, 0)

    def test_llm_shell_mounts_omnigent_state_beside_the_agents_it_drives(self):
        self.assertEqual(self.launch("llm", SANDBOX_LLM_AGENTS="claude,omnigent").returncode, 0)
        self.assertEqual(self.agent_mounts()[-1],
                         f"{self.home}/.config/llm-sandbox/omnigent:/home/fedora/.omnigent")
        self.assertEqual(self.command(), ["zsh"])
        self.assertIn("OMNIGENT_ANALYTICS=0", self.values("--env"))

    def test_omnigent_joins_its_workspace_vm_with_the_agents_it_drives(self):
        root = f"{self.home}/.config/llm-sandbox"
        self.assertEqual(self.launch("omnigent").returncode, 0)
        argv = self.argv()
        self.assertEqual(argv[1], "attach")
        self.assertEqual(self.values("--state-root"), [f"{root}/omnigent-workspaces"])
        self.assertEqual(self.values("--shared-state"), [f"{root}/omnigent"])
        self.assertEqual(self.values("--state-target"), ["/home/fedora/.omnigent"])
        # The workspace VM mounts the workspace's own omnigent state instead.
        self.assertEqual(self.agent_mounts(), [
            f"{root}/claude:/home/fedora/.claude",
            f"{root}/codex:/home/fedora/.config/codex",
            f"{root}/orca:/home/fedora/.orca",
            f"{root}/pi:/home/fedora/.pi",
        ])
        # Options for workspace_vm.py come before "--", runtime options after.
        self.assertLess(argv.index("--state-target"), argv.index("--"))
        self.assertLess(argv.index("--"), argv.index("--disk"))
        # A bare omnigent would start its host and return.
        self.assertEqual(self.command(), ["omnigent", "run"])
        self.assertIn("OMNIGENT_ANALYTICS=0", self.values("--env"))
        self.assertEqual(self.launch("omnigent", "claude").returncode, 0)
        self.assertEqual(self.command(), ["omnigent", "claude"])
        self.assertIn("--permission-default=--dangerously-skip-permissions", self.argv())
        self.assertEqual(self.launch("omnigent", "--shell").returncode, 0)
        self.assertEqual(self.command(), ["zsh"])
        for args in (["--backend", "deepseek"], ["--model", "x"]):
            with self.subTest(args=args):
                self.capture.unlink(missing_ok=True)
                result = self.launch("omnigent", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("omnigent takes no --backend or --model", result.stderr)
                self.assertFalse(self.capture.exists())

    def test_single_vm_omnigent_passes_permissions_after_the_harness(self):
        result = self.launch("omnigent", "--debug", "claude", "-p", "two words",
                             SANDBOX_OMNIGENT_VM="single")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.command(), ["omnigent", "--debug", "claude",
                                          "--dangerously-skip-permissions", "-p", "two words"])

    def test_omnigent_preserves_explicit_permissions(self):
        for args in (("claude", "--permission-mode", "plan"),
                     ("claude", "--dangerously-skip-permissions"),
                     ("codex", "--sandbox=read-only"),
                     ("codex", "-c", 'approval_policy="on-request"'),
                     ("codex", "--dangerously-bypass-approvals-and-sandbox")):
            with self.subTest(args=args):
                result = self.launch("omnigent", *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.command(), ["omnigent", *args])

    def test_omnigent_leaves_shared_codex_memories_alone(self):
        codex = self.home / ".config/llm-sandbox/codex"
        codex.mkdir(parents=True, exist_ok=True)
        database = codex / "memories_1.sqlite"
        database.write_bytes(b"existing memories")
        result = self.launch("omnigent", "codex")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.command(), ["omnigent", "codex"])
        self.assertIn("--permission-default=--dangerously-bypass-approvals-and-sandbox", self.argv())
        self.assertNotIn("memories_1.sqlite", result.stderr)
        self.assertEqual(database.read_bytes(), b"existing memories")

    def test_omnigent_check_and_batch_boot_their_own_vm_on_workspace_state(self):
        for args, env in ((["--check"], {}), ([], {"SANDBOX_BATCH": "1"})):
            with self.subTest(args=args, env=env):
                self.assertEqual(self.launch("omnigent", *args, **env).returncode, 0)
                self.assertEqual(self.argv()[1], "once")
                self.assertNotIn("/home/fedora/.omnigent", [m.split(":", 1)[1] for m in self.agent_mounts()])

    def test_single_omnigent_vm_keeps_the_shared_state(self):
        root = f"{self.home}/.config/llm-sandbox"
        self.assertEqual(self.launch("omnigent", SANDBOX_OMNIGENT_VM="single").returncode, 0)
        self.assertTrue(self.argv()[0].endswith("/qemu/sandbox.py"))
        self.assertEqual(self.agent_mounts()[-1], f"{root}/omnigent:/home/fedora/.omnigent")
        # Sessions record the folder they start in; name it after the project.
        self.assertEqual(self.values("--project-name"), [REPO.name])
        self.assertLess(self.argv().index("--project-name"), self.argv().index("--command"))
        self.capture.unlink()
        result = self.launch("omnigent", SANDBOX_OMNIGENT_VM="shared")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SANDBOX_OMNIGENT_VM must be workspace or single", result.stderr)
        self.assertFalse(self.capture.exists())

    def test_other_agents_keep_one_vm_per_launch(self):
        for agent in ("claude", "codex", "llm"):
            with self.subTest(agent=agent):
                self.assertEqual(self.launch(agent, SANDBOX_OMNIGENT_VM="bogus").returncode, 0)
                self.assertTrue(self.argv()[0].endswith("/qemu/sandbox.py"))
                self.assertEqual(self.values("--project-name"), [])

    def test_agy_mounts_its_home_and_takes_no_backend_or_model(self):
        state = f"{self.home}/.config/llm-sandbox/agy:/home/fedora/.gemini"
        self.assertEqual(self.launch("agy", "--continue").returncode, 0)
        self.assertEqual(self.agent_mounts(), [state])
        self.assertEqual(self.command(), ["agy", "--dangerously-skip-permissions", "--continue"])
        self.assertIn("AGY_CLI_DISABLE_AUTO_UPDATE=true", self.values("--env"))
        self.assertIn("SSH_CONNECTION=10.0.2.2 0 10.0.2.15 22", self.values("--env"))
        self.assertEqual(self.launch("llm", SANDBOX_LLM_AGENTS="agy").returncode, 0)
        self.assertEqual(self.agent_mounts(), [state])
        for args, env in ((["--backend", "deepseek"], {}), (["--model", "x"], {}), ([], {"SANDBOX_MODEL": "x"})):
            with self.subTest(args=args, env=env):
                self.capture.unlink(missing_ok=True)
                result = self.launch("agy", *args, **env)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("agy takes no --backend or --model", result.stderr)
                self.assertFalse(self.capture.exists())

    def test_unknown_and_removed_agents_are_errors(self):
        for agent in ("missing", "aider", "gemini"):
            with self.subTest(agent=agent):
                self.assertNotEqual(self.launch(agent).returncode, 0)
                self.assertFalse(self.capture.exists())


if __name__ == "__main__":
    unittest.main()
