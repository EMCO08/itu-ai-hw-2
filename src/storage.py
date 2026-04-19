"""SQLite-backed persistence: pages, frontier, inverted index, meta.

Threading model
---------------
* WAL mode is set at schema-init time and persists in the DB file. WAL
  lets readers (search) proceed against the last committed snapshot
  while a writer (the indexer) holds the write lock.
* Each thread gets its own ``sqlite3.Connection`` via ``threading.local``.
* All writes go through ``Storage.writer()``, which takes a process-wide
  ``threading.Lock`` and wraps the work in a SQLite transaction. This
  means: at most one thread writes at a time, but any number can read
  concurrently.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager


SCHEMA = """
CREATE TABLE IF NOT EXISTS pages (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    url          TEXT UNIQUE NOT NULL,
    origin       TEXT NOT NULL,
    depth        INTEGER NOT NULL,
    title        TEXT,
    fetched_at   REAL,
    status_code  INTEGER,
    length       INTEGER,
    error        TEXT,
    doc_len      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pages_origin ON pages(origin);

CREATE TABLE IF NOT EXISTS frontier (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    url       TEXT UNIQUE NOT NULL,
    origin    TEXT NOT NULL,
    depth     INTEGER NOT NULL,
    status    TEXT NOT NULL DEFAULT 'pending',
    added_at  REAL NOT NULL,
    attempts  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_frontier_status ON frontier(status, depth);

CREATE TABLE IF NOT EXISTS terms (
    term  TEXT PRIMARY KEY,
    df    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS postings (
    term     TEXT NOT NULL,
    page_id  INTEGER NOT NULL,
    tf       INTEGER NOT NULL,
    PRIMARY KEY (term, page_id)
);
CREATE INDEX IF NOT EXISTS idx_postings_term ON postings(term);

CREATE TABLE IF NOT EXISTS meta (
    key    TEXT PRIMARY KEY,
    value  TEXT NOT NULL
);
"""


class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        self._write_lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        c = sqlite3.connect(self.db_path)
        try:
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.executescript(SCHEMA)
            c.commit()
        finally:
            c.close()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.db_path, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    @contextmanager
    def writer(self):
        """Process-wide write lock + SQLite transaction."""
        with self._write_lock:
            conn = self._conn()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Frontier
    # ------------------------------------------------------------------
    def add_to_frontier(self, url: str, origin: str, depth: int) -> bool:
        if not url:
            return False
        with self.writer() as c:
            row = c.execute("SELECT 1 FROM pages WHERE url=?", (url,)).fetchone()
            if row:
                return False
            cur = c.execute(
                "INSERT OR IGNORE INTO frontier (url, origin, depth, status, added_at) "
                "VALUES (?,?,?,?,?)",
                (url, origin, depth, "pending", time.time()),
            )
            return cur.rowcount > 0

    def claim_pending(self, limit: int = 50) -> list[dict]:
        """Atomically fetch up to ``limit`` pending rows and mark inflight."""
        with self.writer() as c:
            rows = c.execute(
                "SELECT id, url, origin, depth FROM frontier "
                "WHERE status='pending' ORDER BY depth, id LIMIT ?",
                (limit,),
            ).fetchall()
            ids = [r["id"] for r in rows]
            if ids:
                qmarks = ",".join("?" * len(ids))
                c.execute(
                    f"UPDATE frontier SET status='inflight', attempts=attempts+1 "
                    f"WHERE id IN ({qmarks})",
                    ids,
                )
            return [dict(r) for r in rows]

    def mark_frontier(self, frontier_id: int, status: str) -> None:
        with self.writer() as c:
            c.execute("UPDATE frontier SET status=? WHERE id=?", (status, frontier_id))

    def reset_inflight(self) -> int:
        with self.writer() as c:
            cur = c.execute("UPDATE frontier SET status='pending' WHERE status='inflight'")
            return cur.rowcount

    def frontier_counts(self) -> dict[str, int]:
        c = self._conn()
        rows = c.execute("SELECT status, COUNT(*) AS n FROM frontier GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # ------------------------------------------------------------------
    # Pages
    # ------------------------------------------------------------------
    def upsert_page(
        self,
        url: str,
        origin: str,
        depth: int,
        title: str | None,
        length: int,
        status: int | None,
        error: str | None,
    ) -> int | None:
        with self.writer() as c:
            c.execute(
                """INSERT INTO pages
                       (url, origin, depth, title, fetched_at, status_code, length, error, doc_len)
                   VALUES (?,?,?,?,?,?,?,?,0)
                   ON CONFLICT(url) DO UPDATE SET
                       title=excluded.title,
                       fetched_at=excluded.fetched_at,
                       status_code=excluded.status_code,
                       length=excluded.length,
                       error=excluded.error""",
                (url, origin, depth, title, time.time(), status, length, error),
            )
            row = c.execute("SELECT id FROM pages WHERE url=?", (url,)).fetchone()
            return row["id"] if row else None

    def record_failed_page(
        self, url: str, origin: str, depth: int, status: int | None, error: str | None
    ) -> int | None:
        return self.upsert_page(url, origin, depth, None, 0, status, error)

    def page_count(self) -> int:
        c = self._conn()
        row = c.execute("SELECT COUNT(*) AS n FROM pages WHERE error IS NULL").fetchone()
        return int(row["n"]) if row else 0

    def avg_doc_len(self) -> float:
        c = self._conn()
        row = c.execute(
            "SELECT AVG(doc_len) AS a FROM pages WHERE doc_len > 0"
        ).fetchone()
        return float(row["a"]) if row and row["a"] is not None else 1.0

    # ------------------------------------------------------------------
    # Inverted index
    # ------------------------------------------------------------------
    def write_postings(self, page_id: int, term_tf: dict[str, int]) -> None:
        if not term_tf:
            return
        with self.writer() as c:
            old = c.execute("SELECT term FROM postings WHERE page_id=?", (page_id,)).fetchall()
            if old:
                c.execute("DELETE FROM postings WHERE page_id=?", (page_id,))
                for r in old:
                    c.execute("UPDATE terms SET df=df-1 WHERE term=?", (r["term"],))
            for term, tf in term_tf.items():
                c.execute("INSERT OR IGNORE INTO terms (term, df) VALUES (?, 0)", (term,))
                c.execute("UPDATE terms SET df=df+1 WHERE term=?", (term,))
                c.execute(
                    "INSERT INTO postings (term, page_id, tf) VALUES (?,?,?)",
                    (term, page_id, tf),
                )
            doc_len = sum(term_tf.values())
            c.execute("UPDATE pages SET doc_len=? WHERE id=?", (doc_len, page_id))

    def get_postings(self, term: str) -> list[dict]:
        c = self._conn()
        rows = c.execute(
            "SELECT p.page_id, p.tf, pg.url, pg.origin, pg.depth, pg.title, pg.doc_len "
            "FROM postings p JOIN pages pg ON pg.id = p.page_id "
            "WHERE p.term = ? AND pg.error IS NULL",
            (term,),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_df(self, term: str) -> int:
        c = self._conn()
        row = c.execute("SELECT df FROM terms WHERE term=?", (term,)).fetchone()
        return int(row["df"]) if row else 0

    # ------------------------------------------------------------------
    # Meta
    # ------------------------------------------------------------------
    def set_meta(self, key: str, value) -> None:
        with self.writer() as c:
            c.execute(
                "INSERT INTO meta (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def get_meta(self, key: str) -> str | None:
        c = self._conn()
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None
