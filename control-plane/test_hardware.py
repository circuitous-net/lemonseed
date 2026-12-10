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


def _fixture_listing() -> list[dict]:
    """A lemond catalog listing for a big box (Gemma family offered)."""

    def entry(name: str, size: float) -> dict:
        repo = f"unsloth/{name}"
        return {
            "name": name, "raw_id": name, "recipe": "llamacpp",
            "labels": ["chat"], "size_gb": size, "downloaded": False,
            "repo": repo,
            "dir_name": f"models--{repo.split('/')[0]}--{repo.split('/')[1]}",
            "checkpoint": f"{repo}:Q4_K_M",
        }

    return [entry("Gemma-4-E2B-it-GGUF", 4.09), entry("Gemma-4-12B-it-GGUF", 8.5)]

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


class CollectHardwareCacheTests(unittest.TestCase):
    """The picker's GET used to pay a lemond system-info round-trip per poll.

    A short TTL serves a burst of portal requests from one probe; the cache
    must hand out copies (a caller mutating its report must not poison it) and
    tests/force paths bypass with max_age=0.
    """

    def setUp(self) -> None:
        hardware.invalidate_hardware_cache()

    def tearDown(self) -> None:
        hardware.invalidate_hardware_cache()

    def test_burst_of_calls_probes_lemond_once(self) -> None:
        info = {"devices": {"amd_gpu": []}}
        with mock.patch.object(hardware, "_lemond_get", return_value=info) as probe, \
             mock.patch.object(hardware, "_collect_gpus", return_value=[]), \
             mock.patch.object(hardware, "_mem_total_gb", return_value=32.0), \
             mock.patch.object(
                 hardware, "_disk_free",
                 return_value={"path": "/x", "total_bytes": 1, "free_bytes": 1},
             ):
            first = hardware.collect_hardware()
            second = hardware.collect_hardware()
        probe.assert_called_once()
        self.assertEqual(first["ram_gb"], 32.0)
        self.assertEqual(second, first)

    def test_cached_reports_are_copies(self) -> None:
        info: dict = {"devices": {"amd_gpu": []}}
        with mock.patch.object(hardware, "_lemond_get", return_value=info), \
             mock.patch.object(hardware, "_collect_gpus", return_value=[]), \
             mock.patch.object(hardware, "_mem_total_gb", return_value=32.0), \
             mock.patch.object(
                 hardware, "_disk_free",
                 return_value={"path": "/x", "total_bytes": 1, "free_bytes": 1},
             ):
            report = hardware.collect_hardware()
        report["lemond"]["healthy"] = False
        self.assertTrue(hardware.collect_hardware()["lemond"]["healthy"])

    def test_max_age_zero_forces_a_fresh_probe(self) -> None:
        info: dict = {"devices": {"amd_gpu": []}}
        with mock.patch.object(hardware, "_lemond_get", return_value=info) as probe, \
             mock.patch.object(hardware, "_collect_gpus", return_value=[]), \
             mock.patch.object(hardware, "_mem_total_gb", return_value=32.0), \
             mock.patch.object(
                 hardware, "_disk_free",
                 return_value={"path": "/x", "total_bytes": 1, "free_bytes": 1},
             ):
            hardware.collect_hardware()
            hardware.collect_hardware(max_age=0)
        self.assertEqual(probe.call_count, 2)


class PlanModelTests(unittest.TestCase):
    def setUp(self) -> None:
        # Discovery is a live lemond call; unit tests use the fixture listing.
        self._discovery = mock.patch.object(
            catalog, "discover_models", return_value=_fixture_listing()
        )
        self._discovery.start()

    def tearDown(self) -> None:
        self._discovery.stop()
        catalog.invalidate_discovery_cache()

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

    def test_amd_vulkan_zero_vram_selects_largest_listed(self) -> None:
        # AMD Vulkan reports vram_gb=0; the planner must still select a model
        # (VRAM fit is lemond's call — its listing is runnability-filtered and
        # its load decides residency), not bail on an unknown budget.
        plan = catalog.plan_model(self._hw([{"vendor": "amd", "name": "RX 6800", "vram_gb": 0}]))
        self.assertEqual(plan["state"], "selected")
        self.assertIsNotNone(plan["selection"])

    def test_no_gpu_cpu_inference_selects(self) -> None:
        # 32 GiB RAM, no GPU: CPU inference is supported; the largest Gemma
        # lemond lists for this box wins (lemond owns will-it-fit).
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


class ContainerBackendTests(unittest.TestCase):
    """P5.3: container engines lemond installs are first-class load targets."""

    def setUp(self) -> None:
        catalog.invalidate_discovery_cache()
        self._docker = mock.patch.object(
            catalog, "_container_tool_ready", return_value=True
        )
        self._docker.start()
        self.addCleanup(self._docker.stop)

    def _hw(self, backends: dict, vendors: tuple[str, ...] = ("amd",)) -> dict:
        info = {"recipes": {"llamacpp": {"backends": backends}}}
        return {
            "gpus": [{"vendor": v, "name": "GPU"} for v in vendors],
            "ram_gb": 32,
            "lemond": {"healthy": True, "system_info": info},
        }

    def test_native_backend_wins_over_installed_container(self) -> None:
        hw = self._hw({
            "vulkan": {"state": "installed", "tier": "core", "format": "native"},
            "halobox": {"state": "installed", "tier": "guest", "format": "container"},
        })
        self.assertEqual(catalog.select_backend(hw), "vulkan")

    def test_installed_container_backend_is_used_when_no_native(self) -> None:
        hw = self._hw({
            "halobox": {"state": "installed", "tier": "guest", "format": "container"},
        })
        self.assertEqual(catalog.select_backend(hw), "halobox")

    def test_container_preflight_gates_the_offer(self) -> None:
        # Docker socket absent (preflight off): fall back to CPU even though
        # lemond reports the container engine installed.
        hw = self._hw({
            "halobox": {"state": "installed", "tier": "guest", "format": "container"},
            "cpu": {"state": "installed", "tier": "core", "format": "native"},
        })
        with mock.patch.object(catalog, "_container_tool_ready", return_value=False):
            self.assertEqual(catalog.select_backend(hw), "cpu")

    def test_core_tier_container_preferred_over_guest(self) -> None:
        hw = self._hw({
            "halobox": {"state": "installed", "tier": "guest", "format": "container"},
            "nathanw": {"state": "installed", "tier": "core", "format": "container"},
        })
        self.assertEqual(catalog.select_backend(hw), "nathanw")

    def test_unsupported_container_never_selected(self) -> None:
        hw = self._hw({
            "halobox": {"state": "unsupported", "tier": "guest", "format": "container"},
        })
        # Vendor inference fallback; plan_model's gate then refuses with the
        # precise reason.
        self.assertEqual(catalog.select_backend(hw), "vulkan")

    def test_plan_reason_carries_lemonds_narrative(self) -> None:
        hw = self._hw({
            "vulkan": {
                "state": "installable",
                "tier": "core",
                "format": "native",
                "message": "Podman/Docker needs crun",
                "action": "Install crun",
            },
        })
        plan = catalog.plan_model(hw, entries=_fixture_listing())
        self.assertEqual(plan["state"], "not-ready")
        self.assertIn("crun", plan["reason"])


if __name__ == "__main__":
    unittest.main()
