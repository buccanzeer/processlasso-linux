"""Client for local Process Lasso settings and shared runtime samples."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import stat
import struct
import time


SOCKET_PATH = Path("/run/processlasso-linux/daemon.sock")
PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 1024 * 1024
_PEER_CREDENTIALS = struct.Struct("3i")


def _is_namespaced_system_listener(path, peer_pid, peer_uid):
    """Recognize the packaged systemd socket when host root has no mapped UID."""
    # The streaming Steam view keeps the host PID namespace, so systemd is PID 1.
    # An arbitrary unmapped peer has the same overflow UID but a different PID.
    if path != SOCKET_PATH or peer_pid != 1:
        return False
    try:
        overflow_uid = int(Path("/proc/sys/kernel/overflowuid").read_text(encoding="ascii"))
        if peer_uid != overflow_uid or peer_uid == os.geteuid():
            return False
        uid_map = Path("/proc/self/uid_map").read_text(encoding="ascii")
        ranges = [tuple(map(int, line.split())) for line in uid_map.splitlines()]
        if not ranges or any(inside <= 0 or outside <= 0 or count <= 0
                             for inside, outside, count in ranges):
            return False
        for directory in reversed(path.parents):
            node = directory.lstat()
            if not stat.S_ISDIR(node.st_mode) or node.st_uid != overflow_uid or node.st_mode & 0o022:
                return False
        endpoint = path.lstat()
    except (OSError, ValueError):
        return False
    return (stat.S_ISSOCK(endpoint.st_mode) and endpoint.st_uid == overflow_uid
            and stat.S_IMODE(endpoint.st_mode) == 0o660)


def _nonnegative_number(value):
    return type(value) in (int, float) and 0 <= value < float("inf")


def _byte_count(value):
    return type(value) is int and 0 <= value < 2**64


@dataclass(frozen=True)
class SettingsSnapshot:
    """A committed settings document and its revision."""

    revision: int
    settings: dict


@dataclass(frozen=True)
class DaemonThread:
    """One task in a selected thread group, including its own CPU counter."""

    tid: int
    start_time_ticks: int
    comm: str
    cpu_seconds: float
    nice: int
    affinity: str | None
    ionice: tuple[int, int] | None

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict):
            raise DaemonProtocolError("Invalid thread record")
        tid, start = row.get("tid"), row.get("start_time_ticks")
        name, seconds, nice = row.get("comm"), row.get("cpu_seconds"), row.get("nice")
        affinity, io = row.get("affinity"), row.get("ionice")
        if (type(tid) is not int or not 0 < tid < 2**32 or not _byte_count(start)
                or not isinstance(name, str) or not _nonnegative_number(seconds)
                or type(nice) is not int or not -20 <= nice <= 19
                or (affinity is not None and (not isinstance(affinity, str) or not affinity.strip()))):
            raise DaemonProtocolError("Invalid thread metrics")
        if io is not None and (
            not isinstance(io, list) or len(io) != 2 or any(type(x) is not int for x in io)
            or not 0 <= io[0] <= 3 or not 0 <= io[1] <= (7 if io[0] in (1, 2) else 0)
        ):
            raise DaemonProtocolError("Invalid thread I/O priority")
        return cls(tid, start, name, float(seconds), nice, affinity, None if io is None else tuple(io))


@dataclass(frozen=True)
class ThreadSnapshot:
    """Monotonic receipt time and read-only details for one expanded process."""

    at: float
    threads: tuple[DaemonThread, ...]
    complete: bool


@dataclass(frozen=True)
class DaemonProcess:
    """Public process metrics identified by PID and its kernel start time."""

    pid: int
    start_time_ticks: int
    parent_pid: int
    comm: str
    uids: tuple[int, int, int, int]
    nice: int
    mem_rss: int
    cpu_percent: float
    gpu_percent: float | None = None
    gpu_memory_used: int | None = None
    name: str | None = None
    planned_policy: DaemonPolicy | None = None
    probalance_status: str | None = None
    current_affinity: str | None = None
    affinity_variants: int | None = None
    always_affinity: str | None = None
    always_nice: LaunchNice | None = None
    current_ionice: tuple[int, int] | None = None
    always_ionice: tuple[int, int | None] | None = None
    in_game: bool = False

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict):
            raise DaemonProtocolError("Invalid daemon process record")
        for field, low, high in (
            ("pid", 1, 2**32 - 1), ("parent_pid", 0, 2**32 - 1),
            ("start_time_ticks", 0, 2**64 - 1), ("mem_rss", 0, 2**64 - 1),
            ("nice", -20, 19),
        ):
            value = row.get(field)
            if type(value) is not int or not low <= value <= high:
                raise DaemonProtocolError(f"Invalid daemon process field {field}")
        comm, uids, cpu = row.get("comm"), row.get("uids"), row.get("cpu_percent")
        if (not isinstance(comm, str) or not isinstance(uids, list) or len(uids) != 4
                or any(type(uid) is not int or not 0 <= uid < 2**32 for uid in uids)
                or not _nonnegative_number(cpu)):
            raise DaemonProtocolError("Invalid daemon process metrics")
        gpu_percent, gpu_memory_used = row.get("gpu_percent"), row.get("gpu_memory_used")
        if gpu_percent is not None and (not _nonnegative_number(gpu_percent) or gpu_percent > 100):
            raise DaemonProtocolError("Invalid daemon process GPU utilization")
        if gpu_memory_used is not None and not _byte_count(gpu_memory_used):
            raise DaemonProtocolError("Invalid daemon process GPU memory")
        name = row.get("name")
        if name is not None and (not isinstance(name, str) or not name):
            raise DaemonProtocolError("Invalid daemon process name")
        policy = row.get("planned_policy")
        status = row.get("probalance_status")
        if status not in (None, "throttled", "restoring"):
            raise DaemonProtocolError("Invalid daemon ProBalance status")
        current_affinity, always_affinity = (row.get(key) for key in ("current_affinity", "always_affinity"))
        if any(value is not None and (not isinstance(value, str) or not value.strip())
               for value in (current_affinity, always_affinity)):
            raise DaemonProtocolError("Invalid daemon process affinity")
        variants = row.get("affinity_variants")
        if variants is not None and (type(variants) is not int or not 2 <= variants <= 65_535):
            raise DaemonProtocolError("Invalid daemon process affinity variants")
        always_nice = row.get("always_nice")
        io_current = row.get("current_ionice")
        if io_current is not None and (
            not isinstance(io_current, list) or len(io_current) != 2
            or any(type(value) is not int for value in io_current)
            or not 0 <= io_current[0] <= 3
            or not 0 <= io_current[1] <= (7 if io_current[0] in (1, 2) else 0)
        ):
            raise DaemonProtocolError("Invalid daemon process I/O priority")
        io_always = row.get("always_ionice")
        if io_always is not None:
            if not isinstance(io_always, dict):
                raise DaemonProtocolError("Invalid daemon process I/O priority rule")
            io_class, io_level = io_always.get("class"), io_always.get("level")
            if (type(io_class) is not int or not 0 <= io_class <= 3
                    or (io_level is not None and (
                        type(io_level) is not int or not 0 <= io_level <= 7))):
                raise DaemonProtocolError("Invalid daemon process I/O priority rule")
            io_always = (io_class, io_level)
        in_game = row.get("in_game", False)
        if type(in_game) is not bool:
            raise DaemonProtocolError("Invalid daemon process game status")
        return cls(
            row["pid"], row["start_time_ticks"], row["parent_pid"], comm, tuple(uids),
            row["nice"], row["mem_rss"], float(cpu),
            None if gpu_percent is None else float(gpu_percent), gpu_memory_used, name,
            None if policy is None else DaemonPolicy.from_wire(policy), status,
            current_affinity=current_affinity, affinity_variants=variants,
            always_affinity=always_affinity,
            always_nice=None if always_nice is None else LaunchNice.from_wire(always_nice),
            current_ionice=None if io_current is None else tuple(io_current),
            always_ionice=io_always,
            in_game=in_game,
        )


@dataclass(frozen=True)
class DaemonRam:
    """System memory usage, in bytes and percent."""

    used: int
    total: int
    percent: float

    @classmethod
    def from_wire(cls, row):
        if (not isinstance(row, dict) or not _byte_count(row.get("used"))
                or not _byte_count(row.get("total")) or not _nonnegative_number(row.get("percent"))):
            raise DaemonProtocolError("Invalid daemon RAM sample")
        return cls(row["used"], row["total"], float(row["percent"]))


@dataclass(frozen=True)
class DaemonGpu:
    """Device-level GPU metrics with optional readings."""

    id: str
    name: str
    utilization: float | None
    memory_used: int | None
    memory_total: int | None

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict) or not all(isinstance(row.get(key), str) for key in ("id", "name")):
            raise DaemonProtocolError("Invalid daemon GPU sample")
        utilization, used, total = row.get("utilization"), row.get("memory_used"), row.get("memory_total")
        if ((utilization is not None and not _nonnegative_number(utilization))
                or any(value is not None and not _byte_count(value) for value in (used, total))):
            raise DaemonProtocolError("Invalid daemon GPU metrics")
        return cls(row["id"], row["name"], None if utilization is None else float(utilization), used, total)


@dataclass(frozen=True)
class DaemonHardware:
    """One system hardware sample indexed by Linux CPU ID and GPU device."""

    cpu_percent: tuple[float | None, ...] | None
    ram: DaemonRam | None
    gpus: tuple[DaemonGpu, ...] | None
    cpu_mhz: tuple[float | None, ...] | None = None

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict):
            raise DaemonProtocolError("Invalid daemon hardware sample")
        cpu, ram, gpus = row.get("cpu_percent"), row.get("ram"), row.get("gpus")
        speed = row.get("cpu_mhz")
        if cpu is not None and (not isinstance(cpu, list) or any(
            value is not None and not _nonnegative_number(value) for value in cpu
        )):
            raise DaemonProtocolError("Invalid daemon CPU sample")
        if speed is not None and (not isinstance(speed, list) or not speed or any(
            value is not None and (not _nonnegative_number(value) or value > 10_000)
            for value in speed
        )):
            raise DaemonProtocolError("Invalid daemon CPU speed")
        if gpus is not None and not isinstance(gpus, list):
            raise DaemonProtocolError("Invalid daemon GPU list")
        return cls(None if cpu is None else tuple(None if value is None else float(value) for value in cpu),
                   None if ram is None else DaemonRam.from_wire(ram),
                   None if gpus is None else tuple(DaemonGpu.from_wire(gpu) for gpu in gpus),
                   None if speed is None else tuple(None if value is None else float(value) for value in speed))


@dataclass(frozen=True)
class DaemonGame:
    """Public fields of one daemon-owned game session."""

    id: str
    owner_uid: int
    root_pid: int
    name: str

    @classmethod
    def from_wire(cls, row):
        if (not isinstance(row, dict) or not isinstance(row.get("id"), str)
                or not isinstance(row.get("name"), str) or type(row.get("owner_uid")) is not int
                or not 0 <= row["owner_uid"] < 2**32 or type(row.get("root_pid")) is not int
                or not 0 < row["root_pid"] < 2**32):
            raise DaemonProtocolError("Invalid daemon game session")
        return cls(row["id"], row["owner_uid"], row["root_pid"], row["name"])


@dataclass(frozen=True)
class LaunchNice:
    """An absolute nice target or an offset from the wrapper's inherited value."""

    kind: str
    value: int
    floor: int = -15
    ceiling: int = 19

    @classmethod
    def from_wire(cls, row):
        def valid_nice(value):
            return type(value) is int and -20 <= value <= 19

        if isinstance(row, dict) and row.get("type") == "absolute":
            value = row.get("value")
            if valid_nice(value):
                return cls("absolute", value)
        if isinstance(row, dict) and row.get("type") == "offset":
            offset, floor, ceiling = row.get("offset"), row.get("floor"), row.get("ceiling")
            if (type(offset) is int and -(2**31) <= offset < 2**31
                    and valid_nice(floor) and valid_nice(ceiling) and floor <= ceiling):
                return cls("offset", offset, floor, ceiling)
        raise DaemonProtocolError("Invalid daemon launch nice value")


