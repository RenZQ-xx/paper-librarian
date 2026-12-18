import base64
import logging
import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error, Locator, Page

from .tabs import auxiliary_page
from .access import Evidence, visible_controls
from .auth import AuthenticationRequired
from .browser import AccessStopped, NAVIGATION_MS, check_status, wait_for_browser_verification
from .pdf_viewer import set_pdf_download_preference, wait_for_pdf_response
from .resolver import Article, TaskError, WILEY_BOOK_PATH, wiley_doi, wiley_path

log = logging.getLogger(__name__)
PDF_BUTTON = re.compile(r"^(?:Download )?PDF$", re.IGNORECASE)
BOOK_CHAPTER = re.compile(r"(10\.\d{4,9}/\d{13})\.ch\d+")
BOOK_PDF = re.compile(r"^(?:Download (?:entire |full |all |book )?(?:book )?PDF|Download (?:full |entire )?book|PDF)$", re.I)
ACCOUNT_LOGIN = re.compile(r"^Log in or Register$", re.IGNORECASE)
INSTITUTION_LOGIN = re.compile(r"^Institutional Login$", re.IGNORECASE)
READER_GATE = re.compile(r"^(?:Get Full Access|Purchase (?:Instant )?Access)$", re.IGNORECASE)
RESTRICTED = re.compile(
    r"^(?:Get Full Access|Get Access|Purchase (?:Instant )?Access|"
    r"You do not (?:currently )?have access to this (?:article|content)|"
    r"Log in to access (?:this|the) (?:article|full text))\b",
    re.IGNORECASE,
)
FULL_ACCESS = re.compile(
    r"^(?:Full Access$|You (?:currently )?have (?:full )?access\b|(?:Full[- ]text )?Access (?:provided by|via)\b)",
    re.IGNORECASE,
)


def _control_path(page: Page, link: Locator) -> str:
    href = link.get_attribute("href", timeout=1200)
    return (wiley_path(urljoin(page.url, href)) or "").casefold() if href else ""


