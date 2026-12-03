"""Verify the Rust settings protocol with distinct disposable Linux UIDs.

Run from the repository root as a regular user with subordinate UID mappings:
    PYTHONPATH=. unshare --map-root-user --map-subids python \
        tests/daemon_multi_uid_smoke.py PATH_TO_BUILT_DAEMON
"""

from contextlib import ExitStack
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from daemon_client import DaemonClient, SettingsRejected


def serve_client(uid, socket_path, channel, enrolled):
    os.setuid(uid)
    client = DaemonClient(socket_path)
    try:
        if not enrolled:
            try:
                client.get_settings()
            except SettingsRejected as exc:
                channel.send(("rejected", exc.code))
            else:
                channel.send(("error", "unenrolled account read settings"))
            return
        with client.subscribe_settings() as (updates, _):
            channel.send(("snapshot", next(updates)))
            while True:
                operation = channel.recv()
                if operation == "stop":
                    break
                if operation == "next":
                    channel.send(("update", next(updates)))
                else:
                    revision, changes = operation
                    channel.send(("committed", client.patch_settings(revision, changes)))
    except Exception as exc:
        channel.send(("error", repr(exc)))
    finally:
        channel.close()


def receive(channel, expected):
    if not channel.poll(5):
        raise TimeoutError(f"client did not return {expected}")
    kind, value = channel.recv()
    if kind != expected:
        raise AssertionError(f"expected {expected}, got {kind}: {value}")
    return value


def wait_for_socket(socket_path, server):
    deadline = time.monotonic() + 4
    while not socket_path.exists():
        if server.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError("daemon did not start")
        time.sleep(0.02)


def start_client(context, uid, socket_path, stack, *, enrolled=True):
    caller, worker = context.Pipe()
    process = context.Process(target=serve_client, args=(uid, socket_path, worker, enrolled))
    process.start()
    worker.close()

    def stop():
        caller.close()
        process.join(1)
        if process.is_alive():
            process.terminate()
            process.join(2)
        if process.is_alive():
            process.kill()
            process.join()

    stack.callback(stop)
    return caller


def namespace_test_uids():
    entries = [tuple(map(int, row.split())) for row in Path("/proc/self/uid_map").read_text().splitlines()]
    mapped_unprivileged_root = any(start == 0 and outer != 0 for start, outer, _ in entries)
    uids = []
    for start, _, length in entries:
        first = max(start, 1)
        uids.extend(range(first, min(start + length, first + 4 - len(uids))))
        if len(uids) == 4:
            break
    if os.getuid() != 0 or not mapped_unprivileged_root or len(uids) != 4:
        raise SystemExit("Use an unprivileged user namespace with at least five mapped UIDs")
    return uids[:3], uids[3]


def check_live_settings(binary):
    client_uids, unenrolled_uid = namespace_test_uids()
    context = multiprocessing.get_context("fork")
    with tempfile.TemporaryDirectory(prefix="pll-uids-") as temp:
        temp_path = Path(temp)
        temp_path.chmod(0o750)
        socket_path = temp_path / "daemon.sock"
        command = [str(binary), "--socket", str(socket_path), "--state", str(temp_path / "settings.json")]
        for uid in client_uids:
            command.extend(("--allow-uid", str(uid)))
        with subprocess.Popen(command) as server:
            try:
                wait_for_socket(socket_path, server)
                with ExitStack() as stack:
                    clients = [start_client(context, uid, socket_path, stack) for uid in client_uids]
                    initial = [receive(client, "snapshot") for client in clients]
                    if any(snapshot.revision != 0 for snapshot in initial):
                        raise AssertionError("expected every client to start at revision zero")
                    for index, editor in enumerate(clients):
                        editor.send((index, {"monitor": {"interval_ms": 1000 + index}}))
                        saved = receive(editor, "committed")
                        for client in clients:
                            client.send("next")
                            if receive(client, "update") != saved:
                                raise AssertionError("client did not receive the committed revision")
                    foreign = start_client(context, unenrolled_uid, socket_path, stack, enrolled=False)
                    if receive(foreign, "rejected") != "unauthorized":
                        raise AssertionError("unenrolled account was not rejected")
                    for client in clients:
                        client.send("stop")
            finally:
                server.terminate()
                try:
                    server.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=2)
    print("Settings propagated across three authenticated UIDs; fourth UID denied.")


if __name__ == "__main__":
    check_live_settings(Path(sys.argv[1]).resolve(strict=True))
