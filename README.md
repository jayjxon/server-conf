# server-confs

The docker compose configurations for my extremely hacky and messy server setup.

## What's in here?

The VPS (from here on referred to as president) runs on an Oracle Cloud Free Tier machine,
and is pretty much only used for exposing the services I run on my local machine to the internet.

On the VPS (president), I have the following services running:

-   [x] Traefik
-   [x] Authentik
-   [x] Homepage
-   [x] Dispatcharr
-   [x] Headscale
-   [x] Pingvin Share
-   [x] GameVault
-   [x] pyLoad-ng
-   [x] Static site
-   [x] Remux, library/stream gateway and catalogue
-   [x] Captiond
-   [x] Recall
-   [x] OpenCode MCP endpoint
-   [x] Pterodactyl panel (+ Wings on the host)
-   [x] Tailnet exit node and DERP relay
-   [x] SideStore reflector
-   [x] Wake-bastion endpoint

The local/home stack (`home/`) is **parked** — its files are kept for reference
but it is not currently deployed:

-   [ ] Traefik
-   [ ] qbittorrent (& gluetun)
-   [ ] aria2
-   [ ] Sonarr
-   [ ] Radarr
-   [ ] Prowlarr
-   [ ] flaresolverr
-   [ ] cross-seed

## Repository layout

-   `president/` — the public VPS stack (traefik, authentik, homepage, remux, dispatcharr,
    pingvin, gamevault, pyload, static, headscale, exit node, derp, captiond,
    recall, mcp-opencode, sidestore-vpn, pterodactyl, wol,
    library/gateway/catalogue)
-   `home/` — the parked home server stack (traefik + tailscale nodes, *arrs,
    qbittorrent/gluetun, aria2, cross-seed)
-   `home/bastion/` — the NixOS bastion's own config and its compose stack (traefik, the
    edge for `*.home.DOMAINNAME`; tailnet-only)
-   `common/` — socket proxy and traefik definitions shared by both stacks
-   `notes/` — topic notes for agents; everything outside `president/` and `home/` at the
    top level is docs

## Before you deploy

Everything in this section has to be done once, in order, before the first
`docker compose up -d`.

### 0. Host requirements

-   Docker Engine with Compose v2 (`docker compose version` must work). The configs
    use `include:`, which needs Compose >= 2.20.
-   **president**: a public IP with **TCP 80 and 443** reachable. 80 is only used for the
    http -> https redirect; certificates are issued with the Cloudflare **DNS-01** challenge.
    On Oracle Cloud this also means opening 80/443 in the **VCN security list**: the stock
    image's nftables chain only accepts 22, and published container ports are DNATed past
    that chain, so a closed security list looks like a silent connection timeout.
-   **home**: `/dev/net/tun` must exist and the host must allow `NET_ADMIN` (needed by
    `gluetun` and by both tailscale nodes). The president exit node needs `/dev/net/tun` and
    `NET_ADMIN` as well.
-   A Cloudflare API token with `Zone -> DNS -> Edit` and `Zone -> Zone -> Read` on the zone.
-   DNS records (A/AAAA to the VPS): `DOMAINNAME` (apex), `open.DOMAINNAME`,
    `traefik.DOMAINNAME`, `watch.DOMAINNAME`, `pingvin.DOMAINNAME`, `connect.DOMAINNAME`,
    `dispatcharr.DOMAINNAME`, `scraper.DOMAINNAME`.
    For home: `DOMAINNAME` (`home.domain.tld`) and `INTERNAL_DOMAINNAME`
    (`home.internal.domain.tld`) must resolve to the external / internal tailnet addresses.
-   The VPS needs no GPU: remux only probes and relays streams, and the request tree lives
    in `${APP_ROOT}/media`.

### 1. Create the env files

Each stack reads its own `.env` next to the compose file (git-ignored):

```bash
cd president && cp example.env .env
cd ../home && cp example.env .env
```

#### president/.env

