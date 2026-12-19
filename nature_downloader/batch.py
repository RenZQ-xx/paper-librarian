import json
import os
import logging
from contextlib import contextmanager, nullcontext, ExitStack
from datetime import datetime, timezone,timedelta
from pathlib import Path
from time import monotonic,sleep

from playwright.sync_api import Error

from .auth import AuthenticationRequired
from .aps_routes import APSRoutes
from .browser import check_optica_health, AccessStopped, BrowserVerificationRequired, browser_session
from .downloader import PDFNetworkError
from .ieee import DeliveryGuard
from .ieee_pacing import ReaderPacer
from .network import ExpiredPDFLink, GatewayError, ReaderTimeout, network_error
from .optica_routes import OpticaRoutes, input_doi
from .sciencedirect_routes import ScienceDirectRoutes,input_doi as sciencedirect_input_doi
from .pdf_viewer import native_pdf_batch
from .resolver import TaskError, browser_publisher, resolve_input
from .timing import measure
from .report_io import write_report
from .workflow import process_article
from .batch_resume import reusable_items,retry_deadline
from .batch_policy import BatchSizeExceeded, check_batch_size
from .tabs import prepare_session_tabs
from .article_routes import ArticleRoutes, BATCH_PUBLISHERS, EXTENDED_PUBLISHERS, input_doi as generic_input_doi

log = logging.getLogger(__name__)


@contextmanager
def _batch_browser(publisher: str,metrics: dict):
    with browser_session(publisher=publisher) as context:
        if publisher=='Optica Publishing Group':
            with measure(metrics,'restored_tab_cleanup_seconds'):
                metrics['restored_tabs_closed']=prepare_session_tabs(context)
        yield context


def run_batch(input_file: Path, output_dir: Path, auth_timeout: float | None, *,
              resume: bool=False,min_article_interval: float=0) -> int:
    code, result, _ = execute_batch(input_file, output_dir, auth_timeout, resume=resume,
                                    min_article_interval=min_article_interval)
    print(json.dumps(result), flush=True)
    return code


