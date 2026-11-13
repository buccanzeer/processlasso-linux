"""Check autostart migration while preserving the canonical service.

Boundaries: Tests use a temporary service directory and mocked systemd calls.
"""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from gui.settings_tab import SettingsTab


class AutostartTests(unittest.TestCase):
    """Verify legacy service cleanup leaves the canonical unit installed."""

    def test_enabling_retires_only_legacy_units(self):
        """Enabling canonical autostart removes only previous service identities."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("process-lasso.service", "processlasso.service"):
                (root / name).write_text("legacy")
            tab = Mock()
            tab._autostart_cb.isChecked.return_value = True
            with patch("gui.settings_tab.os.path.expanduser", return_value=directory), \
                 patch("gui.settings_tab.subprocess.run") as run, \
                 patch("gui.settings_tab.QMessageBox.information"), \
                 patch("gui.settings_tab.QMessageBox.warning") as warning:
                SettingsTab._apply_autostart(tab)
            warning.assert_not_called()
            self.assertTrue((root / "processlasso-linux.service").is_file())
            self.assertFalse((root / "processlasso.service").exists())
            self.assertFalse((root / "process-lasso.service").exists())
            disabled = [call.args[0][-1] for call in run.call_args_list
                        if "--now" in call.args[0]]
            self.assertEqual(disabled, ["process-lasso.service", "processlasso.service"])
            self.assertIn("processlasso-linux", (root / "processlasso-linux.service").read_text())
