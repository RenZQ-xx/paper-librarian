import re
import logging
from time import perf_counter
from urllib.parse import urljoin

from playwright.sync_api import Error, Locator, Page, TimeoutError

from .access import Evidence, visible_controls
from .access import Access, detect_access
from .auth import AuthenticationRequired
from .browser import visit
from .network import ExpiredPDFLink, PDFNetworkError, PDF_TIMEOUTS
from .pdf_viewer import read_native_pdf_download
from .resolver import Article, optica_path, optica_query
from .timing import measure

log = logging.getLogger(__name__)

PDF_LABEL = re.compile(r"^(?:Get PDF|PDF Article|Download PDF|PDF)$", re.IGNORECASE)
LOGIN_LABEL = re.compile(r"^log ?in$", re.IGNORECASE)
INSTITUTION_LABEL = re.compile(r"^(?:Institutional Login|China CARSI Member Access)$", re.IGNORECASE)
PDF_ENTRY = re.compile(r"/(?:[a-z][a-z0-9-]*/)?viewmedia\.cfm", re.IGNORECASE)


def _cookie_button(page: Page) -> Locator:
    # Only the Consent Studio dialog on the publisher page. Never select a
    # generic Reject on a login, institutional release, or verification page.
    dialog = page.locator('.consent-studio .cookie-banner[role="dialog"]').filter(
        has=page.locator("#ConsentStudioConsentModalTitle").filter(
            has_text=re.compile(r"our website uses cookies", re.I)))
    return dialog.get_by_role("button", name=re.compile(r"^Reject all$", re.I))


def _reject_optional_cookies(page: Page, button: Locator) -> None:
    if not optica_path(page.url) or not button.is_visible():
        return
    try:
        button.click(timeout=2500)
        button.wait_for(state="hidden", timeout=2000)
    except TimeoutError:
        log.info("Optica｜Cookie 窗口未确认关闭，保留原选择。")
        return
    page._optica_cookie_rejections = getattr(page, "_optica_cookie_rejections", 0) + 1
    log.info("Optica｜已拒绝可选 Cookie，弹窗已关闭。")


def _click_control(page: Page, control: Locator, timeout: int) -> None:
    # Consent Studio can mount *during* Playwright's actionability checks.
    # Scope the handler to this click, including retries on the same page.
    button = _cookie_button(page)
    page.add_locator_handler(button, lambda: _reject_optional_cookies(page, button),
                             times=1, no_wait_after=True)
    try:
        control.click(timeout=timeout, no_wait_after=True)
    finally:
        if not page.is_closed():
            page.remove_locator_handler(button)


def _matches_pdf_entry(url: str, identifier: str) -> bool:
    if not PDF_ENTRY.fullmatch(optica_path(url) or ""):
        return False
    query = optica_query(url)
    if any(key in query for key in ("figure","imagetype","am")):
        return False
    for key,values in query.items():
        if key in {"compressed","compress","compression","lowres"} and values not in (["0"],["false"],["no"]):
            return False
        if any(value in {"compressed","lowres","low-resolution"} for value in values):
            return False
    return (
        query.get("uri") == [identifier]
        and query.get("seq", ["0"]) == ["0"]
        and query.get("html", ["false"]) == ["false"]
    )


class OpticaAdapter:
    login_instructions = (
        "请在 Optica 的 LOGIN 菜单选择 Institutional Login 或 China CARSI Member Access 完成机构认证。"
        "若未返回原论文，在当前标签页重新打开论文，或在终端按回车。"
    )

    @staticmethod
    def ustc_identity(page: Page) -> bool:
        if not optica_path(page.url):
            return False
        notices = page.locator(".access-permissions.accessible p.muted:visible").all_inner_texts()
        return any(" ".join(text.split()).casefold() ==
                   "full-text access provided by university of science and technology of china"
                   for text in notices)

    def inspect(self, page: Page, article: Article) -> Evidence:
        if optica_path(page.url):
            _reject_optional_cookies(page, _cookie_button(page))
        labels = {line.strip().casefold() for line in page.locator("body").inner_text(timeout=5000).splitlines()}
        restricted = "not accessible" in labels or "your library or personal account may give you access" in labels
        public = not restricted and "open access" in labels
        access_notice = any(
            line.startswith("access to this article is made available via ") and
            "and is subject to" in line for line in labels
        )
        entitled = not restricted and "accessible" in labels
        # This notice may apply solely to the accepted manuscript. On such
        # pages the publisher's full PDF control can return a subscription gate.
        if not (public or entitled) and (access_notice or "log in to access" in labels):
            restricted = True
        button = None
        if public or entitled:
            identifier = article.id.removeprefix("optica-")
            controls=page.get_by_role("link",name=PDF_LABEL).or_(page.get_by_role("button",name=PDF_LABEL)).and_(
                page.locator(f'[href*="viewmedia.cfm" i][href*="{identifier}" i]'))
            for control in controls.all():
                if not control.is_visible() or not control.is_enabled(timeout=1000):
                    continue
                href = control.get_attribute("href", timeout=1000)
                if href and _matches_pdf_entry(urljoin(page.url, href), identifier):
                    button = control
                    break
        login = restricted and bool(visible_controls(page, LOGIN_LABEL) or visible_controls(page, INSTITUTION_LABEL))
        return Evidence(
            access_meta="yes" if entitled else "",
            open_access_badge=public,
            preview=restricted,
            institution_entry=login,
            pdf_url=None,
            pdf_button=button,
        )

    def open_login(self, page: Page) -> None:
        if not visible_controls(page, INSTITUTION_LABEL):
            controls = visible_controls(page, LOGIN_LABEL)
            if controls:
                try:
                    _click_control(page, controls[0], 5000)
                except TimeoutError:
                    # Cookie notices and modal overlays can intercept the menu.
                    # Leave the page and any popup under manual control.
                    log.info("认证｜Optica 登录菜单未能自动打开，请在当前窗口手动选择机构登录。")
                except Error:
                    # A sign-in popup may still be open after the source closes.
                    # Let wait_for_access inspect it or defer the platform.
                    if not page.is_closed():
                        raise

    def article_doi(self, page: Page) -> str | None:
        tag = page.locator('meta[name="citation_doi"]').first
        if tag.count():
            value = tag.get_attribute("content", timeout=1000) or ""
            if value.casefold().startswith("10.1364/"):
                return value.strip().casefold()
        for link in page.locator('a[href*="doi.org/10.1364/"]').all():
            href = link.get_attribute("href", timeout=1000) or ""
            if "doi.org/" in href:
                return href.partition("doi.org/")[2].split("?")[0].strip().casefold()
        return None


