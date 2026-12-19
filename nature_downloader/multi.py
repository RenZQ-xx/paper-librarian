"""Two-phase, platform-parallel mixed lists. The school session is browser-owned."""
import csv
import json
import logging
from collections import defaultdict, deque
from itertools import groupby
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit, urlunsplit

from playwright.sync_api import Error

from .article_routes import BATCH_PUBLISHERS, input_doi
from .auth import AuthenticationRequired
from .auth_list import AuthList
from .batch import execute_batch
from .concurrency import DownloadMeter
from .network import GatewayError, PDFNetworkError, network_error
from .batch_policy import BatchSizeExceeded, check_batch_size
from .batch_resume import reusable_items, retry_deadline, publication_info
from .browser import check_optica_health, VerificationNetworkError, AccessStopped, BrowserSessionBusy, BrowserUnavailable, BrowserVerificationRequired, browser_session
from .optica_routes import public_url as optica_url
from .report_io import write_report
from .permissions import Permissions, PUBLIC, profile_for
from .parallel_auth import current_lane, run_parallel
from .resolver import DGB, LEGACY_AAS_DOI, DOI_HOSTS, TaskError, browser_publisher, resolve_input
from .ustc import DEDICATED_LOGIN_URLS, EXTENDED_SHARED, SHARED_BROWSER, SHARED_DELIVERY, SHARED_PUBLISHERS
from .workflow import process_article

log = logging.getLogger(__name__)


def _read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _plan(source):
    catalog = []
    if source.suffix.lower() == ".csv":
        with source.open(encoding="utf-8-sig", newline="") as stream:
            for record in csv.DictReader(stream):
                url = (record.get("url") or record.get("复测输入") or "").strip()
                if not url:
                    raise TaskError("CSV 每行都需要 url 或复测输入列。")
                catalog.append((url, record))
        values = [url for url, _ in catalog]
    else:
        lines = source.read_text(encoding="utf-8-sig").splitlines()
        values = [s.strip() for s in lines if s.strip()]
    if not values:
        raise TaskError("清单为空。")
    # Count each platform before even the legacy AAS resolver can issue a request.
    raw = defaultdict(list)
    resolved = []
    for value in values:
        parts = urlsplit(value)
        if parts.netloc.lower() in DOI_HOSTS and LEGACY_AAS_DOI.fullmatch(parts.path):
            publisher = "IOPscience"
            resolved.append(None)
        else:
            url = resolve_input(value)
            resolved.append(url)
            publisher = browser_publisher(url)
        if publisher not in BATCH_PUBLISHERS:
            raise TaskError("混合清单含未支持的平台。")
        raw[publisher].append(value)
    for publisher, group in raw.items():
        check_batch_size(group, publisher=publisher)
    groups = defaultdict(list)
    for index, value in enumerate(values, 1):
        url = resolved[index - 1] or resolve_input(value)
        publisher = browser_publisher(url)
        if publisher not in BATCH_PUBLISHERS:
            raise TaskError("无法确认出版平台。")
        # Store public article identifiers only, never a login callback or signed URL.
        parts = urlsplit(url)
        if parts.query:
            url = optica_url(url) or urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
            if browser_publisher(url) != publisher:
                raise TaskError("请使用公开论文页或 DOI 链接。")
        item = dict(index=index, url=url, publisher=publisher, status="pending")
        if catalog:
            record = catalog[index - 1][1]
            for field, alias, limit in (("journal", "期刊", 200), ("title", "原文引文", 600), ("ref", "原编号", 24)):
                value = (record.get(field) or record.get(alias) or "").strip()
                if value:
                    item[field] = value[:limit]
        groups[publisher].append(item)
    for publisher, group in groups.items():
        check_batch_size(group, publisher=publisher)
    return groups


class Sessions:
    """At most one foreground instance, shared across compatible platforms."""
    def __init__(self, stack, individual, extend_sso=False):
        self.stack = stack
        self.optica_needed = False
        self.shared = set() if individual else set(SHARED_BROWSER)
        self.direct = not individual
        if extend_sso and not individual:
            self.shared.update(EXTENDED_SHARED)
        self.active = None
        self.context = None

    def get(self, publisher):
        shared = publisher in self.shared
        key = "shared" if shared else publisher
        if self.active != key:
            self.close()
            try:
                options = {"optica_needed": True} if shared and self.optica_needed and publisher != "Optica Publishing Group" else {}
                self.context = self.stack.enter_context(browser_session(publisher=publisher, shared=shared, **options))
            except BrowserUnavailable:
                if not shared:
                    raise
                log.warning("共享配置未能启动，回退到各平台原有的独立配置。")
                self.shared.clear()
                key = publisher
                self.context = self.stack.enter_context(browser_session(publisher=publisher))
            self.active = key
            self.context._paper_multi = True
        self.context._paper_ustc_direct = self.direct and publisher in DEDICATED_LOGIN_URLS
        return self.context

    def close(self):
        self.active = None
        self.context = None
        self.stack.close()


