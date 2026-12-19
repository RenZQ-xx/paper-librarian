import logging
import time
from urllib.parse import parse_qs, urlsplit
from collections.abc import Callable

from playwright.sync_api import BrowserContext, Error, Page, Response

from .browser import VerificationNetworkError, _is_optica_verification, AccessStopped, BrowserVerificationRequired, auth_event, check_status, is_oxford_access_protection, visit
from .resolver import APS_PATH, ROYAL, Article, TF, TaskError, aps_path, wiley_path
from .parallel_auth import current_lane, scheduled_login

log = logging.getLogger(__name__)


def _school_screen(tab):
    """Classify the current document without reading any sign-in field."""
    parts = urlsplit(tab.url)
    if parts.scheme != "https" or parts.netloc not in {
            "id.ustc.edu.cn", "passport.ustc.edu.cn", "idp.ustc.edu.cn"}:
        return None
    try:
        return tab.evaluate(r"""() => {
            if (location.origin === 'https://idp.ustc.edu.cn' && location.pathname.startsWith('/idp/')) {
                const text = (document.body?.innerText || '').replace(/\s+/g,' ').toLowerCase();
                if (text.includes('there is a problem finding your session') &&
                    text.includes('try accessing your desired application again')) return 'stale';
            }
            if (['https://id.ustc.edu.cn', 'https://passport.ustc.edu.cn', 'https://idp.ustc.edu.cn']
                .includes(location.origin) && [...document.querySelectorAll('input[type=password]')]
                .some(e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible'))
                return 'password';
            return null;
        }""")
    except Error:
        return None


def _tandf_return(tab: Page, article: Article | None, left_publisher: bool) -> bool:
    """Identify a landing page, never use the landing itself as proof of access."""
    parts = urlsplit(tab.url)
    if parts.scheme != "https" or parts.netloc not in {"www.tandfonline.com", "tandfonline.com"}:
        return False
    path = parts.path.casefold().rstrip("/")
    if path.startswith(("/action/ssostart", "/action/showlogin", "/login", "/saml", "/cdn-cgi/")):
        return False
    if tab.locator('input[type=password]:visible, iframe[src*="challenges.cloudflare.com"]:visible').count():
        return False
    if path in {"", "/home"}:
        return True
    if "instName" in parse_qs(parts.query) and (article is None or not article.matches(tab.url)):
        return True
    if left_publisher and path.startswith(("/journals/", "/toc/", "/journal/")):
        return True
    return bool(tab.locator('a[href*="/action/doLogout"]:visible, a[href*="/action/showLogout"]:visible').count())


class AuthenticationRequired(TaskError):
    code = "authentication_required"

    def __init__(self, message: str, *, login_url: str | None = None):
        super().__init__(message)
        self.login_url = login_url


class SubscriptionPreview(TaskError):
    code = "subscription_preview_after_login"


