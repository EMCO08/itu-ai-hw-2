"""Single entrypoint: CLI subcommands ``serve``, ``index``, ``search``.

Run with ``python -m src.main <subcommand> ...``.
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from .crawler import Crawler
from .index import Indexer
from .search import search as do_search
from .server import start_server
from .storage import Storage


# ---------------------------------------------------------------------------
# Subcommands
# ---------------------------------------------------------------------------

def cmd_serve(args: argparse.Namespace) -> int:
    storage = Storage(args.db)
    indexer = Indexer(storage)
    crawler = Crawler(
        storage,
        indexer,
        max_depth=args.depth,
        max_workers=args.workers,
        queue_capacity=args.queue,
        per_host_interval=args.host_interval,
        global_rps=args.rps,
    )
    static_dir = os.path.join(os.path.dirname(__file__), "static")
    httpd = start_server(args.host, args.port, crawler, storage, static_dir)
    print(f"UI:  http://{args.host}:{args.port}/")
    print(f"DB:  {os.path.abspath(args.db)}")

    if args.origin:
        crawler.start(args.origin, args.depth)
        print(f"Started crawl: {args.origin} (depth={args.depth})")
    elif args.resume:
        ok = crawler.resume()
        print(f"Resume: {'ok' if ok else 'no prior crawl found'}")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nShutting down...")
        crawler.stop()
        httpd.shutdown()
        storage.close()
    return 0


def cmd_index(args: argparse.Namespace) -> int:
    storage = Storage(args.db)
    indexer = Indexer(storage)
    crawler = Crawler(
        storage,
        indexer,
        max_depth=args.depth,
        max_workers=args.workers,
        queue_capacity=args.queue,
        per_host_interval=args.host_interval,
        global_rps=args.rps,
    )
    crawler.start(args.origin, args.depth)
    print(f"Crawling {args.origin} to depth {args.depth}...")
    try:
        while crawler.is_running():
            s = crawler.stats
            print(
                f"  pages={s['pages_crawled']:>5} "
                f"queue={crawler.queue_depth():>3}/{crawler.queue_capacity} "
                f"inflight={crawler._inflight} "
                f"errors={s['fetch_errors']:>3} "
                f"last={(s.get('last_url') or '-')[:60]}",
                flush=True,
            )
            if (
                storage.get_meta("status") == "done"
                and crawler.queue_depth() == 0
                and crawler._inflight == 0
            ):
                break
            time.sleep(2)
    except KeyboardInterrupt:
        print("\nInterrupted.")
    crawler.stop()
    storage.close()
    print(f"Done. Pages indexed: {storage.page_count()}")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    storage = Storage(args.db)
    results = do_search(storage, args.query, limit=args.limit)
    if not results:
        print("No results.")
        storage.close()
        return 0
    for url, origin, depth in results:
        print(f"  {url}")
        print(f"    origin={origin}  depth={depth}")
    storage.close()
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    storage = Storage(args.db)
    indexer = Indexer(storage)
    crawler = Crawler(
        storage,
        indexer,
        max_depth=2,  # overridden by resume()
        max_workers=args.workers,
        queue_capacity=args.queue,
        per_host_interval=args.host_interval,
        global_rps=args.rps,
    )
    ok = crawler.resume()
    if not ok:
        print("No prior crawl to resume.")
        storage.close()
        return 1
    print("Resuming...")
    try:
        while crawler.is_running():
            s = crawler.stats
            print(
                f"  pages={s['pages_crawled']:>5} "
                f"queue={crawler.queue_depth():>3}/{crawler.queue_capacity} "
                f"errors={s['fetch_errors']:>3}",
                flush=True,
            )
            if (
                storage.get_meta("status") == "done"
                and crawler.queue_depth() == 0
                and crawler._inflight == 0
            ):
                break
            time.sleep(2)
    except KeyboardInterrupt:
        pass
    crawler.stop()
    storage.close()
    return 0


# ---------------------------------------------------------------------------
# argparse wiring
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="crawler",
        description="Polite single-machine crawler + BM25 search (stdlib only).",
    )
    p.add_argument("--db", default="crawler.db", help="SQLite database file (default: crawler.db)")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp = sub.add_parser("serve", help="Run the web UI + JSON API.")
    sp.add_argument("--host", default="127.0.0.1")
    sp.add_argument("--port", type=int, default=8000)
    sp.add_argument("--origin", default=None, help="Optional URL to start crawling immediately.")
    sp.add_argument("--depth", type=int, default=2)
    sp.add_argument("--workers", type=int, default=4)
    sp.add_argument("--queue", type=int, default=200, help="In-memory queue capacity (back-pressure).")
    sp.add_argument("--rps", type=float, default=10.0, help="Global max requests per second.")
    sp.add_argument("--host-interval", type=float, default=1.0, help="Min seconds between requests to same host.")
    sp.add_argument("--resume", action="store_true", help="Resume previously interrupted crawl on startup.")
    sp.set_defaults(func=cmd_serve)

    ip = sub.add_parser("index", help="Crawl from origin to depth k (no UI).")
    ip.add_argument("origin")
    ip.add_argument("--depth", type=int, default=2)
    ip.add_argument("--workers", type=int, default=4)
    ip.add_argument("--queue", type=int, default=200)
    ip.add_argument("--rps", type=float, default=10.0)
    ip.add_argument("--host-interval", type=float, default=1.0)
    ip.set_defaults(func=cmd_index)

    sp2 = sub.add_parser("search", help="Search the local index.")
    sp2.add_argument("query")
    sp2.add_argument("--limit", type=int, default=20)
    sp2.set_defaults(func=cmd_search)

    rp = sub.add_parser("resume", help="Resume a previously interrupted crawl (no UI).")
    rp.add_argument("--workers", type=int, default=4)
    rp.add_argument("--queue", type=int, default=200)
    rp.add_argument("--rps", type=float, default=10.0)
    rp.add_argument("--host-interval", type=float, default=1.0)
    rp.set_defaults(func=cmd_resume)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
