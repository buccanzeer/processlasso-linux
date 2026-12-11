"""Qt desktop for daemon-owned process, hardware, game and settings state."""

from dataclasses import asdict
from functools import lru_cache
import os
import pwd

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QHeaderView, QInputDialog, QLabel, QMainWindow, QMenu, QMessageBox, QStyle,
    QSystemTrayIcon, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from gui.cpu_bars import CpuHistoryWidget
from gui.daemon_bridge import DaemonBridge
from gui.daemon_settings import SharedSettingsEditor
from gui.dialogs import IoNiceDialog
from gui.games_page import GamesPage
from gui.process_rule_actions import ProcessRuleActions
from gui.resource_summary import ResourceSummaryWidget


@lru_cache(maxsize=256)
def _owner_name(uid: int) -> str:
    """Resolve a real UID for display, with a numeric fallback for unknown accounts."""
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OSError):
        return str(uid)


class DaemonWindow(QMainWindow):
    """Display shared state without starting any local process or hardware sampler."""

    def __init__(self, *, start_minimized=False, bridge=None):
        """Build runtime views and independent account/machine editors (PLL-ACCOUNT)."""
        super().__init__()
        self.setWindowTitle("Process Lasso Linux")
        self.resize(840, 600)
        self._bridge = bridge if bridge is not None else DaemonBridge(parent=self)
        self._runtime = None
        self._process_sample = None
        self._own_uid = os.getuid()
        self._selected_processes = {}
        self._connected = False
        self._quitting = False
        self._tray = self._build_tray()
        self.connection_status = QLabel()
        self.process_status = QLabel()
        self.action_status = QLabel()
        self.action_status.setTextFormat(Qt.TextFormat.PlainText)
        self.action_status.hide()
        self.process_rules = ProcessRuleActions(self._bridge, self)
        self.process_rules.status.connect(self._show_action_status)
        self.cpu = CpuHistoryWidget()
        self.resources = ResourceSummaryWidget()
        self.processes = self._table(
            "PID", "Process", "Owner", "Status", "Affinity\nCurrent", "Affinity\nAlways",
            "Nice\nCurrent", "Nice\nAlways", "CPU %", "RAM MiB", "GPU %", "GPU memory MiB",
        )
        self.processes.horizontalHeader().resizeSections(QHeaderView.ResizeMode.ResizeToContents)
        self.processes.setColumnWidth(1, max(128, self.processes.columnWidth(1)))
        self.processes.setColumnWidth(3, max(
            self.processes.columnWidth(3),
            self.processes.fontMetrics().horizontalAdvance("🔥 Game · ⏸ Throttled") + 20,
        ))
        for column, tip in {
            4: "CPU mask observed on the process leader.",
            5: "Saved process-specific CPU affinity rule.",
            6: "Nice priority observed on the process leader.",
            7: "Saved absolute nice value or offset and bounds.",
        }.items():
            self.processes.horizontalHeaderItem(column).setToolTip(tip)
        self.games = self._table("Game", "Owner UID", "Launcher PID")
        self.settings = SharedSettingsEditor(self._bridge)
        self.account_settings = SharedSettingsEditor(self._bridge, scope="account")
        self.processes.setToolTip("Right-click a process owned by your account for actions.")
        self.processes.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.processes.customContextMenuRequested.connect(self._process_menu)
        self.hide_root = QCheckBox("Hide root processes")
        self.hide_root.setChecked(True)
        self.hide_root.toggled.connect(self._show_processes)
        tabs = QTabWidget()
        tabs.addTab(self._panel(self.cpu, self.resources, self.hide_root, self.process_status,
                                self.processes, self.action_status), "Processes")
        self.games_page = GamesPage(self.games, self.account_settings, self)
        tabs.addTab(self.games_page, "Games")
        tabs.addTab(self.settings.probalance_page, "ProBalance")
        tabs.addTab(self.settings, "Settings")
        self.setCentralWidget(self._panel(self.connection_status, tabs))

        self._bridge.status_changed.connect(self._connection_changed)
        self._bridge.runtime_received.connect(self._show_runtime)
        self._bridge.process_signal_result.connect(self._signal_result)
        self._bridge.process_nice_result.connect(self._nice_result)
        self._bridge.process_control_result.connect(self._control_result)
        self._connection_changed("connecting")
        self._bridge.start()
        if not start_minimized:
            self.show()
        elif self._tray is None:
            self.showMinimized()

    def _build_tray(self):
        """Keep the shared desktop reachable while its window is hidden."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        fallback = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        icon = QIcon.fromTheme("utilities-system-monitor", fallback)
        self.setWindowIcon(icon)
        tray = QSystemTrayIcon(icon, self)
        menu = QMenu(self)
        menu.addAction("Show / Hide", self._toggle_window)
        menu.addAction("Quit desktop", self._quit_desktop)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.show()
        return tray

    def _tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_window()

    def _toggle_window(self):
        if self.isVisible() and not self.isMinimized():
            self.hide()
            return
        self.setWindowState(self.windowState() & ~Qt.WindowState.WindowMinimized)
        self.show()
        self.raise_()
        self.activateWindow()

    def _quit_desktop(self):
        self._quitting = True
        self.close()
        QApplication.quit()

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
    def _set_rows(table, rows, selected_pids=None):
        """Refresh table rows while preserving selection and scroll position."""
        # Capture current selection and scroll before any mutation.
        sel = selected_pids
        if sel is None:
            sel = sorted(
                item.data(Qt.ItemDataRole.DisplayRole)
                for item in table.selectedItems()
                if item.column() == 0
            )
        scroll = table.verticalScrollBar().value()

        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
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

        # Restore scroll position.
        table.verticalScrollBar().setValue(scroll)

        # Restore selection by matching PID back to row.
        if sel:
            table.setSortingEnabled(False)
            pids = list(sel)
            for pid in pids:
                it = table.findItems(pid, Qt.MatchFlag.MatchExactly, column=0)
                if it:
                    table.selectRow(it[0].row())
            table.setSortingEnabled(True)

    def _connection_changed(self, status):
        self._connected = status == "connected"
        if not self._connected:
            self.games_page.mark_disconnected()
        self.connection_status.setText({
            "connecting": "Connecting to the shared daemon…",
            "connected": "Connected to the shared daemon",
            "disconnected": "Daemon disconnected. Displayed readings may be out of date.",
            "stopped": "Daemon connection closed",
        }[status])
        if self._tray is not None:
            self._tray.setToolTip(f"Process Lasso Linux — {self.connection_status.text()}")

    def _show_runtime(self, frame):
        if self._runtime is not None and frame.instance != self._runtime:
            self.cpu.clear_history()
        self._runtime = frame.instance
        self._process_sample = frame.processes
        self._selected_processes = {
            p.pid: p for p in frame.processes or () if self._own_uid != 0 and p.uids == (self._own_uid,) * 4
        }
        self._show_processes()
        hardware = frame.hardware
        cpu = [value for value in (hardware.cpu_percent or ()) if value is not None] if hardware else []
        if cpu:
            self.cpu.update_cpu(cpu)
        else:
            self.cpu.clear_history()
        if self._tray is not None and self._connected:
            summary = f"CPU avg {sum(cpu) / len(cpu):.0f}%" if cpu else "CPU sample unavailable"
            self._tray.setToolTip(f"Process Lasso Linux — {summary}")
        self.resources.update_snapshot({
            "ram": asdict(hardware.ram) if hardware and hardware.ram else {},
            "gpus": [asdict(gpu) for gpu in hardware.gpus or ()] if hardware else [],
        })
        self._set_rows(self.games, [(g.name, str(g.owner_uid), g.root_pid) for g in frame.games])
        self.games_page.update_status(frame)

    def _show_processes(self):
        """Apply the desktop filter to the latest process sample."""
        sample = self._process_sample
        if sample is None:
            self.process_status.setText("Process sample unavailable")
            self._set_rows(self.processes, [])
            return

        visible = [p for p in sample if p.uids[0] != 0] if self.hide_root.isChecked() else sample
        count = str(len(visible))
        if len(visible) != len(sample):
            count += f" of {len(sample)}"
        self.process_status.setText(f"{count} processes")
        self._set_rows(self.processes, [
            (
                p.pid, p.name or p.comm, _owner_name(p.uids[0]),
                self._process_badges(p),
                p.current_affinity or "—", p.always_affinity or "—",
                p.nice, self._nice_policy_value(p.always_nice),
                round(p.cpu_percent, 1), round(p.mem_rss / 2**20, 1),
                "—" if p.gpu_percent is None else round(p.gpu_percent, 1),
                "—" if p.gpu_memory_used is None else round(p.gpu_memory_used / 2**20, 1),
            )
            for p in visible
        ])

    @staticmethod
    def _process_badges(process):
        """Show concurrent game and observed ProBalance states on the same row."""
        badges = []
        if process.in_game:
            badges.append("🔥 Game")
        if process.probalance_status in ("throttled", "restoring"):
            badges.append("⏸ Throttled")
        return " · ".join(badges) or "—"

    @staticmethod
    def _nice_policy_value(policy):
        """Display the saved absolute value or offset and its limits."""
        if policy is None:
            return "—"
        if policy.kind == "absolute":
            return policy.value
        return f"{policy.value:+d} [{policy.floor}, {policy.ceiling}]"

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
        menu.addSeparator()
        self.process_rules.add_to_menu(menu, process)
        menu.addSeparator()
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
        self._show_action_status(message if submitted else "The daemon is disconnected or handling another request.")

    def _show_action_status(self, message):
        """Display the result of an action started from the Processes screen."""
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
        if self._tray is not None:
            if not self._quitting and QSystemTrayIcon.isSystemTrayAvailable():
                self.hide()
                event.ignore()
                return
            self._tray.hide()
        self._bridge.stop()
        super().closeEvent(event)
