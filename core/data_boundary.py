"""Offline redaction and local heuristics only. No routing or service configuration."""
from __future__ import annotations
import os
import re
from dataclasses import dataclass
from typing import Any, Sequence

MODE_LOCAL_ONLY = "local_only"

_PLACEHOLDERS: dict[str, str] = {
    "api_key_or_token": "[已脱敏:密钥]",
    "id_card": "[已脱敏:身份证]",
    "bank_card": "[已脱敏:银行卡]",
    "password": "[已脱敏:密码]",
    "verification_code": "[已脱敏:验证码]",
    "email": "[已脱敏:邮箱]",
    "phone_number": "[已脱敏:手机号]",
    "private_address": "[已脱敏:住址]",
}


@dataclass
class RedactionResult:
    text: str
    counts: dict[str, int]
    total_redactions: int
    categories: tuple[str, ...]


def _live_env_secrets() -> tuple[str, ...]:
    """Exact live values of provider env vars (len >= 6), longest first."""
    try:
        from core.providers import ENV_VARS  # type: ignore

        names = tuple(ENV_VARS or ())
    except Exception:
        names = ()
    values: set[str] = set()
    for name in names:
        try:
            raw = os.environ.get(str(name), "") or ""
        except Exception:
            raw = ""
        value = raw.strip()
        if len(value) >= 6:
            values.add(value)
    return tuple(sorted(values, key=len, reverse=True))


# Ordered so longer / more specific rules run first.
_RULES: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    (
        "api_key_or_token",
        re.compile(
            r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----[\s\S]*?"
            r"-----END [A-Z ]{0,40}PRIVATE KEY-----"
        ),
    ),
    (
        "api_key_or_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"),
    ),
    (
        "api_key_or_token",
        re.compile(
            r"(?i)\b(?:api_key|access_token|secret_key|private_key)\s*[:=]\s*"
            r"[\"']?[^\s\"',;]{6,}[\"']?"
        ),
    ),
    ("api_key_or_token", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")),
    ("api_key_or_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}")),
    ("api_key_or_token", re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}")),
    (
        "password",
        re.compile(
            r"(?i)(?:登录密码|支付密码|交易密码|开机密码|门禁密码|开锁密码|密码|口令|pin码|"
            r"password|passwd|passcode)\s*(?:是|为|[:=：])\s*"
            r"[^\s，,。；;！？!?\"'”’]{3,}"
        ),
    ),
    (
        "verification_code",
        re.compile(
            r"(?i)(?:验证码|校验码|动态码|短信码|口令码|安全码|取件码|核销码|"
            r"(?<![A-Za-z0-9])(?:otp|2fa|totp)|(?<![A-Za-z0-9])verification\s*code)"
            r"\s*(?:是|为|[:=：])?\s*\d{4,8}\b"
        ),
    ),
    (
        "id_card",
        re.compile(
            r"(?<!\d)[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])"
            r"(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![\dXx])"
        ),
    ),
    (
        "id_card",
        re.compile(r"(?:身份证|证件号|护照号)\s*[:=：是为]?\s*[A-Za-z0-9]{6,20}"),
    ),
    ("bank_card", re.compile(r"(?<!\d)\d(?:[ \-]?\d){15,18}(?!\d)")),
    (
        "bank_card",
        re.compile(
            r"(?:银行卡|卡号|信用卡|储蓄卡|借记卡)\s*[:=：是为]?\s*\d[\d\s\-]{11,22}\d"
        ),
    ),
    ("bank_card", re.compile(r"(?i)\b(?:cvv|cvc)\b\s*[:=：是为]?\s*\d{3,4}\b")),
    (
        "email",
        re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"),
    ),
    (
        "phone_number",
        re.compile(r"(?<!\d)(?:\+86|86-)?1[3-9]\d[\s\-]\d{4}[\s\-]\d{4}(?!\d)"),
    ),
    ("phone_number", re.compile(r"(?<!\d)(?:\+86|86-)?1[3-9]\d{9}(?!\d)")),
    ("phone_number", re.compile(r"(?<!\d)0\d{2,3}-\d{7,8}(?!\d)")),
    (
        "private_address",
        re.compile(
            r"(?:家庭住址|详细住址|收货地址|身份证地址|地址)\s*(?:是|为|[:=：])\s*"
            r"[^\n。；;！？!?]{4,60}"
        ),
    ),
    (
        "private_address",
        re.compile(
            r"[\u4e00-\u9fff]{2,8}(?:路|街|巷|大道)\d{1,4}号"
            r"[\u4e00-\u9fff0-9A-Za-z\-]{1,20}(?:栋|幢|号楼|单元|室)"
        ),
    ),
)


