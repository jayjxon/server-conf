# AGENTS.md

Working notes for anyone (human or agent) changing this repository. It describes how the
stacks are wired and the rules that keep them consistent — not the specifics of any one host.

## Ground rules

-   **No AI attribution in commits.** No `Co-Authored-By:` for an assistant, no "Generated
    with …" footer, no emoji trailer. The commit message ends with its own last line.
-   **Do not push without permission.** Commit locally, show what is staged, and wait to be
    told. The deployed hosts pull from this repository, so a push is a deployment trigger.
-   **Hand coding work in another repo to a session based in that repo.** When a prompt asks
    for coding — edits, builds, tests, commits — in a repository other than this one (Remux
    in `~/projects/remux` is the usual case), spawn a subagent session based in that repo, on
    the same model as this session, and hand the task off with all the context it needs. Do
    not do that coding from this session yourself: this session coordinates — it may read the
    other repo to scope the handoff, and it reports back what the child did — while the child
    works under that repo's own `AGENTS.md` and does the edits, builds, tests and commits
    there. Changes to this repository itself (its compose files, `president/` wiring, these
    notes) are done here, by this session.
-   **Parallel requests go to parallel subagents.** When one prompt bundles several requests
    to be worked in parallel (update the president image *and* review the open PRs, say),
    spawn one subagent on the same model **per request**, working concurrently, each
    reporting back on its own — not one subagent serialising the batch. This session
    coordinates and relays the results; the per-repository handoff above still applies to
    any coding inside each request.
-   **No secrets in the repo.** Stack config lives in `.env` files next to each
    `compose.yaml`; those are git-ignored. Only `example.env` is tracked, and it holds empty
    values with a note on how to generate each one.
-   **Ask before anything destructive or shared**: rewriting published history, force-pushing,
    removing data directories, changing DNS or firewall rules outside this repo.

## What is and is not sensitive here

The repository is **public**. Anything committed is world-readable, and stays that way after a
later removal: git history keeps it, so deleting a value in a new commit does not unpublish it.
The only real fixes are rewriting history *and* having GitHub purge the old objects.

**Never in the repo.** These live in a git-ignored `.env` next to each stack, in the host's own
files, or in `local.nix`:

-   passwords, password hashes and the bastion login (an argon2 digest, `OPENCODE_PASSWORD`, …);
-   API tokens and keys (`CF_DNS_API_TOKEN`, `OPENCODE_BASIC_AUTH`, `AUTHENTIK_SECRET_KEY`,
    headplane's cookie secret, headscale's API key, `PENGUPLAY_URL`, …);
-   OAuth client secrets for every provider (pingvin, headscale, and the proxy providers);
-   private keys, `.env` files, session databases, and anything a service generated at first
    start.

`example.env` is the template for `.env`: every value empty, with a comment on how to generate
it. `server.md` and `/etc/nixos/local.nix` are git-excluded on purpose: they carry host-local
values and details (including the host's documented credentials) that do not belong in a public
repo.

**In the repo, and understood to be public.** Not secrets, though some is identifying:

-   `${DOMAINNAME}` placeholders, the stack structure, and every `example.env`;
-   private ranges that describe docker's own pools (`172.16.0.0/12`, `10.0.0.0/8`,
    `192.168.0.0/16`) in firewall and trusted-IP rules — these are functional, not identifying;
-   the GitHub account name `jayjxon`, `/home/jj` paths, and the tailnet address `100.64.0.7`.

Real hostnames and the bastion's LAN address are not committed: write `${DOMAINNAME}`,
`<app>.home.DOMAINNAME`, or a description instead of an IP in a comment. A new host-local value
goes in `local.nix` (see `home/bastion/configuration.nix`), never in a tracked file.

## Telling the owner what happened

The owner often watches from an Apple Watch rather than the terminal. `turnbell-say "…"` —
linked into `~/.local/bin` and configured by `/home/jj/github/turnbell/.env` — sends a Slack DM
that mirrors to the watch and carries a Reply action. The reply is typed back into whichever
zellij pane is running freebuff, so it arrives in the session as a message from `[Jay]`.

-   **A prompt that came from Slack can only be answered in Slack.** Its sender is away
    from the terminal and cannot read the session, so anything the answer needs — the
    finding, the files, the commands run and what they returned, what is left — goes
    through `turnbell-say` as well, not only into the chat reply.

-   **Before the turn ends, send a wrapup in Slack.** A prompt that came from Slack gets a
    final `turnbell-say` message with the details of the answer — what changed, what the
    checks returned, what is left — not only the chat reply. The sender is watching the
    Slack thread, not the session, and an answer that ends without one reads as unfinished.

-   **Every action and decision gets an update, not every command.** Before or as you do
    it, say what you are doing and why: opening a log, reading a file, checking a config,
    changing a file, running a test, building or deploying. When you write a fix, say what is
    wrong, what you will change and why that fixes it, without the code (or with only the few
    lines that matter). A result still gets its own update; do not narrate every shell command
    inside one batch.
-   Send one **every time new information arrives** — a command's result, a file you just
    read, a finding that changes the plan — and say what you are doing with it, before you
    start the next step. Not only at checkpoints, and never held back to the end of the turn:
    an update that lands after the work has moved on is too late to be useful.
-   Put **one fact in each one** — what changed, which file or host, what the command
    returned. A notification that only says "working on it" tells the reader nothing.
-   **Keep each message under about 280 characters**, two short sentences. If there is more to
    say, send several messages, one per fact, rather than one long one: the watch shows a few
    lines, and a long message is unreadable there.
-   **Acknowledge what arrives.** When a message comes from the watch, confirm it in the same
    turn through `turnbell-say` ("got it — doing X"), so the sender knows it landed and knows
    what is happening to it.
-   **Every prompt that arrives over Slack gets a Slack message back.** Send it as the first
    thing in the turn, before the work starts and not only when it finishes — even a one-line
    "on it". A prompt with no message back reads as one that was never received.
-   **A message mid-task does not end the task.** Unless it says otherwise, do what it asks
    and then go back to what you were doing before it arrived: a request about how updates
    are written is not a request to drop the work those updates were about. Finish that, and
    say where it stands, in the same turn.
-   No `turnbell:` prefix on the text: the DM is already turnbell.

## Running things here

Three minutes is the ceiling for any command, and a poll loop has to look at its output at
least every 30 seconds. Anything that needs longer is either known to be long-running (a
`docker compose build`, an image pull, a catalogue import) or is not progress:

-   Split it, or start it in the background and read its log from a normal command.
-   Measure one call before writing a loop of them. A network request here answers in well
    under a second, so a loop that takes minutes is doing per-item work: a Remux `Item`
    detail re-resolves every source for that item (~14 s each, measured 2026-12-02), and
    150 of them is half an hour for nothing.
-   A scan writes to real caches. KotoPlay's CDN rate-limits (429) after a burst, so a
    loop of variants lookups can leave real entries short a source; ask one coordinate at a
    time, or read the log the library already wrote.

## Layout

-   `president/` — the public stack (traefik, authentik, homepage, remux, dispatcharr,
    pingvin, static, headscale, crowdsec, exit node).
-   `home/` — the home stack (traefik on two tailscale ingress nodes, the *arrs, qbittorrent,
    aria2, cross-seed).
-   `home/bastion/` — the NixOS build/VM host (`server.md`): its
    `/etc/nixos` config and the compose stack that serves `*.home.DOMAINNAME`.
-   `common/` — definitions shared by both: the docker socket proxy and the traefik base.
-   Each stack has one `compose.yaml` at its root that pulls service directories in with
    `include:`, plus its own `.env`. Both stacks name their networks explicitly
    (`socket_proxy`, `traefik` with a fixed subnet) because traefik attaches fixed addresses.

## How configuration reaches a container

There is no config renderer anywhere in this repo; the one-shot `<service>-init` containers
(`authentik-init`, `remux-init`, `dispatcharr-init`) exist for state the programs keep in their
own database, not to write config. The three patterns below cover every case; prefer them in
this order before inventing anything else.

1.  **Bind mount the file read-only and let the program expand it.** Traefik reads its rules
    from `common/traefik/rules/`; authentik reads `president/authentik/blueprints/10-stack.yaml`
    and interpolates `!Env` values itself.
2.  **Compose `configs:` with inline `content:`** for small generated files that need a value
    from `.env`. Compose interpolates `${VAR}` into the content and mounts it in. Used for
    traefik's `/.well-known` JSON files and pingvin's `config.yaml`.
3.  **The program's own environment variables** for secrets and scalar settings, e.g.
    `AUTHENTIK_SECRET_KEY`, `AUTHENTIK_POSTGRESQL_PASSWORD`, `AUTHENTIK_GITHUB_CLIENT_SECRET`.

Two things that follow from this:

-   A file mounted through `configs:` (or a bind mount) cannot be written to, and Docker cannot
    create mount points inside a read-only bind mount. Mount generated files on the container's
    own filesystem and point the program's `root`/`path` at them, instead of mounting into a
    read-only directory.
-   Changing a value that ends up in a `configs:` payload or a mounted file **does not**
    recreate the running container. `docker compose up -d` succeeds and keeps the old config;
    use `docker compose up -d --force-recreate <service>`.

## `.env` gotchas

-   Compose interpolates `.env` values. Any value containing `$` — an argon2 digest is the usual
    case — must be **single-quoted**, or every `$` doubled. Unquoted, `$argon2id$v=19$…` is
    silently reduced to its tail, and the failure looks like a wrong password.
-   `${VAR:?message}` makes a variable required: `docker compose config -q` fails without it.
    `${VAR:-}` keeps a feature optional, so the rest of the stack still comes up. Use the first
    for things the stack cannot run without, the second for opt-in services.
-   `docker compose config -q` is the cheap validation step; it catches missing variables and
    malformed includes without touching anything running.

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
    key is authentik's own generated keypair.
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

## Traefik and CrowdSec

-   CrowdSec is **disabled** right now: the `include:` in `president/compose.yaml` is commented
    out and `middlewares-crowdsec@file` is absent from
    `TRAEFIK_ENTRYPOINTS_WEBSECURE_HTTP_MIDDLEWARES`. Its `crowdsecurity/http-probing` scenario
    banned the owner's own address because dispatcharr answers 404 for uncached artwork
    (`/api/vod/vodlogos/<id>/cache/`), so enforcement was turned off instead of tuned. Config,
    plugin and the decision database are untouched; restoring the two lines re-enables it.

