"""Painted assets and native widget styles for the desktop permissions window."""
from functools import lru_cache

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QComboBox, QListView, QWidget

MARKS = {
    "ACM Digital Library": ("acm", "#087da1", "#e2f5fa"),
    "AIP Publishing": ("AIP", "#245091", "#e6eefb"),
    "APS": ("APS", "#0768ae", "#e2f1fc"),
    "IEEE Xplore": ("IEEE", "#006695", "#ddf1fa"),
    "IOPscience": ("IOP", "#007c77", "#def4f0"),
    "Nature": ("n", "#263348", "#e9edf3"),
    "Optica Publishing Group": ("O", "#c32c49", "#fce8eb"),
    "Oxford Academic": ("OX", "#2d407e", "#e9ecfa"),
    "Science": ("S", "#b92237", "#fce6e9"),
    "ScienceDirect": ("SD", "#c45319", "#ffeddf"),
    "Springer Nature Link": ("SN", "#12619a", "#e3f1fa"),
    "Taylor & Francis": ("T&F", "#1652a7", "#e5edfc"),
    "Wiley Online Library": ("W", "#25323e", "#e9edf1"),
    "World Scientific": ("WS", "#544c92", "#efebff"),
}
PATHS = {
    "login": "M13 4h7v16h-7 M3 12h12 M10 7l5 5-5 5",
    "verify": "M4 8V4h4 M16 4h4v4 M20 16v4h-4 M8 20H4v-4 M7 12l3 3 7-7",
    "unknown": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M9 9a3 3 0 1 1 5 2.2q-2 1-2 3 M12 17v.2",
    "grid": "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z",
    "shield": "M12 2l8 3v6q0 7-8 11-8-4-8-11V5z M8.5 11.5l2.4 2.4 4.9-5",
    "book": "M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14",
    "clock": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 6v6l4 2",
    "alert": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 7v6m0 4v-.4",
    "sync": "M20 10a8.2 8.2 0 0 0-14-4L3 9m0-6v6h6 M4 14a8.2 8.2 0 0 0 14 4l3-3m0 6v-6h-6",
    "info": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M12 11v6m0-10v.4",
    "next": "M9 6l6 6-6 6",
    "down": "M6 9l6 6 6-6",
    "check": "M4 12l5.5 5.5L20 6",
}
LOGO = """<svg width="64" height="64" xmlns="http://www.w3.org/2000/svg">
<rect x="0" y="0" width="64" height="64" rx="17" fill="#0b756e"/>
<path d="M12 15Q22 13 30 19V50Q22 44 12 46Z" fill="#effffd"/>
<path d="M34 19Q42 13 52 15V28L34 43Z" fill="#9cf3df"/>
<path d="M36 45l5 5 13-14" stroke="#fff" stroke-width="4.5" fill="none"
stroke-linejoin="round" stroke-linecap="round"/></svg>"""


@lru_cache(None)
def icon(name, color="#507085"):
    svg = LOGO if name == "logo" else (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24">'
        f'<path fill="none" stroke="{color}" stroke-width="1.9" stroke-linecap="round" '
        f'stroke-linejoin="round" d="{PATHS[name]}"/></svg>')
    renderer = QSvgRenderer(svg.encode())
    size = 256 if name == "logo" else 72
    pix = QPixmap(size, size)
    pix.fill(Qt.transparent)
    with QPainter(pix) as painter:
        renderer.render(painter)
    return QIcon(pix)


class LimitCombo(QComboBox):
    """Use the same light menu and arrow across Windows color schemes."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setView(QListView(self))

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        icon("down", "#3e6376").paint(painter, self.width() - 21, (self.height() - 14) // 2, 14, 14)
        painter.end()


class Banner(QWidget):
    def paintEvent(self, event):
        with QPainter(self) as p:
            w, h = self.width(), self.height()
            g = QLinearGradient(0, 0, w, h)
            g.setColorAt(0, "#10283e")
            g.setColorAt(0.56, "#123d50")
            g.setColorAt(1, "#0f555b")
            p.fillRect(self.rect(), g)
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(QPen(QColor(90, 219, 207, 39), 0.8))
            for i in range(19):
                path = QPainterPath()
                path.moveTo(w * .29, h + 6)
                path.cubicTo(w * .49, h - i * 6, w * .49, -35 + i * 10, w * .74, -8)
                p.drawPath(path)


STYLE = """
QWidget { color:#182f44; font-family:'Microsoft YaHei UI'; font-size:13px }
QWidget#window,QWidget#tasks,QDialog { background:#f3f6fa }
QWidget#queueBar { background:#e8f1f7 }
QPushButton#section { color:#baf9e9; background:#1d4e59; border:1px solid #468981;
                       padding:5px 10px; border-radius:6px; font-weight:600 }
