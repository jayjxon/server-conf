#!/usr/bin/env python3
"""Movy — the stream API behind `movy.sx`, which encrypts its answers.

Movy is a TMDB catalogue whose player asks a stream API for one coordinate.
The API is not the site's own host, and it is not reachable by guessing: its
payloads are encrypted, and the key rides in a per-request `seed`.

    GET  https://api.wecollege.net/seed?mediaId=<tmdb>
         {"seed": "59878663.awcX2U4ttogxszRBolquRP", "ttlMs": 30000}

    GET  https://api.wecollege.net/<server>/sources?mediaType=movie&tmdbId=<tmdb>
         &seed=<seed>[&seasonId=<s>&episodeId=<e>]
         <base64url body>

The body is a keystream XOR over a JSON document with a 4-byte `mvm1` header,
seeded from the `seed` and the media id (`_keystream`, ported from the player's
own `STREAMCRYPTO` decoder and checked against it word for word). The seed is
refused by the API (`401 STREAMCRYPTO_SEED_INVALID`) rather than by the
decoder, so a lapsed one is re-minted, never retried.

What comes back is a master playlist and its ladder, both on a signed CDN URL:

    {"sources": [{"quality": "1080p", "url": ".../index-s1080p-v1-a1.m3u8?s=.."}],
     "playlist": ".../master.m3u8?s=..", "subtitles": [...], "thumbnail": "..."}

so this source is an ordinary adaptive one: the master states each rendition's
`BANDWIDTH`, `RESOLUTION` and `CODECS`, and a player steps down the ladder
itself. The `?s=` token is what expires; `open()` re-resolves once when the
signed playlist it cached has lapsed rather than failing the play.

`seasonId`/`episodeId` are the season and episode *numbers*, not TMDB ids, and
a movie is asked with neither.

Only the Python standard library is used.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urljoin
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
    playlist_rungs,
    playlist_seconds,
    tier_height,
)

DEFAULT_API = "https://api.wecollege.net"
DEFAULT_SITE = "https://www.movy.sx"
# the two servers the site's own player asks, in its order
SERVERS = ("miami", "boise")
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
# a resolved master is reused for a while; the CDN's signature outlives this,
# and a play that meets an expired one resolves again
DEFAULT_TTL = 1800.0
# the cipher's plaintext header, and the only proof a key was right
MAGIC = b"mvm1"
_QUALITY_RE = re.compile(r"(\d{3,4})p", re.I)


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# -- the payload cipher ----------------------------------------------------
#
# Ported from the player's `STREAMCRYPTO` decoder, which is not a standard
# construction: an FNV-1a of the seed and the media id seeds a 61-slot state,
# and every word is mixed out of that state and written little-endian. The port
# keeps the JS 32-bit semantics (`Math.imul`, `>>> 0`) explicit, because the
# state is signed there and unsigned here.

_GOLDEN = 0x9E3779B9
_SLOTS = 61


def _mix(value: int) -> int:
    """The JS `o(e)`: a 32-bit avalanche, stepped at every mix."""
    value &= 0xFFFFFFFF
    value ^= value >> 16
    value = (value * 0x85EBCA6B) & 0xFFFFFFFF
    value ^= value >> 13
    value = (value * 0xC2B2AE35) & 0xFFFFFFFF
    value ^= value >> 16
    return value & 0xFFFFFFFF


def _rotl(value: int, count: int) -> int:
    value &= 0xFFFFFFFF
    count &= 31
    if not count:
        return value
    return ((value << count) | (value >> (32 - count))) & 0xFFFFFFFF


def _state(seed: str, media_id: int) -> dict:
    """The 61-slot state that a seed and a media id open.

    The JS builds `Array(61)` and fills eight slots, leaving the rest as holes;
    `d in S` then says whether a slot was ever written, which decides one branch
    of `_word`. The holes are tracked rather than papered over with zeroes:
    treating an unwritten slot as present deciphered to garbage.
    """
    hashed = 0x811C9DC5
    for char in seed:
        hashed = ((hashed ^ ord(char)) * 0x01000193) & 0xFFFFFFFF
    node = _mix(_mix(hashed) ^ _mix((media_id & 0xFFFFFFFF) ^ _GOLDEN))
    slots = [0] * _SLOTS
    present = [False] * _SLOTS
    for index in range(8):
        slot = node % _SLOTS
        node = _rotl((node + _GOLDEN) & 0xFFFFFFFF, 7 + (7 & index))
        slots[slot] = (node ^ _mix(node)) & 0xFFFFFFFF
        present[slot] = True
        node = _mix((node + slot) & 0xFFFFFFFF)
    return {"slots": slots, "present": present, "acc": _mix(0xA5A5A5A5 ^ node)}


def _word(state: dict, index: int) -> int:
    """One 32-bit keystream word, advancing the state."""
    slots = state["slots"]
    present = state["present"]
    acc = state["acc"]
    slot = acc % _SLOTS
    mixed = (slots[slot] ^ ((_GOLDEN * (index + 1)) & 0xFFFFFFFF)) & 0xFFFFFFFF
    value = (
        ((acc ^ mixed) | (acc & mixed)) if present[slot] else (acc ^ mixed)
    )
    value = (value + acc) & 0xFFFFFFFF
    acc = _mix(
        (_rotl(value, 31 & slot) ^ _rotl(acc, 31 & ((slot * 7) & 0xFFFFFFFF)))
        + _GOLDEN
    )
    slots[slot] = acc
    present[slot] = True
    state["acc"] = acc
    return acc


def _keystream(seed: str, media_id: int, length: int) -> bytes:
    """`length` bytes of the keystream that seed and id produce."""
    state = _state(seed, media_id)
    out = bytearray()
    index = 0
    while len(out) < length:
        word = _word(state, index)
        index += 1
        out += bytes(
            (word & 0xFF, (word >> 8) & 0xFF, (word >> 16) & 0xFF, (word >> 24) & 0xFF)
        )
    return bytes(out[:length])


def decode(seed: str, media_id: int, blob: str) -> dict:
    """The JSON document a response body carries, deciphered by its seed."""
    body = blob.strip()
    if not body:
        raise ProviderError("empty payload")
    try:
        raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
    except (ValueError, TypeError) as exc:
        raise ProviderError(f"payload is not base64: {exc}") from exc
    plain = bytes(
        byte ^ key for byte, key in zip(raw, _keystream(seed, media_id, len(raw)))
    )
    if not plain.startswith(MAGIC):
        raise ProviderError("payload did not decipher with this seed")
    try:
        return json.loads(plain[len(MAGIC):].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ProviderError(f"deciphered payload is not JSON: {exc}") from exc


def _short(url: str, limit: int = 160) -> str:
    return url if len(url) <= limit else url[:limit] + "..."


class Movy(Provider):
    """The stream API behind movy.sx: one encrypted listing per coordinate."""

    name = "movy"
    label = "Movy"
    api = DEFAULT_API

    def __init__(self, api: str = DEFAULT_API, site: str = DEFAULT_SITE,
                 timeout: float = 20.0):
        self.api = (api or DEFAULT_API).rstrip("/")
        self.site = (site or DEFAULT_SITE).rstrip("/")
        self.timeout = float(timeout)
        self.ttl = _float_env("MOVY_TTL", DEFAULT_TTL)
        # a coordinate costs a seed, a listing and one rendition playlist (for
        # the runtime); `/api/variants` asks and so does the play
        self._cache = Cache(self.ttl, size=1024)
        # this host serves a chain with no Authority Key Identifier
        self._context = https_context()
        self._last_server = ""
        self._last_error = ""

    # -- upstream ----------------------------------------------------------

    def _read(self, url: str, byte_range: str = "") -> bytes:
        if not allowed_url(url):
            raise ProviderError(f"blocked untrusted upstream URL: {url}")
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": self.site + "/",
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
            if exc.code in (403, 404):
                # a signed playlist URL answers 403 once its `?s=` lapses, and
                # that is not this source's answer for the coordinate
                raise NoSource(f"HTTP {exc.code} for {_short(url)}") from exc
            raise ProviderError(
                f"HTTP {exc.code} for {_short(url)}", transient=exc.code >= 500
            ) from exc
        except (URLError, OSError, ValueError) as exc:
            raise ProviderError(
                f"{type(exc).__name__} for {_short(url)}: {exc}", transient=True
            ) from exc

    def _seed(self, media_id: int) -> str:
        body = self._read(f"{self.api}/seed?mediaId={int(media_id)}")
        try:
            seed = json.loads(body.decode("utf-8", "replace"))["seed"]
        except (ValueError, KeyError, TypeError) as exc:
            raise ProviderError(f"no seed for tmdb {media_id}") from exc
        if not seed:
            raise ProviderError(f"no seed for tmdb {media_id}")
        return str(seed)

    @staticmethod
    def _query(media: Media) -> dict:
        query = {
            "mediaType": media.media_type,
            "tmdbId": str(int(media.tmdb)),
        }
        if media.media_type == "tv":
            if media.season is None or media.episode is None:
                raise NoSource("season and episode are required for TV")
            # numbers, not TMDB ids: the API resolves the episode itself
            query["seasonId"] = str(int(media.season))
            query["episodeId"] = str(int(media.episode))
        return query

    def _listing(self, media: Media) -> dict:
        """The deciphered listing, from the first server that has one."""
        query = self._query(media)
        failures = []
        for server in SERVERS:
            try:
                seed = self._seed(media.tmdb)
                url = f"{self.api}/{server}/sources?" + urlencode(
                    dict(query, seed=seed)
                )
                payload = decode(
                    seed, int(media.tmdb), self._read(url).decode("utf-8", "replace")
                )
            except (NoSource, ProviderError) as exc:
                # one server answering 5xx (or refusing a seed) is that server's
                # answer, not this source's: the next one is asked
                failures.append(f"{server}: {exc}")
                continue
            sources = payload.get("sources") or []
            playlist = str(payload.get("playlist") or "")
            if sources or playlist:
                self._last_server = server
                return {"sources": sources, "playlist": playlist}
            failures.append(f"{server}: no sources")
        raise NoSource(
            f"movy has nothing for tmdb {media.tmdb}"
            + (f" ({'; '.join(failures)})" if failures else "")
        )

    @staticmethod
    def _synthetic(sources: list) -> str:
        """A master built from the per-quality playlists, for a listing that
        names no `playlist` of its own. The height is the only attribute it can
        state, so nothing is invented about bitrate or codec."""
        lines = ["#EXTM3U"]
        for source in sources:
            url = str(source.get("url") or "")
            match = _QUALITY_RE.search(str(source.get("quality") or ""))
            if not url or not match:
                continue
            height = int(match.group(1))
            lines.append(
                f"#EXT-X-STREAM-INF:RESOLUTION={int(height * 16 / 9)}x{height}"
            )
            lines.append(url)
        return "\n".join(lines) + "\n"

    # -- resolving ---------------------------------------------------------

    def _seconds(self, text: str, base: str, rungs: list) -> float:
        """How long the title runs, read from one rendition's own playlist."""
        if "#EXT-X-STREAM-INF" not in text:
            return playlist_seconds(text)
        for rung in rungs:
            if not rung["uri"]:
                continue
            try:
                playlist = self._read(
                    urljoin(base, rung["uri"])
                ).decode("utf-8", "replace")
            except (NoSource, ProviderError) as exc:
                log(f"movy runtime unavailable: {exc}")
                return 0.0
            return playlist_seconds(playlist)
        return 0.0

    def _choose(self, media: Media, refresh: bool = False) -> Playlist:
        """The resolved master for one coordinate, cached for `MOVY_TTL`."""
        key = (media.kind, int(media.tmdb), media.season, media.episode)
        if not refresh:
            cached = self._cache.get(key)
            if cached is not None:
                return cached
        started = time.monotonic()
        try:
            listing = self._listing(media)
        except ProviderError as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            raise
        base = listing["playlist"]
        if base:
            text = self._read(base).decode("utf-8", "replace")
            if not text.lstrip().startswith("#EXTM3U"):
                raise ProviderError(f"not an HLS playlist: {_short(base)}")
        else:
            text = self._synthetic(listing["sources"])
            urls = [
                line.strip()
                for line in text.splitlines()
                if line.strip() and not line.startswith("#")
            ]
            if not urls:
                raise NoSource(f"movy has no playlist for tmdb {media.tmdb}")
            base = urls[0]
        rungs = playlist_rungs(text)
        playlist = Playlist(
            provider=self.name,
            text=text,
            base=base,
            referer=self.site + "/",
            transport="",
            fields={
                "server": self._last_server,
                "seconds": self._seconds(text, base, rungs),
            },
        )
        self._cache.set(key, playlist)
        self._last_error = ""
        log(
            f"movy {media.kind} {media.tmdb}"
            + (
                " S%02dE%02d" % (media.season, media.episode)
                if media.media_type == "tv"
                else ""
            )
            + f" via {self._last_server} ({time.monotonic() - started:.2f}s)"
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
                    # the master states no file length: bitrate over the
                    # runtime, which a listing already marks as an estimate
                    size=int(bandwidth * seconds / 8) if bandwidth and seconds else 0,
                )
            )
        if not found and "#EXTINF" in playlist.text:
            found.append(Variant(source=self.name, label=self.label))
        return found

    def open(self, media: Media, variant: Variant | None) -> Playlist:
        """The master, which is what lets the player switch quality itself.

        The cached master is re-read before it is handed over: its renditions
        carry a signature that lapses, and a lapsed one is only visible on the
        fetch. A 403 there is re-resolved rather than offered to the player.
        """
        playlist = self._choose(media)
        if "#EXT-X-STREAM-INF" in playlist.text:
            try:
                text = self._read(playlist.base).decode("utf-8", "replace")
            except NoSource as exc:
                log(f"movy master stale ({exc}), resolving again")
                playlist = self._choose(media, refresh=True)
                text = playlist.text
            if not text.lstrip().startswith("#EXTM3U"):
                raise ProviderError(f"not an HLS playlist: {_short(playlist.base)}")
            return Playlist(
                provider=self.name,
                text=text,
                base=playlist.base,
                referer=playlist.referer,
                transport="",
                height=variant.height if variant else 0,
                fields=dict(playlist.fields),
            )
        return Playlist(
            provider=self.name,
            text=playlist.text,
            base=playlist.base,
            referer=playlist.referer,
            transport="",
            height=variant.height if variant else 0,
            fields=dict(playlist.fields),
        )

    def token(self, url: str, referer: str, transport: str) -> dict:
        # the CDN serves a segment to this Referer and asks for nothing else
        return {}

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> bytes:
        return self._read(url, byte_range)

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        return self._read(url).decode("utf-8", "replace")

    def forget(self, media_type: str, tmdb_id: int, season=None,
               episode=None) -> int:
        kind = "series" if media_type in ("tv", "series") else "movie"
        season = None if season is None else int(season)
        episode = None if episode is None else int(episode)
        target = (kind, int(tmdb_id), season, episode)
        return self._cache.drop(lambda key: key == target)

    def stats(self) -> dict:
        return {
            "api": self.api,
            "ttl": int(self.ttl),
            "server": self._last_server,
            "error": self._last_error,
        }
