"""Canonical application identity shared by launchers and runtime modules."""
from __future__ import annotations

PROJECT_NAME = "processlasso-linux"
PROCESS_NAME = PROJECT_NAME
APP_COMMAND = PROJECT_NAME
GAME_COMMAND = PROJECT_NAME + "-game"
SERVICE_NAME = PROJECT_NAME + ".service"
HELPER_PATH = "/usr/local/bin/" + PROJECT_NAME + "-sysfs"
