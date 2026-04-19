"""Inverted index writer + BM25 ranker.

Storage layout lives in ``storage.py``; this module is purely the
algorithmic surface (token counting + BM25 scoring).
"""

from __future__ import annotations

import math
from collections import Counter

from .storage import Storage


class Indexer:
    """Append-style writer. Crawler workers call ``add_document``."""

    def __init__(self, storage: Storage):
        self.storage = storage

    def add_document(self, page_id: int, tokens: list[str]) -> None:
        if not tokens:
            return
        tf = Counter(tokens)
        self.storage.write_postings(page_id, dict(tf))


class BM25Search:
    """Standard BM25 with k1=1.5, b=0.75."""

    def __init__(self, storage: Storage, k1: float = 1.5, b: float = 0.75):
        self.storage = storage
        self.k1 = k1
        self.b = b

    def search(self, query_tokens: list[str], limit: int = 20) -> list[dict]:
        if not query_tokens:
            return []
        N = max(self.storage.page_count(), 1)
        avgdl = max(self.storage.avg_doc_len(), 1.0)

        scores: dict[int, float] = {}
        meta: dict[int, tuple[str, str, int, str | None]] = {}

        for term in set(query_tokens):
            df = self.storage.get_df(term)
            if df == 0:
                continue
            # BM25 IDF (Robertson/Spärck Jones form, +1 to avoid negatives)
            idf = math.log(1 + (N - df + 0.5) / (df + 0.5))
            for p in self.storage.get_postings(term):
                page_id = p["page_id"]
                tf = p["tf"]
                dl = p["doc_len"] or 1
                norm = tf * (self.k1 + 1) / (
                    tf + self.k1 * (1 - self.b + self.b * dl / avgdl)
                )
                scores[page_id] = scores.get(page_id, 0.0) + idf * norm
                meta[page_id] = (p["url"], p["origin"], p["depth"], p["title"])

        ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        return [
            {
                "url": meta[pid][0],
                "origin": meta[pid][1],
                "depth": meta[pid][2],
                "title": meta[pid][3],
                "score": score,
            }
            for pid, score in ranked
        ]
