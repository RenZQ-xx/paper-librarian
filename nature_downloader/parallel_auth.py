"""Cooperative publisher preflights in a single Playwright sync context.

Each greenlet uses the same thread and event loop as the Playwright dispatcher.
Only browser calls yield, so report/SQLite updates never overlap. No Playwright
objects cross threads and no browser state is copied.
"""
import asyncio
from collections import deque
from contextvars import ContextVar
from datetime import datetime
from functools import wraps
import logging
from secrets import token_hex
from time import monotonic, time

from greenlet import greenlet
from playwright.sync_api import Error

from .auth_list import finish_auth, record_event

log = logging.getLogger(__name__)
LIMIT = 14
HUMAN = {"verification", "login", "school_login", "consent_review", "terms_review", "aps_manual"}
current_lane = ContextVar("paper_preflight_lane", default=None)


def scheduled_login(fn):
    """Queue institution sign-ins, releasing the slot before sample rechecks."""
    @wraps(fn)
    def guarded(page, *args, **kwargs):
        lane = current_lane.get()
        if lane is None:
            return fn(page, *args, **kwargs)
        try:
            if lane.pub != "APS" or not kwargs.get("open_login"):
                lane.acquire()
            return fn(page, *args, **kwargs)
        finally:
            lane.release()
    return guarded


class Lane:
    def __init__(self, pool):
        self.pool = pool
        self.page = None
        self.control = None

    def begin(self, row):
        self.row = row
        self.pub = row["publisher"]
        self.token = token_hex(16)
        self.action = None
        self.started = monotonic()
        self.holding = None
        self.school_prompt = False
        self.changed = self.started
        self.event = None
        self.focus = self.page
        self.pool.running[self.pub] = self
        self.update("checking")

    def acquire(self, *, priority=False):
        if self.holding is not None:
            return
        queue = self.pool.signins
        if self not in queue:
            queue.insert(self.pool.capacity if priority else len(queue), self)
        if self not in queue[:self.pool.capacity]:
            self.update("queued_sso")
        while self not in queue[:self.pool.capacity]:
            self.control()
            (self.page or self.pool.blank).wait_for_timeout(75)
        self.control()
        self.holding = monotonic()
        self.mark("slot_start")
        report = self.pool.dashboard.report
        count = sum(l.holding is not None for l in queue)
        report["peak_sso"] = max(count, report.get("peak_sso", 0))

    def school_returned(self):
        # A publisher session alone says nothing about the school's session.
        if self.pool.phase not in {"first", "confirm"} or self.holding is None:
            return
        self.mark("school_return")
        self.pool.phase = "confirm" if self.school_prompt else "parallel"
        self.pool.dashboard.report.setdefault("school_checks", []).append(
            {"publisher": self.pub, "prompt": self.school_prompt, "next": self.pool.phase})
        self.pool.changed = True

    def mark(self, name):
        # Only relative timings, never SAML payloads, account data or URLs.
        self.row.setdefault("auth_timeline", {}).setdefault(name, round(monotonic()-self.pool.origin, 3))

    def record_idp_timing(self, timing):
        # Browser timings run from request send to first response byte. A
        # queued tab or an idle consent document is not an in-flight request.
        start = timing.get("requestStart", -1)
        end = timing.get("responseStart", -1)
        if timing.get("startTime", 0) > 0 and 0 <= start < end:
            base = timing["startTime"] / 1000 - self.pool.wall_start
            self.row.setdefault("idp_intervals", []).append(
                [round(base + offset / 1000, 4) for offset in (start, end)])

    def open(self, reauthenticate):
        # Direct institution logins have no initial sample to load. Wait for
        # their turn without opening a dozen blank tabs in front of the user.
        if reauthenticate and (self.pub != "APS" or self.pool.sso_limit > 1):
            self.acquire()
            self.update("sso_start")
        if self.page is None or self.page.is_closed():
            self.page = self.pool.ctx.new_page()
            self.pool.shown = None
        self.focus = self.page
        self.pool.publish()

    def close(self):
        if self.page and not self.page.is_closed():
            try:
                self.page.close()
            except Error:
                pass
        self.page = None

    def release(self, reason="finished"):
        if self.holding is not None:
            self.mark("slot_end")
            self.row["slot_seconds"] = round(monotonic() - self.holding, 3)
            self.row["slot_release"] = reason
            self.holding = None
        if self in self.pool.signins:
            self.pool.signins.remove(self)
            self.pool.changed = True

    def record_duration(self):
        now = monotonic()
        if self.event:
            durations = self.row.setdefault("stage_seconds", {})
            durations[self.event] = round(durations.get(self.event, 0) + now - self.changed, 3)
        self.changed = now

    def update(self, event, page=None):
        self.record_duration()
        self.stage_at = time()
        self.event = event
        self.since = datetime.now().strftime("%H:%M:%S")
        self.focus = page or self.page
        record_event(self.row, event)
        if event == "school_login":
            self.school_prompt = True
            if self.pool.phase == "parallel":
                self.pool.phase = "restricted"
        if event == "session_retry" and self.pool.phase == "parallel":
            self.pool.phase = "restricted"
        if event in {"aps_entry", "aps_search", "aps_return", "terms_sent", "consent_sent", "returned", "sso"}:
            self.mark(event)
        if event == "returned":
            if "idp_seen" in self.row.get("auth_timeline", {}):
                self.pool.school_generation += 1
            self.release("returned")
        if event in HUMAN:
            # A password/consent page holding the only sign-in slot blocks all peers.
            if self.holding is not None and event in {"school_login", "terms_review", "consent_review"}:
                if self in self.pool.waiting:
                    self.pool.waiting.remove(self)
                self.pool.waiting.insert(0, self)
            elif self not in self.pool.waiting:
                self.pool.waiting.append(self)
        elif self in self.pool.waiting:
            self.pool.waiting.remove(self)
        self.pool.publish()

    def finish(self):
        self.record_duration()
        self.row["preflight_seconds"] = round(self.row.get("preflight_seconds", 0) + monotonic() - self.started, 3)
        stages = self.row["stage_seconds"]
        log.info("预检耗时｜%s 共 %.1f 秒，排队 %.1f 秒，当前步骤 %s。",
                 self.pub, self.row["preflight_seconds"], stages.get("queued_sso", 0), self.event)
        finish_auth(self.row, self.event)
        self.release()
        self.pool.running.pop(self.pub, None)
        if self in self.pool.waiting:
            self.pool.waiting.remove(self)
        self.pool.publish()

    def consume(self):
        if self.pool.stopped:
            raise KeyboardInterrupt
        self.pool.commands()
        action, self.action = self.action, None
        return action