| Variable | Required | Notes |
| --- | --- | --- |
| `PUID` / `PGID` | yes | uid/gid every service runs as; owns `APP_ROOT` |
| `TZ` | yes | e.g. `America/New_York` |
| `DOMAINNAME` | yes | bare domain, no scheme or slashes |
| `APP_ROOT` | yes | absolute path to the private app data on the VPS |
| `CF_API_EMAIL` | yes | Cloudflare account email |
| `CF_DNS_API_TOKEN` | yes | token described above |
| `DISPATCHARR_SECRET_KEY` | yes | Django signing key, 50+ random alphanumerics (`openssl rand -hex 32`) |
| `DISPATCHARR_SSO_USER` | no | dispatcharr user everyone signs in as, defaults to `jayjxon` |
| `AUTHENTIK_SECRET_KEY` | yes | authentik's signing key, 50+ random chars (step 3) |
| `AUTHENTIK_POSTGRESQL_PASSWORD` | yes | password of authentik's own postgres (step 3) |
| `AUTHENTIK_GITHUB_CLIENT_ID` | yes | the GitHub OAuth app's client id (step 3) |
| `AUTHENTIK_GITHUB_CLIENT_SECRET` | yes | the GitHub OAuth app's client secret (step 3) |
| `AUTHENTIK_ADMIN_EMAIL` | no | email on the admin account, defaults to a GitHub noreply address |
| `AUTHENTIK_DISCORD_CLIENT_ID` | no | Discord OAuth2 client id, enables the Discord button (step 3) |
| `AUTHENTIK_DISCORD_CLIENT_SECRET` | no | the same application's client secret |
| `PINGVIN_OIDC_CLIENT_SECRET` | yes | client secret handed to pingvin, generated in step 3 |
| `GAMEVAULT_DB_PASSWORD` | yes | GameVault PostgreSQL password, generated in step 3 |
| `GAMEVAULT_OIDC_CLIENT_SECRET` | yes | client secret for the authentik `gamevault` provider, generated in step 3 |
| `GAMEVAULT_IGDB_CLIENT_ID`, `GAMEVAULT_IGDB_CLIENT_SECRET` | no | optional IGDB metadata credentials; empty disables the provider |
| `PYLOAD_ADMIN_PASSWORD` | yes for pyLoad | password set for pyLoad's `pyload` account after first start; see `notes/pyload.md` |
| `HEADSCALE_OIDC_CLIENT_SECRET` | yes | oidc secret for the tailnet control server (step 7) |
| `HEADPLANE_COOKIE_SECRET` | yes | 32 chars, signs the admin UI's session (step 7) |
| `HEADPLANE_HEADSCALE_API_KEY` | yes | `headscale apikeys create`, what the admin UI calls headscale with (step 7) |
| `UPTIME_KUMA_SLUG` | no | extra homepage widget |
| `HEADSCALE_EXIT_NODE_AUTHKEY` | only for the exit node | headscale preauth key tagged `tag:exit`, see the exit node section |
| `HEADSCALE_SIDESTORE_AUTHKEY` | only for the SideStore reflector | untagged headscale preauth key, see the SideStore section |
| `WOL_DEVICE_TOKEN`, `WOL_ADMIN_TOKEN` | yes for the wake page | two distinct 32+ char tokens (`openssl rand -hex 32`), see the Wake bastion section |
| `WOL_SERVICE_URL`, `WOL_BROKER_IP`, `WOL_TOKEN` | for `wake_bastion.py` | polling URL, ESP32 broker tailnet IP and shared secret |
| `MCP_OIDC_CLIENT_SECRET`, `MCP_JWT_SIGNING_KEY`, `OPENCODE_URL` | for MCP | see `notes/mcp-opencode.md` |
| `RECALL_AUTH_SECRET`, `RECALL_TOKEN_ENCRYPTION_KEY`, `RECALL_ADMIN_USERNAMES` | for Recall | see `notes/recall.md` |

Generate the authentik secrets:

```bash
echo "AUTHENTIK_SECRET_KEY=$(openssl rand -hex 50)" >> .env
echo "AUTHENTIK_POSTGRESQL_PASSWORD=$(openssl rand -hex 32)" >> .env
```

The GitHub OAuth app's two values and `AUTHENTIK_ADMIN_EMAIL` are filled in step 3, and so are the
the Discord ones if you want that button.

#### home/.env

| Variable | Required | Notes |
| --- | --- | --- |
| `PUID` / `PGID` | yes | uid/gid every service runs as |
| `TZ` | yes | used by every container |
| `DOMAINNAME` | yes | public name of the home stack |
| `INTERNAL_DOMAINNAME` | yes | tailnet-only name for the internal routes |
| `ROOT_DOMAINNAME` | yes | the president domain |
| `APP_ROOT` | yes | absolute path to app data on the home host |
| `DATA_MOUNT_DIR` | yes | where the media library lives |
| `QBITTORRENT_INCOMPLETE_MOUNT` | yes | scratch space for incomplete torrents |
| `TORRENT_PORT` | yes | port forwarded by gluetun for torrent traffic |
| `TP_THEME` | yes | theme.park theme name for the *arrs |
| `WIREGUARD_PROVIDER`, `WIREGUARD_PRIVATE_KEY`, `WIREGUARD_ADDRESSES`, `WIREGUARD_PRESHARED_KEY`, `WIREGUARD_SERVER_CITIES` | yes | gluetun VPN config |
| `CF_API_EMAIL`, `CF_DNS_API_TOKEN` | yes | the home traefik also gets its cert via DNS-01 |
| `ARIA2_RPC_SECRET` | yes | generate, see below |
| `HEADSCALE_INTERNAL_AUTHKEY`, `HEADSCALE_EXTERNAL_AUTHKEY` | yes, see step 5 | pre-auth keys for the two tailscale ingress nodes |

```bash
echo "ARIA2_RPC_SECRET=$(openssl rand -base64 60 | tr -d '\n')" >> .env
```

`home/example.env` also carries optional `LOG_LEVEL`, `LOG_HTML` and `CAPTCHA_SOLVER`
for flaresolverr.

### 2. Create the data directories

