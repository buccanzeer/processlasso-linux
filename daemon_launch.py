"""Resolve daemon-managed launch settings and account-local executable approvals."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import stat
import sys

from config import CONFIG_DIR
from daemon_client import DaemonClient, LaunchPlacement, SettingsRejected
from game_identity import GameCatalog, effective_policy
from game_mode import MARKER_ENV, parse_environment_assignments, parse_wrapper_commands


SYSTEM_DAEMON_MODE = Path("/etc/processlasso-linux/daemon-mode")
APPROVAL_DIRECTORY = CONFIG_DIR / "shared-launch-approvals"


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
    """The exact wrapper argv and environment values a user can approve."""

    scope: str
    wrappers: tuple[str, ...]
    environment: tuple[tuple[str, str], ...]

    @classmethod
    def from_policy(cls, scope, policy):
        wrappers = tuple(parse_wrapper_commands(policy.get("wrappers")))
        environment = parse_environment_assignments(policy.get("environment"))
        if MARKER_ENV in environment or any("\0" in value for value in (*wrappers, *environment.values())):
            raise ValueError("Invalid shared launch override")
        return cls(scope, wrappers, tuple(sorted(environment.items())))

    def fingerprint(self):
        """Return a stable digest of executable effects and their approved scope."""
        data = json.dumps([1, self.scope, self.wrappers, self.environment], separators=(",", ":"))
        return hashlib.sha256(data.encode("utf-8")).hexdigest().encode("ascii")


class LaunchApprovals:
    """Save one private approval digest per scope, without storing argv or secrets."""

    def __init__(self, directory=APPROVAL_DIRECTORY):
        self._directory = directory

    def _open_directory(self):
        fd = os.open(self._directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        entry = os.fstat(fd)
        if entry.st_uid != os.geteuid() or entry.st_mode & 0o077:
            os.close(fd)
            raise PermissionError("Shared launch approval directory must be private")
        return fd

    @staticmethod
    def _filename(overrides):
        return hashlib.sha256(overrides.scope.encode("utf-8")).hexdigest()

    def permits(self, overrides):
        if not overrides.wrappers and not overrides.environment:
            return True
        try:
            directory = self._open_directory()
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                fd = os.open(self._filename(overrides), flags, dir_fd=directory)
                with os.fdopen(fd, "rb") as stream:
                    entry = os.fstat(stream.fileno())
                    return (stat.S_ISREG(entry.st_mode) and entry.st_uid == os.geteuid()
                            and entry.st_mode & 0o077 == 0
                            and stream.read(65) == overrides.fingerprint())
            finally:
                os.close(directory)
        except OSError:
            return False

    def approve(self, overrides):
        """Persist the exact values after a separate explicit user confirmation."""
        self._directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        directory = self._open_directory()
        temporary = f".{secrets.token_hex(16)}.tmp"
        owned = False
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            owned = True
            with os.fdopen(fd, "wb") as stream:
                stream.write(overrides.fingerprint())
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self._filename(overrides), src_dir_fd=directory, dst_dir_fd=directory)
            owned = False
            os.fsync(directory)
        finally:
            if owned:
                os.unlink(temporary, dir_fd=directory)
            os.close(directory)


@dataclass(frozen=True)
class SharedLaunch:
    """A daemon registration paired with local, approved launch preparation."""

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


def prepare_shared_launch(argv, environment, profile=None, *, client=None, approvals=None):
    """Read a committed snapshot, keep launch arguments local, and register the caller."""
    client = DaemonClient() if client is None else client
    approvals = LaunchApprovals() if approvals is None else approvals
    for attempt in range(2):
        snapshot = client.get_settings()
        catalog = snapshot.settings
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
        if not approvals.permits(overrides):
            overrides = None
            warning = "Shared launch overrides require local approval; launching without them"
    except ValueError:
        overrides = None
        warning = "Invalid shared launch overrides; launching without them"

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


def review_shared_overrides(argv, environment, profile=None, *, client=None, approvals=None):
    """Review one exact shared override in a terminal without registering or launching a game."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Shared launch approval requires an interactive terminal")
    client = DaemonClient() if client is None else client
    approvals = LaunchApprovals() if approvals is None else approvals
    catalog = client.get_settings().settings
    name, scope, policy, _ = _resolve_launch(catalog, argv, environment, profile)
    overrides = LaunchOverrides.from_policy(scope, policy)
    if not overrides.wrappers and not overrides.environment:
        print("This launch has no shared executable overrides.")
        return False
    print(json.dumps({"scope": "All launches using defaults" if scope == "defaults" else name,
                      "wrapper_argv": overrides.wrappers, "environment": dict(overrides.environment)},
                     indent=2))
    if input("Type approve to allow these exact values for this account: ").strip() != "approve":
        return False
    approvals.approve(overrides)
    print("Shared launch overrides approved for this account.")
    return True
