"""Read Linux CPU topology, online masks, and supported scheduler controls."""
from __future__ import annotations

import glob
import os
import threading
from dataclasses import dataclass, field
from enum import Enum, auto

# Module-level topology cache: preserved across detect_topology() calls within
# a session.  Once we have a good asymmetric result, we keep it even if a later
# call occurs while some CPUs are temporarily offline.
_topo_cache: "CPUTopology | None" = None
_static_cpu_info_cache: "_StaticCPUInfo | None" = None
_static_cpu_info_lock = threading.Lock()


class TopologyKind(Enum):
    AMD_X3D   = auto()   # asymmetric L3 (V-Cache die vs plain die)
    INTEL_HYBRID = auto()  # P-cores vs E-cores (max-freq asymmetry)
    UNIFORM   = auto()   # all CPUs equal — no preference detectable


@dataclass
class CPUTopology:
    kind: TopologyKind = TopologyKind.UNIFORM
    preferred: set[int]     = field(default_factory=set)  # game CPUs
    non_preferred: set[int] = field(default_factory=set)  # background CPUs
    description: str        = ""

    @property
    def has_asymmetry(self) -> bool:
        return bool(self.non_preferred)


@dataclass(frozen=True)
class CPUFeatures:
    """Stable feature flags for consumers outside this module.

    Callers should use these flags instead of inferring capabilities from
    topology kinds, cache sizes, or the presence of individual sysfs files.
    """
    asymmetric: bool = False
    amd_x3d: bool = False
    intel_hybrid: bool = False
    dual_ccd_x3d: bool = False
    x3d_mode_control: bool = False


@dataclass
class CPUInfo:
    """Central snapshot of CPU identity, layout, and controllable features."""
    topology: CPUTopology
    present: set[int]
    online: set[int]
    offline: set[int]
    smt_siblings: set[int]
    features: CPUFeatures

    @property
    def cpu_count(self) -> int:
        return max(self.present) + 1 if self.present else 1


@dataclass
class _StaticCPUInfo:
    topology: CPUTopology
    present: set[int]
    smt_siblings: set[int]
    features: CPUFeatures


# ── SMT sibling detection ───────────────────────────────────────────────────

def get_smt_siblings_of(cpus: set[int]) -> set[int]:
    """Return the SMT sibling threads within a set of CPUs.

    Reads /sys/.../topology/core_id to group logical CPUs by physical core.
    For each physical core that has 2+ logical CPUs in the set, all but the
    lowest-numbered are considered SMT siblings.
    Returns an empty set when SMT is disabled or there are no siblings.
    """
    core_to_logical: dict[int, list[int]] = {}
    for cpu in sorted(cpus):
        path = f"/sys/devices/system/cpu/cpu{cpu}/topology/core_id"
        try:
            core_id = int(open(path).read().strip())
            core_to_logical.setdefault(core_id, []).append(cpu)
        except (OSError, ValueError):
            pass
    siblings: set[int] = set()
    for logical_cpus in core_to_logical.values():
        if len(logical_cpus) >= 2:
            primary = min(logical_cpus)
            siblings.update(c for c in logical_cpus if c != primary)
    return siblings


# ── Detection ───────────────────────────────────────────────────────────────

def detect_topology() -> CPUTopology:
    """Auto-detect CPU topology.  Tries AMD X3D first, then Intel hybrid.

    Caches the last asymmetric result so topology survives transient sysfs reads.
    """
    global _topo_cache
    topo = _detect_amd_x3d()
    if topo.has_asymmetry:
        _topo_cache = topo
        return topo
    topo = _detect_intel_hybrid()
    if topo.has_asymmetry:
        _topo_cache = topo
        return topo
    # If live detection returned UNIFORM but we have a cached asymmetric result
    # from earlier in this session, return it.
    if _topo_cache is not None and _topo_cache.has_asymmetry:
        return _topo_cache
    # True uniform: all CPUs equally capable
    all_cpus = _parse_cpulist_file("/sys/devices/system/cpu/present") or set(range(os.cpu_count() or 1))
    return CPUTopology(
        kind=TopologyKind.UNIFORM,
        preferred=all_cpus,
        description="Uniform topology (no asymmetry detected). All CPUs equal.",
    )


def _detect_amd_x3d() -> CPUTopology:
    """Detect AMD X3D: preferred CCD has larger L3 (3D V-Cache).
    e.g. Ryzen 9 7950X3D: CCD0=96MB (preferred), CCD1=32MB.

    """
    present = _parse_cpulist_file("/sys/devices/system/cpu/present") or set(range(os.cpu_count() or 1))
    l3: dict[int, int] = {}
    for cpu in sorted(present):
        path = f"/sys/devices/system/cpu/cpu{cpu}/cache/index3/size"
        try:
            raw = open(path).read().strip()
            if raw.endswith("K"):
                l3[cpu] = int(raw[:-1])
            elif raw.endswith("M"):
                l3[cpu] = int(raw[:-1]) * 1024
            else:
                l3[cpu] = int(raw)
        except (OSError, ValueError):
            pass

    if not l3:
        return CPUTopology()

    sizes = set(l3.values())
    if len(sizes) <= 1:
        return CPUTopology()

    max_kb = max(sizes)
    min_kb = min(sizes)
    preferred     = {cpu for cpu, s in l3.items() if s == max_kb}
    non_preferred = {cpu for cpu, s in l3.items() if s == min_kb}

    return CPUTopology(
        kind=TopologyKind.AMD_X3D,
        preferred=preferred,
        non_preferred=non_preferred,
        description=(
            f"AMD X3D detected. "
            f"Preferred (V-Cache, {max_kb//1024}MB L3): CPUs {_fmt(preferred)}. "
            f"Non-preferred ({min_kb//1024}MB L3): CPUs {_fmt(non_preferred)}."
        ),
    )


