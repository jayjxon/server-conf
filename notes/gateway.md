# Library and the stream gateway

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Library and the stream gateway

-   `gateway/` is the whole codebase and one image: `stream_gateway.py` (the public, content-keyed
    front door), `library.py` (the request tree, `/api/variants` and the proxy), `koto.py` +
    `anime_library.py` (the KotoPlay client and its `.strm` service), and `providers/`, which is
    where the sources live. The `stream-gateway`, `library` and `anime-library` compose services
    run that image with a different `command`.
-   A source is a `Provider` in `providers/` — `cno.py` for the press mirrors and CNO,
    `kotoplay.py` for anime, `lemovie.py` for LE-Embed, `movy.py` for Movy,
    `vidsrc.py` for VidSrc — and answers two questions
    for a TMDB coordinate: `variants(media)`
    (quality, codec, bitrate, audio track) and `open(media, variant)` (a
    `Playlist`: manifest text, base URL, referer, transport). It also owns what a proxy token has
    to carry (`token`) and how one of its URLs is fetched (`fetch`/`fetch_text`), so the library
    never has to learn a source's quirks. Adding one is a module and one entry in
    `library.build_registry`. Only press, LE-Embed and KotoPlay are registered there right
    now: measured 2026-12-04 over eight titles, movy's `/seed` answered `403` for every one
    and every VidSrc title came back captcha-gated, so both offered no rendition while
    VidSrc still cost ~0.4 s of every listing. Their modules and tests stay; register them
    again when those endpoints answer from this host.
-   **LE-Embed** (`LEMOVIE_BASE`, the player `lemovie.site` embeds) is one rung and wrapped bytes.
    Its page is server-rendered with `streamUrl` (a signed, expiring
    `/playlist-linode/<kind>/…/master.m3u8?token=…`) and `XOR_KEY = 0xA5`, so the master is read
    per resolution rather than constructed. A fragment on `segments.lemovie.site` arrives as a
    **PNG whose payload is the media**: the header is walked to its IEND chunk and every byte after
    it is XORed with `0xA5` — what that player's own hls.js `fLoader` does — so `fetch()` strips and
    descrambles before the proxy sees it (handing the wrapped bytes on makes ffmpeg read an image,
    and the library reports a placeholder). The CDN answers 403 without the embed page as Referer,
    which the playlist's `referer` carries into every token. The master names one video rendition
    plus separate audio and subtitle playlists, so a listing is `1080p • LE-Embed`.
-   **Movy** (`MOVY_API`, `https://api.wecollege.net`) is the only source that **encrypts its
    answers**, and its payload cipher is ported rather than run: `/seed?mediaId=<tmdb>` hands out
    `{"seed", "ttlMs"}` for free, then `/<server>/sources` (miami, then boise — the two the site
    itself calls) answers a base64url body that is a keystream XOR with a `mvm1` header, keyed by
    the seed and the media id. `_keystream` is the player's own `STREAMCRYPTO` decoder, checked
    against it word for word in `test_providers.py` (`node` and Python agree on
    `0x803E467B 0xFE4BF095 …`). The decoder's state is a **sparse** 61-slot array in JS and
    `d in S` decides a branch, so the port tracks which slots were written; zero-filling them
    deciphers to garbage with no useful error. A bad or stale seed is refused by the API
    (`401 STREAMCRYPTO_SEED_INVALID`), so it is re-minted, never retried.
    `seasonId`/`episodeId` are the **season and episode numbers**, not TMDB ids, and a movie is
    asked with neither. The listing names a real `master.m3u8` next to the per-quality
    playlists (`sources`), so the adapter is an ordinary adaptive one: `variants()` reads the
    master's `BANDWIDTH`/`RESOLUTION`/`CODECS` and the size is bitrate over the runtime of one
    rendition (one extra fetch); a listing that ever names no `playlist` gets a synthetic master
    with only `RESOLUTION`. Every URL there carries an `?s=` signature, and `open()` re-reads the
    master so a lapsed one is re-resolved instead of handed to a player as a 403. The host's
    chain has no Authority Key Identifier, hence `https_context()`.
