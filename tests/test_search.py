"""Search facade + read-while-write semantics tests."""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.index import Indexer
from src.parser import tokenize
from src.search import search
from src.storage import Storage


class TestSearch(unittest.TestCase):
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

    def _add(self, url, origin, depth, text):
        pid = self.storage.upsert_page(url, origin, depth, "", len(text), 200, None)
        self.indexer.add_document(pid, tokenize(text))

    def test_returns_triples(self):
        self._add("http://a/p1", "http://a/", 0, "alpha bravo")
        self._add("http://a/p2", "http://a/", 1, "alpha bravo charlie")
        results = search(self.storage, "alpha")
        self.assertTrue(all(isinstance(r, tuple) and len(r) == 3 for r in results))
        urls = [r[0] for r in results]
        self.assertIn("http://a/p1", urls)
        self.assertIn("http://a/p2", urls)

    def test_no_match_returns_empty(self):
        self._add("http://a/p1", "http://a/", 0, "hello world")
        self.assertEqual(search(self.storage, "absent"), [])

    def test_search_during_index_concurrent_safe(self):
        """Reads from a separate thread must observe writes immediately
        after they commit (WAL mode, per-thread connections)."""
        self._add("http://a/1", "http://a/", 0, "foo bar")
        self.assertEqual(len(search(self.storage, "foo")), 1)

        # New writer in this thread, search runs in another thread.
        self._add("http://a/2", "http://a/", 1, "foo baz")

        result_box = {}

        def reader():
            # New thread => new sqlite connection => exercises WAL safety.
            result_box["r"] = search(self.storage, "foo")

        t = threading.Thread(target=reader)
        t.start()
        t.join()

        self.assertEqual(len(result_box["r"]), 2)


if __name__ == "__main__":
    unittest.main()
