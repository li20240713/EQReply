"""单独管理本机联系人画像与带来源的候选建议。保存、确认与使用分开，默认不选中任何已存画像。"""
import queue
import threading

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPushButton, QVBoxLayout,
)

from app.i18n import T
from core.contact_profiles import FIELDS
from core.profile_candidates import CandidateStore, extract_candidates_local


class ContactDialog(QDialog):
    def __init__(self, profiles, active, parent=None, *, candidates=None, messages=None,
                 extract_fn=None, epoch_fn=None):
        super().__init__(parent)
        self.profiles = profiles
        self.candidates = candidates or CandidateStore(profiles.path.parent)
        self.active = active
        self.messages = list(messages or [])
        self.extract_fn = extract_fn
        self.epoch_fn = epoch_fn
        self.open_epoch = self._current_epoch()
        self.poll = QTimer(self)
        self.poll.setInterval(50)
        self.poll.timeout.connect(self.drain_async_extractions)
        self.finished.connect(self._stop_extract)
        self.running_ticket = None
        self.chosen = None
        self.changed = set()
        self.pending_candidates = {}
        self._form_dirty = False
        self._async_results = queue.Queue()
        self.setWindowTitle(T("联系人画像"))
        self.resize(540, 620)
        self.setStyleSheet(
            "QDialog {background:#f3f6f4;} QLabel {color:#23382c;}"
            "QLineEdit, QComboBox, QPushButton {background:white; padding:7px;"
            "border:1px solid #d3ded7; border-radius:6px;}"
            "QLineEdit:focus, QComboBox:focus, QPushButton:focus {border:1.5px solid #07c160; outline:none;}"
            "QPushButton#use:enabled {background:#087a45;color:white;border-color:#087a45;}"
            "QPushButton#confirm:enabled {background:#0b6e4f;color:white;border-color:#0b6e4f;}"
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
                        T("仅管理本地画像。新建或使用时请打开私聊。"))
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
        self.inputs["interests"].setPlaceholderText(T("例如，爬山、手冲咖啡、看电影"))
        self.inputs["boundaries"].setPlaceholderText(T("例如，不主动谈论私人生活"))
        root.addLayout(form)

        # ---- 带来源的候选建议审阅区 ----
        cand_head = QHBoxLayout()
        cand_title = QLabel(T("候选建议（未确认不写入画像，不发给起草模型）"))
        cand_title.setWordWrap(True)
        cand_title.setStyleSheet("font-weight:600; color:#1f3d2d;")
        self.extract_btn = QPushButton(T("提取候选建议"))
        self.extract_btn.setAutoDefault(False)
        self.extract_btn.clicked.connect(self._extract_candidates)
        cand_head.addWidget(cand_title, 1)
        cand_head.addWidget(self.extract_btn)
        self.clear_btn = QPushButton(T("清空候选"))
        self.clear_btn.setAutoDefault(False)
        self.clear_btn.clicked.connect(self._clear_candidates)
        cand_head.addWidget(self.clear_btn)
        root.addLayout(cand_head)

        self.candidate_picker = QComboBox()
        self.candidate_picker.setAccessibleName(T("选择待确认候选建议"))
        self.candidate_picker.setMinimumContentsLength(15)
        self.candidate_picker.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.candidate_picker.currentIndexChanged.connect(self._load_candidate)
        root.addWidget(self.candidate_picker)

        self.candidate_detail = QLabel()
        self.candidate_detail.setTextFormat(Qt.TextFormat.PlainText)
        self.candidate_detail.setWordWrap(True)
        self.candidate_detail.setStyleSheet(
            "background:#ffffff; border:1px solid #d3ded7; border-radius:6px; padding:8px; color:#2b4236;"
        )
        root.addWidget(self.candidate_detail)

        self.candidate_edit = QLineEdit()
        self.candidate_edit.setAccessibleName(T("编辑后确认的建议值"))
        self.candidate_edit.setPlaceholderText(T("可先修改建议值，再点击「修改后确认」"))
        self.candidate_edit.textChanged.connect(self._on_candidate_edit_changed)
        root.addWidget(self.candidate_edit)

        cand_actions = QHBoxLayout()
        self.confirm_btn = QPushButton(T("确认采纳"))
        self.confirm_btn.setObjectName("confirm")
        self.edit_confirm_btn = QPushButton(T("修改后确认"))
        self.reject_btn = QPushButton(T("拒绝"))
        self.reject_btn.setObjectName("delete")
        for button, callback in (
            (self.confirm_btn, self._confirm_candidate),
            (self.edit_confirm_btn, self._edit_confirm_candidate),
            (self.reject_btn, self._reject_candidate),
        ):
            button.setAutoDefault(False)
            button.clicked.connect(callback)
            cand_actions.addWidget(button)
        root.addLayout(cand_actions)

        hint = QLabel(T("保存到本机 data/contact_profiles.json，独立于聊天存档。"
                        "未确认候选仅保存在本机 data/contact_profile_candidates.json，不会覆盖画像，也不会发给起草模型。"
                        "点击「本次使用并刷新」只会把已确认的画像字段交给当前起草模型一次。不会自动发送消息。"))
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

    def _current_epoch(self):
        return int(self.epoch_fn()) if callable(self.epoch_fn) else 0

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
        uid = self.picker.currentData()
        row = self.rows.get(uid, {})
        for key, edit in self.inputs.items():
            edit.blockSignals(True)
            edit.setText(row.get(key, ""))
            edit.setEnabled(bool(row or self.active))
            edit.blockSignals(False)
        self._form_dirty = False
        self.remove.setEnabled(bool(row))
        self.save.setEnabled(bool(row or self.active))
        is_current = bool(row and self.profiles.contact(row) == self.active)
        self.apply.setEnabled(is_current)
        self.clear_btn.setEnabled(bool(row))
        self.extract_btn.setEnabled(is_current and not self.running_ticket and bool(self.messages or self.extract_fn))
        self.status.setText("" if is_current or not row else T("此画像属于其他对象，仅可管理。"))
        self._reload_candidates()

    def _reload_candidates(self, selected_cid=None):
        uid = self.picker.currentData()
        row = self.rows.get(uid)
        self.pending_candidates = {}
        self.candidate_picker.blockSignals(True)
        self.candidate_picker.clear()
        if not uid or not row:
            self.candidate_picker.addItem(T("暂无待确认候选建议"), None)
            self.candidate_picker.setEnabled(False)
            self.candidate_picker.blockSignals(False)
            self._load_candidate()
            return
        owner = self.profiles.contact(row)
        try:
            items = self.candidates.pending_for(uid, owner)
        except (OSError, ValueError):
            items = []
            self.status.setText(T("无法读取候选文件，已保持原画像不变。"))
        if not items:
            self.candidate_picker.addItem(T("暂无待确认候选建议"), None)
            self.candidate_picker.setEnabled(False)
        else:
            for item in items:
                self.pending_candidates[item["cid"]] = item
                field_label = T(FIELDS[item["field"]][0])
                summary = f"[{field_label}] {item['value']} · {item['source_time']}"
                self.candidate_picker.addItem(summary, item["cid"])
            self.candidate_picker.setEnabled(True)
            idx = self.candidate_picker.findData(selected_cid) if selected_cid else 0
            self.candidate_picker.setCurrentIndex(idx if idx >= 0 else 0)
        self.candidate_picker.blockSignals(False)
        self._load_candidate()

    def _load_candidate(self):
        uid = self.picker.currentData()
        row = self.rows.get(uid)
        cid = self.candidate_picker.currentData()
        cand = self.pending_candidates.get(cid)
        if not uid or not row:
            self.candidate_detail.setText(T("请先选择一个已保存画像查看候选建议。"))
            self.candidate_edit.blockSignals(True)
            self.candidate_edit.setText("")
            self.candidate_edit.setEnabled(False)
            self.candidate_edit.blockSignals(False)
            self.confirm_btn.setEnabled(False)
            self.edit_confirm_btn.setEnabled(False)
            self.reject_btn.setEnabled(False)
            return
        if not cand:
            self.candidate_detail.setText(
                T("当前画像暂无待确认候选建议。可点击「提取候选建议」从本机聊天记录离线识别。")
            )
            self.candidate_edit.blockSignals(True)
            self.candidate_edit.setText("")
            self.candidate_edit.setEnabled(False)
            self.candidate_edit.blockSignals(False)
            self.confirm_btn.setEnabled(False)
            self.edit_confirm_btn.setEnabled(False)
            self.reject_btn.setEnabled(False)
            return
        field_key = cand["field"]
        field_label, limit = FIELDS[field_key]
        existing_val = row.get(field_key, "").strip()
        current_note = (
            T("（当前已确认：{value}）").format(value=existing_val)
            if existing_val else T("（当前为空）")
        )
        detail = T(
            "所属对象：{owner}\n建议字段：{field} → {value}{current}\n"
            "来源依据：{source}\n来源时间：{source_time}（提取于 {extracted_at}）"
        ).format(
            owner=self.candidates.format_owner(cand),
            field=T(field_label),
            value=cand["value"],
            current=current_note,
            source=self.candidates.format_source(cand),
            source_time=cand["source_time"],
            extracted_at=cand["extracted_at"],
        )
        self.candidate_detail.setText(detail)
        self.candidate_edit.blockSignals(True)
        self.candidate_edit.setMaxLength(limit)
        self.candidate_edit.setText(cand["value"])
        self.candidate_edit.setEnabled(True)
        self.candidate_edit.blockSignals(False)
        self._sync_candidate_buttons()

    def _sync_candidate_buttons(self):
        cid = self.candidate_picker.currentData()
        cand = self.pending_candidates.get(cid)
        if not cand:
            self.confirm_btn.setEnabled(False)
            self.edit_confirm_btn.setEnabled(False)
            self.reject_btn.setEnabled(False)
            return
        edited = " ".join(self.candidate_edit.text().split())
        modified = bool(edited and edited != cand["value"])
        self.confirm_btn.setEnabled(not modified)
        self.edit_confirm_btn.setEnabled(modified)
        self.reject_btn.setEnabled(True)

    def _on_candidate_edit_changed(self):
        self._sync_candidate_buttons()

    def _dirty(self):
        self._form_dirty = True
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
        if QMessageBox.question(self, T("删除画像"), T("只删除选中的本地画像及关联候选，保留聊天存档。确定删除？"),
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

    def _stop_extract(self, *args):
        self.poll.stop()
        if self.running_ticket:
            self.candidates.cancel_profile_jobs(self.running_ticket.profile_id)
            self.running_ticket = None

    def _clear_candidates(self):
        uid = self.picker.currentData()
        if not uid or QMessageBox.question(self, T("清空候选"),
                T("删除此画像全部候选、处理记录和来源片段？已保存的画像不会改变。"),
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
            return
        try:
            self.candidates.purge_profile(uid)
            self._reload_candidates()
            self.status.setText(T("已清空此画像的候选记录。"))
        except (OSError, ValueError):
            self.status.setText(T("删除失败，请检查画像文件。"))

    def _extract_candidates(self):
        uid = self.picker.currentData()
        row = self.rows.get(uid)
        if not row or self.running_ticket:
            return
        if sum(self.profiles.contact(r) == self.active for r in self.rows.values()) > 1:
            if QMessageBox.question(self, T("提取候选建议"),
                    T("存在同名画像。确认本次私聊属于「{label}」？").format(label=row["label"]),
                    QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel) != QMessageBox.Yes:
                return
        if self.open_epoch != self._current_epoch() or uid != self.picker.currentData():
            self.status.setText(T("会话或画像已变化，本次迟到候选结果已丢弃。"))
            return
        try:
            self.running_ticket, _ = self.start_async_extract()
            self.extract_btn.setEnabled(False)
            self.status.setText(T("正在本机提取本次私聊的候选建议…"))
            self.poll.start()
        except (OSError, ValueError):
            self.status.setText(T("未能提取候选，请先选中当前会话的已保存画像。"))

    def start_async_extract(self, extractor=None):
        """启动后台异步提取，返回 (ticket, thread)；结果须经 drain_async_extractions() 安全校验落盘。"""
        uid = self.picker.currentData()
        row = self.rows.get(uid)
        if not uid or not row or self.profiles.contact(row) != self.active:
            raise ValueError("请先选中当前会话的已保存画像。")
        ticket = self.candidates.begin_job(self.profiles, uid, self.active, epoch=self._current_epoch())
        snapshot = list(self.messages)
        fn = extractor or self.extract_fn or extract_candidates_local

        def run():
            try:
                items = fn(snapshot)
            except Exception:
                items = None
            self._async_results.put((ticket, items))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return ticket, thread

    def drain_async_extractions(self):
        """收拢异步提取结果；已删除画像、跨对象或过期会话的迟到结果一律丢弃。"""
        results = []
        while True:
            try:
                ticket, items = self._async_results.get_nowait()
            except queue.Empty:
                break
            if ticket == self.running_ticket:
                self.running_ticket = None
                self.poll.stop()
                row = self.rows.get(self.picker.currentData())
                self.extract_btn.setEnabled(bool(row and self.profiles.contact(row) == self.active
                                                 and self.open_epoch == self._current_epoch()))
            try:
                if items is None:
                    raise ValueError()
                result = self.candidates.commit_job(
                    self.profiles, ticket, items, current_epoch=self._current_epoch()
                )
            except (OSError, ValueError):
                self.status.setText(T("未能提取候选，请先选中当前会话的已保存画像。"))
                continue
            results.append(result)
            if self.picker.currentData() == ticket.profile_id:
                self._apply_commit_result(ticket.profile_id, result)
        return results

    def _apply_commit_result(self, uid, result):
        if not result.accepted:
            self._reload_candidates()
            self.status.setText(T("会话或画像已变化，本次迟到候选结果已丢弃。"))
            return
        self._reload_candidates(result.added[0]["cid"] if result.added else None)
        if result.added:
            self.status.setText(
                T("已提取 {count} 条待确认候选，尚未写入画像或发送给模型。").format(count=len(result.added))
            )
        else:
            self.status.setText(T("当前对话中未识别到新的画像候选建议。"))

    def _confirm_candidate(self):
        self._commit_candidate_choice(edited=False)

    def _edit_confirm_candidate(self):
        self._commit_candidate_choice(edited=True)

    def _commit_candidate_choice(self, *, edited: bool):
        if self._form_dirty:
            self.status.setText(T("请先保存或放弃当前表单修改，再处理候选建议。"))
            return
        uid = self.picker.currentData()
        cid = self.candidate_picker.currentData()
        row = self.rows.get(uid)
        if not uid or not cid or not row:
            return
        owner = self.profiles.contact(row)
        edited_value = self.candidate_edit.text() if edited else None
        try:
            self.candidates.confirm_candidate(
                self.profiles, cid, expected_profile_id=uid, expected_contact=owner,
                edited_value=edited_value,
            )
            self.changed.add(uid)
            self._reload(uid)
            self.status.setText(
                T("已修改并确认候选写入本机画像，尚未发送给模型。")
                if edited else T("已确认候选并写入本机画像，尚未发送给模型。")
            )
        except (OSError, ValueError):
            self.status.setText(T("未能确认候选，请检查画像是否已变化或内容是否有效。"))

    def _reject_candidate(self):
        uid = self.picker.currentData()
        cid = self.candidate_picker.currentData()
        row = self.rows.get(uid)
        if not uid or not cid or not row:
            return
        owner = self.profiles.contact(row)
        try:
            self.candidates.reject_candidate(
                self.profiles, cid, expected_profile_id=uid, expected_contact=owner
            )
            self._reload_candidates()
            self.status.setText(T("已拒绝该候选，未修改正式画像。"))
        except (OSError, ValueError):
            self.status.setText(T("未能拒绝候选，请检查候选文件或画像状态。"))
