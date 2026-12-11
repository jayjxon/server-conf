#!/usr/bin/env python3
"""The library: one request tree, and every source behind it.

The stable surface is:

    GET  /api/health
    GET  /api/config
    GET  /api/selected
    GET  /api/variants/movie/<tmdb>
    GET  /api/variants/tv/<tmdb>/<season>/<episode>
    GET  /play/movie/<tmdb>[/<source>/<height>]
    GET  /play/tv/<tmdb>/<season>/<episode>[/<source>/<height>]
    GET  /p/<signed-token>
    POST /api/select

`/play` is content-keyed: it never names a source, and the providers (see
`providers/`) answer it in the order they are configured. A rendition the
player asks for by name (`/p/` for a playlist, its variants and segments) is
handed to the provider that signed the token, so adding a source never changes
a `.strm` file and never changes a URL the player has seen.

The proxy hides the upstream behind this service: a token carries the upstream
URL, the provider the bytes came from, and the Referer its CDN insists on.
Segments are fetched ahead of the player (see `Prefetch`), and the catalogue
(`/api/select`) writes `.strm` files that point back here.

Only the Python standard library is used; a provider may need `curl` or `node`.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlsplit
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape as xml_escape

import hls
from providers import (
    Cache,
    Media,
    NoSource,
    Playlist,
    ProviderError,
    Registry,
    Variant,
    https_context,
    looks_like_placeholder,
    safe_name,
)
from providers.cno import Press
from providers.kotoplay import KotoPlay
from providers.lemovie import LeMovie
# not asked (see build_registry), but their CLI flags still default from these
from providers.movy import Movy
from providers.vidsrc import VidSrc

DEFAULT_PORT = 8789
# the upstreams hand segments over unevenly (measured 0.9-25 s for the same
# file), which is longer than a player's buffer tolerates, so the next few
# segments are fetched while the current one plays
DEFAULT_PREFETCH_MB = 192
DEFAULT_PREFETCH_AHEAD = 6
DEFAULT_PREFETCH_WORKERS = 4
# 0 offers every rendition a source lists, so the player can pick and switch
# quality itself; set a number to trim the top of the ladder
DEFAULT_MAX_HEIGHT = 0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
# A player's caption lookup names the title by IMDb id, while every source
# resolves by TMDB; Stremio's catalogue answers one for the other without a key.
CINEMETA_URL = "https://v3-cinemeta.strem.io"
# ffmpeg (ffprobe is Lavf) sends `Range: bytes=0-` on every request, playlists
# included. That is "the whole document", and keeping it made each request miss
# the prefetch cache: a prefetched segment was only ever answered to a client
# that sent no Range at all, which no real player does (measured 2026-12-05).
OPEN_RANGE_RE = re.compile(r"^bytes=0-\s*$", re.I)


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _atomic_json(path: Path, payload) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    os.replace(temp, path)


class Prefetch:
    """Fetch upcoming segments before the client asks for them.

    The upstreams hand segments over unevenly — the same file has taken 0.9 s
    and 25 s — and a player stalls the moment a segment is late. Pulling the
    next few while the current one plays keeps that latency out of the
    playback path. Memory is bounded, and anything dropped simply falls back to
    the on-demand fetch in the request handler.
    """

    def __init__(self, budget_mb: int = DEFAULT_PREFETCH_MB,
                 ahead: int = DEFAULT_PREFETCH_AHEAD,
                 workers: int = DEFAULT_PREFETCH_WORKERS):
        self.budget = max(0, _int(budget_mb, DEFAULT_PREFETCH_MB)) * 1024 * 1024
        self.ahead = max(0, _int(ahead, DEFAULT_PREFETCH_AHEAD))
        self.lock = threading.Lock()
        self.cache = collections.OrderedDict()
        self.bytes = 0
        self.sessions = {}
        self.index = {}
        self.inflight = set()
        self.workers = max(1, _int(workers, DEFAULT_PREFETCH_WORKERS))
        self.pool = (
            ThreadPoolExecutor(max_workers=self.workers)
            if self.budget and self.ahead
            else None
        )
        self.fetched = 0
        self.served = 0

    @property
    def enabled(self) -> bool:
        return self.pool is not None

    def register(self, playlist: str, urls: list, fetch) -> None:
        """Remember a rendition's segment order so fetches can run ahead of it."""
        if not self.pool or not urls:
            return
        with self.lock:
            self.sessions[playlist] = (urls, fetch)
            for position, url in enumerate(urls):
                self.index[url] = (playlist, position)
            if len(self.sessions) > 256:
                oldest = next(iter(self.sessions))
                urls_old, _fetch = self.sessions.pop(oldest)
                for url in urls_old:
                    self.index.pop(url, None)
        self._warm(playlist, 0)

    def take(self, url: str):
        """Return a prefetched segment, or None when it has not arrived."""
        if not self.pool:
            return None
        with self.lock:
            body = self.cache.get(url)
            if body is None:
                return None
            self.cache.move_to_end(url)
            self.served += 1
        return body

    def advance(self, url: str) -> None:
        """Queue the window after the segment the client just asked for."""
        if not self.pool:
            return
        with self.lock:
            entry = self.index.get(url)
        if entry:
            self._warm(entry[0], entry[1] + 1)

    def stats(self) -> dict:
        with self.lock:
            return {
                "enabled": self.enabled,
                "ahead": self.ahead,
                "budget_mb": self.budget // (1024 * 1024),
                "cached_mb": round(self.bytes / (1024 * 1024), 1),
                "cached_segments": len(self.cache),
                "fetched": self.fetched,
                "served": self.served,
            }

    def _warm(self, playlist: str, first: int) -> None:
        with self.lock:
            entry = self.sessions.get(playlist)
            if not entry:
                return
            urls, fetch = entry
            todo = [
                url for url in urls[first:first + self.ahead]
                if url not in self.cache and url not in self.inflight
            ]
            self.inflight.update(todo)
        for url in todo:
            self.pool.submit(self._run, url, fetch)

    def _run(self, url: str, fetch) -> None:
        try:
            body = fetch(url)
        except Exception:  # a prefetch miss is never an error for the client
            body = b""
        with self.lock:
            self.inflight.discard(url)
            if not body or url in self.cache:
                return
            self.cache[url] = body
            self.bytes += len(body)
            self.fetched += 1
            while self.bytes > self.budget and self.cache:
                _old, dropped = self.cache.popitem(last=False)
                self.bytes -= len(dropped)


