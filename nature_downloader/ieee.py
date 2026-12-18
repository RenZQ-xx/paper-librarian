import re
from time import perf_counter
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from playwright.sync_api import Locator, Page

from .tabs import auxiliary_page
from .access import Evidence, visible_controls
from .pdf_viewer import native_pdf_batch,wait_for_pdf_response,read_native_pdf_download
from .timing import measure
from .resolver import Article, ieee_path

PDF_LABEL = re.compile(r"\bPDF\b", re.IGNORECASE)
RESTRICTED = re.compile(r"^Sign in to Continue Reading$", re.IGNORECASE)
INSTITUTION = re.compile(r"^Institutional Sign In$", re.IGNORECASE)
OPEN_ACCESS = re.compile(r"^Open Access$", re.IGNORECASE)
READER = "/stamp/stamp.jsp"
PDF_ENDPOINTS = {READER, "/stamppdf/getpdf.jsp"}


def _matches_reader(url: str, document: str) -> bool:
    if (ieee_path(url) or "").casefold() not in PDF_ENDPOINTS:
        return False
    return parse_qs(urlsplit(url).query).get("arnumber") == [document]


def ieee_institution_login_url(_article: Article) -> str:
    # Use the return target from USTC's resource directory. The auth workflow
    # reopens the original article after IEEE redirects to its homepage.
    query = urlencode({
        "entityId": "https://idp.ustc.edu.cn/idp/shibboleth",
        "url": "https://ieeexplore.ieee.org",
    })
    return f"https://ieeexplore.ieee.org/servlet/wayf.jsp?{query}"


class IEEEAdapter:
    login_instructions = (
        "请在 IEEE Xplore 跳转到的科大统一身份认证页面完成机构登录。"
        "若停在 IEEE 首页，请在当前标签页打开原论文，或在终端按回车重新检查。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        document = article.id.removeprefix("ieee-")
        # IEEE renders the document controls after the navigation has completed.
        login = page.get_by_role("button", name=RESTRICTED).or_(page.get_by_role("link", name=RESTRICTED))
        reader = page.locator(f'a[href*="{READER}"][href*="arnumber={document}"]')
        # Some migrated journals show a disabled PDF action instead of a
        # "Sign in to Continue Reading" control. It is never a download link.
        denied = page.locator('a[title="You do not have access to this PDF" i],button[title="You do not have access to this PDF" i]')
        login.or_(reader).or_(denied).filter(visible=True).first.wait_for(state="visible", timeout=16000)
        restricted = bool(visible_controls(page, RESTRICTED)) or bool(denied.filter(visible=True).count())
        button = None
        if not restricted:
            for control in visible_controls(page, PDF_LABEL):
                href = control.get_attribute("href", timeout=1200)
                if href and _matches_reader(urljoin(page.url, href), document):
                    button = control
                    break
        return Evidence(
            access_meta="",
            open_access_badge=button is not None and bool(page.get_by_text(OPEN_ACCESS).first.is_visible()),
            preview=restricted,
            institution_entry=restricted and bool(visible_controls(page, INSTITUTION)),
            pdf_url=None,
            pdf_button=button,
        )


def read_ieee_pdf(page: Page, link: Locator, article: Article, verification_timeout: float | None,
                  *,metrics:dict|None=None,timeouts:tuple[int,...]|None=None) -> bytes:
    document = article.id.removeprefix("ieee-")
    filename = re.compile(rf"0*{re.escape(document)}\.pdf", re.IGNORECASE)

    def is_pdf(url: str) -> bool:
        path = ieee_path(url) or ""
        return filename.fullmatch(path.rsplit("/", 1)[-1]) is not None or (
            path.casefold() == "/stamppdf/getpdf.jsp" and _matches_reader(url, document)
        )

    started=perf_counter()
    budget=(timeouts or (30000,))[0]
    record=dict(attempt=len(metrics.get('pdf_attempts',[]))+1 if metrics is not None else 1,
                transport='cloakbrowser_reader_asset_native',timeout_ms=budget)
    try:
        with native_pdf_batch(page.context,enabled=True),measure(metrics,'pdf_request_seconds'):
            with measure(metrics,'reader_asset_discovery_seconds'):
                source=wait_for_pdf_response(page,link,article.publisher,is_pdf,
                    lambda url:_matches_reader(url,document),verification_timeout,
                    timeout_ms=budget,network_errors=True,metrics=metrics)
            # Only use the PDF that the authorized reader actually returned.
            # Keep its parameters in memory, never in the public route cache.
            asset=source.url
            referer=source.request.headers.get('referer',page.url)
            for tab in page.context.pages:
                if _matches_reader(tab.url,document):tab.evaluate('window.stop()')
            def activate():
                tab=auxiliary_page(page)
                tab.goto(asset,referer=referer,wait_until='domcontentloaded',timeout=budget)
            with measure(metrics,'native_asset_seconds'):
                data=read_native_pdf_download(page,link,article.publisher,matches_pdf=is_pdf,
                    matches_delivery=lambda url:_matches_reader(url,document),verification_timeout=verification_timeout,
                    timeout_ms=budget,network_errors=True,metrics=metrics,activate=activate)
        record.update(status='ok',bytes=len(data));return data
    finally:
        record.setdefault('status','error');record['elapsed_seconds']=round(perf_counter()-started,6)
        if metrics is not None:metrics.setdefault('pdf_attempts',[]).append(record)
