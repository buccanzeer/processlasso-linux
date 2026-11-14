"""CPU/priority helpers using direct syscalls where possible."""
from __future__ import annotations

import os
import subprocess
import logging

import psutil

log = logging.getLogger(__name__)


def current_user_owns_process(pid: int, create_time: float | None = None) -> bool:
    """Check whether a live PID or TID belongs to the application's UID.

    M1 applies the same boundary to process and thread policy targets. The
    A known nonzero creation time ties a cached PID observation to its current
    process. Missing or zero creation time means no cached timestamp is available.
    Unreadable credentials, a missing target, or a mismatched known identity
    returns ``False`` so callers can skip policy writes and restoration.
    """
    if pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        uids = proc.uids()
        if any(uid != os.getuid() for uid in uids):
            return False
        return create_time in (None, 0.0) or proc.create_time() == create_time
    except (psutil.Error, OSError, ValueError):
        return False


def get_process_tids(pid: int) -> list[int]:
    """Return all thread IDs for a process (including the main thread).
    Games like attila.exe have 70+ threads each with their own Linux TID.
    Setting affinity on only the main PID leaves all other threads unrestricted."""
    task_dir = f"/proc/{pid}/task"
    try:
        return [int(t) for t in os.listdir(task_dir)]
    except OSError:
        return []


def get_owned_process_tids(pid: int) -> list[int]:
    """Return live process TIDs whose credentials match the current UID.

    R1 uses this filtered list for automatic affinity work, where a process
    leader's eligibility does not grant authority over each worker thread.
    Unreadable or foreign thread credentials are omitted from the result.
    """
    return [tid for tid in get_process_tids(pid) if current_user_owns_process(tid)]


def cpulist_to_set(cpulist: str) -> set[int]:
    """Parse '0-7,16-23' → {0,1,2,3,4,5,6,7,16,17,18,19,20,21,22,23}."""
    result = set()
    for part in cpulist.strip().split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            result.update(range(int(lo.strip()), int(hi.strip()) + 1))
        else:
            result.add(int(part))
    return result


def cpulist_to_online_set(cpulist: str) -> set[int]:
    """Parse an affinity and restrict it to CPUs currently online."""
    return cpulist_to_set(cpulist) & get_online_cpus()


def _online_affinity(cpus: set[int]) -> set[int]:
    """Restrict an affinity target to CPUs that can currently accept work."""
    return set(cpus) & get_online_cpus()


def _set_thread_affinity_set(tid: int, cpus: set[int]) -> bool:
    """Single low-level process/thread affinity write boundary."""
    try:
        os.sched_setaffinity(tid, cpus)
        return True
    except (PermissionError, ProcessLookupError, OSError) as exc:
        log.debug("sched_setaffinity tid=%d: %s", tid, exc)
        return False


def get_thread_affinity_set(tid: int) -> set[int] | None:
    """Read one live thread mask, returning None when the thread is unavailable."""
    try:
        return set(os.sched_getaffinity(tid))
    except (PermissionError, ProcessLookupError, OSError):
        return None


def set_process_affinity_set(pid: int, cpus: set[int], *, owned_only: bool = False) -> bool:
    """Apply and verify an exact online mask on selected process threads.

    By default, all visible TIDs are considered to preserve existing callers.
    With ``owned_only=True`` (R1), each enumeration includes only TIDs whose
    credentials match the current UID, and ownership is checked again before
    each write. A second bounded pass catches eligible threads created during
    the first pass. Disappeared TIDs are skipped; every still-visible selected
    TID must read back the requested mask for the operation to succeed.
    """
    cpuset = _online_affinity(cpus)
    if not cpuset:
        log.debug("set_process_affinity_set: no requested CPUs are currently online")
        return False

    enumerate_tids = get_owned_process_tids if owned_only else get_process_tids
    pending = set(enumerate_tids(pid))
    if not pending:
        return False

    successful_writes = 0
    vanished: set[int] = set()
    for _attempt in range(2):
        for tid in sorted(pending):
            if owned_only and not current_user_owns_process(tid):
                continue
            if _set_thread_affinity_set(tid, cpuset):
                successful_writes += 1

        observed = set(enumerate_tids(pid))
        mismatched = {
            tid for tid in observed
            if get_thread_affinity_set(tid) != cpuset
        }
        live_after_reads = set(enumerate_tids(pid))
        vanished.update(pending - live_after_reads)
        # Discard read failures for threads that vanished, and schedule threads
        # created during verification for the next bounded pass.
        pending = (
            (mismatched & live_after_reads)
            | (live_after_reads - observed)
        )
        if live_after_reads and not pending:
            log.debug(
                "affinity pid=%d cpulist=%s: verified; writes=%d vanished=%d",
                pid, _cpuset_to_cpulist(cpuset), successful_writes, len(vanished),
            )
            return True

    log.warning(
        "affinity pid=%d cpulist=%s: %d live thread(s) failed verification",
        pid, _cpuset_to_cpulist(cpuset), len(pending),
    )
    return False


