"""Verify a root-owned listener handed to a non-root daemon in private namespaces.

Run as a regular user with subordinate UID/GID mappings from the repository root:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private --pid --fork --mount-proc \
        python tests/daemon_activation_smoke.py PATH_TO_BUILT_DAEMON [PATH_TO_BUILT_HELPER]
"""

from contextlib import contextmanager, nullcontext
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import select
import signal
import socket
import subprocess
import sys
import tempfile
import time

import psutil

from daemon_client import DaemonClient, SettingsRejected


SOCKET = Path("/run/processlasso-linux/daemon.sock")
HELPER_SOCKET = SOCKET.with_name("scheduler.sock")


def fixture_ids(mapping, count):
    rows = [tuple(map(int, row.split())) for row in Path(mapping).read_text().splitlines()]
    if not any(start == 0 and outer != 0 for start, outer, _ in rows):
        raise SystemExit("Run as a regular user in a mapped user and private mount namespace")
    ids = []
    for start, _, length in rows:
        first = max(start, 1)
        ids.extend(range(first, min(start + length, first + count - len(ids))))
    if len(ids) != count:
        raise SystemExit("Insufficient subordinate IDs for the activation fixture")
    return ids


@contextmanager
def synthetic_accounts(directory, service, alice, bob, outsider, service_gid, users_gid):
    passwd = directory / "passwd"
    group = directory / "group"
    passwd.write_text("\n".join([
        "root:x:0:0:root:/root:/bin/sh",
        f"processlasso-linux:x:{service}:{service_gid}:fixture:/nonexistent:/usr/bin/nologin",
        f"alpha:x:{alice}:{service_gid}:fixture:/nonexistent:/bin/sh",
        f"beta:x:{bob}:{users_gid}:fixture:/nonexistent:/bin/sh",
        f"outsider:x:{outsider}:{service_gid}:fixture:/nonexistent:/bin/sh",
        "",
    ]))
    group.write_text(f"root:x:0:\nprocesslasso-linux:x:{service_gid}:\nprocesslasso-users:x:{users_gid}:alpha\n")
    subprocess.run(["mount", "-t", "tmpfs", "-o", "size=16m", "pll-activation-test", "/run"], check=True)
    try:
        subprocess.run(["mount", "--bind", str(passwd), "/etc/passwd"], check=True)
        try:
            subprocess.run(["mount", "--bind", str(group), "/etc/group"], check=True)
            try:
                yield
            finally:
                subprocess.run(["umount", "/etc/group"], check=True)
        finally:
            subprocess.run(["umount", "/etc/passwd"], check=True)
    finally:
        subprocess.run(["umount", "/run"], check=True)