Docker will create missing bind-mount sources as root-owned directories, which then breaks
the services that run as `PUID`. Create them up front.

president:

```bash
cd president && . ./.env
mkdir -p "$APP_ROOT"/{traefik/{data,logs},authentik/{media,certs,blueprint-state,postgres,redis},homepage/logs,media,library,dispatcharr/{data,vods},pingvin/{data,images,uploads/uploads},gamevault/{files,media,config,logs,plugins,db,staging},pyload/config,headscale,headplane,tailscale/{data,cache},recall/{data,web},mcp-opencode/data,sidestore-vpn/tailscale-state,pterodactyl}
chown -R "$PUID:$PGID" "$APP_ROOT"
```

home:

```bash
cd home && . ./.env
mkdir -p "$APP_ROOT"/{aria/{data,session},cross-seed/{config,torrents},prowlarr/config,qbittorrent/config,radarr/{config,scripts},sonarr/{config,scripts},tailscale-internal/state,tailscale-external/state,traefik-tailscale/{data,logs},traefik-external/{data,logs}}
mkdir -p "$DATA_MOUNT_DIR" "$QBITTORRENT_INCOMPLETE_MOUNT"
chown -R "$PUID:$PGID" "$APP_ROOT" "$DATA_MOUNT_DIR" "$QBITTORRENT_INCOMPLETE_MOUNT"
```

Notes:

-   `${APP_ROOT}/authentik` holds authentik's own state: `postgres` (the database), `redis`
    (cache and sessions), `media` (generated icons and uploaded files) and `certs` (the signing
    keypair it generates on first start). All of it is host state, none of it is in the repo.
-   `${APP_ROOT}/traefik/data` holds `acme.json`; traefik creates it with `0600` itself.
-   `${APP_ROOT}/dispatcharr/data` is everything dispatcharr owns — its postgres and redis
    run inside the container, so nothing else on the host or network is needed.
-   `${APP_ROOT}/recall/{data,web}` hold the SQLite database and prebuilt PWA; the WOL
    service, Pterodactyl, SideStore and MCP state live in their own directories.

### 3. Configure authentik

Authentik is the identity provider, and its whole configuration is in the repo,
`president/authentik/blueprints/`, mounted read-only at `/blueprints/custom` and applied on
start. Nothing here is configured by clicking: `10-stack.yaml` states the group, the two users,
the GitHub source, the login stage, the brand, the pingvin and GameVault OIDC clients, one
forward-auth provider per gated host and the assignment to the embedded outpost. `20-discord.yaml`
adds the second source, and `authentik-init` applies it only once
`AUTHENTIK_DISCORD_CLIENT_ID` is set.

The login is **GitHub only**, plus Discord once it is configured:

-   the identification stage has no user fields and no password stage, so the page renders the
    GitHub button and nothing else — there is no username/password form to attack;
-   the source matches on username and has **no enrollment flow**, so GitHub account `jayjxon`
    maps onto the user the blueprint creates, and any other GitHub account is refused rather
    than provisioned;
-   that user is in `authentik Admins` and is a superuser, so it is the admin of authentik and
    of everything behind forward auth. There is no recovery flow, so losing access to the GitHub
    account means editing the blueprint by hand;
-   no other account is declared. Discord is admin-managed instead: add people in the UI
    (*Directory → Users → Create*) with the email their Discord account carries, and the source
    (`user_matching_mode: email_link`) signs them in as that user. It has **no enrollment flow**
    either, so an email matching nobody is refused — nobody can sign themselves up.

Create the OAuth app at <https://github.com/settings/developers> → *New OAuth App*:

| Field | Value |
| --- | --- |
| Application name | anything, e.g. `president` |
| Homepage URL | `https://open.DOMAINNAME` |
| Authorization callback URL | `https://open.DOMAINNAME/source/oauth/callback/github/` |

Then put its two values in `president/.env` as `AUTHENTIK_GITHUB_CLIENT_ID` and
`AUTHENTIK_GITHUB_CLIENT_SECRET`.

For the optional Discord button, create an application at
<https://discord.com/developers/applications> → *New Application* → *OAuth2*, add the redirect
`https://open.DOMAINNAME/source/oauth/callback/discord/`, and set
`AUTHENTIK_DISCORD_CLIENT_ID` and `AUTHENTIK_DISCORD_CLIENT_SECRET`. With both set,
`authentik-init` applies `20-discord.yaml` and the login page shows both buttons; leave them
empty and it shows GitHub alone. A Discord user then logs in as the authentik user with the same
email, so create that user in the UI first. `AUTHENTIK_POSTGRESQL_PASSWORD` is baked into the database on
first start: rotating it later fails with `password authentication failed for user "authentik"`
until `${APP_ROOT}/authentik/postgres` is wiped.

A plain `up -d` does **not** re-apply a changed blueprint: the file is watched, and the file
event triggers an apply, but values that end up inside a running container need a recreate:

```bash
docker compose up -d --force-recreate authentik-server authentik-worker
docker compose up -d authentik-init        # one-shot, re-applies the blueprint
```

