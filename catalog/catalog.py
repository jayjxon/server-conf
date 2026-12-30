#!/usr/bin/env python3
"""Stream and subtitle addon for the gateway's HLS entry points.

Remux takes its catalogue and metadata from its built-in TMDB addon; this addon
supplies the streams. It answers `stream` and `subtitles` only, and every
stream URL is the gateway's HLS entry point.

    GET /manifest.json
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
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen

DEFAULT_PORT = 8791
USER_AGENT = "catalog/1.0"
SUBTITLE_ADDON = "https://opensubtitles-v3.strem.io"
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
# One timeout covers both the small fetches (stream list, playlist) and the
# byte-range relay of a 30 GB MKV. Remux probes only the first source before
# answering PlaybackInfo, and a client abandons that request after 10 s (traefik
# logged 499 at 9993 ms), so a stall here is spent out of the client's patience;
# at 15 s a long relay was cut mid-body instead, which ffmpeg reads as a clean
# EOF and the session then "ends" with no error. 60 s keeps a relay alive across
# a provider's stall; the cost is that a dead provider can hold a probe for a
# minute before Remux falls through to the next source.
PROXY_TIMEOUT_SECS = 60
# A stream listing is not a relay: it is a small JSON document, and it is the
# one request Remux holds an item open for. Remux gives up on an addon at
# AddonFetchTimeoutSecs (30 s, raised from 5 by remux-init because a large
# subtitle reply was cut mid-body), and it cannot be lowered back — the
# gateway's own first-look wait (GATEWAY_VARIANT_WAIT, 20 s) is spent inside
# that same budget. So a listing that hangs is pure loss: pengu.uk stalled one
# for over 90 s on 2026-12-04 (Spider-Man: Brand New Day) and the source list
# took the full 30 s to show, with the gateway's streams sitting ready the
# whole time. Bound the listing tightly and answer with whatever is cached
# instead; the 60 s relay timeout above stays for playlists and segments.
STREAM_LIST_TIMEOUT = float(os.environ.get("PENGUPLAY_STREAM_TIMEOUT") or 10)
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
# gets, so answering with an empty list while the first lookup runs means the
# client never sees the variants at all. Wait for that lookup instead (a lookup
# costs 0.2-0.5 s when a mirror answers, at most a few seconds when none does);
# the wait stays under Remux's 30 s AddonFetchTimeoutSecs.
VARIANT_WAIT = float(os.environ.get("GATEWAY_VARIANT_WAIT") or 20)
# a lookup that failed to answer is remembered briefly, so a title the gateway
# could not resolve does not pay the wait on every request (and no stream is
# offered for it meanwhile — see `streams`)
VARIANT_MISS_TTL = float(os.environ.get("GATEWAY_VARIANT_MISS_TTL") or 60)
# A lookup that *answered* "nothing" is a different case: the gateway has no
# rendition for that coordinate, so its /play 404s too and offering a stream
# only makes Remux spend its probe on a dead source. Nothing in the upstream
# changes inside a quarter of an hour, so remember it that long.
VARIANT_EMPTY_TTL = float(os.environ.get("GATEWAY_VARIANT_EMPTY_TTL") or 900)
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
# pengu.uk's `/play/<token>` relay is the slowest hop in a PenguPlay play:
# 0.25-2.7 s for a 1.4 kB master (measured 2026-12-05), and the token is
# single-use, so it cannot be split between the probe and the player. A master
# is a list of rungs, not segments, so keeping it for a couple of minutes means
# only the first play of a title pays that hop; a removed rung is still caught
# by `master_playable` on the next fresh fetch, and a 429 already falls back to
# a 10-minute-old copy.
PLAYLIST_TTL = float(os.environ.get("PENGUPLAY_PLAYLIST_TTL") or 120)
# pengu.uk's /play/ relay rate-limits a burst: four master fetches in three
# seconds -- remux's probe-fallback chain, one per source -- all came back 429
# and PlaybackInfo died with "all probe attempts failed (tried 4 of 9 streams)"
# (measured 2026-12-05). The refusal is momentary, so ask again twice with a
# short pause, and never hand the 429 to ffprobe: remux reads it as "try again"
# and spends the client's budget on the same source.
PLAYLIST_RETRY_ATTEMPTS = int(os.environ.get("PENGUPLAY_429_RETRIES") or 2)
PLAYLIST_RETRY_DELAY = float(os.environ.get("PENGUPLAY_429_DELAY") or 0.6)
# a master older than PLAYLIST_TTL is still the same list of rungs, so a
# throttled probe is better served the copy already in hand than with a failure
PLAYLIST_STALE_MAX = float(os.environ.get("PENGUPLAY_MASTER_STALE") or 600)
# A master whose rungs the provider deleted still lists them. ffprobe reads a
# master it cannot load a variant from as a source with no streams at all, and
# remux answers that with a transcode of nothing rather than the next source:
# the client shows no picture and never falls through (Cinejoy's 1080p HLS
# entry for Project Hail Mary, 2026-12-02 -- every child playlist answered
# `404 Removed` from the CDN itself). Ask a rung before handing the master
# over, and fail the play when every rung asked is gone. Only 404/410 counts:
# a slow or unreachable check must never cost a source that would have played.
MASTER_CHECK_TIMEOUT = float(os.environ.get("PENGUPLAY_MASTER_CHECK_TIMEOUT") or 4)
MASTER_CHECK_RUNGS = int(os.environ.get("PENGUPLAY_MASTER_CHECK_RUNGS") or 2)
MASTER_CHECK_DEAD = (404, 410)


def _playlist_get(key: str, max_age: float | None = None):
    with _PLAYLISTS_LOCK:
        entry = _PLAYLISTS.get(key)
    age = PLAYLIST_TTL if max_age is None else max_age
    if not entry or time.time() - entry[0] > age:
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


# pengu.uk answers the first look at a title in 1.7-8 s and a repeat in
# 0.8-1.2 s (measured 2026-12-05: tt0133093 7.9 s then 1.25 s, tt0068646 1.74 s
# then 0.82 s), because it caches per title at its own edge. Remux holds the
# item open for this one document, so waiting on that latency is the item's
# whole source list; a copy already in hand is served at once and this refills
# it behind the request, inside the same 15 min a failed refetch may use.
_STREAM_REFRESH: set[str] = set()
_STREAM_REFRESH_LOCK = threading.Lock()


def _refresh_stream_list(key: str, headers: dict) -> None:
    """Refetch a listing behind the request that was answered from a stale one."""
    with _STREAM_REFRESH_LOCK:
        if key in _STREAM_REFRESH:
            return
        _STREAM_REFRESH.add(key)

    def work() -> None:
        try:
            response = urlopen(
                Request(key, headers=headers), timeout=STREAM_LIST_TIMEOUT
            )
            body = _processed_stream_list(response.read())
            if body and body not in EMPTY_STREAM_LISTS:
                _stream_list_set(key, response.status, body)
                log(f"penguplay listing refreshed ({len(body)}B)")
        except Exception as exc:
            log(f"penguplay listing refresh failed: {type(exc).__name__}: {exc}")
        finally:
            with _STREAM_REFRESH_LOCK:
                _STREAM_REFRESH.discard(key)

    threading.Thread(target=work, name="penguplay-listing", daemon=True).start()


def _processed_stream_list(raw: bytes) -> bytes | None:
    """Rewrite, trim, mark and rank an upstream PenguPlay stream listing.

    Both the direct proxy answer and the stale-refresh worker cache this
    processed body. Caching the raw upstream JSON instead handed Remux
    `https://pengu.uk/play/...` URLs (which Cloudflare 502s for ffprobe) and
    five-line unmarked names (which made the TV boxes transcode); the body
    served from cache has to look exactly like the body served on a miss.
    """
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        return None
    streams = payload.get("streams") if isinstance(payload, dict) else None
    for stream in streams or []:
        if stream.get("url"):
            stream["url"] = Handler._rewrite_uri(stream["url"])
        # the codec, bitrate and resolution live in `description`, but a
        # provider that states none there (Vidy's 480p, say) still names its
        # resolution on the first line, so the mark reads both and is decided
        # before the trim
        details = "\n".join(
            str(part)
            for part in (
                stream.get("name"),
                stream.get("description") or stream.get("title"),
            )
            if part
        )
        # `description` is where the addon puts the release details, and Remux
        # joins whichever of these it is given into the one name it lists
        for field in ("name", "title", "description"):
            if isinstance(stream.get(field), str):
                stream[field] = trim_penguplay_name(stream[field])
        if stream.get("name") and tv_playable(details):
            stream["name"] = TV_MARK + stream["name"]
    if streams:
        payload["streams"] = sorted(streams, key=stream_rank)
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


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
# "from the beginning to the end" is the whole document; a bounded range is
# not, and is left alone for the direct files a token can also name
OPEN_RANGE_RE = re.compile(r"^bytes=0-\s*$")
# The order a player tries sources in. Remux keeps this order when
# SortMediaSources is Disabled, and a play request has to probe the first
# entry before it can answer; "Best" put unprobed "Auto" sources first, and a
# single dead one there used up the client's whole 10 s timeout. 1080p leads
# because that is the default the stack is tuned for; 4K follows rather than
# leading, since a 4K probe is the slowest one and most clients transcode it.
STREAM_TIERS = (("1080p", 0), ("4k", 1), ("2160p", 1), ("720p", 2), ("480p", 3), ("360p", 4))
# CNO's ladder runs all the way down to 144p for the same title, which only
# makes the source list longer: an HLS player steps below the rendition it
# starts on by itself. 720p is the floor offered; a title whose only CNO rung
# is lower keeps that one rather than losing the source altogether.
CNO_MIN_HEIGHT = 720


def _rate(bandwidth: int) -> str:
    """The bitrate a master's BANDWIDTH declares, the way a viewer reads it."""
    if not bandwidth:
        return ""
    return f"~{bandwidth / 1_000_000:.1f} Mbps"


