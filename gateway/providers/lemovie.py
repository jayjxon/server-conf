#!/usr/bin/env python3
"""LE-Embed — the player `lemovie.site` embeds.

LeMovie is a TMDB catalogue; its own player lives on `embed.lemovie.site`, and
the page is server-rendered with everything the player needs already in it. One
request answers a coordinate:

    GET /embed/movie/<tmdb>            (or /embed/tv/<tmdb>/<s>/<e>)

    <script>
      const streamUrl = "/playlist-linode/movie/<tmdb>/master.m3u8?token=...";
      const XOR_KEY = 0xA5;

That `streamUrl` is a signed, relative master, and the signature expires, so it
is read per resolution rather than constructed.

What makes this source different from the others is how it serves the bytes. A
fragment under `https://segments.lemovie.site/` arrives as a **PNG file whose
payload is the media**, scrambled: the header is a real 2963-byte PNG (an IEND
chunk marks the end of it, so it is walked rather than assumed) and every byte
after it is XORed with `0xA5`. Its own player does exactly this in an hls.js
`fLoader`. The proxy therefore strips and descrambles in `fetch()`; handing
ffmpeg the wrapped bytes gives it an image, and the library would report the
source as serving a placeholder.

The player's master carries one video rendition (1080p) plus separate audio and
subtitle playlists, so a listing here is one entry, like KotoPlay's.

Only the Python standard library is used.
"""

from __future__ import annotations

import os
import re
import struct
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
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
    playlist_rungs,
    playlist_seconds,
    playlist_segments,
    subtitle_groups,
    tier_height,
)

DEFAULT_BASE = "https://embed.lemovie.site"
# a caption track is the same file for the whole title, so it is kept
SUB_TTL = 3600.0
# the catalogue page the embed is opened from, and the Referer the CDN wants
DEFAULT_SITE = "https://lemovie.site"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
# the page hands the player these two constants; both are fixed by its uploader
STREAM_RE = re.compile(r'streamUrl\s*=\s*"([^"]+)"')
XOR_KEY = 0xA5
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
DEFAULT_TTL = 1800.0
# a rendition playlist lists the whole title; past this the runtime is skipped
# rather than read into memory for a size estimate
MAX_RENDITION_BYTES = 4_000_000


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def unwrap(body: bytes) -> bytes:
    """Strip the PNG wrapper and undo the XOR, when there is one.

    The wrapper is a real PNG, so its end is found by walking the chunks to
    IEND; the player falls back to a fixed 2963 bytes, but a different header
    would silently misalign every byte after it, which is worth the few lines.
    Bytes that are not a PNG are returned untouched, so an upstream that stops
    wrapping its media keeps working.
    """
    if not body.startswith(PNG_MAGIC):
        return body
    end = 0
    offset = 8
    while offset + 12 <= len(body):
        size = struct.unpack(">I", body[offset:offset + 4])[0]
        kind = body[offset + 4:offset + 8]
        offset += size + 12
        if kind == b"IEND":
            end = offset
            break
    payload = body[end:]
    if not payload:
        return body
    table = bytes(value ^ XOR_KEY for value in range(256))
    return payload.translate(table)


