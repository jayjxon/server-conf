#!/usr/bin/env python3
"""Unit tests for the gateway's source layer.

    python3 -m unittest gateway/test_providers.py    (from the repo root)

Everything here runs offline: the shared playlist rewriter, the provider
registry, the KotoPlay provider over a stub catalogue, and the library's front
door over a stub registry.
"""

from __future__ import annotations

import pathlib
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import base64  # noqa: E402
import json  # noqa: E402
import struct  # noqa: E402
from unittest import mock  # noqa: E402

import hls  # noqa: E402
import koto  # noqa: E402
import library  # noqa: E402
import providers  # noqa: E402
from providers import cno  # noqa: E402
from providers import Media, NoSource, Playlist, Registry, Variant  # noqa: E402
from providers.kotoplay import KotoPlay  # noqa: E402
from providers import movy  # noqa: E402
from providers.vidsrc import VidSrc  # noqa: E402
from providers.cno import Press  # noqa: E402
from providers.lemovie import LeMovie, unwrap  # noqa: E402

MOVY_MASTER = (
    "#EXTM3U\n"
    '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=6152556,RESOLUTION=1920x1080,'
    'FRAME-RATE=23.974,CODECS="avc1.640028,mp4a.40.2"\n'
    "sd/136/index-s1080p-v1-a1.m3u8?s=1\n"
    '#EXT-X-STREAM-INF:PROGRAM-ID=1,BANDWIDTH=1322438,RESOLUTION=852x480,'
    'FRAME-RATE=23.974,CODECS="avc1.4d401e,mp4a.40.2"\n'
    "sd/136/index-s480p-v1-a1.m3u8?s=1\n"
)

MASTER = (
    "#EXTM3U\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=6109796,RESOLUTION=2592x1080,CODECS="avc1.640032,mp4a.40.2"\n'
    "/v/cropped.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=3097313,RESOLUTION=1728x720,CODECS="avc1.4d401f,mp4a.40.2"\n'
    "/v/true720.m3u8\n"
)
MEDIA = "#EXTM3U\n#EXTINF:6.0,\nseg1.ts\n#EXTINF:6.0,\nseg2.ts\n#EXT-X-ENDLIST\n"
FMP4 = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:6.0,\nseg1.m4s\n#EXT-X-ENDLIST\n'


def signer():
    return hls.Signer(pathlib.Path(tempfile.mkdtemp()) / "secret")


class HlsTests(unittest.TestCase):
    def test_master_uris_are_proxied_with_a_playlist_suffix(self):
        text = hls.rewrite_manifest(
            MASTER,
            "https://cdn.example/master.m3u8",
            public_url="https://x/base",
            signer=signer(),
        )
        lines = [line for line in text.splitlines() if line and not line.startswith("#")]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertTrue(line.startswith("https://x/base/p/"), line)
            self.assertTrue(line.endswith(".m3u8"), line)

    def test_media_segments_take_the_extension_ffmpeg_needs(self):
        text = hls.rewrite_manifest(
            MEDIA, "https://cdn.example/v/1.m3u8",
            public_url="https://x", signer=signer(),
        )
        segment_lines = [
            line for line in text.splitlines() if line and not line.startswith("#")
        ]
        self.assertEqual(len(segment_lines), 2)
        self.assertTrue(all(line.endswith(".ts") for line in segment_lines))

        text = hls.rewrite_manifest(
            FMP4, "https://cdn.example/v/1.m3u8",
            public_url="https://x", signer=signer(),
        )
        self.assertIn(".mp4", text)  # the init section
        self.assertTrue(any(line.endswith(".m4s") for line in text.splitlines()))

    def test_only_the_default_audio_rendition_is_advertised(self):
        # each audio rendition is one more playlist a probe has to fetch, and
        # LE-Embed's are ~1.4 MB: six languages cost ~5 s of every probe
        master = (
            "#EXTM3U\n"
            "#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"a\",NAME=\"English\","
            "DEFAULT=YES,URI=\"https://cdn/en.m3u8\"\n"
            "#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"a\",NAME=\"Spanish\","
            "DEFAULT=NO,URI=\"https://cdn/es.m3u8\"\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720,AUDIO=\"a\"\n"
            "v720.m3u8\n"
        )
        keep = dict(public_url="https://x", signer=signer())
        one = hls.rewrite_manifest(
            master, "https://cdn/v/master.m3u8", audio="default", **keep
        )
        self.assertEqual(one.count("TYPE=AUDIO"), 1)
        self.assertIn("English", one)
        self.assertIn('AUDIO="a"', one)
        every = hls.rewrite_manifest(master, "https://cdn/v/master.m3u8", **keep)
        self.assertEqual(every.count("TYPE=AUDIO"), 2)

    def test_caption_renditions_are_dropped_from_the_master(self):
        # a caption rendition costs every probe one extra playlist fetch per
        # language, and its WEBVTT segments failed ffmpeg's extension check:
        # LE-Embed's 13 of them made a probe walk for ~10 s and then fail
        master = (
            "#EXTM3U\n"
            "#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID=\"subs\",NAME=\"English\","
            "URI=\"https://cdn/en.m3u8\"\n"
            "#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID=\"aud\",NAME=\"English\","
            "URI=\"https://cdn/en-audio.m3u8\"\n"
            "#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720,"
            "SUBTITLES=\"subs\",AUDIO=\"aud\"\n"
            "v720.m3u8\n"
        )
        text = hls.rewrite_manifest(
            master, "https://cdn/v/master.m3u8",
            public_url="https://x", signer=signer(),
        )
        self.assertNotIn("SUBTITLES", text)
        self.assertIn('TYPE=AUDIO', text)  # audio is media, and stays
        self.assertIn(
            "#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=1280x720,AUDIO=\"aud\"",
            text,
        )

    def test_pin_variant_keeps_one_rendition(self):
        pinned = hls.pin_variant(MASTER, 720)
        self.assertIn("/v/true720.m3u8", pinned)
        self.assertNotIn("/v/cropped.m3u8", pinned)
        # a height between rungs takes the highest one below it
        self.assertIn("/v/true720.m3u8", hls.pin_variant(MASTER, 1000))

    def test_cap_master_drops_the_top_and_never_all(self):
        lines = MASTER.splitlines()
        capped = hls.cap_master(lines, 720)
        self.assertNotIn("/v/cropped.m3u8", "\n".join(capped))
        # nothing fits under the cap: the smallest rendition survives
        capped = hls.cap_master(lines, 240)
        self.assertEqual(len([line for line in capped if not line.startswith("#")]), 1)

    def test_tokens_round_trip(self):
        signing = signer()
        token = signing.dumps({"u": "https://cdn/x.ts", "p": "kotoplay", "r": "https://k/"})
        self.assertEqual(
            signing.loads(token),
            {"u": "https://cdn/x.ts", "p": "kotoplay", "r": "https://k/"},
        )
        with self.assertRaises(ValueError):
            signing.loads(token[:-2] + "aa")


class FakeProvider(providers.Provider):
    def __init__(self, name, variants=(), playlist=None, error=None, owns=(),
                 rank=0, subtitles=()):
        self._owns = set(owns)
        self.rank = rank
        self.name = name
        self.label = name.upper()
        self._variants = list(variants)
        self._playlist = playlist
        self._error = error
        self._subtitles = list(subtitles)
        self.opens = []
        # a rendition playlist this provider answers, and how many times it was
        # asked for it (the proxy caches the rewritten body)
        self._text = None
        self.fetched = 0

    def subtitles(self, imdb, season=None, episode=None, tmdb=None):
        return list(self._subtitles)

    def owns(self, source):
        return source == self.name or source in self._owns

    def variants(self, media):
        if self._error:
            raise self._error
        return list(self._variants)

    def open(self, media, variant):
        self.opens.append(variant)
        if self._error and not self._variants:
            raise self._error
        return self._playlist or Playlist(
            provider=self.name, text=MASTER, base="https://cdn/master.m3u8"
        )

    def fetch_text(self, url, referer, transport, extra=None):
        self.fetched += 1
        return MEDIA if self._text is None else self._text


class LanguageCodeTests(unittest.TestCase):
    def test_every_spelling_a_source_uses_names_the_same_code(self):
        for value, expected in (
            ("eng", "en"), ("en", "en"), ("English", "en"),
            ("spa-5.vtt", "es"),
            ("Spanish (- Espanol(Espana))", "es"),
            ("Klingon", ""), ("Portuguese", "pt"), ("ger", "de"),
            ("", ""), (None, ""),
        ):
            self.assertEqual(providers.language_code(value), expected, value)

    def test_the_first_value_that_names_a_language_wins(self):
        self.assertEqual(providers.language_code("", None, "ara", "Arabic"), "ar")
        self.assertEqual(providers.language_code("zzz", "French"), "fr")