# The living-room boxes this stack is watched on: an Apple TV 4K and a Roku
# Streambar SE. A source only earns the mark when both play it as-is — H.264 up
# to 1080p, HEVC up to 4K, no AV1, no Dolby Vision (the Streambar has none, and
# a DV title shows a cast rather than falling back) — and inside a bitrate the
# Streambar's Wi-Fi can carry.
TV_MARK = "\U0001f4fa "  # 📺, in front of a source's first line
TV_MAX_BPS = 25_000_000
# What both boxes play as-is is a playlist, not a whole file behind a
# byte-range. PenguPlay's second detail token names the container its relay
# serves, and an MKV is the file itself: Safari has nothing to hand an AirPlay
# receiver (it plays as audio only), and Remux has to start ffmpeg before a
# first segment exists -- 34 s for a 21 GB BluRay (2026-12-03). 58 of the 116
# marked sources for Spider-Man: Brand New Day were MKV, and every one of the
# night's failed plays was one of them.
FILE_CONTAINER = re.compile(r"\b(mkv|avi|wmv)\b", re.I)


def _tv_height(text: str) -> int:
    """The resolution a details line declares, as a row count (0 when unstated)."""
    if re.search(r"\b(4k|uhd|2160p)\b", text, re.I):
        return 2160
    found = re.search(r"\b(\d{3,4})p\b", text, re.I)
    return int(found.group(1)) if found else 0


