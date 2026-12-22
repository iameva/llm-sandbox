# Omnigent for daily use

Follow-up to [workspace VMs](omnigent-workspace-vm.md). The launcher now implements this plan. See the [README](../README.md) and the [workspace reference](../qemu/OMNIGENT.md) for current behavior and the live acceptance test.

The guest uses the native background host from the existing session service.
This keeps shell-only workspaces available without installing another service.
The default grace period is five minutes and the unattended limit is two
hours. Live remote operation and login refresh still need host testing.

## A typical day

Open a terminal in `listo/web` and run `,omni codex`. Open another in
`listo/backend` and run `,omni claude`. Both use the same VM and appear
under one host called `listo` on the configured Omnigent server. Each starts
in the directory where you called it. From your phone, continue either
conversation or start a third one on that host in `/work/listo`.

Close the first terminal. The second session and remote host stay available.
Close the last terminal. You have five minutes to reopen the project without
a reboot. If an agent is still working, the proposed policy below gives it
longer. Once the VM shuts down, starting new sessions remotely requires
opening the project locally again. The computer must be awake and connected
for remote access.

## Commands

Install `,omni` as the Omnigent entry point. It calls the shared sandbox
runner. Use `,omni -- COMMAND` to skip the management shortcuts.

| Command | Proposed result |
| --- | --- |
| `,omni` | Run the default agent. |
| `,omni codex` or `,omni claude` | Start a new session in the current directory. |
| `,omni shell` | Open a shell that keeps this VM available. |
| `,omni status` | List all running projects, local terminals, remote connection, running tasks, uptime and shutdown countdown. |
| `,omni logs` | Show the current project's supervisor log and where to find proxy decisions. |
| `,omni doctor` | Check this project's mounts, configured server, login, host connection and available harnesses. Identify anything that could not be verified. |
| `,omni stop` | End the grace period and shut down this project's idle VM immediately. |
| `,omni restart` | Shut down this project's idle VM and launch a fresh session with current settings. |

Status and logs must work without a selected image. Inspection must never
boot a VM, create a workspace, renew a timer or count as a terminal. With no
running VM, doctor reports what it can check locally. Keep the existing
`--check` for a separate boot and explain when workspace state is locked.

Refuse stop and restart if terminals remain, work is active or activity is
unknown. Show what would be interrupted. Require an explicit `--force` to
override. Have the supervisor handle requests through a private host socket
and use its existing graceful shutdown path. Never kill a PID from a stale file.

## One workspace per Git worktree

In [workspace_vm.py](../qemu/workspace_vm.py), resolve the physical current
directory and use the enclosing Git working tree's top level as the root.
Use the nearest tree for nested repositories and submodules. Preserve the
relative path for SSH and for one-off commands. Use the same selection for
status, management, batch and verification. Outside Git, keep the existing
running-ancestor rule. Allow `SANDBOX_OMNIGENT_ROOT` to select a specific
ancestor, including the current directory, for an intentional separate VM.

Print the full writable root when starting from a subdirectory. This change
gives the agent access to the rest of the repository. An explicit root must
be a resolved directory containing the caller. Never add mounts outside it
automatically. Linked worktrees and submodules may refer to Git metadata
outside that mount. Detect this and explain when Git operations will be
unavailable inside the guest.

Keep existing root-based state keys. When an old subfolder has its own state,
show its path and the explicit root needed to reopen it. Never merge histories
or delete an old identity. Avoid starting overlapping VMs during migration
by reporting any conflicting running roots first. Resolve the root before
taking the startup lock so simultaneous launches from siblings share one boot.

## Keep the host reachable

Start by testing the existing Omnigent daemon with two terminals and a real
remote client. If closing the first terminal disconnects the host, or a
shell-only launch leaves the host unavailable, give the daemon a VM-wide
lifetime. Run a single foreground `omnigent host --no-open --non-interactive`
under guest systemd as fedora after mounts and networking are ready. Reuse
the session environment, Codex wrapper, working directory and analytics
setting. Verify that the installed CLI reuses that daemon before enabling
this by default. Avoid a second daemon competing for the same host identity.

Use the configured remote server over the existing outbound proxy. No inbound
web port is needed. Keep a local shell usable if the server is down or login
is required. Show the login command and retry after authentication. Distinguish
local-only operation, server-confirmed online, offline and unknown. A running
process alone cannot establish remote availability.

