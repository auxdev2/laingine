"""HTTP-level tests: the real server, real routing, faked upstream sources."""

from __future__ import annotations

import http.client
import json
import threading
import unittest

import torrent_search
from test_sources import FakeFetcher, ia_routes, iso_routes, AT_FEED, AT_ENTRY


def build_fetcher():
    routes = ia_routes() + iso_routes() + [
        (lambda url: url.endswith("database.xml"), AT_FEED),
        (lambda url: "/apiv2/entry/" in url, AT_ENTRY),
    ]
    return FakeFetcher(routes)


class ServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fetcher = build_fetcher()
        search = lambda query, sources, limit: torrent_search.run_search(query, sources, limit, fetcher)
        cls.server = torrent_search.make_server("127.0.0.1", 0, search_fn=search)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def request(self, path):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            body = response.read()
            return response.status, response.getheader("Content-Type", ""), body
        finally:
            connection.close()

    def test_index_page(self):
        status, content_type, body = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        html = body.decode()
        self.assertIn("torrent-search", html)
        self.assertIn("Copy magnet", html)

    def test_health(self):
        status, _, body = self.request("/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

    def test_sources_endpoint(self):
        status, _, body = self.request("/api/sources")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        ids = [source["id"] for source in payload["sources"]]
        self.assertEqual(ids, ["internet-archive", "academic-torrents", "linux-iso"])
        self.assertIn("piracy", payload["notice"].lower())

    def test_search_returns_magnets(self):
        status, content_type, body = self.request("/api/search?q=ubuntu%2024.04&limit=5")
        self.assertEqual(status, 200)
        self.assertIn("application/json", content_type)
        payload = json.loads(body)
        self.assertEqual(payload["query"], "ubuntu 24.04")
        self.assertTrue(payload["results"])
        for hit in payload["results"]:
            self.assertIn("magnet", hit)
            self.assertTrue(hit["magnet"].startswith("magnet:?xt=urn:btih:"))
            self.assertIn("source_name", hit)
        statuses = {report["id"]: report["status"] for report in payload["sources"]}
        self.assertEqual(statuses["internet-archive"], "ok")

    def test_source_filter(self):
        status, _, body = self.request("/api/search?q=debian%20netinst&source=linux-iso")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["results"])
        self.assertEqual({hit["source"] for hit in payload["results"]}, {"linux-iso"})
        self.assertEqual(len(payload["sources"]), 1)

    def test_missing_query(self):
        status, _, body = self.request("/api/search")
        self.assertEqual(status, 400)
        self.assertIn("q", json.loads(body)["error"])

    def test_unknown_source(self):
        status, _, body = self.request("/api/search?q=x&source=the-pirate-bay")
        self.assertEqual(status, 400)
        self.assertIn("unknown source", json.loads(body)["error"])

    def test_unknown_path(self):
        status, _, body = self.request("/nope")
        self.assertEqual(status, 404)

    def test_dead_source_does_not_break_the_page(self):
        dead = FakeFetcher([])  # every upstream call raises SourceError

        def search(query, sources_, limit):
            return torrent_search.run_search(query, sources_, limit, dead)

        server = torrent_search.make_server("127.0.0.1", 0, search_fn=search)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            connection.request("GET", "/api/search?q=debian")
            response = connection.getresponse()
            payload = json.loads(response.read())
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        self.assertEqual(response.status, 200)
        self.assertEqual(payload["results"], [])
        self.assertTrue(all(report["status"] == "error" for report in payload["sources"]))
        self.assertTrue(all(report["error"] for report in payload["sources"]))


if __name__ == "__main__":
    unittest.main()