class Pool:
    def __init__(self, dashboard, save, ctx, blank, sso_limit=1):
        self.origin = monotonic()
        self.wall_start = time()
        self.sso_limit = sso_limit
        self.school_generation = 0
        self.phase = "first" if sso_limit > 1 else "serial"
        self.changed = False
        self.ctx = ctx
        self.blank = blank
        self.dashboard = dashboard
        self.save = save
        self.running = {}
        self.waiting = []
        self.signins = []
        self.selected = None
        self.shown = None
        self.stopped = False
        self.next_poll = 0

    @property
    def capacity(self):
        return self.sso_limit if self.phase == "parallel" else 1

    def publish(self):
        # Only the selected lane owns the interactive command token.
        self.changed = False
        dashboard = self.dashboard
        report = dashboard.report
        report["school_phase"] = self.phase
        report["inflight"] = {p: lane.event for p, lane in self.running.items()}
        report["checking_indices"] = [lane.row["index"] for lane in self.running.values() if not lane.row.get("external_sample")]
        report["waiting"] = [lane.pub for lane in self.waiting]
        report["stage_at"] = {p: lane.stage_at for p, lane in self.running.items()}
        report["signins"] = [lane.pub for lane in self.signins]
        report["sso_active"] = [lane.pub for lane in self.signins if lane.holding is not None]
        opened = [p for p, lane in self.running.items() if lane.page and not lane.page.is_closed()]
        report["work_pages"] = opened
        report["peak_work_pages"] = max(len(opened), report.get("peak_work_pages", 0))
        lane = (next(iter(self.waiting), None) or next(iter(self.signins), None)
                or next(iter(self.running.values()), None))
        self.selected = lane
        if lane:
            dashboard.active, dashboard.event = lane.row, lane.event
            dashboard.since, dashboard.token = lane.since, lane.token
            report.update(current_platform=lane.pub, current_index=lane.row["index"])
        else:
            dashboard.active = dashboard.event = dashboard.since = None
            dashboard.token = ""
            report.pop("current_platform", None)
            report.pop("current_index", None)
        self.save()

    def commands(self):
        lane = self.selected
        if not lane or monotonic() < self.next_poll:
            return
        self.next_poll = monotonic() + 0.08
        action = self.dashboard.center.consume()
        if action and action.startswith("focus:"):
            target = self.running.get(action[6:])
            if target in self.waiting:
                self.waiting.remove(target)
                self.waiting.insert(0, target)
                self.shown = None
                self.publish()
        elif action:
            lane.action = action

    def tick(self):
        if self.changed:
            self.publish()
        self.commands()
        page = self.waiting[0].focus if self.waiting else None
        if page is self.shown:
            return
        self.shown = page
        if page and not page.is_closed():
            try:
                page.bring_to_front()
            except Error:
                pass  # a redirect or manual close can race a focus request


