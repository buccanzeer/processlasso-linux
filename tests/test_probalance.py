"""Tests for ProBalance safety behavior."""
from __future__ import annotations

import os
import pathlib
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import nice_helper

from probalance import ProBalance, _ProcState
from process_info import ProcessIdentity


class ProBalanceTests(unittest.TestCase):
    def setUp(self):
        """Mark synthetic PID fixtures as caller-owned for M1/M2 tests.

        Most tests in these classes exercise sampling or state transitions rather
        than OS credentials, so this scoped patch preserves their intended inputs.
        """
        ownership = mock.patch("utils.current_user_owns_process", return_value=True)
        ownership.start()
        self.addCleanup(ownership.stop)

    @mock.patch("probalance.utils.set_nice", return_value=True)
    def test_adding_exemption_immediately_restores_throttled_process(self, set_nice):
        config = {
            "enabled": True,
            "cpu_threshold_percent": 1.0,
            "consecutive_seconds": 0,
            "nice_adjustment": 10,
            "nice_floor": 15,
            "exempt_patterns": [],
        }
        probalance = ProBalance(config)
        snapshot = [{
            "pid": 101, "name": "game.exe", "cpu_percent": 100.0, "nice": 0,
        }]
        probalance.tick(snapshot, 1.0)

        probalance.update_config({**config, "exempt_patterns": ["game"]})

        self.assertEqual(
            set_nice.call_args_list,
            [mock.call(101, 10, owned_only=True), mock.call(101, 0, owned_only=True)],
        )
        self.assertEqual(probalance.get_throttled_pids(), set())

    @mock.patch("probalance.utils.set_nice", side_effect=[True, False, True])
    def test_exempt_restore_retries_on_next_tick(self, set_nice):
        config = {
            "enabled": True,
            "cpu_threshold_percent": 1.0,
            "consecutive_seconds": 0,
            "exempt_patterns": [],
        }
        snapshot = [{
            "pid": 101, "name": "game.exe", "cpu_percent": 100.0, "nice": 0,
        }]
        probalance = ProBalance(config)
        probalance.tick(snapshot, 1.0)

        probalance.update_config({**config, "exempt_patterns": ["game"]})
        self.assertEqual(probalance.get_throttled_pids(), {101})

        probalance.tick(snapshot, 1.0)

        self.assertEqual(probalance.get_throttled_pids(), set())
        self.assertEqual(set_nice.call_count, 3)

    @mock.patch("probalance.utils.set_nice", return_value=True)
    def test_disabled_tick_drops_reused_identity_without_restoring_it(self, set_nice):
        probalance = ProBalance({"enabled": False})
        old_identity = ProcessIdentity(101, 1.0)
        probalance._states[old_identity] = _ProcState(
            state="THROTTLED", original_nice=0, throttle_nice=10
        )

        probalance.tick([{
            "pid": 101, "create_time": 2.0, "name": "replacement",
            "cpu_percent": 0.0, "nice": 5,
        }], 1.0)

        set_nice.assert_not_called()
        self.assertEqual(probalance._states, {})

    @mock.patch("probalance.utils.current_user_owns_process", return_value=False)
    @mock.patch("probalance.utils.set_nice", return_value=True)
    def test_disabling_drops_stale_identity_before_immediate_restore(
        self, set_nice, process
    ):
        """Skip restoration and discard saved state when ownership is stale."""
        probalance = ProBalance({"enabled": True})
        probalance._states[ProcessIdentity(101, 1.0)] = _ProcState(
            state="THROTTLED", original_nice=0, throttle_nice=10
        )

        probalance.update_config({"enabled": False})

        set_nice.assert_not_called()
        self.assertEqual(probalance._states, {})

    def test_pid_reuse_does_not_inherit_previous_process_state(self):
        probalance = ProBalance({"enabled": True})
        probalance.tick([{
            "pid": 101, "create_time": 1.0, "name": "old",
            "cpu_percent": 0.0, "nice": 5,
        }], 1.0)

        probalance.tick([{
            "pid": 101, "create_time": 2.0, "name": "replacement",
            "cpu_percent": 0.0, "nice": -5,
        }], 1.0)

        self.assertEqual(
            list(probalance._states),
            [ProcessIdentity(pid=101, create_time=2.0)],
        )
        self.assertEqual(
            probalance._states[ProcessIdentity(101, 2.0)].original_nice,
            -5,
        )
    @mock.patch("probalance.utils.set_nice")
    def test_never_throttles_its_own_process(self, set_nice):
        probalance = ProBalance({
            "enabled": True,
            "cpu_threshold_percent": 1.0,
            "consecutive_seconds": 0,
            "nice_adjustment": 10,
            "nice_floor": 15,
        })

        probalance.tick([{
            "pid": os.getpid(),
            "name": "python3",
            "cpu_percent": 100.0,
            "nice": 0,
        }], 10.0)

        set_nice.assert_not_called()
        self.assertEqual(probalance.get_throttled_pids(), set())

    @mock.patch("probalance.utils.set_nice", return_value=True)
    def test_disabling_restores_all_throttled_processes(self, set_nice):
        config = {
            "enabled": True,
            "cpu_threshold_percent": 1.0,
            "consecutive_seconds": 0,
            "nice_adjustment": 10,
            "nice_floor": 15,
        }
        probalance = ProBalance(config)
        snapshot = [
            {"pid": 101, "name": "worker-a", "cpu_percent": 100.0, "nice": 0},
            {"pid": 202, "name": "worker-b", "cpu_percent": 100.0, "nice": 5},
        ]
        probalance.tick(snapshot, 1.0)
        self.assertEqual(probalance.get_throttled_pids(), {101, 202})

        probalance.update_config({**config, "enabled": False})

        self.assertEqual(
            set_nice.call_args_list,
            [
                mock.call(101, 10, owned_only=True),
                mock.call(202, 15, owned_only=True),
                mock.call(101, 0, owned_only=True),
                mock.call(202, 5, owned_only=True),
            ],
        )
        self.assertEqual(probalance.get_throttled_pids(), set())

    @mock.patch("probalance.utils.set_nice", side_effect=[True, False, True])
    def test_disabled_tick_retries_failed_restore(self, set_nice):
        config = {
            "enabled": True,
            "cpu_threshold_percent": 1.0,
            "consecutive_seconds": 0,
        }
        probalance = ProBalance(config)
        probalance.tick([
            {"pid": 101, "name": "worker", "cpu_percent": 100.0, "nice": 0},
        ], 1.0)

        probalance.update_config({**config, "enabled": False})
        self.assertEqual(probalance.get_throttled_pids(), {101})

        probalance.tick([
            {"pid": 101, "name": "worker", "cpu_percent": 100.0, "nice": 10},
        ], 1.0)

        self.assertEqual(probalance.get_throttled_pids(), set())
        self.assertEqual(
            set_nice.call_args_list,
            [mock.call(101, 10, owned_only=True), mock.call(101, 0, owned_only=True), mock.call(101, 0, owned_only=True)],
        )

    @mock.patch("probalance.utils.set_nice", side_effect=[True, False, True])
    def test_cooldown_retries_failed_restore(self, set_nice):
        config = {
            "enabled": True,
            "cpu_threshold_percent": 80.0,
            "consecutive_seconds": 0,
            "nice_adjustment": 10,
            "nice_floor": 15,
            "restore_threshold_percent": 40.0,
            "restore_hysteresis_seconds": 0,
            "exempt_patterns": [],
        }
        probalance = ProBalance(config)
        hot = [{
            "pid": 101, "name": "worker", "cpu_percent": 100.0, "nice": 0,
        }]
        cool = [{
            "pid": 101, "name": "worker", "cpu_percent": 0.0, "nice": 10,
        }]
        probalance.tick(hot, 1.0)

        probalance.tick(cool, 1.0)

        self.assertEqual(probalance.get_throttled_pids(), {101})

        probalance.tick(cool, 1.0)

        self.assertEqual(probalance.get_throttled_pids(), set())
        self.assertEqual(
            set_nice.call_args_list,
            [mock.call(101, 10, owned_only=True), mock.call(101, 0, owned_only=True), mock.call(101, 0, owned_only=True)],
        )