-   **VidSrc** (`VIDSRC_BASE`, `https://vidsrc.sh`) is an embed, not an API, so the adapter
    walks the player: `vs_src.php?type=movie&id=<tmdb>` (or `type=tv&id=<tmdb>/<s>/<e>`)
    answers the player's URL, that page's `window.CFG` names `playerUrl`, the player page's
    `window.CONFIG` carries the api token, and `data.vidsrc.sh/api.php?…&stream_urls&api_token=`
    answers the streams. **The listing is encrypted** and the decryptor is a per-answer
    WebAssembly module (`vs.wasm_url`): its `alloc`/`decrypt` exports are run by `node` (the
    image already installs it for CNO's gate), and the plaintext is a newline-separated list of
    `/pl/<P>` URLs. A listing that is already a list is used as it is. The api token is
    IP-bound and is **single-use** (a second `api.php` call with the same one is a `403`), so
    the three player-page hops cannot be cached away; it is refused (`rateLimited`, no
    `apiToken`) on a gated page, which a playlist cannot solve, so that is a clean miss. The
    decryptor is named by `w` and its bytes were identical for every listing sampled, so it is
    read once and cached rather than per title.
-   VidSrc's playlists are **static and tokenless** and every request needs a token:
    `GET <stream-host>/generate.php?api_token=<api token>` answers a four-hour JWT bound to this
    client's /24. That token is bound to the address, **not to a title**, so it is kept per
    stream host and reused while it is live; a 403 from `fetch` mints once more. The player
    stamps `?token=` onto the master, each rendition and each segment, so `fetch` does too. The
    stream host wants the **player page** as Referer and answers Cloudflare's "Attention
    Required" 403 without one, which reads like the source being down; any `/embed/…` path on
    that host is accepted (verified 2026-12-04), so the Referer can survive a host's rotation.
    Its chain also has no Authority Key Identifier, hence `https_context()`; connections go
    through the shared `UpstreamPool` because the player host is read twice and the stream host
    three times per resolution. Media is MPEG-TS under fake names
    (`/content/<hash>/<hash>/page-0.html`, served `text/html`), which the proxy rewrites as
    `.ts`. The API names no caption tracks, so this source contributes none.
-   A cold VidSrc resolution is **eight serial requests** and measured 1.57–1.70 s from this
    workstation on 2026-12-04 (vs. 1.78 s before the pool, token reuse and decryptor cache);
    the walk can be shortened no further because the api token is single-use. Hitting the
    embed in a burst gets the address rate-limited: every title then answers a gated page and
    reads as `vidsrc gates … behind its captcha`, which is transient, not a missing source
    (observed 2026-12-04 after a run of probes). The source is kept only while it resolves
    inside the owner's three-second bar; if it stops, drop it from `build_registry` rather
    than adding a retry.

-   A pinned rendition is `/play/<kind>/<tmdb>[/<s>/<e>]/<source>/<height>[/<lang>]`. The audio
    track is in the path, not the query, because Remux dedupes a plain-HTTP stream by URL with
    the query stripped and KotoPlay offers sub and dub at the same quality. Proxy tokens carry
    the provider (`p`), so `/p/…` dispatches to the `fetch` that served the playlist.
-   A provider may map an upstream URI to the host that actually serves it (`normalize`,
    identity by default). CNO needs it: its master names each rendition on `beta.cno.to`, which
    answers `/api/v/...` with a redirect and then a 404, while the apex (`cno.to`) serves it.
    Without the mapping every rendition the player asked for came back `502` from the proxy
    while the same URL fetched directly worked.
-   `hls.py` holds the shared playlist plumbing: the signed token (`Signer`), the URI walk
    (`rewrite_manifest`, with hooks for a token payload, a rendition cap, a segment callback and
    the per-line suffix ffmpeg needs), `pin_variant` and `cap_master`. Both providers rewrite
    through it; the library supplies the public URL and the signer.
-   A rewritten master carries **no caption renditions**: the `#EXT-X-MEDIA TYPE=SUBTITLES`
    lines (and the `SUBTITLES=` reference) are stripped. A caption rendition's segments are
    WEBVTT, and ffmpeg refuses a master that names them like media — `detected format webvtt
    … mismatches allowed extensions in url …` — so one bad group fails the whole source. LE-Embed
    declares up to 13, which is why probing The Dark Knight walked them for ~12 s and then failed
    and its cold `PlaybackInfo` took 27 s. Captions reach a player as their own tracks
    (`/api/subtitles` → `/p/<token>.vtt`), never from the master.
-   Only the **default audio rendition** is advertised: `PLAY_AUDIO` (default `default`) keeps
    the provider's `DEFAULT=YES` track and drops the rest; `all` keeps every language. Each
    rendition is one more playlist a probe must fetch, and LE-Embed's are ~1.4 MB of rewritten
    segment tokens — six languages cost ~5 s of every probe. `/api/config` reports the setting.
-   KotoPlay has no lookup by TMDB or MAL id (`/data/anime` takes a slug only), so
    `koto_index.Index` bridges it: the anime-lists dataset (`ANIME_LISTS_URL`) maps
    `(kind, tmdb, season)` to a MAL id, and a scan of `/data/browse` (empty keyword lists the
    whole catalogue, 30 per page, ~350 pages in a few seconds) maps that to a slug. Both are
    cached under `ANIME_DATA_DIR` on a TTL and the index warms in the background on first use;
    `/api/config` reports its counts and any error.
-   A KotoPlay track is **one quality**: its servers (`HD-1`, `Vidstream-2`) hand out a media
    playlist with no `RESOLUTION`/`BANDWIDTH`, so the rendition is listed as `Auto` (`auto` in
    the stream filename) even though ffprobe reads it as 1920x1080 H.264. Only CNO states its
    ladder, which is why CNO's entries carry `1080p`/`720p` and sizes and KotoPlay's do not.
-   `gateway/providers/cno.py` sends `x-player-key` to VidNest. That key is a single
    fixed constant compiled into VidNest's own bundle
    (`https://vidnest.pro/assets/index-<hash>.js`); there is no endpoint that issues keys, and
    a generated one is rejected (`401`). `PRESS_PLAYER_KEY` only exists to override the
    built-in value if upstream ever rotates it — it cannot be minted.
-   The upstream source codes are **not** hardcoded: the adapter reads the player's source
    menu out of that bundle (landing page → its demo title page → the bundle) on first use and
    re-reads it every `PRESS_SOURCE_TTL` seconds (default 6h). `PRESS_SOURCES` is an override
    for pinning an order or working around a broken upstream; empty is the normal setting. A
    failed read keeps the previous list, and `/api/config` exposes `sources_discovered` and
    `source_discovery_error` so a stale list is visible.
-   Some sources are handed out wrapped: `https://s1.flixcdn.cyou/proxy?url=<target>&data=<b64>`.
    The blob decodes to `Origin=https://vidrock.to|Referer=https://vidrock.to/`, and the target
    (`vercetti.org`) answers `403 Forbidden / Origin: (none)` without them. `_unwrap` fetches
    the target directly and caches the headers per host, because the wrapper's own `/f/…`
    segment paths only ever answer with a placeholder image. The `/p/` proxy token carries the
    same headers (`h`) so the player's segment fetches keep them.
-   That placeholder is a **1×1 PNG padded to megabytes**, not a missing episode. As of
    2026-11-29 `vercetti.org/seg/…` returns it for every request shape tried (IPv4 and IPv6,
    HTTP/1.1 and HTTP/2, with and without the player key, every referer/path variant) from
    both this workstation and the VPS, while the playlists themselves are valid. So the media
    is withheld from this client, and hits like Breaking Bad `1396/S01E01` or Voltron
    `66558/S03E02` stay a clean `404` with
    `the upstream served a placeholder image, not video`. Titles on `vidora` (paretocdn /
    hscow) and CNO still play — movies and most TV — so the flag is on that one upstream, not
    on the adapter. Fixed 2026-11-29 for CNO's half (below); the split into `vercetti`/`cno` as
    separate candidates is what made it visible.
-   CNO (`PRESS_CNO_BASE`, `https://beta.cno.to`) is gated: `/screen/master/…` answers
    `403 {"error":"Open this from the site"}` unless the query carries `g=<token>`, and the
    token is minted client-side by `/screen-api/pass.js`. That script is regenerated per
    request — different constants, different PRNG, different DOM facts each time — so it is
    not worth porting: the adapter writes the challenge plus a DOM stub to a temp dir and runs
    it under `node`'s `vm` module, which is why the image installs `nodejs`. The token is
    `base36(<expiry unix>).<12 chars>.<16 chars>`, lives ~48 h, and is cached until it is 2
    minutes from lapsing; `/api/config` reports `cno_gate` and `cno_gate_error`.
-   CNO's **renditions moved to the apex host** (2026-12-01, caught 2026-12-01). A master
    lists them as `/api/v/<token>` URIs, and `beta.cno.to` answers each with
    `301 Moved to /api/v/<token>` — the same path — followed by `404`. Every title whose
    master splits audio into an `#EXT-X-MEDIA` group (all anime: Chainsaw Man `114410`,
    AoT `127532`) therefore failed while movies, which use `/screen/pl/…` and never moved,
    kept playing — the symptom reads as "CNO is down". `https://cno.to/api/v/<token>`
    serves the playlist, but only over **HTTP/2**; HTTP/1.1 gets Cloudflare's
    `403 Attention Required` page, which is what a pinned `cno` play used to report.
    `PRESS_CNO_MEDIA_BASE` (default `https://cno.to`) is where `_cno_home` sends those URIs,
    `cno_transport` puts every CNO playlist fetch through `curl --http2`, and the referer
    stays CNO's own: `cno.to` still answers `403` to a `vidnest.pro` one.
-   CNO's CDN (`v.lumenbox.top`, `v.sparkwick.top`) answers **403** to a `vidnest.pro`
    referer and plain `200 video/mp2t` to CNO's own or to none, so a CNO manifest's segments
    are proxied with `https://beta.cno.to/` (`_host_referers`, learned per host). Segment URLs
    carry fake extensions (`.png`, `.mp4`, `.webp`) but are real transport streams or fMP4.
-   Quality switching is the player's, and it works because the ladder actually reaches it:
    `/play/…` answers with the **master** playlist, every rendition rewritten to a
    `/p/<token>.m3u8` that serves that rendition's own playlist (nested manifests are rewritten
    too, keeping the referer and `x=curl` transport). The `BANDWIDTH`/`RESOLUTION`/`CODECS`
    attributes are passed through untouched, which is what an ABR player reads to decide when
    to move down. Proxy tokens carry no expiry, so a switch minutes into playback still
    resolves. `PRESS_MAX_HEIGHT` (default `0`, i.e. everything) trims the top of the ladder;
    `_cap_master` keeps the smallest rendition if none fit under a cap. `/api/config` reports
    `max_height` and `adaptive`.
