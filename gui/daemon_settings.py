"""Edit independently revisioned shared/account settings for PLL-ACCOUNT.

The editor owns the base revision, latest snapshot, and explicit commit requests.
Invalid input stays in the structured draft.
"""

import json

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from daemon_client import SettingsConflict, SettingsSnapshot
from feature_flags import feature_enabled
from gui.mfg_dialog import MfgSetupDialog
from gui.shared_settings_forms import SharedSettingsForms


def _serialize(document):
    """Compare settings values using their JSON types and ignoring key order."""
    return json.dumps(document, sort_keys=True, allow_nan=False)


def _machine_sections(settings):
    """Select the settings owned by the regular forms."""
    return {name: value for name, value in settings.items() if name != "process_policies"}


class _SettingsPage(QWidget):
    """Display one settings view with shared draft actions."""

    def __init__(self, content, label, parent=None):
        super().__init__(parent)
        self.revision = QLabel(f"Waiting for {label}")
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        self.save = QPushButton(f"Save {label}")
        self.reload = QPushButton("Discard draft and load latest")
        self.buttons = QHBoxLayout()
        self.buttons.addWidget(self.save)
        self.buttons.addWidget(self.reload)
        self.buttons.addStretch()
        layout = QVBoxLayout(self)
        layout.addWidget(self.revision)
        layout.addWidget(content, 1)
        layout.addWidget(self.message)
        layout.addLayout(self.buttons)


class SharedSettingsEditor(_SettingsPage):
    """Keep one draft and revision for each scope across its visible pages."""

    def __init__(self, bridge, parent=None, *, scope="shared"):
        label = "my game settings" if scope == "account" else "shared settings"
        forms = SharedSettingsForms(scope=scope)
        super().__init__(forms, label, parent)
        self._scope = scope
        self._label = label
        self._bridge = bridge
        self._base = None
        self._latest = None
        self._connected = False
        self._saving = False
        self.forms = forms
        self.probalance_page = None
        if forms.probalance_view is not None:
            self.probalance_page = _SettingsPage(forms.probalance_view, label)
            forms.probalance_view.show()
        if scope == "account":
            self.mfg_setup = QPushButton("MFG Setup…")
            self.mfg_setup.hide()
            self.mfg_setup.clicked.connect(self._setup_mfg)
            self.buttons.insertWidget(2, self.mfg_setup)
            bridge.settings_received.connect(self._update_mfg_availability)

        for page in self._pages():
            page.save.clicked.connect(self._save)
            page.reload.clicked.connect(self._load_latest)
        self.forms.changed.connect(self._update_controls)
        prefix = "account_" if scope == "account" else ""
        getattr(bridge, f"{prefix}status_changed").connect(self._status_changed)
        getattr(bridge, f"{prefix}settings_received").connect(self._receive)
        getattr(bridge, f"{prefix}settings_result").connect(self._save_result)
        self._update_controls()

    def _pages(self):
        """Return the views whose actions and feedback share this editor."""
        return (self, self.probalance_page) if self.probalance_page is not None else (self,)

    def _set_revision(self, text):
        for page in self._pages():
            page.revision.setText(text)

    def _set_message(self, text):
        for page in self._pages():
            page.message.setText(text)

    def _update_controls(self):
        """Keep both machine pages in sync before, during, and after saves."""
        have_settings = self._base is not None
        draft = self.forms.dirty
        editable = have_settings and not self._saving
        self.forms.setEnabled(editable)
        if self.forms.probalance_view is not None:
            # This view is reparented into a sibling tab and no longer inherits the forms' state.
            self.forms.probalance_view.setEnabled(editable)
        for page in self._pages():
            page.save.setEnabled(self._connected and editable and draft)
            page.reload.setEnabled(self._latest is not None and draft and not self._saving)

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
        self._set_message("Select a saved profile in My game profiles to set up MFG.")

    def _receive(self, snapshot):
        # The settings stream is ordered. A save reply can overtake its stream event.
        if self._latest is not None and snapshot.revision < self._latest.revision:
            return
        self._latest = snapshot
        if self.forms.dirty and not self._saving and self._scope == "shared":
            # Hidden process rules do not invalidate an unrelated machine settings draft.
            if _serialize(_machine_sections(snapshot.settings)) == _serialize(_machine_sections(self._base.settings)):
                self._base = snapshot
                self._set_revision(f"Editing revision {snapshot.revision}")
                return
        if self._saving or self.forms.dirty:
            if snapshot.revision != self._base.revision:
                self._set_revision(
                    f"Editing revision {self._base.revision} · Saved revision {snapshot.revision}"
                )
            return
        self._load_latest()

    def _load_latest(self):
        """Replace the structured draft on explicit discard or clean refresh."""
        if self._latest is None or self._saving:
            return
        self._base = self._latest
        self.forms.load(self._base.settings)
        self._set_revision(f"Saved revision {self._base.revision}")
        self._set_message("")
        self._update_controls()

    def _save(self):
        """Validate and submit a revision patch to this editor's scope (PLL-ACCOUNT)."""
        try:
            draft = _machine_sections(self.forms.collect())
            base = self._base.settings
            changes = {
                name: value for name, value in draft.items()
                if name not in base or _serialize(value) != _serialize(base[name])
            }
        except (ValueError, TypeError, RecursionError) as exc:
            self._set_message(str(exc))
            return
        if not changes:
            self._set_message("There are no changes to save.")
            return
        submit = (self._bridge.submit_account_settings if self._scope == "account"
                  else self._bridge.submit_settings)
        if not submit(self._base.revision, changes):
            self._set_message("The daemon is unavailable. Your draft is still open.")
            return
        self._saving = True
        self._set_message(f"Saving {self._label}…")
        self._update_controls()

    def _save_result(self, result):
        """Apply only this scope's reply while retaining conflict drafts (PLL-ACCOUNT)."""
        self._saving = False
        if isinstance(result, SettingsSnapshot):
            if self._latest is None or result.revision >= self._latest.revision:
                self._latest = result
            self._load_latest()
            self._set_message(f"Your settings were saved at revision {result.revision}.")
        elif isinstance(result, SettingsConflict):
            self._receive(result.current)
            self._set_message(
                "Settings changed elsewhere. Copy your edits before loading the latest settings."
            )
        else:
            self._set_message(f"Save could not be confirmed. Your draft is still open. {result}")
        self._update_controls()
