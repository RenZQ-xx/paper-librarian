"""PDF controls on institutional records, Rinton back issues and journal DOI pages."""
import re
from io import BytesIO
from urllib.parse import unquote, urljoin, urlsplit

from pypdf import PdfReader
from pypdf.errors import PyPdfError
from playwright.sync_api import TimeoutError

from .access import Evidence, visible_controls
from .pdf_viewer import read_native_pdf_retrying
from .resolver import LMU, RFC, RINTON, ROYAL, TF, UVA, WS, TaskError, additional_page
from .validator import validate_pdf


def declared_doi(page, *, include_publication_doi=False):
    selector = 'meta[name="citation_doi" i],meta[name="dc.identifier" i]'
    if include_publication_doi:
        # Legacy Taylor & Francis pages can put only a local ID and pages in DC.Identifier.
        selector += ',meta[name="publication_doi" i]'
    values = page.locator(selector).evaluate_all(
        "els => els.map(e => e.content)"
    )
    normalized = (v.strip().casefold().removeprefix("https://doi.org/").removeprefix("doi:").strip()
                  for v in values)
    return {v for v in normalized if v.startswith("10.") and "/" in v}


def _has_doi_link(page, doi):
    links = page.locator("a[href]").evaluate_all("els => els.map(e => e.href)")
    return any(urlsplit(url).netloc.lower() in {"doi.org", "dx.doi.org"}
               and unquote(urlsplit(url).path).casefold() == "/" + doi for url in links)


def _visible_pdf(page, targets):
    for link in page.locator('a[href*=".pdf" i]').filter(visible=True).all():
        href = urljoin(page.url, link.get_attribute("href") or "")
        if href in targets:
            return link
    return None


class ArchiveAdapter:
    def inspect(self, page, article):
        publisher, identifier = additional_page(article.url)
        metadata = declared_doi(page)
        if publisher != UVA and not (metadata == {identifier} or
                                     (not metadata and _has_doi_link(page, identifier))):
            raise TaskError("原文档页面 DOI 缺失或与地址不符。")

        urls = set(page.locator('meta[name="citation_pdf_url"], meta[name="DC.identifier" i]').evaluate_all(
            "els => els.map(e => e.content)"
        ))
        if publisher == RFC:
            urls &= {"https://www.rfc-editor.org/rfc/" + identifier.split("/")[1] + ".pdf"}
        elif publisher == LMU:
            number = identifier.rsplit(".", 1)[1]
            urls = {u for u in urls if re.fullmatch(
                rf"https://edoc\.ub\.uni-muenchen\.de/{number}/1/[^/#?]+\.pdf", u, re.I)}
        elif publisher == RINTON:
            # An individual back-issue DOI page links the paper title to one PDF.
            volume, issues = identifier.split("qic")[1].split(".")
            issue = issues.rsplit("-", 1)[0].replace("-", "")
            # Volume 2 also lives under xqic1 in the early archive. Keep
            # matching the actual volume and issue in the inner directory.
            archive = "xqic1|" if volume == "2" else ""
            pattern = rf"https://www\.rintonpress\.com/(?:journals|{archive}xx?qic{volume})/qic-{volume}-{issue}/[\w.-]+\.pdf"
            links = page.locator("a[href]").evaluate_all("els => els.map(e => e.href)")
            urls = {url for url in links if re.fullmatch(pattern, url, re.I)}
        elif publisher == UVA:
            # Restrict this alternative source to published Quantum articles.
            if len(metadata) != 1 or not re.fullmatch(r"10\.22331/q-\d{4}-\d\d-\d\d-\d+", next(iter(metadata))):
                raise TaskError("UvA 记录没有可核对的 Quantum DOI。")
            slug = next(iter(metadata)).split("/")[1]
            urls = {u for u in urls if re.fullmatch(rf"https://pure\.uva\.nl/ws/files/\d+/{slug}\.pdf", u, re.I)}
        else:
            raise TaskError("文档平台不支持。")
        button = _visible_pdf(page, urls) if len(urls) == 1 else None
        if button is None:
            raise TaskError("没有找到与原文档一致的唯一正式 PDF 入口。")
        if publisher == UVA and "(Final published version)" not in button.locator("..").inner_text():
            raise TaskError("资料库未明确标注正式出版版。")
        return Evidence("", publisher != RINTON, False, False, None, button)


