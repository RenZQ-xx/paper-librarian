"""Offline Chromium exercises for independent platform lifetimes and event routing."""
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from playwright.sync_api import sync_playwright
from nature_downloader.multi import run_multi
from nature_downloader.permissions import Permissions
from nature_downloader.downloader import save_pdf
from nature_downloader.browser import BrowserVerificationRequired
from nature_downloader.tabs import auxiliary_page
from tests import test_parallel_auth as fixtures
from tests.test_workflow import make_pdf

class WindowTests(unittest.TestCase):
    def test_late_success_cannot_reverse_a_reduction(self):
        from nature_downloader.parallel_download import AdaptiveWindow
        report = {}
        window = AdaptiveWindow(14, report)
        success = dict(index=1, status="ok")
        timeout = dict(index=2, status="error", code="network_timeout")
        for _ in range(18):
            window.observe(success, 0, 1, False)
        self.assertEqual(window.limit, 14)
        window.observe(timeout, 0, 8, False)
        self.assertEqual(window.limit, 4)
        window.observe(success, 0, 7, False)
        self.assertEqual(window.limit, 4)
        window.observe(success, 1, 4, False)
        self.assertEqual(window.limit, 4)
        window.observe(success, 1, 4, False)
        self.assertEqual(window.limit, 5)
        for expected in (2, 1, 0):
            stopped = window.observe(timeout, window.generation, 5, False)
            self.assertEqual(window.limit, expected)
            self.assertEqual(stopped, expected == 0)
        self.assertEqual(report["stop_reason"], "delivery_anomalies")


class MeterTests(unittest.TestCase):
    def test_weighted_time_includes_idle_and_serial_work(self):
        from nature_downloader.concurrency import DownloadMeter
        now = 0
        meter = DownloadMeter(4, clock=lambda: now)
        report = {}
        now = 1
        meter.article("APS", 1, None)
        now = 2
        meter.article("APS", 2, None)
        meter.queued("RFC Editor")
        now = 4
        meter.publish(report)
        self.assertEqual(report["concurrency"]["waiting_profiles"], ["RFC Editor"])
        self.assertEqual(report["concurrency"]["by_platform"], {"APS": 2})
        meter.article("APS", 1, "ok")
        now = 5
        meter.article("APS", 2, "ok")
        meter.resume("RFC Editor")
        meter.article("RFC Editor", 3, None)
        now = 7
        meter.article("RFC Editor", 3, "ok")
        now = 8
        meter.publish(report, final=True)
        stats = report["concurrency"]
        self.assertEqual(stats["average"], 1)
        self.assertEqual(stats["utilization"], .25)
        self.assertEqual(stats["seconds_by_workers"], {"0": 2, "1": 4, "2": 2})
        self.assertEqual(stats["profile_wait_seconds"], {"RFC Editor": 3})
        self.assertEqual(stats["timeline"][-1], (8, 0))
        self.assertEqual(report["peak_downloads"], 2)


