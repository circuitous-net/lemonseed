#!/usr/bin/env python3
"""Unit tests for the installer's console-credential seeding (M9 round-8).

The vendored ``installer/sha512crypt.py`` is pinned against BOTH the ground
truth (openssl) and the control-plane implementation it must stay byte-
compatible with: the CP adopts the hash the installer writes onto the ESP,
so any drift between the two ports would silently lock every plain-path box.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT.parent / "scripts"))  # lemonseed_artifacts/verify
sys.path.insert(0, str(ROOT.parent / "control-plane"))

import sha512crypt  # noqa: E402


def _openssl_sha512_crypt(password: str, salt: str) -> str:
    """Reference vectors from the host's openssl (the ground truth for $6$)."""
    out = subprocess.run(
        ["openssl", "passwd", "-6", "-salt", salt, "-stdin"],
        check=False,
        input=password + "\n",
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


class Sha512cryptVendoredTests(unittest.TestCase):
    """The installer's copy against openssl and the control-plane port."""

    VECTORS = [
        ("hello-world-foo", "abcd1234"),
        ("X", "zzzz9999zzzz"),
        ("a" * 100, "abcdefgh"),
    ]

    def test_matches_openssl_known_answers(self) -> None:
        for password, salt in self.VECTORS:
            with self.subTest(password=password):
                self.assertEqual(
                    sha512crypt.sha512_crypt(password, salt),
                    _openssl_sha512_crypt(password, salt),
                )

    def test_matches_the_control_plane_port_byte_for_byte(self) -> None:
        import hardware_password as hwp

        for password, salt in self.VECTORS:
            with self.subTest(password=password):
                self.assertEqual(
                    sha512crypt.sha512_crypt(password, salt),
                    hwp.sha512_crypt(password, salt),
                )

    def test_new_salt_always_from_the_crypt_alphabet(self) -> None:
        allowed = set("./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
                      "abcdefghijklmnopqrstuvwxyz")
        for _ in range(20):
            self.assertTrue(set(sha512crypt.new_salt()) <= allowed)
            self.assertEqual(len(sha512crypt.new_salt()), 16)


def _seed_esp_with(root_hash: str, esp: Path, files: dict) -> None:
    """Run install.seed_esp fully stubbed; returns nothing, asserts via caller."""
    import install

    cfg = Path(tempfile.mkdtemp()) / "grub.cfg"
    cfg.write_text("cfg")

    def run_side_effect(argv, **kwargs):
        if "grub-install" in argv:
            (esp / "EFI" / "lemonseed").mkdir(parents=True, exist_ok=True)
            (esp / "EFI" / "lemonseed" / "grubx64.efi").write_text("e")
        return mock.Mock(stdout="")

    with mock.patch.object(install, "wait_part", return_value="/dev/node"), \
         mock.patch.object(install, "_run") as m_run, \
         mock.patch.object(install, "ESP_MOUNT", esp), \
         mock.patch.object(install, "GRUB_CFG", cfg), \
         mock.patch.object(install, "partition_number", return_value=1), \
         mock.patch.object(install, "write_channel_stub"), \
         mock.patch.object(install, "write_hardware_params"):
        m_run.side_effect = run_side_effect
        install.seed_esp(
            "/dev/node", files,
            progress=lambda **kw: None,
            hardware_pbkdf2="grub.pbkdf2.sha512.1.a.b",
            root_hash=root_hash,
        )


class SeedEspRootHashTests(unittest.TestCase):
    """seed_esp writes the hash file only when a plain-path hash is given."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.esp = Path(self._tmp.name)
        self.files = {
            "vmlinuz": self.esp / "vmlinuz",
            "initrd.img": self.esp / "initrd.img",
        }
        for p in self.files.values():
            p.write_text("x")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_seed_writes_root_hash_for_plain_path(self) -> None:
        _seed_esp_with("$6$salt$hashvalue", self.esp, self.files)
        written = self.esp / "grub" / "root-password-hash"
        self.assertTrue(written.is_file())
        self.assertEqual(written.read_text().strip(), "$6$salt$hashvalue")

    def test_seed_omits_root_hash_for_encrypted_path(self) -> None:
        _seed_esp_with("", self.esp, self.files)
        self.assertFalse((self.esp / "grub" / "root-password-hash").exists())


if __name__ == "__main__":
    unittest.main()
