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
# The cached maps are built from one reading of the dataset, so a change to how
# it is read has to invalidate the file: bumping this is what makes a deploy
# rebuild it instead of reusing an answer for a week.
LIST_VERSION = 2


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


def _tmdb_ids(value) -> list:
    """The TMDB ids a `themoviedb_id` value names.

    The dataset writes a single id as a number and several as a list: a film
    usually carries its own plus the TV special it was cut from, and reading
    the list as one string is why a sixth of the entries never resolved.
    """
    values = value if isinstance(value, list) else [value]
    found = []
    for item in values:
        try:
            found.append(int(item))
        except (TypeError, ValueError):
            continue
    return found


def _imdb_ids(entry: dict) -> list:
    """Every IMDb id an entry carries, in the dataset's own form."""
    value = entry.get("imdb_id")
    if isinstance(value, str):
        value = [value]
    return [str(code).strip().lower() for code in (value or []) if str(code).strip()]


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
        self._seasons = {}          # "kind,tmdb,season" -> [kind, mal_id]
        self._imdb = {}             # "imdb,season" -> [kind, mal_id]
        self._imdb_any = {}         # imdb -> [kind, mal_id], whatever its season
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
            cached = _read_cache(self.dir / "anime-list.json", self.lists_ttl)
            if (
                isinstance(cached, dict)
                and cached.get("version") == LIST_VERSION
                and "seasons" in cached
            ):
                seasons, imdb = cached["seasons"], cached.get("imdb") or {}
            else:
                # the raw dataset is cached beside it, so rebuilding costs one
                # parse and no download
                seasons, imdb = self._load_lists()
                _write_cache(
                    self.dir / "anime-list.json",
                    {"version": LIST_VERSION, "seasons": seasons, "imdb": imdb},
                )
            shows = _read_cache(self.dir / "shows.json", self.ttl)
            if shows is None:
                shows = self._scan_shows()
                _write_cache(self.dir / "shows.json", shows)
            with self._lock:
                self._seasons = dict(seasons)
                self._imdb = dict(imdb)
                # a film is asked for without a season, and the dataset often
                # files it under one, so the id alone answers that as well
                self._imdb_any = {}
                for key, value in self._imdb.items():
                    self._imdb_any.setdefault(key.rsplit(",", 1)[0], value)
                self._shows = {int(key): value for key, value in shows.items()}
            self._error = ""
            self.log(
                f"koto index ready: {len(self._seasons)} tmdb seasons, "
                f"{len(self._imdb)} imdb ids, {len(self._shows)} shows"
            )
        except Exception as exc:  # the source simply stays unavailable
            self._error = f"{type(exc).__name__}: {exc}"
            self.log(f"koto index failed: {self._error}")
        finally:
            with self._lock:
                self._building = False
            self._ready.set()

    # -- the two maps ------------------------------------------------------

    def _load_lists(self) -> tuple:
        """`(seasons, imdb)`: the two maps one pass over the dataset builds.

        `seasons` answers a TMDB coordinate. `imdb` answers the id a player's
        own subtitle lookup arrives with: it names a season of a show rather
        than a coordinate, so it is keyed the same way.
        """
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
        seasons, imdb = {}, {}
        for entry in entries if isinstance(entries, list) else []:
            mal = entry.get("mal_id")
            ids = entry.get("themoviedb_id")
            if not mal or not isinstance(ids, dict):
                continue
            season = (entry.get("season") or {}).get("tmdb", 1)
            for kind, value in ids.items():
                if kind not in ("tv", "movie"):
                    continue
                number = season if kind == "tv" else 0
                for tmdb in _tmdb_ids(value):
                    seasons.setdefault(f"{kind},{tmdb},{number}", [kind, int(mal)])
                for code in _imdb_ids(entry):
                    imdb.setdefault(f"{code},{number}", [kind, int(mal)])
        return seasons, imdb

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
            entry = self._seasons.get(key)
        return self._show(entry)

    def lookup_imdb(self, imdb, season=None, wait: float = 10.0) -> dict | None:
        """The show an IMDb id and season name, or None if KotoPlay has none.

        A player asks for subtitles with a series' IMDb id and an episode
        number, so this is the only coordinate that lookup can answer.
        """
        if not self._ready.wait(wait):
            return None
        if not self._shows:
            return None
        code = str(imdb or "").strip().lower()
        if not code:
            return None
        wanted = int(season or 0)
        with self._lock:
            entry = self._imdb.get(f"{code},{wanted}")
            # only an id asked for without a season may fall back to another
            # one: an episode of season 2 is not the show filed under season 1
            if entry is None and not wanted:
                entry = self._imdb_any.get(code)
        return self._show(entry)

    def _show(self, entry) -> dict | None:
        """The `{kind, slug, title, episodes}` a matched entry names."""
        if not entry:
            return None
        kind, mal = entry
        with self._lock:
            show = self._shows.get(int(mal))
        if not show:
            return None
        return {
            "kind": kind,
            "mal_id": int(mal),
            "slug": show["slug"],
            "title": show["title"],
            "episodes": show["episodes"],
        }

    def stats(self) -> dict:
        return {
            "ready": self.ready,
            "error": self._error,
            "tmdb_seasons": len(self._seasons),
            "imdb_ids": len(self._imdb),
            "shows": len(self._shows),
        }
