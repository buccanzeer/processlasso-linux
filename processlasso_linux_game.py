#!/usr/bin/env python3
"""Fail-open launch wrapper for processlasso-linux Game Mode."""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time

import psutil

from game_focus import start_focus_helper
from feature_flags import feature_enabled, feature_enabled_from_disk
from daemon_client import DaemonProtocolError, SettingsRejected
from daemon_launch import (
    apply_shared_placement, daemon_mode_configured, prepare_shared_launch, review_game_overrides,
)

from game_mode import (
    MARKER_ENV,
    apply_launch_policy,
    parse_environment_assignments,
    parse_wrapper_commands,
    socket_path,
)


def _request(argv, profile=None):
    request = {"pid": os.getpid(), "start_time": psutil.Process().create_time(),
               "argv": argv, "profile": profile,
               "environment": {k: v for k, v in os.environ.items()
                               if k.startswith("Steam") or k.startswith("STEAM_")
                               or k in ("GAME_NAME", "GAME_DIRECTORY")}}
    deadline = time.monotonic() + 5
    started = False
    while time.monotonic() < deadline:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            client.connect(str(socket_path()))
            client.sendall(json.dumps(request).encode())
            client.shutdown(socket.SHUT_WR)
            return json.loads(client.recv(1024 * 1024).decode())
        except OSError:
            if not started:
                try:
                    subprocess.run(["systemctl", "--user", "start", "processlasso-linux.service"],
                                   check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except OSError:
                    pass
                started = True
            time.sleep(.1)
        finally:
            client.close()
    return {"ok": False, "error": "processlasso-linux IPC unavailable"}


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
    parser.add_argument("--daemon", action="store_true", help="use the shared runtime for this launch")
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
    daemon_mode = args.daemon or daemon_mode_configured()
    shared = None
    default_focus = False
    if daemon_mode:
        os.environ.pop(MARKER_ENV, None)
        shared = _request_shared(command, args.profile)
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
    else:
        response = _request(command, args.profile)
        if response.get("ok"):
            policy = response.get("policy", {})
            for error in apply_launch_policy(os.getpid(), policy):
                print(f"processlasso-linux-game: {error}", file=sys.stderr)
            try:
                os.environ.update(parse_environment_assignments(
                    policy.get("environment", [])
                ))
            except ValueError as exc:
                print(f"processlasso-linux-game: {exc}; ignoring environment overrides",
                      file=sys.stderr)
            try:
                command = parse_wrapper_commands(policy.get("wrappers", [])) + command
            except ValueError as exc:
                print(f"processlasso-linux-game: {exc}; ignoring launch wrappers",
                      file=sys.stderr)
            os.environ[MARKER_ENV] = response["token"]
            default_focus = policy.get("focus_game") is True
        else:
            print(f"processlasso-linux-game: {response.get('error', 'activation failed')}; launching normally",
                  file=sys.stderr)

    focus_game = args.focus_game if args.focus_game is not None else default_focus
    if focus_game:
        if daemon_mode:
            focus_game = shared is not None and feature_enabled(shared.catalog, "launch_autofocus")
        else:
            focus_game = feature_enabled_from_disk("launch_autofocus")
        if not focus_game:
            print("processlasso-linux-game: autofocus disabled or unsupported; launching normally", file=sys.stderr)
    # MFG03/GLOBAL06: complete preparation before starting the bounded focus helper.
    from mfg_game import AutoMfgUnavailable, prepare_launch, run_mfg_launch
    plan = None
    if not daemon_mode or shared is not None:
        options = {"enabled": args.mfg}
        if shared is not None:
            options["catalog_override"] = shared.catalog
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
