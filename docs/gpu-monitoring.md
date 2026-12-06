# GPU monitoring

processlasso-linux can collect per-process GPU metrics through NVIDIA
NVML and Linux DRM usage statistics. DRM sampling recognizes the `amdgpu`,
`i915`, and `xe` drivers when the kernel exposes the required fdinfo fields.
Each backend is optional, so unavailable drivers, permissions, or telemetry
leave those metrics unknown.

## What the metrics mean

GPU memory is reported in bytes. For DRM devices, the sampler adds resident
memory regions (`drm-resident-*`). For AMD, the deprecated `drm-memory-*`
field is used for a region when its resident counterpart is absent. It does
not add total, shared, or active accounting fields, which can overlap resident
memory. The reported value is the driver's per-client resident accounting; it
does not claim that shared system RAM is physical GPU VRAM.

For a PID, DRM memory is available only when every accepted client has
resident accounting. An explicit zero is a valid value; a missing value for
any accepted client leaves the PID's memory unknown.

GPU utilization is an interval percentage derived from the driver's engine
counters. The first valid counter observation establishes a baseline, so it
does not produce a utilization percentage. A later observation produces a
percentage when the counter interval and its required denominator are valid.
Utilization is available only when every present supported engine counter
has a valid interval. A client with no engine counters does not add an engine
to the observed set. Engine groups are summed across clients on a GPU, the
highest group percentage represents concurrent work on that GPU, and percentages
across GPUs are summed and capped at 100 percent. DRM engine nanoseconds are
normalized by elapsed monotonic time and engine capacity. Xe cycle counters
are normalized by matching total-cycle counters and capacity. Counter
regressions retain their previous high-water values as required by the kernel
interface.

Metrics are attributed using DRM device and client identities found in each
process's open file descriptors. Duplicate descriptors for the same device
and client count once within a process. A shared DRM client visible in more
than one selected process is attributed to each process, so summing process
rows can count that shared client more than once. The daemon checks the PID
and kernel start ticks before and after scanning to reject PID reuse.

## Sampling limits

DRM sampling examines exact process identities selected by the runtime. It
accepts fdinfo records with a supported driver, PCI device identity, and client
ID. A scan reads at most 1024 file descriptors per process, and each fdinfo
record is limited to 64 KiB. Incomplete or unreadable scans do not contribute
partial results for that process. The helper accepts batches of at most 32
process identities for one enrolled UID. Its worker permanently drops to the
target account and verifies the process lifetime and all four UID values before
and after scanning. Access restrictions or missing fields leave affected
metrics unavailable. The shared process table shows an em dash for unavailable
readings. The legacy per-user monitor scans at most 4096 descriptors per process.

Support describes the implemented interfaces and fixture coverage. Physical
GPU and kernel combinations may expose different counters; unavailable
readings remain unknown and do not indicate that a GPU is idle. Fixture coverage
does not establish that every physical device reports every metric.

Kernel field definitions and accounting semantics are documented in the
[DRM usage statistics interface](https://docs.kernel.org/gpu/drm-usage-stats.html),
the [Xe usage statistics interface](https://docs.kernel.org/gpu/xe/xe-drm-usage-stats.html),
and the [i915 client usage statistics implementation](https://docs.kernel.org/gpu/i915.html#i915-drm-client-usage-stats-implementation).
AMD's driver implementation documents the resident fields and legacy aliases
in [amdgpu fdinfo support](https://raw.githubusercontent.com/torvalds/linux/master/drivers/gpu/drm/amd/amdgpu/amdgpu_fdinfo.c).
