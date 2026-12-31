"""Issue #13 离线回归测试：联系人画像带来源候选建议、未确认隔离、同名联系人与迟到结果安全边界。

全程仅使用虚构对话、临时目录与离线无头 Qt 控件，不发起任何联网或付费模型调用。
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import queue
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PySide6.QtWidgets import QApplication, QMessageBox

import main
from app.contactwin import ContactDialog
from core import fast
from core.contact_profiles import Contact, Profiles
from core.profile_candidates import (
    CandidateStore,
    extract_candidates_local,
    extract_candidates_with_model,
)


FICTIONAL_MESSAGES = [
    {
        "id": 101,
        "who": "her",
        "name": None,
        "text": "咱们大学同学这么多年了，别这么客气",
        "observed_at": "2026-05-01 09:30:00",
    },
    {
        "id": 102,
        "who": "her",
        "name": None,
        "text": "平时直接叫我阿哲就行",
        "observed_at": "2026-05-01 09:31:00",
    },
    {
        "id": 103,
        "who": "her",
        "name": None,
        "text": "我平时周末喜欢爬山和喝手冲咖啡",
        "observed_at": "2026-05-01 09:32:00",
    },
    {
        "id": 104,
        "who": "her",
        "name": None,
        "text": "下班后不聊工作，也别问我工资了",
        "observed_at": "2026-05-01 09:35:00",
    },
    {
        "id": 105,
        "who": "her",
        "name": None,
        "text": "我不太喜欢游泳",
        "observed_at": "2026-05-01 09:36:00",
    },
    {
        "id": 106,
        "who": "me",
        "name": None,
        "text": "我平时喜欢打篮球",
        "observed_at": "2026-05-01 09:37:00",
    },
]


class ContactProfileCandidateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.profiles = Profiles(self.root)
        self.candidates = CandidateStore(self.root)
        self.contact = Contact("wechat", "林哲")
        self.same_name = Contact("wechat", "同名")

    def test_local_extraction_captures_all_four_domains_with_provenance(self):
        extracted = extract_candidates_local(FICTIONAL_MESSAGES, now="2026-05-01 10:00:00")
        by_field = {}
        for item in extracted:
            by_field.setdefault(item["field"], []).append(item)

        self.assertEqual([x["value"] for x in by_field["relationship"]], ["大学同学"])
        self.assertEqual(by_field["relationship"][0]["source_message_id"], 101)
        self.assertEqual(by_field["relationship"][0]["source_time"], "2026-05-01 09:30:00")
        self.assertIn("大学同学", by_field["relationship"][0]["evidence"])

        self.assertEqual([x["value"] for x in by_field["address"]], ["阿哲"])
        self.assertEqual(by_field["address"][0]["source_message_id"], 102)

        self.assertEqual([x["value"] for x in by_field["interests"]], ["爬山、手冲咖啡"])
        self.assertEqual(by_field["interests"][0]["source_message_id"], 103)
        self.assertEqual(by_field["interests"][0]["source_speaker"], "her")
        # 否定句和本人发言中的兴趣不得错安到对方
        all_interest_vals = " ".join(x["value"] for x in by_field["interests"])
        self.assertNotIn("游泳", all_interest_vals)
        self.assertNotIn("篮球", all_interest_vals)

        self.assertEqual([x["value"] for x in by_field["tone"]], ["轻松随意，不用客套"])
        boundary_vals = [x["value"] for x in by_field["boundaries"]]
        self.assertIn("下班后不聊工作", boundary_vals)
        self.assertIn("不聊工资", boundary_vals)
        for item in extracted:
            self.assertTrue(item["evidence"])
            self.assertTrue(item["source_time"])
            self.assertEqual(item["extracted_at"], "2026-05-01 10:00:00")
            self.assertEqual(item["source_kind"], "local_rule")

    def test_model_extraction_rejects_fabricated_message_ids_and_grounds_evidence(self):
        fake_response = json.dumps([
            {"field": "address", "value": "阿哲", "message_id": 102},
            {"field": "relationship", "value": "伪造关系", "message_id": 999},
            {"field": "unknown_field", "value": "非法字段", "message_id": 101},
            {"field": "interests", "value": "", "message_id": 103},
        ], ensure_ascii=False)
        fake_chat = Mock(return_value=fake_response)
        items = extract_candidates_with_model(
            FICTIONAL_MESSAGES, chat_fn=fake_chat, model="mock-offline", now="2026-05-01 10:05:00"
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["field"], "address")
        self.assertEqual(items[0]["value"], "阿哲")
        self.assertEqual(items[0]["evidence"], "平时直接叫我阿哲就行")
        self.assertEqual(items[0]["source_time"], "2026-05-01 09:31:00")
        self.assertEqual(items[0]["source_message_id"], 102)
        self.assertEqual(items[0]["source_kind"], "model")

    def test_confirm_edit_confirm_and_reject_workflows(self):
        uid = self.profiles.save(self.contact, "旧识", {"tone": "平实"})
        ticket = self.candidates.begin_job(self.profiles, uid, self.contact, epoch=1)
        extracted = extract_candidates_local(FICTIONAL_MESSAGES, now="2026-05-01 10:00:00")
        commit = self.candidates.commit_job(self.profiles, ticket, extracted, current_epoch=1)
        self.assertTrue(commit.accepted)
        self.assertGreaterEqual(len(commit.added), 5)

        pending = self.candidates.pending_for(uid, self.contact)
        by_field = {}
        for c in pending:
            by_field.setdefault(c["field"], []).append(c)
            self.assertEqual(c["contact_id"], uid)
            self.assertEqual(c["contact_key"], "wechat:林哲")
            self.assertEqual(c["profile_label"], "旧识")

        # 1) 直接确认：关系
        rel_cand = by_field["relationship"][0]
        confirmed_rel = self.candidates.confirm_candidate(
            self.profiles, rel_cand["cid"], expected_profile_id=uid, expected_contact=self.contact
        )
        self.assertEqual(confirmed_rel["status"], "confirmed")
        self.assertEqual(confirmed_rel["final_value"], "大学同学")
        self.assertEqual(self.profiles.entries()[uid]["relationship"], "大学同学")

        # 2) 修改后确认：称呼
        addr_cand = by_field["address"][0]
        edited_addr = self.candidates.confirm_candidate(
            self.profiles, addr_cand["cid"], expected_profile_id=uid, expected_contact=self.contact,
            edited_value="哲哥",
        )
        self.assertEqual(edited_addr["status"], "confirmed")
        self.assertEqual(edited_addr["final_value"], "哲哥")
        self.assertEqual(self.profiles.entries()[uid]["address"], "哲哥")

        # 3) 拒绝：语气偏好（不覆盖已有正式画像中的 "平实"）
        tone_cand = by_field["tone"][0]
        rejected = self.candidates.reject_candidate(
            self.profiles, tone_cand["cid"], expected_profile_id=uid, expected_contact=self.contact
        )
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(self.profiles.entries()[uid]["tone"], "平实")

        # 4) 兴趣追加合并
        int_cand = by_field["interests"][0]
        self.candidates.confirm_candidate(
            self.profiles, int_cand["cid"], expected_profile_id=uid, expected_contact=self.contact
        )
        self.assertEqual(self.profiles.entries()[uid]["interests"], "爬山、手冲咖啡")
        t2 = self.candidates.begin_job(self.profiles, uid, self.contact, epoch=1)
        c2 = self.candidates.commit_job(
            self.profiles,
            t2,
            [{
                "field": "interests",
                "value": "胶片摄影",
                "evidence": "最近迷上了胶片摄影",
                "source_speaker": "her",
                "source_message_id": 107,
                "source_time": "2026-05-02 11:00:00",
            }],
            current_epoch=1,
        )
        self.assertTrue(c2.accepted and len(c2.added) == 1)
        self.candidates.confirm_candidate(
            self.profiles, c2.added[0]["cid"], expected_profile_id=uid, expected_contact=self.contact
        )
        self.assertEqual(self.profiles.entries()[uid]["interests"], "爬山、手冲咖啡、胶片摄影")

        # 5) 重复提取不复活已拒绝或已确认的条目
        t3 = self.candidates.begin_job(self.profiles, uid, self.contact, epoch=1)
        c3 = self.candidates.commit_job(self.profiles, t3, extracted, current_epoch=1)
        self.assertTrue(c3.accepted)
        remaining_fields = {c["field"] for c in c3.added}
        self.assertNotIn("tone", remaining_fields)
        self.assertNotIn("relationship", remaining_fields)

    def test_unconfirmed_candidates_never_overwrite_profile_or_enter_draft_prompt(self):
        uid = self.profiles.save(
            self.contact, "旧同事", {"relationship": "前同事", "address": "林哥"}
        )
        ticket = self.candidates.begin_job(self.profiles, uid, self.contact, epoch=1)
        commit = self.candidates.commit_job(
            self.profiles, ticket, extract_candidates_local(FICTIONAL_MESSAGES), current_epoch=1
        )
        self.assertTrue(commit.accepted and len(commit.added) >= 4)

        # 未经确认：正式画像纹丝不动
        stored = self.profiles.entries()[uid]
        self.assertEqual(stored["relationship"], "前同事")
        self.assertEqual(stored["address"], "林哥")
        self.assertEqual(stored["interests"], "")
        self.assertEqual(stored["boundaries"], "")

        confirmed = self.profiles.confirmed(self.contact, uid)
        self.assertEqual(confirmed, {"关系": "前同事", "称呼": "林哥"})

        # 对实际发往起草模型的 prompt 做严格断言
        msgs = [("her", "周末有空一起吃饭吗")]
        with patch.object(fast.draft, "chat", return_value='{"high":"好","medium":"行","low":"嗯"}') as chat_call, \
                patch.object(fast.draft, "_api_key", return_value="demo-offline"):
            # 1) 正常已确认资料：仅包含已确认项，绝不包含未确认候选
            fast.generate(
                msgs, "全局人设", provider="custom_openai", model="mock",
                base_url="https://example.invalid", keep=5, note="", target=None,
                memory={"contact": confirmed}, timeout=5,
            )
            prompt_1 = chat_call.call_args.args[5][0]
            self.assertIn("前同事", prompt_1)
            self.assertIn("林哥", prompt_1)
            for unconfirmed_text in ("大学同学", "阿哲", "手冲咖啡", "下班后不聊工作", "不聊工资"):
                self.assertNotIn(unconfirmed_text, prompt_1)

            # 2) 防御深度：即使 memory.contact 意外混入未确认/推测键，fast.generate 也必须过滤
            polluted = {
                "称呼": "林哥",
                "candidates": [{"field": "interests", "value": "手冲咖啡"}],
                "unconfirmed": "推测关系",
                "inferred": "阿哲",
            }
            fast.generate(
                msgs, "全局人设", provider="custom_openai", model="mock",
                base_url="https://example.invalid", keep=5, note="", target=None,
                memory={"contact": polluted}, timeout=5,
            )
            prompt_2 = chat_call.call_args.args[5][0]
            self.assertIn("林哥", prompt_2)
            for forbidden in ("手冲咖啡", "推测关系", "阿哲", "candidates", "unconfirmed"):
                self.assertNotIn(forbidden, prompt_2)

            # 3) 仅当用户主动确认「兴趣」后，该字段才会进入下一轮主动使用的起草 prompt，其他待确认仍被隔离
            int_cand = next(c for c in self.candidates.pending_for(uid, self.contact) if c["field"] == "interests")
            self.candidates.confirm_candidate(
                self.profiles, int_cand["cid"], expected_profile_id=uid, expected_contact=self.contact
            )
            fast.generate(
                msgs, "全局人设", provider="custom_openai", model="mock",
                base_url="https://example.invalid", keep=5, note="", target=None,
                memory={"contact": self.profiles.confirmed(self.contact, uid)}, timeout=5,
            )
            prompt_3 = chat_call.call_args.args[5][0]
            self.assertIn("爬山、手冲咖啡", prompt_3)
            self.assertNotIn("下班后不聊工作", prompt_3)
            self.assertNotIn("阿哲", prompt_3)

    def test_same_name_contacts_are_strictly_isolated(self):
        uid_a = self.profiles.save(self.same_name, "初中同学", {"address": "阿明"})
        uid_b = self.profiles.save(self.same_name, "公司客户", {"address": "明总"})
        other_app = Contact("kakaotalk", "同名")
        uid_c = self.profiles.save(other_app, "语伴", {"address": "Min"})

        ta = self.candidates.begin_job(self.profiles, uid_a, self.same_name, epoch=1)
        ca = self.candidates.commit_job(
            self.profiles, ta,
            [{"field": "interests", "value": "爬山", "evidence": "周末喜欢爬山",
              "source_speaker": "her", "source_message_id": 1, "source_time": "2026-05-01 10:00:00"}],
            current_epoch=1,
        )
        tb = self.candidates.begin_job(self.profiles, uid_b, self.same_name, epoch=2)
        cb = self.candidates.commit_job(
            self.profiles, tb,
            [{"field": "tone", "value": "正式严谨", "evidence": "工作上尽量正式一点",
              "source_speaker": "her", "source_message_id": 2, "source_time": "2026-05-01 11:00:00"}],
            current_epoch=2,
        )
        self.assertTrue(ca.accepted and cb.accepted)
        cid_a = ca.added[0]["cid"]
        cid_b = cb.added[0]["cid"]

        self.assertEqual([c["cid"] for c in self.candidates.pending_for(uid_a, self.same_name)], [cid_a])
        self.assertEqual([c["cid"] for c in self.candidates.pending_for(uid_b, self.same_name)], [cid_b])
        self.assertEqual(self.candidates.pending_for(uid_c, other_app), [])

        # 跨 profile_id 或跨 app 确认必须被拦截
        with self.assertRaises(ValueError):
            self.candidates.confirm_candidate(
                self.profiles, cid_a, expected_profile_id=uid_b, expected_contact=self.same_name
            )
        with self.assertRaises(ValueError):
            self.candidates.confirm_candidate(
                self.profiles, cid_a, expected_profile_id=uid_a, expected_contact=other_app
            )
        # 候选自带不匹配的 contact_id 提交时必须被忽略
        ta2 = self.candidates.begin_job(self.profiles, uid_a, self.same_name, epoch=3)
        mismatched = self.candidates.commit_job(
            self.profiles, ta2,
            [{"contact_id": uid_b, "field": "relationship", "value": "客户",
              "evidence": "这边是客户", "source_speaker": "her", "source_time": "2026-05-01 12:00:00"}],
            current_epoch=3,
        )
        self.assertTrue(mismatched.accepted)
        self.assertEqual(len(mismatched.added), 0)
        self.assertEqual(mismatched.skipped, 1)

        # 确认 uid_a 的候选仅更新 uid_a，不影响同名 uid_b 和跨应用 uid_c
        self.candidates.confirm_candidate(
            self.profiles, cid_a, expected_profile_id=uid_a, expected_contact=self.same_name
        )
        self.assertEqual(self.profiles.entries()[uid_a]["interests"], "爬山")
        self.assertEqual(self.profiles.entries()[uid_b]["interests"], "")
        self.assertEqual(self.profiles.entries()[uid_b]["tone"], "")
        self.assertEqual(self.profiles.entries()[uid_c]["interests"], "")

    def test_delete_profile_purges_candidates_and_blocks_confirm_and_late_results(self):
        uid_a = self.profiles.save(self.same_name, "初中同学", {"address": "阿明"})
        uid_b = self.profiles.save(self.same_name, "公司客户", {"address": "明总"})

        ta = self.candidates.begin_job(self.profiles, uid_a, self.same_name, epoch=1)
        ca = self.candidates.commit_job(
            self.profiles, ta,
            [{"field": "interests", "value": "爬山", "evidence": "喜欢爬山",
              "source_speaker": "her", "source_message_id": 11, "source_time": "2026-05-01 10:00:00"}],
            current_epoch=1,
        )
        tb = self.candidates.begin_job(self.profiles, uid_b, self.same_name, epoch=1)
        cb = self.candidates.commit_job(
            self.profiles, tb,
            [{"field": "tone", "value": "正式严谨", "evidence": "正式一点",
              "source_speaker": "her", "source_message_id": 12, "source_time": "2026-05-01 10:05:00"}],
            current_epoch=1,
        )
        cid_a = ca.added[0]["cid"]
        cid_b = cb.added[0]["cid"]

        # 开启一轮尚未返回的异步提取，然后删除 uid_a
        late_ticket = self.candidates.begin_job(self.profiles, uid_a, self.same_name, epoch=1)
        self.profiles.delete(uid_a)

        self.assertNotIn(uid_a, self.profiles.entries())
        self.assertEqual(self.candidates.list_for(uid_a), [])
        # 同名联系人 uid_b 及其候选保持完好
        self.assertIn(uid_b, self.profiles.entries())
        self.assertEqual([c["cid"] for c in self.candidates.pending_for(uid_b, self.same_name)], [cid_b])

        # 即使重新用完全相同的名字与备注新建画像，旧 uid_a 的迟到结果也绝不能写入或复活
        uid_a_reborn = self.profiles.save(self.same_name, "初中同学", {"address": "新阿明"})
        self.assertNotEqual(uid_a_reborn, uid_a)
        late_commit = self.candidates.commit_job(
            self.profiles, late_ticket,
            [{"field": "relationship", "value": "大学同学", "evidence": "咱们大学同学",
              "source_speaker": "her", "source_message_id": 13, "source_time": "2026-05-01 10:10:00"}],
            current_epoch=1,
        )
        self.assertFalse(late_commit.accepted)
        self.assertEqual(late_commit.reason, "profile_deleted")
        self.assertNotIn(uid_a, self.profiles.entries())
        self.assertEqual(self.candidates.list_for(uid_a), [])
        self.assertEqual(self.candidates.list_for(uid_a_reborn), [])

        # 对已删除画像的旧候选调用确认必须报错，绝不复活
        with self.assertRaises(ValueError):
            self.candidates.confirm_candidate(
                self.profiles, cid_a, expected_profile_id=uid_a, expected_contact=self.same_name
            )
        self.assertNotIn(uid_a, self.profiles.entries())

        # 删除所有剩余画像后，画像文件与候选文件均彻底清理
        self.profiles.delete(uid_b)
        self.profiles.delete(uid_a_reborn)
        self.assertFalse(self.profiles.path.exists())
        self.assertFalse(self.candidates.path.exists())

    def test_late_async_results_after_switch_supersede_and_concurrent_delete(self):
        uid = self.profiles.save(self.same_name, "初中同学", {"address": "阿明"})

        # 1) 会话切换（epoch 变化）后的迟到结果必须丢弃
        t_old_epoch = self.candidates.begin_job(self.profiles, uid, self.same_name, epoch=1)
        res_epoch = self.candidates.commit_job(
            self.profiles, t_old_epoch,
            [{"field": "interests", "value": "露营", "evidence": "喜欢露营",
              "source_speaker": "her", "source_time": "2026-05-01 12:00:00"}],
            current_epoch=2,
        )
        self.assertFalse(res_epoch.accepted)
        self.assertEqual(res_epoch.reason, "stale_epoch")
        self.assertEqual(self.candidates.pending_for(uid, self.same_name), [])

        # 2) 新任务覆盖旧任务：旧任务迟到后必须丢弃
        t1 = self.candidates.begin_job(self.profiles, uid, self.same_name, epoch=2)
        t2 = self.candidates.begin_job(self.profiles, uid, self.same_name, epoch=2)
        res2 = self.candidates.commit_job(
            self.profiles, t2,
            [{"field": "interests", "value": "摄影", "evidence": "喜欢摄影",
              "source_speaker": "her", "source_time": "2026-05-01 12:05:00"}],
            current_epoch=2,
        )
        res1 = self.candidates.commit_job(
            self.profiles, t1,
            [{"field": "interests", "value": "钓鱼", "evidence": "喜欢钓鱼",
              "source_speaker": "her", "source_time": "2026-05-01 12:01:00"}],
            current_epoch=2,
        )
        self.assertTrue(res2.accepted)
        self.assertFalse(res1.accepted)
        self.assertEqual(res1.reason, "superseded")
        self.assertEqual([c["value"] for c in self.candidates.pending_for(uid, self.same_name)], ["摄影"])

        # 3) 并发竞争：后台提交与删除画像同时竞争 write_lock，最终绝不残留或复活
        for _ in range(4):
            u = self.profiles.save(self.same_name, "并发测试", {"address": "临时"})
            tk = self.candidates.begin_job(self.profiles, u, self.same_name, epoch=5)
            barrier = threading.Barrier(2)

            def do_commit():
                barrier.wait(timeout=2)
                return self.candidates.commit_job(
                    self.profiles, tk,
                    [{"field": "interests", "value": "骑行", "evidence": "喜欢骑行",
                      "source_speaker": "her", "source_time": "2026-05-01 13:00:00"}],
                    current_epoch=5,
                )

            def do_delete():
                barrier.wait(timeout=2)
                Profiles(self.root).delete(u)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(do_commit)
                f2 = pool.submit(do_delete)
                f1.result(timeout=3)
                f2.result(timeout=3)

            self.assertNotIn(u, self.profiles.entries())
            self.assertEqual(self.candidates.list_for(u), [])

    def test_restart_persistence_v15_compat_and_corrupt_file_fail_closed(self):
        # 1) 兼容 V1.5 旧画像文件（缺少 interests 键）
        legacy_uid = "legacy0001"
        legacy_data = {
            "version": 1,
            "profiles": {
                legacy_uid: {
                    "app": "wechat",
                    "title": "林哲",
                    "member": "",
                    "label": "V15旧画像",
                    "relationship": "老同事",
                    "address": "林工",
                    "tone": "礼貌",
                    "boundaries": "",
                }
            },
        }
        self.profiles.path.write_text(json.dumps(legacy_data, ensure_ascii=False), encoding="utf-8")
        loaded = Profiles(self.root).entries()
        self.assertEqual(loaded[legacy_uid]["interests"], "")
        self.assertEqual(
            Profiles(self.root).confirmed(self.contact, legacy_uid),
            {"关系": "老同事", "称呼": "林工", "语气偏好": "礼貌"},
        )

        # 2) 写入候选 -> 确认一条、修改确认一条、拒绝一条、保留一条待确认 -> 模拟重启
        t = self.candidates.begin_job(self.profiles, legacy_uid, self.contact, epoch=1)
        commit = self.candidates.commit_job(
            self.profiles, t, extract_candidates_local(FICTIONAL_MESSAGES, now="2026-05-01 10:00:00"),
            current_epoch=1,
        )
        self.assertTrue(commit.accepted)
        by_field = {}
        for c in self.candidates.pending_for(legacy_uid, self.contact):
            by_field.setdefault(c["field"], []).append(c)

        self.candidates.confirm_candidate(
            self.profiles, by_field["interests"][0]["cid"],
            expected_profile_id=legacy_uid, expected_contact=self.contact,
        )
        self.candidates.confirm_candidate(
            self.profiles, by_field["address"][0]["cid"],
            expected_profile_id=legacy_uid, expected_contact=self.contact,
            edited_value="阿哲哥",
        )
        self.candidates.reject_candidate(
            self.profiles, by_field["tone"][0]["cid"],
            expected_profile_id=legacy_uid, expected_contact=self.contact,
        )

        # 模拟重启：全新实例 + 清空内存任务表
        CandidateStore._active_jobs.clear()
        restarted_profiles = Profiles(self.root)
        restarted_candidates = CandidateStore(self.root)

        self.assertEqual(
            restarted_profiles.confirmed(self.contact, legacy_uid),
            {"关系": "老同事", "称呼": "阿哲哥", "兴趣": "爬山、手冲咖啡", "语气偏好": "礼貌"},
        )
        still_pending = restarted_candidates.pending_for(legacy_uid, self.contact)
        self.assertTrue(still_pending)
        for item in still_pending:
            self.assertEqual(item["contact_id"], legacy_uid)
            self.assertEqual(item["contact_key"], "wechat:林哲")
            self.assertTrue(item["evidence"])
            self.assertTrue(item["source_time"])
            # 仍处于待确认的边界不得出现在已确认画像中
            if item["field"] == "boundaries":
                self.assertNotIn("沟通边界", restarted_profiles.confirmed(self.contact, legacy_uid))

        # 重启后重新提取，已拒绝的 tone 不会再次冒出
        t_after = restarted_candidates.begin_job(restarted_profiles, legacy_uid, self.contact, epoch=1)
        c_after = restarted_candidates.commit_job(
            restarted_profiles, t_after, extract_candidates_local(FICTIONAL_MESSAGES), current_epoch=1
        )
        self.assertTrue(c_after.accepted)
        self.assertNotIn("tone", {x["field"] for x in c_after.added})

        # 3) 损坏或超深嵌套的候选文件必须 fail-closed 且不覆盖原文件
        for raw in ("{bad", "[" * 10000 + "]" * 10000, '{"version":2,"candidates":{}}'):
            restarted_candidates.path.write_text(raw, encoding="utf-8")
            with self.assertRaises(ValueError):
                restarted_candidates.entries()
            self.assertEqual(restarted_candidates.path.read_text(encoding="utf-8"), raw)

    def test_contact_dialog_ui_and_async_late_drop(self):
        uid_a = self.profiles.save(self.same_name, "初中同学", {"relationship": "同学"})
        uid_b = self.profiles.save(self.same_name, "公司客户", {"relationship": "客户"})
        epoch_box = {"v": 1}

        win = ContactDialog(
            self.profiles, self.same_name,
            candidates=self.candidates,
            messages=FICTIONAL_MESSAGES,
            epoch_fn=lambda: epoch_box["v"],
        )
        self.addCleanup(win.close)

        # 默认不选中任何已存画像，提取按钮禁用
        self.assertIsNone(win.picker.currentData())
        self.assertFalse(win.extract_btn.isEnabled())

        # 选中 uid_a 并离线提取候选
        win.picker.setCurrentIndex(win.picker.findData(uid_a))
        self.assertTrue(win.extract_btn.isEnabled())
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel):
            win.extract_btn.click()
            self.assertIsNone(win.running_ticket)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            win.extract_btn.click()
        from PySide6.QtTest import QTest
        for _ in range(100):
            if not win.running_ticket:
                break
            QTest.qWait(20)
        self.assertIsNone(win.running_ticket)

        # 展示依据、时间和所属对象（含备注与稳定 ID 前缀）
        detail_text = win.candidate_detail.text()
        self.assertIn("初中同学", detail_text)
        self.assertIn(uid_a[:8], detail_text)
        self.assertIn("来源依据", detail_text)
        self.assertIn("来源时间", detail_text)
        self.assertIn("2026-05-01", detail_text)

        # 未确认时，正式表单与磁盘画像均未被覆盖
        self.assertEqual(win.inputs["interests"].text(), "")
        self.assertEqual(self.profiles.entries()[uid_a]["interests"], "")

        # 切换到同名联系人 uid_b 时，绝不展示 uid_a 的候选
        win.picker.setCurrentIndex(win.picker.findData(uid_b))
        self.assertIsNone(win.candidate_picker.currentData())
        self.assertIn("暂无待确认候选建议", win.candidate_detail.text())

        # 切回 uid_a：依次验证 确认采纳 / 修改后确认 / 拒绝
        win.picker.setCurrentIndex(win.picker.findData(uid_a))
        # 找到 interests 候选并直接确认
        int_cid = next(cid for cid, c in win.pending_candidates.items() if c["field"] == "interests")
        win.candidate_picker.setCurrentIndex(win.candidate_picker.findData(int_cid))
        self.assertTrue(win.confirm_btn.isEnabled())
        self.assertFalse(win.edit_confirm_btn.isEnabled())
        win.confirm_btn.click()
        self.assertEqual(win.inputs["interests"].text(), "爬山、手冲咖啡")
        self.assertEqual(self.profiles.entries()[uid_a]["interests"], "爬山、手冲咖啡")

        # 找到 address 候选并修改后确认
        addr_cid = next(cid for cid, c in win.pending_candidates.items() if c["field"] == "address")
        win.candidate_picker.setCurrentIndex(win.candidate_picker.findData(addr_cid))
        win.candidate_edit.setText("阿哲同学")
        self.assertFalse(win.confirm_btn.isEnabled())
        self.assertTrue(win.edit_confirm_btn.isEnabled())
        win.edit_confirm_btn.click()
        self.assertEqual(self.profiles.entries()[uid_a]["address"], "阿哲同学")

        # 找到 tone 候选并拒绝
        tone_cid = next(cid for cid, c in win.pending_candidates.items() if c["field"] == "tone")
        win.candidate_picker.setCurrentIndex(win.candidate_picker.findData(tone_cid))
        win.reject_btn.click()
        self.assertEqual(self.profiles.entries()[uid_a]["tone"], "")

        # 异步迟到结果在删除画像后被丢弃且绝不复活
        gate = threading.Event()
        started = threading.Event()

        def slow_extract(_msgs):
            started.set()
            gate.wait(timeout=3)
            return [{
                "field": "tone",
                "value": "迟到语气",
                "evidence": "迟到来源",
                "source_speaker": "her",
                "source_message_id": 200,
                "source_time": "2026-05-03 08:00:00",
            }]

        ticket, thread = win.start_async_extract(slow_extract)
        self.assertTrue(started.wait(timeout=2))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            win.remove.click()
        self.assertNotIn(uid_a, self.profiles.entries())
        gate.set()
        thread.join(timeout=3)
        results = win.drain_async_extractions()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].accepted)
        self.assertEqual(results[0].reason, "profile_deleted")
        self.assertNotIn(uid_a, self.profiles.entries())
        self.assertEqual(self.candidates.list_for(uid_a), [])
        self.assertIn(uid_b, self.profiles.entries())

        # 异步迟到结果在会话切换（epoch 变化）后被丢弃且绝不跨对象写入
        gate2 = threading.Event()
        started2 = threading.Event()

        def slow_extract_b(_msgs):
            started2.set()
            gate2.wait(timeout=3)
            return [{
                "field": "boundaries",
                "value": "切会话迟到边界",
                "evidence": "切会话迟到来源",
                "source_speaker": "her",
                "source_message_id": 201,
                "source_time": "2026-05-03 08:05:00",
            }]

        win.picker.setCurrentIndex(win.picker.findData(uid_b))
        _, thread2 = win.start_async_extract(slow_extract_b)
        self.assertTrue(started2.wait(timeout=2))
        epoch_box["v"] += 1  # 模拟切换到另一个会话（甚至是同名会话）
        gate2.set()
        thread2.join(timeout=3)
        res_switch = win.drain_async_extractions()
        self.assertEqual(len(res_switch), 1)
        self.assertFalse(res_switch[0].accepted)
        self.assertEqual(res_switch[0].reason, "stale_epoch")
        self.assertEqual(self.candidates.list_for(uid_b), [])
        self.assertIn("已丢弃", win.status.text())

    def test_main_end_to_end_prompt_excludes_unconfirmed_candidates(self):
        uid = self.profiles.save(self.contact, "旧识", {"address": "林哥"})
        ticket = self.candidates.begin_job(self.profiles, uid, self.contact, epoch=1)
        commit = self.candidates.commit_job(
            self.profiles, ticket, extract_candidates_local(FICTIONAL_MESSAGES), current_epoch=1
        )
        self.assertTrue(commit.accepted and len(commit.added) >= 4)

        state = dict(chat="林哲", app="wechat", job=None, backfill=False, contact_epoch=1)
        chat = dict(rev=1, target=None, senders=[], result=None, history=[("her", "周末一起吃饭吗")])
        ui = Mock()
        ui.current_chat.return_value = "林哲"
        fake_settings = Mock()
        fake_settings.data_dir.return_value = self.root
        fake_settings.memory_enabled.return_value = False
        fake_settings.has_jev_key.return_value = False
        fake_settings.has_llm_key.return_value = True
        fake_settings.context.return_value = 10
        fake_settings.persona.return_value = "全局人设"
        fake_settings.context_note.return_value = ""
        fake_settings.draft_provider.return_value = "custom_openai"
        fake_settings.draft_model.return_value = "mock-offline"
        fake_settings.draft_base_url.return_value = "https://example.invalid"
        fake_settings.draft_effort.return_value = ""
        fake_settings.auto_learn.return_value = False
        replies = queue.Queue()

        with patch.multiple(main, state=state, chats={"林哲": chat}, results=replies,
                            ov=ui, settings=fake_settings, preferences=None, create=True), \
                patch.object(fast.draft, "chat", return_value='{"high":"好","medium":"行","low":"嗯"}') as chat_call, \
                patch.object(fast.draft, "_api_key", return_value="demo-offline"):
            confirmed = self.profiles.confirmed(self.contact, uid)
            main.refresh_analysis(profile=(self.contact, uid, confirmed))
            main.analyze_bg(state["job"])
            prompt = chat_call.call_args.args[5][0]
            self.assertIn("林哥", prompt)
            for forbidden in ("大学同学", "阿哲", "爬山", "手冲咖啡", "下班后不聊工作"):
                self.assertNotIn(forbidden, prompt)

    def test_clear_sources_preserves_profile(self):
        uid = self.profiles.save(self.contact, "旧识", {"address": "林哥"})
        original = self.profiles.entries()
        ticket = self.candidates.begin_job(self.profiles, uid, self.contact)
        self.candidates.commit_job(self.profiles, ticket, extract_candidates_local(FICTIONAL_MESSAGES))
        self.assertTrue(self.candidates.entries())
        win = ContactDialog(self.profiles, self.contact, candidates=self.candidates)
        self.addCleanup(win.close)
        win.picker.setCurrentIndex(win.picker.findData(uid))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            win.clear_btn.click()
        self.assertFalse(self.candidates.entries())
        self.assertEqual(original, self.profiles.entries())

    def test_main_open_profiles_wires_messages_and_epoch(self):
        uid = self.profiles.save(self.contact, "旧识", {"address": "林哥"})
        state = dict(chat="林哲", job=None, app="wechat", contact_epoch=3,
                     profile_live=[("her", "本次消息", None, None, None)])
        ui = Mock()
        ui.current_chat.return_value = "林哲"
        chat = dict(senders=[], target=None, history=[("her", "平时直接叫我阿哲就行", None, 102)])
        with patch.multiple(main, ov=ui, state=state, chats={"林哲": chat}, create=True), \
                patch.multiple(main.settings, data_dir=lambda: self.root, memory_enabled=lambda: False), \
                patch("app.contactwin.ContactDialog") as dialog, patch.object(main, "refresh_analysis") as refresh:
            dialog.return_value.chosen = uid
            dialog.return_value.changed = set()
            dialog.return_value.rows = self.profiles.entries()
            main.open_profiles()
            _, kwargs = dialog.call_args
            self.assertEqual(kwargs["messages"], state["profile_live"])
            self.assertEqual(kwargs["epoch_fn"](), 3)
            refresh.assert_called_once_with(
                profile=(self.contact, uid, self.profiles.confirmed(self.contact, uid))
            )


if __name__ == "__main__":
    unittest.main()