@dataclass(frozen=True)
class DaemonPolicy:
    """Proposed affinity and priority policy from the daemon's committed revision."""

    affinity_kind: str | None
    affinity_cpulist: str | None
    nice: LaunchNice | None
    ionice: tuple[int, int | None] | None

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict):
            raise DaemonProtocolError("Invalid planned daemon policy")
        affinity, nice, ionice = (row.get(field) for field in ("affinity", "nice", "ionice"))
        if affinity is not None and (
            not isinstance(affinity, dict) or affinity.get("kind") not in ("always", "default")
            or not isinstance(affinity.get("cpulist"), str) or not affinity["cpulist"]
        ):
            raise DaemonProtocolError("Invalid planned daemon affinity")
        io_policy = None
        if ionice is not None:
            if not isinstance(ionice, dict):
                raise DaemonProtocolError("Invalid planned daemon I/O priority")
            cls_num, level = ionice.get("class"), ionice.get("level")
            if type(cls_num) is not int or not 0 <= cls_num <= 3 or (
                level is not None and (type(level) is not int or not 0 <= level <= 7)
            ):
                raise DaemonProtocolError("Invalid planned daemon I/O priority")
            io_policy = (cls_num, level)
        return cls(
            None if affinity is None else affinity["kind"],
            None if affinity is None else affinity["cpulist"],
            None if nice is None else LaunchNice.from_wire(nice),
            io_policy,
        )


