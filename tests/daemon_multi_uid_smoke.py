"""Verify the Rust settings protocol with distinct disposable Linux UIDs.

Run from the repository root as a regular user with subordinate UID mappings:
    PYTHONPATH=. unshare --map-root-user --map-subids python \
        tests/daemon_multi_uid_smoke.py PATH_TO_BUILT_DAEMON
"""

from contextlib import ExitStack, contextmanager
import multiprocessing
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

from daemon_client import DaemonClient, SettingsConflict, SettingsRejected
import daemon_launch
import mfg_game  # Loaded before the fixture forks and changes to a mapped UID.
import processlasso_linux_game as launcher


def serve_client(uid, socket_path, channel, enrolled):
    os.setuid(uid)
    client = DaemonClient(socket_path)
    try:
        if not enrolled:
            for query in (client.get_settings, client.get_runtime,
                          lambda: client.register_game("Unenrolled launch")):
                try:
                    query()
                except SettingsRejected as exc:
                    channel.send(("rejected", exc.code))
                else:
                    channel.send(("error", "unenrolled account read daemon data"))
            return
        with client.subscribe_settings() as (updates, _):
            channel.send(("snapshot", next(updates)))
            while True:
                operation = channel.recv()
                if operation == "stop":
                    break
                if operation == "next":
                    channel.send(("update", next(updates)))
                elif operation == "runtime":
                    channel.send(("runtime", client.get_runtime()))
                elif operation[0] == "account":
                    channel.send(("account", client.get_settings(scope="account")))
                elif operation[0] == "patch_account":
                    revision, changes = operation[1:]
                    channel.send(("account", client.patch_settings(revision, changes, scope="account")))
                elif operation[0] == "register_stale":
                    try:
                        client.register_game("Stale launch", settings_revision=operation[1])
                    except SettingsRejected as exc:
                        channel.send(("rejected", exc.code))
                    else:
                        channel.send(("error", "stale launch registered"))
                elif operation[0] == "register":
                    reply = client.register_game(operation[1])
                    channel.send(("game", (reply.id, os.getuid(), os.getpid())))
                else:
                    revision, changes = operation
                    try:
                        result = client.patch_settings(revision, changes)
                    except SettingsConflict as exc:
                        channel.send(("conflict", exc.current))
                    except SettingsRejected as exc:
                        channel.send(("rejected", exc.code))
                    else:
                        channel.send(("committed", result))
    except Exception as exc:
        channel.send(("error", repr(exc)))
    finally:
        channel.close()


def read_response(channel):
    if not channel.poll(5):
        raise TimeoutError("client did not reply")
    return channel.recv()


def receive(channel, expected):
    kind, value = read_response(channel)
    if kind != expected:
        raise AssertionError(f"expected {expected}, got {kind}: {value}")
    return value


def wait_for_socket(socket_path, server):
    deadline = time.monotonic() + 4
    while not socket_path.exists():
        if server.poll() is not None or time.monotonic() > deadline:
            raise RuntimeError("daemon did not start")
        time.sleep(0.02)


@contextmanager
def run_daemon(command, socket_path):
    with subprocess.Popen(command) as server:
        try:
            wait_for_socket(socket_path, server)
            yield server
        finally:
            server.terminate()
            try:
                server.wait(timeout=2)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=2)


def verify_shared_generation(clients, revision, games=()):
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        for client in clients:
            client.send("runtime")
        first, *others = [receive(client, "runtime") for client in clients]
        active = {(game.id, game.owner_uid, game.root_pid) for game in first.games}
        if (first.settings_revision == revision and first.processes
                and first.hardware is not None and first.hardware.ram is not None
                and first.games_verified and active == set(games)
                and all(snapshot == first for snapshot in others)):
            return first
        time.sleep(0.05)
    raise AssertionError("clients did not observe the same current runtime generation")


