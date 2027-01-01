# authentik

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

## authentik

Pinned to `ghcr.io/goauthentik/server:2026.8.7`. The whole configuration is
`president/authentik/blueprints/10-stack.yaml`, mounted read-only at `/blueprints/custom`; the
UI is not the source of truth and nothing is clicked.

-   **The admin is the GitHub account, nothing else.** The source is `user_matching_mode:
    username_link` with
    `enrollment_flow: null`, so the user the blueprint creates (`jayjxon`, in
    `authentik Admins`, superuser) is the only identity it will ever match — any other GitHub
    account is refused rather than provisioned. The identification stage has `user_fields: []`
    and `password_stage: null`, which is what leaves the page with nothing but the source
    button. There is no password login at all: `akadmin` and `jayjxon` both have no usable
    password, and recovery means editing the blueprint or `ak shell`, not a reset link.
-   **The Discord source is a second, optional file, and declares no users.** `20-discord.yaml`
    holds it and `authentik-init` applies it only when `AUTHENTIK_DISCORD_CLIENT_ID` and the
    secret are set — a source with an empty client renders a button that cannot work, so it stays
    unapplied until the application exists. Matching is `email_link`: people are added in
    authentik's UI with the email their Discord account carries. `username_link` cannot work
    (a Discord handle and an authentik username need not agree) and `identifier` would put the
    account's numeric id in the repo or `.env`; like GitHub, there is **no enrollment flow**, so
    an email that matches no user is refused and nobody can sign themselves up. The source is the generic
    `openidconnect` type pointed at Discord's own URLs, **not** `discord`: that type hardcodes
    `prompt=none`, so a first login comes back `consent_required` and the button can never
    complete. The oidc type also needs `authorization_code_auth_method: post_body`, or its
    client drops the id/secret from the token request.
-   **Only the server and `authentik-init` may apply blueprints.** Every apply rewrites the
    guardian permission rows, and the worker's periodic outpost update writes the same ones:
    run both and postgres rolls one transaction back as a deadlock victim
    (`deadlock detected`, `while deleting tuple … in guardian_rolemodelpermission`), so the file
    lands *partly or not at all* while `ak apply_blueprint` still exits 0. Hence: the worker has
    no `./blueprints` mount, the init mounts its copy at `/blueprints-init` (anything under
    `/blueprints` is also applied by the discovery pass of every `ak` boot), and the init
    **reads the database first** and only applies when it differs — an unchanged stack writes
    nothing, a change is retried until it lands. Those database checks say nothing about the
    blueprint's content, so the hash of the applied files is kept in
    `${APP_ROOT}/authentik/blueprint-state/applied` and compared too: an edit forces an apply
    even on a host whose flows already read back right, which is what makes
    `up -d authentik-init` the honest way to ship a blueprint change. A half-applied file is easy to recognise: the
    identification stage loses its second source and the portal then jumps straight into GitHub
    (authentik auto-redirects when a stage has exactly one source).
-   The login card's heading is the **flow title**, so "Welcome to authentik!" is removed by
    setting `default-authentication-flow.title` to a zero-width space in the blueprint (the
    field is `blank=False`, so an empty string is rejected). The page's backdrop is
    `flow_info.background`, which is the **flow's** `background` field — the brand's
    `branding_default_flow_background` is not consulted in 2026.8 and setting it alone shows the
    stock image.
-   The source's `authentication_flow` must be `default-source-authentication`. It is the flow
    that runs **after GitHub returns** and it is what logs the matched user in; pointing it at
    `default-authentication-flow` (the identification screen) makes the callback render the
    login page again, so the browser bounces between GitHub and the portal forever and no
    session is ever created. That loop looks like a cookie or callback-URL problem and is
    neither.
-   `/outpost.goauthentik.io/` has to reach authentik on **every gated host**, so the
    `authentik-outpost` router matches all of them at priority 2000 with no middleware. A
    forward-auth login ends at `https://<app>/outpost.goauthentik.io/callback?code=…`; when the
    app answers that path instead, its own gate sends the browser back to the portal and the
    login loops the same way. `…/ping` answering `204` is the quick check.
