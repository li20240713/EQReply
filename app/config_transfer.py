# -*- coding: utf-8 -*-
"""可选范围的配置导入导出与安全迁移（格式 eqreply.config v1）。

设计原则（与 Issue #18 聊天存档加密与备份恢复协调）：
- 便携配置导出只包含非敏感设置，默认严格排除：
  1) API 密钥与认证凭据（JEV_API_KEY / LLM_API_KEY / URL 凭据或 token）；
  2) 聊天存档正文与向量缓存（data/archive/、data/embeddings/）；
  3) 个人表达样本原文（samples / examples / utterances 等）。
- 聊天存档、向量缓存与受系统凭据保护的密钥留给 #18 的备份/恢复链路独立处理，
  此处通过 compatibility 字段声明边界与格式版本，避免职责混淆或降级写明文。
- 导入前完成完整性校验、敏感字段扫描与版本兼容检查；写入前先做自动快照，
  任一目标写入失败时自动回滚，绝不静默覆盖或损坏现有 config.json / data/。
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
from urllib.parse import parse_qsl, urlsplit

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import settings
from app.version import VERSION
from core.contact_profiles import FIELDS as PROFILE_FIELDS, Profiles
from core.local_store import write_json
from core.providers import DRAFT_PROVIDERS, ENV_VARS, JEV_PROVIDERS
from core.reply_preferences import AutoPreferences, ENDINGS, PARTICLES, Preferences, SCENES

BUNDLE_FORMAT = "eqreply.config"
FORMAT_VERSION = 1
MIN_APP_VERSION = "1.5.6"

# 可选导入导出范围：默认只导出通用、回复偏好设置与非密钥模型配置；
# 联系人画像与聚合风格统计（纯数字计数，无原文样本）需显式勾选才纳入。
SCOPE_GENERAL = "general"
SCOPE_REPLY = "reply"
SCOPE_MODELS = "models"
SCOPE_PROFILES = "contact_profiles"
SCOPE_STYLE_STATS = "style_stats"

ALL_SCOPES = (
    SCOPE_GENERAL,
    SCOPE_REPLY,
    SCOPE_MODELS,
    SCOPE_PROFILES,
    SCOPE_STYLE_STATS,
)
DEFAULT_SCOPES = (SCOPE_GENERAL, SCOPE_REPLY, SCOPE_MODELS)

SCOPE_FIELDS = {
    SCOPE_GENERAL: ("lang", "check_update", "debug_view"),
    SCOPE_REPLY: (
        "persona",
        "context_note",
        "context",
        "auto_learn",
        "memory_enabled",
        "semantic_enabled",
        "backfill_pages",
        "archive_limit",
        "summary_every",
        "retrieval_top_k",
    ),
    SCOPE_MODELS: (
        "jev_provider",
        "jev_model",
        "draft_provider",
        "draft_model",
        "draft_base_url",
        "thinking",
        "draft_effort",
        "embedding_model",
    ),
}

EXCLUDED_BY_POLICY = ("secrets", "samples", "chat_archive", "embeddings")

# 绝不允许出现在导出/导入配置中的字段名（忽略大小写）
_FORBIDDEN_KEY_NAMES = frozenset({
    *(v.lower() for v in ENV_VARS),
    "api_key",
    "apikey",
    "secret",
    "secret_key",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer_token",
    "token",
    "password",
    "passwd",
    "credential",
    "credentials",
    "authorization",
    "private_key",
    "jev_key",
    "llm_key",
    "key",
    # 聊天正文 / 存档 / 样本原文
    "messages",
    "archive",
    "archives",
    "chat_archive",
    "chat_history",
    "chat_logs",
    "history",
    "transcript",
    "transcripts",
    "summary",
    "summaries",
    "embeddings",
    "vectors",
    "raw_samples",
    "voice_samples",
    "examples",
    "utterances",
    "few_shot",
    "candidates",
})

# 高置信度密钥文本模式（即使混进普通字段也拦截）
_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bsk-(?:proj-|live-|or-v1-)?[A-Za-z0-9_\-]{16,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{24,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

_SENSITIVE_QUERY_KEYS = frozenset({
    "key", "api_key", "apikey", "token", "access_token", "secret", "auth", "password",
})


class ConfigTransferError(ValueError):
    """配置导出/导入校验或执行失败。"""


def _canonical_digest(format_version: int, scopes: list[str], payload: dict) -> str:
    canonical = json.dumps(
        {"format": BUNDLE_FORMAT, "format_version": format_version, "scopes": scopes, "payload": payload},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _normalize_scopes(scopes) -> list[str]:
    if scopes is None:
        return list(DEFAULT_SCOPES)
    ordered = []
    for item in scopes:
        name = str(item or "").strip()
        if name not in ALL_SCOPES:
            raise ConfigTransferError(f"不支持的配置范围：{name}")
        if name not in ordered:
            ordered.append(name)
    if not ordered:
        raise ConfigTransferError("请至少选择一个配置范围。")
    return ordered


def _looks_like_secret_value(text: str) -> bool:
    if not text:
        return False
    return any(p.search(text) for p in _SECRET_VALUE_PATTERNS)


def _check_url_no_secrets(url: str) -> str:
    url = str(url or "").strip()
    if not url:
        return ""
    parsed = urlsplit(url)
    if parsed.username or parsed.password:
        raise ConfigTransferError("Base URL 包含账号或密钥凭据，已阻止导出/导入。")
    for k, _ in parse_qsl(parsed.query, keep_blank_values=True):
        if k.strip().lower() in _SENSITIVE_QUERY_KEYS:
            raise ConfigTransferError("Base URL 查询参数包含敏感凭据，已阻止导出/导入。")
    if _looks_like_secret_value(url):
        raise ConfigTransferError("Base URL 疑似包含 API 密钥，已阻止导出/导入。")
    return url


def _scan_forbidden(obj, *, path: str = "", allow_numeric_samples: bool = False) -> list[str]:
    """扫描任意对象中的敏感字段、样本原文或聊天正文，返回违规路径列表。"""
    issues: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_str = str(k)
            key_low = key_str.strip().lower()
            here = f"{path}.{key_str}" if path else key_str
            if key_low == "samples":
                if not (allow_numeric_samples and type(v) is int):
                    issues.append(f"禁止包含样本字段：{here}")
                    continue
            elif key_low in _FORBIDDEN_KEY_NAMES or any(
                key_low.endswith(sfx) for sfx in ("_api_key", "_secret", "_token", "_password")
            ):
                issues.append(f"禁止包含敏感或正文排除字段：{here}")
                continue
            issues.extend(_scan_forbidden(v, path=here, allow_numeric_samples=allow_numeric_samples))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            here = f"{path}[{i}]"
            issues.extend(_scan_forbidden(item, path=here, allow_numeric_samples=allow_numeric_samples))
    elif isinstance(obj, str):
        if _looks_like_secret_value(obj):
            issues.append(f"字段值疑似包含密钥：{path or '<root>'}")
    return issues


def _load_json_safe(path: Path) -> dict:
    try:
        raw_text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigTransferError(f"无法读取文件：{path.name}") from exc
    try:
        data = json.loads(raw_text)
    except RecursionError as exc:
        raise ConfigTransferError("配置文件嵌套过深，已拒绝读取。") from exc
    except ValueError as exc:
        raise ConfigTransferError("配置文件不是有效的 JSON。") from exc
    if not isinstance(data, dict):
        raise ConfigTransferError("配置根节点必须是 JSON 对象。")
    return data


def _read_config_dict(config_path: Path) -> dict:
    if not config_path.exists():
        return {}
    raw = _load_json_safe(config_path)
    return raw


def _bool_value(value, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    return bool(value)


def _clamp_int(value, low: int, high: int, default: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _sanitize_scope_payload(scope: str, raw: dict) -> dict:
    """将单个 scope 的原始字段归一化为安全、受校验的 schema v2 字段。"""
    if not isinstance(raw, dict):
        raise ConfigTransferError(f"范围 {scope} 的数据格式无效。")
    if scope == SCOPE_GENERAL:
        lang = str(raw.get("lang") or "zh").strip().lower() or "zh"
        if lang not in ("zh", "ko"):
            lang = "zh"
        return {
            "lang": lang,
            "check_update": _bool_value(raw.get("check_update"), True),
            "debug_view": _bool_value(raw.get("debug_view"), False),
        }
    if scope == SCOPE_REPLY:
        persona = settings._migrate_persona(raw)
        note = settings._migrate_context_note(raw)
        if _looks_like_secret_value(persona):
            raise ConfigTransferError("人设文本疑似包含密钥，已阻止导出/导入。")
        if _looks_like_secret_value(note):
            raise ConfigTransferError("场景备注疑似包含密钥，已阻止导出/导入。")
        return {
            "persona": persona,
            "context_note": note,
            "context": settings._clamp_context(raw.get("context", settings._DEFAULT_CONTEXT)),
            "auto_learn": _bool_value(raw.get("auto_learn"), False),
            "memory_enabled": _bool_value(raw.get("memory_enabled"), settings._DEFAULT_MEMORY),
            "semantic_enabled": _bool_value(raw.get("semantic_enabled"), True),
            "backfill_pages": _clamp_int(raw.get("backfill_pages"), 1, 100, 20),
            "archive_limit": _clamp_int(raw.get("archive_limit"), 100, 5000, 1000),
            "summary_every": _clamp_int(raw.get("summary_every"), 10, 100, 20),
            "retrieval_top_k": _clamp_int(raw.get("retrieval_top_k"), 0, 8, 4),
        }
    if scope == SCOPE_MODELS:
        jev_p = str(raw.get("jev_provider") or "").strip()
        if jev_p not in JEV_PROVIDERS:
            jev_p = settings._DEFAULT_JEV
        draft_p = str(raw.get("draft_provider") or "").strip()
        if draft_p not in DRAFT_PROVIDERS:
            draft_p = settings._DEFAULT_DRAFT
        effort = str(raw.get("draft_effort") or "").strip()
        if effort not in settings.EFFORTS:
            effort = ""
        base_url = _check_url_no_secrets(str(raw.get("draft_base_url") or ""))
        jev_model = str(raw.get("jev_model") or "").strip()
        draft_model = str(raw.get("draft_model") or "").strip()
        emb_model = str(raw.get("embedding_model") or "").strip() or "baai/bge-m3"
        for field_name, val in (("jev_model", jev_model), ("draft_model", draft_model), ("embedding_model", emb_model)):
            if _looks_like_secret_value(val):
                raise ConfigTransferError(f"{field_name} 疑似包含密钥，已阻止导出/导入。")
        return {
            "jev_provider": jev_p,
            "jev_model": jev_model,
            "draft_provider": draft_p,
            "draft_model": draft_model,
            "draft_base_url": base_url,
            "thinking": _bool_value(raw.get("thinking"), False),
            "draft_effort": effort,
            "embedding_model": emb_model,
        }
    if scope == SCOPE_PROFILES:
        profiles = raw.get("profiles")
        if raw.get("version") != 1 or not isinstance(profiles, dict):
            raise ConfigTransferError("联系人画像配置格式无效。")
        cleaned = {}
        for uid, item in profiles.items():
            if not isinstance(uid, str) or not uid or not isinstance(item, dict):
                raise ConfigTransferError("联系人画像条目无效。")
            row = {}
            for k in ("app", "title", "member", "label"):
                v = item.get(k)
                if not isinstance(v, str):
                    raise ConfigTransferError(f"联系人画像缺少字符串字段：{k}")
                if _looks_like_secret_value(v):
                    raise ConfigTransferError("联系人画像疑似包含密钥，已阻止导出/导入。")
                row[k] = " ".join(v.split())
            for k, (_, limit) in PROFILE_FIELDS.items():
                v = item.get(k)
                if not isinstance(v, str) or len(v) > limit:
                    raise ConfigTransferError(f"联系人画像字段格式或长度无效：{k}")
                if _looks_like_secret_value(v):
                    raise ConfigTransferError("联系人画像疑似包含密钥，已阻止导出/导入。")
                row[k] = " ".join(v.split())
            cleaned[uid] = row
        return {"version": 1, "profiles": cleaned}
    if scope == SCOPE_STYLE_STATS:
        out = {}
        for kind, allow_auto in (("manual", False), ("automatic", True)):
            block = raw.get(kind)
            if block is None:
                continue
            if not isinstance(block, dict) or block.get("version") != 1 or not isinstance(block.get("groups"), dict):
                raise ConfigTransferError(f"风格统计块格式无效：{kind}")
            allowed = {"samples", "chars", "sentences", "emoji", "其他结尾", *ENDINGS, *PARTICLES}
            if allow_auto:
                allowed.update(("same", "edited", "different"))
            for key, group in block["groups"].items():
                if not re.fullmatch(r"[0-9a-f]{64}", str(key)) or not isinstance(group, dict):
                    raise ConfigTransferError("风格统计包含无效的对象散列标识。")
                for scene_name, stats in group.items():
                    if (
                        scene_name not in SCENES
                        or not isinstance(stats, dict)
                        or not set(stats) <= allowed
                        or not all(type(n) is int and 0 <= n <= 10**12 for n in stats.values())
                        or "emoji" not in stats
                        or not all(stats.get(k) for k in ("samples", "chars", "sentences"))
                    ):
                        raise ConfigTransferError("风格统计计数格式无效。")
                    count = stats["samples"]
                    if (
                        not count <= stats["sentences"] <= stats["chars"] <= 500 * count
                        or stats["emoji"] > count
                        or sum(stats.get(k, 0) for k in (*ENDINGS, "其他结尾")) != count
                        or sum(stats.get(k, 0) for k in PARTICLES) > count
                    ):
                        raise ConfigTransferError("风格统计与样例数不符。")
            out[kind] = {"version": 1, "groups": block["groups"]}
        return out
    raise ConfigTransferError(f"未知配置范围：{scope}")


def build_export_bundle(
    *,
    scopes=None,
    root_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict:
    """从指定目录组装可导出的配置包（严格排除密钥、样本与聊天正文）。"""
    chosen = _normalize_scopes(scopes)
    root = Path(root_dir) if root_dir is not None else Path(settings.root_dir())
    cfg_path = Path(config_path) if config_path is not None else (root / "config.json")
    d_dir = Path(data_dir) if data_dir is not None else (root / "data")

    raw_cfg = _read_config_dict(cfg_path)
    payload: dict = {}

    for scope in chosen:
        if scope in (SCOPE_GENERAL, SCOPE_REPLY, SCOPE_MODELS):
            payload[scope] = _sanitize_scope_payload(scope, raw_cfg)
        elif scope == SCOPE_PROFILES:
            entries = Profiles(d_dir).entries()
            payload[scope] = _sanitize_scope_payload(scope, {"version": 1, "profiles": entries})
        elif scope == SCOPE_STYLE_STATS:
            stats_block = {}
            manual = Preferences(d_dir)._read()
            if manual:
                stats_block["manual"] = {"version": 1, "groups": manual}
            auto = AutoPreferences(d_dir)._read()
            if auto:
                stats_block["automatic"] = {"version": 1, "groups": auto}
            payload[scope] = _sanitize_scope_payload(scope, stats_block)

    # 二次防线：对即将写出的 payload 做全树敏感内容扫描
    issues = _scan_forbidden(payload, allow_numeric_samples=(SCOPE_STYLE_STATS in chosen))
    if issues:
        raise ConfigTransferError("导出拦截：" + "；".join(issues[:3]))

    bundle = {
        "format": BUNDLE_FORMAT,
        "format_version": FORMAT_VERSION,
        "config_schema": settings._SCHEMA,
        "app_version": VERSION,
        "exported_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "compatibility": {
            "min_app_version": MIN_APP_VERSION,
            "archive_backup_compatible": True,
            "archive_encryption_hook": "issue-18-external",
            "excluded_by_policy": list(EXCLUDED_BY_POLICY),
        },
        "scopes": chosen,
        "payload": payload,
        "sha256": _canonical_digest(FORMAT_VERSION, chosen, payload),
    }
    return bundle


def export_config(
    dest_path: str | Path,
    *,
    scopes=None,
    root_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict:
    """导出可选范围的配置到目标 JSON 文件（原子写入）。"""
    bundle = build_export_bundle(
        scopes=scopes,
        root_dir=root_dir,
        config_path=config_path,
        data_dir=data_dir,
    )
    dest = Path(dest_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".eqcfg.", suffix=".tmp", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(bundle, f, ensure_ascii=False, indent=2)
            f.flush()
        os.replace(tmp_name, dest)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass
    return {
        "path": str(dest),
        "format": BUNDLE_FORMAT,
        "format_version": FORMAT_VERSION,
        "scopes": list(bundle["scopes"]),
        "sha256": bundle["sha256"],
        "excluded_by_policy": list(EXCLUDED_BY_POLICY),
    }


def _parse_and_validate_source(src_path: str | Path, requested_scopes=None) -> dict:
    """解析并校验导入文件：支持 eqreply.config v1 包，也向后兼容旧版 config.json (v1/v2)。"""
    raw = _load_json_safe(Path(src_path))
    if not raw:
        raise ConfigTransferError("导入文件为空。")

    # Case A: 标准 eqreply.config 导入包
    if raw.get("format") == BUNDLE_FORMAT:
        ver = raw.get("format_version")
        if type(ver) is not int or ver < 1 or ver > FORMAT_VERSION:
            raise ConfigTransferError(f"不支持的配置导出格式版本：{ver}（当前支持 ≤ {FORMAT_VERSION}）。")
        raw_scopes = raw.get("scopes")
        payload = raw.get("payload")
        if not isinstance(raw_scopes, list) or not isinstance(payload, dict):
            raise ConfigTransferError("配置包结构损坏：缺少 scopes 或 payload。")
        available_scopes = _normalize_scopes(raw_scopes)
        if set(payload.keys()) != set(available_scopes):
            raise ConfigTransferError("配置包范围与内容不一致。")
        digest = raw.get("sha256")
        if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", digest):
            raise ConfigTransferError("配置包缺少有效的 sha256 校验值。")
        expected = _canonical_digest(ver, available_scopes, payload)
        if digest.lower() != expected:
            raise ConfigTransferError("配置包完整性校验失败（sha256 不匹配），文件可能已损坏或被篡改。")
        issues = _scan_forbidden(payload, allow_numeric_samples=(SCOPE_STYLE_STATS in available_scopes))
        if issues:
            raise ConfigTransferError("导入拒绝：" + "；".join(issues[:3]))
        selected = available_scopes if requested_scopes is None else [
            s for s in _normalize_scopes(requested_scopes) if s in available_scopes
        ]
        if not selected:
            raise ConfigTransferError("导入文件中不包含所选范围。")
        sanitized = {s: _sanitize_scope_payload(s, payload[s]) for s in selected}
        return {
            "source_kind": BUNDLE_FORMAT,
            "format_version": ver,
            "app_version": str(raw.get("app_version") or ""),
            "available_scopes": available_scopes,
            "selected_scopes": selected,
            "payload": sanitized,
            "legacy_migrated": False,
            "compatibility": raw.get("compatibility") or {},
        }

    # Case B: 向后兼容直接导入旧版 config.json（v1/v2），同样强制拦截密钥与聊天正文
    if "format" in raw:
        raise ConfigTransferError(f"无法识别的配置文件格式：{raw.get('format')}")
    issues = _scan_forbidden(raw, allow_numeric_samples=False)
    if issues:
        raise ConfigTransferError("旧配置导入拒绝：" + "；".join(issues[:3]))
    legacy_scopes = list(DEFAULT_SCOPES)
    selected = legacy_scopes if requested_scopes is None else [
        s for s in _normalize_scopes(requested_scopes) if s in legacy_scopes
    ]
    if not selected:
        raise ConfigTransferError("旧版 config.json 仅支持导入 general / reply / models 范围。")
    sanitized = {s: _sanitize_scope_payload(s, raw) for s in selected}
    legacy_migrated = (
        raw.get("schema") != settings._SCHEMA or "relationship" in raw or "style" in raw
    )
    return {
        "source_kind": "legacy_config_json",
        "format_version": 0,
        "app_version": "",
        "available_scopes": legacy_scopes,
        "selected_scopes": selected,
        "payload": sanitized,
        "legacy_migrated": legacy_migrated,
        "compatibility": {"excluded_by_policy": list(EXCLUDED_BY_POLICY)},
    }


def preview_import(src_path: str | Path, *, scopes=None) -> dict:
    """只读预检导入文件，返回将生效的范围、字段摘要与兼容状态。"""
    parsed = _parse_and_validate_source(src_path, requested_scopes=scopes)
    counts = {}
    for s, block in parsed["payload"].items():
        if s == SCOPE_PROFILES:
            counts[s] = len(block.get("profiles", {}))
        elif s == SCOPE_STYLE_STATS:
            counts[s] = sum(len((block.get(k) or {}).get("groups", {})) for k in ("manual", "automatic"))
        else:
            counts[s] = len(block)
    return {
        "source_kind": parsed["source_kind"],
        "format_version": parsed["format_version"],
        "available_scopes": parsed["available_scopes"],
        "selected_scopes": parsed["selected_scopes"],
        "legacy_migrated": parsed["legacy_migrated"],
        "item_counts": counts,
        "excluded_by_policy": list(EXCLUDED_BY_POLICY),
    }


def _atomic_write_json(path: Path, data: dict) -> None:
    write_json(path, data)


def import_config(
    src_path: str | Path,
    *,
    scopes=None,
    root_dir: str | Path | None = None,
    config_path: str | Path | None = None,
    data_dir: str | Path | None = None,
) -> dict:
    """按选定范围安全导入配置。

    - 导入前自动备份当前 config.json 与涉及的可选数据文件到 data/.config_backups/<ts>/；
    - 绝不修改环境变量/注册表密钥、聊天存档(data/archive)和向量缓存(data/embeddings)；
    - 任意写入失败时自动回滚到导入前完整状态。
    """
    parsed = _parse_and_validate_source(src_path, requested_scopes=scopes)
    selected = parsed["selected_scopes"]
    payload = parsed["payload"]

    root = Path(root_dir) if root_dir is not None else Path(settings.root_dir())
    cfg_path = Path(config_path) if config_path is not None else (root / "config.json")
    d_dir = Path(data_dir) if data_dir is not None else (root / "data")

    # 准备即将修改的目标文件清单，用于快照备份与失败自动回滚
    touched_files: list[Path] = []
    will_write_config = any(s in (SCOPE_GENERAL, SCOPE_REPLY, SCOPE_MODELS) for s in selected)
    if will_write_config:
        touched_files.append(cfg_path)
    if SCOPE_PROFILES in selected:
        touched_files.append(d_dir / "contact_profiles.json")
    if SCOPE_STYLE_STATS in selected:
        touched_files.append(d_dir / "reply_preferences.json")
        touched_files.append(d_dir / "automatic_style.json")

    # 读取当前配置并合并目标 scope（未选中的 scope 保留原值，缺失项补安全默认值）
    current_raw = _read_config_dict(cfg_path) if cfg_path.exists() else {}
    merged_cfg = {"schema": settings._SCHEMA}
    for s in (SCOPE_GENERAL, SCOPE_REPLY, SCOPE_MODELS):
        base_scope = _sanitize_scope_payload(s, current_raw)
        if s in payload:
            base_scope.update(payload[s])
        merged_cfg.update(base_scope)

    # 先创建导入前快照（仅备份即将改动的文件，不动 archive/embeddings）
    backup_dir = d_dir / ".config_backups" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    snapshots: dict[Path, bytes | None] = {}
    backup_dir.mkdir(parents=True, exist_ok=True)
    for target in touched_files:
        if target.exists():
            raw_bytes = target.read_bytes()
            snapshots[target] = raw_bytes
            (backup_dir / target.name).write_bytes(raw_bytes)
        else:
            snapshots[target] = None

    # 事务性写入：任一文件写入失败即完整回滚所有已写目标
    try:
        if will_write_config:
            # 若原 config.json 是旧 v1，也保留 config.json.bak-v1（与 settings.save 行为一致）
            v1_bak = Path(str(cfg_path) + ".bak-v1")
            if (
                cfg_path.exists()
                and not v1_bak.exists()
                and (current_raw.get("schema") != settings._SCHEMA
                     or "relationship" in current_raw or "style" in current_raw)
            ):
                shutil.copyfile(cfg_path, v1_bak)
            _atomic_write_json(cfg_path, merged_cfg)
        if SCOPE_PROFILES in selected:
            prof_block = payload[SCOPE_PROFILES]
            prof_path = d_dir / "contact_profiles.json"
            if prof_block.get("profiles"):
                _atomic_write_json(prof_path, prof_block)
            else:
                prof_path.unlink(missing_ok=True)
        if SCOPE_STYLE_STATS in selected:
            stats_block = payload[SCOPE_STYLE_STATS]
            for kind, fname in (("manual", "reply_preferences.json"), ("automatic", "automatic_style.json")):
                target = d_dir / fname
                part = stats_block.get(kind)
                if part and part.get("groups"):
                    _atomic_write_json(target, part)
                else:
                    target.unlink(missing_ok=True)
    except Exception as exc:
        for target, before in snapshots.items():
            try:
                if before is None:
                    target.unlink(missing_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    fd, tmp_name = tempfile.mkstemp(prefix=".rollback.", suffix=".tmp", dir=str(target.parent))
                    try:
                        with os.fdopen(fd, "wb") as f:
                            f.write(before)
                            f.flush()
                        os.replace(tmp_name, target)
                    finally:
                        if os.path.exists(tmp_name):
                            os.remove(tmp_name)
            except OSError:
                pass
        raise ConfigTransferError(f"导入写入失败，已自动回滚到导入前状态：{type(exc).__name__}") from exc

    return {
        "source_kind": parsed["source_kind"],
        "applied_scopes": selected,
        "legacy_migrated": parsed["legacy_migrated"],
        "backup_dir": str(backup_dir),
        "secrets_modified": False,
        "archive_modified": False,
    }


def _main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="EQReply 可选范围配置导出/导入工具（不含密钥与聊天正文）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_exp = sub.add_parser("export", help="导出配置到 JSON 文件")
    p_exp.add_argument("dest", help="目标 JSON 文件路径")
    p_exp.add_argument("--scopes", nargs="+", choices=ALL_SCOPES, default=list(DEFAULT_SCOPES))
    p_exp.add_argument("--root", default=None, help="安装/项目根目录（默认当前程序目录）")

    p_imp = sub.add_parser("import", help="从 JSON 文件安全导入配置")
    p_imp.add_argument("src", help="来源 JSON 文件路径")
    p_imp.add_argument("--scopes", nargs="+", choices=ALL_SCOPES, default=None)
    p_imp.add_argument("--root", default=None, help="安装/项目根目录（默认当前程序目录）")
    p_imp.add_argument("--dry-run", action="store_true", help="仅预检，不写入")

    args = parser.parse_args(argv)
    if args.cmd == "export":
        res = export_config(args.dest, scopes=args.scopes, root_dir=args.root)
    elif args.dry_run:
        res = preview_import(args.src, scopes=args.scopes)
    else:
        res = import_config(args.src, scopes=args.scopes, root_dir=args.root)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
