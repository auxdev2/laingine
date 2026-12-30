"""Search adapters for public, legal BitTorrent sources.

The only sources here are ones that publish torrents on purpose and whose
catalogues are made of content that is free to redistribute:

* Internet Archive  - items that ship an ``_archive.torrent`` file
* Academic Torrents - datasets, papers and courses (public database.xml feed)
* Linux ISO mirrors - Debian, Ubuntu and Fedora release torrents

Every adapter takes a *fetcher* object with a ``get(url, ttl=...)`` method that
returns bytes. The default is :class:`Fetcher` (urllib + on-disk cache); tests
pass a fake so nothing touches the network.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

USER_AGENT = "torrent-search/1.0 (+https://github.com/auxdev2/torrent-search)"
DEFAULT_TIMEOUT = 15.0
DEFAULT_CACHE_DIR = Path(
    os.environ.get("TORRENT_SEARCH_CACHE", Path.home() / ".cache" / "torrent-search")
)

MINUTE = 60
HOUR = 60 * MINUTE
DAY = 24 * HOUR

INFOHASH_RE = re.compile(r"^[0-9a-f]{40}$")


class SourceError(RuntimeError):
    """A remote source could not be reached or returned unusable data."""


class TorrentError(ValueError):
    """A .torrent payload could not be decoded."""


# --------------------------------------------------------------------------
# results
# --------------------------------------------------------------------------


@dataclass
class Result:
    """One search hit, normalised across sources."""

    title: str
    source: str
    source_name: str
    size_bytes: int | None = None
    date: str | None = None
    magnet: str | None = None
    infohash: str | None = None
    details_url: str | None = None
    torrent_url: str | None = None
    category: str | None = None
    score: float = 0.0
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "title": self.title,
            "source": self.source,
            "source_name": self.source_name,
            "size_bytes": self.size_bytes,
            "size": human_size(self.size_bytes),
            "date": self.date,
            "magnet": self.magnet,
            "infohash": self.infohash,
            "details_url": self.details_url,
            "torrent_url": self.torrent_url,
            "category": self.category,
        }


def human_size(size: int | None) -> str:
    if not size or size < 0:
        return ""
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.1f} {unit}" if value < 10 else f"{value:.0f} {unit}"
        value /= 1024
    return f"{size} B"


# --------------------------------------------------------------------------
# bencode / torrent parsing
# --------------------------------------------------------------------------


def _decode(buf: bytes, i: int):
    if i >= len(buf):
        raise TorrentError("unexpected end of torrent data")
    char = buf[i : i + 1]
    if char == b"i":
        end = buf.find(b"e", i)
        if end < 0:
            raise TorrentError("unterminated integer")
        text = buf[i + 1 : end]
        if not re.fullmatch(rb"-?\d+", text):
            raise TorrentError(f"bad integer {text!r}")
        return int(text), end + 1
    if char == b"l":
        i += 1
        items = []
        while True:
            if i >= len(buf):
                raise TorrentError("unterminated list")
            if buf[i : i + 1] == b"e":
                return items, i + 1
            value, i = _decode(buf, i)
            items.append(value)
    if char == b"d":
        i += 1
        out = {}
        while True:
            if i >= len(buf):
                raise TorrentError("unterminated dictionary")
            if buf[i : i + 1] == b"e":
                return out, i + 1
            key, i = _decode(buf, i)
            if not isinstance(key, bytes):
                raise TorrentError("dictionary key is not a byte string")
            value, i = _decode(buf, i)
            out[key] = value
    if char.isdigit():
        colon = buf.find(b":", i)
        if colon < 0:
            raise TorrentError("string length without ':'")
        try:
            length = int(buf[i:colon])
        except ValueError as exc:
            raise TorrentError(f"bad string length {buf[i:colon]!r}") from exc
        start = colon + 1
        end = start + length
        if end > len(buf):
            raise TorrentError("string runs past the end of the torrent")
        return buf[start:end], end
    raise TorrentError(f"unexpected byte {char!r} at offset {i}")


def _decode_top_dict(buf: bytes):
    """Decode the top-level dictionary and record each value's byte span."""
    if not buf.startswith(b"d"):
        raise TorrentError("not a bencoded dictionary")
    i = 1
    values = {}
    spans = {}
    while True:
        if i >= len(buf):
            raise TorrentError("unterminated dictionary")
        if buf[i : i + 1] == b"e":
            return values, spans
        key, i = _decode(buf, i)
        if not isinstance(key, bytes):
            raise TorrentError("dictionary key is not a byte string")
        start = i
        value, i = _decode(buf, i)
        values[key] = value
        spans[key] = (start, i)