def tv_playable(details: str, avc_level: int = 0, width: int = 0) -> bool:
    """True when the TV boxes play a source without a transcode.

    `details` is a source's own lines — the resolution, transport, release
    type, codec, dynamic range and bitrate, in the addon's order. `avc_level`
    and `width` come from the master playlist's CODECS/RESOLUTION, which the
    text alone does not carry: a 1080p H.264 rung can still be a 2592-wide
    L5.0 encode (CNO ships one), and that is a decode failure on the Roku even
    though the height says 1080p.
    """
    text = str(details or "")
    height = _tv_height(text)
    if not height or height > 2160:
        return False
    lower = text.lower()
    if re.search(r"\bav1\b", lower):
        return False
    if FILE_CONTAINER.search(lower):
        return False
    if re.search(r"\b(dv|dovi|dolby vision)\b", lower):
        return False
    hevc = re.search(r"\b(hevc|h\.?265|x265)\b", lower)
    if height > 1080 and not hevc:
        # 4K is an HEVC rung on both boxes; a 4K H.264 encode is a no-go
        return False
    if not hevc:
        # L4.2 is the top of 1080p AVC, and its widest frame is 2048 pixels
        if avc_level and avc_level > 42:
            return False
        if width and width > 2048:
            return False
    rate = re.search(r"~?\s*([0-9]+(?:\.[0-9]+)?)\s*mbps", lower)
    if rate and float(rate.group(1)) * 1_000_000 > TV_MAX_BPS:
        return False
    return True


def gateway_name(quality: str, source: str, variant: dict) -> str:
    """A gateway source block, in the shape the PenguPlay addon uses.

    PenguPlay puts the details a source is picked by (codec, bitrate) on
    their own lines; the gateway used to offer nothing but "1080p • CNO". The
    label and movie-title lines PenguPlay leads with are deliberately absent
    from both: Remux already shows the item, and the proxy trims them there.
    The provider sits on the first line, so there is no "Source:" line to
    repeat it.
    """
    details = [quality, "HLS"]
    codec = variant.get("codec") or ""
    if codec:
        details.append(codec)
    rate = _rate(variant.get("bandwidth") or 0)
    if rate:
        details.append(rate)
    line = " • ".join(details)
    mark = ""
    if tv_playable(line, variant.get("level") or 0, variant.get("width") or 0):
        mark = TV_MARK
    lang = variant.get("lang") or ""
    head = f"{mark}{quality} • {source}" + (f" • {lang}" if lang else "")
    lines = [head, "\U0001f39e\ufe0f " + line]
    return "\n".join(lines)


