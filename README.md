# LLM sandbox

Run coding agents in a disposable QEMU virtual machine with the current project mounted at `/workspace`. Agent settings and credentials persist under `~/.config/llm-sandbox` on the host. Agents can modify the mounted project and their own mounted configuration; every other change inside the VM is discarded when it exits.

## Set up and update

Run these commands on the **host**, from this repository, as your normal user. You need Linux with KVM access, QEMU (`qemu-system-x86_64`, `qemu-img`), virtiofsd with `--readonly` and `--allow-mmap` support, an ISO maker (genisoimage, xorrisofs or mkisofs), GNU coreutils, Bash and Python 3. Add `~/.local/bin` to your PATH.

```sh
sh install.sh
,sandbox-image configure --source-disk /path/to/verified-fedora-44-cloud.qcow2
,sandbox-image update --check
,sandbox-image update --allow-downloads
```

`install.sh` installs the launchers, the image manager and the runtime; it never builds or downloads an image. `,sandbox-image update` builds a new image in an isolated build VM, boots it to check every agent, tool and both browsers, then selects it for future launches. Running VMs keep their base. Rerun `install.sh` after pulling changes, and `update` to refresh agents and tools. See the [image lifecycle](qemu/IMAGE_LIFECYCLE.md) for configuration, staged activation and rollback.

