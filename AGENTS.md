# AGENTS.md

Working notes for anyone (human or agent) changing this repository. It describes how the
stacks are wired and the rules that keep them consistent — not the specifics of any one host.

## Ground rules

-   **No AI attribution in commits.** No `Co-Authored-By:` for an assistant, no "Generated
    with …" footer, no emoji trailer. The commit message ends with its own last line.
-   **Do not push without permission.** Commit locally, show what is staged, and wait to be
    told. The deployed hosts pull from this repository, so a push is a deployment trigger.
-   **No secrets in the repo.** Stack config lives in `.env` files next to each
    `compose.yaml`; those are git-ignored. Only `example.env` is tracked, and it holds empty
    values with a note on how to generate each one.
-   **Ask before anything destructive or shared**: rewriting published history, force-pushing,
    removing data directories, changing DNS or firewall rules outside this repo.

## Layout

-   `president/` — the public stack (traefik, authelia, homepage, jellyfin, remux, dispatcharr,
    pingvin, static, crowdsec, exit node).
-   `media/` — the home stack (traefik on two tailscale ingress nodes, the *arrs, qbittorrent,
    aria2, cross-seed).
-   `common/` — definitions shared by both: the docker socket proxy and the traefik base.
-   Each stack has one `compose.yaml` at its root that pulls service directories in with
    `include:`, plus its own `.env`. Both stacks name their networks explicitly
    (`socket_proxy`, `traefik` with a fixed subnet) because traefik attaches fixed addresses.

## How configuration reaches a container

There is no init script or renderer sidecar anywhere in this repo. The three patterns below
cover every case; prefer them in this order before inventing anything else.

1.  **Bind mount the file read-only and let the program expand it.** Traefik reads its rules
    from `common/traefik/rules/`; authelia reads `president/authelia/config/configuration.yml`
    with `X_AUTHELIA_CONFIG_FILTERS=expand-env` and expands `${DOMAINNAME}` itself.
2.  **Compose `configs:` with inline `content:`** for small generated files that need a value
    from `.env`. Compose interpolates `${VAR}` into the content and mounts it in. Used for the
    authelia users database and the two `/.well-known` JSON files.
3.  **The program's own environment variables** for secrets and scalar settings, e.g.
    `AUTHELIA_SESSION_SECRET`, `AUTHELIA_STORAGE_ENCRYPTION_KEY`.

Two things that follow from this:

-   A file mounted through `configs:` (or a bind mount) cannot be written to, and Docker cannot
    create mount points inside a read-only bind mount. Mount generated files on the container's
    own filesystem and point the program's `root`/`path` at them, instead of mounting into a
    read-only directory.
-   Changing a value that ends up in a `configs:` payload or a mounted file **does not**
    recreate the running container. `docker compose up -d` succeeds and keeps the old config;
    use `docker compose up -d --force-recreate <service>`.

## `.env` gotchas

-   Compose interpolates `.env` values. Any value containing `$` — an argon2 digest is the usual
    case — must be **single-quoted**, or every `$` doubled. Unquoted, `$argon2id$v=19$…` is
    silently reduced to its tail, and the failure looks like a wrong password.
-   `${VAR:?message}` makes a variable required: `docker compose config -q` fails without it.
    `${VAR:-}` keeps a feature optional, so the rest of the stack still comes up. Use the first
    for things the stack cannot run without, the second for opt-in services.
-   `docker compose config -q` is the cheap validation step; it catches missing variables and
    malformed includes without touching anything running.

## Authelia

-   `configuration.yml` is mounted read-only; placeholders are `${...}`, expanded by authelia.
-   The users database is a compose config built from `AUTHELIA_ADMIN_PASSWORD_HASH`, an argon2id
    digest. Generate it with:

    ```bash
    docker run --rm --entrypoint authelia authelia/authelia:4.39.28 \
        authelia crypto hash generate argon2 --password 'the-password'
    ```

    Note `--entrypoint authelia`: the image's entrypoint script `exec`s its arguments, so
    `docker run … crypto hash …` fails with "crypto: not found".
-   Verify a password without a browser: `POST /api/firstfactor` returns `200` for a correct
    password and `401` for a wrong one.