@dataclass(frozen=True)
class LaunchPlacement:
    """Typed one-time launch placement returned with private game registration."""

    affinity: frozenset[int] | None = None
    nice: LaunchNice | None = None
    warnings: tuple[str, ...] = ()

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict) or not {"affinity", "nice", "warnings"} <= row.keys():
            raise DaemonProtocolError("Missing daemon launch placement")
        cpus, nice, warnings = row["affinity"], row["nice"], row["warnings"]
        if cpus is not None and (
            not isinstance(cpus, list) or not 1 <= len(cpus) <= 2**16
            or any(type(cpu) is not int or not 0 <= cpu < 2**16 for cpu in cpus)
            or any(first >= second for first, second in zip(cpus, cpus[1:]))
        ):
            raise DaemonProtocolError("Invalid daemon launch affinity")
        if (not isinstance(warnings, list) or len(warnings) > 2
                or any(warning not in ("invalid_affinity", "invalid_nice") for warning in warnings)):
            raise DaemonProtocolError("Invalid daemon launch placement warnings")
        return cls(
            None if cpus is None else frozenset(cpus),
            None if nice is None else LaunchNice.from_wire(nice), tuple(warnings),
        )


@dataclass(frozen=True)
class GameRegistration:
    """A private reply for the launcher and its descendants."""

    id: str
    token: str
    placement: LaunchPlacement | None = None