@contextmanager
def daemon_on_socket(binary, listener, service_uid, service_gid, state, runtime_directory):
    pid = os.fork()
    if pid == 0:
        try:
            os.dup2(listener.fileno(), 3, inheritable=True)
            os.set_inheritable(3, True)
            os.setgid(service_gid)
            os.setuid(service_uid)
            environment = dict(os.environ, LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
            arguments = [str(binary), "--systemd-socket", "--enrollment-group", "processlasso-users",
                         "--state", str(state), "--runtime-state-dir", str(runtime_directory)]
            os.execve(binary, arguments, environment)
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


@contextmanager
def helper_on_socket(binary, service_uid, service_gid):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
        listener.bind(str(HELPER_SOCKET))
        os.chown(HELPER_SOCKET, 0, service_gid)
        HELPER_SOCKET.chmod(0o660)
        listener.listen(8)
        pid = os.fork()
        if pid == 0:
            try:
                os.dup2(listener.fileno(), 3, inheritable=True)
                os.set_inheritable(3, True)
                environment = dict(os.environ, LISTEN_PID=str(os.getpid()), LISTEN_FDS="1")
                # Match the service's capabilities inside the disposable namespace.
                os.execvpe("setpriv", [
                    "setpriv", "--bounding-set=-all,+setuid,+setgid", "--no-new-privs",
                    str(binary), "--daemon-uid", str(service_uid),
                ], environment)
            finally:
                os._exit(125)
        try:
            yield pid
        finally:
            if os.waitpid(pid, os.WNOHANG)[0] == 0:
                os.kill(pid, signal.SIGTERM)
                os.waitpid(pid, 0)
            HELPER_SOCKET.unlink()


def select_process(client, pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        current = client.get_runtime()
        for process in current.processes or ():
            if process.pid == pid:
                return current.instance, process
        time.sleep(0.05)
    raise AssertionError(f"Test process {pid} was not sampled")


def signal_checks(alice, bob, service_gid, users_gid, directory):
    with subprocess.Popen(["sleep", "30"], user=alice, group=service_gid, extra_groups=[]) as own, \
         subprocess.Popen(["sleep", "30"], user=bob, group=users_gid, extra_groups=[]) as foreign:
        rejected = {"rejected": "process_action_denied"}

        def exercise_alice(client):
            instance, process = select_process(client, own.pid)
            for daemon_instance, identity in (
                ("stale-instance", process),
                (instance, replace(process, start_time_ticks=process.start_time_ticks + 1)),
                select_process(client, foreign.pid),
            ):
                try:
                    client.signal_process(daemon_instance, identity, "kill")
                except SettingsRejected as err:
                    assert {"rejected": err.code} == rejected
                else:
                    raise AssertionError("Signal request bypassed process authorization")
            client.signal_process(instance, process, "terminate")
            return True

        assert perform_as(alice, service_gid, exercise_alice) is True
        assert own.wait(timeout=3) == -signal.SIGTERM
        assert foreign.poll() is None
        group = directory / "group"
        original = group.read_text()
        group.write_text(original.replace(f":{users_gid}:alpha", f":{users_gid + 1}:alpha"))

        def kill_as_bob(client):
            instance, process = select_process(client, foreign.pid)
            client.signal_process(instance, process, "kill")
            return True

        try:
            # Bob is still in the daemon's startup UID snapshot. The helper rereads enrollment.
            assert perform_as(bob, users_gid, kill_as_bob) == rejected
            assert foreign.poll() is None
        finally:
            group.write_text(original)
        assert perform_as(bob, users_gid, kill_as_bob) is True
        assert foreign.wait(timeout=3) == -signal.SIGKILL


@contextmanager
def thread_control_target(alice, service_gid):
    """Keep a recognizable process and two live threads across a daemon restart."""
    program = """
import ctypes, os, resource, threading, time
import psutil
psutil.Process().ionice(0, 0)
assert ctypes.CDLL(None).prctl(15, b"pll-control", 0, 0, 0) == 0
os.setpriority(os.PRIO_PROCESS, 0, 0)
resource.setrlimit(resource.RLIMIT_NICE, (0, 0))
ready = threading.Event()
def worker():
    ready.set()
    time.sleep(45)
threading.Thread(target=worker, daemon=True).start()
ready.wait()
os.setpriority(os.PRIO_PROCESS, 0, 15)
print("ready", flush=True)
time.sleep(45)
"""
    with subprocess.Popen(
        [sys.executable, "-c", program], user=alice, group=service_gid, extra_groups=[],
        stdout=subprocess.PIPE, text=True,
    ) as target:
        try:
            assert select.select([target.stdout], [], [], 4)[0], "nice fixture failed to start"
            assert target.stdout.readline() == "ready\n"
            tids = [int(entry.name) for entry in Path(f"/proc/{target.pid}/task").iterdir()]
            assert len(tids) == 2

            yield target, tids
        finally:
            target.terminate()
            target.wait(timeout=4)


def wait_for_fields(pid, fields):
    """Observe the selected process's planned fields from either enrolled account."""
    def issue(client):
        deadline = time.monotonic() + 4
        actual = None
        initial_generation = client.get_runtime().generation
        while time.monotonic() < deadline:
            runtime = client.get_runtime()
            if runtime.generation > initial_generation:
                process = next((row for row in runtime.processes or () if row.pid == pid), None)
                if process is not None:
                    policy = process.planned_policy
                    actual = []
                    if policy is not None:
                        actual = [
                            name for name, value in (
                                ("affinity", policy.affinity_kind),
                                ("nice", policy.nice),
                                ("ionice", policy.ionice),
                            ) if value is not None
                        ]
                    if actual == fields:
                        return True
            time.sleep(0.03)
        return {"expected": fields, "actual": actual}
    return issue


def thread_control_checks(target, tids, alice, bob, service_gid, users_gid, runtime_dir):
    """Check independent manual claims, owner denial, and a partial effect."""
    def change_to(nice):
        def issue(client):
            instance, process = select_process(client, target.pid)
            client.renice_process(instance, process, nice)
            return True
        return issue

    result = perform_as(bob, users_gid, change_to(18))
    assert result == {"rejected": "process_action_denied"}, result
    assert all(os.getpriority(os.PRIO_PROCESS, tid) < 18 for tid in tids)
    result = perform_as(alice, service_gid, change_to(-10))
    assert result == {"rejected": "process_action_denied"}, result
    assert perform_as(bob, users_gid, wait_for_fields(target.pid, ["affinity", "nice", "ionice"])) is True

    result = perform_as(alice, service_gid, change_to(12))
    assert result == {"rejected": "process_action_partial"}, result
    assert sorted(os.getpriority(os.PRIO_PROCESS, tid) for tid in tids) == [12, 15]
    assert perform_as(bob, users_gid, wait_for_fields(target.pid, ["affinity", "ionice"])) is True

    result = perform_as(alice, service_gid, change_to(18))
    assert result is True, result
    assert all(os.getpriority(os.PRIO_PROCESS, tid) == 18 for tid in tids)

    result = perform_as(alice, service_gid, change_to(10))
    assert result == {"rejected": "process_action_denied"}, result
    assert all(os.getpriority(os.PRIO_PROCESS, tid) == 18 for tid in tids)

    original_masks = [os.sched_getaffinity(tid) for tid in tids]
    cpu = min(set.intersection(*original_masks))

    def set_affinity(client):
        instance, process = select_process(client, target.pid)
        client.set_process_affinity(instance, process, str(cpu))
        return True

    result = perform_as(bob, users_gid, set_affinity)
    assert result == {"rejected": "process_action_denied"}, result
    assert [os.sched_getaffinity(tid) for tid in tids] == original_masks
    result = perform_as(alice, service_gid, set_affinity)
    assert result is True, result
    assert all(os.sched_getaffinity(tid) == {cpu} for tid in tids)
    assert perform_as(bob, users_gid, wait_for_fields(target.pid, ["ionice"])) is True

    def set_ionice(io_class, level):
        def issue(client):
            instance, process = select_process(client, target.pid)
            client.set_process_ionice(instance, process, io_class, level)
            return True
        return issue

    original_io = [psutil.Process(tid).ionice() for tid in tids]
    runtime_dir.chmod(0o500)
    try:
        result = perform_as(alice, service_gid, set_ionice(2, 3))
        assert result == {"rejected": "process_action_unavailable"}, result
        assert [psutil.Process(tid).ionice() for tid in tids] == original_io
        assert perform_as(bob, users_gid, wait_for_fields(target.pid, ["ionice"])) is True
    finally:
        runtime_dir.chmod(0o700)
    result = perform_as(bob, users_gid, set_ionice(2, 3))
    assert result == {"rejected": "process_action_denied"}, result
    assert [psutil.Process(tid).ionice() for tid in tids] == original_io
    for io_class, level in ((2, 3), (3, 0), (0, 0)):
        result = perform_as(alice, service_gid, set_ionice(io_class, level))
        assert result is True, result
        assert all(psutil.Process(tid).ionice() == (io_class, level) for tid in tids)
    assert perform_as(bob, users_gid, wait_for_fields(target.pid, [])) is True


def perform_as(uid, gid, operation):
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(reader)
        try:
            os.setgid(gid)
            os.setuid(uid)
            result = operation(DaemonClient(timeout=4))
        except SettingsRejected as err:
            result = {"rejected": err.code}
        except PermissionError:
            result = {"denied_by_socket": True}
        except Exception as err:
            result = {"error": repr(err)}
        try:
            with os.fdopen(writer, "w") as stream:
                json.dump(result, stream)
        finally:
            os._exit(0)
    os.close(writer)
    try:
        with os.fdopen(reader) as stream:
            result = json.load(stream)
    finally:
        os.waitpid(pid, 0)
    if isinstance(result, dict) and "error" in result:
        raise AssertionError(result["error"])
    return result


def daemon_enrollment_rejection(_client):
    # Enrollment is checked at accept time, before the peer sends a request.
    # Read first to avoid racing the daemon's close with sendall.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(4)
        connection.connect(str(SOCKET))
        with connection.makefile("rb") as reader:
            return json.loads(reader.readline())


def require_private_pid_namespace():
    """Keep automatic policies from seeing processes in other mapped-user fixtures."""
    if os.getuid() != 0 or os.getpid() != 1 or os.readlink("/proc/self") != "1":
        raise SystemExit("Use the documented mapped-user, mount, and PID namespace invocation")


def run(binary, helper=None):
    require_private_pid_namespace()
    service, alice, bob, outsider = fixture_ids("/proc/self/uid_map", 4)
    service_gid, users_gid = fixture_ids("/proc/self/gid_map", 2)
    with tempfile.TemporaryDirectory(prefix="pll-activation-") as root:
        directory = Path(root)
        executable = directory / "processlasso-daemon"
        shutil.copyfile(binary, executable)
        executable.chmod(0o755)
        helper_executable = directory / "processlasso-privileged"
        if helper is not None:
            shutil.copyfile(helper, helper_executable)
            helper_executable.chmod(0o755)
        with synthetic_accounts(directory, service, alice, bob, outsider, service_gid, users_gid):
            SOCKET.parent.mkdir(mode=0o755)
            state_dir = directory / "durable"
            directory.chmod(0o755)
            runtime_dir = SOCKET.parent / "state"
            for private in (state_dir, runtime_dir):
                private.mkdir(mode=0o700)
                os.chown(private, service, service_gid)
            state = state_dir / "settings.json"
            helper_context = (
                helper_on_socket(helper_executable, service, service_gid) if helper else nullcontext()
            )
            target_context = thread_control_target(alice, service_gid) if helper else nullcontext((None, []))
            with (
                helper_context as helper_pid,
                target_context as (target, tids),
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ):
                listener.bind(str(SOCKET))
                os.chown(SOCKET, 0, users_gid)
                # Permit access to the listener in the fixture so daemon-side enrollment is tested independently.
                SOCKET.chmod(0o666)
                listener.listen(16)
                inode = SOCKET.stat().st_ino
                with daemon_on_socket(executable, listener, service, service_gid, state, runtime_dir) as daemon_pid:
                    initial = perform_as(alice, service_gid, lambda client: client.get_runtime().instance)
                    if f"\nUid:\t{service}\t{service}\t{service}\t{service}\n" not in Path(f"/proc/{daemon_pid}/status").read_text():
                        raise AssertionError("runtime did not run as its dedicated mapped account")
                    revision = perform_as(alice, service_gid, lambda client: client.patch_settings(
                        0, {
                            "monitor": {"interval_ms": 500},
                            "process_policies": [{
                                "process_name": "pll-control", "nice": 10,
                                "affinity": "0-3", "ionice_class": 0,
                            }],
                        },
                    ).revision)
                    assert revision == 1
                    assert perform_as(bob, users_gid, lambda client: client.get_settings().revision) == 1
                    rejection = perform_as(outsider, service_gid, daemon_enrollment_rejection)
                    assert rejection["type"] == "error" and rejection["code"] == "unauthorized", rejection
                    SOCKET.chmod(0o660)
                    assert perform_as(bob, users_gid, lambda client: client.get_settings().revision) == 1
                    assert perform_as(outsider, service_gid, lambda client: client.get_settings().revision) == {
                        "denied_by_socket": True,
                    }
                    SOCKET.chmod(0o666)
                    if helper:
                        signal_checks(alice, bob, service_gid, users_gid, directory)
                        thread_control_checks(target, tids, alice, bob, service_gid, users_gid, runtime_dir)
                        assert (runtime_dir / "manual-overrides.json").stat().st_mode & 0o777 == 0o600
                        status = Path(f"/proc/{helper_pid}/status").read_text()
                        capability_line = next(line for line in status.splitlines() if line.startswith("CapEff:"))
                        assert int(capability_line.split()[1], 16) == (1 << 6) | (1 << 7)
                with daemon_on_socket(executable, listener, service, service_gid, state, runtime_dir):
                    after = perform_as(bob, users_gid, lambda client: [
                        client.get_runtime().instance, client.get_settings().revision,
                    ])
                    assert after[0] != initial and after[1] == 1
                    assert SOCKET.stat().st_ino == inode and SOCKET.stat().st_mode & 0o777 == 0o666
                    if target:
                        assert perform_as(bob, users_gid, wait_for_fields(target.pid, [])) is True
                        target.terminate()
                        target.wait(timeout=4)
                        ledger = runtime_dir / "manual-overrides.json"
                        deadline = time.monotonic() + 4
                        while json.loads(ledger.read_text())["marks"] and time.monotonic() < deadline:
                            time.sleep(0.05)
                        assert json.loads(ledger.read_text())["marks"] == []
    if helper:
        print("Helper signaled owned processes and rejected stale, foreign, and unenrolled requests.")
        print("Affinity and I/O priority changed on both same-UID threads and were denied across UIDs.")
        print("Nice changes covered two live threads, a partial application, and Linux priority-limit denial.")
        print("Field-specific manual claims survived daemon restart and were pruned on process exit.")
    print("Root-owned listener survived daemon restart. Non-root runtime preserved settings and enforced local enrollment.")


if __name__ == "__main__":
    helper = Path(sys.argv[2]).resolve(strict=True) if len(sys.argv) > 2 else None
    run(Path(sys.argv[1]).resolve(strict=True), helper)
