"""Thin Qt editor/view over the shared Game Mode configuration model."""
from __future__ import annotations

import os

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QFormLayout, QComboBox, QLineEdit, QTableWidget,
    QTableWidgetItem, QLabel, QPushButton, QHBoxLayout, QDialog,
    QDialogButtonBox, QMessageBox, QAbstractItemView, QPlainTextEdit, QCheckBox,
    QHeaderView,
)
from gui.dialogs import AffinityDialog, NicePriorityDialog
from gui.mfg_dialog import MfgSetupDialog
import cpu_tools
import feature_flags
from game_focus import supported_session
from game_identity import learn_executable_alias
from game_mode import parse_environment_assignments, parse_wrapper_commands


class RunningGameProfileDialog(QDialog):
    """Edit the canonical profile backing one active Game Mode session."""

    def __init__(self, game, parent=None, *, full_config=None):
        """Build an editor for one saved or active game profile.

        ``game`` is updated by :meth:`update_game`; ``full_config`` supplies
        feature switches used to show and preserve gated profile policies.
        PLL-FLAGS-001 keeps hidden preference values intact.
        """
        super().__init__(parent)
        self._feature_config = full_config if full_config is not None else {}
        self.setWindowTitle(f"Game Mode Profile — {game.get('name', 'Game')}")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name = QLineEdit(game.get("name", ""))
        self.affinity_mode = QComboBox()
        self.affinity_mode.addItems(["Inherit default", "Disabled", "Custom"])
        self.affinity = QLineEdit()
        self.affinity.setReadOnly(True)
        self.affinity.setPlaceholderText("Example: 0-7,16-23")
        self.affinity_pick = QPushButton("Pick CPUs…")
        self.affinity_pick.clicked.connect(self._pick_affinity)
        affinity = game.get("affinity", "inherit")
        if affinity == "inherit":
            self.affinity_mode.setCurrentIndex(0)
        elif affinity in ("disabled", None, ""):
            self.affinity_mode.setCurrentIndex(1)
        else:
            self.affinity_mode.setCurrentIndex(2)
            self.affinity.setText(str(affinity))

        self.nice_mode = QComboBox()
        self.nice_mode.addItems(["Inherit default", "Disabled", "Absolute", "Offset"])
        self.nice_value = QLineEdit()
        self.nice_value.setReadOnly(True)
        self.nice_value.setPlaceholderText("No custom nice policy")
        self.nice_pick = QPushButton("Pick priority…")
        self.nice_pick.clicked.connect(self._pick_nice)
        nice = game.get("nice", "inherit")
        self._nice_policy = (
            nice if isinstance(nice, dict)
            else {"type": "absolute", "value": nice} if isinstance(nice, int)
            else None
        )
        if nice == "inherit":
            self.nice_mode.setCurrentIndex(0)
        elif nice in ("disabled", None, ""):
            self.nice_mode.setCurrentIndex(1)
        elif isinstance(nice, dict) and nice.get("type") == "offset":
            self.nice_mode.setCurrentIndex(3)
            self.nice_value.setText(GameModeTab._nice_text(nice))
        else:
            self.nice_mode.setCurrentIndex(2)
            value = nice.get("value", 0) if isinstance(nice, dict) else nice
            self.nice_value.setText(GameModeTab._nice_text(
                nice if isinstance(nice, dict) else {"type": "absolute", "value": value}
            ))

        self.source_aliases = QLineEdit(", ".join(game.get("source_aliases", [])))
        self.executable_aliases = QLineEdit(", ".join(game.get("executable_aliases", [])))
        self.wrappers_mode = QComboBox()
        self.environment_mode = QComboBox()
        self.wrappers = QPlainTextEdit()
        self.environment = QPlainTextEdit()
        for key, mode, editor in (
            ("wrappers", self.wrappers_mode, self.wrappers),
            ("environment", self.environment_mode, self.environment),
        ):
            mode.addItems(["Inherit default", "Disabled", "Custom"])
            value = game.get(key, "inherit")
            mode.setCurrentIndex(0 if value == "inherit" else
                                 1 if value == "disabled" else 2)
            if isinstance(value, list):
                editor.setPlainText("\n".join(value))
            editor.setMaximumHeight(90)
            mode.currentIndexChanged.connect(self._update_picker_state)
        self.wrappers.setPlaceholderText("One wrapper command per line, outermost first")
        self.wrappers.setToolTip("Custom wrappers replace defaults; Disabled skips all default wrappers.")
        self.environment.setPlaceholderText("One NAME=value assignment per line")
        self.environment.setToolTip("Custom assignments replace defaults; Disabled adds no overrides. Inherited process variables remain.")
        self.focus_game = QComboBox()
        self.focus_game.addItem("Inherit default", "inherit")
        self.focus_game.addItem("Enabled", True)
        self.focus_game.addItem("Disabled", False)
        focus_game = game.get("focus_game", "inherit")
        self.focus_game.setCurrentIndex(1 if focus_game is True else
                                       2 if focus_game is False else 0)
        self.focus_game.setToolTip(
            "Next launch only. Focus the game window once on KDE Wayland, "
            "waiting up to 60 seconds; this can take focus from another app "
            "during startup. No continuous focus enforcement."
        )
        form.addRow("Profile name", self.name)
        form.addRow("Affinity policy", self.affinity_mode)
        affinity_row = QHBoxLayout()
        affinity_row.addWidget(self.affinity)
        affinity_row.addWidget(self.affinity_pick)
        form.addRow("Custom affinity", affinity_row)
        form.addRow("Nice policy", self.nice_mode)
        nice_row = QHBoxLayout()
        nice_row.addWidget(self.nice_value)
        nice_row.addWidget(self.nice_pick)
        form.addRow("Nice value", nice_row)
        form.addRow("Launch wrapper policy", self.wrappers_mode)
        form.addRow("Launch wrappers", self.wrappers)
        form.addRow("Environment policy", self.environment_mode)
        form.addRow("Environment assignments", self.environment)
        form.addRow("Focus game window at launch", self.focus_game)
        form.setRowVisible(self.focus_game, feature_flags.feature_enabled(
            self._feature_config, "launch_autofocus") and supported_session(os.environ))
        form.addRow("Source aliases", self.source_aliases)
        form.addRow("Executable aliases", self.executable_aliases)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save |
            QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.affinity_mode.currentIndexChanged.connect(self._update_picker_state)
        self.nice_mode.currentIndexChanged.connect(self._update_picker_state)
        self._update_picker_state()

    def _update_picker_state(self):
        self.affinity.setEnabled(self.affinity_mode.currentIndex() == 2)
        self.affinity_pick.setEnabled(self.affinity_mode.currentIndex() == 2)
        custom_nice = self.nice_mode.currentIndex() in (2, 3)
        self.nice_value.setEnabled(custom_nice)
        self.nice_pick.setEnabled(custom_nice)
        self.wrappers.setEnabled(self.wrappers_mode.currentIndex() == 2)
        self.environment.setEnabled(self.environment_mode.currentIndex() == 2)

    def _pick_affinity(self):
        dialog = AffinityDialog(self.affinity.text(), self, self.name.text().strip())
        if dialog.exec() == AffinityDialog.DialogCode.Accepted:
            self.affinity.setText(dialog.get_cpulist())

    def _pick_nice(self):
        policy = self._nice_policy or {"type": "absolute", "value": 0}
        mode = "offset" if self.nice_mode.currentIndex() == 3 else "absolute"
        dialog = NicePriorityDialog(
            current_nice=int(policy.get("value", 0)), parent=self,
            title_suffix=self.name.text().strip(), initial_mode=mode,
            initial_offset=int(policy.get("offset", 0)),
            initial_floor=int(policy.get("floor", -15)),
            initial_ceiling=int(policy.get("ceiling", 19)),
        )
        if dialog.exec() != NicePriorityDialog.DialogCode.Accepted:
            return
        if dialog.get_mode() == "offset":
            self._nice_policy = {"type": "offset", "offset": dialog.get_offset(),
                                 "floor": dialog.get_floor(),
                                 "ceiling": dialog.get_ceiling()}
            self.nice_mode.setCurrentIndex(3)
        else:
            self._nice_policy = {"type": "absolute", "value": dialog.get_nice()}
            self.nice_mode.setCurrentIndex(2)
        self.nice_value.setText(GameModeTab._nice_text(self._nice_policy))

    def update_game(self, game):
        """Validate edited fields and write them into ``game``.

        Focus policy is copied only while launch autofocus is effectively
        enabled, preserving its saved value while the control is hidden.
        Invalid names or policies raise ``ValueError`` before profile update.
        """
        name = self.name.text().strip()
        if not name:
            raise ValueError("Profile name cannot be empty")
        affinity_mode = self.affinity_mode.currentIndex()
        if affinity_mode == 0:
            affinity = "inherit"
        elif affinity_mode == 1:
            affinity = "disabled"
        else:
            affinity = self.affinity.text().strip()
            if not affinity:
                raise ValueError("Enter a custom CPU affinity")

        nice_mode = self.nice_mode.currentIndex()
        if nice_mode == 0:
            nice = "inherit"
        elif nice_mode == 1:
            nice = "disabled"
        else:
            if self._nice_policy is None:
                raise ValueError("Choose a nice priority")
            nice = self._nice_policy
        launch = {}
        for key, mode, editor, validate in (
            ("wrappers", self.wrappers_mode, self.wrappers, parse_wrapper_commands),
            ("environment", self.environment_mode, self.environment, parse_environment_assignments),
        ):
            if mode.currentIndex() == 0:
                launch[key] = "inherit"
            elif mode.currentIndex() == 1:
                launch[key] = "disabled"
            else:
                entries = [line.strip() for line in editor.toPlainText().splitlines() if line.strip()]
                validate(entries)
                launch[key] = entries
        if feature_flags.feature_enabled(self._feature_config, "launch_autofocus"):
            game["focus_game"] = self.focus_game.currentData()
        game.update({
            "name": name,
            "affinity": affinity,
            "nice": nice,
            **launch,
            "source_aliases": [x.strip() for x in self.source_aliases.text().split(",") if x.strip()],
            "executable_aliases": [x.strip().casefold() for x in self.executable_aliases.text().split(",") if x.strip()],
        })