def _signal(root, name):
    try:
        (root / name).unlink()
        return True
    except FileNotFoundError:
        return False


def _check_cancel(root):
    if _signal(root, "cancel.request"):
        raise KeyboardInterrupt


def _throttle(root, previous, interval):
    if previous is None or not interval:
        return
    while (remaining := previous + interval - monotonic()) > 0:
        _check_cancel(root)
        lane = current_lane.get()
        if lane:
            if lane.pool.stopped:
                raise KeyboardInterrupt
            (lane.page or lane.pool.blank).wait_for_timeout(min(remaining, 0.5) * 1000)
        else:
            sleep(min(remaining, 0.5))


def _resolve_legacy_routes(group, root):
    # A 10.1086 DOI alone cannot distinguish the AAS archive from unrelated journals.
    for row in group:
        parts = urlsplit(row["url"])
        if parts.netloc not in DOI_HOSTS or not LEGACY_AAS_DOI.fullmatch(parts.path):
            continue
        _check_cancel(root)
        try:
            url = resolve_input(row["url"])
            if browser_publisher(url) == "IOPscience":
                row["url"] = url
                row["match"] = "已确认旧版论文入口"
                continue
        except (TaskError, ValueError, OSError):
            pass
        row.update(status="error", code="legacy_unconfirmed")


def _group_dir(root, publisher, part=1):
    # publisher is a fixed name admitted by BATCH_PUBLISHERS.
    base = root / "platforms" / publisher
    return base if part == 1 else base / f"part-{part:03d}"


def _parts(group):
    for _, rows in groupby(group, key=lambda r: r.get("part", 1)):
        yield list(rows)


def _check_prior(root, publisher, group, resume, previous):
    folder = _group_dir(root, publisher, group[0].get("part", 1))
    prior = _read(folder / "batch-results.json")
    if prior.get("publisher") != publisher:
        prior = {}
    if resume:
        reuse = reusable_items(prior, [r["url"] for r in group], folder)
        for index, record in reuse.items():
            group[index - 1].update(status="ok", reused=True, path=record["path"], **publication_info(record["metrics"]))
    deadlines = [retry_deadline(prior), retry_deadline(previous)]
    for deadline in sorted((d for d in deadlines if d), reverse=True):
        if deadline and deadline > datetime.now(timezone.utc):
            for item in group:
                if item["status"] != "ok":
                    item.update(status="error", code="rate_limited",
                                retry_not_before_utc=deadline.isoformat())
            return


def _preflight(ctx, root, item, timeout, center=None, *, confirm_institution=False, reauthenticate=False):
    requested = False
    lane = current_lane.get()
    def selected():
        return lane is None or lane.pool.selected is lane

    def controls():
        nonlocal requested
        _check_cancel(root)
        action = lane.consume() if lane else center.consume() if center else None
        if action == "resume":
            requested = True
        if action == "skip" or (selected() and _signal(root, "defer.request")):
            item["skipped"] = True
            raise AuthenticationRequired("已按要求将本平台移至待处理清单。")

    def resume():
        nonlocal requested
        controls()
        value, requested = requested, False
        return (selected() and _signal(root, "resume-auth.request")) or value

    metrics = {}
    if lane:
        lane.control = controls
    else:
        ctx._paper_preflight_control = controls
    try:
        if item["publisher"] == "Optica Publishing Group":
            health = vars(ctx).get("_optica_health")
            if health:
                item["verification_route"] = health["route"]
                try:
                    try:
                        check_optica_health(ctx)
                    except VerificationNetworkError:
                        controls()
                        ctx.pages[0].wait_for_timeout(1500)
                        controls()
                        check_optica_health(ctx, refresh=True)
                finally:
                    item["verification_health"] = health["state"]
        if lane:
            lane.open(reauthenticate)
        process_article(ctx, item["url"], root, resume, timeout, metrics=metrics, check_only=True,
                        page=lane.page if lane else None,
                        confirm_institution=confirm_institution, reauthenticate=reauthenticate,
                        **({"defer_login": True} if item.get("external_sample") else {}),
                        expected_doi=None if item["publisher"] == "APS" else input_doi(item["url"]))
        controls()
        item.update(status="ready", checked=True)
    finally:
        if lane:
            lane.control = None
        else:
            ctx._paper_preflight_control = None
        item["auth_seconds"] = metrics.get("auth_seconds", 0)
        item.update(publication_info(metrics))
        for field in ("navigation_seconds", "inspection_seconds", "optica_cookie_rejections", "required_login"):
            if field in metrics:
                item[field] = metrics[field]
        if "institution_confirmed" in metrics:
            item["institution_confirmed"] = metrics["institution_confirmed"]
        for key in ("journal", "title", "access_kind"):
            if metrics.get(key) and not item.get(key):
                item[key] = metrics[key]