QPushButton#section:hover { background:#276967; color:white }
QSplitter::handle:horizontal { background:#f3f6fa; border:0 }
QSplitter::handle:horizontal:hover { background:#dbe9ef }
QCheckBox#quantumOption::indicator:unchecked { background:white; border:1px solid #7298ac; border-radius:3px }
QFrame#taskInfo { background:white; border:1px solid #dbe5ec; border-radius:10px }
QProgressBar { background:#e9eff5; border:none; border-radius:3px }
QProgressBar::chunk { background:#149780; border-radius:3px }
QLineEdit, QPlainTextEdit { background:white; color:#183449; border:1px solid #c4d5df;
                            border-radius:6px; padding:6px; selection-background-color:#c0efe5;
                            selection-color:#105448 }
QTableWidget { background:#fff; color:#1a394d; border:1px solid #dce6ec; border-radius:8px;
               selection-background-color:#dff5ee; selection-color:#00594e; outline:0 }
QTableWidget::item { border-bottom:1px solid #edf2f6; padding:0 5px }
QTableWidget::item:hover { background:#f1fbf8 }
QHeaderView { background:#e5edf4; border:0 }
QHeaderView::section { background:#e5edf4; color:#35536a; border:none;
                       padding:7px 5px; font-weight:600 }
QWidget#tasks QScrollBar:vertical { background:#f1f5f8; width:10px; margin:0 }
QWidget#tasks QScrollBar::handle:vertical { background:#a8bfcd; min-height:24px; border-radius:5px }
QWidget#tasks QScrollBar::add-line:vertical, QWidget#tasks QScrollBar::sub-line:vertical { height:0 }
QWidget#tasks QScrollBar::add-page:vertical, QWidget#tasks QScrollBar::sub-page:vertical { background:transparent }
QPushButton#target { padding:6px; font:600 13px 'Segoe UI' }
QScrollArea, QWidget#canvas { background:transparent; border:0 }
QLabel { background:transparent; border:none }
QPushButton { background:#fff; color:#245069; border:1px solid #d8e2e9; border-radius:7px;
              padding:6px 12px; font-weight:500 }
QPushButton:hover { background:#edf9f7; border-color:#82c4bc; color:#02695f }
QPushButton:pressed { background:#d6f2ed }
QPushButton:disabled { background:#f6f8fa; border-color:#e7ebef; color:#94a6b3 }
QPushButton:focus { border:1px solid #16a398 }
QPushButton#top { background:rgba(255,255,255,18);color:#f1fffd;border:1px solid rgba(211,255,251,107);
                  padding:10px 16px; font-size:14px; border-radius:9px }
QPushButton#top:hover { background:rgba(255,255,255,40) }
QPushButton#primary { background:#82ecce;color:#0b423f; border:none; padding:11px 18px;
                      font-weight:bold; font-size:14px; border-radius:9px }
QPushButton#primary:hover { background:#a4f8e0 }
QPushButton#login { color:#087568; border-color:#c4ded9; padding:5px 13px }
QPushButton#login:disabled { color:#9daeb5; border-color:#e9edf0 }
QPushButton#sync { padding:0;border:0; background:transparent }
QPushButton#sync:hover {background:#eaf2f6}
QComboBox { background:#ffffff; color:#183449; border:1px solid #b9cbd8;
            border-radius:6px; padding:5px 9px; min-height:18px }
QComboBox:hover, QComboBox:focus, QComboBox:on { border-color:#178977; background:#f7fffd }
QComboBox:disabled { background:#e9eff4; border-color:#cddae3; color:#536878 }
QComboBox::drop-down { width:22px; border:0; background:transparent }
QComboBox::down-arrow { image:none }
QComboBox QAbstractItemView { background:#ffffff; color:#183449; border:1px solid #b9cbd8;
                              selection-background-color:#d9f5ee; selection-color:#005c52;
                              outline:0; padding:3px }
QComboBox QAbstractItemView::item { min-height:26px; padding:2px 6px; border-radius:4px }
QComboBox QAbstractItemView::item:selected, QComboBox QAbstractItemView::item:hover {
    background:#d9f5ee; color:#005c52 }
QPushButton#record { background:white; border:1px solid #e3e9ef; border-radius:11px; text-align:left }
QPushButton#record:hover { border-color:#9accc6; background:#fbfefe }
QPushButton#record[current="true"] { border:2px solid #17a38e; background:#f0fbf9 }
QPushButton#record:focus { border-color:#2a9990 }
QPushButton#confirm { background:#09796c;color:white;padding:8px 20px;border:none }
QPushButton#confirm:hover { background:#086358 }
QPushButton#confirm:disabled { background:#b2c4c8 }
QCheckBox { spacing:8px; padding:6px }
QCheckBox:checked { color:#00675f; background:#e6f5f2; border-radius:6px }
QToolTip { background:white; color:#183449; padding:5px; border:1px solid #ccdbe2 }
"""