def run_game_wrapper(uid, socket_path, expected_environment):
    """Run the real launcher with a dummy game that checks one inherited variable."""
    os.setuid(uid)
    os.environ.clear()
    os.environ["PATH"] = "/usr/bin:/bin"
    daemon_launch.DaemonClient = lambda: DaemonClient(socket_path)
    command = [
        "/usr/bin/sh", "-c", 'test "$PLL_ACCOUNT_FIXTURE" = "$1" || exit 47; exec /usr/bin/sleep 20',
        "fixture", expected_environment,
    ]
    raise SystemExit(launcher.main([
        "--daemon", "--no-mfg", "--no-focus-game", "--profile", "launch-placement", *command,
    ]))


def verify_real_launchers(context, owners, socket_path, observer, revision):
    """Use the same profile ID for two accounts and require different launch environments."""
    selected_cpu = min(os.sched_getaffinity(0))
    inherited_nice = os.getpriority(os.PRIO_PROCESS, 0)
    expected_nice = max(-15, min(19, inherited_nice + 3))
    observer.send((revision, {
        "cpu": {"default_affinity": str(selected_cpu)},
        "process_policies": [
            {"process_name": "SLEEP", "nice": 9},
            {"process_name": "sleep", "ionice_class": 2, "ionice_level": 4},
        ],
    }))
    saved = receive(observer, "committed")
    snapshots = []
    for uid, channel, marker in owners:
        channel.send(("account",))
        initial = receive(channel, "account")
        channel.send(("patch_account", initial.revision, {"game_mode": {"games": [{
            "id": "launch-placement", "name": "sleep", "executable_aliases": ["sleep"],
            "environment": [f"PLL_ACCOUNT_FIXTURE={marker}"],
            "affinity": str(selected_cpu), "nice": {"type": "offset", "offset": 3},
        }]}}))
        private = receive(channel, "account")
        assert private.revision == initial.revision + 1
        channel.send(("register_stale", initial.revision))
        assert receive(channel, "rejected") == "launch_settings_changed"
        snapshots.append(private)
    for (_, channel, _), snapshot in zip(owners, snapshots):
        channel.send(("account",))
        assert receive(channel, "account") == snapshot
    verify_shared_generation([observer], saved.revision)

    running = []
    try:
        for uid, _, marker in owners:
            process = context.Process(target=run_game_wrapper, args=(uid, socket_path, marker))
            process.start()
            running.append((uid, process))
        deadline = time.monotonic() + 4
        while all(child.is_alive() for _, child in running) and time.monotonic() < deadline:
            observer.send("runtime")
            runtime = receive(observer, "runtime")
            sampled = {row.pid: row for row in runtime.processes or ()}
            active = {(row.owner_uid, row.root_pid, row.name) for row in runtime.games}
            if runtime.games_verified and all(
                (uid, child.pid, "sleep") in active and child.pid in sampled
                and sampled[child.pid].comm == "sleep" for uid, child in running
            ):
                for _, child in running:
                    row = sampled[child.pid]
                    assert row.planned_policy.affinity_kind is None
                    assert row.planned_policy.nice.value == 9
                    assert row.planned_policy.ionice == (2, 4)
                    assert os.sched_getaffinity(child.pid) == {selected_cpu}
                    assert os.getpriority(os.PRIO_PROCESS, 0) == inherited_nice
                    assert os.getpriority(os.PRIO_PROCESS, child.pid) == expected_nice
                break
            time.sleep(0.05)
        else:
            results = [(uid, child.exitcode) for uid, child in running]
            raise AssertionError(f"dummy games failed their account environment or launch checks: {results}")
    finally:
        for _, child in running:
            if child.is_alive():
                child.terminate()
            child.join(2)
            if child.is_alive():
                child.kill()
                child.join()
    verify_shared_generation([observer], saved.revision)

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


