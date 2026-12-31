"""手动确认最终样例。复制和填入只是编辑起点，不代表用户已发送。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout,
)

from app.i18n import T
from core.reply_preferences import MIN_SAMPLES, SCENES, describe


class PreferenceDialog(QDialog):
    def __init__(self, book, owner, kind, candidates, action, valid, parent=None, *, automatic=None, enabled=False):
        super().__init__(parent)
        self.book, self.owner, self.kind, self.valid = book, owner, kind, valid
        self.automatic, self.enabled = automatic, enabled
        self.manual = book
        self.auto_view = False
        self.candidates = list(candidates)
        self.setWindowTitle(T("回复偏好"))
        self.resize(510, 520)
        self.setStyleSheet(
            "QDialog {background:#f3f6f4;} QLabel {color:#23382c;}"
            "QLineEdit, QPlainTextEdit, QComboBox, QPushButton {background:white; padding:6px;"
            "border:1px solid #d3ded7; border-radius:6px;}"
            "QLineEdit:focus, QPlainTextEdit:focus, QComboBox:focus, QPushButton:focus {border:1.5px solid #07c160; outline:none;}"
            "QPushButton#confirm:enabled {background:#087a45;color:white;border-color:#087a45;}"
            "QPushButton:disabled {color:#8a9891;}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(9)
        title = QLabel()
        title.setTextFormat(Qt.TextFormat.PlainText)
        title.setWordWrap(True)
        title.setText(" · ".join(v for v in (*owner[1:], T(SCENES.get(kind, "当前场景不学习"))) if v)
                      if owner else T("请打开当前私聊。"))
        root.addWidget(title)
        if automatic is not None:
            self.mode = QComboBox()
            self.mode.addItems([T("手动确认"), T("自动学习统计")])
            self.mode.setCurrentIndex(int(enabled and not book.active))
            root.addWidget(self.mode)
        hint = QLabel(T("默认暂停。只学习主动确认的最终版本，复制和填入均不计入。"
                      "同一对象、同一场景满 {count} 条后，起草模型会收到数字统计和固定语气词。"
                      "本功能不另存样例原文。切换会话后需重新开启。").format(count=MIN_SAMPLES))
        hint.setWordWrap(True)
        root.addWidget(hint)
        self.hint = hint
        row = QHBoxLayout()
        self.alias = QLineEdit()
        self.alias.setPlaceholderText(T("同名时填区分名，再次开启请填相同名称"))
        self.alias.setMaxLength(48)
        if self._active():
            self.alias.setText(book.alias)
        row.addWidget(self.alias, 1)
        self.toggle = QPushButton()
        self.toggle.clicked.connect(self._toggle)
        self.toggle.setAutoDefault(False)
        row.addWidget(self.toggle)
        root.addLayout(row)
        self.stats = QPlainTextEdit()
        self.stats.setReadOnly(True)
        self.stats.setAccessibleName(T("本地风格统计"))
        root.addWidget(self.stats)
        self.source = QComboBox()
        self.source.addItem(T("自己填写最终采用的回复"))
        for i in range(len(candidates)):
            note = T("（已{action}，未确认）").format(action=T(action[0])) if action and action[1] == i else ""
            self.source.addItem(T("从第 {index} 条候选开始修改{note}").format(index=i + 1, note=note))
        self.source.currentIndexChanged.connect(self._choose)
        root.addWidget(self.source)
        self.sample = QPlainTextEdit()
        self.sample.setPlaceholderText(T("请填入你确认采用的最终文字，可先修改候选。不操作微信。"))
        self.sample.setAccessibleName(T("确认采用的最终文字"))
        root.addWidget(self.sample)
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        actions = QHBoxLayout()
        self.reset = QPushButton(T("重置当前"))
        self.clear = QPushButton(T("重置全部"))
        self.confirm = QPushButton(T("确认采用并学习"))
        self.confirm.setObjectName("confirm")
        for button, callback in ((self.reset, lambda: self._reset(False)), (self.clear, lambda: self._reset(True)),
                                 (self.confirm, self._confirm), (QPushButton(T("关闭")), self.reject)):
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            actions.addWidget(button)
        root.addLayout(actions)
        self.alias.textChanged.connect(self._refresh)
        if automatic is not None:
            self.mode.currentIndexChanged.connect(self._mode)
            self._mode(self.mode.currentIndex())
        else:
            self._refresh()

    def _mode(self, index):
        self.auto_view = bool(index)
        self.book = self.automatic if self.auto_view else self.manual
        for w in (self.alias, self.toggle, self.source, self.sample, self.confirm, self.hint):
            w.setVisible(not self.auto_view)
        self._refresh()

    def _active(self):
        return bool(self.owner and self.book.active == self.owner)

    def _refresh(self):
        if self.auto_view:
            self.reset.setEnabled(bool(self.owner))
            self.reset.setText(T("清除当前自动统计"))
            self.clear.setText(T("清除全部自动统计"))
            self.status.setText(T("自动学习已关闭，统计保留。") if not self.enabled else
                                T("手动学习期间暂停自动学习。") if self.manual.active else
                                T("自动学习已开启。同一对象同一场景满 3 条后生效。可在设置中关闭。"))
            try:
                rows = self.book.stats(self.owner) if self.owner else {}
                lines = []
                for k, v in rows.items():
                    lines.append(f"{T(SCENES[k])} · {describe(v, T)}")
                    if any(v.get(key) for key in ("same","edited","different")):
                        lines.append(T("与候选对比（估计） · 相同 {same} · 相似 {edited} · 不同 {different}").format(
                            **{key:v.get(key,0) for key in ("same","edited","different")}))
                self.stats.setPlainText("\n".join(lines) or T("暂无自动学习记录"))
            except (OSError,ValueError):
                self.stats.setPlainText(T("统计文件不可读，未覆盖原有数据。"))
            return
        self.reset.setText(T("重置当前"))
        self.clear.setText(T("重置全部"))
        active = self._active()
        self.toggle.setText(T("暂停学习") if active else T("开启学习"))
        self.toggle.setEnabled(bool(self.owner))
        self.alias.setEnabled(bool(self.owner) and not active)
        self.reset.setEnabled(bool(self.owner))
        for control in (self.source, self.sample, self.confirm):
            control.setEnabled(bool(active and self.kind))
        self.status.setText(T("已开启，仅当前对象有效。") if active else
                            T("自动学习已开启。同一对象同一场景满 3 条后生效。可在设置中关闭。") if self.enabled else
                            T("已暂停，不读取偏好参与起草。"))
        try:
            rows = self.book.stats(self.owner, self.alias.text()) if self.owner else {}
            self.stats.setPlainText("\n".join(f"{T(SCENES[k])} · {describe(v, T)}" for k, v in rows.items())
                                    or T("尚无已确认样例"))
        except (OSError, ValueError):
            self.stats.setPlainText(T("统计文件不可读，未覆盖原有数据。"))

    def _choose(self, index):
        self.sample.setPlainText(self.candidates[index - 1] if index > 0 else "")

    def _toggle(self):
        if self._active():
            self.book.pause()
        elif self.valid():
            self.book.resume(self.owner, self.alias.text())
        else:
            self.status.setText(T("会话或消息已变化，请重新打开。"))
            return
        self._refresh()

    def _confirm(self):
        if not self.valid():
            self.status.setText(T("对象或消息已变化，本次未学习。"))
            return
        try:
            self.book.confirm(self.owner, self.kind, self.sample.toPlainText())
        except (OSError, ValueError):
            self.status.setText(T("未能学习，请核对样例（1 至 500 字）和本地统计文件。"))
            return
        self.sample.clear()
        self.source.setCurrentIndex(0)
        self._refresh()
        self.status.setText(T("已更新统计，下一次起草时生效。本次操作没有发送消息。"))

    def _reset(self, all_groups):
        prompt = T("删除所有对象的偏好统计？") if all_groups else T("删除当前对象和区分名的偏好统计？")
        if self.auto_view:
            prompt = T("删除全部自动学习统计？") if all_groups else T("删除当前对象的自动学习统计？")
        if QMessageBox.question(self, T("重置回复偏好"), prompt, QMessageBox.Yes | QMessageBox.Cancel,
                                QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            if all_groups:
                self.book.reset_all()
            else:
                self.book.reset(self.owner, "" if self.auto_view else self.alias.text())
            if self.auto_view:
                from core import runtime
                runtime.pool.invalidate()
            self.sample.clear()
            self.source.setCurrentIndex(0)
            self._refresh()
        except (OSError, ValueError):
            self.status.setText(T("无法重置，请检查本地统计文件。"))
