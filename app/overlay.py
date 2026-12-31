# -*- coding: utf-8 -*-
"""浅色置顶回复助手：回复建议和独立设置页。发送始终由用户确认。"""
import os
import threading
from datetime import datetime
from math import isfinite
from types import SimpleNamespace

from PySide6.QtCore import QObject, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPalette
from PySide6.QtWidgets import (
    QApplication, QFileDialog, QFrame, QHBoxLayout, QPushButton, QSizeGrip, QSizePolicy,
    QDialog, QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CardWidget, CheckBox, ComboBox, EditableComboBox, FluentIcon as FIF,
    HyperlinkButton, IndeterminateProgressBar, LineEdit, PasswordLineEdit, PlainTextEdit,
    PrimaryPushButton, PushButton, ScrollArea, SpinBox, SwitchButton, Theme, TransparentToolButton,
    setCustomStyleSheet, setFont, setTheme, setThemeColor,
)

from app import config_transfer, i18n, settings
from app.version import VERSION
from core.rubric import LABELS, ordered
import time
from core import jev_client, llm, providers, runtime, timing
from core.questions import CHOICE_LABELS
from app.i18n import LANGUAGES, PERSONA_PLACEHOLDER, T, bind

_LOG_LINES = 300
_INK = "#191f1c"          # 标题墨色
_INK_SOFT = "#263e32"     # 卡片小标题
_BODY = "#303b35"         # 正文
_MUTED = "#5e6c64"        # 辅助说明
_FAINT = "#78847d"        # 占位文案
_ACCENT = "#087a45"
_LINE = "#e0e7e2"
_ACCENT_BG = "#e4f8e9"    # 推荐候选 / 人设卡的浅绿底
_PERSONA_MAX = 6000       # 人设硬上限（docs/ARCHITECTURE-PERSONA-V2.md §4.1；settings._PERSONA_LIMIT 同值）


def _choice(answers, name):
    return T(CHOICE_LABELS[name].get((answers.get(name) or {}).get("choice"), "暂未判断"))


