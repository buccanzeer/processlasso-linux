"""Exact-name Always rule actions using revisioned shared settings (PLL-RULES)."""

import copy
import re
import uuid

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QDialog, QMessageBox

from daemon_client import SettingsConflict, SettingsSnapshot
from gui.shared_settings_forms import RecordDialog


AFFINITY = ("affinity",)
NICE = ("nice", "nice_mode", "nice_offset", "nice_floor", "nice_ceiling")
IO = ("ionice_class", "ionice_level")
POLICY_FIELDS = AFFINITY + NICE + IO


def matching_rows(rules, name):
    """Return eligible row indices in wire order, following daemon exact-name rules."""
    return [index for index, row in enumerate(rules)
            if isinstance(row, dict)
            and isinstance(row.get("process_name"), str)
            and row["process_name"].strip()
            and row["process_name"].strip().casefold() == name.casefold()
            and ("policy_id" not in row or
                 isinstance(row["policy_id"], str) and bool(row["policy_id"].strip()))]


def _integer(value, minimum, maximum):
    """Check daemon JSON integer bounds while rejecting booleans and floats."""
    return type(value) is int and minimum <= value <= maximum


def _valid_group(row, fields):
    """Recognize effective daemon field groups for dialog seeds (PLL-RULES)."""
    if fields == AFFINITY:
        value = row.get("affinity")
        if not isinstance(value, str) or not value.strip():
            return False
        for chunk in value.split(","):
            if not re.fullmatch(r"\s*[0-9]+\s*(?:-\s*[0-9]+\s*)?", chunk):
                return False
            parts = [part.strip().lstrip("0") or "0" for part in chunk.split("-")]
            if any(len(part) > 5 for part in parts):
                return False
            bounds = [int(part) for part in parts]
            if any(number > 65535 for number in bounds) or bounds[0] > bounds[-1]:
                return False
        return True
    if fields == NICE:
        floor, ceiling = row.get("nice_floor", -15), row.get("nice_ceiling", 19)
        return (_integer(row.get("nice"), -20, 19)
                and _integer(floor, -20, 19) and _integer(ceiling, floor, 19)
                and (row.get("nice_mode", "absolute") == "absolute" or
                     row.get("nice_mode") == "offset" and
                     _integer(row.get("nice_offset", 0), -(2**31), 2**31 - 1)))
    return (_integer(row.get("ionice_class"), 0, 3)
            and (row.get("ionice_level") is None or
                 _integer(row["ionice_level"], 0, 7)))


def rule_seed(rules, name, fields):
    """Copy the last eligible row and seed its chosen group from last-valid precedence."""
    indices = matching_rows(rules, name)
    seed = copy.deepcopy(rules[indices[-1]]) if indices else {
        "policy_id": str(uuid.uuid4()), "process_name": name}
    for key in fields:
        seed.pop(key, None)
    for index in reversed(indices):
        if _valid_group(rules[index], fields):
            seed.update({key: copy.deepcopy(rules[index][key])
                         for key in fields if key in rules[index]})
            break
    return seed


def replace_group(rules, name, fields, record=None):
    """Copy rows; set the final eligible row or clear the group across every duplicate."""
    result = copy.deepcopy(rules)
    indices = matching_rows(result, name)
    setting = record is not None and record.get(fields[0]) is not None
    targets = indices[-1:] if setting else indices
    for index in targets:
        for key in fields:
            result[index].pop(key, None)
    if setting:
        if indices:
            target = result[indices[-1]]
        else:
            target = {"policy_id": str(uuid.uuid4()), "process_name": name}
            result.append(target)
        target.update({key: copy.deepcopy(record[key]) for key in fields if key in record})
    return result


