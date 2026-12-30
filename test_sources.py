"""Tests for the source adapters. No network access: every HTTP call is faked."""

from __future__ import annotations

import hashlib
import unittest

import sources
from sources import (
    AcademicTorrents,
    InternetArchive,
    LinuxISOs,
    Result,
    SourceError,
    TorrentError,
    bdecode,
    build_magnet,
    human_size,
    match_score,
    parse_academic_feed,
    parse_listing,
    tokenize,
    torrent_info,
)


def bencode(value) -> bytes:
    """Minimal encoder, used only to build fixtures."""
    if isinstance(value, bool):
        raise TypeError("bencode has no booleans")
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode("utf-8")
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, (list, tuple)):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        items = sorted(
            ((key.encode("utf-8") if isinstance(key, str) else key), val)
            for key, val in value.items()
        )
        return b"d" + b"".join(bencode(key) + bencode(val) for key, val in items) + b"e"
    raise TypeError(f"cannot bencode {type(value)!r}")


def make_torrent(name="debian-test.iso", length=1024, announce="http://tracker.example/announce",
                 announce_list=None, created=1700000000):
    info = {
        b"name": name.encode(),
        b"length": length,
        b"piece length": 16384,
        b"pieces": b"x" * 20,
    }
    payload = {b"info": info, b"announce": announce.encode()}
    if announce_list is not None:
        payload[b"announce-list"] = announce_list
    if created is not None:
        payload[b"creation date"] = created
    return bencode(payload), info


