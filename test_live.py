"""Live smoke tests: these hit the real sources, so they are opt-in.

    RUN_LIVE_TESTS=1 python3 -m unittest test_live -v
"""

from __future__ import annotations

import os
import unittest

import sources

PROBES = {
    "internet-archive": "ubuntu",
    "academic-torrents": "dataset",
    "linux-iso": "debian",
}


@unittest.skipUnless(
    os.environ.get("RUN_LIVE_TESTS") == "1",
    "set RUN_LIVE_TESTS=1 to query the live sources",
)
class LiveSourceTests(unittest.TestCase):
    def setUp(self):
        self.fetcher = sources.Fetcher()

    def test_every_source_returns_magnets(self):
        for source in sources.SOURCES:
            with self.subTest(source=source.id):
                hits = source.search(PROBES[source.id], 5, self.fetcher)
                self.assertTrue(hits, f"{source.name} returned nothing")
                with_magnet = [hit for hit in hits if hit.magnet]
                self.assertTrue(with_magnet, f"{source.name} returned no magnets")
                for hit in with_magnet:
                    self.assertRegex(hit.magnet, r"^magnet:\?xt=urn:btih:[0-9a-f]{40}")
                    self.assertTrue(hit.title)
                    self.assertTrue(hit.details_url or hit.torrent_url)


if __name__ == "__main__":
    unittest.main()
