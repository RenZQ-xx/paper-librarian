import logging
from collections.abc import Callable
from contextlib import contextmanager
from time import monotonic, perf_counter
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import BrowserContext, Download, Error, Locator, Page, Request, Response

from .browser import BrowserVerificationRequired, auth_event, check_optica_download_limit, check_status
from .network import ExpiredPDFLink, PDFNetworkError, PDF_TIMEOUTS, ReaderTimeout, network_error
from .resolver import DGB, TaskError
from .tabs import WorkTabs
from .timing import measure

log = logging.getLogger(__name__)


def read_native_pdf_retrying(page,link,publisher,*,metrics=None,timeouts=None,**kwargs):
    """Bounded native delivery retries; publisher refusals propagate unchanged."""
    budgets=timeouts or PDF_TIMEOUTS
    offset=len(metrics.get('pdf_attempts',[])) if metrics is not None else 0
    for attempt,timeout in enumerate(budgets,1):
        started=perf_counter();record=dict(attempt=offset+attempt,timeout_ms=timeout,transport='cloakbrowser_native')
        try:
            with measure(metrics,'pdf_request_seconds'):
                data=read_native_pdf_download(page,link,publisher,timeout_ms=timeout,network_errors=True,metrics=metrics,**kwargs)
            record.update(status='ok',bytes=len(data));return data
        except PDFNetworkError as exc:
            record.update(status='error',code=exc.code,reason=exc.reason,retryable=exc.retryable)
            if not exc.retryable or attempt==len(budgets):raise
        except TaskError as exc:
            record.update(status='error',code=exc.code,retryable=False);raise
        finally:
            record['elapsed_seconds']=round(perf_counter()-started,6)
            if metrics is not None:metrics.setdefault('pdf_attempts',[]).append(record)
        with measure(metrics,'pdf_retry_wait_seconds'):page.wait_for_timeout(attempt*1000)


@contextmanager
def native_pdf_batch(context: BrowserContext, *, enabled: bool, download: bool = True):
    flag='_native_pdf_batch' if download else '_reader_pdf_batch'
    if not enabled or getattr(context, flag, False):
        yield
        return
    changed = set_pdf_download_preference(context, download=download)
    setattr(context,flag,True)
    try:
        yield
    finally:
        setattr(context,flag,False)
        if changed:
            try:
                set_pdf_download_preference(context, download=not download)
            except (Error, TaskError):
                log.warning("浏览器｜无法恢复批次开始前的 PDF 阅读器偏好。")


def set_pdf_download_preference(context: BrowserContext, *, download: bool) -> bool:
    settings = context.new_page()
    try:
        settings.goto("chrome://settings/content/pdfDocuments", wait_until="domcontentloaded", timeout=12000)
        choice = settings.locator(f'settings-collapse-radio-button[name="{str(download).lower()}"]')
        option = choice.get_by_role("radio")
        option.wait_for(timeout=8000)
        if option.get_attribute("aria-checked") == "true":
            return False
        option.click(timeout=5000)
        if option.get_attribute("aria-checked") != "true":
            raise TaskError("无法设置 Chromium 的 PDF 阅读器。")
        return True
    finally:
        settings.close()


def _reader_page(context: BrowserContext, source: Response, matches_pdf: Callable[[str], bool]) -> Page:
    try:
        return source.frame.page
    except Error:
        # A PDF popup can receive its navigation response before Playwright attaches its frame.
        deadline = monotonic() + 10
        while context.pages and monotonic() < deadline:
            for tab in context.pages:
                if any(matches_pdf(frame.url) for frame in tab.frames):
                    return tab
            context.pages[0].wait_for_timeout(250)
        raise TaskError("出版商已返回 PDF，但浏览器未打开对应的阅读器。") from None


def _human_check(tab: Page) -> bool:
    """Only inspect explicit, visible human-verification prompts in the PDF tab."""
    try:
        return tab.evaluate(r"""() => {
            const labels = [...document.querySelectorAll('h1,h2,legend,label,[role="heading"],[role="alert"],iframe[title]')];
            return labels.some(el => el.getClientRects().length && getComputedStyle(el).visibility === 'visible'
                && /^(?:please )?(?:verify (?:that )?you(?: are|'re) (?:a )?human|are you (?:a )?human|human verification|verify you are not a robot|请进行人机验证|请验证您是人类)[?!.。？ ]*$/i
                   .test((el.innerText || el.title || '').trim()));
        }""") is True
    except Error:
        return False  # The tab may have navigated or handed off a download.


