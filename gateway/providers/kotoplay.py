#!/usr/bin/env python3
"""KotoPlay: anime for a TMDB coordinate, through the service's own index.

KotoPlay's API answers by slug alone (`/data/anime` has no id lookup), so
`koto_index.Index` maps a TMDB coordinate to a show and a `koto.Catalog`
resolves its episodes to MegaPlay manifests. A show carries both audio tracks,
and each track's master lists its own renditions, so `variants()` reports one
ladder per track: that is the sub/dub choice a player is offered, and the
`lang` a proxy token carries.

The resolution (show -> episode -> server -> manifest) and its cache live here
rather than in the anime service, because the `.strm` service and the gateway
resolve the same title and must never disagree about it.

Only the Python standard library is used.
"""

from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

import koto
import koto_index
from providers import (
    Cache,
    Media,
    NoSource,
    Playlist,
    Provider,
    ProviderError,
    Variant,
    language_code,
    origin,
    playlist_rungs,
    playlist_seconds,
    tier_height,
)

DEFAULT_BASE = "https://kotoplay.to"
DEFAULT_LANG = "dub"
DEFAULT_TIMEOUT = 20.0
LANGS = ("sub", "dub")
# a resolved manifest is reused for a while; a miss is kept shorter, because a
# source that was missing an episode may be fixed upstream
RESOLVE_TTL = 3600.0
RESOLVE_MISS_TTL = 300.0
# the track list next to an episode does not change once it is published, and a
# player asks for it again when the subtitle menu is opened
SUB_TTL = 6 * 3600.0
# the player serves its captions under `/subtitles/<code>-<n>.vtt`
_SUBTITLE_URL_RE = re.compile(r"/([a-z]{3})-\d*\.(?:vtt|srt)(?:\?|$)", re.I)
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)


def _short(url: str, limit: int = 160) -> str:
    return url if len(url) <= limit else url[:limit] + "..."


def referer_for(player_link: str, manifest: str) -> str:
    """The Referer a media host expects: the player page, when it is not the CDN."""
    try:
        player = urlsplit(player_link)
        upstream = urlsplit(manifest)
        if player.scheme and player.netloc and player.netloc != upstream.netloc:
            return f"{player.scheme}://{player.netloc}/"
    except ValueError:
        pass
    return player_link or manifest


