#!/usr/bin/env python3
"""Library writer and stream gateway for the request catalogue.

The catalogue front-end (https://pressplayz.top/) lists titles: its watch pages
carry the TMDB id and embed a VidNest player. The playable HLS streams therefore
come from VidNest's public stream API, which this service queries directly by
TMDB id. It writes `.strm` files pointing at the stable gateway
(`/play/...`) and proxies the resolved manifest's segments with the upstream
headers.

CNO (beta.cno.to) is asked first, because it usually resolves directly from a
TMDB id without going through the VidNest API. VidNest remains the fallback:
its upstreams (Nova/Comet/Zenith/Raven) are walked in order, taking the first
HLS answer. Direct MP4 and DASH answers are skipped: the `.strm`
playback here is HLS-only.

Wire contract:

    POST /api/select
      {tmdb_id, media_type, title, year, seasons, season_counts}
    GET  /play/movie/{tmdb}
    GET  /play/tv/{tmdb}/{season}/{episode}
    GET  /p/{signed-token}

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import base64
import collections
import gzip
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import sys
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import (
    parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit,
)
from urllib.request import Request, urlopen
from xml.sax.saxutils import escape as xml_escape

DEFAULT_PORT = 8789
DEFAULT_API_BASE = "https://vidnest.pro"
DEFAULT_SITE_URL = "https://pressplayz.top"
DEFAULT_CNO_BASE = "https://beta.cno.to"
# CNO moved its renditions to the apex host: a multi-audio master (every anime
# title) hands out `/api/v/<token>` URIs, and beta.cno.to answers those with a
# redirect to the same path and then a 404. cno.to serves the playlist, but only
# over HTTP/2 — HTTP/1.1 gets Cloudflare's 403 challenge page.
DEFAULT_CNO_MEDIA_BASE = "https://cno.to"
# the key the VidNest web player sends; it is public in the site's JS bundle
DEFAULT_PLAYER_KEY = "3a67e8866ae1d2bb9e81fe7f73315a56eb3bdf5e3e755c7554c8be6910aa6b13"
# The upstream list is read from the player's own JS bundle on first use, so a
# source that is added or retired upstream needs no code change. This list is
# only the fallback for when the bundle cannot be read; Nova (the default) only
# has movies, Comet covers most of Severance S1, Raven covers the rest.
DEFAULT_SOURCES = "j5wq,q7mv,vidora"
# VidNest hands out `https://<cdn>/proxy?url=<target>&data=<base64>` for some
# upstreams. The `data` blob is `Origin=<origin>|Referer=<referer>` and those
# upstreams answer 403 without them; the wrapper's own segment paths serve a
# 1x1 placeholder image, so the target has to be fetched directly.
DEFAULT_UPSTREAM_HEADERS = ("Origin", "Referer")
# CNO's /screen/master only answers with a `g=` gate token, which its own
# /screen-api/pass.js mints by running an obfuscated browser challenge. The
# token is `base36(<expiry unix>).<12 chars>.<16 chars>`.
CNO_GATE_RE = re.compile(r"^[0-9a-z]{6,8}\.[\w-]{12}\.[\w-]{16}$")
CNO_GATE_SCRIPT = r"""
const fs = require('fs'), vm = require('vm');
const ua = process.argv[2] || '';
const code = fs.readFileSync(process.argv[3], 'utf8');
const callback = process.argv[4] || 'gate';
function el(tag) {
  return {
    tagName: tag.toUpperCase(), nodeName: tag.toUpperCase(), nodeType: 1,
    childNodes: [], children: [], style: {}, dataset: {}, attributes: [],
    canPlayType: () => '', play: () => {}, pause: () => {}, load: () => {},
    addEventListener: () => {}, removeEventListener: () => {},
    appendChild: (c) => c, removeChild: (c) => c, getContext: () => null,
    setAttribute: () => {}, getAttribute: () => null,
    querySelector: () => null, querySelectorAll: () => [],
    paused: true, duration: 0, readyState: 0, currentTime: 0, src: '',
    clientWidth: 0, clientHeight: 0, width: 0, height: 0,
    offsetWidth: 0, offsetHeight: 0, innerHTML: '', textContent: '',
  };
}
const sandbox = {
  document: {
    nodeType: 9, nodeName: '#document', readyState: 'complete', cookie: '',
    documentElement: { nodeName: 'HTML', nodeType: 1 },
    body: el('body'), head: el('head'),
    createElement: (t) => el(t), createTextNode: () => ({}),
    addEventListener: () => {}, removeEventListener: () => {},
    getElementsByTagName: () => [], querySelector: () => null,
    querySelectorAll: () => [], referrer: 'https://beta.cno.to/',
    hidden: false, visibilityState: 'visible',
  },
  navigator: {
    userAgent: ua, language: 'en-US', languages: ['en-US'], platform: 'Win32',
    hardwareConcurrency: 8, deviceMemory: 8, webdriver: false,
    cookieEnabled: true, plugins: { length: 3 }, mimeTypes: { length: 2 },
  },
  screen: { width: 1920, height: 1080, availWidth: 1920, availHeight: 1040, colorDepth: 24 },
  location: { href: 'https://beta.cno.to/', hostname: 'beta.cno.to',
              pathname: '/', protocol: 'https:', search: '' },
  localStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
  setTimeout: (f) => { try { f(); } catch (e) {} return 0; },
  setInterval: () => 0, clearTimeout: () => {}, clearInterval: () => {},
  requestAnimationFrame: (f) => { try { f(0); } catch (e) {} return 0; },
  console,
};
sandbox.window = sandbox; sandbox.self = sandbox; sandbox.globalThis = sandbox;
sandbox.top = sandbox; sandbox.parent = sandbox;
sandbox[callback] = (tok, why) => { sandbox.__tok = tok; sandbox.__why = why || ''; };
vm.createContext(sandbox);
try { vm.runInContext(code, sandbox, { timeout: 5000 }); }
catch (e) { console.error('eval:', String((e && e.stack) || e).split('\n')[0]); }
process.stdout.write(JSON.stringify({ token: sandbox.__tok || '', why: sandbox.__why || '' }));
"""
# the player's source menu entries look like {key:`j5wq`,label:`Raven`,lang:...
SOURCE_KEY_RE = re.compile(r"\{key:`([a-z0-9]{2,16})`,label:`[^`]*`,lang:")
BUNDLE_SRC_RE = re.compile(r"/assets/[A-Za-z0-9._-]+\.js")
# the landing page does not load the app; its demo links are title pages that do
TITLE_LINK_RE = re.compile(r'href="(/(?:movie|tv)/\d+[^"]*)"')
DEFAULT_SOURCE_TTL = 6 * 3600
# the upstreams hand segments over unevenly (measured 0.9-25 s for the same
# file), which is longer than a player's buffer tolerates, so the next few
# segments are fetched while the current one plays
DEFAULT_PREFETCH_MB = 192
DEFAULT_PREFETCH_AHEAD = 6
DEFAULT_PREFETCH_WORKERS = 4
# 0 offers every rendition the upstream lists, so the player can pick and
# switch quality itself. Some 1080p variants cannot sustain realtime (measured
# ~0.5x on the Blues Brothers source), depending on how much headroom the box
# has to spare; set PRESS_MAX_HEIGHT to a number to trim the top of the ladder.
DEFAULT_MAX_HEIGHT = 0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
FILENAME_BAD_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
URI_ATTR_RE = re.compile(r"""URI=(?:"([^"]+)"|'([^']+)')""")
_RESOLUTION_RE = re.compile(r"\bRESOLUTION=(\d+)x(\d+)\b", re.I)
_BANDWIDTH_RE = re.compile(r"\bBANDWIDTH=(\d+)\b", re.I)
_CODECS_RE = re.compile(r'\bCODECS="([^"]*)"', re.I)
_EXTINF_RE = re.compile(r"#EXTINF:([0-9.]+)")


