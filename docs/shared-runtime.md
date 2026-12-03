# Shared runtime first slice

The first implementation of PLL-STATUS-001 provides a Rust settings daemon and a Linux process
sampler API. Integration of the sampler with the daemon loop is pending.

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

`get` returns the current snapshot. `subscribe` first registers a bounded event queue and then
returns a snapshot taken under the settings lock. Later successful patches are delivered in
revision order while the subscriber remains connected. The daemon allows at most 24 subscribers,
uses queues of 16 events, and limits open connections to 32. If a subscriber queue fills, that
subscriber is disconnected to keep settings commits responsive. The client reconnects and requests
a fresh snapshot to catch up. Subscription connections carry events, and a client sends a new
request on another connection.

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

## Execution and sampling boundaries

Steam, Proton, MFG preparation, launch commands, and desktop focus run in the account that launches
the game. The current daemon implements settings access and updates. Sampler integration and policy
writes are pending.

The separate `LinuxProcessSampler` API reads Linux `/proc` process `stat` and `status` records. It
identifies a process by PID and start-time ticks, reports the four Linux UID values, parent PID,
`comm`, nice value, RSS bytes, and CPU percentage since that identity's prior successful sample.
New identities start at zero CPU. It brackets ownership reads with stat reads to reject exit or PID
reuse during collection, skips malformed or unreadable per-process records, and retains previous
baselines when global `/proc` enumeration fails. A successful sample replaces its baseline map. A
process missed in one successful sample starts at zero if it appears in the next sample. The caller
supplies the sampling cadence.

## Developer checks

Build with `cargo build --locked --manifest-path daemon/Cargo.toml`. Run the Rust tests with
`cargo test --locked --manifest-path daemon/Cargo.toml` and the Python client tests with
`python -m unittest discover -s tests -p test_daemon_client.py`.

The optional multi-account smoke test uses a disposable user namespace with subordinate UID and
GID mappings. Three distinct kernel-authenticated UIDs each save a revision and receive live updates.
A fourth UID is denied. Run as a regular user from the repository root.

```sh
PYTHONPATH=. unshare --map-root-user --map-subids python tests/daemon_multi_uid_smoke.py \
    daemon/target/debug/processlasso-daemon
```
