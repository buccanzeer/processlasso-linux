"""Rolling CPU utilization history supplied by the daemon."""
from __future__ import annotations

from PyQt6.QtWidgets import QWidget, QSizePolicy
from PyQt6.QtCore import Qt, pyqtSlot, QPointF, QRect, QRectF
from PyQt6.QtGui import QPainter, QColor, QPen, QPainterPath


_BG = QColor(27, 30, 32, 210)
_ONLINE = QColor(239, 240, 241)


class CpuHistoryWidget(QWidget):
    """Rolling total CPU load with a fixed, labelled 0–100 percent scale."""

    _HISTORY_LEN = 120

    def __init__(self, parent=None):
        super().__init__(parent)
        self._history: list[float] = []
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(100)
        self.setToolTip("Average utilization across all logical CPUs; last 120 monitor samples.")

    @pyqtSlot(list)
    def update_cpu(self, percpu: list[float]):
        avg = sum(percpu) / len(percpu) if percpu else 0.0
        self._history.append(max(0.0, min(100.0, avg)))
        self._history = self._history[-self._HISTORY_LEN:]
        self.update()

    def clear_history(self):
        """Drop samples when a shared stream restarts or has no CPU reading."""
        if self._history:
            self._history.clear()
            self.update()

    def paintEvent(self, event):
        """Draw a bright outline separately from the translucent area fill."""
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), _BG)
        p.setPen(_ONLINE)
        current = f"{self._history[-1]:.0f}%" if self._history else "—"
        p.drawText(QRect(10, 4, max(0, self.width() - 20), 22),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   f"Total CPU   {current}")
        chart = QRectF(48, 32, max(1, self.width() - 60), self.height() - 42)
        for value in (0, 50, 100):
            y = chart.bottom() - chart.height() * value / 100
            p.setPen(QPen(QColor(62, 69, 76), 1))
            p.drawLine(QPointF(chart.left(), y),
                       QPointF(chart.right(), y))
            p.setPen(QColor(170, 181, 192))
            p.drawText(QRectF(2, y - 8, 40, 16), Qt.AlignmentFlag.AlignRight |
                       Qt.AlignmentFlag.AlignVCenter, f"{value}%")
        if self._history:
            line = QPainterPath()
            offset = self._HISTORY_LEN - len(self._history)
            for i, value in enumerate(self._history):
                x = chart.left() + chart.width() * (offset + i) / (self._HISTORY_LEN - 1)
                y = chart.bottom() - chart.height() * value / 100
                if i == 0:
                    line.moveTo(x, y)
                else:
                    line.lineTo(x, y)
            area = QPainterPath(line)
            area.lineTo(chart.right(), chart.bottom())
            area.lineTo(chart.left() + chart.width() * offset / (self._HISTORY_LEN - 1), chart.bottom())
            area.closeSubpath()
            p.fillPath(area, QColor(60, 210, 140, 45))
            p.setPen(QPen(QColor(75, 225, 155), 2))
            p.drawPath(line)
            p.setBrush(QColor(75, 225, 155))
            p.drawEllipse(line.currentPosition(), 2.5, 2.5)
        p.end()
