# -*- coding: utf-8 -*-
"""浅色微信绿置顶回复助手：精简悬浮窗与整合管理中心。发送始终由用户确认。"""
import os
import re
import threading
import time
from datetime import datetime
from math import isfinite
from types import SimpleNamespace

from PySide6.QtCore import QObject, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QKeySequence, QPainter, QPalette, QShortcut
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QGridLayout, QHBoxLayout,
    QPushButton, QSizeGrip, QSizePolicy, QStackedWidget, QVBoxLayout, QWidget,
)
from qfluentwidgets import (
    BodyLabel, CardWidget, CheckBox, ComboBox, EditableComboBox, FluentIcon as FIF,
    HyperlinkButton, IndeterminateProgressBar, LineEdit, PasswordLineEdit, PlainTextEdit,
    PrimaryPushButton, PushButton, ScrollArea, SpinBox, SwitchButton, Theme, TransparentToolButton,
    setCustomStyleSheet, setFont, setTheme, setThemeColor,
)

from app import config_transfer, i18n, settings
from app.i18n import LANGUAGES, PERSONA_PLACEHOLDER, T, bind
from app.version import VERSION
from core import jev_client, llm, providers, runtime, timing
from core.questions import CHOICE_LABELS
from core.rubric import LABELS, ordered

_LOG_LINES = 300
_INK = "#191f1c"          # 标题墨色
_INK_SOFT = "#263e32"     # 卡片小标题
_BODY = "#303b35"         # 正文
_MUTED = "#5e6c64"        # 辅助说明
_FAINT = "#78847d"        # 占位文案
_ACCENT = "#087a45"
_WECHAT = "#07c160"
_LINE = "#e0e7e2"
_ACCENT_BG = "#e4f8e9"    # 推荐候选 / 人设卡 / 流式预览的浅绿底
_PERSONA_MAX = 6000       # 人设硬上限（docs/ARCHITECTURE-PERSONA-V2.md §4.1；settings._PERSONA_LIMIT 同值）
_LONG_TOKEN_RE = re.compile(r"([A-Za-z0-9_./:?=&%#@+-]{24})(?=[A-Za-z0-9_./:?=&%#@+-])")
_HUB_TABS = (
    ("effect", "EDIT", "回复效果", "调整人设、回复偏好与上下文上限"),
    ("contacts", "PEOPLE", "联系人", "管理联系人画像与候选建议"),
    ("memory", "BOOK_SHELF", "记忆", "管理本地聊天存档、长期记忆与历史补录"),
    ("models", "ROBOT", "模型", "配置判断与起草模型、测试连接与耗时"),
    ("system", "SETTING", "系统", "界面语言、更新检查、调试视图与配置导入导出"),
)
_DOCK_TABS = ("contacts", "memory", "models", "effect")


def _soft_wrap(text):
    """为超长连续英文/URL 插入零宽换行点，防止窄窗口与高 DPI 下撑宽或横向裁切。"""
    if not text:
        return ""
    return _LONG_TOKEN_RE.sub(lambda m: m.group(1) + "\u200b", str(text))


def _choice(answers, name):
    return T(CHOICE_LABELS[name].get((answers.get(name) or {}).get("choice"), "暂未判断"))


class _WrapLabel(BodyLabel):
    """支持长词安全换行的正文标签：不把窄布局横向撑爆，同时保留原始文本供测试或读取。"""

    def __init__(self, text="", parent=None):
        super().__init__(parent)
        self._raw_text = ""
        self.setTextFormat(Qt.PlainText)
        self.setWordWrap(True)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        if text:
            self.setText(text)

    def setText(self, text):
        self._raw_text = text or ""
        shown = _soft_wrap(self._raw_text) if self.wordWrap() else self._raw_text
        super().setText(shown)

    def rawText(self):
        return self._raw_text

    def minimumSizeHint(self):
        hint = super().minimumSizeHint()
        if self.wordWrap():
            return QSize(0, hint.height())
        return hint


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
    label = _WrapLabel(text, parent)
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
    button.setFocusPolicy(Qt.StrongFocus)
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
        "PlainTextEdit:focus { border: 1.5px solid #07c160; background: #ffffff; }"
    )
    setCustomStyleSheet(editor, qss, qss)
    palette = editor.palette()
    palette.setColor(QPalette.PlaceholderText, QColor(_FAINT))
    editor.setPalette(palette)


def _style_chip_button(button, active=False):
    """统一管理中心标签与快捷入口按钮：微信绿高亮态 + 明确键盘焦点边框。"""
    if active:
        qss = (
            "PushButton { color: #ffffff; background: #07c160; border: 1.5px solid #07c160;"
            " border-radius: 9px; padding: 5px 8px; font-weight: 600; }"
            "PushButton:hover { background: #06ad56; border-color: #06ad56; }"
            "PushButton:focus { border: 2px solid #056b38; }"
        )
    else:
        qss = (
            "PushButton { color: #263e32; background: #ffffff; border: 1px solid #d8e2dc;"
            " border-radius: 9px; padding: 5px 8px; }"
            "PushButton:hover { background: #f0f8f3; border-color: #9ddcb9; }"
            "PushButton:focus { border: 1.5px solid #087a45; background: #f4fbf6; }"
        )
    setCustomStyleSheet(button, qss, qss)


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
        radius = min(self.height() / 2, 16.0)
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
    """窗口大小变了就叫 Overlay 重新排布；断点没跨过时 _relayout 只做轻量高度更新。"""

    def __init__(self, relayout):
        super().__init__()
        self._relayout = relayout

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relayout(event.size().width(), event.size().height())


class _ReplyCard(_Surface):
    def __init__(self, owner, index, level, primary=False, local=False, display_pos=1):
        super().__init__(accent=primary)
        self.card_index = index
        self.display_pos = display_pos
        self.box = QVBoxLayout(self)
        self.box.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(6)
        fg, bg, hint = {
            "high": ("#006b36", "#b7f4c9", "接住情绪，表达得体"),
            "medium": ("#45584d", "#e8eeea", "表达平实，可以再贴近对方一些"),
            "low": ("#a34327", "#ffeadf", "可能让对方不舒服，建议改写"),
            "unrated": (_MUTED, "#eef1ef", "暂时无法判断这条回复"),
        }[level]
        title = LABELS[level]
        tag_label = _tlabel(title, 12, fg, True)
        tag_label.setWordWrap(False)
        tag_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.tag = _Pill(tag_label, bg, fit=True, padding=(9, 4))
        bind(self.tag, hint, "setToolTip")
        top.addWidget(self.tag)
        self.extraBadge = None
        if local:
            self.extraBadge = _tlabel("本地备选", 11, _MUTED)
            self.extraBadge.setWordWrap(False)
            self.extraBadge.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            top.addWidget(self.extraBadge)
        elif level == "low":
            self.extraBadge = _tlabel("建议改写", 11, fg)
            self.extraBadge.setWordWrap(False)
            self.extraBadge.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            top.addWidget(self.extraBadge)
        self.shortcutHint = _label(f"Ctrl+{display_pos}", 10, _FAINT)
        self.shortcutHint.setWordWrap(False)
        self.shortcutHint.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        top.addWidget(self.shortcutHint)
        top.addStretch(1)
        self.copyButton = _tool(
            FIF.COPY,
            lambda n=display_pos: T("复制这条回复（快捷键 Ctrl+Shift+{num}）").format(num=n),
            lambda: owner._copy(index),
            self,
        )
        self.copyButton.setFixedSize(28, 28)
        top.addWidget(self.copyButton)
        self.fillButton = bind((PrimaryPushButton if primary else PushButton)("", self), "填入")
        self.fillButton.setFocusPolicy(Qt.StrongFocus)
        bind(self.fillButton, lambda t=title: T("填入{title}回复").format(title=T(t)), "setAccessibleName")
        bind(self.fillButton, lambda n=display_pos: T("仅填入输入框，不自动发送（快捷键 Ctrl+{num}）").format(num=n), "setToolTip")
        self.fillButton.clicked.connect(lambda: owner._fill(index))
        self.fillButton.setMinimumHeight(28)
        self.fillButton.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        top.addWidget(self.fillButton)
        self.box.addLayout(top)
        self.text = _label(owner.cands[index], 15, _INK)
        self.text.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.box.addWidget(self.text)
        self.set_compact(owner._compact)

    def set_available(self, enabled):
        self.fillButton.setEnabled(enabled)
        self.copyButton.setEnabled(enabled)

    def set_compact(self, compact):
        if compact:
            self.box.setContentsMargins(11, 8, 11, 9)
        else:
            self.box.setContentsMargins(15, 10, 15, 12)
        self.shortcutHint.setVisible(not compact)
        if self.extraBadge is not None:
            self.extraBadge.setVisible(not compact)


