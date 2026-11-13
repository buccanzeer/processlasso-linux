"""Settings tab: global CPU defaults and monitor intervals."""
from __future__ import annotations

import os
import shlex

from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGroupBox, QFormLayout,
    QLabel, QLineEdit, QPushButton, QCheckBox, QSpinBox, QMessageBox,
    QFrame, QInputDialog, QComboBox,
)
from PyQt6.QtCore import pyqtSignal
import subprocess

import utils
import app_identity
import config as config_module
import cpu_tools
import feature_flags
from gui.dialogs import AffinityDialog


class SettingsTab(QWidget):
    settings_changed = pyqtSignal(dict)   # emits full updated config dict
    helper_changed = pyqtSignal()

    def __init__(self, config: dict, parent=None):
        """Build a settings editor over the full configuration.

        ``config`` supplies saved values and feature gates; the widget emits
        the updated full dictionary when a setting changes. PLL-FLAGS-001
        keeps supported feature switches visible while dependent controls
        follow current hardware and saved policy.
        """
        super().__init__(parent)
        self._config = config
        self._cpu_info = cpu_tools.get_cpu_info()
        self._topology = self._cpu_info.topology
        self._x3d_supported = False
        self._build_ui()

    def _build_ui(self):
        """Create settings controls and switches for detected features.

        Feature controls are included only when their capability is present;
        scheduler controls are refreshed against the effective gate.
        """
        layout = QVBoxLayout(self)

        # ── Detected CPU topology ─────────────────────────────────────────
        topology_group = QGroupBox("Detected CPU Topology")
        topology_layout = QVBoxLayout(topology_group)
        self._topology_label = QLabel(self._topology.description)
        self._topology_label.setWordWrap(True)
        topology_layout.addWidget(self._topology_label)
        layout.addWidget(topology_group)

        # ── Default CPU Affinity ────────────────────────────────────────────
        cpu_group = QGroupBox("Default CPU Affinity")
        cpu_layout = QVBoxLayout(cpu_group)

        desc = QLabel(
            "Applied to non-game processes without an Always affinity setting, "
            "including those with Always priority or I/O settings. New threads "
            "receive the same exact mask.\n"
            "Typical 7950X3D setup:\n"
            "  • Default → CCD1 (8-15,24-31)  — background processes\n"
            "  • Process Always affinity → CCD0 (0-7,16-23)\n"
            "  • Game Mode → per-game launch affinity and priority"
        )
        desc.setWordWrap(True)
        cpu_layout.addWidget(desc)

        row = QHBoxLayout()
        self._default_affinity_cb = QCheckBox("Enable default affinity:")
        row.addWidget(self._default_affinity_cb)

        self._default_affinity_edit = QLineEdit()
        self._default_affinity_edit.setReadOnly(True)
        self._default_affinity_edit.setPlaceholderText("e.g. 8-15,24-31")
        self._default_affinity_edit.setMaximumWidth(160)
        row.addWidget(self._default_affinity_edit)

        pick_btn = QPushButton("Pick CPUs…")
        pick_btn.clicked.connect(self._pick_affinity)
        row.addWidget(pick_btn)

        row.addStretch()
        cpu_layout.addLayout(row)

        apply_cpu_btn = QPushButton("Apply — enforce on all running processes now")
        apply_cpu_btn.clicked.connect(self._apply_cpu)
        cpu_layout.addWidget(apply_cpu_btn)

        layout.addWidget(cpu_group)

        self._features_group = QGroupBox("Optional Hardware Features")
        features_layout = QVBoxLayout(self._features_group)
        self._feature_checkboxes = {}
        capabilities = feature_flags.get_capabilities()
        for name, label in (
            ("nvidia_mfg", "NVIDIA DLSS Multi Frame Generation controls"),
            ("scheduler_hints", "AMD cache/frequency scheduler hints"),
            ("launch_autofocus", "Focus game windows at launch (KDE Wayland)"),
        ):
            if not getattr(capabilities, name):
                continue
            checkbox = QCheckBox(label)
            checkbox.setChecked(feature_flags.feature_enabled(self._config, name))
            checkbox.toggled.connect(
                lambda checked, feature=name: self._set_feature_flag(feature, checked)
            )
            self._feature_checkboxes[name] = checkbox
            features_layout.addWidget(checkbox)
        self._features_group.setVisible(bool(self._feature_checkboxes))
        layout.addWidget(self._features_group)

        # ── AMD X3D scheduler preference ──────────────────────────────────
        # This is a system-wide hardware scheduler setting, not a process mode.
        self._x3d_group = QGroupBox("AMD X3D — Scheduler Preferred CCD")
        x3d_layout = QVBoxLayout(self._x3d_group)
        x3d_desc = QLabel(
            "Select which CCD Linux should fill first. Both CCDs remain online; "
            "this changes scheduler core rankings rather than CPU affinity."
        )
        x3d_desc.setWordWrap(True)
        x3d_layout.addWidget(x3d_desc)
        x3d_row = QHBoxLayout()
        x3d_row.addWidget(QLabel("Prefer:"))
        self._x3d_mode_combo = QComboBox()
        for mode in cpu_tools.get_available_x3d_modes(self._cpu_info):
            label = (
                f"{mode.value} (recommended)"
                if mode.value == "frequency" else mode.value
            )
            self._x3d_mode_combo.addItem(label, mode.value)
        recommended_index = self._x3d_mode_combo.findData("frequency")
        if recommended_index >= 0:
            self._x3d_mode_combo.setCurrentIndex(recommended_index)
        x3d_row.addWidget(self._x3d_mode_combo)
        self._x3d_apply_btn = QPushButton("Apply")
        self._x3d_apply_btn.clicked.connect(self._apply_x3d_mode)
        x3d_row.addWidget(self._x3d_apply_btn)
        self._x3d_status = QLabel()
        self._x3d_status.setWordWrap(True)
        x3d_row.addWidget(self._x3d_status)
        x3d_row.addStretch()
        x3d_layout.addLayout(x3d_row)
        self._x3d_group.setVisible(False)
        self._x3d_group.setEnabled(False)
        layout.addWidget(self._x3d_group)

        # ── Monitor intervals ───────────────────────────────────────────────
        mon_group = QGroupBox("Monitoring")
        mon_form = QFormLayout(mon_group)

        self._monitor_interval = QSpinBox()
        self._monitor_interval.setRange(
            config_module.MONITOR_INTERVAL_MIN_MS,
            config_module.MONITOR_INTERVAL_MAX_MS,
        )
        self._monitor_interval.setSuffix(" ms")
        self._monitor_interval.setValue(config_module.MONITOR_INTERVAL_DEFAULT_MS)
        self._monitor_interval.setToolTip(
            "Global cadence for process and thread discovery, rule enforcement, "
            "ProBalance, GPU/CPU metrics, Game Mode maintenance, and UI updates."
        )
        mon_form.addRow("Global monitor interval:", self._monitor_interval)

        apply_mon_btn = QPushButton("Apply Monitor Settings")
        apply_mon_btn.clicked.connect(self._apply_monitor)
        mon_form.addRow("", apply_mon_btn)

        layout.addWidget(mon_group)

        # ── Autostart ────────────────────────────────────────────────────────
        auto_group = QGroupBox("Autostart")
        auto_layout = QVBoxLayout(auto_group)
        self._autostart_cb = QCheckBox("Start processlasso-linux automatically in the system tray")
        self._autostart_cb.setToolTip(
            "Installs / removes a systemd user service unit\n"
            "(~/.config/systemd/user/processlasso-linux.service)"
        )
        auto_layout.addWidget(self._autostart_cb)
        autostart_apply_btn = QPushButton("Apply Autostart Setting")
        autostart_apply_btn.clicked.connect(self._apply_autostart)
        auto_layout.addWidget(autostart_apply_btn)
        layout.addWidget(auto_group)

        # ── Privileged helper ──────────────────────────────────────────────
        helper_group = QGroupBox("Root Helper")
        helper_layout = QVBoxLayout(helper_group)
        helper_desc = QLabel(
            "Installs the privileged helper used for priority and hardware controls."
        )
        helper_desc.setWordWrap(True)
        helper_layout.addWidget(helper_desc)

        helper_frame = QFrame()
        helper_frame.setFrameShape(QFrame.Shape.StyledPanel)
        helper_row = QHBoxLayout(helper_frame)
        self._helper_status = QLabel()
        helper_row.addWidget(self._helper_status)
        install_btn = QPushButton("Install / Update Helper (root)")
        install_btn.clicked.connect(self._install_helper)
        helper_row.addWidget(install_btn)
        helper_row.addStretch()
        helper_layout.addWidget(helper_frame)
        layout.addWidget(helper_group)

        layout.addStretch()

        self._load_config()
        self._update_helper_status()
        self._refresh_x3d_mode()

    def _set_feature_flag(self, name, enabled):
        """Save one supported feature switch and emit the full config.

        ``name`` selects a capability and ``enabled`` is its requested state.
        Unknown or unsupported switches leave configuration unchanged.
        Supported changes update dependent controls before emission. A
        malformed feature container is reset with all known switches off
        before applying the selected switch, preserving other features' off
        states (FF-R1).
        """
        if not getattr(feature_flags.get_capabilities(), name, False):
            return
        if not isinstance(self._config.setdefault("features", {}), dict):
            self._config["features"] = dict.fromkeys(
                config_module.DEFAULT_CONFIG["features"], False
            )
        self._config["features"][name] = enabled
        self._refresh_x3d_mode()
        self.settings_changed.emit(self._config)

    def _refresh_x3d_mode(self):
        """Refresh CPU topology and the visible scheduler preference controls.

        The controls are populated only when scheduler hints are effectively
        enabled for the current full configuration (PLL-FLAGS-001).
        """
        self._cpu_info = cpu_tools.get_cpu_info()
        self._topology = self._cpu_info.topology
        self._x3d_supported = feature_flags.feature_enabled(
            self._config, "scheduler_hints"
        )
        self._x3d_group.setVisible(self._x3d_supported)
        self._x3d_group.setEnabled(self._x3d_supported)
        if not self._x3d_supported:
            return

        self.refresh_current_x3d_mode()

        helper_ready = cpu_tools.is_helper_current() and cpu_tools.is_sudoers_installed()
        self._x3d_apply_btn.setEnabled(helper_ready)
        self._x3d_apply_btn.setToolTip(
            "" if helper_ready else "Install or update the privileged helper first."
        )

    def refresh_current_x3d_mode(self, sync_selector=False):
        """Read the active sysfs mode when scheduler hints are enabled.

        ``sync_selector`` also copies the live mode into the selector. The
        method leaves the selector untouched while the feature is gated off.
        """
        if not feature_flags.feature_enabled(self._config, "scheduler_hints"):
            return
        mode = cpu_tools.get_x3d_mode()
        index = self._x3d_mode_combo.findData(mode)
        if sync_selector and index >= 0:
            self._x3d_mode_combo.setCurrentIndex(index)
        current_label = self._x3d_mode_label(mode)
        configured_mode = self._config.get("game_mode", {}).get(
            "ccd_preference", "cache"
        )
        configured_label = self._x3d_mode_label(configured_mode)
        self._x3d_status.setText(
            f"Current scheduler preference: {current_label}\n"
            f"Configured Game Mode default: {configured_label}"
        )

    @staticmethod
    def _x3d_mode_label(mode):
        return mode if mode else "Unavailable"

    def refresh_cpu_state(self):
        """Refresh live CPU state and configuration-derived feature labels."""
        self._refresh_x3d_mode()

    def _apply_x3d_mode(self):
        """Apply the selected scheduler mode while its feature gate is open.

        A fresh effective-policy check prevents a stale or hidden control from
        issuing a sysfs write after the switch is disabled.
        """
        if not feature_flags.feature_enabled(self._config, "scheduler_hints"):
            return
        mode = self._x3d_mode_combo.currentData()
        ok, message = cpu_tools.set_x3d_mode(mode)
        if not ok:
            QMessageBox.warning(self, "AMD X3D Preference", message)
            return
        self.refresh_current_x3d_mode(sync_selector=True)
        QMessageBox.information(
            self, "AMD X3D Preference", f"Linux scheduler mode is now {mode}."
        )

    def _update_helper_status(self):
        if cpu_tools.is_helper_current() and cpu_tools.is_sudoers_installed():
            self._helper_status.setText("✓ Helper installed — privileged controls available")
            self._helper_status.setStyleSheet("color: #a6e3a1;")
        elif cpu_tools.is_helper_installed() and cpu_tools.is_sudoers_installed():
            self._helper_status.setText("⚠ Helper needs update — click 'Install / Update Helper'")
            self._helper_status.setStyleSheet("color: #f9e2af;")
        else:
            self._helper_status.setText(
                "✗ Helper not installed — install it to enable privileged controls"
            )
            self._helper_status.setStyleSheet("color: #f38ba8;")

    def refresh_helper_state(self):
        """Refresh the helper status after it changes on another tab."""
        self._update_helper_status()
        self._refresh_x3d_mode()

    def _install_helper(self):
        password, ok = QInputDialog.getText(
            self, "Root Authentication",
            "Enter root password to install the privileged sysfs helper:",
            QLineEdit.EchoMode.Password,
        )
        if not ok or not password:
            return
        ok, msg = cpu_tools.install_helper_as_root(password=password)
        self._update_helper_status()
        if ok:
            self.helper_changed.emit()
        QMessageBox.information(self, "Install Helper", msg)

    def _load_config(self):
        default = self._config.get("cpu", {}).get("default_affinity") or ""
        self._default_affinity_cb.setChecked(bool(default))
        self._default_affinity_edit.setText(default)
        self._default_affinity_edit.setEnabled(bool(default))
        self._default_affinity_cb.toggled.connect(self._default_affinity_edit.setEnabled)

        self._monitor_interval.setValue(
            config_module.monitor_interval_ms(self._config)
        )

        # Autostart: check if systemd user service is enabled
        try:
            r = subprocess.run(
                ["systemctl", "--user", "is-enabled", "processlasso-linux.service"],
                capture_output=True, text=True
            )
            self._autostart_cb.setChecked(r.stdout.strip() == "enabled")
        except Exception:
            self._autostart_cb.setChecked(False)

    def _pick_affinity(self):
        current = self._default_affinity_edit.text().strip()
        dlg = AffinityDialog(current, self, "Default")
        if dlg.exec() == AffinityDialog.DialogCode.Accepted:
            cpulist = dlg.get_cpulist()
            self._default_affinity_edit.setText(cpulist)
            self._default_affinity_cb.setChecked(bool(cpulist))

    def _apply_cpu(self):
        if not self._default_affinity_cb.isChecked():
            self._config.setdefault("cpu", {})["default_affinity"] = None
            self.settings_changed.emit(self._config)
            QMessageBox.information(
                self, "Default Affinity",
                "Default affinity disabled. It will no longer be applied; "
                "current process affinities are left unchanged."
            )
            return
        cpulist = self._default_affinity_edit.text().strip()
        if cpulist and not utils.validate_cpulist(cpulist):
            QMessageBox.warning(self, "Invalid", f"Invalid CPU list: {cpulist!r}")
            return
        self._config.setdefault("cpu", {})["default_affinity"] = cpulist or None
        self.settings_changed.emit(self._config)
        QMessageBox.information(
            self, "Default Affinity",
            f"Default affinity set to {cpulist or 'disabled'}.\n"
            "Enforcing on all running processes now…"
        )

    def _apply_monitor(self):
        monitor = self._config.setdefault("monitor", {})
        monitor["interval_ms"] = self._monitor_interval.value()
        for key in config_module.LEGACY_MONITOR_INTERVAL_KEYS:
            monitor.pop(key, None)
        self.settings_changed.emit(self._config)
        QMessageBox.information(self, "Monitor Settings", "Settings applied.")

    def _apply_autostart(self):
        enable = self._autostart_cb.isChecked()
        service_dir = os.path.expanduser("~/.config/systemd/user")
        service_file = os.path.join(service_dir, "processlasso-linux.service")
        legacy_units = ("process-lasso.service", "processlasso.service")
        if enable:
            os.makedirs(service_dir, exist_ok=True)
            # Find the main.py location
            main_py = os.path.join(os.path.dirname(os.path.dirname(__file__)), "main.py")
            launch_command = "exec -a {} /usr/bin/python3 {} --minimized".format(
                shlex.quote(app_identity.PROCESS_NAME), shlex.quote(main_py)
            )
            unit = (
                "[Unit]\n"
                "Description=processlasso-linux Linux\n"
                "After=graphical-session.target\n\n"
                "[Service]\n"
                f"ExecStart=/usr/bin/bash -c {shlex.quote(launch_command)}\n"
                "Restart=on-failure\n\n"
                "[Install]\n"
                "WantedBy=graphical-session.target\n"
            )
            try:
                with open(service_file, "w") as f:
                    f.write(unit)
                # Retire only previous identities; never stop this GUI's unit.
                for legacy_unit in legacy_units:
                    subprocess.run(
                        ["systemctl", "--user", "disable", "--now", legacy_unit],
                        check=False,
                    )
                    try:
                        os.remove(os.path.join(service_dir, legacy_unit))
                    except FileNotFoundError:
                        pass
                subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
                subprocess.run(["systemctl", "--user", "enable", "processlasso-linux.service"], check=True)
                QMessageBox.information(self, "Autostart", "Autostart enabled.")
            except Exception as e:
                QMessageBox.warning(self, "Autostart", f"Failed to enable: {e}")
        else:
            try:
                subprocess.run(["systemctl", "--user", "disable", "processlasso-linux.service"], check=False)
                QMessageBox.information(self, "Autostart", "Autostart disabled.")
            except Exception as e:
                QMessageBox.warning(self, "Autostart", f"Failed to disable: {e}")

    def update_config(self, config: dict):
        """Reload persisted values and feature-gated controls from full config."""
        self._config = config
        self._load_config()
        self.set_feature_config(config)

    def set_feature_config(self, config: dict):
        """Refresh feature switches from ``config`` without reloading drafts.

        Checkbox signals are blocked during refresh so an external config
        update does not emit a second settings change.
        """
        self._config = config
        for name, checkbox in self._feature_checkboxes.items():
            checkbox.blockSignals(True)
            checkbox.setChecked(feature_flags.feature_enabled(config, name))
            checkbox.blockSignals(False)
        self._refresh_x3d_mode()
