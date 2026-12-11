"""Exercise persistent automatic nice and ProBalance on disposable mapped-user threads.

Run from the repository root as a regular user with subordinate UID/GID mappings:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private --pid --fork --mount-proc \
        python tests/daemon_auto_nice_smoke.py DAEMON
"""

from contextlib import contextmanager
import json
import os
import resource
from pathlib import Path
import select
import shutil
import signal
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
def nice_target(uid, gid, name, originals, nice_limit, *, controllable_load=False):
    """Keep independently seeded threads alive under an explicit nice limit."""
    program = r"""
import ctypes, json, os, resource, sys, threading, time
assert ctypes.CDLL(None).prctl(15, os.environ['PLL_COMM'].encode(), 0, 0, 0) == 0
originals = [int(value) for value in sys.argv[1:]]
limit = int(os.environ['PLL_NICE_LIMIT'])
leader = threading.get_native_id()
os.setpriority(os.PRIO_PROCESS, leader, originals[0])
tids = [leader]
busy = threading.Event()
controllable = os.environ["PLL_LOAD"] == "1"
def add_worker(value):
    ready = threading.Event()
    result = []
    def worker():
        tid = threading.get_native_id()
        os.setpriority(os.PRIO_PROCESS, tid, value)
        result.append(tid)
        ready.set()
        if not controllable:
            time.sleep(60)
            return
        while True:
            busy.wait()
            while busy.is_set():
                pass
    threading.Thread(target=worker, daemon=True).start()
    ready.wait()
    return result[0]
for value in originals[1:]:
    tids.append(add_worker(value))
resource.setrlimit(resource.RLIMIT_NICE, (limit, limit))
print(json.dumps(tids), flush=True)
for command in sys.stdin:
    command = command.strip()
    if command == "busy":
        busy.set()
    elif command == "idle":
        busy.clear()
    elif command == "game":
        from daemon_client import DaemonClient
        DaemonClient(timeout=4).register_game("ProBalance fixture")
    else:
        resource.setrlimit(resource.RLIMIT_NICE, (int(command), limit))
    print(command, flush=True)
"""
    repository = str(Path(__file__).resolve().parents[1])
    environment = dict(
        os.environ, PLL_COMM=name, PLL_NICE_LIMIT=str(nice_limit),
        PLL_LOAD=str(int(controllable_load)), PYTHONPATH=repository,
    )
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
def daemon_with_caps(binary, listener, service_uid, service_gid, state, runtime_dir):
    """Launch the daemon with the capability bounding set it needs for cross-user ops."""
    pid = os.fork()
    if pid == 0:
        try:
            os.dup2(listener.fileno(), 3, inheritable=True)
            os.set_inheritable(3, True)
            os.setgid(service_gid)
            os.setuid(service_uid)
            environment = dict(os.environ, LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
            arguments = [str(binary), "--systemd-socket", "--enrollment-group", "processlasso-users",
                         "--state", str(state), "--runtime-state-dir", str(runtime_dir)]
            os.execvpe("setpriv", [
                "setpriv", "--bounding-set=-all,+sys_nice,+sys_admin,+kill",
                "--no-new-privs",
            ] + arguments, environment)
        except OSError as err:
            print(f"Activation fixture could not execute daemon: {err}", file=sys.stderr)
        finally:
            os._exit(125)
    try:
        yield pid
    finally:
        if os.waitpid(pid, os.WNOHANG)[0] == 0:
            os.kill(pid, signal.SIGTERM)
            os.waitpid(pid, 0)


def command_target(target, command):
    target.stdin.write(f"{command}\n")
    target.stdin.flush()
    assert select.select([target.stdout], [], [], 5)[0], f"target command timed out: {command}"
    assert target.stdout.readline().strip() == str(command)


def check_probalance(daemon, listener, service, service_gid, users_gid, settings, runtime_dir,
                     alice, bob, outsider):
    """Exercise exact kernel writes and recovery with fresh lifetimes and committed edits."""
    name = "pll-pb-target"
    initial = [0, 2]
    saved = {"process_name": name, "nice": 4}
    edited = {"process_name": name, "nice": 6}
    balance = {
        "enabled": True,
        "cpu_threshold_percent": 20.0,
        "consecutive_seconds": 2,
        "nice_adjustment": 5,
        "nice_floor": 15,
        "restore_threshold_percent": 10.0,
        "restore_hysteresis_seconds": 3,
        "exempt_patterns": [],
    }

    def patch(uid, gid, revision, changes):
        updated = activation.perform_as(
            uid, gid, lambda client: client.patch_settings(revision, changes).revision,
        )
        assert updated == revision + 1, updated
        return updated

    with (
        nice_target(alice, service_gid, name, initial, 20, controllable_load=True) as (first, tids),
        nice_target(bob, users_gid, name, initial, 20, controllable_load=True) as (second, other_tids),
        nice_target(outsider, service_gid, name, initial, 20, controllable_load=True)
        as (foreign, foreign_tids),
    ):
        with daemon_with_caps(
            daemon, listener, service, service_gid, settings, runtime_dir,
        ):
            revision = patch(alice, service_gid, 5, {
                "probalance": balance, "process_policies": [saved],
            })
            wait_for_nice(tids, [4, 4])
            wait_for_nice(other_tids, [4, 4])
            for target in (first, second, foreign):
                command_target(target, "busy")
            wait_for_nice(tids, [9, 9], timeout=12)
            wait_for_nice(other_tids, [9, 9], timeout=12)
            assert nice_values(foreign_tids) == initial

            revision = patch(bob, users_gid, revision, {"process_policies": [edited]})
            wait_for_nice(tids, [11, 11])
            wait_for_nice(other_tids, [11, 11])

            revision = patch(alice, service_gid, revision, {"process_policies": []})
            wait_for_nice(tids, [5, 7])
            wait_for_nice(other_tids, [5, 7])
            revision = patch(bob, users_gid, revision, {"process_policies": [edited]})
            wait_for_nice(tids, [11, 11])
            wait_for_nice(other_tids, [11, 11])

            # The registered root remains busy. Game membership withdraws its overlay alone.
            command_target(second, "game")
            wait_for_nice(other_tids, [6, 6])
            assert nice_values(tids) == [11, 11]

            command_target(first, "idle")
            wait_for_nice(tids, [6, 6], timeout=10)
            command_target(first, "busy")
            wait_for_nice(tids, [11, 11], timeout=12)

            # The next cooldown cannot regain the saved nice until the limit recovers.
            command_target(first, 0)
            command_target(first, "idle")
            time.sleep(balance["restore_hysteresis_seconds"] + 1)
            assert nice_values(tids) == [11, 11]

        # The pending rollback survives while the original tasks and settings stay live.
        with daemon_with_caps(
            daemon, listener, service, service_gid, settings, runtime_dir,
        ):
            wait_for_plan(alice, service_gid, first.pid, LaunchNice("absolute", 6), revision)
            assert nice_values(tids) == [11, 11]
            command_target(first, 20)
            wait_for_nice(tids, [6, 6])
            command_target(first, "busy")
            wait_for_nice(tids, [11, 11], timeout=12)

            def take_over(client):
                instance, process = activation.select_process(client, first.pid)
                client.renice_process(instance, process, 13)
                return True

            assert activation.perform_as(alice, service_gid, take_over) is True
            revision = patch(bob, users_gid, revision, {"process_policies": []})
            wait_for_plan(alice, service_gid, first.pid, None, revision)
            wait_for_nice(other_tids, initial)
            assert nice_values(tids) == [13, 13]
            assert nice_values(foreign_tids) == initial


def check(binary):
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
        shutil.copyfile(binary, daemon)
        daemon.chmod(0o755)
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
                nice_target(alice, service_gid, "pll-auto-nice", [0, 2], 20) as (target, tids),
                nice_target(bob, users_gid, "pll-auto-nice", [0, 2], 20) as (_, bob_tids),
                nice_target(alice, service_gid, "pll-auto-nice", [2, 3], 0) as (_, denied_tids),
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ):
                listener.bind(str(activation.SOCKET))
                os.chown(activation.SOCKET, 0, users_gid)
                activation.SOCKET.chmod(0o666)
                listener.listen(8)
                initial = [0, 2]
                denied_initial = [2, 3]
                with daemon_with_caps(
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
                with daemon_with_caps(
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
                    command_target(target, 0)
                    revision = activation.perform_as(alice, service_gid, lambda client: patch_policy(
                        client, 2, [],
                    ))
                    assert revision == 3
                    wait_for_plan(alice, service_gid, target.pid, None, revision)
                    wait_for_nice(bob_tids, initial)
                    assert nice_values(tids) == [6, 8]
                    command_target(target, 20)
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
                check_probalance(
                    daemon, listener, service, service_gid, users_gid, settings, runtime_dir,
                    alice, bob, outsider,
                )
    print("Automatic nice offsets reached 4/6 and 6/8 across enrolled accounts without compounding on restart.")
    print("Restoration resumed after the target's soft limit recovered and preserved a later manual choice.")
    print("The daemon skipped writes when RLIMIT_NICE made safe restoration impossible.")
    print("ProBalance combined with saved nice across two accounts and respected enrollment, games, "
          "and manual takeover. Cooldown restoration survived restart and a temporarily denied write.")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True))