def drop_low_cno(variants: list) -> list:
    """Keep CNO renditions at CNO_MIN_HEIGHT or above (never none of them)."""
    cno = [
        index
        for index, variant in enumerate(variants)
        if str(variant.get("source", "")).lower() == "cno"
    ]
    if not cno:
        return variants
    keep = [
        index
        for index in cno
        if (variants[index].get("height") or 0) >= CNO_MIN_HEIGHT
    ]
    if not keep:
        keep = [max(cno, key=lambda index: variants[index].get("height") or 0)]
    drop = set(cno) - set(keep)
    return [variant for index, variant in enumerate(variants) if index not in drop]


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


# A PenguPlay stream's name is a five-line block: the addon label and quality,
# then the movie title, then the release details, source and size. Remux shows
# the item itself above the list, so the label and the title line are noise,
# and five lines per source makes the list hard to scan on a TV.
PENGUPLAY_LABEL_RE = re.compile(r"^\W*PenguPlay\W*", re.I)


def trim_penguplay_name(text: str) -> str:
    """Drop a stream's addon label, movie-title and repeated source lines."""
    lines = []
    for line in str(text or "").splitlines():
        line = PENGUPLAY_LABEL_RE.sub("", line, count=1).strip()
        if not line or line.startswith(("\U0001f37f", "\U0001f4e1", "\U0001f6f0")):
            # 🍿 is the movie title Remux already shows above the list, 📡 the
            # series/episode title it shows there too, 🛰️ the provider the
            # first line already names
            continue
        lines.append(line)
    return "\n".join(lines)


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


def rung_uris(text: str) -> list[str]:
    """The variant playlists a master lists, in the order it lists them."""
    uris = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = next(
            (
                rest.strip()
                for rest in lines[index + 1 :]
                if rest.strip() and not rest.startswith("#")
            ),
            "",
        )
        if uri:
            uris.append(uri)
    return uris


def upstream_target(uri: str, base: dict | None = None) -> tuple[str, dict] | None:
    """The upstream URL and headers a playlist URI really stands for.

    The same mapping `Handler._rewrite_uri` applies: a provider resource token
    names the CDN that serves the file, so that CDN is what has to be asked.
    """
    if uri.startswith(("http://", "https://")):
        parts = urlsplit(uri)
        if parts.netloc != "pengu.uk":
            return uri, {}
        inner = unwrap_penguplay_direct(uri)
        if inner:
            return inner, {}
        resource = penguplay_resource(parts.path)
        if resource:
            return resource["url"], resource["headers"]
        return uri, {}
    if base:
        return urljoin(base["url"], uri), base.get("headers") or {}
    return None


def master_playable(
    text: str,
    base: dict | None = None,
    limit: int = MASTER_CHECK_RUNGS,
    timeout: float = MASTER_CHECK_TIMEOUT,
) -> bool:
    """False only when every rung checked is gone from the provider.

    A timeout, a connection error or any status other than 404/410 is
    "unknown", which always keeps the source: the client then gets exactly the
    master it would have got without the check.
    """
    uris = rung_uris(text)[: max(limit, 1)]
    if not uris:
        return True
    headers = {"User-Agent": PROXY_UA, "Accept": "*/*"}
    checked = 0
    for uri in uris:
        target = upstream_target(uri, base)
        if target is None:
            return True
        url, extra = target
        checked += 1
        try:
            with urlopen(
                Request(url, headers={**headers, **extra}), timeout=timeout
            ) as response:
                response.read(65536)
            return True
        except HTTPError as exc:
            if exc.code not in MASTER_CHECK_DEAD:
                return True
            exc.close()
        except (URLError, OSError, ValueError):
            return True
    return checked == 0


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
# How long a subtitle request may wait for the sources before answering with
# whatever is ready. Remux abandons an addon's subtitle answer after a hardcoded
# 5 s and caches the empty result for five minutes, so an addon that waits for
# the slowest source answers too late to be seen at all; the rest of the lookup
# keeps running and caches the merged list for the next request.
SUBTITLE_ANSWER_BUDGET = float(os.environ.get("SUBTITLE_ANSWER_BUDGET", "3.5"))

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