def _preflight_retry(item, exc, event):
    """Only retry transient article reads. Never replay a login or challenge."""
    if (item.get("external_sample") or item.get("preflight_retry") or
            event not in (None, "checking", "inspecting") or
            any(item.get(k) for k in ("skipped", "login_requested", "school_login", "consent",
                                       "terms", "verification_passed", "required_login"))):
        return None
    if isinstance(exc, Error):
        exc = network_error(exc)
    if isinstance(exc, (PDFNetworkError, GatewayError)) and exc.retryable:
        return exc.code
    return None


def _failed(item, exc):
    action = isinstance(exc, (AuthenticationRequired, BrowserVerificationRequired))
    code = exc.code if isinstance(exc, TaskError) else "browser_error"
    item.update(status="needs_action" if action else "error", code=code)
    if isinstance(getattr(exc, "http_status", None), int):
        item["http_status"] = exc.http_status
    if hasattr(exc, "ieee_stage"):
        item["ieee_stage"] = exc.ieee_stage
    seconds = getattr(exc, "retry_after_seconds", None)
    if seconds is not None:
        item["retry_not_before_utc"] = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()
    if item.get("external_sample"):
        log.info("固定样本｜%s，%s", item["publisher"], code)
    else:
        log.warning("平台｜%s 第 %d 条，%s", item["publisher"], item["index"], code)


def _block(items, reason):
    for row in items:
        if row["status"] in {"pending", "ready"}:
            row.update(status=reason["status"], code=reason.get("code", "platform_stopped"))
            if reason.get("external_sample"):
                row["blocked_by_sample"] = True
                if reason.get("retry_not_before_utc"):
                    row["retry_not_before_utc"] = reason["retry_not_before_utc"]
            else:
                row["stopped_by"] = reason["index"]
            if reason.get("skipped"):
                row["skipped"] = True


def _download(ctx, root, publisher, group, timeout, interval, dashboard, *, notify=None, cancel=None):
    # Keep verified resume entries in the child report across repeated partial runs.
    selected = [r for r in group if r["status"] in {"ok", "ready"} and not r.get("fallback_url")]

    def on_article(index, status):
        row = selected[index - 1]
        meter = getattr(dashboard, "meter", None)
        if meter:
            meter.article(publisher, row["index"], status)
            if notify is None:
                dashboard.report["downloads"] = {publisher: row["index"]} if status is None else {}
                meter.publish(dashboard.report)
        if notify is not None:
            notify(row["index"], status)
        elif status is None:
            dashboard.watch(ctx, row)
        else:
            dashboard.done(ctx, row, status)

    sample = None
    if publisher == "Springer Nature Link" and dashboard.center:
        probe = dashboard.report.get("probes", {}).get(publisher, {})
        if probe.get("access_kind") == "available":
            sample = probe["url"]
        else:
            sample = next((r["url"] for r in group if r.get("checked") and
                           r.get("access_kind") == "available"), None)
    code, summary, report = execute_batch(
        [r["url"] for r in selected], _group_dir(root, publisher, group[0].get("part", 1)), timeout,
        resume=any(r.get("reused") for r in selected), min_article_interval=interval,
        context=ctx, control_dir=root, on_article=on_article,
        **({"subscription_sample": sample} if sample else {}),
        planned_platform=publisher if dashboard.manifest else None, cancel_check=cancel,
    )
    for result in report["results"]:
        row = selected[result["index"] - 1]
        row.update({k: result[k] for k in ("status", "code", "path", "http_status", "subscription_probe", "ieee_streak") if k in result})
        if publisher == "IEEE Xplore":
            for field in ("ieee_stage", "ieee_denial", "retry_after_seconds"):
                if field in result:
                    row[field] = result[field]
            if "ieee_reader" in result.get("metrics", {}):
                row["ieee_reader"] = result["metrics"]["ieee_reader"]
        row.update(publication_info(result.get("metrics", {})))
        if result.get("index") == report.get("stop_index"):
            row["pause_reason"] = report["stop_reason"]
        if result.get("metrics", {}).get("ieee_controls"):
            row["ieee_controls"] = result["metrics"]["ieee_controls"]
        if result.get("reason") == "ip_download_timeout":
            row["restriction_reason"] = result["reason"]
        if result.get("verification_retry"):
            row["delivery_retry"] = "verification_network_error"
        if result.get("deferred_retries"):
            row["delivery_retry"] = result["attempts"][0].get("code", "download_failed")
        if (result.get("code") == "rate_limited" or result.get("ieee_stage")) and report.get("retry_not_before_utc"):
            row["retry_not_before_utc"] = report["retry_not_before_utc"]
        if dashboard.center and result.get("code") not in {"accepted_no_pdf", "arxiv_withdrawn"}:
            kind = result.get("metrics", {}).get("access_kind")
            if kind:
                row["access_kind"] = kind
            if result.get("metrics", {}).get("required_login"):
                row["required_login"] = True
            dashboard.center.remember(row)
    if code == 130:
        raise KeyboardInterrupt
    if report.get("verification_health"):
        dashboard.report["optica_service"] = {k: report[k] for k in ("verification_health","verification_route") if k in report}
    failures = [selected[x["index"] - 1] for x in reversed(report["results"])
                if x["status"] in {"needs_action", "error"} and x.get("code") != "article_entitlement"]
    stop = next((r for r in failures if r["status"] == "needs_action" or
                 r.get("code") in {"access_denied","rate_limited"}), failures[0] if failures else None)
    if report.get("stop_index"):
        # Results are sorted by input, not by completion time. Preserve the actual
        # trigger even when several in-flight IEEE responses were denied.
        trigger = selected[report["stop_index"] - 1]
        if (trigger.get("code") in {"access_denied", "rate_limited"}
                or not any(r.get("code") in {"access_denied", "rate_limited"} for r in failures)):
            stop = trigger
    for row in selected:
        if row["status"] == "ready":
            row.update(status="needs_action" if code == 2 else "error",
                       code=summary.get("code", "platform_stopped"))
            if stop:
                row["stopped_by"] = stop["index"]
    if stop and (stop["status"] == "needs_action" or report.get("status") == "error"
                 or stop.get("code") in {"access_denied", "rate_limited"}):
        return stop


