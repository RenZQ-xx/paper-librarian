"""Public MDPI journal pages and publisher-controlled PDF downloads."""
from html import unescape
from io import BytesIO
import re
import unicodedata
from urllib.parse import parse_qs, urljoin, urlsplit

from playwright.sync_api import TimeoutError
from pypdf import PdfReader

from .access import Evidence
from .browser import BrowserVerificationRequired
from .pdf_viewer import read_native_pdf_retrying
from .resolver import MDPI, MDPI_DOI, MDPI_HOSTS, TaskError, mdpi_page
from .validator import validate_pdf


def metadata(page):
    fields = page.locator('meta[name^="citation_" i]').evaluate_all(
        "els => els.map(e => [e.name.toLowerCase(), e.content.trim()])")
    dois = {v.casefold().removeprefix("https://doi.org/") for k, v in fields if k == "citation_doi" and v}
    titles = {v for k, v in fields if k == "citation_title" and v}
    if len(dois) != 1 or not MDPI_DOI.fullmatch(next(iter(dois))) or len(titles) != 1:
        raise TaskError("MDPI 页面缺少唯一、有效的 DOI 或题名。")
    links = {urljoin(page.url, v) for k, v in fields if k == "citation_pdf_url" and v}
    return dois.pop(), titles.pop(), links


def _article_pdf(url, landing):
    parts = urlsplit(url)
    return parts.path.endswith("/pdf") and mdpi_page(url) == landing


def _cdn_pdf(url, landing):
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc.lower() not in {"mdpi-res.com", "res.mdpi.com", "www.mdpi-res.com"}:
        return False
    # The publisher may serve a versioned file from the article_deploy directory.
    match = re.fullmatch(r"/(?:d_attachment/)?([\w-]+)/(\1-(\d{1,5})-(\d{1,10}))/article_deploy/"
                         r"\2(?:-v\d+)?\.pdf", parts.path, re.I | re.ASCII)
    if not match:
        return False
    volume, _, number = urlsplit(landing).path.rsplit("/", 3)[1:]
    return number.isdecimal() and (int(match[3]), int(match[4])) == (int(volume), int(number))


def matches_pdf(url, landing):
    try:
        parts = urlsplit(url)
        if _article_pdf(url, landing) or _cdn_pdf(url, landing):
            return True
        if (parts.scheme == "https" and parts.netloc.lower() in MDPI_HOSTS
                and parts.path == "/api/articles/single/download-from-url"):
            targets = parse_qs(parts.query, max_num_fields=12).get("url", [])
            return len(targets) == 1 and _cdn_pdf(targets[0], landing)
    except ValueError:
        pass
    return False


class MDPIAdapter:
    def inspect(self, page, article):
        if mdpi_page(page.url) != article.url:
            raise TaskError("MDPI 当前页面与原始文章不一致。")
        if page.locator('iframe[title*="challenge" i], iframe[src*="captcha"]').filter(visible=True).count():
            raise BrowserVerificationRequired("MDPI 页面需要人工验证。")
        _, _, links = metadata(page)
        if links and not all(matches_pdf(url, article.url) for url in links):
            raise TaskError("MDPI 声明的 PDF 不属于这篇论文。")
        for link in page.locator("a[href*='/pdf'], a[href*='.pdf']").filter(visible=True).all():
            href = urljoin(page.url, link.get_attribute("href") or "")
            if _article_pdf(href, article.url) or (href in links and _cdn_pdf(href, article.url)):
                return Evidence("yes", True, False, False, None, link)
        raise TaskError("MDPI 文章页未提供可核对的 PDF 控件。")


def _compact(text):
    text = unescape(re.sub(r"<[^>]+>", "", text))
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def verify(data, doi, title):
    validate_pdf(data)
    try:
        front = PdfReader(BytesIO(data), strict=True).pages[0].extract_text() or ""
    except Exception:
        raise TaskError("MDPI PDF 首页不可读。") from None
    # DOI can wrap between the slash and suffix, or across printed lines.
    pattern = r"\s*".join(re.escape(c) for c in doi)
    if (not _compact(title) or _compact(title) not in _compact(front)
            or not re.search(r"(?<!\d)" + pattern + r"(?![\w/-]|\.[a-z0-9])", front.casefold())):
        raise TaskError("MDPI PDF 首页题名或 DOI 不符，未保存。")


def read_pdf(page, link, article, verification_timeout, *, metrics=None, timeouts=None):
    doi, title, _ = metadata(page)
    landing = article.url
    if mdpi_page(page.url) != landing or (metrics and metrics.get("article_doi", doi) != doi):
        raise TaskError("MDPI 文章在交付前已改变。")

    def activate():
        # The site's download action is bound after the server-rendered link appears.
        try:
            page.wait_for_load_state("load", timeout=12000)
            page.wait_for_function(
                """() => performance.getEntriesByType('resource').some(e =>
                   e.name.endsWith('/api/articles/single/aside') ||
                   e.name.endsWith('/api' + location.pathname + '/request'))""",
                timeout=3500)
        except TimeoutError:
            pass
        if not link.is_visible() or not matches_pdf(urljoin(page.url, link.get_attribute("href") or ""), landing):
            raise TaskError("MDPI 下载链接已改变。")
        link.evaluate("el => el.click()")

    def delivery(url):
        parts = urlsplit(url)
        return (parts.scheme == "https" and parts.netloc.lower() in MDPI_HOSTS
                and parts.path in {"/api/articles/single/download", "/api/articles/single/download-from-url"})

    data = read_native_pdf_retrying(
        page, link, MDPI, matches_pdf=lambda u: matches_pdf(u, landing),
        matches_delivery=delivery, verification_timeout=verification_timeout,
        metrics=metrics, timeouts=timeouts, activate=activate)
    verify(data, doi, title)
    if metrics is not None:
        metrics.update(source="MDPI", source_url=landing, version="published")
    return data
