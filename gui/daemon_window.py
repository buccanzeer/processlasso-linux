"""Qt desktop for daemon-owned process, hardware, game and settings state."""

from dataclasses import asdict
import os

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView, QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox, QTabWidget, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from gui.cpu_bars import CpuHistoryWidget
from gui.daemon_bridge import DaemonBridge
from gui.daemon_settings import SharedSettingsEditor
from gui.dialogs import IoNiceDialog
from gui.resource_summary import ResourceSummaryWidget


class DaemonWindow(QMainWindow):
    """Display shared state without starting any local process or hardware sampler."""

    def __init__(self, *, start_minimized=False, bridge=None):
        super().__init__()
        self.setWindowTitle("Process Lasso Linux")
        self.resize(840, 600)
        self._bridge = bridge if bridge is not None else DaemonBridge(parent=self)
        self._runtime = None
        self._own_uid = os.getuid()
        self._selected_processes = {}
        self._connected = False
        self.connection_status = QLabel()
        self.process_status = QLabel()
        self.action_status = QLabel()
        self.action_status.setTextFormat(Qt.TextFormat.PlainText)
        self.action_status.hide()
        self.game_status = QLabel()
        self.scheduler_status = QLabel()
        self.cpu = CpuHistoryWidget()
        self.resources = ResourceSummaryWidget()
        self.processes = self._table("PID", "Process", "UID", "CPU %", "RAM MiB", "Nice", "GPU %", "VRAM MiB", "Planned policy")
        self.games = self._table("Game", "Owner UID", "Launcher PID")
        self.settings = SharedSettingsEditor(self._bridge)
        self.processes.setToolTip("Right-click a process owned by your account for actions.")
        self.processes.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.processes.customContextMenuRequested.connect(self._process_menu)
        tabs = QTabWidget()
        tabs.addTab(self._panel(self.cpu, self.resources, self.process_status, self.processes, self.action_status),
                    "Processes")
        tabs.addTab(self._panel(self.game_status, self.scheduler_status, self.games), "Games")
        tabs.addTab(self.settings, "Shared settings")
        self.setCentralWidget(self._panel(self.connection_status, tabs))

        self._bridge.status_changed.connect(self._connection_changed)
        self._bridge.runtime_received.connect(self._show_runtime)
        self._bridge.process_signal_result.connect(self._signal_result)
        self._bridge.process_nice_result.connect(self._nice_result)
        self._bridge.process_control_result.connect(self._control_result)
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
        self._connected = status == "connected"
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
        self._selected_processes = {
            p.pid: p for p in frame.processes or () if self._own_uid != 0 and p.uids == (self._own_uid,) * 4
        }
        if frame.processes is None:
            self.process_status.setText("Process sample unavailable")
        else:
            self.process_status.setText(f"{len(frame.processes)} processes")
        self._set_rows(self.processes, [
            (
                p.pid, p.name or p.comm, str(p.uids[0]), round(p.cpu_percent, 1), round(p.mem_rss / 2**20, 1), p.nice,
                "—" if p.gpu_percent is None else round(p.gpu_percent, 1),
                "—" if p.gpu_memory_used is None else round(p.gpu_memory_used / 2**20, 1),
                self._policy_text(p.planned_policy),
            )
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

    @staticmethod
    def _policy_text(policy):
        if policy is None:
            return "—"
        parts = []
        if policy.affinity_cpulist is not None:
            parts.append(f"{policy.affinity_kind.capitalize()} CPU {policy.affinity_cpulist}")
        if policy.nice is not None:
            nice = policy.nice
            label = str(nice.value) if nice.kind == "absolute" else f"{nice.value:+d} [{nice.floor}, {nice.ceiling}]"
            parts.append(f"Nice {label}")
        if policy.ionice is not None:
            io_class, level = policy.ionice
            parts.append(f"I/O {io_class}" if level is None else f"I/O {io_class}/{level}")
        return " · ".join(parts)

    def _process_menu(self, point):
        row = self.processes.rowAt(point.y())
        item = self.processes.item(row, 0) if row >= 0 else None
        process = self._selected_processes.get(item.data(Qt.ItemDataRole.DisplayRole)) if item else None
        if process is None or not self._connected:
            return
        # Capture the identity before opening modal menus; the table can refresh while they are open.
        instance = self._runtime
        menu = QMenu(self)
        affinity = menu.addAction("Change current affinity…")
        renice = menu.addAction("Change current nice…")
        ionice = menu.addAction("Change current I/O priority…")
        terminate = menu.addAction("Terminate process…")
        kill = menu.addAction("Force kill process…")
        action = menu.exec(self.processes.viewport().mapToGlobal(point))
        if action is affinity:
            self._request_affinity(instance, process)
        elif action is renice:
            self._request_nice(instance, process)
        elif action is ionice:
            self._request_ionice(instance, process)
        elif action is terminate:
            self._confirm_signal(instance, process, "terminate")
        elif action is kill:
            self._confirm_signal(instance, process, "kill")

    def _request_affinity(self, instance, process):
        cpulist, accepted = QInputDialog.getText(
            self, "Change current affinity", f"CPUs for PID {process.pid} (e.g. 0-3,8)",
        )
        if accepted:
            self._show_action_requested(
                self._bridge.submit_process_affinity(instance, process, cpulist.strip()),
                f"Affinity change requested for PID {process.pid}…",
            )

    def _request_ionice(self, instance, process):
        dialog = IoNiceDialog(parent=self, title_suffix=f"PID {process.pid}")
        if dialog.exec() == IoNiceDialog.DialogCode.Accepted:
            io_class = dialog.get_ionice_class()
            level = dialog.get_ionice_level() if io_class in (1, 2) else 0
            self._show_action_requested(
                self._bridge.submit_process_ionice(instance, process, io_class, level),
                f"I/O priority change requested for PID {process.pid}…",
            )

    def _control_result(self, result):
        message = "Process change verified." if result is None else f"Process change incomplete. {result}"
        self.action_status.setText(message)
        self.action_status.show()

    def _request_nice(self, instance, process):
        nice, accepted = QInputDialog.getInt(
            self, "Change current nice", f"Nice value for PID {process.pid}",
            process.nice, -20, 19,
        )
        if not accepted:
            return
        self._show_action_requested(
            self._bridge.submit_process_nice(instance, process, nice),
            f"Nice change requested for PID {process.pid}…",
        )

    def _show_action_requested(self, submitted, message):
        if not submitted:
            message = "The daemon is disconnected or handling another request."
        self.action_status.setText(message)
        self.action_status.show()

    def _nice_result(self, result):
        message = "Nice change verified." if result is None else f"Nice change incomplete. {result}"
        self.action_status.setText(message)
        self.action_status.show()

    def _confirm_signal(self, instance, process, signal):
        title = "Terminate process" if signal == "terminate" else "Force kill process"
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"{title} {process.comm} (PID {process.pid})?")
        dialog.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if dialog.exec() != QMessageBox.StandardButton.Yes:
            return
        self._show_action_requested(
            self._bridge.submit_process_signal(instance, process, signal),
            f"{title} requested for PID {process.pid}…",
        )

    def _signal_result(self, result):
        message = f"Process signal could not be confirmed. {result}" if result is not None else "Process signal sent."
        self.action_status.setText(message)
        self.action_status.show()

    def closeEvent(self, event):
        self._bridge.stop()
        super().closeEvent(event)
