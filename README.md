# LLM sandbox

Run coding agents in a disposable QEMU virtual machine with the selected project mounted at `/workspace`. Agent settings and credentials persist under `~/.config/llm-sandbox` on the host. Agents can modify the mounted project and their own mounted configuration; every other change inside the VM is discarded when it exits.

## Omnigent

Run `sh install.sh` after pulling these changes. With an existing Omnigent
image, the launcher supplies the new guest code at boot. Close any workspace
VMs started by the old launcher first. Installation removes the old
`,omnigent-sandbox.sh` command. Update any aliases to use `,omni`.

| Command | What it does |
| --- | --- |
| `,omni up [PATH...]` | Start workspaces and keep them online until you press Ctrl-C there. |
| `,omni` | Start the default agent in the current folder. |
| `,omni codex` or `,omni claude` | Start another session on the same project. |
| `,omni shell` | Keep the workspace online from a shell. |
| `,omni status` | Show running projects, terminal and task counts, remote connection, uptime and time until shutdown. |
| `,omni doctor` | Check this project's state, mounts, login, server and harnesses. |
| `,omni -- doctor` | Run Omnigent’s own doctor inside the VM. |
| `,omni logs` | Show the end of the supervisor log and the active proxy log path. |
| `,omni stop [PATH]` | Shut down this workspace or the one for `PATH`. |
| `,omni restart` | Stop this idle VM and open a new default session using current settings. |

`,omni claude` skips permission prompts by default. `,omni codex` skips
approvals and disables Codex's internal sandbox. Both still run inside
the VM with its network rules. To choose a different mode, use options
such as `,omni claude --permission-mode plan` or `,omni codex --sandbox read-only`.

**The whole Git worktree is writable**, even when you launch from a subfolder.
Starting in `listo/web` and then `listo/backend` gives you two terminals in
one VM, regardless of launch order. Outside Git, a launch joins the outermost
running workspace above it or starts one in the current folder.
Use `SANDBOX_OMNIGENT_ROOT="$PWD" ,omni` to limit the mount to the current
folder or reopen its old history. Use the same override for management commands.

### Keep workspaces online with `,omni up`

`,omni up` starts one VM and one Omnigent host per workspace, and holds them
in the foreground:

```sh
cd ~/code/listo && ,omni up          # this workspace
,omni up ~/code/listo ~/code/dia     # several at once
```

- Leave that terminal open. The VMs have **no idle timer**. Ctrl-C, closing
  the terminal or killing the command stops every VM it started, even during
  work. A second Ctrl-C forces it.
- On the phone, select the host and start a session in `/work/NAME`, or
  message an old session of that workspace to resume it.
- Every Claude and Codex session starts with **full access inside the VM**,
  whatever mode the phone shows.
- `,omni claude`, `,omni codex` and `,omni shell` join the running VM. Closing
  them leaves the host online.
- If it shows `login required`, run the printed command in another terminal.
- Put `--mcp-port PORT` or `--no-host-mcp` before the paths. Joining terminals
  must request the same ports, so `SANDBOX_MCP_PORTS` is easier.
- All sessions in a workspace share one checkout. Worktrees are disabled.
- Keep the computer awake:
  `systemd-inhibit --what=idle:sleep ,omni up ~/code/listo`.

Without `,omni up`, a launch still starts a VM by itself, with the timers
described below. That mode will be removed once `,omni up` is accepted.

### Working from your phone without `,omni up`

