"""Main window: 5-tab layout + system tray integration."""
from __future__ import annotations

from datetime import datetime

from PyQt6.QtWidgets import (
    QMainWindow, QTabWidget, QWidget, QVBoxLayout, QHBoxLayout,
    QTextEdit, QSystemTrayIcon, QMenu, QApplication,
    QLineEdit, QLabel, QPushButton, QCheckBox, QComboBox, QScrollArea, QFrame,
)
from PyQt6.QtCore import Qt, QTimer, pyqtSlot
from PyQt6.QtGui import QIcon, QAction, QCloseEvent, QKeySequence, QShortcut

import config as cfg_module
from rules import RuleEngine
from probalance import ProBalance
from monitor import MonitorThread
from gui.process_table import ProcessTable
from gui.probalance_tab import ProBalanceTab
from gui.settings_tab import SettingsTab
from gui.cpu_bars import CpuBarsWidget, CpuHistoryWidget
from gui.resource_summary import ResourceSummaryWidget
from gui.game_mode_tab import GameModeTab
from game_mode import GameIPCServer, GameSessionManager


def _window_size_for_available(width: int, height: int) -> tuple[int, int]:
    """Return the usual startup size, capped to the available workspace."""
    preferred_width = max(1000, min(1500, int(width * 0.82)))
    preferred_height = max(700, min(1050, int(height * 0.84)))
    return min(width, preferred_width), min(height, preferred_height)


