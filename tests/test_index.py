"""Indexer + BM25 unit tests."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.index import BM25Search, Indexer
from src.parser import tokenize
from src.storage import Storage


class TestIndex(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db_path = path
        self.storage = Storage(self.db_path)
        self.indexer = Indexer(self.storage)

    def tearDown(self):
        self.storage.close()
        for s in ("", "-wal", "-shm"):
            p = self.db_path + s
            if os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    def _add(self, url, text, depth=0, origin="http://o/"):
        page_id = self.storage.upsert_page(url, origin, depth, "", len(text), 200, None)
        self.indexer.add_document(page_id, tokenize(text))
        return page_id

    # ---- tokenization ------------------------------------------------------

    def test_tokenize(self):
        self.assertEqual(tokenize("Hello, World! 123"), ["hello", "world", "123"])
        self.assertEqual(tokenize(""), [])
        self.assertEqual(tokenize(None), [])
        self.assertEqual(tokenize("foo-bar_baz"), ["foo", "bar", "baz"])

    # ---- postings + DF -----------------------------------------------------

    def test_postings_and_df_are_maintained(self):
        self._add("http://x/a", "apple banana apple")
        self._add("http://x/b", "banana cherry")
        self.assertEqual(self.storage.get_df("apple"), 1)
        self.assertEqual(self.storage.get_df("banana"), 2)
        ps = self.storage.get_postings("apple")
        self.assertEqual(len(ps), 1)
        self.assertEqual(ps[0]["tf"], 2)

    # ---- BM25 ranking ------------------------------------------------------

    def test_bm25_ranks_relevant_first(self):
        self._add("http://x/a", "cats and dogs are pets")
        self._add("http://x/b", "pythonic code is elegant")
        self._add("http://x/c", "cats cats cats everywhere cats")
        bm25 = BM25Search(self.storage)
        results = bm25.search(["cats"])
        self.assertGreaterEqual(len(results), 2)
        self.assertEqual(results[0]["url"], "http://x/c")

    def test_bm25_handles_unknown_terms(self):
        self._add("http://x/a", "alpha beta gamma")
        bm25 = BM25Search(self.storage)
        self.assertEqual(bm25.search(["zzzzz_unseen_term"]), [])
        # Mixed: known + unknown should still return the known matches.
        out = bm25.search(["alpha", "zzzzz"])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["url"], "http://x/a")


if __name__ == "__main__":
    unittest.main()
