"""Exercise automatic affinity, Game Mode exemptions, and restart-safe restoration.

Run from the repository root as a regular user with subordinate UID/GID mappings:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private \
        python tests/daemon_auto_affinity_smoke.py DAEMON HELPER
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

import daemon_activation_smoke as activation
from daemon_auto_io_smoke import io_values, wait_for_io


def affinity_values(tids):
    """Read each live thread's actual kernel CPU mask."""
    return [os.sched_getaffinity(tid) for tid in tids]


def wait_for_affinity(tids, expected, timeout=6):
    deadline = time.monotonic() + timeout
    observed = None
    while time.monotonic() < deadline:
        observed = affinity_values(tids)
        if observed == expected:
            return
        time.sleep(0.04)
    raise AssertionError(f"thread masks did not reach {expected}; observed {observed}")


def wait_for_plan(uid, gid, pid, expected, revision):
    def query(client):
        deadline = time.monotonic() + 6
        observed = None
        while time.monotonic() < deadline:
            runtime = client.get_runtime()
            process = next((row for row in runtime.processes or () if row.pid == pid), None)
            if process is not None and runtime.settings_revision >= revision:
                policy = process.planned_policy
                observed = None if policy is None else policy.affinity_kind
                if observed == expected:
                    return True
            time.sleep(0.04)
        return {"expected": expected, "actual": observed}

    result = activation.perform_as(uid, gid, query)
    assert result is True, result


