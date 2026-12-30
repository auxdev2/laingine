#!/usr/bin/env python3
"""torrent-search: a small search engine for public, legal torrents.

Run it on your own machine and open http://127.0.0.1:8080.

    python3 torrent_search.py                 # serve on 127.0.0.1:8080
    python3 torrent_search.py --port 9000     # another port
    python3 torrent_search.py --check         # query every source once, print a report

Only sources that publish torrents on purpose are queried: the Internet
Archive, Academic Torrents, and the official Debian/Ubuntu/Fedora ISO mirrors.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import sources
from sources import Fetcher, SourceError

APP_NAME = "torrent-search"
APP_VERSION = "1.0.0"
HERE = Path(__file__).resolve().parent
INDEX_HTML = HERE / "index.html"

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
SOURCE_DEADLINE = 25.0


def run_search(query: str, source_ids=None, limit: int = DEFAULT_LIMIT, fetcher=None) -> dict:
    """Query the selected sources in parallel and merge the hits."""
    started = time.monotonic()
    fetcher = fetcher or Fetcher()
    try:
        selected = sources.resolve(source_ids)
    except KeyError as exc:
        raise ValueError(f"unknown source: {exc.args[0]}") from exc

    reports = []
    per_source: dict[str, list[sources.Result]] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, len(selected)))
    futures = {
        pool.submit(source.search, query, limit, fetcher): source for source in selected
    }
    try:
        for future in as_completed(futures, timeout=SOURCE_DEADLINE):
            source = futures[future]
            elapsed = int((time.monotonic() - started) * 1000)
            try:
                hits = future.result()
            except Exception as exc:  # a dead source must not sink the page
                reports.append(
                    {
                        "id": source.id,
                        "name": source.name,
                        "status": "error",
                        "count": 0,
                        "elapsed_ms": elapsed,
                        "error": str(exc) or exc.__class__.__name__,
                    }
                )
                continue
            per_source[source.id] = hits
            reports.append(
                {
                    "id": source.id,
                    "name": source.name,
                    "status": "ok" if hits else "empty",
                    "count": len(hits),
                    "elapsed_ms": elapsed,
                    "error": None,
                }
            )
    except TimeoutError:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    for source in selected:
        if source.id in per_source or any(r["id"] == source.id for r in reports):
            continue
        reports.append(
            {
                "id": source.id,
                "name": source.name,
                "status": "error",
                "count": 0,
                "elapsed_ms": int((time.monotonic() - started) * 1000),
                "error": f"timed out after {SOURCE_DEADLINE:.0f}s",
            }
        )

    order = [source.id for source in selected]
    reports.sort(key=lambda report: order.index(report["id"]))
    return {
        "query": query,
        "results": [hit.as_dict() for hit in interleave(per_source, order, limit)],
        "sources": reports,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }


def interleave(per_source: dict[str, list], order: list[str], limit: int) -> list:
    """Round-robin the per-source rankings so every source shows up early."""
    merged = []
    seen = set()
    depth = max((len(per_source.get(source_id, [])) for source_id in order), default=0)
    for rank in range(depth):
        for source_id in order:
            hits = per_source.get(source_id, [])
            if rank < len(hits):
                hit = hits[rank]
                key = (hit.infohash or hit.details_url or hit.title, hit.source)
                if key in seen:
                    continue
                seen.add(key)
                merged.append(hit)
                if len(merged) >= limit:
                    return merged
    return merged


class Handler(BaseHTTPRequestHandler):
    server_version = f"{APP_NAME}/{APP_VERSION}"
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        parsed = urlsplit(self.path)
        path = parsed.path
        try:
            if path in ("/", "/index.html"):
                self._send_html(INDEX_HTML.read_text(encoding="utf-8"))
            elif path == "/healthz":
                self._send_json({"status": "ok", "version": APP_VERSION})
            elif path == "/api/sources":
                self._send_json(
                    {
                        "sources": sources.source_docs(),
                        "notice": NOTICE,
                    }
                )
            elif path == "/api/search":
                self._handle_search(parse_qs(parsed.query))
            else:
                self._send_json({"error": "not found"}, status=404)
        except BrokenPipeError:
            pass
        except Exception as exc:  # keep the server alive on unexpected errors
            self._send_json({"error": f"{exc.__class__.__name__}: {exc}"}, status=500)

    def _handle_search(self, params: dict) -> None:
        query = (params.get("q") or [""])[0].strip()
        if not query:
            self._send_json({"error": "missing query parameter q"}, status=400)
            return
        if len(query) > 200:
            self._send_json({"error": "query is too long (200 characters max)"}, status=400)
        try:
            limit = int((params.get("limit") or [DEFAULT_LIMIT])[0])
        except ValueError:
            limit = DEFAULT_LIMIT
        limit = max(1, min(MAX_LIMIT, limit))
        source_ids = []
        for value in params.get("source") or []:
            source_ids.extend(part for part in value.split(",") if part.strip())
        try:
            payload = self.server.search_fn(query, source_ids, limit)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return
        except Exception as exc:
            self._send_json({"error": f"search failed: {exc}"}, status=500)
            return
        self._send_json(payload)

    def _send_html(self, body: str) -> None:
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_json(self, payload, status: int = 200) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt: str, *args) -> None:  # quieter access log
        sys.stderr.write(f"{self.address_string()} - {fmt % args}\n")


NOTICE = (
    "Only public sources that publish torrents on purpose are searched: the "
    "Internet Archive, Academic Torrents, and the official Debian, Ubuntu and "
    "Fedora ISO mirrors. No piracy indexers are queried."
)


def make_server(host: str = "127.0.0.1", port: int = 8080, search_fn=None) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.search_fn = search_fn or (lambda q, s, n: run_search(q, s, n))
    return server


def check_sources(fetcher=None) -> int:
    """Query each source once and print a report. Used by --check and the tests."""
    fetcher = fetcher or Fetcher()
    probes = {
        "internet-archive": "ubuntu",
        "academic-torrents": "dataset",
        "linux-iso": "debian",
    }
    failures = 0
    for source in sources.SOURCES:
        query = probes.get(source.id, "linux")
        started = time.monotonic()
        try:
            hits = source.search(query, 5, fetcher)
        except Exception as exc:
            failures += 1
            print(f"[FAIL] {source.name}: {exc}")
            continue
        elapsed = int((time.monotonic() - started) * 1000)
        if not hits:
            failures += 1
            print(f"[EMPTY] {source.name}: no results for {query!r} ({elapsed} ms)")
            continue
        magnets = sum(1 for hit in hits if hit.magnet)
        print(f"[OK] {source.name}: {len(hits)} hits for {query!r}, {magnets} with magnets ({elapsed} ms)")
        for hit in hits[:3]:
            size = hit.size_bytes or 0
            print(
                f"       - {hit.title[:70]} | {sources.human_size(size) or '?':>9} | "
                f"{hit.date or '?':10} | {(hit.infohash or 'no infohash')[:16]}"
            )
    return 1 if failures else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog=APP_NAME,
        description="Search public, legal torrent sources from a small local web UI.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="address to bind (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8080, help="port to listen on (default: 8080)")
    parser.add_argument("--cache-dir", default=None, help="cache directory (default: ~/.cache/torrent-search)")
    parser.add_argument("--open", action="store_true", help="open the page in your browser")
    parser.add_argument("--check", action="store_true", help="query every source once and exit")
    args = parser.parse_args(argv)

    if args.cache_dir:
        sources.DEFAULT_CACHE_DIR = Path(args.cache_dir)
    fetcher = Fetcher()

    if args.check:
        return check_sources(fetcher)

    server = make_server(args.host, args.port, lambda q, s, n: run_search(q, s, n, fetcher))
    url = f"http://{args.host}:{args.port}/"
    print(f"{APP_NAME} {APP_VERSION} listening on {url}")
    print("sources: " + ", ".join(source.name for source in sources.SOURCES))
    print("press Ctrl+C to stop")
    if args.open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
