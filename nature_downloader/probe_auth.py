"""Recognize login transitions during an interactive shared article preflight."""
import logging
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error

from .auth import AuthenticationRequired, _school_screen, wait_for_access
from .browser import check_status, visit
from .parallel_auth import current_lane
from .resolver import ROYAL, TaskError, UnsupportedArticle, identify_article
from .timing import measure
from .ustc import DEDICATED_LOGIN_URLS, LOGIN_URLS, RETURN_HOSTS

log = logging.getLogger(__name__)
SCHOOL = {"id.ustc.edu.cn", "passport.ustc.edu.cn", "idp.ustc.edu.cn"}
ORGANIZATION = re.compile(r"通过您的组织访问|(?:access|sign in) (?:via|through) your (?:organization|institution)", re.I)


def login_kind(tab, publisher):
    """Only recognize HTTPS endpoints for this platform. Never follow a page-supplied login link."""
    parts = urlsplit(tab.url)
    if parts.scheme != "https":
        return None
    if parts.netloc in SCHOOL:
        return "school"
    if publisher == "ScienceDirect":
        if parts.netloc in {"www.sciencedirect.com", "sciencedirect.com", "auth.elsevier.com"}:
            try:
                dialogs = tab.locator('dialog:visible, [role="dialog"]:visible, [aria-modal="true"]:visible')
                if dialogs.filter(has_text=ORGANIZATION).count():
                    return "organization"
            except Error:
                return None  # the document is navigating
            if parts.netloc == "auth.elsevier.com":
                return "publisher"
    entry = LOGIN_URLS.get(publisher) or DEDICATED_LOGIN_URLS.get(publisher)
    if entry:
        official = urlsplit(entry)
        if (parts.netloc, parts.path) == (official.netloc, official.path):
            return "publisher"
    return None


class Probe:
    """One work page and its own popups, including while queued for the login slot."""

    def __init__(self, page, publisher, owner):
        self.page = page
        self.publisher = publisher
        self.owner = owner
        self.host = "royalsocietypublishing.org" if publisher == ROYAL else RETURN_HOSTS[publisher]
        self.tab = self.denial = None
        self.challenges = set()
        self.kind = None
        lane = current_lane.get()
        self.generation = lane.pool.school_generation if lane else 0

    def response(self, response):
        if self.denial or not response.request.is_navigation_request():
            return
        try:
            frame = response.frame
            tab = frame.page
            if frame != tab.main_frame or (tab is not self.page and tab not in self.owner.children):
                return
            if response.headers.get("cf-mitigated") == "challenge" and response.status in {200, 403, 503}:
                self.challenges.add(tab)
            elif response.status in {401, 403, 420, 429, 451}:
                self.denial = response
            elif 200 <= response.status < 300:
                self.challenges.discard(tab)
        except Error:
            pass  # frame detached

    def check(self):
        if self.denial:
            r = self.denial
            check_status(r.status, "预检跳转", response_host=urlsplit(r.url).hostname,
                         retry_after=r.headers.get("retry-after"))

    def poll(self):
        self.check()
        for tab in [*reversed(self.owner.children), self.page]:
            if tab.is_closed():
                continue
            kind = login_kind(tab, self.publisher)
            if kind and (tab not in self.challenges or kind == "organization"):
                self.tab, self.kind = tab, kind
                return True
        return False

    def should_open_entry(self, tab, lane):
        kind = login_kind(tab, self.publisher)
        if kind == "organization":
            return True
        return (lane and lane.pool.school_generation > self.generation
                and kind == "school" and _school_screen(tab) == "password")

    def returned(self, tab):
        # A return is only a signal to re-open the original input and verify it.
        if tab.is_closed():
            return tab is not self.page
        parts = urlsplit(tab.url)
        return (parts.scheme == "https" and parts.netloc == self.host
                and tab not in self.challenges and not login_kind(tab, self.publisher))


def open_sample(page, owner, publisher, url, resume, timeout, metrics, defer_login):
    probe = Probe(page, publisher, owner)
    page.context.on("response", probe.response)
    try:
        with measure(metrics, "navigation_seconds"):
            visit(page, url, verification_timeout=timeout, probe=probe)
            if probe.tab is None and not probe.poll():
                return False
        if defer_login:
            raise AuthenticationRequired("固定样本已转入登录，先检查本批论文。")
        lane = current_lane.get()
        if lane:
            lane.row["probe_handoff"] = probe.kind
            lane.mark("probe_handoff")
        log.info("预检交接｜%s 已转入机构认证，等待统一调度。", publisher)
        entry = LOGIN_URLS.get(publisher) or DEDICATED_LOGIN_URLS.get(publisher)
        with measure(metrics, "auth_seconds"):
            wait_for_access(probe.tab, None, None, None, resume, timeout,
                            "请完成当前机构认证，返回后自动复核原论文。",
                            renew_platform=publisher, login_url=entry, probe=probe)
        probe.check()
        # No second sign-in if the site sends the same article back to login.
        probe.tab = None
        with measure(metrics, "navigation_seconds"):
            visit(page, url, verification_timeout=timeout, probe=probe)
            if probe.tab is not None or probe.poll():
                raise AuthenticationRequired("复核原论文仍跳转至登录，已停止重复认证。")
        try:
            original = identify_article(url)
        except UnsupportedArticle:
            # DOI entries are verified against citation metadata by process_article.
            original = None
        if original and not original.matches(page.url):
            raise TaskError("机构认证后返回了其他论文，未放行。")
        return True
    finally:
        page.context.remove_listener("response", probe.response)
