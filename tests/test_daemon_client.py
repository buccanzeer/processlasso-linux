import json
import os
from pathlib import Path
import queue
import socket
import tempfile
import threading
import unittest

from daemon_client import (
    DaemonClient,
    DaemonProtocolError,
    SettingsConflict,
    SettingsRejected,
    SettingsSnapshot,
)


def response(kind, **fields):
    return json.dumps({"type": kind, "version": 1, **fields}).encode() + b"\n"


class DaemonClientTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(temp) / "test.sock"
        self.listener = self.enterContext(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
        self.listener.bind(str(self.path))
        self.listener.listen(1)
        self.listener.settimeout(2)
        self.client = DaemonClient(self.path, server_uid=os.getuid(), timeout=2)

    def serve(self, *frames, wait_for_disconnect=False):
        received = queue.Queue()

        def run_server():
            try:
                connection, _ = self.listener.accept()
                with connection, connection.makefile("rb") as reader:
                    connection.settimeout(2)
                    request = reader.readline()
                    if request:
                        received.put(json.loads(request))
                        for frame in frames:
                            connection.sendall(frame)
                        if wait_for_disconnect:
                            received.put(reader.read(1))
                    else:
                        received.put(None)
            except Exception as exc:
                received.put(exc)

        worker = threading.Thread(target=run_server, daemon=True)
        worker.start()

        def join():
            worker.join(3)
            self.assertFalse(worker.is_alive())

        self.addCleanup(join)
        return received

    def test_get_snapshot(self):
        settings = {"monitor": {"interval_ms": 1000}}
        received = self.serve(response("snapshot", revision=3, settings=settings))
        self.assertEqual(self.client.get_settings(), SettingsSnapshot(3, settings))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "get"})

    def test_subscription_consumes_initial_and_live_settings(self):
        initial = response("snapshot", revision=3, settings={})
        update = response("committed", revision=4, settings={"features": {}})
        received = self.serve(initial, update)
        with self.client.subscribe_settings() as (snapshots, _):
            self.assertEqual(next(snapshots), SettingsSnapshot(3, {}))
            self.assertEqual(next(snapshots), SettingsSnapshot(4, {"features": {}}))
            with self.assertRaises(ConnectionError):
                next(snapshots)
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "subscribe"})

    def test_patch_conflict_carries_current_settings(self):
        settings = {"probalance": {"enabled": False}}
        changes = {"monitor": {"interval_ms": 1000}}
        received = self.serve(response("conflict", revision=4, settings=settings))
        with self.assertRaises(SettingsConflict) as conflict:
            self.client.patch_settings(3, changes)
        self.assertEqual(conflict.exception.current, SettingsSnapshot(4, settings))
        self.assertEqual(received.get(timeout=2), {
            "type": "patch", "version": 1, "base_revision": 3, "changes": changes,
        })

    def test_subscription_can_interrupt_an_idle_reader(self):
        initial = response("snapshot", revision=0, settings={})
        received = self.serve(initial, wait_for_disconnect=True)
        stopped = queue.Queue()

        def read_next(snapshots):
            try:
                next(snapshots)
            except Exception as exc:
                stopped.put(exc)

        with self.client.subscribe_settings() as (snapshots, interrupt):
            self.assertEqual(next(snapshots), SettingsSnapshot(0, {}))
            reader = threading.Thread(target=read_next, args=(snapshots,), daemon=True)
            reader.start()
            interrupt()
            reader.join(2)
            self.assertFalse(reader.is_alive())
            self.assertIsInstance(stopped.get(timeout=2), ConnectionError)
        self.assertEqual(received.get(timeout=2)["type"], "subscribe")
        self.assertEqual(received.get(timeout=2), b"")

    def test_daemon_error_preserves_code(self):
        self.serve(response("error", code="invalid_settings", message="Invalid settings"))
        with self.assertRaises(SettingsRejected) as rejection:
            self.client.patch_settings(0, {"invalid": {}})
        self.assertEqual(rejection.exception.code, "invalid_settings")

    def test_rejects_unexpected_server_uid_before_sending_request(self):
        received = self.serve()
        client = DaemonClient(self.path, server_uid=os.getuid() + 1, timeout=2)
        with self.assertRaises(PermissionError):
            client.get_settings()
        self.assertIsNone(received.get(timeout=2))

    def test_malformed_frame_fails(self):
        self.serve(b'{"version":1, "type":"snapshot"}')
        with self.assertRaises(DaemonProtocolError):
            self.client.get_settings()


if __name__ == "__main__":
    unittest.main()
