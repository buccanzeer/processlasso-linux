"""Resolve hardware support and persisted switches for optional features.

Capabilities describe local hardware and session support. Effective policy combines
those capabilities with strict Boolean switches from the main configuration.

Boundaries:
    Configuration access is read-only, and hardware checks use unprivileged local
    capability sources (PLL-FLAGS-001).
"""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import re
import json
import os

import cpu_tools
from game_focus import supported_session


@dataclass(frozen=True)
class FeatureCapabilities:
    """Immutable hardware support, independent of saved switches (PLL-FLAGS-001)."""

    nvidia_mfg: bool = False
    scheduler_hints: bool = False
    launch_autofocus: bool = False


# Accept only named GeForce RTX 20/30/40/50 families; unknown models fail closed.
_RTX_MODEL = re.compile(
    r"(?:NVIDIA )?GeForce RTX (?:2050|2060|2070|2080|3050|3060|3070|3080|3090|"
    r"4050|4060|4070|4080|4090|5050|5060|5070|5080|5090)"
    r"(?: Ti)?(?: SUPER)?(?: Laptop GPU)?", re.IGNORECASE)


def detect_capabilities(gpu_root: Path = Path("/proc/driver/nvidia/gpus"), environment=None) -> FeatureCapabilities:
    """Detect MFG, scheduler, and autofocus support from local system state.

    ``gpu_root`` selects the NVIDIA procfs records and ``environment`` supplies
    session variables; both allow isolated fixtures. MFG support requires a listed
    GeForce RTX 20/30/40/50 model, scheduler support delegates to the existing X3D
    CPU capability, and autofocus support follows the supported desktop session.
    Missing or unfamiliar hardware evidence fails closed. Detection uses no driver
    command or privileged probe; one eligible GPU supplies MFG support
    (PLL-FLAGS-001).
    """
    nvidia_mfg = False
    try:
        for information in gpu_root.glob("*/information"):
            try:
                lines = information.read_text().splitlines()
            except (OSError, UnicodeError):
                continue
            for line in lines:
                key, separator, value = line.partition(":")
                if separator and key.strip() == "Model" and _RTX_MODEL.fullmatch(value.strip()):
                    nvidia_mfg = True
    except OSError:
        pass
    try:
        scheduler_hints = cpu_tools.get_cpu_info().features.x3d_mode_control is True
    except Exception:
        scheduler_hints = False
    return FeatureCapabilities(nvidia_mfg, scheduler_hints,
                               supported_session(os.environ if environment is None else environment))


@lru_cache(maxsize=1)
def get_capabilities() -> FeatureCapabilities:
    """Return hardware support cached for this process lifetime (PLL-FLAGS-001)."""
    return detect_capabilities()


def feature_enabled(config: dict, name: str, capabilities: FeatureCapabilities | None = None) -> bool:
    """Combine known capability with strict saved policy (PLL-FLAGS-001).

    ``config`` supplies the saved settings, ``name`` selects a known capability,
    and ``capabilities`` optionally injects support for deterministic checks. A
    missing switch defaults to enabled only when its value would be the Boolean
    ``True``; integers, strings, malformed containers, unsupported capabilities,
    and unknown names return false (PLL-FLAGS-001).
    """
    if name not in FeatureCapabilities.__dataclass_fields__:
        return False
    capabilities = capabilities if capabilities is not None else get_capabilities()
    if getattr(capabilities, name) is not True or not isinstance(config, dict):
        return False
    flags = config.get("features", {})
    return isinstance(flags, dict) and flags.get(name, True) is True


def feature_enabled_from_disk(name: str, config_path: Path | None = None) -> bool:
    """Read persisted wrapper policy without migration writes (PLL-FLAGS-001).

    Missing files use default switches; unreadable, oversized, malformed, or
    non-object documents fail closed. Reads are bounded to 4 MiB.
    """
    if config_path is None:
        from config import CONFIG_FILE
        config_path = CONFIG_FILE
    try:
        with Path(config_path).open("rb") as stream:
            raw = stream.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024:
            return False
        config = json.loads(raw)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError, UnicodeError):
        return False
    return feature_enabled(config, name)
