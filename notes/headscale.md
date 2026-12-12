# Headscale and Headplane

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Headscale

`president/headscale` is the tailnet's control server on `connect.DOMAINNAME`.

-   TLS ends at traefik: headscale listens on plain HTTP `:8080`, and its `metrics` and `gRPC`
    listeners bind to loopback inside the container. Nothing is published.
-   Login is OIDC through authentik — `issuer https://open.DOMAINNAME/application/o/headscale/`,
    client id `headscale`, redirect `https://connect.DOMAINNAME/oidc/callback`. The client is in
    the same blueprint as the rest, so there is no second place to configure it; there is one
    authentik user, so there is one tailnet user too.
-   The blueprint has to set `grant_types` on that client (and on pingvin's). Omitted, the
    provider is created with an **empty** array, and authentik rejects the authorize call with
    `invalid_request` — the log line is `Invalid grant_type for provider` and headscale shows it
    as `OIDC authentication failed code=403` on `/oidc/callback`. Re-apply with
    `docker compose up -d authentik-init` after changing it; the blueprint updates the existing
    row rather than creating a second one.
-   `oidc.only_start_if_oidc_is_available` is **false**: headscale boots even when authentik is
    down and the discovery failure only shows on a login attempt.
-   The config is a compose config, so `${...}` is interpolated at `up` time. A changed value
    needs `docker compose up -d --force-recreate headscale`, not a restart.
-   State lives in `${APP_ROOT}/headscale`: sqlite, the noise key, the DERP key and the CLI
    socket. Losing it unregisters every node, because `server_url` is baked into each
    registration.
-   There is no *embedded* DERP relay (the headscale container relays nothing), but a custom
    one is the only advertised relay — see "DERP relay" below. The public
    map alone was not enough: nodes on filtered networks (school wifi running a Fortinet
    that blocks `*.tailscale.com`) had no relay to fall back on at all.
-   **DERP relay** (`president/derp/`): the official `derper` built from a pinned Tailscale
    release, reached as `derp.${DOMAINNAME}` on the normal HTTPS port. Traefik does SNI
    *passthrough* on `websecure` (a TCP router with `tls.passthrough`), so TLS terminates at
    derper itself — the DERP upgrade/hijack never goes through traefik's HTTP proxy. Derper
    uses the wildcard certificate traefik already holds: `cert-sync.sh` (installed on the
    host as `/usr/local/bin/derp-cert-sync.sh`, run weekly by the `derp-cert-sync.timer`)
    extracts the `*.<domain>` pair from traefik's ACME storage into
    `${APP_ROOT}/derp/certs/<host>.{crt,key}` and restarts the container only when it changed
    (derper loads the pair once at startup).
-   Advertising it: `president/headscale/compose.yaml` mounts a `derp-map` compose config at
    `/etc/headscale/derp.yaml` (region 900, code `pres`, `derpport: 443`, `stunport: 3478`)
    and lists it under `derp.paths` with `derp.urls` **emptied on purpose**: clients stick to
    their chosen home DERP even when it is unreachable instead of trying another region (a
    phone on school wifi never attempted `pres` while Tailscale's public regions were offered,
    although `derp.${DOMAINNAME}` loaded fine in its browser), so `pres` is the only region in
    the map and relay traffic has nowhere else to go. The accepted trade is no public fallback
    if derper is down — derper and headscale share this host, so that coincides with the control
    server being down. The DNS `A` record for `derp.${DOMAINNAME}` is **manual** (one Cloudflare
    API call, DNS-only — DERP is not HTTP, so no proxy): it is not created by any automation in
    this repo, the same caveat as the game-server records.
-   Ports: TCP needs nothing new (443 is already published and passed through by SNI). STUN is
    UDP `3478`, published by the container and needed in OCI's security list as an ingress rule
    from anywhere — without it the relay still works, but clients can't measure it (`tailscale
    netcheck` shows the region with a blank latency) and endpoint discovery loses a source.
-   Host state that must be recreated on a fresh host: the mesh key at
    `${APP_ROOT}/derp/state/derp-mesh.key` (derper exits without an existing file — generate
    with `openssl rand -hex 32`, 0600), the extracted certs above, the cert-sync script/timer,
    and the DNS record. Verify with `curl https://derp.${DOMAINNAME}/` (derper's homepage,
    200) and `tailscale netcheck` on any node (the `pres` region gets a latency).
-   MagicDNS uses `ts.DOMAINNAME`, deliberately not a parent of `connect.DOMAINNAME`, which
    headscale refuses; nodes resolve as `<node>.ts.DOMAINNAME`.
-   `policy.hujson` is bind-mounted read-only next to the config. It exists for `tagOwners`: a
    preauth key minted with `--tags` is refused (`requested tags [tag:internal] are invalid or
    not permitted`) unless the tag has an owner. The ACL in the file is the default, accept-all.
-   A tag rides on the **key**, never on the node: since 0.28 headscale rejects any
    preauth-key registration whose client also sends `--advertise-tags`, with the same
    misleading tag error. `TS_EXTRA_ARGS` therefore carries only `--login-server`.
-   The home ingress nodes (`home/traefik/compose.yaml`) log into
    `https://connect.ROOT_DOMAINNAME`, one with a `tag:internal` key and one with `tag:external`.
    Changing their `--login-server` or `TS_AUTHKEY` needs
    `docker compose up -d --force-recreate internal-tailscale-node` on the home host.
-   The CLI is `docker compose exec headscale headscale …` and talks over the unix socket in the
    data dir, so no API key and no port are involved.
-   `preauthkeys create --user` takes the **numeric** id from `headscale users list` (the flag
    is `uint` in 0.29), not the username — `--user jayjxon` fails with `strconv.ParseUint`.
    `preauthkeys expire` takes `--id`, not `--identifier`, and `preauthkeys list` has no
    `--user` filter.

## Headplane (headscale's admin UI)

`president/headplane` serves `https://headplane.DOMAINNAME/admin`; headscale ships no UI of its
own. The docker image is pinned to `0.8.2` and needs headscale >= 0.27 (it reads `/version`).

-   The gate is the existing `middlewares-authentik@file` forward auth, and headplane is told to
    trust what it produces: `server.proxy_auth` reads `X-authentik-username` and requires no
    session of its own, so there is no second login and no API key pasted into a browser.
    `allowed_cidrs` is the traefik network, the only source a request can arrive from; a sibling
    container on that network could still assert the header, the same residual risk dispatcharr
    documents. Traefik overwrites the header from the outpost's answer, so a client cannot.
-   proxy auth is a server-side identity, so every headplane call uses `headscale.api_key`.
    Mint one with `headscale apikeys create --expiration 365d`; it expires silently a year later
    and the UI then answers 500s until a new key is in `.env` and the container recreated.
-   That key is a `${...:?}` in the compose file, so **every** compose command fails to
    interpolate until it is in `.env` — including the `headscale apikeys create` that would
    make one. Mint the first key with `docker exec headscale headscale apikeys create …`
    (plain docker, no compose parsing), then write it to `.env`.
-   The UI lives under `/admin` by design (`server.base_url` must not include the prefix). The
    bare host is a separate, ungated router that only redirects `/` to `/admin`.
-   `server.data_path` is `${APP_ROOT}/headplane`, so the session cookie secret in `.env` must
    stay put across recreates or every browser is logged out.
-   Config is a compose config: a changed `HEADPLANE_*` value needs
    `docker compose up -d --force-recreate headplane`.