class SubtitleLookup:
    """One subtitle lookup in flight, shared by every request for its key.

    Each leg fills its slot as it finishes and the last one caches the merged
    answer, so a request only waits for as many legs as its budget allows
    while the rest keep running behind it.
    """

    def __init__(self, legs: dict):
        self.parts = {}
        self.done = {name: threading.Event() for name in legs}
        self.lock = threading.Lock()


class Addon:
    def __init__(
        self,
        play_base: str,
        penguplay_base: str = "",
        penguplay_origin: str = "",
    ):
        self.play_base = play_base.rstrip("/")
        self.library_url = (
            os.environ.get("LIBRARY_URL") or "http://library:8789"
        ).rstrip("/")
        self.penguplay_base = penguplay_base.rstrip("/")
        self.penguplay_origin = penguplay_origin.rstrip("/")
        # short, because the library fills a title's mirror tracks just after the
        # first answer for it: a long-ish 180 s keeps the list fresh enough to
        # pick them up without repeating the search on every open
        self.subtitle_cache = Cache(180)
        # key -> SubtitleLookup still running for it: a burst of requests for
        # one title (one per variant remux probes) joins the same lookup
        # instead of repeating every source's slow work
        self.subtitle_pending = {}
        self.subtitle_lock = threading.Lock()
        # the gateway's per-quality list costs a resolution pass, and it is
        # asked for inside PlaybackInfo: serve the last answer and refresh it
        # behind the request rather than making the client wait
        self.variant_cache = Cache(VARIANT_TTL)
        self.variant_miss = Cache(VARIANT_MISS_TTL)
        self.variant_empty = Cache(VARIANT_EMPTY_TTL)
        self.variant_last = {}
        self.variant_lock = threading.Lock()
        # key -> Event, set when that key's lookup has finished (either way)
        self.variant_pending = {}

    def manifest(self) -> dict:
        return {
            "id": "org.catalog.gateway",
            "version": "1.0.0",
            "name": "Gateway",
            "description": "On-demand HLS streams for the gateway's catalogue.",
            "types": ["movie", "series"],
            "resources": [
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
            "idPrefixes": ["tmdb:", "tt"],
            "behaviorHints": {"configurable": False},
        }

    def streams(self, kind: str, raw_id: str) -> dict:
        match = ID_RE.match(raw_id)
        if not match or not self.play_base:
            return {"streams": []}
        tmdb, season, episode = match.group(1), match.group(2), match.group(3)
        if kind == "movie":
            if season:
                return {"streams": []}
            key = ("movie", tmdb, None, None)
            url = f"{self.play_base}/play/movie/{tmdb}"
        else:
            if not season or not episode:
                return {"streams": []}
            key = ("tv", tmdb, int(season), int(episode))
            url = f"{self.play_base}/play/tv/{tmdb}/{int(season)}/{int(episode)}"
        variants = drop_low_cno(self.gateway_variants(key))
        def order(variant: dict) -> int:
            # The gateway already ranked its sources — KotoPlay before the press
            # mirrors, dub before sub — so that order is kept as it is; the one
            # thing moved is a 4K rendition, which stays offered behind the
            # 1080p the stack is tuned for. A stable sort keeps the rest.
            return 1 if (variant.get("height") or 0) > 1080 else 0

        streams = []
        for variant in sorted(variants, key=order):
            height = variant.get("height") or 0
            source = variant.get("label") or variant.get("source") or "Gateway"
            quality = f"{height}p" if height else "Auto"
            # the source and quality go in the path: remux dedupes a plain
            # HTTP stream by its URL with the query removed, so four versions
            # that differ only by ?height= collapse into one
            code = variant.get("source") or "auto"
            lang = variant.get("lang") or ""
            streams.append(
                {
                    "name": gateway_name(quality, source, variant),
                    "title": f"{quality} • {source}\n{source} via the gateway",
                    # the audio track belongs in the path: remux dedupes a
                    # plain HTTP stream by URL, so /dub and /sub must not collide
                    "url": f"{url}/{code}/{height}" + (f"/{lang}" if lang else ""),
                    # remux dedupes an HTTP stream by
                    # (filename, size, binge group, service, addon): without a
                    # filename the four renditions have identical keys and
                    # only the first survives the sync
                    "behaviorHints": {
                        "filename": f"{tmdb}.{f'{height}p' if height else 'auto'}.{code}"
                        + (f".{lang}" if lang else "")
                        + ".m3u8"
                    },
                }
            )
        # No variants, no stream: an "Auto • Gateway" guess at the adaptive
        # /play URL is a dead source when the gateway found no rendition for
        # this coordinate (its /play 404s for the same one) and is still
        # likely dead when the lookup merely failed to answer. Remux probes
        # the first source it is given, so offering the guess cost it 25-30 s
        # before falling through to the next addon (Chainsaw Man, 2026-12-01).
        return {"streams": streams}

    def gateway_variants(self, key: tuple) -> list:
        """The gateway's (source, quality) list for a title.

        A known list is returned at once and refreshed behind the request. A
        title seen for the first time is worth waiting for: Remux keeps the
        first answer it gets, so answering early with an empty list means the
        variants never reach the client. A title the gateway has already
        answered for and cannot serve returns no list at all, since there is
        nothing to wait for.
        """
        if not self.play_base:
            return []
        known = self.variant_last.get(key)
        if known and self.variant_cache.get(key) is not None:
            return list(known)
        # answered, and the answer was "nothing": waiting for the same walk
        # again only spends the play request's time
        if self.variant_empty.get(key):
            return []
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
        answered = False
        try:
            request = Request(
                self.library_url + path,
                headers={"Accept": "application/json", "User-Agent": USER_AGENT},
            )
            with urlopen(request, timeout=VARIANT_TIMEOUT) as response:
                payload = json.loads(response.read() or b"{}")
            found = payload.get("variants") or []
            if isinstance(found, list):
                variants = found
                answered = True
        except (HTTPError, URLError, OSError, ValueError, AttributeError) as exc:
            log(f"variant lookup failed for {key}: {type(exc).__name__}: {exc}")
        # store the answer before releasing the waiters, so a caller that wakes
        # up sees the list rather than the fallback
        if variants:
            self.variant_last[key] = variants
            self.variant_cache.set(key, True)
            log(f"gateway variants for {key}: {len(variants)}")
        elif answered:
            # the library resolved the title and found no HLS rendition, which
            # its /play answers 404 for as well: stop offering the gateway there
            self.variant_empty.set(key, True)
            log(f"gateway has no rendition for {key}")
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

        def search() -> list:
            """Tracks the subtitle addon finds for this title by IMDb id."""
            url = f"{SUBTITLE_ADDON}/subtitles/{stremio_type}/{identifier}.json"
            try:
                request = Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
                with urlopen(request, timeout=20) as response:
                    payload = json.loads(response.read() or b"{}")
            except (HTTPError, URLError, OSError, ValueError) as exc:
                log(f"subtitle lookup failed for {identifier}: {type(exc).__name__}: {exc}")
                payload = {}
            found = []
            for index, item in enumerate(payload.get("subtitles") or []):
                if not item.get("url"):
                    continue
                lang = canonical_language(item.get("lang") or "eng")
                if lang not in SUBTITLE_LANGS:
                    continue
                found.append(
                    {"id": item.get("id") or f"{imdb}-{index}", "url": item.get("url"), "lang": lang}
                )
            return found

        # The source's own tracks come first: they are timed to the encode the
        # player is watching, where a searched track was timed to another one.
        # Both lookups go out together and the answer goes out once the budget
        # is spent, with whichever have finished: Remux abandons the whole
        # answer after a hardcoded 5 s, so waiting for the slowest source (the
        # library's cold resolve, up to its own 15 s timeout) delivered nothing
        # at all (*Fury* answered 0 tracks until the legs were started
        # together, 2026-12-04; Arcane's library leg still times out).
        lookup = self._subtitle_lookup(
            key,
            identifier,
            {
                "own": lambda: self.library_subtitles(imdb, season, episode),
                "searched": search,
            },
        )
        deadline = time.monotonic() + SUBTITLE_ANSWER_BUDGET
        for event in lookup.done.values():
            event.wait(max(0.0, deadline - time.monotonic()))
        with lookup.lock:
            own = lookup.parts.get("own") or []
            searched = lookup.parts.get("searched") or []
            answered = len(lookup.parts)
        if answered < len(lookup.done):
            log(
                f"subtitle lookup for {identifier}: answered with "
                f"{answered}/{len(lookup.done)} sources after "
                f"{SUBTITLE_ANSWER_BUDGET:g} s"
            )
        return {"subtitles": own + searched}

    def _subtitle_lookup(self, key: tuple, identifier: str, legs: dict):
        """The lookup in flight for `key`, started if there is none.

        Each leg runs on its own daemon thread and records its answer as it
        finishes; the one that finishes last caches the merged list for the
        usual 180 s. A request that runs out of budget first still returns the
        legs that are ready, so the next one is answered from the cache.
        """
        with self.subtitle_lock:
            lookup = self.subtitle_pending.get(key)
            if lookup is not None:
                return lookup
            lookup = SubtitleLookup(legs)
            self.subtitle_pending[key] = lookup

        def fill(name: str, leg) -> None:
            found = []
            try:
                found = leg() or []
            except Exception as exc:  # a worker must not take the process down
                log(
                    f"subtitle lookup for {identifier} failed: "
                    f"{type(exc).__name__}: {exc}"
                )
            finally:
                with lookup.lock:
                    lookup.parts[name] = found
                    complete = len(lookup.parts) == len(lookup.done)
                    merged = (lookup.parts.get("own") or []) + (
                        lookup.parts.get("searched") or []
                    )
                if complete:
                    # cache before waking a waiter, so a request arriving right
                    # after it cannot start the same lookup again
                    self.subtitle_cache.set(key, {"subtitles": merged})
                    with self.subtitle_lock:
                        self.subtitle_pending.pop(key, None)
                lookup.done[name].set()

        for name, leg in legs.items():
            threading.Thread(
                target=fill,
                args=(name, leg),
                name=f"subtitle-{name}",
                daemon=True,
            ).start()
        return lookup

    def library_subtitles(self, imdb: str, season=None, episode=None) -> list:
        """Caption tracks the gateway's own source publishes for a title.

        The subtitle addon only searches OpenSubtitles, which carries no English
        for many anime episodes, while the gateway's source publishes its own
        tracks next to every episode. Asking it here is what puts those in front
        of a player; an unreachable gateway is simply an empty list, since the
        search can still answer on its own.
        """
        if not self.library_url:
            return []
        query = {"imdb": imdb}
        if season:
            query["season"] = int(season)
        if episode:
            query["episode"] = int(episode)
        url = f"{self.library_url}/api/subtitles?{urlencode(query)}"
        try:
            request = Request(
                url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
            )
            # the gateway asks every source at once, and a cold coordinate
            # costs it ~6 s (measured for Fury, 2026-12-04); the 8 s this used
            # to allow is close enough that a busy moment dropped the tracks,
            # and the merged answer is then cached as if there were none
            with urlopen(request, timeout=15) as response:
                payload = json.loads(response.read() or b"{}")
        except (HTTPError, URLError, OSError, ValueError) as exc:
            log(f"source subtitles unavailable for {imdb}: {type(exc).__name__}: {exc}")
            return []
        found = []
        for index, item in enumerate(payload.get("subtitles") or []):
            lang = canonical_language(item.get("lang") or "")
            if not item.get("url") or lang not in SUBTITLE_LANGS:
                continue
            source = str(item.get("source") or "Gateway").strip() or "Gateway"
            slug = re.sub(r"[^a-z0-9]+", "-", source.lower()).strip("-") or "source"
            found.append(
                {
                    # the id also names the download cache entry, so it has to
                    # differ per title as well as per track
                    "id": f"{imdb}-{slug}-{index}",
                    "url": item["url"],
                    "lang": lang,
                    # No `subtitleFileName`: the player never shows it (Remux
                    # builds `"{lang} - {CODEC} - External"` in
                    # conversions.rs) and it is not neutral either — a name like
                    # "CNO" parses as release metadata that conflicts with the
                    # source, so a source-cut track was ranked OtherRelease,
                    # behind every nameless searched one. Nameless ties fall
                    # back to position, which is the gateway's own order.
                }
            )
        return found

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
        if kind not in ("movie", "series"):
            return 404, {"error": "unknown type"}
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

    @staticmethod
    def _rewrite_uri(uri: str, base: dict | None = None) -> str:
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
            return Handler._direct_uri(resolved, base.get("headers") or {})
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
        if wanted_range and OPEN_RANGE_RE.match(wanted_range):
            # `bytes=0-` is the whole document as well, and keeping it stopped a
            # PenguPlay master from ever being reusable: a master's URL is
            # extensionless (`/play/<token>`), so the rule above does not see
            # it, and ffprobe's Range meant every probe missed the cache and
            # paid pengu.uk's relay again (0.5-2.7 s, measured 2026-12-05)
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
            stale = _stream_list_get(cache_key, STREAM_LIST_STALE_MAX)
            if stale:
                # A copy from the last 15 min answers immediately and the
                # refetch runs behind it: this request is the item's source
                # list, and pengu.uk's cold look at a title costs seconds.
                log(f"penguplay proxy {path} -> {stale[0]} stale, refreshing")
                self._send_raw(stale[0], "application/json", stale[1], head_only)
                _refresh_stream_list(cache_key, headers)
                return
        master_key = None
        if not head_only and (path.endswith(".m3u8") or "/play/" in path):
            master_key = url
            cached_master = _playlist_get(url)
            if cached_master:
                log(f"penguplay proxy {path} -> cached master")
                self._send_raw(
                    200, "application/vnd.apple.mpegurl", cached_master, head_only
                )
                return
        timeout = STREAM_LIST_TIMEOUT if cache_key else PROXY_TIMEOUT_SECS

        def open_upstream():
            """urlopen, asking again when the /play/ relay throttles a burst."""
            tries = 0
            while True:
                try:
                    return urlopen(
                        Request(
                            url,
                            headers=headers,
                            method="HEAD" if head_only else "GET",
                        ),
                        timeout=timeout,
                    )
                except HTTPError as exc:
                    if (
                        exc.code != 429
                        or cache_key
                        or not master_key
                        or tries >= PLAYLIST_RETRY_ATTEMPTS
                    ):
                        raise
                    tries += 1
                    exc.close()
                    log(f"penguplay proxy {path} -> 429, retry {tries}")
                    time.sleep(PLAYLIST_RETRY_DELAY * tries)

        try:
            response = open_upstream()
        except HTTPError as exc:
            stale = _stream_list_get(cache_key, STREAM_LIST_STALE_MAX) if cache_key else None
            if stale:
                log(f"penguplay proxy {path} -> {exc.code}, serving cached list")
                self._send_raw(stale[0], "application/json", stale[1], head_only)
                return
            if exc.code == 429 and cache_key:
                # pengu.uk throttles a burst of lookups, and the stream listing
                # is the one request Remux holds an item open for: relaying the
                # 429 makes its rate-limit middleware sleep 60 s per retry, so
                # the item's sources never load (measured 2026-12-02: a detail
                # request still pending after 150 s, retrying 429s). This source
                # has nothing to offer right now; the other addons still answer.
                log(f"penguplay proxy {path} -> 429, answering an empty list")
                self._send_raw(200, "application/json", b'{"streams":[]}', head_only)
                return
            if exc.code == 429 and master_key:
                cached = _playlist_get(master_key, PLAYLIST_STALE_MAX)
                if cached:
                    log(f"penguplay proxy {path} -> 429, serving cached master")
                    self._send_raw(
                        200, "application/vnd.apple.mpegurl", cached, head_only
                    )
                    return
                # fail as an unreachable source rather than as a rate limit: a
                # 429 here is what made four fallback probes fail in a row
                log(f"penguplay proxy {path} -> 429, failing the source")
                self._send(502, {"error": "penguplay rate limited"}, head_only)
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
            if cache_key:
                # nothing cached and the listing itself timed out or dropped:
                # this source has nothing to offer right now, so say so at once
                # rather than let Remux spend the rest of its 30 s waiting.
                log(f"penguplay proxy {path} -> no listing, answering an empty list")
                self._send(200, {"streams": []}, head_only)
                return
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
                if (
                    not head_only
                    and response.status == 200
                    and "#EXT-X-STREAM-INF" in text
                    and not master_playable(text, resource)
                ):
                    # A master whose rungs are gone probes as a source with no
                    # streams, which remux answers by transcoding nothing. Fail
                    # it here instead, so its probe fails and it moves to the
                    # next source (the fallback path in `probe_with_fallback`).
                    log(f"penguplay proxy {path}: every checked rung is gone upstream")
                    self._send(
                        502, {"error": "penguplay source removed upstream"}, head_only
                    )
                    return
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
                body = _processed_stream_list(response.read())
                if body is None:
                    log(f"penguplay proxy truncated json for {path}")
                    self._send(502, {"error": "penguplay truncated json"}, head_only)
                    return
                if cache_key and body not in EMPTY_STREAM_LISTS:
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
            log(f"upstream answered {exc.code} for {parsed.path}")
            status, payload = 502, {"error": f"upstream: {exc.code}"}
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
    play_base = os.environ.get("PLAY_BASE") or ""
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
        play_base,
        penguplay_base=penguplay,
        penguplay_origin=penguplay_origin,
    )
    server = AddonServer(("0.0.0.0", port), addon)
    print(f"catalog addon on :{port}", flush=True)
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
