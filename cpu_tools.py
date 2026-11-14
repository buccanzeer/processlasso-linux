"""Centralized CPU discovery, topology, capability, and control helpers.

Works on:
  AMD X3D (Ryzen 7950X3D etc.)  — detects preferred CCD by L3 cache size
  Intel hybrid (12th gen+)      — detects P-cores vs E-cores by max freq
  Uniform / other CPUs          — gracefully reports no asymmetry found

This is an independent, Linux-specific implementation. It is not Process
Lasso's former Windows "Gaming Mode" (now Performance Mode), Windows Game
Mode, or Feral GameMode/gamemoderun.

Requires root for sysfs writes. A tiny sudo-whitelisted helper is
installed to /usr/local/bin/processlasso-linux-sysfs with a NOPASSWD sudoers
rule, so no password prompt at runtime.
"""
from __future__ import annotations

import os
import glob
import re
import subprocess
import logging
import threading
from dataclasses import dataclass, field
from enum import Enum, auto

log = logging.getLogger(__name__)

# Module-level topology cache: preserved across detect_topology() calls within
# a session.  Once we have a good asymmetric result, we keep it even if a later
# call occurs while some CPUs are temporarily offline.
_topo_cache: "CPUTopology | None" = None
_static_cpu_info_cache: "_StaticCPUInfo | None" = None
_static_cpu_info_lock = threading.Lock()

from app_identity import HELPER_PATH

HELPER      = HELPER_PATH
SUDOERS_FILE = "/etc/sudoers.d/processlasso-linux"
X3D_FALLBACK_MODES = ("cache", "frequency")

HELPER_CONTENT = """\
#!/bin/bash
# processlasso-linux privileged sysfs helper — managed by processlasso-linux.
set -euo pipefail
case "$1" in
    x3d-mode)
        # x3d-mode <mode> — change AMD's scheduler CCD ranking. Accept any
        # safe token presented by the kernel driver rather than a fixed list.
        [[ "${2:-}" =~ ^[A-Za-z0-9_-]+$ ]] || exit 1
        # Independently require asymmetric L3 topology. This mirrors the
        # application's dual-CCD X3D feature gate instead of trusting callers.
        declare -A l3_sizes=()
        for cache_size in /sys/devices/system/cpu/cpu*/cache/index3/size; do
            [[ -r "$cache_size" ]] || continue
            size="$(<"$cache_size")"
            [[ -n "$size" ]] && l3_sizes["$size"]=1
        done
        (( ${#l3_sizes[@]} >= 2 )) || { echo "Asymmetric L3 topology not found" >&2; exit 1; }
        mode_file=""
        # Discover whichever firmware device is bound to the kernel driver.
        # The device name/instance is deliberately not supplied by the caller.
        for candidate in /sys/bus/platform/drivers/amd_x3d_vcache/*/amd_x3d_mode; do
            [[ -e "$candidate" ]] || continue
            mode_file="$candidate"
            break
        done
        [[ -n "$mode_file" ]] || { echo "AMD X3D mode control not found" >&2; exit 1; }
        echo "$2" > "$mode_file"
        ;;
    renice-pid|renice-pids)
        # M3: isolated stdlib code checks caller, numeric targets and the whole
        # batch before writes; each target is checked again immediately before use.
        exec /usr/bin/python3 -I -S - "$@" <<'PY_RENICE'
import os
import re
import sys


def decimal(value):
    '''Parse ASCII unsigned decimal input for caller UIDs and target IDs.

    M3 avoids shell arithmetic parsing differences and rejects signs or other
    characters before converting a token to an integer.
    '''
    if not re.fullmatch(r"[0-9]+", value, flags=re.ASCII):
        raise ValueError("invalid unsigned integer")
    return int(value)


def identity(tid, caller):
    '''Validate one target's caller ownership and return its Linux starttime.

    M3 compares all four procfs UIDs with the trusted caller UID and reads
    starttime around that credential check, detecting a changed target before
    the caller can use its numeric PID/TID.
    '''
    def starttime():
        '''Read stat field 22 after the final parenthesis in the comm field.'''
        # comm may contain spaces and closing parentheses; fields follow the last ).
        with open(f"/proc/{tid}/stat") as source:
            return int(source.read().rsplit(")", 1)[1].split()[19])

    before = starttime()
    with open(f"/proc/{tid}/status") as source:
        rows = [line.split()[1:] for line in source if line.startswith("Uid:")]
    if len(rows) != 1 or len(rows[0]) != 4:
        raise ValueError("missing target credentials")
    if any(decimal(uid) != caller for uid in rows[0]) or before != starttime():
        raise ValueError("target ownership or identity changed")
    return before


def main():
    '''Validate the renice request and apply it to caller-owned targets.

    M3 requires sudo's caller UID, or UID 0 for direct root execution, checks
    the command, nice range and every target, then rechecks each saved identity
    before its numeric setpriority call. A later failure can follow earlier
    successful writes, and Linux provides no atomic PID-based operation here.
    '''
    command, *args = sys.argv[1:]
    if command not in ("renice-pid", "renice-pids") or len(args) < 2:
        raise ValueError("invalid command arity")
    if command == "renice-pid" and len(args) != 2:
        raise ValueError("invalid command arity")
    if not re.fullmatch(r"-?[0-9]+", args[0], flags=re.ASCII):
        raise ValueError("invalid niceness")
    nice = int(args[0])
    if not -20 <= nice <= 19:
        raise ValueError("niceness out of range")
    caller = decimal(os.environ["SUDO_UID"]) if "SUDO_UID" in os.environ else os.getuid()
    if not 0 <= caller < 2**32 - 1 or ("SUDO_UID" not in os.environ and caller != 0):
        raise ValueError("invalid caller UID")
    tids = [decimal(arg) for arg in args[1:]]
    if any(not 0 < tid <= 2**31 - 1 for tid in tids):
        raise ValueError("invalid target ID")
    targets = [(tid, identity(tid, caller)) for tid in tids]
    for tid, expected in targets:
        if identity(tid, caller) != expected:
            raise ValueError("target identity changed")
        # Linux setpriority accepts numeric IDs; a narrow race remains after this read.
        os.setpriority(os.PRIO_PROCESS, tid, nice)


try:
    main()
except (OSError, ValueError, IndexError) as exc:
    print(f"renice rejected: {exc}", file=sys.stderr)
    sys.exit(1)
PY_RENICE
        ;;
    *)
        echo "Unknown command: $1" >&2; exit 1 ;;
esac
"""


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


