import logging
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import BrowserContext, Page

from . import trusted_pdf
from .access import Access, detect_access
from .collections_pdf import ArchiveAdapter, JournalDOIAdapter
from .resolver import LMU, NAIST, PHYSICS_TODAY, RFC, RINTON, TF, UVA, WS
from .gated_archives import NaistAdapter, PhysicsTodayAdapter
from .aip import AIPAdapter
from .arxiv import ArxivAdapter
from . import royal
from .resolver import ROYAL, MDPI, mdpi_page, DGB, degruyter_doi
from .aps import APSAdapter
from .auth import AuthenticationRequired, wait_for_access
from .browser import visit
from .downloader import download_pdf
from .ieee import IEEEAdapter, ieee_institution_login_url
from .iopscience import IOPscienceAdapter, iop_institution_login_url
from .degruyter import DeGruyterAdapter
from .mdpi import MDPIAdapter
from .nature import NatureAdapter
from .optica import OpticaAdapter
from .optica_routes import public_url as optica_public_url
from .oxford import OxfordAdapter
from .pnas import PNASAdapter
from .quantum import QuantumAdapter
from .qic import QICAdapter
from .opticsjournal import OpticsJournalAdapter
from .acm import ACMAdapter
from .resolver import TaskError, arxiv_id, arxiv_matches, browser_publisher, identify_article, legacy_article_doi
from .science import ScienceAdapter
from .sciencedirect import ScienceDirectAdapter
from .springer import SpringerAdapter
from .timing import measure
from .tabs import close_task_tabs, WorkTabs
from .parallel_auth import current_lane
from .archive_io import archive_request
from .ustc import DEDICATED_LOGIN_URLS, LOGIN_URLS, SHARED_PUBLISHERS
from .wiley import WileyAdapter
from .article_routes import EXTENDED_PUBLISHERS, article_doi as read_article_doi

log = logging.getLogger(__name__)

ADAPTERS = {
    ROYAL: royal.RoyalAdapter(),
    NAIST: NaistAdapter(),
    PHYSICS_TODAY: PhysicsTodayAdapter(),
    **{name: ArchiveAdapter() for name in (LMU, RFC, RINTON, UVA)},
    **{name: JournalDOIAdapter() for name in (TF, WS)},
    DGB: DeGruyterAdapter(),
    "MDPI": MDPIAdapter(),
    "Nature": NatureAdapter(),
    "Springer Nature Link": SpringerAdapter(),
    "APS": APSAdapter(),
    "Science": ScienceAdapter(),
    "ScienceDirect": ScienceDirectAdapter(),
    "IOPscience": IOPscienceAdapter(),
    "AIP Publishing": AIPAdapter(),
    "PNAS": PNASAdapter(),
    "Optica Publishing Group": OpticaAdapter(),
    "Wiley Online Library": WileyAdapter(),
    "Oxford Academic": OxfordAdapter(),
    "IEEE Xplore": IEEEAdapter(),
    "Quantum": QuantumAdapter(),
    "Quantum Information & Computation": QICAdapter(),
    "中国光学期刊网": OpticsJournalAdapter(),
    "ACM Digital Library": ACMAdapter(),
    "arXiv": ArxivAdapter(),
}
INSTITUTION_LOGIN_URLS = {"IOPscience": iop_institution_login_url, "IEEE Xplore": ieee_institution_login_url}
ACCESS_MESSAGES = {
    Access.OPEN: "论文页标记为开放获取，开始验证 PDF。",
    Access.AVAILABLE: "当前浏览器会话显示可访问，开始验证 PDF。",
    Access.NEEDS_AUTH: "请完成机构认证后重新检查论文权限。",
    Access.UNKNOWN: "论文页缺少可用的 PDF 权限信号和机构认证入口。",
}


