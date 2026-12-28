#!/usr/bin/env python3
"""Unit tests for M10 phase 3/4: calibration ingest + fast/smart bias."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CP = Path(__file__).resolve().parent
sys.path.insert(0, str(CP))

import budgets  # noqa: E402
import calibration  # noqa: E402
import catalog  # noqa: E402

BANDWIDTH = 23.5


def _budgets():
    with mock.patch.object(budgets, "ram_bandwidth_gbs", return_value=BANDWIDTH):
        return budgets.compute_budgets({
            "gpus": [{"vram_gb": 8.0, "integrated": False, "vendor": "nvidia"}],
            "ram_gb": 32.0,
        })


class WpmTests(unittest.TestCase):
    def test_floor_tps_reads_faster_than_aloud(self) -> None:
        # 10 t/s floor ≈ 450 wpm — human reading pace, per the design table.
        self.assertGreater(calibration.wpm(budgets.MIN_USABLE_TPS), 400)

    def test_wpm_conversion_matches_the_design_rule(self) -> None:
        self.assertEqual(calibration.wpm(13.8), int(round(13.8 * calibration.WORDS_PER_TOKEN * 60)))


class CalibrationIngestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.file = Path(self.dir / "usage-2026-12-26.jsonl")
        with mock.patch.object(calibration, "hardware_signature", return_value="sig1"):
            records = [
                {"request": "LLM chat.completions", "model": "LFM2.5-8B-A1B-GGUF",
                 "status": "ok", "tokens_per_second": 12.0, "tokens_estimated": False},
                {"request": "LLM chat.completions", "model": "LFM2.5-8B-A1B-GGUF",
                 "status": "ok", "tokens_per_second": 14.0, "tokens_estimated": False},
                # Bad rows that must never count: failures, embeddings probes,
                # estimated tokens, non-positive rates.
                {"request": "LLM chat.completions", "model": "LFM2.5-8B-A1B-GGUF",
                 "status": "error", "tokens_per_second": 999.0},
                {"request": "embeddings", "model": "LFM2.5-8B-A1B-GGUF",
                 "status": "ok", "tokens_per_second": 999.0},
                {"request": "LLM chat.completions", "model": "LFM2.5-8B-A1B-GGUF",
                 "status": "ok", "tokens_per_second": 0, "tokens_estimated": True},
            ]
        self.file.write_text("\n".join(json.dumps(r) for r in records), encoding="utf-8")
        self.report = {"gpus": [{"vram_gb": 8.0, "integrated": False, "vendor": "nvidia"}],
                       "ram_gb": 32.0}

    def test_ingest_persists_median_per_model(self) -> None:
        with mock.patch.object(calibration, "CALIBRATION_FILE", self.dir / "cal.json"), \
                mock.patch("hardware.collect_hardware", return_value=self.report), \
                mock.patch.object(calibration, "hardware_signature", return_value="sig1"):
            snapshot = calibration.ingest(self.file.parent, report=self.report)
        entry = snapshot["models"]["LFM2.5-8B-A1B-GGUF"]
        self.assertEqual(entry["samples"], 2)  # only the two good rows
        self.assertEqual(entry["tps_median"], 13.0)  # (12+14)/2

    def test_signature_mismatch_yields_no_measurements(self) -> None:
        with mock.patch.object(calibration, "CALIBRATION_FILE", self.dir / "cal.json"), \
                mock.patch("hardware.collect_hardware", return_value=self.report):
            calibration.ingest(self.file.parent, report=self.report)
        # A different box (different signature) sees nothing.
        other = {"gpus": [{"vram_gb": 24.0, "integrated": False, "vendor": "nvidia"}],
                 "ram_gb": 64.0}
        with mock.patch.object(calibration, "CALIBRATION_FILE", self.dir / "cal.json"), \
                mock.patch("hardware.collect_hardware", return_value=other):
            calibration._CACHE.clear()
            self.assertIsNone(calibration.measured_tps("LFM2.5-8B-A1B-GGUF"))


class BiasRankTests(unittest.TestCase):
    def setUp(self) -> None:
        self.b = _budgets()

    def _rows(self):
        entries = [
            # Top score, dense, spills slowly — must lose the auto-pick.
            {"name": "Qwen3.8-27B-it-GGUF", "size_gb": 18.8},
            # Spilled MoE that clears the floor.
            {"name": "Gemma-4-26B-A4B-it-GGUF", "size_gb": 14.0},
            # Resident tiny model, lowest score.
            {"name": "Tiny-0.5B-chat-GGUF", "size_gb": 0.5},
        ]
        rows = [dict(e) for e in entries]
        catalog.attach_fits(rows, self.b)
        return rows

    def test_over_budget_model_never_auto_picked(self) -> None:
        rows = self._rows()
        ranked = catalog.bias_rank(rows, "smart")
        # The slow dense spill may rank last but must never be auto-picked
        # while a usable candidate exists.
        chosen = catalog.auto_pick(ranked)
        self.assertIsNotNone(chosen)
        self.assertNotEqual(chosen["name"], "Qwen3.8-27B-it-GGUF")
        self.assertTrue(chosen["fit"]["usable"])

    def test_smart_keeps_spilled_leader_beyond_margin(self) -> None:
        rows = self._rows()
        moe = next(r for r in rows if "A4B" in r["name"])
        tiny = next(r for r in rows if "Tiny" in r["name"])
        moe["score"], tiny["score"] = 62.3, 60.0
        ranked = catalog.bias_rank(rows, "smart")
        # The spilled MoE beats the best resident by more than SCORE_MARGIN —
        # the quality win is worth the spill; top stays the MoE.
        self.assertEqual(ranked[0]["name"], moe["name"])

    def test_smart_margin_prefers_resident_within_points(self) -> None:
        rows = self._rows()
        moe = next(r for r in rows if "A4B" in r["name"])
        tiny = next(r for r in rows if "Tiny" in r["name"])
        moe["score"], tiny["score"] = 61.0, 60.5
        ranked = catalog.bias_rank(rows, "smart")
        # Resident within SCORE_MARGIN of the spilled leader wins the pick.
        self.assertEqual(ranked[0]["name"], tiny["name"])

    def test_fast_orders_by_weight_reads_per_token(self) -> None:
        rows = self._rows()
        moe = next(r for r in rows if "A4B" in r["name"])
        moe["score"] = 99.0  # high score must NOT win under Fast
        ranked = catalog.bias_rank(rows, "fast")
        self.assertEqual(ranked[0]["name"], "Tiny-0.5B-chat-GGUF")


class BiasChoiceFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.choice = self.tmp / "model-choice.json"
        patcher = mock.patch.object(catalog, "CHOICE_FILE", self.choice)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_bias_is_smart(self) -> None:
        (self.choice).write_text(json.dumps({"family": "auto"}), encoding="utf-8")
        self.assertEqual(catalog.current_bias(), "smart")

    def test_update_bias_preserves_the_pin(self) -> None:
        catalog.write_model_choice("qwen", model_id="Qwen3.5-9B-GGUF", bias="fast")
        self.assertEqual(catalog.current_bias(), "fast")
        saved = catalog.update_bias("smart")
        self.assertEqual(saved["model_id"], "Qwen3.5-9B-GGUF")
        self.assertEqual(saved["family"], "qwen")
        # Smart is the default: the file may omit the key but must read back.
        self.assertEqual(catalog.current_bias(), "smart")

    def test_update_bias_rejects_unknown_values(self) -> None:
        with self.assertRaises(ValueError):
            catalog.update_bias("balanced")


class VariantSwitchTests(unittest.TestCase):
    """M10 switch rules: silent variant swap when downloaded, hold + offer
    (picker prompt) when the preferred variant needs a download."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        for attr, name in (
            ("CHOICE_FILE", "model-choice.json"),
            ("SERVED_FILE", "served-model.json"),
        ):
            p = mock.patch.object(catalog, attr, self.tmp / name)
            p.start()
            self.addCleanup(p.stop)

    def _serve_under_smart(self) -> None:
        """Simulate a previous CP load of the Smart pick under Smart."""
        catalog.write_served("Gemma-4-31B-it-GGUF", 65536, "smart")

    def _plan(self, smart_downloaded: bool, fast_downloaded: bool):
        # Deterministic fits: the dense pick spills and crawls (~5 tok/s),
        # the MoE stays resident and quick (~80) — a real Fast variant. A box
        # where both run at the same speed has NO fast variant
        # (see test_no_fast_without_speedup).
        hw = {
            "gpus": [{"vram_gb": 20.0, "integrated": False, "vendor": "nvidia"}],
            "ram_gb": 32.0,
        }
        entries = [
            # Dense, higher score → the Smart pick.
            {"name": "Gemma-4-31B-it-GGUF", "repo": "unsloth/gemma-4",
             "recipe": "llamacpp", "labels": ["chat"],
             "size_gb": 18.8, "downloaded": smart_downloaded},
            # MoE, lower score → the Fast pick (smaller weight reads).
            {"name": "Gemma-4-26B-A4B-it-GGUF", "repo": "unsloth/gemma-4",
             "recipe": "llamacpp", "labels": ["chat"],
             "size_gb": 14.0, "downloaded": fast_downloaded},
        ]
        def _fake_fit(m, platform_budgets):
            spilled = m["name"].startswith("Gemma-4-31B")
            return {
                "placement": "spilled" if spilled else "resident",
                "usable": True,
                "conservative_tps": 5.0 if spilled else 80.0,
                "ctx_window_tokens": 65536,
                "kv_k_dtype": "q8_0", "kv_v_dtype": "q8_0",
                "weights_source": "gguf", "moe": not spilled,
                "total_params_b": 31.0 if spilled else 26.0,
                "active_params_b": 31.0 if spilled else 4.0,
                # Dense reads its whole 18.8 GB per token when spilled; the
                # MoE only touches ~2 GB of active experts.
                "weight_reads_per_token_gb": 18.8 if spilled else 2.1,
            }

        # Dense clearly smarter (8 pts, beyond the sticky-margin swap), MoE
        # still within FAST_SCORE_MARGIN — a legitimate Fast variant.
        fake_scores = {"Gemma-4-31B-it-GGUF": {"score": 68.0},
                       "Gemma-4-26B-A4B-it-GGUF": {"score": 60.0}}
        catalog.write_model_choice("gemma")
        with mock.patch.object(
            catalog, "discover_models", return_value=entries
        ), mock.patch.object(
            catalog, "load_scores", return_value=None
        ), mock.patch.object(
            catalog, "_match_score",
            side_effect=lambda e, s: fake_scores.get(e["name"]),
        ), mock.patch.object(
            catalog, "classify_fit", side_effect=_fake_fit
        ):
            plan = catalog.plan_model(hw)
            families = catalog.families_view(hw, entries=entries)
        by_id = {f["id"]: f for f in families}
        return plan, by_id["gemma"]

    def test_switch_to_downloaded_variant_is_silent(self) -> None:
        # Both variants on disk and the user changes Smart→Fast: the next
        # re-plan re-targets the family without any prompt or hold note.
        self._serve_under_smart()
        catalog.update_bias("fast")
        plan, family = self._plan(smart_downloaded=True, fast_downloaded=True)
        self.assertEqual(plan["selection"]["name"], "Gemma-4-26B-A4B-it-GGUF")
        variants = family["variants"]
        self.assertTrue(variants["smart"]["downloaded"])
        self.assertTrue(variants["fast"]["downloaded"])

    def test_unavailable_variant_holds_the_pin(self) -> None:
        # The Fast pick is NOT downloaded: switching to Fast keeps serving
        # the Smart pin (the picker prompts; the server never starts a pull).
        self._serve_under_smart()
        catalog.update_bias("fast")
        plan, family = self._plan(smart_downloaded=True, fast_downloaded=False)
        self.assertEqual(plan["selection"]["name"], "Gemma-4-31B-it-GGUF")
        self.assertFalse(family["variants"]["fast"]["downloaded"])

    def test_smart_and_fast_picks_are_distinct_variants(self) -> None:
        _plan, family = self._plan(smart_downloaded=False, fast_downloaded=False)
        v = family["variants"]
        self.assertEqual(v["smart"]["name"], "Gemma-4-31B-it-GGUF")
        self.assertEqual(v["fast"]["name"], "Gemma-4-26B-A4B-it-GGUF")


