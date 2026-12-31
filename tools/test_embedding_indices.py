"""离线验证嵌入响应与查询、历史消息的对应关系。"""
import io
import json
import tempfile
import unittest
from unittest.mock import patch

from core import semantic
from core.memory import MemoryStore


def response(*items):
    return io.BytesIO(json.dumps({"data": items}).encode())


class EmbeddingIndexTests(unittest.TestCase):
    def batch(self, *items):
        with patch("urllib.request.urlopen", return_value=response(*items)):
            return semantic._embed_batch(["甲", "乙"], model="fake", base="https://example.invalid",
                                         key="offline")

    def test_invalid_vector_never_reaches_cache(self):
        for value in ("12", ["1"], [True], [None], [float("nan")], [float("inf")], [10**400], {"1": 2}):
            with self.subTest(value=value), self.assertRaises(semantic.SemanticError):
                self.batch({"embedding": value}, {"embedding": [1]})

    def test_out_of_order_indices_restore_input_order(self):
        self.assertEqual(self.batch({"index": 1, "embedding": [0, 1]},
                                    {"index": 0, "embedding": [1, 0]}),
                         [[1, 0], [0, 1]])

    def test_unindexed_responses_keep_positional_order(self):
        self.assertEqual(self.batch({"embedding": [1, 0]}, {"embedding": [0, 1]}),
                         [[1, 0], [0, 1]])

    def test_indices_must_identify_each_input_exactly_once(self):
        for fields in ({}, {"index": 0}, {"index": 2}, {"index": -1}, {"index": True},
                       {"index": 1.0}, {"index": "1"}, {"index": None}):
            with self.subTest(fields=fields), self.assertRaises(semantic.SemanticError):
                self.batch({"index": 0, "embedding": [1, 0]}, {**fields, "embedding": [0, 1]})

    def test_incomplete_or_malformed_rows_cannot_identify_both_inputs(self):
        first = {"index": 0, "embedding": [1, 0]}
        second = {"index": 1, "embedding": [0, 1]}
        for items in ((first,), (first, second, second), (first, None)):
            with self.subTest(items=items), self.assertRaises(semantic.SemanticError):
                self.batch(*items)

    def test_failed_batch_does_not_cache_vectors_and_can_be_retried(self):
        chat, query = "虚构会话", ["图书馆见面"]
        bad = response({"index": 0, "embedding": [1, 0]}, {"index": 1, "embedding": [0, 1]},
                       {"index": 1, "embedding": [1, 0]})
        good = response({"index": 2, "embedding": [0, 1]}, {"index": 0, "embedding": [1, 0]},
                        {"index": 1, "embedding": [1, 0]})
        with tempfile.TemporaryDirectory() as root, patch.object(semantic, "_QUERY_CACHE", {}), \
                patch.object(semantic, "_endpoint", return_value=("https://example.invalid", "offline")), \
                patch("urllib.request.urlopen", side_effect=[bad, good]) as request:
            store = MemoryStore(root)
            store.append(chat, [("her", "周六在图书馆见面。"), ("her", "今天吃面条。")])

            def search():
                return semantic.hybrid_retrieve(store, chat, query, top_k=1, model="fake")

            with self.assertRaises(semantic.SemanticError):
                search()
            self.assertFalse(semantic._QUERY_CACHE)
            self.assertFalse(semantic._load_cache(store, chat, "fake")["vectors"])
            self.assertEqual(store.retrieve(chat, query)[0]["id"], 1)
            self.assertEqual(search()[0]["id"], 1)
            self.assertEqual(request.call_count, 2)
            self.assertEqual(request.call_args_list[0].args[0].data, request.call_args_list[1].args[0].data)
            # 成功后的第三次检索应命中缓存。
            self.assertEqual(search()[0]["id"], 1)
            self.assertEqual(request.call_count, 2)
