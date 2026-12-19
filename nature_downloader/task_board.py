"""Desktop batch inbox. Only the worker owns the browser and the task reports."""
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import secrets

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSplitter,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from .jobs import paused, STATES, explanation, history, status_label
from .permission_launcher import start_job
from .permission_style import LimitCombo
from .planner import ROUTES
from .ustc import SHARED_BROWSER


def shared_browser(row):
    if row.get("profile"):
        return row["profile"] == "shared"
    return row.get("publisher") in SHARED_BROWSER


COLORS = {"ok":"#00745e", "held":"#945910", "needs_action":"#945910", "error":"#bb3049",
          "checking":"#1664b3", "running":"#1664b3", "ready":"#1664b3", "duplicate":"#65798a"}
PHASES = {"planned":"规划完成", "preflight":"集中认证", "preflight_complete":"认证结束",
          "downloading":"下载中", "complete":"任务结束", "stopped":"已停止"}


class DownloadLoad(QWidget):
    """Live slots during delivery, elapsed-time step chart afterwards."""
    def __init__(self):
        super().__init__()
        self.setFixedSize(154, 24)
        self.stats = {}
        self.limit = 1

    def paintEvent(self, event):
        painter = QPainter(self)
        fill, base = QColor("#008475"), QColor("#dbe9eb")
        width, height = self.width(), self.height()
        points = self.stats.get("timeline")
        if points and points[-1][0] > 0:
            painter.fillRect(self.rect(), base)
            scale = width / points[-1][0]
            for (start, count), (end, _) in zip(points, points[1:]):
                x = round(start * scale)
                h = round(height * count / self.limit)
                painter.fillRect(x, height - h, round(end * scale) - x, h, fill)
        else:
            for i in range(self.limit):
                x = i * width // self.limit
                painter.fillRect(x, 4, width // self.limit - 2, height - 8,
                                 fill if i < self.stats.get("active", 0) else base)
        painter.end()


def label(text="", style=""):
    w = QLabel(text)
    w.setTextFormat(Qt.PlainText)
    w.setStyleSheet(style)
    return w


def action(text, slot, primary=False):
    w = QPushButton(text)
    if primary:
        w.setObjectName("confirm")
    w.setCursor(Qt.PointingHandCursor)
    w.clicked.connect(slot)
    return w


def table(headings, widths):
    w = QTableWidget(0, len(headings))
    w.setHorizontalHeaderLabels(headings)
    w.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    w.horizontalHeader().setHighlightSections(False)
    w.verticalHeader().hide()
    w.verticalHeader().setDefaultSectionSize(37)
    w.setShowGrid(False)
    w.setEditTriggers(QAbstractItemView.NoEditTriggers)
    w.setSelectionBehavior(QAbstractItemView.SelectRows)
    w.setSelectionMode(QAbstractItemView.SingleSelection)
    w.setTextElideMode(Qt.ElideRight)
    for col, width in enumerate(widths):
        if width:
            w.setColumnWidth(col, width)
        else:
            w.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
    return w


def cell(w, row, col, text, color=None, tip=None):
    item = w.item(row, col)
    if item is None:
        item = QTableWidgetItem()
        w.setItem(row, col, item)
    item.setText(str(text))
    item.setToolTip(tip or str(text))
    item.setForeground(QColor(color or "#1a394d"))


class ImportDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("新建下载任务")
        self.resize(635, 430)
        self.source = None
        box = QVBoxLayout(self)
        box.setContentsMargins(23, 20, 23, 20)
        box.setSpacing(12)
        box.addWidget(label("导入文献清单", "font-size:20px;font-weight:bold"))
        box.addWidget(label("缺少入口时自动核对本地 PDF 和下载记录。确认计划后再认证和下载。"))
        tools = QHBoxLayout()
        tools.addWidget(action("选择文件", self.browse))
        self.file_label = label("PDF 文末引文、TXT、Markdown、CSV、TSV、Excel、JSON、RIS、BibTeX")
        tools.addWidget(self.file_label, 1)
        box.addLayout(tools)
        self.paste = QPlainTextEdit()
        self.paste.setPlaceholderText("也可以直接粘贴，每行一篇。支持 DOI、论文网址、arXiv 编号、题名或（年份）题名 — 作者 · 期刊。")
        box.addWidget(self.paste)
        self.lookup = QCheckBox("联网查询未匹配的 Semantic Scholar 论文 ID")
        self.lookup.setToolTip("仅向 Semantic Scholar 发送公开论文 ID。关闭时只匹配本地历史记录。")
        box.addWidget(self.lookup)
        self.lookup_titles = QCheckBox("联网匹配公开题名或作者、刊名、年卷页，含未公开内容时请取消勾选")
        self.lookup_titles.setChecked(True)
        self.lookup_titles.setToolTip("arXiv 题名发给 arXiv。其他题名或无题名引文的作者姓氏、刊名、年份、卷号和起始页发给 Crossref。")
        box.addWidget(self.lookup_titles)
        bottom = QHBoxLayout()
        bottom.addWidget(action("清空", self.reset))
        bottom.addStretch()
        bottom.addWidget(action("取消", self.reject))
        self.submit = action("生成计划", self.accept, True)
        bottom.addWidget(self.submit)
        box.addLayout(bottom)
        self.paste.textChanged.connect(self.validate)
        self.validate()

    def validate(self):
        self.submit.setEnabled(bool(self.source or self.paste.toPlainText().strip()))

    def reset(self):
        self.source = None
        self.file_label.setText("选择清单文件，或在下方粘贴")
        self.paste.setEnabled(True)
        self.paste.clear()
        self.validate()

    def browse(self):
        path, _ = QFileDialog.getOpenFileName(self, "选择文献清单", "",
            "文献清单或参考文献来源 (*.pdf *.txt *.md *.csv *.tsv *.xlsx *.json *.ris *.bib)")
        if path:
            self.source = Path(path)
            self.file_label.setText(self.source.name)
            self.paste.setEnabled(False)
            self.validate()