The branding — the `stuff` title, the transparent mark in
`president/static/web/branding/mark.svg` (served by the caddy container under `/branding/`), the
Firewatch backdrop and the dark login CSS — is part of the blueprint too; the artwork is an external URL, so nothing has to be copied onto the host.

#### OIDC for pingvin share

Authentik is the OIDC provider, and the client is part of the blueprint (id `pingvin`, callback
`https://pingvin.DOMAINNAME/api/oauth/callback/oidc`). Its issuer is
`https://open.DOMAINNAME/application/o/pingvin/`, which is what `president/pingvin/compose.yaml`
points at. Only the client secret is a value in `.env`:

```bash
cd president && . ./.env
echo "PINGVIN_OIDC_CLIENT_SECRET=$(openssl rand -hex 32)" >> .env
```

The signing key is authentik's own generated keypair, so there is no key file to create here.

Pingvin's own settings are a compose config mounted at `/opt/app/config.yaml`: the app name,
URL, cookie and registration flags that were set in its UI, plus the OIDC client. While that
file exists, pingvin's admin UI is read-only for those keys — change the values in
`president/pingvin/compose.yaml` and recreate the container instead.

#### OIDC for GameVault

Authentik is also the OIDC provider for GameVault (`https://games.DOMAINNAME`). The client is
part of the blueprint (id `gamevault`, callback
`https://games.DOMAINNAME/api/auth/oauth2/login`); its issuer is
`https://open.DOMAINNAME/application/o/gamevault/`, and the server verifies the `id_token`
against the provider's JWKS. GameVault's own username/password login and self-registration are
disabled, so the authentik login is the only way in; the first OIDC user (`jayjxon`) becomes
the GameVault admin. Two secrets go in `.env`:

```bash
cd president && . ./.env
echo "GAMEVAULT_DB_PASSWORD=$(openssl rand -hex 24)" >> .env
echo "GAMEVAULT_OIDC_CLIENT_SECRET=$(openssl rand -hex 32)" >> .env
```

Optional metadata comes from IGDB: create a free Twitch application and set
`GAMEVAULT_IGDB_CLIENT_ID` and `GAMEVAULT_IGDB_CLIENT_SECRET`; with both empty the library still
works but has no covers or descriptions.

1.  Forward auth covers **six** hosts, each with its own provider and application: the homepage
    at `DOMAINNAME`, the traefik dashboard at `traefik.DOMAINNAME`, dispatcharr at
    `dispatcharr.DOMAINNAME`, `scraper.DOMAINNAME` (the library,
    anime and stream-gateway admin routes), `watch.DOMAINNAME/admin` — only the remux
    dashboard, since the Jellyfin-compatible API on that host has to keep working for clients —
    and `pyload.DOMAINNAME` for the download manager. One provider per host also scopes the
    session cookie to that host instead of handing every subdomain the same one.

    `pingvin.` and `games.` sign in through authentik's OIDC providers (their own apps handle
    the OIDC flow, so neither has a forward-auth middleware), and `watch.` (outside `/admin`),
    the `PLAY_PATH` player routes and `.well-known` are public.

    Three things inside dispatcharr are public, because a player fetches them itself and cannot
    complete a login redirect: `/proxy/vod/…`, the XC endpoints (`player_api.php` and friends,
    `/live|movie|series|timeshift/…`), and the VOD artwork proxies
    `/api/vod/{movies,series,episodes}/<id>/image` and `/api/vod/vodlogos/<id>/cache` —
    dispatcharr rewrites every poster to those two image actions, and without the exemption
    TiviMate received the portal's `302` instead of the JPEG. Those paths are on a separate
    router that also strips any incoming `X-authentik-username`, so a client cannot hand itself
    an identity there. Everything else on that host needs the login.

2.  There is no second factor to enrol: GitHub is the factor. The account is the only one the
    source will ever match, so the security of the stack is the security of that GitHub account
    — turn on 2FA there.

### 4. Start the VPS stack

```bash
cd president
docker compose config -q
docker compose up -d
docker compose ps
```

Order matters in one place: `traefik` needs `socket-proxy` (compose enforces it). `authentik`
has no render step either — it starts from the mounted blueprint, plus its one-shot
`authentik-init` which re-applies it once the server is healthy.

Dispatcharr sits behind forward auth, so the first visit redirects to `open.DOMAINNAME`. It keeps
no login of its own: the router adds an `X-authentik-username` header, and dispatcharr exchanges
that header for a session on every page load. It needs `DISPATCHARR_SECRET_KEY` in `.env` (mapped to
`DJANGO_SECRET_KEY`): the image generates one into `/data` on first boot, but releases from
0.13.1 on fail to start when a fresh volume has none.

That hand-off is automatic: `dispatcharr-init` in the compose file shares dispatcharr's network
namespace (its postgres and redis live inside that container, so `localhost` is the only route to
them), waits for the database, and ensures the `jayjxon` user and the `reverse_proxy_auth` row
exist. It runs on every `docker compose up -d`, does nothing once they are there, and exits 0. If
it ever fails, `docker compose logs dispatcharr-init` says why. Without that user the UI serves
the first-run setup page instead, which refuses connections from outside the local network.

