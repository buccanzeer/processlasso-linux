"""Nice policy values shared by the structured settings editors."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AbsoluteNicePolicy:
    """An absolute Linux nice value."""

    value: int

    def __post_init__(self) -> None:
        if type(self.value) is not int or not -20 <= self.value <= 19:
            raise ValueError("absolute nice value must be an integer from -20 to 19")


@dataclass(frozen=True)
class OffsetNicePolicy:
    """A relative nice adjustment constrained to Linux nice bounds."""

    offset: int
    floor: int = -15
    ceiling: int = 19

    def __post_init__(self) -> None:
        if type(self.offset) is not int:
            raise ValueError("nice offset must be an integer")
        if type(self.floor) is not int or type(self.ceiling) is not int:
            raise ValueError("nice bounds must be integers")
        if not -20 <= self.floor <= self.ceiling <= 19:
            raise ValueError(
                "nice bounds must satisfy -20 <= floor <= ceiling <= 19"
            )
