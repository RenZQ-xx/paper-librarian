"""Installer checks with no network and no user credentials."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import argparse

from scripts import setup


class SetupTests(unittest.TestCase):
    def test_developer_link_must_resolve_to_current_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            target = home / "skills" / setup.NAME
            self.assertEqual(setup.skill_location(home), target)
            with patch.object(Path, "resolve", side_effect=[home, setup.ROOT]):
                self.assertEqual(setup.skill_location(home), setup.ROOT)
            with patch.object(Path, "resolve", side_effect=[home, home / "other"]):
                with self.assertRaises(ValueError):
                    setup.skill_location(home)

    def test_reinstall_keeps_changes_and_only_copies_the_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "独立 安装" / setup.NAME
            setup.register(target)
            files = {p.relative_to(target) for p in target.rglob("*") if p.is_file()}
            self.assertEqual(files, set(setup.distribution_files()))
            self.assertTrue(all(not {".git", ".venv", "downloads", "profiles", "tests"} & set(p.parts)
                                for p in files))
            self.assertTrue(all(p.suffix not in {".sqlite", ".pdf", ".log", ".env"} for p in files))
            self.assertTrue((target / "SKILL.md").exists())
            self.assertTrue((target / "nature_downloader/catalog.json").exists())
            setup.register(target)
            (target / "SKILL.md").write_text("local changes", encoding="utf8")
            with self.assertRaises(ValueError):
                setup.register(target)
            self.assertEqual((target / "SKILL.md").read_text(encoding="utf8"), "local changes")

    def test_without_license_stops_before_browser_or_prompt(self):
        with tempfile.TemporaryDirectory() as tmp, patch("cloakbrowser.license.resolve_license_key", return_value=None), \
             patch("nature_downloader.paths.DOWNLOADS", Path(tmp)), \
             patch("nature_downloader.paths.PROFILES", Path(tmp)), \
             patch("nature_downloader.paths.PERMISSIONS", Path(tmp)), \
             patch.object(setup, "packages_ok", return_value=True), \
             patch.object(setup, "run") as run, patch.object(setup, "smoke") as smoke, \
             patch("playwright.sync_api.sync_playwright") as pw, redirect_stdout(StringIO()):
            pw.return_value.__enter__.return_value.chromium.executable_path = __file__
            args = argparse.Namespace(action="install", smoke=True, interactive=False)
            self.assertEqual(setup.check_runtime(args), 2)
            run.assert_not_called()
            smoke.assert_not_called()

    def test_offline_check_does_not_launch_or_print_a_key(self):
        secret = "UNIT_TEST_SENTINEL"
        with tempfile.TemporaryDirectory() as tmp, patch("cloakbrowser.license.resolve_license_key", return_value=secret), \
             patch("nature_downloader.paths.DOWNLOADS", Path(tmp)), \
             patch("nature_downloader.paths.PROFILES", Path(tmp)), \
             patch("nature_downloader.paths.PERMISSIONS", Path(tmp)), \
             patch.object(setup, "packages_ok", return_value=True), \
             patch.object(setup, "run") as run, patch.object(setup, "smoke") as smoke, \
             patch("cloakbrowser.binary_info", return_value={"installed": True}), \
             patch("playwright.sync_api.sync_playwright") as pw, redirect_stdout(StringIO()) as log:
            pw.return_value.__enter__.return_value.chromium.executable_path = __file__
            args = argparse.Namespace(action="doctor", smoke=False, interactive=False)
            self.assertEqual(setup.check_runtime(args), 0)
            self.assertNotIn(secret, log.getvalue())
            run.assert_not_called()
            smoke.assert_not_called()
