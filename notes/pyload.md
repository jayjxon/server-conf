# pyLoad-ng (`president/pyload`)

Lightweight hoster/DDL download queue on president at `https://pyload.DOMAINNAME`, behind
authentik forward auth. It is the "paste a URL + package name and let a plugin resolve it"
queue for Gofile/FuckingFast-style links; it does not handle torrents and does not feed GameVault
automatically.

## Wiring

-   Image pinned to `lscr.io/linuxserver/pyload-ng:0.5.0b3.dev102-ls270` (LinuxServer's pyLoad
    Next build; multi-arch arm64/amd64). That tag is the manifest behind `:latest` on
    2026-12-25; bump deliberately — pyLoad 0.5 is still pre-release and has had a string of
    2026 CVEs (auth bypass in API-key cache, path traversal in `set_package_data`, session
    invalidation problems, SSRF variants, tar-extraction issues).
-   Public routing: Traefik router `pyload-rtr` on `pyload.${DOMAINNAME}` with
    `middlewares-authentik@file`; the service joins the `traefik` network and exposes port 8000
    internally (no host port publish). The blueprint has forward-auth provider/application
    `fwd-pyload`/`pyload`, assigned to the embedded outpost, and `pyload.${DOMAINNAME}` is in
    the `authentik-outpost` router rule so `/outpost.goauthentik.io/` answers there. Without
    that rule a login callback is answered by pyLoad and loops.
-   **authentik is the only auth gate.** `webui.autologin` is on (one pyLoad user), so after
    the forward-auth login the browser goes straight to the dashboard with no pyLoad login
    prompt. The `pyload` account still has the password from `PYLOAD_ADMIN_PASSWORD` as a
    fallback; keep it strong. Autologin assumes exactly one pyLoad user (it is only used when
    `get_all_userdata()` has length 1).
-   Volumes: `${APP_ROOT}/pyload/config:/config` (LinuxServer creates
    `settings/pyload.cfg` and `data/pyload.db` on first start) and
    `${APP_ROOT}/gamevault/staging:/downloads` (shared staging, **not** GameVault's watched
    `/files`). `folder_per_package` defaults to true, so downloads land in
    `staging/<package>/<file>`.
-   Memory limit 512m; healthcheck `nc -z 127.0.0.1 8000`.
-   The default generated `pyload.cfg` has `debug_mode: True` / `debug_level: trace`; turn
    debug off in pyLoad's settings (or edit the file while the container is stopped) so URLs and
    tokens do not end up in logs.
-   Homepage tile points at `https://pyload.${DOMAINNAME}` in the `internal` group.

## First-start password

The image creates the `pyload` user with password `pyload`. The deploy sets
`PYLOAD_ADMIN_PASSWORD` in `president/.env` and replaces the hash in `data/pyload.db` using
`president/pyload/set-password.py` while the container is stopped. The script computes
PBKDF2-HMAC-SHA256 (100000 iterations, 16-byte hex salt + 32-byte key), matching pyLoad's
`user_database.py` for this pinned build. If `${APP_ROOT}/pyload/config` is wiped, the account
returns to `pyload/pyload`: start once, stop, re-run the script, start again.

```bash
cd president && . ./.env && export PYLOAD_ADMIN_PASSWORD
docker compose stop pyload-ng
python3 pyload/set-password.py "$APP_ROOT/pyload/config/data/pyload.db"
python3 pyload/configure.py "$APP_ROOT/pyload/config/settings/pyload.cfg"
docker compose start pyload-ng
```

`configure.py` sets `autologin=True` and `debug_mode=False`/`debug_level=info` (the LinuxServer
default config is debug/trace). Without it the pyLoad login page appears after authentik and
trace logs record URLs/tokens.

## Using it

-   Web UI: `https://pyload.DOMAINNAME` (authentik forward auth is the only gate; autologin
    takes the single pyLoad user straight to the dashboard).
