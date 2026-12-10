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

    def system_info(self):
        return {}

    def model_files(self, model_id):
        self.model_id_used = model_id
        return self._files


def _dir_map() -> dict[str, str]:
    # dir_key → canonical lemond name, as the listing-based translation yields.
    return {model_store.catalog.dir_key("models--org--some"): "Some-Model"}


class ModelSizeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(model_store, "_lemond_dir_map", return_value=_dir_map())
        patch.start()
        self.addCleanup(patch.stop)

    def test_multi_shard_files_are_summed(self) -> None:
        """47.x: one entry per GGUF shard — the size is the SUM of all shards."""
        client = _FakeClient([
            {"name": "model-00001-of-00002.gguf", "size_bytes": 5 * 1024**3},
            {"name": "model-00002-of-00002.gguf", "size_bytes": 3 * 1024**3},
        ])
        size = model_store._model_size(
            "models--org--some", Path(self.tmp.name) / "not-used", client, _dir_map()
        )
        self.assertEqual(size, 8 * 1024**3)
        # The API call was keyed by the canonical model name, not the dir.
        self.assertEqual(client.model_id_used, "Some-Model")

    def test_unreadable_files_falls_back_to_dir_walk(self) -> None:
        """A lemond outage or unknown name must not report a zero-byte model."""
        client = _FakeClient(None)
        # The dir is empty → 0 is the honest walk result; what matters is that
        # the lemond path (which returned None) did not short-circuit to a
        # wrong sum. Assert the fallback ran by using a file we place there.
        (Path(self.tmp.name) / "weights.gguf").write_bytes(b"x" * 1024)
        size = model_store._model_size(
            "models--org--some", Path(self.tmp.name), client, _dir_map()
        )
        self.assertEqual(size, 1024)

    def test_non_positive_and_non_int_sizes_ignored(self) -> None:
        client = _FakeClient([
            {"size_bytes": 100},
            {"size_bytes": -5},
            {"size_bytes": "garbage"},
            {},
        ])
        size = model_store._model_size(
            "models--org--some", Path(self.tmp.name) / "not-used", client, _dir_map()
        )
        self.assertEqual(size, 100)


if __name__ == "__main__":
    unittest.main()
