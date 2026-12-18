import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader.access import Access, detect_access
from nature_downloader.acm import ACMAdapter
from nature_downloader.article_routes import article_doi
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.resolver import TaskError, browser_publisher, identify_article
from nature_downloader.workflow import process_article
from tests.test_workflow import make_pdf


class NewJournalRoutesTest(unittest.TestCase):
    def test_new_subdomains_and_numbered_dois(self):
        examples = {
            "https://doi.org/10.2478/qic-2026-0008": "Quantum Information & Computation",
            "https://reference-global.com:443/article/10.2478/qic-2026-0008": "Quantum Information & Computation",
            "https://doi.org/10.3788/ASQO20131903.0239": "中国光学期刊网",
            "https://advanced.onlinelibrary.wiley.com/doi/10.1002/qute.202500952": "Wiley Online Library",
            "https://doi.org/10.1145/3695053.3731069": "ACM Digital Library",
        }
        for url, publisher in examples.items():
            with self.subTest(url=url):
                self.assertEqual(browser_publisher(url), publisher)
        self.assertIsNone(browser_publisher("https://reference-global.com/article/10.2478/ias-2026-0003"))
        self.assertIsNone(browser_publisher("https://doi.org/10.3788/COL202422.091601"))
        self.assertIsNone(browser_publisher("https://advanced.onlinelibrary.wiley.com.example.org/doi/10.1002/qute.1"))

    def test_opticsjournal_waits_for_login_and_binds_the_migrated_pdf_to_the_same_article(self):
        origin = "https://www.opticsjournal.net"
        legacy = origin + "/Abstract.htm?id=OJ130930000306jPmSpV"
        canonical = origin + "/Articles/OJ79741b11c1516193/Abstract"
        pdf = origin + "/Articles/GetArticlePDF/OJ79741b11c1516193"
        self.assertTrue(identify_article(legacy).matches(canonical))
        html = f"""
            <meta charset="utf-8">
            <meta name="citation_doi" content="doi:10.3788/asqo20131902.0239">
            <meta name="citation_pdf_url" content="{pdf}">
            <meta name="citation_fulltext_world_readable" content="true">
            <span id="guest">游客，您好!</span>
            <button onclick="document.getElementById('guest').remove()">登录</button>
            <button>Get PDF</button>
        """
        with TemporaryDirectory() as temporary, sync_playwright() as playwright:
            output = Path(temporary)
            with playwright.chromium.launch() as browser, browser.new_context() as context:
                context.route(origin + "/**", lambda route: route.fulfill(content_type="text/html", body=html))
                with patch("nature_downloader.downloader.request_pdf", return_value=make_pdf()) as receive:
                    with self.assertRaises(AuthenticationRequired):
                        process_article(context, legacy, output, lambda: False, None)
                    receive.assert_not_called()
                    path = process_article(
                        context, legacy, output, lambda: False, 5,
                        expected_doi="10.3788/asqo20131903.0239",
                    )
                    self.assertEqual(path.read_bytes(), make_pdf())
                    self.assertEqual(receive.call_args.args[1], pdf)
                    with self.assertRaisesRegex(TaskError, "DOI"):
                        process_article(
                            context, legacy, output, lambda: False, 5,
                            expected_doi="10.3788/asqo20131903.0001",
                        )
                    receive.assert_called_once()

    def test_acm_uses_visible_pdf_for_the_landing_page_doi(self):
        doi = "10.1145/3695053.3731069"
        publisher_url = "https://dl.acm.org/doi/" + doi
        html = f"""
            <meta name="citation_doi" content="{doi}">
            <a href="/doi/pdf/10.1145/1234567">Other PDF</a>
            <a href="/doi/pdf/{doi}" hidden>Hidden PDF</a>
            <a href="/doi/pdf/{doi}?download=true">PDF</a>
        """
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page = browser.new_page()
            page.route("https://dl.acm.org/**", lambda route: route.fulfill(
                content_type="text/html", body=html,
            ))
            page.goto(publisher_url)
            article = identify_article(publisher_url)
            adapter = ACMAdapter()
            evidence = adapter.inspect(page, article)
            self.assertEqual(detect_access(evidence), Access.AVAILABLE)
            self.assertEqual(evidence.pdf_button.get_attribute("href"), f"/doi/pdf/{doi}?download=true")
            page.locator('meta[name="citation_doi"]').evaluate("node => node.name = 'publication_doi'")
            self.assertEqual(detect_access(adapter.inspect(page, article)), Access.AVAILABLE)
            self.assertEqual(article_doi(page, article), doi)
            page.locator("head").evaluate("""head => head.append(Object.assign(document.createElement('meta'),
                {name: 'citation_doi', content: '10.1145/1234567'}))""")
            with self.assertRaisesRegex(TaskError, "DOI"):
                adapter.inspect(page, article)
            page.locator('meta[name="citation_doi"]').evaluate("node => node.remove()")
            page.locator("body").evaluate("""node => node.prepend(Object.assign(document.createElement('p'),
                {textContent: 'You do not have access to this article'}))""")
            self.assertIsNone(adapter.inspect(page, article).pdf_button)