1. In the project, run `,omni login SERVER_URL` if you haven't signed in.
   The server hostname must be on the [allowlist](#network-policy).
2. Open `,omni codex` in one terminal and `,omni claude` in another.
   Check `,omni status` for `online`. A shell alone can bring the configured
   host online after a short delay.
3. On your Omnigent server, select the project host. Continue an existing
   session or start another in `/work/PROJECT`, replacing `PROJECT` with
   the folder name. Leave a terminal open and the computer awake.
4. To reuse this login for future workspaces, run `,omni import-login .`
   **from the project root** on the host. This preserves any existing shared
   login. The host needs PyYAML to copy settings from `config.yaml`.

After the last local terminal closes, an idle VM stays available for **five
minutes**. Reopening a terminal cancels shutdown. Active work or unknown
activity can extend that time to **two hours from the last local exit**.
The limit can interrupt running work. An agent waiting for input counts as
idle. Activity is sampled, so a task started just before shutdown can be
missed. Starting a stopped VM requires a local launch.

If a host is missing, check `,omni doctor` and `,omni logs`. A question mark
means the value could not be verified. A local-only server stays inside the
VM. A remote connection uses the outbound proxy. No inbound web port opens.
For VMs started without `,omni up`, stop and restart refuse open terminals,
active work or unknown activity. Use `--force` only if you intend to interrupt them.

See [Omnigent settings and troubleshooting](qemu/OMNIGENT.md) for optional
logins, workspace identity and shutdown controls.

## Set up and update

Run these commands on the **host**, from this repository, as your normal user. You need Linux with KVM access, QEMU (`qemu-system-x86_64`, `qemu-img`), virtiofsd with `--readonly` and `--allow-mmap` support, an ISO maker (genisoimage, xorrisofs or mkisofs), GNU coreutils, Bash and Python 3. Omnigent workspace mode also uses OpenSSH, /dev/vhost-vsock and Python 3 with PyYAML. Add `~/.local/bin` to your PATH.

```sh
sh install.sh
,sandbox-image configure --source-disk /path/to/verified-fedora-44-cloud.qcow2
,sandbox-image update --check
,sandbox-image update --allow-downloads
```

`install.sh` installs the launchers, the image manager and the runtime; it never builds or downloads an image. `,sandbox-image update` builds a new image in an isolated build VM, boots it to check every agent, tool and both browsers, then selects it for future launches. Running VMs keep their base. Rerun `install.sh` after pulling changes, and `update` to refresh agents and tools. See the [image lifecycle](qemu/IMAGE_LIFECYCLE.md) for configuration, staged activation and rollback.

The image holds Claude, Codex, Pi, OMP, OpenCode and Antigravity (`agy`) at their current releases, plus a pinned [omnigent](https://github.com/omnigent-ai/omnigent) ([how to update it](qemu/OMNIGENT.md)), Rust stable (with `rust-src`), Go, Node and npm, zsh, tmux, Neovim, Vim and the other tools listed in `qemu/guest_verify.py`. Playwright's Firefox, Chromium and WebKit live read-only in `/opt/ms-playwright` (`PLAYWRIGHT_BROWSERS_PATH`). WebKit is Playwright's Ubuntu 24.04 build, so the image adds pinned Ubuntu copies of ICU 74, libjpeg8 and libx264 that Fedora lacks; a project pinned to another Playwright version should point that variable under `/workspace`. The Playwright version is pinned in `qemu/provision_agents.py`, because each release expects one browser build. Packages installed during a session disappear with its VM; change the recipe and rebuild to keep them.

`install.sh` backs up a differing installed allowlist to `egress-allowlist.txt.bak` before replacing it. Each launch loads the allowlist when it starts.

## Run an agent

Change into the project you want to work on, then run an installed entry point:

```sh
,claude-sandbox.sh
,codex-sandbox.sh
,opencode-sandbox.sh
,agy-sandbox.sh
,omni
,pi-sandbox.sh
,omp-sandbox.sh
```

Missing configuration directories are created on first launch. Authenticate from inside the appropriate sandbox using the agent's own login flow. Antigravity's Google login should print a URL: open it in a host browser and paste the code back. The redirect page will not load; paste the whole address if no code is shown. Its state, including the login, lives in `~/.config/llm-sandbox/agy`, mounted at `/home/fedora/.gemini`. `agy` takes no `--backend` or `--model`; choose its model inside agy. Codex configuration is mounted at `/home/fedora/.config/codex`, separate from its executable installation. Claude's global JSON configuration lives inside its mounted directory so file replacement is atomic; a legacy configuration is copied only when the new file is absent or empty.

`,deepseek-claude-code.sh` is an alias for Claude with the DeepSeek backend. It shares Claude's configuration and sessions, and reads the DeepSeek key from `DEEPSEEK_API_KEY` or the host file `~/.config/deepseek.api`.

Every agent supports `--shell` as its first argument. The host seeds `~/.config/llm-sandbox/zsh/.zshrc` on first launch and preserves existing settings. Every VM mounts that folder read-only at `/home/fedora/.config/zsh`. Edit the startup files on the host. New shells in a running VM pick up the changes.

`ZDOTDIR` points to a guest directory with links to the shared startup files. History and completion caches stay inside the VM and disappear on shutdown. Any old history files in the host settings folder remain readable by all VMs.

`,llm-sandbox.sh` opens a shell without agent credentials; use `SANDBOX_LLM_AGENTS=claude,codex,opencode,agy,omnigent` to opt into those mounts. Additional arguments are passed through unchanged.

```sh
,codex-sandbox.sh --shell
SANDBOX_DRY_RUN=1 ,codex-sandbox.sh --resume
```

Dry runs print the runtime arguments without loading backend API keys. Credentials supplied by the backend selector are passed to the runtime by environment variable name, not embedded in its arguments.

## Switch backends and resume sessions

Choose the harness with the command name and the backend with `--backend`:

```sh
,claude-sandbox.sh --backend deepseek --resume
,codex-sandbox.sh --backend deepseek resume
,pi-sandbox.sh --backend deepseek --resume
,omp-sandbox.sh --backend deepseek --resume
,opencode-sandbox.sh --backend deepseek --continue
```

Sessions belong to the **harness**, not to the backend. Every backend uses that harness's existing mounts. For example, start with Claude, then use its resume picker with DeepSeek:

```sh
,claude-sandbox.sh --backend claude
,claude-sandbox.sh --backend deepseek --resume
,claude-sandbox.sh --backend claude --resume
```

For a particular Codex session, pass its ID: `,codex-sandbox.sh --backend deepseek resume SESSION_ID`. Native pickers may filter by provider; changing the provider does not move or rewrite the session files. These wrappers preserve session storage, but a harness/provider can still reject history containing unsupported content or tools. They do not convert sessions between different harnesses.

On the first Claude harness launch after updating, old files under `deepseek-claude/projects` are copied into `claude/projects`. Existing shared files win collisions, originals remain untouched, and the launch reports the counts. Stop old sessions before this one-time import so their files are complete. If both stores contain different versions of the same session ID, the legacy version remains in `deepseek-claude/projects` for manual recovery; histories are not merged. `,copy-session.sh` now explains the shared-session workflow.

### Built-in backends

| Backend | Authentication | Harnesses |
| --- | --- | --- |
| `claude` | Existing Claude login | Claude Code |
| `chatgpt` | Each harness's existing ChatGPT login | Codex, Pi, OMP, OpenCode |
| `openai` | `OPENAI_API_KEY` or `~/.config/openai.api` | Codex, Pi, OMP, OpenCode, Aider; Claude Code needs a gateway |
| `deepseek` | `DEEPSEEK_API_KEY` or `~/.config/deepseek.api` | Claude Code, Codex, Pi, OMP, OpenCode, Aider |

An explicit API-key backend requires its key and never silently falls back to a subscription. For `chatgpt`, use each harness's own login flow: Codex `login`, Pi/OMP `/login`, or OpenCode `/connect`. The wrapper does not copy OAuth tokens between harnesses. Mounted harness configuration can still contain credentials for other providers; this feature selects runtime authentication, not a credential isolation boundary.

DeepSeek defaults to `deepseek-v4-pro` with `deepseek-flash` for fast tasks. Claude defaults to the `opus` alias. The installed ChatGPT profile sets `gpt-6-astra` as its model and `gpt-5.6-luna` as its fast model; OMP and OpenCode use those profile values. The bare Codex launcher leaves model selection to Codex's own config and session state; set its default to `gpt-5.6-luna` in `~/.config/llm-sandbox/codex/config.toml` on the host. Add `model = "gpt-5.6-luna"` at the top level of that file. Use `--model MODEL_ID` (or `SANDBOX_MODEL`) to override it for a run. Model access depends on your account; these are the current coding models described in the [official model guide](https://learn.chatgpt.com/docs/models). For native `chatgpt` and `openai` backends, Pi likewise forwards a model only when you give one, so sessions retain their own model/default. Codex does this for the native ChatGPT login. Every other named backend must resolve to an explicit model, including on resume, so a session cannot silently restore a model from the previous provider. No model catalog or software version is pinned by these profiles.

```sh
,pi-sandbox.sh --backend chatgpt --resume                       # restores the session's model
,pi-sandbox.sh --backend chatgpt --model gpt-5.6-luna --resume  # this run uses gpt-5.6-luna
,omp-sandbox.sh --backend chatgpt --model gpt-5.6-luna --resume
,claude-sandbox.sh --backend deepseek --model deepseek-flash --resume
```

Put wrapper options before harness-specific arguments or subcommands. Parsing stops at the first other argument, so prompts and native options remain intact. Both `--backend=NAME` and `--model=ID` work. `SANDBOX_BACKEND` and `SANDBOX_MODEL` provide environment defaults; command-line options take precedence. Without a backend selection or configured default, existing harness behavior is preserved.

### Saved profiles

On the host, `./install.sh` creates `~/.config/llm-sandbox/backends.json` from `backends.example.json` if it is missing. Reinstalling preserves existing profiles. To apply these defaults to an existing configuration, edit that file using the example below.

Codex, OMP, and OpenCode default to ChatGPT login. Pi has no configured default, so it starts with its own saved model and session state until you select a backend with `--backend` or `SANDBOX_BACKEND`. Claude Code defaults to Claude login, and Aider defaults to DeepSeek because its adapter requires an API key. DeepSeek remains selectable with `--backend deepseek` in every supported harness. Sign in to ChatGPT separately through each harness; no OpenAI API key is needed for this profile.

```json
{
  "defaults": {
    "claude": "claude",
    "codex": "chatgpt",
    "omp": "chatgpt",
    "opencode": "chatgpt"
  },
  "profiles": {
    "claude": {
      "provider": "anthropic",
      "auth": "login",
      "model": "opus",
      "fast_model": "haiku"
    },
    "chatgpt": {
      "provider": "openai",
      "auth": "login",
      "model": "gpt-6-astra",
      "fast_model": "gpt-5.6-luna"
    },
    "deepseek": {
      "provider": "deepseek",
      "auth": "api_key",
      "model": "deepseek-v4-pro",
      "fast_model": "deepseek-flash",
      "key_env": "DEEPSEEK_API_KEY",
      "key_file": "~/.config/deepseek.api"
    }
  }
}
```

A profile can set `provider` (`anthropic`, `openai`, or `deepseek`), `auth` (`login` or `api_key`), `model`, `fast_model`, `key_env`, `key_file`, `base_url`, and `anthropic_base_url`. Built-in profiles supply their defaults; new profile names must supply their provider, authentication, and credential source. `harnesses` provides per-harness overrides. Selection order is command line, environment, then the harness entry in `defaults`; model selection follows command line, environment, harness override, profile default. For Codex's native ChatGPT login, the wrapper only sends a model for explicit `--model`/`SANDBOX_MODEL`; otherwise Codex uses its `config.toml` default and session behavior, even if the profile contains a model. Pi similarly leaves model selection to its own saved default and session state for native `chatgpt` and `openai` backends. Other named backends continue to select an explicit model.

`key_env` names a host environment variable. If it is empty or unset, the helper reads `key_file`. Keep secrets out of the JSON itself. `SANDBOX_BACKENDS_FILE` selects an alternate host configuration file. Login profiles cannot override endpoints.

Fast models are mapped to Claude's Haiku/subagent settings, OMP's fast role, OpenCode's small model, and Aider's weak model. OMP's slow and planning roles use the selected main model. Pi ignores `fast_model`; for the `chatgpt` and `openai` backends it also keeps its own model selection unless `--model` or `SANDBOX_MODEL` is given. Explicit agent definitions or native options can override these harness defaults.

### GPT through Claude Code

This combination requires a separately configured gateway that exposes the Anthropic Messages API and translates requests to GPT. The wrapper does not install a gateway or convert API protocols. Set a profile like this, with real values:

```json
{
  "profiles": {
    "gpt-gateway": {
      "provider": "openai",
      "auth": "api_key",
      "model": "YOUR_GATEWAY_MODEL_ID",
      "anthropic_base_url": "https://YOUR_GATEWAY_HOST",
      "key_env": "LLM_GATEWAY_API_KEY"
    }
  }
}
```

Then run `,claude-sandbox.sh --backend gpt-gateway --resume`. The credential is the gateway credential, which need not be your OpenAI API key. The gateway must be a public HTTPS host on the egress allowlist. The proxy refuses private and loopback destinations, so a gateway running on the host is not reachable through that proxy. A ChatGPT login is not a substitute for this gateway configuration.

The direct DeepSeek adapters use its [Anthropic-compatible endpoint](https://api-docs.deepseek.com/guides/anthropic_api/) for Claude Code and its [Responses endpoint](https://api-docs.deepseek.com/guides/responses_api/) for Codex. Pi and OMP use the native DeepSeek provider built into each harness. A profile that redirects the endpoint to a gateway loads a temporary provider registration from a read-only mounted extension, so no model configuration files or session paths are replaced. DeepSeek's [OMP integration guide](https://api-docs.deepseek.com/quick_start/agent_integrations/oh_my_pi/) describes the tool-call compatibility fields used for redirected endpoints. Registered custom models currently use zero cost metadata, so harness cost estimates are not a billing estimate. Check the provider's usage dashboard for actual charges.

## Network policy

Each VM starts its own egress proxy in enforce mode. The VM has QEMU user networking with `restrict=on`: by default its only route out is that proxy, which accepts HTTPS `CONNECT` to hosts on the allowlist and refuses everything else, including private destinations. Explicit host MCP forwards, described below, are one exception. omnigent workspace VMs are the other: their vsock device, which carries the SSH sessions, also lets the guest open connections to any host process that listens on AF_VSOCK, without the proxy. Most hosts have none; check with `ss --vsock --listening` on the host, and use `SANDBOX_OMNIGENT_VM=single` (no vsock device) if a listener must stay out of reach. Guests cannot reach each other over vsock. `SANDBOX_ALLOW_FILE` selects the allowlist; the default is the installed `~/.config/llm-sandbox/egress-allowlist.txt`. Restart a run to load allowlist changes. The proxy never intercepts TLS.

Clients need no proxy settings. The guest session answers every DNS lookup with its own placeholder address from `198.18.0.0/15`, and nftables sends TCP to those addresses to a relay inside the guest. The relay maps the address back to the name and asks the host proxy for `CONNECT name:port`, so the host proxy still decides. Clients that use `HTTPS_PROXY` keep going to the proxy directly. Other traffic to addresses outside the VM is refused at once instead of timing out. Root in the guest can undo the relay, but that only cuts its own access: the host proxy stays the one network route out (MCP forwards and an omnigent workspace VM's vsock aside, as above). Limits: TCP only (UDP and HTTP/3 are refused), port 443 only, and clients that connect to a literal IP address or use their own DNS over HTTPS get no name and are refused. A refused connection opens and then closes at once; the proxy's decision log says why. See `plans/transparent-egress.md` for the design.

Each run records proxy decisions in `sandbox.process-decisions.jsonl` in its run directory. Keep it with `SANDBOX_QEMU_KEEP_ARTIFACTS=1`, then draft a candidate allowlist from it:

```sh
,egress-proxy.py --summarize --log ~/.cache/llm-sandbox/qemu/run-XXXX/sandbox.process-decisions.jsonl
```

Only events recorded after a successful upstream connection become active entries. Review the result before replacing the repository copy.

### Host-side MCP servers

Run an MCP server on the **host** to let agents use its tools without giving the VM its upstream API keys:

1. Reinstall with `sh install.sh`; no image rebuild is needed.
2. Start your server separately, using its documented Streamable HTTP transport, bound to IPv4 `127.0.0.1`, for example port `8000` with endpoint `/mcp`. Keep its API keys in host environment variables or files **outside the workspace and all shared agent-state directories**. A stdio-only server needs a host-side HTTP bridge; this launcher does not start or manage MCP servers.
3. Opt in with `--mcp-port 8000` before harness-specific arguments. Inside the VM the same server is reachable at `http://127.0.0.1:8000/mcp`. Configure that URL in the agent's MCP settings, without the upstream API key.

For Pi, register the server once in its persistent sandbox state, then launch normally:

```sh
,pi-sandbox.sh --mcp-port 8000 --shell -c \
  'pi mcp add host_tools --url http://127.0.0.1:8000/mcp && pi mcp list'
,pi-sandbox.sh --mcp-port 8000
```

For Codex, add this to the host file `~/.config/llm-sandbox/codex/config.toml`, then launch with `,codex-sandbox.sh --mcp-port 8000`:

```toml
[mcp_servers.host_tools]
url = "http://127.0.0.1:8000/mcp"
```

For `,omni claude`, native Claude sessions also pick up URL-only HTTP
servers from the sandbox Codex config above when their loopback port is
forwarded. For instance, a `[mcp_servers.local-server]` entry on port 8000
appears as `local-server` in Claude's `/mcp` menu. Run `,omni doctor` to
check which ports the current VM forwards. See [Claude and MCP](qemu/OMNIGENT.md#claude-and-mcp).

Other harnesses use their own HTTP MCP configuration with the same URL. Use your server's actual endpoint path. Repeat `--mcp-port` for multiple servers, or set `SANDBOX_MCP_PORTS=8000,8001`; the environment list and flags are combined. Ports must be between 1024 and 65535. Without either setting, no host MCP port is exposed. Saved client settings alone do not open a forward. Use `--no-host-mcp` before harness arguments to ignore `SANDBOX_MCP_PORTS` for a run (even if that variable is malformed). It cannot be combined with explicit `--mcp-port` flags. Pi's native `--no-mcp` disables its MCP client, not the VM's network forwards.

Each selected guest loopback port relays through a fixed QEMU `guestfwd` at `10.0.2.101:PORT` to **host `127.0.0.1:PORT` only**. There is no arbitrary host/address selection and no new host TCP listener. The guest loopback listener preserves localhost HTTP Host/Origin headers and works with the existing `NO_PROXY` settings; no DNS-rebinding protection needs to be disabled. General host/private-network access remains blocked. Guest listeners disappear with the VM; the host server keeps running. Multiple VMs can opt into the same server, so it must support independent client sessions.

A private, host-only Unix socket gives each MCP relay a lifetime lease. VM cleanup or launcher death closes those leases, cancelling idle relays without stopping the MCP server. The host admits at most **64 simultaneous MCP connections per VM**, across all selected ports; excess connections close without reaching the server. The guest loopback listener also caps handlers at 64 per port and closes active streams on shutdown. These limits do not bound QEMU's transient per-connection process creation rate; they are not complete host resource isolation. Established streams have no idle deadline, and TCP half-closes preserve traffic in the remaining direction.

To check connectivity through the whole forwarding path:

```sh
,pi-sandbox.sh --mcp-port 8000 --check
```

The check sends an unauthenticated, plain-HTTP `HEAD /` to each selected port and requires a valid HTTP response. Responses such as 401, 404 and 405 count as reachable; it does not follow redirects, invoke tools, or verify MCP authentication. Use the client's own MCP listing command to check its actual endpoint and credentials, or a TLS-only endpoint. A missing host server fails the transport check; ordinary runs can reconnect after you start or restart it. Host relay errors identify the destination port.

**This grants a capability, not just a network connection.** Every guest process can use the entire selected TCP listener, not only `/mcp`. Use a dedicated, least-privileged MCP server: avoid admin routes, arbitrary host shell/file access, unrestricted URL fetching or tools that reveal credentials. Enforce tool permissions, quotas and auditing on the host server; these forwards bypass the egress allowlist, proxy decision log and proxy idle timeout. If the MCP endpoint requires client authentication, give the VM a separate scoped MCP token, not the upstream API key. Keeping keys outside the VM does not prevent misuse through an overpowered tool or a vulnerable server.

## Verification

Run local regression tests from this repository; they start no VM and need no credentials or public network:

```sh
python3 -B -m unittest discover -s tests -v
python3 -B -m unittest discover -s qemu -v
python3 -B -m unittest discover -s prototypes/qemu -v
```

With Pi and OMP installed, an optional test sends requests only to a local fake API with dummy credentials:

```sh
SANDBOX_NATIVE_TESTS=1 python3 -B -m unittest discover -s tests -p test_native_adapters.py -v
```

`./test-argv.sh` runs the launcher subset: ordered arguments, installed entry points, fresh configuration, backend selection, shared session paths, legacy imports, credential handling and error propagation.

On the host, run each agent's `--check`. It boots that agent's configuration and checks identity, state access, SQLite WAL access, proxy denial, direct TCP failures and HTTP transport for any selected MCP ports. It is a smoke check, not a certification of isolation.

```sh
,codex-sandbox.sh --check
,omni --check
,claude-sandbox.sh --check
,llm-sandbox.sh --shell -c 'browser-smoke.mjs /workspace'
```

Inspect the browser screenshots for missing glyphs: only the fullwidth plus should draw as a box.

For full MCP forwarding acceptance, run on the **host** from this repository:

```sh
python3 prototypes/qemu/accept_mcp.py --disk "$(,sandbox-image path)"
```

It uses one disposable 2-GiB VM, a temporary installed launcher/home/workspace, dummy credentials and local HTTP fixtures only. It checks initialization, a harmless tool call, incremental SSE delivery, server restart/reconnect, blocked unforwarded ports, and relay cleanup while a stream is still open. It verifies that the host-only credential canary is absent from guest environment/files and leaves bounded diagnostics under `~/.cache/llm-sandbox/qemu-acceptance`. If cleanup cannot stop a run-owned process, its temporary disks and exports are preserved for recovery. This acceptance requires QEMU/KVM and a verified agent image; local unit tests do not replace it.

`legacy/` holds the plans and host probes from the retired Podman workflow; they record history, not current guarantees.

## QEMU runtime controls

See [runtime details and acceptance tests](qemu/RUNTIME.md) for storage, SQLite state, cleanup and terminal handling.

Supported runtime and image-build code lives in `qemu/`; `prototypes/qemu/`
contains source-image preparation and acceptance tools, plus compatibility
entry points.
Reinstall with `sh install.sh` after runtime changes. No image rebuild is needed.

| Variable | Default | Meaning |
| --- | --- | --- |
| `SANDBOX_QEMU_CONFIG` | `~/.config/llm-sandbox/qemu.json` | Image source, store and active/previous versions |
| `SANDBOX_QEMU_DISK` | Configured active image | Explicit base image override |
| `SANDBOX_QEMU_MEMORY_MIB` | `8192` | Guest RAM in MiB (512–1048576); the guest's `/tmp` tmpfs shares it |
| `SANDBOX_QEMU_CPUS` | `4` | Guest vCPUs (1–1024) |
| `SANDBOX_QEMU_BOOT_TIMEOUT` | `600` | Seconds to guest readiness |
| `SANDBOX_QEMU_BATCH_TIMEOUT` | `0` | Command seconds after readiness; zero means unlimited for ordinary batch runs |
| `SANDBOX_QEMU_IDLE_TIMEOUT` | `0` | Established proxy tunnel inactivity seconds; zero keeps idle tunnels open |
| `SANDBOX_QEMU_CACHE_DIR` | `$XDG_CACHE_HOME/llm-sandbox/qemu` | Private disk-backed storage; defaults to `~/.cache/llm-sandbox/qemu` when XDG_CACHE_HOME is unset |
| `SANDBOX_QEMU_KEEP_ARTIFACTS` | `0` | Set to 1 to retain diagnostics after successful runs |
| `SANDBOX_OMNIGENT_VM` | `workspace` | `workspace`: one VM per [Omnigent workspace](qemu/OMNIGENT.md); `single`: one VM per launch on the shared state |
| `SANDBOX_MCP_PORTS` | Empty | Comma-separated host loopback MCP ports (1024–65535); combined with repeatable `--mcp-port PORT`; ignored by `--no-host-mcp` |

Timeout settings accept up to 604800 seconds; the boot timeout must be positive.
Verification commands default to a 900-second command deadline. The memory
backend size follows the RAM setting. No arbitrary QEMU arguments are accepted.

### Unattended runs

An unlimited batch command can stay alive after readiness if an agent waits
for input or a tool hangs. For unattended work, choose a finite deadline, for
example one hour after readiness:

```sh
SANDBOX_BATCH=1 SANDBOX_QEMU_BATCH_TIMEOUT=3600 ,codex-sandbox.sh exec 'your task'
```

The separate boot deadline still applies before readiness. Ordinary batch
runs remain unlimited by default; interactive sessions have no command deadline.

For the manually recovered image used during development, a successful
`qemu-img check` was reported, but the build did not publish a final manifest.
It is no longer a quickstart example. If retaining that recovered base, stop
its VMs, verify the image, and remove its write permissions before launching
again. Making it read-only does not retroactively complete image publication.
