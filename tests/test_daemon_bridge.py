"""PLL-STATUS-001: check stream delivery, edits, reconnects, and shutdown.

The fake transport verifies worker-thread calls, Qt-thread signal delivery,
snapshot coalescing, single-edit behavior, and interruption of idle streams.

Boundaries:
- These tests exercise DaemonBridge through its injected client interface.
- The fake transport models daemon streams and settings replies in-process.
"""

from contextlib import contextmanager
import os
import queue
import threading
import time
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from daemon_client import DaemonProcess, RuntimeSnapshot, SettingsConflict, SettingsSnapshot
from gui.daemon_bridge import DaemonBridge


class FakeClient:
    """Inject queue-driven streams; record worker identities and edit calls."""

    def __init__(self):
        """Start both streams with one snapshot and an interruptible idle queue."""
        self.queues = {kind: queue.Queue() for kind in ("settings", "runtime", "account_settings")}
        self.queues["settings"].put(SettingsSnapshot(1, {}))
        self.queues["account_settings"].put(SettingsSnapshot(7, {"game_mode": {"environment": ["ACCOUNT=A"]}}))
        self.queues["runtime"].put(RuntimeSnapshot("test", 1, 1, ()))
        self.calls = {"settings": 0, "runtime": 0, "account_settings": 0}
        self.thread_ids = []
        self.patches = []
        self.process_signals = []
        self.nice_requests = []
        self.patch_entered = threading.Event()
        self.patch_release = threading.Event()
        self.patch_release.set()
        self.patch_result = SettingsSnapshot(2, {"features": {}})

    @contextmanager
    def subscribe(self, kind):
        """Yield a fake iterator whose interrupt wakes an idle consumer."""
        self.calls[kind] += 1
        self.thread_ids.append(threading.get_ident())
        pending = self.queues[kind]

        def snapshots():
            """Consume values or propagate injected stream errors."""
            while True:
                value = pending.get(timeout=3)
                if isinstance(value, Exception):
                    raise value
                yield value

        yield snapshots(), lambda: pending.put(ConnectionError("interrupted"))

    def subscribe_settings(self, *, scope="shared"):
        """Return the settings test stream context."""
        return self.subscribe("account_settings" if scope == "account" else "settings")

    def subscribe_runtime(self):
        """Return the runtime test stream context."""
        return self.subscribe("runtime")

    def patch_settings(self, revision, changes, *, scope="shared"):
        """Capture a single edit and optionally block or raise its reply."""
        self.thread_ids.append(threading.get_ident())
        self.patches.append((revision, changes) if scope == "shared" else (revision, changes, scope))
        self.patch_entered.set()
        if not self.patch_release.wait(3):
            raise TimeoutError("test patch blocked")
        if isinstance(self.patch_result, Exception):
            raise self.patch_result
        return self.patch_result


    def signal_process(self, instance, process, signal):
        self.thread_ids.append(threading.get_ident())
        self.process_signals.append((instance, process, signal))


    def renice_process(self, instance, process, nice):
        self.nice_requests.append((instance, process, nice))
        raise OSError("partial application")


