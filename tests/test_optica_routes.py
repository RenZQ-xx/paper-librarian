import json
import unittest
from contextlib import nullcontext, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import sync_playwright
from pypdf import PdfWriter

from nature_downloader.batch import run_batch
from nature_downloader.optica_routes import OpticaRoutes
from nature_downloader.optica import _matches_pdf_entry
from nature_downloader.access import Access, detect_access
from nature_downloader.optica import OpticaAdapter
from nature_downloader.resolver import identify_article


class OpticaRoutesTest(unittest.TestCase):
    def test_accepted_manuscript_notice_requires_login_for_published_article(self):
        url = "https://opg.optica.org/aop/abstract.cfm?uri=aop-12-4-1012"
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            page.route(url, lambda route: route.fulfill(content_type="text/html", body="""
                <button>LOGIN</button>
                <p>Access to this article is made available via <img alt="funding agency"> and is subject to OSA Publishing Terms of Use.</p>
                <a href="/aop/viewmedia.cfm?uri=aop-12-4-1012&seq=0&am=y">Get PDF</a>
                <a href="/aop/viewmedia.cfm?uri=aop-12-4-1012&seq=0">PDF Article</a>
            """))
            page.goto(url)
            adapter = OpticaAdapter()
            evidence = adapter.inspect(page, identify_article(url))
            self.assertEqual(detect_access(evidence), Access.NEEDS_AUTH)
            self.assertIsNone(evidence.pdf_button)
            page.locator("body").evaluate("e => e.insertAdjacentHTML('afterbegin','<p>Accessible</p>')")
            evidence = adapter.inspect(page, identify_article(url))
            self.assertEqual(detect_access(evidence), Access.AVAILABLE)
            self.assertEqual(evidence.pdf_button.inner_text(), "PDF Article")

    def test_original_pdf_entry_excludes_figures_supplements_and_compressed_variants(self):
        uri="ol-46-7-1632"
        base="https://opg.optica.org/ol/viewmedia.cfm?uri="+uri
        self.assertTrue(_matches_pdf_entry(base+"&seq=0",uri))
        self.assertTrue(_matches_pdf_entry(base+"&compressed=false",uri))
        for extra in ("&seq=1","&am=y","&figure=ol-46-7-1632-g001&imagetype=pdf","&compressed=true","&format=compressed"):
            self.assertFalse(_matches_pdf_entry(base+extra,uri))

    source = "https://doi.org/10.1364/OL.417851"

    def test_cleo_underscore_paper_number(self):
        page = "https://opg.optica.org/abstract.cfm?URI=CLEO_AT-2025-AA103_6"
        self.assertEqual(identify_article(page).id, "optica-cleo_at-2025-aa103_6")
        self.assertTrue(_matches_pdf_entry(page.replace("abstract", "viewmedia"), "cleo_at-2025-aa103_6"))

    article = "https://opg.optica.org/ol/abstract.cfm?uri=ol-46-7-1632"

    def test_legacy_fulltext_cache_uses_the_article_abstract_for_access_checks(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/'routes.json'
            path.write_text(json.dumps({'doi:10.1364/ol.417851':{
                'url':self.article.replace('/abstract.cfm','/fulltext.cfm'),
                'doi':'10.1364/ol.417851'}}),encoding='utf-8')
            self.assertEqual(OpticaRoutes(path).destination(self.source),self.article)

    def test_retains_article_uri_but_never_auth_query(self):
        with TemporaryDirectory() as temporary:
            path = Path(temporary)/"routes.json"
            routes=OpticaRoutes(path)
            routes.remember(self.source,self.article+"&session=secret#fragment",doi="10.1364/ol.417851")
            self.assertNotIn("secret",path.read_text())
            self.assertEqual(OpticaRoutes(path).destination(self.source),self.article)

    def test_doi_mismatch_and_other_host_cannot_be_cached(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/"routes.json"
            routes=OpticaRoutes(path)
            routes.remember(self.source,self.article,doi="10.1364/ol.443099")
            routes.remember(self.source,self.article.replace("opg.optica.org","example.test"),doi="10.1364/ol.417851")
            self.assertEqual(routes.destination(self.source),self.source)
            path.write_text(json.dumps({"doi:10.1364/ol.417851":{"url":self.article,"doi":"wrong"}}))
            self.assertEqual(OpticaRoutes(path).destination(self.source),self.source)

    def test_malformed_cache_falls_back_to_input(self):
        with TemporaryDirectory() as temporary:
            path=Path(temporary)/"routes.json"
            path.write_text("broken JSON")
            self.assertEqual(OpticaRoutes(path).destination(self.source),self.source)

    def test_conference_cache_preserves_the_published_paper_code(self):
        source = "https://doi.org/10.1364/ACPC.2015.ASu2A.114"
        abstract = "https://opg.optica.org/abstract.cfm?uri=ACPC-2015-ASu2A.114"
        self.assertEqual(identify_article(abstract).id, "optica-acpc-2015-asu2a.114")
        with TemporaryDirectory() as temporary:
            routes = OpticaRoutes(Path(temporary) / "routes.json")
            routes.remember(source, abstract + "&token=private", doi="10.1364/acpc.2015.asu2a.114")
            self.assertEqual(routes.destination(source), abstract)

    def test_ten_conference_papers_use_the_same_batch_and_original_pdf_delivery(self):
        uris = {f"qels-2008-QWE{index}": f"10.1364/QELS.2008.QWE{index}" for index in range(1, 11)}
        assets = {}
        for uri in uris:
            writer = PdfWriter()
            writer.add_blank_page(width=200, height=200)
            writer.add_metadata({"/Title": uri})
            buffer = BytesIO()
            writer.write(buffer)
            assets[uri.casefold()] = buffer.getvalue()

        def respond(route):
            parts = urlsplit(route.request.url)
            if parts.path == "/abstract.cfm":
                uri = parse_qs(parts.query)["uri"][0]
                route.fulfill(content_type="text/html", body=(
                    f'<meta name="citation_doi" content="{uris[uri]}">'
                    '<p>Open Access</p>'
                    f'<a href="/viewmedia.cfm?uri={uri}&seq=0&am=y">Get PDF</a>'
                    f'<a href="/viewmedia.cfm?uri={uri}&seq=0" target="_blank">PDF Article</a>'
                ))
            elif parts.path == "/viewmedia.cfm":
                self.assertNotIn("am", parse_qs(parts.query))
                uri = parse_qs(parts.query)["uri"][0].casefold()
                route.fulfill(body=assets[uri], headers={
                    "Content-Type": "application/pdf",
                    "Content-Disposition": f'attachment; filename="{uri}.pdf"',
                })
            else:
                route.fulfill(status=404)

        with TemporaryDirectory() as temporary, sync_playwright() as playwright:
            root = Path(temporary)
            manifest = root / "urls.txt"
            manifest.write_text(
                "\n".join(f"https://opg.optica.org/abstract.cfm?uri={uri}" for uri in uris),
                encoding="utf-8",
            )
            with playwright.chromium.launch_persistent_context(root / "profile", headless=False) as context:
                context.route("https://opg.optica.org/**", respond)
                with patch("nature_downloader.batch.browser_session", return_value=nullcontext(context)) as session:
                    with redirect_stdout(StringIO()):
                        code = run_batch(manifest, root / "pdf", None)
                session.assert_called_once_with(publisher="Optica Publishing Group")
                report = json.loads((root / "pdf" / "batch-results.json").read_text(encoding="utf-8"))
                self.assertEqual(code, 0, [(item["status"], item.get("code")) for item in report["results"]])
                self.assertEqual(report["new_downloads"], 10)
                for uri, result in zip(uris, report["results"], strict=True):
                    self.assertEqual(Path(result["path"]).read_bytes(), assets[uri.casefold()])
                self.assertTrue(all(tab.url == "about:blank" for tab in context.pages))
