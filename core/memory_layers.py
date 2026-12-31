"""从已合并的记忆卡建立本地分层索引。原文和旧版 summary.text 始终独立可读。"""
from __future__ import annotations

import re
from datetime import date

VERSION = 1
LIMITS = {"facts": 48, "events": 48, "recent": 8}
LABELS = {"facts": "长期事实", "events": "重要事件", "recent": "近期话题"}
EDITABLE_GROUPS = ("facts", "events")
EVENT_KINDS = ("event", "todo")
KIND_LABELS = {"event": "事件", "todo": "待办"}
MAX_ITEM_CHARS = 240
MAX_REASON_CHARS = 120
_SUMMARY_BUDGET = 1200

# 与 #15 共用的事件 / 记忆条目状态定义。旧存档仅含 closed/until 时按需兼容映射。
ACTIVE = "active"
CANCELLED = "cancelled"
RESCHEDULED = "rescheduled"
COMPLETED = "completed"
EXPIRED = "expired"
SUPERSEDED = "superseded"
DELETED = "deleted"
ENDED = "ended"

STATUS_LABELS = {
    ACTIVE: "有效",
    CANCELLED: "已取消",
    RESCHEDULED: "已改期",
    COMPLETED: "已完成",
    EXPIRED: "已过期",
    SUPERSEDED: "已失效",
    DELETED: "已删除",
    ENDED: "已结束",
}
INACTIVE_STATUSES = frozenset({
    CANCELLED, RESCHEDULED, COMPLETED, EXPIRED, SUPERSEDED, DELETED, ENDED,
})
VALID_STATUSES = frozenset(STATUS_LABELS)

_UNSET = object()
_TAG = re.compile(r"^\[(事实|事件|约定|待办|近期)\]\s*")
_DATE = re.compile(r"(?<!\d)(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?:日|号|\b|(?=\D))")
_ENDED = re.compile(r"已取消|已完成|已履行|已结束|已兑现|已过期|已改期")
_TODO_CUE = re.compile(
    r"^(?:待办|提醒|承诺|约定)[：:]|(?:我|对方|双方|我们)?(?:约好|约了|约定|承诺|答应|要记得|记得)"
    r"|待办|截止|交报告|还书|借书|交接|带给|买好"
)


def _key(text):
    return re.sub(r"\s+", "", text).rstrip("。.!！")


def _classify(line):
    text = re.sub(r"^[-*•]\s*", "", line.strip())
    tag = _TAG.match(text)
    if tag:
        kind = {"事实": "facts", "近期": "recent", "事件": "events", "约定": "events", "待办": "events"}[tag[1]]
        return kind, text[tag.end():].strip()
    # 无标签的旧摘要按整行迁移。尽量少把临时话题升级成长期事实。
    if re.search(r"约定|约好|约了|承诺|见面|截止|生日|重要事件|待办|提醒", text):
        return "events", text
    if re.match(r"称呼|关系|长期|偏好|习惯|忌口|雷区|共同梗|(?:对方|我)?(?:喜欢|不喜欢)", text):
        return "facts", text
    return "recent", text


def _classify_with_tag(line):
    text = re.sub(r"^[-*•]\s*", "", line.strip())
    tag = _TAG.match(text)
    tag_name = tag[1] if tag else ""
    group, cleaned = _classify(line)
    return group, cleaned, tag_name


def _deadline(text):
    # 仅识别明确的年月日。避免把录入时间当成约定时间，或给「下周」猜年份。
    matches = _DATE.findall(text)
    if len(matches) == 1:
        try:
            return date(*map(int, matches[0])).isoformat()
        except ValueError:
            pass
    return None


def parse_until(value):
    """解析并校验有效期/日期，支持留空清除或 YYYY-MM-DD（兼容 / . 年月日）。"""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("有效期格式需为 YYYY-MM-DD")
    raw = value.strip()
    if not raw:
        return None
    m = re.fullmatch(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})[日号]?", raw)
    if not m:
        raise ValueError("有效期格式需为 YYYY-MM-DD")
    try:
        return date(*map(int, m.groups())).isoformat()
    except ValueError as exc:
        raise ValueError("有效期日期无效") from exc


