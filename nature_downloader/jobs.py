"""Persistent batch plans and desktop progress. No browser or Qt dependency."""
from collections import Counter, defaultdict
import csv
import hashlib
import json
import logging
from pathlib import Path

from .planner import REASONS, ROUTES, local_catalog, plan, route
from .report_io import write_report
from .resolver import TaskError


STATES = {"pending":"待处理", "ready":"待下载", "running":"下载中", "checking":"认证中",
          "ok":"已下载", "held":"已搁置", "duplicate":"重复", "needs_action":"待补办", "error":"失败"}
REASONS = {**REASONS, "ieee_controls_missing":"IEEE 未显示阅读器或权限提示",
           "ieee_access_unknown":"IEEE 页面权限信号不足",
           "ieee_reader_failure":"IEEE 阅读器未交付对应 PDF", "article_entitlement":"订阅样本可访问，本篇权益待核实", "mdpi_precondition":"MDPI 下载前置条件未满足（HTTP 428），请复查", "accepted_no_pdf":"已接收，当前页面未提供正式 PDF", "verification_network_error":"验证服务连接失败，可稍后重试", "quantum_unreachable":"Quantum 连续连接失败，暂缓访问", "pdf_control_blocked":"页面遮挡了 PDF 按钮", "legacy_unconfirmed":"旧版 DOI 未确认指向 IOPscience", "rate_limited":"平台限流", "access_denied":"平台拒绝访问",
           "pdf_response_timeout":"阅读器等待 PDF 超时", "gateway_error":"出版社网页网关暂时异常",
           "browser_verification_required":"需网站验证", "authentication_required":"需机构登录",
           "browser_error":"浏览器交互中断", "unsupported_url":"未识别论文入口",
           "network_timeout":"连接超时", "download_failed":"未取得文件", "platform_stopped":"平台已暂停"}


def explanation(row):
    retries = []
    if row.get("preflight_retry"):
        retries.append("预检补试")
    if row.get("delivery_retry"):
        retries.append("下载补试")
    return " · ".join(filter(None, [*retries, _reason(row)]))


def _reason(row):
    if row.get("identifier_reason"):
        return row["identifier_reason"]
    if row.get("code") == "arxiv_withdrawn":
        version = row.get("withdrawn_version", "")
        previous = row.get("history_url", "").rsplit("/", 1)[-1]
        return f"arXiv {version} 已撤回" + (f" · 可另查 {previous}" if previous else "")
    if row.get("status") == "ok" and row.get("version") == "arxiv_history":
        return f"历史版 {row['arxiv_version']} · 新版已撤回"
    if row.get("status") == "ok" and row.get("version") == "published":
        source = {"caltech_authors": "CaltechAUTHORS", "pubmed_central": "PubMed Central",
                  "royal_society": "Royal Society"}.get(row.get("source"), row.get("source") or "期刊")
        return f"{source} · 正式版"
    if row.get("fallback_url") and row["status"] == "ok":
        return "arXiv 作者版 · 已核对期刊 DOI"
    if row.get("code") == "identifier_conflict":
        return f"与清单第 {row['conflict_with']} 条入口相同，组内题名不一致。请核对标识符后重新导入"
    if row.get("duplicate_of"):
        return f"同清单第 {row['duplicate_of']} 条，仅下载一次"
    if row.get("skipped"):
        return "本次跳过"
    if row.get("blocked_by_sample"):
        return "样本复查未通过，本篇未尝试"
    if row.get("stopped_by"):
        return f"第 {row['stopped_by']} 条触发平台暂停，本篇未尝试"
    if row.get("code") == "ieee_reader_paused":
        return "IEEE 已暂停，论文页已打开，未启动阅读器"
    if row.get("ieee_stage") and row.get("http_status"):
        stage = "阅读器" if row["ieee_stage"] == "reader" else "论文页"
        reason = "限流" if row["code"] == "rate_limited" else "拒绝访问"
        note = f"{stage}{reason} HTTP {row['http_status']}"
        if row.get("pause_reason"):
            note += " · 触发暂停"
        if row.get("ieee_denial", {}).get("hint") == "frequency":
            note += " · 响应提示请求过密"
        if row.get("retry_after_seconds") is not None:
            note += f" · 服务器要求等待 {row['retry_after_seconds']} 秒"
        return note
    if row.get("restriction_reason") == "ip_download_timeout":
        return "Optica 明确提示当前 IP 因高用量暂停下载"
    if row.get("pause_reason") == "delivery_anomalies":
        return "连续三次交付异常，暂停后续请求"
    if row.get("pause_reason") == "ieee_anomalies":
        return "IEEE 连续三次异常，暂停后续请求"
    if row.get("ieee_streak") == 2:
        return "IEEE 连续两次异常，已限制为单页"
    if row.get("code"):
        return REASONS.get(row["code"], row["code"])
    if row.get("reused"):
        return "已复用核验通过的文件"
    if row.get("gate") in {"open", "sample"}:
        return "已知开放文章" if row["gate"] == "open" else "固定样本已复核"
    if row.get("match"):
        return row["match"] + (" · 预印本" if row["publisher"] == "arXiv" else "")
    return {"public":"公开入口", "cached":"沿用近期权限", "platform":"平台已放行"}.get(row.get("gate"), "")


