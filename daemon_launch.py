"""Resolve this account’s daemon-managed launch settings and apply launch placement."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys

from daemon_client import DaemonClient, LaunchPlacement, SettingsRejected
from game_identity import GameCatalog, effective_policy
from game_mode import MARKER_ENV, parse_environment_assignments, parse_wrapper_commands


SYSTEM_DAEMON_MODE = Path("/etc/processlasso-linux/daemon-mode")


def daemon_mode_configured(path=SYSTEM_DAEMON_MODE):
    """Treat an installed mode marker or inaccessible configuration as daemon mode."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


@dataclass(frozen=True)
class LaunchOverrides:
    """The wrapper argv and environment saved by the launching account."""

    scope: str
    wrappers: tuple[str, ...]
    environment: tuple[tuple[str, str], ...]

    @classmethod
    def from_policy(cls, scope, policy):
        wrappers = tuple(parse_wrapper_commands(policy.get("wrappers")))
        environment = parse_environment_assignments(policy.get("environment"))
        if MARKER_ENV in environment or any("\0" in value for value in (*wrappers, *environment.values())):
            raise ValueError("Invalid account launch override")
        return cls(scope, wrappers, tuple(sorted(environment.items())))


@dataclass(frozen=True)
class SharedLaunch:
    """A daemon registration paired with the caller’s private launch settings."""

    catalog: dict
    token: str
    overrides: LaunchOverrides | None
    focus_game: bool
    warning: str | None
    placement: LaunchPlacement | None


def _resolve_launch(catalog, argv, environment, profile):
    game_config = deepcopy(catalog.get("game_mode", {}))
    known_ids = {entry.get("id") for entry in game_config.get("games", [])
                 if isinstance(entry.get("id"), str)}
    identity, _ = GameCatalog(game_config).resolve(argv, environment, profile)
    profile_id = identity.game_id if identity and identity.game_id in known_ids else None
    name = identity.name if identity else "Game"
    # User-edited profiles may contain controls or oversized labels. Those are only display names.
    if not name.strip() or len(name.encode("utf-8")) > 256 or not name.isprintable():
        name = "Game"

    policy = effective_policy(game_config, identity)
    scope = "defaults"
    if identity and (identity.wrappers != "inherit" or identity.environment != "inherit"):
        scope = f"profile:{identity.game_id}"
    return name, scope, policy, profile_id


def prepare_shared_launch(argv, environment, profile=None, *, client=None):
    """Read a committed snapshot, keep launch arguments local, and register the caller."""
    client = DaemonClient() if client is None else client
    shared_features = client.get_settings().settings.get("features", {})
    for attempt in range(2):
        snapshot = client.get_settings(scope="account")
        catalog = {**snapshot.settings, "features": shared_features}
        name, scope, policy, profile_id = _resolve_launch(catalog, argv, environment, profile)
        try:
            registration = client.register_game(
                name, settings_revision=snapshot.revision, profile_id=profile_id,
            )
        except SettingsRejected as exc:
            if attempt or exc.code != "launch_settings_changed":
                raise
        else:
            break

    warning = None
    try:
        overrides = LaunchOverrides.from_policy(scope, policy)
    except ValueError:
        overrides = None
        warning = "Invalid account launch overrides; launching without them"

    return SharedLaunch(
        catalog, registration.token, overrides, policy["focus_game"], warning, registration.placement,
    )


def apply_shared_placement(placement):
    """Apply the daemon's one-time placement to this wrapper and its future descendants."""
    if placement is None:
        return []
    messages = {
        "invalid_affinity": "invalid shared launch affinity; keeping inherited affinity",
        "invalid_nice": "invalid shared launch nice setting; keeping inherited priority",
    }
    errors = [messages[warning] for warning in placement.warnings]
    if placement.affinity is not None:
        try:
            _set_launch_affinity(placement.affinity)
        except OSError as exc:
            errors.append(f"could not apply shared launch affinity: {exc}")
    if placement.nice is not None:
        nice = placement.nice
        try:
            current = os.getpriority(os.PRIO_PROCESS, 0)
            target = nice.value if nice.kind == "absolute" else max(
                nice.floor, min(nice.ceiling, current + nice.value)
            )
            if current != target:
                os.setpriority(os.PRIO_PROCESS, 0, target)
        except OSError as exc:
            errors.append(f"could not apply shared launch nice: {exc}")
    return errors


def _set_launch_affinity(target):
    """Require an exact mask. Linux can silently narrow it to a cgroup's allowed CPUs."""
    original = os.sched_getaffinity(0)
    if target == original:
        return
    os.sched_setaffinity(0, target)
    try:
        if os.sched_getaffinity(0) == target:
            return
    except OSError:
        pass
    try:
        os.sched_setaffinity(0, original)
        if os.sched_getaffinity(0) != original:
            raise OSError("inherited affinity changed during restoration")
    except OSError as exc:
        raise OSError("requested mask could not be verified and restoring inherited affinity failed") from exc
    raise OSError("requested mask could not be verified; restored inherited affinity")


def review_game_overrides(argv, environment, profile=None, *, client=None):
    """Display private launch overrides without registering or launching a game."""
    if not sys.stdout.isatty():
        raise ValueError("Game override review requires a terminal")
    client = DaemonClient() if client is None else client
    catalog = client.get_settings(scope="account").settings
    name, scope, policy, _ = _resolve_launch(catalog, argv, environment, profile)
    overrides = LaunchOverrides.from_policy(scope, policy)
    if not overrides.wrappers and not overrides.environment:
        print("This launch has no account overrides.")
        return False
    print(json.dumps({"scope": "All launches using defaults" if scope == "defaults" else name,
                      "wrapper_argv": overrides.wrappers, "environment": dict(overrides.environment)},
                     indent=2))
    return True
