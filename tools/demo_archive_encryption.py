# -*- coding: utf-8 -*-
"""Issue #18 虚构存档端到端离线演示脚本。

覆盖全部 5 个验收场景（零联网、仅使用临时目录与虚构数据、不修改真实用户凭据或存档）：
1. 旧明文存档迁移（聊天原文、画像、V1.6 样本、向量缓存、风格统计 -> Windows DPAPI + AES-256-GCM）
2. 加密备份与换机恢复（跨设备 .eqbackup 恢复 + 恢复密钥重封本地 DPAPI）
3. 错误密钥、密文篡改、跨文件替换与防明文降级拒绝
4. 磁盘写入失败（模拟空间不足/权限错误）自动无损回滚并保留旧数据
5. 意外中断（模拟切换中途崩溃）后锁库防覆盖与中断恢复，以及全流程日志零泄漏校验

运行方式：
    python -X utf8 -m tools.demo_archive_encryption
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import memory, semantic
from core.archive_crypto import (
    ArchiveCryptoError,
    ArchiveVault,
    PlaintextDowngradeError,
    SanitizedAuditLogger,
    SimulatedMachineProtector,
    TamperedDataError,
    VaultLockedError,
    WindowsDpapiProtector,
    WrongKeyError,
    generate_recovery_key,
    is_encrypted_envelope,
    unlocked_vault,
)
from core.archive_migration import (
    BackupError,
    MigrationError,
    create_encrypted_backup,
    discover_protected_files,
    inspect_migration_state,
    migrate_to_encrypted,
    recover_interrupted_migration,
    restore_encrypted_backup,
    rewrap_local_dpapi,
    verify_encrypted_backup,
)
from core.contact_profiles import Contact, Profiles
from core.reply_preferences import AutoPreferences, Preferences


class _SimulatedCrash(BaseException):
    """模拟进程强杀/断电等意外中断（绕过普通 Exception 清理分支）。"""


# 仅使用虚构对话与占位口令，禁止真实用户数据
FICTIONAL_CHAT_A = "虚构好友-林雾"
FICTIONAL_CHAT_B = "虚构同事-周屿"
FICTIONAL_SECRET_PHRASE = "虚构秘密暗号-银河咖啡馆周六三点"
FICTIONAL_REMARK = "虚构备注-大学摄影社学长"
FICTIONAL_SAMPLE_TEXT = "虚构本人回复样例-那我们周六下午老地方见呀"
FICTIONAL_BACKUP_PASS = "Demo-Backup-Passphrase-2026!"
FICTIONAL_WRONG_PASS = "Wrong-Backup-Passphrase-9999!"
FICTIONAL_FAKE_API_KEY = "sk-demo-fake-key-do-not-leak-9876543210"


def _seed_fictional_plaintext_data(data_root: Path) -> dict[str, str]:
    """构建覆盖全部保护范围的虚构明文数据目录，并返回各文件原始 SHA-256。"""
    store = memory.MemoryStore(str(data_root))
    store.append(FICTIONAL_CHAT_A, [
        ("her", "周六有空一起去喝手冲吗？", None, "2026-03-10 10:00:00"),
        ("me", FICTIONAL_SECRET_PHRASE, None, "2026-03-10 10:02:00"),
    ])
    store.set_summary(FICTIONAL_CHAT_A, "- [事件] 双方约好周六下午在银河咖啡馆见面。", through_id=2)
    store.append(FICTIONAL_CHAT_B, [
        ("her", "明天例会改到十点半啦", None, "2026-03-11 09:00:00"),
        ("me", "收到，我提前把进度表整理好", None, "2026-03-11 09:03:00"),
    ])

    # 向量缓存（使用本地假向量函数，零联网）
    semantic.warm_cache(
        store,
        FICTIONAL_CHAT_A,
        model="fake-bge-m3",
        embed_fn=lambda texts: [[0.25, 0.5, 0.75, 0.125] for _ in texts],
    )

    # 联系人画像
    profiles = Profiles(data_root)
    profiles.save(
        Contact("wechat", FICTIONAL_CHAT_A),
        FICTIONAL_REMARK,
        {"relationship": "朋友", "address": "林哥", "tone": "轻松自然", "boundaries": "不聊加班"},
    )

    # 手动与自动风格统计
    prefs = Preferences(data_root)
    owner = ("wechat", FICTIONAL_CHAT_A, "")
    prefs.resume(owner)
    prefs.confirm(owner, "casual", "好呀，晚点联系你")
    auto_prefs = AutoPreferences(data_root)
    auto_prefs._add(owner, "", "casual", {"samples": 1, "chars": 6, "sentences": 1, "emoji": 0, "句号": 1})

    # V1.6 个人表达样本目录（预留结构）
    samples_dir = data_root / "samples"
    samples_dir.mkdir(parents=True, exist_ok=True)
    (samples_dir / "personal_pairs.jsonl").write_text(
        json.dumps({"chat": FICTIONAL_CHAT_A, "her": "周六见吗", "me": FICTIONAL_SAMPLE_TEXT}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    hashes: dict[str, str] = {}
    for rel, _scope, abs_path in discover_protected_files(data_root):
        hashes[rel] = hashlib.sha256(abs_path.read_bytes()).hexdigest()
    return hashes


def run_demo(*, use_real_dpapi_when_available: bool = True) -> dict:
    """运行全部 5 个演示场景并返回结构化结果报告。"""
    log_stream = io.StringIO()
    logger = logging.getLogger("eqreply.archive_demo")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = logging.StreamHandler(log_stream)
    logger.handlers.clear()
    logger.addHandler(handler)
    audit = SanitizedAuditLogger(logger=logger)

    report: dict = {"scenarios": {}, "zero_leak_verified": False}
    recovery_key = generate_recovery_key()
    machine_a = (
        WindowsDpapiProtector()
        if (use_real_dpapi_when_available and WindowsDpapiProtector.is_available())
        else SimulatedMachineProtector("demo-machine-A")
    )
    machine_b = SimulatedMachineProtector("demo-machine-B")
    captured_errors: list[str] = []

    with patch.dict(os.environ, {"LLM_API_KEY": FICTIONAL_FAKE_API_KEY}):
        with tempfile.TemporaryDirectory(prefix="eqreply18_demo_") as td:
            base = Path(td)

            # ------------------------------------------------------------------
            # 场景 1：旧明文存档迁移 -> 加密库 + 业务层无感加密读写
            # ------------------------------------------------------------------
            dir1 = base / "s1_migrate"
            orig_hashes = _seed_fictional_plaintext_data(dir1)
            mig = migrate_to_encrypted(
                dir1,
                protector=machine_a,
                recovery_secret=recovery_key,
                audit=audit,
            )
            # 校验磁盘上已无任何明文敏感词
            for rel, _sc, p in discover_protected_files(dir1):
                raw = p.read_bytes()
                assert is_encrypted_envelope(raw), f"{rel} should be encrypted"
                text = raw.decode("utf-8", errors="ignore")
                for secret_word in (FICTIONAL_SECRET_PHRASE, FICTIONAL_REMARK, FICTIONAL_SAMPLE_TEXT):
                    assert secret_word not in text, f"plaintext leaked in {rel}"

            # 解锁后验证 MemoryStore / Profiles / Preferences / semantic 透明读取与加密写入
            vault1 = ArchiveVault.unlock(dir1, protector=machine_a, audit=audit)
            with unlocked_vault(vault1):
                store1 = memory.MemoryStore(str(dir1))
                loaded = store1.load(FICTIONAL_CHAT_A)
                assert any(FICTIONAL_SECRET_PHRASE in m["text"] for m in loaded["messages"])
                store1.append(FICTIONAL_CHAT_A, [("her", "那我先去占个靠窗的位置")])
                assert is_encrypted_envelope(Path(store1._path(FICTIONAL_CHAT_A)).read_bytes())
                profiles1 = Profiles(dir1).entries()
                assert any(v["label"] == FICTIONAL_REMARK for v in profiles1.values())
                cache_data = semantic._load_cache(store1, FICTIONAL_CHAT_A, "fake-bge-m3")
                assert len(cache_data["vectors"]) >= 2
            vault1.lock()

            report["scenarios"]["1_legacy_migration"] = {
                "ok": True,
                "protector_scheme": machine_a.scheme,
                "migrated_files": mig["file_count"],
                "original_file_count": len(orig_hashes),
            }

            # ------------------------------------------------------------------
            # 场景 2：加密备份与跨机恢复 + 恢复密钥换机重封
            # ------------------------------------------------------------------
            backup_file = base / "fictional_archive.eqbackup"
            backup_info = create_encrypted_backup(
                dir1,
                backup_file,
                passphrase=FICTIONAL_BACKUP_PASS,
                protector=machine_a,
                audit=audit,
            )
            backup_raw_text = backup_file.read_text(encoding="utf-8")
            assert FICTIONAL_SECRET_PHRASE not in backup_raw_text
            assert FICTIONAL_REMARK not in backup_raw_text
            assert FICTIONAL_FAKE_API_KEY not in backup_raw_text

            verify_info = verify_encrypted_backup(backup_file, passphrase=FICTIONAL_BACKUP_PASS)
            assert verify_info["valid"] and verify_info["file_count"] == backup_info["file_count"]

            # 模拟新设备 B 恢复（不依赖旧设备 A 的 DPAPI）
            dir2 = base / "s2_machine_b_restore"
            restore_info = restore_encrypted_backup(
                backup_file,
                dir2,
                passphrase=FICTIONAL_BACKUP_PASS,
                target_protector=machine_b,
                recovery_secret=recovery_key,
                audit=audit,
            )
            # 验证旧设备 A 无法解封新设备 B 的库，但设备 B 可正常解封读取
            try:
                ArchiveVault.unlock(dir2, protector=machine_a, audit=audit)
                raise AssertionError("machine A should not unlock machine B vault")
            except WrongKeyError as exc:
                captured_errors.append(str(exc))

            vault_b = ArchiveVault.unlock(dir2, protector=machine_b, audit=audit)
            with unlocked_vault(vault_b):
                restored_msgs = memory.MemoryStore(str(dir2)).load(FICTIONAL_CHAT_A)["messages"]
                assert any(FICTIONAL_SECRET_PHRASE in m["text"] for m in restored_msgs)
            vault_b.lock()

            # 模拟换机场景：直接拷贝 dir1 到新设备 B，DPAPI 失效 -> 通过恢复密钥重封到设备 B
            rewrap_res = rewrap_local_dpapi(
                dir1,
                recovery_secret=recovery_key,
                new_protector=machine_b,
                audit=audit,
            )
            assert rewrap_res["rewrapped"]

            report["scenarios"]["2_backup_and_cross_machine_restore"] = {
                "ok": True,
                "backed_up_files": backup_info["file_count"],
                "restored_files": restore_info["file_count"],
                "rewrapped_scheme": rewrap_res["scheme"],
            }

            # ------------------------------------------------------------------
            # 场景 3：错误密钥拒绝、密文篡改/替换拦截、严禁降级写明文
            # ------------------------------------------------------------------
            try:
                restore_encrypted_backup(
                    backup_file,
                    base / "s3_wrong_pass_target",
                    passphrase=FICTIONAL_WRONG_PASS,
                    target_protector=machine_b,
                    audit=audit,
                )
                raise AssertionError("wrong passphrase must fail")
            except WrongKeyError as exc:
                captured_errors.append(str(exc))
            assert not (base / "s3_wrong_pass_target").exists()

            # 锁定态下禁止 MemoryStore 覆盖写入或降级明文
            store2 = memory.MemoryStore(str(dir2))
            enc_path = Path(store2._path(FICTIONAL_CHAT_A))
            before_bytes = enc_path.read_bytes()
            try:
                store2.append(FICTIONAL_CHAT_A, [("me", "锁库状态不应写入明文")])
                raise AssertionError("locked vault must reject write")
            except VaultLockedError as exc:
                captured_errors.append(str(exc))
            assert enc_path.read_bytes() == before_bytes

            # 跨文件替换攻击（把 B 的密文复制到 A 的路径）必须被 AAD 拦截
            path_a = Path(store2._path(FICTIONAL_CHAT_A))
            path_b = Path(store2._path(FICTIONAL_CHAT_B))
            swapped_dir = base / "s3_swap"
            swapped_dir.mkdir()
            restore_encrypted_backup(
                backup_file,
                swapped_dir,
                passphrase=FICTIONAL_BACKUP_PASS,
                target_protector=machine_b,
                audit=audit,
            )
            swap_store = memory.MemoryStore(str(swapped_dir))
            Path(swap_store._path(FICTIONAL_CHAT_A)).write_bytes(Path(swap_store._path(FICTIONAL_CHAT_B)).read_bytes())
            vault_swap = ArchiveVault.unlock(swapped_dir, protector=machine_b, audit=audit)
            with unlocked_vault(vault_swap):
                try:
                    swap_store._read(FICTIONAL_CHAT_A)
                    raise AssertionError("cross-file swap must fail AAD check")
                except TamperedDataError as exc:
                    captured_errors.append(str(exc))
            vault_swap.lock()

            report["scenarios"]["3_wrong_key_tamper_and_no_downgrade"] = {
                "ok": True,
                "wrong_passphrase_rejected": True,
                "locked_write_blocked": True,
                "file_swap_blocked": True,
            }

            # ------------------------------------------------------------------
            # 场景 4：磁盘写入失败（模拟空间不足/权限错误）自动无损回滚
            # ------------------------------------------------------------------
            dir4 = base / "s4_disk_fail"
            hashes4 = _seed_fictional_plaintext_data(dir4)
            real_replace = os.replace
            replace_calls = {"n": 0}

            def fail_mid_commit(src, dst):
                # 仅在进入目标文件替换且完成第 1 个文件后注入磁盘满错误
                if Path(dst).parent.name in ("archive", "embeddings", "samples") or Path(dst).name == "contact_profiles.json":
                    replace_calls["n"] += 1
                    if replace_calls["n"] == 2:
                        raise OSError(28, "No space left on device (simulated)")
                return real_replace(src, dst)

            with patch("core.archive_migration.os.replace", side_effect=fail_mid_commit):
                try:
                    migrate_to_encrypted(dir4, protector=machine_a, audit=audit)
                    raise AssertionError("disk write failure must raise MigrationError")
                except MigrationError as exc:
                    assert exc.code == "DISK_WRITE_FAILED"
                    captured_errors.append(str(exc))

            # 校验原明文 100% 完好，且无残留 .vault.json 或暂存目录
            assert not (dir4 / ".vault.json").exists()
            assert not (dir4 / ".migration_journal.json").exists()
            for rel, expected_sha in hashes4.items():
                assert hashlib.sha256((dir4 / rel).read_bytes()).hexdigest() == expected_sha

            report["scenarios"]["4_disk_write_failure_rollback"] = {
                "ok": True,
                "preserved_files": len(hashes4),
                "vault_cleaned": True,
            }

            # ------------------------------------------------------------------
            # 场景 5：意外中断（切换中途模拟崩溃）-> 锁库保护 -> 中断恢复 -> 再次迁移成功
            # ------------------------------------------------------------------
            dir5 = base / "s5_interrupt"
            hashes5 = _seed_fictional_plaintext_data(dir5)

            def crash_after_first_replace(stage: str, _meta: dict) -> None:
                if stage == "after_first_replace":
                    raise _SimulatedCrash("simulated power loss")

            try:
                migrate_to_encrypted(
                    dir5,
                    protector=machine_a,
                    audit=audit,
                    stage_hook=crash_after_first_replace,
                )
                raise AssertionError("simulated crash should interrupt migration")
            except _SimulatedCrash:
                pass

            state5 = inspect_migration_state(dir5)
            assert state5["interrupted"] and state5["recoverable"] and state5["backup_intact"]

            # 中断未恢复期间禁止覆盖写或盲目二次迁移
            try:
                memory.MemoryStore(str(dir5)).append(FICTIONAL_CHAT_A, [("me", "中断期不应写入")])
                raise AssertionError("interrupted migration must block writes")
            except VaultLockedError as exc:
                captured_errors.append(str(exc))

            try:
                migrate_to_encrypted(dir5, protector=machine_a, audit=audit)
                raise AssertionError("second migration must block until recovery")
            except MigrationError as exc:
                assert exc.code == "INTERRUPTED_MIGRATION"
                captured_errors.append(str(exc))

            # 执行中断恢复：完整回滚至原明文并核对全部 SHA-256
            rec5 = recover_interrupted_migration(dir5, audit=audit)
            assert rec5["recovered"] and rec5["state"] == "plaintext"
            for rel, expected_sha in hashes5.items():
                assert hashlib.sha256((dir5 / rel).read_bytes()).hexdigest() == expected_sha

            # 恢复后重新迁移应一次成功
            mig5 = migrate_to_encrypted(dir5, protector=machine_a, recovery_secret=recovery_key, audit=audit)
            assert mig5["migrated"] and mig5["file_count"] == len(hashes5)

            report["scenarios"]["5_interrupted_migration_recovery"] = {
                "ok": True,
                "detected_stage": state5["stage"],
                "restored_files": rec5["restored_files"],
                "retry_migration_ok": True,
            }

    # --------------------------------------------------------------------------
    # 日志与异常消息零泄漏校验
    # --------------------------------------------------------------------------
    all_output = "\n".join([
        log_stream.getvalue(),
        json.dumps(audit.events, ensure_ascii=False),
        "\n".join(captured_errors),
    ])
    forbidden = (
        FICTIONAL_SECRET_PHRASE,
        FICTIONAL_REMARK,
        FICTIONAL_SAMPLE_TEXT,
        FICTIONAL_BACKUP_PASS,
        FICTIONAL_WRONG_PASS,
        FICTIONAL_FAKE_API_KEY,
        recovery_key,
        recovery_key.replace("-", ""),
    )
    for token in forbidden:
        assert token not in all_output, f"Sensitive token leaked into logs/errors!"
    report["zero_leak_verified"] = True
    report["audit_event_count"] = len(audit.events)
    return report


if __name__ == "__main__":
    result = run_demo()
    print(json.dumps(result, ensure_ascii=False, indent=2))
