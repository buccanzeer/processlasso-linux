"""Configure per-profile MFG settings with background discovery and validation.

Boundaries: the dialog owns per-game override drafts and tagged worker results.
It writes an override only through Save; cancellation invalidates pending
results. Workers perform discovery and requested validation/runtime preparation
without blocking the Qt event loop.
"""
from __future__ import annotations

from copy import deepcopy

from PyQt6.QtCore import QEvent, QObject, QRunnable, QThreadPool, pyqtSignal
from PyQt6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QFileDialog,
    QGridLayout, QHBoxLayout, QLabel, QLayout, QPushButton, QSizePolicy, QVBoxLayout,
    QWidget,
)

from mfg_deployment import plan_deployment, select_dll_name, validate_deployment_method
from mfg_discovery import discover_executables
from mfg_game import get_game_settings, update_game_settings
from mfg_pe import SUPPORTED_NAMES
from mfg_runtime import ensure_runtime, runtime_ready


class _WorkSignals(QObject):
    """Carry an attempt token, result, or exception back to the UI thread."""

    completed = pyqtSignal(int, object, object)


class _Work(QRunnable):
    """Run one captured preparation callable in the global Qt thread pool."""

    def __init__(self, token, operation):
        """Capture the attempt token and zero-argument worker operation."""
        super().__init__()
        self.token = token
        self.operation = operation
        self.signals = _WorkSignals()

    def run(self):
        """Emit the operation's value or exception when the worker completes."""
        try:
            result = self.operation()
        except Exception as exc:
            self.signals.completed.emit(self.token, None, exc)
        else:
            self.signals.completed.emit(self.token, result, None)


