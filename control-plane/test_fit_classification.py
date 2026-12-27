#!/usr/bin/env python3
"""Fixture tests for the M10 fit/speed classification (MODEL-SPEED-BIAS).

The fixtures reproduce the review scenarios without any hardware: the beta
box (8 GB VRAM / 32 GB RAM) from the incident report, an UMA APU pool
(Strix-Halo-class), and a CPU-only box. Bandwidth is mocked — it is a boot
probe input, not under test here.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

CP = Path(__file__).resolve().parent
sys.path.insert(0, str(CP))

import budgets  # noqa: E402
import catalog  # noqa: E402

BANDWIDTH = 23.5  # GB/s — plausible DDR4-class measured number


def _budgets(gpus, ram):
    with mock.patch.object(budgets, "ram_bandwidth_gbs", return_value=BANDWIDTH):
        return budgets.compute_budgets({"gpus": gpus, "ram_gb": ram})


BETA = _budgets([{"vram_gb": 8.0, "integrated": False, "vendor": "nvidia"}], 32.0)
UMA = _budgets(
    [{"vram_gb": 61.3, "integrated": True, "vendor": "amd", "name": "Radeon 8060S"}],
    96.0,
)
CPU_ONLY = _budgets([], 32.0)


def _row(name, size=None, checkpoint="Q4_K_M", score=60.0, params_b=None, **extra):
    row = {
        "name": name,
        "display_name": name.replace("-GGUF", ""),
        "id": name,
        "weights_gb": size if size is not None else 0.0,
        "size_gb": size,
        "checkpoint": f"unsloth/{name.split('-GGUF')[0]}:{checkpoint}" if "-GGUF" in name else name,
        "score": score,
    }
    row.update(extra)
    return row


def _classify(row, platform_budgets):
    wm = None
    if row.get("score") is not None:
        # Mirror whatmodel rows: params_b rides on the score fixture.
        total = row.pop("_params_b", None)
        wm = {"params_b": total} if total else None
    return catalog.classify_fit({**row, "_wm": wm}, platform_budgets)


class ProfileParsingTests(unittest.TestCase):
    def test_moe_name_token_sets_active_and_moe(self) -> None:
        profile = catalog.model_profile(
            {"name": "Gemma-4-26B-A4B-it-GGUF"}, {"params_b": 25.6}
        )
        self.assertTrue(profile["moe"])
        self.assertAlmostEqual(profile["total_params_b"], 25.6, places=2)
        self.assertAlmostEqual(profile["active_params_b"], 4.0, places=2)
        self.assertFalse(profile["active_unknown"])

    def test_dense_name_without_token_is_dense(self) -> None:
        profile = catalog.model_profile({"name": "Qwen3.5-9B-it-GGUF"}, {"params_b": 9.2})
        self.assertFalse(profile["moe"])
        self.assertAlmostEqual(profile["total_params_b"], 9.2, places=2)
        self.assertFalse(profile["active_unknown"])

    def test_unmatched_name_is_flagged_unknown(self) -> None:
        # No A-token and no score row: nothing is known, not even total —
        # classification must treat this as dense-conservative.
        profile = catalog.model_profile({"name": "MysteryModel-30B-GGUF"}, None)
        self.assertTrue(profile["active_unknown"])
        self.assertIsNone(profile["total_params_b"])


class BetaBoxTests(unittest.TestCase):
    """8 GB VRAM / 32 GB RAM — the incident-report box."""

    def test_large_dense_is_unusable(self) -> None:
        # 18.8 GB weights can no longer be rejected on space alone (corrected
        # GQA KV fits the combined budget), but a dense spill reads the whole
        # file per token: the speed floor rejects it — this is the incident
        # model, and it must stay unusable.
        fit = _classify(_row("Qwen3.8-27B-it-GGUF", size=18.8, params_b=27.1), BETA)
        self.assertEqual(fit["placement"], "spilled")
        self.assertFalse(fit["usable"])
        self.assertTrue(fit["slow"])

    def test_large_low_active_moe_spills_and_clears_the_floor(self) -> None:
        fit = _classify(_row("Gemma-4-26B-A4B-it-GGUF", size=14.0, params_b=25.6), BETA)
        self.assertEqual(fit["placement"], "spilled")
        self.assertTrue(fit["moe"])
        self.assertGreaterEqual(fit["conservative_tps"], budgets.MIN_USABLE_TPS)
        self.assertTrue(fit["usable"])
        # The 7–15 GB band serves the floor window at q8_0/q8_0.
        self.assertEqual(fit["ctx_window_tokens"], 65536)
        self.assertEqual(fit["kv_k_dtype"], "q8_0")

    def test_small_moe_is_usable(self) -> None:
        # With the GQA-corrected KV slope a 4 GB MoE fits VRAM at the floor.
        fit = _classify(_row("LFM2.5-8B-A1B-GGUF", size=4.3, params_b=None), BETA)
        self.assertEqual(fit["placement"], "resident")
        self.assertTrue(fit["usable"])

    def test_tiny_model_fits_vram_resident(self) -> None:
        fit = _classify(_row("Tiny-0.5B-chat-GGUF", size=0.5, params_b=None), BETA)
        self.assertEqual(fit["placement"], "resident")
        self.assertTrue(fit["usable"])
        self.assertEqual(fit["ctx_window_tokens"], 65536)

    def test_estimated_weights_never_clear_a_gate_alone(self) -> None:
        # No lemond listing size: even a would-be resident fit stays unusable
        # until the real footprint is known.
        row = _row("Tiny-0.5B-chat-GGUF", size=None, params_b=0.5)
        fit = catalog.classify_fit({**row, "_wm": {"params_b": 0.5}}, BETA)
        self.assertEqual(fit["placement"], "resident")
        self.assertEqual(fit["weights_source"], "estimated")
        self.assertFalse(fit["usable"])

    def test_native_window_below_floor_is_rejected(self) -> None:
        row = _row("Tiny-0.5B-chat-GGUF", size=0.5, max_context_tokens=32768)
        fit = catalog.classify_fit({**row, "_wm": None}, BETA)
        self.assertEqual(fit["ctx_window_tokens"], 32768)  # native max, tile-aligned
        self.assertFalse(fit["usable"])

    def test_unknown_shape_is_dense_conservative(self) -> None:
        row = _row("MysteryModel-30B-GGUF", size=5.0)
        fit = catalog.classify_fit({**row, "_wm": None}, BETA)
        self.assertTrue(fit["active_unknown"])
        # Dense ratio ⇒ reads the whole file per token ⇒ below the floor.
        self.assertFalse(fit["usable"])


class UmaPoolTests(unittest.TestCase):
    """Strix-Halo-class: one pool, never spills."""

    def test_over_pool_model_is_rejected_not_spilled(self) -> None:
        # A 70B Q8 (~65 GB) plus floor KV exceeds the pool: UMA never spills,
        # so the model is simply rejected.
        row = _row("BigDense-70B-it-GGUF", size=65.0, params_b=70.0)
        fit = catalog.classify_fit({**row, "_wm": {"params_b": 70.0}}, UMA)
        self.assertIsNone(fit["placement"])
        self.assertFalse(fit["usable"])

    def test_in_pool_model_is_resident_with_top_tier_window(self) -> None:
        row = _row("MidDense-30B-it-GGUF", size=16.0, params_b=29.6)
        fit = catalog.classify_fit({**row, "_wm": {"params_b": 29.6}}, UMA)
        self.assertEqual(fit["placement"], "resident")
        # The pool lands in the ≥48 GB band.
        self.assertGreaterEqual(
            budgets.context_tier(float(UMA["pool_budget_gb"]))["target_ctx_tokens"],
            262144,
        )
        self.assertTrue(fit["usable"])


class CpuOnlyTests(unittest.TestCase):
    def test_small_dense_is_usable(self) -> None:
        fit = _classify(_row("Qwen3.5-1B-chat-GGUF", size=1.0, params_b=None), CPU_ONLY)
        self.assertEqual(fit["placement"], "spilled")  # runs from RAM
        self.assertGreaterEqual(fit["conservative_tps"], budgets.MIN_USABLE_TPS)
        self.assertTrue(fit["usable"])

    def test_mid_dense_is_slow_below_floor(self) -> None:
        fit = _classify(_row("Qwen3.5-4B-chat-GGUF", size=4.0, params_b=None), CPU_ONLY)
        self.assertIsNotNone(fit["placement"])
        self.assertLess(fit["conservative_tps"], budgets.MIN_USABLE_TPS)
        self.assertTrue(fit["slow"])
        self.assertFalse(fit["usable"])

    def test_below_floor_fallback_offers_the_fastest_slow_model(self) -> None:
        slow_a = _classify(_row("Qwen3.5-4B-chat-GGUF", size=4.0, params_b=None), CPU_ONLY)
        slow_b = _classify(_row("Qwen3.5-2B-chat-GGUF", size=2.0, params_b=None), CPU_ONLY)
        # Nothing clears the floor: fastest conservative tps wins.
        offered = catalog.usable_candidates([({"name": "a"}, slow_a), ({"name": "b"}, slow_b)])
        self.assertEqual(len(offered), 1)
        self.assertAlmostEqual(offered[0]["conservative_tps"], slow_b["conservative_tps"])

    def test_fallback_never_shadows_a_usable_candidate(self) -> None:
        good = _classify(_row("Qwen3.5-1B-chat-GGUF", size=1.0, params_b=None), CPU_ONLY)
        slow = _classify(_row("Qwen3.5-4B-chat-GGUF", size=4.0, params_b=None), CPU_ONLY)
        offered = catalog.usable_candidates([({"name": "a"}, good), ({"name": "b"}, slow)])
        self.assertEqual(len(offered), 1)
        self.assertTrue(offered[0]["usable"])

class LoadOptionsTests(unittest.TestCase):
    """catalog.load_options_for + the chat-ready load path (slice 3)."""

    def test_floor_window_and_tier_dtypes_on_load(self) -> None:
        selection = {"name": "LFM2.5-8B-A1B-GGUF", "size_gb": 4.3, "ctx_size": 16384}
        options = catalog.load_options_for(selection, {
            "gpus": [{"vram_gb": 8.0, "integrated": False, "vendor": "nvidia"}],
            "ram_gb": 32.0,
        })
        self.assertGreaterEqual(options["ctx_size"], budgets.CTX_FLOOR_TOKENS)
        self.assertEqual(options["llamacpp_args"], "-ctk q8_0 -ctv q8_0")
        self.assertFalse(options["below_floor"])

    def test_family_override_can_raise_but_not_lower(self) -> None:
        selection = {"name": "LFM2.5-8B-A1B-GGUF", "size_gb": 4.3, "ctx_size": 131072}
        options = catalog.load_options_for(selection, {"gpus": [], "ram_gb": 32.0})
        self.assertGreaterEqual(options["ctx_size"], 131072)
        low = dict(selection, ctx_size=16384)  # old-style family value
        options_low = catalog.load_options_for(low, {"gpus": [], "ram_gb": 32.0})
        self.assertEqual(options_low["ctx_size"], budgets.CTX_FLOOR_TOKENS)

    def test_native_below_floor_is_honored_and_flagged(self) -> None:
        selection = {
            "name": "Tiny-0.5B-chat-GGUF", "size_gb": 0.5, "ctx_size": 16384,
            "max_context_tokens": 32768,
        }
        options = catalog.load_options_for(selection, {"gpus": [], "ram_gb": 32.0})
        self.assertTrue(options["below_floor"])
        self.assertEqual(options["ctx_size"], 32768)

    def test_classification_failure_fails_open(self) -> None:
        with mock.patch.object(
            budgets, "compute_budgets", side_effect=RuntimeError("boom")
        ):
            options = catalog.load_options_for({"name": "x"}, {"gpus": [], "ram_gb": 32.0})
        self.assertEqual(options["ctx_size"], budgets.CTX_FLOOR_TOKENS)
        self.assertEqual(options["llamacpp_args"], "-ctk q8_0 -ctv q8_0")

    def test_client_payload_carries_kv_args(self) -> None:
        import lemond_client

        payload = lemond_client.build_load_payload(
            "m", backend="cuda", ctx_size=65536, llamacpp_args="-ctk q8_0 -ctv q4_0"
        )
        self.assertEqual(payload["ctx_size"], 65536)
        self.assertEqual(payload["llamacpp_backend"], "cuda")
        self.assertEqual(payload["llamacpp_args"], "-ctk q8_0 -ctv q4_0")
        # Omitted args must not ship a key lemond would treat as empty.
        bare = lemond_client.build_load_payload("m", ctx_size=16384)
        self.assertNotIn("llamacpp_args", bare)

    def test_chat_ready_load_options_helper_fails_open(self) -> None:
        import chat_ready

        with mock.patch.object(
            catalog, "load_options_for", side_effect=RuntimeError("boom")
        ):
            options = chat_ready._load_options({"ctx_size": 16384}, {"gpus": [], "ram_gb": 32.0})
        self.assertEqual(options["ctx_size"], 16384)
        self.assertIsNone(options["llamacpp_args"])


if __name__ == "__main__":
    unittest.main()
