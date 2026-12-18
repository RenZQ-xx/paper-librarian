"""Local progress, citation metadata and article access. No login data."""
from collections import defaultdict
from datetime import datetime
from html import escape
import logging
from time import sleep
import webbrowser
from secrets import token_hex

from .dashboard import dashboard

log = logging.getLogger(__name__)
STEPS = {
    "checking": "正在检查代表文章",
    "sso_start": "正在打开机构登录入口",
    "aps_entry": "正在打开 APS 机构菜单",
    "aps_search": "正在搜索中国科学技术大学",
    "aps_return": "已选科大，等待学校页面",
    "aps_manual": "请检查 APS 选校页",
    "inspecting": "正在核对文章权限",
    "queued_sso": "等待机构登录",
    "verification": "请完成站点验证",
    "login": "请完成机构登录或确认",
    "school_login": "请在科大统一身份认证页登录",
    "session_retry": "科大登录请求失效，正在重新打开出版社入口",
    "sso": "等待科大单点登录",
    "consent_sent": "已提交科大授权，等待返回",
    "consent_review": "请核对科大授权页",
    "terms_sent": "已提交科大 CARSI 使用条款",
    "terms_review": "请核对科大 CARSI 使用条款",
    "verified": "站点验证已通过，正在检查权限",
    "returned": "正在核对原论文",
}


def render(report, active=None, event=None, since=None, delivered=None, caption=""):
    groups = defaultdict(list)
    for r in report["results"]:
        groups[r["publisher"]].append(r)
    running = report["status"] == "running"
    current = active["publisher"] if active and running else None
    if not running:
        event = None
    delivered = delivered or {}
    waiting = event in {"verification", "login", "school_login", "consent_review", "terms_review"}
    confirmed = actions = saved = ready = 0
    body = []
    for pub, rows in groups.items():
        here = pub == current or pub in report.get("downloads", {})
        states = [delivered.get(r["index"], r["status"]) for r in rows]
        codes = {r.get("code") for r in rows}
        total = len(rows)
        checked = sum(bool(r.get("checked")) for r in rows)
        ok = states.count("ok")
        saved += ok
        ready += checked
        verify = any(r.get("verification_passed") for r in rows)
        logged = any(r.get("login_confirmed") for r in rows)
        confirmed += int(logged)
        needs = "needs_action" in states
        actions += int(needs or (here and waiting))
        site = "已通过" if verify else "—"
        account = "登录后已确认" if logged else ("已有访问权限" if checked else "待检查")
        if any(r.get("gate") == "cached" for r in rows):
            account = "沿用近期确认"
        elif any(r.get("gate") == "public" for r in rows):
            account = "公开平台"
        elif any(r.get("gate") == "sample" for r in rows):
            account = "固定样本已复核"
        elif all(r.get("gate") == "open" or r.get("reused") for r in rows):
            account = "已知开放文章"
        elif checked and all(r.get("access_kind") == "open" for r in rows if r.get("checked")):
            account = "仅确认开放文章"
        if ok == total and all(r.get("reused") for r in rows):
            account = "已复用文件"
        if "rate_limited" in codes:
            result, tone = "平台限流", "warn"
        elif "verification_network_error" in codes:
            result, tone = "验证服务连接失败，可重试", "warn"
            site = "连接失败"
        elif "access_denied" in codes:
            result, tone = "访问受限", "warn"
        elif "article_entitlement" in codes and "authentication_required" not in codes and "browser_verification_required" not in codes:
            result, tone = "单篇权益待核实", "warn"
        elif needs:
            result, tone = "待补办", "warn"
            if "browser_verification_required" in codes:
                site = "待验证"
            elif "authentication_required" in codes:
                account = "待确认"
        elif "error" in states:
            result, tone = ("交付未完成" if checked == total else "部分未通过"), "warn"
        elif ok == total:
            result, tone = "已保存", "good"
        elif "pending" not in states:
            result, tone = ("平台放行" if any(r.get("gate") for r in rows) else "权限就绪"), "good"
        else:
            result, tone = ("等待检查" if running else "未完成"), "dim"
        if not checked and ok < total and not needs and "error" in states:
            account = "未确认"
        if here:
            if event == "verification":
                site = "请验证"
            if event in {"login", "sso", "returned"}:
                account = {"login":"请登录或确认", "sso":"单点登录中", "returned":"复核中"}[event]
            result = "需要操作" if waiting else ("下载中" if report["phase"] == "downloading" else "检查中")
            tone = "warn" if waiting else "good"
        body.append(f'<tr class="{"current" if here else ""}"><th>{escape(pub)}</th>'
                    f'<td>{site}</td><td>{account}</td><td>{checked} / {total}</td>'
                    f'<td>{ok} / {total}</td><td class="{tone}">{result}</td></tr>')
    phase = report["phase"]
    headline = {"preflight":"集中认证中", "preflight_complete":"预检结束",
                "downloading":"正在下载", "complete":"任务结束", "stopped":"任务已停止"}[phase]
    if report.get("unattended_download") and running:
        headline = "可离开 · 无人值守下载中"
    detail = caption or "预检通过表示本批论文页面可访问，PDF 保存结果单独统计。"
    if phase == "complete" and not caption:
        detail = "本轮下载已结束。请按下方待补办和其他未完成筛选，查看具体论文及原因。"
        if report.get("preflight_only"):
            detail = "本轮只检查论文权限，未执行下载。"
    if report.get("platform_auth") and phase == "preflight":
        detail = "按平台集中认证。仅检查代表页面，其他文章在下载时确认。"
    if current:
        headline += "　" + escape(current)
    if event:
        headline += " · " + STEPS[event]
    if not caption and running:
        if phase == "preflight":
            if report.get("inflight"):
                detail = f"正在并行检查 {len(report['inflight'])} 个平台，本阶段不下载 PDF。"
            elif not report.get("platform_auth"):
                detail = "正在逐篇检查原文访问权限，本阶段不下载 PDF。"
        elif report.get("unattended_download"):
            detail = "正在下载并校验 PDF。新增验证会转入待补办，其他平台继续。"
        elif phase == "downloading":
            detail = "补办下载期间可能需要在官方窗口完成验证。"
    if current and waiting:
        detail = "请在下载器的当前窗口操作，完成后自动检查。"
        if current == "APS" and event == "login":
            detail = "在机构选择页搜索 University of Science and Technology of China。"
        if current == "AIP Publishing" and event == "verification":
            detail = "请先完成站点验证。返回论文页后，如需机构登录，程序会尝试打开科大入口。"
    if current and since and event:
        detail += "　此步骤开始于 " + since
    refresh = '<meta http-equiv="refresh" content="3">' if running else ""
    stamp = datetime.now().strftime("状态更新于 %H:%M:%S") if running else "已停止刷新"
    return dashboard(report, active if current else None, delivered, "".join(body),
                     headline, detail, stamp, refresh, waiting, actions, saved, ready)