class MfgSetupDialog(QDialog):
    """Edit one profile's inherited, enabled, or disabled MFG override.

    Explicit Enabled validates its executable and runtime in a worker. Inherited
    and Disabled modes can be saved without a runtime; optional inherited hints
    validate their executable without installation. Each mode saves the selected
    deployment method, which defaults to Symbolic link for existing profiles
    (PLL-MFG-010). Cancellation invalidates pending worker results.
    """

    def __init__(self, profile: dict, session_argvs=(), parent=None, config_path=None):
        """Load profile settings, including the selected deployment method, and discovery state."""
        super().__init__(parent)
        self._profile = deepcopy(profile)
        self._session_argvs = tuple(tuple(argv) for argv in session_argvs)
        self._config_path = config_path
        self._token = 0
        self._closed = False
        self._busy = False
        self._operation = None
        self._workers = {}
        self.setWindowTitle(f"MFG Setup — {profile.get('name', 'Game')}")
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self.setMinimumWidth(640)
        note = QLabel("Windows x64 games through Wine/Proton only. Use global automatic "
                      "setting follows the Game Mode option without per-game setup. "
                      "Enabled and Disabled override that global option for this game. "
                      "Explicit Enabled validates the runtime and executable on Save. "
                      "Game compatibility is not guaranteed.")
        note.setWordWrap(True)
        layout.addWidget(note)
        self.mode = QComboBox()
        self.mode.addItem("Use global automatic setting", None)
        self.mode.addItem("Enabled", True)
        self.mode.addItem("Disabled", False)
        self.mode.setToolTip("Per-game Enabled or Disabled overrides the global automatic option.")
        # Keep explicit grid rows so themed control heights cannot overlap.
        form_panel = QWidget()
        form_panel.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        form = QGridLayout(form_panel)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        form.setColumnStretch(1, 1)
        form.setVerticalSpacing(10)
        form.addWidget(QLabel("MFG mode"), 0, 0)
        form.addWidget(self.mode, 0, 1)
        self._path_edited = False
        self._proxy_edited = False
        self.executable = QComboBox()
        self.executable.setMinimumContentsLength(35)
        self.executable.addItem("Auto detection — choose an executable", None)
        self.detect_button = QPushButton("Detect")
        self.browse_button = QPushButton("Browse…")
        executable_row = QHBoxLayout()
        executable_row.addWidget(self.executable, 1)
        executable_row.addWidget(self.detect_button)
        executable_row.addWidget(self.browse_button)
        form.addWidget(QLabel("Game executable"), 1, 0)
        form.addLayout(executable_row, 1, 1)
        self.proxy = QComboBox()
        self.proxy.addItem("Auto (from executable imports)", None)
        for name in SUPPORTED_NAMES:
            self.proxy.addItem(name, name)
        form.addWidget(QLabel("Proxy DLL override"), 2, 0)
        form.addWidget(self.proxy, 2, 1)
        self.deployment_method = QComboBox()
        self.deployment_method.addItem("Symbolic link", "symlink")
        self.deployment_method.addItem("Copy file", "copy")
        form.addWidget(QLabel("DLL deployment"), 3, 0)
        form.addWidget(self.deployment_method, 3, 1)
        layout.addWidget(form_panel)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save |
                                        QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self._save)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.detect_button.clicked.connect(self._detect)
        self.browse_button.clicked.connect(self._browse)
        self._load_error = None
        try:
            saved = get_game_settings(self._profile['id'], config_path=config_path)
            method = validate_deployment_method(saved.get('deployment_method','symlink'))
            self.deployment_method.setCurrentIndex(self.deployment_method.findData(method))
            state = saved.get('enabled')
            self.mode.setCurrentIndex(1 if state is True else 2 if state is False else 0)
            if saved.get('executable'):
                self._select_path(saved['executable'])
            index = self.proxy.findData(saved.get('dll_name'))
            self.proxy.setCurrentIndex(max(0, index))
        except Exception as exc:
            self._load_error = str(exc)
            self.status.setText(f"Could not load MFG settings: {exc}")
            self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
        self.executable.activated.connect(self._mark_path_edited)
        self.proxy.activated.connect(self._mark_proxy_edited)
        if self._load_error is None:
            self._detect()

    def event(self, event):
        """Recalculate wrapped content height after asynchronous status changes."""
        handled = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest and self.layout() is not None:
            self._update_minimum_height(self.width())
        return handled

    def resizeEvent(self, event):
        """Reserve the height wrapped text needs before allowing vertical resize."""
        super().resizeEvent(event)
        self._update_minimum_height(event.size().width())

    def _update_minimum_height(self, width):
        """Keep the form and wrapped labels inside the dialog at this width."""
        required = self.layout().totalHeightForWidth(width)
        if required >= 0 and self.minimumHeight() != required:
            self.setMinimumHeight(required)

    def _select_path(self, path, label=None):
        """Add or select an explicit path in the draft without checking the filesystem."""
        path = str(path)
        index = self.executable.findData(path)
        if index < 0:
            self.executable.addItem(label or path, path)
            index = self.executable.count() - 1
        self.executable.setCurrentIndex(index)

    def _set_busy(self, busy):
        """Disable draft controls during work while leaving Cancel available."""
        self._busy = busy
        for widget in (self.mode, self.executable, self.proxy, self.deployment_method,
                       self.detect_button, self.browse_button):
            widget.setEnabled(not busy)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(
            not busy and self._load_error is None)

    def _start(self, kind, operation):
        """Submit one tokenized operation and retain its runnable until completion."""
        self._token += 1
        self._operation = kind
        worker = _Work(self._token, operation)
        self._workers[self._token] = worker
        worker.signals.completed.connect(self._work_done)
        self._set_busy(True)
        QThreadPool.globalInstance().start(worker)

    def _detect(self):
        """Discover candidates and check cached runtime readiness in a worker."""
        if self._busy or self._closed:
            return
        self.status.setText("Detecting Windows game executables…")
        profile, argvs = deepcopy(self._profile), self._session_argvs
        self._start('detect', lambda: (discover_executables(profile, argvs), runtime_ready()))

    def _browse(self):
        """Capture a fallback path; Save validates an explicit path in a worker."""
        filename, _ = QFileDialog.getOpenFileName(
            self, "Select Windows game executable", "", "Windows executables (*.exe);;All files (*)")
        if filename:
            self._select_path(filename)
            self._path_edited = True
            self.status.setText("Executable selected. Save validates the Windows x64 file.")

    def _mark_path_edited(self):
        """Record a user-selected executable independently of discovery suggestions."""
        self._path_edited = True

    def _mark_proxy_edited(self):
        """Record a user-selected proxy override for optional inherited-mode saving."""
        self._proxy_edited = True

    def _selection(self):
        """Return mode, executable, proxy override, and deployment method (PLL-MFG-010)."""
        return {'enabled': self.mode.currentData(),
                'executable': self.executable.currentData(),
                'dll_name': self.proxy.currentData(),
                'deployment_method': self.deployment_method.currentData()}

    def _save(self):
        """Save inherited/disabled overrides or validate explicit enabled settings.

        Inherited mode optionally validates an explicitly selected executable,
        while explicit Enabled also installs or verifies the runtime (MFG global).
        Every mode persists the selected deployment method (PLL-MFG-010).
        """
        if self._busy or self._closed or self._load_error is not None:
            return
        settings = self._selection()
        if settings['enabled'] is False:
            self._persist({'enabled': False, 'deployment_method': settings['deployment_method']})
            return
        if settings['enabled'] is None:
            inherited = {'enabled': None, 'deployment_method': settings['deployment_method']}
            if self._proxy_edited:
                inherited['dll_name'] = settings['dll_name']
            if not self._path_edited or not settings['executable']:
                self._persist(inherited)
                return
            self.status.setText("Validating the optional Windows x64 executable…")
            def prepare_inherited():
                """Validate an explicit inherited path/proxy without acquiring a runtime."""
                path, _name = select_dll_name(settings['executable'], settings['dll_name'])
                return settings, dict(inherited, executable=str(path))
            self._start('save', prepare_inherited)
            return
        if not settings['executable']:
            self.status.setText("Choose an executable explicitly, or use Detect or Browse.")
            return
        self.status.setText("Preparing verified MFG runtime and validating executable…")
        def prepare():
            """Install/verify the runtime and return the validated captured selection."""
            dll = ensure_runtime()
            plan = plan_deployment(settings['executable'], dll, settings['dll_name'], settings['deployment_method'])
            return settings, dict(settings, executable=str(plan.executable))
        self._start('save', prepare)

    def _work_done(self, token, result, error):
        """Apply only a current live result, ignoring cancelled or stale attempts.

        Explicit Enabled validates the executable and installs/verifies the
        runtime before commit. Inherited mode saves without setup unless the user
        selected an executable or proxy hint, which is validated without runtime
        installation. Disabled saves its override directly.
        """
        self._workers.pop(token, None)
        if self._closed or token != self._token:
            return
        self._set_busy(False)
        if error is not None:
            self.status.setText(f"MFG setup failed: {error}")
            return
        if self._operation == 'save':
            settings, persisted = result
            if self._selection() != settings:
                self.status.setText("Selection changed. Save again to validate it.")
                return
            self._persist(persisted)
            return
        candidates, ready = result
        selected = self.executable.currentData()
        self.executable.clear()
        self.executable.addItem("Auto detection — choose an executable", None)
        for candidate in candidates:
            self.executable.addItem(f"{candidate.path} — {candidate.reason}", str(candidate.path))
        if selected:
            self._select_path(selected)
        elif sum(candidate.automatic for candidate in candidates) == 1:
            index = next(index for index, candidate in enumerate(candidates, 1)
                         if candidate.automatic)
            self.executable.setCurrentIndex(index)
        else:
            self.executable.setCurrentIndex(0)
        runtime = "Runtime ready." if ready else "Explicit Enabled prepares the runtime on Save; global automatic mode prepares it at the first eligible launch."
        if not candidates:
            message = "No executable detected. Use Browse to select a Windows x64 game executable."
        elif not selected and self.executable.currentData() is None:
            message = "Choose an executable explicitly; discovery could not identify one unambiguously."
        else:
            message = "Executable selected. Save validates the selection."
        self.status.setText(f"{message} {runtime}")

    def _persist(self, settings):
        """Merge accepted settings into this profile UUID and display save errors."""
        try:
            update_game_settings(self._profile['id'], settings, config_path=self._config_path)
        except Exception as exc:
            self.status.setText(f"Could not save MFG settings: {exc}")
            return
        self._closed = True
        self._token += 1
        super().accept()

    def reject(self):
        """Invalidate pending results and close without committing the draft."""
        self._closed = True
        self._token += 1
        super().reject()

    def closeEvent(self, event):
        """Treat a window-manager close as cancellation and invalidate pending results."""
        self.reject()
        event.accept()
