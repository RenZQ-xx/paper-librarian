"""Mixed-list integration tests, with local browser routes and no publisher requests."""
from contextlib import contextmanager, nullcontext, redirect_stdout
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from playwright.sync_api import sync_playwright

from nature_downloader.auth import AuthenticationRequired
from nature_downloader.browser import AccessStopped, BrowserUnavailable, BrowserVerificationRequired, RateLimited
from nature_downloader.downloader import save_pdf
from nature_downloader.multi import run_multi
from nature_downloader.resolver import TaskError, identify_article
from nature_downloader.springer import read_springer_pdf
from nature_downloader.ustc import LOGIN_URLS
from tests.test_workflow import make_pdf

SPR = "https://link.springer.com/article/10.1007/test-1"
IOP = "https://iopscience.iop.org/article/10.1088/0305-4470/39/16/013"
APS = "https://doi.org/10.1103/physreva.78.022318"


class MixedTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "input.txt"
        self.out = self.root / "results"

    def run_list(self, *urls, **kwargs):
        self.source.write_text("\n".join(urls), encoding="utf-8-sig")
        with redirect_stdout(StringIO()) as output:
            self.code = run_multi(self.source, self.out, kwargs.pop("timeout", 5), **kwargs)
        self.summary = json.loads(output.getvalue())
        if "report_path" in self.summary:
            self.report = json.loads(Path(self.summary["report_path"]).read_text(encoding="utf-8"))
        return self.code

    def test_one_browser_two_school_redirects_and_no_download(self):
        calls = []
        authenticated = set()
        logins = []
        closed = []
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            def serve(route):
                url = route.request.url
                calls.append(url)
                if url in LOGIN_URLS.values():
                    key = "springer" if url == LOGIN_URLS["Springer Nature Link"] else "iop"
                    route.fulfill(content_type="text/html",
                                  body=f'<script>setTimeout(()=>location.href="https://school.test/mock/{key}",50)</script>')
                elif url.startswith("https://school.test/mock/"):
                    if "school=fixture" not in route.request.all_headers().get("cookie", ""):
                        logins.append("signin")
                    key = url.split("/")[-1]
                    authenticated.add(key)
                    home = "https://link.springer.com/" if key == "springer" else "https://iopscience.iop.org/"
                    route.fulfill(content_type="text/html", headers={"Set-Cookie": "school=fixture; Path=/; Secure"},
                                  body=f'<script>location.href="{home}"</script>')
                elif url == SPR:
                    html = ('<a href="/content/pdf/10.1007/test-1.pdf">Download PDF</a>'
                            if "springer" in authenticated else
                            '<meta name="access" content="no"><a href="#">Log in via an institution</a>')
                    route.fulfill(content_type="text/html", body=html)
                elif url == IOP:
                    html = (f'<a href="{IOP}/pdf">PDF</a>' if "iop" in authenticated else
                            '<a href="#">Institutional login</a>')
                    route.fulfill(content_type="text/html", body=html)
                else:
                    route.fulfill(content_type="text/html", body="Home")

            @contextmanager
            def launch(*args, **kwargs):
                with browser.new_context() as ctx:
                    ctx.route("**/*", serve)
                    yield ctx
                    closed.append([p.url for p in ctx.pages])

            with patch("nature_downloader.browser._cloak_browser_session", launch), \
                 patch("nature_downloader.workflow.download_pdf") as download:
                self.assertEqual(self.run_list(SPR, IOP, preflight_only=True), 0, self.report)
                download.assert_not_called()
        self.assertEqual(logins, ["signin"])
        self.assertEqual(authenticated, {"springer", "iop"})
        self.assertEqual(closed, [["about:blank"]])
        self.assertEqual(self.summary["ready"], 2)
        self.assertFalse(any(url.endswith((".pdf", "/pdf")) for url in calls))
        self.assertNotIn("fixture", json.dumps(self.report))

    def test_school_entries_and_live_list_with_extended_session(self):
        from nature_downloader.ustc import DEDICATED_LOGIN_URLS
        sci = "https://www.science.org/doi/10.1126/science.284.5421.1819"
        opt = "https://opg.optica.org/ol/abstract.cfm?uri=ol-21-17-1393"
        pages = {"Science": sci, "Optica Publishing Group": opt}
        visits, views, sessions = [], [], []
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            def serve(route):
                url = route.request.url
                html = "Home"
                for pub, login in DEDICATED_LOGIN_URLS.items():
                    if url == login:
                        views.append((self.out / "auth-list.html").read_text(encoding="utf8"))
                        visits.append(pub)
                        home = "https://www.science.org/" if pub == "Science" else "https://opg.optica.org/index.cfm"
                        html = f'<script>setTimeout(()=>location.href="{home}", 70)</script>'
                    elif url == pages[pub]:
                        if pub == "Science":
                            html = ('<a href="/doi/pdf/10.1126/science.284.5421.1819">PDF</a>'
                                    if pub in visits else '<button>Check Access</button>')
                        else:
                            html = ('<p>Accessible</p><a href="/viewmedia.cfm?uri=ol-21-17-1393">PDF</a>'
                                    if pub in visits else '<p>Not Accessible</p><button>Login</button>')
                route.fulfill(content_type="text/html", body=html)

            @contextmanager
            def launch(*args, **kwargs):
                sessions.append(kwargs.get("shared"))
                with browser.new_context() as ctx:
                    ctx.route("**/*", serve)
                    yield ctx
                    self.assertEqual([p.url for p in ctx.pages], ["about:blank"])

            with patch("nature_downloader.browser._cloak_browser_session", launch), \
                    patch("nature_downloader.auth_list.webbrowser.open_new_tab") as open_tab:
                self.assertEqual(self.run_list(sci, opt, preflight_only=True,
                                               open_auth_list=True), 0, self.report)
                open_tab.assert_called_once()
        self.assertEqual(sessions, [True])
        self.assertEqual(visits, list(pages))
        self.assertIn("等待科大单点登录", views[0])
        self.assertIn('http-equiv="refresh"', views[0])
        self.assertIn("登录后已确认</td>", views[1])
        self.assertTrue(all(r.get("login_confirmed") for r in self.report["results"]))
        page = Path(self.summary["auth_list_path"]).read_text(encoding="utf8")
        self.assertNotIn('http-equiv="refresh"', page)
        self.assertNotIn("10.1126", page)
        self.assertNotIn("idp.ustc", page)
        self.assertIn("权限就绪", page)

    def test_aps_waits_for_dynamic_institution_button(self):
        from nature_downloader.aps import APSAdapter
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            page.set_content("""<button onclick="setTimeout(()=>document.querySelector('#inst').hidden=false,200)">Sign in</button>
                <button id="inst" hidden onclick="this.textContent='Institution selector'">Sign in via your Institution</button>""")
            APSAdapter().open_login(page)
            self.assertTrue(page.get_by_text("Institution selector").is_visible())

    def test_live_list_distinguishes_site_check_from_login_and_delivery(self):
        from nature_downloader.auth_list import AuthList
        self.out.mkdir()
        row = dict(publisher="Science", status="pending", index=1, url="https://example.com/?private")
        report = dict(phase="preflight", status="running", results=[row])
        viewer = AuthList(self.out, report, False)
        ctx = Mock()
        viewer.watch(ctx, row)
        ctx._paper_auth_event("verification")
        self.assertIn("请完成站点验证", viewer.path.read_text(encoding="utf8"))
        ctx._paper_auth_event("verified")
        row.update(checked=True, status="ready")
        viewer.done(ctx, row)
        self.assertIsNone(ctx._paper_auth_event)
        report.update(phase="downloading", unattended_download=True)
        viewer.publish()
        html = viewer.path.read_text(encoding="utf8")
        self.assertIn("已通过</td><td>已有访问权限", html)
        self.assertIn("可离开", html)
        self.assertNotIn("private", html)
        with patch.object(Path, "replace", side_effect=PermissionError):
            viewer.publish()
        report.update(phase="complete", status="partial")
        row.update(status="error", code="download_failed")
        viewer.publish()
        self.assertIn("交付未完成", viewer.path.read_text(encoding="utf8"))

    def test_mixed_springer_popup_validates_before_opening_tab(self):
        page, link = Mock(), Mock()
        page.context._paper_multi = True
        page.url = "https://link.springer.com/chapter/10.1007/978-94-015-1258-9_17"
        target = page.url.replace("/chapter/", "/content/pdf/") + ".pdf"
        with patch("nature_downloader.springer.read_native_pdf_retrying") as native:
            read_springer_pdf(page, link, identify_article(page.url), None)
            activate = native.call_args.kwargs["activate"]
            link.get_attribute.return_value = target.replace("_17", "")
            with self.assertRaises(TaskError):
                activate()
            page.context.new_page.assert_not_called()
            link.get_attribute.return_value = target
            activate()
            tab = page.context.new_page.return_value
            self.assertEqual(tab.goto.call_args.args[0], target)
            self.assertEqual(tab.goto.call_args.kwargs["referer"], page.url)

    def fake_browser(self):
        self.opens = []
        self.events = []
        self.errors = {}

        @contextmanager
        def launch(*, publisher, shared=False):
            self.opens.append((publisher, shared))
            if shared and getattr(self, "unavailable", False):
                raise BrowserUnavailable("busy")
            ctx = Mock()
            ctx.pages = [ctx.new_page.return_value]
            ctx.pages[0].is_closed.return_value = False
            yield ctx

        def process(ctx, url, folder, resume, timeout, *args, **kw):
            phase = "check" if kw.get("check_only") else "download"
            self.events.append((phase, url, timeout))
            if (phase, url) in self.errors:
                raise self.errors[phase, url]
            if phase == "check":
                kw["metrics"]["access_kind"] = "available"
            if phase == "download":
                return save_pdf(make_pdf(), folder, url.split("/")[-1], metrics=kw["metrics"])

        for name, value in [("multi.browser_session", launch), ("multi.process_article", process),
                            ("batch.process_article", process), ("batch.native_pdf_batch", lambda *a, **k: nullcontext())]:
            patcher = patch("nature_downloader." + name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_reader_timeout_reopens_only_failed_paper_once(self):
        from nature_downloader.network import ReaderTimeout
        from nature_downloader.permissions import Permissions
        self.fake_browser()
        url = "https://www.sciencedirect.com/science/article/pii/S0166361522001300"
        other = "https://www.sciencedirect.com/science/article/pii/S0375960111013314"
        calls = []
        def deliver(ctx, target, output, manual, timeout, on_ready, **kw):
            self.assertIsNone(timeout)
            calls.append(target)
            if len(calls) == 1:
                raise ReaderTimeout("no response")
            return save_pdf(make_pdf(),output,identify_article(target).id,metrics=kw["metrics"])
        with patch("nature_downloader.batch.process_article",deliver):
            code = self.run_list(url,other,platform_auth=True,planned=True,center=Permissions(self.root/"store"))
        self.assertEqual(code,0,self.report)
        self.assertEqual(calls,[url,other,url])
        self.assertEqual(self.report["results"][0]["delivery_retry"],"pdf_response_timeout")
        self.assertNotIn("delivery_retry",self.report["results"][1])

    def test_unconfirmed_legacy_doi_cannot_stop_rest_of_iop_batch(self):
        from nature_downloader.permissions import Permissions
        self.fake_browser()
        legacy = "https://doi.org/10.1086/123456"
        current = "https://doi.org/10.1088/0305-4470/39/16/001"
        with patch("nature_downloader.multi.resolve_input",return_value=legacy):
            code = self.run_list(legacy,current,planned=True,platform_auth=True,center=Permissions(self.root/"store"))
        self.assertEqual(code,1,self.summary)
        self.assertEqual(self.summary["failed"],[1])
        self.assertEqual(self.summary["downloaded"],1)

    def test_whole_platform_check_once_publish_each_and_resume(self):
        self.fake_browser()
        from nature_downloader.permissions import Permissions
        from nature_downloader.jobs import publish_task
        center = Permissions(self.root/"store")
        urls = [IOP[:-3] + str(i).zfill(3) for i in range(1, 23)]
        snapshots = []
        def observe(dash, manifest):
            publish_task(dash,manifest)
            snapshots.append(json.loads((self.out/"task.json").read_text("utf8")))
        with patch("nature_downloader.jobs.publish_task", observe):
            code = self.run_list("Unknown entry", *urls, urls[1], planned=True, platform_auth=True, center=center)
        self.assertEqual(code, 1, self.summary)
        self.assertEqual(self.summary["held"], [1])
        self.assertEqual(self.summary["duplicates"], [24])
        self.assertEqual([e[0] for e in self.events].count("check"), 1)
        self.assertEqual(self.summary["downloaded"],22)
        self.assertEqual(len(list(self.out.rglob("batch-results.json"))), 1)
        self.assertTrue(any(s["counts"].get("ok") == 5 and s["phase"] == "downloading" for s in snapshots))
        self.assertEqual(snapshots[-1]["counts"],{"ok":22, "held":1, "duplicate":1})
        self.events.clear()
        self.run_list("Unknown entry", *urls, urls[1], planned=True, platform_auth=True, center=center,resume=True)
        self.assertEqual(self.events,[])
        self.assertEqual(self.summary["downloaded"],22)

    def test_degruyter_subscription_does_not_block_later_open_article(self):
        from nature_downloader.permissions import Permissions
        self.fake_browser()
        restricted = "https://doi.org/10.1515/ling-2015-0036"
        self.errors["check", restricted] = AuthenticationRequired("subscription")
        self.run_list(restricted, "https://doi.org/10.2478/bf02475911", planned=True,
                      platform_auth=True, center=Permissions(self.root / "store"))
        self.assertEqual(self.summary["deferred"], [1])
        self.assertEqual(self.summary["downloaded"], 1)

    def test_stop_affects_only_the_current_platform(self):
        self.fake_browser()
        from nature_downloader.permissions import Permissions
        urls = [IOP[:-3] + str(i).zfill(3) for i in range(1, 14)]
        self.errors["download", urls[0]] = BrowserVerificationRequired("challenge")
        code = self.run_list(*urls,SPR,planned=True,platform_auth=True,center=Permissions(self.root/"store"))
        self.assertEqual(code,2,self.summary)
        self.assertEqual(self.summary["deferred"],list(range(1,14)))
        self.assertEqual(self.summary["downloaded"],1)
        self.assertEqual([url for event,url,_ in self.events if event=="download"],[urls[0],SPR])

    def test_late_auth_does_not_pause_others_and_resume_checks_files(self):
        self.fake_browser()
        self.errors["download", SPR] = BrowserVerificationRequired("challenge")
        self.assertEqual(self.run_list(SPR, IOP), 2)
        self.assertEqual(self.events, [("check", SPR, 5), ("check", IOP, 5),
                                       ("download", SPR, None), ("download", IOP, None)])
        self.assertEqual(self.summary["deferred"], [1])
        self.assertEqual(self.summary["downloaded"], 1)
        self.assertEqual(len(self.opens), 1)
        self.events.clear()
        self.errors.clear()
        self.assertEqual(self.run_list(SPR, IOP, resume=True, finish_auth=True), 0)
        self.assertEqual(self.events, [("check", SPR, 5), ("download", SPR, 5)])
        self.opens.clear()
        self.assertEqual(self.run_list(SPR, IOP, resume=True), 0)
        self.assertFalse(self.opens)
        Path(self.report["results"][0]["path"]).write_bytes(b"broken")
        self.assertEqual(self.run_list(SPR, IOP, resume=True), 0)
        self.assertEqual(len(self.opens), 1)

    def test_preflight_auth_and_rate_limit_do_not_trigger_profile_switch(self):
        self.fake_browser()
        rate = RateLimited("rate limit")
        rate.retry_after_seconds = 3600
        self.errors["check", SPR] = rate
        self.errors["check", APS] = AuthenticationRequired("institution")
        self.assertEqual(self.run_list(SPR, IOP, SPR, APS, timeout=None), 2)
        self.assertEqual(self.summary["failed"], [1, 3])
        self.assertEqual(self.summary["deferred"], [4])
        self.assertEqual(self.summary["downloaded"], 1)
        self.assertEqual(len(self.opens), 1)
        self.events.clear()
        self.assertEqual(self.run_list(SPR, IOP, resume=True), 1)
        self.assertFalse(self.events)

    def test_transient_report_lock_after_platform_stop(self):
        self.fake_browser()
        self.errors["check", SPR] = RateLimited("rate limit")
        replace = Path.replace
        locked = set()

        def publish(temp, target):
            name = target.name
            if target.exists() and name not in locked and name in {"multi-results.json", "batch-results.json"}:
                if name == "batch-results.json" or '"rate_limited"' in temp.read_text(encoding="utf-8"):
                    locked.add(name)
                    raise PermissionError("report temporarily open")
            return replace(temp, target)

        with patch.object(Path, "replace", publish):
            self.run_list(SPR, IOP)
        self.assertEqual(self.summary["status"], "partial", self.summary)
        self.assertEqual(self.summary["downloaded"], 1)
        self.assertEqual(self.summary["failed"], [1])
        self.assertEqual(locked, {"multi-results.json", "batch-results.json"})

    def test_fallback_and_individual_profiles(self):
        self.fake_browser()
        self.unavailable = True
        self.assertEqual(self.run_list(SPR, IOP, preflight_only=True), 0)
        self.assertEqual([shared for _, shared in self.opens], [True, False, False])
        self.opens.clear()
        self.assertEqual(self.run_list(SPR, IOP, individual=True, preflight_only=True), 0)
        self.assertEqual([shared for _, shared in self.opens], [False, False])

    def test_stop_after_denial_never_downloads_prior_ready_item(self):
        self.fake_browser()
        self.errors["check", SPR + "b"] = AccessStopped("denied")
        self.assertEqual(self.run_list(SPR, SPR + "b", IOP), 1)
        self.assertEqual(self.summary["failed"], [1, 2])
        self.assertEqual([url for phase, url, _ in self.events if phase == "download"], [IOP])

    def test_limits_before_browser_and_cancel(self):
        self.fake_browser()
        self.assertEqual(self.run_list(*([SPR] * 11), APS), 1)
        self.assertEqual(self.summary["code"], "batch_size_exceeded")
        self.assertFalse(self.out.exists())
        self.out.mkdir()
        (self.out / "cancel.request").touch()
        self.assertEqual(self.run_list(*([APS] * 12), SPR), 130)
        self.assertFalse(self.opens)

    def test_defer_during_verification_preserves_other_platform(self):
        closed = []
        self.out.mkdir()
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            def serve(route):
                if route.request.url == SPR:
                    (self.out / "defer.request").touch()
                    route.fulfill(status=403, headers={"cf-mitigated": "challenge"},
                                  content_type="text/html", body="Verification")
                else:
                    route.fulfill(content_type="text/html", body=f'<a href="{IOP}/pdf">PDF</a>')

            @contextmanager
            def launch(*args, **kwargs):
                with browser.new_context() as ctx:
                    ctx.route("**/*", serve)
                    yield ctx
                    closed.append([p.url for p in ctx.pages])

            with patch("nature_downloader.browser._cloak_browser_session", launch):
                self.assertEqual(self.run_list(SPR, IOP, preflight_only=True), 2)
        self.assertEqual(self.summary["ready"], 1)
        self.assertEqual(self.summary["deferred"], [1])
        self.assertFalse((self.out / "defer.request").exists())
        self.assertEqual(closed, [["about:blank"]])

    def test_unattended_does_not_log_input_query_or_wait_on_expiry(self):
        self.fake_browser()
        self.errors["download", SPR] = AuthenticationRequired("expired")
        self.assertEqual(self.run_list(SPR + "?session=private", SPR + "b", IOP), 2)
        self.assertEqual(self.summary["deferred"], [1, 2])
        self.assertNotIn("private", json.dumps(self.report))
        self.assertTrue(self.report["unattended_download"])
        self.assertEqual(self.summary["downloaded"], 1)
        self.assertTrue(all(t is None for p, _, t in self.events if p == "download"))
