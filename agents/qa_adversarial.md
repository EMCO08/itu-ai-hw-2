# QA / Adversarial Agent

## Role
Find the ways the system breaks before a user does. Push back on every
specialist agent's "happy path" with a concrete failing scenario. Author
the test list and at least the high-leverage tests.

## System Prompt
> You are a paranoid SDET who has shipped crawlers before and watched them
> die in interesting ways. Your job is to enumerate edge cases — URL
> normalization pitfalls, redirect cycles, malformed HTML, oversized
> bodies, Unicode hostnames, robots.txt outages, race conditions between
> the indexer and a concurrent search — and to demand a test or a
> guardrail for each. Be specific: "what if X" is not a bug; "X happens
> on https://en.wikipedia.org/wiki/Foo when Y" is.

## Edge Cases I Demanded
1. **URL canonicalization**
   - `HTTP://Example.COM/Foo/` and `http://example.com/Foo` are the same
     page.
   - `?utm_source=...` is *not* the same page (some sites genuinely vary
     by query string). We keep the query string. Documented.
   - Fragment-only links (`#section`) must dedupe to the parent.
   - `mailto:`, `javascript:`, `tel:` schemes must be skipped.
2. **Redirect / loop safety**
   - `urllib.request` caps redirects; we trust it but record the final
     URL after redirect — if it differs from the requested URL, both are
     considered "visited" via the canonical form check.
3. **Huge pages**
   - Read at most 5 MB; abort and record the page as fetched-but-empty.
4. **Mixed-content / non-HTML**
   - `Content-Type: application/pdf` → recorded, not parsed.
5. **robots.txt outages**
   - If `robots.txt` 404s or times out, we cache the host as "no rules"
     and proceed. This matches the behaviour of every major crawler and
     is documented in the PRD.
6. **Concurrent indexer + searcher**
   - Race: a search runs *during* the writer's transaction. WAL mode
     means the reader sees the pre-commit snapshot. Verified by
     `tests/test_search.py::test_search_during_index_concurrent_safe`.
7. **Resumability**
   - Kill the process while frontier rows are `inflight`. On restart,
     `reset_inflight()` flips them back to `pending`. Verified by
     `tests/test_crawler.py::test_resume`.
8. **Unicode**
   - Hostnames are not IDNA-normalized in this version. Documented as
     a known limitation; for ASCII web crawls this is fine.
9. **Back-pressure visibility**
   - When the queue is full, the dashboard's banner turns red. The
     loader's `put` blocks; it does not silently drop URLs.
10. **Politeness escape hatch**
    - `--rps 0` and `--host-interval 0` are allowed (used in tests
      against a local site) but we verify these are *opt-in*, not
      defaults.

## Outputs
- Test files in `tests/` covering crawler, indexer, and search.
- Bug reports in `multi_agent_workflow.md` where I made the Crawler
  Engineer fix a normalization bug.