class TaskBoard(QWidget):
    def __init__(self, window):
        super().__init__(window)
        self.host = window
        self.home = window.center.home
        self.root = self.worker = self.importing = self.data = self.signature = None
        self.platform = ""
        self.filtered = []
        self.setObjectName("tasks")
        self.setAttribute(Qt.WA_StyledBackground)
        box = QVBoxLayout(self)
        box.setContentsMargins(22, 16, 22, 16)
        box.setSpacing(12)
        top = QHBoxLayout()
        self.history = LimitCombo()
        self.history.setMinimumWidth(175)
        self.history.setToolTip("选择当前任务或查看历史任务")
        self.history.currentIndexChanged.connect(self.select_task)
        top.addWidget(self.history, 1)
        self.create = action("＋ 新建任务", self.new)
        self.folder = action("打开目录", self.open_folder)
        self.workers = LimitCombo()
        self.workers.setToolTip("同时下载的论文总数上限。补办时使用单路。")
        for n in (14, 8, 6, 4, 2, 1):
            self.workers.addItem(f"上限 {n} 路", n)
        top.addWidget(self.workers)
        self.run = action("开始下载", self.launch, True)
        self.stop = action("停止任务", self.cancel)
        for w in (self.create, self.folder, self.run, self.stop):
            top.addWidget(w)
        box.addLayout(top)
        self.info = QFrame()
        self.info.setObjectName("taskInfo")
        status = QVBoxLayout(self.info)
        status.setContentsMargins(16, 13, 16, 13)
        header = QHBoxLayout()
        self.phase = label("", "color:#006e62;font-size:16px;font-weight:bold")
        self.overview = label("", "font-weight:600")
        header.addWidget(self.phase)
        header.addStretch()
        header.addWidget(self.overview)
        status.addLayout(header)
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(7)
        status.addWidget(self.bar)
        self.line = label("", "color:#435f76")
        self.line.setMinimumWidth(1)
        self.line.setWordWrap(True)
        status.addWidget(self.line)
        self.now = label("", "color:#006e62")
        self.now.setMinimumWidth(1)
        self.now.hide()
        status.addWidget(self.now)
        self.load = DownloadLoad()
        self.resources = label("", "color:#28566c")
        self.resources.setWordWrap(True)
        load_row = QHBoxLayout()
        load_row.addWidget(self.load)
        load_row.addWidget(self.resources, 1)
        status.addLayout(load_row)
        self.load.hide()
        self.resources.hide()
        self.tail = QCheckBox("自适应并行")
        self.tail.setObjectName("quantumOption")
        self.tail.setToolTip("各平台优先获得一页，之后按预计剩余耗时分配空闲页，总路数不超过所选上限。取消勾选可保持同平台逐篇下载。")
        self.tail.setChecked(True)
        self.tail.hide()
        options = QHBoxLayout()
        options.addWidget(self.tail)
        self.aps_pages, self.ieee_pages = LimitCombo(), LimitCombo()
        for name, combo in (("APS", self.aps_pages), ("IEEE", self.ieee_pages)):
            combo.setAccessibleName(f"{name} 自适应工作页上限")
            combo.addItem(f"{name} 跟随总上限", 14)
            for n in range(1, 14):
                combo.addItem(f"{name} 最多 {n} 页", n)
            combo.setToolTip("从单页起步，成功后逐步加页，异常时减速或暂停。两个平台与其他任务共用总上限。")
            combo.hide()
            self.tail.toggled.connect(combo.setEnabled)
            options.addWidget(combo)
        options.addStretch()
        status.addLayout(options)
        self.quantum = QCheckBox("Quantum 官网连接失败时，向 OpenAlex 查询公开 DOI，接收已核对 DOI 的 arXiv 作者版")
        self.quantum.hide()
        self.quantum.setObjectName("quantumOption")
        status.addWidget(self.quantum)
        box.addWidget(self.info)
        self.warning = label("", "color:#ac213b")
        self.warning.setWordWrap(True)
        self.warning.hide()
        box.addWidget(self.warning)
        self.empty = label("还没有下载任务\n\n点击「新建任务」导入文件或粘贴文献清单。\n生成计划后，可先查看平台分类和搁置原因。",
                           "color:#4a677c;font-size:15px")
        self.empty.setAlignment(Qt.AlignCenter)
        box.addWidget(self.empty, 1)
        self.split = QSplitter(Qt.Horizontal)
        self.split.setChildrenCollapsible(False)
        left, right = QWidget(), QWidget()
        self.split.addWidget(left)
        self.split.addWidget(right)
        self.split.setHandleWidth(12)
        for body, side in ((left, True), (right, False)):
            lay = QVBoxLayout(body)
            lay.setContentsMargins(0,0,0,0)
            controls = QHBoxLayout()
            controls.setContentsMargins(0,1,0,1)
            lay.addLayout(controls)
            if side:
                controls.addWidget(label("出版平台", "font-size:15px;font-weight:bold"))
                controls.addStretch()
                controls.addWidget(action("全部平台", self.clear_platform))
                self.platforms = table(["平台", "状态", "完成 / 总数"], [0, 95, 89])
                self.platforms.setMinimumWidth(280)
                self.platforms.setWordWrap(False)
                self.platforms.cellClicked.connect(self.select_platform)
                lay.addWidget(self.platforms)
            else:
                self.search = QLineEdit()
                self.search.setPlaceholderText("搜索题名、刊名、编号或 DOI")
                self.search.setClearButtonEnabled(True)
                self.search.textChanged.connect(self.filter_rows)
                controls.addWidget(self.search, 1)
                self.filter = LimitCombo()
                self.filter.addItem("全部状态", "")
                self.filter.addItem("未尝试", "paused")
                for key, text in STATES.items():
                    self.filter.addItem(text, key)
                self.filter.currentIndexChanged.connect(self.filter_rows)
                controls.addWidget(self.filter)
                self.articles = table(["编号", "文献 / 入口", "期刊", "平台", "状态", "说明"], [56,0,104,90,94,119])
                self.articles.horizontalHeader().setMinimumSectionSize(48)
                self.articles.cellDoubleClicked.connect(self.details)
                lay.addWidget(self.articles)
        self.split.setSizes([376, 702])
        self.split.setStretchFactor(1, 1)
        box.addWidget(self.split, 1)
        self.footer = label("", "color:#526f82")
        box.addWidget(self.footer)
        self.poll(None)

    def poll(self, live):
        finished = self.worker is not None and self.worker.poll() is not None
        if finished:
            code = self.worker.returncode
            self.worker = None
            if self.importing:
                root, self.importing = self.importing, None
                if code or not (root/"task.json").is_file():
                    self.warning.setText("导入失败，请检查文件格式。日志保存在 " + str(root))
                    self.warning.show()
                else:
                    self.root = root
                    self.reset_filters()
            elif code and (not (self.root/"task.json").exists() or (self.data or {}).get("phase") == "planned"):
                self.warning.setText("任务未能正常启动，请查看任务目录中的 task.log。")
                self.warning.show()
            self.signature = None
        if not self.isVisible() and not finished and self.host.isVisible():
            return
        active = Path(live["task_dir"]) if live and live.get("task_dir") else None
        paths = list(history(self.home))
        if active and active in paths and self.root != active:
            self.root = active
            self.reset_filters()
        if self.root not in paths:
            self.root = paths[0] if paths else None
        if paths != [self.history.itemData(i) for i in range(self.history.count())]:
            self.history.blockSignals(True)
            self.history.clear()
            for path in paths:
                try:
                    d = json.loads((path/"task.json").read_text("utf8"))
                    stamp = datetime.fromisoformat(d["created"]).astimezone().strftime("%m-%d %H:%M")
                    self.history.addItem(f"{d['name']}   ·   {d['total']} 篇   ·   {stamp}", path)
                except (OSError, ValueError, KeyError):
                    self.history.addItem(path.name, path)
            self.history.blockSignals(False)
        if self.root:
            self.history.blockSignals(True)
            self.history.setCurrentIndex(paths.index(self.root))
            self.history.blockSignals(False)
        busy = bool(live or self.worker or self.host.worker)
        self.create.setEnabled(not busy)
        self.workers.setEnabled(not busy)
        self.tail.setEnabled(not busy and self.workers.currentData() != 1)
        self.aps_pages.setEnabled(self.tail.isEnabled() and self.tail.isChecked())
        self.ieee_pages.setEnabled(self.tail.isEnabled() and self.tail.isChecked())
        self.quantum.setEnabled(not busy)
        self.history.setEnabled(not busy)
        self.folder.setEnabled(bool(self.root))
        self.stop.setVisible(bool(active and active == self.root))
        self.run.setVisible(not active)
        self.stop.setEnabled(not active or not (active / "cancel.request").exists())
        self.run.setEnabled(False)
        self.info.setVisible(bool(self.root or self.importing))
        self.split.setVisible(bool(self.root and not self.importing))
        self.empty.setVisible(not self.root and not self.importing)
        if self.importing:
            self.load.hide()
            self.resources.hide()
            self.now.hide()
            self.quantum.hide()
            self.tail.hide()
            self.aps_pages.hide()
            self.ieee_pages.hide()
            self.phase.setText("正在解析入口并归类平台")
            self.bar.setRange(0, 0)
            self.overview.clear()
            self.line.setText("只规划，不启动登录或下载。")
            return
        if not self.root:
            return
        try:
            path = self.root/"task.json"
            signature = (path, path.stat().st_mtime_ns, busy,
                         tuple((p, x["state"]) for p,x in self.host.items.items()))
            if self.signature != signature:
                self.data = json.loads(path.read_text("utf8"))
                self.render(active == self.root or bool(self.worker))
                self.signature = signature
        except (OSError, ValueError, KeyError):
            self.line.setText("任务记录暂时无法读取，稍后自动重试。")
            return
        counts = self.data["counts"]
        self.run.setEnabled(not busy and self.data["executable"] > counts.get("ok", 0))
        self.run.setText("无待下载" if self.data["executable"] == counts.get("ok", 0) else
                         "开始下载" if self.data["phase"] == "planned" else
                         "补办并续跑" if counts.get("needs_action") else "继续下载")

    def reset_filters(self):
        self.warning.hide()
        self.platform = ""
        self.quantum.setChecked(False)
        self.search.clear()
        self.filter.setCurrentIndex(0)
        self.signature = None

    def select_task(self):
        self.root = self.history.currentData()
        self.reset_filters()
        self.poll(self.host.task)

    def open_folder(self):
        if self.root:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.root)))

    def new(self):
        dialog = ImportDialog(self)
        if dialog.exec():
            try:
                root = self.host.center.downloads / "tasks" / (datetime.now().strftime("%Y%m%d-%H%M%S-")+secrets.token_hex(3))
                root.mkdir(parents=True)
                source = dialog.source
                if not source:
                    source = root / "粘贴清单.txt"
                    source.write_text(dialog.paste.toPlainText(), encoding="utf8")
                self.worker = start_job(root, source, lookup=dialog.lookup.isChecked(),
                                        lookup_titles=dialog.lookup_titles.isChecked())
                self.importing = root
                self.warning.hide()
                self.footer.clear()
                self.poll(None)
            except OSError as e:
                QMessageBox.warning(self, "导入失败", str(e))
        dialog.deleteLater()

    def launch(self):
        if not self.root or self.worker or self.host.task:
            return
        try:
            self.warning.hide()
            finish = bool(self.data["counts"].get("needs_action"))
            self.worker = start_job(self.root, finish=finish, workers=self.workers.currentData(), tail_parallel=self.tail.isChecked(),
                                    ieee_tail_pages=self.ieee_pages.currentData() if not self.ieee_pages.isHidden() else 14,
                                    aps_pages=self.aps_pages.currentData() if not self.aps_pages.isHidden() else 14,
                                    quantum_arxiv=self.quantum.isVisible() and self.quantum.isChecked())
            self.poll(None)
        except OSError as e:
            QMessageBox.warning(self, "启动失败", str(e))

    def cancel(self):
        if self.root and self.host.task and self.host.task.get("task_dir") == str(self.root):
            try:
                (self.root/"cancel.request").touch()
                self.stop.setEnabled(False)
            except OSError as e:
                QMessageBox.warning(self, "停止失败", str(e))

    def render_load(self, stats, limit, peak):
        self.load.setVisible(bool(stats))
        self.resources.setVisible(bool(stats))
        if not stats:
            return
        self.load.stats, self.load.limit = stats, max(1, limit)
        self.load.update()
        waiting = stats["waiting_profiles"]
        if self.active:
            prefix = (f"活跃 {len(stats['by_platform'])} 个平台    空闲 {stats['idle']} / {limit} 路"
                      f"    等待席位 {len(waiting)}")
        else:
            prefix = f"并行度随时间变化    上限 {limit} 路    单路 {stats['seconds_by_workers'].get('1', 0):.1f} 秒"
        self.resources.setText(prefix + f"    平均 {stats['average']:.2f} 路    峰值 {peak} 路"
                               f"    利用率 {stats['utilization']:.1%}")
        detail = ["下载阶段按时间加权，包含打开页面、等待响应及校验。利用率为平均路数除以上限。"]
        if waiting:
            detail.append("等待浏览器席位  " + "、".join(waiting))
        for pub, seconds in stats["profile_wait_seconds"].items():
            detail.append(f"{pub} 等待席位 {seconds:.1f} 秒")
        for n, seconds in sorted(stats["seconds_by_workers"].items(), key=lambda pair: int(pair[0])):
            detail.append(f"{n} 路    {seconds:.1f} 秒")
        self.load.setToolTip("\n".join(detail))
        self.resources.setToolTip(self.load.toolTip())

    def render(self, active):
        d = self.data
        phase = d["phase"]
        self.active = active and d["status"] == "running"
        current = d.get("current") if self.active else None
        self.phase.setText("上次运行中断" if d["status"] == "running" and not active else
                           "已停止" if d["status"] == "cancelled" else PHASES.get(phase, phase))
        stats = d.get("concurrency", {})
        self.render_load(stats, d.get("download_limit", 1), d.get("peak_downloads", 0))
        downloads = d.get("downloads",{}) if self.active else {}
        self.now.setVisible(bool(current or downloads))
        if downloads:
            desc = "    ".join(f"{p} · #{i}" for p,i in downloads.items())
            self.now.setToolTip(desc)
            desc = f"下载中 {len(downloads)} / {d['download_limit']} 路    " + desc
            self.now.setText(self.now.fontMetrics().elidedText(desc, Qt.ElideRight, max(self.width()-100, 480)))
        elif current:
            r = d["results"][current-1]
            desc = f"{r['publisher']}   ·   清单第 {current} 条    {r['title'] or r['url']}"
            self.now.setToolTip(desc)
            self.now.setText(self.now.fontMetrics().elidedText(desc, Qt.ElideRight, max(self.width()-100, 480)))
        counts = Counter(d["counts"])
        overview = f"共 {d['total']} 条    ·    {d['platforms']} 个平台    ·    可执行 {d['executable']} 篇"
        if d.get("completed_identifiers") or d.get("identifier_reviews"):
            overview += f"    ·    补全 {d['completed_identifiers']}    ·    待核对 {d['identifier_reviews']}"
        self.overview.setText(overview)
        self.bar.setRange(0, max(1,d["executable"]))
        self.bar.setValue(counts["ok"])
        self.bar.setToolTip("已下载或校验复用 / 可执行条目")
        paused_errors = Counter(r["status"] for r in d["results"] if paused(r))
        untried = sum(paused_errors.values())
        counts.subtract(paused_errors)
        self.line.setText(f"已下载 {counts['ok']} / {d['executable']}     ·     待补办 {counts['needs_action']}"
                          f"     ·     失败 {counts['error']}     ·     未尝试 {untried}     ·     搁置 {counts['held']}     ·     重复 {counts['duplicate']}")
        groups = defaultdict(list)
        for r in d["results"]:
            groups[r["publisher"]].append(r)
        pending = Counter(r["publisher"] for r in d["results"] if r["status"] not in {"ok","held","duplicate"})
        self.tail.setVisible(not self.active and not d["counts"].get("needs_action") and
                             max(pending["APS"],pending["IEEE Xplore"]) >= 3)
        self.aps_pages.setVisible(not self.tail.isHidden() and pending["APS"] >= 3)
        self.ieee_pages.setVisible(not self.tail.isHidden() and pending["IEEE Xplore"] >= 3)
        self.quantum.setVisible(not self.active and any(r["status"] not in ("ok","duplicate")
                                                       for r in groups.get("Quantum", [])))
        copies = sum(bool(r.get("fallback_url")) for r in d["results"])
        if copies:
            self.line.setText(self.line.text() + f"    ·    含作者版 {copies} 篇")
        if not stats and not self.active and d.get("peak_downloads",0)>1:
            self.overview.setText(self.overview.text()+f"    ·    峰值 {d['peak_downloads']} 路")
        order = {"shared":0, "browser":1, "individual":1, "public":2, "held":3}
        self.names = sorted(groups, key=lambda pub:(order[groups[pub][0]["route"]],pub))
        self.platforms.setRowCount(len(groups))
        for i, pub in enumerate(self.names):
            rows = groups[pub]
            kind = rows[0]["route"]
            route = ROUTES[kind]
            n = Counter(r["status"] for r in rows)
            total = len(rows)-n["duplicate"]
            status = route
            if kind in {"shared", "browser", "individual"}:
                status = "待复核"
            states = self.host.task.get("inflight", {}) if self.host.task else {}
            color = "#536c80"
            if kind == "held":
                status, color = "已搁置", COLORS["held"]
            elif self.active and pub in stats.get("waiting_profiles", ()):
                status, color = "等待席位", COLORS["held"]
            elif pub in downloads or any(r["index"] == current for r in rows) or (self.active and pub in states):
                status = "下载中" if phase == "downloading" else "等候登录" if states.get(pub) == "queued_sso" else "认证中"
                if phase == "downloading" and pub in stats.get("by_platform", {}):
                    status = f"下载中 {stats['by_platform'][pub]} 路"
                color = COLORS["running"]
            elif n["ok"] == total:
                status, color = "已完成", COLORS["ok"]
            elif n["needs_action"] or n["error"]:
                status = "待补办" if n["needs_action"] else "有失败"
                codes = {r.get("code") for r in rows}
                if "rate_limited" in codes:
                    status = "平台限流"
                elif "access_denied" in codes:
                    status = "访问受限"
                elif "verification_network_error" in codes:
                    status = "验证域异常"
                elif any(r.get("pause_reason") in {"ieee_anomalies", "delivery_anomalies"} for r in rows):
                    status = "连续异常"
                elif "article_entitlement" in codes:
                    status = "权益待核实"
                color = COLORS["needs_action"] if n["needs_action"] else COLORS["error"]
            elif n["ready"] and n["ready"] + n["ok"] == total:
                status = "公开入口" if kind == "public" else "本次已复核"
                if any(r.get("gate") == "sample" for r in rows):
                    status = "固定样本通过"
                elif all(r.get("gate") == "open" or r.get("access_kind") == "open"
                         for r in rows if r["status"] == "ready"):
                    status = "仅开放文章"
                color = COLORS["ok"]
            journals = sorted({r["journal"] for r in rows if r.get("journal")})
            profile = "共用浏览器" if shared_browser(rows[0]) else "独立浏览器"
            tip = f"{pub} · {route} · {profile}\n"+"\n".join(journals)
            if self.active and phase == "downloading":
                tip += f"\n在办及待下载 {n['ready']} 篇"
            tip += f"\n随平台暂停、未尝试 {sum(paused(r) for r in rows)} 篇"
            cell(self.platforms, i, 0, pub, tip=tip)
            cell(self.platforms, i, 1, status, color, tip)
            cell(self.platforms, i, 2, f"{n['ok']} / {total}" if kind != "held" else f"{total} 条")
        if self.platform in self.names:
            self.platforms.selectRow(self.names.index(self.platform))
        else:
            self.platforms.clearSelection()
        self.filter_rows()

    def select_platform(self, row, col):
        self.platform = self.names[row]
        self.filter_rows()

    def clear_platform(self):
        self.platform = ""
        self.platforms.clearSelection()
        self.filter_rows()

    def state(self, row):
        d = self.data
        if self.active and row["index"] in d.get("downloads",{}).values():
            return "running"
        if self.active and row["index"] in d.get("checking", ()) and row["status"] == "pending":
            return "checking"
        if self.active and row["index"] == d.get("current") and row["status"] in ("pending","ready"):
            return "running" if d["phase"] == "downloading" else "checking"
        return "paused" if paused(row) else row["status"]

    def filter_rows(self):
        if not self.data:
            return
        query, status = self.search.text().strip().casefold(), self.filter.currentData()
        by_index = {r["index"]:r for r in self.data["results"]}
        self.filtered = [r for r in self.data["results"]
                         if (not self.platform or r["publisher"] == self.platform)
                         and (not status or self.state(r) == status)
                         and (not query or any(query in str(r.get(k,"")).casefold()
                             for k in ("publisher","title","citation","author","ref","journal","url","index","index_url","candidate_url","identifier_source")))]
        w = self.articles
        w.setUpdatesEnabled(False)
        w.setRowCount(len(self.filtered))
        for i,r in enumerate(self.filtered):
            title = r["title"] or r.get("citation") or r["url"] or "未识别题名"
            status = self.state(r)
            note = explanation(r)
            trigger = by_index.get(r.get("stopped_by"))
            if trigger:
                note = f"因原编号 {trigger['ref']} 暂停"
                if trigger.get("ieee_stage"):
                    note = f"IEEE 暂停 · HTTP {trigger['http_status']}（原编号 {trigger['ref']}）"
            hint = f"第 {r['index']} 条 · {r['publisher']} · {ROUTES[r['route']]}\n{title}\n{r['url']}\n{note}"
            if denial := (trigger or r).get("ieee_denial"):
                hint += (f"\n拒绝时近 10 / 30 秒阅读器启动次数 "
                         f"{denial['starts_10s']} / {denial['starts_30s']}")
            for j, text in enumerate((r["ref"],title,r["journal"] or "—",r["publisher"],
                                      status_label(r, status),note)):
                cell(w,i,j,text, COLORS.get(status) if j == 4 else None, hint)
        w.setUpdatesEnabled(True)
        planned = [r for r in self.data["results"] if r["status"] not in {"duplicate", "held"}]
        counts = Counter(r["route"] for r in planned)
        shared = sum(shared_browser(r) for r in planned)
        self.footer.setText(f"{self.platform or '全部平台'} · 显示 {len(self.filtered)} 条    /    "
                            f"科大认证 {counts['shared']}   公开免费 {counts['public']}   "
                            f"单独复核 {counts['browser'] + counts['individual']}    /    "
                            f"共用浏览器 {shared}   独立浏览器 {len(planned) - shared}"
                            "      双击文献查看详情")

    def details(self, row, col):
        r = self.filtered[row]
        d = QDialog(self)
        d.setWindowTitle("文献详情")
        box = QVBoxLayout(d)
        body = QPlainTextEdit()
        body.setReadOnly(True)
        body.setPlainText("\n\n".join(str(t) for t in (
            f"清单第 {r['index']} 条    原编号 {r['ref']}    {status_label(r, self.state(r))}",
            f"来源 PDF 第 {r['reference_page']} 页" if r.get("reference_page") else "",
            r.get("citation"),
            r["title"],r["journal"],f"{r['publisher']}    {ROUTES[r['route']]}",
            r.get("index_url"),r["url"],r.get("fallback_url"),r.get("source_url"),r.get("history_url"),
            r.get("identifier_source"),
            f"待核对入口  {r['candidate_url']}" if r.get("candidate_url") else "",
            f"原入口  {r['original_url']}" if r.get("original_url") else "",
            explanation(r),r.get("code"),r.get("path")) if t))
        box.addWidget(body)
        box.addWidget(action("关闭", d.accept), 0, Qt.AlignRight)
        d.resize(570,380)
        d.exec()
        d.deleteLater()
