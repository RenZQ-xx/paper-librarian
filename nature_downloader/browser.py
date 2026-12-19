import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from math import ceil
import socket
import ssl
from time import monotonic
from collections.abc import Callable
from contextlib import closing, contextmanager
from http.client import HTTPException, HTTPSConnection
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit, urlunsplit
from urllib.request import getproxies
from .tabs import managed_session_tabs
from .parallel_auth import current_lane
from .network import GatewayError, network_error
from .article_routes import input_doi

from playwright.sync_api import Error, Page, Response, TimeoutError, sync_playwright

from .paths import PROFILES, SHARED_PROFILE
from .resolver import (
    ADDITIONAL_PROFILES, DGB, PHYSICS_TODAY, official_landing,
    APS_REDIRECT_PATH, IEEE_HOSTS,
    Article,
    TaskError,
    browser_publisher,
    elsevier_linkinghub_pii,
    identify_article,
    optica_abstract_url,
    optica_article_id,
    optica_query,
    oxford_path,
    sciencedirect_pii,
    wiley_doi,
    wiley_path,
)

log = logging.getLogger(__name__)

PROFILE_DIR = PROFILES / "nature_profile"
SHARED_PROFILE_DIR = SHARED_PROFILE
SCIENCE_PROFILE_DIR = PROFILES / "science_profile"
APS_PROFILE_DIR = PROFILES / "aps_profile"
SCIENCEDIRECT_PROFILE_DIR = PROFILES / "sciencedirect_profile"
IOP_PROFILE_DIR = PROFILES / "iopscience_profile"
AIP_PROFILE_DIR = PROFILES / "aip_profile"
PNAS_PROFILE_DIR = PROFILES / "pnas_profile"
OPTICA_PROFILE_DIR = PROFILES / "optica_profile"
OPTICA_VERIFICATION_HOST = "validate.perfdrive.com"
OPTICA_VERIFICATION_PROBE_TIMEOUT = 3
WILEY_PROFILE_DIR = PROFILES / "wiley_profile"
ARXIV_PROFILE_DIR = PROFILES / "arxiv_profile"
OXFORD_PROFILE_DIR = PROFILES / "oxford_profile"
IEEE_PROFILE_DIR = PROFILES / "ieee_profile"
ACM_PROFILE_DIR = PROFILES / "acm_profile"
QUANTUM_PROFILE_DIR = PROFILES / "quantum_profile"
QIC_PROFILE_DIR = PROFILES / "qic_profile"
OPTICS_JOURNAL_PROFILE_DIR = PROFILES / "opticsjournal_profile"
NAVIGATION_MS = 40000
QUANTUM_NAVIGATION_MS = 45_000
CLOAK_PUBLISHERS = {
    *ADDITIONAL_PROFILES,
    "Science", "ScienceDirect", "IOPscience", "AIP Publishing", "PNAS", "Optica Publishing Group", "Wiley Online Library",
    "Oxford Academic", "IEEE Xplore", "Quantum", "APS", "Nature", "Springer Nature Link",
    "Quantum Information & Computation", "中国光学期刊网", "ACM Digital Library", "arXiv",
}


class AccessStopped(TaskError):
    """A publisher denial that ends the current browser session."""

    code = "access_denied"


class BrowserVerificationRequired(AccessStopped):
    code = "browser_verification_required"


class VerificationNetworkError(TaskError):
    code = "verification_network_error"

    def __init__(self):
        super().__init__("Optica 验证服务连接失败，请稍后重试。")


class RateLimited(AccessStopped):
    code = "rate_limited"


class BrowserUnavailable(TaskError):
    code = "browser_unavailable"


class BrowserSessionBusy(BrowserUnavailable):
    """The licensed session pool is temporarily full."""


class ArticlePageUnavailable(TaskError):
    code = "page_not_ready"


