#!/usr/bin/env python3
"""The sources behind the library's stable playback URL.

The library serves `.strm` files and HLS manifests; a provider is where those
bytes actually come from. For one TMDB coordinate every provider answers the
same two questions:

    variants(media)          what it can offer: quality, codec, size, language
    open(media, variant)     one playable playlist

and owns the fewer source-specific details behind them: what a proxy token has to
carry, and how a rendition is fetched. The gateway in front of the library only
ever sees a playlist, so a source can be replaced or added without touching a
`.strm` file: adding one is a module here and a line in `Registry.from_env`.

Language: a Japanese-anime source can offer both audio tracks, and an HLS master
states nothing of the sort, so `Variant.lang` is `"sub"`/`"dub"` for a source
that knows, and empty for one that does not. The proxy carries the same value so
a player that fetches a rendition directly gets that track.

Only the Python standard library is used.
"""

from __future__ import annotations

import base64
import http.client
import ipaddress
import os
import re
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

# A segment is a few megabytes: six seconds of 4K at 25 Mbps is ~19 MB, and an
# init section is far smaller. The body is read whole before it is proxied or
# prefetched, so a source that answers a segment URL with a whole file — or
# with a stream that never ends — allocates all of it: on 2026-12-04 the kernel
# OOM-killed a `python3` at 15-18 GB four times in ten minutes, and the
# library's prefetch asks for four segments at once. Refusing anything past
# this makes a broken segment fail like one, and the client moves to the next
# source instead of the host dying.
MAX_BODY_BYTES = int(
    os.environ.get("PROXY_MAX_SEGMENT_BYTES") or 64 * 1024 * 1024
)

# The heights a client recognises. Upstream encodes are letterboxed crops of one
# of these (a 2.39:1 4K arrives as 3840x1600, its 1080 rung as 1920x800), so a
# rendition is labelled with the tier it belongs to instead of the row count the
# crop happens to have.
HEIGHT_TIERS = (144, 240, 360, 480, 720, 1080, 1440, 2160, 4320)
LANGUAGES = ("sub", "dub")
# a listing offers the dub first: it is the track a show is watched in here,
# and a sub is the alternative a viewer asks for deliberately
LANG_RANK = {"dub": 0, "sub": 1}
# A caption track names its language three ways: a 639-1 code, a 639-2 code
# (`eng`) or a display name (`English`, `Spanish (- Espanol(Mexico))`). Players
# compare the two-letter form, so every spelling a source offers is normalised.
LANGUAGE_CODES = {
    "en": "en", "eng": "en", "english": "en",
    "es": "es", "spa": "es", "spanish": "es",
    "fr": "fr", "fre": "fr", "fra": "fr", "french": "fr",
    "de": "de", "ger": "de", "deu": "de", "german": "de",
    "it": "it", "ita": "it", "italian": "it",
    "pt": "pt", "por": "pt", "portuguese": "pt",
    "ru": "ru", "rus": "ru", "russian": "ru",
    "ar": "ar", "ara": "ar", "arabic": "ar",
    "ja": "ja", "jpn": "ja", "japanese": "ja",
    "ko": "ko", "kor": "ko", "korean": "ko",
    "zh": "zh", "chi": "zh", "zho": "zh", "chinese": "zh",
    "nl": "nl", "dut": "nl", "nld": "nl", "dutch": "nl",
    "pl": "pl", "pol": "pl", "polish": "pl",
    "tr": "tr", "tur": "tr", "turkish": "tr",
    "vi": "vi", "vie": "vi", "vietnamese": "vi",
    "id": "id", "ind": "id", "indonesian": "id",
    "th": "th", "tha": "th", "thai": "th",
    "he": "he", "heb": "he", "hebrew": "he",
    "sv": "sv", "swe": "sv", "swedish": "sv",
    "da": "da", "dan": "da", "danish": "da",
    "no": "no", "nor": "no", "norwegian": "no",
    "fi": "fi", "fin": "fi", "finnish": "fi",
    "el": "el", "gre": "el", "ell": "el", "greek": "el",
    "cs": "cs", "cze": "cs", "ces": "cs", "czech": "cs",
    "hu": "hu", "hun": "hu", "hungarian": "hu",
    "ro": "ro", "rum": "ro", "ron": "ro", "romanian": "ro",
    "uk": "uk", "ukr": "uk", "ukrainian": "uk",
    "tl": "tl", "fil": "tl", "filipino": "tl", "tagalog": "tl",
    "hi": "hi", "hin": "hi", "hindi": "hi",
}

