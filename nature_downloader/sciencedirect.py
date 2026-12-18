import re
import logging
from time import perf_counter
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Locator, Page, TimeoutError

from .tabs import auxiliary_page
from .access import Evidence, visible_controls
from .pdf_viewer import read_native_pdf_download
from .network import PDFNetworkError,PDF_TIMEOUTS
from .timing import measure
from .browser import visit
from .auth import AuthenticationRequired
from .access import Access,detect_access
from .resolver import TaskError
from .resolver import Article, sciencedirect_path, sciencedirect_pii

VIEW_PDF = re.compile(r"^View\s+PDF(?:[.\s]+Opens in a new (?:window|tab)\.?)?$", re.I)
PURCHASE_PDF = re.compile(r"^Purchase\s+PDF$", re.I)
LOGIN = re.compile(
    r"^(?:Sign in|(?:Access|Check access) through your (?:institution|organization))$", re.I
)
OPEN_ACCESS = re.compile(r"^Open access$", re.I)
log=logging.getLogger(__name__)


class ScienceDirectAdapter:
    login_instructions = (
        "请从 ScienceDirect 论文页选择 Sign in，再进入 Sign in via your organization 完成机构认证。"
        "若未返回原论文，在当前标签页重新打开论文，或在终端按回车。"
    )

    def inspect(self, page: Page, article: Article) -> Evidence:
        expected = _pdf_paths(article)
        # Entitlement hydration can show a label before assigning its PDF href.
        pdf_controls=page.get_by_role("link",name=VIEW_PDF).or_(page.get_by_role("button",name=VIEW_PDF)).and_(
            page.locator(",".join(f'[href*="{path}"]' for path in expected)))
        purchase_controls=page.get_by_role("link",name=PURCHASE_PDF).or_(page.get_by_role("button",name=PURCHASE_PDF))
        controls=pdf_controls.or_(purchase_controls)
        try:
            controls.filter(visible=True).first.wait_for(timeout=15000)
        except TimeoutError:
            pass

        pdf_button = None
        for button in pdf_controls.filter(visible=True).all():
            href = button.get_attribute("href", timeout=1000)
            if href and sciencedirect_path(urljoin(page.url, href)) in expected:
                pdf_button = button
                break
        purchase = pdf_button is None and bool(visible_controls(page, PURCHASE_PDF))
        return Evidence(
            access_meta="",
            open_access_badge=pdf_button is not None and bool(page.get_by_text(OPEN_ACCESS).filter(visible=True).count()),
            preview=purchase,
            institution_entry=purchase and bool(visible_controls(page, LOGIN)),
            pdf_url=None,
            pdf_button=pdf_button,
        )

    def article_doi(self,page: Page) -> str | None:
        for tag in page.locator('meta[name="citation_doi"],meta[name="dc.identifier"]').all():
            value=(tag.get_attribute('content',timeout=1000) or '').strip().casefold()
            if value.startswith('10.1016/'):
                return value
        return None


def _pdf_paths(article: Article) -> tuple[str, str]:
    base = f"/science/article/pii/{sciencedirect_pii(article.url)}"
    return f"{base}/pdfft", f"{base}/pdf"


def _is_pdf_asset(url: str, article: Article) -> bool:
    parts = urlsplit(url)
    pii = sciencedirect_pii(article.url)
    return (
        parts.scheme == "https" and parts.netloc == "pdf.sciencedirectassets.com"
        and pii is not None and re.search(rf"(?<![A-Z0-9]){pii}(?![A-Z0-9])", parts.path) is not None
    )


def read_sciencedirect_pdf(
    page: Page, link: Locator, article: Article, verification_timeout: float | None,
    *,metrics: dict | None=None,timeouts: tuple[int,...] | None=None,
) -> bytes:
    expected = _pdf_paths(article)
    budgets=timeouts or PDF_TIMEOUTS
    offset=len(metrics.get('pdf_attempts',[])) if metrics is not None else 0
    for attempt,timeout in enumerate(budgets,1):
        started=perf_counter()
        record=dict(attempt=offset+attempt,timeout_ms=timeout,transport='cloakbrowser_native')
        try:
            # Keep the publisher-issued href intact and use Chromium's network
            # stack. Sharing cookies with APIRequestContext is insufficient.
            href=urljoin(page.url,link.get_attribute('href') or '')
            if sciencedirect_path(href) not in expected:
                raise TaskError('ScienceDirect 未提供原论文的正式 PDF 链接。')
            def navigate_pdf():
                target=auxiliary_page(page)
                target.goto(href,referer=page.url,wait_until='domcontentloaded',timeout=timeout)
                return target
            record['activation']='chromium_navigation_get'
            with measure(metrics,'pdf_request_seconds'):
                data=read_native_pdf_download(page,link,article.publisher,
                    matches_pdf=lambda url:_is_pdf_asset(url,article) or sciencedirect_path(url) in expected,
                    matches_delivery=lambda url:sciencedirect_path(url) in expected,
                    verification_timeout=verification_timeout,timeout_ms=timeout,network_errors=True,
                    metrics=metrics,use_keyboard=False,activate=navigate_pdf)
            record.update(status='ok',bytes=len(data))
            return data
        except PDFNetworkError as exc:
            record.update(status='error',code=exc.code,reason=exc.reason,retryable=exc.retryable)
            if not exc.retryable or attempt==len(budgets):raise
        except Exception as exc:
            record.update(status='error',code=getattr(exc,'code','download_failed'),
                          retryable=bool(getattr(exc, 'retryable', False)))
            raise
        finally:
            record['elapsed_seconds']=round(perf_counter()-started,6)
            if metrics is not None:metrics.setdefault('pdf_attempts',[]).append(record)
        log.info('下载重试｜ScienceDirect 临时 PDF 网络故障，%d 秒后在原会话重试（%d/%d）。',attempt,attempt+1,len(budgets))
        with measure(metrics,'pdf_retry_wait_seconds'):page.wait_for_timeout(attempt*1000)
        with measure(metrics,'navigation_seconds'):visit(page,article.url,verification_timeout=verification_timeout)
        with measure(metrics,'inspection_seconds'):evidence=ScienceDirectAdapter().inspect(page,article)
        access=detect_access(evidence)
        if access is Access.NEEDS_AUTH:raise AuthenticationRequired(ScienceDirectAdapter.login_instructions)
        if access not in {Access.OPEN,Access.AVAILABLE} or evidence.pdf_button is None:
            raise TaskError('ScienceDirect 重查后未提供原论文的正式 PDF 入口。')
        link=evidence.pdf_button
    raise AssertionError('ScienceDirect PDF attempts exhausted')