class PressError(RuntimeError):
    """VidNest answered, but not with something this adapter can use.

    `transient` marks a failure worth retrying (a 5xx, a timeout, a dropped
    connection); a 404 or a "no result" payload is not, and retrying it just
    doubles the latency of every miss.
    """

    def __init__(self, message: str, transient: bool = False):
        super().__init__(message)
        self.transient = transient


class NoSource(PressError):
    """No playable HLS source exists for the requested title/episode."""


def safe_name(value, limit: int = 120) -> str:
    text = FILENAME_BAD_RE.sub(" ", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:limit].rstrip(" .") or "Untitled"


def _parse_list(value) -> list:
    return [part.strip() for part in str(value or "").split(",") if part.strip()]


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _float(value, default=None):
    try:
        return float(value)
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

    def set(self, key, value) -> None:
        with self._lock:
            self._items[key] = (time.time(), value)
            if len(self._items) > self.size:
                oldest = sorted(self._items.items(), key=lambda pair: pair[1][0])
                for stale, _ in oldest[: len(self._items) - self.size]:
                    self._items.pop(stale, None)


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


SOURCE_LABELS = {"cno": "CNO", "vidnest": "VidNest"}


def _source_label(source: str) -> str:
    """The provider's name as a viewer should read it."""
    return SOURCE_LABELS.get(source.lower(), source.capitalize())


def _codec_name(codecs: str) -> str:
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


def _playlist_seconds(text: str) -> float:
    """How many seconds of video a media playlist lists (0 when it cannot say)."""
    total = 0.0
    for value in _EXTINF_RE.findall(text or ""):
        try:
            total += float(value)
        except ValueError:
            continue
    return total


def _avc_level(codecs: str) -> int:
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


