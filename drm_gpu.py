"""Read optional per-process GPU metrics from Linux DRM fdinfo records.

Boundaries: sampling reads only the supplied PID identities beneath the
configured proc root. Each process scan is bounded by descriptor count and
fdinfo record size, and interval state is keyed to the observed process and
DRM client identities.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import os
from pathlib import Path
import re
import time

import psutil


@dataclass(frozen=True)
class DrmClient:
    """Parsed counters and resident memory for one PCI DRM client."""

    device: str
    client_id: int
    memory: int | None
    engines: tuple[tuple[str, int], ...]
    cycles: tuple[tuple[str, int], ...]
    total_cycles: tuple[tuple[str, int], ...]
    capacities: tuple[tuple[str, int], ...]


def _number(value: str, units: Mapping[str, int]) -> int:
    """Decode unsigned counters with a supported ABI unit."""
    match = re.fullmatch(r"([0-9]+)(?:\s+(\S+))?", value)
    if not match or (match[2] or "") not in units:
        raise ValueError("invalid DRM counter")
    return int(match[1]) * units[match[2] or ""]


def parse_fdinfo(text: str) -> DrmClient | None:
    """Parse accepted PCI clients; malformed supported metrics raise ValueError."""
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.startswith("drm-"):
            if key in fields:
                raise ValueError("duplicate DRM key")
            fields[key] = value.strip()
    driver = fields.get("drm-driver")
    if driver not in {"amdgpu", "i915", "xe"}:
        return None
    device = fields.get("drm-pdev", "").lower()
    if not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", device):
        return None
    client_id = _number(fields.get("drm-client-id", ""), {"": 1})
    resident, legacy, engines, cycles, totals, capacities = {}, {}, {}, {}, {}, {}
    for key, value in fields.items():
        for prefix, destination, units in (
            ("drm-resident-", resident, {"": 1, "bytes": 1, "KiB": 1024, "MiB": 1048576}),
            ("drm-memory-", legacy, {"": 1, "bytes": 1, "KiB": 1024, "MiB": 1048576}),
            ("drm-engine-capacity-", capacities, {"": 1}),
            ("drm-engine-", engines, {"ns": 1}),
            ("drm-total-cycles-", totals, {"": 1}),
            ("drm-cycles-", cycles, {"": 1}),
        ):
            if key.startswith(prefix):
                name = key[len(prefix):]
                if not name or any(c.isspace() for c in name):
                    raise ValueError("invalid DRM counter name")
                destination[name] = _number(value, units)
                if destination is capacities and destination[name] == 0:
                    raise ValueError("zero engine capacity")
                break
    if driver == "amdgpu":
        resident = legacy | resident
    return DrmClient(device, client_id, sum(resident.values()) if resident else None,
                     tuple(engines.items()), tuple(cycles.items()), tuple(totals.items()), tuple(capacities.items()))


@dataclass(frozen=True)
class _Counter:
    """Engine high-water counters and observation time."""

    busy: int
    total: int | None
    timestamp: int
    capacity: int


def _rate(current: _Counter, previous: _Counter | None) -> tuple[float | None, _Counter]:
    """Return normalized percent and retained high-water state per DRM ABI."""
    if previous is None or current.capacity != previous.capacity or ((current.total is None) != (previous.total is None)):
        return None, current
    busy = max(current.busy, previous.busy)
    total = max(current.total, previous.total) if current.total is not None else None
    denominator = total - previous.total if total is not None else current.timestamp - previous.timestamp
    state = _Counter(busy, total, current.timestamp, current.capacity)
    if denominator <= 0:
        return None, state
    return min(100.0, 100.0 * (busy - previous.busy) / denominator / current.capacity), state


class DrmGpuSampler:
    """Sample selected process identities with bounded procfs reads.

    Memory is returned in bytes from resident accounting fields. Utilization
    is returned only after two valid counter observations for an engine.
    History is retained only for identities observed in the current sample.
    """

    def __init__(self, proc_root: str | Path = "/proc", *, max_fds: int = 4096,
                 max_read_bytes: int = 65536, clock=time.monotonic_ns,
                 boot_time: float | None = None, clock_ticks: int | None = None):
        """Configure per-PID read bounds; injectable filesystem and clocks aid fixtures."""
        self._proc = Path(proc_root)
        self._max_fds = max_fds
        self._max_read_bytes = max_read_bytes
        self._clock = clock
        try:
            self._boot_time = psutil.boot_time() if boot_time is None else boot_time
            self._ticks = os.sysconf("SC_CLK_TCK") if clock_ticks is None else clock_ticks
            self._available = math.isfinite(self._boot_time) and self._ticks > 0
        except Exception:
            # Process creation times cannot be checked safely without valid boot
            # time and clock-tick metadata, so DRM samples remain unavailable.
            self._available = False
        self._history = {}

    def _read(self, path: Path, limit: int) -> bytes:
        """Read at most ``limit`` bytes, returning the complete proc record.

        Raises ``ValueError`` when the record exceeds the configured bound.
        Bytes remain opaque so callers can apply the decoding required by
        each proc record format.
        """
        with path.open("rb") as stream:
            data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("proc record exceeds read limit")
        return data

    def _start_ticks(self, directory: Path) -> int:
        """Return process start-time ticks from ``stat`` field 22.

        The command-name field is opaque and can contain closing parentheses,
        so the final parenthesis marks the start of the remaining fields.
        """
        text = self._read(directory / "stat", 4096)
        return int(text[text.rindex(b")") + 2:].split()[19])

    def _scan(self, directory: Path) -> list[tuple[DrmClient, int]]:
        """Read bounded complete FD scans and deduplicate device/client pairs."""
        clients = {}
        with os.scandir(directory / "fd") as entries:
            for count, entry in enumerate(entries, 1):
                if count > self._max_fds:
                    raise ValueError("process exceeds fd scan limit")
                if not os.readlink(entry.path).startswith("/dev/dri/"):
                    continue
                client = parse_fdinfo(self._read(directory / "fdinfo" / entry.name, self._max_read_bytes).decode("ascii"))
                if client is not None:
                    clients.setdefault((client.device, client.client_id), (client, self._clock()))
        return list(clients.values())

    def sample(self, processes: Mapping[int, float | None] | None = None) -> tuple[dict[int, float], dict[int, int]]:
        """Return sparse utilization and memory totals for selected PIDs.

        Memory is included only when every accepted client has resident values;
        an explicit zero is valid. Utilization is included only when each
        present supported engine counter has a valid interval. Clients with no
        engine counters do not expand that observed-engine set. Each PID scan
        is bracketed by process identity checks to reject PID reuse.
        """
        utilization, memory, history = {}, {}, {}
        if not self._available:
            self._history.clear()
            return utilization, memory
        for pid, expected in (processes or {}).items():
            try:
                if expected is None or not math.isfinite(expected):
                    continue
                directory = self._proc / str(pid)
                ticks = self._start_ticks(directory)
                # Match psutil's create_time conversion while allowing only
                # a small floating-point rounding error in the comparison.
                if abs(self._boot_time + ticks / self._ticks - expected) > 1e-6:
                    continue
                clients = self._scan(directory)
                if self._start_ticks(directory) != ticks:
                    continue
            except (OSError, ValueError, IndexError, UnicodeError):
                continue
            per_device = {}
            memory_complete = True
            utilization_complete = True
            resident_bytes = 0
            for client, timestamp in clients:
                if client.memory is None:
                    memory_complete = False
                else:
                    resident_bytes += client.memory
                capacity = dict(client.capacities)
                total_cycles = dict(client.total_cycles)
                counters = {name: (busy, None) for name, busy in client.engines}
                # Cycle deltas use the GPU clock domain when the driver provides
                # both cycle counters and their matching total-cycle counters.
                counters.update({name: (busy, total_cycles[name]) for name, busy in client.cycles if name in total_cycles})
                # Cycle counters need matching totals; an ns counter for the
                # same engine remains a valid fallback when totals are absent.
                if any(name not in counters for name, _busy in client.cycles):
                    utilization_complete = False
                for name, (busy, total) in counters.items():
                    key = (pid, ticks, client.device, client.client_id, name)
                    rate, history[key] = _rate(_Counter(busy, total, timestamp, capacity.get(name, 1)), self._history.get(key))
                    if rate is None:
                        utilization_complete = False
                    else:
                        engines = per_device.setdefault(client.device, {})
                        engines[name] = engines.get(name, 0.0) + rate
            if clients and memory_complete:
                memory[pid] = resident_bytes
            if per_device and utilization_complete:
                # The busiest engine group represents concurrent work without
                # adding overlapping engine time; separate GPUs are then summed.
                utilization[pid] = min(100.0, sum(max(engines.values()) for engines in per_device.values()))
        self._history = history
        return utilization, memory

    def close(self):
        """Release interval history."""
        self._history.clear()