@dataclass(frozen=True)
class CPUControlMode:
    value: str
    label: str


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


# ── Helper installation ─────────────────────────────────────────────────────

def is_helper_installed() -> bool:
    return os.path.isfile(HELPER) and os.access(HELPER, os.X_OK)


def is_sudoers_installed() -> bool:
    """/etc/sudoers.d/ is 750 root:root — non-root can't check file existence.
    Instead, run `sudo -n helper --check-only`:
      returncode 0 or 1 → sudo let us through (NOPASSWD rule active)
      returncode >1     → sudo demanded a password or helper not found
    """
    if not is_helper_installed():
        return False
    try:
        result = subprocess.run(
            ["sudo", "-n", HELPER, "--check-only"],
            capture_output=True, timeout=3,
        )
        return result.returncode in (0, 1)
    except Exception:
        return False


def is_helper_current() -> bool:
    """True only when the installed helper exactly matches this app version."""
    if not is_helper_installed():
        return False
    try:
        with open(HELPER) as helper_file:
            return helper_file.read() == HELPER_CONTENT
    except OSError:
        return False


def install_helper_as_root(username: str = "", password: str = "") -> tuple[bool, str]:
    """Write helper + sudoers rule via su root (pty). Returns (ok, msg)."""
    import pty, time, select

    if not username:
        username = os.environ.get("USER") or ""
    if not username:
        return False, "Could not determine current username."
    if not password:
        return False, "No root password provided."
    sudoers_line = f"{username} ALL=(root) NOPASSWD: {HELPER}"

    def run_root(cmd: str) -> tuple[int, str]:
        master, slave = pty.openpty()
        pid = os.fork()
        if pid == 0:
            os.setsid()
            os.dup2(slave, 0); os.dup2(slave, 1); os.dup2(slave, 2)
            os.close(master); os.close(slave)
            os.execv("/bin/su", ["su", "root", "-c", cmd])
        else:
            os.close(slave)
            time.sleep(0.4)
            os.write(master, (password + "\n").encode())
            time.sleep(1.5)
            buf = b""
            while True:
                r, _, _ = select.select([master], [], [], 0.3)
                if not r:
                    break
                try:
                    buf += os.read(master, 4096)
                except OSError:
                    break
            _, status = os.waitpid(pid, 0)
            os.close(master)
            return os.waitstatus_to_exitcode(status), buf.decode(errors="replace")

    # Write helper to tmp
    tmp = "/tmp/pl-sysfs.tmp"
    with open(tmp, "w") as f:
        f.write(HELPER_CONTENT)
    os.chmod(tmp, 0o755)

    cmd = (
        f"cp {tmp} {HELPER} && "
        f"chmod 755 {HELPER} && "
        f"chown root:root {HELPER} && "
        f"printf '%s\\n' '{sudoers_line}' > {SUDOERS_FILE} && "
        f"chmod 440 {SUDOERS_FILE} && "
        f"echo INSTALL_OK"
    )
    rc, out = run_root(cmd)
    if "INSTALL_OK" in out:
        return True, "Helper and sudoers rule installed."
    return False, f"Install failed (rc={rc}): {out.strip()[-300:]}"


