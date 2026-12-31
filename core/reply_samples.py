# -*- coding: utf-8 -*-
"""可授权、可删除的个人回复样本库（V1.6 / #11）。

设计原则与安全不变量：
1. 独立显式授权 + 默认关闭：样本库默认关闭，完全独立于「自动学习我的聊天风格」
   （auto_learn 仅存数字统计）与「长期记忆」（memory_enabled）。关闭时零写入，
   不创建 data/samples/ 目录或任何文件。
2. 仅授权且未暂停时从新对话提取「对方消息 → 本人回复」配对：严格按
   (app, contact_key, scene) 三维隔离；自动跳过历史补录（backfill）、群聊/系统页、
   身份不明（unknown/anonymous）及敏感场景或含敏感信息（验证码、密码、银行卡、
   密钥、身份证号、手机号、链接等）的内容。
3. 重复 OCR 去重幂等：基于规范化 (app, contact_key, scene, incoming, reply) 指纹
   去重，重复 OCR 帧不重复写入。
4. 完整管理与级联清理：支持预览、编辑、单条删除、按对象删除与全部删除；删除后同步
   清除持久化索引、去重映射、内存缓存及外部失效钩子；读写全程走 core.local_store，
   天然兼容 #18 静态加密（samples 作用域），绝不残留明文缓存。
5. 纯本地运行与 #12 只读接口预留：本模块本身绝不向外部模型发送样本原句；为后续 #12
   提供严格受权、按对象与场景隔离的只读查询 API（query_samples）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from pathlib import Path
import re
import threading
import unicodedata
import uuid
from typing import Any, Callable, Iterable

from . import archive_crypto, guard, reply_preferences
from .local_store import read_json, serialized, write_json

SAMPLES_DIRNAME = "samples"
SAMPLES_FILENAME = "reply_samples.json"
INDEX_FILENAME = "reply_samples_index.json"
SCHEMA_VERSION = 1

MAX_TEXT_LEN = 500
MAX_KEY_LEN = 160
MAX_DISPLAY_LEN = 80
MAX_APP_LEN = 32

SAFE_SCENES: dict[str, str] = dict(reply_preferences.SCENES)
SKIP_SCENES: frozenset[str] = frozenset(reply_preferences.SKIP)

_REQUIRED_SAMPLE_STR_KEYS = (
    "sample_id",
    "app",
    "contact_key",
    "contact_display",
    "scene",
    "incoming",
    "reply",
    "dedup_key",
    "source",
    "created_at",
    "updated_at",
)

# 身份不明 / 匿名 / 系统占位名称（规范化后全匹配拒绝）
_UNKNOWN_IDENTITY_TOKENS = frozenset({
    "",
    "unknown",
    "anonymous",
    "anon",
    "none",
    "null",
    "n/a",
    "na",
    "default",
    "guest",
    "stranger",
    "未知",
    "未知联系人",
    "未知对象",
    "身份不明",
    "匿名",
    "匿名用户",
    "陌生人",
    "未识别",
    "当前会话",
    "群聊",
    "默认",
    "系统通知",
    "服务通知",
    "微信团队",
    "微信支付",
    "支付通知",
    "微信安全中心",
})

# 系统页名称（不强依赖 app.chatapps，避免 core -> app 反向依赖）
_SYSTEM_CHAT_TITLES = frozenset({
    "微信", "wechat", "weixin", "当前会话", "服务号", "服务号消息", "订阅号", "订阅号消息",
    "公众号", "公众号消息", "服务通知", "微信团队", "微信支付", "支付通知", "腾讯服务通知",
    "微信运动", "通讯录", "新的朋友", "朋友权限", "群聊", "标签", "收藏", "朋友圈",
    "视频号", "小程序", "搜一搜", "搜索", "聊天记录", "聊天信息", "发现", "看一看",
    "设置", "消息管理", "折叠的群聊", "微信安全中心", "微信公开课", "카카오톡",
})

# 敏感信息检测规则（同时检查对方消息与本人回复，命中即跳过写入）
_SENSITIVE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("otp_or_code", re.compile(
        r"验证码|校验码|动态码|短信码|口令码|安全码|取件码|核销码|\b(?:otp|2fa|totp)\b|verification\s*code",
        re.IGNORECASE,
    )),
    ("password_or_pin", re.compile(
        r"密码|口令|支付密码|登录密码|交易密码|开机密码|门禁密码|开锁密码|pin码|\b(?:password|passwd|passcode)\b",
        re.IGNORECASE,
    )),
    ("secret_or_key", re.compile(
        r"\b(?:sk-(?:proj-|live-|or-v1-)?[A-Za-z0-9_\-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|AIza[0-9A-Za-z_\-]{12,})\b"
        r"|\bBearer\s+[A-Za-z0-9._\-]{8,}\b|-----BEGIN [A-Z ]*PRIVATE KEY-----"
        r"|\b(?:api[_\s-]?key|access[_\s-]?token|secret[_\s-]?key|private[_\s-]?key)\b|私钥|助记词|恢复密钥",
        re.IGNORECASE,
    )),
    ("bank_card", re.compile(
        r"银行卡|卡号|信用卡|储蓄卡|借记卡|网银|收款码|\b(?:cvv|cvc)\b"
        r"|(?<!\d)(?:\d{4}[\s\-]?){3}\d{4,7}(?!\d)",
        re.IGNORECASE,
    )),
    ("id_card", re.compile(
        r"身份证|证件号|护照号|社保卡号|医保卡号"
        r"|(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
    )),
    ("phone_number", re.compile(
        r"(?<!\d)1[3-9]\d{9}(?!\d)|(?<!\d)1[3-9]\d[\s\-]\d{4}[\s\-]\d{4}(?!\d)"
    )),
    ("long_digits", re.compile(r"(?<!\d)\d{7,}(?!\d)")),
    ("email_or_url", re.compile(
        r"https?://|www\.|\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b",
        re.IGNORECASE,
    )),
    ("media_placeholder", re.compile(r"^\[[^\]]{1,24}\]$")),
    ("private_address_or_medical", re.compile(
        r"家庭住址|身份证地址|详细住址|病历号|体检报告|诊断证明|医保密码"
    )),
)

_PUNCT_TRANSLATE = str.maketrans({
    "，": ",", "。": ".", "！": "!", "？": "?", "：": ":", "；": ";",
    "～": "~", "（": "(", "）": ")", "【": "[", "】": "]", "“": '"', "”": '"',
    "‘": "'", "’": "'", "、": ",",
})

_GROUP_TITLE_RE = re.compile(r"\(\d+\+?\)$")
_TOKEN_WORD_RE = re.compile(r"[a-z0-9]+|[\u4e00-\u9fff]+")


CONSENT_DISCLOSURE: dict[str, str] = {
    "default_state": "默认关闭，完全独立于「自动学习我的聊天风格」（仅存数字统计）和「长期记忆」。开启原有自动学习绝不代表允许保存原句样本。",
    "collection_scope": (
        "仅在用户显式授权开启且未暂停后，从当前私聊的新增对话中提取「对方消息 → 本人回复」配对；"
        "按应用（app）、对象（contact_key）和场景（scene）严格隔离，自动跳过历史补录（backfill）、"
        "群聊、身份不明/系统页及敏感场景或含敏感信息（验证码、密码、银行卡、密钥、身份证、手机号、链接等）的对话。"
    ),
    "storage_location": (
        "仅保存在本机 data/samples/ 目录（reply_samples.json 与 reply_samples_index.json）；"
        "关闭状态下零写入、不创建目录或文件；读写通过 core/local_store.py 封装，兼容 #18 存档静态加密，且默认排除出配置导入导出。"
    ),
    "outbound_boundary": (
        "本样本库的采集、预览、编辑与删除全部在本机离线执行，绝不自动向任何外部模型或第三方接口发送样本原句；"
        "后续若由检索功能（#12）使用原句样本，必须另行说明接收方与发送范围，并遵循对象/场景隔离与人设边界优先。"
    ),
    "controls": "支持随时暂停/恢复采集、查看预览、编辑修正、单条删除与全部删除；删除后立即同步清除关联索引、去重记录与内存缓存。",
}


@dataclass(frozen=True)
class SampleRecord:
    """不可变只读样本记录（供管理界面与后续 #12 检索接口安全消费）。"""

    sample_id: str
    app: str
    contact_key: str
    contact_display: str
    scene: str
    incoming: str
    reply: str
    created_at: str
    updated_at: str
    edited: bool = False
    source: str = "live"

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "app": self.app,
            "contact_key": self.contact_key,
            "contact_display": self.contact_display,
            "scene": self.scene,
            "incoming": self.incoming,
            "reply": self.reply,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "edited": bool(self.edited),
            "source": self.source,
        }


