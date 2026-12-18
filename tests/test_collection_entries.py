import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader.access import Access, detect_access
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.browser import AccessStopped, RateLimited, CLOAK_PUBLISHERS
from nature_downloader.resolver import (additional_page, browser_publisher, identify_article,
                                        official_landing, resolve_input, TaskError)
from nature_downloader.workflow import ADAPTERS, process_article
from tests.test_workflow import make_pdf


SAMPLES = {
    "10.5282/edoc.3588": "https://edoc.ub.uni-muenchen.de/3588/1/Aschauer_Hans.pdf",
    "10.17487/rfc9340": "https://www.rfc-editor.org/rfc/rfc9340.pdf",
    "10.26421/qic1.1-4": "https://www.rintonpress.com/journals/qic-1-1/distill.pdf",
    "10.26421/qic2.5-2": "https://www.rintonpress.com/xqic1/qic-2-5/348-354.pdf",
    "10.26421/qic7.1-2-1": "https://www.rintonpress.com/xqic7/qic-7-12/001-051.pdf",
    "10.26421/qic10.3-4-7": "https://www.rintonpress.com/xxqic10/qic-10-34/0272-0281.pdf",
    "10.26421/qic1.1-2": "https://www.rintonpress.com/journals/qic-1-1/miarprz3.pdf",
    "10.1142/s0219749903000371": "https://www.worldscientific.com/doi/pdf/10.1142/S0219749903000371",
    "10.1080/001075198181766": "https://www.tandfonline.com/doi/pdf/10.1080/001075198181766",
}


