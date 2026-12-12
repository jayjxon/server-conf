# Pingvin Share

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## Pingvin Share

-   Its entire configuration is a compose config mounted at `/opt/app/config.yaml`: the values
    that used to be set in the admin UI plus the OIDC client. While that file exists the UI
    shows those settings read-only, so the compose file is the source of truth.
-   A YAML config **replaces** the values instead of merging into them, and
    `ConfigService.migrateInitUser` reads `initUser` straight out of the parsed file. Leave a
    section out and the backend exits with `Cannot read properties of undefined (reading
    'enabled')`; traefik then serves the catch-all error-page router, so the symptom looks like
    a routing fault rather than a crash.
-   `initUser` must be present and `enabled` must be **unquoted**, `false`: `migrateInitUser`
    tests `!enabled`, so the quoted `'false'` every other value here uses is truthy. On a
    fresh database it then creates a blank non-admin user (email `''`), which makes
    `auth.signUp`'s `isAdmin ?? isFirstUser` hand the account that signs up next a plain
    user, and the *next* boot dies with `Unique constraint failed on the fields: (email)`
    at `ConfigService.migrateInitUser` — the backend never starts and nginx answers 502 on
    `/api/health` while traefik still serves the catch-all error page.
-   OAuth provisioning is **on** (`oauth.allowRegistration: 'true'`), because otherwise the
    login dead-ends: `OAuthService.signIn` matches an existing `oAuthUser` by provider and
    `sub`, and with none it calls `signUp`, which answers pingvin's `no_user` error page unless
    this is true. Only the one authentik identity can authenticate at all (GitHub, no
    enrollment flow), so the account it provisions is that admin: an existing pingvin user with
    the same email is linked and logged in, otherwise one is created, and `auth.signUp` makes
    the first user in the database admin (`isAdmin ?? isFirstUser`). `initUser` is off, so
    nothing else creates one, and `oauth.disablePassword: 'false'` only leaves a password path
    for accounts that already have a password.