-   Users live in the file backend; the second factor (TOTP) enrolment is stored in
    `db.sqlite3` under `APP_ROOT`, so a lost authenticator means clearing that identity, not
    resetting the password.
-   `identity_providers.oidc` makes authelia the provider for pingvin share. The signing key is
    generated once at `APP_ROOT/authelia/config/oidc/issuer.pem` and handed over as
    `AUTHELIA_IDENTITY_PROVIDERS_OIDC_ISSUER_PRIVATE_KEY_FILE`; the hmac secret and the client
    hash are plain variables in `.env`.
-   A variable referenced as `${...}` inside `configuration.yml` has to be in the authelia
    container's environment — the `expand-env` filter sees nothing else. Referencing an
    unset one expands to an empty string, which surfaces as `option 'x' is required`.
-   OIDC client secrets are **pbkdf2 hashes**, not plaintext: the plaintext value goes to the
    client, the hash into `configuration.yml`. Both contain `$`, so the hash is single-quoted
    in `.env` like the argon2 digest.
-   `access_control` `resources` regexes are matched against the whole request URI, query
    string included. A path pattern for something like `/api/vod/movies/1/image/?kind=…`
    needs `(\?.*)?$` (and often `/?` for the trailing slash) or the rule silently never
    matches and the request falls through to the next rule.

## Pingvin Share

-   Its entire configuration is a compose config mounted at `/opt/app/config.yaml`: the values
    that used to be set in the admin UI plus the OIDC client. While that file exists the UI
    shows those settings read-only, so the compose file is the source of truth.
-   A YAML config **replaces** the values instead of merging into them, and
    `ConfigService.migrateInitUser` reads `initUser` straight out of the parsed file. Leave a
    section out and the backend exits with `Cannot read properties of undefined (reading
    'enabled')`; traefik then serves the catch-all error-page router, so the symptom looks like
    a routing fault rather than a crash. `initUser.enabled: 'false'` is enough to satisfy it.

## Traefik and CrowdSec

-   CrowdSec is **disabled** right now: the `include:` in `president/compose.yaml` is commented
    out and `middlewares-crowdsec@file` is absent from
    `TRAEFIK_ENTRYPOINTS_WEBSECURE_HTTP_MIDDLEWARES`. Its `crowdsecurity/http-probing` scenario
    banned the owner's own address because dispatcharr answers 404 for uncached artwork
    (`/api/vod/vodlogos/<id>/cache/`), so enforcement was turned off instead of tuned. Config,
    plugin and the decision database are untouched; restoring the two lines re-enables it.

-   The bouncer plugin (`maxlerebourg/crowdsec-bouncer-traefik-plugin`) is downloaded from the
    catalogue on first start and cached in `APP_ROOT/traefik/plugins`; without egress traefik
    will not start.
-   Traefik requires `CROWDSEC_BOUNCER_LAPI_KEY`, but the key only exists after crowdsec has
    run once. On a fresh host the order is: `config -q` with a throwaway key → `up -d
    socket-proxy crowdsec` → `cscli bouncers add traefik-bouncer` → write the real key → `up -d`.
-   Certificates come from ACME with the Cloudflare DNS-01 challenge, so the DNS records do not
    need to exist for issuance — but the token needs `Zone → DNS → Edit` on the zone.
-   CrowdSec reads traefik's access log read-only and only logs the status classes it is
    configured for, so an empty log is not proof that traffic never arrived.

## Dispatcharr

-   It keeps no login of its own. The router carries authelia's forward-auth **plus** a headers
    middleware that sets `Remote-User`; dispatcharr reads the `reverse_proxy_auth` CoreSettings
    row (header `Remote-User`) and its SPA calls `POST /api/accounts/auth/proxy-login/` on load
    to swap the header for a JWT.
-   Both halves live in dispatcharr's own database, i.e. host state rather than repo state, so
    they are created by `dispatcharr-init`: a one-shot sidecar that shares the container's
    network namespace (postgres and redis run inside it, so `localhost` is the only way to
    reach them). It runs on every `up -d`, retries for three minutes, and is a no-op once the
    rows exist. Without it a fresh volume serves the first-run setup page, which then needs an
    allowed IP or a manual `createsuperuser`.