def paused(row):
    return bool(row.get("stopped_by") or row.get("blocked_by_sample") or row.get("code") == "platform_stopped")


def status_label(row, status):
    if paused(row):
        return "未尝试"
    if row.get("code") == "article_entitlement":
        return "权益待核实"
    if row.get("code") == "identifier_conflict":
        return "入口冲突"
    if row.get("code") == "arxiv_withdrawn":
        return "已撤回"
    return STATES.get(status, status)


def version_label(row):
    if row.get("code") == "arxiv_withdrawn":
        return "已撤回"
    if row.get("version") == "arxiv_history":
        return "历史版 " + row["arxiv_version"] + "（新版已撤回）"
    if row.get("version") == "published" and row.get("status") == "ok":
        return "期刊正式版"
    return "arXiv 作者版" if row.get("fallback_url") else "预印本" if row["publisher"] == "arXiv" else ""


def write_csv(path, data):
    """Readable companion to the canonical JSON. Never overwrite a sheet in use."""
    def safe(value):
        if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + value
        return value

    tmp = path.with_suffix(".csv.part")
    try:
        with tmp.open("w", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out)
            writer.writerow(("清单序号","原编号","题名","期刊","平台","入口类别","子批次","状态",
                             "说明","版本","论文链接","原始索引","文件路径","作者版入口","正式版来源","可查历史版",
                             "补全来源","候选入口","补全前入口","来源 PDF 页码","引文","第一作者","年份","卷号","起始页"))
            for row in data["results"]:
                writer.writerow(map(safe, (row["index"], row["ref"], row["title"], row["journal"],
                    row["publisher"], ROUTES[row["route"]], row.get("part",""),
                    status_label(row, row["status"]), explanation(row),
                    version_label(row), row["url"], row.get("index_url",""), row.get("path",""),
                    row.get("fallback_url",""),row.get("source_url",""),row.get("history_url",""),
                    row.get("identifier_source",""),row.get("candidate_url",""),row.get("original_url",""),
                    row.get("reference_page",""),row.get("citation",""),row.get("author",""),
                    row.get("year",""),row.get("volume",""),row.get("page",""))))
        tmp.replace(path)
    except OSError:
        logging.getLogger(__name__).warning("无法更新 %s，完整记录请查看任务 JSON。", path)


def _register(home, root):
    directory = home / "tasks"
    directory.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(root).casefold().encode()).hexdigest()[:24]
    write_report(directory / (key + ".json"), {"directory": str(root)})


def history(home):
    directory = home / "tasks"
    for path in sorted(directory.glob("*.json"), key=lambda p:p.stat().st_mtime, reverse=True):
        try:
            directory = Path(json.loads(path.read_text("utf8"))["directory"])
            if (directory / "task.json").is_file():
                yield directory
        except (OSError, KeyError, TypeError, ValueError):
            continue


