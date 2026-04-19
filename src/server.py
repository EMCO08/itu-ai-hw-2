"""Tiny ``http.server``-based JSON API + static file server.

Routes
------
``GET  /``                — single-page dashboard
``GET  /static/<file>``   — static asset (HTML/CSS/JS)
``GET  /api/status``      — full status JSON (used for polling)
``POST /api/start``       — body: {"origin": "...", "k": 2}
``POST /api/pause``       — pause the crawler
``POST /api/resume``      — resume / unpause
``POST /api/stop``        — stop the crawler
``GET  /api/search``      — query: ?q=<terms>&limit=20
"""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
from urllib.parse import parse_qs, urlparse

from .search import search as run_search
from .storage import Storage


class _Handler(http.server.BaseHTTPRequestHandler):
    crawler = None  # injected by start_server
    storage: Storage | None = None
    static_dir: str = ""

    def log_message(self, fmt, *args):
        # silence per-request logs to keep the dashboard noise-free
        pass

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------
    def _send_json(self, code: int, payload) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: str, content_type: str) -> None:
        try:
            with open(path, "rb") as f:
                body = f.read()
        except FileNotFoundError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ------------------------------------------------------------------
    # GET
    # ------------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            self._send_file(
                os.path.join(self.static_dir, "index.html"),
                "text/html; charset=utf-8",
            )
            return

        if u.path.startswith("/static/"):
            rel = u.path[len("/static/"):]
            safe = os.path.basename(rel)
            ct = "text/plain"
            if safe.endswith(".html"):
                ct = "text/html; charset=utf-8"
            elif safe.endswith(".css"):
                ct = "text/css"
            elif safe.endswith(".js"):
                ct = "application/javascript"
            self._send_file(os.path.join(self.static_dir, safe), ct)
            return

        if u.path == "/api/status":
            self._send_json(200, self._status())
            return

        if u.path == "/api/search":
            qs = parse_qs(u.query)
            q = qs.get("q", [""])[0]
            try:
                limit = int(qs.get("limit", ["20"])[0])
            except ValueError:
                limit = 20
            results = run_search(self.storage, q, limit=limit)
            self._send_json(
                200,
                {
                    "query": q,
                    "results": [
                        {"url": r[0], "origin": r[1], "depth": r[2]} for r in results
                    ],
                },
            )
            return

        self.send_error(404)

    # ------------------------------------------------------------------
    # POST
    # ------------------------------------------------------------------
    def do_POST(self):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8")) if body else {}
        except Exception:
            payload = {}

        if u.path == "/api/start":
            origin = payload.get("origin")
            try:
                k = int(payload.get("k", 2))
            except (TypeError, ValueError):
                k = 2
            if not origin:
                self._send_json(400, {"error": "origin required"})
                return
            ok = self.crawler.start(origin, k)
            self._send_json(200, {"started": bool(ok)})
            return

        if u.path == "/api/pause":
            self.crawler.pause()
            self._send_json(200, {"paused": True})
            return

        if u.path == "/api/resume":
            if self.crawler.is_running():
                self.crawler.unpause()
                self._send_json(200, {"resumed": True})
            else:
                ok = self.crawler.resume()
                self._send_json(200, {"resumed": bool(ok)})
            return

        if u.path == "/api/stop":
            self.crawler.stop()
            self._send_json(200, {"stopped": True})
            return

        self.send_error(404)

    # ------------------------------------------------------------------
    # Status snapshot
    # ------------------------------------------------------------------
    def _status(self) -> dict:
        s = self.crawler.stats
        fc = self.storage.frontier_counts()
        return {
            "running": self.crawler.is_running(),
            "paused": self.crawler.is_paused(),
            "pages_crawled": s.get("pages_crawled", 0),
            "fetch_errors": s.get("fetch_errors", 0),
            "robots_blocked": s.get("robots_blocked", 0),
            "last_url": s.get("last_url"),
            "queue_depth": self.crawler.queue_depth(),
            "queue_capacity": self.crawler.queue_capacity,
            "queue_full": self.crawler.queue_full(),
            "inflight": self.crawler._inflight,
            "frontier": fc,
            "rate_limit_last_wait_s": round(self.crawler.rate_limiter.last_wait, 3),
            "origin": self.storage.get_meta("origin"),
            "max_depth": self.storage.get_meta("max_depth"),
            "overall_status": self.storage.get_meta("status"),
        }


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_server(host: str, port: int, crawler, storage: Storage, static_dir: str):
    """Start the HTTP server in a daemon thread; return the server object."""
    handler = _Handler
    handler.crawler = crawler
    handler.storage = storage
    handler.static_dir = static_dir
    httpd = ThreadingHTTPServer((host, port), handler)
    t = threading.Thread(target=httpd.serve_forever, name="http-server", daemon=True)
    t.start()
    return httpd
