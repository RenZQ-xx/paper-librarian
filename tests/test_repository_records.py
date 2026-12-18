"""Regression checks for a thesis handle and a proceedings DOI in an arXiv list."""
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from nature_downloader import trusted_pdf as trusted
from nature_downloader.browser import BrowserVerificationRequired, RateLimited
from nature_downloader.planner import plan, route
from nature_downloader.resolver import TaskError
from tests.test_sciencedirect_bulk import paper


AMS = "10.1090/conm/305/05220"
TITLE = "Improved two-party and multi-party purification protocols"
PREPRINT = "https://arxiv.org/abs/quant-ph/0003099v1"
THESIS = trusted.MIT_THESIS


class RepositoryRecords(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def rows(self, *rows):
        file = self.root / "rows.json"
        file.write_text(json.dumps(rows), "utf8")
        return plan(file)["results"]

    def test_verified_edition_only_for_explicit_arxiv_record(self):
        ref = dict(title=TITLE, journal="arXiv: Quantum Physics", year=2000, doi=AMS)
        a, b = self.rows(ref, dict(title=TITLE, url=PREPRINT))
        self.assertEqual((a["status"], a["url"], b["status"]), ("pending", PREPRINT, "duplicate"))
        self.assertEqual(a["original_url"], "https://doi.org/" + AMS)
        for change in (dict(title="A different paper"), dict(journal="AMS"), dict(journal=""),
                       dict(year=2002), dict(doi=AMS + "1"), dict(doi=AMS + " 10.9999/conflict")):
            self.assertEqual(self.rows({**ref, **change})[0]["status"], "held")
        (self.root / "wrong.pdf").write_bytes(paper("arXiv:quant-ph/0003099v2 21 Mar 2000 " + TITLE))
        self.assertEqual(self.rows(dict(ref, pdf="wrong.pdf"))[0]["status"], "held")

    def test_mit_handle_and_thesis_resolve_to_one_registered_file(self):
        record = dict(title=THESIS.title, journal="DSpace@MIT", year=2007)
        a, b = self.rows(record, dict(url=THESIS.aliases[1]))
        self.assertEqual((a["url"], a["publisher"], b["status"]), (THESIS.url, "Trusted PDF", "duplicate"))
        for change in (dict(year=2008), dict(journal="MIT Press"), dict(title="Different thesis")):
            self.assertEqual(self.rows({**record, **change})[0]["status"], "held")
        with self.assertRaises((TaskError, ValueError)):
            route(THESIS.url + "?token=x")

    def test_verified_local_copy_avoids_network_and_never_accepts_damaged_file(self):
        data = paper(THESIS.title)
        doc = replace(THESIS, digest=sha256(data).hexdigest(), pages=1)
        path = self.root / "data" / "trusted-pdf" / (doc.key + ".pdf")
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        with patch("nature_downloader.paths.USER_HOME", self.root), \
                patch.object(trusted, "MIT_THESIS", doc), patch.object(trusted, "DOCUMENTS", (doc,)), \
                patch.object(trusted, "_mit_thesis", return_value=data) as network:
            metrics = {}
            self.assertEqual(trusted.deliver(Mock(), doc.url, self.root, None, metrics, False, None).read_bytes(), data)
            self.assertIn("local", metrics["source"])
            network.assert_not_called()
            path.write_bytes(paper("Other"))
            trusted.deliver(Mock(), doc.url, self.root, None, {}, False, None)
            network.assert_called_once()

    def test_official_control_delivery_and_challenge(self):
        cdn = ("https://cf003.cdn.4science.cloud/4s-assetstore-prod--mit--dspace/"
               "1978560027583840694249528852828924262?temporary=1")
        data = paper(THESIS.title)
        html = f'<h1>{THESIS.title}</h1><a href="{THESIS.url}">Download</a>'
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            context = browser.new_context()
            context._native_pdf_batch = True
            page = context.new_page()

            def serve(r):
                if r.request.url == THESIS.aliases[0]:
                    r.fulfill(content_type="text/html", body=html)
                elif r.request.url == THESIS.url:
                    if status == 200:
                        r.fulfill(content_type="application/pdf",
                                  headers={"Content-Disposition": "attachment"}, body=data)
                    else:
                        r.fulfill(status=status, content_type="text/html", body="Verification")
                else:
                    r.abort()

            context.route("**/*", serve)
            for status, error in ((405, BrowserVerificationRequired), (429, RateLimited)):
                with self.assertRaises(error):
                    trusted._mit_thesis(page, THESIS, None, {})
            with patch("nature_downloader.pdf_viewer.read_native_pdf_download") as read:
                trusted._mit_thesis(page, THESIS, None, {})
                matches = read.call_args.kwargs["matches_pdf"]
                self.assertTrue(matches(cdn))
                self.assertFalse(matches(cdn.replace("cdn.", "other.")))
                self.assertFalse(matches(cdn.replace("4262?", "4263?")))
            status = 200
            self.assertEqual(trusted._mit_thesis(page, THESIS, None, {}), data)
            browser.close()