class PDFControlBlocked(TaskError):
    code = "pdf_control_blocked"


def wait_for_pdf_response(
    page: Page,
    link: Locator,
    publisher: str,
    matches_pdf: Callable[[str], bool],
    matches_delivery: Callable[[str], bool],
    verification_timeout: float | None,
    *,
    use_keyboard: bool = False,
    timeout_ms: int = 30000,
    network_errors: bool = False,
    download_received: Callable[[], bool] | None = None,
    metrics: dict | None = None,
    activate: Callable[[], Page | None] | None = None,
) -> Response | None:
    source: Response | None = None
    challenge: Response | None = None
    denial: Response | None = None
    failure: TaskError | None = None
    html_delivery: Response | None = None
    pending: set[Request] = set()
    request_seen = False
    stage = f"打开 {publisher} PDF"

    def record(response: Response) -> None:
        nonlocal source, challenge, denial, failure, html_delivery
        asset = matches_pdf(response.url)
        if not asset and not matches_delivery(response.url):
            return
        status = response.status
        pending.discard(response.request)
        if publisher == "Optica Publishing Group" and status == 307:
            target=urlsplit(urljoin(response.url,response.headers.get("location","")))
            if target.path == "/status/static307.htm" and target.hostname == urlsplit(response.url).hostname:
                failure=ExpiredPDFLink()
                return
        mitigation = response.headers.get("cf-mitigated")
        mime = response.headers.get("content-type", "").partition(";")[0]
        if publisher == "Optica Publishing Group" and status == 200 and mime == "text/html":
            html_delivery=response
        if (status in {401, 429, 451} or (status == 403 and mitigation != "challenge")
                or (status == 420 and publisher == "IEEE Xplore")):
            denial = response
            if publisher == "IEEE Xplore":
                pacer = getattr(page, "_paper_ieee_pacer", None)
                if pacer is not None:
                    pacer.denied(page._paper_ieee_index, response)
        elif (publisher in {DGB, "MIT DSpace"} and status in {202, 405}
              and (response.headers.get("x-amzn-waf-action") in {"captcha", "challenge"}
                   or (publisher == "MIT DSpace" and status == 405 and mime == "text/html"))):
            challenge = response
        elif mitigation == "challenge" and source is None:
            challenge = response
        elif publisher == "MDPI" and status == 428:
            failure = TaskError("MDPI 下载前置条件未满足（HTTP 428），未收到 PDF。")
            failure.code = "mdpi_precondition"
        elif publisher in {"ScienceDirect", "MDPI", DGB, "MIT DSpace"} and status >= 400:
            # An explicit HTTP failure is not a silent reader timeout.
            denial = response
        elif asset and status in {200, 206} and mime == "application/pdf" and source is None:
            source = response

    def requested(request: Request) -> None:
        nonlocal request_seen
        if matches_pdf(request.url) or matches_delivery(request.url):
            request_seen = True
            pending.add(request)

    def failed(request: Request) -> None:
        nonlocal failure
        pending.discard(request)
        if not (matches_pdf(request.url) or matches_delivery(request.url)):
            return
        message = request.failure or ""
        # Chromium intentionally aborts navigations handed to its download manager.
        if "ERR_ABORTED" not in message:
            failure = network_error(Error(message))

    context = page.context
    context.on("response", record)
    if network_errors:
        context.on("request", requested)
        context.on("requestfailed", failed)
    try:
        click_error = None
        target = None
        try:
            with measure(metrics,"pdf_control_seconds"):
                if activate is not None:
                    target = activate()
                elif use_keyboard:
                    link.press("Enter", timeout=9000, no_wait_after=True)
                else:
                    link.click(timeout=9000, no_wait_after=True)
        except Error as exc:
            # Chromium may interrupt the click navigation when its PDF reader takes over.
            click_error = exc
        waiting_started = perf_counter()
        deadline = monotonic() + (5 if click_error is not None and challenge is None else timeout_ms / 1000)
        waiting = False
        while (source is None and denial is None and failure is None and monotonic() < deadline
               and not (download_received is not None and download_received())):
            if html_delivery is not None:
                try:
                    delivery_page=html_delivery.frame.page
                    if (delivery_page.url==html_delivery.url
                        and delivery_page.evaluate("document.readyState") != "loading"):
                        check_optica_download_limit(delivery_page,html_delivery)
                        html_delivery=None
                except Error:
                    # The publisher may redirect the HTML interstitial immediately.
                    html_delivery=None
            if (publisher == "ScienceDirect" and target is not None and not waiting
                    and challenge is None and _human_check(target)):
                if metrics is not None:
                    metrics["pdf_verification_detected"] = True
                if verification_timeout is None:
                    raise BrowserVerificationRequired("ScienceDirect PDF 页要求人工验证，已转入待补办。")
                waiting = True
                deadline = monotonic() + verification_timeout
                auth_event(context, "verification")
                log.info("浏览器验证｜请在当前 ScienceDirect PDF 标签页完成网站验证。")
            if challenge is not None and not waiting:
                if metrics is not None:
                    metrics["pdf_verification_detected"] = True
                if verification_timeout is None:
                    if publisher in {DGB, "MIT DSpace"}:
                        raise BrowserVerificationRequired(f"{publisher} PDF 页要求人工验证，已转入待补办。")
                    check_status(challenge.status, stage, cf_mitigated="challenge")
                deadline = monotonic() + verification_timeout
                waiting = True
                auth_event(context, "verification")
                try:
                    challenge.frame.page.bring_to_front()
                except Error:
                    # The challenge can redirect before its tab is brought to the front.
                    pass
                log.info("浏览器验证｜请在当前 %s PDF 标签页完成网站验证。", publisher)
            if not context.pages:
                break
            context.pages[0].wait_for_timeout(250)
        if denial is not None:
            check_status(denial.status, stage,response_host=urlsplit(denial.url).hostname,
                         retry_after=denial.headers.get("retry-after"))
        if source is not None:
            return source
        if challenge is not None and publisher in {DGB, "MIT DSpace"}:
            if download_received is not None and download_received():
                return None
            raise BrowserVerificationRequired(f"{publisher} PDF 页验证未完成，已转入待补办。")
        if challenge is not None:
            check_status(challenge.status, stage, cf_mitigated="challenge")
        if download_received is not None and download_received():
            return None
        if waiting:
            raise BrowserVerificationRequired(f"{publisher} PDF 页验证未完成，已转入待补办。")
        if failure is not None:
            raise failure
        if network_errors and pending:
            raise PDFNetworkError("network_timeout", True, "timeout")
        if click_error is not None:
            if (publisher == "Optica Publishing Group" and network_errors and not request_seen
                    and "intercepts pointer events" in str(click_error)):
                raise PDFControlBlocked("Optica 页面遮挡了 PDF 按钮，未观察到下载请求。") from None
            raise click_error
        if (publisher == "ScienceDirect" and network_errors and target is not None
                and context.pages and monotonic() >= deadline and not target.is_closed()
                and (matches_delivery(target.url) or matches_pdf(target.url))):
            raise ReaderTimeout("ScienceDirect 阅读器等待超时，没有收到这篇论文的 PDF。")
        raise TaskError(f"{publisher} 阅读器没有收到这篇论文的 PDF。")
    finally:
        if metrics is not None and "waiting_started" in locals():
            if publisher == "Optica Publishing Group" and network_errors:
                metrics["optica_pdf_request_seen"] = request_seen
                metrics["optica_pdf_click_error"] = click_error is not None
            metrics["pdf_response_wait_seconds"]=round(metrics.get("pdf_response_wait_seconds",0)+perf_counter()-waiting_started,6)
        context.remove_listener("response", record)
        if network_errors:
            context.remove_listener("request", requested)
            context.remove_listener("requestfailed", failed)


