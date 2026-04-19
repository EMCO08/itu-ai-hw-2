# Product Requirements Document — Crawler + Search

**Status.** Approved. This PRD is the authoritative build spec; an AI or
junior engineer should be able to implement the system from this document
alone. Where a decision was contested, see
[`multi_agent_workflow.md`](multi_agent_workflow.md).

---

## 1. Problem
We need a single-machine system that, given a seed URL and a maximum
hop count, builds an inverted index of the reachable web subgraph and
exposes a search interface over it. Search must be runnable while the
indexer is still working and must reflect newly discovered pages in
near-real-time.

## 2. Goals
1. `index(origin, k)` performs a BFS crawl from `origin` up to depth `k`,
   never visiting the same canonical URL twice.
2. `search(query)` returns a ranked list of `(relevant_url, origin_url, depth)`
   triples computed from a TF-IDF or BM25 inverted index.
3. The system is *polite*: respects `robots.txt`, sets a `User-Agent`,
   honours per-host rate limits, retries transient errors with backoff,
   and times out cleanly.
4. The system applies *back-pressure*: a bounded work queue and a
   maximum global RPS, both surfaced in the UI.
5. The system is *resumable*: killing the process and restarting it
   continues from the last persisted frontier state.
6. Both a CLI and a minimal web UI exist for: starting / pausing /
   resuming a crawl, observing progress, and searching.

## 3. Non-goals
- Multi-machine / distributed crawling. (Scope is single-machine.
  Distributed roadmap lives in `recommendation.md`.)
- JavaScript rendering / headless-browser execution.
- Phrase queries, faceted search, autocomplete.
- Authentication, multi-tenancy, persistent user accounts.
- Stemming or language-specific tokenization.
- IDNA / Unicode hostname normalization (ASCII only).

## 4. Functional Specification

### 4.1 `index(origin, k)`
- Inputs: `origin` (string URL), `k` (int ≥ 0).
- Behaviour:
  1. Canonicalize `origin`, insert it into the frontier with `depth=0`
     and `origin=origin`.
  2. Worker threads dequeue URLs, fetch them politely, parse links and
     text, persist the page, append to the inverted index, and enqueue
     newly discovered links with `depth+1` (only if `depth+1 ≤ k`).
  3. The same canonical URL is never crawled twice; a UNIQUE constraint
     in the `frontier` table enforces this even under concurrent
     enqueue races.
- Returns: nothing (mutates persistent state). Progress observable via
  `/api/status` or the CLI.

### 4.2 `search(query)`
- Inputs: `query` (string).
- Behaviour: tokenize, look up postings per term, score with BM25,
  rank, and return triples.
- Returns: `list[tuple[relevant_url: str, origin_url: str, depth: int]]`.
- May be invoked at any time, including while `index()` is in progress.

### 4.3 Lifecycle controls
- `start(origin, k)`: idempotent if a crawl is already running (returns
  `False`).
- `pause()`: workers stop pulling new items; in-flight work completes.
- `resume()`: if a crawl is paused, unpause; otherwise reload state from
  disk and start workers.
- `stop()`: pause + drain + join workers.

## 5. Non-functional Specification

### 5.1 Scalability (single-machine)
- Target: tens of thousands of pages per hour subject to politeness.
- Bounded memory: frontier and index are on disk; in-memory queue is
  capped (default 200 items).
- Bounded CPU: small fixed worker pool (default 4 threads).

### 5.2 Back-pressure
- **Bounded queue.** `queue.Queue(maxsize=N)`. When the loader thread's
  `put` blocks, no new URLs leave the DB until workers drain the queue.
- **Per-host interval.** Default 1 s between requests to the same host.
- **Global RPS cap.** Default 10 requests per second across all hosts.
- **Visibility.** `/api/status` exposes `queue_depth`, `queue_capacity`,
  `queue_full`, `inflight`, and `rate_limit_last_wait_s`. The dashboard
  paints a red banner when the queue is full and a yellow banner when
  the rate limiter throttled the last request.

### 5.3 Resumability
- All durable state lives in SQLite: `pages`, `frontier`, `terms`,
  `postings`, `meta`.
