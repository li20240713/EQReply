"""用户手填的联系人资料。OCR 标题和昵称仅用于筛选，不能代替本人确认身份。"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
import uuid

from .local_store import serialized, write_json

FIELDS = {
    "relationship": ("关系", 60),
    "address": ("称呼", 40),
    "interests": ("兴趣", 160),
    "tone": ("语气偏好", 160),
    "boundaries": ("沟通边界", 240),
}
REQUIRED_FIELDS = ("relationship", "address", "tone", "boundaries")
OPTIONAL_FIELDS = ("interests",)
CONFIRMED_LABELS = {label: limit for label, limit in FIELDS.values()}


@dataclass(frozen=True)
class Contact:
    app: str
    title: str
    member: str = ""

    @property
    def description(self):
        return self.title + (" / " + self.member if self.member else "")

    @property
    def key(self):
        base = f"{self.app}:{self.title}"
        return f"{base}/{self.member}" if self.member else base


def confirmed_payload(raw):
    """过滤为仅包含已确认画像可见字段的字典，丢弃任何未确认候选或推测键。"""
    if not isinstance(raw, dict):
        return {}
    out = {}
    for label, limit in CONFIRMED_LABELS.items():
        value = raw.get(label)
        if not isinstance(value, str):
            continue
        try:
            cleaned = _clean(value, limit)
        except ValueError:
            continue
        if cleaned:
            out[label] = cleaned
    return out


def scope(app, title, senders, selected, target_enabled):
    """群聊只能使用在下拉框主动选择的发言人，绝不回退到最近发言人。"""
    if not title or not title.strip() or not app:
        return None
    if senders:
        if not target_enabled or not selected or selected not in senders:
            return None
        return Contact(app, title, selected)
    if selected:
        return None
    return Contact(app, title)


def _clean(value, limit):
    if not isinstance(value, str) or len(value) > limit or any(0xd800 <= ord(c) <= 0xdfff for c in value):
        raise ValueError("画像字段格式或长度不正确。")
    return " ".join(value.split())


class Profiles:
    """每份画像使用独立 id。同名联系人可用不同的本地备注区分。"""

    write_lock = threading.RLock()
    _deleted_uids = set()
    _delete_hooks = []

    def __init__(self, root):
        self.path = Path(root) / "contact_profiles.json"

    @classmethod
    def register_delete_hook(cls, hook):
        with cls.write_lock:
            if hook not in cls._delete_hooks:
                cls._delete_hooks.append(hook)

    @classmethod
    def is_deleted(cls, uid):
        with cls.write_lock:
            return uid in cls._deleted_uids

    def entries(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except RecursionError as exc:
            raise ValueError("文件嵌套过深") from exc
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("profiles"), dict):
            raise ValueError("画像文件格式异常，未覆盖本地数据。")
        normalized = {}
        for uid, item in data["profiles"].items():
            if not isinstance(uid, str) or not uid.strip() or not isinstance(item, dict):
                raise ValueError("存在无法读取的画像，未覆盖本地数据。")
            if not all(isinstance(item.get(k), str) for k in ("app", "title", "member", "label", *REQUIRED_FIELDS)):
                raise ValueError("存在无法读取的画像，未覆盖本地数据。")
            for opt in OPTIONAL_FIELDS:
                if opt in item and not isinstance(item.get(opt), str):
                    raise ValueError("存在无法读取的画像，未覆盖本地数据。")
            row = {k: item[k] for k in ("app", "title", "member", "label", *REQUIRED_FIELDS)}
            for opt in OPTIONAL_FIELDS:
                row[opt] = item.get(opt, "")
            normalized[uid] = row
        return normalized

    @staticmethod
    def contact(item):
        return Contact(item["app"], item["title"], item["member"])

    def _write(self, entries):
        if not entries:
            self.path.unlink(missing_ok=True)
            return
        write_json(self.path, {"version": 1, "profiles": entries})

    @serialized
    def save(self, contact, label, values, uid=None):
        if not contact:
            raise ValueError("请先打开私聊，或在群聊中选定回复对象。")
        label = _clean(label, 48)
        fields = {k: _clean(values.get(k, ""), limit) for k, (_, limit) in FIELDS.items()}
        if not label or not any(fields.values()):
            raise ValueError("请填写本地备注和至少一项画像信息。")
        entries = self.entries()
        if uid and (uid not in entries or self.contact(entries[uid]) != contact):
            raise ValueError("画像已变化，请重新打开。")
        if any(k != uid and self.contact(v) == contact and v["label"] == label for k, v in entries.items()):
            raise ValueError("这个备注已使用，请用不同的本地备注区分同名联系人。")
        uid = uid or uuid.uuid4().hex
        entries[uid] = dict(app=contact.app, title=contact.title, member=contact.member, label=label, **fields)
        self._write(entries)
        return uid

    @serialized
    def delete(self, uid):
        entries = self.entries()
        existed = uid in entries
        if existed:
            del entries[uid]
            self._write(entries)
        if uid:
            self._deleted_uids.add(uid)
            if not self._delete_hooks and (self.path.parent / "contact_profile_candidates.json").exists():
                from . import profile_candidates  # noqa: F401
            for hook in list(self._delete_hooks):
                hook(self.path.parent, uid)

    def confirmed(self, contact, uid, *, expected=None):
        """只输出用户主动确认的画像字段，不发送本地备注、存储 id、标题、未确认候选或其他画像。"""
        if not contact or not uid:
            return {}
        item = self.entries().get(uid)
        if not item or self.contact(item) != contact or (expected is not None and item != expected):
            return {}
        return {label: _clean(item[k], limit) for k, (label, limit) in FIELDS.items() if item[k].strip()}
