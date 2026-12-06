"""Verify live DRM resident-memory sampling and account boundaries on a render node.

Run with a readable AMD or Intel render node from the repository root:
    PYTHONPATH=. unshare --map-root-user --map-subids --mount --propagation private --pid --fork --mount-proc \
        python tests/daemon_drm_smoke.py DAEMON HELPER /dev/dri/renderD129
"""

from contextlib import contextmanager
import os
from pathlib import Path
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

import daemon_activation_smoke as activation


@contextmanager
def opened_gpu(uid, gid, render_node, *, dumpable=True):
    """Keep a real client and many duplicate descriptors alive under one mapped UID."""
    program = r"""
import ctypes, os, sys, time
fd = os.open(sys.argv[1], os.O_RDONLY)
duplicates = [os.dup(fd) for _ in range(70)]
if sys.argv[2] == "0":
    assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0
print("ready", flush=True)
time.sleep(45)
"""
    with subprocess.Popen(
        [sys.executable, "-c", program, str(render_node), str(int(dumpable))],
        user=uid, group=gid, extra_groups=[], stdout=subprocess.PIPE, text=True,
    ) as child:
        try:
            assert select.select([child.stdout], [], [], 5)[0]
            assert child.stdout.readline().strip() == "ready"
            yield child.pid
        finally:
            child.terminate()
            child.wait(timeout=5)


def helper_reply(uid, identities):
    """Use the production typed frame and return its header and exact payload."""
    request = b"PLD1" + struct.pack("<II", uid, len(identities))
    request += b"".join(struct.pack("<IQ", pid, ticks) for pid, ticks in identities)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stream:
        stream.settimeout(4)
        stream.connect(str(activation.HELPER_SOCKET))
        stream.sendall(request)
        stream.shutdown(socket.SHUT_WR)
        with stream.makefile("rb") as reply:
            magic, status, count = struct.unpack("<4sII", reply.read(12))
            payload = reply.read(count + 1)
        assert magic == b"PLD1" and len(payload) == count
        return [status, payload.hex()]


def direct_helper_denied(uid, identity):
    """An enrolled desktop peer cannot use the privileged sampling endpoint."""
    try:
        helper_reply(uid, [identity])
    except (ConnectionError, struct.error):
        return True
    return False


def lifetime(pid):
    """Read the exact boot-local start tick from the private process table."""
    raw = Path(f"/proc/{pid}/stat").read_bytes()
    return (pid, int(raw[raw.rindex(b")") + 2:].split()[19]))


def assert_runtime(client, first, second, hidden, outsider):
    """The two enrolled clients report through one runtime, while hidden rows stay absent."""
    seen = set()
    expires = time.monotonic() + 12
    while time.monotonic() < expires:
        rows = {row.pid: row for row in client.get_runtime().processes or ()}
        for pid in (hidden, outsider):
            if pid in rows:
                assert rows[pid].gpu_memory_used is None
        for pid in (first, second):
            row = rows.get(pid)
            if row is not None and row.gpu_memory_used is not None:
                assert row.gpu_memory_used >= 0
                seen.add(pid)
        if len(seen) == 2:
            return True
        time.sleep(0.05)
    raise AssertionError(f"Missing live GPU observations for {set((first, second)) - seen}")


def check(binary, helper, render_node):
    activation.require_private_pid_namespace()
    service, alice, bob, outsider = activation.fixture_ids("/proc/self/uid_map", 4)
    service_gid, users_gid = activation.fixture_ids("/proc/self/gid_map", 2)
    with tempfile.TemporaryDirectory(prefix="pll-drm-") as root:
        directory = Path(root)
        directory.chmod(0o755)
        daemon = directory / "daemon"
        privileged = directory / "privileged"
        for source, target in ((binary, daemon), (helper, privileged)):
            shutil.copyfile(source, target)
            target.chmod(0o755)
        with activation.synthetic_accounts(
            directory, service, alice, bob, outsider, service_gid, users_gid,
        ):
            activation.SOCKET.parent.mkdir(mode=0o755)
            durable = directory / "durable"
            runtime = activation.SOCKET.parent / "state"
            for state in (durable, runtime):
                state.mkdir(mode=0o700)
                os.chown(state, service, service_gid)
            with (
                activation.helper_on_socket(privileged, service, service_gid),
                opened_gpu(alice, service_gid, render_node) as first,
                opened_gpu(bob, users_gid, render_node) as second,
                opened_gpu(alice, service_gid, render_node, dumpable=False) as hidden,
                opened_gpu(outsider, service_gid, render_node) as foreign,
                socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            ):
                listener.bind(str(activation.SOCKET))
                activation.SOCKET.chmod(0o666)
                listener.listen(8)
                first_id = lifetime(first)
                assert activation.perform_as(
                    alice, service_gid, lambda _: direct_helper_denied(alice, first_id),
                ) is True
                missing = [0, "0100"]  # One row with an unavailable observation.
                for wrong in (lifetime(second), lifetime(hidden), (first, first_id[1] + 1)):
                    assert activation.perform_as(
                        service, service_gid, lambda _: helper_reply(alice, [wrong]),
                    ) == missing
                assert activation.perform_as(
                    service, service_gid, lambda _: helper_reply(outsider, [lifetime(foreign)]),
                ) == [1, ""]
                with activation.daemon_on_socket(
                    daemon, listener, service, service_gid, durable / "settings.json", runtime,
                ):
                    for uid, gid in ((alice, service_gid), (bob, users_gid)):
                        assert activation.perform_as(
                            uid, gid, lambda client: assert_runtime(client, first, second, hidden, foreign),
                        ) is True
    print("Two enrolled accounts observed real DRM resident memory despite duplicated descriptors.")
    print("Stale lifetime, foreign UID, unenrolled UID and non-dumpable targets remained unavailable.")


if __name__ == "__main__":
    check(*(Path(arg).resolve(strict=True) for arg in sys.argv[1:]))