def _parallel_delivery(groups, sessions, dashboard, root, last, interval, workers, save, tail_parallel, ieee_tail_pages, aps_pages):
    from contextlib import nullcontext
    from .parallel_download import schedule
    candidates = {pub:[dict(r) for r in group] for pub,group in groups.items()
                  if any(r["status"] == "ready" for r in group)}
    if workers <= 1 or not candidates:
        return False
    if len(candidates) == 1:
        pub = next(iter(candidates))
        cap = {"APS": aps_pages, "IEEE Xplore": ieee_tail_pages}.get(pub, 1)
        if (not tail_parallel or interval or pub not in sessions.shared or cap < 2
                or sum(r["status"] == "ready" for r in candidates[pub]) < 3):
            return False
    # Longer queues start first. Public/dedicated profiles can overlap school tabs.
    order = sorted(candidates, key=lambda p:-sum(r["status"]=="ready" for r in candidates[p]))
    shared = set(sessions.shared).intersection(order)
    common = None
    if shared:
        try:
            common = sessions.get(next(pub for pub in order if pub in shared))
        except BrowserUnavailable:
            return False
        if not sessions.shared:
            return False
    else:
        sessions.close()
    report = dashboard.report
    running = {}  # publisher -> list of live task indices
    def deliver(pub, context, notify, stopped):
        group = candidates[pub]
        def check():
            if stopped.is_set():
                raise KeyboardInterrupt
        try:
            if any(r["profile"] != profile_for(pub, shared) for r in group if r["status"]=="ready"):
                raise AuthenticationRequired("浏览器配置发生变化，需要重新确认。")
            session = nullcontext(context) if context is not None else browser_session(publisher=pub)
            with session as ctx:
                ctx._paper_multi = True
                for part in _parts(group):
                    if not any(r["status"]=="ready" for r in part):
                        continue
                    check()
                    if interval and pub in last:
                        while (delay := last[pub]+interval-monotonic())>0:
                            check()
                            ctx.pages[0].wait_for_timeout(1000*min(.25,delay))
                    stop = _download(ctx,root,pub,part,None,interval,dashboard,notify=notify,cancel=check)
                    if stop:
                        _block(group,stop)
                        break
                    last[pub] = monotonic()
        except (TaskError, Error, OSError) as exc:
            if context is None and isinstance(exc, BrowserSessionBusy):
                # No profile opened. Leave the rows ready until the shared
                # browser and all other workers have released their seats.
                notify("queued_profile", None)
                return
            failed = next((r for r in group if r["status"]=="ready"),None)
            if failed:
                _failed(failed,exc)
                _block(group,failed)

    def update(pub, idx, status):
        if pub is None:
            report["downloads"] = {
                (pub if n == 1 else f"{pub} · {n}"): i
                for pub, indices in running.items() for n, i in enumerate(indices, 1)
            }
            report["peak_downloads"] = max(report.get("peak_downloads",0),len(report["downloads"]))
            if running:
                first = next(iter(running))
                report.update(current_platform=first,current_index=running[first][0])
            else:
                report.pop("current_platform",None)
                report.pop("current_index",None)
            save()
        elif idx == "queued_profile":
            dashboard.meter.queued(pub)
            report.setdefault("queued_profiles", []).append(pub)
            log.info("等待浏览器席位｜%s 将在并行下载结束后自动接续。", pub)
        elif idx == "finished":
            running.pop(pub,None)
            for original, result in zip(groups[pub], candidates[pub]):
                original.update(result)
                dashboard.delivered.pop(original["index"],None)
        elif status is None:
            live = running.setdefault(pub, [])
            live.append(idx)
            if len(live) > 1:
                report.setdefault("tail_parallel", {}).setdefault(pub, idx)
            dashboard.delivered.pop(idx,None)
        else:
            live = running.get(pub, [])
            if idx in live:
                live.remove(idx)
            if not live:
                running.pop(pub,None)
            dashboard.delivered[idx] = status

    report.update(phase="downloading",download_limit=min(14,workers),downloads={},tail_enabled=tail_parallel and not interval)
    if report["tail_enabled"]:
        report["adaptive_caps"] = {pub: min(14, workers, cap)
                                   for pub, cap in (("APS", aps_pages), ("IEEE Xplore", ieee_tail_pages))
                                   if pub in shared}
    save()
    try:
        return schedule(order, shared, common, workers, deliver, update, lambda:_check_cancel(root),
                        tail_parallel=report['tail_enabled'], ieee_tail_pages=ieee_tail_pages, aps_pages=aps_pages)
    finally:
        report.pop("downloads",None)