-   The bouncer plugin (`maxlerebourg/crowdsec-bouncer-traefik-plugin`) is downloaded from the
    catalogue on first start and cached in `APP_ROOT/traefik/plugins`; without egress traefik
    will not start.
-   Traefik requires `CROWDSEC_BOUNCER_LAPI_KEY`, but the key only exists after crowdsec has
    run once. On a fresh host the order is: `config -q` with a throwaway key → `up -d
    socket-proxy crowdsec` → `cscli bouncers add traefik-bouncer` → write the real key → `up -d`.
-   Certificates come from ACME with the Cloudflare DNS-01 challenge, so the DNS records do not
    need to exist for issuance — but the token needs `Zone → DNS → Edit` on the zone.
-   CrowdSec reads traefik's access log read-only and only logs the status classes it is
    configured for, so an empty log is not proof that traffic never arrived.

## Dispatcharr

-   The image is pinned by digest to 0.34.1 (build 20261117232533), because that is
    where #1899 (`4c9da231`) started answering HEAD on `live/<user>/<pass>/<id>` and
    `/proxy/ts/stream/<id>`: `401`/`404` with `Allow: GET, OPTIONS, HEAD` instead of a
    `405`. That HEAD is exactly what Jellyfin's tuner probes before it enables a channel,
    so an older image leaves a 24/7 channel dead in Jellyfin while it still plays in
    dispatcharr's own player. Bump the digest deliberately, and on the host
    `docker compose pull dispatcharr` before `up -d`: `up -d` reuses an image that is
    already there.
-   It keeps no login of its own. The router carries authentik's forward-auth **plus** a
    headers middleware that sets `X-authentik-username`; dispatcharr's `reverse_proxy_auth`
    CoreSettings row names that header and its SPA calls `POST /api/accounts/auth/proxy-login/`
    on load to swap it for a JWT.
-   Both halves live in dispatcharr's own database, i.e. host state rather than repo state, so
    they are created by `dispatcharr-init`: a one-shot sidecar that shares the container's
    network namespace (postgres and redis run inside it, so `localhost` is the only way to
    reach them). It runs on every `up -d`, retries for three minutes, and is a no-op once the
    rows exist. Without it a fresh volume serves the first-run setup page, which then needs an
    allowed IP or a manual `createsuperuser`.
-   The header is only honoured when the peer is in `DISPATCHARR_TRUSTED_PROXIES`; that is why
    the compose file pins traefik's single fixed address (`/32`, its `ipv4_address` on the
    `traefik` network) instead of the whole subnet. Traefik overwrites the header, so a client
    cannot assert an identity of its own — the middleware, not the app, is the gate.
-   Because everyone arrives as that one account, the only identity that can reach the app is
    the GitHub-backed user: another account cannot exist (no enrollment flow), so there is no
    "other user" to refuse.
-   The provider's 24/7 channels probe slowly: the upstream takes ~8s to connect and ffprobe
    needs another ~12–14s before it reports stream info (H.264 + E-AC3 + a private-data
    track, against ~1s for a normal news channel). Remux probes before playback and kills
    ffprobe at `ProbeTimeoutSecs` (20s by default), so the first play after idle used to fail
    with `stream probe failed — no usable streams`. That is why the same channel plays in
    dispatcharr's own player, which just consumes the TS. Both ends are raised by the init
    scripts: remux's `ProbeTimeoutSecs` to 60 in `president/remux/init.py`, and
    dispatcharr's `channel_shutdown_delay` to 60s in `dispatcharr-init`, the latter because
    at the 0s default the channel is torn down between the probe's close and playback's
    reopen and the reopen gets a `503` (`Teardown or pending shutdown`).
-   Three more proxy settings are floors `dispatcharr-init` raises, guarded like the delay
    so a value raised in the UI stays: `connection_timeout` to 25s, `stream_startup_timeout`
    to 20s, `max_retries` to 5 and `stream_retry_timeout` to 5. At the 10s connection
    default that provider's healthy 8–15s stutter reads as `Stream unhealthy … no data for
    10.3s` and fires a health switch that restarts the upstream reader; at the 8s startup
    default it asks for a switch `after 8.0s with no startup data` on a stream that then
    works. `new_client_behind_seconds` is **not** set there: it is how far behind live a new
    client starts, so it is also exactly how much every reconnect replays — 30s (default 5)
    replayed 33.7s of already-watched content on a reconnect (measured 2026-12-04), and the
    cushion cannot exceed `redis_chunk_ttl` (60s), past which a client starts at the oldest
    retained chunk instead. Lowered to 15 by hand; 0 removes the repeat and the cushion.

## Pterodactyl (game servers on president)

`president/pterodactyl/compose.yaml` runs the **panel** (web UI, MariaDB, Redis) as part of
the president stack. The game servers are not compose services: **Wings**, the node daemon,
creates each one as its own Docker container on demand. Wings is host state on president - a
systemd unit running `/usr/local/bin/wings`, `/etc/pterodactyl/config.yml`, and the
`pterodactyl_nw` docker network (`172.31.0.0/16`; docker's default pool overlapped the
bridges the other stacks already use).

-   The panel listens on `8080` and is tailnet-only (`http://100.64.0.1:8080`); nothing in
    OCI's security list publishes it. The admin account is made with
    `php artisan p:user:make` inside the panel container; credentials are not in this repo.
-   Game ports are public: OCI's security list opens the game ports (e.g. TCP
    `25565-25566`). Allocations must use the address the VNIC really has (the private one):
    the public IP is 1:1 NAT and is not on the interface, so binding it fails with
    `cannot assign requested address`.
-   DNS is **manual, not auto-mapped**: a Cloudflare `A` record per subdomain (all to the
    same public IP, DNS-only - Minecraft is not HTTP) plus a `_minecraft._tcp.<sub> SRV`
    record naming that server's port, so players connect to `mc-<name>.${DOMAINNAME}`
    without a port and without the tailnet. `CF_DNS_API_TOKEN` is only for traefik's ACME
    challenge; adding a server in the panel creates no records.
-   Wings listens on `8443` (daemon) and `2022` (SFTP); the panel container reaches it
    through the host, which needs the extra firewall rule described under "Host firewall".
-   The host is aarch64: game images need an arm64 build (the yolks java images and
    `itzg/minecraft-server` have one; Paper 26.1+ needs the `java_25` image).

## The bastion stack (`home/bastion`)

The bastion host runs NixOS. `home/bastion/compose.yaml` holds one container, traefik (host
networking), the edge for `*.home.DOMAINNAME`; OpenCode's web UI is a systemd service on the
host itself (`home/bastion/opencode.nix`) so the agent can manage the machine. (Incus and
freebuff were removed; libvirt stays a host service.)

-   **It is tailnet-only by construction.** The NixOS firewall allows TCP `80`/`443` on
    `tailscale0` and nothing else (`configuration.nix`), and the names resolve to the node's
    tailnet address (`100.64.0.7`) through ordinary public A records. A LAN or internet client can
resolve them and has nowhere to route. `8443` (incus UI) and `9090` (cockpit) are no longer in
`allowedTCPPorts` at all.
-   **No forward auth on these hosts any more (removed 2026-12-08).** They are tailnet-only
    at the firewall, and the authentik hop left the opencode web UI with CORS failures
    against the portal and a stale login state that only a hard reload escaped. The tailnet
    is a single-account boundary, so the gate added a second login without adding an
    identity. The `<app>-outpost` passthrough routers went with it, as did the `home.`
    hosts in the president stack's `authentik-outpost` router, the
    `fwd-{cockpit,opencode,chrome}` providers and their applications. (If a host ever needs
    the gate back: `forwardAuth` sends the *auth URL's* `Host`, and the outpost picks the
    `forward_single` provider from that `Host`, so each host needs its own
    `/outpost.goauthentik.io/auth/traefik` address plus a passthrough router for the
    callback - pointing them all at `open.DOMAINNAME` answers 404.)
-   Backends are on loopback: cockpit answers plain `http://127.0.0.1:9090` because its
    authless listener implies `--no-tls`, and opencode's host service listens on `127.0.0.1:4096`.
The public certificate comes from the Cloudflare DNS-01 challenge — the names resolve to a
tailnet address, so HTTP-01 cannot be answered.
-   **OpenCode has no OIDC support**, so its web UI gets its server credential injected by
    traefik: `opencode serve` always requires its own server password for API calls, and the
    web client would show a password prompt. A `headers` middleware (`opencode-basic`)
    injects `Authorization: Basic …` on the way to the backend, so the browser goes straight
    into the app. `OPENCODE_PASSWORD` and `OPENCODE_BASIC_AUTH` in `/srv/bastion/.env` are the
    two halves of that credential and must agree; the header is base64 of
    `opencode:<password>`.
