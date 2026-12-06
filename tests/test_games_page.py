"""Verified arrival and visibility checks for the combined Games view (PLL-GAMES)."""

import os
import unittest
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QHeaderView, QMainWindow, QTableWidget, QTabWidget, QWidget

from daemon_client import DaemonGame, DaemonScheduler, RuntimeSnapshot
from gui.games_page import GamesPage


def frame(*ids, verified=True, instance="daemon"):
    """Create a runtime snapshot with stable public session IDs (PLL-GAMES)."""
    return RuntimeSnapshot(instance, 1, 1, None, games=tuple(
        DaemonGame(session_id, 1000, 45, "Same display name") for session_id in ids
    ), games_verified=verified, scheduler=DaemonScheduler("already_applied", 1, "cache"))


class GamesPageTests(unittest.TestCase):
    """Exercise visible, queued, expired, and uncertain arrival feedback."""

    @classmethod
    def setUpClass(cls):
        """Share the offscreen Qt application across page fixtures."""
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        """Mount the page in real tabs so visibility follows Qt events."""
        self.window = QMainWindow()
        self.tabs = QTabWidget()
        self.tabs.addTab(QWidget(), "Other")
        self.table = QTableWidget(0, 3)
        self.settings = QWidget()
        self.page = GamesPage(self.table, self.settings)
        self.tabs.addTab(self.page, "Games")
        self.window.setCentralWidget(self.tabs)
        self.window.resize(800, 600)
        self.window.show()
        self.app.processEvents()
        self.addCleanup(self.window.close)
        self.addCleanup(self.page._flash_timer.stop)

    def show_games(self):
        """Select Games and drain deferred visibility callbacks."""
        self.tabs.setCurrentWidget(self.page)
        self.app.processEvents()

    def test_layout_and_status_preserve_supplied_widgets(self):
        """Keep the independent account editor above the resizable status/session area."""
        self.show_games()
        self.page.update_status(frame("a"))
        self.assertIs(self.page.splitter.widget(1), self.page.sessions_panel)
        self.assertIs(self.page.splitter.widget(0), self.settings)
        self.assertIs(self.table.parentWidget(), self.page.sessions_panel)
        self.assertFalse(self.page.splitter.childrenCollapsible())
        self.assertGreater(self.page.splitter.sizes()[1], 0)
        self.assertEqual(self.page.game_status.text(), "● Game Mode enabled — 1 active session")
        self.assertEqual(self.page.scheduler_status.text(),
                         "Scheduler already applied · Observed preference cache")
        self.assertEqual(self.page._flash_timer.interval(), 1200)
        self.assertTrue(self.page.sessions_panel.styleSheet())
        self.assertEqual(self.settings.styleSheet(), "")
        self.assertEqual(self.table.horizontalHeader().sectionResizeMode(0),
                         QHeaderView.ResizeMode.Stretch)
        self.assertEqual(self.table.horizontalHeader().sectionResizeMode(1),
                         QHeaderView.ResizeMode.ResizeToContents)
        self.assertIn("#22ff66", self.table.styleSheet())

    def test_repeated_id_does_not_flash_but_distinct_id_restarts_timer(self):
        """Use session identity even when the display names and PIDs match."""
        self.show_games()
        with mock.patch.object(self.page._flash_timer, "start", wraps=self.page._flash_timer.start) as start:
            self.page.update_status(frame("a"))
            self.page.update_status(frame("a"))
            self.assertEqual(start.call_count, 1)
            self.page.update_status(frame("a", "b"))
            self.assertEqual(start.call_count, 2)
        self.page._finish_flash()
        self.page.update_status(frame("a", "b"))
        self.assertFalse(self.page._flash_timer.isActive())

    def test_hidden_arrival_replays_only_when_selected(self):
        """Queue a first detection without selecting Games or focusing its window."""
        self.page.update_status(frame("a"))
        self.assertFalse(self.page._flash_timer.isActive())
        self.assertEqual(self.tabs.currentIndex(), 0)
        self.show_games()
        self.assertTrue(self.page._flash_timer.isActive())
        self.assertEqual(self.page._pending_ids, set())

    def test_hiding_displayed_flash_does_not_replay_it(self):
        """A presented arrival remains consumed after tab, window, or connection changes."""
        self.show_games()
        self.page.update_status(frame("a"))
        self.tabs.setCurrentIndex(0)
        self.show_games()
        self.assertFalse(self.page._flash_timer.isActive())
        self.page.update_status(frame("a", "b"))
        self.page.mark_disconnected()
        self.page.update_status(frame("a", "b"))
        self.assertFalse(self.page._flash_timer.isActive())
        self.page.update_status(frame("a", "b", "c"))
        self.window.showMinimized()
        self.app.processEvents()
        self.window.showNormal()
        self.app.processEvents()
        self.assertFalse(self.page._flash_timer.isActive())

    def test_expired_hidden_arrival_does_not_replay_for_retained_session(self):
        """An old visible session cannot stand in for a departed queued arrival."""
        self.show_games()
        self.page.update_status(frame("old"))
        self.page._finish_flash()
        self.tabs.setCurrentIndex(0)
        self.page.update_status(frame("old", "new"))
        self.page.update_status(frame("old"))
        self.show_games()
        self.assertFalse(self.page._flash_timer.isActive())
        self.assertEqual(self.page.sessions_panel.styleSheet(), "")

    def test_unverified_and_reconnect_preserve_last_verified_baseline(self):
        """Uncertain snapshots and instance changes cannot redetect a retained ID."""
        self.show_games()
        self.page.update_status(frame("a"))
        self.page._finish_flash()
        self.page.mark_disconnected()
        self.assertEqual(self.page.game_status.styleSheet(), "")
        self.page.update_status(frame(verified=False, instance="new"))
        self.assertIn("could not be verified", self.page.game_status.text())
        self.page.update_status(frame("a", instance="new"))
        self.assertFalse(self.page._flash_timer.isActive())
        self.page.update_status(frame())
        self.page.update_status(frame("a"))
        self.assertTrue(self.page._flash_timer.isActive())

    def test_disconnected_queue_waits_for_verified_frame(self):
        """Visibility alone cannot replay stale arrival state after disconnect."""
        self.page.update_status(frame("a"))
        self.page.mark_disconnected()
        self.show_games()
        self.assertFalse(self.page._flash_timer.isActive())
        self.page.update_status(frame("a", verified=False))
        self.assertFalse(self.page._flash_timer.isActive())
        self.page.update_status(frame("a"))
        self.assertTrue(self.page._flash_timer.isActive())

    def test_minimized_arrival_replays_on_restore(self):
        """Handle window state changes without relying on tab visibility alone."""
        self.show_games()
        self.window.showMinimized()
        self.app.processEvents()
        self.page.update_status(frame("a"))
        self.assertFalse(self.page._flash_timer.isActive())
        self.window.showNormal()
        self.app.processEvents()
        self.assertTrue(self.page._flash_timer.isActive())

    def test_departed_flashed_session_cancels_pulse_with_other_session_retained(self):
        """Cancel feedback when its arrival ends even if another game remains active."""
        self.show_games()
        self.page.update_status(frame("old"))
        self.page._finish_flash()
        self.page.update_status(frame("old", "new"))
        self.assertIn("2 active sessions", self.page.game_status.text())
        self.page.update_status(frame("old"))
        self.assertFalse(self.page._flash_timer.isActive())
        self.assertEqual(self.table.styleSheet(), "")

    def test_timer_removes_temporary_style_without_redetecting(self):
        """Exercise the timer signal with a short interval instead of a long wait."""
        self.show_games()
        self.page._flash_timer.setInterval(1)
        self.page.update_status(frame("a"))
        QTest.qWait(20)
        self.assertFalse(self.page._flash_timer.isActive())
        self.assertEqual(self.page.sessions_panel.styleSheet(), "")
        self.page.update_status(frame("a"))
        self.assertFalse(self.page._flash_timer.isActive())


if __name__ == "__main__":
    unittest.main()
