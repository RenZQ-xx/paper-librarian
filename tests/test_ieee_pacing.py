import unittest
from types import SimpleNamespace

from nature_downloader.browser import AccessStopped, check_status
from nature_downloader.ieee_pacing import ReaderPacer, ReaderPaused
from nature_downloader.jobs import explanation
from nature_downloader.parallel_download import AdaptiveWindow


class PacingTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.
        self.report = {}
        self.page = SimpleNamespace(wait_for_timeout=self.wait)
        self.pacer = ReaderPacer(self.report, lambda: None, clock=lambda: self.now)

    def wait(self, ms):
        self.now += ms / 1000

    def test_burst_replay_and_expired_samples(self):
        first = {}
        self.pacer.acquire(self.page, first)
        for _ in range(6):
            self.pacer.acquire(self.page, {})
        self.assertEqual(self.now, 24)
        self.assertEqual(first["ieee_reader"]["starts_10s"], 1)
        self.assertEqual(self.report["ieee_pacing"]["peak_10s"], 3)
        self.assertEqual(self.report["ieee_pacing"]["peak_30s"], 7)
        self.now = 60
        later = {}
        self.pacer.acquire(self.page, later)
        self.assertEqual(later["ieee_reader"]["starts_30s"], 1)
        self.assertEqual(later["ieee_reader"]["wait_seconds"], 0)

    def test_stop_and_cancel_during_wait(self):
        self.pacer.acquire(self.page, {})
        self.page.wait_for_timeout = lambda ms: self.pacer.stop()
        with self.assertRaises(ReaderPaused):
            self.pacer.acquire(self.page, {})
        self.assertEqual(self.report["ieee_pacing"]["starts"], 1)
        def cancel():
            raise KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            ReaderPacer({}, cancel).acquire(self.page, {})

    def test_growth_needs_occupied_slots_and_responds_to_reader_pressure(self):
        w = AdaptiveWindow(14, {}, publisher="IEEE Xplore")
        def success(i, t, busy, **values):
            reader = dict(wait_seconds=0, starts_10s=1, starts_30s=1)
            reader.update(values)
            item = dict(index=i, status="ok", metrics=dict(ieee_reader=reader,
                        pdf_request_seconds=5, ieee_end_seconds=t))
            w.observe(item, w.generation, busy, False)
            return reader
        success(1, 5, 1)
        self.assertEqual(w.limit, 2)
        for i in range(2, 6):
            success(i, 5*i, 1)
        self.assertEqual(w.limit, 2)
        self.assertEqual(success(6, 30, 2, starts_10s=3)["decision"], "density")
        self.assertEqual(w.limit, 2)
        success(7, 35, 2, wait_seconds=4)
        self.assertEqual(w.limit, 1)
        self.assertFalse(w.observe(dict(index=8, status="ok"), 0, 2, False))
        self.assertEqual(w.limit, 1)

    def test_latency_and_throughput_reductions(self):
        for reason, times, latency in [("latency", [20, 25, 30], 13),
                                       ("throughput", [21, 30, 39], 5)]:
            w = AdaptiveWindow(14, {}, publisher="IEEE Xplore")
            w.limit = 4
            for i, t in enumerate([5, 10, 15] + times):
                sample = dict(wait_seconds=0, starts_10s=1, starts_30s=1)
                metrics = dict(ieee_reader=sample, pdf_request_seconds=5 if i < 3 else latency,
                               ieee_end_seconds=t)
                w.observe(dict(status="ok", index=i, metrics=metrics), 0, 3, False)
            self.assertEqual(w.limit, 3)
            self.assertEqual(w.events[-1]["reason"], reason)

    def test_reader_gate_precedes_download_and_stops_pending_tab(self):
        from nature_downloader.downloader import download_pdf, READER_DOWNLOADERS
        from unittest.mock import patch, Mock
        self.page._paper_ieee_pacer = self.pacer
        article = SimpleNamespace(publisher="IEEE Xplore")
        evidence = SimpleNamespace(pdf_button=object())
        reader = Mock(side_effect=ReaderPaused("fixture"))
        with patch.dict(READER_DOWNLOADERS, {"IEEE Xplore": reader}):
            with self.assertRaises(ReaderPaused):
                download_pdf(self.page, article, evidence, None, metrics={})
            self.pacer.stop()
            with self.assertRaises(ReaderPaused):
                download_pdf(self.page, article, evidence, None, metrics={})
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(self.report["ieee_pacing"]["starts"], 1)

    def test_denial_hint_and_retry_after_redaction(self):
        from nature_downloader.browser import _retry_seconds
        from datetime import datetime, timezone, timedelta
        from email.utils import format_datetime
        stamp = datetime.now(timezone.utc) + timedelta(seconds=180)
        self.assertIn(_retry_seconds(format_datetime(stamp, usegmt=True)), range(178, 181))
        for value in ["bogus", "-200", "0" * 200, "9999999999999"]:
            self.assertIsNone(_retry_seconds(value))
        response = SimpleNamespace(status_text="Too Many Requests / private", headers={"retry-after":"private"})
        self.pacer.denied(3, response)
        self.assertNotIn("private", str(self.pacer.denials))
        self.assertEqual(self.pacer.denials[3]["hint"], "frequency")

    def test_ieee_denial_is_distinct_from_confirmed_rate_limit(self):
        for status, code in [(420, "access_denied"), (429, "rate_limited")]:
            with self.assertRaises(AccessStopped) as result:
                check_status(status, "打开 IEEE Xplore PDF", response_host="ieeexplore.ieee.org",
                             retry_after="90")
            exc = result.exception
            self.assertEqual((exc.code, exc.http_status, exc.retry_after_seconds), (code, status, 90))
            self.assertEqual(exc.ieee_stage, "reader")
            text = explanation(dict(code=code, http_status=status, ieee_stage=exc.ieee_stage))
            self.assertIn(str(status), text)
            self.assertIn("阅读器", text)
            self.assertEqual("限流" in text, status == 429)