def execute_batch(input_file: Path | list[str], output_dir: Path, auth_timeout: float | None, *,
                  resume: bool = False, min_article_interval: float = 0,
                  context=None, control_dir: Path | None = None, on_article=None,
                  planned_platform: str | None = None, cancel_check=None, expected_dois=None, subscription_sample=None) -> tuple[int, dict, dict]:
    """Execute one platform, optionally borrowing the mixed run's managed session."""
    controls = control_dir or output_dir
    report_path = output_dir.resolve() / "batch-results.json"
    ready_at = None
    started = monotonic()
    batch_metrics = {}
    report = {"status": "running", "started_at_utc": datetime.now(timezone.utc).isoformat(), "results": []}
    prior={}
    if resume:
        try:
            value=json.loads(report_path.read_text(encoding='utf-8'))
            if isinstance(value,dict):prior=value
        except (OSError,ValueError):pass

    def save() -> None:
        report["elapsed_seconds"] = round(monotonic() - started, 3)
        report["post_auth_seconds"] = round(monotonic() - ready_at, 3) if ready_at is not None else None
        report['auth_flow_seconds']=round(sum(r.get('metrics',{}).get('auth_seconds',0) for r in report['results']),6)
        report['auth_after_first_ready_seconds']=round(max(0,report['auth_flow_seconds']-report.get('auth_before_first_ready_seconds',0)),6) if ready_at is not None else None
        report['automation_seconds']=round(report['post_auth_seconds']-report['auth_after_first_ready_seconds'],3) if ready_at is not None else None
        report["downloaded"] = sum(item["status"] == "ok" for item in report["results"])
        report['reused_files']=sum(bool(item.get('reused_existing_pdf')) for item in report['results'])
        report['new_downloads']=report['downloaded']-report['reused_files']
        report['results'].sort(key=lambda item:item['index'])
        report["coverage"] = report["downloaded"] / report.get("total", 1)
        report["metrics"] = batch_metrics
        attempts = [attempt for item in report["results"] for attempt in item.get("metrics", {}).get("pdf_attempts", [])]
        report["pdf_requests"] = len(attempts)
        report["pdf_retries"] = sum(attempt["attempt"] > 1 for attempt in attempts)
        report["network_recovered_articles"] = sum(
            item["status"] == "ok" and any(a.get("code", "").startswith("network_") for a in
                item.get("metrics", {}).get("pdf_attempts", [])+item.get('attempts',[]))
            for item in report["results"]
        )
        report["expired_link_recovered_articles"]=sum(
            item["status"]=="ok" and any(a.get("code")=="pdf_link_expired" for a in item.get("metrics",{}).get("pdf_attempts",[]))
            for item in report["results"])
        report["deferred_retries"] = sum(item.get("deferred_retries", 0) for item in report["results"])
        output_dir.mkdir(parents=True, exist_ok=True)
        write_report(report_path, report)

    def authenticated(metrics=None) -> None:
        nonlocal ready_at
        if ready_at is None:
            report['auth_before_first_ready_seconds']=sum(r.get('metrics',{}).get('auth_seconds',0) for r in report['results'] if r.get('metrics') is not metrics)+(metrics or {}).get('auth_seconds',0)
            ready_at = monotonic()
            report["first_article_ready_at_utc"] = datetime.now(timezone.utc).isoformat()
            log.info("批量计时｜首篇原文权限已就绪，从现在计时下载整批。")

    def check_cancellation() -> None:
        if cancel_check is not None:
            cancel_check()
            return
        try:
            (controls/'cancel.request').unlink()
        except FileNotFoundError:
            pass
        else:
            raise KeyboardInterrupt

    def manual_resume() -> bool:
        # Agent can signal completion after the user replies, without operating
        # the login window or restarting the authenticated browser.
        check_cancellation()
        try:
            (controls/'resume-auth.request').unlink()
        except FileNotFoundError:
            return False
        return True

    try:
        values = (input_file if isinstance(input_file, list) else
                  [line.strip() for line in input_file.read_text(encoding="utf-8-sig").splitlines() if line.strip()])
        if planned_platform is None:
            check_batch_size(values)
        elif context is None or not isinstance(input_file, list) or planned_platform not in BATCH_PUBLISHERS:
            raise TaskError("整组下载需要有效的任务平台和已管理的浏览器会话。")
        urls = [resolve_input(line) for line in values]
        if not urls:
            raise TaskError("批量清单为空。")
        publishers = {browser_publisher(url) for url in urls}
        if len(publishers) != 1 or not publishers <= BATCH_PUBLISHERS:
            raise TaskError("批量清单必须属于同一个已支持批量下载的出版平台。")
        publisher = next(iter(publishers))
        if planned_platform is None:
            check_batch_size(urls, publisher=publisher)
        elif publisher != planned_platform:
            raise TaskError("下载平台与任务计划不一致。")
        reused=reusable_items(prior,urls,output_dir) if resume and prior.get('publisher')==publisher else {}
        if expected_dois:
            reused = {i:r for i,r in reused.items()
                      if r["metrics"].get("article_doi")==expected_dois.get(urls[i-1])}
        report['results']=list(reused.values())
        compare_tabs = (publisher == "Optica Publishing Group" and auth_timeout is None
                        and not min_article_interval and os.getenv("PAPER_LIBRARIAN_OPTICA_TABS") == "compare")
        report.update(total=len(urls), publisher=publisher, output_dir=str(output_dir.resolve()),
                      resume=resume,min_article_interval_seconds=min_article_interval,
                      page_policy="alternating_optica" if compare_tabs else "new_page_per_article_shared_context" if publisher == "Optica Publishing Group" else "reuse_one_page",
                      optimization_version=6 if publisher=="ScienceDirect" else 4 if publisher=="Optica Publishing Group" else 1 if publisher in EXTENDED_PUBLISHERS else 3,
                      pdf_timeout_ms=[30000] if publisher=='IEEE Xplore' else [15000] if publisher=='IOPscience' else [15000,30000,60000],
                      pdf_count_definition="PDF 交付尝试数；每次交付可包含页面跳转和多个资源请求，不等于底层 HTTP 请求数。",
                      deferred_pdf_timeout_ms=60000,
                      retry_policy=("保留单次浏览器控件/阅读器交付，不盲重试；识别出的临时页面连接故障最多批末补试一次。" if publisher in {'IEEE Xplore','IOPscience'} else
                                    "临时 PDF 网络错误即时最多三次（间隔 1、2 秒）；临时页面故障及耗尽的临时 PDF 故障最多批末补试一次。明确拒绝、限流及无效 PDF 不重试。"),
                      wait_for_auth=auth_timeout is not None, timing_definition="从首篇论文页显示 PDF 权限就绪开始，包含之后的下载、页面加载、校验及可能的再次人工等待。")
        save()
        if len(reused)==len(urls):
            report.update(status='ok',phase='complete',first_pass_downloaded=len(urls),finished_at_utc=datetime.now(timezone.utc).isoformat())
            save()
            result = {k:report[k] for k in ('status','total','downloaded','coverage','elapsed_seconds','post_auth_seconds','reused_files','new_downloads')}
            result.update(report_path=str(report_path),pdf_retries=0,network_recovered_articles=0,deferred_retries=0)
            return 0, result, report
        deadline=retry_deadline(prior) if resume and prior.get('publisher')==publisher else None
        if deadline is not None and deadline>datetime.now(timezone.utc):
            report.update(phase='publisher_cooldown',retry_not_before_utc=deadline.isoformat())
            save()
            log.info('冷却｜遵守服务器 Retry-After，等待至 %s；已有 %d 份完整 PDF 将复用。',deadline.astimezone().strftime('%H:%M:%S'),len(reused))
            with measure(batch_metrics,'publisher_cooldown_seconds'):
                while datetime.now(timezone.utc)<deadline:
                    sleep(min(1,max(0,(deadline-datetime.now(timezone.utc)).total_seconds())))
        report['phase']='downloading'
        route_type={"APS":APSRoutes,"Optica Publishing Group":OpticaRoutes,"ScienceDirect":ScienceDirectRoutes}.get(publisher,ArticleRoutes)
        doi_from_input=sciencedirect_input_doi if publisher=="ScienceDirect" else generic_input_doi if publisher in EXTENDED_PUBLISHERS else input_doi
        routes = route_type(output_dir / "article-routes.json")
        launch_started = monotonic()
        native = publisher in {"De Gruyter Brill","MDPI","Optica Publishing Group","ScienceDirect","Oxford Academic","IEEE Xplore",
                               "Springer Nature Link","Nature","Wiley Online Library","AIP Publishing","ACM Digital Library"}
        if context is not None and publisher == "APS":
            native = True
        session = nullcontext(context) if context is not None else _batch_browser(publisher,batch_metrics)
        with session as context, native_pdf_batch(context,enabled=native), ExitStack() as pages:
            if publisher == "Optica Publishing Group":
                health = vars(context).get("_optica_health")
                if health:
                    report["verification_route"] = health["route"]
                    report["verification_health"] = health["state"]
            def release_page():
                if not page.is_closed():
                    try:
                        page.close()
                    except Error:
                        log.warning("工作页已关闭或清理失败，由专用浏览器收尾。")
            batch_metrics["browser_launch_seconds"] = round(monotonic() - launch_started, 6)
            with measure(batch_metrics, "page_setup_seconds"):
                page = context.new_page()
                pages.callback(release_page)
                if publisher == "Optica Publishing Group":
                    page._optica_pdf_cdp=context.new_cdp_session(page)
                    page._optica_pdf_cdp.send("Network.enable")
                    if getattr(context,"_parallel_delivery",False) is True:
                        page._optica_pdf_cdp.send("Network.setCacheDisabled", {"cacheDisabled":True})
                    else:
                        page._optica_pdf_cdp.send("Network.clearBrowserCache")
                    page._optica_http_cache_cleared=True
            last_new = max((i for i in range(1,len(urls)+1) if i not in reused),default=0)
            optica_page_used=False
            reuse_next=False
            last_article_started=None
            guard = DeliveryGuard(report) if publisher == "IEEE Xplore" else None
            pacer = ReaderPacer(report, check_cancellation) if guard else None

            def check_subscription(item, tab):
                # A chapter or a back issue may have independent subscription rights.
                samples = [r["url"] for r in reversed(report["results"]) if r["status"] == "ok"
                           and r.get("metrics", {}).get("access_kind") == "available"]
                samples.append(subscription_sample)
                sample = next((v for v in samples if v and v.casefold() != item["url"].casefold()
                               and browser_publisher(v) == publisher), None)
                if not sample or tab.is_closed():
                    return False
                check_cancellation()
                evidence = {}
                try:
                    process_article(context, sample, output_dir.resolve(), manual_resume, None,
                                    check_only=True, metrics=evidence, page=tab,
                                    expected_doi=generic_input_doi(sample))
                except AccessStopped as exc:
                    item.update(status="needs_action" if isinstance(exc, BrowserVerificationRequired) else "error",
                                code=exc.code, message=str(exc))
                    for field in ("response_host", "retry_after_seconds", "http_status", "reason"):
                        if getattr(exc, field, None) is not None:
                            item[field] = getattr(exc, field)
                    if item.get("retry_after_seconds") is not None:
                        report["retry_not_before_utc"] = (datetime.now(timezone.utc) +
                            timedelta(seconds=item["retry_after_seconds"])).isoformat()
                    return False
                except (TaskError, Error) as exc:
                    item["subscription_probe"] = getattr(exc, "code", "browser_error")
                    return False
                item["subscription_probe"] = evidence.get("access_kind", "unknown")
                return item["subscription_probe"] == "available"

            def perform(item: dict, *, deferred: bool = False, worker=None) -> bool:
                nonlocal page,optica_page_used,last_article_started,reuse_next
                check_cancellation()
                item_started = monotonic()
                url = item["url"]
                destination = routes.destination(url)
                metrics = item["metrics"]
                if last_article_started is not None and min_article_interval>0:
                    delay=max(0,last_article_started+min_article_interval-monotonic())
                    if delay>0:
                        with measure(metrics,'throttle_wait_seconds'):
                            until = monotonic()+delay
                            while (remaining := until-monotonic())>0:
                                check_cancellation()
                                page.wait_for_timeout(min(.5,remaining)*1000)
                last_article_started=monotonic()
                if publisher == "Optica Publishing Group":
                    reuse = compare_tabs and reuse_next and not deferred and not page.is_closed()
                    metrics["tab_mode"] = "reuse" if reuse else "new"
                    reuse_next = False
                    if optica_page_used and not reuse:
                        with measure(metrics,"page_reset_seconds"):
                            if not page.is_closed():
                                page.close()
                            page=context.new_page()
                            page._optica_pdf_cdp=context.new_cdp_session(page)
                            page._optica_pdf_cdp.send("Network.enable")
                            if getattr(context,"_parallel_delivery",False) is True:
                                page._optica_pdf_cdp.send("Network.setCacheDisabled", {"cacheDisabled":True})
                            elif deferred:
                                page._optica_pdf_cdp.send("Network.clearBrowserCache")
                            page._optica_http_cache_cleared=True
                    optica_page_used=True
                tab = worker if worker is not None else page
                tab._paper_continue = (not deferred and item["index"] < last_new
                                        and not min_article_interval and (publisher != "Optica Publishing Group"
                                        or (compare_tabs and metrics["tab_mode"] == "new")))
                if pacer:
                    tab._paper_ieee_pacer = pacer
                    tab._paper_ieee_index = item["index"]
                    metrics["ieee_start_seconds"] = pacer.snapshot()["seconds"]
                metrics["route_cache_hit"] = destination != url
                log.info("%s｜%d/%d %s", "批末补试" if deferred else "批量", item["index"], len(urls), url)
                outcome = {"phase": "batch_end" if deferred else "main"}
                item["retryable_network_failure"] = False
                item["retryable_delivery_failure"] = False
                stop = False
                if on_article:
                    on_article(item["index"], None)
                try:
                    if publisher == "Optica Publishing Group":
                        check_optica_health(context, refresh=bool(item.get("verification_retry")))
                    path = process_article(context, destination, output_dir.resolve(), manual_resume,
                                           auth_timeout, lambda:authenticated(metrics), metrics=metrics, page=tab,
                                           pdf_timeouts=(60000,) if deferred else None,
                                           expected_doi=expected_dois[url] if expected_dois else doi_from_input(url) if publisher in {"Optica Publishing Group","ScienceDirect"}|EXTENDED_PUBLISHERS else None)
                    item.update(status="ok", path=str(path))
                    if compare_tabs:
                        reuse_next = bool(metrics.get("continued_directly") and metrics.get("article_doi")
                                          and metrics.get("pdf_sha256") and metrics["tab_mode"] == "new")
                    item.pop("code", None)
                    item.pop("message", None)
                    if metrics.get("article_url"):
                        with measure(batch_metrics, "route_cache_write_seconds"):
                            if publisher in {"Optica Publishing Group","ScienceDirect"}|EXTENDED_PUBLISHERS:
                                routes.remember(url, metrics["article_url"],doi=metrics.get("article_doi"))
                            else:
                                routes.remember(url, metrics["article_url"])
                except (AuthenticationRequired, BrowserVerificationRequired) as exc:
                    item.update(status="needs_action", code=exc.code, message=str(exc))
                    stop = True
                    if (publisher == "Springer Nature Link" and isinstance(exc, AuthenticationRequired)
                            and auth_timeout is None and check_subscription(item, tab)):
                        item.update(code="article_entitlement", message="订阅样本仍可访问，本篇权益待核实。")
                        log.info("Springer｜订阅样本可访问，仅暂缓第 %d 篇。", item["index"])
                        stop = False
                except AccessStopped as exc:
                    item.update(status="error", code=exc.code, message=str(exc))
                    for field in ("response_host", "retry_after_seconds", "http_status", "reason"):
                        if getattr(exc, field, None) is not None:
                            item[field] = getattr(exc, field)
                    if pacer and hasattr(exc, "ieee_stage"):
                        item["ieee_stage"] = exc.ieee_stage
                        item["ieee_denial"] = pacer.denials.get(item["index"]) or pacer.snapshot()
                    if getattr(exc, 'retry_after_seconds', None) is not None:
                        deadline = datetime.now(timezone.utc) + timedelta(seconds=exc.retry_after_seconds)
                        report["retry_not_before_utc"] = max(report.get("retry_not_before_utc", ""), deadline.isoformat())
                    stop = True
                except TaskError as exc:
                    item.update(status="error", code=exc.code, message=str(exc))
                    item["retryable_network_failure"] = isinstance(exc, PDFNetworkError) and exc.retryable
                    item["retryable_delivery_failure"] = isinstance(
                        exc,(PDFNetworkError,ExpiredPDFLink,ReaderTimeout,GatewayError)) and exc.retryable
                    if isinstance(exc, GatewayError):
                        outcome["http_status"] = exc.http_status
                    stop = tab.is_closed() or (publisher == "Optica Publishing Group" and exc.code in {"unsupported_url","page_not_ready","verification_network_error"})
                except Error as exc:
                    item.update(status="error", code="browser_error", message="浏览器操作中断。")
                    classified=network_error(exc)
                    # Do not lose transient DOI/page failures in a generic
                    # browser_error. Reuse the existing, once-only batch tail.
                    item['browser_error_reason']=classified.reason
                    if classified.retryable:
                        item.update(code=classified.code,message='论文页面连接暂时中断或超时。',
                                    retryable_network_failure=True,retryable_delivery_failure=True)
                    stop = tab.is_closed() or not context.pages
                if guard and guard.observe(item):
                    log.warning("IEEE｜连续三次无法确认权限或交付 PDF，暂停新请求。")
                    stop = True
                elif guard and guard.streak == 2:
                    log.warning("IEEE｜连续两次异常，本批余下工作仅保留单页。")
                if pacer:
                    if stop:
                        pacer.stop()
                    metrics["ieee_end_seconds"] = pacer.snapshot()["seconds"]
                duration = monotonic() - item_started
                item["elapsed_seconds"] = round(item.get("elapsed_seconds", 0) + duration, 3)
                outcome.update(status=item["status"], elapsed_seconds=round(duration, 3))
                if item.get("code"):
                    outcome.update(code=item["code"], message=item["message"])
                item.setdefault("attempts", []).append(outcome)
                if deferred:
                    item["deferred_retries"] = 1
                if on_article:
                    on_article(item["index"], item["status"])
                return stop

            stopped = False
            connection_failures = 0
            from .parallel_download import TAIL_PUBLISHERS, TailQueue

            def record(item):
                report["results"].append(item)
                with measure(batch_metrics, "report_write_seconds"):
                    save()

            if (publisher in TAIL_PUBLISHERS and isinstance(getattr(context, "_paper_tail", None), dict)
                    and auth_timeout is None and not min_article_interval and len(urls) - len(reused) >= 3):
                work = ({"index": i, "url": url, "metrics": {}} for i, url in enumerate(urls, 1) if i not in reused)
                queue = TailQueue(context, publisher, work, perform, record, check_cancellation, report, pacer=pacer)
                stopped = queue.run(page)
            else:
                for index, url in enumerate(urls, 1):
                    if index in reused:
                        log.info('断点续跑｜%d/%d 本地 PDF 的哈希和结构核验通过，跳过下载。',index,len(urls))
                        continue
                    item = {"index": index, "url": url, "metrics": {}}
                    if connection_failures >= 2:
                        check_cancellation()
                        item.update(status="error", code="quantum_unreachable", retryable_delivery_failure=False,
                                    message="Quantum 连续两次无法建立连接，暂缓本篇。")
                    else:
                        stop = perform(item)
                        if (publisher == "Optica Publishing Group" and auth_timeout is None
                                and item.get("code") == "verification_network_error"
                                and not item["metrics"].get("pdf_attempts") and context.pages):
                            # Resume only the original paper, never a form or an in-flight PDF.
                            log.info("Optica｜验证服务连接中断，5 秒后仅复查一次。")
                            for _ in range(10):
                                check_cancellation()
                                context.pages[0].wait_for_timeout(500)
                            item["verification_retry"] = True
                            item["metrics"] = {}
                            stop = perform(item)
                            report["verification_health"] = vars(context).get("_optica_health", {}).get("state", "unknown")
                            if item.get("code") == "verification_network_error":
                                report["verification_health"] = "network"
                        if (publisher == "Quantum" and planned_platform and
                                item.get("code") in ("network_timeout","network_connection_error")
                                and not item["metrics"].get("landing")):
                            connection_failures += 1
                            if connection_failures == 2:
                                log.warning("Quantum｜连续两次无法打开论文页，本轮暂停官网请求。")
                        else:
                            connection_failures = 0
                    record(item)
                    if stop:
                        report["status"] = item["status"]
                        stopped = True
                        break
            report["first_pass_downloaded"] = report["downloaded"]
            if not stopped and connection_failures < 2:
                report["phase"] = "deferred_network_retry"
                for item in report["results"]:
                    if item["status"] == "error" and item["retryable_delivery_failure"]:
                        stop = perform(item, deferred=True)
                        with measure(batch_metrics, "report_write_seconds"):
                            save()
                        if stop:
                            report["status"] = item["status"]
                            stopped = True
                            break
            if not stopped:
                report["status"] = ("needs_action" if any(r["status"] == "needs_action" for r in report["results"])
                                    else "ok" if report["downloaded"] == len(urls) else "partial")
            report["phase"] = "stopped" if stopped else "complete"
            if not page.is_closed():
                with measure(batch_metrics, "page_close_seconds"):
                    page.close()
            close_started = monotonic()
        batch_metrics["browser_close_seconds"] = round(monotonic() - close_started, 6)
        report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        save()
        code = 0 if report["status"] == "ok" else (2 if report["status"] == "needs_action" else 1)
        result = {key: report[key] for key in ("status", "total", "downloaded", "coverage", "elapsed_seconds", "post_auth_seconds")}
        result["report_path"] = str(report_path)
        result["pdf_retries"] = report["pdf_retries"]
        result["network_recovered_articles"] = report["network_recovered_articles"]
        result["deferred_retries"] = report["deferred_retries"]
        result["expired_link_recovered_articles"] = report["expired_link_recovered_articles"]
        result.update(reused_files=report['reused_files'],new_downloads=report['new_downloads'])
        if report.get('retry_not_before_utc') and stopped:
            result['retry_not_before_utc']=report['retry_not_before_utc']
    except (TaskError, OSError, Error) as exc:
        code_name = exc.code if isinstance(exc,TaskError) else ("browser_error" if isinstance(exc,Error) else "local_io_error")
        message = str(exc) if isinstance(exc,TaskError) else ("浏览器初始化或设置操作中断。" if isinstance(exc,Error) else "无法访问本地文件或目录。")
        result = {"status": "error", "code": code_name, "message": message}
        if isinstance(exc, BatchSizeExceeded):
            result.update(max_batch_size=exc.max_batch_size, submitted_count=exc.submitted_count)
        if report.get("total"):
            report.update(status="error", code=code_name, message=message)
            try:
                save()
                result["report_path"] = str(report_path)
            except OSError:
                pass
        code = 1
    except KeyboardInterrupt:
        report["status"] = "cancelled"
        save()
        result = {"status": "error", "code": "cancelled", "report_path": str(report_path)}
        code = 130
    return code, result, report
