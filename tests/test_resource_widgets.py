"""Offscreen checks for CPU history and resource readings."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from unittest.mock import patch
from PyQt6.QtCore import QEvent
from PyQt6.QtGui import QColor, QHelpEvent
from PyQt6.QtWidgets import QApplication, QToolTip
from gui.cpu_bars import CpuHistoryWidget, _BG_FALLBACK, _LOAD, _SPEED
from gui.resource_summary import ResourceSummaryWidget


class ResourceWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_history_retains_only_latest_samples(self):
        widget = CpuHistoryWidget()
        for value in range(150):
            widget.update_cpu((value % 100, None, 100 - value % 100))
        self.assertEqual(len(widget._history), 120)
        self.assertEqual(widget._history[0], (30, None, 70))
        self.assertEqual(widget._history[-1], (49, None, 51))
        self.assertFalse(widget.grab().isNull())

    def test_meter_fills_follow_cpu_ids_across_unavailable_readings(self):
        widget = CpuHistoryWidget()
        widget.resize(800, widget.height())
        widget.show()
        self.addCleanup(widget.close)
        widget.update_cpu((80, 60, 40, 20))
        widget.update_cpu((0, None, 50, 120))
        self.app.processEvents()
        image = widget.viewport().grab().toImage()
        # Both bars rise from the same baseline, even across a gap in CPU IDs.
        def filled_rows(column):
            x = round(widget._cell(column).center().x() * image.devicePixelRatio())
            return [y for y in range(image.height()) if image.pixelColor(x, y) == _LOAD]

        self.assertFalse(filled_rows(0))
        self.assertFalse(filled_rows(1))
        half, full = filled_rows(2), filled_rows(3)
        self.assertEqual(half[-1], full[-1])
        self.assertAlmostEqual(len(half) / len(full), 0.5, delta=0.03)
        self.assertEqual(widget._history[-1], (0, None, 50, 100))

    def test_32_cpus_fit_one_compact_row_with_details_on_hover(self):
        widget = CpuHistoryWidget()
        widget.show()
        self.addCleanup(widget.close)
        widget.update_cpu((None,) * 31 + (75,))
        widget.update_cpu((None,) * 31 + (25,))
        for width in (800, 360):
            widget.resize(width, widget.height())
            self.app.processEvents()
            self.assertEqual(widget.horizontalScrollBar().maximum(), 0)
            self.assertEqual(widget._visible, 32)
            self.assertLessEqual(widget.height(), widget.fontMetrics().height() + 36)
            pos = widget._cell(31).center()
            event = QHelpEvent(QEvent.Type.ToolTip, pos, widget.viewport().mapToGlobal(pos))
            with patch.object(QToolTip, "showText") as show:
                QApplication.sendEvent(widget.viewport(), event)
                text = show.call_args.args[1]
            self.assertIn("CPU 31", text)
            self.assertIn("25.0%", text)
            self.assertIn("Average 50.0%", text)
            self.assertIn("Peak 75.0%", text)

    def test_cpu_speed_adds_a_ghz_row_and_hover_mhz(self):
        widget = CpuHistoryWidget()
        widget.resize(1400, widget.height())
        widget.show()
        self.addCleanup(widget.close)
        font_height = widget.fontMetrics().height()

        def speed_pixels(image):
            ratio = image.devicePixelRatio()
            top = round((widget._BAR_HEIGHT + 4 + font_height) * ratio)
            bottom = round((widget._BAR_HEIGHT + 4 + 2 * font_height) * ratio)
            hits = 0
            for x in range(round(widget._gutter * ratio), image.width()):
                for y in range(top, bottom):
                    c = image.pixelColor(x, y)
                    if (abs(c.red() - _SPEED.red()) <= 24
                            and abs(c.green() - _SPEED.green()) <= 24
                            and abs(c.blue() - _SPEED.blue()) <= 24):
                        hits += 1
            return hits

        compact = widget.height()
        widget.update_cpu((10,) * 32, speed=(3812.0,) * 31 + (1200.0,))
        self.app.processEvents()
        self.assertEqual(widget.height(), compact + font_height)
        self.assertGreater(speed_pixels(widget.viewport().grab().toImage()), 50)
        pos = widget._cell(31).center()
        event = QHelpEvent(QEvent.Type.ToolTip, pos, widget.viewport().mapToGlobal(pos))
        with patch.object(QToolTip, "showText") as show:
            QApplication.sendEvent(widget.viewport(), event)
            self.assertIn("Speed 1200 MHz", show.call_args.args[1])
        widget.resize(300, widget.height())
        self.app.processEvents()
        self.assertLess(widget._pitch, widget._speed_width)
        self.assertEqual(speed_pixels(widget.viewport().grab().toImage()), 0)
        pos = widget._cell(0).center()
        event = QHelpEvent(QEvent.Type.ToolTip, pos, widget.viewport().mapToGlobal(pos))
        with patch.object(QToolTip, "showText") as show:
            QApplication.sendEvent(widget.viewport(), event)
            self.assertIn("Speed 3812 MHz", show.call_args.args[1])
        widget.update_cpu((10,) * 32)
        widget.resize(1400, widget.height())
        self.app.processEvents()
        self.assertIsNone(widget._speed)
        self.assertEqual(widget.height(), compact)

    def test_many_cpus_scroll_and_reflow_when_the_count_changes(self):
        widget = CpuHistoryWidget()
        widget.resize(320, widget.height())
        widget.show()
        self.addCleanup(widget.close)
        widget.update_cpu((None,) * 127 + (100,))
        self.app.processEvents()
        bar = widget.horizontalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        bar.setValue(bar.maximum())
        image = widget.viewport().grab().toImage()
        self.assertTrue(any(image.pixelColor(x, y) == _LOAD
                            for x in range(image.width()) for y in range(image.height())))
        widget.update_cpu((None, None))
        self.app.processEvents()
        self.assertEqual(bar.maximum(), 0)
        self.assertEqual(widget._history[-1], (None, None))
        widget.update_cpu(())
        self.assertFalse(widget._history)

    def test_background_follows_the_theme_instead_of_a_hardcoded_box(self):
        widget = CpuHistoryWidget()
        widget.resize(600, widget.height())
        widget.show()
        self.addCleanup(widget.close)
        # A colour no constant in the widget could invent, so an exact match can
        # only come from the palette the active stylesheet resolves.
        self.app.setStyleSheet("QWidget { background-color: #4a5566; }")
        self.addCleanup(self.app.setStyleSheet, "")
        widget.update_cpu((30, 40, 50))
        self.app.processEvents()
        image = widget.viewport().grab().toImage()
        expected = QColor("#4a5566")
        self.assertTrue(any(image.pixelColor(x, y) == expected
                            for x in range(image.width()) for y in range(image.height())),
                        "the strip background must be the surrounding theme colour")
        self.assertFalse(any(image.pixelColor(x, y) == _BG_FALLBACK
                             for x in range(image.width()) for y in range(image.height())),
                         "the retired hardcoded backdrop must not survive on screen")

    def test_missing_gpu_readings_remain_explicit(self):
        widget = ResourceSummaryWidget()
        snapshot = {"ram": {"used": 2**30, "total": 4*2**30, "percent": 25},
                    "gpus": [{"id": "pci:1", "name": "AMD GPU", "utilization": None}]}
        widget.update_snapshot(snapshot)
        self.assertEqual(len(widget._rows), 2)
        self.assertIn("1.0 / 4.0 GiB", widget._rows[0][2].text())
        self.assertIn("GPU usage unavailable", widget._rows[1][2].text())
        snapshot["gpus"] = []
        widget.update_snapshot(snapshot)
        self.assertEqual(len(widget._rows), 1)