def _clean_text(text):
    if not isinstance(text, str):
        raise ValueError("记忆内容格式错误")
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        raise ValueError("记忆内容不能为空")
    if len(cleaned) > MAX_ITEM_CHARS:
        raise ValueError(f"单条记忆不能超过 {MAX_ITEM_CHARS} 字")
    if re.search(r"[\ud800-\udfff]", cleaned):
        raise ValueError("记忆内容包含无效字符")
    return cleaned


def _clean_reason(reason, default=""):
    if reason is None:
        return default
    if not isinstance(reason, str):
        raise ValueError("原因格式错误")
    cleaned = " ".join(reason.split()).strip()
    if len(cleaned) > MAX_REASON_CHARS:
        raise ValueError(f"原因不能超过 {MAX_REASON_CHARS} 字")
    return cleaned or default


def _infer_closed_status(text):
    s = str(text or "")
    if re.search(r"已取消|取消", s):
        return CANCELLED
    if re.search(r"已改期|改期", s):
        return RESCHEDULED
    if re.search(r"已完成|已履行|已兑现", s):
        return COMPLETED
    if re.search(r"已删除|删除", s):
        return DELETED
    if re.search(r"已过期|过期", s):
        return EXPIRED
    if re.search(r"已失效|已更正|手动更正|更正|冲突", s):
        return SUPERSEDED
    return ENDED


def item_status(item, today=None):
    """返回与 #15 共用的规范状态码。"""
    status = item.get("status")
    if status in INACTIVE_STATUSES:
        return status
    if item.get("closed"):
        return _infer_closed_status(item.get("reason") or item.get("text") or "")
    until = item.get("until")
    if until and until < (today or date.today()).isoformat():
        return EXPIRED
    return ACTIVE


def is_active(item, today=None):
    return item_status(item, today) == ACTIVE


def invalidation_reason(item, today=None):
    status = item_status(item, today)
    if status == ACTIVE:
        return ""
    return str(item.get("reason") or STATUS_LABELS.get(status, "已结束"))


def event_state(item, today=None):
    status = item_status(item, today)
    if status == ACTIVE:
        return "有效"
    if status == EXPIRED:
        return "已过期"
    return "已结束"


def infer_event_kind(item):
    """区分重要事件（event）与待办/约定（todo）。"""
    if isinstance(item, dict):
        kind = item.get("kind")
        if kind in EVENT_KINDS:
            return kind
        text = str(item.get("text") or "")
    else:
        text = str(item or "")
    return "todo" if _TODO_CUE.search(text) else "event"


def _covered(summary, messages):
    if summary.get("included_ids"):
        return set(summary["included_ids"])
    through = int(summary.get("through_id") or 0)
    return {m["id"] for m in messages if m["id"] <= through}


def _identity(group, text):
    if group == "events":
        return _key(_ENDED.sub("", text)).strip("：:，,（）()")
    return _key(text)


def _trim_group(records, limit, today=None):
    if len(records) <= limit:
        return records
    indexed = list(enumerate(records))
    indexed.sort(key=lambda pair: (is_active(pair[1], today), pair[0]))
    kept = sorted(indexed[-limit:], key=lambda pair: pair[0])
    return [row for _, row in kept]


