"""Edit independently revisioned shared/account settings for PLL-ACCOUNT.

Boundaries: this widget owns the original revision, latest snapshot, draft views,
and explicit commit requests. Invalid input remains in its current draft view.
"""

import json

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QTabWidget, QVBoxLayout, QWidget,
)

from daemon_client import SettingsConflict, SettingsSnapshot
from feature_flags import feature_enabled
from gui.mfg_dialog import MfgSetupDialog
from gui.shared_settings_forms import SharedSettingsForms


def _serialize(document):
    return json.dumps(document, ensure_ascii=True, indent=2, sort_keys=True, allow_nan=False)


class SharedSettingsEditor(QWidget):
    """Keep the user's draft separate from the daemon's latest committed state."""

    def __init__(self, bridge, parent=None, *, scope="shared"):
        """Own one scope's revision/draft and connect its signals (PLL-ACCOUNT)."""
        super().__init__(parent)
        self._scope = scope
        self._label = "my game settings" if scope == "account" else "shared machine settings"
        self._bridge = bridge
        self._base = None
        self._latest = None
        self._base_text = ""
        self._connected = False
        self._saving = False
        self.revision = QLabel(f"Waiting for {self._label}")
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.document = QPlainTextEdit()
        self.document.setPlaceholderText(f"{self._label.capitalize()} appear here when the daemon connects.")
        self.forms = SharedSettingsForms(scope=scope)
        self.views = QTabWidget()
        self.views.addTab(self.forms, "Structured settings")
        self.views.addTab(self.document, "Advanced JSON")
        self._view = 0
        self._switching = False
        self.save = QPushButton(f"Save {self._label}")
        self.reload = QPushButton("Discard draft and load latest")
        buttons = QHBoxLayout()
        buttons.addWidget(self.save)
        buttons.addWidget(self.reload)
        if scope == "account":
            self.mfg_setup = QPushButton("MFG Setup…")
            self.mfg_setup.hide()
            self.mfg_setup.clicked.connect(self._setup_mfg)
            buttons.addWidget(self.mfg_setup)
            bridge.settings_received.connect(self._update_mfg_availability)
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
        prefix = "account_" if scope == "account" else ""
        getattr(bridge, f"{prefix}status_changed").connect(self._status_changed)
        getattr(bridge, f"{prefix}settings_received").connect(self._receive)
        getattr(bridge, f"{prefix}settings_result").connect(self._save_result)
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

    def _update_mfg_availability(self, snapshot):
        self.mfg_setup.setVisible(feature_enabled(snapshot.settings, "nvidia_mfg"))

    def _setup_mfg(self):
        """Configure a saved account profile using its committed identity and aliases."""
        games = self.forms.games
        index = games.list.currentRow() if games is not None else -1
        if self._base is not None and 0 <= index < len(games.records):
            profile_id = games.records[index].get("id")
            for profile in self._base.settings.get("game_mode", {}).get("games", []):
                if profile_id and profile.get("id") == profile_id:
                    MfgSetupDialog(profile, parent=self).exec()
                    return
        self.message.setText("Select a saved profile in My game profiles to set up MFG.")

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
                    raise ValueError("Settings must be a JSON object.")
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
        """Validate and submit a revision patch to this editor's scope (PLL-ACCOUNT)."""
        try:
            self._flush_forms()
            draft = json.loads(self.document.toPlainText())
            if not isinstance(draft, dict):
                raise ValueError("Settings must be a JSON object.")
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
        submit = (self._bridge.submit_account_settings if self._scope == "account"
                  else self._bridge.submit_settings)
        if not submit(self._base.revision, changes):
            self.message.setText("The daemon is unavailable. Your draft is still open.")
            return
        self._saving = True
        self.message.setText(f"Saving {self._label}…")
        self._update_controls()

    def _save_result(self, result):
        """Apply only this scope's reply while retaining conflict drafts (PLL-ACCOUNT)."""
        self._saving = False
        if isinstance(result, SettingsSnapshot):
            if self._latest is None or result.revision >= self._latest.revision:
                self._latest = result
            self._load_latest()
            self.message.setText(f"Your settings were saved at revision {result.revision}.")
        elif isinstance(result, SettingsConflict):
            self._receive(result.current)
            self.message.setText(
                "Settings changed elsewhere. Copy your edits before loading the latest settings."
            )
        else:
            self.message.setText(f"Save could not be confirmed. Your draft is still open. {result}")
        self._update_controls()
