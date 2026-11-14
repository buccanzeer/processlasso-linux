"""Verify M1-M3 account boundaries with synthetic targets and mocked writes.

The fixtures exercise the production ownership predicate, monitor and
ProBalance policy paths, and exact embedded helper source without changing
process priorities or affinities on the host.
"""
import io
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import psutil
import cpu_tools
import utils
from monitor import MonitorThread
from probalance import ProBalance, _ProcState
from process_info import ProcessIdentity
from rules import Rule, RuleEngine
from thread_priority_state import ThreadPriorityState


class OwnershipTests(unittest.TestCase):
    """Check M1 ownership decisions for live credentials and cached identities."""

    def test_live_uids_and_creation_time(self):
        """Accept matching caller UIDs and creation time; reject mixed or stale data.

        The mocked psutil records let this test cover both process lookup failures and
        credential or identity mismatches without depending on host process ownership.
        """
        with mock.patch('utils.psutil.Process') as process, mock.patch('utils.os.getuid', return_value=42):
            process.return_value.uids.return_value = (42, 42, 42)
            process.return_value.create_time.return_value = 5.0
            self.assertTrue(utils.current_user_owns_process(7, 5.0))
            self.assertFalse(utils.current_user_owns_process(7, 6.0))
            for uids in ((43, 43, 43), (42, 43, 42), (42, 42, 43)):
                process.return_value.uids.return_value = uids
                self.assertFalse(utils.current_user_owns_process(7))
            for error in (psutil.AccessDenied(7), psutil.NoSuchProcess(7), OSError()):
                process.side_effect = error
                self.assertFalse(utils.current_user_owns_process(7))

    def test_automatic_monitor_paths_skip_ineligible_targets(self):
        """Check M1 skips ineligible targets before policy writes or state capture.

        The foreign process remains in observations, demonstrating that process-table
        visibility is independent of automatic policy eligibility.
        """
        monitor = MonitorThread(RuleEngine(), ProBalance({}), {'cpu': {'default_affinity': '0'}})
        info = {'pid': 7, 'name': 'foreign', 'create_time': 5.0,
                'comm': 'foreign', 'user': 'other', 'sudo': False,
                'cpu_percent': 0, 'mem_rss': 0, 'nice': 0,
                'affinity': '0', 'ionice': '', 'cmdline': ''}
        monitor._process_cache = {7: info}
        monitor._known_pids = {7}
        monitor._original_affinities = {7: frozenset({0})}
        with mock.patch('utils.current_user_owns_process', return_value=False), \
                mock.patch('utils.get_process_tids') as tids, \
                mock.patch.object(monitor, '_capture_original') as capture, \
                mock.patch('utils.set_affinity') as affinity, \
                mock.patch('utils.set_process_affinity_set') as restore:
            monitor._apply_new_pid(info)
            monitor._sync_new_threads()
            monitor.reapply_all_defaults()
            monitor.reset_all_affinities()
            self.assertFalse(monitor._policies_ready(info))
        tids.assert_not_called()
        capture.assert_not_called()
        affinity.assert_not_called()
        restore.assert_not_called()
        self.assertEqual(monitor._observed_records()[0].pid, 7)

    def test_probalance_discards_foreign_state_for_every_restore_path(self):
        """Check M2 drops foreign ProBalance state without throttle or restore writes.

        Exercise tick processing plus disable and exemption configuration paths, which
        can each request restoration of previously throttled state.
        """
        for reason in ('tick', 'disabled', 'excluded'):
            with self.subTest(reason=reason):
                pb = ProBalance({'enabled': True, 'consecutive_seconds': 0})
                identity = ProcessIdentity(7, 5.0)
                pb._states[identity] = _ProcState(state='THROTTLED', original_nice=0, process_name='worker')
                with mock.patch('utils.current_user_owns_process', return_value=False), mock.patch('utils.set_nice') as write:
                    if reason == 'tick':
                        pb.tick([{'pid': 7, 'create_time': 5.0, 'name': 'worker', 'cpu_percent': 100}], 1)
                    else:
                        pb.update_config({'enabled': reason != 'disabled', 'exempt_patterns': ['worker']})
                write.assert_not_called()
                self.assertEqual(pb._states, {})