class DaemonBridgeTests(unittest.TestCase):
    """Check the bridge contract with a real Qt event queue and fake transport."""

    @classmethod
    def setUpClass(cls):
        """Keep one Qt application alive for signal delivery."""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """Create and clean up an isolated bridge for each test."""
        self.client = FakeClient()
        self.bridge = DaemonBridge(self.client)
        self.addCleanup(self.bridge.stop)
        self.statuses = []
        self.bridge.status_changed.connect(self.statuses.append)

    def wait_for(self, predicate):
        """Pump Qt until a bounded asynchronous expectation becomes true."""
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            self.app.processEvents()
            if predicate():
                return
            time.sleep(0.005)
        self.fail("Timed out waiting for bridge event")

    def connected(self):
        """Start both subscriptions and await their shared connected state."""
        self.bridge.start()
        self.wait_for(lambda: "connected" in self.statuses and self.bridge._account_status == "connected")

    def test_subscriptions_run_off_qt_and_deliver_on_qt(self):
        received = []
        self.bridge.runtime_received.connect(lambda snapshot: received.append(threading.get_ident()))
        self.connected()
        self.assertEqual(self.client.calls, {"settings": 1, "runtime": 1, "account_settings": 1})
        self.assertEqual(received, [threading.get_ident()])
        self.assertTrue(all(identity != threading.get_ident() for identity in self.client.thread_ids))

    def test_thread_queries_coalesce_and_do_not_occupy_the_edit_slot(self):
        self.connected()
        entered = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        received = []
        callers = []

        def read(instance, pid, start):
            callers.append((threading.get_ident(), pid))
            entered.set()
            release.wait(2)
            if pid == 55:
                raise OSError("gone")
            return pid

        self.client.get_threads = read
        self.bridge.threads_received.connect(lambda key, details: received.append((key, details)))
        self.bridge.refresh_threads({1: ("test", 54, 120)})
        self.assertTrue(entered.wait(1))
        self.bridge.refresh_threads({2: ("test", 57, 300)})
        for _ in range(3):
            self.bridge.refresh_threads({3: ("test", 55, 200)})
        self.assertTrue(self.bridge.submit_settings(1, {"monitor": {}}))
        self.assertTrue(self.client.patch_entered.wait(1))
        release.set()
        self.wait_for(lambda: len(received) == 2)
        self.assertEqual([pid for _, pid in callers], [54, 55])
        self.assertTrue(all(tid != threading.get_ident() for tid, _ in callers))
        self.assertEqual(received[0], (1, 54))
        self.assertIsInstance(received[1][1], OSError)

    def test_account_stream_and_patch_have_separate_channels(self):
        """Account revisions and replies remain distinct from shared settings (PLL-ACCOUNT)."""
        account, shared, replies, shared_replies = [], [], [], []
        self.bridge.account_settings_received.connect(account.append)
        self.bridge.settings_received.connect(shared.append)
        self.bridge.account_settings_result.connect(replies.append)
        self.bridge.settings_result.connect(shared_replies.append)
        self.connected()
        self.assertEqual(account[0].revision, 7)
        self.assertEqual(shared[0].revision, 1)
        changes = {"game_mode": {"environment": ["ACCOUNT=B"]}}
        self.assertTrue(self.bridge.submit_account_settings(7, changes))
        self.wait_for(lambda: bool(replies))
        self.assertEqual(self.client.patches, [(7, changes, "account")])
        self.assertEqual(shared_replies, [])
        self.client.queues["account_settings"].put(ConnectionError("account lost"))
        self.wait_for(lambda: self.bridge._account_status == "disconnected")
        self.assertEqual(self.statuses[-1], "connected")

    def test_runtime_backlog_is_coalesced_before_qt_delivery(self):
        received = []
        self.bridge.runtime_received.connect(received.append)
        self.connected()
        received.clear()
        for generation in range(2, 1002):
            self.client.queues["runtime"].put(RuntimeSnapshot("test", generation, 1, ()))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.bridge._condition:
                snapshot = self.bridge._latest.get("runtime")
            if snapshot is not None and snapshot.generation == 1001:
                break
            time.sleep(0.005)
        else:
            self.fail("Worker did not consume runtime burst")
        self.wait_for(lambda: bool(received))
        self.assertEqual([item.generation for item in received], [1001])

    def test_disconnect_reconnects_only_failed_subscription(self):
        self.connected()
        self.client.queues["runtime"].put(ConnectionError("lost daemon"))
        self.wait_for(lambda: "disconnected" in self.statuses)
        self.wait_for(lambda: self.client.calls["runtime"] == 2)
        self.client.queues["runtime"].put(RuntimeSnapshot("restarted", 1, 1, ()))
        self.wait_for(lambda: self.statuses[-1] == "connected")
        self.assertEqual(self.client.calls["settings"], 1)

    def test_stop_interrupts_both_idle_streams_and_is_idempotent(self):
        self.connected()
        workers = tuple(self.bridge._threads)
        self.bridge.stop()
        self.bridge.stop()
        self.assertTrue(all(not thread.is_alive() for thread in workers))
        self.assertEqual(self.statuses[-1], "stopped")
        self.assertFalse(self.bridge.submit_settings(1, {}))

    def test_edits_are_bounded_copied_and_deliver_exact_conflict(self):
        results = []
        self.bridge.settings_result.connect(results.append)
        self.connected()
        self.client.patch_release.clear()
        conflict = SettingsConflict(SettingsSnapshot(3, {}))
        self.client.patch_result = conflict
        changes = {"features": {"enabled": True}}
        self.assertTrue(self.bridge.submit_settings(1, changes))
        self.assertFalse(self.bridge.submit_settings(1, {}))
        changes["features"]["enabled"] = False
        self.assertTrue(self.client.patch_entered.wait(1))
        self.client.patch_release.set()
        self.wait_for(lambda: bool(results))
        self.assertIs(results[0], conflict)
        self.assertEqual(self.client.patches, [(1, {"features": {"enabled": True}})])
        self.assertNotEqual(self.client.thread_ids[-1], threading.get_ident())

    def test_process_rules_use_shared_patch_with_a_separate_result_channel(self):
        replies, machine_replies = [], []
        self.bridge.process_rules_result.connect(replies.append)
        self.bridge.settings_result.connect(machine_replies.append)
        self.connected()
        rules = [{"process_name": "game", "affinity": "0-3"}]
        self.assertTrue(self.bridge.submit_process_rules(1, rules))
        rules[0]["affinity"] = "1"
        self.wait_for(lambda: bool(replies))
        self.assertEqual(self.client.patches, [(1, {"process_policies": [
            {"process_name": "game", "affinity": "0-3"},
        ]})])
        self.assertEqual(machine_replies, [])

    def test_nice_action_uses_its_own_result_channel_without_replay(self):
        partial, signals = [], []
        self.bridge.process_nice_result.connect(partial.append)
        self.bridge.process_signal_result.connect(signals.append)
        self.connected()
        process = DaemonProcess(17, 655, 2, "test", (1000,) * 4, 0, 100, 0.0)
        self.assertTrue(self.bridge.submit_process_nice("test", process, 12))
        self.wait_for(lambda: bool(partial))
        self.assertIn("partial application", str(partial[0]))
        self.assertEqual(signals, [])
        self.assertEqual(self.client.nice_requests, [("test", process, 12)])

    def test_affinity_and_io_dispatch_to_the_distinct_client_methods(self):
        results = []
        self.bridge.process_control_result.connect(results.append)
        self.connected()
        process = DaemonProcess(17, 655, 2, "test", (1000,) * 4, 0, 100, 0.0)
        denied = PermissionError("I/O class denied")
        with (
            mock.patch.object(self.client, "set_process_affinity", create=True) as affinity,
            mock.patch.object(self.client, "set_process_ionice", create=True, side_effect=denied) as ionice,
        ):
            self.assertTrue(self.bridge.submit_process_affinity("test", process, "1-2"))
            self.wait_for(lambda: len(results) == 1)
            affinity.assert_called_once_with("test", process, "1-2")
            self.assertIs(results[0], affinity.return_value)
            self.assertTrue(self.bridge.submit_process_ionice("test", process, 1, 2))
            self.wait_for(lambda: len(results) == 2)
            ionice.assert_called_once_with("test", process, 1, 2)
            self.assertIs(results[1], denied)

    def test_process_actions_have_distinct_results_and_no_replay(self):
        results, settings = [], []
        self.bridge.process_signal_result.connect(results.append)
        self.bridge.settings_result.connect(settings.append)
        self.connected()
        process = DaemonProcess(17, 655, 2, "test", (1000,) * 4, 0, 100, 0.0)
        self.assertTrue(self.bridge.submit_process_signal("test", process, "terminate"))
        self.wait_for(lambda: bool(results))
        self.assertEqual(results, [None])
        self.assertEqual(settings, [])
        self.assertEqual(self.client.process_signals, [("test", process, "terminate")])
        self.assertNotEqual(self.client.thread_ids[-1], threading.get_ident())

    def test_disconnect_cancels_queued_process_without_changing_stream_kind(self):
        results = []
        self.bridge.process_signal_result.connect(results.append)
        # Hold the request worker until shutdown to force a queued request at disconnect.
        with mock.patch.object(self.bridge, "_perform_request", lambda: self.bridge._stop.wait()):
            self.connected()
        process = DaemonProcess(17, 655, 2, "test", (1000,) * 4, 0, 100, 0.0)
        self.assertTrue(self.bridge.submit_process_signal("test", process, "terminate"))
        self.client.queues["settings"].put(ConnectionError("lost daemon"))
        self.wait_for(lambda: bool(results) and self.client.calls["settings"] == 2)
        self.client.queues["settings"].put(SettingsSnapshot(1, {}))
        self.wait_for(lambda: self.statuses[-1] == "connected")
        self.assertIsInstance(results[0], ConnectionError)
        self.assertEqual(self.client.process_signals, [])

    def test_success_result_and_stop_discards_unread_delivery(self):
        results = []
        self.bridge.settings_result.connect(results.append)
        self.connected()
        self.assertTrue(self.bridge.submit_settings(1, {}))
        self.wait_for(lambda: bool(results))
        self.assertEqual(results, [self.client.patch_result])
        results.clear()
        self.assertTrue(self.bridge.submit_settings(2, {}))
        self.bridge.stop()
        self.app.processEvents()
        self.assertEqual(results, [])
        self.assertIsNone(self.bridge._request)
        self.assertIsNone(self.bridge._result)


if __name__ == "__main__":
    unittest.main()