-   The brand is `authentik_brands.brand` (the model moved out of `authentik_core`), scoped by
    `domain: ${DOMAINNAME}`, with `flow_recovery: null` and `flow_unenrollment: null`. The
    title is `stuff`, and the mark is the transparent vector `branding/mark.svg` in
    `president/static/web/branding/`, served by the caddy container under `/branding/` on both
    the apex and the portal host — routers with **no middleware**, because the login page loads
    them before there is a session (behind the homepage's forward auth they would be a 302 and
    the page would render a broken image). authentik's own mark is replaced by `branding_logo`,
    so nothing is uploaded into its media store, which the host does not serve over HTTP at all
    (`/media/...` is a 404 through traefik). The backdrop is the Firewatch key art from Steam's
    CDN: the login page is PatternFly's `.pf-c-login`, **not** `.ak-flow-executor` (that class
    only exists once a flow is open), so the artwork and the card glass live in
    `branding_custom_css` on `.pf-c-login`/`.pf-c-login__main`; `branding_default_flow_background`
    is set for the page's prefetch link but is no longer serialised, so on its own it paints
    nothing.
-   **Forward auth is one provider per gated host**, mode `forward_single`, each with its own
    application. Domain mode answered `404` for every host on 2026.8.7, and per-host providers
    also scope the session cookie to a single host instead of sharing one across `DOMAINNAME`
    with the public apps. A provider with no application is a `404` (traefik shows a broken
    request, not a login page) and a provider not listed on the embedded outpost is the same.
-   The outpost needs `config.authentik_host` set to the **public** URL
    (`https://open.DOMAINNAME`). That value is what it puts in the
    `application/o/authorize/` redirect an unauthenticated browser gets; when it is empty the
    redirect is `http://localhost` and login cannot start. `authentik_host_browser` applies to
    standalone outposts only (goauthentik/authentik#12738).
-   Blueprints are discovered in filesystem order, and the system ones create the default flows,
    signing key and scope mappings a custom blueprint references. On a fresh database the custom
    one can be applied first and fail on a missing flow, so `authentik-init` re-applies it once
    the server is healthy. `ak apply_blueprint` exits **0** even when the blueprint is invalid —
    it prints `Blueprint invalid`, which is what the init container greps for.
-   `Setup` (a `Flag`, `authentik.core.apps.Setup`) is what the portal's root redirect reads.
    While it is false, `/` answers `302 /setup` and `/setup` serves the initial-setup wizard —
    anyone who opens the portal sees a setup page instead of the login. Only the wizard sets it,
    and a blueprint cannot, so `authentik-init` sets it with `Setup.set(True)` after applying.
-   The system blueprint for the default authentication flow also owns the identification stage,
    so on a cold boot it can overwrite `user_fields` after our apply and put the
    username/email form back. `authentik-init` re-applies until the stage reads back patched.
-   Debug with `docker compose exec authentik-server ak shell -c '<python>'` and
    `ak apply_blueprint /blueprints/custom/10-stack.yaml`. `state: present` updates the fields
    an entry lists and leaves generated values (client secrets, keys) alone. `!KeyOf` resolves
    within the file; `!Find` needs the row to exist already.
-   The pingvin OIDC client is in the same blueprint; its slug is the issuer path
    (`/application/o/pingvin/`), and only the plaintext client secret is in `.env`. The signing
    key is authentik's own generated keypair. GameVault's client is there too (slug/client id
    `gamevault`, redirect `https://games.DOMAINNAME/api/auth/oauth2/login`, issuer
    `https://open.DOMAINNAME/application/o/gamevault/`); its router has no forward-auth
    middleware because the app runs its own OAuth code flow and publishes bearer-token APIs.
-   The server is gunicorn with `web.workers` Django processes, and by default it retires a
    worker after `web.max_requests` (1000) requests. A replacement answers **`503 authentik
    starting`** for the ~20 s its app takes to boot, and every site gated by forward-auth is
    unusable while it does: the symptom is "remux and the homepage are down" while every
    container reports healthy and the access log shows only a handful of 503s. One browser tab
    looping a login endpoint is enough to retire a worker a minute, which is what happened
    (fixed 2026-11-30 by setting `AUTHENTIK_WEB__WORKERS: 4` and `AUTHENTIK_WEB__MAX_REQUESTS:
    0`, since the pool never needs recycling on a 23 GB host). Check it with `docker compose logs
    authentik-server | grep -c 'Worker exiting'` and read the 503 body — `authentik starting` is
    this, not a proxy fault. The worker container's own periodic `outpost_send_update` can also
    deadlock against a guardian write, so an authentik restart is the reliable way to clear a
    stuck cycle.
-   `authentik-postgresql` and `authentik-redis` are on a private `authentik` network; only the
    server and worker join `traefik`, and nothing but traefik publishes a port. Changing
    `AUTHENTIK_POSTGRESQL_PASSWORD` after first start fails with `password authentication failed
    for user "authentik"` until `${APP_ROOT}/authentik/postgres` is wiped.
