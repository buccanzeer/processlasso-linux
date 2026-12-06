"""Structured machine/account draft controls for PLL-ACCOUNT.

Boundaries: controls return copied wire records, preserve untouched keys and values,
and validate changed fields before draft replacement. Input widgets retain raw errors.
The shared form owns stable scroll shells while their editable contents are rebuilt;
account forms own tabs that are rebuilt when a document is loaded. Collection returns
draft data without persisting it.
"""

import copy
import re
import uuid

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QPlainTextEdit, QPushButton, QScrollArea,
    QTabWidget, QVBoxLayout, QWidget,
)

from launch_options import parse_environment_assignments, parse_wrapper_commands
from gui.dialogs import AffinityDialog, NicePriorityDialog
from policy_models import AbsoluteNicePolicy, OffsetNicePolicy


# Specs name known wire fields only; untouched values and extension keys survive.
GENERAL = {
    "monitor": [("interval_ms", "Monitor interval (500–10000 ms)", "interval")],
    "cpu": [("default_affinity", "Default CPU affinity", "affinity")],
    "features": [(key, label, "bool") for key, label in (
        ("nvidia_mfg", "NVIDIA MFG"), ("scheduler_hints", "Scheduler hints"),
        ("launch_autofocus", "Launch autofocus"))],
    "scheduler": [("normal_preference", "Normal scheduler preference", "preference")],
}
PROBALANCE = [(key, label, kind) for key, label, kind in (
    ("enabled", "Enable ProBalance", "bool"),
    ("cpu_threshold_percent", "CPU threshold (%)", "percent"),
    ("restore_threshold_percent", "Restore threshold (%)", "percent"),
    ("consecutive_seconds", "Qualification (1–60 seconds)", "qualification"),
    ("restore_hysteresis_seconds", "Restore hysteresis (1–120 seconds)", "hysteresis"),
    ("nice_adjustment", "Nice adjustment", "adjustment"),
    ("nice_floor", "Nice floor", "nice_int"),
    ("exempt_patterns", "Exempt name patterns (one per line)", "lines"),
)]
GAME = [("ccd_preference", "Scheduler preference", "preference"),
        ("affinity", "CPU affinity", "affinity"), ("nice", "Nice priority", "nice"),
        ("wrappers", "Wrapper commands (outermost first)", "wrappers"),
        ("environment", "Environment (NAME=value per line)", "environment"),
        ("focus_game", "Focus once at launch", "bool"),
        ("mfg_auto", "Automatic MFG", "bool")]
PROFILE = [("name", "Profile name", "required"),
           ("source_aliases", "Source aliases (one per line)", "lines"),
           ("executable_aliases", "Executable aliases (one per line)", "lines")] + GAME[1:-1]
POLICY = [("process_name", "Exact process name", "required"),
          ("affinity", "Always affinity", "affinity"),
          ("nice", "Always nice", "policy_nice"),
          ("ionice_class", "I/O class (0–3)", "io_class"),
          ("ionice_level", "I/O level (0–7)", "io_level")]