The image holds Claude, Codex, Pi, OMP, OpenCode and Antigravity (`agy`) at their current releases, plus [omnigent](https://github.com/omnigent-ai/omnigent), Rust stable (with `rust-src`), Go, Node and npm, zsh, tmux, Neovim, Vim and the other tools listed in `qemu/guest_verify.py`. Playwright's Firefox, Chromium and WebKit live read-only in `/opt/ms-playwright` (`PLAYWRIGHT_BROWSERS_PATH`). WebKit is Playwright's Ubuntu 24.04 build, so the image adds pinned Ubuntu copies of ICU 74, libjpeg8 and libx264 that Fedora lacks; a project pinned to another Playwright version should point that variable under `/workspace`. The Playwright version is pinned in `qemu/provision_agents.py`, because each release expects one browser build. Packages installed during a session disappear with its VM; change the recipe and rebuild to keep them.

`install.sh` backs up a differing installed allowlist to `egress-allowlist.txt.bak` before replacing it. Each launch loads the allowlist when it starts.

## Run an agent

Change into the project you want to work on, then run an installed entry point:

```sh
,claude-sandbox.sh
,codex-sandbox.sh
,opencode-sandbox.sh
,agy-sandbox.sh
,omnigent-sandbox.sh
,pi-sandbox.sh
,omp-sandbox.sh
```

Missing configuration directories are created on first launch. Authenticate from inside the appropriate sandbox using the agent's own login flow. Antigravity's Google login should print a URL: open it in a host browser and paste the code back. The redirect page will not load; paste the whole address if no code is shown. Its state, including the login, lives in `~/.config/llm-sandbox/agy`, mounted at `/home/fedora/.gemini`. `agy` takes no `--backend` or `--model`; choose its model inside agy. Codex configuration is mounted at `/home/fedora/.config/codex`, separate from its executable installation. Claude's global JSON configuration lives inside its mounted directory so file replacement is atomic; a legacy configuration is copied only when the new file is absent or empty.

`,deepseek-claude-code.sh` is an alias for Claude with the DeepSeek backend. It shares Claude's configuration and sessions, and reads the DeepSeek key from `DEEPSEEK_API_KEY` or the host file `~/.config/deepseek.api`.

Every agent supports `--shell` as its first argument. The host seeds `~/.config/llm-sandbox/zsh/.zshrc` on first launch and preserves existing settings. Every VM mounts that folder read-only at `/home/fedora/.config/zsh`. Edit the startup files on the host. New shells in a running VM pick up the changes.

`ZDOTDIR` points to a guest directory with links to the shared startup files. History and completion caches stay inside the VM and disappear on shutdown. Any old history files in the host settings folder remain readable by all VMs.

`,llm-sandbox.sh` opens a shell without agent credentials; use `SANDBOX_LLM_AGENTS=claude,codex,opencode,agy,omnigent` to opt into those mounts. Additional arguments are passed through unchanged.

`,omnigent-sandbox.sh` runs omnigent with the Claude, Codex and Pi state mounted, because omnigent drives those agents and needs their logins. With no arguments it runs `omnigent run`, the default agent; a bare `omnigent` would start its background host and exit. Other arguments replace `run`, for example `,omnigent-sandbox.sh claude` or `,omnigent-sandbox.sh run --harness codex`. It takes no `--backend` or `--model`; choose them inside omnigent. Every launch sets `OMNIGENT_ANALYTICS=0`. Its web UI listens inside the VM, which forwards no ports, so use its terminal UI.

### omnigent workspace VMs

omnigent runs one VM per workspace, and every launch is a session in it:

- The first `,omnigent-sandbox.sh` in a folder starts that folder's VM. Each later launch in the same folder, or in a folder below it, joins the root-most running VM as another session, over SSH on vsock. A launch in `listo/web` while `listo` has a VM starts in `listo/web` inside that VM. With no VM at or above the folder, the launch starts a new one there.
- The VM powers off when its last session ends. A launcher that is killed counts as ended.
- Each workspace has its own omnigent state in `~/.config/llm-sandbox/omnigent-workspaces/NAME-HASH`, mounted at `/home/fedora/.omnigent`, so different workspaces run at once. A new folder copies the newest omnigent login from the shared `~/.config/llm-sandbox/omnigent` and the other workspace folders, without its host identity. With no login to copy, log in inside the VM once.
- The VM's hostname is the folder name, so each workspace shows on the omnigent server as its own host. omnigent labels each session with the folder it started in: the guest shows the project at `/work/NAME`, after the host folder's name, and sessions start there.
- Sessions share the VM: `/tmp`, processes and packages installed while it runs. The first launch fixes memory, CPUs, allowlist, MCP ports and image; a later launch that asks for others says so and joins anyway. End the workspace's sessions to apply new settings or a new image.
- `--check` and `SANDBOX_BATCH=1` boot their own VM for one command, on the same state, and fail while that workspace's VM runs.
- The supervisor's log and the SSH keys live in `~/.cache/llm-sandbox/omnigent-vm/NAME-HASH`; the VM's run artifacts follow `SANDBOX_QEMU_KEEP_ARTIFACTS` as usual.

`SANDBOX_OMNIGENT_VM=single` restores the earlier behavior: one VM per launch on the shared `~/.config/llm-sandbox/omnigent`, one at a time. `SANDBOX_LLM_AGENTS=omnigent ,llm-sandbox.sh` also uses the shared folder. For other agents beside omnigent, use the shell, e.g. `SANDBOX_LLM_AGENTS=agy,omnigent ,llm-sandbox.sh`.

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

Each launch starts its own egress proxy in enforce mode. The VM has QEMU user networking with `restrict=on`: by default its only route out is that proxy, which accepts HTTPS `CONNECT` to hosts on the allowlist and refuses everything else, including private destinations. Explicit host MCP forwards, described below, are one exception. omnigent workspace VMs are the other: their vsock device, which carries the SSH sessions, also lets the guest open connections to any host process that listens on AF_VSOCK, without the proxy. Most hosts have none; check with `ss --vsock --listening` on the host, and use `SANDBOX_OMNIGENT_VM=single` (no vsock device) if a listener must stay out of reach. Guests cannot reach each other over vsock. `SANDBOX_ALLOW_FILE` selects the allowlist; the default is the installed `~/.config/llm-sandbox/egress-allowlist.txt`. Restart a run to load allowlist changes. The proxy never intercepts TLS.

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
,omnigent-sandbox.sh --check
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

## QEMU runtime

`,sandbox-image` keeps the image selection in `~/.config/llm-sandbox/qemu.json`, and `SANDBOX_QEMU_DISK` overrides it for one run. The builder publishes a read-only `agents.qcow2` after its structure check, SHA-256 digest and manifest. The launcher rejects any base image with owner, group or other write permission; it does not rehash the image on every launch. File permissions prevent accidental writes, but do not prove provenance or stop the owner from changing permissions.

The current directory becomes /workspace. Two Codex commands can run concurrently in the same
directory: each gets an independent disposable disk overlay, QEMU network stack
and enforcing proxy, while both intentionally share project files and
Codex state. Workspace and shared agent-state changes persist. Other guest
disk changes are discarded.

State exposure follows the chosen launcher. For example, Codex shares codex
and orca, Claude shares claude, OpenCode shares opencode and local-opencode, Antigravity shares agy, and omnigent shares claude, codex, orca, pi and its workspace's omnigent state.
The shell launcher shares no agent state unless SANDBOX_LLM_AGENTS selects it.
This is live sharing of sandbox-specific state, not a mount of your whole
home. Tools can read and modify all selected state. Concurrent edits and
credential refresh behavior still need acceptance testing with real agents.

Codex's SQLite databases use a private guest directory through
`CODEX_SQLITE_HOME=/var/lib/llm-sandbox/codex-sqlite`. Config, credentials and
session files remain shared, and existing host databases are left untouched.
SQLite state is discarded with each launch's overlay. Separate databases do
not coordinate background work across VMs; concurrent updates to the remaining
shared Codex files have not been validated. Remove any explicit `sqlite_home`
setting in Codex config, which otherwise overrides this environment variable.

Omnigent filters the SQLite environment variable and can link each session's
`memories_1.sqlite` to the shared Codex folder. The guest sets
`OMNIGENT_CODEX_PATH` to a wrapper that gives each Codex home its own SQLite
directory on the guest disk. A session's terminal and app-server share that
directory until the VM shuts down. Direct Codex launches keep their usual
settings. Leave existing databases in place.

To update, close the workspace's sessions and run `sh install.sh` on the
host. No image rebuild is needed for an image that already has Omnigent.
`,omnigent-sandbox.sh --check` starts the Codex app-server through the
wrapper with a disposable linked database and checks that it stays unchanged.

Launches use no host firewall changes or sudo, and never download or build
an image implicitly.

The QEMU builder installs Pi with npm under `~/.local`, outside its shared
`~/.pi` state directory. OMP is installed directly at `~/.local/bin/omp`,
outside shared `~/.omp` state. Antigravity's installer puts `agy` at `~/.local/bin/agy`,
outside shared `~/.gemini` state. Image activation checks these agents with empty
state mounts to catch installations hidden during normal launches. If one
fails with `No such file or directory` after an image update, run
`sh install.sh` from the updated repository, then
`,sandbox-image update --allow-downloads` to rebuild with this layout.

OMP's `SQLITE_IOERR_SHMMAP` error and omnigent's `disk I/O error` share
one cause: their databases need WAL shared-memory mapping. The launcher
enables virtiofsd's `--allow-mmap` only for shared OMP (`~/.omp`) and
omnigent (`~/.omnigent`) state, and holds an exclusive host lock on each
until the VM and its state helper stop. A second sandbox using the same
state fails with a message to close the first; this covers an llm shell
that selects omnigent, and `--check` while that workspace's omnigent VM
runs. omnigent workspace VMs use one state folder per workspace, so they
run side by side. Other agents, and OMP beside omnigent, can still run
concurrently. Credentials, settings and history stay in the same
persistent host directory; there is no temporary copy or fork.

Install this runtime fix with `sh install.sh`, then run
`,omp-sandbox.sh --check` followed by `,omp-sandbox.sh`. No image rebuild is
needed for this error. Host virtiofsd must support `--allow-mmap`; the launcher
checks this before boot. SQLite WAL is tested on the shared filesystem before
OMP starts and during image activation. Do not run host OMP, an older launcher,
or another tool against this state while the sandbox is running: those tools
do not honor the launcher lock. Stop old OMP sandboxes before using the fix.

No API keys are printed in dry-run output. Explicit backend
secrets passed as environment values travel in the private seed ISO, removed
on normal exit; a killed launcher can leave private temporary artifacts.

Use --shell for a shell with the selected agent's state, or --check for
the guest smoke check described under Verification; it is not a replacement
for the controlled host boundary suite.

After changing launch wiring, run the installed-launcher acceptance:

```sh
python3 prototypes/qemu/accept_launcher.py \
  --disk "$(,sandbox-image path)"
```

It uses a fresh temporary home, project and Codex state, installs only into
that temporary home, and starts two simultaneous launcher instances (4 GiB
total RAM). It verifies shared state, private VM homes, the ability to bind
the same guest port, host file ownership, and one VM surviving the other's
exit. With --runtime-checks it also verifies terminal sizing and live resize;
it checks explicit overlay selection and cleanup in every run. It performs no agent login and exports no real project or credentials.

Remaining host gates: the acceptance command above; launcher --check; two
authenticated instances of the same agent streaming concurrently from the
same project; login persistence; Git/file-watching workflows; and terminal
closure/helper-failure cleanup. The earlier QEMU boundary suite covers
filesystem socket isolation, controlled direct-network probes, DNS capture
and actual proxy-process crashes. Repeat its key checks if launch network or
filesystem wiring changes.

### QEMU runtime controls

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
| `SANDBOX_OMNIGENT_VM` | `workspace` | `workspace`: omnigent launches in a folder share one VM; `single`: one VM per launch on the shared state |
| `SANDBOX_MCP_PORTS` | Empty | Comma-separated host loopback MCP ports (1024–65535); combined with repeatable `--mcp-port PORT`; ignored by `--no-host-mcp` |

Timeout settings accept up to 604800 seconds; the boot timeout must be positive.
Verification commands default to a 900-second command deadline. The memory
backend size follows the RAM setting. No arbitrary QEMU arguments are accepted.

The runtime creates one qcow2 overlay per launch, backed by the selected image.
Keep that base image unchanged while any VM is running. Storage must be outside
all guest exports and cannot be tmpfs or ramfs. Short Unix socket paths remain
in a separate private temporary directory, which is removed on exit.

Successful runs remove their artifacts by default. Failed runs and explicit
retention keep only diagnostics: overlays and seed files are removed, guest
reports are extracted, and each retained file is capped at its last 1 MiB.
On launch and exit, completed diagnostics older than seven days or beyond the
five newest runs are pruned. Logs can contain terminal output; retained directories
are private to the host user. SIGKILL or host failure can leave incomplete run
artifacts; these are not automatically deleted because child processes may
still be using them.

Boot and shutdown messages go to `machine.log`; the CLI uses a separate serial
terminal, with its output recorded in `console.log`. Interactive launches show
`Starting sandbox…` until the guest is ready. Shutdown leaves the CLI output
visible. Both logs follow the run artifact retention policy; use
`--keep-artifacts` when invoking `qemu/sandbox.py` to retain successful run logs.

Terminal dimensions are applied before the agent starts and checked once per
second for host resizes. Pixel dimensions are ignored when comparing row/column sizes. The size record carries only rows and columns; there is no
additional network channel. Established tunnels have no idle deadline by
default; initial proxy connections still have bounded timeouts.

The normal filesystem cache policy remains `never`. To compare performance,
run the disposable acceptance tool twice:

```sh
python3 prototypes/qemu/accept_launcher.py --runtime-checks --cache-benchmark never \
  --disk "$SANDBOX_QEMU_DISK"
python3 prototypes/qemu/accept_launcher.py --runtime-checks --cache-benchmark auto \
  --disk "$SANDBOX_QEMU_DISK"
```

Only the temporary installed runtime uses the requested benchmark policy.
The probes time three scans of 500 files per VM and check visibility of a host
file replacement while both guests are active. These are small benchmarks,
not a certification of cache coherence for every application. They use no
credentials, public downloads or real workspace exports. Acceptance artifacts
are retained under `~/.cache/llm-sandbox/qemu-acceptance` for manual review.
Add `--long-batch-seconds 960` to test a batch command beyond the old fifteen-minute
limit; this deliberately adds sixteen minutes to the run.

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
