import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader.auth import AuthenticationRequired
from nature_downloader.browser import AccessStopped, BrowserVerificationRequired, RateLimited
from nature_downloader.resolver import (
    NAIST, PHYSICS_TODAY, PT_FEATURES, TaskError, browser_publisher,
    identify_article, official_landing,
)
from nature_downloader.workflow import process_article
from tests.test_workflow import make_pdf


NA = "https://library.naist.jp/opac/article/100756437"
PT = "https://physicstoday.aip.org/features/cavity-quantum-electrodynamics"
PT_PAGE = """
<title>Physics Today</title><meta name="citation_doi" content="10.1063/1.881201">
<button onclick="this.textContent='Sign Out'">Sign In</button>
<div class="RichTextArticleBody" data-pdf="/pdf-download?file=a&amp;content=b">
<p class="pdfOnly" role="link" data-pdf-link-bound="true"
onclick="window.open(this.parentElement.dataset.pdf)">PDF</p></div>
"""
NA_PAGE = """
<div id="guest">Guest</div><button onclick="document.querySelector('#guest').remove()">Login</button>
<div id="lid_intro_btn_im">
<button id="lid_intro_button_tag_im" onclick="window.open(this.nextElementSibling.value)">PDF</button>
<input type="hidden" class="l_intro_btn_url" value="/opac/dl/page?format=pdf&amp;id=mc100756437&amp;id_parent=m125982">
</div>
"""


class GatedArchiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.runtime = sync_playwright().start()
        cls.addClassCleanup(cls.runtime.stop)
        cls.browser = cls.runtime.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.work = self.context.new_page()
        self.requests = []
        self.status = 403
        self.html = {PT: PT_PAGE, NA: NA_PAGE}
        self.context.route("**/*", self.handle)

    def handle(self, route):
        url = route.request.url
        if url in self.html:
            route.fulfill(content_type="text/html", body=self.html[url])
        else:
            self.requests.append(url)
            route.fulfill(status=self.status, content_type="text/plain", body="Denied")

    def run_article(self, url, timeout=None, **kwargs):
        try:
            return process_article(self.context, url, self.root, lambda: False, timeout,
                                   page=self.work, **kwargs)
        finally:
            self.assertEqual(self.context.pages, [self.work])
            self.assertEqual(self.work.url, "about:blank")

    def test_routes_and_unrelated_aip(self):
        for doi, slug in PT_FEATURES.items():
            url = "https://doi.org/" + doi
            self.assertEqual(browser_publisher(url), PHYSICS_TODAY)
            self.assertEqual(official_landing(url), "https://physicstoday.aip.org/features/" + slug)
            self.assertEqual(identify_article(official_landing(url)).publisher, PHYSICS_TODAY)
        self.assertEqual(browser_publisher("https://doi.org/10.1063/1.881200"), "AIP Publishing")
        self.assertEqual(identify_article(NA).publisher, NAIST)
        for url in (NA.replace("article", "volume"), NA.replace(".jp", ".jp.fake"),
                    PT.replace(".org", ".org.fake"), PT.replace("features", "pdf-download")):
            self.assertIsNone(browser_publisher(url))

    def test_guest_and_login(self):
        for url in ("https://doi.org/10.1063/1.881201", NA):
            with self.assertRaises(AuthenticationRequired):
                self.run_article(url)
            metrics = {}
            self.run_article(url, 4, check_only=True, metrics=metrics)
            self.assertEqual(metrics.get("article_doi"), None if url == NA else "10.1063/1.881201")
        self.assertFalse(self.requests)

    def test_wait_for_metadata_or_defer(self):
        self.html[PT] = "<title>Loading</title>"
        with self.assertRaises(BrowserVerificationRequired):
            self.run_article(PT, 0.2, check_only=True)
        self.html[PT] = PT_PAGE.replace("Physics Today", "Loading").replace(
            '<meta name="citation_doi" content="10.1063/1.881201">',
            """<script>setTimeout(() => {
                let tag = document.createElement('meta');
                tag.name = 'citation_doi'; tag.content = '10.1063/1.881201';
                document.head.append(tag);
            }, 200);</script>""",
        )
        with self.assertRaises(AuthenticationRequired):
            self.run_article(PT, check_only=True)
        self.assertFalse(self.requests)

    def test_wrong_page_or_gate(self):
        for url, original, wrong in (
            (PT, "1.881201", "1.881356"), (PT, "/pdf-download", "https://wrong.example/pdf-download"),
            (NA, "mc100756437", "mc100756438"), (NA, "mc100756437", "m125982"),
        ):
            self.html[url] = (PT_PAGE if url == PT else NA_PAGE).replace(original, wrong)
            with self.assertRaisesRegex(TaskError, "DOI|入口|控件"):
                self.run_article(url)
        self.assertFalse(self.requests)

    def test_native_denial_and_rate_limit(self):
        self.context._native_pdf_batch = True
        for url, self.status, error in ((PT, 403, AccessStopped), (NA, 429, RateLimited)):
            with self.assertRaises(error):
                self.run_article(url, 4, pdf_timeouts=(3000,))
        self.assertEqual(len(self.requests), 2)
        self.assertFalse(list(self.root.glob("*.pdf")))

    def test_validated_file_and_invalid_content(self):
        with patch("nature_downloader.gated_archives.read_native_pdf_retrying") as read:
            read.return_value = b"<html>Sign in</html>"
            with self.assertRaisesRegex(TaskError, "PDF"):
                self.run_article(NA, 4)
            self.assertFalse(list(self.root.glob("*.pdf")))
            read.return_value = make_pdf()
            self.assertEqual(self.run_article(PT, 4).read_bytes(), make_pdf())
            match = read.call_args.kwargs["matches_pdf"]
            self.assertTrue(match("https://physicstoday.aip.org/pdf-download?file=a&content=b"))
            self.assertFalse(match("https://physicstoday.aip.org/pdf-download?file=x&content=b"))
