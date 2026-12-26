# Omnigent workspace reference

See the [daily commands](../README.md#omnigent) for setup and remote use.
`,omni` uses the shared sandbox runner. Use `,omni -- doctor` to run the
native Omnigent command when its name overlaps with a shortcut. With no
arguments, `,omni` runs `omnigent run`.
For a model override use the native options after `run`. The wrapper
doesn't accept a backend or model for Omnigent. Analytics are disabled.

## Choosing a workspace

The nearest ancestor with a Git directory or `.git` file determines the
workspace. Linked worktrees and submodules have separate state. Git metadata
outside the mounted folder is inaccessible, so some Git commands may fail.
The launcher prints the writable root when it differs from the current folder.
Projects are mounted at `/workspace` and also visible at `/work/NAME`.
Terminals share processes, packages, temporary files and project edits.

The resolved root path determines the key under
`~/.config/llm-sandbox/omnigent-workspaces/NAME-HASH`. The guest sees this
folder at `~/.omnigent`. Each workspace gets its own host identity. Two
folders named `app` can appear under the same name with distinct IDs. Moving
a repository changes its key. Old state is left in place. For old subfolder
histories use the override printed at launch.

Omnigent's Codex session databases are stored in `codex-sqlite` inside this
state folder so a replacement VM can reopen them. You can resume an existing
conversation from Omnigent when the workspace host comes back online. Running
commands and terminal processes end when the VM exits.

A new workspace copies the shared login file and selected personal settings
from `~/.config/llm-sandbox/omnigent`. The settings are server, default
agent, model and default harness. Provider secrets in YAML, host identity
and conversation databases stay separate. A copied login can expire. Sign
in again in the affected workspace if needed. To refresh the shared source,
run `SANDBOX_OMNIGENT_VM=single ,omni login SERVER_URL`.
Shared changes don't rewrite existing workspace configurations.

## Workspaces started with `,omni up`

The command owns its VMs through a pipe that only it can hold open. When it
ends for any reason, each supervisor shuts its VM down. In a normal shutdown
the guest first runs `omnigent stop`, for at most 20 seconds. A second Ctrl-C
skips that.

The host name is chosen at first start and stored as `host.name` in the
workspace's `config.yaml`. A workspace whose folder name is already taken by
another state folder gets a short, unused suffix. Names and host IDs then stay.

Full access has three parts, all inside the guest: a managed Claude policy,
a managed Codex policy, and `omnigent_full_access.py`, which removes the
permission mode that Omnigent stores with each session. The last part
replaces an internal Omnigent function. If an Omnigent release changes it,
the image check fails, `,omni doctor` shows `Full access  failed` and no
agent session starts. Do not run `omnigent upgrade` inside the VM.

The image therefore pins Omnigent. To update it, raise `OMNIGENT_VERSION` in
`qemu/provision_agents.py` and rebuild the image. The image check stores each
permission mode in a fake session, builds the Claude and Codex commands with
Omnigent's own code and fails if a mode remains. Then start one Claude and one
Codex session from the phone: no check covers a live server.

You can still change the mode inside a running session. Its next start has
full access again. Explicit deny rules in Claude settings still apply.

## Controls

The two timers apply only to VMs started without `,omni up`.

| Variable | Default | Effect |
| --- | --- | --- |
| `SANDBOX_OMNIGENT_ROOT` | Automatic | Set an explicit root equal to or above the current folder. |
| `SANDBOX_OMNIGENT_GRACE` | 300 | Idle seconds after the last local terminal or the end of work. Zero shuts down immediately on local exit, including during remote work. |
| `SANDBOX_OMNIGENT_MAX_UNATTENDED` | 7200 | Maximum seconds since the last local terminal left, including grace. Minimum 1. |
| `SANDBOX_OMNIGENT_EXTRAS` | Empty | Add `opencode`, `agy` or both separated by a comma to the shared Claude, Codex and Pi logins. |
| `SANDBOX_OMNIGENT_VM` | workspace | Use `single` for one private VM per launch on the shared login folder, one at a time. |

Both timers accept up to 604800 seconds. They are separate from the proxy
idle timeout. Use the same extras and host MCP ports for every terminal.
Changing mounts, MCP ports or allowlist contents requires a restart. Changing
resources, timers or image produces a warning and keeps the current settings
until restart. Restart uses the current environment. Supply any required
ports through `SANDBOX_MCP_PORTS`.

The management commands apply only to workspace VMs. Batch and `--check`
use the same root and state in a separate boot. Stop the workspace first,
including during grace. `SANDBOX_LLM_AGENTS=omnigent ,llm-sandbox.sh` uses
the shared folder instead.

## Claude and MCP

In workspace mode, `,omni claude` loads the forwarded loopback servers from
`~/.config/llm-sandbox/codex/config.toml` on the host alongside Omnigent's
own MCP bridge. For example, the following entry needs port 8000 forwarded.

```toml
[mcp_servers.local-server]
url = "http://127.0.0.1:8000/mcp"
```

Only HTTP entries containing a single URL with an explicit forwarded port,
a loopback hostname (`127.0.0.1` or `localhost`) and a simple path qualify.
Commands, extra settings, headers and query parameters are excluded.
Existing Claude definitions with the same name take precedence. The wrapper
leaves strict and managed launches alone and never writes Claude settings.

Check `,omni doctor` for the VM's MCP ports. If you changed the launcher,
close your terminals, stop the idle VM and start a fresh session. Check
`/mcp` for both `omnigent` and `local-server`. If the latter is listed but
disconnected, verify the proxy is running on the host at the configured URL.

## Remote diagnostics

The guest checks `omnigent host status --all --json` roughly every five
seconds. VMs without `,omni up` add `--sessions`, which their timers need. It
sends one request per old session, so many sessions can exceed its 12-second
limit; the connection then shows as unknown. VMs from `,omni up` skip it and
report no task count. It can start the native host in the background when
a remote server is configured and no daemon is running. Initial startup
allows ten seconds for an interactive launcher to start it first. Failed
starts retry after a minute. The monitor runs under the guest session service,
independent of SSH terminals. It uses the same environment and login state.

An online host has a live process and server confirmation. Harnesses listed
by doctor have the expected mount and executable. Check actual authentication
by launching each one. Unknown activity, including stale reports, keeps the
VM up until the unattended limit or a fresh reading. Only work visible to
the CLI can count. A detached subagent or a launch between samples may be
missed. Keep a local shell open for uninterrupted long jobs.

Supervisor logs, control sockets and SSH keys live under
`$XDG_CACHE_HOME/llm-sandbox/omnigent-vm/NAME-HASH`, normally under `~/.cache`.
Status, logs and doctor don't start VMs or extend their lifetime.
`SANDBOX_QEMU_KEEP_ARTIFACTS=1` retains the proxy log after shutdown.

## Live acceptance check

Use a disposable Git repo with two subdirectories. Launch from both, check
the working directories and verify a single host with two sessions. From
a phone, send a message to each, then create a third session on the same
host and check that a small file edit reaches the host project. Close the
first terminal, reconnect the network and try another remote message.
Close the second terminal and check the countdown. Reopen during grace
and verify the same VM and temporary files. Repeat with a running remote
task and then a request waiting for input. Check that the VM stops after
grace, then reopen it and verify the host identity and login survive.
Test refresh with two projects and test each optional harness before relying
on it remotely.
