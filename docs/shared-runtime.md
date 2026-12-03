# Shared settings and runtime

PLL-STATUS-001 provides a Rust settings daemon with one process and hardware polling owner. The
Python protocol client can read those samples. Desktop and launcher cutover is pending. Sampling
continues while all clients are disconnected.

## Settings protocol

The daemon accepts newline-delimited JSON version 1 on a local Unix socket. Each request is one
JSON object followed by `\n`, with `version: 1` and a `type` of `get`, `subscribe`, or `patch`.
Requests are limited to 1 MiB excluding the newline. Responses are newline-delimited JSON and
include a version and response type. Unsupported versions, malformed requests, oversized input,
and unauthorized peers receive protocol errors.

The daemon obtains the peer UID from `SO_PEERCRED` and accepts only UIDs explicitly supplied with
repeated `--allow-uid UID` options. Startup also requires `--socket PATH` and `--state PATH`. The
daemon sets the socket mode to `0660`. Production service installation and group enrollment are
pending.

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
field types and retains extensions within known sections.

Settings are stored as version-1 JSON with a monotonically increasing revision. Writes use a
same-directory temporary file, mode `0600`, file synchronization, rename, and parent-directory
synchronization. If an error occurs after rename, the on-disk replacement may already be visible
while crash durability is uncertain. The daemon freezes further patches with
`persistence_uncertain` and requires a restart. Restart reloads and validates whichever state is
present. A lock file prevents a second daemon from owning the same state path.

The daemon binds the requested socket path without deleting an existing path. For local development,
an operator must inspect and remove a verified stale socket before starting again. Production
socket activation, installation paths, service hardening, and administrator enrollment remain
undecided.

## Runtime protocol and Python client

The `get_runtime` request returns the current complete runtime frame immediately. The
`subscribe_runtime` request returns the current frame and then later publications. Runtime and
settings streams use the same 24-slot subscription budget. Runtime frames are latest-only: each
client observes the most recently published complete generation and can skip intervening ones.
Reconnecting starts with the daemon's current frame. A generation that exceeds the 1 MiB frame
limit returns `runtime_too_large`.

Each frame includes a random daemon `instance` identifier, a `generation` starting at 1 for that
instance, the settings revision used for the polling attempt, `processes`, and `hardware`. The daemon
creates the initial frame before accepting connections. It publishes another generation per monitor
polling interval, including when a source is unavailable. A new daemon start uses a new instance ID.
clients use the pair of instance and generation to distinguish restarts from skipped samples.

The process sampler returns `processes: null` when global `/proc` enumeration fails and an empty
array when enumeration succeeds but no process records are readable. It skips unreadable or invalid
per-process records and uses PID plus kernel start-time ticks as process identity. Records include
parent PID, `comm`, the four Linux UID values, nice value, RSS bytes, and CPU percentage. A new
identity starts with zero CPU. Successful samples replace the CPU baseline map.

The `hardware` object reports per-CPU percentages, system RAM, and device-level DRM GPU metrics.
These sources are independent: unavailable CPU, RAM, or GPU data is `null` while available siblings
remain present. CPU percentages use Linux CPU IDs as vector indices, with null entries for CPUs that
lack a delta baseline. RAM usage is `MemTotal - MemAvailable`, in bytes. GPU entries identify DRM
devices and may have null utilization or memory counters when a driver attribute is unavailable.
GPU readings use device-level DRM sysfs attributes. NVML and per-process GPU metrics are pending.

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

Steam, Proton, MFG preparation, launch commands, and desktop focus run in the account that launches
the game. The daemon reads shared runtime data and stores shared settings. Policy enforcement and
production activation are pending.

## Developer checks

Build with `cargo build --locked --manifest-path daemon/Cargo.toml`. Run the Rust tests with
`cargo test --locked --manifest-path daemon/Cargo.toml` and the Python client tests with
`python -m unittest discover -s tests -p test_daemon_client.py`.

The optional multi-account smoke test uses a disposable user namespace with subordinate UID and
GID mappings. Three distinct kernel-authenticated UIDs save revisions, receive live updates, and
observe an identical process and hardware generation. A fourth UID is denied. Restart checks retain
the committed settings revision and expose a new runtime instance identifier. Run as a regular user
from the repository root.

```sh
PYTHONPATH=. unshare --map-root-user --map-subids python tests/daemon_multi_uid_smoke.py \
    daemon/target/debug/processlasso-daemon
```
