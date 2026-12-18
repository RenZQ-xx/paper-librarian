from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from nature_downloader import trusted_pdf as trusted
from nature_downloader.planner import plan, route
from nature_downloader.resolver import TaskError, resolve_input
from nature_downloader.workflow import process_article
from tests.test_sciencedirect_bulk import paper


class TrustedPDF(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = paper("Testing the trusted publication DOI: 10.9999/abc")
        self.doc = trusted.Document("example", "Example", "https://example.org/open/a.pdf",
                                    sha256(self.data).hexdigest(), "Testing the trusted publication",
                                    1, "10.9999/abc")

    def test_published_urls_and_doi_aliases_have_one_identity(self):
        for doc in trusted.DOCUMENTS:
            for url in [doc.canonical, doc.url, *doc.aliases]:
                self.assertEqual(route(url), (trusted.PUBLISHER, doc.canonical))
        first = trusted.DOCUMENTS[0]
        source = self.root / "records.txt"
        source.write_text(first.url + "\n" + first.doi + "\nhttps://example.org/a.pdf", "utf8")
        data = plan(source)
        self.assertEqual([r["status"] for r in data["results"]], ["pending", "duplicate", "held"])
        self.assertEqual(data["results"][0]["route"], "public")

    def test_unknown_paths_queries_and_hosts_are_never_requested(self):
        doc = trusted.DOCUMENTS[0]
        for url in (doc.url + "x", doc.url + "?key=s", doc.url + "#next",
                    doc.url.replace(".cz/", ".cz.invalid/"), doc.url.replace("https://", "https://me@"),
                    "https://wscg.zcu.cz/QC-2025/papers-CSRN/Other.pdf"):
            self.assertIsNone(trusted.lookup(url))
            with self.assertRaises(TaskError):
                resolve_input(url)

    def test_explicit_doi_is_not_replaced_by_different_file(self):
        source = self.root / "references.csv"
        source.write_text("doi,url\n10.9999/other," + trusted.DOCUMENTS[0].url, "utf8")
        self.assertEqual(plan(source)["results"][0]["code"], "ambiguous")

    def test_thesis_needs_repository_and_year(self):
        row = dict(title="Adaptive protocols for the quantum depolarizing channel", journal="DSpace@MIT", year="2007")
        self.assertTrue(trusted.thesis_record(row).startswith("https://dspace.mit.edu/"))
        for invalid in (dict(row, journal="Other"), dict(row, year="1990"), dict(row, title="Other")):
            self.assertIsNone(trusted.thesis_record(invalid))

    def test_digest_title_pages_and_doi_are_independent(self):
        self.doc.verify(self.data)
        for doc in (replace(self.doc, digest="f"*64), replace(self.doc, title="Other"),
                    replace(self.doc, pages=4), replace(self.doc, doi="10.9999/ab")):
            with self.assertRaises(TaskError):
                doc.verify(self.data)

    def test_preflight_and_atomic_delivery(self):
        ctx, page = Mock(), Mock()
        ctx.pages = [page]
        with patch.object(trusted, "DOCUMENTS", (self.doc,)), \
             patch("nature_downloader.workflow.close_task_tabs", return_value=0) as cleanup, \
             patch("nature_downloader.downloader.request_pdf", return_value=self.data) as get:
            def run(**options):
                return process_article(ctx, self.doc.canonical, self.root, lambda: False,
                                       None, page=page, **options)
            run(check_only=True)
            with self.assertRaises(TaskError):
                run(expected_doi="10.9999/wrong")
            get.assert_not_called()
            metrics = {}
            path = run(metrics=metrics)
            self.assertEqual(metrics["pdf_sha256"], self.doc.digest)
            self.assertEqual(metrics["source_url"], self.doc.url)
            self.assertEqual(get.call_args.kwargs["max_redirects"], 0)
            get.return_value = paper("Unrelated publication")
            with self.assertRaises(TaskError):
                run()
            self.assertEqual(path.read_bytes(), self.data)
            self.assertEqual(cleanup.call_count, 4)

    def test_general_pmc_version_license_identity_and_digest(self):
        from hashlib import md5
        key = "PMC123456.2/PMC123456.2"
        url = "https://pmc-oa-opendata.s3.amazonaws.com/" + key + ".pdf"
        self.assertEqual(route(url), (trusted.PUBLISHER, url))
        self.assertIsNone(trusted.lookup(url.replace(".2.pdf", ".1.pdf")))
        page = Mock()
        response = page.context.request.get.return_value
        response.status, response.headers = 200, {}
        record = dict(pmcid="PMC123456", version=2, title=self.doc.title, doi=self.doc.doi,
                      is_pmc_openaccess=True, is_manuscript=False, is_retracted=False, license_code="CC BY",
                      pdf_url=f"s3://pmc-oa-opendata/{key}.pdf?md5=" + md5(self.data, usedforsecurity=False).hexdigest())
        def run():
            return trusted.deliver(page, url, self.root, None, {}, False, None)
        with patch("nature_downloader.downloader.request_pdf", return_value=self.data) as fetch:
            for mismatch in (dict(is_manuscript=True), dict(is_retracted=True), dict(license_code="unknown"),
                             dict(version=1), dict(pdf_url="s3://other/file.pdf"), dict(is_pmc_openaccess=False)):
                response.json.return_value = dict(record, **mismatch)
                with self.assertRaises(TaskError):
                    run()
            fetch.assert_not_called()
            response.json.return_value = record
            self.assertEqual(run().read_bytes(), self.data)
            self.assertEqual(fetch.call_args.kwargs["max_redirects"], 0)
            fetch.return_value = self.data + b"extra"
            with self.assertRaises(TaskError):
                run()