class DeliveryTests(unittest.TestCase):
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
        self.out = self.root / "run"
        self.center = Permissions(self.root/"store")
        self.ctx = self.browser.new_context(accept_downloads=True)
        self.addCleanup(self.ctx.close)
        self.ctx._paper_blank_page = self.blank = self.ctx.new_page()
        self.ctx._paper_ustc_shared = True
        self.ctx.route("**/*",lambda r:r.fulfill(content_type="text/html",body="Article"))
        self.live = []
        self.saved = []

    def run_job(self, urls, workers=14, session=None, **options):
        src = self.root/"list.txt"
        src.write_text("\n".join(urls),encoding="utf8")
        from nature_downloader.jobs import publish_task
        def capture(dash,manifest):
            publish_task(dash,manifest)
            data = json.loads((self.out/"task.json").read_text("utf8"))
            self.live.append(data["downloads"])
        with patch("nature_downloader.multi.browser_session",side_effect=session,return_value=nullcontext(self.ctx)), \
             patch("nature_downloader.pdf_viewer.set_pdf_download_preference",return_value=False), \
             patch("nature_downloader.jobs.publish_task",capture), redirect_stdout(StringIO()):
            code=run_multi(src,self.out,5,platform_auth=True,center=self.center,planned=True,
                           download_workers=workers, **options)
        self.assertEqual(self.ctx.pages,[self.blank])
        self.assertFalse(self.center.snapshot()["task"])
        return code,json.loads((self.out/"multi-results.json").read_text("utf8"))

    def test_shared_browser_distinguishes_royal_institution_login(self):
        from nature_downloader.ustc import SHARED_PUBLISHERS, BROWSER_ONLY
        self.assertFalse(SHARED_PUBLISHERS & BROWSER_ONLY)
        self.assertEqual(len(SHARED_PUBLISHERS), 14)
        urls = ["https://arxiv.org/abs/2612.06288", "https://doi.org/10.22331/q-2025-12-15-1945",
                "https://doi.org/10.26421/QIC11.11-12-8", "https://doi.org/10.1098/rspa.2009.0202", fixtures.APS]
        launches = []
        def session(*, publisher, shared=False):
            launches.append((publisher, shared))
            return nullcontext(self.ctx)
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            self.assertIs(ctx, self.ctx)
            page.wait_for_timeout(300)
            return save_pdf(make_pdf(),folder,"example",metrics=metrics)
        with patch("nature_downloader.multi.process_article") as check, patch("nature_downloader.batch.process_article",deliver):
            code, report = self.run_job(urls, session=session)
        self.assertEqual(code, 0, report)
        self.assertEqual([s for _,s in launches], [True])
        self.assertEqual(report["peak_downloads"], 5)
        self.assertFalse(report.get("queued_profiles"))
        self.assertEqual({r["profile"] for r in report["results"]}, {"shared"})
        self.assertEqual([r["route"] for r in report["results"]], ["public","public","browser","shared","shared"])
        self.assertEqual({call.args[1] for call in check.call_args_list}, set(urls[2:]))

    def test_archive_and_journal_tabs_share_one_browser_without_school_login(self):
        from nature_downloader.permissions import CATALOG
        pubs = ["Trusted PDF", "LMU edoc", "MDPI", "De Gruyter Brill"]
        urls = [CATALOG[p]["url"] for p in pubs]
        launches = []
        def session(*, publisher, shared=False):
            launches.append(shared)
            return nullcontext(self.ctx)
        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            self.assertIs(ctx, self.ctx)
            page.wait_for_timeout(400)
            return save_pdf(make_pdf(), folder, "example", metrics=metrics)
        with patch("nature_downloader.multi.process_article") as check, \
             patch("nature_downloader.batch.process_article", deliver):
            code, report = self.run_job(urls, session=session)
        self.assertEqual(code, 0, report)
        self.assertEqual(launches, [True])
        self.assertEqual([a.args[1] for a in check.call_args_list], [urls[-1]])
        self.assertEqual([r["gate"] for r in report["results"][:3]], ["public"] * 3)
        self.assertFalse(report.get("queued_profiles"))
        self.assertEqual(report["peak_downloads"], 4)
        self.assertEqual(report["concurrency"]["active"], 0)
        self.assertEqual(report["concurrency"]["timeline"][-1][1], 0)
        task = json.loads((self.out / "task.json").read_text("utf8"))
        self.assertEqual(report["concurrency"], task["concurrency"])

    def test_dynamic_slot_while_three_publishers_still_running(self):
        urls = [fixtures.SPR, fixtures.IOP] + [
            fixtures.APS.replace("052319", str(100000+i)) for i in range(7)]
        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            page.wait_for_timeout(1400 if url in urls[:2] else 200)
            return save_pdf(make_pdf(), folder, str(urls.index(url)), metrics=metrics)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, report = self.run_job(urls, 4)
        self.assertEqual(code, 0)
        self.assertTrue(any(len(f) == 4 and "APS · 2" in f for f in self.live))
        self.assertEqual(report["peak_downloads"], 4)
        self.assertGreater(report["concurrency"]["seconds_by_workers"]["4"], 0)
        self.assertEqual(report["downloaded"], len(urls))

    def test_adaptive_publishers_share_fourteen_slots_and_drain_in_order(self):
        urls = [fixtures.APS.replace("052319", str(110000+i)) for i in range(36)]
        urls += [fixtures.IEEE.replace("803071", str(810000+i)) for i in range(36)]
        visits = []
        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            visits.append(url)
            page.wait_for_timeout(430)
            return save_pdf(make_pdf(), folder, str(urls.index(url)), metrics=metrics)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, report = self.run_job(urls)
        self.assertEqual(code, 0)
        self.assertCountEqual(visits, urls)
        self.assertEqual(report["peak_downloads"], 14)
        self.assertEqual(report["downloaded"], 72)
        self.assertTrue(all(len(frame) == len(set(frame.values())) <= 14 for frame in self.live))
        for pub in ("APS", "IEEE Xplore"):
            batch = json.loads((self.out / "platforms" / pub / "batch-results.json").read_text("utf8"))
            self.assertGreater(batch["peak_article_workers"], 3)
            self.assertEqual(batch["worker_cap"], 14)
            self.assertEqual(batch["worker_changes"][0]["target"], 2)
            self.assertEqual([item["index"] for item in batch["results"]], list(range(1, 37)))

    def test_aps_reduces_then_pauses_when_pdf_timeouts_continue(self):
        from nature_downloader.resolver import TaskError
        urls = [fixtures.APS.replace("052319", str(130000+i)) for i in range(20)]
        visits = []
        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            visits.append(url)
            page.wait_for_timeout(300)
            if url in urls[5:]:
                metrics["pdf_attempts"] = [dict(attempt=1, status="error")]
                raise TaskError("reader did not deliver")
            return save_pdf(make_pdf(), folder, str(urls.index(url)), metrics=metrics)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, data = self.run_job(urls, 4)
        batch = json.loads((self.out / "platforms" / "APS" / "batch-results.json").read_text("utf8"))
        self.assertEqual(code, 1)
        self.assertEqual(batch["stop_reason"], "delivery_anomalies")
        self.assertEqual([x["target"] for x in batch["worker_changes"][-2:]], [1, 0])
        self.assertEqual(data["downloaded"], 5)
        self.assertTrue(data["unattempted"])
        self.assertEqual(len(visits) + len(data["unattempted"]), len(urls))

    def test_single_publisher_adapts_and_honors_global_limit(self):
        urls = [fixtures.IEEE.replace("803071", str(820000+i)) for i in range(14)]
        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            page.wait_for_timeout(300)
            return save_pdf(make_pdf(), folder, str(urls.index(url)), metrics=metrics)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, report = self.run_job(urls, 4)
        self.assertEqual(code, 0)
        self.assertEqual(report["peak_downloads"], 4)
        self.assertEqual(report["downloaded"], len(urls))

    def test_ieee_response_closes_waiting_readers_before_tab_cleanup(self):
        from nature_downloader.browser import AccessStopped, visit
        urls = [fixtures.IEEE.replace("803071", str(870000+i)) for i in range(7)]
        visits = []
        self.ctx.route("**/*", lambda route: route.fulfill(status=420, headers={"Retry-After":"30"}, body=""))

        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            visits.append(url)
            if url == urls[0]:
                page._paper_ieee_pacer.acquire(page, metrics)
                return save_pdf(make_pdf(), folder, "first", metrics=metrics)
            if url == urls[1]:
                for _ in range(100):
                    if urls[2] in visits:
                        break
                    page.wait_for_timeout(20)
                self.assertIn(urls[2], visits)
                try:
                    visit(page, url)
                except AccessStopped:
                    page.wait_for_timeout(350)  # let the waiting peer wake before cleanup
                    raise
            else:
                page._paper_ieee_pacer.acquire(page, metrics)
            self.fail("unexpected reader start after rejection")

        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, data = self.run_job(urls, 2)
        self.assertEqual(code, 1)
        self.assertCountEqual(visits, urls[:3])
        self.assertTrue(all(r["stopped_by"] == 2 for r in data["results"][3:]))
        self.assertTrue(data["results"][1]["ieee_denial"]["retry_after_present"])
        self.assertEqual(data["results"][2]["code"], "ieee_reader_paused")

    def test_ieee_two_denials_keep_first_trigger_and_longest_deadline(self):
        from nature_downloader.browser import check_status
        from datetime import datetime, timezone, timedelta
        urls = [fixtures.IEEE.replace("803071", str(860000+i)) for i in range(7)]
        visits = []

        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            visits.append(url)
            index = urls.index(url)
            if index == 0:
                return save_pdf(make_pdf(), folder, "first", metrics=metrics)
            if index == 1:
                for _ in range(100):
                    if urls[2] in visits:
                        break
                    page.wait_for_timeout(20)
                self.assertIn(urls[2], visits)
            else:
                page.wait_for_timeout(200)
            check_status(420, "打开论文网页", response_host="ieeexplore.ieee.org",
                         retry_after="90" if index == 1 else "15")

        before = datetime.now(timezone.utc)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, data = self.run_job(urls, 2)
        self.assertEqual(code, 1)
        self.assertCountEqual(visits, urls[:3])
        self.assertTrue(all(r["stopped_by"] == 2 for r in data["results"][3:]))
        trigger = data["results"][1]
        self.assertEqual((trigger["ieee_stage"], trigger["http_status"]), ("article", 420))
        self.assertEqual(trigger["ieee_denial"]["starts_10s"], 0)
        self.assertGreaterEqual(datetime.fromisoformat(data["cooldowns"]["IEEE Xplore"]), before + timedelta(seconds=90))

    def test_rate_limit_stops_new_dispatch_and_drains_inflight(self):
        from nature_downloader.browser import RateLimited
        urls = [fixtures.APS.replace("052319", str(120000+i)) for i in range(24)]
        starts = []
        blocked = []
        def deliver(ctx, url, folder, *args, page, metrics, **kwargs):
            self.assertFalse(blocked, "started after publisher stop")
            starts.append(url)
            page.wait_for_timeout(280)
            if url == urls[5]:
                blocked.append(url)
                raise RateLimited("stop")
            return save_pdf(make_pdf(), folder, str(urls.index(url)), metrics=metrics)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article", deliver):
            code, report = self.run_job(urls, 5)
        self.assertEqual(code, 1)
        self.assertGreater(report["peak_downloads"], 2)
        self.assertEqual(report["downloaded"], len(starts) - 1)
        self.assertEqual(report["results"][5]["code"], "rate_limited")
        self.assertTrue(report["unattempted"])
        self.assertTrue(all(report["results"][i-1]["stopped_by"] == 6 for i in report["unattempted"]))

    def test_tail_workers_share_limit_and_order(self):
        from collections import Counter
        urls = [fixtures.SPR] + [fixtures.APS.replace("052319", str(100000+i)) for i in range(6)]
        urls += [fixtures.IEEE.replace("803071", str(800000+i)) for i in range(6)]
        visits = []
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            visits.append(url)
            page.wait_for_timeout(70 if url==fixtures.SPR else 310)
            return save_pdf(make_pdf(),folder,"t"+str(urls.index(url)),metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job(urls,4,ieee_tail_pages=2,aps_pages=2)
        self.assertEqual(code,0)
        self.assertEqual(Counter(visits),Counter(urls))
        self.assertEqual(d["peak_downloads"],4)
        self.assertEqual(max(map(len,self.live)),4)
        self.assertTrue(any(len(set(s.values()))==4 for s in self.live))
        for pub in ("APS","IEEE Xplore"):
            report=json.loads((self.out/"platforms"/pub/"batch-results.json").read_text("utf8"))
            self.assertEqual([r["index"] for r in report["results"]],list(range(1,7)))
            self.assertEqual(report["peak_article_workers"],2)

    def test_ieee_explicit_serial_and_consecutive_unknown_stop(self):
        from nature_downloader.resolver import TaskError
        urls = [fixtures.SPR] + [fixtures.IEEE.replace("803071",str(800000+i)) for i in range(8)]
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            page.wait_for_timeout(120)
            if url in urls[2:]:
                metrics["access_kind"] = "unknown"
                raise TaskError("unconfirmed")
            return save_pdf(make_pdf(),folder,"t"+str(urls.index(url)),metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code, data = self.run_job(urls, 4, ieee_tail_pages=1)
        self.assertEqual(code, 1)
        self.assertNotIn("IEEE Xplore", data.get("tail_parallel", {}))
        self.assertEqual(data["unattempted"], [6,7,8,9])
        self.assertEqual(data["results"][4]["pause_reason"], "ieee_anomalies")

    def test_ieee_multiple_tabs_drain_and_do_not_restart(self):
        from nature_downloader.resolver import TaskError
        urls = [fixtures.SPR] + [fixtures.IEEE.replace("803071",str(800000+i)) for i in range(10)]
        visits = []
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            visits.append(url)
            # Ensure both IEEE workers have started before simulating an
            # anomaly. A fast failure while opening a tab must cancel its work.
            if url == urls[2]:
                for _ in range(100):
                    if urls[3] in visits:
                        break
                    page.wait_for_timeout(30)
                self.assertIn(urls[3], visits)
            page.wait_for_timeout(160)
            if url in urls[2:]:
                metrics["access_kind"]="unknown"
                raise TaskError("missing")
            return save_pdf(make_pdf(),folder,"t"+str(urls.index(url)),metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code, data = self.run_job(urls, 3, ieee_tail_pages=2)
        self.assertEqual(code, 1)
        self.assertIn("IEEE Xplore", data["tail_parallel"])
        self.assertTrue(5 <= len(visits) <= 6)
        self.assertEqual(len(data["unattempted"]) + len(visits), len(urls))

    def test_tail_stop_drains_peer(self):
        urls = [fixtures.SPR] + [fixtures.APS.replace("052319", str(100000+i)) for i in range(6)]
        visits=[]
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            visits.append(url)
            page.wait_for_timeout(450 if url==urls[2] else 100)
            if url==urls[3]:
                raise BrowserVerificationRequired("test")
            return save_pdf(make_pdf(),folder,"t"+str(urls.index(url)),metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job(urls,2)
        self.assertEqual(code,2)
        self.assertEqual(d["deferred"],[4,5,6,7])
        self.assertEqual(d["downloaded"],3)
        self.assertCountEqual(visits,urls[:4])
        self.assertTrue(any(set(frame.values()) == {3,4} for frame in self.live))
        self.assertEqual(d["peak_downloads"],2)

    def test_tail_can_be_disabled_without_serializing_publishers(self):
        urls = [fixtures.SPR] + [fixtures.APS.replace("052319",str(100000+i)) for i in range(5)]
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            page.wait_for_timeout(230)
            return save_pdf(make_pdf(),folder,"t"+str(urls.index(url)),metrics=metrics)
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job(urls,4,tail_parallel=False)
        self.assertEqual(code,0)
        self.assertEqual(d["peak_downloads"],2)
        self.assertNotIn("tail_parallel",d)

    def test_ieee_explicit_three_pages_counts_peer_and_drains_out_of_order(self):
        urls = [fixtures.SPR] + [fixtures.IEEE.replace("803071",str(800000+i)) for i in range(7)]
        visited = []
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            visited.append(url)
            page.wait_for_timeout(720 if url==urls[2] else 310)
            return save_pdf(make_pdf(),folder,"t"+str(urls.index(url)),metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job(urls,3,ieee_tail_pages=3)
        self.assertEqual(code,0,d)
        self.assertCountEqual(visited,urls)
        self.assertEqual(max(map(len,self.live)),3)
        self.assertTrue(any(set(f)=={"IEEE Xplore","IEEE Xplore · 2","IEEE Xplore · 3"} for f in self.live))
        self.assertTrue(all(len(set(f.values()))==len(f) for f in self.live))
        self.assertFalse(self.live[-1])

    def test_fourteen_scoped_workers(self):
        urls = fixtures.ParallelTests.all_shared(None)
        opened=set()
        def deliver(ctx,url,folder,*args, page,metrics,**kwargs):
            self.assertFalse(page in opened)
            opened.add(page)
            page.wait_for_timeout(700)
            self.assertFalse(page.is_closed())
            return save_pdf(make_pdf(),folder,"example",metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job(urls)
        self.assertEqual(code,0)
        self.assertEqual(d["peak_downloads"],14)
        self.assertEqual(d["downloaded"],14)
        self.assertEqual(len(opened),14)
        self.assertEqual(max(map(len,self.live)),14)
        self.assertFalse(self.live[-1])

    def test_overlapping_pdf_events_and_direct_next_navigation(self):
        from nature_downloader.pdf_viewer import read_native_pdf_download
        from nature_downloader.access import Evidence
        aps, iop = fixtures.APS,fixtures.IOP
        second=aps.replace("052319","052320")
        seen=[]
        self.ctx.unroute("**/*")
        def serve(route):
            url=route.request.url
            if url.endswith(".pdf"):
                route.fulfill(content_type="application/pdf",
                    headers={"Content-Disposition":"attachment; filename=fixture.pdf"},
                    body=make_pdf()+url.encode())
            else:
                route.fulfill(content_type="text/html",body="Article")
        self.ctx.route("**/*",serve)
        def visit(page,url,**kwargs):
            seen.append((url,page.url))
            page.goto(url)
        def deliver(page,article,evidence,folder,*,metrics,**kwargs):
            target = article.url+".pdf"
            def open_asset():
                tab=auxiliary_page(page)
                page.wait_for_timeout(350 if article.publisher=="IOPscience" else 90)
                tab.goto(target)
            body=read_native_pdf_download(page,None,article.publisher,matches_pdf=lambda u:u==target,
                matches_delivery=lambda u:u==target,activate=open_asset,verification_timeout=None,
                network_errors=True,timeout_ms=2000)
            self.assertTrue(body.endswith(target.encode()))
            return save_pdf(body,folder,article.id,metrics=metrics)
        class Adapter:
            def inspect(self,page,article):
                return Evidence("yes",False,False,False,article.url+".pdf",None)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.workflow.visit",visit), \
             patch.dict("nature_downloader.workflow.ADAPTERS",{"APS":Adapter(),"IOPscience":Adapter()}), \
             patch("nature_downloader.workflow.download_pdf",deliver):
            code,d=self.run_job([aps,iop,second],2)
        self.assertEqual(code,0,d)
        self.assertEqual(d["downloaded"],3)
        self.assertIn((second,aps),seen)
        self.assertEqual(d["peak_downloads"],2)

    def test_cancel_waits_for_open_deliveries_but_starts_no_next_article(self):
        starts=[]
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            starts.append(url)
            if len(starts)==2:
                (self.out/"cancel.request").touch()
            page.wait_for_timeout(350)
            return save_pdf(make_pdf(),folder,"example",metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job([fixtures.SPR,fixtures.APS,fixtures.IOP,fixtures.APS.replace('052319','052320')],2)
        self.assertEqual(code,130)
        self.assertEqual(len(starts),2)
        self.assertEqual(d["downloaded"],2)
        self.assertEqual(d["status"],"cancelled")

    def test_iop_link_under_nonmodal_cookie_footer(self):
        from nature_downloader.downloader import click_pdf
        from nature_downloader.resolver import Article
        page = self.ctx.new_page()
        self.addCleanup(page.close)
        article = Article("iop-test", "https://iopscience.iop.org/article/10.1088/abc/def", "IOPscience")
        page.goto(article.url)
        page.set_content("""
            <a href="/article/10.1088/abc/def/pdf" target="_blank">PDF</a>
            <div role="region" aria-label="We value your privacy"
                 style="position:fixed;inset:0;background:white">
              <button onclick="window.consent=true">Accept All</button>
            </div>""")
        # Keep the browser download fully local, including the attachment.
        page.eval_on_selector("a", """a => a.href = URL.createObjectURL(
            new Blob(['%PDF-fixture'], {type: 'application/pdf'}))""")
        data = click_pdf(page, page.get_by_role("link"), article, save_link=True)
        self.assertTrue(data.startswith(b"%PDF-"))
        self.assertFalse(page.evaluate("!!window.consent"))

    def test_busy_profile_runs_once_after_shared_tabs_finish(self):
        import threading
        from nature_downloader.browser import BrowserSessionBusy
        main = threading.get_ident()
        opened = []
        downloaded = []
        def session(*, publisher, shared=False):
            if threading.get_ident() != main:
                opened.append(publisher)
                raise BrowserSessionBusy("full")
            return nullcontext(self.ctx)
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            downloaded.append(url)
            return save_pdf(make_pdf(),folder,"example",metrics=metrics)
        urls = [fixtures.APS, "https://doi.org/10.17487/rfc9340"]
        with patch("nature_downloader.multi.process_article"), patch("nature_downloader.batch.process_article",deliver):
            code, report = self.run_job(urls, session=session)
        self.assertEqual(code, 0, report)
        self.assertEqual(report["queued_profiles"], ["RFC Editor"])
        self.assertEqual(opened, ["RFC Editor"])
        stats = report["concurrency"]
        self.assertEqual(stats["waiting_profiles"], [])
        self.assertIn("RFC Editor", stats["profile_wait_seconds"])
        self.assertTrue(any("RFC Editor" in frame for frame in self.live))
        self.assertEqual(downloaded, urls)
        self.assertEqual(report["downloaded"], 2)

    def test_separate_profile_in_own_thread_shares_the_limit(self):
        import threading
        from nature_downloader.parallel_download import schedule
        main=threading.get_ident()
        seen={}
        def handler(pub,ctx,notify,stopped):
            seen[pub]=threading.get_ident()
            notify(1,None)
            if ctx is None:
                with sync_playwright() as pw:
                    remote=pw.chromium.launch()
                    page=remote.new_page()
                    page.set_content("independent")
                    page.wait_for_timeout(75)
                    remote.close()
            else:
                ctx._paper_blank_page.wait_for_timeout(450)
            notify(1,"ok")
        active=set()
        peaks=[]
        def update(pub,idx,status):
            if not pub:return
            if idx=="finished":active.discard(pub)
            else:active.add(pub)
            peaks.append(len(active))
        with patch("nature_downloader.pdf_viewer.set_pdf_download_preference",return_value=False):
            self.assertTrue(schedule(["APS","Quantum","Nature"],{"APS","Nature"},self.ctx,2,
                                     handler,update,lambda:None))
        self.assertEqual(max(peaks),2)
        self.assertEqual(seen["APS"],main)
        self.assertNotEqual(seen["Quantum"],main)
        self.assertFalse(active)

    def test_limit_and_late_verification(self):
        def deliver(ctx,url,folder,*args,page,metrics,**kwargs):
            page.wait_for_timeout(340)
            if url==fixtures.APS:
                raise BrowserVerificationRequired("check")
            return save_pdf(make_pdf(),folder,"example",metrics=metrics)
        with patch("nature_downloader.multi.process_article"),patch("nature_downloader.batch.process_article",deliver):
            code,d=self.run_job([fixtures.SPR,fixtures.APS,fixtures.IOP,fixtures.APS.replace('052319','052320')],2)
        self.assertEqual(code,2,d)
        self.assertEqual(d["deferred"],[2,4])
        self.assertEqual(d["downloaded"],2)
        self.assertEqual(d["peak_downloads"],2)