class SourceSubtitleTests(unittest.TestCase):
    """A source's own caption tracks, as each provider reads them."""

    def wait_for_mirrors(self, provider, tmdb, timeout=3.0):
        """Block until the background mirror walk has cached its answer."""
        key = ("movie", int(tmdb), None, None)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if (provider._subtitles.get(key) is not None
                    or provider._subtitle_miss.get(key) is not None):
                return
            time.sleep(0.01)
        self.fail("the mirror walk never finished")

    SUBTITLE_MASTER = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="English",'
        'LANGUAGE="en",DEFAULT=YES,URI="subs/en.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",'
        'DEFAULT=YES,URI="aud/en.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="subs",NAME="Spanish",'
        'LANGUAGE="es",URI="https://cdn/subs/es.m3u8"\n'
    )

    def test_a_master_names_its_caption_renditions_and_not_its_audio(self):
        groups = providers.subtitle_groups(self.SUBTITLE_MASTER)
        self.assertEqual([group["lang"] for group in groups], ["en", "es"])
        self.assertEqual(
            [group["uri"] for group in groups],
            ["subs/en.m3u8", "https://cdn/subs/es.m3u8"],
        )
        self.assertTrue(groups[0]["default"])
        self.assertEqual(providers.subtitle_groups(MASTER), [])

    def test_fragments_join_into_one_document_with_one_header(self):
        first = "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nfirst\n"
        second = (
            "WEBVTT\n"
            "X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:900000\n\n"
            "00:00:03.000 --> 00:00:04.000\nsecond\n"
        )
        text = providers.join_webvtt([first, second])
        self.assertEqual(text.count("WEBVTT"), 1)
        self.assertNotIn("X-TIMESTAMP-MAP", text)
        self.assertIn("first", text)
        self.assertIn("second", text)
        self.assertNotIn("\n\n\n", text)

    def test_an_srt_file_becomes_webvtt(self):
        srt = (
            "1\r\n00:00:01,500 --> 00:00:03,000\r\nHello\r\n\r\n"
            "2\r\n00:00:04,000 --> 00:00:05,000\r\nThere\r\n"
        )
        text = providers.srt_to_vtt(srt)
        self.assertTrue(text.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:01.500 --> 00:00:03.000", text)
        self.assertIn("Hello", text)
        # a source that already publishes WebVTT hands it over untouched
        self.assertEqual(providers.srt_to_vtt("WEBVTT\n\nx\n"), "WEBVTT\n\nx\n")

    def test_le_embed_hands_over_the_groups_its_master_declares(self):
        provider = LeMovie()
        provider._choose = lambda media: Playlist(  # no page fetch in a test
            provider="lemovie",
            text=self.SUBTITLE_MASTER,
            base="https://cdn/movie/master.m3u8",
            referer="https://lemovie.site/",
        )
        tracks = provider.subtitles("tt0000001", tmdb=228150)
        self.assertEqual([track["lang"] for track in tracks], ["en", "es"])
        self.assertEqual(
            [track["url"] for track in tracks],
            ["https://cdn/movie/subs/en.m3u8", "https://cdn/subs/es.m3u8"],
        )
        self.assertEqual(tracks[0]["referer"], "https://lemovie.site/")
        self.assertTrue(tracks[0]["extra"]["subs"])
        self.assertEqual(provider.subtitles("tt0000001"), [])

    def test_cnos_own_tracks_lead_whatever_has_resolved(self):
        provider = Press()
        provider.refresh_sources = lambda: ["vidora"]
        provider._json = lambda url: {
            "sources": [
                {"tracks": [{"label": "English", "file": "https://cdn/en.srt"}]}
            ]
        }
        # CNO's own caption endpoint, which its player loads
        provider._curl_bytes = lambda url, referer="", byte_range="": (
            b"WEBVTT\n\n00:00:58.981 --> 00:01:01.443\nHello\n"
        )
        # measured on Project Hail Mary: the VidNest file is ~8 s off CNO's own
        # encode, and a player asks for subtitles before anything resolved, so
        # the order cannot wait to learn which source plays. CNO's files are
        # answered at once and the mirror's walk lands behind that answer.
        self.assertEqual(
            [t["source"] for t in provider.subtitles("tt0000001", tmdb=228150)],
            ["CNO", "CNO"],
        )
        self.wait_for_mirrors(provider, 228150)
        tracks = provider.subtitles("tt0000001", tmdb=228150)
        self.assertEqual(len(tracks), 3)  # en, es from CNO, then the mirror's
        self.assertEqual(tracks[0]["url"],
                         "https://beta.cno.to/screen/subs/movie/228150/en.vtt?hi=0")
        self.assertEqual(tracks[0]["lang"], "en")
        self.assertEqual(tracks[0]["source"], "CNO")
        self.assertTrue(tracks[0]["prefer"])
        self.assertFalse(tracks[-1]["prefer"])
        self.assertEqual(tracks[-1]["url"], "https://cdn/en.srt")

        # a resolution for either source leaves that order alone: it is read
        # from the caption files, not from what the resolution happened to pick
        for source, base in (
            ("cno", "https://beta.cno.to/screen/master/movie/228150"),
            ("vidora", "https://cdn/m.m3u8"),
        ):
            provider._choose_cache.set(
                ("movie", 228150, None, None, None),
                Playlist(provider="press", text="#EXTM3U\n", base=base,
                         fields={"source": source}),
            )
            again = provider.subtitles("tt0000001", tmdb=228150)
            self.assertEqual([t["source"] for t in again], ["CNO", "CNO", "VidNest"])
            self.assertEqual([t["prefer"] for t in again], [True, True, False])

    def test_the_press_tracks_are_labelled_deduped_and_converted(self):
        provider = Press()
        provider.refresh_sources = lambda: ["f3xr"]
        provider._json = lambda url: {
            "sources": [
                {
                    "tracks": [
                        {"label": "English", "file": "https://cdn/en.srt"},
                        {"label": "Spanish", "file": "https://cdn/es.srt"},
                        {"label": "English", "file": "https://cdn/en.srt"},
                        {"label": "Klingon", "file": "https://cdn/tlh.srt"},
                    ]
                }
            ]
        }
        # CNO carries nothing for this one, so the first answer is empty and
        # only the mirror's tracks remain once its walk has landed
        provider._curl_bytes = lambda *args, **kwargs: b""
        self.assertEqual(provider.subtitles("tt0000001", tmdb=228150), [])
        self.wait_for_mirrors(provider, 228150)
        tracks = provider.subtitles("tt0000001", tmdb=228150)
        self.assertEqual(
            [(track["lang"], track["url"]) for track in tracks],
            [("en", "https://cdn/en.srt"), ("es", "https://cdn/es.srt")],
        )
        self.assertTrue(tracks[0]["extra"]["vtt"])

        def asked_again(url):
            raise AssertionError(f"the API was asked twice: {url}")

        provider._json = asked_again
        self.assertEqual(len(provider.subtitles("tt0000001", tmdb=228150)), 2)

    def test_every_mirror_is_asked_at_once_and_the_first_with_tracks_wins(self):
        provider = Press()
        provider.refresh_sources = lambda: ["vidora", "q7mv"]
        asked = []

        def lookup(url):
            asked.append(url)
            if "source=vidora" in url:
                raise NoSource("nothing on this mirror")
            return {
                "sources": [
                    {"tracks": [
                        {"label": "English", "file": "https://cdn/en.srt"},
                        {"label": "Spanish", "file": "https://cdn/es.srt"},
                    ]}
                ]
            }

        provider._json = lookup
        # the walk itself, not the request path: the answer is returned while
        # this runs on a worker
        tracks = provider._mirror_tracks("movie", 228150, None, None)
        # both mirrors are asked even though the first had nothing to give:
        # asked in turn they cost their sum, and Remux abandons a subtitle
        # answer after 5 s
        self.assertEqual(len(asked), 2)
        self.assertEqual(
            [(track["lang"], track["url"]) for track in tracks],
            [("en", "https://cdn/en.srt"), ("es", "https://cdn/es.srt")],
        )


class RegistryTests(unittest.TestCase):
    def test_variants_are_ranked_by_preference_not_by_height(self):
        """A ranked provider leads even when its renditions declare no height."""
        registry = Registry([
            FakeProvider("press", [
                Variant("cno", "CNO", height=1080, bandwidth=8_000_000),
                Variant("cno", "CNO", height=720, bandwidth=3_000_000),
            ]),
            FakeProvider("kotoplay", [
                Variant("kotoplay", "KotoPlay", lang="sub"),
                Variant("kotoplay", "KotoPlay", lang="dub"),
            ], rank=10),
        ])
        found = registry.variants(Media("series", 1, 1, 1))
        self.assertEqual(
            [(item.source, item.lang) for item in found],
            [("kotoplay", "dub"), ("kotoplay", "sub"), ("cno", ""), ("cno", "")],
        )
        self.assertEqual([item.height for item in found], [0, 0, 1080, 720])

    def test_equal_ranked_providers_are_ordered_by_rendition(self):
        registry = Registry([
            FakeProvider("cno", [Variant("cno", "CNO", height=720)]),
            FakeProvider("vidnest", [Variant("vidnest", "VidNest", height=1080)]),
        ])
        found = registry.variants(Media("movie", 1))
        self.assertEqual([item.height for item in found], [1080, 720])

    def test_auto_play_asks_the_ranked_provider_first(self):
        press = FakeProvider("press", [Variant("cno", "CNO", height=1080)])
        kotoplay = FakeProvider("kotoplay", rank=10)
        registry = Registry([press, kotoplay])
        self.assertEqual(registry.providers[0].name, "kotoplay")
        self.assertEqual(registry.open(Media("series", 1, 1, 1)).provider, "kotoplay")
        self.assertEqual(press.opens, [])

    def test_a_broken_provider_does_not_hide_the_others(self):
        registry = Registry([
            FakeProvider("broken", error=RuntimeError("down")),
            FakeProvider("cno", [Variant("cno", "CNO", height=1080)]),
        ])
        found = registry.variants(Media("movie", 1))
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].source, "cno")

    def test_open_falls_through_to_the_next_provider(self):
        registry = Registry([
            FakeProvider("broken", error=NoSource("nothing here")),
            FakeProvider("kotoplay"),
        ])
        playlist = registry.open(Media("series", 1, 1, 1))
        self.assertEqual(playlist.provider, "kotoplay")

    def test_a_pinned_variant_reaches_only_its_provider(self):
        cno = FakeProvider("cno", [Variant("cno", "CNO", height=1080)])
        koto = FakeProvider("kotoplay")
        registry = Registry([cno, koto])
        playlist = registry.open(
            Media("series", 1, 1, 1),
            Variant("kotoplay", "KotoPlay", height=1080, lang="sub"),
        )
        self.assertEqual(playlist.provider, "kotoplay")
        self.assertEqual(cno.opens, [])
        self.assertEqual(koto.opens[0].lang, "sub")

    def test_a_mirror_key_routes_to_the_provider_that_owns_it(self):
        press = FakeProvider("press", owns=("cno", "j5wq"))
        kotoplay = FakeProvider("kotoplay")
        registry = Registry([press, kotoplay])
        playlist = registry.open(
            Media("movie", 1), Variant("cno", "CNO", height=1080)
        )
        self.assertEqual(playlist.provider, "press")
        self.assertEqual(press.opens[0].source, "cno")
        self.assertEqual(kotoplay.opens, [])

    def test_a_providers_uri_mapping_reaches_the_proxy(self):
        press = cno.Press(
            cno_base="https://beta.cno.to", cno_media_base="https://cno.to"
        )
        self.assertEqual(
            press.normalize("https://beta.cno.to/api/v/one"),
            "https://cno.to/api/v/one",
        )
        self.assertEqual(
            press.normalize("https://beta.cno.to/screen/master"),
            "https://beta.cno.to/screen/master",
        )

    def test_an_unknown_pin_raises_no_source(self):
        registry = Registry([FakeProvider("cno")])
        with self.assertRaises(NoSource):
            registry.open(
                Media("movie", 1), Variant("nope", "Nope", height=1080)
            )

    def test_no_providers_raises_with_the_reason(self):
        registry = Registry([FakeProvider("cno", error=NoSource("blank image"))])
        with self.assertRaises(NoSource) as caught:
            registry.open(Media("movie", 1))
        self.assertIn("blank image", str(caught.exception))


