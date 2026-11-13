"""Tests for running-game profile controls in the Game Mode tab."""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QMessageBox

from gui.game_mode_tab import GameModeTab, RunningGameProfileDialog
from game_focus import supported_session


class GameModeTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @mock.patch("gui.game_mode_tab.cpu_tools.get_available_x3d_modes")
    @mock.patch("gui.game_mode_tab.cpu_tools.get_cpu_info")
    def setUp(self, cpu_info, available_modes):
        self.capabilities = mock.patch(
            "feature_flags.get_capabilities", side_effect=lambda: SimpleNamespace(
                nvidia_mfg=True, scheduler_hints=True,
                launch_autofocus=supported_session(os.environ),
            ),
        ).start()
        self.addCleanup(mock.patch.stopall)
        cpu_info.return_value.features.x3d_mode_control = True
        available_modes.return_value = (
            mock.Mock(value="cache", label="V-Cache CCD"),
            mock.Mock(value="frequency", label="Frequency CCD"),
        )
        self.game = {
            "id": "game-1", "name": "Space Game",
            "source_aliases": ["steam:123"],
            "executable_aliases": ["spacegame.exe"],
            "affinity": "inherit", "nice": "inherit",
        }
        self.session = {
            "token": "session-1", "game_id": "game-1",
            "game_name": "Space Game", "root_pid": 1234,
            "policy": {"affinity": "0-7", "nice": {"type": "absolute", "value": 5}},
            "argv": ["gamemoderun", "SpaceGame.exe"],
        }
        self.config = {"ccd_preference": "cache", "affinity": None,
                       "nice": None, "wrappers": [],
                       "environment": ["GPU=discrete"],
                       "games": [self.game]}
        self.tab = GameModeTab(
            self.config, SimpleNamespace(sessions={"session-1": self.session})
        )
        available_modes.assert_called_once_with()
        self.assertEqual(self.tab._ccd.currentData(), "cache")
        self.assertEqual(self.tab._ccd.currentText(), "cache (recommended)")

    @mock.patch("gui.game_mode_tab.cpu_tools.get_available_x3d_modes", return_value=())
    @mock.patch("gui.game_mode_tab.cpu_tools.get_cpu_info")
    def test_ccd_controls_are_hidden_without_dual_x3d_feature(
        self, cpu_info, _modes
    ):
        """Hide the scheduler field and its label when CPU support is absent."""
        cpu_info.return_value.features.x3d_mode_control = False
        self.capabilities.side_effect = None
        self.capabilities.return_value = SimpleNamespace(
            nvidia_mfg=True, scheduler_hints=False, launch_autofocus=False)
        tab = GameModeTab(self.config, SimpleNamespace(sessions={}))

        self.assertTrue(tab._ccd.isHidden())
        self.assertTrue(tab._defaults_form.labelForField(tab._ccd).isHidden())

    def test_active_game_list_shows_effective_policy_and_command(self):
        self.assertEqual(
            self.tab._mode_indicator.text(),
            "● Game Mode enabled — 1 active session",
        )
        self.assertIn("#22ff66", self.tab._mode_indicator.styleSheet())
        self.assertTrue(self.tab._session_flash_pending)
        self.assertNotIn("#22ff66", self.tab._active.styleSheet())
        self.assertEqual(self.tab._active.rowCount(), 1)
        self.assertEqual(self.tab._active.item(0, 0).text(), "Space Game")
        self.assertEqual(self.tab._active.item(0, 2).text(), "0-7")
        self.assertEqual(self.tab._active.item(0, 3).text(), "5")
        self.assertEqual(
            self.tab._active.item(0, 4).text(), "gamemoderun SpaceGame.exe"
        )
        self.assertTrue(self.tab._create_running_profile.isEnabled())

    def test_active_game_list_scrolls_smoothly_and_is_read_only(self):
        self.assertEqual(
            self.tab._active.horizontalScrollMode(),
            self.tab._active.ScrollMode.ScrollPerPixel,
        )
        self.assertEqual(self.tab._active.horizontalScrollBar().singleStep(), 12)
        self.assertEqual(
            self.tab._active.verticalScrollMode(),
            self.tab._active.ScrollMode.ScrollPerPixel,
        )
        self.assertEqual(self.tab._active.verticalScrollBar().singleStep(), 12)
        self.assertEqual(
            self.tab._active.editTriggers(),
            self.tab._active.EditTrigger.NoEditTriggers,
        )

    @mock.patch("gui.game_mode_tab.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes)
    def test_delete_only_selected_profile_preserves_active_session(self, question):
        other = dict(self.game, id="game-2", name="Other")
        self.config["games"].append(other)
        self.tab.refresh()
        self.tab._games.selectRow(0)
        emissions = []
        self.tab.settings_changed.connect(emissions.append)
        self.tab._delete_selected_profiles()
        self.assertEqual(self.config["games"], [other])
        self.assertEqual(len(emissions), 1)
        self.assertEqual(self.tab._games.rowCount(), 1)
        self.assertEqual(self.tab._sessions.sessions["session-1"], self.session)

    @mock.patch("gui.game_mode_tab.QMessageBox.question", return_value=QMessageBox.StandardButton.No)
    def test_cancel_profile_deletion_preserves_settings(self, question):
        self.tab._games.selectRow(0)
        emissions = []
        self.tab.settings_changed.connect(emissions.append)
        self.tab._delete_selected_profiles()
        self.assertEqual(self.config["games"], [self.game])
        self.assertEqual(emissions, [])

    def test_profile_sorting_preserves_rows_and_selection_on_refresh(self):
        other = dict(self.game, id="game-2", name="Alpha", source_aliases=["steam:456"])
        self.config["games"].append(other)
        self.tab.refresh()
        table = self.tab._games
        table.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.assertEqual(table.item(0, 0).text(), "Alpha")
        self.assertEqual(table.item(0, 1).text(), "steam:456")
        table.selectRow(0)
        self.assertEqual(self.tab._selected_profile_indices(), [1])
        self.tab.refresh()
        self.assertEqual(table.item(0, 0).text(), "Alpha")
        self.assertEqual(self.tab._selected_profile_indices(), [1])
        table.sortItems(0, Qt.SortOrder.DescendingOrder)
        self.assertEqual(table.item(0, 0).text(), "Space Game")
        self.assertEqual(self.tab._selected_profile_indices(), [1])
        for column in range(table.columnCount()):
            self.assertGreaterEqual(
                table.columnWidth(column),
                table.horizontalHeader().sectionSizeHint(column),
            )

    @mock.patch("gui.game_mode_tab.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes)
    def test_delete_sorted_profile_targets_displayed_game(self, _question):
        other = dict(self.game, id="game-2", name="Alpha")
        self.config["games"].append(other)
        self.tab.refresh()
        self.tab._games.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.tab._games.selectRow(0)
        self.tab._delete_selected_profiles()
        self.assertEqual(self.config["games"], [self.game])

    def test_game_profiles_table_is_read_only(self):
        self.assertEqual(
            self.tab._games.editTriggers(),
            self.tab._games.EditTrigger.NoEditTriggers,
        )
        self.assertFalse(hasattr(self.tab, "_save_profiles"))
        merge = next(
            button for button in self.tab.findChildren(QPushButton)
            if button.text() == "Merge selected identities"
        )
        self.assertIn("first selected profile", merge.toolTip())
        self.assertIn("combine aliases", merge.toolTip())

    def test_indicator_changes_when_game_mode_becomes_inactive(self):
        self.assertTrue(self.tab._session_flash_pending)
        initial_generation = self.tab._session_flash_generation
        self.tab._sessions.sessions.clear()

        self.tab.refresh()

        self.assertEqual(self.tab._mode_indicator.text(), "○ Game Mode inactive")
        self.assertNotIn("#22ff66", self.tab._mode_indicator.styleSheet())
        self.assertFalse(self.tab._session_flash_pending)

        with mock.patch.object(
            self.tab, "_can_show_session_flash", return_value=True
        ):
            self.tab._consume_pending_session_flash()

        self.assertEqual(self.tab._session_flash_generation, initial_generation)
        self.assertNotIn("#22ff66", self.tab._active_heading.styleSheet())

    def test_new_session_flash_only_triggers_once_per_session_token(self):
        initial_generation = self.tab._session_flash_generation

        self.tab.refresh()
        self.assertEqual(self.tab._session_flash_generation, initial_generation)

        second = dict(self.session, token="session-2", root_pid=5678)
        self.tab._sessions.sessions["session-2"] = second
        self.tab.refresh()

        self.assertEqual(
            self.tab._session_flash_generation, initial_generation
        )
        self.assertTrue(self.tab._session_flash_pending)

        with mock.patch.object(
            self.tab, "_can_show_session_flash", return_value=True
        ):
            self.tab._consume_pending_session_flash()

        self.assertFalse(self.tab._session_flash_pending)
        self.assertEqual(self.tab._session_flash_generation, initial_generation + 1)
        self.assertIn("#22ff66", self.tab._active_heading.styleSheet())

        with mock.patch.object(
            self.tab, "_can_show_session_flash", return_value=True
        ):
            self.tab._consume_pending_session_flash()
        self.assertEqual(self.tab._session_flash_generation, initial_generation + 1)

    def test_visible_session_batches_flash_once_and_later_sessions_flash_again(self):
        self.tab._session_flash_pending = False
        initial_generation = self.tab._session_flash_generation
        second = dict(self.session, token="session-2", root_pid=5678)
        third = dict(self.session, token="session-3", root_pid=6789)
        self.tab._sessions.sessions.update({
            "session-2": second,
            "session-3": third,
        })

        with mock.patch.object(
            self.tab, "_can_show_session_flash", return_value=True
        ):
            self.tab.refresh()
            self.tab.refresh()

            fourth = dict(self.session, token="session-4", root_pid=7890)
            self.tab._sessions.sessions["session-4"] = fourth
            self.tab.refresh()

        self.assertEqual(self.tab._session_flash_generation, initial_generation + 2)

    def test_disabled_ccd_option_is_saved_as_none(self):
        self.tab._ccd.setCurrentIndex(self.tab._ccd.findData(None))
        emissions = []
        self.tab.settings_changed.connect(emissions.append)

        self.tab._apply()

        self.assertIsNone(self.config["ccd_preference"])
        self.assertEqual(len(emissions), 1)

    def test_default_environment_is_saved(self):
        self.tab._environment.setPlainText("GPU=nvidia\nEMPTY=")
        emissions = []
        self.tab.settings_changed.connect(emissions.append)

        self.tab._apply()

        self.assertEqual(self.config["environment"], ["GPU=nvidia", "EMPTY="])
        self.assertEqual(len(emissions), 1)

    @mock.patch("gui.game_mode_tab.cpu_tools.get_available_x3d_modes", return_value=())
    @mock.patch("gui.game_mode_tab.cpu_tools.get_cpu_info")
    def test_global_autofocus_save_and_reopen(self, _cpu, _modes):
        self.assertFalse(self.tab._focus_game.isChecked())
        for value in (True, False):
            self.tab._focus_game.setChecked(value)
            self.tab._apply()
            self.assertIs(self.config["focus_game"], value)
            reopened = GameModeTab(self.config, SimpleNamespace(sessions={}))
            self.assertIs(reopened._focus_game.isChecked(), value)

    @mock.patch("gui.game_mode_tab.QMessageBox.warning")
    def test_invalid_global_launch_settings_preserve_autosaved_autofocus(self, _warning):
        for field, text in (("_wrappers", "mangohud '"), ("_environment", "INVALID")):
            self.tab._focus_game.setChecked(False)
            self.config["focus_game"] = False
            self.tab._focus_game.setChecked(True)
            editor = getattr(self.tab, field)
            previous = editor.toPlainText()
            editor.setPlainText(text)
            self.tab._apply()
            self.assertIs(self.config["focus_game"], True)
            editor.setPlainText(previous)

    def test_profile_autofocus_defaults_and_round_trip(self):
        dialog = RunningGameProfileDialog(self.game)
        self.assertEqual(dialog.focus_game.currentData(), "inherit")
        for value in (True, False, "inherit"):
            dialog.focus_game.setCurrentIndex(dialog.focus_game.findData(value))
            dialog.update_game(self.game)
            self.assertEqual(self.game["focus_game"], value)
            reopened = RunningGameProfileDialog(self.game)
            self.assertEqual(reopened.focus_game.currentData(), value)

    def test_profile_autofocus_cancel_keeps_profile_unchanged(self):
        before = dict(self.game)
        dialog = RunningGameProfileDialog(self.game)
        dialog.focus_game.setCurrentIndex(1)
        dialog.reject()
        self.assertEqual(self.game, before)

    @mock.patch("gui.game_mode_tab.cpu_tools.get_available_x3d_modes", return_value=())
    @mock.patch("gui.game_mode_tab.cpu_tools.get_cpu_info")
    def test_autofocus_controls_follow_session_without_losing_settings(self, _cpu, _modes):
        for session, desktop, supported in (
            ("wayland", "KDE", True),
            ("wayland", "KDE:Other", True),
            ("x11", "KDE", False),
            ("wayland", "GNOME", False),
            ("", "", False),
        ):
            with self.subTest(session=session, desktop=desktop), mock.patch.dict(
                os.environ, {"XDG_SESSION_TYPE": session, "XDG_CURRENT_DESKTOP": desktop}
            ):
                self.config["focus_game"] = True
                self.game["focus_game"] = False
                tab = GameModeTab(self.config, SimpleNamespace(sessions={}))
                dialog = RunningGameProfileDialog(self.game)
                self.assertEqual(tab._focus_game.isHidden(), not supported)
                self.assertEqual(dialog.focus_game.isHidden(), not supported)
                label = next(label for label in dialog.findChildren(QLabel)
                             if label.text() == "Focus game window at launch")
                self.assertEqual(label.isHidden(), not supported)
                tab._apply()
                dialog.update_game(self.game)
                self.assertIs(self.config["focus_game"], True)
                self.assertIs(self.game["focus_game"], False)
                tab.deleteLater()
                dialog.deleteLater()

    def test_launch_wrappers_are_saved_in_displayed_order(self):
        self.tab._wrappers.setPlainText("gamemoderun\nmangohud --dlsym")
        emissions = []
        self.tab.settings_changed.connect(emissions.append)

        self.tab._apply()

        self.assertEqual(
            self.config["wrappers"], ["gamemoderun", "mangohud --dlsym"]
        )
        self.assertEqual(len(emissions), 1)

    def test_environment_field_uses_game_label(self):
        labels = [label.text() for label in self.tab.findChildren(QLabel)]
        self.assertIn("Game environment", labels)
        self.assertNotIn("Default environment", labels)

    def test_game_mode_defaults_have_no_save_button(self):
        button_texts = [
            button.text() for button in self.tab.findChildren(QPushButton)
        ]
        self.assertNotIn("Save", button_texts)
        self.assertNotIn("Apply Game Mode defaults", button_texts)

    def test_defaults_autosave_without_apply(self):
        emissions = []
        self.tab.settings_changed.connect(lambda value: emissions.append(dict(value)))
        self.tab._ccd.setCurrentIndex(self.tab._ccd.findData(None))
        self.tab._affinity.setText("0-3")
        self.tab._nice.setText("5")
        self.tab._wrappers.setPlainText("gamemoderun")
        self.tab._environment.setPlainText("GPU=nvidia")
        self.tab._mfg_auto.setChecked(True)
        self.assertEqual(len(emissions), 6)
        self.assertIsNone(self.config["ccd_preference"])
        self.assertEqual(self.config["affinity"], "0-3")
        self.assertEqual(self.config["nice"], {"type": "absolute", "value": 5})
        self.assertEqual(self.config["wrappers"], ["gamemoderun"])
        self.assertEqual(self.config["environment"], ["GPU=nvidia"])
        self.assertTrue(self.config["mfg_auto"])
        self.tab._affinity.clear()
        self.tab._nice.clear()
        self.assertIsNone(self.config["affinity"])
        self.assertIsNone(self.config["nice"])

    @mock.patch("gui.game_mode_tab.QMessageBox.warning")
    def test_invalid_draft_does_not_block_other_autosaves(self, warning):
        self.tab._environment.setPlainText("INCOMPLETE")
        self.assertEqual(self.config["environment"], ["GPU=discrete"])
        self.assertIn("not saved", self.tab._defaults_status.text())
        self.tab._mfg_auto.setChecked(True)
        self.assertTrue(self.config["mfg_auto"])
        self.tab._environment.setPlainText("COMPLETE=yes")
        self.assertEqual(self.config["environment"], ["COMPLETE=yes"])
        self.assertEqual(self.tab._defaults_status.text(), "")
        warning.assert_not_called()

    def test_profile_launch_settings_default_to_inherit(self):
        dialog = RunningGameProfileDialog(self.game)
        self.assertFalse(dialog.wrappers.isEnabled())
        self.assertFalse(dialog.environment.isEnabled())
        dialog.update_game(self.game)
        self.assertEqual(self.game["wrappers"], "inherit")
        self.assertEqual(self.game["environment"], "inherit")

    def test_profile_launch_custom_settings_round_trip(self):
        self.game.update(wrappers=["mangohud --dlsym"], environment=["GPU=integrated", "LABEL=two words"])
        dialog = RunningGameProfileDialog(self.game)
        self.assertTrue(dialog.wrappers.isEnabled())
        self.assertTrue(dialog.environment.isEnabled())
        self.assertEqual(dialog.wrappers.toPlainText(), "mangohud --dlsym")
        dialog.wrappers.setPlainText("mangohud --dlsym\ngamemoderun")
        dialog.update_game(self.game)
        self.assertEqual(self.game["wrappers"], ["mangohud --dlsym", "gamemoderun"])
        self.assertEqual(self.game["environment"], ["GPU=integrated", "LABEL=two words"])

    def test_profile_launch_settings_disable_independently(self):
        self.game["wrappers"] = ["gamemoderun"]
        dialog = RunningGameProfileDialog(self.game)
        dialog.wrappers_mode.setCurrentIndex(1)
        self.assertFalse(dialog.wrappers.isEnabled())
        dialog.update_game(self.game)
        self.assertEqual(self.game["wrappers"], "disabled")
        self.assertEqual(self.game["environment"], "inherit")

    def test_invalid_profile_launch_settings_do_not_partially_save(self):
        for field, value in [("wrappers", "mangohud '"), ("environment", "INVALID ASSIGNMENT")]:
            with self.subTest(field=field):
                before = dict(self.game)
                dialog = RunningGameProfileDialog(self.game)
                dialog.name.setText("Do not save")
                getattr(dialog, field + "_mode").setCurrentIndex(2)
                getattr(dialog, field).setPlainText(value)
                with self.assertRaises(ValueError):
                    dialog.update_game(self.game)
                self.assertEqual(self.game, before)

    def test_running_game_dialog_writes_canonical_profile_overrides(self):
        dialog = RunningGameProfileDialog(self.game)
        dialog.name.setText("Custom Space Game")
        dialog.affinity_mode.setCurrentIndex(2)
        dialog.affinity.setText("8-15")
        dialog.nice_mode.setCurrentIndex(3)
        dialog._nice_policy = {"type": "offset", "offset": 4,
                               "floor": -15, "ceiling": 19}
        dialog.nice_value.setText("Offset +4 [-15, 19]")

        dialog.update_game(self.game)

        self.assertEqual(self.game["name"], "Custom Space Game")
        self.assertEqual(self.game["affinity"], "8-15")
        self.assertEqual(self.game["nice"]["type"], "offset")
        self.assertEqual(self.game["nice"]["offset"], 4)

    @mock.patch("gui.game_mode_tab.RunningGameProfileDialog")
    def test_selected_saved_profile_can_be_opened_for_editing(self, dialog_type):
        dialog = dialog_type.return_value
        dialog.exec.return_value = QDialog.DialogCode.Accepted
        self.tab._games.selectRow(0)

        self.tab._edit_selected_profile()

        dialog_type.assert_called_once_with(
            self.game, self.tab, full_config=self.tab._feature_config)
        dialog.update_game.assert_called_once_with(self.game)

    @mock.patch("gui.game_mode_tab.RunningGameProfileDialog")
    def test_running_game_profile_retains_command_identity(self, dialog_type):
        self.game["executable_aliases"] = []
        self.session["argv"] = [
            "/games/runners/wine",
            r"C:\Program Files\RSI Launcher\RSI Launcher.exe",
        ]
        dialog = dialog_type.return_value
        dialog.exec.return_value = QDialog.DialogCode.Accepted
        self.tab._active.selectRow(0)

        self.tab._profile_for_running_game()

        self.assertEqual(
            self.game["executable_aliases"], ["rsi launcher.exe"]
        )


if __name__ == "__main__":
    unittest.main()
