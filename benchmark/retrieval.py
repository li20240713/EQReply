"""Compare local retrieval on the same synthetic archive, one mode per process."""
import argparse
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

from core import semantic
from core.memory import MemoryStore, RETRIEVAL_TOP_K


CASES = Path(__file__).with_name("retrieval_cases.txt")
POOL = 12
CHAT = "虚构检索评测"
WARMUP = "读书会的集合地点在哪里？"


def fixture(store):
    rows = [line.split("|") for line in CASES.read_text(encoding="utf-8").splitlines()]
    # Older facts compete with newer, related messages. Never embed the labels.
    targets = store.append(CHAT, [("her", fact) for fact, _, _, _ in rows])
    store.append(CHAT, [("her", msg) for _, others, _, _ in rows for msg in others.split("/")])
    queries = []
    for i, (_, _, direct, paraphrase) in enumerate(rows):
        queries.append(("direct", direct, targets[i]["id"]))
        queries.append(("paraphrase", paraphrase, targets[i]["id"]))
    return queries


class LocalModel:
    """Local INT8 exports of BGE-M3 and BGE-reranker-v2-m3. No Hub client."""

    def __init__(self, folder):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.enable_padding(pad_id=self.tokenizer.token_to_id("<pad>"))
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        self.session = ort.InferenceSession(
            str(folder / "onnx/model_int8.onnx"), sess_options=options,
            providers=["CPUExecutionProvider"],
        )

    def forward(self, items, output):
        import numpy as np

        batch = self.tokenizer.encode_batch(items)
        inputs = {
            "input_ids": np.array([s.ids for s in batch], dtype=np.int64),
            "attention_mask": np.array([s.attention_mask for s in batch], dtype=np.int64),
        }
        return self.session.run([output], inputs)[0]

    def embed(self, texts):
        # hybrid_retrieve computes cosine similarity, including normalization.
        return self.forward(texts, "last_hidden_state")[:, 0, :].tolist()

    def rerank(self, query, hits):
        scores = self.forward([(query, m["text"]) for m in hits], "logits")[:, 0]
        return [hits[i] for i in scores.argsort()[::-1]]


def available(folder):
    return all((folder / name).is_file() for name in ("tokenizer.json", "onnx/model_int8.onnx"))


def search(store, query, encoder, reranker, top_k):
    if encoder is None:
        return store.retrieve(CHAT, [query], top_k=top_k), None
    hits = semantic.hybrid_retrieve(
        store, CHAT, [query], embed_fn=encoder.embed,
        top_k=POOL if reranker else top_k,
    )
    if reranker is None:
        return hits, None
    chosen = reranker.rerank(query, hits)[:top_k] if hits else []
    return chosen, hits


def rss_mib():
    try:
        import psutil
    except ImportError:
        return None
    return round(psutil.Process().memory_info().rss / 2**20, 1)


def measure(store, queries, embed_dir, rerank_dir, top_k):
    fallback = None
    if embed_dir and not available(embed_dir):
        fallback = "missing_embedding_files"
        embed_dir = rerank_dir = None
    elif rerank_dir and not available(rerank_dir):
        fallback = "missing_reranker_files"
        rerank_dir = None

    start = perf_counter()
    encoder = LocalModel(embed_dir) if embed_dir else None
    reranker = LocalModel(rerank_dir) if rerank_dir else None
    loaded = perf_counter()
    search(store, WARMUP, encoder, reranker, top_k)
    cold = perf_counter() - start

    # Every timed query is new, but the message vectors are now on disk.
    times = []
    misses = {"direct": [], "paraphrase": []}
    pool_hits = over_k = 0
    for group, query, target in queries:
        before = perf_counter()
        hits, candidates = search(store, query, encoder, reranker, top_k)
        times.append((perf_counter() - before) * 1000)
        if candidates is not None:
            pool_hits += any(m["id"] == target for m in candidates)
            over_k += len(candidates) > top_k
        # Both core retrievers return their top K in chronological order.
        if not any(hit["id"] == target for hit in hits):
            misses[group].append(target)
    count = len(times)
    found = count - sum(map(len, misses.values()))
    return {
        "mode": "rerank" if reranker else "hybrid" if encoder else "keyword",
        "fallback": fallback, "top_k": top_k,
        "queries": count, "hits": found, "recall": found / count, "missed_ids": misses,
        "pool": {"limit": POOL, "hits": pool_hits, "over_k": over_k} if reranker else None,
        "load_ms": round((loaded - start) * 1000, 2), "cold_ms": round(cold * 1000, 2),
        "p95_ms": round(sorted(times)[math.ceil(count * 0.95) - 1], 2),
        "rss_mib": rss_mib(),
    }


def run(embed_dir=None, rerank_dir=None, top_k=RETRIEVAL_TOP_K):
    with TemporaryDirectory() as root:
        store = MemoryStore(root)
        try:
            return measure(store, fixture(store), embed_dir, rerank_dir, top_k)
        finally:
            semantic.clear_cache(store, CHAT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--embed-dir", type=Path, help="local Xenova/bge-m3 directory")
    parser.add_argument("--rerank-dir", type=Path, help="local BGE reranker directory")
    parser.add_argument("--top-k", type=int, choices=(1, RETRIEVAL_TOP_K), default=RETRIEVAL_TOP_K)
    args = parser.parse_args()
    if args.rerank_dir and not args.embed_dir:
        parser.error("--rerank-dir requires --embed-dir")
    print(json.dumps(run(args.embed_dir, args.rerank_dir, args.top_k)))


if __name__ == "__main__":
    main()
