"""Cooperative queues with bounded extra tabs for slow publishers. Only the coordinator writes the task reports."""
import asyncio
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import logging
from queue import Empty, SimpleQueue
from threading import Event
from time import sleep

from greenlet import greenlet
from playwright.sync_api import Error

from .ieee_pacing import ReaderGrowth
from .pdf_viewer import native_pdf_batch

log = logging.getLogger(__name__)


TAIL_PUBLISHERS = frozenset({"APS", "IEEE Xplore"})


class AdaptiveWindow:
    """Success earns a slot. Late completions cannot undo a newer backoff."""

    def __init__(self, cap, report, *, publisher=None):
        self.reader = ReaderGrowth() if publisher == 'IEEE Xplore' else None
        self.cap = cap
        self.report = report
        self.limit = 1
        self.generation = 0
        self.errors = 0
        self.recovering = False
        self.events = report.setdefault("worker_changes", [])
        report["worker_cap"] = cap

    def observe(self, item, generation, in_use, stop):
        old = self.limit
        if not old:
            return True
        code = item.get("code", "")
        reason = code or item["status"]
        if stop:
            self.limit = 0
        elif item["status"] == "ok":
            if generation != self.generation:
                return False
            self.errors = 0
            if self.recovering:
                self.recovering = False
            elif not self.report.get("serial_only"):
                decision = self.reader.decide(item, old, in_use) if self.reader else "grow"
                sample = item.get("metrics", {}).get("ieee_reader")
                if sample:
                    sample["decision"] = decision
                if decision == "grow":
                    self.limit = min(self.cap, old + 1)
                elif decision in {"reader_wait", "latency", "throughput"} and old > 1:
                    self.limit -= 1
                    self.generation += 1
                    self.recovering = True
                    reason = decision
        elif (item.get("ieee_streak") or item.get("retryable_delivery_failure") or
              code in {"network_timeout", "network_connection_error", "pdf_response_timeout",
                       "gateway_error", "browser_error"} or
              (code == "download_failed" and item.get("metrics", {}).get("pdf_attempts"))):
            self.generation += 1
            if self.reader:
                self.reader = ReaderGrowth()
            self.errors += 1
            self.recovering = True
            self.limit = max(1, min(old, in_use) // 2)
            if self.errors >= 2 or self.report.get("serial_only"):
                self.limit = 1
            if self.errors >= 3:
                self.limit = 0
                self.report.update(stop_reason="delivery_anomalies", stop_index=item["index"])
                stop = True
        else:
            # A missing individual article (e.g. 404) is not congestion.
            if generation == self.generation:
                self.errors = 0
            return False
        if old != self.limit or item["status"] != "ok":
            self.events.append(dict(index=item["index"], previous=old, target=self.limit,
                                    in_flight=in_use, reason=reason))
        return stop


class TailQueue:
    """Cooperative consumers, one ordered report. All run on the browser thread."""
    def __init__(self, ctx, publisher, items, perform, record, check, report, *, pacer=None):
        self.pacer = pacer
        self.ctx = ctx
        self.publisher = publisher
        self.items = deque(items)
        self.perform = perform
        self.record = record
        self.check = check
        self.report = report
        self.stopped = False
        self.busy = self.opening = 0
        self.window = AdaptiveWindow(ctx._paper_caps[publisher], report, publisher=publisher)
        self.error = None
        self.inflight = 0

    def consume(self, tab):
        while self.items and not self.stopped:
            self.check()
            if self.pacer and self.pacer.stopped:
                # The denial callback may precede the reporting worker's return.
                if tab is self.primary and self.inflight:
                    self.ctx._paper_blank_page.wait_for_timeout(40)
                    continue
                break
            # Drain work already issued before a reduction. Never refill a
            # retired slot, even if the primary happens to finish first.
            if self.inflight >= self.window.limit or (tab is not self.primary and self.window.limit == 1):
                if tab is not self.primary:
                    break
                self.ctx._paper_blank_page.wait_for_timeout(40)
                continue
            generation = self.window.generation
            item = self.items.popleft()
            self.inflight += 1
            self.report["peak_article_workers"] = max(self.inflight, self.report.get("peak_article_workers", 0))
            try:
                stop = self.perform(item, worker=tab)
                if not self.stopped:
                    before = self.window.limit
                    stop = self.window.observe(item, generation, self.inflight, stop)
                    if self.window.limit < before:
                        log.warning("自适应下载｜%s 第 %d 条出现 %s，目标降至 %d 路。",
                                    self.publisher, item["index"], self.window.events[-1]["reason"], self.window.limit)
                    if stop:
                        if self.pacer:
                            self.pacer.stop()
                        self.stopped = True
                        self.report["status"] = item["status"]
                        self.report.setdefault("stop_index", item["index"])
                        self.report.setdefault("stop_reason", item.get("code", "platform_stopped"))
                self.record(item)
            finally:
                self.inflight -= 1

    def remaining_seconds(self):
        # Rank by work left per existing page, using only completed deliveries.
        successes = [r["elapsed_seconds"] for r in self.report["results"]
                     if r["status"] == "ok" and not r.get("reused_existing_pdf") and r.get("elapsed_seconds")]
        mean = sum(successes) / len(successes) if successes else 1
        return len(self.items) * mean / (1 + self.busy)

    def launch(self, loop):
        if (self.stopped or (self.pacer and self.pacer.stopped)
                or self.report.get("serial_only") or self.busy + 1 >= self.window.limit
                or len(self.items) <= self.opening):
            return False
        self.opening += 1
        self.busy += 1
        loop.call_soon(greenlet(self.assist).switch)
        return True

    def assist(self):
        try:
            self.check()
            try:
                if not self.items or self.stopped or self.window.limit == 1:
                    return
                tab = self.ctx.new_page()
            except Error:
                self.report["serial_only"] = True
                self.window.limit = 1
                log.warning("未能增加 %s 标签页，本批降为单页。", self.publisher)
                return
            finally:
                self.opening -= 1
            try:
                if self.items and not self.stopped and self.inflight < self.window.limit:
                    log.info("并行下载｜%s 使用空闲名额，增加工作页。", self.publisher)
                    self.report.setdefault("tail_start_index", self.items[0]["index"])
                    self.consume(tab)
            finally:
                if not tab.is_closed():
                    tab.close()
        except BaseException as exc:
            self.stopped = True
            self.error = exc
        finally:
            self.busy -= 1

    def run(self, page):
        self.primary = page
        registry = self.ctx._paper_tail
        registry[self.publisher] = self
        try:
            self.consume(page)
        finally:
            # Wait for the already assigned paper even on stop/cancellation.
            self.stopped = True
            try:
                while self.busy:
                    self.ctx._paper_blank_page.wait_for_timeout(40)
            finally:
                registry.pop(self.publisher, None)
        if self.error:
            raise self.error
        return self.report["status"] != "running"


def schedule(publishers, shared, context, limit, deliver, update, check_cancel, *, tail_parallel=True, ieee_tail_pages=14, aps_pages=14):
    """Pump one shared Playwright dispatcher. Independent profiles own their thread.

    deliver(pub, ctx_or_none, notify, cancelled) owns its rows. No browser
    objects travel through the queue. Cancellation drains all active workers
    before the session or the native PDF preference is released.
    """
    limit = max(1, min(14, limit))
    caps = {"IEEE Xplore": max(1, min(limit, ieee_tail_pages)), "APS": max(1, min(limit, aps_pages))}
    if limit < 2:
        return False
    loop = blank = None
    if context is not None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False  # non-Playwright embedder
        blank = getattr(context, "_paper_blank_page", None)
        if blank is None or blank.is_closed():
            blank = context._paper_blank_page = context.new_page()

    pending = list(publishers)
    active = {}
    events = SimpleQueue()
    stopped = Event()
    error = None

    def profile(pub):
        if pub in shared:
            return None  # dedicated work tabs in the same context
        return "nature_profile" if pub in ("Nature", "Springer Nature Link") else pub

    def worker(pub, ctx):
        try:
            if not stopped.is_set():
                deliver(pub, ctx, lambda idx, status: events.put((pub, idx, status)), stopped)
        except BaseException as exc:
            events.put((pub, "failure", exc))
            stopped.set()
        finally:
            events.put((pub, "finished", None))

    def start_shared(pub):
        greenlet(worker).switch(pub, context)

    def drain():
        nonlocal error
        changed = False
        while True:
            try:
                pub, idx, value = events.get_nowait()
            except Empty:
                break
            if idx == "failure":
                error = error or value
                continue
            if idx == "finished":
                active.pop(pub, None)
            if not error or isinstance(error, KeyboardInterrupt):
                update(pub, idx, value)
                changed = True
        if changed:
            update(None, None, None)

    # Change the global Chromium preference once, before opening any work tabs.
    preference = native_pdf_batch(context, enabled=True) if context is not None else nullcontext()
    log.info("并行下载｜%d 个平台，总上限 %d 路，优先分配给不同平台。", len(pending), limit)
    tails = {}
    with preference, ThreadPoolExecutor(max_workers=limit, thread_name_prefix="publisher") as pool:
        if context is not None:
            context._parallel_delivery = True
            context._paper_tail = tails if tail_parallel else None
            context._paper_caps = caps
        try:
            while active or (pending and not stopped.is_set()):
                try:
                    if not stopped.is_set():
                        check_cancel()
                    drain()
                    for pub in pending[:]:
                        if stopped.is_set() or len(active) >= limit:
                            break
                        key = profile(pub)
                        if key and key in active.values():
                            continue
                        pending.remove(pub)
                        if key is None:
                            loop.call_soon(start_shared, pub)
                        else:
                            pool.submit(worker, pub, None)
                        active[pub] = key
                    # Reserve a slot for each pending publisher first. Reconsider
                    # eligible queues every tick, including before the final pair.
                    if not pending and not stopped.is_set():
                        spare = limit - len(active) - sum(q.busy for q in tails.values())
                        for q in sorted(tails.values(), key=lambda q: -q.remaining_seconds()):
                            if spare > 0 and q.launch(loop):
                                spare -= 1
                    if active:
                        if blank is None:
                            sleep(.08)
                        else:
                            if blank.is_closed():
                                blank = context._paper_blank_page = context.new_page()
                            blank.wait_for_timeout(80)
                except BaseException as exc:
                    error = error or exc
                    stopped.set()
                    # Browser shutdown can prevent another dispatcher tick.
                    if isinstance(exc, Error) and context is not None and not context.pages:
                        active = {p:k for p,k in active.items() if k is not None}
            if error:
                raise error
        finally:
            if context is not None:
                context._parallel_delivery = False
                context._paper_tail = None
                context._paper_caps = None
    return True