def _read_from_toolbar(viewer: Page) -> bytes:
    viewer.bring_to_front()
    deadline = monotonic() + 15
    while monotonic() < deadline:
        for frame in viewer.frames:
            if not frame.url.startswith("chrome-extension://"):
                continue
            button = frame.locator('cr-icon-button#save[iron-icon="cr:download"]').first
            if button.is_visible():
                with viewer.expect_download(timeout=20000) as event:
                    button.press("Enter", timeout=6500)
                download = event.value
                try:
                    return download.path().read_bytes()
                finally:
                    download.delete()
        viewer.wait_for_timeout(250)
    raise TaskError("Chromium PDF 阅读器未显示下载按钮。")


def read_pdf_in_chromium(
    page: Page,
    link: Locator,
    publisher: str,
    *,
    matches_pdf: Callable[[str], bool],
    matches_delivery: Callable[[str], bool],
    verification_timeout: float | None,
) -> bytes:
    viewer = None
    restore_download = False
    try:
        if not getattr(page.context,'_reader_pdf_batch',False):
            restore_download = set_pdf_download_preference(page.context, download=False)
        page.bring_to_front()
        source = wait_for_pdf_response(page, link, publisher, matches_pdf, matches_delivery, verification_timeout)
        assert source is not None
        viewer = _reader_page(page.context, source, matches_pdf)
        return _read_from_toolbar(viewer)
    except (Error, OSError):
        raise TaskError(f"未能从 {publisher} 的 Chromium PDF 阅读器保存文件。") from None
    finally:
        if viewer is not None and viewer is not page and not viewer.is_closed():
            viewer.close()
        if restore_download:
            try:
                set_pdf_download_preference(page.context, download=True)
            except (Error, TaskError):
                log.warning("浏览器｜无法恢复 %s 配置的 PDF 下载偏好。", publisher)


