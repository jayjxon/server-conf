# What is public

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## What is public

Only `traefik` publishes ports (80/443); every other container uses `expose`, so nothing is
reachable except through a router. Everything the internet can reach without a session:

-   `open.DOMAINNAME` — the portal itself, by necessity: the login page, the OAuth source
    callback, the flow endpoints and `/outpost.goauthentik.io/*`. There is no password to guess
    (GitHub is the only source) so the usual credential-stuffing surface does not exist, but the
    page is the one thing that must answer without a session;
-   `watch.DOMAINNAME` — **no** forward-auth middleware outside `/admin`: remux has its own
    accounts, so the login endpoint is throttled per IP; the Jellyfin-compatible API on that
    host is the whole product, so anything that needed a session would need a client change;
-   `pingvin.DOMAINNAME` — OIDC through authentik, deliberately, plus its public share links
    (share registration and unauthenticated shares are both off in its config);
-   `games.DOMAINNAME` — GameVault, no forward-auth middleware: it runs its own authentik OIDC
    login (provider `gamevault`) and its desktop/API clients use bearer tokens. Local
    registration and username/password login are disabled, and only an authentik identity can
    reach the library; `/api/status` is public for the healthcheck;
-   `connect.DOMAINNAME` — headscale, no forward-auth middleware: the Tailscale protocol cannot
    complete a portal redirect, and nodes authenticate with OIDC through authentik instead;
    `/health` and `/key` answer without a session, everything else needs a node key;
-   `dispatcharr.DOMAINNAME/proxy/vod/**`, the XC endpoints (`get|player_api|panel_api|xmltv.php`,
    `/live|movie|series|timeshift/`) and the VOD artwork proxies
    (`/api/vod/{movies,series,episodes}/<id>/image`, `/api/vod/vodlogos/<id>/cache`) — on a
    second, public router, because a player fetches them itself and cannot complete a redirect.
    The artwork pair matters: dispatcharr rewrites every poster to those image actions, so
    without them TiviMate got the portal's `302` and showed no posters at all (fixed 2026-11-29).
    They are the only `/api/` paths exempt, and both are `AllowAny` in the app, so only image
    bytes are public. That router also strips any incoming `X-authentik-username` and is ordered
    above the gated one. Traversal still does not widen the API: traefik normalises the path
    before the routers match, so `/proxy/vod/../api/vod/movies/` lands on the gated router;
-   `scraper.DOMAINNAME/PLAY_PATH/{play,anime,library}/**` — the player routes, with **no**
    forward-auth middleware, because a `.strm` consumer cannot complete a redirect. `PLAY_PATH`
    is an unguessable segment carried by every `.strm` and manifest; without it the same paths
    fall through to the gated scraper router and redirect to the portal. Changing it rewrites
    the `.strm` files on the next container start;
-   `scraper.DOMAINNAME/PLAY_PATH/penguplay-media/**` — the catalogue addon's media proxy, public
    for the same reason: `/Videos/{id}/stream.hls?Static=true` answers with a master playlist
    that carries the addon's stream URL **verbatim**, and that is the path iOS Safari takes for
    direct play, so a `catalog:8791` URL in it is unplayable (fixed 2026-11-30 — it broke
    playback on iOS only, because clients that can't play HLS are handed `master.m3u8` and get
    segments from remux itself instead). Only playlists and stream bytes live there; the
    manifest, meta and catalogues stay container-only. The rest of the capability is the opaque
    upstream path, not `psig` — removing the signature still returns the playlist;
-   `/.well-known/*` on the apex (matrix + OpenID discovery, for federation that does not
    exist yet) and the error-page catch-all, which answers any unknown Host.

Known gaps, currently deliberate rather than fixed:

-   There is exactly one identity and it is the GitHub account: no second user, no password, no
    second factor in authentik itself. The stack's security is therefore that GitHub account's —
    **2FA on GitHub is the whole second factor**, and losing the account means editing the
    blueprint. A `PolicyBinding` restricting the forward-auth applications to the group would be
    defence in depth only, and the proxy serializer has no `policies` field, so it is not there.
-   There is no IP-banning layer at the edge (CrowdSec was removed), so nothing bans abusive
    IPs at the edge. authentik has its own brute-force protection and the portal has no
    password to guess; remux relies on `middlewares-login-guard` (5/min per IP, `429`, no ban)
    for the same job.
-   Every container on the `traefik` network can still reach `dispatcharr:9191`, but the
    header is only honoured from traefik's `/32`, so a compromised sibling cannot assert
    `X-authentik-username: jayjxon`. A dispatcharr-only network would close the reachability
    itself. The same holds for the other gated apps: they are reached through traefik, and
    authentik's identity headers are only produced by the outpost.
-   Images carry `latest`/`stable` tags (`caddy`, `headscale`, `error-pages`, `pingvin`,
    `gluetun`, `tailscale`), so any `pull` is an unreviewed upgrade. Dispatcharr was one of
    them: its `latest` moved to a build that fixed Jellyfin's tuner probe and the running
    container never saw it, so it is digest-pinned now.
