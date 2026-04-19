# Multi-Agent Workflow

This project was built by a simulated team of six specialist agents
collaborating with a human (me) as the final decision-maker.

## The team
| Agent | Owns |
|---|---|
| **Architect** (`agents/architect.md`) | Module boundaries, concurrency model, persistence, back-pressure design |
| **Crawler Engineer** (`agents/crawler_engineer.md`) | Fetcher, frontier, politeness, robots.txt, URL canonicalization |
| **Indexer / Search Engineer** (`agents/indexer_search_engineer.md`) | Tokenization, inverted index, BM25, read-while-write story |
| **UI / CLI Engineer** (`agents/ui_cli_engineer.md`) | argparse CLI, `http.server`-based JSON API, single-page dashboard |
| **QA / Adversarial** (`agents/qa_adversarial.md`) | Edge cases, race conditions, the test list |
| **Documentation** (`agents/documentation.md`) | PRD, README, recommendation, this file |

The rest of this document captures **the moments where they disagreed**
and how I resolved them. The goal is not theatre: each conflict produced
a real change in the final code.

---

## Conflict 1 — URL canonicalization: keep or strip the query string?

**Context.** The Crawler Engineer's first draft of `canonicalize_url`
stripped the query string entirely, on the grounds that "most query
strings are tracking parameters and dedupe better when removed."

**QA Adversarial pushed back:**
> "On any e-commerce or wiki site, `?p=2`, `?id=42`, `?lang=en` produce
> different pages. Stripping the query is a correctness bug. Keep it.
> If you want to fight tracking parameters, write a small allow-list
> later — don't bake the loss into normalization."

**Crawler Engineer's counter:**
> "Then the visited-set will explode on sites that put session IDs in
> the URL."

**Architect's ruling:**
> "QA is right on correctness; you are right on cost. Keep the query
> string. Mitigate cost by capping crawl depth (already in scope) and
> by adding a 5 MB body cap and a per-host interval (already in scope).
> A proper tracking-param allow-list is a future enhancement — log it
> in `recommendation.md`."

**Human decision (me):**
> Keep the query string. The brief says "never crawl the same page
> twice" — same page, not same path. Two URLs that differ only in `?p=2`
> are not the same page. Adopting QA's recommendation.

**Result.** `canonicalize_url` in [src/parser.py](src/parser.py) preserves
the query, lowercases the host, drops default ports, strips the fragment,
and removes a trailing slash from non-root paths.

---

## Conflict 2 — Concurrency model: asyncio or threads?

**Context.** Architect's first sketch used `asyncio.Queue` and an
asyncio fetcher pool. The Indexer/Search Engineer objected.

**Indexer / Search Engineer:**
> "sqlite3 is not asyncio-native. Either we wrap every DB call in
> `loop.run_in_executor`, or we add `aiosqlite` (forbidden by the
> brief). Both are worse than just using threads. The crawler is I/O
> bound either way; threads at this scale are fine."

**Architect's response:**
> "Asyncio is more 'modern', but you are right that the stdlib SQLite
> binding doesn't play. Switching to threads + bounded `queue.Queue`."

**Human decision (me):**
> Threads. The whole point of the language-native constraint is to keep
> the system legible in stdlib terms. Threads + `queue.Queue` + a
> `threading.Lock` for SQLite writes is the most boring, easiest-to-debug
> design and that is exactly what I want to ship today.

**Result.** [src/crawler.py](src/crawler.py) uses a `ThreadPoolExecutor`-style
worker pool of `threading.Thread`s, a single `queue.Queue(maxsize=N)`,
and per-thread SQLite connections via `threading.local`.

---

## Conflict 3 — Where does back-pressure live, and how is it shown?

**Context.** The brief asks for back-pressure that is *visible*. The UI
Engineer wanted a single number ("queue %full"). The Crawler Engineer
wanted to expose three: queue depth, in-flight count, last rate-limit
wait.

**UI / CLI Engineer:**
> "Operators want one signal, not three counters."

**Crawler Engineer:**
> "Operators want to know *why* the system is slow. Three counters tell
> them. One number doesn't distinguish 'queue is full' from 'rate limit
> is throttling'."

**QA Adversarial:**
> "Both. Show the three counters, AND a coloured banner that summarises
> them. Banner red = queue full. Banner yellow = rate-limited recently.
> Banner green = healthy. That way the dashboard works at a glance and
> on close inspection."

**Human decision (me):**
> QA's compromise. Three counters in a grid, one banner above them.
> Cheap to implement and matches how I would actually use this.

**Result.** [src/static/index.html](src/static/index.html) shows the
counters; [src/static/app.js](src/static/app.js) computes the banner
state from `/api/status`.

---

## Conflict 4 — How does `search()` see new pages mid-crawl?

**Context.** The Indexer/Search Engineer proposed an in-memory inverted
index that the crawler appends to and the searcher reads. The Architect
wanted everything in SQLite.

**Indexer / Search Engineer:**
> "In-memory is faster and avoids sqlite3 thread issues."

**Architect:**
> "And it loses on every restart. The brief explicitly asks for
> resumability. Pick the design that satisfies the constraint and is
> good enough."

**Indexer / Search Engineer (revised):**
> "Fine — SQLite in WAL mode. WAL means readers don't block writers.
> A search query mid-write sees the last committed snapshot. That is
> exactly the semantics the brief wants ('reflect new results as they
> are discovered')."

**Human decision (me):**
> SQLite + WAL. Resumability is the 'plus' in the original brief and
> I want it.

**Result.** [src/storage.py](src/storage.py) sets `PRAGMA journal_mode=WAL`
on initialization. Writers serialize through a process-wide
`threading.Lock`. Readers use independent per-thread connections and
never take the write lock.

---

## How conflicts were resolved
The pattern across all four: **the agents do the work; I do the
trade-off.** The agents draft positions and counter-positions; I read
them and pick. When I picked QA's compromise (Conflict 3), I did so
because it cost the team nothing extra — the counters were going to be
in the JSON anyway, and the banner is twenty lines of JS. When I picked
the Architect's "boring threads" answer (Conflict 2), I did so because
shipping today matters more than language elegance.

Where I did *not* override: the BM25 vs TF-IDF choice was a pure expert
call by the Indexer/Search Engineer (BM25 wins on heterogeneous web
text and is no harder to compute), so I accepted it as-is.

## What this looked like operationally
1. The Architect produced a one-pager with module boundaries.
2. The Crawler and Indexer engineers wrote their module specs against
   the Architect's contracts.
3. QA reviewed each spec and produced an edge-case list.
4. Conflicts surfaced; I made the calls above.
5. The UI Engineer built the dashboard against the JSON contract from
   step 2.
6. Documentation Agent wrote the PRD *after* the conflicts were
   resolved, so the spec reflects the decided design — not the first
   draft.
