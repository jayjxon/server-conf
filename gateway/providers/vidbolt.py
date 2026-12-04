#!/usr/bin/env python3
"""VidBolt — the HLS server behind Reelix's watch page.

Reelix (`reelix.ac`) is a TMDB catalogue with no media of its own: `/watch/movie/<tmdb>`
and `/watch/tv/<tmdb>/<s>/<e>` pick one of a few public players and iframe it.
VidBolt (`vidbolt.xyz`) is the one with an API worth adapting, because it
answers one JSON call per coordinate:

    GET /api/resolve?type=movie&id=<tmdb>&hevc=1
    GET /api/resolve?type=tv&id=<tmdb>&season=<s>&episode=<e>&hevc=1

    {"stream": {"server": "orion",
                "sources": [{"url": "https://.../index.m3u8", "kind": "hls",
                             "quality": "1080p", "master": "#EXTM3U\\n..."}],
                "freshUntil": 1796445358830}}

Three things about it are worth knowing before changing this:

* The endpoint is behind Cloudflare's WAF and refuses a request that does not
  look like the embed page's own fetch. It wants a `Referer` naming that page
  plus `Sec-Fetch-Site`/`Mode`/`Dest`; without them it answers the "Attention
  Required" page with a 403 instead of JSON, which reads like the source being
  down.
* The master's names are decoys. The 1080p rung is `tiles.m3u8` and its
  segments are `tiles/00000.png`; a TV episode's are `tiles_720p/00000.jpg`.
  Every one of them is real MPEG-TS served as `video/mp2t`, so the ladder is
  passed through exactly as published and nothing is renamed here.
* `prefer=<server>` picks one of the six backends. The default (orion) answers
  with HLS; some of the others hand out a plain MP4, which a playlist-only
  gateway cannot offer, so the walk asks the next one only when it has to.

The CDN needs no Referer and no key on a rendition or a segment: the `api_key`
on a movie's master URL is not required for its child requests, which is why
the proxy token here carries nothing beyond the URL.

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

from providers import (
    Cache,
    Media,
    NoSource,
    Playlist,
    Provider,
    ProviderError,
    Variant,
    allowed_url,
    https_context,
    join_webvtt,
    language_code,
    playlist_rungs,
    playlist_seconds,
    playlist_segments,
    subtitle_groups,
    tier_height,
)

# a caption track is the same file for the whole title, so it is kept
SUB_TTL = 3600.0
DEFAULT_BASE = "https://vidbolt.xyz"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
# The embed page's own server menu. `orion` is the default and the one that
# answers with HLS; the rest are only asked when it has nothing to offer.
SERVER_ORDER = ("orion", "callisto", "luna", "quantum", "vega", "dracula")
# the resolution is good for as long as the API says (`freshUntil`), and at
# most this long: a signed CDN URL does go stale, and a play that fails for a
# stale one would offer nothing until the TTL ran out
DEFAULT_TTL = 1800.0
# a master's URIs are relative and the key rides on the master's own query; a
# `urljoin` drops it, and the CDN then answers 403 for the rendition
URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


class VidBolt(Provider):
    """The HLS source Reelix's watch page plays through."""

    name = "vidbolt"
    label = "VidBolt"
    base = DEFAULT_BASE

    def __init__(self, base: str = DEFAULT_BASE, timeout: float = 20.0):
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.timeout = float(timeout)
        self.ttl = _float_env("VIDBOLT_TTL", DEFAULT_TTL)
        # this host and both of its CDNs serve a chain with no Authority Key
        # Identifier (see `https_context`)
        self._context = https_context()
        # a coordinate costs one API call and, once, one rendition playlist to
        # learn the runtime; `/api/variants` asks and so does the play
        self._cache = Cache(self.ttl, size=1024)
        self._subtitles = Cache(SUB_TTL, size=256)
        self._last_server = ""
        self._last_error = ""

    # -- the embed page ----------------------------------------------------

    def _page(self, media_type: str, tmdb_id: int, season=None, episode=None) -> str:
        """The embed URL whose Referer the API accepts."""
        if media_type == "movie":
            return f"{self.base}/embed/movie/{int(tmdb_id)}"
        if season is None or episode is None:
            raise NoSource("season and episode are required for TV")
        return f"{self.base}/embed/tv/{int(tmdb_id)}/{int(season)}/{int(episode)}"

    def _api_url(self, media_type: str, tmdb_id: int, season, episode,
                 prefer: str = "") -> str:
        if media_type == "movie":
            query = {"type": "movie", "id": str(int(tmdb_id))}
        elif media_type == "tv":
            if season is None or episode is None:
                raise NoSource("season and episode are required for TV")
            query = {
                "type": "tv",
                "id": str(int(tmdb_id)),
                "season": str(int(season)),
                "episode": str(int(episode)),
            }
        else:
            raise NoSource(f"unsupported media type {media_type!r}")
        # ask for HEVC: the boxes here decode it and the top rung is often only
        # offered that way
        query["hevc"] = "1"
        if prefer:
            query["prefer"] = prefer
        return f"{self.base}/api/resolve?{urlencode(query)}"

    def _headers(self, referer: str) -> dict:
        """What the WAF wants: the embed page's own fetch, not a bare GET."""
        return {
            "Accept": "application/json",
            "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT,
            "Referer": referer,
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }

    def _read(self, url: str, headers: dict, byte_range: str = "") -> bytes:
        if not allowed_url(url):
            raise ProviderError(f"blocked untrusted upstream URL: {url}")
        request = Request(url, headers=headers)
        if byte_range:
            request.add_header("Range", byte_range)
        try:
            with urlopen(
                request, timeout=self.timeout, context=self._context
            ) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 404:
                raise NoSource(f"HTTP 404 for {url}") from exc
            raise ProviderError(
                f"HTTP {exc.code} for {url}", transient=exc.code >= 500
            ) from exc
        except (URLError, OSError, ValueError) as exc:
            raise ProviderError(
                f"{type(exc).__name__} for {url}: {exc}", transient=True
            ) from exc

    def _resolve_once(self, media_type: str, tmdb_id: int, season, episode,
                      prefer: str = "") -> dict:
        """One backend's answer: the `stream` object, or raise `NoSource`."""
        referer = self._page(media_type, tmdb_id, season, episode)
        url = self._api_url(media_type, tmdb_id, season, episode, prefer)
        body = self._read(url, self._headers(referer))
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except ValueError as exc:
            raise ProviderError(f"expected JSON from {url}") from exc
        stream = payload.get("stream") if isinstance(payload, dict) else None
        if not isinstance(stream, dict):
            raise NoSource(f"no stream for {media_type} {tmdb_id}")
        return stream

    def _hls_source(self, stream: dict) -> dict:
        """The first source that is an HLS playlist with a body to hand over."""
        for entry in stream.get("sources") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("kind") or "").lower() != "hls":
                continue
            url = str(entry.get("url") or "").strip()
            if url.startswith("https://"):
                return entry
        raise NoSource("this backend has no HLS rendition")

    def _fetch_stream(self, media_type: str, tmdb_id: int, season, episode) -> dict:
        """The first backend that answers with HLS, asking the default first.

        A `{"stream": null}` is the catalogue saying it does not have the
        title at all, and asking five more backends cannot change that; only a
        backend that answers with something unplayable (a plain MP4) is worth
        walking past.
        """
        stream = self._resolve_once(media_type, tmdb_id, season, episode)
        try:
            return {"stream": stream, "source": self._hls_source(stream)}
        except NoSource:
            pass
        failures = []
        for server in SERVER_ORDER:
            if server == stream.get("server"):
                continue
            try:
                other = self._resolve_once(
                    media_type, tmdb_id, season, episode, prefer=server
                )
            except (NoSource, ProviderError) as exc:
                failures.append(f"{server}: {exc}")
                continue
            try:
                return {"stream": other, "source": self._hls_source(other)}
            except NoSource as exc:
                failures.append(f"{server}: {exc}")
        raise NoSource(
            "no HLS rendition from any backend"
            + (f" ({'; '.join(failures)})" if failures else "")
        )

    def _keyed(self, text: str, base: str) -> str:
        """Give the master's own URIs the key that rides on its query.

        `tiles.m3u8` is relative and `?api_key=…` belongs to `index.m3u8`, so a
        plain join asks the CDN for a keyless rendition, which it answers with
        403 — the whole ladder would fail while the title still listed. Every
        URI on the master's host is made absolute with that query attached;
        anything else is left as published.
        """
        query = urlsplit(base).query
        if not query:
            return text
        host = urlsplit(base).netloc.lower()

        def fixed(value: str) -> str:
            absolute = urljoin(base, value)
            parts = urlsplit(absolute)
            if parts.netloc.lower() != host or parts.query:
                return value
            return f"{absolute}?{query}"

        output = []
        for line in text.splitlines():
            if not line:
                output.append(line)
            elif line.startswith("#"):
                output.append(
                    URI_ATTR_RE.sub(
                        lambda match: 'URI="' + fixed(match.group(1)) + '"', line
                    )
                )
            else:
                output.append(fixed(line.strip()))
        return "\n".join(output) + "\n"

    def _master_text(self, source: dict) -> str:
        """The master playlist, inline when the API sent it."""
        text = str(source.get("master") or "")
        if text.lstrip().startswith("#EXTM3U"):
            return text
        url = source["url"]
        return self._read(url, self._headers(url)).decode("utf-8", "replace")

    def _seconds(self, text: str, base: str, rungs: list) -> float:
        """How long the title runs, read from one rendition's own playlist."""
        if "#EXT-X-STREAM-INF" not in text:
            return playlist_seconds(text)
        for rung in rungs:
            if not rung["uri"]:
                continue
            try:
                playlist = self._read(
                    urljoin(base, rung["uri"]), self._headers(base)
                ).decode("utf-8", "replace")
            except (NoSource, ProviderError) as exc:
                log(f"vidbolt runtime unavailable: {exc}")
                return 0.0
            return playlist_seconds(playlist)
        return 0.0

    def _choose(self, media: Media) -> Playlist:
        """The resolved master for one coordinate, cached for `VIDBOLT_TTL`."""
        key = (media.kind, int(media.tmdb), media.season, media.episode)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        started = time.monotonic()
        try:
            found = self._fetch_stream(
                media.media_type, media.tmdb, media.season, media.episode
            )
        except ProviderError as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise
        source = found["source"]
        text = self._master_text(source)
        if not text.lstrip().startswith("#EXTM3U"):
            raise ProviderError(f"not an HLS playlist: {source.get('url')}")
        base = str(source["url"])
        text = self._keyed(text, base)
        rungs = playlist_rungs(text)
        seconds = self._seconds(text, base, rungs)
        playlist = Playlist(
            provider=self.name,
            text=text,
            base=base,
            referer=self._page(
                media.media_type, media.tmdb, media.season, media.episode
            ),
            transport="",
            fields={"server": str(found["stream"].get("server") or ""),
                    "seconds": seconds},
        )
        self._cache.set(key, playlist)
        self._last_server = playlist.fields["server"]
        self._last_error = ""
        log(
            f"vidbolt {media.kind} {media.tmdb} via {playlist.fields['server']} "
            f"({time.monotonic() - started:.2f}s)"
        )
        return playlist

    # -- the provider interface --------------------------------------------

    def variants(self, media: Media) -> list:
        """Each rung the master publishes, with what a player is shown."""
        playlist = self._choose(media)
        seconds = float(playlist.fields.get("seconds") or 0)
        found = []
        for rung in playlist_rungs(playlist.text):
            bandwidth = rung["bandwidth"]
            found.append(
                Variant(
                    source=self.name,
                    label=self.label,
                    height=tier_height(rung["height"]),
                    width=rung["width"],
                    bandwidth=bandwidth,
                    codec=rung["codec"],
                    level=rung["level"],
                    # the master states no file length, so the size is the
                    # declared bitrate over the runtime, marked as an estimate
                    size=int(bandwidth * seconds / 8) if bandwidth and seconds else 0,
                )
            )
        if not found and "#EXTINF" in playlist.text:
            # a media playlist with no ladder: one quality, height unknown
            found.append(Variant(source=self.name, label=self.label))
        return found

    def open(self, media: Media, variant: Variant | None) -> Playlist:
        """The master, which is what lets the player switch quality itself."""
        playlist = self._choose(media)
        return Playlist(
            provider=self.name,
            text=playlist.text,
            base=playlist.base,
            referer=playlist.referer,
            transport="",
            height=variant.height if variant else 0,
            fields=dict(playlist.fields),
        )

    def subtitles(self, imdb: str, season=None, episode=None,
                  tmdb=None) -> list:
        """The caption rendition the backend's master declares.

        Reelix's watch page plays the CDN's own `subtitles_englishcc` track
        next to the video, so it is cut for this encode; a track searched by
        title was cut for another release and drifts. The playlist URL travels
        in the proxy token and `fetch_text` answers the joined document.
        """
        if not tmdb:
            return []
        media = Media(
            "series" if season is not None else "movie",
            int(tmdb),
            season,
            episode,
        )
        try:
            playlist = self._choose(media)
        except (NoSource, ProviderError) as exc:
            log(f"vidbolt subtitles unavailable: {exc}")
            return []
        return [
            {
                "lang": group["lang"],
                "label": group["label"],
                "url": urljoin(playlist.base, group["uri"]),
                "referer": playlist.referer,
                "extra": {"subs": True},
            }
            for group in subtitle_groups(playlist.text)
            if group["uri"]
        ]

    def token(self, url: str, referer: str, transport: str) -> dict:
        # the CDN serves a rendition and its segments without a Referer or key
        return {}

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> bytes:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        return self._read(url, headers, byte_range)

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        if (extra or {}).get("subs"):
            return self._subtitle_document(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.apple.mpegurl,*/*",
            "Accept-Encoding": "identity",
        }
        return self._read(url, headers).decode("utf-8", "replace")

    def _subtitle_document(self, url: str) -> str:
        """One WebVTT file from a caption rendition's fragments."""
        cached = self._subtitles.get(url)
        if cached is not None:
            return cached
        text = self._read(url, self._headers(url)).decode("utf-8", "replace")
        # the caption playlist's own URIs need the key that rides on its query,
        # exactly like the master's rungs do
        text = self._keyed(text, url)
        parts = []
        for uri in playlist_segments(text):
            try:
                parts.append(
                    self._read(urljoin(url, uri), self._headers(url)).decode(
                        "utf-8", "replace"
                    )
                )
            except (NoSource, ProviderError) as exc:
                log(f"vidbolt subtitle fragment unavailable: {exc}")
        if not parts:
            # a track with no cues is worse than none: the client would list a
            # caption stream that shows nothing
            raise NoSource(f"no caption fragment in {url}")
        document = join_webvtt(parts)
        self._subtitles.set(url, document)
        return document

    def forget(self, media_type: str, tmdb_id: int, season=None,
               episode=None) -> int:
        """Drop the cached resolution whose media turned out to be dead."""
        kind = "series" if media_type in ("tv", "series") else "movie"
        season = None if season is None else int(season)
        episode = None if episode is None else int(episode)
        target = (kind, int(tmdb_id), season, episode)
        return self._cache.drop(lambda key: key == target)

    def stats(self) -> dict:
        return {
            "base": self.base,
            "server": self._last_server,
            "ttl": int(self.ttl),
            "error": self._last_error,
        }
