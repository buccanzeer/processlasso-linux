from pathlib import Path
import subprocess
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]


class SharedRuntimePackageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="pll-package-")))
        self.binaries = self.root / "binaries"
        self.binaries.mkdir()
        for name in ("processlasso-daemon", "processlasso-privileged"):
            binary = self.binaries / name
            binary.write_text("fixture target executable\n")
            binary.chmod(0o755)
        self.package = self.root / "package"

    def stage(self):
        return subprocess.run(["bash", str(PROJECT / "scripts/stage-shared-runtime.sh"),
                               str(self.package), str(self.binaries)], text=True, capture_output=True)

    def test_bundle_contains_executables_clients_and_units_at_the_declared_paths(self):
        result = self.stage()
        self.assertEqual(result.returncode, 0, result.stderr)
        units = self.package / "usr/local/lib/systemd/system"
        for name in ("daemon", "scheduler"):
            service = (units / f"processlasso-linux-{name}.service").read_text()
            exec_start = next(line for line in service.splitlines() if line.startswith("ExecStart="))
            binary_path = exec_start.removeprefix("ExecStart=/").split()[0]
            self.assertEqual((self.package / binary_path).stat().st_mode & 0o777, 0o755)
            socket = (units / f"processlasso-linux-{name}.socket").read_text()
            self.assertIn(f"Service=processlasso-linux-{name}.service", socket)
        for name in ("processlasso-linux", "processlasso-linux-game", "processlasso-linux-settings"):
            self.assertEqual((self.package / "usr/local/bin" / name).stat().st_mode & 0o777, 0o755)
        client = self.package / "usr/local/lib/processlasso-linux"
        self.assertTrue((client / "daemon_launch.py").is_file())
        self.assertIn(
            "/usr/local/lib/processlasso-linux/processlasso_linux_settings.py",
            (self.package / "usr/local/bin/processlasso-linux-settings").read_text(),
        )
        self.assertTrue((client / "processlasso_linux_settings.py").is_file())
        self.assertTrue((client / "settings_migration.py").is_file())
        self.assertTrue((client / "gui/main_window.py").is_file())
        accounts = (self.package / "usr/local/lib/sysusers.d/processlasso-linux.conf").read_text()
        daemon = (units / "processlasso-linux-daemon.service").read_text()
        helper = (units / "processlasso-linux-scheduler.service").read_text()
        self.assertIn("User=processlasso-linux\n", daemon)
        self.assertIn("DevicePolicy=closed\n", daemon)
        self.assertIn("DeviceAllow=char-nvidia rw\n", daemon)
        self.assertNotIn("PrivateDevices=yes", daemon)
        self.assertIn("PrivateDevices=yes\n", helper)
        self.assertIn("--daemon-user processlasso-linux\n", helper)
        self.assertIn("CapabilityBoundingSet=CAP_SETUID CAP_SETGID\n", helper)
        self.assertIn("\nu processlasso-linux ", accounts)
        self.assertIn("--enrollment-group processlasso-users ", daemon)
        self.assertIn("\ng processlasso-users ", accounts)
        self.assertIn("SocketGroup=processlasso-users\n", (units / "processlasso-linux-daemon.socket").read_text())
        self.assertIn("SocketGroup=processlasso-linux\n", (units / "processlasso-linux-scheduler.socket").read_text())
        self.assertFalse((self.package / "etc").exists())

    def test_staging_refuses_nonempty_target_and_preserves_existing_files(self):
        self.package.mkdir()
        existing = self.package / "existing"
        existing.write_text("preserve this\n")
        result = self.stage()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("empty directory", result.stderr)
        self.assertEqual(existing.read_text(), "preserve this\n")
        self.assertEqual(list(self.package.iterdir()), [existing])
