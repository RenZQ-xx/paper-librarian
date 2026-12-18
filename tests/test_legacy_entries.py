import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader.aip import _official_pdf
from nature_downloader.article_routes import ArticleRoutes
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.multi import _plan
from nature_downloader.resolver import (
    TaskError, browser_publisher, elsevier_linkinghub_pii, identify_article,
    official_landing, resolve_input, sciencedirect_pii,
)
from nature_downloader.sciencedirect import _pdf_paths, _is_pdf_asset
from nature_downloader.sciencedirect_batch import load_articles
from nature_downloader.sciencedirect_bulk import save_bulk_delivery
from nature_downloader.sciencedirect_routes import ScienceDirectRoutes
from nature_downloader.workflow import process_article
from tests.test_sciencedirect_bulk import paper


PII = "0375960189909122"
SD = "https://www.sciencedirect.com/science/article/pii/" + PII
HUB = "https://linkinghub.elsevier.com/retrieve/pii/" + PII
DOI = "10.1016/0375-9601(89)90912-2"
OLD_SPRINGER = "http://link.springer.de/link/service/journals/10053/bibs/8001003/80010235.htm"
EPJD = "10.1007/s100530050087"


class LegacyEntries(unittest.TestCase):
    def test_reference_list_groups_before_browser_start(self):
        dois = ["10.1002/bltj.2212", "10.1238/Physica.Topical.076a00159",
                "10.1238/Physica.Topical.076a00127", DOI, "10.1238/Physica.Topical.076a00223",
                "10.1116/1.1412893", "10.1143/JJAP.31.L99", EPJD, "10.1238/Physica.Topical.076a00138"]
        with TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "input.txt"
            manifest.write_text("".join("https://doi.org/" + x + "\n" for x in dois))
            groups = _plan(manifest)
            self.assertEqual({k: len(v) for k, v in groups.items()}, {
                "IEEE Xplore": 1, "IOPscience": 5, "ScienceDirect": 1,
                "AIP Publishing": 1, "Springer Nature Link": 1})

    def test_bell_labs_migration_and_cache(self):
        src = "https://doi.org/10.1002/BLTJ.2212"
        target = "https://ieeexplore.ieee.org/document/6770546"
        self.assertEqual(browser_publisher(src), "IEEE Xplore")
        self.assertEqual(browser_publisher("https://doi.org/10.1002/adma.201604920"), "Wiley Online Library")
        with TemporaryDirectory() as tmp:
            routes = ArticleRoutes(Path(tmp) / "cache.json")
            routes.remember(src, target, doi="10.1002/bltj.2213")
            self.assertEqual(routes.destination(src), src)
            routes.remember(src, target + "?token=secret", doi="10.1002/bltj.2212")
            self.assertEqual(routes.destination(src), target)

    def test_legacy_sciencedirect_identity(self):
        self.assertEqual(elsevier_linkinghub_pii(HUB), PII)
        self.assertEqual(resolve_input(HUB), SD)
        article = identify_article(SD)
        self.assertTrue(article.matches(SD.replace("/pii/", "/abs/pii/")))
        self.assertEqual(_pdf_paths(article), tuple("/science/article/pii/" + PII + ext for ext in ("/pdfft", "/pdf")))
        asset = "https://pdf.sciencedirectassets.com/x/" + PII + "/main.pdf"
        self.assertTrue(_is_pdf_asset(asset, article))
        self.assertFalse(_is_pdf_asset(asset.replace(PII, "S" + PII), article))
        for bad in (PII[:-1], PII+"1", PII[:-1]+"Z", PII+"/pdf"):
            self.assertIsNone(sciencedirect_pii(SD.replace(PII, bad)))
        with TemporaryDirectory() as tmp:
            routes = ScienceDirectRoutes(Path(tmp) / "cache.json")
            src = "https://doi.org/" + DOI
            routes.remember(src, SD + "?signed=secret", doi=DOI)
            self.assertEqual(routes.destination(src), SD)

    def test_legacy_bulk_requires_string_and_matching_content(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, meta = root/"urls.txt", root/"manifest.json"
            source.write_text("https://doi.org/"+DOI)
            row = dict(doi=DOI, title="Quality-factor and nonlinear properties", pii=PII)
            meta.write_text(json.dumps([row]))
            articles = load_articles(source, meta)
            self.assertEqual(articles[0]["article_url"], SD)
            self.assertEqual(save_bulk_delivery(paper("unrelated"), articles, root)["downloaded"], 0)
            self.assertEqual(save_bulk_delivery(paper(DOI), articles, root)["downloaded"], 1)
            meta.write_text(json.dumps([dict(row, pii=1234567890123456)]))
            with self.assertRaises(TaskError):
                load_articles(source, meta)

    def test_legacy_springer_public_landing(self):
        for source in [OLD_SPRINGER, "https://doi.org/"+EPJD, "https://link.springer.com/"+EPJD,
                       "https://link.springer.com/article/"+EPJD]:
            self.assertEqual(resolve_input(source), "https://doi.org/10.1007/PL00021556")
            self.assertEqual(official_landing(resolve_input(source)), "https://link.springer.com/article/10.1007/PL00021556")
        with self.assertRaises(TaskError):
            resolve_input(OLD_SPRINGER.replace("80010235", "80010236"))
        with self.assertRaises(TaskError):
            resolve_input(OLD_SPRINGER.replace(".de/", ".de.example.org/"))
        self.assertEqual(official_landing(resolve_input("http://link.springer.com/10.1007/BF01135867")),
                         "https://link.springer.com/article/10.1007/BF01135867")

    def test_avs_pdf_must_match_article(self):
        article = identify_article("https://pubs.aip.org/jvb/article/19/6/2749/1073800/High-Q")
        doi = "10.1116/1.1412893"
        href = "/jvb/article-pdf/doi/" + doi + "/123/paper.pdf"
        self.assertEqual(_official_pdf(article, [doi], href), "https://pubs.aip.org"+href)
        self.assertIsNone(_official_pdf(article, [doi], href.replace("1412893", "1412894")))
        self.assertIsNone(_official_pdf(article, [doi], "https://example.org"+href))

    def test_other_japanese_journals_do_not_inherit_jjap_routing(self):
        for doi in ("10.1143/JPSJ.70.123", "10.1238/other.1", "10.1116/1.123.pdf"):
            self.assertIsNone(browser_publisher("https://doi.org/" + doi))

    def test_migrated_ieee_access_and_article_identity(self):
        source = "https://doi.org/10.1002/bltj.2212"
        target = "https://ieeexplore.ieee.org/document/6770546"
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            context = browser.new_context()
            requests = []
            def handle(route):
                url = route.request.url
                requests.append(url)
                route.fulfill(content_type="text/html", body=(
                        f'<div>DOI: <a href="{source}">10.1002/bltj.2212</a></div>'
                        '<button>Institutional Sign In</button>'
                        '<a href="javascript:void()" title="You do not have access to this PDF">PDF</a>'
                        '<a href="https://doi.org/10.1002/bltj.9999">Reference</a>'))
            context.route("**/*", handle)
            with patch("nature_downloader.workflow.visit", lambda page, *a, **kw: page.goto(target)), self.assertRaises(AuthenticationRequired):
                process_article(context, source, Path(tmp), lambda: False, None)
            with self.assertRaisesRegex(TaskError, "DOI"):
                process_article(context, target, Path(tmp), lambda: False, None, expected_doi="10.1002/bltj.9999")
            self.assertTrue(all(u in (source, target) for u in requests))
            self.assertEqual([p.url for p in context.pages], ["about:blank"])

    def test_legacy_browser_preflight_with_matching_and_mismatched_dois(self):
        cases = [
            (DOI, SD, SD + "/pdfft?token=fixture", "View PDF"),
            ("10.1116/1.1412893", "https://pubs.aip.org/jvb/article/19/6/2749/1073800/High-Q",
             "/jvb/article-pdf/doi/10.1116/1.1412893/123/paper.pdf", "PDF"),
            ("10.1143/JJAP.31.L99", "https://iopscience.iop.org/article/10.1143/JJAP.31.L99",
             "/article/10.1143/JJAP.31.L99/pdf", "PDF"),
            ("10.1238/Physica.Topical.076a00159", "https://iopscience.iop.org/article/10.1238/Physica.Topical.076a00159",
             "/article/10.1238/Physica.Topical.076a00159/pdf", "PDF"),
            ("10.1007/PL00021556", "https://link.springer.com/article/10.1007/PL00021556",
             "/content/pdf/10.1007/PL00021556.pdf", "Download PDF"),
        ]
        with TemporaryDirectory() as tmp, sync_playwright() as pw, pw.chromium.launch() as browser:
            context = browser.new_context()
            context._paper_multi = True
            def handle(route):
                route.fulfill(content_type="text/html", body=(
                    f'<meta name="citation_doi" content="{reported}">'
                    f'<a href="{pdf}">{label}</a>'))
            context.route("**/*", handle)
            for doi, target, pdf, label in cases:
                with self.subTest(doi=doi), patch("nature_downloader.workflow.visit", lambda page, *a, **kw: page.goto(target)):
                    url = resolve_input(OLD_SPRINGER if doi.startswith("10.1007/") else "https://doi.org/"+doi)
                    metrics = {}
                    reported = doi
                    process_article(context, url, Path(tmp), lambda: False, None, metrics=metrics, check_only=True)
                    self.assertEqual(metrics["article_doi"], doi.lower())
                    reported = doi + "0"
                    with self.assertRaisesRegex(TaskError, "DOI"):
                        process_article(context, url, Path(tmp), lambda: False, None, check_only=True)
                    self.assertEqual([p.url for p in context.pages], ["about:blank"])