def bdecode(data: bytes):
    """Decode a bencoded value."""
    value, index = _decode(data, 0)
    if index != len(data):
        raise TorrentError("trailing data after bencoded value")
    return value


def torrent_info(data: bytes) -> dict:
    """Return infohash, name, size and trackers for a .torrent payload."""
    top, spans = _decode_top_dict(data)
    if b"info" not in spans:
        raise TorrentError("torrent has no info dictionary")
    start, end = spans[b"info"]
    infohash = hashlib.sha1(data[start:end]).hexdigest()
    info = top[b"info"]
    if not isinstance(info, dict):
        raise TorrentError("info is not a dictionary")

    name = info.get(b"name")
    if isinstance(name, bytes):
        name = name.decode("utf-8", "replace")
    else:
        name = infohash

    size = info.get(b"length")
    if not isinstance(size, int):
        files = info.get(b"files") or []
        size = sum(f.get(b"length", 0) for f in files if isinstance(f, dict)) or None

    trackers = []
    announce = top.get(b"announce")
    if isinstance(announce, bytes):
        trackers.append(announce.decode("utf-8", "replace"))
    tiers = top.get(b"announce-list") or []
    for tier in tiers:
        if not isinstance(tier, list):
            continue
        for tracker in tier:
            if isinstance(tracker, bytes):
                trackers.append(tracker.decode("utf-8", "replace"))

    created = top.get(b"creation date")
    created_date = None
    if isinstance(created, int) and created > 0:
        try:
            created_date = datetime.fromtimestamp(created, timezone.utc).date().isoformat()
        except (OverflowError, OSError, ValueError):
            created_date = None

    return {
        "infohash": infohash,
        "name": name,
        "size": size,
        "trackers": dedupe(trackers),
        "created": created_date,
    }


def dedupe(items):
    seen = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def build_magnet(infohash: str, name: str, trackers=()) -> str | None:
    """Build a magnet URI for an infohash."""
    if not infohash or not INFOHASH_RE.match(infohash):
        return None
    parts = [f"xt=urn:btih:{infohash}", f"dn={urllib.parse.quote(name or infohash, safe='')}"]
    for tracker in dedupe(trackers):
        parts.append(f"tr={urllib.parse.quote(tracker, safe=':/')}")
    return "magnet:?" + "&".join(parts)


# --------------------------------------------------------------------------
# query matching
# --------------------------------------------------------------------------


def tokenize(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if t]


def match_score(title: str, query_tokens: list[str], popularity: float = 0.0) -> float:
    """Score a title against query tokens: coverage first, phrase next, popularity last."""
    if not query_tokens:
        return 0.0
    title_tokens = tokenize(title)
    if not title_tokens:
        return 0.0
    present = set(title_tokens)
    hits = sum(1 for token in query_tokens if token in present)
    coverage = hits / len(query_tokens)
    phrase = 1.0 if " ".join(query_tokens) in " ".join(title_tokens) else 0.0
    prefix = sum(
        1 for token in query_tokens if any(word.startswith(token) for word in title_tokens)
    ) / len(query_tokens)
    if coverage == 0 and phrase == 0 and prefix == 0:
        return 0.0
    return coverage * 4.0 + phrase * 2.0 + prefix + math.log1p(max(popularity, 0)) / 10.0


def _iso_date(value) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", text)
    if match:
        return match.group(0)
    return None


# --------------------------------------------------------------------------
# fetching + caching
# --------------------------------------------------------------------------


class Cache:
    """Tiny file cache keyed by URL hash, with per-entry age."""

    def __init__(self, root: Path | str = DEFAULT_CACHE_DIR):
        self.root = Path(root)

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
        return self.root / f"{digest}.bin"

    def get(self, key: str, ttl: int = 0) -> bytes | None:
        path = self._path(key)
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        if ttl and time.time() - stat.st_mtime > ttl:
            return None
        try:
            return path.read_bytes()
        except OSError:
            return None

    def set(self, key: str, data: bytes) -> None:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            path = self._path(key)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)
        except OSError:
            pass


class Fetcher:
    """HTTP GET with a disk cache and a polite user agent."""

    def __init__(self, cache: Cache | None = None, timeout: float = DEFAULT_TIMEOUT):
        self.cache = cache if cache is not None else Cache()
        self.timeout = timeout

    def get(self, url: str, ttl: int = 0, timeout: float | None = None) -> bytes:
        if ttl:
            cached = self.cache.get(url, ttl)
            if cached is not None:
                return cached
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
                "Accept-Encoding": "gzip",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read()
                if response.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise SourceError(f"{url}: {exc}") from exc
        if ttl:
            self.cache.set(url, raw)
        return raw

    def text(self, url: str, ttl: int = 0, timeout: float | None = None) -> str:
        return self.get(url, ttl=ttl, timeout=timeout).decode("utf-8", "replace")

    def json(self, url: str, ttl: int = 0, timeout: float | None = None):
        try:
            return json.loads(self.text(url, ttl=ttl, timeout=timeout))
        except json.JSONDecodeError as exc:
            raise SourceError(f"{url}: response was not JSON") from exc


