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

from .pdf_viewer import native_pdf_batch

log = logging.getLogger(__name__)


TAIL_PUBLISHERS = frozenset({"APS", "IEEE Xplore"})


class TailQueue:
    """Cooperative consumers, one ordered report. All run on the browser thread."""
    def __init__(self, ctx, publisher, items, perform, record, check, report):
        self.ctx = ctx
        self.publisher = publisher
        self.items = deque(items)
        self.perform = perform
        self.record = record
        self.check = check
        self.report = report
        self.stopped = False
        self.started = self.busy = 0
        self.error = None
        self.inflight = 0

    def consume(self, tab):
        while self.items and not self.stopped:
            # Retire assistants after draining their assigned document. The primary continues.
            if self.report.get("serial_only") and tab is not self.primary:
                break
            self.check()
            item = self.items.popleft()
            self.inflight += 1
            self.report["peak_article_workers"] = max(self.inflight, self.report.get("peak_article_workers", 0))
            try:
                stop = self.perform(item, worker=tab)
                if stop:
                    self.stopped = True
                    self.report["status"] = item["status"]
                self.record(item)
            finally:
                self.inflight -= 1

    def remaining_seconds(self):
        # Rank by work left per existing page, using only completed deliveries.
        successes = [r["elapsed_seconds"] for r in self.report["results"]
                     if r["status"] == "ok" and not r.get("reused_existing_pdf") and r.get("elapsed_seconds")]
        mean = sum(successes) / len(successes) if successes else 1
        return len(self.items) * mean / (1 + self.busy)

    def launch(self, loop, ieee_tail_pages):
        limit = ieee_tail_pages if self.publisher == "IEEE Xplore" else 2
        if self.report.get("serial_only") or self.started >= limit - 1 or self.stopped or not self.items or not self.report["new_downloads"]:
            return False
        self.started += 1
        self.busy += 1
        loop.call_soon(greenlet(self.assist).switch)
        return True

    def assist(self):
        try:
            self.check()
            if self.items and not self.stopped:
                try:
                    tab = self.ctx.new_page()
                except Error:
                    log.warning("未能增加 %s 标签页，按已有页数继续下载。", self.publisher)
                    return
                try:
                    if self.items and not self.stopped:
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


def schedule(publishers, shared, context, limit, deliver, update, check_cancel, *, tail_parallel=True, ieee_tail_pages=1):
    """Pump one shared Playwright dispatcher. Independent profiles own their thread.

    deliver(pub, ctx_or_none, notify, cancelled) owns its rows. No browser
    objects travel through the queue. Cancellation drains all active workers
    before the session or the native PDF preference is released.
    """
    limit = max(1, min(14, limit))
    ieee_tail_pages = max(1, min(3, ieee_tail_pages))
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
                            if spare > 0 and q.launch(loop, ieee_tail_pages):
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
    return True
