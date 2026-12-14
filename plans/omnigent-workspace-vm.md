# Omnigent workspace VM: one VM per workspace, many sessions

Status: built 2026-12-14; awaiting the local test on the host (see "Local test"). Replaces the slots plan (never
built), which gave each parallel launch its own VM.

## Problem

`,omnigent-sandbox.sh` boots one VM per call, and every VM mounts the one
host folder `~/.config/llm-sandbox/omnigent` at `~/.omnigent`. A second call
stops with "shared omnigent state is already in use": `chat.db` uses SQLite
WAL, so the launcher locks the folder. The folder also holds the host
identity (`config.yaml` `host:`), so every VM would claim one host, named
`sandbox`.

The operator runs several sessions on one project at once.

## Goal

- First `,omnigent-sandbox.sh` in a workspace starts that workspace's VM and
  a session in it. Each later call in the same workspace starts another
  session in the same VM.
- The VM stops when its last session ends.
- Each workspace has its own omnigent state folder and host identity, so
  different workspaces run in parallel. The host is named after the folder.
- A new workspace starts logged in when any omnigent folder has a login.
- Only omnigent changes. Every other agent keeps one VM per call.

## Scope facts

- omnigent refuses `--backend` and `--model`, so its sessions take no API
  keys and no backend files. Every session in the VM needs the same mounts:
  `claude`, `codex`, `orca`, `pi` state and the workspace's omnigent folder.
  A later call never needs anything the VM lacks.
- Several omnigent processes in one VM share one `chat.db` in one kernel;
  that is ordinary SQLite use. The lock stays; one VM holds it.
- omnigent 0.25.0 (`omnigent/host/identity.py`): with no complete `host:`
  section in `config.yaml`, it makes a new `host_id` and takes the name from
  `socket.gethostname()`, then writes both back.
- The guest image has `sshd` and systemd 259. The host has
  `/dev/vhost-vsock` mode 0666. No image rebuild is expected (local test
  step 1).
- The operator confirmed that one omnigent login works in several hosts at
  once.

## Design

### Workspace key and names

- Key: the resolved path of the folder a VM was started in, its root.
- Slug: the folder name, lowercased; each run of characters outside
  `[a-z0-9-]` becomes `-`; ends trimmed of `-`; empty becomes `project`;
  cut to 40 characters.
- State folder: `~/.config/llm-sandbox/omnigent-workspaces/<slug>-<hash>`,
  where `<hash>` is the first 8 hex digits of SHA-256 of the key. Two folders
  both named `app` get separate state.
- Run folder: `~/.cache/llm-sandbox/omnigent-vm/<slug>-<hash>/`, mode 0700.
  It holds the locks, SSH keys, the vsock CID and the supervisor log.
- VM hostname, and so the omnigent host name: `<slug>`. Two `app` folders
  give two hosts named `app` with different ids.
- Guest working folder: `/work/<root folder name>` (already built,
  `--project-name`), plus the call's path below the root, so omnigent's
  resume picker labels sessions by project and subfolder.

### Subfolders: reuse the root-most VM

A call in `/p/listo/web` looks for a running workspace VM at each ancestor
and at the folder itself, from the top down (`/p`, `/p/listo`,
`/p/listo/web`), and attaches to the first one it finds. The session starts
in the matching folder: `/work/listo/web` for the VM rooted at `/p/listo`.
If none runs, the call starts a new VM rooted at its own folder.

- "Running" means its `supervisor.lock` is held. The run folder also records
  its root path; a call checks it, so a hash collision cannot attach it to
  the wrong VM.
- The start folder is computed on the host from resolved paths, so it is
  always inside the root. The guest entry still refuses an absolute path or
  any `..` part.
- A VM can start in a subfolder while none runs above it. A later call in
  the parent then finds no VM at or above itself and starts its own; the two
  VMs overlap, as parallel VMs on one folder do today, each with its own
  omnigent state. Calls below both then pick the parent's VM, the root-most.
- A stopped ancestor does not count: its state folder is not reused for a
  call in a subfolder.

### Parts

1. **Supervisor** (new, `qemu/workspace_vm.py supervise`). One per running
   workspace VM, detached from any terminal. It seeds the state folder if
   needed, starts the proxy, virtiofsd and QEMU as `sandbox.py` does today,
   waits for the guest to report ready, then waits for the last client to
   leave and powers the VM off.
2. **Client** (`qemu/workspace_vm.py attach`, called by `sandbox-run.sh`).
   Each `,omnigent-sandbox.sh` call is a client, the first one included. It
   starts the supervisor if none runs, then opens one SSH session into the
   VM and returns that session's exit status.
