# -*- coding: utf-8 -*-
"""个人回复样本库（V1.6 / #11）全量离线回归测试。

全程使用虚构对话、临时存档、模拟加密器与无头 Qt（QT_QPA_PLATFORM=offscreen），
并显式封禁网络 socket 连接，确保不依赖真实微信或外部接口。
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from queue import Queue
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

import main
from app import config_transfer, settings
from app.samplewin import ReplySampleDialog
from core import archive_crypto, archive_migration
from core.reply_preferences import AutoPreferences
from core.reply_samples import (
    CONSENT_DISCLOSURE,
    ReplySampleStore,
    SAFE_SCENES,
    SampleRecord,
    detect_sensitive_reason,
    is_unknown_or_invalid_identity,
    normalize_contact_key,
)


class ReplySamplesCoreTests(unittest.TestCase):
    def test_draft_samples_require_matching_consent(self):
        import main
        from core import sample_retrieval as sr
        import tempfile
        with tempfile.TemporaryDirectory() as root:
            store = ReplySampleStore(root, enabled=True)
            for i, reply in enumerate(["刚下班呢", "窝家里呢", "摸鱼呢", "刚吃完饭", "在家打游戏"]):
                store.record_pair(app="wechat", contact_key="模拟好友", incoming="在干嘛" + "呀"*i, reply=reply)
            msgs = [("her", "在干嘛呀", None)]
            scene = main.scenario(msgs, None, 10)
            info = sr.build_outbound_disclosure("deepseek", app="wechat", contact_key="模拟好友", scene=scene)
            job = dict(title="模拟好友", msgs=msgs, keep=10,
                       sample_request=("wechat", scene, sr.confirm_outbound_consent(info)))
            with patch.object(main, "get_reply_samples", return_value=store):
                self.assertIn("<personal_style_samples>", main.sample_hint(job, "deepseek", "", ""))
                self.assertFalse(main.sample_hint(job, "openai", "", ""))
                self.assertFalse(main.sample_hint(job, "deepseek", "other-model", ""))
                store.pause()
                self.assertFalse(main.sample_hint(job, "deepseek", "", ""))


    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("禁止联网")))
        self.enterContext(patch.object(settings, "_CONFIG", str(Path(self.root) / "config.json")))
        self.enterContext(patch.object(settings, "data_dir", return_value=self.root))

    def _make_store(self, *, enabled: bool = False, paused: bool = False) -> ReplySampleStore:
        return ReplySampleStore(self.root, enabled=enabled, paused=paused)

    # ------------------------------------------------------------------
    # 1. 默认关闭、独立授权、零写入、暂停/恢复与说明完整性
    # ------------------------------------------------------------------

    def test_default_off_zero_write_and_independent_from_auto_learn(self):
        # settings 默认关闭，且开启 auto_learn 绝不影响 reply_samples_enabled
        self.assertFalse(settings.reply_samples_enabled())
        self.assertFalse(settings.reply_samples_paused())
        settings.save(auto_learn_on=True)
        self.assertTrue(settings.auto_learn())
        self.assertFalse(settings.reply_samples_enabled())

        store = self._make_store()  # 默认 enabled=False
        self.assertFalse(store.is_authorized())
        self.assertFalse(store.is_collecting())
        res = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末一起去喝咖啡吗",
            reply="好呀，周六下午我有空",
        )
        self.assertFalse(res.recorded)
        self.assertEqual(res.reason, "consent_disabled")
        self.assertEqual(store.list_samples(), [])
        self.assertEqual(store.count_samples(), 0)
        self.assertEqual(store.query_samples("wechat", "wechat:模拟甲", "invite"), [])
        # 严格零写入：既不创建样本文件，也不创建 samples 目录
        self.assertFalse(store.samples_dir.exists())
        self.assertFalse(store.path.exists())
        self.assertFalse(store.index_path.exists())

    def test_disclosure_and_pause_resume_revoke_lifecycle(self):
        info = ReplySampleStore.disclosure_info()
        for key in ("default_state", "collection_scope", "storage_location", "outbound_boundary", "controls"):
            self.assertIn(key, info)
            self.assertTrue(info[key].strip())
        self.assertIn("data/samples/", info["storage_location"])
        self.assertIn("默认关闭", info["default_state"])

        store = self._make_store()
        with self.assertRaises(ValueError):
            store.resume()
        store.authorize()
        # 仅授权不写盘，直到真正收到合格新对话
        self.assertTrue(store.is_collecting())
        self.assertFalse(store.path.exists())

        r1 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="最近忙什么呢",
            reply="刚忙完手头这一段，准备歇会儿",
        )
        self.assertTrue(r1.recorded)
        self.assertTrue(store.path.exists())
        before_bytes = store.path.read_bytes()

        # 暂停后零写入，已有样本仍可查看
        store.pause()
        self.assertTrue(store.is_authorized())
        self.assertFalse(store.is_collecting())
        r2 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="明天一起吃午饭吗",
            reply="明天中午可以呀",
        )
        self.assertFalse(r2.recorded)
        self.assertEqual(r2.reason, "collection_paused")
        self.assertEqual(store.path.read_bytes(), before_bytes)
        self.assertEqual(store.count_samples(), 1)
        # allow_when_paused=False 时暂停期也不召回
        self.assertEqual(store.query_samples("wechat", "wechat:模拟甲", "casual", allow_when_paused=False), [])

        # 恢复后可继续采集
        store.resume()
        r3 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="明天一起吃午饭吗",
            reply="明天中午可以呀",
        )
        self.assertTrue(r3.recorded)
        self.assertEqual(store.count_samples(), 2)

        # 撤回授权后停止采集且受权查询返回空，已有本地文件仍可供用户审查/删除
        store.revoke()
        self.assertFalse(store.is_authorized())
        self.assertEqual(store.query_samples("wechat", "wechat:模拟甲", "casual"), [])
        self.assertEqual(len(store.list_samples()), 2)

    def test_settings_persistence_and_config_transfer_exclusion(self):
        settings.save(reply_samples_enabled_on=True, reply_samples_paused_on=True, auto_learn_on=False)
        self.assertTrue(settings.reply_samples_enabled())
        self.assertTrue(settings.reply_samples_paused())
        self.assertFalse(settings.auto_learn())

        # 保存其他设置时不覆盖样本库开关
        settings.save(context_n=12)
        self.assertTrue(settings.reply_samples_enabled())
        self.assertTrue(settings.reply_samples_paused())

        # 写入真实本地样本后，配置导出必须严格排除样本原文且不报错
        store = self._make_store(enabled=True)
        store.record_pair(
            app="wechat",
            contact_key="wechat:林夏",
            incoming="晚上去看展吗",
            reply="好呀，我七点前能到",
        )
        export_path = Path(self.root) / "exported.json"
        bundle_info = config_transfer.export_config(
            export_path,
            root_dir=self.root,
            config_path=Path(self.root) / "config.json",
            data_dir=self.root,
        )
        raw_export = export_path.read_text(encoding="utf-8")
        self.assertIn("samples", bundle_info["excluded_by_policy"])
        self.assertNotIn("我七点前能到", raw_export)
        self.assertNotIn("晚上去看展吗", raw_export)

    # ------------------------------------------------------------------
    # 2. 严格隔离、跳过补录/身份不明/敏感场景与敏感内容
    # ------------------------------------------------------------------

    def test_isolation_by_app_contact_and_scene(self):
        store = self._make_store(enabled=True)
        r_a_casual = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="最近在忙啥呢",
            reply="在整理书架，顺便泡了杯茶",
        )
        r_a_work = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="这版报价进度怎么样了",
            reply="我核对完数据明天发你",
        )
        r_b_casual = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟乙",
            incoming="最近在忙啥呢",
            reply="刚跑完步回家歇着呢",
        )
        r_kakao_a = store.record_pair(
            app="kakaotalk",
            contact_key="kakaotalk:模拟甲",
            incoming="最近在忙啥呢",
            reply="在看一部老电影",
        )
        self.assertTrue(all(r.recorded for r in (r_a_casual, r_a_work, r_b_casual, r_kakao_a)))
        self.assertEqual(r_a_casual.sample.scene, "casual")
        self.assertEqual(r_a_work.sample.scene, "work")

        # 精确隔离：不同联系人、不同应用、不同场景绝不串用
        q_a_casual = store.query_samples("wechat", "wechat:模拟甲", "casual", limit=5)
        self.assertEqual([r.sample_id for r in q_a_casual], [r_a_casual.sample_id])

        q_a_work = store.query_samples("wechat", "wechat:模拟甲", "work", limit=5)
        self.assertEqual([r.sample_id for r in q_a_work], [r_a_work.sample_id])

        q_b_casual = store.query_samples("wechat", "wechat:模拟乙", "casual", limit=5)
        self.assertEqual([r.sample_id for r in q_b_casual], [r_b_casual.sample_id])

        q_kakao_a = store.query_samples("kakaotalk", "kakaotalk:模拟甲", "casual", limit=5)
        self.assertEqual([r.sample_id for r in q_kakao_a], [r_kakao_a.sample_id])

        # 未建样本的场景返回空
        self.assertEqual(store.query_samples("wechat", "wechat:模拟甲", "thanks"), [])
        self.assertEqual(store.query_samples("wechat", "wechat:模拟丙", "casual"), [])

    def test_skip_backfill_unknown_group_and_sensitive_scenes_and_content(self):
        store = self._make_store(enabled=True)

        # 1) 跳过历史补录
        for kwargs in (
            dict(is_backfill=True),
            dict(source="backfill"),
        ):
            r = store.record_pair(
                app="wechat",
                contact_key="wechat:模拟甲",
                incoming="周末有空吗",
                reply="周六可以呀",
                **kwargs,
            )
            self.assertFalse(r.recorded)
            self.assertEqual(r.reason, "backfill_skipped")

        # 2) 跳过身份不明 / 匿名 / 群聊 / 系统页
        for bad_app, bad_key, bad_group in (
            ("", "wechat:模拟甲", False),
            ("unknown", "unknown:甲", False),
            ("wechat", "", False),
            ("wechat", "unknown", False),
            ("wechat", "Anonymous", False),
            ("wechat", "未知联系人", False),
            ("wechat", "匿名用户", False),
            ("wechat", "陌生人", False),
            ("wechat", "当前会话", False),
            ("wechat", "服务通知", False),
            ("wechat", "项目沟通群(12)", False),
            ("wechat", "模拟甲", True),
        ):
            r = store.record_pair(
                app=bad_app,
                contact_key=bad_key,
                incoming="周末有空吗",
                reply="周六可以呀",
                is_group=bad_group,
            )
            self.assertFalse(r.recorded, f"应跳过非法身份: {(bad_app, bad_key, bad_group)}")
            self.assertEqual(r.reason, "unknown_identity")

        # 群聊上下文发言人也必须跳过
        r_grp_ctx = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末有空吗",
            reply="周六可以呀",
            context_rows=[("her", "周末有空吗", "群成员甲")],
        )
        self.assertFalse(r_grp_ctx.recorded)
        self.assertEqual(r_grp_ctx.reason, "group_chat_skipped")

        # 3) 跳过敏感场景（risk / boundary / conflict / space / listen / vent）
        sensitive_turns = [
            ("差点出了车祸手还在抖", "你先到安全的地方歇会儿"),
            ("先别联系我，我想静静", "好，你先休息"),
            ("你每次都这样，我消息很难回吗", "抱歉让你久等了"),
            ("今天好累好委屈，只想吐槽不用建议", "我听着呢"),
            ("把你同事手机号发我一下吧", "这个不太方便给"),
        ]
        for inc, rep in sensitive_turns:
            r = store.record_pair(
                app="wechat",
                contact_key="wechat:模拟甲",
                incoming=inc,
                reply=rep,
            )
            self.assertFalse(r.recorded, f"应跳过敏感场景: {inc}")

        for blocked_scene in ("risk", "boundary", "conflict", "space", "listen", "vent"):
            r = store.record_pair(
                app="wechat",
                contact_key="wechat:模拟甲",
                incoming="周末有空吗",
                reply="周六可以呀",
                scene=blocked_scene,
            )
            self.assertFalse(r.recorded)
            self.assertEqual(r.reason, "sensitive_scene")

        # 4) 跳过敏感内容（验证码、密码、银行卡、密钥、身份证、手机号、邮箱、链接、媒体占位、长数字）
        sensitive_payloads = [
            "验证码是 482910，别告诉别人",
            "登录密码我改成 TestPass123 了",
            "银行卡号 6222 0212 3456 7890 发你",
            "我的 sk-proj-1234567890abcdef1234 先别外传",
            "身份证号 110101199001011234 帮我填一下",
            "新手机号 13812345678 存一下",
            "发你邮箱 alice.test@example.com 吧",
            "点开 https://example.invalid/login 看看",
            "[图片]",
            "订单号 9876543210 你核对一下",
            "我的助记词千万别弄丢",
        ]
        for text in sensitive_payloads:
            self.assertTrue(detect_sensitive_reason(text), f"未检出敏感词: {text}")
            r_in = store.record_pair(
                app="wechat",
                contact_key="wechat:模拟甲",
                incoming=text,
                reply="好的收到啦",
            )
            self.assertFalse(r_in.recorded, f"对方含敏感内容未被拦截: {text}")
            r_out = store.record_pair(
                app="wechat",
                contact_key="wechat:模拟甲",
                incoming="发我一下吧",
                reply=text,
            )
            self.assertFalse(r_out.recorded, f"回复含敏感内容未被拦截: {text}")

        # 所有被拒记录均未落盘
        self.assertFalse(store.path.exists())
        self.assertFalse(store.index_path.exists())

    # ------------------------------------------------------------------
    # 3. 重复 OCR 去重幂等
    # ------------------------------------------------------------------

    def test_duplicate_ocr_idempotent(self):
        store = self._make_store(enabled=True)
        r1 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末一起去吃火锅吗？",
            reply="好呀，周六晚上我有空！",
        )
        self.assertTrue(r1.recorded)
        raw_before = store.path.read_bytes()

        # 完全相同的重复 OCR
        r2 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末一起去吃火锅吗？",
            reply="好呀，周六晚上我有空！",
        )
        self.assertFalse(r2.recorded)
        self.assertTrue(r2.duplicate)
        self.assertEqual(r2.reason, "duplicate_ocr")
        self.assertEqual(r2.sample_id, r1.sample_id)
        self.assertEqual(store.path.read_bytes(), raw_before)

        # 全半角标点与空格抖动的重复 OCR 也应去重
        r3 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末 一起去吃火锅吗?",
            reply="好呀, 周六晚上我有空!",
        )
        self.assertFalse(r3.recorded)
        self.assertTrue(r3.duplicate)
        self.assertEqual(r3.sample_id, r1.sample_id)
        self.assertEqual(store.count_samples(), 1)

        # 切换到另一个对象发相同句子时，不应被去重误杀
        r4 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟乙",
            incoming="周末一起去吃火锅吗？",
            reply="好呀，周六晚上我有空！",
        )
        self.assertTrue(r4.recorded)
        self.assertEqual(store.count_samples(), 2)

    # ------------------------------------------------------------------
    # 4. 重启持久化、编辑、单条删除、全部删除与索引/缓存级联清理
    # ------------------------------------------------------------------

    def test_edit_delete_restart_and_cascade_index_cache_cleanup(self):
        events: list[tuple[str, str | None]] = []

        def hook(_root: Path, action: str, target_id: str | None) -> None:
            events.append((action, target_id))

        ReplySampleStore.register_invalidation_hook(hook)
        self.addCleanup(ReplySampleStore.unregister_invalidation_hook, hook)

        store = self._make_store(enabled=True)
        r1 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周六一起去爬香山吗",
            reply="好呀，我带两瓶水",
            now="2026-12-30 10:00:00",
        )
        r2 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="谢谢你呀",
            reply="小事啦，别客气",
            now="2026-12-30 10:05:00",
        )
        self.assertTrue(r1.recorded and r2.recorded)
        self.assertEqual(r1.sample.scene, "invite")
        self.assertEqual(r2.sample.scene, "thanks")

        # 模拟重启：新建实例读取持久化样本并预热查询缓存
        restarted = ReplySampleStore(self.root, enabled=True)
        hit = restarted.query_samples("wechat", "wechat:模拟甲", "invite", query_text="香山")
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0].reply, "好呀，我带两瓶水")
        self.assertEqual(restarted.cache_stats()["cached_queries"], 1)

        # 编辑样本：更新文本与场景，验证索引同步更新、旧词被清除、敏感修改被拦
        with self.assertRaises(ValueError):
            restarted.edit_sample(r1.sample_id, reply="验证码 654321 给你")

        edited = restarted.edit_sample(
            r1.sample_id,
            incoming="周六去植物园逛逛吗",
            reply="可以呀，顺便拍照",
            scene="invite",
            now="2026-12-30 11:00:00",
        )
        self.assertTrue(edited.edited)
        self.assertEqual(edited.reply, "可以呀，顺便拍照")
        # 编辑后内存缓存已失效
        self.assertEqual(restarted.cache_stats()["cached_queries"], 0)
        idx_raw = restarted.index_path.read_text(encoding="utf-8")
        self.assertNotIn("香山", idx_raw)
        self.assertIn("植物", idx_raw)

        # 重新触发查询缓存后执行单条删除
        self.assertEqual(len(restarted.query_samples("wechat", "wechat:模拟甲", "invite")), 1)
        self.assertGreater(restarted.cache_stats()["cached_queries"], 0)

        deleted = restarted.delete_sample(r1.sample_id)
        self.assertTrue(deleted)
        # 删除后缓存彻底清空、索引无残留、不可再召回
        self.assertEqual(restarted.cache_stats()["cached_samples"], 0)
        self.assertEqual(restarted.cache_stats()["cached_queries"], 0)
        self.assertEqual(restarted.query_samples("wechat", "wechat:模拟甲", "invite"), [])
        self.assertIsNone(restarted.get_sample(r1.sample_id))
        idx_after_single = restarted.index_path.read_text(encoding="utf-8")
        self.assertNotIn(r1.sample_id, idx_after_single)
        self.assertNotIn("植物", idx_after_single)
        self.assertIn(r2.sample_id, idx_after_single)
        self.assertIn(("delete", r1.sample_id), events)

        # 全部删除：清除全部样本、索引文件、目录及跨实例缓存
        self.assertEqual(len(restarted.query_samples("wechat", "wechat:模拟甲", "thanks")), 1)
        removed_count = restarted.delete_all()
        self.assertEqual(removed_count, 1)
        self.assertFalse(restarted.path.exists())
        self.assertFalse(restarted.index_path.exists())
        self.assertFalse(restarted.samples_dir.exists())
        self.assertEqual(restarted.cache_stats()["cached_samples"], 0)
        self.assertEqual(store.cache_stats()["cached_samples"], 0)
        self.assertEqual(store.query_samples("wechat", "wechat:模拟甲", "thanks"), [])
        self.assertIn(("delete_all", None), events)

    def test_delete_contact_isolates_other_contacts_and_clears_cache(self):
        store = self._make_store(enabled=True)
        r_a = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末一起吃饭吗",
            reply="周六中午可以",
        )
        r_b = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟乙",
            incoming="周末一起吃饭吗",
            reply="周日晚上方便",
        )
        self.assertTrue(r_a.recorded and r_b.recorded)
        self.assertEqual(len(store.query_samples("wechat", "wechat:模拟甲", "invite")), 1)
        removed = store.delete_contact("wechat", "wechat:模拟甲")
        self.assertEqual(removed, 1)
        self.assertEqual(store.cache_stats()["cached_queries"], 0)
        self.assertEqual(store.query_samples("wechat", "wechat:模拟甲", "invite"), [])
        remaining = store.query_samples("wechat", "wechat:模拟乙", "invite")
        self.assertEqual([r.sample_id for r in remaining], [r_b.sample_id])
        self.assertNotIn(r_a.sample_id, store.index_path.read_text(encoding="utf-8"))

    def test_corrupt_file_fail_closed(self):
        store = self._make_store(enabled=True)
        store.samples_dir.mkdir(parents=True, exist_ok=True)
        store.path.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            store.list_samples()
        with self.assertRaises(ValueError):
            store.record_pair(
                app="wechat",
                contact_key="wechat:模拟甲",
                incoming="今天天气不错",
                reply="是呀挺舒服的",
            )
        # 绝不静默覆盖损坏文件
        self.assertEqual(store.path.read_text(encoding="utf-8"), "{broken json")

    # ------------------------------------------------------------------
    # 5. 与 #18 静态加密（local_store + archive_crypto + archive_migration）兼容
    # ------------------------------------------------------------------

    def test_encrypted_vault_compatibility_and_no_plaintext_cache(self):
        protector = archive_crypto.SimulatedMachineProtector("test-win-machine-11")
        vault = archive_crypto.ArchiveVault.create(
            self.root,
            protector=protector,
            kdf_n=archive_crypto.MIN_SCRYPT_N,
        )
        archive_crypto.register_vault(vault)
        self.addCleanup(lambda: (vault.lock() if not vault.is_locked else None))

        store = self._make_store(enabled=True)
        r1 = store.record_pair(
            app="wechat",
            contact_key="wechat:私密样本对象",
            incoming="下周三一起吃拉面吗",
            reply="行呀，那家豚骨拉面不错",
        )
        self.assertTrue(r1.recorded)
        # 样本正文与索引在磁盘上均必须是密文信封，绝无明文泄露
        samples_raw = store.path.read_bytes()
        index_raw = store.index_path.read_bytes()
        self.assertTrue(archive_crypto.is_encrypted_envelope(samples_raw))
        self.assertTrue(archive_crypto.is_encrypted_envelope(index_raw))
        for secret_piece in ("豚骨拉面", "拉面", "私密样本对象"):
            self.assertNotIn(secret_piece.encode("utf-8"), samples_raw)
            self.assertNotIn(secret_piece.encode("utf-8"), index_raw)

        # 解锁态可正常检索
        found = store.query_samples("wechat", "wechat:私密样本对象", "invite", query_text="拉面")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].reply, "行呀，那家豚骨拉面不错")

        # 删除后清空密文文件与内存缓存
        self.assertTrue(store.delete_sample(r1.sample_id))
        self.assertFalse(store.path.exists())
        self.assertFalse(store.index_path.exists())
        self.assertEqual(store.cache_stats()["cached_samples"], 0)

        # 再次写入一条，锁库后必须 fail-closed（拒绝读取与覆盖写明文）
        r2 = store.record_pair(
            app="wechat",
            contact_key="wechat:私密样本对象",
            incoming="今天下班早吗",
            reply="大概六点半能走",
        )
        self.assertTrue(r2.recorded)
        vault.lock()
        # 强制从冷实例读取以校验磁盘锁库保护
        store._shared_cache.clear()
        with self.assertRaises(archive_crypto.VaultLockedError):
            ReplySampleStore(self.root, enabled=True).list_samples()

    def test_plaintext_to_encrypted_migration_includes_samples_scope(self):
        store = self._make_store(enabled=True)
        r = store.record_pair(
            app="wechat",
            contact_key="wechat:迁移测试",
            incoming="周末一起打羽毛球吗",
            reply="走起，我带球拍",
        )
        self.assertTrue(r.recorded)

        protector = archive_crypto.SimulatedMachineProtector("migrate-machine-11")
        result = archive_migration.migrate_to_encrypted(
            self.root,
            protector=protector,
            kdf_n=archive_crypto.MIN_SCRYPT_N,
        )
        self.assertTrue(result["migrated"])
        self.assertIn("samples/reply_samples.json", result["files"])
        self.assertIn("samples/reply_samples_index.json", result["files"])
        self.assertTrue(archive_crypto.is_encrypted_envelope(store.path.read_bytes()))
        self.assertTrue(archive_crypto.is_encrypted_envelope(store.index_path.read_bytes()))

        vault = archive_crypto.ArchiveVault.unlock(self.root, protector=protector)
        archive_crypto.register_vault(vault)
        self.addCleanup(vault.lock)
        store._shared_cache.clear()
        reloaded = ReplySampleStore(self.root, enabled=True)
        items = reloaded.query_samples("wechat", "wechat:迁移测试", "invite", query_text="羽毛球")
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].reply, "走起，我带球拍")

    # ------------------------------------------------------------------
    # 6. 为 #12 预留的只读检索 API（相关性排序、门槛、上限、不可变）
    # ------------------------------------------------------------------

    def test_query_api_for_issue_12_ranking_and_thresholds(self):
        store = self._make_store(enabled=True)
        store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="明天一起喝美式咖啡吗",
            reply="好呀，我喜欢冰美式",
            now="2026-12-30 09:00:00",
        )
        store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末去爬山吗",
            reply="周日早上可以出发",
            now="2026-12-30 09:10:00",
        )
        store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周五晚上一起吃烤肉吗",
            reply="可以呀，你定位置",
            now="2026-12-30 09:20:00",
        )

        # min_samples 未达标返回空
        self.assertEqual(
            store.query_samples("wechat", "wechat:模拟甲", "invite", min_samples=4),
            [],
        )
        # 按 query_text 相关性优先返回咖啡样本，且受 limit 限制
        hits = store.query_samples(
            "wechat",
            "wechat:模拟甲",
            "invite",
            query_text="喝咖啡去不去",
            limit=2,
            min_samples=2,
        )
        self.assertEqual(len(hits), 2)
        self.assertIsInstance(hits[0], SampleRecord)
        self.assertIn("美式", hits[0].reply)
        with self.assertRaises(AttributeError):
            hits[0].reply = "不允许原地修改"  # type: ignore[misc]


class ReplySamplesPipelineAndUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch("socket.socket.connect", side_effect=AssertionError("禁止联网")))
        self.enterContext(patch.object(settings, "_CONFIG", str(Path(self.root) / "config.json")))
        self.enterContext(patch.object(settings, "data_dir", return_value=self.root))
        self.enterContext(patch.object(settings, "has_llm_key", return_value=True))
        self.ui = Mock()
        self.ui.current_chat.return_value = "模拟甲"
        self.enterContext(patch.multiple(
            main,
            preferences=None,
            chats={},
            ov=self.ui,
            q=Queue(),
            state=dict(chat="模拟甲", job=None, app="wechat", backfill=False),
            create=True,
        ))
        self.enterContext(patch.object(main, "maybe_summarize"))

    def test_main_drain_zero_write_when_off_and_contact_switch_isolation_and_dedup(self):
        settings.save(memory_enabled_on=False, auto_learn_on=True, reply_samples_enabled_on=False)

        def push_turn(chat_title: str, her_text: str, me_text: str, *, anchor: bool = True):
            her_item = ("her", None, her_text, None)
            me_item = ("me", None, me_text, None)
            main.q.put(("lines", chat_title, [her_item], None, None, time.monotonic()))
            main.q.put(("lines", chat_title, [me_item], None, ("her", None, her_text) if anchor else None, time.monotonic()))
            main.drain()

        # 1) auto_learn=True 但样本库关闭：零写入 data/samples/，自动统计正常工作
        push_turn("模拟甲", "最近怎样", "在忙呀")
        store = ReplySampleStore(self.root)
        self.assertFalse(store.samples_dir.exists())
        self.assertEqual(AutoPreferences(self.root).stats(("wechat", "模拟甲", ""))["casual"]["samples"], 1)

        # 2) 开启样本库独立授权（同时关闭 auto_learn 证明二者完全独立）
        settings.save(auto_learn_on=False, reply_samples_enabled_on=True, reply_samples_paused_on=False)
        push_turn("模拟甲", "周末一起去喝咖啡吗", "好呀周六下午见")
        # 重复 OCR 同一句：不重复记录
        push_turn("模拟甲", "周末一起去喝咖啡吗", "好呀周六下午见")

        # 3) 补录期间不记录
        main.state["backfill"] = True
        push_turn("模拟甲", "上周照片发我一下", "回头整理好发你")
        main.state["backfill"] = False

        # 4) 切换到联系人「模拟乙」：不串用
        main.q.put(("chat", "模拟乙"))
        main.drain()
        self.ui.current_chat.return_value = "模拟乙"
        push_turn("模拟乙", "明天一起吃饭吗", "明天中午有空")

        # 5) 暂停期间不记录
        settings.save(reply_samples_paused_on=True)
        push_turn("模拟乙", "那六点见面吧", "行六点见")

        authed = ReplySampleStore(self.root, enabled=True)
        a_items = authed.query_samples("wechat", normalize_contact_key("wechat", "模拟甲"), "invite")
        b_items = authed.query_samples("wechat", normalize_contact_key("wechat", "模拟乙"), "invite")
        self.assertEqual(len(a_items), 1)
        self.assertEqual(a_items[0].reply, "好呀周六下午见")
        self.assertEqual(len(b_items), 1)
        self.assertEqual(b_items[0].reply, "明天中午有空")
        self.assertEqual(authed.count_samples(), 2)

    def test_headless_qt_dialog_consent_preview_edit_delete_and_clear(self):
        store = ReplySampleStore(self.root)
        consent_calls: list[tuple[bool, bool]] = []
        dlg = ReplySampleDialog(
            store,
            on_consent_change=lambda en, pa: consent_calls.append((en, pa)),
        )
        self.addCleanup(dlg.close)

        # 默认关闭：勾选框未选、暂停按钮禁用、说明含存储路径与外发边界、零写入
        self.assertFalse(dlg.consent_checkbox.isChecked())
        self.assertFalse(dlg.pause_btn.isEnabled())
        self.assertIn("data/samples/", dlg.notice_label.text())
        self.assertIn("绝不自动向任何外部模型", dlg.notice_label.text())
        self.assertFalse(store.samples_dir.exists())

        # 取消授权确认：保持关闭、零写入
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Cancel):
            dlg.consent_checkbox.setChecked(True)
        self.assertFalse(store.is_authorized())
        self.assertFalse(dlg.consent_checkbox.isChecked())
        self.assertFalse(store.samples_dir.exists())

        # 确认授权开启
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dlg.consent_checkbox.setChecked(True)
        self.assertTrue(store.is_authorized())
        self.assertTrue(dlg.pause_btn.isEnabled())
        self.assertEqual(consent_calls[-1], (True, False))

        # 暂停与恢复
        dlg.pause_btn.click()
        self.assertTrue(store.paused)
        self.assertEqual(consent_calls[-1], (True, True))
        dlg.pause_btn.click()
        self.assertFalse(store.paused)
        self.assertEqual(consent_calls[-1], (True, False))

        # 写入两条隔离样本并在 UI 预览、筛选、编辑、单条删除与全部删除
        r1 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟甲",
            incoming="周末看电影吗",
            reply="好呀，选晚场吧",
            now="2026-12-30 12:00:00",
        )
        r2 = store.record_pair(
            app="wechat",
            contact_key="wechat:模拟乙",
            incoming="谢谢帮我带咖啡",
            reply="顺路的事儿",
            now="2026-12-30 12:05:00",
        )
        self.assertTrue(r1.recorded and r2.recorded)

        dlg.reload(select_id=r1.sample_id)
        self.assertEqual(dlg.sample_list.count(), 2)
        self.assertIn("好呀，选晚场吧", dlg.preview_box.toPlainText())

        # 按对象筛选：验证隔离展示后恢复全部
        idx_a = dlg.contact_filter.findData("wechat:模拟甲")
        self.assertGreater(idx_a, 0)
        dlg.contact_filter.setCurrentIndex(idx_a)
        self.assertEqual(dlg.sample_list.count(), 1)
        dlg.contact_filter.setCurrentIndex(0)
        self.assertEqual(dlg.sample_list.count(), 2)
        dlg.reload(select_id=r1.sample_id)

        # 编辑（先试敏感词拦截，再试合法编辑）
        dlg.reply_edit.setPlainText("我的银行卡号 6222 0212 3456 7890")
        dlg.save_btn.click()
        self.assertIn("未能保存修改", dlg.status.text())
        self.assertEqual(store.get_sample(r1.sample_id).reply, "好呀，选晚场吧")

        dlg.reply_edit.setPlainText("好呀，看七点半那场吧")
        dlg.save_btn.click()
        self.assertEqual(store.get_sample(r1.sample_id).reply, "好呀，看七点半那场吧")
        self.assertIn("七点半那场", dlg.preview_box.toPlainText())

        # 单条删除（先 Cancel 再 Yes）
        with patch.object(QMessageBox, "question", side_effect=[
            QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        ]):
            dlg.delete_btn.click()
            self.assertEqual(store.count_samples(), 2)
            dlg.delete_btn.click()
            self.assertEqual(store.count_samples(), 1)
        self.assertIsNone(store.get_sample(r1.sample_id))
        self.assertEqual(store.cache_stats()["cached_queries"], 0)
        self.assertEqual(store.cache_stats()["cached_samples"], 1)
        self.assertNotIn(r1.sample_id, store.index_path.read_text(encoding="utf-8"))

        # 全部删除（先 Cancel 再 Yes）
        with patch.object(QMessageBox, "question", side_effect=[
            QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes,
        ]):
            dlg.delete_all_btn.click()
            self.assertEqual(store.count_samples(), 1)
            dlg.delete_all_btn.click()
            self.assertEqual(store.count_samples(), 0)
        self.assertFalse(store.path.exists())
        self.assertFalse(store.index_path.exists())
        self.assertEqual(store.cache_stats()["cached_samples"], 0)
        self.assertEqual(store.cache_stats()["cached_queries"], 0)
        self.assertEqual(dlg.sample_list.count(), 0)
        self.assertFalse(dlg.delete_all_btn.isEnabled())


if __name__ == "__main__":
    unittest.main()
