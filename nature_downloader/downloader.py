import logging
import hashlib
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter, sleep
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error, Locator, Page, Response

from .access import Evidence
from .acm import read_acm_pdf
from .auth import AuthenticationRequired
from .collections_pdf import read_collection_pdf
from .resolver import ADDITIONAL_PROFILES, NAIST, PHYSICS_TODAY, ROYAL
from .gated_archives import read_gated_pdf
from .browser import NAVIGATION_MS, check_status
from .degruyter import read_pdf as read_degruyter_pdf
from .mdpi import read_pdf as read_mdpi_pdf
from .ieee import read_ieee_pdf
from .network import PDFNetworkError, PDF_TIMEOUTS, network_error
from .optica import read_optica_pdf
from .opticsjournal import OpticsJournalAdapter
from .oxford import read_oxford_pdf
from .resolver import Article, TaskError
from .sciencedirect import read_sciencedirect_pdf
from .timing import measure
from .validator import validate_pdf
from .wiley import read_wiley_pdf
from .article_routes import EXTENDED_PUBLISHERS
from .springer import read_springer_pdf
from .nature import read_nature_pdf
from .aip import read_aip_pdf
from .aps import read_aps_pdf

log = logging.getLogger(__name__)
READER_DOWNLOADERS = {
    **{name: read_collection_pdf for name in ADDITIONAL_PROFILES},
    "De Gruyter Brill": read_degruyter_pdf,
    "MDPI": read_mdpi_pdf,
    NAIST: read_gated_pdf,
    PHYSICS_TODAY: read_gated_pdf,
    "Nature": read_nature_pdf,
    "Springer Nature Link": read_springer_pdf,
    "ScienceDirect": read_sciencedirect_pdf,
    "Optica Publishing Group": read_optica_pdf,
    "Wiley Online Library": read_wiley_pdf,
    "Oxford Academic": read_oxford_pdf,
    "IEEE Xplore": read_ieee_pdf,
    "ACM Digital Library": read_acm_pdf,
}


APS_PDF_TIMEOUTS = PDF_TIMEOUTS


def request_pdf(
    page: Page, url: str, *, timeouts: tuple[int, ...] | None = None, metrics: dict | None = None,
    max_redirects: int | None = None,
) -> bytes:
    timeouts = timeouts or (NAVIGATION_MS,)
    preceding_attempts = len(metrics.get("pdf_attempts", [])) if metrics is not None else 0
    for attempt, timeout in enumerate(timeouts, 1):
        started = perf_counter()
        record = {"attempt": preceding_attempts + attempt, "timeout_ms": timeout}
        try:
            with measure(metrics, "pdf_request_seconds"):
                response = page.context.request.get(
                    url, headers={"Referer": page.url}, timeout=timeout, max_redirects=max_redirects,
                )
                try:
                    record["http_status"] = response.status
                    check_status(response.status, "下载 PDF", cf_mitigated=response.headers.get("cf-mitigated"),
                                 response_host=urlsplit(url).hostname,
                                 retry_after=response.headers.get("retry-after"))
                    if max_redirects == 0 and 300 <= response.status < 400:
                        raise TaskError("PDF 入口发生重定向，无法确认请求版本。")
                    data = response.body()
                    record.update(status="ok", bytes=len(data))
                    return data
                finally:
                    response.dispose()
        except Error as exc:
            failure = network_error(exc)
            record.update(status="error", code=failure.code, reason=failure.reason, retryable=failure.retryable)
            if not failure.retryable or attempt == len(timeouts):
                raise failure from None
        except TaskError as exc:
            record.update(status="error", code=exc.code, retryable=False)
            raise
        finally:
            record["elapsed_seconds"] = round(perf_counter() - started, 6)
            if metrics is not None:
                metrics.setdefault("pdf_attempts", []).append(record)
        delay = attempt
        log.info("下载重试｜%s；%d 秒后在同一会话重试（%d/%d）。", record["code"], delay, attempt + 1, len(timeouts))
        with measure(metrics, "pdf_retry_wait_seconds"):
            sleep(delay)
    raise AssertionError("PDF request attempts exhausted without a result")


def click_pdf(page: Page, button: Locator, article: Article, *, save_link: bool = False) -> bytes:
    denial: tuple[int, str | None] | None = None
    link_url = None

    def record_denial(response: Response) -> None:
        nonlocal denial
        mitigation = response.headers.get("cf-mitigated")
        if (response.status in {401, 403, 429, 451} or mitigation == "challenge") and (
            response.request.is_navigation_request()
            or response.url == link_url
            or urlsplit(response.url).path.endswith(f"/{article.id}.pdf")
        ):
            denial = (response.status, mitigation)

    page.on("response", record_denial)
    try:
        if save_link:
            cookie_banner = page.get_by_role("region", name="We value your privacy")
            reject_cookies = cookie_banner.get_by_role("button", name=re.compile(r"^Reject All(?: Cookies)?$", re.I)).first
            if reject_cookies.is_visible():
                reject_cookies.click(timeout=5000)
            href = button.get_attribute("href", timeout=1000)
            if href:
                link_url = urljoin(page.url, href)
            button.evaluate("link => { link.download = ''; }")
        with page.expect_download(timeout=15000) as event:
            if save_link and article.publisher == "IOPscience":
                # The non-modal CookieYes footer may cover a visible link in
                # background tabs. Activate the verified anchor by keyboard.
                button.press("Enter", timeout=5000)
            else:
                button.click(timeout=5000)
            if denial is not None:
                check_status(denial[0], "浏览器下载 PDF", cf_mitigated=denial[1])
        download = event.value
        if denial is not None:
            check_status(denial[0], "浏览器下载 PDF", cf_mitigated=denial[1])
        try:
            return download.path().read_bytes()
        finally:
            download.delete()
    except (Error, OSError):
        if denial is not None:
            check_status(denial[0], "浏览器下载 PDF", cf_mitigated=denial[1])
        raise TaskError("点击 PDF 控件后，浏览器未获得可保存的下载文件。") from None
    finally:
        page.remove_listener("response", record_denial)


