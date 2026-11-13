"""Sample system RAM and device-level GPU metrics for hardware summaries.

Hardware-summary contract: memory is bytes, utilization is percent, and missing
GPU readings are None. Optional GPU drivers never prevent other GPU samples.

Boundaries: Sampling reads system memory and DRM sysfs data, and uses NVML when
available. It returns detached dictionaries and releases NVML through close().
"""
from __future__ import annotations

import logging
from pathlib import Path
import re

import psutil

log = logging.getLogger(__name__)


def _read_text(path: Path) -> str | None:
    """Return a stripped sysfs value, or None for unavailable attributes."""
    try:
        return path.read_text().strip()
    except (OSError, UnicodeError):
        return None


def _read_number(path: Path) -> int | None:
    """Return a nonnegative sysfs integer in its native unit, or None."""
    value = _read_text(path)
    try:
        number = int(value) if value is not None else -1
        return number if number >= 0 else None
    except ValueError:
        return None


class HardwareStatsSampler:
    """Own optional NVML lifetime and return detached hardware-summary dicts."""

    def __init__(self, drm_root: str | Path = "/sys/class/drm"):
        """Store the DRM root; defer optional NVML initialization to sampling."""
        self._drm_root = Path(drm_root)
        self._nvml = None
        self._nvml_attempted = False

    def _initialize_nvml(self):
        """Initialize optional NVML once in the sampling thread."""
        if self._nvml_attempted:
            return
        self._nvml_attempted = True
        try:
            import pynvml
            pynvml.nvmlInit()
            self._nvml = pynvml
        except Exception as exc:
            log.debug("Hardware-summary NVML unavailable: %s", exc)

    def _sample_nvidia(self) -> list[dict]:
        """Return each enumerated NVIDIA device, preserving partial readings."""
        self._initialize_nvml()
        nvml = self._nvml
        if nvml is None:
            return []
        try:
            count = nvml.nvmlDeviceGetCount()
        except Exception:
            return []
        devices = []
        for index in range(count):
            record = {"id": f"nvidia:{index}", "name": f"NVIDIA GPU {index}",
                      "utilization": None, "memory_used": None, "memory_total": None}
            devices.append(record)
            try:
                handle = nvml.nvmlDeviceGetHandleByIndex(index)
            except Exception:
                continue
            try:
                name = nvml.nvmlDeviceGetName(handle)
                record["name"] = name.decode(errors="replace") if isinstance(name, bytes) else str(name)
            except Exception:
                pass
            try:
                record["utilization"] = float(nvml.nvmlDeviceGetUtilizationRates(handle).gpu)
            except Exception:
                pass
            try:
                memory = nvml.nvmlDeviceGetMemoryInfo(handle)
                record["memory_used"] = int(memory.used)
                record["memory_total"] = int(memory.total)
            except Exception:
                pass
        return devices

    def _sample_drm(self, *, include_nvidia: bool = False) -> list[dict]:
        """Read PCI-deduplicated cards, including NVIDIA when NVML has no devices."""
        try:
            cards = sorted(self._drm_root.iterdir())
        except OSError:
            return []
        devices = []
        seen = set()
        for card in cards:
            if not re.fullmatch(r"card\d+", card.name):
                continue
            device = card / "device"
            vendor = _read_text(device / "vendor")
            vendors = {"0x1002": "AMD", "0x8086": "Intel"}
            if include_nvidia:
                vendors["0x10de"] = "NVIDIA"
            vendor_name = vendors.get(vendor)
            if vendor_name is None:
                continue
            try:
                pci_id = device.resolve().name
            except (OSError, RuntimeError):
                continue
            if pci_id in seen:
                continue
            seen.add(pci_id)
            model = _read_text(device / "product_name")
            device_id = _read_text(device / "device")
            name = model or f"{vendor_name} GPU {device_id or pci_id}"
            utilization = _read_number(device / "gpu_busy_percent")
            devices.append({
                "id": f"pci:{pci_id}", "name": name,
                "utilization": float(utilization) if utilization is not None else None,
                "memory_used": _read_number(device / "mem_info_vram_used"),
                "memory_total": _read_number(device / "mem_info_vram_total"),
            })
        return devices

    def sample(self) -> dict:
        """Return system RAM usage and independent per-device GPU readings.

        RAM usage is total minus available, and all memory values are bytes.
        Missing GPU counters remain None so consumers can present them as
        unavailable instead of interpreting them as zero.
        """
        memory = psutil.virtual_memory()
        total = int(memory.total)
        used = max(0, total - int(memory.available))
        nvidia = self._sample_nvidia()
        return {
            "ram": {"used": used, "total": total,
                    "percent": 100.0 * used / total if total else 0.0},
            "gpus": nvidia + self._sample_drm(include_nvidia=not nvidia),
        }

    def close(self):
        """Release initialized NVML once and disable further initialization."""
        nvml, self._nvml = self._nvml, None
        self._nvml_attempted = True
        if nvml is not None:
            try:
                nvml.nvmlShutdown()
            except Exception:
                pass
