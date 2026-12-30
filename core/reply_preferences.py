"""用户确认后的风格统计。每次启动默认暂停，不保存候选、样例原文或昵称。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import threading

from .local_store import serialized, write_json
from . import guard, tone

MIN_SAMPLES = 3
# 涉及安全、冲突和边界时完全交给原有场景约束。
SKIP = {"risk", "boundary", "conflict", "space", "listen", "vent"}
SCENES = {
    "close": "收尾", "thanks": "致谢", "work": "工作", "invite": "邀约",
    "banter": "打趣", "news": "好消息", "share": "分享", "casual": "日常",
}
PARTICLES = "呀啊啦吧呢哦嘛哈哇嗯呗"
EMOJI = re.compile(r"[\U0001f1e6-\U0001f1ff\U0001f300-\U0001faff\u2600-\u27bf]")
ENDINGS = {"句号": "。.", "问号": "？?", "感叹号": "！!", "波浪号": "～~"}


def scenario(messages, target, keep):
    rows = guard.focus(messages, target)
    last = max((i for i, message in enumerate(rows) if message[0] == "her"), default=-1)
    if last < 0:
        return ""
    rows = rows[:last + 1]
    kind = tone.scene(rows, target, keep, guard.context(rows, target, keep))
    return kind if kind in SCENES and kind not in SKIP else ""


def _key(owner, alias):
    if not owner:
        raise ValueError("请先核对会话和回复对象。")
    encoded = json.dumps([*owner, alias.strip()], ensure_ascii=False).encode()
    return hashlib.sha256(encoded).hexdigest()


def features(sample):
    """输出的键固定，值只有数字。统计用户确认的最终版本，不读取剪贴板或输入框。"""
    text = sample.strip()
    if not text or len(text) > 500:
        raise ValueError("请填写 1 至 500 字的最终回复。")
    tail = EMOJI.sub("", text).replace("\ufe0f", "").replace("\u200d", "").strip()
    parts = [part.strip() for part in re.split(r"[。.!！?？\n]+", tail) if part.strip()]
    if not parts and EMOJI.search(text):
        parts = ["☆"]
    if not parts:
        raise ValueError("请填写完整回复。")
    ending = next((k for k, chars in ENDINGS.items() if tail and tail[-1] in chars), "其他结尾")
    tail = tail.rstrip("。.!！?？～~… \t")
    result = {"samples": 1, "chars": sum(map(len, parts)), "sentences": len(parts),
              "emoji": int(bool(EMOJI.search(text))), ending: 1}
    if tail and tail[-1] in PARTICLES:
        result[tail[-1]] = 1
    return result


def describe(stats, translate=str):
    if not stats:
        return translate("尚无已确认样例")

    def times(label, count):
        return translate("{item} {count} 次").format(item=label, count=count)

    endings = "、".join(times(translate(k), stats[k]) for k in (*ENDINGS, "其他结尾") if stats.get(k))
    particles = "、".join(translate("「{item}」{count} 次").format(item=p, count=stats[p])
                         for p in PARTICLES if stats.get(p)) or translate("无")
    return translate("{count} 条，平均每句 {length:.1f} 字符。{endings}。表情 {emoji} 次，句尾语气词{particles}。").format(
        count=stats["samples"], length=stats["chars"] / stats["sentences"],
        endings=endings, emoji=stats["emoji"], particles=particles)


class Preferences:
    write_lock = threading.RLock()

    def __init__(self, root):
        self.path = Path(root) / "reply_preferences.json"
        self.active = None
        self.alias = ""
        self.activation = None

    def _read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf8"))
        except FileNotFoundError:
            return {}
        except RecursionError as exc:
            raise ValueError("文件嵌套过深") from exc
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("groups"), dict):
            raise ValueError("无法识别本地偏好文件。")
        allowed = {"samples", "chars", "sentences", "emoji", "其他结尾", *ENDINGS, *PARTICLES}
        if isinstance(self, AutoPreferences):
            allowed.update(("same","edited","different"))
        for key, group in data["groups"].items():
            if not re.fullmatch(r"[0-9a-f]{64}", key) or not isinstance(group, dict):
                raise ValueError("无效的对象标识。")
            for name, stats in group.items():
                if (name not in SCENES or not isinstance(stats, dict) or not set(stats) <= allowed
                        or not all(type(n) is int and 0 <= n <= 10**12 for n in stats.values())
                        or "emoji" not in stats or not all(stats.get(k) for k in ("samples", "chars", "sentences"))):
                    raise ValueError("无法读取现有风格统计。")
                count = stats["samples"]
                if (not count <= stats["sentences"] <= stats["chars"] <= 500 * count
                        or stats["emoji"] > count
                        or sum(stats.get(k, 0) for k in (*ENDINGS, "其他结尾")) != count
                        or sum(stats.get(k, 0) for k in PARTICLES) > count):
                    raise ValueError("风格统计与样例数不符。")
        return data["groups"]

    def _write(self, groups):
        if not groups:
            self.path.unlink(missing_ok=True)
            return
        write_json(self.path, {"version": 1, "groups": groups})

    @serialized
    def resume(self, owner, alias=""):
        _key(owner, alias)
        self.active, self.alias = owner, alias.strip()
        self.activation = object()

    @serialized
    def pause(self):
        self.active, self.alias = None, ""
        self.activation = None

    def stats(self, owner, alias=""):
        return self._read().get(_key(owner, alias), {})

    @serialized
    def confirm(self, owner, kind, sample):
        if not owner or owner != self.active or kind not in SCENES:
            raise ValueError("学习已暂停或本场景不适用。")
        self._add(owner, self.alias, kind, features(sample))

    @serialized
    def _add(self, owner, alias, kind, counts):
        groups = self._read()
        current = groups.setdefault(_key(owner, alias), {}).setdefault(kind, {})
        for name, n in counts.items():
            current[name] = current.get(name, 0) + n
        self._write(groups)

    @serialized
    def hint(self, owner, kind):
        if not owner or owner != self.active or kind not in SCENES:
            return ""
        try:
            stats = self.stats(owner, self.alias).get(kind)
        except (OSError, ValueError):
            return ""
        if not stats or stats["samples"] < MIN_SAMPLES:
            return ""
        return ("用户主动确认的同一对象、同类场景统计：" + describe(stats)
                + "只参考表达节奏，用户明确设置、沟通边界和当前场景优先。不要复述统计或照搬语气词。")

    @serialized
    def reset(self, owner, alias=""):
        groups = self._read()
        groups.pop(_key(owner, alias), None)
        self._write(groups)
        self.pause()

    @serialized
    def reset_all(self):
        self.path.unlink(missing_ok=True)
        self.pause()


class AutoPreferences(Preferences):
    """Only aggregate counts from live OCR. Manual examples stay separate."""
    def __init__(self, root):
        super().__init__(root)
        self.path = Path(root) / "automatic_style.json"

    def learn(self, owner, rows, anchor, outgoing, keep, candidates=()):
        if not owner or not anchor or not rows or not outgoing or outgoing[0] != "me":
            return False
        last = rows[-1]
        member = (last[2] if len(last) > 2 else None) or ""
        if (last[0] != "her" or member != owner[2] or
                len(anchor) != 3 or anchor[0] != "her" or anchor[2] != last[1] or (anchor[1] or "") != member):
            return False
        sample = outgoing[2].strip()
        if not sample or len(sample) > 500 or re.search(r"https?://|^\[.*\]$|验证码|密码|\d{7,}", sample):
            return False
        kind = scenario(rows, owner[2] or None, keep)
        if any(guard.RISK.search(str(row[1])) for row in rows[-4:]):
            return False
        if not kind or guard.RISK.search(sample) or not scenario([("her", sample)], None, 1):
            return False
        counts = features(sample)
        if candidates:
            from difflib import SequenceMatcher
            similarity = max((SequenceMatcher(None,sample,c[:500]).ratio()
                              for c in candidates if isinstance(c,str)), default=0)
            counts["same" if similarity == 1 else "edited" if similarity >= .65 else "different"] = 1
        self._add(owner, "", kind, counts)
        return True

    def suggestion(self, owner, kind):
        if not owner or kind not in SCENES:
            return ""
        try:
            stats = self.stats(owner).get(kind)
        except (OSError, ValueError):
            return ""
        if not stats or stats["samples"] < MIN_SAMPLES:
            return ""
        return ("从同一对象和场景下本人已发送的回复提取的风格统计：" + describe(stats)
                + "仅参考表达习惯，不复述统计。明确设置、沟通边界和当前场景优先。")
