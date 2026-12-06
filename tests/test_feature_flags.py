"""Isolated hardware, policy, and runtime ownership checks (PLL-FLAGS-001)."""
import itertools
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, Mock

import feature_flags as flags
import game_mode
import mfg_game
import processlasso_linux_game


class FeatureFlagTests(unittest.TestCase):
    """Capability fixtures and strict saved switches require no host hardware."""

    def test_support_and_switch_matrix(self):
        """A strict true or missing switch works only with support; malformed values fail closed."""
        for name in ("nvidia_mfg", "scheduler_hints", "launch_autofocus"):
            for supported, value in itertools.product((False, True), (True, False, None, 1, "true")):
                with self.subTest(name=name, supported=supported, value=value):
                    caps = flags.FeatureCapabilities(**{name: supported})
                    self.assertIs(flags.feature_enabled({"features": {name: value}}, name, caps),
                                  supported and value is True)
            self.assertTrue(flags.feature_enabled({}, name, flags.FeatureCapabilities(**{name: True})))
            for malformed in (None, [], True, "true"):
                self.assertFalse(flags.feature_enabled({"features": malformed}, name,
                                                       flags.FeatureCapabilities(True, True, True)))
        self.assertFalse(flags.feature_enabled({}, "unknown", flags.FeatureCapabilities(True, True, True)))

    def test_proc_gpu_and_session_fixtures(self):
        """Named GeForce RTX 20/30/40/50 models qualify; GTX, workstation, and unknown names fail closed."""
        models = (("NVIDIA GeForce RTX 2080 Ti", True), ("NVIDIA GeForce RTX 3060", True),
                  ("NVIDIA GeForce RTX 4080 SUPER", True), ("NVIDIA GeForce RTX 5090", True),
                  ("NVIDIA GeForce GTX 1660", False), ("NVIDIA RTX A6000", False),
                  ("NVIDIA GeForce RTX 6090", False), ("unknown", False))
        with tempfile.TemporaryDirectory() as directory, patch("feature_flags.cpu_tools.get_cpu_info") as info:
            info.return_value.features.x3d_mode_control = True
            root = Path(directory)
            gpu = root / "0000:01:00.0"
            gpu.mkdir()
            for model, expected in models:
                with self.subTest(model=model):
                    (gpu / "information").write_text("Model: " + model + "\n")
                    caps = flags.detect_capabilities(root, {"XDG_SESSION_TYPE": "wayland", "XDG_CURRENT_DESKTOP": "KDE"})
                    self.assertIs(caps.nvidia_mfg, expected)
                    self.assertTrue(caps.scheduler_hints)
                    self.assertTrue(caps.launch_autofocus)
            (gpu / "information").unlink()
            info.side_effect = OSError("unavailable")
            self.assertEqual(flags.detect_capabilities(root, {}), flags.FeatureCapabilities())

    def test_mfg_gate_precedes_preparation(self):
        """CLI activation cannot bypass unsupported or disabled hardware policy."""
        for supported, enabled in ((False, True), (True, False)):
            with tempfile.TemporaryDirectory() as directory, patch("feature_flags.get_capabilities", return_value=flags.FeatureCapabilities(supported)), patch("mfg_game.prepare_automatic") as automatic, patch("mfg_game.discover_executables") as discover:
                path = Path(directory) / "catalog.json"
                path.write_text(json.dumps({"features": {"nvidia_mfg": enabled}, "game_mode": {"mfg_auto": True}}))
                kwargs = {"catalog_path": path, "config_path": Path(directory) / "mfg.json"}
                self.assertIsNone(mfg_game.prepare_launch(None, [], {}, **kwargs))
                with self.assertRaisesRegex(ValueError, "disabled or unsupported"):
                    mfg_game.prepare_launch(None, [], {}, enabled=True, **kwargs)
                automatic.assert_not_called()
                discover.assert_not_called()

    def test_explicit_focus_skips_when_feature_unavailable(self):
        """Optional autofocus suppression preserves the requested game launch."""
        with patch.object(processlasso_linux_game, "_request_shared", return_value=None), patch.object(processlasso_linux_game, "start_focus_helper") as helper, patch("mfg_game.prepare_launch") as mfg, patch.object(processlasso_linux_game.os, "execvp") as execute:
            processlasso_linux_game.main(["--focus-game", "game"])
            helper.assert_not_called()
            mfg.assert_not_called()
            execute.assert_called_once_with("game", ["game"])