-   The top rung is not always playable at realtime: the 1080p Blues Brothers source measured
    ~0.5x. Offering it is fine (that is what makes an ABR player step down on its own) but it
    means a client may stall once before it drops, and `PRESS_MAX_HEIGHT=720` is the way back
    to the old behaviour if the box cannot carry the bitrate.
-   Two costs dominate a cold start, and both are avoidable. Validation probes **one**
    rendition, so it is the default (1080p, or the pinned height) that is checked first, not the
    4K rung — the master is what the player receives, so probing the top tier spent seconds and
    megabytes to learn nothing extra; the rest of the ladder is only tried if the default fails.
    And the VidNest mirrors are asked **together**, taking whichever answers first, because one
    slow mirror used to hold a play request for the sum of four lookups. Measured on *The
    Matrix*: cold `PlaybackInfo` 6.2 s before, 1.7 s after. The mirror lookups also start
    **before** CNO's own master is asked for, not after it fails: a title both sources miss
    used to pay CNO's `404` (~1.3 s) and only then begin the walk, so the miss cost the sum
    of the two waits (4.5 s on *Fight Club*, 3.2 s of it the walk). A walk that misses now
    costs the slower of the two, not both.
-   The representation the resolver already fetched travels with the cached resolution —
    `Press.choose_stream` returns a `Playlist` carrying `text`, and that answer is cached per
    coordinate (`PRESS_CHOOSE_TTL`, 1800 s; a miss for `PRESS_CHOOSE_MISS_TTL`, 60 s) — so
    playback does not fetch the master a second time and `/api/variants` followed by a play
    costs one resolution, not two. The winning mirror is in `Playlist.fields["source"]`, **not**
    on the provider: a `chosen_source`/`chosen_text` pair was shared state, so two viewers
    resolving different titles at once could be handed each other's playlist.