class ValueField(QWidget):
    """Edit one setting and preserve untouched data when applying the draft."""

    changed = pyqtSignal()

    def __init__(self, key, kind, record, *, profile=False, parent=None):
        """Build direct controls without normalizing missing or saved values."""
        super().__init__(parent)
        self.key, self.kind = key, kind
        self.profile = profile
        self.edited = False
        self.choice = None
        self.inherit = None
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        value = record.get(key)
        if kind in ("bool", "preference"):
            self.choice = self._make_choice(value, key in record)
            layout.addWidget(self.choice, 1)
            return

        inherited = profile and kind in ("affinity", "nice", "wrappers", "environment")
        if inherited:
            self.inherit = QCheckBox("Inherit default")
            self.inherit.setChecked(key not in record or value == "inherit")
            layout.addWidget(self.inherit)
        controls = QWidget()
        inputs = QHBoxLayout(controls)
        inputs.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(controls, 1)

        self._nice = copy.deepcopy(value)
        if kind == "policy_nice" and value is not None:
            self._nice = {"type": record.get("nice_mode", "absolute"), "value": value,
                          "offset": record.get("nice_offset", 0),
                          "floor": record.get("nice_floor", -15),
                          "ceiling": record.get("nice_ceiling", 19)}
        if inherited and value in ("inherit", "disabled"):
            value = None
            self._nice = None
        text = "\n".join(value) if isinstance(value, list) and all(isinstance(v, str) for v in value) else (
            "" if value is None else str(value))
        if kind in ("lines", "wrappers", "environment"):
            self.input = QPlainTextEdit()
            self.input.setMaximumHeight(85)
            self.input.setPlainText(text)
        else:
            self.input = QLineEdit(text)
            if kind in ("affinity", "nice", "policy_nice", "io_class", "io_level"):
                self.input.setPlaceholderText("No policy")
        inputs.addWidget(self.input, 1)

        if kind in ("affinity", "nice", "policy_nice"):
            pick = QPushButton("Choose…")
            pick.clicked.connect(self._pick)
            inputs.addWidget(pick)
        if kind in ("nice", "policy_nice"):
            self.input.setReadOnly(True)
            clear = QPushButton("Clear")
            clear.clicked.connect(self._clear_nice)
            inputs.addWidget(clear)
        else:
            self.input.textChanged.connect(self._mark)
        if self.inherit is not None:
            controls.setDisabled(self.inherit.isChecked())
            self.inherit.toggled.connect(controls.setDisabled)
            self.inherit.toggled.connect(self._mark)

    def _make_choice(self, saved, present):
        """Offer actual settings choices and show a placeholder for unset or unknown values."""
        choice = QComboBox()
        if self.kind == "bool":
            if self.profile:
                choice.addItem("Inherit default", "inherit")
            choice.addItem("Enabled", True)
            choice.addItem("Disabled", False)
            if self.profile and (not present or saved in (None, "inherit")):
                index = choice.findData("inherit")
            else:
                index = choice.findData(saved) if type(saved) is bool else -1
        else:
            choice.addItem("Cache", "cache")
            choice.addItem("Frequency", "frequency")
            choice.addItem("Disabled", None)
            index = choice.findData(saved) if present else -1
        choice.setPlaceholderText("Unrecognized value" if present else "Default")
        choice.setCurrentIndex(index)
        choice.currentIndexChanged.connect(self._mark)
        return choice

    def _mark(self, *_):
        """Mark raw input dirty so invalid edits remain protected from stream refresh."""
        self.edited = True
        self.changed.emit()

    def _clear_nice(self):
        """Clear the configured nice policy and preserve other fields in the draft."""
        self._nice = None
        self.input.clear()
        self._mark()

    def _pick(self):
        """Use pure value dialogs; accepted values remain in the unsaved form draft."""
        if self.kind == "affinity":
            dialog = AffinityDialog(self.input.text(), self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self.input.setText(dialog.get_cpulist())
            return
        policy = self._nice if isinstance(self._nice, dict) else {"value": self._nice or 0}
        # Unrecognized saved values remain untouched until an explicit picker choice.
        def integer(key, fallback):
            """Seed a numeric picker only from a saved integer, retaining safe defaults."""
            value = policy.get(key, fallback)
            return value if type(value) is int else fallback

        dialog = NicePriorityDialog(
            current_nice=integer("value", 0), parent=self,
            initial_mode=policy.get("type", "absolute"), initial_offset=integer("offset", 0),
            initial_floor=integer("floor", -15), initial_ceiling=integer("ceiling", 19),
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._nice = ({"type": "offset", "offset": dialog.get_offset(),
                           "floor": dialog.get_floor(), "ceiling": dialog.get_ceiling()}
                          if dialog.get_mode() == "offset" else
                          {"type": "absolute", "value": dialog.get_nice()})
            self.input.setText(str(self._nice))
            self._mark()

    def apply(self, result):
        """Merge a validated changed value into a copied record, including flat nice fields."""
        if not self.edited:
            return
        if self.choice is not None:
            result[self.key] = self.choice.currentData()
            return
        if self.inherit is not None and self.inherit.isChecked():
            result[self.key] = "inherit"
            return

        kind = self.kind
        raw = self.input.toPlainText() if isinstance(self.input, QPlainTextEdit) else self.input.text().strip()
        if kind in ("affinity", "io_class", "io_level") and not raw:
            result[self.key] = "disabled" if self.profile else None
            return
        if kind in ("nice", "policy_nice") and self._nice is None:
            result[self.key] = "disabled" if self.profile else None
            return
        if kind in ("lines", "wrappers", "environment"):
            # Preserve literal environment values and quoted wrapper text in the wire draft.
            value = [line for line in raw.splitlines() if line.strip()]
            if not value and self.inherit is not None:
                result[self.key] = "disabled"
                return
            if kind == "wrappers":
                parse_wrapper_commands(value)
            elif kind == "environment":
                try:
                    parse_environment_assignments(value)
                except ValueError as exc:
                    raise ValueError(f"Environment entries must use NAME=value. {exc}") from exc
            else:
                value = [line.strip() for line in value]
        elif kind in ("nice", "policy_nice"):
            value = self._nice
            if not isinstance(value, dict):
                raise ValueError("Choose a nice policy.")
            if value.get("type") == "offset":
                OffsetNicePolicy(value.get("offset"), value.get("floor", -15), value.get("ceiling", 19))
            else:
                AbsoluteNicePolicy(value.get("value"))
            if kind == "policy_nice":
                result.update(nice=value.get("value", 0), nice_mode=value.get("type", "absolute"))
                if value.get("type") == "offset":
                    result.update(nice_offset=value["offset"], nice_floor=value.get("floor", -15),
                                  nice_ceiling=value.get("ceiling", 19))
                return
        elif kind in ("interval", "qualification", "hysteresis", "adjustment", "nice_int", "io_class", "io_level", "percent"):
            value = float(raw) if kind == "percent" else int(raw)
            bounds = {"interval": (500, 10000), "qualification": (1, 60), "hysteresis": (1, 120),
                      "adjustment": (0, 39), "nice_int": (-20, 19), "io_class": (0, 3),
                      "io_level": (0, 7), "percent": (0, 100)}[kind]
            if not bounds[0] <= value <= bounds[1]:
                raise ValueError(f"{self.key} must be between {bounds[0]} and {bounds[1]}.")
        else:
            value = raw
            if kind == "required" and not value:
                raise ValueError(f"{self.key} cannot be empty.")
            if kind == "affinity":
                for chunk in raw.split(","):
                    endpoints = [endpoint.strip() for endpoint in chunk.strip().split("-")]
                    if not 1 <= len(endpoints) <= 2 or any(
                        not re.fullmatch(r"[0-9]+", endpoint) for endpoint in endpoints
                    ):
                        raise ValueError("Use CPU IDs/ranges, for example 0-7,16-23.")
                    ends = [int(endpoint) for endpoint in endpoints]
                    if any(endpoint > 65535 for endpoint in ends):
                        raise ValueError("CPU IDs must be between 0 and 65535.")
                    if ends[0] > ends[-1]:
                        raise ValueError("CPU ranges must be ascending.")
        result[self.key] = copy.deepcopy(value)


class RecordForm(QWidget):
    """Collect changed fields into a deep copy while retaining unknown record keys."""

    changed = pyqtSignal()

    def __init__(self, record, specs, *, profile=False, parent=None):
        """Bind field specs to one record; no persistence or runtime operations are attached."""
        super().__init__(parent)
        self.original = copy.deepcopy(record)
        self.fields = {}
        layout = QFormLayout(self)
        for key, label, kind in specs:
            field = ValueField(key, kind, record, profile=profile)
            self.fields[key] = field
            layout.addRow(label, field)
            field.changed.connect(self.changed)

    def collect(self):
        """Validate changed fields and combined I/O policy; preserve raw input on errors."""
        result = copy.deepcopy(self.original)
        for field in self.fields.values():
            field.apply(result)
        io_class_field = self.fields.get("ionice_class")
        io_level_field = self.fields.get("ionice_level")
        if any(field is not None and field.edited for field in (io_class_field, io_level_field)):
            io_class, level = result.get("ionice_class"), result.get("ionice_level")
            if io_class is not None:
                if type(io_class) is not int or not 0 <= io_class <= 3:
                    raise ValueError("Choose an I/O class from 0 to 3 before setting its level.")
                if level is not None and (type(level) is not int or not 0 <= level <= 7):
                    raise ValueError("I/O level must be between 0 and 7, or disabled.")
            elif io_level_field is not None and io_level_field.edited and level is not None:
                raise ValueError("Choose an I/O class from 0 to 3 before setting its level.")
        return result


class RecordDialog(QDialog):
    """Validate an isolated record before replacing its ordered draft row."""

    def __init__(self, record, profile, parent=None, *, policy_fields=None):
        """Create a process policy or game profile editor without modifying its input."""
        super().__init__(parent)
        self.setWindowTitle("Game profile" if profile else "Saved process rule")
        specs = PROFILE if profile else POLICY
        if policy_fields is not None:
            specs = [spec for spec in specs if spec[0] in policy_fields]
        self.form = RecordForm(record, specs, profile=profile)
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.result_record = None
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(self.form)
        if policy_fields is not None:
            name = QLabel(record["process_name"])
            name.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(name)
        layout.addWidget(scroll)
        layout.addWidget(self.error)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        width, height = (850, 650) if policy_fields is None else (520, 210)
        self.resize(width, height)

    def accept(self):
        """Validate required profile data and assign missing legacy IDs only on acceptance."""
        try:
            result = self.form.collect()
            required = "name" if "name" in self.form.fields else "process_name"
            if not isinstance(result.get(required), str) or not result[required].strip():
                raise ValueError(f"{required} cannot be empty.")
            if required == "name":
                if "id" not in result:
                    result["id"] = str(uuid.uuid4())
                if not isinstance(result["id"], str) or not result["id"].strip():
                    raise ValueError("Profile ID must be a nonempty string.")
                for key in ("source_aliases", "executable_aliases"):
                    aliases = result.get(key, [])
                    if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
                        raise ValueError(f"{key} must contain one alias per line.")
        except (ValueError, TypeError) as exc:
            self.error.setText(str(exc))
            return
        self.result_record = result
        super().accept()


class RecordList(QWidget):
    """Own ordered record copies and explicit add/edit/remove/move draft operations."""

    changed = pyqtSignal()

    def __init__(self, records, parent=None):
        """Display stable IDs and names; edits preserve arbitrary per-record extensions."""
        super().__init__(parent)
        self.records = copy.deepcopy(records)
        self.list = QListWidget()
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Profile IDs remain stable. Launch wrappers still require account-local approval."))
        layout.addWidget(self.list)
        row = QHBoxLayout()
        for label, callback in (("Add…", self.add), ("Edit…", self.edit), ("Remove", self.remove),
                                ("Move up", lambda: self.move(-1)), ("Move down", lambda: self.move(1))):
            button = QPushButton(label)
            button.clicked.connect(callback)
            row.addWidget(button)
        layout.addLayout(row)
        self.list.itemDoubleClicked.connect(lambda _: self.edit())
        self.refresh()

    def refresh(self, selected=0):
        """Render ordered names and immutable IDs after a draft list mutation."""
        self.list.clear()
        for record in self.records:
            self.list.addItem(f"{record.get('name', '(unnamed)')}  ·  "
                              f"{record.get('id', 'legacy: no ID')}")
        self.list.setCurrentRow(min(selected, len(self.records) - 1))

    def add(self):
        """Append one accepted new record with a fresh stable ID."""
        record = {"id": str(uuid.uuid4())}
        dialog = RecordDialog(record, True, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.records.append(dialog.result_record)
            self.refresh(len(self.records) - 1)
            self.changed.emit()

    def edit(self):
        """Replace only the selected accepted record, preserving its stable ID."""
        index = self.list.currentRow()
        if index < 0:
            return
        dialog = RecordDialog(self.records[index], True, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.records[index] = dialog.result_record
            self.refresh(index)
            self.changed.emit()

    def remove(self):
        """Remove the selected draft row; parent discard remains available before save."""
        index = self.list.currentRow()
        if index >= 0:
            self.records.pop(index)
            self.refresh(index)
            self.changed.emit()

    def move(self, delta):
        """Move a selected record by one place without reordering its neighbors otherwise."""
        index = self.list.currentRow()
        target = index + delta
        if 0 <= index < len(self.records) and 0 <= target < len(self.records):
            self.records[index], self.records[target] = self.records[target], self.records[index]
            self.refresh(target)
            self.changed.emit()


class SharedSettingsForms(QWidget):
    """Hold one structured draft in stable machine views or account tabs."""

    changed = pyqtSignal()

    def __init__(self, parent=None, *, scope="shared"):
        """Create shared view shells or account tabs for one editable draft."""
        super().__init__(parent)
        self.scope = scope
        self.dirty = False
        self.original = {}
        self.sections = {}
        self.games = None
        self.machine_view = None
        self.probalance_view = None
        self.tabs = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        if scope == "shared":
            self.machine_view = QScrollArea(self)
            self.machine_view.setWidgetResizable(True)
            layout.addWidget(self.machine_view)
            # Keep this shell stable so it can be mounted in the top-level ProBalance page.
            self.probalance_view = QScrollArea(self)
            self.probalance_view.setWidgetResizable(True)
            self.probalance_view.hide()
        else:
            self.tabs = QTabWidget(self)
            layout.addWidget(self.tabs)

    def _mark(self):
        """Expose raw invalid form edits as dirty to the revision owner."""
        self.dirty = True
        self.changed.emit()

    def _page(self, title, widget):
        """Add an account form under its title in a resizable scroll area (PLL-ACCOUNT)."""
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(widget)
        self.tabs.addTab(scroll, title)

    def load(self, document):
        """Rebuild form contents while retaining shared scroll shells and wire extensions."""
        for name, value in document.items():
            if name != "process_policies" and not isinstance(value, dict):
                raise ValueError(f"{name} must be an object.")
        game = document.get("game_mode", {})
        records = game.get("games", [])
        if not isinstance(records, list) or not all(isinstance(row, dict) for row in records):
            raise ValueError("game_mode.games must be a list of objects.")
        self.original = copy.deepcopy(document)
        if self.tabs is not None:
            while self.tabs.count():
                widget = self.tabs.widget(0)
                self.tabs.removeTab(0)
                widget.deleteLater()
        self.sections = {}
        self.games = None
        if self.scope == "shared":
            general = QWidget()
            layout = QVBoxLayout(general)
            groups = (*GENERAL.items(), ("game_mode", GAME[:1]))
            labels = {"cpu": "CPU", "game_mode": "Machine game CCD"}
            for name, specs in groups:
                layout.addWidget(QLabel(labels.get(name, name.title())))
                form = RecordForm(document.get(name, {}), specs)
                self.sections[name] = form
                form.changed.connect(self._mark)
                layout.addWidget(form)
            layout.addStretch()
            self.machine_view.setWidget(general)
            probalance = RecordForm(document.get("probalance", {}), PROBALANCE)
            self.sections["probalance"] = probalance
            probalance.changed.connect(self._mark)
            self.probalance_view.setWidget(probalance)
        else:
            form = RecordForm(document.get("game_mode", {}), GAME[1:])
            self.sections["game_mode"] = form
            form.changed.connect(self._mark)
            self._page("My game defaults", form)
            self.games = RecordList(records)
            self.games.changed.connect(self._mark)
            self.tabs.addTab(self.games, "My game profiles")
        self.dirty = False

    def collect(self):
        """Collect changed scope controls, retaining untouched wire values (PLL-ACCOUNT)."""
        result = copy.deepcopy(self.original)
        for name, form in self.sections.items():
            value = form.collect()
            if value != form.original:
                result[name] = value
        if self.games is not None and self.games.records != self.original.get("game_mode", {}).get("games", []):
            result.setdefault("game_mode", {})["games"] = copy.deepcopy(self.games.records)
        return result
