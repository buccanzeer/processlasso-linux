"""Readable per-CPU load meters and a rolling system CPU history chart."""
from __future__ import annotations

import os
from PyQt6.QtWidgets import QWidget, QSizePolicy, QToolTip
from PyQt6.QtCore import Qt, pyqtSlot, QPoint, QPointF, QRect, QRectF
from PyQt6.QtGui import QPainter, QColor, QPen, QPainterPath


# Bar background / border — Breeze Dark
_BG     = QColor(27, 30, 32, 210)       # #1b1e20 dark background
_BORDER = QColor(59, 64, 69, 180)        # #3b4045 border
_ONLINE = QColor(239, 240, 241)          # #eff0f1 text
_OFFLIN = QColor(100, 110, 120, 150)     # muted — offline label

# Load colour ramp: green → yellow → orange → red (smooth interpolation)
_RAMP = [
    (0,   34,  197,  94),   # #22c55e  green
    (25,  163, 230,  53),   # #a3e635  yellow-green
    (50,  234, 179,   8),   # #eab308  yellow
    (70,  249, 115,  22),   # #f97316  orange
    (85,  239,  68,  68),   # #ef4444  red
    (100, 220,  38,  38),   # #dc2626  deep red
]

def _bar_color(pct: float) -> QColor:
    """Smooth interpolated colour across the load ramp."""
    pct = max(0.0, min(100.0, pct))
    for i in range(len(_RAMP) - 1):
        p0, r0, g0, b0 = _RAMP[i]
        p1, r1, g1, b1 = _RAMP[i + 1]
        if pct <= p1:
            t = (pct - p0) / (p1 - p0) if p1 > p0 else 0.0
            return QColor(
                int(r0 + t * (r1 - r0)),
                int(g0 + t * (g1 - g0)),
                int(b0 + t * (b1 - b0)),
            )
    r, g, b = _RAMP[-1][1], _RAMP[-1][2], _RAMP[-1][3]
    return QColor(r, g, b)


def _read_cpu_freqs(n_cpus: int) -> dict[int, float]:
    """Read current CPU frequencies in GHz from sysfs scaling_cur_freq."""
    freqs: dict[int, float] = {}
    for cpu in range(n_cpus):
        try:
            path = f"/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_cur_freq"
            khz = int(open(path).read().strip())
            freqs[cpu] = khz / 1_000_000.0   # kHz → GHz
        except (OSError, ValueError):
            pass
    return freqs


def _read_temps_all(n_cpus: int) -> dict[int, float]:
    """Read per-CPU temperatures from hwmon and /sys topology.

    Returns a dict mapping cpu_index → temperature_celsius.
    Reads from /sys/class/hwmon/hwmon*/ and uses
    /sys/devices/system/cpu/cpu{n}/topology/core_id to map core → CPUs.
    """
    temps: dict[int, float] = {}
    try:
        hwmon_base = "/sys/class/hwmon"
        for hwmon in os.listdir(hwmon_base):
            hwmon_path = os.path.join(hwmon_base, hwmon)
            # Check for CPU temperature labels
            try:
                name_file = os.path.join(hwmon_path, "name")
                hwmon_name = open(name_file).read().strip()
            except OSError:
                continue
            if hwmon_name not in ("coretemp", "k10temp", "zenpower"):
                continue
            # Read all tempN_input files
            for fname in os.listdir(hwmon_path):
                if not fname.startswith("temp") or not fname.endswith("_input"):
                    continue
                label_file = os.path.join(hwmon_path, fname.replace("_input", "_label"))
                input_file = os.path.join(hwmon_path, fname)
                try:
                    label = open(label_file).read().strip()
                    temp_millic = int(open(input_file).read().strip())
                    temp_c = temp_millic / 1000.0
                except (OSError, ValueError):
                    continue
                # Parse "Core N" labels
                if label.startswith("Core "):
                    try:
                        core_id = int(label.split()[1])
                    except (IndexError, ValueError):
                        continue
                    # Map core_id to CPUs
                    for cpu in range(n_cpus):
                        try:
                            cid = int(open(
                                f"/sys/devices/system/cpu/cpu{cpu}/topology/core_id"
                            ).read().strip())
                            if cid == core_id:
                                temps[cpu] = temp_c
                        except (OSError, ValueError):
                            pass
    except OSError:
        pass
    return temps


