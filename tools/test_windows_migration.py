# -*- coding: utf-8 -*-
"""Offline regression tests for Issue #20 (V1.9):
1. Scoped configuration export/import & migration (excluding secrets, samples, chat archive; coordinated with #18).
2. Fresh install, overwrite upgrade, package verification, network interruption cleanup, auto & manual rollback.
3. Clean Windows environment checks: startup, OCR dependencies, shortcut create/repair, single-instance wake,
   and preservation of user config, data, LICENSE and NOTICE.

All tests run strictly offline using fictitious data and temporary directories.
Host Desktop shortcuts, Windows registry, and real user config directories are never touched.
"""
from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
from uuid import uuid4
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from app import config_transfer, settings, update, updater, windows_env
from core.contact_profiles import Contact, Profiles
from core.reply_preferences import AutoPreferences, Preferences


def _make_release_zip(
    dest: Path,
    *,
    version: str,
    top_dir: str = "jev-chat-windows",
    include_exe: bool = True,
    include_license: bool = True,
    include_notice: bool = True,
    extra_files: dict[str, bytes] | None = None,
) -> tuple[Path, str]:
    """Create a fictitious Windows release zip package and return (path, sha256)."""
    prefix = f"{top_dir}/" if top_dir else ""
    files: dict[str, bytes] = {}
    if include_exe:
        files[f"{prefix}{updater.EXECUTABLE_NAME}"] = f"MZ-FAKE-EQREPLY-{version}".encode("utf-8")
    files[f"{prefix}_internal/version.txt"] = f"version={version}\n".encode("utf-8")
    files[f"{prefix}_internal/rapidocr/det.onnx"] = b"FAKE-DET-ONNX-" + version.encode("utf-8")
    files[f"{prefix}_internal/rapidocr/rec.onnx"] = b"FAKE-REC-ONNX-" + version.encode("utf-8")
    if include_license:
        files[f"{prefix}LICENSE"] = (ROOT / "LICENSE").read_bytes()
    if include_notice:
        files[f"{prefix}NOTICE"] = (ROOT / "NOTICE").read_bytes()
    files[f"{prefix}PRIVACY.md"] = (ROOT / "PRIVACY.md").read_bytes()
    if extra_files:
        files.update(extra_files)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return dest, updater.sha256_file(dest)


class ConfigTransferTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = self.root / "config.json"
        self.data = self.root / "data"
        self.data.mkdir(parents=True, exist_ok=True)
        # Seed fictitious config, chat archive, embeddings, contact profile & style stats
        self.cfg.write_text(json.dumps({
            "schema": 2,
            "lang": "ko",
            "check_update": False,
            "debug_view": True,
            "persona": "## 我是谁\n虚构测试人设，话少直白",
            "context_note": "虚构室友",
            "context": 12,
            "auto_learn": True,
            "memory_enabled": True,
            "semantic_enabled": False,
            "backfill_pages": 15,
            "archive_limit": 800,
            "summary_every": 25,
            "retrieval_top_k": 3,
            "jev_provider": "openrouter",
            "jev_model": "typesafe/jev-1.13",
            "draft_provider": "custom_openai",
            "draft_model": "demo-chat-model",
            "draft_base_url": "https://api.example.invalid/v1",
            "thinking": True,
            "draft_effort": "low",
            "embedding_model": "baai/bge-m3",
        }, ensure_ascii=False), encoding="utf-8")
        # Fictitious chat archive & embeddings that MUST NEVER be exported
        (self.data / "archive").mkdir(parents=True, exist_ok=True)
        (self.data / "archive" / "demo_chat.json").write_text(json.dumps({
            "chat": "虚构好友甲",
            "messages": [{"id": 1, "who": "her", "text": "这是一条绝不能导出的虚构聊天正文"}],
            "summary": {"text": "虚构历史摘要绝不能导出"},
        }, ensure_ascii=False), encoding="utf-8")
        (self.data / "embeddings").mkdir(parents=True, exist_ok=True)
        (self.data / "embeddings" / "demo_chat.json").write_text('{"vectors":[[0.1,0.2]]}', encoding="utf-8")
        # Fictitious contact profile & numeric style stats
        profiles = Profiles(self.data)
        profiles.save(Contact("wechat", "虚构好友甲"), "大学同学", {"relationship": "朋友", "tone": "轻松"})
        prefs = Preferences(self.data)
        prefs.resume(("wechat", "虚构好友甲", ""))
        prefs.confirm(("wechat", "虚构好友甲", ""), "casual", "好的呀")
        auto = AutoPreferences(self.data)
        auto._add(("wechat", "虚构好友甲", ""), "", "casual", {
            "samples": 1, "chars": 3, "sentences": 1, "emoji": 0, "其他结尾": 1, "same": 1,
        })

    def test_default_export_excludes_secrets_samples_and_chat_archive(self):
        out = self.root / "exported.json"
        fake_env = {
            "JEV_API_KEY": "sk-live-fakejevsecret1234567890",
            "LLM_API_KEY": "sk-live-fakellmsecret1234567890",
            "OPENROUTER_API_KEY": "sk-or-v1-fakeopenrouter9876543210",
            "DEEPSEEK_API_KEY": "sk-fakedeepseeksecret1234567890",
        }
        with patch.dict(os.environ, fake_env, clear=False):
            meta = config_transfer.export_config(out, root_dir=self.root)
        raw_text = out.read_text(encoding="utf-8")
        bundle = json.loads(raw_text)

        self.assertEqual(bundle["format"], config_transfer.BUNDLE_FORMAT)
        self.assertEqual(bundle["format_version"], config_transfer.FORMAT_VERSION)
        self.assertEqual(bundle["scopes"], list(config_transfer.DEFAULT_SCOPES))
        self.assertEqual(meta["scopes"], list(config_transfer.DEFAULT_SCOPES))
        self.assertTrue(bundle["compatibility"]["archive_backup_compatible"])
        self.assertEqual(bundle["compatibility"]["archive_encryption_hook"], "issue-18-external")
        self.assertEqual(bundle["compatibility"]["excluded_by_policy"], list(config_transfer.EXCLUDED_BY_POLICY))

        # No secrets, no chat archive text, no profiles/style stats by default
        for secret in fake_env.values():
            self.assertNotIn(secret, raw_text)
        self.assertNotIn("绝不能导出的虚构聊天正文", raw_text)
        self.assertNotIn("虚构历史摘要绝不能导出", raw_text)
        self.assertNotIn("contact_profiles", bundle["payload"])
        self.assertNotIn("style_stats", bundle["payload"])
        self.assertEqual(bundle["payload"]["models"]["draft_model"], "demo-chat-model")

    def test_selective_scope_export_and_import_preserves_unselected_and_archive(self):
        out = self.root / "models_only.json"
        config_transfer.export_config(out, scopes=[config_transfer.SCOPE_MODELS], root_dir=self.root)
        bundle = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(bundle["scopes"], [config_transfer.SCOPE_MODELS])

        # Target installation has its own general/reply config and chat archive
        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (target / "config.json").write_text(json.dumps({
            "schema": 2,
            "lang": "zh",
            "persona": "目标机原有人设",
            "context_note": "目标机原有备注",
            "context": 18,
            "draft_provider": "deepseek",
            "draft_model": "old-model",
        }, ensure_ascii=False), encoding="utf-8")
        (target / "data" / "archive").mkdir(parents=True, exist_ok=True)
        archive_file = target / "data" / "archive" / "keep.json"
        archive_file.write_text('{"chat":"保留","messages":[{"id":1,"who":"her","text":"原文"}]}', encoding="utf-8")

        preview = config_transfer.preview_import(out)
        self.assertEqual(preview["selected_scopes"], [config_transfer.SCOPE_MODELS])

        result = config_transfer.import_config(out, root_dir=target)
        self.assertFalse(result["secrets_modified"])
        self.assertFalse(result["archive_modified"])
        self.assertTrue(Path(result["backup_dir"]).is_dir())

        updated = json.loads((target / "config.json").read_text(encoding="utf-8"))
        # Models scope updated
        self.assertEqual(updated["draft_provider"], "custom_openai")
        self.assertEqual(updated["draft_model"], "demo-chat-model")
        self.assertEqual(updated["draft_effort"], "low")
        # Unselected general & reply scopes preserved
        self.assertEqual(updated["lang"], "zh")
        self.assertEqual(updated["persona"], "目标机原有人设")
        self.assertEqual(updated["context"], 18)
        # Chat archive untouched
        self.assertIn("原文", archive_file.read_text(encoding="utf-8"))

    def test_optional_profiles_and_style_stats_roundtrip(self):
        out = self.root / "full_optional.json"
        config_transfer.export_config(out, scopes=list(config_transfer.ALL_SCOPES), root_dir=self.root)
        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config_transfer.import_config(out, root_dir=target)
        self.assertEqual(len(Profiles(target / "data").entries()), 1)
        self.assertTrue(Preferences(target / "data").stats(("wechat", "虚构好友甲", "")))
        self.assertTrue(AutoPreferences(target / "data").stats(("wechat", "虚构好友甲", "")))

    def test_blocks_secrets_in_url_fields_and_tampered_bundles(self):
        # 1) URL containing embedded credentials or query token blocked on export
        for bad_url in (
            "https://user:pass@api.example.invalid/v1",
            "https://api.example.invalid/v1?api_key=demo123456",
            "https://api.example.invalid/v1/sk-proj-secretvalue1234567890",
        ):
            with self.subTest(bad_url=bad_url):
                data = json.loads(self.cfg.read_text(encoding="utf-8"))
                data["draft_base_url"] = bad_url
                self.cfg.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                with self.assertRaises(config_transfer.ConfigTransferError):
                    config_transfer.export_config(self.root / "bad.json", root_dir=self.root)

        # Restore clean URL and export a valid bundle
        data = json.loads(self.cfg.read_text(encoding="utf-8"))
        data["draft_base_url"] = "https://api.example.invalid/v1"
        self.cfg.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        good = self.root / "good.json"
        config_transfer.export_config(good, root_dir=self.root)

        # 2) Tampered payload fails SHA-256 verification
        tampered = json.loads(good.read_text(encoding="utf-8"))
        tampered["payload"]["general"]["lang"] = "zh"
        tampered_path = self.root / "tampered.json"
        tampered_path.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(config_transfer.ConfigTransferError, "sha256"):
            config_transfer.import_config(tampered_path, root_dir=self.root)

        # 3) Future format version rejected
        future = json.loads(good.read_text(encoding="utf-8"))
        future["format_version"] = 99
        future_path = self.root / "future.json"
        future_path.write_text(json.dumps(future, ensure_ascii=False), encoding="utf-8")
        with self.assertRaisesRegex(config_transfer.ConfigTransferError, "版本"):
            config_transfer.import_config(future_path, root_dir=self.root)

        # 4) Bundle carrying forbidden secret or chat messages rejected even with recomputed hash
        poisoned = json.loads(good.read_text(encoding="utf-8"))
        poisoned["payload"]["general"]["llm_api_key"] = "sk-proj-fake1234567890abcdef"
        poisoned["sha256"] = config_transfer._canonical_digest(1, poisoned["scopes"], poisoned["payload"])
        poisoned_path = self.root / "poisoned.json"
        poisoned_path.write_text(json.dumps(poisoned, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(config_transfer.ConfigTransferError):
            config_transfer.import_config(poisoned_path, root_dir=self.root)

        # 5) Raw samples list rejected
        sample_bundle = json.loads(good.read_text(encoding="utf-8"))
        sample_bundle["payload"]["reply"]["samples"] = ["对方：在吗", "我：在的"]
        sample_bundle["sha256"] = config_transfer._canonical_digest(1, sample_bundle["scopes"], sample_bundle["payload"])
        sample_path = self.root / "samples.json"
        sample_path.write_text(json.dumps(sample_bundle, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(config_transfer.ConfigTransferError):
            config_transfer.import_config(sample_path, root_dir=self.root)

    def test_legacy_v1_import_migrates_and_backs_up(self):
        legacy_src = self.root / "legacy_v1.json"
        legacy_src.write_text(json.dumps({
            "relationship": "friends",
            "style": "短句不爱打句号",
            "context": 14,
            "draft_provider": "deepseek",
            "draft_model": "deepseek-flash",
        }, ensure_ascii=False), encoding="utf-8")

        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (target / "config.json").write_text(json.dumps({
            "relationship": "colleagues",
            "style": "客气点",
        }, ensure_ascii=False), encoding="utf-8")

        res = config_transfer.import_config(legacy_src, root_dir=target)
        self.assertTrue(res["legacy_migrated"])
        migrated = json.loads((target / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(migrated["schema"], 2)
        self.assertEqual(migrated["context_note"], "朋友")
        self.assertIn("短句不爱打句号", migrated["persona"])
        self.assertNotIn("relationship", migrated)
        self.assertNotIn("style", migrated)
        self.assertTrue((target / "config.json.bak-v1").is_file())

    def test_mid_import_write_failure_rolls_back_atomically(self):
        out = self.root / "all.json"
        config_transfer.export_config(out, scopes=[
            config_transfer.SCOPE_GENERAL,
            config_transfer.SCOPE_PROFILES,
        ], root_dir=self.root)

        target = Path(self.enterContext(tempfile.TemporaryDirectory()))
        orig_cfg = json.dumps({"schema": 2, "lang": "zh", "persona": "保持原状"}, ensure_ascii=False)
        (target / "config.json").write_text(orig_cfg, encoding="utf-8")

        real_write = config_transfer._atomic_write_json
        calls = {"n": 0}

        def fail_second(path, data):
            calls["n"] += 1
            if calls["n"] == 2:
                raise OSError("simulated disk full")
            return real_write(path, data)

        with patch.object(config_transfer, "_atomic_write_json", side_effect=fail_second):
            with self.assertRaisesRegex(config_transfer.ConfigTransferError, "自动回滚"):
                config_transfer.import_config(out, root_dir=target)

        # config.json restored exactly to pre-import content, profiles not half-written
        self.assertEqual((target / "config.json").read_text(encoding="utf-8"), orig_cfg)
        self.assertFalse((target / "data" / "contact_profiles.json").exists())

    def test_settings_atomic_save_preserves_existing_file_on_replace_error(self):
        before = self.cfg.read_text(encoding="utf-8")
        with patch.object(settings, "_CONFIG", str(self.cfg)), \
             patch.object(settings, "_set_key", lambda *a: None), \
             patch.object(settings, "_notify_env", lambda: None), \
             patch.object(settings, "_read_env", lambda *a: ""), \
             patch.object(settings, "_get_key", lambda *a: ""), \
             patch("os.replace", side_effect=OSError("simulated replace error")):
            with self.assertRaises(OSError):
                settings.save(context_n=9)
        self.assertEqual(self.cfg.read_text(encoding="utf-8"), before)
        leftovers = [p for p in self.root.iterdir() if p.name.startswith(".config.")]
        self.assertEqual(leftovers, [])


class UpdaterAndRollbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pkg_v1, self.sha_v1 = _make_release_zip(self.tmp / "pkg" / "EQReply-v1.5.6-windows-x64.zip", version="1.5.6")
        self.pkg_v2, self.sha_v2 = _make_release_zip(self.tmp / "pkg" / "EQReply-v1.9.0-windows-x64.zip", version="1.9.0")
        self.install_dir = self.tmp / "install"

    def _seed_user_data(self):
        (self.install_dir / "config.json").write_text(
            json.dumps({"schema": 2, "persona": "用户原有人设", "context": 16}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.install_dir / "config.json.bak-v1").write_text('{"relationship":"friends"}', encoding="utf-8")
        archive_dir = self.install_dir / "data" / "archive"
        archive_dir.mkdir(parents=True, exist_ok=True)
        (archive_dir / "chat1.json").write_text(
            json.dumps({"chat": "虚构联系人", "messages": [{"id": 1, "who": "her", "text": "保留的旧消息"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.install_dir / "data" / "contact_profiles.json").write_text('{"version":1,"profiles":{}}', encoding="utf-8")

    def test_fresh_install_upgrade_and_manual_rollback_preserve_user_data_and_legal_files(self):
        # 1) Fresh install v1.5.6
        res1 = updater.install_package(self.pkg_v1, self.install_dir, expected_sha256=self.sha_v1, version="1.5.6")
        self.assertEqual(res1["mode"], "fresh_install")
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), b"MZ-FAKE-EQREPLY-1.5.6")
        self.assertTrue((self.install_dir / "LICENSE").is_file())
        self.assertTrue((self.install_dir / "NOTICE").is_file())

        # Populate user config & data
        self._seed_user_data()

        personal = self.install_dir / "个人笔记.txt"
        personal.write_bytes(b"keep")
        # 2) Overwrite upgrade v1.5.6 -> v1.9.0
        res2 = updater.upgrade_installation(
            self.pkg_v2, self.install_dir, expected_sha256=self.sha_v2, target_version="1.9.0"
        )
        self.assertEqual(personal.read_bytes(), b"keep")
        self.assertEqual(res2["mode"], "overwrite_upgrade")
        self.assertEqual(res2["previous_version"], "1.5.6")
        self.assertEqual(res2["version"], "1.9.0")
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), b"MZ-FAKE-EQREPLY-1.9.0")
        # User config, bak-v1, archives and legal files all preserved
        self.assertEqual(json.loads((self.install_dir / "config.json").read_text(encoding="utf-8"))["persona"], "用户原有人设")
        self.assertTrue((self.install_dir / "config.json.bak-v1").is_file())
        self.assertIn("保留的旧消息", (self.install_dir / "data" / "archive" / "chat1.json").read_text(encoding="utf-8"))
        self.assertTrue((self.install_dir / "LICENSE").is_file())
        self.assertTrue((self.install_dir / "NOTICE").is_file())

        # Simulate user generating a new archive while on v1.9.0
        new_archive = self.install_dir / "data" / "archive" / "chat2_v19.json"
        new_archive.write_text('{"chat":"新会话","messages":[{"id":1,"who":"her","text":"升级后的新记录"}]}', encoding="utf-8")

        # 3) Manual rollback v1.9.0 -> v1.5.6
        rb = updater.rollback_installation(self.install_dir)
        self.assertEqual(personal.read_bytes(), b"keep")
        self.assertEqual(rb["restored_version"], "1.5.6")
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), b"MZ-FAKE-EQREPLY-1.5.6")
        self.assertTrue((self.install_dir / "LICENSE").is_file())
        self.assertTrue((self.install_dir / "NOTICE").is_file())
        # Both old and post-upgrade user data preserved!
        self.assertEqual(json.loads((self.install_dir / "config.json").read_text(encoding="utf-8"))["persona"], "用户原有人设")
        self.assertTrue(new_archive.is_file())

    def test_rejects_corrupt_wrong_hash_zipslip_missing_legal_and_user_overwrite_packages(self):
        updater.install_package(self.pkg_v1, self.install_dir, expected_sha256=self.sha_v1, version="1.5.6")
        self._seed_user_data()
        before_exe = (self.install_dir / updater.EXECUTABLE_NAME).read_bytes()

        # Wrong SHA-256
        with self.assertRaisesRegex(updater.PackageVerificationError, "SHA-256"):
            updater.upgrade_installation(self.pkg_v2, self.install_dir, expected_sha256="0" * 64, target_version="1.9.0")

        # Corrupted / truncated ZIP
        corrupt = self.tmp / "corrupt.zip"
        corrupt.write_bytes(self.pkg_v2.read_bytes()[:64])
        with self.assertRaises(updater.PackageVerificationError):
            updater.upgrade_installation(corrupt, self.install_dir, expected_sha256=updater.sha256_file(corrupt))

        # Zip Slip path traversal
        slip = self.tmp / "slip.zip"
        with zipfile.ZipFile(slip, "w") as zf:
            zf.writestr("jev-chat-windows/jev-chat-windows.exe", b"x")
            zf.writestr("jev-chat-windows/LICENSE", b"MIT")
            zf.writestr("jev-chat-windows/NOTICE", b"NOTICE")
            zf.writestr("../../outside.txt", b"evil")
        with self.assertRaisesRegex(updater.PackageVerificationError, "Zip Slip"):
            updater.upgrade_installation(slip, self.install_dir, expected_sha256=updater.sha256_file(slip))

        # Missing LICENSE / NOTICE
        no_legal, sha_no_legal = _make_release_zip(self.tmp / "no_legal.zip", version="1.9.0", include_notice=False)
        with self.assertRaisesRegex(updater.PackageVerificationError, "NOTICE"):
            updater.upgrade_installation(no_legal, self.install_dir, expected_sha256=sha_no_legal)

        # Package trying to overwrite config.json
        with_cfg, sha_cfg = _make_release_zip(
            self.tmp / "with_cfg.zip",
            version="1.9.0",
            extra_files={"jev-chat-windows/config.json": b'{"persona":"hijack"}'},
        )
        with self.assertRaisesRegex(updater.PackageVerificationError, "用户数据"):
            updater.upgrade_installation(with_cfg, self.install_dir, expected_sha256=sha_cfg)

        # Existing installation remained 100% untouched
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), before_exe)

    def test_download_interruption_cleans_up_partial_files(self):
        dl_dir = self.tmp / "downloads"
        raw = self.pkg_v2.read_bytes()

        # 1) Mid-stream ConnectionResetError
        class _DroppingStream:
            headers = {"Content-Length": str(len(raw))}

            def __init__(self):
                self._sent = False

            def read(self, n=-1):
                if not self._sent:
                    self._sent = True
                    return raw[:512]
                raise ConnectionResetError("network dropped")

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        with self.assertRaises(updater.DownloadInterruptedError):
            updater.download_package(
                "https://example.invalid/update.zip",
                dl_dir,
                filename="eqreply.zip",
                expected_sha256=self.sha_v2,
                opener=lambda req, timeout=15: _DroppingStream(),
            )
        self.assertEqual(list(dl_dir.iterdir()), [])

        # 2) Truncated stream (short read vs Content-Length)
        class _TruncatedStream:
            headers = {"Content-Length": str(len(raw))}

            def __init__(self):
                self._bio = BytesIO(raw[: len(raw) // 2])

            def read(self, n=-1):
                return self._bio.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        with self.assertRaisesRegex(updater.DownloadInterruptedError, "不完整"):
            updater.download_package(
                "https://example.invalid/update.zip",
                dl_dir,
                filename="eqreply.zip",
                expected_sha256=self.sha_v2,
                opener=lambda req, timeout=15: _TruncatedStream(),
            )
        self.assertEqual(list(dl_dir.iterdir()), [])

        # 3) Explicit cancellation
        cancel = threading.Event()
        cancel.set()

        class _GoodStream:
            headers = {"Content-Length": str(len(raw))}

            def __init__(self):
                self._bio = BytesIO(raw)

            def read(self, n=-1):
                return self._bio.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        with self.assertRaisesRegex(updater.DownloadInterruptedError, "已取消"):
            updater.download_package(
                "https://example.invalid/update.zip",
                dl_dir,
                filename="eqreply.zip",
                expected_sha256=self.sha_v2,
                cancel_event=cancel,
                opener=lambda req, timeout=15: _GoodStream(),
            )
        self.assertEqual(list(dl_dir.iterdir()), [])

        # 4) Successful download verifies SHA-256 and leaves clean zip only
        saved = updater.download_package(
            "https://example.invalid/update.zip",
            dl_dir,
            filename="eqreply.zip",
            expected_sha256=self.sha_v2,
            expected_size=len(raw),
            opener=lambda req, timeout=15: _GoodStream(),
        )
        self.assertEqual(saved, dl_dir / "eqreply.zip")
        self.assertEqual(updater.sha256_file(saved), self.sha_v2)

    def test_mid_upgrade_failure_triggers_automatic_rollback(self):
        updater.install_package(self.pkg_v1, self.install_dir, expected_sha256=self.sha_v1, version="1.5.6")
        self._seed_user_data()
        before_exe = (self.install_dir / updater.EXECUTABLE_NAME).read_bytes()
        before_cfg = (self.install_dir / "config.json").read_text(encoding="utf-8")

        real_move = updater._move_entry

        def fail_on_new_exe(src: Path, dst: Path):
            if dst.parent == self.install_dir and dst.name == updater.EXECUTABLE_NAME and updater.STAGING_PREFIX in str(src):
                raise PermissionError("simulated file lock during swap")
            return real_move(src, dst)

        with patch.object(updater, "_move_entry", side_effect=fail_on_new_exe):
            with self.assertRaisesRegex(updater.UpgradeRollbackError, "自动回退"):
                updater.upgrade_installation(
                    self.pkg_v2, self.install_dir, expected_sha256=self.sha_v2, target_version="1.9.0"
                )

        # Old version fully restored, staging cleaned, user config & data intact
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), before_exe)
        self.assertEqual((self.install_dir / "config.json").read_text(encoding="utf-8"), before_cfg)
        self.assertTrue((self.install_dir / "LICENSE").is_file())
        self.assertTrue((self.install_dir / "NOTICE").is_file())
        self.assertFalse([p for p in self.install_dir.iterdir() if p.name.startswith(updater.STAGING_PREFIX)])

    def test_partial_rollback_copy_failure_keeps_current_version(self):
        updater.install_package(self.pkg_v1, self.install_dir, expected_sha256=self.sha_v1)
        updater.upgrade_installation(self.pkg_v2, self.install_dir, expected_sha256=self.sha_v2)
        def interrupted(src, dst):
            dst.mkdir()
            (dst / "partial.tmp").write_bytes(b"partial")
            raise OSError("simulated interruption")
        with patch.object(updater.shutil, "copytree", side_effect=interrupted):
            with self.assertRaises(updater.UpgradeRollbackError):
                updater.rollback_installation(self.install_dir)
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), b"MZ-FAKE-EQREPLY-1.9.0")
        self.assertFalse((self.install_dir / "_internal" / "partial.tmp").exists())
        updater.rollback_installation(self.install_dir)
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), b"MZ-FAKE-EQREPLY-1.5.6")

    def test_corrupted_rollback_snapshot_is_rejected_without_damaging_current_install(self):
        updater.install_package(self.pkg_v1, self.install_dir, expected_sha256=self.sha_v1, version="1.5.6")
        res2 = updater.upgrade_installation(
            self.pkg_v2, self.install_dir, expected_sha256=self.sha_v2, target_version="1.9.0"
        )
        rb_exe = self.install_dir / updater.ROLLBACK_DIR / res2["rollback_id"] / "payload" / updater.EXECUTABLE_NAME
        rb_exe.write_bytes(b"TAMPERED-SNAPSHOT")
        with self.assertRaisesRegex(updater.UpdaterError, "损坏"):
            updater.rollback_installation(self.install_dir)
        # Current v1.9.0 install remains completely intact
        self.assertEqual((self.install_dir / updater.EXECUTABLE_NAME).read_bytes(), b"MZ-FAKE-EQREPLY-1.9.0")

    def test_cli_updater_and_config_transfer_end_to_end(self):
        env = os.environ.copy()
        inst = self.tmp / "cli_install"
        # CLI install
        r1 = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "app.updater", "install",
             str(self.pkg_v1), str(inst), "--sha256", self.sha_v1, "--version", "1.5.6"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        # Seed config & export via CLI
        (inst / "config.json").write_text(json.dumps({"schema": 2, "persona": "CLI虚构", "context": 11}, ensure_ascii=False), encoding="utf-8")
        exp_file = self.tmp / "cli_export.json"
        r2 = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "app.config_transfer", "export",
             str(exp_file), "--root", str(inst)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        # CLI upgrade & rollback
        r3 = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "app.updater", "upgrade",
             str(self.pkg_v2), str(inst), "--sha256", self.sha_v2, "--version", "1.9.0"],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        r4 = subprocess.run(
            [sys.executable, "-X", "utf8", "-m", "app.updater", "rollback", str(inst)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, encoding="utf-8", timeout=20, check=False,
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertEqual(json.loads(r4.stdout)["restored_version"], "1.5.6")
        self.assertEqual(json.loads((inst / "config.json").read_text(encoding="utf-8"))["persona"], "CLI虚构")

    def test_release_check_and_sha256_parser(self):
        digest = "a" * 64
        text = f"# checksums\n{digest}  EQReply-v1.9.0-windows-x64.zip\n"
        self.assertEqual(update.parse_sha256_text(text, "EQReply-v1.9.0-windows-x64.zip"), digest)

        payload = {
            "tag_name": "v1.9.0",
            "html_url": "https://github.com/li20240713/EQReply/releases/tag/v1.9.0",
            "assets": [
                {
                    "name": "EQReply-v1.9.0-windows-x64.zip",
                    "browser_download_url": "https://example.invalid/EQReply-v1.9.0-windows-x64.zip",
                    "size": 123456,
                    "digest": f"sha256:{digest}",
                },
                {
                    "name": "EQReply-v1.9.0-windows-x64.zip.sha256",
                    "browser_download_url": "https://example.invalid/EQReply-v1.9.0-windows-x64.zip.sha256",
                },
            ],
        }
        with patch("urllib.request.urlopen", lambda *a, **k: BytesIO(json.dumps(payload).encode("utf-8"))):
            info = update.check_release("1.5.6")
        self.assertIsNotNone(info)
        self.assertEqual(info.version, "1.9.0")
        self.assertEqual(info.sha256, digest)
        self.assertEqual(info.asset_name, "EQReply-v1.9.0-windows-x64.zip")

    def test_handoff_script_generation(self):
        script = updater.write_update_handoff_script(
            self.tmp / "apply_update.ps1",
            python_exe=sys.executable,
            package_path=self.pkg_v2,
            install_dir=self.install_dir,
            expected_sha256=self.sha_v2,
            target_version="1.9.0",
            wait_pid=999999,
            relaunch_exe=self.install_dir / updater.EXECUTABLE_NAME,
        )
        content = script.read_text(encoding="utf-8")
        self.assertIn("app.updater upgrade", content)
        self.assertIn(self.sha_v2, content)
        self.assertIn("WaitPid = 999999", content)


class CleanWindowsEnvTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_ocr_environment_detection_and_missing_dependency_guidance(self):
        # 1) Live check in current venv (offline, no engine init needed here)
        res = windows_env.check_ocr_environment(ROOT, probe_engine=False)
        self.assertTrue(res.ok, f"OCR check failed: {res}")
        self.assertIn(res.backend, ("rapidocr", "rapidocr_onnxruntime"))
        self.assertGreaterEqual(len(res.models_found), 2)

        # 2) Simulated clean machine missing rapidocr & onnxruntime
        with patch("importlib.util.find_spec", return_value=None):
            missing_res = windows_env.check_ocr_environment(self.tmp, probe_engine=False)
        self.assertFalse(missing_res.ok)
        self.assertIn("rapidocr", missing_res.missing)
        self.assertIn("onnxruntime", missing_res.missing)
        self.assertTrue(missing_res.guidance)

        # 3) Missing winsdk degrades gracefully in app.ocr_windows
        from app import ocr_windows
        with patch.object(ocr_windows, "OcrEngine", None):
            self.assertFalse(ocr_windows.available())
            with self.assertRaises(RuntimeError):
                ocr_windows.WindowsOcr()

    def test_verify_installation_checks_legal_files_and_user_data(self):
        pkg, sha = _make_release_zip(self.tmp / "rel.zip", version="1.9.0")
        install_dir = self.tmp / "app"
        updater.install_package(pkg, install_dir, expected_sha256=sha, version="1.9.0")
        ok_res = windows_env.verify_installation(install_dir, require_exe=True, check_ocr_models=True)
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertTrue(ok_res["legal_files"]["LICENSE"])
        self.assertTrue(ok_res["legal_files"]["NOTICE"])

        # Removing NOTICE fails verification
        (install_dir / "NOTICE").unlink()
        bad_res = windows_env.verify_installation(install_dir, require_exe=True, check_ocr_models=True)
        self.assertFalse(bad_res["ok"])
        self.assertFalse(bad_res["legal_files"]["NOTICE"])

    @unittest.skipUnless(sys.platform == "win32", "Windows .lnk shortcut test")
    def test_windows_shortcut_create_inspect_and_repair_in_temp_dir(self):
        exe_old = self.tmp / "old_dir" / updater.EXECUTABLE_NAME
        exe_new = self.tmp / "new_dir" / updater.EXECUTABLE_NAME
        exe_old.parent.mkdir(parents=True, exist_ok=True)
        exe_new.parent.mkdir(parents=True, exist_ok=True)
        exe_old.write_bytes(b"old-exe")
        exe_new.write_bytes(b"new-exe")
        lnk = self.tmp / "shortcuts" / "EQReply 演示.lnk"

        created = windows_env.create_shortcut(lnk, exe_old, icon_path=ROOT / "docs" / "icon.ico")
        self.assertTrue(created["exists"])
        self.assertTrue(created["target_exists"])
        self.assertEqual(os.path.normcase(created["target_path"]), os.path.normcase(str(exe_old.resolve())))

        # Simulate old binary moved/deleted -> check detects broken shortcut
        exe_old.unlink()
        checked = windows_env.verify_or_repair_shortcut(lnk, exe_new, repair=False)
        self.assertEqual(checked["status"], "broken")

        # Repair shortcut to point to new target
        repaired = windows_env.verify_or_repair_shortcut(lnk, exe_new, icon_path=ROOT / "docs" / "icon.ico", repair=True)
        self.assertEqual(repaired["status"], "repaired")
        self.assertTrue(repaired["repaired"])
        self.assertEqual(
            os.path.normcase(repaired["shortcut"]["target_path"]),
            os.path.normcase(str(exe_new.resolve())),
        )
        # Re-verify reports valid with no repair needed
        recheck = windows_env.verify_or_repair_shortcut(lnk, exe_new, repair=True)
        self.assertEqual(recheck["status"], "valid")
        self.assertFalse(recheck["repaired"])

    @unittest.skipUnless(sys.platform == "win32", "Windows cross-process single-instance wake test")
    def test_cross_process_single_instance_lock_and_wake(self):
        from app.instance import Instance

        name = "Local\\EQReply.CrossProc." + uuid4().hex
        with Instance(name) as primary:
            self.assertTrue(primary.primary)
            self.assertFalse(primary.requested())

            # Spawn a real secondary process that acquires the same event name
            env = os.environ.copy()
            env["EQREPLY_INSTANCE_NAME"] = name
            code = (
                "from app.instance import Instance; "
                "inst = Instance(); "
                "raise SystemExit(0 if not inst.primary else 2)"
            )
            completed = subprocess.run(
                [sys.executable, "-X", "utf8", "-c", code],
                cwd=str(ROOT),
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(completed.returncode, 0, completed.stderr)
            # Primary process receives the wake event
            self.assertTrue(primary.wait_requested(1000))
            self.assertFalse(primary.requested())

        # After primary exits/closes, a new process becomes primary
        with Instance(name) as restarted:
            self.assertTrue(restarted.primary)

    def test_main_preflight_and_startup_check_subprocesses(self):
        env = os.environ.copy()
        env["QT_QPA_PLATFORM"] = "offscreen"
        env["EQREPLY_INSTANCE_NAME"] = "Local\\EQReply.SubprocTest." + uuid4().hex

        pre = subprocess.run(
            [sys.executable, "-X", "utf8", "main.py", "--preflight-check"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            check=False,
        )
        self.assertEqual(pre.returncode, 0, pre.stderr)
        pre_data = json.loads(pre.stdout)
        self.assertTrue(pre_data["ok"])
        self.assertTrue(pre_data["install"]["legal_files"]["LICENSE"])
        self.assertTrue(pre_data["install"]["legal_files"]["NOTICE"])

        startup = subprocess.run(
            [sys.executable, "-X", "utf8", "main.py", "--startup-check"],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
        self.assertEqual(startup.returncode, 0, startup.stderr)

    def test_packaging_spec_and_build_script_preserve_new_modules_and_notices(self):
        spec_text = (ROOT / "jev.spec").read_text(encoding="utf-8")
        for mod in ("app.config_transfer", "app.updater", "app.windows_env", "app.instance"):
            self.assertIn(f'"{mod}"', spec_text)
        bat_text = (ROOT / "build.bat").read_text(encoding="ascii")
        self.assertIn("LICENSE", bat_text)
        self.assertIn("NOTICE", bat_text)
        wf_text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertIn(".sha256", wf_text)
        self.assertIn("app.updater verify", wf_text)

    def test_overlay_settings_config_transfer_actions_wiring(self):
        from app import overlay as overlay_mod

        ui = overlay_mod.Overlay.__new__(overlay_mod.Overlay)
        ui.win = None
        feedbacks = []
        reloaded = []
        ui._settings_feedback = lambda text, error=False: feedbacks.append((text, error))
        ui._load_settings = lambda: reloaded.append(True)
        ui._choose_transfer_scopes = lambda **kw: [config_transfer.SCOPE_GENERAL, config_transfer.SCOPE_MODELS]

        export_path = self.tmp / "ui_exported.json"
        cfg_file = self.tmp / "config.json"
        cfg_file.write_text(json.dumps({
            "schema": 2, "lang": "zh", "draft_provider": "deepseek", "draft_model": "deepseek-flash",
        }, ensure_ascii=False), encoding="utf-8")

        with patch.object(settings, "_ROOT", str(self.tmp)), \
             patch.object(settings, "_CONFIG", str(cfg_file)), \
             patch.object(overlay_mod.QFileDialog, "getSaveFileName", return_value=(str(export_path), "JSON (*.json)"), create=True), \
             patch.object(overlay_mod.QFileDialog, "getOpenFileName", return_value=(str(export_path), "JSON (*.json)"), create=True):
            ui._export_config()
            self.assertTrue(export_path.is_file())
            self.assertFalse(feedbacks[-1][1])
            ui._import_config()
            self.assertFalse(feedbacks[-1][1])
            self.assertEqual(len(reloaded), 1)


if __name__ == "__main__":
    unittest.main()
