"""离线评测记忆进入起草上下文前的召回结果。仅用虚构数据和临时目录。"""
import tempfile
import unittest

from core.memory import MemoryStore


class MeetingRecallTests(unittest.TestCase):
    def test_same_question_different_histories(self):
        old = "周六下午三点图书馆东门见。"
        later = "周日上午十点图书馆东门见。"
        moved = "周六下午三点图书馆西门见。"
        cases = [
            ("保留", "", old),
            ("改期", "改到周日上午十点。", later),
            ("取消", "这次见面取消。", None),
            ("提议未确认", "周日怎么样？先不改。", old),
            ("只换地点", "改在西门，时间不变。", moved),
        ]
        query = ["图书馆见面是什么时候，在哪里？"]
        with tempfile.TemporaryDirectory() as root:
            store = MemoryStore(root)
            for chat, change, expected in cases:
                with self.subTest(chat=chat):
                    store.append(chat, [("her", old)])
                    first = "- [约定] " + old
                    store.set_summary(chat, first, through_id=1)
                    # 固定摘要结果，仅测分层和检索，不把模型提取能力混入结果。
                    if change:
                        store.append(chat, [("her", change)])
                        card = "- [约定] " + expected if expected else "- [近期] 改聊卡片。"
                        store.set_summary(chat, card, through_id=2,
                                          removed=[first] if expected != old else [])
                    for batch in range(4):
                        store.append(chat, [("her", f"第{batch}组卡片采用配色{i}。")
                                            for i in range(20)])
                        last = store.load(chat)["messages"][-1]["id"]
                        store.set_summary(chat, f"- [近期] 讨论第{batch}组配色。", through_id=last)
                    hits = store.retrieve(chat, query)
                    self.assertIn(old, [hit["text"] for hit in hits])
                    summary, history = store.reply_memory(chat, query, hits)
                    if expected:
                        self.assertIn(expected, summary)
                    else:
                        self.assertNotIn("图书馆", summary)
                    if expected != old:
                        self.assertNotIn(old, summary)
                    self.assertNotIn(old, "\n".join(history))

            # 模拟切换会话后才到达的旧检索结果，两个会话都有 id=1。
            store.append("另一个会话", [("her", "卡片已经做好了。")])
            stale = store.retrieve("保留", query)
            self.assertEqual(store.reply_memory("另一个会话", query, stale), ("", []))
