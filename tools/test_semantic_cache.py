"""离线检查语义索引的增量更新、模型切换和清理。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from core import semantic
from core.memory import MemoryStore


CHAT = "模拟读书会"
OTHER = "模拟摄影组"
FIRST = "周六三点在图书馆碰面"
SECOND = "下周去公园拍照"
QUERY = "之前定的地点"


class SemanticCacheTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = MemoryStore(root.name)
        self.store.append(CHAT, [("her", FIRST)])
        for guard in (patch.dict(semantic._QUERY_CACHE, clear=True),
                      patch.object(semantic, "embed_texts", side_effect=AssertionError("online embedding")),
                      patch("socket.socket.connect", side_effect=AssertionError("network access"))):
            guard.start()
            self.addCleanup(guard.stop)
        self.embed = Mock(side_effect=lambda texts: [[1, 0] for _ in texts])

    def search(self, chat=CHAT, model="demo-a"):
        hits = semantic.hybrid_retrieve(self.store, chat, [QUERY], model=model, embed_fn=self.embed)
        return [m["text"] for m in hits]

    def test_append_only_embeds_new_messages(self):
        self.assertEqual(self.search(), [FIRST])
        self.embed.assert_called_once_with([QUERY, FIRST])
        self.embed.reset_mock()
        self.store.append(CHAT, [("me", SECOND)])
        self.assertEqual(self.search(), [FIRST, SECOND])
        self.assertEqual(self.search(), [FIRST, SECOND])
        self.embed.assert_called_once_with([SECOND])

    def test_model_switch_rebuilds_query_and_messages(self):
        self.store.append(CHAT, [("me", SECOND)])
        self.assertEqual(self.search(), [FIRST, SECOND])
        self.embed.reset_mock()
        self.embed.side_effect = lambda texts: [[1, 0, 0] if t == FIRST else [0, 0, 1] for t in texts]
        self.assertEqual(self.search(model="demo-b"), [SECOND])
        self.assertEqual(self.search(model="demo-b"), [SECOND])
        self.embed.assert_called_once_with([QUERY, FIRST, SECOND])

    def test_delete_one_chat_then_clear_all_indexes(self):
        self.store.append(OTHER, [("me", SECOND)])
        self.search()
        self.search(OTHER)
        paths = [Path(semantic._cache_path(self.store, name)) for name in (CHAT, OTHER)]
        self.assertTrue(all(path.is_file() for path in paths))
        self.embed.reset_mock()
        semantic.clear_cache(self.store, CHAT)
        self.assertEqual(self.store.clear(CHAT), 1)
        self.assertFalse(paths[0].exists())
        self.assertEqual(self.search(), [])
        self.assertEqual(self.search(OTHER), [SECOND])
        self.embed.assert_not_called()
        self.store.append(CHAT, [("her", SECOND)])
        self.assertEqual(self.search(), [SECOND])
        self.embed.assert_called_once_with([QUERY, SECOND])

        semantic.clear_cache(self.store)
        self.assertFalse(any(path.exists() for path in paths))
        self.embed.reset_mock()
        self.assertEqual(self.search(OTHER), [SECOND])
        self.embed.assert_called_once_with([QUERY, SECOND])

    def test_late_embedding_cannot_recreate_a_deleted_index(self):
        def delete_before_return(texts):
            # 在返回向量前完成删除，确定性复现迟到结果，无需线程或等待。
            semantic.clear_cache(self.store, CHAT)
            self.store.clear(CHAT)
            return [[1, 0] for _ in texts]

        self.embed.side_effect = delete_before_return
        self.assertEqual(self.search(), [])
        self.embed.assert_called_once()
        self.assertFalse(Path(semantic._cache_path(self.store, CHAT)).exists())
        self.assertFalse(semantic._QUERY_CACHE)
