"""Game Mode identity, launch policy, and wrapper regression tests."""
from __future__ import annotations

import os
import json
import tempfile
import unittest
from unittest import mock

import game_identity
import game_mode
import processlasso_linux_game
import config


class GameIdentityTests(unittest.TestCase):
    def test_wrapper_command_resolves_proton_game_executable(self):
        argv = ["gamemoderun", "/steam/proton", "waitforexitandrun",
                "Z:\\Games\\SpaceGame.exe"]
        self.assertEqual(game_identity.executable_alias(argv), "spacegame.exe")

    def test_wine_command_resolves_windows_game_executable(self):
        argv = [
            "/games/runners/wine64",
            r"C:\Program Files\RSI Launcher\RSI Launcher.exe",
        ]

        self.assertEqual(
            game_identity.executable_alias(argv), "rsi launcher.exe"
        )

    def test_native_identity_is_reused_by_safe_executable_alias(self):
        config = {"games": []}
        catalog = game_identity.GameCatalog(config)
        first, warning = catalog.resolve(["/games/Foo"], {}, None)
        second, _ = catalog.resolve(["/other/foo"], {}, None)
        self.assertIsNone(warning)
        self.assertEqual(first.game_id, second.game_id)
        self.assertEqual(config["games"][0]["executable_aliases"], ["foo"])

    def test_lutris_umu_games_have_separate_reusable_profiles(self):
        cfg = {"games": [{"id": "old", "name": "umu-run",
                          "executable_aliases": ["umu-run"]}]}
        catalog = game_identity.GameCatalog(cfg)
        first, _ = catalog.resolve(["/usr/bin/umu-run", "/games/one/Game.exe"],
                                   {"GAME_NAME": "One", "GAME_DIRECTORY": "/games/one"})
        second, _ = catalog.resolve(["/usr/bin/umu-run", "/games/two/Game.exe"],
                                    {"GAME_NAME": "Two", "GAME_DIRECTORY": "/games/two"})
        cfg["games"][1]["name"] = "My custom name"
        again, _ = catalog.resolve(["umu-run", "/games/one/Game.exe"],
                                   {"GAME_NAME": "One", "GAME_DIRECTORY": "/games/one"})
        self.assertNotEqual(first.game_id, second.game_id)
        self.assertNotEqual(first.game_id, "old")
        self.assertEqual(first.game_id, again.game_id)
        self.assertEqual(again.name, "My custom name")
        self.assertEqual(first.executable_aliases, ("game.exe",))

    def test_lutris_same_title_in_different_directories_is_distinct(self):
        catalog = game_identity.GameCatalog({})
        first, _ = catalog.resolve(["umu-run"],
                                   {"GAME_NAME": "Game", "GAME_DIRECTORY": "/one"})
        second, _ = catalog.resolve(["umu-run"],
                                    {"GAME_NAME": "Game", "GAME_DIRECTORY": "/two"})
        self.assertNotEqual(first.game_id, second.game_id)
        self.assertEqual(first.executable_aliases, ())

    def test_umu_without_metadata_uses_game_executable(self):
        identity, _ = game_identity.GameCatalog({}).resolve(
            ["/usr/bin/umu-run", "/games/SpaceGame.exe"], {})
        self.assertEqual(identity.name, "spacegame")
        self.assertEqual(identity.executable_aliases, ("spacegame.exe",))

    @mock.patch("processlasso_linux_game.socket.socket")
    def test_wrapper_passes_lutris_metadata_without_unrelated_environment(self, socket):
        socket.return_value.recv.return_value = b'{"ok": true}'
        with mock.patch.dict(os.environ, {"GAME_NAME": "One", "GAME_DIRECTORY": "/one",
                                          "SECRET": "private"}, clear=True):
            processlasso_linux_game._request(["umu-run", "game.exe"])
        request = json.loads(socket.return_value.sendall.call_args.args[0])
        self.assertEqual(request["environment"],
                         {"GAME_NAME": "One", "GAME_DIRECTORY": "/one"})

    def test_ambiguous_alias_uses_defaults(self):
        config = {"games": [
            {"id": "1", "name": "One", "executable_aliases": ["game.exe"]},
            {"id": "2", "name": "Two", "executable_aliases": ["game.exe"]},
        ]}
        identity, warning = game_identity.GameCatalog(config).resolve(["game.exe"], {}, None)
        self.assertIsNone(identity)
        self.assertIn("ambiguous", warning)

    def test_profile_fields_independently_inherit_disable_and_override(self):
        cfg = {"affinity": "0-7", "nice": {"type": "absolute", "value": 5}}
        identity = game_identity.LaunchIdentity("id", "Game", (), (), "disabled",
                                                {"type": "offset", "offset": 2})
        self.assertEqual(game_identity.effective_policy(cfg, identity), {
            "affinity": None, "nice": {"type": "offset", "offset": 2},
            "wrappers": [], "environment": [], "focus_game": False,
        })

    def test_legacy_profile_inherits_launch_defaults_without_sharing_lists(self):
        cfg = {"wrappers": ["gamemoderun", "mangohud"], "environment": ["GPU=nvidia"],
               "games": [{"id": "1", "name": "Game"}]}
        identity, warning = game_identity.GameCatalog(cfg).resolve(["game"], {}, "1")
        self.assertIsNone(warning)
        policy = game_identity.effective_policy(cfg, identity)
        self.assertEqual(policy["wrappers"], cfg["wrappers"])
        self.assertEqual(policy["environment"], cfg["environment"])
        policy["wrappers"].clear()
        policy["environment"].clear()
        self.assertEqual(cfg["wrappers"], ["gamemoderun", "mangohud"])
        self.assertEqual(cfg["environment"], ["GPU=nvidia"])

    def test_autofocus_inheritance_and_explicit_overrides_are_strict_booleans(self):
        for default in (False, True, "true", "false", None):
            for override in ("inherit", True, False, "true", "false", None):
                with self.subTest(default=default, override=override):
                    cfg = {"focus_game": default, "games": [{
                        "id": "1", "name": "Game", "focus_game": override}]}
                    identity = game_identity.GameCatalog(cfg)._view(cfg["games"][0])
                    expected = override if isinstance(override, bool) else default is True
                    self.assertIs(game_identity.effective_policy(cfg, identity)["focus_game"], expected)
        legacy = game_identity.GameCatalog({})._view({"id": "1", "name": "Game"})
        self.assertEqual(legacy.focus_game, "inherit")
        self.assertIs(game_identity.effective_policy({}, legacy)["focus_game"], False)

    def test_autofocus_initialization_defaults_off_and_preserves_existing_choices(self):
        for value in (None, False, True):
            cfg = {"game_mode": {"defaults_initialized": True}}
            if value is not None:
                cfg["game_mode"]["focus_game"] = value
            initialized = config._initialize_game_mode_defaults(cfg)
            self.assertIs(initialized["game_mode"]["focus_game"], value is True)

    def test_profile_launch_overrides_resolve_independently(self):
        cfg = {"wrappers": ["gamemoderun"], "environment": ["GPU=nvidia"], "games": []}
        cases = [
            ("disabled", "inherit", [], ["GPU=nvidia"]),
            ("inherit", "disabled", ["gamemoderun"], []),
            (["mangohud", "custom --flag"], ["GPU=amd", "LABEL=two words"],
             ["mangohud", "custom --flag"], ["GPU=amd", "LABEL=two words"]),
            ([], [], [], []),
        ]
        for wrappers, environment, expected_wrappers, expected_environment in cases:
            with self.subTest(wrappers=wrappers, environment=environment):
                game = {"id": "1", "name": "Game", "wrappers": wrappers, "environment": environment}
                cfg["games"] = [game]
                identity, warning = game_identity.GameCatalog(cfg).resolve(["game"], {}, "1")
                self.assertIsNone(warning)
                policy = game_identity.effective_policy(cfg, identity)
                self.assertEqual(policy["wrappers"], expected_wrappers)
                self.assertEqual(policy["environment"], expected_environment)
                for field in ("wrappers", "environment"):
                    if isinstance(game[field], list):
                        self.assertIsNot(policy[field], game[field])
                self.assertEqual(cfg["wrappers"], ["gamemoderun"])
                self.assertEqual(cfg["environment"], ["GPU=nvidia"])


