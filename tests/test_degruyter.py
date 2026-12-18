from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from pypdf import PdfWriter

from nature_downloader import degruyter
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.browser import AccessStopped, BrowserVerificationRequired, RateLimited
from nature_downloader.permissions import PUBLIC
from nature_downloader.planner import plan, route
from nature_downloader.resolver import DGB, TaskError, degruyter_doi, official_landing
from nature_downloader.workflow import process_article
from tests.test_sciencedirect_bulk import paper


DOI = "10.1515/nanoph-2024-0747"
URL = "https://doi.org/" + DOI
OLD = "10.2478/bf02475911"
TITLE = "A synthetic journal article title"
BASE = "https://www.degruyterbrill.com/document/doi/"
DATA = paper(TITLE + " DOI: " + DOI)
HTML = (f'<meta name="citation_doi" content="{DOI}"><meta name="citation_title" content="{TITLE}">'
        f'<meta name="citation_journal_title" content="Nanophotonics">'
        f'<meta name="citation_pdf_url" content="{BASE}{DOI}/pdf">'
        '<div class="accessManagement">Manage Access</div>')
OPEN = ('<span class="accessOpenAccess">Open Access</span>'
        f'<a class="downloadCompletePdfArticle" href="{BASE}{DOI}/pdf?licenseType=open-access">PDF</a>')


class DeGruyterTests(unittest.TestCase):
    def test_routes_and_platform_boundaries(self):
        self.assertNotIn(DGB, PUBLIC)
        self.assertEqual(route(URL), (DGB, URL))
        for suffix in ("/html?lang=en", "/pdf", ""):
            self.assertEqual(route(BASE + DOI + suffix), (DGB, URL))
        self.assertEqual(route("https://www.degruyter.com/doi/10.2478/BF02475911"),
                         (DGB, "https://doi.org/" + OLD))
        self.assertEqual(official_landing("https://doi.org/" + OLD), BASE + "10.2478/BF02475911/html")
        self.assertEqual(route("https://doi.org/10.2478/qic-2023-0001")[0], "Quantum Information & Computation")
        for bad in (BASE + DOI + "/supplement", BASE.replace(".com/", ".com.invalid/") + DOI + "/pdf",
                    "https://doi.org/10.1515/9783110123456", "https://doi.org/10.2478/other-2024-1234"):
            with self.assertRaises((TaskError, ValueError)):
                route(bad)
        self.assertIsNone(degruyter_doi(BASE + DOI + "/html", pdf=True))
        with TemporaryDirectory() as tmp:
            src = Path(tmp) / "refs.txt"
            src.write_text("\n".join([DOI, BASE + DOI + "/pdf", OLD, "10.1515/ling-2015-0036"]), "utf8")
            self.assertEqual(plan(src)["executable"], 3)

    def test_identity_and_legacy_issue_without_printed_doi(self):
        degruyter.verify(DATA, DOI, TITLE)
        writer = PdfWriter(clone_from=BytesIO(paper(TITLE)))
        writer.add_metadata({"/Title": TITLE})
        stream = BytesIO()
        writer.write(stream)
        degruyter.verify(stream.getvalue(), OLD, TITLE)
        for body, doi in [(b"<html>", DOI), (paper(TITLE + DOI + "1"), DOI), (paper("Other " + DOI), DOI),
                          (stream.getvalue(), DOI), (paper(TITLE), OLD), (DATA, OLD)]:
            with self.assertRaises(TaskError):
                degruyter.verify(body, doi, TITLE)

    def test_browser_preflight_stops_delivery_and_cleanup(self):
        with TemporaryDirectory() as tmp, sync_playwright() as pw, \
                patch("nature_downloader.pmc.open_entry", return_value=None) as archive:
            browser = pw.chromium.launch()
            ctx = browser.new_context()
            ctx._native_pdf_batch = True
            page = ctx.new_page()
            seen = []
            body, status, pdf_status = HTML, 200, 200
            challenge = []

            def respond(r):
                if challenge:
                    r.fulfill(status=challenge.pop(0), headers={"x-amzn-waf-action": "captcha"},
                              content_type="text/html", body="<script>setTimeout(()=>location.reload(),250)</script>")
                elif degruyter_doi(r.request.url, pdf=True):
                    seen.append(r.request.url)
                    headers = {"Content-Disposition": "attachment"} if pdf_status == 200 else {}
                    if pdf_status == 405:
                        headers["x-amzn-waf-action"] = "captcha"
                    r.fulfill(status=pdf_status, content_type="application/pdf" if pdf_status == 200 else "text/html",
                              headers=headers, body=DATA if pdf_status == 200 else b"blocked")
                else:
                    r.fulfill(status=status, content_type="text/html; charset=utf-8", body=body)

            ctx.route("**/*", respond)

            def run(timeout=None, **kw):
                return process_article(ctx, URL, Path(tmp), lambda: False, timeout, page=page, **kw)

            with self.assertRaises(AuthenticationRequired):
                run()
            body = HTML + OPEN
            metrics = {}
            run(check_only=True, metrics=metrics)
            self.assertEqual(metrics["access_kind"], "open")
            with self.assertRaises(TaskError):
                run(expected_doi=OLD)
            for body in (HTML.replace(DOI, OLD) + OPEN, HTML + OPEN.replace(DOI, OLD)):
                with self.assertRaises(TaskError):
                    run()
            status, body = 405, "<title>我们需要确认您是人类</title>"
            with self.assertRaises(BrowserVerificationRequired):
                run()
            self.assertFalse(seen)
            status, body = 200, HTML + OPEN
            challenge.extend([202, 405])
            run(timeout=5, check_only=True)
            self.assertFalse(challenge)
            self.assertFalse(seen)
            metrics = {}
            self.assertEqual(run(metrics=metrics).read_bytes(), DATA)
            self.assertEqual(metrics["source"], DGB)
            self.assertEqual(len(seen), 1)
            for pdf_status, exc in ((403, AccessStopped), (429, RateLimited), (405, BrowserVerificationRequired)):
                with self.assertRaises(exc):
                    run()
            self.assertEqual(len(seen), 4)
            self.assertEqual(page.url, "about:blank")
            self.assertEqual(ctx.pages, [page])
            archive.return_value = ("record", "asset", TITLE)
            with patch("nature_downloader.trusted_pdf.deliver", return_value=None) as deliver:
                run(check_only=True)
                self.assertEqual(deliver.call_args.args[1:4], ("asset", Path(tmp), DOI))
                with patch("nature_downloader.pmc.open_entry", side_effect=AssertionError):
                    run()
                self.assertFalse(deliver.call_args.args[5])
            browser.close()