def run_multi(source, output_dir, timeout, *, platform_auth=False, center=None, force=False, **kwargs):
    if not platform_auth:
        return _run_multi(source, output_dir, timeout, **kwargs)
    if center is None:
        center = Permissions()
        center.seed_catalog(center.downloads)
    try:
        with center.task():
            return _run_multi(source, output_dir, timeout, center=center, force=force, **kwargs)
    except TaskError as exc:
        print(json.dumps(dict(status="error", code=exc.code, message=str(exc))), flush=True)
        return 1


def _admit(group, gate):
    for row in group:
        if row["status"] == "pending":
            row.update(status="ready", gate=gate)


def _run_multi(source: Path, output_dir: Path, timeout: float | None, *, resume=False,
              preflight_only=False, individual=False, finish_auth=False, interval=0,
              extend_sso=False, open_auth_list=False, center=None, force=False, reauthenticate=False,
              auth_workers=14, sso_workers=1, planned=False, lookup=False, lookup_titles=False, download_workers=1, quantum_arxiv=False, tail_parallel=True, ieee_tail_pages=14, aps_pages=14) -> int:
    root = output_dir.resolve()
    report_path = root / "multi-results.json"
    report = dict(phase="preflight", status="running", results=[], cooldowns={},
                  started_at_utc=datetime.now(timezone.utc).isoformat(),
                  preflight_only=preflight_only, finish_auth=finish_auth)
    rows = report["results"]
    dashboard = AuthList(root, report, open_auth_list)

    dashboard.center = center
    report["platform_auth"] = bool(center)
    report["auth_mode"] = "reauth" if reauthenticate else "check" if timeout is None else "smart"

    def save():
        if getattr(dashboard, "meter", None):
            final = report["status"] != "running"
            dashboard.meter.publish(report, final=final)
            if final:
                report.pop("downloads", None)
        report.update(total=len(rows), downloaded=sum(r["status"] == "ok" for r in rows),
                      withdrawn=[r["index"] for r in rows if r.get("code") == "arxiv_withdrawn"],
                      historical=[r["index"] for r in rows if r.get("version") == "arxiv_history" and r["status"] == "ok"],
                      ready=sum(r["status"] == "ready" for r in rows),
                      preflight_retries=[r["index"] for r in rows if r.get("preflight_retry")],
                      delivery_retries=[r["index"] for r in rows if r.get("delivery_retry")],
                      deferred=[r["index"] for r in rows if r["status"] == "needs_action"],
                      failed=[r["index"] for r in rows if r["status"] == "error"])
        for row in rows:
            if row.get("retry_not_before_utc"):
                report["cooldowns"][row["publisher"]] = row["retry_not_before_utc"]
        report["unattempted"] = [r["index"] for r in rows if r.get("stopped_by") or
                                 r.get("blocked_by_sample") or r.get("code") == "platform_stopped"]
        write_report(report_path, report)
        dashboard.publish()

    def progress(phase, item):
        report.update(phase=phase, current_platform=item["publisher"], current_index=item["index"])
        save()

    try:
        if planned:
            from .jobs import prepare as prepare_job, groups_for
            manifest = prepare_job(source, root, center, resume=resume, lookup=lookup, lookup_titles=lookup_titles)
            dashboard.manifest = manifest
            groups = groups_for(manifest)
            report.update(task_dir=str(root), input_total=manifest["total"],
                          held=[r["index"] for r in manifest["results"] if r["status"] == "held"],
                          duplicates=[r["index"] for r in manifest["results"] if r["status"] == "duplicate"])
        else:
            groups = _plan(source)
        if reauthenticate and (not center or not preflight_only or not timeout or individual
                               or not set(groups).issubset(SHARED_PUBLISHERS)):
            raise TaskError("统一重新认证仅支持科大共享平台的交互式预检。")
        rows.extend(sorted((r for g in groups.values() for r in g), key=lambda r: r["index"]))
        root.mkdir(parents=True, exist_ok=True)
        previous = _read(report_path).get("cooldowns", {})
        if isinstance(previous, dict):
            report["cooldowns"].update(previous)
        if planned and "IOPscience" in groups:
            save()
            _resolve_legacy_routes(groups["IOPscience"], root)
        for pub, group in groups.items():
            for part in _parts(group):
                _check_prior(root, pub, part, resume,
                             {"retry_not_before_utc": report["cooldowns"].get(pub)})
            limited = next((r for r in group if r.get("code") == "rate_limited"), None)
            if limited:
                _block(group, limited)
        if quantum_arxiv and resume and "Quantum" in groups:
            from .quantum_recovery import restore
            restore(groups["Quantum"],root)
        with ExitStack() as stack:
            sessions = Sessions(stack, individual, extend_sso)
            sessions.optica_needed = any(r["status"] == "pending" for r in groups.get("Optica Publishing Group", []))
            if center:
                for row in rows:
                    row["profile"] = profile_for(row["publisher"], sessions.shared)
            save()
            # Dedicated first, so a shared login remains open into delivery.
            order = sorted(groups, key=lambda p: p in sessions.shared)
            last = {}
            def prepare(pub):
                group = groups[pub]
                if center:
                    profile = profile_for(pub, sessions.shared)
                    for row in group:
                        row["profile"] = profile
                    deadline = center.observation(pub, profile)["deadline"]
                    if pub in SHARED_DELIVERY:
                        # A server deadline survives the change of default browser.
                        # Never copy the other profile's identity or access evidence.
                        other = "individual" if profile == "shared" else "shared"
                        deadline = max(deadline, center.observation(pub, other)["deadline"])
                    if deadline > datetime.now(timezone.utc).timestamp():
                        for row in group:
                            if row["status"] == "pending":
                                row.update(status="error", code="rate_limited",
                                           retry_not_before_utc=datetime.fromtimestamp(
                                               deadline, timezone.utc).isoformat())
                    elif not force and not reauthenticate and pub in PUBLIC:
                        _admit(group, "public")
                        log.info("平台放行｜%s · 公开平台", pub)
                    # De Gruyter can require a fresh browser challenge even for open articles.
                    elif not force and not reauthenticate and pub != DGB:
                        opened = center.known_open(pub)
                        for row in group:
                            if row["status"] == "pending" and row["url"] in opened:
                                row.update(status="ready", gate="open")
                    save()

            def check_platform(pub):
                lane = current_lane.get()
                group = groups[pub]
                candidates = center.representatives(group) if center else group
                if center and not force and not reauthenticate and any(r["status"] == "pending" for r in group):
                    fixed = center.fixed_sample(pub)
                    if fixed and pub != DGB:
                        def matches_sample(row):
                            url, sample = row["url"], fixed["url"]
                            return url == sample or (url.startswith("https://doi.org/") and
                                                     url.casefold() == sample.casefold())
                        match = next((r for r in group if matches_sample(r)), None)
                        if match and match["status"] == "pending":
                            candidates.remove(match)
                            candidates.insert(0, match)
                        elif match is None:
                            probe = dict(index=None, publisher=pub, profile=group[0]["profile"],
                                         journal=fixed["journal"], url=fixed["url"],
                                         status="pending", external_sample=True)
                            report.setdefault("probes", {})[pub] = probe
                            candidates.insert(0, probe)
                pending_checks = deque(candidates)
                while pending_checks:
                    item = pending_checks.popleft()
                    if item["status"] != "pending":
                        continue
                    _check_cancel(root)
                    if lane is None:
                        progress("preflight", item)
                    external = item.get("external_sample")
                    if external:
                        log.info("集中认证｜%s · 复核清单外的固定样本，不下载。", pub)
                    else:
                        log.info("集中认证｜%s · 清单第 %d 条", pub, item["index"])
                    try:
                        ctx = lane.pool.ctx if lane else sessions.get(pub)
                        for row in group:
                            row["profile"] = profile_for(pub, sessions.shared)
                        item["profile"] = group[0]["profile"]
                        _throttle(root, last.get(pub), interval)
                        _check_cancel(root)
                        last[pub] = monotonic()
                        if lane:
                            lane.begin(item)
                        else:
                            dashboard.watch(ctx, item)
                        retry = None
                        try:
                            _preflight(ctx, root, item, timeout, center,
                                       confirm_institution=preflight_only and force, reauthenticate=reauthenticate)
                        except (TaskError, Error) as exc:
                            event = lane.event if lane else dashboard.event
                            if center and not reauthenticate:
                                retry = _preflight_retry(item, exc, event)
                            if not retry:
                                if lane:
                                    item["failure_stage"] = lane.event
                                    item["failure_type"] = type(exc).__name__
                                raise
                        finally:
                            if lane:
                                lane.finish()
                            else:
                                dashboard.done(ctx, item)
                        if retry:
                            item["preflight_retry"] = retry
                            for key in ("access_kind", "institution_confirmed", "login_confirmed"):
                                item.pop(key, None)
                            if lane:
                                lane.close()
                            log.info("预检补试｜%s 第 %d 条，%s，重新打开论文页一次。", pub, item["index"], retry)
                            pending_checks.appendleft(item)
                            save()
                            continue
                        if center:
                            center.remember(item)
                            # Only live, non-open evidence admits other pending articles.
                            if item.get("access_kind") == "available" and pub != DGB:
                                _admit(group, "sample" if external else "platform")
                            elif item.get("access_kind") == "open":
                                log.info("仅本篇开放｜%s 不作为平台订阅凭据。", pub)
                    except (TaskError, Error) as exc:
                        _failed(item, exc)
                        if external:
                            center.remember(item)
                            if (not item.get("skipped") and not isinstance(exc, (AccessStopped, BrowserUnavailable, Error))
                                    and item["code"] in {"authentication_required", "unsupported_url",
                                                         "accepted_no_pdf", "page_not_ready", "download_failed",
                                                         "network_timeout", "network_connection_error"}):
                                log.info("固定样本未确认权限｜%s 改查本批论文。", pub)
                                save()
                                continue
                            _block(group if isinstance(exc, (AccessStopped, VerificationNetworkError)) else
                                   [r for r in group if r["status"] == "pending"], item)
                            save()
                            break
                        if (pub == DGB and isinstance(exc, AuthenticationRequired)
                                and not item.get("skipped")):
                            # A subscription prompt does not restrict the other open articles.
                            save()
                            continue
                        if item["code"] in {"accepted_no_pdf", "arxiv_withdrawn"}:
                            # An accepted paper does not indicate loss of platform access.
                            save()
                            continue
                        if center:
                            center.remember(item)
                        if isinstance(exc, (AccessStopped, AuthenticationRequired, BrowserUnavailable, Error)):
                            # A real denial stops the whole platform, even previously ready items.
                            blocked = group if isinstance(exc, AccessStopped) else [
                                r for r in group if r["status"] == "pending"]
                            _block(blocked, item)
                            if isinstance(exc, Error) and lane is None:
                                sessions.close()
                            break
                        if center:
                            # Only a broken article route merits a second representative.
                            if not reauthenticate and item["code"] == "unsupported_url" and sum(
                                    r.get("code") == "unsupported_url" for r in group) == 1:
                                continue
                            _block(group, item)
                            break
                    save()

            shared_pending = []
            for pub in order:
                prepare(pub)
                if center and auth_workers > 1 and pub in sessions.shared:
                    if any(r["status"] == "pending" for r in groups[pub]):
                        shared_pending.append(pub)
                else:
                    check_platform(pub)
            parallel = False
            if len(shared_pending) > 1:
                _check_cancel(root)
                try:
                    ctx = sessions.get(shared_pending[0])
                except BrowserUnavailable:
                    log.warning("共享会话未启动，改用逐平台检查。")
                else:
                    if sessions.shared:
                        parallel = run_parallel(ctx, shared_pending, check_platform, dashboard, save,
                                                lambda: _check_cancel(root), auth_workers,
                                                sso_workers if reauthenticate and preflight_only else 1)
            if not parallel:
                for pub in shared_pending:
                    check_platform(pub)
            report.pop("current_index", None)
            report.pop("current_platform", None)
            report["preflight_finished_at_utc"] = datetime.now(timezone.utc).isoformat()
            report["unattended_download"] = not (preflight_only or finish_auth)
            report["phase"] = "preflight_complete"
            save()
            log.info("集中认证结束｜%d 篇就绪，%d 篇已保存，%d 篇待认证，%d 篇失败。",
                     report["ready"], report["downloaded"], len(report["deferred"]), len(report["failed"]))
            if not preflight_only:
                if finish_auth:
                    log.info("补充认证｜交付 PDF 时允许人工等待。")
                else:
                    log.info("可离开｜开始无人值守下载，新增认证请求将在结束时统一列出。")
                if any(r["status"] == "ready" for r in rows):
                    limit = max(1, min(14, download_workers)) if planned and not finish_auth else 1
                    dashboard.meter = DownloadMeter(limit)
                if planned and not finish_auth:
                    _parallel_delivery(groups,sessions,dashboard,root,last,interval,download_workers,save,tail_parallel,ieee_tail_pages,aps_pages)
                # Only ready rows remain eligible, including profiles queued
                # for a seat. Never rerun a completed or blocked delivery.
                for pub in sorted(groups,key=lambda p:p not in sessions.shared):
                    group = groups[pub]
                    ready = [r for r in group if r["status"] == "ready"]
                    if not ready:
                        continue
                    _check_cancel(root)
                    dashboard.meter.resume(pub)
                    progress("downloading", ready[0])
                    try:
                        ctx = sessions.get(pub)
                        if center and any(r["profile"] != profile_for(pub, sessions.shared) for r in ready):
                            raise AuthenticationRequired("浏览器配置发生变化，需要重新确认。")
                        _throttle(root, last.get(pub), interval)
                        _check_cancel(root)
                        for part in _parts(group):
                            pending = next((r for r in part if r["status"] == "ready"), None)
                            if not pending:
                                continue
                            _check_cancel(root)
                            if pending is not ready[0]:
                                _throttle(root, last.get(pub), interval)
                                progress("downloading", pending)
                            stop = _download(ctx, root, pub, part, timeout if finish_auth else None, interval, dashboard)
                            save()
                            if stop:
                                _block(group, stop)
                                break
                            last[pub] = monotonic()
                    except (TaskError, Error) as exc:
                        failed = next((r for r in ready if r["status"] == "ready"), None)
                        if failed:
                            _failed(failed, exc)
                            _block(ready, failed)
                        sessions.close()
                    save()
                if quantum_arxiv and "Quantum" in groups and not any(
                        r["status"] in ("needs_action","error") for r in groups.get("arXiv",[])):
                    from .quantum_recovery import recover
                    recover(groups["Quantum"],root,sessions,dashboard,save,lambda:_check_cancel(root),interval)
                report["author_copies"] = [r["index"] for r in rows if r.get("fallback_url")]
        status = "needs_action" if report["deferred"] else ("partial" if report["failed"] or report.get("held") else "ok")
        code = {"ok": 0, "partial": 1, "needs_action": 2}[status]
        report.update(phase="complete", status=status)
    except KeyboardInterrupt:
        report.update(status="cancelled", phase="stopped")
        code = 130
    except (TaskError, ValueError, Error, OSError) as exc:
        if (rows or dashboard.manifest) and root.is_dir():
            report.update(status="error", phase="stopped")
            try:
                save()
            except OSError:
                log.exception("无法保存停止状态")
        result = dict(status="error", code=exc.code if isinstance(exc, TaskError) else "multi_error",
                      message=str(exc) if isinstance(exc, TaskError) else "请检查清单、浏览器和输出目录。")
        if isinstance(exc, BatchSizeExceeded):
            result.update(max_batch_size=exc.max_batch_size, submitted_count=exc.submitted_count)
        print(json.dumps(result), flush=True)
        return 1
    report.pop("current_platform", None)
    report.pop("current_index", None)
    report["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
    save()
    result = {k: report[k] for k in ("status", "total", "downloaded", "ready", "deferred", "failed")}
    result["unattempted"] = report["unattempted"]
    result["entitlement_review"] = [r["index"] for r in rows if r.get("code") == "article_entitlement"]
    result["report_path"] = str(report_path)
    for key in ("withdrawn", "historical"):
        if report.get(key):
            result[key] = report[key]
    if planned:
        result.update(author_copies=report.get("author_copies",[]),input_total=report["input_total"], held=report["held"], duplicates=report["duplicates"],
                      task_path=str(root / "task.json"))
    if dashboard.available:
        result["auth_list_path"] = str(dashboard.path)
    if result["unattempted"]:
        log.info("随平台暂停｜%d 篇未尝试。", len(result["unattempted"]))
    if result["entitlement_review"]:
        log.info("单篇权益待核实｜平台样本可访问，清单序号 %s", result["entitlement_review"])
    manual = sorted(set(report["deferred"]) - set(result["unattempted"]) - set(result["entitlement_review"]))
    if manual:
        log.info("集中补办｜以下清单序号需要人工处理：%s", manual)
    print(json.dumps(result), flush=True)
    return code