def _build(summary, messages, previous=None, removed=()):
    previous = previous or {}
    covered = _covered(summary, messages)
    added = covered - _covered(previous, messages)
    old = read(previous, messages) if previous and (added or not covered) else {}
    originals = {m["id"]: _key(m["text"]) for m in messages if m["id"] in covered}
    groups = {group: {} for group in LIMITS}
    old_topics = {_key(row["text"]): row for row in old.get("recent", [])}
    retired = {_key(_classify(line)[1]) for line in removed}
    for group in ("facts", "events"):
        for entry in old.get(group, []):
            record = dict(entry)
            if _key(record["text"]) in retired and is_active(record):
                record["closed"] = True
                record.setdefault("status", SUPERSEDED if group == "facts" else ENDED)
            groups[group][_identity(group, record["text"])] = record

    # 旧版未标注的事实也可能被分到近期层。明确纠正后保留失效来源，防止检索回流。
    for key in retired & old_topics.keys():
        groups["facts"].setdefault(key, dict(old_topics[key], closed=True, status=SUPERSEDED))

    for line in summary["text"].splitlines():
        group, text, tag_name = _classify_with_tag(line)
        key = _identity(group, text)
        if not key:
            continue
        bucket = groups[group]
        prior = bucket.pop(key, None)
        if group == "recent" and prior is None:
            prior = old_topics.get(key)
        match = _key(text)
        ids = [n for n, raw in originals.items() if match == raw or (len(match) >= 4 and match in raw)]
        record = {"text": text, "source_ids": ids, "source": "quote"}
        if prior and prior.get("source") == "manual" and _key(prior["text"]) == match and is_active(prior):
            record.update(source_ids=list(prior["source_ids"]), source="manual")
        elif not ids:
            if prior and _key(prior["text"]) == match:
                record.update(source_ids=list(prior["source_ids"]), source=prior["source"])
            else:
                # 改写后的摘要无法定位到单条原文。仅标明这次合并的输入范围。
                record.update(source_ids=sorted(added or covered), source="batch")
        if prior and _key(prior["text"]) == match and is_active(prior):
            if prior.get("until") is not None:
                record["until"] = prior["until"]
            if prior.get("updated_at"):
                record["updated_at"] = prior["updated_at"]
            if group == "events" and prior.get("kind") in EVENT_KINDS:
                record["kind"] = prior["kind"]
        if group == "events":
            closed = bool(_ENDED.search(text))
            record["closed"] = closed
            if "until" not in record:
                record["until"] = _deadline(text)
            if "kind" not in record:
                record["kind"] = "todo" if tag_name in ("约定", "待办") else infer_event_kind(text)
            if closed:
                record["status"] = _infer_closed_status(text)
                if prior:
                    hidden = prior.get("superseded", []) + (prior["source_ids"] if prior["source"] == "quote" else [])
                    record["superseded"] = sorted(set(hidden))
                    if prior["source"] == "batch":
                        record.update(source="batch", source_ids=sorted(set(prior["source_ids"] + record["source_ids"])))
        bucket[key] = record

    result = {"version": VERSION}
    for group, limit in LIMITS.items():
        records = list(groups[group].values())
        if group in ("facts", "events"):
            records.sort(key=lambda r: is_active(r))
        result[group] = records[-limit:]
    return result


def read(summary, messages):
    """旧存档按需投影。未知版本、损坏的扩展或转换失败时由调用方使用原摘要。"""
    if "layers" not in summary:
        return _build(summary, messages) if summary.get("text") else {}
    layers = summary["layers"]
    if not isinstance(layers, dict) or layers.get("version") != VERSION:
        raise ValueError("未知记忆分层版本")
    for group in LIMITS:
        if not isinstance(layers.get(group), list):
            raise ValueError("未找到记忆分层")
        for row in layers[group]:
            if (not isinstance(row, dict) or not isinstance(row.get("text"), str)
                    or row.get("source") not in ("quote", "batch", "manual")
                    or not isinstance(row.get("source_ids"), list)
                    or not isinstance(row.get("superseded", []), list)
                    or not isinstance(row.get("evidence_ids", []), list)
                    or not isinstance(row.get("closed_by", []), list)
                    or not all(type(n) is int for n in row["source_ids"]
                               + row.get("superseded", [])
                               + row.get("evidence_ids", [])
                               + row.get("closed_by", []))
                    or (row.get("until") is not None and not isinstance(row["until"], str))
                    or (row.get("status") is not None and row["status"] not in VALID_STATUSES)
                    or (row.get("reason") is not None and not isinstance(row["reason"], str))
                    or (row.get("kind") is not None and row["kind"] not in EVENT_KINDS)
                    or (row.get("updated_at") is not None and not isinstance(row["updated_at"], str))):
                raise ValueError("记忆条目格式错误")
    return layers


