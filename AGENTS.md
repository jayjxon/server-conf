# AGENTS.md

Working notes for anyone (human or agent) changing this repository. It describes how the
stacks are wired and the rules that keep them consistent — not the specifics of any one host.
Topic detail lives in `notes/` (see "Topic notes" below) and is read on demand, so this
file stays short enough to load into every session.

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
    spawn one subagent **per request**, working concurrently, each reporting back on its
    own — not one subagent serialising the batch. Model per the global rule: this
    session's own model for anything that writes code or needs judgement, a faster one for
    simple reconnaissance. This session coordinates and relays the results; the
    per-repository handoff above still applies to any coding inside each request.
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
    pingvin, static, headscale, exit node, derp, captiond, recall, mcp-opencode,
    sidestore-vpn, pterodactyl, wol, library/gateway/catalogue).
-   `home/` — the parked home stack (not currently deployed; traefik on two tailscale
    ingress nodes, the *arrs, qbittorrent, aria2, cross-seed).
-   `home/bastion/` — the NixOS build/VM host (`server.md`): its
    `/etc/nixos` config and the compose stack that serves `*.home.DOMAINNAME`.
-   `common/` — definitions shared by both: the docker socket proxy and the traefik base.
-   Each stack has one `compose.yaml` at its root that pulls service directories in with
    `include:`, plus its own `.env`. Both stacks name their networks explicitly
    (`socket_proxy`, `traefik` with a fixed subnet) because traefik attaches fixed addresses.

## Topic notes — read before touching

The detail that used to live here now sits in tracked files under `notes/`, which
are **not** loaded into every session. Before changing anything in an area below,
read its notes file first:

-   `notes/authentik.md` — authentik blueprint, forward auth, outpost, branding
-   `notes/headscale.md` — headscale, DERP relay, headplane
-   `notes/pingvin.md` — Pingvin Share config and its failure modes
-   `notes/dispatcharr.md` — dispatcharr image pin, proxy auth, init sidecar
-   `notes/captiond.md` — caption sidecar: deployment, routing, remux Live TV source
-   `notes/pterodactyl.md` — panel and Wings on president
-   `notes/bastion.md` — the `home/bastion` stack: traefik edge, cockpit, OpenCode host service, GPU
-   `notes/public-exposure.md` — what the internet can reach without a session, and the known gaps
-   `notes/gateway.md` — the stream gateway/library: providers, proxy, caches, prefetch
-   `notes/remux.md` — Remux fork, catalogue addon, PenguPlay proxy, seasons gotcha
-   `notes/mcp-opencode.md` — the public MCP endpoint: tools, OAuth wiring, prompt power
-   `notes/recall.md` — Recall study app deployment, DB migration, admin access
-   `notes/president-host.md` — host firewall, IPv6, exit node, memory limits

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
