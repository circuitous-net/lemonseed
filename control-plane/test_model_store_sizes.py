#!/usr/bin/env python3
"""Unit tests for model size accounting over lemond's /files listing.

Lemonade 2026.47 changed `GET /v1/models/{id}/files` to return one entry per
GGUF shard instead of a single aggregated one (LEMONADE-26 §4b item 2). The
disk-space guard's directory matching depends on the size, so pin that the
consumer sums every shard rather than taking entries[0].
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

CP = Path(__file__).resolve().parent
sys.path.insert(0, str(CP))

import model_store  # noqa: E402


class _FakeClient:
    def __init__(self, files):
        self._files = files
        self.model_id_used = None

    def model_files(self, model_id):
        self.model_id_used = model_id
        return self._files


class ModelSizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_multi_shard_files_are_summed(self) -> None:
        """47.x: one entry per GGUF shard — the size is the SUM of all shards."""
        client = _FakeClient([
            {"name": "model-00001-of-00002.gguf", "size_bytes": 5 * 1024**3},
            {"name": "model-00002-of-00002.gguf", "size_bytes": 3 * 1024**3},
        ])
        with mock.patch.object(model_store, "_catalog_id_for_dir", return_value="some-catalog-id"):
            size = model_store._model_size(
                "on-disk-dir", Path(self.tmp.name) / "not-used", client
            )
        self.assertEqual(size, 8 * 1024**3)

    def test_unreadable_files_falls_back_to_dir_walk(self) -> None:
        """A lemond outage or unknown id must not report a zero-byte model."""
        client = _FakeClient(None)
        with mock.patch.object(model_store, "_catalog_id_for_dir", return_value="some-catalog-id"):
            size = model_store._model_size(
                "on-disk-dir", Path(self.tmp.name), client
            )
        # The dir is empty → 0 is the honest walk result; what matters is that
        # the lemond path (which returned None) did not short-circuit to a
        # wrong sum. Assert the fallback ran by using a file we place there.
        (Path(self.tmp.name) / "weights.gguf").write_bytes(b"x" * 1024)
        with mock.patch.object(model_store, "_catalog_id_for_dir", return_value="some-catalog-id"):
            size = model_store._model_size(
                "on-disk-dir", Path(self.tmp.name), client
            )
        self.assertEqual(size, 1024)

    def test_non_positive_and_non_int_sizes_ignored(self) -> None:
        client = _FakeClient([
            {"size_bytes": 100},
            {"size_bytes": -5},
            {"size_bytes": "garbage"},
            {},
        ])
        with mock.patch.object(model_store, "_catalog_id_for_dir", return_value="some-catalog-id"):
            size = model_store._model_size(
                "on-disk-dir", Path(self.tmp.name) / "not-used", client
            )
        self.assertEqual(size, 100)


if __name__ == "__main__":
    unittest.main()