def ensure_layers(data):
    """返回可编辑的分层字典；旧存档在首次编辑时按需迁移到 layers。"""
    summary = data.setdefault("summary", {})
    messages = data.get("messages") or []
    existing = read(summary, messages)
    if not existing:
        layers = {"version": VERSION, "facts": [], "events": [], "recent": []}
    else:
        layers = {
            "version": VERSION,
            "facts": [dict(row) for row in existing.get("facts", [])],
            "events": [dict(row) for row in existing.get("events", [])],
            "recent": [dict(row) for row in existing.get("recent", [])],
        }
    summary["layers"] = layers
    if not summary.get("included_ids") and summary.get("through_id"):
        summary["included_ids"] = sorted(_covered(summary, messages))
    return layers


def render_summary_text(layers, *, max_chars=_SUMMARY_BUDGET, today=None):
    """从当前有效分层同步旧版展示摘要，保证重启和后续增量摘要一致。"""
    open_events, active_facts, active_recent = [], [], []
    for row in layers.get("events", []):
        if is_active(row, today):
            prefix = "- [约定] " if infer_event_kind(row) == "todo" else "- [事件] "
            open_events.append(prefix + row["text"])
    for row in layers.get("facts", []):
        if is_active(row, today):
            active_facts.append("- [事实] " + row["text"])
    for row in layers.get("recent", []):
        if is_active(row, today):
            active_recent.append("- [近期] " + row["text"])

    chosen = []
    remaining = max(0, int(max_chars))
    for bucket in (open_events, list(reversed(active_facts)), list(reversed(active_recent))):
        picked = []
        for line in bucket:
            cost = len(line) + bool(chosen or picked)
            if cost <= remaining:
                picked.append(line)
                remaining -= cost
        if bucket is not open_events:
            picked.reverse()
        chosen.extend(picked)
    return "\n".join(chosen)


def _sync_summary_text(data, layers, now, today=None):
    summary = data.setdefault("summary", {})
    summary["layers"] = layers
    summary["text"] = render_summary_text(layers, today=today)
    if now:
        summary["updated_at"] = now


def _require_entry(layers, group, index):
    if group not in EDITABLE_GROUPS:
        raise ValueError("不支持编辑该分层")
    rows = layers.get(group, [])
    if type(index) is not int or not (0 <= index < len(rows)):
        raise ValueError("未找到指定记忆条目")
    return rows, rows[index]


def add_entry(data, group, text, *, until=None, kind=None, now="", today=None):
    """手动新增一条长期事实、重要事件或待办。"""
    if group not in EDITABLE_GROUPS:
        raise ValueError("不支持编辑该分层")
    cleaned = _clean_text(text)
    parsed_until = parse_until(until)
    if group == "events" and parsed_until is None:
        parsed_until = _deadline(cleaned)
    if kind is not None and kind not in EVENT_KINDS:
        raise ValueError("事件类型无效")
    layers = ensure_layers(data)
    rows = layers[group]
    key = _identity(group, cleaned)
    if any(is_active(r, today) and _identity(group, r["text"]) == key for r in rows):
        raise ValueError("已存在相同的有效记忆条目")
    record = {
        "text": cleaned,
        "source": "manual",
        "source_ids": [],
        "status": ACTIVE,
        "closed": False,
        "until": parsed_until,
        "reason": "",
        "updated_at": now,
    }
    if group == "events":
        record["kind"] = kind or infer_event_kind(cleaned)
    rows.append(record)
    layers[group] = _trim_group(rows, LIMITS[group], today)
    _sync_summary_text(data, layers, now, today)
    return dict(record)


