"""Legacy monitor normalization used when importing settings."""
import unittest

import config


class MonitorConfigTests(unittest.TestCase):
    def test_unified_interval_takes_precedence_over_legacy_values(self):
        configured = {"monitor": {
            "interval_ms": 600,
            "process_scan_interval_ms": 900,
        }}

        self.assertEqual(config.monitor_interval_ms(configured), 600)

    def test_monitor_interval_is_safely_bounded(self):
        self.assertEqual(
            config.monitor_interval_ms({"monitor": {"interval_ms": 1}}),
            config.MONITOR_INTERVAL_MIN_MS,
        )
        self.assertEqual(
            config.monitor_interval_ms({"monitor": {"interval_ms": "invalid"}}),
            config.MONITOR_INTERVAL_DEFAULT_MS,
        )


if __name__ == "__main__":
    unittest.main()
