# Recall (`president/recall`)

The Recall study app's main server + web PWA, served publicly at
`https://recall.DOMAINNAME` (no authentik forward-auth: Recall has its own
mandatory login, and the mobile/extension clients use bearer tokens).

- Image: `recall-server:2026-12-28`, built on president from the Recall repo
  (`apps/server/Dockerfile`; build after `git archive` in `/srv/apps/recall/src`).
  Adds the `/admin` operator panel (users/user classes, AI price book and
  cost/usage ledger, plans, DB-backed `/admin/config`, providers, processing,
  system, audit), DB config overrides (`admin_config`), and admin bootstrap via
  `RECALL_ADMIN_USERNAMES` (compose passes `ADMIN_USERNAMES`; set in `.env` to
  existing usernames, DB grants managed at `/admin/system`).
- Web PWA: built with `npm run build` and synced into `/srv/apps/recall/web`,
  mounted read-only at `/app/web` with `WEB_DIST=/app/web`.
- Data: `/srv/apps/recall/data` mounted at `/data` (SQLite `recall.sqlite`).
  Deployed with a fresh database on 2026-12-27; create an account at the sign-in
  gate.
- 2026-12-28: the pre-Drizzle production DB (`PRAGMA user_version = 7`, no
  `__drizzle_migrations`) was rejected by the new image at boot
  (`Database schema is unversioned...`). Service was rolled back to
  `recall-server:2026-12-27`, then the legacy DB was copied row-for-row into a
  fresh current-schema DB (new tables empty, `cards.content_json` and
  `extension_tokens.last_used_at` null) and swapped in. Pre-migration snapshots
  kept in `/srv/apps/recall/data/`: `recall-pre-admin-20261228.sqlite` and
  `recall-legacy-20261228.sqlite`. All 43 legacy tables/rows copied (3 users,
  3 workspaces, 6 provider connections); `quick_check` ok and
  `__drizzle_migrations` has all four migrations. The old DB is not
  Drizzle-adoptable via simple baseline stamping because legacy tables lacked
  `user_version=0`/had old column shapes; future production resets should start
  from a Drizzle baseline DB.
- Admin access bootstrapped with `RECALL_ADMIN_USERNAMES=wasd` in
  `/opt/server-conf/president/.env` (compose passes `ADMIN_USERNAMES`); further
  admins can be granted in the panel at `/admin/system`.
- Env: `president/.env` holds `RECALL_AUTH_SECRET`,
  `RECALL_TOKEN_ENCRYPTION_KEY` (fresh random values for the fresh DB), and the
  AI/Sentry config copied from the dev server's `ai.env`/`sentry.env` under
  `RECALL_*` keys. `BETTER_AUTH_URL` and `CORS_ORIGINS` are set from
  `DOMAINNAME` in the compose file.
- The extension was updated to allow `https://recall.stuff.jjay.dev/*` for
  pairing and defaults to that URL; its signed CRX is served at
  `/downloads/recall-extension.crx` from the web build.
- The Docker image needs `packages/core/node_modules` (ts-fsrs is nested in the
  lockfile); the runtime stage copies it from the deps stage.

Deploy/update:

```bash
# from the recall repo: build apps/web + extension CRX, sync dist to /srv/apps/recall/web
# build image on president from a clean tree at /srv/apps/recall/src
cd /opt/server-conf/president
docker compose config -q
docker compose up -d recall-server
```

Verify: `curl -s https://recall.DOMAINNAME/api/health` returns
`{"ok":true,...}`, `/` is 200 with the PWA, and `/api/settings` is 401.