class MainWindow(QMainWindow):
    def __init__(self, app: QApplication, *, start_minimized: bool = False):
        super().__init__()
        self._app = app
        self._config = cfg_module.load()
        self._rule_engine = RuleEngine()
        self._rule_engine.load_policies(self._config.get("process_policies", []))
        self._probalance = ProBalance(self._config.get("probalance", {}))
        self._game_sessions = GameSessionManager(
            self._config, save_callback=lambda: cfg_module.save(self._config)
        )

        self.setWindowTitle("processlasso-linux")

        # Keep the normal startup size, but allow small or unusually shaped
        # displays to constrain both the initial and minimum window sizes.
        screen = QApplication.primaryScreen()
        if screen:
            avail = screen.availableGeometry()
            w, h = _window_size_for_available(avail.width(), avail.height())
            self.setMinimumSize(min(860, w), min(620, h))
        else:
            w, h = 1100, 820
            self.setMinimumSize(860, 620)
        self.resize(w, h)

        # Use the same scalable themed icon as the tray.  The desktop shell can
        # request a larger pixmap for the window switcher, dock, and taskbar.
        _icon = QIcon.fromTheme("utilities-system-monitor")
        if not _icon.isNull():
            self.setWindowIcon(_icon)
            self._app.setWindowIcon(_icon)

        self._build_ui()
        self._build_tray()
        self._start_monitor()
        self._game_ipc = GameIPCServer(self._game_sessions)
        self._game_ipc.start()

        if start_minimized or self._config.get("ui", {}).get("start_minimized", False):
            self.hide()
        else:
            self.show()

    def _build_ui(self):
        """Assemble the application tabs and their signal connections.

        Settings is hosted in a resizable scroll area so optional hardware
        controls remain reachable on shorter displays (PLL-FLAGS-001).
        """
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(4, 4, 4, 4)

        self._tabs = QTabWidget()
        layout.addWidget(self._tabs)

        # Tab 1: Processes (history + bars + filter + process table)
        proc_container = QWidget()
        proc_layout = QVBoxLayout(proc_container)
        proc_layout.setContentsMargins(0, 0, 0, 0)
        proc_layout.setSpacing(4)

        self._cpu_history = CpuHistoryWidget()
        proc_layout.addWidget(self._cpu_history)

        self._cpu_bars = CpuBarsWidget()
        cpu_scroll = QScrollArea()
        cpu_scroll.setWidgetResizable(True)
        cpu_scroll.setFrameShape(QFrame.Shape.NoFrame)
        cpu_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        cpu_scroll.setMinimumHeight(110)
        cpu_scroll.setMaximumHeight(230)
        cpu_scroll.setWidget(self._cpu_bars)
        proc_layout.addWidget(cpu_scroll)

        self._resources = ResourceSummaryWidget()
        proc_layout.addWidget(self._resources)

        # Filter row
        filter_row = QHBoxLayout()
        filter_row.addWidget(QLabel("Filter:"))
        self._proc_filter = QLineEdit()
        self._proc_filter.setPlaceholderText("Process name or PID…")
        self._proc_filter.setClearButtonEnabled(True)
        filter_row.addWidget(self._proc_filter)
        filter_row.addWidget(QLabel("User:"))
        self._user_filter = QComboBox()
        self._user_filter.addItem("All users", "")
        self._user_filter.setMinimumContentsLength(12)
        filter_row.addWidget(self._user_filter)
        self._show_root = QCheckBox("Show root processes")
        self._show_root.setChecked(False)
        filter_row.addWidget(self._show_root)
        filter_row.addStretch()
        proc_layout.addLayout(filter_row)

        self._proc_table = ProcessTable(
            rule_engine=self._rule_engine,
            log_callback=self._append_log,
        )
        self._proc_table.persistent_policy_changed.connect(self._on_policies_changed)
        self._proc_table.policy_value_manually_changed.connect(
            self._on_policy_value_manual_change
        )
        self._proc_table.probalance_exclude_requested.connect(
            self._on_probalance_exclude_requested
        )
        self._proc_table.probalance_include_requested.connect(
            self._on_probalance_include_requested
        )
        self._proc_table.update_probalance_exemptions(
            self._config.get("probalance", {}).get("exempt_patterns", [])
        )
        self._proc_filter.textChanged.connect(self._proc_table.set_filter)
        self._user_filter.currentIndexChanged.connect(self._on_user_filter_changed)
        self._show_root.toggled.connect(
            lambda show: self._proc_table.set_hide_root(not show)
        )
        self._proc_table.available_users_changed.connect(self._update_user_filter)
        proc_layout.addWidget(self._proc_table)

        # Ctrl+F shortcut to focus filter
        _shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        _shortcut.activated.connect(lambda: (
            self._tabs.setCurrentIndex(0),
            self._proc_filter.setFocus(),
            self._proc_filter.selectAll(),
        ))

        self._tabs.addTab(proc_container, "Processes")

        # Persistent per-process policies are managed from the Processes tab.
        self._pb_tab = ProBalanceTab(self._config.get("probalance", {}))
        self._pb_tab.settings_changed.connect(self._on_pb_settings_changed)
        self._tabs.addTab(self._pb_tab, "ProBalance")

        self._game_tab = GameModeTab(
            self._config.setdefault("game_mode", {}), self._game_sessions,
            full_config=self._config,
        )
        self._game_tab.settings_changed.connect(self._on_game_settings_changed)
        self._tabs.addTab(self._game_tab, "Game Mode")

        self._settings_tab = SettingsTab(self._config)
        self._settings_tab.settings_changed.connect(self._on_settings_changed)
        # Optional feature switches can increase the Settings content height.
        # A resizable viewport keeps every supported control reachable on
        # shorter displays (PLL-FLAGS-001).
        settings_scroll = QScrollArea()
        settings_scroll.setWidgetResizable(True)
        settings_scroll.setFrameShape(QFrame.Shape.NoFrame)
        settings_scroll.setWidget(self._settings_tab)
        self._tabs.addTab(settings_scroll, "Settings")

        log_widget = QWidget()
        log_layout = QVBoxLayout(log_widget)

        # Log toolbar
        log_toolbar = QHBoxLayout()
        clear_btn = QPushButton("Clear")
        clear_btn.clicked.connect(lambda: self._log_edit.clear())
        log_toolbar.addWidget(clear_btn)
        self._log_autoscroll_cb = QCheckBox("Auto-scroll")
        self._log_autoscroll_cb.setChecked(True)
        log_toolbar.addWidget(self._log_autoscroll_cb)
        log_toolbar.addStretch()
        log_layout.addLayout(log_toolbar)

        self._log_edit = QTextEdit()
        self._log_edit.setReadOnly(True)
        self._log_edit.setLineWrapMode(QTextEdit.LineWrapMode.NoWrap)
        log_layout.addWidget(self._log_edit)
        self._tabs.addTab(log_widget, "Log")

    def _build_tray(self):
        self._tray = QSystemTrayIcon(self)
        icon = self.windowIcon()
        if icon.isNull():
            icon = QIcon.fromTheme("utilities-system-monitor")
        self._tray.setIcon(icon)
        self._tray.setToolTip("processlasso-linux")

        menu = QMenu()
        show_action = QAction("Show / Hide", self)
        show_action.triggered.connect(self._toggle_window)

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._quit_app)
        menu.addAction(show_action)
        menu.addAction(quit_action)
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._on_tray_activated)

        # KDE tray timing: show after 1s delay
        QTimer.singleShot(1000, self._tray.show)

    def _start_monitor(self):
        self._monitor = MonitorThread(
            rule_engine=self._rule_engine,
            probalance=self._probalance,
            config=self._config,
            game_sessions=self._game_sessions,
        )
        self._monitor.process_snapshot_ready.connect(self._on_snapshot)
        self._monitor.cpu_snapshot_ready.connect(self._cpu_bars.update_cpu)
        self._monitor.cpu_snapshot_ready.connect(self._cpu_history.update_cpu)
        self._monitor.hardware_snapshot_ready.connect(self._resources.update_snapshot)
        self._monitor.cpu_snapshot_ready.connect(self._on_cpu_for_tray)
        self._monitor.log_message.connect(self._append_log)
        self._game_sessions._log = self._monitor._emit_log
        self._monitor.start()

    @pyqtSlot(list)
    def _on_snapshot(self, snapshot: list):
        throttled = self._probalance.get_throttled_pids()
        self._proc_table.update_throttled(throttled)
        self._proc_table.update_snapshot(snapshot)
        self._game_tab.refresh()
        self._settings_tab.refresh_current_x3d_mode()
        count = len(snapshot)
        self._tabs.setTabText(0, f"Processes ({count})")
        pb_idx = self._tabs.indexOf(self._pb_tab)
        throttled_count = len(throttled)
        if throttled_count:
            self._tabs.setTabText(pb_idx, f"ProBalance ({throttled_count})")
        else:
            self._tabs.setTabText(pb_idx, "ProBalance")

    @pyqtSlot(str)
    def _append_log(self, msg: str):
        ts = datetime.now().strftime("%H:%M:%S")
        self._log_edit.append(f"[{ts}] {msg}")
        doc = self._log_edit.document()
        if doc.blockCount() > 2000:
            cursor = self._log_edit.textCursor()
            cursor.movePosition(cursor.MoveOperation.Start)
            cursor.select(cursor.SelectionType.BlockUnderCursor)
            cursor.removeSelectedText()
            cursor.deleteChar()
        if self._log_autoscroll_cb.isChecked():
            sb = self._log_edit.verticalScrollBar()
            sb.setValue(sb.maximum())

    @pyqtSlot(list)
    def _on_cpu_for_tray(self, percpu: list):
        avg = sum(percpu) / len(percpu) if percpu else 0.0
        self._tray.setToolTip(f"processlasso-linux — CPU avg {avg:.0f}%")

    def _on_policies_changed(self):
        self._save_config()
        self._proc_table.refresh_policy_columns()
        # Re-evaluate all running processes so removed or changed policies do
        # not leave a stale effective view or default-affinity decision.
        self._monitor.reapply_all_defaults()

    def _on_user_filter_changed(self, index: int):
        self._proc_table.set_user_filter(self._user_filter.itemData(index) or "")

    @pyqtSlot(str)
    def _on_probalance_exclude_requested(self, process_name: str):
        pattern = process_name.strip()
        if not pattern:
            return
        pb_config = self._config.setdefault("probalance", {})
        exemptions = pb_config.setdefault("exempt_patterns", [])
        if not any(existing.lower() == pattern.lower() for existing in exemptions):
            exemptions.append(pattern)
        self._pb_tab.add_exemption(pattern)
        # update_config restores any newly exempted throttled process now.
        self._probalance.update_config(pb_config)
        self._proc_table.update_probalance_exemptions(exemptions)
        self._proc_table.update_throttled(self._probalance.get_throttled_pids())
        self._save_config()
        self._append_log(f"[ProBalance] Excluded process pattern: {pattern}")

    @pyqtSlot(str)
    def _on_probalance_include_requested(self, process_name: str):
        name = process_name.strip()
        if not name:
            return
        pb_config = self._config.setdefault("probalance", {})
        exemptions = pb_config.setdefault("exempt_patterns", [])
        matching = [pattern for pattern in exemptions if pattern.lower() in name.lower()]
        if not matching:
            return
        pb_config["exempt_patterns"] = [
            pattern for pattern in exemptions if pattern not in matching
        ]
        self._pb_tab.remove_exemptions(matching)
        self._probalance.update_config(pb_config)
        self._proc_table.update_probalance_exemptions(pb_config["exempt_patterns"])
        self._save_config()
        self._append_log(
            f"[ProBalance] Included {name}; removed exemption(s): {', '.join(matching)}"
        )

    def _update_user_filter(self, users: list[str]):
        """Refresh user choices without discarding the active selection."""
        selected = self._user_filter.currentData() or ""
        self._user_filter.blockSignals(True)
        self._user_filter.clear()
        self._user_filter.addItem("All users", "")
        for user in users:
            self._user_filter.addItem(user, user)
        index = self._user_filter.findData(selected)
        self._user_filter.setCurrentIndex(index if index >= 0 else 0)
        self._user_filter.blockSignals(False)
        if index < 0 and selected:
            self._proc_table.set_user_filter("")

    @pyqtSlot(int, str)
    def _on_policy_value_manual_change(self, pid: int, policy: str):
        self._monitor.set_manual_policy_override(pid, policy)

    @pyqtSlot(dict)
    def _on_pb_settings_changed(self, pb_cfg: dict):
        self._config["probalance"] = pb_cfg
        self._probalance.update_config(pb_cfg)
        self._proc_table.update_probalance_exemptions(pb_cfg.get("exempt_patterns", []))
        self._monitor.update_config(self._config)
        self._save_config()

    @pyqtSlot(dict)
    def _on_settings_changed(self, updated_config: dict):
        """Apply a full settings update and refresh dependent live controls.

        ``updated_config`` replaces the window's saved configuration. Active
        Game Mode ownership is reconciled before the Settings and Game Mode
        tabs refresh their feature gates (PLL-FLAGS-001).
        """
        self._config = updated_config
        self._game_sessions.config = self._config
        self._game_sessions.reconcile_feature_flags()
        self._game_tab.set_feature_config(self._config)
        self._settings_tab.set_feature_config(self._config)
        self._monitor.update_config(self._config)
        # Reapply saved policies and eligible default affinity immediately.
        self._monitor.reapply_all_defaults()
        self._save_config()

    @pyqtSlot(dict)
    def _on_game_settings_changed(self, game_config: dict):
        self._config["game_mode"] = game_config
        self._game_sessions.config = self._config
        self._game_sessions.set_ccd_preference(game_config.get("ccd_preference"))
        self._settings_tab.refresh_cpu_state()
        self._save_config()

    def _save_config(self):
        self._config["process_policies"] = self._rule_engine.to_policy_list()
        self._config.pop("rules", None)
        cfg_module.save(self._config)

    def _toggle_window(self):
        if self.isVisible():
            self.hide()
        else:
            self.show()
            self.raise_()
            self.activateWindow()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._toggle_window()

    def _quit_app(self):
        self._save_config()
        self._monitor.stop()
        self._monitor.wait(3000)
        self._game_ipc.stop()
        self._game_ipc.join(1000)
        self._game_sessions.shutdown()
        self._tray.hide()
        self._app.quit()

    def closeEvent(self, event: QCloseEvent):
        event.ignore()
        self.hide()
        self._tray.showMessage(
            "processlasso-linux",
            "Running in the system tray. Right-click the tray icon to quit.",
            QSystemTrayIcon.MessageIcon.Information,
            2000,
        )