class StubServer:
    def __init__(self, url, name="MegaPlay", tracks=()):
        self.url = url
        self.name = name
        self._tracks = list(tracks)

    def subtitles(self):
        return list(self._tracks)


class StubEpisode:
    def __init__(self, number, servers, tracks=()):
        self.number = number
        self._servers = servers
        self._tracks = list(tracks)

    def server(self, lang=None, name=None):
        if lang not in self._servers:
            raise StubCatalogError(f"no {lang} servers")
        return StubServer(self._servers[lang], tracks=self._tracks)


class StubShow:
    def __init__(self, slug, episode, subs=1, dubs=1):
        self.slug = slug
        self._episode = episode
        self.episodes = [episode]
        self._data = {"is_sub": subs, "is_dub": dubs}

    def get(self, key, default=None):
        return self._data.get(key, default)

    def episode(self, number):
        return self._episode


class StubCatalogError(Exception):
    pass


class StubCatalog:
    base = "https://kotoplay.to"

    def __init__(self, show):
        self._show = show
        self.resolved = []

    def show(self, slug):
        return self._show

    def resolve(self, url):
        self.resolved.append(url)
        return "https://cdn.example/master.m3u8"


class StubIndex:
    ready = True

    def __init__(self, slug="show-slug", episodes=12):
        self.entry = {"slug": slug, "title": "A Show", "episodes": episodes, "mal_id": 42}

    def lookup(self, kind, tmdb, season=None, wait=0):
        return self.entry

    def lookup_imdb(self, imdb, season=None, wait=0):
        return self.entry

    def stats(self):
        return {"ready": True}


SUBTITLE_TRACKS = [
    # the filename is not a reliable signal: the English track arrives as a hash
    {"url": "https://cdn/subtitles/c94416bbb318bd2baa7ac6c3ab7117b9.vtt", "label": "English"},
    {"url": "https://cdn/subtitles/spa-5.vtt", "label": "Spanish (- Espanol(Espana))"},
    {"url": "https://cdn/subtitles/ita-6.vtt", "label": "Italian (- Italiano)"},
]


class KotoPlayTests(unittest.TestCase):
    def build(self, subs=1, dubs=1):
        episode = StubEpisode(
            1,
            {"sub": "https://kotoplay.to/player/s", "dub": "https://kotoplay.to/player/d"},
            tracks=SUBTITLE_TRACKS,
        )
        show = StubShow("a-show", episode, subs=subs, dubs=dubs)
        catalog = StubCatalog(show)
        provider = KotoPlay(
            pathlib.Path(tempfile.mkdtemp()), base="https://kotoplay.to",
            catalog=catalog, log=lambda message: None,
        )
        provider._index = StubIndex()
        provider._text = (
            lambda url, referer="": MASTER if url.endswith("/master.m3u8") else MEDIA
        )
        return provider, catalog

    def test_each_audio_track_is_offered_with_its_own_quality(self):
        provider, _catalog = self.build()
        found = provider.variants(Media("series", 1, 1, 1))
        self.assertEqual({item.lang for item in found}, {"sub", "dub"})
        self.assertEqual({item.height for item in found}, {1080, 720})
        self.assertTrue(all(item.label == "KotoPlay" for item in found))
        # the runtime is no longer read, so no size is invented
        self.assertTrue(all(item.size == 0 for item in found))

    def test_a_movie_plays_its_only_episode(self):
        provider, catalog = self.build()
        found = provider.variants(Media("movie", 1))
        self.assertTrue(found)
        self.assertIn("https://kotoplay.to/player/d", catalog.resolved)

    def test_a_show_without_dubs_offers_only_subs(self):
        provider, _catalog = self.build(subs=1, dubs=0)
        found = provider.variants(Media("series", 1, 1, 1))
        self.assertEqual({item.lang for item in found}, {"sub"})

    def test_open_resolves_the_track_the_variant_names(self):
        provider, catalog = self.build()
        playlist = provider.open(
            Media("series", 1, 1, 1),
            Variant("kotoplay", "KotoPlay", height=1080, lang="sub"),
        )
        self.assertEqual(playlist.provider, "kotoplay")
        self.assertEqual(playlist.fields["lang"], "sub")
        self.assertIn("https://kotoplay.to/player/s", catalog.resolved)
        self.assertTrue(playlist.text.startswith("#EXTM3U"))

    def test_open_falls_back_to_the_other_track(self):
        provider, catalog = self.build(subs=1, dubs=0)
        playlist = provider.open(
            Media("series", 1, 1, 1),
            Variant("kotoplay", "KotoPlay", height=720, lang="dub"),
        )
        self.assertEqual(playlist.fields["lang"], "sub")

    def test_subtitles_name_the_source_own_tracks(self):
        provider, _catalog = self.build()
        found = provider.subtitles("tt0000001", 1, 1)
        self.assertEqual([item["lang"] for item in found], ["en", "es", "it"])
        self.assertEqual(
            found[0]["url"],
            "https://cdn/subtitles/c94416bbb318bd2baa7ac6c3ab7117b9.vtt",
        )
        self.assertEqual(found[0]["referer"], "https://kotoplay.to/")
        # the list is cached: asking again does not re-resolve the episode
        provider._tracks = lambda *args: self.fail("re-resolved")
        self.assertEqual(len(provider.subtitles("tt0000001", 1, 1)), 3)

    def test_stats_read_the_index_through_the_property(self):
        # reading the private attribute reported "never ready" and left the
        # build to the first play
        provider, _catalog = self.build()
        self.assertEqual(provider.stats()["index"], {"ready": True})

    def test_subtitles_for_an_unknown_show_are_empty(self):
        provider, _catalog = self.build()

        class Empty:
            def lookup_imdb(self, *args, **kwargs):
                return None

        provider._index = Empty()
        self.assertEqual(provider.subtitles("tt9999999", 1, 1), [])

    def test_an_episode_beyond_the_show_is_refused(self):
        provider, _catalog = self.build()
        provider._index = StubIndex(episodes=3)
        with self.assertRaises(NoSource):
            provider.variants(Media("series", 1, 1, 9))

    def test_a_show_the_source_does_not_have_is_refused(self):
        provider, _catalog = self.build()

        class Empty:
            ready = True

            def lookup(self, *args, **kwargs):
                return None

        provider._index = Empty()
        with self.assertRaises(NoSource):
            provider.variants(Media("movie", 999))