def _detect_intel_hybrid() -> CPUTopology:
    """Detect Intel hybrid: P-cores run at higher max freq than E-cores.
    e.g. Core i9-13900K: P-cores ~5800 MHz, E-cores ~4300 MHz."""
    present = _parse_cpulist_file("/sys/devices/system/cpu/present") or set(range(os.cpu_count() or 1))
    max_freq: dict[int, int] = {}
    for cpu in sorted(present):
        path = f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/cpuinfo_max_freq"
        try:
            max_freq[cpu] = int(open(path).read().strip())
        except (OSError, ValueError):
            pass

    if not max_freq:
        return CPUTopology()

    freqs = set(max_freq.values())
    if len(freqs) <= 1:
        return CPUTopology()   # uniform max freq — not hybrid

    # Treat highest-freq CPUs as P-cores (preferred)
    max_f = max(freqs)
    # Use >80% of max as threshold to group P-cores (handles slight freq variance)
    threshold = max_f * 0.80
    preferred    = {cpu for cpu, f in max_freq.items() if f >= threshold}
    non_preferred = {cpu for cpu, f in max_freq.items() if f < threshold}

    max_ghz = max_f / 1_000_000
    min_ghz = min(freqs) / 1_000_000

    return CPUTopology(
        kind=TopologyKind.INTEL_HYBRID,
        preferred=preferred,
        non_preferred=non_preferred,
        description=(
            f"Intel Hybrid detected. "
            f"P-cores ({max_ghz:.1f} GHz max): CPUs {_fmt(preferred)}. "
            f"E-cores ({min_ghz:.1f} GHz max): CPUs {_fmt(non_preferred)}."
        ),
    )


def _fmt(cpus: set[int]) -> str:
    """Format a set of CPUs as compact cpulist string."""
    if not cpus:
        return ""
    sorted_cpus = sorted(cpus)
    ranges, start, end = [], sorted_cpus[0], sorted_cpus[0]
    for c in sorted_cpus[1:]:
        if c == end + 1:
            end = c
        else:
            ranges.append(f"{start}-{end}" if start != end else str(start))
            start = end = c
    ranges.append(f"{start}-{end}" if start != end else str(start))
    return ",".join(ranges)


def _parse_cpulist_file(path: str) -> set[int]:
    try:
        raw = open(path).read().strip()
        if not raw:
            return set()
        result = set()
        for part in raw.split(","):
            part = part.strip()
            if "-" in part:
                lo, hi = part.split("-", 1)
                result.update(range(int(lo), int(hi) + 1))
            else:
                result.add(int(part))
        return result
    except (OSError, ValueError):
        return set()


def get_offline_cpus() -> set[int]:
    """Return CPUs offline for any system-level reason."""
    return _parse_cpulist_file("/sys/devices/system/cpu/offline")


def _detect_static_cpu_info() -> _StaticCPUInfo:
    """Detect CPU properties that are stable for the lifetime of the app."""
    topology = detect_topology()
    present = _parse_cpulist_file("/sys/devices/system/cpu/present")
    if not present:
        present = set(range(os.cpu_count() or 1))
    x3d_control = get_x3d_mode_path() is not None
    is_x3d = topology.kind == TopologyKind.AMD_X3D and topology.has_asymmetry
    features = CPUFeatures(
        asymmetric=topology.has_asymmetry,
        amd_x3d=is_x3d,
        intel_hybrid=(
            topology.kind == TopologyKind.INTEL_HYBRID
            and topology.has_asymmetry
        ),
        dual_ccd_x3d=is_x3d,
        x3d_mode_control=is_x3d and x3d_control,
    )
    return _StaticCPUInfo(
        topology=topology,
        present=present,
        smt_siblings=get_smt_siblings_of(present),
        features=features,
    )


def get_cpu_info() -> CPUInfo:
    """Return cached topology plus current online/offline CPU state.

    Static topology and feature detection runs once per application process.
    Only the online mask is read again, since CPU hotplug state may change.
    """
    global _static_cpu_info_cache
    if _static_cpu_info_cache is None:
        with _static_cpu_info_lock:
            if _static_cpu_info_cache is None:
                _static_cpu_info_cache = _detect_static_cpu_info()
    static = _static_cpu_info_cache
    online = _parse_cpulist_file("/sys/devices/system/cpu/online")
    if not online:
        online = static.present - get_offline_cpus()
    offline = static.present - online
    return CPUInfo(
        topology=static.topology,
        present=set(static.present),
        online=online,
        offline=offline,
        smt_siblings=set(static.smt_siblings),
        features=static.features,
    )


def clear_cpu_info_cache() -> None:
    """Clear static discovery state for tests or an explicit hardware rescan."""
    global _static_cpu_info_cache, _topo_cache
    with _static_cpu_info_lock:
        _static_cpu_info_cache = None
        _topo_cache = None


def get_x3d_mode_path() -> str | None:
    """Discover the mode control on a device bound to ``amd_x3d_vcache``.

    The platform-device instance (for example ``AMDI0101:00``) is firmware
    assigned, so never assume a particular instance name or direct device path.
    """
    driver = "/sys/bus/platform/drivers/amd_x3d_vcache"
    paths = sorted(glob.glob(f"{driver}/*/amd_x3d_mode"))
    return os.path.realpath(paths[0]) if paths else None
