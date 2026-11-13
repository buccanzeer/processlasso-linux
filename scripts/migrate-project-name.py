#!/usr/bin/env python3
"""Offline, inode-preserving storage migration for the project rename.

PLL-RENAME-001: stop managed services before invoking this command. Existing
canonical destinations require operator reconciliation; stored bytes are opaque.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

OLD_NAME = "process-lasso"
NEW_NAME = "processlasso-linux"
MARKER = b"PROCESS_LASSO_GAME_SESSION="


def migration_paths(home: Path, environment: dict[str, str], uid: int,
                    fallback_root: Path = Path("/tmp")):
    """Return deduplicated old/new paths, including fixed config/state homes.

    PLL-RENAME-001/R1/R2: include the fixed scheduler ledger home and runtime
    fallback beneath fallback_root when the configured runtime is absent.
    """
    roots = [home / ".config", Path(environment.get("XDG_CONFIG_HOME") or home / ".config"),
             Path(environment.get("XDG_DATA_HOME") or home / ".local/share"),
             home / ".local/state",
             Path(environment.get("XDG_STATE_HOME") or home / ".local/state")]
    pairs = []
    seen = set()
    for root in roots:
        root = root.resolve()
        if root not in seen:
            seen.add(root)
            pairs.append((root / OLD_NAME, root / NEW_NAME))
    runtime = Path(environment.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}")
    pairs.append((runtime / f"{OLD_NAME}-game-sessions.json",
                  runtime / f"{NEW_NAME}-game-sessions.json"))
    if not runtime.is_dir():
        pairs.append((fallback_root / f"{OLD_NAME}-{uid}" / f"{OLD_NAME}-game-sessions.json",
                      fallback_root / f"{NEW_NAME}-{uid}" / f"{NEW_NAME}-game-sessions.json"))
    return pairs


def ensure_offline(proc: Path, uid: int):
    """Reject readable same-user app or game-session processes before moves.

    PLL-RENAME-001: /proc races are expected as processes exit; marker-bearing
    games must exit normally so their saved scheduler state remains recoverable.
    """
    names = {"processlasso", "process-lasso", "processlasso-linux"}
    commands = names | {name + "-game" for name in names}
    for entry in proc.iterdir():
        if not entry.name.isdecimal() or int(entry.name) == os.getpid():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            argv = (entry / "cmdline").read_bytes().split(b"\0")
            comm = (entry / "comm").read_text().strip()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        try:
            environment = (entry / "environ").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            environment = []
        command = Path(os.fsdecode(argv[0])).name if argv[0] else ""
        if (any(item.startswith(MARKER) for item in environment)
                or command in commands or comm in names
                or comm == NEW_NAME[:15]):
            raise RuntimeError(f"process {entry.name} is still managed; close the app and games before migrating")


def migrate(pairs):
    """Preflight the complete plan, then rename each existing source in place.

    PLL-RENAME-001: reject collisions, links and cross-device moves before any
    rename; preserve directory, lock-file and state-file inode identity. R2
    fallback parents are created only after the complete plan passes preflight.
    """
    pending = []
    for source, destination in pairs:
        if not os.path.lexists(source):
            continue
        if source.is_symlink():
            raise RuntimeError(f"legacy storage is a symlink: {source}")
        if os.path.lexists(destination):
            raise RuntimeError(f"destination already exists: {destination}; reconcile it before migrating")
        ancestor = destination.parent
        while not os.path.lexists(ancestor):
            ancestor = ancestor.parent
        if not ancestor.is_dir():
            raise RuntimeError(f"destination parent is not a directory: {ancestor}")
        if source.stat().st_dev != ancestor.stat().st_dev:
            raise RuntimeError(f"cross-device migration requires manual reconciliation: {source}")
        pending.append((source, destination))
    for source, destination in pending:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.rename(source, destination)
    return pending


def main():
    """Check offline processes and migrate current-user paths; return CLI status."""
    try:
        ensure_offline(Path("/proc"), os.getuid())
        moved = migrate(migration_paths(Path.home(), dict(os.environ), os.getuid()))
    except (OSError, RuntimeError) as exc:
        print(f"Storage migration failed: {exc}", file=sys.stderr)
        return 1
    for source, destination in moved:
        print(f"Migrated {source} -> {destination}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
