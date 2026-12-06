"""Game launch marker and account override parsing shared by the client and settings UI."""
from __future__ import annotations

import re
import shlex

MARKER_ENV = "PROCESS_LASSO_GAME_SESSION"
ENVIRONMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def parse_environment_assignments(assignments) -> dict[str, str]:
    """Validate ``NAME=value`` entries and return launch environment overrides."""
    result = {}
    for assignment in assignments or []:
        name, separator, value = str(assignment).partition("=")
        if not separator or not ENVIRONMENT_NAME.fullmatch(name):
            raise ValueError(f"invalid environment assignment: {assignment}")
        result[name] = value
    return result


def parse_wrapper_commands(commands) -> list[str]:
    """Parse ordered wrapper command lines into an argv prefix without a shell."""
    result = []
    for command in commands or []:
        try:
            arguments = shlex.split(str(command), posix=True)
        except ValueError as exc:
            raise ValueError(f"invalid launch wrapper: {command}: {exc}") from exc
        if not arguments:
            raise ValueError("launch wrappers cannot be blank")
        result.extend(arguments)
    return result
