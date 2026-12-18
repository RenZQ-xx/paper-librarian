import json
import unittest
from contextlib import nullcontext, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import Error, TimeoutError, sync_playwright

from nature_downloader.aip import _official_pdf
from nature_downloader.article_routes import article_doi
from nature_downloader.auth import AuthenticationRequired, wait_for_access
from nature_downloader.browser import AccessStopped, visit
from nature_downloader.multi import run_multi
from nature_downloader.pdf_viewer import wait_for_pdf_response
from nature_downloader.resolver import TaskError, browser_publisher, identify_article
from nature_downloader.workflow import process_article
from tests.test_workflow import make_pdf


IEEE = "https://ieeexplore.ieee.org/document/803071/"
OPTICA = "https://opg.optica.org/abstract.cfm?URI=josab-9-1-43"
AVS = "https://doi.org/10.1116/1.1412893"
JV = "https://pubs.aip.org/avs/jvb/article/19/6/2749/1073800/High-Q-photonic-crystal-microcavities-fabricated"


class LegacyAuthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.context = self.browser.new_context()
        self.addCleanup(self.context.close)
        self.page = self.context.new_page()
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_wiley_sso_second_site_check_waits_for_user_and_returns(self):
        from nature_downloader.ustc import LOGIN_URLS
        target = "https://onlinelibrary.wiley.com/doi/10.1002/andp.202000011"
        entry = LOGIN_URLS["Wiley Online Library"]
        events = []
        self.context._paper_auth_event = events.append
        self.context._paper_ustc_shared = True
        def serve(route):
            if route.request.url == entry:
                route.fulfill(status=403, headers={"cf-mitigated":"challenge"},
                              content_type="text/html", body="Site check")
            else:
                route.fulfill(content_type="text/html", body="Article")
        self.context.route("**/*",serve)
        def manual():
            if self.page.url == entry:
                self.assertIn("verification", events)
                self.page.goto(target)
            return False
        result = wait_for_access(self.page, identify_article(target), lambda p: p.url == target,
                                 lambda p: self.fail("unexpected refresh"), manual, 5, "", login_url=entry)
        self.assertEqual(result.url, target)
        self.assertIn("verified", events)
        self.assertIn("returned", events)

    def test_world_scientific_login_challenge_then_home_and_one_automatic_recheck(self):
        from nature_downloader.ustc import LOGIN_URLS
        from nature_downloader.resolver import WS
        target = "https://www.worldscientific.com/doi/abs/10.1142/S0219749910005922"
        entry = LOGIN_URLS[WS]
        events, refreshed = [], []
        self.context._paper_auth_event = events.append
        self.context._paper_ustc_shared = True

        def serve(route):
            if route.request.url == entry:
                route.fulfill(status=403, headers={"cf-mitigated": "challenge"},
                              content_type="text/html", body="Site check")
            else:
                route.fulfill(content_type="text/html", body="Site")

        def manual():
            self.assertIn("verification", events)
            self.assertEqual(self.page.url, entry)
            self.page.goto("https://www.worldscientific.com/")
            return False

        def refresh(tab):
            refreshed.append(tab.url)
            tab.goto(target)

        self.context.route("**/*", serve)
        result = wait_for_access(self.page, identify_article(target), lambda p: p.url == target,
                                 refresh, manual, 5, "", login_url=entry)
        self.assertEqual(result.url, target)
        self.assertEqual(refreshed, ["https://www.worldscientific.com/"])
        self.assertEqual(events, ["sso", "verification", "verified", "returned"])

    def test_world_scientific_does_not_wait_for_explicit_denial(self):
        from nature_downloader.ustc import LOGIN_URLS
        from nature_downloader.resolver import WS
        target = "https://www.worldscientific.com/doi/abs/10.1142/S0219749910005922"
        self.context._paper_ustc_shared = True
        self.context.route("**/*", lambda r: r.fulfill(status=403, body="denied"))
        with self.assertRaises(AccessStopped) as err:
            wait_for_access(self.page, identify_article(target), lambda p: False,
                            lambda p: self.fail(), lambda: self.fail(), 5, "", login_url=LOGIN_URLS[WS])
        self.assertEqual(err.exception.code, "access_denied")

    def test_reauth_starts_at_sso_and_checks_once_even_if_recent(self):
        from nature_downloader.permissions import Permissions
        from nature_downloader.ustc import LOGIN_URLS
        from nature_downloader.resolver import WS
        doi = "10.1142/S0219749910005922"
        target = "https://www.worldscientific.com/doi/abs/" + doi
        entry, home = LOGIN_URLS[WS], "https://www.worldscientific.com/"
        self.context._paper_ustc_shared = True
        self.context._paper_blank_page = self.page
        visits = []
        def serve(route):
            url = route.request.url
            visits.append(url)
            if url == entry:
                return route.fulfill(content_type="text/html",
                                     body=f'<script>setTimeout(()=>location.href="{home}",50)</script>')
            if url == home:
                return route.fulfill(content_type="text/html", body="Welcome")
            self.assertEqual(url, target)
            access = "Full Access" if granted else "No Access"
            html = (f'<meta name="DC.Identifier" content="{doi}"><p>{access}</p>'
                    f'<a href="/action/ssostart">Institutional Access</a><a href="/doi/pdf/{doi}">PDF</a>')
            route.fulfill(content_type="text/html", body=html)
        self.context.route("**/*", serve)
        center = Permissions(self.root / "center")
        source = self.root / "ws.txt"
        source.write_text(target, encoding="utf8")
        for i, (mode, granted, expected, state) in enumerate([
            ("check", True, [target], "available"),
            # A recent subscription observation still needs one live check,
            # without starting another SSO transaction.
            ("smart", True, [target], "available"),
            ("reauth", True, [entry, home, target], "login"),
            ("reauth", False, [entry, home, target], "login_needed"),
            ("check", False, [target], "login_needed"),
        ]):
            visits.clear()
            with patch("nature_downloader.multi.browser_session", return_value=nullcontext(self.context)), redirect_stdout(StringIO()):
                result = run_multi(source, self.root / str(i), None if mode == "check" else 5,
                                   center=center, platform_auth=True, force=mode == "check",
                                   reauthenticate=mode == "reauth", preflight_only=True)
            self.assertEqual(visits, expected)
            self.assertEqual(result, 0 if granted else 2)
            self.assertEqual(center.observation(WS, "shared")["state"], state)
            self.assertEqual(self.context.pages, [self.page])
        self.assertFalse(list(self.root.rglob("*.pdf")))

    def test_aps_renewal_uses_picker_before_inspecting_an_already_readable_article(self):
        url = "https://journals.aps.org/pra/abstract/10.1103/PhysRevA.77.052319"
        picker = "https://wayfinder.openathens.net/test"
        events = []
        self.context._paper_auth_event = events.append
        self.context._paper_ustc_shared = True
        visits = []
        def serve(route):
            dest = route.request.url
            visits.append(dest)
            if dest == picker:
                html = f'<a href="{url}">University of Science and Technology of China</a>'
            else:
                html = (f'<a href="{picker}">Sign in via your Institution</a>'
                        '<a href="/pra/pdf/10.1103/PhysRevA.77.052319">PDF</a>')
            route.fulfill(content_type="text/html", body=html)
        self.context.route("**/*", serve)
        metrics = {}
        process_article(self.context, url, self.root, lambda: False, 5, page=self.page,
                        check_only=True, reauthenticate=True, metrics=metrics)
        self.assertEqual(visits, [url, picker, url, url])
        self.assertIn("aps_return", events)
        self.assertEqual(metrics["access_kind"], "available")
        self.assertEqual(self.page.url, "about:blank")

    def test_ieee_label_only(self):
        doi = "10.1109/68.803071"
        html = (f'<div>DOI: <a href="https://doi.org/{doi}">{doi}</a></div>'
                '<a href="https://doi.org/10.1109/68.740708">Reference</a>'
                '<a href="/stamp/stamp.jsp?arnumber=803071">PDF</a>')
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
        process_article(self.context, IEEE, self.root, lambda: False, None, page=self.page,
                        check_only=True, expected_doi=doi)
        self.assertEqual(self.page.url, "about:blank")

    def test_ieee_conflicts_and_references(self):
        article = identify_article(IEEE)
        def label(doi):
            return f'<div>DOI: <a href="https://doi.org/{doi}">{doi}</a></div>'
        first = label("10.1109/LPT.2002.1003107")
        other = label("10.1109/68.740708")
        for bad in (first + other, '<div hidden>'+first+'</div>', '<div id="references">'+other+'</div>',
                    first.replace("doi.org/", "doi.org.example/"),
                    first.replace("DOI:", "Reference:"), first.replace(">10.1109/", ">10.1002/"),
                    '<meta name="citation_doi" content="10.1109/68.740708">'+first):
            self.page.set_content(bad)
            self.assertIsNone(article_doi(self.page, article), bad)
        self.page.set_content(first + '<section id="references">'+other+'</section>')
        self.assertEqual(article_doi(self.page, article), "10.1109/lpt.2002.1003107")

    def test_ieee_single_doi_mismatch(self):
        html = ('<div>DOI: <a href="https://doi.org/10.1109/68.740708">10.1109/68.740708</a></div>'
                '<a href="/stamp/stamp.jsp?arnumber=803071">PDF</a>')
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
        with patch("nature_downloader.workflow.visit", lambda page,*a,**kw: page.goto(IEEE)):
            with self.assertRaisesRegex(TaskError, "DOI"):
                process_article(self.context, "https://doi.org/10.1109/68.803071", self.root,
                                lambda: False, None, page=self.page, check_only=True)

    def test_ieee_420_during_navigation(self):
        self.context.route("**/*", lambda route: route.fulfill(status=420, body=""))
        with self.assertRaisesRegex(AccessStopped, "420"):
            visit(self.page, IEEE)
        self.context.unroute("**/*")
        self.context.route("**/*", lambda route: route.fulfill(status=200, body="ok"))
        visit(self.page, IEEE)

    def test_ieee_denial_stops_group_and_keeps_status(self):
        requests = []
        def deny(route):
            requests.append(route.request.url)
            route.fulfill(status=420, body="")
        self.context.route("**/*", deny)
        manifest = self.root / "ieee.txt"
        manifest.write_text(IEEE + "\n" + IEEE.replace("803071", "803072"), encoding="utf-8")
        with patch("nature_downloader.multi.browser_session", return_value=nullcontext(self.context)), redirect_stdout(StringIO()):
            run_multi(manifest, self.root, None, preflight_only=True)
        first, second = json.loads((self.root/"multi-results.json").read_text(encoding="utf-8"))["results"]
        self.assertEqual(requests, [IEEE])
        self.assertEqual(first["code"], "access_denied")
        self.assertEqual(first["http_status"], 420)
        self.assertEqual(second["stopped_by"], 1)
        self.assertNotIn("http_status", second)

    def test_ieee_document_error_preserves_response(self):
        callbacks = []
        def fail_navigation(*a, **kw):
            response = SimpleNamespace(status=420, url=IEEE, frame=self.page.main_frame,
                                       request=SimpleNamespace(is_navigation_request=lambda: True), headers={})
            callbacks[0](response)
            raise Error("net::ERR_HTTP_RESPONSE_CODE_FAILURE")
        with patch.object(self.page, "on", side_effect=lambda event, cb:callbacks.append(cb)), \
                patch.object(self.page, "remove_listener") as cleanup, \
                patch.object(self.page, "goto", side_effect=fail_navigation):
            with self.assertRaisesRegex(AccessStopped,"420"):
                visit(self.page, IEEE)
        cleanup.assert_called_once_with("response",callbacks[0])

    def test_ieee_reader_denial(self):
        url = "https://ieeexplore.ieee.org/stamp/stamp.jsp?arnumber=803071"
        self.page.set_content(f'<a href="{url}">PDF</a>')
        self.context.route("**/*", lambda route: route.fulfill(status=420, body="Denied"))
        with self.assertRaisesRegex(AccessStopped, "420"):
            wait_for_pdf_response(self.page, self.page.locator("a"), "IEEE Xplore",
                                  lambda u: False, lambda u: u == url, None, timeout_ms=1200)

    def test_avs_migrated_links(self):
        self.assertEqual(browser_publisher(JV), "AIP Publishing")
        item = identify_article(JV)
        self.assertTrue(item.matches(JV.replace('/avs/', '/')))
        self.assertEqual(item.id, "aip-1073800")
        self.assertIsNone(browser_publisher(JV.replace("/avs/", "/unknown/")))
        doi = "10.1116/1.1412893"
        for journal in ("/avs/jvb/", "/jvb/"):
            for part in ("doi/"+doi, "19/6/2749", "1073800"):
                url = journal+"article-pdf/"+part+"/123/paper.pdf"
                self.assertEqual(_official_pdf(item,[doi],url), "https://pubs.aip.org"+url)
        for bad in ("/avs/jva/article-pdf/doi/"+doi+"/123/a.pdf",
                    "/avs/jvb/article-pdf/doi/10.1116/1.1412894/123/a.pdf",
                    "/avs/jvb/article-pdf/10738001/123/a.pdf",
                    "https://fake.invalid/avs/jvb/article-pdf/1073800/123/a.pdf"):
            self.assertIsNone(_official_pdf(item,[doi],bad))

    def test_avs_verified_page(self):
        html = ('<meta name="citation_doi" content="10.1116/1.1412893">'
                '<a href="/avs/jvb/article-pdf/19/6/2749/123/example.pdf">PDF</a>')
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
        with patch("nature_downloader.workflow.visit",lambda p,*a,**kw:p.goto(JV)):
            process_article(self.context, AVS, self.root, lambda: False, None, check_only=True)
            with self.assertRaisesRegex(TaskError, "DOI"):
                process_article(self.context, AVS+"1", self.root, lambda: False, None, check_only=True)

    def test_avs_native_pdf_after_site_verification(self):
        pdf = "https://pubs.aip.org/avs/jvb/article-pdf/19/6/2749/123/example.pdf"
        data = make_pdf()
        hits = []
        self.context._native_pdf_batch = True
        def handler(route):
            url = route.request.url
            hits.append(url)
            if url == JV and hits.count(JV) == 1:
                route.fulfill(status=403, headers={"cf-mitigated":"challenge"}, content_type="text/html",
                              body="<script>setTimeout(() => location.reload(), 250)</script>")
            elif url == JV:
                route.fulfill(content_type="text/html", body=(
                    '<meta name="citation_doi" content="10.1116/1.1412893">'
                    '<a href="/avs/jva/article-pdf/19/6/2749/123/other.pdf">PDF</a>'
                    f'<a href="{pdf}">PDF</a>'))
            elif url == pdf:
                route.fulfill(content_type="application/pdf", body=data,
                              headers={"Content-Disposition": "attachment; filename=paper.pdf"})
            else:
                route.abort()
        self.context.route("**/*", handler)
        with patch("nature_downloader.browser.official_landing", return_value=JV):
            path = process_article(self.context, AVS, self.root, lambda: False, 5,
                                   page=self.page, pdf_timeouts=(3500,))
        self.assertEqual(path.name, "aip-1073800.pdf")
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(hits, [JV, JV, pdf])
        self.assertEqual(self.context.pages, [self.page])
        self.assertEqual(self.page.url, "about:blank")

    def test_optica_click_timeout_allows_manual_resume(self):
        html = ('<meta name="citation_doi" content="10.1364/JOSAB.9.000043">'
                '<p>Not Accessible</p><button>LOGIN</button>')
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
        def confirm():
            self.assertFalse(self.page.is_closed())
            self.page.set_content(html.replace("Not Accessible", "Accessible")+
                                  '<a href="/viewmedia.cfm?uri=josab-9-1-43">PDF</a>')
            return False
        with patch("playwright.sync_api.Locator.click",side_effect=TimeoutError("not actionable")):
            process_article(self.context, OPTICA, self.root, confirm, 4, page=self.page,
                            expected_doi="10.1364/josab.9.000043", check_only=True)
        self.assertEqual(self.page.url, "about:blank")
        self.assertEqual(self.context.pages, [self.page])

    def test_optica_must_see_original_pdf_and_doi_after_login(self):
        html = ('<meta name="citation_doi" content="10.1364/JOSAB.9.000043">'
                '<p>Not Accessible</p><button>LOGIN</button>')
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=html))
        def confirm():
            body = html.replace("Not Accessible", "Accessible")
            if self.page.locator("p").inner_text()=="Accessible":
                body=body.replace("000043","000044")+'<a href="/viewmedia.cfm?uri=josab-9-1-43">PDF</a>'
            self.page.set_content(body)
            return False
        with self.assertRaisesRegex(TaskError, "DOI"):
            process_article(self.context, OPTICA, self.root, confirm, 5, page=self.page,
                            expected_doi="10.1364/josab.9.000043", check_only=True)

    def test_optica_closed_login_defers_platform(self):
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<p>Login</p>"))
        self.page.goto(OPTICA)
        self.context.new_page()
        with self.assertRaises(AuthenticationRequired):
            wait_for_access(self.page, identify_article(OPTICA), lambda p: False, lambda p: None,
                            lambda: False, 2, "Sign in", open_login=lambda p: p.close())

    def test_optica_login_page_closed_while_clicking(self):
        self.context.route("**/*", lambda route: route.fulfill(content_type="text/html", body="<p>Not Accessible</p><button>LOGIN</button>"))
        def close(**kwargs):
            self.page.close()
            raise Error("Target page has been closed")
        with patch("playwright.sync_api.Locator.click", side_effect=close):
            with self.assertRaises(AuthenticationRequired):
                process_article(self.context, OPTICA, self.root, lambda: False, 3,
                                page=self.page, check_only=True)

    def test_optica_closed_login_does_not_reopen_for_next_article(self):
        from nature_downloader.ustc import DEDICATED_LOGIN_URLS
        manifest = self.root / "optica.txt"
        manifest.write_text(OPTICA + "\n" + OPTICA.replace("9-1-43", "9-1-44"), encoding="utf-8")
        html = "<p>Not Accessible</p><button>LOGIN</button>"
        self.context.route("**/*", lambda r: r.fulfill(content_type="text/html", body=html))
        for individual in (False, True):
            with self.subTest(individual=individual), \
                    patch("nature_downloader.multi.browser_session", return_value=nullcontext(self.context)), \
                    patch("nature_downloader.optica.OpticaAdapter.open_login", side_effect=lambda p:p.close()) as click, \
                    patch("nature_downloader.auth.visit", side_effect=lambda p,url:p.close()) as direct, \
                    redirect_stdout(StringIO()):
                self.assertEqual(run_multi(manifest, self.root, 3, preflight_only=True, individual=individual), 2)
                first, second = json.loads((self.root/"multi-results.json").read_text(encoding="utf-8"))["results"]
                if individual:
                    click.assert_called_once()
                    direct.assert_not_called()
                else:
                    click.assert_not_called()
                    direct.assert_called_once()
                    self.assertEqual(direct.call_args.args[1], DEDICATED_LOGIN_URLS["Optica Publishing Group"])
                self.assertEqual(first["code"], "authentication_required")
                self.assertEqual(second["stopped_by"], 1)
                self.assertEqual(self.context.pages, [self.page])

    def test_optica_login_verification_keeps_page_then_rechecks(self):
        self.context.route("**/*", lambda r: r.fulfill(content_type="text/html", body="Fixture"))
        self.page.goto(OPTICA)
        events = []
        challenge = "https://validate.perfdrive.com/"
        def notify(event):
            events.append(event)
            if event == "verification":
                self.assertEqual(self.page.url, challenge)
                self.page.goto("https://opg.optica.org/index.cfm")
        self.context._paper_auth_event = notify
        tab = wait_for_access(self.page, identify_article(OPTICA), lambda p: True,
                              lambda p: p.goto(OPTICA), lambda: False, 4, "Sign in",
                              open_login=lambda p: p.goto(challenge))
        self.assertEqual(tab.url, OPTICA)
        self.assertIn("verification", events)
        self.assertIn("verified", events)

    def test_accepted_and_abstract_landings(self):
        from nature_downloader.aps import APSAdapter
        from nature_downloader.aip import AIPAdapter
        from nature_downloader.resolver import TaskError
        aps = identify_article("https://journals.aps.org/pra/accepted/10.1103/fbgm-33d1")
        self.page.set_content("<main>Accepted Paper</main>")
        with self.assertRaises(TaskError) as exc:
            APSAdapter().inspect(self.page,aps)
        self.assertEqual(exc.exception.code,"accepted_no_pdf")
        aip = identify_article("https://pubs.aip.org/aip/jmp/article-abstract/51/8/082202/919826/title")
        self.assertEqual(aip.id,"aip-919826")
        self.assertTrue(aip.matches(aip.url.replace("article-abstract","article")))
        self.page.set_content('<meta name="citation_doi" content="10.1063/1.3459068"><a href="/login">Sign in via your Institution</a>')
        self.assertTrue(AIPAdapter().inspect(self.page,aip).institution_entry)

    def test_optica_return_via_home(self):
        self.context.route("**/*", lambda r: r.fulfill(content_type="text/html", body="Login"))
        self.page.goto(OPTICA)
        def login(page):
            page.goto("https://institution.invalid/login")
            page.goto("https://opg.optica.org/index.cfm")
        visits = []
        def refresh(page):
            visits.append(page)
            page.goto(OPTICA)
        tab = wait_for_access(self.page, identify_article(OPTICA), lambda p: True, refresh,
                              lambda: False, 4, "Sign in", open_login=login)
        self.assertEqual(visits, [self.page])
        self.assertEqual(tab.url, OPTICA)

    def test_optica_default_return_rechecks_original_without_manual_resume(self):
        from nature_downloader.ustc import DEDICATED_LOGIN_URLS
        self.context._paper_ustc_direct = True
        entry = DEDICATED_LOGIN_URLS["Optica Publishing Group"]
        visits = []
        def serve(route):
            url = route.request.url
            visits.append(url)
            if url == entry:
                return route.fulfill(content_type="text/html", body='<script>setTimeout(()=>location.href="/default.cfm",50)</script>')
            body = "<input type=password hidden>"
            if url == OPTICA:
                body = '<meta name="citation_doi" content="10.1364/JOSAB.9.000043">'
                body += ('<p>Not Accessible</p><button>LOGIN</button>' if visits.count(url)==1 else
                         '<p>Accessible</p><a href="/viewmedia.cfm?uri=josab-9-1-43">PDF</a>')
            route.fulfill(content_type="text/html", body=body)
        self.context.route("**/*", serve)
        process_article(self.context, OPTICA, self.root, lambda:False, 3, page=self.page,
                        expected_doi="10.1364/josab.9.000043", check_only=True)
        self.assertEqual(visits, [OPTICA, entry, "https://opg.optica.org/default.cfm", OPTICA])
        self.assertEqual(self.page.url, "about:blank")

    def test_acm_shared_identity_before_and_after_sign_in(self):
        from nature_downloader.permissions import Permissions
        from nature_downloader.ustc import LOGIN_URLS
        pub = "ACM Digital Library"
        url = "https://dl.acm.org/doi/10.1145/3674151"
        entry = LOGIN_URLS[pub]
        school = "University of Science and Technology of China"
        source = self.root / "acm.txt"
        source.write_text(url, encoding="utf8")
        center = Permissions(self.root / "center")
        self.context._paper_ustc_shared = True
        self.context._paper_blank_page = self.page
        visits = []
        def serve(route):
            dest = route.request.url
            visits.append(dest)
            if dest == entry:
                return route.fulfill(content_type="text/html", body='<script>setTimeout(()=>location.href="/",50)</script>')
            name = school + " (USTC)" if has_id else school if (grant and entry in visits) else school + " Press"
            body = f"""<meta name="publication_doi" content="10.1145/3674151">
                <header><div class="institution"><span class="institution__name">{name}</span>
                <span class="institution__name" hidden>{school}</span></div></header>
                <article>{school}</article><a href="/doi/pdf/10.1145/3674151">PDF</a>"""
            route.fulfill(content_type="text/html", body=body)
        self.context.route("**/*", serve)
        for i,(has_id,grant,timeout,expected) in enumerate([
                (False,False,None,"available"), (True,False,3,"login"),
                (False,False,3,"available"), (False,True,3,"login")]):
            visits.clear()
            folder = self.root / str(i)
            with patch("nature_downloader.multi.browser_session", return_value=nullcontext(self.context)), redirect_stdout(StringIO()):
                code = run_multi(source,folder,timeout,center=center,platform_auth=True,force=True,
                                 preflight_only=True)
            self.assertEqual(code,0)
            row = json.loads((folder/"multi-results.json").read_text(encoding="utf8"))["results"][0]
            self.assertEqual(visits.count(entry), int(bool(timeout) and not has_id))
            self.assertEqual(bool(row.get("login_confirmed")),expected=="login")
            self.assertEqual(center.observation(pub,"shared")["state"],expected)
            self.assertEqual(self.context.pages,[self.page])

    def test_optica_existing_institution_only_from_visible_permissions_panel(self):
        self.context._paper_ustc_shared = True
        def serve(route):
            text = "Full-text access provided by University of Science and Technology of China"
            body = f"""<meta name="citation_doi" content="10.1364/JOSAB.9.000043">
                <p>Accessible</p><a href="/viewmedia.cfm?uri=josab-9-1-43">PDF</a>
                <article>{text}</article>
                <div class="access-permissions accessible" {visibility}><p class="muted">{text}</p></div>"""
            route.fulfill(content_type="text/html",body=body)
        self.context.route("**/*",serve)
        for visibility in ("hidden", ""):
            metrics = {}
            process_article(self.context, OPTICA, self.root, lambda:False,None,
                            metrics=metrics, page=self.page, check_only=True)
            self.assertEqual(bool(metrics.get("institution_confirmed")),not visibility)
