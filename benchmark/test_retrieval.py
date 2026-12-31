"""Offline checks for the retrieval benchmark, without model files or SDKs."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from benchmark import retrieval as bench
from core import semantic
from core.memory import MemoryStore


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.store = MemoryStore(root.name)
        for name in ("core.semantic.embed_texts", "socket.socket.connect"):
            guard = patch(name, side_effect=AssertionError("unexpected online lookup"))
            guard.start()
            self.addCleanup(guard.stop)

    def test_fixture_has_one_older_target_per_query_and_no_repeated_queries(self):
        queries = bench.fixture(self.store)
        messages = self.store.load(bench.CHAT)["messages"]
        self.assertEqual(len(messages), 80)
        self.assertEqual(len({m["text"] for m in messages}), len(messages))
        self.assertEqual(len({q for _, q, _ in queries} | {bench.WARMUP}), 41)
        for group in ("direct", "paraphrase"):
            ids = [target for name, _, target in queries if group == name]
            self.assertEqual(ids, [m["id"] for m in messages[:20]])

    def test_missing_embedding_is_explicit_keyword_fallback(self):
        baseline = bench.run()
        with patch.object(bench, "LocalModel", side_effect=AssertionError):
            result = bench.run(self.root, self.root)
        self.assertEqual(result["mode"], "keyword")
        self.assertEqual(result["fallback"], "missing_embedding_files")
        self.assertEqual(result["missed_ids"], baseline["missed_ids"])
        self.assertGreater(result["hits"], 0)
        self.assertLess(result["hits"], 40)

    def test_missing_reranker_still_uses_local_embeddings(self):
        (self.root / "tokenizer.json").touch()
        (self.root / "onnx").mkdir()
        (self.root / "onnx/model_int8.onnx").touch()
        with patch.object(bench, "LocalModel") as model:
            model.return_value.embed.side_effect = lambda texts: [[1.0, 0.0] for _ in texts]
            result = bench.run(self.root, self.root / "missing")
            model.assert_called_once_with(self.root)
            # One cold call for the archive and warmup, then only new queries.
            sizes = [len(c.args[0]) for c in model.return_value.embed.call_args_list]
            self.assertEqual(sizes, [81] + [1] * 40)
        self.assertEqual(result["mode"], "hybrid")
        self.assertEqual(result["fallback"], "missing_reranker_files")
        self.assertFalse(any(k[0] == bench.CHAT for k in semantic._QUERY_CACHE))

    def test_reranking_can_rescue_a_later_candidate(self):
        hits = [{"id": i} for i in range(1, 7)]
        encoder, reranker = Mock(), Mock()
        reranker.rerank.return_value = list(reversed(hits))
        with patch.object(semantic, "hybrid_retrieve", return_value=hits) as hybrid:
            chosen, pool = bench.search(self.store, "虚构问题", encoder, reranker, 1)
            self.assertEqual(hybrid.call_args.kwargs["top_k"], bench.POOL)
            self.assertIs(hybrid.call_args.kwargs["embed_fn"], encoder.embed)
        self.assertEqual(chosen, [{"id": 6}])
        self.assertEqual(pool, hits)

    def test_empty_candidates_never_reach_the_reranker(self):
        reranker = Mock()
        self.assertEqual(bench.search(self.store, "虚构问题", Mock(), reranker, 4), ([], []))
        reranker.rerank.assert_not_called()

    def test_chronological_hits_and_nearest_rank_p95_exclude_warmup(self):
        queries = [("direct", str(i), 2) for i in range(20)]
        ticks = [0, 1, 3]
        for i in range(1, 21):
            ticks.extend([10, 10 + i / 1000])
        with patch.object(bench, "perf_counter", side_effect=ticks), \
                patch.object(self.store, "retrieve", return_value=[{"id": 1}, {"id": 2}]):
            result = bench.measure(self.store, queries, None, None, 4)
        self.assertEqual(result["recall"], 1)
        self.assertEqual(result["p95_ms"], 19)
        self.assertEqual(result["cold_ms"], 3000)