-   **OpenCode runs on the host, not in a container**, so the agent gets the host's tools and
the repo: `opencode.nix` runs `pkgs.opencode serve` as `jj` with `HOME=/home/jj`, puts
`/run/wrappers/bin` ahead of the system profile on the service PATH (wrappers first, or
`sudo` resolves to the non-setuid binary and fails), and grants `jj` passwordless sudo
(`security.sudo.extraRules`) so it can run `nixos-rebuild` and install system packages. State
is `~/.local/share/opencode`, config `~/.config/opencode`, and the repo is cloned at
`~/projects/server-conf` and registered as a project. The package version follows the
system's nixpkgs channel (2.3.0 on 2026-12-07, where the container had 2.4.5).
-   **cockpit has no login of its own; the tailnet is the only boundary.** The
module's socket-activated `cockpit-tls` always renders the PAM login page, so `configuration.nix`
never starts that socket and runs `cockpit-ws --local-session=<bridge>` instead: it serves the
shell to anything that reaches `127.0.0.1:9090` and runs the bridge with no authentication step at
all. `--local-session` requires `--no-tls` (and is mutually exclusive with `--for-tls-proxy`),
which is why `services.cockpit.settings` sets `Origins = https://cockpit.<domain>` with
`ProtocolHeader = X-Forwarded-Proto`. The `Origins` line is the load-bearing one: cockpit derives
the expected origin from the plain-http listener, so without it the shell's websocket is refused
with `received request from bad Origin` (with it, the handshake answers `101`). The CSP comes
back naming `ws://`, which is harmless because it carries `'self'` and that covers `wss` on an
https page. Two traps found on the way: section names in `settings` carry no brackets (a quoted
`"[WebService]"` is written as `[\[WebService\]]` and cockpit rejects the whole file), and
`Origins` needs `lib.mkForce` because the module already defines it. The bridge runs as **root**
— this is the admin panel, and a
jj-owned bridge would put a sudo password prompt back in front of every privileged page. The
trade-off is that a process on the host can reach `127.0.0.1:9090` without a credential, the same
trust `pilot` already has through incus-admin.
-   **Incus logs in through authentik itself**, on top of the gate rather than instead of it: the
UI's login button goes to the portal, so no browser certificate has to be trusted and
`incus config trust add` is not needed. The client is `incus-provider` in the blueprint — public,
no secret, redirect `https://incus.home.DOMAINNAME/oidc/callback` — and the daemon holds only
`oidc.issuer`, `oidc.client.id` (`incus`) and `oidc.scopes` (`openid,email,profile`). Those three
are host state in incus's database, set with `incus config set`, not repo state; the commands are
in `configuration.nix`. `oidc.audience` stays unset on purpose so incus accepts tokens issued for
its own client id. Every OIDC identity gets full access (incus has no role handling without
OpenFGA), which is safe only because authentik has exactly one account.
-   The rules file is compose `configs:` with inline `content:`, not a bind mount, because the
file provider does not expand `${DOMAINNAME}`. Mount **into** `configs`, never into a bind
mounted rules directory: docker materialises the payload inside the host directory, and a stale
file there keeps serving routers after the compose entry is removed (that is exactly what a
reverted VPS change did).
-   `docker compose up -d` does not recreate a container when only a `configs:` payload changed;
use `up -d --force-recreate traefik`.
-   **The GPU is host-level, and nothing else gets it.** A GTX 750 Ti (Maxwell, 2 GB) on
    `legacy_580` (580.196.07) — driver 620 dropped Maxwell — with `hardware.nvidia.open = false`,
    because the open modules start at Turing. `hardware.graphics.enable = true` is set by hand:
    with `services.xserver.enable` false nothing else turns it on, and without it
    `/run/opengl-driver` (the `libEGL_nvidia`/`libGLX_nvidia` a browser needs) does not exist at
    all — `nvidia-smi` works and GL still does not. `services.xserver.videoDrivers = [ "nvidia" ]`
    plus `modesetting.enable` bind `/dev/dri/card1` and `/dev/dri/renderD128` to the nvidia
    driver; nouveau is blacklisted by the module.
-   A **reboot** is what loads the driver: `modprobe nvidia` before it reads
    `/run/booted-system/kernel-modules` and cannot succeed, so `nixos-rebuild switch` alone
    leaves `nvidia-smi` answering `couldn't communicate with the NVIDIA driver`.
-   **Incus containers cannot share it.** `nvidia.runtime = true` fails in the container's nvidia
    mount hook, `incus config device add <c> gpu gpu` refuses with `NVIDIA GPU "0000:01:00.0" is
    missing its UUID`, and `nvidia-container-cli` cannot start at all — NixOS has no
    `/etc/ld.so.cache`, so it reports `load library failed: libnvidia-ml.so.1`. `unix-char`
    device nodes start a container that sees `/dev/nvidia*` but has none of the driver's
    libraries, so there is no GL in it. GPU work belongs on the host; a VM would need VFIO and
    there is only the one card.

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
-   CrowdSec is disabled (above), so nothing bans abusive IPs at the edge. authentik has its own
    brute-force protection and the portal has no password to guess; remux relies on
    `middlewares-login-guard` (5/min per IP, `429`, no ban) for the same job. Re-enabling
    CrowdSec needs a whitelist for your own address and an exclusion for dispatcharr's artwork
    404s.
-   Every container on the `traefik` network can still reach `dispatcharr:9191`, but the
    header is only honoured from traefik's `/32`, so a compromised sibling cannot assert
    `X-authentik-username: jayjxon`. A dispatcharr-only network would close the reachability
    itself. The same holds for the other gated apps: they are reached through traefik, and
    authentik's identity headers are only produced by the outpost.
-   Images carry `latest`/`stable` tags (`caddy`, `headscale`, `error-pages`, `pingvin`,
    `gluetun`, `tailscale`), so any `pull` is an unreviewed upgrade. Dispatcharr was one of
    them: its `latest` moved to a build that fixed Jellyfin's tuner probe and the running
    container never saw it, so it is digest-pinned now.

## Library and the stream gateway

-   `gateway/` is the whole codebase and one image: `stream_gateway.py` (the public, content-keyed
    front door), `library.py` (the request tree, `/api/variants` and the proxy), `koto.py` +
    `anime_library.py` (the KotoPlay client and its `.strm` service), and `providers/`, which is
    where the sources live. The `stream-gateway`, `library` and `anime-library` compose services
    run that image with a different `command`.
-   A source is a `Provider` in `providers/` — `cno.py` for the press mirrors and CNO,
    `kotoplay.py` for anime, `lemovie.py` for LE-Embed, `movy.py` for Movy,
    `vidsrc.py` for VidSrc — and answers two questions
    for a TMDB coordinate: `variants(media)`
    (quality, codec, bitrate, audio track) and `open(media, variant)` (a
    `Playlist`: manifest text, base URL, referer, transport). It also owns what a proxy token has
    to carry (`token`) and how one of its URLs is fetched (`fetch`/`fetch_text`), so the library
    never has to learn a source's quirks. Adding one is a module and one entry in
    `library.build_registry`. Only press, LE-Embed and KotoPlay are registered there right
    now: measured 2026-12-04 over eight titles, movy's `/seed` answered `403` for every one
    and every VidSrc title came back captcha-gated, so both offered no rendition while
    VidSrc still cost ~0.4 s of every listing. Their modules and tests stay; register them
    again when those endpoints answer from this host.
-   **LE-Embed** (`LEMOVIE_BASE`, the player `lemovie.site` embeds) is one rung and wrapped bytes.
    Its page is server-rendered with `streamUrl` (a signed, expiring
    `/playlist-linode/<kind>/…/master.m3u8?token=…`) and `XOR_KEY = 0xA5`, so the master is read
    per resolution rather than constructed. A fragment on `segments.lemovie.site` arrives as a
    **PNG whose payload is the media**: the header is walked to its IEND chunk and every byte after
    it is XORed with `0xA5` — what that player's own hls.js `fLoader` does — so `fetch()` strips and
    descrambles before the proxy sees it (handing the wrapped bytes on makes ffmpeg read an image,
    and the library reports a placeholder). The CDN answers 403 without the embed page as Referer,
    which the playlist's `referer` carries into every token. The master names one video rendition
    plus separate audio and subtitle playlists, so a listing is `1080p • LE-Embed`.
-   **Movy** (`MOVY_API`, `https://api.wecollege.net`) is the only source that **encrypts its
    answers**, and its payload cipher is ported rather than run: `/seed?mediaId=<tmdb>` hands out
    `{"seed", "ttlMs"}` for free, then `/<server>/sources` (miami, then boise — the two the site
    itself calls) answers a base64url body that is a keystream XOR with a `mvm1` header, keyed by
    the seed and the media id. `_keystream` is the player's own `STREAMCRYPTO` decoder, checked
    against it word for word in `test_providers.py` (`node` and Python agree on
    `0x803E467B 0xFE4BF095 …`). The decoder's state is a **sparse** 61-slot array in JS and
    `d in S` decides a branch, so the port tracks which slots were written; zero-filling them
    deciphers to garbage with no useful error. A bad or stale seed is refused by the API
    (`401 STREAMCRYPTO_SEED_INVALID`), so it is re-minted, never retried.
    `seasonId`/`episodeId` are the **season and episode numbers**, not TMDB ids, and a movie is
    asked with neither. The listing names a real `master.m3u8` next to the per-quality
    playlists (`sources`), so the adapter is an ordinary adaptive one: `variants()` reads the
    master's `BANDWIDTH`/`RESOLUTION`/`CODECS` and the size is bitrate over the runtime of one
    rendition (one extra fetch); a listing that ever names no `playlist` gets a synthetic master
    with only `RESOLUTION`. Every URL there carries an `?s=` signature, and `open()` re-reads the
    master so a lapsed one is re-resolved instead of handed to a player as a 403. The host's
    chain has no Authority Key Identifier, hence `https_context()`.
