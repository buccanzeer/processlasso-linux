"""Exact-name rule preservation and asynchronous context actions (PLL-RULES)."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox

from daemon_client import SettingsConflict, SettingsSnapshot
from gui.process_rule_actions import (
    AFFINITY, IO, NICE, POLICY_FIELDS, ProcessRuleActions,
    matching_rows, replace_group, rule_seed,
)


class Bridge(QObject):
    """Capture isolated submissions and expose the production controller signals."""

    settings_received = pyqtSignal(object)
    status_changed = pyqtSignal(str)
    process_rules_result = pyqtSignal(object)

    def __init__(self):
        """Initialize the request recorder with an available transport."""
        super().__init__()
        self.requests = []
        self.available = True

    def submit_process_rules(self, revision, rules):
        """Record the revision/list contract and return configured acceptance."""
        self.requests.append((revision, rules))
        return self.available


class RuleRowsTests(unittest.TestCase):
    """Verify duplicate precedence, identity, metadata and input preservation."""

    def test_match_uses_exact_casefold_and_daemon_eligibility(self):
        """Trim saved names only and exclude malformed IDs without disturbing rows."""
        rows = [{"process_name": "Straße"}, {"process_name": " STRASSE ", "policy_id": "x"},
                {"process_name": "strasse", "policy_id": None},
                {"process_name": "strasse", "policy_id": " "},
                {"process_name": "strasse-extra"}, None, {"process_name": 3}]
        self.assertEqual(matching_rows(rows, "strasse"), [0, 1])
        self.assertEqual(matching_rows(rows, " strasse"), [])

    def test_upsert_preserves_order_ids_extensions_and_other_groups(self):
        """Set only the last eligible duplicate while preserving shadowed values in copied rows."""
        rows = [{"policy_id": "a", "process_name": "game", "nice": 3, "affinity": "0", "future": [1]},
                {"policy_id": None, "process_name": "GAME", "nice": 2},
                {"policy_id": "b", "process_name": "GAME", "nice": 5, "extra": 2}]
        before = copy.deepcopy(rows)
        updated = replace_group(rows, "game", NICE, {"nice": -3, "nice_mode": "absolute"})
        self.assertEqual(rows, before)
        self.assertEqual(updated[0], rows[0])
        self.assertEqual(updated[1], rows[1])
        self.assertEqual(updated[2], {"policy_id": "b", "process_name": "GAME", "nice": -3,
                                      "nice_mode": "absolute", "extra": 2})

    def test_clear_removes_all_groups_but_keeps_unknown_rows_and_metadata(self):
        """Clear duplicate known fields without deleting metadata-only or ineligible rows."""
        rows = [{"process_name": "game", "nice": 4, "nice_offset": 2, "affinity": "0", "extension": True},
                {"process_name": "Game", "ionice_class": 2, "ionice_level": 4},
                {"process_name": "other", "affinity": "1"}]
        self.assertEqual(replace_group(rows, "game", POLICY_FIELDS),
                         [{"process_name": "game", "extension": True},
                          {"process_name": "Game"}, rows[2]])
        cleared = replace_group(rows, "game", NICE, {"nice": None, "nice_mode": "offset"})
        self.assertNotIn("nice", cleared[0])
        self.assertNotIn("nice_mode", cleared[1])

    def test_seed_resolves_each_last_valid_group_and_preserves_target_metadata(self):
        """Invalid/null later values retain effective earlier groups in the modal seed."""
        rows = [{"process_name": "game", "affinity": "0-3", "nice": 5, "ionice_class": 2},
                {"process_name": "GAME", "policy_id": "last", "affinity": "bad", "nice": None,
                 "ionice_class": True, "future": 7}]
        for fields, key, value in ((AFFINITY, "affinity", "0-3"), (NICE, "nice", 5), (IO, "ionice_class", 2)):
            with self.subTest(fields=fields):
                seed = rule_seed(rows, "game", fields)
                self.assertEqual(seed[key], value)
                self.assertEqual(seed["policy_id"], "last")
                self.assertEqual(seed["future"], 7)

    def test_oversized_and_zero_padded_affinity_seed_is_bounded(self):
        """Huge malformed integers are ignored while valid zero-padded endpoints survive."""
        rows = [{"process_name": "game", "affinity": "1"},
                {"process_name": "game", "affinity": "9" * 5000}]
        self.assertEqual(rule_seed(rows, "game", AFFINITY)["affinity"], "1")
        rows[-1]["affinity"] = "0" * 5000 + "2"
        self.assertEqual(rule_seed(rows, "game", AFFINITY)["affinity"], rows[-1]["affinity"])

    def test_new_rule_has_uuid_and_exact_name_but_legacy_identity_is_untouched(self):
        """Create stable UUIDs only for appended rows, preserving existing legacy records."""
        import uuid
        result = replace_group([], "Game.EXE", AFFINITY, {"affinity": "0"})
        uuid.UUID(result[0]["policy_id"])
        self.assertEqual(result[0]["process_name"], "Game.EXE")
        self.assertNotIn("policy_id", replace_group([{"process_name": "game"}], "game", AFFINITY,
                                                  {"affinity": "0"})[0])


class ProcessRuleActionsTests(unittest.TestCase):
    """Exercise direct menu actions, stale modals, transport failure and result ordering."""

    @classmethod
    def setUpClass(cls):
        """Reuse one offscreen application without contacting a daemon."""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """Start connected with revision 3 and collect user-facing feedback."""
        self.bridge = Bridge()
        self.controller = ProcessRuleActions(self.bridge)
        self.messages = []
        self.controller.status.connect(self.messages.append)
        self.bridge.status_changed.emit("connected")
        self.bridge.settings_received.emit(SettingsSnapshot(3, {}))

    def edit(self, fields=AFFINITY, *, during=None, accepted=True, record=None):
        """Simulate one modal edit and optionally deliver a signal during its event loop."""
        with patch("gui.process_rule_actions.RecordDialog") as factory:
            dialog = factory.return_value
            dialog.result_record = record if record is not None else {"process_name": "game", "affinity": "0"}
            def execute():
                """Run the configured nested-loop update before returning the modal outcome."""
                if during:
                    during()
                return QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected
            dialog.exec.side_effect = execute
            self.controller._edit("game", fields)
            return factory

    def test_menu_labels_and_comm_fallback(self):
        """Expose the requested direct action labels and capture the comm fallback."""
        menu = QMenu()
        self.controller.add_to_menu(menu, SimpleNamespace(name="", comm="game"))
        self.assertEqual([action.text() for action in menu.actions()],
                         ["Set CPU affinity (Always)…", "Set CPU priority (Always)…",
                          "Set I/O priority (Always)…", "Clear Always settings…"])
        with patch.object(self.controller, "_edit") as edit:
            menu.actions()[0].trigger()
            edit.assert_called_once_with("game", AFFINITY)

    def test_whitespace_in_a_process_name_never_targets_its_trimmed_name(self):
        """Reject spaced live names before they can target a daemon-trimmed saved name."""
        with patch("gui.process_rule_actions.RecordDialog") as dialog:
            self.controller._edit(" game ", AFFINITY)
        dialog.assert_not_called()
        self.assertEqual(self.bridge.requests, [])
        self.assertIn("whitespace", self.messages[-1])

    def test_stale_modal_and_disconnect_never_submit(self):
        """Reject revision changes or transport loss observed during modal execution."""
        self.edit(during=lambda: self.bridge.settings_received.emit(SettingsSnapshot(4, {})))
        self.assertEqual(self.bridge.requests, [])
        self.assertIn("changed elsewhere", self.messages[-1])
        self.edit(during=lambda: self.bridge.status_changed.emit("disconnected"))
        self.assertEqual(self.bridge.requests, [])
        self.assertIn("disconnected", self.messages[-1])

    def test_submit_busy_conflict_and_latest_ordering(self):
        """Serialize saves and never replace a newer stream snapshot with an older reply."""
        self.edit()
        self.assertEqual(self.bridge.requests[0][0], 3)
        self.edit()
        self.assertEqual(len(self.bridge.requests), 1)
        self.bridge.settings_received.emit(SettingsSnapshot(7, {}))
        self.bridge.process_rules_result.emit(SettingsSnapshot(4, {}))
        self.assertEqual(self.controller._latest.revision, 7)
        self.edit()
        self.assertEqual(self.bridge.requests[-1][0], 7)
        self.bridge.process_rules_result.emit(SettingsConflict(SettingsSnapshot(8, {})))
        self.assertEqual(self.controller._latest.revision, 8)
        self.assertEqual(len(self.bridge.requests), 2)
        self.assertIn("changed elsewhere", self.messages[-1])

    def test_rejected_submit_cancel_and_error_release_busy_state(self):
        """Cancellation, busy bridge and failed saves permit a later explicit edit."""
        self.edit(accepted=False)
        self.assertEqual(self.bridge.requests, [])
        self.bridge.available = False
        self.edit()
        self.assertFalse(self.controller._saving)
        self.assertIn("busy or unavailable", self.messages[-1])
        self.bridge.available = True
        self.edit()
        self.bridge.process_rules_result.emit(ConnectionError("gone"))
        self.assertFalse(self.controller._saving)
        self.assertIn("could not be confirmed", self.messages[-1])

    def test_unchanged_dialog_keeps_duplicates_and_same_revision_changes_are_stale(self):
        """An unchanged modal does not rewrite rows; changed snapshots still conflict."""
        rules = [{"process_name": "game", "affinity": "0"},
                 {"process_name": "GAME", "policy_id": "last", "affinity": None}]
        self.bridge.settings_received.emit(SettingsSnapshot(4, {"process_policies": rules}))
        self.edit(record=rule_seed(rules, "game", AFFINITY))
        self.assertEqual(self.bridge.requests, [])
        self.edit(during=lambda: self.bridge.settings_received.emit(SettingsSnapshot(4, {})))
        self.assertEqual(self.bridge.requests, [])
        self.assertIn("changed elsewhere", self.messages[-1])

    def test_malformed_rules_report_unavailable_without_opening_dialog(self):
        """Malformed saved lists preserve state and give a useful visible failure."""
        self.bridge.settings_received.emit(SettingsSnapshot(4, {"process_policies": {}}))
        factory = self.edit()
        factory.assert_not_called()
        self.assertIn("malformed", self.messages[-1])
        self.assertNotIn("shared settings", self.messages[-1])

    def test_clear_requires_confirmation_and_uses_captured_revision(self):
        """Clear defaults to No and only an explicit Yes submits copied rule changes."""
        self.bridge.settings_received.emit(SettingsSnapshot(4, {"process_policies": [
            {"process_name": "game", "nice": 3, "extension": True}]}))
        with patch("gui.process_rule_actions.QMessageBox") as factory:
            factory.StandardButton = QMessageBox.StandardButton
            confirmation = factory.return_value
            confirmation.exec.return_value = QMessageBox.StandardButton.No
            self.controller._edit("game", POLICY_FIELDS)
            confirmation.setDefaultButton.assert_called_once_with(QMessageBox.StandardButton.No)
            confirmation.setTextFormat.assert_called_once_with(Qt.TextFormat.PlainText)
            self.assertEqual(self.bridge.requests, [])
            confirmation.exec.return_value = QMessageBox.StandardButton.Yes
            self.controller._edit("game", POLICY_FIELDS)
        self.assertEqual(self.bridge.requests, [(4, [{"process_name": "game", "extension": True}])])


if __name__ == "__main__":
    unittest.main()
