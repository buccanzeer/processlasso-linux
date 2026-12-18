# Shared settings and runtime

PLL-STATUS-001 provides a Rust settings daemon with one process, hardware, and game-session polling
owner. The Python desktop and launcher use this shared runtime. Sampling continues while
all clients are disconnected. On CachyOS, `bash install-shared.sh` builds and installs the shared
package from an ordinary local account, then requests interactive administrator authentication for
system changes. The invoking account is enrolled by default; additional accounts use the explicit
`--enroll ACCOUNT` operation.

Each enrolled UID has an independent, revisioned account scope. Steam uses
`processlasso-linux-game %command%`.
The daemon's shared Game Mode scope exposes only the public `ccd_preference`. Profiles, wrappers,
and environment assignments belong to the authenticated account's private scope. The daemon treats
environment values as opaque strings and never publishes them in shared snapshots. It does not seed
account settings from shared legacy data. When opening old shared settings, it preserves legacy game
fields in a neighboring `.legacy-game-mode.json` archive before removing them from shared snapshots.
That archive retains the old document shape with fields nested under `settings.game_mode`, while
`migrate --account --file` expects a top-level `game_mode` object. An administrator must extract the
archived game mode into an account-private file for an account to review and import it; no automatic
import occurs. Keep the archive private because older daemon versions may serve its old shared values.

## Shared package lifecycle

Run `bash install-shared.sh` from the source checkout as an ordinary local account. The command
requires Rust/Cargo, Python 3 with `psutil` and `PyQt6`, systemd, sudo, and access to a local
administrator who can enter the password interactively. It builds and stages as the caller and
uses sudo for the package transaction. For an upgrade from the per-user runtime, quit the old desktop and stop its user service first.
The installer checks known processes and configured entrypoints and reports any running backend or
entrypoint that could bypass the shared launchers. Put any independently maintained copies of the
old backend out of service before switching.

The invoking account is enrolled during installation. Enroll another existing local account with
`bash install-shared.sh --enroll ACCOUNT`. After enrollment, that account must start a fresh login
session to receive the supplementary socket-group membership. Verify managed package digests,
socket ownership, and an authenticated read-only request as the installed account with
`bash install-shared.sh --verify`. Re-run `bash install-shared.sh` to build and install an update.

On the managed two-account workstation, use `bash scripts/install-workstation-shared.sh` to
install or update the shared package and the account bridges. When the shared daemon and scheduler
helper are already installed, `bash scripts/install-workstation-shared.sh --repair-bridges`
refreshes only the workstation launch routes. Restart each desktop from its own session so the
daemon can match the full `processlasso-linux` name, then run the workstation script with
`--verify`. Its `--rollback` option restores the prior managed package generation.

Use `bash install-shared.sh --rollback` to restore the saved prior package generation, or to undo
an incomplete first installation. Use `bash install-shared.sh --uninstall` to remove the managed
package. Uninstall preserves account settings, runtime ledgers, and the service identity that
owns the saved state. Before removing the package, uninstall checks same-boot recovery ledgers. Nonempty restoration debt, malformed or unreadable
state, and unknown recovery files block removal. The installer retains the fence and recovery
metadata and restarts previously active shared units when possible, so the shared runtime can
reconcile the state; retry removal after reboot when the relevant ledgers are boot-local and no
longer carry current-boot debt. The installer leaves the marker in place so older
workstation bridges cannot reactivate the retired backend after removal.

The package lifecycle was exercised in a networkless systemd guest with synthetic accounts. The
check covered install, separate enrollment, upgrade, rollback, refusal while a legacy backend was
active, recovery-data refusal, and uninstall with settings preserved.

## Settings protocol

The daemon accepts newline-delimited JSON version 1 on a local Unix socket. Each request is one
JSON object followed by `\n`, with `version: 1` and a `type` selecting the request. Settings use
`get`, `subscribe`, and `patch`. The runtime also accepts `get_runtime`, `subscribe_runtime`,
`register_game`, `signal_process`, `renice_process`, `set_process_affinity`, and
`set_process_ionice`.
Requests are limited to 1 MiB excluding the newline. Responses are newline-delimited JSON and
include a version and response type. Unsupported versions, malformed requests, oversized input,
and unauthorized peers receive protocol errors.

The daemon obtains the peer UID from `SO_PEERCRED`. The systemd service authorizes UIDs from the
local enrollment group. In a development invocation, authorize UIDs with repeated `--allow-uid UID`
options and provide `--socket PATH` and `--state PATH`. The development socket has mode `0660`.

Settings requests without `scope` use the shared document. Add `"scope":"account"` to `get`,
`patch`, or `subscribe` to use the authenticated account's private `game_mode` document and
revision. Shared `game_mode` accepts the machine-wide `ccd_preference` field.

`get` returns the current settings snapshot. `subscribe` first registers a bounded event queue and
then returns a snapshot taken under the settings lock. Later successful patches are delivered in
revision order while the subscriber remains connected. Settings and runtime subscriptions share a
limit of 24. The daemon admits at most 32 active connections, leaving eight simultaneous
connections for ordinary requests. Each settings queue holds 16 events. If it fills, that subscriber
is disconnected to keep commits responsive. The client reconnects and requests a fresh snapshot to
catch up. Subscription connections send events, and a client sends a new request on another
connection.

