import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from playwright.sync_api import sync_playwright

from nature_downloader.aip import AIPAdapter
from nature_downloader.auth_list import render
from nature_downloader.browser import BrowserVerificationRequired
from nature_downloader.access import Access, detect_access
from nature_downloader.multi import _plan
from nature_downloader.pdf_viewer import wait_for_pdf_response
from nature_downloader.ustc import LOGIN_URLS
from nature_downloader.workflow import process_article


class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.ctx = self.browser.new_context()
        self.addCleanup(self.ctx.close)
        self.page = self.ctx.new_page()

    def test_checked_and_deferred_are_independent(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "papers.csv"
            with path.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(["url","ref","journal","title"])
                for n in range(1, 4):
                    w.writerow([f"https://doi.org/10.1103/physreva.78.02231{n}",n,
                                "Letters" if n < 3 else "Reviews","<b>Title, test</b>"])
            rows = _plan(path)["APS"]
        rows[0].update(status="needs_action",checked=True,code="browser_verification_required")
        rows[1].update(status="needs_action",checked=True,code="platform_stopped",stopped_by=1)
        rows[2].update(status="error",code="rate_limited")
        report = dict(status="needs_action",phase="complete",results=rows)
        self.page.set_content(render(report))
        self.page.locator('[data-mode=needs_action]').click()
        self.assertEqual(self.page.locator("details:visible").count(),1)
        self.assertEqual(self.page.locator(".papers tr:visible").count(),2)
        self.assertIn("随平台暂停 · 见原编号 1", self.page.locator("main").inner_text())
        self.assertEqual(self.page.locator(".papers b").count(),0)
        self.page.locator("#query").fill("#2")
        self.assertEqual(self.page.locator(".papers tr:visible").count(),1)
        self.assertIn("全部可访问", self.page.locator("details:visible").inner_text())

    def test_visible_sciencedirect_challenge_in_unattended_pdf_tab(self):
        def activate():
            target = self.ctx.new_page()
            target.set_content("<h1>Verify you are human</h1>")
            return target
        metrics = {}
        with self.assertRaises(BrowserVerificationRequired):
            wait_for_pdf_response(self.page, None, "ScienceDirect", lambda u: False,
                                  lambda u: False, None, activate=activate, metrics=metrics, timeout_ms=800)
        self.assertTrue(metrics["pdf_verification_detected"])

    def test_collapsed_aip_sign_in_in_shared_session(self):
        self.ctx._paper_ustc_shared = True
        self.page.set_content('<button>Sign In</button>')
        self.assertEqual(detect_access(AIPAdapter().inspect(self.page, Mock())),Access.NEEDS_AUTH)
        self.page.set_content('<p>Open Access</p><button>Sign In</button>')
        self.assertEqual(detect_access(AIPAdapter().inspect(self.page, Mock())),Access.OPEN)

    def test_aip_preflight_opens_school_then_rechecks_without_pdf(self):
        self.ctx._paper_ustc_shared = True
        self.ctx._paper_multi = True
        article = "https://pubs.aip.org/aip/apq/article/2/1/016119/3336094/Bell-test"
        school = LOGIN_URLS["AIP Publishing"]
        visits = []

        def serve(route):
            url = route.request.url
            visits.append(url)
            if url == school:
                body = '<script>setTimeout(()=>location.href="https://pubs.aip.org/",50)</script>'
            elif url == article:
                body = ('<meta name="citation_doi" content="10.1063/5.0239623">'
                        '<meta name="citation_journal_title" content="APL Quantum">'
                        '<meta name="citation_title" content="Bell test">')
                body += ('<a href="/aip/apq/article-pdf/doi/10.1063/5.0239623/20398813/paper.pdf">PDF</a>'
                         if school in visits else '<button>Sign In</button>')
            else:
                body = 'Home'
            route.fulfill(content_type="text/html", body=body)

        self.ctx.route("**/*", serve)
        metrics = {}
        with TemporaryDirectory() as root:
            process_article(self.ctx, article, Path(root), lambda:False, 4, check_only=True,
                            metrics=metrics, expected_doi="10.1063/5.0239623")
        self.assertEqual(visits.count(school),1)
        self.assertEqual(visits.count(article),2)
        self.assertFalse(any("article-pdf" in u for u in visits))
        self.assertEqual(metrics["journal"], "APL Quantum")
        self.assertEqual(self.ctx.pages, [self.page])
