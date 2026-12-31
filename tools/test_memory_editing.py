"""离线回归测试：验证 Issue #14（长期记忆编辑、事件时间线、待办管理、旧存档迁移与写入失败原子回退）。"""
from __future__ import annotations

from datetime import date
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PySide6.QtWidgets import QApplication

from app import archivewin, i18n
from core import memory, memory_layers
import main


class MemoryEditingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.store = memory.MemoryStore(self.root)
        self.chat = "模拟甲"

    def _draft_memory(self, chat, query_text, *, store=None, today=None):
        st = store or self.store
        hits = st.retrieve(chat, [query_text])
        return st.reply_memory(chat, [query_text], hits, today=today)

    def test_fact_source_edit_delete_and_restart_persistence(self):
        self.store.append(self.chat, [
            ("her", "我喜欢喝红茶。", None, "2026-04-01 10:00:00"),
            ("her", "平时通勤骑公路车。", None, "2026-04-01 10:05:00"),
            ("her", "今晚炖了排骨汤。", None, "2026-04-01 10:10:00"),
        ])
        self.store.set_summary(
            self.chat,
            "- [事实] 我喜欢喝红茶。\n- [事实] 对方骑车上下班。",
            included_ids=[1, 2, 3],
        )

        # 查看来源：原文 vs 批次
        facts = self.store.list_memory(self.chat, "facts")
        self.assertEqual(len(facts), 2)
        quote_fact = next(f for f in facts if "红茶" in f["text"])
        batch_fact = next(f for f in facts if "骑车" in f["text"])
        self.assertEqual(quote_fact["source"], "quote")
        self.assertEqual(quote_fact["source_ids"], [1])
        self.assertEqual(quote_fact["sources"][0]["message"]["text"], "我喜欢喝红茶。")
        self.assertEqual(batch_fact["source"], "batch")
        self.assertEqual(batch_fact["source_ids"], [1, 2, 3])

        # 编辑原文事实 -> 保留旧墓碑阻止旧原文回流，同时写入手动更正
        self.store.edit_memory_item(
            self.chat, "facts", quote_fact["index"],
            text="对方现在改喝绿茶，不喝红茶。", reason="本人纠正偏好",
        )
        # 删除批次事实 -> 不参与起草，但不误伤同批无关消息（排骨汤）
        batch_now = next(f for f in self.store.list_memory(self.chat, "facts") if "骑车" in f["text"])
        self.store.delete_memory_item(self.chat, "facts", batch_now["index"], reason="不再通勤骑车")

        # 模拟重启：用全新 MemoryStore 实例重读磁盘存档
        restarted = memory.MemoryStore(self.root)
        summary_tea, hits_tea = self._draft_memory(self.chat, "红茶", store=restarted)
        self.assertIn("改喝绿茶", summary_tea)
        self.assertNotIn("我喜欢喝红茶", summary_tea + "".join(hits_tea))

        summary_bike, hits_bike = self._draft_memory(self.chat, "骑车", store=restarted)
        self.assertNotIn("骑车", summary_bike + "".join(hits_bike))
        _, hits_soup = self._draft_memory(self.chat, "排骨汤", store=restarted)
        self.assertTrue(any("排骨汤" in h for h in hits_soup))

        # 验证 main.prepare_memory 端到端链路也不再带入旧事实/已删除事实
        with patch.object(main, "memory_store", restarted), \
                patch.multiple(main.settings, memory_enabled=lambda: True, semantic_enabled=lambda: False,
                               context=lambda: 1, retrieval_top_k=lambda: 5), \
                patch.object(main, "voice_profile", return_value=""):
            mem = main.prepare_memory(self.chat, [("her", "还喝红茶或骑车吗？")])
        self.assertIn("改喝绿茶", mem["summary"])
        self.assertNotIn("我喜欢喝红茶", mem["summary"] + "".join(mem["relevant"]))
        self.assertNotIn("骑车", mem["summary"] + "".join(mem["relevant"]))

        # 验证可查看失效原因（含手动更正与删除原因）
        restarted_facts = restarted.list_memory(self.chat, "facts")
        superseded = next(f for f in restarted_facts if f["status"] == memory_layers.SUPERSEDED)
        deleted = next(f for f in restarted_facts if f["status"] == memory_layers.DELETED)
        self.assertEqual(superseded["reason"], "本人纠正偏好")
        self.assertEqual(deleted["reason"], "不再通勤骑车")
        desc = memory_layers.describe(restarted.load(self.chat), "facts")
        self.assertIn("本人纠正偏好", desc)
        self.assertIn("不再通勤骑车", desc)

    def test_event_and_todo_chronological_timeline_and_lifecycle(self):
        self.store.append(self.chat, [
            ("her", "2030-05-20 去植物园拍照。", None, "2030-04-01 09:00:00"),
            ("her", "2030-05-05 交项目周报。", None, "2030-04-01 09:05:00"),
            ("her", "2030-05-12 在图书馆还书。", None, "2030-04-01 09:10:00"),
        ])
        self.store.set_summary(
            self.chat,
            "- [事件] 2030-05-20 去植物园拍照。\n"
            "- [约定] 2030-05-05 交项目周报。\n"
            "- [约定] 2030-05-12 在图书馆还书。",
            included_ids=[1, 2, 3],
        )
        # 再手动新增一个无日期事件
        self.store.add_memory_item(self.chat, "events", "找时间一起看画展。", kind="event")

        # 验证按时间线排序（有日期按升序，无日期在后）及事件/待办区分
        timeline = self.store.list_memory(self.chat, "events")
        self.assertEqual([e["sort_time"] for e in timeline], ["2030-05-05", "2030-05-12", "2030-05-20", ""])
        self.assertEqual(timeline[0]["kind"], "todo")
        self.assertEqual(timeline[1]["kind"], "todo")
        self.assertEqual(timeline[2]["kind"], "event")
        self.assertEqual(timeline[3]["kind"], "event")

        # 1) 改期：2030-05-12 还书 -> 2030-05-25
        book_item = next(e for e in timeline if "还书" in e["text"])
        self.store.reschedule_memory_item(
            self.chat, book_item["index"], "2030-05-25", reason="周末下雨改期",
        )
        # 2) 标记完成：2030-05-05 交周报
        report_item = next(e for e in self.store.list_memory(self.chat, "events") if "周报" in e["text"])
        self.store.complete_memory_item(self.chat, report_item["index"], reason="已提前提交")
        # 3) 取消：2030-05-20 去植物园拍照
        park_item = next(e for e in self.store.list_memory(self.chat, "events") if "植物园" in e["text"])
        self.store.cancel_memory_item(self.chat, "events", park_item["index"], reason="临时出差取消")

        # 模拟重启并检查时间线、起草过滤与失效原因
        restarted = memory.MemoryStore(self.root)
        after = restarted.list_memory(self.chat, "events", today=date(2030, 5, 1))
        self.assertEqual(
            [e["sort_time"] for e in after],
            ["2030-05-05", "2030-05-12", "2030-05-20", "2030-05-25", ""],
        )
        by_status = {e["status"]: e for e in after if not e["active"]}
        self.assertEqual(by_status[memory_layers.COMPLETED]["reason"], "已提前提交")
        self.assertEqual(by_status[memory_layers.RESCHEDULED]["reason"], "周末下雨改期")
        self.assertEqual(by_status[memory_layers.CANCELLED]["reason"], "临时出差取消")

        # 起草记忆中：新改期(05-25)生效，旧日期(05-12)、已完成(周报)、已取消(植物园)均不再出现
        summary_book, hits_book = self._draft_memory(self.chat, "图书馆还书", store=restarted, today=date(2030, 5, 1))
        self.assertIn("2030-05-25", summary_book)
        self.assertNotIn("2030-05-12", summary_book + "".join(hits_book))

        summary_report, hits_report = self._draft_memory(self.chat, "项目周报", store=restarted, today=date(2030, 5, 1))
        self.assertNotIn("周报", summary_report + "".join(hits_report))

        summary_park, hits_park = self._draft_memory(self.chat, "植物园", store=restarted, today=date(2030, 5, 1))
        self.assertNotIn("植物园", summary_park + "".join(hits_park))

        desc = memory_layers.describe(restarted.load(self.chat), "events", today=date(2030, 5, 1))
        self.assertIn("[2030-05-25] [待办]", desc)
        self.assertIn("周末下雨改期", desc)
        self.assertIn("已提前提交", desc)
        self.assertIn("临时出差取消", desc)

    def test_validity_expiry_for_facts_and_events_and_reactivation(self):
        self.store.append(self.chat, [
            ("her", "最近两周在戒糖。"),
            ("her", "准备参加马拉松。"),
        ])
        self.store.set_summary(
            self.chat,
            "- [事实] 最近两周在戒糖。\n- [事件] 准备参加马拉松。",
            included_ids=[1, 2],
        )
        fact_idx = self.store.list_memory(self.chat, "facts")[0]["index"]
        event_idx = self.store.list_memory(self.chat, "events")[0]["index"]

        self.store.set_memory_expiry(self.chat, "facts", fact_idx, "2030-06-15", today=date(2030, 6, 1))
        self.store.set_memory_expiry(self.chat, "events", event_idx, "2030-06-15", today=date(2030, 6, 1))

        # 有效期内仍参与起草
        s_ok, _ = self._draft_memory(self.chat, "戒糖 马拉松", today=date(2030, 6, 15))
        self.assertIn("戒糖", s_ok)
        self.assertIn("马拉松", s_ok)

        # 超过有效期自动失效，不再参与起草且原句不回流
        s_exp, h_exp = self._draft_memory(self.chat, "戒糖 马拉松", today=date(2030, 6, 16))
        self.assertEqual((s_exp, h_exp), ("", []))
        expired_fact = self.store.list_memory(self.chat, "facts", today=date(2030, 6, 16))[0]
        self.assertEqual(expired_fact["status"], memory_layers.EXPIRED)
        self.assertEqual(expired_fact["reason"], "已过期")

        # 延长有效期后恢复有效
        self.store.set_memory_expiry(self.chat, "facts", fact_idx, "2030-07-01", today=date(2030, 6, 16))
        s_back, _ = self._draft_memory(self.chat, "戒糖", today=date(2030, 6, 20))
        self.assertIn("戒糖", s_back)

        # 非法日期拒绝并保持原数据不变
        with self.assertRaises(ValueError):
            self.store.set_memory_expiry(self.chat, "facts", fact_idx, "2030-02-30")
        with self.assertRaises(ValueError):
            self.store.set_memory_expiry(self.chat, "facts", fact_idx, "下周五")
        self.assertEqual(self.store.list_memory(self.chat, "facts")[0]["until"], "2030-07-01")

    def test_manual_edits_survive_incremental_summary_and_block_stale_bg_writer(self):
        self.store.append(self.chat, [("her", "我喜欢喝红茶。"), ("her", "我怕冷。")])
        self.store.set_summary(
            self.chat, "- [事实] 我喜欢喝红茶。\n- [事实] 我怕冷。", included_ids=[1, 2],
        )
        facts = self.store.list_memory(self.chat, "facts")
        tea_idx = next(f["index"] for f in facts if "红茶" in f["text"])
        cold_idx = next(f["index"] for f in facts if "怕冷" in f["text"])

        self.store.edit_memory_item(
            self.chat, "facts", tea_idx, text="对方改喝乌龙茶。", until="2031-12-31",
            today=date(2026, 6, 1),
        )
        self.store.delete_memory_item(self.chat, "facts", cold_idx, reason="已不适用")

        # 新增消息并运行增量摘要：手动更正、有效期与删除墓碑应全部保留
        self.store.append(self.chat, [("her", "今天下小雨。")])
        resp = json.dumps({"pending": [], "resolved": [], "facts": ["[近期] 今天下小雨。"]})
        with patch("core.jev_client._api_key", return_value="offline"), \
                patch("core.llm.chat", return_value=resp):
            memory.ensure_summary(self.store, self.chat, provider="custom_openai", every=1)

        after = self.store.list_memory(self.chat, "facts", today=date(2026, 6, 1))
        oolong = next(f for f in after if "乌龙茶" in f["text"])
        self.assertEqual(oolong["source"], "manual")
        self.assertEqual(oolong["until"], "2031-12-31")
        self.assertTrue(any(f["status"] == memory_layers.DELETED and "怕冷" in f["text"] for f in after))
        self.assertEqual(self._draft_memory(self.chat, "怕冷", today=date(2026, 6, 1))[1], [])

        # 跨 MemoryStore 实例修订号同步：编辑窗口的修改会中止过期的后台摘要提交
        self.store.append(self.chat, [("her", "周末随便逛逛。")])
        ui_store = memory.MemoryStore(self.root)

        def concurrent_edit(*_args, **_kwargs):
            ui_store.add_memory_item(self.chat, "facts", "对方养了一只英短猫。")
            return json.dumps({"pending": [], "resolved": [], "facts": ["[近期] 过期后台摘要。"]})

        with patch("core.jev_client._api_key", return_value="offline"), \
                patch("core.llm.chat", side_effect=concurrent_edit):
            memory.ensure_summary(self.store, self.chat, provider="custom_openai", every=1)

        self.assertIn("英短猫", self.store.get_summary(self.chat))
        self.assertNotIn("过期后台摘要", self.store.get_summary(self.chat))

    def test_legacy_archive_migration_v0_and_v1_and_corrupt_protection(self):
        # 1) 旧版 v0 存档（无 layers、无 included_ids、字符串 through_id、无标签行）
        legacy_chat = "旧版会话"
        legacy_path = Path(self.store._path(legacy_chat))
        legacy_payload = {
            "chat": legacy_chat,
            "messages": [
                {"id": 1, "who": "her", "text": "我喜欢喝红茶。", "observed_at": "2025-11-01 10:00:00"},
                {"id": 2, "who": "her", "text": "2030-05-09 图书馆见面。", "observed_at": "2025-11-01 10:05:00"},
            ],
            "summary": {
                "text": "偏好：我喜欢喝红茶。\n约定：2030-05-09 图书馆见面。",
                "through_id": "2",
            },
        }
        legacy_path.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf8")
        raw_before = legacy_path.read_bytes()

        # 只读查看与检索不得改写旧存档文件
        facts = self.store.list_memory(legacy_chat, "facts")
        events = self.store.list_memory(legacy_chat, "events")
        self.assertEqual(len(facts), 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["until"], "2030-05-09")
        self.assertEqual(legacy_path.read_bytes(), raw_before)

        # 首次编辑触发无损迁移：保留原消息与游标，写入 layers 并同步摘要
        self.store.edit_memory_item(legacy_chat, "facts", facts[0]["index"], text="偏好：改喝花茶。")
        self.store.reschedule_memory_item(legacy_chat, events[0]["index"], "2030-05-18", reason="旧存档改期")

        restarted = memory.MemoryStore(self.root)
        migrated = restarted.load(legacy_chat)
        self.assertEqual(migrated["summary"]["layers"]["version"], memory_layers.VERSION)
        self.assertEqual(migrated["summary"]["included_ids"], [1, 2])
        self.assertEqual(len(migrated["messages"]), 2)
        summary_out, hits_out = self._draft_memory(legacy_chat, "红茶 图书馆", store=restarted, today=date(2030, 5, 1))
        self.assertIn("花茶", summary_out)
        self.assertIn("2030-05-18", summary_out)
        self.assertNotIn("红茶", summary_out + "".join(hits_out))
        self.assertNotIn("2030-05-09", summary_out + "".join(hits_out))

        # 2) 旧版 v1 分层存档（仅有 closed/until，无 status/reason/kind）
        v1_chat = "旧版分层"
        v1_path = Path(self.store._path(v1_chat))
        v1_payload = {
            "chat": v1_chat,
            "messages": [{"id": 1, "who": "her", "text": "周六去书店。"}],
            "summary": {
                "text": "- [约定] 周六去书店。",
                "through_id": 1,
                "included_ids": [1],
                "updated_at": "",
                "layers": {
                    "version": 1,
                    "facts": [],
                    "events": [
                        {"text": "已取消：周五看电影。", "source": "quote", "source_ids": [], "closed": True, "until": None},
                        {"text": "周六去书店。", "source": "quote", "source_ids": [1], "closed": False, "until": None},
                    ],
                    "recent": [],
                },
            },
        }
        v1_path.write_text(json.dumps(v1_payload, ensure_ascii=False), encoding="utf8")
        v1_events = self.store.list_memory(v1_chat, "events")
        old_cancelled = next(e for e in v1_events if "看电影" in e["text"])
        self.assertEqual(old_cancelled["status"], memory_layers.CANCELLED)
        self.assertEqual(old_cancelled["reason"], "已取消")

        # 3) 损坏的分层存档禁止被覆盖
        bad_chat = "损坏存档"
        bad_path = Path(self.store._path(bad_chat))
        bad_raw = json.dumps({
            "chat": bad_chat, "messages": [],
            "summary": {"text": "旧摘要", "through_id": 0, "included_ids": [], "layers": {"version": 99}},
        }, ensure_ascii=False)
        bad_path.write_text(bad_raw, encoding="utf8")
        with self.assertRaises(ValueError):
            self.store.add_memory_item(bad_chat, "facts", "不会覆盖")
        self.assertEqual(bad_path.read_text(encoding="utf8"), bad_raw)

    def test_atomic_write_failure_rollback_preserves_original_archive(self):
        self.store.append(self.chat, [
            ("her", "我喜欢喝红茶。"),
            ("her", "2030-05-09 在图书馆见面。"),
        ])
        self.store.set_summary(
            self.chat,
            "- [事实] 我喜欢喝红茶。\n- [约定] 2030-05-09 在图书馆见面。",
            included_ids=[1, 2],
        )
        path = Path(self.store._path(self.chat))
        before_bytes = path.read_bytes()
        before_rev = self.store.summary_revision(self.chat)

        # 故障 1：os.replace 替换失败（模拟磁盘满/文件占用）
        with patch("os.replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.store.edit_memory_item(self.chat, "facts", 0, text="不会写入的新事实。")
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(self.store.summary_revision(self.chat), before_rev)

        # 故障 2：json.dump 写入中途异常
        with patch("core.local_store.json.dump", side_effect=OSError("write interrupted")), \
                self.assertRaises(OSError):
            self.store.delete_memory_item(self.chat, "facts", 0, reason="写入失败")
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(self.store.summary_revision(self.chat), before_rev)

        # 故障 3：临时文件创建权限失败
        with patch("core.local_store.tempfile.NamedTemporaryFile", side_effect=PermissionError("readonly")), \
                self.assertRaises(PermissionError):
            self.store.reschedule_memory_item(self.chat, 0, "2030-05-20")
        self.assertEqual(path.read_bytes(), before_bytes)
        self.assertEqual(list(path.parent.iterdir()), [path])
        self.assertEqual(self.store.summary_revision(self.chat), before_rev)

        # 故障 4：旧存档迁移时写入失败，原旧存档必须原封不动
        legacy_chat = "旧版回退"
        legacy_path = Path(self.store._path(legacy_chat))
        legacy_path.write_text(json.dumps({
            "chat": legacy_chat,
            "messages": [{"id": 1, "who": "her", "text": "喜欢红茶。"}],
            "summary": {"text": "偏好：喜欢红茶。", "through_id": 1},
        }, ensure_ascii=False), encoding="utf8")
        legacy_before = legacy_path.read_bytes()
        with patch("os.replace", side_effect=OSError("io error")), self.assertRaises(OSError):
            self.store.edit_memory_item(legacy_chat, "facts", 0, text="改喝绿茶。")
        self.assertEqual(legacy_path.read_bytes(), legacy_before)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir()), sorted([path.name, legacy_path.name]))

    def test_cross_session_isolation_for_manual_edits(self):
        for chat in ("模拟甲", "模拟乙"):
            self.store.append(chat, [
                ("her", "我喜欢喝红茶。"),
                ("her", "2030-05-09 图书馆见面。"),
            ])
            self.store.set_summary(
                chat,
                "- [事实] 我喜欢喝红茶。\n- [约定] 2030-05-09 图书馆见面。",
                included_ids=[1, 2],
            )

        # 仅编辑/取消模拟甲，模拟乙必须完全不受影响
        self.store.edit_memory_item("模拟甲", "facts", 0, text="模拟甲改喝白开水。")
        self.store.cancel_memory_item("模拟甲", "events", 0, reason="模拟甲取消")

        s_a, h_a = self._draft_memory("模拟甲", "红茶 图书馆", today=date(2030, 5, 1))
        self.assertIn("白开水", s_a)
        self.assertNotIn("红茶", s_a + "".join(h_a))
        self.assertNotIn("图书馆", s_a + "".join(h_a))

        s_b, _ = self._draft_memory("模拟乙", "红茶 图书馆", today=date(2030, 5, 1))
        self.assertIn("红茶", s_b)
        self.assertIn("图书馆", s_b)
        self.assertNotIn("白开水", s_b)

    def test_shared_status_schema_alignment_with_issue15_and_no_prompt_leakage(self):
        self.store.append(self.chat, [("her", "2030-05-09 图书馆见面。")])
        path = Path(self.store._path(self.chat))
        data = self.store.load(self.chat)
        data["summary"] = {
            "text": "- [事实] 对方不吃香菜。",
            "through_id": 1,
            "included_ids": [1],
            "updated_at": "",
            "layers": {
                "version": 1,
                "facts": [{
                    "text": "对方不吃香菜。",
                    "source": "manual",
                    "source_ids": [],
                    "status": memory_layers.ACTIVE,
                    "closed": False,
                    "until": None,
                    "reason": "",
                    "evidence_ids": [],
                    "closed_by": [],
                }],
                "events": [{
                    "text": "2030-05-09 图书馆见面。",
                    "source": "quote",
                    "source_ids": [1],
                    "status": memory_layers.CANCELLED,
                    "closed": True,
                    "until": "2030-05-09",
                    "reason": "已取消",
                    "evidence_ids": [1],
                    "closed_by": [1],
                }],
                "recent": [],
            },
        }
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf8")

        loaded = self.store.load(self.chat)
        layers = memory_layers.read(loaded["summary"], loaded["messages"])
        self.assertEqual(memory_layers.item_status(layers["events"][0]), memory_layers.CANCELLED)
        self.assertFalse(memory_layers.is_active(layers["events"][0]))
        self.assertEqual(memory_layers.invalidation_reason(layers["events"][0]), "已取消")

        summary, history = self._draft_memory(self.chat, "香菜 图书馆", today=date(2030, 5, 1))
        self.assertIn("香菜", summary)
        self.assertNotIn("图书馆", summary + "".join(history))
        # 起草提示词中不能泄露内部状态/来源元数据
        for meta in ("source_ids", "evidence_ids", "closed_by", "manual", "cancelled"):
            self.assertNotIn(meta, summary)

    def test_stale_editor_refuses_to_overwrite_other_changes(self):
        self.store.append(self.chat, [("her", "我喜欢喝红茶。")])
        self.store.set_summary(self.chat, "- [事实] 我喜欢喝红茶。", included_ids=[1])
        win = archivewin.ArchiveWindow(self.store)
        self.addCleanup(win.close)
        win.show()
        self.app.processEvents()
        win.layerBox.setCurrentIndex(win.layerBox.findData("facts"))
        win.entryBox.setCurrentIndex(win.entryBox.findData(0))
        win.entryTextEdit.setText("来自旧窗口的修改。")
        memory.MemoryStore(self.root).edit_memory_item(self.chat, "facts", 0, text="新的更正。")
        before = self.store.load(self.chat)
        win.saveEntryButton.click()
        self.assertEqual(self.store.load(self.chat), before)
        self.assertTrue(win.editStatusLabel.text())

    def test_archive_window_headless_ui_end_to_end(self):
        self.addCleanup(i18n.reload, i18n.language())
        i18n.reload("zh")
        self.store.append(self.chat, [
            ("her", "我喜欢喝红茶。", None, "2030-04-01 10:00:00"),
            ("her", "2030-05-15 在咖啡馆见面。", None, "2030-04-01 10:05:00"),
            ("her", "2030-05-08 还小说。", None, "2030-04-01 10:10:00"),
        ])
        self.store.set_summary(
            self.chat,
            "- [事实] 我喜欢喝红茶。\n"
            "- [事件] 2030-05-15 在咖啡馆见面。\n"
            "- [约定] 2030-05-08 还小说。",
            included_ids=[1, 2, 3],
        )

        win = archivewin.ArchiveWindow(self.store)
        self.addCleanup(win.close)
        win.show()
        self.app.processEvents()

        # 1) 切到长期事实：查看来源、编辑、设置有效期、新增、删除
        win.layerBox.setCurrentIndex(win.layerBox.findData("facts"))
        self.assertTrue(win.editorPanel.isVisible())
        win.entryBox.setCurrentIndex(win.entryBox.findData(0))
        self.assertIn("原文", win.detailLabel.text())
        self.assertIn("#1", win.detailLabel.text())
        self.assertIn("我喜欢喝红茶", win.detailLabel.text())

        win.entryTextEdit.setText("对方改喝花茶。")
        win.untilEdit.setText("2031-01-01")
        win.reasonEdit.setText("口头确认")
        win.saveEntryButton.click()
        self.assertIn("已保存", win.editStatusLabel.text())

        # 新增一条手动事实
        win.entryBox.setCurrentIndex(0)
        win.entryTextEdit.setText("对方对花生过敏。")
        win.saveEntryButton.click()
        self.assertIn("已新增", win.editStatusLabel.text())

        # 单独设置有效期并删除该手动事实
        peanut_idx = next(f["index"] for f in self.store.list_memory(self.chat, "facts") if "花生" in f["text"])
        win.entryBox.setCurrentIndex(win.entryBox.findData(peanut_idx))
        win.untilEdit.setText("2032-08-01")
        win.expiryButton.click()
        self.assertIn("已更新有效期", win.editStatusLabel.text())

        win.entryBox.setCurrentIndex(win.entryBox.findData(peanut_idx))
        win.reasonEdit.setText("误记删除")
        win.deleteEntryButton.click()
        self.assertIn("已删除", win.editStatusLabel.text())

        # 切到仅已失效筛选，确认可查看失效原因
        win.statusFilterBox.setCurrentIndex(win.statusFilterBox.findData("inactive"))
        win.entryBox.setCurrentIndex(win.entryBox.findData(peanut_idx))
        self.assertIn("误记删除", win.detailLabel.text())

        # 2) 切到事件与待办时间线：改期、标记完成、取消
        win.statusFilterBox.setCurrentIndex(win.statusFilterBox.findData("all"))
        win.layerBox.setCurrentIndex(win.layerBox.findData("events"))
        summary_text = win.summaryBox.toPlainText()
        self.assertLess(summary_text.index("2030-05-08"), summary_text.index("2030-05-15"))

        book_idx = next(e["index"] for e in self.store.list_memory(self.chat, "events") if "还小说" in e["text"])
        win.entryBox.setCurrentIndex(win.entryBox.findData(book_idx))
        win.reasonEdit.setText("当面已还")
        win.completeButton.click()
        self.assertIn("已标记完成", win.editStatusLabel.text())

        cafe_idx = next(e["index"] for e in self.store.list_memory(self.chat, "events") if "咖啡馆" in e["text"])
        win.entryBox.setCurrentIndex(win.entryBox.findData(cafe_idx))
        win.untilEdit.setText("2030-05-22")
        win.reasonEdit.setText("改约下周")
        win.rescheduleButton.click()
        self.assertIn("已改期", win.editStatusLabel.text())

        new_cafe_idx = next(
            e["index"] for e in self.store.list_memory(self.chat, "events")
            if e["active"] and "2030-05-22" in e["text"]
        )
        win.entryBox.setCurrentIndex(win.entryBox.findData(new_cafe_idx))
        win.reasonEdit.setText("临时取消")
        win.cancelButton.click()
        self.assertIn("已取消", win.editStatusLabel.text())

        # 3) UI 写入失败回退：原存档保持不变，错误提示可见
        path = Path(self.store._path(self.chat))
        before_bytes = path.read_bytes()
        win.entryBox.setCurrentIndex(0)
        win.entryTextEdit.setText("写入失败不应落盘。")
        with patch("os.replace", side_effect=OSError("disk full")):
            win.saveEntryButton.click()
        self.assertIn("保存失败", win.editStatusLabel.text())
        self.assertEqual(path.read_bytes(), before_bytes)

        # 4) 韩文切换与重绘不报错
        i18n.reload("ko")
        win.retranslate()
        self.assertRegex(win.rescheduleButton.text(), "[가-힣]")
        self.assertRegex(win.completeButton.text(), "[가-힣]")
        self.assertRegex(win.deleteEntryButton.text(), "[가-힣]")


if __name__ == "__main__":
    unittest.main()