def redact_text(text: str) -> RedactionResult:
    """Redact sensitive substrings; raw secrets never survive in the output."""
    if not isinstance(text, str) or not text:
        return RedactionResult(
            text=text if isinstance(text, str) else "",
            counts={},
            total_redactions=0,
            categories=(),
        )

    out = text
    counts: dict[str, int] = {}
    order: list[str] = []

    def _apply(category: str, pattern: "re.Pattern[str]") -> None:
        nonlocal out
        placeholder = _PLACEHOLDERS[category]
        new_text, hits = pattern.subn(lambda _m, _p=placeholder: _p, out)
        if hits:
            out = new_text
            counts[category] = counts.get(category, 0) + hits
            if category not in order:
                order.append(category)

    secrets = _live_env_secrets()
    if secrets:
        try:
            _apply(
                "api_key_or_token",
                re.compile("|".join(re.escape(value) for value in secrets)),
            )
        except re.error:
            pass

    for category, pattern in _RULES:
        _apply(category, pattern)

    return RedactionResult(
        text=out,
        counts=counts,
        total_redactions=sum(counts.values()),
        categories=tuple(order),
    )


def redact_payload(obj: Any) -> tuple[object, dict]:
    """Recursively redact a payload; returns ``(redacted, summary)``."""
    counts: dict[str, int] = {}
    order: list[str] = []
    total = 0

    def _merge(result: RedactionResult) -> None:
        nonlocal total
        total += result.total_redactions
        for key, value in result.counts.items():
            counts[key] = counts.get(key, 0) + value
        for category in result.categories:
            if category not in order:
                order.append(category)

    def _walk(node: Any) -> Any:
        if isinstance(node, str):
            result = redact_text(node)
            _merge(result)
            return result.text
        if isinstance(node, dict):
            return {
                (_walk(key) if isinstance(key, str) else key): _walk(value)
                for key, value in node.items()
            }
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(_walk(item) for item in node)
        return node

    redacted = _walk(obj)
    summary = {
        "total_redactions": total,
        "counts": dict(counts),
        "categories": list(order),
    }
    return redacted, summary
_TEXT_KEYS = ("text", "content", "message", "body", "msg")
_ID_KEYS = ("id", "msg_id", "message_id", "uid", "key")


def _message_text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, dict):
        for key in _TEXT_KEYS:
            value = message.get(key)
            if isinstance(value, str):
                return value
    return ""


def _message_id(message: Any, index: int) -> Any:
    if isinstance(message, dict):
        for key in _ID_KEYS:
            if message.get(key) is not None:
                return message.get(key)
    return index


def _resolve_target(messages: Any, reply_to: Any = None) -> Any:
    if reply_to is not None:
        return reply_to
    try:
        items = list(messages or [])
    except TypeError:
        return ""
    for message in reversed(items):
        if isinstance(message, dict):
            for key in _ID_KEYS:
                value = message.get(key)
                if value is not None:
                    return value
    return ""


