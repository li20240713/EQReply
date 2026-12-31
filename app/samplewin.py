# -*- coding: utf-8 -*-
"""个人回复样本库独立管理窗口（V1.6 / #11）。

提供：
1. 独立显式授权开关（默认关闭）与暂停/恢复采集控制；
2. 清晰的采集范围、本机存储位置与外发边界说明；
3. 按应用、对象和场景筛选预览样本；
4. 样本编辑、单条删除与全部删除（同步清除关联索引及缓存）。
"""
from __future__ import annotations

from typing import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from app.i18n import T, language
from core.reply_samples import (
    CONSENT_DISCLOSURE,
    MAX_TEXT_LEN,
    ReplySampleStore,
    SAFE_SCENES,
    SampleRecord,
)

_LOCAL_KO = {
    "个人回复样本库": "개인 답장 샘플 보관함",
    "启用个人回复样本库（独立授权）": "개인 답장 샘플 보관함 사용 (별도 동의)",
    "暂停采集": "수집 일시정지",
    "恢复采集": "수집 재개",
    "全部应用": "모든 앱",
    "全部对象": "모든 상대",
    "全部场景": "모든 상황",
    "样本预览": "샘플 미리보기",
    "编辑选中样本": "선택한 샘플 편집",
    "对方消息": "상대 메시지",
    "本人回复": "내 답장",
    "场景分类": "상황 분류",
    "保存修改": "수정 저장",
    "删除当前样本": "선택 샘플 삭제",
    "删除全部样本": "전체 샘플 삭제",
    "已关闭（默认）：不采集新对话，不创建样本文件。": "꺼짐(기본값): 새 대화를 수집하지 않으며 샘플 파일을 만들지 않습니다.",
    "已授权并采集中：仅记录新私聊中的非敏感配对，自动跳过补录与不明身份。": "동의됨 · 수집 중: 새 개인 채팅의 비민감 대화만 기록하며 과거 보충과 미확인 상대는 건너뜁니다.",
    "已暂停采集：不再记录新对话，已存样本可继续预览、编辑或删除。": "수집 일시정지: 새 대화를 기록하지 않으며 기존 샘플은 계속 조회·편집·삭제할 수 있습니다.",
}


def _tr(text: str) -> str:
    translated = T(text)
    if translated == text and language() == "ko":
        return _LOCAL_KO.get(text, text)
    return translated


