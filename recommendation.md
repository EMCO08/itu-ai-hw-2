# Production Deployment Recommendation

This system is intentionally a single-process, single-machine crawler
constrained to the Python standard library. To take it to production you
would split the three responsibilities — **fetch**, **index**, **serve**
— into independently scalable services and replace the in-process
SQLite layer with components that handle distribution natively. The
**frontier** becomes a Redis-backed priority queue (or a Kafka topic if
you want at-least-once delivery and replay), keyed by canonical URL
with a per-host politeness lease so a fleet of fetcher workers can be
horizontally scaled without violating rate limits. The **inverted
index** is sharded by `term → page_id` partition (consistent-hashing
the term, not the URL) and persisted in OpenSearch / Elasticsearch or a
custom postings store on RocksDB, with the document row store backed by
PostgreSQL or a columnar warehouse for analytics. The **search API** is
a stateless service that fan-outs to the index shards, merges scores,
and re-ranks; it is read-only and trivially horizontally scalable
behind a load balancer. Crucially, **read and write paths separate**:
fetcher workers only write; the search service only reads. This is the
production analogue of the WAL-mode read-while-write pattern we use
in-process today.

For **observability**, every fetcher emits structured logs (URL, host,
status, latency, retry count) and exposes Prometheus-style metrics for
queue depth per host, in-flight count, robots-blocked rate, and HTTP
status histograms — the same signals the dashboard surfaces today, just
aggregated across replicas. **Politeness** is enforced *at the queue*
(a host's lease is held by at most one worker for the duration of one
fetch), not in worker code, so adding capacity can never accidentally
DoS a target. **Resumability** is inherent once state lives in Redis /
Kafka and the document/postings stores, but you would still want
durable checkpointing of "last committed page per crawl" in a small
metadata DB so a partially-completed crawl can be diffed against its
goal. The migration path from this codebase is incremental: pull
`Storage` behind an interface, swap the frontier table for Redis, and
finally swap the postings tables for the sharded index — each step is
testable in isolation against the unit tests already in `tests/`.
