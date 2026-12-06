"""Offscreen checks for CPU history and resource readings."""
import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import unittest
from PyQt6.QtWidgets import QApplication
from gui.cpu_bars import CpuHistoryWidget
from gui.resource_summary import ResourceSummaryWidget


class ResourceWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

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
