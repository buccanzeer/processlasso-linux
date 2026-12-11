"""Validate the daemon systemd unit file after dropping the privileged helper.

Boundaries: Tests read the .service file from the source tree and verify
capability declarations, scheduler removal, and overall structure without
requiring a live systemd or daemon process.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
import unittest
from typing import Optional


SRC_ROOT = Path(__file__).resolve().parents[1]


UNIT_PATH = SRC_ROOT / "scripts" / "systemd" / "processlasso-linux-daemon.service"


def parse_unit(path):
    """Parse a systemd unit file into sections with list-of-lines values."""
    sections = {}
    current_section = None
    for line in path.read_text().splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            current_section = stripped[1:-1]
            sections.setdefault(current_section, [])
            continue
        if current_section is not None:
            sections[current_section].append(stripped)
    return sections


class DaemonServiceUnitTests(unittest.TestCase):
    """Check daemon unit file content after dropping the helper."""

    def setUp(self):
        self.unit = parse_unit(UNIT_PATH)

    def test_scheduler_files_removed(self):
        """The privileged helper service and socket units no longer exist."""
        self.assertFalse(
            (SRC_ROOT / "scripts" / "systemd" / "processlasso-linux-scheduler.service").exists(),
        )
        self.assertFalse(
            (SRC_ROOT / "scripts" / "systemd" / "processlasso-linux-scheduler.socket").exists(),
        )

    def test_no_scheduler_control_flag(self):
        """ExecStart no longer requests scheduler-control from a helper."""
        exec_start = next(
            line for line in self.unit["Service"] if line.startswith("ExecStart=")
        )
        self.assertNotIn("--enable-scheduler-control", exec_start)

    def test_capability_bounding_set(self):
        """Daemon gets the three capabilities needed for cross-user policy."""
        self.assertIn(
            "CapabilityBoundingSet=CAP_SYS_NICE CAP_SYS_ADMIN CAP_SYS_KILL",
            self.unit["Service"],
        )

    def test_ambient_capabilities(self):
        """AmbientCapabilities mirrors the bounding set for systemd inheritance."""
        self.assertIn(
            "AmbientCapabilities=CAP_SYS_NICE CAP_SYS_ADMIN CAP_SYS_KILL",
            self.unit["Service"],
        )

    def test_required_security_directives_present(self):
        """Key hardening directives are still enforced."""
        for directive in (
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
            "ProtectHome=yes",
            "PrivateTmp=yes",
            "ProtectKernelTunables=yes",
            "ProtectKernelModules=yes",
            "ProtectKernelLogs=yes",
            "ProtectControlGroups=yes",
            "RestrictSUIDSGID=yes",
            "RestrictRealtime=yes",
            "DevicePolicy=closed",
            "DeviceAllow=char-nvidia rw",
            "LockPersonality=yes",
        ):
            self.assertIn(directive, self.unit["Service"])

    def test_no_new_privileges(self):
        """NoNewPrivileges blocks capability escalation via exec."""
        self.assertIn("NoNewPrivileges=yes", self.unit["Service"])

    def test_user_and_group(self):
        """Runs under the dedicated service account."""
        self.assertIn("User=processlasso-linux", self.unit["Service"])
        self.assertIn("Group=processlasso-linux", self.unit["Service"])

    def test_enrollment_group(self):
        """ExecStart retains the enrollment group argument."""
        exec_start = next(
            line for line in self.unit["Service"] if line.startswith("ExecStart=")
        )
        self.assertIn("--enrollment-group processlasso-users", exec_start)

    def test_socket_requirement(self):
        """Service declares its dependency on the daemon socket."""
        self.assertIn("Requires=processlasso-linux-daemon.socket", self.unit["Unit"])
        self.assertIn("After=processlasso-linux-daemon.socket", self.unit["Unit"])
        self.assertIn("Sockets=processlasso-linux-daemon.socket", self.unit["Service"])

    def test_wanted_by(self):
        """Unit is wired into multi-user.target."""
        self.assertIn("WantedBy=multi-user.target", self.unit["Install"])

    def test_restart_policy(self):
        """Service restarts on failure with a bounded backoff."""
        self.assertIn("Restart=on-failure", self.unit["Service"])
        self.assertIn("RestartSec=2s", self.unit["Service"])


def _load_module(name: str, path: Path):
    """Import a single-file module from disk, or return None on failure."""
    spec = importlib.util.spec_from_file_location(name, str(path))
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StageScriptTests(unittest.TestCase):
    """Verify the staging script only references the daemon, not the helper."""

    def test_staging_script_excludes_scheduler(self):
        """stage-shared-runtime.sh does not reference scheduler units or the helper binary."""
        script = SRC_ROOT / "scripts" / "stage-shared-runtime.sh"
        content = script.read_text()
        self.assertNotIn("scheduler", content)
        self.assertNotIn("processlasso-privileged", content)
        self.assertIn("processlasso-linux-daemon.service", content)
        self.assertIn("processlasso-linux-daemon.socket", content)

    def test_installer_units_excludes_scheduler(self):
        """install_shared_runtime.UNITS contains only the daemon unit."""
        mod = _load_module("install_shared_runtime", SRC_ROOT / "scripts" / "install_shared_runtime.py")
        self.assertIsNotNone(mod, "Failed to load install_shared_runtime.py")
        expected = ["processlasso-linux-daemon.socket", "processlasso-linux-daemon.service"]
        self.assertEqual(mod.UNITS, expected)

    def test_installer_allowed_excludes_privileged(self):
        """allowed() only accepts the daemon binary path under libexec."""
        mod = _load_module("install_shared_runtime_allowed", SRC_ROOT / "scripts" / "install_shared_runtime.py")
        self.assertIsNotNone(mod, "Failed to load install_shared_runtime.py")
        self.assertTrue(mod.allowed("/usr/local/libexec/processlasso-linux/processlasso-daemon"))
        self.assertFalse(mod.allowed("/usr/local/libexec/processlasso-linux/processlasso-privileged"))


if __name__ == "__main__":
    unittest.main()
