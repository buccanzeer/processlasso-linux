"""Configuration defaults and migration tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config


class MonitorConfigTests(unittest.TestCase):
    def test_feature_migration_and_reload_preserve_disabled_preferences(self):
        """Persist missing switches while retaining feature preferences (PLL-FLAGS-001)."""
        original = {
            "features": {"nvidia_mfg": False},
            "game_mode": {"defaults_initialized": True, "ccd_preference": "frequency",
                          "mfg_auto": True, "focus_game": True,
                          "games": [{"id": "game", "name": "Game", "focus_game": True}]},
            "cpu": {"default_affinity": "8-15"},
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(original))
            with mock.patch.object(config, "CONFIG_DIR", Path(directory)), mock.patch.object(config, "CONFIG_FILE", path):
                loaded = config.load()
                self.assertEqual(loaded["features"], {"nvidia_mfg": False, "scheduler_hints": True, "launch_autofocus": True})
                self.assertEqual(json.loads(path.read_text())["features"], loaded["features"])
                loaded["features"] = {name: False for name in loaded["features"]}
                config.save(loaded)
                reloaded = config.load()
                self.assertEqual(reloaded["features"], loaded["features"])
                for key, value in original["game_mode"].items():
                    self.assertEqual(reloaded["game_mode"][key], value)
                self.assertEqual(reloaded["cpu"], original["cpu"])

    @mock.patch("cpu_tools.get_cpu_info")
    def test_load_retires_legacy_rules_without_migrating_them(self, cpu_info):
        cpu_info.return_value.topology.preferred = set()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(json.dumps({
                "version": 2,
                "rules": [{"pattern": "game", "match_type": "contains"}],
                "game_mode": {
                    "defaults_initialized": True,
                    "wrappers": [],
                    "environment": [],
                },
            }))
            with mock.patch.object(config, "CONFIG_DIR", Path(temp_dir)), \
                    mock.patch.object(config, "CONFIG_FILE", config_file):
                loaded = config.load()
                persisted = json.loads(config_file.read_text())

        self.assertEqual(loaded["version"], 3)
        self.assertEqual(loaded["process_policies"], [])
        self.assertNotIn("rules", loaded)
        self.assertNotIn("rules", persisted)

    @mock.patch("cpu_tools.get_cpu_info")
    def test_load_migrates_legacy_intervals_to_process_scan_value(self, cpu_info):
        cpu_info.return_value.topology.preferred = set()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(json.dumps({
                "version": 2,
                "monitor": {
                    "rule_enforce_interval_ms": 300,
                    "process_scan_interval_ms": 800,
                    "display_refresh_interval_ms": 1700,
                },
                "game_mode": {
                    "defaults_initialized": True,
                    "wrappers": [],
                    "environment": [],
                },
            }))
            with mock.patch.object(config, "CONFIG_DIR", Path(temp_dir)), \
                    mock.patch.object(config, "CONFIG_FILE", config_file):
                loaded = config.load()
                persisted = json.loads(config_file.read_text())

        self.assertEqual(loaded["monitor"], {"interval_ms": 800})
        self.assertEqual(persisted["monitor"], {"interval_ms": 800})
        cpu_info.assert_not_called()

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