class AutomaticThreadOwnershipTests(unittest.TestCase):
    """R1: eligible leaders never authorize foreign thread state or writes."""

    def test_default_affinity_filters_every_retry_enumeration(self):
        """Verify retries keep a foreign worker out of default-affinity reads/writes.

        The leader is eligible while the mocked process enumeration includes a
        foreign worker; each bounded verification pass must continue filtering it.
        """
        monitor = MonitorThread(RuleEngine(), ProBalance({}), {'cpu': {'default_affinity': '0'}})
        with mock.patch('utils.current_user_owns_process', side_effect=lambda pid, *args: pid == 7), \
                mock.patch('utils.get_process_tids', return_value=[7, 8]) as enumerate_tids, \
                mock.patch('utils.get_online_cpus', return_value={0, 1}), \
                mock.patch('utils.get_thread_affinity_set', return_value={1}) as read, \
                mock.patch('utils.os.sched_setaffinity') as write:
            monitor._apply_new_pid({'pid': 7, 'name': 'worker'})
        self.assertGreaterEqual(enumerate_tids.call_count, 5)
        self.assertTrue(write.called)
        self.assertTrue(all(call.args[0] == 7 for call in write.call_args_list))
        self.assertTrue(all(call.args[0] == 7 for call in read.call_args_list))

    def test_saved_affinity_absolute_and_offset_capture_only_owned_threads(self):
        """Verify Absolute and offset rules capture and write only owned threads.

        The fixture exposes one eligible leader and one foreign worker while
        exercising affinity, baseline reads, and the batched nice command.
        """
        for mode in ('absolute', 'offset'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                state = ThreadPriorityState(pathlib.Path(folder) / 'state.json')
                state.boot_id = 'boot'
                engine = RuleEngine(state)
                engine.add_rule(Rule(name='worker', pattern='worker', affinity='0', nice=5,
                                     nice_mode=mode, nice_offset=5, force_apply=True))
                with mock.patch('utils.current_user_owns_process', side_effect=lambda pid, *args: pid == 7), \
                        mock.patch('utils.get_process_tids', return_value=[7, 8]), \
                        mock.patch('utils.get_online_cpus', return_value={0, 1}), \
                        mock.patch('utils.get_thread_affinity_set', return_value={1}), \
                        mock.patch('rules.thread_identity', side_effect=lambda p, t, r, b: f'{b}:{p}:1:{t}:2:{r}') as capture, \
                        mock.patch('utils.os.sched_setaffinity') as affinity, \
                        mock.patch('utils.get_thread_nice', return_value=0) as read, \
                        mock.patch('utils.subprocess.run', return_value=mock.Mock(returncode=0)) as write:
                    engine.apply_to_process(7, 'worker')
                    self.assertEqual(engine.apply_to_thread(7, 8, 'worker'), [])
                self.assertTrue(capture.called)
                self.assertTrue(all(call.args[1] == 7 for call in capture.call_args_list))
                self.assertTrue(all(call.args[0] == 7 for call in affinity.call_args_list))
                self.assertTrue(all(call.args[0] == 7 for call in read.call_args_list))
                self.assertTrue(write.called)
                self.assertTrue(all(call.args[0][-1:] == ['7'] for call in write.call_args_list))

    def test_probalance_throttle_and_restore_exclude_foreign_worker(self):
        """Verify ProBalance throttles and restores only the owned batch member.

        A mixed process/thread enumeration supplies an eligible leader and a
        foreign worker; the mocked nice command records each dispatched target.
        """
        pb = ProBalance({'enabled': True, 'consecutive_seconds': 0})
        with mock.patch('utils.current_user_owns_process', side_effect=lambda pid, *args: pid == 7), \
                mock.patch('utils.get_process_tids', return_value=[7, 8]), \
                mock.patch('utils.get_thread_nice', side_effect=[0, 10, 10]) as read, \
                mock.patch('utils.subprocess.run', return_value=mock.Mock(returncode=0)) as write:
            pb.tick([{'pid': 7, 'name': 'worker', 'cpu_percent': 100, 'nice': 0}], 1)
            pb.update_config({'enabled': False})
        self.assertEqual(pb.get_throttled_pids(), set())
        self.assertEqual(write.call_count, 2)
        self.assertTrue(all(call.args[0][-1:] == ['7'] for call in write.call_args_list))
        self.assertTrue(all(call.args[0] == 7 for call in read.call_args_list))


class HelperBoundaryTests(unittest.TestCase):
    """Exercise M3 helper source using fake procfs and a mocked priority syscall.

    Tests execute the Python payload extracted from the generated privileged helper
    so argument, caller, ownership, identity and batch behavior match deployed code.
    """

    def run_helper(self, args, *, env=None, uid=0, uids=None, times=None):
        """Return helper status and writes for synthetic arguments and target records.

        The fixture controls caller credentials, procfs UIDs and starttime sequences;
        ``setpriority`` is mocked so no host process is modified.
        """
        source = cpu_tools.HELPER_CONTENT.split("<<'PY_RENICE'\n", 1)[1].split('\nPY_RENICE', 1)[0]
        counters = {}
        def read(path):
            """Model procfs status/stat, including a comm with closing parentheses.

            The generated helper must parse stat fields after the final ``)`` because
            Linux process names can contain spaces and parentheses.
            """
            tid = int(path.split('/')[2])
            if path.endswith('/status'):
                values = (uids or {}).get(tid, [42] * 4)
                if isinstance(values, Exception):
                    raise values
                return io.StringIO('Uid:\t' + '\t'.join(map(str, values)) + '\n')
            index = counters.get(tid, 0)
            counters[tid] = index + 1
            sequence = (times or {}).get(tid, [100])
            stamp = sequence[min(index, len(sequence) - 1)]
            return io.StringIO(f'{tid} (odd ) comm)) ' + ' '.join(['S'] + ['0'] * 18 + [str(stamp)]))
        with mock.patch.dict(os.environ, {'SUDO_UID': '42'} if env is None else env, clear=True), \
                mock.patch('sys.argv', ['-', *args]), mock.patch('os.getuid', return_value=uid), \
                mock.patch('builtins.open', side_effect=read), mock.patch('os.setpriority') as write, \
                mock.patch('sys.stderr', new_callable=io.StringIO):
            try:
                exec(compile(source, '<generated helper>', 'exec'), {})
                status = 0
            except SystemExit as exc:
                status = exc.code
        return status, write.call_args_list

    def test_valid_batch_and_direct_root(self):
        """Allow caller-owned thread batches and direct-root UID 0 targets.

        The assertions verify one priority write per target after complete validation.
        """
        self.assertEqual(self.run_helper(['renice-pids', '-5', '7', '8']),
                         (0, [mock.call(os.PRIO_PROCESS, 7, -5), mock.call(os.PRIO_PROCESS, 8, -5)]))
        self.assertEqual(self.run_helper(['renice-pid', '0', '7'], env={}, uids={7: [0]*4})[0], 0)

    def test_invalid_arguments_and_callers(self):
        """Reject malformed command arguments and caller identities before writes.

        Cases cover niceness and ID bounds, signs, non-decimal input, command arity,
        invalid sudo caller IDs, and non-root direct invocation.
        """
        cases = [[], ['renice-pid'], ['renice-pid', '0', '7', '8'], ['renice-pids', '0'],
                 ['renice-pid', '-21', '7'], ['renice-pid', '20', '7'],
                 *[['renice-pid', '0', tid] for tid in ('0', '-7', '+7', '2147483648', 'x')]]
        for args in cases:
            self.assertEqual(self.run_helper(args), (1, []), args)
        for env in ({'SUDO_UID': ''}, {'SUDO_UID': '-1'}, {'SUDO_UID': 'x'}, {'SUDO_UID': '4294967295'}, {}):
            self.assertEqual(self.run_helper(['renice-pid', '0', '7'], env=env, uid=42), (1, []))

    def test_batch_credentials_and_reuse_fail_closed(self):
        """Reject foreign credentials and targets whose starttime changes.

        Mixed real, effective, saved or filesystem UIDs in any batch target must fail
        initial validation before a write; later starttime changes must also fail closed.
        """
        for values in ([43]*4, [42, 43, 42, 42], [42, 42, 43, 42], [42, 42, 42, 43], [], PermissionError()):
            self.assertEqual(self.run_helper(['renice-pids', '0', '7', '8'], uids={8: values}), (1, []))
        for stamps in ([100, 101], [100, 100, 101, 101]):
            self.assertEqual(self.run_helper(['renice-pid', '0', '7'], times={7: stamps}), (1, []))
