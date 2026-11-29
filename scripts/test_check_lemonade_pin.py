#!/usr/bin/env python3
"""Unit tests for the lemonade-pin drift report. Network is faked."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "check_lemonade_pin", SCRIPTS / "check-lemonade-pin.py"
)
assert spec and spec.loader
clp = importlib.util.module_from_spec(spec)
sys.modules["check_lemonade_pin"] = clp
spec.loader.exec_module(clp)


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


def _fake_fetch_factory(versions: dict):
    def fake_fetch(url):
        for fragment, body in versions.items():
            if fragment in url:
                return body
        raise AssertionError(f"unexpected fetch: {url}")

    return fake_fetch


class CheckLemonadePinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = tempfile.TemporaryDirectory()
        lock_path = Path(self.dir.name) / "flake.lock"
        lock_path.write_text(json.dumps(LOCK))
        self._lock_patch = mock.patch.object(clp, "LOCK_PATH", lock_path)
        self._lock_patch.start()
        self.addCleanup(self._lock_patch.stop)

    def test_ok_when_lock_matches_head(self) -> None:
        with mock.patch.object(
            clp,
            "_fetch",
            _fake_fetch_factory({
                f"/{'a' * 40}/": '"2026.47.1"',
                "api.github.com/repos/noamsto/nix-amd-ai/commits":
                    json.dumps([{"sha": "a" * 40,
                                 "commit": {"committer": {"date": "2026-11-24"},
                                            "message": "chore: bump"}}]),
            }),
        ):
            rc = clp.main([])
        self.assertEqual(rc, 0)

    def test_drift_detected_with_versions(self) -> None:
        out = io.StringIO()
        with mock.patch.object(
            clp,
            "_fetch",
            _fake_fetch_factory({
                f"/{'a' * 40}/": '"2026.46.2"',
                "/85b" + "0" * 37 + "/": '"2026.47.1"',
                "api.github.com/repos/noamsto/nix-amd-ai/commits":
                    json.dumps([{"sha": "85b" + "0" * 37,
                                 "commit": {"committer": {"date": "2026-11-24"},
                                            "message": "chore: bump upstream package versions"}}]),
            }),
        ), redirect_stdout(out):
            rc = clp.main([])
        text = out.getvalue()
        self.assertEqual(rc, 0)  # report mode never fails the caller
        self.assertIn("2026.46.2", text)
        self.assertIn("2026.47.1", text)
        self.assertIn("DRIFT", text)

    def test_check_mode_exits_1_on_drift(self) -> None:
        with mock.patch.object(
            clp,
            "_fetch",
            _fake_fetch_factory({
                f"/{'a' * 40}/": '"2026.46.2"',
                "/85b" + "0" * 37 + "/": '"2026.47.1"',
                "api.github.com/repos/noamsto/nix-amd-ai/commits":
                    json.dumps([{"sha": "85b" + "0" * 37,
                                 "commit": {"committer": {"date": "2026-11-24"},
                                            "message": "chore: bump"}}]),
            }),
        ):
            rc = clp.main(["--check"])
        self.assertEqual(rc, 1)

    def test_unreadable_inputs_fail_loudly(self) -> None:
        """No network must read as FAIL (rc=2), never as 'no drift'."""
        err = io.StringIO()
        with mock.patch.object(clp, "_fetch", side_effect=OSError("offline")), \
             redirect_stderr(err):
            rc = clp.main(["--check"])
        self.assertEqual(rc, 2)
        self.assertIn("FAIL", err.getvalue())

    def test_missing_input_is_an_error(self) -> None:
        other = json.dumps({
            "version": 7, "root": "root",
            "nodes": {"root": {"inputs": {}}},
        })
        Path(self.dir.name, "flake.lock").write_text(other)
        with self.assertRaises(ValueError):
            clp._locked_input()


if __name__ == "__main__":
    unittest.main()