def snapshot(root, manifest, *, phase, status, rows=(), current=None, delivered=None, event=None, checking=(), downloads=None, peak=0, limit=1, concurrency=None):
    results = [dict(r) for r in manifest["results"]]
    for row in rows:
        item = results[row["index"] - 1]
        item.update(row)
        if delivered and item["index"] in delivered:
            item["status"] = delivered[item["index"]]
    counts = dict(Counter(r["status"] for r in results))
    data = dict(manifest, phase=phase, status=status, current=current, event=event,
                unattempted=[r["index"] for r in results if paused(r)],
                results=results, counts=counts, checking=list(checking),downloads=downloads or {},
                peak_downloads=peak,download_limit=limit)
    if concurrency is not None:
        data["concurrency"] = concurrency
    write_report(root / "task.json", data)
    if phase in ("planned", "complete", "stopped"):
        write_csv(root / ("任务清单.csv" if phase == "planned" else "任务结果.csv"), data)
    return data


def prepare(source, root, center, *, resume=False, lookup=False, lookup_titles=False):
    """Freeze batch assignment across retries, even if the local catalogue changes."""
    source, root = source.resolve(), root.resolve()
    target = root / "task-plan.json"
    root.mkdir(exist_ok=True, parents=True)
    if not source.is_file():
        raise TaskError("找不到文献清单。")
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    if target.exists():
        if not resume:
            raise TaskError("目录已有任务，请改用新目录或续跑原任务。")
        manifest = json.loads(target.read_text("utf8"))
        if source != target and checksum != manifest.get("source_sha256"):
            raise TaskError("清单已变化，请另建任务。")
        # Re-derive all destination folders and part numbers from public routes.
        from .batch_policy import MAX_NON_APS_BATCH_SIZE
        # Older jobs keep their original folders so verified PDFs can still be resumed.
        if manifest.get("version") not in (1, 2):
            raise TaskError("无法识别任务清单版本。")
        counts = Counter()
        for i, r in enumerate(manifest["results"], 1):
            if r.get("index") != i:
                raise TaskError("任务清单编号已变化。")
            if r["status"] in {"held", "duplicate"}:
                continue
            if r["publisher"] == "Trusted PDF":
                from .trusted_pdf import legacy_archive
                r["url"] = legacy_archive(r["url"]) or r["url"]
            pub, url = route(r["url"])
            part = 1 if manifest["version"] == 2 or pub == "APS" else 1 + counts[pub] // MAX_NON_APS_BATCH_SIZE
            if (pub, url, part, "pending") != (r["publisher"], r["url"], r["part"], r["status"]):
                raise TaskError("任务清单入口或分批已变化。")
            counts[pub] += 1
    else:
        manifest = plan(source, catalog=local_catalog(center.downloads), lookup=lookup,
                        downloads=center.downloads, lookup_titles=lookup_titles)
        manifest["source_sha256"] = checksum
        write_report(target, manifest)
        snapshot(root, manifest, phase="planned", status="planned")
    _register(center.home, root)
    return manifest


def groups_for(manifest):
    groups = defaultdict(list)
    for row in manifest["results"]:
        if row["status"] == "pending":
            groups[row["publisher"]].append(dict(row))
    return groups


def publish_task(dashboard, manifest):
    report = dashboard.report
    active = dashboard.active
    current = None
    if report["status"] == "running":
        if active:
            current = active["index"]
        elif report["phase"] == "preflight" and not report.get("inflight"):
            current = report.get("current_index")
    snapshot(dashboard.path.parent, manifest, phase=report["phase"], status=report["status"],
             rows=report["results"], current=current, event=dashboard.event,
             checking=report.get("checking_indices", ()), downloads=report.get("downloads"),
             peak=report.get("peak_downloads",0), limit=report.get("download_limit",1),
             concurrency=report.get("concurrency"),
             delivered=dashboard.delivered if report["status"] == "running" else None)


def plan_only(source, root, lookup=False, lookup_titles=False):
    from .permissions import Permissions
    try:
        center = Permissions()
        with center.task():
            data = prepare(source, root, center, lookup=lookup, lookup_titles=lookup_titles)
        print(json.dumps(dict(status="planned", total=data["total"], executable=data["executable"],
                              completed_identifiers=data["completed_identifiers"],
                              identifier_reviews=data["identifier_reviews"], parts=data["parts"], path=str((root/"task-plan.json").resolve()))))
        return 0
    except (ValueError, OSError, TaskError) as exc:
        print(json.dumps(dict(status="error", message=str(exc) if isinstance(exc,TaskError)
                              else "无法导入，请检查文件格式及输出目录。")))
        return 1
