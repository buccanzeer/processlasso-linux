"""Edit revisioned shared settings for PLL-STATUS-001.

Boundaries: this widget owns the original revision, latest snapshot, draft views,
and explicit commit requests. Invalid input remains in its current draft view.
"""

import json

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from daemon_client import SettingsConflict, SettingsSnapshot
from gui.shared_settings_forms import SharedSettingsForms


def _serialize(document):
    return json.dumps(document, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False)


class SharedSettingsEditor(QWidget):
    """Keep the user's draft separate from the daemon's latest committed state."""

    def __init__(self, bridge, parent=None):
        """Connect draft controls to a bridge's revisioned settings signals."""
        super().__init__(parent)
        self._bridge = bridge
        self._base = None
        self._latest = None
        self._base_text = ""
        self._connected = False
        self._saving = False
        self.revision = QLabel("Waiting for shared settings")
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.document = QPlainTextEdit()
        self.document.setPlaceholderText("Shared settings appear here when the daemon connects.")
        self.forms = SharedSettingsForms()
        self.views = QTabWidget()
        self.views.addTab(self.forms, "Structured settings")
        self.views.addTab(self.document, "Advanced JSON")
        self._view = 0
        self._switching = False
        self.save = QPushButton("Save shared settings")
        self.reload = QPushButton("Discard draft and load latest")
        buttons = QHBoxLayout()
        buttons.addWidget(self.save)
        buttons.addWidget(self.reload)
        buttons.addStretch()
        layout = QVBoxLayout(self)
        layout.addWidget(self.revision)
        layout.addWidget(self.views)
        layout.addWidget(self.message)
        layout.addLayout(buttons)

        self.save.clicked.connect(self._save)
        self.reload.clicked.connect(self._load_latest)
        self.document.textChanged.connect(self._update_controls)
        self.forms.changed.connect(self._update_controls)
        self.views.currentChanged.connect(self._switch_view)
        bridge.status_changed.connect(self._status_changed)
        bridge.settings_received.connect(self._receive)
        bridge.settings_result.connect(self._save_result)
        self._update_controls()

    def _has_draft(self):
        """Count raw form errors as edits so remote snapshots preserve user input."""
        return self.forms.dirty or self.document.toPlainText() != self._base_text

    def _update_controls(self):
        """Enable explicit actions according to connection, draft, and in-flight save state."""
        have_settings = self._base is not None
        draft = self._has_draft()
        self.document.setReadOnly(self._saving or not have_settings)
        self.forms.setEnabled(have_settings and not self._saving)
        self.save.setEnabled(self._connected and have_settings and draft and not self._saving)
        self.reload.setEnabled(self._latest is not None and draft and not self._saving)

    def _status_changed(self, status):
        self._connected = status == "connected"
        self._update_controls()

    def _receive(self, snapshot):
        # The settings stream is ordered. A save reply can overtake its stream event.
        if self._latest is not None and snapshot.revision < self._latest.revision:
            return
        self._latest = snapshot
        if self._saving or self._has_draft():
            if snapshot.revision != self._base.revision:
                self.revision.setText(
                    f"Editing revision {self._base.revision} · Saved revision {snapshot.revision}"
                )
            return
        self._load_latest()

    def _load_latest(self):
        """Replace both draft views from the latest snapshot on explicit discard or clean refresh."""
        if self._latest is None or self._saving:
            return
        self._base = self._latest
        self._base_text = _serialize(self._base.settings)
        self.document.setPlainText(self._base_text)
        self.forms.load(self._base.settings)
        self.revision.setText(f"Saved revision {self._base.revision}")
        self.message.clear()
        self._update_controls()

    def _flush_forms(self):
        """Serialize valid structured edits atomically; invalid widgets retain their draft."""
        if self.forms.dirty:
            draft = self.forms.collect()
            self.document.setPlainText(_serialize(draft))
            self.forms.load(draft)

    def _switch_view(self, index):
        """Validate the outgoing view before exposing the same draft in its other form."""
        if self._switching:
            return
        try:
            if index == 1:
                self._flush_forms()
            else:
                draft = json.loads(self.document.toPlainText())
                if not isinstance(draft, dict):
                    raise ValueError("Shared settings must be a JSON object.")
                self.forms.load(draft)
        except (ValueError, TypeError, RecursionError) as exc:
            self.message.setText(str(exc))
            self._switching = True
            self.views.setCurrentIndex(self._view)
            self._switching = False
            return
        self._view = index
        self.message.clear()
        self._update_controls()

    def _save(self):
        """Submit one revision-checked section patch after validating the active draft."""
        try:
            self._flush_forms()
            draft = json.loads(self.document.toPlainText())
            if not isinstance(draft, dict):
                raise ValueError("Shared settings must be a JSON object.")
            base = self._base.settings
            if base.keys() - draft.keys():
                raise ValueError("To clear a section, use an empty object or array.")
            changes = {
                name: value for name, value in draft.items()
                if name not in base or _serialize(value) != _serialize(base[name])
            }
        except (ValueError, TypeError, RecursionError) as exc:
            self.message.setText(str(exc))
            return
        if not changes:
            self.message.setText("There are no changes to save.")
            return
        if not self._bridge.submit_settings(self._base.revision, changes):
            self.message.setText("The daemon is unavailable. Your draft is still open.")
            return
        self._saving = True
        self.message.setText("Saving shared settings…")
        self._update_controls()

    def _save_result(self, result):
        self._saving = False
        if isinstance(result, SettingsSnapshot):
            if self._latest is None or result.revision >= self._latest.revision:
                self._latest = result
            self._load_latest()
            self.message.setText(f"Your settings were saved at revision {result.revision}.")
        elif isinstance(result, SettingsConflict):
            self._receive(result.current)
            self.message.setText(
                "Another account saved changes. Copy your edits before loading the latest settings."
            )
        else:
            self.message.setText(f"Save could not be confirmed. Your draft is still open. {result}")
        self._update_controls()