@dataclass(frozen=True)
class RecordResult:
    """写入尝试结果，携带明确的原因码与是否重复标记。"""

    recorded: bool
    reason: str
    sample: SampleRecord | None = None
    duplicate: bool = False
    sample_id: str = ""


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _clean_text(value: Any, limit: int = MAX_TEXT_LEN) -> str:
    if not isinstance(value, str) or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError("文本格式不正确。")
    compact = " ".join(value.split())
    if not compact or len(compact) > limit:
        raise ValueError(f"文本长度需在 1 至 {limit} 字之间。")
    return compact


def _clean_optional_str(value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError("字段格式不正确。")
    return " ".join(value.split())[:limit].strip()


def normalize_app(app: Any) -> str:
    if not isinstance(app, str):
        return ""
    cleaned = " ".join(app.split()).strip().lower()
    if not cleaned or len(cleaned) > MAX_APP_LEN:
        return ""
    return cleaned


def normalize_contact_key(app: str, contact_key: Any, *, member: str = "") -> str:
    """将对象标识规范化为稳定的 contact_key；身份不明时返回空串。"""
    norm_app = normalize_app(app)
    if not norm_app or not isinstance(contact_key, str):
        return ""
    raw = " ".join(contact_key.split()).strip()
    if not raw or len(raw) > MAX_KEY_LEN:
        return ""
    # 若调用方只传了会话标题，则自动补齐 app 前缀形成稳定 contact_key
    prefix = f"{norm_app}:"
    if raw.lower().startswith(prefix):
        body = raw[len(prefix):].strip()
    else:
        body = raw
    if not body:
        return ""
    if member:
        m_clean = " ".join(str(member).split()).strip()
        if m_clean and not body.endswith(f"/{m_clean}"):
            body = f"{body}/{m_clean}"
    key = f"{norm_app}:{body}"
    return key if len(key) <= MAX_KEY_LEN else ""


def is_unknown_or_invalid_identity(
    app: Any,
    contact_key: Any,
    *,
    contact_display: Any = "",
    is_group: bool = False,
) -> bool:
    """判断应用或对象是否属于身份不明、匿名、群聊或系统页面。"""
    if is_group:
        return True
    norm_app = normalize_app(app)
    if not norm_app or norm_app in _UNKNOWN_IDENTITY_TOKENS:
        return True
    if not isinstance(contact_key, str):
        return True
    raw_key = " ".join(contact_key.split()).strip()
    if not raw_key:
        return True
    prefix = f"{norm_app}:"
    core_name = raw_key[len(prefix):].strip() if raw_key.lower().startswith(prefix) else raw_key
    candidates = [core_name]
    if isinstance(contact_display, str) and contact_display.strip():
        candidates.append(" ".join(contact_display.split()).strip())
    for name in candidates:
        nfkc = unicodedata.normalize("NFKC", name).casefold()
        compact = re.sub(r"[\s\u200b\ufeff]+", "", nfkc)
        if not compact:
            return True
        if _GROUP_TITLE_RE.search(compact):
            return True
        stripped = compact.strip("·.…-_=+|:?!？！")
        if not stripped or stripped in _UNKNOWN_IDENTITY_TOKENS or stripped in _SYSTEM_CHAT_TITLES:
            return True
        if stripped.startswith(("unknown", "anonymous", "匿名", "未知")):
            return True
    return False


def detect_sensitive_reason(text: str) -> str:
    """检查单段文本是否命中敏感信息或高风险模式；未命中返回空串。"""
    if not isinstance(text, str):
        return "invalid_text"
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return "empty_text"
    if guard.RISK.search(cleaned):
        return "risk_content"
    for name, pattern in _SENSITIVE_RULES:
        if pattern.search(cleaned):
            return name
    return ""


def _normalize_for_dedup(text: str) -> str:
    """规范化文本用于 OCR 重复识别去重（消除空白、CJK 间断空格、全半角与常见标点抖动）。"""
    nfkc = unicodedata.normalize("NFKC", str(text or ""))
    translated = nfkc.translate(_PUNCT_TRANSLATE)
    collapsed = re.sub(r"\s+", " ", translated).strip().casefold()
    # 去除标点两侧及汉字之间因 OCR 断行/字距产生的多余空格
    collapsed = re.sub(r"\s*([,\.!?:;~()\[\]\"'])\s*", r"\1", collapsed)
    collapsed = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", collapsed)
    return collapsed


def make_dedup_key(app: str, contact_key: str, scene: str, incoming: str, reply: str) -> str:
    payload = [
        normalize_app(app),
        str(contact_key),
        str(scene),
        _normalize_for_dedup(incoming),
        _normalize_for_dedup(reply),
    ]
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _scope_hash(app: str, contact_key: str, scene: str) -> str:
    raw = json.dumps([app, contact_key, scene], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _contact_hash(app: str, contact_key: str) -> str:
    raw = json.dumps([app, contact_key], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _extract_tokens(text: str) -> set[str]:
    """纯本地轻量分词（英文/数字词 + 中文二元组与整段），用于倒排索引与 #12 候选检索。"""
    norm = _normalize_for_dedup(text)
    tokens: set[str] = set()
    for seg in _TOKEN_WORD_RE.findall(norm):
        if not seg:
            continue
        if seg.isascii():
            tokens.add(seg)
        else:
            if len(seg) <= 2:
                tokens.add(seg)
            else:
                for i in range(len(seg) - 1):
                    tokens.add(seg[i:i + 2])
    return tokens


def _build_index(samples: dict[str, dict[str, Any]]) -> dict[str, Any]:
    by_scope: dict[str, dict[str, Any]] = {}
    by_contact: dict[str, list[str]] = {}
    by_dedup: dict[str, str] = {}
    tokens: dict[str, dict[str, list[str]]] = {}

    ordered = sorted(
        samples.values(),
        key=lambda item: (item["updated_at"], item["created_at"], item["sample_id"]),
        reverse=True,
    )
    for item in ordered:
        sid = item["sample_id"]
        app = item["app"]
        ckey = item["contact_key"]
        scene = item["scene"]
        sh = _scope_hash(app, ckey, scene)
        ch = _contact_hash(app, ckey)
        bucket = by_scope.setdefault(sh, {
            "app": app,
            "contact_key": ckey,
            "scene": scene,
            "sample_ids": [],
        })
        bucket["sample_ids"].append(sid)
        by_contact.setdefault(ch, []).append(sid)
        by_dedup[item["dedup_key"]] = sid
        scope_tokens = tokens.setdefault(sh, {})
        for tok in sorted(_extract_tokens(item["incoming"]) | _extract_tokens(item["reply"])):
            scope_tokens.setdefault(tok, []).append(sid)

    return {
        "version": SCHEMA_VERSION,
        "by_scope": by_scope,
        "by_contact": by_contact,
        "by_dedup": by_dedup,
        "tokens": tokens,
        "count": len(samples),
    }


def _to_record(item: dict[str, Any]) -> SampleRecord:
    return SampleRecord(
        sample_id=item["sample_id"],
        app=item["app"],
        contact_key=item["contact_key"],
        contact_display=item["contact_display"],
        scene=item["scene"],
        incoming=item["incoming"],
        reply=item["reply"],
        created_at=item["created_at"],
        updated_at=item["updated_at"],
        edited=bool(item.get("edited", False)),
        source=item.get("source", "live"),
    )


def _validate_sample_dict(sid: Any, item: Any) -> dict[str, Any]:
    if not isinstance(sid, str) or not sid.strip() or not isinstance(item, dict):
        raise ValueError("个人样本记录格式异常，未覆盖本地数据。")
    if not all(isinstance(item.get(k), str) for k in _REQUIRED_SAMPLE_STR_KEYS):
        raise ValueError("个人样本记录缺少必要字段，未覆盖本地数据。")
    if item["sample_id"] != sid:
        raise ValueError("个人样本编号不一致，未覆盖本地数据。")
    if item["scene"] not in SAFE_SCENES:
        raise ValueError("个人样本包含不支持的场景，未覆盖本地数据。")
    if not isinstance(item.get("edited", False), bool):
        raise ValueError("个人样本编辑标记格式异常，未覆盖本地数据。")
    if not item["app"].strip() or not item["contact_key"].strip():
        raise ValueError("个人样本缺少应用或对象标识，未覆盖本地数据。")
    if not item["incoming"].strip() or not item["reply"].strip():
        raise ValueError("个人样本消息内容为空，未覆盖本地数据。")
    if len(item["incoming"]) > MAX_TEXT_LEN or len(item["reply"]) > MAX_TEXT_LEN:
        raise ValueError("个人样本消息长度超限，未覆盖本地数据。")
    if not re.fullmatch(r"[0-9a-f]{64}", item["dedup_key"]):
        raise ValueError("个人样本去重指纹格式异常，未覆盖本地数据。")
    return {
        "sample_id": sid,
        "app": item["app"],
        "contact_key": item["contact_key"],
        "contact_display": item["contact_display"],
        "scene": item["scene"],
        "incoming": item["incoming"],
        "reply": item["reply"],
        "dedup_key": item["dedup_key"],
        "source": item["source"],
        "created_at": item["created_at"],
        "updated_at": item["updated_at"],
        "edited": bool(item.get("edited", False)),
    }


def _secure_remove_file(path: Path) -> None:
    if not path.exists():
        return
    try:
        archive_crypto.secure_delete(path)
    except Exception:
        path.unlink(missing_ok=True)


def _cleanup_empty_dir(path: Path) -> None:
    try:
        if path.is_dir() and not any(path.iterdir()):
            path.rmdir()
    except OSError:
        pass


class ReplySampleStore:
    """个人回复样本库存储、授权控制、去重写入、编辑删除与 #12 只读查询入口。"""

    write_lock = threading.RLock()
    # 按解析后的 data_root 共享进程内缓存，确保任意实例删改后全进程立即失效
    _shared_cache: dict[str, dict[str, Any]] = {}
    _revisions: dict[str, int] = {}
    _invalidation_hooks: list[Callable[[Path, str, str | None], None]] = []

    def __init__(
        self,
        root: str | Path,
        *,
        enabled: bool = False,
        paused: bool = False,
        consent_provider: Callable[[], tuple[bool, bool]] | None = None,
    ) -> None:
        self.root = Path(root)
        self.samples_dir = self.root / SAMPLES_DIRNAME
        self.path = self.samples_dir / SAMPLES_FILENAME
        self.index_path = self.samples_dir / INDEX_FILENAME
        self._enabled = bool(enabled)
        self._paused = bool(paused)
        self._consent_provider = consent_provider

    def _root_key(self) -> str:
        return str(self.root.resolve())

    @classmethod
    def register_invalidation_hook(cls, hook: Callable[[Path, str, str | None], None]) -> None:
        """供 #12 等下游检索模块注册缓存失效回调：hook(data_root, action, sample_id_or_None)。"""
        with cls.write_lock:
            if hook not in cls._invalidation_hooks:
                cls._invalidation_hooks.append(hook)

    @classmethod
    def unregister_invalidation_hook(cls, hook: Callable[[Path, str, str | None], None]) -> None:
        with cls.write_lock:
            if hook in cls._invalidation_hooks:
                cls._invalidation_hooks.remove(hook)

    def _notify_invalidation(self, action: str, target_id: str | None = None) -> None:
        rk = self._root_key()
        self._shared_cache.pop(rk, None)
        self._revisions[rk] = self._revisions.get(rk, 0) + 1
        for hook in list(self._invalidation_hooks):
            try:
                hook(self.root, action, target_id)
            except Exception:
                pass

    @staticmethod
    def disclosure_info() -> dict[str, str]:
        return dict(CONSENT_DISCLOSURE)

    # ------------------------------------------------------------------
    # 独立授权与暂停控制（默认关闭，不写盘）
    # ------------------------------------------------------------------

    def consent_state(self) -> tuple[bool, bool]:
        if callable(self._consent_provider):
            en, pa = self._consent_provider()
            return bool(en), bool(pa)
        return self._enabled, self._paused

    @property
    def enabled(self) -> bool:
        return self.consent_state()[0]

    @property
    def paused(self) -> bool:
        return self.consent_state()[1]

    def is_authorized(self) -> bool:
        return self.enabled

    def is_collecting(self) -> bool:
        en, pa = self.consent_state()
        return en and not pa

    @serialized
    def authorize(self) -> None:
        """显式授权开启个人回复样本库（仅更新状态，不提前创建样本文件）。"""
        self._enabled = True
        self._paused = False
        self._notify_invalidation("authorize")

    @serialized
    def revoke(self) -> None:
        """撤回授权关闭样本库（停止采集并使查询缓存失效，保留已有本地文件供用户自行管理或删除）。"""
        self._enabled = False
        self._paused = False
        self._notify_invalidation("revoke")

    @serialized
    def pause(self) -> None:
        """暂停采集新样本（保留授权与已有样本）。"""
        self._paused = True
        self._notify_invalidation("pause")

    @serialized
    def resume(self) -> None:
        """恢复采集（仅在已授权时生效）。"""
        if not self._enabled and not callable(self._consent_provider):
            raise ValueError("样本库尚未授权启用，请先显式开启授权。")
        self._paused = False
        self._notify_invalidation("resume")

    # ------------------------------------------------------------------
    # 内部读写与缓存管理（全部通过 local_store，兼容 #18 加密）
    # ------------------------------------------------------------------

    def _file_signature(self) -> tuple[bool, int, int, bool, int, int]:
        try:
            st1 = self.path.stat()
            s1 = (True, st1.st_mtime_ns, st1.st_size)
        except OSError:
            s1 = (False, 0, 0)
        try:
            st2 = self.index_path.stat()
            s2 = (True, st2.st_mtime_ns, st2.st_size)
        except OSError:
            s2 = (False, 0, 0)
        return (*s1, *s2)

    def _read_samples_disk(self) -> dict[str, dict[str, Any]]:
        try:
            data = read_json(self.path, encoding="utf-8")
        except FileNotFoundError:
            return {}
        except RecursionError as exc:
            raise ValueError("样本文件嵌套过深。") from exc
        if not isinstance(data, dict) or data.get("version") != SCHEMA_VERSION or not isinstance(data.get("samples"), dict):
            raise ValueError("样本文件格式异常，未覆盖本地数据。")
        out: dict[str, dict[str, Any]] = {}
        for sid, item in data["samples"].items():
            out[sid] = _validate_sample_dict(sid, item)
        return out

    def _read_index_disk(self, samples: dict[str, dict[str, Any]]) -> dict[str, Any]:
        if not samples:
            return _build_index({})
        try:
            idx = read_json(self.index_path, encoding="utf-8")
        except FileNotFoundError:
            return _build_index(samples)
        except (ValueError, RecursionError):
            # 仅当索引损坏且非加密库锁定时回退内存重建；ArchiveCryptoError 必须 fail-closed 向上抛
            raise
        if (
            not isinstance(idx, dict)
            or idx.get("version") != SCHEMA_VERSION
            or idx.get("count") != len(samples)
            or not isinstance(idx.get("by_scope"), dict)
            or not isinstance(idx.get("by_dedup"), dict)
            or not isinstance(idx.get("tokens"), dict)
        ):
            return _build_index(samples)
        return idx

    def _load_cached(self) -> tuple[dict[str, dict[str, Any]], dict[str, Any], dict[Any, list[SampleRecord]]]:
        with self.write_lock:
            rk = self._root_key()
            sig = self._file_signature()
            cached = self._shared_cache.get(rk)
            if cached is not None and cached["sig"] == sig:
                return cached["samples"], cached["index"], cached["queries"]
            samples = self._read_samples_disk()
            index = self._read_index_disk(samples) if samples else _build_index({})
            queries: dict[Any, list[SampleRecord]] = {}
            if samples:
                self._shared_cache[rk] = {
                    "sig": sig,
                    "samples": samples,
                    "index": index,
                    "queries": queries,
                }
            else:
                self._shared_cache.pop(rk, None)
            return samples, index, queries

    def _persist(self, samples: dict[str, dict[str, Any]]) -> dict[str, Any]:
        if not samples:
            _secure_remove_file(self.path)
            _secure_remove_file(self.index_path)
            # 清理任何历史残留缓存文件
            if self.samples_dir.is_dir():
                for extra in list(self.samples_dir.glob("*.cache.json")):
                    _secure_remove_file(extra)
            _cleanup_empty_dir(self.samples_dir)
            self._shared_cache.pop(self._root_key(), None)
            return _build_index({})

        index = _build_index(samples)
        write_json(self.path, {"version": SCHEMA_VERSION, "samples": samples})
        write_json(self.index_path, index)
        self._shared_cache[self._root_key()] = {
            "sig": self._file_signature(),
            "samples": {k: dict(v) for k, v in samples.items()},
            "index": index,
            "queries": {},
        }
        return index

    def revision(self) -> int:
        with self.write_lock:
            return self._revisions.get(self._root_key(), 0)

    def cache_stats(self) -> dict[str, int]:
        """返回当前进程内缓存占用统计（用于测试验证删除后缓存彻底清空）。"""
        with self.write_lock:
            entry = self._shared_cache.get(self._root_key())
            if not entry:
                return {"cached_samples": 0, "cached_queries": 0, "indexed_dedups": 0, "indexed_scopes": 0}
            idx = entry["index"]
            return {
                "cached_samples": len(entry["samples"]),
                "cached_queries": len(entry["queries"]),
                "indexed_dedups": len(idx.get("by_dedup", {})),
                "indexed_scopes": len(idx.get("by_scope", {})),
            }

    # ------------------------------------------------------------------
    # 安全采集与去重写入
    # ------------------------------------------------------------------

    @serialized
    def record_pair(
        self,
        *,
        app: str,
        contact_key: str,
        incoming: str,
        reply: str,
        scene: str | None = None,
        contact_display: str = "",
        is_backfill: bool = False,
        is_group: bool = False,
        consent_enabled: bool | None = None,
        paused: bool | None = None,
        context_rows: Iterable[tuple] | None = None,
        keep: int = 20,
        now: str | None = None,
        source: str = "live",
    ) -> RecordResult:
        """在满足授权、隔离、非补录、非敏感和去重条件时记录一条「对方消息 → 本人回复」样本。"""
        # 1. 授权门禁（默认关闭，关闭或暂停时零写入、不碰磁盘）
        en, pa = self.consent_state()
        effective_enabled = en if consent_enabled is None else bool(consent_enabled)
        effective_paused = pa if paused is None else bool(paused)
        if not effective_enabled:
            return RecordResult(False, "consent_disabled")
        if effective_paused:
            return RecordResult(False, "collection_paused")

        # 2. 跳过历史补录
        if is_backfill or source == "backfill":
            return RecordResult(False, "backfill_skipped")

        # 3. 身份校验：拒绝群聊、身份不明、匿名或系统页面
        norm_app = normalize_app(app)
        norm_key = normalize_contact_key(norm_app, contact_key)
        display = _clean_optional_str(contact_display, MAX_DISPLAY_LEN)
        if not display and norm_key:
            prefix = f"{norm_app}:"
            display = norm_key[len(prefix):] if norm_key.startswith(prefix) else norm_key
        if not norm_app or not norm_key or is_unknown_or_invalid_identity(
            norm_app, norm_key, contact_display=display, is_group=is_group
        ):
            return RecordResult(False, "unknown_identity")

        # 4. 校验双方消息文本格式与长度
        try:
            clean_in = _clean_text(incoming, MAX_TEXT_LEN)
            clean_out = _clean_text(reply, MAX_TEXT_LEN)
        except ValueError:
            return RecordResult(False, "invalid_text")

        # 5. 敏感内容检测（双方消息与最近上下文）
        in_sens = detect_sensitive_reason(clean_in)
        if in_sens:
            return RecordResult(False, f"sensitive_incoming:{in_sens}")
        out_sens = detect_sensitive_reason(clean_out)
        if out_sens:
            return RecordResult(False, f"sensitive_reply:{out_sens}")

        rows = list(context_rows) if context_rows is not None else [("her", clean_in, None)]
        # 检查上下文最近 4 条是否含险情或群聊发言人标识
        for row in rows[-4:]:
            if not isinstance(row, (tuple, list)) or len(row) < 2:
                continue
            if row[0] == "her" and len(row) > 2 and row[2]:
                return RecordResult(False, "group_chat_skipped")
            if guard.RISK.search(str(row[1])):
                return RecordResult(False, "sensitive_context_risk")

        # 6. 场景判定与敏感场景过滤
        inferred_scene = reply_preferences.scenario(rows, None, keep)
        reply_scene = reply_preferences.scenario([("her", clean_out, None)], None, 1)
        if not reply_scene:
            return RecordResult(False, "sensitive_reply_scene")
        if scene is not None:
            chosen_scene = str(scene).strip().lower()
            if chosen_scene in SKIP_SCENES or chosen_scene not in SAFE_SCENES:
                return RecordResult(False, "sensitive_scene")
            if not inferred_scene:
                return RecordResult(False, "sensitive_scene")
        else:
            if not inferred_scene or inferred_scene in SKIP_SCENES or inferred_scene not in SAFE_SCENES:
                return RecordResult(False, "sensitive_scene")
            chosen_scene = inferred_scene

        # 7. OCR 重复去重幂等检查（重复时不写盘）
        dkey = make_dedup_key(norm_app, norm_key, chosen_scene, clean_in, clean_out)
        samples, index, _ = self._load_cached()
        existing_id = index.get("by_dedup", {}).get(dkey)
        if existing_id and existing_id in samples:
            return RecordResult(
                recorded=False,
                reason="duplicate_ocr",
                sample=_to_record(samples[existing_id]),
                duplicate=True,
                sample_id=existing_id,
            )

        # 8. 持久化写入（通过 local_store，兼容 #18 加密）
        ts = _clean_optional_str(now, 32) or _now()
        sid = uuid.uuid4().hex
        item = {
            "sample_id": sid,
            "app": norm_app,
            "contact_key": norm_key,
            "contact_display": display or norm_key,
            "scene": chosen_scene,
            "incoming": clean_in,
            "reply": clean_out,
            "dedup_key": dkey,
            "source": "live",
            "created_at": ts,
            "updated_at": ts,
            "edited": False,
        }
        updated_samples = dict(samples)
        updated_samples[sid] = item
        self._persist(updated_samples)
        self._revisions[self._root_key()] = self._revisions.get(self._root_key(), 0) + 1
        return RecordResult(recorded=True, reason="ok", sample=_to_record(item), duplicate=False, sample_id=sid)

    @serialized
    def record_live(
        self,
        owner: tuple[str, str, str] | None,
        prior_rows: list[tuple],
        anchor: tuple | None,
        outgoing: tuple | None,
        keep: int = 20,
        *,
        is_backfill: bool = False,
        consent_enabled: bool | None = None,
        paused: bool | None = None,
        now: str | None = None,
    ) -> RecordResult:
        """适配 main.drain() / worker.live_anchor() 的实时对话采集入口。"""
        en, pa = self.consent_state()
        effective_enabled = en if consent_enabled is None else bool(consent_enabled)
        effective_paused = pa if paused is None else bool(paused)
        if not effective_enabled:
            return RecordResult(False, "consent_disabled")
        if effective_paused:
            return RecordResult(False, "collection_paused")
        if is_backfill:
            return RecordResult(False, "backfill_skipped")
        if (
            not owner
            or len(owner) < 3
            or not anchor
            or len(anchor) < 3
            or not prior_rows
            or not outgoing
            or len(outgoing) < 3
            or outgoing[0] != "me"
        ):
            return RecordResult(False, "invalid_live_turn")
        app_key, title, member = owner[0], owner[1], owner[2] or ""
        if member:
            return RecordResult(False, "group_chat_skipped")
        last = prior_rows[-1]
        last_member = (last[2] if len(last) > 2 else None) or ""
        if (
            last[0] != "her"
            or last_member
            or anchor[0] != "her"
            or (anchor[1] or "") != ""
            or str(anchor[2]) != str(last[1])
        ):
            return RecordResult(False, "anchor_mismatch")
        contact_key = normalize_contact_key(app_key, title)
        return self.record_pair(
            app=app_key,
            contact_key=contact_key,
            contact_display=title,
            incoming=str(last[1]),
            reply=str(outgoing[2]),
            scene=None,
            is_backfill=False,
            is_group=False,
            consent_enabled=effective_enabled,
            paused=effective_paused,
            context_rows=prior_rows,
            keep=keep,
            now=now,
            source="live",
        )

    # ------------------------------------------------------------------
    # 管理操作：预览、列表、编辑、单条删除、按对象删除、全部删除
    # ------------------------------------------------------------------

    def get_sample(self, sample_id: str) -> SampleRecord | None:
        if not sample_id:
            return None
        samples, _, _ = self._load_cached()
        item = samples.get(sample_id)
        return _to_record(item) if item else None

    def list_samples(
        self,
        *,
        app: str | None = None,
        contact_key: str | None = None,
        scene: str | None = None,
    ) -> list[SampleRecord]:
        """管理视图与离线检查用：按创建时间/更新时间倒序列出本地已存样本（不受暂停影响，便于用户审查删除）。"""
        samples, _, _ = self._load_cached()
        norm_app = normalize_app(app) if app else None
        norm_key = normalize_contact_key(norm_app, contact_key) if (norm_app and contact_key) else (
            contact_key.strip() if isinstance(contact_key, str) and contact_key.strip() else None
        )
        rows = []
        for item in samples.values():
            if norm_app and item["app"] != norm_app:
                continue
            if norm_key and item["contact_key"] != norm_key:
                continue
            if scene and item["scene"] != scene:
                continue
            rows.append(_to_record(item))
        rows.sort(key=lambda r: (r.updated_at, r.created_at, r.sample_id), reverse=True)
        return rows

    def list_scopes(self) -> list[dict[str, Any]]:
        samples, _, _ = self._load_cached()
        buckets: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in samples.values():
            k = (item["app"], item["contact_key"], item["scene"])
            b = buckets.get(k)
            if b is None:
                buckets[k] = {
                    "app": item["app"],
                    "contact_key": item["contact_key"],
                    "contact_display": item["contact_display"],
                    "scene": item["scene"],
                    "count": 1,
                }
            else:
                b["count"] += 1
        return sorted(buckets.values(), key=lambda x: (x["app"], x["contact_key"], x["scene"]))

    def count_samples(
        self,
        *,
        app: str | None = None,
        contact_key: str | None = None,
        scene: str | None = None,
    ) -> int:
        if app is None and contact_key is None and scene is None:
            samples, _, _ = self._load_cached()
            return len(samples)
        return len(self.list_samples(app=app, contact_key=contact_key, scene=scene))

    @serialized
    def edit_sample(
        self,
        sample_id: str,
        *,
        incoming: str | None = None,
        reply: str | None = None,
        scene: str | None = None,
        now: str | None = None,
    ) -> SampleRecord:
        """编辑已有样本的正文或场景，校验非空/非敏感/去重并原子更新索引与缓存。"""
        if not sample_id:
            raise ValueError("样本编号缺失。")
        samples, index, _ = self._load_cached()
        existing = samples.get(sample_id)
        if not existing:
            raise ValueError("目标样本不存在或已被删除。")

        new_in = existing["incoming"] if incoming is None else _clean_text(incoming, MAX_TEXT_LEN)
        new_out = existing["reply"] if reply is None else _clean_text(reply, MAX_TEXT_LEN)
        new_scene = existing["scene"] if scene is None else str(scene).strip().lower()
        if new_scene not in SAFE_SCENES or new_scene in SKIP_SCENES:
            raise ValueError("不允许将样本归类到敏感或不支持的场景。")

        sens_in = detect_sensitive_reason(new_in)
        if sens_in:
            raise ValueError("对方消息包含敏感或高风险内容，已拒绝保存。")
        sens_out = detect_sensitive_reason(new_out)
        if sens_out:
            raise ValueError("本人回复包含敏感或高风险内容，已拒绝保存。")

        new_dkey = make_dedup_key(existing["app"], existing["contact_key"], new_scene, new_in, new_out)
        clash = index.get("by_dedup", {}).get(new_dkey)
        if clash and clash != sample_id:
            raise ValueError("同一对象与场景下已存在相同内容的样本。")

        updated_item = dict(existing)
        updated_item["incoming"] = new_in
        updated_item["reply"] = new_out
        updated_item["scene"] = new_scene
        updated_item["dedup_key"] = new_dkey
        updated_item["updated_at"] = _clean_optional_str(now, 32) or _now()
        updated_item["edited"] = True

        updated_samples = dict(samples)
        updated_samples[sample_id] = updated_item
        self._persist(updated_samples)
        self._notify_invalidation("edit", sample_id)
        return _to_record(updated_item)

    @serialized
    def delete_sample(self, sample_id: str) -> bool:
        """删除单条样本，并同步清除其索引、去重指纹与全部查询缓存。"""
        if not sample_id:
            return False
        samples, _, _ = self._load_cached()
        if sample_id not in samples:
            self._notify_invalidation("delete", sample_id)
            return False
        updated = {k: v for k, v in samples.items() if k != sample_id}
        self._persist(updated)
        self._notify_invalidation("delete", sample_id)
        return True

    @serialized
    def delete_contact(self, app: str, contact_key: str) -> int:
        """删除指定应用+对象下的全部样本，并同步清除关联索引与缓存。"""
        norm_app = normalize_app(app)
        norm_key = normalize_contact_key(norm_app, contact_key)
        if not norm_app or not norm_key:
            return 0
        samples, _, _ = self._load_cached()
        kept = {
            k: v for k, v in samples.items()
            if not (v["app"] == norm_app and v["contact_key"] == norm_key)
        }
        removed = len(samples) - len(kept)
        if removed:
            self._persist(kept)
        self._notify_invalidation("delete_contact", norm_key)
        return removed

    @serialized
    def delete_all(self) -> int:
        """删除全部样本、持久化索引与全部内存/下游缓存；无残余文件。"""
        count = 0
        if self.path.exists():
            samples = self._read_samples_disk()
            count = len(samples)
        self._persist({})
        self._notify_invalidation("delete_all", None)
        return count

    # ------------------------------------------------------------------
    # 为 #12 预留的稳定只读查询 API（严格隔离 app + contact_key + scene）
    # ------------------------------------------------------------------

    def query_samples(
        self,
        app: str,
        contact_key: str,
        scene: str,
        *,
        query_text: str = "",
        limit: int = 3,
        min_samples: int = 1,
        require_consent: bool = True,
        allow_when_paused: bool = True,
    ) -> list[SampleRecord]:
        """按 (app, contact_key, scene) 严格隔离检索少量本地样本（纯离线只读，不外发）。

        供后续 #12 检索模块调用：
        - 未授权（或要求未暂停但当前暂停）时直接返回 []，绝不读盘；
        - 敏感场景或身份不明时直接返回 []；
        - 同对象同场景样本不足 min_samples 时返回 []；
        - 命中删除/编辑/清空操作后缓存立即失效，已删样本绝不可再次召回。
        """
        if require_consent:
            en, pa = self.consent_state()
            if not en:
                return []
            if pa and not allow_when_paused:
                return []
        if limit <= 0 or min_samples <= 0:
            return []

        norm_app = normalize_app(app)
        norm_key = normalize_contact_key(norm_app, contact_key)
        norm_scene = str(scene or "").strip().lower()
        if not norm_app or not norm_key or norm_scene not in SAFE_SCENES or norm_scene in SKIP_SCENES:
            return []
        if is_unknown_or_invalid_identity(norm_app, norm_key):
            return []

        samples, index, queries = self._load_cached()
        if not samples:
            return []

        q_norm = _normalize_for_dedup(query_text)
        cache_key = (norm_app, norm_key, norm_scene, q_norm, int(limit), int(min_samples))
        with self.write_lock:
            cached_hit = queries.get(cache_key)
            if cached_hit is not None:
                return list(cached_hit)

        sh = _scope_hash(norm_app, norm_key, norm_scene)
        bucket = index.get("by_scope", {}).get(sh)
        if not bucket:
            return []
        candidate_ids = [sid for sid in bucket.get("sample_ids", ()) if sid in samples]
        if len(candidate_ids) < min_samples:
            return []

        if q_norm:
            q_tokens = _extract_tokens(q_norm)
            scope_tok_idx = index.get("tokens", {}).get(sh, {})
            scores: dict[str, int] = {sid: 0 for sid in candidate_ids}
            for tok in q_tokens:
                for sid in scope_tok_idx.get(tok, ()):
                    if sid in scores:
                        scores[sid] += 1
            ranked_ids = sorted(
                candidate_ids,
                key=lambda sid: (
                    scores.get(sid, 0),
                    samples[sid]["updated_at"],
                    samples[sid]["created_at"],
                    sid,
                ),
                reverse=True,
            )
        else:
            ranked_ids = sorted(
                candidate_ids,
                key=lambda sid: (samples[sid]["updated_at"], samples[sid]["created_at"], sid),
                reverse=True,
            )

        result = [_to_record(samples[sid]) for sid in ranked_ids[:limit]]
        with self.write_lock:
            rk = self._root_key()
            if rk in self._shared_cache:
                self._shared_cache[rk]["queries"][cache_key] = list(result)
        return result
