"""Render system RAM and per-GPU metrics from hardware-summary snapshots.

Boundaries: This module presents snapshot values in Qt widgets. Hardware
sampling and optional driver access remain outside the presentation layer.
"""
from PyQt6.QtCore import Qt, pyqtSlot
from PyQt6.QtWidgets import QWidget, QGridLayout, QLabel, QProgressBar, QSizePolicy


def _memory_text(used, total):
    """Format memory in GiB without treating unavailable readings as zero."""
    if used is None or not total:
        return "Memory unavailable"
    return f"{used / 2**30:.1f} / {total / 2**30:.1f} GiB"


class ResourceSummaryWidget(QWidget):
    """Show each installed GPU even when its driver exposes no usage counter."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self._layout = QGridLayout(self)
        self._layout.setContentsMargins(8, 4, 8, 4)
        self._rows = []
        self._keys = None

    @pyqtSlot(dict)
    def update_snapshot(self, snapshot):
        ram = snapshot.get("ram", {})
        gpus = snapshot.get("gpus", [])
        keys = tuple(gpu["id"] for gpu in gpus)
        if keys != self._keys:
            while self._layout.count():
                item = self._layout.takeAt(0)
                item.widget().deleteLater()
            self._rows = []
            for row in range(1 + len(gpus)):
                name, details = QLabel(), QLabel()
                bar = QProgressBar()
                bar.setRange(0, 100)
                bar.setFixedHeight(16)
                bar.setMinimumWidth(100)
                bar.setTextVisible(False)
                bar.setStyleSheet("QProgressBar { border: 0; border-radius: 3px; background: #353d45; } "
                                 "QProgressBar::chunk { background: #4bdc9b; border-radius: 3px; }")
                self._layout.addWidget(name, row, 0)
                self._layout.addWidget(bar, row, 1)
                self._layout.addWidget(details, row, 2)
                self._rows.append((name, bar, details))
            self._layout.setColumnStretch(1, 1)
            self._keys = keys
        name, bar, details = self._rows[0]
        name.setText("System RAM")
        percent = ram.get("percent")
        bar.setValue(round(percent or 0))
        details.setText((f"{percent:.0f}%  ·  " if percent is not None else "") +
                        _memory_text(ram.get("used"), ram.get("total")))
        for gpu, (name, bar, details) in zip(gpus, self._rows[1:]):
            name.setText(gpu["name"])
            name.setToolTip(gpu["id"])
            percent = gpu.get("utilization")
            bar.setValue(round(percent or 0))
            bar.setEnabled(percent is not None)
            usage = f"{percent:.0f}% GPU" if percent is not None else "GPU usage unavailable"
            details.setText(usage + "  ·  " + _memory_text(
                gpu.get("memory_used"), gpu.get("memory_total")))
