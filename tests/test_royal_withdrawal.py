from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader import royal
from nature_downloader.arxiv import ArxivWithdrawn
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.batch import execute_batch
from nature_downloader.batch_resume import reusable_items
from nature_downloader.jobs import explanation, version_label
from nature_downloader.planner import route
from nature_downloader.resolver import ROYAL, TaskError, resolve_input
from nature_downloader.workflow import process_article
from tests.test_workflow import make_pdf

DOI = "10.1098/rspa.2009.0202"
RS = "https://royalsocietypublishing.org"
ARTICLE = RS + "/rspa/article/465/2108/2537-2563/82877"
ENTRY = "https://doi.org/" + DOI
ARC = "https://arxiv.org/abs/2105.00418"
PREVIOUS = ARC + "v3"
HISTORY = """<div class="submission-history">
<a href="/abs/2105.00418v3">[v3]</a> submitted
<a href="/abs/2105.00418v4">[v4]</a> (withdrawn)</div>"""
NOTICE = '<span class="error">This paper has been withdrawn by the author.</span>'


class PublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ctx = self.browser.new_context()
        self.addCleanup(self.ctx.close)
        self.pages = {}
        self.visits = []
        def serve(request):
            url = request.request.url
            self.visits.append(url)
            value = self.pages.get(url)
            if isinstance(value, bytes):
                request.fulfill(body=value, content_type="application/pdf",
                                headers={"Content-Disposition": "attachment; filename=test.pdf"})
            elif value is not None:
                request.fulfill(body=value, content_type="text/html")
            else:
                request.fulfill(status=404)
        self.ctx.route("**/*", serve)

    def process(self, url, **kwargs):
        return process_article(self.ctx, url, self.root, lambda: False, None, **kwargs)

    def test_pmc_request_yields_to_other_shared_tabs(self):
        from threading import Event, get_ident
        from unittest.mock import Mock

        page = Mock()
        page.context._parallel_delivery = True
        yielded = Event()
        main_thread = get_ident()

        def wait(_):
            self.assertEqual(get_ident(), main_thread)
            yielded.set()
            return real_wait(5)

        def request(doi):
            self.assertNotEqual(get_ident(), main_thread)
            self.assertTrue(yielded.wait(2))
            return doi

        real_wait = self.ctx.new_page().wait_for_timeout
        page.wait_for_timeout.side_effect = wait
        self.assertEqual(royal._pmc_request(page, request, DOI), DOI)
        page.wait_for_timeout.assert_called()

    def test_routes(self):
        for url in [ENTRY, RS+"/doi/abs/"+DOI, RS+"/doi/full/"+DOI, ARTICLE,
                    "https://doi.org/10.1098/rsos.161025"]:
            self.assertEqual(route(url)[0], ROYAL)
        for url in [RS+"/doi/pdf/"+DOI, RS+".invalid/doi/"+DOI, RS+"/rspa/issue/465/2108"]:
            with self.assertRaises(TaskError):
                resolve_input(url)
        with self.assertRaises(ValueError):
            route("https://doi.org/10.1098/unsupported.12345")

    def test_withdrawn_not_generic_and_does_not_stop_history(self):
        self.pages[ARC] = NOTICE + HISTORY + '<a class="download-pdf" href="/pdf/2105.00418">PDF</a>'
        self.pages[PREVIOUS] = (NOTICE.replace("This paper", "A newer version of this paper") +
                                HISTORY + '<a class="download-pdf" href="/pdf/2105.00418v3">PDF</a>')
        self.pages[PREVIOUS.replace("/abs/", "/pdf/")] = make_pdf()
        _, _, report = execute_batch([ARC, PREVIOUS], self.root, None, context=self.ctx)
        current, old = report["results"]
        self.assertEqual(current["code"], "arxiv_withdrawn")
        self.assertNotIn(ARC.replace("/abs/", "/pdf/"), self.visits)
        self.assertEqual(current["metrics"]["history_url"], PREVIOUS)
        self.assertEqual(current["metrics"]["withdrawn_version"], "v4")
        self.assertEqual(old["status"], "ok")
        self.assertEqual(old["metrics"]["version"], "arxiv_history")
        self.assertIn("已撤回", version_label(old["metrics"]))
        self.assertEqual(reusable_items(report, [PREVIOUS], self.root)[1]["metrics"]["arxiv_version"], "v3")

    def test_withdrawn_first_version_and_unrelated_candidates(self):
        for content in [NOTICE, NOTICE + HISTORY.replace("2105.00418v3", "1105.00418v3")]:
            self.pages[ARC] = content
            metrics = {}
            with self.assertRaises(ArxivWithdrawn):
                self.process(ARC, metrics=metrics)
            self.assertNotIn("history_url", metrics)
            self.assertEqual([p.url for p in self.ctx.pages], ["about:blank"])
        self.assertFalse(list(self.root.glob("*.pdf")))

    def test_missing_pdf_and_withdrawal_in_abstract_are_not_notices(self):
        self.pages[ARC] = "<blockquote>This paper has been withdrawn</blockquote>"
        with self.assertRaises(TaskError) as caught:
            self.process(ARC)
        self.assertEqual(caught.exception.code, "download_failed")

    def test_royal_abstract_after_verification_rejects_only_optional_cookies(self):
        from nature_downloader.resolver import identify_article
        article = RS + "/rspa/article/461/2053/207-235/81674"
        abstract = RS + "/rspa/article-abstract/461/2053/207/81674/Distillation-of-secret-key"
        self.assertTrue(identify_article(article).matches(abstract))
        self.assertFalse(identify_article(article).matches(abstract.replace("81674", "81675")))
        self.pages[abstract] = """
            <meta name="citation_doi" content="10.1098/rspa.2004.1372">
            <div>Your choice regarding cookies on this site
            <button onclick="this.parentElement.remove()">Reject all cookies</button></div>
            <button>Get access</button>"""
        with patch.object(royal, "find_copy", return_value=None), self.assertLogs(royal.log, "INFO") as logs:
            with self.assertRaises(AuthenticationRequired):
                self.process(abstract, expected_doi="10.1098/rspa.2004.1372")
        self.assertTrue(any("Cookie" in line for line in logs.output))
        self.assertFalse(list(self.root.glob("*.pdf")))
        with self.assertRaisesRegex(TaskError, "DOI"):
            self.process(abstract, expected_doi=DOI)

    def test_royal_access_and_identity(self):
        page = f'<meta name="citation_doi" content="{DOI}"><meta name="citation_title" content="Sample">'
        self.pages[ARTICLE] = page + "<a>Sign in via your institution</a>"
        with self.assertRaises(AuthenticationRequired):
            self.process(ARTICLE)
        self.assertEqual(self.visits, [ARTICLE])
        self.pages[ARTICLE] = page + f'<a href="/doi/pdf/{DOI}">PDF</a>'
        # Headless Chromium has no settings page. Use the batch download preference.
        self.ctx._native_pdf_batch = True
        self.pages[RS + "/doi/pdf/" + DOI] = make_pdf()
        with self.assertRaisesRegex(TaskError,"首页"):
            self.process(ARTICLE)
        self.assertFalse(list(self.root.glob("*.pdf")))
        self.assertEqual([p.url for p in self.ctx.pages], ["about:blank"])
        self.pages[ARTICLE] = page + '<meta name="citation_doi" content="10.1098/rsos.161025">'
        with self.assertRaisesRegex(TaskError,"唯一"):
            self.process(ARTICLE, check_only=True)

    def test_caltech_only_published_and_matching_doi_and_checksum(self):
        record = royal.CALTECH + "/records/a47x5-a9q82"
        href = record + "/files/record.pdf?download=1"
        body = (f'<meta name="citation_title" content="A title"><a href="{ENTRY}">DOI</a>'
                f'<p>Published - <a href="{href}">record.pdf</a></p>'
                f'<table><tr><td><a href="{href}">Download</a></td><td>md5:{"0"*32}</td></tr></table>')
        page = self.ctx.new_page()
        for html in [body.replace("Published", "Submitted"), body.replace(DOI, DOI+"1"),
                     body.replace(href, href.replace("caltech.edu", "caltech.edu.invalid"))]:
            self.pages[record] = html
            page.goto(record)
            self.assertIsNone(royal._caltech_record(page, DOI))
        self.pages[record] = body
        page.goto(record)
        self.pages[href] = make_pdf()
        copy = royal._caltech_record(page, DOI)
        with self.assertRaisesRegex(TaskError, "校验值"):
            royal.deliver_copy(copy, DOI, page, self.root, {}, None, False)
        self.assertFalse(list(self.root.glob("*.pdf")))

    def test_preflight_and_wrong_doi_never_fetch_pdf(self):
        with patch.object(royal.pmc, "open_entry", return_value=("https://pmc.ncbi.nlm.nih.gov/articles/PMC1/",
                         "https://example.org/paper.pdf", "title")), patch.object(royal.pmc, "_read") as read:
            info = {}
            self.process(ENTRY, check_only=True, metrics=info)
            self.assertEqual(info["access_kind"], "open")
            self.assertIn("PubMed Central", explanation(dict(status="ok", **info)))
            with self.assertRaises(TaskError):
                self.process(ENTRY, expected_doi=DOI+"1")
            read.assert_not_called()
        self.assertEqual([p.url for p in self.ctx.pages], ["about:blank"])