def read_native_pdf_download(
    page: Page,
    link: Locator,
    publisher: str,
    *,
    matches_pdf: Callable[[str], bool],
    matches_delivery: Callable[[str], bool],
    verification_timeout: float | None,
    timeout_ms: int = 30000,
    network_errors: bool = False,
    metrics: dict | None = None,
    use_keyboard: bool = True,
    activate: Callable[[], Page | None] | None = None,
) -> bytes:
    context = page.context
    received: Download | None = None
    tabs: list[Page] = []
    owner = getattr(page, "_paper_work_tabs", None)
    scoped = isinstance(owner, WorkTabs)
    restore_reader = False
    transfer_failure: PDFNetworkError | None = None

    def failed_transfer(request: Request) -> None:
        nonlocal transfer_failure
        message = request.failure or ""
        if (matches_pdf(request.url) or matches_delivery(request.url)) and "ERR_ABORTED" not in message:
            transfer_failure = network_error(Error(message))

    def record_download(download: Download) -> None:
        nonlocal received
        if received is None and matches_pdf(download.url):
            received = download

    def watch_tab(tab: Page) -> None:
        tabs.append(tab)
        tab.on("download", record_download)

    try:
        if not getattr(context, "_native_pdf_batch", False):
            restore_reader = set_pdf_download_preference(context, download=True)
        if network_errors:
            context.on("requestfailed", failed_transfer)
        if not scoped:
            page.bring_to_front()
        watch_tab(page)
        if scoped:
            owner.watchers.append(watch_tab)
        else:
            context.on("page", watch_tab)
        wait_for_pdf_response(
            page, link, publisher, matches_pdf, matches_delivery, verification_timeout, use_keyboard=use_keyboard,
            timeout_ms=timeout_ms, network_errors=network_errors,
            download_received=lambda: received is not None, metrics=metrics,
            activate=activate,
        )
        deadline = monotonic() + 20
        while received is None and context.pages and monotonic() < deadline:
            context.pages[0].wait_for_timeout(250)
        if received is None:
            raise TaskError(f"{publisher} 未交付对应的浏览器 PDF 下载。")
        try:
            with measure(metrics,"pdf_transfer_seconds"):
                return received.path().read_bytes()
        finally:
            received.delete()
    except Error as exc:
        if network_errors:
            raise transfer_failure or network_error(exc) from None
        raise TaskError(f"未能从 {publisher} 的浏览器会话保存 PDF。") from None
    except OSError:
        raise TaskError(f"未能从 {publisher} 的浏览器会话保存 PDF。") from None
    finally:
        if scoped:
            if watch_tab in owner.watchers:
                owner.watchers.remove(watch_tab)
        else:
            context.remove_listener("page", watch_tab)
        if network_errors:
            context.remove_listener("requestfailed", failed_transfer)
        for tab in tabs:
            if not tab.is_closed():
                tab.remove_listener("download", record_download)
                if network_errors and tab is not page:
                    tab.close()
        if restore_reader:
            try:
                set_pdf_download_preference(context, download=False)
            except (Error, TaskError):
                log.warning("浏览器｜无法恢复 %s 配置的 PDF 下载偏好。", publisher)