A `patch` supplies `base_revision` and a map of top-level `changes`. The daemon validates supplied
sections and replaces each supplied top-level section. A matching revision is persisted before the
live revision changes and before subscribers receive the commit. A stale revision returns a
conflict with current settings. Invalid changes or a persistence error before rename leave the live
revision unchanged. The supported section names are `process_policies`, `features`, `cpu`,
`probalance`, `monitor`, `game_mode`, and `scheduler`. The daemon checks section and recognized
field types and retains extensions within known sections. Scheduler preferences accept `cache`,
`frequency`, or `null`; invalid preference values are rejected before persistence.

Settings are stored as version-1 JSON with a monotonically increasing revision. Writes use a
same-directory temporary file, mode `0600`, file synchronization, rename, and parent-directory
synchronization. If an error occurs after rename, the on-disk replacement may already be visible
while crash durability is uncertain. The daemon freezes further patches with
`persistence_uncertain` and requires a restart. Restart reloads and validates whichever state is
present. A lock file prevents a second daemon from owning the same state path.

The daemon binds the requested socket path without deleting an existing path. For local development,
an operator must inspect and remove a verified stale socket before starting again. Systemd owns
the system service socket across daemon restarts.

## Runtime protocol and Python client

The `get_runtime` request returns the current complete runtime frame immediately. The
`subscribe_runtime` request returns the current frame and then later publications. Runtime and
settings streams use the same 24-slot subscription budget. Runtime frames are latest-only: each
client observes the most recently published complete generation and can skip intervening ones.
Reconnecting starts with the daemon's current frame. A generation that exceeds the 1 MiB frame
limit returns `runtime_too_large`.

Each frame includes a random daemon `instance` identifier, a `generation` starting at 1 for that
instance, the settings revision used for the polling attempt, `processes`, `hardware`, and public
`games`. The daemon
creates the initial frame before accepting connections. It publishes another generation per monitor
polling interval, including when a source is unavailable. A new daemon start uses a new instance ID.
Clients use the pair of instance and generation to distinguish restarts from skipped samples.

The process sampler returns `processes: null` when global `/proc` enumeration fails and an empty
array when enumeration succeeds but no process records are readable. It skips unreadable or invalid
per-process records and uses PID plus kernel start-time ticks as process identity. Records include
parent PID, `comm`, the four Linux UID values, nice value, RSS bytes, and CPU percentage. A new
identity starts with zero CPU. Successful samples replace the CPU baseline map.

Use `get_threads` with the runtime `instance`, `pid` and `start_time_ticks` for read-only details
of a process in the latest shared sample. The daemon verifies the live leader identity and owner
before and after reading its task directory. This request uses a separate bounded reply and leaves
the runtime subscription and policy sampling unchanged. A stale or unreadable group returns
`threads_unavailable`. The `threads` reply contains a `threads` array and `complete`, which is false
if an entry was skipped or the list reached the 1 MiB frame budget. Each row carries `tid`,
`start_time_ticks`, `comm`, cumulative `cpu_seconds`, `nice`, and nullable `affinity` and `ionice`
(class and level). Thread names and metrics have the same shared visibility as process metrics.
No account settings or process control requests are involved.