def edit_entry(data, group, index, *, text=_UNSET, until=_UNSET, kind=_UNSET, reason=None, now="", today=None):
    """手动更正单条事实/事件/待办；改动来自原文或批次的条目时保留旧墓碑防止原文回流。"""
    layers = ensure_layers(data)
    rows, old = _require_entry(layers, group, index)
    if item_status(old, today) == DELETED:
        raise ValueError("已删除条目不可编辑")
    new_text = old["text"] if text is _UNSET else _clean_text(text)
    new_until = old.get("until") if until is _UNSET else parse_until(until)
    if group == "events" and until is _UNSET and text is not _UNSET:
        inferred = _deadline(new_text)
        if inferred is not None:
            new_until = inferred
    if kind is _UNSET:
        new_kind = infer_event_kind(old) if group == "events" else None
    elif kind in EVENT_KINDS:
        new_kind = kind
    else:
        raise ValueError("事件类型无效")

    text_changed = _key(new_text) != _key(old["text"])
    if text_changed:
        new_key = _identity(group, new_text)
        if any(i != index and is_active(r, today) and _identity(group, r["text"]) == new_key
               for i, r in enumerate(rows)):
            raise ValueError("已存在相同的有效记忆条目")
    if text_changed and old.get("source") in ("quote", "batch") and is_active(old, today):
        tombstone = dict(old)
        tombstone["status"] = SUPERSEDED
        tombstone["closed"] = True
        tombstone["reason"] = _clean_reason(reason, "手动更正")
        tombstone["updated_at"] = now
        edited = {
            "text": new_text,
            "source": "manual",
            "source_ids": list(old.get("source_ids", [])),
            "status": ACTIVE,
            "closed": False,
            "until": new_until,
            "reason": "",
            "updated_at": now,
        }
        if group == "events":
            edited["kind"] = new_kind
        rows[index] = tombstone
        rows.append(edited)
        layers[group] = _trim_group(rows, LIMITS[group], today)
        _sync_summary_text(data, layers, now, today)
        return dict(edited)

    old["text"] = new_text
    old["until"] = new_until
    if group == "events":
        old["kind"] = new_kind
    if text_changed:
        old["source"] = "manual"
    if until is not _UNSET:
        if new_until and new_until < (today or date.today()).isoformat():
            old["status"] = EXPIRED
            old["closed"] = False
            if reason is not None:
                old["reason"] = _clean_reason(reason, "已过期")
        elif item_status(old, today) == EXPIRED or old.get("status") == EXPIRED:
            old["status"] = ACTIVE
            old["closed"] = False
            old["reason"] = ""
    old["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(old)


def delete_entry(data, group, index, *, reason=None, now="", today=None):
    """软删除单条记忆，保留来源墓碑阻止旧原文在检索时回流，同时可查看失效原因。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, group, index)
    row["status"] = DELETED
    row["closed"] = True
    row["reason"] = _clean_reason(reason, "已删除")
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def cancel_entry(data, group, index, *, reason=None, now="", today=None):
    """将事件/待办（或事实）标记为已取消并记录原因。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, group, index)
    if item_status(row, today) == DELETED:
        raise ValueError("已删除条目不可取消")
    row["status"] = CANCELLED
    row["closed"] = True
    row["reason"] = _clean_reason(reason, "已取消")
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def complete_entry(data, index, *, reason=None, now="", today=None):
    """将事件或待办标记为已完成并记录原因。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, "events", index)
    if item_status(row, today) == DELETED:
        raise ValueError("已删除条目不可标记完成")
    row["status"] = COMPLETED
    row["closed"] = True
    row["reason"] = _clean_reason(reason, "已完成")
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def reschedule_entry(data, index, new_until, *, new_text=None, reason=None, kind=None, now="", today=None):
    """将事件或待办改期：原条目保留为已改期状态，同时新增改期后的有效条目。"""
    parsed_until = parse_until(new_until)
    if not parsed_until:
        raise ValueError("改期必须指定新日期（YYYY-MM-DD）")
    if kind is not None and kind not in EVENT_KINDS:
        raise ValueError("事件类型无效")
    layers = ensure_layers(data)
    rows, old = _require_entry(layers, "events", index)
    old_status = item_status(old, today)
    if old_status not in (ACTIVE, EXPIRED):
        raise ValueError("当前条目已结束，无法改期")
    if new_text is not None and str(new_text).strip():
        updated_text = _clean_text(new_text)
    elif _DATE.search(old["text"]):
        updated_text = _clean_text(_DATE.sub(parsed_until, old["text"], count=1))
    else:
        updated_text = _clean_text(f"{parsed_until} {old['text']}")

    old["status"] = RESCHEDULED
    old["closed"] = True
    old["reason"] = _clean_reason(reason, f"已改期至 {parsed_until}")
    old["updated_at"] = now

    next_entry = {
        "text": updated_text,
        "source": "manual",
        "source_ids": list(old.get("source_ids", [])),
        "status": ACTIVE,
        "closed": False,
        "until": parsed_until,
        "reason": "",
        "kind": kind or infer_event_kind(old),
        "updated_at": now,
    }
    rows.append(next_entry)
    layers["events"] = _trim_group(rows, LIMITS["events"], today)
    _sync_summary_text(data, layers, now, today)
    return dict(next_entry)


def set_expiry(data, group, index, until, *, reason=None, now="", today=None):
    """为单条事实、事件或待办设置或清除有效期（YYYY-MM-DD）。"""
    layers = ensure_layers(data)
    _rows, row = _require_entry(layers, group, index)
    cur_status = item_status(row, today)
    if cur_status in (CANCELLED, RESCHEDULED, COMPLETED, SUPERSEDED, DELETED, ENDED):
        raise ValueError("已失效条目不可修改有效期")
    parsed_until = parse_until(until)
    row["until"] = parsed_until
    if parsed_until and parsed_until < (today or date.today()).isoformat():
        row["status"] = EXPIRED
        row["closed"] = False
        row["reason"] = _clean_reason(reason, "已过期")
    else:
        row["status"] = ACTIVE
        row["closed"] = False
        if row.get("reason") == "已过期" or cur_status == EXPIRED:
            row["reason"] = ""
    row["updated_at"] = now
    _sync_summary_text(data, layers, now, today)
    return dict(row)


def attach(data, previous=None, text=None, removed=()):
    """只在正常保存时写扩展，不为迁移单独改写文件。"""
    summary = data.get("summary") or {}
    if "layers" in summary or (not summary.get("text") and not (previous or removed)):
        return
    try:
        # 分层取完整条目，不从旧版展示字段的字符上限处截取。
        source = summary if text is None else dict(summary, text=str(text))
        summary["layers"] = _build(source, data["messages"], previous, removed)
    except (ValueError, KeyError, TypeError, AttributeError):
        pass  # 派生索引失败不影响原存档写入


def keep_closed(data, previous):
    """整段重建可能直接略过已取消的约定。仅保留仍有来源的失效记录，不继承旧偏好。"""
    if not previous:
        return
    summary, messages = data["summary"], data["messages"]
    try:
        old = read(previous, messages)
        layers = read(summary, messages)
    except (ValueError, KeyError, TypeError, AttributeError):
        return
    covered = _covered(summary, messages)
    for group in ("facts", "events"):
        rows = layers.get(group, [])
        present = {_identity(group, r["text"]) for r in rows}
        closed = [r for r in old.get(group, []) if not is_active(r)
                  and _identity(group, r["text"]) not in present
                  and covered.intersection(r["source_ids"] + r.get("superseded", []))]
        if closed:
            if not layers:
                layers = dict(version=VERSION, facts=[], events=[], recent=[])
            layers[group] = (closed + rows)[-LIMITS[group]:]
            summary["layers"] = layers


def for_update(data, chunk, terms, fit, today=None):
    """让移出展示摘要的相关记忆重新参与编号。仍优先保证未解除的约定。"""
    summary = data.get("summary") or {}
    text = str(summary.get("text") or "").strip()
    try:
        layers = read(summary, data["messages"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return text
    query = terms(" ".join(str(m.get("text") or "") for m in chunk))
    present = {_key(_classify(line)[1]) for line in text.splitlines()}
    related = []
    for group, label in (("events", "事件"), ("facts", "事实")):
        for row in layers.get(group, []):
            key = _key(row["text"])
            if not is_active(row, today) or key in present:
                continue
            overlap = len(query & terms(row["text"]))
            line = f"- [{label}] {row['text']}"
            if overlap:
                related.append((overlap, line))
            elif group == "events":
                expanded = (text + "\n" + line).strip()
                if fit(expanded) == expanded:
                    text = expanded
            present.add(key)
    # fit 保留全部约定和尾部的完整条目。解析增量时复用同一份文字和编号。
    related.sort(key=lambda item: item[0])
    return fit("\n".join([text] + [line for _, line in related])) if related else text


def entry_sort_time(row, messages_by_id):
    """提取用于时间线排序的日期（优先事件/有效期日期，其次聊天时间线日期；不拿录入时间充当事件日期）。"""
    until = row.get("until")
    if until:
        return str(until)[:10]
    inferred = _deadline(str(row.get("text") or ""))
    if inferred:
        return inferred
    dates = []
    for mid in row.get("source_ids") or []:
        msg = messages_by_id.get(mid)
        if msg and msg.get("observed_at") and msg.get("time_source") in ("timeline", "timeline_approx"):
            dates.append(str(msg["observed_at"])[:10])
    return min(dates) if dates else ""


def source_messages(data, row):
    """返回条目关联的来源消息详情（已清理的消息保留编号标记）。"""
    by_id = {m.get("id"): m for m in data.get("messages", [])}
    return [{"id": mid, "message": by_id.get(mid)} for mid in row.get("source_ids", [])]


def list_entries(data, group, *, include_inactive=True, today=None, timeline=None):
    """返回结构化分层条目列表；事件与待办默认按时间线升序排列。"""
    entries = read(data.get("summary") or {}, data.get("messages") or []).get(group, [])
    by_id = {m.get("id"): m for m in data.get("messages", [])}
    items = []
    for idx, row in enumerate(entries):
        status = item_status(row, today)
        active = status == ACTIVE
        if not include_inactive and not active:
            continue
        items.append({
            "group": group,
            "index": idx,
            "text": row["text"],
            "status": status,
            "status_label": STATUS_LABELS.get(status, "已结束"),
            "active": active,
            "reason": invalidation_reason(row, today),
            "until": row.get("until"),
            "kind": infer_event_kind(row) if group == "events" else group,
            "source": row["source"],
            "source_ids": list(row["source_ids"]),
            "sources": source_messages(data, row),
            "sort_time": entry_sort_time(row, by_id),
            "updated_at": str(row.get("updated_at") or ""),
        })
    use_timeline = (group == "events") if timeline is None else bool(timeline)
    if use_timeline:
        items.sort(key=lambda item: (item["sort_time"] == "", item["sort_time"], item["index"]))
    return items


def describe(data, group, translate=str, *, today=None):
    """在存档窗口核对来源、有效期与失效原因，事件与待办按时间线展示。"""
    try:
        entries = list_entries(data, group, include_inactive=True, today=today)
    except (ValueError, KeyError, TypeError, AttributeError):
        return translate("无法读取分层，请查看原摘要。")
    lines = []
    available = {m.get("id") for m in data.get("messages", [])}
    for row in entries:
        ids = row["source_ids"]
        source = translate("原文" if row["source"] == "quote" else ("手动" if row["source"] == "manual" else "批次"))
        refs = "、".join(f"#{n}" + ("" if n in available else translate("（已清理）"))
                        for n in ids[:6]) or translate("无编号")
        if len(ids) > 6:
            refs += translate(" 等 {count} 条").format(count=len(ids))
        active = row["active"]
        base_status = event_state(row, today) if group == "events" else ("已失效" if not active else "")
        reason = row["reason"] if not active else ""
        parts = []
        if base_status:
            if reason and reason != base_status:
                parts.append(f"{translate(base_status)}（{translate(reason)}）")
            else:
                parts.append(translate(base_status))
        if row["until"]:
            parts.append(translate("有效期 {until}").format(until=row["until"]))
        parts.append(f"{source} {refs}")
        prefix = ""
        if group == "events":
            kind_tag = f"[{translate(KIND_LABELS.get(row['kind'], '事件'))}] "
            date_tag = f"[{row['sort_time']}] " if row["sort_time"] else ""
            prefix = date_tag + kind_tag
        lines.append(f"{prefix}{row['text']}（{' · '.join(parts)}）")
    return "\n".join(lines) or translate("暂无记录")


def select(data, query, hits, *, budget, terms, format_hits, today=None):
    """按最近问题排序，摘要和检索片段共用字符预算。不给模型发送来源索引。"""
    summary = data.get("summary") or {}
    try:
        layers = read(summary, data["messages"])
    except (ValueError, KeyError, TypeError, AttributeError):
        layers = None
    query_terms = terms(" ".join(query))
    candidates, excluded, inactive, active_keys = [], set(), set(), set()
    inactive_batches = []
    if layers is None:
        for line in str(summary.get("text") or "").splitlines():
            candidates.append((0, "legacy", line, []))
    else:
        for group, priority in (("events", 3), ("facts", 2), ("recent", 1)):
            for row in reversed(layers.get(group, [])):
                text = row["text"]
                ids = row["source_ids"] if row["source"] == "quote" else []
                if not is_active(row, today):
                    excluded.update(ids)
                    excluded.update(row.get("superseded", []))
                    inactive.add(_identity(group, text))
                    inactive.add(_key(text))
                    if row["source"] == "batch":
                        inactive_batches.append((set(row["source_ids"]), terms(text)))
                    continue
                active_keys.add(_identity(group, text))
                active_keys.add(_key(text))
                overlap = len(query_terms & terms(text))
                if group == "recent" and not overlap:
                    continue
                candidates.append((overlap * 4 + priority, group, f"- [{LABELS[group]}] {text}", ids))

    picked, history, seen = [], [], set()
    remaining = max(0, budget)
    quotas = {"facts": 3, "events": 3, "recent": 2, "legacy": 8}
    for _, group, line, ids in sorted(candidates, key=lambda x: -x[0]):
        size = len(line) + bool(picked)
        key = _key(re.sub(r"^- \[.*?\] ", "", line))
        if not quotas[group] or size > remaining or key in seen or (key in inactive and key not in active_keys):
            continue
        picked.append(line)
        quotas[group] -= 1
        remaining -= size
        seen.add(key)
        excluded.update(ids)
    originals = {m.get("id"): m for m in data["messages"]}
    for hit in hits:
        if originals.get(hit.get("id")) != hit:
            continue  # 检索时切了会话、删除了消息或 OCR 校对更改了原文
        text = hit.get("text") or ""
        if hit.get("id") in excluded or _identity("events", text) in inactive or _key(text) in seen:
            continue
        # 摘要改写过原文时只过滤来源批次内的相关命中，不能屏蔽同批无关消息。
        if any(hit["id"] in ids and (len(ids) == 1 or words & terms(text))
               for ids, words in inactive_batches):
            continue
        line = format_hits([hit])[0]
        size = len(line) + bool(picked or history)
        if size <= remaining:
            history.append(line)
            seen.add(_key(text))
            remaining -= size
    return "\n".join(picked), history