class _FitCombo(ComboBox):
    """长名字不撑开窄布局。按钮上按当前宽度省略；条目仍是全文，findText 靠它。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._full = ""
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)

    def setText(self, text):
        self._full = text or ""
        QPushButton.setText(self, self._elide(self._full))
        if self._full and self.text() != self._full:
            self.setToolTip(self._full)

    def setPlaceholderText(self, text):
        index = self.currentIndex()
        super().setPlaceholderText(text)
        # Fluent ComboBox 会连第 0 项一起覆盖；重译占位文案时保留当前会话。
        if index >= 0:
            self.setCurrentIndex(index)
            self.setText(self.itemText(index))

    def minimumSizeHint(self):
        hint = QPushButton.minimumSizeHint(self)
        return QSize(48, hint.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        shown = self._elide(self._full)
        if shown != self.text():
            QPushButton.setText(self, shown)
        if self._full and shown != self._full:
            self.setToolTip(self._full)

    def _elide(self, text):
        # 右侧箭头大约 28px。还没排上版时先按一个窄宽度省略，避免最小宽度被整句名字撑开。
        avail = self.width() - 36 if self.width() > 64 else 120
        return self.fontMetrics().elidedText(text, Qt.ElideRight, max(24, avail))


def _label(text="", size=14, color=None, bold=False, parent=None):
    label = BodyLabel(text, parent)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setMinimumWidth(0)
    label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
    setFont(label, size, QFont.DemiBold if bold else QFont.Normal)
    if color:
        qss = f"BodyLabel {{ color: {color}; background: transparent; }}"
        setCustomStyleSheet(label, qss, qss)
    return label


def _tlabel(source, *args, **kwargs):
    return bind(_label("", *args, **kwargs), source)


def _tool(icon, title, callback, parent=None):
    button = TransparentToolButton(icon, parent)
    button.setFixedSize(32, 32)
    bind(button, title, "setToolTip")
    bind(button, title, "setAccessibleName")
    button.clicked.connect(callback)
    return button


def _hairline(parent=None):
    """1px 分隔线：标题栏、页脚与内容区之间的轻分隔。"""
    line = QFrame(parent)
    line.setFixedHeight(1)
    line.setAttribute(Qt.WA_TransparentForMouseEvents)
    line.setStyleSheet(f"QFrame {{ background: {_LINE}; border: none; }}")
    return line


def _style_persona_editor(editor):
    """人设多行编辑器：白底圆角、细边、绿色焦点边；占位模板用淡灰，不抢正文。"""
    qss = (
        "PlainTextEdit { color: #222c26; background: #ffffff; border: 1px solid #d6e1da;"
        " border-radius: 10px; padding: 8px 10px; selection-background-color: #b5f2c9; }"
        "PlainTextEdit:hover { border: 1px solid #b9d6c4; background: #ffffff; }"
        "PlainTextEdit:focus { border: 1px solid #07c160; background: #ffffff; }"
    )
    setCustomStyleSheet(editor, qss, qss)
    palette = editor.palette()
    palette.setColor(QPalette.PlaceholderText, QColor(_FAINT))
    editor.setPalette(palette)


class _Surface(CardWidget):
    def __init__(self, parent=None, accent=False):
        self.accent = accent
        super().__init__(parent)
        self.setBorderRadius(14)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def _normalBackgroundColor(self):
        return QColor(_ACCENT_BG if self.accent else "#ffffff")

    def _hoverBackgroundColor(self):
        return self._normalBackgroundColor()

    def _pressedBackgroundColor(self):
        return self._normalBackgroundColor()


class _Pill(QWidget):
    """圆角胶囊：底色自己画（真圆角），里面放一个可绑定文字的标签；换状态时底色和字色一起换。"""

    def __init__(self, label, bg="#e8eeea", fit=False, padding=(10, 5), parent=None):
        super().__init__(parent)
        self.label = label
        self._bg = QColor(bg)
        row = QHBoxLayout(self)
        row.setContentsMargins(padding[0], padding[1], padding[0], padding[1])
        row.setSpacing(0)
        row.addWidget(label)
        # fit=True：小标签按文字宽度收缩；fit=False：状态条占满一行、按内容换行撑高
        self.setSizePolicy(QSizePolicy.Maximum if fit else QSizePolicy.Expanding,
                           QSizePolicy.Fixed if fit else QSizePolicy.Minimum)

    def set_colors(self, fg, bg):
        self._bg = QColor(bg)
        qss = f"BodyLabel {{ color: {fg}; background: transparent; }}"
        setCustomStyleSheet(self.label, qss, qss)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(self._bg)
        radius = self.height() / 2
        painter.drawRoundedRect(QRectF(self.rect()), radius, radius)


class _Fetched(QObject):
    """取模型列表的后台线程 → 主线程：哪一组（SimpleNamespace）、取回来的模型 id、失败原因（成功是空串）。
    Qt 不让跨线程碰控件，信号是跨线程唯一干净的路。"""
    done = Signal(object, list, str)


class _TitleBar(QWidget):
    """只有标题栏可拖动，选择正文或按按钮不会意外移动窗口。"""
    def __init__(self, parent):
        super().__init__(parent)
        self._drag = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag = event.globalPosition().toPoint() - self.window().pos()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag is not None and event.buttons() & Qt.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._drag)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._drag = None
        super().mouseReleaseEvent(event)


class _MainWindow(QWidget):
    """窗口大小变了就叫 Overlay 重新排布；断点没跨过时 _relayout 自己不做事，这里不用防抖。"""
    def __init__(self, relayout):
        super().__init__()
        self._relayout = relayout

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout(event.size().width(), event.size().height())


class _ReplyCard(_Surface):
    def __init__(self, owner, index, level, primary=False, local=False):
        super().__init__(accent=primary)
        self.box = QVBoxLayout(self)
        self.box.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(8)
        fg, bg, hint = {
            "high": ("#006b36", "#b7f4c9", "接住情绪，表达得体"),
            "medium": ("#45584d", "#e8eeea", "表达平实，可以再贴近对方一些"),
            "low": ("#a34327", "#ffeadf", "可能让对方不舒服，建议改写"),
            "unrated": (_MUTED, "#eef1ef", "暂时无法判断这条回复")
        }[level]
        title = LABELS[level]
        tag = _Pill(_label(title, 12, fg, True), bg, fit=True, padding=(10, 4))
        tag.setToolTip(hint)
        top.addWidget(tag)
        if local:
            top.addWidget(_label("本地备选", 11, _MUTED))
        elif level == "low":
            top.addWidget(_label("建议改写", 11, fg))
        top.addStretch(1)
        self.copyButton = _tool(FIF.COPY, "复制这条回复", lambda: owner._copy(index), self)
        self.copyButton.setFixedSize(28, 28)
        top.addWidget(self.copyButton)
        self.fillButton = bind((PrimaryPushButton if primary else PushButton)("", self), "填入")
        self.fillButton.setAccessibleName("填入" + title + "回复")
        self.fillButton.clicked.connect(lambda: owner._fill(index))
        self.fillButton.setFixedHeight(30)
        top.addWidget(self.fillButton)
        self.box.addLayout(top)
        self.text = _label(owner.cands[index], 16, _INK)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.box.addWidget(self.text)
        self.set_compact(owner._compact)

    def set_available(self, enabled):
        self.fillButton.setEnabled(enabled)
        self.copyButton.setEnabled(enabled)

    def set_compact(self, compact):
        if compact:
            self.box.setContentsMargins(12, 9, 12, 10)
        else:
            self.box.setContentsMargins(16, 10, 16, 13)
        self.fillButton.setMinimumWidth(58 if compact else 68)


class Overlay:
    def __init__(self, on_fill, on_toggle_capture=None, result_of=None,
                 on_toggle_debug=None, on_language_changed=None, on_refresh=None,
                 on_clear_archive=None, on_backfill_toggle=None, on_delete_archive=None, on_rebuild=None,
                 on_profiles=None):
        """result_of(会话名) → 那个会话上次的结果或 None；切着看别的会话时用它把旧结果放回来。
        on_toggle_debug(开不开) → 开关调试视图那个独立窗口。
        on_refresh() → 主界面「刷新」按钮：用当前会话已有记录重新生成回复建议。
        on_clear_archive() → 设置页「清空聊天存档」：清掉本地存档，返回删掉的会话数。
        on_backfill_toggle(active) → 主界面「补录历史」按钮：手动向上滚动时把旧消息合并进存档。"""
        self.app = QApplication.instance() or QApplication([])
        if self.app.platformName() == "offscreen" and os.name == "nt":
            from PySide6.QtGui import QFontDatabase
            for font in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "seguiemj.ttf"):
                QFontDatabase.addApplicationFont(os.path.join(os.environ["WINDIR"], "Fonts", font))
            self.app.setFont(QFont("Microsoft YaHei UI", 10))
        setTheme(Theme.LIGHT)
        setThemeColor("#07c160", save=False)
        self.on_fill = on_fill
        self.reply_recipient = None
        self.on_toggle_capture = on_toggle_capture
        self.on_toggle_debug = on_toggle_debug
        self.on_language_changed = on_language_changed
        self.on_refresh = on_refresh
        self.on_profiles = on_profiles
        self.on_clear_archive = on_clear_archive
        self.on_delete_archive = on_delete_archive
        self.on_rebuild = on_rebuild
        self.on_backfill_toggle = on_backfill_toggle
        self._backfilling = False
        self.result_of = result_of
        self.cands = []
        self._sampleAction = None
        self.cards = []
        self._busy = False
        self._current = False
        self._compact = None  # 断点模式：None 保证 _relayout 第一次调用必定生效
        self._pageLayouts = []
        self._hintLabels = []
        self.feeds = {}  # {会话名: [(who, name, text, timestamp)]}，换语言只重画说话人标签
        self._feed_entries = []
        self.counts = {}  # {会话名: 消息条数}
        self.hers = {}  # {会话名: 对方最近一句}
        self._chat = ""  # 微信当前开着的会话
        self._shown = ""  # 界面上正在看的会话（浏览时和上面不一样）
        self.win = _MainWindow(self._relayout)
        self.win.setObjectName("assistantWindow")
        self.app.setApplicationDisplayName("高情商回复")
        self.win.setWindowTitle("高情商回复")
        self.win.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.win.setStyleSheet(
            "QWidget#assistantWindow { background: #f3f5f4; border: 1px solid #dce4df; border-radius: 14px; }"
        )
        self.win.setMinimumWidth(320)
        self.win.setMaximumWidth(640)
        outer = QVBoxLayout(self.win)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)
        header = _TitleBar(self.win)
        title = QHBoxLayout(header)
        title.setContentsMargins(16, 12, 10, 11)
        title.setSpacing(8)
        # 品牌圆标 + 两行标题：窄宽度时只收起副标题，圆标和名字保留
        brand_text = _label("EQ", 13, "#ffffff", True)
        brand_text.setAlignment(Qt.AlignCenter)
        brand_text.setWordWrap(False)
        brand_text.setAttribute(Qt.WA_TransparentForMouseEvents)
        brand = _Pill(brand_text, "#07c160", fit=True, padding=(0, 0))
        brand.setFixedSize(36, 36)
        brand.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.brand = brand
        title.addWidget(brand)
        names = QVBoxLayout()
        names.setContentsMargins(0, 0, 0, 0)
        names.setSpacing(0)
        name = _label("高情商回复", 17, _INK, True)
        name.setWordWrap(False)
        name.setAttribute(Qt.WA_TransparentForMouseEvents)
        names.addWidget(name)
        self.subtitle = _label("微信聊天助手", 11, _MUTED)
        self.subtitle.setAttribute(Qt.WA_TransparentForMouseEvents)
        names.addWidget(self.subtitle)
        title.addLayout(names, 1)
        self.captureSwitch = SwitchButton(header)
        bind(self.captureSwitch, "采集中", "setOnText")
        bind(self.captureSwitch, "已暂停", "setOffText")
        bind(self.captureSwitch, "开启或暂停采集", "setToolTip")
        bind(self.captureSwitch, "开启或暂停采集", "setAccessibleName")
        self.captureSwitch.setChecked(True)
        self.captureSwitch.checkedChanged.connect(self._capture_toggled)
        title.addWidget(self.captureSwitch)
        self.settingsButton = _tool(FIF.SETTING, "设置", self.open_settings, header)
        title.addWidget(self.settingsButton)
        title.addWidget(_tool(FIF.REMOVE, "最小化", self.win.showMinimized, header))
        title.addWidget(_tool(FIF.CLOSE, "关闭助手", self.win.close, header))
        outer.addWidget(header)
        outer.addWidget(_hairline())
        self.updateBar = QWidget(self.win)
        update_row = QHBoxLayout(self.updateBar)
        update_row.setContentsMargins(18, 4, 8, 4)
        update_row.setSpacing(8)
        self.updateLabel = _label("", 12, _ACCENT, True)
        update_row.addWidget(self.updateLabel, 1)
        self.updateLink = bind(HyperlinkButton("", "", self.updateBar), "去下载")
        self.updateLink.setFixedHeight(24)
        update_row.addWidget(self.updateLink)
        closeUpdate = TransparentToolButton(FIF.CLOSE, self.updateBar)
        closeUpdate.setFixedSize(20, 20)
        bind(closeUpdate, "关闭更新提示", "setToolTip")
        bind(closeUpdate, "关闭更新提示", "setAccessibleName")
        closeUpdate.clicked.connect(lambda: self.updateBar.hide())
        update_row.addWidget(closeUpdate)
        self.updateBar.setFixedHeight(32)
        self.updateBar.hide()
        outer.addWidget(self.updateBar)
        self.pages = QStackedWidget(self.win)
        outer.addWidget(self.pages, 1)
        self._build_home()
        self._build_settings()
        outer.addWidget(_hairline())
        footer = QHBoxLayout()
        footer.setContentsMargins(18, 8, 6, 8)
        footer.setSpacing(6)
        footer.addWidget(_tlabel(lambda: f"{T('仅填入输入框 · 发送由你确认')} · v{VERSION}", 11, _MUTED), 1)
        grip = QSizeGrip(self.win)
        grip.setFixedSize(16, 16)
        footer.addWidget(grip, 0, Qt.AlignBottom)
        outer.addLayout(footer)
        screen = self.app.primaryScreen().availableGeometry()
        self.win.setMinimumHeight(min(360, screen.height() - 32))
        self.win.resize(min(460, screen.width() - 32), min(820, screen.height() - 48))
        self.win.move(screen.right() - self.win.width() - 20, screen.top() + 24)
        self._relayout(self.win.width(), self.win.height())  # resizeEvent 补不到构造时这一次
        self.set_status("等待新消息" if settings.has_key() else "需要配置模型",
                        "idle" if settings.has_key() else "warning")
        self.win.show()

    def _scroll_page(self):
        scroll = ScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        scroll.viewport().setAutoFillBackground(False)
        content = QWidget()
        content.setObjectName("pageContent")
        content.setStyleSheet("QWidget#pageContent { background: transparent; }")
        layout = QVBoxLayout(content)
        layout.setContentsMargins(20, 8, 20, 12)
        layout.setSpacing(10)
        scroll.setWidget(content)
        self.pages.addWidget(scroll)
        self._pageLayouts.append(layout)
        return scroll, layout

    def _relayout(self, w, h):
        """宽度跨过断点才重新摆布局（省事）；高度每次都重算，反正只是设个定高。"""
        compact = w < 400
        if compact != self._compact:
            self._compact = compact
            self._apply_compact(compact)
        self.feed.setFixedHeight(max(100, min(240, int(h * 0.25))))

    def _apply_compact(self, compact):
        """紧凑/常规两套间距和可见性；断点没变时不会被调用。"""
        self.brand.setVisible(not compact)
        self.subtitle.setVisible(not compact)
        bind(self.captureSwitch, lambda: "" if self._compact else T("采集中"), "setOnText")
        bind(self.captureSwitch, lambda: "" if self._compact else T("已暂停"), "setOffText")
        for label in self._hintLabels:
            label.setVisible(not compact)
        self.referenceNote.setVisible(bool(self.cands) and not compact)
        self._sync_model_fields()
        margins = (12, 8, 12, 12) if compact else (20, 8, 20, 12)
        for layout in self._pageLayouts:
            layout.setContentsMargins(*margins)
        for card in self.cards:
            card.set_compact(compact)

    def _build_home(self):
        self.home, body = self._scroll_page()
        heading = QHBoxLayout()
        heading.setSpacing(8)
        heading.addWidget(_tlabel("回复建议", 23, _INK, True), 1)
        self.updated = _label("", 11, _MUTED)
        self.updated.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        heading.addWidget(self.updated)
        self.refreshButton = bind(PushButton(FIF.SYNC, ""), "刷新")
        bind(self.refreshButton, "用当前对话重新生成回复建议（不会发送消息）", "setToolTip")
        self.refreshButton.clicked.connect(self._refresh)
        heading.addWidget(self.refreshButton)
        body.addLayout(heading)
        # 声音指示：人设有没有填 + 现在参考多少条上下文；保存设置或换语言后刷新
        meta = QHBoxLayout()
        meta.setSpacing(6)
        self.personaChip = _label("", 11, _MUTED)
        self.personaChip.setWordWrap(False)
        self.personaChip.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.personaPill = _Pill(self.personaChip, "#e8eeea", fit=True)
        bind(self.personaPill, "候选会按你在设置里填写的「我的人设」来写；留空时照着你最近的消息模仿。", "setToolTip")
        meta.addWidget(self.personaPill)
        self.contextChip = _label("", 11, _MUTED)
        self.contextChip.setWordWrap(False)
        self.contextChip.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.contextPill = _Pill(self.contextChip, "#e8eeea", fit=True)
        bind(self.contextPill, "根据消息复杂度自动调整，设置中可修改上限。", "setToolTip")
        meta.addWidget(self.contextPill)
        meta.addStretch(1)
        if self.on_profiles:
            self.profileButton = bind(PushButton(""), "联系人画像")
            self.profileButton.clicked.connect(self.on_profiles)
            meta.addWidget(self.profileButton)
        body.addLayout(meta)
        chat_row = QHBoxLayout()
        chat_row.setSpacing(8)
        prefix = _tlabel("当前会话", 12, _MUTED)
        prefix.setFixedWidth(56)
        chat_row.addWidget(prefix)
        self.chatBox = _FitCombo()
        bind(self.chatBox, "尚未识别到会话", "setPlaceholderText")
        bind(self.chatBox, "当前会话", "setAccessibleName")
        bind(self.chatBox, "聊天窗口切到哪个会话这里就跟到哪个；也可以自己选一个，只看它的记录和建议", "setToolTip")
        self.chatBox.currentIndexChanged.connect(self._on_chat_selected)
        chat_row.addWidget(self.chatBox, 1)
        self.chatFollow = _label("", 11, _MUTED)
        self.chatFollow.setFixedWidth(52)
        self.chatFollow.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        chat_row.addWidget(self.chatFollow)
        body.addLayout(chat_row)
        # 历史补录：文字按钮 + 一行说明，别让人只看到一个没标签的箭头图标。
        backfill_row = QHBoxLayout()
        backfill_row.setSpacing(8)
        self.backfillButton = bind(PushButton(FIF.UP, ""), "补录历史")
        bind(self.backfillButton, "补录历史：手动向上滚动，把更早的消息 OCR 进本地存档（不会触发回复）", "setToolTip")
        self.backfillButton.clicked.connect(self._toggle_backfill)
        backfill_row.addWidget(self.backfillButton)
        self.backfillHint = _label("", 11, _MUTED)
        self.backfillHint.setWordWrap(True)
        self.backfillHint.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        bind(self.backfillHint, "向上滚动补历史：慢慢向上滚聊天窗口，更早的消息会存进本地存档（不会触发回复）")
        backfill_row.addWidget(self.backfillHint, 1)
        # 状态胶囊：底色和文字颜色随 idle/busy/success/warning/error 变；文字仍是 self.status，绑定方式不变
        self.status = _label("", 12, _MUTED)
        self.statusPill = _Pill(self.status, "#e8eeea")
        body.addWidget(self.statusPill)
        self.firstReply = _label("", 14, "#08794B")
        self.firstReply.setWordWrap(True)
        self.firstReply.setTextFormat(Qt.TextFormat.PlainText)
        self.firstReply.hide()
        body.addWidget(self.firstReply)
        self.progress = IndeterminateProgressBar()
        self.progress.setFixedHeight(3)
        self.progress.hide()
        body.addWidget(self.progress)
        self.context = _Surface()
        context_box = QVBoxLayout(self.context)
        context_box.setContentsMargins(14, 10, 14, 12)
        context_box.setSpacing(5)
        context_box.addWidget(_tlabel("对方最近说", 11, _MUTED))
        self.latest = _label("", 14, _BODY)
        self.latest.setTextInteractionFlags(Qt.TextSelectableByMouse)
        context_box.addWidget(self.latest)
        self.context.hide()
        body.addWidget(self.context)

        self.insight = _Surface()
        insight_box = QVBoxLayout(self.insight)
        insight_box.setContentsMargins(16, 13, 16, 14)
        insight_box.setSpacing(8)
        row = QHBoxLayout()
        self.insightTitle = _tlabel("对话参考", 12, _MUTED)
        row.addWidget(self.insightTitle, 1)
        self.tension = _label("", 11)
        self.tension.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.tension)
        insight_box.addLayout(row)
        self.summary = _label("", 14, _INK_SOFT, True)
        insight_box.addWidget(self.summary)
        self.intent = _label("", 12, _MUTED)
        insight_box.addWidget(self.intent)
        bind(self.insight, "根据当前聊天片段推测，可能理解有偏差。", "setToolTip")
        self.insight.hide()
        

        # 空态：柔和的圆形「…」徽标 + 居中标题/说明；有候选或忙碌时整张卡片隐藏
        self.empty = _Surface()
        empty_box = QVBoxLayout(self.empty)
        empty_box.setContentsMargins(24, 32, 24, 32)
        empty_box.setSpacing(12)
        symbol_text = _label("…", 26, _ACCENT, True)
        symbol_text.setAlignment(Qt.AlignCenter)
        symbol_text.setWordWrap(False)
        symbol = _Pill(symbol_text, "#d9f7e3", fit=True, padding=(0, 0))
        symbol.setFixedSize(56, 56)
        empty_box.addWidget(symbol, 0, Qt.AlignHCenter)
        self.emptyTitle = _tlabel("等待对方的新消息", 17, _INK_SOFT, True)
        self.emptyTitle.setAlignment(Qt.AlignCenter)
        empty_box.addWidget(self.emptyTitle)
        self.emptyHint = _tlabel("保持聊天窗口打开。\n收到新消息后，回复建议会出现在这里。", 13, _MUTED)
        self.emptyHint.setAlignment(Qt.AlignCenter)
        empty_box.addWidget(self.emptyHint)
        self.setupButton = bind(PrimaryPushButton(""), "前往设置")
        self.setupButton.clicked.connect(self.open_settings)
        self.setupButton.setVisible(not settings.has_key())
        empty_box.addWidget(self.setupButton, 0, Qt.AlignHCenter)
        if not settings.has_key():
            bind(self.emptyTitle, "先设置，再开始", "setText")
            bind(self.emptyHint, "配置模型和人设，\n让建议更贴近你们的对话。", "setText")
        body.addWidget(self.empty)
        self.lateButton = bind(PushButton(""), "查看模型回复")
        self.lateButton.hide()
        self.lateButton.clicked.connect(self._show_late)
        self._late = None
        body.addWidget(self.lateButton)
        self.replyBox = QVBoxLayout()
        self.replyBox.setSpacing(10)
        body.addLayout(self.replyBox)
        body.addWidget(self.insight)
        self.referenceNote = _tlabel("AI 建议仅供参考，按你的语气调整后再发送。", 11, _MUTED)
        self.referenceNote.hide()
        body.addWidget(self.referenceNote)

        self.historyButton = bind(PushButton(FIF.HISTORY, ""), "聊天记录")
        self.historyButton.clicked.connect(self._toggle_history)
        bind(self.historyButton, "展开或收起聊天记录", "setAccessibleName")
        body.addLayout(backfill_row)
        history_row = QHBoxLayout()
        history_row.addWidget(self.historyButton, 1)
        self.preferenceButton = bind(PushButton(""), "回复偏好")
        self.preferenceButton.hide()
        history_row.addWidget(self.preferenceButton)
        body.addLayout(history_row)
        self.feed = PlainTextEdit()
        self.feed.setReadOnly(True)
        bind(self.feed, "识别到的聊天内容会显示在这里", "setPlaceholderText")
        self.feed.setMaximumBlockCount(_LOG_LINES)
        self.feed.setFixedHeight(160)
        self.feed.hide()
        body.addWidget(self.feed)
        self._history_title()
        body.addStretch(1)

    def _build_settings(self):
        self.settingsPage, body = self._scroll_page()
        heading = QHBoxLayout()
        heading.setSpacing(6)
        heading.addWidget(_tool(FIF.RETURN, "返回回复建议", self._back_home))
        heading.addWidget(_tlabel("设置", 23, _INK, True), 1)
        body.addLayout(heading)

        # 界面语言：保留原有「选了就立即生效并保存」的行为
        language, box = self._section("界面语言 / Language")
        self.languageBox = ComboBox()
        self.languageBox.setMinimumWidth(0)
        self.languageBox.addItems([name for name, code in LANGUAGES])
        bind(self.languageBox, "界面语言 / Language", "setAccessibleName")
        self.languageBox.currentIndexChanged.connect(self._language_changed)
        box.addWidget(self.languageBox)
        self.languageHint = _label("", 12, _MUTED)
        box.addWidget(self.languageHint)
        self.languageOverrideHint = _tlabel("本次选择立即生效；下次启动仍优先使用 JEVCHAT_LANG 指定的语言。", 12, _MUTED)
        box.addWidget(self.languageOverrideHint)
        body.addWidget(language)

        persona = _Surface(accent=True)
        row = QHBoxLayout(persona)
        row.setContentsMargins(18, 14, 18, 14)
        row.addWidget(_tlabel("我的人设", 16, _INK, True), 1)
        self.personaButton = bind(PrimaryPushButton(""), "修改人设")
        self.personaButton.clicked.connect(self._edit_persona)
        row.addWidget(self.personaButton)
        body.addWidget(persona)

        self.personaDialog = QDialog(self.win)
        bind(self.personaDialog, "修改你的人设", "setWindowTitle")
        self.personaDialog.setModal(True)
        self.personaDialog.resize(430, 406)
        self.personaDialog.setStyleSheet("QDialog {background: #f5f8f6;}")
        box = QVBoxLayout(self.personaDialog)
        box.setContentsMargins(20, 18, 20, 18)
        box.setSpacing(12)
        box.addWidget(_tlabel("我的人设", 17, _INK, True))
        self.personaEdit = PlainTextEdit()
        bind(self.personaEdit, PERSONA_PLACEHOLDER, "setPlaceholderText")
        bind(self.personaEdit, "我的人设", "setAccessibleName")
        self.personaEdit.setMinimumHeight(150)
        _style_persona_editor(self.personaEdit)
        self.personaEdit.textChanged.connect(self._update_persona_count)
        box.addWidget(self.personaEdit)
        count_row = QHBoxLayout()
        count_row.setSpacing(8)
        self.personaCount = _label("", 11, _MUTED)
        self.personaCount.setWordWrap(False)
        count_row.addWidget(self.personaCount, 1)
        count_row.addWidget(_tlabel("留空也可以", 11, _MUTED))
        box.addLayout(count_row)
        self.personaError = _tlabel("保存失败，请检查配置文件是否可写后重试。", 12, "#b42318")
        box.addWidget(self.personaError)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = bind(PushButton(""), "取消")
        cancel.clicked.connect(self.personaDialog.reject)
        buttons.addWidget(cancel)
        self.savePersona = bind(PrimaryPushButton(""), "保存人设")
        self.savePersona.clicked.connect(self._save_persona)
        buttons.addWidget(self.savePersona)
        box.addLayout(buttons)
        self.personaDialog.finished.connect(lambda _: self.personaEdit.clear())

        preference, box = self._section("回复偏好")
        note_label = _tlabel("对象 / 场景备注（可选）", 13)
        box.addWidget(note_label)
        self.contextNoteEdit = LineEdit()
        bind(self.contextNoteEdit, "例如：对方是我大学室友，平时互损，最近在聊麻将", "setPlaceholderText")
        bind(self.contextNoteEdit, "对象 / 场景备注（可选）", "setAccessibleName")
        note_label.setBuddy(self.contextNoteEdit)
        box.addWidget(self.contextNoteEdit)
        context_label = _tlabel("上下文上限", 13)
        context_row = QHBoxLayout()
        context_row.addWidget(context_label, 1)
        self.contextBox = SpinBox()
        self.contextBox.setRange(3, 30)
        self.contextBox.setValue(20)
        bind(self.contextBox, "自动调整，最多参考的消息条数", "setAccessibleName")
        context_label.setBuddy(self.contextBox)
        context_row.addWidget(self.contextBox)
        box.addLayout(context_row)
        learn_row = QHBoxLayout()
        learn_row.addWidget(_tlabel("自动学习我的聊天风格", 13), 1)
        self.learnSwitch = SwitchButton()
        bind(self.learnSwitch, "开", "setOnText")
        bind(self.learnSwitch, "关", "setOffText")
        bind(self.learnSwitch, "自动学习我的聊天风格", "setAccessibleName")
        bind(self.learnSwitch, "按会话和场景统计新回复，不另存原文。同名会话可能混用。", "setToolTip")
        learn_row.addWidget(self.learnSwitch)
        box.addLayout(learn_row)
        body.addWidget(preference)

        # 长期记忆（v0.3）：本地存档 + 滚动摘要 + 相关历史检索。默认开；关掉退回只带最近 context 条。
        memory, box = self._section("长期记忆")
        memory_row = QHBoxLayout()
        memory_row.addWidget(_tlabel("启用长期记忆", 13), 1)
        self.memorySwitch = SwitchButton()
        bind(self.memorySwitch, "开", "setOnText")
        bind(self.memorySwitch, "关", "setOffText")
        bind(self.memorySwitch, "启用长期记忆", "setAccessibleName")
        memory_row.addWidget(self.memorySwitch)
        box.addLayout(memory_row)
        box.addWidget(self._hint(
            "本地存档聊天记录，自动维护摘要；回复时只带摘要、相关历史片段和最近对话，"
            "不会把全部历史发给模型。存档只在本机，关掉后不读也不写。"
        ))
        semantic_row = QHBoxLayout()
        semantic_row.addWidget(_tlabel("语义检索", 13), 1)
        self.semanticSwitch = SwitchButton()
        bind(self.semanticSwitch, "开", "setOnText")
        bind(self.semanticSwitch, "关", "setOffText")
        bind(self.semanticSwitch, "语义检索", "setAccessibleName")
        semantic_row.addWidget(self.semanticSwitch)
        box.addLayout(semantic_row)
        box.addWidget(self._hint(
            "按意思找旧消息：用 OpenRouter 的 baai/bge-m3 embedding 召回，再和关键词混合排序；"
            "embedding 失败或关闭时自动退回关键词。首次会缓存向量。"
        ))
        view_row = QHBoxLayout()
        view_row.addWidget(_tlabel("查看聊天存档", 13), 1)
        self.viewArchiveButton = bind(PushButton(FIF.HISTORY, ""), "查看聊天存档")
        bind(self.viewArchiveButton, "查看本机存档、搜索消息或删除单个会话", "setToolTip")
        self.viewArchiveButton.clicked.connect(self._open_archive)
        view_row.addWidget(self.viewArchiveButton)
        box.addLayout(view_row)
        clear_row = QHBoxLayout()
        clear_row.addWidget(_tlabel("清空聊天存档", 13), 1)
        self.clearArchiveButton = bind(PushButton(FIF.DELETE, ""), "清空聊天存档")
        bind(self.clearArchiveButton, "删除本机所有会话的长期记忆存档（不可恢复）", "setToolTip")
        self.clearArchiveButton.clicked.connect(self._clear_archive)
        clear_row.addWidget(self.clearArchiveButton)
        box.addLayout(clear_row)
        box.addWidget(self._hint(
            "存档位置：程序目录的 data/archive/；只保存 OCR 识别到的文字，不存截图，不碰微信数据库。"
        ))
        auto_row = QHBoxLayout()
        auto_row.addWidget(_tlabel("自动补录页数", 13), 1)
        self.backfillPagesBox = SpinBox()
        self.backfillPagesBox.setRange(1, 100)
        self.backfillPagesBox.setSuffix(" 页")
        bind(self.backfillPagesBox, "自动补录时向上滚多少页；默认 20 页", "setToolTip")
        auto_row.addWidget(self.backfillPagesBox)
        box.addLayout(auto_row)
        box.addWidget(self._hint(
            "点主界面「补录历史」后会自动向上滚这么多页；每页识别完再翻下一页，中途可点「结束补录」停下。"
        ))
        body.addWidget(memory)

        models, box = self._section("模型")
        self._fetched = _Fetched()
        self._fetched.done.connect(self._models_fetched)
        self.jev = self._model_group(box, "判断 · Jev", "jev", providers.JEV_PROVIDERS)
        box.addWidget(self._hint(
            "判断意图、紧张度，并给三条候选排序。两家给的是同一个 Jev，必填。"
        ))
        self.draft = self._model_group(box, "起草 · 语言模型", "draft", providers.DRAFT_PROVIDERS)
        box.addWidget(self._hint(
            "写那三条候选。OpenAI / Anthropic / Gemini 三种接口都走各自官方 SDK。"
            "默认 DeepSeek 官网直连，国内最快。"
        ))
        effort_row = QHBoxLayout()
        self.effortLabel = _tlabel("实时推理强度",13)
        effort_row.addWidget(self.effortLabel,1)
        self.effortBox = ComboBox()
        self.effortBox.addItems([T(x) for x in ("接口默认","低","中","高")])
        self.effortBox.setToolTip(T("仅用于兼容 reasoning_effort 的模型。参数报错时选接口默认。"))
        effort_row.addWidget(self.effortBox)
        box.addLayout(effort_row)
        self.healthLabel = _label("", 12, _MUTED)
        self.healthLabel.setWordWrap(True)
        self.healthLabel.setToolTip(T("首字从发起请求计时；预览和总计从消息识别开始计时。无数据时显示横线。"))
        box.addWidget(self.healthLabel)
        self.healthTimer = QTimer(self.healthLabel)
        self.healthTimer.timeout.connect(self._refresh_health)
        self.healthTimer.start(1000)
        think_row = QHBoxLayout()
        think_row.addWidget(_tlabel("后台摘要与校对开启思考模式", 13), 1)
        self.thinkingSwitch = SwitchButton()
        bind(self.thinkingSwitch, "开", "setOnText")
        bind(self.thinkingSwitch, "关", "setOffText")
        bind(self.thinkingSwitch, "后台摘要与校对开启思考模式", "setAccessibleName")
        think_row.addWidget(self.thinkingSwitch)
        box.addLayout(think_row)
        box.addWidget(self._hint(
            lambda: T("实时回复优先速度，默认关闭思考。此开关仅用于后台任务，支持 {providers}。")
            .format(providers=" / ".join(providers.THINKING))
        ))
        body.addWidget(models)
        system, box = self._section("系统设置")
        update_row = QHBoxLayout()
        update_row.addWidget(_tlabel("启动时检查更新", 13), 1)
        self.updateSwitch = SwitchButton()
        bind(self.updateSwitch, "开", "setOnText")
        bind(self.updateSwitch, "关", "setOffText")
        bind(self.updateSwitch, "启动时检查更新", "setAccessibleName")
        update_row.addWidget(self.updateSwitch)
        box.addLayout(update_row)
        debug_row = QHBoxLayout()
        debug_row.addWidget(_tlabel("调试视图", 13), 1)
        self.debugSwitch = SwitchButton()
        bind(self.debugSwitch, "开", "setOnText")
        bind(self.debugSwitch, "关", "setOffText")
        bind(self.debugSwitch, "调试视图", "setAccessibleName")
        self.debugSwitch.checkedChanged.connect(self._debug_toggled)  # 这个开关立刻生效，不等「保存设置」
        debug_row.addWidget(self.debugSwitch)
        box.addLayout(debug_row)
        transfer_row = QHBoxLayout()
        transfer_row.addWidget(_tlabel("配置导入与导出", 13), 1)
        self.exportConfigButton = bind(PushButton(""), "导出配置")
        bind(self.exportConfigButton, "按选定范围导出配置，默认排除 API 密钥、样本和聊天正文", "setToolTip")
        self.exportConfigButton.clicked.connect(self._export_config)
        transfer_row.addWidget(self.exportConfigButton)
        self.importConfigButton = bind(PushButton(""), "导入配置")
        bind(self.importConfigButton, "导入配置包或旧版 config.json，导入前自动备份", "setToolTip")
        self.importConfigButton.clicked.connect(self._import_config)
        transfer_row.addWidget(self.importConfigButton)
        box.addLayout(transfer_row)
        box.addWidget(self._hint(
            "导入导出默认排除 API 密钥、聊天正文与表达样本；存档加密与备份由后续存档保护机制独立处理。"
        ))
        body.addWidget(system)
        self.settingsFeedback = _label("", 13, _ACCENT)
        self.settingsFeedback.hide()
        body.addWidget(self.settingsFeedback)
        actions = QHBoxLayout()
        back = bind(PushButton(""), "返回")
        back.clicked.connect(self._back_home)
        actions.addWidget(back)
        actions.addStretch(1)
        self.saveButton = bind(PrimaryPushButton(""), "保存设置")
        self.saveButton.clicked.connect(self._save)
        actions.addWidget(self.saveButton)
        body.addLayout(actions)
        body.addWidget(self._hint("保存后用于下一次生成的回复。"))
        body.addStretch(1)
        self._load_settings()

    def _section(self, title, accent=False, badge=None):
        """设置页的一张卡片：标题 + 竖排内容区；accent 用来突出人设卡，badge 是标题右侧的小胶囊。"""
        card = _Surface(accent=accent)
        box = QVBoxLayout(card)
        box.setContentsMargins(18, 16, 18, 18)
        box.setSpacing(10)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(_tlabel(title, 17 if accent else 16, _INK if accent else _INK_SOFT, True), 0)
        if badge:
            badge_text, badge_fg, badge_bg = badge
            badge_label = bind(_label("", 11, badge_fg, True), badge_text)
            badge_label.setWordWrap(False)
            badge_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            head.addWidget(_Pill(badge_label, badge_bg, fit=True))
        head.addStretch(1)
        box.addLayout(head)
        return card, box

    def _hint(self, text):
        """设置页字段下面的灰字说明：记下来，紧凑模式一起隐藏。"""
        label = _tlabel(text, 12, _MUTED)
        self._hintLabels.append(label)
        return label

    def _model_group(self, box, title, kind, table):
        """一组「来源 / 密钥 / 模型」控件，判断和起草各一份。table 是 core/providers.py 里那张表。"""
        group = SimpleNamespace(kind=kind, table=table, ids=list(table),
                                keyTitle="判断" if kind == "jev" else "起草",
                                stored_key=lambda k=kind: (settings.jev_key() if k == "jev"
                                                           else settings.llm_key()))
        heading = QHBoxLayout()
        heading.addWidget(_tlabel(title, 14, "#263e32", True), 1)
        group.keyState = _label("", 12, _ACCENT)
        group.keyState.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        heading.addWidget(group.keyState)
        box.addLayout(heading)
        source_label = _tlabel("来源", 13)
        box.addWidget(source_label)
        group.providerBox = ComboBox()
        group.providerBox.setMinimumWidth(0)  # 选项文字长短不一，别让它撑开设置页
        group.providerBox.addItems([table[i].name for i in group.ids])
        bind(group.providerBox, lambda: f"{T(title)} · {T('来源')}", "setAccessibleName")
        source_label.setBuddy(group.providerBox)
        box.addWidget(group.providerBox)
        if kind == "draft":  # 只有两个「自定义」来源要自己填地址，别的来源这一行藏着
            self.baseLabel = _label("Base URL", 13)
            box.addWidget(self.baseLabel)
            self.baseEdit = LineEdit()
            bind(self.baseEdit, "https://你的服务/v1", "setPlaceholderText")
            bind(self.baseEdit, "自定义来源 Base URL", "setAccessibleName")
            self.baseLabel.setBuddy(self.baseEdit)
            box.addWidget(self.baseEdit)
        key_label = _tlabel("密钥", 13)
        box.addWidget(key_label)
        group.keyEdit = PasswordLineEdit()
        bind(group.keyEdit, lambda: f"{T(title)} · {T('密钥')}", "setAccessibleName")
        key_label.setBuddy(group.keyEdit)
        group.keyEdit.returnPressed.connect(self._save)
        box.addWidget(group.keyEdit)
        box.addWidget(self._hint(
            "OpenRouter 的 key 或 TypeSafe 的 key，看上面选的来源。" if kind == "jev"
            else "上面选哪家就填哪家的 key；换来源重填一次，只存这一把。"))
        model_label = _tlabel("模型", 13)
        box.addWidget(model_label)
        row = QHBoxLayout()
        row.setSpacing(8)
        group.modelBox = EditableComboBox()  # 能选也能手打，接口新出的模型不用等我改代码
        group.modelBox.setMinimumWidth(0)
        bind(group.modelBox, lambda: f"{T(title)} · {T('模型')}", "setAccessibleName")
        model_label.setBuddy(group.modelBox)
        row.addWidget(group.modelBox, 1)
        group.fetchButton = bind(PushButton(""), "测试连接" if kind == "draft" else "获取模型")
        if kind == "draft":
            group.fetchButton.setToolTip("测量模型列表接口耗时并刷新列表，不发送聊天内容")
        bind(group.fetchButton, lambda: f"{T(title)} · {T('获取模型')}", "setAccessibleName")
        group.fetchButton.clicked.connect(lambda: self._fetch_models(group))
        row.addWidget(group.fetchButton)
        box.addLayout(row)
        group.status = _label("", 12, _MUTED)
        box.addWidget(group.status)
        group.providerBox.currentIndexChanged.connect(lambda _: self._provider_changed(group))
        return group

    @staticmethod
    def _provider_of(group):
        return group.ids[max(0, group.providerBox.currentIndex())]

    def _provider_changed(self, group):
        """换来源：模型框回到这家该有的值（存的就是这家才用存的，否则用它的默认），状态清掉。"""
        provider = self._provider_of(group)
        saved = settings.jev_provider() if group.kind == "jev" else settings.draft_provider()
        stored = settings.jev_model() if group.kind == "jev" else settings.draft_model()
        group.modelBox.clear()
        group.modelBox.setText(stored if provider == saved else group.table[provider].default)
        bind(group.status, "", "setText")
        self._sync_model_fields()

    def _sync_model_fields(self):
        """两组共用：密钥已配置/未配置、占位文案、自定义 Base URL 行的显隐，
        外加紧凑模式下把来源按钮上的文字省略——ComboBox 是 QPushButton，
        minimumSizeHint 按整段文字算，不会自动换行/省略，长名字会把设置页撑宽。"""
        for group in (self.jev, self.draft):
            provider = self._provider_of(group)
            name = group.table[provider].name
            configured = bool(group.stored_key())
            bind(group.keyState, "已配置" if configured else "未配置")
            bind(group.keyEdit, "已配置，留空保留" if configured else
                 lambda name=name: T("输入 {name} API 密钥").format(name=name), "setPlaceholderText")
            if self._compact:
                name = group.providerBox.fontMetrics().elidedText(name, Qt.ElideRight, 180)
            group.providerBox.setText(name)
        custom = self._provider_of(self.draft) in providers.CUSTOM
        self.baseLabel.setVisible(custom)
        self.baseEdit.setVisible(custom)
        if hasattr(self, "effortBox"):
            supported = self._provider_of(self.draft) in ("custom_openai","openai")
            self.effortBox.setVisible(supported)
            self.effortLabel.setVisible(supported)

    def _refresh_health(self):
        if self.healthLabel.isVisible():
            provider = self._provider_of(self.draft)
            spec = providers.DRAFT_PROVIDERS[provider]
            url = self.baseEdit.text().strip() if provider in providers.CUSTOM else spec.base
            key = (url or "", self.draft.modelBox.text().strip() or spec.default)
            trace = timing.latest.get(key)
            self.healthLabel.setText(runtime.pool.report(key) + ("\n" + trace.report() if trace else ""))

    def _fetch_models(self, group):
        """「获取模型」：拿填的 key（没填就拿存的）去问接口，网络调用丢后台线程。"""
        provider = self._provider_of(group)
        custom = group.kind == "draft" and provider in providers.CUSTOM
        base = self.baseEdit.text().strip() if custom else None
        key = group.keyEdit.text().strip() or group.stored_key()
        if not key:
            bind(group.status, "先填密钥", "setText")
            return
        if custom and not base:
            bind(group.status, "先填 Base URL", "setText")
            return
        bind(group.status, "获取中…", "setText")
        group.fetchButton.setEnabled(False)
        group.started = time.monotonic()
        group.route = (provider, base)
        threading.Thread(target=lambda: self._list_models(group, provider, key, base),
                         daemon=True).start()

    def _list_models(self, group, provider, key, base):
        """后台线程：判断走 jev_client，起草按协议走 llm；失败把原因一起送回主线程。"""
        try:
            if group.kind == "jev":
                models = jev_client.list_models(provider, key)
            else:
                spec = providers.DRAFT_PROVIDERS[provider]
                models = llm.list_models(spec.protocol, base or spec.base, key, headers=spec.headers)
                if spec.keep:  # 目录里混了别的协议时，只留这条路打得通的
                    models = [m for m in models if spec.keep(m)]
            reason = "" if models else "这个来源没返回任何模型"
        except Exception as exc:  # 线程里漏异常会静默吞掉，按钮就永远停在禁用态
            models, reason = [], runtime.message(exc) if group.kind == "draft" else str(exc)[:120]
        self._fetched.done.emit(group, models, reason)

    def _models_fetched(self, group, models, reason):
        """回到主线程：填进下拉框，原来选中的还在列表里就留着。"""
        group.fetchButton.setEnabled(True)
        provider = self._provider_of(group)
        base = self.baseEdit.text().strip() if group.kind == "draft" and provider in providers.CUSTOM else None
        if group.route != (provider, base):
            bind(group.status, "接口已切换，请重新测试")
            return
        latency = time.monotonic()-group.started
        if not models:
            bind(group.status, reason or "获取失败，检查密钥、网络或 Base URL")
            return
        current = group.modelBox.text().strip()
        group.modelBox.clear()
        group.modelBox.addItems(models)
        if current in models:
            group.modelBox.setCurrentIndex(models.index(current))
        else:
            group.modelBox.setText(current)  # 手打的没在列表里也不清掉
        bind(group.status, lambda: T("共 {count} 个").format(count=len(models)) + f" · {latency:.2f}s")

    def _set_group(self, group, provider, model):
        """把存下来的来源和模型放回一组控件里；填充不算用户操作，别触发换来源的重置。"""
        group.providerBox.blockSignals(True)
        group.providerBox.setCurrentIndex(group.ids.index(provider))
        group.providerBox.blockSignals(False)
        group.keyEdit.clear()
        group.modelBox.clear()
        group.modelBox.setText(model)
        bind(group.status, "", "setText")

    def _load_language(self):
        lang = i18n.language()
        index = next((i for i, (_, code) in enumerate(LANGUAGES) if code == lang), 0)
        self.languageBox.blockSignals(True)
        self.languageBox.setCurrentIndex(index)
        self.languageBox.blockSignals(False)
        bind(self.languageHint, "选择后立即生效，并自动保存。", "setText")
        self.languageOverrideHint.setVisible(bool(os.environ.get("JEVCHAT_LANG", "").strip()))

    def _language_changed(self, index):
        if not 0 <= index < len(LANGUAGES):
            return
        try:
            settings.save(lang_text=LANGUAGES[index][1])
        except Exception:
            self._load_language()
            bind(self.languageHint, "语言保存失败，请检查配置文件是否可写后重试。", "setText")
            return
        i18n.reload(LANGUAGES[index][1])
        self._retranslate()
        bind(self.languageHint, "语言已切换并保存。", "setText")
        if self.on_language_changed:
            self.on_language_changed()

    def _retranslate(self):
        """只重画文字，保留输入、控件状态和进行中的模型请求。"""
        i18n.retranslate(self.win)
        if getattr(self, "_archiveWin", None) is not None:
            self._archiveWin.retranslate()
        self._update_persona_count()  # 字数文案跟着换语言；占位模板由 bind 重放
        self._refresh_chips()         # 首页的人设/上下文胶囊跟着换语言
        for i, label in enumerate(("接口默认","低","中","高")):
            self.effortBox.setItemText(i, T(label))
        self._refresh_history_text()

    def _edit_persona(self):
        self.personaError.hide()
        self.personaEdit.setPlainText(settings.persona())
        self._update_persona_count()
        self.personaDialog.open()
        self.personaEdit.setFocus()

    def _save_persona(self):
        try:
            settings.save(persona_text=self.personaEdit.toPlainText().strip())
        except Exception:
            self.personaError.show()
            return
        self.personaDialog.accept()
        self._refresh_chips()

    def _update_persona_count(self):
        """人设编辑器下面的字数：超过 6000 字变红提示会截断；不拦保存（核心会截断）。"""
        count = len(self.personaEdit.toPlainText())
        over = count > _PERSONA_MAX
        color = "#b44832" if over else _MUTED
        qss = f"BodyLabel {{ color: {color}; background: transparent; }}"
        setCustomStyleSheet(self.personaCount, qss, qss)
        if over:
            bind(self.personaCount,
                 lambda: T("已写 {count} 字 · 超出 6000 字将截断").format(count=count))
        else:
            bind(self.personaCount, lambda: T("已写 {count} 字").format(count=count))

    def _refresh_chips(self):
        """首页声音指示：人设有没有填 + 当前参考上下文条数。保存设置、换语言、回到首页时刷新。"""
        has_persona = bool(settings.persona().strip())
        if has_persona:
            self.personaPill.set_colors(_ACCENT, "#d7f7e2")
        else:
            self.personaPill.set_colors(_MUTED, "#e8eeea")
        bind(self.personaChip, "人设已启用" if has_persona else "未填写人设")
        bind(self.contextChip, lambda: T("动态 · 最多 {count} 条").format(count=settings.context()))

    def _load_settings(self):
        self._load_language()
        self.contextNoteEdit.setText(settings.context_note())
        self.contextBox.setValue(settings.context())
        self._refresh_chips()
        self.learnSwitch.setChecked(settings.auto_learn())
        self.effortBox.setCurrentIndex(settings.EFFORTS.index(settings.draft_effort()))
        self._set_group(self.jev, settings.jev_provider(), settings.jev_model())
        self._set_group(self.draft, settings.draft_provider(), settings.draft_model())
        self.baseEdit.setText(settings.draft_base_url())
        self.thinkingSwitch.setChecked(settings.thinking())
        self.updateSwitch.setChecked(settings.check_update())
        self.memorySwitch.setChecked(settings.memory_enabled())
        self.semanticSwitch.setChecked(settings.semantic_enabled())
        self.backfillPagesBox.setValue(settings.backfill_pages())
        self.set_debug_switch(settings.debug_view())  # 屏蔽信号地拨，别在加载时开关一遍窗口
        self._sync_model_fields()  # 上面屏蔽了信号，这里补一次
        self.settingsFeedback.hide()

    def _save(self):
        jev_provider = self._provider_of(self.jev)
        draft_provider = self._provider_of(self.draft)
        base = self.baseEdit.text().strip()
        # 人设和场景备注都可选：不在这里拦空值；只有模型/密钥/自定义 Base URL 仍是必填
        if draft_provider in providers.CUSTOM and not base:
            self._settings_feedback("自定义来源要填 Base URL。", error=True)
            self.baseEdit.setFocus()
            return
        for group, provider in ((self.jev, jev_provider), (self.draft, draft_provider)):
            name = group.table[provider].name
            if not group.keyEdit.text().strip() and not group.stored_key():
                self._settings_feedback(lambda group=group:
                                        T("请先填写 {name} 的 API 密钥。").format(name=T(group.keyTitle)), error=True)
                group.keyEdit.setFocus()
                return
            if not group.modelBox.text().strip():
                self._settings_feedback(lambda: T("{name} 请先获取并选择一个模型。").format(name=name), error=True)
                group.modelBox.setFocus()
                return
        try:
            settings.save(context_note_text=self.contextNoteEdit.text().strip(),
                          context_n=self.contextBox.value(),
                          jev_provider_text=jev_provider,
                          jev_key_text=self.jev.keyEdit.text().strip() or None,
                          jev_model_text=self.jev.modelBox.text().strip(),
                          draft_provider_text=draft_provider,
                          llm_key_text=self.draft.keyEdit.text().strip() or None,
                          draft_model_text=self.draft.modelBox.text().strip(),
                          draft_base_url_text=base,
                          effort_text=settings.EFFORTS[self.effortBox.currentIndex()],
                          auto_learn_on=self.learnSwitch.isChecked(),
                          thinking_on=self.thinkingSwitch.isChecked(),
                          check_update_on=self.updateSwitch.isChecked(),
                          memory_enabled_on=self.memorySwitch.isChecked(),
                          semantic_enabled_on=self.semanticSwitch.isChecked(),
                          backfill_pages_n=self.backfillPagesBox.value())
        except Exception:
            self._settings_feedback("保存失败，请检查配置文件是否可写后重试。", error=True)
            return
        runtime.pool.invalidate()
        self._load_settings()
        self._settings_feedback("设置已保存，将用于下一次回复。")
        self.setupButton.hide()
        if not self.cands and not self._busy:
            self._empty_text()
            self.set_status("设置已就绪，等待新消息", "idle")

    def _debug_toggled(self, on):
        """调试视图独立于「保存设置」：拨一下就开窗/收窗，顺手落盘，重启还在。"""
        settings.save(debug_view_on=on)
        if self.on_toggle_debug:
            self.on_toggle_debug(on)

    def _choose_transfer_scopes(self, *, title, confirm_text, available=None):
        """选择配置导入/导出范围；默认仅勾选非敏感核心范围。"""
        labels = [
            (config_transfer.SCOPE_GENERAL, "通用设置（语言、更新与调试开关）", True),
            (config_transfer.SCOPE_REPLY, "回复与记忆设置（人设、备注与上下文）", True),
            (config_transfer.SCOPE_MODELS, "模型配置（来源与模型名，不含密钥）", True),
            (config_transfer.SCOPE_PROFILES, "联系人画像（可选，不含聊天记录）", False),
            (config_transfer.SCOPE_STYLE_STATS, "聚合风格统计（可选，仅数字计数）", False),
        ]
        allowed = set(available) if available is not None else set(config_transfer.ALL_SCOPES)
        dlg = QDialog(self.win)
        dlg.setWindowTitle(T(title))
        dlg.setModal(True)
        dlg.resize(390, 290)
        dlg.setStyleSheet("QDialog {background: #f5f8f6;}")
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(8)
        layout.addWidget(_tlabel(title, 15, _INK, True))
        checks = []
        for scope_id, text, default_on in labels:
            if scope_id not in allowed:
                continue
            cb = CheckBox(T(text), dlg)
            cb.setChecked(default_on if available is None else (scope_id in config_transfer.DEFAULT_SCOPES or len(allowed) <= 2))
            layout.addWidget(cb)
            checks.append((scope_id, cb))
        layout.addWidget(_tlabel("默认严格排除 API 密钥、聊天正文和个人表达样本。", 12, _MUTED))
        btns = QHBoxLayout()
        btns.addStretch(1)
        cancel = PushButton(T("取消"), dlg)
        cancel.clicked.connect(dlg.reject)
        btns.addWidget(cancel)
        ok = PrimaryPushButton(T(confirm_text), dlg)
        ok.clicked.connect(dlg.accept)
        btns.addWidget(ok)
        layout.addLayout(btns)
        try:
            if dlg.exec() != QDialog.Accepted:
                return None
            return [sid for sid, cb in checks if cb.isChecked()]
        finally:
            dlg.deleteLater()

    def _export_config(self):
        scopes = self._choose_transfer_scopes(title="选择导出范围", confirm_text="下一步")
        if not scopes:
            if scopes == []:
                self._settings_feedback("请至少选择一个配置范围。", error=True)
            return
        dest, _ = QFileDialog.getSaveFileName(
            self.win, T("导出配置"), "eqreply-config.json", "JSON (*.json)"
        )
        if not dest:
            return
        try:
            result = config_transfer.export_config(dest, scopes=scopes)
        except Exception as exc:
            self._settings_feedback(f"导出配置失败：{exc}", error=True)
            return
        self._settings_feedback(
            T("已导出配置（{count} 项范围，不含密钥与聊天正文）。").format(count=len(result["scopes"]))
        )

    def _import_config(self):
        src, _ = QFileDialog.getOpenFileName(
            self.win, T("导入配置"), "", "JSON (*.json)"
        )
        if not src:
            return
        try:
            info = config_transfer.preview_import(src)
        except Exception as exc:
            self._settings_feedback(f"导入配置校验失败：{exc}", error=True)
            return
        scopes = self._choose_transfer_scopes(
            title="选择导入范围", confirm_text="导入", available=info["available_scopes"]
        )
        if not scopes:
            if scopes == []:
                self._settings_feedback("请至少选择一个配置范围。", error=True)
            return
        try:
            result = config_transfer.import_config(src, scopes=scopes)
        except Exception as exc:
            self._settings_feedback(f"导入配置失败：{exc}", error=True)
            return
        runtime.pool.invalidate()
        self._load_settings()
        self._settings_feedback(
            T("已导入配置（{count} 项范围，已自动备份原配置）。").format(count=len(result["applied_scopes"]))
        )

    def _clear_archive(self):
        """设置页「清空聊天存档」：调用 main 清本地存档 + 内存历史，然后给反馈。"""
        if not self.on_clear_archive:
            self._settings_feedback("当前为预览模式，未清空存档。", error=True)
            return
        try:
            removed = self.on_clear_archive()
        except Exception:
            self._settings_feedback("清空失败，请检查存档目录是否可写。", error=True)
            return
        finally:
            if getattr(self, "_archiveWin", None) is not None:
                self._archiveWin.refresh()
        self._settings_feedback(T("已清空本地聊天存档（{count} 个会话）。").format(count=removed))

    def _open_archive(self):
        """打开「查看聊天存档」窗口；关掉再开会复用同一个窗口并刷新。"""
        try:
            from app.archivewin import ArchiveWindow
            from core.memory import MemoryStore
            store = MemoryStore(settings.data_dir(), limit=settings.archive_limit())
            win = getattr(self, "_archiveWin", None)
            if win is None:
                # 不要挂到悬浮窗下面：主窗是置顶的无边框窗，作为 parent 时子对话框
                # 会在主窗最小化/恢复时被一起收起。独立顶层窗 + 置顶最稳。
                win = ArchiveWindow(store, on_delete=self.on_delete_archive, on_rebuild=self.on_rebuild)
                win.setWindowFlag(Qt.WindowStaysOnTopHint, True)
                self._archiveWin = win
            else:
                win.store = store
            win.refresh()
            win.show()
            win.raise_()
            win.activateWindow()
        except Exception as e:
            self._settings_feedback(f"打开存档失败：{type(e).__name__}", error=True)

    def set_debug_switch(self, on):
        """调试窗被用户直接关掉时把开关拨回去；屏蔽信号，免得又回调一圈。"""
        self.debugSwitch.blockSignals(True)
        self.debugSwitch.setChecked(on)
        self.debugSwitch.blockSignals(False)

    def _settings_feedback(self, text, error=False):
        color = "#b44832" if error else _ACCENT
        qss = f"BodyLabel {{ color: {color}; background: transparent; }}"
        setCustomStyleSheet(self.settingsFeedback, qss, qss)
        bind(self.settingsFeedback, text)
        self.settingsFeedback.show()

    def open_settings(self):
        if self.pages.currentWidget() != self.settingsPage:
            self._load_settings()
        self.pages.setCurrentWidget(self.settingsPage)
        self._refresh_health()
        self.settingsButton.setEnabled(False)
        self.languageBox.setFocus()
        self.settingsPage.verticalScrollBar().setValue(0)

    def _back_home(self):
        self.jev.keyEdit.clear()
        self.draft.keyEdit.clear()
        self._refresh_chips()  # 设置页可能改过；退回首页时让声音指示和已保存的配置一致
        self.pages.setCurrentWidget(self.home)
        self.settingsButton.setEnabled(True)

    def bind_preferences(self, callback):
        self.preferenceButton.clicked.connect(callback)
        self.preferenceButton.show()

    def preference_choices(self):
        if self._busy or not self._current or self._chat != self._shown:
            return [], None
        return list(self.cands), self._sampleAction

    def _fill(self, index):
        if self._busy or not self._current or self._chat != self._shown or index >= len(self.cands):
            return
        try:
            self.on_fill(self.cands[index])
        except Exception as e:
            # 状态栏保持友好文案；真实原因和压缩堆栈进聊天记录，认得出是哪一步炸的
            import traceback
            self.set_status("未能填入，请确认聊天窗口可用后重试，或复制回复。", "error")
            self.log(f"[填入失败] {type(e).__name__}: {e}")
            self.log(f"[填入失败堆栈] {' '.join(traceback.format_exc().split())[:300]}")
            return
        self._sampleAction = ("填入", index)
        self.set_status("已尝试填入，请确认内容后发送。", "success")

    def _copy(self, index):
        if self._busy or not self._current or self._chat != self._shown or index >= len(self.cands):
            return
        self.app.clipboard().setText(self.cands[index])
        self._sampleAction = ("复制", index)
        self.set_status("回复已复制，可粘贴并修改。", "success")

    def _refresh(self):
        """主界面「刷新」按钮：交给 main 用当前会话记录重新生成建议，不发消息。"""
        if self.on_refresh:
            self.on_refresh()

    def _toggle_backfill(self):
        """主界面「补录历史」文字按钮：进入/结束；状态由 main 通过 set_backfill 回报。"""
        if self.on_backfill_toggle:
            self.on_backfill_toggle(not self._backfilling)

    def set_backfill(self, active):
        """main 回报补录模式已开/已关：改按钮图标、tooltip 和无障碍名称。"""
        self._backfilling = bool(active)
        if active:
            self.backfillButton.setIcon(FIF.ACCEPT)
            bind(self.backfillButton, "结束补录")
            bind(self.backfillButton, "结束补录并回到正常采集", "setToolTip")
            bind(self.backfillHint, lambda: f"正在自动补录：每次向上滚一页、识别完再翻下一页（设置里默认 {settings.backfill_pages()} 页）；可点「结束补录」提前停")
        else:
            self.backfillButton.setIcon(FIF.UP)
            bind(self.backfillButton, "补录历史")
            bind(self.backfillButton, "补录历史：自动向上翻页，把更早的消息 OCR 进本地存档（不会触发回复）", "setToolTip")
            bind(self.backfillHint, lambda: f"自动补历史：点「补录历史」后会自动向上翻 {settings.backfill_pages()} 页并识别；设置里可改页数")

    def _capture_toggled(self, on):
        """用户自己拨的开关：界面先改，再通知父进程去开/停采集。"""
        self._capture_text(on)
        if self.on_toggle_capture:
            self.on_toggle_capture(on)

    def set_update(self, latest, url):
        """main.py 后台线程查到比当前新的版本才会调这个。只显示版本号和 Release 链接，别的什么都没有。"""
        bind(self.updateLabel, lambda: T("有新版本 v{version}").format(version=latest))
        self.updateLink.setUrl(url)
        self.updateBar.show()

    def set_capture(self, on, reason=""):
        """父进程回报的状态：只改界面，不回调（不然和父进程来回打架）。reason 为空用默认说明。"""
        self.captureSwitch.blockSignals(True)
        self.captureSwitch.setChecked(on)
        self.captureSwitch.blockSignals(False)
        self._capture_text(on, reason)

    def _capture_text(self, on, reason=""):
        """开关状态对应的状态行和空态文案。已有的候选不受影响，暂停了照样能填入/复制。"""
        configured = settings.has_key()
        if not on:
            self.set_status(reason or "采集已暂停，聊天内容不再读取", "warning")
        elif configured:
            self.set_status("等待新消息", "idle")
        else:
            self.set_status("请先在设置中配置模型", "warning")
        if self._busy or self.cands:  # 正在生成或已有候选时，空态卡片本来就看不见
            return
        if not on:
            bind(self.emptyTitle, "采集已暂停", "setText")
            bind(self.emptyHint, "聊天内容暂时不再读取。\n打开标题栏的开关，继续接收新消息。", "setText")
            self.setupButton.setVisible(not configured)
        else:
            self._empty_text()

    def preview_reply(self, text):
        if self._busy:
            self.firstReply.setText("高情商预览 · 其余回复生成中\n" + text)
            self.firstReply.show()

    def set_busy(self, busy):
        self.firstReply.hide()
        self._busy = busy
        self.progress.setVisible(busy)
        if busy:
            self.invalidate_replies()
            self.progress.start()
            self.set_status("正在根据新消息整理回复…", "busy")
            if not self.cands:
                bind(self.emptyTitle, "正在想一句合适的回复", "setText")
                bind(self.emptyHint, "正在结合上下文生成建议，稍等一下。", "setText")
                self.setupButton.hide()
        else:
            self.progress.stop()
            if not self.cands:
                self._empty_text()
        for card in self.cards:
            card.set_available(self._current and not busy)

    def _empty_text(self):
        """空态卡片的默认文案，配好没配好两套说法。"""
        configured = settings.has_key()
        bind(self.emptyTitle, "等待对方的新消息" if configured else "先设置，再开始")
        bind(self.emptyHint, "保持聊天窗口打开。\n收到新消息后，回复建议会出现在这里。"
                            if configured else "配置模型和人设，\n让建议更贴近你们的对话。")
        self.setupButton.setVisible(not configured)

    def invalidate_replies(self):
        self.firstReply.hide()
        self._current = False
        self._late = None
        self.lateButton.hide()
        if self.cands:
            bind(self.updated, "上次建议", "setText")
        for card in self.cards:
            card.set_available(False)

    def set_status(self, text, kind="idle"):
        colors = {"idle": _MUTED, "busy": _ACCENT, "success": _ACCENT,
                  "warning": "#93611d", "error": "#b44832"}
        backgrounds = {"idle": "#e8eeea", "busy": "#dff7e8", "success": "#dff7e8",
                       "warning": "#fbf1e2", "error": "#fbeae6"}
        markers = {"idle": "●", "busy": "●", "success": "✓", "warning": "!", "error": "!"}
        self.statusPill.setVisible(text != "建议已更新，选一句适合你的回复")
        self.statusPill.set_colors(colors.get(kind, _MUTED), backgrounds.get(kind, "#e8eeea"))
        bind(self.status, lambda: f"{markers.get(kind, '●')}  {text() if callable(text) else T(text)}")
        if kind == "error" and self._busy:
            self.set_busy(False)
        if kind == "error" and not self.cands:
            bind(self.emptyTitle, "暂时没有可用的回复", "setText")
            bind(self.emptyHint, "请按上方提示处理。收到新的对方消息后会再次尝试。", "setText")
            self.setupButton.setVisible(not settings.has_key())

    def _toggle_history(self):
        self.feed.setVisible(self.feed.isHidden())
        self._history_title()

    def _history_title(self):
        action = "展开聊天记录" if self.feed.isHidden() else "收起聊天记录"
        count = self.counts.get(self._shown, 0)
        bind(self.historyButton, lambda: T(action) + (f" · {count}" if count else ""))

    @staticmethod
    def _log_text(entry):
        if isinstance(entry, str):  # 诊断信息保持原文
            return entry
        who, name, text, timestamp = entry
        speaker = (name or T("对方")) if who == "her" else T("我")
        return f"{timestamp}  {speaker}\n{text}\n"

    def _refresh_history_text(self):
        bar = self.feed.verticalScrollBar()
        position = bar.value()
        follow = position >= bar.maximum() - 4
        self.feed.setPlainText("\n".join(self._log_text(entry) for entry in self._feed_entries))
        bar.setValue(bar.maximum() if follow else position)

    def log(self, line):
        """采集状态行：只进正在看的那个会话，不按会话存。"""
        bar = self.feed.verticalScrollBar()
        follow = self.feed.isHidden() or bar.value() >= bar.maximum() - 4
        self._feed_entries.append(line)
        del self._feed_entries[:-_LOG_LINES]
        self.feed.appendPlainText(self._log_text(line))
        if follow:
            bar.setValue(bar.maximum())

    def log_message(self, who, text, name="", timestamp=None, chat=None):
        """按会话存一份；只有正在看的那个会往显示区里写。"""
        chat = chat or self._shown
        timestamp = timestamp or datetime.now().strftime("%H:%M")
        self.counts[chat] = self.counts.get(chat, 0) + 1
        lines = self.feeds.setdefault(chat, [])
        lines.append((who, name, text, timestamp))
        del lines[:-_LOG_LINES]
        if who == "her":
            self.hers[chat] = text
        self._add_chat(chat)
        if chat != self._shown:
            return
        self.log(lines[-1])
        if who == "her":
            self._show_latest(text)
        self._history_title()

    def _show_latest(self, text):
        self.latest.setText(text if len(text) <= 120 else text[:120] + "…")
        self.latest.setToolTip(text)
        self.context.show()

    def current_chat(self):
        """界面上正在看的会话（不一定是微信当前开着的那个）。"""
        return self._shown

    def forget_chat(self, title):
        for mapping in (self.feeds, self.hers, self.counts):
            mapping.pop(title, None)
        if self._shown == title:
            self.invalidate_replies()
            self._switch_to(title)
            self.set_status("已删除当前会话的本地存档", "success")

    def leave_chat(self):
        self._chat = ""
        self.chatBox.blockSignals(True)
        self.chatBox.setCurrentIndex(-1)
        self.chatBox.blockSignals(False)
        self.invalidate_replies()
        self.set_busy(False)
        self._switch_to("")
        self.set_status("请打开聊天窗口，当前页面未采集", "idle")

    def set_chat(self, title):
        """微信切到了哪个会话：登记进下拉框并自动跟过去，不触发用户选择的回调。"""
        if not title:
            return
        browsing = self._shown != self._chat  # 正看着的就是它、但之前是「浏览中」：也得重画，把填入放开
        self._chat = title
        self._add_chat(title)
        if title != self._shown or browsing:
            self.chatBox.blockSignals(True)
            self.chatBox.setCurrentIndex(self.chatBox.findText(title))
            self.chatBox.blockSignals(False)
            self._switch_to(title)
        self._follow_text()

    def _add_chat(self, title):
        """新会话自动进下拉框；addItem 添第一条时会自己选中，别让它触发切换。"""
        if not title or self.chatBox.findText(title) >= 0:
            return
        self.chatBox.blockSignals(True)
        self.chatBox.addItem(title)
        self.chatBox.blockSignals(False)

    def _on_chat_selected(self, index):
        """用户自己挑了一个会话：只换看的内容，微信那边不动。"""
        title = self.chatBox.itemText(index)
        if title and title != self._shown:
            self._switch_to(title)

    def _switch_to(self, title):
        """换正在看的会话：记录、对方最近说、条数、上次的建议一起换过去。"""
        self.invalidate_replies()
        self._shown = title
        self._feed_entries = list(self.feeds.get(title, []))
        self._refresh_history_text()
        self.feed.verticalScrollBar().setValue(self.feed.verticalScrollBar().maximum())
        her = self.hers.get(title)
        if her:
            self._show_latest(her)
        else:
            self.context.hide()
        self._history_title()
        self._follow_text()
        self.show_cached(self.result_of(title) if self.result_of else None)

    def _follow_text(self):
        bind(self.chatFollow, ("跟随" if self._shown == self._chat else "浏览中") if self._chat else "")

    def show_cached(self, result):
        """把某个会话上次的结果放回界面；没有就回到空态。浏览别的会话时只给看不给填——
        微信当前开着的不是它，填进去就串会话了。"""
        if result:
            self.show(result)
        else:
            self.cands = []
            self._clear_cards()
            self.insight.hide()
            self.referenceNote.hide()
            self.empty.show()
            bind(self.updated, "", "setText")
            self._empty_text()
        if self._shown != self._chat:
            self.invalidate_replies()
            self.set_status(lambda: T("正在浏览「{name}」，只看不填；切回这个会话才能用。").format(name=self._shown))

    def show(self, result):
        """按推荐顺序展示，按钮始终绑定 candidates 的原始索引。"""
        self.reply_recipient = result.get("reply_to")
        self._sampleAction = None
        self.cands = result["candidates"]
        self.set_busy(False)
        self._current = bool(self.cands) and self._chat == self._shown
        self._clear_cards()
        best = result.get("best_index", 0)
        if best not in range(len(self.cands)):
            best = 0
        levels = result.get("levels") or []
        if len(levels) != len(self.cands):
            levels = ["unrated"] * len(self.cands)
        levels = [value if value in LABELS else "unrated" for value in levels]
        for index in ordered(levels, best):
            card = _ReplyCard(self, index, levels[index], primary=index == best and levels[index] == "high",
                              local=index in result.get("local", []))
            card.set_available(self._current)
            self.replyBox.addWidget(card)
            self.cards.append(card)
        self.update_insight(result)
        self.empty.setVisible(not self.cands)
        self.referenceNote.setVisible(bool(self.cands) and not self._compact)
        updated_at = datetime.now().strftime("%H:%M")
        bind(self.updated, lambda: updated_at + " " + T("更新"))
        if result.get("local"):
            self.set_status(result.get("reason","部分回复未通过检查" if result.get("rejected") else "模型未给齐三档")+"，本地备选请核对后再用", "warning")
        elif self.cands:
            self.set_status("建议已更新，选一句适合你的回复", "success")
        else:
            self.set_status("未生成可用回复，请等待下一条新消息。", "error")

    def offer_late(self, result):
        if not self._current or self._busy:
            return
        self._late = result
        self.lateButton.show()
        self.set_status("模型已返回，点击下方按钮切换回复", "success")

    def _show_late(self):
        if self._current and self._late and not self._busy:
            self.show(self._late)

    def update_insight(self, result):
        reply_to = result.get("reply_to")
        bind(self.insightTitle, lambda: T("对话参考 · 回复给 {name}").format(name=reply_to)
             if reply_to else T("对话参考"))
        answers = result.get("answers") or {}
        bind(self.summary, lambda: T("建议：") + _choice(answers, "best_action"))
        bind(self.intent, lambda: T("可能意图 · ") + _choice(answers, "true_intent") +
                                 "\n" + T("可能需要 · ") + _choice(answers, "she_needs"))
        score = (answers.get("danger_level") or {}).get("score")
        valid_score = isinstance(score, (int, float)) and isfinite(score) and 0 <= score <= 9
        self.tension.setText(("气氛紧张" if score >= 6 else "需要留意" if score >= 3 else "气氛轻松") if valid_score else "")
        color = "#996819" if valid_score and score >= 3 else _MUTED
        if valid_score and score >= 6:
            color = "#b44832"
        qss = f"BodyLabel {{ color: {color}; background: transparent; }}"
        setCustomStyleSheet(self.tension, qss, qss)
        self.insight.setVisible(bool(answers) and bool(self.cands))

    def _clear_cards(self):
        self._late = None
        self.lateButton.hide()
        for card in self.cards:
            self.replyBox.removeWidget(card)
            card.hide()
            card.deleteLater()
        self.cards = []

    def after(self, ms, fn):
        QTimer.singleShot(ms, fn)

    def first_paint(self):
        self.app.processEvents()

    def wake(self):
        if self.win.isMinimized():
            self.win.showNormal()
        self.win.show()
        self.win.raise_()
        self.win.activateWindow()

    def run(self):
        self.app.exec()