class WileyAdapter:
    login_instructions = (
        "请在 Wiley Online Library 的 Institutional Login 入口完成机构认证。"
        "若登录后未返回原论文，在当前标签页重新打开原论文，或在终端按回车。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        doi = wiley_doi(article.url)
        if WILEY_BOOK_PATH.fullmatch(wiley_path(article.url) or ""):
            return self._inspect_book(page, doi)
        labels = [line.strip() for line in page.locator("body").inner_text(timeout=6000).splitlines()]
        restricted = any(RESTRICTED.match(line) for line in labels)
        opened = any(line.casefold() in {"open access", "free access"} for line in labels)
        entitled = any(FULL_ACCESS.match(line) for line in labels)
        login = restricted or bool(visible_controls(page, INSTITUTION_LOGIN) or visible_controls(page, ACCOUNT_LOGIN))
        button = None
        if not restricted:
            paths = {f"/doi/pdf/{doi}", f"/doi/pdfdirect/{doi}"}
            chapter = BOOK_CHAPTER.fullmatch(doi or "")
            book_pdf = f"/doi/pdf/{chapter[1]}" if chapter else None
            for control in visible_controls(page, PDF_BUTTON):
                target = _control_path(page, control)
                if target in paths:
                    if opened or entitled:
                        button = control
                    else:
                        login = True
                    break
                if target == book_pdf:
                    if opened or entitled:
                        # The book-level control points to the catalog workflow.
                        button = control
                    else:
                        login = True
        return Evidence(
            access_meta="yes" if entitled else "",
            open_access_badge=opened,
            preview=restricted,
            institution_entry=login,
            pdf_url=None,
            pdf_button=button,
        )

    def _inspect_book(self, page, doi):
        reader = page.get_by_role("link", name="View and download full book", exact=True)
        for link in reader.all():
            if link.is_visible() and _control_path(page, link) == f"/doi/epub/{doi}":
                return Evidence("yes", False, False, False, None, link)
        # Chapter "Free Access" labels (especially Front Matter) say nothing
        # about permission to retrieve the complete book.
        links = visible_controls(page, BOOK_PDF)
        allowed = {f"/doi/{kind}/{doi}" for kind in ("pdf", "pdfdirect", "epdf")}
        button = next((link for link in links if _control_path(page, link) in allowed), None)
        if button is not None:
            return Evidence("", False, False, False, None, button)
        if visible_controls(page, INSTITUTION_LOGIN) or visible_controls(page, ACCOUNT_LOGIN):
            return Evidence("", False, True, True, None, None)
        raise TaskError("Wiley 目录未提供本书 DOI 对应的整书 PDF，未用前言或单章代替。")

    def open_login(self, page: Page) -> None:
        choices = visible_controls(page, INSTITUTION_LOGIN)
        if not choices:
            account = visible_controls(page, ACCOUNT_LOGIN)
            if account:
                account[0].click(timeout=5000)
                choices = visible_controls(page, INSTITUTION_LOGIN)
        for link in choices:
            href = link.get_attribute("href", timeout=1200)
            if href and wiley_path(urljoin(page.url, href)) == "/action/ssostart":
                link.click(timeout=8500)
                return
        response = page.goto(
            "https://onlinelibrary.wiley.com/action/ssostart",
            wait_until="domcontentloaded",
            timeout=40000,
        )
        if response is not None and response.headers.get("cf-mitigated") != "challenge":
            check_status(response.status, "Wiley 机构登录")


def _chapter_catalog_link(
    page: Page, article: Article, book_doi: str, delivery_paths: set[str],
    verification_timeout: float | None,
) -> Locator:
    catalog_path = f"/doi/book/{book_doi}"
    origin = urlsplit(page.url).netloc

    def matches_catalog(url: str) -> bool:
        return urlsplit(url).netloc == origin and (wiley_path(url) or "").casefold() in {
            catalog_path, f"/book/{book_doi}",
        }

    catalog = auxiliary_page(page)
    response = catalog.goto(urljoin(page.url, catalog_path), wait_until="domcontentloaded", timeout=NAVIGATION_MS)
    if response is None:
        raise TaskError("未收到 Wiley 电子书目录响应。")
    mitigation = response.headers.get("cf-mitigated")
    if mitigation == "challenge" and verification_timeout is not None and matches_catalog(response.url):
        wait_for_browser_verification(
            catalog, article, verification_timeout, matches_url=matches_catalog, document="电子书目录",
        )
    else:
        check_status(response.status, "打开 Wiley 电子书目录", cf_mitigated=mitigation,
                     response_host=urlsplit(response.url).hostname, retry_after=response.headers.get("retry-after"))
    if not matches_catalog(catalog.url):
        raise TaskError("Wiley 跳转后的页面与请求的电子书目录不一致。")
    links = catalog.locator('a[href*="/doi/pdf/" i], a[href*="/doi/epdf/" i]')
    for control in links.all():
        if _control_path(catalog, control) in delivery_paths and control.is_visible() and control.is_enabled():
            return control
    raise TaskError("Wiley 电子书目录没有找到该章节的独立 PDF 入口。")


def _read_pdf_in_page(page: Page, url: str) -> bytes:
    origin = urlsplit(page.url)
    target = urlsplit(url)
    if (origin.scheme, origin.netloc) != (target.scheme, target.netloc):
        raise TaskError("Wiley PDF 的来源与当前论文会话不一致。")
    payload = page.evaluate(
        """async (url) => {
            const response = await fetch(url, {
                credentials: 'same-origin',
                redirect: 'error',
                signal: AbortSignal.timeout(30000),
            });
            const status = response.status;
            const mitigation = response.headers.get('cf-mitigated');
            const type = response.headers.get('content-type')?.split(';')[0].toLowerCase();
            if (!response.ok || type !== 'application/pdf') {
                return {status, mitigation, body: null};
            }
            const bytes = new Uint8Array(await response.arrayBuffer());
            let text = '';
            for (let offset = 0; offset < bytes.length; offset += 16384) {
                text += String.fromCharCode(...bytes.subarray(offset, offset + 16384));
            }
            return {status, mitigation, body: btoa(text)};
        }""",
        url,
    )
    check_status(payload["status"], "Wiley PDF", cf_mitigated=payload["mitigation"])
    if payload["body"] is None:
        raise TaskError("Wiley 的 PDF 请求未返回 PDF 内容。")
    return base64.b64decode(payload["body"], validate=True)


def read_wiley_pdf(
    page: Page, link: Locator, article: Article, verification_timeout: float | None
) -> bytes:
    doi = wiley_doi(article.url)
    source_path = f"/doi/pdfdirect/{doi}"
    delivery_paths = {f"/doi/pdf/{doi}", f"/doi/epdf/{doi}"}
    restore = False
    try:
        if WILEY_BOOK_PATH.fullmatch(wiley_path(article.url) or "") and _control_path(page, link) == f"/doi/epub/{doi}":
            link.click(timeout=9000)
            for _ in range(100):
                reader = next((tab for tab in page.context.pages if
                               (wiley_path(tab.url) or "").casefold() == f"/doi/epub/{doi}"), None)
                if reader is not None:
                    break
                page.wait_for_timeout(150)
            if reader is None:
                raise TaskError("未收到 Wiley 整书阅读器。")
            reader.locator('[aria-label="Download"]').filter(visible=True).first.click(timeout=20000)
            choices = reader.locator(f'a[href*="{source_path}" i]').filter(visible=True)
            choices.first.wait_for(timeout=7000)
            pdf = next((entry for entry in choices.all() if _control_path(reader, entry) == source_path), None)
            if pdf is None:
                raise TaskError("Wiley 阅读器未提供整书 DOI 对应的 PDF。")
            return _read_pdf_in_page(reader, urljoin(reader.url, pdf.get_attribute("href")))
        if not getattr(page.context,'_native_pdf_batch',False):
            restore = set_pdf_download_preference(page.context, download=True)
        page.bring_to_front()
        chapter = BOOK_CHAPTER.fullmatch(doi or "")
        if chapter and _control_path(page, link) == f"/doi/pdf/{chapter[1]}":
            log.info("Wiley｜从电子书目录查找章节 DOI %s 的独立 PDF。", doi)
            link = _chapter_catalog_link(page, article, chapter[1], delivery_paths, verification_timeout)
        source = wait_for_pdf_response(
            page, link, article.publisher,
            lambda url: (wiley_path(url) or "").casefold() == source_path,
            lambda url: (wiley_path(url) or "").casefold() in delivery_paths,
            verification_timeout,
        )
        return _read_pdf_in_page(page, source.url)
    except (AccessStopped, AuthenticationRequired):
        raise
    except (Error, TaskError) as exc:
        if article.matches(page.url) and visible_controls(page, READER_GATE):
            raise AuthenticationRequired(WileyAdapter.login_instructions) from None
        if isinstance(exc, TaskError):
            raise
        raise TaskError("未能通过当前 Wiley 浏览器会话读取正式 PDF。") from None
    finally:
        if restore:
            try:
                set_pdf_download_preference(page.context, download=False)
            except (Error, TaskError):
                log.warning("浏览器｜无法恢复 Wiley 配置的 PDF 下载偏好。")
