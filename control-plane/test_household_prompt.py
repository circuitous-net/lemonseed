#!/usr/bin/env python3
"""Unit tests for the household identity prompt accessor (portability seam).

Pure logic + the real shipped manifest as fixture — no HTTP, no Postgres.
The contract under test: one canonical persona in ``owui-policy.json``,
rendered per surface — OWUI gets the text verbatim (exact-match tokens
substituted per request by OWUI), Hermes SOUL.md gets the token-bearing
sentences removed (SOUL.md loads verbatim; no template variables exist).
See ``control-plane/household_prompt.py``.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

CP = Path(__file__).resolve().parent
sys.path.insert(0, str(CP))

import household_prompt  # noqa: E402

REAL_MANIFEST = CP / "owui-policy.json"


def load_real_doc() -> dict:
    return json.loads(REAL_MANIFEST.read_text(encoding="utf-8"))


def write_manifest(doc: dict) -> Path:
    fd, name = tempfile.mkstemp(suffix=".json")
    with open(fd, "w", encoding="utf-8") as handle:
        json.dump(doc, handle)
    return Path(name)


class CanonicalLoadTests(unittest.TestCase):
    def tearDown(self) -> None:
        pending = getattr(self, "_paths", None)
        for path in pending or ():
            path.unlink(missing_ok=True)

    def _track(self, path: Path) -> Path:
        self._paths = getattr(self, "_paths", []) + [path]
        return path

    def test_real_manifest_loads_and_all_copies_agree(self) -> None:
        text = household_prompt.load_canonical(REAL_MANIFEST)
        self.assertTrue(text.startswith("You are Lemonseed,"))
        doc = load_real_doc()
        sites = [doc["settings"]["entries"]["models.default_params"]["value"]["system"]]
        for definition in doc["entities"]["models"]["definitions"].values():
            sites.append(definition["params"]["system"])
        self.assertEqual(len(sites), 3, "expected seed + two model definitions")
        self.assertEqual(set(sites), {text})

    def test_divergent_copies_refuse_to_load(self) -> None:
        doc = load_real_doc()
        first_id = sorted(doc["entities"]["models"]["definitions"])[0]
        doc["entities"]["models"]["definitions"][first_id]["params"]["system"] += " drift"
        path = self._track(write_manifest(doc))
        with self.assertRaises(household_prompt.PromptError):
            household_prompt.load_canonical(path)

    def test_missing_seed_refuses(self) -> None:
        doc = load_real_doc()
        del doc["settings"]["entries"]["models.default_params"]["value"]["system"]
        path = self._track(write_manifest(doc))
        with self.assertRaises(household_prompt.PromptError):
            household_prompt.load_canonical(path)

    def test_definition_without_system_refuses(self) -> None:
        doc = load_real_doc()
        first_id = sorted(doc["entities"]["models"]["definitions"])[0]
        del doc["entities"]["models"]["definitions"][first_id]["params"]["system"]
        path = self._track(write_manifest(doc))
        with self.assertRaises(household_prompt.PromptError):
            household_prompt.load_canonical(path)

    def test_empty_definitions_refuse(self) -> None:
        doc = load_real_doc()
        doc["entities"]["models"]["definitions"] = {}
        path = self._track(write_manifest(doc))
        with self.assertRaises(household_prompt.PromptError):
            household_prompt.load_canonical(path)


class OwuiRenderTests(unittest.TestCase):
    def test_verbatim_canonical_with_exact_match_tokens(self) -> None:
        rendered = household_prompt.render_owui()
        canonical = household_prompt.load_canonical()
        self.assertEqual(rendered, canonical)
        self.assertIn("{{USER_NAME}}", rendered)
        self.assertIn("{{CURRENT_DATE}}", rendered)

    def test_spaced_placeholder_forms_rejected(self) -> None:
        # The original "does not know my name" bug: spaced tokens never
        # substitute in OWUI (exact match only), so the renderer refuses them.
        with self.assertRaises(household_prompt.PromptError):
            household_prompt.render_owui("Hi {{ USER_NAME }}, today is {{ CURRENT_DATE }}.")

    def test_canonical_has_no_spaced_tokens(self) -> None:
        rendered = household_prompt.render_owui()
        self.assertNotIn("{{ ", rendered)
        self.assertNotIn(" }}", rendered)


class HermesSoulRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.canonical = household_prompt.load_canonical()
        self.soul = household_prompt.render_hermes_soul()

    def test_no_brace_characters_survive(self) -> None:
        self.assertNotIn("{", self.soul)
        self.assertNotIn("}", self.soul)

    def test_token_sentences_removed(self) -> None:
        self.assertNotIn("address them as", self.soul)
        self.assertNotIn("Today's date is", self.soul)
        self.assertNotIn("USER_NAME", self.soul)
        self.assertNotIn("CURRENT_DATE", self.soul)

    def test_identity_header_byte_identical(self) -> None:
        self.assertEqual(self.soul.splitlines()[0], self.canonical.splitlines()[0])
        self.assertTrue(self.soul.startswith("You are Lemonseed,"))

    def test_all_sections_preserved(self) -> None:
        for heading in ("## The household", "## How to help",
                        "## Acting on the household", "## Safety"):
            with self.subTest(heading=heading):
                self.assertIn(heading, self.soul)

    def test_bullet_structure_preserved(self) -> None:
        def bullets(text: str) -> list[str]:
            return [line for line in text.splitlines() if line.startswith("- ")]

        self.assertEqual(bullets(self.soul), bullets(self.canonical))

    def test_single_trailing_newline(self) -> None:
        self.assertTrue(self.soul.endswith("\n"))
        self.assertFalse(self.soul.endswith("\n\n"))

    def test_blank_line_runs_collapse(self) -> None:
        self.assertNotIn("\n\n\n", self.soul)

    def test_unresolvable_token_pattern_fails_loudly(self) -> None:
        # A lowercase/unknown token shape the stripper cannot resolve must
        # raise rather than ship literal braces to the model.
        with self.assertRaises(household_prompt.PromptError):
            household_prompt.render_hermes_soul("Hello {{user_name}} world.\n")

    def test_explicit_text_overrides_manifest(self) -> None:
        soul = household_prompt.render_hermes_soul("Plain identity, no tokens.\n")
        self.assertEqual(soul, "Plain identity, no tokens.\n")


if __name__ == "__main__":
    unittest.main()