def download_pdf(
    page: Page, article: Article, evidence: Evidence, output_dir: Path,
    *, verification_timeout: float | None = None,
    metrics: dict | None = None,
    pdf_timeouts: tuple[int, ...] | None = None,
) -> Path:
    reader = READER_DOWNLOADERS.get(article.publisher)
    if article.publisher == ROYAL:
        from .royal import verify_pdf, citation_title, page_doi
        expected_doi, expected_title = page_doi(page), citation_title(page)
    if article.publisher=='Nature' and getattr(page.context,'_paper_cloak_browser',False) is not True:
        reader=None
    if (article.publisher == "APS" and getattr(page.context, "_paper_multi", False) is True
            and evidence.pdf_url and evidence.pdf_button is not None):
        data = read_aps_pdf(page, article, evidence, verification_timeout, metrics=metrics, timeouts=pdf_timeouts)
    elif article.publisher == 'AIP Publishing' and (evidence.pdf_url is not None or evidence.pdf_button is not None):
        log.info('下载｜通过 CloakBrowser Chromium 接收 AIP 正式 PDF 及本次签发的重定向资产。')
        data = read_aip_pdf(page, article, evidence, verification_timeout, metrics=metrics, timeouts=pdf_timeouts)
    elif reader is not None and evidence.pdf_button is not None:
        if article.publisher == "IEEE Xplore" and metrics is not None:
            pacer = getattr(page, "_paper_ieee_pacer", None)
            if pacer is not None:
                pacer.acquire(page, metrics)
        log.info("下载｜通过当前浏览器会话打开 %s 的正式 PDF。", article.publisher)
        if article.publisher in {"Optica Publishing Group","ScienceDirect"} or article.publisher in ADDITIONAL_PROFILES:
            data = reader(page, evidence.pdf_button, article, verification_timeout,
                          metrics=metrics, timeouts=pdf_timeouts)
        elif article.publisher in {"Oxford Academic","IEEE Xplore","Springer Nature Link","Nature","ACM Digital Library"}:
            data = reader(page, evidence.pdf_button, article, verification_timeout,metrics=metrics,timeouts=pdf_timeouts)
        else:
            started = perf_counter()
            record = dict(attempt=1, transport='chromium_reader_fetch', timeout_ms=30000)
            try:
                with measure(metrics, 'pdf_request_seconds'):
                    data = reader(page, evidence.pdf_button, article, verification_timeout)
                record.update(status='ok', bytes=len(data))
            except TaskError as exc:
                record.update(code=exc.code, retryable=False)
                raise
            finally:
                record.setdefault('status', 'error')
                record['elapsed_seconds'] = round(perf_counter() - started, 6)
                if metrics is not None:
                    metrics.setdefault('pdf_attempts', []).append(record)
    elif evidence.pdf_url is not None:
        log.info("下载｜通过当前浏览器会话请求论文 PDF。")
        data = request_pdf(page, evidence.pdf_url,
                           timeouts=(pdf_timeouts or APS_PDF_TIMEOUTS) if article.publisher == "APS" or article.publisher in EXTENDED_PUBLISHERS else None,
                           metrics=metrics, max_redirects=0 if article.publisher == "arXiv" else None)
        if (
            article.publisher == "中国光学期刊网"
            and not data.startswith(b"%PDF-")
            and "请先登录".encode("utf-8") in data[:65536]
        ):
            raise AuthenticationRequired(OpticsJournalAdapter.login_instructions)
    elif evidence.pdf_button is not None:
        log.info("下载｜点击页面 PDF 控件，等待浏览器下载。")
        started=perf_counter();record=dict(attempt=1,transport='chromium_download',timeout_ms=15000)
        try:
            with measure(metrics,'pdf_request_seconds'):
                data = click_pdf(page, evidence.pdf_button, article, save_link=evidence.save_pdf_link)
            record.update(status='ok',bytes=len(data))
        finally:
            record.setdefault('status','error');record['elapsed_seconds']=round(perf_counter()-started,6)
            if metrics is not None:metrics.setdefault('pdf_attempts',[]).append(record)
    else:
        raise TaskError("论文页显示可访问，但没有找到正式 PDF 入口。")

    if article.publisher == ROYAL:
        verify_pdf(data, expected_doi, expected_title)
        if metrics is not None:
            metrics.update(source="royal_society", source_url=article.url.split("?")[0], version="published")
    return save_pdf(data, output_dir, article.id, metrics=metrics)


def save_pdf(data: bytes, output_dir: Path, article_id: str, *, metrics: dict | None = None) -> Path:
    with measure(metrics, "validation_seconds"):
        pages = validate_pdf(data)
        if metrics is not None:
            metrics.update(pdf_sha256=hashlib.sha256(data).hexdigest(),pdf_pages=pages)
    destination = output_dir / f"{article_id}.pdf"
    pending = None
    try:
        with measure(metrics, "write_seconds"):
            output_dir.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(dir=output_dir, suffix=".part", delete=False) as temp:
                pending = Path(temp.name)
                temp.write(data)
            pending.replace(destination)
    except OSError:
        raise TaskError(f"PDF 已校验，但无法写入 {destination}。") from None
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)
    log.info("完成｜PDF 已验证（%d 页），保存至 %s", pages, destination)
    return destination