-   **VidSrc** (`VIDSRC_BASE`, `https://vidsrc.sh`) is an embed, not an API, so the adapter
    walks the player: `vs_src.php?type=movie&id=<tmdb>` (or `type=tv&id=<tmdb>/<s>/<e>`)
    answers the player's URL, that page's `window.CFG` names `playerUrl`, the player page's
    `window.CONFIG` carries the api token, and `data.vidsrc.sh/api.php?…&stream_urls&api_token=`
    answers the streams. **The listing is encrypted** and the decryptor is a per-answer
    WebAssembly module (`vs.wasm_url`): its `alloc`/`decrypt` exports are run by `node` (the
    image already installs it for CNO's gate), and the plaintext is a newline-separated list of
    `/pl/<P>` URLs. A listing that is already a list is used as it is. The api token is
    IP-bound and is **single-use** (a second `api.php` call with the same one is a `403`), so
    the three player-page hops cannot be cached away; it is refused (`rateLimited`, no
    `apiToken`) on a gated page, which a playlist cannot solve, so that is a clean miss. The
    decryptor is named by `w` and its bytes were identical for every listing sampled, so it is
    read once and cached rather than per title.
-   VidSrc's playlists are **static and tokenless** and every request needs a token:
    `GET <stream-host>/generate.php?api_token=<api token>` answers a four-hour JWT bound to this
    client's /24. That token is bound to the address, **not to a title**, so it is kept per
    stream host and reused while it is live; a 403 from `fetch` mints once more. The player
    stamps `?token=` onto the master, each rendition and each segment, so `fetch` does too. The
    stream host wants the **player page** as Referer and answers Cloudflare's "Attention
    Required" 403 without one, which reads like the source being down; any `/embed/…` path on
    that host is accepted (verified 2026-12-04), so the Referer can survive a host's rotation.
    Its chain also has no Authority Key Identifier, hence `https_context()`; connections go
    through the shared `UpstreamPool` because the player host is read twice and the stream host
    three times per resolution. Media is MPEG-TS under fake names
    (`/content/<hash>/<hash>/page-0.html`, served `text/html`), which the proxy rewrites as
    `.ts`. The API names no caption tracks, so this source contributes none.
-   A cold VidSrc resolution is **eight serial requests** and measured 1.57–1.70 s from this
    workstation on 2026-12-04 (vs. 1.78 s before the pool, token reuse and decryptor cache);
    the walk can be shortened no further because the api token is single-use. Hitting the
    embed in a burst gets the address rate-limited: every title then answers a gated page and
    reads as `vidsrc gates … behind its captcha`, which is transient, not a missing source
    (observed 2026-12-04 after a run of probes). The source is kept only while it resolves
    inside the owner's three-second bar; if it stops, drop it from `build_registry` rather
    than adding a retry.

-   A pinned rendition is `/play/<kind>/<tmdb>[/<s>/<e>]/<source>/<height>[/<lang>]`. The audio
    track is in the path, not the query, because Remux dedupes a plain-HTTP stream by URL with
    the query stripped and KotoPlay offers sub and dub at the same quality. Proxy tokens carry
    the provider (`p`), so `/p/…` dispatches to the `fetch` that served the playlist.
-   A provider may map an upstream URI to the host that actually serves it (`normalize`,
    identity by default). CNO needs it: its master names each rendition on `beta.cno.to`, which
    answers `/api/v/...` with a redirect and then a 404, while the apex (`cno.to`) serves it.
    Without the mapping every rendition the player asked for came back `502` from the proxy
    while the same URL fetched directly worked.
-   `hls.py` holds the shared playlist plumbing: the signed token (`Signer`), the URI walk
    (`rewrite_manifest`, with hooks for a token payload, a rendition cap, a segment callback and
    the per-line suffix ffmpeg needs), `pin_variant` and `cap_master`. Both providers rewrite
    through it; the library supplies the public URL and the signer.
-   A rewritten master carries **no caption renditions**: the `#EXT-X-MEDIA TYPE=SUBTITLES`
    lines (and the `SUBTITLES=` reference) are stripped. A caption rendition's segments are
    WEBVTT, and ffmpeg refuses a master that names them like media — `detected format webvtt
    … mismatches allowed extensions in url …` — so one bad group fails the whole source. LE-Embed
    declares up to 13, which is why probing The Dark Knight walked them for ~12 s and then failed
    and its cold `PlaybackInfo` took 27 s. Captions reach a player as their own tracks
    (`/api/subtitles` → `/p/<token>.vtt`), never from the master.
-   Only the **default audio rendition** is advertised: `PLAY_AUDIO` (default `default`) keeps
    the provider's `DEFAULT=YES` track and drops the rest; `all` keeps every language. Each
    rendition is one more playlist a probe must fetch, and LE-Embed's are ~1.4 MB of rewritten
    segment tokens — six languages cost ~5 s of every probe. `/api/config` reports the setting.
-   KotoPlay has no lookup by TMDB or MAL id (`/data/anime` takes a slug only), so
    `koto_index.Index` bridges it: the anime-lists dataset (`ANIME_LISTS_URL`) maps
    `(kind, tmdb, season)` to a MAL id, and a scan of `/data/browse` (empty keyword lists the
    whole catalogue, 30 per page, ~350 pages in a few seconds) maps that to a slug. Both are
    cached under `ANIME_DATA_DIR` on a TTL and the index warms in the background on first use;
    `/api/config` reports its counts and any error.
-   A KotoPlay track is **one quality**: its servers (`HD-1`, `Vidstream-2`) hand out a media
    playlist with no `RESOLUTION`/`BANDWIDTH`, so the rendition is listed as `Auto` (`auto` in
    the stream filename) even though ffprobe reads it as 1920x1080 H.264. Only CNO states its
    ladder, which is why CNO's entries carry `1080p`/`720p` and sizes and KotoPlay's do not.
-   `gateway/providers/cno.py` sends `x-player-key` to VidNest. That key is a single
    fixed constant compiled into VidNest's own bundle
    (`https://vidnest.pro/assets/index-<hash>.js`); there is no endpoint that issues keys, and
    a generated one is rejected (`401`). `PRESS_PLAYER_KEY` only exists to override the
    built-in value if upstream ever rotates it — it cannot be minted.
-   The upstream source codes are **not** hardcoded: the adapter reads the player's source
    menu out of that bundle (landing page → its demo title page → the bundle) on first use and
    re-reads it every `PRESS_SOURCE_TTL` seconds (default 6h). `PRESS_SOURCES` is an override
    for pinning an order or working around a broken upstream; empty is the normal setting. A
    failed read keeps the previous list, and `/api/config` exposes `sources_discovered` and
    `source_discovery_error` so a stale list is visible.
-   Some sources are handed out wrapped: `https://s1.flixcdn.cyou/proxy?url=<target>&data=<b64>`.
    The blob decodes to `Origin=https://vidrock.to|Referer=https://vidrock.to/`, and the target
    (`vercetti.org`) answers `403 Forbidden / Origin: (none)` without them. `_unwrap` fetches
    the target directly and caches the headers per host, because the wrapper's own `/f/…`
    segment paths only ever answer with a placeholder image. The `/p/` proxy token carries the
    same headers (`h`) so the player's segment fetches keep them.
-   That placeholder is a **1×1 PNG padded to megabytes**, not a missing episode. As of
    2026-11-29 `vercetti.org/seg/…` returns it for every request shape tried (IPv4 and IPv6,
    HTTP/1.1 and HTTP/2, with and without the player key, every referer/path variant) from
    both this workstation and the VPS, while the playlists themselves are valid. So the media
    is withheld from this client, and hits like Breaking Bad `1396/S01E01` or Voltron
    `66558/S03E02` stay a clean `404` with
    `the upstream served a placeholder image, not video`. Titles on `vidora` (paretocdn /
    hscow) and CNO still play — movies and most TV — so the flag is on that one upstream, not
    on the adapter. Fixed 2026-11-29 for CNO's half (below); the split into `vercetti`/`cno` as
    separate candidates is what made it visible.
-   CNO (`PRESS_CNO_BASE`, `https://beta.cno.to`) is gated: `/screen/master/…` answers
    `403 {"error":"Open this from the site"}` unless the query carries `g=<token>`, and the
    token is minted client-side by `/screen-api/pass.js`. That script is regenerated per
    request — different constants, different PRNG, different DOM facts each time — so it is
    not worth porting: the adapter writes the challenge plus a DOM stub to a temp dir and runs
    it under `node`'s `vm` module, which is why the image installs `nodejs`. The token is
    `base36(<expiry unix>).<12 chars>.<16 chars>`, lives ~48 h, and is cached until it is 2
    minutes from lapsing; `/api/config` reports `cno_gate` and `cno_gate_error`.
-   CNO's **renditions moved to the apex host** (2026-12-01, caught 2026-12-01). A master
    lists them as `/api/v/<token>` URIs, and `beta.cno.to` answers each with
    `301 Moved to /api/v/<token>` — the same path — followed by `404`. Every title whose
    master splits audio into an `#EXT-X-MEDIA` group (all anime: Chainsaw Man `114410`,
    AoT `127532`) therefore failed while movies, which use `/screen/pl/…` and never moved,
    kept playing — the symptom reads as "CNO is down". `https://cno.to/api/v/<token>`
    serves the playlist, but only over **HTTP/2**; HTTP/1.1 gets Cloudflare's
    `403 Attention Required` page, which is what a pinned `cno` play used to report.
    `PRESS_CNO_MEDIA_BASE` (default `https://cno.to`) is where `_cno_home` sends those URIs,
    `cno_transport` puts every CNO playlist fetch through `curl --http2`, and the referer
    stays CNO's own: `cno.to` still answers `403` to a `vidnest.pro` one.
-   CNO's CDN (`v.lumenbox.top`, `v.sparkwick.top`) answers **403** to a `vidnest.pro`
    referer and plain `200 video/mp2t` to CNO's own or to none, so a CNO manifest's segments
    are proxied with `https://beta.cno.to/` (`_host_referers`, learned per host). Segment URLs
    carry fake extensions (`.png`, `.mp4`, `.webp`) but are real transport streams or fMP4.
-   Quality switching is the player's, and it works because the ladder actually reaches it:
    `/play/…` answers with the **master** playlist, every rendition rewritten to a
    `/p/<token>.m3u8` that serves that rendition's own playlist (nested manifests are rewritten
    too, keeping the referer and `x=curl` transport). The `BANDWIDTH`/`RESOLUTION`/`CODECS`
    attributes are passed through untouched, which is what an ABR player reads to decide when
    to move down. Proxy tokens carry no expiry, so a switch minutes into playback still
    resolves. `PRESS_MAX_HEIGHT` (default `0`, i.e. everything) trims the top of the ladder;
    `_cap_master` keeps the smallest rendition if none fit under a cap. `/api/config` reports
    `max_height` and `adaptive`.
-   The top rung is not always playable at realtime: the 1080p Blues Brothers source measured
    ~0.5x. Offering it is fine (that is what makes an ABR player step down on its own) but it
    means a client may stall once before it drops, and `PRESS_MAX_HEIGHT=720` is the way back
    to the old behaviour if the box cannot carry the bitrate.
-   Two costs dominate a cold start, and both are avoidable. Validation probes **one**
    rendition, so it is the default (1080p, or the pinned height) that is checked first, not the
    4K rung — the master is what the player receives, so probing the top tier spent seconds and
    megabytes to learn nothing extra; the rest of the ladder is only tried if the default fails.
    And the VidNest mirrors are asked **together**, taking whichever answers first, because one
    slow mirror used to hold a play request for the sum of four lookups. Measured on *The
    Matrix*: cold `PlaybackInfo` 6.2 s before, 1.7 s after. The mirror lookups also start
    **before** CNO's own master is asked for, not after it fails: a title both sources miss
    used to pay CNO's `404` (~1.3 s) and only then begin the walk, so the miss cost the sum
    of the two waits (4.5 s on *Fight Club*, 3.2 s of it the walk). A walk that misses now
    costs the slower of the two, not both.