-   The caches are sized for three viewers, not one session: `PRESS_RESOLVE_TTL` 1800 s
    (miss 120 s), `PRESS_VARIANT_TTL` 21600 s in the library, `GATEWAY_CACHE_TTL` 1800 s
    (miss 30 s). A variant list only describes a title, so it is safe to keep for hours;
    a resolved master is kept for half an hour because upstream URLs do go stale.
-   `/api/select` validates the season's episodes **concurrently** (`PRESS_VALIDATE_WORKERS`,
    4) and writes nothing until they all pass, so a 20-episode season costs roughly a quarter
    of the time and a failure leaves no half-written tree. `Registry.variants` asks every
    provider at once for the same reason: a slow source must not delay another's answer.
-   A rendition's **media playlist** is cached by the proxy too (`PLAY_PLAYLIST_TTL`, 120 s,
    `PLAY_PLAYLIST_SIZE` 32). It is fetched twice in one play — Remux probes it before it
    offers the source, then the client fetches it to start — and for a source that lists a
    whole title in one document that is a large request: LE-Embed's is 1.28 MB and took 0.92 s
    while each of its segments answered in 0.04-0.05 s (measured 2026-12-05), so LE-Embed's
    probe read 2.45 s against CNO's 0.88 s and KotoPlay's 0.44 s. The rewritten body is kept
    (its tokens never expire, and these are VOD playlists), so the second request answers in
    ~0.002 s; a master is not stored here because the gateway already caches it. A caption
    file fetched by token is passed through unrewritten and is part of the same key.