@contextmanager
def browser_session(*, publisher: str | None = None, shared: bool = False, optica_needed: bool = False):
    if shared:
        from .ustc import EXTENDED_SHARED, SHARED_BROWSER
        if publisher not in SHARED_BROWSER and publisher not in EXTENDED_SHARED:
            raise TaskError("该平台需要独立浏览器配置。")
    if publisher in CLOAK_PUBLISHERS:
        session = _cloak_browser_session(publisher, shared=True, optica_needed=optica_needed) if shared else _cloak_browser_session(publisher)
        with session as context,managed_session_tabs(context):
            context._paper_cloak_browser=True
            context._paper_ustc_shared=shared
            yield context
        return
    log.info("浏览器｜使用本地配置 %s", PROFILE_DIR)
    with sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=PROFILE_DIR,
                headless=False,
                accept_downloads=True,
                # Use Chromium's session restoration for session-only cookies.
                args=["--restore-last-session"],
            )
        except Error:
            raise BrowserUnavailable(
                "无法启动专用 Chromium。请检查是否有另一实例使用同一配置，"
                "以及是否已运行 python -m playwright install chromium。"
            ) from None
        try:
            with managed_session_tabs(context):
                yield context
        finally:
            context.close()


def _optica_verification_status(*, http_proxy: tuple[str, int] | None = None) -> int:
    host, port = http_proxy or (OPTICA_VERIFICATION_HOST, 443)
    with closing(HTTPSConnection(host, port, timeout=OPTICA_VERIFICATION_PROBE_TIMEOUT)) as connection:
        if http_proxy:
            connection.set_tunnel(OPTICA_VERIFICATION_HOST, 443)
        connection.request("HEAD", "/")
        with closing(connection.getresponse()) as response:
            return response.status


def _quantum_tls(http_proxy=None):
    """Verify HTTPS connectivity only, without sending an article request."""
    host = "quantum-journal.org"
    with closing(HTTPSConnection(*(http_proxy or (host,443)), timeout=4)) as conn:
        if http_proxy:
            conn.set_tunnel(host,443)
        conn.connect()


def _quantum_browser_proxy(proxy):
    # The Quantum profile only handles public papers. Keep non-local and
    # authenticated proxy settings, certificate errors, and CONNECT denials.
    try:
        address = urlsplit(proxy)
        if (address.scheme != "http" or address.hostname not in {"localhost","127.0.0.1","::1"}
                or address.username is not None):
            return proxy
        _quantum_tls((address.hostname,address.port or 80))
    except (socket.timeout,ConnectionError):
        try:
            _quantum_tls()
        except (OSError,HTTPException):
            log.warning("Quantum｜本机代理和直接连接均未建立 HTTPS 连接，保留原配置。")
            return proxy
        log.info("Quantum｜本机代理连接超时，已验证官网 HTTPS 直连，仅对官网使用直连。")
        return {"server":proxy,"bypass":"quantum-journal.org"}
    except (ValueError,OSError,HTTPException):
        pass
    return proxy


def _verification_health(status):
    if status in (403, 420, 429):
        return "limited" if status == 429 else "denied"
    if status in (502, 503, 504):
        return "network"
    return "ok" if 200 <= status < 400 else "unknown"


def optica_route(proxy, *, check_direct=False, allow_fallback=True):
    """Probe the service root only. Never change route after an HTTP refusal."""
    if not proxy and not check_direct:
        return proxy, "unknown"
    try:
        tunnel = None
        if proxy:
            address = urlsplit(proxy)
            if address.scheme != "http" or not address.hostname or address.username is not None:
                return proxy, "unknown"
            tunnel = (address.hostname, address.port or 80)
        return proxy, _verification_health(_optica_verification_status(http_proxy=tunnel))
    except (ConnectionError, socket.timeout, socket.gaierror, ssl.SSLEOFError, ssl.SSLZeroReturnError):
        if not proxy or not allow_fallback:
            return proxy, "network"
    except (OSError, HTTPException, ValueError):
        # Never switch routes on certificate errors or a refused CONNECT.
        return proxy, "network"
    try:
        state = _verification_health(_optica_verification_status())
    except (OSError, HTTPException):
        return proxy, "network"
    if state == "ok":
        log.info("浏览器｜Optica 验证服务代理连接异常，仅验证域使用直连。")
        return {"server": proxy, "bypass": OPTICA_VERIFICATION_HOST}, state
    return proxy, state if state in ("limited", "denied") else "network"


