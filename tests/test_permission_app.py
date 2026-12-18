"""Desktop integration tests. No publisher traffic or production observations."""
import csv
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from nature_downloader.permission_app import Window
from nature_downloader.permissions import Permissions
from nature_downloader.ustc import SHARED_PUBLISHERS


class LaunchTests(unittest.TestCase):
    def test_main_starts_with_empty_catalog_and_closes_cleanly(self):
        # Use a separate app instance and a private IPC name, even with the real GUI open.
        script = """
import os, sys
os.environ["PAPER_LIBRARIAN_HOME"] = sys.argv[1]
from nature_downloader import permission_app as ui
original_show = ui.Window.show
def show(window):
    original_show(window)
    print(len(window.items), sum(r.login.isEnabled() and r.check.isEnabled() for r in window.records.values()), flush=True)
    ui.QTimer.singleShot(30, window.close)
ui.Window.show = show
sys.exit(ui.main())
"""
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run([sys.executable, "-X", "utf8", "-c", script, tmp],
                                    capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), b"14 14")
            self.assertFalse((Path(tmp) / "data/permissions/desktop.lock").exists())


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.center = Permissions(Path(tmp.name))
        self.row = dict(publisher="Nature", profile="shared", journal="Nature Physics",
                        url="https://www.nature.com/articles/test", status="ready", checked=True,
                        access_kind="available", login_confirmed=True)
        self.center.remember(self.row)
        self.center.remember(dict(self.row, publisher="APS", profile="individual"))
        self.center.remember(dict(self.row, publisher="Science", login_confirmed=False))
        self.center.remember(dict(self.row, publisher="IOPscience", code="browser_verification_required"))
        self.spawn = patch("nature_downloader.permission_launcher.subprocess.Popen").start()
        self.addCleanup(patch.stopall)
        self.spawn.return_value.poll.return_value = None
        self.w = Window(self.center)
        self.w.resize(1150, 820)
        self.addCleanup(self.w.deleteLater)
        self.addCleanup(self.w.close)
        self.w.show()
        self.app.processEvents()

    def test_rate_limit_has_own_label_and_live_recheck_clears_it(self):
        for code, expected in (("rate_limited","平台限流"), ("access_denied","访问受限")):
            self.center.remember(dict(self.row, status="error", code=code, login_confirmed=False))
            self.w.refresh()
            self.assertIn(expected, self.w.records["Nature"].badge.text())
            self.assertEqual(self.w.items["Nature"]["dimensions"]["verification"]["value"], expected)
        self.center.remember(self.row)
        self.w.refresh()
        self.assertIn("近期确认", self.w.records["Nature"].badge.text())

    def test_import_defaults_to_public_title_lookup_and_respects_opt_out(self):
        from nature_downloader.permission_launcher import start_job
        from nature_downloader.task_board import ImportDialog
        dialog = ImportDialog(self.w)
        self.assertTrue(dialog.lookup_titles.isChecked())
        for flag in ("--lookup-titles", "--no-lookup-titles"):
            start_job(self.center.home, self.center.home/"refs.txt", lookup_titles=dialog.lookup_titles.isChecked())
            self.assertIn(flag, self.spawn.call_args.args[0])
            dialog.lookup_titles.toggle()

    def test_job_board_filters_launch_and_follow_live_task(self):
        from nature_downloader.jobs import prepare, snapshot
        root = self.center.home/"demo"
        source = self.center.home/"demo.txt"
        source.write_text("10.1038/nature01939\narXiv:2503.14712v3\n未识别的引文", "utf8")
        data = prepare(source, root, self.center)
        self.w.switch.click()
        board = self.w.jobs
        self.assertEqual(board.articles.rowCount(),3)
        self.assertEqual(board.platforms.rowCount(),3)
        board.select_platform(board.names.index("Nature"),0)
        self.assertEqual(len(board.filtered),1)
        board.clear_platform()
        board.filter.setCurrentIndex(board.filter.findData("held"))
        self.assertEqual(board.filtered[0]["index"],3)
        board.filter.setCurrentIndex(0)
        board.search.setText("nature01939")
        self.assertEqual(len(board.filtered),1)
        board.search.clear()
        board.run.click()
        args = self.spawn.call_args.args[0]
        for arg in ("--multi","--resume","--wait-for-auth",str(root/"task-plan.json")):
            self.assertIn(arg,args)
        self.w.switch.click()
        with self.center.task():
            row = data["results"][0]
            snapshot(root,data,phase="downloading",status="running",current=1)
            self.center.publish(dict(task_dir=str(root),results=[row],phase="downloading",
                                     preflight_only=False,status="running"),row,None,"")
            self.w.refresh()
            self.assertTrue(self.w.show_tasks)
            self.assertIn("Nature", board.now.text())
            self.assertEqual(board.articles.item(0,4).text(),"下载中")
            board.stop.click()
            self.assertTrue((root/"cancel.request").is_file())
            self.w.switch.click()
            self.w.refresh()
            self.assertFalse(self.w.show_tasks)

    def test_single_platform_adaptive_control_and_explicit_caps(self):
        from nature_downloader.jobs import prepare
        root = self.center.home / "adaptive"
        source = self.center.home / "input.txt"
        source.write_text("\n".join(f"10.1103/PhysRevA.77.{i:06d}" for i in range(100001, 100006)), "utf8")
        prepare(source, root, self.center)
        self.w.switch.click()
        board = self.w.jobs
        self.assertTrue(board.tail.isVisible())
        self.assertTrue(board.aps_pages.isVisible())
        self.assertTrue(board.ieee_pages.isHidden())
        self.assertEqual(board.aps_pages.currentData(), 14)
        board.aps_pages.setCurrentIndex(board.aps_pages.findData(5))
        board.run.click()
        args = self.spawn.call_args.args[0]
        self.assertEqual(args[args.index("--aps-pages")+1], "5")
        self.assertNotIn("--ieee-tail-pages", args)

    def test_download_capacity_and_queue_in_task_board(self):
        from nature_downloader.jobs import prepare, snapshot
        from nature_downloader.concurrency import DownloadMeter
        root = self.center.home / "load"
        source = self.center.home / "load.txt"
        source.write_text("10.1038/nature01939\n10.17487/rfc9340", "utf8")
        data = prepare(source, root, self.center)
        board = self.w.jobs
        now = 0
        meter = DownloadMeter(4, clock=lambda: now)
        meter.article("Nature", 1, None)
        meter.queued("RFC Editor")
        now = 2
        report = {}
        meter.publish(report)
        board.data = snapshot(root, data, phase="downloading", status="running",
                              downloads={"Nature": 1}, limit=4, peak=1, concurrency=report["concurrency"])
        board.render(True)
        self.assertIn("空闲 3 / 4", board.resources.text())
        self.assertIn("25.0%", board.resources.text())
        self.assertEqual(board.platforms.item(board.names.index("RFC Editor"), 1).text(), "等待席位")
        self.assertIn("1 路", board.platforms.item(board.names.index("Nature"), 1).text())
        self.assertFalse(board.load.grab().isNull())
        meter.publish(report, final=True)
        board.data.update(status="cancelled", phase="stopped", concurrency=report["concurrency"])
        board.render(False)
        self.assertIn("单路 2.0 秒", board.resources.text())
        self.assertFalse(board.load.grab().isNull())
        board.data.pop("concurrency")
        board.render(False)
        self.assertTrue(board.load.isHidden())

    def test_carsi_preference_is_separate_from_attribute_release(self):
        from nature_downloader import ustc_consent
        with patch.multiple(ustc_consent, TERMS_SETTING=self.center.home/"terms",
                            SETTING=self.center.home/"attrs"):
            self.w.terms.setChecked(False)
            self.w.terms.click()
            self.assertTrue(ustc_consent.TERMS_SETTING.is_file())
            self.assertFalse(ustc_consent.SETTING.exists())
            self.w.terms.click()
            self.assertFalse(ustc_consent.TERMS_SETTING.exists())

    def test_parallel_login_defaults_to_fourteen_and_respects_worker_limit(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QComboBox
        states = []
        def choose():
            dialog = self.app.activeModalWidget()
            try:
                workers, sso = sorted(dialog.findChildren(QComboBox), key=lambda c: c.count())
                states.append((sso.currentData(), sso.isEnabled()))
                sso.setCurrentIndex(sso.findData(2))
                workers.setCurrentIndex(workers.findData(1))
                states.append((sso.currentData(), sso.isEnabled()))
                workers.setCurrentIndex(workers.findData(4))
                sso.setCurrentIndex(sso.findData(2))
                states.append((sso.currentData(), sso.isEnabled()))
            finally:
                dialog.accept()
        QTimer.singleShot(30, choose)
        self.w.choose("reauth")
        self.assertEqual(states, [(14, True), (1, False), (2, True)])
        argv = self.spawn.call_args.args[0]
        self.assertEqual(argv[argv.index("--sso-workers")+1], "2")
        self.assertEqual(argv[argv.index("--auth-workers")+1], "4")

    def test_all_platforms_stay_visible_on_resize_and_expiry(self):
        self.assertEqual(len(self.w.items), 14)
        self.assertEqual(set(self.w.items), SHARED_PUBLISHERS)
        self.assertEqual(self.w.items["APS"]["state"], "unknown")
        self.assertEqual(self.w.items["Science"]["state"], "available")
        self.assertEqual(self.w.items["IOPscience"]["state"], "verify")
        for width, columns in ((1150, 2), (920, 1), (1150, 2)):
            self.w.resize(width, 820)
            self.app.processEvents()
            self.assertEqual(self.w.grid.count(), 14)
            self.assertEqual(self.w.columns, columns)
            self.assertTrue(all(card.isVisible() for card in self.w.records.values()))
        with patch("nature_downloader.permissions.time", return_value=10**10):
            self.w.refresh()
        self.assertTrue(all(card.isVisible() for card in self.w.records.values()))
        self.assertEqual(self.w.items["Nature"]["state"], "stale")
        self.assertIn("机构认证", self.w.records["Nature"].note.text())
        self.spawn.assert_not_called()

    def test_controls_and_download_phase(self):
        report = dict(status="running", phase="preflight", preflight_only=True, results=[self.row])
        with self.center.task():
            self.center.publish(report, self.row, "login", "one")
            self.w.refresh()
            self.assertIn("请在浏览器", self.w.stage.text())
            self.assertFalse(self.w.records["Nature"].login.isEnabled())
            self.assertTrue(self.w.resume.isVisible())
            self.w.resume.click()
            self.assertFalse(self.w.skip.isEnabled())
            self.assertEqual(self.center.consume(), "resume")
            self.center.publish(report, self.row, "verification", "two")
            self.w.refresh()
            self.w.skip.click()
            self.assertEqual(self.center.consume(), "skip")
            report.update(phase="downloading", preflight_only=False, unattended_download=True)
            self.center.publish(report, self.row, None, "")
            self.w.refresh()
            self.assertIn("无人值守", self.w.stage.text())
            self.assertFalse(self.w.skip.isVisible())
        self.w.refresh()
        self.assertTrue(self.w.auth.isVisible())
        self.spawn.assert_not_called()

    def test_auth_button_and_recheck_only_start_preflight(self):
        QTest.mouseClick(self.w.records["Nature"].login, Qt.LeftButton)
        self.spawn.assert_called_once()
        self.spawn.return_value.poll.return_value = 0
        self.w.refresh()
        self.spawn.reset_mock()
        self.spawn.return_value.poll.return_value = None
        self.w.launch(["Nature", "IOPscience"], "smart")
        self.spawn.assert_called_once()
        args = self.spawn.call_args.args[0]
        for flag in ("--preflight-only", "--wait-for-auth", "--no-open-auth-list"):
            self.assertIn(flag, args)
        self.assertNotIn("--refresh-auth", args)
        self.assertNotIn("--reauthenticate", args)
        self.assertEqual(args[args.index("--auth-workers") + 1], "14")
        with Path(args[args.index("--input-file") + 1]).open(encoding="utf8") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 2)
        self.w.launch(["Nature"], "check")
        self.spawn.assert_called_once()
        self.spawn.return_value.poll.return_value = 0
        self.w.refresh()
        self.w.launch(["Nature", "Science"], "check")
        args = self.spawn.call_args.args[0]
        self.assertNotIn("--wait-for-auth", args)
        self.assertIn("--refresh-auth", args)
        self.assertIn("--preflight-only", args)
        with Path(args[args.index("--input-file") + 1]).open(encoding="utf8") as f:
            self.assertEqual(len(list(csv.DictReader(f))), 2)
        self.w.refresh()
        self.w.launch(["Nature"], "reauth")
        args = self.spawn.call_args.args[0]
        self.assertIn("--reauthenticate", args)
        self.assertIn("--wait-for-auth", args)
        self.assertIn("--preflight-only", args)
        self.assertNotIn("--refresh-auth", args)

    def test_parallel_queue_focus_command_only_targets_pending_pages(self):
        more = dict(self.row, publisher="Science", status="pending")
        report = dict(status="running", phase="preflight", preflight_only=True,
                      results=[self.row, more], inflight={"Nature": "verification", "Science": "login"},
                      waiting=["Nature", "Science"])
        with self.center.task():
            self.center.publish(report, self.row, "verification", "selected")
            self.w.refresh()
            self.assertTrue(self.w.queue_bar.isVisible())
            self.assertTrue(self.w.records["Nature"].property("current"))
            self.assertFalse(self.w.resume.isVisible())
            self.assertIn("需人机验证", self.w.records["Nature"].badge.text())
            self.assertIn("请登录", self.w.records["Science"].badge.text())
            self.assertFalse(self.center.command("stale", "focus:Science"))
            self.assertFalse(self.center.command("selected", "focus:APS"))
            self.w.targets[1].click()
            self.assertEqual(self.center.consume(), "focus:Science")
        self.w.refresh()
        self.assertFalse(self.w.queue_bar.isVisible())

    def test_long_queue_timer_position_and_second_page(self):
        from time import time
        pubs = list(self.w.items)
        waiting = pubs[:6]
        rows = [dict(self.row, publisher=p, status="pending") for p in pubs]
        stages = {p: "verification" if p in waiting else "queued_sso" for p in pubs}
        stages[pubs[6]] = "sso"
        report = dict(status="running", phase="preflight", preflight_only=True, results=rows,
                      inflight=stages, waiting=waiting, signins=pubs[6:],
                      stage_at={p:time()-21 for p in pubs})
        with self.center.task():
            self.center.publish(report, rows[0], "verification", "queue-token")
            self.w.refresh()
            self.assertTrue(self.w.more.isVisible())
            self.assertIn("响应较慢", self.w.records[pubs[6]].note.text())
            self.assertIn("前方 1 个平台", self.w.records[pubs[7]].note.text())
            self.w.more.click()
            self.assertIn(pubs[4], self.w.targets[0].text())
            self.w.targets[1].click()
            self.assertEqual(self.center.consume(), "focus:"+pubs[5])
