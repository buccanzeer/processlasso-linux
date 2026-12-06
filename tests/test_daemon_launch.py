from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import os
import unittest
from unittest.mock import Mock, patch

from daemon_client import GameRegistration, LaunchNice, LaunchPlacement, SettingsRejected, SettingsSnapshot
from daemon_launch import (
    LaunchOverrides, apply_shared_placement, prepare_shared_launch, review_game_overrides,
)
from launch_options import MARKER_ENV
import processlasso_linux_game as launcher


class SharedLaunchTests(unittest.TestCase):
    def setUp(self):
        self.catalog = {"game_mode": {"wrappers": ["env --ignore-environment"],
                                     "environment": ["EXAMPLE=first"]}}
        self.client = Mock()
        self.features = {"launch_autofocus": True}
        self.client.get_settings.side_effect = lambda **kwargs: (
            SettingsSnapshot(7, self.catalog) if kwargs.get("scope") == "account" else
            SettingsSnapshot(3, {"features": self.features, "game_mode": {"environment": ["EXAMPLE=wrong"]}})
        )
        self.client.register_game.return_value = GameRegistration("public", "private")

    def prepare(self):
        return prepare_shared_launch(["/private/path/ExampleGame"], {"PRIVATE": "secret"},
                                     client=self.client)

    def test_private_overrides_never_use_the_shared_game_catalog(self):
        first = self.prepare()
        self.assertEqual(dict(first.overrides.environment), {"EXAMPLE": "first"})
        self.assertEqual(first.token, "private")
        self.client.register_game.assert_called_once_with("examplegame", settings_revision=7, profile_id=None)
        self.catalog["game_mode"]["environment"] = ["EXAMPLE=second"]
        self.assertEqual(dict(self.prepare().overrides.environment), {"EXAMPLE": "second"})
        self.assertNotIn("games", self.catalog["game_mode"])

    def test_revision_conflict_recomputes_the_account_profile(self):
        old = self.catalog["game_mode"]
        old["games"] = [{"id": "old", "name": "Example", "executable_aliases": ["examplegame"]}]
        latest = {"game_mode": {"games": [{
            "id": "new", "name": "Example", "executable_aliases": ["examplegame"],
            "environment": ["EXAMPLE=second"], "focus_game": True,
        }]}}
        self.client.get_settings.side_effect = [
            SettingsSnapshot(3, {"features": self.features}),
            SettingsSnapshot(7, self.catalog),
            SettingsSnapshot(8, latest),
        ]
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
        self.assertEqual(prepared.catalog, {**latest, "features": self.features})
        self.assertEqual(prepared.placement, placement)
        self.assertTrue(prepared.focus_game)
        self.assertEqual(dict(prepared.overrides.environment), {"EXAMPLE": "second"})

    def test_revision_conflict_retry_is_bounded(self):
        self.client.register_game.side_effect = SettingsRejected("launch_settings_changed", "changed")
        with self.assertRaises(SettingsRejected):
            self.prepare()
        self.assertEqual(self.client.get_settings.call_count, 3)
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

    def test_review_displays_the_account_environment_without_launching(self):
        shown = StringIO()
        with redirect_stdout(shown), patch.object(shown, "isatty", return_value=True):
            self.assertTrue(review_game_overrides(["game"], {}, client=self.client))
        self.client.get_settings.assert_called_once_with(scope="account")
        self.client.register_game.assert_not_called()
        self.assertIn('"EXAMPLE": "first"', shown.getvalue())

    def test_review_requires_a_terminal_and_marker_cannot_be_overridden(self):
        with patch("sys.stdout.isatty", return_value=False), self.assertRaises(ValueError):
            review_game_overrides(["game"], {}, client=self.client)
        self.client.get_settings.assert_not_called()
        with self.assertRaises(ValueError):
            LaunchOverrides.from_policy("defaults", {"environment": [f"{MARKER_ENV}=replacement"]})

    def test_daemon_outage_uses_plain_game_and_never_starts_legacy_backend(self):
        with (patch.dict(os.environ, {MARKER_ENV: "stale", "INHERITED": "present"}, clear=True),
              patch.object(launcher, "prepare_shared_launch", side_effect=ConnectionError),
              patch.object(launcher, "apply_shared_placement", return_value=[]) as placement,
              patch("mfg_game.prepare_launch") as mfg,
              patch.object(launcher.os, "execvp") as execute, redirect_stderr(StringIO())):
            launcher.main(["--mfg", "game", "arg"])
            self.assertNotIn(MARKER_ENV, os.environ)
            self.assertEqual(os.environ["INHERITED"], "present")
        placement.assert_not_called()
        mfg.assert_not_called()
        execute.assert_called_once_with("game", ["game", "arg"])

    def test_malformed_account_overrides_preserve_original_argv_and_environment(self):
        """Invalid account wrappers warn and retain plain argv after shared registration."""
        self.catalog['game_mode']['wrappers'] = ["mangohud '"]
        shared = self.prepare()
        self.assertIsNone(shared.overrides)
        self.assertIsNotNone(shared.warning)
        with (patch.dict(os.environ, {'LD_PRELOAD': 'libexample.so'}, clear=True),
              patch.object(launcher, 'prepare_shared_launch', return_value=shared),
              patch('mfg_game.prepare_launch', return_value=None),
              patch.object(launcher.os, 'execvp') as execute, redirect_stderr(StringIO())):
            launcher.main(['--daemon', '--', 'game', 'two words', '--flag'])
            self.assertEqual(os.environ['LD_PRELOAD'], 'libexample.so')
            self.assertEqual(os.environ[MARKER_ENV], 'private')
        execute.assert_called_once_with('game', ['game', 'two words', '--flag'])

    def test_daemon_launch_applies_the_account_overrides(self):
        shared = self.prepare()
        with (patch.dict(os.environ, {}, clear=True),
              patch.object(launcher, "prepare_shared_launch", return_value=shared),
              patch.object(launcher, "apply_shared_placement", return_value=[]) as placement,
              patch("mfg_game.prepare_launch", return_value=None) as mfg,
              patch.object(launcher.os, "execvp") as execute):
            launcher.main(["game"])
            self.assertEqual(os.environ[MARKER_ENV], "private")
            self.assertEqual(os.environ["EXAMPLE"], "first")
            self.assertEqual(mfg.call_args.kwargs["catalog_override"], {**self.catalog, "features": self.features})
            self.assertEqual(mfg.call_args.args[1], ["game"])
        placement.assert_called_once_with(shared.placement)
        execute.assert_called_once_with("env", ["env", "--ignore-environment", "game"])