def run_parallel(ctx, publishers, check, dashboard, save, cancel, workers=LIMIT, sso_workers=1):
    """Return False before any work if the caller does not use sync Playwright."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if getattr(ctx, "_paper_ustc_shared", False) is not True:
        return False
    order = list(publishers)
    if dashboard.report.get("auth_mode") == "reauth":
        if sso_workers > 1:
            # Start with a direct entry. APS selection can itself initiate SSO.
            rank = {"Nature": 0, "IEEE Xplore": 1, "Springer Nature Link": 2, "APS": 4}
            order.sort(key=lambda pub: rank.get(pub, 3))
        else:
            order.sort(key=lambda pub: pub != "APS")
    pending = deque(order)
    errors = []
    active = set()
    blank = getattr(ctx, "_paper_blank_page", None)
    if blank is None or blank.is_closed():
        blank = ctx._paper_blank_page = ctx.new_page()
    pool = Pool(dashboard, save, ctx, blank, min(LIMIT, len(publishers), workers, max(1, sso_workers)))
    report = dashboard.report

    def worker(lane):
        key = current_lane.set(lane)
        try:
            while pending and not pool.stopped:
                try:
                    check(pending.popleft())
                finally:
                    lane.close()
        except BaseException as exc:
            errors.append(exc)
            pool.stopped = True
        finally:
            current_lane.reset(key)
            active.discard(lane)

    def start(lane):
        # Create the greenlet inside the loop, so it returns to the dispatcher.
        greenlet(worker).switch(lane)

    try:
        count = min(LIMIT, workers, len(publishers))
        report["parallel_limit"] = count
        report["sso_limit"] = pool.sso_limit
        log.info("并行预检｜%d 个共享平台，最多 %d 路，机构登录最多 %d 路。", len(publishers), count, pool.sso_limit)
        for _ in range(count):
            lane = Lane(pool)
            active.add(lane)
            loop.call_soon(start, lane)
        while active:
            try:
                if not pool.stopped:
                    cancel()
                    pool.tick()
                blank.wait_for_timeout(100)
            except Error:
                if blank.is_closed() and any(not p.is_closed() for p in ctx.pages):
                    blank = pool.blank = ctx._paper_blank_page = ctx.new_page()
                    pool.shown = None
                else:
                    raise
            except BaseException as exc:
                errors.append(exc)
                pool.stopped = True
        if errors:
            raise errors[0]
    finally:
        pool.stopped = True
        for key in ("inflight", "checking_indices", "waiting", "stage_at", "signins", "sso_active", "work_pages"):
            report.pop(key, None)
        for lane in list(active):
            lane.close()
    return True