class CollectionEntriesTest(unittest.TestCase):
    def test_legacy_taylor_publication_doi_must_match_without_conflicts(self):
        doi = "10.1080/09500340008244047"
        url = official_landing("https://doi.org/" + doi)
        html = ('<meta name="dc.Identifier" content="8244047">'
                f'<meta name="publication_doi" content="{doi}"><h1>Binding entanglement channels</h1>'
                f'<a href="/doi/pdf/{doi}">Download PDF</a>')
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            with browser.new_context() as ctx, patch("nature_downloader.collections_pdf.read_native_pdf_retrying",
                                                    return_value=make_pdf()) as read:
                ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                work = ctx.new_page()
                process_article(ctx, url, Path(tmp), lambda: False, None, page=work, expected_doi=doi)
                html += '<meta name="citation_doi" content="10.1080/9999">'
                with self.assertRaises(TaskError):
                    process_article(ctx, url, Path(tmp), lambda: False, None, page=work, expected_doi=doi)
                read.assert_called_once()
                self.assertEqual(work.url, "about:blank")

    def test_rinton_combined_issue_requires_unique_matching_volume_and_issue(self):
        doi = "10.26421/qic10.3-4-7"
        url = official_landing("https://doi.org/" + doi)
        article = identify_article(url)
        adapter = ADAPTERS[article.publisher]
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            page.set_content(f'<a href="https://doi.org/{doi}">{doi}</a>'
                             '<a href="https://www.rintonpress.com/xxqic11/qic-10-34/a.pdf">Wrong volume</a>'
                             '<a href="https://www.rintonpress.com/xxqic10/qic-10-56/b.pdf">Wrong issue</a>')
            with self.assertRaises(TaskError):
                adapter.inspect(page, article)
            page.set_content(page.content() +
                             '<a href="https://www.rintonpress.com/xxqic10/qic-10-34/c.pdf">One</a>'
                             '<a href="https://www.rintonpress.com/xxqic10/qic-10-34/d.pdf">Two</a>')
            with self.assertRaises(TaskError):
                adapter.inspect(page, article)

    def test_springer_chapter_ignores_book_and_other_chapters(self):
        origin = "https://link.springer.com"
        book = "10.1007/978-94-015-1258-9"
        doi = book + "_17"
        url = f"{origin}/chapter/{doi}"
        pdf = f"{origin}/content/pdf/{doi}.pdf"
        article = identify_article(resolve_input(url))
        self.assertTrue(article.matches(url.replace("10.1007/", "10.1007%2F")))
        self.assertIsNone(browser_publisher(f"{origin}/book/{book}"))
        html = (f'<meta name="citation_doi" content="{doi}"><meta name="access" content="Yes">'
                f'<meta name="citation_pdf_url" content="{pdf}">'
                f'<a href="/content/pdf/{book}.pdf">Download book PDF</a>'
                f'<a href="/content/pdf/{book}_18.pdf">Download PDF</a>'
                '<a href="#preview">Chapter PDF</a>')
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            with browser.new_context() as ctx, patch("nature_downloader.springer.read_native_pdf_retrying",
                                                    return_value=make_pdf()) as read:
                ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                work = ctx.new_page()
                with self.assertRaises(TaskError):
                    process_article(ctx, url, Path(tmp), lambda: False, None, page=work, expected_doi=doi)
                read.assert_not_called()
                html += f'<a href="{pdf}">Download chapter PDF</a>'
                process_article(ctx, url, Path(tmp), lambda: False, None, page=work, expected_doi=doi)
                read.assert_called_once()
                matches = read.call_args.kwargs["matches_pdf"]
                self.assertTrue(matches(pdf))
                self.assertFalse(matches(pdf.replace("_17", "")))
                self.assertFalse(matches(pdf.replace("_17", "_18")))
                self.assertEqual(work.url, "about:blank")

    def test_full_book_reader_selects_book_pdf_only(self):
        origin = "https://onlinelibrary.wiley.com"
        doi = "10.1002/9781118648919"
        catalog = f"{origin}/doi/book/{doi}"
        reader = f"{origin}/doi/epub/{doi}"
        pdf = f"{origin}/doi/pdfdirect/{doi}"
        def serve(route):
            if route.request.url == catalog:
                html = f'<a href="{reader}">View and download full book</a>'
            else:
                html = ('<button aria-label="Download" onclick="document.querySelector(\'div\').hidden=false">Download</button>'
                        f'<div hidden><a href="{pdf}.ch1">Chapter</a><a href="{pdf}">PDF</a></div>')
            route.fulfill(content_type="text/html", body=html)
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            with browser.new_context() as ctx, patch("nature_downloader.wiley._read_pdf_in_page",
                                                    return_value=make_pdf()) as read:
                ctx.route("**/*", serve)
                work = ctx.new_page()
                process_article(ctx, catalog, Path(tmp), lambda: False, None, page=work)
                self.assertEqual(read.call_args.args[1], pdf)
                self.assertEqual(work.url, "about:blank")

    def test_springer_return_with_no_access_rechecks_once_then_stops(self):
        url = "https://link.springer.com/article/10.1134/S0030400X07080012"
        login = "https://wayf.springernature.com/test"
        preview = ('<meta name="access" content="no"><meta name="citation_pdf_url" '
                   'content="https://link.springer.com/content/pdf/10.1134/S0030400X07080012.pdf">'
                   f'<a href="{login}">Log in via an institution</a>')
        calls = []
        def handle(route):
            calls.append(route.request.url)
            body = f'<a href="{url}">Return</a>' if route.request.url == login else preview
            route.fulfill(content_type="text/html", body=body)
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            with browser.new_context() as ctx, patch("nature_downloader.workflow.download_pdf") as receive:
                work = ctx.new_page()
                ctx.route("**/*", handle)
                def resume():
                    if work.url == login:
                        work.get_by_text("Return", exact=True).click()
                    return False
                with self.assertRaisesRegex(TaskError, "Springer.*订阅预览"):
                    process_article(ctx, url, Path(tmp), resume, 7, page=work)
                self.assertEqual(calls.count(login), 1)
                self.assertEqual(calls.count(url), 3)
                self.assertEqual(work.url, "about:blank")
                receive.assert_not_called()

    def test_doi_and_landing(self):
        for doi in SAMPLES:
            source = resolve_input("https://doi.org/" + doi)
            publisher = browser_publisher(source)
            target = official_landing(source)
            self.assertIn(publisher, CLOAK_PUBLISHERS)
            self.assertIn(publisher, ADAPTERS)
            self.assertEqual(additional_page(target), (publisher, doi))
            self.assertEqual(identify_article(target).publisher, publisher)
            self.assertIsNone(browser_publisher(target.replace(".org/", ".org.invalid/").replace(
                ".de/", ".de.invalid/").replace(".com/", ".com.invalid/")))
        self.assertIsNone(browser_publisher("https://doi.org/10.13140/rg.2.2.19234.17603"))
        self.assertEqual(official_landing("https://doi.org/10.1134/s0030400x07080012"),
                         "https://link.springer.com/article/10.1134/S0030400X07080012")

    def test_document_identity_and_cleanup(self):
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            with browser.new_context() as ctx:
                html = ""
                ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
                work = ctx.new_page()
                for doi, pdf in SAMPLES.items():
                    source = "https://doi.org/" + doi
                    meta = f'<meta name="citation_doi" content="{doi}">'
                    if "qic" in doi or "edoc" in doi:
                        meta = f'<a href="{source}">{doi}</a>'
                    html = (meta + f'<meta name="citation_pdf_url" content="{pdf}">'
                            f'<a href="{pdf}">Article PDF</a>')
                    with patch("nature_downloader.collections_pdf.read_native_pdf_retrying",
                               return_value=make_pdf()) as receive:
                        path = process_article(ctx, source, Path(tmp), lambda: False, None, page=work,
                                               expected_doi=doi)
                        self.assertTrue(path.is_file())
                        match = receive.call_args.kwargs["matches_pdf"]
                        self.assertTrue(match(pdf))
                        self.assertFalse(match(pdf + ".other"))
                        html = html.replace(doi, "10.9999/other")
                        with self.assertRaises(TaskError):
                            process_article(ctx, source, Path(tmp), lambda: False, None, page=work)
                        receive.assert_called_once()
                        self.assertEqual(work.url, "about:blank")

    def test_restrictions_and_manual_resume(self):
        url = "https://www.tandfonline.com/doi/abs/10.1080/001075198181766"
        doi = "10.1080/001075198181766"
        html = (f'<meta name="citation_doi" content="{doi}"><h1>Article</h1><p>Get access</p>'
                '<button onclick="this.previousSibling.remove(); this.remove()">Institutional login</button>'
                f'<a href="/doi/pdf/{doi}">View PDF</a>')
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            with browser.new_context() as ctx, patch("nature_downloader.collections_pdf.read_native_pdf_retrying",
                                                    return_value=make_pdf()) as request:
                status = 200
                ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html, status=status))
                work = ctx.new_page()
                for status, error in ((403, AccessStopped), (429, RateLimited), (200, AuthenticationRequired)):
                    with self.assertRaises(error):
                        process_article(ctx, url, Path(tmp), lambda: False, None, page=work)
                    request.assert_not_called()
                    self.assertEqual(work.url, "about:blank")
                process_article(ctx, url, Path(tmp), lambda: False, 3, page=work)
                request.assert_called_once()
                request.return_value = b"not a PDF"
                with self.assertRaises(TaskError):
                    process_article(ctx, url, Path(tmp), lambda: False, 3, page=work)
                self.assertEqual(work.url, "about:blank")
                self.assertEqual(next(Path(tmp).glob("*.pdf")).read_bytes(), make_pdf())

    def test_no_access_overrides_navigation_and_visible_pdf(self):
        doi = "10.1142/S0219749903000371"
        url = "https://www.worldscientific.com/doi/abs/" + doi
        article = identify_article(url)
        html = (f'<meta name="DC.Identifier" content="{doi}"><a href="/page/open">Open Access</a>'
                '<p>No Access</p><a href="/action/ssostart">Institutional Access</a>'
                f'<a href="/doi/pdf/{doi}">Download PDF</a>')
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            page.route(url, lambda route: route.fulfill(content_type="text/html", body=html))
            page.goto(url)
            evidence = ADAPTERS[article.publisher].inspect(page, article)
            self.assertEqual(detect_access(evidence), Access.NEEDS_AUTH)
            self.assertIsNone(evidence.pdf_button)
            page.set_content(html.replace("No Access", "Full Access"))
            evidence = ADAPTERS[article.publisher].inspect(page, article)
            self.assertIsNotNone(evidence.pdf_button)
            self.assertFalse(evidence.open_access_badge)

    def test_book_not_front_matter_and_uva_not_manuscript(self):
        book = "10.1002/9781118648919"
        uva = "https://dare.uva.nl/id/ee8b8b8d-7300-44e7-838c-3891d12124ad"
        pdf = "https://pure.uva.nl/ws/files/178549439/q-2023-09-07-1103.pdf"
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            for prefix in ("/book/", "/doi/book/"):
                url = "https://onlinelibrary.wiley.com" + prefix + book
                article = identify_article(url)
                adapter = ADAPTERS[article.publisher]
                html = f'<p>Free Access</p><a href="/doi/pdf/{book}.ch1">PDF</a>'
                page.route(url, lambda route: route.fulfill(content_type="text/html", body=html))
                page.goto(url)
                with self.assertRaises(TaskError):
                    adapter.inspect(page, article)
                page.set_content(html + f'<a href="/doi/pdf/{book}">Download Book PDF</a>')
                self.assertEqual(detect_access(adapter.inspect(page, article)), Access.AVAILABLE)
            article = identify_article(uva)
            adapter = ADAPTERS[article.publisher]
            html = ('<meta name="citation_doi" content="https://doi.org/10.22331/Q-2023-09-07-1103">'
                    f'<meta name="citation_pdf_url" content="{pdf}"><div><a href="{pdf}">PDF</a>'
                    '(Accepted manuscript)</div>')
            page.set_content(html)
            with self.assertRaises(TaskError):
                adapter.inspect(page, article)
            page.set_content(html.replace("Accepted manuscript", "Final published version"))
            self.assertEqual(detect_access(adapter.inspect(page, article)), Access.OPEN)
