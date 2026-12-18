"""Journal articles on the De Gruyter Brill site, including migrated back issues."""
from html import unescape
from io import BytesIO
import re
import unicodedata
from urllib.parse import urljoin

from pypdf import PdfReader

from .access import Evidence
from .pdf_viewer import read_native_pdf_retrying
from .resolver import DGB, TaskError, degruyter_doi
from .validator import validate_pdf


def metadata(page, article):
    fields = page.locator('meta[name^="citation_" i]').evaluate_all(
        "els => els.map(e => [e.name.toLowerCase(), e.content.trim()])")

    def values(name):
        return {v for k, v in fields if k == "citation_" + name and v}

    doi = degruyter_doi(article.url)
    titles = values("title")
    if (not doi or degruyter_doi(page.url) != doi or len(titles) != 1 or not values("journal_title")
            or {v.casefold().removeprefix("https://doi.org/") for v in values("doi")} != {doi}):
        raise TaskError("De Gruyter Brill 期刊、题名或 DOI 缺失或不符。")
    if any(degruyter_doi(urljoin(page.url, v), pdf=True) != doi for v in values("pdf_url")):
        raise TaskError("De Gruyter Brill 声明的 PDF 与论文不符。")
    return doi, titles.pop()


class DeGruyterAdapter:
    login_instructions = "请在 De Gruyter Brill 论文页通过 Manage Access 完成授权，然后返回原文。"

    def inspect(self, page, article):
        doi, _ = metadata(page, article)
        opened = page.locator(".license-type-open-access, .accessOpenAccess").filter(visible=True).count() > 0
        controls = page.locator("a.downloadCompletePdfArticle, a.ga_download_button_pdf_article")
        for link in controls.filter(visible=True).all():
            if degruyter_doi(urljoin(page.url, link.get_attribute("href") or ""), pdf=True) == doi:
                return Evidence("yes", opened, False, False, None, link)
        if not opened and page.locator(".institutional-access, .accessManagement").filter(visible=True).count():
            return Evidence("no", False, True, True, None, None)
        raise TaskError("De Gruyter Brill 未提供本篇正式 PDF 的下载按钮。")


def _compact(text):
    text = unescape(re.sub(r"<[^>]+>", "", text))
    return "".join(c for c in unicodedata.normalize("NFKC", text).casefold() if c.isalnum())


def verify(data, doi, title):
    validate_pdf(data)
    try:
        doc = PdfReader(BytesIO(data), strict=True)
        front = doc.pages[0].extract_text() or ""
    except Exception:
        raise TaskError("De Gruyter Brill PDF 首页不可读。") from None
    key = _compact(title)
    if not key or key not in _compact(front):
        raise TaskError("De Gruyter Brill PDF 首页题名不符，未保存。")
    pattern = r"\s*".join(re.escape(c) for c in doi.casefold())
    if not re.search(r"(?<!\d)" + pattern + r"(?![\w/-]|\.[a-z0-9])", front.casefold()):
        printed = re.sub(r"\s+", "", front.casefold())
        # Early CEJP issues predate printed DOIs. Require the embedded title too.
        if (not doi.startswith("10.2478/bf") or "10.2478/" in printed or "10.1515/" in printed
                or len(key) < 24 or not doc.metadata or _compact(doc.metadata.title or "") != key):
            raise TaskError("De Gruyter Brill PDF 首页 DOI 或旧刊内嵌题名未通过核对。")


def read_pdf(page, link, article, verification_timeout, *, metrics=None, timeouts=None):
    doi, title = metadata(page, article)
    if (not link or not link.is_visible() or (metrics and metrics.get("article_doi", doi) != doi)
            or degruyter_doi(urljoin(page.url, link.get_attribute("href") or ""), pdf=True) != doi):
        raise TaskError("De Gruyter Brill PDF 入口已改变。")
    data = read_native_pdf_retrying(
        page, link, DGB, matches_pdf=lambda u: degruyter_doi(u, pdf=True) == doi,
        matches_delivery=lambda u: False, verification_timeout=verification_timeout,
        metrics=metrics, timeouts=timeouts)
    verify(data, doi, title)
    if metrics is not None:
        metrics.update(source=DGB, source_url=article.url.split("?")[0].split("#")[0], version="published")
    return data
