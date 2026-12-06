#!/usr/bin/env python3
"""Fail-open launch wrapper for processlasso-linux Game Mode."""
from __future__ import annotations

import argparse
import os
import sys

import psutil

from game_focus import start_focus_helper
from feature_flags import feature_enabled
from daemon_client import DaemonProtocolError, SettingsRejected
from daemon_launch import (
    apply_shared_placement, prepare_shared_launch, review_game_overrides,
)

from launch_options import MARKER_ENV


def _request_shared(argv, profile):
    """Prepare a shared launch and preserve ordinary execution on failure."""
    try:
        return prepare_shared_launch(argv, os.environ, profile)
    except (OSError, DaemonProtocolError, SettingsRejected, ValueError, KeyError, TypeError, AttributeError):
        print("processlasso-linux-game: shared runtime unavailable; launching normally", file=sys.stderr)
        return None


def main(arguments=None):
    """Apply launch policy and prepare MFG before starting the focus helper.

    Parses wrapper arguments and resolves session policy, then prepares an MFG
    plan before focus startup. It supervises a prepared MFG command or executes
    the ordinary wrapped command once. Returns the supervised status when MFG
    runs; the ordinary path replaces this process with the game command (GLOBAL06).
    Autofocus policy and explicit requests require the persisted feature switch
    and supported session; optional suppression preserves launch (PLL-FLAGS-001).
    """
    parser = argparse.ArgumentParser(prog="processlasso-linux-game")
    parser.add_argument("--profile")
    parser.add_argument("--daemon", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--review-game-overrides", "--review-shared-overrides", action="store_true",
                        help="review this account’s launch overrides in a terminal without launching")
    mfg = parser.add_mutually_exclusive_group()
    mfg.add_argument("--mfg", dest="mfg", action="store_true", help="enable configured MFG Unlocker")
    mfg.add_argument("--no-mfg", dest="mfg", action="store_false", help="disable MFG Unlocker")
    parser.set_defaults(mfg=None)
    focus = parser.add_mutually_exclusive_group()
    focus.add_argument("--focus-game", dest="focus_game", action="store_true",
                       help="override settings to focus once (KDE Wayland only)")
    focus.add_argument("--no-focus-game", dest="focus_game", action="store_false",
                       help="override settings to disable launch autofocus")
    parser.set_defaults(focus_game=None)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(arguments)
    command = args.command
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        parser.error("COMMAND is required")
    if args.review_game_overrides:
        try:
            review_game_overrides(command, os.environ, args.profile)
        except (OSError, DaemonProtocolError, SettingsRejected, ValueError, KeyError, TypeError, AttributeError, EOFError):
            print("processlasso-linux-game: could not review the account overrides in this terminal", file=sys.stderr)
            return 1
        return 0
    identity_command = list(command)
    os.environ.pop(MARKER_ENV, None)
    shared = _request_shared(command, args.profile)
    default_focus = False
    if shared is not None:
        for error in apply_shared_placement(shared.placement):
            print(f"processlasso-linux-game: {error}", file=sys.stderr)
        if shared.warning:
            print(f"processlasso-linux-game: {shared.warning}", file=sys.stderr)
        if shared.overrides is not None:
            os.environ.update(shared.overrides.environment)
            command = [*shared.overrides.wrappers, *command]
        os.environ[MARKER_ENV] = shared.token
        default_focus = shared.focus_game

    focus_game = args.focus_game if args.focus_game is not None else default_focus
    if focus_game:
        focus_game = shared is not None and feature_enabled(shared.catalog, "launch_autofocus")
        if not focus_game:
            print("processlasso-linux-game: autofocus disabled or unsupported; launching normally", file=sys.stderr)
    # MFG03/GLOBAL06: complete preparation before starting the bounded focus helper.
    from mfg_game import AutoMfgUnavailable, prepare_launch, run_mfg_launch
    plan = None
    if shared is not None:
        options = {"enabled": args.mfg, "catalog_override": shared.catalog}
        try:
            plan = prepare_launch(args.profile, identity_command, os.environ, **options)
        except AutoMfgUnavailable as exc:
            print(f"processlasso-linux-game: automatic MFG skipped: {exc}", file=sys.stderr)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"processlasso-linux-game: MFG: {exc}", file=sys.stderr)
            return 1
    if focus_game:
        try:
            start_focus_helper(os.getpid(), psutil.Process().create_time())
        except Exception as exc:
            print(f"processlasso-linux-game: autofocus unavailable: {exc}; launching normally",
                  file=sys.stderr)
    if plan is not None:
        try:
            return run_mfg_launch(plan, command)
        except AutoMfgUnavailable as exc:
            # GLOBAL04: only proven-safe acquisition failure permits normal launch.
            print(f"processlasso-linux-game: automatic MFG skipped: {exc}", file=sys.stderr)
        except (OSError, ValueError, RuntimeError) as exc:
            print(f"processlasso-linux-game: MFG: {exc}", file=sys.stderr)
            return 1
    os.execvp(command[0], command)


if __name__ == "__main__":
    sys.exit(main())
