"""Shared desktop startup preserves public names and compatibility arguments."""
import unittest
from unittest import mock

import app_identity
import main


class MainStartupTests(unittest.TestCase):
    """Exercise desktop startup without a Qt event loop or runtime connection."""

    def test_public_process_and_command_names(self):
        """Public executable names stay stable across shared-only startup."""
        self.assertEqual(app_identity.PROCESS_NAME, "processlasso-linux")
        self.assertEqual(app_identity.APP_COMMAND, "processlasso-linux")
        self.assertEqual(app_identity.GAME_COMMAND, "processlasso-linux-game")

    def test_startup_always_uses_shared_desktop(self):
        """Normal and compatibility launches forward minimized state to the shared window."""
        for flags in ([], ["--minimized"], ["--daemon", "--minimized"]):
            with self.subTest(flags=flags), mock.patch.object(main.sys, "argv", ["processlasso-linux", *flags]), mock.patch.object(main, "_set_process_name"), mock.patch.object(main, "QApplication") as app, mock.patch("gui.daemon_window.DaemonWindow") as window:
                app.return_value.exec.return_value = 0
                with self.assertRaises(SystemExit):
                    main.main()
                window.assert_called_once_with(start_minimized="--minimized" in flags)
                app.assert_called_once_with(["processlasso-linux", *(flag for flag in flags if flag != "--daemon")])
