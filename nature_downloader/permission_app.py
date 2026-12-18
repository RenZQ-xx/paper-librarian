"""Native desktop view of the shared USTC browser's permission records."""
from datetime import datetime
import hashlib
import os
import sqlite3
import sys
from time import time

from PySide6.QtCore import QLockFile, QSize, Qt, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QGridLayout, QHBoxLayout,
    QLabel, QMessageBox, QPushButton, QScrollArea, QSizePolicy, QVBoxLayout, QWidget,
)

from .permission_launcher import start_check
from .permission_style import Banner, LimitCombo, MARKS, STYLE, icon
from .permissions import DIMENSIONS, FRESH, GOOD, HOME, Permissions
from . import ustc_consent
from .ustc import SHARED_PUBLISHERS
from .task_board import TaskBoard

TITLE = "文献员 · 期刊权限中心"
STATUS = {
    "good": ("近期确认", "#098361", "#def6ec"),
    "stale": ("待复核", "#98630e", "#fef3d8"),
    "login_needed": ("需登录", "#b65b1b", "#fff0e0"),
    "verify": ("需人机验证", "#7654af", "#f0eaff"),
    "limited": ("平台限流", "#ae3741", "#fce8eb"),
    "denied": ("访问受限", "#ba3845", "#fce8eb"),
    "error": ("访问异常", "#ba3845", "#fce8eb"),
    "unknown": ("未检测", "#62758b", "#eaf0f6"),
}
MODES = {
    "check": ("复核全部", "重新检查代表文章，不发起机构登录，不等待人工验证。"),
    "smart": ("智能认证", "并行复核所选平台的代表文章，明确要求登录时再发起认证。"),
    "reauth": ("统一重新认证", "先用一个平台确认科大登录，确认会话可复用后再并行。"),
}
SOURCES = {
    "login": "机构认证", "available": "样本可访问", "open": "仅开放文章",
    "limited": "平台限流", "network": "连接异常", "denied": "访问受限", "route": "入口异常",
    "failed": "检查失败",
}
EVENTS = {"login": "请在浏览器中登录或授权", "verification": "请在浏览器中完成人机验证",
          "school_login": "请在当前科大页面登录，程序会自动检查能否复用",
          "session_retry": "科大登录请求失效，正在重新打开出版社入口",
          "sso_start": "正在打开机构登录入口", "inspecting": "正在检查页面上的全文权限",
          "aps_entry": "正在打开 APS 机构登录菜单", "aps_search": "正在自动查找中国科学技术大学",
          "aps_return": "已选择科大，正在等待学校页面", "aps_manual": "请在 APS 选校页选择 University of Science and Technology of China",
          "queued_sso": "正在等待机构登录", "checking": "正在检查代表页",
          "terms_sent": "已提交科大 CARSI 使用条款", "terms_review": "请在浏览器中核对科大 CARSI 使用条款",
          "consent_sent": "已提交科大授权，等待返回", "consent_review": "请在浏览器中核对授权内容",
          "sso": "等待科大认证返回", "returned": "正在确认登录结果", "verified": "验证已通过，正在复核"}
QUEUE = {"ready": "已放行", "ok": "已完成", "pending": "排队中", "skipped": "本次跳过",
         "needs_action": "待补办", "error": "未通过"}
LIVE = {"checking": "复核中", "queued_sso": "等候登录", "sso": "登录中", "login": "请登录",
        "school_login": "请登录科大", "session_retry": "重开入口",
        "sso_start": "打开入口", "inspecting": "核对权限", "aps_entry": "机构菜单",
        "aps_search": "搜索科大", "aps_return": "等待学校", "aps_manual": "请选学校",
        "terms_sent": "已同意条款", "terms_review": "请核对条款",
        "verification": "需人机验证", "consent_review": "请核对授权", "consent_sent": "等待返回",
        "verified": "复核中", "returned": "复核中"}
EVIDENCE = {
    "login": "已识别机构身份，或登录后确认样本可访问。每批都会重新复核。",
    "available": "代表文章已可访问，未单独确认登录身份。每批都会重新复核。",
    "verify": "请点“认证”并在浏览器中完成验证，程序会自动继续。复核不会等待人工操作。",
    "open": "仅确认开放文章，尚未确认订阅权限。",
}


