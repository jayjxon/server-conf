#!/usr/bin/env python3
"""CNO, and the VidNest mirrors behind the same press API.

Both are one upstream API (`/api/stream/v1/...`) plus a set of mirrors keyed
`j5wq`/`q7mv`/...; the winning mirror names the CDN the playlist comes from.
A response only ever has to be a playable HLS master, which `open()` hands the
library as a `Playlist`; the source-specific details it keeps are what the proxy
token must carry, and how a rendition is fetched from each CDN.

Only the Python standard library is used; `curl` and `node` are needed for CNO
itself (HTTP/2 media, and the `g=` gate token).
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit

from providers import (
    Cache,
    Media,
    NoSource,
    Playlist,
    Provider,
    ProviderError,
    Variant,
    allowed_url,
    language_code,
    looks_like_media,
    origin,
    playlist_rungs,
    playlist_seconds,
    srt_to_vtt,
    tier_height,
)

DEFAULT_API_BASE = "https://vidnest.pro"
DEFAULT_SITE_URL = "https://pressplayz.top"
DEFAULT_CNO_BASE = "https://beta.cno.to"
# CNO moved its renditions to the apex host: a multi-audio master (every anime
# title) hands out `/api/v/<token>` URIs, and beta.cno.to answers those with a
# redirect to the same path and then a 404. cno.to serves the playlist, but only
# over HTTP/2 — HTTP/1.1 gets Cloudflare's 403 challenge page.
DEFAULT_CNO_MEDIA_BASE = "https://cno.to"
# 0 offers every rendition a source lists, so the player can pick and switch
# quality itself; set a number to trim the top of the ladder
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
DEFAULT_MAX_HEIGHT = 0
DEFAULT_SOURCE_TTL = 6 * 3600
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
# CNO's player asks `/screen/subs/<kind>/<id>/<lang>.vtt` for its own captions
CNO_SUBTITLE_LANGS = ("en", "es")
CNO_SUBTITLE_LABELS = {"en": "English", "es": "Spanish"}
BUNDLE_SRC_RE = re.compile(r"/assets/[A-Za-z0-9._-]+\.js")
# the landing page does not load the app; its demo links are title pages that do
TITLE_LINK_RE = re.compile(r'href="(/(?:movie|tv)/\d+[^"]*)"')


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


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


SOURCE_LABELS = {"cno": "CNO", "vidnest": "VidNest"}


def source_label(source: str) -> str:
    """The mirror's name as a viewer should read it."""
    return SOURCE_LABELS.get((source or "").lower(), (source or "").capitalize())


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


