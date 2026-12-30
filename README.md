# torrent-search

A small search engine whose only job is to search torrents. It queries public
sources that publish torrents on purpose, builds a real magnet link for every
hit, and runs as a single Python file plus a static page on your own machine.

![search results](docs/screenshot.png)

**Legal sources only.** The engine is limited to the Internet Archive, Academic
Torrents, and the official Debian, Ubuntu and Fedora ISO mirrors. It does not
query piracy indexers, does not scrape them, and has no way to add one without
writing a new adapter.

| Source | What it gives | How the infohash is found |
| --- | --- | --- |
| **Internet Archive** | Any item that ships an `_archive.torrent` file: public-domain films, audio, books, software and Linux images | The item's own metadata (`/metadata/<id>/files` exposes `btih`); falls back to hashing the downloaded `.torrent` |
| **Academic Torrents** | Datasets, papers and course material (≈3,700 entries) | The public `database.xml` feed lists each infohash |
| **Linux ISO mirrors** | Debian, Ubuntu and Fedora release torrents | The distro's own `.torrent` file is fetched and its info dictionary hashed |

Each result shows the title, size, date, source, and a magnet link with a copy
button. A source filter narrows the search to one of the three.

## Requirements

- Python 3.10 or newer, standard library only. No pip packages, no venv needed.
- Any Linux, macOS or Windows machine. Instructions below are for Arch.

## Install and run on Arch

```bash
# python is already on Arch; install it only if you removed it
sudo pacman -S --needed python

git clone https://github.com/auxdev2/torrent-search.git
cd torrent-search

# start the server (127.0.0.1:8080 by default)
python3 torrent_search.py --open
```

Open <http://127.0.0.1:8080>. `--open` launches your browser for you.

Useful flags:

```bash
python3 torrent_search.py --port 9000          # different port
python3 torrent_search.py --host 0.0.0.0       # reachable from other devices on your LAN
python3 torrent_search.py --cache-dir /tmp/ts  # keep the HTTP cache elsewhere
python3 torrent_search.py --check              # query every source once and print a report
```

### Run it as a user service (optional)

`~/.config/systemd/user/torrent-search.service`:

```ini
[Unit]
Description=torrent-search
After=network-online.target

[Service]
WorkingDirectory=%h/torrent-search
ExecStart=/usr/bin/python3 %h/torrent-search/torrent_search.py --port 8080
Restart=on-failure

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now torrent-search
```

## How it works

```
index.html            the page: search box, source filter, result cards
torrent_search.py     CLI, HTTP server, parallel fan-out, result merging
sources.py            the three adapters, bencode/infohash code, cache, ranking
test_sources.py       adapter tests (offline, fake HTTP)
test_server.py        HTTP tests against the real server
test_live.py          opt-in smoke test against the live sources
```

A search runs the selected adapters in parallel with a 25 second deadline. Each
adapter ranks its own hits, then the server interleaves the per-source rankings
so every source shows up early in the list instead of one source filling the
page. A source that is slow or broken reports its own error; the other results
still render.

**Magnets are real.** Nothing is guessed: the infohash comes from the source
itself (Internet Archive metadata, the Academic Torrents feed, or the distro's
`.torrent` file), and the magnet is built from that hash, the title and the
source's trackers. When an infohash cannot be read, the result says so and
links to the source page instead of inventing a link.

**Caching and politeness.** Responses are cached on disk under
`~/.cache/torrent-search`: search results for 10 minutes, directory listings for
3 hours, the Academic Torrents feed for a day, `.torrent` files for a week.
Requests use a small concurrent pool, a 15 second timeout, and an identifying
user agent.

### HTTP API

| Endpoint | Purpose |
| --- | --- |
| `GET /api/search?q=debian+netinst&source=all&limit=20` | Search. `source` accepts `all`, `internet-archive`, `academic-torrents`, `linux-iso`, or a comma-separated list |
| `GET /api/sources` | The available sources and the legal notice |
| `GET /healthz` | Liveness check |

```json
{
  "query": "debian netinst",
  "results": [
    {
      "title": "debian-13.8.0-amd64-netinst.iso",
      "source": "linux-iso",
      "source_name": "Linux ISO mirrors",
      "size_bytes": 794820608,
      "size": "758 MB",
      "date": "2026-11-21",
      "magnet": "magnet:?xt=urn:btih:e75a1a6b922815d64cfa9b8904208d3a85143495&dn=...",
      "infohash": "e75a1a6b922815d64cfa9b8904208d3a85143495",
      "details_url": "https://cdimage.debian.org/...",
      "torrent_url": "https://cdimage.debian.org/...torrent",
      "category": "Debian"
    }
  ],
  "sources": [
    {"id": "linux-iso", "name": "Linux ISO mirrors", "status": "ok", "count": 5, "elapsed_ms": 1800, "error": null}
  ],
  "elapsed_ms": 2154
}
```

## Tests

```bash
python3 -m unittest              # 35 offline tests, no network
RUN_LIVE_TESTS=1 python3 -m unittest test_live -v   # hits the real sources
python3 torrent_search.py --check                   # same thing, as a report
```

The offline tests cover bencode decoding and infohash hashing, magnet building,
the query scorer, the Internet Archive, Academic Torrents and Linux ISO adapters
(including the fallback paths), result merging, and the HTTP routes.

`--check` output from 2026-12-30:

```
[OK] Internet Archive: 5 hits for 'ubuntu', 5 with magnets (1693 ms)
[OK] Academic Torrents: 5 hits for 'dataset', 5 with magnets (223 ms)
[OK] Linux ISO mirrors: 5 hits for 'debian', 5 with magnets (2822 ms)
```

## Known limits

- **No seeder or peer counts.** None of these three sources exposes a swarm
  count in a public, stable way, so the UI does not show one.
- **Internet Archive sizes are whole-item sizes** (`item_size`), which can
  include files that are not in the torrent.
- **Academic Torrents dates** come from its per-entry API, so the first search
  after clearing the cache makes one extra request per result.
- **Search relevance is local.** The Internet Archive's own ranking is loose, so
  titles are re-scored on token coverage and popularity before they are shown.
- **Ubuntu listings** are read from the four newest release directories on
  `releases.ubuntu.com`; older point releases drop out of search.

## License

MIT. See [LICENSE](LICENSE).