@dataclass(frozen=True)
class DaemonScheduler:
    """Scheduler state and the last settings revision successfully applied."""

    state: str
    applied_revision: int | None
    observed_preference: str | None = None

    @classmethod
    def from_wire(cls, row):
        if not isinstance(row, dict) or row.get("state") not in (
            "disabled", "waiting_for_games", "applied", "unavailable", "error",
        ):
            raise DaemonProtocolError("Invalid daemon scheduler state")
        revision = row.get("applied_revision")
        if revision is not None and (type(revision) is not int or revision < 0):
            raise DaemonProtocolError("Invalid daemon scheduler revision")
        mode = row.get("observed_preference")
        if mode not in (None, "cache", "frequency"):
            raise DaemonProtocolError("Invalid observed daemon scheduler preference")
        return cls(row["state"], revision, mode)


@dataclass(frozen=True)
class RuntimeSnapshot:
    """One polling attempt, with None for a process sample that was unavailable."""

    instance: str
    generation: int
    settings_revision: int
    processes: tuple[DaemonProcess, ...] | None
    hardware: DaemonHardware | None = None
    games: tuple[DaemonGame, ...] = ()
    games_verified: bool = False
    scheduler: DaemonScheduler | None = None


class DaemonProtocolError(Exception):
    """The daemon returned a response this client cannot use."""


