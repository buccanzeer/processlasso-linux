# Runtime process-state ownership

The Rust daemon owns process observation, automatic policies, and game registrations. The desktop
shows the daemon's snapshots. The game launcher registers before executing the game and applies
the one-time launch placement it receives from the daemon.

| State | Owner | Lifetime |
| --- | --- | --- |
| Process and thread samples | Process sampler | Bound to the process or thread identity, including kernel start ticks. |
| Current-action suppression | Manual override ledger | Bound to a process identity and policy field. Pruned after exit or PID reuse. |
| Automatic affinity, nice, and I/O priority | Per-policy ledgers | Retain original values and owned writes for reconciliation and same-boot restoration. |
| ProBalance qualification and cooldown | ProBalance controller | Retained while sampling the eligible process. Timers reset at daemon restart. |
| Registered game roots and descendants | Session registry | Tracks authenticated wrapper lifetimes and verifies detected descendants. |
| AMD X3D mode restoration | Scheduler controller | Retains owned mode changes for restoration when the preference is withdrawn. |

Manual override and automatic policy bookkeeping use boot and kernel process identities so a
reused numeric PID cannot inherit an earlier process's state. A successful Current action
suppresses only the matching automatic policy field. Removing a policy restores a previously
owned value when the observed state still matches the daemon's recorded write. See
[Shared settings and runtime](shared-runtime.md) for protocol and recovery behavior.
