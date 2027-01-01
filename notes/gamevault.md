# GameVault (`president/gamevault`)

Self-hosted DRM-free game library served at `https://games.DOMAINNAME`. The server indexes
archives under `${APP_ROOT}/gamevault/files` and serves them; GameVault 2 desktop clients
download, extract, install and launch the games locally. The server does no acquisition,
streaming or emulation.

## Wiring

-   Image pinned `phalcode/gamevault-backend:17.2.0` — do not switch to `:latest`; the project
    ships breaking changes between minors (17.0 changed the game/version schema and made plugins
    ESM-only). Bump the tag deliberately.
-   PostgreSQL `postgres:18-alpine` (`gamevault-db`) on the private `gamevault` network; only
    `gamevault-backend` joins `traefik`. Database data is `${APP_ROOT}/gamevault/db` mounted at
    `/var/lib/postgresql` (PG 18 keeps its cluster under `<major>/docker`; mounting the old
    `/var/lib/postgresql/data` path would not persist it).
-   Backend runs as `user: ${PUID}:${PGID}`. The image entrypoint only chowns/drops privileges
    when started as root; in the non-root path it relies on the bind-mount directories already
    existing and being owned by `PUID:PGID` (`files`, `media`, `config`, `logs`, `plugins`).
    Create them before first start (README step 2) or the backend cannot write its cache/logs.
-   Host paths: `files` (archives, writable), `media` (artwork), `config` (config/news/cached
    Web UI), `logs`, `plugins` (mounted read-only `/plugins`).
-   The served Web UI is not baked into the image: the backend downloads the newest stable
    Web UI for its major version from GitHub at first start and caches it in `/config`. Outbound
    HTTPS is needed once; `WEB_UI_VERSION` can pin an exact release if desired.
-   Memory limits: backend 2 GB, database 1 GB (host note in `notes/president-host.md`).

## Auth (authentik OIDC only)

-   Provider/application in `president/authentik/blueprints/10-stack.yaml`: id/name/client id
    `gamevault`, slug `gamevault`, redirect URI
    `https://games.DOMAINNAME/api/auth/oauth2/login`, issuer
    `https://open.DOMAINNAME/application/o/gamevault/`. Only the secret is in `.env`
    (`GAMEVAULT_OIDC_CLIENT_SECRET`), passed to the authentik containers for `!Env`.
-   The router on `games.DOMAINNAME` has **no** forward-auth middleware: GameVault runs the
    authorization-code flow itself and its clients use bearer tokens. Adding forward auth would
    break the OIDC callback and API clients.
-   `AUTH_BASIC_AUTH_ENABLED=false` removes GameVault's local username/password login and
    registration endpoint; `SERVER_REGISTRATION_DISABLED=true` and
    `SERVER_ACCOUNT_ACTIVATION_DISABLED=true` close the remaining local registration gate. OAuth2
    still auto-provisions from authentik (the only identity is the GitHub-linked `jayjxon`), and
    the first user becomes GameVault admin.
-   `AUTH_OAUTH2_VERIFY_ID_TOKEN=true` verifies the ID token against
    `https://open.DOMAINNAME/application/o/gamevault/jwks/` and checks issuer/audience/expiry plus
    the nonce (default required). The issuer URL **must keep its trailing slash** — it is
    compared verbatim with the `iss` claim. If authentik ever fails the nonce check, logs show
    `id_token nonce does not match`; set `AUTH_OAUTH2_REQUIRE_NONCE=false` only with that
    evidence.
-   `ANALYTICS_ENABLED=false` (anonymous usage reports are on by default upstream) and
    `SERVER_CORS_ALLOWED_ORIGINS` is the site origin (the Tauri/desktop origins are always
    allowed by the server).

## Games, metadata, plugins

-   Add archives named `Title (v1.2) (2026).zip|7z|rar` to `${APP_ROOT}/gamevault/files`. The
    file watcher indexes on change, plus a 60-minute interval (`GAMES_INDEX_INTERVAL_IN_MINUTES`).
    Pre-installed archives are detected as portable; installers (e.g. FitGirl-style `setup.exe`)
    are shown with the setup picker at install time in the client.
-   IGDB metadata is optional: set `GAMEVAULT_IGDB_CLIENT_ID` and
    `GAMEVAULT_IGDB_CLIENT_SECRET` in `.env`. With either absent the provider disables itself
    and logs a warning; the library still works without covers/descriptions. There is no
    built-in other provider (VNDB/DLsite are community plugins).
-   Plugins are compiled **ESM** NestJS modules matching the backend's major version, extracted
    as a folder containing `*.plugin.module.js` into `${APP_ROOT}/gamevault/plugins/`, then
    `docker compose restart gamevault-backend`. No in-UI plugin manager. Plugins run with server
    permissions — treat them as trusted code, and back up first. Pre-17 ESM-incompatible plugins
    do not load. Community plugin count is tiny (VNDB, DLsite, Steam dupe finder; docs list
    VNDB under metadata providers).

## Deploy / verify

```bash
cd president
docker compose config -q
docker compose pull gamevault-backend gamevault-db
docker compose up -d gamevault-backend gamevault-db
docker compose up -d authentik-server authentik-worker && docker compose up -d authentik-init
```

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://games.DOMAINNAME/api/status        # 200
curl -sI https://games.DOMAINNAME/api/auth/oauth2/login | grep -i ^location        # https://open.DOMAINNAME/application/o/authorize/…
curl -s https://open.DOMAINNAME/application/o/gamevault/.well-known/openid-configuration | head -c 60; echo
docker compose logs --tail=50 gamevault-backend
```

Changing `GAMEVAULT_*` env values needs `docker compose up -d --force-recreate gamevault-backend`;
changing the blueprint needs `authentik-init` (it hashes the file) and recreating
`authentik-server`/`authentik-worker` when the `!Env` secret changed. Changing the DB password
after first init fails auth until `${APP_ROOT}/gamevault/db` is wiped.

Backups: PostgreSQL (dump or the `db` bind mount) + `media` + `config`/`plugins`; `files` are
replaceable archives.