class FakeFetcher:
    """Routes URLs to canned responses; records what was asked for."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def get(self, url, ttl=0, timeout=None):
        self.requests.append(url)
        for matcher, value in self.routes:
            if matcher(url):
                if isinstance(value, Exception):
                    raise value
                if callable(value):
                    return value(url)
                if isinstance(value, bytes):
                    return value
                if isinstance(value, (dict, list)):
                    import json

                    return json.dumps(value).encode()
                return str(value).encode()
        raise SourceError(f"no fake response for {url}")

    def text(self, url, ttl=0, timeout=None):
        return self.get(url, ttl=ttl, timeout=timeout).decode("utf-8", "replace")

    def json(self, url, ttl=0, timeout=None):
        import json

        return json.loads(self.text(url, ttl=ttl, timeout=timeout))


# --------------------------------------------------------------------------
# bencode + torrent parsing
# --------------------------------------------------------------------------


class BencodeTests(unittest.TestCase):
    def test_scalars(self):
        self.assertEqual(bdecode(b"i42e"), 42)
        self.assertEqual(bdecode(b"i-7e"), -7)
        self.assertEqual(bdecode(b"4:spam"), b"spam")
        self.assertEqual(bdecode(b"0:"), b"")

    def test_containers(self):
        self.assertEqual(bdecode(b"l4:spami3ee"), [b"spam", 3])
        self.assertEqual(bdecode(b"d3:bar4:spam3:fooi42ee"), {b"bar": b"spam", b"foo": 42})

    def test_rejects_garbage(self):
        for payload in (b"i42", b"d3:foo", b"x", b"i4x2e", b"2:abx", b"4:spamx"):
            with self.assertRaises(TorrentError):
                bdecode(payload)

    def test_infohash_is_sha1_of_info_dict(self):
        raw, info = make_torrent()
        parsed = torrent_info(raw)
        self.assertEqual(parsed["infohash"], hashlib.sha1(bencode(info)).hexdigest())
        self.assertEqual(parsed["name"], "debian-test.iso")
        self.assertEqual(parsed["size"], 1024)
        self.assertEqual(parsed["created"], "2023-11-14")

    def test_multifile_total_size_and_trackers(self):
        info = {
            b"name": b"dataset",
            b"files": [{b"length": 100, b"path": [b"a"]}, {b"length": 250, b"path": [b"b"]}],
            b"piece length": 16384,
            b"pieces": b"y" * 20,
        }
        raw = bencode(
            {
                b"info": info,
                b"announce": b"http://one.example/announce",
                b"announce-list": [
                    [b"http://one.example/announce"],
                    [b"udp://two.example:1337/announce", b"http://two.example/announce"],
                ],
            }
        )
        parsed = torrent_info(raw)
        self.assertEqual(parsed["size"], 350)
        self.assertEqual(
            parsed["trackers"],
            [
                "http://one.example/announce",
                "udp://two.example:1337/announce",
                "http://two.example/announce",
            ],
        )

    def test_missing_info_dict(self):
        with self.assertRaises(TorrentError):
            torrent_info(bencode({b"announce": b"http://x/announce"}))


class MagnetTests(unittest.TestCase):
    def test_shape(self):
        infohash = "e75a1a6b922815d64cfa9b8904208d3a85143495"
        magnet = build_magnet(infohash, "debian 13 & iso", ["http://t.example/announce"])
        self.assertTrue(magnet.startswith(f"magnet:?xt=urn:btih:{infohash}&dn=debian%2013%20%26%20iso"))
        self.assertIn("&tr=http://t.example/announce", magnet)

    def test_dedupes_trackers(self):
        magnet = build_magnet("a" * 40, "x", ["http://t/announce", "http://t/announce"])
        self.assertEqual(magnet.count("&tr="), 1)

    def test_rejects_bad_infohash(self):
        self.assertIsNone(build_magnet("not-a-hash", "x"))
        self.assertIsNone(build_magnet("", "x"))


class FormatTests(unittest.TestCase):
    def test_human_size(self):
        self.assertEqual(human_size(0), "")
        self.assertEqual(human_size(900), "900 B")
        self.assertEqual(human_size(794820608), "758 MB")
        self.assertEqual(human_size(6343778615), "5.9 GB")

    def test_match_score_ranks_full_coverage_first(self):
        tokens = tokenize("ubuntu 24.04")
        self.assertEqual(tokens, ["ubuntu", "24", "04"])
        full = match_score("ubuntu-24.04.2-desktop-amd64.iso", tokens)
        partial = match_score("a talk about ubuntu", tokens)
        none = match_score("debian 12 dvd", tokens)
        self.assertGreater(full, partial)
        self.assertGreater(partial, none)
        self.assertEqual(none, 0)


# --------------------------------------------------------------------------
# Internet Archive
# --------------------------------------------------------------------------

IA_SEARCH = {
    "response": {
        "numFound": 3,
        "docs": [
            {
                "identifier": "ubuntu-talk",
                "title": "A talk about Ubuntu",
                "item_size": 12000,
                "publicdate": "2024-01-02T00:00:00Z",
                "downloads": 5,
                "mediatype": "audio",
            },
            {
                "identifier": "ubuntu-24.04.2-desktop-amd64.iso",
                "title": "ubuntu-24.04.2-desktop-amd64.iso",
                "item_size": 6343778615,
                "publicdate": "2025-05-11T00:00:00Z",
                "downloads": 4298,
                "mediatype": "software",
            },
            {
                "identifier": "debian-12",
                "title": "Debian 12 DVD",
                "item_size": 4000000000,
                "publicdate": "2023-06-10T00:00:00Z",
                "downloads": 100,
                "mediatype": "software",
            },
        ],
    }
}

IA_BTIH = "b6a1f7d2c3e4f5061728394a5b6c7d8e9f001122"


def ia_routes(files_error=False):
    files = {"result": [
        {"name": "ubuntu-24.04.2-desktop-amd64.iso"},
        {"name": "ubuntu-24.04.2-desktop-amd64.iso_archive.torrent", "btih": IA_BTIH},
    ]}
    torrent, _ = make_torrent(name="fallback-item")
    routes = [
        (lambda url: "advancedsearch.php" in url, IA_SEARCH),
        (lambda url: "/metadata/" in url and url.endswith("/files"),
         SourceError("metadata unavailable") if files_error else files),
        (lambda url: "/download/" in url, torrent),
    ]
    return routes


class InternetArchiveTests(unittest.TestCase):
    def test_search_returns_ranked_hits_with_magnets(self):
        fetch = FakeFetcher(ia_routes())
        hits = InternetArchive().search("ubuntu 24.04", 5, fetch)
        self.assertEqual(len(hits), 2)
        self.assertEqual(hits[0].title, "ubuntu-24.04.2-desktop-amd64.iso")
        self.assertEqual(hits[0].source, "internet-archive")
        self.assertEqual(hits[0].size_bytes, 6343778615)
        self.assertEqual(hits[0].date, "2025-05-11")
        self.assertEqual(hits[0].infohash, IA_BTIH)
        self.assertIn(f"urn:btih:{IA_BTIH}", hits[0].magnet)
        self.assertIn("bt1.archive.org", hits[0].magnet)
        self.assertEqual(
            hits[0].details_url, "https://archive.org/details/ubuntu-24.04.2-desktop-amd64.iso"
        )
        self.assertTrue(hits[0].torrent_url.endswith("_archive.torrent"))
        self.assertEqual(hits[1].title, "A talk about Ubuntu")

    def test_query_asks_for_torrent_items_only(self):
        fetch = FakeFetcher(ia_routes())
        InternetArchive().search("ubuntu", 5, fetch)
        search_url = next(url for url in fetch.requests if "advancedsearch.php" in url)
        self.assertIn("Archive+BitTorrent", search_url)

    def test_falls_back_to_hashing_the_torrent(self):
        fetch = FakeFetcher(ia_routes(files_error=True))
        hits = InternetArchive().search("ubuntu 24.04", 2, fetch)
        self.assertTrue(hits)
        expected = torrent_info(make_torrent(name="fallback-item")[0])["infohash"]
        self.assertEqual(hits[0].infohash, expected)
        self.assertIn(expected, hits[0].magnet)

    def test_empty_result_set(self):
        fetch = FakeFetcher([(lambda url: True, {"response": {"docs": []}})])
        self.assertEqual(InternetArchive().search("nothing", 5, fetch), [])


# --------------------------------------------------------------------------
# Academic Torrents
# --------------------------------------------------------------------------

AT_FEED = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Academic Torrents</title>
<item>
  <title>Protein Structure Dataset 2026</title>
  <category>Dataset</category>
  <infohash>7a9f1ed33081c421d2afd490c4ca4dbebe817ac1</infohash>
  <link>https://academictorrents.com/details/7a9f1ed33081c421d2afd490c4ca4dbebe817ac1</link>
  <description>Open dataset of protein structures for machine learning.</description>
  <size>2993135</size>
</item>
<item>
  <title>Introduction to Probability - Textbook</title>
  <category>Course</category>
  <infohash>23466f8136d6303fba26c9268e7a4c9b2665925f</infohash>
  <link>https://academictorrents.com/details/23466f8136d6303fba26c9268e7a4c9b2665925f</link>
  <description>A classic probability textbook.</description>
  <size>1048576</size>
</item>
<item>
  <title>Broken entry</title>
  <infohash>not-a-hash</infohash>
  <size>1</size>
</item>
</channel></rss>
"""

