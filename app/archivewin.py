# -*- coding: utf-8 -*-
"""「查看聊天存档」管理窗口：按会话看 OCR 存档、长期记忆摘要，支持本地文字搜索。

搜索仅在本地进行。重建摘要经确认后调用起草模型。
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
    QMessageBox, QPushButton, QVBoxLayout, QWidget,
)

if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import i18n
from app.i18n import T, bind

_INK = "#223329"
_MUTED = "#7a8c82"
_LINE = "#dbe4de"
_GREEN = "#2f8f62"


def _speaker(m: dict) -> str:
    if m.get("who") == "her":
        return m.get("name") or T("对方")
    return T("我")


def format_message(m: dict) -> str:
    when = str(m.get("observed_at") or "")[:16]
    source = m.get("time_source")
    if source == "timeline_approx":
        when = "~" + when  # 附近没有时间线，按相邻时间近似
    elif source != "timeline":
        when = when + T("（录入）")  # 旧存档/没赶时间线：这是应用看到它的时间，不是聊天时间
    prefix = f"[{when}] " if when else ""
    return f"{prefix}{_speaker(m)}: {m.get('text', '')}"


class ArchiveWindow(QDialog):
    def __init__(self, store, parent=None, *, on_delete=None, on_rebuild=None):
        self.on_rebuild = on_rebuild
        self.rebuilding = set()
        self.on_delete = on_delete
        super().__init__(parent)
        self.store = store
        self._data = None
        bind(self, "聊天存档 · 高情商回复", "setWindowTitle")
        self.resize(600, 640)
        self.setMinimumSize(420, 420)
        self.setStyleSheet(
            f"QDialog {{ background: #f3f6f4; }}"
            f"QLabel {{ color: {_INK}; }}"
            f"QComboBox, QLineEdit {{ background: #ffffff; border: 1px solid {_LINE};"
            " border-radius: 8px; padding: 6px 8px; color: #223329; }"
            f"QComboBox:focus, QLineEdit:focus {{ border: 1px solid {_GREEN}; }}"
            f"QPlainTextEdit {{ background: #ffffff; border: 1px solid {_LINE};"
            " border-radius: 10px; padding: 8px; color: #223329; }"
            f"QPushButton {{ background: #ffffff; border: 1px solid {_LINE};"
            " border-radius: 8px; padding: 6px 14px; color: #223329; }"
            f"QPushButton:hover {{ border: 1px solid {_GREEN}; }}"
            f"QPushButton#primary {{ background: {_GREEN}; border: 1px solid {_GREEN}; color: #ffffff; }}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        title = bind(QLabel(), "聊天存档")
        f = QFont()
        f.setPointSize(15)
        f.setBold(True)
        title.setFont(f)
        root.addWidget(title)
        hint = bind(QLabel(),
            "查看本机 OCR 存档和长期记忆摘要；搜索只在本机做，不会把存档发给模型。\n"
            "时间取微信聊天界面的时间线；~ 是按相邻时间线近似，标「录入」的是旧存档/没赶时间线的时间。"
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {_MUTED};")
        root.addWidget(hint)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(bind(QLabel(), "会话"))
        self.chatBox = QComboBox()
        self.chatBox.setMinimumWidth(0)
        self.chatBox.currentIndexChanged.connect(self._show_chat)
        row.addWidget(self.chatBox, 1)
        refresh = bind(QPushButton(), "刷新")
        refresh.clicked.connect(self.refresh)
        row.addWidget(refresh)
        root.addLayout(row)

        self.searchEdit = QLineEdit()
        bind(self.searchEdit, "搜索消息文字或发言人…", "setPlaceholderText")
        self.searchEdit.setClearButtonEnabled(True)
        self.searchEdit.textChanged.connect(self._render)
        root.addWidget(self.searchEdit)

        summary_row = QHBoxLayout()
        self.summaryLabel = QLabel()
        self.summaryLabel.setWordWrap(True)
        summary_row.addWidget(self.summaryLabel, 1)
        self.layerBox = QComboBox()
        bind(self.layerBox, "选择记忆分层", "setAccessibleName")
        self._layer_labels()
        self.layerBox.currentIndexChanged.connect(self._render)
        summary_row.addWidget(self.layerBox)
        self.rebuildButton = bind(QPushButton(), "重建摘要")
        self.rebuildButton.setAutoDefault(False)
        self.rebuildButton.clicked.connect(self.rebuild_current)
        summary_row.addWidget(self.rebuildButton)
        root.addLayout(summary_row)
        self.summaryBox = QPlainTextEdit()
        self.summaryBox.setReadOnly(True)
        self.summaryBox.setFixedHeight(104)
        bind(self.summaryBox, "这个会话还没有长期记忆摘要（攒够 20 条未摘要消息后自动生成）。", "setPlaceholderText")
        root.addWidget(self.summaryBox)

        self.text = QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        root.addWidget(self.text, 1)

        foot = QHBoxLayout()
        self.countLabel = QLabel("")
        self.countLabel.setStyleSheet(f"color: {_MUTED};")
        foot.addWidget(self.countLabel, 1)
        self.deleteButton = bind(QPushButton(), "删除当前会话")
        self.deleteButton.setAutoDefault(False)
        self.deleteButton.setStyleSheet("QPushButton {color:#b42318;} QPushButton:hover {background:#fff1ef; border-color:#efaaa3;} QPushButton:disabled {color:#a5aaa7;}")
        self.deleteButton.clicked.connect(self.delete_current)
        foot.addWidget(self.deleteButton)
        close = bind(QPushButton(), "关闭")
        close.setObjectName("primary")
        close.clicked.connect(self.close)
        foot.addWidget(close)
        root.addLayout(foot)
        self.refresh()

    def _layer_labels(self):
        from core.memory_layers import LABELS
        group = self.layerBox.currentData()
        self.layerBox.blockSignals(True)
        self.layerBox.clear()
        self.layerBox.addItem(T("滚动摘要"), "")
        for key, label in LABELS.items():
            self.layerBox.addItem(T("{label} · 查看来源").format(label=T(label)), key)
        self.layerBox.setCurrentIndex(max(0, self.layerBox.findData(group)))
        self.layerBox.blockSignals(False)

    def retranslate(self):
        i18n.retranslate(self)
        self._layer_labels()
        self.refresh()

    def rebuild_current(self):
        title = self.chatBox.currentData()
        if not title or not self.on_rebuild or title in self.rebuilding:
            return
        messages = self.store.load(title)["messages"]
        if not messages:
            self.refresh()
            return
        from core.memory import SUMMARY_CHUNK
        batches = (len(messages) + SUMMARY_CHUNK - 1) // SUMMARY_CHUNK
        box = QMessageBox(self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowTitle(T("重建长期记忆摘要"))
        box.setText(T("用「{title}」的全部 {count} 条存档重新生成摘要？").format(title=title, count=len(messages)))
        box.setInformativeText(T("将分 {batches} 批发送到当前起草模型，可能产生费用。"
                               "全部成功后才替换旧摘要，原始消息不变。").format(batches=batches))
        cancel = box.addButton(T("取消"), QMessageBox.ButtonRole.RejectRole)
        confirm = box.addButton(T("重建摘要"), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() != confirm:
            return
        self.rebuilding.add(title)
        self._summary_state()
        try:
            self.on_rebuild(title, messages, self._rebuilt)
        except RuntimeError as exc:
            self._rebuilt(title, str(exc))

    def _summary_state(self):
        title = self.chatBox.currentData()
        busy = title in self.rebuilding
        self.summaryLabel.setText(T("正在重建摘要…") if busy else T("长期记忆摘要"))
        from . import chatapps
        self.rebuildButton.setEnabled(bool(title and self.on_rebuild and not busy
                                           and not chatapps.group_title(title)
                                           and not chatapps.group_archive((self._data or {}).get("messages", []))
                                           and (self._data or {}).get("messages")))

    def _rebuilt(self, title, status):
        self.rebuilding.discard(title)
        if self.chatBox.currentData() == title:
            self.refresh()
            self.summaryLabel.setText(T(status))

    def delete_current(self):
        chat = self.chatBox.currentData()
        if not chat or not self.on_delete:
            return
        count = len(self.store.load(chat).get("messages") or [])
        box = QMessageBox(self)
        box.setWindowTitle(T("删除当前会话"))
        box.setIcon(QMessageBox.Icon.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(T("删除「{chat}」的全部 {count} 条本地消息？").format(chat=chat, count=count))
        box.setInformativeText(T("同时删除该会话的摘要和检索缓存，无法撤销。微信里的消息不受影响。继续采集时，屏幕上的消息可能再次存档。"))
        cancel = box.addButton(T("取消"), QMessageBox.ButtonRole.RejectRole)
        remove = box.addButton(T("确认删除"), QMessageBox.ButtonRole.DestructiveRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() != remove:
            return
        try:
            self.on_delete(chat, count)
        except (OSError, RuntimeError) as exc:
            QMessageBox.warning(self, T("未完成删除"), T(str(exc)))
        self.refresh()

    def refresh(self):
        current = self.chatBox.currentData()
        chats = self.store.list_chats()
        self.deleteButton.setEnabled(bool(chats and self.on_delete))
        self.chatBox.blockSignals(True)
        self.chatBox.clear()
        for item in chats:
            self.chatBox.addItem(T("{chat} · {count} 条").format(**item), item["chat"])
        idx = self.chatBox.findData(current) if current else -1
        if chats:
            self.chatBox.setCurrentIndex(max(0, idx))
        self.chatBox.blockSignals(False)
        if not chats:
            self._data = None
            self._summary_state()
            self.summaryBox.setPlainText("")
            self.text.setPlainText(T("还没有本地聊天存档。\n收到消息或补录历史后，这里会出现记录。"))
            self.countLabel.setText(T("0 条"))
            return
        self._show_chat()

    def _show_chat(self, *_args):
        chat = self.chatBox.currentData()
        if not chat:
            return
        self._data = self.store.load(chat)
        self._summary_state()
        self._render()

    def _render(self, *_args):
        data = self._data or {}
        msgs = list(data.get("messages") or [])
        query = self.searchEdit.text().strip().casefold()
        if query:
            shown = [m for m in msgs
                     if query in str(m.get("text") or "").casefold()
                     or query in str(m.get("name") or "").casefold()
                     or query in _speaker(m).casefold()]
        else:
            shown = msgs
        summary = str((data.get("summary") or {}).get("text") or "").strip()
        group = self.layerBox.currentData()
        if group and data:
            from core.memory_layers import describe
            summary = describe(data, group, T)
        self.summaryBox.setPlainText(summary)
        if shown:
            self.text.setPlainText("\n".join(
                (f"#{m.get('id')} " if group else "") + format_message(m) for m in shown))
        elif query:
            self.text.setPlainText(T("没有匹配的消息。"))
        else:
            self.text.setPlainText(T("这个会话还没有存档消息。"))
        if query:
            self.countLabel.setText(T("匹配 {shown} 条 / 共 {count} 条").format(shown=len(shown), count=len(msgs)))
        else:
            self.countLabel.setText(T("共 {count} 条 · 摘要 {size} 字").format(count=len(msgs), size=len(summary)))

    def showEvent(self, event):
        # 窗口重新露出时刷新一次，存档在后台更新了也能看到
        try:
            self.refresh()
        except Exception:
            pass
        super().showEvent(event)


if __name__ == "__main__":
    import tempfile

    from PySide6.QtWidgets import QApplication
    from core.memory import MemoryStore

    app = QApplication.instance() or QApplication([])
    with tempfile.TemporaryDirectory() as td:
        store = MemoryStore(td)
        store.append("小A", [("her", "周六去爬山吗"), ("me", "行 几点"), ("her", "八点地铁口")])
        store.set_summary("小A", "关系：朋友；约了周末爬山")
        w = ArchiveWindow(store)
        w.show()
        app.processEvents()
        assert w.chatBox.count() == 1
        assert "周六去爬山吗" in w.text.toPlainText()
        w.searchEdit.setText("地铁")
        app.processEvents()
        assert "八点地铁口" in w.text.toPlainText() and "周六去爬山吗" not in w.text.toPlainText()
        w.searchEdit.setText("不存在")
        app.processEvents()
        assert "没有匹配" in w.text.toPlainText()
        w.close()
    print("archivewin ok")
