"""Client for the local processlasso-linux daemon settings protocol."""

from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import socket
import struct


SOCKET_PATH = Path("/run/processlasso-linux/daemon.sock")
PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 1024 * 1024
_PEER_CREDENTIALS = struct.Struct("3i")


@dataclass(frozen=True)
class SettingsSnapshot:
    """A committed settings document and its revision."""

    revision: int
    settings: dict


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
            _, uid, _ = _PEER_CREDENTIALS.unpack(credentials)
            if uid != self._server_uid:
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
        revision, settings = message.get("revision"), message.get("settings")
        if type(revision) is not int or revision < 0 or not isinstance(settings, dict):
            raise DaemonProtocolError("Invalid daemon settings snapshot")
        return response_type, SettingsSnapshot(revision, settings)

    def get_settings(self):
        """Read the latest committed settings."""
        with self._connect("get") as (_, reader):
            return self._receive(reader, ("snapshot",))[1]

    def patch_settings(self, base_revision, changes):
        """Commit new values for the supplied settings sections."""
        with self._connect("patch", base_revision=base_revision, changes=changes) as (_, reader):
            response_type, current = self._receive(reader, ("committed", "conflict"))
            if response_type == "conflict":
                raise SettingsConflict(current)
            return current

    @contextmanager
    def subscribe_settings(self):
        """Yield an iterator starting with a fresh snapshot, followed by commits.

        The initial snapshot uses the request timeout. A healthy subscription
        may be idle indefinitely. Callers waiting off-thread can interrupt it
        through the second yielded value and then leave the context.
        """
        with self._connect("subscribe") as (connection, reader):
            initial = self._receive(reader, ("snapshot",))[1]
            connection.settimeout(None)

            def snapshots():
                yield initial
                previous = initial.revision
                while True:
                    current = self._receive(reader, ("committed",))[1]
                    if current.revision <= previous:
                        raise DaemonProtocolError("Daemon settings revision did not advance")
                    previous = current.revision
                    yield current

            def interrupt():
                try:
                    connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    # A concurrent disconnect or context exit already unblocked it.
                    pass

            yield snapshots(), interrupt
