"""Offscreen checks for CPU history and resource readings."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from PyQt6.QtWidgets import QApplication
from gui.cpu_bars import CpuHistoryWidget, _LOAD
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
        # Measure the green fill in each quarter, independent of font and scale.
        width = image.width() // 4
        fills = [sum(image.pixelColor(x, y) == _LOAD
                     for x in range(i * width, (i + 1) * width)
                     for y in range(image.height())) for i in range(4)]
        self.assertEqual(fills[:2], [0, 0])
        self.assertGreater(fills[3], 0)
        self.assertAlmostEqual(fills[2] / fills[3], 0.5, delta=0.02)
        self.assertEqual(widget._history[-1], (0, None, 50, 100))

    def test_many_cpus_scroll_and_reflow_when_the_count_changes(self):
        widget = CpuHistoryWidget()
        widget.resize(320, widget.height())
        widget.show()
        self.addCleanup(widget.close)
        widget.update_cpu((None,) * 127 + (100,))
        self.app.processEvents()
        bar = widget.verticalScrollBar()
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