class GameModeDefaultTests(unittest.TestCase):
    @mock.patch("cpu_tools.get_cpu_info")
    def test_initial_defaults_use_preferred_cores_and_absolute_minus_one(self, cpu_info):
        cpu_info.return_value.topology.preferred = {0, 1, 4, 5}
        loaded = config._initialize_game_mode_defaults({"game_mode": {}})
        game_mode_config = loaded["game_mode"]
        self.assertEqual(game_mode_config["affinity"], "0-1,4-5")
        self.assertEqual(game_mode_config["nice"], {
            "type": "absolute", "value": -1,
        })
        self.assertEqual(game_mode_config["wrappers"], [])
        self.assertEqual(game_mode_config["environment"], [
            "__NV_PRIME_RENDER_OFFLOAD=1",
            "__GLX_VENDOR_LIBRARY_NAME=nvidia",
            "__VK_LAYER_NV_optimus=NVIDIA_only",
        ])
        self.assertTrue(game_mode_config["defaults_initialized"])

    @mock.patch("cpu_tools.get_cpu_info")
    def test_initialized_defaults_preserve_explicitly_disabled_fields(self, cpu_info):
        loaded = config._initialize_game_mode_defaults({"game_mode": {
            "defaults_initialized": True, "affinity": None, "nice": None,
            "wrappers": [], "environment": [],
        }})
        self.assertIsNone(loaded["game_mode"]["affinity"])
        self.assertIsNone(loaded["game_mode"]["nice"])
        self.assertEqual(loaded["game_mode"]["wrappers"], [])
        self.assertEqual(loaded["game_mode"]["environment"], [])
        cpu_info.assert_not_called()

    @mock.patch("cpu_tools.get_cpu_info")
    def test_existing_config_persists_new_game_mode_defaults(self, cpu_info):
        cpu_info.return_value.topology.preferred = set()
        with tempfile.TemporaryDirectory() as temp_dir:
            config_file = os.path.join(temp_dir, "config.json")
            with open(config_file, "w") as handle:
                json.dump({
                    "version": 2,
                    "game_mode": {"defaults_initialized": True},
                }, handle)
            with mock.patch.object(config, "CONFIG_DIR", config.Path(temp_dir)), \
                    mock.patch.object(config, "CONFIG_FILE", config.Path(config_file)):
                loaded = config.load()
                with open(config_file) as handle:
                    persisted = json.load(handle)

        self.assertEqual(
            persisted["game_mode"]["environment"],
            loaded["game_mode"]["environment"],
        )
        self.assertEqual(persisted["game_mode"]["wrappers"], [])
        self.assertIs(persisted["game_mode"]["focus_game"], False)
        cpu_info.assert_not_called()