def check_optica_health(context, *, refresh=False):
    """Health checks never carry session data or submit verification forms."""
    health = vars(context).get("_optica_health")
    if not health:
        return "unknown"
    if refresh and health["state"] not in ("limited", "denied"):
        _, health["state"] = optica_route(health["proxy"], check_direct=True, allow_fallback=False)
    state = health["state"]
    if state == "network":
        raise VerificationNetworkError()
    if state == "limited":
        raise RateLimited("Optica 验证服务返回限流提示。")
    if state == "denied":
        raise AccessStopped("Optica 验证服务拒绝访问。")
    return state


@contextmanager
def _cloak_browser_session(publisher: str, *, shared: bool = False, optica_needed: bool = False):
    try:
        from cloakbrowser import launch_persistent_context
        from cloakbrowser.license import CloakBrowserLicenseError, resolve_license_key
    except ImportError:
        raise BrowserUnavailable(f"请先安装 requirements.txt 中的 {publisher} 浏览器依赖。") from None

    if not resolve_license_key():
        raise BrowserUnavailable(f"{publisher} 需要 CloakBrowser 许可证。请运行 python -m cloakbrowser login。")

    profile = {
        **{name: PROFILES / directory for name, directory in ADDITIONAL_PROFILES.items()},
        "Nature": PROFILE_DIR,
        "Springer Nature Link": PROFILE_DIR,
        "Science": SCIENCE_PROFILE_DIR,
        "APS": APS_PROFILE_DIR,
        "ScienceDirect": SCIENCEDIRECT_PROFILE_DIR,
        "IOPscience": IOP_PROFILE_DIR,
        "AIP Publishing": AIP_PROFILE_DIR,
        "PNAS": PNAS_PROFILE_DIR,
        "Optica Publishing Group": OPTICA_PROFILE_DIR,
        "Wiley Online Library": WILEY_PROFILE_DIR,
        "arXiv": ARXIV_PROFILE_DIR,
        "Oxford Academic": OXFORD_PROFILE_DIR,
        "IEEE Xplore": IEEE_PROFILE_DIR,
        "ACM Digital Library": ACM_PROFILE_DIR,
        "Quantum": QUANTUM_PROFILE_DIR,
        "Quantum Information & Computation": QIC_PROFILE_DIR,
        "中国光学期刊网": OPTICS_JOURNAL_PROFILE_DIR,
    }[publisher]
    if shared:
        profile = SHARED_PROFILE_DIR
    profile.parent.mkdir(parents=True, exist_ok=True)
    standard_fingerprint = shared or publisher != "Science"
    args = ["--restore-last-session"]
    if standard_fingerprint:
        args.append("--fingerprint=off")
    proxy = getproxies().get("https")
    if proxy:
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        args.append("--license-route=proxy")
        if publisher == "Quantum" and not shared:
            proxy = _quantum_browser_proxy(proxy)

    health = None
    if publisher == "Optica Publishing Group" or (shared and optica_needed):
        proxy, state = optica_route(proxy, check_direct=shared)
        health = {"state": state, "proxy": proxy if isinstance(proxy, str) else None,
                  "route": "verification_only" if isinstance(proxy, dict) else "configured"}
        log.info("Optica｜验证服务健康检查 %s（%s）", state, health["route"])
    log.info("浏览器｜%s 使用 CloakBrowser Chromium，配置 %s", publisher, profile)
    try:
        try:
            context = launch_persistent_context(
                profile,
                headless=False,
                accept_downloads=True,
                stealth_args=not standard_fingerprint,
                proxy=proxy,
                args=args,
                **({"no_viewport": True} if publisher == "ScienceDirect" else {}),
            )
        except CloakBrowserLicenseError:
            raise
        except Exception as exc:
            log.warning("浏览器｜%s 启动失败（%s）。", publisher, type(exc).__name__)
            raise BrowserUnavailable(
                f"无法启动 {publisher} 浏览器。请检查是否有另一实例使用同一配置，"
                "以及是否已运行 python -m cloakbrowser install。"
            ) from None
        try:
            if health:
                context._optica_health = health
            yield context
        finally:
            context.close()
    except CloakBrowserLicenseError as exc:
        if "session limit reached" in str(exc).lower():
            raise BrowserSessionBusy("CloakBrowser 会话已满。请关闭其他实例并等待席位释放。") from None
        raise BrowserUnavailable("无法验证 CloakBrowser 许可证。请检查网络和许可证状态。") from None