def stage_seconds(task, pub):
    start = task.get("stage_at", {}).get(pub)
    return max(0, int(time() - start)) if start else 0


def queue_position(task, pub):
    queue = task.get("signins", [])
    return queue.index(pub) if pub in queue else 0


def group(state):
    if state in GOOD:
        return "good"
    if state == "open":
        return "stale"
    return state if state in STATUS else "error"


def status_text(state):
    return STATUS[group(state)][0]


def stamp(value):
    if not value:
        return "暂无记录"
    at = datetime.fromtimestamp(value)
    return at.strftime("今天 %H:%M" if at.date() == datetime.now().date() else "%m-%d %H:%M")


def label(text="", style=""):
    obj = QLabel(text)
    obj.setTextFormat(Qt.PlainText)
    obj.setAttribute(Qt.WA_TransparentForMouseEvents)
    if style:
        obj.setStyleSheet(style)
    return obj


def picture(name, color, size):
    obj = label()
    obj.setFixedSize(size, size)
    obj.setAlignment(Qt.AlignCenter)
    obj.setPixmap(icon(name, color).pixmap(QSize(size, size), obj.devicePixelRatioF()))
    return obj


def button(text, role, handler, symbol=None, color="#507085"):
    obj = QPushButton(text)
    obj.setObjectName(role)
    obj.setCursor(Qt.PointingHandCursor)
    obj.clicked.connect(handler)
    if symbol:
        obj.setIcon(icon(symbol, color))
        obj.setIconSize(QSize(17, 17))
    return obj


def status_style(state):
    _, fg, bg = STATUS[group(state)]
    return f"background:{bg}; color:{fg}; border-radius:12px; font-size:12px; font-weight:600"


def dimension_rows(item):
    for axis, title in DIMENSIONS.items():
        entry = item.get("dimensions", {}).get(axis, {})
        value = entry.get("value", "未检测")
        if entry.get("stale"):
            value += " · 待复核"
        yield title, value, stamp(entry["stamp"]) if entry.get("stamp") else "—"


