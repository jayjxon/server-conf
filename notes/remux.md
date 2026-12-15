# Remux and the catalogue addon

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Remux and the catalogue addon

`president/remux` runs [Remux](https://github.com/lostb1t/remux), a Jellyfin-compatible server
that resolves a stream only when something is played. It holds no media: `${APP_ROOT}/remux` is
its SQLite database, logs and bundled web client. The catalogue comes from one place and the
streams from another.

-   The image is a **fork**, `ghcr.io/jayjxon/remux:item-media-sources`, built by the fork's
    `fork-image` workflow from upstream `main`. #799 (keep a stream that needs request headers
    on the relay instead of 302'ing the client at it) merged upstream on 2026-12-03, as did
    every other patch the first builds carried: #798 (`requestHeaders` to ffprobe), #800
    (`behaviorHints.proxyHeaders`), #801 (`behaviorHints.notWebReady`), #797's detail sources
    (replaced upstream by "single-item routes ignore `Fields`", `bc7c4ecf`), #848, #849, #851
    and #866. The 300 s addon-stream cache is a patch no more: #826 made the TTL a server
    setting (`StreamTtlSecs`, clamped to 10–3600 s) and `remux-init` sets it to 300, because
    PenguPlay rate-limits. The one patch the fork still carries is #832 (still open: a recorded
    title starts ffmpeg on its first segment request, which is what stops a resumed play from
    restarting the transcode every few seconds), in `api/hls.rs` and `playback/engine.rs`.
    #850 (serve a stale stream list and refresh it behind the request) was dropped in the
    2026-12-03 sync: it gives `AddonService::refresh_streams` an `allow_stale` argument that
    upstream's newer call sites do not pass, and #851 covers the empty-answer case it existed
    for.
    No release carries #799 yet — `v0.42.1` predates it and the 2026-12-03 nightly's
    `gc916603f` is two commits behind the merge — so go back to upstream only once a release
    or nightly includes it. `fork-image` is refreshed with `git merge upstream/main`; on a
    conflict in `api/hls.rs` keep the fork's file, since #832 rewrites that restart path.

-   The library comes from Remux's **built-in TMDB addon**: `popular_*`, `top_rated_*` and
    `trending_*` for movies and series, enabled with `maxItems` (5,000 movies, 2,000 series)
    rather than its 100-item default. Items are `tmdb:<id>`. Its *catalogues* are the only ones
    enabled, so there is exactly one importer.
-   `catalog/` (service `catalog`) supplies the streams. It is a Stremio addon registered at
    **priority 20** with `stream` and `subtitles` only, so it answers as the gateway fallback:
    `https://scraper.DOMAINNAME/PLAY_PATH/play/movie/<tmdb>` (or
    `/play/tv/<tmdb>/<s>/<e>`), a gateway URL rather than a file. It carries no catalogue or
    metadata; those come from the TMDB addon. The source list is handed over **in the gateway's
    order** and only a 4K rendition is moved behind the rest, because the order is a
    preference: `Registry` ranks a provider (`Provider.rank`, KotoPlay 10, the press mirrors 0)
    and then the audio track, dub before sub, so an anime reads `Auto • KotoPlay • dub`,
    `Auto • KotoPlay • sub`, then the CNO ladder — KotoPlay's own encode ahead of a mirror's
    copy of the same episode, even though only the mirror declares a height. Auto-play follows
    the same rank and, unpinned, asks KotoPlay for the `ANIME_LANG` track (default `dub`).
