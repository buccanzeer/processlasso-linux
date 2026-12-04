"""Verify a root-owned listener handed to a non-root daemon in private namespaces.

Run as a regular user with subordinate UID/GID mappings from the repository root:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private \
        python tests/daemon_activation_smoke.py PATH_TO_BUILT_DAEMON
"""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile

from daemon_client import DaemonClient, SettingsRejected


SOCKET = Path("/run/processlasso-linux/daemon.sock")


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


def run(binary):
    if os.getuid() != 0:
        raise SystemExit("Use a mapped user and private mount namespace")
    service, alice, bob, outsider = fixture_ids("/proc/self/uid_map", 4)
    service_gid, users_gid = fixture_ids("/proc/self/gid_map", 2)
    with tempfile.TemporaryDirectory(prefix="pll-activation-") as root:
        directory = Path(root)
        executable = directory / "processlasso-daemon"
        shutil.copyfile(binary, executable)
        executable.chmod(0o755)
        with synthetic_accounts(directory, service, alice, bob, outsider, service_gid, users_gid):
            SOCKET.parent.mkdir(mode=0o755)
            state_dir = directory / "durable"
            directory.chmod(0o755)
            runtime_dir = SOCKET.parent / "state"
            for private in (state_dir, runtime_dir):
                private.mkdir(mode=0o700)
                os.chown(private, service, service_gid)
            state = state_dir / "settings.json"
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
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
                        0, {"monitor": {"interval_ms": 500}},
                    ).revision)
                    assert revision == 1
                    assert perform_as(bob, users_gid, lambda client: client.get_settings().revision) == 1
                    assert perform_as(outsider, service_gid, lambda client: client.get_settings().revision) == {
                        "rejected": "unauthorized",
                    }
                    SOCKET.chmod(0o660)
                    assert perform_as(bob, users_gid, lambda client: client.get_settings().revision) == 1
                    assert perform_as(outsider, service_gid, lambda client: client.get_settings().revision) == {
                        "denied_by_socket": True,
                    }
                    SOCKET.chmod(0o666)
                with daemon_on_socket(executable, listener, service, service_gid, state, runtime_dir):
                    after = perform_as(bob, users_gid, lambda client: [
                        client.get_runtime().instance, client.get_settings().revision,
                    ])
                    assert after[0] != initial and after[1] == 1
                    assert SOCKET.stat().st_ino == inode and SOCKET.stat().st_mode & 0o777 == 0o666
    print("Root-owned listener survived daemon restart. Non-root runtime preserved settings and enforced local enrollment.")


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True))