class CpuBarsWidget(QWidget):
    """Compact grid of per-CPU horizontal utilization bars.

    Cells reflow into rows using the available font metrics. Each cell shows a
    CPU label, utilization, optional frequency, and a separate load track.
    Offline CPUs are muted; hover shows available utilization, frequency, and
    temperature readings.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cpu_pcts: list[float] = []
        self._offline: set[int] = set()
        self._temps: dict[int, float] = {}
        self._freqs: dict[int, float] = {}
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.setMinimumHeight(30)
        self.setMouseTracking(True)

    @pyqtSlot(list)
    def update_cpu(self, percpu: list[float]):
        self._cpu_pcts = list(percpu)
        # Refresh offline set from sysfs (fast — just reads a small file)
        try:
            import cpu_tools
            self._offline = cpu_tools.get_cpu_info().offline
        except Exception:
            self._offline = set()
        # Read temperatures and frequencies
        try:
            self._temps = _read_temps_all(len(self._cpu_pcts))
        except Exception:
            self._temps = {}
        try:
            self._freqs = _read_cpu_freqs(len(self._cpu_pcts))
        except Exception:
            self._freqs = {}
        self.update()  # triggers paintEvent
        self._sync_height()

    def _row_pitch(self) -> int:
        """Allow enlarged application fonts enough room above the load track."""
        return max(54, self.fontMetrics().height() + 34)

    def _cols(self, n: int) -> int:
        """Keep labels readable rather than packing every CPU into tiny cells."""
        text_width = self.fontMetrics().horizontalAdvance("CPU 999  100% · 9.99 GHz")
        cell_width = max(180, text_width + 24)
        return max(1, min(n, max(1, (self.width() - 8) // cell_width)))

    def _cell_rect(self, index: int) -> QRect:
        """Use the same cell geometry for drawing and pointer hit testing."""
        cols = self._cols(len(self._cpu_pcts))
        width = max(1, (self.width() - 8 - (cols - 1) * 8) // cols)
        return QRect(4 + (index % cols) * (width + 8),
                     4 + (index // cols) * self._row_pitch(), width, self._row_pitch() - 8)

    def _sync_height(self):
        """Reflow immediately when the window width or CPU count changes."""
        n = len(self._cpu_pcts)
        rows = (n + self._cols(n) - 1) // self._cols(n) if n else 0
        needed = rows * self._row_pitch() + 4 if rows else 30
        if self.minimumHeight() != needed or self.maximumHeight() != needed:
            self.setFixedHeight(needed)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_height()

    def _bar_index_at(self, pos: QPoint) -> int:
        """Return the CPU under the pointer, excluding gaps between cells."""
        return next((i for i in range(len(self._cpu_pcts))
                     if self._cell_rect(i).contains(pos)), -1)

    def event(self, ev) -> bool:
        """Handle ToolTip events to show per-CPU hover info."""
        from PyQt6.QtCore import QEvent
        if ev.type() == QEvent.Type.ToolTip:
            idx = self._bar_index_at(ev.pos())
            if idx >= 0 and idx < len(self._cpu_pcts):
                pct = self._cpu_pcts[idx]
                offline = idx in self._offline
                temp = self._temps.get(idx)
                if offline:
                    tip = f"CPU {idx}: offline"
                else:
                    tip = f"CPU {idx}: {pct:.1f}%"
                    freq = self._freqs.get(idx)
                    if freq is not None:
                        tip += f"  |  {freq:.2f} GHz"
                    if temp is not None:
                        tip += f"  |  {temp:.0f}°C"
                QToolTip.showText(ev.globalPos(), tip, self)
            else:
                QToolTip.hideText()
            return True
        return super().event(ev)

    def paintEvent(self, event):
        """Draw labels above a separate load track so text never covers data."""
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = self.font()
        p.setFont(font)
        for i, pct in enumerate(self._cpu_pcts):
            rect = self._cell_rect(i)
            offline = i in self._offline
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(_BG)
            p.drawRoundedRect(QRectF(rect), 5, 5)
            label = rect.adjusted(8, 3, -8, -21)
            p.setPen(_OFFLIN if offline else _ONLINE)
            p.drawText(label, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"CPU {i}")
            value = "Offline" if offline else f"{pct:.0f}%"
            freq = self._freqs.get(i)
            if freq is not None and not offline:
                value += f" · {freq:.2f} GHz"
            metrics = p.fontMetrics()
            available = max(0, label.width() - metrics.horizontalAdvance(f"CPU {i}") - 12)
            if metrics.horizontalAdvance(value) > available:
                value = "Offline" if offline else f"{pct:.0f}%"
            value = metrics.elidedText(value, Qt.TextElideMode.ElideRight, available)
            p.drawText(label, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, value)
            track = QRectF(rect.x() + 8, rect.bottom() - 13, max(0, rect.width() - 16), 6)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(65, 72, 79))
            p.drawRoundedRect(track, 3, 3)
            if not offline and pct > 0:
                fill = QRectF(track)
                fill.setWidth(track.width() * max(0, min(100, pct)) / 100)
                p.setBrush(_bar_color(pct))
                p.drawRoundedRect(fill, 3, 3)
        p.end()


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
