from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader import royal
from nature_downloader.arxiv import ArxivWithdrawn
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.batch import execute_batch
from nature_downloader.batch_resume import reusable_items
from nature_downloader.jobs import explanation, version_label
from nature_downloader.planner import route
from nature_downloader.resolver import ROYAL, TaskError, resolve_input
from nature_downloader.workflow import process_article
from tests.test_workflow import make_pdf

DOI = "10.1098/rspa.2009.0202"
RS = "https://royalsocietypublishing.org"
ARTICLE = RS + "/rspa/article/465/2108/2537-2563/82877"
ENTRY = "https://doi.org/" + DOI
ARC = "https://arxiv.org/abs/2105.00418"
PREVIOUS = ARC + "v3"
HISTORY = """<div class="submission-history">
<a href="/abs/2105.00418v3">[v3]</a> submitted
<a href="/abs/2105.00418v4">[v4]</a> (withdrawn)</div>"""
NOTICE = '<span class="error">This paper has been withdrawn by the author.</span>'


class PublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ctx = self.browser.new_context()
        self.addCleanup(self.ctx.close)
        self.pages = {}
        self.visits = []
        def serve(request):
            url = request.request.url
            self.visits.append(url)
            value = self.pages.get(url)
            if isinstance(value, bytes):
                request.fulfill(body=value, content_type="application/pdf",
                                headers={"Content-Disposition": "attachment; filename=test.pdf"})
            elif value is not None:
                request.fulfill(body=value, content_type="text/html")
            else:
                request.fulfill(status=404)
        self.ctx.route("**/*", serve)

    def process(self, url, **kwargs):
        return process_article(self.ctx, url, self.root, lambda: False, None, **kwargs)

    def test_pmc_request_yields_to_other_shared_tabs(self):
        from threading import Event, get_ident
        from unittest.mock import Mock

        page = Mock()
        page.context._parallel_delivery = True
        yielded = Event()
        main_thread = get_ident()

        def wait(_):
            self.assertEqual(get_ident(), main_thread)
            yielded.set()
            return real_wait(5)

        def request(doi):
            self.assertNotEqual(get_ident(), main_thread)
            self.assertTrue(yielded.wait(2))
            return doi

        real_wait = self.ctx.new_page().wait_for_timeout
        page.wait_for_timeout.side_effect = wait
        self.assertEqual(royal._pmc_request(page, request, DOI), DOI)
        page.wait_for_timeout.assert_called()

    def test_routes(self):
        for url in [ENTRY, RS+"/doi/abs/"+DOI, RS+"/doi/full/"+DOI, ARTICLE,
                    "https://doi.org/10.1098/rsos.161025"]:
            self.assertEqual(route(url)[0], ROYAL)
        for url in [RS+"/doi/pdf/"+DOI, RS+".invalid/doi/"+DOI, RS+"/rspa/issue/465/2108"]:
            with self.assertRaises(TaskError):
                resolve_input(url)
        with self.assertRaises(ValueError):
            route("https://doi.org/10.1098/unsupported.12345")

    def test_withdrawn_not_generic_and_does_not_stop_history(self):
        self.pages[ARC] = NOTICE + HISTORY + '<a class="download-pdf" href="/pdf/2105.00418">PDF</a>'
        self.pages[PREVIOUS] = (NOTICE.replace("This paper", "A newer version of this paper") +
                                HISTORY + '<a class="download-pdf" href="/pdf/2105.00418v3">PDF</a>')
        self.pages[PREVIOUS.replace("/abs/", "/pdf/")] = make_pdf()
        _, _, report = execute_batch([ARC, PREVIOUS], self.root, None, context=self.ctx)
        current, old = report["results"]
        self.assertEqual(current["code"], "arxiv_withdrawn")
        self.assertNotIn(ARC.replace("/abs/", "/pdf/"), self.visits)
        self.assertEqual(current["metrics"]["history_url"], PREVIOUS)
        self.assertEqual(current["metrics"]["withdrawn_version"], "v4")
        self.assertEqual(old["status"], "ok")
        self.assertEqual(old["metrics"]["version"], "arxiv_history")
        self.assertIn("已撤回", version_label(old["metrics"]))
        self.assertEqual(reusable_items(report, [PREVIOUS], self.root)[1]["metrics"]["arxiv_version"], "v3")

    def test_withdrawn_first_version_and_unrelated_candidates(self):
        for content in [NOTICE, NOTICE + HISTORY.replace("2105.00418v3", "1105.00418v3")]:
            self.pages[ARC] = content
            metrics = {}
            with self.assertRaises(ArxivWithdrawn):
                self.process(ARC, metrics=metrics)
            self.assertNotIn("history_url", metrics)
            self.assertEqual([p.url for p in self.ctx.pages], ["about:blank"])
        self.assertFalse(list(self.root.glob("*.pdf")))

    def test_missing_pdf_and_withdrawal_in_abstract_are_not_notices(self):
        self.pages[ARC] = "<blockquote>This paper has been withdrawn</blockquote>"
        with self.assertRaises(TaskError) as caught:
            self.process(ARC)
        self.assertEqual(caught.exception.code, "download_failed")

    def test_royal_abstract_after_verification_rejects_only_optional_cookies(self):
        from nature_downloader.resolver import identify_article
        article = RS + "/rspa/article/461/2053/207-235/81674"
        abstract = RS + "/rspa/article-abstract/461/2053/207/81674/Distillation-of-secret-key"
        self.assertTrue(identify_article(article).matches(abstract))
        self.assertFalse(identify_article(article).matches(abstract.replace("81674", "81675")))
        self.pages[abstract] = """
            <meta name="citation_doi" content="10.1098/rspa.2004.1372">
            <div>Your choice regarding cookies on this site
            <button onclick="this.parentElement.remove()">Reject all cookies</button></div>
            <button>Get access</button>"""
        with patch.object(royal, "find_copy", return_value=None), self.assertLogs(royal.log, "INFO") as logs:
            with self.assertRaises(AuthenticationRequired):
                self.process(abstract, expected_doi="10.1098/rspa.2004.1372")
        self.assertTrue(any("Cookie" in line for line in logs.output))
        self.assertFalse(list(self.root.glob("*.pdf")))
        with self.assertRaisesRegex(TaskError, "DOI"):
            self.process(abstract, expected_doi=DOI)

    def test_royal_shared_login_returns_to_verified_article(self):
        from nature_downloader import ustc_consent
        from tests.test_ustc_consent import TERMS, FORM, URL
        portal = RS + "/institutional-login"
        self.ctx._paper_ustc_shared = True
        meta = f'<meta name="citation_doi" content="{DOI}">'
        self.pages[ARTICLE] = meta + f"""<p>Get access</p>
            <button class="at-signin-dropdown" type="button"
                onclick="document.querySelector('div').hidden=false">Sign in Open Menu</button>
            <div hidden><input type=password><button>Sign in</button>
            <a href="{portal}">Sign in via your institution</a></div>"""
        self.pages[portal] = f"""
            <select id=FederationDropdown class=at-shibboleth-fed
                onchange="setTimeout(()=>document.querySelector('#InstitutionDropdown').add(
                    new Option('University of Science and Technology of China',
                    'https://idp.ustc.edu.cn/idp/shibboleth')), 100)">
                <option value="">Choose</option><option value="5">CSTCloudFederation</option>
            </select>
            <select id=InstitutionDropdown class=at-shibboleth-inst>
                <option value="">Choose</option><option value="other">Other University</option>
            </select>
            <a id=shibbolethSelectBtn class=at-shibboleth-signin-button href="{URL}"
                onclick="return document.querySelector('#InstitutionDropdown').selectedIndex===2">Select</a>"""
        self.pages[URL] = TERMS.replace("document.title=event.submitter.value",
                                        "location.href='consent'")
        consent = URL.rsplit("/", 1)[0] + "/consent"
        target = ARTICLE + "?returned=1"
        self.pages[consent] = FORM.replace("document.title=this.duration.value",
            f"if(this.duration.value=='changes') location.href='{target}'")
        self.pages[target] = meta + f'<a href="/doi/pdf/{DOI}">PDF</a>'
        with patch.multiple(ustc_consent, SETTING=self.root/"consent", TERMS_SETTING=self.root/"terms",
                            TERMS_PIN=self.root/"pin"):
            ustc_consent.set_enabled(True)
            ustc_consent.set_enabled(True, terms=True)
            process_article(self.ctx, ARTICLE, self.root, lambda: False, 12, check_only=True)
        self.assertEqual(self.visits, [ARTICLE, portal, URL, consent, target])
        self.assertFalse([p for p in self.ctx.pages if p.url != "about:blank"])

    def test_royal_does_not_override_or_trust_an_unverified_school(self):
        page = self.ctx.new_page()
        portal = RS + "/institutional-login"
        for value in ["other", "https://idp.ustc.edu.cn/idp/shibboleth"]:
            self.pages[portal] = f"""
                <select id=FederationDropdown class=at-shibboleth-fed>
                    <option value="1">CSTCloudFederation</option></select>
                <select id=InstitutionDropdown class=at-shibboleth-inst>
                    <option value="{value}">University of Science and Technology of China</option>
                    <option value="https://idp.ustc.edu.cn/idp/shibboleth">Other</option></select>
                <a id=shibbolethSelectBtn class=at-shibboleth-signin-button href="/wrong">Select</a>"""
            page.goto(portal)
            self.assertFalse(royal.RoyalInstitution().advance(page))
            self.assertEqual(page.url, portal)
            self.assertEqual(page.locator("#InstitutionDropdown").input_value(), value)

    def test_royal_never_submits_personal_login(self):
        page = self.ctx.new_page()
        for url in [ARTICLE, "https://example.org/"]:
            self.pages[url] = '<form><input type=password><button>Sign in</button></form>'
            page.goto(url)
            self.assertFalse(royal.RoyalInstitution().advance(page))
        self.assertEqual(len(self.visits), 2)

    def test_royal_signed_pdf_follows_only_the_article_redirect(self):
        from types import SimpleNamespace
        page = self.ctx.new_page()
        source = RS + "/rspa/article-pdf/461/2053/207/81674/file.pdf"
        asset = "https://watermark02.silverchair.com/file.pdf?signature=example"
        listener = page.context.on
        def read(*args, matches_pdf, **kwargs):
            self.assertTrue(matches_pdf(source))
            self.assertFalse(matches_pdf(asset))
            unrelated = "https://watermark02.silverchair.com.invalid/file.pdf"
            for parent, dest in [(source + "2", asset), (source, unrelated), (source, asset)]:
                callback(SimpleNamespace(url=dest, redirected_from=SimpleNamespace(url=parent)))
                self.assertEqual(matches_pdf(dest), dest == asset and parent == source)
            return b"verified by caller"
        def capture(event, handler):
            nonlocal callback
            callback = handler
            listener(event, handler)
        callback = None
        with patch.object(page.context, "on", capture), patch(
                "nature_downloader.pdf_viewer.read_native_pdf_retrying", read):
            self.assertEqual(royal.read_publisher_pdf(page, None, source, None, None, None),
                             b"verified by caller")

    def test_royal_access_and_identity(self):
        page = f'<meta name="citation_doi" content="{DOI}"><meta name="citation_title" content="Sample">'
        self.pages[ARTICLE] = page + "<a>Sign in via your institution</a>"
        with self.assertRaises(AuthenticationRequired):
            self.process(ARTICLE)
        self.assertEqual(self.visits, [ARTICLE])
        self.pages[ARTICLE] = page + f'<a href="/doi/pdf/{DOI}">PDF</a>'
        # Headless Chromium has no settings page. Use the batch download preference.
        self.ctx._native_pdf_batch = True
        self.pages[RS + "/doi/pdf/" + DOI] = make_pdf()
        with self.assertRaisesRegex(TaskError,"首页"):
            self.process(ARTICLE)
        self.assertFalse(list(self.root.glob("*.pdf")))
        self.assertEqual([p.url for p in self.ctx.pages], ["about:blank"])
        self.pages[ARTICLE] = page + '<meta name="citation_doi" content="10.1098/rsos.161025">'
        with self.assertRaisesRegex(TaskError,"唯一"):
            self.process(ARTICLE, check_only=True)

    def test_caltech_only_published_and_matching_doi_and_checksum(self):
        record = royal.CALTECH + "/records/a47x5-a9q82"
        href = record + "/files/record.pdf?download=1"
        body = (f'<meta name="citation_title" content="A title"><a href="{ENTRY}">DOI</a>'
                f'<p>Published - <a href="{href}">record.pdf</a></p>'
                f'<table><tr><td><a href="{href}">Download</a></td><td>md5:{"0"*32}</td></tr></table>')
        page = self.ctx.new_page()
        for html in [body.replace("Published", "Submitted"), body.replace(DOI, DOI+"1"),
                     body.replace(href, href.replace("caltech.edu", "caltech.edu.invalid"))]:
            self.pages[record] = html
            page.goto(record)
            self.assertIsNone(royal._caltech_record(page, DOI))
        self.pages[record] = body
        page.goto(record)
        self.pages[href] = make_pdf()
        copy = royal._caltech_record(page, DOI)
        with self.assertRaisesRegex(TaskError, "校验值"):
            royal.deliver_copy(copy, DOI, page, self.root, {}, None, False)
        self.assertFalse(list(self.root.glob("*.pdf")))

    def test_preflight_and_wrong_doi_never_fetch_pdf(self):
        with patch.object(royal.pmc, "open_entry", return_value=("https://pmc.ncbi.nlm.nih.gov/articles/PMC1/",
                         "https://example.org/paper.pdf", "title")), patch.object(royal.pmc, "_read") as read:
            info = {}
            self.process(ENTRY, check_only=True, metrics=info)
            self.assertEqual(info["access_kind"], "open")
            self.assertIn("PubMed Central", explanation(dict(status="ok", **info)))
            with self.assertRaises(TaskError):
                self.process(ENTRY, expected_doi=DOI+"1")
            read.assert_not_called()
        self.assertEqual([p.url for p in self.ctx.pages], ["about:blank"])