class ProcessRuleActions(QObject):
    """Own latest snapshots and one in-flight process-rule save for context actions."""

    status = pyqtSignal(str)

    def __init__(self, bridge, parent=None):
        """Connect settings/status/result signals; retain copied committed snapshots."""
        super().__init__(parent)
        self._bridge = bridge
        self._latest = None
        self._connected = False
        self._saving = False
        self._editing = False
        bridge.settings_received.connect(self._receive)
        bridge.status_changed.connect(self._connection)
        bridge.process_rules_result.connect(self._result)

    def _receive(self, snapshot):
        """Retain snapshots unless their revision is older than the current snapshot."""
        if self._latest is None or snapshot.revision >= self._latest.revision:
            self._latest = copy.deepcopy(snapshot)

    def _connection(self, status):
        """Track transport readiness while pending results retain save ownership."""
        self._connected = status == "connected"

    def add_to_menu(self, menu, process):
        """Add four direct actions bound to a captured exact process name."""
        name = process.name or process.comm
        for label, fields in (("Set CPU affinity (Always)…", AFFINITY),
                              ("Set CPU priority (Always)…", NICE),
                              ("Set I/O priority (Always)…", IO),
                              ("Clear Always settings…", POLICY_FIELDS)):
            action = menu.addAction(label)
            action.triggered.connect(lambda checked=False, keys=fields: self._edit(name, keys))

    def _ready(self):
        """Report busy or disconnected actions before opening or submitting a modal edit."""
        if self._saving or self._editing:
            self.status.emit("An Always settings operation is already in progress.")
            return False
        if not self._connected or self._latest is None:
            self.status.emit("Always settings are unavailable while the daemon is disconnected.")
            return False
        return True

    def _edit(self, name, fields):
        """Edit a captured snapshot and reject any snapshot change during the modal."""
        if not self._ready():
            return
        # The daemon trims saved names, so spaced names have no exact saved representation.
        if not name or name != name.strip():
            self.status.emit("Always rules require a process name without leading or trailing whitespace.")
            return
        base = self._latest
        rules = base.settings.get("process_policies", [])
        if not isinstance(rules, list):
            self.status.emit("Saved process rules are malformed; Always settings cannot be changed.")
            return
        self._editing = True
        try:
            if fields == POLICY_FIELDS:
                confirmation = QMessageBox(self.parent())
                confirmation.setWindowTitle("Clear Always settings")
                confirmation.setTextFormat(Qt.TextFormat.PlainText)
                confirmation.setText(
                    f'Clear all saved CPU affinity, CPU priority and I/O priority settings for '
                    f'"{name}"? This affects every process with this exact name.')
                confirmation.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
                confirmation.setDefaultButton(QMessageBox.StandardButton.No)
                accepted = confirmation.exec() == QMessageBox.StandardButton.Yes
                record = None
            else:
                seed = rule_seed(rules, name, fields)
                dialog = RecordDialog(seed, False,
                                      parent=self.parent(), policy_fields=fields)
                accepted = dialog.exec() == QDialog.DialogCode.Accepted
                record = dialog.result_record
                if accepted and record is None:
                    return
        finally:
            self._editing = False
        if not accepted or not self._ready():
            return
        if self._latest != base:
            self.status.emit("Settings changed elsewhere. Reopen the Always action to edit the latest settings.")
            return
        if fields != POLICY_FIELDS and record == seed:
            self.status.emit("There are no Always settings changes to save.")
            return
        updated = replace_group(rules, name, fields, record)
        if updated == rules:
            self.status.emit("There are no Always settings changes to save.")
            return
        self._saving = True
        if not self._bridge.submit_process_rules(base.revision, updated):
            self._saving = False
            self.status.emit("The daemon is busy or unavailable. Reopen the Always action to try again.")
            return
        self.status.emit("Saving Always settings…")

    def _result(self, result):
        """Release save ownership; merge non-older replies and require explicit conflict retry."""
        if not self._saving:
            return
        self._saving = False
        if isinstance(result, SettingsSnapshot):
            self._receive(result)
            self.status.emit(f"Always settings saved at revision {result.revision}.")
        elif isinstance(result, SettingsConflict):
            self._receive(result.current)
            self.status.emit("Settings changed elsewhere. Reopen the Always action to edit the latest settings.")
        else:
            self.status.emit(f"Always settings save could not be confirmed. {result}")