-   **PenguPlay** (`pengu.uk`) is the preferred stream source, registered at **priority 0**
    from the personal addon URL in `PENGUPLAY_URL`. It is a Stremio addon with no public
    instance: the URL carries a per-account `auth_token` you get by signing in, so it is a
    secret and lives only in `.env`. Two things are required for it to work here:
    -   Cloudflare answers **403** to manifest requests without a browser-like User-Agent, and
        Remux's own client sends none — creating the addon failed with `502 Remote request
        failed`. The addon container therefore proxies `/penguplay/*` with a normal UA, and
        Remux is registered against `http://catalog:8791/penguplay/manifest.json`,
        not against pengu.uk.
    -   Playback has to go through the same proxy. Remux probes every stream with
        `jellyfin-ffmpeg` before offering it, and ffprobe's own fetch of a PenguPlay playlist
        comes back `502 Bad Gateway` — the whole title then fails with `500 stream probe
        failed — no usable streams found`, which Streamyfin shows as its error screen from
        2014-era Fury onward. So `stream` responses rewrite every `pengu.uk` URL to
        `PENGUPLAY_MEDIA_BASE/<path>`, the proxy fetches it with the browser UA, and HLS
        playlists are rewritten on the way out so their URIs point back at the proxy. Verified
        in the container: `ffprobe` on a rewritten URL returns `format_name=hls` where the bare
        pengu.uk URL returned 502.
    -   That base is **public** (`https://scraper.DOMAINNAME/PLAY_PATH/penguplay-media`), the
        only route to this container. It has to be: `/Videos/{id}/stream.hls?Static=true`
        answers with a master playlist carrying the addon's stream URL verbatim, and that is
        the direct-play path iOS Safari takes (`Static=true` = no transcode), so with the base
        on `catalog:8791` the phone got a container name it could not resolve and playback
        failed while the browser, which is handed `master.m3u8`, worked. `ConfigService` has no
        toggle for this and `System/Configuration` exposes no direct-play switch, so the URL
        itself is the fix. Verified: master → public variant (`200 application/vnd.apple.mpegurl`,
        892 KB), its `EXT-X-MAP` init segment `ftyp iso5` and segments `styp msdh` — real fMP4,
        still labelled `image/jpeg` upstream because the provider's paths carry fake extensions.
    -   Two things are cached, and only two. The **stream listing** lives 120 s (with a 15 min
        stale fallback), and an **empty** listing is never stored or served: a throttled mirror
        answers with no streams, and caching that hid the whole source for two minutes —
        including the fallback Remux needs when the gateway has nothing. The **master playlist**
        lives 120 s, because `/play/<token>` is the source's slowest hop (0.25-2.7 s for a
        1.4 kB master, measured 2026-12-05) and the token is single-use, so the probe and the
        player cannot split that hop between them. That cache only ever hit once the Range
        header was handled (fixed 2026-12-05): ffmpeg sends `Range: bytes=0-` on every request,
        a PenguPlay master's URL has no `.m3u8` extension, and the `.m3u8` rule that clears the
        Range for playlists never saw it — so every real request went upstream again. The
        catalogue log shows it plainly: the `/play/` lines end in `range` and never
        `cached master`. `bytes=0-` is now read as the whole document (`OPEN_RANGE_RE`); a
        bounded range is still forwarded, because a `/play/` URL can also be a direct file. A master lists rungs, not segments, so it can be reused;
        media playlists and segments always go upstream, where a stale one would freeze a live
        edge. Measured: master 1.11 s cold, 0.04 s cached; variant 0.07 s; a segment head 0.03 s
        warm. A listing aged past the 120 s TTL but inside the 15 min window is served **at
        once** and refetched behind the request (`_refresh_stream_list`): pengu.uk's cost is
        per title and on its first look, 1.7-8 s for a title it has not seen and 0.8-1.2 s for
        a repeat (measured 2026-12-05: `tt0133093` 7.9 s then 1.25 s, `tt0068646` 1.74 s then
        0.82 s), so a copy in hand keeps the item's source list off that wait. The listing is
        fetched with its own timeout (`PENGUPLAY_STREAM_TIMEOUT`, 10 s)
        rather than the 60 s relay budget, because Remux holds the whole source list for an
        addon answer up to `AddonFetchTimeoutSecs` (30 s): a listing pengu.uk hangs costs the
        player all 30 s while the gateway's streams are already in hand (measured 2026-12-04,
        *Spider-Man: Brand New Day*: 30 s, then 0.94 s once the upstream recovered). A listing
        that times out with nothing cached answers an empty list at once instead of a 502.
    -   A stream's `name` is a five-line block from the addon: `🐧 PenguPlay 🧊 1080p • 2Peckle`,
        then `🍿 Resident Evil (2026)`, then `🎞️ 1080p • HLS • WEB-DL • DV • HDR10 • ~2.0 Mbps`,
        `🛰️ Source: 2Peckle`, `💾 1.29 GB`. The addon splits it: the label and quality are
        `name`, the rest is `description` (not `title`), and Remux joins both into the one name
        it lists. The proxy drops the label prefix, the `🍿`/`📡` title lines (a movie and an
        episode respectively — Remux shows both above the list) and the `🛰️ Source:` line
        (which only repeats the provider on the first line) from `name`/`title`/`description`
        (`trim_penguplay_name`) and keeps the details: Remux already shows the item above the
        list, and five lines per source is hard to scan on a TV. The first line keeps its
        resolution token, which is what `stream_rank` sorts the list on.
    -   A leading `📺` marks a source both living-room boxes play as-is (`tv_playable`, applied in
        the proxy and in `gateway_name`): H.264 up to 1080p, HEVC up to 4K, no AV1, no Dolby
        Vision — the Roku Streambar SE has none, and a DV title shows a cast on it instead of
        falling back — and no more than `TV_MAX_BPS` (25 Mbps). It reads the source's own
        lines, so a provider that names its resolution only on the first line still counts,
        and one that names no codec or bitrate is judged on resolution alone. For the gateway
        it also takes the master's declared AVC level and frame width (`_avc_level`, `width`
        from `RESOLUTION`): resolution alone is not enough, because CNO's "1080p" rung is a
        `2592x1080 avc1.640032` L5.0 encode that the Roku cannot decode — the source that
        broke on it — while a true `1920x1080` L4.x rung plays. Above L4.2 or wider than 2048
        pixels is unmarked.
    -   Segments are not proxied. `/direct/external/resource/<base64>` URLs carry the real CDN
        URL inside the token, and fetching through them stalled ffprobe, so the proxy decodes
        the token and hands the CDN URL straight to the client (usually `*.shegu.net`).
    -   Provider **resource** URLs (`/hls/<provider>/resource/<token>/…`) put the CDN address
        and the `Referer`/`Origin` it demands inside the token too, and pengu.uk's own relay of
        them answers **404** for every segment — sometimes after 45 s. The proxy therefore
        decodes the token and fetches the CDN itself with those headers, and rewrites a
        playlist's relative URIs to `/hls/direct/resource/<token>/<name>` under
        `PENGUPLAY_MEDIA_BASE`. Those names are forced to an extension jellyfin-ffmpeg allows
        (`mp4`): the provider labels real fMP4 `.jpg`/`.png`, and ffmpeg refuses an HLS segment
        URL whose extension is not on its list (`not in allowed_segment_extensions`). Before
        this, Silo S01E08's Cinejoy source 404'd after ~6 s, Remux kept probing, the Roku
        client's 10 s `playbackinfo` timeout fired (traefik logged `499 … 9993ms`) and
        JellyRock showed an error; the same source now probes in ~1 s.
    -   `httpRedirectStream` stays **off**. Remux relays the bytes itself (`serve_stream`)
        rather than redirecting: the playlist-proxy URL (`/penguplay/*`, the manifest side) is
        still a container name, and a redirect to it is unresolvable for any client. Verified: 16 sources for Fury, `playbackinfo` and
        `/videos/{id}/stream?static=true` answer 200, `master.m3u8` 200, a 1 KiB `Range`
        request 206; 30 sources for *Dune Part Two*.
    -   Upstream providers still break some titles on their own: *1883*, *100 Days of
        Deception* and *13 Reasons Why* episode sources answer `4XX`/`5XX` or cut the stream
        mid-header to ffprobe no matter what UA asks, so Remux reports 500 when nothing in the
        list probes. The proxy cannot fix that; movies sampled 6/6 and series with live
        providers (e.g. *12 Monkeys*, *1923*) play normally.
-   The addon asks the gateway first for the tracks the source itself publishes
    (`GET {LIBRARY_URL}/api/subtitles?imdb=&season=&episode=`), and merges them ahead of the
    search. The search alone leaves an anime episode with no English at all — Chainsaw Man
    S01E01 answers 15 tracks with one Spanish and zero English — while KotoPlay publishes
    `eng`, `spa`, `fre`, `ara`, `ger`… next to every episode. An IMDb id is the only coordinate
    a player's lookup carries, so the index keeps an `imdb,season` map beside the TMDB one
    (built from the same anime-lists file, 8.2k of 39.8k entries carry an `imdb_id`). Each
    track is served as `<public>/p/<token>.vtt`, the token signed with the `Referer` the CDN
    demands (`https://megaplay.buzz/`; a bare origin is `403`), and `/p/` answers it as
    `text/vtt`. Verified 2026-12-01: `eng` first, proxied URL returns `WEBVTT` English for
    Chainsaw Man S01E01.
-   Remux fetches every addon's subtitles with a **hardcoded 5 s** budget
    (`SUBTITLE_ADDON_TIMEOUT` in `addons.rs`; `AddonFetchTimeoutSecs` does not apply to it),
    and it caches whatever came back — a timeout is cached as *no tracks* for five minutes,
    so a title whose first request is dropped opens with an empty subtitle menu until that
    expires. The addon therefore has to answer inside 5 s: its library lookup and its
    OpenSubtitles search run together, and the press adapter answers with CNO's own files
    while the VidNest mirror walk runs on a worker thread and is cached for the next request
    (`PRESS_SUBTITLE_TTL`, 6 h; a miss, 10 min). Measured cold on *Fury* (2026-12-04), that
    walk was 4.9 s — mirrors 0.40/0.28/3.78/1.57 s, and only the 3.78 s one carries tracks at
    all — so waiting for it overran the budget (`subtitle addon timed out addon=Gateway
    timeout=5s`, `subtitles fetched subs=0`) no matter how the mirrors were ordered.
    The catalogue addon's own subtitle cache is 180 s for that reason: the mirror tracks land
    after the first answer, and a longer TTL would hide them until it expired.
    Since 2026-12-14 the addon no longer waits for its slowest leg at all: it answers after
    `SUBTITLE_ANSWER_BUDGET` (3.5 s, env-overridable) with whichever sources have finished,
    and the rest of the lookup keeps running behind the answer and caches the merged list
    for the next request. Concurrent requests for one title join that same lookup
    (`SubtitleLookup` in `catalog/catalog.py`) instead of repeating every source's work.
-   Subtitles otherwise come from the addon's `subtitles` resource, which proxies
    `opensubtitles-v3.strem.io` by **IMDb id**, which Remux takes from the TMDB addon's
    metadata. English and Spanish only: the addon filters its own answers, and Remux
    is given `SubtitleLanguages: ["en","es"]` through `/system/configuration`, which is an
    **allow-list applied to every addon's tracks**, not a ranking hint. Verified through
    `/items/{id}/remotesearch/subtitles/{eng,spa,fre}`: 3 eng, 6 spa, **0 fre**.
-   `remux-init` (`president/remux/init.py`, one-shot, idempotent) completes the wizard,
    creates the admin, registers the gateway and PenguPlay addons, and enables the built-in
    TMDB addon's catalogues, which are the only importer. It then runs the refresh tasks.
-   Live TV comes from Dispatcharr's Xtream API. `dispatcharr-init` creates the `remux` user
    with `user_level = 10` and `custom_properties.xc_password`; XC auth compares that property,
    **not** the Django password, and the playlist routes refuse a non-admin. Measured:
    6,259 channels and 89,640 EPG programmes imported.
-   **Downloads of HLS sources are remuxed to a single file** (fork patch, not upstream yet):
    `/items/{id}/download` defaults to copy-codec Matroska, and `videos_stream_inner` takes the
    progressive FFmpeg path for HLS sources on a download instead of serving the playlist
    statically. Without it, a download client (Streamyfin falls back to
    `/Items/{mediaSourceId}/Download` when the negotiated source has no `TranscodingUrl`,
    because its download profile direct-plays `hls`) saved the `.m3u8` playlist text under a
    media filename. File sources keep being served directly (Range intact); the bytes are MKV
    even where the client names the file `.mp4`, which MPV-based players sniff by content.

Gotchas worth remembering before editing any of it:

-   A user's `policy.StreamFilter` is applied to the **item-details source list**
    (`db::apply_stream_filter` in `db/stream_group.rs`, called from `api/items.rs`), not only to
    playback — and a rule with an empty value list is *not* a no-op. `resolution in []` matches
    nothing that parses a resolution, so every source whose name/`filename` carries one (`1080p •
    CNO`, `The.Adam.Project.2022.1080p.NF.WEB-DL…`) is removed while the unparseable handful
    stays: the list still looks populated, and one addon's entries are simply absent. That is
    what hid every CNO source for one account on 2026-12-01, and neither playing nor refreshing
    could fix it. Clear it with `POST /Users/{id}/policy` (admin session, whole policy object);
    an existing session sees the new policy on its next request, no re-login.

-   The wizard DTOs (`StartupConfiguration`, `StartupUser`) are **PascalCase**, and serde
    ignores unknown fields. A lowercase body reports success and completes the wizard with no
    account, so every later login is `not found`. `remux-init` sends `Name`/`Password`.
-   `/scheduledtasks` returns a bare JSON **list**, not Jellyfin's `{Items: …}` envelope; the
    task run endpoint is `POST /scheduledtasks/running/{id}`.
-   The addon container serves one thread per pooled connection. `pids_limit` is 400 for that
    reason and idle connections time out after 60 s; at 100, connections were refused under
    load (`error sending request`).
-   An import is incremental and resumable: run **Refresh Library** again from the dashboard
    (or `POST /scheduledtasks/running/RefreshLibrary` with an admin token) and it fills in what
    is missing. Counts at the time of writing: 2,851 movies, 463 series, 278k episodes.
-   Upstream fetches in `providers/cno.py` go through a keep-alive pool (`UpstreamPool`), because a
    segment every few seconds otherwise pays a fresh TLS handshake each time. A response is
    only returned to the pool when it was read whole; a `limit`ed or failed read closes it, so
    a short body can never be mistaken for the head of the next response. Retries are limited
    to failures that can change (5xx, timeout): VidNest's `404`/`no result` is not retried, and
    doing so used to double the latency of every miss.
-   Remux calls TMDB for every imported item, so a cold import is paced by TMDB's rate limit
    and takes a while.
-   `AddonFetchTimeoutSecs` defaults to **5 s**, which was short enough for our stream and
    subtitle replies during an import (`premature end of input` at column 5927).
    `remux-init` raises it to 30 s.
-   Subtitle deduplication is **off** (`DeduplicateSubtitleTracks`, with
    `MaxExternalSubtitlesPerLanguage` 4, both set by `remux-init`). On, Remux attaches one
    addon subtitle per language and picks it by list position out of its own ranking
    (`subtitle_selection.rs`: language, local sidecar, release-name fit, flags, position), so a
    player's menu showed a single unnamed `en - WEBVTT - External` and which file it was
    depended on the addon's order. Off, up to four candidates per language are attached, each
    named by the source that cut it. The setting is server state in `${APP_ROOT}/remux`, not
    repo state; `docker compose up -d remux-init` reapplies it, and a client sees it on the
    next PlaybackInfo (the addon list itself is cached 5 minutes).
-   The gateway's streams are listed one per source and quality — `1080p • CNO`, `720p •
    CNO`, … — not as a single opaque entry. Each entry names the same details PenguPlay's
    streams do, in the same shape and minus the label and movie title:

    ```
    📺 1080p • CNO
    🎞️ 1080p • HLS • H.264 • ~5.2 Mbps
    ```

    The `📺` is the same mark the PenguPlay entries carry (see above); there is no `🛰️ Source:`
    line because the first line already names the provider, and no `💾` line: a file size can
    only be a bitrate × runtime estimate, so it is not offered.

    Codec comes from the master's `CODECS` (`_codec_name`) and bitrate from its `BANDWIDTH`.
    The library answers `GET /api/variants/<movie|tv>/…`
    with what its own resolution found (so the list cannot disagree with what plays) and a
    pinned rendition is `/play/<kind>/<tmdb>[/<s>/<e>]/<source>/<height>`. CNO only lists
    its 720p-and-up rungs (`CNO_MIN_HEIGHT`); its ladder reaches 144p for the same title and a
    player steps down on its own, so the low ones only padded the list. A title whose only CNO
    rung is below that keeps it rather than losing the source. The height in
    that list is the standard tier a rendition belongs to (`_tier_height`), not the row count
    CNO declares: a 2.39:1 4K encode arrives as `RESOLUTION=3840x1600` (and `3840x1608`,
    `3840x2080` for other aspect ratios), and offering those as `1600p`/`2080p` read as broken
    in a client and sorted outside the 4K tier. Two traps keep the
    extra renditions from disappearing: Remux dedupes a plain-HTTP stream by
    `behaviorHints.filename`/size/binge-group/service/addon **and**, when those are empty, by the
    URL with the query stripped — so each variant needs its own filename and its own path, not
    a `?height=` query. The public gateway also matches an explicit path regex, which has to
    allow the `/<source>/<height>` tail or ffprobe gets a 404 from the gateway itself.
-   The first stream request for a title **waits** for that resolution (`GATEWAY_VARIANT_WAIT`,
    20 s) rather than answering with an empty list while the lookup runs. Remux asks once per
    title and keeps the answer, so an early empty answer means the client never sees the
    variants even though the list resolved a second later. Later requests get the last list and
    refresh behind them.
-   No variants, no gateway stream — in particular there is no `Auto • Gateway` fallback entry.
    Offering the adaptive `/play` URL when the gateway found no CNO/KotoPlay (or other mirror)
    rendition is a dead source: the library **answers** an empty variant list for a coordinate
    it cannot serve and its `/play` 404s for the same one (both go through one resolve), and a
    lookup that merely **failed** to answer (timeout, restart) is likely dead too. Treating
    the two alike is what made **Chainsaw Man** take ~70 s to start (2026-12-01): Remux probes
    the first stream it is given and burned 25-30 s on the dead URL twice (failed at 12:16:23
    and 12:16:56, started on PenguPlay at 12:17:06), after a `refresh_streams` that had already
    waited 20 s — and the guess sat first in the source list. The two cases still differ in how
    long the wait is skipped afterwards: an answered-empty list is remembered for
    `GATEWAY_VARIANT_EMPTY_TTL` (900 s), a failed lookup for `GATEWAY_VARIANT_MISS_TTL` (60 s),
    but neither offers a stream meanwhile. Chainsaw Man is the example worth keeping: every
    VidNest mirror is useless for it (`vidora` 404, `q7mv` 502, `f3xr` answers a DASH manifest,
    `j5wq` no HLS), so the gateway can never play it and PenguPlay is the only real source.
-   `PlaybackInfo` probes **only the first ranked source** (`probe_candidates` in
    `services/stream_service.rs`); every other candidate is answered from its cached probe or
    the release filename. `ProbeTimeoutSecs` applies to that one probe and
    `MaxProbeFallbackStreams` retries follow it, so a stalled first source can hold the
    response for a minute — past the 10 s a client waits. The ranking key
    (`device_profile.rs`) puts the probe-cache hit above resolution and transcode cost, so
    whatever was probed last tends to stay first. `SortMediaSources: Disabled` skips ranking
    entirely and keeps the addon's order (`idx` from the stream list), which is what makes the
    addon's 1080p-first ordering actually decide the default. The proxy gives up on an
    upstream after `PROXY_TIMEOUT_SECS` (15 s) so a dead provider falls through to the next.
-   The "title" / "title (2)" pair in a client's version picker is Remux's `stub_sources()`,
    not two real sources: whenever a response has no loaded stream rows it fabricates exactly
    those two. The real list (22 rows for an episode, all `Protocol: file`) comes from a
    request that carries `Fields=MediaSources`, e.g. `/Items/<id>?Fields=MediaSources` or
    `/Users/<id>/Items/<id>`.
-   A probed addon source still shows **no subtitle tracks** in `PlaybackInfo` even though
    remote search returns them and the allow-list is applied. Subtitles are fetched per probe
    candidate inside `StreamService`, so this is a Remux-side attachment issue, not the addon:
    check it again before promising subtitles in the player.

## Remux seasons

Remux's digital-release filter also applies to seasons, and a season only passes when
`released_at` is set: `/Shows/{id}/Seasons` and `IncludeItemTypes=Season` return nothing for an
undated season (lostb1t/remux#743, #725).

The only thing that writes a season date is the tree addon's season object — here TMDB, whose
`Season → Media` conversion takes `air_date` (`addons/tmdb.rs`). Nothing refetches it later: the
per-season metadata patch (`fetch_tmdb_season_meta`) returns artwork and external ids but no date,
and `RefreshAllMeta` selects movie/series/artist/album only. Catalog import then clears what the
tree supplied: it calls `process_meta_batch(..., force_refresh = true)`, the date-less season patch
replaces the tree's `air_date`, and the row is inserted NULL. Ended series are never re-selected by
`get_refreshable` (`kind IN (movie, series)`, `status != 'ended'`), so nothing retried — all 23,922
seasons were NULL, which hid them and made clients spin on a series page; with no seasons they
fetch every episode at once (31 MB for the 21k-episode imports). There is no IMDb/Cinemeta metadata
addon in Remux: IMDb ids arrive as external ids from the Stremio Gateway addon, which carries no
season date either.

Keeping `FilterByDigitalReleaseDate` on means backfilling the dates in `${APP_ROOT}/remux/db.sqlite`:

```sql
-- a season airs when its first episode does
UPDATE media AS s SET released_at = (
  SELECT MIN(COALESCE(e.released_at, e.digital_released_at)) FROM media e
  WHERE e.kind = 'episode' AND e.parent_id = s.id
    AND COALESCE(e.released_at, e.digital_released_at) IS NOT NULL)
WHERE s.kind = 'season' AND s.released_at IS NULL;

-- seasons whose episodes carry no date at all take the series' date (only if they have episodes)
UPDATE media AS s SET released_at = (
  SELECT p.released_at FROM media p WHERE p.id = s.parent_id AND p.released_at IS NOT NULL)
WHERE s.kind = 'season' AND s.released_at IS NULL
  AND EXISTS (SELECT 1 FROM media e WHERE e.kind = 'episode' AND e.parent_id = s.id);
```

That makes 22,645 seasons visible. It is host state, not repo state. Refreshing a series without
`replaceAllMetadata` fills a missing date back from TMDB within seconds (verified 2026-11-30), but
`RefreshAllMeta` runs with `force_refresh = true` and clears it again — verified: a dated season
went back to NULL after one forced refresh — so re-run the two statements after it, or leave it
off. The 1,232 seasons that stay NULL are TMDB placeholders: `/tv/{id}` answers `air_date: null`
and `episode_count: 0` for them, and 1,229 have no episodes at all. Turning
`FilterByDigitalReleaseDate` off (`POST /System/Configuration`) also works and survives refreshes,
but then ~136 undated movies and ~50k episodes without a digital date become visible too.