The header value is `DISPATCHARR_SSO_USER` (default `jayjxon`) and has to match that username;
change the two together and recreate the container. The header is only believed when the
request comes from `DISPATCHARR_TRUSTED_PROXIES` (traefik's single fixed address, pinned in the
compose file), and traefik overwrites it on the way in, so a client cannot set it for itself.

### 5. Start the home stack (parked)

**This stack is currently parked and not deployed.** The steps are kept for reference.

Both tailscale nodes in `home/traefik/compose.yaml` log into this
repository's headscale (`--login-server https://connect.ROOT_DOMAINNAME`), so mint their keys
before starting the stack — without them the ingress cannot join the tailnet. The tag rides on
the **key**, not on the node: headscale 0.28+ rejects any preauth-key registration that also
passes `--advertise-tags` (`requested tags … are invalid or not permitted`), and a tagged key
whose tag has no owner in `president/headscale/policy.hujson` is refused the same way.

```bash
cd ../president
docker compose exec headscale headscale users list                     # 1 | jayjxon
# `--user` takes the numeric id from `users list`, not the name
docker compose exec headscale headscale preauthkeys create --user 1 --expiration 1h --tags tag:internal
docker compose exec headscale headscale preauthkeys create --user 1 --expiration 1h --tags tag:external
```

Put the two keys in `home/.env` as `HEADSCALE_INTERNAL_AUTHKEY` and
`HEADSCALE_EXTERNAL_AUTHKEY` before the step below. If the media host has joined a different
control server before, delete `${APP_ROOT}/tailscale-internal/state` and
`${APP_ROOT}/tailscale-external/state` on it first: `TS_AUTH_ONCE=true` will not re-authenticate
a node whose stored state names another login server.

Then:

```bash
cd home
docker compose config -q
docker compose up -d socket-proxy traefik-tailscale traefik-external
docker compose up -d
docker compose ps
```

The *arrs and qbittorrent only publish inside the tailnet: `sonarr.`, `radarr.`,
`prowlarr.`, `qbit.` and `aria.INTERNAL_DOMAINNAME`. Traefik here serves the external
(`traefik-external`) and internal (`traefik-tailscale`) tailscale nodes, so nothing listens
on the LAN directly.

### 6. Post-deploy verification

```bash
curl -sI https://traefik.DOMAINNAME | grep -i ^location     # https://open.DOMAINNAME/application/o/authorize/…
curl -sI https://DOMAINNAME | grep -i ^location             # the same
curl -sI https://scraper.DOMAINNAME | grep -i ^location     # the same; /PLAY_PATH/… stays 200
curl -sI https://watch.DOMAINNAME/admin | grep -i ^location # the same
curl -s -o /dev/null -w '%{http_code}\n' https://open.DOMAINNAME/-/health/live/   # 204
curl -sI https://pingvin.DOMAINNAME | head -1             # 302 to its own login, not the portal
curl -s -o /dev/null -w '%{http_code}\n' https://games.DOMAINNAME/api/status     # 200, GameVault status
curl -sI https://games.DOMAINNAME/api/auth/oauth2/login | grep -i ^location     # https://open.DOMAINNAME/application/o/authorize/…
curl -sI https://pyload.DOMAINNAME | grep -i ^location                          # https://open.DOMAINNAME/application/o/authorize/…
curl -sI https://dispatcharr.DOMAINNAME | grep -i ^location # the same as the others
curl -sI https://connect.DOMAINNAME/health | head -1        # 200, no portal redirect
curl -s  https://open.DOMAINNAME/application/o/headscale/.well-known/openid-configuration | head -c 60; echo
curl -s  https://open.DOMAINNAME/application/o/gamevault/.well-known/openid-configuration | head -c 60; echo
```

If traefik answers `404` for a host, the router label is wrong. If it answers `502`, the
service is not on the `traefik` network. If a gated host answers `500` with
`configuration error`, the outpost has no provider for that hostname. If the redirect points at
`localhost` instead of `open.DOMAINNAME`, the embedded outpost's `authentik_host` is unset —
re-apply the blueprint (`docker compose up -d authentik-init`).

### 7. Headscale (the tailnet's control server)

`headscale` serves `https://connect.DOMAINNAME` and is the control plane for the Tailscale
clients pointed at it. It is not a forward-auth host: nodes authenticate with OIDC through
authentik (`https://open.DOMAINNAME/application/o/headscale/`), which lands on the same GitHub
account as everything else, so the Tailscale protocol works without a portal session.

TLS ends at traefik; inside the stack headscale speaks plain HTTP on 8080 and publishes
nothing. Its configuration is a compose config (`president/headscale/compose.yaml`), so the
issuer, the server URL and the client secret come from `.env`; the noise key, the DERP key and
the SQLite database are created under `${APP_ROOT}/headscale` on first start.

Register a node:

```bash
cd president
docker compose exec headscale headscale users create jayjxon
docker compose exec headscale headscale preauthkeys create --user 1 --expiration 1h
# on the node itself:
tailscale up --login-server https://connect.DOMAINNAME --authkey <key>
```

A tagged node gets its tag from the key (`preauthkeys create --tags tag:internal`) and must
**not** also pass `--advertise-tags`: headscale 0.28+ refuses that combination outright, and the
tag itself needs an owner under `tagOwners` in `president/headscale/policy.hujson`. Without `--authkey`, `tailscale up
--login-server https://connect.DOMAINNAME` prints a URL that opens the OIDC login and needs a
browser on that machine. The CLI talks over a unix socket in
the container, so `docker compose exec headscale headscale …` needs no API key and no port.

MagicDNS names nodes as `<node>.ts.DOMAINNAME`. `server_url` is baked into every node's
registration: deleting `${APP_ROOT}/headscale` unregisters the whole tailnet.

### 8. Headplane (the admin UI)

`headplane` serves `https://headplane.DOMAINNAME/admin` and is the web UI for the tailnet:
machines, users, preauth keys, routes, the policy file and headscale's settings. It is behind
the same authentik forward auth as the other admin hosts and trusts the `X-authentik-username`
header traefik copies, so there is no second login — but it still needs an API key for its own
calls to headscale:

```bash
cd president
# 32 characters, signs the UI's cookie
echo "HEADPLANE_COOKIE_SECRET=$(openssl rand -hex 16)" >> .env
# the key is required by the compose file, so `docker compose` cannot render (or exec) until it
# is in .env — mint it with plain `docker exec`, which does not read the compose file
echo "HEADPLANE_HEADSCALE_API_KEY=$(docker exec headscale headscale apikeys create --expiration 365d | tr -d '\r')" >> .env
docker compose up -d headplane
```

Changing either value needs `--force-recreate headplane`: the config is a compose config
rendered at `up` time, and the container keeps the old one otherwise.

## GameVault

`president/gamevault/` serves a self-hosted game library at `https://games.DOMAINNAME`. The
server indexes archives under `${APP_ROOT}/gamevault/files` and serves them; the GameVault 2
desktop client downloads, extracts, installs and launches them on your own PC. The server does
not download games, stream them or run them.

-   **Add games:** put archives in `${APP_ROOT}/gamevault/files`, named recognisably (for example
    `Moon Sweepers (v1.1.2) (2026).zip` or `Satisfactory (v1.2.3.1) (2024).7z`). The file watcher
    indexes them (and a scan runs hourly); both the web UI and the desktop client use the same
    files. Keep the directory owned by `PUID:PGID` — the container runs as that user.
    pyLoad downloads land in `${APP_ROOT}/gamevault/staging` and `pyload-handoff` moves completed
    single-file packages into `files` named after the pyLoad package folder plus extension: name
    the pyLoad package `Satisfactory (2024)` to get `Satisfactory (2024).rar`.
-   **Login:** authentik OIDC only, through the `gamevault` provider in the blueprint. There is
    no local password login and no self-registration; the first OIDC login (`jayjxon`) is admin.