class PressTests(unittest.TestCase):
    """The CNO-specific details that stayed in the provider."""

    def build(self, **kwargs):
        return cno.Press(
            cno_base=kwargs.pop("cno_base", "https://beta.cno.to"),
            cno_media_base=kwargs.pop("cno_media_base", "https://cno.to"),
            **kwargs,
        )

    def test_rendition_uris_move_to_the_host_that_serves_them(self):
        press = self.build()
        self.assertEqual(
            press._cno_home("https://beta.cno.to/api/v/abc"),
            "https://cno.to/api/v/abc",
        )
        # anything else is passed through untouched
        self.assertEqual(
            press._cno_home("https://beta.cno.to/screen/master"),
            "https://beta.cno.to/screen/master",
        )

    def test_warming_mints_the_gate_once(self):
        press = self.build()
        minted = []
        press._mint_gate_token = lambda: (
            minted.append(1) or "1abcdef.abcdefghijkl.mnopqrstuvwxyz12"
        )
        press.warm()
        press.warm()
        self.assertEqual(len(minted), 1)
        self.assertTrue(press.gate_token)

    def test_forget_drops_the_cached_resolution_for_a_coordinate(self):
        press = self.build()
        press._choose_cache.set(("movie", 1, None, None, None), "master")
        press._choose_cache.set(("movie", 2, None, None, None), "other")
        self.assertEqual(press.forget("movie", 1), 1)
        self.assertIsNone(press._choose_cache.get(("movie", 1, None, None, None)))
        self.assertEqual(
            press._choose_cache.get(("movie", 2, None, None, None)), "other"
        )

    def test_a_text_fetch_honours_the_tokens_transport(self):
        press = self.build()
        calls = []
        press._curl_bytes = lambda url, referer="", byte_range="": (
            calls.append((url, referer)) or b"#EXTM3U\n"
        )
        press._text = lambda url: self.fail("the pool path was used")
        text = press.fetch_text(
            "https://cdn.example/init.png", "https://beta.cno.to/", "curl"
        )
        self.assertEqual(text, "#EXTM3U\n")
        self.assertEqual(
            calls, [("https://cdn.example/init.png", "https://beta.cno.to/")]
        )

    def test_a_text_fetch_without_a_transport_uses_the_pool(self):
        press = self.build()
        press._text = lambda url: ("#EXTM3U\n", url)
        self.assertEqual(
            press.fetch_text("https://cdn.example/master.m3u8", "", ""),
            "#EXTM3U\n",
        )

    def test_cno_urls_use_the_curl_transport(self):
        press = self.build()
        self.assertTrue(press.cno_transport("https://cno.to/api/v/x"))
        self.assertFalse(press.cno_transport("https://cdn.example/x"))

    def test_cno_hosts_get_cno_own_referer(self):
        press = self.build()
        self.assertEqual(press.referer_for("https://cno.to/api/v/x"), "https://cno.to/")
        self.assertNotEqual(press.referer_for("https://other/x"), "https://cno.to/")

    def test_wrapped_upstream_headers_are_learned_and_tokenised(self):
        press = self.build()
        blob = base64.urlsafe_b64encode(
            b"Origin=https://vidrock.to|Referer=https://vidrock.to/"
        ).decode().rstrip("=")
        url = (
            "https://s1.flixcdn.cyou/proxy?url=https://vercetti.org/seg/x"
            f"&data={blob}"
        )
        self.assertEqual(press._unwrap(url), "https://vercetti.org/seg/x")
        self.assertEqual(
            press.upstream_headers("https://vercetti.org/seg/x"),
            {"Origin": "https://vidrock.to", "Referer": "https://vidrock.to/"},
        )
        payload = press.token("https://vercetti.org/seg/x", "https://vidrock.to/", "")
        self.assertIn("h", payload)

    def test_the_mirrors_are_asked_while_cno_is_still_being_fetched(self):
        """A title both sources miss must not pay CNO's 404 and then the walk.

        The mirrors were started only after CNO's own master failed, so the
        total was the sum of the two waits (4.5 s measured, 3.2 s of it the
        mirror walk). CNO's fetch must now overlap it: the mirror lookup sets
        an event that the CNO fetch waits on, and it has to arrive in time.
        """
        press = self.build(sources="q7mv")
        mirror_started = threading.Event()
        overlapped = []

        def cno_text(url):
            overlapped.append(mirror_started.wait(2.0))
            raise cno.PressError("404 from cno")

        def mirror_json(url):
            mirror_started.set()
            raise cno.NoSource("no result")

        press.gate = lambda: "1abcdef.abcdefghijkl.mnopqrstuvwxyz12"
        press._text = cno_text
        press._json = mirror_json
        # _choose_once is what fetches CNO's own master; the mirror futures are
        # already in flight by then, which is what the event checks
        with self.assertRaises(cno.NoSource):
            press._choose_once("movie", 1, None, None, None, None)
        self.assertEqual(overlapped, [True])

    def test_hanging_mirrors_do_not_blow_the_variant_budget(self):
        """Dead mirrors must not hold CNO's answer past the client's 20 s wait.

        When every VidNest mirror times out, waiting for all of them took ~58 s,
        so Remux's GATEWAY_VARIANT_WAIT (20 s) expired with an empty list even
        for titles CNO itself had answered 404 for in milliseconds.
        """
        with mock.patch.object(cno.Press, "warm"):
            press = self.build(sources="q7mv")
        release = threading.Event()

        def stalled(*_args):
            release.wait(2)
            raise cno.NoSource("too late")

        press.gate = lambda: "1abcdef.abcdefghijkl.mnopqrstuvwxyz12"
        press.refresh_sources = lambda: ["q7mv"]
        press._text = lambda url: (_ for _ in ()).throw(cno.PressError("404 from cno"))
        press._from_source = stalled
        with mock.patch.object(cno, "MIRROR_WAIT", 0.1):
            started = time.monotonic()
            with self.assertRaises(cno.NoSource):
                press._choose_once("movie", 1, None, None, None, None)
            elapsed = time.monotonic() - started
        release.set()
        self.assertLess(elapsed, 1.0)

    def test_cno_tokens_carry_its_referer_and_transport(self):
        press = self.build()
        payload = press.token("https://cno.to/api/v/x", "https://vidnest.pro/", "curl")
        self.assertEqual(payload["r"], "https://beta.cno.to/")
        self.assertEqual(payload["x"], "curl")

    def variants_from(self, master, rendition):
        press = self.build()

        def choose(*args, **kwargs):
            return Playlist(
                provider="press", text=master, base="https://api/master",
                fields={"source": "cno"},
            )

        press.choose_stream = choose
        press._text = lambda url: (rendition, url)
        return press.variants(Media("movie", 1))

    def test_variants_read_a_master_into_renditions(self):
        master = (
            "#EXTM3U\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,'
            'CODECS="avc1.640028,mp4a.40.2"\n'
            "https://cdn/v/1080.m3u8\n"
            '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,'
            'CODECS="avc1.4d401f,mp4a.40.2"\n'
            "https://cdn/v/720.m3u8\n"
        )
        rendition = "#EXTM3U\n#EXTINF:60.0,\nsegment\n#EXT-X-ENDLIST\n"
        variants = self.variants_from(master, rendition)
        self.assertEqual([v.height for v in variants], [1080, 720])
        self.assertEqual([v.codec for v in variants], ["H.264", "H.264"])
        self.assertEqual([v.source for v in variants], ["cno", "cno"])
        self.assertEqual(variants[0].label, "CNO")
        self.assertEqual(variants[0].size, 0)

    def test_a_single_quality_playlist_is_offered_as_auto(self):
        rendition = "#EXTM3U\n#EXTINF:30.0,\nsegment\n#EXT-X-ENDLIST\n"
        variants = self.variants_from(rendition, rendition)
        self.assertEqual([v.height for v in variants], [0])
        self.assertEqual(variants[0].label, "CNO")
        self.assertEqual(variants[0].size, 0)

    def test_disabled_cno_is_simply_absent(self):
        press = self.build(cno_base="", cno_media_base="")
        self.assertFalse(press.cno_transport("https://cno.to/x"))
        self.assertEqual(press.stats()["cno_gate"], False)
        self.assertEqual(press.token("https://cno.to/x", "r", ""), {})

    def test_one_resolution_serves_the_variant_list_and_the_play(self):
        press = self.build()
        calls = []

        def choose_once(*args, **kwargs):
            calls.append(args)
            return Playlist(
                provider="press", text=MASTER, base="https://api/master",
                fields={"source": "cno"},
            )

        press._choose_once = choose_once
        first = press.choose_stream("movie", 1)
        second = press.choose_stream("movie", 1)
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1)
        self.assertEqual(first.fields["source"], "cno")

    def test_a_miss_is_remembered_for_its_shorter_ttl(self):
        press = self.build()
        calls = []

        def fail(*args, **kwargs):
            calls.append(args)
            raise NoSource("nothing here")

        press._choose_once = fail
        for _ in range(3):
            with self.assertRaises(NoSource):
                press.choose_stream("movie", 1)
        self.assertEqual(len(calls), 1)


