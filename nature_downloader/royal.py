"""Royal Society journal articles and verified public versions of record."""
import hashlib
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from io import BytesIO
from time import perf_counter
from urllib.parse import quote, unquote, urljoin, urlsplit

from playwright.sync_api import Error, Locator, TimeoutError
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from . import pmc
from .access import Evidence
from .parallel_auth import current_lane
from .resolver import NEW_DOIS, ROYAL, TaskError, additional_page, identify_article
from .timing import measure
from .validator import validate_pdf

log = logging.getLogger(__name__)
CALTECH = "https://authors.library.caltech.edu"


def requested_doi(url):
    entry = additional_page(url)
    doi = entry[1] if entry else unquote(urlsplit(url).path).strip("/").lower()
    return doi if NEW_DOIS[ROYAL].fullmatch(doi) else None


def page_doi(page):
    values = page.locator('meta[name="citation_doi" i],meta[name="dc.identifier" i]').evaluate_all(
        "els=>els.map(e=>e.content)")
    dois = {v.lower().strip().removeprefix("https://doi.org/").removeprefix("doi:").strip() for v in values}
    dois = {d for d in dois if d.startswith("10.")}
    if len(dois) == 1 and NEW_DOIS[ROYAL].fullmatch(next(iter(dois))):
        return dois.pop()
    raise TaskError("Royal Society 论文页缺少唯一的期刊 DOI。")


def citation_title(page):
    titles = page.locator('meta[name="citation_title" i]').evaluate_all("els=>els.map(e=>e.content.trim())")
    return titles[0] if len(titles) == 1 else ""


def verify_pdf(data, doi, title):
    validate_pdf(data)
    try:
        text = PdfReader(BytesIO(data), strict=True).pages[0].extract_text() or ""
    except (PyPdfError, ValueError, TypeError, KeyError, IndexError, OSError):
        raise TaskError("Royal Society PDF 首页无法核对。") from None
    if (not title or pmc._compact(title) not in pmc._compact(text)
            or not re.search(re.escape(doi) + r"(?![0-9])", re.sub(r"\s+", "", text.lower()))):
        raise TaskError("Royal Society PDF 首页 DOI 或标题不符，未保存。")


def _dismiss_cookie_banner(page):
    # Only the publisher's cookie banner. Never touch sign-in or consent forms.
    if urlsplit(page.url).netloc != "royalsocietypublishing.org":
        return
    notice = page.get_by_text(re.compile(r"Your choice regarding cookies on this site", re.I)).first
    if not notice.is_visible():
        return
    reject = page.get_by_role("button", name="Reject all cookies", exact=True).or_(
        page.get_by_role("link", name="Reject all cookies", exact=True)).filter(visible=True)
    if reject.count() != 1:
        return
    try:
        reject.click(timeout=2500)
        notice.wait_for(state="hidden", timeout=2000)
        log.info("Royal Society｜已拒绝可选 Cookie。")
    except TimeoutError:
        log.info("Royal Society｜Cookie 提示未确认关闭，继续检查本篇权限。")


def read_publisher_pdf(page, link, source, verification_timeout, metrics, timeouts):
    """Follow only redirects from this article's verified PDF control."""
    from .pdf_viewer import read_native_pdf_retrying
    from .tabs import auxiliary_page
    allowed = {source}

    def follow(request):
        previous = request.redirected_from
        dest = urlsplit(request.url)
        if (previous and previous.url in allowed and dest.scheme == "https"
                and (dest.netloc == "royalsocietypublishing.org"
                     or re.fullmatch(r"watermark[0-9]*\.silverchair\.com", dest.netloc))):
            allowed.add(request.url)

    def activate():
        tab = auxiliary_page(page)
        tab.goto(source, referer=page.url, wait_until="domcontentloaded", timeout=30000)

    page.context.on("request", follow)
    try:
        return read_native_pdf_retrying(
            page, link, ROYAL, metrics=metrics, timeouts=timeouts,
            matches_pdf=allowed.__contains__, matches_delivery=allowed.__contains__,
            verification_timeout=verification_timeout, activate=activate, use_keyboard=False,
        )
    finally:
        page.context.remove_listener("request", follow)


