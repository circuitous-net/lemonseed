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


if __name__ == "__main__":
    unittest.main()