def set_affinity(pid: int, cpulist: str, *, owned_only: bool = False) -> bool:
    """Parse and apply an exact mask, optionally restricting targets by UID.

    ``owned_only=False`` preserves the default all-visible-thread behavior.
    R1 callers set it to ``True`` for automatic policies, which filters each
    enumeration and rechecks ownership before affinity writes.
    """
    try:
        cpuset = cpulist_to_set(cpulist)
    except ValueError as exc:
        log.warning("set_affinity: bad cpulist %r: %s", cpulist, exc)
        return False
    return set_process_affinity_set(pid, cpuset, owned_only=owned_only)


def set_thread_affinity_set(tid: int, cpus: set[int]) -> bool:
    """Apply one exact online mask to a single thread."""
    cpuset = _online_affinity(cpus)
    if not cpuset:
        log.debug("set_thread_affinity_set: no requested CPUs are currently online")
        return False
    return _set_thread_affinity_set(tid, cpuset)


def set_thread_affinity(tid: int, cpulist: str) -> bool:
    """Parse and apply CPU affinity to one thread."""
    try:
        cpuset = cpulist_to_set(cpulist)
    except ValueError as exc:
        log.warning("set_thread_affinity: bad cpulist %r: %s", cpulist, exc)
        return False
    return set_thread_affinity_set(tid, cpuset)


def get_affinity_str(pid: int) -> str:
    """Read current affinity of main thread, return as cpulist string."""
    cpuset = get_thread_affinity_set(pid)
    return _cpuset_to_cpulist(cpuset) if cpuset else ""


def get_aggregate_affinity_str(pid: int, fallback: str = "") -> str:
    """Return the union of the live affinity masks for every process thread."""
    aggregate: set[int] = set()
    for tid in get_process_tids(pid):
        affinity = get_thread_affinity_set(tid)
        if affinity is None:
            # A thread may exit between listing /proc/<pid>/task and this read.
            continue
        aggregate.update(affinity)
    return _cpuset_to_cpulist(aggregate) if aggregate else fallback


def _cpuset_to_cpulist(cpus: set[int]) -> str:
    """Convert {0,1,2,3,5} → '0-3,5'."""
    if not cpus:
        return ""
    sorted_cpus = sorted(cpus)
    ranges = []
    start = sorted_cpus[0]
    end = sorted_cpus[0]
    for c in sorted_cpus[1:]:
        if c == end + 1:
            end = c
        else:
            ranges.append(f"{start}-{end}" if start != end else str(start))
            start = end = c
    ranges.append(f"{start}-{end}" if start != end else str(start))
    return ",".join(ranges)


