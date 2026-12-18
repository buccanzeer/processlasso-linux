"""Expandable process rows and read-only thread details from the shared daemon."""

from functools import lru_cache
import pwd

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QAbstractItemView, QHeaderView, QTreeWidget, QTreeWidgetItem


@lru_cache(maxsize=256)
def _owner_name(uid: int) -> str:
    """Resolve a real UID for display, with a numeric fallback for unknown accounts."""
    try:
        return pwd.getpwuid(uid).pw_name
    except (KeyError, OSError):
        return str(uid)


def _process_badges(process):
    """Show concurrent game and observed ProBalance states on the same row."""
    badges = []
    if process.in_game:
        badges.append("🔥 Game")
    if process.probalance_status in ("throttled", "restoring"):
        badges.append("⏸ Throttled")
    return " · ".join(badges) or "—"


def _nice_policy_value(policy):
    """Display the saved absolute value or offset and its limits."""
    if policy is None:
        return "—"
    if policy.kind == "absolute":
        return policy.value
    return f"{policy.value:+d} [{policy.floor}, {policy.ceiling}]"


def _affinity_hint(process):
    """Explain what the current CPU set covers, including per-thread variation."""
    if not process.current_affinity:
        return "No CPU set was readable for this process."
    hint = f"CPU set for the process and all its threads: {process.current_affinity}."
    if process.affinity_variants:
        hint += (f" Its threads use {process.affinity_variants} different CPU sets;"
                 " expand the row to see each thread's own CPU set.")
    return hint


def _io_reading(value):
    """Show an observed I/O priority as class/level, or a dash when it could not be read."""
    return "—" if value is None else f"{value[0]}/{value[1]}"


def _io_rule_value(rule):
    """Show a saved I/O priority rule with the level Linux applies when one is omitted."""
    if rule is None:
        return "—"
    cls, level = rule
    return f"{cls}/{level if level is not None else (4 if cls == 2 else 0)}"


def _io_hint(process):
    """Explain whose I/O priority the row reports and what an unset value means."""
    if process.current_ionice is None:
        return "No I/O priority could be read for this process."
    hint = f"I/O priority of the process leader: {process.current_ionice[0]}/" \
           f"{process.current_ionice[1]}."
    if process.current_ionice[0] == 0:
        hint += " 0/0 means no explicit I/O priority was ever set, so Linux applies its default."
    return hint + " Each thread reports its own priority in its expanded row."


def _set_cells(item, values):
    for column, value in enumerate(values):
        item.setData(column, Qt.ItemDataRole.DisplayRole, value)


def _cpu_percent(thread, previous, elapsed):
    """A recycled TID, a missing interval or a reset counter needs a fresh baseline."""
    if (previous is None or previous.start_time_ticks != thread.start_time_ticks
            or elapsed <= 0 or thread.cpu_seconds < previous.cpu_seconds):
        return "—"
    return round(min(100.0, 100 * (thread.cpu_seconds - previous.cpu_seconds) / elapsed), 1)


class _ProcessItem(QTreeWidgetItem):
    """One immutable process identity. Only expanded items retain thread samples."""

    def __init__(self, identity):
        super().__init__()
        self.identity = identity
        self.process = None
        self.token = None
        self.previous = None
        self.children = {}
        self.setChildIndicatorPolicy(QTreeWidgetItem.ChildIndicatorPolicy.ShowIndicator)
        self.setToolTip(1, "Double-click to show or hide threads.")

    def update_process(self, process):
        self.process = process
        _set_cells(self, (
            process.pid, process.name or process.comm, _owner_name(process.uids[0]),
            round(process.cpu_percent, 1), round(process.mem_rss / 2**20, 1),
            "—" if process.gpu_percent is None else round(process.gpu_percent, 1),
            "—" if process.gpu_memory_used is None else round(process.gpu_memory_used / 2**20, 1),
            process.current_affinity or "—", process.always_affinity or "—",
            process.nice, _nice_policy_value(process.always_nice),
            _io_reading(process.current_ionice), _io_rule_value(process.always_ionice),
            _process_badges(process),
        ))
        self.setToolTip(7, _affinity_hint(process))
        self.setToolTip(11, _io_hint(process))

    def reset_threads(self, message=None):
        self.previous = None
        self.children.clear()
        self.takeChildren()
        if message:
            QTreeWidgetItem(self, ["", message])

    def show_threads(self, snapshot):
        if isinstance(snapshot, Exception):
            self.reset_threads("Threads unavailable")
            return
        if not snapshot.threads:
            self.reset_threads("No threads" if snapshot.complete else "Threads unavailable")
            return
        previous = self.previous
        old = {t.tid: t for t in previous.threads} if previous else {}
        elapsed = snapshot.at - previous.at if previous else 0
        if previous is None:
            self.takeChildren()
        self.previous = snapshot
        live = {(t.tid, t.start_time_ticks) for t in snapshot.threads}
        for key in self.children.keys() - live:
            self.removeChild(self.children.pop(key))
        for t in snapshot.threads:
            key = (t.tid, t.start_time_ticks)
            child = self.children.get(key)
            if child is None:
                child = self.children[key] = QTreeWidgetItem(self)
            cpu = _cpu_percent(t, old.get(t.tid), elapsed)
            _set_cells(child, (t.tid, t.comm or str(t.tid), self.text(2), cpu,
                               "", "", "", t.affinity or "—", "", t.nice, "",
                               _io_reading(t.ionice), "", "Thread"))
            child.setToolTip(1, f"Thread {t.tid} of PID {self.identity[1]}. "
                                "Thread details are read-only.")
        if not snapshot.complete:
            self.children[None] = QTreeWidgetItem(self, ["", "Partial thread list"])


