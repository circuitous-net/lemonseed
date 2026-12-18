import tempfile
import unittest
from pathlib import Path
from unittest import mock

import modules


class ThemeMountTests(unittest.TestCase):
    """M13: OWUI runs the OFFICIAL image; our theme rides in as single-file
    bind mounts over the container's own (empty) /static/custom.css and
    loader.js, plus new fonts/ and images/ dirs. Nothing is copied into or
    committed onto the image."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        src = Path(self.tmp.name) / "packaged"
        (src / "fonts").mkdir(parents=True)
        (src / "images").mkdir()
        (src / "custom.css").write_text("/* themed */\n")
        (src / "loader.js").write_text("// preload\n")
        (src / "fonts" / "lmmono-regular.woff2").write_bytes(b"wof2")
        (src / "images" / "paper-tile.jpg").write_bytes(b"jpg")
        self.src = src

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_mount_args_cover_every_seeded_entry(self) -> None:
        with mock.patch.object(modules, "OWUI_THEME_SRC", self.src), \
             mock.patch.object(modules, "OWUI_THEME_DIR", Path(self.tmp.name) / "seed"):
            seed = modules._ensure_owui_theme()
            args = modules._theme_mount_args(seed)
        # css + loader are FILE mounts over the image's own paths; fonts and
        # images are NEW dirs (nothing upstream is hidden).
        self.assertEqual(len(args), 8)  # 4 entries x (--mount, spec)
        for i in range(0, len(args), 2):
            self.assertEqual(args[i], "--mount")
            spec = args[i + 1]
            self.assertIn("type=bind", spec)
            self.assertIn("readonly", spec)
            self.assertTrue(spec.startswith(f"type=bind,src={Path(self.tmp.name)}"))
        joined = " ".join(args)
        self.assertIn("dst=/app/backend/open_webui/static/custom.css", joined)
        self.assertIn("dst=/app/backend/open_webui/static/loader.js", joined)
        self.assertIn("dst=/app/backend/open_webui/static/fonts", joined)
        self.assertIn("dst=/app/backend/open_webui/static/images", joined)

    def test_seed_is_idempotent_and_updates_on_change(self) -> None:
        with mock.patch.object(modules, "OWUI_THEME_SRC", self.src), \
             mock.patch.object(modules, "OWUI_THEME_DIR", Path(self.tmp.name) / "seed"):
            modules._ensure_owui_theme()
            seeded = (Path(self.tmp.name) / "seed" / "custom.css").read_text()
            # byte-identical re-seed: no error, same content
            modules._ensure_owui_theme()
            self.assertEqual(
                (Path(self.tmp.name) / "seed" / "custom.css").read_text(), seeded)
            # packaged change flows through on the next seed
            (self.src / "custom.css").write_text("/* v2 */\n")
            modules._ensure_owui_theme()
            self.assertEqual(
                (Path(self.tmp.name) / "seed" / "custom.css").read_text(), "/* v2 */\n")

    def test_no_packaged_theme_runs_unthemed(self) -> None:
        with mock.patch.object(modules, "OWUI_THEME_SRC", Path(self.tmp.name) / "absent"):
            self.assertIsNone(modules._ensure_owui_theme())
            self.assertEqual(modules._theme_mount_args(None), [])
