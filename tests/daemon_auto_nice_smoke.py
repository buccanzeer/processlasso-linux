"""Exercise persistent automatic nice offsets on disposable mapped-user threads.

Run from the repository root as a regular user with subordinate UID/GID mappings:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private --pid --fork --mount-proc \
        python tests/daemon_auto_nice_smoke.py DAEMON HELPER
"""

from contextlib import contextmanager
import json
import os
import resource
from pathlib import Path
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import daemon_activation_smoke as activation
from daemon_client import LaunchNice


def nice_values(tids):
    """Read each live thread's actual kernel nice value."""
    return [os.getpriority(os.PRIO_PROCESS, tid) for tid in tids]


def wait_for_nice(tids, expected, timeout=6):
    deadline = time.monotonic() + timeout
    observed = None
    while time.monotonic() < deadline:
        observed = nice_values(tids)
        if observed == expected:
            return
        time.sleep(0.04)
    raise AssertionError(f"thread nice values did not reach {expected}; observed {observed}")


@contextmanager
def nice_target(uid, gid, name, originals, nice_limit):
    """Keep independently seeded threads alive under an explicit nice limit."""
    program = r"""
import ctypes, json, os, resource, sys, threading, time
assert ctypes.CDLL(None).prctl(15, os.environ['PLL_COMM'].encode(), 0, 0, 0) == 0
originals = [int(value) for value in sys.argv[1:]]
limit = int(os.environ['PLL_NICE_LIMIT'])
leader = threading.get_native_id()
os.setpriority(os.PRIO_PROCESS, leader, originals[0])
tids = [leader]
def add_worker(value):
    ready = threading.Event()
    result = []
    def worker():
        tid = threading.get_native_id()
        os.setpriority(os.PRIO_PROCESS, tid, value)
        result.append(tid)
        ready.set()
        time.sleep(60)
    threading.Thread(target=worker, daemon=True).start()
    ready.wait()
    return result[0]
for value in originals[1:]:
    tids.append(add_worker(value))
resource.setrlimit(resource.RLIMIT_NICE, (limit, limit))
print(json.dumps(tids), flush=True)
for command in sys.stdin:
    resource.setrlimit(resource.RLIMIT_NICE, (int(command), limit))
    print("limit set", flush=True)
"""
    environment = dict(os.environ, PLL_COMM=name, PLL_NICE_LIMIT=str(nice_limit))
    target = subprocess.Popen(
        [sys.executable, "-c", program, *(str(value) for value in originals)],
        user=uid, group=gid, extra_groups=[], env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert select.select([target.stdout], [], [], 5)[0], "nice fixture failed to start"
        ready = target.stdout.readline()
        assert ready, "nice fixture exited before verifying its initial state"
        tids = json.loads(ready)
        assert nice_values(tids) == originals
        yield target, tids
    finally:
        target.terminate()
        target.wait(timeout=4)


def wait_for_plan(uid, gid, pid, expected, revision):
    def query(client):
        deadline = time.monotonic() + 6
        observed = None
        while time.monotonic() < deadline:
            runtime = client.get_runtime()
            process = next((row for row in runtime.processes or () if row.pid == pid), None)
            if process is not None and runtime.settings_revision >= revision:
                policy = process.planned_policy
                observed = None if policy is None else policy.nice
                if observed == expected:
                    return True
            time.sleep(0.04)
        return {"expected": expected, "actual": observed}

    result = activation.perform_as(uid, gid, query)
    assert result is True, result


def patch_policy(client, revision, policies):
    return client.patch_settings(revision, {"process_policies": policies}).revision


@contextmanager
def helper_with_zero_nice_limit(binary, service_uid, service_gid):
    """Start the helper with a constrained caller limit, then restore this harness."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NICE)
    resource.setrlimit(resource.RLIMIT_NICE, (0, hard))
    try:
        with activation.helper_on_socket(binary, service_uid, service_gid) as helper_pid:
            resource.setrlimit(resource.RLIMIT_NICE, (soft, hard))
            yield helper_pid
    finally:
        resource.setrlimit(resource.RLIMIT_NICE, (soft, hard))


def set_soft_limit(target, value):
    target.stdin.write(f"{value}\n")
    target.stdin.flush()
    assert select.select([target.stdout], [], [], 5)[0], "target limit update timed out"
    assert target.stdout.readline().strip() == "limit set"


def check(binary, helper):
    activation.require_private_pid_namespace()
    _, hard = resource.getrlimit(resource.RLIMIT_NICE)
    if hard != resource.RLIM_INFINITY and hard < 20:
        raise SystemExit("The fixture requires an inherited hard RLIMIT_NICE of at least 20")
    service, alice, bob, outsider = activation.fixture_ids("/proc/self/uid_map", 4)
    service_gid, users_gid = activation.fixture_ids("/proc/self/gid_map", 2)
    with tempfile.TemporaryDirectory(prefix="pll-auto-nice-") as root:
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
                helper_with_zero_nice_limit(helper_binary, service, service_gid) as helper_pid,
                nice_target(alice, service_gid, "pll-auto-nice", [0, 2], 20) as (target, tids),
                nice_target(bob, users_gid, "pll-auto-nice", [0, 2], 20) as (_, bob_tids),
                nice_target(alice, service_gid, "pll-auto-nice", [2, 3], 0) as (_, denied_tids),
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ):
                listener.bind(str(activation.SOCKET))
                os.chown(activation.SOCKET, 0, users_gid)
                activation.SOCKET.chmod(0o666)
                listener.listen(8)
                assert resource.prlimit(helper_pid, resource.RLIMIT_NICE)[0] == 0
                initial = [0, 2]
                denied_initial = [2, 3]
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, settings, runtime_dir,
                ):
                    revision = activation.perform_as(alice, service_gid, lambda client: client.patch_settings(
                        0, {"monitor": {"interval_ms": 250}, "process_policies": [{
                            "process_name": "pll-auto-nice",
                            "nice": 0, "nice_mode": "offset", "nice_offset": 4,
                        }]},
                    ).revision)
                    assert revision == 1
                    wait_for_plan(alice, service_gid, target.pid, LaunchNice("offset", 4), revision)
                    wait_for_nice(tids, [4, 6])
                    wait_for_nice(bob_tids, [4, 6])
                    # A reversible-looking worsening policy is unsafe when its baseline
                    # cannot later be restored under the target's RLIMIT_NICE.
                    assert nice_values(denied_tids) == denied_initial, (
                        "automatic nice wrote a target whose baseline cannot be restored"
                    )
                # Reconciliation after restart must keep the same offset, not add it again.
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, settings, runtime_dir,
                ):
                    wait_for_plan(alice, service_gid, target.pid, LaunchNice("offset", 4), revision)
                    wait_for_nice(tids, [4, 6])
                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(
                        client, 1, [{"process_name": "pll-auto-nice", "nice": 0, "nice_mode": "offset", "nice_offset": 6}],
                    ))
                    assert revision == 2
                    wait_for_plan(alice, service_gid, target.pid, LaunchNice("offset", 6), revision)
                    wait_for_nice(tids, [6, 8])
                    wait_for_nice(bob_tids, [6, 8])
                    set_soft_limit(target, 0)
                    revision = activation.perform_as(alice, service_gid, lambda client: patch_policy(
                        client, 2, [],
                    ))
                    assert revision == 3
                    wait_for_plan(alice, service_gid, target.pid, None, revision)
                    wait_for_nice(bob_tids, initial)
                    assert nice_values(tids) == [6, 8]
                    set_soft_limit(target, 20)
                    wait_for_nice(tids, initial)
                    assert nice_values(denied_tids) == denied_initial

                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(
                        client, 3, [{"process_name": "pll-auto-nice", "nice": 5}],
                    ))
                    assert revision == 4
                    wait_for_plan(alice, service_gid, target.pid, LaunchNice("absolute", 5), revision)
                    wait_for_nice(tids, [5, 5])
                    wait_for_nice(bob_tids, [5, 5])

                    def manual_takeover(client):
                        instance, process = activation.select_process(client, target.pid)
                        client.renice_process(instance, process, 7)
                        return True

                    assert activation.perform_as(alice, service_gid, manual_takeover) is True
                    revision = activation.perform_as(bob, users_gid, lambda client: patch_policy(client, 4, []))
                    assert revision == 5
                    wait_for_plan(alice, service_gid, target.pid, None, revision)
                    wait_for_nice(bob_tids, initial)
                    assert nice_values(tids) == [7, 7]
    print("Automatic nice offsets reached 4/6 and 6/8 across enrolled accounts without compounding on restart.")
    print("Restoration resumed after the target's soft limit recovered and preserved a later manual choice.")
    print("The daemon skipped writes when RLIMIT_NICE made safe restoration impossible.")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]).resolve(strict=True))