def _hydrate(items: list, worker, workers: int = 6) -> list:
    """Run ``worker`` over ``items`` concurrently, keeping input order.

    A worker that fails only loses its own value; the rest of the page still
    renders.
    """

    if not items:
        return []

    def safe(item):
        try:
            return worker(item)
        except Exception:  # noqa: BLE001 - one bad item must not sink the source
            return None

    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(safe, items))


# --------------------------------------------------------------------------
# Internet Archive
# --------------------------------------------------------------------------

IA_SEARCH_URL = "https://archive.org/advancedsearch.php"
IA_FILES_URL = "https://archive.org/metadata/{identifier}/files"
IA_TORRENT_URL = "https://archive.org/download/{identifier}/{identifier}_archive.torrent"
IA_DETAILS_URL = "https://archive.org/details/{identifier}"
IA_TRACKERS = ("http://bt1.archive.org:6969/announce", "http://bt2.archive.org:6969/announce")
IA_FIELDS = ("identifier", "title", "item_size", "publicdate", "downloads", "mediatype")


class InternetArchive:
    id = "internet-archive"
    name = "Internet Archive"
    homepage = "https://archive.org/"
    description = (
        "Items hosted by the Internet Archive that publish an _archive.torrent file. "
        "Infohash comes from the item's own metadata; magnets point at archive.org trackers."
    )

    def search(self, query: str, limit: int, fetch) -> list[Result]:
        tokens = tokenize(query)
        if not tokens:
            return []
        rows = max(40, min(100, limit * 4))
        params = [
            ("q", f'({query}) AND format:"Archive BitTorrent"'),
            ("rows", str(rows)),
            ("page", "1"),
            ("output", "json"),
        ] + [("fl[]", field) for field in IA_FIELDS]
        url = IA_SEARCH_URL + "?" + urllib.parse.urlencode(params)
        try:
            payload = fetch.json(url, ttl=10 * MINUTE)
        except SourceError:
            raise
        docs = (payload.get("response") or {}).get("docs") or []
        if not docs:
            return []

        scored = []
        for doc in docs:
            identifier = str(doc.get("identifier") or "").strip()
            if not identifier:
                continue
            title = str(doc.get("title") or identifier)
            score = match_score(title, tokens, float(doc.get("downloads") or 0))
            if score <= 0:
                continue
            scored.append((score, doc, identifier, title))
        scored.sort(key=lambda row: row[0], reverse=True)
        chosen = scored[:limit]
        if not chosen:
            return []

        results = [
            Result(
                title=title,
                source=self.id,
                source_name=self.name,
                size_bytes=int(doc["item_size"]) if str(doc.get("item_size", "")).isdigit() else None,
                date=_iso_date(doc.get("publicdate")),
                details_url=IA_DETAILS_URL.format(identifier=urllib.parse.quote(identifier, safe="")),
                category=str(doc.get("mediatype") or "") or None,
                score=score,
                extra={"identifier": identifier},
            )
            for score, doc, identifier, title in chosen
        ]
        infohashes = _hydrate(
            [row[2] for row in chosen], lambda ident: self._infohash(ident, fetch)
        )
        for result, infohash in zip(results, infohashes):
            if not infohash:
                continue
            result.infohash = infohash
            result.magnet = build_magnet(infohash, result.title, IA_TRACKERS)
            identifier = urllib.parse.quote(result.extra["identifier"], safe="")
            result.torrent_url = IA_TORRENT_URL.format(identifier=identifier)
        return results

    def _infohash(self, identifier: str, fetch) -> str | None:
        quoted = urllib.parse.quote(identifier, safe="")
        try:
            payload = fetch.json(IA_FILES_URL.format(identifier=quoted), ttl=7 * DAY)
            for entry in payload.get("result") or []:
                if str(entry.get("name", "")).endswith("_archive.torrent"):
                    btih = str(entry.get("btih") or "").lower()
                    if INFOHASH_RE.match(btih):
                        return btih
        except (SourceError, AttributeError):
            pass
        try:
            data = fetch.get(IA_TORRENT_URL.format(identifier=quoted), ttl=7 * DAY)
            return torrent_info(data)["infohash"]
        except (SourceError, TorrentError):
            return None