class Press(Provider):
    """CNO, and the VidNest mirrors behind the same press API."""

    name = "press"
    label = "Press"
    # the defaults the CLI and the compose file fall back to
    api_base = DEFAULT_API_BASE
    site_url = DEFAULT_SITE_URL
    player_key = DEFAULT_PLAYER_KEY
    cno_base = DEFAULT_CNO_BASE
    cno_media_base = DEFAULT_CNO_MEDIA_BASE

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
        # a resolution walks every mirror and downloads a probe segment to
        # validate it, and the same coordinate is asked for by /api/variants
        # and again when it is played: keep the answer, the miss briefly
        self._choose_cache = Cache(
            float(os.environ.get("PRESS_CHOOSE_TTL", "1800")), size=2048
        )
        self._choose_miss = Cache(
            float(os.environ.get("PRESS_CHOOSE_MISS_TTL", "60")), size=2048
        )
        # the caption files a source publishes beside its stream: those are cut
        # for the same encode, and VidNest hands them out per source rather than
        # per coordinate, so the answer is kept for the same title either way
        self._subtitles = Cache(
            float(os.environ.get("PRESS_SUBTITLE_TTL", "21600")), size=1024
        )
        self._subtitle_miss = Cache(600.0, size=1024)
        # coordinates whose mirror walk is running on a worker, so two requests
        # for one title do not start two of them
        self._mirror_loading = set()
        self._mirror_loading_lock = threading.Lock()
        # CNO's own caption files, fetched per coordinate: two requests a title
        self._own_subtitles_cache = Cache(
            float(os.environ.get("PRESS_SUBTITLE_TTL", "21600")), size=1024
        )
        self._last_errors = []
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

    @staticmethod
    def _allowed_url(url: str) -> bool:
        return allowed_url(url)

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

    def warm(self) -> None:
        """Mint the gate token at boot so the first play does not pay for it."""
        started = time.monotonic()
        try:
            self.gate()
        except PressError as exc:
            self.gate_error = str(exc)
            log(f"cno gate warm-up failed: {exc}")
            return
        log(f"cno gate warm {time.monotonic() - started:.2f}s")

    def forget(self, media_type: str, tmdb_id: int, season=None,
               episode=None) -> int:
        """Drop the cached resolution for one coordinate.

        A segment of it turned out to be a placeholder or a dead URL, and
        keeping the answer would offer the same mirror for `PRESS_CHOOSE_TTL`.
        """
        target = (media_type, int(tmdb_id), season, episode)

        def matches(key) -> bool:
            return key[:4] == target

        return (
            self._choose_cache.drop(matches)
            + self._choose_miss.drop(matches)
            + self._subtitles.drop(matches)
            + self._subtitle_miss.drop(matches)
            + self._own_subtitles_cache.drop(matches)
        )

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
            headers["Origin"] = origin(referer).rstrip("/")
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
        if looks_like_media(head):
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

    # -- the provider interface --------------------------------------------

    def normalize(self, url: str) -> str:
        """CNO's renditions live on the apex, wherever the master named them."""
        return self._cno_home(url)

    def owns(self, source: str) -> bool:
        """CNO and every mirror key the player's bundle names."""
        source = (source or "").lower()
        return source in ("cno", "press") or source in {
            mirror.lower() for mirror in self.sources
        }

    def variants(self, media: Media) -> list:
        """Each rendition of the winning mirror, with what a player is shown."""
        playlist = self.choose_stream(
            media.media_type, media.tmdb,
            season=media.season, episode=media.episode,
        )
        base = playlist.base
        source = playlist.fields.get("source") or ""
        text = playlist.text or ""
        rungs = playlist_rungs(text) or (
            [{
                "height": 0, "width": 0, "bandwidth": 0,
                "codec": "", "level": 0, "uri": "",
            }]
            if "#EXTINF" in text
            else []
        )
        seconds = self._runtime(base, text, rungs)
        found = []
        for rung in rungs:
            bandwidth = rung["bandwidth"]
            found.append(
                Variant(
                    source=source,
                    label=source_label(source) if source else self.label,
                    height=tier_height(rung["height"]),
                    width=rung["width"],
                    bandwidth=bandwidth,
                    codec=rung["codec"],
                    level=rung["level"],
                    # a viewer picks between these by size as much as by
                    # resolution, and an HLS master states none: estimate it
                    # from the declared bitrate and the title's own runtime
                    size=int(bandwidth * seconds / 8) if bandwidth and seconds else 0,
                )
            )
        return found

    def _runtime(self, base: str, text: str, rungs: list) -> float:
        """How long the title runs, read from one rendition's own playlist."""
        if "#EXT-X-STREAM-INF" not in text:
            return playlist_seconds(text)
        for rung in rungs:
            if not rung["uri"]:
                continue
            try:
                playlist, _base = self._text(
                    self._cno_home(urljoin(base, rung["uri"]))
                )
            except (PressError, NoSource) as exc:
                log(f"press runtime unavailable: {exc}")
                return 0.0
            return playlist_seconds(playlist)
        return 0.0

    def open(self, media: Media, variant: Variant | None) -> Playlist:
        """The winning mirror's master, and the headers its CDN wants."""
        chosen = self.choose_stream(
            media.media_type, media.tmdb,
            season=media.season, episode=media.episode,
            only_source=(variant.source or None) if variant else None,
            probe_height=variant.height if variant else None,
        )
        text, base = chosen.text, chosen.base
        if not text:
            text, base = self._text(base)
        return Playlist(
            provider=self.name,
            text=text,
            base=base,
            referer=self.referer_for(base),
            transport="curl" if self.cno_transport(base) else "",
            height=variant.height if variant else 0,
        )

    def _own_subtitles(self, media_type, tmdb_id, season, episode) -> list:
        """`_cno_subtitles`, answered from a cache after the first lookup."""
        key = (media_type, int(tmdb_id), season, episode)
        cached = self._own_subtitles_cache.get(key)
        if cached is not None:
            return cached
        found = self._cno_subtitles(media_type, tmdb_id, season, episode)
        # a language it does not carry is absent, not unknown, so an empty
        # answer is worth keeping too
        self._own_subtitles_cache.set(key, found)
        return found

    def _cno_subtitles(self, media_type, tmdb_id, season, episode) -> list:
        """The caption files CNO's own player loads for a title.

        Its player asks `/screen/subs/<kind>/<id>/<lang>.vtt`, and those files
        are cut for the encode it streams — the same rendition `/play` hands a
        player — so they sit on its audio where a mirror's file does not (on
        *Project Hail Mary* this one opens at 58.98 s, Reelix's at 1:02.13 and
        the VidNest mirror's at 1:10.47). A language it does not carry answers
        404 and is simply absent.
        """
        if media_type == "movie":
            path = f"movie/{int(tmdb_id)}"
        elif season is not None and episode is not None:
            path = f"tv/{int(tmdb_id)}/{int(season)}/{int(episode)}"
        else:
            return []
        found = []
        for lang in CNO_SUBTITLE_LANGS:
            url = f"{self.cno_base}/screen/subs/{path}/{lang}.vtt?hi=0"
            try:
                text = self._curl_bytes(url, self.cno_referer).decode(
                    "utf-8", "replace"
                )
            except (PressError, ProviderError):
                continue
            if "-->" not in text:
                continue
            found.append(
                {
                    "lang": lang,
                    "label": CNO_SUBTITLE_LABELS.get(lang, lang),
                    "source": "CNO",
                    "url": url,
                    "referer": self.cno_referer,
                    # already WebVTT, so the conversion in `fetch_text` is a
                    # no-op; it is carried so the token needs no second shape
                    "extra": {"vtt": True},
                }
            )
        return found

    def subtitles(self, imdb: str, season=None, episode=None,
                  tmdb=None) -> list:
        """The caption files a source publishes beside its stream.

        Every entry of a stream answer carries a `tracks` list — the same files
        the source's own player shows, cut for that encode — while a track
        searched by title was cut for another release and drifts by however much
        the two releases differ. They are served as SRT, so the token asks the
        proxy to convert.
        """
        if not tmdb:
            return []
        media_type = "tv" if season is not None else "movie"
        key = (media_type, int(tmdb), season, episode)

        def answer(tracks, prefer: bool) -> list:
            return [{**track, "prefer": prefer} for track in tracks]

        # CNO's own caption files are the only ones cut for the encode its own
        # master serves, and that master leads the stream list, so they lead
        # here too and do so unconditionally: a player asks for subtitles
        # before anything has resolved, and Remux attaches them in list order,
        # so gating this on the resolution left the first slots to mirrors whose
        # files are cut for another encode (*Project Hail Mary*: 1:10.470 where
        # CNO's audio has the line at 0:58.981). The mirrors' files follow once
        # their walk behind the answer has landed.
        own = answer(self._own_subtitles(media_type, tmdb, season, episode), True)
        cached = self._subtitles.get(key)
        if cached is not None:
            return own + answer(cached, False)
        if self._subtitle_miss.get(key) is not None:
            return own
        # The mirrors take seconds to answer and Remux abandons a subtitle
        # request after a hardcoded 5 s, keeping the empty result for five
        # minutes — which is what left *Fury* with no captions at all
        # (2026-12-04). So they are fetched on a worker and kept for the next
        # request: the files that matter are CNO's own, cut for its encode, and
        # those are already in hand.
        self._start_mirror_walk(key, media_type, tmdb, season, episode)
        return own

    def _mirror_tracks(self, media_type, tmdb, season, episode) -> list:
        """The tracks a mirror publishes, asking every mirror together."""
        sources = self.refresh_sources()
        payloads = {}

        def ask(source):
            try:
                payloads[source] = self._json(
                    self._api_url(media_type, tmdb, season, episode, source)
                )
            except (PressError, ProviderError, NoSource):
                # a mirror that is down still leaves the others to answer
                pass

        # The mirrors are asked together. One after the other they cost their
        # sum, and a single mirror can take seconds on its own (*Fury*,
        # 2026-12-04: vidora 0.40 s, q7mv 502, f3xr 3.78 s, j5wq 1.57 s).
        if len(sources) > 1:
            with ThreadPoolExecutor(max_workers=len(sources)) as pool:
                list(pool.map(ask, sources))
        else:
            for source in sources:
                ask(source)
        found = []
        seen = set()
        # the first mirror holding tracks is the one used, in the upstream's own
        # order, so the list is the same one the old walk stopped at
        for source in sources:
            payload = payloads.get(source)
            if not isinstance(payload, dict):
                continue
            for entry in payload.get("sources") or []:
                for track in entry.get("tracks") or []:
                    url = str(track.get("file") or "").strip()
                    label = str(track.get("label") or "").strip()
                    lang = language_code(label)
                    if not url or not lang or url in seen:
                        continue
                    seen.add(url)
                    found.append(
                        {
                            "lang": lang,
                            "label": label,
                            "source": "VidNest",
                            "url": url,
                            # the CDN wants no Referer of ours, and the file is
                            # SRT, so the proxy converts it to WebVTT
                            "referer": "",
                            "extra": {"vtt": True},
                        }
                    )
            if found:
                break
        return found

    def _start_mirror_walk(self, key, media_type, tmdb, season, episode) -> None:
        """Fetch the mirrors for a coordinate off the request path."""
        with self._mirror_loading_lock:
            if key in self._mirror_loading:
                return
            self._mirror_loading.add(key)
        threading.Thread(
            target=self._walk_mirrors,
            args=(key, media_type, tmdb, season, episode),
            name="press-subtitles",
            daemon=True,
        ).start()

    def _walk_mirrors(self, key, media_type, tmdb, season, episode) -> None:
        """Fill the mirror cache for a coordinate."""
        try:
            found = self._mirror_tracks(media_type, tmdb, season, episode)
        except Exception as exc:  # a worker must not take the process down
            self._last_errors.append(f"subtitles: {type(exc).__name__}: {exc}")
            found = []
        finally:
            with self._mirror_loading_lock:
                self._mirror_loading.discard(key)
        if found:
            self._subtitles.set(key, found)
        else:
            self._subtitle_miss.set(key, True)

    def token(self, url: str, referer: str, transport: str) -> dict:
        payload = {}
        if transport == "curl" and self.cno_referer:
            # CNO's CDN answers 403 to anything carrying the VidNest referer
            payload["r"] = self.cno_referer
        if transport:
            payload["x"] = transport
        extra = self.upstream_headers(url)
        if extra:
            payload["h"] = extra
        return payload

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> bytes:
        if transport == "curl":
            return self._curl_bytes(url, referer or self.referer_for(url),
                                    byte_range)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": referer or self.referer_for(url),
        }
        if referer:
            headers["Origin"] = origin(referer).rstrip("/")
        for name, value in (extra or {}).items():
            if name in DEFAULT_UPSTREAM_HEADERS and value:
                headers[name] = value
        if byte_range:
            headers["Range"] = byte_range
        _status, _headers, body, _final = self._pool.fetch(
            url, headers, self.timeout
        )
        return body

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        if transport == "curl":
            # the token carries the transport and the referer this host wants;
            # _text would fetch it through the pool with the VidNest referer,
            # which the CDNs answer with a 403
            body = self._curl_bytes(url, referer or self.referer_for(url))
            text = body.decode("utf-8", "replace")
        else:
            text, _base = self._text(url)
        if (extra or {}).get("vtt"):
            # a caption file the source publishes as SRT, handed to the player
            # as the `.vtt` it asked for
            return srt_to_vtt(text)
        return text

    def stats(self) -> dict:
        return {
            "api_base": self.api_base,
            "site_url": self.site_url,
            "sources": self.sources,
            "sources_configured": self.configured_sources,
            "sources_discovered": self.discovered_sources,
            "source_discovery_error": self.discovery_error,
            "cno_gate": bool(self.gate_token),
            "cno_gate_error": self.gate_error,
            "max_height": self.max_height or "unlimited",
        }

    def choose_stream(self, media_type: str, tmdb_id: int, season=None, episode=None,
                      only_source=None, probe_height=None) -> Playlist:
        """The first playable master for a coordinate, or raise NoSource.

        The answer is cached per coordinate (`PRESS_CHOOSE_TTL`, and the miss
        for the shorter `PRESS_CHOOSE_MISS_TTL`): resolving walks every mirror
        and downloads a probe segment, and the same title is resolved again for
        `/api/variants` and again when it is played.

        The winning mirror travels in `fields["source"]` rather than on the
        provider. With more than one request in flight, "the last resolution"
        as shared state let one title be told about another's playlist and
        quality — three viewers are enough to hit that.

        `probe_height` is the rendition to try first: validating a title costs
        one playlist plus one segment, so probing the 4K rung when the default
        is 1080p spends seconds (and megabytes) to learn the same thing.
        """
        key = (media_type, int(tmdb_id), season, episode, only_source)
        missed = self._choose_miss.get(key)
        if missed is not None:
            raise missed
        cached = self._choose_cache.get(key)
        if cached is not None:
            return cached
        try:
            playlist = self._choose_once(
                media_type, tmdb_id, season, episode, only_source, probe_height
            )
        except ProviderError as exc:
            self._choose_miss.set(key, exc)
            raise
        self._choose_cache.set(key, playlist)
        return playlist

    def _playlist(self, text: str, base: str, source: str) -> Playlist:
        """The Playlist a validated master becomes, with its CDN's headers."""
        return Playlist(
            provider=self.name,
            text=text,
            base=base,
            referer=self.referer_for(base),
            transport="curl" if self.cno_transport(base) else "",
            fields={"source": source},
        )

    def _choose_once(self, media_type, tmdb_id, season, episode,
                     only_source, probe_height) -> Playlist:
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
                return self._playlist(text, base, source)

            # the master is parsed by the shared reader, so a rendition is
            # known by the same tier/codec rules every provider uses
            candidates = [
                (
                    rung["height"],
                    rung["bandwidth"],
                    self._cno_home(urljoin(base, rung["uri"])),
                )
                for rung in playlist_rungs(text)
                if rung["uri"]
            ]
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
                return self._playlist(text, base, source)
        errors = "; ".join(self._last_errors or [])
        raise NoSource(
            f"no HLS stream for {media_type} {tmdb_id}"
            + (f" S{int(season):02d}E{int(episode):02d}" if season and episode else "")
            + (f": {last_error}" if last_error else "")
            + (f" ({errors})" if errors else "")
        )

# the historic names, for the modules that import them from here
PressError = ProviderError
