# Pterodactyl (game servers on president)

Moved verbatim from `AGENTS.md` on 2026-12-12 (AGENTS.md now keeps only the index pointers, so this file is not loaded into every session). Read this before touching this area.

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
