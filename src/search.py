"""Public search facade.

Returns ``(relevant_url, origin_url, depth)`` triples per the brief.
Safe to invoke while the crawler is still running: WAL mode in
``storage.py`` lets readers see the last committed snapshot without
blocking the writer.
"""

from __future__ import annotations

from .index import BM25Search
from .parser import tokenize
from .storage import Storage


def search(storage: Storage, query: str, limit: int = 20) -> list[tuple[str, str, int]]:
    tokens = tokenize(query)
    bm25 = BM25Search(storage)
    results = bm25.search(tokens, limit=limit)
    return [(r["url"], r["origin"], r["depth"]) for r in results]