class KotoPlay(Provider):
    """KotoPlay, keyed by TMDB coordinate (and by slug for the `.strm` service)."""

    name = "kotoplay"
    label = "KotoPlay"
    # an anime's own track, sub or dub, is preferred over a mirror's copy of
    # the same episode: the press sources hand out one audio track per title
    # and label every rendition with a height, which used to outrank this
    rank = 10
    base = DEFAULT_BASE
    lang = DEFAULT_LANG

    def __init__(self, data_dir: Path, *, base: str = DEFAULT_BASE,
                 lists_url: str = koto_index.DEFAULT_LISTS_URL,
                 lang: str = DEFAULT_LANG, catalog=None, timeout: float = None,
                 log=None):
        self.base = (base or DEFAULT_BASE).rstrip("/")
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.lists_url = lists_url
        self.log = log or (lambda message: None)
        self.lang = lang if lang in LANGS else DEFAULT_LANG
        self.timeout = float(timeout or DEFAULT_TIMEOUT)
        self.catalog = catalog or koto.Catalog(
            self.base, lang=self.lang, timeout=self.timeout
        )
        # the anime service resolves by slug alone, so the TMDB index is only
        # built (and only scanned) for the gateway, on its first use
        self._index = None
        self._index_lock = threading.Lock()
        self._cache = {}
        self._lock = threading.Lock()
        self._subtitles = Cache(SUB_TTL)

    @property
    def index(self) -> koto_index.Index:
        with self._index_lock:
            if self._index is None:
                self._index = koto_index.Index(
                    self.catalog,
                    self.data_dir,
                    lists_url=self.lists_url,
                    log=self.log,
                )
                self._index.start()
            return self._index

    def start(self) -> None:
        """Build the index with the service, not with the first play.

        Mapping a TMDB coordinate, or the IMDb id a subtitle lookup arrives
        with, is a dataset fetch plus a catalogue scan: doing it here costs         a restart a few seconds instead of making the first viewer wait.
        """
        _ = self.index

    # -- resolving ---------------------------------------------------------

    def _text(self, url: str, referer: str = "") -> str:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.apple.mpegurl,*/*",
            "Accept-Encoding": "identity",
        }
        if referer:
            headers["Referer"] = referer
        try:
            with urlopen(Request(url, headers=headers), timeout=self.timeout) as response:
                return response.read().decode("utf-8", "replace")
        except HTTPError as exc:
            raise ProviderError(
                f"HTTP {exc.code} for {_short(url)}", transient=exc.code >= 500
            ) from exc
        except (URLError, OSError, ValueError) as exc:
            raise ProviderError(
                f"{type(exc).__name__} for {_short(url)}: {exc}", transient=True
            ) from exc

    def resolve_manifest(self, slug: str, number, lang: str):
        """(manifest URL, referer) for one episode, cached on a TTL."""
        if lang not in LANGS:
            raise ValueError("lang must be sub or dub")
        # a film is asked for with no episode number at all, which is a movie's
        # own coordinate rather than a chapter to look up
        number = "movie" if number is None else number
        key = (slug, str(number).strip().lower(), lang)
        now = time.time()
        with self._lock:
            cached = self._cache.get(key)
            if cached:
                stamp, value, referer = cached
                ttl = RESOLVE_MISS_TTL if isinstance(value, Exception) else RESOLVE_TTL
                if now - stamp < ttl:
                    if isinstance(value, Exception):
                        raise value
                    return value, referer

        show = self.catalog.show(slug)
        episode = None
        if str(number).strip().lower() not in ("movie", "", "0", "none"):
            episode = show.episode(number)
        if episode is None:
            episodes = show.episodes
            if not episodes:
                missing = NoSource(f"{show.slug} has no episodes")
                self._remember(key, now, missing, None)
                raise missing
            episode = episodes[0]
        try:
            server = episode.server(lang=lang)
            manifest = self.catalog.resolve(server.url)
        except koto.CatalogError as exc:
            self.log(
                f"kotoplay resolve failed {slug} {number} {lang}: {exc}"
            )
            self._remember(key, now, exc, None)
            raise ProviderError(str(exc), transient=False) from exc
        self.log(
            f"kotoplay resolve ok {slug} {number} {lang} server={server.name} "
            f"-> {_short(manifest)}"
        )
        referer = referer_for(server.url, manifest)
        self._remember(key, now, manifest, referer)
        return manifest, referer

    def _remember(self, key, stamp: float, value, referer) -> None:
        with self._lock:
            self._cache[key] = (stamp, value, referer)
            if len(self._cache) > 2048:
                ttl = max(RESOLVE_TTL, RESOLVE_MISS_TTL)
                self._cache = {
                    entry: cached
                    for entry, cached in self._cache.items()
                    if stamp - cached[0] < ttl
                }

    def open_slug(self, slug: str, number, lang: str) -> Playlist:
        """The playlist for one slug and episode, for the `.strm` writer."""
        manifest, referer = self.resolve_manifest(slug, number, lang)
        return Playlist(
            provider=self.name, text="", base=manifest, referer=referer
        )

    # -- the provider interface --------------------------------------------

    @staticmethod
    def _langs(show) -> list:
        """The audio tracks a show carries, the preferred one first.

        The show lists a count per track, and a count of zero is the only
        signal that a track is missing; an unlisted count means the same.
        """
        usable = [
            lang for lang in LANGS
            if show.get("is_" + lang) not in (0, "0", False)
        ]
        return usable or list(LANGS)

    def _target(self, media: Media):
        """(show, episode number or None) for a TMDB coordinate."""
        entry = self.index.lookup(media.media_type, media.tmdb, media.season)
        if entry is None:
            if not self.index.ready:
                raise ProviderError(
                    "the kotoplay index is still building", transient=True
                )
            raise NoSource(f"kotoplay has no show for tmdb {media.tmdb}")
        show = self.catalog.show(entry["slug"])
        if media.media_type == "movie":
            return show, None
        number = int(media.episode or 1)
        if entry["episodes"] and number > entry["episodes"]:
            raise NoSource(
                f"kotoplay has {entry['episodes']} episodes of {entry['title']}"
            )
        return show, number

    def variants(self, media: Media) -> list:
        show, number = self._target(media)
        langs = self._langs(show)

        def ladder(lang: str) -> list:
            try:
                manifest, referer = self.resolve_manifest(show.slug, number, lang)
                text = self._text(manifest, referer)
            except (NoSource, ProviderError) as exc:
                # A rate limit or a timeout is not "this show has no dub": the
                # list that comes back short of this track is not the answer.
                if isinstance(exc, ProviderError) and exc.transient:
                    self.note_degraded()
                self.log(f"kotoplay {lang} unavailable for {show.slug}: {exc}")
                return []
            rungs = playlist_rungs(text) or (
                [{"height": 0, "width": 0, "bandwidth": 0,
                  "codec": "", "level": 0, "uri": ""}]
                if "#EXTINF" in text
                else []
            )
            seconds = self._runtime(manifest, referer, text, rungs)
            return [
                Variant(
                    source=self.name,
                    label=self.label,
                    height=tier_height(rung["height"]),
                    width=rung["width"],
                    bandwidth=rung["bandwidth"],
                    codec=rung["codec"],
                    level=rung["level"],
                    size=int(rung["bandwidth"] * seconds / 8)
                    if rung["bandwidth"] and seconds
                    else 0,
                    lang=lang,
                )
                for rung in rungs
            ]

        # each track costs its own resolve, master and runtime fetch, and the
        # tracks are independent: read them together instead of one after the
        # other, which halved the variants answer for every anime
        if len(langs) > 1:
            with ThreadPoolExecutor(max_workers=len(langs)) as pool:
                batches = list(pool.map(ladder, langs))
        else:
            batches = [ladder(lang) for lang in langs]
        return [variant for batch in batches for variant in batch]

    def _runtime(self, base: str, referer: str, text: str, rungs: list) -> float:
        """How long the title runs, read from one rendition's own playlist."""
        if "#EXT-X-STREAM-INF" not in text:
            return playlist_seconds(text)
        for rung in rungs:
            if not rung["uri"]:
                continue
            try:
                return playlist_seconds(
                    self._text(urljoin(base, rung["uri"]), referer)
                )
            except (NoSource, ProviderError) as exc:
                self.log(f"kotoplay runtime unavailable: {exc}")
                return 0.0
        return 0.0

    def open(self, media: Media, variant: Variant | None) -> Playlist:
        show, number = self._target(media)
        wanted = variant.lang if variant and variant.lang else self.lang
        langs = self._langs(show)
        # never ask for a track the show does not carry: a dub request against
        # a subs-only show is a wasted round trip, and the server list is empty
        ordered = (
            [wanted] + [lang for lang in langs if lang != wanted]
            if wanted in langs
            else list(langs)
        )
        for lang in ordered:
            try:
                manifest, referer = self.resolve_manifest(show.slug, number, lang)
            except (NoSource, ProviderError) as exc:
                self.log(f"kotoplay open {lang} failed for {show.slug}: {exc}")
                continue
            return Playlist(
                provider=self.name,
                text=self._text(manifest, referer),
                base=manifest,
                referer=referer,
                height=variant.height if variant else 0,
                fields={"lang": lang},
            )
        raise NoSource(f"kotoplay has no {wanted} stream for {show.title}")

    def subtitles(self, imdb: str, season=None, episode=None,
                  tmdb=None) -> list:
        """The caption tracks the episode carries, or none.

        `tmdb` is ignored: this index is keyed by the IMDb id the lookup
        arrives with, which is the coordinate the streaming library needs.

        A player asks for subtitles with a series' IMDb id and an episode
        number, which the index maps back to the show. The tracks are the same
        ones the `.strm` writer saves next to the file, so a request that is
        repeated costs a cache hit.
        """
        entry = self.index.lookup_imdb(imdb, season)
        if entry is None:
            return []
        number = episode if episode not in (None, "", 0) else None
        key = (entry["slug"], str(number or ""), self.lang)
        cached = self._subtitles.get(key)
        if cached is not None:
            return list(cached)
        tracks = self._tracks(entry, number)
        self._subtitles.set(key, tracks)
        return list(tracks)

    def _tracks(self, entry: dict, number) -> list:
        """Every caption track the show offers for one episode."""
        show = self.catalog.show(entry["slug"])
        if number is None:
            episodes = show.episodes
            if not episodes:
                return []
            number = episodes[0].number
        found = []
        for lang in self._langs(show):
            try:
                server = show.episode(number).server(lang=lang)
                tracks = server.subtitles()
            except (koto.CatalogError, koto.NoStream, OSError) as exc:
                self.log(f"kotoplay subtitles {lang} failed for {show.slug}: {exc}")
                continue
            # the player's own page, as its CDN wants a Referer: a bare
            # origin answers 403 for the caption file
            page = origin(server.url)
            referer = page.rstrip("/") + "/" if page else ""
            for track in tracks:
                url = track.get("url") or ""
                if not url:
                    continue
                found.append(
                    {
                        "lang": self._language(track),
                        "label": track.get("label") or "",
                        "url": url,
                        "referer": referer,
                    }
                )
            if found:
                return found
        return found

    @staticmethod
    def _language(track: dict) -> str:
        """The code a track names, from its URL (`eng-2.vtt`) or its label.

        The filename is the better signal but not a reliable one: the English
        track is served as `<md5>.vtt`, and only its label says `English`.
        """
        match = _SUBTITLE_URL_RE.search(str(track.get("url") or ""))
        return language_code(
            match.group(1) if match else "",
            track.get("language"),
            track.get("label"),
        )

    def fetch(self, url: str, referer: str, transport: str,
              extra: dict | None = None, byte_range: str = "") -> bytes:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Accept-Encoding": "identity",
        }
        if referer:
            headers["Referer"] = referer
        if byte_range:
            headers["Range"] = byte_range
        try:
            with urlopen(Request(url, headers=headers), timeout=self.timeout) as response:
                return response.read()
        except HTTPError as exc:
            raise ProviderError(
                f"HTTP {exc.code} for {_short(url)}", transient=exc.code >= 500
            ) from exc
        except (URLError, OSError, ValueError) as exc:
            raise ProviderError(
                f"{type(exc).__name__} for {_short(url)}: {exc}", transient=True
            ) from exc

    def fetch_text(self, url: str, referer: str, transport: str,
                   extra: dict | None = None) -> str:
        return self._text(url, referer)

    def stats(self) -> dict:
        return {
            "base": self.base,
            "lang": self.lang,
            # read through the property: reporting the private attribute said
            # "never ready" and left the build to the first request
            "index": self.index.stats(),
        }