3. **Guest setup** (`qemu/sandbox_guest.py`, split). Boot does what
   `session()` does today up to the command: mounts, state links, transparent
   egress, `/work` bind mount, hostname, and also SSH keys. It then writes
   the session environment to `/run/llm-sandbox/session.json` and reports
   ready. It does not start a command and does not power off on its own.
4. **Session entry** (new, `qemu/sandbox_enter.py`, run by `sshd` as uid
   1000). Loads the session environment, enters the working folder plus the
   call's relative path, and `exec`s the requested command (`omnigent run`
   by default).

### Locks (run folder)

Three files, all `flock`:

- `supervisor.lock`: the supervisor holds it exclusively for its whole life.
  If a client can lock it, no supervisor runs.
- `start.lock`: clients hold it exclusively while they check for and start a
  supervisor. The supervisor never takes it, so there is no lock-order
  deadlock.
- `clients.lock`: each client holds a shared lock for as long as its SSH
  session runs. The kernel drops it when the client exits or crashes, so the
  count cannot go stale.

Client steps:

1. Find the root: the root-most running VM at or above the call's folder,
   else the call's own folder.
2. Lock that root's `start.lock` (blocking).
3. Try a shared lock on `clients.lock` without blocking. If that fails, a
   supervisor holds it exclusively and is shutting down: unlock
   `start.lock`, wait on `supervisor.lock` (blocking) until it exits, then
   go back to step 1. The root may now be a different folder.
4. If `supervisor.lock` is free and the root is an ancestor, that VM stopped
   between steps 1 and 2: unlock and go back to step 1. If the root is the
   call's own folder, start a supervisor and wait for its ready message on a
   pipe (or its failure message, which the client prints).
5. Unlock `start.lock`. Run SSH. Exit with SSH's status.

Supervisor steps, after the VM is ready:

1. Block on an exclusive lock on `clients.lock`. It succeeds only when no
   client holds a shared lock. The first client took its shared lock before
   it started the supervisor, so this cannot succeed before any client came.
2. From then on, new clients fail step 2 and wait for this supervisor to
   exit. Power the guest off, wait for QEMU, stop the helpers, release
   `supervisor.lock`.

No step waits on a timer. Boot and shutdown end on guest-reported states,
which `sandbox.py` already watches (`ready` and the exit report).

### SSH

- Per run, the supervisor makes a client key pair and a host key pair in the
  run folder. The seed disk carries the client public key (for uid 1000's
  `authorized_keys`) and the host private key. The client pins the host key
  with its own `known_hosts`; strict checking stays on.
- Guest `sshd`: key login only, uid 1000 only, no forwarding of agents, X11,
  ports or streams; `ForceCommand` runs `sandbox-enter`. As built: a
  complete config file of its own (`/etc/ssh/llm-sandbox/sshd_config`), run
  per connection by the guest's own units `llm-sandbox-ssh.socket`
  (`ListenStream=vsock::22`, `Accept=yes`) and `llm-sandbox-ssh@.service`
  (`sshd -i -f ...`), started after boot. Not the systemd-ssh-generator
  socket: it may bind before the vsock driver loads, and it runs Fedora's
  `sshd@.service`, whose command line sets `AuthorizedKeysFile`. Guest setup
  stops `sshd-vsock.socket` so the port is free.
- Client command, independent of the operator's SSH config (as built):
  `ssh -F /dev/null -i KEY -o IdentitiesOnly=yes -o UserKnownHostsFile=KH
  -o StrictHostKeyChecking=yes -o HostKeyAlias=llm-sandbox -o BatchMode=yes
  -o ProxyCommand='python3 workspace_vm.py ssh-proxy CID'
  -o ProxyUseFdpass=yes -tt fedora@workspace-vm -- 'RELPATH ARGS...'`.
  The proxy connects AF_VSOCK to the CID and hands ssh the socket, so the
  host needs no `systemd-ssh-proxy`. `-tt` only when standard input is a
  terminal, else `-T`.
- Real terminals per session: resize and Ctrl-C work with no polling. The
  `terminal.json` path stays for every other agent.

### vsock CID

As built: the supervisor opens `/dev/vhost-vsock` and sets the CID on that
descriptor (`VHOST_VSOCK_SET_GUEST_CID`); the kernel refuses a CID another
descriptor holds, so reserving and checking are one step, with no race and
no QEMU restart. It starts from a value derived from the run folder's hash
(range 3 to 2^31) and tries the next on `EADDRINUSE`. QEMU gets the
descriptor: `-device vhost-vsock-pci,guest-cid=N,vhostfd=FD`. The CID goes
to `vm.json` in the run folder for clients.

### Seeding a workspace state folder

When the folder has no `config.yaml`, the client that starts the supervisor
seeds it (as built: `prepare_state` in `workspace_vm.py`, which keeps
omnigent knowledge out of `sandbox.py`), under the same lock the sandbox
takes on the folder; a folder in use is not seeded:

- `auth_tokens.json` (mode 0600): the newest by modification time among the
  shared folder and every workspace folder.
- `config.yaml`: that same source's file without its top-level `host:` block,
  written last by a temporary file and a rename. A crash part-way leaves a
  folder that seeds again. The host has no PyYAML, so the block goes as text:
  from `host:` at column 0 to the next line at column 0, the shape
  `yaml.safe_dump` writes. Tests pin it.
- No source: the folder starts logged out; log in inside the VM once.

The seed only fills new folders. An existing folder keeps its own login and
identity.

### Launcher (`sandbox-run.sh`)

For `AGENT=omnigent`:

- Default: hand the mounts, environment and command to
  `workspace_vm.py attach` instead of `sandbox.py`. The omnigent mount source
  becomes the workspace state folder.
- `--shell`: attach a `zsh` session to the same VM.
- `--check` and `SANDBOX_BATCH=1`: one-shot VM as today, on the workspace
  state folder and hostname (`workspace_vm.py once`). If the workspace VM
  runs, the state lock stops it with the existing "already in use" message.
- `SANDBOX_OMNIGENT_VM=single`: today's behaviour, one VM per call on the
  shared folder. This is the rollback path.

`,llm-sandbox.sh` with `SANDBOX_LLM_AGENTS=omnigent` keeps the shared folder
and one VM per call.

### Settings from later calls

The first call fixes the VM: memory, CPUs, allowlist, MCP ports, image. A
later call whose settings differ prints one line naming them and attaches
anyway. Restart the workspace's sessions to apply new settings or a new
image.

## What changes for the operator

- **A second channel to the host.** The vsock device carries the SSH
  sessions, but vsock is two-way: the guest can open connections to any host
  process listening on AF_VSOCK (CID 2 or any CID), on any port, without the
  proxy. Guests cannot reach each other; the kernel routes guest traffic only
  to the host. Most desktops listen on no vsock port (`ss --vsock
  --listening` on the host shows any). There is no unprivileged way to filter
  vsock on the host. `SANDBOX_OMNIGENT_VM=single` has no vsock device. A
  transport the guest cannot dial out on (a virtio-serial port carrying one
  multiplexed SSH connection) would close this, at the cost of a long-lived
  SSH master in the supervisor; not built.
  Decision 2026-12-14: keep vsock. The operator's host listens on no vsock
  port (`ss --vsock --listening` empty). Revisit if a host service starts
  listening on vsock (another VM manager, `systemd-ssh-generator` on the
  host, a guest agent bridge).

- Sessions in one workspace share one VM: `/tmp`, processes and packages
  installed during the VM's life. They already shared `/workspace`.
- Proxy decisions for all sessions go to one log, in the supervisor's run
  artifacts.
- The old host `sandbox` stays on the server until removed in the web UI.

## Failure handling

- Supervisor fails before ready: it writes the error to the pipe and its log;
  the waiting client prints both and exits non-zero. The next client starts
  fresh.
- Supervisor or QEMU dies while sessions run: their SSH sessions end with an
  error; `supervisor.lock` is free, so the next call starts a new VM. QEMU,
  virtiofsd and the proxy get `PR_SET_PDEATHSIG` so they do not outlive the
  supervisor.
- A client's SSH session fails: that client exits non-zero; others go on.
- `hostname` fails in the guest: warn and go on; the host is then named
  `sandbox`.
- Seed source unreadable or malformed: empty seed, one line saying the
  folder starts logged out.

## Files

- `qemu/workspace_vm.py` (new): names, locks, supervisor, client, seeding.
- `qemu/sandbox.py`: split VM start and wait into functions the supervisor
  reuses; vsock device in `qemu_command`; SSH keys and hostname in the seed.
- `qemu/sandbox_guest.py`: setup-only mode (SSH, hostname, no command, no
  power-off); one-shot mode unchanged.
- `qemu/sandbox_enter.py` (new): guest session entry.
- `qemu/sandbox.py` options as built: `--serve RUN_DIR`, `--status-fd N`,
  `--hostname NAME` (set through cloud-init meta-data).
- `qemu/guest_verify.py`: under `--check`, hostname equals the slug.
- `sandbox-run.sh`: omnigent attach path, `SANDBOX_OMNIGENT_VM=single`.
- `install.sh`: install the new files.
- `README.md`: omnigent paragraph and runtime controls.
- Tests: `qemu/test_workspace_vm.py` (new), `qemu/test_sandbox.py`,
  `qemu/test_runtime.py`, `tests/test_runner.py`.

## Unit tests

- Names: `listo` → `listo`; `My App!` → `my-app`; `---` → `project`; long
  names cut to 40; two paths with one folder name get different state
  folders and the same hostname.