class ProBalancePrivilegedRestoreTests(unittest.TestCase):
    """Exercise restoration through ProBalance, utils and the nice helper.

    OS reads and subprocess execution are faked. The simulated kernel rejects
    unprivileged negative deltas, including restores to nonnegative niceness.
    """

    def setUp(self):
        """Mark synthetic PID fixtures as caller-owned for M1/M2 tests.

        Most tests in these classes exercise sampling or state transitions rather
        than OS credentials, so this scoped patch preserves their intended inputs.
        """
        ownership = mock.patch("utils.current_user_owns_process", return_value=True)
        ownership.start()
        self.addCleanup(ownership.stop)

    def _exercise_restore(self, reason, original_nice, fail_first=False):
        pid, worker_tid = 101, 102
        priorities = {pid: original_nice, worker_tid: original_nice}
        config = {
            "enabled": True,
            "cpu_threshold_percent": 80.0,
            "consecutive_seconds": 0,
            "nice_adjustment": 10,
            "nice_floor": 15,
            "restore_threshold_percent": 40.0,
            "restore_hysteresis_seconds": 0,
            "exempt_patterns": [],
        }
        privileged_attempts = 0

        def run(command, **kwargs):
            nonlocal privileged_attempts
            privileged = command[0] == "sudo"
            if privileged:
                self.assertEqual(command[:3], ["sudo", nice_helper.HELPER, "renice-pids"])
                privileged_attempts += 1
                if fail_first and privileged_attempts == 1:
                    return mock.Mock(returncode=1, stderr="permission denied", stdout="")
                target = int(command[3])
                tids = list(map(int, command[4:]))
            else:
                self.assertEqual(command[:2], ["renice", "-n"])
                target = int(command[2])
                tids = list(map(int, command[4:]))
                if any(target < priorities[tid] for tid in tids):
                    return mock.Mock(returncode=1, stderr="permission denied", stdout="")
            for tid in tids:
                priorities[tid] = target
            return mock.Mock(returncode=0, stderr="", stdout="")

        def snapshot(cpu):
            return [{"pid": pid, "name": "worker", "cpu_percent": cpu,
                     "nice": priorities[pid]}]

        with mock.patch("utils.get_process_tids", return_value=[pid, worker_tid]), \
                mock.patch("utils.os.getpriority", side_effect=lambda which, tid: priorities[tid]), \
                mock.patch("utils.subprocess.run", side_effect=run) as subprocess_run:
            probalance = ProBalance(config)
            probalance.tick(snapshot(100.0), 1.0)
            throttled_nice = original_nice + 10
            self.assertEqual(priorities, {pid: throttled_nice, worker_tid: throttled_nice})
            self.assertEqual(probalance.get_throttled_pids(), {pid})
            self.assertEqual(subprocess_run.call_args.args[0],
                             ["renice", "-n", str(throttled_nice), "-p", "101", "102"])

            if reason == "disabled":
                probalance.update_config({**config, "enabled": False})
            elif reason == "excluded":
                probalance.update_config({**config, "exempt_patterns": ["worker"]})
            else:
                probalance.tick(snapshot(0.0), 1.0)

            if fail_first:
                self.assertEqual(probalance.get_throttled_pids(), {pid})
                self.assertEqual(priorities[pid], throttled_nice)
                probalance.tick(snapshot(0.0), 1.0)

            self.assertEqual(priorities, {pid: original_nice, worker_tid: original_nice})
            self.assertEqual(probalance.get_throttled_pids(), set())
            self.assertEqual(privileged_attempts, 2 if fail_first else 1)
            commands = [call.args[0] for call in subprocess_run.call_args_list]
            self.assertEqual(commands, [
                ["renice", "-n", str(throttled_nice), "-p", "101", "102"],
                *([["sudo", nice_helper.HELPER, "renice-pids", str(original_nice),
                    "101", "102"]] * (2 if fail_first else 1)),
            ])

    def test_restore_uses_privilege_for_negative_delta_at_any_target_sign(self):
        for reason in ("disabled", "excluded", "cooldown"):
            for original_nice in (-5, 0, 5):
                with self.subTest(reason=reason, original_nice=original_nice):
                    self._exercise_restore(reason, original_nice)

    def test_failed_privileged_restore_retains_state_and_retries(self):
        for reason in ("disabled", "excluded", "cooldown"):
            with self.subTest(reason=reason):
                self._exercise_restore(reason, 0, fail_first=True)


if __name__ == "__main__":
    unittest.main()