class Record(QPushButton):
    def __init__(self, win, pub):
        super().__init__()
        self.setObjectName("record")
        self.setCursor(Qt.PointingHandCursor)
        self.clicked.connect(lambda: win.details(pub))
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setMinimumHeight(65)
        self.setMaximumHeight(88)
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 4, 12, 4)
        row.setSpacing(9)
        text, fg, bg = MARKS.get(pub, (pub[:2], "#225566", "#def2f4"))
        family = "Georgia" if text in ("n", "S", "W", "OX") else "Segoe UI"
        size = 30 if text in ("n", "S") else 22 if len(text) == 1 else {2: 16, 3: 14, 4: 12}[len(text)]
        mark = label(text, f"font:bold {size}px '{family}';color:{fg};background:{bg};border-radius:10px")
        mark.setFixedSize(40, 40)
        mark.setAlignment(Qt.AlignCenter)
        row.addWidget(mark)
        row.addSpacing(3)
        stack = QVBoxLayout()
        stack.setSpacing(3)
        stack.setAlignment(Qt.AlignVCenter)
        name = QHBoxLayout()
        name.setSpacing(5)
        name.addWidget(label(pub, "font:600 15px 'Segoe UI';color:#172f43"))
        name.addWidget(picture("next", "#8599a9", 13))
        name.addStretch()
        stack.addLayout(name)
        self.note = label("", "color:#657c8f;font-size:12px")
        stack.addWidget(self.note)
        row.addLayout(stack, 1)
        self.badge = label()
        self.badge.setAlignment(Qt.AlignCenter)
        self.badge.setFixedSize(91, 26)
        row.addWidget(self.badge)
        row.addSpacing(4)
        self.login = button("认证", "login", lambda: win.launch([pub], "smart"))
        self.login.setAccessibleName(pub + " 认证")
        self.login.setToolTip("智能认证 · 复核代表文章，需要时发起登录")
        row.addWidget(self.login)
        self.check = button("", "sync", lambda: win.launch([pub], "check"), "sync")
        self.check.setAccessibleName(pub + " 复核")
        self.check.setToolTip("复核权限 · 检查代表页，不等待人工登录")
        self.check.setFixedSize(30, 30)
        row.addWidget(self.check)

    def render(self, item, busy, task):
        pub, state = item["pub"], item["state"]
        current = bool(task and (task["current"] == pub or pub in task.get("downloads",{})))
        note = []
        event = task.get("inflight", {}).get(pub) if task else None
        if task and pub in task["queue"] and not event:
            q = task["queue"][pub]
            note.append(("独立配置 · " if q["profile"] == "individual" else "") +
                        ("进行中" if current else QUEUE[q["state"]]))
        if event:
            seconds = stage_seconds(task, pub)
            ahead = queue_position(task, pub)
            if event == "queued_sso" and ahead:
                note.append(f"前方 {ahead} 个平台")
            elif event in ("login", "school_login", "verification", "aps_manual", "consent_review", "terms_review"):
                note.append("请在浏览器操作" if current else "等待人工操作")
            elif seconds >= 15:
                note.append("响应较慢，仍在等待")
            else:
                note.append("正在自动处理")
            note.append(f"{seconds} 秒")
        elif item["journals"]:
            note.append(f"{len(item['journals'])} 种期刊")
        if not event:
            note.append(stamp(item["stamp"]))
        if not task and item["observed"] in SOURCES:
            note.append(("上次" if state == "stale" else "") + SOURCES[item["observed"]])
        breakdown = list(dimension_rows(item))
        details = "\n".join("  ".join(row) for row in breakdown)
        if not task and item.get("dimensions"):
            detail = {k: v["value"] for k, v in item["dimensions"].items() if not v["stale"]}
            if state == "network" and detail.get("network") == "验证域异常":
                note = ["验证域连接异常", stamp(item["stamp"])]
            elif state == "limited":
                note = [stamp(item["stamp"]), "最早复查 " + stamp(item["deadline"]) if item["deadline"] else "恢复时间未知"]
            elif state == "denied":
                note = ["网站限制访问", stamp(item["stamp"])]
            elif detail.get("article") == "单篇待核实":
                note = ["单篇权益待核实", stamp(item["stamp"])]
        self.note.setText("  ·  ".join(note))
        if event:
            self.badge.setText("●  " + LIVE.get(event, "检查中"))
            self.badge.setStyleSheet(status_style("verify" if event == "verification" else "login_needed")
                                     if event in {"verification", "login", "school_login", "consent_review", "terms_review", "aps_manual"} else
                                     "background:#e3f1ff;color:#1a6394;border-radius:12px;font-size:12px")
        else:
            self.badge.setText("●  " + status_text(state))
            self.badge.setStyleSheet(status_style(state))
        self.setAccessibleName(f"{pub} {LIVE.get(event, status_text(state))}，查看期刊记录")
        self.setProperty("current", current)
        self.style().unpolish(self)
        self.style().polish(self)
        allowed = item["sample"] and item["deadline"] <= time()
        tip = EVIDENCE.get(state, "查看平台与期刊记录")
        if event:
            tip = EVENTS.get(event, "正在检查权限")
            if event == "queued_sso" and task.get("signins"):
                active = task.get("sso_active") or task["signins"][:1]
                tip = f"等待登录位置，当前正在处理{'、'.join(active)}。"
        if not item["sample"]:
            tip = "暂无代表页，请先通过清单导入该平台的文章"
        elif not allowed:
            tip = "平台限流，最早复核时间 " + stamp(item["deadline"])
        self.setToolTip(tip + "\n\n" + details)
        self.login.setEnabled(allowed and not busy)
        self.check.setEnabled(allowed and not busy)