class LibraryWriter:
    """Writes catalogue entries into the request tree."""

    def __init__(self, media_root: Path, public_url: str, state_path: Path,
                 strm_url: str | None = None):
        self.root = Path(media_root).expanduser().resolve() / "requests"
        self.public_url = public_url.rstrip("/")
        self.strm_url = (strm_url or public_url).rstrip("/")
        self.state_path = Path(state_path)
        self.lock = threading.Lock()
        self.root.mkdir(parents=True, exist_ok=True)
        state = _read_json(self.state_path)
        self.state = state if isinstance(state, dict) else {}
        if not isinstance(self.state.get("selections"), dict):
            self.state["selections"] = {}

    def _save(self) -> None:
        _atomic_json(self.state_path, self.state)

    def _within_root(self, path: Path) -> bool:
        try:
            Path(path).resolve().relative_to(self.root)
            return True
        except (OSError, ValueError):
            return False

    def _write(self, path: Path, body) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        if isinstance(body, bytes):
            temp.write_bytes(body)
        else:
            temp.write_text(str(body), encoding="utf-8")
        os.replace(temp, path)

    def _cleanup(self, files, dirs) -> None:
        for name in files:
            path = Path(name)
            if self._within_root(path):
                try:
                    path.unlink()
                except OSError:
                    pass
        for name in sorted(dirs, key=len, reverse=True):
            path = Path(name)
            if not self._within_root(path):
                continue
            try:
                path.rmdir()
            except OSError:
                pass

    def _remove(self, selection: dict) -> None:
        self._cleanup(selection.get("files") or [], selection.get("dirs") or [])

    def _strm(self, path: Path, url: str) -> None:
        self._write(path, url.rstrip("/") + "\n")

    def rewrite_stream_urls(self, selections) -> int:
        """Repoint existing .strm files after a public URL/path change."""
        rewritten = 0
        for selection in selections:
            if not isinstance(selection, dict):
                continue
            media_type = str(selection.get("media_type") or "")
            tmdb_id = _int(selection.get("tmdb_id"))
            if media_type not in ("movie", "tv") or not tmdb_id:
                continue
            for name in selection.get("files") or []:
                path = Path(name)
                if path.suffix != ".strm" or not self._within_root(path):
                    continue
                if media_type == "movie":
                    url = f"{self.strm_url}/play/movie/{tmdb_id}"
                else:
                    match = re.search(r" - S(\d+)E(\d+) - ", path.name)
                    if not match:
                        continue
                    url = (
                        f"{self.strm_url}/play/tv/{tmdb_id}/"
                        f"{int(match.group(1))}/{int(match.group(2))}"
                    )
                try:
                    current = path.read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                if current != url:
                    self._strm(path, url)
                    rewritten += 1
        return rewritten

    def _tags(self, data: dict) -> str:
        output = []
        for key, value in data.items():
            if value is not None and value != "":
                output.append(f"  <{key}>{xml_escape(str(value))}</{key}>")
        return "\n".join(output)

    def _movie_nfo(self, title: str, year, tmdb_id: int) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<movie>\n"
            + self._tags(
                {
                    "title": title,
                    "year": year,
                    "tmdbid": tmdb_id,
                    "uniqueid": tmdb_id,
                }
            )
            + "\n</movie>\n"
        )

    def _show_nfo(self, title: str, year, tmdb_id: int) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<tvshow>\n"
            + self._tags({"title": title, "year": year, "tmdbid": tmdb_id})
            + "\n</tvshow>\n"
        )

    @staticmethod
    def _episode_nfo(title: str, season: int, episode: int) -> str:
        return (
            '<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n'
            "<episodedetails>\n"
            f"  <title>{xml_escape(title)}</title>\n"
            f"  <season>{int(season)}</season>\n"
            f"  <episode>{int(episode)}</episode>\n"
            "</episodedetails>\n"
        )

    @staticmethod
    def _validate(registry: Registry, media_type: str, tmdb_id: int,
                  seasons, counts, workers: int = None) -> None:
        """Refuse a selection the sources cannot play, before writing it.

        One coordinate costs a full upstream resolution — every mirror, a
        master and a probe segment — so a 20-episode season checked one after
        another took minutes. They are independent, so they are checked
        together; `map` keeps episode order, so the error a caller sees is
        still the first broken episode's. Nothing is written until all of them
        pass, which is also why a failure leaves no half-written tree.
        """
        targets = [Media("movie", tmdb_id)]
        if media_type == "tv":
            targets = []
            for season in seasons:
                count = counts.get(season)
                if not count:
                    raise ValueError(f"missing episodeCount for season {season}")
                targets.extend(
                    Media("series", tmdb_id, season, episode)
                    for episode in range(1, count + 1)
                )
        if workers is None:
            workers = _int(os.environ.get("PRESS_VALIDATE_WORKERS"), 4) or 4
        if len(targets) > 1:
            with ThreadPoolExecutor(max_workers=min(workers, len(targets))) as pool:
                list(pool.map(registry.open, targets, [None] * len(targets)))
            return
        for target in targets:
            registry.open(target, None)

    def write(self, fields: dict, registry: Registry) -> dict:
        media_type = fields["media_type"]
        tmdb_id = int(fields["tmdb_id"])
        title = str(fields["title"]).strip() or f"TMDB {tmdb_id}"
        year = _int(fields.get("year"))
        label = safe_name(title)
        if year:
            label = f"{label} ({year})"
        key = f"{media_type}:{tmdb_id}"
        seasons = sorted(
            {
                number
                for number in (_int(value) for value in fields.get("seasons") or [])
                if number is not None
            }
        )
        counts = {
            _int(name): _int(value)
            for name, value in (fields.get("season_counts") or {}).items()
            if _int(name) is not None and _int(value)
        }
        if media_type == "tv" and not seasons:
            raise ValueError("TV selection requires at least one season")
        self._validate(registry, media_type, tmdb_id, seasons, counts)

        with self.lock:
            old = self.state["selections"].get(key)
            if old:
                self._remove(old)
            files, dirs = [], set()
            try:
                if media_type == "movie":
                    folder = self.root / "Movies" / f"{label} [tmdbid-{tmdb_id}]"
                    dirs.add(str(folder))
                    strm = folder / f"{label}.strm"
                    nfo = folder / f"{label}.nfo"
                    self._strm(strm, f"{self.strm_url}/play/movie/{tmdb_id}")
                    self._write(nfo, self._movie_nfo(title, year, tmdb_id))
                    files.extend([str(strm), str(nfo)])
                else:
                    folder = self.root / "Shows" / f"{label} [tmdbid-{tmdb_id}]"
                    dirs.add(str(folder))
                    self._write(
                        folder / "tvshow.nfo", self._show_nfo(title, year, tmdb_id)
                    )
                    files.append(str(folder / "tvshow.nfo"))
                    for season in seasons:
                        count = counts[season]
                        season_dir = folder / f"Season {season:02d}"
                        dirs.add(str(season_dir))
                        for episode in range(1, count + 1):
                            stem = (
                                f"{safe_name(title)} - S{season:02d}E{episode:02d} - "
                                f"Episode {episode}"
                            )
                            strm = season_dir / f"{stem}.strm"
                            nfo = season_dir / f"{stem}.nfo"
                            self._strm(
                                strm,
                                f"{self.strm_url}/play/tv/{tmdb_id}/"
                                f"{season}/{episode}",
                            )
                            self._write(
                                nfo,
                                self._episode_nfo(
                                    f"Episode {episode}", season, episode
                                ),
                            )
                            files.extend([str(strm), str(nfo)])
            except Exception:
                self._cleanup(files, dirs)
                raise
            selection = {
                "id": f"{key}:{int(time.time())}",
                "kind": "library",
                "media_type": media_type,
                "tmdb_id": tmdb_id,
                "title": title,
                "year": year,
                "seasons": seasons,
                "files": files,
                "dirs": sorted(dirs, key=len),
                "created": time.time(),
                "updated": time.time(),
            }
            self.state["selections"][key] = selection
            self._save()
            return selection


