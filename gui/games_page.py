"""Combined Games page with account settings above active session feedback.

Boundaries:
    The page owns visibility-aware arrival feedback for the supplied session
    table and keeps the last verified session IDs as its comparison baseline.
"""

from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtWidgets import QHeaderView, QLabel, QSplitter, QVBoxLayout, QWidget


class GamesPage(QWidget):
    """Arrange account settings above sessions and manage their arrival feedback."""

    def __init__(self, session_table, account_settings, parent=None):
        """Place account settings first and sessions below; initialize an empty ID baseline."""
        super().__init__(parent)
        self.session_table = session_table
        header = session_table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in range(1, session_table.columnCount()):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.game_status = QLabel()
        self.scheduler_status = QLabel()
        self.sessions_panel = QWidget()
        self.sessions_panel.setObjectName("gameSessions")
        sessions = QVBoxLayout(self.sessions_panel)
        sessions.addWidget(self.game_status)
        sessions.addWidget(self.scheduler_status)
        sessions.addWidget(session_table)
        self.sessions_panel.setMinimumHeight(150)
        self.splitter = QSplitter(Qt.Orientation.Vertical)
        self.splitter.addWidget(account_settings)
        self.splitter.addWidget(self.sessions_panel)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([360, 240])
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.splitter)
        self._active_ids = set()
        self._pending_ids = set()
        self._flashing_ids = set()
        self._verified = False
        self._watched_window = None
        self._flash_timer = QTimer(self)
        self._flash_timer.setSingleShot(True)
        self._flash_timer.setInterval(1200)
        self._flash_timer.timeout.connect(self._finish_flash)

    def update_status(self, frame):
        """Render a runtime frame and compare IDs only when its game list is verified.

        Unverified frames leave the last verified ID baseline intact. Verified
        frames queue newly observed IDs until they remain active and the page is
        visible; IDs consumed by a displayed pulse are not queued again.
        """
        count = len(frame.games)
        if not frame.games_verified:
            text = "Game status could not be verified"
        elif count:
            text = f"● Game Mode enabled — {count} active session{'s' if count != 1 else ''}"
        else:
            text = "No active game sessions"
        self.game_status.setText(text)
        mode = frame.scheduler.observed_preference if frame.scheduler else None
        state = frame.scheduler.state.replace("_", " ") if frame.scheduler else "unavailable"
        self.scheduler_status.setText(f"Scheduler {state} · Observed preference {mode or 'unknown'}")
        if not frame.games_verified:
            self.mark_disconnected()
            return
        self.game_status.setStyleSheet("color: #61e68f;" if count else "")
        self._verified = True
        ids = {game.id for game in frame.games}
        self._pending_ids.intersection_update(ids)
        self._pending_ids.update(ids - self._active_ids)
        self._active_ids = ids
        self._flashing_ids.intersection_update(self._active_ids)
        if self._flash_timer.isActive() and not self._flashing_ids:
            self._finish_flash()
        self._maybe_flash()

    def mark_disconnected(self):
        """Suspend feedback until verified data arrives, retaining the last ID baseline."""
        self._verified = False
        self.game_status.setStyleSheet("")
        self._finish_flash()

    def _maybe_flash(self):
        """Display queued arrivals that remain active while the page can be seen.

        The temporary pulse styles the session table and its containing panel;
        the single-shot timer clears both after the display interval.
        """
        if not self._verified or not self.isVisible() or self.window().isMinimized():
            return
        arrivals = self._pending_ids & self._active_ids
        if not arrivals:
            return
        self._pending_ids.clear()
        self._flashing_ids.update(arrivals)
        self.session_table.setStyleSheet("QTableWidget { border: 2px solid #22ff66; }")
        self.sessions_panel.setStyleSheet(
            "QWidget#gameSessions { background-color: rgba(34, 255, 102, 20); }"
        )
        self._flash_timer.start()

    def _finish_flash(self):
        """Clear the timer, displayed IDs, and temporary table and panel styles."""
        self._flash_timer.stop()
        self._flashing_ids.clear()
        self.sessions_panel.setStyleSheet("")
        self.session_table.setStyleSheet("")

    def showEvent(self, event):
        """Watch the current top-level window and defer replay until Qt shows children."""
        super().showEvent(event)
        window = self.window()
        if self._watched_window is not window:
            if self._watched_window is not None:
                self._watched_window.removeEventFilter(self)
            self._watched_window = window
            window.installEventFilter(self)
        QTimer.singleShot(0, self._maybe_flash)

    def hideEvent(self, event):
        """End a displayed flash while a tab or window is hidden."""
        self._finish_flash()
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        """Handle minimize/restore even when Qt keeps the page logically visible."""
        if watched is self._watched_window and event.type() in (
                QEvent.Type.WindowStateChange, QEvent.Type.Show):
            if watched.isMinimized():
                self._finish_flash()
            else:
                QTimer.singleShot(0, self._maybe_flash)
        return super().eventFilter(watched, event)