# --------------------------------------------------------------------------
# Academic Torrents
# --------------------------------------------------------------------------

AT_FEED_URL = "https://academictorrents.com/database.xml"
AT_ENTRY_URL = "https://academictorrents.com/apiv2/entry/{infohash}"
AT_DETAILS_URL = "https://academictorrents.com/details/{infohash}"
AT_TRACKERS = (
    "https://academictorrents.com/announce.php",
    "udp://tracker.opentrackr.org:1337/announce",
)


class AcademicTorrents:
    id = "academic-torrents"
    name = "Academic Torrents"
    homepage = "https://academictorrents.com/"
    description = (
        "Datasets, papers and course material mirrored by Academic Torrents. "
        "Searched through the public database.xml feed they publish for exactly this."
    )

    def search(self, query: str, limit: int, fetch) -> list[Result]:
        tokens = tokenize(query)
        if not tokens:
            return []
        entries = self.entries(fetch)
        scored = []
        for entry in entries:
            title_score = match_score(entry["title"], tokens)
            if title_score <= 0:
                continue
            description_score = match_score(entry.get("description", ""), tokens) / 4.0
            scored.append((title_score + description_score, entry))
        scored.sort(key=lambda row: row[0], reverse=True)
        chosen = scored[:limit]

        results = []
        for score, entry in chosen:
            results.append(
                Result(
                    title=entry["title"],
                    source=self.id,
                    source_name=self.name,
                    size_bytes=entry.get("size"),
                    magnet=build_magnet(entry["infohash"], entry["title"], AT_TRACKERS),
                    infohash=entry["infohash"],
                    details_url=AT_DETAILS_URL.format(infohash=entry["infohash"]),
                    category=entry.get("category") or None,
                    score=score,
                )
            )
        dates = _hydrate(
            [entry["infohash"] for _, entry in chosen],
            lambda infohash: self._date(infohash, fetch),
        )
        for result, date in zip(results, dates):
            result.date = date
        return results

    def entries(self, fetch) -> list[dict]:
        try:
            raw = fetch.get(AT_FEED_URL, ttl=DAY)
        except SourceError:
            raise
        return parse_academic_feed(raw)

    def _date(self, infohash: str, fetch) -> str | None:
        try:
            payload = fetch.json(AT_ENTRY_URL.format(infohash=infohash), ttl=90 * DAY)
        except SourceError:
            return None
        created = (payload.get("torrent") or {}).get("creation_date")
        if not created:
            return None
        try:
            return datetime.fromtimestamp(int(created), timezone.utc).date().isoformat()
        except (TypeError, ValueError, OverflowError, OSError):
            return None


def parse_academic_feed(raw: bytes) -> list[dict]:
    """Parse the Academic Torrents RSS database into plain entries."""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise SourceError("Academic Torrents feed is not valid XML") from exc
    entries = []
    for item in root.iter("item"):
        infohash = (item.findtext("infohash") or "").strip().lower()
        title = (item.findtext("title") or "").strip()
        if not INFOHASH_RE.match(infohash) or not title:
            continue
        size_text = (item.findtext("size") or "").strip()
        entries.append(
            {
                "title": title,
                "infohash": infohash,
                "size": int(size_text) if size_text.isdigit() else None,
                "category": (item.findtext("category") or "").strip(),
                "description": (item.findtext("description") or "").strip(),
                "details_url": AT_DETAILS_URL.format(infohash=infohash),
            }
        )
    return entries


# --------------------------------------------------------------------------
# Linux ISO mirrors
# --------------------------------------------------------------------------

DEBIAN_BASE = "https://cdimage.debian.org/debian-cd/current/"
UBUNTU_BASE = "https://releases.ubuntu.com/"
FEDORA_TORRENTS = "https://torrent.fedoraproject.org/torrents/"
UBUNTU_RELEASES = 4

ISO_INDEXES = (
    ("Debian", DEBIAN_BASE + "amd64/bt-cd/"),
    ("Debian", DEBIAN_BASE + "amd64/bt-dvd/"),
    ("Debian", DEBIAN_BASE + "arm64/bt-cd/"),
    ("Fedora", FEDORA_TORRENTS),
)

TORRENT_HREF_RE = re.compile(r'href="([^"<>]+\.torrent)"', re.IGNORECASE)
DATE_RE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[ T]\d{2}:\d{2})?")
UBUNTU_VERSION_RE = re.compile(r'href="(\d{2}\.\d{2}(?:\.\d+)?)/"')