class KotoIndexTests(unittest.TestCase):
    """The mapping the KotoPlay source depends on, without any network."""

    def build(self):
        import json

        import koto_index

        tmp = pathlib.Path(tempfile.mkdtemp())
        lists = tmp / "lists.json"
        lists.write_text(json.dumps([
            {"mal_id": 23273, "themoviedb_id": {"tv": 61663},
             "season": {"tmdb": 1}, "imdb_id": ["tt2098220"]},
            {"mal_id": 25777, "themoviedb_id": {"tv": 1429},
             "season": {"tmdb": 2}, "imdb_id": ["tt22248376"]},
            {"mal_id": 999, "themoviedb_id": {"movie": 1234},
             "imdb_id": ["tt9999999"]},
            # a film carries its own id and the TV cut as a list
            {"mal_id": 32281, "themoviedb_id": {"movie": [372058]},
             "imdb_id": ["tt5311514"]},
        ]))
        data = tmp / "data"
        (data / "koto").mkdir(parents=True)
        koto_index._write_cache(data / "koto" / "shows.json", {
            "23273": {"slug": "ylia", "title": "Your Lie in April", "episodes": 22},
            "25777": {"slug": "aot2", "title": "Attack on Titan S2", "episodes": 12},
            "999": {"slug": "the-movie", "title": "The Movie", "episodes": 1},
            "32281": {"slug": "your-name", "title": "Your Name", "episodes": 1},
        })
        index = koto_index.Index(
            None, data, lists_url=lists.as_uri(), log=lambda message: None
        )
        index.refresh()
        return index

    def test_a_tmdb_season_maps_to_its_mal_id(self):
        index = self.build()
        self.assertEqual(index.lookup("tv", 61663, 1, wait=1)["slug"], "ylia")
        self.assertEqual(index.lookup("tv", 1429, 2, wait=1)["slug"], "aot2")

    def test_a_movie_maps_by_tmdb_id(self):
        index = self.build()
        self.assertEqual(index.lookup("movie", 1234, wait=1)["slug"], "the-movie")

    def test_a_season_the_dataset_does_not_carry_is_absent(self):
        index = self.build()
        self.assertIsNone(index.lookup("tv", 61663, 2, wait=1))
        self.assertIsNone(index.lookup("movie", 999999, wait=1))

    def test_an_imdb_id_maps_to_the_show_and_its_season(self):
        index = self.build()
        found = index.lookup_imdb("tt2098220", 1, wait=1)
        self.assertEqual(found["slug"], "ylia")
        self.assertEqual(found["kind"], "tv")
        self.assertIsNone(index.lookup_imdb("tt2098220", 2, wait=1))
        self.assertIsNone(index.lookup_imdb("tt0000000", 1, wait=1))

    def test_a_film_carried_as_a_list_of_ids_resolves(self):
        index = self.build()
        self.assertEqual(index.lookup("movie", 372058, wait=1)["slug"], "your-name")
        self.assertEqual(index.lookup_imdb("tt5311514", wait=1)["slug"], "your-name")

    def test_an_id_asked_for_without_a_season_still_answers(self):
        # a player asks about a film with the id alone, and the dataset may
        # only carry it under a season
        index = self.build()
        self.assertEqual(index.lookup_imdb("tt22248376", wait=1)["slug"], "aot2")
        self.assertEqual(index.lookup_imdb("tt9999999", wait=1)["slug"], "the-movie")


LE_PAGE = (
    '<script>\n'
    '  const streamUrl = "/playlist-linode/movie/27205/master.m3u8?token=t";\n'
    '</script>\n'
)
LE_MASTER = (
    "#EXTM3U\n#EXT-X-VERSION:4\n"
    '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="English",DEFAULT=YES,URI="audio_0.m3u8?token=t"\n'
    '#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080,AUDIO="audio"\n'
    "video_1080p.m3u8?token=t\n"
)
LE_RENDITION = "#EXTM3U\n" + "#EXTINF:10.0,\nseg.m4s\n" * 10 + "#EXT-X-ENDLIST\n"
SEGMENT = b"\x00\x00\x00\x18styp" + b"\x00" * 64


def le_wrapped(payload: bytes) -> bytes:
    """The wrapper the CDN serves: a real PNG header, then XORed media."""
    idat = struct.pack(">I", 4) + b"IDAT" + b"abcd" + b"\x00" * 4
    iend = struct.pack(">I", 0) + b"IEND" + b"\x00" * 4
    return b"\x89PNG\r\n\x1a\n" + idat + iend + bytes(b ^ 0xA5 for b in payload)


class UnwrapTests(unittest.TestCase):
    def test_the_png_wrapper_is_walked_to_iend_and_the_payload_descrambled(self):
        self.assertEqual(unwrap(le_wrapped(SEGMENT)), SEGMENT)

    def test_bytes_that_are_not_wrapped_are_left_alone(self):
        self.assertEqual(unwrap(SEGMENT), SEGMENT)


class LeMovieTests(unittest.TestCase):
    """LE-Embed: a signed master from the page, wrapped fragments."""

    def provider(self, page=LE_PAGE, master=LE_MASTER, rendition=LE_RENDITION):
        bolt = LeMovie()
        self.calls = []

        def read(url, referer, byte_range=""):
            self.calls.append(url)
            if url.endswith("/embed/movie/27205"):
                return page.encode()
            if "master.m3u8" in url:
                return master.encode()
            if "video_1080p" in url:
                return rendition.encode()
            return le_wrapped(SEGMENT)

        bolt._read = read
        return bolt

    def test_the_page_names_a_signed_master_and_it_is_offered_as_one_rung(self):
        bolt = self.provider()
        found = bolt.variants(Media("movie", 27205))
        self.assertEqual([item.height for item in found], [1080])
        self.assertEqual(found[0].source, "lemovie")
        self.assertEqual(found[0].size, 0)
        playlist = bolt.open(Media("movie", 27205), found[0])
        self.assertEqual(
            playlist.base,
            "https://embed.lemovie.site/playlist-linode/movie/27205/"
            "master.m3u8?token=t",
        )
        # the CDN answers 403 without the embed page as Referer
        self.assertEqual(
            playlist.referer,
            "https://embed.lemovie.site/embed/movie/27205",
        )

    def test_a_page_with_no_player_is_a_miss(self):
        bolt = self.provider(page="<html>no player here</html>")
        with self.assertRaises(NoSource):
            bolt.variants(Media("movie", 27205))

    def test_a_fragment_is_unwrapped_before_it_leaves(self):
        bolt = self.provider()
        body = bolt.fetch("https://segments.lemovie.site/m/abc", "", "")
        self.assertEqual(body, SEGMENT)

    def test_forget_drops_the_cached_master(self):
        bolt = self.provider()
        bolt.variants(Media("movie", 27205))
        self.assertEqual(bolt.forget("movie", 27205), 1)
        bolt.variants(Media("movie", 27205))
        self.assertEqual(
            len([url for url in self.calls if url.endswith("/embed/movie/27205")]),
            2,
        )


class EntryPointTests(unittest.TestCase):
    """The image's three entry points must import cleanly: a missing name is
    a crash loop on the host, not a failing request."""

    def test_every_service_module_imports(self):
        import anime_library
        import stream_gateway

        self.assertTrue(issubclass(anime_library.CachingCatalog, koto.Catalog))
        self.assertTrue(callable(stream_gateway.main))