@contextmanager
def affinity_target(uid, gid, name, masks):
    """Keep one leader and two workers alive with distinct in-bounds masks."""
    program = r"""
import ctypes, json, os, socket, sys, threading, time
assert ctypes.CDLL(None).prctl(15, os.environ['PLL_COMM'].encode(), 0, 0, 0) == 0
masks = [set(json.loads(value)) for value in sys.argv[1:]]
leader = threading.get_native_id()
os.sched_setaffinity(leader, masks[0])
tids = [leader]
def add_worker(mask):
    ready = threading.Event()
    result = []
    def worker():
        tid = threading.get_native_id()
        os.sched_setaffinity(tid, mask)
        result.append(tid)
        ready.set()
        time.sleep(60)
    threading.Thread(target=worker, daemon=True).start()
    ready.wait()
    return result[0]
for mask in masks[1:]:
    tids.append(add_worker(mask))
print(json.dumps(tids), flush=True)
for command in sys.stdin:
    if command.strip() == "register game":
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect("/run/processlasso-linux/daemon.sock")
            request = {"version": 1, "type": "register_game", "name": "Affinity fixture"}
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as reader:
                response = json.loads(reader.readline())
        print(response["type"], flush=True)
"""
    environment = dict(os.environ, PLL_COMM=name)
    target = subprocess.Popen(
        [sys.executable, "-c", program, *(json.dumps(sorted(mask)) for mask in masks)],
        user=uid, group=gid, extra_groups=[], env=environment,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    try:
        assert select.select([target.stdout], [], [], 5)[0], "affinity fixture failed to start"
        tids = json.loads(target.stdout.readline())
        assert affinity_values(tids) == masks
        yield target, tids
    finally:
        target.terminate()
        target.wait(timeout=4)


def check(binary, helper):
    if os.getuid() != 0:
        raise SystemExit("Use an unprivileged mapped-user and private-mount namespace")
    allowed = os.sched_getaffinity(0)
    if len(allowed) < 3:
        raise SystemExit("The affinity smoke needs at least three CPUs in the actual allowed mask")
    cpus = sorted(allowed)
    boundary = set(cpus[:2])
    # Each thread starts on a distinct allowed mask. The third mask is disjoint
    # from the Always boundary, exercising the documented full-boundary fallback.
    initial = [{cpus[0]}, {cpus[1], cpus[2]}, {cpus[2]}]
    expected = [initial[0], {cpus[1]}, boundary]

    service, alice, bob, outsider = activation.fixture_ids("/proc/self/uid_map", 4)
    service_gid, users_gid = activation.fixture_ids("/proc/self/gid_map", 2)
    with tempfile.TemporaryDirectory(prefix="pll-auto-affinity-") as root:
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
                affinity_target(alice, service_gid, "pll-affinity", initial) as (target, tids),
                affinity_target(bob, users_gid, "pll-aff-game", initial) as (game_target, game_tids),
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ):
                listener.bind(str(activation.SOCKET))
                os.chown(activation.SOCKET, 0, users_gid)
                activation.SOCKET.chmod(0o666)
                listener.listen(8)
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, settings, runtime_dir,
                ):
                    revision = activation.perform_as(alice, service_gid, lambda client: client.patch_settings(
                        0, {"monitor": {"interval_ms": 250}, "process_policies": [
                            {"process_name": "pll-affinity", "affinity": ",".join(map(str, sorted(boundary)))}
                        ]},
                    ).revision)
                    assert revision == 1
                    wait_for_plan(alice, service_gid, target.pid, "always", revision)
                    wait_for_affinity(tids, expected)
                    ledger = runtime_dir / "affinity-policy.json"
                    assert ledger.is_file(), "automatic affinity ownership ledger was not written"

                # The active policy and target remain while a fresh daemon reconciles its ledger.
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, settings, runtime_dir,
                ):
                    wait_for_plan(alice, service_gid, target.pid, "always", revision)
                    wait_for_affinity(tids, expected)
                    revision = activation.perform_as(alice, service_gid, lambda client: client.patch_settings(
                        1, {"process_policies": []},
                    ).revision)
                    assert revision == 2
                    wait_for_plan(alice, service_gid, target.pid, None, revision)
                    wait_for_affinity(tids, initial)
                    assert affinity_values(tids) == initial, "removal did not restore exact per-thread masks"
                    game_target.stdin.write("register game\n")
                    game_target.stdin.flush()
                    assert select.select([game_target.stdout], [], [], 6)[0], "game registration timed out"
                    assert game_target.stdout.readline().strip() == "game_registered"
                    revision = activation.perform_as(bob, users_gid, lambda client: client.patch_settings(
                        2, {"cpu": {"default_affinity": str(cpus[2])}},
                    ).revision)
                    assert revision == 3
                    wait_for_plan(alice, service_gid, target.pid, "default", revision)
                    wait_for_plan(bob, users_gid, game_target.pid, None, revision)
                    default = [{cpus[2]}] * len(tids)
                    wait_for_affinity(tids, default)
                    assert affinity_values(game_tids) == initial, "Default affinity wrote to a verified game"

                    def change_default_thread_after_confirmation(client):
                        with client.subscribe_runtime() as (snapshots, _):
                            first = next(snapshots).generation
                            while next(snapshots).generation <= first:
                                pass
                        os.sched_setaffinity(tids[1], {cpus[0]})
                        return True

                    assert activation.perform_as(alice, service_gid, change_default_thread_after_confirmation)
                    revision = activation.perform_as(bob, users_gid, lambda client: client.patch_settings(
                        3, {"monitor": {"interval_ms": 550}},
                    ).revision)
                    assert revision == 4
                    wait_for_plan(alice, service_gid, target.pid, "default", revision)
                    changed = [default[0], {cpus[0]}, default[2]]
                    assert affinity_values(tids) == changed
                    revision = activation.perform_as(bob, users_gid, lambda client: client.patch_settings(
                        4, {"cpu": {"default_affinity": None}},
                    ).revision)
                    assert revision == 5
                    wait_for_plan(alice, service_gid, target.pid, None, revision)
                    wait_for_affinity(tids, [initial[0], {cpus[0]}, initial[2]])
                    assert affinity_values(game_tids) == initial

                    # Fail only affinity persistence while both fields share the same process page.
                    ledger = runtime_dir / "affinity-policy.json"
                    backup = runtime_dir / "fixture-affinity-backup"
                    ledger.rename(backup)
                    ledger.mkdir()
                    original_io = io_values(tids)
                    try:
                        revision = activation.perform_as(bob, users_gid, lambda client: client.patch_settings(
                            5, {"process_policies": [{
                                "process_name": "pll-affinity",
                                "affinity": str(cpus[1]),
                                "ionice_class": 2,
                                "ionice_level": 3,
                            }]},
                        ).revision)
                        assert revision == 6
                        wait_for_plan(alice, service_gid, target.pid, "always", revision)
                        wait_for_io(tids, [(2, 3)] * len(tids))
                        assert affinity_values(tids) == [initial[0], {cpus[0]}, initial[2]]
                    finally:
                        ledger.rmdir()
                        backup.rename(ledger)
                    wait_for_affinity(tids, [{cpus[1]}] * len(tids))
                    revision = activation.perform_as(bob, users_gid, lambda client: client.patch_settings(
                        6, {"process_policies": []},
                    ).revision)
                    assert revision == 7
                    wait_for_affinity(tids, [initial[0], {cpus[0]}, initial[2]])
                    wait_for_io(tids, original_io)
    print("Always affinity preserved narrower masks, intersected out-of-bound masks, and used the boundary when disjoint.")
    print("After daemon restart, policy removal restored the exact distinct original thread masks.")
    print("Default affinity set exact masks, preserved verified game masks and ceded external changes.")
    print("A failed affinity journal save left CPU masks intact while I/O priority still applied.")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True), Path(sys.argv[2]).resolve(strict=True))
