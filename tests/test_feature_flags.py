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

    def test_disk_policy_is_read_only_and_fail_closed(self):
        """A missing file uses enabled defaults without writes; malformed and oversized files fail closed."""
        with tempfile.TemporaryDirectory() as directory, patch("feature_flags.get_capabilities", return_value=flags.FeatureCapabilities(True, True, True)):
            path = Path(directory) / "config.json"
            self.assertTrue(flags.feature_enabled_from_disk("launch_autofocus", path))
            self.assertFalse(path.exists())
            for raw in ('{bad', '[]', '{"features":null}', '{"features":{"launch_autofocus":false}}', ' ' * (4 * 1024 * 1024 + 1)):
                path.write_text(raw)
                self.assertFalse(flags.feature_enabled_from_disk("launch_autofocus", path))
                self.assertEqual(path.read_text(), raw)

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
        with patch.object(processlasso_linux_game, "_request", return_value={"ok": False}), patch.object(processlasso_linux_game, "feature_enabled_from_disk", return_value=False), patch.object(processlasso_linux_game, "start_focus_helper") as helper, patch("mfg_game.prepare_launch", return_value=None), patch.object(processlasso_linux_game.os, "execvp") as execute:
            processlasso_linux_game.main(["--focus-game", "game"])
            helper.assert_not_called()
            execute.assert_called_once_with("game", ["game"])


class SchedulerOwnershipTests(unittest.TestCase):
    """Flag transitions preserve original scheduler ownership and retry failed recovery."""

    def setUp(self):
        """Create an isolated active session with mocked support and scheduler IO."""
        for target in ("_load_state", "_persist"):
            mocked = patch.object(game_mode.GameSessionManager, target)
            mocked.start()
            self.addCleanup(mocked.stop)
        capability = patch("feature_flags.get_capabilities", return_value=flags.FeatureCapabilities(scheduler_hints=True))
        capability.start()
        self.addCleanup(capability.stop)
        self.manager = game_mode.GameSessionManager({"features": {"scheduler_hints": False}, "game_mode": {"ccd_preference": "cache"}})
        self.manager.sessions = {"token": {"token": "token"}}

    def test_off_blocks_preference_writes_and_enabling_owns_original(self):
        """Saved preferences remain editable while off and apply after reenabling."""
        with patch("game_mode.cpu_tools.get_x3d_mode", return_value="frequency"), patch("game_mode.cpu_tools.set_x3d_mode", return_value=(True, "ok")) as setter:
            self.manager.set_ccd_preference("cache")
            setter.assert_not_called()
            self.manager.config["features"]["scheduler_hints"] = True
            self.manager.reconcile_feature_flags()
            self.assertEqual(self.manager._saved_ccd, "frequency")
            self.manager.set_ccd_preference("frequency")
            self.assertEqual(self.manager._saved_ccd, "frequency")
            self.manager.config["features"]["scheduler_hints"] = False
            self.manager.reconcile_feature_flags()
            self.assertIsNone(self.manager._saved_ccd)
            self.assertIsNone(self.manager._active_ccd)
            self.assertEqual(setter.call_args.args, ("frequency",))

    def test_failed_restore_retries_without_reactivation(self):
        """A failed restore retains its original target until the next reconciliation."""
        self.manager._saved_ccd, self.manager._active_ccd = "frequency", "cache"
        with patch("game_mode.cpu_tools.set_x3d_mode", side_effect=[(False, "failed"), (True, "ok")]) as setter:
            self.manager.reconcile_feature_flags()
            self.assertEqual(self.manager._saved_ccd, "frequency")
            self.assertIsNone(self.manager._active_ccd)
            self.manager.reconcile_feature_flags()
            self.assertIsNone(self.manager._saved_ccd)
            self.assertEqual(setter.call_args_list[0].args, ("frequency",))
            self.assertEqual(setter.call_args_list[1].args, ("frequency",))

    def test_refresh_suppresses_fresh_writes_when_unsupported(self):
        """Loaded sessions stay trackable while unsupported hardware blocks new scheduler writes."""
        self.manager.config["features"]["scheduler_hints"] = True
        self.manager.sessions = {"token": {"token": "token", "root_pid": 123,
                                          "root_start_time": 1, "game_name": "Game"}}
        with patch("feature_flags.get_capabilities", return_value=flags.FeatureCapabilities()), patch("game_mode._pid_matches", return_value=True), patch("game_mode._process_marker", return_value="token"), patch("game_mode.cpu_tools.get_x3d_mode") as getter, patch("game_mode.cpu_tools.set_x3d_mode") as setter:
            memberships = self.manager.refresh([{"pid": 123, "create_time": 1}])
            self.assertIn((123, 1), memberships)
            getter.assert_not_called()
            setter.assert_not_called()

    def test_loaded_disabled_session_only_restores_owned_target(self):
        """Recovery suppresses activation when the saved feature switch is off."""
        session = {"token": "token", "root_pid": 123, "root_start_time": 1}
        with tempfile.TemporaryDirectory() as directory, patch("game_mode.runtime_dir", return_value=Path(directory)), patch("game_mode._pid_matches", return_value=True), patch("game_mode._process_marker", return_value=None), patch("game_mode.cpu_tools.set_x3d_mode", return_value=(True, "ok")) as setter:
            (Path(directory) / game_mode.STATE_NAME).write_text(json.dumps({"saved_ccd": "frequency", "sessions": [session]}))
            # The class patch used by setUp is bypassed for this recovery fixture.
            type(self).load_state(self.manager)
            setter.assert_called_once_with("frequency")
            self.assertIsNone(self.manager._active_ccd)

    load_state = game_mode.GameSessionManager._load_state
