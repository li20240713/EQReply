# -*- coding: utf-8 -*-
"""Issue #18 离线自动化回归测试：存档加密、DPAPI 凭据保护、迁移、备份恢复与故障注入。

全部使用虚构对话、临时目录与假密钥占位符，零联网，不触碰真实用户存档或凭据。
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
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import local_store, memory, semantic
from core.archive_crypto import (
    ArchiveVault,
    BACKUP_FORMAT,
    CryptoBackendUnavailableError,
    ENVELOPE_FORMAT,
    JOURNAL_FILENAME,
    PlaintextDowngradeError,
    SanitizedAuditLogger,
    SimulatedMachineProtector,
    TamperedDataError,
    VAULT_FILENAME,
    VaultLockedError,
    WindowsDpapiProtector,
    WrongKeyError,
    generate_recovery_key,
    is_encrypted_envelope,
    normalize_recovery_key,
    redact_sensitive,
    unlocked_vault,
    unregister_vault,
)
from core.archive_migration import (
    BackupError,
    MigrationError,
    cleanup_orphan_temps,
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
from tools import demo_archive_encryption


class _SimulatedCrash(BaseException):
    pass


# 单元测试用 Scrypt 最低合规档位（仍通过 MIN_SCRYPT_N=16384 校验，兼顾安全与回归速度）
TEST_KDF_N = 2 ** 14

CHAT_ALPHA = "虚构联系人甲"
CHAT_BETA = "虚构联系人乙"
SECRET_LINE = "虚构聊天正文-周日晚上去北门书店碰头"
PROFILE_NOTE = "虚构画像备注-高中同学小陈"
SAMPLE_UTTERANCE = "虚构表达样本-哈哈行呀到时候微信喊我"
BACKUP_PASSPHRASE = "Fictional-Passphrase#2026"
WRONG_PASSPHRASE = "Wrong-Passphrase#0000"
FAKE_API_KEY = "sk-fictional-test-secret-0123456789abcdef"


def _populate_fictional_data(root: Path) -> dict[str, str]:
    store = memory.MemoryStore(str(root))
    store.append(CHAT_ALPHA, [
        ("her", "周末去哪逛逛？", None, "2026-04-01 18:00:00"),
        ("me", SECRET_LINE, None, "2026-04-01 18:02:00"),
    ])
    store.set_summary(CHAT_ALPHA, "- [事件] 约好周日去北门书店。", through_id=2)
    store.append(CHAT_BETA, [
        ("her", "下周三项目评审别忘了带资料", None, "2026-04-02 09:30:00"),
        ("me", "好的，PPT 今晚发你核对", None, "2026-04-02 09:35:00"),
    ])
    semantic.warm_cache(
        store,
        CHAT_ALPHA,
        model="fake-embed",
        embed_fn=lambda texts: [[1.0, 0.25, 0.5, 0.0] for _ in texts],
    )
    profiles = Profiles(root)
    profiles.save(
        Contact("wechat", CHAT_ALPHA),
        PROFILE_NOTE,
        {"relationship": "朋友", "address": "小陈", "tone": "轻松", "boundaries": "不谈工作压力"},
    )
    prefs = Preferences(root)
    owner = ("wechat", CHAT_ALPHA, "")
    prefs.resume(owner)
    prefs.confirm(owner, "casual", "好呀没问题")
    auto_prefs = AutoPreferences(root)
    auto_prefs._add(owner, "", "casual", {"samples": 1, "chars": 5, "sentences": 1, "emoji": 0, "句号": 1})

    samples_dir = root / "samples" / "private"
    samples_dir.mkdir(parents=True, exist_ok=True)
    (samples_dir / "pairs.jsonl").write_text(
        json.dumps({"chat": CHAT_ALPHA, "her": "明天几点见", "me": SAMPLE_UTTERANCE}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    return {
        rel: hashlib.sha256(p.read_bytes()).hexdigest()
        for rel, _sc, p in discover_protected_files(root)
    }


class ArchiveCryptoPrimitiveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @unittest.skipUnless(WindowsDpapiProtector.is_available(), "Windows DPAPI only available on Windows")
    def test_real_windows_dpapi_roundtrip_and_entropy_isolation(self):
        dpapi = WindowsDpapiProtector()
        fake_dek = b"\x11\x22\x33\x44" * 8
        entropy_a = b"EQReply.ArchiveVault.v1:vault_a"
        entropy_b = b"EQReply.ArchiveVault.v1:vault_b"

        blob = dpapi.protect(fake_dek, entropy=entropy_a)
        self.assertNotEqual(blob, fake_dek)
        self.assertNotIn(fake_dek, blob)
        self.assertEqual(dpapi.unprotect(blob, entropy=entropy_a), fake_dek)
        with self.assertRaises(WrongKeyError):
            dpapi.unprotect(blob, entropy=entropy_b)

    def test_recovery_key_checksum_and_normalization(self):
        key = generate_recovery_key()
        norm = normalize_recovery_key(key.lower().replace("-", " "))
        self.assertEqual(norm, normalize_recovery_key(key))
        # 篡改最后一个字符触发校验和拦截
        flipped = key[:-1] + ("A" if key[-1] != "A" else "B")
        with self.assertRaises(WrongKeyError):
            normalize_recovery_key(flipped)

    def test_vault_envelope_aad_prevents_tampering_and_file_swap(self):
        prot = SimulatedMachineProtector("unit-host")
        vault = ArchiveVault.create(self.tmp, protector=prot, kdf_n=TEST_KDF_N)
        try:
            p_a = self.tmp / "archive" / "aaaaaaaaaaaaaaaaaaaa.json"
            p_b = self.tmp / "archive" / "bbbbbbbbbbbbbbbbbbbb.json"
            vault.write_encrypted_json(p_a, {"chat": CHAT_ALPHA, "text": SECRET_LINE})
            vault.write_encrypted_json(p_b, {"chat": CHAT_BETA, "text": "另一段对话"})

            # 正常读取
            self.assertEqual(vault.read_encrypted_json(p_a)["text"], SECRET_LINE)

            # 密文不包含明文
            raw_a = p_a.read_bytes()
            self.assertTrue(is_encrypted_envelope(raw_a))
            self.assertNotIn(SECRET_LINE.encode("utf-8"), raw_a)

            # 跨文件替换攻击：把 B 的密文覆盖到 A 上
            p_a.write_bytes(p_b.read_bytes())
            with self.assertRaises(TamperedDataError):
                vault.read_encrypted_json(p_a)

            # 篡改单个密文字节
            env = json.loads(p_b.read_text(encoding="utf-8"))
            ct_chars = list(env["ciphertext"])
            ct_chars[0] = "A" if ct_chars[0] != "A" else "B"
            env["ciphertext"] = "".join(ct_chars)
            p_b.write_text(json.dumps(env), encoding="utf-8")
            with self.assertRaises(TamperedDataError):
                vault.read_encrypted_json(p_b)
        finally:
            vault.lock()

    def test_vault_lock_zeros_dek_and_blocks_operations(self):
        prot = SimulatedMachineProtector("lock-host")
        vault = ArchiveVault.create(self.tmp, protector=prot, kdf_n=TEST_KDF_N)
        vault.lock()
        self.assertTrue(vault.is_locked)
        self.assertEqual(bytes(vault._dek), b"\x00" * 32)
        with self.assertRaises(VaultLockedError):
            vault.write_encrypted_json(self.tmp / "archive" / "test.json", {"a": 1})

    def test_redaction_strips_env_and_pattern_secrets(self):
        recovery_key = generate_recovery_key()
        with patch.dict(os.environ, {"LLM_API_KEY": FAKE_API_KEY}):
            msg = f"err api={FAKE_API_KEY} bearer=Bearer abcdef123456 rec={recovery_key}"
            clean = redact_sensitive(msg, secrets_to_strip=(BACKUP_PASSPHRASE,))
            self.assertNotIn(FAKE_API_KEY, clean)
            self.assertNotIn("abcdef123456", clean)
            self.assertNotIn(recovery_key, clean)


class ArchiveMigrationAndBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log_buf = io.StringIO()
        self.logger = logging.getLogger(f"eqreply.test_archive_encryption.{id(self)}")
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.logger.handlers.clear()
        self.logger.addHandler(logging.StreamHandler(self.log_buf))
        self.audit = SanitizedAuditLogger(logger=self.logger)
        self.machine_a = SimulatedMachineProtector("machine-A")
        self.machine_b = SimulatedMachineProtector("machine-B")

    def tearDown(self):
        unregister_vault(self.tmp)

    def _assert_logs_clean(self, extra_texts=()):
        combined = "\n".join([
            self.log_buf.getvalue(),
            json.dumps(self.audit.events, ensure_ascii=False),
            *map(str, extra_texts),
        ])
        for forbidden in (SECRET_LINE, PROFILE_NOTE, SAMPLE_UTTERANCE, BACKUP_PASSPHRASE, WRONG_PASSPHRASE, FAKE_API_KEY):
            self.assertNotIn(forbidden, combined)

    def test_encrypted_event_cancel_and_reopen(self):
        from core.memory import MemoryStore
        root = self.tmp / "data"
        store = MemoryStore(root)
        store.append("模拟", [("her", "周五见面。")])
        store.set_summary("模拟", "- [约定] 周五见面。", included_ids=[1])
        migrate_to_encrypted(root, protector=self.machine_a, recovery_secret=generate_recovery_key(), kdf_n=TEST_KDF_N)
        with unlocked_vault(ArchiveVault.unlock(root, protector=self.machine_a)):
            store.cancel_memory_item("模拟", "events", 0)
        self.assertTrue(is_encrypted_envelope(Path(store._path("模拟")).read_bytes()))
        with unlocked_vault(ArchiveVault.unlock(root, protector=self.machine_a)):
            self.assertFalse(MemoryStore(root).list_memory("模拟", "events")[0]["active"])

    def test_profile_candidates_survive_migration(self):
        from core.profile_candidates import CandidateStore, extract_candidates_local
        root = self.tmp / "data"
        root.mkdir(exist_ok=True)
        profiles = Profiles(root)
        contact = Contact("wechat", "模拟联系人")
        uid = profiles.save(contact, "测试", {"relationship": "同学"})
        candidates = CandidateStore(root)
        ticket = candidates.begin_job(profiles, uid, contact)
        candidates.commit_job(profiles, ticket, extract_candidates_local([("her", "平时直接叫我阿哲就行", None)]))
        before = candidates.entries()
        self.assertTrue(before)
        migrate_to_encrypted(root, protector=self.machine_a, recovery_secret=generate_recovery_key(), kdf_n=TEST_KDF_N)
        self.assertTrue(is_encrypted_envelope(candidates.path.read_bytes()))
        with unlocked_vault(ArchiveVault.unlock(root, protector=self.machine_a)):
            self.assertEqual(candidates.entries(), before)
            candidates._write(before)
            self.assertEqual(candidates.entries(), before)

    def test_full_plaintext_to_encrypted_migration_and_transparent_store_io(self):
        data_dir = self.tmp / "data"
        orig_hashes = _populate_fictional_data(data_dir)
        self.assertEqual(len(orig_hashes), 7)  # 2 archives + 1 embedding + 1 profile + 2 prefs + 1 sample
        recovery_key = generate_recovery_key()

        res = migrate_to_encrypted(
            data_dir,
            protector=self.machine_a,
            recovery_secret=recovery_key,
            kdf_n=TEST_KDF_N,
            audit=self.audit,
        )
        self.assertTrue(res["migrated"])
        self.assertEqual(res["file_count"], len(orig_hashes))
        self.assertFalse((data_dir / JOURNAL_FILENAME).exists())
        self.assertTrue((data_dir / VAULT_FILENAME).is_file())

        # 所有目标文件已变为密文信封且磁盘无明文残留
        for rel, _sc, p in discover_protected_files(data_dir):
            raw = p.read_bytes()
            self.assertTrue(is_encrypted_envelope(raw), rel)
            for plain in (SECRET_LINE, PROFILE_NOTE, SAMPLE_UTTERANCE):
                self.assertNotIn(plain.encode("utf-8"), raw)

        # 解锁后验证 MemoryStore / Profiles / Preferences / semantic 全部无缝读写
        vault = ArchiveVault.unlock(data_dir, protector=self.machine_a, audit=self.audit)
        with unlocked_vault(vault):
            store = memory.MemoryStore(str(data_dir))
            chats = [c["chat"] for c in store.list_chats()]
            self.assertCountEqual(chats, [CHAT_ALPHA, CHAT_BETA])
            self.assertTrue(any(SECRET_LINE in m["text"] for m in store.load(CHAT_ALPHA)["messages"]))

            # 追加新消息后磁盘仍是密文，不降级明文
            store.append(CHAT_ALPHA, [("her", "新消息也要加密落盘")])
            arc_bytes = Path(store._path(CHAT_ALPHA)).read_bytes()
            self.assertTrue(is_encrypted_envelope(arc_bytes))
            self.assertNotIn("新消息也要加密落盘".encode("utf-8"), arc_bytes)

            # 画像、偏好与向量缓存均可透明读取并保持加密落盘
            profiles = Profiles(data_dir)
            self.assertTrue(any(v["label"] == PROFILE_NOTE for v in profiles.entries().values()))
            prefs = Preferences(data_dir)
            self.assertEqual(prefs.stats(("wechat", CHAT_ALPHA, ""))["casual"]["samples"], 1)
            vec_cache = semantic._load_cache(store, CHAT_ALPHA, "fake-embed")
            self.assertGreaterEqual(len(vec_cache["vectors"]), 2)
            # 样本 JSONL 也可通过 vault 正确解密回读
            sample_rel = "samples/private/pairs.jsonl"
            sample_plain = vault.decrypt_bytes_for(sample_rel, (data_dir / sample_rel).read_bytes()).decode("utf-8")
            self.assertIn(SAMPLE_UTTERANCE, sample_plain)
        vault.lock()

        # 重复迁移应被拒绝而非二次加密
        with self.assertRaises(MigrationError) as cm:
            migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
        self.assertEqual(cm.exception.code, "ALREADY_ENCRYPTED")
        self._assert_logs_clean([cm.exception, recovery_key])

    def test_no_silent_overwrite_or_plaintext_downgrade_when_locked_or_vault_missing(self):
        data_dir = self.tmp / "data_locked"
        _populate_fictional_data(data_dir)
        migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)

        store = memory.MemoryStore(str(data_dir))
        arc_path = Path(store._path(CHAT_ALPHA))
        prof_path = data_dir / "contact_profiles.json"
        vec_path = Path(semantic._cache_path(store, CHAT_ALPHA))
        arc_before = arc_path.read_bytes()
        prof_before = prof_path.read_bytes()
        vec_before = vec_path.read_bytes()

        # 1) 未解锁时写入必须 fail-closed，绝不覆盖也不降级明文
        with self.assertRaises(VaultLockedError):
            store.append(CHAT_ALPHA, [("me", "不应降级写入")])
        self.assertEqual(arc_path.read_bytes(), arc_before)

        with self.assertRaises(VaultLockedError):
            Profiles(data_dir).save(Contact("wechat", CHAT_ALPHA), "新备注", {"tone": "直接"})
        self.assertEqual(prof_path.read_bytes(), prof_before)

        # semantic._save_cache 在锁库时静默跳过，绝不覆写已有密文或降级明文
        semantic._save_cache(store, CHAT_ALPHA, {"model": "fake-embed", "dim": 2, "vectors": {"1:ab": [1.0, 0.0]}}, {"1:ab"})
        self.assertEqual(vec_path.read_bytes(), vec_before)

        # 2) 即使 .vault.json 被意外删除，local_store 仍识别密文信封并拒绝覆盖写明文
        (data_dir / VAULT_FILENAME).unlink()
        with self.assertRaises(VaultLockedError):
            local_store.read_json(arc_path)
        with self.assertRaises(PlaintextDowngradeError):
            local_store.write_json(arc_path, {"chat": CHAT_ALPHA, "messages": []})
        self.assertEqual(arc_path.read_bytes(), arc_before)
        self._assert_logs_clean()

    def test_wrong_key_and_tampered_backup_rejected_before_touching_target(self):
        src_dir = self.tmp / "src"
        _populate_fictional_data(src_dir)
        recovery_key = generate_recovery_key()
        migrate_to_encrypted(
            src_dir,
            protector=self.machine_a,
            recovery_secret=recovery_key,
            kdf_n=TEST_KDF_N,
            audit=self.audit,
        )

        # 1) 错误恢复密钥拒绝
        wrong_recovery = generate_recovery_key()
        with self.assertRaises(WrongKeyError):
            ArchiveVault.unlock(src_dir, recovery_secret=wrong_recovery, audit=self.audit)

        # 2) 错误设备 DPAPI 拒绝（模拟无恢复密钥直接拷贝到新机）
        with self.assertRaises(WrongKeyError):
            ArchiveVault.unlock(src_dir, protector=self.machine_b, audit=self.audit)

        # 3) 备份后测试错误口令、KDF 降级篡改、头部 AAD 篡改、载荷密文篡改
        backup_path = self.tmp / "archive.eqbackup"
        create_encrypted_backup(
            src_dir,
            backup_path,
            passphrase=BACKUP_PASSPHRASE,
            protector=self.machine_a,
            kdf_n=TEST_KDF_N,
            audit=self.audit,
        )
        untouched_target = self.tmp / "should_not_exist"
        with self.assertRaises(WrongKeyError):
            restore_encrypted_backup(
                backup_path,
                untouched_target,
                passphrase=WRONG_PASSPHRASE,
                target_protector=self.machine_b,
                kdf_n=TEST_KDF_N,
                audit=self.audit,
            )
        self.assertFalse(untouched_target.exists())

        # KDF 参数降级攻击（n 改小）
        bad_kdf = self.tmp / "bad_kdf.eqbackup"
        env = json.loads(backup_path.read_text(encoding="utf-8"))
        env_kdf = json.loads(json.dumps(env))
        env_kdf["kdf_params"]["n"] = 1024
        bad_kdf.write_text(json.dumps(env_kdf), encoding="utf-8")
        with self.assertRaises(TamperedDataError):
            verify_encrypted_backup(bad_kdf, passphrase=BACKUP_PASSPHRASE)

        # 头部 AAD 篡改（修改 scopes 但不改密文）
        bad_aad = self.tmp / "bad_aad.eqbackup"
        env_aad = json.loads(json.dumps(env))
        env_aad["scopes"] = ["archive"]
        bad_aad.write_text(json.dumps(env_aad), encoding="utf-8")
        with self.assertRaises(TamperedDataError):
            verify_encrypted_backup(bad_aad, passphrase=BACKUP_PASSPHRASE)

        # 密文字节篡改
        bad_ct = self.tmp / "bad_ct.eqbackup"
        env_ct = json.loads(json.dumps(env))
        chars = list(env_ct["ciphertext"])
        chars[4] = "A" if chars[4] != "A" else "B"
        env_ct["ciphertext"] = "".join(chars)
        bad_ct.write_text(json.dumps(env_ct), encoding="utf-8")
        with self.assertRaises(TamperedDataError):
            verify_encrypted_backup(bad_ct, passphrase=BACKUP_PASSPHRASE)
        self._assert_logs_clean()

    def test_cross_machine_backup_restore_and_dpapi_rewrap(self):
        src_dir = self.tmp / "machine_a_data"
        _populate_fictional_data(src_dir)
        recovery_key = generate_recovery_key()
        migrate_to_encrypted(
            src_dir,
            protector=self.machine_a,
            recovery_secret=recovery_key,
            kdf_n=TEST_KDF_N,
            audit=self.audit,
        )

        # 导出加密备份（验证不含 API Key、不含旧机 DPAPI 密文、不含明文）
        backup_path = self.tmp / "portable.eqbackup"
        with patch.dict(os.environ, {"LLM_API_KEY": FAKE_API_KEY, "JEV_API_KEY": FAKE_API_KEY}):
            info = create_encrypted_backup(
                src_dir,
                backup_path,
                passphrase=BACKUP_PASSPHRASE,
                protector=self.machine_a,
                kdf_n=TEST_KDF_N,
                audit=self.audit,
            )
        raw_backup = backup_path.read_text(encoding="utf-8")
        for forbidden in (SECRET_LINE, PROFILE_NOTE, SAMPLE_UTTERANCE, FAKE_API_KEY, "local_slot"):
            self.assertNotIn(forbidden, raw_backup)

        # 在新设备 B 上恢复
        dst_dir = self.tmp / "machine_b_data"
        res = restore_encrypted_backup(
            backup_path,
            dst_dir,
            passphrase=BACKUP_PASSPHRASE,
            target_protector=self.machine_b,
            recovery_secret=recovery_key,
            kdf_n=TEST_KDF_N,
            audit=self.audit,
        )
        self.assertTrue(res["restored"])
        self.assertEqual(res["file_count"], info["file_count"])

        # 设备 A 不能解封设备 B 的库
        with self.assertRaises(WrongKeyError):
            ArchiveVault.unlock(dst_dir, protector=self.machine_a)

        # 设备 B 正常解封并读取全部数据
        vault_b = ArchiveVault.unlock(dst_dir, protector=self.machine_b, audit=self.audit)
        with unlocked_vault(vault_b):
            store_b = memory.MemoryStore(str(dst_dir))
            self.assertTrue(any(SECRET_LINE in m["text"] for m in store_b.load(CHAT_ALPHA)["messages"]))
            self.assertTrue(any(v["label"] == PROFILE_NOTE for v in Profiles(dst_dir).entries().values()))
        vault_b.lock()

        # 另一条换机路径：直接拷贝 src_dir 到设备 B 后用恢复密钥重封本地 DPAPI
        rewrap = rewrap_local_dpapi(
            src_dir,
            recovery_secret=recovery_key,
            new_protector=self.machine_b,
            audit=self.audit,
        )
        self.assertTrue(rewrap["rewrapped"])
        with self.assertRaises(WrongKeyError):
            ArchiveVault.unlock(src_dir, protector=self.machine_a)
        v2 = ArchiveVault.unlock(src_dir, protector=self.machine_b)
        v2.lock()
        self._assert_logs_clean([recovery_key])

    def test_disk_write_failure_during_migration_staging_and_commit_preserves_old_data(self):
        # 情况 A：暂存加密阶段磁盘写满
        dir_a = self.tmp / "disk_fail_staging"
        hashes_a = _populate_fictional_data(dir_a)
        real_write_bytes = local_store.archive_crypto.atomic_write_bytes
        write_calls = {"n": 0}

        def fail_on_third_write(path, data):
            if ".migration_staging_" in str(path):
                write_calls["n"] += 1
                if write_calls["n"] == 2:
                    raise OSError(28, "No space left on device")
            return real_write_bytes(path, data)

        with patch("core.archive_migration.atomic_write_bytes", side_effect=fail_on_third_write):
            with self.assertRaises(MigrationError) as cm:
                migrate_to_encrypted(dir_a, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
            self.assertEqual(cm.exception.code, "DISK_WRITE_FAILED")

        self.assertFalse((dir_a / VAULT_FILENAME).exists())
        self.assertFalse((dir_a / JOURNAL_FILENAME).exists())
        for rel, sha in hashes_a.items():
            self.assertEqual(hashlib.sha256((dir_a / rel).read_bytes()).hexdigest(), sha)

        # 情况 B：原子切换（committing）替换第 2 个文件时遇权限/磁盘错误 -> 自动回滚已替换的第 1 个文件
        dir_b = self.tmp / "disk_fail_commit"
        hashes_b = _populate_fictional_data(dir_b)
        real_replace = os.replace
        commit_calls = {"n": 0}

        def fail_on_second_target_replace(src, dst):
            if ".migration_staging_" in str(src):
                commit_calls["n"] += 1
                if commit_calls["n"] == 2:
                    raise PermissionError("file locked by antivirus (simulated)")
            return real_replace(src, dst)

        with patch("core.archive_migration.os.replace", side_effect=fail_on_second_target_replace):
            with self.assertRaises(MigrationError) as cm:
                migrate_to_encrypted(dir_b, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
            self.assertEqual(cm.exception.code, "DISK_WRITE_FAILED")

        self.assertFalse((dir_b / VAULT_FILENAME).exists())
        self.assertFalse((dir_b / JOURNAL_FILENAME).exists())
        self.assertEqual(list(dir_b.glob(".migration_*")), [])
        for rel, sha in hashes_b.items():
            raw = (dir_b / rel).read_bytes()
            self.assertFalse(is_encrypted_envelope(raw), rel)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), sha)
        self._assert_logs_clean()

    def test_disk_write_failure_during_restore_rolls_back_existing_target(self):
        # 准备一份有效备份
        src_dir = self.tmp / "backup_src"
        _populate_fictional_data(src_dir)
        backup_path = self.tmp / "ok.eqbackup"
        create_encrypted_backup(
            src_dir,
            backup_path,
            passphrase=BACKUP_PASSPHRASE,
            kdf_n=TEST_KDF_N,
            audit=self.audit,
        )

        # 目标目录原本已有独立存档
        target_dir = self.tmp / "existing_target"
        existing_store = memory.MemoryStore(str(target_dir))
        existing_store.append("既有联系人", [("her", "恢复失败后必须保留的既有数据")])
        existing_file = Path(existing_store._path("既有联系人"))
        existing_before = existing_file.read_bytes()

        real_replace = os.replace
        calls = {"n": 0}

        def fail_restore_replace(src, dst):
            if ".restore_staging_" in str(src):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError(28, "disk full during restore")
            return real_replace(src, dst)

        with patch("core.archive_migration.os.replace", side_effect=fail_restore_replace):
            with self.assertRaises(BackupError) as cm:
                restore_encrypted_backup(
                    backup_path,
                    target_dir,
                    passphrase=BACKUP_PASSPHRASE,
                    target_protector=self.machine_b,
                    kdf_n=TEST_KDF_N,
                    audit=self.audit,
                )
            self.assertEqual(cm.exception.code, "DISK_WRITE_FAILED")

        # 原有目标数据 100% 完好，不留残余 .vault.json 或暂存目录
        self.assertEqual(existing_file.read_bytes(), existing_before)
        self.assertFalse((target_dir / VAULT_FILENAME).exists())
        self.assertEqual(list(target_dir.glob(".restore_*")), [])
        self._assert_logs_clean()

    def test_unexpected_interruption_at_every_stage_and_recovery(self):
        for crash_stage in ("staging", "verifying", "backing_up", "before_replace", "after_first_replace"):
            with self.subTest(crash_stage=crash_stage):
                data_dir = self.tmp / f"interrupt_{crash_stage}"
                orig_hashes = _populate_fictional_data(data_dir)

                def hook(stage, _meta):
                    if stage == crash_stage:
                        raise _SimulatedCrash(f"crash at {stage}")

                with self.assertRaises(_SimulatedCrash):
                    migrate_to_encrypted(
                        data_dir,
                        protector=self.machine_a,
                        kdf_n=TEST_KDF_N,
                        audit=self.audit,
                        stage_hook=hook,
                    )

                state = inspect_migration_state(data_dir)
                self.assertTrue(state["interrupted"])
                self.assertTrue(state["recoverable"])
                self.assertTrue(state["backup_intact"])

                # 账本内容绝不包含明文聊天正文
                journal_text = (data_dir / JOURNAL_FILENAME).read_text(encoding="utf-8")
                self.assertNotIn(SECRET_LINE, journal_text)
                self.assertNotIn(PROFILE_NOTE, journal_text)

                # 中断期间禁止再次迁移覆盖
                with self.assertRaises(MigrationError) as cm:
                    migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
                self.assertEqual(cm.exception.code, "INTERRUPTED_MIGRATION")

                # 执行恢复：100% 回到原明文且哈希逐文件吻合
                rec = recover_interrupted_migration(data_dir, audit=self.audit)
                self.assertTrue(rec["recovered"])
                self.assertEqual(rec["state"], "plaintext")
                self.assertFalse((data_dir / JOURNAL_FILENAME).exists())
                self.assertFalse((data_dir / VAULT_FILENAME).exists())
                for rel, sha in orig_hashes.items():
                    self.assertEqual(hashlib.sha256((data_dir / rel).read_bytes()).hexdigest(), sha)

                # 恢复后重新迁移成功
                mig = migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
                self.assertTrue(mig["migrated"])
        self._assert_logs_clean()

    def test_corrupt_plaintext_aborts_migration_without_modifying_files(self):
        data_dir = self.tmp / "corrupt_src"
        hashes = _populate_fictional_data(data_dir)
        broken = data_dir / "archive" / "broken.json"
        broken.write_text("{corrupt json", encoding="utf-8")
        with self.assertRaises(MigrationError) as cm:
            migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
        self.assertEqual(cm.exception.code, "INVALID_PLAINTEXT")
        self.assertFalse((data_dir / VAULT_FILENAME).exists())
        for rel, sha in hashes.items():
            self.assertEqual(hashlib.sha256((data_dir / rel).read_bytes()).hexdigest(), sha)

    def test_orphan_temp_cleanup_respects_active_journal(self):
        data_dir = self.tmp / "orphan_tmp"
        (data_dir / "archive").mkdir(parents=True)
        orphan = data_dir / "archive" / "leftover.json.tmp"
        orphan.write_bytes(b"leftover")
        # 存在迁移账本时不清理
        (data_dir / JOURNAL_FILENAME).write_text("{}", encoding="utf-8")
        self.assertEqual(cleanup_orphan_temps(data_dir), 0)
        self.assertTrue(orphan.exists())
        # 无账本时安全清理
        (data_dir / JOURNAL_FILENAME).unlink()
        self.assertEqual(cleanup_orphan_temps(data_dir), 1)
        self.assertFalse(orphan.exists())

    def test_demo_script_end_to_end_passes(self):
        report = demo_archive_encryption.run_demo(use_real_dpapi_when_available=True)
        self.assertTrue(report["zero_leak_verified"])
        self.assertEqual(len(report["scenarios"]), 5)
        for name, item in report["scenarios"].items():
            self.assertTrue(item["ok"], name)

    def test_encrypted_write_failure_leaves_no_plaintext_temp_and_keeps_original(self):
        data_dir = self.tmp / "enc_write_fail"
        _populate_fictional_data(data_dir)
        migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
        vault = ArchiveVault.unlock(data_dir, protector=self.machine_a, audit=self.audit)
        store = memory.MemoryStore(str(data_dir))
        arc_path = Path(store._path(CHAT_ALPHA))
        before = arc_path.read_bytes()
        observed_tmp_payloads: list[bytes] = []

        def fail_replace_and_inspect(src, dst):
            observed_tmp_payloads.append(Path(src).read_bytes())
            raise OSError(28, "disk full on encrypted write")

        with unlocked_vault(vault):
            with patch("core.archive_crypto.os.replace", side_effect=fail_replace_and_inspect):
                with self.assertRaises(OSError):
                    store.append(CHAT_ALPHA, [("me", "失败时绝不能落明文临时文件")])
        vault.lock()

        self.assertEqual(arc_path.read_bytes(), before)
        self.assertEqual(len(observed_tmp_payloads), 1)
        self.assertTrue(is_encrypted_envelope(observed_tmp_payloads[0]))
        self.assertNotIn("失败时绝不能落明文临时文件".encode("utf-8"), observed_tmp_payloads[0])
        self.assertEqual(list(arc_path.parent.glob("*.tmp")), [])

    def test_backup_write_failure_cleans_temp_file(self):
        data_dir = self.tmp / "backup_disk_fail"
        _populate_fictional_data(data_dir)
        out_dir = self.tmp / "backup_out"
        out_dir.mkdir()
        backup_path = out_dir / "fail.eqbackup"
        with patch("core.archive_crypto.os.replace", side_effect=OSError(28, "no space")):
            with self.assertRaises(BackupError) as cm:
                create_encrypted_backup(
                    data_dir,
                    backup_path,
                    passphrase=BACKUP_PASSPHRASE,
                    kdf_n=TEST_KDF_N,
                    audit=self.audit,
                )
            self.assertEqual(cm.exception.code, "DISK_WRITE_FAILED")
        self.assertFalse(backup_path.exists())
        self.assertEqual(list(out_dir.iterdir()), [])
        self._assert_logs_clean()

    def test_committed_stage_interruption_cleans_up_without_rolling_back(self):
        data_dir = self.tmp / "committed_crash"
        _populate_fictional_data(data_dir)
        migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N, audit=self.audit)
        # 模拟终态提交后清理前断电：残留 committed 账本与旧备份目录
        leftover_backup = data_dir / ".migration_backup_deadbeef"
        leftover_backup.mkdir()
        (leftover_backup / "dummy.json").write_text("{}", encoding="utf-8")
        (data_dir / JOURNAL_FILENAME).write_text(
            json.dumps({
                "format": "eqreply.migration_journal.v1",
                "migration_id": "deadbeef",
                "stage": "committed",
                "backup_dir": ".migration_backup_deadbeef",
                "staging_dir": "",
                "files": [],
            }),
            encoding="utf-8",
        )
        rec = recover_interrupted_migration(data_dir, audit=self.audit)
        self.assertTrue(rec["recovered"])
        self.assertEqual(rec["action"], "finalized_cleanup")
        self.assertEqual(rec["state"], "encrypted")
        self.assertFalse(leftover_backup.exists())
        self.assertFalse((data_dir / JOURNAL_FILENAME).exists())
        v = ArchiveVault.unlock(data_dir, protector=self.machine_a)
        v.lock()

    def test_missing_crypto_backend_refuses_plaintext_downgrade(self):
        data_dir = self.tmp / "missing_crypto"
        hashes = _populate_fictional_data(data_dir)
        with patch("core.archive_migration._require_cryptography", side_effect=CryptoBackendUnavailableError()):
            with self.assertRaises(CryptoBackendUnavailableError):
                migrate_to_encrypted(data_dir, protector=self.machine_a, kdf_n=TEST_KDF_N)
        self.assertFalse((data_dir / VAULT_FILENAME).exists())
        for rel, sha in hashes.items():
            self.assertEqual(hashlib.sha256((data_dir / rel).read_bytes()).hexdigest(), sha)

    def test_forged_backup_with_path_traversal_is_rejected(self):
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from core.archive_crypto import derive_scrypt_key, hkdf_subkey, _b64e
        import hmac as _hmac

        backup_id = "0123456789abcdef0123456789abcdef"
        created_at = "2026-12-31T00:00:00Z"
        salt = os.urandom(16)
        nonce = os.urandom(12)
        payload = {
            "schema": 1,
            "backup_id": backup_id,
            "created_at": created_at,
            "source_mode": "plaintext",
            "files": [{
                "rel_path": "../config.json",
                "scope": "archive",
                "sha256": hashlib.sha256(b"{}").hexdigest(),
                "content_b64": _b64e(b"{}"),
            }],
        }
        master = derive_scrypt_key(BACKUP_PASSPHRASE, salt, n=TEST_KDF_N)
        enc_key = hkdf_subkey(master, salt=salt, info=b"eqreply-backup-enc-v1:" + backup_id.encode("ascii"))
        check_key = hkdf_subkey(master, salt=salt, info=b"eqreply-backup-check-v1:" + backup_id.encode("ascii"))
        key_check = _hmac.new(check_key, b"eqreply-backup-tag:" + backup_id.encode("ascii"), hashlib.sha256).digest()[:16]
        aad = f"{BACKUP_FORMAT}|{backup_id}|{created_at}|{TEST_KDF_N}|8|1|archive|1".encode("utf-8")
        ct = AESGCM(enc_key).encrypt(nonce, json.dumps(payload).encode("utf-8"), aad)
        forged = self.tmp / "forged_traversal.eqbackup"
        forged.write_text(json.dumps({
            "format": BACKUP_FORMAT,
            "alg": "AES-256-GCM",
            "kdf": "scrypt",
            "kdf_params": {"n": TEST_KDF_N, "r": 8, "p": 1, "dklen": 32},
            "backup_id": backup_id,
            "created_at": created_at,
            "scopes": ["archive"],
            "file_count": 1,
            "salt": _b64e(salt),
            "nonce": _b64e(nonce),
            "key_check": _b64e(key_check),
            "ciphertext": _b64e(ct),
        }), encoding="utf-8")
        with self.assertRaises(TamperedDataError):
            verify_encrypted_backup(forged, passphrase=BACKUP_PASSPHRASE)
        with self.assertRaises(TamperedDataError):
            restore_encrypted_backup(forged, self.tmp / "evil_dst", passphrase=BACKUP_PASSPHRASE, target_protector=self.machine_b)
        self.assertFalse((self.tmp / "evil_dst").exists())


if __name__ == "__main__":
    unittest.main()
