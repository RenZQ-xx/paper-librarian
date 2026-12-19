"""Offline Chromium fixtures for the shared preflight scheduler."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright

from nature_downloader.multi import run_multi
from nature_downloader.parallel_auth import Pool, current_lane
from nature_downloader.permissions import Permissions
from nature_downloader.ustc import LOGIN_URLS
from tests.test_multi import SPR, IOP

WS = "https://www.worldscientific.com/doi/abs/10.1142/S0219749910005922"
APS = "https://journals.aps.org/pra/abstract/10.1103/PhysRevA.77.052319"
IEEE = "https://ieeexplore.ieee.org/document/803071/"


class ParallelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        cls.browser = pw.chromium.launch()
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.center = Permissions(self.root / "store")
        self.ctx = self.browser.new_context()
        self.addCleanup(self.ctx.close)
        self.ctx._paper_blank_page = self.blank = self.ctx.new_page()
        self.ctx._paper_ustc_shared = True
        self.ctx.route("**/*", lambda r: self.serve(r))
        self.observed = []
        self.tick = lambda pool: None

    def serve(self, route):
        url = route.request.url
        content = {
            SPR: '<a href="/content/pdf/10.1007/test-1.pdf">Download PDF</a>',
            IOP: f'<a href="{IOP}/pdf">PDF</a>',
            APS: '<a href="/pra/pdf/10.1103/PhysRevA.77.052319">PDF</a>',
            IEEE: '<div>DOI: <a href="https://doi.org/10.1109/68.803071">10.1109/68.803071</a></div>'
                  '<a href="/stamp/stamp.jsp?arnumber=803071">PDF</a>',
            WS: '<meta name="DC.Identifier" content="10.1142/S0219749910005922">'
                '<a href="/doi/pdf/10.1142/S0219749910005922">Download PDF</a>',
        }
        route.fulfill(content_type="text/html", body=content.get(url, "Home"))

    def run_list(self, urls, timeout=6, **options):
        source = self.root / "list.txt"
        source.write_text("\n".join(urls), encoding="utf8")
        folder = self.root / "batch"
        preflight_only = options.pop("preflight_only", True)
        original = Pool.tick

        def tick(pool):
            original(pool)
            self.observed.append(tuple(pool.running))
            self.tick(pool)
        with patch("nature_downloader.multi.browser_session", return_value=nullcontext(self.ctx)) as launch, \
                patch.object(Pool, "tick", tick), redirect_stdout(StringIO()):
            code = run_multi(source, folder, timeout, platform_auth=True, center=self.center,
                             preflight_only=preflight_only, force=options.pop("force",True), **options)
        self.assertEqual(launch.call_count, 1)
        self.assertIsNone(current_lane.get())
        self.assertIsNone(self.center.snapshot()["task"])
        self.assertEqual(self.ctx.pages, [self.blank])
        self.assertEqual(self.blank.url, "about:blank")
        self.assertFalse(list(folder.rglob("*.pdf")))
        return code, json.loads((folder/"multi-results.json").read_text("utf8"))

    def probe_scenario(self, start, *, popup=False, defer=False, wrong=False, enabled=True):
        """All navigation, including the verification transition, is local."""
        from nature_downloader import ustc_consent
        from tests.test_ustc_consent import FORM, URL
        from nature_downloader import browser
        self.ctx.set_offline(True)
        sd = "https://www.sciencedirect.com/science/article/pii/S0166361522001300"
        other = sd.replace("S0166361522001300", "S0304397501003759")
        gate = "https://auth.elsevier.com/ShibAuth/institutionLogin"
        done = "https://www.sciencedirect.com/"
        logins = []
        visits = []
        passed = False
        original = self.serve

        def serve(route):
            nonlocal passed
            req = route.request
            url = req.url
            if url in (sd, other):
                visits.append(url)
                if passed or url == other:
                    pii = url.rsplit("/", 1)[1]
                    route.fulfill(content_type="text/html",
                                  body=f'<a href="/science/article/pii/{pii}/pdfft">View PDF</a>')
                elif start == "modal":
                    route.fulfill(content_type="text/html", body='<meta charset="utf-8"><div role="dialog">通过您的组织访问 SeamlessAccess</div>')
                else:
                    target = "window.open" if popup else "location.assign"
                    route.fulfill(status=403, headers={"cf-mitigated":"challenge"}, content_type="text/html",
                                  body=f"<script>setTimeout(()=>{target}('{gate}'), 150)</script>")
            elif url.startswith(gate):
                if start == "denied":
                    route.fulfill(status=429, headers={"Retry-After":"60"})
                else:
                    route.fulfill(content_type="text/html",body=f"<script>location.href='{URL}'</script>")
            elif url == URL:
                logins.append(req.frame.page)
                body = FORM.replace("document.title=this.duration.value",
                                    f"if(this.duration.value=='changes') location.href='{done}'")
                route.fulfill(content_type="text/html",body=body)
            elif url == done:
                passed = True
                route.fulfill(content_type="text/html",body="Home")
            else:
                original(route)
        self.serve = serve
        if defer:
            self.center.remember(dict(publisher="ScienceDirect", profile="shared", url=sd, checked=True,
                                      status="ready", required_login=True, access_kind="available"))
        navigate = browser._goto_sciencedirect
        def redirect(page, url):
            if start == "direct" and not passed:
                visits.append(url)
                return page.goto(URL)
            if wrong and passed:
                return page.goto(other if wrong == "article" else IOP)
            return navigate(page, url)
        with patch.object(browser, "_goto_sciencedirect", redirect), \
                patch.object(ustc_consent, "SETTING", Path(__file__) if enabled else self.root/"off"):
            code, report = self.run_list([other if defer else sd, IOP], timeout=3, force=False)
        return code, report, visits, logins, passed

    def test_probe_challenge_to_consent(self):
        code, report, visits, logins, passed = self.probe_scenario("challenge")
        row = report["results"][0]
        self.assertEqual(code, 0, row)
        self.assertEqual(row["consent"], "consent_sent")
        self.assertIn("sso", row["stage_seconds"])
        self.assertTrue(row["login_confirmed"] and passed)
        self.assertEqual((report["peak_sso"], len(logins), len(visits)), (1,1,2))

    def test_probe_organization_modal_uses_registered_entry(self):
        code, report, visits, logins, passed = self.probe_scenario("modal")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["results"][0]["probe_handoff"], "organization")
        self.assertEqual((len(logins), len(visits), passed), (1,2,True))

    def test_probe_disabled_consent_never_submits(self):
        code, report, visits, logins, passed = self.probe_scenario("direct", enabled=False)
        self.assertFalse(passed)
        self.assertEqual(report["results"][0]["status"], "needs_action")
        self.assertEqual(len(logins), 1)

    def test_probe_direct_to_consent(self):
        code, report, visits, logins, passed = self.probe_scenario("direct")
        self.assertEqual(code, 0, report)
        self.assertEqual((len(logins), len(visits), passed), (1,2,True))

    def test_probe_challenge_popup_owned_and_rechecked(self):
        code, report, visits, logins, passed = self.probe_scenario("challenge", popup=True)
        self.assertEqual(code, 0, report)
        self.assertEqual((len(logins), len(visits), passed), (1,2,True))
        self.assertTrue(logins[0].is_closed())

    def test_probe_external_does_not_authorize(self):
        code, report, visits, logins, passed = self.probe_scenario("challenge", defer=True)
        self.assertEqual(code, 0, report)
        self.assertFalse(passed)
        self.assertEqual(report["probes"]["ScienceDirect"]["code"],"authentication_required")
        self.assertEqual(report["ready"],2)

    def test_probe_denial_while_verifying(self):
        code, report, visits, logins, passed = self.probe_scenario("denied")
        self.assertEqual(report["results"][0]["code"],"rate_limited")
        self.assertFalse(passed or logins)

    def test_probe_recheck_wrong_article_never_admits(self):
        code, report, visits, logins, passed = self.probe_scenario("direct", wrong="article")
        self.assertTrue(passed)
        self.assertEqual(report["ready"], 1)
        self.assertEqual(report["results"][0]["status"], "error")

    def test_probe_recheck_wrong_platform_never_admits(self):
        code, report, visits, logins, passed = self.probe_scenario("direct",wrong=True)
        self.assertTrue(passed)
        self.assertEqual(report["ready"],1)
        self.assertNotEqual(report["results"][0]["status"],"ready")

    def test_probe_password_waits_for_peer_then_reuses_session(self):
        from nature_downloader import browser
        sd = "https://www.sciencedirect.com/science/article/pii/S0166361522001300"
        school = "https://idp.ustc.edu.cn/idp/profile/"
        self.ctx.set_offline(True)
        seen = []
        original = self.serve
        def serve(route):
            url = route.request.url
            if url == sd and not seen:
                return route.fulfill(status=403, headers={"cf-mitigated": "challenge"},
                    content_type="text/html", body=f'<script>setTimeout(()=>location.href="{school}second",250)</script>')
            if url == school+"first":
                body = '<input type="password">'
            elif url == school+"second":
                body = '<input type="password">'
            elif url == LOGIN_URLS["ScienceDirect"]:
                seen.append(url)
                body = '<script>location.href="https://www.sciencedirect.com/"</script>'
            elif url == sd:
                body = '<a href="/science/article/pii/S0166361522001300/pdfft">View PDF</a>'
            else:
                return original(route)
            route.fulfill(content_type="text/html",body=body)
        self.serve = serve
        first = True
        goto = browser._goto_ieee
        def redirect(page, url):
            nonlocal first
            if first:
                first = False
                return page.goto(school+"first")
            return goto(page,url)
        order = []
        def tick(pool):
            a, b = pool.running.get("IEEE Xplore"), pool.running.get("ScienceDirect")
            if a and b and a.event == "school_login" and b.event == "queued_sso" and not order:
                order.append(pool.waiting[0].pub)
                a.page.evaluate("location.href='https://ieeexplore.ieee.org/'")
        self.tick = tick
        with patch.object(browser, "_goto_ieee", redirect):
            code, report = self.run_list([IEEE,sd])
        self.assertEqual(code, 0, report)
        self.assertEqual(order, ["IEEE Xplore"])
        self.assertEqual(seen, [LOGIN_URLS["ScienceDirect"]])
        self.assertEqual(report["peak_sso"],1)
        self.assertNotIn("school_login",report["results"][1])
        self.assertIn("queued_sso",report["results"][1]["stage_seconds"])

    def test_shared_external_probe_stays_outside_task_and_closes(self):
        self.center.remember(dict(publisher="Springer Nature Link", profile="shared", url=SPR,
                                  status="ready", checked=True, required_login=True, access_kind="available"))
        code, report = self.run_list([SPR+"b", IOP], force=False)
        self.assertEqual(code,0,report)
        self.assertEqual(report["ready"],2)
        self.assertEqual(report["total"],2)
        self.assertEqual(report["results"][0]["gate"], "sample")
        self.assertNotIn("checked",report["results"][0])
        self.assertEqual(report["probes"]["Springer Nature Link"]["url"],SPR)

    def test_inspection_timeout_reopens_just_one_work_page(self):
        from playwright.sync_api import TimeoutError
        from nature_downloader.workflow import process_article
        pages = []
        def inspect(ctx, url, *args, page, **kwargs):
            if url == SPR:
                pages.append(page)
                if len(pages) == 1:
                    current_lane.get().update("inspecting")
                    raise TimeoutError("sample inspection")
                self.assertTrue(pages[0].is_closed())
            return process_article(ctx, url, *args, page=page, **kwargs)
        with patch("nature_downloader.multi.process_article",inspect):
            code, report = self.run_list([SPR,IOP],force=False)
        self.assertEqual(code,0,report)
        self.assertEqual(report["ready"],2)
        self.assertEqual(len(pages),2)
        self.assertTrue(all(p.is_closed() for p in pages))
        self.assertEqual(report["results"][0]["preflight_retry"],"network_timeout")
        self.assertNotIn("preflight_retry",report["results"][1])

    def test_four_overlapping_checks_reuse_pages_and_no_pdf(self):
        original = self.serve
        def serve(route):
            route.request.frame.page.wait_for_timeout(350)
            original(route)
        self.serve = serve
        code, report = self.run_list([SPR, IOP, WS, APS, IEEE], auth_workers=4)
        self.assertEqual(max(map(len, self.observed)), 4)
        self.assertEqual(report["parallel_limit"], 4)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["ready"], 5)
        self.assertNotIn("waiting", report)

    def all_shared(self):
        return [SPR, IOP, APS, WS, IEEE, "https://doi.org/10.1145/3674151",
                "https://doi.org/10.1063/1.4903121", "https://doi.org/10.1038/s41566-026-01881-8",
                "https://doi.org/10.1364/JOSAB.35.000423", "https://doi.org/10.1093/qmath/haag034",
                "https://doi.org/10.1126/science.284.5421.1819", "https://doi.org/10.1016/j.physleta.2004.06.005",
                "https://doi.org/10.1080/09500340008244043", "https://doi.org/10.1002/andp.202000011"]
    def test_fourteen_logins_terms_and_consent_return_to_own_page(self):
        from nature_downloader import ustc_consent
        from nature_downloader.auth import wait_for_access
        from nature_downloader.ustc import RETURN_HOSTS
        from tests.test_ustc_consent import FORM, TERMS
        urls = self.all_shared()
        base = "https://idp.ustc.edu.cn/idp/profile/"
        targets = {}
        pages = set()
        def serve(route):
            dest = route.request.url
            body = "Home"
            if dest.startswith(base):
                stage, key = dest[len(base):].split("/")
                if stage == "terms":
                    body = TERMS.replace("document.title=event.submitter.value",
                        f"if(event.submitter.value=='Submit' && agree.checked) setTimeout(()=>location.href='{base}release/{key}',80)")
                else:
                    body = FORM.replace("document.title=this.duration.value",
                        f"if(this.duration.value=='changes') setTimeout(()=>location.href='{targets[key]}',80)")
            route.fulfill(content_type="text/html", body=body)
        self.serve = serve
        def inspect(ctx, url, root, resume, timeout, *, page, metrics, **kwargs):
            lane = current_lane.get()
            key = str(urls.index(url))
            targets[key] = APS if lane.pub == "APS" else "https://" + RETURN_HOSTS[lane.pub] + "/"
            pages.add(page)
            returned = wait_for_access(page, None, None, None, resume, timeout, "fixture",
                renew_platform=lane.pub, login_url=base+"terms/"+key)
            self.assertIs(returned, page)
            self.assertEqual(page.url, targets[key])
            metrics["access_kind"] = "available"
        with patch.multiple(ustc_consent, SETTING=Path(__file__), TERMS_SETTING=Path(__file__),
                            TERMS_PIN=self.root/"pin"), patch("nature_downloader.multi.process_article", inspect):
            code, report = self.run_list(urls, timeout=12, reauthenticate=True, auth_workers=14, sso_workers=14)
        self.assertEqual(code, 0, report)
        self.assertEqual(len(pages), 14)
        self.assertEqual(report["sso_limit"], 14)
        self.assertEqual(report["peak_sso"], 13)
        first = next(r for r in report["results"] if r["publisher"] == "Nature")
        self.assertEqual(report["school_checks"], [
            {"publisher": "Nature", "prompt": False, "next": "parallel"}])
        self.assertTrue(all(r is first or r["auth_timeline"]["slot_start"] >=
                            first["auth_timeline"]["returned"] for r in report["results"]))
        self.assertEqual(report["ready"], 14)
        for row in report["results"]:
            self.assertEqual(row["terms"], "terms_sent")
            self.assertEqual(row["consent"], "consent_sent")
            self.assertLess(row["auth_timeline"]["terms_sent"], row["auth_timeline"]["consent_sent"])
        self.assertTrue(all(p.is_closed() for p in pages))

    def test_fourteen_distinct_work_pages_retire_while_slow_page_is_open(self):
        urls = self.all_shared()
        pages = {}
        def inspect(ctx, url, root, resume, timeout, *, page, metrics, **kwargs):
            pages[url] = page
            page.goto("https://example.invalid/fixture")
            for _ in range(100):
                if len(pages) == 14:
                    break
                page.wait_for_timeout(50)
            self.assertEqual(len(pages), 14)
            if url == APS:
                for _ in range(100):
                    if len(ctx.pages) == 2:
                        break
                    page.wait_for_timeout(50)
                self.assertEqual(set(ctx.pages), {page, self.blank})
            metrics["access_kind"] = "available"
        with patch("nature_downloader.multi.process_article", inspect):
            code, report = self.run_list(urls)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["parallel_limit"], 14)
        self.assertEqual(report["peak_work_pages"], 14)
        self.assertNotIn("work_pages", report)
        self.assertEqual(len(set(pages.values())), 14)
        self.assertTrue(all(p.is_closed() for p in pages.values()))
        self.assertTrue(all(r["preflight_seconds"] > 0 for r in report["results"]))

    def test_direct_renewals_queue_before_opening_work_pages(self):
        original = self.serve
        entry = LOGIN_URLS["Springer Nature Link"]
        seen = []
        def serve(route):
            url = route.request.url
            if url == entry:
                seen.append(len(self.ctx.pages))
                return route.fulfill(content_type="text/html", body=
                    '<script>setTimeout(()=>location.href="https://link.springer.com/",400)</script>')
            if url == LOGIN_URLS["IOPscience"]:
                return route.fulfill(content_type="text/html", body=
                    '<script>setTimeout(()=>location.href="https://iopscience.iop.org/",100)</script>')
            original(route)
        self.serve = serve
        code, report = self.run_list([SPR, IOP], reauthenticate=True, auth_workers=14)
        self.assertEqual(code, 0, report)
        self.assertEqual(seen, [2])
        self.assertLessEqual(report["peak_work_pages"], 2)
        self.assertGreater(report["results"][1]["stage_seconds"]["queued_sso"], .3)

    def test_aps_search_overlaps_but_selection_waits_for_slot(self):
        original = self.serve
        picker = "https://wayfinder.openathens.net/test"
        def serve(route):
            url = route.request.url
            if url == LOGIN_URLS["Springer Nature Link"]:
                body = '<script>setTimeout(()=>location.href="https://link.springer.com/",1600)</script>'
            elif url == LOGIN_URLS["IOPscience"]:
                body = '<script>setTimeout(()=>location.href="https://iopscience.iop.org/",100)</script>'
            elif url == APS:
                body = (f'<a href="{picker}">Sign in via your Institution</a>'
                        '<a href="/pra/pdf/10.1103/PhysRevA.77.052319">PDF</a>')
            elif url == picker:
                body = ('<input type="search" oninput="document.querySelector(\'a\').hidden=false">'
                        f'<a hidden href="{APS}">University of Science and Technology of China</a>')
            else:
                return original(route)
            route.fulfill(content_type="text/html", body=body)
        self.serve = serve
        code, report = self.run_list([SPR, IOP, APS], reauthenticate=True)
        self.assertEqual(code, 0, report)
        first, last, aps = [r["auth_timeline"] for r in report["results"]]
        self.assertLess(aps["aps_ready"], first["slot_end"])
        self.assertGreaterEqual(aps["slot_start"], first["slot_end"])
        self.assertLess(aps["aps_return"], last["slot_start"])
        self.assertEqual(report["peak_sso"], 1)

    def add_school_pilot(self, serve, password=False):
        school = "https://idp.ustc.edu.cn/idp/profile/pilot"
        login = "https://id.ustc.edu.cn/test"
        def route(r):
            url = r.request.url
            if url == LOGIN_URLS["IEEE Xplore"]:
                target = login if password else school
            elif url == login:
                return r.fulfill(content_type="text/html", body='<input type=password>'
                    f'<script>setTimeout(()=>location.href="{school}",1100)</script>')
            elif url == school:
                target = "https://ieeexplore.ieee.org/xplore/home.jsp"
            else:
                return serve(r)
            r.fulfill(content_type="text/html", body=f'<script>setTimeout(()=>location.href="{target}",100)</script>')
        return route

    def test_cold_login_checks_reuse_before_fanout(self):
        original = self.serve
        school = "https://idp.ustc.edu.cn/idp/profile/reuse"
        def serve(route):
            dest = {LOGIN_URLS["Springer Nature Link"]: school,
                    school: "https://link.springer.com/",
                    LOGIN_URLS["IOPscience"]: "https://iopscience.iop.org/",
                    LOGIN_URLS["World Scientific"]: "https://www.worldscientific.com/"}.get(route.request.url)
            if not dest:
                return original(route)
            route.fulfill(content_type="text/html", body=f'<script>setTimeout(()=>location.href="{dest}",250)</script>')
        self.serve = self.add_school_pilot(serve, password=True)
        observed = []
        def tick(pool):
            if pool.waiting and pool.waiting[0].event == "school_login":
                observed.append(len(self.ctx.pages))
        self.tick = tick
        code, report = self.run_list([SPR, IOP, IEEE, WS], reauthenticate=True, sso_workers=4)
        self.assertEqual(code, 0, report)
        self.assertEqual(set(observed), {2})  # one working tab and a blank
        self.assertEqual([c["next"] for c in report["school_checks"]], ["confirm", "parallel"])
        second, iop, first, ws = [r["auth_timeline"] for r in report["results"]]
        self.assertLessEqual(first["returned"], second["slot_start"])
        self.assertLessEqual(second["returned"], min(iop["slot_start"], ws["slot_start"]))
        self.assertEqual(report["peak_sso"], 2)

    def test_stale_request_restarts_only_from_publisher_and_only_once(self):
        original = self.serve
        calls = []
        school = "https://idp.ustc.edu.cn/idp/profile/stale"
        def serve(route):
            url = route.request.url
            if url in (LOGIN_URLS["Springer Nature Link"], LOGIN_URLS["IOPscience"]):
                calls.append(url)
                target = ("https://link.springer.com/" if url == LOGIN_URLS["Springer Nature Link"]
                          and calls.count(url) == 2 else school)
                body = f'<script>setTimeout(()=>location.href="{target}",100)</script>'
            elif url == school:
                body = ("Sorry, it looks like there is a problem finding your session. "
                        "This error usually goes away if you try accessing your desired application again.")
            else:
                return original(route)
            route.fulfill(content_type="text/html", body=body)
        self.serve = serve
        code, report = self.run_list([SPR, IOP], reauthenticate=True, sso_workers=2)
        self.assertEqual(code, 2, report)
        self.assertEqual(report["peak_sso"], 1)
        self.assertEqual(calls, [LOGIN_URLS["Springer Nature Link"]]*2 + [LOGIN_URLS["IOPscience"]]*2)
        self.assertTrue(all(r["session_retry"] for r in report["results"]))
        self.assertEqual([r["status"] for r in report["results"]], ["ready", "needs_action"])

    def test_two_sso_slots_keep_denial_local(self):
        original = self.serve
        def serve(route):
            url = route.request.url
            if url == LOGIN_URLS["Springer Nature Link"]:
                body = '<script>setTimeout(()=>location.href="https://link.springer.com/",800)</script>'
            elif url == LOGIN_URLS["IOPscience"]:
                body = '<script>setTimeout(()=>location.href="https://iopscience.iop.org/",150)</script>'
            elif url == "https://iopscience.iop.org/":
                return route.fulfill(status=403, content_type="text/html", body="Denied")
            else:
                return original(route)
            route.fulfill(content_type="text/html", body=body)
        self.serve = self.add_school_pilot(serve)
        code, report = self.run_list([SPR, IOP, IEEE], reauthenticate=True, sso_workers=2)
        self.assertNotEqual(code, 0)
        self.assertEqual(report["peak_sso"], 2)
        good, bad, pilot = report["results"]
        self.assertTrue(pilot["checked"])
        self.assertTrue(good["checked"])
        self.assertFalse(bad.get("checked"))
        self.assertLess(bad["auth_timeline"]["slot_end"], good["auth_timeline"]["slot_end"])

    def test_denied_school_request_does_not_restart_or_enable_parallelism(self):
        original = self.serve
        entries = []
        def serve(route):
            url = route.request.url
            if url in (LOGIN_URLS["Springer Nature Link"], LOGIN_URLS["IOPscience"]):
                entries.append(url)
                return route.fulfill(content_type="text/html", body=
                    '<script>setTimeout(()=>location.href="https://idp.ustc.edu.cn/idp/profile/test",80)</script>')
            if url.startswith("https://idp.ustc.edu.cn/"):
                return route.fulfill(status=403, content_type="text/html", body=
                    "There is a problem finding your session. Try accessing your desired application again.")
            original(route)
        self.serve = serve
        code, report = self.run_list([SPR, IOP], reauthenticate=True, sso_workers=2)
        self.assertNotEqual(code, 0)
        self.assertEqual(len(entries), 2)
        self.assertEqual(report["peak_sso"], 1)
        self.assertTrue(all(r["code"] == "access_denied" and not r.get("session_retry")
                            for r in report["results"]))

    def test_handoff_releases_before_slow_landing(self):
        original = self.serve
        idp = "https://idp.ustc.edu.cn/idp/profile/test"
        handoff = "https://sp.springer.com/fixture"
        def serve(route):
            dest = {LOGIN_URLS["Springer Nature Link"]: (idp, 80),
                    idp: (handoff, 750),
                    handoff: ("https://link.springer.com/", 1000),
                    LOGIN_URLS["IOPscience"]: ("https://iopscience.iop.org/", 100)}.get(route.request.url)
            if not dest:
                return original(route)
            route.fulfill(content_type="text/html", body=
                f'<script>setTimeout(()=>location.href="{dest[0]}",{dest[1]})</script>')
        self.serve = serve
        with patch("nature_downloader.ustc_consent.Consent.advance",
                   lambda self, tab: "consent_sent" if tab.url == idp else None):
            code, report = self.run_list([SPR, IOP], reauthenticate=True)
        self.assertEqual(code, 0, report)
        first, second = [r["auth_timeline"] for r in report["results"]]
        self.assertEqual(report["results"][0]["slot_release"], "publisher_request")
        self.assertGreaterEqual(second["slot_start"], first["publisher_request"])
        self.assertLess(second["slot_start"], first["returned"])

    def test_overlapping_consent_and_reversed_returns_use_own_pages(self):
        from tests.test_ustc_consent import FORM
        original = self.serve
        base = "https://idp.ustc.edu.cn/idp/profile/"
        destinations = {"one": ("https://link.springer.com/", 1000),
                        "two": ("https://iopscience.iop.org/", 100)}
        pages = {}
        def serve(route):
            url = route.request.url
            if url in (LOGIN_URLS["Springer Nature Link"], LOGIN_URLS["IOPscience"]):
                key = "one" if url == LOGIN_URLS["Springer Nature Link"] else "two"
                pages[key] = route.request.frame.page
                body = f'<script>setTimeout(()=>location.href="{base}{key}",100)</script>'
            elif url.startswith(base):
                target, delay = destinations[url.removeprefix(base)]
                body = FORM.replace("document.title=this.duration.value",
                    f"if(this.duration.value=='changes') setTimeout(()=>location.href='{target}',{delay})")
            else:
                return original(route)
            route.fulfill(content_type="text/html", body=body)
        self.serve = self.add_school_pilot(serve)
        with patch("nature_downloader.ustc_consent.SETTING", Path(__file__)):
            code, report = self.run_list([SPR, IOP, IEEE], reauthenticate=True, sso_workers=2)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["peak_sso"], 2)
        self.assertIsNot(pages["one"], pages["two"])
        first, second, pilot = [r["auth_timeline"] for r in report["results"]]
        self.assertLessEqual(pilot["returned"], first["slot_start"])
        self.assertLess(first["consent_sent"], second["returned"])
        self.assertLess(second["returned"], first["slot_end"])
        self.assertNotIn(base, json.dumps(report))

    def optica_doi_challenge(self, returned_doi):
        doi = "10.1364/OL.417851"
        target = "https://opg.optica.org/ol/abstract.cfm?uri=ol-45-1-111"
        original = self.serve
        def serve(route):
            if "doi.org" in route.request.url:
                route.fulfill(status=403, headers={"cf-mitigated":"challenge"},
                              content_type="text/html",body="Offline challenge fixture")
            elif route.request.url == target:
                route.fulfill(content_type="text/html",body=f"""
                    <meta name="citation_doi" content="{returned_doi}">
                    <div>Accessible</div>
                    <a href="/ol/viewmedia.cfm?uri=ol-45-1-111">PDF</a>""")
            else:
                original(route)
        self.serve = serve
        waiting = []
        def tick(pool):
            if pool.waiting and not waiting:
                self.assertEqual(pool.selected.pub, "Optica Publishing Group")
                self.assertIs(pool.shown, pool.selected.page)
                waiting.append(pool.selected.event)
                pool.selected.page.goto(target)
        self.tick = tick
        result = self.run_list(["https://doi.org/"+doi, IOP])
        self.assertEqual(waiting, ["verification"])
        return result

    def test_optica_doi_challenge_returns_to_same_paper(self):
        code, report = self.optica_doi_challenge("10.1364/OL.417851")
        self.assertEqual(code, 0, report)
        self.assertEqual(report["ready"], 2)
        self.assertTrue(report["results"][0]["verification_passed"])

    def test_optica_doi_challenge_rejects_other_paper(self):
        code, report = self.optica_doi_challenge("10.1364/OL.111111")
        self.assertEqual(code, 1, report)
        self.assertEqual(report["ready"], 1)
        self.assertFalse(report["results"][0].get("verification_passed"))

    def test_verification_queue_focus_skip_and_automatic_advance(self):
        original = self.serve
        pending = {SPR, IOP, WS}
        def serve(route):
            url = route.request.url
            if url in pending:
                pending.remove(url)
                route.fulfill(status=403, headers={"cf-mitigated":"challenge"},
                              content_type="text/html", body="Local waiting fixture")
            else:
                original(route)
        self.serve = serve
        sequence = []
        def tick(pool):
            if not pool.waiting:
                return
            t = self.center.snapshot()["task"]
            if len(sequence) == 0 and len(t["waiting"]) == 3:
                self.assertFalse(self.center.command(t["token"], "focus:Not a publisher"))
                sequence.append(t["waiting"][-1])
                self.assertTrue(self.center.command(t["token"], "focus:"+sequence[0]))
            elif len(sequence) == 1 and t["current"] == sequence[0]:
                self.assertIs(pool.shown, pool.selected.page)
                self.assertTrue(self.center.command(t["token"], "skip"))
                sequence.append("skipped")
            elif len(sequence) == 2 and len(t["waiting"]) == 2:
                sequence.append(t["current"])
                pool.selected.page.reload()
            elif len(sequence) == 3 and len(t["waiting"]) == 1:
                self.assertNotEqual(t["current"], sequence[2])
                sequence.append(t["current"])
                pool.selected.page.reload()
        self.tick = tick
        code, report = self.run_list([SPR, IOP, WS, APS])
        self.assertEqual(code, 2)
        self.assertEqual(len(sequence), 4)
        self.assertEqual(report["ready"], 3, report)
        skipped = [r for r in report["results"] if r.get("skipped")]
        self.assertEqual([r["publisher"] for r in skipped], [sequence[0]])
        self.assertEqual(skipped[0]["skip_event"], "verification")

    def test_sso_serial_and_parallel_returns(self):
        signins = {LOGIN_URLS["Springer Nature Link"]: (SPR, "https://link.springer.com/"),
                   LOGIN_URLS["IOPscience"]: (IOP, "https://iopscience.iop.org/")}
        opened, granted, checks = [], set(), []
        original = self.serve
        def serve(route):
            url = route.request.url
            if url in signins:
                opened.append(url)
                home = signins[url][1]
                route.fulfill(content_type="text/html",
                              body=f'<script>setTimeout(()=>location.href="{home}",350)</script>')
            elif url in (SPR, IOP) and url not in granted:
                body = ('<meta name="access" content="no"><a href="#">Log in via an institution</a>'
                        if url == SPR else '<a href="#">Institutional login</a>')
                route.fulfill(content_type="text/html", body=body)
            else:
                for article, home in signins.values():
                    if url == home:
                        granted.add(article)
                if url in (SPR, IOP):
                    checks.append(url)
                original(route)
        self.serve = serve
        max_signins = []
        def tick(pool):
            max_signins.append(len(opened)-len(granted))
        self.tick = tick
        code, report = self.run_list([SPR, IOP])
        self.assertEqual(code, 0, report)
        self.assertEqual(max(max_signins), 1)
        self.assertCountEqual(checks, [SPR, IOP])
        self.assertTrue(all(r["login_confirmed"] for r in report["results"]))

    def test_cancel_pending_verifications(self):
        self.serve = lambda r: r.fulfill(status=403, headers={"cf-mitigated":"challenge"},
                                        content_type="text/html", body="Waiting")
        def tick(pool):
            if len(pool.waiting) == 2:
                (self.root/"batch"/"cancel.request").touch()
        self.tick = tick
        code, report = self.run_list([SPR, IOP])
        self.assertEqual(code, 130)
        self.assertEqual(report["status"], "cancelled")

    def test_closing_one_page_does_not_abort_the_other_or_leave_popups(self):
        original = self.serve
        def serve(route):
            if route.request.url == SPR:
                route.fulfill(status=403, headers={"cf-mitigated":"challenge"},
                              content_type="text/html", body="Waiting")
            else:
                route.request.frame.page.wait_for_timeout(450)
                original(route)
        self.serve = serve
        seen = []
        def tick(pool):
            if not seen and pool.waiting:
                page = pool.selected.page
                with page.expect_popup(timeout=3000) as popup:
                    page.evaluate("() => {window.open('about:blank')}")
                seen.append(popup.value)
                page.close()
        self.tick = tick
        code, report = self.run_list([SPR, IOP, APS], auth_workers=2)
        self.assertEqual(code, 1)
        self.assertEqual(report["ready"], 2, report)
        self.assertEqual(report["failed"], [1])
        self.assertTrue(seen[0].is_closed())

    def test_download_begins_after_all_parallel_tabs_have_closed(self):
        delivered = []
        def batch(urls, folder, timeout, **kwargs):
            self.assertIsNone(timeout)
            self.assertEqual(self.ctx.pages, [self.blank])
            self.assertIsNone(current_lane.get())
            task = self.center.snapshot()["task"]
            self.assertEqual(task["phase"], "downloading")
            self.assertEqual(task["inflight"], {})
            self.assertEqual(task["waiting"], [])
            delivered.extend(urls)
            return 0, {}, dict(results=[dict(index=1, status="ok")])
        with patch("nature_downloader.multi.execute_batch", batch):
            code, report = self.run_list([SPR, IOP, APS], preflight_only=False)
        self.assertEqual(code, 0, report)
        self.assertEqual(delivered, [SPR, IOP, APS])
