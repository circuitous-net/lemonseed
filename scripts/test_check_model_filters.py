#!/usr/bin/env python3
"""Offline unit tests for scripts/check-model-filters.py (fixture data only)."""

from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

CP = Path(__file__).resolve().parent.parent / "control-plane"
SCRIPTS = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location(
    "check_model_filters", SCRIPTS / "check-model-filters.py"
)
assert _spec and _spec.loader
cmf = importlib.util.module_from_spec(_spec)
sys.modules["check_model_filters"] = cmf
_spec.loader.exec_module(cmf)


def _server_models() -> dict:
    """A miniature stand-in for the pinned release's server_models.json."""
    return {
        "Gemma-4-E2B-it-GGUF": {
            "checkpoint": "unsloth/gemma-4-E2B-it-GGUF:Q4_K_M",
            "recipe": "llamacpp",
            "labels": ["chat", "vision"],
        },
        "Gemma-4-12B-it-MTP-GGUF": {
            "checkpoint": "unsloth/Gemma-4-12B-it-MTP-GGUF:Q4_K_M",
            "recipe": "llamacpp",
            "labels": ["chat"],
        },
        "Gemma-3-27B-it-GGUF": {
            "checkpoint": "unsloth/gemma-3-27b-it-GGUF:Q4_K_M",
            "recipe": "llamacpp",
            "labels": ["chat"],
        },
        "Qwen3.8-27B-GGUF": {
            "checkpoint": "unsloth/Qwen3.8-27B-GGUF:Q4_K_M",
            "recipe": "llamacpp",
            "labels": ["chat", "vision"],
        },
        "Qwen2.5-Max-GGUF": {
            "checkpoint": "unsloth/Qwen2.5-Max-GGUF:Q4_K_M",
            "recipe": "llamacpp",
            "labels": ["chat"],
        },
        "nomic-embed-text-v1-GGUF": {
            "checkpoint": "nomic/nomic-embed-text-v1-GGUF",
            "recipe": "llamacpp",
            "labels": ["embeddings"],
        },
        "SD-Turbo": {
            "checkpoint": "stabilityai/sd-turbo:sd_turbo.safetensors",
            "recipe": "sd-cpp",
            "labels": ["image"],
        },
    }


def _family(**match_overrides) -> dict:
    match = {"recipe": "llamacpp", "labels": ["chat"], "regex": "gemma"}
    match.update(match_overrides)
    return {"id": "test-family", "match": match}


class CheckFamilyTests(unittest.TestCase):
    def test_family_with_matches_passes(self) -> None:
        status, detail = cmf.check_family(_family(), _server_models())
        self.assertEqual(status, cmf.OK)
        # E2B + the MTP twin + Gemma 3 (below the usual floor, still a match).
        self.assertIn("3 match(es)", detail)

    def test_min_version_at_the_floor_passes(self) -> None:
        # Gemma 3 and 4 both exist; floor 3 admits both.
        status, _ = cmf.check_family(_family(min_version=3), _server_models())
        self.assertEqual(status, cmf.OK)

    def test_min_version_above_every_match_fails_the_build(self) -> None:
        # Floor 5: even the MTP twin (4) is below it → a config typo, not a
        # marketing choice. This must fail loudly.
        status, detail = cmf.check_family(_family(min_version=5), _server_models())
        self.assertEqual(status, cmf.FAIL)
        self.assertIn("min_version", detail)

    def test_exclude_drops_matches_but_can_starve_a_family(self) -> None:
        # Excluding "mtp" leaves E2B and 3-27B — still passing.
        status, detail = cmf.check_family(_family(exclude=["mtp"]), _server_models())
        self.assertEqual(status, cmf.OK)
        self.assertIn("2 match(es)", detail)

    def test_label_requirement_filters_embeddings(self) -> None:
        # A chat family must not be satisfied by an embeddings-only entry.
        status, detail = cmf.check_family(
            _family(regex="nomic"), _server_models()
        )
        self.assertEqual(status, cmf.FAIL)

    def test_recipe_mismatch_is_ignored(self) -> None:
        # sd-cpp entries never satisfy an llamacpp family filter.
        status, _ = cmf.check_family(_family(regex="sd"), _server_models())
        self.assertEqual(status, cmf.FAIL)

    def test_invalid_regex_fails_loudly(self) -> None:
        status, detail = cmf.check_family(_family(regex="gemma("), _server_models())
        self.assertEqual(status, cmf.FAIL)
        self.assertIn("invalid regex", detail)

    def test_missing_regex_fails_loudly(self) -> None:
        status, _ = cmf.check_family({"id": "x", "match": {}}, _server_models())
        self.assertEqual(status, cmf.FAIL)


class RealOfferingTest(unittest.TestCase):
    """The in-tree offering file must be structurally checkable as-is."""

    def test_every_configured_family_has_a_match_block(self) -> None:
        import json

        offering = json.loads(
            (CP / "catalog" / "models.json").read_text(encoding="utf-8")
        )
        self.assertTrue(offering.get("families"))
        for family in offering["families"]:
            match = family.get("match") or {}
            self.assertIn("regex", match, f"{family.get('id')} has no regex")
            self.assertIn("recipe", match, f"{family.get('id')} has no recipe")


if __name__ == "__main__":
    unittest.main()