class App:
    def __init__(self, registry: Registry, writer: LibraryWriter,
                 data_dir: Path, max_height: int = 0):
        self.registry = registry
        self.writer = writer
        self.max_height = int(max_height or 0)
        # which of a master's audio renditions a player is offered; `default`
        # keeps the provider's DEFAULT=YES track only, `all` keeps every
        # language at the cost of a playlist fetch each
        self.audio = (os.environ.get("PLAY_AUDIO") or "default").strip().lower()
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.signer = hls.Signer(self.data_dir / "proxy.secret")
        self.prefetch = Prefetch(
            budget_mb=_int(os.environ.get("PRESS_PREFETCH_MB"), DEFAULT_PREFETCH_MB),
            ahead=_int(os.environ.get("PRESS_PREFETCH_AHEAD"), DEFAULT_PREFETCH_AHEAD),
            workers=_int(
                os.environ.get("PRESS_PREFETCH_WORKERS"), DEFAULT_PREFETCH_WORKERS
            ),
        )
        self._resolve_lock = threading.Lock()
        self._resolve_cache = {}
        # Three viewers share one process, so a resolved playlist is worth
        # keeping far longer than one session: a hit costs a dict lookup where
        # a miss walks every mirror and downloads a probe segment. A miss is
        # kept shorter, because a source that was missing a title may be fixed
        # upstream.
        self._resolve_ttl = float(os.environ.get("PRESS_RESOLVE_TTL", "1800"))
        self._resolve_miss_ttl = float(
            os.environ.get("PRESS_RESOLVE_MISS_TTL", "120")
        )
        # A variant list only describes a title — a ladder, a codec —
        # and Remux asks for it again every 300 s. Re-resolving here would
        # re-walk and re-probe the upstream for the same numbers, so keep it
        # for hours; PRESS_VARIANT_TTL shortens it if a source starts changing.
        self._variant_cache = Cache(
            float(os.environ.get("PRESS_VARIANT_TTL", "21600"))
        )
        # an IMDb-to-TMDB mapping never changes, so the first lookup is kept
        self._imdb_cache = Cache(
            float(os.environ.get("PRESS_IMDB_TTL", "21600")), size=4096
        )
        # A rendition's media playlist is one hop in every play, and a source
        # that lists a whole title in one document makes it a big request:
        # LE-Embed's is 1.28 MB and took 0.92 s to fetch and rewrite (measured
        # 2026-12-05), against 0.05 s for each of its segments. Remux probes a
        # rendition and the client then fetches the same one to start, so it
        # was paid twice per play. The tokens carry no expiry and these
        # playlists are VOD, so the rewritten body is kept for a couple of
        # minutes (bounded, because one entry can be over a megabyte).
        self.playlists = Cache(
            float(os.environ.get("PLAY_PLAYLIST_TTL", "120")),
            size=_int(os.environ.get("PLAY_PLAYLIST_SIZE"), 32) or 32,
        )
        self.verbose = False
        rewritten = self.writer.rewrite_stream_urls(
            self.writer.state["selections"].values()
        )
        if rewritten:
            self.log(f"rewrote {rewritten} .strm URLs to {self.writer.strm_url}")

    def log(self, message: str) -> None:
        log(message)

    # -- selection ---------------------------------------------------------

    def select(self, payload: dict) -> dict:
        media_type = str(payload.get("media_type") or "").strip().lower()
        if media_type not in ("movie", "tv"):
            raise ValueError("media_type must be movie or tv")
        tmdb_id = _int(payload.get("tmdb_id"))
        if not tmdb_id:
            raise ValueError("tmdb_id is required")
        title = str(payload.get("title") or "").strip()
        if not title:
            raise ValueError("title is required")
        fields = {
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "title": title,
            "year": _int(payload.get("year")),
            "seasons": payload.get("seasons") or [],
            "season_counts": payload.get("season_counts") or {},
        }
        return self.writer.write(fields, self.registry)

    # -- resolution --------------------------------------------------------

    def _remember(self, key, stamp: float, value) -> None:
        with self._resolve_lock:
            self._resolve_cache[key] = (stamp, value)
            if len(self._resolve_cache) > 1024:
                ttl = max(self._resolve_ttl, self._resolve_miss_ttl)
                self._resolve_cache = {
                    entry: cached
                    for entry, cached in self._resolve_cache.items()
                    if stamp - cached[0] < ttl
                }

    def resolve(self, media: Media, variant: Variant | None = None) -> Playlist:
        key = (
            media.kind, media.tmdb, media.season, media.episode,
            variant.source if variant else None,
            variant.height if variant else 0,
        )
        now = time.time()
        with self._resolve_lock:
            cached = self._resolve_cache.get(key)
            if cached:
                stamp, value = cached
                ttl = (
                    self._resolve_miss_ttl
                    if isinstance(value, Exception)
                    else self._resolve_ttl
                )
                if now - stamp < ttl:
                    if isinstance(value, Exception):
                        raise value
                    return value
        try:
            playlist = self.registry.open(media, variant)
        except (NoSource, ProviderError) as exc:
            self._remember(key, now, exc)
            raise
        self._remember(key, now, playlist)
        return playlist

    def forget(self, coordinate) -> int:
        """Drop everything cached for a coordinate whose media went bad.

        A placeholder image or a dead segment means the resolved master is
        useless, and keeping it hands the same source to the next request for
        the whole `PRESS_RESOLVE_TTL`. The providers' own resolution caches go
        too, or the next play picks the same mirror again.
        """
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) != 4:
            return 0
        media_type, tmdb_id, season, episode = coordinate
        tmdb = _int(tmdb_id)
        if not tmdb:
            return 0
        season, episode = _int(season), _int(episode)
        kind = "series" if media_type in ("tv", "series") else "movie"
        dropped = 0
        with self._resolve_lock:
            for key in list(self._resolve_cache):
                if key[:4] == (kind, tmdb, season, episode):
                    self._resolve_cache.pop(key, None)
                    dropped += 1
        dropped += self._variant_cache.drop(
            lambda key: key == ("variants", kind, tmdb, season, episode)
        )
        for provider in self.registry.providers:
            dropped += provider.forget(
                "tv" if kind == "series" else "movie", tmdb, season, episode
            )
        if dropped:
            self.log(
                f"forgot {kind} {tmdb}"
                + (f"/{season}/{episode}" if season is not None else "")
                + f": {dropped} cached answer(s) dropped"
            )
        return dropped

    def variants(self, media_type: str, tmdb_id: int, season=None,
                 episode=None) -> list:
        """The source and qualities behind the gateway's stream.

        Resolved through the same providers a play goes through, so the list can
        never disagree with what actually plays: one entry per rendition, with
        the codec and the audio track a source can name.
        """
        media = Media(
            kind="series" if media_type == "tv" else "movie",
            tmdb=int(tmdb_id),
            season=_int(season),
            episode=_int(episode),
        )
        key = ("variants", media.kind, media.tmdb, media.season, media.episode)
        cached = self._variant_cache.get(key)
        if cached is not None:
            return cached
        started = time.monotonic()
        found = [variant.as_dict() for variant in self.registry.variants(media)]
        self.log(
            f"variants: {media.media_type} {media.tmdb} -> "
            + ", ".join(
                f"{item['height']}p {item['label']}" if item["height"] else
                f"auto {item['label']}"
                + (f" {item['lang']}" if item["lang"] else "")
                for item in found
            )
            + f" ({time.monotonic() - started:.2f}s)"
        )
        if any(provider.degraded(started) for provider in self.registry.providers):
            # A rate limit or a timeout is not this coordinate's answer: the
            # list it produced is short a rendition, and caching it hid that
            # source from every client until the TTL ran out (six hours for a
            # KotoPlay 429). The next request asks again instead.
            self.log(
                f"variants: {media.media_type} {media.tmdb} not cached, "
                "a source lost a rendition transiently"
            )
        else:
            self._variant_cache.set(key, found)
        return found

    def clear_cache(self) -> int:
        with self._resolve_lock:
            self._resolve_cache.clear()
        return self._variant_cache.clear()

    # -- playback ----------------------------------------------------------

    def manifest(self, media_type: str, tmdb_id: int, season=None, episode=None,
                 only_source=None, pin_height=None, lang: str = "") -> str:
        media = Media(
            kind="series" if media_type == "tv" else "movie",
            tmdb=int(tmdb_id),
            season=_int(season),
            episode=_int(episode),
        )
        variant = None
        if only_source or pin_height or lang:
            variant = Variant(
                source=only_source or "",
                label=only_source or "",
                height=int(pin_height or 0),
                lang=lang,
            )
        playlist = self.resolve(media, variant)
        if not playlist.text.lstrip().startswith("#EXTM3U"):
            raise ProviderError(f"not an HLS playlist: {playlist.base}")
        text = playlist.text
        if playlist.height or pin_height:
            # one entry in the player's version list is one rendition, so hand
            # back a master holding just that rung
            text = hls.pin_variant(text, int(pin_height or playlist.height))
        return self.rewrite_manifest(
            text,
            playlist.base,
            playlist.referer,
            playlist.provider,
            playlist.transport,
            register=playlist.base,
            coordinate=(media_type, int(tmdb_id), season, episode),
        )

    def _tmdb_for(self, imdb: str, kind: str):
        """The TMDB coordinate an IMDb id stands for (``None`` when unknown).

        A caption lookup arrives with an IMDb id alone and every stream source
        resolves by TMDB, so the same id has to be mapped before a source's own
        tracks can be offered at all. Stremio's catalogue carries both ids and
        needs no key; a failure is remembered so a dead lookup is not repeated
        for every title.
        """
        key = (imdb, kind)
        cached = self._imdb_cache.get(key)
        if cached is not None:
            return cached or None
        media = "series" if kind == "series" else "movie"
        url = f"{CINEMETA_URL}/meta/{media}/{imdb}.json"
        try:
            request = Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            )
            # this chain carries no Authority Key Identifier, like every
            # source's (see `https_context`)
            with urlopen(request, timeout=8, context=https_context()) as response:
                payload = json.loads(response.read() or b"{}")
        except (HTTPError, URLError, OSError, ValueError) as exc:
            self.log(f"imdb {imdb}: no TMDB mapping ({type(exc).__name__}: {exc})")
            self._imdb_cache.set(key, 0)
            return None
        meta = payload.get("meta") if isinstance(payload, dict) else None
        tmdb = _int((meta or {}).get("moviedb_id"))
        self._imdb_cache.set(key, tmdb or 0)
        return tmdb or None

    def subtitles(self, imdb: str, season=None, episode=None) -> list:
        """Every caption track the sources can name for an IMDb id.

        A player's own subtitle lookup arrives with an IMDb id alone: it is
        mapped to TMDB first, and each source is then asked for its own tracks
        at that coordinate. Those are the files cut for the encode that is
        playing — KotoPlay's next to every episode, CNO's beside each stream,
        LE-Embed's in its own master — while a track searched for by
        title was cut for another release and sits tens of seconds off. They are
        handed over as proxied URLs signed with the referer their CDN demands.

        The sources are asked together: this sits in front of a player's
        subtitle menu, and one slow source must not delay the others' answer.

        A track is only ever timed to the encode it was cut for, so a source
        that knows its files belong to a different rendition than the one this
        title plays marks them `prefer: false` and they are listed last.
        """
        if not imdb:
            return []
        kind = "series" if season is not None else "movie"
        # sources that index by IMDb answer without the mapping, so a lookup
        # that fails only costs the ones that resolve by TMDB
        tmdb = self._tmdb_for(imdb, kind)
        providers = [p for p in self.registry.providers if kind in p.kinds]

        def collect(provider) -> list:
            try:
                return list(provider.subtitles(imdb, season, episode, tmdb=tmdb))
            except Exception as exc:  # one source being down is not the whole
                self.log(
                    f"subtitles: {provider.name} failed for {imdb}: "
                    f"{type(exc).__name__}: {exc}"
                )
                return []

        if len(providers) > 1:
            with ThreadPoolExecutor(max_workers=len(providers)) as pool:
                batches = list(pool.map(collect, providers))
        else:
            batches = [collect(provider) for provider in providers]
        found = []
        for order, (provider, tracks) in enumerate(zip(providers, batches)):
            for track in tracks:
                url = track.get("url") or ""
                if not url:
                    continue
                referer = track.get("referer") or ""
                payload = {"u": url, "p": provider.name, "r": referer}
                payload.update(provider.token(url, referer, ""))
                extra = track.get("extra")
                if isinstance(extra, dict) and extra:
                    # what this source's fetch needs on top of the URL: a
                    # fragment's byte range, or a caption file to convert
                    merged = dict(payload.get("h") or {})
                    merged.update(extra)
                    payload["h"] = merged
                found.append(
                    (
                        0 if track.get("prefer", True) else 1,
                        order,
                        {
                            "lang": track.get("lang") or "",
                            "label": track.get("label") or "",
                            # which source cut this track; a player shows it so
                            # two sources' English entries can be told apart
                            "source": track.get("source") or provider.label,
                            "url": (
                                f"{self.writer.public_url}/p/"
                                f"{self.signer.dumps(payload)}.vtt"
                            ),
                        },
                    )
                )
        # A source can say its own tracks are timed to a different encode than
        # the one this title plays (`prefer` false); those still belong in the
        # list, just after the ones that may match.
        found.sort(key=lambda item: (item[0], item[1]))
        return [entry for _prefer, _order, entry in found]

    def rendition_body(self, url: str, referer: str, provider_name: str,
                       transport: str = "", coordinate=None,
                       subtitle: bool = False, extra=None) -> tuple:
        """One rendition playlist, rewritten, and reused for a short while.

        The same rendition is asked for twice within seconds — Remux probes it
        before it offers the source, then the client fetches it to start — and
        a source can make that request expensive: LE-Embed's media playlist is
        1.28 MB of segment entries (0.92 s through the proxy, 2026-12-05)
        while each of its segments answers in 0.05 s. Rewriting it is
        deterministic, its tokens never expire, and the sources are VOD, so
        the body is cached rather than downloaded and re-signed per request.

        Returns `(body, is_playlist)`: a caption track the player fetches by
        token is not a playlist and is passed through unrewritten.
        """
        # a caption token can carry its own byte range, so the token's extra
        # fields are part of what makes the body distinct
        frozen = tuple(
            sorted((str(key), str(value)) for key, value in (extra or {}).items())
        )
        key = (url, bool(subtitle), frozen)
        cached = self.playlists.get(key)
        if cached is not None:
            self.log(f"playlist: {provider_name} cached ({len(cached)} B)")
            return cached, True
        provider = self.registry.get(provider_name)
        if provider is None:
            raise ProviderError(f"no provider named {provider_name!r}")
        text = provider.fetch_text(url, referer, transport, extra)
        if not text.lstrip().startswith("#EXTM3U"):
            return text.encode("utf-8"), False
        body = self.rewrite_manifest(
            text, url, referer, provider_name, transport,
            coordinate=coordinate, subtitle=subtitle,
        ).encode("utf-8")
        if "#EXT-X-STREAM-INF" not in text:
            # a master is already the gateway's cached answer; a media
            # playlist is the one that carries a source's whole segment list
            self.playlists.set(key, body)
        return body, True

    def rewrite_manifest(self, text: str, base_url: str, referer: str,
                         provider_name: str, transport: str = "",
                         register: str = "", coordinate=None,
                         subtitle: bool = False) -> str:
        """Point every URI back here, signed for the provider that served it.

        `coordinate` travels in each token so a segment request can say which
        title it belongs to; when its media turns out to be a placeholder, the
        resolution cached for that coordinate is what has to go.

        `subtitle` says this playlist is a rendition of the master's
        `TYPE=SUBTITLES` group, whose segments are WEBVTT rather than media: a
        segment URL ending `.ts` makes ffmpeg refuse the playlist outright
        (`detected format webvtt ... mismatches allowed extensions`), which
        failed LE-Embed's whole master and cost every probe ~12 s.
        """
        provider = self.registry.get(provider_name)
        if provider is None:
            raise ProviderError(f"no provider named {provider_name!r}")
        segments = []

        def token_for(url: str, _suffix: str) -> str:
            payload = {"u": url, "p": provider_name, "r": referer}
            payload.update(provider.token(url, referer, transport))
            if coordinate:
                payload["k"] = list(coordinate)
            return self.signer.dumps(payload)

        rewritten = hls.rewrite_manifest(
            text,
            base_url,
            public_url=self.writer.public_url,
            signer=self.signer,
            token_for=token_for,
            cap=lambda lines: hls.cap_master(lines, self.max_height),
            audio=self.audio,
            on_segment=segments.append,
            normalize=provider.normalize,
            segment_suffix=(lambda _text: ".vtt") if subtitle else None,
        )
        if segments:
            # start pulling the first segments now, so the player's opening
            # requests are answered from memory instead of a slow upstream
            self.prefetch.register(
                register or base_url,
                segments,
                lambda url: provider.fetch(url, referer, transport),
            )
        return rewritten

    # -- reporting ---------------------------------------------------------

    def config(self) -> dict:
        return {
            "sources": list(self.registry.stats().keys()),
            "providers": self.registry.stats(),
            "max_height": self.max_height or "unlimited",
            "audio": self.audio,
            "adaptive": True,
            "prefetch": self.prefetch.stats(),
            "public_url": self.writer.public_url,
            "media_root": str(self.writer.root),
            "selection_count": len(self.writer.state["selections"]),
        }


class AppServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, app: App):
        self.app = app
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        self.app.log(
            f"request from {client_address[0]} failed: {type(exc).__name__}: {exc}"
        )


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Library/1.0"
    # a player keeps connections open; without a timeout an abandoned one
    # holds its thread for the life of the process
    timeout = 65

    def log_message(self, fmt, *args):
        if getattr(self.server.app, "verbose", False):
            super().log_message(fmt, *args)

    def _send_bytes(self, status: int, body: bytes, content_type: str,
                    head_only: bool = False, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        try:
            self.end_headers()
            if not head_only:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            head_only=(self.command == "HEAD"),
        )

    def _error(self, status: int, message: str) -> None:
        self._json(status, {"error": message})

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as exc:
            raise ValueError("invalid Content-Length") from exc
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise ValueError("request body is too large")
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("body must be JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("body must be a JSON object")
        return payload

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def _handle(self):
        app = self.server.app
        try:
            parsed = urlsplit(self.path)
            path = unquote(parsed.path)
            if self.command in ("GET", "HEAD"):
                if path == "/api/health":
                    return self._json(200, {"ok": True})
                if path == "/api/config":
                    return self._json(200, app.config())
                if path == "/api/selected":
                    return self._json(
                        200,
                        {"selections": list(app.writer.state["selections"].values())},
                    )
                if path.startswith("/api/variants/"):
                    return self._variants(path)
                if path == "/api/subtitles":
                    params = {
                        key: values[0]
                        for key, values in parse_qs(parsed.query).items()
                    }
                    return self._json(
                        200,
                        {"subtitles": app.subtitles(
                            params.get("imdb") or "",
                            _int(params.get("season")),
                            _int(params.get("episode")),
                        )},
                    )
                if path.startswith("/play/"):
                    return self._play(path, parsed.query)
                if path.startswith("/p/"):
                    return self._proxy(path[3:])
            if self.command == "POST" and path == "/api/select":
                return self._json(
                    200, {"selection": app.select(self._body())}
                )
            return self._error(404, "not found")
        except NoSource as exc:
            app.log(f"no source for {self.path}: {exc}")
            self._error(404, str(exc))
        except ValueError as exc:
            self._error(400, str(exc))
        except (ProviderError, OSError) as exc:
            app.log(f"request failed: {exc}")
            self._error(502, str(exc))
        except Exception as exc:  # pragma: no cover
            app.log(f"unhandled request error: {type(exc).__name__}: {exc}")
            try:
                self._error(500, "internal server error")
            except Exception:
                pass

    def _variants(self, path: str):
        app = self.server.app
        parts = [part for part in path.split("/") if part]
        if len(parts) == 4 and parts[2] == "movie":
            media_type, tmdb_id = "movie", _int(parts[3])
            season = episode = None
        elif len(parts) == 6 and parts[2] == "tv":
            media_type, tmdb_id = "tv", _int(parts[3])
            season, episode = _int(parts[4]), _int(parts[5])
        else:
            return self._error(
                400,
                "expected /api/variants/movie/<tmdb> or "
                "/api/variants/tv/<tmdb>/<season>/<episode>",
            )
        if not tmdb_id or (
            media_type == "tv" and (season is None or episode is None)
        ):
            return self._error(400, "invalid playback coordinates")
        return self._json(
            200, {"variants": app.variants(media_type, tmdb_id, season, episode)}
        )

    def _play(self, path: str, query: str = ""):
        app = self.server.app
        params = {
            key: values[0] for key, values in parse_qs(query).items()
        }
        parts = [part for part in path.split("/") if part]
        if len(parts) >= 3 and parts[1] == "movie":
            media_type, tmdb_id = "movie", _int(parts[2])
            season = episode = None
            rest = parts[3:]
        elif len(parts) >= 5 and parts[1] == "tv":
            media_type, tmdb_id = "tv", _int(parts[2])
            season, episode = _int(parts[3]), _int(parts[4])
            rest = parts[5:]
        else:
            return self._error(
                400,
                "expected /play/movie/<tmdb> or "
                "/play/tv/<tmdb>/<season>/<episode>",
            )
        if not tmdb_id or (
            media_type == "tv" and (season is None or episode is None)
        ):
            return self._error(400, "invalid playback coordinates")
        if rest:
            # a version entry carries its source and quality in the path, not
            # the query: remux keys plain-HTTP streams by the URL with the
            # query stripped, so query-only versions collapse into one
            if len(rest) not in (2, 3):
                return self._error(
                    400, "expected /play/.../<source>/<height>[/<lang>]"
                )
            params.setdefault("source", rest[0])
            params.setdefault("height", rest[1])
            if len(rest) == 3:
                params.setdefault("lang", rest[2])
        only_source = params.get("source") or None
        if only_source == "auto":
            only_source = None
        started = time.monotonic()
        text = app.manifest(
            media_type,
            tmdb_id,
            season=season,
            episode=episode,
            only_source=only_source,
            pin_height=_int(params.get("height")) or None,
            lang=params.get("lang") or "",
        )
        elapsed = time.monotonic() - started
        if elapsed >= 1.0:
            # the master is one hop in a client's play; a slow one here is the
            # difference between a menu and a static screen
            app.log(f"play: {path} resolved in {elapsed:.2f}s")
        self._send_bytes(
            200,
            text.encode("utf-8"),
            "application/vnd.apple.mpegurl",
            head_only=(self.command == "HEAD"),
            cache="no-cache",
        )

    def _proxy(self, token: str):
        app = self.server.app
        raw_path = urlsplit(self.path).path
        # everything except a playlist or a caption track is bytes. An HLS
        # #EXT-X-MAP init section is proxied as `.mp4` and is as binary as a
        # segment; sent through fetch_text it reached the CDN on the text path,
        # which drops the transport and referer the token carries, so the CDN
        # answered 403 and every probe of a CNO title failed
        binary = not raw_path.endswith((".m3u8", ".vtt"))
        content_type = (
            "video/mp2t" if raw_path.endswith(".ts")
            else "video/mp4" if raw_path.endswith((".m4s", ".mp4"))
            else "application/octet-stream"
        )
        clean = re.sub(r"\.(?:m3u8|ts|m4s|mp4|vtt|key)$", "", token)
        try:
            payload = app.signer.loads(clean)
        except ValueError as exc:
            return self._error(400, str(exc))
        provider = app.registry.get(payload.get("p") or "")
        if provider is None:
            return self._error(400, "unknown source")
        url = payload["u"]
        referer = payload.get("r") or ""
        transport = payload.get("x") or ""
        extra = payload.get("h") if isinstance(payload.get("h"), dict) else {}
        coordinate = payload.get("k")
        byte_range = self.headers.get("Range") or ""
        if OPEN_RANGE_RE.match(byte_range):
            # the client asked for the whole body, which is what the prefetch
            # has and what a plain fetch returns: no need to bypass either
            byte_range = ""
        head_only = self.command == "HEAD"
        started = time.monotonic()
        if binary:
            if not byte_range:
                cached = app.prefetch.take(url)
                if cached is not None:
                    app.prefetch.advance(url)
                    return self._send_bytes(
                        200, cached, content_type,
                        head_only=head_only,
                        cache="public, max-age=3600",
                    )
                app.prefetch.advance(url)
            try:
                body = provider.fetch(url, referer, transport, extra, byte_range)
            except ProviderError as exc:
                # without this line a 403 from a CDN is only visible as a 502
                # body, and a failed probe looks like a source that is down
                app.log(
                    f"proxy: {provider.name} {type(exc).__name__} in "
                    f"{time.monotonic() - started:.2f}s for {url}: {exc}"
                )
                # the media this resolution stands for is not there, so do not
                # keep handing the same master out for the next half hour
                app.forget(coordinate)
                return self._error(502, str(exc))
            if raw_path.endswith((".ts", ".m4s")) and looks_like_placeholder(body):
                # the upstream answered the segment with its padded 1x1 image:
                # playing it is impossible, and Remux probes a source before it
                # offers it, so this must fail as media, not as 2 KB of image
                app.log(
                    f"proxy: {provider.name} served a placeholder for a "
                    f"segment ({len(body)} B), not video"
                )
                app.forget(coordinate)
                return self._error(
                    404, "the upstream served a placeholder image, not video"
                )
            return self._send_bytes(
                200, body, content_type, head_only=head_only
            )
        try:
            # a rendition the player asked for by name: rewrite it too, so its
            # segments keep the same source and headers. `subtitle` says this
            # rendition was asked for by its `.vtt` name, so its segments are
            # captions as well. The body is cached: the probe and the player
            # ask for the same one seconds apart.
            body, is_playlist = app.rendition_body(
                url, referer, provider.name, transport,
                coordinate=coordinate,
                subtitle=raw_path.endswith(".vtt"),
                extra=extra,
            )
        except ProviderError as exc:
            app.log(
                f"proxy: {provider.name} playlist failed in "
                f"{time.monotonic() - started:.2f}s for {url}: {exc}"
            )
            return self._error(502, str(exc))
        app.log(
            f"proxy: {provider.name} playlist in "
            f"{time.monotonic() - started:.2f}s ({len(body)} B)"
        )
        if is_playlist:
            return self._send_bytes(
                200,
                body,
                "application/vnd.apple.mpegurl",
                head_only=head_only,
                cache="no-cache",
            )
        return self._send_bytes(
            200,
            body,
            # a caption track the player fetches itself, by token
            "text/vtt; charset=utf-8" if raw_path.endswith(".vtt")
            else "text/plain; charset=utf-8",
            head_only=head_only,
        )


def _env(*names, default=None):
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Resolve the catalogue's sources into the request library."
    )
    parser.add_argument(
        "--media-dir",
        default=_env("PRESS_MEDIA_DIR", default="./press-media"),
    )
    parser.add_argument("--public-url", default=_env("PRESS_PUBLIC_URL"))
    parser.add_argument(
        "--data-dir",
        default=_env("PRESS_DATA_DIR", default="./press-data"),
    )
    parser.add_argument("--strm-url", default=_env("PRESS_STRM_PUBLIC_URL"))
    parser.add_argument(
        "--api-base",
        default=_env("PRESS_API_BASE", default=Press.api_base),
    )
    parser.add_argument(
        "--site-url",
        default=_env("PRESS_SITE_URL", default=Press.site_url),
    )
    parser.add_argument(
        "--player-key",
        default=_env("PRESS_PLAYER_KEY", default=Press.player_key),
    )
    parser.add_argument(
        "--sources", default=_env("PRESS_SOURCES", default="")
    )
    parser.add_argument(
        "--cno-base",
        default=_env("PRESS_CNO_BASE", default=Press.cno_base),
    )
    parser.add_argument(
        "--cno-media-base",
        default=_env("PRESS_CNO_MEDIA_BASE", default=Press.cno_media_base),
    )
    parser.add_argument(
        "--vidsrc-base",
        default=_env("VIDSRC_BASE", default=VidSrc.base),
    )
    parser.add_argument(
        "--lemovie-base",
        default=_env("LEMOVIE_BASE", default=LeMovie.base),
    )
    parser.add_argument(
        "--movy-api",
        default=_env("MOVY_API", default=Movy.api),
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=int(_env("PRESS_MAX_HEIGHT", default=DEFAULT_MAX_HEIGHT)),
    )
    parser.add_argument(
        "--koto-base", default=_env("KOTO_BASE", default=KotoPlay.base)
    )
    parser.add_argument(
        "--koto-lang", default=_env("ANIME_LANG", default=KotoPlay.lang)
    )
    parser.add_argument(
        "--anime-catalog-base", default=_env("ANIME_CATALOG_BASE")
    )
    parser.add_argument(
        "--anime-data-dir", default=_env("ANIME_DATA_DIR")
    )
    parser.add_argument(
        "--anime-lists-url", default=_env("ANIME_LISTS_URL")
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def build_registry(args, data_dir: Path) -> Registry:
    """The sources to ask, in order: press mirrors, KotoPlay.

    A source that cannot be built at all (a missing KotoPlay catalogue origin,
    say) is skipped rather than failing the service: the others still have to
    answer, and the reason is reported through `/api/config`.
    """
    log_fn = log
    sources = []
    try:
        press = Press(
            api_base=args.api_base,
            site_url=args.site_url,
            player_key=args.player_key,
            sources=args.sources,
            max_height=args.max_height,
            cno_base=args.cno_base,
            cno_media_base=args.cno_media_base,
            timeout=args.timeout,
        )
        sources.append(press)
        if press.cno_base:
            # CNO's playlists need a gate token, and minting it costs ~0.3 s:
            # do it at boot instead of on the first play after a restart
            threading.Thread(
                target=press.warm, name="cno-gate", daemon=True
            ).start()
    except Exception as exc:
        log_fn(f"press unavailable: {type(exc).__name__}: {exc}")
    # LE-Embed, Movy and VidSrc are not asked. Movy and VidSrc, measured
    # 2026-12-04 over eight titles: movy's /seed answered 403 every time and
    # every VidSrc title came back captcha-gated, so both offered nothing
    # while vidsrc still cost ~0.4 s of every listing. LE-Embed, measured
    # 2026-12-11 on Arcane S1E2: segments.lemovie.site serves a 2963-byte PNG
    # placeholder instead of scattered segments (video #2 — ffmpeg remuxing
    # dies there at 20s with no audio — and ~12% of sampled audio segments),
    # deterministically, including direct upstream fetches; the labelled
    # 4.5 Mbps variant is ~780 kb/s of actual video. Their modules and tests
    # stay; the adapters are only left out of the registry until those
    # endpoints answer from this host again.
    if args.anime_catalog_base:
        try:
            kotoplay = KotoPlay(
                Path(args.anime_data_dir or data_dir / "anime"),
                base=args.koto_base,
                lists_url=args.anime_lists_url or "https://raw.githubusercontent.com/Fribb/anime-lists/master/anime-list-full.json",
                lang=args.koto_lang,
                log=log_fn,
            )
            kotoplay.start()
            sources.append(kotoplay)
        except Exception as exc:
            log_fn(f"kotoplay unavailable: {type(exc).__name__}: {exc}")
    return Registry(sources, log=log_fn)


def main(argv=None) -> int:
    args = parse_args(argv)
    data_dir = Path(args.data_dir).expanduser().resolve()
    public_host = (
        "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    )
    public_url = (
        args.public_url or f"http://{public_host}:{args.port}"
    ).rstrip("/")
    registry = build_registry(args, data_dir)
    if not registry.providers:
        print("error: no source could be built", file=sys.stderr)
        return 2
    writer = LibraryWriter(
        Path(args.media_dir),
        public_url,
        data_dir / "state.json",
        strm_url=args.strm_url or public_url,
    )
    app = App(registry, writer, data_dir, max_height=args.max_height)
    app.verbose = args.verbose
    server = AppServer((args.host, args.port), app)
    print(f"library on http://{public_host}:{args.port}")
    print(f"  sources:   {', '.join(registry.stats().keys())}")
    print(f"  max height: {app.max_height or 'unlimited'}")
    print(f"  media:     {writer.root}")
    print(f"  public:    {public_url}")
    if "127.0.0.1" in public_url or "localhost" in public_url:
        print(
            "  warning: players cannot reach a loopback public_url; set "
            "PRESS_PUBLIC_URL to a reachable host.",
            file=sys.stderr,
        )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