AT_ENTRY = {"bibtex": "@article{,}", "torrent": {"creation_date": 1712000000, "size": 2993135}}


class AcademicTorrentsTests(unittest.TestCase):
    def routes(self, entry=AT_ENTRY):
        return [
            (lambda url: url.endswith("database.xml"), AT_FEED),
            (lambda url: "/apiv2/entry/" in url, entry),
        ]

    def test_feed_parsing_skips_broken_items(self):
        entries = parse_academic_feed(AT_FEED)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["infohash"], "7a9f1ed33081c421d2afd490c4ca4dbebe817ac1")
        self.assertEqual(entries[0]["size"], 2993135)

    def test_search_builds_magnets_and_dates(self):
        hits = AcademicTorrents().search("protein dataset", 5, FakeFetcher(self.routes()))
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit.title, "Protein Structure Dataset 2026")
        self.assertEqual(hit.size_bytes, 2993135)
        self.assertEqual(hit.date, "2024-04-01")
        self.assertEqual(hit.category, "Dataset")
        self.assertIn("urn:btih:7a9f1ed33081c421d2afd490c4ca4dbebe817ac1", hit.magnet)
        self.assertIn("academictorrents.com/announce.php", hit.magnet)

    def test_missing_entry_metadata_leaves_date_empty(self):
        hits = AcademicTorrents().search(
            "protein dataset", 5, FakeFetcher(self.routes(entry=SourceError("nope")))
        )
        self.assertEqual(len(hits), 1)
        self.assertIsNone(hits[0].date)

    def test_dead_feed_raises_source_error(self):
        with self.assertRaises(SourceError):
            AcademicTorrents().search(
                "protein", 5, FakeFetcher([(lambda url: True, SourceError("offline"))])
            )


