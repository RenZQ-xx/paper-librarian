"""Per-batch IEEE reader admission on the shared Playwright thread."""
from collections import deque
from statistics import median
from time import monotonic

from .resolver import TaskError

# Local scheduling defaults, not limits advertised by the publisher.
READER_GAP = 4.0


class ReaderPaused(TaskError):
    code = "ieee_reader_paused"


class ReaderPacer:
    def __init__(self, report, check, *, clock=monotonic):
        self.clock = clock
        self.origin = clock()
        self.check = check
        self.starts = deque()
        self.waiting = deque()
        self.stopped = False
        self.denials = {}
        self.stats = report["ieee_pacing"] = dict(
            gap_seconds=READER_GAP, starts=0, peak_10s=0, peak_30s=0)

    def stop(self):
        self.stopped = True

    def denied(self, index, response):
        # A sibling can resume while Chromium is still finishing the navigation.
        # Close admissions as soon as we see a matching denial, before tab cleanup.
        self.stop()
        if index not in self.denials:
            event = self.snapshot()
            # Never persist raw status text, headers, cookies or an HTML error page.
            phrase = (getattr(response, "status_text", "") or "").casefold()
            if any(s in phrase for s in ("too many requests", "rate limit", "request limit")):
                event["hint"] = "frequency"
            elif "access denied" in phrase or "forbidden" in phrase:
                event["hint"] = "forbidden"
            if response.headers.get("retry-after"):
                event["retry_after_present"] = True
            self.denials[index] = event

    def snapshot(self):
        now = self.clock()
        return dict(seconds=round(now - self.origin, 3),
                    starts_10s=sum(now - t < 10 for t in self.starts),
                    starts_30s=sum(now - t < 30 for t in self.starts))

    def acquire(self, page, metrics):
        # Playwright waits yield to peer tabs. Recheck after every yield,
        # including cancellation and a denial received on a different tab.
        ticket = object()
        arrival = self.clock()
        self.waiting.append(ticket)
        try:
            while True:
                self.check()
                if self.stopped:
                    raise ReaderPaused("IEEE 已暂停，本篇已打开论文页，未启动阅读器。")
                now = self.clock()
                delay = self.starts[-1] + READER_GAP - now if self.starts else 0
                if self.waiting[0] is ticket and delay <= 0:
                    break
                page.wait_for_timeout(min(250, delay * 1000) if delay > 0 else 50)
            while self.starts and now - self.starts[0] >= 30:
                self.starts.popleft()
            self.starts.append(now)
            sample = self.snapshot()
            self.stats["starts"] += 1
            for span in ("10s", "30s"):
                key = "peak_" + span
                self.stats[key] = max(self.stats[key], sample["starts_" + span])
            sample["wait_seconds"] = round(now - arrival, 3)
            metrics["ieee_reader"] = sample
        finally:
            self.waiting.remove(ticket)


class ReaderGrowth:
    """Compare two groups of three successful deliveries in completion order."""
    def __init__(self):
        self.recent = deque(maxlen=6)
        self.full = 0

    def decide(self, item, limit, busy):
        metrics = item.get("metrics", {})
        sample = metrics.get("ieee_reader")
        pressure = None
        if sample:
            latency = metrics.get("pdf_request_seconds")
            end = metrics.get("ieee_end_seconds")
            if latency is not None and end is not None:
                self.recent.append((end, latency))
            if sample["wait_seconds"] >= READER_GAP:
                pressure = "reader_wait"
            elif len(self.recent) == 6:
                previous, current = list(self.recent)[:3], list(self.recent)[3:]
                old = median(x[1] for x in previous)
                new = median(x[1] for x in current)
                # Inter-completion times include the pacing wait. Reader latency excludes it.
                before = previous[-1][0] - previous[0][0]
                after = current[-1][0] - current[0][0]
                sample.update(median_reader_seconds=round(new, 3),
                              completions_per_minute=round(120 / after, 2) if after > 0 else None)
                if new > max(2 * old, 10) and after >= before:
                    pressure = "latency"
                elif before > 0 and after > before * 1.25:
                    pressure = "throughput"
            if pressure:
                self.full = 0
                self.recent.clear()
                return pressure
            if sample["starts_10s"] >= 3 or sample["starts_30s"] >= 7:
                self.full = 0
                return "density"
        if busy < limit:
            return "spare_capacity"
        self.full += 1
        if self.full < min(limit, 3):
            return "observe"
        self.full = 0
        return "grow"