class ProcessTree(QTreeWidget):
    """Keep native sorting, selection and expansion tied to daemon process lifetimes."""

    def __init__(self, bridge):
        super().__init__()
        self._bridge = bridge
        self._rows = {}
        self._expanded = {}
        self.setHeaderLabels([
            "PID", "Process", "Owner", "CPU %", "RAM MiB", "GPU %", "GPU memory MiB",
            "Affinity\nCurrent", "Affinity\nAlways", "Nice\nCurrent", "Nice\nAlways",
            "I/O Priority\nCurrent", "I/O Priority\nAlways", "Status",
        ])
        self.setTreePosition(1)
        self.setUniformRowHeights(True)
        self.setAlternatingRowColors(True)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setSortingEnabled(True)
        self.sortItems(0, Qt.SortOrder.AscendingOrder)
        self.header().resizeSections(QHeaderView.ResizeMode.ResizeToContents)
        self.setColumnWidth(0, max(80, self.columnWidth(0)))
        self.setColumnWidth(1, max(200, self.columnWidth(1)))
        self.setColumnWidth(13, max(self.columnWidth(13),
                                    self.fontMetrics().horizontalAdvance("🔥 Game · ⏸ Throttled") + 20))
        for column, tip in {
            0: "Process ID, or thread ID on a child row.",
            1: "Double-click a process to show or hide its threads.",
            7: "Union of the CPU sets of the process and every thread; child rows show each "
               "thread's own CPU set.",
            8: "Saved process-specific CPU affinity rule.",
            9: "Nice value observed on the process leader or thread.",
            10: "Saved absolute nice value or offset and bounds.",
            11: "I/O priority observed on the process leader or thread, as class/level. "
                "0/0 means no explicit I/O priority was ever set.",
            12: "Saved process-specific I/O priority rule. Rules apply to every thread; "
                "child rows leave it blank because the rule belongs to the process.",
            13: "Game and ProBalance state, or read-only thread details.",
        }.items():
            self.headerItem().setToolTip(column, tip)
        self.itemExpanded.connect(self._expand)
        self.itemCollapsed.connect(self._collapse)
        bridge.threads_received.connect(self._receive_threads)

    def process_at(self, point):
        """Only a top-level process can be the target of an action, even for TID == PID."""
        item = self.itemAt(point)
        return item.process if isinstance(item, _ProcessItem) else None

    def set_processes(self, instance, rows):
        """Update in place so a refresh never moves children to a different parent."""
        scroll = self.verticalScrollBar().value()
        self.setSortingEnabled(False)
        live = {}
        for process in rows:
            key = (instance, process.pid, process.start_time_ticks, process.uids)
            item = self._rows.pop(key, None)
            if item is None:
                item = _ProcessItem(key)
                self.addTopLevelItem(item)
            item.update_process(process)
            live[key] = item
        for item in self._rows.values():
            self._expanded.pop(item.token, None)
            self.takeTopLevelItem(self.indexOfTopLevelItem(item))
        self._rows = live
        self.setSortingEnabled(True)
        self.verticalScrollBar().setValue(scroll)
        self._refresh()

    def _expand(self, item):
        if not isinstance(item, _ProcessItem):
            return
        # A distinct token per expansion invalidates late replies after collapse/reopen.
        item.token = object()
        self._expanded[item.token] = item
        item.reset_threads("Loading threads…")
        self._refresh()

    def _collapse(self, item):
        if not isinstance(item, _ProcessItem):
            return
        self._expanded.pop(item.token, None)
        item.token = None
        item.reset_threads()
        self._refresh()

    def hideEvent(self, event):
        self._bridge.refresh_threads({})
        super().hideEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh()

    def _refresh(self):
        if self.isVisible() and not self.window().isMinimized():
            self._bridge.refresh_threads({token: item.identity[:3] for token, item in self._expanded.items()})
        else:
            self._bridge.refresh_threads({})

    def _receive_threads(self, token, snapshot):
        item = self._expanded.get(token)
        if item is not None:
            item.show_threads(snapshot)
