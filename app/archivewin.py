# -*- coding: utf-8 -*-
"""「查看聊天存档」管理窗口：按会话看 OCR 存档、长期记忆摘要、事实编辑与事件/待办时间线。

搜索和记忆编辑仅在本地进行。重建摘要经确认后调用起草模型。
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
from core import memory_layers

_INK = "#223329"
_MUTED = "#7a8c82"
_LINE = "#dbe4de"
_GREEN = "#2f8f62"
_ERR = "#b42318"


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
        self._entries: dict[int, dict] = {}
        bind(self, "聊天存档 · 高情商回复", "setWindowTitle")
        self.resize(640, 720)
        self.setMinimumSize(460, 480)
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
            f"QPushButton:disabled {{ color: #9aa7a0; }}"
            f"QPushButton#primary {{ background: {_GREEN}; border: 1px solid {_GREEN}; color: #ffffff; }}"
            f"QPushButton#danger {{ color: {_ERR}; }}"
            "QPushButton#danger:hover { background: #fff1ef; border-color: #efaaa3; }"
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

        # 单条记忆编辑与事件/待办时间线管理区（仅在长期事实 / 重要事件分层下展示）
        self.editorPanel = QWidget()
        ed = QVBoxLayout(self.editorPanel)
        ed.setContentsMargins(0, 2, 0, 2)
        ed.setSpacing(6)

        pick_row = QHBoxLayout()
        pick_row.setSpacing(6)
        self.statusFilterBox = QComboBox()
        bind(self.statusFilterBox, "筛选记忆状态", "setAccessibleName")
        self._filter_labels()
        self.statusFilterBox.currentIndexChanged.connect(self._refresh_entries)
        pick_row.addWidget(self.statusFilterBox)
        self.entryBox = QComboBox()
        self.entryBox.setMinimumWidth(0)
        bind(self.entryBox, "选择要编辑的记忆条目", "setAccessibleName")
        self.entryBox.currentIndexChanged.connect(self._load_selected_entry)
        pick_row.addWidget(self.entryBox, 1)
        ed.addLayout(pick_row)

        content_row = QHBoxLayout()
        content_row.setSpacing(6)
        self.kindBox = QComboBox()
        bind(self.kindBox, "选择事件或待办类型", "setAccessibleName")
        self._kind_labels()
        content_row.addWidget(self.kindBox)
        self.entryTextEdit = QLineEdit()
        self.entryTextEdit.setMaxLength(memory_layers.MAX_ITEM_CHARS)
        bind(self.entryTextEdit, "输入或修改单条长期事实、事件或待办…", "setPlaceholderText")
        bind(self.entryTextEdit, "记忆内容", "setAccessibleName")
        content_row.addWidget(self.entryTextEdit, 1)
        ed.addLayout(content_row)

        meta_row = QHBoxLayout()
        meta_row.setSpacing(6)
        self.untilEdit = QLineEdit()
        self.untilEdit.setMaxLength(16)
        bind(self.untilEdit, "有效期/日期 YYYY-MM-DD，留空长期有效", "setPlaceholderText")
        bind(self.untilEdit, "有效期或事件日期", "setAccessibleName")
        meta_row.addWidget(self.untilEdit)
        self.reasonEdit = QLineEdit()
        self.reasonEdit.setMaxLength(memory_layers.MAX_REASON_CHARS)
        bind(self.reasonEdit, "变更或失效原因（可选）", "setPlaceholderText")
        bind(self.reasonEdit, "变更或失效原因", "setAccessibleName")
        meta_row.addWidget(self.reasonEdit, 1)
        ed.addLayout(meta_row)

        self.detailLabel = QLabel("")
        self.detailLabel.setWordWrap(True)
        self.detailLabel.setStyleSheet(f"color: {_MUTED};")
        ed.addWidget(self.detailLabel)

        action_row = QHBoxLayout()
        action_row.setSpacing(6)
        self.saveEntryButton = bind(QPushButton(), "保存修改")
        self.saveEntryButton.setObjectName("primary")
        self.saveEntryButton.setAutoDefault(False)
        self.saveEntryButton.clicked.connect(self._save_entry)
        action_row.addWidget(self.saveEntryButton)

        self.expiryButton = bind(QPushButton(), "设置有效期")
        self.expiryButton.setAutoDefault(False)
        self.expiryButton.clicked.connect(self._set_entry_expiry)
        action_row.addWidget(self.expiryButton)

        self.rescheduleButton = bind(QPushButton(), "改期")
        self.rescheduleButton.setAutoDefault(False)
        self.rescheduleButton.clicked.connect(self._reschedule_entry)
        action_row.addWidget(self.rescheduleButton)

        self.completeButton = bind(QPushButton(), "标记完成")
        self.completeButton.setAutoDefault(False)
        self.completeButton.clicked.connect(self._complete_entry)
        action_row.addWidget(self.completeButton)

        self.cancelButton = bind(QPushButton(), "取消事件")
        self.cancelButton.setAutoDefault(False)
        self.cancelButton.clicked.connect(self._cancel_entry)
        action_row.addWidget(self.cancelButton)

        self.deleteEntryButton = bind(QPushButton(), "删除条目")
        self.deleteEntryButton.setObjectName("danger")
        self.deleteEntryButton.setAutoDefault(False)
        self.deleteEntryButton.clicked.connect(self._delete_entry)
        action_row.addWidget(self.deleteEntryButton)
        ed.addLayout(action_row)

        self.editStatusLabel = QLabel("")
        self.editStatusLabel.setWordWrap(True)
        self.editStatusLabel.setStyleSheet(f"color: {_MUTED};")
        ed.addWidget(self.editStatusLabel)
        self.editorPanel.setVisible(False)
        root.addWidget(self.editorPanel)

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
        group = self.layerBox.currentData()
        self.layerBox.blockSignals(True)
        self.layerBox.clear()
        self.layerBox.addItem(T("滚动摘要"), "")
        for key, label in memory_layers.LABELS.items():
            self.layerBox.addItem(T("{label} · 查看来源").format(label=T(label)), key)
        self.layerBox.setCurrentIndex(max(0, self.layerBox.findData(group)))
        self.layerBox.blockSignals(False)

    def _filter_labels(self):
        mode = self.statusFilterBox.currentData()
        self.statusFilterBox.blockSignals(True)
        self.statusFilterBox.clear()
        self.statusFilterBox.addItem(T("全部状态"), "all")
        self.statusFilterBox.addItem(T("仅有效"), "active")
        self.statusFilterBox.addItem(T("仅已失效"), "inactive")
        self.statusFilterBox.setCurrentIndex(max(0, self.statusFilterBox.findData(mode)))
        self.statusFilterBox.blockSignals(False)

    def _kind_labels(self):
        kind = self.kindBox.currentData()
        self.kindBox.blockSignals(True)
        self.kindBox.clear()
        self.kindBox.addItem(T("待办"), "todo")
        self.kindBox.addItem(T("事件"), "event")
        self.kindBox.setCurrentIndex(max(0, self.kindBox.findData(kind)))
        self.kindBox.blockSignals(False)

    def retranslate(self):
        i18n.retranslate(self)
        self._layer_labels()
        self._filter_labels()
        self._kind_labels()
        self.refresh()

    def _set_edit_status(self, message: str, *, error: bool = False):
        self.editStatusLabel.setStyleSheet(f"color: {_ERR if error else _MUTED};")
        self.editStatusLabel.setText(message)

    def _format_entry_label(self, entry: dict) -> str:
        text = entry["text"]
        if len(text) > 36:
            text = text[:35] + "…"
        prefix = ""
        if entry["group"] == "events":
            kind = T(memory_layers.KIND_LABELS.get(entry["kind"], "事件"))
            when = f"[{entry['sort_time']}] " if entry["sort_time"] else ""
            prefix = f"{when}[{kind}] "
        return f"{prefix}{text} · {T(entry['status_label'])}"

    def _format_detail(self, entry: dict | None) -> str:
        if entry is None:
            return T("选择已有条目查看来源与状态，或直接填写内容新增。")
        parts = [T("状态：{status}").format(status=T(entry["status_label"]))]
        if entry["until"]:
            parts.append(T("有效期：{until}").format(until=entry["until"]))
        if not entry["active"] and entry["reason"]:
            parts.append(T("失效原因：{reason}").format(reason=T(entry["reason"])))
        src_kind = T("原文" if entry["source"] == "quote"
                     else ("手动" if entry["source"] == "manual" else "批次"))
        snippets = []
        for src in entry["sources"][:2]:
            msg = src["message"]
            if msg is None:
                snippets.append(f"#{src['id']}{T('（已清理）')}")
            else:
                snippets.append(f"#{src['id']} {format_message(msg)}")
        if len(entry["sources"]) > 2:
            snippets.append(T(" 等 {count} 条").format(count=len(entry["sources"])))
        src_detail = " / ".join(snippets) if snippets else T("无编号")
        line1 = " · ".join(parts)
        line2 = T("来源：{source} · {detail}").format(source=src_kind, detail=src_detail)
        return line1 + "\n" + line2

    def _refresh_entries(self, *_args, select_index=None):
        chat = self.chatBox.currentData()
        group = self.layerBox.currentData()
        editable = bool(chat and self._data and group in memory_layers.EDITABLE_GROUPS)
        self.editorPanel.setVisible(editable)
        if not editable:
            self._entries = {}
            return
        is_events = group == "events"
        self.kindBox.setVisible(is_events)
        self.rescheduleButton.setVisible(is_events)
        self.completeButton.setVisible(is_events)
        self.cancelButton.setVisible(is_events)

        wanted = select_index if select_index is not None else self.entryBox.currentData()
        mode = self.statusFilterBox.currentData() or "all"
        try:
            items = memory_layers.list_entries(self._data, group, include_inactive=True)
        except (ValueError, KeyError, TypeError, AttributeError):
            items = []
        if mode == "active":
            items = [item for item in items if item["active"]]
        elif mode == "inactive":
            items = [item for item in items if not item["active"]]

        self._entries = {item["index"]: item for item in items}
        self.entryBox.blockSignals(True)
        self.entryBox.clear()
        self.entryBox.addItem(T("新增事件或待办") if is_events else T("新增长期事实"), None)
        for item in items:
            self.entryBox.addItem(self._format_entry_label(item), item["index"])
        idx = self.entryBox.findData(wanted) if wanted is not None else 0
        self.entryBox.setCurrentIndex(max(0, idx))
        self.entryBox.blockSignals(False)
        self._load_selected_entry()

    def _load_selected_entry(self, *_args):
        idx = self.entryBox.currentData()
        entry = self._entries.get(idx) if idx is not None else None
        group = self.layerBox.currentData()
        if entry is None:
            self.entryTextEdit.setText("")
            self.untilEdit.setText("")
            self.reasonEdit.setText("")
            self.saveEntryButton.setText(T("新增条目"))
            self.saveEntryButton.setEnabled(True)
            self.expiryButton.setEnabled(False)
            self.rescheduleButton.setEnabled(False)
            self.completeButton.setEnabled(False)
            self.cancelButton.setEnabled(False)
            self.deleteEntryButton.setEnabled(False)
            self.detailLabel.setText(self._format_detail(None))
            return

        self.entryTextEdit.setText(entry["text"])
        self.untilEdit.setText(entry["until"] or "")
        self.reasonEdit.setText("")
        if group == "events":
            kind_idx = self.kindBox.findData(entry["kind"])
            if kind_idx >= 0:
                self.kindBox.setCurrentIndex(kind_idx)
        deleted = entry["status"] == memory_layers.DELETED
        can_reschedule = entry["status"] in (memory_layers.ACTIVE, memory_layers.EXPIRED)
        can_set_expiry = entry["status"] in (memory_layers.ACTIVE, memory_layers.EXPIRED)
        self.saveEntryButton.setText(T("保存修改"))
        self.saveEntryButton.setEnabled(not deleted)
        self.expiryButton.setEnabled(can_set_expiry)
        self.rescheduleButton.setEnabled(group == "events" and can_reschedule)
        self.completeButton.setEnabled(group == "events" and entry["active"])
        self.cancelButton.setEnabled(group == "events" and entry["active"])
        self.deleteEntryButton.setEnabled(not deleted)
        self.detailLabel.setText(self._format_detail(entry))

    def _run_mutation(self, action, success_message: str):
        chat = self.chatBox.currentData()
        group = self.layerBox.currentData()
        if not chat or group not in memory_layers.EDITABLE_GROUPS:
            return
        try:
            # Editing by row position is safe only while the displayed snapshot is current.
            with self.store.write_lock:
                current = self.store.load(chat)
                if current.get("summary") != self._data.get("summary"):
                    raise ValueError("存档已变化，请刷新后重试。")
                action(chat, group)
        except OSError:
            self._data = self.store.load(chat)
            self._render()
            self._set_edit_status(T("保存失败，已保留原存档，请检查目录是否可写。"), error=True)
            return
        except ValueError as exc:
            self._data = self.store.load(chat)
            self._render()
            self._set_edit_status(T(str(exc)), error=True)
            return
        self._data = self.store.load(chat)
        self.reasonEdit.setText("")
        self._render()
        self._set_edit_status(T(success_message), error=False)

    def _save_entry(self):
        idx = self.entryBox.currentData()
        text = self.entryTextEdit.text()
        until = self.untilEdit.text()
        reason = self.reasonEdit.text().strip() or None
        group = self.layerBox.currentData()
        kind = self.kindBox.currentData() if group == "events" else None
        if idx is None:
            self._run_mutation(
                lambda chat, grp: self.store.add_memory_item(chat, grp, text, until=until, kind=kind),
                "已新增并同步长期记忆，重启后仍生效。",
            )
        else:
            kwargs = {"text": text, "until": until, "reason": reason}
            if group == "events":
                kwargs["kind"] = kind
            self._run_mutation(
                lambda chat, grp: self.store.edit_memory_item(chat, grp, idx, **kwargs),
                "已保存并同步长期记忆，重启后仍生效。",
            )

    def _set_entry_expiry(self):
        idx = self.entryBox.currentData()
        if idx is None:
            return
        until = self.untilEdit.text()
        reason = self.reasonEdit.text().strip() or None
        self._run_mutation(
            lambda chat, grp: self.store.set_memory_expiry(chat, grp, idx, until, reason=reason),
            "已更新有效期。",
        )

    def _reschedule_entry(self):
        idx = self.entryBox.currentData()
        if idx is None:
            return
        entry = self._entries.get(idx)
        new_until = self.untilEdit.text()
        edited_text = self.entryTextEdit.text().strip()
        new_text = edited_text if entry and edited_text and edited_text != entry["text"] else None
        reason = self.reasonEdit.text().strip() or None
        kind = self.kindBox.currentData()
        self._run_mutation(
            lambda chat, _grp: self.store.reschedule_memory_item(
                chat, idx, new_until, new_text=new_text, reason=reason, kind=kind,
            ),
            "已改期并更新事件时间线。",
        )

    def _complete_entry(self):
        idx = self.entryBox.currentData()
        if idx is None:
            return
        reason = self.reasonEdit.text().strip() or None
        self._run_mutation(
            lambda chat, _grp: self.store.complete_memory_item(chat, idx, reason=reason),
            "已标记完成，不再参与起草。",
        )

    def _cancel_entry(self):
        idx = self.entryBox.currentData()
        if idx is None:
            return
        reason = self.reasonEdit.text().strip() or None
        self._run_mutation(
            lambda chat, grp: self.store.cancel_memory_item(chat, grp, idx, reason=reason),
            "已取消该条目，不再参与起草。",
        )

    def _delete_entry(self):
        idx = self.entryBox.currentData()
        if idx is None:
            return
        reason = self.reasonEdit.text().strip() or None
        self._run_mutation(
            lambda chat, grp: self.store.delete_memory_item(chat, grp, idx, reason=reason),
            "已删除该条记忆，不再参与起草。",
        )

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
            self._entries = {}
            self.editorPanel.setVisible(False)
            self._set_edit_status("")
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
        self._set_edit_status("")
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
            summary = memory_layers.describe(data, group, T)
        self.summaryBox.setPlainText(summary)
        self._refresh_entries()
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