FILENAME_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESOLUTION_RE = re.compile(r"\bRESOLUTION=(\d+)x(\d+)\b", re.I)
_BANDWIDTH_RE = re.compile(r"\bBANDWIDTH=(\d+)\b", re.I)
_CODECS_RE = re.compile(r'\bCODECS="([^"]*)"', re.I)
_EXTINF_RE = re.compile(r"#EXTINF:([0-9.]+)")
_MASTER_FLAG = "#EXT-X-STREAM-INF"


def language_code(*values) -> str:
    """The two-letter code a track's language is known by ("" when unknown).

    Values are tried in the order they are given, and each one is read whole
    and then up to its first decoration: `Spanish (- Espanol(Mexico))` is
    `spanish`, which is `es`.
    """
    for value in values:
        text = str(value or "").strip().lower()
        if not text:
            continue
        stem = re.split(r"[-(/]", text, 1)[0].strip()
        for candidate in (text, stem):
            code = LANGUAGE_CODES.get(candidate)
            if code:
                return code
    return ""


def safe_name(value, limit: int = 120) -> str:
    text = FILENAME_BAD_RE.sub(" ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:limit].rstrip(" .") or "Untitled"


def playlist_rungs(text: str) -> list:
    """Every rendition a master playlist lists, with what it declares about it.

    A master lists one `#EXT-X-STREAM-INF` per rendition, followed by its URI; a
    media playlist is a single quality whose height is only known once it is
    probed, so it declares none of this and the caller labels it "Auto".
    """
    if not text.lstrip().startswith("#EXTM3U"):
        return []
    lines = text.splitlines()
    rungs = []
    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        uri = ""
        for following in lines[index + 1:]:
            following = following.strip()
            if not following or following.startswith("#"):
                continue
            uri = following
            break
        resolution = _RESOLUTION_RE.search(line)
        bandwidth = _BANDWIDTH_RE.search(line)
        codecs = _CODECS_RE.search(line)
        rungs.append(
            {
                "height": int(resolution.group(2)) if resolution else 0,
                "width": int(resolution.group(1)) if resolution else 0,
                "bandwidth": int(bandwidth.group(1)) if bandwidth else 0,
                "codec": codec_name(codecs.group(1)) if codecs else "",
                "level": avc_level(codecs.group(1)) if codecs else 0,
                "uri": uri,
            }
        )
    return rungs


def playlist_qualities(text: str) -> list:
    """Every (height, bandwidth) a playlist offers."""
    qualities = [(rung["height"], rung["bandwidth"]) for rung in playlist_rungs(text)]
    if not qualities and "#EXTINF" in text:
        # a media playlist states no resolution until it is probed
        qualities.append((0, 0))
    return qualities


def origin(url: str) -> str:
    """The scheme and host of a URL, as `Origin` wants it."""
    parts = urlsplit(url)
    return (
        f"{parts.scheme}://{parts.netloc}"
        if parts.scheme and parts.netloc
        else ""
    )


def playlist_seconds(text: str) -> float:
    """How many seconds of video a media playlist lists (0 when it cannot say)."""
    total = 0.0
    for value in _EXTINF_RE.findall(text or ""):
        try:
            total += float(value)
        except ValueError:
            continue
    return total


_MEDIA_ATTR_RE = re.compile(r'([A-Z0-9-]+)=("([^"]*)"|[^,]*)')
_WEBVTT_HEADER = "WEBVTT"


def media_attributes(line: str) -> dict:
    """The attributes one `#EXT-X-MEDIA` line declares."""
    found = {}
    for match in _MEDIA_ATTR_RE.finditer(line or ""):
        value = match.group(3) if match.group(3) is not None else match.group(2)
        found[match.group(1)] = value
    return found


def subtitle_groups(text: str) -> list:
    """Every caption rendition a master declares, in the order it lists them.

    A source that publishes captions next to its stream names them here, and
    they are cut for that encode — which is the whole reason they are worth
    preferring over a track searched for by title, since a searched track was
    cut for another release and drifts by however much the two releases differ.
    """
    groups = []
    for line in (text or "").splitlines():
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        attributes = media_attributes(line)
        # `TYPE=SUBTITLES` is written unquoted by every source here, and a
        # quoted one by some masters, so the attribute itself is what decides
        if attributes.get("TYPE", "").strip('"').upper() != "SUBTITLES":
            continue
        if not attributes.get("URI"):
            continue
        label = attributes.get("NAME", "")
        # a master may tag its server onto the name (`English · BigBang`), and
        # that tag is not part of the language
        name = label.split(" · ")[0].strip()
        groups.append(
            {
                "uri": attributes.get("URI", ""),
                "lang": language_code(attributes.get("LANGUAGE", ""), name),
                "label": label,
                "default": attributes.get("DEFAULT", "").upper() == "YES",
            }
        )
    return groups


def playlist_segments(text: str) -> list:
    """Every segment URI a media playlist lists (tags and comments skipped)."""
    return [
        line.strip()
        for line in (text or "").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def join_webvtt(documents) -> str:
    """One WebVTT document from fragments that each carry their own header.

    A caption rendition under HLS is a list of WebVTT files and every fragment
    starts with its own `WEBVTT` line, so a client asking the gateway for a
    single `.vtt` gets the cues joined rather than the header repeated per
    fragment, which no parser accepts.
    """
    body = []
    for document in documents:
        lines = (
            str(document or "")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
            .split("\n")
        )
        start = 0
        if lines and lines[0].strip().upper().startswith(_WEBVTT_HEADER):
            start = 1
            # a fragment's own metadata (`X-TIMESTAMP-MAP=…`) is not shared
            while start < len(lines) and lines[start].strip() and ":" in lines[start]:
                start += 1
        body.extend(lines[start:])
    text = "\n".join(body).strip("\n")
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return f"{_WEBVTT_HEADER}\n\n{text}\n" if text else f"{_WEBVTT_HEADER}\n"


def srt_to_vtt(text: str) -> str:
    """An SRT caption file as WebVTT.

    A `.srt` re-served under a `.vtt` token is not readable by the player that
    asked for it: the document has to open with `WEBVTT` and its timestamps use
    a `.` before the milliseconds. Sources that publish SRT get converted here
    so the track is still the source's own.
    """
    document = str(text or "").lstrip("\ufeff")
    if document.lstrip().upper().startswith(_WEBVTT_HEADER):
        return document
    lines = []
    for line in document.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if "-->" in line:
            line = line.replace(",", ".")
        lines.append(line)
    return f"{_WEBVTT_HEADER}\n\n" + "\n".join(lines).strip("\n") + "\n"


def codec_name(codecs: str) -> str:
    """The codec a master's CODECS attribute names, as a viewer reads it."""
    for code in (part.strip().lower() for part in str(codecs or "").split(",")):
        if code.startswith(("avc1", "avc3")):
            return "H.264"
        if code.startswith(("hvc1", "hev1")):
            return "HEVC"
        if code.startswith(("dvh1", "dvhe")):
            return "DV"
        if code.startswith("av01"):
            return "AV1"
    return ""


def avc_level(codecs: str) -> int:
    """The AVC level a CODECS string declares, as level x10 (0 when not AVC).

    `avc1.640032` is High profile, level 0x32 = 50 = L5.0: a 2592-wide encode
    that no 1080p decoder takes, which is why the declared level has to reach
    the client and not just the codec name.
    """
    for code in (part.strip() for part in str(codecs or "").split(",")):
        if code.lower().startswith(("avc1.", "avc3.")) and len(code) >= 10:
            try:
                return int(code[-2:], 16)
            except ValueError:
                continue
    return 0


def tier_height(height: int) -> int:
    """The standard resolution a declared height belongs to (0 when unstated)."""
    if not height:
        return 0
    for tier in HEIGHT_TIERS:
        if height <= tier:
            return tier
    return HEIGHT_TIERS[-1]


PLACEHOLDER_HEADS = (b"\x89PNG", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")


def looks_like_placeholder(head: bytes) -> bool:
    """True for the padded image or HTML page served in place of video.

    Narrower than `looks_like_media`, deliberately: this only has to recognise
    the placeholder itself, so bytes it does not know (an encrypted segment,
    say) are left alone.
    """
    if not head:
        return False
    return head.startswith(PLACEHOLDER_HEADS) or head.lstrip()[:1] == b"<"


def looks_like_media(head: bytes) -> bool:
    """True when a segment starts with a video container, not a placeholder.

    Some upstreams answer with a PNG/JPEG fallback (hotlink or missing source)
    inside a playlist full of otherwise plausible segment URLs.
    """
    if not head:
        return False
    if (
        head.startswith(b"\x89PNG\r\n\x1a\n")
        or head.startswith(b"\xff\xd8\xff")
        or head[:6] in (b"GIF87a", b"GIF89a")
        or head.lstrip().startswith(b"<")
    ):
        return False
    if head.startswith(b"\x47"):
        return True
    # fMP4: the init segment starts with ftyp, media segments with moof/styp
    if len(head) >= 8 and head[4:8] in (b"ftyp", b"moof", b"styp", b"sidx"):
        return True
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return True
    # a TS stream may begin mid-packet; two 0x47 sync bytes 188 apart are a
    # reliable signal, and the image check above already rejected placeholders
    for index in range(min(len(head), 3 * 188)):
        if (
            head[index] == 0x47
            and index + 188 < len(head)
            and head[index + 188] == 0x47
        ):
            return True
    return False


def https_context():
    """A verifying TLS context without OpenSSL's strict-mode extras.

    Some sources serve a chain with no Authority Key Identifier. Browsers and
    curl accept it, and so does Python 3.12, but 3.13+ turns on X509 strict
    mode and the handshake fails with CERTIFICATE_VERIFY_FAILED — which reads
    as the source being down. The chain is still verified to a trusted root
    and the hostname still has to match.
    """
    context = ssl.create_default_context()
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return context


class UpstreamStatus(Exception):
    """An upstream answered with a 4xx/5xx instead of a body."""

    def __init__(self, status: int, headers, body: bytes, url: str):
        super().__init__(f"HTTP {status} for {url}")
        self.status = status
        self.headers = headers
        self.body = body
        self.url = url


class UpstreamPool:
    """Keep-alive connections for upstream GETs that are read in full.

    A player fetches a segment every few seconds, and a fresh urllib call pays
    a TCP and TLS handshake each time. Connections are only put back when the
    body was consumed completely; a partial read closes instead, so a half-read
    response can never be mistaken for the head of the next one.
    """

    def __init__(self, max_idle_per_host: int = 8, max_hosts: int = 64,
                 context=None):
        self._lock = threading.Lock()
        self._idle: dict = {}
        self._max_per_host = max_idle_per_host
        self._max_hosts = max_hosts
        # a host whose chain needs `https_context()` is passed its own context;
        # None keeps the default verification
        self._context = context

    @staticmethod
    def _key(parts):
        return (parts.scheme, parts.netloc.lower())

    def _connect(self, parts, timeout: float):
        if parts.scheme == "https":
            kwargs = {"context": self._context} if self._context else {}
            return http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=timeout, **kwargs
            )
        return http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)

    def _take(self, key):
        with self._lock:
            bucket = self._idle.get(key)
            if bucket:
                return bucket.pop()
        return None

    def _give_back(self, key, conn) -> None:
        with self._lock:
            if key not in self._idle and len(self._idle) >= self._max_hosts:
                conn.close()
                return
            bucket = self._idle.setdefault(key, [])
            if len(bucket) < self._max_per_host:
                bucket.append(conn)
                return
        conn.close()

    def _request(self, parts, headers, timeout: float):
        key = self._key(parts)
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        error = None
        attempt = 0
        while True:
            conn = self._take(key)
            if conn is None:
                conn = self._connect(parts, timeout)
            try:
                conn.request("GET", target, headers=headers)
                return key, conn, conn.getresponse()
            except (http.client.HTTPException, OSError) as exc:
                error = exc
                conn.close()
                # An idle connection the server has closed fails on send, and
                # a dropped connection is often the origin's momentary state
                # (a CDN resetting mid-burst), so a fresh connection is tried
                # again with a short backoff. A timeout gets one retry only: a
                # dead host must not hold the request for a multiple of it.
                if attempt >= 2 or (attempt >= 1 and isinstance(exc, TimeoutError)):
                    break
                time.sleep(0.25 * (attempt + 1))
                attempt += 1
        raise error

    def fetch(self, url: str, headers: dict, timeout: float,
              limit: int = 0, redirects: int = 5):
        """GET a URL, following redirects; returns (status, headers, body, url)."""
        parts = urlsplit(url)
        key, conn, response = self._request(parts, headers, timeout)
        if response.status in (301, 302, 303, 307, 308):
            location = response.getheader("Location")
            response.read()
            conn.close()
            if not location or not redirects:
                raise ProviderError(f"redirect without a target from {url}")
            return self.fetch(
                urljoin(url, location), headers, timeout, limit, redirects - 1
            )
        if response.status >= 400:
            body = response.read(65536)
            response.close()
            conn.close()
            raise UpstreamStatus(response.status, response.headers, body, url)
        try:
            if limit:
                body = response.read(limit)
            else:
                pieces = []
                total = 0
                while total < MAX_BODY_BYTES:
                    chunk = response.read(min(65536, MAX_BODY_BYTES - total))
                    if not chunk:
                        break
                    pieces.append(chunk)
                    total += len(chunk)
                if total >= MAX_BODY_BYTES and response.read(1):
                    raise ProviderError(
                        f"upstream body over {MAX_BODY_BYTES // (1024 * 1024)} MB "
                        f"for {url}",
                        transient=True,
                    )
                body = b"".join(pieces)
        except Exception:
            conn.close()
            raise
        reusable = not response.will_close and (not limit or len(body) == limit)
        response.close()
        if reusable:
            self._give_back(key, conn)
        else:
            conn.close()
        return response.status, response.headers, body, url


def allowed_url(url: str) -> bool:
    """Allow public HTTPS hosts; the proxy tokens are signed by the library."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host:
        return False
    if parts.username or parts.password:
        return False
    if host in ("localhost", "localhost.localdomain"):
        return False
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return not host.endswith(".local")
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
    )


class ProviderError(RuntimeError):
    """A source answered, but not with something this library can use.

    `transient` marks a failure worth retrying (a 5xx, a timeout, a dropped
    connection); a 404 or a "no result" payload is not, and retrying it just
    doubles the latency of every miss.
    """

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


class NoSource(ProviderError):
    """No playable HLS source exists for the requested title/episode."""


def encode_payload(payload: dict) -> str:
    """URL-safe base64 of a JSON token payload, without padding."""
    import json

    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode().rstrip("=")


def decode_payload(blob: str) -> dict:
    """The JSON token payload a base64 blob carries."""
    import json

    raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("invalid payload")
    return payload


@dataclass
class Media:
    """One TMDB coordinate."""

    kind: str                     # "movie" or "series"
    tmdb: int
    season: int | None = None
    episode: int | None = None
    title: str = ""

    @property
    def media_type(self) -> str:
        return "tv" if self.kind == "series" else "movie"


@dataclass
class Variant:
    """One rendition a provider offers, with everything the player is told."""

    source: str                    # provider key, e.g. "cno"
    label: str                     # as a viewer reads it, e.g. "CNO"
    height: int = 0
    width: int = 0
    bandwidth: int = 0
    codec: str = ""
    level: int = 0
    size: int = 0
    lang: str = ""                 # "sub"/"dub" for a source that knows

    @property
    def quality(self) -> str:
        return f"{self.height}p" if self.height else "Auto"

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "label": self.label,
            "height": self.height,
            "width": self.width,
            "bandwidth": self.bandwidth,
            "codec": self.codec,
            "level": self.level,
            "size": self.size,
            "lang": self.lang,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Variant":
        return cls(
            source=str(data.get("source") or ""),
            label=str(data.get("label") or ""),
            height=int(data.get("height") or 0),
            width=int(data.get("width") or 0),
            bandwidth=int(data.get("bandwidth") or 0),
            codec=str(data.get("codec") or ""),
            level=int(data.get("level") or 0),
            size=int(data.get("size") or 0),
            lang=str(data.get("lang") or ""),
        )


@dataclass
class Playlist:
    """A resolved master playlist and how to reach its renditions."""

    provider: str
    text: str
    base: str
    referer: str = ""
    transport: str = ""
    # the rendition to hand the player when the manifest is pinned to one
    height: int = 0
    fields: dict = field(default_factory=dict)


class Provider:
    """One source behind the library. Subclasses fill these in."""

    name = ""
    label = ""
    kinds = ("movie", "series")
    # Where this source belongs in a listing: a higher rank is offered first,
    # and is also the provider asked first when nothing is pinned. KotoPlay's
    # own encode of an anime episode comes before the press mirrors' copy of
    # the same episode, which is a different audio track of the same thing.
    rank = 0
    # When the last `variants()` call lost a rendition to a transient upstream
    # failure (a rate limit, a timeout). The list it produced is then short a
    # rendition, so it is not this source's answer for the coordinate.
    degraded_at = 0.0

    def normalize(self, url: str) -> str:
        """The URL that actually serves this URI (identity by default)."""
        return url

    def owns(self, source: str) -> bool:
        """True when `source` names this provider or one of its mirrors."""
        return source == self.name

    def variants(self, media: Media) -> list:
        """What this source offers for one coordinate (may be empty)."""
        raise NotImplementedError

    def note_degraded(self) -> None:
        """Mark the listing that just ran as transiently short a rendition."""
        self.degraded_at = time.monotonic()

    def degraded(self, since: float = 0.0) -> bool:
        """True when a rendition was lost transiently since `since`."""
        return self.degraded_at >= since

    def open(self, media: Media, variant: Variant | None) -> Playlist:
        """One playable master playlist, or raise `NoSource`."""
        raise NotImplementedError

    def subtitles(self, imdb: str, season=None, episode=None,
                  tmdb=None) -> list:
        """Caption tracks this source can name for a title (may be empty).

        A player's own subtitle lookup arrives with an IMDb id alone, so the
        library maps that id to TMDB and passes it as `tmdb` for the sources
        that resolve by it; a source whose own index is keyed by IMDb ignores
        it. Each track is `{"lang", "label", "url", "referer"}`, plus an
        optional `extra` the proxy token carries to this source's `fetch` — the
        URL is the source's own caption file, not anything this library serves.
        """
        return []

    def token(self, url: str, referer: str, transport: str) -> dict:
        """Extra proxy-token fields this source's renditions need."""
        return {}

    def forget(self, media_type: str, tmdb_id: int, season=None,
               episode=None) -> int:
        """Drop this source's cached resolution for one coordinate.

        Called when one of its segments turns out to be a placeholder or a
        dead URL, so the next request does not pick the same answer again.
        """
        return 0

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> tuple:
        """(content type, body) for one playlist or segment URL."""
        raise NotImplementedError

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        """The text of one playlist URL."""
        raise NotImplementedError

    def stats(self) -> dict:
        return {}


class Registry:
    """The providers to try, in order."""

    def __init__(self, providers, log=None):
        # the rank is what a listing shows first and what auto-play asks first;
        # the sort is stable, so equal ranks keep the configured order
        self.providers = sorted(
            (provider for provider in providers if provider),
            key=lambda provider: -(provider.rank or 0),
        )
        self.log = log or (lambda message: None)
        self._by_name = {provider.name: provider for provider in self.providers}

    def __contains__(self, name: str) -> bool:
        return name in self._by_name

    def get(self, name: str) -> Provider | None:
        return self._by_name.get(name)

    def provider_for(self, source: str) -> Provider | None:
        """The provider behind a variant/mirror key (`cno`, `j5wq`, ...)."""
        for provider in self.providers:
            if provider.owns(source):
                return provider
        return None

    def variants(self, media: Media) -> list:
        """Every provider's renditions for one coordinate, best first.

        A provider that cannot answer is skipped rather than failing the list:
        one source being down must not hide the others' renditions. The
        providers are independent, so they are asked together: this is the call
        a client makes before it can start playing, and asking a timeout-prone
        source after a slow one paid the sum of their latencies.

        The order is a preference, not a resolution ladder: a provider's rank
        first (so an anime source's encode of an episode outranks a mirror's
        copy of it even when only the mirror declares a height), then the
        audio track (dub before sub), then the rendition itself.
        """
        usable = [p for p in self.providers if media.kind in p.kinds]

        def collect(provider) -> list:
            try:
                return list(provider.variants(media))
            except Exception as exc:  # a source that is down is simply absent
                self.log(
                    f"variants: {provider.name} unavailable for "
                    f"{media.kind} {media.tmdb}: {type(exc).__name__}: {exc}"
                )
                # A 429 or a timeout is not this source's answer, so the list
                # that comes back without it must not be cached as one.
                if isinstance(exc, ProviderError) and exc.transient:
                    provider.note_degraded()
                return []

        if len(usable) > 1:
            # map keeps the providers' configured order, which is what ties
            # are broken on below
            with ThreadPoolExecutor(max_workers=len(usable)) as pool:
                batches = list(pool.map(collect, usable))
        else:
            batches = [collect(provider) for provider in usable]
        found = [variant for batch in batches for variant in batch]
        # ties keep the providers' own order, which is the order their
        # renditions were listed in
        found.sort(key=self.preference)
        return found

    def preference(self, variant: Variant) -> tuple:
        """Sort key for a listing: source rank, audio track, then rendition."""
        provider = self.provider_for(variant.source)
        return (
            -(provider.rank if provider else 0),
            LANG_RANK.get(variant.lang, 0),
            -(variant.height or 0),
            -variant.bandwidth,
        )

    def open(self, media: Media, variant: Variant | None = None) -> Playlist:
        """The first provider that has a playable playlist for a coordinate.

        `variant` pins one source and rendition; without one every provider is
        asked in order, so adding a source never has to change a `.strm` file.
        """
        if variant is not None:
            provider = self.provider_for(variant.source)
            if provider is None:
                raise NoSource(f"no provider named {variant.source!r}")
            return provider.open(media, variant)
        failures = []
        for provider in self.providers:
            if media.kind not in provider.kinds:
                continue
            try:
                return provider.open(media, None)
            except Exception as exc:
                failures.append(f"{provider.name}: {exc}")
        raise NoSource(
            f"no HLS stream for {media.media_type} {media.tmdb}"
            + (f" S{media.season:02d}E{media.episode:02d}"
               if media.season is not None and media.episode is not None else "")
            + (f": {'; '.join(failures)}" if failures else "")
        )

    def stats(self) -> dict:
        stats = {}
        for provider in self.providers:
            try:
                stats[provider.name] = provider.stats()
            except Exception as exc:
                stats[provider.name] = {"error": f"{type(exc).__name__}: {exc}"}
        return stats


class Cache:
    """Small TTL map: a resolved answer reused for a few minutes."""

    def __init__(self, ttl: float, size: int = 1024):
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

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
        return count

    def drop(self, predicate) -> int:
        """Remove every entry whose key satisfies `predicate`."""
        with self._lock:
            stale = [key for key in self._items if predicate(key)]
            for key in stale:
                self._items.pop(key, None)
        return len(stale)

    def set(self, key, value) -> None:
        with self._lock:
            self._items[key] = (time.time(), value)
            if len(self._items) > self.size:
                oldest = sorted(self._items.items(), key=lambda pair: pair[1][0])
                for stale, _ in oldest[: len(self._items) - self.size]:
                    self._items.pop(stale, None)


def int_env(*names, default=None):
    value = _env(*names)
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


def _env(*names, default=None):
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default