-   A prefetched segment is only served to a request that carries no Range — and ffmpeg
    (`Lavf`) sends `Range: bytes=0-` on **every** request, playlists and segments alike
    (verified 2026-12-05 through a header-logging stub). So the cache was never hit by the
    client that matters: `/p/` fetched each segment from the upstream while the prefetch was
    filling memory beside it. `bytes=0-` is now normalised to no range (`OPEN_RANGE_RE`) and a
    prefetched 1.25 MB segment answers in 0.002 s; a bounded range, which is what seeking
    uses, still goes upstream untouched.
-   Segments are fetched **ahead** of the player. Rewriting a rendition's playlist registers
    its segment order, and the adapter pulls the next `PRESS_PREFETCH_AHEAD` (6) with
    `PRESS_PREFETCH_WORKERS` (4) threads into a per-process LRU capped at `PRESS_PREFETCH_MB`
    (192). `/p/` answers a hit from memory — measured 1-50 ms against 7-25 s from the
    upstream — and warms the window behind whatever the client asks for. A failed prefetch is
    dropped, never surfaced: the request path still fetches on demand. `/api/config` reports
    the `prefetch` counters.
-   Measured on 2026-11-29, the upstream latencies are the real problem, not CPU: a remux
    (`-c copy` of 60 s) costs ~0.3 s CPU, about half a percent of one core, while one
    upstream delivered 60 s of video in 89 s and individual segments took 0.9-25 s. If a
    client buffers, look at the CDN before the box.
