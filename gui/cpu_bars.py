"""Live meters and rolling utilization history by Linux CPU ID."""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QRect, Qt
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen
from PyQt6.QtWidgets import QAbstractScrollArea, QFrame, QSizePolicy


_BG = QColor("#1b1e20")
_LABEL = QColor("#b5c1cb")
_TEXT = QColor("#eff0f1")
_TRACK = QColor("#39444c")
_LOAD = QColor("#4bdc9b")
_TRACE = QColor("#69b6bd")


class CpuHistoryWidget(QAbstractScrollArea):
    """Keep the process table usable by scrolling large CPU grids a row at a time."""

    _HISTORY_LEN = 120
    _VISIBLE_ROWS = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self._history: list[tuple[float | None, ...]] = []
        self._columns = 1
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setToolTip("Logical CPU utilization (0–100%). Each trace shows the last 120 samples.")
        self._layout_meters()

    def update_cpu(self, percpu: tuple[float | None, ...] | None):
        if not percpu:
            self.clear_history()
            return
        count_changed = not self._history or len(percpu) != len(self._history[-1])
        self._history.append(tuple(
            None if value is None else max(0.0, min(value, 100.0)) for value in percpu
        ))
        del self._history[:-self._HISTORY_LEN]
        if count_changed:
            self._layout_meters()
        self.viewport().update()

    def clear_history(self):
        """Drop samples when a shared stream restarts or has no CPU reading."""
        if not self._history:
            return
        self._history.clear()
        self._layout_meters()
        self.viewport().update()

    def _layout_meters(self):
        count = len(self._history[-1]) if self._history else 0
        metrics = self.fontMetrics()
        self._row_height = metrics.height() + 30
        label = "CPU " + "9" * len(str(max(0, count - 1)))
        cell_width = metrics.horizontalAdvance(label) + metrics.horizontalAdvance("100%") + 18
        # Measure without a scrollbar first so widening the window can remove it.
        width = self.maximumViewportSize().width()
        bar = self.verticalScrollBar()
        if count > self._VISIBLE_ROWS * max(1, width // cell_width):
            width -= bar.sizeHint().width()
        capacity = max(1, width // cell_width)
        rows = max(1, (count + capacity - 1) // capacity)
        self._columns = max(1, (count + rows - 1) // rows)
        visible = min(rows, self._VISIBLE_ROWS)
        bar.setPageStep(visible)
        bar.setRange(0, max(0, rows - visible))
        self.setFixedHeight(visible * self._row_height)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_meters()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._layout_meters()

    def scrollContentsBy(self, dx, dy):
        # Scrollbar units are whole rows, not pixels.
        self.viewport().update()

    def paintEvent(self, event):
        p = QPainter(self.viewport())
        p.fillRect(self.viewport().rect(), _BG)
        if not self._history:
            p.setPen(_LABEL)
            p.drawText(self.viewport().rect(), Qt.AlignmentFlag.AlignCenter, "CPU sample unavailable")
            return

        current = self._history[-1]
        first = self.verticalScrollBar().value() * self._columns
        stop = min(len(current), first + self._VISIBLE_ROWS * self._columns)
        width = self.viewport().width()
        for cpu in range(first, stop):
            row, col = divmod(cpu - first, self._columns)
            left = col * width // self._columns
            right = (col + 1) * width // self._columns
            cell = QRect(left + 6, row * self._row_height + 3, right - left - 12, self._row_height - 6)
            self._paint_meter(p, cell, cpu, current[cpu])

    def _paint_meter(self, p, cell, cpu, value):
        p.setPen(_LABEL)
        p.drawText(cell, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, f"CPU {cpu}")
        p.setPen(_TEXT if value is not None else _LABEL)
        text = "—" if value is None else f"{value:.0f}%"
        p.drawText(cell, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop, text)

        track = QRect(cell.left(), cell.bottom() - 4, cell.width(), 5)
        p.fillRect(track, _TRACK)
        if value is not None:
            track.setWidth(round(cell.width() * value / 100))
            p.fillRect(track, _LOAD)

        line = QPainterPath()
        step = (cell.width() - 1) / (self._HISTORY_LEN - 1)
        connected = False
        for age, sample in enumerate(reversed(self._history)):
            if cpu >= len(sample) or sample[cpu] is None:
                connected = False
                continue
            x = cell.right() - age * step
            y = track.top() - 4 - 12 * sample[cpu] / 100
            if connected:
                line.lineTo(x, y)
            else:
                line.moveTo(x, y)
            connected = True
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(QPen(_TRACE, 1.25))
        p.drawPath(line)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