-   The header is only honoured when the peer is in `DISPATCHARR_TRUSTED_PROXIES`; that is why
    the compose file pins traefik's single fixed address (`/32`, its `ipv4_address` on the
    `traefik` network) instead of the whole subnet. Traefik overwrites the header, so a client
    cannot assert an identity of its own — the middleware, not the app, is the gate.
-   Because everyone arrives as that one account, access is limited in authelia: its
    access-control rule for `dispatcharr.DOMAINNAME` carries `subject: group:admins`. A user
    outside the group gets a 403 from the portal and never reaches the app.

## What is public

Only `traefik` publishes ports (80/443); every other container uses `expose`, so nothing is
reachable except through a router. Everything the internet can reach without a session:

-   `auth.DOMAINNAME` — the portal itself, `bypass` by necessity, throttled by authelia's
    regulation (3 tries / 2 min, 5 min ban);
-   `jellyfin.DOMAINNAME` — **no** authelia middleware at all: jellyfin's own login is the gate
    (`/Users/Public` answers `[]`, so accounts are not enumerable), and the two authentication
    endpoints are throttled per IP by `middlewares-login-guard`;
-   `seerr.DOMAINNAME` — **no** authelia middleware: seerr's own local/Jellyfin login is the
    gate, and its `/api/v1/auth/*` endpoints carry the same per-IP throttle;
-   `remux.DOMAINNAME` — **no** authelia middleware: remux has its own accounts, so the login
    endpoint is throttled per IP like jellyfin's; the Jellyfin-compatible API on that host is
    the whole product, so anything that needed a session would need a client change;
-   `pingvin.DOMAINNAME` — OIDC through authelia, deliberately, plus its public share links
    (share registration and unauthenticated shares are both off in its config);
-   `dispatcharr.DOMAINNAME/proxy/vod/**`, the XC endpoints (`get|player_api|panel_api|xmltv.php`,
    `/live|movie|series|timeshift/`) and the VOD artwork proxies
    (`/api/vod/{movies,series,episodes}/<id>/image`, `/api/vod/vodlogos/<id>/cache`) — `bypass`,
    because a player fetches them itself and cannot complete a redirect. The artwork pair matters:
    dispatcharr rewrites every poster to those image actions, so without them TiviMate got the
    portal's `302` and showed no posters at all (fixed 2026-11-29). They are the only `/api/`
    paths exempt, and both are `AllowAny` in the app, so only image bytes are public. Traversal
    still does not widen the API: traefik normalises the path before authelia matches, so
    `/proxy/vod/../api/vod/movies/` reaches the admin-gated detail endpoint, and everything else
    on that host is `group:admins`;
-   `scraper.DOMAINNAME/PLAY_PATH/{play,anime,pressplayz}/**` — the player routes, with **no**
    authelia middleware, because a `.strm` consumer cannot complete a redirect. `PLAY_PATH` is
    an unguessable segment carried by every `.strm` and manifest; without it the same paths
    fall through to the admins-only scraper router and redirect to the portal. Changing it
    rewrites the `.strm` files on the next container start;
-   `/.well-known/*` on the apex (matrix + OpenID discovery, for federation that does not
    exist yet) and the error-page catch-all, which answers any unknown Host.

Known gaps, currently deliberate rather than fixed:

-   `access_control.default_policy` is `one_factor`, and **no TOTP/WebAuthn is enrolled**
    (`totp_configurations` is empty), so a password alone opens the homepage, the dashboard,
    dispatcharr and bazarr. `two_factor` is the one-line policy change, but the second factor
    has to be enrolled first.
-   CrowdSec is disabled (above), so nothing bans abusive IPs at the edge. Authelia's
    regulation covers the portal; jellyfin and seerr rely on `middlewares-login-guard`
    (5/min per IP, `429`, no ban) for the same job. Re-enabling CrowdSec needs a whitelist for
    your own address and an exclusion for dispatcharr's artwork 404s.