class LaunchPolicyTests(unittest.TestCase):
    @mock.patch("game_mode.utils.set_nice", return_value=True)
    @mock.patch("game_mode.utils.set_affinity", return_value=True)
    @mock.patch("game_mode.utils.get_thread_nice", return_value=7)
    def test_offset_composes_with_current_nice_and_is_bounded(self, _priority, affinity, nice):
        errors = game_mode.apply_launch_policy(42, {
            "affinity": "0-3", "nice": {"type": "offset", "offset": 20,
                                          "floor": -15, "ceiling": 19},
        })
        self.assertEqual(errors, [])
        affinity.assert_called_once_with(42, "0-3")
        nice.assert_called_once_with(42, 19)


class GameSessionPreferenceTests(unittest.TestCase):
    @mock.patch.object(game_mode.GameSessionManager, "_load_state")
    @mock.patch.object(game_mode.GameSessionManager, "_persist")
    @mock.patch("game_mode.cpu_tools.set_x3d_mode", return_value=(True, "ok"))
    def test_disabling_ccd_switching_restores_mode_during_active_session(
        self, set_mode, _persist, _load_state
    ):
        manager = game_mode.GameSessionManager({"game_mode": {}})
        manager.sessions = {"session": {"token": "session"}}
        manager._saved_ccd = "frequency"
        manager._active_ccd = "cache"

        manager.set_ccd_preference(None)

        set_mode.assert_called_once_with("frequency")
        self.assertIsNone(manager._saved_ccd)
        self.assertIsNone(manager._active_ccd)
        self.assertIsNone(manager.config["game_mode"]["ccd_preference"])

    @mock.patch("processlasso_linux_game.os.execvp")
    @mock.patch("processlasso_linux_game.apply_launch_policy", return_value=[])
    @mock.patch("processlasso_linux_game._request")
    def test_wrapper_preserves_exact_argv_and_existing_environment(self, request, apply, execvp):
        policy = {"environment": [
            "__NV_PRIME_RENDER_OFFLOAD=1",
            "__GLX_VENDOR_LIBRARY_NAME=nvidia",
            "__VK_LAYER_NV_optimus=NVIDIA_only",
        ], "wrappers": ["gamemoderun", "mangohud"]}
        request.return_value = {"ok": True, "token": "abc", "policy": policy}
        with mock.patch.dict(os.environ, {"LD_PRELOAD": "libexample.so"}, clear=True):
            processlasso_linux_game.main(["--", "command", "a b", "--flag"])
            self.assertEqual(os.environ["LD_PRELOAD"], "libexample.so")
            self.assertEqual(os.environ[game_mode.MARKER_ENV], "abc")
            self.assertEqual(os.environ["__NV_PRIME_RENDER_OFFLOAD"], "1")
            self.assertEqual(os.environ["__GLX_VENDOR_LIBRARY_NAME"], "nvidia")
            self.assertEqual(os.environ["__VK_LAYER_NV_optimus"], "NVIDIA_only")
        request.assert_called_once_with(["command", "a b", "--flag"], None)
        execvp.assert_called_once_with(
            "gamemoderun",
            ["gamemoderun", "mangohud", "command", "a b", "--flag"],
        )
        apply.assert_called_once_with(os.getpid(), policy)

    def test_environment_assignment_validation(self):
        self.assertEqual(game_mode.parse_environment_assignments([
            "GPU=discrete", "VALUE=a=b", "EMPTY=",
        ]), {"GPU": "discrete", "VALUE": "a=b", "EMPTY": ""})
        with self.assertRaises(ValueError):
            game_mode.parse_environment_assignments(["NOT AN ASSIGNMENT"])

    def test_wrapper_commands_preserve_order_and_support_arguments(self):
        self.assertEqual(game_mode.parse_wrapper_commands([
            "gamemoderun", "mangohud --dlsym", "env 'MODE=fast path'",
        ]), ["gamemoderun", "mangohud", "--dlsym", "env", "MODE=fast path"])
        with self.assertRaises(ValueError):
            game_mode.parse_wrapper_commands(["mangohud '"])

    @mock.patch("processlasso_linux_game.os.execvp")
    @mock.patch("processlasso_linux_game.apply_launch_policy", return_value=[])
    @mock.patch("processlasso_linux_game._request")
    def test_invalid_wrapper_config_fails_open(self, request, _apply, execvp):
        request.return_value = {
            "ok": True, "token": "abc",
            "policy": {"wrappers": ["mangohud '"]},
        }

        processlasso_linux_game.main(["game", "--flag"])

        execvp.assert_called_once_with("game", ["game", "--flag"])


if __name__ == "__main__":
    unittest.main()
