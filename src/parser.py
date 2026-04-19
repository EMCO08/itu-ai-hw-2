"""HTML parsing, URL canonicalization, and tokenization (stdlib only)."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlparse, urlunparse


_TOKEN_RE = re.compile(r"[A-Za-z0-9]+")


def tokenize(text: str | None) -> list[str]:
    """Tokenizer used identically for documents and queries."""
    if not text:
        return []
    return [t.lower() for t in _TOKEN_RE.findall(text)]


def canonicalize_url(url: str | None) -> str | None:
    """Normalize a URL for the visited-set.

    Rules:
      * scheme must be http or https (others return None)
      * host is lowercased
      * default port is dropped (80 for http, 443 for https)
      * fragment is removed
      * a trailing slash on a non-root path is removed
      * query string is preserved (it can be page-significant)
    """
    if not url:
        return None
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return None
        host = (parsed.hostname or "").lower()
        if not host:
            return None
        port = parsed.port
        if (parsed.scheme == "http" and port == 80) or (
            parsed.scheme == "https" and port == 443
        ):
            port = None
        netloc = host if port is None else f"{host}:{port}"
        path = parsed.path or "/"
        if path != "/" and path.endswith("/"):
            path = path[:-1]
        return urlunparse((parsed.scheme, netloc, path, "", parsed.query, ""))
    except Exception:
        return None


class _LinkTextExtractor(HTMLParser):
    """Pulls out links, the title, and visible text. Skips script/style."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: list[str] = []
        self.text_parts: list[str] = []
        self.title_parts: list[str] = []
        self._in_title = False
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self._skip_depth += 1
        elif tag == "title":
            self._in_title = True
        elif tag == "a":
            for k, v in attrs:
                if k == "href" and v:
                    self.links.append(v)

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._skip_depth > 0:
            return
        if self._in_title:
            self.title_parts.append(data)
        else:
            self.text_parts.append(data)


def parse_html(html: str, base_url: str) -> tuple[str, str, list[str]]:
    """Return ``(title, text, canonical_links)``.

    Malformed HTML is tolerated; the html.parser is forgiving but we
    still wrap ``feed`` in a try/except so a single bad page can't kill
    the worker.
    """
    p = _LinkTextExtractor()
    try:
        p.feed(html)
    except Exception:
        pass

    title = " ".join(" ".join(p.title_parts).split())
    text = " ".join(" ".join(p.text_parts).split())

    out_links: list[str] = []
    seen: set[str] = set()
    for href in p.links:
        try:
            absolute = urljoin(base_url, href)
            absolute, _ = urldefrag(absolute)
            canonical = canonicalize_url(absolute)
            if canonical and canonical not in seen:
                seen.add(canonical)
                out_links.append(canonical)
        except Exception:
            continue
    return title, text, out_links
