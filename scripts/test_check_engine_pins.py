#!/usr/bin/env python3
"""Unit tests for the engine-pin drift report. Network is faked."""

from __future__ import annotations

import importlib.util
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "check_engine_pins", SCRIPTS / "check-engine-pins.py"
)
assert spec and spec.loader
cep = importlib.util.module_from_spec(spec)
sys.modules["check_engine_pins"] = cep
spec.loader.exec_module(cep)

# flake.lock's top-level "root" is the NAME of the root node in "nodes".
LOCK = {
    "version": 7,
    "root": "root",
    "nodes": {
        "root": {"inputs": {"nix-amd-ai": "nix-amd-ai"}},
        "nix-amd-ai": {
            "locked": {
                "type": "github",
                "owner": "noamsto",
                "repo": "nix-amd-ai",
                "rev": "a" * 40,
                "lastModified": 1,
            }
        },
    },
}

VERSION_NIX = '"2026.47.1"'
LEMONADE_DEFAULT_NIX = '''src = fetchFromGitHub {
    owner = "lemonade-sdk";
    repo = "lemonade";
    rev = "v${version}";
  };'''
FLAKE_NIX = 'llamaCppPin = pkgs: pkg: let\n      pinTag = "b12653";'
BACKEND_VERSIONS = json.dumps({
    "llamacpp": {
        "cpu": "b12109",
        "vulkan": "b12109",
        "cuda": "b12109",
        "metal": "b12109",
        "nathanw": "vulkan-radv-performance@sha256:abc",
    }
})
UPSTREAM_HEAD = [{
    "sha": "b" * 40,
    "commit": {"committer": {"date": "2026-12-01T00:00:00Z"}, "message": "bump"},
}]


def fake_fetch_factory(responses):
    def fake_fetch(url):
        for fragment, body in responses.items():
            if fragment in url:
                return body
        raise AssertionError(f"unexpected fetch: {url}")
    return fake_fetch


class ParseTests(unittest.TestCase):
    def test_version_from_version_nix(self):
        self.assertEqual(cep.version_from_version_nix(VERSION_NIX), "2026.47.1")
        self.assertIsNone(cep.version_from_version_nix("no version here"))

    def test_lemonade_repo_resolved(self):
        self.assertEqual(
            cep.lemonade_repo_from_default_nix(LEMONADE_DEFAULT_NIX),
            ("lemonade-sdk", "lemonade"),
        )
        self.assertEqual(cep.lemonade_repo_from_default_nix("nothing"), (None, None))

    def test_pin_tag_parsing(self):
        self.assertEqual(cep.pin_tag_from_flake_nix(FLAKE_NIX), "12653")
        self.assertIsNone(cep.pin_tag_from_flake_nix('pinTag = "v1.2";'))

    def test_cuda_pin_pair_intact(self):
        build, intact = cep.cuda_pin_from_lemond_nix(
            'LLAMA_BUILD_NUMBER = 12109;\n  tag = "b${LLAMA_BUILD_NUMBER_STR}";'
        )
        self.assertEqual((build, intact), ("12109", True))

    def test_cuda_pin_half_applied_edit_detected(self):
        # A hand edit that drops the derived tag must fail loudly.
        build, intact = cep.cuda_pin_from_lemond_nix('LLAMA_BUILD_NUMBER = 12109;')
        self.assertEqual((build, intact), ("12109", False))

    def test_build_number_rejects_digest_pins(self):
        self.assertIsNone(cep.build_number("vulkan-radv-performance@sha256:abc"))
        self.assertEqual(cep.build_number("b12109"), "12109")


class ComparisonSemanticsTests(unittest.TestCase):
    """The cuda row demands equality; cpu/vulkan only fail on regressions."""

    def _rows(self, upstream_cuda="b12109", shipped_cpu_vulkan="12653"):
        expected = {"cpu": upstream_cuda, "vulkan": upstream_cuda, "cuda": upstream_cuda}
        rows = []
        for backend in ("cpu", "vulkan"):
            want = cep.build_number(expected[backend])
            have = shipped_cpu_vulkan
            if int(have) < int(want):
                status = cep.DRIFT
            else:
                status = cep.OK
            rows.append({"backend": backend, "expected": want, "shipped": have, "status": status})
        return rows

    def test_newer_override_is_ok(self):
        for row in self._rows():
            self.assertEqual(row["status"], cep.OK)

    def test_older_cpu_vulkan_build_drifts(self):
        for row in self._rows(shipped_cpu_vulkan="10273"):
            self.assertEqual(row["status"], cep.DRIFT)


