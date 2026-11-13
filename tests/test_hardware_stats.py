"""Check RAM accounting, GPU fallback/readings, and monitor sampler cleanup."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from hardware_stats import HardwareStatsSampler
from monitor import MonitorThread
from probalance import ProBalance
from rules import RuleEngine


class HardwareStatsTests(unittest.TestCase):
    """Check byte accounting, optional drivers, and per-device fault isolation."""

    def test_ram_uses_available_and_unavailable_nvml_is_optional(self):
        """Compute used RAM from total minus available and tolerate missing NVML."""
        with tempfile.TemporaryDirectory() as root:
            sampler = HardwareStatsSampler(root)
            with mock.patch.dict("sys.modules", {"pynvml": None}), mock.patch(
                "hardware_stats.psutil.virtual_memory",
                return_value=SimpleNamespace(total=1000, available=400, used=900),
            ):
                self.assertEqual(sampler.sample(), {
                    "ram": {"used": 600, "total": 1000, "percent": 60.0},
                    "gpus": [],
                })
            sampler.close()

    def test_zero_ram_total_has_finite_percent(self):
        """Preserve the percent contract for a zero-sized mocked system."""
        sampler = HardwareStatsSampler()
        with mock.patch("hardware_stats.psutil.virtual_memory", return_value=SimpleNamespace(total=0, available=0)), mock.patch.object(sampler, "_sample_nvidia", return_value=[]), mock.patch.object(sampler, "_sample_drm", return_value=[]):
            self.assertEqual(sampler.sample()["ram"]["percent"], 0.0)

    def test_drm_deduplicates_pci_devices_and_preserves_missing_metrics(self):
        """Enumerate AMD/Intel card devices once while ignoring NVIDIA/connectors."""
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            drm = base / "drm"
            drm.mkdir()
            for card, pci, vendor, values in [
                ("card0", "0000:01:00.0", "0x1002", {"gpu_busy_percent": "37", "mem_info_vram_used": "100", "mem_info_vram_total": "200"}),
                ("card1", "0000:02:00.0", "0x8086", {"gpu_busy_percent": "bad", "device": "0x1234"}),
                ("card2", "0000:03:00.0", "0x10de", {}),
            ]:
                device = base / pci
                device.mkdir()
                for attribute, value in {"vendor": vendor, **values}.items():
                    (device / attribute).write_text(value)
                (drm / card).mkdir()
                (drm / card / "device").symlink_to(device)
            for duplicate in ["card3", "card0-DP-1"]:
                (drm / duplicate).mkdir()
                (drm / duplicate / "device").symlink_to(base / "0000:01:00.0")
            sampler = HardwareStatsSampler(drm)
            devices = sampler._sample_drm()
            self.assertEqual(len(devices), 2)
            self.assertEqual(devices[0], {
                "id": "pci:0000:01:00.0", "name": "AMD GPU 0000:01:00.0",
                "utilization": 37.0, "memory_used": 100, "memory_total": 200,
            })
            self.assertEqual(devices[1], {
                "id": "pci:0000:02:00.0", "name": "Intel GPU 0x1234",
                "utilization": None, "memory_used": None, "memory_total": None,
            })

    def test_nvidia_drm_fallback_survives_unavailable_nvml(self):
        """List NVIDIA cards with unknown metrics when NVML cannot enumerate."""
        with tempfile.TemporaryDirectory() as root:
            device = Path(root) / "card0" / "device"
            device.mkdir(parents=True)
            (device / "vendor").write_text("0x10de")
            sampler = HardwareStatsSampler(root)
            with mock.patch.dict("sys.modules", {"pynvml": None}), mock.patch("hardware_stats.psutil.virtual_memory", return_value=SimpleNamespace(total=100, available=50)):
                gpus = sampler.sample()["gpus"]
            self.assertEqual(len(gpus), 1)
            self.assertTrue(gpus[0]["name"].startswith("NVIDIA GPU"))
            self.assertIsNone(gpus[0]["utilization"])

    def test_nvidia_retains_devices_and_other_metrics_after_individual_failures(self):
        """Keep all enumerated GPUs despite handle, utilization, or memory errors."""
        nvml = mock.Mock()
        nvml.nvmlDeviceGetCount.return_value = 3
        nvml.nvmlDeviceGetHandleByIndex.side_effect = [RuntimeError(), 1, 2]
        nvml.nvmlDeviceGetName.side_effect = [b"GPU One", "GPU Two"]
        nvml.nvmlDeviceGetUtilizationRates.side_effect = [RuntimeError(), SimpleNamespace(gpu=75)]
        nvml.nvmlDeviceGetMemoryInfo.side_effect = [SimpleNamespace(used=10, total=20), RuntimeError()]
        sampler = HardwareStatsSampler()
        with mock.patch.dict("sys.modules", {"pynvml": nvml}):
            devices = sampler._sample_nvidia()
            self.assertEqual(len(devices), 3)
            self.assertIsNone(devices[0]["utilization"])
            self.assertEqual(devices[1]["name"], "GPU One")
            self.assertIsNone(devices[1]["utilization"])
            self.assertEqual(devices[1]["memory_used"], 10)
            self.assertEqual(devices[2]["utilization"], 75.0)
            self.assertIsNone(devices[2]["memory_used"])
            sampler.close()
            sampler.close()
        nvml.nvmlInit.assert_called_once_with()
        nvml.nvmlShutdown.assert_called_once_with()

    def test_monitor_emits_hardware_at_cpu_cycle_and_closes_samplers(self):
        """Emit hardware once per sample and close owned samplers after stopping."""
        monitor = MonitorThread(RuleEngine(), ProBalance({}), {})
        hardware = mock.Mock()
        hardware.sample.return_value = {"ram": {}, "gpus": []}
        monitor._hardware_stats = hardware
        monitor._gpu_memory = mock.Mock()
        monitor._gpu_memory.sample.return_value = ({}, {})
        seen = []
        monitor.hardware_snapshot_ready.connect(lambda value: (seen.append(value), setattr(monitor, "_stop", True)))
        with mock.patch("monitor.psutil.process_iter", return_value=[]), mock.patch("monitor.psutil.cpu_percent", return_value=[25]), mock.patch("cpu_tools.get_cpu_info", return_value=SimpleNamespace(online={0}, cpu_count=1)), mock.patch.object(monitor._probalance, "tick"):
            monitor.run()
        self.assertEqual(seen, [{"ram": {}, "gpus": []}])
        hardware.sample.assert_called_once_with()
        hardware.close.assert_called_once_with()
        monitor._gpu_memory.close.assert_called_once_with()

    def test_monitor_closes_hardware_when_loop_or_gpu_cleanup_raises(self):
        """Release hardware lifetime even when another monitor resource fails."""
        monitor = MonitorThread(RuleEngine(), ProBalance({}), {})
        monitor._hardware_stats = mock.Mock()
        monitor._gpu_memory = mock.Mock()
        monitor._gpu_memory.close.side_effect = RuntimeError("cleanup")
        with mock.patch.object(monitor, "_run_monitor_loop", side_effect=ValueError("loop")), self.assertRaisesRegex(RuntimeError, "cleanup"):
            monitor.run()
        monitor._hardware_stats.close.assert_called_once_with()
