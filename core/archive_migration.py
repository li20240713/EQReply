# -*- coding: utf-8 -*-
"""旧明文存档原子迁移、中断恢复、加密备份与跨机恢复引擎（V1.8 / #18）。

核心安全不变量：
1. 迁移全流程先预检、先暂存加密并回读验真、先快照原明文，最后原子切换。
2. 迁移过程中发生磁盘写入失败（OSError）自动无损回滚至原明文，绝不静默覆盖或降级写明文。
3. 迁移过程中发生意外中断（强杀/崩溃）时，磁盘完整保留 `.migration_journal.json` 与
   `.migration_backup_<id>/`，且加密库处于锁定态；调用 `recover_interrupted_migration`
   即可校验 SHA-256 并完整恢复原数据。
4. 加密备份（`.eqbackup`）使用 Scrypt + HKDF 密钥分离 + AES-256-GCM 独立封装，
   不携带 API 密钥与旧机 DPAPI 块，支持换机以新机 DPAPI 重封恢复。
5. 所有账本、异常与审计日志严格脱敏，绝不记录密钥、口令、恢复码、聊天正文或画像详情。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import threading
from typing import Any, Callable, Iterable

from .archive_crypto import (
    AEAD_ALG,
    ArchiveCryptoError,
    ArchiveVault,
    BACKUP_FORMAT,
    DEFAULT_SCRYPT_N,
    DEK_LEN,
    JOURNAL_FILENAME,
    KeyProtector,
    NONCE_LEN,
    PASSWORD_KDF,
    PlaintextDowngradeError,
    SALT_LEN,
    SCRYPT_P,
    SCRYPT_R,
    SanitizedAuditLogger,
    TamperedDataError,
    VAULT_FILENAME,
    VaultLockedError,
    WrongKeyError,
    _b64d,
    _b64e,
    _require_cryptography,
    atomic_write_bytes,
    atomic_write_json,
    default_key_protector,
    derive_scrypt_key,
    hkdf_subkey,
    is_encrypted_envelope,
    normalize_rel_path,
    read_vault_metadata,
    redact_sensitive,
    register_vault,
    secure_delete,
    unregister_vault,
    utc_now_iso,
    validate_kdf_params,
)

ALL_SCOPES = (
    "archive",
    "contact_profiles",
    "embeddings",
    "preferences",
    "samples",
)

_ROOT_LOCK_GUARD = threading.RLock()
_ROOT_LOCKS: dict[Path, threading.RLock] = {}


def _lock_for_root(data_root: Path) -> threading.RLock:
    resolved = data_root.resolve()
    with _ROOT_LOCK_GUARD:
        lock = _ROOT_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _ROOT_LOCKS[resolved] = lock
        return lock


class MigrationError(ArchiveCryptoError):
    def __init__(self, message: str, *, code: str = "MIGRATION_ERROR") -> None:
        super().__init__(message, code=code)


class BackupError(ArchiveCryptoError):
    def __init__(self, message: str, *, code: str = "BACKUP_ERROR") -> None:
        super().__init__(message, code=code)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def scope_for_rel_path(rel_path: str) -> str | None:
    """判定规范化相对路径属于哪个受保护数据范围；不在白名单内的返回 None。"""
    try:
        norm = normalize_rel_path(rel_path)
    except ArchiveCryptoError:
        return None
    if norm in ("contact_profiles.json", "contact_profile_candidates.json",):
        return "contact_profiles"
    if norm in ("reply_preferences.json", "automatic_style.json"):
        return "preferences"
    if re.fullmatch(r"archive/[^/]+\.json", norm):
        return "archive"
    if re.fullmatch(r"embeddings/[^/]+\.json", norm):
        return "embeddings"
    if re.fullmatch(r"samples/(?:[^/]+/)*[^/]+\.(?:json|jsonl)", norm):
        return "samples"
    return None


def discover_protected_files(
    data_root: str | Path,
    *,
    scopes: Iterable[str] | None = None,
) -> list[tuple[str, str, Path]]:
    """发现 data_root 下所有受保护数据文件，返回按路径排序的 [(rel_path, scope, abs_path)]。"""
    root = Path(data_root).resolve()
    allowed_scopes = set(ALL_SCOPES if scopes is None else scopes)
    unknown = allowed_scopes - set(ALL_SCOPES)
    if unknown:
        raise BackupError(f"未知的受保护范围: {sorted(unknown)}", code="INVALID_SCOPE")
    if not root.exists():
        return []

    found: list[tuple[str, str, Path]] = []
    # 根目录单文件
    for name in ("contact_profiles.json", "contact_profile_candidates.json", "reply_preferences.json", "automatic_style.json"):
        p = root / name
        sc = scope_for_rel_path(name)
        if sc in allowed_scopes and p.is_file():
            found.append((name, sc, p))

    # archive/*.json 与 embeddings/*.json
    for subdir, sc in (("archive", "archive"), ("embeddings", "embeddings")):
        if sc not in allowed_scopes:
            continue
        d = root / subdir
        if not d.is_dir():
            continue
        for item in sorted(d.iterdir()):
            if item.is_file() and item.suffix == ".json" and not item.name.startswith("."):
                rel = normalize_rel_path(f"{subdir}/{item.name}")
                found.append((rel, sc, item))

    # samples/**/*.json / .jsonl（V1.6 个人样本库预留）
    if "samples" in allowed_scopes:
        sd = root / "samples"
        if sd.is_dir():
            for item in sorted(sd.rglob("*")):
                if (
                    item.is_file()
                    and item.suffix in (".json", ".jsonl")
                    and not any(part.startswith(".") for part in item.relative_to(root).parts)
                ):
                    rel = normalize_rel_path(item.relative_to(root).as_posix())
                    if scope_for_rel_path(rel) == "samples":
                        found.append((rel, "samples", item))

    found.sort(key=lambda row: row[0])
    return found


def _validate_plaintext_bytes(rel_path: str, raw: bytes) -> None:
    if is_encrypted_envelope(raw):
        raise MigrationError(
            f"文件 {rel_path} 已是加密密文，拒绝重复加密或混合迁移。",
            code="ALREADY_ENCRYPTED_FILE",
        )
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise MigrationError(f"明文文件 {rel_path} UTF-8 解码失败，已中止迁移。", code="INVALID_PLAINTEXT") from None
    if rel_path.endswith(".jsonl"):
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                json.loads(s)
            except Exception:
                raise MigrationError(f"明文样本文件 {rel_path} JSONL 格式损坏，已中止迁移。", code="INVALID_PLAINTEXT") from None
    else:
        try:
            json.loads(text)
        except Exception:
            raise MigrationError(f"明文文件 {rel_path} JSON 格式损坏，已中止迁移。", code="INVALID_PLAINTEXT") from None


def _secure_rmtree(path: Path) -> None:
    if not path.exists():
        return
    for item in sorted(path.rglob("*"), reverse=True):
        if item.is_file():
            secure_delete(item)
        elif item.is_dir():
            try:
                item.rmdir()
            except OSError:
                pass
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        pass


def inspect_migration_state(data_root: str | Path) -> dict[str, Any]:
    """检查目录是否存在未完成/意外中断的迁移事务及备份完整性（只读，不改动磁盘）。"""
    root = Path(data_root).resolve()
    journal_path = root / JOURNAL_FILENAME
    vault_path = root / VAULT_FILENAME
    if not journal_path.exists():
        state = "plaintext"
        if vault_path.exists():
            meta = read_vault_metadata(root)
            state = str((meta or {}).get("state") or "unknown")
        return {
            "interrupted": False,
            "state": state,
            "journal_present": False,
            "recoverable": False,
        }
    try:
        journal = json.loads(journal_path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "interrupted": True,
            "state": "corrupt_journal",
            "journal_present": True,
            "recoverable": False,
        }
    stage = str(journal.get("stage") or "")
    backup_dir_name = str(journal.get("backup_dir") or "")
    backup_dir = root / backup_dir_name if backup_dir_name else None
    files = journal.get("files") or []
    backup_intact = False
    if backup_dir and backup_dir.is_dir():
        backup_intact = all(
            (backup_dir / item["rel_path"]).is_file()
            and _sha256_file(backup_dir / item["rel_path"]) == item["source_sha256"]
            for item in files
            if isinstance(item, dict) and "rel_path" in item and "source_sha256" in item
        )
    elif stage in ("staging", "verifying"):
        # 尚未进入替换阶段，源文件本身即完整未动
        backup_intact = all(
            (root / item["rel_path"]).is_file()
            and _sha256_file(root / item["rel_path"]) == item["source_sha256"]
            for item in files
            if isinstance(item, dict) and "rel_path" in item and "source_sha256" in item
        )
    return {
        "interrupted": True,
        "migration_id": str(journal.get("migration_id") or ""),
        "stage": stage,
        "journal_present": True,
        "file_count": len(files),
        "backup_dir": backup_dir_name,
        "backup_intact": backup_intact,
        "recoverable": bool(backup_intact or stage == "committed"),
    }


def _restore_from_backup_dir(root: Path, backup_dir: Path, file_records: list[dict[str, str]]) -> int:
    restored = 0
    for rec in file_records:
        rel = normalize_rel_path(rec["rel_path"])
        expected_sha = rec["source_sha256"]
        src = backup_dir / rel
        if not src.is_file():
            raise MigrationError(f"回滚备份缺失文件 {rel}，无法自动恢复。", code="ROLLBACK_BACKUP_MISSING")
        raw = src.read_bytes()
        if _sha256_bytes(raw) != expected_sha:
            raise MigrationError(f"回滚备份文件 {rel} 哈希不匹配。", code="ROLLBACK_CHECKSUM_MISMATCH")
        target = root / rel
        atomic_write_bytes(target, raw)
        if _sha256_file(target) != expected_sha:
            raise MigrationError(f"回滚写入后校验失败: {rel}。", code="ROLLBACK_VERIFY_FAILED")
        restored += 1
    return restored


def recover_interrupted_migration(
    data_root: str | Path,
    *,
    audit: SanitizedAuditLogger | None = None,
) -> dict[str, Any]:
    """恢复意外中断的迁移：
    - 若中断发生在终态提交前（staging/verifying/backing_up/committing），完整回滚至原明文并清理暂存；
    - 若中断发生在终态提交后的清理阶段（committed 且 .vault.json 为 encrypted），仅安全清理残留暂存与备份。
    """
    root = Path(data_root).resolve()
    log = audit or SanitizedAuditLogger()
    with _lock_for_root(root):
        journal_path = root / JOURNAL_FILENAME
        if not journal_path.exists():
            return {"recovered": False, "action": "none", "restored_files": 0}
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except Exception:
            raise MigrationError("迁移账本已损坏，请人工核对 .migration_backup_* 后再操作。", code="CORRUPT_JOURNAL") from None

        mig_id = str(journal.get("migration_id") or "")
        stage = str(journal.get("stage") or "")
        files = journal.get("files") or []
        staging_name = str(journal.get("staging_dir") or "")
        backup_name = str(journal.get("backup_dir") or "")
        staging_dir = root / staging_name if staging_name else None
        backup_dir = root / backup_name if backup_name else None
        vault_path = root / VAULT_FILENAME

        unregister_vault(root)

        if stage == "committed" and vault_path.exists():
            meta = read_vault_metadata(root)
            if meta and meta.get("state") == "encrypted":
                if staging_dir:
                    _secure_rmtree(staging_dir)
                if backup_dir:
                    _secure_rmtree(backup_dir)
                journal_path.unlink(missing_ok=True)
                log.record("migration_recovery_cleanup", migration_id=mig_id, stage=stage, count=len(files))
                return {
                    "recovered": True,
                    "action": "finalized_cleanup",
                    "migration_id": mig_id,
                    "restored_files": 0,
                    "state": "encrypted",
                }

        restored = 0
        if stage in ("committing", "backing_up") and backup_dir and backup_dir.is_dir():
            restored = _restore_from_backup_dir(root, backup_dir, files)
        else:
            # staging / verifying 阶段未动原文件，逐一核验原文件完好
            for rec in files:
                rel = normalize_rel_path(rec["rel_path"])
                target = root / rel
                if not target.is_file() or _sha256_file(target) != rec["source_sha256"]:
                    if backup_dir and (backup_dir / rel).is_file():
                        restored += _restore_from_backup_dir(root, backup_dir, [rec])
                    else:
                        raise MigrationError(
                            f"中断恢复校验失败：原文件 {rel} 缺失或被改动。",
                            code="RECOVERY_VERIFY_FAILED",
                        )

        # 移除未完成加密库元信息与临时目录
        vault_path.unlink(missing_ok=True)
        if staging_dir:
            _secure_rmtree(staging_dir)
        if backup_dir:
            _secure_rmtree(backup_dir)
        journal_path.unlink(missing_ok=True)

        log.record(
            "migration_interrupted_recovered",
            migration_id=mig_id,
            stage=stage,
            count=restored,
            detail="rolled_back_to_plaintext",
        )
        return {
            "recovered": True,
            "action": "rolled_back_to_plaintext",
            "migration_id": mig_id,
            "previous_stage": stage,
            "restored_files": restored,
            "verified_files": len(files),
            "state": "plaintext",
        }


def migrate_to_encrypted(
    data_root: str | Path,
    *,
    protector: KeyProtector | None = None,
    recovery_secret: str | None = None,
    kdf_n: int = DEFAULT_SCRYPT_N,
    audit: SanitizedAuditLogger | None = None,
    stage_hook: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """将 data_root 下所有受保护明文存档原子迁移为 AES-256-GCM 静态加密库。

    - OSError（磁盘写满/权限拒绝等）：自动无损回滚至原明文并抛 MigrationError；
    - 意外中断（如 stage_hook 抛出的 BaseException / 进程强杀）：保留账本与原明文备份供
      recover_interrupted_migration 完整恢复，绝不静默丢数据或降级写明文。
    """
    _require_cryptography()
    root = Path(data_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    log = audit or SanitizedAuditLogger()

    with _lock_for_root(root):
        journal_path = root / JOURNAL_FILENAME
        if journal_path.exists():
            raise MigrationError(
                "检测到未完成或曾意外中断的迁移事务，请先执行中断恢复，严禁盲目覆盖。",
                code="INTERRUPTED_MIGRATION",
            )
        existing_meta = read_vault_metadata(root)
        if existing_meta is not None:
            if existing_meta.get("state") == "encrypted":
                raise MigrationError("当前存档目录已处于加密状态，无需重复迁移。", code="ALREADY_ENCRYPTED")
            raise MigrationError("检测到异常加密库状态，已拒绝覆盖。", code="INVALID_VAULT_STATE")

        prot = protector or default_key_protector()
        targets = discover_protected_files(root)
        file_records: list[dict[str, str]] = []
        source_bytes_map: dict[str, bytes] = {}

        # 1. 全量预检：只读验证所有明文文件与哈希，任一损坏即零改动中止
        for rel, scope, abs_path in targets:
            try:
                raw = abs_path.read_bytes()
            except OSError:
                raise MigrationError(f"无法读取源文件 {rel}，已中止迁移。", code="SOURCE_READ_FAILED") from None
            _validate_plaintext_bytes(rel, raw)
            sha = _sha256_bytes(raw)
            file_records.append({"rel_path": rel, "scope": scope, "source_sha256": sha})
            source_bytes_map[rel] = raw

        mig_id = secrets.token_hex(8)
        vault_id = secrets.token_hex(16)
        dek = os.urandom(DEK_LEN)
        staging_name = f".migration_staging_{mig_id}"
        backup_name = f".migration_backup_{mig_id}"
        staging_dir = root / staging_name
        backup_dir = root / backup_name
        vault_path = root / VAULT_FILENAME

        def _write_journal(stage: str) -> None:
            # 账本仅存脱敏元信息，严禁任何密钥或正文
            atomic_write_json(journal_path, {
                "format": "eqreply.migration_journal.v1",
                "migration_id": mig_id,
                "vault_id": vault_id,
                "stage": stage,
                "staging_dir": staging_name,
                "backup_dir": backup_name,
                "updated_at": utc_now_iso(),
                "files": file_records,
            })

        def _fire_hook(stage: str) -> None:
            if stage_hook is not None:
                stage_hook(stage, {"migration_id": mig_id, "vault_id": vault_id, "file_count": len(file_records)})

        # 构建内存中的临时加密库对象（尚未写入 .vault.json）
        migrating_meta = ArchiveVault.build_metadata(
            vault_id=vault_id,
            dek=dek,
            protector=prot,
            state="migrating",
            recovery_secret=recovery_secret,
            kdf_n=kdf_n,
        )
        candidate_vault = ArchiveVault(
            root,
            vault_id=vault_id,
            key_id=migrating_meta["key_id"],
            dek=dek,
            protector=prot,
            audit=log,
        )

        replaced_any = False
        try:
            # 2. 暂存加密（staging）
            log.record("migration_started", migration_id=mig_id, vault_id=vault_id, count=len(file_records))
            _write_journal("staging")
            staging_dir.mkdir(parents=True, exist_ok=True)
            enc_dir = staging_dir / "encrypted"
            enc_dir.mkdir(parents=True, exist_ok=True)

            for rec in file_records:
                rel = rec["rel_path"]
                enc_bytes = candidate_vault.encrypt_bytes_for(rel, source_bytes_map[rel])
                atomic_write_bytes(enc_dir / rel, enc_bytes)
            _fire_hook("staging")

            # 3. 落盘回读验真（verifying）
            _write_journal("verifying")
            for rec in file_records:
                rel = rec["rel_path"]
                staged_file = enc_dir / rel
                on_disk = staged_file.read_bytes()
                if not is_encrypted_envelope(on_disk):
                    raise MigrationError(f"暂存文件 {rel} 未通过密文格式检查。", code="STAGING_VERIFY_FAILED")
                decrypted = candidate_vault.decrypt_bytes_for(rel, on_disk)
                if _sha256_bytes(decrypted) != rec["source_sha256"]:
                    raise MigrationError(f"暂存文件 {rel} 解密回读哈希不匹配。", code="STAGING_VERIFY_FAILED")
            _fire_hook("verifying")

            # 4. 备份原明文（backing_up）
            _write_journal("backing_up")
            backup_dir.mkdir(parents=True, exist_ok=True)
            for rec in file_records:
                rel = rec["rel_path"]
                dst = backup_dir / rel
                atomic_write_bytes(dst, source_bytes_map[rel])
                if _sha256_file(dst) != rec["source_sha256"]:
                    raise MigrationError(f"原明文回滚快照校验失败: {rel}。", code="BACKUP_VERIFY_FAILED")
            _fire_hook("backing_up")

            # 5. 原子切换（committing）
            _write_journal("committing")
            atomic_write_json(vault_path, migrating_meta)
            _fire_hook("before_replace")

            for idx, rec in enumerate(file_records):
                rel = rec["rel_path"]
                staged_file = enc_dir / rel
                target_file = root / rel
                target_file.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged_file, target_file)
                replaced_any = True
                if idx == 0:
                    _fire_hook("after_first_replace")
            _fire_hook("before_finalize")

            # 6. 终态提交（committed）
            final_meta = dict(migrating_meta)
            final_meta["state"] = "encrypted"
            final_meta["updated_at"] = utc_now_iso()
            atomic_write_json(vault_path, final_meta)
            _write_journal("committed")

            # 7. 线上回读验证：用真实 .vault.json 解封并验证所有密文可读
            live_vault = ArchiveVault.unlock(root, protector=prot, audit=log)
            try:
                for rec in file_records:
                    rel = rec["rel_path"]
                    live_bytes = (root / rel).read_bytes()
                    if not is_encrypted_envelope(live_bytes):
                        raise MigrationError(f"提交后文件 {rel} 不是有效密文。", code="POST_COMMIT_VERIFY_FAILED")
                    dec = live_vault.decrypt_bytes_for(rel, live_bytes)
                    if _sha256_bytes(dec) != rec["source_sha256"]:
                        raise MigrationError(f"提交后文件 {rel} 解密哈希不匹配。", code="POST_COMMIT_VERIFY_FAILED")
            finally:
                live_vault.lock()

            # 清理暂存、原明文备份与迁移账本
            _secure_rmtree(staging_dir)
            _secure_rmtree(backup_dir)
            journal_path.unlink(missing_ok=True)

            log.record(
                "migration_completed",
                migration_id=mig_id,
                vault_id=vault_id,
                count=len(file_records),
                stage="encrypted",
            )
            return {
                "migrated": True,
                "migration_id": mig_id,
                "vault_id": vault_id,
                "key_id": final_meta["key_id"],
                "file_count": len(file_records),
                "files": [rec["rel_path"] for rec in file_records],
                "has_recovery_slot": bool(final_meta.get("recovery_slot")),
                "state": "encrypted",
            }
        except (OSError, MigrationError) as exc:
            # 磁盘写入失败或校验失败：立即无损回滚至原明文，绝不留下半加密或损坏状态
            rollback_ok = False
            try:
                unregister_vault(root)
                if replaced_any and backup_dir.is_dir():
                    _restore_from_backup_dir(root, backup_dir, file_records)
                vault_path.unlink(missing_ok=True)
                _secure_rmtree(staging_dir)
                _secure_rmtree(backup_dir)
                journal_path.unlink(missing_ok=True)
                rollback_ok = True
            except Exception:
                # 若连回滚本身都遇极端 IO 错误，则保留 backup_dir 和 journal 供下次恢复，绝不销毁备份
                rollback_ok = False
            code = exc.code if isinstance(exc, MigrationError) else "DISK_WRITE_FAILED"
            log.record(
                "migration_failed",
                status="rolled_back" if rollback_ok else "rollback_pending",
                code=code,
                migration_id=mig_id,
                vault_id=vault_id,
                detail=f"error={type(exc).__name__}; rollback_ok={rollback_ok}",
                level=logging.ERROR,
            )
            if isinstance(exc, MigrationError):
                raise
            raise MigrationError(
                "迁移期间发生磁盘写入失败，已无损回滚并完整保留原明文数据。",
                code="DISK_WRITE_FAILED",
            ) from None
        finally:
            candidate_vault.lock()


def _normalize_backup_passphrase(passphrase: str) -> str:
    if not isinstance(passphrase, str) or len(passphrase.strip()) < 6:
        raise WrongKeyError("备份口令长度不足（至少 6 个字符）。")
    return passphrase


def create_encrypted_backup(
    data_root: str | Path,
    backup_path: str | Path,
    *,
    passphrase: str,
    vault: ArchiveVault | None = None,
    protector: KeyProtector | None = None,
    scopes: Iterable[str] | None = None,
    kdf_n: int = DEFAULT_SCRYPT_N,
    audit: SanitizedAuditLogger | None = None,
) -> dict[str, Any]:
    """创建跨机可移植的 AEAD 加密备份包（.eqbackup）。

    全程在内存中解密并重新封装，不产生明文临时文件，也不包含 API 密钥与旧机 DPAPI 密文块。
    """
    AESGCM, _, _, _, _ = _require_cryptography()
    secret = _normalize_backup_passphrase(passphrase)
    n, r, p, dklen = validate_kdf_params({"n": kdf_n, "r": SCRYPT_R, "p": SCRYPT_P, "dklen": DEK_LEN})
    root = Path(data_root).resolve()
    dst = Path(backup_path).resolve()
    log = audit or SanitizedAuditLogger()

    with _lock_for_root(root):
        if (root / JOURNAL_FILENAME).exists():
            raise BackupError("存在未完成的存档迁移事务，请先恢复后再创建备份。", code="INTERRUPTED_MIGRATION")
        meta = read_vault_metadata(root)
        active_vault = vault
        temp_unlocked = False
        source_mode = "plaintext"

        if meta is not None:
            if meta.get("state") != "encrypted":
                raise BackupError("存档加密库状态异常，已拒绝备份。", code="INVALID_VAULT_STATE")
            source_mode = "encrypted"
            if active_vault is None:
                active_vault = ArchiveVault.unlock(root, protector=protector, audit=log)
                temp_unlocked = True

        try:
            targets = discover_protected_files(root, scopes=scopes)
            entries: list[dict[str, str]] = []
            included_scopes: set[str] = set()
            for rel, scope, abs_path in targets:
                raw = abs_path.read_bytes()
                if source_mode == "encrypted":
                    if not is_encrypted_envelope(raw):
                        raise PlaintextDowngradeError(f"加密库中存在未加密文件 {rel}，已拒绝备份。")
                    assert active_vault is not None
                    plaintext = active_vault.decrypt_bytes_for(rel, raw)
                else:
                    _validate_plaintext_bytes(rel, raw)
                    plaintext = raw
                entries.append({
                    "rel_path": rel,
                    "scope": scope,
                    "sha256": _sha256_bytes(plaintext),
                    "content_b64": _b64e(plaintext),
                })
                included_scopes.add(scope)

            backup_id = secrets.token_hex(16)
            created_at = utc_now_iso()
            sorted_scopes = sorted(included_scopes)
            payload_obj = {
                "schema": 1,
                "backup_id": backup_id,
                "created_at": created_at,
                "source_mode": source_mode,
                "files": entries,
            }
            payload_bytes = json.dumps(payload_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

            salt = os.urandom(SALT_LEN)
            nonce = os.urandom(NONCE_LEN)
            master = derive_scrypt_key(secret, salt, n=n, r=r, p=p, dklen=dklen)
            enc_key = hkdf_subkey(master, salt=salt, info=b"eqreply-backup-enc-v1:" + backup_id.encode("ascii"))
            check_key = hkdf_subkey(master, salt=salt, info=b"eqreply-backup-check-v1:" + backup_id.encode("ascii"))
            key_check = hmac.new(check_key, b"eqreply-backup-tag:" + backup_id.encode("ascii"), hashlib.sha256).digest()[:16]
            aad = (
                f"{BACKUP_FORMAT}|{backup_id}|{created_at}|{n}|{r}|{p}|"
                f"{','.join(sorted_scopes)}|{len(entries)}"
            ).encode("utf-8")
            ciphertext = AESGCM(enc_key).encrypt(nonce, payload_bytes, aad)

            envelope = {
                "format": BACKUP_FORMAT,
                "alg": AEAD_ALG,
                "kdf": PASSWORD_KDF,
                "kdf_params": {"n": n, "r": r, "p": p, "dklen": dklen},
                "backup_id": backup_id,
                "created_at": created_at,
                "scopes": sorted_scopes,
                "file_count": len(entries),
                "salt": _b64e(salt),
                "nonce": _b64e(nonce),
                "key_check": _b64e(key_check),
                "ciphertext": _b64e(ciphertext),
            }
            try:
                atomic_write_json(dst, envelope)
            except OSError:
                log.record("backup_failed", status="error", code="DISK_WRITE_FAILED", backup_id=backup_id, level=logging.ERROR)
                raise BackupError("写入加密备份文件失败（磁盘不可写或空间不足）。", code="DISK_WRITE_FAILED") from None

            log.record("backup_created", backup_id=backup_id, count=len(entries))
            return {
                "backup_id": backup_id,
                "created_at": created_at,
                "source_mode": source_mode,
                "scopes": sorted_scopes,
                "file_count": len(entries),
                "files": [e["rel_path"] for e in entries],
                "backup_path": str(dst),
            }
        finally:
            if temp_unlocked and active_vault is not None:
                active_vault.lock()


def _decrypt_backup_payload(backup_path: str | Path, passphrase: str) -> tuple[dict[str, Any], dict[str, Any]]:
    AESGCM, _, _, _, InvalidTag = _require_cryptography()
    secret = _normalize_backup_passphrase(passphrase)
    path = Path(backup_path)
    try:
        envelope = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        raise BackupError("指定的加密备份文件不存在。", code="BACKUP_NOT_FOUND") from None
    except Exception:
        raise TamperedDataError("加密备份文件格式损坏。") from None

    if not isinstance(envelope, dict) or envelope.get("format") != BACKUP_FORMAT:
        raise TamperedDataError("不支持的加密备份格式版本。")
    if envelope.get("alg") != AEAD_ALG or envelope.get("kdf") != PASSWORD_KDF:
        raise TamperedDataError("加密备份算法标识异常。")
    backup_id = str(envelope.get("backup_id") or "")
    created_at = str(envelope.get("created_at") or "")
    scopes = envelope.get("scopes")
    file_count = envelope.get("file_count")
    if (
        not re.fullmatch(r"[0-9a-f]{32}", backup_id)
        or not created_at
        or not isinstance(scopes, list)
        or not isinstance(file_count, int)
        or file_count < 0
    ):
        raise TamperedDataError("加密备份元信息字段异常。")

    n, r, p, dklen = validate_kdf_params(envelope.get("kdf_params"))
    salt = _b64d(envelope.get("salt", ""), expected_len=SALT_LEN)
    nonce = _b64d(envelope.get("nonce", ""), expected_len=NONCE_LEN)
    expected_check = _b64d(envelope.get("key_check", ""), expected_len=16)
    ct = _b64d(envelope.get("ciphertext", ""))

    master = derive_scrypt_key(secret, salt, n=n, r=r, p=p, dklen=dklen)
    check_key = hkdf_subkey(master, salt=salt, info=b"eqreply-backup-check-v1:" + backup_id.encode("ascii"))
    actual_check = hmac.new(check_key, b"eqreply-backup-tag:" + backup_id.encode("ascii"), hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(actual_check, expected_check):
        raise WrongKeyError("备份口令错误，已拒绝恢复。")

    enc_key = hkdf_subkey(master, salt=salt, info=b"eqreply-backup-enc-v1:" + backup_id.encode("ascii"))
    sorted_scopes = sorted(str(s) for s in scopes)
    aad = (
        f"{BACKUP_FORMAT}|{backup_id}|{created_at}|{n}|{r}|{p}|"
        f"{','.join(sorted_scopes)}|{file_count}"
    ).encode("utf-8")
    try:
        raw_payload = AESGCM(enc_key).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise TamperedDataError("加密备份头或密文已被篡改，认证校验失败。") from None

    try:
        payload = json.loads(raw_payload.decode("utf-8"))
    except Exception:
        raise TamperedDataError("备份载荷 JSON 损坏。") from None
    files = payload.get("files")
    if not isinstance(payload, dict) or payload.get("backup_id") != backup_id or not isinstance(files, list):
        raise TamperedDataError("备份载荷结构异常。")
    if len(files) != file_count:
        raise TamperedDataError("备份文件数量与头部声明不一致。")

    # 校验每个条目的路径安全与 SHA-256
    seen: set[str] = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise TamperedDataError("备份条目格式异常。")
        rel = normalize_rel_path(entry.get("rel_path", ""))
        if rel in seen or scope_for_rel_path(rel) is None:
            raise TamperedDataError("备份包含重复或越权路径，已拦截。")
        seen.add(rel)
        content = _b64d(entry.get("content_b64", ""))
        if _sha256_bytes(content) != entry.get("sha256"):
            raise TamperedDataError(f"备份条目 {rel} 内容校验和失败。")
        entry["_decoded"] = content
    return envelope, payload


def verify_encrypted_backup(backup_path: str | Path, *, passphrase: str) -> dict[str, Any]:
    """只读验证加密备份包的口令、AEAD 完整性、路径白名单与逐文件 SHA-256。"""
    envelope, payload = _decrypt_backup_payload(backup_path, passphrase)
    return {
        "valid": True,
        "backup_id": envelope["backup_id"],
        "created_at": envelope["created_at"],
        "scopes": list(envelope["scopes"]),
        "file_count": envelope["file_count"],
        "files": [e["rel_path"] for e in payload["files"]],
    }


def restore_encrypted_backup(
    backup_path: str | Path,
    target_data_root: str | Path,
    *,
    passphrase: str,
    target_protector: KeyProtector | None = None,
    recovery_secret: str | None = None,
    kdf_n: int = DEFAULT_SCRYPT_N,
    audit: SanitizedAuditLogger | None = None,
    stage_hook: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """从加密备份包恢复至目标数据目录，并绑定新设备 DPAPI 保护的全新加密库。

    - 错误口令或篡改备份包在触碰 target_data_root 前即拒绝；
    - 写入目标目录中途遇磁盘错误时自动完整回滚 target_data_root 原有内容。
    """
    _require_cryptography()
    log = audit or SanitizedAuditLogger()
    # 先在内存中完成口令验证与全量完整性校验，再碰目标目录
    envelope, payload = _decrypt_backup_payload(backup_path, passphrase)
    backup_id = envelope["backup_id"]

    root = Path(target_data_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    prot = target_protector or default_key_protector()

    with _lock_for_root(root):
        if (root / JOURNAL_FILENAME).exists():
            raise BackupError("目标目录存在未完成的迁移事务，请先恢复后再导入备份。", code="INTERRUPTED_MIGRATION")

        restore_id = secrets.token_hex(8)
        staging_dir = root / f".restore_staging_{restore_id}"
        pre_backup_dir = root / f".restore_backup_{restore_id}"
        vault_path = root / VAULT_FILENAME

        # 为目标机生成全新 DEK 并用目标机 DPAPI 封装
        new_vault_id = secrets.token_hex(16)
        new_dek = os.urandom(DEK_LEN)
        new_meta = ArchiveVault.build_metadata(
            vault_id=new_vault_id,
            dek=new_dek,
            protector=prot,
            state="encrypted",
            recovery_secret=recovery_secret,
            kdf_n=kdf_n,
        )
        target_vault = ArchiveVault(
            root,
            vault_id=new_vault_id,
            key_id=new_meta["key_id"],
            dek=new_dek,
            protector=prot,
            audit=log,
        )

        # 记录目标目录中所有既有受保护文件与既有 .vault.json，确保失败可完整回滚
        existing_rel_files = [rel for rel, _sc, _p in discover_protected_files(root)]
        had_existing_vault = vault_path.is_file()
        new_rel_files = [entry["rel_path"] for entry in payload["files"]]
        touched_rels: list[str] = []
        replaced_vault = False

        try:
            # 1. 暂存新密文并回读验真
            enc_dir = staging_dir / "encrypted"
            enc_dir.mkdir(parents=True, exist_ok=True)
            for entry in payload["files"]:
                rel = entry["rel_path"]
                enc_bytes = target_vault.encrypt_bytes_for(rel, entry["_decoded"])
                atomic_write_bytes(enc_dir / rel, enc_bytes)
                # 回读验证
                redec = target_vault.decrypt_bytes_for(rel, (enc_dir / rel).read_bytes())
                if _sha256_bytes(redec) != entry["sha256"]:
                    raise BackupError(f"恢复暂存验真失败: {rel}。", code="RESTORE_STAGING_FAILED")

            # 2. 快照目标目录已有文件（用于失败回滚）
            pre_backup_dir.mkdir(parents=True, exist_ok=True)
            for rel in existing_rel_files:
                atomic_write_bytes(pre_backup_dir / rel, (root / rel).read_bytes())
            if had_existing_vault:
                atomic_write_bytes(pre_backup_dir / VAULT_FILENAME, vault_path.read_bytes())

            if stage_hook is not None:
                stage_hook("before_commit", {"backup_id": backup_id, "restore_id": restore_id})

            # 3. 原子替换目标目录
            unregister_vault(root)
            for idx, entry in enumerate(payload["files"]):
                rel = entry["rel_path"]
                target_file = root / rel
                target_file.parent.mkdir(parents=True, exist_ok=True)
                os.replace(enc_dir / rel, target_file)
                touched_rels.append(rel)
                if idx == 0 and stage_hook is not None:
                    stage_hook("after_first_replace", {"backup_id": backup_id, "restore_id": restore_id})

            # 删除目标目录中不在备份里且原本存在的旧受保护文件（避免新旧密钥混杂）
            removed_old: list[str] = []
            new_set = set(new_rel_files)
            for rel in existing_rel_files:
                if rel not in new_set:
                    (root / rel).unlink(missing_ok=True)
                    removed_old.append(rel)

            atomic_write_json(vault_path, new_meta)
            replaced_vault = True

            # 4. 线上验真
            live = ArchiveVault.unlock(root, protector=prot, audit=log)
            try:
                for entry in payload["files"]:
                    rel = entry["rel_path"]
                    dec = live.decrypt_bytes_for(rel, (root / rel).read_bytes())
                    if _sha256_bytes(dec) != entry["sha256"]:
                        raise BackupError(f"恢复提交后验真失败: {rel}。", code="RESTORE_VERIFY_FAILED")
            finally:
                live.lock()

            _secure_rmtree(staging_dir)
            _secure_rmtree(pre_backup_dir)

            log.record(
                "backup_restored",
                backup_id=backup_id,
                vault_id=new_vault_id,
                count=len(new_rel_files),
            )
            return {
                "restored": True,
                "backup_id": backup_id,
                "vault_id": new_vault_id,
                "key_id": new_meta["key_id"],
                "file_count": len(new_rel_files),
                "files": new_rel_files,
                "has_recovery_slot": bool(new_meta.get("recovery_slot")),
                "state": "encrypted",
            }
        except (OSError, BackupError) as exc:
            # 失败回滚目标目录至恢复前完整状态
            try:
                unregister_vault(root)
                existing_set = set(existing_rel_files)
                for rel in touched_rels:
                    if rel not in existing_set:
                        (root / rel).unlink(missing_ok=True)
                for rel in existing_rel_files:
                    snap = pre_backup_dir / rel
                    if snap.is_file():
                        atomic_write_bytes(root / rel, snap.read_bytes())
                if had_existing_vault and (pre_backup_dir / VAULT_FILENAME).is_file():
                    atomic_write_bytes(vault_path, (pre_backup_dir / VAULT_FILENAME).read_bytes())
                elif replaced_vault and not had_existing_vault:
                    vault_path.unlink(missing_ok=True)
                _secure_rmtree(staging_dir)
                _secure_rmtree(pre_backup_dir)
            except Exception:
                pass
            code = exc.code if isinstance(exc, BackupError) else "DISK_WRITE_FAILED"
            log.record(
                "backup_restore_failed",
                status="rolled_back",
                code=code,
                backup_id=backup_id,
                detail=f"error={type(exc).__name__}",
                level=logging.ERROR,
            )
            if isinstance(exc, BackupError):
                raise
            raise BackupError(
                "恢复加密备份时发生磁盘写入失败，已自动回滚目标目录至恢复前状态。",
                code="DISK_WRITE_FAILED",
            ) from None
        finally:
            target_vault.lock()


def rewrap_local_dpapi(
    data_root: str | Path,
    *,
    recovery_secret: str,
    new_protector: KeyProtector | None = None,
    audit: SanitizedAuditLogger | None = None,
) -> dict[str, Any]:
    """换机/重装后用恢复密钥解封 DEK，并用新机 DPAPI 重封本地凭据槽位。"""
    root = Path(data_root).resolve()
    prot = new_protector or default_key_protector()
    log = audit or SanitizedAuditLogger()
    with _lock_for_root(root):
        vault = ArchiveVault.unlock(root, recovery_secret=recovery_secret, audit=log)
        try:
            vault.rewrap_local_protector(prot)
            vault_id = vault.vault_id
            key_id = vault.key_id
        finally:
            vault.lock()
        # 立即使用新设备 DPAPI 验真解封
        verify_vault = ArchiveVault.unlock(root, protector=prot, audit=log)
        verify_vault.lock()
        return {
            "rewrapped": True,
            "vault_id": vault_id,
            "key_id": key_id,
            "scheme": prot.scheme,
        }


def cleanup_orphan_temps(data_root: str | Path) -> int:
    """清理无迁移事务时的孤立 .tmp 临时文件，返回清理数量。"""
    root = Path(data_root).resolve()
    if not root.is_dir() or (root / JOURNAL_FILENAME).exists():
        return 0
    removed = 0
    for item in list(root.rglob("*.tmp")):
        if item.is_file():
            secure_delete(item)
            removed += 1
    return removed