def _retry_seconds(value):
    if not value or len(value) > 64:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        seconds = int(value)
    else:
        try:
            until = parsedate_to_datetime(value)
            seconds = max(0, ceil((until - datetime.now(timezone.utc)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return None
    return seconds if seconds <= 2**31 - 1 else None


def check_status(status: int, stage: str, *, cf_mitigated: str | None = None,
                 response_host: str | None = None, retry_after: str | None = None) -> None:
    if cf_mitigated == "challenge":
        raise BrowserVerificationRequired(f"{stage}收到 Cloudflare 浏览器验证页（HTTP {status}），已停止。")
    ieee = response_host in IEEE_HOSTS
    if status in {401, 403, 429, 451} or (ieee and status == 420):
        if status == 429:
            error = RateLimited(f"{stage}收到 HTTP 429，服务器限制访问频率，已停止。")
        elif status == 420:
            error = AccessStopped(f"{stage}收到 IEEE Xplore HTTP 420，已停止该平台请求。")
        else:
            error = AccessStopped(f"{stage}收到 HTTP {status}，服务器明确拒绝访问，已停止。")
        if ieee:
            error.ieee_stage = "reader" if "PDF" in stage else "article"
            error.http_status = status
        if ieee or status == 429:
            error.response_host = response_host
            seconds = _retry_seconds(retry_after)
            if seconds is not None:
                error.retry_after_seconds = seconds
        raise error
    if stage == "打开论文网页" and status in {502, 504} and retry_after is None:
        raise GatewayError(status)
    if status >= 400:
        raise TaskError(f"{stage}失败，服务器返回 HTTP {status}。")


class _OpticaDoiTarget:
    """A DOI can redirect to the challenge before the article URI is known."""
    publisher = "Optica Publishing Group"

    def __init__(self, doi):
        self.doi = doi

    def matches(self, url):
        return optica_article_id(url) is not None


def wait_for_browser_verification(
    page: Page, article: Article | _OpticaDoiTarget, timeout: float, *,
    matches_url: Callable[[str], bool] | None = None, document: str = "原论文页", probe=None,
) -> None:
    publisher = article.publisher
    matches_url = matches_url or article.matches
    response_received: Response | None = None
    document_loaded: Response | None = None

    def record_document(response: Response) -> None:
        nonlocal response_received
        if not response.request.is_navigation_request() or response.frame != page.main_frame:
            return
        response_received = None
        if matches_url(response.url) and not 300 <= response.status < 400:
            if publisher == DGB and response.status in {202, 405}:
                return
            challenge = response.headers.get("cf-mitigated") == "challenge"
            if not challenge or response.status in {401, 429, 451}:
                response_received = response

    def article_document_loaded(_page: Page) -> None:
        nonlocal document_loaded
        document_loaded = response_received

    page.on("response", record_document)
    lane = current_lane.get()
    control = lane.control if lane else getattr(page.context, "_paper_preflight_control", None)
    try:
        page.on("domcontentloaded", article_document_loaded)
        if lane is None:
            page.bring_to_front()
        auth_event(page.context, "verification", page)
        log.info("浏览器验证｜任务已暂停。请在当前 %s 页面手动完成站点提供的验证。", publisher)
        deadline = monotonic() + timeout
        while document_loaded is None:
            if control:
                control()
            if probe and probe.poll():
                return  # transfer this page without declaring a successful challenge
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("verification timeout")
            page.wait_for_timeout(min(250, remaining * 1000))
        assert document_loaded is not None
        check_status(
            document_loaded.status, f"{publisher} 浏览器验证",
            cf_mitigated=document_loaded.headers.get("cf-mitigated"),
            response_host=urlsplit(document_loaded.url).hostname,
        )
        if not 200 <= document_loaded.status < 300 or not matches_url(page.url):
            raise AccessStopped(f"{publisher} 尚未交付{document}，已停止。")
        if publisher == "Optica Publishing Group":
            check_optica_download_limit(page, document_loaded)
            if isinstance(article, _OpticaDoiTarget):
                from .optica import OpticaAdapter
                if OpticaAdapter().article_doi(page) != article.doi:
                    raise TaskError("Optica 验证返回的论文 DOI 不符或缺失，未放行。")
        auth_event(page.context, "verified")
        log.info("浏览器验证｜已收到%s，继续处理。", document)
    except TimeoutError:
        raise BrowserVerificationRequired(f"等待 {publisher} 浏览器验证超时，站点仍未交付{document}。") from None
    except Error:
        raise AccessStopped(f"{publisher} 浏览器验证页面已关闭或加载中断，已停止。") from None
    finally:
        page.remove_listener("domcontentloaded", article_document_loaded)
        page.remove_listener("response", record_document)


def auth_event(context, event: str, page=None) -> None:
    lane = current_lane.get()
    if lane:
        lane.update(event, page)
        return
    notify = getattr(context, "_paper_auth_event", None)
    if notify is not None:
        notify(event)


def _goto_sciencedirect(page: Page, url: str) -> Response | None:
    last_document: Response | None = None

    def record_document(response: Response) -> None:
        nonlocal last_document
        if response.request.is_navigation_request() and response.frame == page.main_frame:
            last_document = response

    page.on("response", record_document)
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
        if response is None or response.status >= 400:
            return response
        pii = elsevier_linkinghub_pii(response.url)
        if pii is None:
            return response
        try:
            page.wait_for_url(lambda target: sciencedirect_pii(target) == pii, wait_until="domcontentloaded", timeout=15000)
        except TimeoutError:
            if last_document is not None and last_document.status >= 400:
                return last_document
            raise TaskError("Elsevier DOI 入口尚未交付对应的 ScienceDirect 论文页。") from None
        if last_document is not None and sciencedirect_pii(last_document.url) == pii:
            return last_document
        raise TaskError("未收到对应的 ScienceDirect 论文页响应。")
    finally:
        page.remove_listener("response", record_document)


def _is_optica_verification(url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == OPTICA_VERIFICATION_HOST


def check_optica_download_limit(page: Page, response: Response) -> None:
    """Optica can deliver its explicit IP timeout notice with HTTP 200."""
    if (response.status != 200 or urlsplit(response.url).hostname != "opg.optica.org"
        or response.headers.get("cf-mitigated") == "challenge"):
        return
    try:
        text = page.locator("body").inner_text(timeout=3000)
    except Error:
        return
    if not isinstance(text,str):
        return
    normalized=" ".join(text.casefold().split())
    if "this ip address is subject to a downloading timeout" in normalized:
        error=RateLimited("Optica 返回 HTTP 200，但页面明确提示当前 IP 因高用量受到下载超时限制，已停止本批次。")
        error.response_host="opg.optica.org"
        error.http_status=200
        error.reason="ip_download_timeout"
        raise error


def _goto_optica(page: Page, url: str, verification_timeout: float | None = None) -> Response | None:
    # Retry only an interrupted paper navigation, never a login or challenge submission.
    try:
        return _optica_navigation(page, url)
    except VerificationNetworkError:
        if not verification_timeout:
            raise
        log.info("Optica 验证服务连接失败，稍后从论文入口重试一次。")
        page.wait_for_timeout(1000)
        return _optica_navigation(page, url)


def _optica_navigation(page: Page, url: str) -> Response | None:
    last_document: Response | None = None
    service_failed = False

    def failed(request):
        nonlocal service_failed
        if request.is_navigation_request() and _is_optica_verification(request.url):
            try:
                service_failed = request.frame == page.main_frame
            except Error:
                pass

    def record(response: Response) -> None:
        nonlocal last_document
        try:
            if response.request.is_navigation_request() and response.frame == page.main_frame:
                last_document = response
        except Error:
            pass
    page.on("requestfailed", failed)
    page.on("response",record)
    try:
        response=page.goto(url,wait_until="domcontentloaded",timeout=NAVIGATION_MS)
        for _ in range(2):
            if (response is not None and response.status in {502, 503, 504}
                    and _is_optica_verification(response.url)
                    and response.headers.get("cf-mitigated") != "challenge"):
                raise VerificationNetworkError()
            if response is None or response.status >= 400:
                return response
            check_optica_download_limit(page,response)
            parts=urlsplit(response.url)
            if parts.netloc != "opg.optica.org" or not parts.path.endswith("/viewmedia.cfm"):
                return response
            query=optica_query(response.url)
            identifiers=query.get("uri",[])
            abstract = optica_abstract_url(response.url)
            if abstract is None:
                return response
            identifier=identifiers[0]
            if query.get("html")==["true"]:
                # This is an HTML loader, not a PDF endpoint. Let its publisher
                # redirect finish instead of restarting the abstract/loader cycle.
                try:
                    page.wait_for_url(lambda target:optica_article_id(target)==identifier or _is_optica_verification(target),
                                      wait_until="domcontentloaded",timeout=15000)
                except TimeoutError:
                    if last_document is not None and last_document.status >= 400:
                        return last_document
                    raise ArticlePageUnavailable("Optica 的 HTML 中转页尚未交付原论文，已停止本批次。") from None
                return last_document or response
            response=page.goto(abstract,wait_until="domcontentloaded",timeout=NAVIGATION_MS)
        return response
    except Error:
        if service_failed or (last_document is not None and 300 <= last_document.status < 400
                and urlsplit(last_document.url).hostname == "opg.optica.org"
                and _is_optica_verification(urljoin(last_document.url, last_document.headers.get("location", "")))):
            raise VerificationNetworkError() from None
        raise
    finally:
        page.remove_listener("response",record)
        page.remove_listener("requestfailed", failed)


def is_oxford_access_protection(url: str) -> bool:
    path = (oxford_path(url) or "").casefold()
    return path == "/crawlprevention" or path.startswith("/crawlprevention/")


def _optica_verification_article(url: str, response: Response) -> Article | _OpticaDoiTarget | None:
    if optica_article_id(url) is not None:
        return identify_article(url)
    request = response.request.redirected_from
    while request is not None and isinstance(request.url, str):
        if optica_article_id(request.url) is not None:
            return identify_article(request.url)
        request = request.redirected_from
    doi = input_doi(url)
    if doi and doi.startswith("10.1364/"):
        return _OpticaDoiTarget(doi)
    return None


def _goto_ieee(page: Page, url: str) -> Response | None:
    # Chromium may throw ERR_HTTP_RESPONSE_CODE_FAILURE after the document
    # response was received. Preserve the server status instead of retrying.
    stopped = None

    def observe(response):
        nonlocal stopped
        if (response.status in {420, 429} and urlsplit(response.url).hostname in IEEE_HOSTS
                and response.request.is_navigation_request() and response.frame == page.main_frame):
            stopped = response
            pacer = getattr(page, "_paper_ieee_pacer", None)
            if pacer is not None:
                pacer.denied(page._paper_ieee_index, response)

    page.on("response", observe)
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
    except Error:
        if stopped is None:
            raise
        response = stopped
    finally:
        page.remove_listener("response", observe)
    return stopped or response


def visit(page: Page, url: str, *, verification_timeout: float | None = None, probe=None) -> None:
    url = official_landing(url)
    publisher = browser_publisher(url)
    try:
        if publisher == "ScienceDirect":
            response = _goto_sciencedirect(page, url)
        elif publisher == "IEEE Xplore":
            response = _goto_ieee(page, url)
        elif publisher == "Optica Publishing Group":
            response = _goto_optica(page, url, verification_timeout)
        else:
            timeout_ms = QUANTUM_NAVIGATION_MS if publisher == "Quantum" else NAVIGATION_MS
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if (publisher == "Optica Publishing Group" and response is not None
            and 200 <= response.status < 300 and response.headers.get("cf-mitigated") != "challenge"
            and urlsplit(response.url).netloc == "opg.optica.org"
            and optica_query(response.url).get("doi") and optica_article_id(response.url) is None):
            # New registrations can land at abstract.cfm?doi=... instead of a URI.
            # Resolve only links the publisher actually placed in this document.
            candidates = []
            for node in page.locator('link[rel="canonical"], a[href*="viewmedia.cfm"], a[href*="abstract.cfm"]').all():
                href = node.get_attribute("href", timeout=1000)
                if href:
                    candidates.append(urljoin(response.url, href))
            for candidate in candidates:
                abstract = optica_abstract_url(candidate)
                if abstract is not None:
                    response = _goto_optica(page, abstract, verification_timeout)
                    break
        if (
            publisher == "Wiley Online Library"
            and response is not None
            and 200 <= response.status < 300
            and response.headers.get("cf-mitigated") != "challenge"
            and (wiley_path(response.url) or "").startswith(("/doi/epdf/", "/doi/reader/"))
        ):
            doi = wiley_doi(response.url)
            if doi is not None:
                parts = urlsplit(response.url)
                # The article page contains the publisher's access and download controls.
                abstract = urlunsplit((parts.scheme, parts.netloc, f"/doi/abs/{quote(doi, safe='/')}", "", ""))
                response = page.goto(abstract, wait_until="domcontentloaded", timeout=NAVIGATION_MS)
    except Error as exc:
        failure=network_error(exc)
        if failure.retryable:
            failure.args=('打开论文页面时连接暂时中断或超时。',)
            raise failure from None
        raise TaskError("打开论文网页失败。请检查浏览器、网络及论文地址。") from None
    if response is not None:
        if (
            publisher == "Oxford Academic"
            and 200 <= response.status < 300
            and is_oxford_access_protection(response.url)
        ):
            raise AccessStopped("Oxford Academic 将论文请求重定向到站点访问防护页，已停止。")
        if publisher == DGB and response.status in {202, 405} and (
            response.status == 202 or response.headers.get("x-amzn-waf-action") == "captcha"
            or any(word in page.title().casefold() for word in ("人类", "human", "captcha"))
        ):
            # A challenge can reload the same URL. A matching URL alone is not success.
            if response.status == 202 and page.locator('meta[name="citation_doi"]').count():
                return
            if verification_timeout is None:
                if response.status == 202:
                    try:
                        page.locator('meta[name="citation_doi"]').first.wait_for(state="attached", timeout=8000)
                        return
                    except TimeoutError:
                        pass
                raise BrowserVerificationRequired("De Gruyter Brill 要求手动完成网站验证。")
            wait_for_browser_verification(page, identify_article(url), verification_timeout)
            return
        if publisher == "Optica Publishing Group" and (
            (response.status == 200 and _is_optica_verification(response.url))
            or (response.status in {200, 403, 503} and response.headers.get("cf-mitigated") == "challenge")
        ):
            article = _optica_verification_article(url, response)
            if verification_timeout is None or article is None:
                raise BrowserVerificationRequired("Optica 要求手动完成网站验证，请在前台打开出版社论文页验证。")
            if probe is None:
                wait_for_browser_verification(page, article, verification_timeout)
            else:
                wait_for_browser_verification(page, article, verification_timeout, probe=probe)
            return
        mitigation = response.headers.get("cf-mitigated")
        if verification_timeout is not None and mitigation == "challenge" and response.status in {200, 403, 503}:
            try:
                article = identify_article(response.url)
            except TaskError:
                article = None
                target = urlsplit(response.url)
                if target.netloc == "link.aps.org" and APS_REDIRECT_PATH.fullmatch(target.path):
                    doi_suffix = target.path.partition("/10.1103/")[2].lower()
                    article = Article(f"aps-{doi_suffix}", response.url, "APS")
            if article is not None and article.publisher in CLOAK_PUBLISHERS:
                wait_for_browser_verification(page, article, verification_timeout, probe=probe)
                return
        check_status(response.status, "打开论文网页", cf_mitigated=mitigation,
                     response_host=urlsplit(response.url).hostname, retry_after=response.headers.get("retry-after"))
        # Physics Today can initially serve an empty 202 before loading the feature.
        if publisher == PHYSICS_TODAY and (response.status == 202 or page.title().strip() in {"", "Loading"}):
            if verification_timeout is not None:
                page.bring_to_front()
                log.info("浏览器验证｜如 Physics Today 要求验证，请在当前页面完成。")
            timeout = 15 if verification_timeout is None else verification_timeout
            try:
                page.locator('meta[name="citation_doi"]').first.wait_for(state="attached", timeout=timeout * 1000)
            except TimeoutError:
                raise BrowserVerificationRequired("Physics Today 仍在加载或等待站点验证。") from None
        if publisher == "中国光学期刊网" and page.locator('meta[name="aliyun_waf_aa"]').count():
            timeout = verification_timeout if verification_timeout is not None else 12
            if verification_timeout is not None:
                page.bring_to_front()
                log.info("浏览器验证｜如页面要求验证，请在当前中国光学期刊网页面操作。")
            try:
                page.locator('meta[name="citation_doi"]').wait_for(
                    state="attached", timeout=timeout * 1000,
                )
            except TimeoutError:
                raise BrowserVerificationRequired("中国光学期刊网尚未通过站点验证。") from None
