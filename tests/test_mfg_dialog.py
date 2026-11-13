"""Check MFG setup selection, validation, persistence, and cancellation (MFGUI)."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
from PyQt6 import sip
from PyQt6.QtCore import QItemSelectionModel, QPoint, QThreadPool
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QDialog, QDialogButtonBox

from gui.mfg_dialog import MfgSetupDialog
from gui.game_mode_tab import GameModeTab
from mfg_discovery import ExecutableCandidate
from mfg_game import get_game_settings, update_game_settings
from test_mfg_game import pe_fixture


class MfgDialogTests(unittest.TestCase):
    """Exercise offscreen Qt worker flows with isolated settings and mocked runtime."""

    @classmethod
    def setUpClass(cls):
        """Reuse the process Qt application for offscreen tests."""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """Create isolated profile and runtime fixtures with supported MFG."""
        self.temp = tempfile.TemporaryDirectory(prefix='mfg-ui-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        game_dir = self.root/'game'
        game_dir.mkdir()
        self.exe = game_dir/'Game.exe'
        pe_fixture(self.exe)
        self.dll = self.root/'MFGUnlocker.dll'
        self.dll.write_bytes(b'fixture runtime')
        self.config = self.root/'mfg.json'
        self.profile = {'id': 'selected', 'name': 'Game', 'source_aliases': ['steam:42']}
        self.dialogs = []
        self.discovery = patch('gui.mfg_dialog.discover_executables', return_value=[]).start()
        self.ready = patch('gui.mfg_dialog.runtime_ready', return_value=False).start()
        self.install = patch('gui.mfg_dialog.ensure_runtime', return_value=self.dll).start()
        patch("feature_flags.get_capabilities", return_value=SimpleNamespace(
            nvidia_mfg=True, scheduler_hints=False, launch_autofocus=False)).start()
        self.addCleanup(patch.stopall)
        self.addCleanup(self._cleanup_dialogs)

    def _cleanup_dialogs(self):
        """Reject open dialogs and drain worker tasks before removing fixtures."""
        for dialog in self.dialogs:
            dialog.reject()
        QThreadPool.globalInstance().waitForDone(3000)
        self.app.processEvents()

    def _wait(self, predicate):
        """Process Qt events until ``predicate`` succeeds or the test deadline expires."""
        deadline = time.monotonic() + 3
        while not predicate() and time.monotonic() < deadline:
            QTest.qWait(5)
        self.assertTrue(predicate(), 'Qt worker did not complete')

    def _dialog(self, wait=True):
        """Construct a dialog for the fixture profile and optional wait for detection."""
        dialog = MfgSetupDialog(self.profile, config_path=self.config)
        self.dialogs.append(dialog)
        if wait:
            self._wait(lambda: not dialog._busy)
        return dialog

    def _candidate(self, automatic=True, name=None):
        """Build a candidate fixture with the requested automatic eligibility."""
        return ExecutableCandidate(self.exe if name is None else self.root/name,
                                   'fixture rendering executable', automatic)

    def test_wrapped_status_and_themed_rows_do_not_overlap(self):
        """Constrained resizing and worker status text preserve themed row heights."""
        from windows_theme import WINDOWS_DARK_THEME

        original = self.app.styleSheet()
        self.addCleanup(self.app.setStyleSheet, original)
        for size in (12, 16, 20):
            with self.subTest(font_size=size):
                self.app.setStyleSheet(WINDOWS_DARK_THEME.replace(
                    'font-size: 12px;', f'font-size: {size}px;'))
                dialog = self._dialog()
                dialog.show()
                self.app.processEvents()
                dialog.resize(640, 100)
                self.app.processEvents()
                dialog.status.setText('Choose an executable explicitly. ' * 20)
                self.app.processEvents()
                widgets = (dialog.mode, dialog.executable, dialog.proxy,
                           dialog.status, dialog.buttons)
                for upper, lower in zip(widgets, widgets[1:]):
                    bottom = upper.mapTo(dialog, QPoint()).y() + upper.height()
                    self.assertLessEqual(bottom, lower.mapTo(dialog, QPoint()).y())
                for widget in widgets[:3]:
                    self.assertGreaterEqual(widget.height(), widget.minimumSizeHint().height())
                dialog.reject()

    def test_single_automatic_snapshot_and_enabled_roundtrip(self):
        """One certain candidate is selected and enabled Save validates without deployment."""
        self.discovery.return_value = [self._candidate()]
        dialog = self._dialog()
        self.profile['id'] = 'changed-after-open'
        self.assertEqual(dialog.executable.currentData(), str(self.exe))
        dialog.mode.setCurrentIndex(1)
        dialog._save()
        self._wait(lambda: dialog.result() == QDialog.DialogCode.Accepted)
        self.assertEqual(get_game_settings('selected', self.config),
                         {'enabled': True, 'executable': str(self.exe), 'deployment_method': 'symlink'})
        self.assertFalse((self.exe.parent/'version.dll').exists())
        self.install.assert_called_once_with()
        reopened = MfgSetupDialog({'id': 'selected'}, config_path=self.config)
        self.dialogs.append(reopened)
        self._wait(lambda: not reopened._busy)
        self.assertTrue(reopened.mode.currentData() is True)
        self.assertEqual(reopened.executable.currentData(), str(self.exe))

    def test_deployment_method_roundtrip_all_modes_and_cancel(self):
        """Both deployment methods survive every mode; Cancel saves nothing (PLL-MFG-010)."""
        self.discovery.return_value = [self._candidate()]
        for method in ('copy', 'symlink'):
            for mode in (True, None, False):
                with self.subTest(method=method, mode=mode):
                    dialog = self._dialog()
                    dialog.deployment_method.setCurrentIndex(dialog.deployment_method.findData(method))
                    dialog.mode.setCurrentIndex(dialog.mode.findData(mode))
                    dialog._save()
                    self._wait(lambda: dialog.result() == QDialog.DialogCode.Accepted)
                    saved = get_game_settings('selected', self.config)
                    self.assertEqual(saved['deployment_method'], method)
                    self.assertIs(saved['enabled'], mode)
                    reopened = self._dialog()
                    self.assertEqual(reopened.deployment_method.currentData(), method)
                    reopened.deployment_method.setCurrentIndex(1-reopened.deployment_method.currentIndex())
                    reopened.reject()
                    self.assertEqual(get_game_settings('selected', self.config), saved)

    def test_ambiguous_and_uncertain_candidates_require_explicit_choice(self):
        """Multiple paths and a lone uncertain path never become an implicit selection."""
        for candidates in ([self._candidate(), self._candidate(name='Other.exe')],
                           [self._candidate(automatic=False)]):
            with self.subTest(candidates=candidates):
                self.discovery.return_value = candidates
                dialog = self._dialog()
                self.assertIsNone(dialog.executable.currentData())
                dialog.mode.setCurrentIndex(1)
                dialog._save()
                self.assertIn('Choose an executable', dialog.status.text())
                self.assertFalse(self.config.exists())
                dialog.executable.setCurrentIndex(1)
                dialog._save()
                self._wait(lambda: not dialog._busy)
                self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)
                self.config.unlink()

    def test_unique_automatic_candidate_among_uncertain_paths(self):
        """A unique automatic candidate is selected even beside uncertain candidates."""
        self.discovery.return_value = [self._candidate(automatic=False, name='Other.exe'),
                                       self._candidate()]
        dialog = self._dialog()
        self.assertEqual(dialog.executable.currentData(), str(self.exe))

    def test_browse_fallback_and_explicit_proxy(self):
        """No discoveries allow a manually browsed executable and supported override."""
        dialog = self._dialog()
        self.assertIn('No executable', dialog.status.text())
        with patch('gui.mfg_dialog.QFileDialog.getOpenFileName', return_value=(str(self.exe), '')):
            dialog._browse()
        dialog.proxy.setCurrentIndex(dialog.proxy.findData('dxgi.dll'))
        dialog.mode.setCurrentIndex(1)
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertEqual(get_game_settings('selected', self.config)['dll_name'], 'dxgi.dll')

    def test_disable_preserves_saved_paths_and_unrelated_profiles(self):
        """Disabling downloads nothing and merges into fresh profile mappings."""
        saved = {'enabled': True, 'executable': str(self.exe), 'dll_name': 'dxgi.dll'}
        update_game_settings('selected', saved, self.config)
        dialog = self._dialog()
        update_game_settings('other', {'enabled': True, 'executable': '/other/Game.exe'}, self.config)
        dialog.mode.setCurrentIndex(2)
        dialog._save()
        self.assertEqual(get_game_settings('selected', self.config), dict(saved, enabled=False, deployment_method='symlink'))
        self.assertEqual(get_game_settings('other', self.config)['executable'], '/other/Game.exe')
        self.install.assert_not_called()

    def test_enabled_auto_removes_previous_override(self):
        """Saving Auto explicitly clears the selected profile's saved proxy override."""
        update_game_settings('selected', {'enabled': True, 'executable': str(self.exe),
                                         'dll_name': 'dxgi.dll'}, self.config)
        dialog = self._dialog()
        dialog.proxy.setCurrentIndex(0)
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertNotIn('dll_name', get_game_settings('selected', self.config))

    def test_discovery_error_can_retry(self):
        """Discovery failures display an inline error and allow another attempt."""
        self.discovery.side_effect = OSError('scan denied')
        dialog = self._dialog()
        self.assertIn('scan denied', dialog.status.text())
        self.assertTrue(dialog.detect_button.isEnabled())
        self.discovery.side_effect = None
        self.discovery.return_value = [self._candidate()]
        dialog._detect()
        self._wait(lambda: not dialog._busy)
        self.assertEqual(dialog.executable.currentData(), str(self.exe))

    def test_setup_error_native_rejection_and_retry(self):
        """Failed installer and invalid executable leave mappings untouched and allow retry."""
        dialog = self._dialog()
        dialog._select_path(self.exe)
        dialog.mode.setCurrentIndex(1)
        self.install.side_effect = ValueError('checksum mismatch')
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertIn('checksum mismatch', dialog.status.text())
        self.assertFalse(self.config.exists())
        self.install.side_effect = None
        self.exe.write_bytes(b'\x7fELF')
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertIn('Windows', dialog.status.text())
        self.assertFalse(self.config.exists())
        pe_fixture(self.exe)
        dialog._save()
        self._wait(lambda: not dialog._busy)
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted)

    def test_cancel_pending_setup_freezes_inputs_and_never_saves(self):
        """Late worker completion after Cancel cannot enable settings or affect a retry."""
        entered, release = threading.Event(), threading.Event()
        def blocked_runtime():
            """Hold runtime preparation until the test cancels the dialog."""
            entered.set()
            if not release.wait(3):
                raise RuntimeError('test worker timed out')
            return self.dll
        self.install.side_effect = blocked_runtime
        dialog = self._dialog()
        dialog._select_path(self.exe)
        dialog.mode.setCurrentIndex(1)
        dialog._save()
        try:
            self._wait(entered.is_set)
            self.assertFalse(dialog.mode.isEnabled())
            self.assertFalse(dialog.executable.isEnabled())
            self.assertTrue(dialog.buttons.button(QDialogButtonBox.StandardButton.Cancel).isEnabled())
            dialog.reject()
            self.install.side_effect = None
            retry = self._dialog()
            retry._select_path(self.exe)
            retry.mode.setCurrentIndex(1)
            retry.proxy.setCurrentIndex(retry.proxy.findData('dxgi.dll'))
            retry._save()
            self._wait(lambda: not retry._busy)
            self.assertEqual(retry.result(), QDialog.DialogCode.Accepted)
        finally:
            release.set()
        self._wait(lambda: not dialog._workers)
        self.assertEqual(get_game_settings('selected', self.config)['dll_name'], 'dxgi.dll')
        self.assertEqual(dialog.result(), QDialog.DialogCode.Rejected)

    def test_window_close_invalidates_pending_discovery(self):
        """Window-manager close rejects a pending discovery without persistence."""
        entered, release = threading.Event(), threading.Event()
        def blocked_discovery(*args):
            """Hold scanning until the test closes the window."""
            entered.set()
            release.wait(3)
            return [self._candidate()]
        self.discovery.side_effect = blocked_discovery
        dialog = self._dialog(wait=False)
        try:
            self._wait(entered.is_set)
            dialog.close()
        finally:
            release.set()
        self._wait(lambda: not dialog._workers)
        self.assertTrue(dialog._closed)
        self.assertIsNone(dialog.executable.currentData())
        self.assertFalse(self.config.exists())

    def test_destroyed_dialog_leaves_running_worker_safe(self):
        """A running QRunnable finishes after receiver destruction without saving settings."""
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        def blocked_runtime():
            """Retain worker execution across explicit Qt dialog destruction."""
            entered.set()
            try:
                if not release.wait(3):
                    raise RuntimeError('test worker timed out')
                return self.dll
            finally:
                finished.set()
        self.install.side_effect = blocked_runtime
        dialog = self._dialog()
        dialog.mode.setCurrentIndex(1)
        dialog._select_path(self.exe)
        dialog._save()
        try:
            self._wait(entered.is_set)
            dialog.reject()
            self.dialogs.remove(dialog)
            sip.delete(dialog)
        finally:
            release.set()
        self._wait(finished.is_set)
        self.assertTrue(QThreadPool.globalInstance().waitForDone(3000))
        self.app.processEvents()
        self.assertFalse(self.config.exists())

    def test_stale_selection_and_config_errors_do_not_save(self):
        """Changed programmatic selections and malformed config produce inline errors."""
        dialog = self._dialog()
        dialog.mode.setCurrentIndex(1)
        dialog._select_path(self.exe)
        token = dialog._token
        dialog._operation = 'save'
        dialog._work_done(token, ({'enabled': True, 'executable': '/different.exe',
                                  'dll_name': None}, {'enabled': True, 'executable': str(self.exe)}), None)
        self.assertIn('Selection changed', dialog.status.text())
        self.assertFalse(self.config.exists())
        self.config.write_text('{broken json')
        broken = self._dialog()
        self.assertIn('Could not load', broken.status.text())
        self.assertFalse(broken.buttons.button(QDialogButtonBox.StandardButton.Save).isEnabled())
        dialog.mode.setCurrentIndex(2)
        dialog._save()
        self.assertIn('Could not save', dialog.status.text())

    def test_tab_requires_exact_selection_and_filters_session_uuid(self):
        """The tab forwards only one selected profile and its session argv snapshots."""
        profiles = [dict(self.profile), {'id': 'other', 'name': 'Other'}]
        sessions = {str(i): {'token': str(i), 'game_id': game_id, 'game_name': 'Game',
                             'root_pid': i + 1, 'argv': argv}
                    for i, (game_id, argv) in enumerate((('selected', ['/Game.exe']),
                                                        ('other', ['/Other.exe'])))}
        tab = GameModeTab({'games': profiles}, SimpleNamespace(sessions=sessions))
        changed = []
        tab.settings_changed.connect(changed.append)
        with patch('gui.game_mode_tab.MfgSetupDialog') as factory, \
             patch('gui.game_mode_tab.QMessageBox.information') as information:
            tab._setup_selected_mfg()
            information.assert_called_once()
            factory.assert_not_called()
            tab._games.selectRow(0)
            tab._setup_selected_mfg()
            factory.assert_called_once_with(profiles[0], session_argvs=[['/Game.exe']], parent=tab)
            tab._games.selectionModel().select(tab._games.model().index(1, 0),
                QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)
            tab._setup_selected_mfg()
            self.assertEqual(factory.call_count, 1)
        self.assertEqual(changed, [])
        tab.close()


if __name__ == '__main__':
    unittest.main()