class Overlay:
    def __init__(self, on_fill, on_toggle_capture=None, result_of=None,
                 on_toggle_debug=None, on_language_changed=None, on_refresh=None,
                 on_clear_archive=None, on_backfill_toggle=None, on_delete_archive=None, on_rebuild=None,
                 on_profiles=None, on_samples=None):
        """result_of(会话名) → 那个会话上次的结果或 None；切着看别的会话时用它把旧结果放回来。
        on_toggle_debug(开不开) → 开关调试视图那个独立窗口。
        on_refresh() → 主界面「刷新」按钮：用当前会话已有记录重新生成回复建议。
        on_clear_archive() → 管理中心「清空聊天存档」：清掉本地存档，返回删掉的会话数。
        on_backfill_toggle(active) → 「补录历史」按钮：自动或手动向上滚动把旧消息合并进存档。"""
        self.app = QApplication.instance() or QApplication([])
        if self.app.platformName() == "offscreen" and os.name == "nt":
            from PySide6.QtGui import QFontDatabase
            for font in ("msyh.ttc", "msyhbd.ttc", "malgun.ttf", "malgunbd.ttf", "segoeui.ttf", "seguiemj.ttf"):
                font_path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", font)
                if os.path.exists(font_path):
                    QFontDatabase.addApplicationFont(font_path)
            QFont.insertSubstitutions("Microsoft YaHei UI", ["Malgun Gothic", "Segoe UI", "Segoe UI Emoji"])
            base_font = QFont("Microsoft YaHei UI", 10)
            base_font.setFamilies(["Microsoft YaHei UI", "Malgun Gothic", "Segoe UI"])
            self.app.setFont(base_font)
        setTheme(Theme.LIGHT)
        setThemeColor(_WECHAT, save=False)
        self.on_fill = on_fill
        self.reply_recipient = None
        self.on_toggle_capture = on_toggle_capture
        self.on_toggle_debug = on_toggle_debug
        self.on_language_changed = on_language_changed
        self.on_refresh = on_refresh
        self.on_profiles = on_profiles
        self.on_samples = on_samples
        self._on_preferences = None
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
        self._dock_compact = None
        self._nav_compact = None
        self._active_tab = "effect"
        self._pageLayouts = []
        self._hintLabels = []
        self._shortcuts = []
        self.hubButtons = {}
        self.hubNavButtons = {}
        self._hubTabs = {}
        self.feeds = {}  # {会话名: [(who, name, text, timestamp)]}，换语言只重画说话人标签
        self._feed_entries = []
        self.counts = {}  # {会话名: 消息条数}
        self.hers = {}  # {会话名: 对方最近一句}
        self._chat = ""  # 微信当前开着的会话
        self._shown = ""  # 界面上正在看的会话（浏览时和上面不一样）

        self.win = _MainWindow(self._relayout)
        self.win.setObjectName("assistantWindow")
        self.app.setApplicationDisplayName(T("高情商回复"))
        bind(self.win, "高情商回复", "setWindowTitle")
        self.win.setWindowFlags(Qt.Window | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.win.setStyleSheet(
            "QWidget#assistantWindow { background: #f3f5f4; border: 1px solid #dce4df; border-radius: 14px; }"
            "PushButton:focus, PrimaryPushButton:focus, TransparentToolButton:focus, ComboBox:focus,"
            " LineEdit:focus, PasswordLineEdit:focus, SpinBox:focus { outline: none; border: 1.5px solid #07c160; }"
        )
        self.win.setMinimumWidth(300)
        self.win.setMaximumWidth(640)

        outer = QVBoxLayout(self.win)
        outer.setContentsMargins(1, 1, 1, 1)
        outer.setSpacing(0)

        # ---- 顶部精简标题栏 ----
        header = _TitleBar(self.win)
        title = QHBoxLayout(header)
        title.setContentsMargins(14, 10, 8, 10)
        title.setSpacing(6)
        brand_text = _label("EQ", 12, "#ffffff", True)
        brand_text.setAlignment(Qt.AlignCenter)
        brand_text.setWordWrap(False)
        brand_text.setAttribute(Qt.WA_TransparentForMouseEvents)
        brand = _Pill(brand_text, _WECHAT, fit=True, padding=(0, 0))
        brand.setFixedSize(32, 32)
        brand.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.brand = brand
        title.addWidget(brand)

        names = QVBoxLayout()
        names.setContentsMargins(0, 0, 0, 0)
        names.setSpacing(0)
        self.titleName = _tlabel("高情商回复", 15, _INK, True)
        self.titleName.setWordWrap(False)
        self.titleName.setAttribute(Qt.WA_TransparentForMouseEvents)
        names.addWidget(self.titleName)
        self.subtitle = _tlabel("微信聊天助手", 11, _MUTED)
        self.subtitle.setWordWrap(False)
        self.subtitle.setAttribute(Qt.WA_TransparentForMouseEvents)
        names.addWidget(self.subtitle)
        title.addLayout(names, 1)

        self.captureSwitch = SwitchButton(header)
        self.captureSwitch.setFocusPolicy(Qt.StrongFocus)
        bind(self.captureSwitch, "采集中", "setOnText")
        bind(self.captureSwitch, "已暂停", "setOffText")
        bind(self.captureSwitch, "开启或暂停采集", "setToolTip")
        bind(self.captureSwitch, "开启或暂停采集", "setAccessibleName")
        self.captureSwitch.setChecked(True)
        self.captureSwitch.checkedChanged.connect(self._capture_toggled)
        title.addWidget(self.captureSwitch)

        self.settingsButton = _tool(FIF.SETTING, "管理中心（Ctrl+,）", lambda: self.open_settings(), header)
        title.addWidget(self.settingsButton)
        title.addWidget(_tool(FIF.REMOVE, "最小化", self.win.showMinimized, header))
        title.addWidget(_tool(FIF.CLOSE, "关闭助手", self.win.close, header))
        outer.addWidget(header)
        outer.addWidget(_hairline())

        # ---- 可选更新提示条 ----
        self.updateBar = QWidget(self.win)
        update_row = QHBoxLayout(self.updateBar)
        update_row.setContentsMargins(16, 4, 8, 4)
        update_row.setSpacing(8)
        self.updateLabel = _label("", 12, _ACCENT, True)
        update_row.addWidget(self.updateLabel, 1)
        self.updateLink = bind(HyperlinkButton("", "", self.updateBar), "去下载")
        self.updateLink.setMinimumHeight(24)
        update_row.addWidget(self.updateLink)
        closeUpdate = TransparentToolButton(FIF.CLOSE, self.updateBar)
        closeUpdate.setFixedSize(22, 22)
        bind(closeUpdate, "关闭更新提示", "setToolTip")
        bind(closeUpdate, "关闭更新提示", "setAccessibleName")
        closeUpdate.clicked.connect(lambda: self.updateBar.hide())
        update_row.addWidget(closeUpdate)
        self.updateBar.setMinimumHeight(30)
        self.updateBar.hide()
        outer.addWidget(self.updateBar)

        # ---- 主页面栈：精简悬浮窗 Home + 整合管理中心 ----
        self.pages = QStackedWidget(self.win)
        outer.addWidget(self.pages, 1)
        self._build_home()
        self._build_settings()

        outer.addWidget(_hairline())
        footer = QHBoxLayout()
        footer.setContentsMargins(14, 7, 6, 7)
        footer.setSpacing(6)
        footer.addWidget(_tlabel(lambda: f"{T('仅填入输入框 · 发送由你确认')} · v{VERSION}", 11, _MUTED), 1)
        grip = QSizeGrip(self.win)
        grip.setFixedSize(16, 16)
        footer.addWidget(grip, 0, Qt.AlignBottom)
        outer.addLayout(footer)

        self._install_shortcuts()

        screen = self.app.primaryScreen().availableGeometry()
        self.win.setMinimumHeight(min(360, max(280, screen.height() - 32)))
        self.win.resize(min(440, max(320, screen.width() - 32)), min(780, max(360, screen.height() - 48)))
        self.win.move(max(screen.left(), screen.right() - self.win.width() - 20), screen.top() + 24)
        self._relayout(self.win.width(), self.win.height())  # resizeEvent 补不到构造时这一次
        self.set_status("等待新消息" if settings.has_key() else "需要配置模型",
                        "idle" if settings.has_key() else "warning")
        self.win.show()

    def _make_scroll(self):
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
        layout.setContentsMargins(16, 8, 16, 12)
        layout.setSpacing(9)
        scroll.setWidget(content)
        self._pageLayouts.append(layout)
        return scroll, layout

    def _scroll_page(self):
        scroll, layout = self._make_scroll()
        self.pages.addWidget(scroll)
        return scroll, layout

    def _install_shortcuts(self):
        """注册键盘快捷键：所有操作仍严格保持只填入输入框、不自动发送。"""
        def add(seq, fn):
            sc = QShortcut(QKeySequence(seq), self.win)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(fn)
            self._shortcuts.append(sc)

        for pos in (1, 2, 3):
            add(f"Ctrl+{pos}", lambda p=pos: self._shortcut_card_action(p, fill=True))
            add(f"Ctrl+Shift+{pos}", lambda p=pos: self._shortcut_card_action(p, fill=False))
        add("Ctrl+R", self._shortcut_refresh)
        add("F5", self._shortcut_refresh)
        add("Ctrl+P", self._shortcut_toggle_capture)
        add("Ctrl+,", self._shortcut_toggle_hub)
        add("Ctrl+H", self._shortcut_toggle_history)
        add("Ctrl+S", self._shortcut_save)
        add("Escape", self._shortcut_escape)
        for idx, (key, _, _, _) in enumerate(_HUB_TABS, start=1):
            add(f"Alt+{idx}", lambda k=key: self.open_settings(k))

    def _shortcut_card_action(self, pos, *, fill=True):
        if self.pages.currentWidget() != self.home:
            return
        if pos < 1 or pos > len(self.cards):
            return
        card = self.cards[pos - 1]
        if fill:
            self._fill(card.card_index)
        else:
            self._copy(card.card_index)

    def _shortcut_refresh(self):
        if self.pages.currentWidget() == self.home:
            self._refresh()

    def _shortcut_toggle_capture(self):
        self.captureSwitch.setChecked(not self.captureSwitch.isChecked())

    def _shortcut_toggle_hub(self):
        if self.pages.currentWidget() == self.settingsPage:
            self._back_home()
        else:
            self.open_settings()

    def _shortcut_toggle_history(self):
        if self.pages.currentWidget() == self.home:
            self._toggle_history()

    def _shortcut_save(self):
        if self.pages.currentWidget() == self.settingsPage:
            self._save()

    def _shortcut_escape(self):
        if self.pages.currentWidget() == self.settingsPage:
            self._back_home()

    def _relayout(self, w, h):
        """宽度跨过断点才重新排布；高度每次重算日志框高。"""
        compact = w < 400
        if compact != self._compact:
            self._compact = compact
            self._apply_compact(compact)
        dock_compact = w < 390
        if dock_compact != self._dock_compact:
            self._dock_compact = dock_compact
            self._layout_dock(dock_compact)
        nav_compact = w < 420
        if nav_compact != self._nav_compact:
            self._nav_compact = nav_compact
            self._layout_hub_nav(nav_compact)
        self.feed.setFixedHeight(max(90, min(220, int(h * 0.24))))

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
        margins = (11, 8, 11, 10) if compact else (16, 8, 16, 12)
        for layout in self._pageLayouts:
            layout.setContentsMargins(*margins)
        for card in self.cards:
            card.set_compact(compact)

    def _layout_dock(self, two_rows):
        if not hasattr(self, "dockGrid"):
            return
        while self.dockGrid.count():
            self.dockGrid.takeAt(0)
        for i, key in enumerate(_DOCK_TABS):
            btn = self.hubButtons[key]
            row, col = (i // 2, i % 2) if two_rows else (0, i)
            self.dockGrid.addWidget(btn, row, col)
        for col in range(4):
            self.dockGrid.setColumnStretch(col, 1 if (col < (2 if two_rows else 4)) else 0)

    def _layout_hub_nav(self, two_rows):
        if not hasattr(self, "hubNavGrid"):
            return
        while self.hubNavGrid.count():
            self.hubNavGrid.takeAt(0)
        for i, (key, _, _, _) in enumerate(_HUB_TABS):
            btn = self.hubNavButtons[key]
            if two_rows:
                row, col = (0, i) if i < 3 else (1, i - 3)
                span = 1
            else:
                row, col, span = 0, i, 1
            self.hubNavGrid.addWidget(btn, row, col, 1, span)
        cols = 3 if two_rows else len(_HUB_TABS)
        for col in range(len(_HUB_TABS)):
            self.hubNavGrid.setColumnStretch(col, 1 if col < cols else 0)

    def _build_home(self):
        self.home, body = self._scroll_page()

        # ---- 精简顶部会话 + 刷新条 ----
        heading = QHBoxLayout()
        heading.setSpacing(6)
        heading.addWidget(_tlabel("回复建议", 19, _INK, True), 1)
        self.updated = _label("", 11, _MUTED)
        self.updated.setWordWrap(False)
        self.updated.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.updated.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        heading.addWidget(self.updated)
        self.refreshButton = bind(PushButton(FIF.SYNC, ""), "刷新")
        self.refreshButton.setFocusPolicy(Qt.StrongFocus)
        self.refreshButton.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        bind(self.refreshButton, "刷新当前回复建议（Ctrl+R / F5）", "setToolTip")
        self.refreshButton.clicked.connect(self._refresh)
        heading.addWidget(self.refreshButton)
        body.addLayout(heading)

        chat_row = QHBoxLayout()
        chat_row.setSpacing(6)
        self.chatBox = _FitCombo()
        self.chatBox.setFocusPolicy(Qt.StrongFocus)
        bind(self.chatBox, "尚未识别到会话", "setPlaceholderText")
        bind(self.chatBox, "当前会话", "setAccessibleName")
        bind(self.chatBox, "聊天窗口切到哪个会话这里就跟到哪个；也可以自己选一个，只看它的记录和建议", "setToolTip")
        self.chatBox.currentIndexChanged.connect(self._on_chat_selected)
        chat_row.addWidget(self.chatBox, 1)
        self.chatFollow = _label("", 11, _MUTED)
        self.chatFollow.setWordWrap(False)
        self.chatFollow.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.chatFollowPill = _Pill(self.chatFollow, "#e8eeea", fit=True, padding=(8, 4))
        self.chatFollowPill.hide()
        chat_row.addWidget(self.chatFollowPill)
        body.addLayout(chat_row)

        # ---- 补录进行中时的主屏快捷停靠条（平时隐藏，保持主界面简洁） ----
        self.backfillBanner = _Surface(accent=True)
        banner_row = QHBoxLayout(self.backfillBanner)
        banner_row.setContentsMargins(12, 8, 10, 8)
        banner_row.setSpacing(8)
        self.backfillBannerLabel = _tlabel("正在补录历史，可随时停止", 12, _ACCENT, True)
        banner_row.addWidget(self.backfillBannerLabel, 1)
        self.stopBackfillQuick = bind(PushButton(FIF.ACCEPT, ""), "结束补录")
        self.stopBackfillQuick.setFocusPolicy(Qt.StrongFocus)
        self.stopBackfillQuick.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.stopBackfillQuick.clicked.connect(lambda: self._toggle_backfill() if self._backfilling else None)
        banner_row.addWidget(self.stopBackfillQuick)
        self.backfillBanner.hide()
        body.addWidget(self.backfillBanner)

        # ---- 状态胶囊、流式预览卡片、进度条、对方最近一句 ----
        self.status = _label("", 12, _MUTED)
        self.statusPill = _Pill(self.status, "#e8eeea")
        body.addWidget(self.statusPill)

        self.previewCard = _Surface(accent=True)
        preview_box = QVBoxLayout(self.previewCard)
        preview_box.setContentsMargins(14, 10, 14, 12)
        preview_box.setSpacing(5)
        self.previewTitle = _tlabel("高情商预览 · 其余回复生成中", 12, _ACCENT, True)
        preview_box.addWidget(self.previewTitle)
        self.firstReply = _label("", 14, _INK)
        self.firstReply.setTextInteractionFlags(Qt.TextSelectableByMouse)
        preview_box.addWidget(self.firstReply)
        self.firstReply.hide()
        self.previewCard.hide()
        body.addWidget(self.previewCard)

        self.progress = IndeterminateProgressBar()
        self.progress.setFixedHeight(3)
        self.progress.hide()
        body.addWidget(self.progress)

        self.context = _Surface()
        context_box = QVBoxLayout(self.context)
        context_box.setContentsMargins(13, 9, 13, 10)
        context_box.setSpacing(4)
        context_box.addWidget(_tlabel("对方最近说", 11, _MUTED))
        self.latest = _label("", 13, _BODY)
        self.latest.setTextInteractionFlags(Qt.TextSelectableByMouse)
        context_box.addWidget(self.latest)
        self.context.hide()
        body.addWidget(self.context)

        # ---- 空态卡片 ----
        self.empty = _Surface()
        empty_box = QVBoxLayout(self.empty)
        empty_box.setContentsMargins(20, 26, 20, 26)
        empty_box.setSpacing(10)
        symbol_text = _label("…", 24, _ACCENT, True)
        symbol_text.setAlignment(Qt.AlignCenter)
        symbol_text.setWordWrap(False)
        symbol = _Pill(symbol_text, "#d9f7e3", fit=True, padding=(0, 0))
        symbol.setFixedSize(50, 50)
        empty_box.addWidget(symbol, 0, Qt.AlignHCenter)
        self.emptyTitle = _tlabel("等待对方的新消息", 16, _INK_SOFT, True)
        self.emptyTitle.setAlignment(Qt.AlignCenter)
        empty_box.addWidget(self.emptyTitle)
        self.emptyHint = _tlabel("保持聊天窗口打开。\n收到新消息后，回复建议会出现在这里。", 13, _MUTED)
        self.emptyHint.setAlignment(Qt.AlignCenter)
        empty_box.addWidget(self.emptyHint)
        self.setupButton = bind(PrimaryPushButton(""), "前往设置")
        self.setupButton.setFocusPolicy(Qt.StrongFocus)
        self.setupButton.clicked.connect(lambda: self.open_settings("models"))
        self.setupButton.setVisible(not settings.has_key())
        empty_box.addWidget(self.setupButton, 0, Qt.AlignHCenter)
        if not settings.has_key():
            bind(self.emptyTitle, "先设置，再开始", "setText")
            bind(self.emptyHint, "配置模型和人设，\n让建议更贴近你们的对话。", "setText")
        body.addWidget(self.empty)

        # ---- 视觉核心：三档回复建议卡片 ----
        self.lateButton = bind(PushButton(""), "查看模型回复")
        self.lateButton.setFocusPolicy(Qt.StrongFocus)
        self.lateButton.hide()
        self.lateButton.clicked.connect(self._show_late)
        self._late = None
        body.addWidget(self.lateButton)

        self.replyBox = QVBoxLayout()
        self.replyBox.setSpacing(9)
        body.addLayout(self.replyBox)

        # ---- 对话参考 ----
        self.insight = _Surface()
        insight_box = QVBoxLayout(self.insight)
        insight_box.setContentsMargins(14, 11, 14, 12)
        insight_box.setSpacing(6)
        row = QHBoxLayout()
        self.insightTitle = _tlabel("对话参考", 12, _MUTED)
        row.addWidget(self.insightTitle, 1)
        self.tension = _label("", 11)
        self.tension.setWordWrap(False)
        self.tension.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.tension.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        row.addWidget(self.tension)
        insight_box.addLayout(row)
        self.summary = _label("", 14, _INK_SOFT, True)
        insight_box.addWidget(self.summary)
        self.intent = _label("", 12, _MUTED)
        insight_box.addWidget(self.intent)
        bind(self.insight, "根据当前聊天片段推测，可能理解有偏差。", "setToolTip")
        self.insight.hide()
        body.addWidget(self.insight)

        self.referenceNote = _tlabel("AI 建议仅供参考，按你的语气调整后再发送。", 11, _MUTED)
        self.referenceNote.hide()
        body.addWidget(self.referenceNote)

        # ---- 整合快捷管理入口：联系人 / 记忆 / 模型 / 回复效果 ----
        self.manageDock = _Surface()
        dock_box = QVBoxLayout(self.manageDock)
        dock_box.setContentsMargins(12, 10, 12, 10)
        dock_box.setSpacing(7)
        dock_head = QHBoxLayout()
        dock_head.addWidget(_tlabel("快速管理", 11, _MUTED, True), 1)
        dock_box.addLayout(dock_head)
        self.dockGrid = QGridLayout()
        self.dockGrid.setContentsMargins(0, 0, 0, 0)
        self.dockGrid.setSpacing(6)
        tab_meta = {key: (getattr(FIF, icon_name), title, tip) for key, icon_name, title, tip in _HUB_TABS}
        for key in _DOCK_TABS:
            icon, title_key, tip_key = tab_meta[key]
            btn = bind(PushButton(icon, ""), title_key)
            btn.setFocusPolicy(Qt.StrongFocus)
            btn.setMinimumWidth(0)
            btn.setMinimumHeight(30)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            bind(btn, tip_key, "setToolTip")
            bind(btn, title_key, "setAccessibleName")
            _style_chip_button(btn, active=False)
            btn.clicked.connect(lambda _=False, k=key: self.open_settings(k))
            self.hubButtons[key] = btn
        dock_box.addLayout(self.dockGrid)
        body.addWidget(self.manageDock)

        # ---- 可折叠聊天记录 ----
        self.historyButton = bind(PushButton(FIF.HISTORY, ""), "聊天记录")
        self.historyButton.setFocusPolicy(Qt.StrongFocus)
        self.historyButton.clicked.connect(self._toggle_history)
        bind(self.historyButton, "展开或收起聊天记录", "setAccessibleName")
        body.addWidget(self.historyButton)

        self.feed = PlainTextEdit()
        self.feed.setReadOnly(True)
        bind(self.feed, "识别到的聊天内容会显示在这里", "setPlaceholderText")
        self.feed.setMaximumBlockCount(_LOG_LINES)
        self.feed.setFixedHeight(150)
        self.feed.hide()
        body.addWidget(self.feed)
        self._history_title()
        body.addStretch(1)

    def _build_settings(self):
        """整合管理中心：回复效果 / 联系人 / 记忆 / 模型 / 系统，底部固定保存条。"""
        self.settingsPage = QWidget(self.win)
        self.settingsPage.setObjectName("managementCenter")
        root = QVBoxLayout(self.settingsPage)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---- 管理中心顶栏 ----
        top_wrap = QWidget(self.settingsPage)
        top_box = QVBoxLayout(top_wrap)
        top_box.setContentsMargins(14, 10, 14, 8)
        top_box.setSpacing(8)
        heading = QHBoxLayout()
        heading.setSpacing(6)
        self.hubBackButton = _tool(FIF.RETURN, "返回回复建议（Esc）", self._back_home, top_wrap)
        heading.addWidget(self.hubBackButton)
        heading.addWidget(_tlabel("管理中心", 20, _INK, True), 1)
        self.langQuickButton = PushButton("", top_wrap)
        self.langQuickButton.setFocusPolicy(Qt.StrongFocus)
        self.langQuickButton.setMinimumHeight(28)
        self.langQuickButton.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        bind(self.langQuickButton, "切换界面语言（中文 / 한국어）", "setToolTip")
        bind(self.langQuickButton, "切换界面语言（中文 / 한국어）", "setAccessibleName")
        _style_chip_button(self.langQuickButton, active=False)
        self.langQuickButton.clicked.connect(self._toggle_language_quick)
        heading.addWidget(self.langQuickButton)
        top_box.addLayout(heading)

        # ---- 响应式分页导航栏 ----
        self.hubNavGrid = QGridLayout()
        self.hubNavGrid.setContentsMargins(0, 0, 0, 0)
        self.hubNavGrid.setSpacing(5)
        for idx, (key, _icon, title_key, tip_key) in enumerate(_HUB_TABS, start=1):
            btn = bind(PushButton(""), title_key)
            btn.setFocusPolicy(Qt.StrongFocus)
            btn.setMinimumWidth(0)
            btn.setMinimumHeight(28)
            btn.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
            bind(btn, lambda tk=tip_key, n=idx: f"{T(tk)} (Alt+{n})", "setToolTip")
            bind(btn, title_key, "setAccessibleName")
            btn.clicked.connect(lambda _=False, k=key: self.select_hub_tab(k))
            self.hubNavButtons[key] = btn
        top_box.addLayout(self.hubNavGrid)
        root.addWidget(top_wrap)
        root.addWidget(_hairline())

        # ---- 五个分组滚动页 ----
        self.hubStack = QStackedWidget(self.settingsPage)
        root.addWidget(self.hubStack, 1)

        self._build_effect_tab()
        self._build_contacts_tab()
        self._build_memory_tab()
        self._build_models_tab()
        self._build_system_tab()

        # ---- 底部固定反馈 + 保存栏 ----
        root.addWidget(_hairline())
        bottom = QWidget(self.settingsPage)
        bottom_box = QVBoxLayout(bottom)
        bottom_box.setContentsMargins(14, 8, 14, 10)
        bottom_box.setSpacing(6)
        self.settingsFeedback = _label("", 12, _ACCENT)
        self.settingsFeedback.hide()
        bottom_box.addWidget(self.settingsFeedback)
        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.backButton = bind(PushButton(""), "返回")
        self.backButton.setFocusPolicy(Qt.StrongFocus)
        self.backButton.clicked.connect(self._back_home)
        actions.addWidget(self.backButton)
        actions.addStretch(1)
        self.saveButton = bind(PrimaryPushButton(""), "保存设置")
        self.saveButton.setFocusPolicy(Qt.StrongFocus)
        self.saveButton.clicked.connect(self._save)
        actions.addWidget(self.saveButton)
        bottom_box.addLayout(actions)
        bottom_box.addWidget(self._hint("保存后用于下一次生成的回复。"))
        root.addWidget(bottom)

        self.pages.addWidget(self.settingsPage)
        self._load_settings()
        self.select_hub_tab("effect")

    def _add_hub_tab(self, key):
        scroll, body = self._make_scroll()
        self.hubStack.addWidget(scroll)
        self._hubTabs[key] = scroll
        return scroll, body

    def _build_effect_tab(self):
        _, body = self._add_hub_tab("effect")

        # 当前回复效果状态概览
        status_card, status_box = self._section("当前状态")
        chips_grid = QGridLayout()
        chips_grid.setContentsMargins(0, 0, 0, 0)
        chips_grid.setSpacing(6)
        self.personaChip = _label("", 11, _MUTED)
        self.personaChip.setWordWrap(False)
        self.personaChip.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.personaPill = _Pill(self.personaChip, "#e8eeea", fit=True)
        bind(self.personaPill, "候选会按你在设置里填写的「我的人设」来写；留空时照着你最近的消息模仿。", "setToolTip")
        self.contextChip = _label("", 11, _MUTED)
        self.contextChip.setWordWrap(False)
        self.contextChip.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.contextPill = _Pill(self.contextChip, "#e8eeea", fit=True)
        bind(self.contextPill, "根据消息复杂度自动调整，设置中可修改上限。", "setToolTip")
        self.autoLearnChip = _label("", 11, _MUTED)
        self.autoLearnChip.setWordWrap(False)
        self.autoLearnChip.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        self.autoLearnPill = _Pill(self.autoLearnChip, "#e8eeea", fit=True)
        chips_grid.addWidget(self.personaPill, 0, 0, Qt.AlignLeft)
        chips_grid.addWidget(self.contextPill, 0, 1, Qt.AlignLeft)
        chips_grid.addWidget(self.autoLearnPill, 1, 0, 1, 2, Qt.AlignLeft)
        chips_grid.setColumnStretch(2, 1)
        status_box.addLayout(chips_grid)
        body.addWidget(status_card)

        # 我的人设卡
        persona = _Surface(accent=True)
        pbox = QVBoxLayout(persona)
        pbox.setContentsMargins(16, 13, 16, 13)
        pbox.setSpacing(8)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        prow.addWidget(_tlabel("我的人设", 15, _INK, True), 1)
        self.personaButton = bind(PrimaryPushButton(""), "修改人设")
        self.personaButton.setFocusPolicy(Qt.StrongFocus)
        self.personaButton.clicked.connect(self._edit_persona)
        prow.addWidget(self.personaButton)
        pbox.addLayout(prow)
        self.personaPreview = _label("", 12, _BODY)
        pbox.addWidget(self.personaPreview)
        body.addWidget(persona)

        # 人设弹窗
        self.personaDialog = QDialog(self.win)
        bind(self.personaDialog, "修改你的人设", "setWindowTitle")
        self.personaDialog.setModal(True)
        self.personaDialog.resize(430, 406)
        self.personaDialog.setStyleSheet("QDialog {background: #f5f8f6;}")
        dlg_box = QVBoxLayout(self.personaDialog)
        dlg_box.setContentsMargins(20, 18, 20, 18)
        dlg_box.setSpacing(12)
        dlg_box.addWidget(_tlabel("我的人设", 17, _INK, True))
        self.personaEdit = PlainTextEdit()
        bind(self.personaEdit, PERSONA_PLACEHOLDER, "setPlaceholderText")
        bind(self.personaEdit, "我的人设", "setAccessibleName")
        self.personaEdit.setMinimumHeight(150)
        _style_persona_editor(self.personaEdit)
        self.personaEdit.textChanged.connect(self._update_persona_count)
        dlg_box.addWidget(self.personaEdit)
        count_row = QHBoxLayout()
        count_row.setSpacing(8)
        self.personaCount = _label("", 11, _MUTED)
        self.personaCount.setWordWrap(False)
        count_row.addWidget(self.personaCount, 1)
        count_row.addWidget(_tlabel("留空也可以", 11, _MUTED))
        dlg_box.addLayout(count_row)
        self.personaError = _tlabel("保存失败，请检查配置文件是否可写后重试。", 12, "#b42318")
        dlg_box.addWidget(self.personaError)
        buttons = QHBoxLayout()
        buttons.addStretch()
        cancel = bind(PushButton(""), "取消")
        cancel.clicked.connect(self.personaDialog.reject)
        buttons.addWidget(cancel)
        self.savePersona = bind(PrimaryPushButton(""), "保存人设")
        self.savePersona.clicked.connect(self._save_persona)
        buttons.addWidget(self.savePersona)
        dlg_box.addLayout(buttons)
        self.personaDialog.finished.connect(lambda _: self.personaEdit.clear())

        # 回复偏好与风格学习
        preference, box = self._section("回复偏好")
        pref_action = QHBoxLayout()
        pref_action.setSpacing(8)
        self.preferenceButton = bind(PushButton(FIF.EDIT, ""), "打开回复偏好")
        self.preferenceButton.setFocusPolicy(Qt.StrongFocus)
        self.preferenceButton.clicked.connect(self._open_preferences)
        pref_action.addWidget(self.preferenceButton)
        self.sampleButton = bind(PushButton(FIF.EDIT, ""), "个人回复样本库")
        self.sampleButton.clicked.connect(self._open_samples)
        pref_action.addWidget(self.sampleButton)
        pref_action.addStretch(1)
        box.addLayout(pref_action)
        box.addWidget(self._hint("管理手动确认样例与自动风格统计，仅在本机按对象与场景统计，不另存原文。"))

        note_label = _tlabel("对象 / 场景备注（可选）", 13)
        box.addWidget(note_label)
        self.contextNoteEdit = LineEdit()
        self.contextNoteEdit.setMinimumWidth(0)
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
        self.learnSwitch.setFocusPolicy(Qt.StrongFocus)
        bind(self.learnSwitch, "开", "setOnText")
        bind(self.learnSwitch, "关", "setOffText")
        bind(self.learnSwitch, "自动学习我的聊天风格", "setAccessibleName")
        bind(self.learnSwitch, "按会话和场景统计新回复，不另存原文。同名会话可能混用。", "setToolTip")
        learn_row.addWidget(self.learnSwitch)
        box.addLayout(learn_row)
        body.addWidget(preference)
        body.addStretch(1)

    def _build_contacts_tab(self):
        _, body = self._add_hub_tab("contacts")

        summary_card, sbox = self._section("当前会话联系人", accent=True)
        self.contactChatLabel = _label("", 13, _INK, True)
        sbox.addWidget(self.contactChatLabel)
        self.contactCountLabel = _label("", 12, _BODY)
        sbox.addWidget(self.contactCountLabel)
        self.contactMatchLabel = _label("", 12, _MUTED)
        sbox.addWidget(self.contactMatchLabel)
        body.addWidget(summary_card)

        manage_card, mbox = self._section("联系人画像")
        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.profileButton = bind(PrimaryPushButton(FIF.PEOPLE, ""), "打开联系人画像")
        self.profileButton.setFocusPolicy(Qt.StrongFocus)
        self.profileButton.clicked.connect(self._open_profiles)
        btn_row.addWidget(self.profileButton)
        btn_row.addStretch(1)
        mbox.addLayout(btn_row)
        mbox.addWidget(self._hint(
            "本机画像仅在点击「本次使用并刷新」后随当次起草发送一次，不自动沿用到其他会话。"
        ))
        body.addWidget(manage_card)
        body.addStretch(1)

    def _build_memory_tab(self):
        _, body = self._add_hub_tab("memory")

        overview_card, obox = self._section("本地记忆概览", accent=True)
        self.memorySummaryLabel = _label("", 13, _INK, True)
        obox.addWidget(self.memorySummaryLabel)
        obox.addWidget(self._hint(
            "存档位置：程序目录的 data/archive/；只保存 OCR 识别到的文字，不存截图，不碰微信数据库。"
        ))
        body.addWidget(overview_card)

        archive_card, abox = self._section("存档与历史补录")
        action_grid = QGridLayout()
        action_grid.setContentsMargins(0, 0, 0, 0)
        action_grid.setSpacing(8)
        self.viewArchiveButton = bind(PrimaryPushButton(FIF.HISTORY, ""), "查看聊天存档")
        self.viewArchiveButton.setFocusPolicy(Qt.StrongFocus)
        self.viewArchiveButton.setMinimumWidth(0)
        bind(self.viewArchiveButton, "查看本机存档、搜索消息或删除单个会话", "setToolTip")
        self.viewArchiveButton.clicked.connect(self._open_archive)
        action_grid.addWidget(self.viewArchiveButton, 0, 0)

        self.backfillButton = bind(PushButton(FIF.UP, ""), "补录历史")
        self.backfillButton.setFocusPolicy(Qt.StrongFocus)
        self.backfillButton.setMinimumWidth(0)
        bind(self.backfillButton, "补录历史：自动向上翻页，把更早的消息 OCR 进本地存档（不会触发回复）", "setToolTip")
        self.backfillButton.clicked.connect(self._toggle_backfill)
        action_grid.addWidget(self.backfillButton, 0, 1)

        self.clearArchiveButton = bind(PushButton(FIF.DELETE, ""), "清空聊天存档")
        self.clearArchiveButton.setFocusPolicy(Qt.StrongFocus)
        self.clearArchiveButton.setMinimumWidth(0)
        bind(self.clearArchiveButton, "删除本机所有会话的长期记忆存档（不可恢复）", "setToolTip")
        self.clearArchiveButton.clicked.connect(self._clear_archive)
        action_grid.addWidget(self.clearArchiveButton, 1, 0, 1, 2)
        abox.addLayout(action_grid)

        self.backfillHint = _label("", 12, _MUTED)
        bind(self.backfillHint, lambda: T("自动补历史：点「补录历史」后会自动向上翻 {pages} 页并识别；设置里可改页数").format(
            pages=settings.backfill_pages()
        ))
        abox.addWidget(self.backfillHint)
        body.addWidget(archive_card)

        memory, box = self._section("长期记忆")
        memory_row = QHBoxLayout()
        memory_row.addWidget(_tlabel("启用长期记忆", 13), 1)
        self.memorySwitch = SwitchButton()
        self.memorySwitch.setFocusPolicy(Qt.StrongFocus)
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
        self.semanticSwitch.setFocusPolicy(Qt.StrongFocus)
        bind(self.semanticSwitch, "开", "setOnText")
        bind(self.semanticSwitch, "关", "setOffText")
        bind(self.semanticSwitch, "语义检索", "setAccessibleName")
        semantic_row.addWidget(self.semanticSwitch)
        box.addLayout(semantic_row)
        box.addWidget(self._hint(
            "按意思找旧消息：用 OpenRouter 的 baai/bge-m3 embedding 召回，再和关键词混合排序；"
            "embedding 失败或关闭时自动退回关键词。首次会缓存向量。"
        ))

        auto_row = QHBoxLayout()
        auto_row.addWidget(_tlabel("自动补录页数", 13), 1)
        self.backfillPagesBox = SpinBox()
        self.backfillPagesBox.setRange(1, 100)
        bind(self.backfillPagesBox, " 页", "setSuffix")
        bind(self.backfillPagesBox, "自动补录时向上滚多少页；默认 20 页", "setToolTip")
        auto_row.addWidget(self.backfillPagesBox)
        box.addLayout(auto_row)
        box.addWidget(self._hint(
            "点主界面「补录历史」后会自动向上滚这么多页；每页识别完再翻下一页，中途可点「结束补录」停下。"
        ))
        body.addWidget(memory)
        body.addStretch(1)

    def _build_models_tab(self):
        _, body = self._add_hub_tab("models")

        status_card, sbox = self._section("模型状态与耗时", accent=True)
        self.modelSummaryLabel = _label("", 13, _INK, True)
        sbox.addWidget(self.modelSummaryLabel)
        self.healthLabel = _label("", 12, _MUTED)
        bind(self.healthLabel, "首字从发起请求计时；预览和总计从消息识别开始计时。无数据时显示横线。", "setToolTip")
        sbox.addWidget(self.healthLabel)
        self.healthTimer = QTimer(self.healthLabel)
        self.healthTimer.timeout.connect(self._refresh_health)
        self.healthTimer.start(1000)
        body.addWidget(status_card)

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
        self.effortLabel = _tlabel("实时推理强度", 13)
        effort_row.addWidget(self.effortLabel, 1)
        self.effortBox = ComboBox()
        self.effortBox.setMinimumWidth(0)
        self.effortBox.addItems([T(x) for x in ("接口默认", "低", "中", "高")])
        bind(self.effortBox, "仅用于兼容 reasoning_effort 的模型。参数报错时选接口默认。", "setToolTip")
        effort_row.addWidget(self.effortBox)
        box.addLayout(effort_row)

        think_row = QHBoxLayout()
        think_row.addWidget(_tlabel("后台摘要与校对开启思考模式", 13), 1)
        self.thinkingSwitch = SwitchButton()
        self.thinkingSwitch.setFocusPolicy(Qt.StrongFocus)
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
        body.addStretch(1)

    def _build_system_tab(self):
        _, body = self._add_hub_tab("system")

        # 界面语言：选了就立即生效并保存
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

        system, box = self._section("系统设置")
        update_row = QHBoxLayout()
        update_row.addWidget(_tlabel("启动时检查更新", 13), 1)
        self.updateSwitch = SwitchButton()
        self.updateSwitch.setFocusPolicy(Qt.StrongFocus)
        bind(self.updateSwitch, "开", "setOnText")
        bind(self.updateSwitch, "关", "setOffText")
        bind(self.updateSwitch, "启动时检查更新", "setAccessibleName")
        update_row.addWidget(self.updateSwitch)
        box.addLayout(update_row)

        debug_row = QHBoxLayout()
        debug_row.addWidget(_tlabel("调试视图", 13), 1)
        self.debugSwitch = SwitchButton()
        self.debugSwitch.setFocusPolicy(Qt.StrongFocus)
        bind(self.debugSwitch, "开", "setOnText")
        bind(self.debugSwitch, "关", "setOffText")
        bind(self.debugSwitch, "调试视图", "setAccessibleName")
        self.debugSwitch.checkedChanged.connect(self._debug_toggled)  # 立刻生效，不等「保存设置」
        debug_row.addWidget(self.debugSwitch)
        box.addLayout(debug_row)
        body.addWidget(system)

        transfer, box = self._section("配置导入与导出")
        transfer_btns = QHBoxLayout()
        transfer_btns.setSpacing(8)
        self.exportConfigButton = bind(PushButton(""), "导出配置")
        self.exportConfigButton.setFocusPolicy(Qt.StrongFocus)
        self.exportConfigButton.setMinimumWidth(0)
        bind(self.exportConfigButton, "按选定范围导出配置，默认排除 API 密钥、样本和聊天正文", "setToolTip")
        self.exportConfigButton.clicked.connect(self._export_config)
        transfer_btns.addWidget(self.exportConfigButton, 1)
        self.importConfigButton = bind(PushButton(""), "导入配置")
        self.importConfigButton.setFocusPolicy(Qt.StrongFocus)
        self.importConfigButton.setMinimumWidth(0)
        bind(self.importConfigButton, "导入配置包或旧版 config.json，导入前自动备份", "setToolTip")
        self.importConfigButton.clicked.connect(self._import_config)
        transfer_btns.addWidget(self.importConfigButton, 1)
        box.addLayout(transfer_btns)
        box.addWidget(self._hint(
            "导入导出默认排除 API 密钥、聊天正文与表达样本；存档加密与备份由后续存档保护机制独立处理。"
        ))
        body.addWidget(transfer)
        body.addStretch(1)

    def _section(self, title, accent=False, badge=None):
        """管理中心卡片：标题 + 竖排内容区。"""
        card = _Surface(accent=accent)
        box = QVBoxLayout(card)
        box.setContentsMargins(15, 13, 15, 14)
        box.setSpacing(9)
        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(_tlabel(title, 15 if accent else 14, _INK if accent else _INK_SOFT, True), 1)
        if badge:
            badge_text, badge_fg, badge_bg = badge
            badge_label = bind(_label("", 11, badge_fg, True), badge_text)
            badge_label.setWordWrap(False)
            badge_label.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
            head.addWidget(_Pill(badge_label, badge_bg, fit=True))
        box.addLayout(head)
        return card, box

    def _hint(self, text):
        """字段下面的灰字说明：记下来，紧凑模式一起隐藏。"""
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
        group.keyState.setWordWrap(False)
        group.keyState.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        group.keyState.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        heading.addWidget(group.keyState)
        box.addLayout(heading)
        source_label = _tlabel("来源", 13)
        box.addWidget(source_label)
        group.providerBox = ComboBox()
        group.providerBox.setMinimumWidth(0)
        group.providerBox.addItems([table[i].name for i in group.ids])
        bind(group.providerBox, lambda: f"{T(title)} · {T('来源')}", "setAccessibleName")
        source_label.setBuddy(group.providerBox)
        box.addWidget(group.providerBox)
        if kind == "draft":  # 只有两个「自定义」来源要自己填地址，别的来源这一行藏着
            self.baseLabel = _label("Base URL", 13)
            box.addWidget(self.baseLabel)
            self.baseEdit = LineEdit()
            self.baseEdit.setMinimumWidth(0)
            bind(self.baseEdit, "https://你的服务/v1", "setPlaceholderText")
            bind(self.baseEdit, "自定义来源 Base URL", "setAccessibleName")
            self.baseLabel.setBuddy(self.baseEdit)
            box.addWidget(self.baseEdit)
        key_label = _tlabel("密钥", 13)
        box.addWidget(key_label)
        group.keyEdit = PasswordLineEdit()
        group.keyEdit.setMinimumWidth(0)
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
        row.setSpacing(6)
        group.modelBox = EditableComboBox()
        group.modelBox.setMinimumWidth(0)
        bind(group.modelBox, lambda: f"{T(title)} · {T('模型')}", "setAccessibleName")
        model_label.setBuddy(group.modelBox)
        row.addWidget(group.modelBox, 1)
        group.fetchButton = bind(PushButton(""), "测试连接" if kind == "draft" else "获取模型")
        group.fetchButton.setFocusPolicy(Qt.StrongFocus)
        group.fetchButton.setSizePolicy(QSizePolicy.Maximum, QSizePolicy.Fixed)
        if kind == "draft":
            bind(group.fetchButton, "测量模型列表接口耗时并刷新列表，不发送聊天内容", "setToolTip")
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
        """两组共用：密钥已配置/未配置、占位文案、自定义 Base URL 行的显隐，按实际宽度省略来源名。"""
        for group in (self.jev, self.draft):
            provider = self._provider_of(group)
            name = group.table[provider].name
            configured = bool(group.stored_key())
            bind(group.keyState, "已配置" if configured else "未配置")
            bind(group.keyEdit, "已配置，留空保留" if configured else
                 lambda name=name: T("输入 {name} API 密钥").format(name=name), "setPlaceholderText")
            box_w = group.providerBox.width()
            avail = max(110, box_w - 40) if box_w > 120 else (160 if self._compact else 260)
            shown = group.providerBox.fontMetrics().elidedText(name, Qt.ElideRight, avail)
            group.providerBox.setText(shown)
            group.providerBox.setToolTip(name if shown != name else "")
        custom = self._provider_of(self.draft) in providers.CUSTOM
        self.baseLabel.setVisible(custom)
        self.baseEdit.setVisible(custom)
        if hasattr(self, "effortBox"):
            supported = self._provider_of(self.draft) in ("custom_openai", "openai")
            self.effortBox.setVisible(supported)
            self.effortLabel.setVisible(supported)
        self._refresh_model_summary()

    def _refresh_model_summary(self):
        if not hasattr(self, "modelSummaryLabel"):
            return
        draft_p = self._provider_of(self.draft)
        jev_p = self._provider_of(self.jev)
        draft_m = self.draft.modelBox.text().strip() or self.draft.table[draft_p].default or "-"
        jev_m = self.jev.modelBox.text().strip() or self.jev.table[jev_p].default or "-"
        bind(self.modelSummaryLabel, lambda d=draft_m, j=jev_m: T("起草：{draft} · 判断：{jev}").format(draft=d, jev=j))

    def _refresh_health(self):
        if self.healthLabel.isVisible():
            provider = self._provider_of(self.draft)
            spec = providers.DRAFT_PROVIDERS[provider]
            url = self.baseEdit.text().strip() if provider in providers.CUSTOM else spec.base
            key = (url or "", self.draft.modelBox.text().strip() or spec.default)
            trace = timing.latest.get(key)
            self.healthLabel.setText(runtime.pool.report(key) + ("\n" + trace.report() if trace else ""))

    def _refresh_contacts_summary(self):
        if not hasattr(self, "contactChatLabel"):
            return
        chat = self._shown or ""
        bind(self.contactChatLabel, lambda c=chat: T("当前会话：{chat}").format(chat=c or T("尚未识别到会话")))
        try:
            from core.contact_profiles import Profiles
            profiles = Profiles(settings.data_dir())
            rows = profiles.entries()
            total = len(rows)
            matched = [row["label"] for row in rows.values() if chat and row.get("title") == chat]
            bind(self.contactCountLabel, lambda n=total: T("本机已保存 {count} 份联系人画像").format(count=n))
            if matched:
                labels = "、".join(matched[:4]) + ("…" if len(matched) > 4 else "")
                bind(self.contactMatchLabel, lambda lb=labels: T("匹配当前会话：{labels}").format(labels=lb))
            else:
                bind(self.contactMatchLabel, "当前会话尚未关联已保存画像，可打开画像管理新建或选择。")
        except (OSError, ValueError):
            bind(self.contactCountLabel, "本机画像暂不可读")
            bind(self.contactMatchLabel, "")

    def _refresh_memory_summary(self):
        if not hasattr(self, "memorySummaryLabel"):
            return
        try:
            from core.memory import MemoryStore
            store = MemoryStore(settings.data_dir(), limit=settings.archive_limit())
            items = store.list_chats()
            chats_n = len(items)
            msgs_n = sum(int(item.get("count") or 0) for item in items)
            if chats_n:
                bind(self.memorySummaryLabel,
                     lambda c=chats_n, m=msgs_n: T("已存档 {chats} 个会话 · 共 {messages} 条消息").format(
                         chats=c, messages=m
                     ))
            else:
                bind(self.memorySummaryLabel, "尚未生成本地聊天存档。")
        except (OSError, ValueError):
            bind(self.memorySummaryLabel, "本地存档暂不可读")

    def _open_profiles(self):
        if self.on_profiles:
            self.on_profiles()
            self._refresh_contacts_summary()
        else:
            self._settings_feedback("当前为预览模式，请在主程序中打开此管理窗口。")

    def _open_samples(self):
        if self.on_samples:
            self.on_samples()
        else:
            self._settings_feedback("当前为预览模式，请在主程序中打开此管理窗口。")

    def _open_preferences(self):
        if self._on_preferences:
            self._on_preferences()
        else:
            self._settings_feedback("当前为预览模式，请在主程序中打开此管理窗口。")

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
                if spec.keep:
                    models = [m for m in models if spec.keep(m)]
            reason = "" if models else "这个来源没返回任何模型"
        except Exception as exc:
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
        latency = time.monotonic() - group.started
        if not models:
            bind(group.status, reason or "获取失败，检查密钥、网络或 Base URL")
            return
        current = group.modelBox.text().strip()
        group.modelBox.clear()
        group.modelBox.addItems(models)
        if current in models:
            group.modelBox.setCurrentIndex(models.index(current))
        else:
            group.modelBox.setText(current)
        bind(group.status, lambda: T("共 {count} 个").format(count=len(models)) + f" · {latency:.2f}s")
        self._refresh_model_summary()

    def _set_group(self, group, provider, model):
        """把存下来的来源和模型放回一组控件里；填充不算用户操作，别触发换来源的重置。"""
        group.providerBox.blockSignals(True)
        group.providerBox.setCurrentIndex(group.ids.index(provider))
        group.providerBox.blockSignals(False)
        group.keyEdit.clear()
        group.modelBox.clear()
        group.modelBox.setText(model)
        bind(group.status, "", "setText")

    def _sync_quick_lang_button(self):
        if hasattr(self, "langQuickButton"):
            self.langQuickButton.setText("한국어" if i18n.language() == "zh" else "中文")

    def _toggle_language_quick(self):
        next_index = 1 if i18n.language() == "zh" else 0
        self.languageBox.setCurrentIndex(next_index)

    def _load_language(self):
        lang = i18n.language()
        index = next((i for i, (_, code) in enumerate(LANGUAGES) if code == lang), 0)
        self.languageBox.blockSignals(True)
        self.languageBox.setCurrentIndex(index)
        self.languageBox.blockSignals(False)
        bind(self.languageHint, "选择后立即生效，并自动保存。", "setText")
        self.languageOverrideHint.setVisible(bool(os.environ.get("JEVCHAT_LANG", "").strip()))
        self._sync_quick_lang_button()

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
        self.app.setApplicationDisplayName(T("高情商回复"))
        i18n.retranslate(self.win)
        if getattr(self, "_archiveWin", None) is not None:
            self._archiveWin.retranslate()
        self._sync_quick_lang_button()
        self._update_persona_count()
        self._refresh_chips()
        self._refresh_contacts_summary()
        self._refresh_memory_summary()
        self._refresh_model_summary()
        for i, label in enumerate(("接口默认", "低", "中", "高")):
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
        """回复效果概览：人设状态、上下文上限、自动学习状态与人设摘要。"""
        raw_persona = settings.persona().strip()
        has_persona = bool(raw_persona)
        if has_persona:
            self.personaPill.set_colors(_ACCENT, "#d7f7e2")
            snippet = " ".join(raw_persona.split())
            if len(snippet) > 48:
                snippet = snippet[:48] + "…"
            bind(self.personaPreview, lambda n=len(raw_persona), p=snippet: T("已写 {count} 字 · {preview}").format(
                count=n, preview=p
            ))
        else:
            self.personaPill.set_colors(_MUTED, "#e8eeea")
            bind(self.personaPreview, "尚未填写人设，将按你最近发出的消息模仿语气。")
        bind(self.personaChip, "人设已启用" if has_persona else "未填写人设")
        bind(self.contextChip, lambda: T("动态 · 最多 {count} 条").format(count=settings.context()))
        auto_on = settings.auto_learn()
        self.autoLearnPill.set_colors(_ACCENT if auto_on else _MUTED, "#d7f7e2" if auto_on else "#e8eeea")
        bind(self.autoLearnChip, "自动学习已开启" if auto_on else "自动学习已关闭")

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
        self._sync_model_fields()
        self._refresh_contacts_summary()
        self._refresh_memory_summary()
        self.settingsFeedback.hide()

    def _save(self):
        jev_provider = self._provider_of(self.jev)
        draft_provider = self._provider_of(self.draft)
        base = self.baseEdit.text().strip()
        if draft_provider in providers.CUSTOM and not base:
            self.select_hub_tab("models")
            self._settings_feedback("自定义来源要填 Base URL。", error=True)
            self.baseEdit.setFocus()
            return
        for group, provider in ((self.jev, jev_provider), (self.draft, draft_provider)):
            name = group.table[provider].name
            if not group.keyEdit.text().strip() and not group.stored_key():
                self.select_hub_tab("models")
                self._settings_feedback(lambda group=group:
                                        T("请先填写 {name} 的 API 密钥。").format(name=T(group.keyTitle)), error=True)
                group.keyEdit.setFocus()
                return
            if not group.modelBox.text().strip():
                self.select_hub_tab("models")
                self._settings_feedback(lambda name=name: T("{name} 请先获取并选择一个模型。").format(name=name), error=True)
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
        """清空聊天存档：调用 main 清本地存档 + 内存历史，然后给反馈。"""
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
            self._refresh_memory_summary()
        self._settings_feedback(T("已清空本地聊天存档（{count} 个会话）。").format(count=removed))

    def _open_archive(self):
        """打开「查看聊天存档」窗口；关掉再开会复用同一个窗口并刷新。"""
        try:
            from app.archivewin import ArchiveWindow
            from core.memory import MemoryStore
            store = MemoryStore(settings.data_dir(), limit=settings.archive_limit())
            win = getattr(self, "_archiveWin", None)
            if win is None:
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

    def select_hub_tab(self, tab):
        """切换整合管理中心的标签页并刷新该页状态摘要。"""
        if tab not in self._hubTabs:
            tab = "effect"
        self._active_tab = tab
        self.hubStack.setCurrentWidget(self._hubTabs[tab])
        self._hubTabs[tab].verticalScrollBar().setValue(0)
        for key, btn in self.hubNavButtons.items():
            _style_chip_button(btn, active=(key == tab))
        if self.pages.currentWidget() == self.settingsPage and self.win.focusWidget() in self.hubNavButtons.values():
            self.hubNavButtons[tab].setFocus()
        if tab == "contacts":
            self._refresh_contacts_summary()
        elif tab == "memory":
            self._refresh_memory_summary()
        elif tab == "models":
            self._refresh_model_summary()
            self._refresh_health()
        elif tab == "effect":
            self._refresh_chips()

    def current_hub_tab(self):
        return self._active_tab

    def open_settings(self, tab=None):
        """打开整合管理中心；首次未配置模型时默认直达「模型」页，避免翻找。"""
        if not isinstance(tab, str) or tab not in self._hubTabs:
            tab = "models" if not settings.has_llm_key() else (self._active_tab or "effect")
        if self.pages.currentWidget() != self.settingsPage:
            self._load_settings()
        self.pages.setCurrentWidget(self.settingsPage)
        self.select_hub_tab(tab)
        self.settingsButton.setEnabled(False)
        if tab == "system":
            self.languageBox.setFocus()
        elif tab == "models" and not settings.has_llm_key():
            self.draft.keyEdit.setFocus()
        else:
            self.hubNavButtons[tab].setFocus()

    def _back_home(self):
        self.jev.keyEdit.clear()
        self.draft.keyEdit.clear()
        self._refresh_chips()
        self.pages.setCurrentWidget(self.home)
        self.settingsButton.setEnabled(True)
        if self.cards and self.cards[0].fillButton.isEnabled():
            self.cards[0].fillButton.setFocus()
        else:
            self.refreshButton.setFocus()

    def bind_preferences(self, callback):
        self._on_preferences = callback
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
        """「补录历史」按钮：进入/结束；状态由 main 通过 set_backfill 回报。"""
        if self.on_backfill_toggle:
            self.on_backfill_toggle(not self._backfilling)

    def set_backfill(self, active):
        """main 回报补录模式已开/已关：同步更新管理中心与主界面快捷停靠条。"""
        self._backfilling = bool(active)
        self.backfillBanner.setVisible(self._backfilling)
        if active:
            self.backfillButton.setIcon(FIF.ACCEPT)
            bind(self.backfillButton, "结束补录")
            bind(self.backfillButton, "结束补录并回到正常采集", "setToolTip")
            bind(self.backfillHint, lambda: T(
                "正在自动补录：每次向上滚一页、识别完再翻下一页（设置里默认 {pages} 页）；可点「结束补录」提前停"
            ).format(pages=settings.backfill_pages()))
        else:
            self.backfillButton.setIcon(FIF.UP)
            bind(self.backfillButton, "补录历史")
            bind(self.backfillButton, "补录历史：自动向上翻页，把更早的消息 OCR 进本地存档（不会触发回复）", "setToolTip")
            bind(self.backfillHint, lambda: T(
                "自动补历史：点「补录历史」后会自动向上翻 {pages} 页并识别；设置里可改页数"
            ).format(pages=settings.backfill_pages()))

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
        if self._busy or self.cands:
            return
        if not on:
            bind(self.emptyTitle, "采集已暂停", "setText")
            bind(self.emptyHint, "聊天内容暂时不再读取。\n打开标题栏的开关，继续接收新消息。", "setText")
            self.setupButton.setVisible(not configured)
        else:
            self._empty_text()

    def preview_reply(self, text):
        if self._busy:
            self.firstReply.setText(text)
            self.firstReply.show()
            self.previewCard.show()

    def set_busy(self, busy):
        self.firstReply.hide()
        self.previewCard.hide()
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
        self.previewCard.hide()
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
        if isinstance(entry, str):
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
        self.latest.setText(text if len(text) <= 140 else text[:140] + "…")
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
        browsing = self._shown != self._chat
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
        self._refresh_contacts_summary()
        self.show_cached(self.result_of(title) if self.result_of else None)

    def _follow_text(self):
        active = bool(self._chat)
        self.chatFollowPill.setVisible(active)
        if active:
            following = self._shown == self._chat
            self.chatFollowPill.set_colors(_ACCENT if following else "#93611d",
                                           "#dff7e8" if following else "#fbf1e2")
            bind(self.chatFollow, "跟随" if following else "浏览中")
        else:
            bind(self.chatFollow, "")

    def show_cached(self, result):
        """把某个会话上次的结果放回界面；没有就回到空态。浏览别的会话时只给看不给填。"""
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
        for display_pos, index in enumerate(ordered(levels, best), start=1):
            card = _ReplyCard(self, index, levels[index],
                              primary=index == best and levels[index] == "high",
                              local=index in result.get("local", []),
                              display_pos=display_pos)
            card.set_available(self._current)
            self.replyBox.addWidget(card)
            self.cards.append(card)
        self.update_insight(result)
        self.empty.setVisible(not self.cands)
        self.referenceNote.setVisible(bool(self.cands) and not self._compact)
        updated_at = datetime.now().strftime("%H:%M")
        bind(self.updated, lambda: updated_at + " " + T("更新"))
        if result.get("local"):
            reason = result.get("reason") or ("部分回复未通过检查" if result.get("rejected") else "模型未给齐三档")
            self.set_status(lambda r=reason: T("{reason}，本地备选请核对后再用").format(reason=T(r)), "warning")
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
        tension_key = ("气氛紧张" if score >= 6 else "需要留意" if score >= 3 else "气氛轻松") if valid_score else ""
        bind(self.tension, tension_key)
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
