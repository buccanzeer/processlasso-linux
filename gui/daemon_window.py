"""Qt desktop for daemon-owned process, hardware, game and settings state."""

from dataclasses import asdict

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QLabel, QMainWindow, QTabWidget, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from gui.cpu_bars import CpuHistoryWidget
from gui.daemon_bridge import DaemonBridge
from gui.daemon_settings import SharedSettingsEditor
from gui.resource_summary import ResourceSummaryWidget


class DaemonWindow(QMainWindow):
    """Display shared state without starting any local process or hardware sampler."""

    def __init__(self, *, start_minimized=False, bridge=None):
        super().__init__()
        self.setWindowTitle("Process Lasso Linux")
        self.resize(840, 600)
        self._bridge = bridge if bridge is not None else DaemonBridge(parent=self)
        self._runtime = None
        self.connection_status = QLabel()
        self.process_status = QLabel()
        self.game_status = QLabel()
        self.scheduler_status = QLabel()
        self.cpu = CpuHistoryWidget()
        self.resources = ResourceSummaryWidget()
        self.processes = self._table("PID", "Process", "UID", "CPU %", "RAM MiB", "Nice")
        self.games = self._table("Game", "Owner UID", "Launcher PID")
        self.settings = SharedSettingsEditor(self._bridge)
        tabs = QTabWidget()
        tabs.addTab(self._panel(self.cpu, self.resources, self.process_status, self.processes),
                    "Processes")
        tabs.addTab(self._panel(self.game_status, self.scheduler_status, self.games), "Games")
        tabs.addTab(self.settings, "Shared settings")
        self.setCentralWidget(self._panel(self.connection_status, tabs))

        self._bridge.status_changed.connect(self._connection_changed)
        self._bridge.runtime_received.connect(self._show_runtime)
        self._connection_changed("connecting")
        self._bridge.start()
        if start_minimized:
            self.showMinimized()
        else:
            self.show()

    @staticmethod
    def _table(*columns):
        table = QTableWidget(0, len(columns))
        table.setHorizontalHeaderLabels(columns)
        table.setAlternatingRowColors(True)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSortingEnabled(True)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setStretchLastSection(True)
        return table

    @staticmethod
    def _panel(*widgets):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        for widget in widgets:
            layout.addWidget(widget)
        return panel

    @staticmethod
    def _set_rows(table, rows):
        table.setSortingEnabled(False)
        table.setRowCount(len(rows))
        for row, values in enumerate(rows):
            for col, value in enumerate(values):
                existing = table.item(row, col)
                if existing is None:
                    existing = QTableWidgetItem()
                    table.setItem(row, col, existing)
                existing.setData(Qt.ItemDataRole.DisplayRole, value)
        table.setSortingEnabled(True)

    def _connection_changed(self, status):
        self.connection_status.setText({
            "connecting": "Connecting to the shared daemon…",
            "connected": "Connected to the shared daemon",
            "disconnected": "Daemon disconnected. Displayed readings may be out of date.",
            "stopped": "Daemon connection closed",
        }[status])

    def _show_runtime(self, frame):
        if self._runtime is not None and frame.instance != self._runtime:
            self.cpu.clear_history()
        self._runtime = frame.instance
        if frame.processes is None:
            self.process_status.setText("Process sample unavailable")
        else:
            self.process_status.setText(f"{len(frame.processes)} processes")
        self._set_rows(self.processes, [
            (p.pid, p.comm, str(p.uids[0]), round(p.cpu_percent, 1), round(p.mem_rss / 2**20, 1), p.nice)
            for p in frame.processes or ()
        ])
        hardware = frame.hardware
        cpu = [value for value in (hardware.cpu_percent or ()) if value is not None] if hardware else []
        if cpu:
            self.cpu.update_cpu(cpu)
        else:
            self.cpu.clear_history()
        self.resources.update_snapshot({
            "ram": asdict(hardware.ram) if hardware and hardware.ram else {},
            "gpus": [asdict(gpu) for gpu in hardware.gpus or ()] if hardware else [],
        })
        self.game_status.setText(
            f"{len(frame.games)} active game sessions" if frame.games_verified else
            "Game status could not be verified"
        )
        self._set_rows(self.games, [(g.name, str(g.owner_uid), g.root_pid) for g in frame.games])
        mode = frame.scheduler.observed_preference if frame.scheduler else None
        state = frame.scheduler.state.replace("_", " ") if frame.scheduler else "unavailable"
        self.scheduler_status.setText(f"Scheduler {state} · Observed preference {mode or 'unknown'}")

    def closeEvent(self, event):
        self._bridge.stop()
        super().closeEvent(event)
