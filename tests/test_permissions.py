"""Isolated local center, never touches live profiles or publisher sites."""
import csv
import json
import threading
from contextlib import contextmanager, redirect_stdout
from http.client import HTTPConnection
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch, Mock

from playwright.sync_api import sync_playwright

from nature_downloader.auth import AuthenticationRequired
from nature_downloader.multi import run_multi
from nature_downloader.permission_server import Panel, probe
from nature_downloader.permissions import Permissions, FRESH, Busy
from tests.test_multi import SPR, IOP

PUB = "Springer Nature Link"


class CenterTest(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.center = Permissions(self.root/"center")
        self.calls = []
        self.kind = "available"
        self.event = None

        @contextmanager
        def browser(**kwargs):
            yield Mock()

        def check(ctx, url, folder, resume, timeout, **kw):
            self.assertTrue(kw["check_only"])
            self.calls.append(url)
            kw["metrics"]["access_kind"] = self.kind
            if self.event:
                self.event(ctx, resume)
        for name, fn in [("browser_session",browser),("process_article",check)]:
            mock = patch("nature_downloader.multi."+name,fn)
            mock.start()
            self.addCleanup(mock.stop)

    def run_task(self, *urls, only=True, **opts):
        source = self.root/"list.csv"
        with source.open("w",newline="") as f:
            w = csv.writer(f)
            w.writerow(["url","journal"])
            for n,url in enumerate(urls):
                w.writerow([url,"Journal "+str(n)])
        with redirect_stdout(StringIO()):
            run_multi(source, self.root/"results", 4, center=self.center, platform_auth=True,
                      preflight_only=only, **opts)
        return json.loads((self.root/"results/multi-results.json").read_text(encoding="utf8"))

    def test_optica_recent_record_checked_in_download_session(self):
        url = "https://doi.org/10.1364/cleo_at.2025.aa103_6"
        self.run_task(url)
        self.assertEqual(self.calls, [url])
        with patch("nature_downloader.multi._download",return_value=None):
            self.run_task(url,only=False)
        self.assertEqual(self.calls, [url,url])

    def test_optica_smart_check_revisits_even_inside_fresh_window(self):
        url = "https://doi.org/10.1364/JOSAB.35.000423"
        self.run_task(url)
        report = self.run_task(url)
        self.assertEqual(self.calls, [url,url])
        self.assertTrue(report["results"][0]["checked"])
        self.assertNotEqual(report["results"][0].get("gate"),"cached")

    def test_one_live_gate_per_platform_and_batch_even_on_same_profile(self):
        report = self.run_task(SPR,SPR+"b",SPR+"c",IOP)
        self.assertEqual(self.calls,[SPR,IOP])
        self.assertEqual(report["ready"],4)
        self.assertNotIn("checked",report["results"][1])
        r = self.run_task(SPR+"c",IOP)
        self.assertEqual(self.calls,[SPR,IOP,SPR+"c",IOP])
        self.assertTrue(all(i.get("checked") for i in r["results"]))
        self.run_task(SPR,individual=True)
        self.assertEqual(len(self.calls),5)
        with patch("nature_downloader.permissions.time",return_value=10**10):
            self.assertEqual(self.center.observation(PUB,"shared")["state"],"stale")
            self.run_task(SPR)
        self.assertEqual(len(self.calls),6)
        self.assertIsNone(self.center.snapshot()["task"])

    def test_representative_prefers_known_non_open_candidate_and_keeps_order(self):
        self.kind = "open"
        self.run_task(SPR)
        self.kind = "available"
        report = self.run_task(SPR,SPR+"b")
        self.assertEqual(self.calls,[SPR,SPR+"b"])
        self.assertEqual(report["results"][0]["url"],SPR)
        self.assertEqual(report["results"][0]["gate"],"open")
        self.assertTrue(report["results"][1]["checked"])

    def test_recheck_refreshes_observation_without_skipping_next_batch(self):
        login = dict(publisher=PUB, profile="shared", journal="Journal 0", status="ready",
                     checked=True, login_confirmed=True, access_kind="available", url=SPR)
        start = 1_800_000_000
        with patch("nature_downloader.permissions.time", return_value=start):
            self.center.remember(login)
        checked = start + FRESH - 15
        with patch("nature_downloader.permissions.time", return_value=checked):
            self.run_task(SPR, force=True)
        with patch("nature_downloader.permissions.time", return_value=start + FRESH + 60):
            result = self.run_task(SPR)
            self.assertTrue(result["results"][0]["checked"])
            self.assertEqual(self.calls, [SPR, SPR])
            info = self.center.observation(PUB, "shared")
            self.assertEqual((info["state"], info["stamp"]), ("available", start + FRESH + 60))
            platform = next(i for i in self.center.snapshot()["items"]
                            if i["pub"] == PUB and i["profile"] == "shared")
            self.assertEqual(platform["journals"][0]["stamp"], info["stamp"])
        with patch("nature_downloader.permissions.time", return_value=info["stamp"] + FRESH):
            self.assertEqual(self.center.observation(PUB, "shared")["state"], "stale")

    def test_open_never_proves_subscription(self):
        self.kind = "open"
        result = self.run_task(SPR,SPR+"b")
        self.assertTrue(all(r.get("checked") for r in result["results"]))
        self.assertEqual(result["ready"],2)
        self.assertEqual(self.center.observation(PUB,"shared")["state"],"open")
        known = self.run_task(SPR,SPR+"b")
        self.assertEqual([r["gate"] for r in known["results"]],["open","open"])
        self.assertEqual(len(self.calls),2)
        self.run_task("https://arxiv.org/abs/2204.00781")
        self.assertEqual(len(self.calls),2)

    def pin(self, url=SPR):
        self.center.remember(dict(publisher=PUB, profile="shared", journal="Paywall",
                                  url=url, status="ready", checked=True,
                                  required_login=True, access_kind="available"))

    def test_external_sample_checks_once_outside_results_and_never_downloads(self):
        self.pin()
        self.pin(SPR+"z")
        urls = [SPR+str(n) for n in range(100)]
        report = self.run_task(*urls, planned=True)
        self.assertEqual(self.calls,[SPR])
        self.assertEqual([r["url"] for r in report["results"]],urls)
        self.assertEqual(report["ready"],100)
        self.assertTrue(all(r["gate"] == "sample" and not r.get("checked") for r in report["results"]))
        self.assertTrue(report["probes"][PUB]["checked"])
        def deliver(links, *args, **kwargs):
            self.assertEqual(links,urls[:2])
            return 0,{},dict(results=[dict(index=i,status="ok") for i in (1,2)])
        with patch("nature_downloader.multi.execute_batch",side_effect=deliver) as download:
            self.run_task(*urls[:2],only=False)
        download.assert_called_once()
        self.assertEqual(self.calls,[SPR,SPR])

    def test_open_bypasses_pin_and_forced_recheck_uses_explicit_url(self):
        self.pin()
        link = SPR+"b"
        self.kind = "open"
        self.run_task(link,force=True)
        self.calls.clear()
        report = self.run_task(link)
        self.assertEqual(self.calls,[])
        self.assertEqual(report["results"][0]["gate"],"open")
        self.run_task(link,force=True)
        self.assertEqual(self.calls,[link])

    def test_newly_open_pin_retires_and_checks_real_article(self):
        self.pin()
        self.kind = "open"
        self.event = lambda *_: setattr(self,"kind","available")
        r = self.run_task(SPR+"b",SPR+"c")
        self.assertEqual(self.calls,[SPR,SPR+"b"])
        self.assertEqual(r["ready"],2)
        self.run_task(SPR+"d")
        self.assertEqual(self.calls[-1],SPR+"d")

    def test_probe_login_checks_actual_need_before_prompt(self):
        self.pin()
        def on_check(*args):
            if len(self.calls) == 1:
                self.kind = "open"
                raise AuthenticationRequired("login")
        self.event = on_check
        r = self.run_task(SPR+"b")
        self.assertEqual(self.calls,[SPR,SPR+"b"])
        self.assertEqual(r["ready"],1)
        self.assertEqual(r["results"][0]["access_kind"],"open")

    def test_probe_limit_stops_platform_without_fake_article(self):
        from nature_downloader.browser import RateLimited
        self.pin()
        self.event = Mock(side_effect=RateLimited("limit"))
        report = self.run_task(SPR+"b",SPR+"c")
        self.assertEqual(self.calls,[SPR])
        self.assertEqual(report["failed"],[1,2])
        self.assertTrue(all(r["code"]=="rate_limited" for r in report["results"]))

    def test_fixed_sample_seed_is_not_a_login_and_does_not_revive_retired_url(self):
        self.center.seed_catalog(self.root)
        fixed = self.center.fixed_sample(PUB)
        self.assertEqual(self.center.observation(PUB, "shared")["state"], "unknown")
        self.center.remember(dict(publisher=PUB, profile="shared", url=fixed["url"],
                                  checked=True, status="ready", access_kind="open"))
        self.center.seed_catalog(self.root)
        self.assertIsNone(self.center.fixed_sample(PUB))

    def test_observed_paywall_plus_access_needed_and_open_record_can_expire(self):
        self.run_task(SPR)
        self.assertIsNone(self.center.fixed_sample(PUB))
        self.center.remember(dict(publisher=PUB, profile="shared", url=SPR,
                                  status="needs_action",code="authentication_required"))
        self.assertEqual(self.center.fixed_sample(PUB)["url"], SPR)
        self.kind = "open"
        self.run_task(SPR,force=True)
        self.assertIn(SPR,self.center.known_open(PUB))
        self.center.remember(dict(publisher=PUB, profile="shared", url=SPR,
                                  status="needs_action",code="authentication_required"))
        self.assertNotIn(SPR,self.center.known_open(PUB))
        self.assertIsNone(self.center.fixed_sample(PUB))

    def test_open_then_available_only_admits_rest_after_non_open_evidence(self):
        self.kind = "open"
        self.event = lambda *_: setattr(self, "kind", "available")
        report = self.run_task(SPR,SPR+"b",SPR+"c")
        self.assertEqual(self.calls,[SPR,SPR+"b"])
        self.assertEqual([r.get("access_kind") for r in report["results"]], ["open","available",None])
        self.assertEqual(report["results"][2]["gate"], "platform")

    def test_open_stays_ready_when_next_article_needs_login(self):
        self.kind = "open"
        def on_check(*args):
            if len(self.calls) == 2:
                raise AuthenticationRequired("login")
        self.event = on_check
        report = self.run_task(SPR,SPR+"b",SPR+"c")
        self.assertEqual(report["ready"],1)
        self.assertEqual(report["deferred"],[2,3])

    def test_recent_login_cannot_mask_a_new_login_requirement(self):
        self.center.remember(dict(publisher=PUB, profile="shared", status="ready",
                                  checked=True, login_confirmed=True, access_kind="available", url=SPR))
        self.event = Mock(side_effect=AuthenticationRequired("login"))
        with patch("nature_downloader.multi._download") as download:
            report = self.run_task(SPR,SPR+"b",only=False)
        download.assert_not_called()
        self.assertEqual(report["deferred"],[1,2])
        self.assertEqual(self.center.observation(PUB,"shared")["state"],"login_needed")

    def test_open_article_cannot_hide_an_unfinished_check_in_queue(self):
        ready = dict(publisher=PUB, status="ready", access_kind="open", checked=True)
        with self.center.task():
            for state in ("pending", "needs_action", "error"):
                other = dict(publisher=PUB, status=state)
                for rows in ([ready, other], [other, ready]):
                    self.center.publish(dict(status="running", phase="preflight", results=rows,
                                             preflight_only=False), None, None, None)
                    self.assertEqual(self.center.snapshot()["task"]["queue"][PUB]["state"], state)

    def test_manual_smart_probe_prefers_restricted_sample_over_newer_open_article(self):
        row = dict(publisher=PUB, profile="shared", url=SPR, journal="A",
                   status="needs_action", code="authentication_required", access_kind="needs_auth")
        self.center.remember(row)
        self.center.remember(dict(row, url=SPR+"b", journal="B", status="ready",
                                  checked=True, code=None, access_kind="open"))
        self.assertEqual(self.center.sample(PUB)["url"], SPR)
        self.assertEqual(self.center.sample(PUB, "B")["url"], SPR+"b")

    def test_skip_during_login_and_ignore_stale_click(self):
        def event(ctx,resume):
            ctx._paper_auth_event("login")
            t=self.center.snapshot()["task"]
            self.assertEqual(t["current"],PUB)
            self.assertEqual(t["event"],"login")
            self.assertTrue(self.center.command(t["token"],"skip"))
            self.assertFalse(self.center.command(t["token"],"resume"))
            self.event=None
            resume()
        self.event=event
        a=self.run_task(SPR,SPR+"b",IOP)
        self.assertEqual(a["deferred"],[1,2])
        self.assertEqual(self.calls,[SPR,IOP])
        self.assertTrue(a["results"][1]["skipped"])
        self.assertEqual(self.center.observation(PUB,"shared")["state"],"login_needed")
        self.assertEqual(self.run_task(SPR)["ready"],1)
        self.assertEqual(self.calls,[SPR,IOP,SPR])

    def test_unattended_expiry_reopens_gate(self):
        self.run_task(SPR)
        def deliver(urls, folder, timeout, **kwargs):
            self.assertIsNone(timeout)
            self.assertEqual(self.center.snapshot()["task"]["phase"],"downloading")
            return 2,{},dict(results=[dict(index=1,status="needs_action",code="authentication_required")])
        with patch("nature_downloader.multi.execute_batch",deliver):
            result=self.run_task(SPR,SPR+"b",only=False)
        self.assertEqual(result["deferred"],[1,2])
        self.assertEqual(self.center.observation(PUB,"shared")["state"],"login_needed")
        self.run_task(SPR)
        self.assertEqual(self.calls,[SPR,SPR,SPR])

    def test_transient_preflight_once_without_repeating_login(self):
        from playwright.sync_api import TimeoutError
        self.event = Mock(side_effect=[TimeoutError("inspect"), None])
        done = self.run_task(SPR,SPR+"b")
        self.assertEqual(self.calls,[SPR,SPR])
        self.assertEqual(done["ready"],2)
        self.assertEqual(done["results"][0]["preflight_retry"],"network_timeout")
        self.event = Mock(side_effect=TimeoutError("inspect"))
        failed = self.run_task(SPR,SPR+"b")
        self.assertEqual(self.event.call_count,2)
        self.assertEqual(failed["failed"],[1,2])
        def login(ctx, resume):
            ctx._paper_auth_event("login")
            raise TimeoutError("login")
        self.event = Mock(side_effect=login)
        self.run_task(SPR)
        self.assertEqual(self.event.call_count,1)

    def test_temporary_gateway_error_retry_respects_refusals_and_cooldowns(self):
        from nature_downloader.browser import check_status
        for status, retry_after, expected in [(502,None,2), (504,None,2), (502,"120",1),
                                               (403,None,1), (404,None,1), (429,"60",1)]:
            with self.subTest(status=status, retry_after=retry_after):
                self.event = Mock(side_effect=lambda *_: check_status(
                    status, "打开论文网页", retry_after=retry_after))
                self.run_task(SPR)
                self.assertEqual(self.event.call_count,expected)

    def test_standalone_check_is_fresh_and_does_not_download(self):
        self.run_task(SPR)
        s=self.center.sample(PUB)
        self.assertEqual(s["url"],SPR)
        with redirect_stdout(StringIO()):
            self.assertEqual(probe(self.center,s,"shared",False),0)
        self.assertEqual(self.calls,[SPR,SPR])
        self.assertFalse(list(self.root.rglob("*.pdf")))
        with self.center.task():
            with self.assertRaises(Busy):
                with self.center.task():
                    self.fail()

    def test_shared_delivery_honors_existing_server_deadline_without_copying_access(self):
        from datetime import datetime, timedelta, timezone
        from nature_downloader.permissions import CATALOG
        until = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        for pub in ("MDPI", "Trusted PDF", "LMU edoc", "De Gruyter Brill"):
            self.center.remember(dict(publisher=pub, profile="individual", status="error",
                                      code="rate_limited", retry_not_before_utc=until))
            result = self.run_task(CATALOG[pub]["url"])["results"][0]
            self.assertEqual(result["profile"], "shared")
            self.assertEqual(result["code"], "rate_limited")
            self.assertEqual(result["retry_not_before_utc"], until)
            self.assertEqual(self.center.observation(pub, "shared")["state"], "unknown")
        self.assertFalse(self.calls)

    def test_verified_profiles_default_to_shared_without_copying_observations(self):
        promoted = {"Science", "Optica Publishing Group", "ACM Digital Library",
                    "Oxford Academic", "World Scientific"}
        self.center.remember(dict(publisher="Science", profile="individual", status="ready",
                                  checked=True, login_confirmed=True, access_kind="available"))
        items = self.center.snapshot()["items"]
        shared = {i["pub"]:i["state"] for i in items if i["default"] and i["profile"]=="shared"}
        extras = {i["pub"] for i in items if i["default"] and i["browser_only"]}
        from nature_downloader.ustc import BROWSER_ONLY
        self.assertEqual(extras, BROWSER_ONLY)
        self.assertTrue({"Quantum", "arXiv", "Rinton Press"}.issubset(extras))
        self.assertTrue({"MDPI", "Trusted PDF", "LMU edoc", "De Gruyter Brill"}.issubset(extras))
        self.assertTrue(extras.issubset(shared))
        self.assertEqual(len(set(shared) - extras), 15)
        self.assertFalse(any(i["public"] for i in items if i["pub"] in {"Rinton Press", "Royal Society"}))
        self.assertTrue(promoted.issubset(shared))
        self.assertEqual(shared["Science"],"unknown")
        self.assertEqual(self.center.observation("Science","individual")["state"],"login")
        self.assertTrue({"PNAS","Physics Today"}.isdisjoint(shared))

    def test_local_dashboard_and_controls(self):
        self.run_task(SPR)
        panel=Panel(self.center,0)
        worker=threading.Thread(target=panel.serve_forever,daemon=True)
        worker.start()
        self.addCleanup(panel.server_close)
        self.addCleanup(panel.shutdown)
        conn=HTTPConnection("127.0.0.1",panel.server_port)
        conn.request("POST","/action",b'{}')
        self.assertEqual(conn.getresponse().status,403)
        conn.close()
        errors=[]
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page=browser.new_page(viewport={"width":1170,"height":800})
            page.on("pageerror",lambda e:errors.append(str(e)))
            page.goto(panel.origin)
            page.locator(".name").first.wait_for(timeout=5000)
            page.fill("#search","Journal 0")
            self.assertEqual(page.locator(".name").count(),1)
            self.assertIn("样本可访问",page.locator(".sub").inner_text())
            page.get_by_text("复核期刊",exact=True).click()
            page.locator("#notice").filter(has_text="已完成确认").wait_for(timeout=7000)
            self.assertEqual(self.calls,[SPR,SPR])
            with self.center.task():
                active=dict(publisher=PUB,status="pending",profile="shared")
                self.center.publish(dict(phase="preflight",results=[active],status="running",
                                         preflight_only=True),active,"login","example")
                page.get_by_text("本次跳过",exact=True).click(timeout=5500)
                page.locator("[data-a=skip]:disabled").wait_for(timeout=4000)
                self.assertEqual(self.center.consume(),"skip")
            self.assertFalse(errors)