class GameModeTab(QWidget):
    settings_changed = pyqtSignal(dict)

    def __init__(self, game_config, sessions, parent=None, *, full_config=None):
        """Build the Game Mode editor over defaults and active sessions.

        ``game_config`` is the mutable Game Mode section, ``sessions`` supplies
        live session data, and ``full_config`` supplies feature gates. The tab
        emits ``settings_changed`` with updated game defaults.
        """
        super().__init__(parent)
        self._config = game_config
        self._feature_config = full_config if full_config is not None else {"game_mode": game_config}
        self._sessions = sessions
        self._known_session_tokens: set[str] = set()
        self._session_flash_generation = 0
        self._session_flash_pending = False
        layout = QVBoxLayout(self)
        self._mode_indicator = QLabel()
        self._mode_indicator.setObjectName("gameModeIndicator")
        layout.addWidget(self._mode_indicator)
        layout.addWidget(QLabel(
            "Usage: processlasso-linux-game %command%"
        ))
        policy_note = QLabel(
            "Affinity and nice are applied once to the launch process and inherited "
            "by the game. They are not continuously forced; use a process Always "
            "policy for an ongoing affinity boundary or nice policy."
        )
        policy_note.setWordWrap(True)
        layout.addWidget(policy_note)
        form = QFormLayout()
        self._defaults_form = form
        self._ccd = QComboBox()
        self._ccd.addItem("Disabled", None)
        configured_mode = game_config.get("ccd_preference", "cache")
        for mode in cpu_tools.get_available_x3d_modes():
            label = (
                f"{mode.value} (recommended)"
                if mode.value == "cache" else mode.value
            )
            self._ccd.addItem(label, mode.value)
        configured_index = self._ccd.findData(configured_mode)
        if configured_index >= 0:
            self._ccd.setCurrentIndex(configured_index)
        self._affinity = QLineEdit(game_config.get("affinity") or "")
        self._affinity.setReadOnly(True)
        self._affinity.setPlaceholderText("Disabled (example: 0-7,16-23)")
        self._affinity.setToolTip(
            "Exact launch mask inherited by wrappers and the game; Game Mode does "
            "not prevent the game from changing thread masks later."
        )
        self._nice = QLineEdit(self._nice_text(game_config.get("nice")))
        self._nice.setReadOnly(True)
        self._nice.setPlaceholderText("Disabled; integer or offset:+5")
        self._nice.setToolTip(
            "One-time launch nice value. Offsets use the wrapper's inherited nice "
            "as their baseline and are clamped to the configured bounds."
        )
        self._wrappers = QPlainTextEdit()
        self._wrappers.setPlainText("\n".join(game_config.get("wrappers", [])))
        self._wrappers.setPlaceholderText("One wrapper command per line, such as gamemoderun")
        self._wrappers.setMaximumHeight(90)
        self._wrappers.setToolTip(
            "Commands prepended in order before the game; the first line is outermost."
        )
        self._environment = QPlainTextEdit()
        self._environment.setPlainText("\n".join(game_config.get("environment", [])))
        self._environment.setPlaceholderText("One NAME=value assignment per line")
        self._environment.setMaximumHeight(90)
        self._environment.setToolTip(
            "Environment variables applied by processlasso-linux-game before the game starts."
        )
        self._focus_game = QCheckBox("Focus game window once at launch (KDE Wayland)")
        self._focus_game.setChecked(game_config.get("focus_game") is True)
        self._focus_game.setToolTip(
            "Next launch only. Wait up to 60 seconds for the game window, then "
            "focus once. Per-game profiles can override this default; "
            "this can take focus from another app during startup. "
            "KDE Wayland only; focus is not continuously enforced."
        )
        affinity_row = QHBoxLayout()
        affinity_row.addWidget(self._affinity)
        affinity_pick = QPushButton("Pick CPUs…")
        affinity_pick.clicked.connect(self._pick_default_affinity)
        affinity_clear = QPushButton("Disable")
        affinity_clear.clicked.connect(self._affinity.clear)
        affinity_row.addWidget(affinity_pick)
        affinity_row.addWidget(affinity_clear)
        nice_row = QHBoxLayout()
        nice_row.addWidget(self._nice)
        nice_pick = QPushButton("Pick priority…")
        nice_pick.clicked.connect(self._pick_default_nice)
        nice_clear = QPushButton("Disable")
        nice_clear.clicked.connect(self._nice.clear)
        nice_row.addWidget(nice_pick)
        nice_row.addWidget(nice_clear)
        form.addRow("Game Mode CCD preference", self._ccd)
        form.addRow("Default game affinity", affinity_row)
        form.addRow("Default nice policy", nice_row)
        form.addRow("Launch wrappers (outermost first)", self._wrappers)
        form.addRow("Game environment", self._environment)
        self._mfg_auto = QCheckBox(
            "Automatically enable DLSS Multi Frame Generation when supported")
        self._mfg_auto.setChecked(game_config.get("mfg_auto") is True)
        self._mfg_auto.setToolTip(
            "Next launch only. Automatically detect supported Windows x64 games "
            "through Wine/Proton; skip native games, uncertain executables, and "
            "known anti-cheat markers. The runtime is downloaded and verified on "
            "the first eligible launch. Per-game Enabled or Disabled overrides "
            "this global setting; Use global automatic setting inherits it."
        )
        form.addRow(self._mfg_auto)
        form.addRow(self._focus_game)
        layout.addLayout(form)
        self._default_errors = {}
        self._defaults_status = QLabel()
        self._defaults_status.setWordWrap(True)
        self._defaults_status.hide()
        layout.addWidget(self._defaults_status)

        layout.addWidget(QLabel("Game profiles and aliases"))
        self._games = QTableWidget(0, 7)
        self._games.setHorizontalHeaderLabels([
            "Name", "Source aliases", "Executable aliases", "Affinity", "Nice",
            "Launch wrappers", "Game environment",
        ])
        header = self._games.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
        self._games.setSortingEnabled(True)
        self._games.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._games.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._games.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._games.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._games.cellDoubleClicked.connect(
            lambda selected_row, _column: self._edit_selected_profile(selected_row)
        )
        layout.addWidget(self._games)
        row = QHBoxLayout()
        edit_profile = QPushButton("Edit Selected Profile…")
        edit_profile.clicked.connect(lambda: self._edit_selected_profile())
        merge = QPushButton("Merge selected identities")
        merge.setToolTip(
            "Keep the first selected profile and its settings, combine aliases "
            "from the other selected profiles into it, then remove those profiles."
        )
        merge.clicked.connect(self._merge_selected)
        row.addWidget(edit_profile)
        self._mfg_setup = QPushButton("MFG Setup…")
        self._mfg_setup.clicked.connect(self._setup_selected_mfg)
        row.addWidget(self._mfg_setup)
        row.addWidget(merge)
        delete_profile = QPushButton("Delete Selected Profile(s)…")
        delete_profile.clicked.connect(self._delete_selected_profiles)
        row.addWidget(delete_profile)
        row.addStretch()
        layout.addLayout(row)
        self._active_heading = QLabel("Games currently running with Game Mode")
        layout.addWidget(self._active_heading)
        self._active = QTableWidget(0, 5)
        self._active.setHorizontalHeaderLabels(
            ["Game", "Root PID", "Affinity", "Nice", "Command"]
        )
        self._active.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._active.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._active.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._active.setHorizontalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self._active.horizontalScrollBar().setSingleStep(12)
        self._active.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        self._active.verticalScrollBar().setSingleStep(12)
        layout.addWidget(self._active)
        active_actions = QHBoxLayout()
        self._create_running_profile = QPushButton(
            "Create / Edit Profile for Selected Game"
        )
        self._create_running_profile.clicked.connect(self._profile_for_running_game)
        active_actions.addWidget(self._create_running_profile)
        active_actions.addStretch()
        layout.addLayout(active_actions)
        self.set_feature_config(self._feature_config)
        self.refresh()
        # Connect only after initialization so opening the tab never saves.
        for field, signal in (
            ("ccd_preference", self._ccd.currentIndexChanged),
            ("affinity", self._affinity.textChanged),
            ("nice", self._nice.textChanged),
            ("wrappers", self._wrappers.textChanged),
            ("environment", self._environment.textChanged),
            ("focus_game", self._focus_game.toggled),
            ("mfg_auto", self._mfg_auto.toggled),
        ):
            signal.connect(lambda *_, field=field: self._save_default(field))

    def _save_default(self, field, *, nice_policy=None):
        """Save one valid edit, retaining invalid text and unrelated preferences.

        Text validation stays inline because partial input is expected while
        typing. Feature-gated values remain intact while their controls are off.
        """
        gate = {"ccd_preference": "scheduler_hints",
                "focus_game": "launch_autofocus", "mfg_auto": "nvidia_mfg"}.get(field)
        if gate and not feature_flags.feature_enabled(self._feature_config, gate):
            return
        try:
            if field == "ccd_preference":
                value = self._ccd.currentData()
            elif field == "affinity":
                value = self._affinity.text().strip() or None
            elif field == "nice":
                value = nice_policy if nice_policy is not None else self._parse_nice(self._nice.text())
            elif field in ("wrappers", "environment"):
                editor = self._wrappers if field == "wrappers" else self._environment
                value = [line.strip() for line in editor.toPlainText().splitlines() if line.strip()]
                validator = parse_wrapper_commands if field == "wrappers" else parse_environment_assignments
                validator(value)
            else:
                value = getattr(self, "_" + field).isChecked()
        except ValueError as exc:
            self._default_errors[field] = f"{field.capitalize()} not saved: {exc}"
        else:
            self._default_errors.pop(field, None)
            if self._config.get(field) != value:
                self._config[field] = value
                self.settings_changed.emit(self._config)
        self._defaults_status.setText("\n".join(self._default_errors.values()))
        self._defaults_status.setVisible(bool(self._default_errors))

    def set_feature_config(self, full_config):
        """Refresh optional rows from the full config without changing drafts.

        Each supported policy group follows its effective feature flag; focus
        also requires a KDE Wayland session. PLL-FLAGS-001 retains hidden values.
        """
        self._feature_config = full_config
        scheduler = feature_flags.feature_enabled(full_config, "scheduler_hints")
        mfg = feature_flags.feature_enabled(full_config, "nvidia_mfg")
        self._defaults_form.setRowVisible(self._ccd, scheduler)
        self._defaults_form.setRowVisible(self._mfg_auto, mfg)
        self._mfg_setup.setVisible(mfg)
        self._defaults_form.setRowVisible(
            self._focus_game, feature_flags.feature_enabled(full_config, "launch_autofocus")
            and supported_session(os.environ),
        )

    @staticmethod
    def _nice_text(value):
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, int):
            return str(value)
        if value.get("type") == "offset":
            return f"offset:{value.get('offset', 0)}"
        return str(value.get("value", ""))

    @staticmethod
    def _parse_nice(text):
        text = text.strip()
        if not text:
            return None
        if text.startswith("offset:"):
            return {"type": "offset", "offset": int(text.split(":", 1)[1]),
                    "floor": -15, "ceiling": 19}
        return {"type": "absolute", "value": int(text)}

    def _apply(self):
        """Validate and emit Game Mode defaults, including global MFG opt-in.

        Kept for callers applying a complete defaults form; interactive edits
        save independently through :meth:`_save_default`.
        Hidden hardware preferences are retained unchanged (PLL-FLAGS-001).
        """
        if feature_flags.feature_enabled(self._feature_config, "scheduler_hints"):
            self._config["ccd_preference"] = self._ccd.currentData()
        self._config["affinity"] = self._affinity.text().strip() or None
        try:
            self._config["nice"] = self._parse_nice(self._nice.text())
        except ValueError:
            return
        wrappers = [
            line.strip() for line in self._wrappers.toPlainText().splitlines()
            if line.strip()
        ]
        try:
            parse_wrapper_commands(wrappers)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Launch Wrapper", str(exc))
            return
        self._config["wrappers"] = wrappers
        environment = [
            line.strip() for line in self._environment.toPlainText().splitlines()
            if line.strip()
        ]
        try:
            parse_environment_assignments(environment)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Game Mode Environment", str(exc))
            return
        self._config["environment"] = environment
        if feature_flags.feature_enabled(self._feature_config, "launch_autofocus"):
            self._config["focus_game"] = self._focus_game.isChecked()
        if feature_flags.feature_enabled(self._feature_config, "nvidia_mfg"):
            self._config["mfg_auto"] = self._mfg_auto.isChecked()
        self.settings_changed.emit(self._config)

    def _pick_default_affinity(self):
        dialog = AffinityDialog(self._affinity.text(), self, "Game Mode Default")
        if dialog.exec() == AffinityDialog.DialogCode.Accepted:
            self._affinity.setText(dialog.get_cpulist())

    def _pick_default_nice(self):
        policy = self._config.get("nice") or {"type": "absolute", "value": 0}
        if isinstance(policy, int):
            policy = {"type": "absolute", "value": policy}
        dialog = NicePriorityDialog(
            current_nice=int(policy.get("value", 0)), parent=self,
            title_suffix="Game Mode Default",
            initial_mode=policy.get("type", "absolute"),
            initial_offset=int(policy.get("offset", 0)),
            initial_floor=int(policy.get("floor", -15)),
            initial_ceiling=int(policy.get("ceiling", 19)),
        )
        if dialog.exec() != NicePriorityDialog.DialogCode.Accepted:
            return
        if dialog.get_mode() == "offset":
            policy = {"type": "offset", "offset": dialog.get_offset(),
                      "floor": dialog.get_floor(), "ceiling": dialog.get_ceiling()}
        else:
            policy = {"type": "absolute", "value": dialog.get_nice()}
        # Keep the full offset bounds; the display text only contains the offset.
        self._nice.blockSignals(True)
        self._nice.setText(self._nice_text(policy))
        self._nice.blockSignals(False)
        self._save_default("nice", nice_policy=policy)

    def refresh(self):
        selected_token = None
        selected = self._active.selectedItems()
        if selected:
            selected_token = selected[0].data(256)
        games = self._config.get("games", [])
        # Sorting during insertion can move a partially populated row.
        selected_profiles = set(self._selected_profile_indices())
        self._games.setSortingEnabled(False)
        self._games.setRowCount(len(games))
        for row, game in enumerate(games):
            values = [game.get("name", ""), ", ".join(game.get("source_aliases", [])),
                      ", ".join(game.get("executable_aliases", [])),
                      str(game.get("affinity", "inherit")), self._nice_text(game.get("nice", "inherit"))]
            for field in ("wrappers", "environment"):
                policy = game.get(field, "inherit")
                values.append("Inherit" if policy == "inherit" else
                              "Disabled" if policy == "disabled" or policy == [] else
                              "Override")
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, row)
                if column in (3, 4):
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self._games.setItem(row, column, item)
        self._games.setSortingEnabled(True)
        self._games.clearSelection()
        for row in range(self._games.rowCount()):
            if self._profile_index(row) in selected_profiles:
                self._games.selectionModel().select(
                    self._games.model().index(row, 0),
                    self._games.selectionModel().SelectionFlag.Select
                    | self._games.selectionModel().SelectionFlag.Rows,
                )
        sessions = list(self._sessions.sessions.values())
        session_tokens = {session["token"] for session in sessions}
        if session_tokens - self._known_session_tokens:
            self._queue_or_flash_new_game_session()
        self._known_session_tokens = session_tokens
        if sessions:
            count = len(sessions)
            suffix = "session" if count == 1 else "sessions"
            self._mode_indicator.setText(
                f"● Game Mode enabled — {count} active {suffix}"
            )
            self._mode_indicator.setStyleSheet(
                "color: #22ff66; font-weight: 800; padding: 4px 0;"
            )
        else:
            # A hidden tab may have queued a flash for a session that has since
            # ended. Do not replay that stale notification when the tab opens.
            self._session_flash_pending = False
            self._mode_indicator.setText("○ Game Mode inactive")
            self._mode_indicator.setStyleSheet(
                "color: rgba(205,214,244,0.65); font-weight: 600; padding: 4px 0;"
            )
        self._active.setRowCount(len(sessions))
        for row, session in enumerate(sessions):
            policy = session.get("policy", {})
            values = [session["game_name"], str(session["root_pid"]),
                      str(policy.get("affinity") or "Disabled"),
                      self._nice_text(policy.get("nice")) or "Disabled",
                      " ".join(session.get("argv", []))]
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setData(256, session["token"])
                self._active.setItem(row, column, item)
            if selected_token == session["token"]:
                self._active.selectRow(row)
        self._create_running_profile.setEnabled(bool(sessions))

    def _can_show_session_flash(self):
        window = self.window()
        return (
            self.isVisible()
            and window.isVisible()
            and not window.isMinimized()
        )

    def _queue_or_flash_new_game_session(self):
        if self._can_show_session_flash():
            self._session_flash_pending = False
            self._flash_new_game_session()
        else:
            self._session_flash_pending = True

    def _consume_pending_session_flash(self):
        if self._session_flash_pending and self._can_show_session_flash():
            self._session_flash_pending = False
            self._flash_new_game_session()

    def showEvent(self, event):
        super().showEvent(event)
        # Run after Qt finishes making the tab/window visible.
        QTimer.singleShot(0, self._consume_pending_session_flash)

    def _flash_new_game_session(self):
        """Briefly highlight the active-session area for each new session."""
        self._session_flash_generation += 1
        generation = self._session_flash_generation
        self._active_heading.setStyleSheet(
            "color: #22ff66; font-weight: 800; "
            "background: rgba(34,255,102,0.18); padding: 5px;"
        )
        self._active.setStyleSheet(
            "QTableWidget { border: 2px solid #22ff66; "
            "background: rgba(34,255,102,0.08); }"
        )

        def clear_flash():
            if generation != self._session_flash_generation:
                return
            self._active_heading.setStyleSheet("")
            self._active.setStyleSheet("")

        QTimer.singleShot(1200, clear_flash)

    def _profile_for_running_game(self):
        """Open the canonical profile editor for the selected active session.

        The full configuration is passed through so hidden feature preferences
        remain preserved when the editor saves other profile fields.
        """
        row = self._active.currentRow()
        if row < 0:
            QMessageBox.information(self, "Game Mode Profile",
                                    "Select a running game first.")
            return
        token = self._active.item(row, 0).data(256)
        session = self._sessions.sessions.get(token)
        if not session or not session.get("game_id"):
            QMessageBox.warning(
                self, "Game Mode Profile",
                "This session has an ambiguous identity. Edit or merge its aliases first.",
            )
            return
        game = next((game for game in self._config.get("games", [])
                     if game.get("id") == session["game_id"]), None)
        if game is None:
            QMessageBox.warning(self, "Game Mode Profile",
                                "The canonical game profile could not be found.")
            return
        dialog = RunningGameProfileDialog(game, self, full_config=self._feature_config)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            dialog.update_game(game)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Game Mode Profile", str(exc))
            return
        # A generic launcher such as Wine is not itself safe to use as a game
        # identity.  Retain the actual executable from the selected session so
        # creating or renaming its profile does not leave the profile detached
        # from the command that created it.
        learn_executable_alias(game, session.get("argv", []))
        self.settings_changed.emit(self._config)
        self.refresh()

    def _profile_index(self, row):
        """Resolve a sorted display row to its catalog entry."""
        item = self._games.item(row, 0) if row >= 0 else None
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else -1

    def _selected_profile_indices(self):
        """Return catalog indices in display order for profile actions."""
        return [self._profile_index(row) for row in sorted(
            {index.row() for index in self._games.selectedIndexes()})]

    def _edit_selected_profile(self, selected_row=None):
        """Open the selected catalog profile with current feature context.

        ``selected_row`` overrides the current table selection; invalid rows
        produce an informational message and do not change the catalog.
        """
        row = self._games.currentRow() if selected_row is None else selected_row
        row = self._profile_index(row)
        games = self._config.get("games", [])
        if row < 0 or row >= len(games):
            QMessageBox.information(self, "Game Mode Profile",
                                    "Select a game profile first.")
            return
        game = games[row]
        dialog = RunningGameProfileDialog(game, self, full_config=self._feature_config)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            dialog.update_game(game)
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid Game Mode Profile", str(exc))
            return
        self.settings_changed.emit(self._config)
        self.refresh()

    def _delete_selected_profiles(self):
        rows = self._selected_profile_indices()
        games = self._config.get("games", [])
        if not rows:
            QMessageBox.information(self, "Delete Game Mode Profile",
                                    "Select a game profile first.")
            return
        names = "\n".join(games[row].get("name", "Game") for row in rows)
        answer = QMessageBox.question(
            self, "Delete Game Mode Profile",
            f"Delete these profiles and their saved settings?\n\n{names}\n\n"
            "Running games keep their current launch policy. A new default "
            "profile will be created next time the game launches.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        for row in sorted(rows, reverse=True):
            games.pop(row)
        self.settings_changed.emit(self._config)
        self.refresh()

    def _merge_selected(self):
        rows = self._selected_profile_indices()
        if len(rows) < 2:
            return
        games = self._config.get("games", [])
        target = games[rows[0]]
        sources = [games[row] for row in rows[1:]]
        for row in sorted(rows[1:], reverse=True):
            games.pop(row)
        for source in sources:
            for field in ("source_aliases", "executable_aliases"):
                target[field] = list(dict.fromkeys(target.get(field, []) + source.get(field, [])))
        self.settings_changed.emit(self._config)
        self.refresh()

    def _setup_selected_mfg(self):
        """Open MFG Setup for one selected profile and pass its session argv snapshots.

        Requires exactly one valid selected row. The dialog receives the profile
        UUID and only sessions whose ``game_id`` matches that UUID.
        The effective MFG gate is checked on invocation (PLL-FLAGS-001), so a
        stale action cannot open setup after support or policy has changed.
        """
        if not feature_flags.feature_enabled(self._feature_config, "nvidia_mfg"):
            return
        rows = set(self._selected_profile_indices())
        games = self._config.get("games", [])
        if len(rows) != 1 or not 0 <= next(iter(rows)) < len(games):
            QMessageBox.information(self, "MFG Setup", "Select exactly one game profile first.")
            return
        profile = games[next(iter(rows))]
        argvs = [session.get("argv", []) for session in self._sessions.sessions.values()
                 if session.get("game_id") == profile.get("id")]
        MfgSetupDialog(profile, session_argvs=argvs, parent=self).exec()
