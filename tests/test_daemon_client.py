import json
import os
from pathlib import Path
import queue
import socket
import stat
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from daemon_client import (
    SOCKET_PATH,
    DaemonClient,
    DaemonGame,
    DaemonGpu,
    DaemonHardware,
    DaemonProcess,
    DaemonRam,
    DaemonProtocolError,
    DaemonScheduler,
    GameRegistration,
    LaunchNice,
    LaunchPlacement,
    RuntimeSnapshot,
    SettingsConflict,
    SettingsRejected,
    SettingsSnapshot,
    _is_namespaced_system_listener,
)


def response(kind, **fields):
    return json.dumps({"type": kind, "version": 1, **fields}).encode() + b"\n"


def runtime_response(generation, processes, instance="daemon-instance"):
    return response("runtime", instance=instance, generation=generation,
                    settings_revision=2, processes=processes)


class NamespacedListenerTests(unittest.TestCase):
    def test_requires_systemd_peer_and_protected_socket(self):
        directory = stat.S_IFDIR | 0o755
        endpoint = stat.S_IFSOCK | 0o660
        cases = (
            ("streaming", SOCKET_PATH, 1, 65534, "1501 1501 1\n", directory, endpoint, True),
            ("different path", Path("/tmp/daemon.sock"), 1, 65534, "1501 1501 1\n", directory, endpoint, False),
            ("different process", SOCKET_PATH, 50, 65534, "1501 1501 1\n", directory, endpoint, False),
            ("different owner", SOCKET_PATH, 1, 1501, "1501 1501 1\n", directory, endpoint, False),
            ("root mapped", SOCKET_PATH, 1, 65534, "0 0 4294967295\n", directory, endpoint, False),
            ("host root mapped", SOCKET_PATH, 1, 65534, "1501 0 1\n", directory, endpoint, False),
            ("empty map", SOCKET_PATH, 1, 65534, "", directory, endpoint, False),
            ("writable parent", SOCKET_PATH, 1, 65534, "1501 1501 1\n", directory | 0o020, endpoint, False),
            ("symlink", SOCKET_PATH, 1, 65534, "1501 1501 1\n", directory, stat.S_IFLNK | 0o777, False),
        )
        for label, path, pid, uid, uid_map, parent_mode, mode, allowed in cases:
            with self.subTest(label):
                def proc_file(item, *, encoding):
                    return uid_map if item == Path("/proc/self/uid_map") else "65534\n"

                def socket_metadata(item):
                    return SimpleNamespace(st_uid=65534, st_mode=mode if item == SOCKET_PATH else parent_mode)

                with (patch.object(Path, "read_text", autospec=True, side_effect=proc_file),
                      patch.object(Path, "lstat", autospec=True, side_effect=socket_metadata),
                      patch("os.geteuid", return_value=1501)):
                    self.assertEqual(_is_namespaced_system_listener(path, pid, uid), allowed)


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

    def test_account_get_selects_peer_scope(self):
        """Account get adds only the scope selector to the existing request (PLL-ACCOUNT)."""
        settings = {"game_mode": {"environment": ["PLAYER=one"]}}
        received = self.serve(response("snapshot", revision=9, settings=settings))
        self.assertEqual(self.client.get_settings(scope="account"), SettingsSnapshot(9, settings))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "get", "scope": "account"})

    def test_account_patch_and_subscribe_keep_existing_response_shapes(self):
        """Account streams and commits retain independent revision wire shapes (PLL-ACCOUNT)."""
        changes = {"game_mode": {"environment": ["PLAYER=two"]}}
        received = self.serve(response("committed", revision=10, settings=changes))
        self.assertEqual(self.client.patch_settings(9, changes, scope="account"), SettingsSnapshot(10, changes))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "patch", "scope": "account",
                                                 "base_revision": 9, "changes": changes})
        received = self.serve(response("snapshot", revision=10, settings=changes))
        with self.client.subscribe_settings(scope="account") as (snapshots, _):
            self.assertEqual(next(snapshots), SettingsSnapshot(10, changes))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "subscribe", "scope": "account"})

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

    def test_renice_sends_a_bounded_value_and_process_lifetime(self):
        process = DaemonProcess(17, 237, 1, "test", (1000,) * 4, 0, 4096, 0.0)
        with self.assertRaises(ValueError):
            self.client.renice_process("instance", process, 20)
        reply = self.serve(response("process_reniced"))
        self.client.renice_process("instance", process, -5)
        self.assertEqual(reply.get(timeout=2), {
            "version": 1, "type": "renice_process", "instance": "instance", "pid": 17,
            "start_time_ticks": 237, "nice": -5,
        })

    def test_affinity_and_io_requests_include_exact_process_lifetime(self):
        process = DaemonProcess(17, 237, 1, "test", (1000,) * 4, 0, 4096, 0.0)
        with self.assertRaises(ValueError):
            self.client.set_process_affinity("instance", process, " ")
        with self.assertRaises(ValueError):
            self.client.set_process_ionice("instance", process, 3, 4)

        reply = self.serve(response("process_affinity_set"))
        self.client.set_process_affinity("instance", process, "0-3,8")
        identity = {"version": 1, "instance": "instance", "pid": 17, "start_time_ticks": 237}
        self.assertEqual(reply.get(timeout=2), {
            **identity, "type": "set_process_affinity", "cpulist": "0-3,8",
        })

        reply = self.serve(response("error", code="process_action_partial", message="Some threads changed"))
        with self.assertRaises(SettingsRejected) as rejection:
            self.client.set_process_ionice("instance", process, 2, 4)
        self.assertEqual(rejection.exception.code, "process_action_partial")
        self.assertEqual(reply.get(timeout=2), {
            **identity, "type": "set_process_ionice", "class": 2, "level": 4,
        })

    def test_thread_request_selects_lifetime_and_validates_task_metrics(self):
        row = dict(tid=56, start_time_ticks=23, comm="render", cpu_seconds=1.25,
                   nice=-5, affinity="0-2", ionice=[2, 4])
        received = self.serve(response("threads", complete=False, threads=[row]))
        result = self.client.get_threads("daemon", 42, 20)
        self.assertEqual(received.get(timeout=2), dict(version=1, type="get_threads",
                         instance="daemon", pid=42, start_time_ticks=20))
        self.assertFalse(result.complete)
        self.assertEqual(result.threads[0].ionice, (2, 4))
        self.assertEqual(result.threads[0].cpu_seconds, 1.25)
        for bad in ([row, row], [dict(row, tid=True)], [dict(row, cpu_seconds=-1)],
                    [dict(row, ionice=[1, 8])], [dict(row, affinity=[])], [None]):
            self.serve(response("threads", complete=True, threads=bad))
            with self.assertRaises(DaemonProtocolError):
                self.client.get_threads("daemon", 42, 20)

    def test_runtime_get_parses_process_identity_and_metrics(self):
        row = {"pid": 17, "parent_pid": 1, "start_time_ticks": 237, "comm": "demo",
               "uids": [1000, 1000, 1000, 1000], "nice": -1, "mem_rss": 4096,
               "cpu_percent": 12.5}
        received = self.serve(runtime_response(4, [row]))
        process = DaemonProcess(17, 237, 1, "demo", (1000, 1000, 1000, 1000), -1, 4096, 12.5)
        self.assertEqual(self.client.get_runtime(), RuntimeSnapshot("daemon-instance", 4, 2, (process,)))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "get_runtime"})

    def test_process_gpu_metrics_preserve_zero_and_missing_counters(self):
        row = {"pid": 17, "start_time_ticks": 237, "parent_pid": 1, "comm": "demo",
               "uids": [1000] * 4, "nice": 0, "mem_rss": 4096, "cpu_percent": 0.0,
               "gpu_percent": 0.0}
        self.serve(runtime_response(1, [row]))
        process = self.client.get_runtime().processes[0]
        self.assertEqual(process.gpu_percent, 0.0)
        self.assertIsNone(process.gpu_memory_used)
        with self.assertRaises(DaemonProtocolError):
            DaemonProcess.from_wire(dict(row, gpu_memory_used=True))
        with self.assertRaises(DaemonProtocolError):
            DaemonProcess.from_wire(dict(row, gpu_percent=200))

    def test_runtime_decodes_planned_policy_without_applying_settings_locally(self):
        row = {"pid": 17, "start_time_ticks": 237, "parent_pid": 1, "comm": "Main",
               "name": "Game.exe", "uids": [1000] * 4, "nice": 0, "mem_rss": 4096,
               "cpu_percent": 0.0, "probalance_status": "restoring", "planned_policy": {
                   "affinity": {"kind": "default", "cpulist": "0-3"},
                   "nice": {"type": "offset", "offset": -2, "floor": -5, "ceiling": 10},
                   "ionice": {"class": 2, "level": 3},
               }}
        self.serve(runtime_response(1, [row]))
        process = self.client.get_runtime().processes[0]
        self.assertEqual(process.name, "Game.exe")
        self.assertEqual(process.planned_policy.affinity_cpulist, "0-3")
        self.assertEqual(process.planned_policy.nice.value, -2)
        self.assertEqual(process.planned_policy.ionice, (2, 3))
        self.assertEqual(process.probalance_status, "restoring")

    def test_runtime_subscription_distinguishes_unavailable_and_empty(self):
        received = self.serve(runtime_response(1, None), runtime_response(4, []))
        with self.client.subscribe_runtime() as (snapshots, _):
            unavailable, empty = next(snapshots), next(snapshots)
            self.assertIsNone(unavailable.processes)
            self.assertEqual(empty.processes, ())
            self.assertEqual((unavailable.generation, empty.generation), (1, 4))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "subscribe_runtime"})

    def test_runtime_stream_rejects_instance_change(self):
        self.serve(runtime_response(1, None), runtime_response(2, [], instance="other-daemon"))
        with self.client.subscribe_runtime() as (snapshots, _):
            next(snapshots)
            with self.assertRaises(DaemonProtocolError):
                next(snapshots)

    def test_runtime_stream_rejects_nonadvancing_generation(self):
        self.serve(runtime_response(4, []), runtime_response(4, []))
        with self.client.subscribe_runtime() as (snapshots, _):
            next(snapshots)
            with self.assertRaises(DaemonProtocolError):
                next(snapshots)

    def test_process_state_decodes_current_affinity_saved_rules_and_membership(self):
        row = {"pid": 54, "start_time_ticks": 430, "parent_pid": 2, "comm": "game",
               "uids": [1000] * 4, "nice": 5, "mem_rss": 64, "cpu_percent": 0.0}
        old = DaemonProcess.from_wire(row)
        self.assertIsNone(old.current_affinity)
        self.assertIsNone(old.affinity_variants)
        self.assertIsNone(old.always_affinity)
        self.assertIsNone(old.always_nice)
        self.assertIsNone(old.current_ionice)
        self.assertIsNone(old.always_ionice)
        self.assertFalse(old.in_game)
        enriched = {**row, "current_affinity": "0-7", "affinity_variants": 3,
                    "always_affinity": "2-5",
                    "always_nice": {"type": "absolute", "value": -2},
                    "current_ionice": [2, 4], "always_ionice": {"class": 3, "level": None},
                    "in_game": True}
        self.serve(runtime_response(2, [enriched]))
        process, = self.client.get_runtime().processes
        self.assertEqual(process.current_affinity, "0-7")
        self.assertEqual(process.affinity_variants, 3)
        self.assertEqual(process.always_affinity, "2-5")
        self.assertEqual(process.always_nice, LaunchNice("absolute", -2))
        self.assertEqual(process.current_ionice, (2, 4))
        self.assertEqual(process.always_ionice, (3, None))
        self.assertTrue(process.in_game)
        for key, invalid in (("current_affinity", []), ("always_affinity", ""), ("always_nice", 7),
                             ("in_game", 1), ("affinity_variants", "3"), ("affinity_variants", 1),
                             ("current_ionice", "2/4"), ("current_ionice", [4, 0]),
                             ("current_ionice", [2, 8]), ("always_ionice", 2),
                             ("always_ionice", {"class": 4}),
                             ("always_ionice", {"class": 2, "level": 8})):
            with self.subTest(key=key), self.assertRaises(DaemonProtocolError):
                DaemonProcess.from_wire({**enriched, key: invalid})

    def test_runtime_rejects_malformed_process(self):
        self.serve(runtime_response(4, [{"pid": 13}]))
        with self.assertRaises(DaemonProtocolError):
            self.client.get_runtime()

    def test_runtime_parses_hardware_with_independently_unavailable_counters(self):
        self.serve(response("runtime", instance="daemon-instance", generation=2,
                            settings_revision=2, processes=[], hardware={
                                "cpu_percent": [32, None, 0.0],
                                "cpu_mhz": [3812.5, None, 0],
                                "ram": {"used": 64, "total": 256, "percent": 25},
                                "gpus": [{"id": "pci:001", "name": "GPU", "utilization": None,
                                          "memory_used": None, "memory_total": 1024}],
                            }))
        expected = DaemonHardware((32.0, None, 0.0), DaemonRam(64, 256, 25.0),
                                  (DaemonGpu("pci:001", "GPU", None, None, 1024),),
                                  (3812.5, None, 0.0))
        self.assertEqual(self.client.get_runtime().hardware, expected)

    def test_runtime_rejects_malformed_cpu_speeds(self):
        for speed in ([], ["fast"], [None, -1], [None, 10001.0], {"a": 1}, [True]):
            with self.subTest(speed=speed):
                self.serve(response("runtime", instance="daemon-instance", generation=1,
                                    settings_revision=1, processes=[],
                                    hardware={"cpu_percent": None, "cpu_mhz": speed}))
                with self.assertRaises(DaemonProtocolError):
                    self.client.get_runtime()

    def test_game_registration_sends_only_the_name_and_parses_private_reply(self):
        received = self.serve(response("game_registered", id="game-id", token="marker"))
        self.assertEqual(self.client.register_game("Game"), GameRegistration("game-id", "marker"))
        self.assertEqual(received.get(timeout=2), {"version": 1, "type": "register_game", "name": "Game"})

    def test_game_registration_requests_typed_placement_without_launch_details(self):
        received = self.serve(response("game_registered", id="game-id", token="marker", placement={
            "affinity": [3, 7], "nice": {"type": "offset", "offset": 3, "floor": -15, "ceiling": 19},
            "warnings": [],
        }))
        reply = self.client.register_game("Game", settings_revision=5, profile_id="known")
        self.assertEqual(reply.placement, LaunchPlacement(frozenset({3, 7}), LaunchNice("offset", 3)))
        self.assertEqual(received.get(timeout=2), {
            "version": 1, "type": "register_game", "name": "Game",
            "placement": {"settings_revision": 5, "profile_id": "known"},
        })

    def test_game_registration_rejects_malformed_placement(self):
        self.serve(response("game_registered", id="game-id", token="marker", placement={
            "affinity": [True], "nice": None, "warnings": [],
        }))
        with self.assertRaises(DaemonProtocolError):
            self.client.register_game("Game", settings_revision=0)

    def test_runtime_decodes_only_public_game_fields(self):
        self.serve(response("runtime", instance="daemon-instance", generation=2,
                            settings_revision=2, processes=[], games_verified=True, games=[{
                                "id": "game-id", "owner_uid": 1000, "root_pid": 457, "name": "Game",
                            }]))
        runtime = self.client.get_runtime()
        self.assertEqual(runtime.games, (DaemonGame("game-id", 1000, 457, "Game"),))
        self.assertTrue(runtime.games_verified)

    def test_runtime_reports_scheduler_reconciliation_separately_from_saved_settings(self):
        self.serve(response("runtime", instance="daemon-instance", generation=3,
                            settings_revision=9, processes=[], scheduler={
                                "state": "unavailable", "applied_revision": 7,
                                "observed_preference": "cache",
                            }))
        runtime = self.client.get_runtime()
        self.assertEqual(runtime.settings_revision, 9)
        self.assertEqual(runtime.scheduler, DaemonScheduler("unavailable", 7, "cache"))


if __name__ == "__main__":
    unittest.main()