class MovyTests(unittest.TestCase):
    """Movy's encrypted API: the seed, the cipher, and the master behind it."""

    SEED = "seed.for.the.test"
    TMDB = 27205
    LISTING = {
        "sources": [
            {"quality": "1080p", "url": "https://cdn.example/vd/id/index-s1080p.m3u8?s=1"},
            {"quality": "480p", "url": "https://cdn.example/vd/id/index-s480p.m3u8?s=1"},
        ],
        "playlist": "https://cdn.example/vd/id/master.m3u8?s=1",
        "subtitles": [{"lang": "eng", "url": "https://cdn.example/vd/id/subs/eng.vtt"}],
    }

    def seal(self, document, seed=SEED, media_id=TMDB):
        """The body the API would answer: `mvm1` + JSON, XORed with the key."""
        body = b"mvm1" + json.dumps(document).encode("utf-8")
        key = movy._keystream(seed, media_id, len(body))
        raw = bytes(byte ^ part for byte, part in zip(body, key))
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def provider(self, document=None):
        bolt = movy.Movy()
        listing = self.LISTING if document is None else document

        def read(url, byte_range=""):
            if "/seed?" in url:
                return json.dumps({"seed": self.SEED, "ttlMs": 30000}).encode()
            if "/sources?" in url:
                return self.seal(listing).encode()
            if url == listing.get("playlist"):
                return MOVY_MASTER.encode()
            return MEDIA.encode()

        bolt._read = read
        return bolt

    def test_the_keystream_matches_the_players_own_decoder(self):
        """Recorded from the site's `STREAMCRYPTO` under node: a port that
        drifts from the shared state deciphers nothing, silently."""
        stream = movy._keystream("seed.for.the.test", 27205, 24)
        words = [int.from_bytes(stream[i:i + 4], "little") for i in range(0, 24, 4)]
        self.assertEqual(
            words,
            [0x803E467B, 0xFE4BF095, 0x3EEA823D, 0x49B98EB5, 0x68D22286, 0x53D443F8],
        )

    def test_a_payload_is_only_read_with_the_seed_it_belonged_to(self):
        blob = self.seal({"sources": []})
        self.assertEqual(movy.decode(self.SEED, self.TMDB, blob), {"sources": []})
        # the media id is half the key: the same blob under another id is not it
        with self.assertRaises(providers.ProviderError):
            movy.decode(self.SEED, 1396, blob)
        with self.assertRaises(providers.ProviderError):
            movy.decode(self.SEED, self.TMDB, "not-base64-at-all!!")

    def test_a_listing_lists_the_masters_rungs(self):
        bolt = self.provider()
        found = bolt.variants(Media("movie", self.TMDB))
        self.assertEqual([item.height for item in found], [1080, 480])
        self.assertEqual(found[0].source, "movy")
        self.assertEqual(found[0].codec, "H.264")
        # 6.15 Mbps over the 12 s the rendition lists, in bytes
        self.assertEqual(found[0].size, 0)
        playlist = bolt.open(Media("movie", self.TMDB), found[0])
        self.assertEqual(playlist.base, "https://cdn.example/vd/id/master.m3u8?s=1")
        # the CDN wants the catalogue as Referer, and every token carries it
        self.assertEqual(playlist.referer, "https://www.movy.sx/")
        self.assertEqual(playlist.height, 1080)

    def test_an_episode_is_asked_by_season_and_episode_number(self):
        bolt = movy.Movy()
        movie = bolt._query(Media("movie", 27205))
        self.assertEqual(movie, {"mediaType": "movie", "tmdbId": "27205"})
        episode = bolt._query(Media("series", 1396, season=5, episode=14))
        self.assertEqual(
            episode,
            {"mediaType": "tv", "tmdbId": "1396", "seasonId": "5", "episodeId": "14"},
        )

    def test_a_listing_with_no_playlist_is_made_into_a_master(self):
        bolt = self.provider(
            {
                "sources": [
                    {"quality": "720p", "url": "https://cdn.example/vd/id/index-s720p.m3u8"},
                ]
            }
        )
        found = bolt.variants(Media("movie", self.TMDB))
        self.assertEqual([item.height for item in found], [720])
        self.assertEqual(found[0].bandwidth, 0)

    def test_forget_drops_the_cached_master(self):
        bolt = self.provider()
        bolt.variants(Media("movie", self.TMDB))
        self.assertEqual(bolt.forget("movie", self.TMDB), 1)
        self.assertEqual(bolt.forget("movie", self.TMDB), 0)