LOGIN = re.compile(r"(?:institutional (?:login|access)|(?:sign in|log in|access) (?:via|through|with) (?:your |an )?institution)", re.I)
GATE = re.compile(r"^(?:No Access|Get (?:full )?access|Purchase (?:this article|PDF)|You do not have access|Log in to access)\b", re.I)


class JournalDOIAdapter:
    login_instructions = "请从出版社的机构登录入口完成认证并返回原论文。"

    def inspect(self, page, article):
        publisher, doi = additional_page(article.url)
        if publisher not in {TF, WS} or declared_doi(page, include_publication_doi=publisher == TF) != {doi}:
            raise TaskError("期刊页声明的 DOI 缺失或与请求不一致。")
        if publisher == TF:
            try:
                page.locator('a[href*="/action/showLogin"],a[href*="/doi/pdf/"],h1').filter(
                    visible=True, has_text=re.compile(r"\S")).first.wait_for(timeout=6000)
            except TimeoutError:
                pass
        labels = [s.strip() for s in page.locator("body").inner_text(timeout=6000).splitlines()]
        restricted = any(GATE.match(s) for s in labels)
        # Navigation and footer links also say "Open Access".
        opened = page.locator('main [class*="access" i]:not(a)').filter(
            has_text=re.compile(r"^\s*(?:Open Access|Free Access|Free to Access)\s*$", re.I)
        ).filter(visible=True).count() > 0
        login = bool(self._login_entries(page))
        button = None
        if not restricted:
            for link in page.locator('a[href*="/doi/pdf/" i]').filter(visible=True).all():
                href = urlsplit(urljoin(page.url, link.get_attribute("href") or ""))
                if (href.scheme == "https" and href.netloc == urlsplit(page.url).netloc
                        and unquote(href.path).casefold() == "/doi/pdf/" + doi
                        and "supplement" not in link.inner_text().casefold()):
                    button = link
                    break
        return Evidence("", opened and button is not None, restricted, login, None, button)

    def _login_entries(self, page):
        entries = visible_controls(page, LOGIN)
        if not entries and urlsplit(page.url).hostname == "www.tandfonline.com":
            entries = page.locator('a[href*="/action/showLogin"]').filter(visible=True).all()
        return entries

    def open_login(self, page):
        entries = self._login_entries(page)
        if entries:
            if urlsplit(page.url).hostname == "www.tandfonline.com":
                href = urljoin(page.url, entries[0].get_attribute("href") or "")
                if urlsplit(href).netloc == "www.tandfonline.com" and urlsplit(href).path == "/action/showLogin":
                    page.goto(href, wait_until="domcontentloaded", timeout=40000)
                    return
            entries[0].click(timeout=8000)


def read_collection_pdf(page, link, article, verification_timeout, *, metrics=None, timeouts=None):
    href = urljoin(page.url, link.get_attribute("href") or "")
    target = urlsplit(href)
    if target.scheme != "https" or target.netloc != ("pure.uva.nl" if article.publisher == UVA else urlsplit(article.url).netloc):
        raise TaskError("文档 PDF 地址发生变化，已停止。")

    if article.publisher == ROYAL:
        from .royal import read_publisher_pdf
        return read_publisher_pdf(page, link, href, verification_timeout, metrics, timeouts)

    def matches(url):
        parts = urlsplit(url)
        return (parts.scheme, parts.netloc, parts.path) == (target.scheme, target.netloc, target.path)

    data = read_native_pdf_retrying(
        page, link, article.publisher, matches_pdf=matches, matches_delivery=matches,
        verification_timeout=verification_timeout, metrics=metrics, timeouts=timeouts, use_keyboard=False,
    )
    if article.publisher == UVA:
        validate_pdf(data)
        try:
            reader = PdfReader(BytesIO(data))
            cover = " ".join(reader.pages[0].extract_text().casefold().split())
            first = "".join(reader.pages[1].extract_text().casefold().split())
        except (IndexError, ValueError, PyPdfError):
            raise TaskError("无法核对 UvA 出版版的封面及正文。") from None
        title = page.locator('meta[name="citation_title"]').get_attribute("content") or ""
        def compact(s):
            return "".join(c for c in s.casefold() if c.isalnum())
        if not (next(iter(declared_doi(page))) in cover and "document version final published version" in cover
                and "published in quantum" in cover and "license cc by" in cover
                and title and compact(title) in compact(cover) and compact(title) in compact(first)
                and re.search(r"arxiv:\d{4}\.\d{4,5}v\d+", first)):
            raise TaskError("UvA 文档的出版版、题名、DOI 或许可核验未通过。")
    return data
