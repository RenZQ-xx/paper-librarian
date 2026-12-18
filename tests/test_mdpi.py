import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

from nature_downloader import mdpi, trusted_pdf
from nature_downloader.batch_resume import reusable_items
from nature_downloader.browser import AccessStopped, RateLimited
from nature_downloader.jobs import prepare
from nature_downloader.permissions import Permissions
from nature_downloader.pdf_viewer import wait_for_pdf_response
from nature_downloader.planner import plan, route
from nature_downloader.resolver import TaskError, identify_article
from nature_downloader.workflow import process_article
from tests.test_sciencedirect_bulk import paper


LANDING = "https://www.mdpi.com/1099-4300/18/6/216"
DOI = "10.3390/e18060216"
TITLE = "Publication with a synthetic title"
DATA = paper(TITLE + " DOI: 10.3390/ e18060216")
CDN = "https://mdpi-res.com/entropy/entropy-18-00216/article_deploy/entropy-18-00216-v2.pdf"


class MDPIRoutes(unittest.TestCase):
    def test_multiple_journals_open_without_network(self):
        with TemporaryDirectory() as tmp, patch("urllib.request.urlopen", side_effect=AssertionError):
            src = Path(tmp) / "refs.txt"
            src.write_text("\n".join([DOI, "10.3390/mi14061207", "10.3390/photonics10010001",
                                      "10.3390/s23010001", "10.3390/molecules28010001",
                                      "10.3390/1424-8220/5/4/366", LANDING, LANDING + "/pdf",
                                      LANDING + "/htm"]), "utf8")
            data = plan(src)
            self.assertEqual(data["executable"], 7)
            self.assertTrue(all(r["route"] == "public" and r["publisher"] == "MDPI"
                                for r in data["results"]))
            self.assertEqual(data["results"][-1]["duplicate_of"], 7)
            self.assertEqual(route(LANDING + "/pdf?version=123")[1], LANDING)
            self.assertEqual(identify_article(LANDING).id, "mdpi-1099-4300-18-6-216")

    def test_non_article_and_untrusted_paths(self):
        for url in (LANDING + "/supplementary", LANDING.replace(".com/", ".com.invalid/"),
                    "https://www.mdpi.com/journal/entropy", "https://www.mdpi.com/1099-4300/18/6",
                    "https://doi.org/10.3390/978-3-0000-0000-0", "https://doi.org/10.3390/unknown"):
            with self.assertRaises((ValueError, TaskError)):
                route(url)

    def test_download_control_and_nested_asset(self):
        def api(target):
            return "https://www.mdpi.com/api/articles/single/download-from-url?" + urlencode({"url": target})
        for url in (LANDING + "/pdf", CDN, api(CDN)):
            self.assertTrue(mdpi.matches_pdf(url, LANDING))
        for url in (LANDING + "/pdf/another", api(CDN.replace("00216", "00217")),
                    api(CDN.replace("mdpi-res.com", "mdpi-res.com.invalid")), api("https://other.example/file"),
                    api(CDN) + "&url=another", CDN.replace("-18-", "-19-")):
            self.assertFalse(mdpi.matches_pdf(url, LANDING))

    def test_verify_identity_and_prefix(self):
        mdpi.verify(DATA, DOI, TITLE)
        for body in (b"<!doctype html>", paper("Wrong title DOI: " + DOI),
                     paper(TITLE + " DOI: " + DOI + "1"), paper(TITLE + " DOI: 10.3390/s23010001")):
            with self.assertRaises(TaskError):
                mdpi.verify(body, DOI, TITLE)

    def test_old_archive_resume_preserves_verified_download(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = "https://doi.org/10.3390/mi14061207"
            src = root / "task-plan.json"
            src.write_text(json.dumps(dict(version=2, results=[dict(index=1, publisher="Trusted PDF", url=old,
                                                                   part=1, status="pending")])), "utf8")
            record = prepare(src, root, Permissions(root / "center"), resume=True)["results"][0]
            self.assertEqual(route(record["url"])[0], "Trusted PDF")
            self.assertEqual(route(old)[0], "MDPI")
            pdf = root / "already.pdf"
            pdf.write_bytes(DATA)
            report = dict(publisher="Trusted PDF", results=[dict(url=old, path=str(pdf), status="ok",
                          metrics=dict(pdf_sha256=hashlib.sha256(DATA).hexdigest()))])
            self.assertIn(1, reusable_items(report, [record["url"]], root))


class MDPIBrowser(unittest.TestCase):
    def test_precondition_is_reported_without_waiting_for_pdf_timeout(self):
        endpoint = "https://www.mdpi.com/api/articles/single/download"
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            ctx = browser.new_context()
            page = ctx.new_page()
            page.route(endpoint, lambda r: r.fulfill(status=428, body="precondition"))
            page.route(LANDING, lambda r: r.fulfill(content_type="text/html",
                       body='<button onclick="fetch(\'/api/articles/single/download\')">PDF</button>'))
            page.goto(LANDING)
            with self.assertRaises(TaskError) as raised:
                wait_for_pdf_response(page, page.locator("button"), "MDPI", lambda _: False,
                                      lambda u: u == endpoint, None, timeout_ms=3000)
            self.assertEqual(raised.exception.code, "mdpi_precondition")
            browser.close()

    def test_browser_delivery_metadata_preflight_cleanup_and_stops(self):
        html = (f'<meta name="citation_title" content="{TITLE}"><meta name="citation_doi" content="{DOI}">'
                f'<meta name="citation_pdf_url" content="{LANDING}/pdf">'
                f'<a href="{LANDING}/pdf">Download PDF</a>')
        with TemporaryDirectory() as tmp, sync_playwright() as pw:
            root = Path(tmp)
            browser = pw.chromium.launch()
            ctx = browser.new_context()
            ctx.route("**/*", lambda r: r.fulfill(status=200, content_type="text/html", body=html))
            page = ctx.new_page()
            def run(**kwargs):
                return process_article(ctx, LANDING, root, lambda: False, None, page=page, **kwargs)
            with patch("nature_downloader.mdpi.read_native_pdf_retrying", return_value=DATA) as download:
                self.assertIsNone(run(check_only=True))
                with self.assertRaises(TaskError):
                    run(expected_doi="10.3390/s23010001")
                download.assert_not_called()
                metrics = {}
                self.assertEqual(run(metrics=metrics).read_bytes(), DATA)
                self.assertEqual(metrics["source"], "MDPI")
                self.assertEqual(page.url, "about:blank")
                for exc in (RateLimited("limit"), AccessStopped("denial")):
                    download.side_effect = exc
                    with patch("nature_downloader.pmc.open_entry") as lookup, self.assertRaises(type(exc)):
                        run()
                    lookup.assert_not_called()
                condition = TaskError("428")
                condition.code = "mdpi_precondition"
                download.side_effect = condition
                with patch("nature_downloader.pmc.open_entry", return_value=None), self.assertRaises(TaskError):
                    run()
                with patch("nature_downloader.pmc.open_entry", return_value=("record", "asset", "title")), \
                     patch.object(trusted_pdf, "deliver", return_value=root / "archive.pdf") as archived:
                    self.assertEqual(run(), root / "archive.pdf")
                    self.assertEqual(archived.call_args.args[3], DOI)
                download.reset_mock()
                html = html.replace("/pdf", "/wrong/pdf")
                with self.assertRaises(TaskError):
                    run()
                download.assert_not_called()
                self.assertEqual(len(ctx.pages), 1)
                self.assertEqual(page.url, "about:blank")
            browser.close()
