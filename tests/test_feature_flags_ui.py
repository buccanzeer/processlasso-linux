"""Hardware-feature visibility and draft preservation checks (PLL-FLAGS-001)."""
from __future__ import annotations

from copy import deepcopy
from itertools import product
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication, QMainWindow, QScrollArea, QWidget

import cpu_tools
import config as config_module
from feature_flags import FeatureCapabilities
from gui.game_mode_tab import GameModeTab, RunningGameProfileDialog
from gui.settings_tab import SettingsTab
from gui.main_window import MainWindow


class FeatureFlagsUiTests(unittest.TestCase):
    """Exercise effective gates without host GPU or session dependencies."""

    @classmethod
    def setUpClass(cls):
        """Reuse one offscreen application for widget fixtures."""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """Supply explicit CPU, capability, helper, and desktop fixtures."""
        self.widgets = []
        self.addCleanup(self._close_widgets)
        self.capabilities = patch("feature_flags.get_capabilities").start()
        self.capabilities.return_value = FeatureCapabilities(True, True, True)
        patch("gui.game_mode_tab.supported_session", return_value=True).start()
        patch("cpu_tools.get_available_x3d_modes", return_value=(
            SimpleNamespace(value="cache"), SimpleNamespace(value="frequency"),
        )).start()
        patch("cpu_tools.get_cpu_info", return_value=SimpleNamespace(
            topology=SimpleNamespace(description="Fixture CPU"),
        )).start()
        patch("cpu_tools.is_helper_current", return_value=True).start()
        patch("cpu_tools.is_sudoers_installed", return_value=True).start()
        patch("cpu_tools.get_x3d_mode", return_value="frequency").start()
        patch("gui.settings_tab.subprocess.run").start()
        self.addCleanup(patch.stopall)
        self.config = {"features": {}, "game_mode": {
            "ccd_preference": "cache", "mfg_auto": True,
            "focus_game": True, "games": [],
        }}

    def _close_widgets(self):
        """Close fixtures after each Qt visibility assertion."""
        for widget in self.widgets:
            widget.close()

    def _game_tab(self):
        """Construct a game-default editor with its full configuration context."""
        tab = GameModeTab(self.config["game_mode"], SimpleNamespace(sessions={}),
                          full_config=self.config)
        self.widgets.append(tab)
        return tab

    def test_support_and_flag_matrix_hides_complete_rows(self):
        """All optional rows follow support and strict flag values, including labels."""
        for supported, flag in product((False, True), (False, True, None, "yes")):
            with self.subTest(supported=supported, flag=flag):
                self.capabilities.return_value = FeatureCapabilities(
                    supported, supported, supported)
                self.config["features"] = dict.fromkeys(
                    ("nvidia_mfg", "scheduler_hints", "launch_autofocus"), flag)
                tab = self._game_tab()
                visible = supported and flag is True
                for field in (tab._ccd, tab._mfg_auto, tab._focus_game):
                    self.assertEqual(field.isHidden(), not visible)
                self.assertEqual(tab._defaults_form.labelForField(tab._ccd).isHidden(),
                                 not visible)
                self.assertEqual(tab._mfg_setup.isHidden(), not visible)

    def test_supported_settings_switch_remains_when_disabled_and_emits_immediately(self):
        """Supported switches persist immediately and update dependent rows in place."""
        tab = self._game_tab()
        settings = SettingsTab(self.config)
        self.widgets.append(settings)
        changes = []
        settings.settings_changed.connect(changes.append)
        settings.settings_changed.connect(tab.set_feature_config)
        tab._wrappers.setPlainText("unsaved-wrapper")
        for name in ("nvidia_mfg", "scheduler_hints", "launch_autofocus"):
            settings._feature_checkboxes[name].setChecked(False)
            self.assertIs(self.config["features"][name], False)
            self.assertFalse(settings._feature_checkboxes[name].isHidden())
        self.assertEqual(len(changes), 3)
        self.assertTrue(tab._ccd.isHidden())
        self.assertTrue(tab._mfg_auto.isHidden())
        self.assertTrue(tab._focus_game.isHidden())
        self.assertTrue(settings._x3d_group.isHidden())
        self.assertEqual(tab._wrappers.toPlainText(), "unsaved-wrapper")
        settings._feature_checkboxes["scheduler_hints"].setChecked(True)
        self.assertFalse(tab._ccd.isHidden())
        self.assertFalse(settings._x3d_group.isHidden())

    def test_unsupported_settings_group_hidden_and_scheduler_handler_gated(self):
        """No supported capabilities means no switches or scheduler side effects."""
        self.capabilities.return_value = FeatureCapabilities()
        settings = SettingsTab(self.config)
        self.widgets.append(settings)
        self.assertTrue(settings._features_group.isHidden())
        self.assertEqual(settings._feature_checkboxes, {})
        with patch("cpu_tools.set_x3d_mode") as apply_mode:
            settings._apply_x3d_mode()
        apply_mode.assert_not_called()

    def test_settings_tab_scrolls_on_short_displays(self):
        """The real tab layout keeps tall Settings reachable at 620–720px heights."""
        window = MainWindow.__new__(MainWindow)
        QMainWindow.__init__(window)
        self.addCleanup(window.deleteLater)
        window._config = self.config
        window._rule_engine = Mock()
        window._game_sessions = SimpleNamespace(sessions={})
        with patch("gui.main_window.CpuHistoryWidget", QWidget), patch(
            "gui.main_window.CpuBarsWidget", QWidget
        ):
            window._build_ui()
        window._tabs.setCurrentIndex(3)
        scroll = window._tabs.currentWidget()
        self.assertIsInstance(scroll, QScrollArea)
        self.assertTrue(scroll.widgetResizable())
        self.assertIs(scroll.widget(), window._settings_tab)
        # Other tabs retain independent size policies; isolate Settings' constraint.
        for index in (4, 2, 1, 0):
            window._tabs.removeTab(index)
        for height in (620, 720):
            with self.subTest(height=height):
                window.resize(1280, height)
                window.show()
                self.app.processEvents()
                self.assertLessEqual(window.minimumSizeHint().height(), height)
                self.assertEqual(window.height(), height)
                self.assertGreater(scroll.verticalScrollBar().maximum(), 0)
                scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
                self.assertGreater(scroll.verticalScrollBar().value(), 0)
        window.hide()

    def test_malformed_feature_container_can_be_reenabled(self):
        """Repair malformed flags without enabling other optional features (FF-R1)."""
        for malformed in (None, [], "invalid"):
            with self.subTest(features=malformed):
                self.config["features"] = malformed
                settings = SettingsTab(self.config)
                self.widgets.append(settings)
                tab = self._game_tab()
                settings.settings_changed.connect(tab.set_feature_config)
                checkbox = settings._feature_checkboxes["nvidia_mfg"]
                self.assertFalse(checkbox.isChecked())
                checkbox.setChecked(True)
                expected = dict.fromkeys(config_module.DEFAULT_CONFIG["features"], False)
                expected["nvidia_mfg"] = True
                self.assertEqual(self.config["features"], expected)
                for name in ("scheduler_hints", "launch_autofocus"):
                    self.assertFalse(settings._feature_checkboxes[name].isChecked())
                self.assertTrue(settings._x3d_group.isHidden())
                self.assertTrue(tab._ccd.isHidden())
                self.assertTrue(tab._focus_game.isHidden())
                self.assertFalse(tab._mfg_auto.isHidden())

    def test_valid_or_missing_flags_preserve_other_feature_defaults(self):
        """Toggling valid dictionaries retains unknown keys and missing defaults (FF-R1)."""
        for flags in ({"custom": False}, None):
            with self.subTest(flags=flags):
                if flags is None:
                    self.config.pop("features", None)
                else:
                    self.config["features"] = dict(flags)
                settings = SettingsTab(self.config)
                self.widgets.append(settings)
                settings._feature_checkboxes["nvidia_mfg"].setChecked(False)
                self.assertEqual(self.config["features"],
                                 dict(flags or {}, nvidia_mfg=False))
                self.assertFalse(settings._x3d_group.isHidden())
                self.assertTrue(settings._feature_checkboxes["launch_autofocus"].isChecked())

    def test_hidden_values_survive_unrelated_defaults_and_profile_saves(self):
        """Disabled features retain persisted preferences even if hidden drafts differ."""
        self.config["features"] = dict.fromkeys(
            ("nvidia_mfg", "scheduler_hints", "launch_autofocus"), False)
        self.config["game_mode"]["ccd_preference"] = "future-mode"
        before = deepcopy(self.config["game_mode"])
        tab = self._game_tab()
        tab._mfg_auto.setChecked(False)
        tab._focus_game.setChecked(False)
        tab._wrappers.setPlainText("mangohud")
        tab._apply()
        for name in ("mfg_auto", "ccd_preference", "focus_game"):
            self.assertEqual(self.config["game_mode"][name], before[name])
        profile = {"name": "Game", "focus_game": True}
        dialog = RunningGameProfileDialog(profile, full_config=self.config)
        self.widgets.append(dialog)
        dialog.focus_game.setCurrentIndex(2)
        dialog.update_game(profile)
        self.assertIs(profile["focus_game"], True)
        with patch("gui.game_mode_tab.MfgSetupDialog") as setup:
            tab._setup_selected_mfg()
        setup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