-   The representation the resolver already fetched travels with the cached resolution —
    `Press.choose_stream` returns a `Playlist` carrying `text`, and that answer is cached per
    coordinate (`PRESS_CHOOSE_TTL`, 1800 s; a miss for `PRESS_CHOOSE_MISS_TTL`, 60 s) — so
    playback does not fetch the master a second time and `/api/variants` followed by a play
    costs one resolution, not two. The winning mirror is in `Playlist.fields["source"]`, **not**
    on the provider: a `chosen_source`/`chosen_text` pair was shared state, so two viewers
    resolving different titles at once could be handed each other's playlist.
-   The caches are sized for three viewers, not one session: `PRESS_RESOLVE_TTL` 1800 s
    (miss 120 s), `PRESS_VARIANT_TTL` 21600 s in the library, `GATEWAY_CACHE_TTL` 1800 s
    (miss 30 s). A variant list only describes a title, so it is safe to keep for hours;
    a resolved master is kept for half an hour because upstream URLs do go stale.
-   `/api/select` validates the season's episodes **concurrently** (`PRESS_VALIDATE_WORKERS`,
    4) and writes nothing until they all pass, so a 20-episode season costs roughly a quarter
    of the time and a failure leaves no half-written tree. `Registry.variants` asks every
    provider at once for the same reason: a slow source must not delay another's answer.
-   A rendition's **media playlist** is cached by the proxy too (`PLAY_PLAYLIST_TTL`, 120 s,
    `PLAY_PLAYLIST_SIZE` 32). It is fetched twice in one play — Remux probes it before it
    offers the source, then the client fetches it to start — and for a source that lists a
    whole title in one document that is a large request: LE-Embed's is 1.28 MB and took 0.92 s
    while each of its segments answered in 0.04-0.05 s (measured 2026-12-05), so LE-Embed's
    probe read 2.45 s against CNO's 0.88 s and KotoPlay's 0.44 s. The rewritten body is kept
    (its tokens never expire, and these are VOD playlists), so the second request answers in
    ~0.002 s; a master is not stored here because the gateway already caches it. A caption
    file fetched by token is passed through unrewritten and is part of the same key.
-   A prefetched segment is only served to a request that carries no Range — and ffmpeg
    (`Lavf`) sends `Range: bytes=0-` on **every** request, playlists and segments alike
    (verified 2026-12-05 through a header-logging stub). So the cache was never hit by the
    client that matters: `/p/` fetched each segment from the upstream while the prefetch was
    filling memory beside it. `bytes=0-` is now normalised to no range (`OPEN_RANGE_RE`) and a
    prefetched 1.25 MB segment answers in 0.002 s; a bounded range, which is what seeking
    uses, still goes upstream untouched.
-   Segments are fetched **ahead** of the player. Rewriting a rendition's playlist registers
    its segment order, and the adapter pulls the next `PRESS_PREFETCH_AHEAD` (6) with
    `PRESS_PREFETCH_WORKERS` (4) threads into a per-process LRU capped at `PRESS_PREFETCH_MB`
    (192). `/p/` answers a hit from memory — measured 1-50 ms against 7-25 s from the
    upstream — and warms the window behind whatever the client asks for. A failed prefetch is
    dropped, never surfaced: the request path still fetches on demand. `/api/config` reports
    the `prefetch` counters.
-   Measured on 2026-11-29, the upstream latencies are the real problem, not CPU: a remux
    (`-c copy` of 60 s) costs ~0.3 s CPU, about half a percent of one core, while one
    upstream delivered 60 s of video in 89 s and individual segments took 0.9-25 s. If a
    client buffers, look at the CDN before the box.
## Remux and the catalogue addon

`president/remux` runs [Remux](https://github.com/lostb1t/remux), a Jellyfin-compatible server
that resolves a stream only when something is played. It holds no media: `${APP_ROOT}/remux` is
its SQLite database, logs and bundled web client. The catalogue comes from one place and the
streams from another.

-   The image is a **fork**, `ghcr.io/jayjxon/remux:item-media-sources`, built by the fork's
    `fork-image` workflow from upstream `main`. #799 (keep a stream that needs request headers
    on the relay instead of 302'ing the client at it) merged upstream on 2026-12-03, as did
    every other patch the first builds carried: #798 (`requestHeaders` to ffprobe), #800
    (`behaviorHints.proxyHeaders`), #801 (`behaviorHints.notWebReady`), #797's detail sources
    (replaced upstream by "single-item routes ignore `Fields`", `bc7c4ecf`), #848, #849, #851
    and #866. The 300 s addon-stream cache is a patch no more: #826 made the TTL a server
    setting (`StreamTtlSecs`, clamped to 10–3600 s) and `remux-init` sets it to 300, because
    PenguPlay rate-limits. The one patch the fork still carries is #832 (still open: a recorded
    title starts ffmpeg on its first segment request, which is what stops a resumed play from
    restarting the transcode every few seconds), in `api/hls.rs` and `playback/engine.rs`.
    #850 (serve a stale stream list and refresh it behind the request) was dropped in the
    2026-12-03 sync: it gives `AddonService::refresh_streams` an `allow_stale` argument that
    upstream's newer call sites do not pass, and #851 covers the empty-answer case it existed
    for.
    No release carries #799 yet — `v0.42.1` predates it and the 2026-12-03 nightly's
    `gc916603f` is two commits behind the merge — so go back to upstream only once a release
    or nightly includes it. `fork-image` is refreshed with `git merge upstream/main`; on a
    conflict in `api/hls.rs` keep the fork's file, since #832 rewrites that restart path.

-   The library comes from Remux's **built-in TMDB addon**: `popular_*`, `top_rated_*` and
    `trending_*` for movies and series, enabled with `maxItems` (5,000 movies, 2,000 series)
    rather than its 100-item default. Items are `tmdb:<id>`. Its *catalogues* are the only ones
    enabled, so there is exactly one importer.
-   `catalog/` (service `catalog`) supplies the streams. It is a Stremio addon registered at
    **priority 20** with `stream` and `subtitles` only, so it answers as the gateway fallback:
    `https://scraper.DOMAINNAME/PLAY_PATH/play/movie/<tmdb>` (or
    `/play/tv/<tmdb>/<s>/<e>`), a gateway URL rather than a file. It carries no catalogue or
    metadata; those come from the TMDB addon. The source list is handed over **in the gateway's
    order** and only a 4K rendition is moved behind the rest, because the order is a
    preference: `Registry` ranks a provider (`Provider.rank`, KotoPlay 10, the press mirrors 0)
    and then the audio track, dub before sub, so an anime reads `Auto • KotoPlay • dub`,
    `Auto • KotoPlay • sub`, then the CNO ladder — KotoPlay's own encode ahead of a mirror's
    copy of the same episode, even though only the mirror declares a height. Auto-play follows
    the same rank and, unpinned, asks KotoPlay for the `ANIME_LANG` track (default `dub`).
