"""Offline regression tests for #15: memory conflict resolution, cancelled commitment suppression,
complete paraphrase, omitted invalidation IDs, rebuild consistency, #14 shared states,
source tracking, cross-session isolation, and latency/call-count checks.

All dialogues and archives are 100% synthetic and stored in temporary directories.
No external model or embedding API is called.
"""
from __future__ import annotations

from datetime import date
import json
import re
import tempfile
import time
import unittest
from unittest.mock import patch

from core import fast, memory, memory_layers, persona, semantic
import main


def _delta(pending=(), resolved=(), facts=(), obsolete=()):
    return json.dumps(
        {"pending": list(pending), "resolved": list(resolved),
         "facts": list(facts), "obsolete": list(obsolete)},
        ensure_ascii=False,
    )


def _make_fake_embed(clusters):
    """Deterministic offline embedding function for semantic retrieval tests."""
    calls = {"count": 0, "texts": 0}
    dim = len(clusters) + 1

    def embed(texts):
        calls["count"] += 1
        calls["texts"] += len(texts)
        out = []
        for raw in texts:
            vec = [0.0] * dim
            matched = False
            for idx, keywords in enumerate(clusters):
                if any(k in raw for k in keywords):
                    vec[idx] = 1.0
                    matched = True
            if not matched:
                vec[-1] = 1.0
            out.append(vec)
        return out

    return embed, calls


class MemoryConflictTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name
        self.store = memory.MemoryStore(self.root)
        self.chat = "模拟好友甲"
        semantic.clear_cache(self.store)

    def tearDown(self):
        semantic.clear_cache(self.store)

    def _incremental(self, chat, messages, response):
        self.store.append(chat, [("her", t) if isinstance(t, str) else t for t in messages])
        with patch("core.jev_client._api_key", return_value="offline"), \
                patch("core.llm.chat", return_value=response) as model:
            memory.ensure_summary(self.store, chat, provider="custom_openai", every=1)
        return model.call_count

    def _rebuild(self, chat, responses, *, size=60):
        messages = self.store.load(chat)["messages"]
        with patch.object(memory, "SUMMARY_CHUNK", size), \
                patch("core.jev_client._api_key", return_value="offline"), \
                patch("core.llm.chat", side_effect=list(responses)) as model:
            rebuilt = memory.rebuild_summary(messages, provider="custom_openai", cancelled=lambda: False)
        with patch.object(main, "memory_store", self.store):
            main.finish_rebuild(chat, (rebuilt, messages, lambda: False,
                                       lambda _, status: self.assertEqual(status, "摘要已重建")))
        return model.call_count

    def _draft_prompt(self, chat, query_text, *, use_semantic=False, embed_fn=None):
        """Run main.prepare_memory + build_draft_user (the exact prompt sent to draft LLM)."""
        recent = [("her", query_text)]
        real_hybrid = semantic.hybrid_retrieve

        def patched_hybrid(store, title, q_texts, **kw):
            kw["embed_fn"] = embed_fn
            kw["model"] = "fake-embed"
            kw["min_sim"] = 0.6
            return real_hybrid(store, title, q_texts, **kw)

        def patched_cached(store, title, model=None):
            return semantic.cached_vectors(store, title, model="fake-embed")

        with patch.object(main, "memory_store", self.store), \
                patch.multiple(
                    main.settings,
                    memory_enabled=lambda: True,
                    semantic_enabled=lambda: use_semantic,
                    context=lambda: 1,
                    retrieval_top_k=lambda: 4,
                    draft_provider=lambda: "openrouter",
                    embedding_model=lambda: "fake-embed",
                    draft_base_url=lambda: "",
                ), \
                patch.object(main, "voice_profile", return_value=""), \
                patch.object(main.semantic_core, "hybrid_retrieve", side_effect=patched_hybrid), \
                patch.object(main.semantic_core, "cached_vectors", side_effect=patched_cached):
            mem = main.prepare_memory(chat, recent, keep=1)
        prompt = persona.build_draft_user(recent, keep=1, memory=mem)
        memory_section = prompt.split("对话原文")[0]
        return mem, prompt, memory_section

    def _compare_all_four_paths(self, chat, *, query_text, rebuild_responses, embed_fn,
                                must_include=(), must_exclude=(), unrelated_query=None,
                                unrelated_must_include=(), rebuild_size=60):
        """Verify actual draft prompt across incremental/rebuild x keyword/semantic."""
        for mode in ("incremental", "rebuild"):
            if mode == "rebuild":
                self._rebuild(chat, rebuild_responses, size=rebuild_size)
            for use_sem in (False, True):
                with self.subTest(mode=mode, retrieval="semantic" if use_sem else "keyword"):
                    _mem, _prompt, mem_sec = self._draft_prompt(
                        chat, query_text, use_semantic=use_sem, embed_fn=embed_fn
                    )
                    for needle in must_include:
                        self.assertIn(needle, mem_sec)
                    for forbidden in must_exclude:
                        self.assertNotIn(forbidden, mem_sec)
                    if unrelated_query:
                        _u_mem, _u_prompt, u_sec = self._draft_prompt(
                            chat, unrelated_query, use_semantic=use_sem, embed_fn=embed_fn
                        )
                        for keep in unrelated_must_include:
                            self.assertIn(keep, u_sec)

    # ---- Scenario 1: 偏好反转（含遗漏 obsolete 编号、被挤出摘要的旧偏好、同批无关消息、4 路径对比）----
    def test_preference_reversal_omitted_obsolete_all_paths(self):
        embed, _ = _make_fake_embed([
            ("红茶", "绿茶", "喝茶", "温水", "茶"),
            ("排骨汤", "炖汤", "晚饭"),
        ])
        self._incremental(
            self.chat,
            ["我平时特别爱喝红茶。", "对了今晚我炖了玉米排骨汤。"],
            _delta(facts=["[事实] 对方喜欢喝红茶。"]),
        )
        # 模型遗漏 obsolete: [1]！直接写入反转后的新偏好
        self._incremental(
            self.chat,
            ["最近喝红茶胃不舒服，现在完全不喝红茶了，改喝温水。"],
            _delta(facts=["[事实] 对方现在不喝红茶，改喝温水。"]),
        )
        data = self.store.load(self.chat)
        self.assertNotIn("喜欢喝红茶", data["summary"]["text"])
        closed_old = [r for r in data["summary"]["layers"]["facts"] if "喜欢喝红茶" in r["text"]][0]
        self.assertEqual(memory_layers.item_status(closed_old), memory_layers.SUPERSEDED)
        self.assertEqual(memory_layers.invalidation_reason(closed_old), "偏好冲突")

        self._compare_all_four_paths(
            self.chat,
            query_text="今天想喝点红茶吗",
            rebuild_responses=[_delta(facts=["[事实] 对方现在不喝红茶，改喝温水。"])],
            embed_fn=embed,
            must_include=("改喝温水",),
            must_exclude=("喜欢喝红茶", "特别爱喝红茶"),
            unrelated_query="你上次炖的排骨汤怎么样",
            unrelated_must_include=("排骨汤",),
        )

    def test_preference_reversal_antonym_and_displaced_fact(self):
        # 1) 反义轴反转（不吃辣 → 爱吃辣；习惯早起 → 习惯熬夜），模型均遗漏 obsolete
        self._incremental(
            self.chat,
            ["我平时完全不吃辣，也习惯早起。"],
            _delta(facts=["[事实] 对方不吃辣。", "[事实] 对方习惯早起。"]),
        )
        # 塞满 22 条近期话题把旧事实挤出展示摘要
        topics = [f"[近期] 项目记录{i} ".ljust(56, "甲") + "。" for i in range(22)]
        self._incremental(self.chat, ["随便聊聊项目进展。"], _delta(facts=topics))
        self.assertNotIn("早起", self.store.get_summary(self.chat))

        # 2) 用反义表达反转，同时模型遗漏 obsolete
        self._incremental(
            self.chat,
            ["最近爱上吃川菜了，现在特别爱吃辣，而且天天熬夜。"],
            _delta(facts=["[事实] 对方现在特别爱吃辣。", "[事实] 对方现在习惯熬夜。"]),
        )
        summary, history = self.store.reply_memory(
            self.chat, ["吃辣和作息"], self.store.load(self.chat)["messages"][:1]
        )
        self.assertIn("特别爱吃辣", summary)
        self.assertIn("习惯熬夜", summary)
        self.assertNotIn("不吃辣", summary + "".join(history))
        self.assertNotIn("习惯早起", summary + "".join(history))

    # ---- Scenario 2: 只换地点（含遗漏 resolved 编号、同批无关消息、4 路径对比）----
    def test_location_change_only_omitted_resolved_all_paths(self):
        embed, _ = _make_fake_embed([
            ("图书馆", "星巴克", "周六", "见面", "碰面"),
            ("橘猫", "开门", "宠物"),
        ])
        self._incremental(
            self.chat,
            ["周六下午三点我们在图书馆见面吧。", "我家橘猫今天学会开门了。"],
            _delta(pending=["双方约好周六下午三点在图书馆见面。"]),
        )
        # 只换地点且模型遗漏 resolved: [1]
        self._incremental(
            self.chat,
            ["周六下午三点还是照常，不过地点换到星巴克见面吧。"],
            _delta(pending=["双方约好周六下午三点在星巴克见面。"]),
        )
        data = self.store.load(self.chat)
        self.assertNotIn("图书馆", data["summary"]["text"])
        self.assertIn("星巴克", data["summary"]["text"])
        old_ev = [r for r in data["summary"]["layers"]["events"] if "图书馆" in r["text"]][0]
        self.assertEqual(memory_layers.item_status(old_ev), memory_layers.RESCHEDULED)
        self.assertEqual(memory_layers.invalidation_reason(old_ev), "地点变更")

        self._compare_all_four_paths(
            self.chat,
            query_text="周六图书馆那边几点见",
            rebuild_responses=[_delta(pending=["双方约好周六下午三点在星巴克见面。"])],
            embed_fn=embed,
            must_include=("星巴克",),
            must_exclude=("图书馆",),
            unrelated_query="你家橘猫最近怎么样",
            unrelated_must_include=("橘猫",),
        )

    # ---- Scenario 3: 改期（含遗漏 resolved 编号、同批无关消息、4 路径对比）----
    def test_reschedule_omitted_resolved_all_paths(self):
        embed, _ = _make_fake_embed([
            ("周六", "周日", "图书馆", "见面", "改期"),
            ("自行车", "修车", "链条"),
        ])
        self._incremental(
            self.chat,
            ["周六下午三点我们在图书馆见面吧。", "顺便周末准备修一下自行车链条。"],
            _delta(pending=["双方约好周六下午三点在图书馆见面。"]),
        )
        # 改期且模型遗漏 resolved: [1]
        self._incremental(
            self.chat,
            ["周六临时加班，图书馆见面改到周日下午四点吧。"],
            _delta(pending=["双方约好周日下午四点在图书馆见面。"]),
        )
        data = self.store.load(self.chat)
        self.assertNotIn("周六下午三点", data["summary"]["text"])
        self.assertIn("周日下午四点", data["summary"]["text"])
        old_ev = [r for r in data["summary"]["layers"]["events"] if "周六下午三点" in r["text"]][0]
        self.assertEqual(memory_layers.item_status(old_ev), memory_layers.RESCHEDULED)
        self.assertEqual(memory_layers.invalidation_reason(old_ev), "已改期")

        self._compare_all_four_paths(
            self.chat,
            query_text="周六下午图书馆还去吗",
            rebuild_responses=[_delta(pending=["双方约好周日下午四点在图书馆见面。"])],
            embed_fn=embed,
            must_include=("周日下午四点",),
            must_exclude=("周六下午三点",),
            unrelated_query="自行车链条修好了吗",
            unrelated_must_include=("自行车",),
        )

    # ---- Scenario 4: 取消（遗漏 resolved / 单批重建 / 防重建复活 / 取消后再确认）----
    def test_cancellation_omitted_resolved_and_single_chunk_rebuild_all_paths(self):
        embed, _ = _make_fake_embed([
            ("图书馆", "周六", "见面", "碰头", "取消"),
            ("炒饭", "蛋炒饭", "晚饭"),
        ])
        self._incremental(
            self.chat,
            ["周六下午三点我们在图书馆见面吧。", "今晚自己做了蛋炒饭。"],
            _delta(pending=["双方约好周六下午三点在图书馆见面。"]),
        )
        # 模型遗漏 resolved: [1]，仅在 facts 中以改写形式记了一条已取消事件
        self._incremental(
            self.chat,
            ["临时出差，周六线下碰头取消了，这次先算了。"],
            _delta(facts=["[事件] 本周六线下碰头已取消。"]),
        )
        data = self.store.load(self.chat)
        self.assertNotIn("图书馆见面", data["summary"]["text"])
        for ev in data["summary"]["layers"]["events"]:
            self.assertFalse(memory_layers.is_active(ev))

        # 单批重建时模型直接省略已取消约定，只留新话题
        self._compare_all_four_paths(
            self.chat,
            query_text="周六图书馆见面几点",
            rebuild_responses=[_delta(facts=["[近期] 最近在看科幻片。"])],
            embed_fn=embed,
            must_exclude=("图书馆", "周六下午三点"),
            unrelated_query="上次做的蛋炒饭好吃吗",
            unrelated_must_include=("蛋炒饭",),
        )

    def test_cancellation_fresh_single_chunk_rebuild_without_prior_layers(self):
        """无旧分层存档时，单批全量重建遇到同批「先约定后取消」，取消事件仍不得回流。"""
        embed, _ = _make_fake_embed([("图书馆", "见面", "取消"), ("炒饭",)])
        self.store.append(self.chat, [
            ("her", "周六下午三点在图书馆见面吧。"),
            ("her", "今晚做了蛋炒饭。"),
            ("her", "抱歉临时加班，周六图书馆见面取消吧。"),
            ("her", "最近在看科幻片。"),
        ])
        # 此前从未生成过摘要，直接单批重建，模型只输出近期话题
        self._rebuild(self.chat, [_delta(facts=["[近期] 最近在看科幻片。"])], size=60)
        for use_sem in (False, True):
            with self.subTest(retrieval="semantic" if use_sem else "keyword"):
                _mem, _prompt, mem_sec = self._draft_prompt(
                    self.chat, "周六图书馆几点见", use_semantic=use_sem, embed_fn=embed
                )
                self.assertNotIn("图书馆", mem_sec)
                _u_mem, _u_prompt, u_sec = self._draft_prompt(
                    self.chat, "蛋炒饭做法", use_semantic=use_sem, embed_fn=embed
                )
                self.assertIn("蛋炒饭", u_sec)

    def test_cancellation_omitted_resolved_with_unchanged_response_and_zombie_rebuild(self):
        # 1) 模型对明确取消错误返回 {"unchanged": true}
        self._incremental(
            self.chat,
            ["周六下午三点在图书馆见面吧。"],
            _delta(pending=["双方约好周六下午三点在图书馆见面。"]),
        )
        self._incremental(
            self.chat,
            ["周六图书馆见面先取消吧，去不了了。"],
            '{"unchanged":true}',
        )
        _mem, _prompt, mem_sec = self._draft_prompt(self.chat, "周六图书馆几点见")
        self.assertNotIn("图书馆", mem_sec)

        # 2) 重建时模型错误把已取消的旧约定重新输出（无任何取消后的重新确认消息）→ 必须防止复活
        self._rebuild(self.chat, [_delta(pending=["周六在图书馆见面。"])], size=60)
        self.assertNotIn("图书馆", self.store.get_summary(self.chat))
        _mem2, _prompt2, mem_sec2 = self._draft_prompt(self.chat, "周六图书馆几点见")
        self.assertNotIn("图书馆", mem_sec2)

    # ---- Scenario 5: 未确认提议 & 证据不足不自动覆盖已确认事实 ----
    def test_unconfirmed_proposal_and_insufficient_evidence_do_not_overwrite(self):
        self._incremental(
            self.chat,
            ["周六下午三点在图书馆见面吧。", "我平时完全不喝咖啡，最喜欢喝红茶。"],
            _delta(
                pending=["双方约好周六下午三点在图书馆见面。"],
                facts=["[事实] 对方不喝咖啡。", "[事实] 对方喜欢喝红茶。"],
            ),
        )
        # 1) 未确认提议：模型误放进 pending，或试探性提及换地点/换口味
        self._incremental(
            self.chat,
            [
                "要不下周日去美术馆逛逛？还没定，看天气再说。",
                "要不周六改去咖啡馆？还没定，等我确认下排班。",
                "听说黑咖啡也不错，也许以后可以试试？",
                "今天偶尔喝了一口美式。",
            ],
            _delta(
                pending=[
                    "对方提议下周日去美术馆，尚未确认。",
                    "对方询问周六要不要改去咖啡馆，待定。",
                ],
                facts=[
                    "[事实] 对方也许以后可以试试黑咖啡。",
                    "[事实] 对方今天偶尔喝了一口美式。",
                ],
            ),
        )
        data = self.store.load(self.chat)
        active_events = [r["text"] for r in data["summary"]["layers"]["events"] if memory_layers.is_active(r)]
        active_facts = [r["text"] for r in data["summary"]["layers"]["facts"] if memory_layers.is_active(r)]
        # 已确认的周六图书馆见面必须完好保留，未确认提议不得成为有效约定
        self.assertEqual(active_events, ["双方约好周六下午三点在图书馆见面。"])
        self.assertIn("对方不喝咖啡。", active_facts)
        self.assertIn("对方喜欢喝红茶。", active_facts)
        self.assertNotIn("[约定] 对方提议", data["summary"]["text"])

        # 不同主语和并列新增偏好也不得相互覆盖
        self._incremental(
            self.chat,
            [("me", "我不喝红茶。"), ("her", "我也挺喜欢画画的。")],
            _delta(facts=["[事实] 我不喝红茶。", "[事实] 对方喜欢画画。"]),
        )
        _mem, _prompt, mem_sec = self._draft_prompt(self.chat, "周六图书馆见面带红茶还是咖啡")
        self.assertIn("图书馆见面", mem_sec)
        self.assertIn("喜欢喝红茶", mem_sec)
        self.assertIn("不喝咖啡", mem_sec)
        self.assertNotIn("美术馆", mem_sec)

    # ---- Scenario 6: 完全换词（零共享双字词：事件取消 + 偏好反转 + 未知域缓存向量语义屏蔽）----
    def test_complete_paraphrase_zero_shared_bigrams_event_and_preference(self):
        # 6a) 零共享双字词的事件取消
        msg_plan = "这礼拜六午饭后去老地方碰个头，把那套漫画递给你。"
        msg_unrelated = "今晚炖了一锅玉米排骨汤，特别香。"
        sum_plan = "双方约好周末下午线下会面交接书本。"
        self.assertFalse(memory._terms(msg_plan) & memory._terms(sum_plan))  # 确认真·零共享双字词

        embed_ev, _ = _make_fake_embed([
            ("老地方", "漫画", "交接", "书本", "碰个头", "礼拜六", "算了"),
            ("排骨汤", "玉米"),
        ])
        self._incremental(self.chat, [msg_plan, msg_unrelated], _delta(pending=[sum_plan]))
        # 确认来源追踪仍诚实标记为 batch，同时精准定位 evidence_ids=[1] 不波及 #2
        ev_row = self.store.load(self.chat)["summary"]["layers"]["events"][0]
        self.assertEqual(ev_row["source"], "batch")
        self.assertEqual(ev_row["source_ids"], [1, 2])
        self.assertEqual(ev_row.get("evidence_ids"), [1])

        self._incremental(
            self.chat,
            ["这礼拜六临时要加班，老地方碰头先算了，漫画下回再拿。"],
            _delta(resolved=[1]),
        )
        self._compare_all_four_paths(
            self.chat,
            query_text="老地方漫画交接还去吗",
            rebuild_responses=[_delta(facts=["[近期] 最近在忙加班。"])],
            embed_fn=embed_ev,
            must_exclude=("老地方", "漫画", "交接书本"),
            unrelated_query="你炖的排骨汤加玉米了吗",
            unrelated_must_include=("排骨汤",),
        )

        # 6b) 零共享双字词的偏好反转（且模型遗漏 obsolete）+ 挤出摘要后 for_update 仍按概念找回编号
        chat2 = "模拟好友乙"
        msg_pref = "我平时最迷手冲耶加雪菲，每天必来一杯。"
        msg_cat = "我家橘猫昨天学会自己开门了。"
        sum_pref = "对方习惯每日饮用黑咖啡。"
        self.assertFalse(memory._terms(msg_pref) & memory._terms(sum_pref))  # 确认真·零共享双字词

        embed_pref, _ = _make_fake_embed([
            ("耶加雪菲", "手冲", "咖啡", "花茶", "豆子"),
            ("橘猫", "开门"),
        ])
        self._incremental(chat2, [msg_pref, msg_cat], _delta(facts=["[事实] " + sum_pref]))
        # 挤出展示摘要后验证 for_update 能跨词找回旧偏好
        filler = [f"[近期] 闲聊记录{i} ".ljust(56, "乙") + "。" for i in range(22)]
        self._incremental(chat2, ["最近在整理书架。"], _delta(facts=filler))
        self.assertNotIn("黑咖啡", self.store.get_summary(chat2))
        prompt_for_update = memory_layers.for_update(
            self.store.load(chat2),
            [{"who": "her", "text": "医生不让碰耶加雪菲，以后改喝花茶。"}],
            memory._terms,
            memory.fit_summary,
        )
        self.assertIn("黑咖啡", prompt_for_update)

        self._incremental(
            chat2,
            ["医生让我戒掉咖啡因，以后再也不碰那些豆子了，改喝花茶。"],
            _delta(facts=["[事实] 对方戒掉咖啡因，改喝花茶。"]),  # 遗漏 obsolete
        )
        self._compare_all_four_paths(
            chat2,
            query_text="明天给你带点耶加雪菲豆子",
            rebuild_responses=[
                _delta(facts=["[事实] " + sum_pref]),
                _delta(facts=["[事实] 对方戒掉咖啡因，改喝花茶。"]),  # 多批重建同样遗漏 obsolete
            ],
            rebuild_size=2,
            embed_fn=embed_pref,
            must_include=("改喝花茶",),
            must_exclude=("黑咖啡", "耶加雪菲"),
            unrelated_query="你家橘猫最近又学会什么了",
            unrelated_must_include=("橘猫",),
        )

        # 6c) 零共享双字词 + 改期（多批重建遗漏 resolved）
        chat3 = "模拟好友丙"
        embed_res, _ = _make_fake_embed([
            ("老地方", "礼拜六", "周日", "碰个头", "会面", "改到"),
            ("键盘", "轴体"),
        ])
        self._incremental(
            chat3,
            ["这礼拜六午饭后在老地方碰个头。", "新买的机械键盘轴体很顺手。"],
            _delta(pending=["双方约好周末下午在老地方会面。"]),
        )
        self._incremental(
            chat3,
            ["周六临时有事，老地方会面推迟到周日下午四点吧。"],
            _delta(pending=["双方约好周日下午四点在老地方会面。"]),  # 遗漏 resolved
        )
        self._compare_all_four_paths(
            chat3,
            query_text="礼拜六老地方还碰头吗",
            rebuild_responses=[
                _delta(pending=["双方约好周末下午在老地方会面。"]),
                _delta(pending=["双方约好周日下午四点在老地方会面。"]),
            ],
            rebuild_size=2,
            embed_fn=embed_res,
            must_include=("周日下午四点",),
            must_exclude=("礼拜六", "周末下午在老地方"),
            unrelated_query="你那把机械键盘轴体怎么样",
            unrelated_must_include=("机械键盘",),
        )

    def test_complete_paraphrase_unknown_domain_uses_cached_vectors_zero_extra_calls(self):
        """词表之外的任意全新话题完全换词，语义检索复用来回缓存向量精准排除且 0 额外 embedding 调用。"""
        msg_old = "我特别迷阿波罗蓝调黑胶。"
        msg_keep = "阳台薄荷今天长出两片新芽了。"
        msg_cancel = "已经彻底卖掉唱机不听了，换去练油画。"
        embed, embed_calls = _make_fake_embed([
            ("阿波罗", "蓝调", "黑胶", "唱机", "唱片"),
            ("薄荷", "新芽", "阳台"),
        ])
        self._incremental(self.chat, [msg_old, msg_keep], _delta(facts=["[事实] 对方常听复古黑胶唱片。"]))
        self._incremental(self.chat, [msg_cancel], _delta(facts=["[事实] 对方改练油画。"], obsolete=[1]))

        # 先预热一次向量缓存，之后验证查询检索与过滤不再增加额外向量调用
        semantic.warm_cache(self.store, self.chat, model="fake-embed", embed_fn=embed)
        calls_after_warm = embed_calls["count"]

        _mem, _prompt, mem_sec = self._draft_prompt(
            self.chat, "最近还听黑胶唱片吗", use_semantic=True, embed_fn=embed
        )
        self.assertIn("改练油画", mem_sec)
        self.assertNotIn("阿波罗", mem_sec)
        self.assertNotIn("复古黑胶", mem_sec)
        # 仅 query 本身嵌了 1 次，复查同 query 时 0 次调用
        self.assertEqual(embed_calls["count"], calls_after_warm + 1)
        _mem2, _prompt2, mem_sec2 = self._draft_prompt(
            self.chat, "最近还听黑胶唱片吗", use_semantic=True, embed_fn=embed
        )
        self.assertEqual(embed_calls["count"], calls_after_warm + 1)
        self.assertNotIn("阿波罗", mem_sec2)

        # 同批无关消息「薄荷」仍正常召回
        _u_mem, _u_prompt, u_sec = self._draft_prompt(
            self.chat, "阳台薄荷长得怎么样", use_semantic=True, embed_fn=embed
        )
        self.assertIn("薄荷", u_sec)

    # ---- Shared #14 Event State & Source Tracking ----
    def test_shared_issue14_states_source_tracking_and_no_prompt_leakage(self):
        self._incremental(
            self.chat,
            ["2030-05-10 交季度报告。", "我喜欢喝红茶。"],
            _delta(pending=["2030-05-10 交季度报告。"], facts=["[事实] 我喜欢喝红茶。"]),
        )
        data = self.store.load(self.chat)
        # 模拟 #14 手动编辑/标记状态（manual 来源、取消/完成/删除、自定义失效原因与有效期）
        layers = data["summary"]["layers"]
        layers["events"].append({
            "text": "周日陪家人吃饭。",
            "source": "manual",
            "source_ids": [],
            "status": memory_layers.COMPLETED,
            "closed": True,
            "reason": "已完成",
            "until": "2030-05-12",
        })
        layers["facts"].append({
            "text": "旧的手动备注。",
            "source": "manual",
            "source_ids": [],
            "status": memory_layers.DELETED,
            "closed": True,
            "reason": "用户删除",
        })
        self.store._write(self.chat, data)

        reloaded = self.store.load(self.chat)
        parsed = memory_layers.read(reloaded["summary"], reloaded["messages"])
        self.assertEqual(len(parsed["events"]), 2)
        ev_desc = memory_layers.describe(reloaded, "events")
        fact_desc = memory_layers.describe(reloaded, "facts")
        self.assertIn("有效", ev_desc)
        self.assertIn("已完成", ev_desc)
        self.assertIn("手动", ev_desc)
        self.assertIn("原文 #1", ev_desc)
        self.assertIn("已失效", fact_desc)
        self.assertIn("用户删除", fact_desc)

        # 验证已过期状态（today 超过 until）
        active_ev = parsed["events"][0]
        self.assertEqual(memory_layers.item_status(active_ev, today=date(2030, 5, 11)), memory_layers.EXPIRED)
        self.assertEqual(memory_layers.event_state(active_ev, today=date(2030, 5, 11)), "已过期")

        # 确认手动删除/完成条目不进入起草提示词，且来源索引元数据绝不泄露到提示词
        _mem, full_prompt, mem_sec = self._draft_prompt(self.chat, "报告和吃饭安排")
        self.assertIn("交季度报告", mem_sec)
        self.assertNotIn("陪家人吃饭", mem_sec)
        self.assertNotIn("旧的手动备注", mem_sec)
        for meta in ("source_ids", "evidence_ids", "closed_by", "superseded", "原文 #1"):
            self.assertNotIn(meta, full_prompt)

    # ---- Cross-Session Isolation ----
    def test_cross_session_isolation_with_identical_ids_and_texts(self):
        chat_a, chat_b = "会话甲", "会话乙"
        embed, _ = _make_fake_embed([("图书馆", "周六", "见面"), ("红茶", "绿茶")])
        for chat in (chat_a, chat_b):
            self._incremental(
                chat,
                ["周六下午三点在图书馆见面吧。", "我平时喜欢喝红茶。"],
                _delta(
                    pending=["双方约好周六下午三点在图书馆见面。"],
                    facts=["[事实] 对方喜欢喝红茶。"],
                ),
            )
        # 仅在会话甲取消约定并反转偏好；会话乙保持原样
        self._incremental(
            chat_a,
            ["周六图书馆见面取消吧，另外以后不喝红茶改喝绿茶了。"],
            _delta(facts=["[事件] 周六图书馆见面已取消。", "[事实] 对方改喝绿茶，不再喝红茶。"]),
        )
        for use_sem in (False, True):
            with self.subTest(retrieval="semantic" if use_sem else "keyword"):
                _, _, sec_a = self._draft_prompt(chat_a, "周六图书馆和红茶", use_semantic=use_sem, embed_fn=embed)
                _, _, sec_b = self._draft_prompt(chat_b, "周六图书馆和红茶", use_semantic=use_sem, embed_fn=embed)
                self.assertNotIn("图书馆", sec_a)
                self.assertNotIn("喜欢喝红茶", sec_a)
                self.assertIn("改喝绿茶", sec_a)
                self.assertIn("图书馆见面", sec_b)
                self.assertIn("喜欢喝红茶", sec_b)
                self.assertNotIn("改喝绿茶", sec_b)

        # 把会话乙的消息跨会话塞给会话甲的 reply_memory，必须被拒绝
        other_hits = self.store.load(chat_b)["messages"]
        summary_a, history_a = self.store.reply_memory(chat_a, ["图书馆", "红茶"], other_hits)
        self.assertNotIn("图书馆", summary_a + "".join(history_a))
        self.assertFalse(history_a)

    # ---- Fast Draft Prompt End-to-End Integration + Latency & Call-Count Guard ----
    def test_fast_generate_prompt_and_zero_extra_model_calls(self):
        self._incremental(
            self.chat,
            ["周六下午三点在图书馆见面吧。", "我喜欢喝红茶。", "今晚做了番茄炒蛋。"],
            _delta(
                pending=["双方约好周六下午三点在图书馆见面。"],
                facts=["[事实] 对方喜欢喝红茶。"],
            ),
        )
        llm_calls = self._incremental(
            self.chat,
            ["周六图书馆见面取消吧，我现在改喝绿茶不喝红茶了。"],
            _delta(facts=["[事件] 周六见面已取消。", "[事实] 对方改喝绿茶，不喝红茶。"]),
        )
        self.assertEqual(llm_calls, 1)  # 增量摘要不增加额外模型调用

        t0 = time.perf_counter()
        mem, _prompt, _sec = self._draft_prompt(self.chat, "周六图书馆喝红茶吗")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(elapsed_ms, 500.0)

        with patch.object(fast.draft, "chat", return_value='{"high":"好","medium":"嗯","low":"行"}') as mock_chat, \
                patch.object(fast.draft, "_api_key", return_value="offline"):
            fast.generate(
                [("her", "周六图书馆喝红茶吗")], "",
                provider="custom_openai", model="mock", base_url="http://example.invalid/v1",
                keep=4, note="", target=None, memory=mem, timeout=5,
            )
        mock_chat.assert_called_once()
        actual_user_prompt = mock_chat.call_args.args[5][0]
        mem_part = actual_user_prompt.split("对话原文")[0]
        self.assertIn("改喝绿茶", mem_part)
        self.assertNotIn("喜欢喝红茶", mem_part)
        self.assertNotIn("图书馆见面", mem_part)


if __name__ == "__main__":
    unittest.main()
