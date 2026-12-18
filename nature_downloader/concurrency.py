"""Time-weighted article concurrency across parallel and serial delivery."""
from collections import Counter
from threading import Lock
from time import monotonic


class DownloadMeter:
    def __init__(self, limit, clock=monotonic):
        self.limit = limit
        self.clock = clock
        self.start = self.last = clock()
        self.lock = Lock()
        self.active = {}
        self.waiting = {}
        self.wait_seconds = {}
        self.seconds = Counter()
        self.peak = 0
        self.events = [(0, 0)]

    def _tick(self):
        now = self.clock()
        self.seconds[len(self.active)] += now - self.last
        self.last = now
        return now

    def article(self, publisher, index, status):
        # Capture both edges even if a fast delivery finishes between UI updates.
        with self.lock:
            now = self._tick()
            if status is None:
                self.active[index] = publisher
            else:
                self.active.pop(index, None)
            count = len(self.active)
            self.peak = max(self.peak, count)
            self.events.append((round(now - self.start, 4), count))

    def queued(self, publisher):
        self.waiting[publisher] = self.clock()

    def resume(self, publisher):
        if publisher in self.waiting:
            self.wait_seconds[publisher] = round(self.clock() - self.waiting.pop(publisher), 3)

    def publish(self, report, *, final=False):
        with self.lock:
            now = self._tick()
            elapsed = now - self.start
            if final:
                self.active.clear()
                for pub in list(self.waiting):
                    self.resume(pub)
            counts = Counter(self.active.values())
            average = sum(n * dt for n, dt in self.seconds.items()) / elapsed if elapsed else 0
            stats = dict(elapsed_seconds=round(elapsed, 3), average=round(average, 3),
                         utilization=round(average / self.limit, 5),
                         active=len(self.active), idle=self.limit - len(self.active),
                         by_platform=dict(counts), waiting_profiles=list(self.waiting),
                         profile_wait_seconds=dict(self.wait_seconds),
                         seconds_by_workers={str(k): round(v, 3) for k, v in self.seconds.items()})
            if final:
                stats["timeline"] = self.events + [(round(elapsed, 4), 0)]
            report.update(concurrency=stats, peak_downloads=self.peak, download_limit=self.limit)
