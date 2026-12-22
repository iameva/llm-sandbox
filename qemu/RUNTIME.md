# QEMU runtime

See [runtime controls](../README.md#qemu-runtime-controls).

`,sandbox-image` keeps the image selection in `~/.config/llm-sandbox/qemu.json`, and `SANDBOX_QEMU_DISK` overrides it for one run. The builder publishes a read-only `agents.qcow2` after its structure check, SHA-256 digest and manifest. The launcher rejects any base image with owner, group or other write permission; it does not rehash the image on every launch. File permissions prevent accidental writes, but do not prove provenance or stop the owner from changing permissions.

The current directory becomes /workspace except for Omnigent, which uses the selected workspace root. Two Codex commands can run concurrently in the same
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
`,omni --check` starts the Codex app-server through the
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

The runtime creates one qcow2 overlay per VM, backed by the selected image.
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

