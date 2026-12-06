"""Legacy configuration location and monitor cadence normalization for settings import."""
from pathlib import Path

CONFIG_DIR = Path.home() / ".config" / "processlasso-linux"
CONFIG_FILE = CONFIG_DIR / "config.json"
MONITOR_INTERVAL_DEFAULT_MS = 1000
MONITOR_INTERVAL_MIN_MS = 500
MONITOR_INTERVAL_MAX_MS = 10000
LEGACY_MONITOR_INTERVAL_KEYS = (
    "process_scan_interval_ms",
    "display_refresh_interval_ms",
    "rule_enforce_interval_ms",
)


def monitor_interval_ms(config: dict) -> int:
    """Return the unified monitor cadence, accepting pre-migration configs."""
    monitor = config.get("monitor", {})
    if "interval_ms" in monitor:
        value = monitor["interval_ms"]
    else:
        value = next(
            (monitor[key] for key in LEGACY_MONITOR_INTERVAL_KEYS
             if key in monitor),
            MONITOR_INTERVAL_DEFAULT_MS,
        )
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = MONITOR_INTERVAL_DEFAULT_MS
    return max(MONITOR_INTERVAL_MIN_MS, min(MONITOR_INTERVAL_MAX_MS, value))