class RoyalInstitution:
    """Open the publisher's institution menu once per interactive login."""
    def __init__(self):
        self.menu = self.entered = False
        self.fed = self.chosen = self.submitted = False

    def advance(self, page):
        parts = urlsplit(page.url)
        if parts.scheme != "https" or parts.netloc != "royalsocietypublishing.org" or self.submitted:
            return False
        if parts.path.rstrip("/") == "/institutional-login":
            return self._select_school(page)
        if self.entered or not additional_page(page.url):
            return False
        _dismiss_cookie_banner(page)
        institution = page.locator('a[href]').filter(visible=True, has_text=re.compile(
            r"^\s*sign in via your institution\s*$", re.I))
        if institution.count() == 1:
            dest = urlsplit(urljoin(page.url, institution.get_attribute("href", timeout=1000) or ""))
            if (dest.scheme != "https" or dest.netloc != parts.netloc or
                    dest.path.rstrip("/") != "/institutional-login"):
                return False
            self.entered = True
            institution.click(timeout=3000)
            log.info("Royal Society｜已进入机构登录。")
            return True
        menu = page.locator('button.at-signin-dropdown[type="button"]:visible')
        if not self.menu and menu.count() == 1 and menu.get_attribute("aria-expanded", timeout=800) != "true":
            self.menu = True
            menu.click(timeout=2500)
            log.info("Royal Society｜已打开 Sign in 菜单。")
            return True
        return False

    def _select_school(self, page):
        federation = page.locator("select#FederationDropdown.at-shibboleth-fed:visible")
        school = page.locator("select#InstitutionDropdown.at-shibboleth-inst:visible")
        if federation.count() != 1 or school.count() != 1:
            return False
        group = federation.locator("option").filter(has_text=re.compile(r"^\s*CSTCloudFederation\s*$"))
        if group.count() != 1:
            return False
        selected = federation.input_value(timeout=800)
        if not selected and not self.fed:
            self.fed = True
            federation.select_option(label="CSTCloudFederation", timeout=1500)
            log.info("Royal Society｜已选择 CSTCloudFederation，等待机构列表。")
            return True
        if not selected or selected != group.get_attribute("value", timeout=800):
            return False
        entity = "https://idp.ustc.edu.cn/idp/shibboleth"
        option = school.locator(f'option[value="{entity}"]')
        if (option.count() != 1 or option.inner_text(timeout=800).strip() !=
                "University of Science and Technology of China"):
            return False
        choice = school.input_value(timeout=800)
        if not choice and not self.chosen:
            self.chosen = True
            school.select_option(value=entity, timeout=1500)
            return True
        submit = page.locator("a#shibbolethSelectBtn.at-shibboleth-signin-button:visible")
        if choice != entity or submit.count() != 1 or submit.inner_text(timeout=800).strip() != "Select":
            return False
        self.submitted = True
        submit.click(timeout=3000)
        log.info("Royal Society｜已选择中国科学技术大学，等待学校返回。")
        return True


class RoyalAdapter:
    login_instructions = "请在 Royal Society 论文页完成机构登录并返回原文。"

    def inspect(self, page, article):
        doi = page_doi(page)
        if requested_doi(article.url) not in (None, doi):
            raise TaskError("Royal Society 入口与页面 DOI 不符。")
        _dismiss_cookie_banner(page)
        metadata = page.locator('meta[name="citation_pdf_url"]').evaluate_all("els=>els.map(e=>e.content)")
        for a in page.locator('a[href*="/article-pdf/"],a[href*="/doi/pdf/"]').filter(visible=True).all():
            url = urljoin(page.url, a.get_attribute("href") or "")
            parts = urlsplit(url)
            if (parts.scheme == "https" and parts.netloc == "royalsocietypublishing.org"
                    and (parts.path.lower() == "/doi/pdf/" + doi or
                         (parts.path.endswith(".pdf") and url in metadata))):
                return Evidence("", False, False, False, None, a)
        if page.get_by_text(re.compile(r"sign in via your institution|institutional login|access through your institution|purchase this article|^get access$", re.I)).filter(visible=True).count():
            return Evidence("no", False, True, True, None, None)
        return Evidence("", False, False, False, None, None)


@dataclass(frozen=True)
class PublishedCopy:
    source: str
    url: str
    title: str
    pdf: str | Locator
    checksum: str = ""


