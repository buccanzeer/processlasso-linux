"""Tests for AMD dual-CCD X3D scheduler preference discovery."""
from __future__ import annotations

import unittest
from unittest import mock

import cpu_tools


class X3DModeTests(unittest.TestCase):
    def setUp(self):
        cpu_tools.clear_cpu_info_cache()

    def tearDown(self):
        cpu_tools.clear_cpu_info_cache()

    @mock.patch("cpu_tools.get_x3d_mode_path", return_value="/mode")
    @mock.patch("cpu_tools.get_smt_siblings_of", return_value={1, 3})
    @mock.patch("cpu_tools._parse_cpulist_file")
    @mock.patch("cpu_tools.detect_topology")
    def test_cpu_info_exposes_dedicated_feature_flags(
        self, topology, cpulist, _siblings, _path
    ):
        topology.return_value = cpu_tools.CPUTopology(
            kind=cpu_tools.TopologyKind.AMD_X3D,
            preferred={0, 1}, non_preferred={2, 3},
        )
        cpulist.side_effect = lambda path: (
            {0, 1, 2, 3} if path.endswith(("/present", "/online")) else set()
        )

        info = cpu_tools.get_cpu_info()

        self.assertTrue(info.features.amd_x3d)
        self.assertTrue(info.features.dual_ccd_x3d)
        self.assertTrue(info.features.x3d_mode_control)
        self.assertFalse(info.features.intel_hybrid)
        self.assertEqual(info.smt_siblings, {1, 3})

    @mock.patch("cpu_tools.get_x3d_mode_path", return_value=None)
    @mock.patch("cpu_tools.get_smt_siblings_of", return_value={1})
    @mock.patch("cpu_tools._parse_cpulist_file")
    @mock.patch("cpu_tools.detect_topology")
    def test_static_topology_is_detected_once_while_online_state_refreshes(
        self, topology, cpulist, _siblings, _path
    ):
        topology.return_value = cpu_tools.CPUTopology(
            kind=cpu_tools.TopologyKind.UNIFORM, preferred={0, 1}
        )
        online_states = iter(({0, 1}, {0}))
        cpulist.side_effect = lambda path: (
            {0, 1} if path.endswith("/present") else next(online_states)
        )

        first = cpu_tools.get_cpu_info()
        second = cpu_tools.get_cpu_info()

        topology.assert_called_once_with()
        self.assertEqual(first.online, {0, 1})
        self.assertEqual(second.online, {0})
        self.assertEqual(second.offline, {1})

    @mock.patch("cpu_tools.os.path.realpath", side_effect=lambda path: f"/real/{path}")
    @mock.patch("cpu_tools.glob.glob")
    def test_discovers_bound_device_without_assuming_instance(self, glob_paths, _realpath):
        glob_paths.return_value = [
            "/sys/bus/platform/drivers/amd_x3d_vcache/AMDI0101:37/amd_x3d_mode"
        ]

        path = cpu_tools.get_x3d_mode_path()

        self.assertIn("AMDI0101:37", path)
        glob_paths.assert_called_once_with(
            "/sys/bus/platform/drivers/amd_x3d_vcache/*/amd_x3d_mode"
        )