-   Every container on the `traefik` network can still reach `dispatcharr:9191`, but the
    header is only honoured from traefik's `/32`, so a compromised sibling cannot assert
    `Remote-User: admin`. A dispatcharr-only network would close the reachability itself.
-   Images carry `latest`/`stable` tags (`jellyfin`, `caddy`, `dispatcharr`, `bazarr`,
    `error-pages`, `pingvin`, `gluetun`, `tailscale`), so any `pull` is an unreviewed upgrade.

## PressPlayZ library and the stream gateway

-   `pressplayz/pressplayz_library.py` sends `x-player-key` to VidNest. That key is a single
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
    same headers (`h`) so Jellyfin's segment fetches keep them.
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
-   Jellyfin hands the URL straight to the client: `PlaybackInfo` for a `.strm` item reports
    `Protocol: Http`, `Container: hls`, `SupportsDirectPlay: true`, no `TranscodingUrl`, and
    `Path` = the gateway's `/play/…` master. So the client fetches the ladder itself and its
    own ABR does the switching; nothing on the server picks a rendition unless the client asks
    for a transcode (a per-client bitrate limit will, and then there is nothing to switch).
    Verified 2026-11-29 with `POST /Items/<id>/PlaybackInfo` from the fulfiller container.
-   The top rung is not always playable at realtime: the 1080p Blues Brothers source measured
    ~0.5x. Offering it is fine (that is what makes an ABR player step down on its own) but it
    means a client may stall once before it drops, and `PRESS_MAX_HEIGHT=720` is the way back
    to the old behaviour if the box cannot carry the bitrate.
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
-   Jellyfin's remux path picks `0:0`, i.e. whatever variant is listed **first** in the master
    (upstream order, so the 4K rung), and never revisits it — that client gets one fixed
    quality with no ABR, which is why it cannot step down on a slow link. `PlaybackInfo`
    reporting a single 4K stream plus `method: Transcode` (`-codec:v copy` in the log) is that
    path; only sourcing a lower rung fixes it there.
-   That starved client is now **detected**: `SlowLinkMonitor` reads Jellyfin's `/Sessions` and
    watches `PlayState.PositionTicks` against wall clock (`PRESS_SLOW_RATIO`, default 0.85,
    sustained `PRESS_SLOW_CONFIRM`-times at `PRESS_SLOW_INTERVAL`, default 3 and 2 s). Pauses,
    seeks and jump-backs are rebased first, so only genuine starvation scores; measured on
    scripted traces it caught 0.4x in 6 s and a 10 s stall in 6 s, with a healthy, paused and
    seeked session all staying quiet. It scores only `Transcode`/`DirectStream` sessions — an
    idle DirectPlay client that never paused is indistinguishable from starvation.
-   **The poller is driven by this gateway's own traffic, not the clock**: `/play/` and `/p/`
    requests poke `note_activity`, and the thread parks on an `Event` once `PRESS_SLOW_IDLE`
    (20 s) passes with no request — no wakeups, no HTTP. Verified: with nothing playing,
    `polls` stays 0 and the process spent 0.000 s of CPU over 10 s idle; one `/p/` request
    starts polling and it stops again 20 s later. `/api/config` exposes `slow_links`
    (`enabled`, `polling`, `polls`, `errors`, current session ratios, last events). It needs
    `JELLYFIN_API_KEY` (already in `.env` for the fulfiller); no key means the monitor is off.
    Detection only logs — nothing stops or restarts a transcode yet.

## Remux and the catalogue addon