class LibraryTests(unittest.TestCase):
    def build(self, variants=(), provider=None):
        provider = provider or FakeProvider(
            "kotoplay",
            variants or [Variant("kotoplay", "KotoPlay", height=1080, bandwidth=6_000_000, lang="dub")],
        )
        registry = Registry([provider])
        data_dir = pathlib.Path(tempfile.mkdtemp())
        writer = library.LibraryWriter(
            data_dir / "media", "https://scraper.example/pat", data_dir / "state.json"
        )
        app = library.App(registry, writer, data_dir, max_height=0)
        # the IMDb-to-TMDB mapping is a network lookup; seed it so the tests
        # that reach `subtitles()` stay offline
        app._imdb_cache.set(("tt0000001", "series"), 999)
        app._imdb_cache.set(("tt0000001", "movie"), 999)
        return app, provider, writer

    def test_manifest_is_rewritten_and_tokens_name_their_provider(self):
        app, _provider, _writer = self.build()
        text = app.manifest("series", 1, season=1, episode=1)
        self.assertIn("#EXT-X-STREAM-INF", text)
        uri_line = next(line for line in text.splitlines() if line.startswith("https://"))
        token = uri_line.rsplit("/p/", 1)[1]
        for suffix in (".m3u8", ".ts", ".m4s", ".mp4", ".vtt", ".key"):
            if token.endswith(suffix):
                token = token[: -len(suffix)]
                break
        payload = app.signer.loads(token)
        self.assertEqual(payload["p"], "kotoplay")
        self.assertEqual(payload["u"], "https://cdn/v/cropped.m3u8")
        self.assertIn("r", payload)

    def test_a_rendition_playlist_is_fetched_once_and_reused(self):
        # LE-Embed's media playlist is 1.28 MB and takes ~0.9 s; the probe and
        # the player ask for the same rendition seconds apart, so the second
        # answer must come from memory (measured 2026-12-05)
        app, provider, _writer = self.build()
        first, is_playlist = app.rendition_body(
            "https://cdn/v/1.m3u8", "https://play/", "kotoplay"
        )
        second, _again = app.rendition_body(
            "https://cdn/v/1.m3u8", "https://play/", "kotoplay"
        )
        self.assertTrue(is_playlist)
        self.assertEqual(provider.fetched, 1)
        self.assertEqual(first, second)
        self.assertIn("/p/", first.decode())

    def test_the_full_body_range_is_treated_as_no_range(self):
        # ffmpeg sends `bytes=0-` on every request; a prefetched segment is only
        # served to a request without one, so the two had never met
        self.assertTrue(library.OPEN_RANGE_RE.match("bytes=0-"))
        self.assertTrue(library.OPEN_RANGE_RE.match("bytes=0- "))
        self.assertFalse(library.OPEN_RANGE_RE.match("bytes=1024-"))
        self.assertFalse(library.OPEN_RANGE_RE.match("bytes=0-1023"))

    def test_a_caption_file_is_passed_through_unrewritten(self):
        app, provider, _writer = self.build()
        provider._text = "WEBVTT\n\n00:00.000 --> 00:01.000\nhi\n"
        body, is_playlist = app.rendition_body(
            "https://cdn/v/subs.vtt", "https://play/", "kotoplay",
            subtitle=True,
        )
        self.assertFalse(is_playlist)
        self.assertEqual(body.decode(), provider._text)

    def test_a_subtitle_rendition_keeps_vtt_segments(self):
        app, _provider, _writer = self.build()
        playlist = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:0\n#EXTINF:6.0,\nsub.vtt\n"
            "#EXT-X-ENDLIST\n"
        )
        text = app.rewrite_manifest(
            playlist, "https://cdn/v/subs.m3u8", "https://play/",
            "kotoplay", subtitle=True,
        )
        segments = [line for line in text.splitlines() if line and not line.startswith("#")]
        self.assertEqual(len(segments), 1)
        # WEBVTT behind a `.ts` name is a hard ffmpeg error, not a warning:
        # it failed LE-Embed's whole master and cost every probe ~12 s
        self.assertTrue(segments[0].endswith(".vtt"), segments[0])
        # media renditions keep the extension ffmpeg needs
        text = app.rewrite_manifest(
            MEDIA, "https://cdn/v/1.m3u8", "https://play/", "kotoplay",
        )
        self.assertTrue(
            all(line.endswith(".ts") for line in text.splitlines()
                if line and not line.startswith("#"))
        )

    def test_a_pinned_height_hands_back_one_rendition(self):
        app, provider, _writer = self.build()
        text = app.manifest(
            "series", 1, season=1, episode=1, only_source="kotoplay",
            pin_height=720, lang="dub",
        )
        # the pinned master holds one rendition, and its token names the 720 rung
        self.assertEqual(text.count("#EXT-X-STREAM-INF"), 1)
        token = text.split("/p/", 1)[1].split("\n", 1)[0]
        payload = app.signer.loads(token[: -len(".m3u8")])
        self.assertEqual(payload["u"], "https://cdn/v/true720.m3u8")
        self.assertEqual(provider.opens[0].lang, "dub")
        self.assertEqual(provider.opens[0].height, 720)

    def test_variants_are_dicts_a_client_can_read(self):
        app, _provider, _writer = self.build(
            [Variant("kotoplay", "KotoPlay", height=1080, width=1920,
                     bandwidth=6_000_000, codec="H.264", level=40,
                     size=4_000_000_000, lang="sub")]
        )
        found = app.variants("series", 1, 1, 1)
        self.assertEqual(found[0]["lang"], "sub")
        self.assertEqual(found[0]["codec"], "H.264")
        self.assertEqual(found[0]["source"], "kotoplay")

    def test_a_transient_failure_is_not_cached(self):
        provider = FakeProvider(
            "kotoplay",
            error=providers.ProviderError("HTTP 429", transient=True),
        )
        app, provider, _writer = self.build(provider=provider)
        self.assertEqual(app.variants("series", 1, 1, 1), [])
        # A rate limit is not this title's answer, so the next request asks
        # again instead of serving the short list until the TTL ends.
        provider._error = None
        provider._variants = [
            Variant("kotoplay", "KotoPlay", height=1080, lang="dub")
        ]
        found = app.variants("series", 1, 1, 1)
        self.assertEqual([variant["lang"] for variant in found], ["dub"])

    def test_a_missing_show_is_still_cached(self):
        provider = FakeProvider("kotoplay", error=NoSource("no show"))
        app, provider, _writer = self.build(provider=provider)
        self.assertEqual(app.variants("series", 1, 1, 1), [])
        # The source simply has no show for the coordinate, which does not
        # change within the TTL: that answer is worth keeping.
        provider._error = None
        provider._variants = [
            Variant("kotoplay", "KotoPlay", height=1080, lang="dub")
        ]
        self.assertEqual(app.variants("series", 1, 1, 1), [])

    def test_variants_are_cached(self):
        app, provider, _writer = self.build()
        app.variants("series", 1, 1, 1)
        app.variants("series", 1, 1, 1)
        self.assertEqual(len(provider.opens), 0)  # variants() asks variants(), not open()

    def test_config_reports_every_provider(self):
        app, _provider, _writer = self.build()
        config = app.config()
        self.assertEqual(config["sources"], ["kotoplay"])
        self.assertIn("prefetch", config)
        self.assertIn("providers", config)

    def test_source_subtitles_are_proxied_and_signed(self):
        app, _provider, _writer = self.build(
            provider=FakeProvider(
                "kotoplay",
                subtitles=[
                    {"lang": "eng", "label": "English",
                     "url": "https://cdn/en.vtt", "referer": "https://play/"}
                ],
            )
        )
        found = app.subtitles("tt0000001", 1, 1)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["lang"], "eng")
        self.assertEqual(found[0]["label"], "English")
        # a player lists the source's name in its subtitle picker, which is the
        # only way to tell two sources' English entries apart
        self.assertEqual(found[0]["source"], "KOTOPLAY")
        self.assertTrue(found[0]["url"].startswith("https://scraper.example/pat/p/"))
        token = found[0]["url"].split("/p/", 1)[1][: -len(".vtt")]
        payload = app.signer.loads(token)
        self.assertEqual(payload["u"], "https://cdn/en.vtt")
        self.assertEqual(payload["p"], "kotoplay")
        self.assertEqual(payload["r"], "https://play/")

    def test_a_track_cut_for_another_encode_is_listed_last(self):
        data_dir = pathlib.Path(tempfile.mkdtemp())
        writer = library.LibraryWriter(
            data_dir / "media", "https://scraper.example/pat", data_dir / "state.json"
        )
        registry = Registry([
            FakeProvider("press", subtitles=[
                {"lang": "en", "label": "English", "url": "https://cdn/press.srt",
                 "referer": "", "prefer": False},
            ]),
            FakeProvider("lemovie", subtitles=[
                {"lang": "en", "label": "English  [CC]", "url": "https://cdn/cc.m3u8",
                 "referer": ""},
            ]),
        ])
        app = library.App(registry, writer, data_dir, max_height=0)
        app._imdb_cache.set(("tt0000001", "movie"), 999)
        found = app.subtitles("tt0000001")
        self.assertEqual([track["label"] for track in found], ["English  [CC]", "English"])

    def test_tokens_carry_the_coordinate_they_were_resolved_for(self):
        app, _provider, _writer = self.build()
        text = app.manifest("tv", 1, season=2, episode=3)
        token = next(
            line for line in text.splitlines() if line.startswith("https://")
        ).rsplit("/p/", 1)[1]
        for suffix in (".m3u8", ".ts", ".m4s", ".mp4", ".vtt", ".key"):
            if token.endswith(suffix):
                token = token[: -len(suffix)]
                break
        self.assertEqual(app.signer.loads(token)["k"], ["tv", 1, 2, 3])

    def test_forget_drops_the_resolution_for_a_coordinate(self):
        app, provider, _writer = self.build()
        app.manifest("tv", 1, season=1, episode=1)
        app.manifest("tv", 1, season=1, episode=1)
        self.assertEqual(len(provider.opens), 1)  # the second answer was cached
        self.assertEqual(app.forget(["tv", 1, 1, 1]), 1)
        app.manifest("tv", 1, season=1, episode=1)
        self.assertEqual(len(provider.opens), 2)

    def test_a_placeholder_is_recognised_and_other_bytes_are_not(self):
        self.assertTrue(
            providers.looks_like_placeholder(b"\x89PNG\r\n\x1a\n" + b"\0" * 32)
        )
        self.assertTrue(providers.looks_like_placeholder(b"GIF89a" + b"\0" * 32))
        self.assertTrue(providers.looks_like_placeholder(b"  <!DOCTYPE html>"))
        self.assertFalse(providers.looks_like_placeholder(b"G" + b"\0" * 32))
        self.assertFalse(providers.looks_like_placeholder(b""))

    def test_a_missing_rendition_is_a_404_not_a_crash(self):
        app, _provider, _writer = self.build(
            provider=FakeProvider("kotoplay", error=NoSource("no show"))
        )
        with self.assertRaises(NoSource):
            app.manifest("series", 1, season=1, episode=1)


if __name__ == "__main__":
    unittest.main(verbosity=2)


VS_SRC = json.dumps({"src": "https://player.example/embed/movie/27205?vs=x"}).encode()
VS_LANDING = (
    b'<html><script>window.CFG = '
    b'{"playerUrl": "/embed/player/movie/27205?vs=x"};</script></html>'
)
VS_PLAYER = (
    b'<html><script>window.CONFIG = '
    b'{"apiToken": "apitok", "rateLimited": false};</script></html>'
)
VS_PLAYER_GATED = (
    b'<html><script>window.CONFIG = '
    b'{"apiToken": null, "castGate": true};</script></html>'
)
VS_PLAYER_PAGE = "https://player.example/embed/player/movie/27205?vs=x"
VS_TTL_TOKEN = "tok.jwt.value"
VS_MASTER = (
    "#EXTM3U\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x800,CODECS="avc1.640028,mp4a.40.2"\n'
    "/pl/P/1080\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x534,CODECS="avc1.64001f,mp4a.40.2"\n'
    "/pl/P/720\n"
)
VS_RENDITION = "#EXTM3U\n" + "#EXTINF:10.0,\n/content/x/page-0.html\n" * 6 + "#EXT-X-ENDLIST\n"
VS_LISTING = (
    b'{"status_code":"200","data":{"stream_urls":"ZW5j"},'
    b'"vs":{"w":1,"wasm_url":"https://data.vidsrc.sh/wasm.php?w=1"}}'
)