def process_article(
    context: BrowserContext,
    url: str,
    output_dir: Path,
    manual_resume: Callable[[], bool],
    auth_timeout: float | None,
    on_ready: Callable[[], None] | None = None,
    *, metrics: dict | None = None, page: Page | None = None,
    pdf_timeouts: tuple[int, ...] | None = None,
    expected_doi: str | None = None,
    check_only: bool = False,
    defer_login: bool = False,
    confirm_institution: bool = False,
    reauthenticate: bool = False,
) -> Path | None:
    if expected_doi is None:
        expected_doi = legacy_article_doi(url)
    before=set(context.pages)
    owns_page = page is None
    if page is None:
        with measure(metrics, "page_setup_seconds"):
            page = context.new_page()
    isolated = getattr(context, "_parallel_delivery", False) is True
    shared_probe = (check_only and auth_timeout is not None and not reauthenticate
                    and getattr(context, "_paper_ustc_shared", False) is True)
    parallel = current_lane.get() is not None or isolated
    owned = WorkTabs(page) if parallel or shared_probe else None
    keep = False
    try:
        publisher = browser_publisher(url)
        if publisher == trusted_pdf.PUBLISHER:
            if reauthenticate:
                raise TaskError("可信 PDF 入口不使用机构登录。")
            result = trusted_pdf.deliver(page, url, output_dir, expected_doi, metrics, check_only, on_ready,
                                         verification_timeout=auth_timeout)
            keep = bool(result and not owns_page and getattr(page, "_paper_continue", False) is True)
            return result
        if publisher == DGB and not reauthenticate:
            from .pmc import open_entry
            doi = legacy_article_doi(url) or degruyter_doi(url)
            if not doi or (expected_doi and expected_doi.casefold() != doi):
                raise TaskError("De Gruyter Brill 请求 DOI 与任务不一致。")
            expected_doi = doi
            # Prefer a licensed version of record when independently archived.
            with measure(metrics, "archive_lookup_seconds"):
                # Revalidate the archive record on delivery, but avoid repeating the
                # external DOI search within the same browser session.
                archives = vars(context).setdefault("_degruyter_archives", {})
                entry = archives.get(doi) or archive_request(page, open_entry, doi)
                if entry:
                    archives[doi] = entry
            if entry:
                log.info("档案｜De Gruyter Brill 已找到 PubMed Central 开放正式版。")
                result = trusted_pdf.deliver(page, entry[1], output_dir, doi, metrics, check_only, on_ready)
                keep = bool(result and not owns_page and getattr(page, "_paper_continue", False) is True)
                return result
        if publisher == ROYAL and not reauthenticate:
            doi = royal.requested_doi(url)
            if doi and expected_doi and doi != expected_doi.casefold():
                raise TaskError("Royal Society 请求 DOI 与任务不一致。")
            expected_doi = doi or expected_doi
            if doi:
                with measure(metrics, "archive_lookup_seconds"):
                    copy = royal.find_copy(page, doi)
                if copy:
                    result = royal.deliver_copy(copy, doi, page, output_dir, metrics, on_ready, check_only)
                    keep = bool(result and not owns_page and getattr(page, "_paper_continue", False) is True)
                    return result
        if reauthenticate:
            if (not check_only or not auth_timeout or publisher not in SHARED_PUBLISHERS
                    or getattr(context, "_paper_ustc_shared", False) is not True):
                raise TaskError("重新认证需要科大共享浏览器和交互式预检。")
            entry = LOGIN_URLS.get(publisher) or DEDICATED_LOGIN_URLS.get(publisher)
            adapter = ADAPTERS[publisher]
            # APS exposes its institution picker on the article page. Do not
            # inspect or admit that sample until the login flow returns.
            if publisher == "APS":
                visit(page, url, verification_timeout=auth_timeout)
                if identify_article(page.url).publisher != publisher:
                    raise TaskError("APS 机构登录入口与平台不符。")
            log.info("重新认证｜%s 发起机构登录，返回后复核代表文章。", publisher)
            with measure(metrics, "auth_seconds"):
                wait_for_access(page, None, None, None, manual_resume, auth_timeout,
                                adapter.login_instructions, renew_platform=publisher,
                                login_url=entry, open_login=getattr(adapter, "open_login", None))
        log.info("解析｜打开论文或跟随 DOI 重定向。")
        handed_off = False
        if shared_probe and (publisher in SHARED_PUBLISHERS or publisher == ROYAL):
            from .probe_auth import open_sample
            handed_off = open_sample(page, owned, publisher, url, manual_resume, auth_timeout, metrics, defer_login)
        else:
            with measure(metrics, "navigation_seconds"):
                visit(page, url, verification_timeout=auth_timeout)
        if publisher == DGB:
            if expected_doi != degruyter_doi(page.url):
                raise TaskError("De Gruyter Brill 文章路径与请求不一致。")
        if publisher == MDPI:
            requested, landed = mdpi_page(url), mdpi_page(page.url)
            if not landed or (requested and requested != landed):
                raise TaskError("MDPI 文章路径与请求不一致。")
        requested_arxiv = arxiv_id(url)
        if requested_arxiv:
            landed_arxiv = arxiv_id(page.url)
            if not landed_arxiv or not arxiv_matches(requested_arxiv, landed_arxiv):
                raise TaskError("arXiv 摘要页与请求的论文或版本不一致。")
        if metrics is not None:
            landing=urlsplit(page.url)
            metrics["landing"]={"scheme":landing.scheme,"host":landing.hostname,
                                "path":landing.path if landing.path.endswith(".cfm") or landing.scheme in {"about","chrome-error"} else "other"}
        if current_lane.get():
            current_lane.get().update("inspecting")
        with measure(metrics, "inspection_seconds"):
            article = identify_article(page.url)
            if publisher == ROYAL and not expected_doi and not article.matches(url):
                raise TaskError("Royal Society 论文记录与原始链接不符。")
            if (publisher == ROYAL or getattr(context, "_paper_multi", False) is True) and publisher != article.publisher:
                raise TaskError("目标平台与清单不符，停止本条认证。")
            adapter = ADAPTERS[article.publisher]
            evidence = (adapter.inspect(page, article, metrics=metrics) if isinstance(adapter, ArxivAdapter)
                        else adapter.inspect(page, article))
            access = detect_access(evidence)
            article_doi = (adapter.article_doi(page) if isinstance(adapter, (OpticaAdapter,ScienceDirectAdapter)) else
                           read_article_doi(page,article) if article.publisher in EXTENDED_PUBLISHERS else None)
            if expected_doi and article.publisher == "arXiv":
                published = page.locator('meta[name="citation_doi"]').evaluate_all(
                    "(nodes)=>nodes.map(n=>n.content || '')")
                if {v.strip().casefold().removeprefix("https://doi.org/") for v in published} != {expected_doi.casefold()}:
                    raise TaskError("arXiv 未唯一确认原期刊 DOI，停止此篇。")
                article_doi = expected_doi.casefold()
            if expected_doi is not None and article_doi != expected_doi.casefold():
                raise TaskError(f"{article.publisher} 论文页 DOI 与请求不符或缺失，未下载文件。")
        shared_check = (check_only and isinstance(adapter, (ACMAdapter, OpticaAdapter))
                        and getattr(context, "_paper_ustc_shared", False) is True)

        def check_identity(tab):
            confirmed = adapter.ustc_identity(tab)
            if metrics is not None and (confirmed or isinstance(adapter, ACMAdapter)):
                metrics["institution_confirmed"] = confirmed
            if confirmed:
                log.info("认证｜%s 已显示中国科学技术大学机构身份。", article.publisher)
            return confirmed

        if metrics is not None and access is Access.NEEDS_AUTH:
            metrics["required_login"] = True
        # An ACM sample can be accessible before signing in. Only an explicit
        # interactive institution check should interrupt that existing access.
        if shared_check and access is Access.AVAILABLE:
            if (not check_identity(page) and not reauthenticate and isinstance(adapter, ACMAdapter)
                    and confirm_institution and auth_timeout is not None):
                access = Access.NEEDS_AUTH
        if metrics is not None:
            metrics["access_kind"] = access.name.lower()
            if article.publisher == "IEEE Xplore":
                metrics["ieee_controls"] = dict(restricted=evidence.preview,
                    institution_entry=evidence.institution_entry, pdf=evidence.pdf_button is not None)
            if check_only:
                # Publisher citation metadata only. Never read form fields or login page text.
                for field, tag in (("journal", "citation_journal_title"), ("title", "citation_title")):
                    content = page.locator(f'meta[name="{tag}"]').evaluate_all(
                        "(nodes) => nodes[0]?.content || ''")
                    if isinstance(content, str) and content.strip():
                        metrics[field] = " ".join(content.split())[:600]
            parts = urlsplit(article.url)
            metrics["article_url"] = optica_public_url(article.url) if article.publisher == "Optica Publishing Group" else urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            if article_doi:
                metrics["article_doi"] = article_doi
        log.info("解析｜出版平台 %s，论文 %s", article.publisher, article.id)
        if check_only and access in {Access.OPEN, Access.AVAILABLE}:
            log.info("权限｜论文页已就绪，预检不下载 PDF。")
        else:
            log.info("权限｜%s", ACCESS_MESSAGES[access])
        if access is Access.UNKNOWN:
            raise TaskError(ACCESS_MESSAGES[access])
        if access is not Access.NEEDS_AUTH:
            try:
                if check_only:
                    return None
                if on_ready is not None:
                    on_ready()
                result = download_pdf(page, article, evidence, output_dir, verification_timeout=auth_timeout,
                                      metrics=metrics, pdf_timeouts=pdf_timeouts)
                # Only a successful, borrowed page with an immediate successor
                # can go directly to the next article. All other exits reset.
                keep = not owns_page and getattr(page, "_paper_continue", False) is True
                return result
            except AuthenticationRequired:
                if auth_timeout is None:
                    raise
                log.info("权限｜PDF 阅读器要求机构登录，暂停下载。")
            except TaskError as exc:
                if publisher != MDPI or exc.code != "mdpi_precondition" or not article_doi:
                    raise
                # No retry against the publisher. Only accept a separately verified open version of record.
                from .pmc import open_entry
                asset = trusted_pdf.legacy_archive("https://doi.org/" + article_doi)
                if not asset:
                    entry = archive_request(page, open_entry, article_doi)
                    if not entry:
                        raise
                    asset = entry[1]
                log.info("MDPI｜HTTP 428，核验 PubMed Central 的公开正式版。")
                result = trusted_pdf.deliver(page, asset, output_dir, article_doi, metrics, False, None)
                if metrics is not None:
                    metrics.update(article_url=article.url, publisher_http_status=428)
                keep = not owns_page and getattr(page, "_paper_continue", False) is True
                return result

        if check_only and defer_login:
            raise AuthenticationRequired("固定样本要求登录，先检查本批论文是否需要认证。")
        if reauthenticate or handed_off:
            raise AuthenticationRequired("重新认证后代表文章仍需登录，已停止重复发起认证。")
        login_destination = INSTITUTION_LOGIN_URLS.get(article.publisher)
        login_url = login_destination(article) if login_destination is not None else None
        instructions = adapter.login_instructions
        ustc = None
        if getattr(context, "_paper_ustc_shared", False) is True:
            ustc = LOGIN_URLS.get(article.publisher) or DEDICATED_LOGIN_URLS.get(article.publisher)
        if getattr(context, "_paper_ustc_direct", False) is True:
            ustc = DEDICATED_LOGIN_URLS.get(article.publisher, ustc)
        if ustc:
            login_url = ustc
            instructions = f"{article.publisher} 正在使用科大统一认证。若出现登录或确认页面，请在当前窗口完成。"
        if auth_timeout is None:
            raise AuthenticationRequired(instructions, login_url=login_url)
        verification_timeout = auth_timeout if article.publisher in {
            "Oxford Academic", "APS", "Optica Publishing Group", "ScienceDirect", "Wiley Online Library",
        } | EXTENDED_PUBLISHERS else None

        def authenticated(tab):
            current = adapter.inspect(tab, article)
            if detect_access(current) not in {Access.OPEN, Access.AVAILABLE}:
                return False
            # Optica can show "Accessible" before rendering the article PDF.
            return not isinstance(adapter, OpticaAdapter) or current.pdf_button is not None

        with measure(metrics, "auth_seconds"):
            article_page = wait_for_access(
                page,
                article,
                authenticated,
                lambda tab: visit(tab, article.url, verification_timeout=verification_timeout),
                manual_resume,
                auth_timeout,
                instructions,
                login_url=login_url,
                open_login=getattr(adapter,'open_login',None),
            )
        try:
            with measure(metrics, "inspection_seconds"):
                evidence = adapter.inspect(article_page, article)
                access = detect_access(evidence)
            if access not in {Access.OPEN, Access.AVAILABLE}:
                raise TaskError("认证返回后，原论文的访问权限尚未生效。")
            if isinstance(adapter, OpticaAdapter) and evidence.pdf_button is None:
                raise AuthenticationRequired("Optica 认证返回后原文 PDF 控件尚未就绪。")
            if article.publisher in {"IEEE Xplore", "AIP Publishing", "Optica Publishing Group", ROYAL} and article_doi:
                confirmed = (adapter.article_doi(article_page) if isinstance(adapter, OpticaAdapter)
                             else read_article_doi(article_page, article))
                if confirmed != article_doi:
                    raise TaskError(f"{article.publisher} 认证返回后论文 DOI 不符或缺失，未下载文件。")
            if metrics is not None:
                metrics["access_kind"] = access.name.lower()
            if shared_check and not check_identity(article_page) and isinstance(adapter, ACMAdapter):
                log.info("认证｜ACM 样本可访问，页眉尚未确认科大机构身份。")
            if check_only:
                return None
            if on_ready is not None:
                on_ready()
            return download_pdf(article_page, article, evidence, output_dir, verification_timeout=auth_timeout,
                                metrics=metrics, pdf_timeouts=pdf_timeouts)
        finally:
            if article_page is not page and not article_page.is_closed():
                article_page.close()
    finally:
        if metrics is not None and isinstance(getattr(page, "_optica_cookie_rejections", None), int):
            metrics["optica_cookie_rejections"] = page._optica_cookie_rejections
            page._optica_cookie_rejections = 0
        with measure(metrics,'tab_cleanup_seconds'):
            if metrics is not None:
                metrics["continued_directly"] = keep
            if parallel:
                closed = owned.close(keep=keep)
            else:
                # Serial probes also track popups, but the normal serial cleanup
                # owns the source page and preserves the session's blank tab.
                closed = owned.close(keep=True) if owned else 0
                closed += close_task_tabs(context, before, page, owns_source=owns_page, keep=keep)
        if metrics is not None:metrics['task_tabs_closed']=metrics.get('task_tabs_closed',0)+closed