@scheduled_login
def wait_for_access(
    page: Page,
    article: Article | None,
    is_accessible: Callable[[Page], bool] | None,
    refresh_article: Callable[[Page], None] | None,
    manual_resume: Callable[[], bool],
    timeout: float,
    login_instructions: str,
    *,
    renew_platform: str | None = None,
    probe=None,
    login_url: str | None = None,
    open_login: Callable[[Page], None] | None = None,
) -> Page:
    context: BrowserContext = page.context
    denied: Response | None = None
    verification_page: Page | None = None
    notified_page: Page | None = None
    popup_closed = False
    popups: list[Page] = []
    if article is None:
        from .ustc import RETURN_HOSTS
        if not probe and renew_platform not in RETURN_HOSTS:
            raise TaskError("没有可用的机构重新认证入口。")
        publisher = renew_platform
        publisher_host = probe.host if probe else RETURN_HOSTS[publisher]
    else:
        publisher = article.publisher
        publisher_host = urlsplit(article.url).hostname
    left_publisher=False
    returned_home=False
    refreshed_return=False
    springer_return = None
    checked_preview = False
    school_login = probe is not None or login_url is not None and (
        getattr(context, "_paper_ustc_shared", False) is True
        or getattr(context, "_paper_ustc_direct", False) is True
    )
    tandf_since = None
    picker = None
    consent = terms = None
    if getattr(context, "_paper_ustc_shared", False) is True:
        from .ustc_consent import Consent, Terms
        consent = Consent(publisher)
        terms = Terms(publisher)
    if probe is None and publisher == "APS" and getattr(context, "_paper_ustc_shared", False) is True:
        from .aps import APSInstitution
        picker = APSInstitution()

    # Direct entries can return via a separate publisher service provider.
    from .ustc import LOGIN_URLS, DEDICATED_LOGIN_URLS
    entry = LOGIN_URLS.get(publisher) or DEDICATED_LOGIN_URLS.get(publisher)
    handoff_hosts = {publisher_host}
    if entry:
        handoff_hosts.add(urlsplit(entry).netloc)
    school_pages = set()
    handoff = False
    consent_sent = False
    shared = getattr(context, "_paper_ustc_shared", False) is True
    royal = None
    if shared and publisher == ROYAL and article is not None:
        from .royal import RoyalInstitution
        royal = RoyalInstitution()
        school_login = True
    aps_start = page.url if picker and aps_path(page.url) else None

    def can_release():
        return current and current.pool.phase not in {"first", "confirm"} and consent_sent

    def record_handoff(request):
        # The browser has left the school for this publisher. Its network
        # latency no longer needs a login slot. This grants no access.
        if (not can_release() or current.holding is None or denied is not None
                or not request.is_navigation_request()):
            return
        try:
            frame = request.frame
            parts = urlsplit(request.url)
            if (frame.page in school_pages and frame == frame.page.main_frame
                    and parts.scheme == "https" and parts.netloc in handoff_hosts):
                current.mark("publisher_request")
                current.release("publisher_request")
        except Error:
            pass  # A navigation without a frame still has the response fallback.

    def record_response(response: Response) -> None:
        nonlocal denied, verification_page,left_publisher,returned_home, springer_return, handoff
        if denied is not None or not response.request.is_navigation_request():
            return
        status = response.status
        try:
            frame=response.frame
            if current is not None and frame.page is not page and frame.page not in popups:
                return
            parts=urlsplit(response.url)
            if (current and frame == frame.page.main_frame and parts.scheme == "https"
                    and 200 <= status < 400):
                if parts.netloc == "idp.ustc.edu.cn":
                    school_pages.add(frame.page)
                    current.mark("idp_seen")
                    current.record_idp_timing(response.request.timing)
                elif frame.page in school_pages and parts.netloc in handoff_hosts:
                    current.mark("publisher_handoff")
                    if response.headers.get("cf-mitigated") != "challenge":
                        handoff = True
                    if can_release():
                        current.release("publisher_handoff")
            if publisher == "Optica Publishing Group" and frame == frame.page.main_frame:
                if _is_optica_verification(response.url) and status == 200:
                    left_publisher = True
                    verification_page = frame.page
                    return
                if (verification_page is frame.page and parts.netloc == "opg.optica.org"
                        and 200 <= status < 300 and response.headers.get("cf-mitigated") != "challenge"):
                    verification_page = None
            # A second interactive check may occur on the institution entry itself.
            # Keep the original tab until the user completes it or chooses to skip.
            if (school_login or article is None) and frame == page.main_frame:
                if response.headers.get("cf-mitigated") == "challenge" and status in {200,403,503}:
                    verification_page = page
                    return
                if verification_page is page and 200 <= status < 300:
                    verification_page = None
                if status in {401,403,429,451}:
                    denied = response
                    return
            if frame==frame.page.main_frame and 200<=status<300:
                publisher_page = parts.hostname == publisher_host or (
                    publisher == "Wiley Online Library" and wiley_path(response.url) is not None
                )
                if not publisher_page:
                    left_publisher=True
                elif (article is None and publisher == "APS" and left_publisher
                      and APS_PATH.fullmatch(aps_path(response.url) or "")):
                    returned_home = True
                elif (article is not None and publisher == "Springer Nature Link" and left_publisher
                      and article.matches(response.url) and response.headers.get("cf-mitigated") != "challenge"):
                    springer_return = frame.page
                elif (publisher == "Optica Publishing Group" and (left_publisher or school_login)
                      and parts.scheme == "https" and parts.netloc == "opg.optica.org"
                      and parts.path.rstrip("/").casefold() in {"", "/index.cfm", "/default.cfm"}
                      and response.headers.get("cf-mitigated") != "challenge"):
                    returned_home=True
                elif publisher != TF and (left_publisher or school_login) and parts.path.rstrip('/').casefold() in {'','/xplore/home.jsp','/nature'} and response.headers.get('cf-mitigated')!='challenge':
                    returned_home=True
        except Error:
            if current is not None:
                return
        if publisher == "Oxford Academic" and 200 <= status < 300 and is_oxford_access_protection(response.url):
            denied = response
            return
        if article is None or not article.matches(response.url):
            return
        if status in {200, 403, 503}:
            try:
                frame = response.frame
                if frame == frame.page.main_frame:
                    if response.headers.get("cf-mitigated") == "challenge":
                        verification_page = frame.page
                        return
                    if status == 200 and frame.page is verification_page:
                        verification_page = None
            except Error:
                # A redirect may replace the frame before it can be inspected.
                pass
        if status in {401, 403, 429, 451} or (status == 420 and publisher == "IEEE Xplore"):
            denied = response

    verification_failed = False

    def record_failed_verification(request):
        nonlocal verification_failed
        if not request.is_navigation_request() or not _is_optica_verification(request.url):
            return
        try:
            frame = request.frame
            if (frame.page is page or frame.page in popups) and frame == frame.page.main_frame:
                verification_failed = True
        except Error:
            pass

    def check_denial() -> None:
        if verification_failed:
            raise VerificationNetworkError()
        if denied is None:
            return
        if 200 <= denied.status < 300:
            raise AccessStopped("Oxford Academic 在认证返回时显示站点访问防护页，已停止。")
        try:
            check_status(denied.status, "认证返回论文页", response_host=urlsplit(denied.url).hostname)
        except AccessStopped as exc:
            exc.http_status = denied.status
            log.warning("认证｜%s 返回 HTTP %d，停止本次认证。", publisher, denied.status)
            raise

    def record_popup_closed() -> None:
        nonlocal popup_closed
        popup_closed = True

    def record_popup(popup: Page) -> None:
        popups.append(popup)
        popup.on("close", record_popup_closed)

    current = current_lane.get()
    if probe:
        probe.check()
        if probe.returned(page):
            auth_event(context, "returned")
            return page
        if page.is_closed():
            raise AuthenticationRequired("机构认证页已关闭。")
        if urlsplit(page.url).netloc == "idp.ustc.edu.cn":
            school_pages.add(page)
            if current:
                current.mark("idp_seen")
    if current:
        context.on("request", record_handoff)
    if publisher == "Optica Publishing Group":
        context.on("requestfailed", record_failed_verification)
    context.on("response", record_response)
    page.on("popup", record_popup)
    try:
        if current is None:
            page.bring_to_front()
        auth_event(context, "sso" if school_login or picker else "login")
        def open_entry():
            if login_url is None:
                if open_login is not None:
                    if picker and current:
                        current.update("aps_entry")
                    open_login(page)
                return
            try:
                visit(page, login_url)
            except BrowserVerificationRequired:
                if not school_login or verification_page is not page:
                    raise
            except AccessStopped:
                raise
            except TaskError:
                check_denial()
                if not shared or _school_screen(page) != "stale":
                    raise
        # Do not overwrite a live consent page. Reopen only a known institution
        # chooser or an older password form after a peer's school return.
        if probe is None or (entry and probe.should_open_entry(page, current)):
            open_entry()
        retried = False
        password_tab = None
        if school_login or picker:
            log.info("认证｜等待学校单点登录返回 %s。", publisher)
        else:
            log.info("认证｜任务已暂停。%s", login_instructions)
        if getattr(context, "_paper_multi", False) is not True:
            log.info("认证｜程序会自动检测论文页的权限变化。登录完成后也可在终端按回车重新检查。")
        deadline = time.monotonic() + timeout
        def reserve_aps():
            nonlocal deadline
            if current and current.holding is None and "slot_release" not in current.row:
                start = time.monotonic()
                current.acquire(priority=True)
                deadline += time.monotonic() - start
                current.update("aps_search")

        def ready_to_select():
            if current:
                current.mark("aps_ready")
                reserve_aps()
        prompt_at = time.monotonic() + 5 if school_login else None
        if picker and current:
            current.update("aps_search")
            prompt_at = time.monotonic() + 20
        while time.monotonic() < deadline:
            check_denial()
            if probe:
                probe.check()
                if (verification_page is None and not any(not p.is_closed() for p in popups)
                        and probe.returned(page)):
                    auth_event(context, "returned")
                    return page
            if shared and verification_page is None:
                target = next((t for t in reversed(popups) if not t.is_closed()), page)
                screen = _school_screen(target)
                if screen == "stale":
                    if (retried or target is not page or
                            not ((login_url and login_url == entry) or (aps_start and open_login) or royal)):
                        raise AuthenticationRequired("科大未找到本次登录会话，请从平台入口重新认证。")
                    retried = True
                    auth_event(context, "session_retry", page)
                    log.info("认证｜%s 的科大登录请求已失效，从原出版社入口重新发起一次。", publisher)
                    school_pages.clear()
                    handoff = returned_home = left_publisher = popup_closed = consent_sent = False
                    password_tab = None
                    consent, terms = Consent(publisher), Terms(publisher)
                    if royal:
                        royal = RoyalInstitution()
                        refresh_article(page)
                    if picker:
                        picker = APSInstitution()
                        visit(page, aps_start, verification_timeout=timeout)
                        if not aps_path(page.url):
                            raise AuthenticationRequired("APS 入口未返回期刊页面。")
                    open_entry()
                    prompt_at = time.monotonic() + (20 if picker else 5)
                    continue
                if screen == "password" and password_tab is not target:
                    password_tab = target
                    prompt_at = None
                    auth_event(context, "school_login", target)
                elif password_tab and screen != "password" and urlsplit(target.url).netloc not in {
                        "id.ustc.edu.cn", "passport.ustc.edu.cn"}:
                    password_tab = None
                    auth_event(context, "sso")
                    prompt_at = time.monotonic() + 8
            if (prompt_at is not None and verification_page is None and notified_page is None
                    and not returned_home and time.monotonic() >= prompt_at):
                target = next((t for t in reversed(popups) if not t.is_closed()), page)
                stage = ("aps_manual" if picker and current and not picker.selected
                         and urlsplit(target.url).hostname in {"journals.aps.org","wayfinder.openathens.net"}
                         else "login")
                if picker and not picker.selected:
                    reserve_aps()
                auth_event(context, stage, target)
                log.info("认证｜任务已暂停。%s", login_instructions)
                prompt_at = None
            pages = [tab for tab in (page, *popups) if not tab.is_closed()]
            if not pages:
                if publisher == "Optica Publishing Group":
                    raise AuthenticationRequired("Optica 认证页已关闭，未确认权限。请保留登录页直至返回原文。")
                raise TaskError("认证浏览器页面已关闭，当前任务已停止。")
            if verification_page is not None and verification_page.is_closed():
                verification_page = None
            if verification_page is not None and verification_page is not notified_page:
                # After the school has handed control back, the publisher's
                # separate site check no longer needs the institution slot.
                if (can_release()
                        and urlsplit(verification_page.url).hostname == publisher_host):
                    current.release("publisher_verification")
                # A return navigation can finish while the UI is being notified.
                notified_page = verification_page
                auth_event(context, "verification", notified_page)
                try:
                    if current is None and verification_page is notified_page:
                        notified_page.bring_to_front()
                except Error:
                    pass
                log.info("浏览器验证｜%s 认证过程中需要手动验证，保留当前页面，完成后自动继续。", publisher)
            if verification_page is None and notified_page is not None:
                auth_event(context, "verified")
                if school_login or picker:
                    prompt_at = time.monotonic() + 5
            notified_page = verification_page
            if picker and not picker.selected and any(tab in school_pages for tab in pages):
                reserve_aps()
                picker.done = True
            if royal and verification_page is None and not returned_home:
                for tab in reversed(pages):
                    try:
                        if royal.advance(tab):
                            prompt_at = time.monotonic() + 10
                            break
                    except Error:
                        # A redirect can replace the document during inspection.
                        continue
            if terms and consent and verification_page is None:
                for tab in pages:
                    outcome = terms.advance(tab) or consent.advance(tab)
                    if outcome:
                        auth_event(context, outcome, tab)
                        if outcome == "terms_sent":
                            prompt_at = time.monotonic() + 8
                            log.info("认证｜%s 已勾选并提交科大 CARSI 使用条款，继续等待。", publisher)
                        elif outcome == "terms_review":
                            prompt_at = None
                            if current:
                                current.row["terms_review_reason"] = terms.review_reason
                            log.info("认证｜%s 使用条款需复核（%s），请在原窗口核对。", publisher, terms.review_reason)
                        elif outcome == "consent_sent":
                            consent_sent = True
                            prompt_at = time.monotonic() + 8
                            log.info("认证｜%s 已选择仅当前服务、信息变更时再询问并提交，等待返回。", publisher)
                        else:
                            prompt_at = None
                            log.info("认证｜%s 授权页与预设不符或已跳转，请核对当前窗口。", publisher)
                        break
            if picker and not picker.done and verification_page is None:
                for tab in pages:
                    try:
                        picker.advance(tab, ready_to_select)
                        if picker.selected:
                            log.info("认证｜APS 已自动选择中国科学技术大学，等待学校返回。")
                            auth_event(context, "aps_return", tab)
                            prompt_at = time.monotonic() + 8
                            break
                    except Error:
                        # Leave the current page to the user if it is changing or obscured.
                        picker.done = True
                if (picker.done and not picker.selected and prompt_at is not None
                        and not school_pages):
                    prompt_at = time.monotonic()
            # T&F may finish on another tab, a different hostname or a client-side
            # route without a new homepage response. Allow the session to settle.
            if publisher == TF and not refreshed_return:
                try:
                    landed = verification_page is None and any(
                        _tandf_return(tab, article, left_publisher) for tab in pages)
                except Error:
                    landed = False
                if not landed:
                    tandf_since = None
                elif tandf_since is None:
                    tandf_since = time.monotonic()
                elif time.monotonic() - tandf_since >= 1.5:
                    returned_home = True
            # A new sign-in starts without an article. The caller must inspect
            # the original sample after this return, even on manual confirmation.
            if article is None:
                confirmed = manual_resume()
                if verification_page is None and (returned_home or confirmed):
                    if current and returned_home and handoff:
                        current.school_returned()
                    auth_event(context, "returned")
                    return pages[0]
                try:
                    pages[0].wait_for_timeout(175 if picker and not picker.done else 350)
                except Error:
                    pass
                continue
            if returned_home and not refreshed_return and verification_page is None:
                refreshed_return=True
                if current is not None or publisher in {TF, ROYAL, "Optica Publishing Group", "ACM Digital Library"}:
                    prompt_at = None
                    auth_event(context, "returned")
                log.info('认证｜已从机构认证返回出版社首页，在原会话重查原论文权限。')
                refresh_article(pages[0])
                continue
            for tab in pages:
                if tab is verification_page:
                    continue
                try:
                    if not article.matches(tab.url):
                        continue
                    if royal and not tab.locator(
                            'meta[name="citation_doi" i],meta[name="dc.identifier" i]').count():
                        # The SSO return can show a transitional document at the article URL.
                        # Never treat that document as evidence of access or a DOI mismatch.
                        if (not refreshed_return and left_publisher and tab is page
                                and tab.evaluate("document.readyState") == "complete"):
                            refreshed_return = True
                            refresh_article(page)
                        continue
                    accessible = is_accessible(tab)
                except Error:
                    # A redirect may replace the document during inspection.
                    continue
                check_denial()
                if accessible and article.matches(tab.url):
                    auth_event(context, "returned")
                    log.info("认证｜论文页显示可访问。")
                    return tab

            # Springer can return to the subscription preview after the
            # institutional sign-in. Revisit once, without reopening the IdP.
            if (springer_return in pages and verification_page is None
                    and article.matches(springer_return.url)
                    and springer_return.locator('meta[name="access"][content="no" i]').count()
                    and not springer_return.get_by_role("link", name="Download PDF", exact=True).first.is_visible()):
                if checked_preview:
                    raise SubscriptionPreview(
                        "Springer 认证返回后重查仍为订阅预览（access=no）。"
                        "本次会话未获得该篇全文权限，已停止重复等待。"
                    )
                checked_preview = True
                refresh_article(springer_return)
                continue
            confirmed = manual_resume()
            if popup_closed or confirmed:
                popup_closed = False
                if verification_page is None and (confirmed or article.matches(pages[0].url)):
                    log.info("认证｜重新访问原论文，检查当前机构权限。")
                    refresh_article(pages[0])
            open_pages = [tab for tab in context.pages if not tab.is_closed()]
            if not open_pages:
                raise TaskError("认证浏览器已关闭，当前任务已停止。")
            try:
                open_pages[0].wait_for_timeout(750)
            except Error:
                # The authentication popup can close while Playwright is waiting.
                continue

        check_denial()
        if verification_page is not None:
            raise BrowserVerificationRequired(f"等待 {publisher} 认证过程中的人工网站验证超时。")
        raise AuthenticationRequired(
            "等待机构认证超时。请确认机构订阅范围，或在登录完成后按回车重新检查。",
            login_url=login_url,
        )
    finally:
        if current:
            context.remove_listener("request", record_handoff)
        if publisher == "Optica Publishing Group":
            context.remove_listener("requestfailed", record_failed_verification)
        context.remove_listener("response", record_response)
        page.remove_listener("popup", record_popup)
        for popup in popups:
            popup.remove_listener("close", record_popup_closed)
