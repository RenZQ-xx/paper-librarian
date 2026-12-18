import csv
import json
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from nature_downloader.jobs import prepare
from nature_downloader.permissions import Permissions
from nature_downloader.planner import plan
from tests.test_sciencedirect_bulk import paper


TITLE = "Information measures for synthetic networks"
DOI = "10.1103/PhysRevA.77.052319"
ALT = "10.1038/nature01939"
URL = "https://doi.org/" + DOI.lower()


def result(*dois):
    items = [dict(type="journal-article", title=[TITLE], DOI=doi,
                  published={"date-parts": [[2020]]}, author=[{"family": "Example"}],
                  **{"container-title": ["Synthetic Journal"]}) for doi in dois]
    return BytesIO(json.dumps({"message": {"items": items}}).encode())


class Completion(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.src = self.base / "input.json"
        self.downloads = self.base / "history"

    def rows(self, *records, online=False):
        self.src.write_text(json.dumps(records), "utf8")
        return plan(self.src, downloads=self.downloads, lookup_titles=online)["results"]

    def history(self, *items):
        file = self.downloads / "tasks" / "abc" / "multi-results.json"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(dict(results=items)), "utf8")

    def test_pdf_resume_and_export(self):
        (self.base / "item.pdf").write_bytes(paper(TITLE + " DOI: " + DOI))
        self.src.write_text(json.dumps([{"题名": TITLE, "本地 PDF": "item.pdf"}]), "utf8")
        center, dest = Permissions(self.base / "home"), self.base / "job"
        with patch("nature_downloader.identifiers.urlopen", side_effect=AssertionError):
            data = prepare(self.src, dest, center, lookup_titles=True)
            (self.base / "item.pdf").unlink()
            self.assertEqual(data, prepare(self.src, dest, center, resume=True, lookup_titles=True))
        self.assertEqual(data["completed_identifiers"], 1)
        with (dest / "任务清单.csv").open(encoding="utf-8-sig", newline="") as stream:
            row = next(csv.DictReader(stream))
            self.assertEqual(row["论文链接"], URL)
            self.assertIn("PDF", row["补全来源"])
            self.assertNotIn("item.pdf", str(row))

    def test_pdf_mismatch_conflicting_ids_and_private_paths(self):
        path = self.base / "test.pdf"
        path.write_bytes(paper("A very different publication DOI: " + DOI))
        row, = self.rows(dict(title=TITLE, pdf=path.name))
        self.assertEqual((row["status"], row["candidate_url"]), ("held", URL))
        path.write_bytes(paper(TITLE + " DOI: " + DOI + " DOI: " + ALT))
        self.assertEqual(self.rows(dict(title=TITLE, pdf=path.name))[0]["status"], "held")
        with patch("pypdf.PdfReader") as reader:
            self.rows(*(dict(title=TITLE, pdf=name) for name in
                        ("../test.pdf", "//server/share/test.pdf", str(self.base.parent / "test.pdf"))))
            reader.assert_not_called()

    def test_arxiv_versions_preserved_and_no_substitution(self):
        for v in (1, 3):
            (self.base / f"{v}.pdf").write_bytes(paper(
                f"arXiv:2501.12345v{v} [quant-ph] 2 Jan 2025 {TITLE} Part {v}"))
        first, second, explicit, published = self.rows(
            dict(title=TITLE+" Part 1", pdf="1.pdf"),
            dict(title=TITLE+" Part 3", pdf="3.pdf", arxiv="2501.12345"),
            dict(title=TITLE+" Part 2", pdf="3.pdf", arxiv="2501.12345v2"),
            dict(title=TITLE+" Part 1", pdf="1.pdf", journal="Synthetic Journal"))
        self.assertTrue(first["url"].endswith("v1") and second["url"].endswith("v3"))
        self.assertTrue(explicit["url"].endswith("v2"))
        self.assertEqual(published["status"], "held")
        self.assertIn("预印本", published["identifier_reason"])

    def test_success_history_and_conflict_rules(self):
        good = dict(title=TITLE, url=URL, status="ok")
        self.history(good, dict(good, url=URL+"?token=secret"), dict(good, status="error", url=ALT))
        matched, duplicate = self.rows(TITLE, dict(title=TITLE, doi=DOI))
        self.assertEqual(matched["url"], URL)
        self.assertEqual(duplicate["status"], "duplicate")
        self.history(good, dict(good, url="https://doi.org/"+ALT))
        held, = self.rows(TITLE)
        self.assertEqual(held["status"], "held")
        self.assertIn("多个", held["identifier_reason"])

    @patch("nature_downloader.identifiers.urlopen")
    def test_crossref_offline_metadata_and_cache(self, query):
        self.rows(TITLE)
        query.assert_not_called()
        query.return_value = result(DOI)
        hit, year, venue, author = self.rows(
            f"(2020) {TITLE} — A. Example · Synthetic Journal",
            dict(title=TITLE, year=2010), dict(title=TITLE, journal="Other Journal"),
            dict(title=TITLE, author="Other, E."), online=True)
        self.assertEqual(hit["url"], URL)
        self.assertTrue(all(row["status"] == "held" for row in (year, venue, author)))
        self.assertEqual(venue["candidate_url"], URL)
        self.assertFalse(venue["url"])
        query.assert_called_once()
        self.assertEqual(parse_qs(urlsplit(query.call_args.args[0].full_url).query),
                         {"query.title": [TITLE], "rows": ["10"]})

    @patch("nature_downloader.identifiers.urlopen")
    def test_cli_defaults_to_lookup_and_allows_offline(self, query):
        from nature_downloader.__main__ import main
        from contextlib import redirect_stdout
        from io import StringIO
        self.src.write_text(json.dumps([dict(title=TITLE, year=2020, author="Example")]), "utf8")
        query.return_value = result(DOI)
        for name, flags in [("offline", ["--no-lookup-titles"]), ("default", [])]:
            dest = self.base / name
            argv = ["download_paper.py", "--multi", "--plan-only", "--input-file", str(self.src),
                    "--output-dir", str(dest), *flags]
            with patch("sys.argv", argv), patch("nature_downloader.permissions.Permissions",
                    return_value=Permissions(self.base / "home")), redirect_stdout(StringIO()):
                self.assertEqual(main(agent=True), 0)
            row, = json.loads((dest / "task-plan.json").read_text("utf8"))["results"]
            self.assertEqual(row["url"], "" if flags else URL)
        query.assert_called_once()

    @patch("nature_downloader.identifiers.urlopen")
    def test_query_only_title_from_references(self, query):
        query.side_effect = [result(DOI), result()]
        rows = self.rows(
            f'[1] A. Example and B. Other, “{TITLE},” Synth. Journal 2, 44 (2020).',
            f'[2] Example, A., Other, B. & Third, C. {TITLE}. Synthetic Journal 2, 44 (2020).',
            f'[3] Example A, Other B (2020a) {TITLE}. Synthetic Journal 2(1):44–50',
            f'[4] A. Example, B. Other, {TITLE}, Synthetic Journal 2 (1) (2020) 44.',
            '[5] A. Example, Synthetic Journal 2, 44 (2020).',
            f'[6] A. Example, “{TITLE},” Synthetic Journal 2, 44 (2021).',
            online=True)
        self.assertEqual([r["status"] for r in rows], ["pending"] + ["duplicate"]*3 + ["held"]*2)
        self.assertEqual(rows[0]["url"], URL)
        title, untitled = [parse_qs(urlsplit(call.args[0].full_url).query) for call in query.call_args_list]
        self.assertEqual(title["query.title"], [TITLE])
        self.assertEqual(untitled["query.bibliographic"], ["Example Synthetic Journal 2020 2 44"])

    def test_group_headers_do_not_become_reference_links(self):
        self.src = self.base / "refs.txt"
        header = "Example et al. (2020)  ·  1 条\nSource paper\nJournal  ·  https://doi.org/" + ALT
        self.src.write_text(f"{header}\n[1] {TITLE}\n{header}\n[1] {DOI}", "utf8")
        rows = plan(self.src, lookup_titles=False)["results"]
        self.assertEqual([r["url"].lower() for r in rows], ["", URL])

    def test_structured_titles_before_numbered_citations_stay_separate(self):
        self.src = self.base / "refs.txt"
        self.src.write_text(f"(2020) {TITLE} — Example · Journal\n"
                            "（2021）Second title — Other · Journal\n"
                            f"[1] {DOI}\n[2] {ALT}", "utf8")
        rows = plan(self.src, lookup_titles=False)["results"]
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["title"] for r in rows[:2]], [TITLE, "Second title"])

    @patch("nature_downloader.identifiers.urlopen")
    def test_arxiv_only_for_explicit_source(self, query):
        xml = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
            <title>{TITLE}</title><id>http://arxiv.org/abs/quant-ph/0101234v2</id>
            <published>2001-02-03</published><author><name>A. Example</name></author>
            </entry></feed>"""
        query.return_value = BytesIO(xml.encode())
        matched, mismatch = self.rows(dict(title=TITLE, journal="arXiv", author="A. Example"),
                                      dict(title=TITLE, journal="arXiv", year="2002"), online=True)
        self.assertEqual(matched["url"], "https://arxiv.org/abs/quant-ph/0101234v2")
        self.assertEqual(mismatch["status"], "held")
        query.assert_called_once()
        self.assertEqual(urlsplit(query.call_args.args[0].full_url).hostname, "export.arxiv.org")

    @patch("nature_downloader.identifiers.urlopen")
    def test_preserve_identifiers_and_skip_paths(self, query):
        a, b, c, *rest = self.rows(dict(title=TITLE, doi=DOI), dict(title="Different article", doi=DOI),
                                   dict(title=TITLE, doi="10.9999/abc"), "a@example.org private contact",
                                   r"C:\private\papers.pdf", dict(title=TITLE, doi="invalid"),
                                   dict(title=TITLE, doi=DOI+" "+ALT), online=True)
        query.assert_not_called()
        self.assertEqual([a["code"], b["code"], c["code"]],
                         ["identifier_conflict", "identifier_conflict", "unsupported"])
        self.assertTrue(all(r["status"] == "held" for r in rest))

    @patch("nature_downloader.identifiers.urlopen")
    def test_ambiguous_unsupported_or_limited(self, query):
        query.return_value = result(DOI, ALT)
        self.assertIn("多个", self.rows(TITLE, online=True)[0]["identifier_reason"])
        query.return_value = result("10.9999/abc")
        self.assertEqual(self.rows(TITLE, online=True)[0]["code"], "unsupported")
        query.reset_mock()
        query.side_effect = HTTPError("https://api.crossref.org", 429, "limited", {}, None)
        rows = self.rows(TITLE, TITLE+" sequel", DOI, online=True)
        query.assert_called_once()
        self.assertEqual([r["status"] for r in rows], ["held", "held", "pending"])
