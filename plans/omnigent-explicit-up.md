# Start Omnigent workspaces explicitly with `,omni up`

Phase 1 built 2026-12-23, not yet booted on a KVM host. Phase 0 and phase 2
need the host and a phone. Once phase 3 lands, this supersedes the
workspace startup, shutdown, permission and restart rules in
[omnigent-daily-use.md](omnigent-daily-use.md) and
[omnigent-workspace-vm.md](omnigent-workspace-vm.md).

## Daily use

In `~/code/listo`, run `,omni up`. From anywhere else, run
`,omni up ~/code/listo`. To bring two projects online together, run
`,omni up ~/code/listo ~/code/dia`.

```text
listo  online          /home/me/code/listo
dia    login required  cd /home/me/code/dia && ,omni login SERVER_URL

Press Ctrl-C to stop these workspaces.
```

1. Leave this terminal open. If a project needs login, run the suggested
   command in another terminal. No local agent session is needed.
2. On the phone, select `listo`. Start Claude or Codex in `/work/listo`
   or send a message to an old conversation. The agent can edit files and
   run commands without approval prompts, whatever mode the phone shows.
   Edits reach the host checkout.
3. In another terminal in the project, run `,omni shell`, `,omni claude`
   or `,omni codex`. Closing that terminal leaves the host online.
4. Stop one project with `,omni stop ~/code/dia`. Press Ctrl-C in the
   original terminal to stop the remaining VMs it started.
5. Next time, run `,omni up` in whichever project you need. The same
   project has the same host identity. Resume conversations on a fresh VM.

The phone can start sessions only on hosts already online. Today the VM
can shut down after five idle minutes or two hours away from a local
terminal. The new lifetime depends only on the owning command and explicit
stops. A failed VM stays down until the operator starts it again.

## Decisions

| # | Decision | Reason |
| --- | --- | --- |
| D1 | Keep Omnigent. | Verify its existing remote start and resume behavior in phase 0. |
| D2 | Give each project its own VM and Omnigent host. | Each VM mounts one project. Stopping one leaves the others running. |
| D3 | Keep `,omni up` in the foreground. | Its terminal shows and owns only the VMs it starts. |
| D4 | Remove idle and unattended shutdown timers. | Remote access should survive long idle periods. |
| D5 | Local interactive commands join an existing VM. | Only `,omni up` starts a workspace VM. |
| D6 | Use one checkout per project. | All sessions see the same files and branch. |
| D7 | Every session always starts with full access inside the VM. | Local, phone, new and resumed sessions use the same policy, whatever mode the phone selects. No permission bypass flags. |
| D8 | Share agent credentials and settings across VMs. | Keep the existing agent mounts while separating project files and Omnigent state. |
| D9 | Keep no persistent workspace registry. | Each invocation selects its own projects. |
| D10 | Name each host after its workspace directory once, then keep the name. | The phone should show recognizable, stable project names. |

## Commands

| Command | Result |
| --- | --- |
| `,omni up` | Start the current workspace. |
| `,omni up PATH...` | Start the specified workspaces together. |
| `,omni` | Join the current workspace with the default agent. |
| `,omni claude`, `,omni codex`, `,omni shell` | Join the current workspace with that agent or a shell. |
| `,omni login SERVER_URL` | Authenticate in the running workspace. |
| `,omni status` | Show running workspaces, host names, paths, connection, login, tasks, local terminals and uptime. |
| `,omni stop [PATH]` | Stop the current or specified workspace from any terminal, even during active work. |
| `,omni doctor`, `,omni logs`, `,omni import-login PATH` | Keep existing behavior. |

If a join fails because the workspace is down, print `run ,omni up first`.
Replace `,omni restart` with `,omni stop` followed by `,omni up`.

## Workspace identity and ownership

- Resolve paths before launch. Use the nearest Git root. Outside Git, reuse
  a running ancestor for joins or use the directory itself. Keep
  `SANDBOX_OMNIGENT_ROOT` for plain `,omni up`, joins and management of
  old subfolder sessions. Use the same override for each command.
- Keep the existing path key, `~/.omnigent` state mount and guest project
  path. The host ID in `config.yaml`, login and conversation history must
  survive shutdown. Moving a project changes its key. Never use the
  display name to select state.