`president/remux` runs [Remux](https://github.com/lostb1t/remux), a Jellyfin-compatible server
that resolves a stream only when something is played. It holds no media: `${APP_ROOT}/remux` is
its SQLite database, logs and bundled web client. The catalogue and the streams come from two
places.

-   The library comes from Remux's **built-in TMDB addon**: `popular_*`, `top_rated_*` and
    `trending_*` for movies and series, enabled with `maxItems` (5,000 movies, 2,000 series)
    rather than its 100-item default. Items are `tmdb:<id>`. Its *catalogues* are the only ones
    enabled, so there is exactly one importer.
-   `catalog/` (service `pressplayz-catalog`) is no longer the catalogue. It is a Stremio addon
    registered at **priority 20** with `stream`, `subtitles` and `meta` only, so it answers as
    the gateway fallback: `https://scraper.DOMAINNAME/PLAY_PATH/play/movie/<tmdb>` (or
    `/play/tv/<tmdb>/<s>/<e>`), a gateway URL rather than a file. Its own catalogues are
    switched off explicitly.
-   **PenguPlay** (`pengu.uk`) is the preferred stream source, registered at **priority 0**
    from the personal addon URL in `PENGUPLAY_URL`. It is a Stremio addon with no public
    instance: the URL carries a per-account `auth_token` you get by signing in, so it is a
    secret and lives only in `.env`. Two things are required for it to work here:
    -   Cloudflare answers **403** to manifest requests without a browser-like User-Agent, and
        Remux's own client sends none — creating the addon failed with `502 Remote request
        failed`. The addon container therefore proxies `/penguplay/*` with a normal UA, and
        Remux is registered against `http://pressplayz-catalog:8791/penguplay/manifest.json`,
        not against pengu.uk.
    -   Playback has to go through the same proxy. Remux probes every stream with
        `jellyfin-ffmpeg` before offering it, and ffprobe's own fetch of a PenguPlay playlist
        comes back `502 Bad Gateway` — the whole title then fails with `500 stream probe
        failed — no usable streams found`, which Streamyfin shows as its error screen from
        2014-era Fury onward. So `stream` responses rewrite every `pengu.uk` URL to
        `http://pressplayz-catalog:8791/penguplay-media/<path>`, the proxy fetches it with the
        browser UA, and HLS playlists are rewritten on the way out so their URIs point back at
        the proxy. Verified in the container: `ffprobe` on a rewritten URL returns
        `format_name=hls` where the bare pengu.uk URL returned 502.
    -   Segments are not proxied. `/direct/external/resource/<base64>` URLs carry the real CDN
        URL inside the token, and fetching through them stalled ffprobe, so the proxy decodes
        the token and hands the CDN URL straight to the client (usually `*.shegu.net`).
    -   `httpRedirectStream` stays **off**. A stream URL on `pressplayz-catalog` is an internal
        host: a client redirected there cannot resolve it, so Remux relays the bytes itself
        (`serve_stream`). Verified: 16 sources for Fury, `playbackinfo` and
        `/videos/{id}/stream?static=true` answer 200, `master.m3u8` 200, a 1 KiB `Range`
        request 206; 30 sources for *Dune Part Two*.
    -   Upstream providers still break some titles on their own: *1883*, *100 Days of
        Deception* and *13 Reasons Why* episode sources answer `4XX`/`5XX` or cut the stream
        mid-header to ffprobe no matter what UA asks, so Remux reports 500 when nothing in the
        list probes. The proxy cannot fix that; movies sampled 6/6 and series with live
        providers (e.g. *12 Monkeys*, *1923*) play normally.
-   The addon's catalogue and metadata now exist only as a fallback, and are still served from
    an in-memory snapshot of Seerr's discover endpoints built in the background. That was not
    cosmetic while it was the importer: Remux's pager **stops at the first page that errors**,
    so one slow Seerr call truncated an import at 2,520 movies and 280 series.
-   Subtitles come from the addon's `subtitles` resource, which proxies
    `opensubtitles-v3.strem.io` by **IMDb id** (Remux keys subtitle lookups on IMDb, so `meta`
    carries `imdb_id`). English and Spanish only: the addon filters its own answers, and Remux
    is given `SubtitleLanguages: ["en","es"]` through `/system/configuration`, which is an
    **allow-list applied to every addon's tracks**, not a ranking hint. Verified through
    `/items/{id}/remotesearch/subtitles/{eng,spa,fre}`: 3 eng, 6 spa, **0 fre**.
-   `remux-init` (`president/remux/init.py`, one-shot, idempotent) completes the wizard,
    creates the admin, registers both addons, enables our catalogues and disables the bundled
    TMDB addon's **catalogues** (the addon stays for metadata and IMDb resolution — its import
    would duplicate ours and compete for TMDB's rate limit). It then runs the refresh tasks.
-   Live TV comes from Dispatcharr's Xtream API. `dispatcharr-init` creates the `remux` user
    with `user_level = 10` and `custom_properties.xc_password`; XC auth compares that property,
    **not** the Django password, and the playlist routes refuse a non-admin. Measured:
    6,259 channels and 89,640 EPG programmes imported.

Gotchas worth remembering before editing any of it:

-   The wizard DTOs (`StartupConfiguration`, `StartupUser`) are **PascalCase**, and serde
    ignores unknown fields. A lowercase body reports success and completes the wizard with no
    account, so every later login is `not found`. `remux-init` sends `Name`/`Password`.
-   `/scheduledtasks` returns a bare JSON **list**, not Jellyfin's `{Items: …}` envelope; the
    task run endpoint is `POST /scheduledtasks/running/{id}`.
-   The addon container serves one thread per pooled connection. `pids_limit` is 400 for that
    reason and idle connections time out after 60 s; at 100, connections were refused mid-import
    (`error sending request`) and the catalogue ended at 538 items.
-   An import is incremental and resumable: run **Refresh Library** again from the dashboard
    (or `POST /scheduledtasks/running/RefreshLibrary` with an admin token) and it fills in what
    is missing. Counts at the time of writing: 2,851 movies, 463 series, 278k episodes.
-   Remux calls TMDB for every imported item, so a cold import is paced by TMDB's rate limit
    and takes a while.
-   `AddonFetchTimeoutSecs` defaults to **5 s**. During an import every metadata request costs
    a Seerr round trip, and Remux cut our replies off mid-body (`premature end of input` at
    column 5927). `remux-init` raises it to 30 s.
-   A probed addon source still shows **no subtitle tracks** in `PlaybackInfo` even though
    remote search returns them and the allow-list is applied. Subtitles are fetched per probe
    candidate inside `StreamService`, so this is a Remux-side attachment issue, not the addon:
    check it again before promising subtitles in the player.

## Jellyfin API keys

- `X-Emby-Key` / `X-Emby-Token` do **not** authenticate against this Jellyfin
  (they return `401`). Use the `Authorization` header instead:

  ```bash
  curl -H 'Authorization: MediaBrowser Token="<key>"' \
      http://jellyfin:8096/System/Info
  ```

  The key lives in the `ApiKeys` table; `/Auth/Keys` lists it. This was verified
  on 2026-11-22, and it is why the fulfiller sends `Authorization`, not
  `X-Emby-Token`.

## Posters for the VOD library

`president/jellyfin/images/fetch_posters.py` queues a poster refresh for the 3,039 movies and
24 series that have none (most already carry a TMDB id). It currently achieves nothing for a
configuration reason, not a script one: both libraries have `EnableInternetProviders` `false`
with empty `ImageFetchers`, and the TMDB plugin holds an empty `<TmdbApiKey />`. Those live in
`${APP_ROOT}/jellyfin/config`, i.e. host state. Read
`president/jellyfin/images/README.md` before enabling them — the same switch also refetches
metadata, which would overwrite the titles dispatcharr imported for every `.strm` item.

## Host firewall

There is no `ufw`. Do not add one: `ufw enable` flushes the tables, taking docker's
`DOCKER-*` chains, tailscale's `ts-input`/`ts-forward` and the Oracle image's
`InstanceServices` metadata rules with it. The firewall is the file-based iptables ruleset the
Oracle image ships, loaded by `netfilter-persistent` (`/etc/iptables/rules.v4`,
`rules.v6`), and that file is the source of truth.

-   `rules.v4`: `INPUT` allows loopback, established traffic, icmp, `22/tcp` and jumps
    `ts-input` for tailscale; the last rule rejects everything else. There is deliberately no
    `80`/`443` rule — docker's DNAT sends published ports through `FORWARD`/`DOCKER`, never
    through `INPUT`, so adding them only widens what a host process could bind.
-   `rules.v6`: originally `-P INPUT ACCEPT` with no rules (the cloud image ships an empty
    file), i.e. wide open if the instance ever got a global IPv6 address. It now mirrors v4 —
    loopback, established, icmpv6, `tailscale0`, `22/tcp`, reject the rest — **plus** an
    `80`/`443` accept that v4 must not have; the reason is in the IPv6 section. Applied
    append-only in the live table so docker and tailscale chains are untouched.
-   `rpcbind` is masked. Nothing here mounts nfs/cifs, and port `111` was the only listener
    that nothing needed.
-   Changing these files does not change the live rules: `iptables-restore < file` (or
    `systemctl restart netfilter-persistent`) applies them. Test with `--test` first; a restore
    flushes the table, which is why the live edits were appended instead.

## IPv6

The instance has a global IPv6 address and serves the stack over it; traefik needed no change
(its entrypoints are `:80`/`:443`, so it already listens on `[::]`).

-   **OCI side, not tracked here.** The VCN and subnet have an IPv6 CIDR, the VNIC an address,
    the subnet route table `::/0` → internet gateway, and the security list ingress `tcp 80,443`
    and ICMPv6 from `::/0`. The list as shipped had two **stateless** allow-all rules; they are
    gone, so every row is stateful, and the egress list keeps an allow for `::/0`. A missing
    egress rule is the failure worth recognising: the host's own outbound v6 times out even
    though `ip -6 route get` picks the right source address, and an inbound connection dies at
    the SYN-ACK, which looks like traefik is broken. Verified 2026-11-29 — `curl -6
    https://ipv6.icanhazip.com` on the host returns the host's own address.
-   ICMPv6 must stay open in both the host rules and the security list: packet-too-big and
    unreachable are what path MTU discovery runs on, and the VNIC carries `mtu: 9000` against a
    1500-byte internet.
-   `/etc/netplan/60-ipv6.yaml` pins `/64` of the address OCI assigned to the VNIC (the
    `ipv6Addresses` entry in the instance's VNIC details — not reproduced here) and a static
    default route via the VCN router's link-local address, the one `ip -6 route show default`
    prints as `via` right after the address is attached. The address is static on purpose:
    SLAAC would derive its own interface id, and the VCN drops packets sourced from an address
    it did not assign.
-   `accept_ra` cannot be relied on here: with `net.ipv6.conf.all.forwarding=1` (the exit node)
    systemd-networkd holds `net.ipv6.conf.enp0s6.accept_ra` at 0 (`all` is 1), so a
    `net.ipv6.conf.enp0s6.accept_ra=2` sysctl drop-in (tried, then removed) is overridden. An
    RA-derived default route can appear and then expire with its lifetime; the static route
    (`metric 1024 onlink`) is the one guaranteed to stay, and without it the address has no way
    out.
-   **v6 peers lose attribution.** Docker publishes v4 ports with DNAT, so the packet never
    enters `INPUT` and the peer address survives. There is no v6 DNAT (the container networks
    are IPv4-only), so the kernel hands v6 connections to `docker-proxy`'s `[::]` listener and
    traefik sees the docker bridge gateway — inside its trusted range. Every v6 client therefore
    shares one rate-limit bucket and its `X-Forwarded-For` is trusted (authelia still ignores
    it). Giving the daemon IPv6 container networks, so v6 is DNAT'd too, is what would fix it.
-   Jellyfin: the `disable_ipv6` sysctls are gone now that the host has a v6 address. The
    container itself is still IPv4-only, so an AAAA connect fails in milliseconds instead of
    burning the HttpClient timeout the sysctls were working around.
-   Cloudflare: `AAAA` records for the apex host and its wildcard, pointing at the VNIC address
    and DNS-only like the existing `A` records.

Bazarr cannot fill this catalogue: it recovers embedded tracks only and manages what
Sonarr/Radarr index, and every free web provider except Subf2m wants an account or answers
403/404. `president/jellyfin/subs/` therefore holds a one-off backfill that drives Subf2m
through jellyfin's own downloader. Nothing there is wired into compose — it is three scripts
plus a README with the run order, the API-key setup, the stop/resume commands and the measured
rates. Read that README before re-running anything.

-   Subf2m (and every subbuzz provider) searches by **IMDb id**, and the library is TMDB-only,
    so `resolve_imdb.py` has to run first. It fills `BaseItemProviders(ProviderId='Imdb')`,
    which is where jellyfin keeps provider ids and where an item refresh will not wipe them;
    episodes inherit the series' id. The ids come from IMDb's keyless suggestion endpoint, not
    Wikidata — Wikidata maps titles to the wrong film.
-   `fetch_subs.py` needs a key in the `ApiKeys` table **plus `docker restart jellyfin`**, the
    table is read at startup. Admin endpoints (`/Plugins`, `/ScheduledTasks`) stay 401 even
    with a good key, so it only uses `Items/{id}` and `Items/{id}/RemoteSearch/Subtitles`.
-   Judge progress by files or by the media-source list, never by the DB: `MediaStreamInfos`
    rows for external subtitles are transient. A `204` from the download means the file was
    written, not that the client will offer it — that is `GET /Users/{uid}/Items/{id}`
    reporting `English - SUBRIP - External`.
-   Host state it depends on: subbuzz's `EnableSubf2m` and `MinScore=20` (Subf2m scores low),
    one `RequirePerfectSubtitleMatch=false` in `root/default/Shows/options.xml` (a duplicated
    element silently drops settings), and `SaveSubtitlesWithMedia=false` because the VOD tree
    is read-only.
-   Limits worth knowing before promising coverage: Subf2m has no per-season page for every
    show — Attack on Titan S1 gets zero candidates while S02/S03 work — about a fifth of titles
    never resolve an IMDb id, and addic7ed crashes subbuzz 1.5.1 internally. Throughput is
    ~17 items/min at 3 workers, i.e. ~9 days for all 222k items; more workers makes Subf2m
    return nothing for concurrent searches of one series.

## Exit node

The exit node runs with `network_mode: host` and `TS_USERSPACE=false`: userspace networking
cannot forward packets, so it cannot act as an exit node. It needs `NET_ADMIN`, `NET_RAW`,
`/dev/net/tun` and the host's `/lib/modules` (tailscaled creates its own iptables chains for
forwarding, and without the modules it logs `modprobe: can't change directory` and every
packet is dropped), plus a Tailscale auth key. Advertising is not enough — the machine has to
be approved in the tailnet, and the exit-node route enabled, before clients can select it.
Until the machine is approved the container exits and restarts in a loop; that is the image's
auth flow, not a crash.

Forwarding is a host sysctl, not a container setting: `/proc/sys` is read-only inside the
container, and the node shares the host's netns, so `net.ipv4.ip_forward` and
`net.ipv6.conf.all.forwarding` come from `/etc/sysctl.d/99-tailscale-exit-node.conf` on the
host. With IPv6 forwarding off, tailscaled reports `Subnet routing is enabled, but IP
forwarding is disabled` and the node stays at `ExitNodeOption: false` — advertising
`0.0.0.0/0` and `::/0` in prefs is not enough for it to be offered. That drop-in is host
state and is not tracked here; recreate it on a fresh host before approving the node.

## Deploying

Both hosts deploy from this repository:

```bash
git pull --ff-only
cd president        # or media
docker compose config -q
docker compose up -d --remove-orphans
```

`--remove-orphans` matters when a service is deleted from a compose file: otherwise its
container keeps running and still holds its ports.

## Verifying

```bash
docker compose ps --format '{{.Name}}|{{.Status}}'
curl -sI https://<host> --resolve <host>:443:127.0.0.1    # no -k: a bad cert must fail
curl -s https://auth.<domain>/api/health
docker compose exec crowdsec cscli bouncers list
docker compose logs --tail=50 <service>
```

`--resolve` with the hostname is the honest check: it exercises the real router, the real
certificate and the real middleware without needing public DNS. Omitting `-k` is deliberate —
with TLS handshakes failing due to a missing certificate, the symptom is `000`, not an error
page.

## Reporting the result

After a change, finish with a short account of what actually happened, so the state of the
repository and the hosts is never a mystery:

-   which files changed and why (one line each, not a tool-call log);
-   the commands that verified it, and what they returned;
-   what was deliberately left alone, and anything still blocked, with the reason;
-   anything the reader has to do themselves (approve a tailnet node, add a key, open a port).

Do not describe a check as passing if it was not run, and do not narrate steps that were
abandoned — say what the end state is.
