"""Global automatic option and per-game inheritance UI checks (GLOBAL-MFG01)."""
from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6.QtCore import QThreadPool
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QPushButton

import config
from gui.game_mode_tab import GameModeTab
from gui.mfg_dialog import MfgSetupDialog
from mfg_discovery import ExecutableCandidate
from mfg_game import get_game_settings, update_game_settings
from test_mfg_game import pe_fixture


class MfgGlobalUiTests(unittest.TestCase):
    """Verify saved defaults and explicit overrides with no launch or real download."""

    @classmethod
    def setUpClass(cls):
        """Reuse one Qt application for offscreen widget checks."""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """Isolate global UI dependencies and enable the MFG capability fixture."""
        self.temp = tempfile.TemporaryDirectory(prefix='mfg-global-ui-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.mfg_config = self.root/'mfg.json'
        self.profile = {'id': 'game', 'name': 'Game'}
        self.widgets = []
        discovery = patch('gui.mfg_dialog.discover_executables', return_value=[])
        ready = patch('gui.mfg_dialog.runtime_ready', return_value=False)
        installer = patch('gui.mfg_dialog.ensure_runtime')
        self.discovery = discovery.start()
        ready.start()
        self.installer = installer.start()
        patch("feature_flags.get_capabilities", return_value=SimpleNamespace(
            nvidia_mfg=True, scheduler_hints=False, launch_autofocus=False)).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(self._close_widgets)

    def _close_widgets(self):
        """Close widgets and complete workers before deleting temporary paths."""
        for widget in self.widgets:
            widget.close()
        QThreadPool.globalInstance().waitForDone(3000)
        self.app.processEvents()

    def _wait(self, predicate):
        """Process Qt events until a bounded worker condition succeeds."""
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertTrue(predicate(), 'Qt worker did not finish')

    def _tab(self, settings=None):
        """Create a Game Mode tab without requiring any selected profile."""
        tab = GameModeTab(settings if settings is not None else {'games': []},
                          SimpleNamespace(sessions={}))
        self.widgets.append(tab)
        return tab

    def _dialog(self):
        """Load one per-game override dialog against isolated settings."""
        dialog = MfgSetupDialog(self.profile, config_path=self.mfg_config)
        self.widgets.append(dialog)
        self._wait(lambda: not dialog._busy)
        return dialog

    def _exe(self):
        """Create a synthetic Windows PE renderer usable by read-only validation."""
        directory = self.root/'game'
        directory.mkdir(exist_ok=True)
        executable = directory/'Game.exe'
        pe_fixture(executable)
        return executable

    def test_global_option_visible_without_profiles_and_default_off(self):
        """Global automatic MFG is directly visible with an empty profile catalog."""
        tab = self._tab()
        tab.show()
        self.app.processEvents()
        self.assertTrue(tab._mfg_auto.isVisible())
        self.assertFalse(tab._mfg_auto.isChecked())
        self.assertFalse(config.DEFAULT_CONFIG['game_mode']['mfg_auto'])
        self.assertIn('Automatically enable DLSS Multi Frame Generation', tab._mfg_auto.text())
        for explanation in ('Next launch', 'Wine/Proton', 'uncertain', 'anti-cheat', 'Per-game'):
            self.assertIn(explanation, tab._mfg_auto.toolTip())
        self.installer.assert_not_called()

    def test_global_toggle_autosaves_and_reopens_saved_state(self):
        """Toggling global opt-in persists immediately and reopens the saved state."""
        path = self.root/'config.json'
        catalog = deepcopy(config.DEFAULT_CONFIG)
        catalog['game_mode']['defaults_initialized'] = True
        tab = self._tab(catalog['game_mode'])
        with patch.object(config, 'CONFIG_DIR', self.root), patch.object(config, 'CONFIG_FILE', path):
            tab.settings_changed.connect(lambda updated: config.save(dict(catalog, game_mode=updated)))
            tab._mfg_auto.setChecked(True)
            self.assertTrue(catalog['game_mode']['mfg_auto'])
            self.assertTrue(path.exists())
            loaded = config.load()
        self.assertTrue(loaded['game_mode']['mfg_auto'])
        self.assertTrue(self._tab(loaded['game_mode'])._mfg_auto.isChecked())
        self.assertFalse(self.mfg_config.exists())
        self.installer.assert_not_called()

    def test_existing_configuration_migrates_to_off_preserving_choices(self):
        """Loading missing mfg_auto writes its false default and keeps other defaults."""
        path = self.root/'config.json'
        original = deepcopy(config.DEFAULT_CONFIG)
        original['game_mode'].pop('mfg_auto')
        original['game_mode'].update(defaults_initialized=True, wrappers=['mangohud'],
                                     environment=['EXAMPLE=1'], affinity='0-3', focus_game=True)
        path.write_text(json.dumps(original))
        with patch.object(config, 'CONFIG_DIR', self.root), patch.object(config, 'CONFIG_FILE', path):
            loaded = config.load()
        expected = dict(original['game_mode'], mfg_auto=False)
        self.assertEqual(loaded['game_mode'], expected)
        self.assertEqual(json.loads(path.read_text())['game_mode'], expected)

    def test_legacy_false_override_can_reset_to_inherit_without_runtime(self):
        """Disabled remains explicit until inheritance clears it and preserves saved hints."""
        saved = {'enabled': False, 'executable': '/saved/Game.exe', 'dll_name': 'dxgi.dll'}
        update_game_settings('game', saved, self.mfg_config)
        dialog = self._dialog()
        self.assertIs(dialog.mode.currentData(), False)
        update_game_settings('other', {'enabled': False}, self.mfg_config)
        dialog.mode.setCurrentIndex(0)
        dialog._save()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        actual = get_game_settings('game', self.mfg_config)
        self.assertIsNone(actual.get('enabled'))
        self.assertEqual(actual['executable'], saved['executable'])
        self.assertEqual(actual['dll_name'], 'dxgi.dll')
        self.assertEqual(get_game_settings('other', self.mfg_config), {'enabled': False})
        self.installer.assert_not_called()
        self.assertIsNone(self._dialog().mode.currentData())

    def test_inherit_needs_no_executable_and_ignores_discovered_hint(self):
        """Inheritance saves without setup and discovery suggestions remain unsaved."""
        self.discovery.return_value = [ExecutableCandidate(self._exe(), 'renderer', True)]
        dialog = self._dialog()
        self.assertIsNone(dialog.mode.currentData())
        self.assertIsNotNone(dialog.executable.currentData())
        dialog._save()
        saved = get_game_settings('game', self.mfg_config)
        self.assertIsNone(saved.get('enabled'))
        self.assertNotIn('executable', saved)
        self.assertNotIn('dll_name', saved)
        self.installer.assert_not_called()

    def test_inherit_empty_mapping_saves_without_executable(self):
        """A profile with no candidates can follow global policy immediately."""
        dialog = self._dialog()
        self.assertIsNone(dialog.executable.currentData())
        dialog._save()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertIsNone(get_game_settings('game', self.mfg_config).get('enabled'))
        self.installer.assert_not_called()

    def test_inherit_explicit_hint_validates_without_runtime(self):
        """Optional inherited hints save after PE/name validation without installation."""
        executable = self._exe()
        dialog = self._dialog()
        with patch('gui.mfg_dialog.QFileDialog.getOpenFileName', return_value=(str(executable), '')):
            dialog._browse()
        dialog.proxy.setCurrentIndex(dialog.proxy.findData('dxgi.dll'))
        dialog.proxy.activated.emit(dialog.proxy.currentIndex())
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        saved = get_game_settings('game', self.mfg_config)
        self.assertEqual(saved['executable'], str(executable))
        self.assertEqual(saved['dll_name'], 'dxgi.dll')
        self.assertIsNone(saved.get('enabled'))
        self.installer.assert_not_called()
        self.assertFalse((executable.parent/'dxgi.dll').exists())

    def test_inherited_explicit_candidate_checks_collision_without_runtime(self):
        """An explicitly chosen discovered path uses shared proxy collision validation."""
        executable = self._exe()
        (executable.parent/'version.dll').write_text('existing mod')
        (executable.parent/'winmm.dll').write_text('existing mod')
        self.discovery.return_value = [ExecutableCandidate(executable, 'uncertain', False)]
        dialog = self._dialog()
        dialog.executable.setCurrentIndex(1)
        dialog.executable.activated.emit(1)
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertIn('no free supported', dialog.status.text())
        self.assertFalse(self.mfg_config.exists())
        self.installer.assert_not_called()

    def test_inherited_native_hint_fails_without_installation(self):
        """An explicit inherited executable still requires Windows PE validation."""
        executable = self.root/'native'
        executable.write_bytes(b'\x7fELF')
        dialog = self._dialog()
        with patch('gui.mfg_dialog.QFileDialog.getOpenFileName', return_value=(str(executable), '')):
            dialog._browse()
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertIn('Windows', dialog.status.text())
        self.assertFalse(self.mfg_config.exists())
        self.installer.assert_not_called()

    def test_enabled_override_can_return_to_inherit_without_revalidation(self):
        """An explicit enabled mapping can clear its override without a present game file."""
        update_game_settings('game', {'enabled': True, 'executable': '/missing/Game.exe'},
                             self.mfg_config)
        dialog = self._dialog()
        self.assertIs(dialog.mode.currentData(), True)
        dialog.mode.setCurrentIndex(0)
        dialog._save()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
        self.assertIsNone(get_game_settings('game', self.mfg_config).get('enabled'))
        self.installer.assert_not_called()


if __name__ == '__main__':
    unittest.main()