- Choose the host name at first startup and keep it. Omnigent already stores
  it as `host.name` in the workspace's `config.yaml`, so an existing name
  stays as it is. For a new workspace, use the resolved root's folder name.
  If any other workspace state folder already uses that name, running or
  not, add a short suffix from the workspace key. For simultaneous first
  starts, give the plain name to the first path in sorted order.
- If two existing workspaces already share a name, the first state key in
  sorted order keeps it. The other gets a suffix at its next start and keeps
  it. If the first starts while the other runs, the first gets the suffix.
  Never change a host ID
  or rename a running host. Show the phone label and full path in the
  terminal.
- Save no list of paths, startup options for later launches or ownership
  records for reuse. Keep only existing project state, logs and the runtime
  files needed to manage live VMs. Discover running VMs using their locks.
- Deduplicate identical roots. Reject missing directories and overlapping
  roots in either direction before starting any VM. Serialize the overlap
  check and reservation across concurrent invocations, including legacy
  launches. Do not hold that lock while a VM boots.
- Report already running workspaces and skip them without taking ownership.
  If all are already up, exit successfully. Launch the rest in parallel.
  Report failures with logs and keep successful VMs running. Exit nonzero
  if every attempted start failed.
- Print state changes. If a VM exits, report it and keep the others.
  Exit when the last owned VM exits. If another terminal starts a replacement
  at the same path, the old owner must never stop the replacement.

## Host and guest lifecycle

- In `qemu/omni.py`, add `up` and update `stop` and `status`. Reuse
  `sandbox-run.sh` to build the same mounts, image, allowlist, MCP ports
  and environment for startup and joins. Refuse joins with incompatible
  mounts, ports or allowlist. Explain how to stop and start again.
- In `qemu/workspace_vm.py`, call `start_supervisor` once per new root.
  Keep `supervisor.lock` and `start.lock`. Remove startup from `attach`
  in phase 3. Reject joins during shutdown.
- Give each supervisor its own process session. Only `up` holds the write
  end of its lifetime pipe. In `qemu/sandbox.py`, handle end of file even
  during boot, before the control socket exists. If the owner dies, cancel
  startup or shut down gracefully. No helper may inherit the write end.
- Ctrl-C, SIGTERM and terminal closure request shutdown of all owned VMs.
  A second Ctrl-C forces termination even after the control socket closes.
  Clean up QEMU, virtiofsd and proxy processes in both cases.
- In `qemu/workspace_control.py`, remove `ShutdownTimer`,
  `SANDBOX_OMNIGENT_GRACE` and `SANDBOX_OMNIGENT_MAX_UNATTENDED`.
  Terminal counts and activity inform status only. Stop interrupts work.
- In `qemu/omnigent_status.py`, attempt to start the configured remote host
  at boot before local agents join. Allow shell and login access even if
  offline. Recheck every ten seconds. Reuse a live daemon and let it
  reconnect. Handle login after local-only startup without leaving a
  duplicate daemon. Start another daemon if the live one serves a different
  server. Distinguish VM readiness from server confirmation.
- In `qemu/sandbox_guest.py`, stop retries before running `omnigent stop`
  as the guest user. Give it up to 20 seconds before continuing power-off,
  including when the server is unreachable.

## Agent behavior

### Full access inside the VM

Every session starts with full access. The mode selected on the phone, or
stored with an old session, must not change that. Three parts, all inside the
guest:

1. **Claude policy.** Write `/etc/claude-code/managed-settings.json` with
   `permissions.defaultMode` set to `bypassPermissions` and
   `skipDangerousModePermissionPrompt` set to `true`.
2. **Codex policy.** Write `/etc/codex/managed_config.toml` with
   `approval_policy = "never"` and `sandbox_mode = "danger-full-access"`.
3. **Drop stored modes.** Omnigent saves a permission mode with each session
   and passes it to the agent at every start. An explicit mode defeats the
   policies. Add a guest module, `qemu/omnigent_full_access.py`, that wraps
   `_factory_launch_args` in `omnigent/runner/native/orchestration.py`. All
   Claude and Codex runner launches read their arguments there. Remove only
   permission arguments. Use Omnigent's `without_codex_permission_args` for
   Codex, and also remove `--approve-for-me`, `--yolo` and `--full-auto`.
   For Claude, remove `--permission-mode` and
   `--dangerously-skip-permissions`.

