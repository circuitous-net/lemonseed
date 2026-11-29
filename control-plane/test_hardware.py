#!/usr/bin/env python3
"""Unit tests for GPU discovery via lemond system-info and the vendor-aware
planner. No GPU or lemond required — lemond HTTP / nvidia-smi are mocked.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

CP = Path(__file__).resolve().parent
sys.path.insert(0, str(CP))

import catalog  # noqa: E402
import hardware  # noqa: E402

# A representative `vulkaninfo --summary` block for a single AMD device.
# Real format: "GPU0:" header line, then tab-indented "key = value" lines.
VULKANINFO_SUMMARY = """GPU0:
apiVersion     = 1.4.300
driverID       = AMD
driverName     = radv
deviceName     = AMD Radeon RX 6800
deviceType     = PHYSICAL_DEVICE_TYPE_DISCRETE_GPU
"""


class SystemInfoAmdGpuTests(unittest.TestCase):
    """46.2 enumerates AMD in devices.amd_gpu — budget on virtual_mem_gb."""

    def test_virtual_mem_is_the_plan_budget(self) -> None:
        # Real 46.2 entry (Radeon 8060S, from upstream's own API doc): the
        # dedicated vram_gb carve is tiny; the model must fit in the shared
        # virtual_mem_gb budget.
        info = {
            "devices": {
                "amd_gpu": [
                    {"available": True, "family": "gfx1151", "integrated": True,
                     "name": "Radeon 8060S Graphics (gfx1151)",
                     "virtual_mem_gb": 61.3, "vram_gb": 0.5},
                ],
            },
        }
        gpus = hardware._gpus_from_system_info(info)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["vendor"], "amd")
        self.assertAlmostEqual(gpus[0]["vram_gb"], 61.3, places=2)
        self.assertEqual(gpus[0]["family"], "gfx1151")
        self.assertTrue(gpus[0]["integrated"])

    def test_dgpu_without_virtual_mem_uses_vram(self) -> None:
        # A discrete card reports its own VRAM; virtual_mem_gb may be absent.
        info = {
            "devices": {
                "amd_gpu": [
                    {"available": True, "family": "gfx1101", "integrated": False,
                     "name": "Radeon RX 7600", "vram_gb": 8.0},
                ],
            },
        }
        gpus = hardware._gpus_from_system_info(info)
        self.assertEqual(gpus[0]["vram_gb"], 8.0)
        self.assertFalse(gpus[0]["integrated"])

    def test_unavailable_amd_placeholder_skipped(self) -> None:
        info = {
            "devices": {"amd_gpu": [
                {"available": False, "name": "", "error": "No AMD GPU found"},
            ]},
        }
        self.assertEqual(hardware._gpus_from_system_info(info), [])

    def test_both_vendors_no_double_count(self) -> None:
        # Each vendor is enumerated exactly once from its own device list —
        # the old llama-cli/vulkaninfo probes needed name de-duping; that
        # whole class of double counting is gone.
        info = {
            "devices": {
                "amd_gpu": [
                    {"available": True, "family": "gfx1101", "integrated": False,
                     "name": "Radeon RX 7600", "virtual_mem_gb": 8.0},
                ],
                "nvidia_gpu": [
                    {"available": True, "index": 0, "family": "sm_75",
                     "name": "GeForce GTX 1660 SUPER"},
                ],
            },
        }
        gpus = hardware._gpus_from_system_info(info)
        self.assertEqual(len(gpus), 2)
        self.assertEqual({g["vendor"] for g in gpus}, {"amd", "nvidia"})


class SystemInfoNvidiaFilterTests(unittest.TestCase):
    """lemond placeholder entries (available=false) must be skipped."""

    def test_unavailable_nvidia_placeholder_skipped(self) -> None:
        info = {
            "devices": {
                "nvidia_gpu": [
                    {"available": False, "name": "", "error": "No NVIDIA discrete GPU found"},
                ],
            },
        }
        self.assertEqual(hardware._gpus_from_system_info(info), [])

    def test_available_nvidia_is_kept(self) -> None:
        info = {
            "devices": {
                "nvidia_gpu": [
                    {"available": True, "index": 0, "name": "RTX 3090",
                     "vram_gb": 24, "driver_version": "560.35"},
                ],
            },
        }
        gpus = hardware._gpus_from_system_info(info)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["name"], "RTX 3090")
        self.assertTrue(gpus[0]["available"])

    def test_mixed_available_and_unavailable(self) -> None:
        info = {
            "devices": {
                "nvidia_gpu": [
                    {"available": True, "index": 0, "name": "RTX 3090",
                     "vram_gb": 24, "driver_version": "560.35"},
                    {"available": False, "name": "", "error": "gone"},
                ],
            },
        }
        gpus = hardware._gpus_from_system_info(info)
        self.assertEqual(len(gpus), 1)
        self.assertEqual(gpus[0]["name"], "RTX 3090")


class NvidiaCapacityFillTests(unittest.TestCase):
    """46.2's nvidia entries carry no vram_gb — _collect_gpus fills from smi."""

    def _reset(self) -> None:
        hardware._GPU_CACHE = []
        hardware._GPU_COLLECTED = False

    def test_smi_fills_missing_capacity_by_index(self) -> None:
        self._reset()
        info = {"devices": {"amd_gpu": [], "nvidia_gpu": [
            {"available": True, "index": 0, "family": "sm_75",
             "name": "GeForce GTX 1660 SUPER"},
        ]}}
        with mock.patch.object(hardware, "_lemond_get", return_value=info), \
             mock.patch.object(hardware, "_nvidia_gpus_smi",
                               return_value=[{"index": 0, "name": "GTX 1660 SUPER",
                                              "vram_gb": 6.0, "driver_version": "560"}]) as smi:
            gpus = hardware._collect_gpus()
        self.assertEqual(len(gpus), 1)
        self.assertAlmostEqual(gpus[0]["vram_gb"], 6.0)
        self.assertEqual(gpus[0]["driver_version"], "560")
        smi.assert_called_once()
        self._reset()

    def test_smi_not_called_when_capacity_present(self) -> None:
        self._reset()
        info = {"devices": {"amd_gpu": [], "nvidia_gpu": [
            {"available": True, "index": 0, "name": "RTX 3090", "vram_gb": 24},
        ]}}
        with mock.patch.object(hardware, "_lemond_get", return_value=info), \
             mock.patch.object(hardware, "_nvidia_gpus_smi") as smi:
            gpus = hardware._collect_gpus()
        self.assertAlmostEqual(gpus[0]["vram_gb"], 24)
        smi.assert_not_called()
        self._reset()