def _run_helper(*args: str) -> tuple[bool, str]:
    if not is_helper_installed():
        return False, "Helper not installed. Run install first."
    try:
        result = subprocess.run(
            ["sudo", HELPER] + list(args),
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return True, ""
        return False, (result.stderr or result.stdout).strip()
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        return False, str(e)


# ── AMD X3D scheduler preference ───────────────────────────────────────────

def get_x3d_mode_path() -> str | None:
    """Discover the mode control on a device bound to ``amd_x3d_vcache``.

    The platform-device instance (for example ``AMDI0101:00``) is firmware
    assigned, so never assume a particular instance name or direct device path.
    """
    driver = "/sys/bus/platform/drivers/amd_x3d_vcache"
    paths = sorted(glob.glob(f"{driver}/*/amd_x3d_mode"))
    return os.path.realpath(paths[0]) if paths else None


def has_dual_ccd_x3d_control(topology: CPUTopology | None = None) -> bool:
    """True only for asymmetric AMD X3D topology with a bound mode control."""
    if topology is None:
        return get_cpu_info().features.x3d_mode_control
    topo = topology
    return (
        topo.kind == TopologyKind.AMD_X3D
        and topo.has_asymmetry
        and get_x3d_mode_path() is not None
    )


def get_x3d_mode() -> str | None:
    """Return the raw mode reported by the driver, or None when unavailable."""
    if not get_cpu_info().features.x3d_mode_control:
        return None
    path = get_x3d_mode_path()
    if not path:
        return None
    try:
        mode = open(path).read().strip()
    except OSError:
        return None
    return mode or None


def get_available_x3d_modes(
    cpu_info: CPUInfo | None = None,
) -> tuple[CPUControlMode, ...]:
    """Return scheduler modes supported by the detected CPU control.

    The kernel ABI's cache/frequency modes are supplied directly because the
    real amd_x3d_mode control exposes only its current value, not a choices
    list. An unknown current raw value is retained for forward compatibility.
    """
    info = cpu_info if cpu_info is not None else get_cpu_info()
    if not info.features.x3d_mode_control:
        return ()
    values = list(X3D_FALLBACK_MODES)
    current = get_x3d_mode()
    if current and current not in values:
        values.append(current)
    return tuple(CPUControlMode(value, value) for value in values)


def set_x3d_mode(mode: str) -> tuple[bool, str]:
    """Set AMD's scheduler CCD preference through the privileged helper."""
    if not get_cpu_info().features.x3d_mode_control:
        return False, "AMD X3D mode control is not available on this CPU."
    if not isinstance(mode, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", mode):
        return False, f"Invalid AMD X3D mode: {mode}"
    if not get_x3d_mode_path():
        return False, "AMD X3D mode control is not available on this system."
    return _run_helper("x3d-mode", mode)