class LeMovie(Provider):
    """The LE-Embed player: a signed HLS master, wrapped segments."""

    name = "lemovie"
    label = "LE-Embed"
    base = DEFAULT_BASE

    def __init__(self, base: str = DEFAULT_BASE, site: str = DEFAULT_SITE,
                 timeout: float = 20.0):
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.site = (site or DEFAULT_SITE).rstrip("/")
        self.timeout = float(timeout)
        self.ttl = _float_env("LEMOVIE_TTL", DEFAULT_TTL)
        self._cache = Cache(self.ttl, size=1024)
        self._subtitles = Cache(SUB_TTL, size=256)
        self._context = https_context()
        self._last_error = ""

    # -- the page ----------------------------------------------------------

    def _page(self, media_type: str, tmdb_id: int, season=None,
              episode=None) -> str:
        if media_type == "movie":
            return f"{self.base}/embed/movie/{int(tmdb_id)}"
        if season is None or episode is None:
            raise NoSource("season and episode are required for TV")
        return (
            f"{self.base}/embed/tv/{int(tmdb_id)}/{int(season)}/{int(episode)}"
        )

    def _read(self, url: str, referer: str, byte_range: str = "") -> bytes:
        if not allowed_url(url):
            raise ProviderError(f"blocked untrusted upstream URL: {url}")
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": referer or self.site + "/",
        }
        if byte_range:
            headers["Range"] = byte_range
        request = Request(url, headers=headers)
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

    def _master(self, media: Media) -> Playlist:
        """Read the embed page, then the signed master it names."""
        page = self._page(
            media.media_type, media.tmdb, media.season, media.episode
        )
        html = self._read(page, self.site + "/").decode("utf-8", "replace")
        match = STREAM_RE.search(html)
        if not match:
            # the page answers 200 with no player for a title it does not hold
            raise NoSource(f"no player in {page}")
        url = urljoin(page, match.group(1).strip())
        text = self._read(url, page).decode("utf-8", "replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise ProviderError(f"not an HLS playlist: {url}")
        return Playlist(
            provider=self.name,
            text=text,
            base=url,
            referer=page,
            transport="",
        )

    def _choose(self, media: Media) -> Playlist:
        key = (media.kind, int(media.tmdb), media.season, media.episode)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        started = time.monotonic()
        try:
            playlist = self._master(media)
        except ProviderError as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise
        self._cache.set(key, playlist)
        self._last_error = ""
        log(
            f"lemovie {media.kind} {media.tmdb} "
            f"({time.monotonic() - started:.2f}s)"
        )
        return playlist

    def _seconds(self, playlist: Playlist, rungs: list) -> float:
        """The title's runtime, read from its one rendition's own playlist."""
        for rung in rungs:
            if not rung["uri"]:
                continue
            url = urljoin(playlist.base, rung["uri"])
            try:
                body = self._read(url, playlist.referer)
            except (NoSource, ProviderError) as exc:
                log(f"lemovie runtime unavailable: {exc}")
                return 0.0
            if len(body) > MAX_RENDITION_BYTES:
                return 0.0
            return playlist_seconds(body.decode("utf-8", "replace"))
        return playlist_seconds(playlist.text)

    # -- the provider interface --------------------------------------------

    def variants(self, media: Media) -> list:
        playlist = self._choose(media)
        rungs = playlist_rungs(playlist.text)
        seconds = self._seconds(playlist, rungs)
        found = []
        for rung in rungs:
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
                    size=int(bandwidth * seconds / 8) if bandwidth and seconds else 0,
                )
            )
        if not found and "#EXTINF" in playlist.text:
            found.append(Variant(source=self.name, label=self.label))
        return found

    def open(self, media: Media, variant: Variant | None) -> Playlist:
        playlist = self._choose(media)
        return Playlist(
            provider=self.name,
            text=playlist.text,
            base=playlist.base,
            referer=playlist.referer,
            transport="",
            height=variant.height if variant else 0,
        )

    def subtitles(self, imdb: str, season=None, episode=None,
                  tmdb=None) -> list:
        """The caption renditions the master declares, one document each.

        The embed's master names a `#EXT-X-MEDIA:TYPE=SUBTITLES` per language
        next to its video rungs, and they are cut for this encode — the same
        film's track searched by title was cut for another release and drifts
        by however much the two releases differ. Each playlist URI travels in
        the proxy token and `fetch_text` answers the joined document, so a
        player is handed one `.vtt` per language.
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
            log(f"lemovie subtitles unavailable: {exc}")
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
        # the CDN wants the embed page as the Referer, which the token already
        # carries as `r`; nothing else is needed to fetch a fragment
        return {}

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> bytes:
        """A fragment or an init section: unwrap the PNG and descramble it."""
        return unwrap(self._read(url, referer, byte_range))

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        if (extra or {}).get("subs"):
            return self._subtitle_document(url, referer)
        return self._read(url, referer).decode("utf-8", "replace")

    def _subtitle_document(self, url: str, referer: str) -> str:
        """One WebVTT file from a caption rendition's fragments.

        The fragments are ranges of a resource that is wrapped whole, and the
        unwrap needs every byte of it, so each one is fetched entire and the
        fragments are joined rather than requested by range — the document is a
        few hundred kilobytes and it is kept once it is built.
        """
        cached = self._subtitles.get(url)
        if cached is not None:
            return cached
        text = self._read(url, referer).decode("utf-8", "replace")
        parts = []
        for uri in playlist_segments(text):
            try:
                parts.append(
                    unwrap(self._read(urljoin(url, uri), referer)).decode(
                        "utf-8", "replace"
                    )
                )
            except (NoSource, ProviderError) as exc:
                log(f"lemovie subtitle fragment unavailable: {exc}")
        if not parts:
            # a track with no cues is worse than none: the client would list a
            # caption stream that shows nothing
            raise NoSource(f"no caption fragment in {url}")
        document = join_webvtt(parts)
        self._subtitles.set(url, document)
        return document

    def forget(self, media_type: str, tmdb_id: int, season=None,
               episode=None) -> int:
        kind = "series" if media_type in ("tv", "series") else "movie"
        season = None if season is None else int(season)
        episode = None if episode is None else int(episode)
        target = (kind, int(tmdb_id), season, episode)
        return self._cache.drop(lambda key: key == target)

    def stats(self) -> dict:
        return {
            "base": self.base,
            "ttl": int(self.ttl),
            "error": self._last_error,
        }
