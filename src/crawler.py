"""BFS crawler with politeness, back-pressure, and resumability.

Architecture
------------
* ``Crawler.start`` seeds the frontier and spawns:
    - ``self._workers``: N worker threads that pop from an in-memory
      ``queue.Queue`` and process pages.
    - ``self._loader``: one thread that pulls pending rows from the DB
      frontier and pushes them into the in-memory queue.
* Back-pressure: the queue is bounded; when full the loader's ``put``
  blocks. Per-host and global rate limits add additional pacing.
* Resumability: every state mutation hits SQLite. On startup any
  ``inflight`` frontier rows are reset to ``pending`` (they were
  claimed by a worker in the previous process).
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import urllib.error
import urllib.request
import urllib.robotparser
from urllib.parse import urlparse

from .index import Indexer
from .parser import canonicalize_url, parse_html, tokenize
from .storage import Storage


USER_AGENT = "AIDersCrawler/1.0 (+contact@example.com)"
DEFAULT_TIMEOUT = 10
MAX_PAGE_SIZE = 5 * 1024 * 1024  # 5 MB

log = logging.getLogger("crawler")


class RateLimiter:
    """Per-host minimum interval AND global RPS cap.

    ``last_wait`` is exposed so the UI can show "yes, we are throttling".
    """

    def __init__(self, per_host_interval: float = 1.0, global_rps: float = 10.0):
        self.per_host_interval = per_host_interval
        self.global_min_interval = 1.0 / global_rps if global_rps > 0 else 0.0
        self._host_last: dict[str, float] = {}
        self._global_last: float = 0.0
        self._lock = threading.Lock()
        self.last_wait: float = 0.0

    def wait(self, host: str) -> None:
        with self._lock:
            now = time.monotonic()
            host_wait = max(0.0, self.per_host_interval - (now - self._host_last.get(host, 0.0)))
            global_wait = max(0.0, self.global_min_interval - (now - self._global_last))
            wait = max(host_wait, global_wait)
        if wait > 0:
            time.sleep(wait)
        with self._lock:
            now = time.monotonic()
            self._host_last[host] = now
            self._global_last = now
            self.last_wait = wait


class RobotsCache:
    """Per-host ``robots.txt`` cache. Fetch failures are treated as 'no rules'."""

    def __init__(self, user_agent: str):
        self.user_agent = user_agent
        self._cache: dict[str, urllib.robotparser.RobotFileParser | None] = {}
        self._lock = threading.Lock()

    def allowed(self, url: str) -> bool:
        try:
            parsed = urlparse(url)
            base = f"{parsed.scheme}://{parsed.netloc}"
            with self._lock:
                rp = self._cache.get(base, "MISS")
            if rp == "MISS":
                rp = urllib.robotparser.RobotFileParser()
                rp.set_url(base + "/robots.txt")
                try:
                    rp.read()
                except Exception:
                    rp = None
                with self._lock:
                    self._cache[base] = rp
            if rp is None:
                return True
            return rp.can_fetch(self.user_agent, url)
        except Exception:
            return True


class Crawler:
    def __init__(
        self,
        storage: Storage,
        indexer: Indexer,
        max_depth: int = 2,
        max_workers: int = 4,
        queue_capacity: int = 200,
        per_host_interval: float = 1.0,
        global_rps: float = 10.0,
        user_agent: str = USER_AGENT,
        timeout: int = DEFAULT_TIMEOUT,
    ):
        self.storage = storage
        self.indexer = indexer
        self.max_depth = max_depth
        self.max_workers = max_workers
        self.queue_capacity = queue_capacity
        self.queue: queue.Queue = queue.Queue(maxsize=queue_capacity)
        self.rate_limiter = RateLimiter(per_host_interval, global_rps)
        self.robots = RobotsCache(user_agent)
        self.user_agent = user_agent
        self.timeout = timeout

        self._workers: list[threading.Thread] = []
        self._loader: threading.Thread | None = None
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._inflight = 0
        self._inflight_lock = threading.Lock()
        self._stats = {
            "pages_crawled": 0,
            "fetch_errors": 0,
            "parse_errors": 0,
            "robots_blocked": 0,
            "last_url": None,
        }
        self._stats_lock = threading.Lock()

    # ------------------------------------------------------------------
    # Observation helpers (for the UI)
    # ------------------------------------------------------------------
    @property
    def stats(self) -> dict:
        with self._stats_lock:
            return dict(self._stats)

    def queue_depth(self) -> int:
        return self.queue.qsize()

    def queue_full(self) -> bool:
        return self.queue.full()

    def is_paused(self) -> bool:
        return self._pause.is_set()

    def is_running(self) -> bool:
        return any(t.is_alive() for t in self._workers)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start(self, origin: str, k: int) -> bool:
        if self.is_running():
            return False
        canonical = canonicalize_url(origin) or origin
        self.max_depth = k
        self._stop.clear()
        self._pause.clear()
        self.storage.set_meta("origin", canonical)
        self.storage.set_meta("max_depth", str(k))
        self.storage.set_meta("status", "running")
        self.storage.add_to_frontier(canonical, canonical, 0)

        self._workers = []
        for i in range(self.max_workers):
            t = threading.Thread(target=self._worker, name=f"worker-{i}", daemon=True)
            t.start()
            self._workers.append(t)
        self._loader = threading.Thread(target=self._loader_loop, name="loader", daemon=True)
        self._loader.start()
        return True

    def resume(self) -> bool:
        origin = self.storage.get_meta("origin")
        max_depth = self.storage.get_meta("max_depth")
        if not origin or not max_depth:
            return False
        self.storage.reset_inflight()
        return self.start(origin, int(max_depth))

    def pause(self) -> None:
        self._pause.set()
        self.storage.set_meta("status", "paused")

    def unpause(self) -> None:
        self._pause.clear()
        self.storage.set_meta("status", "running")

    def stop(self) -> None:
        self._stop.set()
        for _ in self._workers:
            try:
                self.queue.put_nowait(None)
            except queue.Full:
                pass
        for t in self._workers:
            t.join(timeout=2)
        self._workers = []
        self.storage.set_meta("status", "stopped")

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    def _loader_loop(self) -> None:
        idle_ticks = 0
        while not self._stop.is_set():
            if self._pause.is_set():
                time.sleep(0.2)
                continue
            try:
                batch = self.storage.claim_pending(limit=max(1, self.queue_capacity // 2))
            except Exception as e:
                log.exception("loader claim failed: %s", e)
                time.sleep(0.5)
                continue

            if not batch:
                idle_ticks += 1
                if (
                    idle_ticks > 4
                    and self._inflight == 0
                    and self.queue.empty()
                ):
                    self.storage.set_meta("status", "done")
                time.sleep(0.5)
                continue

            idle_ticks = 0
            for row in batch:
                while not self._stop.is_set():
                    try:
                        self.queue.put(
                            (row["id"], row["url"], row["origin"], row["depth"]),
                            timeout=0.5,
                        )
                        break
                    except queue.Full:
                        # Back-pressure: loader blocks here until workers drain.
                        continue

    def _worker(self) -> None:
        while not self._stop.is_set():
            if self._pause.is_set():
                time.sleep(0.2)
                continue
            try:
                item = self.queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            with self._inflight_lock:
                self._inflight += 1
            try:
                self._process(item)
            except Exception as e:
                log.exception("worker error: %s", e)
            finally:
                with self._inflight_lock:
                    self._inflight -= 1

    def _process(self, item: tuple[int, str, str, int]) -> None:
        frontier_id, url, origin, depth = item
        with self._stats_lock:
            self._stats["last_url"] = url

        if not self.robots.allowed(url):
            with self._stats_lock:
                self._stats["robots_blocked"] += 1
            self.storage.mark_frontier(frontier_id, "blocked")
            return

        host = urlparse(url).hostname or ""
        self.rate_limiter.wait(host)

        body, status, error = self._fetch_with_retry(url)
        if body is None:
            with self._stats_lock:
                self._stats["fetch_errors"] += 1
            self.storage.mark_frontier(frontier_id, "failed")
            self.storage.record_failed_page(url, origin, depth, status, error)
            return

        try:
            html_text = body.decode("utf-8", errors="replace")
        except Exception:
            with self._stats_lock:
                self._stats["parse_errors"] += 1
            self.storage.mark_frontier(frontier_id, "failed")
            return

        try:
            title, text, links = parse_html(html_text, base_url=url)
        except Exception:
            with self._stats_lock:
                self._stats["parse_errors"] += 1
            title, text, links = "", "", []

        page_id = self.storage.upsert_page(url, origin, depth, title, len(text), status, None)
        if page_id is not None:
            tokens = tokenize((title or "") + " " + (text or ""))
            self.indexer.add_document(page_id, tokens)
        with self._stats_lock:
            self._stats["pages_crawled"] += 1

        self.storage.mark_frontier(frontier_id, "done")

        if depth < self.max_depth:
            for link in links:
                self.storage.add_to_frontier(link, origin, depth + 1)

    def _fetch_with_retry(
        self, url: str, retries: int = 2, backoff: float = 0.5
    ) -> tuple[bytes | None, int, str | None]:
        last_status = 0
        last_err: str | None = None
        for attempt in range(retries + 1):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status = resp.status
                    ct = (resp.headers.get("Content-Type") or "").lower()
                    if ct and ("html" not in ct and "text" not in ct):
                        return None, status, f"non-html content: {ct}"
                    body = resp.read(MAX_PAGE_SIZE + 1)
                    if len(body) > MAX_PAGE_SIZE:
                        return None, status, "page too large"
                    return body, status, None
            except urllib.error.HTTPError as e:
                last_status = e.code
                last_err = f"HTTP {e.code}"
                if e.code in (429, 503):
                    time.sleep(backoff * (2 ** attempt))
                    continue
                if 400 <= e.code < 500:
                    return None, e.code, last_err
            except urllib.error.URLError as e:
                last_err = f"URL error: {e.reason}"
            except Exception as e:
                last_err = str(e)
            time.sleep(backoff * (2 ** attempt))
        return None, last_status, last_err
