"""Unit tests for the lemond admin-key selection used by /v1/load.

lemond rejects POSTs that change backend arguments (the M10 context tiers'
-ctk/-ctv) unless the caller authenticates with the ADMIN key. The CP must
therefore prefer LEMONADE_ADMIN_API_KEY from lemond.env and fall back to the
plain key on older images.
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

import hardware


class LemonadeAdminKeyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp: str = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)
        self._saved_env_file = hardware.LEMOND_ENV_FILE
        self.addCleanup(lambda: setattr(hardware, "LEMOND_ENV_FILE", self._saved_env_file))
        hardware.LEMOND_ENV_FILE = Path(self._tmp) / "lemond.env"

    def _env_file(self, content: str) -> None:
        with open(hardware.LEMOND_ENV_FILE, "w", encoding="utf-8") as fh:
            fh.write(content)

    def test_prefers_admin_key_when_provisioned(self):
        self._env_file("LEMONADE_API_KEY=plain-key\nLEMONADE_ADMIN_API_KEY=admin-key\n")
        self.assertEqual(hardware.lemonade_admin_api_key(), "admin-key")
        self.assertEqual(hardware.lemonade_api_key(), "plain-key")

    def test_falls_back_to_plain_key_without_admin(self):
        self._env_file("LEMONADE_API_KEY=plain-key\n")
        self.assertEqual(hardware.lemonade_admin_api_key(), "plain-key")

    def test_missing_env_file_yields_empty_key(self):
        hardware.LEMOND_ENV_FILE = Path("/nonexistent/lemond.env")
        self.assertEqual(hardware.lemonade_admin_api_key(), "")


if __name__ == "__main__":
    unittest.main()