Use `omnigent host status --sessions --json` in the guest as the first candidate
for activity reporting. Check the installed version's output against actual
running, waiting for input, idle and disconnected sessions. Report only the
minimum fields needed by the supervisor. Exclude credentials, prompts and
transcripts. Treat missing, stale or unrecognized data as unknown.

## Shutdown policy

Proposed defaults for [sandbox.py](../qemu/sandbox.py) in workspace mode only.

| Condition | Action |
| --- | --- |
| At least one local launcher holds a client lock | Keep the VM running. |
| Last local launcher exits or dies | Start a five-minute timer. Keep accepting connections. |
| A local launcher returns | Cancel the timer and any unattended deadline. |
| An agent is working without a local terminal | Keep the VM running. Give it five minutes after work ends. |
| Only idle sessions or requests waiting for input remain | Use the normal grace period. |
| Activity cannot be verified | Show unknown and allow the same bounded extension as active work. |
| Two hours have passed since the last local terminal left | Shut down even if work is still running. Show the deadline in status. |

Five minutes and two hours are suggested values. The hard limit can interrupt
a long task. Make both configurable in seconds with
`SANDBOX_OMNIGENT_GRACE` and `SANDBOX_OMNIGENT_MAX_UNATTENDED`. Setting
grace to zero restores the current immediate shutdown. Leave
`SANDBOX_QEMU_IDLE_TIMEOUT` dedicated to network tunnels.

Use a monotonic clock. Release the exclusive client lock during the grace
period so a returning terminal can attach. At expiry, reacquire it without
blocking and recheck activity before committing to shutdown. Test the race
with a new remote launch too. If the daemon cannot stop accepting new work
while draining, document that last-second remote starts can be interrupted.
Keep the existing wait-and-retry behavior once shutdown has begun.

## Make permissions and settings predictable

Before extending VM lifetime, replace the generic argument comparison in
[workspace_vm.py](../qemu/workspace_vm.py) with a comparison of effective
settings. Record the actual loaded allowlist digest, normalized MCP port set,
mounts, image identity and resources at boot. Keep credentials out of this
record.

- Refuse a join if requested ports, allowlist contents or mounted credentials
  differ. Show the difference and how to restart. In particular,
  `--no-host-mcp` must never join a VM with forwarded ports.
- Warn and join for CPU, memory or image changes. Show what is running and
  what will apply after restart.
- Leave the current VM and its terminals alone when a join is refused.

Use the existing shared Omnigent folder as the source of personal defaults.
Seed new workspaces from selected settings only. Keep host identity, sessions
and logs per workspace. Replace automatic copying from the most recently
modified project with an explicit login source. Preserve existing logins.
Provide a one-time import from a chosen signed-in workspace if the shared
folder has no login. Test token refresh across two hosts before relying on
copied credentials. Keep safe file reads and atomic writes.

Continue mounting Claude, Codex and Pi by default. Offer OpenCode and
Antigravity individually after checking their login persistence and remote
launch behavior. Reuse the existing mount definitions in
[sandbox-run.sh](../sandbox-run.sh). A remote client can start only harnesses
already available in that VM.

## Delivery and verification

1. **Establish the baseline.** On a KVM host, open two terminals, connect
   from a phone, send a message to each session and create a third remotely.
   Verify its working directory and a disposable file change on the host.
   Close the original terminal and repeat. Capture the activity states needed
   for shutdown decisions. Test network loss and recovery.
2. **Make joining predictable.** Fix permission mismatches and root selection.
   Test both launch orders, simultaneous sibling launches, paths with spaces,
   separate worktrees, legacy state and a changed allowlist at the same path.
3. **Add controls and the grace period.** Ship status, logs and stop alongside
   the timer. Use a fake clock to test reconnect, killed launcher, remote work,
   idle sessions, stale reports, the hard limit and shutdown races. Verify
   that repeated status calls cannot keep a VM alive. Test restart and doctor.
4. **Finish remote integration.** Apply the daemon changes indicated by the
   baseline. Repeat the phone test through the grace period, including a new
   remote task after the last terminal closes. Verify the same host identity
   after a reboot and distinguish resumable history from a live process.
5. **Simplify setup.** Test a fresh login, existing state, expired tokens and
   optional harnesses. Put the command table and remote troubleshooting near
   the top of the README. Move implementation details to linked reference
   pages. Run both test suites and verify the installed launchers.

Keep other agents, image builds and single-VM mode unchanged. For rollback,
retain the previous launcher and runtime as a matched pair and preserve all
workspace state. Single-VM mode uses a different shared state directory.
