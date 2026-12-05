#!/usr/bin/env python3
"""VidSrc — `vidsrc.sh`, an embed that resolves one coordinate through five hops.

VidSrc is a TMDB/IMDb embed: `/embed/movie/<tmdb>` and
`/embed/tv/<tmdb>/<s>/<e>` open a player, and that player asks its own API for
the streams. Nothing about the media is in the page, so every request is walked
in the order the player walks it:

    GET vidsrc.sh/vs_src.php?type=movie&id=<tmdb>        (or type=tv&id=<tmdb>/<s>/<e>)
        {"src": "https://<player-host>/embed/movie/<tmdb>?vs=…"}

    GET <src>                       -> window.CFG = {"playerUrl": "/embed/player/…", …}
    GET <player-host><playerUrl>    -> window.CONFIG = {"apiToken": "<jwt>", …}
    GET data.vidsrc.sh/api.php?type=…&tmdb=…&stream_urls&api_token=<jwt>
        {"status_code": "200", "data": {"stream_urls": "<base64>", …}, "vs": {"wasm_url": …}}

Three things make this source different from the others:

* **The stream listing is encrypted** and the decryptor is a WebAssembly module
  named by the response (`vs.wasm_url`). The player instantiates it and calls its
  `alloc`/`decrypt` exports; there is no Python runtime for that, so it is not
  ported. The image already carries `node` for CNO's gate, so the adapter hands
  the module and the body to a short node script and takes the plaintext back: a
  newline-separated list of `/pl/<P>` URLs. A listing that is already a list is
  used as it is. The module is named by `w`, and its bytes were identical for
  every listing sampled, so it is read once and cached rather than per title.
* **Every request to the stream host carries a token.** `GET <host>/generate.php
  ?api_token=<jwt>` answers a four-hour JWT bound to this client's /24. It is
  bound to the address, not to a title, so it is kept per stream host and reused
  while it is live; the playlists it serves are static, i.e. tokenless, and the
  player stamps `?token=` onto the master, each rendition and each segment — so
  `fetch` does the same for every request, and mints again once when a stamped
  request comes back 403. The chain is eight requests deep, so every hop saved is
  latency a play does not pay; connections are pooled per host for the same
  reason.
* **The media is transport streams under fake names.** A segment is
  `/content/<hash>/<hash>/page-0.html`, served as `text/html`, and its bytes are
  MPEG-TS. The proxy rewrites it as `.ts`, which is what it serves.

The CDN wants the player page as its Referer and answers Cloudflare's
"Attention Required" 403 to a request without one, which reads like the source
being down. The host also serves a chain with no Authority Key Identifier, hence
`https_context()`.

The API names no caption tracks for the titles sampled, so this source
contributes none; the library asks the others.

Only the Python standard library is used, plus `node` for the decryptor.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import time
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit

from providers import (
    Cache,
    Media,
    NoSource,
    Playlist,
    Provider,
    ProviderError,
    UpstreamPool,
    UpstreamStatus,
    Variant,
    allowed_url,
    https_context,
    playlist_rungs,
    tier_height,
)

DEFAULT_BASE = "https://vidsrc.sh"
DEFAULT_DATA = "https://data.vidsrc.sh"
DEFAULT_TTL = 1800.0
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
# the globals the player page hands its own player, one pattern per name
WINDOW_RE = r"window\.%s\s*=\s*(\{.*?\})\s*;"
# the decryptor, run by node: the module's own alloc/decrypt exports, and the
# plaintext starts 12 bytes into the allocation (a length header the player
# skips the same way)
DECRYPT_SCRIPT = r"""
let input = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk) => { input += chunk; });
process.stdin.on("end", async () => {
    try {
        const payload = JSON.parse(input);
        const module = await WebAssembly.compile(
            Buffer.from(payload.wasm, "base64")
        );
        const instance = await WebAssembly.instantiate(module, {});
        const { alloc, decrypt, memory } = instance.exports;
        const encrypted = Buffer.from(payload.data, "base64");
        const pointer = alloc(encrypted.length);
        new Uint8Array(memory.buffer, pointer, encrypted.length).set(encrypted);
        const length = decrypt(pointer, encrypted.length);
        const text = new TextDecoder().decode(
            new Uint8Array(memory.buffer, pointer + 12, length)
        );
        process.stdout.write(text);
    } catch (error) {
        process.stderr.write(String((error && error.message) || error));
        process.exit(1);
    }
});
"""


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", file=sys.stderr, flush=True)


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def origin_of(url: str) -> str:
    """The scheme and host of a URL (`""` when it has none)."""
    parts = urlsplit(url or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def _window(text: str, name: str) -> dict:
    """The object a page assigns to `window.<name>`, when it has one."""
    pattern = WINDOW_RE % re.escape(name)
    for match in re.finditer(pattern, text or "", re.S):
        try:
            value = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


def _stamp(url: str, token: str) -> str:
    """A URL with the stream token attached, which every fetch needs."""
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}token={quote(token, safe='')}"


def _token_from(text: str) -> str:
    """The token `generate.php` answered, plain or wrapped in JSON."""
    text = (text or "").strip()
    if not text:
        return ""
    if text[0] in "{[":
        try:
            payload = json.loads(text)
        except ValueError:
            return ""
        if isinstance(payload, str):
            return payload
        if isinstance(payload, dict):
            for key in ("token", "data", "string", "result"):
                if isinstance(payload.get(key), str):
                    return payload[key]
        return ""
    return text


def _expires(token: str) -> float:
    """When a JWT says it lapses; an hour out when it cannot be read."""
    try:
        claims = token.split(".")[1]
        payload = json.loads(
            base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4))
        )
        return float(payload["exp"])
    except (IndexError, ValueError, KeyError, TypeError):
        return time.time() + 3600.0


class VidSrc(Provider):
    """The vidsrc.sh embed: a walked player, a decryptor, a stamped playlist."""

    name = "vidsrc"
    label = "VidSrc"
    base = DEFAULT_BASE
    data = DEFAULT_DATA

    def __init__(self, base: str = DEFAULT_BASE, data: str = DEFAULT_DATA,
                 timeout: float = 20.0):
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.data = (data or DEFAULT_DATA).rstrip("/")
        self.timeout = float(timeout)
        self.ttl = _float_env("VIDSRC_TTL", DEFAULT_TTL)
        # a coordinate costs eight requests; `/api/variants` asks and so does
        # the play
        self._cache = Cache(self.ttl, size=1024)
        # `w` -> the decryptor module; the same bytes serve every title
        self._wasm = Cache(6 * 3600.0, size=16)
        # stream host -> the token its own `generate.php` minted, plus the
        # api token that minted it (both are bound to this client's address)
        self._tokens: dict[str, dict] = {}
        self._context = https_context()
        self._pool = UpstreamPool(context=self._context)
        self._last_host = ""
        self._last_error = ""

    # -- upstream ----------------------------------------------------------

    def _read(self, url: str, referer: str, byte_range: str = "") -> bytes:
        if not allowed_url(url):
            raise ProviderError(f"blocked untrusted upstream URL: {url}")
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
            "Referer": referer or self.base + "/",
        }
        if byte_range:
            headers["Range"] = byte_range
        try:
            # keep-alive: the player host is read twice and the stream host
            # three times per resolution, and a fresh handshake each time was
            # most of the chain's latency
            _status, _headers, body, _url = self._pool.fetch(
                url, headers, self.timeout
            )
            return body
        except UpstreamStatus as exc:
            # the stream host answers 403 without the token (or the player's
            # Referer), which is not this source's answer for the coordinate
            error = (
                NoSource(f"HTTP {exc.status} for {url}")
                if exc.status in (403, 404)
                else ProviderError(
                    f"HTTP {exc.status} for {url}", transient=exc.status >= 500
                )
            )
            error.status = exc.status
            raise error from exc
        except (http.client.HTTPException, OSError, ValueError) as exc:
            raise ProviderError(
                f"{type(exc).__name__} for {url}: {exc}", transient=True
            ) from exc

    def _json(self, url: str, referer: str) -> dict:
        body = self._read(url, referer).decode("utf-8", "replace")
        try:
            payload = json.loads(body)
        except ValueError as exc:
            # a gated page answers HTML, and that is a miss, not a fault
            snippet = body.lstrip()[:1]
            if snippet == "<":
                raise NoSource(f"{url} answered a page, not a listing") from exc
            raise ProviderError(f"expected JSON from {url}") from exc
        if not isinstance(payload, dict):
            raise ProviderError(f"expected an object from {url}")
        return payload

    def _decode(self, blob: str, vs: dict) -> list:
        """The stream URLs, deciphered by the module the answer names."""
        wasm_url = str(vs.get("wasm_url") or "")
        if wasm_url:
            # `w` names the module and the `_=` beside it is only a cache
            # buster; the bytes behind one `w` do not change between answers
            key = parse_qs(urlsplit(wasm_url).query).get("w", [""])[0]
            wasm = self._wasm.get(key or wasm_url)
            if wasm is None:
                wasm = self._read(wasm_url, self.data + "/")
                self._wasm.set(key or wasm_url, wasm)
        elif vs.get("wasm"):
            try:
                wasm = base64.b64decode(str(vs["wasm"]))
            except (ValueError, TypeError) as exc:
                raise ProviderError(f"the decryptor is not base64: {exc}") from exc
        else:
            raise ProviderError("the listing is encrypted but names no decryptor")
        node = shutil.which("node")
        if not node:
            raise ProviderError(
                "node is not installed, so the encrypted listing cannot be read"
            )
        payload = json.dumps(
            {
                "wasm": base64.b64encode(wasm).decode("ascii"),
                "data": blob.strip(),
            }
        )
        try:
            result = subprocess.run(
                [node, "-e", DECRYPT_SCRIPT],
                input=payload.encode("utf-8"),
                capture_output=True,
                timeout=self.timeout + 10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError(f"the decryptor failed: {exc}") from exc
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").strip()[:200]
            raise ProviderError(f"the decryptor failed: {detail}")
        text = result.stdout.decode("utf-8", "replace")
        return [line.strip() for line in text.splitlines() if line.strip()]

    def _src_url(self, media: Media) -> str:
        """The VS API call that names the player for one coordinate.

        A TV episode is named as one slash-separated path (`id=1396/1/1`),
        exactly as the site's own embed writes it; the encoded form is accepted
        too, but this keeps the URL the one a browser sends.
        """
        if media.media_type == "tv":
            if media.season is None or media.episode is None:
                raise NoSource("season and episode are required for TV")
            return (
                f"{self.base}/vs_src.php?type=tv"
                f"&id={int(media.tmdb)}/{int(media.season)}/{int(media.episode)}"
            )
        return f"{self.base}/vs_src.php?type=movie&id={int(media.tmdb)}"

    def _stream_urls(self, media: Media) -> tuple:
        """Walk the player chain: (player page, stream host URLs, api token)."""
        src = self._json(self._src_url(media), self.base + "/").get("src")
        src = str(src or "")
        if not src.startswith("https://"):
            # a title the catalogue does not hold is `{"src": null}`
            raise NoSource(f"vidsrc has no player for tmdb {media.tmdb}")
        player_host = origin_of(src)
        landing = self._read(src, self.base + "/").decode("utf-8", "replace")
        cfg = _window(landing, "CFG")
        player_path = str(cfg.get("playerUrl") or "")
        if not player_path:
            raise NoSource(f"no player in {src}")
        player = player_host + player_path if player_path.startswith("/") else player_path
        config = _window(
            self._read(player, src).decode("utf-8", "replace"), "CONFIG"
        )
        if config.get("rateLimited"):
            raise ProviderError("vidsrc is rate limiting this address", transient=True)
        api_token = str(config.get("apiToken") or "")
        if not api_token:
            # a gated page carries no token; its verify endpoint mints one only
            # after a captcha, which a playlist cannot solve
            raise NoSource(f"vidsrc gates {src} behind its captcha")
        query = {"type": media.media_type, "tmdb": str(int(media.tmdb)),
                 "stream_urls": "1", "api_token": api_token}
        if media.media_type == "tv":
            query["season"] = str(int(media.season))
            query["episode"] = str(int(media.episode))
        listing = self._json(
            f"{self.data}/api.php?{urlencode(query)}", player_host + "/"
        )
        if str(listing.get("status_code")) != "200":
            raise NoSource(
                f"vidsrc answered status {listing.get('status_code')!r} "
                f"for tmdb {media.tmdb}"
            )
        payload = listing.get("data") or {}
        streams = payload.get("stream_urls") if isinstance(payload, dict) else None
        if isinstance(streams, list):
            urls = [str(item) for item in streams if str(item).startswith("https://")]
        elif isinstance(streams, str) and streams.strip():
            urls = [
                item for item in self._decode(streams, listing.get("vs") or {})
                if item.startswith("https://")
            ]
        else:
            urls = []
        if not urls:
            raise NoSource(f"no stream URL for tmdb {media.tmdb}")
        return player, urls, api_token

    def _mint(self, host: str, api_token: str, referer: str) -> str:
        """The stream host's own token, from the embed's api token."""
        if not api_token:
            raise NoSource(f"no api token to mint a stream token for {host}")
        text = self._read(
            f"{host}/generate.php?api_token={quote(api_token, safe='')}", referer
        ).decode("utf-8", "replace")
        token = _token_from(text)
        if not token:
            raise NoSource(f"{host} refused the api token")
        self._tokens[host] = {
            "token": token,
            "api": api_token,
            "expires": _expires(token),
        }
        return token

    def _stamp(self, url: str) -> str:
        """A stream-host URL with its current token attached."""
        host = origin_of(url)
        entry = self._tokens.get(host) or {}
        token = str(entry.get("token") or "")
        if not token:
            raise NoSource(f"no stream token for {host}; resolve the title again")
        return _stamp(url, token)

    def _master(self, media: Media) -> Playlist:
        """The resolved master for one coordinate."""
        player, urls, api_token = self._stream_urls(media)
        host = origin_of(urls[0])
        # The token is bound to this address, not to a title, and lives four
        # hours, so minting one per resolution spent a hop for nothing. Reuse
        # it while it has time left, but keep the newest api token beside it:
        # that is what `fetch` mints with when a stamped request is refused.
        entry = self._tokens.get(host) or {}
        if (
            not entry.get("token")
            or float(entry.get("expires") or 0) - time.time() < 300
        ):
            self._mint(host, api_token, player)
        else:
            entry["api"] = api_token
        text = self._read(self._stamp(urls[0]), player).decode("utf-8", "replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise ProviderError(f"not an HLS playlist: {urls[0]}")
        self._last_host = host
        return Playlist(
            provider=self.name,
            text=text,
            base=urls[0],
            referer=player,
            transport="",
            fields={"host": host},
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
            f"vidsrc {media.kind} {media.tmdb}"
            + (
                " S%02dE%02d" % (media.season, media.episode)
                if media.media_type == "tv"
                else ""
            )
            + f" ({time.monotonic() - started:.2f}s)"
        )
        return playlist

    # -- the provider interface --------------------------------------------

    def variants(self, media: Media) -> list:
        """Each rung the master publishes, with what a player is shown."""
        playlist = self._choose(media)
        rungs = playlist_rungs(playlist.text)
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
                )
            )
        if not found and "#EXTINF" in playlist.text:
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

    def token(self, url: str, referer: str, transport: str) -> dict:
        # the stream token is minted per host and stays on this side: the proxy
        # token carries only the URL and the Referer, and `fetch` stamps it
        return {}

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> bytes:
        """A segment or a rendition playlist, with the stream token attached."""
        host = origin_of(url)
        try:
            return self._read(self._stamp(url), referer, byte_range)
        except (NoSource, ProviderError) as exc:
            if getattr(exc, "status", 0) != 403:
                raise
            # a token that lapsed between the resolution and this fetch is
            # minted again from the api token that came with the resolution
            entry = self._tokens.get(host) or {}
            self._mint(host, str(entry.get("api") or ""), referer)
            return self._read(self._stamp(url), referer, byte_range)

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        return self.fetch(url, referer, transport, extra).decode(
            "utf-8", "replace"
        )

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
            "host": self._last_host,
            "ttl": int(self.ttl),
            "error": self._last_error,
        }