class Window(QWidget):
    def __init__(self, center):
        super().__init__()
        self.center = center
        self.worker = None
        self.task = None
        self.last = None
        self.notice = ""
        self.items = {}
        self.setWindowTitle(TITLE)
        self.setObjectName("window")
        self.setWindowIcon(icon("logo"))
        self.setStyleSheet(STYLE)
        self.setMinimumSize(790, 500)
        screen = self.screen().availableGeometry()
        self.resize(min(1150, screen.width() - 32), min(860, screen.height() - 65))
        main = QVBoxLayout(self)
        main.setContentsMargins(0, 0, 0, 0)
        main.setSpacing(0)
        self.banner = Banner()
        self.banner.setFixedHeight(104)
        head = QHBoxLayout(self.banner)
        head.setContentsMargins(28, 0, 28, 0)
        head.setSpacing(12)
        head.addWidget(picture("logo", "", 53))
        titles = QVBoxLayout()
        titles.setSpacing(5)
        titles.setAlignment(Qt.AlignVCenter)
        title = QHBoxLayout()
        title.setSpacing(12)
        self.heading = label("期刊权限中心", "font-size:24px;font-weight:bold;color:white")
        title.addWidget(self.heading)
        self.switch = button("下载任务  →", "section", self.switch_view)
        title.addWidget(self.switch)
        title.addStretch()
        titles.addLayout(title)
        self.stage = label("", "color:#c2dae5;font-size:13px")
        self.stage.setMinimumWidth(1)
        titles.addWidget(self.stage)
        head.addLayout(titles, 1)
        self.batch = button(" 复核全部", "top", lambda: self.choose("check"), "sync", "#effffd")
        self.auth = button(" 智能认证", "primary", lambda: self.choose("smart"), "shield", "#0b423f")
        self.renew = button(" 统一重新认证", "top", lambda: self.choose("reauth"), "login", "#effffd")
        self.actions = (self.batch, self.auth, self.renew)
        for b, mode in zip(self.actions, MODES):
            b.setToolTip(MODES[mode][1])
        self.skip = button("本次跳过", "top", lambda: self.command("skip"))
        self.resume = button("已登录，复查", "primary", lambda: self.command("resume"))
        for b in (*self.actions, self.skip, self.resume):
            head.addWidget(b)
        main.addWidget(self.banner)
        self.queue_bar = QWidget()
        self.queue_bar.setObjectName("queueBar")
        self.queue_layout = QGridLayout(self.queue_bar)
        self.queue_layout.setContentsMargins(24, 8, 24, 8)
        self.queue_layout.setSpacing(6)
        self.queue_summary = label("", "font-weight:bold;color:#235671")
        self.queue_offset = 0
        self.more = button("下一组", "", self.next_waiting)
        queue_head = QHBoxLayout()
        queue_head.addWidget(self.queue_summary, 1)
        queue_head.addWidget(self.more)
        self.queue_layout.addLayout(queue_head, 0, 0, 1, 4)
        self.targets = []
        for i in range(4):
            target = button("", "target", lambda checked=False, n=i: self.focus_waiting(n))
            self.targets.append(target)
            self.queue_layout.addWidget(target, 1, i)
        main.addWidget(self.queue_bar)
        self.queue_bar.hide()
        self.show_tasks = False
        self.current_job = None
        self.library = QWidget()
        main.addWidget(self.library, 1)
        self.jobs = TaskBoard(self)
        main.addWidget(self.jobs, 1)
        self.jobs.hide()
        main = QVBoxLayout(self.library)
        main.setContentsMargins(0,0,0,0)
        main.setSpacing(0)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        self.canvas = QWidget()
        self.canvas.setObjectName("canvas")
        self.grid = QGridLayout(self.canvas)
        self.grid.setContentsMargins(24, 16, 24, 4)
        self.grid.setHorizontalSpacing(14)
        self.grid.setVerticalSpacing(8)
        self.records = {p: Record(self, p) for p in sorted(SHARED_PUBLISHERS)}
        scroll.setWidget(self.canvas)
        main.addWidget(scroll, 1)
        foot = QHBoxLayout()
        foot.setContentsMargins(26, 13, 28, 15)
        foot.setSpacing(7)
        foot.addWidget(picture("info", "#6e8298", 15))
        self.hint = label(f"近期确认指 {FRESH // 60} 分钟内的记录。每批复核，按需登录。", "color:#62778b;font-size:12px")
        foot.addWidget(self.hint)
        foot.addStretch()
        self.terms = QCheckBox("自动接受 CARSI 条款")
        self.terms.setToolTip("仅限科大跨域认证使用条款。首次识别后记住正文摘要，内容变化时请你核对。")
        self.terms.setChecked(ustc_consent.TERMS_SETTING.is_file())
        self.terms.clicked.connect(lambda enabled: self.toggle_consent(enabled, terms=True))
        foot.addWidget(self.terms)
        self.consent = QCheckBox("自动接受科大授权")
        self.consent.setToolTip("仅在科大共享登录中使用第二项，信息变化时再询问。\n"
                                "仅提交已勾选的图书馆访问资格和学生身份，其他授权请手动确认。\n"
                                "关闭只停止以后的自动操作，不撤销已保存的授权。")
        self.consent.setChecked(ustc_consent.SETTING.is_file())
        self.consent.clicked.connect(self.toggle_consent)
        foot.addWidget(self.consent)
        foot.addSpacing(12)
        self.synced = label("", "color:#4f6f7e;font-size:12px")
        foot.addWidget(self.synced)
        main.addLayout(foot)
        self.columns = 0
        self.reflow()
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.refresh()
        self.timer.start(500 if self.task else 2000)

    def switch_view(self):
        self.set_page(not self.show_tasks)
        self.refresh()

    def set_page(self, tasks):
        self.show_tasks = tasks
        self.jobs.setVisible(self.show_tasks)
        self.library.setVisible(not self.show_tasks)
        self.heading.setText("下载任务" if self.show_tasks else "期刊权限中心")
        self.switch.setText("← 期刊权限中心" if self.show_tasks else "下载任务  →")
        self.last = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.reflow()
        self.fit_stage()

    def toggle_consent(self, enabled, *, terms=False):
        try:
            ustc_consent.set_enabled(enabled, terms=terms)
        except OSError:
            self.terms.setChecked(ustc_consent.TERMS_SETTING.is_file())
            self.consent.setChecked(ustc_consent.SETTING.is_file())
            QMessageBox.warning(self, TITLE, "无法保存授权偏好，请检查本机权限库目录。")

    def fit_stage(self):
        message = self.banner.toolTip()
        self.stage.setText(self.stage.fontMetrics().elidedText(message, Qt.ElideRight, max(220, self.width()-406)))

    def reflow(self):
        columns = 2 if self.width() >= 1090 else 1
        if self.columns == columns:
            return
        self.columns = columns
        self.update_queue(self.task)
        while self.grid.count():
            self.grid.takeAt(0)
        for i, card in enumerate(self.records.values()):
            self.grid.addWidget(card, i // columns, i % columns)
        for col in range(2):
            self.grid.setColumnStretch(col, int(col < self.columns))
        self.canvas.updateGeometry()

    def refresh(self):
        if self.worker is not None:
            code = self.worker.poll()
            if code is not None:
                self.worker = None
                self.notice = {0: "检查已完成", 2: "检查结束，部分平台待认证或已跳过"}.get(
                    code, "部分检查未完成，请查看平台状态或本机检查日志")
        try:
            snap = self.center.snapshot()
        except (sqlite3.Error, OSError):
            self.synced.setText("本机同步失败，正在重试")
            self.stage.setText("暂时无法读取权限库，当前显示上次记录")
            for b in (*self.actions, self.skip, self.resume, self.canvas, self.queue_bar):
                b.setEnabled(False)
            self.last = None
            return
        now = datetime.now()
        self.synced.setText("本机同步   " + now.strftime("%H:%M:%S"))
        live = (snap["task"] or {}).get("inflight")
        self.task = t = snap["task"]
        self.items = {i["pub"]: i for i in snap["items"]
                      if i["profile"] == "shared" and i["pub"] in self.records}
        job = t.get("task_dir") if t else None
        if job and job != self.current_job:
            self.set_page(True)
        self.current_job = job
        self.jobs.poll(t)
        cache = snap, self.worker, self.jobs.worker, self.notice, now.date(), int(time()) if live else None
        if self.last == cache:
            return
        self.last = cache
        self.canvas.setEnabled(True)
        self.update_queue(t)
        self.timer.setInterval(500 if t or self.jobs.worker else 2000)
        busy = bool(t or self.worker or self.jobs.worker)
        for b in self.actions:
            b.setVisible(not busy and not self.show_tasks)
            b.setEnabled(not busy)
        for b in (self.skip, self.resume):
            b.setVisible(bool(t and t["token"]))
            b.setEnabled(bool(t and not t["sent"]))
        if t and t["event"] in ("verification", "consent_sent", "consent_review", "terms_sent", "terms_review", "checking", "queued_sso",
                               "inspecting", "sso_start", "aps_entry", "aps_search", "school_login", "session_retry"):
            self.resume.hide()
        if t:
            self.notice = ""
            pub = t["current"] or "正在切换平台"
            if t["phase"] == "preflight":
                stage = MODES[t.get("mode", "smart")][0] if t["only"] else "集中认证"
                hint = EVENTS.get(t["event"], "正在检查权限")
                if t.get("verifying_login"):
                    hint = "机构入口需人机验证，请在浏览器完成，之后自动继续"
                if pub in t.get("stage_at", {}):
                    seconds = stage_seconds(t, pub)
                    hint += f"  ·  {seconds} 秒"
                    if seconds >= 15 and pub not in t.get("waiting", []):
                        hint += "，仍在等待，可跳过此平台"
            elif t["only"]:
                stage, hint = "认证完成", "正在整理记录"
            elif t.get("unattended"):
                stage, hint = "无人值守下载", "可以离开电脑"
                if t.get("downloads"):
                    pub = f"{len(t['downloads'])} 个平台下载中"
            else:
                stage, hint = "下载中", "可能需要补充认证"
            if t["sent"]:
                hint = "已发送操作，等待响应"
            message = f"{stage}   /   {pub}   ·   {hint}"
        elif self.worker:
            message = "正在启动平台检查，不下载论文"
        elif self.show_tasks:
            message = "入口解析    /    平台归类    /    集中认证    /    下载与汇总"
        else:
            n = sum(i["state"] in GOOD for i in self.items.values())
            message = f"{self.notice or '当前空闲'}   ·   {n} / {len(self.items)} 个平台近期确认"
        self.banner.setToolTip(message)
        self.fit_stage()
        for pub, item in self.items.items():
            self.records[pub].render(item, busy, t)

    def update_queue(self, task):
        live = task.get("inflight", {}) if task else {}
        self.grid.setVerticalSpacing(5 if live else 8)
        for card in self.records.values():
            card.setMinimumHeight(60 if live else 65)
        self.queue_bar.setVisible(bool(live))
        self.queue_bar.setEnabled(True)
        if not live:
            self.queue_offset = 0
            return
        queue, waiting = task["queue"], task["waiting"]
        ready = sum(q["state"] in ("ready", "ok") for q in queue.values())
        queued = sum(event == "queued_sso" for event in live.values())
        elapsed = ""
        if task.get("since"):
            total = max(0, int(time() - datetime.fromisoformat(task["since"]).timestamp()))
            elapsed = f"     ·     已用时 {total//60:02d}:{total%60:02d}"
        opened = len(task.get("work_pages", []))
        slots = len(task.get("sso_active", []))
        phase = task.get("school_phase")
        progress = {"first": "先确认科大登录", "confirm": "检查登录能否复用",
                    "restricted": "会话异常，后续逐个登录"}.get(phase)
        login = progress or f"登录 {slots}/{task.get('sso_limit', 1)}"
        self.queue_summary.setText(f"已放行 {ready}/{len(queue)}   ·   工作页 {opened}（峰值 {task.get('peak', 0)}）"
                                   f"   ·   {login}   ·   排队 {queued}"
                                   f"   ·   等待人工 {len(waiting)}{elapsed}")
        if self.queue_offset >= len(waiting):
            self.queue_offset = 0
        self.more.setVisible(len(waiting) > 4)
        self.more.setText(f"下一组   {self.queue_offset//4+1}/{(len(waiting)+3)//4}")
        for i, target in enumerate(self.targets):
            n = i + self.queue_offset
            target.setVisible(n < len(waiting))
            if n < len(waiting):
                pub = waiting[n]
                name = pub.replace("&", "&&")
                target.setText(f"{n+1}   {name}    ↗")
                target.setAccessibleName(f"前往 {pub}，{LIVE[live[pub]]}")
                target.setToolTip(f"{LIVE[live[pub]]} · 点击切换到 {pub}")
                target.setEnabled(not task["sent"])
                target.setStyleSheet("background:#d9f5ee;color:#00695c" if n == 0 else "")
            col = i % (2 if self.columns == 1 else 4)
            self.queue_layout.addWidget(target, 1 + (i // 2 if self.columns == 1 else 0), col)

    def next_waiting(self):
        self.queue_offset += 4
        self.update_queue(self.task)

    def focus_waiting(self, index):
        index += self.queue_offset
        if self.task and index < len(self.task.get("waiting", [])):
            self.queue_offset = 0
            self.command("focus:" + self.task["waiting"][index])

    def command(self, action):
        if not self.task:
            return
        try:
            self.center.command(self.task["token"], action)
        except (sqlite3.Error, OSError):
            QMessageBox.warning(self, TITLE, "无法发送操作，请稍后重试。")
        self.refresh()

    def launch(self, pubs, mode, journal=None, workers=14, sso_workers=1):
        if not pubs or self.worker is not None:
            return
        try:
            self.refresh()
            if self.task or self.last is None:
                return
            samples = [self.center.sample(pub, journal) for pub in pubs]
            if not all(samples):
                QMessageBox.information(self, TITLE, "缺少代表页，请先通过清单导入该平台的文章。")
                return
            self.worker = start_check(self.center, samples, mode, workers, sso_workers)
            self.notice = ""
            self.refresh()
        except (OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, TITLE, "无法启动权限检查。\n" + str(exc))

    def choose(self, mode):
        title, description = MODES[mode]
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        box = QVBoxLayout(dialog)
        box.setContentsMargins(22, 20, 22, 20)
        box.setSpacing(12)
        box.addWidget(label("选择平台", "font-weight:bold;font-size:19px"))
        box.addWidget(label(description + "不下载 PDF。"))
        limits = QHBoxLayout()
        workers = LimitCombo()
        for number in (14, 8, 4, 1):
            workers.addItem(f"{number} 路" if number > 1 else "串行", number)
        limits.addWidget(label("网页并行上限"))
        limits.addWidget(workers)
        sso = LimitCombo(dialog)
        if mode == "reauth":
            limits.addWidget(label("科大登录"))
            limits.addWidget(sso)
            def sync_limit():
                previous = sso.currentData()
                sso.clear()
                for number in (14, 8, 4, 2, 1):
                    if number <= workers.currentData():
                        sso.addItem(f"{number} 路（实验）" if number > 1 else "单路", number)
                if previous and sso.findData(previous) >= 0:
                    sso.setCurrentIndex(sso.findData(previous))
                sso.setEnabled(workers.currentData() > 1)
            workers.currentIndexChanged.connect(sync_limit)
            sync_limit()
        else:
            sso.addItem("单路", 1)
            sso.hide()
        limits.addWidget(label("  完成后自动关页。", "color:#516c82"))
        limits.addStretch()
        box.addLayout(limits)
        options = QHBoxLayout()
        choices = {}
        options.addWidget(button("全选", "", lambda: select("all")))
        options.addWidget(button("仅选近期未确认的平台", "", lambda: select("pending")))
        options.addWidget(button("清空", "", lambda: select("none")))
        options.addStretch()
        box.addLayout(options)
        grid = QGridLayout()
        box.addLayout(grid)
        bottom = QHBoxLayout()
        count = label()
        bottom.addWidget(count)
        bottom.addStretch()
        bottom.addWidget(button("取消", "", dialog.reject))
        submit = button({"check": "开始复核", "smart": "开始认证", "reauth": "重新认证"}[mode],
                        "confirm", dialog.accept)
        bottom.addWidget(submit)
        box.addLayout(bottom)

        def update():
            selected = [p for p, b in choices.items() if b.isChecked()]
            n = len(selected)
            count.setText(f"已选 {n} 个平台" + ("  ·  全部复核，按需登录" if mode == "smart" else ""))
            submit.setEnabled(n > 0)

        def select(mode):
            for pub, b in choices.items():
                pending = self.items[pub]["state"] not in GOOD
                b.setChecked(b.isEnabled() and (mode == "all" or (mode == "pending" and pending)))
            update()

        for n, (pub, item) in enumerate(self.items.items()):
            b = choices[pub] = QCheckBox(pub.replace("&", "&&"))
            b.setEnabled(item["sample"] and item["deadline"] <= time())
            b.toggled.connect(update)
            grid.addWidget(b, n // 2, n % 2)
            b.setToolTip(status_text(item["state"]))
        select("all")
        if dialog.exec():
            self.launch([p for p, b in choices.items() if b.isChecked()], mode,
                        workers=workers.currentData(), sso_workers=sso.currentData())
        dialog.deleteLater()

    def details(self, pub):
        item = self.items[pub]
        dialog = QDialog(self)
        dialog.setWindowTitle("期刊记录 · " + pub)
        box = QVBoxLayout(dialog)
        box.setContentsMargins(22, 20, 22, 20)
        box.setSpacing(12)
        box.addWidget(label(pub, "font:bold 21px 'Segoe UI'"))
        box.addWidget(label("科大共享    /    " + status_text(item["state"]) + "    /    " + stamp(item["stamp"])))
        if item["state"] in EVIDENCE:
            box.addWidget(label(EVIDENCE[item["state"]], "color:#086c64"))
        grid = QGridLayout()
        grid.setHorizontalSpacing(18)
        for i, (title, value, moment) in enumerate(dimension_rows(item)):
            grid.addWidget(label(title, "color:#425c73"), i, 0)
            tone = "#ae3741" if value.startswith(("平台限流", "访问受限", "连接异常", "验证域异常")) else (
                "#98630e" if "待核实" in value or "待复核" in value else "#124560")
            grid.addWidget(label(value, f"font-weight:600;color:{tone}"), i, 1)
            grid.addWidget(label(moment, "color:#546d81"), i, 2)
        grid.setColumnStretch(1, 1)
        box.addLayout(grid)
        fixed = self.center.fixed_sample(pub)
        evidence = "订阅复核样本  ·  " + fixed["url"] if fixed else "暂无固定订阅样本，使用本批文章复核。"
        note = label(evidence, "color:#546d81")
        note.setWordWrap(True)
        note.setTextFormat(Qt.PlainText)
        note.setTextInteractionFlags(Qt.TextSelectableByMouse)
        box.addWidget(note)
        box.addWidget(label("以下仅为已收录期刊的检查记录，平台登录不保证每篇文章均可访问。", "color:#546d81"))
        scroller = QScrollArea()
        scroller.setWidgetResizable(True)
        content = QWidget()
        content.setObjectName("canvas")
        rows = QGridLayout(content)
        scroller.setWidget(content)
        rows.setAlignment(Qt.AlignTop)
        rows.setVerticalSpacing(10)
        rows.setColumnStretch(0, 1)
        for n, rec in enumerate(item["journals"]):
            name = label(rec["name"])
            name.setWordWrap(True)
            rows.addWidget(name, n, 0)
            rows.addWidget(label(stamp(rec["stamp"]), "color:#62778b"), n, 1)
            badge = label(status_text(rec["state"]), status_style(rec["state"]))
            badge.setFixedSize(90, 26)
            badge.setAlignment(Qt.AlignCenter)
            rows.addWidget(badge, n, 2)
            check = button("复核", "", lambda checked=False, j=rec["name"]: run(j))
            check.setEnabled(bool(rec["sample"] and self.records[pub].check.isEnabled()))
            rows.addWidget(check, n, 3)
        if not item["journals"]:
            rows.addWidget(label("暂无期刊记录"), 0, 0)

        def run(journal):
            dialog.accept()
            self.launch([pub], "check", journal)

        box.addWidget(scroller)
        box.addWidget(button("关闭", "", dialog.reject), 0, Qt.AlignRight)
        dialog.resize(680, min(680, 370 + 50 * len(item["journals"])))
        dialog.exec()
        dialog.deleteLater()


def main():
    if os.name == "nt":
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("WenXianYuan.Permissions")
    app = QApplication(sys.argv)
    app.setApplicationDisplayName(TITLE)
    app.setWindowIcon(icon("logo"))
    # A second launch only raises the existing window. No credentials or commands over IPC.
    name = "paper-permissions-" + hashlib.sha256(str(HOME).encode()).hexdigest()[:16]
    HOME.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(HOME / "desktop.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(0):
        client = QLocalSocket()
        client.connectToServer(name)
        if client.waitForConnected(1000):
            client.disconnectFromServer()
            return 0
        QMessageBox.warning(None, TITLE, "无法连接桌面权限中心，请稍后重试。")
        return 1
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.UserAccessOption)
    QLocalServer.removeServer(name)
    if not server.listen(name):
        QMessageBox.warning(None, TITLE, server.errorString())
        return 1
    try:
        center = Permissions()
        center.seed_catalog(center.downloads)
        win = Window(center)
    except Exception as exc:
        QMessageBox.critical(None, TITLE, "无法打开权限中心。\n" + str(exc))
        return 1

    def activate():
        while server.hasPendingConnections():
            server.nextPendingConnection().deleteLater()
        if win.isMinimized():
            win.showNormal()
        win.raise_()
        win.activateWindow()

    server.newConnection.connect(activate)
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
