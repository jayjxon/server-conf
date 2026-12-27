# Recall (`president/recall`)

The Recall study app's main server + web PWA, served publicly at
`https://recall.DOMAINNAME` (no authentik forward-auth: Recall has its own
mandatory login, and the mobile/extension clients use bearer tokens).

- Image: `recall-server:2026-12-27`, built on president from the Recall repo
  (`apps/server/Dockerfile`; build after `git archive` in `/srv/apps/recall/src`).
- Web PWA: built with `npm run build` and synced into `/srv/apps/recall/web`,
  mounted read-only at `/app/web` with `WEB_DIST=/app/web`.
- Data: `/srv/apps/recall/data` mounted at `/data` (SQLite `recall.sqlite`).
  Deployed with a fresh database on 2026-12-27; create an account at the sign-in
  gate.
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
