"""The 429 path of the pengu.uk proxy.

pengu.uk's /play/ relay throttles a burst of master fetches, and a probe chain
that gets 429 for every source fails PlaybackInfo outright. The proxy retries a
throttled master, then serves the copy it already cached, and never relays the
429 to ffprobe. These tests drive the real Handler over a socket, with the
upstream fetch replaced.
"""

import email.message
import http.client
import io
import json
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError

import catalog

VARIANT = b"#EXTM3U\n#EXTINF:6.0,\nseg.mp4\n"
MASTER = b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1920x1080\nv1080.m3u8\n"
PLAY = "https://pengu.uk/play/token"


class Reply:
    def __init__(self, body, content_type):
        self.status = 200
        self.body = body
        self.headers = email.message.Message()
        self.headers["Content-Type"] = content_type

    def read(self, size=None):
        return self.body if size is None else self.body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def close(self):
        pass


def throttled(url=PLAY):
    return HTTPError(
        url, 429, "Too Many Requests", email.message.Message(), io.BytesIO(b"{}")
    )


class Proxy429Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = catalog.AddonServer(
            ("127.0.0.1", 0),
            catalog.Addon(
                "http://catalog:8791/penguplay/media",
                penguplay_base="https://pengu.uk/api/auth",
                penguplay_origin="https://pengu.uk",
            ),
        )
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        catalog._PLAYLISTS.clear()
        catalog._STREAM_LISTS.clear()
        self.delay = mock.patch.object(catalog, "PLAYLIST_RETRY_DELAY", 0)
        self.delay.start()

    def tearDown(self):
        self.delay.stop()

    def get(self, path, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        connection.request("GET", path, headers=headers or {})
        response = connection.getresponse()
        body = response.read()
        connection.close()
        return response.status, body

    def test_a_throttled_master_is_retried_and_plays(self):
        calls = []

        def fake(url, timeout=None):
            calls.append(url)
            if len(calls) < 3:
                raise throttled(url)
            return Reply(VARIANT, "application/vnd.apple.mpegurl")

        with mock.patch.object(catalog, "urlopen", fake):
            status, body = self.get("/penguplay-media/play/token")

        self.assertEqual(status, 200)
        self.assertEqual(body, VARIANT)
        self.assertEqual(len(calls), 3)

    def test_a_persistent_429_is_a_502_not_a_429(self):
        calls = []

        def fake(url, timeout=None):
            calls.append(url)
            raise throttled(url)

        with mock.patch.object(catalog, "urlopen", fake):
            status, body = self.get("/penguplay-media/play/token")

        self.assertEqual(status, 502)
        self.assertEqual(json.loads(body)["error"], "penguplay rate limited")
        # two retries, then it gives up rather than looping on a rate limit
        self.assertEqual(len(calls), 1 + catalog.PLAYLIST_RETRY_ATTEMPTS)

    def test_a_ranged_master_request_is_cached_and_reused(self):
        # ffprobe asks for a playlist with `Range: bytes=0-`, and a PenguPlay
        # master's URL has no extension, so the `.m3u8` rule never cleared it:
        # every probe missed the master cache and paid the relay again
        calls = []

        def fake(request, timeout=None):
            url = getattr(request, "full_url", request)
            calls.append(url)
            if url == PLAY:
                return Reply(MASTER, "application/vnd.apple.mpegurl")
            return Reply(VARIANT, "application/vnd.apple.mpegurl")

        with mock.patch.object(catalog, "urlopen", fake):
            first = self.get("/penguplay-media/play/token", {"Range": "bytes=0-"})
            second = self.get("/penguplay-media/play/token", {"Range": "bytes=0-"})

        self.assertEqual(first[0], 200)
        self.assertEqual(second[0], 200)
        # the master was fetched once; the second answer is the stored copy
        self.assertEqual(calls.count(PLAY), 1)
        self.assertEqual(second[1], first[1])
        self.assertIsNotNone(catalog._playlist_get(PLAY))

    def test_a_bounded_range_is_still_honoured(self):
        # a direct file behind a token is bytes, not a playlist: its range must
        # reach the upstream instead of being dropped for the cache
        self.assertIsNone(catalog.OPEN_RANGE_RE.match("bytes=0-1023"))
        self.assertTrue(catalog.OPEN_RANGE_RE.match("bytes=0-"))

    def test_a_fresh_master_short_circuits_the_upstream(self):
        catalog._playlist_set(PLAY, MASTER)
        calls = []

        def fake(url, timeout=None):
            calls.append(url)
            raise throttled(url)

        with mock.patch.object(catalog, "urlopen", fake):
            status, body = self.get("/penguplay-media/play/token")

        self.assertEqual(status, 200)
        self.assertEqual(body, MASTER)
        self.assertEqual(calls, [])

    def test_a_throttled_master_serves_the_cached_one(self):
        cached = MASTER
        # older than PLAYLIST_TTL, so the fresh-cache path misses, but inside
        # PLAYLIST_STALE_MAX: this is the copy a throttled probe is served
        catalog._PLAYLISTS[PLAY] = (time.time() - 120, cached)
        self.assertIsNone(catalog._playlist_get(PLAY))
        calls = []

        def fake(url, timeout=None):
            calls.append(url)
            raise throttled(url)

        with mock.patch.object(catalog, "urlopen", fake):
            status, body = self.get("/penguplay-media/play/token")

        self.assertEqual(status, 200)
        self.assertEqual(body, cached)
        self.assertEqual(len(calls), 1 + catalog.PLAYLIST_RETRY_ATTEMPTS)

    def test_a_listing_throttle_still_answers_an_empty_list(self):
        calls = []

        def fake(url, timeout=None):
            calls.append(url)
            raise throttled(url)

        with mock.patch.object(catalog, "urlopen", fake):
            status, body = self.get("/penguplay/stream/movie/tmdb:603.json")

        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"streams": []})
        # the listing is the request remux holds the item open for: no retries
        self.assertEqual(len(calls), 1)

    def test_a_stale_listing_is_served_at_once_and_refreshed_behind_it(self):
        key = "https://pengu.uk/api/auth/stream/movie/tmdb:603.json"
        stale = b'{"streams": [{"name": "old"}]}'
        fresh = b'{"streams": [{"name": "new"}]}'
        # older than the fresh TTL, inside the stale window: a title opened a
        # few minutes ago, which must not wait on pengu.uk's cold look again
        catalog._STREAM_LISTS[key] = (
            time.time() - catalog.STREAM_LIST_TTL - 60, 200, stale
        )
        self.assertIsNone(catalog._stream_list_get(key, catalog.STREAM_LIST_TTL))
        calls = []

        def fake(request, timeout=None):
            calls.append(request.full_url)
            return Reply(fresh, "application/json")

        # the patch has to stay open while the refresh thread runs, or the
        # thread escapes to the real network after the request returns
        with mock.patch.object(catalog, "urlopen", fake):
            status, body = self.get("/penguplay/stream/movie/tmdb:603.json")

            self.assertEqual(status, 200)
            self.assertEqual(body, stale)
            # the refetch lands for the next request instead of being waited on
            deadline = time.time() + 2
            while time.time() < deadline:
                entry = catalog._stream_list_get(key, catalog.STREAM_LIST_TTL)
                if entry and entry[1] == fresh:
                    break
                time.sleep(0.01)

        entry = catalog._stream_list_get(key, catalog.STREAM_LIST_TTL)
        self.assertIsNotNone(entry)
        self.assertEqual(entry[1], fresh)
        # one refetch in total, and it happened off the request's thread
        self.assertEqual(calls, [key])


if __name__ == "__main__":
    unittest.main()
