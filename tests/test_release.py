"""Fresh installs, profiles, and upgrades. No user browser data or publisher traffic."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from nature_downloader import browser, paths
from nature_downloader.article_routes import BATCH_PUBLISHERS
from nature_downloader.multi import Sessions
from nature_downloader.permissions import CATALOG, Permissions, public_sample
from nature_downloader.resolver import browser_publisher
from nature_downloader.ustc import BROWSER_ONLY, SHARED_BROWSER, SHARED_PUBLISHERS


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def test_empty_center_has_samples_but_no_invented_access(self):
        center = Permissions(self.tmp / "state", downloads=self.tmp / "out")
        center.seed_catalog(center.downloads)
        center.seed_catalog(center.downloads)
        self.assertEqual(set(CATALOG), BATCH_PUBLISHERS)
        self.assertEqual(len(SHARED_PUBLISHERS), 14)
        for pub in BATCH_PUBLISHERS:
            entry = center.sample(pub)
            self.assertTrue(public_sample(entry["url"]))
            self.assertEqual(browser_publisher(entry["url"]), pub)
            self.assertEqual(center.known_open(pub), set())
            if pub in SHARED_PUBLISHERS:
                self.assertTrue(entry["journal"])
                self.assertEqual(center.observation(pub, "shared")["state"], "unknown")
        with center.db() as db:
            for table in ("observation", "article_access", "live"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
        self.assertTrue(all(i["sample"] for i in center.snapshot()["items"] if i["default"]))

    def test_catalog_upgrade_does_not_overwrite_users(self):
        center = Permissions(self.tmp / "center")
        row = dict(publisher="APS", profile="shared", journal="Physical Review A",
                   url="https://doi.org/10.1103/PhysRevA.91.062302",
                   checked=True, status="ready", access_kind="available", required_login=True)
        center.remember(row)
        before = center.observation("APS", "shared")
        with center.db() as db:
            db.execute("PRAGMA user_version=3")
        center.seed_catalog(self.tmp)
        self.assertEqual(center.sample("APS")["url"], row["url"])
        self.assertEqual(center.observation("APS", "shared"), before)
        self.assertEqual(center.observation("APS", "individual")["state"], "unknown")
        self.assertTrue(all(center.sample(p) for p in SHARED_PUBLISHERS))

    def test_all_platforms_resolve_to_correct_profile(self):
        self.assertEqual(len(SHARED_BROWSER), 22)
        self.assertTrue(SHARED_PUBLISHERS.isdisjoint(BROWSER_ONLY))
        base = self.tmp / "profiles"
        from cloakbrowser import license
        with patch.object(license, "resolve_license_key", return_value="test"), \
             patch("cloakbrowser.launch_persistent_context") as launch, \
             patch.object(browser, "SHARED_PROFILE_DIR", base / "ustc_profile"), \
             patch("nature_downloader.browser.getproxies", return_value={}):
            for pub in sorted(SHARED_BROWSER):
                with browser._cloak_browser_session(pub, shared=True):
                    self.assertEqual(launch.call_args.args[0], base / "ustc_profile")
            self.assertEqual(launch.call_count, len(SHARED_BROWSER))
        with ExitStack() as stack:
            self.assertFalse(Sessions(stack, True).shared)
            self.assertEqual(Sessions(stack, False).shared, SHARED_BROWSER)

    def test_program_move_retains_user_state_and_second_user_is_isolated(self):
        # Run with a separate cwd to catch implicit paths and missing packaged files.
        def run(release, user):
            app = self.tmp / release
            shutil.copytree(paths.ROOT / "nature_downloader", app / "nature_downloader",
                            ignore=shutil.ignore_patterns("__pycache__"))
            shutil.copyfile(paths.ROOT / "download_paper.py", app / "download_paper.py")
            env = dict(os.environ, PAPER_LIBRARIAN_HOME=str(user), PYTHONDONTWRITEBYTECODE="1")
            script = """
import json
from nature_downloader import paths, ustc_consent
from nature_downloader.permissions import Permissions
c = Permissions()
c.seed_catalog(c.downloads)
print(json.dumps([str(paths.SHARED_PROFILE), str(c.path), str(c.downloads),
                  ustc_consent.SETTING.exists(), ustc_consent.TERMS_SETTING.exists()]))
"""
            info = json.loads(subprocess.check_output([sys.executable, "-X", "utf8", "-c", script],
                                                       env=env, cwd=app, timeout=20))
            text = self.tmp / "input.txt"
            text.write_text("10.1103/PhysRevA.91.062302\n10.1098/rspa.2009.0202\n", encoding="utf8")
            result = json.loads(subprocess.check_output(
                [sys.executable, "-X", "utf8", str(app / "download_paper.py"), "--multi", "--plan-only",
                 "--input-file", str(text)], cwd=self.tmp, env=env, timeout=20))
            self.assertEqual(result["executable"], 2)
            self.assertTrue(Path(result["path"]).is_relative_to(user / "downloads" / "tasks"))
            self.assertEqual({p.name for p in app.iterdir()}, {"nature_downloader", "download_paper.py"})
            return info
        user = self.tmp / "用户 1"
        first = run("版本 A", user)
        self.assertEqual(Path(first[0]), user / "profiles" / "ustc_profile")
        self.assertFalse(first[3] or first[4])
        (Path(first[1]).parent / "ustc-library-consent.enabled").touch()
        second = run("版本 B", user)
        self.assertEqual(first[:3], second[:3])
        self.assertEqual(second[3:], [True, False])
        other = run("另一台设备", self.tmp / "用户 2")
        self.assertTrue(set(first[:3]).isdisjoint(other[:3]))
        self.assertFalse(other[3] or other[4])

    def test_invalid_override_does_not_write_inside_application(self):
        for value in ("relative", str(paths.ROOT / "profiles")):
            with patch.dict(os.environ, PAPER_LIBRARIAN_HOME=value):
                with self.assertRaises(ValueError):
                    paths.user_home()