def read_optica_pdf(
    page: Page, link: Locator, article: Article, verification_timeout: float | None,
    *, metrics: dict | None = None, timeouts: tuple[int, ...] | None = None,
) -> bytes:
    identifier = article.id.removeprefix("optica-")
    asset_path = re.compile(rf"/directpdfaccess/[^/]+/{re.escape(identifier)}\.pdf", re.IGNORECASE)
    budgets = timeouts or PDF_TIMEOUTS
    if metrics is not None:
        metrics["pdf_variant"]="publisher_original"
    offset = len(metrics.get("pdf_attempts", [])) if metrics is not None else 0
    for attempt, timeout in enumerate(budgets, 1):
        started = perf_counter()
        record = dict(attempt=offset+attempt, timeout_ms=timeout, transport="cloakbrowser_native")
        cdp=None
        own_cdp=False
        try:
            # Preserve the publisher's popup/opener behavior. Only HTTP cache
            # freshness is reset; authentication remains in the shared context.
            with measure(metrics,"pdf_session_setup_seconds"):
                cdp=getattr(page,"_optica_pdf_cdp",None)
                if cdp is None:
                    cdp=page.context.new_cdp_session(page)
                    cdp.send("Network.enable")
                    own_cdp=True
            with measure(metrics,"pdf_cache_policy_seconds"):
                if not getattr(page,"_optica_http_cache_cleared",False):
                    if getattr(page.context,"_parallel_delivery",False) is True:
                        cdp.send("Network.setCacheDisabled", {"cacheDisabled":True})
                    else:
                        cdp.send("Network.clearBrowserCache")
                    page._optica_http_cache_cleared=True
            with measure(metrics, "pdf_request_seconds"):
                data = read_native_pdf_download(
                    page, link, article.publisher,
                    matches_pdf=lambda url: asset_path.fullmatch(optica_path(url) or "") is not None or _matches_pdf_entry(url,identifier),
                    matches_delivery=lambda url: _matches_pdf_entry(url, identifier) or optica_path(url) == "/view_article.cfm",
                    verification_timeout=verification_timeout, timeout_ms=timeout, network_errors=True, metrics=metrics,
                    use_keyboard=False, activate=lambda: _click_control(page, link, 9000),
                )
            record.update(status="ok", bytes=len(data))
            return data
        except (PDFNetworkError,ExpiredPDFLink) as exc:
            record.update(status="error", code=exc.code, reason=exc.reason, retryable=exc.retryable)
            if isinstance(exc,ExpiredPDFLink):
                page._optica_http_cache_cleared=False
            if not exc.retryable or attempt == len(budgets):
                raise
        except Exception as exc:
            record.update(status="error", code=getattr(exc, "code", "download_failed"), retryable=False)
            raise
        finally:
            if cdp is not None:
                try:
                    if own_cdp:
                        cdp.detach()
                except Exception:
                    pass
            record["elapsed_seconds"] = round(perf_counter()-started,6)
            if metrics is not None:
                metrics["optica_cookie_rejections"] = getattr(page, "_optica_cookie_rejections", 0)
                metrics.setdefault("pdf_attempts", []).append(record)
        log.info("下载重试｜Optica %s，%d 秒后在原会话重新取得 PDF（%d/%d）。",record["code"],attempt,attempt+1,len(budgets))
        with measure(metrics, "pdf_retry_wait_seconds"):
            page.wait_for_timeout(attempt*1000)
        with measure(metrics, "navigation_seconds"):
            visit(page,article.url,verification_timeout=verification_timeout)
        with measure(metrics, "inspection_seconds"):
            evidence=OpticaAdapter().inspect(page,article)
        access=detect_access(evidence)
        if access is Access.NEEDS_AUTH:
            raise AuthenticationRequired(OpticaAdapter.login_instructions)
        if access not in {Access.OPEN,Access.AVAILABLE} or evidence.pdf_button is None:
            from .resolver import TaskError
            raise TaskError("Optica 重查后未提供原论文的正式 PDF 入口。")
        link=evidence.pdf_button
    raise AssertionError("Optica request attempts exhausted")
