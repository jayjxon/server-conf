#!/usr/bin/env python3
"""Translate TMDB coordinates into a KotoPlay show.

KotoPlay's API answers by slug alone — `/data/anime` has no id lookup, it
rejects `tmdb`, `mal` and `id` alike — so `/play/tv/<tmdb>/<season>/<episode>`
has no direct answer. Two cached steps bridge it:

    1. `(kind, tmdb, season)` -> MAL id, from the anime-lists dataset
       (Fribb/anime-lists), which carries per-season TMDB ids and is the
       mapping every anime tool uses.
    2. MAL id -> slug, from a scan of KotoPlay's own browse listing: an empty
       keyword lists the whole catalogue, 30 items a page, ~350 pages.

Both are refreshed on a TTL and cached under the service's data directory, so
a restart reuses them instead of re-fetching. The scan is cheap enough (a few
seconds at eight connections) to run in the background at start.

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.request import Request, urlopen

DEFAULT_LISTS_URL = (
    "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json"
)
# the whole catalogue is a couple of hundred pages; the cap only guards
# against a site that starts answering `has_more` forever
MAX_PAGES = 1200
WORKERS = 8


def _read_cache(path: Path, ttl: float):
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    fetched = payload.get("fetched") or 0
    if ttl and time.time() - float(fetched) >= ttl:
        return None
    data = payload.get("data")
    return data if data is not None else None


def _write_cache(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps({"fetched": time.time(), "data": data}, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temp, path)


class Index:
    """`(kind, tmdb, season)` -> the KotoPlay show that carries it."""

    def __init__(
        self,
        catalog,
        data_dir: Path,
        *,
        lists_url: str = DEFAULT_LISTS_URL,
        ttl: float = 24 * 3600,
        lists_ttl: float = 7 * 24 * 3600,
        log=None,
    ):
        self.catalog = catalog
        self.dir = Path(data_dir).expanduser().resolve() / "koto"
        self.lists_url = lists_url
        self.ttl = float(ttl)
        self.lists_ttl = float(lists_ttl)
        self.log = log or (lambda message: None)
        self._seasons = {}          # (kind, tmdb, season) -> mal_id
        self._shows = {}            # mal_id -> {slug, title, episodes}
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._error = ""
        self._building = False

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Warm the caches in the background; a request waits for it briefly."""
        threading.Thread(target=self.refresh, daemon=True).start()

    @property
    def ready(self) -> bool:
        return self._ready.is_set()

    def refresh(self, force: bool = False) -> None:
        with self._lock:
            if self._building:
                return
            self._building = True
        try:
            if force:
                for name in ("anime-list.json", "shows.json"):
                    try:
                        (self.dir / name).unlink()
                    except OSError:
                        pass
            seasons = _read_cache(self.dir / "anime-list.json", self.lists_ttl)
            if seasons is None:
                seasons = self._load_seasons()
                _write_cache(self.dir / "anime-list.json", seasons)
            shows = _read_cache(self.dir / "shows.json", self.ttl)
            if shows is None:
                shows = self._scan_shows()
                _write_cache(self.dir / "shows.json", shows)
            with self._lock:
                self._seasons = {
                    tuple(key.split(",")): value for key, value in seasons.items()
                }
                self._shows = {int(key): value for key, value in shows.items()}
            self._error = ""
            self.log(
                f"koto index ready: {len(self._seasons)} tmdb seasons, "
                f"{len(self._shows)} shows"
            )
        except Exception as exc:  # the source simply stays unavailable
            self._error = f"{type(exc).__name__}: {exc}"
            self.log(f"koto index failed: {self._error}")
        finally:
            with self._lock:
                self._building = False
            self._ready.set()

    # -- the two maps ------------------------------------------------------

    def _load_seasons(self) -> dict:
        """`"kind,tmdb,season": mal_id` for every entry with a TMDB id."""
        request_path = self.dir / "anime-list-full.json"
        raw = None
        try:
            raw = request_path.read_text(encoding="utf-8")
        except OSError:
            raw = None
        if raw is None:
            headers = {"User-Agent": "gateway/1.0", "Accept": "application/json"}
            request = Request(self.lists_url, headers=headers)
            with urlopen(request, timeout=120) as response:
                raw = response.read().decode("utf-8", "replace")
            try:
                request_path.parent.mkdir(parents=True, exist_ok=True)
                request_path.write_text(raw, encoding="utf-8")
            except OSError:
                pass
        entries = json.loads(raw)
        seasons = {}
        for entry in entries if isinstance(entries, list) else []:
            mal = entry.get("mal_id")
            ids = entry.get("themoviedb_id")
            if not mal or not isinstance(ids, dict):
                continue
            season = (entry.get("season") or {}).get("tmdb", 1)
            for kind, tmdb in ids.items():
                if kind not in ("tv", "movie") or not tmdb:
                    continue
                key = f"{kind},{tmdb},{season if kind == 'tv' else 0}"
                seasons.setdefault(key, int(mal))
        return seasons

    def _scan_shows(self) -> dict:
        """`mal_id -> {slug, title, episodes}` from the browse listing."""

        def page(number: int):
            return self.catalog._get(
                "/data/browse", {"keyword": "", "page": number}
            )

        shows = {}
        with ThreadPoolExecutor(WORKERS) as pool:
            for number in range(1, MAX_PAGES + 1, WORKERS):
                batch = list(pool.map(page, range(number, number + WORKERS)))
                empty = True
                for data in batch:
                    items = data.get("anime") or []
                    if items:
                        empty = False
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        mal = item.get("mal_id")
                        slug = item.get("slug")
                        if not mal or not slug:
                            continue
                        shows[int(mal)] = {
                            "slug": slug,
                            "title": item.get("title") or "",
                            "episodes": int(item.get("ep_count") or 0),
                        }
                if empty:
                    break
        return shows

    # -- lookup ------------------------------------------------------------

    def lookup(self, kind: str, tmdb, season=None, wait: float = 10.0) -> dict | None:
        """The show for one TMDB coordinate, or None if KotoPlay has none."""
        if not self._ready.wait(wait):
            return None
        if not self._shows:
            return None
        key = f"{kind},{int(tmdb)},{int(season or 0) if kind == 'tv' else 0}"
        with self._lock:
            mal = self._seasons.get(key)
        if not mal:
            return None
        show = self._shows.get(mal)
        if not show:
            return None
        return {
            "mal_id": mal,
            "slug": show["slug"],
            "title": show["title"],
            "episodes": show["episodes"],
        }

    def stats(self) -> dict:
        return {
            "ready": self.ready,
            "error": self._error,
            "tmdb_seasons": len(self._seasons),
            "shows": len(self._shows),
        }
