# Dispatcharr

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Dispatcharr

-   The image is pinned by digest to 0.34.1 (build 20261117232533), because that is
    where #1899 (`4c9da231`) started answering HEAD on `live/<user>/<pass>/<id>` and
    `/proxy/ts/stream/<id>`: `401`/`404` with `Allow: GET, OPTIONS, HEAD` instead of a
    `405`. That HEAD is exactly what Jellyfin's tuner probes before it enables a channel,
    so an older image leaves a 24/7 channel dead in Jellyfin while it still plays in
    dispatcharr's own player. Bump the digest deliberately, and on the host
    `docker compose pull dispatcharr` before `up -d`: `up -d` reuses an image that is
    already there.
-   It keeps no login of its own. The router carries authentik's forward-auth **plus** a
    headers middleware that sets `X-authentik-username`; dispatcharr's `reverse_proxy_auth`
    CoreSettings row names that header and its SPA calls `POST /api/accounts/auth/proxy-login/`
    on load to swap it for a JWT.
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
-   Because everyone arrives as that one account, the only identity that can reach the app is
    the GitHub-backed user: another account cannot exist (no enrollment flow), so there is no
    "other user" to refuse.
-   The provider's 24/7 channels probe slowly: the upstream takes ~8s to connect and ffprobe
    needs another ~12–14s before it reports stream info (H.264 + E-AC3 + a private-data
    track, against ~1s for a normal news channel). Remux probes before playback and kills
    ffprobe at `ProbeTimeoutSecs` (20s by default), so the first play after idle used to fail
    with `stream probe failed — no usable streams`. That is why the same channel plays in
    dispatcharr's own player, which just consumes the TS. Both ends are raised by the init
    scripts: remux's `ProbeTimeoutSecs` to 60 in `president/remux/init.py`, and
    dispatcharr's `channel_shutdown_delay` to 60s in `dispatcharr-init`, the latter because
    at the 0s default the channel is torn down between the probe's close and playback's
    reopen and the reopen gets a `503` (`Teardown or pending shutdown`).
-   Three more proxy settings are floors `dispatcharr-init` raises, guarded like the delay
    so a value raised in the UI stays: `connection_timeout` to 25s, `stream_startup_timeout`
    to 20s, `max_retries` to 5 and `stream_retry_timeout` to 5. At the 10s connection
    default that provider's healthy 8–15s stutter reads as `Stream unhealthy … no data for
    10.3s` and fires a health switch that restarts the upstream reader; at the 8s startup
    default it asks for a switch `after 8.0s with no startup data` on a stream that then
    works. `new_client_behind_seconds` is **not** set there: it is how far behind live a new
    client starts, so it is also exactly how much every reconnect replays — 30s (default 5)
    replayed 33.7s of already-watched content on a reconnect (measured 2026-12-04), and the
    cushion cannot exceed `redis_chunk_ttl` (60s), past which a client starts at the oldest
    retained chunk instead. Lowered to 15 by hand; 0 removes the repeat and the cushion.
