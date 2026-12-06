from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from daemon_client import GameRegistration, LaunchNice, LaunchPlacement, SettingsRejected, SettingsSnapshot
from daemon_launch import (
    LaunchApprovals, LaunchOverrides, apply_shared_placement, prepare_shared_launch, review_shared_overrides,
)
from game_mode import MARKER_ENV
import processlasso_linux_game as launcher


class SharedLaunchTests(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.approvals = LaunchApprovals(directory / "approvals")
        self.catalog = {"game_mode": {"wrappers": ["env --ignore-environment"],
                                     "environment": ["EXAMPLE=first"]}}
        self.client = Mock()
        self.client.get_settings.return_value = SettingsSnapshot(7, self.catalog)
        self.client.register_game.return_value = GameRegistration("public", "private")

    def prepare(self):
        return prepare_shared_launch(["/private/path/ExampleGame"], {"PRIVATE": "secret"},
                                     client=self.client, approvals=self.approvals)

    def test_overrides_require_local_exact_approval_and_registration_keeps_command_private(self):
        unapproved = self.prepare()
        self.assertIsNone(unapproved.overrides)
        self.assertEqual(unapproved.token, "private")
        self.client.register_game.assert_called_once_with("examplegame", settings_revision=7, profile_id=None)
        approved = LaunchOverrides.from_policy("defaults", self.catalog["game_mode"])
        self.approvals.approve(approved)
        self.assertEqual(self.prepare().overrides, approved)
        self.catalog["game_mode"]["environment"] = ["EXAMPLE=second"]
        self.assertIsNone(self.prepare().overrides)
        self.assertNotIn("games", self.catalog["game_mode"])

    def test_revision_conflict_recomputes_profile_and_local_approval(self):
        old = self.catalog["game_mode"]
        old["games"] = [{"id": "old", "name": "Example", "executable_aliases": ["examplegame"]}]
        self.approvals.approve(LaunchOverrides.from_policy("defaults", old))
        latest = {"game_mode": {"games": [{
            "id": "new", "name": "Example", "executable_aliases": ["examplegame"],
            "environment": ["EXAMPLE=second"], "focus_game": True,
        }]}}
        self.client.get_settings.side_effect = [SettingsSnapshot(7, self.catalog), SettingsSnapshot(8, latest)]
        placement = LaunchPlacement(frozenset({4}), LaunchNice("absolute", 12))
        self.client.register_game.side_effect = [
            SettingsRejected("launch_settings_changed", "changed"),
            GameRegistration("id", "marker", placement),
        ]
        prepared = self.prepare()
        calls = self.client.register_game.call_args_list
        self.assertEqual([call.kwargs for call in calls], [
            {"settings_revision": 7, "profile_id": "old"},
            {"settings_revision": 8, "profile_id": "new"},
        ])
        self.assertEqual(prepared.catalog, latest)
        self.assertEqual(prepared.placement, placement)
        self.assertTrue(prepared.focus_game)
        self.assertIsNone(prepared.overrides)

    def test_revision_conflict_retry_is_bounded(self):
        self.client.register_game.side_effect = SettingsRejected("launch_settings_changed", "changed")
        with self.assertRaises(SettingsRejected):
            self.prepare()
        self.assertEqual(self.client.get_settings.call_count, 2)
        self.assertEqual(self.client.register_game.call_count, 2)

    def test_shared_placement_widens_exactly_and_clamps_nice_offset(self):
        placement = LaunchPlacement(frozenset({2, 4}), LaunchNice("offset", 12, -15, 15))
        with (
            patch("daemon_launch.os.sched_getaffinity", side_effect=[{2}, {2, 4}]) as read_mask,
            patch("daemon_launch.os.sched_setaffinity") as write_mask,
            patch("daemon_launch.os.getpriority", return_value=10),
            patch("daemon_launch.os.setpriority") as write_nice,
        ):
            self.assertEqual(apply_shared_placement(placement), [])
        self.assertEqual([call.args for call in read_mask.call_args_list], [(0,), (0,)])
        write_mask.assert_called_once_with(0, {2, 4})
        write_nice.assert_called_once_with(os.PRIO_PROCESS, 0, 15)

    def test_shared_placement_rolls_back_kernel_intersection_and_reports_permission_error(self):
        placement = LaunchPlacement(frozenset({2, 4}), LaunchNice("absolute", -5))
        with (
            patch("daemon_launch.os.sched_getaffinity", side_effect=[{2, 3}, {2}, {2, 3}]),
            patch("daemon_launch.os.sched_setaffinity") as write_mask,
            patch("daemon_launch.os.getpriority", return_value=10),
            patch("daemon_launch.os.setpriority", side_effect=PermissionError("denied")),
        ):
            errors = apply_shared_placement(placement)
        self.assertEqual([call.args for call in write_mask.call_args_list], [(0, {2, 4}), (0, {2, 3})])
        self.assertIn("restored inherited affinity", errors[0])
        self.assertIn("could not apply shared launch nice", errors[1])

    def test_review_displays_and_saves_without_registering_or_launching(self):
        shown = StringIO()
        with (patch("sys.stdin.isatty", return_value=True), redirect_stdout(shown),
              patch.object(shown, "isatty", return_value=True), patch("builtins.input", return_value="approve")):
            self.assertTrue(review_shared_overrides(["game"], {}, client=self.client, approvals=self.approvals))
        self.client.register_game.assert_not_called()
        self.assertIn('"EXAMPLE": "first"', shown.getvalue())
        self.assertIsNotNone(self.prepare().overrides)

    def test_review_requires_a_terminal_and_marker_cannot_be_overridden(self):
        with patch("sys.stdin.isatty", return_value=False), self.assertRaises(ValueError):
            review_shared_overrides(["game"], {}, client=self.client, approvals=self.approvals)
        self.client.get_settings.assert_not_called()
        with self.assertRaises(ValueError):
            LaunchOverrides.from_policy("defaults", {"environment": [f"{MARKER_ENV}=replacement"]})

    def test_approval_files_are_private_and_scope_specific(self):
        override = LaunchOverrides.from_policy("defaults", self.catalog["game_mode"])
        self.approvals.approve(override)
        scope = LaunchOverrides.from_policy("profile:a", self.catalog["game_mode"])
        self.assertFalse(self.approvals.permits(scope))
        approval_file = next(self.approvals._directory.iterdir())
        self.assertEqual(approval_file.stat().st_mode & 0o777, 0o600)
        approval_file.chmod(0o644)
        self.assertFalse(self.approvals.permits(override))

    def test_daemon_outage_uses_plain_game_and_never_starts_legacy_backend(self):
        with (patch.dict(os.environ, {MARKER_ENV: "stale", "INHERITED": "present"}, clear=True),
              patch.object(launcher, "prepare_shared_launch", side_effect=ConnectionError),
              patch.object(launcher, "daemon_mode_configured", return_value=True),
              patch.object(launcher, "_request") as legacy,
              patch.object(launcher, "apply_launch_policy") as local_policy,
              patch.object(launcher, "apply_shared_placement", return_value=[]) as placement,
              patch("mfg_game.prepare_launch") as mfg,
              patch.object(launcher.os, "execvp") as execute, redirect_stderr(StringIO())):
            launcher.main(["--mfg", "game", "arg"])
            self.assertNotIn(MARKER_ENV, os.environ)
            self.assertEqual(os.environ["INHERITED"], "present")
        legacy.assert_not_called()
        local_policy.assert_not_called()
        placement.assert_not_called()
        mfg.assert_not_called()
        execute.assert_called_once_with("game", ["game", "arg"])

    def test_daemon_launch_applies_only_approved_local_overrides(self):
        approved = LaunchOverrides.from_policy("defaults", self.catalog["game_mode"])
        self.approvals.approve(approved)
        shared = self.prepare()
        with (patch.dict(os.environ, {}, clear=True),
              patch.object(launcher, "prepare_shared_launch", return_value=shared),
              patch.object(launcher, "_request") as legacy,
              patch.object(launcher, "apply_launch_policy") as local_policy,
              patch.object(launcher, "apply_shared_placement", return_value=[]) as placement,
              patch("mfg_game.prepare_launch", return_value=None) as mfg,
              patch.object(launcher.os, "execvp") as execute):
            launcher.main(["--daemon", "game"])
            self.assertEqual(os.environ[MARKER_ENV], "private")
            self.assertEqual(os.environ["EXAMPLE"], "first")
            self.assertEqual(mfg.call_args.kwargs["catalog_override"], self.catalog)
            self.assertEqual(mfg.call_args.args[1], ["game"])
        legacy.assert_not_called()
        local_policy.assert_not_called()
        placement.assert_called_once_with(shared.placement)
        execute.assert_called_once_with("env", ["env", "--ignore-environment", "game"])
