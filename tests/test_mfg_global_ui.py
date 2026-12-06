"""Per-game MFG inheritance UI checks (GLOBAL-MFG01)."""
from __future__ import annotations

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
from PyQt6.QtWidgets import QApplication, QDialog

from gui.mfg_dialog import MfgSetupDialog
from mfg_discovery import ExecutableCandidate
from mfg_game import get_game_settings, update_game_settings
from test_mfg_game import pe_fixture


class MfgGlobalUiTests(unittest.TestCase):
    """Verify inheritance and explicit overrides without launching or downloading."""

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