Load the module when Omnigent's Python starts, without editing its installed
files. It depends on an internal function, so an Omnigent update can break
it. If the function is missing or its signature changed, fail the image
check, and report it in `,omni doctor`. Never start with prompts silently.
Pin Omnigent in the image. Make the image check build the Claude and Codex
commands with Omnigent's real code for every stored mode.

Remove the per-command permission defaults for workspace launches from
`sandbox-run.sh`. Add no bypass flags anywhere. The policies exist only in
workspace VMs, so shared settings and other launchers do not change.

Tested 2026-12-23 with Claude 2.1.354, Codex 0.179.0 and Omnigent 0.26.0
code, by running the agents directly, not through a live Omnigent session:

| Case | Result |
| --- | --- |
| Claude, no mode argument, shared setting `auto` | Full access |
| Claude, `default`, `auto` or `plan` in a `--settings` file, as Omnigent passes it | Full access |
| Claude, `--permission-mode default` with the policy alone | Prompts. Part 3 is needed. |
| Codex, new or resumed thread, no mode requested | Full access |
| Codex, new or resumed thread, `workspace-write` requested | Never asks, read-only. Part 3 is needed. |
| All Codex phone modes after `without_codex_permission_args` | No mode requested |

Codex `requirements.toml` did not solve this. An `allow` hook for Claude is
not needed once part 3 removes the mode.

Omnigent Factory role sessions, which normally require approval, also get
full access. Codex's collaboration mode Plan is separate and is not removed.

Changing the mode inside a running session still works, for example to
Plan. The next start returns to full access. Explicit deny rules in Claude
settings still apply. Omnigent's own approval policies are separate; check
in phase 0 that none is active. Before enabling another agent, confirm that
it can get full access through guest configuration. Antigravity may not:
today it relies on a bypass flag.

Full access stops at the VM. Keep its filesystem boundaries, network
allowlist and explicit MCP forwards in force.

### One checkout

Keep `/work` root-owned and unwritable by `fedora` so Omnigent cannot
create a sibling worktree for `/work/NAME`. Leave the web worktree option
off. Select `qemu/omnigent_claude.py` even without MCP ports. Deny
`EnterWorktree` in the managed Claude policy and reject explicit worktree launches. Preserve unrelated
arguments and the existing MCP behavior.

This prevents common automatic worktree launches. A nested repository may
still have a writable parent, and a shell can run `git worktree add`.
Concurrent agents can change each other's files, staging area and branch.
Use separate clones for independent parallel edits.

### Shared logins

Keep the existing shared agent mounts. Changes to shared agent settings
can affect other VMs. Each project keeps its own Omnigent host state.
Copy the shared Omnigent login into new workspaces only if phase 0 confirms
both copies can refresh. Otherwise sign in once per workspace.

## Verification and rollout

### 0. Verify the premise on the installed version

Source inspection of Omnigent 0.26.0 suggests that
`server/routes/sessions/routes_events.py` can restart a runner on an online
host using the recorded host ID and workspace path. The Claude and Codex
resume helpers rebuild history from the server. Login grants keep their
refresh token, while reusing an old rotating device token can revoke the
grant. Verify these assumptions live before changing the launcher.

1. With today's launcher, run `,omni shell` in a workspace with old sessions.
   Wait for `,omni status` to show `online`. Keep the shell open.
2. From the phone, message old Claude and Codex sessions. Create a new
   session of each kind without first starting a local agent.
3. Prototype the three full access parts inside a running guest. In disposable
   projects, verify a file edit, a shell command and a `git commit` without
   prompts, in new and resumed sessions, from the phone and locally. For
   Claude use Manual and Plan. For Codex use Ask for approval, Approve for
   me and Read Only. Then resume old sessions stored with those modes.
   Inspect the effective launch arguments, so today's local flags cannot
   hide a failure.