-   API: current pyLoad has no `/api/login`; create an API key in the web UI (keys start
    `pl_`) and call the RPC-style API:
    ```bash
    curl -sS -X POST https://pyload.DOMAINNAME/api/add_package \
      -H 'X-API-Key: pl_…' -H 'Content-Type: application/json' \
      -d '{"name": "Moon Sweepers (v1.1.2) (2026)", "links": ["https://gofile.io/d/…"]}'
    ```
    The API is behind forward auth too: a script also needs an authentik session cookie; a
    browser already has one, curl does not. `GET /api/status_downloads` and
    `GET /api/get_queue_data` report progress (same auth).
-   Hoster reality: pyLoad has Gofile and FuckingFast plugins, but FuckingFast is behind
    Cloudflare Turnstile as of 2026 and Gofile API changes have broken plugins before. Test
    one link; when a plugin/captcha blocks, resolve in a browser or fall back to aria2 with a
    real CDN URL + cookies.
-   Tokenized URLs in general (e.g. FilesYard `https://dl.filesyard.com/d/<token>`): pyLoad's
    stock `DefaultPlugin` (Http) uses the URL basename as the filename before
    `Content-Disposition` can rename it, so an 800+ char token path fails with `IOError 36`
    (`ENAMETOOLONG`). A user fallback plugin lives at `president/pyload/plugins/SafeHttp.py`
    and is installed to `${APP_ROOT}/pyload/config/plugins/downloaders/SafeHttp.py`; pyLoad's
    user plugin directory is `/config/plugins/downloaders`. Its pattern is `https?://.+` and
    it is tried after stock hoster plugins (so specific hosters still win, but unmatched links
    reach it instead of DefaultPlugin). It detects token-like path basenames, decodes a base64
    JSON payload's `n`/`name`/`filename` (FilesYard uses `n`) or uses a short
    `download-<hash>.bin` fallback, then lets `Content-Disposition` rename the final file.
    Reinstall the file and restart after edits. (A same-name `DefaultPlugin.py` override in the
    user plugin dir was not picked up by this build; a new fallback plugin name works.)
-   `pyload-handoff` (sidecar `python:3.12-alpine`, `network_mode: none`, runs as
    `${PUID}:${PGID}`) automates the staging → GameVault move. It mounts the whole
    `${APP_ROOT}/gamevault` directory at `/gamevault` (single mount so `os.replace` is atomic)
    and polls `/gamevault/staging` every 10 s. A package is moved only when it contains exactly
    one non-hidden non-chunk regular file, no `.chunkN`/`.chunks` files, and the file size has
    stayed the same for two polls; its destination is
    `/gamevault/files/<sanitized package folder name><original extension>` (if the package name
    already ends in a supported extension it is kept), mode 0644. Empty package folders are
    removed. Multi-file packages, unsupported extensions and destination name collisions are
    left in staging for manual handling (`docker compose logs pyload-handoff`).
    Name the pyLoad package `Title (vX) (Year)` (e.g. `Satisfactory (2024)`) so the moved file
    satisfies GameVault's naming convention. Do not mount `/downloads` directly on GameVault's
    `/files` (partial files/package folders).
-   Saving a direct link instead: `aria2c -d "$APP_ROOT/gamevault/staging" -o "Title (vX) (Year).zip" --continue=true URL`
    needs no service and cannot resolve hoster pages.

## Deploy / verify

```bash
cd president
docker compose config -q
docker compose pull pyload-ng
docker compose up -d pyload-ng
docker compose up -d --force-recreate authentik-server authentik-worker
docker compose up -d authentik-init
docker compose ps --format '{{.Name}}|{{.Status}}' | grep pyload
```

The first request to `https://pyload.DOMAINNAME` must redirect to
`https://open.DOMAINNAME/application/o/authorize/…`; after the authentik login it reaches
pyLoad's own login page. The `authentik-init` apply can collide with a freshly restarted
worker on the guardian tables (known deadlock); if so, stop `authentik-worker`, re-run
`docker compose up -d --force-recreate authentik-init`, wait for it to exit, then start the
worker.

Changing the image tag needs `docker compose pull pyload-ng && docker compose up -d pyload-ng`;
the config/password survives it. Changing the blueprint needs `authentik-init` and recreating
`authentik-server`/`authentik-worker` only if the container env (`GAMEVAULT_OIDC_CLIENT_SECRET`
etc.) changed; a plain blueprint edit is applied by `authentik-init`.