def _caltech_record(page, doi):
    record = page.url
    if not re.fullmatch(re.escape(CALTECH) + r"/records/[a-z0-9]+-[a-z0-9]+", record):
        return None
    identifiers = page.locator('a[href^="https://doi.org/"]').evaluate_all("els=>els.map(e=>e.pathname.slice(1).toLowerCase())")
    if set(identifiers) != {doi} or not citation_title(page):
        return None
    links = page.locator('a[href*="/files/"][href$=".pdf?download=1"]').filter(visible=True)
    published = [a for a in links.all() if re.match(r"^Published\s*-\s*", a.evaluate("a=>a.parentElement.innerText.trim()"))]
    if len(published) != 1:
        return None
    link = published[0]
    target = link.evaluate("a=>a.href")
    if not re.fullmatch(re.escape(record) + r"/files/[^/?#]+\.pdf\?download=1", target):
        return None
    rows = links.evaluate_all("els=>els.map(a=>[a.href,a.closest('tr')?.innerText || ''])")
    checks = {m[1] for url, row in rows if url == target and (m := re.search(r"md5:\s*([a-f0-9]{32})", row, re.I))}
    if len(checks) == 1:
        return PublishedCopy("caltech_authors", record, citation_title(page), link, checks.pop().lower())
    return None


def _pmc_request(page, fn, value):
    # urllib blocks the Playwright dispatcher. Only pass plain strings to the
    # worker, leaving every browser operation on the shared session thread.
    if current_lane.get() is None and not getattr(page.context, "_parallel_delivery", False):
        return fn(value)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="royal-pmc") as worker:
        result = worker.submit(fn, value)
        while not result.done():
            page.wait_for_timeout(50)
        return result.result()


def find_copy(page, doi):
    entry = _pmc_request(page, pmc.open_entry, doi)
    if entry:
        archive, pdf, title = entry
        return PublishedCopy("pubmed_central", archive, title, pdf)
    try:
        search = CALTECH + "/search?q=" + quote(f'"{doi}"', safe="")
        response = page.goto(search, wait_until="domcontentloaded", timeout=15000)
        if not response or response.status != 200 or not page.url.startswith(CALTECH + "/search?"):
            return None
        page.locator('a[href*="/records/"], :text-matches("0 result|no results", "i")').first.wait_for(timeout=7000)
        hrefs = page.locator('a[href*="/records/"]').evaluate_all("els=>els.map(e=>e.href)")
        records = dict.fromkeys(h for h in hrefs if re.fullmatch(re.escape(CALTECH) + r"/records/[a-z0-9]+-[a-z0-9]+", h))
        for record in list(records)[:3]:
            response = page.goto(record, wait_until="domcontentloaded", timeout=15000)
            if not response or response.status != 200:
                break
            copy = _caltech_record(page, doi)
            if copy:
                return copy
    except Error:
        log.info("Royal Society｜机构库查询未完成，继续出版社入口。")
    return None


def deliver_copy(copy, doi, page, output_dir, metrics, on_ready, check_only):
    article = identify_article("https://royalsocietypublishing.org/doi/" + doi)
    log.info("Royal Society｜找到公开出版版 %s · %s", copy.source, doi)
    if metrics is not None:
        metrics.update(source=copy.source, source_url=copy.url, article_doi=doi, access_kind="open",
                       version="published")
    if check_only:
        return None
    if on_ready:
        on_ready()
    from .downloader import save_pdf
    started = perf_counter()
    attempt = dict(attempt=1, transport=copy.source, status="error")
    try:
        with measure(metrics, "pdf_request_seconds"):
            data = _read_copy(copy, page, article)
        verify_pdf(data, doi, copy.title)
        attempt.update(status="ok", bytes=len(data))
    except TaskError as exc:
        attempt["code"] = exc.code
        raise
    finally:
        if metrics is not None:
            attempt["elapsed_seconds"] = round(perf_counter() - started, 6)
            metrics.setdefault("pdf_attempts", []).append(attempt)
    return save_pdf(data, output_dir, article.id, metrics=metrics)


def _read_copy(copy, page, article):
    from .downloader import click_pdf
    if isinstance(copy.pdf, str):
        try:
            return _pmc_request(page, pmc._read, copy.pdf)
        except OSError:
            raise TaskError("PubMed Central 正式版暂时无法读取。") from None
    data = click_pdf(page, copy.pdf, article)
    if hashlib.md5(data, usedforsecurity=False).hexdigest() != copy.checksum:
        raise TaskError("CaltechAUTHORS 文件与出版版校验值不符。")
    return data
