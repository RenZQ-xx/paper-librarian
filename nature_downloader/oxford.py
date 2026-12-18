import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Locator, Page

from .access import Evidence, visible_controls
from .pdf_viewer import read_native_pdf_retrying
from .resolver import Article, TaskError, oxford_path

PDF_LABEL = re.compile(r"\bPDF\b", re.IGNORECASE)
INSTITUTION_LOGIN = re.compile(
    r"^(?:Sign in through your institution|(?:Access|Sign in) via your institution|Institutional (?:sign in|login))$",
    re.IGNORECASE,
)
SIGN_IN = re.compile(r"^sign in$", re.IGNORECASE)
RESTRICTED = re.compile(
    r"^(?:You do not (?:currently )?have access to this article|"
    r"Get access(?: to this article)?|Purchase (?:article )?access)\.?\s*$",
    re.IGNORECASE,
)
OPEN_LICENSE = re.compile(r"\bthis is an open access article\b", re.IGNORECASE)
SILVERCHAIR_WATERMARK = re.compile(r"watermark\d*\.silverchair\.com", re.IGNORECASE)


class OxfordAdapter:
    login_instructions = (
        "请在 Oxford Academic 的 Sign in through your institution 入口完成机构认证。"
        "若登录后未返回原论文，在当前标签页重新打开原论文，或在终端按回车。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        doi = page.locator('meta[name="citation_doi"]').get_attribute("content", timeout=5000)
        if doi is None:
            raise TaskError("Oxford Academic 论文页缺少 DOI。")
        filename = doi.casefold().rsplit("/", 1)[-1] + ".pdf"
        article_path = oxford_path(article.url)
        if article_path is None:
            raise TaskError("Oxford Academic 论文地址无效。")
        journal = article_path.split("/")[1].casefold()
        prefixes = (f"/{journal}/article-pdf/", f"/{journal}/advance-article-pdf/")
        body = page.locator("body").inner_text(timeout=6000)
        restricted = any(RESTRICTED.fullmatch(line.strip()) for line in body.splitlines())
        button = None
        if not restricted:
            for link in visible_controls(page, PDF_LABEL):
                href = link.get_attribute("href", timeout=1200)
                path = (oxford_path(urljoin(page.url, href or "")) or "").casefold()
                if path.startswith(prefixes) and path.rsplit("/", 1)[-1] == filename:
                    button = link
                    break
        institution = restricted and bool(visible_controls(page, INSTITUTION_LOGIN) or visible_controls(page, SIGN_IN))
        return Evidence(
            access_meta="",
            open_access_badge=button is not None and bool(OPEN_LICENSE.search(body)),
            preview=restricted,
            institution_entry=institution,
            pdf_url=None,
            pdf_button=button,
        )

    def open_login(self, page: Page) -> None:
        choices = visible_controls(page, INSTITUTION_LOGIN)
        if not choices:
            sign_in = visible_controls(page, SIGN_IN)
            if sign_in:
                sign_in[0].click(timeout=5000)
                choices = visible_controls(page, INSTITUTION_LOGIN)
        if choices:
            choices[0].click(timeout=8500)


def read_oxford_pdf(
    page: Page, link: Locator, article: Article, verification_timeout: float | None,
    *,metrics:dict|None=None,timeouts:tuple[int,...]|None=None
) -> bytes:
    href = link.get_attribute("href", timeout=1200)
    entry = oxford_path(urljoin(page.url, href or ""))
    if entry is None or not entry.endswith(".pdf"):
        raise TaskError("Oxford Academic 的 PDF 控件未指向出版社文件。")
    filename = entry.rsplit("/", 1)[-1].casefold()

    def matches_delivery(url: str) -> bool:
        return oxford_path(url) == entry

    def matches_pdf(url: str) -> bool:
        if matches_delivery(url):
            return True
        parts = urlsplit(url)
        return (
            parts.scheme == "https"
            and SILVERCHAIR_WATERMARK.fullmatch(parts.netloc) is not None
            and parts.path.rsplit("/", 1)[-1].casefold() == filename
        )

    return read_native_pdf_retrying(
        page, link, article.publisher,
        matches_pdf=matches_pdf,
        matches_delivery=matches_delivery,
        verification_timeout=verification_timeout,
        metrics=metrics,timeouts=timeouts,
    )
