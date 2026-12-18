"""Compact vertical usage meters indexed by Linux CPU ID."""
from __future__ import annotations

from PyQt6.QtCore import QEvent, QRect, Qt
from PyQt6.QtGui import QColor, QPainter, QPalette
from PyQt6.QtWidgets import QAbstractScrollArea, QFrame, QSizePolicy, QToolTip


_BG_FALLBACK = QColor("#1b1e20")
_LABEL = QColor("#b5c1cb")
_TRACK = QColor("#39444c")
_LOAD = QColor("#4bdc9b")


class CpuHistoryWidget(QAbstractScrollArea):
    """One row of meters with per-CPU details available on hover."""

    _HISTORY_LEN = 120
    _MIN_PITCH = 8
    _BAR_HEIGHT = 28

    def __init__(self, parent=None):
        super().__init__(parent)
        self._history: list[tuple[float | None, ...]] = []
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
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
        if self._history:
            self._history.clear()
            self._layout_meters()
            self.viewport().update()

    def _layout_meters(self):
        count = len(self._history[-1]) if self._history else 0
        metrics = self.fontMetrics()
        self._gutter = metrics.horizontalAdvance("100%") + 16
        width = max(1, self.viewport().width() - self._gutter - 4)
        self._visible = max(1, min(count, width // self._MIN_PITCH))
        self._pitch = width / self._visible
        digits = len(str(max(0, count - 1)))
        self._label_width = metrics.horizontalAdvance("9" * digits) + 4
        self._label_step = 1
        while self._label_step * self._pitch < self._label_width:
            self._label_step *= 2
        bar = self.horizontalScrollBar()
        bar.setPageStep(self._visible)
        bar.setRange(0, max(0, count - self._visible))
        height = self._BAR_HEIGHT + metrics.height() + 6
        self.setFixedHeight(height + (bar.sizeHint().height() if bar.maximum() else 0))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._layout_meters()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._layout_meters()

    def scrollContentsBy(self, dx, dy):
        # The scrollbar advances by CPU IDs, not pixels.
        self.viewport().update()

    def _cell(self, column):
        left = self._gutter + round(column * self._pitch)
        right = self._gutter + round((column + 1) * self._pitch)
        return QRect(left, 0, right - left, self.viewport().height())

    def _tooltip(self, cpu):
        value = self._history[-1][cpu]
        if value is None:
            return f"CPU {cpu}  ·  Reading unavailable"
        values = [row[cpu] for row in self._history if cpu < len(row) and row[cpu] is not None]
        return (f"CPU {cpu}  ·  {value:.1f}%\n"
                f"Average {sum(values) / len(values):.1f}%  ·  Peak {max(values):.1f}%")

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.ToolTip and self._history:
            for column in range(self._visible):
                cell = self._cell(column)
                if cell.contains(event.pos()):
                    cpu = self.horizontalScrollBar().value() + column
                    QToolTip.showText(event.globalPos(), self._tooltip(cpu), self.viewport(), cell)
                    return True
        return super().viewportEvent(event)

    def paintEvent(self, event):
        p = QPainter(self.viewport())
        # Paint the background the viewport itself resolves from the active theme,
        # so the strip carries its surroundings' colour instead of drawing a hard
        # dark box that only happens to suit one dark palette.
        background = self.viewport().palette().color(QPalette.ColorRole.Base)
        if background.alpha() == 0:
            background = _BG_FALLBACK
        p.fillRect(self.viewport().rect(), background)
        p.setPen(_LABEL)
        center = Qt.AlignmentFlag.AlignCenter
        if not self._history:
            p.drawText(self.viewport().rect(), center, "CPU sample unavailable")
            return

        current = self._history[-1]
        values = [v for v in current if v is not None]
        average = f"{sum(values) / len(values):.0f}%" if values else "—"
        p.drawText(QRect(0, 0, self._gutter, self.viewport().height()), center, f"CPU\n{average}")
        first = self.horizontalScrollBar().value()
        for column in range(self._visible):
            cpu = first + column
            value = current[cpu]
            cell = self._cell(column)
            width = min(24, cell.width() - 3)
            track = QRect(cell.x() + (cell.width() - width) // 2, 4, width, self._BAR_HEIGHT)
            p.fillRect(track, _TRACK)
            if value is None:
                p.fillRect(track.x() + width // 4, track.center().y(), width // 2, 1, _LABEL)
            elif value > 0:
                height = max(1, round(value * self._BAR_HEIGHT / 100))
                track.setTop(track.bottom() - height + 1)
                p.fillRect(track, _LOAD)
            if cpu % self._label_step == 0:
                x = min(cell.center().x() - self._label_width // 2,
                        self.viewport().width() - self._label_width)
                label = QRect(x, self._BAR_HEIGHT + 4, self._label_width, self.fontMetrics().height())
                p.drawText(label, center, str(cpu))