def record_event(row, event):
    if event in {"school_login", "session_retry"}:
        row[event] = True
    if event == "aps_return":
        row["school_selected"] = True
    if event in ("sso", "login"):
        row["login_requested"] = True
    if event == "verified":
        row["verification_passed"] = True
    if event in {"consent_sent", "consent_review"}:
        row["consent"] = event
    if event in {"terms_sent", "terms_review"}:
        row["terms"] = event


def finish_auth(row, event, status=None):
    if row.get("skipped"):
        row["skip_event"] = event
    # A readable ACM article after SSO is not proof of an institutional session.
    shared_acm = row.get("publisher") == "ACM Digital Library" and row.get("profile") == "shared"
    evidence = row.get("institution_confirmed") or (row.get("login_requested") and not shared_acm)
    if evidence and (status == "ok" or (status is None and row.get("checked"))):
        row["login_confirmed"] = True


class AuthList:
    def __init__(self, root, report, auto_open):
        self.path = root / "auth-list.html"
        self.report = report
        self.auto_open = auto_open
        self.available = False
        self.active = self.event = self.since = None
        self.delivered = {}
        self.center = None
        self.manifest = None
        self.token = ""

    def watch(self, context, row):
        self.active = row
        if self.report["phase"] == "preflight":
            self.token = token_hex(16)
        self.delivered.pop(row["index"], None)
        context._paper_auth_event = self.update
        self.update(None)

    def update(self, event):
        self.event = event
        self.since = datetime.now().strftime("%H:%M:%S")
        record_event(self.active, event)
        self.publish()

    def done(self, context, row, status=None):
        finish_auth(row, self.event, status)
        context._paper_auth_event = None
        self.token = ""
        if status:
            self.delivered[row["index"]] = status
        self.active = self.event = self.since = None
        self.publish()

    def publish(self):
        # The HTML is optional. Never abort authentication if a viewer locks it.
        if self.manifest is not None:
            from .jobs import publish_task
            try:
                publish_task(self, self.manifest)
            except OSError:
                log.warning("下载任务｜暂时无法更新仪表盘，下载继续。")
        if self.center:
            self.center.publish(self.report, self.active, self.event, self.token)
        tmp = self.path.with_suffix(".html.part")
        try:
            tmp.write_text(render(self.report, self.active, self.event, self.since,
                                  self.delivered if self.report["status"] == "running" else None), encoding="utf8")
            # A viewer on Windows may hold the previous snapshot briefly.
            # Retry here since a login prompt can be the last update for minutes.
            try:
                tmp.replace(self.path)
            except PermissionError:
                sleep(0.08)
                tmp.replace(self.path)
        except OSError:
            log.warning("认证清单｜暂时无法更新本地页面，下载继续。")
            return
        if not self.available:
            self.available = True
            log.info("认证清单｜%s", self.path)
            if self.auto_open:
                try:
                    if not webbrowser.open_new_tab(self.path.as_uri()):
                        log.warning("认证清单｜请手动打开上面的文件。")
                except (OSError, webbrowser.Error):
                    log.warning("认证清单｜请手动打开上面的文件。")
