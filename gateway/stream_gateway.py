#!/usr/bin/env python3
"""Stable playback gateway for `.strm` files.

The public URL is content-keyed:

    /play/movie/{tmdb}
    /play/tv/{tmdb}/{season}/{episode}

It does not name a provider. It asks the configured sources in order and
returns the first playable HLS manifest, so a source can be replaced or
reimplemented behind its service URL without changing any `.strm` files:

- `library` (CNO, then VidNest) answers every rendition it has of a title;

An optional `/<source>/<height>[/<lang>]` suffix pins one source and rendition,
which is how each entry in a player's version list reaches its own provider.

Resolved manifests (and misses) are cached for a short TTL so a player that
re-requests a playlist does not re-run the upstream resolution.

Only the Python standard library is used.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DEFAULT_PORT = 8790
USER_AGENT = "gateway/1.0"
# a master playlist is a few kilobytes; the body is buffered whole before it is
# cached, so a source that answers the manifest URL with media (or with a body
# that never ends) must not be able to allocate it (2026-12-04 OOM)
MAX_MASTER_BYTES = 8 * 1024 * 1024
# an item, plus the optional /<source>/<height> that pins one rendition
MEDIA_PATH_RE = re.compile(
    r"^(/play/(?:movie/\d+|tv/\d+/\d+/\d+))(?:/[A-Za-z0-9_-]+/\d+(?:/[A-Za-z0-9_-]+)?)?/?$"
)
SOURCES = (
    (
        "library",
        os.environ.get(
            "LIBRARY_URL", "http://library:8789"
        ),
    ),
)


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


class Gateway:
    def __init__(self, sources):
        self.sources = [
            (name, base.rstrip("/"))
            for name, base in sources
            if base and base.rstrip("/")
        ]
        # the body is a master playlist whose proxy tokens carry no expiry, and
        # there are three clients at most: a hit is worth keeping far longer
        # than one probe, because a miss costs the library's whole resolution
        # (every mirror, plus a segment downloaded to validate it)
        self.cache_ttl = float(os.environ.get("GATEWAY_CACHE_TTL", "1800"))
        self.cache_miss_ttl = float(os.environ.get("GATEWAY_CACHE_MISS_TTL", "30"))
        self.cache_max = int(os.environ.get("GATEWAY_CACHE_MAX", "512"))
        self._cache = {}
        self._cache_lock = threading.Lock()
        # one resolution per path at a time: a player that opens a title twice
        # must not make two upstream lookups for the same manifest
        self._flight_lock = threading.Lock()
        self._flights = {}

    def _remember(self, path: str, body, source: str, stamp: float) -> None:
        with self._cache_lock:
            self._cache[path] = (stamp, body, source)
            if len(self._cache) > self.cache_max:
                ttl = max(self.cache_ttl, self.cache_miss_ttl)
                self._cache = {
                    key: value
                    for key, value in self._cache.items()
                    if stamp - value[0] < ttl
                }

    def routes(self, path: str) -> list:
        """The services to try for a request path, in order.

        The library owns the sources (see `providers/`), so the path is handed
        over as given, rendition pin included.
        """
        if not MEDIA_PATH_RE.match(path):
            return []
        return [(name, base + path) for name, base in self.sources]

    def resolve(self, path: str):
        """Return (status, body, source) for the first usable source."""
        with self._flight_lock:
            flight = self._flights.get(path)
            if flight is None:
                flight = threading.Lock()
                self._flights[path] = flight
        try:
            with flight:
                return self._resolve_once(path)
        finally:
            with self._flight_lock:
                if len(self._flights) > 512:
                    self._flights = {
                        key: value
                        for key, value in self._flights.items()
                        if value.locked()
                    }

    def _resolve_once(self, path: str):
        now = time.time()
        with self._cache_lock:
            cached = self._cache.get(path)
            if cached:
                stamp, body, source = cached
                ttl = self.cache_ttl if body is not None else self.cache_miss_ttl
                if now - stamp < ttl:
                    if body is None:
                        return 404, b"", ""
                    return 200, body, source
        headers = {
            "Accept": "application/vnd.apple.mpegurl,*/*",
            "User-Agent": USER_AGENT,
            "Cache-Control": "no-cache",
        }
        failures = []
        for name, url in self.routes(path):
            try:
                with urlopen(
                    Request(url, headers=headers), timeout=30
                ) as response:
                    body = response.read(MAX_MASTER_BYTES + 1)
                    if len(body) > MAX_MASTER_BYTES:
                        raise ValueError("master playlist too large")
                    if response.status == 200 and body.lstrip().startswith(b"#EXTM3U"):
                        self._remember(path, body, name, now)
                        return 200, body, name
                    failures.append(f"{name}: HTTP {response.status}")
            except HTTPError as exc:
                failures.append(f"{name}: HTTP {exc.code}")
            except (URLError, OSError, ValueError) as exc:
                failures.append(f"{name}: {type(exc).__name__}")
        log(f"no source for {path}: {'; '.join(failures) or 'none configured'}")
        self._remember(path, None, "", now)
        return 404, b"", ""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "StreamGateway/1.0"
    timeout = 65

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        self._handle()

    def do_HEAD(self):
        self._handle(head_only=True)

    def _send_bytes(self, status: int, body: bytes, head_only: bool = False) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self._send_bytes(status, body, head_only=(self.command == "HEAD"))

    def _handle(self, head_only: bool = False) -> None:
        path = urlsplit(self.path).path
        if path == "/api/health":
            return self._json(200, {"ok": True})
        if not MEDIA_PATH_RE.match(path):
            return self._json(404, {"error": "not found"})
        status, body, source = self.server.app.resolve(path)
        if status != 200:
            return self._json(404, {"error": "no playable source"})
        log(f"{path} -> {source}")
        self._send_bytes(200, body, head_only=head_only)


class GatewayServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, app: Gateway):
        self.app = app
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            return
        super().handle_error(request, client_address)


def main() -> int:
    port = int(os.environ.get("GATEWAY_PORT", DEFAULT_PORT))
    app = Gateway(SOURCES)
    if not app.sources:
        log("no source services configured")
    server = GatewayServer(("0.0.0.0", port), app)
    print(f"stream gateway on :{port}", flush=True)
    print(f"  sources: {', '.join(name for name, _ in app.sources) or 'none'}",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