_SCENE_ANSWERS: dict[str, dict[str, Any]] = {
    "risk": {
        "literal_question": {"type": "noul", "noul": 0.1},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "vent_anger"},
        "danger_level": {"type": "score", "score": 7.0},
        "should_reply_now": {"type": "noul", "noul": 0.8},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "care"},
        "tension_resolved": {"type": "noul", "noul": 0.0},
    },
    "conflict": {
        "literal_question": {"type": "noul", "noul": 0.1},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "vent_anger"},
        "danger_level": {"type": "score", "score": 6.0},
        "should_reply_now": {"type": "noul", "noul": 0.7},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "care"},
        "tension_resolved": {"type": "noul", "noul": 0.0},
    },
    "boundary": {
        "literal_question": {"type": "noul", "noul": 0.2},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "request_action"},
        "danger_level": {"type": "score", "score": 5.0},
        "should_reply_now": {"type": "noul", "noul": 0.7},
        "best_action": {"type": "choice", "choice": "push_back"},
        "she_needs": {"type": "choice", "choice": "nothing"},
        "tension_resolved": {"type": "noul", "noul": 0.1},
    },
    "space": {
        "literal_question": {"type": "noul", "noul": 0.3},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "close_topic"},
        "danger_level": {"type": "score", "score": 4.0},
        "should_reply_now": {"type": "noul", "noul": 0.1},
        "best_action": {"type": "choice", "choice": "say_less"},
        "she_needs": {"type": "choice", "choice": "nothing"},
        "tension_resolved": {"type": "noul", "noul": 0.2},
    },
    "listen": {
        "literal_question": {"type": "noul", "noul": 0.2},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "vent_anger"},
        "danger_level": {"type": "score", "score": 3.0},
        "should_reply_now": {"type": "noul", "noul": 0.6},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "care"},
        "tension_resolved": {"type": "noul", "noul": 0.1},
    },
    "vent": {
        "literal_question": {"type": "noul", "noul": 0.2},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "vent_anger"},
        "danger_level": {"type": "score", "score": 3.0},
        "should_reply_now": {"type": "noul", "noul": 0.6},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "care"},
        "tension_resolved": {"type": "noul", "noul": 0.1},
    },
    "work": {
        "literal_question": {"type": "noul", "noul": 0.9},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "request_action"},
        "danger_level": {"type": "score", "score": 1.0},
        "should_reply_now": {"type": "noul", "noul": 0.9},
        "best_action": {"type": "choice", "choice": "explain"},
        "she_needs": {"type": "choice", "choice": "action"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "invite": {
        "literal_question": {"type": "noul", "noul": 0.9},
        "is_banter": {"type": "noul", "noul": 0.1},
        "true_intent": {"type": "choice", "choice": "request_action"},
        "danger_level": {"type": "score", "score": 1.0},
        "should_reply_now": {"type": "noul", "noul": 0.9},
        "best_action": {"type": "choice", "choice": "make_plan"},
        "she_needs": {"type": "choice", "choice": "action"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "close": {
        "literal_question": {"type": "noul", "noul": 0.8},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "close_topic"},
        "danger_level": {"type": "score", "score": 0.0},
        "should_reply_now": {"type": "noul", "noul": 0.2},
        "best_action": {"type": "choice", "choice": "say_less"},
        "she_needs": {"type": "choice", "choice": "nothing"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "thanks": {
        "literal_question": {"type": "noul", "noul": 0.8},
        "is_banter": {"type": "noul", "noul": 0.0},
        "true_intent": {"type": "choice", "choice": "close_topic"},
        "danger_level": {"type": "score", "score": 0.0},
        "should_reply_now": {"type": "noul", "noul": 0.3},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "nothing"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "banter": {
        "literal_question": {"type": "noul", "noul": 0.1},
        "is_banter": {"type": "noul", "noul": 0.9},
        "true_intent": {"type": "choice", "choice": "casual_chat"},
        "danger_level": {"type": "score", "score": 0.0},
        "should_reply_now": {"type": "noul", "noul": 0.7},
        "best_action": {"type": "choice", "choice": "play_along"},
        "she_needs": {"type": "choice", "choice": "play"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "news": {
        "literal_question": {"type": "noul", "noul": 0.8},
        "is_banter": {"type": "noul", "noul": 0.1},
        "true_intent": {"type": "choice", "choice": "casual_chat"},
        "danger_level": {"type": "score", "score": 0.0},
        "should_reply_now": {"type": "noul", "noul": 0.6},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "care"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "share": {
        "literal_question": {"type": "noul", "noul": 0.8},
        "is_banter": {"type": "noul", "noul": 0.1},
        "true_intent": {"type": "choice", "choice": "casual_chat"},
        "danger_level": {"type": "score", "score": 0.0},
        "should_reply_now": {"type": "noul", "noul": 0.6},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "care"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
    "casual": {
        "literal_question": {"type": "noul", "noul": 0.8},
        "is_banter": {"type": "noul", "noul": 0.1},
        "true_intent": {"type": "choice", "choice": "casual_chat"},
        "danger_level": {"type": "score", "score": 0.0},
        "should_reply_now": {"type": "noul", "noul": 0.5},
        "best_action": {"type": "choice", "choice": "acknowledge"},
        "she_needs": {"type": "choice", "choice": "nothing"},
        "tension_resolved": {"type": "noul", "noul": 0.9},
    },
}


def local_classify_intent(
    messages: Any,
    context_note: str = "",
    keep: int = 20,
    reply_to: Any = None,
) -> dict:
    """Local heuristic intent classification (no network)."""
    scene = "casual"
    try:
        from core.guard import context  # type: ignore
        from core.tone import scene as tone_scene  # type: ignore

        ctx = context(messages, reply_to, keep)
        label = tone_scene(messages, reply_to, keep, ctx)
        if isinstance(label, str) and label in _SCENE_ANSWERS:
            scene = label
    except Exception:
        scene = "casual"

    answers = {k: dict(v) for k, v in _SCENE_ANSWERS[scene].items()}
    return {
        "answers": answers,
        "usage": {"mode": MODE_LOCAL_ONLY, "engine": "local_heuristic"},
        "scene": scene,
        "source": "local",
        "context_note": context_note,
        "reply_to": reply_to,
    }


_COMMIT_HINTS = (
    "明天", "今晚", "今天", "后天", "周末", "周一", "周二", "周三", "周四", "周五",
    "周六", "周日", "下周", "点", "约", "见面", "帮你", "我会", "给你", "发你",
    "记得", "别忘", "改天", "下次", "一起", "等你", "到时", "准时", "安排", "答应",
)
_FACT_HINTS = (
    "我是", "我在", "我喜欢", "我不喜欢", "我住在", "我上班", "我的", "生日",
    "工作", "学校", "公司", "家里", "喜欢", "讨厌", "习惯", "最近", "工资",
)


def local_summarize_messages(
    previous_summary: str,
    messages: list[dict],
    *,
    max_chars: int = 1200,
) -> str:
    """Extractive local summary: keeps old lines, adds new [约定]/[事实] lines."""
    old_lines: list[str] = []
    for raw_line in (previous_summary or "").splitlines():
        line = raw_line.strip()
        if line:
            old_lines.append(redact_text(line).text)

    new_lines: list[str] = []
    try:
        items = list(messages or [])
    except TypeError:
        items = []
    for message in items:
        text = _message_text(message)
        if not text:
            continue
        for piece in re.split(r"[\n。！？!?；;]+", text):
            piece = piece.strip(" \t　，,、")
            if len(piece) < 4 or len(piece) > 60:
                continue
            if any(hint in piece for hint in _COMMIT_HINTS):
                prefix = "[约定]"
            elif any(hint in piece for hint in _FACT_HINTS):
                prefix = "[事实]"
            else:
                continue
            new_lines.append(f"{prefix}{redact_text(piece).text}")

    lines: list[str] = []
    seen: set[str] = set()
    for line in old_lines + new_lines:
        if line in seen:
            continue
        seen.add(line)
        lines.append(line)

    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 1200
    if limit <= 0:
        return ""

    def _size(items: list[str]) -> int:
        return sum(len(item) + 1 for item in items)

    while len(lines) > 1 and _size(lines) > limit:
        lines.pop(0)

    out = "\n".join(lines)
    if len(out) > limit:
        out = out[:limit]
    return out


_NOISE_FRAGMENT = re.compile(r"^\d{1,4}[\u4e00-\u9fff]{1,2}$")


def local_proofread_messages(messages: list[dict], *, force: bool = False) -> dict:
    """Whitespace cleanup plus deletion of short numeric+Chinese noise fragments."""
    try:
        items = list(messages or [])
    except TypeError:
        items = []

    checked = len(items)
    changed = 0
    deleted = 0
    corrections: list[dict] = []
    deleted_ids: list[Any] = []
    last_index = len(items) - 1

    for index, message in enumerate(items):
        message_id = _message_id(message, index)
        text = _message_text(message)
        if not text:
            continue

        cleaned = re.sub(r"[ \t　]+", " ", text)
        cleaned = "\n".join(part.strip() for part in cleaned.splitlines())
        cleaned = cleaned.strip()

        is_last = index == last_index
        if (not cleaned or _NOISE_FRAGMENT.match(cleaned)) and (force or not is_last):
            deleted += 1
            deleted_ids.append(message_id)
            corrections.append(
                {
                    "id": message_id,
                    "before": text,
                    "after": "",
                    "reason": "noise_fragment" if cleaned else "empty",
                }
            )
            continue

        if cleaned != text:
            changed += 1
            corrections.append(
                {"id": message_id, "before": text, "after": cleaned, "reason": "whitespace"}
            )

    return {
        "checked": checked,
        "changed": changed,
        "deleted": deleted,
        "corrections": corrections,
        "deleted_ids": deleted_ids,
        "source": "local",
    }


def local_draft_replies(
    messages: Any,
    persona: str = "",
    *,
    target: Any = None,
    keep: int = 20,
) -> dict:
    """Local-only reply drafting built on ``core.fast.finish``."""
    try:
        from core.fast import finish  # type: ignore

        result = finish(messages, target, raw="", keep=keep)
        if not isinstance(result, dict):
            result = {"candidates": [], "levels": [], "best_index": 0}
    except Exception:
        result = {
            "candidates": [],
            "levels": [],
            "best_index": 0,
            "best_reply": "",
            "reply_to": target,
            "local": [],
            "answers": {},
            "usage": {},
            "rejected": {},
        }

    result.setdefault("candidates", [])
    result.setdefault("levels", [])
    result.setdefault("best_index", 0)
    result.setdefault("local", [])
    result.setdefault("answers", {})
    result.setdefault("usage", {})
    result.setdefault("rejected", {})
    result["persona"] = persona
    result["source"] = "local_only"
    result["engine"] = "local_template_guard"
    result["data_boundary"] = {
        "mode": MODE_LOCAL_ONLY,
        "destination": "local",
        "egress": False,
    }
    return result


def local_retrieve_messages(
    store: Any,
    chat: str,
    query_texts: Any,
    *,
    exclude_ids: Any = (),
    top_k: int = 4,
) -> list[dict]:
    """Local retrieval wrapper around ``store.retrieve``."""
    if store is None or not hasattr(store, "retrieve"):
        return []

    if isinstance(query_texts, str):
        queries: Any = [query_texts]
    elif query_texts is None:
        queries = []
    else:
        queries = list(query_texts)

    excluded = list(exclude_ids or ())

    attempts = (
        lambda: store.retrieve(chat, queries, exclude_ids=excluded, top_k=top_k),
        lambda: store.retrieve(chat, queries, exclude_ids=excluded, limit=top_k),
        lambda: store.retrieve(chat, queries, excluded, top_k),
        lambda: store.retrieve(chat, queries),
    )
    for attempt in attempts:
        try:
            found = attempt()
        except TypeError:
            continue
        except Exception:
            return []
        if found is None:
            return []
        try:
            return [item for item in found]
        except TypeError:
            return []
    return []