# --------------------------------------------------------------------------
# Linux ISO mirrors
# --------------------------------------------------------------------------

DEBIAN_HTML = """<html><body><table>
<tr class="odd"><td class="indexcolicon"><a href="SHA256SUMS"><img alt="[SUM]"></a></td>
<td class="indexcolname"><a href="SHA256SUMS">SHA256SUMS</a></td>
<td class="indexcollastmod">2026-11-21 19:11</td><td class="indexcolsize">1.0K</td></tr>
<tr class="even"><td class="indexcolicon"><a href="debian-13.8.0-amd64-netinst.iso.torrent"><img alt="[P2P]"></a></td>
<td class="indexcolname"><a href="debian-13.8.0-amd64-netinst.iso.torrent">debian-13.8.0-amd64-netinst.iso.torrent</a></td>
<td class="indexcollastmod">2026-11-21 12:45</td><td class="indexcolsize">60K</td></tr>
<tr class="odd"><td class="indexcolicon"><a href="debian-13.8.0-amd64-DVD-1.iso.torrent"><img alt="[P2P]"></a></td>
<td class="indexcolname"><a href="debian-13.8.0-amd64-DVD-1.iso.torrent">debian-13.8.0-amd64-DVD-1.iso.torrent</a></td>
<td class="indexcollastmod">2026-11-21 12:45</td><td class="indexcolsize">61K</td></tr>
</table></body></html>"""

FEDORA_HTML = """<html><body><pre>
<img src="/icons/unknown.gif"> <a href="Fedora-Workstation-Live-x86_64-45.torrent">Fedora-Workstation-Live-x86_64-45.torrent</a>      2026-11-10 17:31  451K
<img src="/icons/unknown.gif"> <a href="/">Parent Directory</a>  -
</pre></body></html>"""

UBUNTU_ROOT = """<html><body>
<a href="22.04/">22.04/</a> <a href="24.04/">24.04/</a> <a href="25.10/">25.10/</a>
<a href="14.04.6/">14.04.6/</a>
</body></html>"""

UBUNTU_VERSION = """<html><body><table>
<tr><td><a href="ubuntu-24.04.5-live-server-amd64.iso.torrent">ubuntu-24.04.5-live-server-amd64.iso.torrent</a></td>
<td class="indexcollastmod">2026-11-20 10:00</td><td class="indexcolsize">246K</td></tr>
</table></body></html>"""

DEBIAN_TORRENT, DEBIAN_INFO = make_torrent(
    name="debian-13.8.0-amd64-netinst.iso", length=794820608,
    announce="http://bttracker.debian.org:6969/announce",
)
DVD_TORRENT, _ = make_torrent(name="debian-13.8.0-amd64-DVD-1.iso", length=4000000000)
UBUNTU_TORRENT, _ = make_torrent(name="ubuntu-24.04.5-live-server-amd64.iso", length=2500000000,
                                 announce="http://torrent.ubuntu.com:6969/announce")


