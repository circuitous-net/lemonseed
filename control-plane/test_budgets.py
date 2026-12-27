#!/usr/bin/env python3
"""Unit tests for the M10 budget model (MODEL-SPEED-BIAS design).

Pure math + probe plumbing — no GPU, lemond, lshw or the Nix-built bandwidth
probe required; external calls are mocked.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

CP = Path(__file__).resolve().parent
sys.path.insert(0, str(CP))

import budgets  # noqa: E402


def _gpu(vendor="nvidia", vram=8.0, integrated=False, index=0, name=None):
    return {
        "index": index,
        "name": name or f"{vendor} GPU {index}",
        "vram_gb": vram,
        "vendor": vendor,
        "integrated": integrated,
    }


def _hw(gpus, ram=32.0):
    return {"gpus": gpus, "ram_gb": ram}


class PlatformKindTests(unittest.TestCase):
    def test_discrete_card(self) -> None:
        self.assertEqual(budgets.platform_kind(_hw([_gpu()])), "discrete")

    def test_integrated_only_is_uma(self) -> None:
        hw = _hw([_gpu(vendor="amd", vram=61.3, integrated=True)])
        self.assertEqual(budgets.platform_kind(hw), "uma")

    def test_no_gpus_is_cpu_only(self) -> None:
        self.assertEqual(budgets.platform_kind(_hw([])), "cpu_only")

    def test_dgpu_wins_over_igpu(self) -> None:
        # lemond prefers discrete cards whenever any exist; an iGPU beside a
        # dGPU contributes nothing.
        hw = _hw([_gpu(vendor="amd", vram=61.3, integrated=True), _gpu(index=1)])
        self.assertEqual(budgets.platform_kind(hw), "discrete")

    def test_zero_vram_placeholder_is_not_a_gpu(self) -> None:
        # lemond's unavailable-device placeholders carry no capacity and must
        # not turn a CPU-only box into an UMA one.
        self.assertEqual(
            budgets.platform_kind(_hw([_gpu(vendor="amd", vram=0.0)])), "cpu_only"
        )


class DiscreteBudgetTests(unittest.TestCase):
    def test_headroom_is_per_card(self) -> None:
        # Two 8 GB cards: 14 usable GiB, not 16 − one scalar headroom.
        budgets_out = budgets.compute_budgets(_hw([_gpu(index=0), _gpu(index=1)]))
        self.assertAlmostEqual(budgets_out["usable_vram_gb"], 14.0, places=2)

    def test_single_card_headroom(self) -> None:
        budgets_out = budgets.compute_budgets(_hw([_gpu()]))
        self.assertAlmostEqual(budgets_out["usable_vram_gb"], 7.0, places=2)

    def test_spill_budget_reserves_for_lemonseed(self) -> None:
        budgets_out = budgets.compute_budgets(_hw([_gpu()], ram=32.0))
        self.assertAlmostEqual(budgets_out["spill_budget_gb"], 26.0, places=2)

    def test_card_smaller_than_headroom_clamps_to_zero(self) -> None:
        hw = _hw([_gpu(vram=0.5), _gpu(index=1, vram=8.0)])
        budgets_out = budgets.compute_budgets(hw)
        self.assertAlmostEqual(budgets_out["usable_vram_gb"], 7.0, places=2)

    def test_no_spill_budget_on_uma(self) -> None:
        # UMA never spills: the value must be absent so downstream code cannot
        # consult it by accident.
        hw = _hw([_gpu(vendor="amd", vram=61.3, integrated=True)])
        self.assertIsNone(budgets.compute_budgets(hw)["spill_budget_gb"])


class UmaBudgetTests(unittest.TestCase):
    def test_pool_subtracts_uma_headroom(self) -> None:
        hw = _hw([_gpu(vendor="amd", vram=61.3, integrated=True)], ram=96.0)
        budgets_out = budgets.compute_budgets(hw)
        self.assertEqual(budgets_out["platform"], "uma")
        self.assertAlmostEqual(budgets_out["pool_budget_gb"], 57.3, places=2)

    def test_uma_pool_is_not_credited_against_ram(self) -> None:
        # The pool IS system memory on an APU; ram_total must not be added
        # anywhere in the UMA branch.
        hw = _hw([_gpu(vendor="amd", vram=61.3, integrated=True)], ram=96.0)
        budgets_out = budgets.compute_budgets(hw)
        self.assertIsNone(budgets_out["spill_budget_gb"])
        self.assertAlmostEqual(budgets_out["pool_budget_gb"], 57.3, places=2)


class CpuOnlyBudgetTests(unittest.TestCase):
    def test_ram_budget_only(self) -> None:
        budgets_out = budgets.compute_budgets(_hw([], ram=32.0))
        self.assertEqual(budgets_out["platform"], "cpu_only")
        self.assertAlmostEqual(budgets_out["spill_budget_gb"], 26.0, places=2)
        self.assertIsNone(budgets_out["pool_budget_gb"])


class ContextTierTests(unittest.TestCase):
    def test_band_edges_match_the_design_table(self) -> None:
        # RTX 2080-class (8 GB): q8_0/q8_0 @ 64k.
        tier = budgets.context_tier(7.0)
        self.assertEqual((tier["kv_k_dtype"], tier["kv_v_dtype"]), ("q8_0", "q8_0"))
        self.assertEqual(tier["target_ctx_tokens"], 65536)

    def test_below_smallest_band_gets_q4_v(self) -> None:
        tier = budgets.context_tier(3.0)
        self.assertEqual(tier["kv_k_dtype"], "q8_0")
        self.assertEqual(tier["kv_v_dtype"], "q4_0")

    def test_mid_and_large_bands(self) -> None:
        self.assertEqual(budgets.context_tier(20.0)["target_ctx_tokens"], 131072)
        self.assertEqual(budgets.context_tier(96.0)["target_ctx_tokens"], 262144)

    def test_strix_halo_pool_lands_in_the_top_band(self) -> None:
        hw = _hw([_gpu(vendor="amd", vram=61.3, integrated=True)], ram=96.0)
        budgets_out = budgets.compute_budgets(hw)
        self.assertEqual(budgets_out["context_tier"]["target_ctx_tokens"], 262144)

    def test_eight_gb_card_gets_the_second_band(self) -> None:
        budgets_out = budgets.compute_budgets(_hw([_gpu()]))
        self.assertEqual(budgets_out["context_tier"]["target_ctx_tokens"], 65536)
        self.assertEqual(budgets_out["context_tier"]["kv_v_dtype"], "q8_0")


class ContextRoundingTests(unittest.TestCase):
    def test_rounds_down_to_tiles(self) -> None:
        self.assertEqual(budgets.round_to_tile(100000), 99840)
        self.assertEqual(budgets.round_to_tile(131072), 131072)

    def test_never_below_one_tile(self) -> None:
        self.assertEqual(budgets.round_to_tile(1), 256)

    def test_floor_is_tile_aligned(self) -> None:
        # CTX_FLOOR_TOKENS must be a multiple of the tile size, or rounding
        # could push an offered window below the floor.
        self.assertEqual(budgets.CTX_FLOOR_TOKENS % budgets.CTX_TILE_TOKENS, 0)
        self.assertGreater(budgets.CTX_FLOOR_TOKENS, 64000)


class RamBandwidthTests(unittest.TestCase):
    def setUp(self) -> None:
        budgets._BW_COLLECTED = False
        budgets._BW_CACHE = None

    def test_absent_binary_is_attempted_once_per_process(self) -> None:
        # One probe attempt per control-plane lifetime, success or failure: a
        # retry loop re-ran a hanging/broken binary on every hardware refresh
        # while holding the collect lock (BM feedback). A reboot gets a fresh
        # try; this process does not re-probe.
        with mock.patch.object(budgets.shutil, "which", return_value=None):
            self.assertIsNone(budgets.ram_bandwidth_gbs())
            self.assertIsNone(budgets.ram_bandwidth_gbs())  # cached, no retry
            self.assertTrue(budgets._BW_COLLECTED)

    def test_parses_probe_output(self) -> None:
        with mock.patch.object(budgets.shutil, "which", return_value="/usr/bin/lemonseed-ram-bw"), \
             mock.patch.object(budgets.subprocess, "check_output", return_value="ram_bw_gbs=23.7\n"):
            self.assertAlmostEqual(budgets.ram_bandwidth_gbs(), 23.7, places=2)
        self.assertTrue(budgets._BW_COLLECTED)

    def test_second_call_is_cached(self) -> None:
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return "ram_bw_gbs=19.0\n"

        with mock.patch.object(budgets.shutil, "which", return_value="/usr/bin/lemonseed-ram-bw"), \
             mock.patch.object(budgets.subprocess, "check_output", side_effect=fake_run):
            budgets.ram_bandwidth_gbs()
            budgets.ram_bandwidth_gbs()
        self.assertEqual(len(calls), 1)

    def test_plausible_range_guard(self) -> None:
        # A probe that reports garbage failed — it must not poison the cache.
        for bad in ("ram_bw_gbs=0.00\n", "ram_bw_gbs=99999\n", ""):
            self.assertIsNone(budgets._parse_ram_bw(bad))
        self.assertAlmostEqual(budgets._parse_ram_bw("ram_bw_gbs=13.8\n"), 13.8, places=2)


class LshwMemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        budgets._DIMM_COLLECTED = False
        budgets._DIMM_CACHE = []

    def test_missing_lshw_is_empty_not_an_error(self) -> None:
        with mock.patch.object(budgets.shutil, "which", return_value=None):
            self.assertEqual(budgets.memory_modules(), [])

    LSHW_JSON = '{"id":"memory","children":[{"id":"bank:0","slot":"DIMM0",'\
        '"description":"DIMM DDR4 Synchronous 3000 MHz","size":8589934592,'\
        '"speed":"3000 MT/s"},{"id":"bank:1","slot":"DIMM1",'\
        '"description":"DIMM DDR4 Synchronous 3000 MHz","size":8589934592,"speed":"3000 MT/s"}]}'

    def test_parses_populated_banks(self) -> None:
        with mock.patch.object(budgets.shutil, "which", return_value="/usr/sbin/lshw"), \
             mock.patch.object(budgets.subprocess, "check_output", return_value=self.LSHW_JSON):
            modules = budgets.memory_modules()
        self.assertEqual(len(modules), 2)
        self.assertAlmostEqual(sum(m["size_gb"] for m in modules), 16.0, places=2)
        self.assertEqual(modules[0]["speed_mts"], 3000)

    def test_boot_cached(self) -> None:
        with mock.patch.object(budgets.shutil, "which", return_value="/usr/sbin/lshw"), \
             mock.patch.object(budgets.subprocess, "check_output", return_value=self.LSHW_JSON):
            budgets.memory_modules()
            budgets.memory_modules()


class ReportIntegrationTests(unittest.TestCase):
    """hardware._collect_hardware_uncached carries the fit inputs."""

    def test_collect_report_carries_fit_inputs(self) -> None:
        import hardware

        with mock.patch.object(hardware, "_lemond_get", return_value=None), \
             mock.patch.object(budgets, "ram_bandwidth_gbs", return_value=23.5), \
             mock.patch.object(budgets, "memory_modules", return_value=[]):
            report = hardware._collect_hardware_uncached()
        self.assertAlmostEqual(report["memory_bandwidth_gbs"], 23.5, places=2)
        self.assertEqual(report["memory_modules"], [])


if __name__ == "__main__":
    unittest.main()