- Root choice, with fake running VMs: none → own folder; parent runs →
  parent, relative path `web`; parent and grandparent run → grandparent;
  only a sibling or a child runs → own folder; a run folder whose recorded
  root differs → ignored; a symlinked call folder resolves before the search.
- Guest entry refuses `/x`, `..`, `a/../b`; accepts `.` and `web/src`.
- Locks, with the supervisor and SSH replaced by test doubles:
  - first client starts one supervisor; a second client attaches to it and
    does not start another;
  - two first clients at once start exactly one supervisor;
  - the supervisor gets its exclusive lock only after both clients exit;
  - a client that arrives while the supervisor shuts down waits for it to
    exit, then searches again;
  - a client in a subfolder whose parent VM stops between search and lock
    searches again and starts its own;
  - a client killed with SIGKILL still counts as gone.
- Seeding: new folder gets tokens (0600) and `config.yaml` without `host:`;
  existing folder untouched; tokens but no `config.yaml` seeds again; newest
  tokens win; `server:` before and after the `host:` block survives.
- QEMU argv: vsock device with the CID; one-shot runs have none.
- Launcher dry run: omnigent goes to `attach`; `--check` and batch go to
  `sandbox.py`; `SANDBOX_OMNIGENT_VM=single` sends the shared folder to
  `sandbox.py`; other agents unchanged.

## Checked in the build environment (2026-12-14)

- CID reservation against a real `/dev/vhost-vsock`: a second reservation of
  the same CID gets the next one; closing frees it.
- The real `ssh` client with `ssh_argv`'s options against a real `sshd`
  running `SSHD_CONFIG`: key login works; a wrong pinned host key is refused.
  The fd handoff (`ProxyUseFdpass`) works with TCP in place of vsock.
- `sandbox-enter` with the exact line `ssh_argv` sends: right folder (with a
  space), session environment, client `TERM`/`LANG`, quoted arguments, exit
  status; `../..` refused.
- `systemd-analyze verify` accepts both guest units.
- Not checked: a real guest (boot, vsock transport, sshd as root under
  systemd and SELinux). The build VM's SELinux refused the non-root test
  sshd's shell start, which a root sshd in the guest does not hit.

## Review fixes (2026-12-14)

- The stop request goes into the guest-writable report folder by atomic
  replacement (`runtime_support.replace_file`), never through a planted link.
- Seeding writes through unguessable temporary names and `os.replace`, and
  reads sources with `O_NOFOLLOW`: a planted link in any state folder is
  neither followed when writing nor copied when reading. A source with a
  planted link is no source.
- After taking the locks, a client checks the running VM's recorded root
  and refuses to join a VM rooted elsewhere (hash collision guard).
- The proxy also gets `PR_SET_PDEATHSIG` under a supervisor.
- The supervisor keeps the client's working folder, so relative paths in
  the runtime options stay valid.
- `--check` gains `transparent_listed_reached`, a required positive control:
  a TLS handshake with the first allowlisted name through the relay.
- The vsock channel to the host is documented (README, both plans).

## Local test

Unit tests: `python3 -B -m unittest discover -s qemu -v` and, from `tests/`,
`python3 -B -m unittest discover -s . -v`.

On the host, after `sh install.sh`:

1. `~/projects/listo`, terminal A: `,omnigent-sandbox.sh --shell`. It boots.
   `hostname` prints `listo`; `pwd` prints `/work/listo`;
   `systemctl status llm-sandbox-ssh.socket` is active (no image rebuild needed).
2. Terminal B, same folder: `,omnigent-sandbox.sh --shell`. It attaches with
   no boot. `ps -e | grep zsh` shows both sessions.
3. In A and B: `omnigent run`. The web UI shows one host `listo`, logged in,
   with both sessions.
4. Exit A; B keeps working. Exit B; the VM powers off
   (`pgrep -f 'qemu-system.*listo'` prints nothing).
5. In another project, at the same time as one in `listo`:
   `,omnigent-sandbox.sh`. A second VM and host start, logged in.
6. `cd web && ,omnigent-sandbox.sh --shell` in terminal C, while A runs.
   It attaches to A's VM with no boot; `pwd` prints `/work/listo/web`;
   `hostname` prints `listo`. Exit C.
7. With nothing running, `,omnigent-sandbox.sh --shell` in `listo/web`: it
   boots a VM; `hostname` prints `web`, `pwd` prints `/work/web`.
8. Start in A, then `kill -9` its launcher from a third terminal; B keeps
   working; exiting B still powers the VM off.
9. Resize terminal B; Ctrl-C a running command in B.
10. Rollback: `SANDBOX_OMNIGENT_VM=single ,omnigent-sandbox.sh` boots one VM
   on the shared folder as before.
