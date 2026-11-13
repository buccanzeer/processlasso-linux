"""Fixture checks for DRM fdinfo parsing, process identity, and read bounds."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from drm_gpu import DrmGpuSampler, parse_fdinfo


def record(driver="amdgpu", client=1, device="0000:03:00.0", extra=""):
    """Build a PCI fdinfo fixture with selectable metrics."""
    return f"drm-driver: {driver}\ndrm-client-id: {client}\ndrm-pdev: {device}\n{extra}"


class ParserTests(unittest.TestCase):
    """Check supported driver fields, units, aliases, and malformed counters."""

    def test_resident_aliases_units_and_overlapping_categories(self):
        """Resident wins each AMD alias; overlapping accounting categories stay excluded."""
        client = parse_fdinfo(record(extra="drm-resident-vram: 2 MiB\ndrm-memory-vram: 9 MiB\ndrm-memory-gtt: 3 KiB\ndrm-resident-cpu: 7\ndrm-total-vram: 20 MiB\ndrm-active-vram: 2 MiB\ndrm-shared-vram: 1 MiB\n"))
        self.assertEqual(client.memory, 2 * 1048576 + 3 * 1024 + 7)
        with self.assertRaises(AttributeError):
            client.memory = 0

    def test_unsupported_or_missing_identity_is_unknown(self):
        """Unsupported drivers, missing pdev, and absent resident metrics stay unknown."""
        self.assertIsNone(parse_fdinfo(record(driver="nvidia")))
        self.assertIsNone(parse_fdinfo(record(device="")))
        self.assertIsNone(parse_fdinfo(record(driver="i915", extra="drm-memory-system: 4\n")).memory)

    def test_malformed_known_counters_rejected(self):
        """Reject signed counters, unknown units, zero capacities, and duplicate keys."""
        for text in ("drm-resident-vram: -1", "drm-engine-render: 4 ms", "drm-resident-vram: 3 GB", "drm-engine-capacity-render: 0", "drm-client-id: 2"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_fdinfo(record(extra=text))


class SamplerTests(unittest.TestCase):
    """Exercise optional process telemetry with a bounded fake proc tree."""

    def setUp(self):
        """Create isolated proc fixtures with a deterministic one-second clock."""
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.now = 0
        self.sampler = DrmGpuSampler(self.root, clock=lambda: self.now,
                                     boot_time=1000, clock_ticks=100)
        self.identity = {42: 1001.0}
        self.process(42)

    def process(self, pid, ticks=100):
        """Create proc identity plus FD directories for one fixture process."""
        directory = self.root / str(pid)
        directory.mkdir(exist_ok=True)
        (directory / "fd").mkdir(exist_ok=True)
        (directory / "fdinfo").mkdir(exist_ok=True)
        (directory / "stat").write_text(f"{pid} (comm with ) spaces) S " + "0 " * 18 + str(ticks))

    def fd(self, number, text, pid=42, target="/dev/dri/renderD128"):
        """Install or update one DRM descriptor fixture."""
        directory = self.root / str(pid)
        link = directory / "fd" / str(number)
        if not link.is_symlink():
            link.symlink_to(target)
        (directory / "fdinfo" / str(number)).write_text(text)

    def sample(self):
        """Advance the fixture clock one second and collect selected identities."""
        self.now += 1_000_000_000
        return self.sampler.sample(self.identity)

    def test_amd_dedup_multiple_clients_engines_and_devices(self):
        """Deduplicate clients within PID and aggregate engines conservatively."""
        for counter in (0, 400_000_000):
            base = record(extra=f"drm-engine-gfx: {counter} ns\ndrm-engine-compute: {counter} ns\ndrm-resident-vram: 20\n")
            self.fd(1, base)
            self.fd(2, base)
            self.fd(3, record(client=2, extra=f"drm-engine-gfx: {counter} ns\ndrm-resident-vram: 10\n"))
            self.fd(4, record(device="0000:04:00.0", extra=f"drm-engine-gfx: {counter} ns\ndrm-resident-vram: 5\n"))
            result = self.sample()
            self.assertEqual(result[1], {42: 35})
        self.assertEqual(result[0], {42: 100.0})

    def test_i915_engine_capacity_and_high_water(self):
        """Normalize grouped engines and retain high-water counters on regression."""
        observed = []
        for counter in (100, 1_000_000_100, 100, 1_500_000_100):
            self.fd(1, record(driver="i915", extra=f"drm-engine-render: {counter} ns\ndrm-engine-capacity-render: 2\ndrm-resident-system: 0\n"))
            observed.append(self.sample())
        self.assertEqual([row[0] for row in observed], [{}, {42: 50.0}, {42: 0.0}, {42: 25.0}])
        self.assertEqual(observed[0][1], {42: 0})

    def test_xe_cycles_capacity_and_counter_regression(self):
        """Use GPU cycle deltas with capacity and independent high-water totals."""
        results = []
        for busy, total in ((10, 100), (110, 200), (90, 190), (210, 300)):
            self.fd(1, record(driver="xe", extra=f"drm-cycles-ccs: {busy}\ndrm-total-cycles-ccs: {total}\ndrm-engine-capacity-ccs: 4\n"))
            results.append(self.sample()[0])
        self.assertEqual(results, [{}, {42: 25.0}, {}, {42: 25.0}])

    def test_missing_counters_and_nonpositive_intervals_are_unknown(self):
        """Missing engine readings reset intervals; frozen time cannot yield a rate."""
        self.fd(1, record(extra="drm-engine-gfx: 0 ns\n"))
        self.sample()
        self.assertEqual(self.sampler.sample(self.identity)[0], {})
        self.fd(1, record())
        self.sample()
        self.fd(1, record(extra="drm-engine-gfx: 100 ns\n"))
        self.assertEqual(self.sample(), ({}, {}))

    def test_pid_identity_mismatch_before_and_during_scan(self):
        """Reject cached identities from an earlier tick and PID reuse during FD reads (M1)."""
        self.fd(1, record(extra="drm-resident-vram: 5\n"))
        self.process(42, ticks=101)
        self.assertEqual(self.sample(), ({}, {}))
        self.process(42)
        scan = self.sampler._scan
        def recycled(directory):
            """Recycle PID after obtaining a valid client scan."""
            clients = scan(directory)
            self.process(42, ticks=200)
            return clients
        with patch.object(self.sampler, "_scan", side_effect=recycled):
            self.assertEqual(self.sample(), ({}, {}))
        self.identity[42] = None
        self.assertEqual(self.sample(), ({}, {}))

    def test_history_cleanup_after_process_exit_identity_change_and_close(self):
        """Drop state for unselected processes and restart reused PID intervals."""
        self.fd(1, record(extra="drm-engine-gfx: 1 ns\n"))
        self.sample()
        self.assertTrue(self.sampler._history)
        self.assertEqual(self.sampler.sample(), ({}, {}))
        self.assertFalse(self.sampler._history)
        self.sample()
        self.process(42, ticks=200)
        self.identity[42] = 1002.0
        self.assertEqual(self.sample()[0], {})
        self.sampler.close()
        self.assertFalse(self.sampler._history)

    def test_incomplete_malformed_and_oversized_scans_discard_pid(self):
        """Reject entire process totals when scan completeness cannot be established."""
        self.fd(1, record(extra="drm-resident-vram: 10\n"))
        self.fd(2, record(client=2, extra="drm-resident-vram: broken\n"))
        self.assertEqual(self.sample(), ({}, {}))
        (self.root / "42/fdinfo/2").unlink()
        self.assertEqual(self.sample(), ({}, {}))
        self.fd(2, record(client=2))
        self.sampler._max_fds = 1
        self.assertEqual(self.sample(), ({}, {}))
        self.sampler._max_fds = 4096
        self.sampler._max_read_bytes = 10
        self.assertEqual(self.sample(), ({}, {}))

    def test_non_drm_descriptors_skipped_and_shared_client_per_pid(self):
        """Skip ordinary FDs and attribute a shared client to each selected owner."""
        text = record(extra="drm-resident-vram: 9\n")
        self.fd(1, text)
        self.fd(2, "unreadable", target="socket:[1]")
        (self.root / "42/fdinfo/2").unlink()
        self.process(7)
        self.fd(1, text, pid=7)
        self.identity[7] = 1001.0
        self.assertEqual(self.sample(), ({}, {42: 9, 7: 9}))


    def test_stat_command_is_opaque_bytes(self):
        """Accept UTF-8 and invalid byte sequences inside parenthesized comm (M3)."""
        self.fd(1, record(extra="drm-resident-vram: 9\n"))
        for comm in ("船 ) 名前".encode("utf-8"), b"invalid \xff ) \xfe"):
            with self.subTest(comm=comm):
                (self.root / "42/stat").write_bytes(b"42 (" + comm + b") S " + b"0 " * 18 + b"100")
                self.assertEqual(self.sample(), ({}, {42: 9}))
        # fdinfo remains a strict ASCII ABI record rather than opaque process text.
        (self.root / "42/fdinfo/1").write_bytes(record().encode() + b"\xff")
        self.assertEqual(self.sample(), ({}, {}))

    def test_memory_requires_every_accepted_client(self):
        """Unknown resident data suppresses the PID total; explicit zero counts (M4)."""
        self.fd(1, record(extra="drm-resident-vram: 9\n"))
        self.fd(2, record(client=2))
        self.assertEqual(self.sample()[1], {})
        self.fd(2, record(client=2, extra="drm-resident-vram: 0\n"))
        self.assertEqual(self.sample()[1], {42: 9})

    def test_new_engine_client_suppresses_total_but_preserves_history(self):
        """A new client needs a baseline while established engine history advances (M4)."""
        self.fd(1, record(extra="drm-engine-gfx: 0 ns\n"))
        self.sample()
        self.fd(1, record(extra="drm-engine-gfx: 100000000 ns\n"))
        self.fd(2, record(client=2, extra="drm-engine-gfx: 0 ns\n"))
        self.assertEqual(self.sample()[0], {})
        self.assertEqual(len(self.sampler._history), 2)
        self.fd(1, record(extra="drm-engine-gfx: 200000000 ns\n"))
        self.fd(2, record(client=2, extra="drm-engine-gfx: 200000000 ns\n"))
        self.assertEqual(self.sample()[0], {42: 30.0})

    def test_counterless_client_does_not_block_observed_engines(self):
        """An AMD client omitting unused engines leaves active-client rates valid (M4)."""
        self.fd(2, record(client=2))
        self.fd(1, record(extra="drm-engine-gfx: 0 ns\n"))
        self.sample()
        self.fd(1, record(extra="drm-engine-gfx: 100000000 ns\n"))
        self.assertEqual(self.sample()[0], {42: 10.0})

    def test_unpaired_cycles_require_supported_fallback(self):
        """Unpaired cycles suppress totals until a matching ns rate is available (M4)."""
        self.fd(1, record(extra="drm-engine-gfx: 0 ns\n"))
        self.sample()
        self.fd(1, record(extra="drm-engine-gfx: 100000000 ns\n"))
        self.fd(2, record(driver="xe", client=2, extra="drm-cycles-ccs: 50\n"))
        self.assertEqual(self.sample()[0], {})
        self.fd(2, record(driver="xe", client=2, extra="drm-cycles-ccs: 100\ndrm-engine-ccs: 0 ns\n"))
        self.assertEqual(self.sample()[0], {})
        self.fd(1, record(extra="drm-engine-gfx: 300000000 ns\n"))
        self.fd(2, record(driver="xe", client=2, extra="drm-cycles-ccs: 150\ndrm-engine-ccs: 200000000 ns\n"))
        self.assertEqual(self.sample()[0], {42: 20.0})

    def test_capacity_domain_changes_and_frozen_interval_suppress_pid(self):
        """Invalid intervals on one engine suppress an otherwise valid PID sum (M4)."""
        self.fd(1, record(extra="drm-engine-gfx: 0 ns\ndrm-engine-copy: 0 ns\n"))
        self.sample()
        self.fd(1, record(extra="drm-engine-gfx: 100000000 ns\ndrm-engine-copy: 100000000 ns\ndrm-engine-capacity-copy: 2\n"))
        self.assertEqual(self.sample()[0], {})
        self.fd(1, record(extra="drm-engine-gfx: 200000000 ns\ndrm-cycles-copy: 10\ndrm-total-cycles-copy: 100\ndrm-engine-capacity-copy: 2\n"))
        self.assertEqual(self.sample()[0], {})
        self.fd(1, record(extra="drm-engine-gfx: 300000000 ns\ndrm-cycles-copy: 20\ndrm-total-cycles-copy: 100\ndrm-engine-capacity-copy: 2\n"))
        self.assertEqual(self.sample()[0], {})
        self.assertEqual(len(self.sampler._history), 2)


class AvailabilityTests(unittest.TestCase):
    """Check that missing proc clock metadata leaves DRM telemetry unavailable."""

    def test_unavailable_proc_clock_metadata(self):
        """Initialization failure yields empty samples without reading processes."""
        with patch("drm_gpu.psutil.boot_time", side_effect=RuntimeError("unavailable")):
            sampler = DrmGpuSampler()
        self.assertEqual(sampler.sample({42: 1001.0}), ({}, {}))
        sampler.close()
