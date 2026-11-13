"""Offscreen checks for responsive CPU geometry and resource readings."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from PyQt6.QtWidgets import QApplication
from PyQt6.QtCore import QPoint
from gui.cpu_bars import CpuBarsWidget, CpuHistoryWidget
from gui.resource_summary import ResourceSummaryWidget


class ResourceWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_cpu_resize_reflows_without_a_monitor_sample(self):
        widget = CpuBarsWidget()
        widget._cpu_pcts = [10] * 32
        widget.resize(1800, 30)
        widget.show()
        self.app.processEvents()
        wide_height = widget.height()
        widget.resize(800, wide_height)
        self.app.processEvents()
        self.assertGreater(widget.height(), wide_height)
        self.assertEqual(widget._bar_index_at(widget._cell_rect(31).center()), 31)
        self.assertEqual(widget._bar_index_at(QPoint(0, 0)), -1)
        self.assertLess(widget._cell_rect(31).bottom(), widget.height())
        self.assertFalse(widget.grab().isNull())
        widget.close()

    def test_history_retains_only_latest_samples(self):
        widget = CpuHistoryWidget()
        for value in range(150):
            widget.update_cpu([value % 100])
        self.assertEqual(len(widget._history), 120)
        self.assertEqual(widget._history[-1], 49)
        self.assertFalse(widget.grab().isNull())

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