- The `frontier` table has a `status` column. On startup, any rows in
  `inflight` are reset to `pending` (they were claimed by a worker that
  the previous process didn't finish).
- The `meta` table records the active `origin`, `max_depth`, and overall
  status. `crawler.resume()` reads them and restarts.

### 5.4 Politeness
- `User-Agent: AIDersCrawler/1.0 (+contact@example.com)`.
- `robots.txt` is fetched with `urllib.robotparser` and cached per host.
  Failures are logged and treated as "no rules" (matches the de facto
  behaviour of every major crawler).
- Default timeout: 10 s. Default retries: 2, exponential backoff
  starting at 0.5 s, only on `429 Too Many Requests`, `503 Service
  Unavailable`, and network errors. Other 4xx responses are terminal.
- Body cap: 5 MB. Larger responses are recorded as fetched-but-empty.

### 5.5 Concurrency model
- Threads, not asyncio. Justified: the standard-library SQLite binding
  is synchronous; threads + a write lock + WAL is the simplest
  read-while-write design we can ship in stdlib.
- SQLite in **WAL mode** allows readers (search) to proceed against the
  pre-commit snapshot while writers (indexer) hold the write lock.
- Writers serialize through a process-wide `threading.Lock`. Readers
  never take it.

## 6. Data Model (SQLite)

```sql
CREATE TABLE pages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    url          TEXT UNIQUE NOT NULL,
    origin       TEXT NOT NULL,        -- the seed URL of this crawl
    depth        INTEGER NOT NULL,     -- hops from origin
    title        TEXT,
    fetched_at   REAL,
    status_code  INTEGER,
    length       INTEGER,
    error        TEXT,
    doc_len      INTEGER NOT NULL DEFAULT 0  -- token count, for BM25
);

CREATE TABLE frontier (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    url       TEXT UNIQUE NOT NULL,
    origin    TEXT NOT NULL,
    depth     INTEGER NOT NULL,
    status    TEXT NOT NULL DEFAULT 'pending',  -- pending|inflight|done|failed|blocked
    added_at  REAL NOT NULL,
    attempts  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE terms (
    term  TEXT PRIMARY KEY,
    df    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE postings (
    term     TEXT NOT NULL,
    page_id  INTEGER NOT NULL,
    tf       INTEGER NOT NULL,
    PRIMARY KEY (term, page_id)
);

CREATE TABLE meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
```

## 7. Public API Contracts

### 7.1 Python
```python
# src/crawler.py
class Crawler:
    def start(self, origin: str, k: int) -> bool: ...
    def pause(self) -> None: ...
    def unpause(self) -> None: ...
    def resume(self) -> bool: ...
    def stop(self) -> None: ...
    @property
    def stats(self) -> dict: ...
    def queue_depth(self) -> int: ...
    def queue_full(self) -> bool: ...
    def is_running(self) -> bool: ...
    def is_paused(self) -> bool: ...

# src/search.py
def search(storage, query: str, limit: int = 20) -> list[tuple[str, str, int]]: ...
```

### 7.2 HTTP / JSON API
| Method | Path | Body | Response |
|---|---|---|---|
| `GET`  | `/`              | — | `index.html` |
| `GET`  | `/static/<file>` | — | static asset |
| `GET`  | `/api/status`    | — | full status JSON (see below) |
| `POST` | `/api/start`     | `{"origin": "...", "k": 2}` | `{"started": bool}` |
| `POST` | `/api/pause`     | — | `{"paused": true}` |
| `POST` | `/api/resume`    | — | `{"resumed": bool}` |
| `POST` | `/api/stop`      | — | `{"stopped": true}` |
| `GET`  | `/api/search`    | `?q=...&limit=20` | `{"query": "...", "results": [{"url","origin","depth"}, ...]}` |

Status JSON shape:
```json
{
  "running": true, "paused": false,
  "pages_crawled": 173, "fetch_errors": 4, "robots_blocked": 0,
  "last_url": "https://example.com/page",
  "queue_depth": 12, "queue_capacity": 200, "queue_full": false,
  "inflight": 3,
  "frontier": {"pending": 421, "inflight": 3, "done": 173, "failed": 4},
  "rate_limit_last_wait_s": 0.04,
  "origin": "https://example.com/", "max_depth": "2",
  "overall_status": "running"
}
```

## 8. UI Specification
A single HTML page served at `/`:
- Header: title + status badge (`idle` / `running` / `paused` / `done`).
- "Start a crawl" card: origin input, depth selector, Start / Pause /
  Resume / Stop buttons.
- "Live state" card: a 6-cell grid (pages crawled, queue, in-flight,
  last rate-limit wait, frontier pending, fetch errors), a coloured
  back-pressure banner, the last URL fetched.
- "Search" card: query input, ranked results as a list of clickable
  links with `origin=...  depth=...` underneath.

The page polls `/api/status` once per second.

## 9. Tokenization & Ranking
- Tokenizer: `re.findall(r"[A-Za-z0-9]+", text)`, lowercased. Same
  tokenizer for documents and queries.
- Ranking: BM25 with `k1=1.5`, `b=0.75`. Document length is the token
  count stored on each page row. The `df` column on `terms` is
  maintained incrementally as documents are added.

## 10. Rollout Plan
1. Land `storage.py` with WAL and the schema above.
2. Land `parser.py` (canonicalization + html.parser extractor).
3. Land `crawler.py` (worker pool, loader, rate limiter, robots cache).
4. Land `index.py` and `search.py`.
5. Land `server.py` and `main.py` (CLI).
6. Land static UI.
7. Land tests; CI runs `python -m unittest discover -s tests`.
8. Smoke test: `python -m src.main serve --port 8000`, point at a
   small static site, verify search returns pages while indexing.

## 11. Assumptions Made (documented per the brief's request)
- The crawl is restricted to the **schemes `http` and `https`**; other
  schemes are treated as terminal links.
- We follow links to **any host**, not only the seed's host. Constraining
  to a single host is a one-line change but the brief does not require
  it.
- The `origin` of a page is the **seed URL of the crawl that discovered
  it**, not its parent page. This matches the brief's wording: "origin
  and depth define parameters passed to /index".
- A 3xx redirect to a previously-visited canonical URL is *not* recorded
  twice; `urllib.request` returns the final URL transparently and the
  UNIQUE constraint on `pages.url` and `frontier.url` deduplicates.
- The default `User-Agent` and a placeholder contact email are fine for
  an academic submission. In production they would be configurable
  (and published).
- Tracking parameters in URLs are kept (see Conflict 1 in the workflow
  doc); a per-site allow-list is a future enhancement.