def check_shared_runtime(binary):
    client_uids, unenrolled_uid = namespace_test_uids()
    context = multiprocessing.get_context("fork")
    with tempfile.TemporaryDirectory(prefix="pll-uids-") as temp, ExitStack() as clients_stack:
        temp_path = Path(temp)
        temp_path.chmod(0o750)
        socket_path = temp_path / "daemon.sock"
        boot_state = temp_path / "runtime"
        boot_state.mkdir(mode=0o700)
        command = [str(binary), "--socket", str(socket_path), "--state", str(temp_path / "settings.json"),
                   "--runtime-state-dir", str(boot_state)]
        for uid in client_uids:
            command.extend(("--allow-uid", str(uid)))
        with run_daemon(command, socket_path) as server, ExitStack() as stack:
            clients = [start_client(context, uid, socket_path, clients_stack) for uid in client_uids]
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
            # Queue both writers before reading either reply. The losing account
            # receives the winning revision, and all three subscriptions see it once.
            revision = saved.revision
            for index, client in enumerate(clients[:2]):
                client.send((revision, {"monitor": {"interval_ms": 850 + index}}))
            responses = dict(read_response(client) for client in clients[:2])
            assert set(responses) == {"committed", "conflict"}
            saved = responses["committed"]
            assert saved.revision == revision + 1
            assert responses["conflict"] == saved
            for client in clients:
                client.send("next")
                assert receive(client, "update") == saved

            # Block only the next durable temporary write inside this fixture.
            collision = (temp_path / "settings.json").with_suffix(f".tmp.{server.pid}")
            collision.write_bytes(b"occupied test file")
            proposed = {"monitor": {"interval_ms": 900}}
            clients[2].send((saved.revision, proposed))
            assert receive(clients[2], "rejected") == "persistence_failed"
            assert collision.read_bytes() == b"occupied test file"
            collision.unlink()
            clients[2].send((saved.revision, proposed))
            saved = receive(clients[2], "committed")
            assert saved.revision == revision + 2
            for client in clients:
                client.send("next")
                assert receive(client, "update") == saved

            for index, client in enumerate(clients[:2]):
                client.send(("register", f"Example game {index + 1}"))
            games = [receive(client, "game") for client in clients[:2]]
            previous = verify_shared_generation(clients, saved.revision, games)
            if not (boot_state / "sessions.json").is_file() or (temp_path / "settings.json.sessions").exists():
                raise AssertionError("session recovery was written beside durable settings")
            foreign = start_client(context, unenrolled_uid, socket_path, stack, enrolled=False)
            for _ in range(3):
                if receive(foreign, "rejected") != "unauthorized":
                    raise AssertionError("unenrolled account was not rejected")

        # The development daemon leaves its socket in this private test directory.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(socket_path))
            except ConnectionRefusedError:
                socket_path.unlink()
            else:
                raise AssertionError("a listener survived daemon shutdown")

        with run_daemon(command, socket_path), ExitStack() as stack:
            returning = start_client(context, client_uids[0], socket_path, stack)
            if receive(returning, "snapshot") != saved:
                raise AssertionError("restarted daemon lost a committed revision")
            restarted = verify_shared_generation([returning], saved.revision, games)
            if restarted.instance == previous.instance:
                raise AssertionError("runtime instance identifier survived daemon restart")
            clients[0].send("stop")
            verify_shared_generation([returning], saved.revision, games[1:])
            clients[1].send("stop")
            verify_shared_generation([returning], saved.revision)
            second = start_client(context, client_uids[1], socket_path, stack)
            assert receive(second, "snapshot") == saved
            verify_real_launchers(context, [
                (client_uids[0], returning, "primary"),
                (client_uids[1], second, "streaming"),
            ], socket_path, returning, saved.revision)
            second.send("stop")
            clients[2].send("stop")
            returning.send("stop")
    print("Three authenticated UIDs shared a runtime generation. Concurrent edits produced one commit; "
          "a failed save published nothing. Fourth UID denied. "
          "Restart retained settings and two live games. Each exit was published. "
          "Both game wrappers inherited distinct account environments and their selected placement. Policy proposals exempted games from default affinity.")


if __name__ == "__main__":
    check_shared_runtime(Path(sys.argv[1]).resolve(strict=True))
