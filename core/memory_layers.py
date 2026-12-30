"""从已合并的记忆卡建立本地分层索引。原文和旧版 summary.text 始终独立可读。"""
from __future__ import annotations

import re
from datetime import date

VERSION = 1
LIMITS = {"facts": 48, "events": 48, "recent": 8}
LABELS = {"facts": "长期事实", "events": "重要事件", "recent": "近期话题"}
_TAG = re.compile(r"^\[(事实|事件|约定|近期)\]\s*")
_DATE = re.compile(r"(?<!\d)(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?:日|\b|(?=\D))")
_ENDED = re.compile(r"已取消|已完成|已履行|已结束|已兑现|已过期|已改期")


def _key(text):
    return re.sub(r"\s+", "", text).rstrip("。.!！")


def _classify(line):
    text = re.sub(r"^[-*•]\s*", "", line.strip())
    tag = _TAG.match(text)
    if tag:
        kind = {"事实": "facts", "近期": "recent", "事件": "events", "约定": "events"}[tag[1]]
        return kind, text[tag.end():].strip()
    # 无标签的旧摘要按整行迁移。尽量少把临时话题升级成长期事实。
    if re.search(r"约定|约好|约了|承诺|见面|截止|生日|重要事件", text):
        return "events", text
    if re.match(r"称呼|关系|长期|偏好|习惯|忌口|雷区|共同梗|(?:对方|我)?(?:喜欢|不喜欢)", text):
        return "facts", text
    return "recent", text


def _deadline(text):
    # 仅识别明确的年月日。避免把录入时间当成约定时间，或给「下周」猜年份。
    matches = _DATE.findall(text)
    if len(matches) == 1:
        try:
            return date(*map(int, matches[0])).isoformat()
        except ValueError:
            pass
    return None


def event_state(item, today=None):
    if item.get("closed"):
        return "已结束"
    until = item.get("until")
    if until and until < (today or date.today()).isoformat():
        return "已过期"
    return "有效"


def _covered(summary, messages):
    if summary.get("included_ids"):
        return set(summary["included_ids"])
    through = int(summary.get("through_id") or 0)
    return {m["id"] for m in messages if m["id"] <= through}


def _identity(group, text):
    if group == "events":
        return _key(_ENDED.sub("", text)).strip("：:，,（）()")
    return _key(text)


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
            if _key(record["text"]) in retired:
                record["closed"] = True
            groups[group][_identity(group, record["text"])] = record

    # 旧版未标注的事实也可能被分到近期层。明确纠正后保留失效来源，防止检索回流。
    for key in retired & old_topics.keys():
        groups["facts"].setdefault(key, dict(old_topics[key], closed=True))

    for line in summary["text"].splitlines():
        group, text = _classify(line)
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
        if not ids:
            if prior and _key(prior["text"]) == match:
                record.update(source_ids=prior["source_ids"], source=prior["source"])
            else:
                # 改写后的摘要无法定位到单条原文。仅标明这次合并的输入范围。
                record.update(source_ids=sorted(added or covered), source="batch")
        if group == "events":
            record.update(closed=bool(_ENDED.search(text)), until=_deadline(text))
            if record["closed"] and prior:
                hidden = prior.get("superseded", []) + (prior["source_ids"] if prior["source"] == "quote" else [])
                record["superseded"] = sorted(set(hidden))
                if prior["source"] == "batch":
                    record.update(source="batch", source_ids=sorted(set(prior["source_ids"] + record["source_ids"])))
        bucket[key] = record

    result = {"version": VERSION}
    for group, limit in LIMITS.items():
        records = list(groups[group].values())
        if group in ("facts", "events"):
            records.sort(key=lambda r: event_state(r) == "有效")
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
                    or row.get("source") not in ("quote", "batch")
                    or not isinstance(row.get("source_ids"), list)
                    or not isinstance(row.get("superseded", []), list)
                    or not all(type(n) is int for n in row["source_ids"] + row.get("superseded", []))
                    or (row.get("until") is not None and not isinstance(row["until"], str))):
                raise ValueError("记忆条目格式错误")
    return layers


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
        closed = [r for r in old.get(group, []) if r.get("closed")
                  and _identity(group, r["text"]) not in present
                  and covered.intersection(r["source_ids"] + r.get("superseded", []))]
        if closed:
            if not layers:
                layers = dict(version=VERSION, facts=[], events=[], recent=[])
            layers[group] = (closed + rows)[-LIMITS[group]:]
            summary["layers"] = layers


def for_update(data, chunk, terms, fit):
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
            if event_state(row) != "有效" or key in present:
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


def describe(data, group, translate=str):
    """在存档窗口核对来源，区分原文命中和只能回溯到一批消息的情况。"""
    try:
        entries = read(data["summary"], data["messages"]).get(group, [])
    except (ValueError, KeyError, TypeError, AttributeError):
        return translate("无法读取分层，请查看原摘要。")
    lines = []
    available = {m.get("id") for m in data.get("messages", [])}
    for row in entries:
        ids = row["source_ids"]
        source = translate("原文" if row["source"] == "quote" else "批次")
        refs = "、".join(f"#{n}" + ("" if n in available else translate("（已清理）"))
                        for n in ids[:6]) or translate("无编号")
        if len(ids) > 6:
            refs += translate(" 等 {count} 条").format(count=len(ids))
        status = event_state(row) if group == "events" else ("已失效" if row.get("closed") else "")
        state = translate(status) + " · " if status else ""
        lines.append(f"{row['text']}（{state}{source} {refs}）")
    return "\n".join(lines) or translate("暂无记录")


def select(data, query, hits, *, budget, terms, format_hits, today=None):
    """按最近问题排序，摘要和检索片段共用字符预算。不给模型发送来源索引。"""
    summary = data.get("summary") or {}
    try:
        layers = read(summary, data["messages"])
    except (ValueError, KeyError, TypeError, AttributeError):
        layers = None
    query_terms = terms(" ".join(query))
    candidates, excluded, inactive = [], set(), set()
    inactive_batches = []
    if layers is None:
        for line in str(summary.get("text") or "").splitlines():
            candidates.append((0, "legacy", line, []))
    else:
        for group, priority in (("events", 3), ("facts", 2), ("recent", 1)):
            for row in reversed(layers.get(group, [])):
                text = row["text"]
                ids = row["source_ids"] if row["source"] == "quote" else []
                if event_state(row, today) != "有效":
                    excluded.update(ids)
                    excluded.update(row.get("superseded", []))
                    inactive.add(_identity(group, text))
                    if row["source"] == "batch":
                        inactive_batches.append((set(row["source_ids"]), terms(text)))
                    continue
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
        if not quotas[group] or size > remaining or key in seen or key in inactive:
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
