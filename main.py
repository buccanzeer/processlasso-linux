#!/usr/bin/env python3
"""Start the shared processlasso-linux desktop on Linux KDE with ProBalance."""
from __future__ import annotations

import ctypes
import logging
import os
import sys

from PyQt6.QtWidgets import QApplication

import app_identity
from windows_theme import WINDOWS_DARK_THEME


logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

def _set_process_name(name: str) -> None:
    """Set Linux's task name (limited by the kernel to 15 bytes)."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(15, name.encode("utf-8")[:15], 0, 0, 0)  # PR_SET_NAME
    except (AttributeError, OSError):
        # The display name is cosmetic; startup must not fail on other platforms.
        logging.getLogger(__name__).debug("Could not set process name", exc_info=True)


def main():
    """Start the shared daemon desktop; --daemon remains an ignored compatibility flag."""
    _set_process_name(app_identity.PROCESS_NAME)
    # Required before QApplication on some platforms.
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

    app = QApplication([sys.argv[0], *(arg for arg in sys.argv[1:] if arg != "--daemon")])
    app.setApplicationName("processlasso-linux")
    app.setApplicationDisplayName("processlasso-linux")
    app.setOrganizationName("processlasso-linux")
    app.setDesktopFileName("processlasso-linux")

    app.setStyleSheet(WINDOWS_DARK_THEME)
    app.setProperty("pl_dark_theme_css", WINDOWS_DARK_THEME)

    start_minimized = "--minimized" in sys.argv[1:]
    from gui.daemon_window import DaemonWindow
    window = DaemonWindow(start_minimized=start_minimized)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