def _playlist_rungs(text: str) -> list:
    """Every rendition a master playlist lists, with what it declares about it.

    A master lists one #EXT-X-STREAM-INF per rendition, followed by its URI; a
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
                "codec": _codec_name(codecs.group(1)) if codecs else "",
                "level": _avc_level(codecs.group(1)) if codecs else 0,
                "uri": uri,
            }
        )
    return rungs


def _playlist_qualities(text: str) -> list:
    """Every (height, bandwidth) a playlist offers."""
    qualities = [(rung["height"], rung["bandwidth"]) for rung in _playlist_rungs(text)]
    if not qualities and "#EXTINF" in text:
        # a media playlist states no resolution until it is probed
        qualities.append((0, 0))
    return qualities


# The heights a client recognises. Upstream encodes are letterboxed crops of one
# of these (a 2.39:1 4K arrives as 3840x1600, its 1080 rung as 1920x800), so a
# rendition is labelled with the tier it belongs to instead of the row count the
# crop happens to have.
HEIGHT_TIERS = (144, 240, 360, 480, 720, 1080, 1440, 2160, 4320)


def _tier_height(height: int) -> int:
    """The standard resolution a declared height belongs to (0 when unstated)."""
    if not height:
        return 0
    for tier in HEIGHT_TIERS:
        if height <= tier:
            return tier
    return HEIGHT_TIERS[-1]


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return (
        f"{parts.scheme}://{parts.netloc}/"
        if parts.scheme and parts.netloc
        else url
    )


def _looks_like_media(head: bytes) -> bool:
    """True when a segment starts with a video container, not a placeholder.

    Some VidNest upstreams answer with a PNG/JPEG fallback (hotlink or missing
    source) inside a playlist full of otherwise plausible segment URLs.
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

    def __init__(self, max_idle_per_host: int = 8, max_hosts: int = 64):
        self._lock = threading.Lock()
        self._idle: dict = {}
        self._max_per_host = max_idle_per_host
        self._max_hosts = max_hosts

    @staticmethod
    def _key(parts):
        return (parts.scheme, parts.netloc.lower())

    def _connect(self, parts, timeout: float):
        if parts.scheme == "https":
            return http.client.HTTPSConnection(
                parts.hostname, parts.port, timeout=timeout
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
        # one retry: an idle connection the server has closed fails on send,
        # and a fresh one has to be tried before the request is lost
        for _attempt in (0, 1):
            conn = self._take(key)
            if conn is None:
                conn = self._connect(parts, timeout)
            try:
                conn.request("GET", target, headers=headers)
                return key, conn, conn.getresponse()
            except (http.client.HTTPException, OSError) as exc:
                error = exc
                conn.close()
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
                raise PressError(f"redirect without a target from {url}")
            return self.fetch(
                urljoin(url, location), headers, timeout, limit, redirects - 1
            )
        if response.status >= 400:
            body = response.read(65536)
            response.close()
            conn.close()
            raise UpstreamStatus(response.status, response.headers, body, url)
        try:
            body = response.read(limit) if limit else response.read()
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


class Source:
    """The VidNest stream lookup used by the catalogue's watch pages."""

    def __init__(
        self,
        api_base: str = DEFAULT_API_BASE,
        site_url: str = DEFAULT_SITE_URL,
        player_key: str = DEFAULT_PLAYER_KEY,
        sources: str = "",
        max_height: int = DEFAULT_MAX_HEIGHT,
        cno_base: str = DEFAULT_CNO_BASE,
        cno_media_base: str = DEFAULT_CNO_MEDIA_BASE,
        timeout: float = 20.0,
    ):
        self.api_base = api_base.rstrip("/")
        self.site_url = site_url.rstrip("/")
        self.player_key = player_key
        # an explicit PRESS_SOURCES is an override; empty means "ask the player"
        self.configured_sources = _parse_list(sources)
        self.sources = self.configured_sources or _parse_list(DEFAULT_SOURCES)
        self.discovered_sources = []
        self.discovery_error = ""
        self.source_ttl = float(
            os.environ.get("PRESS_SOURCE_TTL", DEFAULT_SOURCE_TTL)
        )
        self._sources_at = 0.0
        self._sources_lock = threading.Lock()
        # per-host Origin/Referer learned from a proxy wrapper's `data` blob
        self._upstream = {}
        self._upstream_lock = threading.Lock()
        # which upstream the last resolution settled on, for the variant list
        self.chosen_source = ""
        self.chosen_text = ""
        # hosts that want a particular Referer; CNO's CDN rejects VidNest's
        self._host_referers = {}
        self.gate_token = ""
        self.gate_expiry = 0.0
        self.gate_error = ""
        self._gate_lock = threading.Lock()
        self.max_height = _int(max_height, DEFAULT_MAX_HEIGHT) or 0
        self.cno_base = (cno_base or "").rstrip("/")
        self.cno_media_base = (cno_media_base or "").rstrip("/")
        self.cno_referer = (self.cno_base + "/") if self.cno_base else ""
        self.timeout = float(timeout)
        self._pool = UpstreamPool()
        # the player only accepts requests carrying its own page as the referer
        self.referer = self.api_base + "/"

    def _learn_referer(self, url: str, referer: str) -> None:
        if not url or not referer:
            return
        host = urlsplit(url).netloc.lower()
        if host:
            with self._upstream_lock:
                self._host_referers[host] = referer

    def referer_for(self, url: str) -> str:
        """Pick the page a request should look like it came from.

        VidNest wants its own origin; CNO's CDN rejects that referer with a 403.
        """
        with self._upstream_lock:
            learned = self._host_referers.get(urlsplit(url).netloc.lower())
        if learned:
            return learned
        target = urlsplit(url).netloc.lower()
        for base in (self.cno_base, self.cno_media_base):
            origin = urlsplit(base) if base else None
            if origin and origin.netloc and target == origin.netloc.lower():
                return f"{origin.scheme}://{origin.netloc}/"
        return self.referer

    def _cno_home(self, url: str) -> str:
        """Point a CNO rendition URI at the host that still serves it.

        A master lists its renditions as `/api/v/<token>`; beta.cno.to answers
        those with a redirect to themselves and then a 404, while cno.to serves
        the playlist. Anything else is passed through untouched.
        """
        if not self.cno_media_base:
            return url
        parts = urlsplit(url)
        media = urlsplit(self.cno_media_base)
        if not parts.netloc or not media.netloc:
            return url
        if not parts.path.startswith("/api/v/"):
            return url
        if parts.netloc.lower() == media.netloc.lower():
            return url
        return urlunsplit((media.scheme, media.netloc, parts.path, parts.query, ""))

    def cno_transport(self, url: str) -> bool:
        """True when a URL belongs to CNO, whose playlists need HTTP/2.

        urllib speaks HTTP/1.1 only, and Cloudflare answers that with a 403
        challenge page instead of the playlist.
        """
        if not self.cno_base or not url:
            return False
        host = urlsplit(url).netloc.lower()
        for base in (self.cno_base, self.cno_media_base):
            origin = urlsplit(base) if base else None
            if origin and origin.netloc and host == origin.netloc.lower():
                return True
        return False

    def _headers(self, accept: str = "application/json", url: str = "") -> dict:
        headers = {
            "Accept": accept,
            "Accept-Encoding": "identity",
            "User-Agent": USER_AGENT,
            "Referer": self.referer_for(url) if url else self.referer,
        }
        if self.player_key:
            headers["x-player-key"] = self.player_key
        headers.update(self.upstream_headers(url))
        return headers

    def upstream_headers(self, url: str) -> dict:
        """Origin/Referer an upstream demands, learned from a `data` blob."""
        if not url:
            return {}
        host = urlsplit(url).netloc.lower()
        with self._upstream_lock:
            return dict(self._upstream.get(host) or {})

    @staticmethod
    def _data_headers(blob: str) -> dict:
        if not blob:
            return {}
        try:
            raw = base64.urlsafe_b64decode(blob + "=" * (-len(blob) % 4))
            text = raw.decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return {}
        headers = {}
        for entry in text.split("|"):
            name, _, value = entry.partition("=")
            name = name.strip()
            canonical = next(
                (
                    known
                    for known in DEFAULT_UPSTREAM_HEADERS
                    if known.lower() == name.lower()
                ),
                "",
            )
            if canonical and value.strip():
                headers[canonical] = value.strip()
        return headers

    def _unwrap(self, url: str) -> str:
        """Return the URL behind a CDN proxy wrapper, remembering its headers."""
        parts = urlsplit(url)
        if not parts.query:
            return url
        query = parse_qs(parts.query)
        target = (query.get("url") or [""])[0]
        blob = (query.get("data") or [""])[0]
        if not target or not blob or not self._allowed_url(target):
            return url
        headers = self._data_headers(blob)
        if headers:
            host = urlsplit(target).netloc.lower()
            with self._upstream_lock:
                self._upstream[host] = headers
        return target

    def _allowed_url(self, url: str) -> bool:
        """Allow public HTTPS hosts; the proxy tokens are signed by this service."""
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

    def _fetch(self, url: str, accept: str = "application/json", limit: int = 0):
        url = self._unwrap(url)
        if not self._allowed_url(url):
            raise PressError(f"blocked untrusted upstream URL: {url}")
        try:
            status, headers, body, _final = self._pool.fetch(
                url, self._headers(accept, url), self.timeout, limit
            )
        except UpstreamStatus as exc:
            if exc.status == 404:
                raise NoSource(f"HTTP 404 for {url}") from exc
            raise PressError(
                f"HTTP {exc.status} for {url}", transient=exc.status >= 500
            ) from exc
        except (URLError, OSError, ValueError, http.client.HTTPException) as exc:
            raise PressError(
                f"{type(exc).__name__} for {url}: {exc}", transient=True
            ) from exc
        return status, headers, body

    def _json(self, url: str):
        _, _, body = self._fetch(url)
        try:
            payload = json.loads(body.decode("utf-8", "replace"))
        except ValueError as exc:
            raise PressError(f"expected JSON from {url}") from exc
        return payload

    def _text(self, url: str):
        """Return (playlist text, the URL it was finally fetched from)."""
        url = self._unwrap(url)
        if self.cno_transport(url):
            # CNO's playlists need HTTP/2, which is why they go through curl
            body = self._curl_bytes(url, self.cno_referer or self.referer)
            return body.decode("utf-8", "replace"), url
        _, _, body = self._fetch(
            url, "application/vnd.apple.mpegurl,*/*", limit=5_000_000
        )
        return body.decode("utf-8", "replace"), url

    def _bundle_paths(self) -> list:
        """Find the player's JS bundle.

        The site's landing page is documentation and does not load the app, so
        a bundle is linked from the title pages it links to instead.
        """
        page = self.api_base + "/"
        _, _, body = self._fetch(page, "text/html,*/*", limit=2_000_000)
        html = body.decode("utf-8", "replace")
        bundles = BUNDLE_SRC_RE.findall(html)
        if bundles:
            return bundles
        seen = []
        for path in TITLE_LINK_RE.findall(html):
            if path in seen or len(seen) >= 3:
                continue
            seen.append(path)
            try:
                _, _, title_page = self._fetch(
                    urljoin(page, path), "text/html,*/*", limit=2_000_000
                )
            except PressError:
                continue
            bundles = BUNDLE_SRC_RE.findall(
                title_page.decode("utf-8", "replace")
            )
            if bundles:
                return bundles
        return []

    def _discover_sources(self) -> list:
        """Read the player's upstream list out of its JS bundle."""
        page = self.api_base + "/"
        bundles = self._bundle_paths()
        if not bundles:
            raise PressError(f"no player bundle linked from {page}")
        keys = []
        for path in bundles:
            try:
                _, _, script = self._fetch(
                    urljoin(page, path), "*/*", limit=8_000_000
                )
            except PressError:
                continue
            for key in SOURCE_KEY_RE.findall(script.decode("utf-8", "replace")):
                if key not in keys:
                    keys.append(key)
        if not keys:
            raise PressError(f"no sources listed in {page}")
        return keys

    def refresh_sources(self, force: bool = False) -> list:
        """Re-read the upstream list, at most once per source_ttl.

        Failing to read it is not fatal: the previous list (or the fallback)
        stays in use and the next resolve tries again a TTL later.
        """
        now = time.time()
        with self._sources_lock:
            if not force and now - self._sources_at < self.source_ttl:
                return list(self.sources)
        try:
            discovered = self._discover_sources()
        except (PressError, OSError, ValueError) as exc:
            with self._sources_lock:
                self._sources_at = now
                self.discovery_error = f"{type(exc).__name__}: {exc}"
                return list(self.sources)
        with self._sources_lock:
            self._sources_at = now
            self.discovery_error = ""
            self.discovered_sources = discovered
            if not self.configured_sources:
                self.sources = discovered
            return list(self.sources)

    def _mint_gate_token(self) -> str:
        """Run CNO's pass.js challenge; it calls back with the `g=` token."""
        node = shutil.which("node")
        if not node:
            raise PressError("node is not installed, so CNO's gate cannot be minted")
        callback = "cb" + secrets.token_hex(4)
        query = urlencode({"c": callback, "_": format(int(time.time()), "x")})
        _, _, body = self._fetch(
            f"{self.cno_base}/screen-api/pass.js?{query}",
            "text/javascript",
            limit=200_000,
        )
        with tempfile.TemporaryDirectory() as tmp:
            challenge = Path(tmp) / "challenge.js"
            challenge.write_bytes(body)
            runner = Path(tmp) / "gate.js"
            runner.write_text(CNO_GATE_SCRIPT, encoding="utf-8")
            try:
                result = subprocess.run(
                    [node, str(runner), USER_AGENT, str(challenge), callback],
                    capture_output=True,
                    timeout=self.timeout + 10,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise PressError(f"gate challenge failed: {exc}") from exc
        stdout = result.stdout.decode("utf-8", "replace").strip()
        try:
            payload = json.loads(stdout or "{}")
        except ValueError as exc:
            raise PressError(f"gate challenge printed {stdout[:80]!r}") from exc
        token = str(payload.get("token") or "")
        if not CNO_GATE_RE.match(token):
            detail = payload.get("why") or result.stderr.decode("utf-8", "replace")[:80]
            raise PressError(f"gate challenge returned no token ({detail})")
        return token

    def gate(self) -> str:
        """The current CNO gate token, minted again once it is about to lapse."""
        now = time.time()
        with self._gate_lock:
            if self.gate_token and self.gate_expiry - now > 120:
                return self.gate_token
            try:
                token = self._mint_gate_token()
            except PressError as exc:
                self.gate_error = str(exc)
                if self.gate_token and self.gate_expiry > now:
                    return self.gate_token
                raise
            self.gate_error = ""
            self.gate_token = token
            try:
                self.gate_expiry = float(int(token.split(".")[0], 36))
            except (ValueError, IndexError):
                self.gate_expiry = now + 1800
            return token

    def segment_bytes(self, url: str, referer: str = "",
                      transport: str = "") -> bytes:
        """Fetch a whole media segment, with the headers its upstream demands."""
        if transport == "curl":
            return self._curl_bytes(url, referer or self.referer_for(url))
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": referer or self.referer,
        }
        if referer:
            headers["Origin"] = _origin(referer).rstrip("/")
        for name, value in (self.upstream_headers(url) or {}).items():
            if name in DEFAULT_UPSTREAM_HEADERS and value:
                headers[name] = value
        _status, _headers, body, _final = self._pool.fetch(
            url, headers, self.timeout
        )
        return body

    def _curl_bytes(self, url: str, referer: str = "", byte_range: str = "") -> bytes:
        """Fetch with curl: CNO's CDN answers 403 to HTTP/1.1 (Python's only mode)."""
        if not self._allowed_url(url):
            raise PressError(f"blocked untrusted upstream URL: {url}")
        command = [
            "curl", "-fsS", "-L", "--http2",
            "--max-time", str(max(1, int(self.timeout))),
            "-A", USER_AGENT,
            "-H", "Accept: */*",
            "-H", "Accept-Encoding: identity",
        ]
        if referer:
            command += ["-e", referer]
        if byte_range:
            command += ["-H", f"Range: {byte_range}"]
        command.append(url)
        try:
            result = subprocess.run(
                command, capture_output=True, timeout=self.timeout + 10
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PressError(f"curl failed for {url}: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[:200]
            raise PressError(f"curl HTTP error for {url}: {detail}")
        return result.stdout

    def _playable(self, playlist: str, base_url: str, use_curl: bool = False,
                  referer: str = ""):
        """Check the first segment really is video: returns (ok, reason)."""
        segment = next(
            (
                line.strip()
                for line in playlist.splitlines()
                if line.strip() and not line.startswith("#")
            ),
            None,
        )
        if not segment:
            return False, "the playlist lists no segments"
        if "#EXT-X-KEY" in playlist:
            # AES-128 ciphertext has no container signature; a readable key is
            # the strongest check available without decrypting the stream.
            key_line = next(
                (
                    line
                    for line in playlist.splitlines()
                    if line.startswith("#EXT-X-KEY")
                ),
                "",
            )
            if "METHOD=NONE" in key_line:
                return True, ""
            match = URI_ATTR_RE.search(key_line)
            if not match:
                return False, "the playlist key line has no URI"
            key_url = urljoin(base_url, match.group(1) or match.group(2))
            try:
                _, _, key = self._fetch(key_url, "*/*", limit=64)
            except PressError:
                return False, "the playlist key could not be read"
            return (True, "") if len(key) >= 16 else (False, "the playlist key is too short")
        target = urljoin(base_url, segment)
        if referer:
            self._learn_referer(target, referer)
        try:
            if use_curl:
                head = self._curl_bytes(
                    target, referer or self.referer_for(base_url), "0-65535"
                )[:4096]
            else:
                _, _, head = self._fetch(target, "*/*", limit=4096)
        except PressError as exc:
            return False, f"the first segment could not be read ({exc})"
        if _looks_like_media(head):
            return True, ""
        if head[:4] in (b"\x89PNG", b"GIF8") or head[:3] == b"\xff\xd8\xff":
            # the upstream serves a huge padded placeholder image instead of
            # video: the title is there, the media is withheld from this client
            return False, "the upstream served a placeholder image, not video"
        return False, "the first segment is not video"

    def _api_url(self, media_type: str, tmdb_id: int, season, episode, source: str):
        if media_type == "movie":
            path = f"/api/stream/v1/movie/{int(tmdb_id)}"
        elif media_type == "tv":
            if season is None or episode is None:
                raise NoSource("season and episode are required for TV")
            path = (
                f"/api/stream/v1/tv/{int(tmdb_id)}"
                f"/{int(season)}/{int(episode)}"
            )
        else:
            raise NoSource(f"unsupported media type {media_type!r}")
        url = self.api_base + path
        if source:
            url += "?" + urlencode({"source": source})
        return url

    def _candidates(self, media_type, tmdb_id, season, episode, only_source=None):
        """Yield (url, source) for each upstream, retrying a rejected one once.

        VidNest hands out a freshly signed URL per API call, so a playlist that
        has gone stale or 404s can often be replaced by simply asking again.
        `only_source` pins the walk to one upstream: a caller that wants that
        source's quality must not silently get another one's.
        """
        errors = []
        sources = self.refresh_sources()
        if self.cno_base and only_source in (None, "cno"):
            # no gate token means CNO answers 403 "Open this from the site"
            gate = ""
            started = time.time()
            try:
                gate = self.gate()
                log(f"cno gate {time.time() - started:.2f}s")
            except PressError as exc:
                log(f"cno gate failed after {time.time() - started:.2f}s: {exc}")
                errors.append(f"cno: {exc}")
            if gate:
                suffix = "?" + urlencode({"g": gate})
                if media_type == "movie":
                    yield (
                        f"{self.cno_base}/screen/master/movie/{int(tmdb_id)}{suffix}",
                        "cno",
                    )
                elif media_type == "tv" and season is not None and episode is not None:
                    yield (
                        f"{self.cno_base}/screen/master/tv/{int(tmdb_id)}"
                        f"/{int(season)}/{int(episode)}{suffix}",
                        "cno",
                    )
        wanted = [s for s in sources if not only_source or s == only_source]
        if wanted:
            # The mirrors answer the same question and each costs a round trip;
            # asking them one after another made a title wait for the sum of
            # their timeouts. Ask together and hand back whichever answers
            # first: the caller only needs one usable URL, and a slow mirror
            # must not hold the play request.
            pool = ThreadPoolExecutor(max_workers=min(4, len(wanted)))
            futures = {
                pool.submit(
                    self._from_source,
                    media_type, tmdb_id, season, episode, source,
                    len(wanted) == 1,
                ): source
                for source in wanted
            }
            try:
                for future in as_completed(futures):
                    source = futures[future]
                    try:
                        value = future.result()
                    except (NoSource, PressError) as exc:
                        errors.append(f"{source}: {exc}")
                        continue
                    yield value, source
            finally:
                # the consumer stops as soon as it has a playable stream, and
                # the lookups nobody needs should not keep running
                pool.shutdown(wait=False, cancel_futures=True)
        self._last_errors = errors

    def _from_source(self, media_type, tmdb_id, season, episode, source,
                     retry: bool = True) -> str:
        """One upstream's URL for a title, retrying only what can change.

        A retry is for the one-source case (a pinned quality): when the mirrors
        are asked together, another one covers a stale URL faster than a retry.
        """
        last: PressError | None = None
        started = time.time()
        try:
            return self._source_url(
                media_type, tmdb_id, season, episode, source, retry
            )
        finally:
            elapsed = time.time() - started
            if elapsed > 0.8:
                log(f"source {source} lookup {elapsed:.2f}s")

    def _source_url(self, media_type, tmdb_id, season, episode, source,
                    retry: bool = True) -> str:
        last: PressError | None = None
        for _attempt in ((0, 1) if retry else (0,)):
            url = self._api_url(media_type, tmdb_id, season, episode, source)
            try:
                data = self._json(url)
            except NoSource:
                # the title is not there; asking again cannot change that
                raise
            except PressError as exc:
                last = exc
                if not exc.transient:
                    raise
                continue
            if not isinstance(data, dict) or not data.get("result"):
                detail = data.get("message") if isinstance(data, dict) else ""
                raise NoSource(detail or "no result")
            for entry in data.get("sources") or []:
                if not isinstance(entry, dict):
                    continue
                candidate = str(entry.get("url") or "").strip()
                if candidate.startswith("https://"):
                    return candidate
            raise NoSource("no usable URL")
        raise last or NoSource("no result")

    def choose_stream(self, media_type: str, tmdb_id: int, season=None, episode=None,
                      only_source=None, probe_height=None) -> str:
        """Return a playable HLS playlist URL, or raise NoSource.

        `probe_height` is the rendition to try first: validating a title costs
        one playlist plus one segment, so probing the 4K rung when the default
        is 1080p spends seconds (and megabytes) to learn the same thing.
        """
        last_error = None
        preferred = probe_height or 1080
        for url, source in self._candidates(
            media_type, tmdb_id, season, episode, only_source=only_source
        ):
            try:
                text, base = self._text(url)
            except PressError as exc:
                last_error = exc
                continue
            if source == "cno":
                self._learn_referer(base, self.cno_referer)
            if not text.lstrip().startswith("#EXTM3U"):
                # direct MP4 or a DASH manifest from this upstream; try the next
                last_error = NoSource(f"{source} is not an HLS playlist: {url}")
                continue
            if "#EXT-X-STREAM-INF" not in text:
                if "#EXTINF" not in text:
                    last_error = NoSource(f"{source} playlist has no segments: {url}")
                    continue
                ok, reason = self._playable(
                    text, base, use_curl=self.cno_transport(base),
                    referer=self.cno_referer if source == "cno" else "",
                )
                if not ok:
                    last_error = NoSource(f"{source}: {reason}: {url}")
                    continue
                self.chosen_source = source
                self.chosen_text = text
                return base

            lines = text.splitlines()
            candidates = []
            for index, line in enumerate(lines):
                if not line.startswith("#EXT-X-STREAM-INF:"):
                    continue
                resolution = _RESOLUTION_RE.search(line)
                height = int(resolution.group(2)) if resolution else 0
                variant = None
                for following in lines[index + 1 :]:
                    following = following.strip()
                    if not following or following.startswith("#"):
                        continue
                    variant = following
                    break
                if not variant:
                    continue
                bandwidth = _BANDWIDTH_RE.search(line)
                candidates.append(
                    (
                        height,
                        int(bandwidth.group(1)) if bandwidth else 0,
                        self._cno_home(urljoin(base, variant)),
                    )
                )
            if not candidates:
                last_error = NoSource(f"{source} master has no variants: {url}")
                continue
            if self.max_height:
                capped = [item for item in candidates if item[0] <= self.max_height]
                if capped:
                    candidates = capped
                elif source == "cno":
                    # CNO sometimes only offers 1080p and 1604p; take the
                    # smaller of those instead of the 15 Mbps top variant
                    candidates = [min(candidates, key=lambda item: item[0] or 10**6)]
            # Probe the default rendition first, then the rest from the top
            # down: the player is offered every rung, so one broken one (a 4K
            # tier that 404s, say) must not lose the title, but checking it
            # first costs the most time and the most bytes for the least value.
            def probe_order(item):
                height = item[0] or 0
                under = 0 < height <= preferred
                return (0 if under else 1, abs(height - preferred) if under else -height)

            for _height, _bandwidth, variant_url in sorted(candidates, key=probe_order):
                try:
                    playlist, variant_base = self._text(variant_url)
                except PressError as exc:
                    last_error = exc
                    continue
                if "#EXTINF" not in playlist:
                    last_error = NoSource(
                        f"{source} variant has no segments: {variant_url}"
                    )
                    continue
                if source == "cno":
                    self._learn_referer(variant_base, self.cno_referer)
                ok, reason = self._playable(
                    playlist, variant_base,
                    use_curl=self.cno_transport(variant_url),
                    referer=self.cno_referer if source == "cno" else "",
                )
                if not ok:
                    last_error = NoSource(f"{source}: {reason}: {variant_url}")
                    continue
                # hand the player the master, not the one rendition we just
                # tested: that is what lets it pick or switch quality itself
                self.chosen_source = source
                self.chosen_text = text
                return base
        errors = "; ".join(getattr(self, "_last_errors", []) or [])
        raise NoSource(
            f"no HLS stream for {media_type} {tmdb_id}"
            + (f" S{int(season):02d}E{int(episode):02d}" if season and episode else "")
            + (f": {last_error}" if last_error else "")
            + (f" ({errors})" if errors else "")
        )


class Signer:
    """Tamper-proof tokens carrying an upstream URL and its Referer."""

    def __init__(self, secret_path: Path):
        self.path = Path(secret_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            secret = self.path.read_bytes()
        except OSError:
            secret = b""
        if not secret:
            secret = secrets.token_bytes(32)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_bytes(secret)
            os.replace(temp, self.path)
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        self.secret = secret

    def dumps(self, payload: dict) -> str:
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        body = base64.urlsafe_b64encode(raw.encode("utf-8")).decode().rstrip("=")
        signature = hmac.new(
            self.secret, body.encode("ascii"), hashlib.sha256
        ).digest()
        return body + "." + base64.urlsafe_b64encode(signature).decode().rstrip("=")

    def loads(self, token: str) -> dict:
        try:
            body, encoded = token.split(".", 1)
            expected = hmac.new(
                self.secret, body.encode("ascii"), hashlib.sha256
            ).digest()
            actual = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            if not hmac.compare_digest(expected, actual):
                raise ValueError("bad signature")
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4))
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, TypeError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("invalid proxy token") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("u"), str):
            raise ValueError("invalid proxy token")
        return payload


class Prefetch:
    """Fetch upcoming segments before the client asks for them.

    The upstreams hand segments over unevenly — the same file has taken 0.9 s
    and 25 s — and a player stalls the moment a segment is late. Pulling the
    next few while the current one plays keeps that latency out of the
    playback path. Memory is bounded, and anything dropped simply falls back to
    the on-demand fetch in the request handler.
    """

    def __init__(self, fetch, budget_mb: int = DEFAULT_PREFETCH_MB,
                 ahead: int = DEFAULT_PREFETCH_AHEAD,
                 workers: int = DEFAULT_PREFETCH_WORKERS):
        self.fetch = fetch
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

    def register(self, playlist: str, urls: list, referer: str,
                 transport: str = "") -> None:
        """Remember a rendition's segment order so fetches can run ahead of it."""
        if not self.pool or not urls:
            return
        with self.lock:
            self.sessions[playlist] = (urls, referer, transport)
            for position, url in enumerate(urls):
                self.index[url] = (playlist, position)
            if len(self.sessions) > 256:
                oldest = next(iter(self.sessions))
                urls_old, _referer, _transport = self.sessions.pop(oldest)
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
            urls, referer, transport = entry
            targets = urls[first:first + self.ahead]
            todo = [
                url for url in targets
                if url not in self.cache and url not in self.inflight
            ]
            self.inflight.update(todo)
        for url in todo:
            self.pool.submit(self._run, url, referer, transport)

    def _run(self, url: str, referer: str, transport: str) -> None:
        try:
            body = self.fetch(url, referer, transport)
        except Exception:  # a prefetch miss is never an error for the client
            body = b""
        with self.lock:
            self.inflight.discard(url)
            if not body:
                return
            if url in self.cache:
                return
            self.cache[url] = body
            self.bytes += len(body)
            self.fetched += 1
            while self.bytes > self.budget and self.cache:
                _old, dropped = self.cache.popitem(last=False)
                self.bytes -= len(dropped)


class LibraryWriter:
    """Writes catalogue entries into the existing request tree."""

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

    def write(self, fields: dict, source: Source) -> dict:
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
            _int(key): _int(value)
            for key, value in (fields.get("season_counts") or {}).items()
            if _int(key) is not None and _int(value)
        }
        if media_type == "tv" and not seasons:
            raise ValueError("TV selection requires at least one season")

        with self.lock:
            old = self.state["selections"].get(key)
            if old:
                self._remove(old)
            files, dirs = [], set()
            try:
                if media_type == "movie":
                    folder = self.root / "Movies" / f"{label} [tmdbid-{tmdb_id}]"
                    dirs.add(str(folder))
                    source.choose_stream("movie", tmdb_id)
                    strm = folder / f"{label}.strm"
                    nfo = folder / f"{label}.nfo"
                    self._strm(
                        strm, f"{self.strm_url}/play/movie/{tmdb_id}"
                    )
                    self._write(nfo, self._movie_nfo(title, year, tmdb_id))
                    files.extend([str(strm), str(nfo)])
                else:
                    folder = self.root / "Shows" / f"{label} [tmdbid-{tmdb_id}]"
                    dirs.add(str(folder))
                    self._write(folder / "tvshow.nfo", self._show_nfo(title, year, tmdb_id))
                    files.append(str(folder / "tvshow.nfo"))
                    for season in seasons:
                        count = counts.get(season)
                        if not count:
                            raise ValueError(
                                f"missing episodeCount for season {season}"
                            )
                        season_dir = folder / f"Season {season:02d}"
                        dirs.add(str(season_dir))
                        for episode in range(1, count + 1):
                            source.choose_stream(
                                "tv", tmdb_id, season=season, episode=episode
                            )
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
    def __init__(self, source: Source, writer: LibraryWriter, data_dir: Path):
        self.source = source
        self.writer = writer
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.signer = Signer(self.data_dir / "proxy.secret")
        self.prefetch = Prefetch(
            self._prefetch_segment,
            budget_mb=_int(os.environ.get("PRESS_PREFETCH_MB"), DEFAULT_PREFETCH_MB),
            ahead=_int(os.environ.get("PRESS_PREFETCH_AHEAD"), DEFAULT_PREFETCH_AHEAD),
            workers=_int(
                os.environ.get("PRESS_PREFETCH_WORKERS"), DEFAULT_PREFETCH_WORKERS
            ),
        )
        self._resolve_lock = threading.Lock()
        self._resolve_cache = {}
        self._variant_cache = Cache(
            float(os.environ.get("PRESS_VARIANT_TTL", "300"))
        )
        # resolved playlists are reused for a while; misses are cached too so a
        # title the source does not carry is not re-queried on every playback
        self._resolve_ttl = float(os.environ.get("PRESS_RESOLVE_TTL", "600"))
        self._resolve_miss_ttl = float(
            os.environ.get("PRESS_RESOLVE_MISS_TTL", "30")
        )
        self.timeout = source.timeout
        rewritten = self.writer.rewrite_stream_urls(
            self.writer.state["selections"].values()
        )
        if rewritten:
            self.log(
                f"rewrote {rewritten} .strm URLs to {self.writer.strm_url}"
            )

    def _prefetch_segment(self, url: str, referer: str, transport: str) -> bytes:
        return self.source.segment_bytes(url, referer, transport)


    def log(self, message: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        print(f"[{stamp}] {message}", file=sys.stderr, flush=True)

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
        seasons = payload.get("seasons") or []
        counts = payload.get("season_counts") or {}
        fields = {
            "media_type": media_type,
            "tmdb_id": tmdb_id,
            "title": title,
            "year": _int(payload.get("year")),
            "seasons": seasons,
            "season_counts": counts,
        }
        return self.writer.write(fields, self.source)

    def _remember(self, key, stamp: float, value, referer, text: str = "") -> None:
        with self._resolve_lock:
            self._resolve_cache[key] = (stamp, value, referer, text)
            if len(self._resolve_cache) > 1024:
                ttl = max(self._resolve_ttl, self._resolve_miss_ttl)
                self._resolve_cache = {
                    entry: cached
                    for entry, cached in self._resolve_cache.items()
                    if stamp - cached[0] < ttl
                }

    def _resolve(self, media_type: str, tmdb_id: int, season=None, episode=None,
                 only_source=None, probe_height=None):
        key = (media_type, int(tmdb_id), _int(season), _int(episode), only_source)
        now = time.time()
        with self._resolve_lock:
            cached = self._resolve_cache.get(key)
            if cached:
                stamp, value, referer, text = cached
                ttl = (
                    self._resolve_ttl if referer is not None
                    else self._resolve_miss_ttl
                )
                if now - stamp < ttl:
                    if referer is None:
                        raise value
                    return value, referer, text
        try:
            variant = self.source.choose_stream(
                media_type, tmdb_id, season=season, episode=episode,
                only_source=only_source, probe_height=probe_height,
            )
        except (NoSource, PressError) as exc:
            self._remember(key, now, exc, None)
            raise
        referer = self.source.referer_for(variant)
        # the master the resolver already read is the same one playback would
        # fetch next; carrying it saves a round trip on every cold play
        self._remember(key, now, variant, referer, self.source.chosen_text)
        return variant, referer, self.source.chosen_text

    def manifest(self, media_type: str, tmdb_id: int, season=None, episode=None,
                 only_source=None, pin_height=None) -> str:
        variant, referer, cached_text = self._resolve(
            media_type, tmdb_id, season, episode, only_source=only_source,
            probe_height=pin_height,
        )
        if cached_text:
            text, base = cached_text, variant
        else:
            text, base = self.source._text(variant)
        if not text.lstrip().startswith("#EXTM3U"):
            raise PressError(f"not an HLS playlist: {variant}")
        transport = "curl" if self.source.cno_transport(base) else ""
        if pin_height:
            # one entry in the player's version list is one rendition, so hand
            # back a master holding just that rung
            text = self._pin_variant(text, pin_height)
        return self.rewrite_manifest(text, base, referer, transport)

    def variants(self, media_type: str, tmdb_id: int, season=None,
                 episode=None) -> list:
        """The source and qualities behind the gateway's stream.

        Resolved through the same path a play takes (`_resolve`), so the list
        can never disagree with what actually plays: one entry per rendition of
        the winning source, which is where CNO's extra rungs (1080p, 1604p)
        and the provider's name come from.
        """
        key = ("variants", media_type, int(tmdb_id), _int(season), _int(episode))
        cached = self._variant_cache.get(key)
        if cached is not None:
            return cached
        try:
            variant, _referer, text = self._resolve(
                media_type, tmdb_id, season, episode
            )
        except (NoSource, PressError) as exc:
            self.log(f"variants: nothing to describe: {exc}")
            return []
        if not text:
            try:
                text, _base = self.source._text(variant)
            except (PressError, NoSource) as exc:
                self.log(f"variants: playlist unreadable: {exc}")
                return []
        source = self.source.chosen_source or ""
        rungs = _playlist_rungs(text) or (
            [{"height": 0, "width": 0, "bandwidth": 0, "codec": "", "level": 0, "uri": ""}]
            if "#EXTINF" in text
            else []
        )
        seconds = self._duration(variant, text, rungs)
        found = []
        for rung in rungs:
            bandwidth = rung["bandwidth"]
            found.append(
                {
                    "source": source,
                    "label": _source_label(source) if source else "Gateway",
                    "height": _tier_height(rung["height"]),
                    "width": rung["width"],
                    "bandwidth": bandwidth,
                    "codec": rung["codec"],
                    "level": rung["level"],
                    # a viewer picks between these by size as much as by
                    # resolution, and an HLS master states none: estimate it
                    # from the declared bitrate and the title's own runtime
                    "size": int(bandwidth * seconds / 8) if bandwidth and seconds else 0,
                }
            )
        found.sort(key=lambda item: (-(item["height"] or 0), -item["bandwidth"]))
        self.log(
            f"variants: {media_type} {tmdb_id} -> "
            + ", ".join(
                f"{item['height']}p {item['label']}" for item in found
            )
        )
        self._variant_cache.set(key, found)
        return found

    def _duration(self, master: str, text: str, rungs: list) -> float:
        """How long the title runs, read from one rendition's own playlist.

        A master lists rungs, not segment lengths, so the first rendition is
        read for its #EXTINF total; every rung of a title runs the same length,
        and the sizes in the variant list are estimates off it.
        """
        if "#EXT-X-STREAM-INF" not in text:
            return _playlist_seconds(text)
        for rung in rungs:
            if not rung["uri"]:
                continue
            url = self.source._cno_home(urljoin(master, rung["uri"]))
            try:
                playlist, _base = self.source._text(url)
            except (PressError, NoSource) as exc:
                self.log(f"variants: runtime unavailable: {exc}")
                return 0.0
            return _playlist_seconds(playlist)
        return 0.0

    def _pin_variant(self, text: str, height: int) -> str:
        """Keep only the rung closest to `height` (the highest one under it)."""
        if "#EXT-X-STREAM-INF" not in text:
            return text
        lines = text.splitlines()
        blocks = []
        index = 0
        while index < len(lines):
            if not lines[index].startswith("#EXT-X-STREAM-INF:"):
                index += 1
                continue
            end = index
            scan = index + 1
            while scan < len(lines):
                stripped = lines[scan].strip()
                if stripped and not stripped.startswith("#"):
                    end = scan
                    break
                if lines[scan].startswith("#EXT-X-STREAM-INF:"):
                    break
                scan += 1
            resolution = _RESOLUTION_RE.search(lines[index])
            rung = int(resolution.group(2)) if resolution else 0
            blocks.append((rung, index, end))
            index = end + 1
        if not blocks:
            return text

        def distance(entry):
            rung = entry[0] or 10 ** 6
            return (rung > height, abs(rung - height))

        keep = min(blocks, key=distance)
        dropped = set()
        for _rung, start, end in blocks:
            if start != keep[1]:
                dropped.update(range(start, end + 1))
        return "\n".join(
            line for position, line in enumerate(lines) if position not in dropped
        )

    def _cap_master(self, lines: list) -> list:
        """Drop renditions above PRESS_MAX_HEIGHT, keeping the smallest if none fit.

        The ladder is passed to the player whole (bar the cap) so it can switch
        quality on its own; a single surviving rendition means no switching.
        """
        cap = self.source.max_height
        entries = []
        index = 0
        while index < len(lines):
            if not lines[index].startswith("#EXT-X-STREAM-INF:"):
                index += 1
                continue
            start = index
            resolution = _RESOLUTION_RE.search(lines[start])
            height = int(resolution.group(2)) if resolution else 0
            end = start
            scan = start + 1
            while scan < len(lines):
                stripped = lines[scan].strip()
                if stripped and not stripped.startswith("#"):
                    end = scan
                    break
                if lines[scan].startswith("#EXT-X-STREAM-INF:"):
                    break
                scan += 1
            entries.append((start, end, height))
            index = end + 1
        if not cap or not entries:
            return lines
        keep = [entry for entry in entries if not entry[2] or entry[2] <= cap]
        if not keep:
            keep = [min(entries, key=lambda entry: entry[2] or 10 ** 6)]
        keep_starts = {entry[0] for entry in keep}
        drop = set()
        for start, end, _height in entries:
            if start not in keep_starts:
                drop.update(range(start, end + 1))
        return [line for index, line in enumerate(lines) if index not in drop]

    def rewrite_manifest(self, text: str, base_url: str, referer: str,
                         transport: str = "") -> str:
        public = self.writer.public_url.rstrip("/")

        def proxy_url(value: str, suffix: str = "") -> str:
            absolute = self.source._cno_home(urljoin(base_url, value))
            # a CNO manifest's segments sit on CNO's own CDN, which answers 403
            # to anything carrying the VidNest referer
            origin_referer = self.source.cno_referer if transport == "curl" else ""
            payload = {"u": absolute, "r": origin_referer or referer}
            if transport:
                payload["x"] = transport
            # a wrapped upstream demands its own Origin/Referer per request, so
            # the proxy has to keep sending them from here
            extra = self.source.upstream_headers(absolute)
            if extra:
                payload["h"] = extra
            token = self.signer.dumps(payload)
            return f"{public}/p/{token}{suffix}"

        fmp4 = "#EXT-X-MAP" in text
        master = "#EXT-X-STREAM-INF" in text
        segments = []
        output = []
        for line in (self._cap_master(text.splitlines()) if master else text.splitlines()):
            if not line:
                output.append(line)
                continue
            if line.startswith("#"):
                if line.startswith("#EXT-X-KEY"):
                    suffix = ""
                elif line.startswith("#EXT-X-MAP"):
                    suffix = ".mp4"
                elif line.startswith("#EXT-X-MEDIA"):
                    suffix = ".vtt" if 'TYPE="SUBTITLES"' in line else ".m3u8"
                else:
                    suffix = ".m3u8"
                output.append(
                    URI_ATTR_RE.sub(
                        lambda match: 'URI="'
                        + proxy_url(
                            match.group(1) or match.group(2),
                            suffix,
                        )
                        + '"',
                        line,
                    )
                )
            else:
                if master:
                    # a variant URI: /p/ answers with that rendition's own
                    # playlist so the player can switch between them
                    output.append(proxy_url(line.strip(), ".m3u8"))
                else:
                    segments.append(urljoin(base_url, line.strip()))
                    output.append(
                        proxy_url(line.strip(), ".m4s" if fmp4 else ".ts")
                    )
        if segments:
            # start pulling the first segments now, so the player's opening
            # requests are answered from memory instead of a slow upstream
            self.prefetch.register(base_url, segments, referer, transport)
        return "\n".join(output) + "\n"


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
                    return self._json(
                        200,
                        {
                            "api_base": app.source.api_base,
                            "site_url": app.source.site_url,
                            "sources": app.source.sources,
                            "sources_configured": app.source.configured_sources,
                            "sources_discovered": app.source.discovered_sources,
                            "source_discovery_error": app.source.discovery_error,
                            "cno_gate": bool(app.source.gate_token),
                            "cno_gate_error": app.source.gate_error,
                            "max_height": app.source.max_height or "unlimited",
                            "adaptive": True,
                            "prefetch": app.prefetch.stats(),
                            "public_url": app.writer.public_url,
                            "media_root": str(app.writer.root),
                        },
                    )
                if path == "/api/selected":
                    return self._json(
                        200,
                        {"selections": list(app.writer.state["selections"].values())},
                    )
                if path.startswith("/api/variants/"):
                    return self._variants(path)
                if path.startswith("/play/"):
                    return self._play(path, parsed.query)
                if path.startswith("/p/"):
                    return self._proxy(path[3:])
            if self.command == "POST" and path == "/api/select":
                return self._json(
                    200,
                    {"selection": app.select(self._body())},
                )
            return self._error(404, "not found")
        except NoSource as exc:
            app.log(f"no source for {self.path}: {exc}")
            self._error(404, str(exc))
        except ValueError as exc:
            self._error(400, str(exc))
        except (PressError, OSError) as exc:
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
            return self._error(400, "expected /api/variants/movie/<tmdb> or /api/variants/tv/<tmdb>/<season>/<episode>")
        if not tmdb_id or (media_type == "tv" and (season is None or episode is None)):
            return self._error(400, "invalid playback coordinates")
        try:
            variants = app.variants(media_type, tmdb_id, season, episode)
        except (NoSource, PressError) as exc:
            return self._error(404, str(exc))
        return self._json(200, {"variants": variants})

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
            return self._error(400, "expected /play/movie/<tmdb> or /play/tv/<tmdb>/<season>/<episode>")
        if not tmdb_id or (media_type == "tv" and (season is None or episode is None)):
            return self._error(400, "invalid playback coordinates")
        if rest:
            # a version entry carries its source and quality in the path, not
            # the query: remux keys plain-HTTP streams by the URL with the
            # query stripped, so query-only versions collapse into one
            if len(rest) != 2:
                return self._error(400, "expected /play/.../<source>/<height>")
            params.setdefault("source", rest[0])
            params.setdefault("height", rest[1])
        only_source = params.get("source") or None
        if only_source == "auto":
            only_source = None
        text = app.manifest(
            media_type, tmdb_id, season=season, episode=episode,
            only_source=only_source,
            pin_height=_int(params.get("height")) or None,
        )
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
        segment = raw_path.endswith(".ts")
        fmp4 = raw_path.endswith(".m4s")
        clean = re.sub(r"\.(?:m3u8|ts|m4s|mp4|vtt|key)$", "", token)
        try:
            payload = app.signer.loads(clean)
        except ValueError as exc:
            return self._error(400, str(exc))
        extra = payload.get("h")
        return self._proxy_url(
            payload["u"], payload.get("r") or "", segment=segment, fmp4=fmp4,
            transport=payload.get("x") or "",
            extra=extra if isinstance(extra, dict) else {},
        )

    def _proxy_url(self, url: str, referer: str, segment: bool = False,
                   fmp4: bool = False, transport: str = "", extra=None):
        app = self.server.app
        if not app.source._allowed_url(url):
            return self._error(403, "upstream host not allowed")
        head_only = self.command == "HEAD"
        if segment or fmp4:
            cached = app.prefetch.take(url) if not self.headers.get("Range") else None
            if cached is not None:
                app.prefetch.advance(url)
                return self._send_bytes(
                    200,
                    cached,
                    "video/mp2t" if segment else "video/mp4",
                    head_only=head_only,
                    cache="public, max-age=3600",
                )
            app.prefetch.advance(url)
        if transport == "curl":
            try:
                body = app.source._curl_bytes(
                    url,
                    referer or app.source.referer_for(url),
                    self.headers.get("Range") or "",
                )
            except PressError as exc:
                return self._error(502, str(exc))
            if not segment and not fmp4 and body.lstrip().startswith(b"#EXTM3U"):
                # a rendition the player asked for by name; rewrite it too so
                # its segments keep CNO's referer and transport
                text = body.decode("utf-8", "replace")
                rewritten = app.rewrite_manifest(text, url, referer, transport)
                return self._send_bytes(
                    200,
                    rewritten.encode("utf-8"),
                    "application/vnd.apple.mpegurl",
                    head_only=head_only,
                    cache="no-cache",
                )
            content_type = "video/mp4" if (fmp4 or not segment) else "video/mp2t"
            return self._send_bytes(
                200, body, content_type, head_only=head_only
            )
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": referer or app.source.referer,
        }
        if referer:
            headers["Origin"] = _origin(referer).rstrip("/")
        for name in DEFAULT_UPSTREAM_HEADERS:
            value = (extra or {}).get(name)
            if value:
                headers[name] = value
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        try:
            response = urlopen(
                Request(url, headers=headers, method="GET"), timeout=app.timeout
            )
        except HTTPError as exc:
            body = exc.read(4000) or b""
            content_type = exc.headers.get("Content-Type") or "text/plain"
            return self._send_bytes(exc.code, body, content_type, head_only=head_only)
        except (URLError, OSError) as exc:
            return self._error(502, f"upstream fetch failed: {exc}")

        with response:
            final_url = response.geturl() or url
            status = response.status
            upstream_headers = response.headers
            content_type = (
                upstream_headers.get("Content-Type") or "application/octet-stream"
            )
            if head_only:
                self._relay_headers(
                    status,
                    upstream_headers,
                    content_type=(
                        "video/mp2t" if segment
                        else "video/mp4" if fmp4
                        else content_type
                    ),
                )
                return
            first = response.read(64 * 1024)
            likely_manifest = (
                urlsplit(final_url).path.lower().endswith(".m3u8")
                or "mpegurl" in content_type.lower()
            )
            if likely_manifest or first.lstrip().startswith(b"#EXTM3U"):
                raw = first + response.read()
                encoding = (upstream_headers.get("Content-Encoding") or "").lower()
                if encoding == "gzip":
                    try:
                        raw = gzip.decompress(raw)
                    except OSError:
                        pass
                elif encoding == "deflate":
                    try:
                        raw = zlib.decompress(raw)
                    except zlib.error:
                        pass
                text = raw.decode("utf-8", "replace")
                if text.lstrip().startswith("#EXTM3U"):
                    rewritten = app.rewrite_manifest(
                        text, final_url, referer, transport
                    )
                    body = rewritten.encode("utf-8")
                    return self._send_bytes(
                        status,
                        body,
                        "application/vnd.apple.mpegurl",
                        cache="no-cache",
                    )
                return self._send_bytes(status, raw, content_type)
            self._relay_headers(
                status,
                upstream_headers,
                content_type=(
                    "video/mp2t" if segment
                    else "video/mp4" if fmp4
                    else content_type
                ),
            )
            if first:
                self.wfile.write(first)
            try:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def _relay_headers(self, status: int, headers, content_type: str = None) -> None:
        self.send_response(status)
        content_length = headers.get("Content-Length")
        for name in (
            "Content-Length",
            "Content-Range",
            "Accept-Ranges",
            "Last-Modified",
            "ETag",
            "Cache-Control",
            "Content-Encoding",
        ):
            value = headers.get(name)
            if value:
                self.send_header(name, value)
        self.send_header(
            "Content-Type", content_type or headers.get("Content-Type") or "application/octet-stream"
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        if not content_length:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()


def _env(*names, default=None):
    for name in names:
        value = os.environ.get(name)
        if value:
            return value
    return default


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Resolve VidNest HLS into the request library."
    )
    parser.add_argument(
        "--media-dir",
        default=_env("PRESS_MEDIA_DIR", default="./press-media"),
    )
    parser.add_argument(
        "--public-url",
        default=_env("PRESS_PUBLIC_URL"),
    )
    parser.add_argument(
        "--data-dir",
        default=_env("PRESS_DATA_DIR", default="./press-data"),
    )
    parser.add_argument(
        "--strm-url",
        default=_env("PRESS_STRM_PUBLIC_URL"),
    )
    parser.add_argument(
        "--api-base",
        default=_env("PRESS_API_BASE", default=DEFAULT_API_BASE),
    )
    parser.add_argument(
        "--site-url",
        default=_env("PRESS_SITE_URL", default=DEFAULT_SITE_URL),
    )
    parser.add_argument(
        "--player-key",
        default=_env("PRESS_PLAYER_KEY", default=DEFAULT_PLAYER_KEY),
    )
    parser.add_argument(
        "--sources",
        default=_env("PRESS_SOURCES", default=""),
    )
    parser.add_argument(
        "--cno-base",
        default=_env("PRESS_CNO_BASE", default=DEFAULT_CNO_BASE),
    )
    parser.add_argument(
        "--cno-media-base",
        default=_env("PRESS_CNO_MEDIA_BASE", default=DEFAULT_CNO_MEDIA_BASE),
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=int(_env("PRESS_MAX_HEIGHT", default=DEFAULT_MAX_HEIGHT)),
    )
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    data_dir = Path(args.data_dir).expanduser().resolve()
    public_host = (
        "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    )
    public_url = (
        args.public_url or f"http://{public_host}:{args.port}"
    ).rstrip("/")
    source = Source(
        api_base=args.api_base,
        site_url=args.site_url,
        player_key=args.player_key,
        sources=args.sources,
        max_height=args.max_height,
        cno_base=args.cno_base,
        cno_media_base=args.cno_media_base,
        timeout=args.timeout,
    )
    writer = LibraryWriter(
        Path(args.media_dir),
        public_url,
        data_dir / "state.json",
        strm_url=args.strm_url or public_url,
    )
    app = App(source, writer, data_dir)
    app.verbose = args.verbose
    server = AppServer((args.host, args.port), app)
    print(f"library on http://{public_host}:{args.port}")
    print(f"  api:       {source.api_base}")
    print(
        f"  sources:   cno, {', '.join(source.sources)}"
        + (" (configured)" if source.configured_sources else " (read from the player)")
    )
    print(f"  cno base:  {source.cno_base or 'disabled'}")
    print(f"  cno media: {source.cno_media_base or 'disabled'}")
    print(f"  max height: {source.max_height or 'unlimited'}")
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