class ReplySampleDialog(QDialog):
    """独立个人回复样本库管理对话框（不直接修改 overlay/archivewin）。"""

    def __init__(
        self,
        store: ReplySampleStore,
        parent=None,
        *,
        on_consent_change: Callable[[bool, bool], None] | None = None,
        initial_app: str = "",
        initial_contact_key: str = "",
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.on_consent_change = on_consent_change
        self._initial_app = initial_app or ""
        self._initial_contact_key = initial_contact_key or ""
        self._records: dict[str, SampleRecord] = {}
        self._syncing = False

        self.setWindowTitle(_tr("个人回复样本库"))
        self.resize(660, 720)
        self.setStyleSheet(
            "QDialog {background:#f3f6f4;} QLabel {color:#23382c;}"
            "QComboBox, QPlainTextEdit, QListWidget, QPushButton {background:white; padding:6px;"
            "border:1px solid #d3ded7; border-radius:6px;}"
            "QPushButton#confirm:enabled {background:#087a45; color:white;}"
            "QPushButton#delete:enabled {color:#b42318;}"
            "QPushButton:disabled {color:#8a9891;}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        # 1. 隐私与外发边界说明卡
        self.notice_label = QLabel(
            f"• {_tr('授权独立')}：{CONSENT_DISCLOSURE['default_state']}\n"
            f"• {_tr('采集范围')}：{CONSENT_DISCLOSURE['collection_scope']}\n"
            f"• {_tr('存储位置')}：{CONSENT_DISCLOSURE['storage_location']}\n"
            f"• {_tr('外发边界')}：{CONSENT_DISCLOSURE['outbound_boundary']}"
        )
        self.notice_label.setTextFormat(Qt.TextFormat.PlainText)
        self.notice_label.setWordWrap(True)
        self.notice_label.setStyleSheet(
            "background:#ffffff; border:1px solid #cfe0d6; border-radius:8px; padding:10px; color:#2b4236;"
        )
        root.addWidget(self.notice_label)

        # 2. 独立授权开关与暂停/恢复控制
        consent_row = QHBoxLayout()
        self.consent_checkbox = QCheckBox(_tr("启用个人回复样本库（独立授权）"))
        self.consent_checkbox.setAccessibleName(_tr("启用个人回复样本库（独立授权）"))
        self.consent_checkbox.toggled.connect(self._on_consent_toggled)
        consent_row.addWidget(self.consent_checkbox, 1)

        self.pause_btn = QPushButton(_tr("暂停采集"))
        self.pause_btn.setAutoDefault(False)
        self.pause_btn.clicked.connect(self._on_toggle_pause)
        consent_row.addWidget(self.pause_btn)
        root.addLayout(consent_row)

        self.consent_status = QLabel()
        self.consent_status.setTextFormat(Qt.TextFormat.PlainText)
        self.consent_status.setWordWrap(True)
        self.consent_status.setStyleSheet("color:#0b6e4f; font-weight:600;")
        root.addWidget(self.consent_status)

        # 3. 隔离筛选栏（应用 / 对象 / 场景）
        filter_row = QHBoxLayout()
        self.app_filter = QComboBox()
        self.app_filter.setAccessibleName(_tr("按应用筛选"))
        self.contact_filter = QComboBox()
        self.contact_filter.setAccessibleName(_tr("按对象筛选"))
        self.scene_filter = QComboBox()
        self.scene_filter.setAccessibleName(_tr("按场景筛选"))
        for cb in (self.app_filter, self.contact_filter, self.scene_filter):
            cb.currentIndexChanged.connect(self._reload_list)
            filter_row.addWidget(cb, 1)
        self.count_label = QLabel()
        self.count_label.setTextFormat(Qt.TextFormat.PlainText)
        filter_row.addWidget(self.count_label)
        root.addLayout(filter_row)

        # 4. 样本列表与只读预览
        self.sample_list = QListWidget()
        self.sample_list.setAccessibleName(_tr("个人回复样本列表"))
        self.sample_list.setMinimumHeight(130)
        self.sample_list.currentItemChanged.connect(self._on_selection_changed)
        root.addWidget(self.sample_list)

        preview_title = QLabel(_tr("样本预览"))
        preview_title.setStyleSheet("font-weight:600;")
        root.addWidget(preview_title)

        self.preview_box = QPlainTextEdit()
        self.preview_box.setReadOnly(True)
        self.preview_box.setAccessibleName(_tr("样本预览"))
        self.preview_box.setMaximumHeight(110)
        root.addWidget(self.preview_box)

        # 5. 编辑区
        edit_title = QLabel(_tr("编辑选中样本"))
        edit_title.setStyleSheet("font-weight:600;")
        root.addWidget(edit_title)

        edit_form = QFormLayout()
        self.scene_edit = QComboBox()
        self.scene_edit.setAccessibleName(_tr("场景分类"))
        for code, label in SAFE_SCENES.items():
            self.scene_edit.addItem(f"{_tr(label)} ({code})", code)
        edit_form.addRow(_tr("场景分类"), self.scene_edit)

        self.incoming_edit = QPlainTextEdit()
        self.incoming_edit.setAccessibleName(_tr("对方消息"))
        self.incoming_edit.setMaximumHeight(64)
        self.incoming_edit.setPlaceholderText(f"1 至 {MAX_TEXT_LEN} 字，不含验证码/密码/银行卡等敏感内容")
        edit_form.addRow(_tr("对方消息"), self.incoming_edit)

        self.reply_edit = QPlainTextEdit()
        self.reply_edit.setAccessibleName(_tr("本人回复"))
        self.reply_edit.setMaximumHeight(64)
        self.reply_edit.setPlaceholderText(f"1 至 {MAX_TEXT_LEN} 字，不含验证码/密码/银行卡等敏感内容")
        edit_form.addRow(_tr("本人回复"), self.reply_edit)
        root.addLayout(edit_form)

        # 6. 状态提示与操作按钮
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        actions = QHBoxLayout()
        self.save_btn = QPushButton(_tr("保存修改"))
        self.save_btn.setObjectName("confirm")
        self.delete_btn = QPushButton(_tr("删除当前样本"))
        self.delete_btn.setObjectName("delete")
        self.delete_all_btn = QPushButton(_tr("删除全部样本"))
        self.delete_all_btn.setObjectName("delete")
        self.close_btn = QPushButton(_tr("关闭"))

        for btn, callback in (
            (self.save_btn, self._on_save_edit),
            (self.delete_btn, self._on_delete_selected),
            (self.delete_all_btn, self._on_delete_all),
            (self.close_btn, self.reject),
        ):
            btn.setAutoDefault(False)
            btn.clicked.connect(callback)
            actions.addWidget(btn)
        root.addLayout(actions)
        self.use_btn = QPushButton(_tr("本次参考相似样本起草"))
        self.use_btn.setAutoDefault(False)
        self.use_btn.clicked.connect(self.accept)
        root.addWidget(self.use_btn)

        self._sync_consent_controls()
        self.reload(select_app=self._initial_app, select_contact=self._initial_contact_key)

    # ------------------------------------------------------------------
    # 授权与暂停状态同步
    # ------------------------------------------------------------------

    def _sync_consent_controls(self) -> None:
        enabled, paused = self.store.consent_state()
        self._syncing = True
        try:
            self.consent_checkbox.setChecked(enabled)
        finally:
            self._syncing = False
        self.pause_btn.setEnabled(enabled)
        self.use_btn.setEnabled(enabled and not paused and bool(self._initial_contact_key))
        self.pause_btn.setText(_tr("恢复采集") if paused else _tr("暂停采集"))
        if not enabled:
            self.consent_status.setText(_tr("已关闭（默认）：不采集新对话，不创建样本文件。"))
        elif paused:
            self.consent_status.setText(_tr("已暂停采集：不再记录新对话，已存样本可继续预览、编辑或删除。"))
        else:
            self.consent_status.setText(_tr("已授权并采集中：仅记录新私聊中的非敏感配对，自动跳过补录与不明身份。"))

    def _notify_consent_callback(self) -> None:
        if callable(self.on_consent_change):
            enabled, paused = self.store.consent_state()
            self.on_consent_change(enabled, paused)

    def _on_consent_toggled(self, checked: bool) -> None:
        if self._syncing:
            return
        if checked:
            prompt = (
                "确认开启「个人回复样本库」独立授权？\n\n"
                f"• 采集范围：{CONSENT_DISCLOSURE['collection_scope']}\n"
                f"• 存储位置：{CONSENT_DISCLOSURE['storage_location']}\n"
                f"• 外发边界：{CONSENT_DISCLOSURE['outbound_boundary']}"
            )
            ans = QMessageBox.question(
                self,
                _tr("确认独立授权"),
                prompt,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if ans != QMessageBox.StandardButton.Yes:
                self._sync_consent_controls()
                self.status.setText("已取消授权，样本库保持关闭（零写入）。")
                return
            self.store.authorize()
            self._notify_consent_callback()
            self._sync_consent_controls()
            self.status.setText("已开启独立授权，仅从后续新私聊中按对象与场景隔离提取样本。")
        else:
            self.store.revoke()
            self._notify_consent_callback()
            self._sync_consent_controls()
            self.status.setText("已关闭样本库授权，停止新样本写入（已存样本可手动删除）。")

    def _on_toggle_pause(self) -> None:
        enabled, paused = self.store.consent_state()
        if not enabled:
            return
        if paused:
            self.store.resume()
            self.status.setText("已恢复个人回复样本采集。")
        else:
            self.store.pause()
            self.status.setText("已暂停个人回复样本采集，暂停期间零写入。")
        self._notify_consent_callback()
        self._sync_consent_controls()

    # ------------------------------------------------------------------
    # 列表、筛选、预览、编辑与级联删除
    # ------------------------------------------------------------------

    def _populate_filters(
        self,
        records: list[SampleRecord],
        *,
        select_app: str | None = None,
        select_contact: str | None = None,
        select_scene: str | None = None,
    ) -> None:
        cur_app = self.app_filter.currentData() if select_app is None else (select_app or None)
        cur_contact = self.contact_filter.currentData() if select_contact is None else (select_contact or None)
        cur_scene = self.scene_filter.currentData() if select_scene is None else (select_scene or None)

        apps = sorted({r.app for r in records})
        contacts = sorted({(r.contact_key, r.contact_display) for r in records})
        scenes = sorted({r.scene for r in records})

        for cb in (self.app_filter, self.contact_filter, self.scene_filter):
            cb.blockSignals(True)
            cb.clear()

        self.app_filter.addItem(_tr("全部应用"), None)
        for a in apps:
            self.app_filter.addItem(a, a)
        self.app_filter.setCurrentIndex(max(0, self.app_filter.findData(cur_app)))

        self.contact_filter.addItem(_tr("全部对象"), None)
        for ckey, cdisp in contacts:
            label = f"{cdisp} ({ckey})" if cdisp and cdisp != ckey else ckey
            self.contact_filter.addItem(label, ckey)
        self.contact_filter.setCurrentIndex(max(0, self.contact_filter.findData(cur_contact)))

        self.scene_filter.addItem(_tr("全部场景"), None)
        for sc in scenes:
            self.scene_filter.addItem(f"{_tr(SAFE_SCENES.get(sc, sc))} ({sc})", sc)
        self.scene_filter.setCurrentIndex(max(0, self.scene_filter.findData(cur_scene)))

        for cb in (self.app_filter, self.contact_filter, self.scene_filter):
            cb.blockSignals(False)

    def reload(
        self,
        *,
        select_id: str | None = None,
        select_app: str | None = None,
        select_contact: str | None = None,
        select_scene: str | None = None,
    ) -> None:
        try:
            all_records = self.store.list_samples()
        except (OSError, ValueError) as exc:
            self._records = {}
            self.sample_list.clear()
            self.preview_box.setPlainText("")
            self.status.setText(f"无法读取本地样本库，未覆盖现有数据：{exc}")
            self._sync_detail_controls(None)
            self.delete_all_btn.setEnabled(False)
            return
        self._populate_filters(
            all_records,
            select_app=select_app,
            select_contact=select_contact,
            select_scene=select_scene,
        )
        self._reload_list(select_id=select_id, total_count=len(all_records))

    def _reload_list(self, _index: int = 0, *, select_id: str | None = None, total_count: int | None = None) -> None:
        app_val = self.app_filter.currentData()
        contact_val = self.contact_filter.currentData()
        scene_val = self.scene_filter.currentData()
        try:
            filtered = self.store.list_samples(app=app_val, contact_key=contact_val, scene=scene_val)
            total = self.store.count_samples() if total_count is None else total_count
        except (OSError, ValueError) as exc:
            self.status.setText(f"无法加载样本列表：{exc}")
            return

        self._records = {r.sample_id: r for r in filtered}
        self.sample_list.blockSignals(True)
        self.sample_list.clear()
        target_row = 0 if filtered else -1
        for idx, rec in enumerate(filtered):
            scene_label = _tr(SAFE_SCENES.get(rec.scene, rec.scene))
            in_short = rec.incoming[:18] + ("…" if len(rec.incoming) > 18 else "")
            out_short = rec.reply[:18] + ("…" if len(rec.reply) > 18 else "")
            edited_tag = " [已编辑]" if rec.edited else ""
            text = f"[{scene_label}] {rec.contact_display} | 对方：{in_short} → 我：{out_short}{edited_tag}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, rec.sample_id)
            self.sample_list.addItem(item)
            if select_id and rec.sample_id == select_id:
                target_row = idx
        if target_row >= 0:
            self.sample_list.setCurrentRow(target_row)
        self.sample_list.blockSignals(False)

        self.count_label.setText(f"共 {len(filtered)} / {total} 条")
        self.delete_all_btn.setEnabled(total > 0)
        self._on_selection_changed()

    def current_sample_id(self) -> str | None:
        item = self.sample_list.currentItem()
        if item is None:
            return None
        return item.data(Qt.ItemDataRole.UserRole)

    def _sync_detail_controls(self, rec: SampleRecord | None) -> None:
        has = rec is not None
        self.scene_edit.setEnabled(has)
        self.incoming_edit.setEnabled(has)
        self.reply_edit.setEnabled(has)
        self.save_btn.setEnabled(has)
        self.delete_btn.setEnabled(has)
        if not rec:
            self.preview_box.setPlainText("暂无个人回复样本。")
            self.incoming_edit.setPlainText("")
            self.reply_edit.setPlainText("")
            return
        scene_label = _tr(SAFE_SCENES.get(rec.scene, rec.scene))
        preview = (
            f"应用：{rec.app}    对象：{rec.contact_display}（{rec.contact_key}）    场景：{scene_label}（{rec.scene}）\n"
            f"创建：{rec.created_at}    更新：{rec.updated_at}    状态：{'已编辑' if rec.edited else '原始提取'}\n"
            f"对方消息：{rec.incoming}\n"
            f"本人回复：{rec.reply}"
        )
        self.preview_box.setPlainText(preview)
        idx = self.scene_edit.findData(rec.scene)
        if idx >= 0:
            self.scene_edit.setCurrentIndex(idx)
        self.incoming_edit.setPlainText(rec.incoming)
        self.reply_edit.setPlainText(rec.reply)

    def _on_selection_changed(self, *_args) -> None:
        sid = self.current_sample_id()
        rec = self._records.get(sid) if sid else None
        self._sync_detail_controls(rec)

    def _on_save_edit(self) -> None:
        sid = self.current_sample_id()
        if not sid:
            return
        try:
            updated = self.store.edit_sample(
                sid,
                incoming=self.incoming_edit.toPlainText(),
                reply=self.reply_edit.toPlainText(),
                scene=self.scene_edit.currentData(),
            )
        except (OSError, ValueError) as exc:
            self.status.setText(f"未能保存修改：{exc}")
            return
        self.reload(select_id=updated.sample_id)
        self.status.setText("已保存样本修改，并同步更新本地索引与缓存。")

    def _on_delete_selected(self) -> None:
        sid = self.current_sample_id()
        if not sid:
            return
        ans = QMessageBox.question(
            self,
            _tr("删除当前样本"),
            "确定删除选中的个人回复样本？删除后将同步清除其关联索引、去重记录与内存缓存。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = self.store.delete_sample(sid)
        except (OSError, ValueError) as exc:
            self.status.setText(f"删除失败：{exc}")
            return
        self.reload()
        self.status.setText("已删除该样本，并清除关联索引与缓存。" if removed else "目标样本已不存在。")

    def _on_delete_all(self) -> None:
        ans = QMessageBox.question(
            self,
            _tr("删除全部样本"),
            "确定删除本机全部个人回复样本？删除后将彻底清除样本文件、索引及全部缓存（不可恢复）。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = self.store.delete_all()
        except (OSError, ValueError) as exc:
            self.status.setText(f"清空失败：{exc}")
            return
        self.reload()
        self.status.setText(f"已删除全部样本（共 {removed} 条），并清除全部索引与缓存。")