class FastVariantGateTests(unittest.TestCase):
    """A 'Fast' variant must be quicker AND not much worse (BM round: Qwen
    fast picked a 0.6B; Liquid fast picked the older same-speed model)."""

    def _rows(self, entries):
        hw = {
            "gpus": [{"vram_gb": 64.0, "integrated": False, "vendor": "nvidia"}],
            "ram_gb": 64.0,
        }
        cat = catalog.load_catalog()
        fam = [f for f in cat["families"] if f["id"] == "gemma"][0]
        models = catalog._family_models(fam, entries)
        catalog.attach_fits(models, budgets.compute_budgets(hw))
        return models

    def test_no_fast_without_speedup(self) -> None:
        # Same-shape siblings at the same speed: no Fast variant, whatever
        # the weight-read tie-break says.
        entries = [
            {"name": "Gemma-4-26B-A4B-it-GGUF", "repo": "unsloth/gemma-4",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 14.0,
             "downloaded": True},
            {"name": "LFM2-8B-A1B-GGUF", "repo": "liquid/lfm2",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 14.0,
             "downloaded": True},
        ]
        models = self._rows(entries)
        for m in models:  # same speed, different names
            m["fit"]["conservative_tps"] = 100.0
        self.assertIsNone(catalog._variant_pick(models, "fast"))

    def test_no_fast_for_much_worse_model(self) -> None:
        entries = [
            {"name": "Qwen4-35B-A3B-GGUF", "repo": "qwen/qwen4",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 20.0,
             "downloaded": True},
            {"name": "Qwen3-0.6B-GGUF", "repo": "qwen/qwen3",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 1.0,
             "downloaded": False},
        ]
        models = self._rows(entries)
        for m in models:
            m["fit"]["conservative_tps"] = (
                30.0 if "Qwen4" in m["name"] else 200.0
            )
            m["score"] = 69.9 if "Qwen4" in m["name"] else 55.0
        self.assertIsNone(catalog._variant_pick(models, "fast"))

    def test_no_fast_when_resident_without_speed_data(self) -> None:
        # BM round, real hardware (Strix Halo UMA): resident rows never get a
        # projected t/s — classify_fit only projects for spilled/CPU-only.
        # The gate must fall back to bytes-per-token: LFM2 vs LFM2.5 are the
        # same 1B-active shape at near-identical GGUF sizes (ratio ~1), so the
        # older model is NOT a Fast variant.
        fit = {"placement": "resident", "usable": True,
               "conservative_tps": None}
        entries = [
            {"name": "LFM2.5-8B-A1B-GGUF", "repo": "liquid/lfm25",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 9.0,
             "downloaded": True},
            {"name": "LFM2-8B-A1B-GGUF", "repo": "liquid/lfm2",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 8.9,
             "downloaded": True},
        ]
        models = self._rows(entries)
        for m in models:
            f = dict(fit)
            f["weight_reads_per_token_gb"] = (
                1.62 if "LFM2.5" in m["name"] else 1.58
            )
            m["fit"] = f
        self.assertIsNone(catalog._variant_pick(models, "fast"))

    def test_effective_bias_falls_back_to_smart(self) -> None:
        entries = [
            {"name": "LFM2-8B-A1B-GGUF", "repo": "liquid/lfm2",
             "recipe": "llamacpp", "labels": ["chat"], "size_gb": 14.0,
             "downloaded": True},
        ]
        models = self._rows(entries)
        for m in models:
            m["fit"]["conservative_tps"] = 100.0
        self.assertEqual(catalog.effective_bias(models, "fast"), "smart")
        self.assertEqual(catalog.effective_bias(models, "smart"), "smart")


class SameFamilyTests(unittest.TestCase):
    def test_variant_ids_share_a_family(self) -> None:
        self.assertTrue(catalog.same_family(
            "Nemotron-3-Nano-30B-A3B-GGUF", "NVIDIA-Nemotron-3.5-Bolt-74B-A9B-GGUF"
        ))
        self.assertFalse(catalog.same_family("Qwen3.8-27B-GGUF", "Gemma-4-E2B-it-GGUF"))
        self.assertTrue(catalog.same_family("X", "X"))


class ScoreKeyPrefixTests(unittest.TestCase):
    def test_vendor_prefixed_name_still_finds_its_score(self) -> None:
        entry = {"name": "NVIDIA-Nemotron-3.5-Bolt-74B-A9B-GGUF"}
        scores = {"nemotron-3-5-bolt-74b-a9b": {"score": 66.3}}
        hit = catalog._match_score(entry, scores)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["score"], 66.3)


if __name__ == "__main__":
    unittest.main()
