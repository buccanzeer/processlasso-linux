"""Startup priority behavior for the processlasso-linux application itself."""
from __future__ import annotations

import unittest
from unittest import mock

import main
import app_identity


class MainStartupTests(unittest.TestCase):
    def test_public_process_and_command_names(self):
        self.assertEqual(app_identity.PROCESS_NAME, "processlasso-linux")
        self.assertEqual(app_identity.APP_COMMAND, "processlasso-linux")
        self.assertEqual(app_identity.GAME_COMMAND, "processlasso-linux-game")

    def test_minimized_flag_is_forwarded_without_changing_saved_preferences(self):
        for argv, minimized in [(["processlasso-linux"], False),
                                (["processlasso-linux", "--minimized"], True)]:
            with self.subTest(argv=argv), \
                 mock.patch.object(main.sys, "argv", argv), \
                 mock.patch.object(main, "_set_process_name"), \
                 mock.patch.object(main, "_apply_startup_nice"), \
                 mock.patch.object(main, "QApplication") as app, \
                 mock.patch.object(main.config, "load"), \
                 mock.patch.object(main.config, "save") as save, \
                 mock.patch.object(main, "daemon_mode_configured", return_value=False), \
                 mock.patch("gui.main_window.MainWindow") as window:
                app.return_value.exec.return_value = 0
                with self.assertRaises(SystemExit):
                    main.main()
                window.assert_called_once_with(app.return_value, start_minimized=minimized)
                save.assert_not_called()

    @mock.patch("main.os.getpid", return_value=4321)
    @mock.patch("main.utils.set_nice", return_value=True)
    def test_startup_nice_is_applied_once_without_rule_suppression(
        self, set_nice, _pid
    ):
        self.assertTrue(main._apply_startup_nice())
        set_nice.assert_called_once_with(4321, main.STARTUP_NICE)


if __name__ == "__main__":
    unittest.main()
