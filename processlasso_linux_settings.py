"""Review and migrate this account's legacy settings into the shared daemon."""

import argparse
import json
import os
from pathlib import Path
import stat
import sys

from config import CONFIG_FILE
from daemon_client import DaemonClient, DaemonProtocolError, MAX_MESSAGE_BYTES, SettingsConflict, SettingsRejected
from settings_migration import plan_migration


def read_legacy_config(path):
    """Read a bounded JSON config without running the legacy migrations or saving."""
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("The legacy configuration must be a regular file.")
        data = stream.read(MAX_MESSAGE_BYTES + 1)
    if len(data) > MAX_MESSAGE_BYTES:
        raise ValueError("The legacy configuration exceeds the shared settings size limit.")
    config = json.loads(data)
    if not isinstance(config, dict):
        raise ValueError("The legacy configuration must contain a JSON object.")
    return config


def _show_conflict(conflict):
    """Display JSON literals so config values cannot inject terminal controls."""
    print(f"Conflict in {json.dumps(conflict.path)}")
    print(f"  Shared: {json.dumps(conflict.shared, sort_keys=True)}")
    print(f"  Local:  {json.dumps(conflict.local, sort_keys=True)}")
    if conflict.path.startswith("game_mode.games"):
        print("Check the profile IDs before replacing this group. Local MFG mappings use those IDs.")


def _choose_conflict(conflict):
    _show_conflict(conflict)
    while True:
        answer = input("Keep shared, use local, or quit? [k/l/q] ").strip().lower()
        if answer in ("k", "l"):
            return answer == "l"
        if answer in ("q", ""):
            raise EOFError


def migrate(path, *, preview=False, include_launch_overrides=False, client=None):
    """Review settings from this account and submit one revision-checked patch."""
    if not preview and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise ValueError("Run migration in an interactive terminal or use --preview.")
    legacy = read_legacy_config(path)
    client = DaemonClient() if client is None else client
    current = client.get_settings()
    print(f"Shared settings revision {current.revision}")
    plan = plan_migration(
        current.settings, legacy, include_launch_overrides=include_launch_overrides,
        choose=None if preview else _choose_conflict,
    )
    if plan.omitted_launch_overrides:
        print("Local launch wrappers and environment overrides were left out. "
              "Use --include-launch-overrides to review them for sharing.")
    if preview:
        for conflict in plan.conflicts:
            _show_conflict(conflict)
        if plan.conflicts:
            print("Preview keeps shared values for unresolved conflicts.")
    if not plan.changes:
        print("No changes to save.")
        return 0

    print("Changes to shared settings:")
    print(json.dumps(plan.changes, indent=2, sort_keys=True, allow_nan=False))
    if preview:
        return 0
    if input("Type apply to save these changes: ").strip() != "apply":
        print("Migration cancelled.")
        return 0

    try:
        committed = client.patch_settings(current.revision, plan.changes)
    except SettingsConflict as exc:
        print(
            f"Shared settings advanced to revision {exc.current.revision}. "
            "Run migration again to review the new values.",
            file=sys.stderr,
        )
        return 1
    except SettingsRejected:
        raise
    except (OSError, DaemonProtocolError):
        print(
            "Could not confirm the save. Check the current shared settings before retrying.",
            file=sys.stderr,
        )
        return 1
    print(f"Saved shared settings revision {committed.revision}.")
    return 0


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="processlasso-linux-settings")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("show", help="print the committed shared settings as JSON")
    migration = commands.add_parser("migrate", help="review and import this account's legacy settings")
    migration.add_argument("--preview", action="store_true", help="show the proposed import without saving")
    migration.add_argument("--file", type=Path, default=CONFIG_FILE, help="read a different legacy config file")
    migration.add_argument(
        "--include-launch-overrides", action="store_true",
        help="include local wrapper commands and environment values in review",
    )
    args = parser.parse_args(arguments)
    try:
        if args.command == "show":
            print(json.dumps(DaemonClient().get_settings().settings, indent=2, sort_keys=True, allow_nan=False))
            return 0
        return migrate(args.file, preview=args.preview, include_launch_overrides=args.include_launch_overrides)
    except (EOFError, KeyboardInterrupt):
        print("\nMigration cancelled.")
        return 0
    except (OSError, ValueError, DaemonProtocolError, SettingsRejected, RecursionError) as exc:
        operation = "Could not read shared settings" if args.command == "show" else "Migration failed"
        print(f"{operation}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