-   **PenguPlay** (`pengu.uk`) is the preferred stream source, registered at **priority 0**
    from the personal addon URL in `PENGUPLAY_URL`. It is a Stremio addon with no public
    instance: the URL carries a per-account `auth_token` you get by signing in, so it is a
    secret and lives only in `.env`. Two things are required for it to work here:
    -   Cloudflare answers **403** to manifest requests without a browser-like User-Agent, and
        Remux's own client sends none — creating the addon failed with `502 Remote request
        failed`. The addon container therefore proxies `/penguplay/*` with a normal UA, and
        Remux is registered against `http://catalog:8791/penguplay/manifest.json`,
        not against pengu.uk.
    -   Playback has to go through the same proxy. Remux probes every stream with
        `jellyfin-ffmpeg` before offering it, and ffprobe's own fetch of a PenguPlay playlist
        comes back `502 Bad Gateway` — the whole title then fails with `500 stream probe
        failed — no usable streams found`, which Streamyfin shows as its error screen from
        2014-era Fury onward. So `stream` responses rewrite every `pengu.uk` URL to
        `PENGUPLAY_MEDIA_BASE/<path>`, the proxy fetches it with the browser UA, and HLS
        playlists are rewritten on the way out so their URIs point back at the proxy. Verified
        in the container: `ffprobe` on a rewritten URL returns `format_name=hls` where the bare
        pengu.uk URL returned 502.
    -   That base is **public** (`https://scraper.DOMAINNAME/PLAY_PATH/penguplay-media`), the
        only route to this container. It has to be: `/Videos/{id}/stream.hls?Static=true`
        answers with a master playlist carrying the addon's stream URL verbatim, and that is
        the direct-play path iOS Safari takes (`Static=true` = no transcode), so with the base
        on `catalog:8791` the phone got a container name it could not resolve and playback
        failed while the browser, which is handed `master.m3u8`, worked. `ConfigService` has no
        toggle for this and `System/Configuration` exposes no direct-play switch, so the URL
        itself is the fix. Verified: master → public variant (`200 application/vnd.apple.mpegurl`,
        892 KB), its `EXT-X-MAP` init segment `ftyp iso5` and segments `styp msdh` — real fMP4,
        still labelled `image/jpeg` upstream because the provider's paths carry fake extensions.
    -   Two things are cached, and only two. The **stream listing** lives 120 s (with a 15 min
        stale fallback), and an **empty** listing is never stored or served: a throttled mirror
        answers with no streams, and caching that hid the whole source for two minutes —
        including the fallback Remux needs when the gateway has nothing. The **master playlist**
        lives 120 s, because `/play/<token>` is the source's slowest hop (0.25-2.7 s for a
        1.4 kB master, measured 2026-12-05) and the token is single-use, so the probe and the
        player cannot split that hop between them. That cache only ever hit once the Range
        header was handled (fixed 2026-12-05): ffmpeg sends `Range: bytes=0-` on every request,
        a PenguPlay master's URL has no `.m3u8` extension, and the `.m3u8` rule that clears the
        Range for playlists never saw it — so every real request went upstream again. The
        catalogue log shows it plainly: the `/play/` lines end in `range` and never
        `cached master`. `bytes=0-` is now read as the whole document (`OPEN_RANGE_RE`); a
        bounded range is still forwarded, because a `/play/` URL can also be a direct file. A master lists rungs, not segments, so it can be reused;
        media playlists and segments always go upstream, where a stale one would freeze a live
        edge. Measured: master 1.11 s cold, 0.04 s cached; variant 0.07 s; a segment head 0.03 s
        warm. A listing aged past the 120 s TTL but inside the 15 min window is served **at
        once** and refetched behind the request (`_refresh_stream_list`): pengu.uk's cost is
        per title and on its first look, 1.7-8 s for a title it has not seen and 0.8-1.2 s for
        a repeat (measured 2026-12-05: `tt0133093` 7.9 s then 1.25 s, `tt0068646` 1.74 s then
        0.82 s), so a copy in hand keeps the item's source list off that wait. The listing is
        fetched with its own timeout (`PENGUPLAY_STREAM_TIMEOUT`, 10 s)
        rather than the 60 s relay budget, because Remux holds the whole source list for an
        addon answer up to `AddonFetchTimeoutSecs` (30 s): a listing pengu.uk hangs costs the
        player all 30 s while the gateway's streams are already in hand (measured 2026-12-04,
        *Spider-Man: Brand New Day*: 30 s, then 0.94 s once the upstream recovered). A listing
        that times out with nothing cached answers an empty list at once instead of a 502.
    -   A stream's `name` is a five-line block from the addon: `🐧 PenguPlay 🧊 1080p • 2Peckle`,
        then `🍿 Resident Evil (2026)`, then `🎞️ 1080p • HLS • WEB-DL • DV • HDR10 • ~2.0 Mbps`,
        `🛰️ Source: 2Peckle`, `💾 1.29 GB`. The addon splits it: the label and quality are
        `name`, the rest is `description` (not `title`), and Remux joins both into the one name
        it lists. The proxy drops the label prefix, the `🍿`/`📡` title lines (a movie and an
        episode respectively — Remux shows both above the list) and the `🛰️ Source:` line
        (which only repeats the provider on the first line) from `name`/`title`/`description`
        (`trim_penguplay_name`) and keeps the details: Remux already shows the item above the
        list, and five lines per source is hard to scan on a TV. The first line keeps its
        resolution token, which is what `stream_rank` sorts the list on.
    -   A leading `📺` marks a source both living-room boxes play as-is (`tv_playable`, applied in
        the proxy and in `gateway_name`): H.264 up to 1080p, HEVC up to 4K, no AV1, no Dolby
        Vision — the Roku Streambar SE has none, and a DV title shows a cast on it instead of
        falling back — and no more than `TV_MAX_BPS` (25 Mbps). It reads the source's own
        lines, so a provider that names its resolution only on the first line still counts,
        and one that names no codec or bitrate is judged on resolution alone. For the gateway
        it also takes the master's declared AVC level and frame width (`_avc_level`, `width`
        from `RESOLUTION`): resolution alone is not enough, because CNO's "1080p" rung is a
        `2592x1080 avc1.640032` L5.0 encode that the Roku cannot decode — the source that
        broke on it — while a true `1920x1080` L4.x rung plays. Above L4.2 or wider than 2048
        pixels is unmarked.
    -   Segments are not proxied. `/direct/external/resource/<base64>` URLs carry the real CDN
        URL inside the token, and fetching through them stalled ffprobe, so the proxy decodes
        the token and hands the CDN URL straight to the client (usually `*.shegu.net`).
    -   Provider **resource** URLs (`/hls/<provider>/resource/<token>/…`) put the CDN address
        and the `Referer`/`Origin` it demands inside the token too, and pengu.uk's own relay of
        them answers **404** for every segment — sometimes after 45 s. The proxy therefore
        decodes the token and fetches the CDN itself with those headers, and rewrites a
        playlist's relative URIs to `/hls/direct/resource/<token>/<name>` under
        `PENGUPLAY_MEDIA_BASE`. Those names are forced to an extension jellyfin-ffmpeg allows
        (`mp4`): the provider labels real fMP4 `.jpg`/`.png`, and ffmpeg refuses an HLS segment
        URL whose extension is not on its list (`not in allowed_segment_extensions`). Before
        this, Silo S01E08's Cinejoy source 404'd after ~6 s, Remux kept probing, the Roku
        client's 10 s `playbackinfo` timeout fired (traefik logged `499 … 9993ms`) and
        JellyRock showed an error; the same source now probes in ~1 s.
    -   `httpRedirectStream` stays **off**. Remux relays the bytes itself (`serve_stream`)
        rather than redirecting: the playlist-proxy URL (`/penguplay/*`, the manifest side) is
        still a container name, and a redirect to it is unresolvable for any client. Verified: 16 sources for Fury, `playbackinfo` and
        `/videos/{id}/stream?static=true` answer 200, `master.m3u8` 200, a 1 KiB `Range`
        request 206; 30 sources for *Dune Part Two*.
    -   Upstream providers still break some titles on their own: *1883*, *100 Days of
        Deception* and *13 Reasons Why* episode sources answer `4XX`/`5XX` or cut the stream
        mid-header to ffprobe no matter what UA asks, so Remux reports 500 when nothing in the
        list probes. The proxy cannot fix that; movies sampled 6/6 and series with live
        providers (e.g. *12 Monkeys*, *1923*) play normally.
-   The addon asks the gateway first for the tracks the source itself publishes
    (`GET {LIBRARY_URL}/api/subtitles?imdb=&season=&episode=`), and merges them ahead of the
    search. The search alone leaves an anime episode with no English at all — Chainsaw Man
    S01E01 answers 15 tracks with one Spanish and zero English — while KotoPlay publishes
    `eng`, `spa`, `fre`, `ara`, `ger`… next to every episode. An IMDb id is the only coordinate
    a player's lookup carries, so the index keeps an `imdb,season` map beside the TMDB one
    (built from the same anime-lists file, 8.2k of 39.8k entries carry an `imdb_id`). Each
    track is served as `<public>/p/<token>.vtt`, the token signed with the `Referer` the CDN
    demands (`https://megaplay.buzz/`; a bare origin is `403`), and `/p/` answers it as
    `text/vtt`. Verified 2026-12-01: `eng` first, proxied URL returns `WEBVTT` English for
    Chainsaw Man S01E01.
-   Remux fetches every addon's subtitles with a **hardcoded 5 s** budget
    (`SUBTITLE_ADDON_TIMEOUT` in `addons.rs`; `AddonFetchTimeoutSecs` does not apply to it),
    and it caches whatever came back — a timeout is cached as *no tracks* for five minutes,
    so a title whose first request is dropped opens with an empty subtitle menu until that
    expires. The addon therefore has to answer inside 5 s: its library lookup and its
    OpenSubtitles search run together, and the press adapter answers with CNO's own files
    while the VidNest mirror walk runs on a worker thread and is cached for the next request
    (`PRESS_SUBTITLE_TTL`, 6 h; a miss, 10 min). Measured cold on *Fury* (2026-12-04), that
    walk was 4.9 s — mirrors 0.40/0.28/3.78/1.57 s, and only the 3.78 s one carries tracks at
    all — so waiting for it overran the budget (`subtitle addon timed out addon=Gateway
    timeout=5s`, `subtitles fetched subs=0`) no matter how the mirrors were ordered.
    The catalogue addon's own subtitle cache is 180 s for that reason: the mirror tracks land
    after the first answer, and a longer TTL would hide them until it expired.
-   Subtitles otherwise come from the addon's `subtitles` resource, which proxies
    `opensubtitles-v3.strem.io` by **IMDb id**, which Remux takes from the TMDB addon's
    metadata. English and Spanish only: the addon filters its own answers, and Remux
    is given `SubtitleLanguages: ["en","es"]` through `/system/configuration`, which is an
    **allow-list applied to every addon's tracks**, not a ranking hint. Verified through
    `/items/{id}/remotesearch/subtitles/{eng,spa,fre}`: 3 eng, 6 spa, **0 fre**.
-   `remux-init` (`president/remux/init.py`, one-shot, idempotent) completes the wizard,
    creates the admin, registers the gateway and PenguPlay addons, and enables the built-in
    TMDB addon's catalogues, which are the only importer. It then runs the refresh tasks.
-   Live TV comes from Dispatcharr's Xtream API. `dispatcharr-init` creates the `remux` user
    with `user_level = 10` and `custom_properties.xc_password`; XC auth compares that property,
    **not** the Django password, and the playlist routes refuse a non-admin. Measured:
    6,259 channels and 89,640 EPG programmes imported.
-   **Downloads of HLS sources are remuxed to a single file** (fork patch, not upstream yet):
    `/items/{id}/download` defaults to copy-codec Matroska, and `videos_stream_inner` takes the
    progressive FFmpeg path for HLS sources on a download instead of serving the playlist
    statically. Without it, a download client (Streamyfin falls back to
    `/Items/{mediaSourceId}/Download` when the negotiated source has no `TranscodingUrl`,
    because its download profile direct-plays `hls`) saved the `.m3u8` playlist text under a
    media filename. File sources keep being served directly (Range intact); the bytes are MKV
    even where the client names the file `.mp4`, which MPV-based players sniff by content.

Gotchas worth remembering before editing any of it:

-   A user's `policy.StreamFilter` is applied to the **item-details source list**
    (`db::apply_stream_filter` in `db/stream_group.rs`, called from `api/items.rs`), not only to
    playback — and a rule with an empty value list is *not* a no-op. `resolution in []` matches
    nothing that parses a resolution, so every source whose name/`filename` carries one (`1080p •
    CNO`, `The.Adam.Project.2022.1080p.NF.WEB-DL…`) is removed while the unparseable handful
    stays: the list still looks populated, and one addon's entries are simply absent. That is
    what hid every CNO source for one account on 2026-12-01, and neither playing nor refreshing
    could fix it. Clear it with `POST /Users/{id}/policy` (admin session, whole policy object);
    an existing session sees the new policy on its next request, no re-login.

-   The wizard DTOs (`StartupConfiguration`, `StartupUser`) are **PascalCase**, and serde
    ignores unknown fields. A lowercase body reports success and completes the wizard with no
    account, so every later login is `not found`. `remux-init` sends `Name`/`Password`.
-   `/scheduledtasks` returns a bare JSON **list**, not Jellyfin's `{Items: …}` envelope; the
    task run endpoint is `POST /scheduledtasks/running/{id}`.
-   The addon container serves one thread per pooled connection. `pids_limit` is 400 for that
    reason and idle connections time out after 60 s; at 100, connections were refused under
    load (`error sending request`).
-   An import is incremental and resumable: run **Refresh Library** again from the dashboard
    (or `POST /scheduledtasks/running/RefreshLibrary` with an admin token) and it fills in what
    is missing. Counts at the time of writing: 2,851 movies, 463 series, 278k episodes.
-   Upstream fetches in `providers/cno.py` go through a keep-alive pool (`UpstreamPool`), because a
    segment every few seconds otherwise pays a fresh TLS handshake each time. A response is
    only returned to the pool when it was read whole; a `limit`ed or failed read closes it, so
    a short body can never be mistaken for the head of the next response. Retries are limited
    to failures that can change (5xx, timeout): VidNest's `404`/`no result` is not retried, and
    doing so used to double the latency of every miss.
-   Remux calls TMDB for every imported item, so a cold import is paced by TMDB's rate limit
    and takes a while.
-   `AddonFetchTimeoutSecs` defaults to **5 s**, which was short enough for our stream and
    subtitle replies during an import (`premature end of input` at column 5927).
    `remux-init` raises it to 30 s.
-   Subtitle deduplication is **off** (`DeduplicateSubtitleTracks`, with
    `MaxExternalSubtitlesPerLanguage` 4, both set by `remux-init`). On, Remux attaches one
    addon subtitle per language and picks it by list position out of its own ranking
    (`subtitle_selection.rs`: language, local sidecar, release-name fit, flags, position), so a
    player's menu showed a single unnamed `en - WEBVTT - External` and which file it was
    depended on the addon's order. Off, up to four candidates per language are attached, each
    named by the source that cut it. The setting is server state in `${APP_ROOT}/remux`, not
    repo state; `docker compose up -d remux-init` reapplies it, and a client sees it on the
    next PlaybackInfo (the addon list itself is cached 5 minutes).
-   The gateway's streams are listed one per source and quality — `1080p • CNO`, `720p •
    CNO`, … — not as a single opaque entry. Each entry names the same details PenguPlay's
    streams do, in the same shape and minus the label and movie title:

    ```
    📺 1080p • CNO
    🎞️ 1080p • HLS • H.264 • ~5.2 Mbps
    ```

    The `📺` is the same mark the PenguPlay entries carry (see above); there is no `🛰️ Source:`
    line because the first line already names the provider, and no `💾` line: a file size can
    only be a bitrate × runtime estimate, so it is not offered.

    Codec comes from the master's `CODECS` (`_codec_name`) and bitrate from its `BANDWIDTH`.
    The library answers `GET /api/variants/<movie|tv>/…`
    with what its own resolution found (so the list cannot disagree with what plays) and a
    pinned rendition is `/play/<kind>/<tmdb>[/<s>/<e>]/<source>/<height>`. CNO only lists
    its 720p-and-up rungs (`CNO_MIN_HEIGHT`); its ladder reaches 144p for the same title and a
    player steps down on its own, so the low ones only padded the list. A title whose only CNO
    rung is below that keeps it rather than losing the source. The height in
    that list is the standard tier a rendition belongs to (`_tier_height`), not the row count
    CNO declares: a 2.39:1 4K encode arrives as `RESOLUTION=3840x1600` (and `3840x1608`,
    `3840x2080` for other aspect ratios), and offering those as `1600p`/`2080p` read as broken
    in a client and sorted outside the 4K tier. Two traps keep the
    extra renditions from disappearing: Remux dedupes a plain-HTTP stream by
    `behaviorHints.filename`/size/binge-group/service/addon **and**, when those are empty, by the
    URL with the query stripped — so each variant needs its own filename and its own path, not
    a `?height=` query. The public gateway also matches an explicit path regex, which has to
    allow the `/<source>/<height>` tail or ffprobe gets a 404 from the gateway itself.
-   The first stream request for a title **waits** for that resolution (`GATEWAY_VARIANT_WAIT`,
    20 s) rather than answering the single `Auto • Gateway` fallback. Remux asks once per
    title and keeps the answer, so an early fallback means the client shows `Auto • Gateway`
    forever even though the list resolved a second later. Later requests get the last list and
    refresh behind them.
-   Two kinds of "nothing" are not the same, and treating them alike is what made **Chainsaw
    Man** take ~70 s to start (2026-12-01). When the library **answers** with an empty variant
    list, the gateway has no rendition for that coordinate and its `/play` 404s for the same one
    (both go through one resolve), so a `Gateway` entry is a dead source: Remux probes the first
    stream it is given and burned 25-30 s on it twice (failed at 12:16:23 and 12:16:56, started
    on PenguPlay at 12:17:06), after a `refresh_streams` that had already waited 20 s. An empty
    answer is now remembered for `GATEWAY_VARIANT_EMPTY_TTL` (900 s) and no gateway stream is
    offered at all; the adaptive fallback survives only for a lookup that **failed** to answer
    (timeout, restart), remembered for `GATEWAY_VARIANT_MISS_TTL` (60 s). Chainsaw Man is the
    example worth keeping: every VidNest mirror is useless for it (`vidora` 404, `q7mv` 502,
    `f3xr` answers a DASH manifest, `j5wq` no HLS), so the gateway can never play it and
    PenguPlay is the only real source.
-   `PlaybackInfo` probes **only the first ranked source** (`probe_candidates` in
    `services/stream_service.rs`); every other candidate is answered from its cached probe or
    the release filename. `ProbeTimeoutSecs` applies to that one probe and
    `MaxProbeFallbackStreams` retries follow it, so a stalled first source can hold the
    response for a minute — past the 10 s a client waits. The ranking key
    (`device_profile.rs`) puts the probe-cache hit above resolution and transcode cost, so
    whatever was probed last tends to stay first. `SortMediaSources: Disabled` skips ranking
    entirely and keeps the addon's order (`idx` from the stream list), which is what makes the
    addon's 1080p-first ordering actually decide the default. The proxy gives up on an
    upstream after `PROXY_TIMEOUT_SECS` (15 s) so a dead provider falls through to the next.
-   The "title" / "title (2)" pair in a client's version picker is Remux's `stub_sources()`,
    not two real sources: whenever a response has no loaded stream rows it fabricates exactly
    those two. The real list (22 rows for an episode, all `Protocol: file`) comes from a
    request that carries `Fields=MediaSources`, e.g. `/Items/<id>?Fields=MediaSources` or
    `/Users/<id>/Items/<id>`.
-   A probed addon source still shows **no subtitle tracks** in `PlaybackInfo` even though
    remote search returns them and the allow-list is applied. Subtitles are fetched per probe
    candidate inside `StreamService`, so this is a Remux-side attachment issue, not the addon:
    check it again before promising subtitles in the player.

## Remux seasons

Remux's digital-release filter also applies to seasons, and a season only passes when
`released_at` is set: `/Shows/{id}/Seasons` and `IncludeItemTypes=Season` return nothing for an
undated season (lostb1t/remux#743, #725).

The only thing that writes a season date is the tree addon's season object — here TMDB, whose
`Season → Media` conversion takes `air_date` (`addons/tmdb.rs`). Nothing refetches it later: the
per-season metadata patch (`fetch_tmdb_season_meta`) returns artwork and external ids but no date,
and `RefreshAllMeta` selects movie/series/artist/album only. Catalog import then clears what the
tree supplied: it calls `process_meta_batch(..., force_refresh = true)`, the date-less season patch
replaces the tree's `air_date`, and the row is inserted NULL. Ended series are never re-selected by
`get_refreshable` (`kind IN (movie, series)`, `status != 'ended'`), so nothing retried — all 23,922
seasons were NULL, which hid them and made clients spin on a series page; with no seasons they
fetch every episode at once (31 MB for the 21k-episode imports). There is no IMDb/Cinemeta metadata
addon in Remux: IMDb ids arrive as external ids from the Stremio Gateway addon, which carries no
season date either.

Keeping `FilterByDigitalReleaseDate` on means backfilling the dates in `${APP_ROOT}/remux/db.sqlite`:

```sql
-- a season airs when its first episode does
UPDATE media AS s SET released_at = (
  SELECT MIN(COALESCE(e.released_at, e.digital_released_at)) FROM media e
  WHERE e.kind = 'episode' AND e.parent_id = s.id
    AND COALESCE(e.released_at, e.digital_released_at) IS NOT NULL)
WHERE s.kind = 'season' AND s.released_at IS NULL;

-- seasons whose episodes carry no date at all take the series' date (only if they have episodes)
UPDATE media AS s SET released_at = (
  SELECT p.released_at FROM media p WHERE p.id = s.parent_id AND p.released_at IS NOT NULL)
WHERE s.kind = 'season' AND s.released_at IS NULL
  AND EXISTS (SELECT 1 FROM media e WHERE e.kind = 'episode' AND e.parent_id = s.id);
```

That makes 22,645 seasons visible. It is host state, not repo state. Refreshing a series without
`replaceAllMetadata` fills a missing date back from TMDB within seconds (verified 2026-11-30), but
`RefreshAllMeta` runs with `force_refresh = true` and clears it again — verified: a dated season
went back to NULL after one forced refresh — so re-run the two statements after it, or leave it
off. The 1,232 seasons that stay NULL are TMDB placeholders: `/tv/{id}` answers `air_date: null`
and `episode_count: 0` for them, and 1,229 have no episodes at all. Turning
`FilterByDigitalReleaseDate` off (`POST /System/Configuration`) also works and survives refreshes,
but then ~136 undated movies and ~50k episodes without a digital date become visible too.

## Host firewall

There is no `ufw`. Do not add one: `ufw enable` flushes the tables, taking docker's
`DOCKER-*` chains, tailscale's `ts-input`/`ts-forward` and the Oracle image's
`InstanceServices` metadata rules with it. The firewall is the file-based iptables ruleset the
Oracle image ships, loaded by `netfilter-persistent` (`/etc/iptables/rules.v4`,
`rules.v6`), and that file is the source of truth.

-   `rules.v4`: `INPUT` allows loopback, established traffic, icmp, `22/tcp` and jumps
    `ts-input` for tailscale; the last rule rejects everything else. There is deliberately no
    `80`/`443` rule — docker's DNAT sends published ports through `FORWARD`/`DOCKER`, never
    through `INPUT`, so adding them only widens what a host process could bind.
-   one extra accept in `rules.v4`: TCP `8443` from docker's pool (`172.16.0.0/12`), so the
    pterodactyl panel container can reach Wings on the host (see the Pterodactyl section).
    Without it the panel's daemon calls answer `504` - the container's connection to the
    host address falls through to the final reject (`Host is unreachable`).
-   `rules.v6`: originally `-P INPUT ACCEPT` with no rules (the cloud image ships an empty
    file), i.e. wide open if the instance ever got a global IPv6 address. It now mirrors v4 —
    loopback, established, icmpv6, `tailscale0`, `22/tcp`, reject the rest — **plus** an
    `80`/`443` accept that v4 must not have; the reason is in the IPv6 section. Applied
    append-only in the live table so docker and tailscale chains are untouched.
-   `rpcbind` is masked. Nothing here mounts nfs/cifs, and port `111` was the only listener
    that nothing needed.
-   Changing these files does not change the live rules: `iptables-restore < file` (or
    `systemctl restart netfilter-persistent`) applies them. Test with `--test` first; a restore
    flushes the table, which is why the live edits were appended instead.

## IPv6

The instance has a global IPv6 address and serves the stack over it; traefik needed no change
(its entrypoints are `:80`/`:443`, so it already listens on `[::]`).

-   **OCI side, not tracked here.** The VCN and subnet have an IPv6 CIDR, the VNIC an address,
    the subnet route table `::/0` → internet gateway, and the security list ingress `tcp 80,443`
    and ICMPv6 from `::/0`. The list as shipped had two **stateless** allow-all rules; they are
    gone, so every row is stateful, and the egress list keeps an allow for `::/0`. A missing
    egress rule is the failure worth recognising: the host's own outbound v6 times out even
    though `ip -6 route get` picks the right source address, and an inbound connection dies at
    the SYN-ACK, which looks like traefik is broken. Verified 2026-11-29 — `curl -6
    https://ipv6.icanhazip.com` on the host returns the host's own address.
-   ICMPv6 must stay open in both the host rules and the security list: packet-too-big and
    unreachable are what path MTU discovery runs on, and the VNIC carries `mtu: 9000` against a
    1500-byte internet.
-   `/etc/netplan/60-ipv6.yaml` pins `/64` of the address OCI assigned to the VNIC (the
    `ipv6Addresses` entry in the instance's VNIC details — not reproduced here) and a static
    default route via the VCN router's link-local address, the one `ip -6 route show default`
    prints as `via` right after the address is attached. The address is static on purpose:
    SLAAC would derive its own interface id, and the VCN drops packets sourced from an address
    it did not assign.
-   `accept_ra` cannot be relied on here: with `net.ipv6.conf.all.forwarding=1` (the exit node)
    systemd-networkd holds `net.ipv6.conf.enp0s6.accept_ra` at 0 (`all` is 1), so a
    `net.ipv6.conf.enp0s6.accept_ra=2` sysctl drop-in (tried, then removed) is overridden. An
    RA-derived default route can appear and then expire with its lifetime; the static route
    (`metric 1024 onlink`) is the one guaranteed to stay, and without it the address has no way
    out.
-   **v6 peers lose attribution.** Docker publishes v4 ports with DNAT, so the packet never
    enters `INPUT` and the peer address survives. There is no v6 DNAT (the container networks
    are IPv4-only), so the kernel hands v6 connections to `docker-proxy`'s `[::]` listener and
    traefik sees the docker bridge gateway — inside its trusted range. Every v6 client therefore
    shares one rate-limit bucket and its `X-Forwarded-For` is trusted (authentik does not use it
    for policy, so this only flattens rate limiting). Giving the daemon IPv6 container networks,
    so v6 is DNAT'd too, is what would fix it.
-   Cloudflare: `AAAA` records for the apex host and its wildcard, pointing at the VNIC address
    and DNS-only like the existing `A` records.

## Exit node

The exit node (`president/exit-node`, hostname `outside`) is a node of **this** headscale, not
of Tailscale's cloud: `TS_EXTRA_ARGS` carries `--advertise-exit-node --login-server
https://connect.DOMAINNAME` and the key is a headscale preauth key minted with `--tags
tag:exit`. It used to log into `controlplane.tailscale.com`; a node's stored state names one
login server and is never re-authenticated against another, so switching either way means
clearing `${APP_ROOT}/tailscale/data` (and removing the stale machine in whichever control
plane is left behind).

Approval of the advertised `0.0.0.0/0` + `::/0` comes from `autoApprovers.exitNode: [tag:exit]`
in `policy.hujson`, so it survives a re-registration; a hand-run `headscale nodes
approve-routes -i <id> -r 0.0.0.0/0` would not. Verify with `headscale nodes list` (tags
`tag:exit`) and `headscale nodes list-routes` (both families approved). Headscale then offers
the node to every client in the tailnet; the file's legacy `acls` accept-all covers
`autogroup:internet`, so no extra grant is needed to *use* it — if that ever stops working, an
`autogroup:internet` entry in the policy's `grants` is the switch.

It runs with `network_mode: host` and `TS_USERSPACE=false`: userspace networking cannot forward
packets, so it cannot act as an exit node. It needs `NET_ADMIN`, `NET_RAW`, `/dev/net/tun` and
the host's `/lib/modules` (tailscaled creates its own iptables chains for forwarding, and
without the modules it logs `modprobe: can't change directory` and every packet is dropped).
Clients select it with `tailscale set --exit-node=outside`.

Forwarding is a host sysctl, not a container setting: `/proc/sys` is read-only inside the
container, and the node shares the host's netns, so `net.ipv4.ip_forward` and
`net.ipv6.conf.all.forwarding` come from `/etc/sysctl.d/99-tailscale-exit-node.conf` on the
host. With IPv6 forwarding off, tailscaled reports `Subnet routing is enabled, but IP
forwarding is disabled` and the node stays at `ExitNodeOption: false` — advertising
`0.0.0.0/0` and `::/0` in prefs is not enough for it to be offered. That drop-in is host
state and is not tracked here; recreate it on a fresh host before approving the node.

## Memory

The host has no swap by default and no per-container memory limit, so a leaking process takes
`sshd` and traefik with it. That is exactly what happened on 2026-12-04: the kernel OOM-killed
`python3` at 15-18 GB four times in ten minutes, sshd started dropping connections at
`Maxstartups`, and the box stopped answering while still completing TCP handshakes — the
console history was useless because this image only writes early boot to the serial console.

-   The leak was an unbounded `response.read()`: the library's prefetch fetches segments
    through `UpstreamPool.fetch`, which read the body whole with no ceiling. It now refuses
    anything over `MAX_BODY_BYTES` (`PROXY_MAX_SEGMENT_BYTES`, 64 MB) with a transient
    `ProviderError`, so a broken segment fails and the client moves to the next source. The
    gateway's master read and the anime manifest read carry the same 8 MB cap.
-   Every service that can grow has `mem_limit`/`memswap_limit` in its compose file (library
    and anime-library 2 GB, stream-gateway and catalog 1 GB, remux 8 GB, dispatcharr 4 GB).
    A leak now dies inside its own cgroup and `restart: unless-stopped` brings it back.
-   `sshd` keeps `MemoryMin=512M` and `OOMScoreAdjust=-1000` from
    `/etc/systemd/system/ssh.service.d/oom.conf`, and the host has an 8 GB `/swapfile` with
    `vm.swappiness=10`. All three are host state, not repo state: recreate them on a fresh host.
-   To name a leaker after the fact, read `memory.peak` in the container's cgroup
    (`/sys/fs/cgroup/system.slice/docker-<id>.scope/memory.peak`): it survives the usage
    dropping back, and is what pointed at the library's prefetch above.

## Deploying

Both hosts deploy from this repository:

```bash
git pull --ff-only
cd president        # or home
docker compose config -q
docker compose pull <service>    # only when that service's image changed
docker compose up -d --remove-orphans
```

`docker compose pull <service>` is what makes an image change land: `up -d` reuses an image
already present on the host, so a `latest` that was rebuilt upstream (or a digest that was
bumped here) never arrives on its own. Pull one service by name rather than the whole stack:
a blanket pull also moves the `latest`-tagged images that nothing asked to upgrade.

Dispatcharr is pinned by digest for that reason: its `latest` is rebuilt from `main`, and the
build that fixed Jellyfin's tuner probe (0.34.0, answering HEAD on an extensionless live URL)
reached hosts only when someone pulled deliberately.

`--remove-orphans` matters when a service is deleted from a compose file: otherwise its
container keeps running and still holds its ports. `--build` matters when a service's own
source changed: `up -d` reuses the image, so the container keeps running the old code and any
default baked into it (a renamed `LIBRARY_URL` default left the gateway talking to a host that
no longer existed), while `config -q` and the recreate both look successful.

## Verifying

```bash
docker compose ps --format '{{.Name}}|{{.Status}}'
curl -sI https://<host> --resolve <host>:443:127.0.0.1    # no -k: a bad cert must fail
curl -s -o /dev/null -w '%{http_code}\n' https://open.<domain>/-/health/live/   # 204
curl -sI https://connect.<domain>/health                  # 200 (headscale, not forward-auth)
docker compose exec crowdsec cscli bouncers list
docker compose logs --tail=50 <service>
```

`--resolve` with the hostname is the honest check: it exercises the real router, the real
certificate and the real middleware without needing public DNS. Omitting `-k` is deliberate —
with TLS handshakes failing due to a missing certificate, the symptom is `000`, not an error
page.

## Reporting the result

After a change, finish with a short account of what actually happened, so the state of the
repository and the hosts is never a mystery:

-   which files changed and why (one line each, not a tool-call log);
-   the commands that verified it, and what they returned;
-   what was deliberately left alone, and anything still blocked, with the reason;
-   anything the reader has to do themselves (approve a tailnet node, add a key, open a port).

Do not describe a check as passing if it was not run, and do not narrate steps that were
abandoned — say what the end state is.