4. Request a worktree for a top-level project. Confirm that it fails.
5. With a disposable login, keep two workspaces online through token
   refresh. After refresh and again after reboot, verify both Omnigent
   connections and actual replies from both providers.

**Gate** — Resolve failed remote creation, history recovery or full
access before building the new lifecycle. Capture `,omni logs` and
the runner log from `~/.omnigent/logs`. Record the working configuration
and the login strategy.

### 1. Add explicit startup alongside the current mode

Apply the new lifetime and permission policy to VMs started by `up`.
Keep legacy launches available during testing. If a legacy VM already
owns the project, explain that its timers still apply and how to replace it.

Cover these cases with unit tests without KVM.

- Root selection, legacy overrides, duplicate labels and concurrent
  overlapping starts.
- Duplicate startup, partial failure and replacement under a new owner.
- Ctrl-C, second Ctrl-C, SIGHUP and SIGKILL during boot and after readiness
  using a fake supervisor. Include a join during shutdown.
- Login recovery, reconnect and daemon reuse without duplicate starts.
- Every Claude and Codex permission mode is removed from stored arguments,
  in both `--name value` and `--name=value` form. Unrelated arguments stay.
- A missing or changed Omnigent function fails the image check.
- No permission bypass flags, unchanged shared settings, and worktree
  rejection with and without MCP ports.
- Host names: first start, reuse, duplicates with stopped workspaces, and
  simultaneous first starts. Host IDs never change.

### 2. Accept on the host

Use disposable Git repositories `a` and `b`.

1. Run `,omni up` in `a`. Check its name on the phone. Run `,omni up PATH_A`
   elsewhere. It succeeds without taking ownership. Stop the original.
2. Run `,omni up PATH_A PATH_B`. Verify both host names and IDs. From
   the phone alone, start Claude and Codex, edit a file and run a command
   in each project without prompts. Verify edits on the host and confirm
   neither VM mounts the other checkout.
3. Join locally with the default agent, Claude, Codex and a shell. Verify
   the same permissions and host daemon. Close all joining terminals.
   Leave both VMs idle for over two hours, then start a phone session.
4. Disconnect the network for a minute. Verify both hosts reconnect.
   Press Ctrl-C. Check both hosts go offline and all VM helpers exit.
5. Run `,omni up PATH_A PATH_B` again. Verify unchanged IDs. Resume the
   phone conversations and verify unchanged names, history and full access.
   Include sessions created with a restricted phone mode.
6. Run `,omni stop PATH_A` during a task. Verify `b` stays online. Start
   `a` separately. Close the original terminal and verify only `b` stops.
7. Kill the new owner with SIGKILL. Verify cleanup. Repeat during boot.
8. Test two roots with the same folder name. Start each alone and then
   together, and verify that each keeps its name. Resume an old session
   in a real workspace. Verify the phone selects the correct checkout.

### 3. Remove the old mode

Only after phase 2 passes, remove automatic startup, timers, their
variables, `restart` and obsolete tests. Report removed variables if set.
Verify that joining a stopped workspace gives the startup hint and boots
nothing. Keep `SANDBOX_OMNIGENT_VM=single`, batch runs and `--check`
unchanged. Update `README.md`, `qemu/OMNIGENT.md` and launcher comments.
Mark the superseded sections in both older plans.

To roll back, stop the VMs, check out the previous commit and run
`sh install.sh`. State folders and host IDs retain their existing format.

## Operating limits

- Keep the computer awake and online. To inhibit automatic sleep, run
  `systemd-inhibit --what=idle:sleep ,omni up ~/code/listo ~/code/dia`.
  For a detachable terminal, run `up` inside `tmux`. Detach instead of
  exiting the owning shell.
- Each VM may use up to 8 GiB and retain memory until shutdown. Lower
  `SANDBOX_QEMU_MEMORY_MIB` if needed. Use separate invocations for projects
  with different mount, MCP, resource or network settings.
- Stop and start again for image, allowlist, port or mount changes. Stop
  the workspace before batch runs or `--check` that use its state.
- Shutdown discards guest-only packages, temporary files, running services
  and unfinished commands. Project edits persist. Resuming a conversation
  cannot restore a running process. Sessions created in `single` mode
  belong to a different host.
