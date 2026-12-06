"""All policy editors route affinity and nice choices through shared dialogs."""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from gui.dialogs import NicePriorityDialog


class SharedPolicyDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_shared_nice_dialog_carries_offset_bounds(self):
        dialog = NicePriorityDialog(
            current_nice=0, initial_mode="offset", initial_offset=4,
            initial_floor=-10, initial_ceiling=15,
        )
        self.assertEqual(dialog.get_mode(), "offset")
        self.assertEqual(dialog.get_offset(), 4)
        self.assertEqual((dialog.get_floor(), dialog.get_ceiling()), (-10, 15))

if __name__ == "__main__":
    unittest.main()
