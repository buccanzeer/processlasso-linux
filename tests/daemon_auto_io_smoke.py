"""Exercise persistent automatic I/O policy on disposable mapped-user threads.

Run from the repository root as a regular user with subordinate UID/GID mappings:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private \
        python tests/daemon_auto_io_smoke.py DAEMON HELPER
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import psutil

import daemon_activation_smoke as activation


def io_values(tids):
    """Read each thread's actual kernel I/O class and level."""
    return [psutil.Process(tid).ionice() for tid in tids]


def wait_for_io(tids, expected, timeout=5):
    deadline = time.monotonic() + timeout
    observed = None
    while time.monotonic() < deadline:
        observed = io_values(tids)
        if observed == expected:
            return
        time.sleep(0.04)
    raise AssertionError(f"I/O priorities did not reach {expected}; observed {observed}")


@contextmanager
def thread_target(uid, gid, name, seed_io):
    """Keep a default-priority leader and one independently seeded worker alive."""
    program = r"""
import ctypes, json, os, psutil, sys, threading, time
assert ctypes.CDLL(None).prctl(15, os.environ['PLL_COMM'].encode(), 0, 0, 0) == 0
leader = threading.get_native_id()
psutil.Process(leader).ionice(psutil.IOPRIO_CLASS_NONE, 0)
def add_worker(level):
    ready = threading.Event()
    worker_tid = []
    def worker():
        tid = threading.get_native_id()
        psutil.Process(tid).ionice(psutil.IOPRIO_CLASS_BE, level)
        worker_tid.append(tid)
        ready.set()
        time.sleep(60)
    threading.Thread(target=worker, daemon=True).start()
    ready.wait()
    return worker_tid[0]

first_worker = add_worker(int(os.environ['PLL_SEED']))
print(json.dumps([leader, first_worker]), flush=True)
for line in sys.stdin:
    print(add_worker(int(line)), flush=True)
"""
    environment = dict(os.environ, PLL_COMM=name, PLL_SEED=str(seed_io))
    target = subprocess.Popen(
        [sys.executable, "-c", program], user=uid, group=gid, extra_groups=[],
        env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert select.select([target.stdout], [], [], 5)[0], "I/O priority fixture failed to start"
        tids = json.loads(target.stdout.readline())
        assert io_values(tids) == [(psutil.IOPRIO_CLASS_NONE, 0), (psutil.IOPRIO_CLASS_BE, seed_io)]
        yield target, tids
    finally:
        target.terminate()
        target.wait(timeout=4)


def patch_policy(client, revision, policies):
    return client.patch_settings(revision, {"process_policies": policies}).revision


def wait_for_plan(uid, gid, pid, expected, revision=0):
    def query(client):
        deadline = time.monotonic() + 5
        actual = None
        while time.monotonic() < deadline:
            runtime = client.get_runtime()
            process = next((item for item in runtime.processes or () if item.pid == pid), None)
            if process is not None and runtime.settings_revision >= revision:
                actual = None if process.planned_policy is None else process.planned_policy.ionice
                if actual == expected:
                    return True
            time.sleep(0.04)
        return {"expected": expected, "actual": actual}
    assert activation.perform_as(uid, gid, query) is True


def check(binary, helper):
    if os.getuid() != 0:
        raise SystemExit("Use an unprivileged mapped-user and private-mount namespace")
    service, alice, bob, outsider = activation.fixture_ids("/proc/self/uid_map", 4)
    service_gid, users_gid = activation.fixture_ids("/proc/self/gid_map", 2)
    with tempfile.TemporaryDirectory(prefix="pll-auto-io-") as root:
        directory = Path(root)
        directory.chmod(0o755)
        daemon = directory / "processlasso-daemon"
        helper_binary = directory / "processlasso-privileged"
        shutil.copyfile(binary, daemon)
        daemon.chmod(0o755)
        shutil.copyfile(helper, helper_binary)
        helper_binary.chmod(0o755)
        with activation.synthetic_accounts(directory, service, alice, bob, outsider, service_gid, users_gid):
            activation.SOCKET.parent.mkdir(mode=0o755)
            durable = directory / "durable"
            durable.mkdir(mode=0o700)
            runtime_dir = activation.SOCKET.parent / "state"
            runtime_dir.mkdir(mode=0o700)
            for private in (durable, runtime_dir):
                os.chown(private, service, service_gid)
            settings = durable / "settings.json"
            with (
                activation.helper_on_socket(helper_binary, service, service_gid),
                thread_target(alice, service_gid, "pll-auto-io", 2) as (target, tids),
                thread_target(bob, users_gid, "pll-auto-io", 7) as (_, other_tids),
                thread_target(outsider, service_gid, "pll-auto-io", 6) as (_, foreign_tids),
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ):
                listener.bind(str(activation.SOCKET))
                os.chown(activation.SOCKET, 0, users_gid)
                activation.SOCKET.chmod(0o666)
                listener.listen(8)
                initial = [(psutil.IOPRIO_CLASS_NONE, 0), (psutil.IOPRIO_CLASS_BE, 2)]
                other_initial = [(psutil.IOPRIO_CLASS_NONE, 0), (psutil.IOPRIO_CLASS_BE, 7)]
                foreign_initial = [(psutil.IOPRIO_CLASS_NONE, 0), (psutil.IOPRIO_CLASS_BE, 6)]
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, settings, runtime_dir,
                ):
                    revision = activation.perform_as(alice, service_gid, lambda client: client.patch_settings(
                        0, {"monitor": {"interval_ms": 250}, "process_policies": [
                            {"process_name": "pll-auto-io", "ionice_class": 2}
                        ]},
                    ).revision)
                    assert revision == 1
                    wait_for_plan(alice, service_gid, target.pid, (2, None))
                    wait_for_io(tids, [(2, 4)] * len(tids))
                    wait_for_io(other_tids, [(2, 4)] * len(other_tids))
                    assert io_values(foreign_tids) == foreign_initial, "automatic policy changed an unregistered UID"
                    target.stdin.write("5\n")
                    target.stdin.flush()
                    assert select.select([target.stdout], [], [], 5)[0], "worker creation did not finish"
                    tids.append(int(target.stdout.readline()))
                    initial.append((2, 5))
                    wait_for_io(tids, [(2, 4)] * len(tids))

                    # A failed ledger replacement must prevent the corresponding kernel write.
                    runtime_dir.chmod(0o500)
                    try:
                        revision = activation.perform_as(alice, service_gid, lambda client: patch_policy(
                            client, 1, [{"process_name": "pll-auto-io", "ionice_class": 3}],
                        ))
                        assert revision == 2
                        wait_for_plan(alice, service_gid, target.pid, (3, None))
                        time.sleep(0.5)
                        assert io_values(tids) == [(2, 4)] * len(tids), "automatic write preceded failed state persistence"
                        assert io_values(other_tids) == [(2, 4)] * len(other_tids)
                    finally:
                        runtime_dir.chmod(0o700)
                    wait_for_io(tids, [(3, 0)] * len(tids))
                    wait_for_io(other_tids, [(3, 0)] * len(other_tids))
                    assert io_values(foreign_tids) == foreign_initial

                    # Keep the active idle target across restart, then remove it in the new daemon.
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, settings, runtime_dir,
                ):
                    wait_for_plan(alice, service_gid, target.pid, (3, None))
                    wait_for_io(tids, [(3, 0)] * len(tids))
                    revision = activation.perform_as(alice, service_gid, lambda client: patch_policy(client, 2, []))
                    assert revision == 3
                    wait_for_plan(alice, service_gid, target.pid, None)
                    wait_for_io(tids, initial)
                    wait_for_io(other_tids, other_initial)
                    assert io_values(foreign_tids) == foreign_initial

                    # A confirmed external setter keeps just its own thread's new priority.
                    best_effort = [{"process_name": "pll-auto-io", "ionice_class": 2, "ionice_level": 3}]
                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(client, 3, best_effort))
                    assert revision == 4
                    wait_for_io(tids, [(2, 3)] * len(tids))

                    def change_independently(client):
                        # Wait for a subsequent sample to confirm the preceding automatic writes.
                        with client.subscribe_runtime() as (snapshots, _):
                            first = next(snapshots).generation
                            while next(snapshots).generation <= first:
                                pass
                        psutil.Process(tids[1]).ionice(2, 1)
                        return True

                    assert activation.perform_as(alice, service_gid, change_independently) is True
                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(client, 4, []))
                    assert revision == 5
                    restored = [initial[0], (2, 1), initial[2]]
                    wait_for_io(tids, restored)

                    # A manual daemon action relinquishes every I/O debt for this process.
                    idle = [{"process_name": "pll-auto-io", "ionice_class": 3}]
                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(client, 5, idle))
                    assert revision == 6
                    wait_for_io(tids, [(3, 0)] * len(tids))

                    def take_manual_control(client):
                        instance, process = activation.select_process(client, target.pid)
                        client.set_process_ionice(instance, process, 2, 5)
                        return True

                    assert activation.perform_as(alice, service_gid, take_manual_control) is True
                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(client, 6, []))
                    assert revision == 7
                    wait_for_plan(alice, service_gid, target.pid, None, revision=7)
                    assert io_values(tids) == [(2, 5)] * len(tids)
                    wait_for_io(other_tids, other_initial)
                    rejection = activation.perform_as(outsider, service_gid, activation.daemon_enrollment_rejection)
                    assert rejection["type"] == "error" and rejection["code"] == "unauthorized", rejection
    print("Automatic I/O policies updated both enrolled accounts and restored distinct thread baselines after restart.")
    print("A failed ledger save prevented an automatic write.")
    print("New threads received the active rule. External and manual I/O changes survived rule removal.")
    print("Same-name threads owned by an unregistered UID retained their original I/O priorities.")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]).resolve(strict=True))
