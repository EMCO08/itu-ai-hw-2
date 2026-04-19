# Crawler &amp; Search (stdlib only)

A polite single-machine web crawler with an inverted-index BM25 search,
built entirely on the Python standard library. CLI **and** a tiny web
dashboard. Resumable. Safe to search while it indexes.

## Quickstart

```bash
# Requires Python >= 3.11. No dependencies to install.
cd ai_hw_2

# Run the dashboard + JSON API. Open http://127.0.0.1:8000/.
python -m src.main serve

# Or run an indexer in headless mode (no UI).
python -m src.main index https://example.com --depth 2

# Search the local index from the CLI.
python -m src.main search "your query"

# Resume a crawl that was interrupted (Ctrl+C, kill, crash, ...).
python -m src.main resume
# ...or via the UI: click "Resume" with no crawl running.
```

A SQLite file (`crawler.db` by default) is created in the current
directory; pass `--db /path/to/file` to override.

## Architecture

```
                          +---------------------------+
                          |        UI / CLI           |
                          |  (src/server.py + static, |
                          |       src/main.py)        |
                          +-------------+-------------+
                                        |
                                        | JSON API / argparse
                                        v
                          +---------------------------+
                          |          Crawler          |
                          |    (src/crawler.py)       |
                          |                           |
                          |  loader thread  +-------+ |
                          |       |         |Workers| |
                          |       v         | x N   | |
                          |  queue.Queue -> +---+---+ |
                          |  (bounded)         |     |
                          +-------+------------+-----+
                                  |            |
              claim_pending() /   |            |  upsert_page()
              add_to_frontier()   |            |  add_document()
                                  v            v
                          +---------------------------+
                          |   SQLite (WAL mode)       |
                          |   src/storage.py          |
                          |  pages | frontier |       |
                          |  terms | postings | meta  |
                          +-------------+-------------+
                                        ^
                                        | get_postings(),
                                        | get_df(), avg_doc_len()
                                        |
                          +---------------------------+
                          |   BM25 search             |
                          |   (src/index.py,          |
                          |    src/search.py)         |
                          +---------------------------+
```

- **One loader thread** pulls `pending` rows from the SQLite frontier
  and pushes them into a bounded `queue.Queue`.
- **N worker threads** (default 4) pop from the queue, fetch with
  `urllib.request`, parse with `html.parser`, write the page +
  postings, and enqueue children if `depth < k`.
- **One HTTP server thread** (`ThreadingHTTPServer`) serves the
  dashboard and the JSON API.

## Back-pressure

Two mechanisms, both visible in the dashboard:

1. **Bounded queue (`--queue 200` by default).** When the in-memory
   queue is full, the loader thread's `put()` blocks. No new URLs leave
   SQLite until workers drain the queue. The dashboard's banner turns
   **red** when this happens.
2. **Rate limiting.** A per-host minimum interval (`--host-interval`,
   default 1 s) **and** a global RPS cap (`--rps`, default 10/s). When
   the limiter throttles the most recent fetch, the banner turns
   **yellow** and the "Last rate-limit wait" counter goes up.

Set `--rps 0 --host-interval 0` to disable rate limiting (useful for
testing against `localhost`).

## Search-while-indexing

`search()` is safe to call at any time, including while the crawler is
running. The implementation:

- SQLite is opened in **WAL mode** (`PRAGMA journal_mode=WAL`). WAL
  lets readers see the most recent committed snapshot without
  blocking, and without being blocked by, an active writer.
- Writers (the indexer) serialize through a process-wide
  `threading.Lock` *and* a SQLite transaction. So at any instant the
  database state is "all of doc N committed, none of doc N+1 yet."
  A search run mid-batch returns results consistent with that
  snapshot.
- Readers (`search()`) take *no* lock and use independent per-thread
  connections.

A unit test (`tests/test_search.py::test_search_during_index_concurrent_safe`)
exercises this from a separate reader thread.

## Resumability

All durable state lives in SQLite. The `frontier` table has a `status`
column (`pending` / `inflight` / `done` / `failed` / `blocked`) and
the `meta` table records the active `origin` and `max_depth`.

On resume:
1. Any rows still `inflight` (claimed by a worker that didn't finish
   in the previous process) are reset to `pending`.
2. The crawler reads `meta.origin` and `meta.max_depth`, re-seeds the
   frontier (a no-op for already-known URLs), and respawns workers.

Trigger from the CLI (`python -m src.main resume`) or by clicking
**Resume** in the dashboard with no crawl currently running.

## CLI reference

```
python -m src.main --db crawler.db SUBCOMMAND ...

  serve   [--host 127.0.0.1] [--port 8000] [--origin URL]
          [--depth K] [--workers N] [--queue Q]
          [--rps R] [--host-interval S] [--resume]
  index   ORIGIN [--depth K] [--workers N] [--queue Q]
                 [--rps R] [--host-interval S]
  search  QUERY [--limit N]
  resume  [--workers N] [--queue Q] [--rps R] [--host-interval S]
```

Each subcommand prints `--help` for full details.

## HTTP / JSON API

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Dashboard |
| `GET` | `/static/<file>` | Static asset |
| `GET` | `/api/status` | Status snapshot (poll target) |
| `POST` | `/api/start` | `{"origin":"…","k":2}` |
| `POST` | `/api/pause` | Pause workers |
| `POST` | `/api/resume` | Unpause OR resume from disk |
| `POST` | `/api/stop` | Drain and stop |
| `GET` | `/api/search?q=…&limit=20` | Live search |

## Tests

```bash
python -m unittest discover -s tests -v
```

The end-to-end crawl test spins up a local `http.server`-based fake
site on `127.0.0.1` so the suite runs offline.

## Known limitations
- **No JavaScript rendering.** Only static HTML.
- **No IDNA / Unicode hostnames.** ASCII only.
- **No phrase queries / stemming.** BM25 over `[A-Za-z0-9]+` tokens.
- **Tracking parameters are kept** as part of canonical URLs (see
  Conflict 1 in `multi_agent_workflow.md`).
- **Content larger than 5 MB** is recorded as fetched-but-empty.
- `robots.txt` outages (404, timeout) are treated as "no rules". This
  matches major crawlers' behaviour, but it is documented because it
  is a defensible-but-not-universal policy.

## Files
```
ai_hw_2/
├── product_prd.md          # build spec
├── readme.md               # this file
├── recommendation.md       # production deployment notes
├── multi_agent_workflow.md # who decided what, and why
├── agents/                 # one spec per simulated agent
├── src/
│   ├── main.py crawler.py parser.py index.py search.py storage.py server.py
│   └── static/             # index.html, app.js, style.css
├── tests/                  # unittest suite
├── requirements.txt        # (intentionally stdlib-only)
└── .gitignore
```
