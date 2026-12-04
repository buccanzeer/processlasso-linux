"""Focused portable migration and privacy contracts (PLL-STATUS-001)."""
from copy import deepcopy
import unittest

from settings_migration import plan_migration


def game(game_id, name="A", **fields):
    """Build one stable-ID GameCatalog fixture with optional recognized fields."""
    return {"id": game_id, "name": name, **fields}


def policy(name, policy_id="p", **fields):
    """Build one exact-name policy fixture, preserving caller field order."""
    return {"policy_id": policy_id, "process_name": name, **fields}


class MigrationTests(unittest.TestCase):
    """Exercise whole-section patches, conflict choices, and privacy projection."""

    def test_disjoint_sections_preserve_unknown_shared_fields(self):
        """Import absent keys while carrying complete committed sections forward."""
        current = {"cpu": {"extension": {"private": "existing"}}}
        result = plan_migration(current, {"cpu": {"default_affinity": None}})
        self.assertEqual(result.changes, {"cpu": {"extension": {"private": "existing"},
                                                   "default_affinity": None}})
        self.assertFalse(result.conflicts)

    def test_missing_is_distinct_from_null(self):
        """An explicit null conflicts with a different proposed policy value."""
        result = plan_migration({"cpu": {"default_affinity": None}},
                                {"cpu": {"default_affinity": "0-3"}})
        self.assertEqual(result.changes, {})
        self.assertEqual(result.conflicts[0].path, "cpu.default_affinity")
        self.assertIsNone(result.conflicts[0].shared)

    def test_select_and_skip_scalar_conflicts(self):
        """Only explicitly selected local values replace committed scalar settings."""
        result = plan_migration({"game_mode": {"focus_game": False, "affinity": "0"}},
                                {"game_mode": {"focus_game": True, "affinity": "1"}},
                                choose=lambda c: c.path.endswith("focus_game"))
        self.assertEqual(result.changes, {"game_mode": {"focus_game": True, "affinity": "0"}})
        self.assertEqual(len(result.conflicts), 2)

    def test_no_op_and_no_mutation(self):
        """Planning and mutating returned evidence leave both input snapshots intact."""
        current = {"probalance": {"exempt_patterns": ["existing"]}}
        local = {"probalance": {"exempt_patterns": ["local"]}}
        original = deepcopy((current, local))
        result = plan_migration(current, local, choose=lambda c: True)
        result.conflicts[0].shared.append("changed")
        result.changes["probalance"]["exempt_patterns"].append("changed")
        self.assertEqual((current, local), original)
        self.assertEqual(plan_migration(current, current).changes, {})

    def test_explicit_monitor_legacy_keys_only(self):
        """Normalize explicit old monitor cadence without importing absent defaults."""
        self.assertEqual(plan_migration({}, {"monitor": {}}).changes, {})
        result = plan_migration({}, {"monitor": {"process_scan_interval_ms": 12}})
        self.assertEqual(result.changes, {"monitor": {"interval_ms": 500}})
        self.assertEqual(plan_migration({}, {"monitor": {"interval_ms": None}}).changes,
                         {"monitor": {"interval_ms": 1000}})

    def test_shared_flags_and_scheduler(self):
        """Supported shared MFG flags and scheduler preferences remain migratable."""
        source = {"features": {"nvidia_mfg": False}, "game_mode": {"mfg_auto": True},
                  "scheduler": {"normal_preference": "frequency"}}
        self.assertEqual(plan_migration({}, source).changes, source)

    def test_unknown_local_and_retired_fields_omitted(self):
        """GUI, deployment state, retired rules, and extensions never enter patches."""
        source = {"version": 3, "ui": {"token": "SECRET"}, "rules": [{"token": "SECRET"}],
                  "mfg": {"token": "SECRET"}, "extension": "SECRET",
                  "features": {"unknown": {"token": "SECRET"}},
                  "game_mode": {"local_mfg_mappings": {"token": "SECRET"}}}
        self.assertEqual(plan_migration({}, source).changes, {})

    def test_launch_omitted_recursively(self):
        """Global and profile launch overrides require explicit opt-in."""
        source = {"game_mode": {"wrappers": ["SECRET"], "environment": ["KEY=SECRET"],
                  "games": [game("g", wrappers=["SECRET"], environment=["SECRET"])]}}
        result = plan_migration({}, source)
        self.assertTrue(result.omitted_launch_overrides)
        self.assertNotIn("SECRET", repr(result))
        enabled = plan_migration({}, source, include_launch_overrides=True)
        self.assertEqual(enabled.changes, source)
        self.assertFalse(enabled.omitted_launch_overrides)

    def test_shapes_prevent_nested_secret_leaks(self):
        """Known fields reject nested extensions and malformed scalar shapes."""
        source = {"game_mode": {"nice": {"type": "absolute", "value": -1,
                                          "unknown": "SECRET"},
                  "games": [game("g", affinity={"secret": "SECRET"},
                                      source_aliases=["steam:1", {"secret": "SECRET"},
                                                      "/home/private"],
                                      extension="SECRET")]},
                  "process_policies": [policy("p", nice={"secret": "SECRET"},
                                              extension="SECRET")]}
        result = plan_migration({}, source)
        self.assertNotIn("SECRET", repr(result))
        self.assertNotIn("/home/private", repr(result))
        self.assertEqual(result.changes["game_mode"]["nice"], {"type": "absolute", "value": -1})

    def test_disjoint_policy_order(self):
        """Keep committed order and append disjoint local name groups in local order."""
        current = [policy("a", "a"), policy("b", "b")]
        incoming = [policy("c", "c"), policy("d", "d")]
        result = plan_migration({"process_policies": current}, {"process_policies": incoming})
        self.assertEqual(result.changes["process_policies"], current + incoming)

    def test_policy_group_conflict_is_atomic(self):
        """All same-folded-name policies form one explicit replacement decision."""
        current = [policy("GAME", "a", nice=1), policy("game", "b", affinity="0")]
        incoming = [policy("Game", "c", nice=2), policy("game", "d", affinity="1")]
        skipped = plan_migration({"process_policies": current}, {"process_policies": incoming})
        self.assertEqual(skipped.changes, {})
        self.assertEqual(len(skipped.conflicts), 1)
        self.assertEqual(skipped.conflicts[0].path, "process_policies[game]")
        chosen = plan_migration({"process_policies": current}, {"process_policies": incoming},
                                choose=lambda c: True)
        self.assertEqual(chosen.changes["process_policies"], incoming)

    def test_policy_id_collision_across_names_conflicts(self):
        """One stable policy ID cannot silently enter two different name groups."""
        result = plan_migration({"process_policies": [policy("a")]},
                                {"process_policies": [policy("b")]})
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.changes, {})

    def test_profiles_disjoint_and_alias_collision(self):
        """Distinct profiles append; competing identities with common aliases conflict."""
        current = {"game_mode": {"games": [game("old", source_aliases=["steam:1"])]}}
        disjoint = game("other", "B", source_aliases=["steam:2"])
        self.assertEqual(plan_migration(current, {"game_mode": {"games": [disjoint]}})
                         .changes["game_mode"]["games"], current["game_mode"]["games"] + [disjoint])
        incoming = game("new", "C", source_aliases=["steam:1"])
        result = plan_migration(current, {"game_mode": {"games": [incoming]}})
        self.assertEqual(result.changes, {})
        self.assertEqual(result.conflicts[0].path, "game_mode.games[new]")

    def test_alias_bridge_groups_all_profiles(self):
        """A local alias bridge cannot silently merge two committed identities."""
        existing = [game("a", "A", source_aliases=["steam:1"]),
                    game("b", "B", executable_aliases=["b.exe"])]
        incoming = [game("c", "C", source_aliases=["steam:1"], executable_aliases=["b.exe"])]
        result = plan_migration({"game_mode": {"games": existing}},
                                {"game_mode": {"games": incoming}}, choose=lambda c: True)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].shared, existing)
        self.assertEqual(result.changes["game_mode"]["games"], incoming)

    def test_stable_id_keeps_shared_extensions_and_launch_overrides(self):
        """Explicit same-ID replacement preserves committed unknown and omitted fields."""
        existing = game("g", affinity="0", extension={"local": True},
                        wrappers=["shared-wrapper"], environment=["shared-env"])
        incoming = game("g", affinity="1", wrappers=["private-wrapper"])
        result = plan_migration({"game_mode": {"games": [existing]}},
                                {"game_mode": {"games": [incoming]}}, choose=lambda c: True)
        expected = {**existing, "affinity": "1"}
        self.assertEqual(result.changes["game_mode"]["games"], [expected])
        self.assertNotIn("private-wrapper", repr(result))

    def test_json_bool_numeric_conflict(self):
        """Python equality coercion cannot hide a committed malformed JSON type."""
        result = plan_migration({"probalance": {"enabled": 1}},
                                {"probalance": {"enabled": True}}, choose=lambda c: True)
        self.assertEqual(len(result.conflicts), 1)
        self.assertIs(result.changes["probalance"]["enabled"], True)

    def test_alias_privacy_casefold_and_global_shapes(self):
        """Alias collisions fold basenames, path aliases drop, and global overrides use lists."""
        legacy = {"game_mode": {"wrappers": "inherit", "environment": "disabled",
                  "ccd_preference": "invalid", "nice": "inherit",
                  "games": [game("b", "B", executable_aliases=["GAME.EXE", "dir/private",
                                  "C:private", "dir\\private"])]}}
        current = {"game_mode": {"games": [game("a", executable_aliases=["game.exe"])]}}
        result = plan_migration(current, legacy, include_launch_overrides=True)
        self.assertEqual(result.changes, {})
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].local[0]["executable_aliases"], ["GAME.EXE"])

    def test_nonfinite_thresholds_and_monitor(self):
        """Nonfinite JSON extensions cannot leak into portable numeric settings."""
        result = plan_migration({}, {"probalance": {"cpu_threshold_percent": float("nan"),
                                "restore_threshold_percent": float("inf")},
                                "monitor": {"interval_ms": float("inf")}})
        self.assertEqual(result.changes, {"monitor": {"interval_ms": 1000}})

    def test_committed_invalid_nice_can_be_replaced_on_explicit_choice(self):
        """Keep unsupported committed nice data unless its conflict is selected."""
        current = {"game_mode": {"games": [{"id": "same", "name": "Game", "nice": {"type": "wrong"}}]}}
        legacy = {"game_mode": {"games": [{"id": "same", "name": "Game", "nice": 3}]}}
        pending = plan_migration(current, legacy)
        self.assertEqual(len(pending.conflicts), 1)
        self.assertEqual(pending.changes, {})
        chosen = plan_migration(current, legacy, choose=lambda conflict: True)
        self.assertEqual(chosen.changes["game_mode"]["games"][0]["nice"], 3)

    def test_competing_local_only_identities_require_choice(self):
        """Overlapping local identities require consent before their first shared import."""
        source = {"game_mode": {"games": [game("a", source_aliases=["steam:1"]),
                                                game("b", source_aliases=["steam:1"])]}}
        self.assertEqual(plan_migration({}, source).changes, {})
        self.assertEqual(plan_migration({}, source, choose=lambda c: True).changes, source)

    def test_duplicate_local_ids_require_correction(self):
        """Reject repeated local policy or game IDs before planning replacements."""
        for records in ([policy("a"), policy("b")], [policy("a"), policy("a")]):
            with self.assertRaisesRegex(ValueError, "process_policies: duplicate policy_id 'p'"):
                plan_migration({}, {"process_policies": records}, choose=lambda c: True)
        with self.assertRaisesRegex(ValueError, "game_mode.games: duplicate id 'g'"):
            plan_migration({"game_mode": {"games": [game("g")]}},
                           {"game_mode": {"games": [game("g"), game("g", "B")]}},
                           choose=lambda c: True)

    def test_invalid_explicit_nice_type_requires_correction(self):
        """Reject unsupported legacy nice modes so they cannot become defaults."""
        with self.assertRaisesRegex(ValueError, "nice.type must be absolute or offset"):
            plan_migration({}, {"game_mode": {"nice": {"type": "unknown", "value": 1}}})

    def test_blank_aliases_do_not_join_profiles(self):
        """Whitespace aliases provide no evidence that two profiles overlap."""
        current = {"game_mode": {"games": [game("a", "A", source_aliases=["", " "])]}}
        incoming = game("b", "B", source_aliases=["", " "])
        result = plan_migration(current, {"game_mode": {"games": [incoming]}})
        self.assertFalse(result.conflicts)
        self.assertEqual(len(result.changes["game_mode"]["games"]), 2)

    def test_malformed_optional_containers(self):
        """Malformed legacy collections contribute no records or private payloads."""
        self.assertEqual(plan_migration({}, {"game_mode": {"games": None}}).changes, {})
        self.assertEqual(plan_migration({}, {"process_policies": [None, {}]}).changes, {})


if __name__ == "__main__":
    unittest.main()