-   **Storage:** `${APP_ROOT}/gamevault/media` holds downloaded artwork, `config` the cached web
    UI and server config, `plugins` compiled plugin folders (mounted read-only; plugins run with
    the server's permissions), `db` the PostgreSQL data, and `logs` the server logs. On a small
    disk, delete an archive after the client has installed it — the server only needs the
    archive to serve it.
-   **Backups:** dump PostgreSQL and copy `media`; `files` are replaceable.
-   **Plugins:** extract a compiled plugin folder (matching the server's 17.x version) into
    `${APP_ROOT}/gamevault/plugins/<name>` and restart the backend; see
    <https://gamevau.lt/docs/server/plugins>. There is no in-app plugin manager.

## pyLoad-ng

`president/pyload/` runs pyLoad-ng as a hoster/DDL download queue at
`https://pyload.DOMAINNAME`, behind authentik forward auth (the `pyload` provider/application
in the blueprint) as well as pyLoad's own login. Downloads land in
`${APP_ROOT}/gamevault/staging` (per-package folders); GameVault does not watch that staging
directory, so move and rename a finished archive into `${APP_ROOT}/gamevault/files` once
complete.

Because the blueprint changed, after pulling a pyLoad blueprint update recreate authentik and
apply it:

```bash
cd president
docker compose up -d --force-recreate authentik-server authentik-worker
docker compose up -d authentik-init
```

The image creates the `pyload` account with the default password `pyload` on first start. Once
the container has started and created `${APP_ROOT}/pyload/config/data/pyload.db`, replace it
with the generated password from `.env` (stop the container first so sqlite has no writer):

```bash
cd president && . ./.env && export PYLOAD_ADMIN_PASSWORD
docker compose stop pyload-ng
python3 pyload/set-password.py "$APP_ROOT/pyload/config/data/pyload.db"
python3 pyload/configure.py "$APP_ROOT/pyload/config/settings/pyload.cfg"
install -Dm644 pyload/plugins/SafeHttp.py \
    "$APP_ROOT/pyload/config/plugins/downloaders/SafeHttp.py"
rm -f "$APP_ROOT/pyload/config/plugins/downloaders/DefaultPlugin.py"
chown -R "$PUID:$PGID" "$APP_ROOT/pyload/config/plugins"
docker compose start pyload-ng
```

`SafeHttp.py` is a user fallback downloader (`__pattern__ = https?://.+`) tried after the stock
hoster plugins. Stock `Http`/`DefaultPlugin` uses the URL path as the filename before
`Content-Disposition` can rename it, so signed URLs with an 800+ character token path fail with
`IOError 36` (`ENAMETOOLONG`). `SafeHttp` detects token-like paths, decodes a base64 JSON
payload's `n`/`name`/`filename` when present, otherwise uses a short hash-based name, then lets
`Content-Disposition` rename the final file. Re-run the `install` line whenever that file changes
and restart `pyload-ng`.

`configure.py` turns on pyLoad's single-user `webui.autologin` and turns off its debug/trace
logging. Together with authentik forward auth, **authentik is the only auth gate**: after the
GitHub/authentik login the browser lands directly on the pyLoad dashboard with no second
password prompt (`PYLOAD_ADMIN_PASSWORD` remains a fallback for the pyLoad account).

`pyload-handoff` (same compose stack) watches `${APP_ROOT}/gamevault/staging` and, once a
package contains exactly one completed archive (no `.chunk*` files, stable size), moves it to
`${APP_ROOT}/gamevault/files` named after the pyLoad package folder plus its extension
(`Satisfactory (2024)` package → `Satisfactory (2024).rar`). Multi-file packages and name
collisions are left in staging for manual handling.

Open `https://pyload.DOMAINNAME`; add links in the web UI. The API at `/api/add_package`
(`X-API-Key: pl_…`, JSON `name`/`links`) is behind authentik forward auth too, so a script
needs a portal session; use the web UI unless you arrange that. pyLoad 0.5 is pre-release and
has had security advisories: keep the pinned tag updated deliberately. See `notes/pyload.md`
for the hoster caveats and the Turnstile limits.

### The president stack stands alone

Nothing in `president/` talks to the home host at runtime: no `depends_on` points at a
remote service, traefik only reads the local docker socket proxy, and every bind mount lives
under `APP_ROOT` on the VPS. Powering the home machine off costs you the *arrs, not the VPS
— remux, dispatcharr, pingvin, homepage, authentik and the dashboard keep serving.

Two rules keep it that way when adding services:

-   keep bind mounts on the VPS's own disk; never mount an NFS/SMB share from the home host
    into a president container (`${APP_ROOT}/media` must stay local), because a dead
    mount blocks container start;
-   never add `depends_on` to a container on the other machine, and never route a public
    hostname through the home stack's traefik — put the new container on the `traefik`
    network here instead.

### What is mounted and what is rendered

| Config | How it gets in | To apply a change |
| --- | --- | --- |
| `president/homepage/config/` | mounted straight onto `/app/config` | `docker compose restart homepage` |
| `president/authentik/blueprints/10-stack.yaml` | bind-mounted read-only at `/blueprints/custom`, applied by authentik on start and again by `authentik-init` when the file's hash changed | `docker compose up -d authentik-init` |
| `AUTHENTIK_*` in `.env` | authentik's own environment (secret key, postgres password, GitHub client) and the blueprint's `!Env` values | `docker compose up -d --force-recreate authentik-server authentik-worker && docker compose up -d authentik-init` |
| `president/wol/server.py` | bind-mounted read-only at `/app/server.py` | `docker compose up -d --force-recreate wol` |
| `${APP_ROOT}/dispatcharr/data` | plain bind mount at `/data` | `docker compose restart dispatcharr` |
| `${APP_ROOT}/dispatcharr/vods` | VOD `.strm` tree, read-only at `/VODS` in dispatcharr | `docker compose restart dispatcharr` |
| `president/headscale/compose.yaml` (configs) | rendered to `/etc/headscale/config.yaml`, `${...}` from `.env` | `docker compose up -d --force-recreate headscale` |
| `president/headplane/compose.yaml` (configs) | rendered to `/etc/headplane/config.yaml`, `proxy_auth` + headscale connection | `docker compose up -d --force-recreate headplane` |
| `president/static/web/` | bind-mounted read-only, `{{env "DOMAINNAME"}}` expanded by caddy's `templates` directive | `docker compose restart static` |
| `president/pingvin/compose.yaml` (configs) | rendered to `/opt/app/config.yaml`, oidc included | `docker compose up -d --force-recreate pingvin-share` |
| `president/gamevault/compose.yaml` (environment) | environment variables read by the backend, `GAMEVAULT_*` from `.env` | `docker compose up -d --force-recreate gamevault-backend` |
| `${APP_ROOT}/pyload/config` | plain bind mount at `/config`; `settings/pyload.cfg` and `data/pyload.db` created on first start | `docker compose restart pyload-ng` (password: `set-password.py`) |

## Exit node

`president/exit-node/` advertises the VPS as the tailnet's exit node. It is a normal node of
this stack's headscale (`--login-server https://connect.DOMAINNAME`), not of Tailscale's cloud,
so every machine joined to `connect.DOMAINNAME` can route its traffic through it. It is
included by `president/compose.yaml`, so it starts with the rest of the stack; it only does
something useful once it has a key:

1.  mint a preauth key that carries `tag:exit`:

    ```bash
    docker compose exec headscale headscale preauthkeys create \
        --user 1 --expiration 1h --tags tag:exit
    ```

    and put it in `president/.env` as `HEADSCALE_EXIT_NODE_AUTHKEY`;
2.  `docker compose up -d tailscale-exit-node`;
3.  check it registered and the route was approved:

    ```bash
    docker compose exec headscale headscale nodes list               # outside, tags tag:exit
    docker compose exec headscale headscale nodes list-routes        # 0.0.0.0/0 and ::/0 approved
    ```

`tag:exit` is owned by the same user as `tag:internal`/`tag:external` in
`president/headscale/policy.hujson`, whose `autoApprovers.exitNode` approves the advertised
`0.0.0.0/0` and `::/0` routes on join. Without it the routes stay unapproved and clients never
see the node — approve them by hand with
`headscale nodes approve-routes -i <node id> -r 0.0.0.0/0` (either family is enough; the other
follows). Unlike a tag, that manual approval is lost when the node re-registers.

Clients then use `tailscale set --exit-node=outside` (add `--exit-node-allow-lan-access` if
they should still reach their LAN) and `tailscale exit-node list` to see it. On iOS/Android it
appears in the app's exit-node picker; headscale >= 0.29.4 is needed for the Apple apps to
list exit nodes at all, and this stack pins 0.29.8.

A node that was previously registered with Tailscale's cloud keeps that registration in
`${APP_ROOT}/tailscale/data` and will not re-authenticate against a different login server:
delete that directory (`docker compose stop tailscale-exit-node`, `rm -rf`, `up -d`) and remove
the stale `outside` machine from the Tailscale admin console.

The container runs with `TS_USERSPACE=false` and `network_mode: host`: userspace networking
cannot forward packets, so it cannot serve as an exit node, and host networking keeps the tun
device and forwarding rules where the traffic leaves the machine. On Oracle Cloud, if clients
get no connectivity through the node, check that the host forwards (`net.ipv4.ip_forward=1`)
and that the VCN security list allows the outbound traffic — inbound 80/443 has nothing to do
with it. Headscale serves no embedded DERP, so client-to-node traffic uses Tailscale's public
DERP map when a direct path fails.

## SideStore reflector

`president/sidestore-vpn/` runs a packet reflector that lets SideStore on an iOS device
install and refresh apps over the tailnet: SideStore dials this node, the reflector swaps
source and destination and sends every packet back, so the device ends up talking to its
own lockdownd/RSD services. The image is `ghcr.io/jayjxon/sidestore-vpn-tailscale`, built
by GitHub Actions from the fork `jayjxon/sidestore-vpn-tailscale` of
`shiqi917/sidestore-vpn-tailscale`.

1. mint an untagged preauth key and put it in `president/.env` as
   `HEADSCALE_SIDESTORE_AUTHKEY`:

    ```bash
    docker compose exec headscale headscale preauthkeys create --user 2 --expiration 1h
    ```

2. `docker compose up -d sidestore-vpn`, then read the node address from the log:

    ```bash
    docker logs sidestore-vpn | grep "node address"     # reflector: node address 100.64.0.x
    ```

3. On the iOS device (Tailscale on and connected to this tailnet, and on Wi-Fi - iOS only
   opens lockdownd/RSD while associated): SideStore -> Settings -> Connection Config ->
   Use Local VPN off (Remote Endpoint mode) -> Device IP = the node address above,
   RemotePair port empty. Health Check should show Device Reachability green.

The node listens on UDP `41642` for direct connections; when they fail it falls back to
the `pres` DERP relay, which is on this same host. If peers ever stop reaching it
directly, UDP `41642` in the OCI security list is what to check.

## Wake bastion (WOL)

`president/wol/` serves the wake page at `https://wol.DOMAINNAME` (authentik forward auth)
and the D1's polling endpoint. It needs two distinct 32+ character tokens,
`WOL_DEVICE_TOKEN` and `WOL_ADMIN_TOKEN`, in `president/.env`; the wake page and `/request`
are gated by authentik, `/poll` carries the device token, and `/healthz` is open.
`president/wol/wake_bastion.py` is run on president to trigger a wake (either the D1
polling path via `--request-wake`, or the ESP32 WoL broker over UDP); it reads its
configuration from `president/.env` by default.

## Parked stack

The `home/` stack (traefik + tailscale ingress nodes, the *arrs, qbittorrent/gluetun,
aria2, cross-seed) is kept in the repo for reference but is **not currently deployed**.
Its files are not included by any active stack; to reactivate it, restore the service
dependencies it expects (headscale preauth keys and the media host) before starting
`home/compose.yaml`.