def _set_thread_nice_batch(tids: list[int], nice: int, *, owned_only: bool = False) -> set[int]:
    """Apply one nice value and return IDs already matching or changed.

    The default includes all supplied TIDs. ``owned_only=True`` (R1) filters
    targets by current-UID ownership before reading priorities and checks again
    before dispatching normal and privileged batches; targets failing ownership
    checks are skipped.
    """
    tids = sorted(set(tids))
    if not tids or any(tid <= 0 for tid in tids) or not -20 <= nice <= 19:
        log.debug("invalid niceness request tids=%s nice=%s", tids, nice)
        return set()

    normal = []
    privileged = []
    applied = set()
    for tid in tids:
        if owned_only and not current_user_owns_process(tid):
            continue
        try:
            current = get_thread_nice(tid)
        except OSError as exc:
            log.debug("cannot read niceness tid=%d: %s", tid, exc)
            continue
        delta = nice - current
        if delta > 0:
            normal.append(tid)
        elif delta < 0:
            privileged.append(tid)
        else:
            applied.add(tid)

    if owned_only:
        normal = [tid for tid in normal if current_user_owns_process(tid)]
        privileged = [tid for tid in privileged if current_user_owns_process(tid)]
    if normal:
        try:
            result = subprocess.run(
                ["renice", "-n", str(nice), "-p", *map(str, normal)],
                capture_output=True, text=True, timeout=5,
            )
            if result.returncode == 0:
                applied.update(normal)
            else:
                log.warning("renice nice=%d failed: %s", nice, result.stderr.strip())
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as exc:
            log.warning("renice nice=%d failed: %s", nice, exc)

    if privileged:
        import nice_helper

        applied.update(nice_helper.set_privileged_nice_threads(privileged, nice))
    return applied


def set_process_nice(pid: int, nice: int, *, owned_only: bool = False) -> bool:
    """Apply one nice value to process threads, optionally filtering by UID.

    ``owned_only=False`` keeps the legacy all-visible-thread behavior. Automatic
    policy callers use ``True`` to restrict the batch to caller-owned TIDs.
    """
    return bool(_set_thread_nice_batch(get_process_tids(pid), nice, owned_only=owned_only))


def set_nice(pid: int, nice: int, *, owned_only: bool = False) -> bool:
    """Compatibility adapter for process-wide niceness.

    ``owned_only`` is forwarded to the shared process setter; its default keeps
    existing manual and external callers targeting all visible process threads.
    """
    return set_process_nice(pid, nice, owned_only=owned_only)


def set_thread_nice(tid: int, nice: int) -> bool:
    """Apply one exact nice value to a single thread."""
    return tid in _set_thread_nice_batch([tid], nice)


def get_thread_nice(tid: int) -> int:
    """Read one live thread's nice value."""
    return os.getpriority(os.PRIO_PROCESS, tid)


def set_nice_threads(tids: list[int], nice: int) -> set[int]:
    """Compatibility adapter for a thread batch, returning successful TIDs."""
    return _set_thread_nice_batch(tids, nice)


def set_ionice(pid: int, ionice_class: int, ionice_level: int | None = None) -> bool:
    """Set I/O priority via ionice.
    class: 1=realtime, 2=best-effort, 3=idle
    level: 0-7 (only for classes 1 and 2)
    Returns True on success."""
    try:
        cmd = ["ionice", "-c", str(ionice_class)]
        if ionice_level is not None and ionice_class in (1, 2):
            cmd += ["-n", str(ionice_level)]
        cmd += ["-p", str(pid)]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode == 0:
            log.debug("ionice pid=%d class=%d level=%s: OK", pid, ionice_class, ionice_level)
            return True
        log.warning("ionice pid=%d class=%d failed: %s", pid, ionice_class, result.stderr.strip())
        return False
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError) as e:
        log.warning("ionice error pid=%d: %s", pid, e)
        return False


def get_online_cpus() -> set[int]:
    """Compatibility wrapper; CPU discovery is centralized in cpu_tools."""
    import cpu_tools
    return cpu_tools.get_cpu_info().online


def get_cpu_count() -> int:
    """Return total number of logical CPUs, including any currently offline ones.

    Uses /sys/devices/system/cpu/present instead of os.cpu_count() because
    os.cpu_count() may omit offline CPUs, which breaks affinity validation."""
    import cpu_tools
    return cpu_tools.get_cpu_info().cpu_count


def validate_cpulist(cpulist: str) -> bool:
    """Check that cpulist string is valid (e.g. '0-3,5,7')."""
    if not cpulist or not cpulist.strip():
        return False
    max_cpu = get_cpu_count() - 1
    try:
        cpus = cpulist_to_set(cpulist)
    except ValueError:
        return False
    if not cpus:
        return False
    return all(0 <= c <= max_cpu for c in cpus)
