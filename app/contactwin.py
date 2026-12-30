"""单独管理本机联系人画像。保存与使用分开，默认不选中任何已存画像。"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QVBoxLayout,
)

from app.i18n import T
from core.contact_profiles import FIELDS


class ContactDialog(QDialog):
    def __init__(self, profiles, active, parent=None):
        super().__init__(parent)
        self.profiles = profiles
        self.active = active
        self.chosen = None
        self.changed = set()
        self.setWindowTitle(T("联系人画像"))
        self.resize(480, 410)
        self.setStyleSheet(
            "QDialog {background:#f3f6f4;} QLabel {color:#23382c;}"
            "QLineEdit, QComboBox, QPushButton {background:white; padding:7px;"
            "border:1px solid #d3ded7; border-radius:6px;}"
            "QPushButton#use:enabled {background:#087a45;color:white;}"
            "QPushButton#delete:enabled {color:#b42318;}"
            "QPushButton:disabled {color:#8a9891;}"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        heading = QLabel()
        heading.setTextFormat(Qt.TextFormat.PlainText)
        heading.setWordWrap(True)
        heading.setText(T("当前对象　") + active.description if active else
                        T("仅管理本地画像。新建或使用时请打开私聊，或在群聊中明确选择回复对象。"))
        root.addWidget(heading)
        self.picker = QComboBox()
        self.picker.setAccessibleName(T("选择已有画像或新建"))
        self.picker.setMinimumContentsLength(15)
        self.picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.picker.currentIndexChanged.connect(self._load)
        root.addWidget(self.picker)
        form = QFormLayout()
        self.inputs = {}
        for key, (label, limit) in {"label": ("本地备注", 48), **FIELDS}.items():
            edit = QLineEdit()
            edit.setMaxLength(limit)
            edit.setAccessibleName(T(label))
            edit.textChanged.connect(self._dirty)
            self.inputs[key] = edit
            form.addRow(T(label), edit)
        self.inputs["label"].setPlaceholderText(T("用来区分同名联系人，仅本机可见"))
        self.inputs["boundaries"].setPlaceholderText(T("例如，不主动谈论私人生活"))
        root.addLayout(form)
        hint = QLabel(T("保存到本机 data/contact_profiles.json，独立于聊天存档。"
                      "请核对对象，点击「本次使用并刷新」会把所选四项资料交给当前起草模型一次。"
                      "不会自动发送消息。自动起草、切换会话或成员都不会沿用画像。"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color:#526a5e;")
        root.addWidget(hint)
        self.status = QLabel()
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        actions = QHBoxLayout()
        self.remove = QPushButton(T("删除画像"))
        self.remove.setObjectName("delete")
        self.save = QPushButton(T("保存到本机"))
        self.apply = QPushButton(T("本次使用并刷新"))
        self.apply.setObjectName("use")
        close = QPushButton(T("关闭"))
        for button, callback in ((self.remove, self._delete), (self.save, self._save),
                                 (self.apply, self._apply), (close, self.reject)):
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            actions.addWidget(button)
        root.addLayout(actions)
        self._reload()

    def _reload(self, uid=None):
        self.rows = self.profiles.entries()
        self.picker.blockSignals(True)
        self.picker.clear()
        self.picker.addItem(T("新建画像") if self.active else T("请选择要管理的画像"), None)
        for key, row in sorted(self.rows.items(), key=lambda x: self.profiles.contact(x[1]) != self.active):
            owner = self.profiles.contact(row)
            prefix = T("当前 · ") if owner == self.active else ""
            self.picker.addItem(f"{prefix}{owner.app} / {owner.description} · {row['label']}", key)
        self.picker.setCurrentIndex(self.picker.findData(uid) if uid else 0)
        self.picker.blockSignals(False)
        self._load()

    def _load(self):
        row = self.rows.get(self.picker.currentData(), {})
        for key, edit in self.inputs.items():
            edit.setText(row.get(key, ""))
            edit.setEnabled(bool(row or self.active))
        self.remove.setEnabled(bool(row))
        self.save.setEnabled(bool(row or self.active))
        self.apply.setEnabled(bool(row and self.profiles.contact(row) == self.active))
        self.status.setText("" if self.apply.isEnabled() or not row else T("此画像属于其他对象，仅可管理。"))

    def _dirty(self):
        self.apply.setEnabled(False)
        self.status.setText(T("有未保存的修改，保存后才能用于本次起草。"))

    def _save(self):
        uid = self.picker.currentData()
        owner = self.profiles.contact(self.rows[uid]) if uid else self.active
        values = {k: edit.text() for k, edit in self.inputs.items()}
        try:
            uid = self.profiles.save(owner, values["label"], values, uid)
            self.changed.add(uid)
            self._reload(uid)
            self.status.setText(T("已保存到本机，尚未发送给模型。"))
        except (OSError, ValueError):
            self.status.setText(T("未能保存。请检查本地备注是否重复、画像是否为空及文件是否可写。"))

    def _delete(self):
        uid = self.picker.currentData()
        if not uid:
            return
        if QMessageBox.question(self, T("删除画像"), T("只删除选中的本地画像，保留聊天存档。确定删除？"),
                                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            self.profiles.delete(uid)
            self.changed.add(uid)
            self._reload()
            self.status.setText(T("已删除本地画像。"))
        except (OSError, ValueError):
            self.status.setText(T("删除失败，请检查画像文件。"))

    def _apply(self):
        if self.apply.isEnabled():
            self.chosen = self.picker.currentData()
            self.accept()