class VidSrcTests(unittest.TestCase):
    """vidsrc.sh: a walked player, a WASM decryptor, a stamped playlist."""

    def provider(self, listing=VS_LISTING, player=VS_PLAYER, decrypt=None,
                 urls=("https://cdn.example/pl/P",)):
        source = VidSrc()
        self.calls = []

        def read(url, referer, byte_range=""):
            self.calls.append((url, referer))
            if "vs_src.php" in url:
                return VS_SRC
            if "/embed/player/" in url:
                return player
            if "/embed/movie/" in url:
                return VS_LANDING
            if "api.php" in url:
                return listing
            if "generate.php" in url:
                return VS_TTL_TOKEN.encode()
            if "wasm.php" in url:
                return b"wasm-bytes"
            if "/pl/P/1080" in url:
                return VS_RENDITION.encode()
            if "/content/" in url:
                return VS_RENDITION.encode()
            if "/pl/P" in url:
                return VS_MASTER.encode()
            raise AssertionError(f"unexpected fetch: {url}")

        source._read = read
        source._decode = decrypt or (lambda blob, vs: list(urls))
        return source

    def urls(self):
        return [url for url, _referer in self.calls]

    def test_the_master_is_listed_as_its_own_ladder(self):
        source = self.provider()
        found = source.variants(Media("movie", 27205))
        self.assertEqual([item.height for item in found], [1080, 720])
        self.assertEqual({item.source for item in found}, {"vidsrc"})
        self.assertEqual(found[0].codec, "H.264")
        # 5 Mbps over the 60 s the rendition lists, in bytes
        self.assertEqual(found[0].size, 0)

    def test_the_coordinate_travels_in_both_requests(self):
        self.assertIn("type=movie&id=27205", VidSrc()._src_url(Media("movie", 27205)))
        tv = VidSrc()._src_url(Media("series", 1396, 1, 1))
        self.assertIn("type=tv", tv)
        self.assertIn("id=1396/1/1", tv)
        source = self.provider()
        source.variants(Media("movie", 27205))
        self.assertEqual(self.calls[0][1], "https://vidsrc.sh/")
        api = next(url for url in self.urls() if "api.php" in url)
        self.assertIn("tmdb=27205", api)
        self.assertIn("api_token=apitok", api)

    def test_the_stream_host_wants_the_player_page_as_referer(self):
        source = self.provider()
        source.variants(Media("movie", 27205))
        master = next(
            referer for url, referer in self.calls
            if url.startswith("https://cdn.example/pl/P?")
        )
        self.assertEqual(master, VS_PLAYER_PAGE)

    def test_a_gated_player_is_a_clean_miss(self):
        source = self.provider(player=VS_PLAYER_GATED)
        with self.assertRaises(NoSource):
            source.variants(Media("movie", 27205))

    def test_the_encrypted_listing_is_handed_to_the_decryptor(self):
        seen = {}

        def decrypt(blob, vs):
            seen["blob"] = blob
            seen["vs"] = vs
            return ["https://cdn.example/pl/P"]

        source = self.provider(decrypt=decrypt)
        source.variants(Media("movie", 27205))
        self.assertEqual(seen["blob"], "ZW5j")
        self.assertEqual(seen["vs"]["w"], 1)

    def test_the_decryptor_is_read_once_per_module(self):
        source = VidSrc()
        reads = []

        def read(url, referer, byte_range=""):
            reads.append(url)
            return b"wasm-bytes"

        source._read = read
        result = type("R", (), {"returncode": 0, "stdout": b"", "stderr": b""})()
        module = {"w": 7,
                  "wasm_url": "https://data.vidsrc.sh/wasm.php?w=7&_=1"}
        with mock.patch("providers.vidsrc.shutil.which", return_value="/bin/node"), \
                mock.patch("providers.vidsrc.subprocess.run", return_value=result):
            source._decode("ZW5j", module)
            source._decode("ZW5j", module)
        self.assertEqual(len(reads), 1)

    def test_a_live_stream_token_is_reused_across_titles(self):
        source = self.provider()
        source.variants(Media("movie", 1))
        source.variants(Media("movie", 2))
        mints = [url for url in self.urls() if "generate.php" in url]
        self.assertEqual(len(mints), 1)

    def test_one_token_is_minted_per_stream_host(self):
        source = self.provider(
            urls=("https://cdn.example/pl/P", "https://cdn.example/pl/Q")
        )
        source.variants(Media("movie", 27205))
        mints = [url for url in self.urls() if "generate.php" in url]
        self.assertEqual(len(mints), 1)
        self.assertIn("api_token=apitok", mints[0])

    def test_a_segment_fetch_is_stamped_with_the_token(self):
        source = self.provider()
        source.variants(Media("movie", 27205))
        source.fetch("https://cdn.example/content/x/page-0.html", VS_PLAYER_PAGE, "")
        self.assertEqual(
            self.urls()[-1],
            "https://cdn.example/content/x/page-0.html?token=" + VS_TTL_TOKEN,
        )

    def test_a_lapsed_token_is_minted_again(self):
        source = self.provider()
        source.variants(Media("movie", 27205))
        original = source._read
        attempts = {"n": 0}

        def read(url, referer, byte_range=""):
            if "/content/" in url:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    error = NoSource("HTTP 403 for " + url)
                    error.status = 403
                    raise error
            return original(url, referer, byte_range)

        source._read = read
        body = source.fetch("https://cdn.example/content/x/page-0.html", VS_PLAYER_PAGE, "")
        self.assertEqual(body, VS_RENDITION.encode())
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(len([url for url in self.urls() if "generate.php" in url]), 2)

    def test_one_resolution_serves_the_list_and_the_play(self):
        source = self.provider()
        source.variants(Media("movie", 1))
        source.open(Media("movie", 1), None)
        self.assertEqual(len([url for url in self.urls() if "api.php" in url]), 1)


class UpstreamRetryTest(unittest.TestCase):
    """A dropped upstream connection is retried with a backoff.

    KotoPlay's CDN intermittently closes a playlist request without an answer
    (`RemoteDisconnected`); one such moment must not fail the whole play.
    A timeout is retried once only, so a dead host cannot hold the request
    for a multiple of the timeout.
    """

    class _FlakyConn:
        def __init__(self, state, failures, error):
            self.state = state
            self.failures = failures
            self.error = error

        def request(self, method, target, headers=None):
            self.state["n"] += 1

        def getresponse(self):
            if self.state["n"] <= self.failures:
                raise self.error()
            return "response"

        def close(self):
            pass

    def _pool(self, failures, error):
        pool = providers.UpstreamPool()
        state = {"n": 0}
        pool._connect = lambda parts, timeout: self._FlakyConn(
            state, failures, error
        )
        return pool, state

    def test_a_dropped_connection_is_retried_twice_with_backoff(self):
        import http.client

        pool, state = self._pool(2, http.client.RemoteDisconnected)
        with mock.patch.object(providers.time, "sleep") as sleep:
            _key, _conn, response = pool._request(
                providers.urlsplit("https://cdn.example/x.m3u8"), {}, 5
            )
        self.assertEqual(response, "response")
        self.assertEqual(state["n"], 3)
        self.assertEqual(
            [call.args[0] for call in sleep.call_args_list], [0.25, 0.5]
        )

    def test_a_timeout_is_retried_once(self):
        pool, state = self._pool(5, TimeoutError)
        with mock.patch.object(providers.time, "sleep"):
            with self.assertRaises(TimeoutError):
                pool._request(
                    providers.urlsplit("https://cdn.example/x.m3u8"), {}, 5
                )
        self.assertEqual(state["n"], 2)


class UpstreamBodyCapTest(unittest.TestCase):
    """A segment URL that answers with a whole file must not be buffered.

    The library prefetches segments through UpstreamPool.fetch, and reading the
    body whole is what put a python3 at 15-18 GB and OOM-killed the host on
    2026-12-04. The cap has to return a normal body intact and refuse a body
    that keeps coming.
    """

    class _Response:
        status = 200
        will_close = True
        headers = {}

        def __init__(self, size):
            self.left = size

        def read(self, amount=-1):
            if amount is None or amount < 0:
                amount = self.left
            # short reads, the way a socket-backed response arrives
            chunk = min(amount, self.left, 4096)
            self.left -= chunk
            return b"x" * chunk

        def close(self):
            pass

    class _Conn:
        def close(self):
            pass

    def _pool(self, size):
        pool = providers.UpstreamPool()
        response = self._Response(size)
        pool._request = lambda parts, headers, timeout: ("key", self._Conn(), response)
        return pool

    def test_a_body_under_the_cap_is_returned_whole(self):
        pool = self._pool(10_000)
        with mock.patch.object(providers, "MAX_BODY_BYTES", 65536):
            status, _headers, body, _url = pool.fetch(
                "https://cdn.example/s.ts", {}, 5
            )
        self.assertEqual(status, 200)
        self.assertEqual(body, b"x" * 10_000)

    def test_a_body_over_the_cap_is_refused(self):
        pool = self._pool(1_000_000)
        with mock.patch.object(providers, "MAX_BODY_BYTES", 65536):
            with self.assertRaises(providers.ProviderError):
                pool.fetch("https://cdn.example/s.ts", {}, 5)
