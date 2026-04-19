"""Crawler + parser unit/integration tests.

Spins up a tiny local HTTP site to exercise the BFS, depth limit,
back-pressure, rate limiter, and resume code paths without depending on
the public internet.
"""

from __future__ import annotations

import http.server
import os
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from urllib.parse import urlparse

# Make ``src`` importable when tests are run from the project root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.crawler import Crawler, RateLimiter
from src.index import Indexer
from src.parser import canonicalize_url, parse_html
from src.storage import Storage


# ---------------------------------------------------------------------------
# Tiny in-process site
# ---------------------------------------------------------------------------

class _SiteHandler(http.server.BaseHTTPRequestHandler):
    pages: dict[str, str] = {}

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        path = urlparse(self.path).path
        body = self.pages.get(path)
        if body is None:
            self.send_error(404)
            return
        b = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)


def _start_site(pages: dict[str, str]):
    handler = _SiteHandler
    handler.pages = pages
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestCrawler(unittest.TestCase):
    def setUp(self):
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self.db_path = path
        self.storage = Storage(self.db_path)
        self.indexer = Indexer(self.storage)

    def tearDown(self):
        self.storage.close()
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass

    # --- pure-function tests -------------------------------------------------

    def test_canonicalize_url(self):
        self.assertEqual(
            canonicalize_url("HTTP://Example.COM:80/Foo/"),
            "http://example.com/Foo",
        )
        self.assertEqual(
            canonicalize_url("https://example.com/"),
            "https://example.com/",
        )
        self.assertEqual(
            canonicalize_url("https://example.com/page?id=42#section"),
            "https://example.com/page?id=42",
        )
        self.assertIsNone(canonicalize_url("mailto:a@b.com"))
        self.assertIsNone(canonicalize_url("javascript:void(0)"))
        self.assertIsNone(canonicalize_url(""))

    def test_parse_extracts_links_text_title(self):
        html = (
            "<html><head><title>Hello World</title></head>"
            "<body><p>Visible content here.</p>"
            '<a href="/x">x</a>'
            '<a href="https://other.example/y">y</a>'
            "<script>secret_token</script>"
            "<style>.k{}</style></body></html>"
        )
        title, text, links = parse_html(html, base_url="http://example.com/")
        self.assertEqual(title, "Hello World")
        self.assertIn("Visible content", text)
        self.assertNotIn("secret_token", text)
        self.assertIn("http://example.com/x", links)
        self.assertIn("https://other.example/y", links)

    # --- frontier / dedup ----------------------------------------------------

    def test_no_duplicate_frontier(self):
        self.assertTrue(self.storage.add_to_frontier("http://x.test/p", "http://x.test/", 0))
        self.assertFalse(self.storage.add_to_frontier("http://x.test/p", "http://x.test/", 1))

    def test_resume_resets_inflight(self):
        self.storage.add_to_frontier("http://x.test/p", "http://x.test/", 0)
        rows = self.storage.claim_pending(limit=10)
        self.assertEqual(len(rows), 1)
        # Simulate crash: row is now 'inflight'. Nothing else should be claimed.
        self.assertEqual(len(self.storage.claim_pending(limit=10)), 0)
        # Reset and re-claim.
        self.storage.reset_inflight()
        rows2 = self.storage.claim_pending(limit=10)
        self.assertEqual(len(rows2), 1)

    # --- rate limiter --------------------------------------------------------

    def test_rate_limiter_per_host_interval(self):
        rl = RateLimiter(per_host_interval=0.1, global_rps=0)
        rl.wait("h1")
        t0 = time.monotonic()
        rl.wait("h1")
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.09)

    # --- back-pressure -------------------------------------------------------

    def test_queue_full_signals_back_pressure(self):
        crawler = Crawler(
            self.storage, self.indexer,
            max_depth=1, max_workers=1, queue_capacity=2,
            per_host_interval=0, global_rps=0,
        )
        crawler.queue.put_nowait((1, "http://x/1", "http://x/", 0))
        crawler.queue.put_nowait((2, "http://x/2", "http://x/", 0))
        self.assertTrue(crawler.queue_full())
        self.assertEqual(crawler.queue_depth(), 2)

    # --- end-to-end BFS ------------------------------------------------------

    def test_bfs_respects_depth(self):
        pages = {
            "/":   '<html><body><a href="/a">a</a><a href="/b">b</a></body></html>',
            "/a":  '<html><body><a href="/c">c</a></body></html>',
            "/b":  '<html><body>leaf b</body></html>',
            "/c":  '<html><body>leaf c</body></html>',
        }
        httpd, port = _start_site(pages)
        try:
            crawler = Crawler(
                self.storage, self.indexer,
                max_depth=1, max_workers=2, queue_capacity=20,
                per_host_interval=0, global_rps=0,
            )
            crawler.start(f"http://127.0.0.1:{port}/", 1)
            # Wait for the crawl to drain.
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if (
                    self.storage.get_meta("status") == "done"
                    and crawler.queue_depth() == 0
                    and crawler._inflight == 0
                ):
                    break
                time.sleep(0.2)
            crawler.stop()

            # /, /a, /b should be crawled; /c (depth 2) should NOT.
            self.assertGreaterEqual(self.storage.page_count(), 3)
            from src.search import search
            urls = {u for (u, _, _) in search(self.storage, "leaf")}
            self.assertIn(f"http://127.0.0.1:{port}/b", urls)
            self.assertNotIn(f"http://127.0.0.1:{port}/c", urls)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
