"""Check interactive migration with a read-only legacy source and revisioned commits."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from daemon_client import DaemonProtocolError, SettingsConflict, SettingsSnapshot
from processlasso_linux_settings import main, migrate, read_legacy_config


class MigrationCliTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pll-migrate-test-")))
        self.path = self.base / "config.json"
        self.original = json.dumps({
            "version": 3,
            "features": {"scheduler_hints": False},
            "monitor": {"display_refresh_interval_ms": 600},
            "game_mode": {"environment": ["PRIVATE_TOKEN=private-fixture"]},
            "ui": {"start_minimized": True},
        }).encode()
        self.path.write_bytes(self.original)
        self.client = Mock()
        self.client.get_settings.return_value = SettingsSnapshot(7, {
            "features": {"scheduler_hints": True, "launch_autofocus": True},
        })
        self.output = StringIO()
        self.errors = StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.errors))

    def interact(self, answers):
        with (
            patch("sys.stdin.isatty", return_value=True),
            patch.object(self.output, "isatty", return_value=True),
            patch("builtins.input", side_effect=answers),
        ):
            return migrate(self.path, client=self.client)

    def test_preview_shows_conflicts_and_preserves_local_and_shared_state(self):
        self.assertEqual(migrate(self.path, preview=True, client=self.client), 0)
        shown = self.output.getvalue()
        self.assertIn("scheduler_hints", shown)
        self.assertIn('"interval_ms": 600', shown)
        self.assertNotIn("private-fixture", shown)
        self.client.patch_settings.assert_not_called()
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_use_local_choice_saves_one_patch_at_known_revision(self):
        self.client.patch_settings.return_value = SettingsSnapshot(8, {})
        self.assertEqual(self.interact(["l", "apply"]), 0)
        self.client.patch_settings.assert_called_once_with(7, {
            "features": {"scheduler_hints": False, "launch_autofocus": True},
            "monitor": {"interval_ms": 600},
        })
        self.assertIn("revision 8", self.output.getvalue())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_keep_shared_does_not_retry_when_revision_conflicts(self):
        self.client.patch_settings.side_effect = SettingsConflict(SettingsSnapshot(8, {}))
        self.assertEqual(self.interact(["k", "apply"]), 1)
        self.client.patch_settings.assert_called_once_with(7, {"monitor": {"interval_ms": 600}})
        self.client.get_settings.assert_called_once_with()
        self.assertIn("advanced to revision 8", self.errors.getvalue())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_uncertain_save_reports_outcome_and_stops_without_retry(self):
        self.client.patch_settings.side_effect = DaemonProtocolError("incomplete reply")
        self.assertEqual(self.interact(["k", "apply"]), 1)
        self.client.patch_settings.assert_called_once_with(7, {"monitor": {"interval_ms": 600}})
        self.client.get_settings.assert_called_once_with()
        self.assertIn("Could not confirm the save", self.errors.getvalue())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_apply_requires_confirmation_in_an_interactive_terminal(self):
        with self.assertRaisesRegex(ValueError, "terminal"):
            migrate(self.path, client=self.client)
        self.client.get_settings.assert_not_called()
        self.assertEqual(self.interact(["l", "yes"]), 0)
        self.client.patch_settings.assert_not_called()

    def test_show_returns_the_committed_catalog_for_local_relinking(self):
        with patch("processlasso_linux_settings.DaemonClient", return_value=self.client):
            self.assertEqual(main(["show"]), 0)
        self.assertEqual(json.loads(self.output.getvalue()), self.client.get_settings.return_value.settings)
        self.client.patch_settings.assert_not_called()

    def test_invalid_legacy_file_is_rejected_without_reading_legacy_defaults(self):
        broken = self.base / "broken.json"
        broken.write_text("[]")
        with self.assertRaisesRegex(ValueError, "JSON object"):
            read_legacy_config(broken)
        with self.assertRaises(FileNotFoundError):
            read_legacy_config(self.base / "absent.json")
        self.assertFalse((self.base / "absent.json").exists())
