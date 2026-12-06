"""Structured draft preservation and explicit revision saves for PLL-STATUS-001.

Boundaries: offscreen widgets use an in-memory bridge and never contact a daemon.
"""

import copy
import unittest
from unittest.mock import patch

from PyQt6.QtCore import QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication, QComboBox, QTabWidget

from daemon_client import SettingsConflict, SettingsSnapshot
from gui.daemon_settings import SharedSettingsEditor
from gui.shared_settings_forms import RecordDialog, RecordForm, SharedSettingsForms, POLICY


class Bridge(QObject):
    """Capture revision requests while exposing the production settings signal contract."""

    settings_received = pyqtSignal(object)
    settings_result = pyqtSignal(object)
    status_changed = pyqtSignal(str)
    account_settings_received = pyqtSignal(object)
    account_settings_result = pyqtSignal(object)
    account_status_changed = pyqtSignal(str)

    def __init__(self):
        """Initialize an isolated request recorder."""
        super().__init__()
        self.requests = []

    def submit_settings(self, revision, changes):
        """Record one explicit patch and report a successful transport submission."""
        self.requests.append((revision, changes))
        return True


class SharedSettingsFormsTests(unittest.TestCase):
    """Exercise structured draft preservation and remote conflicts."""

    @classmethod
    def setUpClass(cls):
        """Reuse one QApplication for isolated offscreen form instances."""
        cls.app = QApplication.instance() or QApplication([])

    def test_mfg_setup_uses_a_committed_account_profile(self):
        bridge = Bridge()
        editor = SharedSettingsEditor(bridge, scope="account")
        self.addCleanup(editor.close)
        saved = {"id": "saved", "name": "Game", "source_aliases": ["steam:42"]}
        bridge.account_settings_received.emit(
            SettingsSnapshot(1, {"game_mode": {"games": [saved]}})
        )
        with patch("gui.daemon_settings.feature_enabled", side_effect=[True, False]), \
                patch("gui.daemon_settings.MfgSetupDialog") as setup:
            bridge.settings_received.emit(SettingsSnapshot(1, {}))
            self.assertFalse(editor.mfg_setup.isHidden())
            editor.forms.games.records[0]["name"] = "Draft name"
            editor.mfg_setup.click()
            setup.assert_called_once_with(saved, parent=editor)
            editor.forms.games.records[0]["id"] = "unsaved"
            editor.mfg_setup.click()
            setup.assert_called_once()
            self.assertIn("Select a saved profile", editor.message.text())
            bridge.settings_received.emit(SettingsSnapshot(2, {}))
            self.assertTrue(editor.mfg_setup.isHidden())

    def test_one_field_edit_keeps_extensions_missing_keys_and_record_order(self):
        """A known edit changes only its field, including nested extension and stable IDs."""
        document = {"monitor": {"interval_ms": 1000, "future": {"x": 2}},
                    "features": {"future_switch": False},
                    "game_mode": {"hidden": 8, "games": [{"id": "g", "name": "Game", "extension": [1]}]},
                    "process_policies": [{"policy_id": "a", "process_name": "x"},
                                         {"policy_id": "b", "process_name": "x"}]}
        forms = SharedSettingsForms()
        self.addCleanup(forms.close)
        forms.load(document)
        self.assertEqual(forms.collect(), document)
        forms.sections["monitor"].fields["interval_ms"].input.setText("750")
        result = forms.collect()
        expected = copy.deepcopy(document)
        expected["monitor"]["interval_ms"] = 750
        self.assertEqual(result, expected)
        forms.policies.list.setCurrentRow(1)
        forms.policies.move(-1)
        self.assertEqual([p["policy_id"] for p in forms.collect()["process_policies"]], ["b", "a"])
        self.assertEqual(document["process_policies"][0]["policy_id"], "a")

    def test_invalid_form_and_conflict_keep_raw_input_and_original_revision(self):
        """Invalid edits survive stream updates; corrected saves still use the original base."""
        bridge = Bridge()
        editor = SharedSettingsEditor(bridge)
        self.addCleanup(editor.close)
        bridge.status_changed.emit("connected")
        bridge.settings_received.emit(SettingsSnapshot(3, {"monitor": {"interval_ms": 1000}}))
        field = editor.forms.sections["monitor"].fields["interval_ms"]
        field.input.setText("oops")
        remote = SettingsSnapshot(4, {"monitor": {"interval_ms": 1500}})
        bridge.settings_received.emit(remote)
        editor.save.click()
        self.assertEqual(field.input.text(), "oops")
        self.assertTrue(editor.forms.dirty)
        self.assertEqual(bridge.requests, [])
        self.assertTrue(editor.message.text())
        field.input.setText("800")
        editor.save.click()
        self.assertEqual(bridge.requests, [(3, {"monitor": {"interval_ms": 800}})])
        bridge.settings_result.emit(SettingsConflict(remote))
        self.assertEqual(field.input.text(), "800")
        self.assertTrue(editor.forms.dirty)
        self.assertIn("revision 4", editor.revision.text())

    def test_only_structured_settings_are_shown_in_both_scopes(self):
        """Both editors expose their form pages directly."""
        for scope, tabs in (
            ("shared", ["General", "ProBalance", "Machine game CCD", "Process rules"]),
            ("account", ["My game defaults", "My game profiles"]),
        ):
            with self.subTest(scope=scope):
                bridge = Bridge()
                editor = SharedSettingsEditor(bridge, scope=scope)
                self.addCleanup(editor.close)
                signal = bridge.settings_received if scope == "shared" else bridge.account_settings_received
                signal.emit(SettingsSnapshot(1, {}))
                self.assertEqual(editor.findChildren(QTabWidget), [editor.forms])
                self.assertEqual([editor.forms.tabText(i) for i in range(editor.forms.count())], tabs)

    def test_direct_controls_preserve_missing_and_unknown_values(self):
        forms = SharedSettingsForms()
        self.addCleanup(forms.close)
        forms.load({"monitor": {"interval_ms": 1000}, "features": {"launch_autofocus": "future"}})
        interval = forms.sections["monitor"].fields["interval_ms"]
        autofocus = forms.sections["features"].fields["launch_autofocus"]
        scheduler = forms.sections["scheduler"].fields["normal_preference"]
        self.assertEqual(interval.findChildren(QComboBox), [])
        self.assertEqual([autofocus.choice.itemText(i) for i in range(autofocus.choice.count())],
                         ["Enabled", "Disabled"])
        self.assertEqual(autofocus.choice.currentIndex(), -1)
        self.assertEqual(scheduler.choice.currentIndex(), -1)
        interval.input.setText("750")
        self.assertEqual(forms.collect(), {"monitor": {"interval_ms": 750},
                                           "features": {"launch_autofocus": "future"}})
        scheduler.choice.setCurrentIndex(scheduler.choice.findText("Disabled"))
        self.assertIsNone(forms.collect()["scheduler"]["normal_preference"])
        forms.load({"scheduler": {"normal_preference": None}})
        self.assertEqual(forms.sections["scheduler"].fields["normal_preference"].choice.currentText(), "Disabled")

    def test_blank_profile_overrides_disable_and_inherit_restores_defaults(self):
        profile = {"id": "g", "name": "Game", "affinity": "0-3", "nice": {"type": "absolute", "value": 4},
                   "environment": ["GPU=1"], "focus_game": True}
        dialog = RecordDialog(profile, True)
        self.addCleanup(dialog.close)
        fields = dialog.form.fields
        fields["affinity"].input.clear()
        fields["nice"]._clear_nice()
        fields["environment"].input.clear()
        focus = fields["focus_game"].choice
        focus.setCurrentIndex(focus.findText("Disabled"))
        result = dialog.form.collect()
        for key in ("affinity", "nice", "environment"):
            self.assertEqual(result[key], "disabled")
            fields[key].inherit.setChecked(True)
            self.assertFalse(fields[key].input.isEnabled())
        self.assertIs(result["focus_game"], False)
        focus.setCurrentIndex(focus.findText("Inherit default"))
        result = dialog.form.collect()
        for key in ("affinity", "nice", "environment", "focus_game"):
            self.assertEqual(result[key], "inherit")
        fields["affinity"].inherit.setChecked(False)
        fields["affinity"].input.setText("8-11")
        self.assertEqual(dialog.form.collect()["affinity"], "8-11")

    def test_profile_inherit_disable_and_unknown_values_are_independent(self):
        """Profile modes preserve hidden values and stable identity until explicitly changed."""
        record = {"id": "stable", "name": "Game", "affinity": "0-3", "nice": "inherit",
                  "wrappers": ["custom --flag"], "environment": "disabled", "future": True}
        dialog = RecordDialog(record, True)
        self.addCleanup(dialog.close)
        field = dialog.form.fields["affinity"]
        field.inherit.setChecked(True)
        wrappers = dialog.form.fields["wrappers"]
        wrappers.input.clear()
        dialog.accept()
        expected = copy.deepcopy(record)
        expected.update(affinity="inherit", wrappers="disabled")
        self.assertEqual(dialog.result_record, expected)
        self.assertEqual(record["affinity"], "0-3")

    def test_nice_flat_wire_contract_and_environment_validation(self):
        """Offset rule edits use flat sentinel fields; malformed environment retains input."""
        form = RecordForm({"policy_id": "stable", "process_name": "Game", "future": 3}, POLICY)
        self.addCleanup(form.close)
        field = form.fields["nice"]
        field._nice = {"type": "offset", "offset": 5, "floor": -10, "ceiling": 17}
        field._mark()
        result = form.collect()
        self.assertEqual({key: result[key] for key in (
            "nice", "nice_mode", "nice_offset", "nice_floor", "nice_ceiling")},
            {"nice": 0, "nice_mode": "offset", "nice_offset": 5, "nice_floor": -10, "nice_ceiling": 17})
        dialog = RecordDialog({"id": "g", "name": "Game"}, True)
        self.addCleanup(dialog.close)
        dialog.form.fields["environment"].inherit.setChecked(False)
        dialog.form.fields["environment"].input.setPlainText("bad assignment")
        dialog.accept()
        self.assertIsNone(dialog.result_record)
        self.assertIn("NAME=value", dialog.error.text())
        self.assertEqual(dialog.form.fields["environment"].input.toPlainText(), "bad assignment")

    def test_launch_lines_use_shared_validators_and_preserve_wire_text(self):
        """Quoted wrappers and trailing environment spaces survive; invalid syntax stays unsaved."""
        dialog = RecordDialog({"id": "game", "name": "Game"}, True)
        self.addCleanup(dialog.close)
        for key in ("wrappers", "environment"):
            dialog.form.fields[key].inherit.setChecked(False)
        wrappers = dialog.form.fields["wrappers"].input
        environment = dialog.form.fields["environment"].input
        wrappers.setPlainText('  wrapper --name "two words"  ')
        environment.setPlainText('TITLE=  spaced value  ')
        result = dialog.form.collect()
        self.assertEqual(result["wrappers"], ['  wrapper --name "two words"  '])
        self.assertEqual(result["environment"], ['TITLE=  spaced value  '])
        wrappers.setPlainText('wrapper "unclosed')
        with self.assertRaisesRegex(ValueError, "invalid launch wrapper"):
            dialog.form.collect()
        wrappers.setPlainText("wrapper")
        environment.setPlainText(" TITLE=value")
        with self.assertRaisesRegex(ValueError, "NAME=value"):
            dialog.form.collect()

    def test_affinity_matches_daemon_ascii_u16_ranges_without_expansion(self):
        """CPU endpoints permit whitespace, stay within u16, and reject Unicode numerals."""
        form = RecordForm({"process_name": "Game"}, POLICY)
        self.addCleanup(form.close)
        field = form.fields["affinity"]
        field.input.setText("0 - 65535, 2")
        self.assertEqual(form.collect()["affinity"], "0 - 65535, 2")
        for raw in ("65536", "0-99999", "١", "0-", "1,,2", "5-4"):
            with self.subTest(raw=raw):
                field.input.setText(raw)
                with self.assertRaises(ValueError):
                    form.collect()

    def test_profile_required_data_and_missing_legacy_id(self):
        """Accepted legacy profiles receive stable IDs; unusable IDs and aliases stay editable."""
        dialog = RecordDialog({"name": "Legacy"}, True)
        self.addCleanup(dialog.close)
        dialog.accept()
        first = dialog.result_record["id"]
        self.assertTrue(first)
        saved = RecordDialog(dialog.result_record, True)
        self.addCleanup(saved.close)
        saved.accept()
        self.assertEqual(saved.result_record["id"], first)
        for record in ({"id": None, "name": "Game"}, {"id": "g"},
                       {"id": "g", "name": "Game", "source_aliases": None}):
            with self.subTest(record=record):
                invalid = RecordDialog(record, True)
                self.addCleanup(invalid.close)
                invalid.accept()
                self.assertIsNone(invalid.result_record)
                self.assertTrue(invalid.error.text())

    def test_io_level_requires_usable_class_and_class_checks_legacy_level(self):
        """Edited I/O pairs resolve safely while untouched malformed legacy values survive."""
        form = RecordForm({"process_name": "Game", "ionice_class": "bad"}, POLICY)
        self.addCleanup(form.close)
        self.assertEqual(form.collect()["ionice_class"], "bad")
        form.fields["ionice_level"].input.setText("4")
        with self.assertRaisesRegex(ValueError, "I/O class"):
            form.collect()
        form.fields["ionice_class"].input.setText("2")
        self.assertEqual(form.collect()["ionice_level"], 4)
        missing = RecordForm({"process_name": "Game"}, POLICY)
        self.addCleanup(missing.close)
        missing.fields["ionice_level"].input.setText("4")
        with self.assertRaisesRegex(ValueError, "I/O class"):
            missing.collect()
        legacy = RecordForm({"process_name": "Game", "ionice_level": "bad"}, POLICY)
        self.addCleanup(legacy.close)
        legacy.fields["ionice_class"].input.setText("2")
        with self.assertRaisesRegex(ValueError, "I/O level"):
            legacy.collect()
        level = legacy.fields["ionice_level"]
        level.input.clear()
        self.assertIsNone(legacy.collect()["ionice_level"])


if __name__ == "__main__":
    unittest.main()
