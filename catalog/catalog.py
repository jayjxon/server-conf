#!/usr/bin/env python3
"""Stremio addon over the Seerr catalogue, played by the stream gateway.

Remux (a Jellyfin-compatible server) imports catalogues from Stremio addons and
resolves a stream only when something is played. This addon is that source: it
answers `catalog`, `meta`, `stream` and `subtitles` for the same TMDB catalogue
Seerr browses, and every stream URL is the gateway's HLS entry point.

    GET /manifest.json
    GET /catalog/{movie,series}/{id}.json[?skip=|search=]
    GET /meta/{movie,series}/tmdb:{id}.json
    GET /stream/{movie,series}/tmdb:{id}[:{season}:{episode}].json
    GET /subtitles/{movie,series}/tt{id}[:{season}:{episode}].json
    GET /api/health

Item ids are `tmdb:<id>` so a playback request already carries the coordinate
the gateway needs; nothing has to be mapped back through an IMDb id. Subtitles
are the one resource Stremio keys on IMDb, so that handler proxies an
IMDb-driven subtitle addon instead of resolving anything locally.

Only the Python standard library is used.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

DEFAULT_PORT = 8791
USER_AGENT = "catalog/1.0"
SUBTITLE_ADDON = "https://opensubtitles-v3.strem.io"
TMDB_IMAGE = "https://image.tmdb.org/t/p"
# PenguPlay sits behind Cloudflare, which answers 403 to requests without a
# browser-like User-Agent. Remux's own client has none, so its manifest fetch
# came back 502; this proxy is what makes the addon reachable from inside the
# stack. The URL is only ever fetched by remux.
PROXY_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)
# remux relays any stream whose host it considers internal instead of handing
# the client a redirect, so the media paths below are served by this process
PENGUPLAY_PROXY_BASE = (
    os.environ.get("PENGUPLAY_PROXY_BASE")
    or "http://catalog:8791/penguplay"
).rstrip("/")
# media and playlist URIs are origin-relative (pengu.uk/play/...), unlike the
# addon endpoints, which sit under the personal auth path
PENGUPLAY_MEDIA_BASE = (
    os.environ.get("PENGUPLAY_MEDIA_BASE")
    or PENGUPLAY_PROXY_BASE.replace("/penguplay", "/penguplay-media")
).rstrip("/")
PENGUPLAY_PLAYLIST_URI_RE = re.compile(r'URI="([^"]+)"')
# Remux probes only the first source before answering PlaybackInfo, and a
# client abandons that request after 10 s (traefik logged 499 at 9993 ms). Its
# own probe timeout is 60 s, so a stalled provider would hold the answer far
# past the client's patience: give up sooner and let Remux try the next source.
PROXY_TIMEOUT_SECS = 15
# Remux refetches the addon's stream list inside every PlaybackInfo request, so
# the provider's own latency is spent out of the client's 10 s. pengu.uk has
# answered that list in 0.3 s and in 7.2 s on different calls; serve a recent
# copy instead, and fall back to it when the refetch fails.
STREAM_LIST_TTL = float(os.environ.get("PENGUPLAY_STREAM_TTL") or 120)
# the gateway's variant list is a resolution pass behind a cache: short enough
# that a new episode is picked up quickly, long enough to stay off the hot path
VARIANT_TTL = float(os.environ.get("GATEWAY_VARIANT_TTL") or 300)
VARIANT_TIMEOUT = float(os.environ.get("GATEWAY_VARIANT_TIMEOUT") or 20)
# Remux asks for a title's stream list once per PlaybackInfo and keeps what it
# gets, so answering the fallback while the first lookup runs means the client
# never sees the variants at all. Wait for that lookup instead (a lookup costs
# 0.2-0.5 s when a mirror answers, at most a few seconds when none does); the
# wait stays under Remux's 30 s AddonFetchTimeoutSecs.
VARIANT_WAIT = float(os.environ.get("GATEWAY_VARIANT_WAIT") or 20)
# a title with no rendition at all is remembered briefly, so it does not pay the
# wait on every request
VARIANT_MISS_TTL = float(os.environ.get("GATEWAY_VARIANT_MISS_TTL") or 60)
STREAM_LIST_STALE_MAX = 900.0
_STREAM_LISTS: dict[str, tuple[float, int, bytes]] = {}
_STREAM_LISTS_LOCK = threading.Lock()


def _stream_list_get(key: str, max_age: float):
    with _STREAM_LISTS_LOCK:
        entry = _STREAM_LISTS.get(key)
    if not entry or time.time() - entry[0] > max_age:
        return None
    if not entry[2] or entry[2] in EMPTY_STREAM_LISTS:
        # An empty list is what the upstream returns when it is throttling us;
        # caching that would hide the whole source for the life of the entry.
        return None
    return entry[1], entry[2]


EMPTY_STREAM_LISTS = (b'{"streams":[]}', b'{"streams": []}')
# a master playlist is a list of rungs, not of segments: it does not go stale
# the way a live media playlist does, and a probe and the player both fetch it
_PLAYLISTS: dict[str, tuple[float, bytes]] = {}
_PLAYLISTS_LOCK = threading.Lock()
PLAYLIST_TTL = float(os.environ.get("PENGUPLAY_PLAYLIST_TTL") or 30)


def _playlist_get(key: str):
    with _PLAYLISTS_LOCK:
        entry = _PLAYLISTS.get(key)
    if not entry or time.time() - entry[0] > PLAYLIST_TTL:
        return None
    return entry[1]


def _playlist_set(key: str, body: bytes) -> None:
    with _PLAYLISTS_LOCK:
        if len(_PLAYLISTS) > 256:
            _PLAYLISTS.clear()
        _PLAYLISTS[key] = (time.time(), body)


def _stream_list_set(key: str, status: int, body: bytes) -> None:
    with _STREAM_LISTS_LOCK:
        if len(_STREAM_LISTS) > 512:
            _STREAM_LISTS.clear()
        _STREAM_LISTS[key] = (time.time(), status, body)
# jellyfin-ffmpeg refuses an HLS segment whose URL extension is not on this
# list (upstream names real fMP4 segments .jpg/.png), so rewritten segments
# keep an allowed name
SEGMENT_EXTENSIONS = {"mp4", "m4s", "m4v", "m4a", "ts", "aac", "mp3", "vtt", "webvtt"}
PENGUPLAY_DIRECT_RE = re.compile(
    r"^https?://pengu\.uk/direct/external/resource/([A-Za-z0-9_\-=]+)"
)
# provider resource routes carry the real CDN URL and the headers it demands
# inside the token: <origin>/hls/<provider>/resource/<token>/<name>
PENGUPLAY_RESOURCE_RE = re.compile(r"^/hls/[^/]+/resource/([A-Za-z0-9_-]+)/")
# The order a player tries sources in. Remux keeps this order when
# SortMediaSources is Disabled, and a play request has to probe the first
# entry before it can answer; "Best" put unprobed "Auto" sources first, and a
# single dead one there used up the client's whole 10 s timeout. 1080p leads
# because that is the default the stack is tuned for; 4K follows rather than
# leading, since a 4K probe is the slowest one and most clients transcode it.
STREAM_TIERS = (("1080p", 0), ("4k", 1), ("2160p", 1), ("720p", 2), ("480p", 3), ("360p", 4))


def unwrap_penguplay_direct(url: str) -> str | None:
    """Decode a /direct/external/resource/<base64> URL to the CDN URL inside.

    Those redirectors answer slowly or not at all for ffmpeg's playlists and
    segments, while the CDN endpoint they point at serves both directly.
    """
    match = PENGUPLAY_DIRECT_RE.match(url)
    if not match:
        return None
    token = match.group(1)
    token += "=" * (-len(token) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(token))
    except (ValueError, json.JSONDecodeError):
        return None
    inner = payload.get("url")
    if isinstance(inner, str) and inner.startswith(("http://", "https://")):
        return inner
    return None


def decode_penguplay_token(token: str) -> dict | None:
    """Decode a penguplay token into the CDN URL and headers it asks for."""
    token += "=" * (-len(token) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(token))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    url = payload.get("url")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return None
    headers = {
        name: value
        for name, value in (payload.get("headers") or {}).items()
        if isinstance(value, str)
    }
    return {"url": url, "headers": headers}


def encode_penguplay_token(url: str, headers: dict) -> str:
    payload = json.dumps({"url": url, "headers": headers}, separators=(",", ":"))
    return base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")


def stream_rank(stream: dict) -> int:
    """Where a source belongs in the order handed to Remux.

    `/play/<token>` is pengu.uk's own relay: it gates on the referring page
    (428 without one) and rate-limits a client that fetches a playlist and its
    segments in a burst (429), so a source that carries its CDN URL directly is
    worth a tier more than an otherwise equal one.
    """
    name = (stream.get("name") or "").split("\n", 1)[0].lower()
    rank = len(STREAM_TIERS)
    for marker, tier in STREAM_TIERS:
        if marker in name:
            rank = tier
            break
    relayed = "/play/" in str(stream.get("url") or "")
    return rank * 2 + (1 if relayed else 0)


def penguplay_resource(path: str) -> dict | None:
    """The CDN target a provider resource URL stands for, if it is one.

    pengu.uk's own relay of these answers 404 for every segment -- and can
    spend 45 s doing it -- while the CDN named in the token serves the same
    bytes in milliseconds once the Referer/Origin it names are sent.
    """
    match = PENGUPLAY_RESOURCE_RE.match(path)
    return decode_penguplay_token(match.group(1)) if match else None

# Only these languages are offered at all. Three-letter codes are what the
# provider returns (eng/spa), while the setting is written in the two-letter
# form a player expects (en/es).
LANGUAGE_CODES = {"eng": "en", "spa": "es"}


def canonical_language(code: str) -> str:
    code = (code or "").strip().lower().split("-")[0].split("_")[0]
    return LANGUAGE_CODES.get(code, code)


SUBTITLE_LANGS = tuple(
    canonical_language(lang)
    for lang in (os.environ.get("SUBTITLE_LANGS") or "en,es").split(",")
    if lang.strip()
)

# Seerr's discover endpoints page at 20 items and stop at 500 pages per type,
# so this bound only decides how deep the initial import goes.
DEFAULT_MAX_PAGES = 250
DEFAULT_CACHE_TTL = 900

GENRES = {
    12: "Adventure",
    14: "Fantasy",
    16: "Animation",
    18: "Drama",
    27: "Horror",
    28: "Action",
    35: "Comedy",
    36: "History",
    37: "Western",
    53: "Thriller",
    80: "Crime",
    99: "Documentary",
    878: "Science Fiction",
    9648: "Mystery",
    10402: "Music",
    10749: "Romance",
    10751: "Family",
    10752: "War",
    10759: "Action & Adventure",
    10762: "Kids",
    10763: "News",
    10764: "Reality",
    10765: "Sci-Fi & Fantasy",
    10766: "Soap",
    10767: "Talk",
    10768: "War & Politics",
    10770: "TV Movie",
}

ID_RE = re.compile(r"^tmdb:(\d+)(?::(\d+))?(?::(\d+))?$")
IMDB_RE = re.compile(r"^(tt\d+)(?::(\d+))?(?::(\d+))?$")


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


class Cache:
    """Small TTL map so a catalogue refresh does not hammer Seerr."""

    def __init__(self, ttl: float, size: int = 2048):
        self.ttl = ttl
        self.size = size
        self._items = {}
        self._lock = threading.Lock()

    def get(self, key):
        now = time.time()
        with self._lock:
            entry = self._items.get(key)
            if not entry:
                return None
            stamp, value = entry
            if now - stamp >= self.ttl:
                self._items.pop(key, None)
                return None
            return value

    def set(self, key, value) -> None:
        with self._lock:
            self._items[key] = (time.time(), value)
            if len(self._items) > self.size:
                oldest = sorted(self._items.items(), key=lambda pair: pair[1][0])
                for stale, _ in oldest[: len(self._items) - self.size]:
                    self._items.pop(stale, None)


class Snapshot:
    """The whole Seerr catalogue, held in memory and rebuilt in the background.

    Paging straight through to Seerr made every page as slow as its slowest
    upstream call, and one slow page ends a Remux import: the pager stops at
    the first error rather than retrying. A snapshot also keeps the pages in a
    stable order while a refresh is running.
    """

    def __init__(self, loader, ttl: float = 1800):
        self.loader = loader
        self.ttl = ttl
        self.items = None
        self.stamp = 0.0
        self.building = False
        self.lock = threading.Lock()

    def start(self) -> None:
        with self.lock:
            fresh = self.items is not None and time.time() - self.stamp < self.ttl
            if fresh or self.building:
                return
            self.building = True
        threading.Thread(target=self._build, daemon=True).start()

    def _build(self) -> None:
        try:
            items = self.loader()
            with self.lock:
                self.items = items
                self.stamp = time.time()
        except Exception as exc:  # keep serving the previous snapshot
            log(f"catalogue snapshot failed: {type(exc).__name__}: {exc}")
        finally:
            with self.lock:
                self.building = False

    def slice(self, start: int, count: int):
        with self.lock:
            if self.items is None:
                return None
            return self.items[start : start + count]


class Seerr:
    def __init__(self, base: str, key: str):
        self.base = base.rstrip("/")
        self.key = key
        self.cache = Cache(float(os.environ.get("CATALOG_CACHE_TTL", DEFAULT_CACHE_TTL)))
        self.timeout = 20

    def get(self, path: str):
        cached = self.cache.get(path)
        if cached is not None:
            return cached
        request = Request(
            self.base + path,
            headers={
                "X-Api-Key": self.key,
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        with urlopen(request, timeout=self.timeout) as response:
            payload = json.loads(response.read() or b"{}")
        self.cache.set(path, payload)
        return payload

    def search(self, query: str, kind: str, page: int = 1):
        data = self.get(f"/api/v1/search?query={quote(query)}&page={int(page)}")
        results = []
        for entry in data.get("results") or []:
            if entry.get("mediaType") == kind:
                results.append(entry)
        return results

    def discover(self, kind: str, page: int):
        name = "movies" if kind == "movie" else "tv"
        data = self.get(f"/api/v1/discover/{name}?page={int(page)}")
        return data.get("results") or []

    def detail(self, kind: str, tmdb: int):
        name = "movie" if kind == "movie" else "tv"
        return self.get(f"/api/v1/{name}/{int(tmdb)}")


def image(path, size="w500") -> str:
    return f"{TMDB_IMAGE}/{size}{path}" if path else ""


def year(value) -> str:
    return str(value)[:4] if value else ""


def rating(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ""
    return f"{number:.1f}" if number else ""


def runtime(minutes) -> str:
    try:
        minutes = int(minutes)
    except (TypeError, ValueError):
        return ""
    if minutes <= 0:
        return ""
    hours, rest = divmod(minutes, 60)
    return f"{hours}h {rest}min" if hours else f"{rest} min"


def names(values) -> list:
    output = []
    for entry in values or []:
        value = entry.get("name") if isinstance(entry, dict) else entry
        if value:
            output.append(str(value))
    return output


def preview(kind: str, entry) -> dict:
    """A catalogue row: just enough for Remux to create the item."""
    tmdb = entry.get("id")
    name = entry.get("title") or entry.get("name") or f"TMDB {tmdb}"
    date = entry.get("releaseDate") or entry.get("firstAirDate") or ""
    meta = {
        "id": f"tmdb:{tmdb}",
        "type": kind,
        "name": name,
        "poster": image(entry.get("posterPath")),
        "posterShape": "poster",
        "background": image(entry.get("backdropPath"), "w1280"),
        "description": entry.get("overview") or "",
        "releaseInfo": year(date),
        "imdbRating": rating(entry.get("voteAverage")),
        "genres": genre_list(entry),
    }
    return {key: value for key, value in meta.items() if value != ""}


def genre_list(entry, detail=None) -> list:
    if detail:
        return names(detail.get("genres"))
    return [GENRES[gid] for gid in entry.get("genreIds") or [] if gid in GENRES]


def videos(detail) -> list:
    """Episodes as Stremio video objects, keyed the way the gateway plays them."""
    tmdb = detail.get("id")
    output = []
    seasons = sorted(
        detail.get("seasons") or [],
        key=lambda entry: entry.get("seasonNumber") or 0,
    )
    for season in seasons:
        number = season.get("seasonNumber")
        if number is None:
            continue
        count = season.get("episodeCount") or 0
        for episode in range(1, int(count) + 1):
            output.append(
                {
                    "id": f"tmdb:{tmdb}:{int(number)}:{episode}",
                    "title": f"Episode {episode}",
                    "season": int(number),
                    "episode": episode,
                    "released": season.get("airDate") or None,
                }
            )
            if len(output) >= 1500:
                return output
    return output


class Addon:
    def __init__(
        self,
        seerr: Seerr,
        play_base: str,
        penguplay_base: str = "",
        penguplay_origin: str = "",
    ):
        self.seerr = seerr
        self.play_base = play_base.rstrip("/")
        self.library_url = (
            os.environ.get("LIBRARY_URL") or "http://library:8789"
        ).rstrip("/")
        self.penguplay_base = penguplay_base.rstrip("/")
        self.penguplay_origin = penguplay_origin.rstrip("/")
        self.max_pages = int(os.environ.get("CATALOG_MAX_PAGES", DEFAULT_MAX_PAGES))
        self.subtitle_cache = Cache(1800)
        # the gateway's per-quality list costs a resolution pass, and it is
        # asked for inside PlaybackInfo: serve the last answer and refresh it
        # behind the request rather than making the client wait
        self.variant_cache = Cache(VARIANT_TTL)
        self.variant_miss = Cache(VARIANT_MISS_TTL)
        self.variant_last = {}
        self.variant_lock = threading.Lock()
        # key -> Event, set when that key's lookup has finished (either way)
        self.variant_pending = {}
        self.snapshots = {
            kind: Snapshot(lambda kind=kind: self.load_catalog(kind))
            for kind in ("movie", "series")
        }

    def load_catalog(self, kind: str) -> list:
        """Walk every discover page once, de-duplicated and order-stable."""
        seen = set()
        items = []
        for page in range(1, self.max_pages + 1):
            entries = self.seerr.discover(kind, page)
            if not entries:
                break
            for entry in entries:
                tmdb = entry.get("id")
                if not tmdb or tmdb in seen:
                    continue
                seen.add(tmdb)
                items.append(preview(kind, entry))
            if len(entries) < 20:
                break
        log(f"catalogue snapshot {kind}: {len(items)} titles")
        return items

    def start_snapshots(self) -> None:
        for snapshot in self.snapshots.values():
            snapshot.start()

    def manifest(self) -> dict:
        extra = [
            {"name": "skip", "isRequired": False},
            {"name": "search", "isRequired": False},
        ]
        return {
            "id": "org.catalog.gateway",
            "version": "1.0.0",
            "name": "Gateway",
            "description": (
                "The Seerr TMDB catalogue, played on demand through the "
                "Gateway HLS streams."
            ),
            "types": ["movie", "series"],
            "resources": [
                {"name": "catalog", "types": ["movie", "series"]},
                {
                    "name": "meta",
                    "types": ["movie", "series"],
                    "idPrefixes": ["tmdb:"],
                },
                {
                    "name": "stream",
                    "types": ["movie", "series"],
                    "idPrefixes": ["tmdb:"],
                },
                {
                    "name": "subtitles",
                    "types": ["movie", "series"],
                    "idPrefixes": ["tt"],
                },
            ],
            "catalogs": [
                {
                    "type": "movie",
                    "id": "gateway-movies",
                    "name": "Gateway Movies",
                    "extra": extra,
                },
                {
                    "type": "series",
                    "id": "gateway-series",
                    "name": "Gateway Series",
                    "extra": extra,
                },
            ],
            "idPrefixes": ["tmdb:", "tt"],
            "behaviorHints": {"configurable": False},
        }

    def catalog(self, kind: str, catalog_id: str, extra: dict) -> dict:
        page = 1
        skip = extra.get("skip")
        if skip:
            try:
                page = int(skip) // 20 + 1
            except ValueError:
                page = 1
        if catalog_id not in ("gateway-movies", "gateway-series"):
            return {"metas": []}
        search = extra.get("search")
        if search:
            return {
                "metas": [
                    preview(kind, entry)
                    for entry in self.seerr.search(search, kind, page=page)
                    if entry.get("id")
                ]
            }
        if page > self.max_pages:
            return {"metas": []}
        try:
            skip = int(extra.get("skip") or 0)
        except ValueError:
            skip = 0
        snapshot = self.snapshots.get(kind)
        metas = snapshot.slice(skip, 20) if snapshot else None
        if metas is None:
            # still building: answer this page live and let the thread finish
            if snapshot:
                snapshot.start()
            metas = [
                preview(kind, entry)
                for entry in self.seerr.discover(kind, page)
                if entry.get("id")
            ]
        return {"metas": metas}

    def meta(self, kind: str, raw_id: str) -> dict | None:
        match = ID_RE.match(raw_id)
        if not match or match.group(2) or match.group(3):
            return None
        tmdb = int(match.group(1))
        try:
            detail = self.seerr.detail(kind, tmdb)
        except HTTPError:
            return None
        name = detail.get("title") or detail.get("name") or f"TMDB {tmdb}"
        date = detail.get("releaseDate") or detail.get("firstAirDate") or ""
        meta = {
            "id": f"tmdb:{tmdb}",
            "type": kind,
            "name": name,
            "poster": image(detail.get("posterPath")),
            "posterShape": "poster",
            "background": image(detail.get("backdropPath"), "w1280"),
            "description": detail.get("overview") or detail.get("tagline") or "",
            "releaseInfo": year(date),
            "imdbRating": rating(detail.get("voteAverage")),
            "runtime": runtime(detail.get("runtime") or detail.get("episodeRunTime")),
            "genres": genre_list(None, detail),
            "cast": names((detail.get("credits") or {}).get("cast")),
            "director": [
                person.get("name")
                for person in (detail.get("credits") or {}).get("crew") or []
                if person.get("job") == "Director" and person.get("name")
            ],
        }
        if kind == "series":
            meta["videos"] = videos(detail)
        if detail.get("imdbId"):
            meta["imdb_id"] = detail["imdbId"]
        elif (detail.get("externalIds") or {}).get("imdbId"):
            meta["imdb_id"] = detail["externalIds"]["imdbId"]
        meta = {key: value for key, value in meta.items() if value not in ("", None, [])}
        return {"meta": meta}

    def streams(self, kind: str, raw_id: str) -> dict:
        match = ID_RE.match(raw_id)
        if not match or not self.play_base:
            return {"streams": []}
        tmdb, season, episode = match.group(1), match.group(2), match.group(3)
        if kind == "movie":
            if season:
                return {"streams": []}
            url = f"{self.play_base}/play/movie/{tmdb}"
            variants = self.gateway_variants(("movie", tmdb, None, None))
        else:
            if not season or not episode:
                return {"streams": []}
            url = f"{self.play_base}/play/tv/{tmdb}/{int(season)}/{int(episode)}"
            variants = self.gateway_variants(
                ("tv", tmdb, int(season), int(episode))
            )
        def order(variant: dict) -> tuple:
            # 1080p is the default the stack is tuned for, 4K stays offered but
            # after it, and an unlabelled rendition is the last resort
            height = variant.get("height") or 0
            if not height:
                return (2, 0)
            return (1 if height > 1080 else 0, -height)

        streams = []
        for variant in sorted(variants, key=order):
            height = variant.get("height") or 0
            source = variant.get("label") or variant.get("source") or "Gateway"
            quality = f"{height}p" if height else "Auto"
            # the source and quality go in the path: remux dedupes a plain
            # HTTP stream by its URL with the query removed, so four versions
            # that differ only by ?height= collapse into one
            code = variant.get("source") or "auto"
            streams.append(
                {
                    "name": f"{quality} • {source}",
                    "title": f"{quality} • {source}\n{source} via the gateway",
                    "url": f"{url}/{code}/{height}",
                    # remux dedupes an HTTP stream by
                    # (filename, size, binge group, service, addon): without a
                    # filename the four renditions have identical keys and
                    # only the first survives the sync
                    "behaviorHints": {
                        "filename": f"{tmdb}.{height}p.{code}.m3u8"
                    },
                }
            )
        if not streams:
            # the lookup waited and still found no rendition: the adaptive
            # stream is the only thing left to offer
            streams.append(
                {
                    "name": "Auto • Gateway",
                    "title": "Adaptive HLS\nH.264 + AAC",
                    "url": url,
                }
            )
        return {"streams": streams}

    def gateway_variants(self, key: tuple) -> list:
        """The gateway's (source, quality) list for a title.

        A known list is returned at once and refreshed behind the request. A
        title seen for the first time is worth waiting for: the fallback stream
        is a single "Auto" entry, and Remux keeps the first answer it gets, so
        answering early means the variants never reach the client.
        """
        if not self.play_base:
            return []
        known = self.variant_last.get(key)
        if known and self.variant_cache.get(key) is not None:
            return list(known)
        if not known and self.variant_miss.get(key):
            return []
        with self.variant_lock:
            event = self.variant_pending.get(key)
            if event is None:
                event = threading.Event()
                self.variant_pending[key] = event
                threading.Thread(
                    target=self._refresh_variants, args=(key, event), daemon=True
                ).start()
        if known:
            # stale, but playable: hand it over and let the refresh finish late
            return list(known)
        event.wait(VARIANT_WAIT)
        return list(self.variant_last.get(key) or [])

    def _refresh_variants(self, key: tuple, event: threading.Event) -> None:
        kind, tmdb, season, episode = key
        if kind == "movie":
            path = f"/api/variants/movie/{tmdb}"
        else:
            path = f"/api/variants/tv/{tmdb}/{season}/{episode}"
        variants = None
        try:
            request = Request(
                self.library_url + path,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            )
            with urlopen(request, timeout=VARIANT_TIMEOUT) as response:
                payload = json.loads(response.read() or b"{}")
            variants = payload.get("variants") or []
        except (HTTPError, URLError, OSError, ValueError, AttributeError) as exc:
            log(f"variant lookup failed for {key}: {type(exc).__name__}: {exc}")
        # store the answer before releasing the waiters, so a caller that wakes
        # up sees the list rather than the fallback
        if isinstance(variants, list) and variants:
            self.variant_last[key] = variants
            self.variant_cache.set(key, True)
            log(f"gateway variants for {key}: {len(variants)}")
        else:
            self.variant_miss.set(key, True)
        with self.variant_lock:
            self.variant_pending.pop(key, None)
        event.set()

    def subtitles(self, kind: str, raw_id: str) -> dict:
        match = IMDB_RE.match(raw_id)
        if not match:
            return {"subtitles": []}
        imdb, season, episode = match.group(1), match.group(2), match.group(3)
        if kind == "series" and (not season or not episode):
            return {"subtitles": []}
        key = (kind, imdb, season, episode)
        cached = self.subtitle_cache.get(key)
        if cached is not None:
            return cached
        stremio_type = "movie" if kind == "movie" else "series"
        identifier = imdb if kind == "movie" else f"{imdb}:{int(season)}:{int(episode)}"
        url = f"{SUBTITLE_ADDON}/subtitles/{stremio_type}/{identifier}.json"
        try:
            request = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
            with urlopen(request, timeout=20) as response:
                payload = json.loads(response.read() or b"{}")
        except (HTTPError, URLError, OSError, ValueError) as exc:
            log(f"subtitle lookup failed for {identifier}: {type(exc).__name__}: {exc}")
            return {"subtitles": []}
        entries = [
            {"id": item.get("id") or f"{imdb}-{index}", "url": item.get("url"), "lang": item.get("lang") or "eng"}
            for index, item in enumerate(payload.get("subtitles") or [])
            if item.get("url")
            and canonical_language(item.get("lang") or "eng") in SUBTITLE_LANGS
        ]
        result = {"subtitles": entries}
        self.subtitle_cache.set(key, result)
        return result

    def handle(self, path: str, query: dict):
        if path in ("/manifest.json", "/manifest.json/"):
            return 200, self.manifest()
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "api" and parts[1] == "health":
            return 200, {"ok": True, "play_base": bool(self.play_base)}
        if len(parts) < 3:
            return 404, {"error": "not found"}
        resource, kind = parts[0], parts[1]
        identifier = unquote(parts[2])
        if identifier.endswith(".json"):
            identifier = identifier[:-5]
        if len(parts) >= 4:
            # Stremio puts extras in a path segment: skip=100, search=alien
            extra = unquote(parts[3])
            if extra.endswith(".json"):
                extra = extra[:-5]
            if "=" in extra:
                name, value = extra.split("=", 1)
                query.setdefault(name, value)
        if kind not in ("movie", "series"):
            return 404, {"error": "unknown type"}
        if resource == "catalog":
            return 200, self.catalog(kind, identifier, query)
        if resource == "meta":
            meta = self.meta(kind, identifier)
            return (200, meta) if meta else (404, {"error": "not found"})
        if resource == "stream":
            return 200, self.streams(kind, identifier)
        if resource == "subtitles":
            return 200, self.subtitles(kind, identifier)
        return 404, {"error": "unknown resource"}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Catalog/1.0"
    # one thread per connection, and remux keeps connections pooled while it
    # imports: without a timeout an idle keep-alive connection holds its thread
    # (and its pid) until the client goes away, which is what exhausted the
    # container's pids_limit mid-import and truncated the catalogue
    timeout = 60

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle(head_only=True)

    def _send_raw(
        self, status: int, content_type: str, body: bytes, head_only: bool = False
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    @staticmethod
    def _direct_uri(url: str, headers: dict) -> str:
        """A capability URL that makes this proxy fetch the CDN directly."""
        token = encode_penguplay_token(url, headers)
        name = urlsplit(url).path.rsplit("/", 1)[-1] or "segment"
        stem, _, extension = name.rpartition(".")
        if not stem or extension.lower() not in SEGMENT_EXTENSIONS:
            name = f"{stem or name}.mp4"
        return f"{PENGUPLAY_MEDIA_BASE}/hls/direct/resource/{token}/{name}"

    def _rewrite_uri(self, uri: str, base: dict | None = None) -> str:
        """Point a playlist URI at the proxy, or straight at the CDN."""
        if uri.startswith(("http://", "https://")):
            parts = urlsplit(uri)
            if parts.netloc != "pengu.uk":
                return uri
            inner = unwrap_penguplay_direct(uri)
            if inner:
                return inner
            return f"{PENGUPLAY_MEDIA_BASE}/{uri[len('https://pengu.uk/'):]}"
        if base:
            # a relative URI inside a provider playlist resolves against the
            # CDN address in the token, not against this proxy's own path
            resolved = urljoin(base["url"], uri)
            return self._direct_uri(resolved, base.get("headers") or {})
        return uri

    def _rewrite_playlist(self, text: str, base: dict | None = None) -> str:
        lines = []
        for line in text.splitlines():
            if line.startswith("#"):
                lines.append(
                    PENGUPLAY_PLAYLIST_URI_RE.sub(
                        lambda match: f'URI="{self._rewrite_uri(match.group(1), base)}"',
                        line,
                    )
                )
            elif line.strip():
                lines.append(self._rewrite_uri(line.strip(), base))
            else:
                lines.append(line)
        return "\n".join(lines) + "\n"

    def _relay(self, response, head_only: bool) -> None:
        """Copy an upstream body through without buffering it.

        The 4K sources are tens of gigabytes, so this has to stream and keep
        Range/Content-Range intact for seeking and for ffprobe.
        """
        # A relayed body can end short: the provider stalls, or the player goes
        # away mid-download. The connection must never be reused after one, or
        # the bytes still owed are read as the head of the next response -- that
        # is how a dead 4K stream surfaced as truncated JSON on unrelated addon
        # requests to this same host:port.
        self.close_connection = True
        self.connection.settimeout(300)
        self.send_response(response.status)
        for name in (
            "Content-Type",
            "Content-Length",
            "Content-Range",
            "Accept-Ranges",
            "Last-Modified",
            "ETag",
        ):
            value = response.headers.get(name)
            if value:
                self.send_header(name, value)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Connection", "close")
        chunked = response.headers.get("Content-Length") is None and not head_only
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if head_only:
            return
        remaining = None
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit():
            remaining = int(declared)
        while True:
            try:
                chunk = response.read(65536)
            except (TimeoutError, OSError) as exc:
                log(f"relay read failed for {self.path}: {type(exc).__name__}")
                return
            if not chunk:
                break
            if remaining is not None:
                remaining -= len(chunk)
            try:
                if chunked:
                    self.wfile.write(b"%x\r\n" % len(chunk))
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                else:
                    self.wfile.write(chunk)
            except OSError:
                return
        if remaining:
            # Short of the promised length: close rather than let the client
            # wait forever for bytes that will never come.
            log(f"relay ended {remaining} bytes short for {self.path}")
            return
        if chunked:
            self.wfile.write(b"0\r\n\r\n")

    def _proxy(self, path: str, raw_query: str, head_only: bool, media: bool = False) -> None:
        """Pass /penguplay/* through to the personal addon URL.

        Cloudflare refuses Remux's own client and gives ffmpeg's playlist fetch
        a 502, so every byte goes through here with a browser User-Agent. Playlist
        URIs are rewritten back to this proxy; otherwise ffprobe would follow them
        to pengu.uk directly and fail again.
        """
        addon = self.server.addon
        base = addon.penguplay_origin if media else addon.penguplay_base
        if not base:
            self._send(404, {"error": "penguplay not configured"}, head_only)
            return
        url = base + (path or "/")
        if raw_query:
            url += "?" + raw_query
        headers = {"User-Agent": PROXY_UA, "Accept": "*/*"}
        if media and addon.penguplay_origin:
            # pengu.uk's /play/ relay answers 428 unless the request looks like
            # it came from its own page; the CDN paths ignore these
            headers["Referer"] = addon.penguplay_origin + "/"
            headers["Origin"] = addon.penguplay_origin
        resource = penguplay_resource(path) if media else None
        if resource:
            # the token's target *is* the playlist or segment; the trailing
            # name is only what pengu.uk calls it
            url = resource["url"]
            headers.update(resource["headers"])
        wanted_range = self.headers.get("Range")
        if wanted_range and path.endswith(".m3u8"):
            # a playlist has to be read whole to be rewritten, and ffmpeg asks
            # for a byte range even when it wants all of it
            wanted_range = None
        if wanted_range:
            headers["Range"] = wanted_range
        # Only the stream listing is cached: playlists and segments are live
        # bytes, and a stale segment would be worse than a slow one.
        cache_key = url if not media and not wanted_range and "/stream/" in path else None
        if cache_key:
            fresh = _stream_list_get(cache_key, STREAM_LIST_TTL)
            if fresh:
                log(f"penguplay proxy {path} -> {fresh[0]} cached")
                self._send_raw(fresh[0], "application/json", fresh[1], head_only)
                return
        master_key = None
        if not head_only and not wanted_range and (
            path.endswith(".m3u8") or "/play/" in path
        ):
            master_key = url
            cached_master = _playlist_get(url)
            if cached_master:
                log(f"penguplay proxy {path} -> cached master")
                self._send_raw(
                    200, "application/vnd.apple.mpegurl", cached_master, head_only
                )
                return
        try:
            response = urlopen(
                Request(url, headers=headers, method="HEAD" if head_only else "GET"),
                timeout=PROXY_TIMEOUT_SECS,
            )
        except HTTPError as exc:
            stale = _stream_list_get(cache_key, STREAM_LIST_STALE_MAX) if cache_key else None
            if stale:
                log(f"penguplay proxy {path} -> {exc.code}, serving cached list")
                self._send_raw(stale[0], "application/json", stale[1], head_only)
                return
            log(f"penguplay proxy {path} -> {exc.code}")
            self._send_raw(
                exc.code,
                exc.headers.get_content_type() if exc.headers else "application/json",
                exc.read() or b"{}",
                head_only,
            )
            return
        except (URLError, OSError) as exc:
            stale = _stream_list_get(cache_key, STREAM_LIST_STALE_MAX) if cache_key else None
            if stale:
                log(f"penguplay proxy {path} failed, serving cached list: {exc}")
                self._send_raw(stale[0], "application/json", stale[1], head_only)
                return
            log(f"penguplay proxy failed for {path}: {type(exc).__name__}: {exc}")
            self._send(502, {"error": "penguplay unavailable"}, head_only)
            return
        try:
            content_type = response.headers.get("Content-Type") or ""
            log(
                f"penguplay proxy {path} -> {response.status} {content_type}"
                f"{' range' if wanted_range else ''}"
            )
            if "mpegurl" in content_type or path.endswith(".m3u8"):
                text = response.read().decode("utf-8", "replace")
                body = self._rewrite_playlist(text, resource).encode("utf-8")
                if (
                    master_key
                    and response.status == 200
                    and "#EXT-X-STREAM-INF" in text
                    and "#EXTINF" not in text
                ):
                    _playlist_set(master_key, body)
                self._send_raw(
                    response.status, "application/vnd.apple.mpegurl", body, head_only
                )
                return
            if "json" in content_type:
                # Buffered, so a body the provider cut short is a 502 here
                # instead of a 200 carrying half a document.
                raw = response.read()
                try:
                    payload = json.loads(raw or b"{}")
                except ValueError:
                    log(f"penguplay proxy truncated json for {path}")
                    self._send(502, {"error": "penguplay truncated json"}, head_only)
                    return
                streams = payload.get("streams") if isinstance(payload, dict) else None
                for stream in streams or []:
                    if stream.get("url"):
                        stream["url"] = self._rewrite_uri(stream["url"])
                if streams:
                    payload["streams"] = sorted(streams, key=stream_rank)
                body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
                if cache_key and streams:
                    _stream_list_set(cache_key, response.status, body)
                self._send_raw(response.status, "application/json", body, head_only)
                return
            self._relay(response, head_only)
        finally:
            response.close()

    def _send(self, status: int, payload: dict, head_only: bool = False) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store" if status != 200 else "public, max-age=300")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _handle(self, head_only: bool = False) -> None:
        parsed = urlsplit(self.path)
        if parsed.path == "/penguplay" or parsed.path.startswith("/penguplay/"):
            self._proxy(parsed.path[len("/penguplay"):], parsed.query, head_only)
            return
        if parsed.path.startswith("/penguplay-media/"):
            self._proxy(
                parsed.path[len("/penguplay-media"):],
                parsed.query,
                head_only,
                media=True,
            )
            return
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        started = time.time()
        try:
            status, payload = self.server.addon.handle(unquote(parsed.path), query)
        except HTTPError as exc:
            log(f"seerr answered {exc.code} for {parsed.path}")
            status, payload = 502, {"error": f"seerr: {exc.code}"}
        except (URLError, OSError, ValueError) as exc:
            log(f"request failed for {parsed.path}: {type(exc).__name__}: {exc}")
            status, payload = 502, {"error": "catalogue unavailable"}
        except Exception as exc:  # pragma: no cover
            log(f"unhandled error for {parsed.path}: {type(exc).__name__}: {exc}")
            status, payload = 500, {"error": "internal error"}
        if os.environ.get("CATALOG_LOG_REQUESTS"):
            log(
                f"{parsed.path} -> {status} "
                f"{len(json.dumps(payload))}B {time.time() - started:.2f}s"
            )
        self._send(status, payload, head_only=head_only)


class AddonServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 128

    def __init__(self, address, addon: Addon):
        self.addon = addon
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        # a player abandoning a segment is normal; a traceback per aborted
        # request buries the lines that matter
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        log(
            f"request from {client_address[0]} failed: "
            f"{type(exc).__name__}: {exc}"
        )


def main() -> int:
    base = (os.environ.get("SEERR_URL") or "").rstrip("/")
    key = os.environ.get("SEERR_API_KEY") or ""
    play_base = os.environ.get("PLAY_BASE") or ""
    if not base or not key:
        log("SEERR_URL and SEERR_API_KEY are required")
        return 1
    if not play_base:
        log("PLAY_BASE is empty: stream requests will return no streams")
    port = int(os.environ.get("ADDON_PORT", DEFAULT_PORT))
    penguplay = (os.environ.get("PENGUPLAY_URL") or "").strip().rstrip("/")
    if penguplay.endswith("/manifest.json"):
        penguplay = penguplay[: -len("/manifest.json")]
    penguplay_origin = ""
    if penguplay:
        parts = urlsplit(penguplay)
        penguplay_origin = f"{parts.scheme}://{parts.netloc}"
    addon = Addon(
        Seerr(base, key),
        play_base,
        penguplay_base=penguplay,
        penguplay_origin=penguplay_origin,
    )
    addon.start_snapshots()
    server = AddonServer(("0.0.0.0", port), addon)
    print(f"catalog addon on :{port}", flush=True)
    print(f"  seerr: {base}", flush=True)
    print(f"  play base: {play_base or '(unset)'}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