class SettingsRejected(Exception):
    """The daemon rejected the connection or request."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class SettingsConflict(Exception):
    """A different editor committed a newer revision first."""

    def __init__(self, current):
        super().__init__(f"Settings changed to revision {current.revision}")
        self.current = current


class DaemonClient:
    """Use one connection per edit and a dedicated connection for updates."""

    def __init__(self, path=SOCKET_PATH, *, server_uid=0, timeout=3):
        self._path = path
        self._server_uid = server_uid
        self._timeout = timeout

    @contextmanager
    def _connect(self, message_type, **fields):
        request = json.dumps({"version": PROTOCOL_VERSION, "type": message_type, **fields},
                             allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(request) > MAX_MESSAGE_BYTES:
            raise ValueError("Daemon request is too large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(self._timeout)
            connection.connect(str(self._path))
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                _PEER_CREDENTIALS.size)
            pid, uid, _ = _PEER_CREDENTIALS.unpack(credentials)
            if uid != self._server_uid and not (
                self._server_uid == 0
                and _is_namespaced_system_listener(Path(self._path), pid, uid)
            ):
                raise PermissionError("Unexpected Process Lasso daemon UID")
            connection.sendall(request + b"\n")
            with connection.makefile("rb") as reader:
                yield connection, reader

    @staticmethod
    def _receive(reader, allowed_types):
        line = reader.readline(MAX_MESSAGE_BYTES + 2)
        if not line:
            raise ConnectionError("Process Lasso daemon disconnected")
        if len(line) > MAX_MESSAGE_BYTES + 1 or not line.endswith(b"\n"):
            raise DaemonProtocolError("Invalid daemon response frame")
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise DaemonProtocolError("Invalid daemon response JSON") from exc
        if not isinstance(message, dict) or type(message.get("version")) is not int:
            raise DaemonProtocolError("Missing daemon protocol version")
        if message["version"] != PROTOCOL_VERSION:
            raise DaemonProtocolError("Unsupported daemon protocol version")
        response_type = message.get("type")
        if response_type == "error":
            code, description = message.get("code"), message.get("message")
            if isinstance(code, str) and isinstance(description, str):
                raise SettingsRejected(code, description)
        if response_type not in allowed_types:
            raise DaemonProtocolError("Unexpected daemon response type")
        return message

    @classmethod
    def _receive_settings(cls, reader, allowed_types):
        message = cls._receive(reader, allowed_types)
        revision, settings = message.get("revision"), message.get("settings")
        if type(revision) is not int or revision < 0 or not isinstance(settings, dict):
            raise DaemonProtocolError("Invalid daemon settings snapshot")
        return message["type"], SettingsSnapshot(revision, settings)

    @classmethod
    def _receive_runtime(cls, reader):
        message = cls._receive(reader, ("runtime",))
        instance, generation = message.get("instance"), message.get("generation")
        revision, processes = message.get("settings_revision"), message.get("processes")
        if (not isinstance(instance, str) or not instance or type(generation) is not int
                or generation < 1 or type(revision) is not int or revision < 0
                or "processes" not in message or (processes is not None and not isinstance(processes, list))):
            raise DaemonProtocolError("Invalid daemon runtime snapshot")
        records = None if processes is None else tuple(DaemonProcess.from_wire(row) for row in processes)
        hardware = message.get("hardware")
        games = message.get("games", [])
        games_verified = message.get("games_verified", False)
        if not isinstance(games, list) or type(games_verified) is not bool:
            raise DaemonProtocolError("Invalid daemon game list")
        scheduler = message.get("scheduler")
        return RuntimeSnapshot(instance, generation, revision, records,
                               None if hardware is None else DaemonHardware.from_wire(hardware),
                               tuple(DaemonGame.from_wire(game) for game in games), games_verified,
                               None if scheduler is None else DaemonScheduler.from_wire(scheduler))

    @staticmethod
    def _interrupt(connection):
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            # A concurrent disconnect or context exit already unblocked it.
            pass

    def signal_process(self, instance, process, signal):
        """Ask the system daemon to signal an exact process lifetime owned by this account."""
        if signal not in ("terminate", "kill"):
            raise ValueError("Unsupported process signal")
        with self._connect(
            "signal_process", instance=instance, pid=process.pid,
            start_time_ticks=process.start_time_ticks, signal=signal,
        ) as (_, reader):
            self._receive(reader, ("process_signaled",))

    def renice_process(self, instance, process, nice):
        """Request a one-time nice change for the selected own-account process lifetime."""
        if type(nice) is not int or not -20 <= nice <= 19:
            raise ValueError("Nice must be between -20 and 19")
        with self._connect(
            "renice_process", instance=instance, pid=process.pid,
            start_time_ticks=process.start_time_ticks, nice=nice,
        ) as (_, reader):
            self._receive(reader, ("process_reniced",))

    def set_process_affinity(self, instance, process, cpulist):
        """Request an affinity change for a selected own-account process lifetime."""
        if not isinstance(cpulist, str) or not cpulist.strip():
            raise ValueError("Select at least one CPU")
        with self._connect(
            "set_process_affinity", instance=instance, pid=process.pid,
            start_time_ticks=process.start_time_ticks, cpulist=cpulist,
        ) as (_, reader):
            self._receive(reader, ("process_affinity_set",))

    def set_process_ionice(self, instance, process, io_class, level=0):
        """Request an I/O priority change for a selected own-account process lifetime."""
        if type(io_class) is not int or not 0 <= io_class <= 3:
            raise ValueError("Unsupported I/O priority class")
        if type(level) is not int or not 0 <= level <= 7 or (io_class in (0, 3) and level):
            raise ValueError("Invalid priority level for this I/O class")
        with self._connect(
            "set_process_ionice", instance=instance, pid=process.pid,
            start_time_ticks=process.start_time_ticks, level=level, **{"class": io_class},
        ) as (_, reader):
            self._receive(reader, ("process_ionice_set",))

    @staticmethod
    def _settings_scope(scope):
        """Return account wire selection; omit shared for v1 compatibility (PLL-ACCOUNT)."""
        if scope not in ("shared", "account"):
            raise ValueError("Unsupported settings scope")
        return {"scope": scope} if scope == "account" else {}

    def get_settings(self, *, scope="shared"):
        """Read committed settings in shared or peer-account scope (PLL-ACCOUNT)."""
        with self._connect("get", **self._settings_scope(scope)) as (_, reader):
            return self._receive_settings(reader, ("snapshot",))[1]

    def patch_settings(self, base_revision, changes, *, scope="shared"):
        """Commit section changes at a revision in the selected scope (PLL-ACCOUNT)."""
        with self._connect("patch", base_revision=base_revision, changes=changes,
                           **self._settings_scope(scope)) as (_, reader):
            response_type, current = self._receive_settings(reader, ("committed", "conflict"))
            if response_type == "conflict":
                raise SettingsConflict(current)
            return current

    @contextmanager
    def subscribe_settings(self, *, scope="shared"):
        """Yield scoped snapshots and an interrupt callback (PLL-ACCOUNT).

        The initial snapshot uses the request timeout. A healthy subscription
        may be idle indefinitely. Callers waiting off-thread can interrupt it
        through the second yielded value and then leave the context.
        """
        with self._connect("subscribe", **self._settings_scope(scope)) as (connection, reader):
            initial = self._receive_settings(reader, ("snapshot",))[1]
            connection.settimeout(None)

            def snapshots():
                yield initial
                previous = initial.revision
                while True:
                    current = self._receive_settings(reader, ("committed",))[1]
                    if current.revision <= previous:
                        raise DaemonProtocolError("Daemon settings revision did not advance")
                    previous = current.revision
                    yield current

            yield snapshots(), lambda: self._interrupt(connection)

    def get_runtime(self):
        """Read the most recent polling attempt from the single runtime owner."""
        with self._connect("get_runtime") as (_, reader):
            return self._receive_runtime(reader)

    def get_threads(self, instance, pid, start_time_ticks):
        """Read the selected process lifetime without subscribing or changing any process."""
        with self._connect("get_threads", instance=instance, pid=pid,
                           start_time_ticks=start_time_ticks) as (_, reader):
            message = self._receive(reader, ("threads",))
        records, complete = message.get("threads"), message.get("complete")
        if not isinstance(records, list) or type(complete) is not bool:
            raise DaemonProtocolError("Invalid thread snapshot")
        threads = tuple(DaemonThread.from_wire(row) for row in records)
        if len({row.tid for row in threads}) != len(threads):
            raise DaemonProtocolError("Duplicate thread ID")
        return ThreadSnapshot(time.monotonic(), threads, complete)

    def register_game(self, name, *, settings_revision=None, profile_id=None):
        """Register this process and optionally request a placement from a committed revision."""
        fields = {"name": name}
        if settings_revision is not None:
            fields["placement"] = {"settings_revision": settings_revision, "profile_id": profile_id}
        with self._connect("register_game", **fields) as (_, reader):
            message = self._receive(reader, ("game_registered",))
        game_id, token = message.get("id"), message.get("token")
        if (not isinstance(game_id, str) or not game_id or not isinstance(token, str)
                or not token or len(token) > 128 or "\0" in token):
            raise DaemonProtocolError("Invalid daemon game registration")
        placement = (
            None if settings_revision is None else LaunchPlacement.from_wire(message.get("placement"))
        )
        return GameRegistration(game_id, token, placement)

    @contextmanager
    def subscribe_runtime(self):
        """Yield runtime samples and a callback to interrupt an idle read.

        A slow reader can miss intervening generations. Reopening the connection
        starts from the daemon's latest generation and instance identifier.
        """
        with self._connect("subscribe_runtime") as (connection, reader):
            initial = self._receive_runtime(reader)
            connection.settimeout(None)

            def snapshots():
                yield initial
                previous = initial.generation
                while True:
                    current = self._receive_runtime(reader)
                    if current.instance != initial.instance or current.generation <= previous:
                        raise DaemonProtocolError("Invalid daemon runtime stream sequence")
                    previous = current.generation
                    yield current

            yield snapshots(), lambda: self._interrupt(connection)
