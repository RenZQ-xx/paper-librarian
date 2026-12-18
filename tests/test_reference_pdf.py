"""Synthetic bibliographies, no publisher, browser or user profile."""
import json
from io import BytesIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from pypdf import PdfWriter
from pypdf.annotations import Link

from nature_downloader.planner import plan
from nature_downloader.resolver import TaskError


DOI = "10.1038/example"
ALT = "10.1103/physreva.77.052319"
UNTITLED = "A. Example and B. Other, J. Test Phys. 42, 123 (2020)."


def response(*dois, **changes):
    items = []
    for doi in dois:
        item = {"DOI": doi, "type": "journal-article", "author": [{"family": "Example"}],
                "volume": "42", "page": "123-127", "container-title": ["Journal of Test Physics"],
                "published": {"date-parts": [[2020]]}}
        item.update(changes)
        items.append(item)
    return BytesIO(json.dumps({"message": {"items": items}}).encode())


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.fetch = patch("nature_downloader.identifiers.urlopen").start()
        self.addCleanup(patch.stopall)

    def rows(self, *items, online=True):
        source = self.root/"list.json"
        source.write_text(json.dumps(items), "utf8")
        return plan(source, lookup_titles=online)["results"]

    def test_untitled_citation_and_structured_data_share_query(self):
        self.fetch.return_value = response(DOI)
        first, second = self.rows(UNTITLED, {"作者":"Example", "刊名":"J. Test Phys.", "卷号":42,
                                            "页码":"123–127", "年份":2020})
        self.assertEqual(first["url"], "https://doi.org/"+DOI)
        self.assertEqual(second["status"], "duplicate")
        self.fetch.assert_called_once()
        query = parse_qs(urlsplit(self.fetch.call_args.args[0].full_url).query)
        self.assertEqual(query["query.bibliographic"], ["Example J. Test Phys. 2020 42 123"])
        self.assertNotIn("query.title", query)

    def test_matches_article_number_and_rejects_mismatches(self):
        self.fetch.return_value = response(ALT, **{"article-number": "123", "page": ""})
        self.assertEqual(self.rows(UNTITLED)[0]["status"], "pending")
        for change in (dict(volume="43"), dict(page="124"), dict(author=[{"family":"Other"}]),
                       {"container-title":["Journal of Other Physics"]}, {"published":{"date-parts":[[2019]]}}):
            self.fetch.return_value = response(ALT, **change)
            self.assertEqual(self.rows(UNTITLED)[0]["status"], "held")
        self.fetch.return_value = response(ALT, DOI)
        self.assertIn("多个", self.rows(UNTITLED)[0]["identifier_reason"])

    def test_untitled_ris_record(self):
        self.fetch.return_value = response(DOI)
        src = self.root/"source.ris"
        src.write_text("TY  - JOUR\nAU  - Example, A.\nJO  - Journal of Test Physics\n"
                       "VL  - 42\nSP  - 123\nPY  - 2020\nER  -\n", "utf8")
        row, = plan(src, lookup_titles=True)["results"]
        self.assertEqual(row["url"], "https://doi.org/"+DOI)

    def test_no_request_for_incomplete_private_or_offline(self):
        self.rows(UNTITLED, online=False)
        fields = dict(author="Example", journal="Journal", year=2020, volume=42)
        self.rows(fields, dict(fields, page="123", author="user@example.org"),
                  dict(fields, page="123", journal="arXiv"), UNTITLED+" "+DOI)
        self.fetch.assert_not_called()

    def pdf(self, pages, links):
        """Layout rows use top-left coordinates. Link rectangles use PDF coordinates."""
        source = self.root/"input.pdf"
        writer = PdfWriter()
        xml = ["<doc>"]
        for rows in pages:
            writer.add_blank_page(width=600, height=800)
            xml.append('<page width="600" height="800">')
            for x, y, text in rows:
                xml.append(f'<line xMin="{x}" yMin="{y}" xMax="{x+220}" yMax="{y+8}">'
                           f'<word>{text}</word></line>')
            xml.append("</page>")
        for n, x, y, uri in links:
            writer.add_annotation(page_number=n, annotation=Link(
                rect=(x, 800-y-8, x+40, 800-y), url=uri))
        writer.write(source)
        patch("nature_downloader.reference_pdf.shutil.which", return_value="pdftotext").start()
        proc = patch("nature_downloader.reference_pdf.subprocess.run").start()
        proc.return_value.stdout = ("".join(xml)+"</doc>").encode()
        return source

    def test_columns_page_break_and_body_link_isolation(self):
        src = self.pdf([[(40, 100, "Text body"), (40, 200, "References"), (40, 220, "[1] "+UNTITLED),
                         (320, 90, "[2] A. Example, A second synthetic work")],
                        [(40, 80, "with continuation."), (40, 100, "[3] "+UNTITLED)]],
                       [(0, 60, 100, "https://doi.org/"+ALT), (0, 65, 220, "https://doi.org/"+DOI),
                        (1, 50, 80, "http://dx.doi.org/"+ALT),
                        (1, 50, 100, "https://unrelated.example/?url=https://doi.org/"+DOI)])
        first, second, third = plan(src)["results"]
        self.assertEqual(first["url"], "https://doi.org/"+DOI)
        self.assertIn("内嵌", first["identifier_source"])
        self.assertEqual(second["url"], "https://doi.org/"+ALT)
        self.assertEqual(third["reference_page"], 2)
        self.assertEqual(third["status"], "held")
        self.fetch.assert_not_called()

    def test_conflict_and_legacy_doi(self):
        src = self.pdf([[(40, 100, "References"), (40, 120, "1. "+UNTITLED),
                         (40, 140, "2. "+UNTITLED)]],
                       [(0, 45, 120, "https://doi.org/"+DOI), (0, 100, 120, "https://doi.org/"+ALT),
                        (0, 50, 140, "https://doi.org/10.1002/test<123>suffix")])
        a, b = plan(src, lookup_titles=True)["results"]
        self.assertEqual((a["code"], a["status"]), ("ambiguous", "held"))
        self.assertIn("%3C123%3E", b["url"])
        self.fetch.assert_not_called()

    def test_multiple_pdf_sources_and_unnumbered_entries(self):
        src = self.pdf([[(40, 120, "Bibliography"), (40, 140, "Example A (2010) First paper."),
                         (65, 151, "J Test 1:2"), (40, 170, "Other B (2012) Second paper. J Test 2:3"),
                         (40, 190, "Publisher's Note")]], [])
        manifest = self.root/"inputs.json"
        manifest.write_text(json.dumps(dict(reference_pdfs=[src.name, src.name])), "utf8")
        rows = plan(manifest)["results"]
        self.assertEqual([row["ref"] for row in rows], ["1-1","1-2","2-1","2-2"])
        self.assertNotIn("Publisher", str(rows))
        manifest.write_text(json.dumps(dict(reference_pdfs=["../outside.pdf"])), "utf8")
        with self.assertRaises(TaskError):
            plan(manifest)

    def test_numbering_gap_stops_instead_of_merging(self):
        src = self.pdf([[(40, 120, "References"), (40, 140, "1. "+UNTITLED), (40, 150, "3. "+UNTITLED)]], [])
        with self.assertRaisesRegex(TaskError, "编号不连续"):
            plan(src)

    def test_headingless_list_and_wrapped_word(self):
        src = self.pdf([[(40, 80, "The underlying measurement is described here."),
                         (40, 100, "1 A. Example, “An underlying measure-"),
                         (44, 110, "ment,” J. Test Phys. 42, 123 (2020)."),
                         (40, 120, "2 "+UNTITLED), (40, 130, "3 "+UNTITLED)]], [])
        rows = plan(src)["results"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["title"], "An underlying measurement")

    def test_manifest_blocks_external_files_and_malformed_inputs(self):
        manifest = self.root/"refs.json"
        for path in ("https://example.org/paper.pdf", "unrelated.txt", "/outside.pdf"):
            manifest.write_text(json.dumps(dict(reference_pdfs=[path])), "utf8")
            with self.assertRaises(TaskError):
                plan(manifest, lookup_titles=True)
        self.fetch.assert_not_called()

    def test_missing_layout_tool_has_an_actionable_error(self):
        with patch("nature_downloader.reference_pdf.shutil.which", return_value=None):
            with self.assertRaisesRegex(TaskError, "pdftotext"):
                plan(self.root/"source.pdf")