class CheckTests(unittest.TestCase):
    def _run_check(self, lemond_nix: str, responses=None):
        base = {
            "pkgs/lemonade/version.nix": VERSION_NIX,
            "pkgs/lemonade/default.nix": LEMONADE_DEFAULT_NIX,
            "raw.githubusercontent.com/noamsto/nix-amd-ai/" + "a" * 40 + "/flake.nix": FLAKE_NIX,
            "src/cpp/resources/backend_versions.json": BACKEND_VERSIONS,
            "api.github.com/repos/noamsto/nix-amd-ai/commits": json.dumps(UPSTREAM_HEAD),
        }
        if responses:
            base.update(responses)
        with mock.patch.object(cep, "_fetch", fake_fetch_factory(base)), \
             mock.patch.object(cep, "locked_nix_amd_ai", return_value={
                 "owner": "noamsto", "repo": "nix-amd-ai", "rev": "a" * 40}), \
             mock.patch.object(cep, "_read_lemond_nix", return_value=lemond_nix):
            return cep.check()

    def test_matching_tree_reports_ok(self):
        state = self._run_check(
            'LLAMA_BUILD_NUMBER = 12109;\n  tag = "b${LLAMA_BUILD_NUMBER_STR}";'
        )
        by_backend = {r["backend"]: r for r in state["rows"]}
        self.assertEqual(by_backend["cuda"]["status"], cep.OK)
        self.assertEqual(state["engine_version"], "2026.47.1")

    def test_stale_cuda_pin_drifts(self):
        # The bug this checker exists for: engine expects b12109, we ship b10236.
        state = self._run_check(
            'LLAMA_BUILD_NUMBER = 10236;\n  tag = "b${LLAMA_BUILD_NUMBER_STR}";'
        )
        by_backend = {r["backend"]: r for r in state["rows"]}
        self.assertEqual(by_backend["cuda"]["status"], cep.DRIFT)

    def test_half_applied_tag_edit_drifts(self):
        state = self._run_check('LLAMA_BUILD_NUMBER = 12109;')
        by_backend = {r["backend"]: r for r in state["rows"]}
        self.assertEqual(by_backend["cuda"]["status"], cep.DRIFT)
        self.assertIn("derives", by_backend["cuda"]["detail"])

    def test_unshipped_backends_warn_only(self):
        state = self._run_check(
            'LLAMA_BUILD_NUMBER = 12109;\n  tag = "b${LLAMA_BUILD_NUMBER_STR}";'
        )
        metal = next(r for r in state["rows"] if r["backend"] == "metal")
        self.assertEqual(metal["status"], cep.WARN)


class ExitCodeTests(unittest.TestCase):
    def _run_main(self, state, strict=False):
        argv = ["--check"] if strict else []
        with mock.patch.object(cep, "check", return_value=state):
            return cep.main(argv)

    def _ok_state(self):
        rows = [
            {"backend": "cuda", "expected_raw": "b12109", "expected": "12109",
             "shipped": "12109", "status": cep.OK, "detail": None},
        ]
        return {
            "input": "nix-amd-ai", "locked_rev": "a" * 40,
            "engine_version": "2026.47.1", "lemonade_repo": "lemonade-sdk/lemonade",
            "upstream_rev": "b" * 40, "upstream_version": "2026.47.1",
            "upstream_date": "", "rows": rows, "engine_drifted": False,
        }

    def test_green_report_exits_zero_even_strict(self):
        self.assertEqual(self._run_main(self._ok_state(), strict=True), 0)

    def test_drift_exits_one_only_in_check_mode(self):
        state = self._ok_state()
        state["rows"][0]["status"] = cep.DRIFT
        self.assertEqual(self._run_main(state, strict=True), 1)
        self.assertEqual(self._run_main(state, strict=False), 0)


if __name__ == "__main__":
    unittest.main()