def iso_routes():
    def torrent_bytes(url):
        if "netinst" in url:
            return DEBIAN_TORRENT
        if "DVD-1" in url:
            return DVD_TORRENT
        if "live-server" in url:
            return UBUNTU_TORRENT
        raise SourceError("unknown torrent")

    return [
        (lambda url: url.startswith("https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/")
         and url.endswith(".torrent"), torrent_bytes),
        (lambda url: url.startswith("https://cdimage.debian.org/debian-cd/") and url.endswith("/"), DEBIAN_HTML),
        (lambda url: url.startswith("https://torrent.fedoraproject.org/torrents/") and url.endswith(".torrent"),
         SourceError("not needed")),
        (lambda url: url.startswith("https://torrent.fedoraproject.org/torrents/"), FEDORA_HTML),
        (lambda url: url == "https://releases.ubuntu.com/", UBUNTU_ROOT),
        (lambda url: url.startswith("https://releases.ubuntu.com/") and url.endswith(".torrent"),
         lambda url: UBUNTU_TORRENT),
        (lambda url: url.startswith("https://releases.ubuntu.com/") and url.endswith("/"), UBUNTU_VERSION),
    ]


class ListingParseTests(unittest.TestCase):
    def test_debian_style_rows(self):
        entries = parse_listing(DEBIAN_HTML, "https://cdimage.debian.org/debian-cd/current/amd64/bt-cd/")
        names = [entry["name"] for entry in entries]
        self.assertEqual(
            names,
            ["debian-13.8.0-amd64-netinst.iso.torrent", "debian-13.8.0-amd64-DVD-1.iso.torrent"],
        )
        self.assertEqual(entries[0]["date"], "2026-11-21")
        self.assertTrue(entries[0]["url"].startswith("https://cdimage.debian.org/"))

    def test_fedora_style_pre_listing(self):
        entries = parse_listing(FEDORA_HTML, "https://torrent.fedoraproject.org/torrents/")
        self.assertEqual([entry["name"] for entry in entries], ["Fedora-Workstation-Live-x86_64-45.torrent"])
        self.assertEqual(entries[0]["date"], "2026-11-10")


class LinuxISOTests(unittest.TestCase):
    def test_search_uses_torrent_metadata(self):
        hits = LinuxISOs().search("debian netinst", 5, FakeFetcher(iso_routes()))
        self.assertTrue(hits)
        self.assertEqual(len({hit.title for hit in hits}), len(hits))  # no duplicates
        self.assertEqual({hit.category for hit in hits}, {"Debian"})
        hit = hits[0]
        self.assertEqual(hit.title, "debian-13.8.0-amd64-netinst.iso")
        self.assertEqual(hit.size_bytes, 794820608)
        self.assertEqual(hit.date, "2026-11-21")
        self.assertEqual(hit.category, "Debian")
        self.assertEqual(hit.infohash, hashlib.sha1(bencode(DEBIAN_INFO)).hexdigest())
        self.assertIn("bttracker.debian.org", hit.magnet)
        self.assertTrue(hit.torrent_url.endswith(".torrent"))

    def test_ubuntu_results_come_from_release_listings(self):
        hits = LinuxISOs().search("ubuntu server", 5, FakeFetcher(iso_routes()))
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0].category, "Ubuntu")
        self.assertEqual(hits[0].title, "ubuntu-24.04.5-live-server-amd64.iso")
        self.assertIn("torrent.ubuntu.com", hits[0].magnet)

    def test_no_match(self):
        self.assertEqual(LinuxISOs().search("windows", 5, FakeFetcher(iso_routes())), [])


class MergeTests(unittest.TestCase):
    def test_interleave_keeps_every_source_visible(self):
        import torrent_search

        a = [Result(title="a1", source="a", source_name="A"), Result(title="a2", source="a", source_name="A")]
        b = [Result(title="b1", source="b", source_name="B")]
        merged = torrent_search.interleave({"a": a, "b": b}, ["a", "b"], 10)
        self.assertEqual([hit.title for hit in merged], ["a1", "b1", "a2"])

    def test_unknown_source_is_rejected(self):
        import torrent_search

        with self.assertRaises(ValueError):
            torrent_search.run_search("x", ["nope"], 5, FakeFetcher([]))


if __name__ == "__main__":
    unittest.main()
