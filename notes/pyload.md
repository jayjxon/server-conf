# pyLoad-ng (`president/pyload`)

Lightweight hoster/DDL download manager on president, bound only to the tailnet at
`http://100.64.0.1:8000`. It is the "paste a URL + package name and let a plugin resolve it"
queue for Gofile/FuckingFast-style links; it does not handle torrents and does not feed GameVault
automatically.

## Wiring

-   Image pinned to `lscr.io/linuxserver/pyload-ng:0.5.0b3.dev102-ls270` (LinuxServer's pyLoad
    Next build; multi-arch arm64/amd64). That tag is the manifest behind `:latest` on
    2026-12-25; bump deliberately — pyLoad 0.5 is still pre-release and has had a string of
    2026 CVEs (auth bypass in API-key cache, path traversal in `set_package_data`, session
    invalidation problems, SSRF variants, tar-extraction issues). Keep it tailnet-only; do not
    add a Traefik router or public DNS name.
-   Port published as `100.64.0.1:8000:8000` only — president's `tailscale0` address, not
    `0.0.0.0`. Nothing listens on the public IP; OCI's security list also publishes only
    80/443 and game ports, but the explicit tailnet bind is the actual boundary.
-   Volumes: `${APP_ROOT}/pyload/config:/config` (LinuxServer creates
    `settings/pyload.cfg` and `data/pyload.db` on first start) and
    `${APP_ROOT}/gamevault/staging:/downloads` (shared staging, **not** GameVault's watched
    `/files`). `folder_per_package` defaults to true, so downloads land in
    `staging/<package>/<file>`.
-   Memory limit 512m; healthcheck `nc -z 127.0.0.1 8000`.
-   The default generated `pyload.cfg` has `debug_mode: True` / `debug_level: trace`; turn
    debug off in pyLoad's settings (or edit the file while the container is stopped) so URLs and
    tokens do not end up in logs.
-   Homepage tile points at `http://100.64.0.1:8000` in the `internal` group.

## First-start password

The image creates the `pyload` user with password `pyload`. The deploy sets
`PYLOAD_ADMIN_PASSWORD` in `president/.env` and replaces the hash in `data/pyload.db` using
`president/pyload/set-password.py` while the container is stopped. The script computes
PBKDF2-HMAC-SHA256 (100000 iterations, 16-byte hex salt + 32-byte key), matching pyLoad's
`user_database.py` for this pinned build. If `${APP_ROOT}/pyload/config` is wiped, the account
returns to `pyload/pyload`: start once, stop, re-run the script, start again.

```bash
cd president && . ./.env
docker compose stop pyload-ng
python3 pyload/set-password.py "$APP_ROOT/pyload/config/data/pyload.db"
docker compose start pyload-ng
```

## Using it

-   Web UI: `http://100.64.0.1:8000` (login `pyload` / `PYLOAD_ADMIN_PASSWORD`).
-   API: current pyLoad has no `/api/login`; create an API key in the web UI (keys start
    `pl_`) and call the RPC-style API:
    ```bash
    curl -sS -X POST http://100.64.0.1:8000/api/add_package \
      -H 'X-API-Key: pl_…' -H 'Content-Type: application/json' \
      -d '{"name": "Moon Sweepers (v1.1.2) (2026)", "links": ["https://gofile.io/d/…"]}'
    ```
    `GET /api/status_downloads` and `GET /api/get_queue_data` report progress (same auth).
-   Hoster reality: pyLoad has Gofile and FuckingFast plugins, but FuckingFast is behind
    Cloudflare Turnstile as of 2026 and Gofile API changes have broken plugins before. Test
    one link; when a plugin/captcha blocks, resolve in a browser or fall back to aria2 with a
    real CDN URL + cookies.
-   After a download completes, move and rename the archive from
    `${APP_ROOT}/gamevault/staging/<package>/` into `${APP_ROOT}/gamevault/files/` using
    GameVault's `Title (vX) (Year).ext` naming; GameVault indexes it automatically. Do not
    mount `/downloads` directly on GameVault's `/files` (partial files/package folders).
-   Saving a direct link instead: `aria2c -d "$APP_ROOT/gamevault/staging" -o "Title (vX) (Year).zip" --continue=true URL`
    needs no service and cannot resolve hoster pages.

## Deploy / verify

```bash
cd president
docker compose config -q
docker compose pull pyload-ng
docker compose up -d pyload-ng
docker compose ps --format '{{.Name}}|{{.Status}}' | grep pyload
curl -s -o /dev/null -w '%{http_code}\n' http://100.64.0.1:8000   # 200 over the tailnet
```

The port should not answer on the public IP or via any Traefik hostname. Changing the image tag
needs `docker compose pull pyload-ng && docker compose up -d pyload-ng`; the config/password
survives it.