class LinuxISOs:
    id = "linux-iso"
    name = "Linux ISO mirrors"
    homepage = "https://www.debian.org/CD/torrent-cd/"
    description = (
        "Release torrents from the official Debian, Ubuntu and Fedora mirrors. "
        "Sizes and infohashes are read from each distro's own .torrent file."
    )

    def search(self, query: str, limit: int, fetch) -> list[Result]:
        tokens = tokenize(query)
        if not tokens:
            return []
        candidates = []
        seen_names = set()
        for distro, entries in self._indexes(fetch):
            for entry in entries:
                if entry["name"] in seen_names:
                    continue
                label = entry["name"][: -len(".torrent")]
                score = match_score(label.replace("-", " ").replace("_", " "), tokens)
                if score <= 0:
                    continue
                seen_names.add(entry["name"])
                candidates.append((score, distro, entry))
        if not candidates:
            return []
        candidates.sort(key=lambda row: row[0], reverse=True)
        chosen = candidates[:limit]

        results = [
            Result(
                title=entry["name"][: -len(".torrent")],
                source=self.id,
                source_name=self.name,
                date=entry.get("date"),
                torrent_url=entry["url"],
                category=distro,
                score=score,
            )
            for score, distro, entry in chosen
        ]
        infos = _hydrate(
            [entry["url"] for _, _, entry in chosen], lambda url: self._torrent(url, fetch)
        )
        for result, info in zip(results, infos):
            if not info:
                continue
            result.infohash = info["infohash"]
            result.magnet = build_magnet(info["infohash"], info["name"], info["trackers"])
            result.title = info["name"] or result.title
            if info.get("size"):
                result.size_bytes = info["size"]
            result.date = result.date or info.get("created")
            result.details_url = result.torrent_url
        return results

    def _torrent(self, url: str, fetch) -> dict | None:
        try:
            return torrent_info(fetch.get(url, ttl=7 * DAY))
        except (SourceError, TorrentError):
            return None

    def _indexes(self, fetch) -> list[tuple[str, list[dict]]]:
        indexes = []
        for distro, url in ISO_INDEXES:
            indexes.append((distro, parse_listing(fetch.text(url, ttl=3 * HOUR), url)))
        indexes.append(("Ubuntu", self._ubuntu_entries(fetch)))
        return indexes

    def _ubuntu_entries(self, fetch) -> list[dict]:
        try:
            root = fetch.text(UBUNTU_BASE, ttl=3 * HOUR)
        except SourceError:
            return []
        versions = sorted(
            {match for match in UBUNTU_VERSION_RE.findall(root)},
            key=lambda v: tuple(int(part) for part in v.split(".")),
            reverse=True,
        )[:UBUNTU_RELEASES]
        entries = []
        for version in versions:
            url = f"{UBUNTU_BASE}{version}/"
            try:
                entries.extend(parse_listing(fetch.text(url, ttl=3 * HOUR), url))
            except SourceError:
                continue
        return entries


def parse_listing(html: str, base_url: str) -> list[dict]:
    """Pull .torrent links (with dates when the listing has them) out of a directory index."""
    entries = []
    seen = set()
    for match in TORRENT_HREF_RE.finditer(html):
        href = match.group(1)
        if href.startswith("http"):
            url = href
        else:
            url = urllib.parse.urljoin(base_url, href)
        name = urllib.parse.unquote(url.rsplit("/", 1)[-1])
        if not name.endswith(".torrent") or url in seen:
            continue
        seen.add(url)
        tail = html[match.end() : match.end() + 400]
        tail = tail.split("</tr>")[0]
        date_match = DATE_RE.search(tail)
        entries.append(
            {
                "name": name,
                "url": url,
                "date": date_match.group(1) if date_match else None,
            }
        )
    return entries


# --------------------------------------------------------------------------
# registry
# --------------------------------------------------------------------------

SOURCES = (InternetArchive(), AcademicTorrents(), LinuxISOs())
SOURCE_BY_ID = {source.id: source for source in SOURCES}


def resolve(source_ids=None):
    """Turn a list of source ids (or None / ['all']) into source objects."""
    if not source_ids:
        return list(SOURCES)
    wanted = []
    for raw in source_ids:
        for part in str(raw).split(","):
            part = part.strip()
            if not part or part == "all":
                continue
            if part not in SOURCE_BY_ID:
                raise KeyError(part)
            if SOURCE_BY_ID[part] not in wanted:
                wanted.append(SOURCE_BY_ID[part])
    return wanted or list(SOURCES)


def source_docs() -> list[dict]:
    return [
        {
            "id": source.id,
            "name": source.name,
            "homepage": source.homepage,
            "description": source.description,
        }
        for source in SOURCES
    ]
