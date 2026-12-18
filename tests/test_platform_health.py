"""Regression coverage for shared routing and per-publisher stop policies, offline."""
from contextlib import nullcontext
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from nature_downloader import browser
from nature_downloader.auth import AuthenticationRequired
from nature_downloader.batch import execute_batch
from nature_downloader.jobs import status_label
from nature_downloader.permissions import Permissions
from nature_downloader.resolver import TaskError

OPT = "Optica Publishing Group"
SPR = "Springer Nature Link"
IEEE = "IEEE Xplore"
SAMPLE = "https://doi.org/10.1007/s11128-019-2229-2"


class PlatformHealth(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ctx = MagicMock()
        self.ctx.pages = [MagicMock()]
        self.ctx.new_page.side_effect = lambda: MagicMock(is_closed=lambda:False)

    def batch(self, pub, deliver, **kw):
        urls = [f"https://doi.org/10.1364/oe.22.00654{i}" if pub == OPT else
                f"https://ieeexplore.ieee.org/document/80307{i}/" if pub == IEEE else
                f"https://doi.org/10.1007/s11128-019-2229-{i}" for i in range(3, 8)]
        with patch("nature_downloader.batch.process_article", side_effect=deliver), patch(
                "nature_downloader.batch.native_pdf_batch",return_value=nullcontext()):
            return execute_batch(urls, self.root, None, context=self.ctx, planned_platform=pub, **kw)[2]

    def test_shared_launch_scopes_route_even_if_springer_starts_it(self):
        with patch("nature_downloader.browser.getproxies",return_value={"https":"http://localhost:7897"}), patch(
            "nature_downloader.browser._optica_verification_status",side_effect=[ssl.SSLEOFError(),200]), patch(
            "cloakbrowser.license.resolve_license_key",return_value="test"), patch(
            "cloakbrowser.launch_persistent_context") as launch:
            with browser._cloak_browser_session(SPR, shared=True, optica_needed=True) as ctx:
                self.assertEqual(browser.check_optica_health(ctx), "ok")
            self.assertEqual(launch.call_args.kwargs["proxy"]["bypass"],browser.OPTICA_VERIFICATION_HOST)

    def test_deny_never_changes_route(self):
        for status in (403, 420, 429):
            with patch.object(browser, "_optica_verification_status", return_value=status) as head:
                proxy = "http://localhost:8888"
                route, state = browser.optica_route(proxy)
                self.assertEqual(route, proxy)
                self.ctx._optica_health = {"state":state, "proxy":route}
                with self.assertRaises(browser.AccessStopped):
                    browser.check_optica_health(self.ctx, refresh=True)
                head.assert_called_once()

    def test_optica_one_retry_only(self):
        def fail(*args, **kwargs):
            raise browser.VerificationNetworkError()
        r = self.batch(OPT,fail)
        self.assertEqual(len(r["results"]),1)
        self.assertEqual(len(r["results"][0]["attempts"]),2)
        self.assertEqual(r["phase"],"stopped")

    def test_optica_recovery_and_experimental_tabs(self):
        tabs=[]
        def deliver(ctx,url,folder,*args,metrics,page,**kw):
            tabs.append(page)
            if len(tabs) == 1:
                raise browser.VerificationNetworkError()
            metrics.update(continued_directly=page._paper_continue,article_doi=url, pdf_sha256=url)
            return folder/"a.pdf"
        with patch.dict("os.environ", {"PAPER_LIBRARIAN_OPTICA_TABS":"compare"}):
            r = self.batch(OPT,deliver)
        self.assertEqual(r["downloaded"],5)
        self.assertIsNot(tabs[0],tabs[1])
        self.assertIs(tabs[1],tabs[2])
        self.assertIsNot(tabs[2],tabs[3])
        self.assertTrue(r["results"][0]["verification_retry"])

    def test_optica_no_challenge_retry(self):
        def challenge(*a,**kw):
            raise browser.BrowserVerificationRequired("manual")
        r = self.batch(OPT,challenge)
        self.assertEqual(len(r["results"][0]["attempts"]),1)
        self.assertEqual(r["status"],"needs_action")

    def test_subscription_is_article_scoped(self):
        def deliver(ctx,url,folder,*args,metrics,**kw):
            if kw.get("check_only"):
                metrics["access_kind"]="available"
            elif url.endswith("-3"):
                raise AuthenticationRequired("login")
            else:
                return folder/"a.pdf"
        r = self.batch(SPR,deliver,subscription_sample=SAMPLE)
        self.assertEqual(r["downloaded"],4)
        self.assertEqual(r["results"][0]["code"],"article_entitlement")
        self.assertEqual(r["phase"],"complete")
        self.assertEqual(r["status"],"needs_action")

    def test_open_sample_cannot_confirm_subscription(self):
        def deliver(*args, metrics, **kw):
            if kw.get("check_only"):
                metrics["access_kind"]="open"
            else:
                raise AuthenticationRequired("login")
        r=self.batch(SPR,deliver,subscription_sample=SAMPLE)
        self.assertEqual(len(r["results"]),1)
        self.assertEqual(r["phase"],"stopped")

    def test_ieee_errors_stop_and_diagnose(self):
        def deliver(*args,metrics,**kw):
            metrics["access_kind"]="unknown"
            raise TaskError("missing PDF")
        r=self.batch(IEEE,deliver)
        self.assertEqual(len(r["results"]),3)
        self.assertTrue(r["serial_only"])
        self.assertEqual(r["stop_reason"],"ieee_anomalies")

    def test_ieee_reader_missing_controls_and_recovery(self):
        from nature_downloader.ieee import DeliveryGuard
        state = {}
        guard = DeliveryGuard(state)
        first = dict(index=1, status="error", code="download_failed",
                     metrics={"pdf_attempts":[{"status":"error"}], "access_kind":"available"})
        self.assertFalse(guard.observe(first))
        self.assertEqual(first["code"],"ieee_reader_failure")
        timeout = dict(index=2, status="error", code="ieee_controls_missing", metrics={})
        self.assertFalse(guard.observe(timeout))
        self.assertTrue(state["serial_only"])
        self.assertTrue(timeout["metrics"]["ieee_controls"]["timeout"])
        self.assertFalse(guard.observe(dict(status="ok",metrics={})))
        self.assertEqual(guard.streak, 0)
        self.assertTrue(state["serial_only"])

    def test_optica_refresh_refusal_prevents_article_retry(self):
        self.ctx._optica_health = dict(state="ok",route="configured",proxy="http://localhost:7897")
        def fail(*args,**kwargs):
            raise browser.VerificationNetworkError()
        with patch.object(browser, "_optica_verification_status", return_value=429) as head:
            report=self.batch(OPT,fail)
        head.assert_called_once()
        self.assertEqual(report["results"][0]["code"],"rate_limited")
        self.assertEqual(len(report["results"]),1)

    def test_ieee_doi_error_is_local(self):
        def deliver(*args,**kw):
            raise TaskError("404")
        r=self.batch(IEEE,deliver)
        self.assertEqual(len(r["results"]),5)
        self.assertNotIn("serial_only",r)

    def test_identity_survives_service_failure_and_paused_rows(self):
        center=Permissions(self.root)
        row=dict(publisher=SPR,profile="shared",url=SAMPLE,status="ready",checked=True,
                 login_confirmed=True,access_kind="available")
        center.remember(row)
        center.remember(dict(row,code="article_entitlement",status="needs_action",login_confirmed=False))
        self.assertEqual(center.observation(SPR,"shared")["state"],"login")
        center.remember(dict(row,code="verification_network_error",status="error",login_confirmed=False))
        paused=dict(row,blocked_by_sample=True)
        center.remember(paused)
        self.assertEqual(status_label(paused,"error"),"未尝试")
        dims=next(i for i in center.snapshot()["items"] if i["pub"]==SPR and i["default"])["dimensions"]
        self.assertEqual(dims["identity"]["value"],"已确认")
        self.assertEqual(dims["network"]["value"],"验证域异常")
        self.assertEqual(dims["article"]["value"],"单篇待核实")
