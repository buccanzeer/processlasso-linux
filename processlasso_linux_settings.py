"""Review and migrate legacy settings through the shared daemon."""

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


def _show_conflict(conflict, label="Shared"):
    """Display JSON literals so config values cannot inject terminal controls."""
    print(f"Conflict in {json.dumps(conflict.path)}")
    print(f"  {label}: {json.dumps(conflict.shared, sort_keys=True)}")
    print(f"  Local:  {json.dumps(conflict.local, sort_keys=True)}")
    if conflict.path.startswith("game_mode.games"):
        print("Check the profile IDs before replacing this group. Local MFG mappings use those IDs.")


def _choose_conflict(conflict, label="Shared"):
    _show_conflict(conflict, label)
    while True:
        answer = input("Keep saved, use local, or quit? [k/l/q] ").strip().lower()
        if answer in ("k", "l"):
            return answer == "l"
        if answer in ("q", ""):
            raise EOFError


def migrate(path, *, preview=False, account=False, client=None):
    """Review settings from this account and submit one revision-checked patch."""
    if not preview and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise ValueError("Run migration in an interactive terminal or use --preview.")
    legacy = read_legacy_config(path)
    archived = legacy.get("settings")
    if account and "game_mode" not in legacy and isinstance(archived, dict) and "game_mode" in archived:
        raise ValueError("Extract the reviewed settings.game_mode into a top-level game_mode object first.")
    client = DaemonClient() if client is None else client
    scope = {"scope": "account"} if account else {}
    label = "Account game" if account else "Shared"
    current = client.get_settings(**scope)
    print(f"{label} settings revision {current.revision}")
    legacy_game = legacy.get("game_mode")
    game = legacy_game if isinstance(legacy_game, dict) else {}
    if account:
        source = {"game_mode": {key: value for key, value in game.items()
                                if key != "ccd_preference"}}
    else:
        source = dict(legacy)
        source["game_mode"] = {key: game[key] for key in ("ccd_preference",) if key in game}
    plan = plan_migration(
        current.settings, source, include_launch_overrides=account,
        choose=None if preview else lambda conflict: _choose_conflict(conflict, label),
    )
    if not account and game.keys() - {"ccd_preference"}:
        print("Review this account’s game profiles, wrappers and environment with migrate --account.")
    if preview:
        for conflict in plan.conflicts:
            _show_conflict(conflict, label)
        if plan.conflicts:
            print("Preview keeps saved values for unresolved conflicts.")
    if not plan.changes:
        print("No changes to save.")
        return 0

    print(f"Changes to {label.lower()} settings:")
    print(json.dumps(plan.changes, indent=2, sort_keys=True, allow_nan=False))
    if preview:
        return 0
    if input("Type apply to save these changes: ").strip() != "apply":
        print("Migration cancelled.")
        return 0

    try:
        committed = client.patch_settings(current.revision, plan.changes, **scope)
    except SettingsConflict as exc:
        print(
            f"{label} settings advanced to revision {exc.current.revision}. "
            "Run migration again to review the new values.",
            file=sys.stderr,
        )
        return 1
    except SettingsRejected:
        raise
    except (OSError, DaemonProtocolError):
        print(
            "Could not confirm the save. Check the current settings before retrying.",
            file=sys.stderr,
        )
        return 1
    print(f"Saved {label.lower()} settings revision {committed.revision}.")
    return 0


def main(arguments=None):
    parser = argparse.ArgumentParser(prog="processlasso-linux-settings")
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="print committed settings as JSON")
    show.add_argument("--account", action="store_true", help="print this account’s private game settings")
    migration = commands.add_parser("migrate", help="review and import this account's legacy settings")
    migration.add_argument("--preview", action="store_true", help="show the proposed import without saving")
    migration.add_argument("--file", type=Path, default=CONFIG_FILE, help="read a different legacy config file")
    migration.add_argument("--account", action="store_true",
                           help="import only this account’s game profiles and launch settings")
    migration.add_argument("--include-launch-overrides", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(arguments)
    try:
        if args.command == "show":
            scope = {"scope": "account"} if args.account else {}
            print(json.dumps(DaemonClient().get_settings(**scope).settings, indent=2, sort_keys=True, allow_nan=False))
            return 0
        if args.include_launch_overrides and not args.account:
            raise ValueError("Use migrate --account to review private launch overrides.")
        return migrate(args.file, preview=args.preview, account=args.account)
    except (EOFError, KeyboardInterrupt):
        print("\nMigration cancelled.")
        return 0
    except (OSError, ValueError, DaemonProtocolError, SettingsRejected, RecursionError) as exc:
        operation = "Could not read settings" if args.command == "show" else "Migration failed"
        print(f"{operation}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