The `hardware` object reports per-CPU percentages, per-CPU current frequencies in MHz,
system RAM, and device-level DRM GPU metrics.
These sources are independent: unavailable CPU, RAM, or GPU data is `null` while available siblings
remain present. CPU percentages use Linux CPU IDs as vector indices, with null entries for CPUs that
lack a delta baseline. `cpu_mhz` uses the same indices for each CPU's frequency read from its
cpufreq `scaling_cur_freq` attribute, with null when that attribute is missing, unreadable, or
above 10 GHz; null is not zero. RAM usage is `MemTotal - MemAvailable`, in bytes. GPU entries identify DRM
devices and may have null utilization or memory counters when a driver attribute is unavailable.
GPU readings use DRM sysfs and the optional NVIDIA Management Library (`libnvidia-ml.so.1`). The
daemon loads NVML once. It uses the PCI address to merge the two sources, prefers available NVIDIA
readings for the same card, and keeps DRM values for missing counters. This also lets the daemon
show NVIDIA cards without a DRM card entry. Missing driver access leaves the available DRM, CPU,
and RAM samples intact. The desktop reads these device-level values from the shared frame.
[NVIDIA NVML reference](https://docs.nvidia.com/deploy/nvml-api/latest/nvml-api-reference.html)

The daemon also reads NVIDIA framebuffer bytes and GPU shader utilization per process when
the driver provides them. It joins driver PIDs only when the adjacent process scans report the
same PID and kernel start time. Historical utilization is restricted to samples recorded after
the preceding process scan. The process table leaves unavailable counters blank. For DRM,
per-process observations come from `amdgpu`, `i915`, or `xe` fdinfo for exact live process
lifetimes. DRM process readings are optional and independent of NVML; the supported DRM and NVML
driver sets do not overlap. [NVIDIA process queries](https://docs.nvidia.com/deploy/nvml-api/620/api/group__nvmlDeviceQueries.html)

DRM requests use the authenticated scheduler helper and a worker that permanently drops to the
target account before reading `/proc/PID/fdinfo`. The helper validates the enrolled UID and exact
PID/start-time identity, and the worker checks pidfd liveness plus all four process UID values
before and after the scan. The runtime selects only non-root, non-zombie processes whose four UID
values match and whose UID is enrolled. It requests at most 32 identities for one UID at a time,
rotating through discovered processes and recently observed clients; a busy helper can defer a
request. DRM results older than twice the current monitor interval are discarded. Each accepted
PID observation carries its own `CLOCK_MONOTONIC` timestamp, used to calculate engine-counter
intervals independently of other PIDs' scan times. Missing, unreadable, oversized, or incomplete
observations leave that process's DRM metrics unavailable.

The monitor interval uses the first configured key from `interval_ms`,
`process_scan_interval_ms`, `display_refresh_interval_ms`, and `rule_enforce_interval_ms`. Values are
interpreted as milliseconds, clamped to 500–10000 ms, and default to 1000 ms. A committed settings
edit that changes the effective interval wakes the polling owner so the new cadence applies without
waiting for the previous interval to expire. The polling owner receives each accepted revision and
its effective cadence together. Polling continues during settings disk I/O.

`DaemonClient.get_runtime()` returns a `RuntimeSnapshot`. `DaemonClient.subscribe_runtime()` is a
context manager yielding an iterator and an interrupt callback. Its iterator starts with the current
snapshot and yields later available frames, while the callback unblocks an idle read. The data types
`DaemonProcess`, `DaemonHardware`, `DaemonRam`, and `DaemonGpu` represent process and hardware
records. `get_settings()`, `patch_settings()`, and `subscribe_settings()` provide the corresponding
settings operations. The client validates server UID (root by default), protocol versions, frame
sizes, and payload types before exposing values.

## Game registration and recovery

`register_game` accepts a launcher-supplied name and returns `game_registered` with a random session
ID and 256-bit marker token. The reply is private to the calling launcher. Keep the token within
that account for its inherited `PROCESS_LASSO_GAME_SESSION` environment marker. The token and
process membership list are not included in runtime frames. `DaemonClient.register_game(name)`
returns a `GameRegistration` containing the ID and token. Public `games` entries expose only `id`,
`owner_uid`, `root_pid`, and `name`. Repeated registration of the same process lifetime returns
its existing ID and token.

The daemon binds each request to the UID and PID reported by `SO_PEERCRED`. Registration also needs
`SO_PEERPIDFD`, available on Linux 6.5 and newer, to hold the original connection peer while the
single runtime owner verifies its live process identity. Registration requires this descriptor and
returns an error when it is unavailable. The runtime admits up to 16 pending registration commands.
Each request has a two-second deadline. [Linux networking maintainer overview](https://people.kernel.org/kuba/netdev-in-2023)

The socket handler validates framing and credentials, while the polling owner performs process
checks and persists the registry change before delivering the private reply.

Session state is stored beside the configured settings path with the `.sessions` suffix. Its
versioned ledger is private and boot-scoped. A restart on the same kernel boot loads recorded root
and member identities, removes owners no longer enrolled, then reconciles from a process scan before
publishing the initial runtime frame. A different boot ID starts with empty session membership.
Failure of the global process scan preserves saved membership for a later scan. The daemon checks
known PIDs omitted by a scan before removing them. When an exit remains unconfirmed, the daemon
retains the session and reports `games_verified: false`. A failed registry save also makes game
status unverified. If a file replacement succeeds and directory synchronization fails, the daemon
freezes registry mutations and reloads the available recovery data at restart.

Process identity uses PID plus kernel start-time ticks. All four real, effective, saved, and
filesystem UIDs must match the session owner. A zombie contributes no active membership, though a
known zombie parent can link a surviving child. An exact root identity or a live same-owner process
carrying the marker can seed recovery. The traversal checks parent IDs and start times. Previously
established members can remain tracked through reparenting. The marker probe reads only the inherited marker from
`/proc/PID/environ`, with a bounded read and lifetime/UID checks before and after access. Marker data
and unrelated environment entries remain private. Verified process rows that are game members carry
`in_game: true`. The runtime reports membership for the sampled lifetime without publishing
marker tokens or linking processes to private profile data.

## Scheduler status and control

The runtime frame includes `scheduler` with a state, the most recently reconciled settings revision,
and `observed_preference`. The latter reports the last successfully observed mode, or `null` before
an observation is available. States are `disabled`, `waiting_for_games`, `applied`, `unavailable`,
and `error`.
An unverified game scan leaves scheduler ownership intact. A newly authenticated live launcher
can establish active game demand before the next scan. The scheduler observes aggregate registered game
activity, independent of connected clients. Defaults enable scheduler hints, select `cache` for
games, and leave the normal preference unset.

Scheduler reconciliation supports typed `cache` and `frequency` preferences. On the first active
game, it records the observed preference as the boot-local original. It applies the configured game
target while games are active, then uses the latest normal target when the last game exits. If no
target is configured for a transition, it restores the captured original. The daemon stores this
intent in a private atomic ledger. It saves
intent before each scheduler change and retains it when an operation fails, allowing later polls to
retry. Scheduler setting or verified game-demand changes trigger prompt reconciliation. Unchanged
successful demand is checked at most once per 10 seconds for external mode drift, independently of
the faster process sampling cadence. Failures remain eligible for retry on the next polling attempt.
A ledger from another boot is discarded. If directory synchronization fails after replacement, the
controller retries directory synchronization and reloads the ledger before further mutations.

The Linux backend only discovers the AMD X3D mode control through the fixed kernel sysfs driver and
requires an asymmetric L3 cache topology. It rejects ambiguous devices, symlink control attributes,
unknown modes, and non-sysfs control files. Writes use only the typed `cache` and `frequency` values
and verify the resulting mode. The backend is opt-in at daemon startup through
`--enable-scheduler-control`. The daemon defaults to `disabled`.

The daemon runs under the dedicated non-root `processlasso-linux` service account, with no login,
home directory, or sudo access. The daemon socket is fixed at
`/run/processlasso-linux/daemon.sock`. Systemd creates it as root-owned, with group
`processlasso-users` and mode `0660`. The daemon adopts that listener and snapshots members of the
root-managed local `processlasso-users` group when it starts. Add or remove an account through the
normal local group administration process, then restart the daemon so its UID enrollment snapshot
refreshes. The socket unit owns the endpoint and remains available across daemon restarts. The daemon's device
policy permits the NVIDIA frontend character-device group for NVML queries where the installed
driver exposes it. On other hosts the DRM sampler reads sysfs. This device permission belongs to
the non-root daemon service. [systemd DeviceAllow](https://www.freedesktop.org/software/systemd/man/latest/systemd.resource-control.html#DeviceAllow=)

The daemon requests scheduler writes through the root helper at the fixed
`/run/processlasso-linux/scheduler.sock` socket. The helper accepts requests only from the configured
daemon UID, and the daemon authenticates the helper as root. Systemd owns its listening socket.

The daemon's `--runtime-state-dir DIR` option selects boot-local `sessions.json`, `scheduler.json`,
`manual-overrides.json`, `affinity-policy.json`, `nice-policy.json`, and `io-policy.json` ledgers beneath an existing
directory. Without the option, development startup keeps the current sibling-file locations derived
from `--state`. The service stores durable settings
under `/var/lib/processlasso-linux` and boot-local ledgers under `/run/processlasso-linux/state`.
`RuntimeDirectoryPreserve=yes` retains runtime state across daemon stops and starts in the same boot.
The daemon uses the runtime directory supplied by systemd and does not create it. [systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#RuntimeDirectoryPreserve=)

## Planned process policies

The shared process table shows the daemon's proposed CPU affinity, niceness, and I/O priority for
eligible processes. The daemon compiles saved exact-name rules from the committed revision and
resolves later rule values independently for each field. Default affinity applies as a proposal
when a process has no explicit affinity rule and the daemon can verify that it is outside a game
session. A manual change suppresses the corresponding planned field for that process lifetime.
The system daemon applies saved affinity, nice, and I/O priority rules.

Matching uses the Linux task name and, where available, the executable basename for Wine or names
truncated by Linux. The daemon reads the bounded first argument to derive that basename for a new
process identity or changed task name. The runtime frame carries only the basename. If a large
set of policy descriptions exceeds the runtime frame limit, the frame retains the process readings
and leaves out the optional policy and executable-name details.

## Automatic I/O priority

An enrolled account can save or edit an exact-name I/O rule in shared settings. After each
successful process scan with current settings, the automatic worker visits at most one eligible
process lifetime, rotating through matching processes and processes with recovery state. It observes
at most 64 owned task entries for
that process per pass and sends no more than 64 conditional thread writes in one helper batch. A
cursor resumes large thread groups on later passes. When a scan page is incomplete, a separate
bounded ledger page checks up to 64 tracked thread lifetimes for confirmed exit, so unresolved
recovery is retained without treating an unseen thread as dead. Other process lifetimes are handled
on later passes. Best-effort uses level 4 when a rule omits
the level; default and idle use level 0. Real-time targets and observed real-time values are left
untouched because the credential-dropped worker cannot reliably restore them. Unavailable thread
controls defer reconciliation, and incomplete scans do not prove that an unseen thread exited.
[ionice defaults](https://github.com/util-linux/util-linux/blob/master/schedutils/ionice.1.adoc)
[Linux I/O priority permissions](https://man7.org/linux/man-pages/man2/ioprio_set.2.html)

Before a conditional write reaches the helper, the private boot-local ledger atomically records
that thread's owner, process and thread lifetimes, original value, expected value, and target value.
A rule edit keeps the original while the observed value remains owned. If an external mask is seen
at a rule edit, it becomes the new baseline. When a rule ends, the daemon
restores the original only while the live value still matches its journaled expected or target value.
It does not restore over a third-party value; drift under an unchanged effective target suppresses
that rule for the affected thread until the effective I/O rule changes. A later rule change permits
reconciliation again. Fresh observations resolve pending writes after daemon restart or a lost helper
reply, while complete scans and exact thread-liveness checks retire confirmed exits.

The helper authenticates the daemon UID and verifies enrollment for the target account. Its child
permanently drops to that account's user and group IDs; the kernel's ordinary permission checks
still govern writes and restoration, and the helper has no root-credential retry. It checks the
leader and each listed thread's start time and all four Linux UID fields, compares the current raw
priority with the expected value,
then writes and reads back the target. It does not discover threads in a conditional batch. The
helper attempts independent entries and reports an aggregate partial result if any error occurs
after one or more successful writes, including a failed readback on a written thread. The ledger
remains available for reconciliation from the next fresh observation. If the I/O ledger file
is absent, the daemon starts with an empty ledger; an unreadable or invalid file prevents automatic
writes. A failed save prevents the corresponding helper request, and an ambiguous post-rename save
freezes later ledger changes until daemon restart and state reload. An unavailable or uncertain
manual override ledger also prevents automatic writes. A manual I/O claim relinquishes automatic
recovery for that process lifetime without restoring the saved value.

This per-thread model has kernel limits. Linux can share an I/O context between tasks created with
`CLONE_IO`, so changing one TID can affect another task sharing that context. A child can also
inherit I/O priority at fork. The daemon tracks only thread lifetimes it observes and journals; it
does not infer ownership of a value inherited by an untracked task. Concurrent setters can race the
helper's expected-value comparison, so conditional updates are not atomic with external changes.
[Linux I/O context and inheritance](https://man7.org/linux/man-pages/man2/ioprio_set.2.html)

## Automatic affinity

The system daemon applies saved exact-name affinity rules for enrolled accounts. Each process
lifetime and thread has its own boot-local original mask. The affinity ledger preserves the original
mask, including offline CPU bits, while comparisons and writes use the currently online mask. Offline
original CPUs remain recovery debt until they return online. The ledger saves original, expected,
and target masks before submitting a conditional helper request. A missing ledger file
starts empty; unreadable or invalid state disables automatic affinity writes without disabling a
valid I/O ledger. Uncertain post-rename persistence freezes affinity-ledger changes until restart
and reload.

An **Always** affinity is an online CPU boundary. For each thread, an already narrower mask inside
the boundary is preserved. A mask outside the boundary is intersected with it; when there is no
intersection, the full boundary is used. External drift is corrected at most ten times for an
unchanged configured Always rule, then that thread is suppressed until the configured rule changes.
A changed rule starts a new baseline from the current observed mask when that mask is externally
owned.

A **Default** affinity writes the exact online CPU mask on process or thread discovery and when its
effective target changes. It is deferred while Game Mode is active or Game Mode membership cannot be
verified; an unavailable online CPU list also prevents a Default write. Deferred Default activity
preserves pending recovery without changing thread masks. External Default drift suppresses that
thread until the configured rule changes. An Always boundary remains independent of Game Mode
evidence. Game Mode launch affinity is still a one-time placement before exec, while
Default and Always rules are managed by the system daemon after process discovery.

The runtime visits one process lifetime per successful monitor pass and shares one bounded page of
up to 64 thread observations between affinity and I/O work. It rotates through process lifetimes
and resumes large thread groups over later passes. Conditional helper batches carry at most 64 exact
thread writes. A complete observation page or a separate exact liveness check can retire a confirmed
thread exit; unreadable affinity observations leave that thread's recovery state pending. Manual
Current affinity takes ownership for that process lifetime and discards automatic recovery without
restoring it.

The existing helper authenticates the daemon, verifies enrollment, then checks the leader and each
listed thread's exact start time and all four Linux UID fields under the target account's ordinary
credentials. It adds no target-account privilege and has no privileged fallback. A conditional write
reads the full current kernel mask and proceeds only if it matches
the journaled expected mask. The helper sets the target and verifies the full readback without
looking up additional threads. If Linux narrows the mask because of a cpuset or CPU hotplug, the
helper attempts to restore the expected mask only while that narrowed value is still present and the
thread identity remains verified. A successful set followed by narrowing or an unexpected value
still returns an incomplete result, even when the expected mask was restored. Concurrent changes
can race the comparison, so the conditional write is not atomic with other setters.

Conditional affinity uses helper kind 7. After the fixed request header, a byte length precedes an
entry count; each entry carries a TID, start time, expected and target range counts, and canonical
inclusive u16 CPU ranges. The decoder validates payload, entry, and range bounds before allocating
masks. The helper applies only the listed thread lifetimes.
[Linux CPU affinity](https://man7.org/linux/man-pages/man2/sched_setaffinity.2.html)

## Automatic niceness

The daemon applies saved absolute or offset nice rules on the same monitor pass as affinity and I/O.
Each offset is calculated from the thread's recorded original, then clamped to the configured floor
and ceiling.
The original stays with the exact thread lifetime across rule edits and daemon restart. The daemon
can recover a new thread's inherited offset baseline when the already owned threads support one
original for that target. It defers when multiple originals could explain the observed value. A missing
nice ledger starts empty; an unreadable or invalid ledger leaves automatic nice writes unavailable
until the state can be loaded safely.

Before changing a thread, the daemon saves its original, expected, and intended values in the
private boot-local journal. The helper uses the target account's ordinary credentials. For an
automatic assignment, the target's soft `RLIMIT_NICE` must allow both the assigned value and
restoration to the recorded original. If the target account lacks the soft-limit headroom for both
the requested value and restoration, the helper skips that thread and leaves its current priority
unchanged. Restoration is conditional on the live value still matching the daemon's recorded state,
and a later permissions or resource-limit change can defer restoration. The helper checks ownership
and lifetimes before the numeric write and verifies the result afterward.

When a saved nice value appears but the current value stays unchanged, inspect
`grep '^Max nice priority' /proc/PID/limits` and the daemon journal. The minimum soft limit
for the assignment and restoration is `20 - min(original, target)`. For example, changing
`-4` to `15` requires a soft limit of at least `24`. An administrator managing the account's
login or service limits can grant that value to the affected workload. Existing processes retain
their inherited limits, so verify the soft limit on a newly launched process.

Each process row may also include `probalance_status`: `throttled` or `restoring`. The daemon projects
these values only for an enrolled process leader whose current nice observation matches the same
process lifetime's owned journal state, while automatic nice reconciliation remains available and
there is no manual nice claim. `throttled` means the observed leader value confirms the journaled
temporary target above its underlying saved target or original. `restoring` means the journal records
a release toward that underlying target and the observed leader still has the temporary value. Other
rows omit the field. The desktop shows **⏸ Throttled** while the leader still has the temporary
value, including while restoration is pending. The badge reflects the leader's observed nice
state. Worker-thread status is evaluated separately inside the daemon.
[Linux target nice limit](https://kernel.googlesource.com/pub/scm/linux/kernel/git/stable/linux/+/1bce1a664ac25d37a327c433a01bc347f0a81bd6/kernel/sched/syscalls.c)

A manual nice change hands ownership back to that account for the process lifetime. The automatic
rule rebases on a genuine external change and stops correcting after ten attempts for the same
configured rule. Rule removal restores only still-owned values. Manual nice claims take precedence
and relinquish automatic ownership for that process lifetime. ProBalance uses the same nice journal
and helper, composing temporary demand over the current saved target or, when no saved rule applies,
the captured original nice value. Its demand may only increase numerical nice, up to the configured
floor, while preserving values that are already at or beyond that cap. Ending temporary demand
reverts to the saved target or original only while the journal still owns the observed value. A saved
rule edit remains authoritative during temporary demand; pending conditional restoration stays
journaled and can be retried after a denied write or daemon restart.

The `probalance` settings section defaults to enabled, a CPU threshold of 85 percent for 3
consecutive valid sample seconds, and restoration below 40 percent for 5 valid seconds. The default
nice adjustment is 10 with a floor of 15. Default case-insensitive name exemptions include `kwin`,
`plasmashell`, `systemd`, `kthreadd`, `Xorg`, and `xwayland`; a configured `exempt_patterns` list
replaces those defaults. CPU timers use exact process lifetimes and reset at daemon restart. A missing,
invalid, or discontinuous CPU interval contributes no time; high-load qualification requires a value
strictly above the high threshold and cooldown requires a value strictly below the restore threshold.

## Manual process actions

In the shared desktop's Processes tab, right-click a process owned by your account and choose
**Terminate process** or **Force kill process**. Confirm the action in the dialog. The desktop sends
the daemon `instance`, `pid`, and `start_time_ticks` from the selected sample. A `signal_process`
request accepts `terminate` or `kill` in `signal` and receives `process_signaled` on success. The
daemon authorizes the request against its current sample and the kernel-authenticated account.
The polling owner handles manual requests in order and rechecks the selected live process. A
request that expires while waiting for dispatch cannot write to the process.

Before sending a manual affinity, nice, or I/O priority change to the helper, the daemon saves a
claim for that field in its private boot-local state. It keeps the claim after success, a partial
write, or an unconfirmed result. A confirmed rejection before any write clears a newly added claim. The
claim survives daemon restart and is removed when the owning process lifetime ends. If the daemon
cannot save a claim, it refuses that change.

For each action, the privileged helper rechecks local enrollment and opens a pidfd before verifying
the live process lifetime and all four Linux UID fields. A short-lived child drops its groups,
adopts the account's UID and primary GID, clears its capabilities, and sends SIGTERM or SIGKILL
through the pidfd. The child closes inherited service sockets and has a kernel-enforced deadline
so a stopped worker cannot indefinitely stall other requests. The kernel checks ordinary signal permission at delivery. The pidfd prevents a
recycled PID from receiving the request. Processes can change their credentials after the userspace
ownership check, so kernel signal permission is the final authority at delivery.
[Linux pidfd_send_signal](https://www.kernel.org/pub/linux/docs/man-pages/book/man-pages-6.16.pdf#page=662)

Select **Change current nice** to request a one-time value from −20 through 19 for the process's
eligible threads. The same authenticated process identity is required by `renice_process`, which
accepts an integer `nice` and returns `process_reniced` after verification. The worker checks the
leader and individual thread identities and applies the request under the enrolled account's
ordinary Linux permissions. Lower numerical nice values can be refused by Linux when the target's
priority limit does not permit them. A reported partial change means some threads were updated.
An unconfirmed result can also leave some threads changed. The desktop never automatically retries
either result. [Linux setpriority](https://man7.org/linux/man-pages/man2/setpriority.2.html)

Select **Change current affinity** and enter a CPU list such as `0-3,8`. The daemon filters the
requested CPUs against the online CPU list and rejects a request with no online CPUs. The helper
verifies the resulting mask for each eligible thread. A target's cpuset can constrain the mask
further. The protocol accepts `cpulist` in `set_process_affinity` and returns
`process_affinity_set` after verification. A partial result means some threads changed before an
error; an unconfirmed result can also leave threads changed. The desktop does not automatically
retry either result. [Linux CPU affinity](https://man7.org/linux/man-pages/man2/sched_setaffinity.2.html)

Select **Change current I/O priority** to choose a Linux I/O class and level. Realtime and
best-effort take levels 0 through 7. The default and idle classes use level 0. The kernel can
deny a class change under ordinary account permissions. The protocol accepts integer `class`
and `level` in `set_process_ionice` and returns `process_ionice_set` after verification. A partial
result means some threads changed before an error; an unconfirmed result can also leave threads
changed. The desktop does not automatically retry either result.
[Linux I/O priority](https://man7.org/linux/man-pages/man2/ioprio_set.2.html)

The nice, affinity, and I/O priority syscalls use numeric thread IDs. The helper checks the sampled
lifetime and reads live identity and ownership before a write. A narrow race remains if a thread
exits or changes credentials between those checks and the syscall. The kernel checks permission
under the requesting account's dropped credentials.
[Linux per-thread scheduling](https://man7.org/linux/man-pages/man7/sched.7.html)

Standalone development mode can display samples and edit settings. Process actions require the
system service and helper. The desktop never automatically retries a signal when its result is
uncertain.

## Account game settings and launcher

The game launcher can select shared-runtime behavior with `--daemon`. An installed mode marker can
enable it by default. The launcher reads game profiles and launch overrides from the launching
account's private settings revision. The daemon returns separate shared and account revisions;
updates and conflicts in one scope do not advance the other. Environment assignments remain opaque
to the daemon and are applied only to games launched by that account. Launch commands, Steam/Proton
setup, MFG preparation, and desktop focus remain in the launching account. Preserve existing
Steam launch options and the account handoff when connecting the new wrapper during cutover.

For placement, the launcher resolves the game identity locally, then includes the saved settings revision
and the matching stored profile ID in its private `register_game` request. The daemon selects the effective
affinity and nice values from that revision. If this account's settings change during preparation, the
launcher reloads that scope and retries once before proceeding normally. The command, environment, and private launch
settings stay in the launching account.

The wrapper applies the daemon's placement to itself before exec so the game inherits it. Offsets use the
wrapper's inherited nice value. Affinity must read back as the requested mask. If Linux narrows the mask,
the wrapper attempts to restore its inherited affinity and reports the result. Missing CPUs and denied
priority changes are reported while the game still launches. Saved process policies govern ongoing
enforcement. Game placement applies once at launch.

## Shared desktop preview

Run `python main.py` with the daemon socket already available. The Processes and Games tabs
show daemon samples and the last observed scheduler preference. The process table shows the CPU
set covering the process and every thread in its thread group, the nice value observed on the
process leader, plus explicit saved affinity, nice and I/O priority rules. The runtime uses the
optional `current_affinity`, `affinity_variants`, `always_affinity`, `always_nice`,
`current_ionice` and `always_ionice` fields for those columns. `current_ionice` reports the I/O
class and level observed on the process leader, and `0/0` means no explicit I/O priority has ever
been set, so Linux applies its default. `affinity_variants` counts the distinct CPU sets in the
group and appears only when its threads differ; the column tooltip names the count and points at
the expanded rows. Saved rules remain visible during a one-time override. The **Status** column shows
**🔥 Game** for verified session members and **⏸ Throttled** for corroborated ProBalance state.
On disconnect, the desktop marks readings as stale and tries to reconnect. When a system tray is available, the tray menu can show or hide the
window or quit the desktop; closing the window hides it while keeping its daemon connections active.
The tray tooltip reports the connection state, then the average available CPU sample while connected.
Without a system tray, `--minimized` starts the window minimized. Monitoring continues in the daemon.

Click the arrow beside a process name or double-click its row to expand the thread group.
The desktop requests details for expanded processes while the tree is visible. The PID column
then shows the thread ID on each child, including the main thread whose ID matches the PID.
CPU usage needs two observations of the same thread lifetime. Collapsing clears its history.
Thread rows are read-only. Use the parent for process actions and saved rules.

The **ProBalance** tab contains its machine-wide controls. **Settings** groups monitor, CPU,
feature, scheduler, and game CCD preferences. These two tabs share a draft and a save action.
The **Games** tab shows active sessions below the account's profiles and launch
overrides, which use a separate revision. Newly detected sessions briefly highlight the active
session area in green. If **Games** is hidden, the highlight appears when you return while a new
session is still active. The forms preserve unknown settings and invalid draft input. Game profile
IDs remain stable when edited or reordered.

Right-click a process owned by your account and use the **Always** actions to set CPU affinity,
CPU priority, or I/O priority for that exact process name. These shared rules apply across enrolled
accounts. Clear an individual field in its editor or choose **Clear Always settings** to clear all
three for that name.

Use **Save shared settings** from either machine tab to publish all changes in the shared draft.
In **Games**, use **Save my game settings** for your account's draft. If someone saves the same
settings while you are editing, your draft stays open and a save against the older revision is
rejected. Select **Discard draft and load latest** to load the newest saved settings.

## Import an existing account's settings

Once the shared daemon is running, each enrolled account can review and import its existing settings
from `~/.config/processlasso-linux/config.json`. Run these commands from that account in a terminal.

```sh
processlasso-linux-settings migrate --preview
processlasso-linux-settings migrate
processlasso-linux-settings migrate --account --preview
processlasso-linux-settings migrate --account
```

The first pair reviews machine settings; the second pair reviews this account's game profiles and
launch settings. Preview shows proposed changes and conflicts without saving. In an interactive
import, choose the saved or local value for each conflict. The command shows the final proposed
changes before asking for confirmation. Each import uses the revision for its selected scope. If
that scope changes during review, rerun the command to review the new values. Use `--file PATH` for
an archived copy of the legacy configuration. From a source checkout, use
`python processlasso_linux_settings.py` followed by the same arguments.

Settings unique to either account are carried forward. Overlapping process policies are reviewed as
an ordered group for that process. Game profiles with matching IDs, names or aliases are reviewed
together within the importing account. If an import changes a profile ID, update that account's MFG
mapping to use the committed profile ID. Migration preserves the original local files for rollback.

To relink an existing MFG setup, read this account's game catalog into a private temporary snapshot
with `show --account`. Look up the profile in the list, then configure that account's profile ID
with the executable and options for this account. The MFG command adds or updates the entry for that
ID in the local MFG file.

```sh
review_dir=$(mktemp -d /tmp/processlasso-mfg.XXXXXX)
catalog="$review_dir/catalog.json"
processlasso-linux-settings show --account > "$catalog"
processlasso-linux-mfg --catalog "$catalog" list
processlasso-linux-mfg --catalog "$catalog" configure PROFILE_ID --exe /path/to/game.exe
rm -- "$catalog"
rmdir -- "$review_dir"
```

From a source checkout, the MFG command is `python mfg_game.py`. If you saved a specific DLL name or
disabled individual MFG settings, pass the corresponding `--dll-name` or `--disabled` option to
`configure`.

Window settings, retired rules, and private MFG configuration stay in each account. Account-scoped
migration includes that account's wrappers and environment assignments; they are saved only in that
account's private settings file and are not readable through shared settings. Environment values
remain opaque to the daemon. The migration reads existing account files without changing them and
saves through the revisioned daemon API. Existing shared launch data remains in its protected
archive and is not automatically copied into account settings.

## Staging and isolated activation check

Build the daemon and privileged helper with the locked dependency set, then stage the runtime into
a dedicated empty package root. Staging copies binaries, Python client files, systemd units, sysusers
configuration, and launchers into the package root. [systemd socket activation](https://www.freedesktop.org/software/systemd/man/latest/sd_listen_fds.html)

```sh
cargo build --release --locked --manifest-path daemon/Cargo.toml
package_root=$(mktemp -d /tmp/processlasso-stage.XXXXXX)
bash scripts/stage-shared-runtime.sh "$package_root" daemon/target/release
```

The activation smoke check uses subordinate UID/GID mappings and private user, mount, and PID
namespaces. The private process table keeps tests from applying policies to each other's fixtures. Run it as a regular user from the repository root. It checks root-owned socket activation,
operation under the dedicated non-root service UID, daemon enrollment and socket group permissions,
and state preservation across a daemon restart. When given the helper binary, it also checks
signals to disposable same-account processes and rejects stale, foreign, and unenrolled actions.

```sh
PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private --pid --fork --mount-proc \
    python tests/daemon_activation_smoke.py daemon/target/release/processlasso-daemon \
    daemon/target/release/processlasso-privileged
```

Use the same namespace flags to run the automatic policy fixtures in `tests/daemon_auto_affinity_smoke.py`,
`tests/daemon_auto_io_smoke.py`, and `tests/daemon_auto_nice_smoke.py` with the daemon and helper binaries.
The niceness fixture needs an inherited hard `RLIMIT_NICE` of at least 20. Its ProBalance scenario
checks two enrolled accounts, excludes an unenrolled account, applies and edits saved nice rules under
temporary demand, and verifies game and manual ownership. It also checks cooldown restoration across a
daemon restart and retries a restoration after the target temporarily loses sufficient `RLIMIT_NICE`
headroom.

These commands build and stage files and run the isolated activation fixture. For a production
installation, use the [shared package lifecycle](#shared-package-lifecycle) command above. It
provisions the service identity, enrolls the invoking account, installs the files and systemd units,
and requires interactive administrator authentication for privileged system changes. Further
account enrollment is an explicit operation.

Test shared DRM sampling with a readable AMD or Intel render node. The fixture checks two
enrolled accounts, duplicated descriptors, a non-dumpable target, and rejected caller,
owner, and lifetime combinations. Replace the final argument with the render node to test.

```sh
PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private --pid --fork --mount-proc \
    python tests/daemon_drm_smoke.py daemon/target/release/processlasso-daemon \
    daemon/target/release/processlasso-privileged /dev/dri/renderD129
```

## Developer checks

Build with `cargo build --locked --manifest-path daemon/Cargo.toml`. Run the Rust tests with
`cargo test --locked --manifest-path daemon/Cargo.toml` and the Python client tests with
`python -m unittest discover -s tests -p test_daemon_client.py`.
Run `python tests/shared_installer_smoke.py` for isolated installer transaction checks.

The optional multi-account smoke test uses a disposable user namespace with subordinate UID and
GID mappings. Three distinct kernel-authenticated UIDs save revisions, receive live updates, and
observe an identical process and hardware generation. Concurrent edits commit once, and a failed
durable save publishes no revision. A fourth UID is denied. Two overlapping games
owned by different accounts survive a daemon restart while their processes stay live. Each exit is
then published. Restart retains the committed revision and exposes a new runtime instance identifier.
The actual launcher test rejects a stale registration, then verifies that dummy game wrappers for
two accounts inherit distinct configured environment values and the selected placement. Run as a
regular user from the repository root.

```sh
PYTHONPATH=. unshare --map-root-user --map-subids python tests/daemon_multi_uid_smoke.py \
    daemon/target/debug/processlasso-daemon
```
