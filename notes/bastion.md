# The bastion stack (`home/bastion`)

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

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
-   Static rules are compose `configs:` with inline `content:` (the file provider does not
expand `${DOMAINNAME}`), mounted at `/static-rules` and copied into `/rules` by the container
entrypoint on every start. Never mount a config at `/rules/<name>.yaml` directly: docker
materialises the payload inside the bind-mounted host directory, and a stale file there keeps
serving routers after the compose entry is removed (that is exactly what a reverted VPS change
did).
-   **`/rules` is a persistent host directory** (`${APP_ROOT}/traefik/rules`) bind-mounted in;
the entrypoint re-copies the static rules into it at container start. Ephemeral routes are
written by `devroute` (`home/bastion/scripts/devroute`, installed as
`~/.local/bin/devroute`) and nothing else adds or removes them - they survive reboots:
`devroute up <name> <port>` publishes `https://<name>.home.DOMAINNAME` -> `127.0.0.1:<port>`,
`down <name>|--all` removes, `ls` lists with port/age/status, `run <name> <port> -- <cmd>`
publishes around a dev server and removes the route when it exits, `reap` drops routes whose
port is dead or older than 12 h (`up`/`run` reap opportunistically). The rules dir defaults
to `$APP_ROOT/traefik/rules` (from the .env). No firewall or DNS change is needed for a new
name: 80/443 are open on `tailscale0` only, `*.home` resolves through the wildcard record, and
the wildcard certificate already covers it. The entrypoint chowns `/rules` to jj (1000:100),
and the script refuses names that a static rule already routes. A route can outlive its
server after a crash (`kill -9`); `devroute reap` cleans it up.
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