class SelectBackendTests(unittest.TestCase):
    def test_nvidia_prefers_cuda(self) -> None:
        hw = {"gpus": [{"vendor": "nvidia", "name": "RTX 3090", "vram_gb": 24}]}
        self.assertEqual(catalog.select_backend(hw), "cuda")

    def test_amd_prefers_vulkan(self) -> None:
        hw = {"gpus": [{"vendor": "amd", "name": "RX 6800", "vram_gb": 0}]}
        self.assertEqual(catalog.select_backend(hw), "vulkan")

    def test_no_gpu_falls_back_to_cpu(self) -> None:
        self.assertEqual(catalog.select_backend({"gpus": []}), "cpu")

    def test_nvidia_wins_over_amd(self) -> None:
        hw = {
            "gpus": [
                {"vendor": "amd", "name": "iGPU", "vram_gb": 0},
                {"vendor": "nvidia", "name": "RTX 1660", "vram_gb": 6},
            ]
        }
        self.assertEqual(catalog.select_backend(hw), "cuda")

    def test_llvmpipe_only_falls_back_to_cpu(self) -> None:
        # After the filter, a box with only llvmpipe has no AMD GPU entry,
        # so select_backend must return "cpu".
        hw = {"gpus": []}
        self.assertEqual(catalog.select_backend(hw), "cpu")

    def test_amd_igpu_selects_vulkan(self) -> None:
        hw = {"gpus": [{"vendor": "amd", "name": "Radeon 8060S", "vram_gb": 0}]}
        self.assertEqual(catalog.select_backend(hw), "vulkan")


class PlanModelTests(unittest.TestCase):
    def _hw(self, gpus: list, backend_state: str | None = None) -> dict:
        info: dict = {}
        if backend_state is not None:
            info["recipes"] = {"llamacpp": {"backends": {
                "cuda": {"state": backend_state},
                "vulkan": {"state": backend_state},
            }}}
        return {
            "gpus": gpus,
            "ram_gb": 32,
            "lemond": {"healthy": True, "system_info": info},
        }

    def test_amd_vulkan_zero_vram_selects_small_model(self) -> None:
        # AMD Vulkan reports vram_gb=0; the planner must still select a model
        # (VRAM fit is delegated to lemond at load time) rather than bailing.
        # With 32 GiB RAM the best Gemma that fits is 26B-A4B (20+10 <= 32);
        # 31B needs 36 GiB.
        plan = catalog.plan_model(self._hw([{"vendor": "amd", "name": "RX 6800", "vram_gb": 0}]))
        self.assertEqual(plan["state"], "selected")
        self.assertEqual(plan["selection"]["id"], "Gemma-4-26B-A4B-it-GGUF")

    def test_no_gpu_cpu_inference_selects(self) -> None:
        # 32 GiB RAM, no GPU: CPU inference is supported; the planner picks
        # the largest model that fits in system RAM (weights + overhead).
        plan = catalog.plan_model(self._hw([]))
        self.assertEqual(plan["state"], "selected")
        self.assertIsNotNone(plan["selection"])
        self.assertIn("CPU inference", plan["reason"])

    def test_nvidia_cuda_unsupported_not_ready(self) -> None:
        plan = catalog.plan_model(
            self._hw([{"vendor": "nvidia", "name": "RTX 3090", "vram_gb": 24}], "unsupported")
        )
        self.assertEqual(plan["state"], "not-ready")
        self.assertIn("llamacpp:cuda", plan["reason"])

    def test_nvidia_cuda_ok_selects(self) -> None:
        plan = catalog.plan_model(
            self._hw([{"vendor": "nvidia", "name": "RTX 3090", "vram_gb": 24}], "installed")
        )
        self.assertEqual(plan["state"], "selected")


if __name__ == "__main__":
    unittest.main()
